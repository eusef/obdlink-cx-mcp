"""Service 09 (vehicle information) parsers and basic VIN decoding.

Pure functions, no I/O. ``payload`` arguments follow the package convention: the
reassembled service payload whose first byte is the response SID (0x49), followed by
the info type (02 VIN, 04 CALID, 06 CVN, 0A ECU name).
"""

from __future__ import annotations

__all__ = [
    "WMI_MANUFACTURERS",
    "decode_vin_basics",
    "parse_calibration_ids",
    "parse_cvns",
    "parse_ecu_name",
    "parse_vin",
]

_VIN_ALPHABET = frozenset("0123456789ABCDEFGHJKLMNPRSTUVWXYZ")  # no I, O, Q
_VIN_LEN = 17


def _check_mode09(payload: bytes, info_type: int, what: str) -> None:
    if len(payload) < 2:
        raise ValueError(f"{what} payload too short ({len(payload)} bytes)")
    if payload[0] != 0x49:
        raise ValueError(f"not a service 09 response: SID 0x{payload[0]:02X} (expected 0x49)")
    if payload[1] != info_type:
        raise ValueError(
            f"not a {what} response: info type 0x{payload[1]:02X} (expected 0x{info_type:02X})"
        )


def _split_items(body: bytes, item_len: int) -> list[bytes]:
    """Split ``[count] item item ...`` where the count byte may be missing.

    If the body length is one more than a multiple of ``item_len`` the first byte is
    the count byte (CAN form). If it is an exact multiple there is no count byte.
    Otherwise the first byte is taken as the count and a trailing partial item is kept.
    The count value itself is not trusted; the bytes present decide.
    """
    if len(body) % item_len != 0:
        body = body[1:]
    return [body[i:i + item_len] for i in range(0, len(body), item_len)]


def _ascii(item: bytes) -> str:
    """Decode a null-padded ASCII field; non-printable bytes are dropped."""
    return "".join(chr(b) for b in item if 0x20 <= b <= 0x7E).strip()


def _legacy_frames(payload: bytes) -> bytes | None:
    """Non-CAN VIN: 7-byte frames ``49 02 <n> d d d d`` concatenated. Return the data."""
    if len(payload) < 14 or len(payload) % 7:
        return None
    frames = [payload[i:i + 7] for i in range(0, len(payload), 7)]
    if not all(f[0] == 0x49 and f[1] == 0x02 for f in frames):
        return None
    return b"".join(f[3:] for f in frames)


def _find_vin(data: bytes) -> str | None:
    """Return the single run of exactly 17 valid VIN characters, if there is one."""
    runs: list[str] = []
    current: list[str] = []
    for b in data + b"\x00":  # sentinel ends the last run
        ch = chr(b)
        if ch in _VIN_ALPHABET:
            current.append(ch)
        else:
            if current:
                runs.append("".join(current))
            current = []
    candidates = [r for r in runs if len(r) == _VIN_LEN]
    return candidates[0] if len(candidates) == 1 else None


def parse_vin(payload: bytes) -> str | None:
    """Extract the VIN from a service 09 info type 02 response.

    Handles the CAN form ``49 02 01 <17 ASCII>``, a missing count byte, leading
    ``00``/``FF`` padding, and concatenated legacy (non-CAN) frames
    ``49 02 01 00 00 00 'W' 49 02 02 ...``. Returns None unless exactly one run of 17
    valid VIN characters (0-9, A-Z without I, O, Q) is present.

    Raises ValueError for a wrong SID / info type or a payload shorter than 2 bytes.
    """
    payload = bytes(payload)
    _check_mode09(payload, 0x02, "VIN")
    legacy = _legacy_frames(payload)
    data = legacy if legacy is not None else payload[2:]
    return _find_vin(data)


def parse_calibration_ids(payload: bytes) -> list[str]:
    """Parse service 09 info type 04 (calibration IDs): ``49 04 <count> <16-byte items>``.

    Each item is ASCII, null padded. Empty items are skipped.
    """
    payload = bytes(payload)
    _check_mode09(payload, 0x04, "calibration ID")
    items = (_ascii(i) for i in _split_items(payload[2:], 16))
    return [i for i in items if i]


def parse_cvns(payload: bytes) -> list[str]:
    """Parse service 09 info type 06 (CVNs): ``49 06 <count> <4-byte items>``.

    Returns each complete 4-byte CVN as 8 uppercase hex characters. A trailing partial
    item is ignored.
    """
    payload = bytes(payload)
    _check_mode09(payload, 0x06, "CVN")
    return [i.hex().upper() for i in _split_items(payload[2:], 4) if len(i) == 4]


def parse_ecu_name(payload: bytes) -> str | None:
    """Parse service 09 info type 0A (ECU name): ``49 0A <count> <20 bytes ASCII>``.

    The 20 bytes are typically a 4-character acronym, ``-``, and a 15-character name,
    null padded (e.g. ``ECM\\0-EngineControl``). Nulls are removed. Returns None if
    nothing printable remains.
    """
    payload = bytes(payload)
    _check_mode09(payload, 0x0A, "ECU name")
    body = payload[2:]
    if body and (len(body) % 20 == 1 or body[0] < 0x20):
        body = body[1:]  # count byte (a name never starts with a control character)
    name = _ascii(body[:20])
    return name or None


# --------------------------------------------------------------------------- VIN basics

