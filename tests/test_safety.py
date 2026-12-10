"""safety.py: table-driven policy tests. Every service byte is checked under every flag set."""

import itertools

import pytest

from obdlink_cx_mcp import safety
from obdlink_cx_mcp.safety import (
    FORBIDDEN_SERVICES,
    OBD_READ_SERVICES,
    RAW_AT_ALLOWLIST,
    UDS_READ_SERVICES,
    ClearTokenStore,
    Policy,
    SafetyError,
    check_clear_request,
    check_header_for_session,
    check_raw_command,
    check_request,
    check_request_header,
    check_response_filter,
    check_service_addressing,
    normalize_did,
    normalize_hex,
    resolve_target,
)

ALL_POLICIES = [Policy(*flags) for flags in itertools.product([False, True], repeat=3)]
OFF = Policy()
UDS = Policy(allow_uds_read=True)
RAW = Policy(allow_raw=True)
RAW_UDS = Policy(allow_uds_read=True, allow_raw=True)
EVERYTHING = Policy(True, True, True)

# A representative valid request for each allowed service.
SAMPLE_REQUEST = {0x01: "0100", 0x02: "020200", 0x03: "03", 0x06: "0600", 0x07: "07",
                  0x09: "0902", 0x0A: "0A", 0x10: "1003", 0x19: "190209", 0x22: "22F190",
                  0x3E: "3E00"}


# ---------------------------------------------------------------------------- tables


def test_tables_are_disjoint_and_match_the_spec():
    assert set(OBD_READ_SERVICES) == {0x01, 0x02, 0x03, 0x06, 0x07, 0x09, 0x0A}
    assert set(UDS_READ_SERVICES) == {0x10, 0x19, 0x22, 0x3E}
    assert not set(OBD_READ_SERVICES) & set(FORBIDDEN_SERVICES)
    assert not set(UDS_READ_SERVICES) & set(FORBIDDEN_SERVICES)
    spec_forbidden = {0x04, 0x08, 0x2E, 0x2F, 0x31, 0x34, 0x35, 0x36, 0x37, 0x3D, 0x11, 0x27,
                      0x28, 0x85, 0x14, 0x23, 0x2C, 0x3B, 0x30, 0x83, 0x84, 0x86, 0x87}
    assert spec_forbidden <= set(FORBIDDEN_SERVICES)


@pytest.mark.parametrize("sid", range(256), ids=lambda s: f"{s:02X}")
def test_every_service_byte_under_every_policy(sid):
    request = SAMPLE_REQUEST.get(sid, f"{sid:02X}00")
    for policy in ALL_POLICIES:
        allowed = sid in OBD_READ_SERVICES or (
            sid in UDS_READ_SERVICES and policy.allow_uds_read)
        if allowed:
            assert check_request(request, policy) == request
        else:
            with pytest.raises(SafetyError, match="Refused"):
                check_request(request, policy)


@pytest.mark.parametrize("sid", sorted(FORBIDDEN_SERVICES), ids=lambda s: f"{s:02X}")
def test_forbidden_services_are_named_and_never_allowed(sid):
    for policy in ALL_POLICIES:
        with pytest.raises(SafetyError) as err:
            check_request(f"{sid:02X}0102", policy)
        assert f"0x{sid:02X}" in str(err.value)
        assert "never" in str(err.value)


def test_unknown_service_message_lists_allowlist():
    with pytest.raises(SafetyError, match="not on the read-only allowlist"):
        check_request("05", OFF)


@pytest.mark.parametrize("request_hex, ok", [
    ("1001", True), ("1003", True), ("1002", False), ("1004", False), ("10", False),
    ("100300", False), ("1081", False), ("1083", False),
    ("3E00", True), ("3E80", False), ("3E", False), ("3E0000", False), ("3E01", False),
    ("22F190", True), ("22F190F187", True), ("22", False), ("22F1", False), ("22F19000", False),
    ("1902", True), ("190209", True), ("19", False),
])
def test_uds_exact_rules(request_hex, ok):
    if ok:
        assert check_request(request_hex, UDS) == request_hex
    else:
        with pytest.raises(SafetyError):
            check_request(request_hex, UDS)


