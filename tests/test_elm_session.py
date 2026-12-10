"""ElmSession end-to-end against SimTransport (and a few hand-made transports)."""

import asyncio
import itertools
import math

import pytest

from obdlink_cx_mcp.elm import (
    EcuResponse,
    ElmAdapterReset,
    ElmBusError,
    ElmError,
    ElmNoData,
    ElmNotConnectedToVehicle,
    ElmSession,
    ElmUnknownCommand,
    check_errors,
    looks_like_default_format,
)
from obdlink_cx_mcp.safety import SafetyError
from obdlink_cx_mcp.sim import SimEcu, SimTransport, SimVehicle, _AdapterState
from obdlink_cx_mcp.transport import Transport, TransportNotConnected, TransportTimeout

VIN = b"WA1ZZZ4M0HD000001"


async def make_session(vehicle=None, *, chunk_size=20, protocol="0", detect=True):
    sim = SimTransport(vehicle, chunk_size=chunk_size)
    await sim.open()
    session = ElmSession(sim, default_timeout=1.0, protocol=protocol)
    await session.initialize()
    if detect:
        await session.detect_protocol()
    return sim, session


async def test_initialize_configures_adapter_without_the_car():
    sim = SimTransport(SimVehicle(ignition_on=False, engine_running=False, battery_voltage=12.4))
    await sim.open()
    session = ElmSession(sim, default_timeout=1.0)
    info = await session.initialize()
    assert info.elm_id == "ELM327 v1.4b"
    assert info.device == "OBDLink CX (simulated)"
    assert info.firmware.startswith("STN2255")
    assert info.voltage == pytest.approx(12.4)
    assert info.protocol_number == "A0" and info.protocol_name == "AUTO"
    assert sim.tx_log[:6] == [b"ATZ", b"ATE0", b"ATL0", b"ATS0", b"ATH1", b"ATSP0"]
    # Nothing was sent to the vehicle.
    assert not any(cmd[:1].isdigit() for cmd in sim.tx_log)
    assert not session.is_can and session.header_bits is None


async def test_initialize_tolerates_plain_elm327_without_st_commands(monkeypatch):
    sim = SimTransport()
    await sim.open()
    monkeypatch.setattr(sim, "_st", lambda cmd: ["?"])
    info = await ElmSession(sim, default_timeout=1.0).initialize()
    assert info.device is None and info.firmware is None


async def test_detect_protocol_tolerates_searching():
    _, session = await make_session(chunk_size=3)
    assert session.info.protocol_number == "A6"
    assert session.info.protocol_name == "AUTO, ISO 15765-4 (CAN 11/500)"
    assert session.info.elm_id == "ELM327 v1.4b"  # initialize() fields preserved
    assert session.is_can and session.header_bits == 11
    rx = [text for _, direction, text in session.transcript if direction == "rx"]
    assert any("SEARCHING..." in text for text in rx)


async def test_detect_protocol_ignition_off_raises():
    _, session = await make_session(SimVehicle(ignition_on=False), detect=False)
    with pytest.raises(ElmNotConnectedToVehicle, match="ignition ON"):
        await session.detect_protocol()


async def test_detect_protocol_fixed_protocol_ignition_off_raises():
    _, session = await make_session(SimVehicle(ignition_on=False), protocol="6", detect=False)
    with pytest.raises(ElmNotConnectedToVehicle):
        await session.detect_protocol()


async def test_request_0100_both_ecus_answer():
    _, session = await make_session()
    responses = await session.request("0100")
    assert [r.ecu for r in responses] == ["7E8", "7E9"]
    assert responses[0].data == bytes.fromhex("4100BE3F8013")
    assert responses[1].data == bytes.fromhex("410080000000")


async def test_request_010c_rpm_decodes_plausibly():
    _, session = await make_session()
    [resp] = await session.request("01 0C")
    assert resp.data[:2] == b"\x41\x0c"
    rpm = int.from_bytes(resp.data[2:4], "big") / 4
    assert 700 <= rpm <= 900


async def test_request_several_pids_in_one_request():
    _, session = await make_session()
    [resp] = await session.request("010D05")
    assert resp.data == bytes.fromhex("410D000582")


async def test_request_vin_is_reassembled_with_tiny_chunks():
    _, session = await make_session(chunk_size=1)
    [resp] = await session.request("0902")
    assert resp == EcuResponse("7E8", b"\x49\x02\x01" + VIN)


