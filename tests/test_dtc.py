"""Tests for obd/dtc.py: J2012 DTC decoding/classification and J1979 PID 01 monitors."""

from __future__ import annotations

import random

import pytest

from obdlink_cx_mcp.obd.dtc import (
    DTC_DESCRIPTIONS,
    classify_dtc,
    decode_dtc,
    decode_monitor_status,
    describe_dtc,
    parse_dtcs,
)


def h(s: str) -> bytes:
    return bytes.fromhex(s.replace(" ", ""))


# --------------------------------------------------------------------------- decode_dtc


@pytest.mark.parametrize(
    ("b1", "b2", "code"),
    [
        (0x03, 0x01, "P0301"),
        (0x01, 0x71, "P0171"),
        (0x04, 0x20, "P0420"),
        (0xC1, 0x00, "U0100"),   # 11 00 0001 -> U, 0, 1
        (0x41, 0x23, "C0123"),   # 01 00 0001 -> C, 0, 1
        (0x81, 0x23, "B0123"),   # 10 00 0001 -> B, 0, 1
        (0x11, 0x23, "P1123"),   # 00 01 0001 -> P, 1, 1
        (0x21, 0x87, "P2187"),
        (0x3F, 0xFF, "P3FFF"),
        (0xFF, 0xFF, "U3FFF"),
        (0x0A, 0xBC, "P0ABC"),
        (0xD0, 0x01, "U1001"),
    ],
)
def test_decode_dtc(b1: int, b2: int, code: str) -> None:
    assert decode_dtc(b1, b2) == code


@pytest.mark.parametrize(("b1", "b2"), [(256, 0), (0, 256), (-1, 0), (0, -1)])
def test_decode_dtc_rejects_out_of_range(b1: int, b2: int) -> None:
    with pytest.raises(ValueError):
        decode_dtc(b1, b2)


# --------------------------------------------------------------------------- parse_dtcs


def test_parse_dtcs_can_two_codes() -> None:
    assert parse_dtcs(h("43 02 03 01 01 71")) == ["P0301", "P0171"]


def test_parse_dtcs_can_no_codes() -> None:
    assert parse_dtcs(h("43 00")) == []
    assert parse_dtcs(h("43")) == []


def test_parse_dtcs_other_services() -> None:
    assert parse_dtcs(h("47 01 03 02")) == ["P0302"]
    assert parse_dtcs(h("4A 01 03 01")) == ["P0301"]


def test_parse_dtcs_count_larger_than_data_never_reads_past_end() -> None:
    assert parse_dtcs(h("43 05 03 01")) == ["P0301"]


def test_parse_dtcs_count_smaller_than_data_uses_count() -> None:
    assert parse_dtcs(h("43 01 03 01 01 71")) == ["P0301"]


def test_parse_dtcs_skips_zero_padding_and_odd_tail() -> None:
    assert parse_dtcs(h("43 03 03 01 00 00 01 71")) == ["P0301", "P0171"]
    assert parse_dtcs(h("43 02 03 01 01")) == ["P0301"]


def test_parse_dtcs_network_and_chassis_codes() -> None:
    assert parse_dtcs(h("43 03 C1 00 41 23 81 23")) == ["U0100", "C0123", "B0123"]


def test_parse_dtcs_non_can() -> None:
    # Legacy protocols: no count byte, 3 pairs per frame, zero padded
    assert parse_dtcs(h("43 03 01 01 71 00 00"), can=False) == ["P0301", "P0171"]
    assert parse_dtcs(h("43 00 00 00 00 00 00"), can=False) == []
    assert parse_dtcs(h("43"), can=False) == []


def test_parse_dtcs_count_byte_matters() -> None:
    # Same bytes give different results in the two forms: the CAN count byte is not a DTC
    assert parse_dtcs(h("43 01 03 01")) == ["P0301"]
    assert parse_dtcs(h("43 01 03 01"), can=False) == ["P0103"]