@pytest.mark.parametrize("request_hex", ["22F190", "190209", "3E00", "1001", "1003"])
def test_uds_needs_its_flag(request_hex):
    for policy in (OFF, RAW, Policy(allow_clear=True)):
        with pytest.raises(SafetyError, match="OBDCX_ALLOW_UDS_READ=1"):
            check_request(request_hex, policy)


# ---------------------------------------------------------------------------- normalisation


@pytest.mark.parametrize("text, expected", [
    ("0100", "0100"), (" 01 00 ", "0100"), ("01 0c", "010C"), ("0x0100", "0100"),
    ("0a", "0A"),
])
def test_normalize_hex_ok(text, expected):
    assert normalize_hex(text) == expected


@pytest.mark.parametrize("text", [
    "", "   ", "010", "01G0", "0100\r04", "0100\n", "0100;04", "01\x0000", "01\t00", "\x1b[0m",
    "0100\r", "01 00  ", "ATZ", "0" * 66, "01-00", "01,00",
])
def test_normalize_hex_rejects(text):
    with pytest.raises(SafetyError):
        normalize_hex(text)


def test_max_length_is_enforced_exactly():
    assert normalize_hex("01" * 32) == "01" * 32
    with pytest.raises(SafetyError, match="too long"):
        normalize_hex("01" * 33)


@pytest.mark.parametrize("text, expected", [
    ("7E0", "7E0"), ("7e0", "7E0"), (" 7E0 ", "7E0"), ("0x7E0", "7E0"), ("7DF", "7DF"),
    ("18DA10F1", "18DA10F1"), ("18 da 10 f1", "18DA10F1"), ("713", "713"),
])
def test_request_header_ok(text, expected):
    assert check_request_header(text)[0] == expected


@pytest.mark.parametrize("text", [
    "", "7E", "7E00", "800", "FFF", "18DA10F", "18DA10F1F", "20000000", "7G0", "7E0\r",
    "7E0;ATZ", "ATSH7E0", "7E0\x00", "000", "7FF", "0C9", "7F8", "0CF00400", "1FFFFFFF",
    "18DAF110", "18DB10F1", "18DA10F2", "18DB33F2",
])
def test_request_header_rejects(text):
    with pytest.raises(SafetyError):
        check_request_header(text)


# Boundaries of the 11-bit table: (id, allowed, addressing).
@pytest.mark.parametrize("text, allowed, addressing", [
    ("6FF", False, None), ("700", True, "physical"), ("7DE", True, "physical"),
    ("7DF", True, "functional"), ("7E0", True, "physical"), ("7E7", True, "physical"),
    ("7E8", False, None), ("7FF", False, None), ("000", False, None), ("0C9", False, None),
    ("7F8", False, None),
])
def test_request_header_11bit_boundaries(text, allowed, addressing):
    if not allowed:
        with pytest.raises(SafetyError, match="not a diagnostic request id"):
            check_request_header(text)
        return
    assert check_request_header(text)[1].addressing == addressing


def test_request_header_refusal_says_why():
    with pytest.raises(SafetyError, match="below 700"):
        check_request_header("0C9")
    with pytest.raises(SafetyError, match="response ids"):
        check_request_header("7E8")
    with pytest.raises(SafetyError, match="18DAxxF1"):
        check_request_header("0CF00400")


@pytest.mark.parametrize("header, response_id, expected_filter", [
    ("7E0", None, "7E8"), ("7E7", None, "7EF"), ("7E1", "7e9", "7E9"),
    ("713", None, "7XX"), ("700", None, "7XX"), ("7DE", None, "7XX"), ("713", "77D", "77D"),
    ("7DF", None, None), ("18DA10F1", None, "18DAF110"), ("18DB33F1", None, "18DAF1XX"),
    ("18DA28F1", "18DAF128", "18DAF128"),
])
def test_resolve_target_derives_the_receive_filter(header, response_id, expected_filter):
    target = resolve_target(header, response_id)
    assert target.response_filter == expected_filter


