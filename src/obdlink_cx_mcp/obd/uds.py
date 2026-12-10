"""UDS (ISO 14229-1) response parsing: negative responses, ReadDataByIdentifier, DTCs.

Pure functions, no I/O. ``payload`` arguments follow the package convention: the
reassembled service payload whose first byte is the response SID (0x62, 0x59 or 0x7F).
"""

from __future__ import annotations

from .dtc import decode_dtc

__all__ = [
    "DTC_STATUS_BITS",
    "NRC_NAMES",
    "decode_dtc_status",
    "describe_nrc",
    "format_did_data",
    "parse_negative",
    "parse_read_did",
    "parse_uds_dtc_report",
    "parse_uds_dtcs",
]

NRC_NAMES: dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x25: "noResponseFromSubnetComponent",
    0x26: "failurePreventsExecutionOfRequestedAction",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x34: "authenticationRequired",
    0x35: "invalidKey",
    0x36: "exceedNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted",
    0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceived-ResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
    0x81: "rpmTooHigh",
    0x82: "rpmTooLow",
    0x83: "engineIsRunning",
    0x84: "engineIsNotRunning",
    0x85: "engineRunTimeTooLow",
    0x86: "temperatureTooHigh",
    0x87: "temperatureTooLow",
    0x88: "vehicleSpeedTooHigh",
    0x89: "vehicleSpeedTooLow",
    0x8A: "throttle/PedalTooHigh",
    0x8B: "throttle/PedalTooLow",
    0x8C: "transmissionRangeNotInNeutral",
    0x8D: "transmissionRangeNotInGear",
    0x8F: "brakeSwitch(es)NotClosed",
    0x90: "shifterLeverNotInPark",
    0x91: "torqueConverterClutchLocked",
    0x92: "voltageTooHigh",
    0x93: "voltageTooLow",
}

# DTC status byte bits (ISO 14229-1 DTCStatusMask), bit 0 first.
DTC_STATUS_BITS: tuple[str, ...] = (
    "testFailed",
    "testFailedThisOperationCycle",
    "pendingDTC",
    "confirmedDTC",
    "testNotCompletedSinceLastClear",
    "testFailedSinceLastClear",
    "testNotCompletedThisOperationCycle",
    "warningIndicatorRequested",
)


def describe_nrc(nrc: int) -> str:
    """Name a negative response code, e.g. ``"requestOutOfRange (0x31)"``.

    Unknown codes return ``"unknown NRC 0xNN"``.
    """
    name = NRC_NAMES.get(nrc)
    if name is None:
        return f"unknown NRC 0x{nrc:02X}"
    return f"{name} (0x{nrc:02X})"


def parse_negative(payload: bytes) -> tuple[int, int] | None:
    """Return ``(rejected_sid, nrc)`` for a ``7F <sid> <nrc>`` payload, None otherwise.

    Raises ValueError for an empty payload or a truncated negative response.
    """
    if not payload:
        raise ValueError("empty payload")
    if payload[0] != 0x7F:
        return None
    if len(payload) < 3:
        raise ValueError(
            f"truncated negative response ({len(payload)} bytes, expected 7F <sid> <nrc>)"
        )
    return payload[1], payload[2]


def _reject_negative(payload: bytes, what: str) -> None:
    neg = parse_negative(payload)
    if neg is not None:
        raise ValueError(
            f"{what}: negative response to service 0x{neg[0]:02X}: {describe_nrc(neg[1])}"
        )


def parse_read_did(payload: bytes) -> tuple[int, bytes]:
    """Parse a ReadDataByIdentifier positive response ``62 <DID hi> <DID lo> <data...>``.

    Returns ``(did, data)``; data may be empty. Raises ValueError for a negative
    response (message includes the NRC name), a wrong SID, or fewer than 3 bytes.
    """
    payload = bytes(payload)
    _reject_negative(payload, "ReadDataByIdentifier")
    if payload[0] != 0x62:
        raise ValueError(
            f"not a ReadDataByIdentifier response: SID 0x{payload[0]:02X} (expected 0x62)"
        )
    if len(payload) < 3:
        raise ValueError(f"ReadDataByIdentifier response too short ({len(payload)} bytes)")
    return (payload[1] << 8) | payload[2], payload[3:]


def format_did_data(data: bytes) -> dict:
    """Present DID data several ways: ``{"hex", "ascii", "uint", "length"}``.

    ``ascii`` is the text if every byte is printable ASCII once trailing ``00``/``FF``/
    space padding is removed (None otherwise or if empty). ``uint`` is the big-endian
    unsigned value when 1 to 4 bytes long, else None.
    """
    data = bytes(data)
    stripped = data.rstrip(b"\x00\xff ")
    ascii_text: str | None = None
    if stripped and all(0x20 <= b <= 0x7E for b in stripped):
        ascii_text = stripped.decode("ascii")
    return {
        "hex": data.hex().upper(),
        "ascii": ascii_text,
        "uint": int.from_bytes(data, "big") if 1 <= len(data) <= 4 else None,
        "length": len(data),
    }


def decode_dtc_status(status: int) -> list[str]:
    """Names of the ISO 14229-1 status bits set in ``status`` (bit 0 first)."""
    return [name for bit, name in enumerate(DTC_STATUS_BITS) if status & (1 << bit)]


def parse_uds_dtcs(payload: bytes) -> list[dict]:
    """Parse ReadDTCInformation reportDTCByStatusMask: ``59 02 <availability mask> <records>``.

    Each 4-byte record is a 3-byte DTC plus a status byte::

        {"dtc_hex": "030100", "code": "P0301", "failure_type": "00", "status": 0x09,
         "status_flags": ["testFailed", "confirmedDTC"]}

    ``dtc_hex`` is the raw 3-byte DTC and is the primary identifier: UDS DTC numbering is
    manufacturer defined unless the ECU reports SAE format. ``code`` renders the first two
    bytes the SAE J2012 way and ``failure_type`` is the third byte; both are only an
    interpretation.

    All-zero records are skipped; a trailing partial record is ignored.
    Raises ValueError for a negative response, wrong SID or sub-function, or fewer than
    2 bytes.
    """
    return parse_uds_dtc_report(payload)[1]


def parse_uds_dtc_report(payload: bytes) -> tuple[int, list[dict]]:
    """Like :func:`parse_uds_dtcs`, but also return the DTCStatusAvailabilityMask: the
    status bits this ECU supports (0 when the response is too short to carry it)."""
    payload = bytes(payload)
    _reject_negative(payload, "ReadDTCInformation")
    if payload[0] != 0x59:
        raise ValueError(
            f"not a ReadDTCInformation response: SID 0x{payload[0]:02X} (expected 0x59)"
        )
    if len(payload) < 2:
        raise ValueError("ReadDTCInformation response too short (no sub-function byte)")
    if payload[1] != 0x02:
        raise ValueError(
            f"unsupported ReadDTCInformation sub-function 0x{payload[1]:02X} "
            "(only 0x02 reportDTCByStatusMask is parsed)"
        )
    body = payload[3:]
    out: list[dict] = []
    for i in range(0, len(body) - 3, 4):
        b1, b2, ftb, status = body[i:i + 4]
        if b1 == b2 == ftb == status == 0:
            continue
        out.append({
            "dtc_hex": f"{b1:02X}{b2:02X}{ftb:02X}",
            "code": decode_dtc(b1, b2),
            "failure_type": f"{ftb:02X}",
            "status": status,
            "status_flags": decode_dtc_status(status),
        })
    return (payload[2] if len(payload) > 2 else 0), out
