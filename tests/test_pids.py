"""Tests for obd/pids.py. Expected values are worked by hand from SAE J1979 formulas."""

from __future__ import annotations

import random
import re

import pytest

from obdlink_cx_mcp.obd.pids import (
    PIDS,
    PIDS_BY_KEY,
    decode_pid,
    decode_supported_pids,
    parse_mode01,
    parse_mode02,
    resolve_pid,
)


def h(s: str) -> bytes:
    return bytes.fromhex(s.replace(" ", ""))


def value(pid: int, data_hex: str):
    return decode_pid(pid, h(data_hex))["value"]


# --------------------------------------------------------------------------- formulas


@pytest.mark.parametrize(
    ("pid", "data", "expected"),
    [
        (0x0C, "1A F8", 1726.0),          # 0x1AF8 = 6904 / 4
        (0x0C, "00 00", 0.0),
        (0x0C, "FF FF", 16383.75),        # 65535 / 4
        (0x05, "7B", 83),                 # 123 - 40
        (0x05, "00", -40),
        (0x0F, "3C", 20),                 # 60 - 40
        (0x46, "3C", 20),
        (0x5C, "82", 90),                 # 130 - 40
        (0x0D, "32", 50),                 # km/h
        (0x10, "01 F4", 5.0),             # 500 / 100 g/s
        (0x10, "FF FF", 655.35),
        (0x06, "80", 0.0),                # (128 - 128) * 100 / 128
        (0x06, "90", 12.5),               # 16 * 100 / 128
        (0x06, "00", -100.0),
        (0x07, "FF", 99.22),              # 127 * 100 / 128 = 99.21875
        (0x08, "70", -12.5),
        (0x09, "A0", 25.0),
        (0x2D, "80", 0.0),                # EGR error uses the trim formula
        (0x04, "FF", 100.0),              # A * 100 / 255
        (0x04, "80", 50.2),               # 128 * 100 / 255 = 50.196
        (0x11, "00", 0.0),
        (0x2F, "33", 20.0),               # 51 * 100 / 255
        (0x0A, "64", 300),                # 3 * A kPa
        (0x0B, "65", 101),
        (0x33, "65", 101),
        (0x0E, "00", -64.0),              # A / 2 - 64
        (0x0E, "80", 0.0),
        (0x0E, "94", 10.0),
        (0x1F, "01 2C", 300),             # seconds
        (0x21, "00 0A", 10),              # km with MIL on
        (0x31, "01 00", 256),
        (0x4D, "00 3C", 60),
        (0x4E, "01 00", 256),
        (0x30, "05", 5),
        (0x22, "03 E8", 79.0),            # 1000 * 0.079 kPa
        (0x23, "00 64", 1000),            # 100 * 10 kPa
        (0x59, "01 F4", 5000),            # 500 * 10 kPa
        (0x42, "34 BC", 13.5),            # 13500 / 1000 V
        (0x43, "00 FF", 100.0),           # 255 * 100 / 255
        (0x44, "80 00", 1.0),             # 32768 * 2 / 65536
        (0x44, "40 00", 0.5),
        (0x32, "00 64", 25.0),            # 100 / 4 Pa
        (0x32, "FF FC", -1.0),            # signed: -4 / 4 Pa
        (0x53, "4E 20", 100.0),           # 20000 / 200 kPa
        (0x3C, "11 94", 410.0),           # 4500 / 10 - 40 degC
        (0x3F, "01 90", 0.0),             # 400 / 10 - 40
        (0x5D, "68 80", -1.0),            # 26752 / 128 - 210
        (0x5D, "69 00", 0.0),             # 26880 / 128 - 210
        (0x5E, "00 C8", 10.0),            # 200 / 20 L/h
        (0xA6, "00 01 E2 40", 12345.6),   # 123456 / 10 km
        (0x50, "1E 00 00 00", 300),       # A * 10 g/s
    ],
)
def test_scalar_formulas(pid: int, data: str, expected) -> None:
    assert value(pid, data) == pytest.approx(expected)


def test_rpm_full_result_dict() -> None:
    out = decode_pid(0x0C, h("1AF8"))
    assert out == {
        "pid": "0C",
        "key": "engine_rpm",
        "description": "Engine speed",
        "value": 1726.0,
        "unit": "rpm",
        "raw": "1AF8",
    }