_TRANSLITERATION = {
    **{str(n): n for n in range(10)},
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9,
    "S": 2, "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
}
_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)

# Position 10 year codes for 1980-2009; each repeats every 30 years.
_YEAR_CODES = "ABCDEFGHJKLMNPRSTVWXY123456789"
_YEAR_BASE = {code: 1980 + i for i, code in enumerate(_YEAR_CODES)}

# World manufacturer identifiers we are certain of. Anything else -> None.
WMI_MANUFACTURERS: dict[str, str] = {
    "WAU": "Audi",
    "WA1": "Audi (SUV)",
    "WBA": "BMW",
    "WBS": "BMW M",
    "WDB": "Mercedes-Benz",
    "WDD": "Mercedes-Benz",
    "WMW": "MINI",
    "WP0": "Porsche",
    "WP1": "Porsche (SUV)",
    "WVW": "Volkswagen",
    "WV1": "Volkswagen Commercial Vehicles",
    "WV2": "Volkswagen (bus/van)",
    "3VW": "Volkswagen (Mexico)",
    "1FA": "Ford",
    "1FT": "Ford (truck)",
    "1G1": "Chevrolet",
    "1HG": "Honda (USA)",
    "JHM": "Honda (Japan)",
    "JN1": "Nissan (Japan)",
    "1N4": "Nissan (USA)",
    "4T1": "Toyota (USA)",
    "5YJ": "Tesla",
    "KMH": "Hyundai",
    "SAJ": "Jaguar",
    "SAL": "Land Rover",
    "YV1": "Volvo Cars",
    "ZFF": "Ferrari",
    "VF1": "Renault",
    "VF3": "Peugeot",
}


def _region(first: str) -> str | None:
    """ISO 3780 continent from the first VIN character."""
    if first in "12345":
        return "North America"
    if first in "67":
        return "Oceania"
    if first in "89":
        return "South America"
    if "A" <= first <= "H":
        return "Africa"
    if "J" <= first <= "R":
        return "Asia"
    if "S" <= first <= "Z":
        return "Europe"
    return None


def _check_digit(vin: str) -> str:
    total = sum(_TRANSLITERATION[c] * w for c, w in zip(vin, _WEIGHTS, strict=True))
    rem = total % 11
    return "X" if rem == 10 else str(rem)


def decode_vin_basics(vin: str) -> dict:
    """Decode the structure of a 17-character VIN (ISO 3779, 49 CFR 565).

    Returns WMI / VDS / VIS, the ISO 3780 region, the manufacturer only when the WMI
    is in a small table of certain entries (else None), check digit validity, and
    model-year candidates from position 10.

    The model-year code repeats every 30 years, so all candidates are returned. A single
    ``model_year`` is chosen only for North American VINs (first character 1-5), using
    the 49 CFR 565 rule for vehicles up to 10,000 lb GVWR: a numeric position 7 means
    1980-2009, a letter means 2010-2039. ``model_year_rule`` says what was applied.

    Raises ValueError if ``vin`` is not 17 alphanumeric characters.
    """
    if not isinstance(vin, str):
        raise TypeError(f"VIN must be a string, got {type(vin).__name__}")
    v = vin.strip().upper()
    if len(v) != _VIN_LEN or not v.isascii() or not v.isalnum():
        raise ValueError(f"VIN must be 17 letters/digits, got {vin!r}")

    bad_chars = sorted({c for c in v if c not in _VIN_ALPHABET})
    out: dict = {
        "vin": v,
        "wmi": v[:3],
        "vds": v[3:9],
        "vis": v[9:],
        "region": _region(v[0]),
        "manufacturer": WMI_MANUFACTURERS.get(v[:3]),
        "valid_characters": not bad_chars,
        "invalid_characters": bad_chars,
    }

    if bad_chars:
        out["check_digit_valid"] = None
        out["check_digit_expected"] = None
    else:
        expected = _check_digit(v)
        out["check_digit_valid"] = v[8] == expected
        out["check_digit_expected"] = expected
    out["check_digit_note"] = (
        "Position 9 check digit is mandatory for North American VINs; many European and "
        "other non-North-American VINs do not use it, so an invalid check digit there is "
        "normal and not evidence of a bad VIN."
    )

    code = v[9]
    base = _YEAR_BASE.get(code)
    if base is None:
        out["model_year_candidates"] = []
        out["model_year"] = None
        out["model_year_rule"] = (
            f"position 10 '{code}' is not a model-year code (0, I, O, Q, U and Z are never used)"
        )
        return out

    candidates = [base, base + 30]
    out["model_year_candidates"] = candidates
    if v[0] in "12345":
        if v[6].isdigit():
            year = base
            rule = "North American rule (49 CFR 565): position 7 is numeric -> 1980-2009 cycle"
        else:
            year = base + 30
            rule = "North American rule (49 CFR 565): position 7 is a letter -> 2010-2039 cycle"
        out["model_year"] = year
        out["model_year_rule"] = (
            rule + "; applies to passenger cars, MPVs and light trucks up to 10,000 lb GVWR"
        )
    else:
        out["model_year"] = None
        out["model_year_rule"] = (
            "no disambiguation: the position 7 rule only applies to North American VINs; "
            "outside North America position 10 is only recommended (ISO 3779) to be the "
            "model year and may mean something else"
        )
    return out
