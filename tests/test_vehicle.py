"""Tests for obd/vehicle.py: service 09 parsers and VIN structure decoding."""

from __future__ import annotations

import random

import pytest

from obdlink_cx_mcp.obd.vehicle import (
    decode_vin_basics,
    parse_calibration_ids,
    parse_cvns,
    parse_ecu_name,
    parse_vin,
)

VIN = "1M8GDM9AXKP042788"  # textbook VIN with check digit X


def h(s: str) -> bytes:
    return bytes.fromhex(s.replace(" ", ""))


# --------------------------------------------------------------------------- parse_vin


def test_parse_vin_can_form() -> None:
    assert parse_vin(h("49 02 01") + VIN.encode()) == VIN


def test_parse_vin_missing_count_byte() -> None:
    assert parse_vin(h("49 02") + VIN.encode()) == VIN


@pytest.mark.parametrize("pad", ["00", "00 00 00", "FF FF FF", "01 00 00 00"])
def test_parse_vin_leading_padding(pad: str) -> None:
    assert parse_vin(h("49 02") + h(pad) + VIN.encode()) == VIN


def test_parse_vin_trailing_nulls() -> None:
    assert parse_vin(h("49 02 01") + VIN.encode() + h("00 00")) == VIN


def test_parse_vin_legacy_concatenated_frames() -> None:
    # Non-CAN: five 7-byte messages 49 02 <n> + 4 data bytes; first has 3 bytes padding
    data = b"\x00\x00\x00" + VIN.encode()
    payload = b"".join(
        bytes([0x49, 0x02, n + 1]) + data[4 * n:4 * n + 4] for n in range(5)
    )
    assert len(payload) == 35
    assert parse_vin(payload) == VIN


def test_parse_vin_from_iso_tp_reassembly() -> None:
    # The CAN frames an ECU sends for 09 02 (11-bit, headers on):
    #   7E8 10 14 49 02 01 31 4D 38   first frame, total length 0x14 = 20
    #   7E8 21 47 44 4D 39 41 58 4B   consecutive frame 1
    #   7E8 22 50 30 34 32 37 38 38   consecutive frame 2
    ff = h("10 14 49 02 01 31 4D 38")
    cf1 = h("21 47 44 4D 39 41 58 4B")
    cf2 = h("22 50 30 34 32 37 38 38")
    total = ((ff[0] & 0x0F) << 8) | ff[1]
    payload = (ff[2:] + cf1[1:] + cf2[1:])[:total]
    assert parse_vin(payload) == VIN


@pytest.mark.parametrize(
    "body",
    [
        "1M8GDM9AXKP04278O",   # contains O
        "1M8GDM9AXKP04278",    # 16 characters
        "1M8GDM9AXKP042788X",  # 18 characters
        "",
    ],
)
def test_parse_vin_implausible_returns_none(body: str) -> None:
    assert parse_vin(h("49 02 01") + body.encode()) is None


def test_parse_vin_two_candidates_is_ambiguous() -> None:
    assert parse_vin(h("49 02 01") + VIN.encode() + b"\x00" + VIN.encode()) is None