def test_narrow_o2_sensor() -> None:
    assert value(0x14, "B4 80") == {"voltage": 0.9, "short_term_fuel_trim": 0.0}
    # B = FF: sensor not used in trim calculation
    assert value(0x1B, "14 FF") == {"voltage": 0.1, "short_term_fuel_trim": None}


def test_wideband_o2_voltage_and_current() -> None:
    assert value(0x24, "80 00 80 00") == {"equivalence_ratio": 1.0, "voltage": 4.0}
    assert value(0x2B, "40 00 20 00") == {"equivalence_ratio": 0.5, "voltage": 1.0}
    # current = (256C + D) / 256 - 128 mA
    assert value(0x34, "80 00 80 00") == {"equivalence_ratio": 1.0, "current_ma": 0.0}
    assert value(0x34, "80 00 81 00") == {"equivalence_ratio": 1.0, "current_ma": 1.0}
    assert value(0x3B, "80 00 7F 00") == {"equivalence_ratio": 1.0, "current_ma": -1.0}


def test_secondary_o2_trim_banks() -> None:
    assert value(0x55, "90 70") == {"bank_1": 12.5, "bank_3": -12.5}
    assert value(0x58, "80 80") == {"bank_2": 0.0, "bank_4": 0.0}


def test_max_values_pid_4f() -> None:
    assert value(0x4F, "02 05 64 0A") == {
        "max_equivalence_ratio": 2,
        "max_o2_sensor_voltage_v": 5,
        "max_o2_sensor_current_ma": 100,
        "max_intake_map_kpa": 100,
    }


# --------------------------------------------------------------------------- bit encoded


def test_fuel_system_status() -> None:
    assert value(0x03, "02 00") == {
        "fuel_system_1": "closed loop: using oxygen sensor feedback",
        "fuel_system_2": "not present",
    }
    v = value(0x03, "01 04")
    assert v["fuel_system_1"].startswith("open loop: insufficient engine temperature")
    assert v["fuel_system_2"].startswith("open loop: engine load")
    assert value(0x03, "03 00")["fuel_system_1"] == "unknown (0x03)"


def test_secondary_air_status() -> None:
    assert value(0x12, "04") == "from the outside atmosphere or off"
    assert value(0x12, "01") == "upstream of first catalytic converter"
    assert value(0x12, "03") == "unknown (0x03)"


def test_o2_sensors_present_layouts() -> None:
    # 0x33 = bits 0, 1, 4, 5
    assert value(0x13, "33") == ["B1S1", "B1S2", "B2S1", "B2S2"]
    assert value(0x1D, "33") == ["B1S1", "B1S2", "B3S1", "B3S2"]
    assert value(0x13, "80") == ["B2S4"]
    assert value(0x1D, "80") == ["B4S2"]
    assert value(0x13, "00") == []


def test_obd_standard_and_fuel_type() -> None:
    assert value(0x1C, "06") == "EOBD (Europe)"
    assert value(0x1C, "01") == "OBD-II as defined by the CARB"
    assert "unlisted" in value(0x1C, "FA")
    assert value(0x51, "01") == "Gasoline"
    assert value(0x51, "04") == "Diesel"
    assert value(0x51, "08") == "Electric"
    assert "unknown" in value(0x51, "7F")


def test_aux_input_status() -> None:
    assert value(0x1E, "01") == {"pto_active": True}
    assert value(0x1E, "00") == {"pto_active": False}


def test_monitor_status_pid01_via_decode_pid() -> None:
    v = value(0x01, "83 07 65 04")
    assert v["mil_on"] is True
    assert v["dtc_count"] == 3
    assert v["ignition"] == "spark"
    assert v["monitors"]["evaporative_system"] == {"available": True, "complete": False}
    assert v["incomplete_monitors"] == ["evaporative_system"]


def test_monitor_status_this_cycle_drops_reserved_byte_a() -> None:
    v = value(0x41, "FF 07 01 01")
    assert "mil_on" not in v and "dtc_count" not in v
    assert v["monitors"]["catalyst"] == {"enabled": True, "complete": False}
    assert v["monitors"]["egr_vvt_system"] == {"enabled": False, "complete": None}
    assert "available" not in str(v["monitors"])
    assert "catalyst" in v["incomplete_monitors"]
    assert "byte B bit 3" in v["note"] and "PID 01" in v["note"]


