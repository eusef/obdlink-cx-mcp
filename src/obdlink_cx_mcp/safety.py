"""Safety policy: what may be sent to the vehicle and the adapter.

Pure and synchronous. Every request the service sends to the car goes through
:func:`check_request` (or :func:`check_clear_request` for the one clear-codes path),
and everything the raw tool accepts goes through :func:`check_raw_command`.

The rules are tables, not logic:

* ``OBD_READ_SERVICES``: always allowed (read-only OBD-II services).
* ``UDS_READ_SERVICES``: allowed only with ``OBDCX_ALLOW_UDS_READ=1``, and for 0x10 / 0x3E
  only the exact requests in ``UDS_EXACT_REQUESTS``.
* Everything else is refused. ``FORBIDDEN_SERVICES`` only exists to give a clearer
  message for well-known dangerous services; it does not grant anything.
* Service 0x04 (clear codes) is refused here and in the raw tool; only the two-step
  clear flow may send it, through :func:`check_clear_request`.
* Raw AT/ST commands: exact match against ``RAW_AT_ALLOWLIST`` (read-only queries).
* CAN ids: requests only to the diagnostic ids in ``REQUEST_HEADER_RULES``, replies only
  from ``RESPONSE_FILTER_RULES`` (:func:`resolve_target`), with the session's CAN width
  (:func:`check_header_for_session`). UDS services only physically addressed, functional
  ids only for read-only OBD services (:func:`check_service_addressing`).
"""

from __future__ import annotations

import hmac
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

MAX_REQUEST_HEX_CHARS = 64  # 32 bytes; more than any read request needs
CLEAR_TOKEN_LIFETIME_S = 120.0

ENV_ALLOW_UDS_READ = "OBDCX_ALLOW_UDS_READ"
ENV_ALLOW_CLEAR = "OBDCX_ALLOW_CLEAR"
ENV_ALLOW_RAW = "OBDCX_ALLOW_RAW"

# Read-only OBD-II services (SAE J1979). Always allowed.
OBD_READ_SERVICES: dict[int, str] = {
    0x01: "current powertrain data",
    0x02: "freeze frame data",
    0x03: "stored DTCs",
    0x06: "on-board monitoring test results",
    0x07: "pending DTCs",
    0x09: "vehicle information",
    0x0A: "permanent DTCs",
}

# UDS (ISO 14229) read tier. Requires OBDCX_ALLOW_UDS_READ=1.
UDS_READ_SERVICES: dict[int, str] = {
    0x10: "DiagnosticSessionControl (default 1001 or extended 1003 only)",
    0x19: "ReadDTCInformation",
    0x22: "ReadDataByIdentifier",
    0x3E: "TesterPresent (3E00 only)",
}

# For these UDS services only these exact requests are allowed.
UDS_EXACT_REQUESTS: dict[int, frozenset[str]] = {
    0x10: frozenset({"1001", "1003"}),  # default / extended session; never 1002 programming
    0x3E: frozenset({"3E00"}),  # no suppress-response bit (3E80)
}

# Never allowed under any flag. Used for clearer messages only: the allowlists above
# decide; anything not on them is refused whether or not it is listed here.
FORBIDDEN_SERVICES: dict[int, str] = {
    0x04: "clear DTCs (only possible through the two-step obd_clear_dtcs tool)",
    0x08: "control of on-board systems",
    0x11: "ECUReset",
    0x14: "ClearDiagnosticInformation",
    0x23: "ReadMemoryByAddress",
    0x27: "SecurityAccess",
    0x28: "CommunicationControl",
    0x2C: "DynamicallyDefineDataIdentifier",
    0x2E: "WriteDataByIdentifier",
    0x2F: "InputOutputControlByIdentifier",
    0x30: "KWP2000 InputOutputControlByLocalIdentifier",
    0x31: "RoutineControl",
    0x34: "RequestDownload",
    0x35: "RequestUpload",
    0x36: "TransferData",
    0x37: "RequestTransferExit",
    0x3B: "KWP2000 WriteDataByLocalIdentifier",
    0x3D: "WriteMemoryByAddress",
    0x83: "AccessTimingParameter",
    0x84: "SecuredDataTransmission",
    0x85: "ControlDTCSetting",
    0x86: "ResponseOnEvent",
    0x87: "LinkControl",
}

