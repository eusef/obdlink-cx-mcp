"""Pure parsing functions of elm.py, fed with hand-written realistic adapter output."""

import pytest

from obdlink_cx_mcp.elm import (
    EcuResponse,
    ElmBusError,
    ElmError,
    ElmNoData,
    ElmNotConnectedToVehicle,
    ElmUnknownCommand,
    check_errors,
    drop_pending,
    parse_can_lines,
    parse_headerless_lines,
    parse_legacy_lines,
    protocol_base,
    split_lines,
)

VIN = b"WA1ZZZ4M0HD000001"


def test_split_lines_strips_prompt_nul_and_blank_lines():
    assert split_lines("\x00SEARCHING...\r\n7E8064100BE3FA813\r\r>") == [
        "SEARCHING...", "7E8064100BE3FA813"]


# ---------------------------------------------------------------- 11-bit


def test_single_frame_11bit_honours_length_and_drops_padding():
    # PCI 06 -> six payload bytes; the trailing 00 is CAN padding.
    [resp] = parse_can_lines(["7E8064100BE3FA81300"], 11)
    assert resp == EcuResponse("7E8", bytes.fromhex("4100BE3FA813"))
    assert not resp.is_negative and resp.nrc is None


def test_single_frame_with_spaces_and_unpadded_frame():
    [resp] = parse_can_lines(["7E8 04 41 0C 1A F8"], 11)
    assert resp.data == bytes.fromhex("410C1AF8")


def test_multi_frame_vin_11bit():
    lines = [
        "7E81014490201574131",  # FF, total 0x14 = 20 bytes: 49 02 01 'W' 'A' '1'
        "7E8215A5A5A344D3048",
        "7E82244303030303031",
    ]
    [resp] = parse_can_lines(lines, 11)
    assert resp.ecu == "7E8"
    assert resp.data == b"\x49\x02\x01" + VIN


def test_two_ecus_interleaved_multi_frame():
    lines = [
        "7E81014490201574131",
        "7E9101649020157425A",  # second ECU starts its own message (22 bytes)
        "7E8215A5A5A344D3048",
        "7E92131323334353637",
        "7E82244303030303031",
        "7E92238394142434445",
        "7E92346475555555555",  # last CF carries 2 real bytes + padding 55
    ]
    responses = parse_can_lines(lines, 11)
    by_ecu = {r.ecu: r.data for r in responses}
    assert by_ecu["7E8"] == b"\x49\x02\x01" + VIN
    assert by_ecu["7E9"] == bytes.fromhex("49020157425A") + b"123456789ABCDEFG"
    assert len(by_ecu["7E9"]) == 0x16


def test_flow_control_frames_are_ignored():
    lines = ["7E0300000", "7E8037F2231"]
    assert parse_can_lines(lines, 11) == [EcuResponse("7E8", bytes.fromhex("7F2231"))]


def test_negative_response_exposes_nrc():
    [resp] = parse_can_lines(["7E8037F223100000000"], 11)
    assert resp.is_negative and resp.nrc == 0x31 and not resp.is_pending


def test_missing_consecutive_frame_raises():
    with pytest.raises(ElmError, match="expected sequence 1, got 2"):
        parse_can_lines(["7E81014490201574131", "7E82244303030303031"], 11)


def test_incomplete_multi_frame_raises():
    with pytest.raises(ElmError, match=r"7E8 13/20 bytes"):
        parse_can_lines(["7E81014490201574131", "7E8215A5A5A344D3048"], 11)


def test_consecutive_without_first_frame_raises():
    with pytest.raises(ElmError, match="without a first frame"):
        parse_can_lines(["7E8215A5A5A344D3048"], 11)


def test_garbage_line_raises():
    with pytest.raises(ElmError):
        parse_can_lines(["7E8 41 0C ZZ"], 11)


def test_headers_off_output_is_rejected_by_can_parser():
    # "410C1AF8" has an even length: not an 11-bit framed line.
    with pytest.raises(ElmError):
        parse_can_lines(["410C1AF8"], 11)


# ---------------------------------------------------------------- 29-bit


def test_single_frame_29bit():
    [resp] = parse_can_lines(["18DAF110064100BE3FA813"], 29)
    assert resp == EcuResponse("18DAF110", bytes.fromhex("4100BE3FA813"))


