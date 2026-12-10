"""obd_explain_module_faults: profiles, offline dictionary matching, status reporting, read
outcomes. Everything runs against the simulator with synthetic codes and synthetic
definitions; no vehicle, network or commercial dataset is used."""

import json
from importlib import resources

import pytest
from mcp import Client

from obdlink_cx_mcp.obd import faults
from obdlink_cx_mcp.obd.faults import (
    CODE_FORMAT_ISO14229_3BYTE as FMT,
)
from obdlink_cx_mcp.obd.faults import (
    FaultDictionary,
    FaultDictionaryError,
    interpret,
    load_bundled_dictionary,
    status_view,
)
from obdlink_cx_mcp.safety import Policy, SafetyError
from obdlink_cx_mcp.server import build_server
from obdlink_cx_mcp.service import ObdService, ServiceConfig
from obdlink_cx_mcp.sim import SimEcu, SimTransport, SimVehicle

AUDI = "audi-mlbevo-5f"
OTHER = "synthetic-bmw-test"  # a second manufacturer profile id used only in tests
SYNTHETIC = {"permitted": True, "basis": "synthetic test data written for this repository"}
IDS = {"asam_dataset": "EV_SYNTH_TEST", "asam_version": "001001"}


def source(sid, profile, definitions, applies_to=None, **extra):
    return {"id": sid, "title": f"Synthetic {sid}", "version": "1", "profile": profile,
            "code_format": FMT, "redistribution": SYNTHETIC,
            "applies_to": applies_to if applies_to is not None else {}, "definitions": definitions,
            **extra}


def dictionary(*sources) -> FaultDictionary:
    return FaultDictionary.from_dict({"format": 1, "dictionary_version": "test-1",
                                      "sources": list(sources)})


SYNTH_DICT = dictionary(
    source("audi-ds", AUDI, {"0A0001": "Synthetic Audi fault one",
                             "0a0002": "Synthetic Audi fault two"},
           {"asam_dataset": "EV_SYNTH_TEST", "asam_version": ["001001", "001002"]}),
    source("audi-generic", AUDI, {"0A0003": "Synthetic Audi fault three"}),
    source("bmw-ds", OTHER, {"0A0001": "Synthetic BMW fault one"},
           {"part_number": "SYNTH-1"}),
)

RECORDS = [("0A0001", 0x09), ("0A0002", 0x09), ("0A0003", 0x09), ("0A0004", 0x08)]


# ---------------------------------------------------------------------------- pure layer


def test_status_view_reports_unsupported_bits_as_unknown():
    view = status_view(0x08, availability=0x09)
    assert view["currently_failing"] is False and view["confirmed"] is True
    assert view["status_flags"]["pendingDTC"] is None  # bit 2 not in availability mask
    assert status_view(0x09, availability=0x00)["confirmed"] is None


def test_each_profile_gets_only_its_own_definition():
    audi = interpret("0A0001", FMT, AUDI, IDS, SYNTH_DICT)
    bmw = interpret("0A0001", FMT, OTHER, {"part_number": "SYNTH-1"}, SYNTH_DICT)
    assert [d["description"] for d in audi["definitions"]] == ["Synthetic Audi fault one"]
    assert [d["description"] for d in bmw["definitions"]] == ["Synthetic BMW fault one"]
    assert audi["match"] == bmw["match"] == "exact"
    unknown = interpret("0A0001", FMT, "toyota-unrecognised", IDS, SYNTH_DICT)
    assert unknown["match"] == "unknown" and unknown["definitions"] == []


def test_exact_cites_source_and_needs_every_required_identifier():
    exact = interpret("0A0001", FMT, AUDI, IDS, SYNTH_DICT)
    definition = exact["definitions"][0]
    assert exact["match"] == "exact"
    assert definition["source"] == {"id": "audi-ds", "title": "Synthetic audi-ds", "version": "1"}
    assert "asam_dataset=EV_SYNTH_TEST" in definition["reason"]
    for name in IDS:
        partial = {k: v for k, v in IDS.items() if k != name}
        result = interpret("0A0001", FMT, AUDI, partial, SYNTH_DICT)
        assert result["match"] == "candidate"
        assert result["definitions"][0]["missing_identifiers"] == [name]