# Raw AT/ST commands that only read adapter state. Exact match after normalisation.
RAW_AT_ALLOWLIST: dict[str, str] = {
    "ATI": "ELM327 version string",
    "AT@1": "device description",
    "AT@2": "device identifier",
    "ATRV": "battery voltage at the OBD port",
    "ATDP": "current protocol name",
    "ATDPN": "current protocol number",
    "ATIGN": "ignition input state",
    "ATCS": "CAN status counters",
    "ATPPS": "programmable parameter summary",
    "STDI": "STN device id",
    "STI": "STN firmware id",
    "STSN": "STN serial number",
}

_HEX_RE = re.compile(r"[0-9A-F]+")


class SafetyError(ValueError):
    """A request was refused by the safety policy. The message is for the model/human."""


# ---------------------------------------------------------------------------- policy


@dataclass(frozen=True)
class Policy:
    """Which optional capabilities are enabled. Everything is off by default."""

    allow_uds_read: bool = False
    allow_clear: bool = False
    allow_raw: bool = False

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Policy:
        """Only the exact value "1" enables a capability."""
        return cls(
            allow_uds_read=environ.get(ENV_ALLOW_UDS_READ) == "1",
            allow_clear=environ.get(ENV_ALLOW_CLEAR) == "1",
            allow_raw=environ.get(ENV_ALLOW_RAW) == "1",
        )

    def capabilities(self) -> dict[str, dict[str, Any]]:
        """For obd_status: each optional capability, whether it is on, how to enable it."""
        return {
            "uds_read": {
                "enabled": self.allow_uds_read,
                "enable_with": f"{ENV_ALLOW_UDS_READ}=1",
                "tools": ["obd_uds_read_did", "obd_uds_read_dtcs", "obd_explain_module_faults"],
            },
            "clear_dtcs": {
                "enabled": self.allow_clear,
                "enable_with": f"{ENV_ALLOW_CLEAR}=1",
                "tools": ["obd_clear_dtcs"],
            },
            "raw_commands": {
                "enabled": self.allow_raw,
                "enable_with": f"{ENV_ALLOW_RAW}=1",
                "tools": ["obd_send_raw"],
            },
        }


# ---------------------------------------------------------------------------- normalisation


def _reject_control_chars(text: str, what: str) -> None:
    """Refuse anything that could smuggle a second command (CR, LF, ;, NUL, other controls)."""
    if not isinstance(text, str):
        raise SafetyError(f"{what} must be a string.")
    for ch in text:
        if ch == ";" or not (0x20 <= ord(ch) <= 0x7E):
            raise SafetyError(
                f"{what} contains a forbidden character ({ch!r}); send exactly one command "
                "without line breaks, semicolons or control characters."
            )


def normalize_hex(text: str, *, what: str = "request") -> str:
    """Strip, uppercase and remove spaces; require an even number of hex digits."""
    _reject_control_chars(text, what)
    compact = text.replace(" ", "").upper()
    compact = compact.removeprefix("0X")
    if not compact:
        raise SafetyError(f"{what} is empty.")
    if not _HEX_RE.fullmatch(compact):
        raise SafetyError(f"{what} {text!r} is not hexadecimal (example: '0100').")
    if len(compact) % 2:
        raise SafetyError(f"{what} {text!r} has an odd number of hex digits; use whole bytes.")
    if len(compact) > MAX_REQUEST_HEX_CHARS:
        raise SafetyError(f"{what} is too long (max {MAX_REQUEST_HEX_CHARS // 2} bytes).")
    return compact