@pytest.mark.parametrize("payload", ["", "41 02 03 01", "7F 03 11", "44"])
def test_parse_dtcs_rejects(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_dtcs(h(payload))


def test_parse_dtcs_fuzz_only_value_error() -> None:
    rng = random.Random(7)
    for _ in range(3000):
        payload = bytes([rng.choice([0x43, 0x47, 0x4A, 0x41])]) + bytes(
            rng.randrange(256) for _ in range(rng.randint(0, 9))
        )
        for can in (True, False):
            try:
                codes = parse_dtcs(payload, can=can)
            except ValueError:
                assert payload[0] == 0x41
                continue
            assert len(codes) <= (len(payload) - 1) // 2


# --------------------------------------------------------------------------- classify_dtc


@pytest.mark.parametrize(
    ("code", "system", "scope", "area"),
    [
        ("P0301", "powertrain", "generic", "ignition system or misfire"),
        ("P0171", "powertrain", "generic", "fuel and air metering"),
        ("P0201", "powertrain", "generic", "fuel and air metering (injector circuit)"),
        ("P0420", "powertrain", "generic", "auxiliary emission controls"),
        ("P0505", "powertrain", "generic",
         "vehicle speed control, idle control system and auxiliary inputs"),
        ("P0601", "powertrain", "generic", "computer and output circuits"),
        ("P0700", "powertrain", "generic", "transmission"),
        ("P0900", "powertrain", "generic", "transmission"),
        ("P0A80", "powertrain", "generic", "hybrid propulsion"),
        ("P2187", "powertrain", "generic", "fuel and air metering and auxiliary emission controls"),
        ("P2300", "powertrain", "generic", "ignition system or misfire"),
        ("P1234", "powertrain", "manufacturer", None),
        ("P3000", "powertrain", "manufacturer", None),
        ("P3300", "powertrain", "manufacturer", None),
        ("P3400", "powertrain", "generic", None),
        ("P3900", "powertrain", "generic", None),
        ("C0123", "chassis", "generic", None),
        ("C1234", "chassis", "manufacturer", None),
        ("C2234", "chassis", "manufacturer", None),
        ("B0123", "body", "generic", None),
        ("B1000", "body", "manufacturer", None),
        ("B2000", "body", "manufacturer", None),
        ("U0100", "network", "generic", "network communication"),
        ("U0001", "network", "generic", "network electrical"),
        ("U0300", "network", "generic", "network software"),
        ("U0400", "network", "generic", "network data"),
        ("U1000", "network", "manufacturer", None),
        ("U2000", "network", "manufacturer", None),
        ("U3000", "network", "generic", None),
    ],
)
def test_classify_dtc(code: str, system: str, scope: str, area: str | None) -> None:
    c = classify_dtc(code)
    assert (c["system"], c["scope"], c["area"]) == (system, scope, area)
    assert c["code"] == code


def test_classify_dtc_notes() -> None:
    assert "manufacturer" in classify_dtc("P1234")["note"]
    assert "reserved" in classify_dtc("B3000")["note"]
    assert classify_dtc("P0301")["note"] is None


def test_classify_dtc_normalises_case_and_space() -> None:
    assert classify_dtc(" p0301 ")["code"] == "P0301"


@pytest.mark.parametrize("bad", ["P4000", "X0100", "P030", "P03011", "", "P03G1"])
def test_classify_dtc_rejects_malformed(bad: str) -> None:
    with pytest.raises(ValueError):
        classify_dtc(bad)


def test_classify_dtc_rejects_non_string() -> None:
    with pytest.raises(TypeError):
        classify_dtc(301)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- describe_dtc


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("P0300", "Random/Multiple Cylinder Misfire Detected"),
        ("P0301", "Cylinder 1 Misfire Detected"),
        ("P0306", "Cylinder 6 Misfire Detected"),
        ("P0312", "Cylinder 12 Misfire Detected"),
        ("P0171", "System Too Lean (Bank 1)"),
        ("P0174", "System Too Lean (Bank 2)"),
        ("P0172", "System Too Rich (Bank 1)"),
        ("P0420", "Catalyst System Efficiency Below Threshold (Bank 1)"),
        ("P0430", "Catalyst System Efficiency Below Threshold (Bank 2)"),
        ("P0128",
         "Coolant Thermostat (Coolant Temperature Below Thermostat Regulating Temperature)"),
        ("P0442", "Evaporative Emission Control System Leak Detected (small leak)"),
        ("P0455", "Evaporative Emission Control System Leak Detected (gross leak)"),
        ("P0456", "Evaporative Emission Control System Leak Detected (very small leak)"),
        ("P0500", "Vehicle Speed Sensor Malfunction"),
        ("P0101", "Mass or Volume Air Flow Circuit Range/Performance Problem"),
        ("P0117", "Engine Coolant Temperature Circuit Low Input"),
        ("P0136", "O2 Sensor Circuit Malfunction (Bank 1 Sensor 2)"),
        ("P0141", "O2 Sensor Heater Circuit Malfunction (Bank 1 Sensor 2)"),
        ("P0155", "O2 Sensor Heater Circuit Malfunction (Bank 2 Sensor 1)"),
        ("P0201", "Injector Circuit Malfunction - Cylinder 1"),
        ("P0270", "Cylinder 4 Injector Circuit Low"),
        ("P0296", "Cylinder 12 Contribution/Balance"),
        ("P0355", "Ignition Coil E Primary/Secondary Circuit Malfunction"),
        ("P0736", "Reverse Incorrect Ratio"),
        ("P0765", "Shift Solenoid D Malfunction"),
        ("U0100", 'Lost Communication With ECM/PCM "A"'),
        ("p0301", "Cylinder 1 Misfire Detected"),
    ],
)
def test_describe_dtc_known(code: str, text: str) -> None:
    assert describe_dtc(code) == text


