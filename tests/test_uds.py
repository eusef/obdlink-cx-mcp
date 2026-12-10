"""Tests for obd/uds.py: ISO 14229-1 negative responses, DIDs and DTC reports."""

from __future__ import annotations

import random

import pytest

from obdlink_cx_mcp.obd.uds import (
    DTC_STATUS_BITS,
    NRC_NAMES,
    decode_dtc_status,
    describe_nrc,
    format_did_data,
    parse_negative,
    parse_read_did,
    parse_uds_dtcs,
)


def h(s: str) -> bytes:
    return bytes.fromhex(s.replace(" ", ""))


# --------------------------------------------------------------------------- NRCs


@pytest.mark.parametrize(
    ("nrc", "name"),
    [
        (0x10, "generalReject"),
        (0x11, "serviceNotSupported"),
        (0x12, "subFunctionNotSupported"),
        (0x13, "incorrectMessageLengthOrInvalidFormat"),
        (0x22, "conditionsNotCorrect"),
        (0x31, "requestOutOfRange"),
        (0x33, "securityAccessDenied"),
        (0x35, "invalidKey"),
        (0x78, "requestCorrectlyReceived-ResponsePending"),
        (0x7E, "subFunctionNotSupportedInActiveSession"),
        (0x7F, "serviceNotSupportedInActiveSession"),
    ],
)
def test_nrc_names(nrc: int, name: str) -> None:
    assert NRC_NAMES[nrc] == name
    assert describe_nrc(nrc) == f"{name} (0x{nrc:02X})"


def test_required_nrcs_present() -> None:
    required = {0x10, 0x11, 0x12, 0x13, 0x14, 0x21, 0x22, 0x24, 0x25, 0x26, 0x31, 0x33,
                0x35, 0x36, 0x37, 0x70, 0x71, 0x72, 0x73, 0x78, 0x7E, 0x7F}
    assert required <= set(NRC_NAMES)


def test_describe_unknown_nrc() -> None:
    assert describe_nrc(0x99) == "unknown NRC 0x99"
    assert describe_nrc(0x05) == "unknown NRC 0x05"


# --------------------------------------------------------------------------- parse_negative


def test_parse_negative() -> None:
    assert parse_negative(h("7F 22 31")) == (0x22, 0x31)
    assert parse_negative(h("7F 19 78 00")) == (0x19, 0x78)  # extra bytes tolerated
    assert parse_negative(h("62 F1 90 41")) is None
    assert parse_negative(h("41")) is None


@pytest.mark.parametrize("payload", ["", "7F", "7F 22"])
def test_parse_negative_malformed(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_negative(h(payload))


# --------------------------------------------------------------------------- read DID


def test_parse_read_did_vin() -> None:
    vin = b"WA1ZZZ4M0HD000001"
    assert parse_read_did(h("62 F1 90") + vin) == (0xF190, vin)


def test_parse_read_did_empty_data() -> None:
    assert parse_read_did(h("62 F1 87")) == (0xF187, b"")


def test_parse_read_did_negative_names_the_nrc() -> None:
    with pytest.raises(ValueError, match="requestOutOfRange"):
        parse_read_did(h("7F 22 31"))


@pytest.mark.parametrize("payload", ["", "62", "62 F1", "59 02 FF", "7F 22"])
def test_parse_read_did_rejects(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_read_did(h(payload))


def test_format_did_data_ascii_with_padding() -> None:
    d = format_did_data(b"4M0907115C ")
    assert d == {"hex": "344D303930373131354320", "ascii": "4M0907115C",
                 "uint": None, "length": 11}


def test_format_did_data_numbers() -> None:
    assert format_did_data(h("01 02")) == {"hex": "0102", "ascii": None, "uint": 258, "length": 2}
    assert format_did_data(h("FF FF FF FF"))["uint"] == 0xFFFFFFFF
    assert format_did_data(h("00 00 00 00 01"))["uint"] is None  # longer than 4 bytes
    assert format_did_data(h("00"))["uint"] == 0
    assert format_did_data(h("00"))["ascii"] is None


def test_format_did_data_mixed_and_empty() -> None:
    assert format_did_data(b"AB\x01C")["ascii"] is None
    assert format_did_data(b"ABC\x00\x00")["ascii"] == "ABC"
    assert format_did_data(b"") == {"hex": "", "ascii": None, "uint": None, "length": 0}


# --------------------------------------------------------------------------- DTC reports


def test_status_bit_names_in_iso_order() -> None:
    assert DTC_STATUS_BITS == (
        "testFailed",
        "testFailedThisOperationCycle",
        "pendingDTC",
        "confirmedDTC",
        "testNotCompletedSinceLastClear",
        "testFailedSinceLastClear",
        "testNotCompletedThisOperationCycle",
        "warningIndicatorRequested",
    )
    assert decode_dtc_status(0x09) == ["testFailed", "confirmedDTC"]
    assert decode_dtc_status(0x80) == ["warningIndicatorRequested"]
    assert decode_dtc_status(0x00) == []
    assert decode_dtc_status(0xFF) == list(DTC_STATUS_BITS)


def test_parse_uds_dtcs_two_records() -> None:
    # 59 02 <mask FF> | 03 01 00 09 | 01 71 00 2F
    out = parse_uds_dtcs(h("59 02 FF 03 01 00 09 01 71 00 2F"))
    assert out == [
        {"dtc_hex": "030100", "code": "P0301", "failure_type": "00", "status": 0x09,
         "status_flags": ["testFailed", "confirmedDTC"]},
        # 0x2F = bits 0, 1, 2, 3, 5
        {"dtc_hex": "017100", "code": "P0171", "failure_type": "00", "status": 0x2F,
         "status_flags": ["testFailed", "testFailedThisOperationCycle", "pendingDTC",
                          "confirmedDTC", "testFailedSinceLastClear"]},
    ]


def test_parse_uds_dtcs_failure_type_and_network_code() -> None:
    out = parse_uds_dtcs(h("59 02 FF C1 00 87 08"))
    assert out == [{"dtc_hex": "C10087", "code": "U0100", "failure_type": "87", "status": 0x08,
                    "status_flags": ["confirmedDTC"]}]


def test_parse_uds_dtcs_empty_and_partial() -> None:
    assert parse_uds_dtcs(h("59 02 FF")) == []
    assert parse_uds_dtcs(h("59 02")) == []
    assert parse_uds_dtcs(h("59 02 FF 03 01 00")) == []  # partial record ignored
    assert parse_uds_dtcs(h("59 02 FF 03 01 00 09 01 71")) == [
        {"dtc_hex": "030100", "code": "P0301", "failure_type": "00", "status": 9,
         "status_flags": ["testFailed", "confirmedDTC"]}
    ]
    assert parse_uds_dtcs(h("59 02 FF 00 00 00 00")) == []  # all-zero record skipped


@pytest.mark.parametrize("payload", ["", "59", "59 06 FF", "62 F1 90", "7F 19 11"])
def test_parse_uds_dtcs_rejects(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_uds_dtcs(h(payload))


def test_parse_uds_dtcs_negative_message() -> None:
    with pytest.raises(ValueError, match="serviceNotSupported"):
        parse_uds_dtcs(h("7F 19 11"))


def test_uds_fuzz_only_value_error() -> None:
    rng = random.Random(5)
    for _ in range(3000):
        payload = bytes([rng.choice([0x59, 0x62, 0x7F])]) + bytes(
            rng.randrange(256) for _ in range(rng.randint(0, 12))
        )
        for fn in (parse_uds_dtcs, parse_read_did, parse_negative):
            try:
                fn(payload)
            except ValueError:
                pass