def test_mismatch_and_missing_criteria_give_candidates():
    other_version = interpret("0A0001", FMT, AUDI, {**IDS, "asam_version": "009999"},
                              SYNTH_DICT)
    assert other_version["match"] == "candidate"
    assert "'009999'" in other_version["definitions"][0]["reason"]
    no_criteria = interpret("0A0003", FMT, AUDI, IDS, SYNTH_DICT)
    assert no_criteria["match"] == "candidate"
    assert "names no ECU applicability" in no_criteria["definitions"][0]["reason"]


def test_code_format_and_full_raw_value_must_match():
    assert interpret("0A0001", "other_format", AUDI, IDS, SYNTH_DICT)["match"] == "unknown"
    assert interpret("0A0100", FMT, AUDI, IDS, SYNTH_DICT)["match"] == "unknown"
    assert interpret("0a0002", FMT, AUDI, IDS, SYNTH_DICT)["match"] == "exact"


def test_exact_outranks_candidate_for_the_same_code():
    both = dictionary(source("loose", AUDI, {"0A0001": "loose"}),
                      source("strict", AUDI, {"0A0001": "strict"}, {"asam_version": "001001"}))
    result = interpret("0A0001", FMT, AUDI, IDS, both)
    assert result["match"] == "exact"
    assert [d["description"] for d in result["definitions"]] == ["strict"]


@pytest.mark.parametrize("change", [
    {"redistribution": None},
    {"redistribution": {"permitted": False, "basis": "x"}},
    {"redistribution": {"permitted": True, "basis": ""}},
    {"definitions": {"A0001": "five digits"}},
    {"definitions": {"0A0001": ""}},
    {"applies_to": {"asam_version": []}},
])
def test_dictionary_rejects_bad_sources(change):
    bad = {**source("bad", AUDI, {"0A0001": "x"}), **change}
    with pytest.raises(FaultDictionaryError):
        dictionary(bad)


def test_bundled_dictionary_only_holds_redistributable_sources():
    raw = json.loads(resources.files("obdlink_cx_mcp.obd")
                     .joinpath("fault_definitions.json").read_text("utf-8"))
    bundled = load_bundled_dictionary()  # validation enforces redistribution rights
    assert raw["format"] == faults.DICTIONARY_FORMAT and bundled.version
    for src in raw["sources"]:
        assert src["redistribution"]["permitted"] is True and src["redistribution"]["basis"]


# ---------------------------------------------------------------------------- service


def mmi_vehicle(records=RECORDS, availability=0xFF, ids=True) -> SimVehicle:
    vehicle = SimVehicle(engine_running=False)
    vehicle.ecus.append(SimEcu("MMI", "InfoElectronics", 0x773, 0x5F, "module",
                               response_id_11=0x7DD))
    vehicle.uds_dids[(0x773, 0xF187)] = b"SYNTH0035025"
    vehicle.uds_dids[(0x773, 0xF189)] = b"0001"
    if ids:
        vehicle.uds_dids[(0x773, 0xF19E)] = b"EV_SYNTH_TEST"
        vehicle.uds_dids[(0x773, 0xF1A2)] = b"001001"
    vehicle.uds_dtc_records[0x773] = list(records)
    vehicle.uds_dtc_availability[0x773] = availability
    return vehicle


UDS = Policy(allow_uds_read=True)


def service(tmp_path, vehicle, fault_dictionary=SYNTH_DICT, policy=UDS):
    sim = SimTransport(vehicle)
    svc = ObdService(ServiceConfig(sim=True, log_dir=tmp_path), policy=policy,
                     transport_factory=lambda _a: sim, default_timeout=0.5,
                     fault_dictionary=fault_dictionary)
    return svc, sim


def reported(fault: dict) -> dict:
    return {k: v for k, v in fault.items() if k != "interpretation"}