async def test_request_dtc_services():
    _, session = await make_session()
    stored = await session.request("03")
    assert stored == [EcuResponse("7E8", bytes.fromhex("4302030101 71".replace(" ", ""))),
                      EcuResponse("7E9", bytes.fromhex("4300"))]
    [pending, _] = await session.request("07")
    assert pending.data == bytes.fromhex("47010302")
    [permanent, _] = await session.request("0A")
    assert permanent.data == bytes.fromhex("4A010301")


async def test_request_many_dtcs_needs_multi_frame():
    codes = [f"P0{n:03d}" for n in range(300, 306)]
    _, session = await make_session(SimVehicle(stored_dtcs=codes))
    responses = await session.request("03")
    # Completion order: the TCM's single frame completes before the ECM's multi-frame one.
    assert [r.ecu for r in responses] == ["7E9", "7E8"]
    engine = responses[1].data
    assert engine[:2] == b"\x43\x06" and len(engine) == 14


async def test_unsupported_pid_raises_no_data():
    _, session = await make_session()
    with pytest.raises(ElmNoData):
        await session.request("0150")


async def test_clear_codes_then_reread():
    sim, session = await make_session()
    assert [r.data for r in await session.request("04")] == [b"\x44", b"\x44"]
    [engine, _] = await session.request("0101")
    assert engine.data[2] == 0  # MIL off, zero codes
    assert (await session.request("03"))[0].data == b"\x43\x00"
    with pytest.raises(ElmNoData):
        await session.request("020200")
    assert sim.vehicle.permanent_dtcs == ["P0301"]


async def test_set_header_uds_read_did_and_restore():
    sim, session = await make_session()
    await session.set_header("7E0")
    assert sim.tx_log[-2:] == [b"ATSH7E0", b"ATCRA7E8"]
    assert session.header == "7E0"

    [vin] = await session.request("22F190")
    assert vin == EcuResponse("7E8", b"\x62\xf1\x90" + VIN)

    [negative] = await session.request("221234")
    assert negative.is_negative and negative.nrc == 0x31

    # Response pending (7F 22 78) followed by the real answer: only the answer remains.
    [serial] = await session.request("22F18C")
    assert serial.data == b"\x62\xf1\x8c" + b"SIM0000001234"

    [dtcs] = await session.request("1902FF")
    assert dtcs.data[:3] == bytes.fromhex("5902FF") and len(dtcs.data) == 3 + 3 * 4

    await session.set_header(None)
    assert sim.tx_log[-2:] == [b"ATSH7DF", b"ATCRA"]
    assert session.header is None
    assert len(await session.request("0100")) == 2  # functional again, settings intact
    count = len(sim.tx_log)
    await session.set_header(None)
    assert len(sim.tx_log) == count  # nothing to restore, nothing sent


async def test_set_header_transmission_and_explicit_response_id():
    sim, session = await make_session()
    await session.set_header("7E1")
    assert sim.tx_log[-1] == b"ATCRA7E9"
    [resp] = await session.request("22F190")
    assert resp.ecu == "7E9" and resp.nrc == 0x31
    await session.set_header("7E0", response_id="7e8")
    assert sim.tx_log[-1] == b"ATCRA7E8"


async def test_set_header_rejects_bad_input():
    sim, session = await make_session(detect=False)
    count = len(sim.tx_log)
    with pytest.raises(ValueError):
        await session.set_header("7E")
    with pytest.raises(ValueError):
        await session.set_header("DA10F1")
    with pytest.raises(SafetyError, match="unknown or not CAN"):
        await session.set_header("7E0")  # protocol not detected yet
    assert len(sim.tx_log) == count


@pytest.mark.parametrize("header, response_id", [
    ("0C9", None), ("000", None), ("7F8", None), ("7E8", None), ("18DA10F1", None),
    ("0CF00400", None), ("7E0", "6FF"), ("7E0", "18DAF110"), ("713", "800"),
])
async def test_set_header_refuses_non_diagnostic_ids_and_sends_nothing(header, response_id):
    sim, session = await make_session()
    count = len(sim.tx_log)
    with pytest.raises(SafetyError):
        await session.set_header(header, response_id=response_id)
    assert len(sim.tx_log) == count and session.header is None