@pytest.mark.parametrize("header, response_id", [
    ("7E0", "6FF"), ("7E0", "000"), ("7E0", "800"), ("7E0", "18DAF110"),
    ("18DA10F1", "7E8"), ("18DA10F1", "18DA10F1"), ("18DA10F1", "18DAF2 10"),
    ("713", "7E8\rATZ"), ("713", "7XX"),
])
def test_response_ids_out_of_range_are_refused(header, response_id):
    with pytest.raises(SafetyError):
        resolve_target(header, response_id)


@pytest.mark.parametrize("text, bits, ok", [
    ("700", 11, True), ("7FF", 11, True), ("6FF", 11, False), ("18DAF100", 29, True),
    ("18DAF1FF", 29, True), ("18DA00F1", 29, False), ("7E8", 29, False),
])
def test_check_response_filter_table(text, bits, ok):
    if ok:
        assert check_response_filter(text, bits) == text
    else:
        with pytest.raises(SafetyError):
            check_response_filter(text, bits)


@pytest.mark.parametrize("request_hex", ["1003", "1001", "22F190", "190209", "3E00"])
@pytest.mark.parametrize("header", [None, "7DF", "18DB33F1"])
def test_uds_is_never_functional(request_hex, header):
    target = resolve_target(header) if header else None
    with pytest.raises(SafetyError, match="physically addressed"):
        check_service_addressing(request_hex, target)


@pytest.mark.parametrize("request_hex", ["0100", "020200", "03", "0600", "07", "0902", "0A"])
@pytest.mark.parametrize("header", [None, "7DF", "18DB33F1", "7E0", "713", "18DA10F1"])
def test_obd_services_may_use_any_valid_addressing(request_hex, header):
    target = resolve_target(header) if header else None
    check_service_addressing(request_hex, target)


@pytest.mark.parametrize("request_hex", ["22F190", "1902FF", "3E00", "1003"])
@pytest.mark.parametrize("header", ["7E0", "713", "18DA10F1"])
def test_uds_physical_addressing_is_allowed(request_hex, header):
    check_service_addressing(request_hex, resolve_target(header))


@pytest.mark.parametrize("header, bits, ok", [
    ("7E0", 11, True), ("713", 11, True), ("7E0", 29, False), ("18DA10F1", 29, True),
    ("18DA10F1", 11, False), ("7E0", None, False), ("18DA10F1", None, False),
])
def test_header_width_must_match_session(header, bits, ok):
    target = resolve_target(header)
    if ok:
        check_header_for_session(target, bits)
    else:
        with pytest.raises(SafetyError, match="Refused"):
            check_header_for_session(target, bits)


def test_header_tables_cover_exactly_the_documented_ranges():
    allowed = {f"{i:03X}" for i in range(0x800)
               if any(r.matches(f"{i:03X}") for r in safety.REQUEST_HEADER_RULES)}
    assert allowed == {f"{i:03X}" for i in range(0x700, 0x7E8)}
    functional = [r for r in safety.REQUEST_HEADER_RULES if r.addressing == "functional"]
    assert sorted(r.low or r.pattern for r in functional if r.bits == 11) == [0x7DF]


@pytest.mark.parametrize("value, expected", [
    ("F190", "F190"), ("f190", "F190"), ("0xF190", "F190"), ("F1 90", "F190"), (0xF190, "F190"),
    (0, "0000"), (0xFFFF, "FFFF"),
])
def test_normalize_did_ok(value, expected):
    assert normalize_did(value) == expected


@pytest.mark.parametrize("value", ["F1", "F19000", "", "XYZW", -1, 0x10000, True, "F190\n"])
def test_normalize_did_rejects(value):
    with pytest.raises(SafetyError):
        normalize_did(value)


