"""SimTransport speaks ELM327 at the byte level (no ElmSession involved here)."""

import math

import pytest

from obdlink_cx_mcp.sim import SimTransport, SimVehicle, encode_dtc
from obdlink_cx_mcp.transport import TransportNotConnected, TransportTimeout


async def raw(sim: SimTransport, command: str) -> str:
    """Send a command and return everything up to and including the prompt."""
    await sim.write(command.encode() + b"\r")
    out = b""
    while not out.endswith(b">"):
        out += await sim.read_chunk(0.1)
    return out.decode()


@pytest.fixture
async def sim():
    transport = SimTransport()
    await transport.open()
    return transport


async def configure(sim, *commands):
    for command in commands:
        await raw(sim, command)


async def test_power_on_defaults_echo_and_spaces(sim):
    assert await raw(sim, "ATI") == "ATI\rELM327 v1.4b\r\r>"
    assert await raw(sim, "atz") == "atz\r\rELM327 v1.4b\r\r>"


async def test_echo_linefeed_settings(sim):
    assert await raw(sim, "ATE0") == "ATE0\rOK\r\r>"  # the command itself is still echoed
    assert await raw(sim, "ATL1") == "OK\r\n\r\n>"
    assert await raw(sim, "ATRV") == "13.9V\r\n\r\n>"


async def test_unknown_commands_answer_question_mark(sim):
    await configure(sim, "ATE0")
    for command in ("ATXYZ", "STFOO", "01G0", "010"):
        assert await raw(sim, command) == "?\r\r>"


async def test_inbound_bytes_are_chunked(sim):
    sim.chunk_size = 4
    await sim.write(b"ATI\r")
    chunks = []
    while not chunks or not chunks[-1].endswith(b">"):
        chunks.append(await sim.read_chunk(0.1))
    assert all(len(c) <= 4 for c in chunks)
    assert b"".join(chunks) == b"ATI\rELM327 v1.4b\r\r>"


async def test_tx_log_and_bare_cr_repeats_last_command(sim):
    await configure(sim, "ATE0", "ATRV")
    assert await raw(sim, "") == "13.9V\r\r>"
    assert sim.tx_log == [b"ATE0", b"ATRV", b""]


async def test_searching_only_on_first_request_after_atsp0(sim):
    await configure(sim, "ATE0", "ATSP0")
    assert await raw(sim, "ATDPN") == "A0\r\r>"
    assert await raw(sim, "0100") == "SEARCHING...\r41 00 BE 3F 80 13 \r41 00 80 00 00 00 \r\r>"
    assert await raw(sim, "010D") == "41 0D 00 \r\r>"
    assert await raw(sim, "ATDPN") == "A6\r\r>"
    assert await raw(sim, "ATDP") == "AUTO, ISO 15765-4 (CAN 11/500)\r\r>"