# ---------------------------------------------------------------------------- CAN addressing
#
# Which CAN ids a request may be sent to (ATSH) and which ids a reply may be accepted
# from (ATCRA). Only diagnostic ids are allowed; everything else is refused, so neither
# the UDS tools nor the raw tool can put ISO-TP frames on an ordinary control-message id.
#
# 11-bit request ids:
#   * 0x7E0-0x7E7: the legislated OBD physical request ids (ISO 15765-4); ECU n answers
#     on request + 8 (0x7E8-0x7EF).
#   * 0x700-0x7DE: the common OEM diagnostic range, used for modules outside the eight
#     OBD ids (for example VW/Audi modules such as 0x713 or 0x714). The response id is
#     manufacturer defined, so without an explicit response_id the receive filter is the
#     wildcard 7XX (any id in the diagnostic range); only the addressed ECU answers a
#     physical request, and the result reports the id it actually answered on.
#     UNVERIFIED: that the STN accepts the 7XX wildcard in ATCRA (see elm.set_header).
#   * 0x7DF: the OBD functional (broadcast) id, only for read-only OBD services.
#   Anything below 0x700 or above 0x7E7 (and 0x7E8-0x7FF, which are response ids) is
#   refused.
# 29-bit request ids (ISO 15765-4 normal fixed addressing, tester address F1):
#   * 18DA<target>F1: physical; 18DB33F1: functional, only for read-only OBD services.
# Response filters (response_id): 11-bit 0x700-0x7FF; 29-bit 18DAF1<source>.

FUNCTIONAL_HEADER_11 = "7DF"
FUNCTIONAL_HEADER_29 = "18DB33F1"
WILDCARD_RESPONSE_11 = "7XX"  # ATCRA pattern: any id 700-7FF
WILDCARD_RESPONSE_29 = "18DAF1XX"  # ATCRA pattern: any 29-bit physical response to F1


@dataclass(frozen=True)
class HeaderRule:
    """One allowed family of CAN ids. ``low``/``high`` (inclusive) for 11-bit ids,
    ``pattern`` (fullmatch on the 8 normalised hex digits) for 29-bit ids."""

    name: str
    bits: int
    addressing: str  # "physical" or "functional"
    low: int | None = None
    high: int | None = None
    pattern: str | None = None

    def matches(self, compact: str) -> bool:
        if self.bits == 11:
            return len(compact) == 3 and self.low <= int(compact, 16) <= self.high  # type: ignore[operator]
        return len(compact) == 8 and re.fullmatch(self.pattern or "", compact) is not None


REQUEST_HEADER_RULES: tuple[HeaderRule, ...] = (
    HeaderRule("OBD physical request id (ISO 15765-4)", 11, "physical", 0x7E0, 0x7E7),
    HeaderRule("OEM diagnostic physical request id", 11, "physical", 0x700, 0x7DE),
    HeaderRule("OBD functional broadcast id", 11, "functional", 0x7DF, 0x7DF),
    HeaderRule("29-bit physical request id 18DA<ecu>F1", 29, "physical",
               pattern=r"18DA[0-9A-F]{2}F1"),
    HeaderRule("29-bit functional broadcast id", 29, "functional", pattern=r"18DB33F1"),
)

RESPONSE_FILTER_RULES: tuple[HeaderRule, ...] = (
    HeaderRule("11-bit diagnostic response id", 11, "physical", 0x700, 0x7FF),
    HeaderRule("29-bit physical response id 18DAF1<ecu>", 29, "physical",
               pattern=r"18DAF1[0-9A-F]{2}"),
)

_HEADER_RANGES_TEXT = (
    "11-bit 700-7DE or 7E0-7E7 (physical), 7DF (functional, OBD services only); "
    "29-bit 18DAxxF1 (physical), 18DB33F1 (functional, OBD services only)"
)