# ---------------------------------------------------------------------------- raw commands


@pytest.mark.parametrize("command", sorted(RAW_AT_ALLOWLIST))
def test_raw_allowlisted_at_commands(command):
    assert check_raw_command(command, RAW) == safety.RawCommand("at", command)
    assert check_raw_command(command.lower(), RAW).text == command
    spaced = command[:2] + " " + command[2:]
    assert check_raw_command(spaced, RAW).text == command


@pytest.mark.parametrize("command", [
    "ATZ", "ATWS", "ATD", "ATE1", "ATE0", "ATL1", "ATS0", "ATH0", "ATH1", "ATSP6", "ATSP0",
    "ATTP6", "ATSH7E0", "ATCRA7E8", "ATCAF0", "ATMA", "STMA", "ATPP0CSV08", "at pp 0c sv 08",
    "ATPP0CON", "ATBRD08", "ATBRT00", "ATLP", "STSLEEP", "STBR115200", "STSBR", "STBTNAME X",
    "STPX H:7E0, D:04", "ATAT2", "ATST FF", "ATRV1", "ATIX", "ATI ", "AT@3 123", "STDIX",
    "ATCV1250", "ATFI", "ATSI", "AT MA", "STFAC", "STUFAC", "STPBR", "ATRTR", "ATBI",
])
def test_raw_rejects_adapter_commands(command):
    for policy in (RAW, EVERYTHING):
        if command.replace(" ", "").upper() in RAW_AT_ALLOWLIST:
            continue
        with pytest.raises(SafetyError):
            check_raw_command(command, policy)


@pytest.mark.parametrize("command", [
    "0100\r04", "0100\n04", "ATI\rATZ", "ATI;ATZ", "0100;04", "ATRV\x00", "0100\r", "\rATZ",
    "ATI\n", "01\x0700",
])
def test_raw_rejects_injection(command):
    with pytest.raises(SafetyError, match="forbidden character"):
        check_raw_command(command, EVERYTHING)


@pytest.mark.parametrize("command", ["04", "0 4", " 04 ", "0x04", "0400", "08", "0800"])
def test_raw_never_sends_clear_or_control(command):
    for policy in ALL_POLICIES:
        with pytest.raises(SafetyError):
            check_raw_command(command, policy)


@pytest.mark.parametrize("command, policy, ok", [
    ("0100", RAW, True), ("01 0c", RAW, True), ("0902", RAW, True), ("03", RAW, True),
    ("22F190", RAW, False), ("22F190", RAW_UDS, True), ("3E80", RAW_UDS, False),
    ("1002", RAW_UDS, False), ("2EF19000", RAW_UDS, False), ("2EF19000", EVERYTHING, False),
    ("3101FF00", EVERYTHING, False), ("1101", EVERYTHING, False), ("2701", EVERYTHING, False),
    ("14FFFFFF", EVERYTHING, False), ("85 02", EVERYTHING, False),
])
def test_raw_hex_requests(command, policy, ok):
    if ok:
        assert check_raw_command(command, policy).kind == "obd"
    else:
        with pytest.raises(SafetyError):
            check_raw_command(command, policy)


def test_raw_needs_its_flag_and_rejects_empty():
    for policy in (OFF, UDS, Policy(allow_clear=True), Policy(True, True, False)):
        with pytest.raises(SafetyError, match="OBDCX_ALLOW_RAW"):
            check_raw_command("ATI", policy)
    with pytest.raises(SafetyError, match="empty"):
        check_raw_command("   ", RAW)


# ---------------------------------------------------------------------------- policy


@pytest.mark.parametrize("value, enabled", [
    ("1", True), ("0", False), ("", False), ("true", False), ("yes", False), (" 1", False),
    ("1 ", False), ("11", False), ("TRUE", False),
])
def test_policy_from_env_only_exact_one(value, enabled):
    for var, attr in (("OBDCX_ALLOW_UDS_READ", "allow_uds_read"),
                      ("OBDCX_ALLOW_CLEAR", "allow_clear"), ("OBDCX_ALLOW_RAW", "allow_raw")):
        policy = Policy.from_env({var: value})
        assert getattr(policy, attr) is enabled
        others = {"allow_uds_read", "allow_clear", "allow_raw"} - {attr}
        assert not any(getattr(policy, o) for o in others)