@pytest.mark.parametrize("payload", ["", "49", "41 02 01", "49 04 01"])
def test_parse_vin_rejects(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_vin(h(payload))


# --------------------------------------------------------------------------- CALID / CVN / ECU name


def test_parse_calibration_ids_single() -> None:
    item = b"4M0907115C" + b"\x00" * 6
    assert parse_calibration_ids(h("49 04 01") + item) == ["4M0907115C"]


def test_parse_calibration_ids_two_and_no_count() -> None:
    a = b"CAL-A-0001".ljust(16, b"\x00")
    b = b"1234567890ABCDEF"
    assert parse_calibration_ids(h("49 04 02") + a + b) == ["CAL-A-0001", "1234567890ABCDEF"]
    assert parse_calibration_ids(h("49 04") + a + b) == ["CAL-A-0001", "1234567890ABCDEF"]


def test_parse_calibration_ids_empty_and_partial() -> None:
    assert parse_calibration_ids(h("49 04 00")) == []
    assert parse_calibration_ids(h("49 04 01") + b"\x00" * 16) == []
    assert parse_calibration_ids(h("49 04 01") + b"ABC") == ["ABC"]


def test_parse_cvns() -> None:
    assert parse_cvns(h("49 06 01 12 34 AB CD")) == ["1234ABCD"]
    assert parse_cvns(h("49 06 02 12 34 AB CD 00 00 00 01")) == ["1234ABCD", "00000001"]
    assert parse_cvns(h("49 06 12 34 AB CD")) == ["1234ABCD"]  # no count byte
    assert parse_cvns(h("49 06 01 12 34")) == []               # partial item ignored
    assert parse_cvns(h("49 06")) == []


def test_parse_ecu_name() -> None:
    raw = b"ECM\x00" + b"-" + b"EngineControl".ljust(15, b"\x00")
    assert len(raw) == 20
    assert parse_ecu_name(h("49 0A 01") + raw) == "ECM-EngineControl"
    assert parse_ecu_name(h("49 0A") + raw) == "ECM-EngineControl"
    assert parse_ecu_name(h("49 0A 01") + b"\x00" * 20) is None
    assert parse_ecu_name(h("49 0A 01")) is None


@pytest.mark.parametrize(
    ("fn", "payload"),
    [
        (parse_calibration_ids, "49 06 01"),
        (parse_cvns, "49 04 01"),
        (parse_ecu_name, "49 02 01"),
        (parse_ecu_name, "4A 0A"),
        (parse_cvns, "49"),
    ],
)
def test_mode09_parsers_reject_wrong_type(fn, payload: str) -> None:
    with pytest.raises(ValueError):
        fn(h(payload))


def test_mode09_fuzz_only_value_error() -> None:
    rng = random.Random(99)
    for _ in range(2000):
        payload = bytes([0x49, rng.choice([0x02, 0x04, 0x06, 0x0A])]) + bytes(
            rng.randrange(256) for _ in range(rng.randint(0, 40))
        )
        for fn in (parse_vin, parse_calibration_ids, parse_cvns, parse_ecu_name):
            try:
                fn(payload)
            except ValueError:
                pass


# --------------------------------------------------------------------------- decode_vin_basics


def test_vin_basics_north_american_valid() -> None:
    # Check digit by hand: transliterated values x weights
    # 1*8 + M4*7 + 8*6 + G7*5 + D4*4 + M4*3 + 9*2 + A1*10 + X*0 + K2*9 + P7*8
    # + 0*7 + 4*6 + 2*5 + 7*4 + 8*3 + 8*2 = 351; 351 % 11 = 10 -> "X"
    d = decode_vin_basics(VIN)
    assert d["wmi"] == "1M8"
    assert d["vds"] == "GDM9AX"
    assert d["vis"] == "KP042788"
    assert d["region"] == "North America"
    assert d["check_digit_valid"] is True
    assert d["check_digit_expected"] == "X"
    assert d["manufacturer"] is None  # 1M8 not in the small certain table
    # K = 1989 / 2019; position 7 '9' is numeric -> 1980-2009 cycle
    assert d["model_year_candidates"] == [1989, 2019]
    assert d["model_year"] == 1989
    assert "numeric" in d["model_year_rule"]


def test_vin_basics_north_american_letter_in_position_7() -> None:
    d = decode_vin_basics("5YJ3E1EA0JF000001")
    assert d["manufacturer"] == "Tesla"
    assert d["model_year_candidates"] == [1988, 2018]
    assert d["model_year"] == 2018
    assert "letter" in d["model_year_rule"]


def test_vin_basics_bad_check_digit_detected() -> None:
    d = decode_vin_basics("1M8GDM9A1KP042788")
    assert d["check_digit_valid"] is False
    assert d["check_digit_expected"] == "X"


def test_vin_basics_european_no_year_pick() -> None:
    # W6*8 + A1*7 + 1*6 + Z9*5 + Z9*4 + Z9*3 + 4*2 + M4*10 + 0*0 + H8*9 + D4*8 + 1*2
    # = 323; 323 % 11 = 4, but position 9 is '0': invalid (normal for EU VINs)
    d = decode_vin_basics("WA1ZZZ4M0HD000001")
    assert d["manufacturer"] == "Audi (SUV)"
    assert d["region"] == "Europe"
    assert d["check_digit_valid"] is False
    assert d["check_digit_expected"] == "4"
    assert "European" in d["check_digit_note"]
    assert d["model_year_candidates"] == [1987, 2017]
    assert d["model_year"] is None  # NA position-7 rule must not be applied


def test_vin_basics_numeric_year_code_and_lowercase() -> None:
    d = decode_vin_basics("1hgcm82633a004352")
    assert d["vin"] == "1HGCM82633A004352"
    assert d["manufacturer"] == "Honda (USA)"
    assert d["model_year_candidates"] == [2003, 2033]
    assert d["model_year"] == 2003


def test_vin_basics_invalid_year_code() -> None:
    d = decode_vin_basics("1M8GDM9AXUP042788")  # U is never a year code
    assert d["model_year_candidates"] == []
    assert d["model_year"] is None


def test_vin_basics_forbidden_letters() -> None:
    d = decode_vin_basics("1M8GDM9AXKP04278O")
    assert d["valid_characters"] is False
    assert d["invalid_characters"] == ["O"]
    assert d["check_digit_valid"] is None


@pytest.mark.parametrize("bad", ["", "1M8GDM9AXKP04278", "1M8GDM9AXKP0427888", "1M8GDM9AXKP0427-8"])
def test_vin_basics_rejects_bad_length_or_chars(bad: str) -> None:
    with pytest.raises(ValueError):
        decode_vin_basics(bad)
