"""ObdService against the simulator: every operation, failure paths, clear flow, transcript."""

import asyncio
import json
import math
from datetime import datetime

import pytest
from test_elm_session import LEGACY_SCRIPT, ScriptedTransport

from obdlink_cx_mcp import service as service_mod
from obdlink_cx_mcp.elm import ElmError
from obdlink_cx_mcp.safety import Policy, SafetyError
from obdlink_cx_mcp.service import (
    ObdService,
    ObdServiceError,
    ServiceConfig,
    VehicleNotResponding,
)
from obdlink_cx_mcp.sim import SimEcu, SimTransport, SimVehicle, _AdapterState
from obdlink_cx_mcp.transport import (
    AdapterAdvert,
    BleTransport,
    TransportError,
    TransportNotConnected,
)

ALL = Policy(allow_uds_read=True, allow_clear=True, allow_raw=True)


class FakeClock:
    """Monotonic clock that only moves when the service sleeps (or a test advances it)."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class Rig:
    def __init__(self, tmp_path, vehicle=None, policy=ALL, sim_config=True):
        self.sim = SimTransport(vehicle)
        self.clock = FakeClock()
        self.factory_calls: list = []
        self.service = ObdService(
            ServiceConfig(sim=sim_config, log_dir=tmp_path), policy=policy,
            transport_factory=self._factory, clock=self.clock, sleep=self.clock.sleep,
            default_timeout=0.5,
        )

    def _factory(self, address):
        self.factory_calls.append(address)
        return self.sim

    def sent(self) -> list[bytes]:
        return list(self.sim.tx_log)

    def count(self, command: bytes) -> int:
        return self.sim.tx_log.count(command)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def engine_off(**kw) -> SimVehicle:
    return SimVehicle(engine_running=False, **kw)


# ---------------------------------------------------------------------------- config


def test_config_from_env_defaults_and_values(tmp_path):
    cfg = ServiceConfig.from_env({})
    assert (cfg.sim, cfg.address, cfg.name_hint, cfg.protocol) == (False, None, "OBDLink", "0")
    assert cfg.log_dir.name == "logs"
    cfg = ServiceConfig.from_env({"OBDCX_SIM": "1", "OBDCX_ADDRESS": " ABC ",
                                  "OBDCX_NAME_HINT": "CX", "OBDCX_PROTOCOL": "6",
                                  "OBDCX_LOG_DIR": str(tmp_path)})
    assert (cfg.sim, cfg.address, cfg.name_hint, cfg.protocol) == (True, "ABC", "CX", "6")
    assert cfg.log_dir == tmp_path
    assert ServiceConfig.from_env({"OBDCX_SIM": "true"}).sim is False


@pytest.mark.parametrize("protocol", ["X", "66", "D", "6;ATZ"])
def test_config_rejects_bad_protocol(protocol):
    with pytest.raises(ObdServiceError, match="OBDCX_PROTOCOL"):
        ServiceConfig.from_env({"OBDCX_PROTOCOL": protocol})


def test_default_factory_uses_sim_or_ble(tmp_path):
    svc = ObdService(environ={"OBDCX_SIM": "1", "OBDCX_LOG_DIR": str(tmp_path)})
    assert isinstance(svc._default_factory(None), SimTransport)
    svc = ObdService(environ={"OBDCX_ADDRESS": "AB-CD", "OBDCX_NAME_HINT": "CX",
                              "OBDCX_LOG_DIR": str(tmp_path)})
    ble = svc._default_factory("AB-CD")
    assert isinstance(ble, BleTransport)
    assert ble.address == "AB-CD" and ble.name_hint == "CX"
    assert svc.policy == Policy()


# ---------------------------------------------------------------------------- status / connect


async def test_status_connects_lazily_and_reports_everything(rig):
    assert rig.sim.tx_log == []
    status = await rig.service.status()
    assert status["connected"] is True and status["mode"] == "simulator"
    assert status["adapter"]["id"] == "ELM327 v1.4b"
    assert status["adapter"]["device"] == "OBDLink CX (simulated)"
    assert status["adapter"]["protocol"] == "AUTO, ISO 15765-4 (CAN 11/500)"
    assert status["battery_voltage_v"] == pytest.approx(13.9)
    assert status["vehicle"] == {"responding": True, "mil_on": True, "dtc_count": 2,
                                 "ecus": ["7E8", "7E9"]}
    assert status["policy"]["clear_dtcs"]["enabled"] is True
    assert status["logs"]["transcript"].endswith(".jsonl")
    assert status["logs"]["debug"].endswith("debug.log")
    json.dumps(status)


async def test_status_with_ignition_off_reports_voltage_and_advice(tmp_path):
    rig = Rig(tmp_path, SimVehicle(ignition_on=False, engine_running=False,
                                   battery_voltage=12.4))
    status = await rig.service.status()
    assert status["connected"] is True
    assert status["battery_voltage_v"] == pytest.approx(12.4)
    vehicle = status["vehicle"]
    assert vehicle["responding"] is False
    assert "12.4 V" in vehicle["message"] and "ignition ON" in vehicle["message"]


async def test_status_returns_connection_error_instead_of_raising(tmp_path):
    class Broken(SimTransport):
        async def open(self):
            raise TransportError("Could not connect.\n- Unplug and replug the adapter.")

    svc = ObdService(ServiceConfig(sim=True, log_dir=tmp_path),
                     transport_factory=lambda _a: Broken(), default_timeout=0.5)
    status = await svc.status()
    assert status["connected"] is False
    assert "Unplug and replug" in status["error"]
    assert status["policy"]["raw_commands"]["enabled"] is False


async def test_status_reports_link_loss_during_vehicle_check(rig, monkeypatch):
    await rig.service.status()
    session = rig.service.session

    async def drop(_request, timeout=None):
        rig.sim.simulate_disconnect()
        raise TransportNotConnected("The adapter disconnected.")

    monkeypatch.setattr(session, "request", drop)
    rig.service._detected = False
    status = await rig.service.status()
    assert status["connected"] is False and "disconnected" in status["error"]


async def test_ignition_off_read_raises_clean_error(tmp_path):
    rig = Rig(tmp_path, SimVehicle(ignition_on=False, battery_voltage=12.1))
    with pytest.raises(VehicleNotResponding) as err:
        await rig.service.read_dtcs()
    message = str(err.value)
    assert "adapter is reachable" in message and "12.1 V" in message
    assert "Turn the ignition ON" in message
    assert b"03" not in rig.sent()


async def test_ignition_turned_off_after_detection_is_not_reported_as_no_codes(rig):
    await rig.service.read_dtcs()
    rig.sim.vehicle.ignition_on = False
    with pytest.raises(VehicleNotResponding):
        await rig.service.read_dtcs()
    rig.sim.vehicle.ignition_on = True
    result = await rig.service.read_dtcs()
    assert result["totals"]["stored"] == 2


async def test_connect_and_disconnect(rig):
    result = await rig.service.connect()
    assert result["connected"] is True and result["vehicle"]["responding"] is True
    assert rig.service.is_connected
    result = await rig.service.disconnect()
    assert result == {"connected": False, "was_connected": True,
                      "notes": ["Any pending clear-codes token was cancelled."]}
    assert not rig.sim.is_open
    await rig.service.read_live_data(["engine_rpm"])  # reconnects lazily
    assert rig.count(b"ATZ") == 2


async def test_connect_with_new_address_creates_new_transport(tmp_path):
    rig = Rig(tmp_path, sim_config=False)
    await rig.service.connect()
    await rig.service.connect("AA:BB:CC:DD:EE:FF")
    assert rig.factory_calls == [None, "AA:BB:CC:DD:EE:FF"]
    await rig.service.connect("AA:BB:CC:DD:EE:FF")
    assert len(rig.factory_calls) == 2


@pytest.mark.parametrize("address", ["", "not an address", "AA;ATZ", "x" * 70])
async def test_connect_rejects_bad_address(rig, address):
    with pytest.raises(ObdServiceError, match="address"):
        await rig.service.connect(address)
    assert rig.sim.tx_log == []


async def test_connect_in_sim_mode_ignores_address(rig):
    result = await rig.service.connect("AA:BB")
    assert "Simulator mode: the address is ignored." in result["notes"]
    assert rig.factory_calls == [None]


# ---------------------------------------------------------------------------- reconnect


async def test_read_reconnects_once_after_link_loss(rig):
    await rig.service.status()
    rig.sim.simulate_disconnect()
    result = await rig.service.read_dtcs()
    assert result["totals"] == {"stored": 2, "pending": 1, "permanent": 1}
    assert rig.count(b"ATZ") == 2  # re-initialised once
    assert rig.factory_calls == [None]  # same transport reopened


async def test_reconnect_is_attempted_only_once(rig):
    await rig.service.status()
    original_open = rig.sim.open
    opens = []

    async def flaky_open():
        opens.append(1)
        await original_open()
        rig.sim.simulate_disconnect()  # link drops again immediately

    rig.sim.open = flaky_open
    rig.sim.simulate_disconnect()
    with pytest.raises(TransportNotConnected):
        await rig.service.read_live_data(["engine_rpm"])
    # First open: lazy connect of the closed link; second: the single retry. No third.
    assert len(opens) == 2


# ---------------------------------------------------------------------------- vehicle info / pids


async def test_vehicle_info(rig):
    info = await rig.service.vehicle_info()
    assert info["vin"] == "WA1ZZZ4M0HD000001"
    decoded = info["vin_decoded"]
    assert decoded["wmi"] == "WA1" and decoded["check_digit_valid"] is False
    assert "check_digit_note" in decoded
    assert info["ecus"]["7E8"]["calibration_ids"] == ["4M0907115C  0001"]
    assert info["ecus"]["7E8"]["cvns"] == ["1A2B3C4D"]
    assert info["ecus"]["7E8"]["ecu_name"] == "ECM-EngineControl"
    assert info["ecus"]["7E9"]["ecu_name"] == "TCM-TransmissionCtl"
    assert "vin" not in info["ecus"]["7E9"]
    assert any("0902" in n for n in info["notes"]) is False


async def test_supported_pids_walks_bitmaps_only_while_continuation_bit_set(rig):
    result = await rig.service.supported_pids()
    engine = {p["pid"]: p for p in result["ecus"]["7E8"]["pids"]}
    assert engine["0C"]["key"] == "engine_rpm" and engine["0C"]["unit"] == "rpm"
    assert "A6" in engine and not {"00", "20", "40", "60", "80", "A0"} & set(engine)
    assert [p["pid"] for p in result["ecus"]["7E9"]["pids"]] == ["01"]
    bitmaps = {f"01{base:02X}".encode() for base in range(0, 0x100, 0x20)}
    bitmap_requests = [c for c in rig.sent() if c in bitmaps]
    # The first 0100 is protocol detection; the walk stops after A0 (no C0 continuation).
    assert bitmap_requests == [b"0100", b"0100", b"0120", b"0140", b"0160", b"0180", b"01A0"]


async def test_supported_pids_stops_without_continuation(rig, monkeypatch):
    monkeypatch.setattr(rig.sim, "_engine_pid_values",
                        lambda: {0x0C: b"\x0c\x00", 0x0D: b"\x00"})
    result = await rig.service.supported_pids()
    assert [p["pid"] for p in result["ecus"]["7E8"]["pids"]] == ["0C", "0D"]
    assert b"0120" not in rig.sent()


# ---------------------------------------------------------------------------- live data


async def test_read_live_data_mixed_items(rig):
    result = await rig.service.read_live_data(
        ["engine_rpm", "0x0D", "coolant_temp", "fuel_pressure", "bogus", "0100"])
    by_request = {r["request"]: r for r in result["results"]}
    rpm = by_request["engine_rpm"]
    assert rpm["ecu"] == "7E8" and rpm["unit"] == "rpm" and 700 < rpm["value"] < 900
    assert by_request["0x0D"]["key"] == "vehicle_speed" and by_request["0x0D"]["value"] == 0
    assert by_request["coolant_temp"]["value"] == 90
    assert by_request["fuel_pressure"]["status"].startswith("no data")
    assert "unknown PID" in by_request["bogus"]["error"]
    assert "error" in by_request["0100"]
    assert result["notes"]


async def test_read_live_data_reports_other_ecus(rig):
    result = await rig.service.read_live_data(["monitor_status"])
    item = result["results"][0]
    assert item["ecu"] == "7E8" and item["other_ecus"][0]["ecu"] == "7E9"


@pytest.mark.parametrize("pids", [[], ["engine_rpm"] * 17, "engine_rpm"])
async def test_read_live_data_validates_list(rig, pids):
    with pytest.raises(ObdServiceError):
        await rig.service.read_live_data(pids)


async def test_sample_live_data_stats_and_timestamps(rig):
    result = await rig.service.sample_live_data(
        ["engine_rpm", "fuel_system_status", "nope"], duration_s=2, interval_s=0.5)
    rpm, bad, fuel = result["results"]
    assert [t for t, _ in rpm["samples"]] == [0.0, 0.5, 1.0, 1.5, 2.0]
    stats = rpm["stats"]
    assert stats["count"] == 5 and stats["min"] <= stats["mean"] <= stats["max"]
    assert 700 < stats["min"] and stats["max"] < 900
    assert fuel == {"request": "fuel_system_status", "pid": "03", "key": "fuel_system_status",
                    "note": "not numeric, use obd_read_live_data"}
    assert "unknown PID" in bad["error"]
    assert rig.count(b"0103") == 0  # a non-numeric PID is not sampled at all


async def test_sample_live_data_caps_total_samples(rig):
    result = await rig.service.sample_live_data(["engine_rpm", "vehicle_speed"], 60, 0.2)
    assert sum(len(r["samples"]) for r in result["results"]) == 600
    assert any("Capped" in n for n in result["notes"])


@pytest.mark.parametrize("duration, interval", [(0, 1), (61, 1), (10, 0.19), (-1, 1)])
async def test_sample_live_data_limits(rig, duration, interval):
    with pytest.raises(ObdServiceError):
        await rig.service.sample_live_data(["engine_rpm"], duration, interval)
    assert rig.sim.tx_log == []


# ---------------------------------------------------------------------------- DTCs / freeze frame


async def test_read_dtcs(rig):
    result = await rig.service.read_dtcs()
    assert result["mil_on"] is True
    assert result["totals"] == {"stored": 2, "pending": 1, "permanent": 1}
    engine = result["ecus"]["7E8"]
    assert [d["code"] for d in engine["stored"]] == ["P0301", "P0171"]
    assert engine["stored"][0]["description"] == "Cylinder 1 Misfire Detected"
    assert engine["stored"][0]["scope"] == "generic"
    assert [d["code"] for d in engine["pending"]] == ["P0302"]
    assert [d["code"] for d in engine["permanent"]] == ["P0301"]
    assert engine["mil_on"] is True and engine["readiness"]["ignition"] == "spark"
    assert result["ecus"]["7E9"]["stored"] == []
    json.dumps(result)


async def test_read_dtcs_manufacturer_code_has_no_description(tmp_path):
    rig = Rig(tmp_path, SimVehicle(stored_dtcs=["P1234"], pending_dtcs=[], permanent_dtcs=[]))
    entry = (await rig.service.read_dtcs())["ecus"]["7E8"]["stored"][0]
    assert entry["description"] is None and entry["scope"] == "manufacturer"
    assert "manufacturer" in entry["note"]


async def test_read_dtcs_no_data_for_a_service_is_noted(rig, monkeypatch):
    real = rig.sim._dtc_mode
    monkeypatch.setattr(rig.sim, "_dtc_mode",
                        lambda ecu, req: None if req[0] == 0x0A else real(ecu, req))
    result = await rig.service.read_dtcs()
    assert result["totals"]["permanent"] == 0
    assert any("0A" in n and "NO DATA" in n for n in result["notes"])


async def test_read_dtcs_incomplete_readiness_after_clear(tmp_path):
    rig = Rig(tmp_path, SimVehicle(readiness_complete=False))
    result = await rig.service.read_dtcs()
    assert result["ecus"]["7E8"]["readiness"]["incomplete_monitors"]


async def test_read_freeze_frame(rig):
    result = await rig.service.read_freeze_frame()
    assert result["freeze_frame"] is True
    engine = result["ecus"]["7E8"]
    assert engine["trigger_dtc"]["code"] == "P0301"
    values = {v["key"]: v["value"] for v in engine["values"]}
    assert values["engine_rpm"] == 2450 and values["vehicle_speed"] == 72
    assert values["coolant_temp"] == 83
    assert "freeze_frame_dtc" not in values
    assert len([c for c in rig.sent() if c.startswith(b"02")]) <= 1 + 7 + 32


async def test_read_freeze_frame_none(tmp_path):
    rig = Rig(tmp_path, SimVehicle(stored_dtcs=[]))
    result = await rig.service.read_freeze_frame()
    assert result == {"freeze_frame": False, "ecus": {},
                      "notes": ["No ECU has a freeze frame stored (frame 0)."]}


async def test_read_freeze_frame_caps_requests(rig, monkeypatch):
    monkeypatch.setattr(service_mod, "MAX_FREEZE_FRAME_REQUESTS", 2)
    result = await rig.service.read_freeze_frame()
    assert len(result["ecus"]["7E8"]["values"]) == 2
    assert any("Only the first 2" in n for n in result["notes"])


# ---------------------------------------------------------------------------- UDS


def header_restored(rig) -> bool:
    log = rig.sent()
    last_custom = max(i for i, c in enumerate(log) if c.startswith(b"ATSH") and c != b"ATSH7DF")
    tail = log[last_custom:]
    return b"ATSH7DF" in tail and b"ATCRA" in tail


async def test_uds_read_did(rig):
    result = await rig.service.uds_read_did("7e0", "f190")
    assert result["results"] == [{"ecu": "7E8", "did": "F190", "data": {
        "hex": "5741315A5A5A344D304844303030303031", "ascii": "WA1ZZZ4M0HD000001",
        "uint": None, "length": 17}}]
    assert header_restored(rig)


async def test_uds_read_did_negative_and_pending(rig):
    negative = await rig.service.uds_read_did("7E0", "1234")
    assert negative["results"] == [{"ecu": "7E8", "negative_response": True,
                                    "rejected_service": "22", "nrc": "31",
                                    "nrc_description": "requestOutOfRange (0x31)"}]
    pending = await rig.service.uds_read_did("7E0", 0xF18C)
    assert pending["results"][0]["data"]["ascii"] == "SIM0000001234"


async def test_uds_read_did_extended_session_returns_to_default(rig):
    result = await rig.service.uds_read_did("7E0", "F187", session="extended")
    assert result["results"][0]["data"]["ascii"] == "4M0907115C"
    log = rig.sent()
    i = log.index(b"1003")
    assert log[i:i + 3] == [b"1003", b"22F187", b"1001"]
    assert header_restored(rig)


async def test_uds_read_did_no_answer(rig):
    result = await rig.service.uds_read_did("7E5", "F190")
    assert result["results"] == []
    assert "No ECU answered at header 7E5" in result["notes"][0]


async def test_uds_header_restored_when_request_raises(rig, monkeypatch):
    await rig.service.status()
    session = rig.service.session
    real = session.request

    async def failing(req, timeout=None):
        if req.startswith("22"):
            raise ElmError("garbled answer")
        return await real(req, timeout)

    monkeypatch.setattr(session, "request", failing)
    with pytest.raises(ElmError):
        await rig.service.uds_read_did("7E0", "F190")
    assert header_restored(rig)
    assert session.header is None
    result = await rig.service.read_live_data(["monitor_status"])
    assert result["results"][0]["other_ecus"]  # functional again: both ECUs answer


async def test_uds_header_failure_forces_reinitialise(rig, monkeypatch):
    await rig.service.status()
    real = rig.sim._at
    monkeypatch.setattr(rig.sim, "_at", lambda cmd: ["?"] if cmd == "CRA7E8" else real(cmd))
    with pytest.raises(ElmError):
        await rig.service.uds_read_did("7E0", "F190")
    monkeypatch.setattr(rig.sim, "_at", real)
    atz_before = rig.count(b"ATZ")
    await rig.service.read_live_data(["engine_rpm"])
    assert rig.count(b"ATZ") == atz_before + 1


async def test_uds_read_dtcs(rig):
    confirmed = await rig.service.uds_read_dtcs("7E0")
    dtcs = confirmed["results"][0]["dtcs"]
    assert [d["dtc_hex"] for d in dtcs] == ["030100", "017100"]
    assert [d["sae_style_code"] for d in dtcs] == ["P0301", "P0171"]
    assert dtcs[0] == {"dtc_hex": "030100", "sae_style_code": "P0301", "failure_type": "00",
                       "status": "09", "status_flags": ["testFailed", "confirmedDTC"]}
    # No generic SAE description or classification is attached to UDS records.
    assert all(set(d) == {"dtc_hex", "sae_style_code", "failure_type", "status",
                          "status_flags"} for d in dtcs)
    assert next(iter(confirmed)) == "note"
    assert "manufacturer-defined" in confirmed["note"]
    assert "interpretation" in confirmed["note"]
    pending = await rig.service.uds_read_dtcs("7E0", status_mask="04")
    assert [d["sae_style_code"] for d in pending["results"][0]["dtcs"]] == ["P0302"]
    assert b"190204" in rig.sent()
    assert header_restored(rig)


@pytest.mark.parametrize("mask", [256, -1, "1FF", "G0", True, 1.5])
async def test_uds_read_dtcs_rejects_bad_mask(rig, mask):
    with pytest.raises(SafetyError):
        await rig.service.uds_read_dtcs("7E0", mask)


@pytest.mark.parametrize("call", [
    lambda s: s.uds_read_did("7E0", "F190"),
    lambda s: s.uds_read_dtcs("7E0"),
])
async def test_uds_refused_without_flag(tmp_path, call):
    rig = Rig(tmp_path, policy=Policy(allow_raw=True, allow_clear=True))
    with pytest.raises(SafetyError, match="OBDCX_ALLOW_UDS_READ"):
        await call(rig.service)
    assert rig.sim.tx_log == []


@pytest.mark.parametrize("kwargs", [
    {"ecu_header": "7E0;", "did": "F190"}, {"ecu_header": "7E", "did": "F190"},
    {"ecu_header": "7E0", "did": "F1"}, {"ecu_header": "7E0", "did": "F190", "session": "prog"},
    {"ecu_header": "7E0", "did": "F190", "response_id": "7E8\r"},
])
async def test_uds_read_did_validates_inputs(rig, kwargs):
    with pytest.raises(SafetyError):
        await rig.service.uds_read_did(**kwargs)
    assert rig.sim.tx_log == []


async def test_uds_on_29bit_vehicle(tmp_path):
    rig = Rig(tmp_path, SimVehicle(protocol="7"))
    result = await rig.service.uds_read_did("18DA10F1", "F190")
    assert result["results"][0]["ecu"] == "18DAF110"
    assert result["results"][0]["data"]["ascii"] == "WA1ZZZ4M0HD000001"
    dtcs = await rig.service.read_dtcs()
    assert "18DAF110" in dtcs["ecus"]


async def test_operations_are_serialised_by_the_lock(rig):
    did, live = await asyncio.gather(
        rig.service.uds_read_did("7E0", "F190"),
        rig.service.read_live_data(["monitor_status"]),
    )
    assert did["results"][0]["did"] == "F190"
    assert live["results"][0]["other_ecus"]  # was NOT sent while the 7E0 header was set
    log = rig.sent()
    start, end = log.index(b"ATSH7E0"), log.index(b"ATSH7DF")
    assert b"0101" not in log[start:end]


# ---------------------------------------------------------------------------- clear


async def test_clear_refused_while_engine_running(rig):
    with pytest.raises(ObdServiceError, match="engine is running"):
        await rig.service.clear_dtcs()
    assert b"04" not in rig.sent()
    assert not rig.service._tokens.has_pending


async def test_clear_two_step_happy_path(tmp_path):
    rig = Rig(tmp_path, engine_off())
    step1 = await rig.service.clear_dtcs()
    assert step1["step"] == 1 and step1["expires_in_s"] == 120
    assert step1["will_clear"] == {"stored": {"7E8": ["P0171", "P0301"]},
                                   "pending": {"7E8": ["P0302"]}}
    assert step1["permanent_codes_remain"] == {"7E8": ["P0301"]}
    assert step1["freeze_frame_present"] is True
    assert any("readiness monitors" in s for s in step1["what_is_lost"])
    assert any("emissions" in s for s in step1["what_is_lost"])
    assert b"04" not in rig.sent()  # nothing cleared in step one

    step2 = await rig.service.clear_dtcs(step1["confirm_token"])
    assert rig.count(b"04") == 1
    assert step2["cleared"] is True and step2["acknowledged_by"] == ["7E8", "7E9"]
    assert step2["before"] == step1["will_clear"]
    assert step2["after"] == {"stored": {}, "pending": {}, "permanent": {"7E8": ["P0301"]}}
    assert rig.sim.vehicle.stored_dtcs == []


async def test_clear_token_is_single_use(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    await rig.service.clear_dtcs(token)
    with pytest.raises(SafetyError, match="No clear is pending"):
        await rig.service.clear_dtcs(token)
    assert rig.count(b"04") == 1


async def test_clear_token_expires(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    rig.clock.now += 121
    with pytest.raises(SafetyError, match="expired"):
        await rig.service.clear_dtcs(token)
    assert b"04" not in rig.sent()


async def test_clear_wrong_token(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    with pytest.raises(SafetyError, match="Wrong"):
        await rig.service.clear_dtcs("0" * 16)
    with pytest.raises(SafetyError, match="No clear is pending"):
        await rig.service.clear_dtcs(token)
    assert b"04" not in rig.sent()


async def test_clear_refused_when_codes_changed(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    rig.sim.vehicle.stored_dtcs.append("P0420")
    with pytest.raises(ObdServiceError, match="codes changed"):
        await rig.service.clear_dtcs(token)
    assert b"04" not in rig.sent()


async def test_clear_refused_when_engine_started_between_steps(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    rig.sim.vehicle.engine_running = True
    with pytest.raises(ObdServiceError, match="engine is running"):
        await rig.service.clear_dtcs(token)
    assert b"04" not in rig.sent()


async def test_disconnect_invalidates_clear_token(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    await rig.service.disconnect()
    with pytest.raises(SafetyError, match="No clear is pending"):
        await rig.service.clear_dtcs(token)
    assert b"04" not in rig.sent()


async def test_clear_never_reconnects(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    rig.sim.simulate_disconnect()
    atz = rig.count(b"ATZ")
    with pytest.raises(ObdServiceError):
        await rig.service.clear_dtcs(token)
    assert rig.count(b"ATZ") == atz and not rig.sim.is_open
    assert b"04" not in rig.sent()


async def test_clear_link_lost_while_sending_reports_unknown_outcome(tmp_path, monkeypatch):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    session = rig.service.session
    real = session.request

    async def drop_on_clear(req, timeout=None, **kwargs):
        if req == "04":
            rig.sim.simulate_disconnect()
        return await real(req, timeout, **kwargs)

    monkeypatch.setattr(session, "request", drop_on_clear)
    atz = rig.count(b"ATZ")
    with pytest.raises(ObdServiceError, match="unknown"):
        await rig.service.clear_dtcs(token)
    assert rig.count(b"ATZ") == atz  # no reconnect, no retry


async def test_clear_timeout_reports_unknown_and_is_not_retried(tmp_path, monkeypatch):
    rig = Rig(tmp_path, engine_off())
    rig.service.clear_timeout_s = 0.2
    rig.service.clear_grace_s = 0.2
    token = (await rig.service.clear_dtcs())["confirm_token"]
    session = rig.service.session
    real = session.request

    async def mute_on_clear(req, timeout=None, **kwargs):
        if req == "04":
            rig.sim.unresponsive = True
        return await real(req, timeout, **kwargs)

    monkeypatch.setattr(session, "request", mute_on_clear)
    with pytest.raises(ObdServiceError, match="outcome unknown, re-read the codes"):
        await rig.service.clear_dtcs(token)
    assert rig.sim.tx_log[-1] == b"04"  # nothing sent after it to interrupt it
    assert rig.count(b"04") == 1


async def test_clear_refused_without_flag(tmp_path):
    rig = Rig(tmp_path, engine_off(), policy=Policy(allow_uds_read=True, allow_raw=True))
    with pytest.raises(SafetyError, match="OBDCX_ALLOW_CLEAR"):
        await rig.service.clear_dtcs()
    with pytest.raises(SafetyError, match="OBDCX_ALLOW_CLEAR"):
        await rig.service.clear_dtcs("whatever")
    assert rig.sim.tx_log == []


async def test_service_04_cannot_be_sent_through_the_normal_path(rig):
    await rig.service.status()
    with pytest.raises(SafetyError):
        await rig.service._send("04")
    with pytest.raises(SafetyError):
        await rig.service._request("04")
    assert b"04" not in rig.sent()


# ---------------------------------------------------------------------------- raw


async def test_send_raw_adapter_query(rig):
    result = await rig.service.send_raw("at rv")
    assert result == {"command": "ATRV", "kind": "adapter", "lines": ["13.9V"]}


async def test_send_raw_obd_request(rig):
    result = await rig.service.send_raw("01 00")
    assert [r["ecu"] for r in result["responses"]] == ["7E8", "7E9"]
    assert result["responses"][0]["payload"].startswith("4100")
    assert result["header"] == "functional"
    assert all(line.startswith("7E") for line in result["raw_lines"])


async def test_send_raw_with_header_and_negative(rig):
    result = await rig.service.send_raw("221234", header="7E0")
    assert result["responses"][0]["nrc_description"] == "requestOutOfRange (0x31)"
    assert result["raw_lines"] == ["7E8037F223100000000"]  # frame incl. padding
    assert header_restored(rig)


async def test_send_raw_returns_adapter_errors(rig):
    result = await rig.service.send_raw("0130")
    assert result["adapter_lines"] == ["NO DATA"] and "NO DATA" in result["error"]


@pytest.mark.parametrize("command, header", [
    ("ATZ", None), ("ATSP6", None), ("04", None), ("0100\r04", None), ("ATI", "7E0"),
    ("0100", "7E0;"), ("2EF19000", "7E0"),
])
async def test_send_raw_refusals_send_nothing(rig, command, header):
    with pytest.raises(SafetyError):
        await rig.service.send_raw(command, header=header)
    assert rig.sim.tx_log == []


async def test_send_raw_timeout_validation(rig):
    with pytest.raises(ObdServiceError):
        await rig.service.send_raw("ATI", timeout_s=0)
    with pytest.raises(ObdServiceError):
        await rig.service.send_raw("ATI", timeout_s=31)


# ---------------------------------------------------------------------------- scan / transcript


async def test_scan_adapters_sim_and_ble(rig, tmp_path, monkeypatch):
    result = await rig.service.scan_adapters()
    assert result["adapters"][0]["address"] == "sim"

    async def fake_discover(timeout, name_hint, *, include_all=False):
        assert (timeout, name_hint, include_all) == (5.0, "OBDLink", True)
        return [AdapterAdvert("UUID-1", "OBDLink CX", -60, True)]

    monkeypatch.setattr(BleTransport, "discover", staticmethod(fake_discover))
    svc = ObdService(ServiceConfig(sim=False, log_dir=tmp_path))
    result = await svc.scan_adapters(5, include_all=True)
    assert result["adapters"] == [{"address": "UUID-1", "name": "OBDLink CX", "rssi": -60,
                                   "advertises_cx_service": True}]
    with pytest.raises(ObdServiceError):
        await svc.scan_adapters(0.5)


async def test_transcript_jsonl(rig):
    await rig.service.read_dtcs()
    await rig.service.close()
    path = rig.service.transcript.path
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert lines[0] == {**lines[0], "op": "read_dtcs", "event": "start"}
    datetime.fromisoformat(lines[0]["ts"])
    tx = [e["text"] for e in lines if e.get("dir") == "tx" and e["op"] == "read_dtcs"]
    assert {"ATZ", "0100", "0101", "03", "07", "0A"} <= set(tx)
    assert any(e.get("dir") == "rx" and "7E8" in e["text"] for e in lines)
    assert lines[-1]["event"] == "end"
    assert len(list(path.parent.glob("transcript-*.jsonl"))) == 1


async def test_transcript_records_errors(tmp_path):
    rig = Rig(tmp_path, SimVehicle(ignition_on=False))
    with pytest.raises(VehicleNotResponding):
        await rig.service.read_dtcs()
    events = [json.loads(line) for line in rig.service.transcript.path.read_text().splitlines()]
    assert events[-1]["event"] == "error" and "VehicleNotResponding" in events[-1]["error"]


async def test_unwritable_log_dir_does_not_break_tools(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    rig = Rig(blocker / "logs")
    result = await rig.service.read_live_data(["engine_rpm"])
    assert result["results"][0]["value"] > 0


# ---------------------------------------------------------------------------- review fixes


def no_addressing_sent(rig) -> bool:
    return not any(c.startswith((b"ATSH", b"ATCRA", b"ATCP")) for c in rig.sent())


def with_module(**kw) -> SimVehicle:
    """The default car plus a manufacturer module on 0x713 answering on 0x77D."""
    vehicle = SimVehicle(**kw)
    vehicle.ecus.append(SimEcu("GW", "Gateway", 0x713, 0x13, "module", response_id_11=0x77D))
    vehicle.uds_dids[(0x713, 0xF187)] = b"4M0907468  "
    return vehicle


# F1: only diagnostic CAN ids, refused calls transmit nothing.


@pytest.mark.parametrize("call", [
    lambda s: s.uds_read_did("0C9", "0000"),
    lambda s: s.uds_read_did("7F8", "F190"),
    lambda s: s.uds_read_did("000", "F190"),
    lambda s: s.uds_read_did("6FF", "F190"),
    lambda s: s.uds_read_did("7E8", "F190"),
    lambda s: s.uds_read_did("7FF", "F190"),
    lambda s: s.uds_read_did("0CF00400", "F190"),
    lambda s: s.uds_read_dtcs("0C9"),
    lambda s: s.send_raw("1003", header="000"),
    lambda s: s.send_raw("0100", header="0C9"),
    lambda s: s.send_raw("0100", header="0CF00400"),
    lambda s: s.send_raw("22F190", header="7F8"),
    # response ids out of range
    lambda s: s.uds_read_did("7E0", "F190", response_id="6FF"),
    lambda s: s.uds_read_did("7E0", "F190", response_id="800"),
    lambda s: s.uds_read_did("7E0", "F190", response_id="000"),
    lambda s: s.uds_read_did("7E0", "F190", response_id="18DAF110"),
    lambda s: s.uds_read_dtcs("18DA10F1", response_id="18DA10F1"),
])
async def test_non_diagnostic_ids_are_refused_before_anything_is_sent(rig, call):
    with pytest.raises(SafetyError, match="Refused|must be"):
        await call(rig.service)
    assert rig.sim.tx_log == []


@pytest.mark.parametrize("header, allowed", [
    ("6FF", False), ("700", True), ("7DE", True), ("7DF", True), ("7E0", True),
    ("7E7", True), ("7E8", False), ("7FF", False),
])
async def test_raw_header_boundaries(rig, header, allowed):
    if not allowed:
        with pytest.raises(SafetyError, match="not a diagnostic request id"):
            await rig.service.send_raw("0100", header=header)
        assert rig.sim.tx_log == []
        return
    result = await rig.service.send_raw("0100", header=header)
    assert result["header"] == header
    assert f"ATSH{header}".encode() in rig.sent()
    assert header == "7DF" or header_restored(rig)


@pytest.mark.parametrize("call", [
    lambda s: s.send_raw("0902", header="18DA10F1"),
    lambda s: s.uds_read_did("18DA10F1", "F190"),
    lambda s: s.uds_read_dtcs("18DA10F1"),
])
async def test_29bit_header_on_11bit_car_is_refused_without_addressing(rig, call):
    with pytest.raises(SafetyError, match="11-bit CAN"):
        await call(rig.service)
    assert no_addressing_sent(rig)
    assert b"0902" not in rig.sent() and not any(c[:2] in (b"22", b"19") for c in rig.sent())


async def test_11bit_header_on_29bit_car_is_refused_without_addressing(tmp_path):
    rig = Rig(tmp_path, SimVehicle(protocol="7"))
    with pytest.raises(SafetyError, match="29-bit CAN"):
        await rig.service.uds_read_did("7E0", "F190")
    assert no_addressing_sent(rig) and b"22F190" not in rig.sent()


async def test_oem_id_uses_wildcard_filter_and_reports_the_responder(tmp_path):
    rig = Rig(tmp_path, with_module())
    result = await rig.service.uds_read_did("713", "F187")
    assert result["request_header"] == "713" and result["response_filter"] == "7XX"
    assert result["responders"] == ["77D"]
    assert result["results"] == [{"ecu": "77D", "did": "F187", "data": {
        "hex": "344D303930373436382020", "ascii": "4M0907468", "uint": None, "length": 11}}]
    assert any("answered on 77D" in n for n in result["notes"])
    log = rig.sent()
    start = log.index(b"ATSH713")
    assert log[start:start + 5] == [
        b"ATSH713", b"ATFCSH713", b"ATFCSD300000", b"ATFCSM1", b"ATCRA7XX"]
    assert header_restored(rig)
    assert log[log.index(b"ATSH7DF") - 1] == b"ATFCSM0"  # flow control back to automatic


async def test_oem_id_with_explicit_response_id(tmp_path):
    rig = Rig(tmp_path, with_module())
    result = await rig.service.uds_read_did("713", "F187", response_id="77D")
    assert result["response_filter"] == "77D" and result["responders"] == ["77D"]
    assert b"ATCRA77D" in rig.sent()


# F4: UDS is physically addressed only.


@pytest.mark.parametrize("call", [
    lambda s: s.uds_read_did("7DF", "F190"),
    lambda s: s.uds_read_did("18DB33F1", "F190"),
    lambda s: s.uds_read_dtcs("7DF"),
    lambda s: s.uds_read_dtcs("18DB33F1"),
    lambda s: s.send_raw("22F190"),
    lambda s: s.send_raw("1003"),
    lambda s: s.send_raw("1902FF"),
    lambda s: s.send_raw("3E00"),
    lambda s: s.send_raw("22F190", header="7DF"),
    lambda s: s.send_raw("1001", header="7DF"),
    lambda s: s.send_raw("3E00", header="18DB33F1"),
    lambda s: s.send_raw("22F190", header=""),
])
async def test_uds_with_functional_addressing_is_refused_and_sends_nothing(rig, call):
    with pytest.raises(SafetyError, match="physically addressed"):
        await call(rig.service)
    assert rig.sim.tx_log == []


async def test_raw_obd_services_may_use_functional_or_physical_headers(rig):
    assert (await rig.service.send_raw("0100"))["header"] == "functional"
    functional = await rig.service.send_raw("0100", header="7DF")
    assert {r["ecu"] for r in functional["responses"]} == {"7E8", "7E9"}
    physical = await rig.service.send_raw("0100", header="7E1")
    assert [r["ecu"] for r in physical["responses"]] == ["7E9"]
    assert physical["response_filter"] == "7E9"


async def test_header_tools_refuse_on_a_non_can_session(tmp_path):
    transport = ScriptedTransport(dict(LEGACY_SCRIPT))
    service = ObdService(ServiceConfig(sim=True, log_dir=tmp_path), policy=ALL,
                         transport_factory=lambda a: transport, default_timeout=0.2)
    with pytest.raises(SafetyError, match="unknown or not CAN"):
        await service.send_raw("0100", header="7E0")
    with pytest.raises(SafetyError, match="unknown or not CAN"):
        await service.uds_read_did("7E0", "F190")
    assert not any(w.startswith((b"ATSH", b"ATCRA", b"22")) for w in transport.writes)


# F5: legacy (non-CAN) codes accumulate over several messages.


async def test_legacy_codes_are_accumulated_across_messages(tmp_path):
    transport = ScriptedTransport(dict(LEGACY_SCRIPT))
    service = ObdService(ServiceConfig(sim=True, log_dir=tmp_path), policy=ALL,
                         transport_factory=lambda a: transport, default_timeout=0.2)
    result = await service.read_dtcs()
    stored = [c["code"] for c in result["ecus"]["10"]["stored"]]
    assert stored == ["P0301", "P0171", "P0172", "P0302", "P0300"]
    assert result["totals"]["stored"] == 5 and result["mil_on"] is True


# F3: the clear is never interrupted and never repeated.


async def test_clear_with_late_prompt_is_sent_exactly_once(tmp_path):
    # Equivalent of the reviewer's cr_repeat.py: the adapter executes 04 at once, but its
    # prompt reaches the host after the clear timeout.
    rig = Rig(tmp_path, engine_off())
    rig.service.clear_timeout_s = 0.05
    rig.service.clear_grace_s = 2.0
    token = (await rig.service.clear_dtcs())["confirm_token"]
    rig.sim.late_output["04"] = 0.3
    result = await rig.service.clear_dtcs(token)
    assert result["cleared"] is True
    assert rig.count(b"04") == 1 and b"" not in rig.sent()
    assert rig.sim.vehicle.clear_count == 1


async def test_clear_without_prompt_reports_unknown_and_next_call_resyncs(tmp_path):
    rig = Rig(tmp_path, engine_off())
    rig.service.clear_timeout_s = 0.05
    rig.service.clear_grace_s = 0.1
    token = (await rig.service.clear_dtcs())["confirm_token"]
    rig.sim.busy_for["04"] = math.inf  # the adapter never finishes on its own
    with pytest.raises(ObdServiceError, match="outcome unknown, re-read the codes"):
        await rig.service.clear_dtcs(token)
    assert rig.sim.tx_log[-1] == b"04"  # nothing was transmitted to interrupt it
    count = len(rig.sim.tx_log)
    result = await rig.service.read_dtcs()  # next op: space (discarded) + ATI, then reset
    assert rig.sim.tx_log[count:count + 2] == [b"ATI", b"ATZ"]
    assert result["totals"]["stored"] == 0
    assert rig.count(b"04") == 1 and b"" not in rig.sent()
    assert rig.sim.vehicle.clear_count == 1


# F7: clear execute refuses on an unclean adapter state; tokens are case-insensitive.


async def test_clear_token_is_case_insensitive(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    result = await rig.service.clear_dtcs(f" {token.upper()} ")
    assert result["cleared"] is True and rig.count(b"04") == 1


async def test_clear_execute_refused_when_session_needs_reinit(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    rig.service._needs_reinit = True
    count = len(rig.sim.tx_log)
    with pytest.raises(ObdServiceError, match="obd_status.*clear flow again"):
        await rig.service.clear_dtcs(token)
    assert len(rig.sim.tx_log) == count  # nothing on the wire
    assert b"04" not in rig.sent()


async def test_clear_execute_refused_while_a_custom_header_is_set(tmp_path):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    await rig.service.session.set_header("7E0")
    count = len(rig.sim.tx_log)
    with pytest.raises(ObdServiceError, match="re-initialised"):
        await rig.service.clear_dtcs(token)
    assert len(rig.sim.tx_log) == count and b"04" not in rig.sent()


# F2: sampling output stays bounded.


async def test_sampling_duplicates_of_a_non_numeric_pid(rig):
    result = await rig.service.sample_live_data(["monitor_status"] * 16, 60, 0.2)
    assert len(json.dumps(result)) < 100_000
    [item] = result["results"]
    assert item["note"] == "not numeric, use obd_read_live_data"
    assert any("Duplicate" in n for n in result["notes"])
    assert rig.count(b"0101") == 0


async def test_sampling_more_than_8_distinct_pids_is_refused(rig):
    pids = ["04", "05", "06", "07", "0B", "0C", "0D", "0E", "0F", "10", "11", "1F", "21",
            "2F", "31", "33"]
    with pytest.raises(ObdServiceError, match="At most 8 distinct PIDs"):
        await rig.service.sample_live_data(pids, 60, 0.2)
    assert rig.sim.tx_log == []


async def test_sampling_8_pids_caps_total_samples_and_size(rig):
    pids = ["04", "05", "06", "07", "0B", "0C", "0D", "0E"] + ["0C"] * 8
    result = await rig.service.sample_live_data(pids, 60, 0.2)
    total = sum(len(r.get("samples", [])) for r in result["results"])
    assert total <= 600
    assert len(json.dumps(result)) < 100_000
    assert any("75 rounds instead of 301" in n for n in result["notes"])


# P2: mismatched answers are discarded, echoes are checked.


async def test_stale_stored_codes_are_not_shown_as_pending(rig):
    await rig.service.status()
    rig.sim.inject_lines["07"] = ["7E8064302030101710000"]  # stale 43 answer before 07's
    result = await rig.service.read_dtcs()
    pending = [c["code"] for c in result["ecus"]["7E8"]["pending"]]
    assert pending == ["P0302"]


async def test_uds_did_echo_mismatch_is_an_error(rig):
    await rig.service.status()
    rig.sim.inject_lines["22F190"] = ["7E80662F18741424300"]  # 62 F1 87 'ABC'
    result = await rig.service.uds_read_did("7E0", "F190")
    errors = [r for r in result["results"] if "error" in r]
    good = [r for r in result["results"] if "did" in r]
    assert len(errors) == 1 and "DID F187 instead of F190" in errors[0]["error"]
    assert [r["did"] for r in good] == ["F190"]


async def test_live_data_pid_echo_mismatch_is_reported_after_the_real_value(rig):
    await rig.service.status()
    rig.sim.inject_lines["010C"] = ["7E803410D0000000000"]  # 41 0D 00: speed, not rpm
    [item] = (await rig.service.read_live_data(["engine_rpm"]))["results"]
    assert item["ecu"] == "7E8" and 700 < item["value"] < 900
    assert "instead of 0C" in item["other_ecus"][0]["error"]


# F6: adapter reset mid-session.


async def test_adapter_reset_is_reinitialised_and_read_retried_once(rig):
    await rig.service.status()
    rig.sim._state = _AdapterState(protocol="0")  # silent reset (LV RESET while cranking)
    atz = rig.count(b"ATZ")
    result = await rig.service.read_live_data(["engine_rpm"])
    assert 700 < result["results"][0]["value"] < 900
    assert rig.count(b"ATZ") == atz + 1
    again = await rig.service.read_live_data(["engine_rpm"])
    assert again["results"][0]["value"] > 0 and rig.count(b"ATZ") == atz + 1


async def test_adapter_reset_during_status_recovers(rig):
    await rig.service.status()
    rig.sim._state = _AdapterState(protocol="0")
    status = await rig.service.status()
    assert status["vehicle"]["responding"] is True and "error" not in status


async def test_adapter_reset_is_never_retried_for_the_clear(tmp_path, monkeypatch):
    rig = Rig(tmp_path, engine_off())
    token = (await rig.service.clear_dtcs())["confirm_token"]
    real = rig.sim._obd
    monkeypatch.setattr(rig.sim, "_obd",
                        lambda c: ["LV RESET"] if c == "04" else real(c))
    atz = rig.count(b"ATZ")
    with pytest.raises(ObdServiceError, match="unknown"):
        await rig.service.clear_dtcs(token)
    assert rig.count(b"04") == 1 and rig.count(b"ATZ") == atz
    assert rig.service._needs_reinit


# P5: a fixed protocol is tried, not saved.


async def test_fixed_protocol_config_uses_attp(tmp_path):
    sim = SimTransport()
    service = ObdService(ServiceConfig(sim=True, log_dir=tmp_path, protocol="6"), policy=ALL,
                         transport_factory=lambda a: sim, default_timeout=0.5)
    await service.status()
    assert b"ATTP6" in sim.tx_log and not any(c.startswith(b"ATSP") for c in sim.tx_log)