async def test_set_header_oem_id_uses_wildcard_filter_and_reports_responder():
    vehicle = SimVehicle()
    vehicle.ecus.append(SimEcu("GW", "Gateway", 0x713, 0x13, "module", response_id_11=0x77D))
    vehicle.uds_dids[(0x713, 0xF187)] = b"4M0907468  "
    sim, session = await make_session(vehicle)
    assert {r.ecu for r in await session.request("0100")} == {"7E8", "7E9"}  # module silent
    await session.set_header("713")
    assert sim.tx_log[-5:] == [
        b"ATSH713", b"ATFCSH713", b"ATFCSD300000", b"ATFCSM1", b"ATCRA7XX"]
    [answer] = await session.request("22F187")
    assert answer.ecu == "77D" and answer.data[3:] == b"4M0907468  "
    await session.set_header(None)
    assert sim.tx_log[-3:] == [b"ATFCSM0", b"ATSH7DF", b"ATCRA"]


def _vehicle_with_mmi() -> SimVehicle:
    """A module that answers on an id other than request + 8, as on the real car."""
    vehicle = SimVehicle()
    vehicle.ecus.append(SimEcu("MMI", "InfoElectronics", 0x773, 0x5F, "module",
                               response_id_11=0x7DD))
    vehicle.uds_dids[(0x773, 0xF197)] = b"MU-H-LND-NA  "  # 16-byte answer: multi-frame
    vehicle.uds_dids[(0x773, 0xF189)] = b"0918"  # 7-byte answer: one frame
    return vehicle


async def test_oem_module_multi_frame_answer_needs_flow_control_to_the_request_id():
    sim, session = await make_session(_vehicle_with_mmi())

    # What the real adapter did before the fix: header and filter only. The module sends
    # its first frame, never gets a flow control frame, and the answer is incomplete.
    await session.at("ATSH773")
    await session.at("ATCRA7DD")
    with pytest.raises(ElmError, match="Incomplete multi-frame response"):
        await session.request("22F197")
    await session.at("ATSH7DF")
    await session.at("ATCRA")

    await session.set_header("773", response_id="7DD")
    assert sim.tx_log[-5:] == [
        b"ATSH773", b"ATFCSH773", b"ATFCSD300000", b"ATFCSM1", b"ATCRA7DD"]
    [name] = await session.request("22F197")
    assert name == EcuResponse("7DD", b"\x62\xf1\x97" + b"MU-H-LND-NA  ")

    # Back to the default: flow control is automatic again, so a multi-frame answer on
    # the request + 8 path (the 17-byte VIN) is complete.
    await session.set_header(None)
    assert sim.tx_log[-3:] == [b"ATFCSM0", b"ATSH7DF", b"ATCRA"]
    [vin] = await session.request("0902")
    assert vin.ecu == "7E8" and vin.data.endswith(VIN)


async def test_switching_from_an_oem_module_to_an_obd_ecu_restores_automatic_flow_control():
    sim, session = await make_session(_vehicle_with_mmi())
    await session.set_header("773")
    await session.set_header("7E0")
    assert sim.tx_log[-3:] == [b"ATSH7E0", b"ATFCSM0", b"ATCRA7E8"]
    [vin] = await session.request("22F190")
    assert vin == EcuResponse("7E8", b"\x62\xf1\x90" + VIN)
    await session.set_header(None)
    assert sim.tx_log[-2:] == [b"ATSH7DF", b"ATCRA"]  # no second ATFCSM0


async def test_obd_ecu_headers_do_not_touch_flow_control():
    sim, session = await make_session()
    await session.set_header("7E0")
    await session.set_header(None)
    assert not [c for c in sim.tx_log if c.startswith(b"ATFC")]


async def test_adapter_without_flow_control_commands_still_addresses_the_module(caplog):
    sim, session = await make_session(_vehicle_with_mmi())
    real_at = session.at

    async def at_without_flow_control(text, *args, **kwargs):
        if text.startswith("ATFC"):
            raise ElmUnknownCommand("The adapter did not understand the command (?).", [])
        return await real_at(text, *args, **kwargs)

    session.at = at_without_flow_control
    await session.set_header("773", response_id="7DD")
    assert session.header == "773"
    assert "no user-defined flow control" in caplog.text
    [version] = await session.request("22F189")  # single-frame reads keep working
    assert version == EcuResponse("7DD", b"\x62\xf1\x89" + b"0918")
    await session.set_header(None)
    assert sim.tx_log[-2:] == [b"ATSH7DF", b"ATCRA"]  # nothing to undo on the adapter