@dataclass(frozen=True)
class EcuTarget:
    """A validated request id plus the receive filter to use with it."""

    header: str  # normalised request id, e.g. "7E0", "713", "18DA10F1"
    bits: int  # 11 or 29
    addressing: str  # "physical" or "functional"
    rule: str  # name of the HeaderRule that allowed it
    response_id: str | None  # validated response id given by the caller, if any
    response_filter: str | None  # ATCRA pattern; None = the adapter's automatic filter

    @property
    def is_functional(self) -> bool:
        return self.addressing == "functional"

    @property
    def is_wildcard_filter(self) -> bool:
        return self.response_filter is not None and "X" in self.response_filter


def _compact_id(text: str, what: str) -> str:
    _reject_control_chars(text, what)
    compact = text.replace(" ", "").upper().removeprefix("0X")
    if len(compact) not in (3, 8) or not _HEX_RE.fullmatch(compact):
        raise SafetyError(
            f"{what} {text!r} must be 3 hex digits (11-bit CAN, e.g. '7E0') or 8 hex digits "
            "(29-bit CAN, e.g. '18DA10F1')."
        )
    return compact


def check_request_header(text: str, *, what: str = "header") -> tuple[str, HeaderRule]:
    """Validate a request CAN id against :data:`REQUEST_HEADER_RULES`."""
    compact = _compact_id(text, what)
    for rule in REQUEST_HEADER_RULES:
        if rule.matches(compact):
            return compact, rule
    if len(compact) == 3:
        value = int(compact, 16)
        if value > 0x7FF:
            why = "it is above 7FF, the largest 11-bit CAN id"
        elif value < 0x700:
            why = ("it is below 700, outside the diagnostic range; ids there carry normal "
                   "vehicle control messages")
        else:
            why = "7E8-7FF are ECU response ids, not request ids"
    else:
        why = "29-bit diagnostic requests must be 18DAxxF1 (physical) or 18DB33F1 (functional)"
    raise SafetyError(
        f"Refused: {what} {compact} is not a diagnostic request id: {why}. Allowed: "
        f"{_HEADER_RANGES_TEXT}."
    )


def check_response_filter(text: str, bits: int, *, what: str = "response_id") -> str:
    """Validate a response id against :data:`RESPONSE_FILTER_RULES` and the request width."""
    compact = _compact_id(text, what)
    if (11 if len(compact) == 3 else 29) != bits:
        raise SafetyError(
            f"Refused: {what} {compact} is a {11 if len(compact) == 3 else 29}-bit id but the "
            f"request id is {bits}-bit; both must have the same width."
        )
    for rule in RESPONSE_FILTER_RULES:
        if rule.matches(compact):
            return compact
    raise SafetyError(
        f"Refused: {what} {compact} is not a diagnostic response id (11-bit 700-7FF, "
        "29-bit 18DAF1xx)."
    )


def resolve_target(header: str, response_id: str | None = None, *,
                   what: str = "header") -> EcuTarget:
    """Validate a request id (and optional response id) and derive the receive filter.

    This is the only place request ids and receive filters are built.
    """
    compact, rule = check_request_header(header, what=what)
    rx = check_response_filter(response_id, rule.bits) if response_id else None
    if rx is not None:
        response_filter: str | None = rx
    elif rule.bits == 11 and rule.addressing == "functional":
        response_filter = None  # 7DF: the adapter's automatic filter (7E8-7EF)
    elif rule.bits == 11 and 0x7E0 <= int(compact, 16) <= 0x7E7:
        response_filter = f"{int(compact, 16) + 8:03X}"  # ISO 15765-4: request + 8
    elif rule.bits == 11:
        response_filter = WILDCARD_RESPONSE_11
    elif rule.addressing == "functional":
        response_filter = WILDCARD_RESPONSE_29
    else:
        response_filter = f"18DAF1{compact[4:6]}"  # 18DA<ecu>F1 -> 18DAF1<ecu>
    return EcuTarget(compact, rule.bits, rule.addressing, rule.name, rx, response_filter)