async def test_headers_on_spaces_off_single_frames_with_padding(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6")
    # Each ECU pads its frames differently (00 vs 55); PCI byte 06 is printed.
    assert await raw(sim, "0100") == "7E8064100BE3F801300\r7E90641008000000055\r\r>"


async def test_vin_multi_frame_headers_on(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6")
    assert await raw(sim, "0902") == (
        "7E81014490201574131\r7E8215A5A5A344D3048\r7E82244303030303031\r\r>")


async def test_vin_multi_frame_headers_off_formatted(sim):
    await configure(sim, "ATE0", "ATSP6")
    assert await raw(sim, "0902") == (
        "014\r0: 49 02 01 57 41 31 \r1: 5A 5A 5A 34 4D 30 48 \r2: 44 30 30 30 30 30 31 \r\r>")


async def test_two_ecus_multi_frame_interleave_with_headers(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6")
    lines = (await raw(sim, "090A")).split("\r")
    ids = [line[:3] for line in lines if line.startswith("7E")]
    # 23-byte payloads: first frame + 3 consecutive frames per ECU, alternating on the bus.
    assert ids == ["7E8", "7E9"] * 4


async def test_ignition_off(sim):
    sim.vehicle.ignition_on = False
    await configure(sim, "ATE0", "ATSP0")
    assert await raw(sim, "ATRV") == "13.9V\r\r>"
    assert await raw(sim, "0100") == "SEARCHING...\rUNABLE TO CONNECT\r\r>"
    await configure(sim, "ATSP6")
    assert await raw(sim, "0100") == "NO DATA\r\r>"


async def test_wrong_fixed_protocol_gives_can_error(sim):
    await configure(sim, "ATE0", "ATSP7")
    assert await raw(sim, "0100") == "CAN ERROR\r\r>"


async def test_unsupported_pid_is_no_data(sim):
    await configure(sim, "ATE0", "ATSP6")
    assert await raw(sim, "0150") == "NO DATA\r\r>"
    # 0x60 itself is "supported": it is the bitmap that leads on to 0xA6 (odometer).
    assert await raw(sim, "0160") == "41 60 00 00 00 01 \r\r>"


async def test_pid_values_follow_j1979_encodings(sim):
    await configure(sim, "ATE0", "ATS0", "ATSP6")
    coolant = await raw(sim, "0105")
    assert coolant.startswith("41058") and int(coolant[4:6], 16) - 40 == 90
    rpm_hex = (await raw(sim, "010C"))[4:8]
    assert 700 <= int(rpm_hex, 16) / 4 <= 900
    volts = (await raw(sim, "0142"))[4:8]
    assert int(volts, 16) / 1000 == pytest.approx(13.9)
    monitor = bytes.fromhex((await raw(sim, "0101"))[4:12])
    assert monitor[0] == 0x80 | 2  # MIL on, two stored DTCs


async def test_values_are_deterministic_per_seed():
    async def rpms(seed):
        sim = SimTransport(seed=seed)
        await sim.open()
        await configure(sim, "ATE0", "ATS0", "ATSP6")
        return [await raw(sim, "010C") for _ in range(5)]

    first = await rpms(3)
    assert first == await rpms(3)
    assert len(set(first)) > 1  # varies over time
    assert first != await rpms(4)


async def test_dtc_services_and_clear(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6")
    assert await raw(sim, "03") == "7E80643020301017100\r7E90243005555555555\r\r>"
    assert await raw(sim, "07") == "7E80447010302000000\r7E90247005555555555\r\r>"
    assert (await raw(sim, "020200")).startswith("7E8054202000301")
    assert (await raw(sim, "04")).startswith("7E8014400")
    assert sim.vehicle.stored_dtcs == [] and not sim.vehicle.mil_on
    assert (await raw(sim, "03")).startswith("7E80243000")
    assert (await raw(sim, "0A")).startswith("7E8044A010301")  # permanent code survives
    assert await raw(sim, "020200") == "NO DATA\r\r>"  # freeze frame gone
    monitor = bytes.fromhex((await raw(sim, "0101"))[9:17])
    assert monitor[0] == 0 and monitor[3] == monitor[2]  # readiness reset to incomplete


async def test_physical_addressing_and_uds(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6", "ATSH7E0", "ATCRA7E8")
    assert await raw(sim, "0100") == "7E8064100BE3F801300\r\r>"
    assert await raw(sim, "22F187") == (
        "7E8100E62F187344D30\r7E82139303731313543\r7E82220000000000000\r\r>")
    assert await raw(sim, "221234") == "7E8037F223100000000\r\r>"
    pending = (await raw(sim, "22F18C")).split("\r")
    assert pending[0] == "7E8037F227800000000" and pending[1].startswith("7E8101062F18C")
    assert await raw(sim, "3E00") == "7E8027E000000000000\r\r>"
    assert await raw(sim, "3E80") == "NO DATA\r\r>"  # suppressPosRspMsgIndicationBit
    assert await raw(sim, "1003") == "7E8065003003201F400\r\r>"
    assert await raw(sim, "1002") == "7E8037F102200000000\r\r>"
    assert await raw(sim, "2E F1 90 00") == "7E8037F2E1100000000\r\r>"


async def test_uds_read_dtcs_by_status_mask(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6", "ATSH7E0")
    # Mask 08 (confirmed): P0301 and P0171 (status 09), not the pending-only P0302.
    assert await raw(sim, "190208") == "7E8100B5902FF030100\r7E82109017100090000\r\r>"
    assert "0302" in await raw(sim, "190204")


async def test_uds_is_not_answered_functionally(sim):
    await configure(sim, "ATE0", "ATSP6")
    assert await raw(sim, "22F190") == "NO DATA\r\r>"


async def test_receive_filter_blocks_other_ids(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6", "ATCRA7E9")
    assert await raw(sim, "0100") == "7E90641008000000055\r\r>"
    await configure(sim, "ATCRA7EX")
    assert len((await raw(sim, "0100")).split("\r")) == 4
    await configure(sim, "ATCRA")
    assert len((await raw(sim, "0100")).split("\r")) == 4


async def test_29bit_vehicle_headers_and_physical_header():
    sim = SimTransport(SimVehicle(protocol="7"))
    await sim.open()
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP0")
    lines = (await raw(sim, "0100")).split("\r")
    assert lines[1:3] == ["18DAF110064100BE3F801300", "18DAF11806410080000000" + "55"]
    await configure(sim, "ATCP18", "ATSHDA10F1", "ATCRA18DAF110")
    assert await raw(sim, "3E00") == "18DAF110027E000000000000\r\r>"
    await configure(sim, "ATSH18DA18F1", "ATCRA")
    assert await raw(sim, "3E00") == "18DAF118027E005555555555\r\r>"


async def test_atd_restores_functional_addressing(sim):
    await configure(sim, "ATE0", "ATS0", "ATSP6", "ATSH7E1")
    assert await raw(sim, "0100") == "410080000000\r\r>"
    await configure(sim, "ATD")
    assert len((await raw(sim, "0100")).split("\r")) == 4


async def test_unresponsive_and_disconnect(sim):
    sim.unresponsive = True
    await sim.write(b"ATI\r")
    with pytest.raises(TransportTimeout):
        await sim.read_chunk(0.05)
    assert sim.tx_log == [b"ATI"]
    sim.simulate_disconnect()
    assert not sim.is_open
    with pytest.raises(TransportNotConnected):
        await sim.write(b"ATI\r")
    with pytest.raises(TransportNotConnected):
        await sim.read_chunk(0.05)
    await sim.open()
    sim.unresponsive = False
    assert await raw(sim, "ATI") == "ATI\rELM327 v1.4b\r\r>"


@pytest.mark.parametrize(("code", "raw_hex"),
                         [("P0301", "0301"), ("P0171", "0171"), ("C1234", "5234"),
                          ("B0001", "8001"), ("U0100", "C100"), ("P2A0F", "2A0F")])
def test_encode_dtc(code, raw_hex):
    assert encode_dtc(code).hex().upper() == raw_hex


def test_vehicle_validation():
    with pytest.raises(ValueError):
        SimVehicle(vin="SHORT")
    with pytest.raises(ValueError):
        SimVehicle(protocol="3")
    assert SimVehicle().uds_dids[(0x7E0, 0xF190)] == b"WA1ZZZ4M0HD000001"


async def test_try_protocol_works_like_set_protocol(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATTP6")
    assert await raw(sim, "ATDPN") == "6\r\r>"
    assert (await raw(sim, "0100")).startswith("7E8")


async def test_busy_command_is_interrupted_by_any_byte_which_is_discarded(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6")
    sim.vehicle.engine_running = False
    sim.busy_for["04"] = math.inf
    await sim.write(b"04\r")
    assert sim.is_busy and sim.vehicle.clear_count == 1
    await sim.write(b" ")
    assert not sim.is_busy
    assert (await sim.read_chunk(0.1)).startswith(b"STOPPED")
    assert await raw(sim, "ATI") == "ELM327 v1.4b\r\r>"
    assert sim.tx_log[-2:] == [b"04", b"ATI"]  # the space was discarded


async def test_late_output_keeps_the_adapter_idle(sim):
    await configure(sim, "ATE0")
    sim.late_output["ATRV"] = 0.05
    await sim.write(b"ATRV\r")
    with pytest.raises(TransportTimeout):
        await sim.read_chunk(0.01)
    assert not sim.is_busy
    assert (await sim.read_chunk(0.2)).startswith(b"13.9V")


async def test_injected_lines_come_first_once(sim):
    await configure(sim, "ATE0", "ATS0", "ATH1", "ATSP6")
    sim.inject_lines["07"] = ["7E8064302030101710000"]
    assert (await raw(sim, "07")).startswith("7E8064302030101710000\r")
    assert not (await raw(sim, "07")).startswith("7E806430203")


async def test_flow_control_mode_1_needs_header_and_data_first(sim):
    await configure(sim, "ATE0")
    assert await raw(sim, "ATFCSM1") == "?\r\r>"  # ELM327 datasheet: set SH and SD first
    assert await raw(sim, "ATFCSH773") == "OK\r\r>"
    assert await raw(sim, "ATFCSD300000") == "OK\r\r>"
    assert await raw(sim, "ATFCSM1") == "OK\r\r>"
    assert await raw(sim, "ATFCSM0") == "OK\r\r>"
