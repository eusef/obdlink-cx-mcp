"""Simulated STN/ELM327 adapter plus a small CAN vehicle, as a `Transport`.

The simulator answers byte-for-byte the way an ELM327 does (echo, linefeeds, spaces,
headers, ``SEARCHING...``, ``NO DATA``, ``?``, the ``>`` prompt) so that
:mod:`obdlink_cx_mcp.elm` exercises the same code paths as with real hardware.
Everything is deterministic: values that "vary over time" are a function of ``seed``
and a request counter, not of the wall clock.

Scope: CAN vehicles only (ATSP 6/7/8/9 protocols). Behaviour not confirmed against a
real adapter is marked ``UNVERIFIED:``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Literal

from .transport import Transport, TransportNotConnected, TransportTimeout, hexdump

log = logging.getLogger("obdlink_cx_mcp.sim")

ELM_ID = "ELM327 v1.4b"
STN_DEVICE = "OBDLink CX (simulated)"
STN_FIRMWARE = "STN2255 v5.10.3 (simulated)"
STN_SERIAL = "SIM000000001"
ELM_AT1 = "SCANTOOL.NET LLC"

PROTOCOL_NAMES = {
    "1": "SAE J1850 PWM",
    "2": "SAE J1850 VPW",
    "3": "ISO 9141-2",
    "4": "ISO 14230-4 (KWP 5BAUD)",
    "5": "ISO 14230-4 (KWP FAST)",
    "6": "ISO 15765-4 (CAN 11/500)",
    "7": "ISO 15765-4 (CAN 29/500)",
    "8": "ISO 15765-4 (CAN 11/250)",
    "9": "ISO 15765-4 (CAN 29/250)",
    "A": "SAE J1939 (CAN 29/250)",
    "B": "USER1 CAN (11* /125)",
    "C": "USER2 CAN (11* /50)",
}
_CAN_PROTOCOLS = {"6", "7", "8", "9"}
_PROTOCOLS_29BIT = {"7", "9"}

_UDS_SIDS = {0x10, 0x19, 0x22, 0x3E}


def encode_dtc(code: str) -> bytes:
    """Encode "P0301" as the two SAE J2012 bytes (03 01)."""
    letter = "PCBU".index(code[0].upper())
    first = (letter << 6) | (int(code[1], 16) << 4) | int(code[2], 16)
    return bytes([first, int(code[3:5], 16)])


@dataclass
class SimEcu:
    """One simulated ECU. Responds on ``request_id + 8`` (11-bit, unless
    ``response_id_11`` is set) or 18DAF1<address> (29-bit).

    ``kind="module"`` models a non-emissions module (e.g. a VW/Audi module on 0x713 that
    answers on 0x77D): it ignores OBD services and only answers UDS when addressed.
    """

    name: str  # J1979 acronym, up to 4 chars, e.g. "ECM"
    long_name: str  # up to 15 chars, e.g. "EngineControl"
    request_id: int  # 11-bit physical request id, e.g. 0x7E0
    address: int  # 29-bit node address, e.g. 0x10
    kind: Literal["engine", "transmission", "module"]
    padding: int = 0x00  # CAN frame padding byte this ECU uses
    response_id_11: int | None = None  # 11-bit response id if not request_id + 8

    @property
    def response_id(self) -> int:
        return self.response_id_11 if self.response_id_11 is not None else self.request_id + 8


def _default_ecus() -> list[SimEcu]:
    return [
        SimEcu("ECM", "EngineControl", 0x7E0, 0x10, "engine", padding=0x00),
        SimEcu("TCM", "TransmissionCtl", 0x7E1, 0x18, "transmission", padding=0x55),
    ]


@dataclass
class SimVehicle:
    """State of the simulated car. Mutate fields freely between requests in tests.

    ``uds_dids`` and ``uds_pending_dids`` are keyed by (11-bit physical request id, DID);
    the same keys apply when the vehicle uses 29-bit CAN. ``uds_dtc_records`` gives a
    module raw 3-byte fault records ("0A0001", status byte) for UDS 19 02 in place of the
    engine's P-codes, and ``uds_dtc_availability`` its status availability mask (default
    FF); both are keyed by 11-bit physical request id.
    """

    vin: str = "WA1ZZZ4M0HD000001"
    ignition_on: bool = True
    engine_running: bool = True
    stored_dtcs: list[str] = field(default_factory=lambda: ["P0301", "P0171"])
    pending_dtcs: list[str] = field(default_factory=lambda: ["P0302"])
    permanent_dtcs: list[str] = field(default_factory=lambda: ["P0301"])
    mil_on: bool = True
    ecus: list[SimEcu] = field(default_factory=_default_ecus)
    battery_voltage: float = 13.9
    protocol: str = "6"  # ELM protocol number of the car: 6/8 = 11-bit, 7/9 = 29-bit
    calibration_id: str = "4M0907115C  0001"
    cvn: bytes = bytes.fromhex("1A2B3C4D")
    odometer_km: float = 48213.4
    distance_since_clear_km: int = 1234
    readiness_complete: bool = True
    uds_dids: dict[tuple[int, int], bytes] = field(
        default_factory=lambda: {
            (0x7E0, 0xF187): b"4M0907115C ",
            (0x7E0, 0xF18C): b"SIM0000001234",
        }
    )
    uds_pending_dids: set[tuple[int, int]] = field(default_factory=lambda: {(0x7E0, 0xF18C)})
    uds_dtc_records: dict[int, list[tuple[str, int]]] = field(default_factory=dict)
    uds_dtc_availability: dict[int, int] = field(default_factory=dict)
    clear_count: int = 0  # how many times service 04 was executed (for tests)

    def __post_init__(self) -> None:
        if len(self.vin) != 17:
            raise ValueError("vin must be 17 characters")
        if self.protocol not in _CAN_PROTOCOLS:
            raise ValueError("the simulator only models CAN protocols 6, 7, 8 and 9")
        self.uds_dids.setdefault((0x7E0, 0xF190), self.vin.encode("ascii"))

    @property
    def is_29bit(self) -> bool:
        return self.protocol in _PROTOCOLS_29BIT

    def clear_dtcs(self) -> None:
        """Service 04 effect: stored/pending gone, MIL off, readiness reset. Permanent stay."""
        self.clear_count += 1
        self.stored_dtcs = []
        self.pending_dtcs = []
        self.mil_on = False
        self.distance_since_clear_km = 0
        self.readiness_complete = False


@dataclass
class _AdapterState:
    echo: bool = True
    # UNVERIFIED: power-on linefeed default on OBDLink adapters (ELM327 uses pin 7).
    linefeeds: bool = False
    spaces: bool = True
    headers: bool = False
    caf: bool = True
    protocol: str = "0"  # ATSP setting: "0", "6", "A6", ...
    detected: bool = False
    header: str | None = None  # 6 hex digits (ELM stores 3 header bytes); None = default
    priority: str = "18"  # ATCP, 29-bit priority byte
    receive_filter: str | None = None  # ATCRA pattern, X = don't care
    fc_mode: str = "0"  # ATFCSM: 0 automatic, 1 user-defined id and data, 2 user data
    fc_header: str | None = None  # ATFCSH
    fc_data: str | None = None  # ATFCSD


def _bitmap(base: int, supported: set[int]) -> bytes:
    """Supported-PID bitmap for PIDs base+1 .. base+0x20."""
    value = 0
    for i in range(1, 33):
        if base + i in supported:
            value |= 1 << (32 - i)
    return value.to_bytes(4, "big")


def _with_range_pids(data_pids: set[int]) -> set[int]:
    """Add the 0x20/0x40/... range PIDs implied by the data PIDs."""
    ranges = {b for b in range(0x20, 0x100, 0x20) if any(p > b for p in data_pids)}
    return data_pids | ranges | {0x00}


def _isotp_frames(payload: bytes, padding: int) -> list[bytes]:
    """Split a payload into 8-byte ISO-TP CAN frames (single, or first + consecutive)."""
    if len(payload) <= 7:
        frame = bytes([len(payload)]) + payload
        return [frame.ljust(8, bytes([padding]))]
    frames = [bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:6]]
    rest = payload[6:]
    seq = 1
    while rest:
        frames.append((bytes([0x20 | (seq & 0x0F)]) + rest[:7]).ljust(8, bytes([padding])))
        rest = rest[7:]
        seq += 1
    return frames


class SimTransport(Transport):
    """A `Transport` whose far end is a simulated OBDLink CX plugged into ``vehicle``.

    Attributes useful in tests:
      * ``tx_log``: every command line received (without the CR), in order.
      * ``unresponsive``: when True, commands are logged but nothing is ever answered.
      * :meth:`simulate_disconnect` makes the link drop like a BLE disconnect.
      * ``late_output``: {command: seconds}. The command executes at once and the adapter
        is idle again, but its output reaches the host only after the delay (slow BLE
        notifications). Bytes arriving meanwhile are handled normally (an empty line
        would repeat the command, as on a real ELM327).
      * ``busy_for``: {command: seconds or math.inf}. The command executes at once but the
        adapter stays busy until its output is sent. Any byte received while busy
        interrupts it: that byte is discarded and ``STOPPED`` plus a prompt is sent instead
        of the output, as the ELM327 datasheet describes.
      * ``inject_lines``: {command: [raw lines]}. One-shot: these lines are emitted in front
        of the next answer to that command (e.g. a stale answer to an earlier request).
    """

    def __init__(
        self, vehicle: SimVehicle | None = None, *, chunk_size: int = 20, seed: int = 0
    ) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1")
        self.vehicle = vehicle if vehicle is not None else SimVehicle()
        self.chunk_size = chunk_size
        self.seed = seed
        self.name = "sim"
        self.tx_log: list[bytes] = []
        self.unresponsive = False
        self._open = False
        self._state = _AdapterState()
        self._input = bytearray()
        self._outbound: deque[bytes] = deque()
        self._data_event = asyncio.Event()
        self._last_command: str | None = None
        self._tick = 0
        self.late_output: dict[str, float] = {}
        self.busy_for: dict[str, float] = {}
        self.inject_lines: dict[str, list[str]] = {}
        self._busy: asyncio.TimerHandle | None = None
        self._busy_data: bytes | None = None

    # ------------------------------------------------------------------ Transport API

    @property
    def is_open(self) -> bool:
        return self._open

    async def open(self) -> None:
        self._open = True

    async def close(self) -> None:
        self._open = False
        self._data_event.set()

    def simulate_disconnect(self) -> None:
        """Drop the link as if the BLE connection was lost; open() reconnects."""
        log.debug("sim: simulated disconnect")
        self._open = False
        self._outbound.clear()
        self._data_event.set()

    async def write(self, data: bytes) -> None:
        if not self._open:
            raise TransportNotConnected("Simulated adapter is not connected.")
        log.debug("sim TX %s", hexdump(data))
        for byte in data:
            if self._busy_data is not None:
                # Any character interrupts a busy ELM327 and is itself discarded.
                self._interrupt()
                continue
            if byte in (0x00, 0x0A):  # ELM ignores NUL and LF on input
                continue
            if byte == 0x0D:
                line = self._input.decode("ascii", errors="replace")
                self._input.clear()
                self._handle_line(line)
            else:
                self._input.append(byte)

    async def read_chunk(self, timeout: float) -> bytes:
        if not self._outbound:
            if not self._open:
                raise TransportNotConnected("Simulated adapter is not connected.")
            self._data_event.clear()
            try:
                await asyncio.wait_for(self._data_event.wait(), timeout)
            except TimeoutError:
                raise TransportTimeout(
                    f"No data from the simulator within {timeout:.1f}s."
                ) from None
            if not self._outbound:
                raise TransportNotConnected("Simulated adapter disconnected.")
        return self._outbound.popleft()

    def drain(self) -> None:
        self._outbound.clear()
        self._data_event.clear()

    # ------------------------------------------------------------------ command dispatch

    def _handle_line(self, raw: str) -> None:
        self.tx_log.append(raw.encode("ascii", errors="replace"))
        if self.unresponsive:
            return
        state = self._state
        echo = raw if state.echo else None
        command = raw.replace(" ", "").upper()
        if not command:
            # A bare CR repeats the previous command on a real ELM327.
            if self._last_command is None:
                self._emit(echo, [])
                return
            command = self._last_command
        self._last_command = command

        if command.startswith("AT"):
            lines = self._at(command[2:])
        elif command.startswith("ST"):
            lines = self._st(command[2:])
        else:
            lines = self.inject_lines.pop(command, []) + self._obd(command)
        self._emit(echo, lines, late=self.late_output.get(command),
                   busy=self.busy_for.get(command))

    def _format_output(self, echo: str | None, lines: list[str]) -> bytes:
        eol = "\r\n" if self._state.linefeeds else "\r"
        text = ""
        if echo is not None:
            text += echo + eol
        for line in lines:
            text += line + eol
        text += eol + ">"
        return text.encode("ascii")

    def _emit(self, echo: str | None, lines: list[str], *, late: float | None = None,
              busy: float | None = None) -> None:
        data = self._format_output(echo, lines)
        if busy is not None:
            self._busy_data = data
            if math.isfinite(busy):
                self._busy = asyncio.get_running_loop().call_later(busy, self._finish_busy)
            return
        if late is not None:
            asyncio.get_running_loop().call_later(late, self._push, data)
            return
        self._push(data)

    def _push(self, data: bytes) -> None:
        if not self._open:
            return
        for start in range(0, len(data), self.chunk_size):
            self._outbound.append(data[start:start + self.chunk_size])
        self._data_event.set()

    def _finish_busy(self) -> None:
        data, self._busy_data, self._busy = self._busy_data, None, None
        if data is not None:
            self._push(data)

    def _interrupt(self) -> None:
        if self._busy is not None:
            self._busy.cancel()
        self._busy, self._busy_data = None, None
        log.debug("sim: busy command interrupted")
        self._push(self._format_output(None, ["STOPPED"]))

    @property
    def is_busy(self) -> bool:
        return self._busy_data is not None

    # ------------------------------------------------------------------ AT / ST

    def _at(self, cmd: str) -> list[str]:
        state = self._state
        if cmd in ("Z", "WS"):
            self._state = _AdapterState(protocol=state.protocol)
            return ["", ELM_ID]
        if cmd == "D":
            # UNVERIFIED: exactly which settings ATD resets; modelled as header/filter/
            # CAF/headers, keeping echo, linefeeds and spaces.
            state.header = None
            state.receive_filter = None
            state.priority = "18"
            state.caf = True
            state.headers = False
            state.fc_mode = "0"
            return ["OK"]
        flag = re.fullmatch(r"([ELSH]|CAF)([01])", cmd)
        if flag:
            attr = {"E": "echo", "L": "linefeeds", "S": "spaces", "H": "headers", "CAF": "caf"}
            setattr(state, attr[flag.group(1)], flag.group(2) == "1")
            return ["OK"]
        # SP saves the protocol in non-volatile memory; TP (try protocol) does not. The
        # simulator has no memory across resets, so both behave the same here.
        proto = re.fullmatch(r"[ST]P(A?[0-9A-C])", cmd)
        if proto:
            state.protocol = proto.group(1)
            state.detected = False
            return ["OK"]
        if cmd == "DP":
            return [self._describe_protocol()]
        if cmd == "DPN":
            return [self._protocol_number()]
        if cmd == "RV":
            return [f"{self.vehicle.battery_voltage:.1f}V"]
        if cmd == "I":
            return [ELM_ID]
        if cmd == "@1":
            return [ELM_AT1]
        if re.fullmatch(r"AT[012]|ST[0-9A-F]{2}", cmd):
            return ["OK"]
        flow = re.fullmatch(r"FC(SH[0-9A-F]{3,8}|SD[0-9A-F]{2,16}|SM[0-2])", cmd)
        if flow:
            kind, value = flow.group(1)[:2], flow.group(1)[2:]
            if kind == "SH":
                state.fc_header = value
            elif kind == "SD":
                state.fc_data = value
            elif value == "1" and (state.fc_header is None or state.fc_data is None):
                return ["?"]  # ELM327 datasheet: mode 1 needs ATFCSH and ATFCSD first
            else:
                state.fc_mode = value
            return ["OK"]
        header = re.fullmatch(r"SH([0-9A-F]{3}|[0-9A-F]{6}|[0-9A-F]{8})", cmd)
        if header:
            value = header.group(1)
            if len(value) == 8:
                state.priority, value = value[:2], value[2:]
            state.header = value.rjust(6, "0")
            return ["OK"]
        priority = re.fullmatch(r"CP([0-9A-F]{2})", cmd)
        if priority:
            state.priority = priority.group(1)
            return ["OK"]
        cra = re.fullmatch(r"CRA([0-9A-FX]{3}|[0-9A-FX]{8})?", cmd)
        if cra:
            state.receive_filter = cra.group(1)
            return ["OK"]
        return ["?"]

    def _st(self, cmd: str) -> list[str]:
        return {"DI": [STN_DEVICE], "I": [STN_FIRMWARE], "SN": [STN_SERIAL]}.get(cmd, ["?"])

    def _protocol_number(self) -> str:
        state = self._state
        if state.protocol.startswith("A") or state.protocol == "0":
            fallback = state.protocol[1:] if state.protocol.startswith("A") else "0"
            return "A" + (self.vehicle.protocol if state.detected else fallback)
        return state.protocol

    def _describe_protocol(self) -> str:
        state = self._state
        auto = state.protocol.startswith("A") or state.protocol == "0"
        if auto:
            return f"AUTO, {PROTOCOL_NAMES[self.vehicle.protocol]}" if state.detected else "AUTO"
        return PROTOCOL_NAMES[state.protocol]

    # ------------------------------------------------------------------ OBD / UDS

    def _obd(self, command: str) -> list[str]:
        if not re.fullmatch(r"(?:[0-9A-F]{2})+", command):
            return ["?"]
        state = self._state
        vehicle = self.vehicle
        auto = state.protocol.startswith("A") or state.protocol == "0"
        prefix: list[str] = []
        if auto and not state.detected:
            prefix = ["SEARCHING..."]
            if not vehicle.ignition_on:
                return prefix + ["UNABLE TO CONNECT"]
            state.detected = True
        elif not auto and state.protocol != vehicle.protocol:
            return ["CAN ERROR" if state.protocol in _CAN_PROTOCOLS else "NO DATA"]
        if not vehicle.ignition_on:
            return ["NO DATA"]

        request = bytes.fromhex(command)
        if not state.caf:
            # With CAF off the host supplies the ISO-TP PCI byte itself.
            request = request[1:1 + (request[0] & 0x0F)]
            if not request:
                return prefix + ["NO DATA"]
        self._tick += 1
        targets, physical = self._targets()
        messages: list[tuple[SimEcu, bytes]] = []
        for ecu in targets:
            for payload in self._ecu_response(ecu, request, physical):
                if self._passes_filter(ecu):
                    messages.append((ecu, payload))
        if not messages:
            return prefix + ["NO DATA"]
        return prefix + self._format(messages)

    def _targets(self) -> tuple[list[SimEcu], bool]:
        """ECUs addressed by the current header, and whether addressing is physical."""
        state = self._state
        ecus = self.vehicle.ecus
        if state.header is None:
            return ecus, False
        if self.vehicle.is_29bit:
            can_id = int(state.priority + state.header, 16) & 0x1FFFFFFF
            if can_id >> 8 == 0x18DB33:
                return ecus, False
            return [e for e in ecus if can_id == 0x18DA00F1 | (e.address << 8)], True
        can_id = int(state.header, 16) & 0x7FF
        if can_id == 0x7DF:
            return ecus, False
        return [e for e in ecus if e.request_id == can_id], True

    def _response_id(self, ecu: SimEcu) -> str:
        if self.vehicle.is_29bit:
            return f"18DAF1{ecu.address:02X}"
        return f"{ecu.response_id:03X}"

    def _passes_filter(self, ecu: SimEcu) -> bool:
        pattern = self._state.receive_filter
        if pattern is None:
            return True
        can_id = self._response_id(ecu)
        return len(pattern) == len(can_id) and all(
            p in ("X", c) for p, c in zip(pattern, can_id, strict=True)
        )

    def _ecu_response(self, ecu: SimEcu, req: bytes, physical: bool) -> list[bytes]:
        sid = req[0]
        if ecu.kind == "module" and sid not in _UDS_SIDS:
            return []  # not an emissions ECU: ignores OBD services
        if sid in _UDS_SIDS:
            # UNVERIFIED in general: many ECUs also answer 0x3E/0x22 functionally; the
            # simulator only models physical addressing for UDS.
            return self._uds(ecu, req) if physical else []
        handler = {
            0x01: self._mode01,
            0x02: self._mode02,
            0x03: self._dtc_mode,
            0x04: self._mode04,
            0x07: self._dtc_mode,
            0x09: self._mode09,
            0x0A: self._dtc_mode,
        }.get(sid)
        if handler is None:
            return [bytes([0x7F, sid, 0x11])] if physical else []
        response = handler(ecu, req)
        return [response] if response is not None else []

    # --- service 01 -------------------------------------------------------------

    def _engine_pid_values(self) -> dict[int, bytes]:
        v = self.vehicle
        phase = self.seed * 7 + self._tick
        running = v.engine_running
        rpm = 780 + (phase * 37) % 60 if running else 0
        maf = 330 + (phase * 13) % 40 if running else 0
        stft = 126 + (phase % 5) if running else 128
        dtc_count = min(len(v.stored_dtcs), 0x7F)
        monitors_supported = 0x65
        return {
            0x01: bytes([(0x80 if v.mil_on else 0) | dtc_count, 0x07, monitors_supported,
                         0x00 if v.readiness_complete else monitors_supported]),
            0x03: bytes([0x02 if running else 0x01, 0x00]),
            0x04: bytes([0x33 if running else 0x00]),
            0x05: bytes([130 if running else 60]),  # 90 C running, 20 C cold
            0x06: bytes([stft]),
            0x07: bytes([131]),
            0x0B: bytes([35 if running else 101]),
            0x0C: (rpm * 4).to_bytes(2, "big"),
            0x0D: bytes([0]),
            0x0E: bytes([140 if running else 128]),
            0x0F: bytes([65]),
            0x10: maf.to_bytes(2, "big"),
            0x11: bytes([38 if running else 0]),
            0x1C: bytes([0x06]),  # EOBD
            0x1F: (phase * 2 if running else 0).to_bytes(2, "big"),
            0x21: (42 if v.mil_on else 0).to_bytes(2, "big"),
            0x2F: bytes([153]),
            0x31: v.distance_since_clear_km.to_bytes(2, "big"),
            0x33: bytes([101]),
            0x42: round(v.battery_voltage * 1000).to_bytes(2, "big"),
            0x46: bytes([60]),
            0x5C: bytes([135 if running else 60]),
            0xA6: round(v.odometer_km * 10).to_bytes(4, "big"),
        }

    def _mode01(self, ecu: SimEcu, req: bytes) -> bytes | None:
        if ecu.kind == "engine":
            values = self._engine_pid_values()
        else:
            values = {0x01: bytes([0x00, 0x00, 0x00, 0x00])}
        supported = _with_range_pids(set(values))
        out = bytearray([0x41])
        for pid in req[1:7]:  # CAN allows up to 6 PIDs per request
            if pid % 0x20 == 0 and pid in supported:
                out += bytes([pid]) + _bitmap(pid, supported)
            elif pid in values:
                out += bytes([pid]) + values[pid]
        return bytes(out) if len(out) > 1 else None

    # --- service 02 -------------------------------------------------------------

    def _mode02(self, ecu: SimEcu, req: bytes) -> bytes | None:
        v = self.vehicle
        if ecu.kind != "engine" or not v.stored_dtcs or len(req) < 2:
            return None
        pid = req[1]
        frame = req[2] if len(req) > 2 else 0
        if frame != 0:
            return None
        values = {
            0x02: encode_dtc(v.stored_dtcs[0]),
            0x04: bytes([0x66]),
            0x05: bytes([123]),  # 83 C
            0x0C: (2450 * 4).to_bytes(2, "big"),
            0x0D: bytes([72]),
            0x11: bytes([0x40]),
        }
        supported = _with_range_pids(set(values))
        if pid % 0x20 == 0 and pid in supported:
            data = _bitmap(pid, supported)
        elif pid in values:
            data = values[pid]
        else:
            return None
        return bytes([0x42, pid, frame]) + data

    # --- services 03 / 07 / 0A / 04 ----------------------------------------------

    def _dtc_mode(self, ecu: SimEcu, req: bytes) -> bytes | None:
        if len(req) != 1:
            return None
        v = self.vehicle
        codes = {0x03: v.stored_dtcs, 0x07: v.pending_dtcs, 0x0A: v.permanent_dtcs}[req[0]]
        if ecu.kind != "engine":
            codes = []
        body = b"".join(encode_dtc(c) for c in codes)
        return bytes([req[0] + 0x40, len(codes)]) + body

    def _mode04(self, ecu: SimEcu, req: bytes) -> bytes | None:
        if len(req) != 1:
            return None
        if ecu.kind == "engine":
            self.vehicle.clear_dtcs()
        return b"\x44"

    # --- service 09 -------------------------------------------------------------

    def _mode09(self, ecu: SimEcu, req: bytes) -> bytes | None:
        if len(req) != 2:
            return None
        v = self.vehicle
        ecu_name = (ecu.name.encode("ascii").ljust(4, b"\x00") + b"-"
                    + ecu.long_name.encode("ascii")).ljust(20, b"\x00")
        if ecu.kind == "engine":
            values = {
                0x02: v.vin.encode("ascii"),
                0x04: v.calibration_id.encode("ascii").ljust(16, b"\x00")[:16],
                0x06: v.cvn,
                0x0A: ecu_name,
            }
        else:
            values = {0x0A: ecu_name}
        pid = req[1]
        if pid == 0x00:
            return bytes([0x49, 0x00]) + _bitmap(0x00, set(values))
        if pid not in values:
            return None
        return bytes([0x49, pid, 0x01]) + values[pid]

    # --- UDS ----------------------------------------------------------------------

    def _uds(self, ecu: SimEcu, req: bytes) -> list[bytes]:
        sid = req[0]
        v = self.vehicle
        if sid == 0x3E:
            if len(req) != 2 or req[1] & 0x7F != 0:
                return [bytes([0x7F, sid, 0x12])]
            return [] if req[1] & 0x80 else [b"\x7E\x00"]  # 0x80 = suppress response
        if sid == 0x10:
            if len(req) != 2:
                return [bytes([0x7F, sid, 0x13])]
            if req[1] in (0x01, 0x03):
                return [bytes([0x50, req[1], 0x00, 0x32, 0x01, 0xF4])]  # P2 50 ms, P2* 5 s
            if req[1] == 0x02:
                return [bytes([0x7F, sid, 0x22])]
            return [bytes([0x7F, sid, 0x12])]
        if sid == 0x22:
            if len(req) != 3:
                return [bytes([0x7F, sid, 0x13])]
            did = int.from_bytes(req[1:3], "big")
            key = (ecu.request_id, did)
            if key not in v.uds_dids:
                return [bytes([0x7F, sid, 0x31])]
            answer = bytes([0x62]) + req[1:3] + v.uds_dids[key]
            if key in v.uds_pending_dids:
                return [bytes([0x7F, sid, 0x78]), answer]
            return [answer]
        # 0x19 ReadDTCInformation
        if len(req) != 3:
            return [bytes([0x7F, sid, 0x13])]
        if req[1] != 0x02:
            return [bytes([0x7F, sid, 0x12])]
        records = b""
        availability = v.uds_dtc_availability.get(ecu.request_id, 0xFF)
        if ecu.request_id in v.uds_dtc_records:
            for code, status in v.uds_dtc_records[ecu.request_id]:
                if status & req[2]:
                    records += bytes.fromhex(code) + bytes([status])
        elif ecu.kind == "engine":
            statuses: dict[str, int] = {}
            for code in v.pending_dtcs:
                statuses[code] = statuses.get(code, 0) | 0x04  # pendingDTC
            for code in v.stored_dtcs:
                statuses[code] = statuses.get(code, 0) | 0x09  # testFailed + confirmedDTC
            for code, status in statuses.items():
                if status & req[2]:
                    records += encode_dtc(code) + b"\x00" + bytes([status])
        return [bytes([0x59, 0x02, availability]) + records]

    # ------------------------------------------------------------------ output format

    def _frames_sent(self, ecu: SimEcu, payload: bytes) -> list[bytes]:
        """The ISO-TP frames this ECU actually sends for one answer.

        An ECU sends its consecutive frames only after it receives a flow control frame.
        Mode 1 addresses that frame to the ATFCSH id. The automatic modes are modelled on
        a real OBDLink CX and a 2017 VW-group car: an ECU that answers on request + 8 gets
        its flow control, a module that answers elsewhere (773 -> 7DD) does not and
        stalls after its first frame. 29-bit ECUs are not modelled and never stall.
        """
        frames = _isotp_frames(payload, ecu.padding)
        if len(frames) == 1 or self.vehicle.is_29bit:
            return frames
        state = self._state
        if state.fc_mode == "1":
            reached = state.fc_header == f"{ecu.request_id:03X}"
        else:
            reached = ecu.response_id == ecu.request_id + 8
        return frames if reached else frames[:1]

    def _format(self, messages: list[tuple[SimEcu, bytes]]) -> list[str]:
        state = self._state

        def hexs(data: bytes) -> str:
            return "".join(f"{b:02X} " for b in data) if state.spaces else data.hex().upper()

        def header_text(ecu: SimEcu) -> str:
            can_id = self._response_id(ecu)
            if not state.spaces:
                return can_id
            if len(can_id) == 3:
                return can_id + " "
            # UNVERIFIED: 29-bit header layout with spaces on ("18 DA F1 10 ").
            return hexs(bytes.fromhex(can_id))

        if state.headers or not state.caf:
            # Raw frames as seen on the bus; frames of different ECUs interleave.
            queues: dict[str, deque[str]] = {}
            for ecu, payload in messages:
                prefix = header_text(ecu) if state.headers else ""
                queue = queues.setdefault(ecu.name, deque())
                for frame in self._frames_sent(ecu, payload):
                    queue.append(prefix + hexs(frame))
            lines: list[str] = []
            while any(queues.values()):
                for queue in queues.values():
                    if queue:
                        lines.append(queue.popleft())
            return lines

        # Headers off, CAF on: the ELM strips PCI bytes and formats multi-frame messages.
        lines = []
        for ecu, payload in messages:
            if len(payload) <= 7:
                lines.append(hexs(payload))
                continue
            lines.append(f"{len(payload):03X}")
            for index, frame in enumerate(self._frames_sent(ecu, payload)):
                data = frame[2:] if index == 0 else frame[1:]
                lines.append(f"{index & 0x0F:X}:" + (" " if state.spaces else "") + hexs(data))
        return lines
