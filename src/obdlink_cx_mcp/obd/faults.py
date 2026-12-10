"""Explain manufacturer fault records: profiles, an offline dictionary, and matching.

Pure functions and data, no I/O except loading the bundled JSON dictionary.

Vocabulary:

* A **profile** scopes interpretation to one manufacturer, vehicle platform and ECU family
  (e.g. Audi MLB evo, address 5F infotainment). It names the module's default address, the
  code format its fault records use, and which identification DIDs to read.
* A **source** is one block of the dictionary: definitions for one profile and code format,
  plus the ECU identifiers the source requires (``applies_to``) and its redistribution
  basis. Only sources with documented redistribution rights may be bundled.
* An **interpretation** is ``exact`` (code found and every identifier the source requires
  was read and matches), ``candidate`` (code found, but a required identifier is missing,
  differs, or the source names no ECU criteria) or ``unknown`` (no definition).

What the ECU reported (raw code, status byte and flags) is kept apart from the
interpretation and never changes with the lookup result.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

from .uds import DTC_STATUS_BITS

__all__ = [
    "CODE_FORMAT_ISO14229_3BYTE",
    "DICTIONARY_FORMAT",
    "PROFILES",
    "FaultDictionary",
    "FaultDictionaryError",
    "FaultProfile",
    "Source",
    "definition_coverage",
    "fault_record",
    "interpret",
    "load_bundled_dictionary",
    "status_view",
]

# The 3-byte DTC exactly as the ECU sends it in ReadDTCInformation (ISO 14229-1).
CODE_FORMAT_ISO14229_3BYTE = "iso14229_3byte"

# Version of the dictionary file layout this module reads.
DICTIONARY_FORMAT = 1

BUNDLED_DICTIONARY = "fault_definitions.json"

_CODE_RE = re.compile(r"[0-9A-F]{6}")


class FaultDictionaryError(ValueError):
    """A dictionary file is malformed or a source lacks redistribution rights."""


@dataclass(frozen=True)
class FaultProfile:
    """Where a module lives and how its fault records and identifiers are read."""

    id: str
    manufacturer: str
    platform: str
    ecu_family: str
    ecu_header: str  # physical request id
    response_id: str | None  # ECU response id; None = automatic
    code_format: str
    # Identifier name -> DID (4 hex digits) read with UDS 0x22 before matching.
    identifiers: Mapping[str, str]
    # True when the third DTC byte is a separate native subcode (e.g. SAE failure type).
    third_byte_is_subcode: bool = False
    notes: tuple[str, ...] = ()

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "manufacturer": self.manufacturer, "platform": self.platform,
                "ecu_family": self.ecu_family, "ecu_header": self.ecu_header,
                "response_id": self.response_id, "code_format": self.code_format}


AUDI_MLBEVO_5F = FaultProfile(
    id="audi-mlbevo-5f",
    manufacturer="Audi",
    platform="MLB evo (for example Q7 4M)",
    ecu_family="5F information electronics (MMI main unit)",
    ecu_header="773",
    response_id="7DD",
    code_format=CODE_FORMAT_ISO14229_3BYTE,
    identifiers={
        "part_number": "F187",
        "software_version": "F189",
        "hardware_number": "F191",
        "system_name": "F197",
        # VW-group ASAM/ODX dataset name and version. Not yet confirmed on a test car.
        "asam_dataset": "F19E",
        "asam_version": "F1A2",
    },
    notes=(
        ("VW-group fault numbers are manufacturer internal: all three bytes form the code, "
         "so no SAE failure-type meaning is given to the third byte."),
    ),
)

PROFILES: dict[str, FaultProfile] = {p.id: p for p in (AUDI_MLBEVO_5F,)}


@dataclass(frozen=True)
class Source:
    """One dictionary source: definitions for one profile and code format."""

    id: str
    title: str
    version: str
    profile: str
    code_format: str
    redistribution_basis: str
    # Identifier name -> accepted values. Every key must be read and match for "exact".
    applies_to: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    definitions: Mapping[str, str] = field(default_factory=dict)

    def cite(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "version": self.version}


@dataclass(frozen=True)
class FaultDictionary:
    version: str
    sources: tuple[Source, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FaultDictionary:
        """Validate and build a dictionary. Raises ValueError with the offending field."""
        if data.get("format") != DICTIONARY_FORMAT:
            raise FaultDictionaryError(f"fault dictionary format must be {DICTIONARY_FORMAT}")
        version = data.get("dictionary_version")
        if not isinstance(version, str) or not version:
            raise FaultDictionaryError("fault dictionary needs a dictionary_version string")
        raw_sources = data.get("sources", [])
        if not isinstance(raw_sources, list):
            raise FaultDictionaryError("fault dictionary sources must be a list")
        return cls(version=version, sources=tuple(_source(s) for s in raw_sources))

    def sources_for(self, profile_id: str | None, code_format: str) -> list[Source]:
        """Sources for exactly this profile and format; none for ``profile_id=None``."""
        if profile_id is None:
            return []
        return [s for s in self.sources
                if s.profile == profile_id and s.code_format == code_format]


def _text(obj: Mapping[str, Any], key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise FaultDictionaryError(f"{where}: {key} must be a non-empty string")
    return value.strip()


def _source(raw: Any) -> Source:
    if not isinstance(raw, Mapping):
        raise FaultDictionaryError("each fault dictionary source must be an object")
    where = f"source {raw.get('id')!r}"
    redistribution = raw.get("redistribution")
    if not isinstance(redistribution, Mapping) or redistribution.get("permitted") is not True:
        raise FaultDictionaryError(f"{where}: redistribution.permitted must be true; only definitions "
                         "with documented redistribution rights may be loaded")
    basis = _text(redistribution, "basis", where)
    applies_raw = raw.get("applies_to", {})
    if not isinstance(applies_raw, Mapping):
        raise FaultDictionaryError(f"{where}: applies_to must be an object")
    applies: dict[str, tuple[str, ...]] = {}
    for name, values in applies_raw.items():
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list) or not values or not all(
                isinstance(v, str) and v.strip() for v in values):
            raise FaultDictionaryError(f"{where}: applies_to.{name} must be a string or list of strings")
        applies[name] = tuple(v.strip() for v in values)
    defs_raw = raw.get("definitions", {})
    if not isinstance(defs_raw, Mapping):
        raise FaultDictionaryError(f"{where}: definitions must be an object")
    definitions: dict[str, str] = {}
    for code, text in defs_raw.items():
        norm = str(code).strip().upper()
        if not _CODE_RE.fullmatch(norm):
            raise FaultDictionaryError(f"{where}: code {code!r} is not 6 hex digits")
        if not isinstance(text, str) or not text.strip():
            raise FaultDictionaryError(f"{where}: definition for {norm} must be a non-empty string")
        definitions[norm] = text.strip()
    return Source(
        id=_text(raw, "id", where), title=_text(raw, "title", where),
        version=_text(raw, "version", where), profile=_text(raw, "profile", where).lower(),
        code_format=_text(raw, "code_format", where), redistribution_basis=basis,
        applies_to=applies, definitions=definitions,
    )


def load_bundled_dictionary() -> FaultDictionary:
    text = resources.files(__package__).joinpath(BUNDLED_DICTIONARY).read_text("utf-8")
    return FaultDictionary.from_dict(json.loads(text))


# ---------------------------------------------------------------------------- status


def status_view(status: int, availability: int) -> dict[str, Any]:
    """Status flags as True/False, or None where the ECU's availability mask says the bit
    is not supported (unknown, not False)."""
    flags: dict[str, bool | None] = {}
    for bit, name in enumerate(DTC_STATUS_BITS):
        flags[name] = bool(status & (1 << bit)) if availability & (1 << bit) else None
    return {
        "status": f"{status:02X}",
        "currently_failing": flags["testFailed"],
        "confirmed": flags["confirmedDTC"],
        "status_flags": flags,
    }


# ---------------------------------------------------------------------------- lookup


def interpret(raw_code: str, code_format: str, profile_id: str | None,
              identifiers: Mapping[str, str], dictionary: FaultDictionary) -> dict[str, Any]:
    """Look ``raw_code`` up in the sources for exactly this profile and code format.

    ``identifiers`` holds the ECU identifiers that were read (name -> value). Sources of
    other profiles are never consulted; ``profile_id=None`` (an unrecognised profile)
    consults none and always gets ``unknown``.
    """
    code = raw_code.strip().upper()
    hits: list[dict[str, Any]] = []
    for source in dictionary.sources_for(profile_id, code_format):
        text = source.definitions.get(code)
        if text is None:
            continue
        match, reason, missing = _applicability(source, identifiers)
        hits.append({"description": text, "match": match, "source": source.cite(),
                     "reason": f"code {code} ({code_format}) is defined in source "
                               f"{source.id} {source.version}; {reason}",
                     "missing_identifiers": missing})
    if not hits:
        reason = (f"no source for profile {profile_id!r} defines code {code} ({code_format})"
                  if profile_id is not None
                  else "the profile is not recognised, so no definitions are applied")
        return {"match": "unknown", "definitions": [], "reason": reason}
    best = "exact" if any(h["match"] == "exact" for h in hits) else "candidate"
    return {"match": best, "definitions": [h for h in hits if h["match"] == best]}


def _applicability(source: Source,
                   identifiers: Mapping[str, str]) -> tuple[str, str, list[str]]:
    if not source.applies_to:
        return "candidate", "the source names no ECU applicability criteria", []
    missing = [name for name in source.applies_to if not identifiers.get(name)]
    mismatched = [name for name, accepted in source.applies_to.items()
                  if identifiers.get(name) and identifiers[name].strip() not in accepted]
    if not missing and not mismatched:
        matched = ", ".join(f"{n}={identifiers[n].strip()}" for n in source.applies_to)
        return "exact", f"the ECU's {matched} satisfies the source's applicability", []
    parts = []
    if missing:
        parts.append(f"required identifier(s) not read: {', '.join(missing)}")
    for name in mismatched:
        parts.append(f"{name} is {identifiers[name].strip()!r}, the source covers "
                     f"{', '.join(repr(v) for v in source.applies_to[name])}")
    return "candidate", "; ".join(parts), missing


def fault_record(raw_code: str, status: int, availability: int,
                 profile: FaultProfile | None) -> dict[str, Any]:
    """What the ECU reported, independent of any lookup."""
    code = raw_code.strip().upper()
    subcode = code[4:6] if profile is not None and profile.third_byte_is_subcode else None
    return {"raw_code": code, "native_subcode": subcode, **status_view(status, availability)}


def definition_coverage(interpretations: Iterable[Mapping[str, Any]],
                        dictionary: FaultDictionary, profile_id: str | None,
                        code_format: str) -> dict[str, Any]:
    counts = {"exact": 0, "candidate": 0, "unknown": 0}
    for item in interpretations:
        counts[item["match"]] += 1
    return {"dictionary_version": dictionary.version,
            "sources": [s.cite() for s in dictionary.sources_for(profile_id, code_format)],
            **counts}