@pytest.mark.parametrize("code", ["P1234", "P0313X", "garbage", "", "P0999", "B1000", "U1000"])
def test_describe_dtc_unknown_returns_none(code: str) -> None:
    assert describe_dtc(code) is None


def test_describe_dtc_non_string_returns_none() -> None:
    assert describe_dtc(None) is None  # type: ignore[arg-type]


def test_description_table_contains_only_generic_codes() -> None:
    assert len(DTC_DESCRIPTIONS) > 250
    for code, text in DTC_DESCRIPTIONS.items():
        c = classify_dtc(code)  # also validates the code format
        assert c["scope"] == "generic", code
        assert text and text == text.strip(), code


# --------------------------------------------------------------------------- monitors


def test_monitor_status_mil_on_three_codes_spark() -> None:
    # A=83: MIL on, 3 DTCs. B=07: continuous monitors available and complete, spark.
    # C=65: catalyst, evap, O2 sensor, O2 heater available. D=04: evap NOT complete.
    ms = decode_monitor_status(h("83 07 65 04"))
    assert ms.mil_on is True
    assert ms.dtc_count == 3
    assert ms.ignition == "spark"
    m = ms.monitors
    assert m["misfire"] == {"available": True, "complete": True}
    assert m["fuel_system"] == {"available": True, "complete": True}
    assert m["components"] == {"available": True, "complete": True}
    assert m["catalyst"] == {"available": True, "complete": True}
    assert m["evaporative_system"] == {"available": True, "complete": False}
    assert m["oxygen_sensor"] == {"available": True, "complete": True}
    assert m["oxygen_sensor_heater"] == {"available": True, "complete": True}
    assert m["heated_catalyst"] == {"available": False, "complete": None}
    assert m["egr_vvt_system"] == {"available": False, "complete": None}
    assert ms.incomplete_monitors == ["evaporative_system"]
    assert "nmhc_catalyst" not in m


def test_monitor_status_mil_off_no_codes() -> None:
    ms = decode_monitor_status(h("00 07 E5 00"))
    assert ms.mil_on is False and ms.dtc_count == 0
    assert ms.incomplete_monitors == []


def test_monitor_status_dtc_count_uses_seven_bits() -> None:
    assert decode_monitor_status(h("FF 00 00 00")).dtc_count == 127
    assert decode_monitor_status(h("7F 00 00 00")).mil_on is False


def test_monitor_status_compression_ignition() -> None:
    # B = 08 (compression) | 07 (continuous available) | 10 (misfire incomplete) = 1F
    # C = E3: NMHC cat, NOx/SCR, exhaust gas sensor, PM filter, EGR/VVT.
    # D = 40: PM filter incomplete
    ms = decode_monitor_status(h("00 1F E3 40"))
    assert ms.ignition == "compression"
    m = ms.monitors
    assert m["misfire"] == {"available": True, "complete": False}
    assert m["nmhc_catalyst"] == {"available": True, "complete": True}
    assert m["nox_scr_aftertreatment"] == {"available": True, "complete": True}
    assert m["exhaust_gas_sensor"] == {"available": True, "complete": True}
    assert m["pm_filter"] == {"available": True, "complete": False}
    assert m["egr_vvt_system"] == {"available": True, "complete": True}
    assert m["boost_pressure"] == {"available": False, "complete": None}
    assert "catalyst" not in m and "evaporative_system" not in m
    assert sorted(ms.incomplete_monitors) == ["misfire", "pm_filter"]


def test_monitor_status_unavailable_monitor_ignores_incomplete_bit() -> None:
    ms = decode_monitor_status(h("00 70 00 FF"))  # nothing available, all incomplete bits set
    assert all(v == {"available": False, "complete": None} for v in ms.monitors.values())
    assert ms.incomplete_monitors == []


def test_monitor_status_to_dict_is_plain() -> None:
    d = decode_monitor_status(h("83 07 65 04")).to_dict()
    assert d["mil_on"] is True and d["dtc_count"] == 3
    assert d["incomplete_monitors"] == ["evaporative_system"]


def test_monitor_status_short_data() -> None:
    with pytest.raises(ValueError):
        decode_monitor_status(h("83 07 65"))