async def test_replays_four_synthetic_records(tmp_path):
    svc, sim = service(tmp_path, mmi_vehicle())
    result = await svc.explain_module_faults(AUDI)
    assert result["profile"]["id"] == AUDI and result["responders"] == ["7DD"]
    faults_by_code = {f["raw_code"]: f for f in result["faults"]}
    assert list(faults_by_code) == ["0A0001", "0A0002", "0A0003", "0A0004"]
    for code in ("0A0001", "0A0002", "0A0003"):
        f = faults_by_code[code]
        assert f["currently_failing"] is True and f["confirmed"] is True and f["status"] == "09"
    assert faults_by_code["0A0004"]["currently_failing"] is False
    assert faults_by_code["0A0004"]["confirmed"] is True
    assert [faults_by_code[c]["interpretation"]["match"] for c in faults_by_code] == [
        "exact", "exact", "candidate", "unknown"]
    assert faults_by_code["0A0003"]["interpretation"]["definitions"][0]["description"] == \
        "Synthetic Audi fault three"
    assert all(f["native_subcode"] is None for f in result["faults"])
    assert result["outcome"] == "faults_with_unknown_codes"
    defs = result["coverage"]["definitions"]
    assert (defs["exact"], defs["candidate"], defs["unknown"]) == (2, 1, 1)
    assert defs["dictionary_version"] == "test-1"
    module = result["coverage"]["module_read"]
    assert module["faults"] == {"status": "ok", "count": 4, "status_availability_mask": "FF"}
    assert module["identification"]["read"]["asam_dataset"] == {"did": "F19E",
                                                                "value": "EV_SYNTH_TEST"}
    assert b"190209" in sim.tx_log and b"ATSH773" in sim.tx_log

    # What the ECU reported does not depend on the lookup.
    svc2, _ = service(tmp_path, mmi_vehicle(), fault_dictionary=dictionary())
    empty = await svc2.explain_module_faults(AUDI)
    assert [reported(f) for f in empty["faults"]] == [reported(f) for f in result["faults"]]


async def test_empty_dictionary_returns_every_fault_as_unknown(tmp_path):
    svc, _ = service(tmp_path, mmi_vehicle(), fault_dictionary=dictionary())
    result = await svc.explain_module_faults(AUDI)
    assert [f["raw_code"] for f in result["faults"]] == [c for c, _ in RECORDS]
    assert [f["status"] for f in result["faults"]] == ["09", "09", "09", "08"]
    assert all(f["interpretation"]["match"] == "unknown" for f in result["faults"])
    assert result["outcome"] == "faults_with_unknown_codes"


async def test_missing_identifier_prevents_exact_and_is_reported(tmp_path):
    vehicle = mmi_vehicle()
    del vehicle.uds_dids[(0x773, 0xF1A2)]
    svc, _ = service(tmp_path, vehicle)
    result = await svc.explain_module_faults(AUDI)
    first = result["faults"][0]["interpretation"]
    assert first["match"] == "candidate"
    assert first["definitions"][0]["missing_identifiers"] == ["asam_version"]
    missing = result["coverage"]["module_read"]["identification"]["missing"]
    asam = next(m for m in missing if m["name"] == "asam_version")
    assert asam == {"name": "asam_version", "did": "F1A2",
                    "reason": "requestOutOfRange (0x31)"}
    assert len(result["faults"]) == 4
    assert any("Identification is incomplete" in n for n in result["notes"])


async def test_leading_zeros_and_unknown_status_bits_are_preserved(tmp_path):
    svc, _ = service(tmp_path, mmi_vehicle(records=[("000014", 0x09)], availability=0x09))
    fault = (await svc.explain_module_faults(AUDI))["faults"][0]
    assert fault["raw_code"] == "000014"
    assert fault["status_flags"]["pendingDTC"] is None
    assert fault["status_flags"]["testFailed"] is True


async def test_zero_faults(tmp_path):
    svc, _ = service(tmp_path, mmi_vehicle(records=[]))
    result = await svc.explain_module_faults(AUDI)
    assert result["outcome"] == "no_faults" and result["faults"] == []
    assert result["coverage"]["module_read"]["faults"]["status"] == "ok"