def test_policy_default_is_off_and_capabilities_name_the_variables():
    assert Policy.from_env({}) == Policy() == Policy(False, False, False)
    caps = Policy(allow_clear=True).capabilities()
    assert caps["clear_dtcs"] == {"enabled": True, "enable_with": "OBDCX_ALLOW_CLEAR=1",
                                  "tools": ["obd_clear_dtcs"]}
    assert caps["uds_read"]["enabled"] is False
    assert caps["uds_read"]["enable_with"] == "OBDCX_ALLOW_UDS_READ=1"
    assert caps["raw_commands"]["enable_with"] == "OBDCX_ALLOW_RAW=1"


def test_clear_request_only_with_flag():
    assert check_clear_request(Policy(allow_clear=True)) == "04"
    for policy in (OFF, UDS, RAW, RAW_UDS):
        with pytest.raises(SafetyError, match="OBDCX_ALLOW_CLEAR"):
            check_clear_request(policy)


# ---------------------------------------------------------------------------- tokens


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_token_happy_path_returns_snapshot_once():
    clock = FakeClock()
    store = ClearTokenStore(clock)
    token = store.issue({"stored": ["P0301"]})
    assert store.has_pending and len(token) == 16
    clock.now += 119.9
    assert store.consume(token) == {"stored": ["P0301"]}
    assert not store.has_pending
    with pytest.raises(SafetyError, match="No clear is pending"):
        store.consume(token)  # reuse


def test_token_expiry_boundary():
    clock = FakeClock()
    store = ClearTokenStore(clock)
    token = store.issue("snap")
    clock.now += 120.0
    assert store.consume(token) == "snap"  # exactly at the limit is still valid
    token = store.issue("snap")
    clock.now += 120.001
    with pytest.raises(SafetyError, match="expired"):
        store.consume(token)
    with pytest.raises(SafetyError, match="No clear is pending"):
        store.consume(token)


@pytest.mark.parametrize("wrong", ["", "0" * 16, "nope", None, 12345])
def test_wrong_token_cancels_the_pending_clear(wrong):
    store = ClearTokenStore(FakeClock())
    token = store.issue("snap")
    with pytest.raises(SafetyError, match="Wrong confirm_token"):
        store.consume(wrong)
    with pytest.raises(SafetyError, match="No clear is pending"):
        store.consume(token)


def test_token_tolerates_surrounding_whitespace_and_case():
    store = ClearTokenStore(FakeClock())
    token = store.issue("snap")
    assert store.consume(f"  {token}\n") == "snap"
    token = store.issue("snap")
    assert store.consume(token.upper()) == "snap"
    token = store.issue("snap")
    with pytest.raises(SafetyError):
        store.consume(token + "0")


def test_disconnect_invalidates_and_new_issue_replaces():
    store = ClearTokenStore(FakeClock())
    first = store.issue("a")
    second = store.issue("b")
    assert first != second
    with pytest.raises(SafetyError):
        store.consume(first)  # replaced by the second
    third = store.issue("c")
    store.invalidate()
    with pytest.raises(SafetyError, match="No clear is pending"):
        store.consume(third)


def test_tokens_are_unpredictable():
    store = ClearTokenStore(FakeClock())
    assert len({store.issue(i) for i in range(200)}) == 200


def test_token_compare_is_constant_time(monkeypatch):
    calls = []
    real = safety.hmac.compare_digest
    monkeypatch.setattr(safety.hmac, "compare_digest",
                        lambda a, b: calls.append((a, b)) or real(a, b))
    store = ClearTokenStore(FakeClock())
    token = store.issue("x")
    store.consume(token)
    assert calls