async def test_unknown_flow_control_command_keeps_the_mode_of_the_previous_module():
    sim, session = await make_session(_vehicle_with_mmi())
    vehicle_module = SimEcu("GW", "Gateway", 0x713, 0x13, "module", response_id_11=0x77D)
    sim.vehicle.ecus.append(vehicle_module)
    await session.set_header("773")  # adapter is now in flow control mode 1
    real_at = session.at

    async def at_rejecting_new_header(text, *args, **kwargs):
        if text == "ATFCSH713":
            raise ElmUnknownCommand("The adapter did not understand the command (?).", [])
        return await real_at(text, *args, **kwargs)

    session.at = at_rejecting_new_header
    await session.set_header("713")
    session.at = real_at
    await session.set_header(None)
    assert sim.tx_log[-3:] == [b"ATFCSM0", b"ATSH7DF", b"ATCRA"]  # mode 1 is still undone


async def test_mode_switch_that_times_out_is_undone_by_the_next_reset():
    sim, session = await make_session(_vehicle_with_mmi())
    real_at = session.at

    async def at_losing_the_mode_reply(text, *args, **kwargs):
        if text == "ATFCSM1":
            await real_at(text, *args, **kwargs)  # the adapter acts on it...
            raise TransportTimeout("no answer")  # ...but its reply is lost
        return await real_at(text, *args, **kwargs)

    session.at = at_losing_the_mode_reply
    with pytest.raises(TransportTimeout):
        await session.set_header("773")
    session.at = real_at
    await session.set_header(None)
    assert sim.tx_log[-3:] == [b"ATFCSM0", b"ATSH7DF", b"ATCRA"]


async def test_failed_mode_switch_is_undone_by_the_next_reset():
    sim, session = await make_session(_vehicle_with_mmi())
    real_at = session.at

    async def at_failing_filter(text, *args, **kwargs):
        if text.startswith("ATCRA7"):
            raise TransportTimeout("no answer")
        return await real_at(text, *args, **kwargs)

    session.at = at_failing_filter
    with pytest.raises(TransportTimeout):
        await session.set_header("773")
    assert session.header is None  # the header was never confirmed...
    session.at = real_at
    await session.set_header(None)
    # ...but flow control had been switched, so the reset still restores everything.
    assert sim.tx_log[-3:] == [b"ATFCSM0", b"ATSH7DF", b"ATCRA"]


async def test_fixed_protocol_uses_try_protocol_not_saved_protocol():
    sim, session = await make_session(protocol="6")
    assert b"ATTP6" in sim.tx_log and not any(c.startswith(b"ATSP") for c in sim.tx_log)
    assert session.info.protocol_number == "6"
    _, auto = await make_session(detect=False)
    assert auto.protocol_command() == "ATSP0"


async def test_29bit_vehicle_end_to_end():
    sim, session = await make_session(SimVehicle(protocol="7"))
    assert session.header_bits == 29 and session.info.protocol_number == "A7"
    [vin] = await session.request("0902")
    assert vin == EcuResponse("18DAF110", b"\x49\x02\x01" + VIN)

    await session.set_header("18DA10F1")
    assert sim.tx_log[-3:] == [b"ATCP18", b"ATSHDA10F1", b"ATCRA18DAF110"]
    [did] = await session.request("22F190")
    assert did.ecu == "18DAF110" and did.data[3:] == VIN

    await session.set_header(None)
    assert sim.tx_log[-3:] == [b"ATCP18", b"ATSHDB33F1", b"ATCRA"]
    assert {r.ecu for r in await session.request("0100")} == {"18DAF110", "18DAF118"}


async def test_29bit_functional_header_gets_wildcard_filter():
    sim, session = await make_session(SimVehicle(protocol="7"))
    await session.set_header("18DB33F1")
    assert sim.tx_log[-1] == b"ATCRA18DAF1XX"
    assert len(await session.request("0100")) == 2


async def test_headers_off_is_parsed_too():
    _, session = await make_session()
    await session.at("ATH0")
    [vin] = await session.request("0902")
    assert vin == EcuResponse("", b"\x49\x02\x01" + VIN)
    await session.at("ATH1")
    assert (await session.request("0902"))[0].ecu == "7E8"