def check_service_addressing(request: str, target: EcuTarget | None) -> None:
    """UDS only physically addressed; functional ids only for read-only OBD services.

    ``target`` None means the default functional addressing (7DF / 18DB33F1).
    """
    sid = int(normalize_hex(request)[:2], 16)
    if (target is None or target.is_functional) and sid not in OBD_READ_SERVICES:
        where = "the default functional (broadcast) addressing" if target is None else (
            f"the functional id {target.header}")
        raise SafetyError(
            f"Refused: {_service_name(sid)} may not be sent with {where}. UDS requests "
            "must be physically addressed to one ECU: pass its request id as the header, "
            "e.g. '7E0'."
        )


def check_header_for_session(target: EcuTarget, session_bits: int | None) -> None:
    """A header must match the CAN width of the detected session."""
    if session_bits is None:
        raise SafetyError(
            f"Refused: header {target.header} needs a known CAN session, but the vehicle "
            "protocol is unknown or not CAN. Call obd_status first; header-addressed "
            "requests work on CAN (ISO 15765-4) vehicles only."
        )
    if session_bits != target.bits:
        raise SafetyError(
            f"Refused: header {target.header} is a {target.bits}-bit id but this vehicle uses "
            f"{session_bits}-bit CAN. Use "
            f"{'an 11-bit id (e.g. 7E0)' if session_bits == 11 else 'a 29-bit id (e.g. 18DA10F1)'}."
        )


def normalize_did(value: str | int) -> str:
    """A UDS data identifier as 4 hex digits: 'F190', '0xF190', 61840 -> 'F190'."""
    if isinstance(value, bool):
        raise SafetyError("did must be 4 hex digits such as 'F190'.")
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFF:
            raise SafetyError("did must be between 0000 and FFFF.")
        return f"{value:04X}"
    compact = normalize_hex(value, what="did")
    if len(compact) != 4:
        raise SafetyError(f"did {value!r} must be exactly 4 hex digits, e.g. 'F190'.")
    return compact


# ---------------------------------------------------------------------------- checks


def _service_name(sid: int) -> str:
    for table in (OBD_READ_SERVICES, UDS_READ_SERVICES, FORBIDDEN_SERVICES):
        if sid in table:
            return f"service 0x{sid:02X} ({table[sid]})"
    return f"service 0x{sid:02X}"


def check_request(text: str, policy: Policy) -> str:
    """Validate one OBD/UDS request; return it normalised. Raises SafetyError if refused."""
    request = normalize_hex(text)
    sid = int(request[:2], 16)
    if sid in OBD_READ_SERVICES:
        return request
    if sid in UDS_READ_SERVICES:
        if not policy.allow_uds_read:
            raise SafetyError(
                f"Refused: {_service_name(sid)} is a manufacturer (UDS) read and is disabled. "
                f"The owner can enable it by setting {ENV_ALLOW_UDS_READ}=1."
            )
        exact = UDS_EXACT_REQUESTS.get(sid)
        if exact is not None and request not in exact:
            raise SafetyError(
                f"Refused: {request} is not allowed; for {_service_name(sid)} only "
                f"{', '.join(sorted(exact))} may be sent."
            )
        if sid == 0x22 and (len(request) < 6 or (len(request) - 2) % 4):
            raise SafetyError("Refused: a 0x22 request is 22 followed by one or more 4-digit DIDs.")
        if sid == 0x19 and len(request) < 4:
            raise SafetyError("Refused: a 0x19 request needs a sub-function byte, e.g. 1902FF.")
        return request
    if sid in FORBIDDEN_SERVICES:
        raise SafetyError(
            f"Refused: {_service_name(sid)} can change the vehicle's state and is never "
            "allowed by this server."
        )
    raise SafetyError(
        f"Refused: {_service_name(sid)} is not on the read-only allowlist "
        f"(OBD {', '.join(f'{s:02X}' for s in OBD_READ_SERVICES)}"
        + (f"; UDS {', '.join(f'{s:02X}' for s in UDS_READ_SERVICES)}" if policy.allow_uds_read
           else "")
        + ")."
    )