def test_multi_frame_29bit_with_spaces():
    lines = [
        "18 DA F1 10 10 14 49 02 01 57 41 31",
        "18 DA F1 10 21 5A 5A 5A 34 4D 30 48",
        "18 DA F1 10 22 44 30 30 30 30 30 31",
    ]
    [resp] = parse_can_lines(lines, 29)
    assert resp.ecu == "18DAF110" and resp.data == b"\x49\x02\x01" + VIN


def test_header_width_inferred_per_line_when_unknown():
    responses = parse_can_lines(["7E803410D00", "18DAF11803410D00"], None)
    assert [r.ecu for r in responses] == ["7E8", "18DAF118"]


# ---------------------------------------------------------------- pending


def test_pending_then_final_keeps_only_final():
    responses = parse_can_lines(
        ["7E8037F227800000000", "7E8056222F1903100"], 11)
    assert [r.is_pending for r in responses] == [True, False]
    assert drop_pending(responses) == [EcuResponse("7E8", bytes.fromhex("6222F19031"))]


def test_pending_without_final_is_kept():
    responses = [EcuResponse("7E8", bytes.fromhex("7F2278"))]
    assert drop_pending(responses) == responses


def test_pending_is_only_superseded_by_the_same_ecu():
    pending = EcuResponse("7E8", bytes.fromhex("7F2278"))
    other = EcuResponse("7E9", bytes.fromhex("6222F19031"))
    assert drop_pending([pending, other]) == [pending, other]


# ---------------------------------------------------------------- errors


@pytest.mark.parametrize(
    ("lines", "exc"),
    [
        (["NO DATA"], ElmNoData),
        (["SEARCHING...", "NO DATA"], ElmNotConnectedToVehicle),
        (["SEARCHING...", "UNABLE TO CONNECT"], ElmNotConnectedToVehicle),
        (["BUS INIT: ...ERROR"], ElmNotConnectedToVehicle),
        (["CAN ERROR"], ElmBusError),
        (["BUFFER FULL"], ElmBusError),
        (["7E8064100BE3F <DATA ERROR"], ElmBusError),
        (["STOPPED"], ElmBusError),
        (["ERR94"], ElmBusError),
        (["?"], ElmUnknownCommand),
    ],
)
def test_error_strings_map_to_exceptions(lines, exc):
    with pytest.raises(exc) as info:
        check_errors(lines)
    assert info.value.lines == lines


def test_searching_and_bus_init_ok_are_dropped():
    lines = ["SEARCHING...", "BUS INIT: ...OK", "7E8064100BE3FA813"]
    assert check_errors(lines) == ["7E8064100BE3FA813"]


def test_error_messages_are_actionable():
    with pytest.raises(ElmNotConnectedToVehicle, match="ignition ON"):
        check_errors(["UNABLE TO CONNECT"])


# ---------------------------------------------------------------- headers off / legacy


def test_headerless_single_and_formatted_multi_frame():
    lines = ["410C1AF8", "014", "0:490201574131", "1:5A5A5A344D3048", "2:44303030303031"]
    responses = parse_headerless_lines(lines)
    assert responses == [
        EcuResponse("", bytes.fromhex("410C1AF8")),
        EcuResponse("", b"\x49\x02\x01" + VIN),
    ]


def test_headerless_with_spaces_and_padding_in_last_segment():
    lines = ["00A", "0: 49 0A 01 45 43 4D", "1: 00 2D 45 00 00 00 00"]
    [resp] = parse_headerless_lines(lines)
    assert resp.data == bytes.fromhex("490A01") + b"ECM\x00-E\x00"
    assert len(resp.data) == 10


def test_headerless_incomplete_raises():
    with pytest.raises(ElmError, match="Incomplete"):
        parse_headerless_lines(["014", "0:490201574131"])


def test_legacy_lines_strip_header_and_checksum():
    [resp] = parse_legacy_lines(["48 6B 10 41 00 BE 3F B8 11 C9"])
    assert resp == EcuResponse("10", bytes.fromhex("4100BE3FB811"))


@pytest.mark.parametrize(("number", "base"), [("A6", "6"), ("6", "6"), ("A", "A"),
                                              ("AA", "A"), (None, None)])
def test_protocol_base(number, base):
    assert protocol_base(number) == base