async def test_at_unknown_command_raises():
    _, session = await make_session(detect=False)
    with pytest.raises(ElmUnknownCommand):
        await session.at("ATXYZ")
    assert await session.at("ATRV") == "13.9V"
    assert await session.voltage() == pytest.approx(13.9)


async def test_command_returns_raw_lines_without_raising():
    _, session = await make_session()
    assert await session.command("0150") == ["NO DATA"]
    with pytest.raises(ValueError):
        await session.command("ATI\rATZ")


async def test_request_rejects_non_hex():
    _, session = await make_session(detect=False)
    with pytest.raises(ValueError):
        await session.request("01 0G")


async def test_timeout_interrupts_with_space_and_resyncs_with_ati():
    sim, session = await make_session()
    session.interrupt_wait_s, session.resync_timeout_s = 0.05, 0.1
    sim.unresponsive = True
    with pytest.raises(TransportTimeout, match="0100.*unresponsive"):
        await session.command("0100", timeout=0.2)
    # The command, then (space + ATI) as one line on an unresponsive adapter. No bare CR.
    assert sim.tx_log[-2:] == [b"0100", b" ATI"]
    assert b"" not in sim.tx_log
    assert [e[2] for e in session.transcript if e[1] == "tx"][-2:] == [" ", "ATI"]
    assert session.resync_pending  # the resync failed: the next command resyncs first
    sim.unresponsive = False
    assert len(await session.request("0100")) == 2
    assert sim.tx_log[-2:] == [b" ATI", b"0100"]
    assert not session.resync_pending


async def test_timeout_on_busy_adapter_interrupt_is_discarded_and_resync_succeeds():
    sim, session = await make_session()
    session.interrupt_wait_s, session.resync_timeout_s = 0.5, 0.5
    sim.busy_for["0902"] = math.inf  # the adapter keeps working until interrupted
    with pytest.raises(TransportTimeout, match="aborted and the adapter was resynchronised"):
        await session.command("0902", timeout=0.1)
    assert sim.tx_log[-2:] == [b"0902", b"ATI"]  # the interrupting space was discarded
    assert not session.resync_pending
    assert len(await session.request("0100")) == 2


async def test_abort_never_sends_a_bare_cr_when_prompt_arrives_late():
    # A bare CR at the prompt would make the ELM repeat the last command (here: 04!).
    transport = LatePromptTransport()
    session = ElmSession(transport, default_timeout=0.1, interrupt_wait_s=0.05,
                         resync_timeout_s=0.05)
    with pytest.raises(TransportTimeout):
        await session.command("04")
    assert transport.writes == [b"04\r", b" ", b"ATI\r"]
    assert b"\r" not in transport.writes


async def test_late_output_with_old_bare_cr_would_repeat_but_space_does_not():
    # Model of the reviewer's cr_repeat.py at session level: the adapter executes 04 and
    # is idle again, but its output reaches the host late.
    vehicle = SimVehicle(engine_running=False)
    sim, session = await make_session(vehicle)
    session.interrupt_wait_s, session.resync_timeout_s = 0.5, 0.5
    sim.late_output["04"] = 0.2
    with pytest.raises(TransportTimeout):
        await session.request("04", timeout=0.05)
    assert sim.tx_log.count(b"04") == 1 and b"" not in sim.tx_log
    assert vehicle.clear_count == 1


async def test_no_abort_request_waits_passively_through_the_grace_period():
    vehicle = SimVehicle(engine_running=False)
    sim, session = await make_session(vehicle)
    sim.late_output["04"] = 0.2
    responses = await session.request("04", timeout=0.05, interrupt_on_timeout=False,
                                      grace_s=1.0)
    assert {r.data for r in responses} == {b"\x44"}
    assert sim.tx_log[-1] == b"04" and vehicle.clear_count == 1
    assert not session.resync_pending


async def test_no_abort_request_without_prompt_sends_nothing_and_resyncs_next_time():
    sim, session = await make_session(SimVehicle(engine_running=False))
    sim.busy_for["04"] = math.inf
    count = len(sim.tx_log)
    with pytest.raises(TransportTimeout, match="outcome is unknown"):
        await session.request("04", timeout=0.05, interrupt_on_timeout=False, grace_s=0.1)
    assert sim.tx_log[count:] == [b"04"]  # nothing transmitted after the clear
    assert session.resync_pending and sim.is_busy
    assert len(await session.request("0100")) == 2  # space interrupts, ATI resyncs
    assert sim.tx_log[count:] == [b"04", b"ATI", b"0100"]
    assert sim.vehicle.clear_count == 1