def check_clear_request(policy: Policy) -> str:
    """The only way to obtain the service 04 request, used by the two-step clear flow."""
    if not policy.allow_clear:
        raise SafetyError(
            f"Refused: clearing codes is disabled. The owner can enable it by setting "
            f"{ENV_ALLOW_CLEAR}=1."
        )
    return "04"


@dataclass(frozen=True)
class RawCommand:
    kind: str  # "at" (adapter query) or "obd" (hex request to the vehicle)
    text: str  # normalised command


def check_raw_command(text: str, policy: Policy) -> RawCommand:
    """Validate a command for the raw tool. Raises SafetyError if refused."""
    if not policy.allow_raw:
        raise SafetyError(f"Refused: raw commands are disabled ({ENV_ALLOW_RAW}=1 enables them).")
    _reject_control_chars(text, "command")
    compact = text.replace(" ", "").upper()
    if not compact:
        raise SafetyError("command is empty.")
    if compact.startswith(("AT", "ST")):
        if compact in RAW_AT_ALLOWLIST:
            return RawCommand("at", compact)
        raise SafetyError(
            f"Refused: adapter command {compact!r} is not on the read-only allowlist "
            f"({', '.join(RAW_AT_ALLOWLIST)}). Adapter settings and headers cannot be changed "
            "through raw commands; use the header parameter to address one ECU."
        )
    return RawCommand("obd", check_request(text, policy))


# ---------------------------------------------------------------------------- clear tokens


@dataclass
class _PendingClear:
    token: str
    expires_at: float
    snapshot: Any


class ClearTokenStore:
    """One outstanding one-time token for the two-step clear flow.

    * issue() replaces any previous token.
    * consume() always removes the outstanding token, valid or not, so a token can be
      tried exactly once; it returns the snapshot taken in step one.
    * Tokens expire after ``lifetime`` seconds of the injected ``clock``.
    * invalidate() drops the token (called on disconnect / reconnect).
    """

    def __init__(
        self, clock: Callable[[], float] = time.monotonic,
        lifetime: float = CLEAR_TOKEN_LIFETIME_S,
    ) -> None:
        self._clock = clock
        self._lifetime = lifetime
        self._pending: _PendingClear | None = None

    @property
    def lifetime(self) -> float:
        return self._lifetime

    def issue(self, snapshot: Any) -> str:
        token = secrets.token_hex(8)
        self._pending = _PendingClear(token, self._clock() + self._lifetime, snapshot)
        return token

    def consume(self, token: str) -> Any:
        pending, self._pending = self._pending, None
        if pending is None:
            raise SafetyError(
                "No clear is pending (tokens are single-use and are dropped on disconnect). "
                "Call obd_clear_dtcs without a token first."
            )
        # Case-insensitive (tokens are hex; a model may echo them upper-cased), still
        # compared in constant time.
        if not isinstance(token, str) or not hmac.compare_digest(
            token.strip().lower().encode("utf-8", "replace"), pending.token.lower().encode()
        ):
            raise SafetyError(
                "Wrong confirm_token; the pending clear was cancelled. Call obd_clear_dtcs "
                "without a token to start again."
            )
        if self._clock() > pending.expires_at:
            raise SafetyError(
                f"The confirm_token expired (valid {self._lifetime:.0f} s). Call obd_clear_dtcs "
                "without a token to start again."
            )
        return pending.snapshot

    def invalidate(self) -> None:
        self._pending = None

    @property
    def has_pending(self) -> bool:
        return self._pending is not None