def test_monitor_status_pid01_keeps_available_fields() -> None:
    v = value(0x01, "81 07 01 01")
    assert v["mil_on"] is True and v["dtc_count"] == 1
    assert v["monitors"]["catalyst"] == {"available": True, "complete": False}
    assert "note" not in v


def test_freeze_frame_dtc_pid02() -> None:
    assert value(0x02, "03 01") == "P0301"
    assert value(0x02, "00 00") is None


# --------------------------------------------------------------------------- bitmaps


def test_supported_pids_classic_example() -> None:
    # BE 1F A8 13 is the classic J1979 example response to 01 00
    assert decode_supported_pids(0x00, h("BE1FA813")) == [
        0x01, 0x03, 0x04, 0x05, 0x06, 0x07, 0x0C, 0x0D, 0x0E, 0x0F,
        0x10, 0x11, 0x13, 0x15, 0x1C, 0x1F, 0x20,
    ]


def test_supported_pids_bases_and_edges() -> None:
    assert decode_supported_pids(0x20, h("80000001")) == [0x21, 0x40]
    assert decode_supported_pids(0xA0, h("04000000")) == [0xA6]
    assert decode_supported_pids(0x40, h("00000000")) == []
    assert decode_supported_pids(0x00, h("80")) == [0x01]  # short data: decode what exists
    with pytest.raises(ValueError):
        decode_supported_pids(0x10, h("FFFFFFFF"))
    assert value(0x00, "80000001") == ["01", "20"]
    assert value(0xA0, "04000000") == ["A6"]


# --------------------------------------------------------------------------- decode_pid edges


def test_decode_pid_unknown_pid_returns_raw_only() -> None:
    out = decode_pid(0x54, h("1234"))
    assert out["value"] is None
    assert out["raw"] == "1234"
    assert out["pid"] == "54"
    assert out["key"] == "pid_54"


def test_decode_pid_short_data_reports_error() -> None:
    out = decode_pid(0x0C, h("1A"))
    assert out["value"] is None
    assert out["raw"] == "1A"
    assert "expected 2" in out["error"]


def test_decode_pid_extra_bytes_ignored() -> None:
    assert value(0x0D, "32 00 00") == 50


def test_decode_pid_rejects_out_of_range_pid() -> None:
    with pytest.raises(ValueError):
        decode_pid(0x100, b"\x00")


# --------------------------------------------------------------------------- parse_mode01


def test_parse_mode01_multi_pid() -> None:
    assert parse_mode01(h("41 0C 1A F8 0D 32 05 7B")) == {
        0x0C: h("1AF8"),
        0x0D: h("32"),
        0x05: h("7B"),
    }


def test_parse_mode01_single_pid() -> None:
    assert parse_mode01(h("41 10 01 F4")) == {0x10: h("01F4")}


def test_parse_mode01_unknown_first_pid_takes_remainder() -> None:
    assert parse_mode01(h("41 54 01 02 03")) == {0x54: h("010203")}


def test_parse_mode01_stops_at_unknown_later_pid() -> None:
    assert parse_mode01(h("41 0C 1A F8 54 01 02 0D 32")) == {0x0C: h("1AF8")}


def test_parse_mode01_truncated() -> None:
    # first PID truncated: keep what is there (decode_pid will flag it)
    assert parse_mode01(h("41 0C 1A")) == {0x0C: h("1A")}
    # later PID truncated: stop, keep earlier ones
    assert parse_mode01(h("41 0D 32 0C 1A")) == {0x0D: h("32")}
    assert parse_mode01(h("41 0D 32 0C")) == {0x0D: h("32")}


def test_parse_mode01_bitmap_response() -> None:
    assert parse_mode01(h("41 00 BE 1F A8 13")) == {0x00: h("BE1FA813")}