class RecordingTransport(Transport):
    """Wraps a SimTransport and records every write exactly as ElmSession issued it."""

    name = "recording"

    def __init__(self, inner):
        self.inner = inner
        self.writes: list[bytes] = []

    async def open(self):
        await self.inner.open()

    async def close(self):
        await self.inner.close()

    @property
    def is_open(self):
        return self.inner.is_open

    async def write(self, data):
        self.writes.append(bytes(data))
        await self.inner.write(data)

    async def read_chunk(self, timeout):
        return await self.inner.read_chunk(timeout)

    def drain(self):
        self.inner.drain()


async def test_elm_session_never_writes_an_empty_line():
    sim = SimTransport(SimVehicle(engine_running=False))
    transport = RecordingTransport(sim)
    await transport.open()
    session = ElmSession(transport, default_timeout=0.2, interrupt_wait_s=0.05,
                         resync_timeout_s=0.1)
    await session.initialize()
    await session.detect_protocol()
    await session.set_header("7E0")
    await session.request("22F18C")
    await session.set_header(None)
    sim.unresponsive = True
    with pytest.raises(TransportTimeout):
        await session.request("0100")
    sim.unresponsive = False
    await session.request("0100")
    sim.busy_for["04"] = math.inf
    with pytest.raises(TransportTimeout):
        await session.request("04", interrupt_on_timeout=False, grace_s=0.05)
    await session.request("0101")
    for bad in ("", "   "):
        with pytest.raises(ValueError):
            await session.command(bad)
    assert transport.writes
    for data in transport.writes:
        assert data != b"\r"
        assert not (b"\r" in data and not data.split(b"\r")[0].strip()), data
    assert b"" not in sim.tx_log


async def test_transmit_guard_refuses_an_empty_line():
    session = ElmSession(SimTransport())
    with pytest.raises(RuntimeError, match="empty line"):
        await session._transmit(b"\r", "")
    with pytest.raises(RuntimeError, match="empty line"):
        await session._transmit(b"  \r", "")


# ---------------------------------------------------------------- mismatched answers (P2)


async def test_stale_answer_to_another_service_is_discarded():
    sim, session = await make_session()
    stale = "7E8064302030101710000"  # 43 02 03 01 01 71: a late answer to service 03
    sim.inject_lines["07"] = [stale]
    responses = await session.request("07")
    assert [r.data[0] for r in responses] == [0x47, 0x47]
    assert any(d == "warn" and "does not answer 07" in t for _, d, t in session.transcript)


async def test_only_stale_answers_raise_a_clear_error(monkeypatch):
    sim, session = await make_session()
    real = sim._obd
    monkeypatch.setattr(sim, "_obd", lambda command: ["7E8064302030101710000"]
                        if command == "0130" else real(command))
    with pytest.raises(ElmError, match="stale or mismatched"):
        await session.request("0130")


async def test_negative_answer_for_the_same_service_is_kept():
    _, session = await make_session()
    await session.set_header("7E0")
    [negative] = await session.request("221234")
    assert negative.nrc == 0x31


# ---------------------------------------------------------------- adapter reset (F6)


@pytest.mark.parametrize("line", ["LV RESET", "ELM327 v1.4b"])
def test_reset_lines_raise_adapter_reset(line):
    with pytest.raises(ElmAdapterReset):
        check_errors(["7E8064100BE3FA813", line])
    assert issubclass(ElmAdapterReset, ElmBusError)


async def test_power_on_format_is_reported_as_adapter_reset():
    sim, session = await make_session()
    sim._state = _AdapterState(protocol="0")  # silently reset (e.g. LV RESET while cranking)
    with pytest.raises(ElmAdapterReset, match="reset"):
        await session.request("010C")


def test_looks_like_default_format():
    assert looks_like_default_format(["41 0C 0C 30"])
    assert looks_like_default_format(["0: 49 02 01 57 41 31"])
    assert not looks_like_default_format(["7E8044100BE3F"])
    assert not looks_like_default_format(["486B104100BE3FB813C5"])


# ---------------------------------------------------------------- non-CAN first contact (F5)


