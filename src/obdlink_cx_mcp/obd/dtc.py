"""Diagnostic trouble codes (SAE J2012) and the PID 01 monitor status (SAE J1979).

Pure functions, no I/O. ``payload`` arguments follow the package convention: the
reassembled service payload whose first byte is the response SID (0x43, 0x47, 0x4A).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

__all__ = [
    "DTC_DESCRIPTIONS",
    "MonitorStatus",
    "classify_dtc",
    "decode_dtc",
    "decode_monitor_status",
    "describe_dtc",
    "parse_dtcs",
]

_SYSTEM_LETTERS = "PCBU"
_SYSTEM_NAMES = {"P": "powertrain", "C": "chassis", "B": "body", "U": "network"}
_DTC_SIDS = frozenset({0x43, 0x47, 0x4A})  # stored (03), pending (07), permanent (0A)
_DTC_RE = re.compile(r"^[PCBU][0-3][0-9A-F]{3}$")


# --------------------------------------------------------------------------- decoding


def decode_dtc(b1: int, b2: int) -> str:
    """Decode the two DTC bytes into the five character SAE J2012 code.

    Bits 7-6 of ``b1`` select the system (P/C/B/U), bits 5-4 the first digit (0-3),
    bits 3-0 the second character, and ``b2`` holds the last two hex characters.

    >>> decode_dtc(0x03, 0x01)
    'P0301'
    >>> decode_dtc(0xC1, 0x00)
    'U0100'
    """
    for name, b in (("b1", b1), ("b2", b2)):
        if not isinstance(b, int) or not 0 <= b <= 0xFF:
            raise ValueError(f"DTC byte {name} must be an int 0..255, got {b!r}")
    letter = _SYSTEM_LETTERS[b1 >> 6]
    return f"{letter}{(b1 >> 4) & 0x3}{b1 & 0xF:X}{b2 >> 4:X}{b2 & 0xF:X}"


def parse_dtcs(payload: bytes, *, can: bool = True) -> list[str]:
    """Parse a service 03 / 07 / 0A response into DTC strings.

    CAN (ISO 15765-4) responses carry a DTC count byte after the SID:
    ``43 02 03 01 01 71`` -> ``["P0301", "P0171"]``. The count is used as an upper
    bound; when it disagrees with the bytes actually present, only complete pairs that
    exist are read. Non-CAN responses have no count byte and pad with ``00 00`` pairs.
    ``00 00`` pairs are skipped in both forms, and a trailing odd byte is ignored.
    Order is preserved; duplicates are kept as reported.

    Raises ValueError for an empty payload or an unexpected SID.
    """
    if not payload:
        raise ValueError("empty DTC payload")
    sid = payload[0]
    if sid not in _DTC_SIDS:
        raise ValueError(
            f"not a DTC response: SID 0x{sid:02X} (expected 0x43, 0x47 or 0x4A)"
        )
    if can:
        if len(payload) < 2:
            return []  # no count byte at all: nothing to report
        count = payload[1]
        body = payload[2:]
        pairs = min(count, len(body) // 2)
    else:
        body = payload[1:]
        pairs = len(body) // 2
    codes: list[str] = []
    for i in range(pairs):
        b1, b2 = body[2 * i], body[2 * i + 1]
        if b1 == 0 and b2 == 0:
            continue
        codes.append(decode_dtc(b1, b2))
    return codes


# --------------------------------------------------------------------------- classification

# Third character of generic P0xxx codes (SAE J2012).
_P0_AREAS = {
    "0": "fuel and air metering and auxiliary emission controls",
    "1": "fuel and air metering",
    "2": "fuel and air metering (injector circuit)",
    "3": "ignition system or misfire",
    "4": "auxiliary emission controls",
    "5": "vehicle speed control, idle control system and auxiliary inputs",
    "6": "computer and output circuits",
    "7": "transmission",
    "8": "transmission",
    "9": "transmission",
    "A": "hybrid propulsion",
}
# Third character of generic P2xxx codes (SAE J2012). Only the groups we are sure of.
_P2_AREAS = {
    "0": "fuel and air metering and auxiliary emission controls",
    "1": "fuel and air metering and auxiliary emission controls",
    "2": "fuel and air metering and auxiliary emission controls",
    "3": "ignition system or misfire",
    "4": "auxiliary emission controls",
    "5": "auxiliary inputs",
    "6": "computer and output circuits",
    "7": "transmission",
}
# Third character of generic U0xxx codes (SAE J2012).
_U0_AREAS = {
    "0": "network electrical",
    "1": "network communication",
    "2": "network communication",
    "3": "network software",
    "4": "network data",
}


def _normalise_code(code: str) -> str:
    if not isinstance(code, str):
        raise TypeError(f"DTC must be a string, got {type(code).__name__}")
    norm = code.strip().upper()
    if not _DTC_RE.match(norm):
        raise ValueError(
            f"not a valid DTC: {code!r} (expected a letter P/C/B/U, a digit 0-3 and 3 hex digits)"
        )
    return norm


def classify_dtc(code: str) -> dict:
    """Classify a DTC from its structure alone (SAE J2012).

    Returns ``{"code", "system", "scope", "area", "note"}``:

    * ``system``: powertrain / chassis / body / network.
    * ``scope``: ``"generic"`` (SAE defined, same meaning for every maker) or
      ``"manufacturer"``. P0, P2, P34-P39, C0, B0, U0 and U3 are generic;
      P1, P30-P33, C1, C2, B1, B2, U1 and U2 are manufacturer specific. C3 and B3 are
      reserved by SAE and reported as generic with a note.
    * ``area``: subsystem from the third character where SAE defines one
      (P0, P2 and U0 codes), otherwise None.

    Raises ValueError for a malformed code.
    """
    norm = _normalise_code(code)
    letter, d1, d2 = norm[0], norm[1], norm[2]
    note: str | None = None
    area: str | None = None

    if letter == "P":
        if d1 in ("0", "2"):
            scope = "generic"
            area = (_P0_AREAS if d1 == "0" else _P2_AREAS).get(d2)
        elif d1 == "1":
            scope = "manufacturer"
        else:  # P3xxx
            if d2 in "0123":
                scope = "manufacturer"
            elif d2 in "456789":
                scope = "generic"
            else:
                scope = "generic"
                note = "P3A-P3F codes are reserved by SAE"
    else:
        if d1 == "0":
            scope = "generic"
            if letter == "U":
                area = _U0_AREAS.get(d2)
        elif d1 in ("1", "2"):
            scope = "manufacturer"
        elif letter == "U":  # U3xxx
            scope = "generic"
        else:  # B3xxx, C3xxx
            scope = "generic"
            note = f"{letter}3xxx codes are reserved by SAE"

    if scope == "manufacturer":
        note = "manufacturer specific: meaning depends on the vehicle maker"
    return {
        "code": norm,
        "system": _SYSTEM_NAMES[letter],
        "scope": scope,
        "area": area,
        "note": note,
    }


# --------------------------------------------------------------------------- descriptions


def _build_descriptions() -> dict[str, str]:
    """Curated SAE J2012 generic code definitions.

    Only codes whose generic definition is stable and well known are included. Wording
    follows the common J2012 text; later revisions sometimes reword a title slightly
    (for example "Malfunction" was dropped from many circuit titles) without changing
    the meaning.
    """
    d: dict[str, str] = {}

    def o2_block(start: int, bank: int, sensor: int) -> None:
        loc = f"(Bank {bank} Sensor {sensor})"
        texts = [
            "O2 Sensor Circuit Malfunction",
            "O2 Sensor Circuit Low Voltage",
            "O2 Sensor Circuit High Voltage",
            "O2 Sensor Circuit Slow Response",
            "O2 Sensor Circuit No Activity Detected",
            "O2 Sensor Heater Circuit Malfunction",
        ]
        for i, text in enumerate(texts):
            d[f"P{start + i:04d}"] = f"{text} {loc}"

    def sensor_block(start: int, name: str, with_intermittent: bool = True) -> None:
        suffixes = ["Circuit Malfunction", "Circuit Range/Performance Problem",
                    "Circuit Low Input", "Circuit High Input"]
        if with_intermittent:
            suffixes.append("Circuit Intermittent")
        for i, suffix in enumerate(suffixes):
            d[f"P{start + i:04d}"] = f"{name} {suffix}"

    # Camshaft / crankshaft timing
    d["P0010"] = '"A" Camshaft Position Actuator Circuit (Bank 1)'
    d["P0011"] = '"A" Camshaft Position - Timing Over-Advanced or System Performance (Bank 1)'
    d["P0012"] = '"A" Camshaft Position - Timing Over-Retarded (Bank 1)'
    d["P0013"] = '"B" Camshaft Position Actuator Circuit (Bank 1)'
    d["P0014"] = '"B" Camshaft Position - Timing Over-Advanced or System Performance (Bank 1)'
    d["P0015"] = '"B" Camshaft Position - Timing Over-Retarded (Bank 1)'
    d["P0016"] = "Crankshaft Position - Camshaft Position Correlation (Bank 1 Sensor A)"
    d["P0017"] = "Crankshaft Position - Camshaft Position Correlation (Bank 1 Sensor B)"
    d["P0018"] = "Crankshaft Position - Camshaft Position Correlation (Bank 2 Sensor A)"
    d["P0019"] = "Crankshaft Position - Camshaft Position Correlation (Bank 2 Sensor B)"
    d["P0020"] = '"A" Camshaft Position Actuator Circuit (Bank 2)'
    d["P0021"] = '"A" Camshaft Position - Timing Over-Advanced or System Performance (Bank 2)'
    d["P0022"] = '"A" Camshaft Position - Timing Over-Retarded (Bank 2)'

    # O2 sensor heater control circuits
    for start, loc in ((30, "Bank 1 Sensor 1"), (36, "Bank 1 Sensor 2"),
                       (50, "Bank 2 Sensor 1"), (56, "Bank 2 Sensor 2")):
        d[f"P{start:04d}"] = f"HO2S Heater Control Circuit ({loc})"
        d[f"P{start + 1:04d}"] = f"HO2S Heater Control Circuit Low ({loc})"
        d[f"P{start + 2:04d}"] = f"HO2S Heater Control Circuit High ({loc})"

    d["P0068"] = "MAP/MAF - Throttle Position Correlation"
    d["P0070"] = "Ambient Air Temperature Sensor Circuit"
    d["P0071"] = "Ambient Air Temperature Sensor Range/Performance"
    d["P0072"] = "Ambient Air Temperature Sensor Circuit Low Input"
    d["P0073"] = "Ambient Air Temperature Sensor Circuit High Input"
    d["P0074"] = "Ambient Air Temperature Sensor Circuit Intermittent"
    d["P0087"] = "Fuel Rail/System Pressure - Too Low"
    d["P0088"] = "Fuel Rail/System Pressure - Too High"

    # Air / temperature / throttle sensors
    sensor_block(100, "Mass or Volume Air Flow")
    sensor_block(105, "Manifold Absolute Pressure/Barometric Pressure")
    sensor_block(110, "Intake Air Temperature")
    sensor_block(115, "Engine Coolant Temperature")
    sensor_block(120, "Throttle/Pedal Position Sensor/Switch A")
    d["P0125"] = "Insufficient Coolant Temperature for Closed Loop Fuel Control"
    d["P0126"] = "Insufficient Coolant Temperature for Stable Operation"
    d["P0128"] = "Coolant Thermostat (Coolant Temperature Below Thermostat Regulating Temperature)"

    # O2 sensors
    o2_block(130, 1, 1)
    o2_block(136, 1, 2)
    o2_block(142, 1, 3)
    o2_block(150, 2, 1)
    o2_block(156, 2, 2)
    o2_block(162, 2, 3)

    # Fuel trim
    d["P0170"] = "Fuel Trim Malfunction (Bank 1)"
    d["P0171"] = "System Too Lean (Bank 1)"
    d["P0172"] = "System Too Rich (Bank 1)"
    d["P0173"] = "Fuel Trim Malfunction (Bank 2)"
    d["P0174"] = "System Too Lean (Bank 2)"
    d["P0175"] = "System Too Rich (Bank 2)"
    d["P0180"] = "Fuel Temperature Sensor A Circuit Malfunction"
    d["P0190"] = "Fuel Rail Pressure Sensor Circuit Malfunction"
    d["P0191"] = "Fuel Rail Pressure Sensor Circuit Range/Performance"
    d["P0192"] = "Fuel Rail Pressure Sensor Circuit Low Input"
    d["P0193"] = "Fuel Rail Pressure Sensor Circuit High Input"

    # Injectors
    d["P0200"] = "Injector Circuit Malfunction"
    for cyl in range(1, 13):
        d[f"P{200 + cyl:04d}"] = f"Injector Circuit Malfunction - Cylinder {cyl}"
    d["P0217"] = "Engine Overtemperature Condition"
    d["P0219"] = "Engine Overspeed Condition"
    sensor_block(220, "Throttle/Pedal Position Sensor/Switch B", with_intermittent=False)
    d["P0230"] = "Fuel Pump Primary Circuit Malfunction"
    d["P0234"] = "Turbocharger/Supercharger Overboost Condition"
    for cyl in range(1, 13):
        base = 261 + 3 * (cyl - 1)
        d[f"P{base:04d}"] = f"Cylinder {cyl} Injector Circuit Low"
        d[f"P{base + 1:04d}"] = f"Cylinder {cyl} Injector Circuit High"
        d[f"P{base + 2:04d}"] = f"Cylinder {cyl} Contribution/Balance"
    d["P0299"] = "Turbocharger/Supercharger Underboost"

    # Ignition / misfire
    d["P0300"] = "Random/Multiple Cylinder Misfire Detected"
    for cyl in range(1, 13):
        d[f"P{300 + cyl:04d}"] = f"Cylinder {cyl} Misfire Detected"
    d["P0313"] = "Misfire Detected with Low Fuel"
    d["P0314"] = "Single Cylinder Misfire (Cylinder not Specified)"
    d["P0320"] = "Ignition/Distributor Engine Speed Input Circuit Malfunction"
    d["P0325"] = "Knock Sensor 1 Circuit Malfunction (Bank 1 or Single Sensor)"
    d["P0326"] = "Knock Sensor 1 Circuit Range/Performance (Bank 1 or Single Sensor)"
    d["P0327"] = "Knock Sensor 1 Circuit Low Input (Bank 1 or Single Sensor)"
    d["P0328"] = "Knock Sensor 1 Circuit High Input (Bank 1 or Single Sensor)"
    d["P0330"] = "Knock Sensor 2 Circuit Malfunction (Bank 2)"
    d["P0331"] = "Knock Sensor 2 Circuit Range/Performance (Bank 2)"
    d["P0332"] = "Knock Sensor 2 Circuit Low Input (Bank 2)"
    d["P0333"] = "Knock Sensor 2 Circuit High Input (Bank 2)"
    sensor_block(335, "Crankshaft Position Sensor A")
    d["P0340"] = "Camshaft Position Sensor Circuit Malfunction"
    d["P0341"] = "Camshaft Position Sensor Circuit Range/Performance"
    for i, coil in enumerate("ABCDEFGHIJKL"):
        d[f"P{351 + i:04d}"] = f"Ignition Coil {coil} Primary/Secondary Circuit Malfunction"

    # Auxiliary emission controls
    d["P0400"] = "Exhaust Gas Recirculation Flow Malfunction"
    d["P0401"] = "Exhaust Gas Recirculation Flow Insufficient Detected"
    d["P0402"] = "Exhaust Gas Recirculation Flow Excessive Detected"
    d["P0403"] = "Exhaust Gas Recirculation Circuit Malfunction"
    d["P0404"] = "Exhaust Gas Recirculation Circuit Range/Performance"
    d["P0405"] = "Exhaust Gas Recirculation Sensor A Circuit Low"
    d["P0406"] = "Exhaust Gas Recirculation Sensor A Circuit High"
    d["P0410"] = "Secondary Air Injection System Malfunction"
    d["P0411"] = "Secondary Air Injection System Incorrect Flow Detected"
    d["P0420"] = "Catalyst System Efficiency Below Threshold (Bank 1)"
    d["P0421"] = "Warm Up Catalyst Efficiency Below Threshold (Bank 1)"
    d["P0430"] = "Catalyst System Efficiency Below Threshold (Bank 2)"
    d["P0431"] = "Warm Up Catalyst Efficiency Below Threshold (Bank 2)"
    evap = "Evaporative Emission Control System"
    d["P0440"] = f"{evap} Malfunction"
    d["P0441"] = f"{evap} Incorrect Purge Flow"
    d["P0442"] = f"{evap} Leak Detected (small leak)"
    d["P0443"] = f"{evap} Purge Control Valve Circuit Malfunction"
    d["P0444"] = f"{evap} Purge Control Valve Circuit Open"
    d["P0445"] = f"{evap} Purge Control Valve Circuit Shorted"
    d["P0446"] = f"{evap} Vent Control Circuit Malfunction"
    d["P0447"] = f"{evap} Vent Control Circuit Open"
    d["P0448"] = f"{evap} Vent Control Circuit Shorted"
    d["P0449"] = f"{evap} Vent Valve/Solenoid Circuit Malfunction"
    d["P0450"] = f"{evap} Pressure Sensor Malfunction"
    d["P0451"] = f"{evap} Pressure Sensor Range/Performance"
    d["P0452"] = f"{evap} Pressure Sensor Low Input"
    d["P0453"] = f"{evap} Pressure Sensor High Input"
    d["P0454"] = f"{evap} Pressure Sensor Intermittent"
    d["P0455"] = f"{evap} Leak Detected (gross leak)"
    d["P0456"] = f"{evap} Leak Detected (very small leak)"
    d["P0457"] = f"{evap} Leak Detected (fuel cap loose/off)"
    d["P0460"] = "Fuel Level Sensor Circuit Malfunction"
    d["P0461"] = "Fuel Level Sensor Circuit Range/Performance"
    d["P0462"] = "Fuel Level Sensor Circuit Low Input"
    d["P0463"] = "Fuel Level Sensor Circuit High Input"
    d["P0480"] = "Cooling Fan 1 Control Circuit Malfunction"

    # Vehicle speed / idle control
    d["P0500"] = "Vehicle Speed Sensor Malfunction"
    d["P0501"] = "Vehicle Speed Sensor Range/Performance"
    d["P0505"] = "Idle Control System Malfunction"
    d["P0506"] = "Idle Control System RPM Lower Than Expected"
    d["P0507"] = "Idle Control System RPM Higher Than Expected"
    d["P0520"] = "Engine Oil Pressure Sensor/Switch Circuit Malfunction"
    d["P0560"] = "System Voltage Malfunction"
    d["P0562"] = "System Voltage Low"
    d["P0563"] = "System Voltage High"

    # Computer and output circuits
    d["P0600"] = "Serial Communication Link Malfunction"
    d["P0601"] = "Internal Control Module Memory Check Sum Error"
    d["P0602"] = "Control Module Programming Error"
    d["P0603"] = "Internal Control Module Keep Alive Memory (KAM) Error"
    d["P0604"] = "Internal Control Module Random Access Memory (RAM) Error"
    d["P0605"] = "Internal Control Module Read Only Memory (ROM) Error"
    d["P0606"] = "Control Module Processor"

    # Transmission
    d["P0700"] = "Transmission Control System Malfunction"
    d["P0705"] = "Transmission Range Sensor Circuit Malfunction (PRNDL Input)"
    d["P0710"] = "Transmission Fluid Temperature Sensor Circuit Malfunction"
    d["P0715"] = "Input/Turbine Speed Sensor Circuit Malfunction"
    d["P0720"] = "Output Speed Sensor Circuit Malfunction"
    d["P0730"] = "Incorrect Gear Ratio"
    for gear in range(1, 6):
        d[f"P{730 + gear:04d}"] = f"Gear {gear} Incorrect Ratio"
    d["P0736"] = "Reverse Incorrect Ratio"
    d["P0740"] = "Torque Converter Clutch Circuit Malfunction"
    d["P0741"] = "Torque Converter Clutch Circuit Performance or Stuck Off"
    for i, sol in enumerate("ABCD"):
        d[f"P{750 + 5 * i:04d}"] = f"Shift Solenoid {sol} Malfunction"

    # P2xxx generic
    d["P2096"] = "Post Catalyst Fuel Trim System Too Lean (Bank 1)"
    d["P2097"] = "Post Catalyst Fuel Trim System Too Rich (Bank 1)"
    d["P2098"] = "Post Catalyst Fuel Trim System Too Lean (Bank 2)"
    d["P2099"] = "Post Catalyst Fuel Trim System Too Rich (Bank 2)"
    d["P2135"] = "Throttle/Pedal Position Sensor/Switch A / B Voltage Correlation"
    d["P2187"] = "System Too Lean at Idle (Bank 1)"
    d["P2188"] = "System Too Rich at Idle (Bank 1)"
    d["P2189"] = "System Too Lean at Idle (Bank 2)"
    d["P2190"] = "System Too Rich at Idle (Bank 2)"

    # Network
    d["U0001"] = "High Speed CAN Communication Bus"
    d["U0073"] = 'Control Module Communication Bus "A" Off'
    d["U0100"] = 'Lost Communication With ECM/PCM "A"'
    d["U0101"] = "Lost Communication With TCM"
    d["U0121"] = "Lost Communication With Anti-Lock Brake System (ABS) Control Module"
    d["U0140"] = "Lost Communication With Body Control Module"
    d["U0151"] = "Lost Communication With Restraints Control Module"
    d["U0155"] = "Lost Communication With Instrument Panel Cluster (IPC) Control Module"
    return d


DTC_DESCRIPTIONS: dict[str, str] = _build_descriptions()


def describe_dtc(code: str) -> str | None:
    """Return the SAE generic definition of ``code`` if it is in the curated table.

    Returns None for codes not in the table, including every manufacturer-specific
    code (P1xxx etc.), whose meaning depends on the maker, and for malformed input.
    """
    try:
        norm = _normalise_code(code)
    except (TypeError, ValueError):
        return None
    return DTC_DESCRIPTIONS.get(norm)


# --------------------------------------------------------------------------- monitors

# Continuous monitors, PID 01 byte B: (name, available bit, incomplete bit).
_CONTINUOUS = (("misfire", 0, 4), ("fuel_system", 1, 5), ("components", 2, 6))
# Non-continuous monitors, PID 01 bytes C (available) and D (incomplete): bit -> name.
_SPARK_MONITORS = {
    0: "catalyst",
    1: "heated_catalyst",
    2: "evaporative_system",
    3: "secondary_air_system",
    4: "ac_refrigerant",
    5: "oxygen_sensor",
    6: "oxygen_sensor_heater",
    7: "egr_vvt_system",
}
_COMPRESSION_MONITORS = {  # bits 2 and 4 are reserved
    0: "nmhc_catalyst",
    1: "nox_scr_aftertreatment",
    3: "boost_pressure",
    5: "exhaust_gas_sensor",
    6: "pm_filter",
    7: "egr_vvt_system",
}


@dataclass(frozen=True)
class MonitorStatus:
    """Decoded PID 01 (monitor status since DTCs cleared).

    ``monitors`` maps a monitor name to ``{"available": bool, "complete": bool | None}``.
    ``complete`` is None when the monitor is not available on this vehicle (the
    completion bit is meaningless then).
    """

    mil_on: bool
    dtc_count: int
    ignition: Literal["spark", "compression"]
    monitors: dict[str, dict] = field(default_factory=dict)

    @property
    def incomplete_monitors(self) -> list[str]:
        """Names of available monitors that have not completed (readiness not set)."""
        return [n for n, m in self.monitors.items() if m["available"] and not m["complete"]]

    def to_dict(self) -> dict:
        """JSON-serialisable representation."""
        return {
            "mil_on": self.mil_on,
            "dtc_count": self.dtc_count,
            "ignition": self.ignition,
            "monitors": {k: dict(v) for k, v in self.monitors.items()},
            "incomplete_monitors": self.incomplete_monitors,
        }


def decode_monitor_status(data: bytes) -> MonitorStatus:
    """Decode the four data bytes A B C D of PID 01 (SAE J1979).

    * A bit 7: MIL on; A bits 6-0: number of confirmed emission DTCs.
    * B bit 3: 0 = spark ignition, 1 = compression ignition.
    * B bits 0-2: misfire / fuel system / components monitor available;
      B bits 4-6: the same monitors NOT complete (1 = incomplete).
    * C: non-continuous monitors available; D: the same monitors NOT complete.
      The bit meanings of C and D depend on the ignition type.

    The same layout is used by PID 41 (this drive cycle), where byte A is reserved;
    callers decoding PID 41 should ignore ``mil_on`` and ``dtc_count``.

    Raises ValueError if fewer than 4 bytes are given. Extra bytes are ignored.
    """
    if len(data) < 4:
        raise ValueError(f"monitor status needs 4 data bytes, got {len(data)}")
    a, b, c, d = data[0], data[1], data[2], data[3]
    compression = bool(b & 0x08)
    monitors: dict[str, dict] = {}
    for name, avail_bit, incomplete_bit in _CONTINUOUS:
        available = bool(b & (1 << avail_bit))
        complete = (not (b & (1 << incomplete_bit))) if available else None
        monitors[name] = {"available": available, "complete": complete}
    table = _COMPRESSION_MONITORS if compression else _SPARK_MONITORS
    for bit, name in table.items():
        available = bool(c & (1 << bit))
        complete = (not (d & (1 << bit))) if available else None
        monitors[name] = {"available": available, "complete": complete}
    return MonitorStatus(
        mil_on=bool(a & 0x80),
        dtc_count=a & 0x7F,
        ignition="compression" if compression else "spark",
        monitors=monitors,
    )
