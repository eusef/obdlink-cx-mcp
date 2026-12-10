"""Service 01 / 02 PID definitions and decoding (SAE J1979 / ISO 15031-5).

Pure functions, no I/O. ``payload`` arguments follow the package convention: the
reassembled service payload whose first byte is the response SID (0x41 or 0x42).

Only PIDs whose data length and formula are certain are in :data:`PIDS`. Any other PID
still decodes through :func:`decode_pid`, with ``value`` None and the raw hex, so a
missing formula never turns into a wrong engineering value.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .dtc import decode_dtc, decode_monitor_status

__all__ = [
    "PIDS",
    "PIDS_BY_KEY",
    "SUPPORTED_PID_BITMAPS",
    "PidDef",
    "decode_pid",
    "decode_supported_pids",
    "parse_mode01",
    "parse_mode02",
    "resolve_pid",
]

DecodeFn = Callable[[bytes], "float | int | str | dict | list | None"]

SUPPORTED_PID_BITMAPS = (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0)


@dataclass(frozen=True)
class PidDef:
    """One Mode 01 PID: stable key, human description, unit, data length, decoder."""

    pid: int
    key: str
    description: str
    unit: str
    length: int
    decode: DecodeFn


# --------------------------------------------------------------------------- helpers


def _u16(d: bytes, i: int = 0) -> int:
    return (d[i] << 8) | d[i + 1]


def _s16(d: bytes, i: int = 0) -> int:
    v = _u16(d, i)
    return v - 0x10000 if v & 0x8000 else v


def _r(x: float, ndigits: int = 3) -> float:
    return round(float(x), ndigits)


def _percent(d: bytes) -> float:  # A * 100 / 255
    return _r(d[0] * 100 / 255, 2)


def _temp(d: bytes) -> int:  # A - 40
    return d[0] - 40


def _trim(a: int) -> float:  # (A - 128) * 100 / 128
    return _r((a - 128) * 100 / 128, 2)


def _byte(d: bytes) -> int:
    return d[0]


def _word(d: bytes) -> int:
    return _u16(d)


def _equivalence_ratio(d: bytes, i: int = 0) -> float:  # 2 / 65536 * (256A + B)
    return _r(_u16(d, i) * 2 / 65536, 5)


def decode_supported_pids(base_pid: int, data: bytes) -> list[int]:
    """Decode a supported-PID bitmap (PID 00, 20, 40, ...) into the PIDs it lists.

    Bit 7 of the first byte is ``base_pid + 1`` and bit 0 of the fourth byte is
    ``base_pid + 32``. Only the bytes present (at most 4) are decoded.

    >>> decode_supported_pids(0x00, bytes.fromhex("BE1FA813"))[:4]
    [1, 3, 4, 5]
    """
    if base_pid % 0x20 != 0 or not 0 <= base_pid <= 0xE0:
        raise ValueError(f"base_pid must be a multiple of 0x20 in 0x00..0xE0, got 0x{base_pid:X}")
    out: list[int] = []
    for byte_index, byte in enumerate(data[:4]):
        for bit in range(8):
            if byte & (0x80 >> bit):
                out.append(base_pid + byte_index * 8 + bit + 1)
    return out


def _bitmap(base: int) -> DecodeFn:
    def decode(d: bytes) -> list[str]:
        return [f"{p:02X}" for p in decode_supported_pids(base, d)]

    return decode


_FUEL_SYSTEM_STATUS = {
    0x00: "not present",
    0x01: "open loop: insufficient engine temperature",
    0x02: "closed loop: using oxygen sensor feedback",
    0x04: "open loop: engine load or fuel cut due to deceleration",
    0x08: "open loop: system failure",
    0x10: "closed loop: fault in at least one oxygen sensor feedback system",
}


def _fuel_system(d: bytes) -> dict:
    def name(v: int) -> str:
        return _FUEL_SYSTEM_STATUS.get(v, f"unknown (0x{v:02X})")

    return {"fuel_system_1": name(d[0]), "fuel_system_2": name(d[1])}


_SECONDARY_AIR = {
    0x01: "upstream of first catalytic converter",
    0x02: "downstream of first catalytic converter inlet",
    0x04: "from the outside atmosphere or off",
    0x08: "pump commanded on for diagnostics",
}


def _secondary_air(d: bytes) -> str:
    v = d[0]
    if v in _SECONDARY_AIR:
        return _SECONDARY_AIR[v]
    return f"unknown (0x{v:02X})"


def _o2_present_2banks(d: bytes) -> list[str]:  # PID 13: bank 1 bits 0-3, bank 2 bits 4-7
    return [f"B{bit // 4 + 1}S{bit % 4 + 1}" for bit in range(8) if d[0] & (1 << bit)]


def _o2_present_4banks(d: bytes) -> list[str]:  # PID 1D: 4 banks x 2 sensors
    return [f"B{bit // 2 + 1}S{bit % 2 + 1}" for bit in range(8) if d[0] & (1 << bit)]


_OBD_STANDARDS = {
    1: "OBD-II as defined by the CARB",
    2: "OBD as defined by the EPA",
    3: "OBD and OBD-II",
    4: "OBD-I",
    5: "Not OBD compliant",
    6: "EOBD (Europe)",
    7: "EOBD and OBD-II",
    8: "EOBD and OBD",
    9: "EOBD, OBD and OBD II",
    10: "JOBD (Japan)",
    11: "JOBD and OBD II",
    12: "JOBD and EOBD",
    13: "JOBD, EOBD, and OBD II",
}


def _obd_standard(d: bytes) -> str:
    return _OBD_STANDARDS.get(d[0], f"other/unlisted standard code {d[0]}")


_FUEL_TYPES = {
    0: "Not available",
    1: "Gasoline",
    2: "Methanol",
    3: "Ethanol",
    4: "Diesel",
    5: "LPG",
    6: "CNG",
    7: "Propane",
    8: "Electric",
    9: "Bifuel running Gasoline",
    10: "Bifuel running Methanol",
    11: "Bifuel running Ethanol",
    12: "Bifuel running LPG",
    13: "Bifuel running CNG",
    14: "Bifuel running Propane",
    15: "Bifuel running Electricity",
    16: "Bifuel running electric and combustion engine",
    17: "Hybrid gasoline",
    18: "Hybrid Ethanol",
    19: "Hybrid Diesel",
    20: "Hybrid Electric",
    21: "Hybrid running electric and combustion engine",
    22: "Hybrid Regenerative",
    23: "Bifuel running diesel",
}


def _fuel_type(d: bytes) -> str:
    return _FUEL_TYPES.get(d[0], f"unknown fuel type code {d[0]}")


def _monitor_status(d: bytes) -> dict:
    return decode_monitor_status(d).to_dict()


def _monitor_status_this_cycle(d: bytes) -> dict:
    # Same bit layout as PID 01 but byte A is reserved (no MIL / DTC count), and the
    # bits mean "enabled for this drive cycle" / "completed this drive cycle".
    status = decode_monitor_status(d)
    monitors = {
        name: {"enabled": m["available"], "complete": m["complete"]}
        for name, m in status.monitors.items()
    }
    return {
        "ignition": status.ignition,
        "monitors": monitors,
        "incomplete_monitors": [n for n, m in monitors.items() if m["enabled"] and
                                not m["complete"]],
        "note": ("enabled / complete refer to this drive cycle. The monitor set (spark vs "
                 "compression) is taken from byte B bit 3 of this PID; cross-check it against "
                 "PID 01 (monitor_status)."),
    }


def _freeze_frame_dtc(d: bytes) -> str | None:
    if d[0] == 0 and d[1] == 0:
        return None  # 0000: no freeze frame stored
    return decode_dtc(d[0], d[1])


def _o2_narrow(d: bytes) -> dict:
    # A / 200 V; B: (B - 128) * 100 / 128 %, 0xFF = sensor not used in trim calculation
    return {
        "voltage": _r(d[0] / 200, 3),
        "short_term_fuel_trim": None if d[1] == 0xFF else _trim(d[1]),
    }


def _o2_wide_voltage(d: bytes) -> dict:
    return {"equivalence_ratio": _equivalence_ratio(d), "voltage": _r(_u16(d, 2) * 8 / 65536, 4)}


def _o2_wide_current(d: bytes) -> dict:
    return {"equivalence_ratio": _equivalence_ratio(d), "current_ma": _r(_u16(d, 2) / 256 - 128, 4)}


def _catalyst_temp(d: bytes) -> float:
    return _r(_u16(d) / 10 - 40, 1)


def _secondary_o2_trim(bank_a: int, bank_b: int) -> DecodeFn:
    # PIDs 55-58: A = bank 1 (or 2), B = bank 3 (or 4); (X - 128) * 100 / 128 %
    def decode(d: bytes) -> dict:
        return {f"bank_{bank_a}": _trim(d[0]), f"bank_{bank_b}": _trim(d[1])}

    return decode


def _max_values(d: bytes) -> dict:
    return {
        "max_equivalence_ratio": d[0],
        "max_o2_sensor_voltage_v": d[1],
        "max_o2_sensor_current_ma": d[2],
        "max_intake_map_kpa": d[3] * 10,
    }


# --------------------------------------------------------------------------- table

_DEFS: list[PidDef] = [
    PidDef(0x00, "supported_pids_01_20", "PIDs supported [01-20]", "pid list", 4, _bitmap(0x00)),
    PidDef(
        0x01,
        "monitor_status",
        "Monitor status since DTCs cleared (MIL, DTC count, readiness)",
        "",
        4,
        _monitor_status,
    ),
    PidDef(
        0x02,
        "freeze_frame_dtc",
        "DTC that caused the freeze frame (Mode 02; None = no freeze frame)",
        "",
        2,
        _freeze_frame_dtc,
    ),
    PidDef(0x03, "fuel_system_status", "Fuel system status", "", 2, _fuel_system),
    PidDef(0x04, "engine_load", "Calculated engine load", "%", 1, _percent),
    PidDef(0x05, "coolant_temp", "Engine coolant temperature", "°C", 1, _temp),
    PidDef(
        0x06,
        "short_term_fuel_trim_bank1",
        "Short term fuel trim, bank 1",
        "%",
        1,
        lambda d: _trim(d[0]),
    ),
    PidDef(
        0x07,
        "long_term_fuel_trim_bank1",
        "Long term fuel trim, bank 1",
        "%",
        1,
        lambda d: _trim(d[0]),
    ),
    PidDef(
        0x08,
        "short_term_fuel_trim_bank2",
        "Short term fuel trim, bank 2",
        "%",
        1,
        lambda d: _trim(d[0]),
    ),
    PidDef(
        0x09,
        "long_term_fuel_trim_bank2",
        "Long term fuel trim, bank 2",
        "%",
        1,
        lambda d: _trim(d[0]),
    ),
    PidDef(0x0A, "fuel_pressure", "Fuel pressure (gauge)", "kPa", 1, lambda d: d[0] * 3),
    PidDef(0x0B, "intake_map", "Intake manifold absolute pressure", "kPa", 1, _byte),
    PidDef(0x0C, "engine_rpm", "Engine speed", "rpm", 2, lambda d: _r(_u16(d) / 4, 2)),
    PidDef(0x0D, "vehicle_speed", "Vehicle speed", "km/h", 1, _byte),
    PidDef(
        0x0E,
        "timing_advance",
        "Ignition timing advance for cylinder 1",
        "° before TDC",
        1,
        lambda d: _r(d[0] / 2 - 64, 1),
    ),
    PidDef(0x0F, "intake_air_temp", "Intake air temperature", "°C", 1, _temp),
    PidDef(0x10, "maf_rate", "Mass air flow rate", "g/s", 2, lambda d: _r(_u16(d) / 100, 2)),
    PidDef(0x11, "throttle_position", "Absolute throttle position", "%", 1, _percent),
    PidDef(0x12, "secondary_air_status", "Commanded secondary air status", "", 1, _secondary_air),
    PidDef(
        0x13,
        "o2_sensors_present",
        "Oxygen sensors present (2 banks x 4 sensors)",
        "",
        1,
        _o2_present_2banks,
    ),
]

for _i in range(8):
    _DEFS.append(
        PidDef(
            0x14 + _i,
            f"o2_sensor_{_i + 1}_voltage",
            f"Oxygen sensor {_i + 1} voltage and short term fuel trim "
            f"(B{_i // 4 + 1}S{_i % 4 + 1} when PID 13 is used; trim None = not used for trim)",
            "V, %",
            2,
            _o2_narrow,
        )
    )

_DEFS += [
    PidDef(0x1C, "obd_standard", "OBD standard this vehicle conforms to", "", 1, _obd_standard),
    PidDef(
        0x1D,
        "o2_sensors_present_4_banks",
        "Oxygen sensors present (4 banks x 2 sensors)",
        "",
        1,
        _o2_present_4banks,
    ),
    PidDef(
        0x1E,
        "auxiliary_input_status",
        "Auxiliary input status",
        "",
        1,
        lambda d: {"pto_active": bool(d[0] & 0x01)},
    ),
    PidDef(0x1F, "run_time_since_start", "Run time since engine start", "s", 2, _word),
    PidDef(0x20, "supported_pids_21_40", "PIDs supported [21-40]", "pid list", 4, _bitmap(0x20)),
    PidDef(0x21, "distance_with_mil_on", "Distance traveled with MIL on", "km", 2, _word),
    PidDef(
        0x22,
        "fuel_rail_pressure_relative",
        "Fuel rail pressure (relative to manifold vacuum)",
        "kPa",
        2,
        lambda d: _r(_u16(d) * 0.079, 3),
    ),
    PidDef(
        0x23,
        "fuel_rail_pressure_gauge",
        "Fuel rail gauge pressure (diesel or gasoline direct injection)",
        "kPa",
        2,
        lambda d: _u16(d) * 10,
    ),
]

for _i in range(8):
    _DEFS.append(
        PidDef(
            0x24 + _i,
            f"o2_sensor_{_i + 1}_wideband_voltage",
            f"Oxygen sensor {_i + 1} (wide range): equivalence ratio and voltage",
            "ratio, V",
            4,
            _o2_wide_voltage,
        )
    )

_DEFS += [
    PidDef(0x2C, "commanded_egr", "Commanded EGR", "%", 1, _percent),
    PidDef(0x2D, "egr_error", "EGR error", "%", 1, lambda d: _trim(d[0])),
    PidDef(0x2E, "commanded_evap_purge", "Commanded evaporative purge", "%", 1, _percent),
    PidDef(0x2F, "fuel_tank_level", "Fuel tank level input", "%", 1, _percent),
    PidDef(0x30, "warmups_since_codes_cleared", "Warm-ups since codes cleared", "count", 1, _byte),
    PidDef(
        0x31,
        "distance_since_codes_cleared",
        "Distance traveled since codes cleared",
        "km",
        2,
        _word,
    ),
    PidDef(
        0x32,
        "evap_vapor_pressure",
        "Evap. system vapor pressure",
        "Pa",
        2,
        lambda d: _r(_s16(d) / 4, 2),
    ),
    PidDef(0x33, "barometric_pressure", "Absolute barometric pressure", "kPa", 1, _byte),
]

for _i in range(8):
    _DEFS.append(
        PidDef(
            0x34 + _i,
            f"o2_sensor_{_i + 1}_wideband_current",
            f"Oxygen sensor {_i + 1} (wide range): equivalence ratio and current",
            "ratio, mA",
            4,
            _o2_wide_current,
        )
    )

_DEFS += [
    PidDef(
        0x3C, "catalyst_temp_b1s1", "Catalyst temperature, bank 1 sensor 1", "°C", 2, _catalyst_temp
    ),
    PidDef(
        0x3D, "catalyst_temp_b2s1", "Catalyst temperature, bank 2 sensor 1", "°C", 2, _catalyst_temp
    ),
    PidDef(
        0x3E, "catalyst_temp_b1s2", "Catalyst temperature, bank 1 sensor 2", "°C", 2, _catalyst_temp
    ),
    PidDef(
        0x3F, "catalyst_temp_b2s2", "Catalyst temperature, bank 2 sensor 2", "°C", 2, _catalyst_temp
    ),
    PidDef(0x40, "supported_pids_41_60", "PIDs supported [41-60]", "pid list", 4, _bitmap(0x40)),
    PidDef(
        0x41,
        "monitor_status_this_cycle",
        "Monitor status this drive cycle",
        "",
        4,
        _monitor_status_this_cycle,
    ),
    PidDef(
        0x42,
        "control_module_voltage",
        "Control module voltage",
        "V",
        2,
        lambda d: _r(_u16(d) / 1000, 3),
    ),
    PidDef(
        0x43, "absolute_load", "Absolute load value", "%", 2, lambda d: _r(_u16(d) * 100 / 255, 2)
    ),
    PidDef(
        0x44,
        "commanded_equivalence_ratio",
        "Commanded air-fuel equivalence ratio (lambda)",
        "ratio",
        2,
        _equivalence_ratio,
    ),
    PidDef(0x45, "relative_throttle_position", "Relative throttle position", "%", 1, _percent),
    PidDef(0x46, "ambient_air_temp", "Ambient air temperature", "°C", 1, _temp),
    PidDef(0x47, "absolute_throttle_position_b", "Absolute throttle position B", "%", 1, _percent),
    PidDef(0x48, "absolute_throttle_position_c", "Absolute throttle position C", "%", 1, _percent),
    PidDef(0x49, "accelerator_pedal_position_d", "Accelerator pedal position D", "%", 1, _percent),
    PidDef(0x4A, "accelerator_pedal_position_e", "Accelerator pedal position E", "%", 1, _percent),
    PidDef(0x4B, "accelerator_pedal_position_f", "Accelerator pedal position F", "%", 1, _percent),
    PidDef(0x4C, "commanded_throttle_actuator", "Commanded throttle actuator", "%", 1, _percent),
    PidDef(0x4D, "time_with_mil_on", "Time run with MIL on", "min", 2, _word),
    PidDef(0x4E, "time_since_codes_cleared", "Time since trouble codes cleared", "min", 2, _word),
    PidDef(
        0x4F,
        "max_values",
        "Maximum equivalence ratio, O2 sensor voltage, O2 sensor current and intake MAP",
        "ratio, V, mA, kPa",
        4,
        _max_values,
    ),
    PidDef(0x50, "max_maf_rate", "Maximum mass air flow rate", "g/s", 4, lambda d: d[0] * 10),
    PidDef(0x51, "fuel_type", "Fuel type", "", 1, _fuel_type),
    PidDef(0x52, "ethanol_fuel_percent", "Ethanol fuel percentage", "%", 1, _percent),
    PidDef(
        0x53,
        "evap_vapor_pressure_absolute",
        "Absolute evap. system vapor pressure",
        "kPa",
        2,
        lambda d: _r(_u16(d) / 200, 3),
    ),
    PidDef(
        0x55,
        "short_term_secondary_o2_trim_bank_1_3",
        "Short term secondary O2 sensor trim, banks 1 and 3",
        "%",
        2,
        _secondary_o2_trim(1, 3),
    ),
    PidDef(
        0x56,
        "long_term_secondary_o2_trim_bank_1_3",
        "Long term secondary O2 sensor trim, banks 1 and 3",
        "%",
        2,
        _secondary_o2_trim(1, 3),
    ),
    PidDef(
        0x57,
        "short_term_secondary_o2_trim_bank_2_4",
        "Short term secondary O2 sensor trim, banks 2 and 4",
        "%",
        2,
        _secondary_o2_trim(2, 4),
    ),
    PidDef(
        0x58,
        "long_term_secondary_o2_trim_bank_2_4",
        "Long term secondary O2 sensor trim, banks 2 and 4",
        "%",
        2,
        _secondary_o2_trim(2, 4),
    ),
    PidDef(
        0x59,
        "fuel_rail_pressure_absolute",
        "Fuel rail absolute pressure",
        "kPa",
        2,
        lambda d: _u16(d) * 10,
    ),
    PidDef(
        0x5A,
        "relative_accelerator_pedal_position",
        "Relative accelerator pedal position",
        "%",
        1,
        _percent,
    ),
    PidDef(
        0x5B,
        "hybrid_battery_remaining_life",
        "Hybrid battery pack remaining life",
        "%",
        1,
        _percent,
    ),
    PidDef(0x5C, "engine_oil_temp", "Engine oil temperature", "°C", 1, _temp),
    PidDef(
        0x5D,
        "fuel_injection_timing",
        "Fuel injection timing",
        "°",
        2,
        lambda d: _r(_u16(d) / 128 - 210, 3),
    ),
    PidDef(0x5E, "engine_fuel_rate", "Engine fuel rate", "L/h", 2, lambda d: _r(_u16(d) / 20, 2)),
    PidDef(0x60, "supported_pids_61_80", "PIDs supported [61-80]", "pid list", 4, _bitmap(0x60)),
    PidDef(0x80, "supported_pids_81_a0", "PIDs supported [81-A0]", "pid list", 4, _bitmap(0x80)),
    PidDef(0xA0, "supported_pids_a1_c0", "PIDs supported [A1-C0]", "pid list", 4, _bitmap(0xA0)),
    PidDef(
        0xA6, "odometer", "Odometer", "km", 4, lambda d: _r(int.from_bytes(d[:4], "big") / 10, 1)
    ),
    PidDef(0xC0, "supported_pids_c1_e0", "PIDs supported [C1-E0]", "pid list", 4, _bitmap(0xC0)),
]

PIDS: dict[int, PidDef] = {p.pid: p for p in _DEFS}
PIDS_BY_KEY: dict[str, PidDef] = {p.key: p for p in _DEFS}
assert len(PIDS) == len(_DEFS) and len(PIDS_BY_KEY) == len(_DEFS), "duplicate PID or key"
del _i


# --------------------------------------------------------------------------- lookup / decode


def resolve_pid(ref: str | int) -> PidDef:
    """Look up a PID by key (``"engine_rpm"``), hex string (``"0C"``, ``"0x0C"``) or int (12).

    Numeric strings are always read as hex, the way PIDs are written. Raises KeyError
    with a helpful message if the PID is not in the decode table.
    """
    if isinstance(ref, bool):
        raise KeyError(f"not a PID reference: {ref!r}")
    if isinstance(ref, int):
        if ref in PIDS:
            return PIDS[ref]
        raise KeyError(
            f"PID 0x{ref:02X} is not in the decode table"
            if 0 <= ref <= 0xFF
            else f"PID {ref} is out of range 0x00..0xFF"
        )
    if not isinstance(ref, str):
        raise KeyError(f"not a PID reference: {ref!r}")
    text = ref.strip()
    if text.lower() in PIDS_BY_KEY:
        return PIDS_BY_KEY[text.lower()]
    hex_text = text[2:] if text.lower().startswith("0x") else text
    if 1 <= len(hex_text) <= 2:
        try:
            num = int(hex_text, 16)
        except ValueError:
            num = None
        if num is not None:
            if num in PIDS:
                return PIDS[num]
            raise KeyError(f"PID 0x{num:02X} is not in the decode table")
    examples = ", ".join(sorted(PIDS_BY_KEY)[:6])
    raise KeyError(
        f"unknown PID {ref!r}: use a key (e.g. engine_rpm, vehicle_speed, coolant_temp; "
        f"all keys: {examples}, ...) or a hex PID such as '0C' or '0x0C'"
    )


def decode_pid(pid: int, data: bytes) -> dict:
    """Decode one PID's data bytes into a JSON-friendly dict.

    Returns ``{"pid": "0C", "key", "description", "value", "unit", "raw": "1AF8"}``.
    For a PID not in the table, ``key`` is ``"pid_XX"`` and ``value`` is None. If the
    data is shorter than the PID's defined length, ``value`` is None and an ``error``
    entry explains why; extra bytes beyond the defined length are ignored.
    """
    if not 0 <= pid <= 0xFF:
        raise ValueError(f"PID must be 0..255, got {pid}")
    data = bytes(data)
    out: dict = {"pid": f"{pid:02X}", "raw": data.hex().upper()}
    pdef = PIDS.get(pid)
    if pdef is None:
        out.update(
            key=f"pid_{pid:02X}",
            description="PID not in decode table (raw data only)",
            value=None,
            unit="",
        )
        return out
    out.update(key=pdef.key, description=pdef.description, unit=pdef.unit, value=None)
    if len(data) < pdef.length:
        out["error"] = f"expected {pdef.length} data bytes, got {len(data)}"
        return out
    try:
        out["value"] = pdef.decode(data[: pdef.length])
    except (ValueError, IndexError) as exc:  # defensive: decoders should not raise
        out["error"] = f"decode failed: {exc}"
    return out


def _split_pids(body: bytes, with_frame: bool) -> dict[int, tuple[int, bytes]]:
    """Split ``<pid> [frame] <data> <pid> [frame] <data> ...`` using table lengths."""
    out: dict[int, tuple[int, bytes]] = {}
    header = 2 if with_frame else 1
    i = 0
    first = True
    while i < len(body):
        if len(body) - i < header:
            break  # dangling PID byte without frame number
        pid = body[i]
        frame = body[i + 1] if with_frame else 0
        start = i + header
        pdef = PIDS.get(pid)
        if pdef is None or start + pdef.length > len(body):
            if first:
                # Single PID response: whatever follows is that PID's data.
                out[pid] = (frame, body[start:])
            break  # unknown or truncated PID after the first: cannot split safely
        out[pid] = (frame, body[start : start + pdef.length])
        i = start + pdef.length
        first = False
    return out


def parse_mode01(payload: bytes) -> dict[int, bytes]:
    """Split a service 01 response (``41 <pid> <data> [<pid> <data> ...]``) into PID -> data.

    Several PIDs in one response are split using the table lengths, e.g.
    ``41 0C 1A F8 0D 32 05 7B`` -> ``{0x0C: 1AF8, 0x0D: 32, 0x05: 7B}``. On an unknown or
    truncated PID after the first, parsing stops and what was parsed so far is
    returned. If the first PID is unknown (or short), the whole remainder is its data.

    Raises ValueError for a wrong SID or a payload without a PID byte.
    """
    if len(payload) < 2:
        raise ValueError(f"service 01 payload too short ({len(payload)} bytes)")
    if payload[0] != 0x41:
        raise ValueError(f"not a service 01 response: SID 0x{payload[0]:02X} (expected 0x41)")
    return {pid: data for pid, (_, data) in _split_pids(bytes(payload[1:]), False).items()}


def parse_mode02(payload: bytes) -> dict[int, tuple[int, bytes]]:
    """Split a service 02 response (``42 <pid> <frame> <data> ...``) into PID -> (frame, data).

    PID 02 (2 bytes) is the DTC that stored the freeze frame; decode it with
    ``decode_pid(0x02, data)`` (value None = no freeze frame). Splitting rules match
    :func:`parse_mode01`.

    Raises ValueError for a wrong SID or a payload without PID and frame bytes.
    """
    if len(payload) < 3:
        raise ValueError(f"service 02 payload too short ({len(payload)} bytes)")
    if payload[0] != 0x42:
        raise ValueError(f"not a service 02 response: SID 0x{payload[0]:02X} (expected 0x42)")
    return _split_pids(bytes(payload[1:]), True)