class ScriptedTransport(Transport):
    """Answers each command from a script; unknown commands get '?'."""

    name = "scripted"

    def __init__(self, script):
        self.script = script
        self.writes: list[bytes] = []
        self._out = bytearray()

    async def open(self):
        pass

    async def close(self):
        pass

    @property
    def is_open(self):
        return True

    async def write(self, data):
        self.writes.append(bytes(data))
        command = data.decode().strip()
        lines = self.script.get(command, ["?"])
        if callable(lines):
            lines = lines(self)
        self._out += ("\r".join(lines) + "\r\r>").encode()

    async def read_chunk(self, timeout):
        if not self._out:
            await asyncio.sleep(timeout)
            raise TransportTimeout("nothing")
        out, self._out = bytes(self._out), bytearray()
        return out

    def drain(self):
        pass


LEGACY_SCRIPT = {
    "ATZ": ["ELM327 v1.4b"], "ATE0": ["OK"], "ATL0": ["OK"], "ATS0": ["OK"], "ATH1": ["OK"],
    "ATSP0": ["OK"], "ATI": ["ELM327 v1.4b"], "STDI": ["?"], "STI": ["?"], "ATRV": ["12.6V"],
    "0100": ["SEARCHING...", "486B104100BE3FB813C5"],
    # Like a real adapter in automatic mode: the protocol is only known after the search.
    "ATDPN": lambda t: ["A3"] if b"0100\r" in t.writes else ["A0"],
    "ATDP": lambda t: ["AUTO, ISO 9141-2"] if b"0100\r" in t.writes else ["AUTO"],
    # Three stored codes per message: an ISO 9141 ECU sends two messages for 5 codes.
    "03": ["486B10430301017101720B", "486B104303020300000010"],
    "0101": ["486B1041018507656500"],
    "07": ["486B10470000000000005F"],
    "0A": ["NO DATA"],
}


async def test_detect_protocol_reparses_legacy_first_answer():
    transport = ScriptedTransport(dict(LEGACY_SCRIPT))
    session = ElmSession(transport, default_timeout=0.2)
    assert (await session.initialize()).protocol_number == "A0"
    info = await session.detect_protocol()
    assert info.protocol_number == "A3" and info.protocol_name == "AUTO, ISO 9141-2"
    assert not session.is_can
    [first] = await session.request("0100")
    assert first.ecu == "10" and first.data == bytes.fromhex("4100BE3FB813")


async def test_detect_protocol_still_fails_if_reparse_fails():
    script = dict(LEGACY_SCRIPT, **{"0100": ["SEARCHING...", "GARBAGE1"]})
    session = ElmSession(ScriptedTransport(script), default_timeout=0.2)
    await session.initialize()
    with pytest.raises(ElmError):
        await session.detect_protocol()


async def test_disconnect_surfaces_transport_error():
    sim, session = await make_session()
    sim.simulate_disconnect()
    with pytest.raises(TransportNotConnected):
        await session.request("0100")


class LatePromptTransport(Transport):
    """Answers only after the caller's timeout expired, right before the abort CR."""

    name = "late"

    def __init__(self):
        self.writes: list[bytes] = []
        self._reads = 0

    async def open(self):
        pass

    async def close(self):
        pass

    @property
    def is_open(self):
        return True

    async def write(self, data):
        self.writes.append(data)

    async def read_chunk(self, timeout):
        self._reads += 1
        if self._reads == 1:
            await asyncio.sleep(timeout)
            raise TransportTimeout("late")
        return b"44\r\r>"

    def drain(self):
        pass


async def test_commands_are_serialised():
    _, session = await make_session()
    results = await asyncio.gather(*(session.request(cmd) for cmd in ("010C", "0105", "0902")))
    assert [r[0].data[:2] for r in results] == [b"\x41\x0c", b"\x41\x05", b"\x49\x02"]


async def test_transcript_is_a_bounded_ring_buffer():
    _, session = await make_session(detect=False)
    for _ in range(300):
        await session.at("ATRV")
    transcript = session.transcript
    assert len(transcript) == 500
    assert transcript[-2][1:] == ("tx", "ATRV") and transcript[-1][1] == "rx"
    assert all(a[0] <= b[0] for a, b in itertools.pairwise(transcript))


def test_invalid_protocol_rejected():
    with pytest.raises(ValueError):
        ElmSession(SimTransport(), protocol="Z")