@pytest.mark.parametrize("payload", ["", "41", "43 0C 1A F8", "7F 01 12"])
def test_parse_mode01_rejects(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_mode01(h(payload))


# --------------------------------------------------------------------------- parse_mode02


def test_parse_mode02_freeze_frame_dtc() -> None:
    parsed = parse_mode02(h("42 02 00 03 01"))
    assert parsed == {0x02: (0, h("0301"))}
    assert decode_pid(0x02, parsed[0x02][1])["value"] == "P0301"


def test_parse_mode02_no_freeze_frame() -> None:
    parsed = parse_mode02(h("42 02 00 00 00"))
    assert decode_pid(0x02, parsed[0x02][1])["value"] is None


def test_parse_mode02_multi_pid() -> None:
    assert parse_mode02(h("42 0C 00 1A F8 0D 00 32")) == {
        0x0C: (0, h("1AF8")),
        0x0D: (0, h("32")),
    }


def test_parse_mode02_unknown_and_truncated() -> None:
    assert parse_mode02(h("42 54 01 AA BB")) == {0x54: (1, h("AABB"))}
    assert parse_mode02(h("42 0C 00")) == {0x0C: (0, b"")}
    assert parse_mode02(h("42 0D 00 32 0C")) == {0x0D: (0, h("32"))}


@pytest.mark.parametrize("payload", ["", "42", "42 0C", "41 0C 00 1A F8"])
def test_parse_mode02_rejects(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_mode02(h(payload))


# --------------------------------------------------------------------------- resolve_pid


@pytest.mark.parametrize("ref", ["engine_rpm", " ENGINE_RPM ", "0C", "0c", "0x0C", "0X0c", "c", 12])
def test_resolve_pid_forms(ref) -> None:
    assert resolve_pid(ref).pid == 0x0C


def test_resolve_pid_numeric_string_is_hex() -> None:
    assert resolve_pid("10").key == "maf_rate"
    assert resolve_pid("5").key == "coolant_temp"
    assert resolve_pid("A6").key == "odometer"


@pytest.mark.parametrize("ref", ["nope", "0x54", 0x54, 300, -1, "123", "", "0x", True])
def test_resolve_pid_unknown(ref) -> None:
    with pytest.raises(KeyError):
        resolve_pid(ref)


def test_resolve_pid_error_message_is_helpful() -> None:
    with pytest.raises(KeyError, match="engine_rpm"):
        resolve_pid("rpm_engine")


# --------------------------------------------------------------------------- table hygiene


def test_table_keys_are_unique_snake_case_and_consistent() -> None:
    assert len(PIDS) == len(PIDS_BY_KEY)
    for pid, pdef in PIDS.items():
        assert pdef.pid == pid
        assert re.fullmatch(r"[a-z][a-z0-9_]*", pdef.key), pdef.key
        assert PIDS_BY_KEY[pdef.key] is pdef
        assert 1 <= pdef.length <= 4
        assert pdef.description


def test_table_covers_required_pids() -> None:
    required = {0x00, 0x01, 0x03, 0x04, 0x05, 0x0C, 0x0D, 0x0F, 0x10, 0x11, 0x1F,
                0x20, 0x21, 0x2F, 0x31, 0x33, 0x40, 0x42, 0x46, 0x51, 0x5C, 0x5E, 0xA6,
                0x60, 0x80, 0xA0, 0xC0}
    assert required <= set(PIDS)


@pytest.mark.parametrize("fill", [0x00, 0xFF, 0x7F, 0x80])
def test_every_pid_decodes_extreme_bytes(fill: int) -> None:
    for pid, pdef in PIDS.items():
        out = decode_pid(pid, bytes([fill]) * pdef.length)
        assert "error" not in out, (pid, out)
        if not (pid == 0x02 and fill == 0):
            assert out["value"] is not None, (pid, fill)


def test_random_payloads_never_raise_other_than_value_error() -> None:
    rng = random.Random(1234)
    for _ in range(3000):
        n = rng.randint(0, 12)
        payload = bytes([rng.choice([0x41, 0x42])]) + bytes(rng.randrange(256) for _ in range(n))
        for fn in (parse_mode01, parse_mode02):
            try:
                parsed = fn(payload)
            except ValueError:
                continue
            for pid, item in parsed.items():
                data = item[1] if isinstance(item, tuple) else item
                decode_pid(pid, data)