@pytest.mark.parametrize(("nrc", "outcome"), [
    (0x11, "read_unsupported"), (0x12, "read_unsupported"), (0x7F, "read_unsupported"),
    (0x22, "read_failed"),
])
async def test_negative_fault_read_outcomes(tmp_path, monkeypatch, nrc, outcome):
    svc, sim = service(tmp_path, mmi_vehicle())
    real = sim._uds
    monkeypatch.setattr(sim, "_uds", lambda ecu, req: [bytes([0x7F, 0x19, nrc])]
                        if req[0] == 0x19 else real(ecu, req))
    result = await svc.explain_module_faults(AUDI)
    assert result["outcome"] == outcome and result["faults"] == []
    assert result["coverage"]["module_read"]["faults"]["status"] == outcome[5:]


async def test_no_answer_is_a_failed_read(tmp_path):
    svc, _ = service(tmp_path, SimVehicle(engine_running=False))  # no module at 773
    result = await svc.explain_module_faults(AUDI)
    assert result["outcome"] == "read_failed"
    assert "No ECU answered at header 773" in result["coverage"]["module_read"]["faults"]["detail"]
    assert len(result["coverage"]["module_read"]["identification"]["missing"]) == 6


async def test_unrecognised_profile_reads_module_without_definitions(tmp_path):
    svc, sim = service(tmp_path, mmi_vehicle())
    result = await svc.explain_module_faults("toyota-unknown", ecu_header="773",
                                             response_id="7DD")
    assert result["profile"] == {"id": "toyota-unknown", "recognized": False}
    assert all(f["interpretation"]["match"] == "unknown" for f in result["faults"])
    assert len(result["faults"]) == 4
    assert not any(c.startswith(b"22") for c in sim.tx_log)  # no identification without one


async def test_unrecognised_profile_without_header_is_refused(tmp_path):
    svc, sim = service(tmp_path, mmi_vehicle())
    with pytest.raises(SafetyError, match="Known profiles: audi-mlbevo-5f"):
        await svc.explain_module_faults("toyota-unknown")
    assert sim.tx_log == []


async def test_refused_without_uds_flag(tmp_path):
    svc, sim = service(tmp_path, mmi_vehicle(), policy=Policy())
    with pytest.raises(SafetyError, match="OBDCX_ALLOW_UDS_READ"):
        await svc.explain_module_faults(AUDI)
    assert sim.tx_log == []


async def test_mcp_tool_end_to_end(tmp_path):
    svc, _ = service(tmp_path, mmi_vehicle())
    async with Client(build_server(svc)) as client:
        result = await client.call_tool("obd_explain_module_faults", {"profile": AUDI})
    assert not result.is_error
    assert result.structured_content["outcome"] == "faults_with_unknown_codes"
    assert len(result.structured_content["faults"]) == 4


# ---------------------------------------------------------------------------- review fixes


async def test_unrecognised_profile_ignores_a_source_filed_under_its_id(tmp_path):
    svc, _ = service(tmp_path, mmi_vehicle())
    result = await svc.explain_module_faults(OTHER, ecu_header="773", response_id="7DD")
    assert result["profile"]["recognized"] is False
    assert all(f["interpretation"]["match"] == "unknown" for f in result["faults"])
    assert result["coverage"]["definitions"]["sources"] == []


@pytest.mark.parametrize("header", ["773", " 0x773"])
async def test_header_equal_to_profile_keeps_profile_response_id(tmp_path, header):
    svc, _ = service(tmp_path, mmi_vehicle())
    result = await svc.explain_module_faults(AUDI, ecu_header=header)
    assert result["response_filter"] == "7DD"


def test_source_profile_ids_are_case_insensitive():
    mixed = dictionary(source("mixed", "Audi-MLBEVO-5F", {"0A0001": "mixed case"}))
    assert interpret("0A0001", FMT, AUDI, IDS, mixed)["match"] == "candidate"
