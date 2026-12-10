"""ObdService: the adapter connection plus every operation the MCP tools expose.

* Owns the transport, the ElmSession and one asyncio.Lock around whole operations.
* Connects lazily on first use. READ operations reconnect once when the link was lost
  (TransportNotConnected) and re-initialise and retry once when the adapter lost its
  configuration (ElmAdapterReset); the clear-codes execution never reconnects or retries.
* Requests addressed to one ECU go through :mod:`safety` (``resolve_target``,
  ``check_service_addressing``, ``check_header_for_session``) before anything is sent.
* Every request to the vehicle goes through :meth:`ObdService._send`, which validates it
  with :func:`safety.check_request`. The one exception is service 04, which only
  :meth:`ObdService._send_clear` can send, after the two-step token check.
* Every tx/rx line is appended to a JSONL transcript in ``OBDCX_LOG_DIR`` (one file per
  service instance, i.e. per server run). Nothing here prints to stdout.

All operations return plain JSON-serialisable dicts. Errors meant for the model are
raised as :class:`ObdServiceError` (or :class:`safety.SafetyError`) with a clean message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import math
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from . import safety
from .elm import (
    EcuResponse,
    ElmAdapterReset,
    ElmBusError,
    ElmError,
    ElmNoData,
    ElmNotConnectedToVehicle,
    ElmSession,
)
from .obd import (
    PIDS,
    SUPPORTED_PID_BITMAPS,
    classify_dtc,
    decode_monitor_status,
    decode_pid,
    decode_supported_pids,
    decode_vin_basics,
    describe_dtc,
    describe_nrc,
    format_did_data,
    parse_calibration_ids,
    parse_cvns,
    parse_dtcs,
    parse_ecu_name,
    parse_mode01,
    parse_mode02,
    parse_negative,
    parse_read_did,
    parse_uds_dtc_report,
    parse_uds_dtcs,
    parse_vin,
    resolve_pid,
)
from .obd import faults as fault_defs
from .safety import Policy, SafetyError
from .transport import (
    BleTransport,
    Transport,
    TransportError,
    TransportNotConnected,
    TransportTimeout,
)

log = logging.getLogger("obdlink_cx_mcp.service")

T = TypeVar("T")

DEBUG_LOG_NAME = "debug.log"
MAX_LIVE_PIDS = 16
MAX_SAMPLE_PIDS = 8  # distinct numeric PIDs per sampling call
MAX_SAMPLE_DURATION_S = 60.0
MIN_SAMPLE_INTERVAL_S = 0.2
MAX_TOTAL_SAMPLES = 600  # stored samples across all PIDs of one sampling call
MAX_FREEZE_FRAME_REQUESTS = 32
CLEAR_TIMEOUT_S = 10.0
CLEAR_GRACE_S = 10.0  # after the clear timeout: keep listening, transmit nothing

_ADDRESS_RE = re.compile(r"[0-9A-Fa-f:-]{1,64}")
_DTC_SERVICES = (("stored", "03"), ("pending", "07"), ("permanent", "0A"))
_MOMENT_NOTE = (
    "Values describe one moment in time; check them against the vehicle's service "
    "documentation before acting on them."
)

UDS_DTC_NOTE = (
    "UDS DTC numbering is manufacturer-defined unless the ECU reports SAE format. dtc_hex "
    "is the raw 3-byte code as the ECU sent it; sae_style_code renders its first two bytes "
    "the SAE J2012 way, which is only an interpretation. Look the codes up in the "
    "manufacturer's documentation; no generic descriptions are given for them."
)

EXPLAIN_NOTE = (
    "Each fault keeps what the ECU reported (raw_code, status, currently_failing, "
    "confirmed, status_flags; null = the ECU does not support that status bit) apart from "
    "interpretation, which comes from an offline dictionary: exact (the source's ECU "
    "criteria were all read and match), candidate (code found, criteria missing or "
    "different) or unknown. Check interpretations against the manufacturer's documentation."
)
# Negative responses meaning the module does not offer ReadDTCInformation 19 02 at all.
_UNSUPPORTED_NRCS = frozenset({0x11, 0x12, 0x7E, 0x7F})

TransportFactory = Callable[[str | None], Transport]


class ObdServiceError(Exception):
    """An operation failed in an expected way. The message is clean and actionable."""


class VehicleNotResponding(ObdServiceError):
    """The adapter answers but the vehicle does not (typically: ignition off)."""


# ---------------------------------------------------------------------------- config


def default_log_dir() -> Path:
    return Path("~/.obdlink-cx-mcp/logs").expanduser()


@dataclass(frozen=True)
class ServiceConfig:
    sim: bool = False
    address: str | None = None
    name_hint: str = "OBDLink"
    protocol: str = "0"
    log_dir: Path = field(default_factory=default_log_dir)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> ServiceConfig:
        protocol = (environ.get("OBDCX_PROTOCOL") or "0").strip().upper()
        if not re.fullmatch(r"A?[0-9A-C]", protocol):
            raise ObdServiceError(
                f"OBDCX_PROTOCOL={protocol!r} is not an ELM protocol number "
                "(use 0 for automatic, 6 for CAN 11-bit 500k, 7 for CAN 29-bit 500k)."
            )
        log_dir = environ.get("OBDCX_LOG_DIR")
        return cls(
            sim=environ.get("OBDCX_SIM") == "1",
            address=(environ.get("OBDCX_ADDRESS") or "").strip() or None,
            name_hint=environ.get("OBDCX_NAME_HINT") or "OBDLink",
            protocol=protocol,
            log_dir=Path(log_dir).expanduser() if log_dir else default_log_dir(),
        )


def configure_logging(
    log_dir: Path, *, stderr_level: int = logging.WARNING, debug_stderr: bool = False
) -> Path | None:
    """Application-level logging setup (called by the CLI, never by library code).

    * ``obdlink_cx_mcp`` loggers -> rotating ``debug.log`` at DEBUG (with tracebacks).
    * root logger -> stderr at ``stderr_level`` (DEBUG with ``debug_stderr``).
    Nothing ever goes to stdout. Returns the debug log path, or None if not writable.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_obdcx", False):
            root.removeHandler(handler)
    stderr = logging.StreamHandler(stream=_Stderr())
    stderr.setLevel(logging.DEBUG if debug_stderr else stderr_level)
    stderr.setFormatter(_NoTracebackFormatter("%(levelname)s %(name)s: %(message)s"))
    stderr._obdcx = True  # type: ignore[attr-defined]
    root.addHandler(stderr)
    root.setLevel(logging.DEBUG if debug_stderr else min(stderr_level, logging.INFO))

    pkg = logging.getLogger("obdlink_cx_mcp")
    pkg.setLevel(logging.DEBUG)
    for handler in list(pkg.handlers):
        if getattr(handler, "_obdcx", False):
            pkg.removeHandler(handler)
            handler.close()
    path = log_dir / DEBUG_LOG_NAME
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
    except OSError as exc:
        logging.getLogger("obdlink_cx_mcp").warning("cannot write debug log %s: %s", path, exc)
        return None
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    file_handler._obdcx = True  # type: ignore[attr-defined]
    pkg.addHandler(file_handler)
    return path


class _NoTracebackFormatter(logging.Formatter):
    """stderr gets one line per record; tracebacks go to the debug log file only."""

    def format(self, record: logging.LogRecord) -> str:
        saved = record.exc_info, record.exc_text, record.stack_info
        record.exc_info, record.exc_text, record.stack_info = None, None, None
        try:
            return super().format(record)
        finally:
            record.exc_info, record.exc_text, record.stack_info = saved


class _Stderr:
    """Resolve sys.stderr at write time (pytest and the CLI may swap it)."""

    def write(self, text: str) -> int:
        import sys

        return sys.stderr.write(text)

    def flush(self) -> None:
        import sys

        sys.stderr.flush()


# ---------------------------------------------------------------------------- transcript


class TranscriptLog:
    """Append-only JSONL transcript: one line per tx/rx text and per operation event."""

    def __init__(self, log_dir: Path) -> None:
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        self.path = log_dir / f"transcript-{stamp}-{os.getpid()}.jsonl"
        self.operation = "-"
        self._file: Any = None
        self._failed = False

    def _write(self, entry: dict[str, Any]) -> None:
        if self._failed:
            return
        try:
            if self._file is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._file = open(self.path, "a", encoding="utf-8")  # noqa: SIM115
            self._file.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._file.flush()
        except OSError as exc:
            self._failed = True
            log.warning("transcript disabled, cannot write %s: %s", self.path, exc)

    def record(self, direction: str, text: str) -> None:
        self._write({"ts": _now_iso(), "op": self.operation, "dir": direction, "text": text})

    def event(self, event: str, **detail: Any) -> None:
        self._write({"ts": _now_iso(), "op": self.operation, "event": event, **detail})

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


# ---------------------------------------------------------------------------- helpers


def _by_ecu(responses: list[EcuResponse]) -> list[EcuResponse]:
    """Stable ECU order (the adapter returns bus-completion order)."""
    return sorted(responses, key=lambda r: (len(r.ecu), r.ecu))


def _dtc_entry(code: str) -> dict[str, Any]:
    info = classify_dtc(code)
    entry = {
        "code": info["code"],
        "system": info["system"],
        "scope": info["scope"],
        "area": info["area"],
        "description": describe_dtc(code),
    }
    if info.get("note"):
        entry["note"] = info["note"]
    return entry


def _codes_of(codes: dict[str, dict[str, list[str]]], kind: str) -> dict[str, list[str]]:
    """{ecu: sorted codes} for one kind, ECUs without codes omitted (order-insensitive)."""
    return {ecu: sorted(per[kind]) for ecu, per in sorted(codes.items()) if per[kind]}


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def pid_is_numeric(pdef: Any) -> bool:
    """True if the PID decodes to a single number (int/float), judged by decoding probe
    payloads; dict/str/list-valued PIDs (monitor status, fuel system status, O2 sensor
    pairs...) are not numeric and cannot be sampled."""
    for fill in (0x00, 0x55, 0x80):
        try:
            value = pdef.decode(bytes([fill]) * pdef.length)
        except (ValueError, IndexError, ZeroDivisionError, KeyError):
            continue
        if value is not None:
            return _is_number(value)
    return False


def _negative_info(response: EcuResponse) -> dict[str, Any]:
    neg = parse_negative(response.data)
    assert neg is not None
    return {
        "ecu": response.ecu,
        "negative_response": True,
        "rejected_service": f"{neg[0]:02X}",
        "nrc": f"{neg[1]:02X}",
        "nrc_description": describe_nrc(neg[1]),
    }


# ---------------------------------------------------------------------------- service


class ObdService:
    """One adapter, one session, one lock. See the module docstring."""

    def __init__(
        self,
        config: ServiceConfig | None = None,
        *,
        policy: Policy | None = None,
        environ: Mapping[str, str] | None = None,
        transport_factory: TransportFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        default_timeout: float = 5.0,
        fault_dictionary: fault_defs.FaultDictionary | None = None,
    ) -> None:
        environ = os.environ if environ is None else environ
        self.config = config or ServiceConfig.from_env(environ)
        self.policy = policy or Policy.from_env(environ)
        self._factory = transport_factory or self._default_factory
        self._clock = clock
        self._sleep = sleep
        self._timeout = default_timeout
        self.clear_timeout_s = CLEAR_TIMEOUT_S
        self.clear_grace_s = CLEAR_GRACE_S
        self._resync_on_init = False  # next session starts with interrupt + ATI resync
        self._address = self.config.address
        self._transport: Transport | None = None
        self._session: ElmSession | None = None
        self._needs_reinit = False
        self._detected = False
        self._ecus_seen: set[str] = set()
        self._capture: list[str] | None = None
        self._lock = asyncio.Lock()
        self._tokens = safety.ClearTokenStore(clock)
        self.transcript = TranscriptLog(self.config.log_dir)
        self.debug_log_path = self.config.log_dir / DEBUG_LOG_NAME
        self.fault_dictionary = fault_dictionary or fault_defs.load_bundled_dictionary()

    # ------------------------------------------------------------------ plumbing

    def _default_factory(self, address: str | None) -> Transport:
        if self.config.sim:
            from .sim import SimTransport

            return SimTransport()
        return BleTransport(address, name_hint=self.config.name_hint)

    @property
    def transport(self) -> Transport | None:
        return self._transport

    @property
    def session(self) -> ElmSession | None:
        return self._session

    @property
    def is_connected(self) -> bool:
        return self._session is not None and self._transport is not None and (
            self._transport.is_open
        )

    def _on_record(self, direction: str, text: str) -> None:
        self.transcript.record(direction, text)
        if self._capture is not None and direction == "rx":
            self._capture.append(text)

    @asynccontextmanager
    async def _operation(self, name: str) -> AsyncIterator[None]:
        async with self._lock:
            self.transcript.operation = name
            self.transcript.event("start")
            try:
                yield
            except BaseException as exc:
                self.transcript.event("error", error=f"{type(exc).__name__}: {exc}")
                raise
            else:
                self.transcript.event("end")
            finally:
                self.transcript.operation = "-"

    async def _ensure_connected(self) -> ElmSession:
        if self.is_connected and not self._needs_reinit:
            assert self._session is not None
            return self._session
        if self._transport is None:
            self._transport = self._factory(self._address)
        log.info("connecting via %s", type(self._transport).__name__)
        if self._session is not None and self._session.resync_pending:
            self._resync_on_init = True
        self._tokens.invalidate()
        self._session = None
        self._detected = False
        await self._transport.open()
        session = ElmSession(
            self._transport, protocol=self.config.protocol, default_timeout=self._timeout
        )
        session.on_record = self._on_record
        if self._resync_on_init:
            # A previous command (the clear) may still be running or its prompt may still
            # be on its way: interrupt and resynchronise before the reset.
            session.request_resync()
        try:
            await session.initialize()
        except BaseException:
            await self._drop_link()
            raise
        self._session = session
        self._needs_reinit = False
        self._resync_on_init = False
        return session

    async def _drop_link(self) -> None:
        """Forget the session and close the transport. Never raises."""
        self._tokens.invalidate()
        self._session = None
        self._detected = False
        if self._transport is not None:
            try:
                await self._transport.close()
            except Exception:  # best effort
                log.debug("transport close failed", exc_info=True)

    async def _with_reconnect(self, fn: Callable[[], Awaitable[T]]) -> T:
        """Run a READ body; on a lost link reconnect once and run it again; if the adapter
        lost its configuration (reset), re-initialise once and run it again."""
        try:
            await self._ensure_connected()
            return await fn()
        except TransportNotConnected as exc:
            log.warning("link lost (%s); reconnecting once", exc)
            self.transcript.event("reconnect", reason=str(exc))
            await self._drop_link()
        except ElmAdapterReset as exc:
            log.warning("adapter lost its configuration (%s); re-initialising once", exc)
            self.transcript.event("reinitialise", reason=str(exc))
            self._mark_adapter_reset()
        await self._ensure_connected()
        return await fn()

    def _mark_adapter_reset(self) -> None:
        self._needs_reinit = True
        self._detected = False

    async def _read_op(self, name: str, fn: Callable[[], Awaitable[T]]) -> T:
        async with self._operation(name):
            return await self._with_reconnect(fn)

    async def _voltage(self) -> float | None:
        try:
            return await self._session.voltage() if self._session else None
        except (TransportError, ElmError):
            return None

    async def _ensure_vehicle(self) -> None:
        if self._detected:
            return
        assert self._session is not None
        try:
            await self._session.detect_protocol()
        except ElmNotConnectedToVehicle as exc:
            raise VehicleNotResponding(self._not_responding_message(exc, await self._voltage()))\
                from exc
        self._detected = True

    @staticmethod
    def _not_responding_message(exc: Exception, voltage: float | None) -> str:
        volts = f"battery {voltage:.1f} V at the OBD port" if voltage is not None else (
            "battery voltage unknown")
        return (
            f"The adapter is reachable ({volts}) but the vehicle is not answering OBD "
            "requests. Turn the ignition ON (engine running is fine), check the adapter is "
            f"fully seated in the OBD port, then try again. Adapter said: {exc}"
        )

    async def _send(self, request: str, timeout: float | None = None) -> list[EcuResponse]:
        """The single choke point for requests to the vehicle (policy-checked)."""
        assert self._session is not None
        checked = safety.check_request(request, self.policy)
        responses = await self._session.request(checked, timeout)
        self._ecus_seen.update(r.ecu for r in responses if r.ecu)
        return responses

    async def _request(self, request: str, timeout: float | None = None) -> list[EcuResponse]:
        """_send with adapter errors mapped to clean messages. NO DATA -> []."""
        try:
            return _by_ecu(await self._send(request, timeout))
        except ElmNoData:
            return []
        except ElmAdapterReset:
            self._mark_adapter_reset()
            raise
        except ElmNotConnectedToVehicle as exc:
            self._detected = False
            raise VehicleNotResponding(self._not_responding_message(exc, await self._voltage()))\
                from exc
        except ElmBusError as exc:
            self._detected = False
            raise ObdServiceError(
                f"The adapter reported a bus error for request {request}: {exc}. If the "
                "ignition was just turned off, turn it back on and retry."
            ) from exc

    def _check_target_for_session(self, target: safety.EcuTarget) -> None:
        """The header's CAN width must match the detected session (call after
        _ensure_vehicle; raises SafetyError before anything is sent)."""
        assert self._session is not None
        bits = self._session.header_bits if self._session.is_can else None
        safety.check_header_for_session(target, bits)

    @asynccontextmanager
    async def _ecu_header(self, target: safety.EcuTarget) -> AsyncIterator[None]:
        """Addressing for the body via a safety-validated target; functional addressing is
        always restored."""
        assert self._session is not None
        self._check_target_for_session(target)
        try:
            await self._session.set_header(target.header, response_id=target.response_id)
        except BaseException:
            self._needs_reinit = True  # half-applied header: reset the adapter next time
            raise
        try:
            yield
        finally:
            try:
                await self._session.set_header(None)
            except BaseException:
                log.exception("restoring functional addressing failed; adapter will be reset")
                self._needs_reinit = True

    # ------------------------------------------------------------------ scan / connect

    async def scan_adapters(self, timeout_s: float = 8.0, include_all: bool = False) -> dict:
        if not 1.0 <= float(timeout_s) <= 30.0:
            raise ObdServiceError("timeout_s must be between 1 and 30 seconds.")
        notes: list[str] = []
        if self.config.sim:
            return {
                "adapters": [{"address": "sim", "name": "OBDLink CX (simulated)", "rssi": None,
                              "advertises_cx_service": True}],
                "notes": ["Simulator mode (OBDCX_SIM=1): no Bluetooth scan was done."],
            }
        if self.is_connected:
            notes.append("Already connected: the connected adapter stops advertising, so it "
                         "may be missing from this list.")
        found = await BleTransport.discover(
            float(timeout_s), self.config.name_hint, include_all=bool(include_all)
        )
        if not found:
            notes.append("Nothing found. Plug the adapter in, ignition on, close other apps "
                         "using it, and retry; include_all=true lists every BLE device.")
        notes.append("On macOS the address is a CoreBluetooth UUID specific to this Mac.")
        return {
            "adapters": [
                {"address": a.address, "name": a.name, "rssi": a.rssi,
                 "advertises_cx_service": a.advertises_cx_service}
                for a in found
            ],
            "notes": notes,
        }

    async def connect(self, address: str | None = None) -> dict:
        notes: list[str] = []
        if address is not None:
            address = address.strip()
            if not _ADDRESS_RE.fullmatch(address):
                raise ObdServiceError(
                    f"address {address!r} is not a Bluetooth address or CoreBluetooth UUID "
                    "(hex digits, ':' and '-' only). Use obd_scan_adapters to find it."
                )
        async with self._operation("connect"):
            if address is not None and self.config.sim:
                notes.append("Simulator mode: the address is ignored.")
            elif address is not None and address != self._address:
                await self._drop_link()
                self._transport = None
                self._address = address
            await self._with_reconnect(self._noop)
            vehicle = await self._vehicle_summary()
            return {"connected": True, **self._adapter_dict(), "vehicle": vehicle,
                    "notes": notes}

    @staticmethod
    async def _noop() -> None:
        return None

    async def disconnect(self) -> dict:
        async with self._operation("disconnect"):
            was = self.is_connected
            await self._drop_link()
            return {"connected": False, "was_connected": was,
                    "notes": ["Any pending clear-codes token was cancelled."] if was else []}

    async def close(self) -> None:
        """Shutdown hook (server lifespan)."""
        async with self._lock:
            await self._drop_link()
            self.transcript.close()

    def _adapter_dict(self) -> dict:
        info = self._session.info if self._session else None
        return {
            "transport": self._transport.name if self._transport else None,
            "adapter": None if info is None else {
                "id": info.elm_id,
                "device": info.device,
                "firmware": info.firmware,
                "protocol_number": info.protocol_number,
                "protocol": info.protocol_name,
            },
        }

    async def _vehicle_summary(self) -> dict:
        """MIL / DTC count / ECUs, or why the vehicle is not answering. Raises only
        transport errors."""
        try:
            await self._ensure_vehicle()
            monitors = await self._monitor_status()
        except ObdServiceError as exc:
            return {"responding": False, "message": str(exc)}
        return {
            "responding": True,
            "mil_on": any(m["mil_on"] for m in monitors.values()),
            "dtc_count": sum(m["dtc_count"] for m in monitors.values()),
            "ecus": sorted(self._ecus_seen),
        }

    async def status(self) -> dict:
        out: dict[str, Any] = {
            "connected": False,
            "mode": "simulator" if self.config.sim else "bluetooth",
            "configured_address": self._address,
            "policy": self.policy.capabilities(),
            "logs": {"transcript": str(self.transcript.path), "debug": str(self.debug_log_path)},
        }
        async with self._operation("status"):
            try:
                await self._with_reconnect(self._noop)
            except (TransportError, ElmError, OSError) as exc:
                out["error"] = str(exc)
                return out
            out["connected"] = True
            out.update(self._adapter_dict())
            out["battery_voltage_v"] = await self._voltage()
            try:
                try:
                    out["vehicle"] = await self._vehicle_summary()
                except ElmAdapterReset as exc:
                    log.warning("adapter lost its configuration (%s); re-initialising once", exc)
                    self.transcript.event("reinitialise", reason=str(exc))
                    self._mark_adapter_reset()
                    await self._ensure_connected()
                    out["vehicle"] = await self._vehicle_summary()
            except (TransportError, ElmError) as exc:
                out["connected"] = self.is_connected
                out["error"] = str(exc)
                return out
            if self._session is not None and self._session.info is not None:
                out["adapter"]["protocol_number"] = self._session.info.protocol_number
                out["adapter"]["protocol"] = self._session.info.protocol_name
        return out

    # ------------------------------------------------------------------ vehicle info

    async def vehicle_info(self) -> dict:
        return await self._read_op("vehicle_info", self._vehicle_info)

    async def _vehicle_info(self) -> dict:
        await self._ensure_vehicle()
        ecus: dict[str, dict[str, Any]] = {}
        notes: list[str] = []
        parsers: list[tuple[str, str, Callable[[bytes], Any]]] = [
            ("0902", "vin", parse_vin),
            ("0904", "calibration_ids", parse_calibration_ids),
            ("0906", "cvns", parse_cvns),
            ("090A", "ecu_name", parse_ecu_name),
        ]
        for request, key, parser in parsers:
            responses = await self._request(request)
            if not responses:
                notes.append(f"No ECU answered {request} ({key}).")
            for response in responses:
                entry = ecus.setdefault(response.ecu, {})
                if response.is_negative:
                    entry[key] = None
                    continue
                try:
                    entry[key] = parser(response.data)
                except ValueError as exc:
                    entry[key] = None
                    notes.append(f"{response.ecu} {key}: could not parse ({exc}).")
        vin = next((e["vin"] for e in ecus.values() if e.get("vin")), None)
        decoded = None
        if vin:
            try:
                decoded = decode_vin_basics(vin)
            except ValueError as exc:
                notes.append(f"VIN could not be decoded: {exc}")
        return {"vin": vin, "vin_decoded": decoded, "ecus": ecus, "notes": notes}

    # ------------------------------------------------------------------ PIDs

    async def supported_pids(self) -> dict:
        return await self._read_op("supported_pids", self._supported_pids)

    async def _bitmap_walk(self, mode: str, frame: str = "") -> dict[str, set[int]]:
        """Walk the supported-PID bitmaps 00, 20, 40... per ECU while the continuation
        bit (base + 0x20 supported) says there are more."""
        supported: dict[str, set[int]] = {}
        wanting: set[str] | None = None  # None = first round: every ECU
        for base in SUPPORTED_PID_BITMAPS:
            responses = await self._request(f"{mode}{base:02X}{frame}")
            more: set[str] = set()
            for response in responses:
                if response.is_negative or (wanting is not None and response.ecu not in wanting):
                    continue
                try:
                    if mode == "01":
                        data = parse_mode01(response.data).get(base)
                    else:
                        data = parse_mode02(response.data).get(base, (0, None))[1]
                except ValueError:
                    continue
                if not data:
                    continue
                pids = set(decode_supported_pids(base, data))
                supported.setdefault(response.ecu, set()).update(pids)
                if base + 0x20 in pids:
                    more.add(response.ecu)
            if not more:
                break
            wanting = more
        return supported

    async def _supported_pids(self) -> dict:
        await self._ensure_vehicle()
        supported = await self._bitmap_walk("01")
        ecus = {}
        for ecu, pids in sorted(supported.items()):
            listed = []
            for pid in sorted(pids):
                if pid in SUPPORTED_PID_BITMAPS:
                    continue
                pdef = PIDS.get(pid)
                listed.append({
                    "pid": f"{pid:02X}",
                    "key": pdef.key if pdef else None,
                    "description": pdef.description if pdef else "not in decode table",
                    "unit": pdef.unit if pdef else None,
                })
            ecus[ecu] = {"count": len(listed), "pids": listed}
        notes = ["Use the key or the hex pid with obd_read_live_data / obd_sample_live_data."]
        if any(p["key"] is None for e in ecus.values() for p in e["pids"]):
            notes.append("PIDs without a key are supported by the car but not decoded here.")
        return {"ecus": ecus, "notes": notes}

    # ------------------------------------------------------------------ live data

    @staticmethod
    def _resolve_all(pids: list[str]) -> tuple[list[tuple[str, Any]], list[dict]]:
        if not isinstance(pids, list) or not pids:
            raise ObdServiceError("pids must be a non-empty list, e.g. [\"engine_rpm\", \"0D\"].")
        if len(pids) > MAX_LIVE_PIDS:
            raise ObdServiceError(f"At most {MAX_LIVE_PIDS} PIDs per call.")
        resolved, errors = [], []
        for ref in pids:
            try:
                pdef = resolve_pid(ref)
            except KeyError as exc:
                errors.append({"request": ref, "error": str(exc.args[0] if exc.args else exc)})
                continue
            if pdef.pid in SUPPORTED_PID_BITMAPS:
                errors.append({"request": ref, "error": "use obd_supported_pids for bitmaps"})
                continue
            resolved.append((ref, pdef))
        return resolved, errors

    async def _read_pid(self, pdef: Any) -> list[dict]:
        """[{ecu, value, raw, (error)}] for every ECU that answered; [] = no data."""
        out: list[dict] = []
        mismatched: list[dict] = []
        for response in await self._request(f"01{pdef.pid:02X}"):
            if response.is_negative:
                continue
            try:
                parsed = parse_mode01(response.data)
            except ValueError:
                continue
            data = parsed.get(pdef.pid)
            if data is None:
                if parsed:  # answered, but for another PID: a stale or mismatched answer
                    echoed = ", ".join(f"{p:02X}" for p in parsed)
                    mismatched.append({"ecu": response.ecu, "value": None,
                                       "raw": response.data.hex().upper(),
                                       "error": f"mismatched answer: PID {echoed} instead "
                                                f"of {pdef.pid:02X}; discarded"})
                continue
            decoded = decode_pid(pdef.pid, data)
            item = {"ecu": response.ecu, "value": decoded["value"], "raw": decoded["raw"]}
            if "error" in decoded:
                item["error"] = decoded["error"]
            out.append(item)
        return out + mismatched

    async def read_live_data(self, pids: list[str]) -> dict:
        resolved, errors = self._resolve_all(pids)

        async def body() -> dict:
            await self._ensure_vehicle()
            results: list[dict] = []
            for ref, pdef in resolved:
                base = {"request": ref, "pid": f"{pdef.pid:02X}", "key": pdef.key,
                        "description": pdef.description, "unit": pdef.unit}
                values = await self._read_pid(pdef)
                if not values:
                    results.append({**base, "status": "no data (not supported or not "
                                                      "available right now)"})
                    continue
                first = values[0]
                results.append({**base, **first,
                                **({"other_ecus": values[1:]} if len(values) > 1 else {})})
            return {"results": results + errors, "notes": [_MOMENT_NOTE]}

        return await self._read_op("read_live_data", body)

    async def sample_live_data(
        self, pids: list[str], duration_s: float = 10.0, interval_s: float = 1.0
    ) -> dict:
        duration_s, interval_s = float(duration_s), float(interval_s)
        if not 0 < duration_s <= MAX_SAMPLE_DURATION_S:
            raise ObdServiceError(f"duration_s must be > 0 and <= {MAX_SAMPLE_DURATION_S:.0f}.")
        if interval_s < MIN_SAMPLE_INTERVAL_S:
            raise ObdServiceError(f"interval_s must be >= {MIN_SAMPLE_INTERVAL_S}.")
        resolved, errors = self._resolve_all(pids)
        notes = [_MOMENT_NOTE]
        # 1. De-duplicate: keep the first reference to each PID.
        unique: list[tuple[str, Any]] = []
        dropped: list[str] = []
        seen: set[int] = set()
        for ref, pdef in resolved:
            if pdef.pid in seen:
                dropped.append(str(ref))
                continue
            seen.add(pdef.pid)
            unique.append((ref, pdef))
        if dropped:
            notes.append(f"Duplicate PIDs were sampled once: dropped {', '.join(dropped)}.")
        if len(unique) > MAX_SAMPLE_PIDS:
            raise ObdServiceError(
                f"At most {MAX_SAMPLE_PIDS} distinct PIDs can be sampled per call "
                f"({len(unique)} given); split them over several calls.")
        # 2. Only numeric PIDs can be sampled.
        sampled: list[tuple[str, Any]] = []
        for ref, pdef in unique:
            if pid_is_numeric(pdef):
                sampled.append((ref, pdef))
            else:
                errors.append({"request": ref, "pid": f"{pdef.pid:02X}", "key": pdef.key,
                               "note": "not numeric, use obd_read_live_data"})
        if not sampled:
            return {"results": errors, "notes": notes + ["No numeric PIDs to sample."]}
        # 3. Cap the total number of stored samples.
        wanted_rounds = int(duration_s / interval_s + 1e-9) + 1
        rounds = min(wanted_rounds, MAX_TOTAL_SAMPLES // len(sampled))
        if rounds < wanted_rounds:
            notes.append(
                f"Capped at {MAX_TOTAL_SAMPLES} samples in total: {rounds} rounds instead of "
                f"{wanted_rounds}, so sampling stops after about "
                f"{(rounds - 1) * interval_s:.1f} s.")

        async def body() -> dict:
            await self._ensure_vehicle()
            series: dict[int, list[list[Any]]] = {pdef.pid: [] for _, pdef in sampled}
            start = self._clock()
            for index in range(rounds):
                target = start + index * interval_s
                delay = target - self._clock()
                if delay > 0:
                    await self._sleep(delay)
                if self._clock() - start > duration_s + interval_s:
                    break  # the reads are slower than the interval: stop at the duration
                for _, pdef in sampled:
                    values = await self._read_pid(pdef)
                    if values and _is_number(values[0]["value"]):
                        elapsed = round(self._clock() - start, 3)
                        series[pdef.pid].append([elapsed, values[0]["value"]])
            results = []
            for ref, pdef in sampled:
                samples = series[pdef.pid]
                numbers = [v for _, v in samples]
                stats = None
                if numbers:
                    stats = {"min": min(numbers), "max": max(numbers),
                             "mean": round(sum(numbers) / len(numbers), 3),
                             "count": len(numbers)}
                entry = {"request": ref, "pid": f"{pdef.pid:02X}", "key": pdef.key,
                         "unit": pdef.unit, "stats": stats, "samples": samples}
                if not samples:
                    entry["status"] = "no data"
                results.append(entry)
            return {"duration_s": duration_s, "interval_s": interval_s,
                    "samples_format": "[seconds since start, value]",
                    "results": results + errors, "notes": notes}

        return await self._read_op("sample_live_data", body)

    # ------------------------------------------------------------------ DTCs

    async def _monitor_status(self) -> dict[str, dict]:
        """PID 01 per ECU. Raises VehicleNotResponding if no ECU answers (0101 is
        mandatory, so NO DATA here means the car is not talking, not 'no codes')."""
        out = {}
        responses = await self._request("0101")
        for response in responses:
            if response.is_negative:
                continue
            try:
                data = parse_mode01(response.data).get(0x01)
                if data is not None:
                    out[response.ecu] = decode_monitor_status(data).to_dict()
            except ValueError:
                continue
        if not out:
            self._detected = False
            raise VehicleNotResponding(self._not_responding_message(
                ElmNoData("no ECU answered 0101 (monitor status)"), await self._voltage()))
        return out

    async def _read_codes(self) -> tuple[dict[str, dict[str, list[str]]], list[str]]:
        """{ecu: {"stored": [...], "pending": [...], "permanent": [...]}}, notes."""
        assert self._session is not None
        codes: dict[str, dict[str, list[str]]] = {}
        notes: list[str] = []
        for kind, request in _DTC_SERVICES:
            responses = await self._request(request)
            if not responses:
                notes.append(f"Service {request} ({kind}): no ECU answered (NO DATA); "
                             "treated as no codes.")
            for response in responses:
                entry = codes.setdefault(response.ecu, {k: [] for k, _ in _DTC_SERVICES})
                if response.is_negative:
                    notes.append(f"{response.ecu} refused service {request} "
                                 f"({describe_nrc(response.nrc or 0)}).")
                    continue
                try:
                    # Accumulate: a non-CAN ECU sends several messages of up to 3 codes.
                    entry[kind] += parse_dtcs(response.data, can=self._session.is_can)
                except ValueError as exc:
                    notes.append(f"{response.ecu} {kind}: could not parse ({exc}).")
        return codes, notes

    async def read_dtcs(self) -> dict:
        async def body() -> dict:
            await self._ensure_vehicle()
            monitors = await self._monitor_status()
            codes, notes = await self._read_codes()
            ecus: dict[str, dict] = {}
            for ecu in sorted(set(codes) | set(monitors)):
                per = codes.get(ecu, {k: [] for k, _ in _DTC_SERVICES})
                ecus[ecu] = {kind: [_dtc_entry(c) for c in per[kind]] for kind, _ in
                             _DTC_SERVICES}
                if ecu in monitors:
                    m = monitors[ecu]
                    ecus[ecu]["mil_on"] = m["mil_on"]
                    ecus[ecu]["readiness"] = {
                        "ignition": m["ignition"],
                        "incomplete_monitors": m["incomplete_monitors"],
                        "monitors": m["monitors"],
                    }
            totals = {kind: sum(len(e[kind]) for e in ecus.values()) for kind, _ in
                      _DTC_SERVICES}
            notes.append("description is null when the code is not in the built-in generic "
                         "table (always for manufacturer codes); interpret those from the "
                         "code structure and the vehicle's documentation.")
            notes.append(_MOMENT_NOTE)
            return {"mil_on": any(m["mil_on"] for m in monitors.values()), "totals": totals,
                    "ecus": ecus, "notes": notes}

        return await self._read_op("read_dtcs", body)

    # ------------------------------------------------------------------ freeze frame

    async def read_freeze_frame(self) -> dict:
        return await self._read_op("read_freeze_frame", self._read_freeze_frame)

    async def _read_freeze_frame(self) -> dict:
        await self._ensure_vehicle()
        notes: list[str] = []
        triggers: dict[str, str] = {}
        for response in await self._request("020200"):
            if response.is_negative:
                continue
            try:
                frame_data = parse_mode02(response.data).get(0x02)
            except ValueError:
                continue
            if frame_data is not None:
                code = decode_pid(0x02, frame_data[1])["value"]
                if code:
                    triggers[response.ecu] = code
        if not triggers:
            return {"freeze_frame": False, "ecus": {},
                    "notes": ["No ECU has a freeze frame stored (frame 0)."]}
        supported = await self._bitmap_walk("02", "00")
        wanted = sorted({p for ecu in triggers for p in supported.get(ecu, set())}
                        - set(SUPPORTED_PID_BITMAPS) - {0x02})
        if len(wanted) > MAX_FREEZE_FRAME_REQUESTS:
            notes.append(f"Only the first {MAX_FREEZE_FRAME_REQUESTS} of {len(wanted)} "
                         "freeze frame PIDs were read.")
            wanted = wanted[:MAX_FREEZE_FRAME_REQUESTS]
        values: dict[str, list[dict]] = {ecu: [] for ecu in triggers}
        for pid in wanted:
            for response in await self._request(f"02{pid:02X}00"):
                if response.ecu not in triggers or response.is_negative:
                    continue
                try:
                    item = parse_mode02(response.data).get(pid)
                except ValueError:
                    continue
                if item is None:
                    continue
                decoded = decode_pid(pid, item[1])
                values[response.ecu].append(
                    {k: decoded[k] for k in ("pid", "key", "description", "value", "unit")}
                )
        notes.append("Frame 0 is the snapshot stored when the trigger code was set.")
        return {
            "freeze_frame": True,
            "ecus": {ecu: {"trigger_dtc": _dtc_entry(code), "frame": 0, "values": values[ecu]}
                     for ecu, code in sorted(triggers.items())},
            "notes": notes,
        }

    # ------------------------------------------------------------------ UDS reads

    @staticmethod
    def _uds_target(ecu_header: str, response_id: str | None,
                    request: str) -> safety.EcuTarget:
        """Validate the ECU address for a UDS request (physical diagnostic ids only)."""
        target = safety.resolve_target(ecu_header, response_id, what="ecu_header")
        safety.check_service_addressing(request, target)
        return target

    @staticmethod
    def _target_info(target: safety.EcuTarget, responses: list[EcuResponse]) -> dict:
        return {"request_header": target.header,
                "response_filter": target.response_filter or "automatic",
                "responders": sorted({r.ecu for r in responses if r.ecu})}

    async def uds_read_did(
        self, ecu_header: str, did: str | int, response_id: str | None = None,
        session: str | None = None,
    ) -> dict:
        did_hex = safety.normalize_did(did)
        session_requests = {None: None, "default": "1001", "extended": "1003"}
        key = session.strip().lower() if isinstance(session, str) else session
        if key not in session_requests:
            raise SafetyError("session must be omitted, 'default' or 'extended'.")
        session_request = session_requests[key]
        request = safety.check_request(f"22{did_hex}", self.policy)
        if session_request:
            safety.check_request(session_request, self.policy)
        target = self._uds_target(ecu_header, response_id, request)

        async def body() -> dict:
            await self._ensure_vehicle()
            notes: list[str] = []
            async with self._ecu_header(target):
                try:
                    if session_request:
                        for r in await self._request(session_request):
                            if r.is_negative:
                                notes.append(f"Session change refused by {r.ecu}: "
                                             f"{describe_nrc(r.nrc or 0)}.")
                    responses = await self._request(request)
                finally:
                    if session_request == "1003":
                        try:
                            await self._request("1001")
                        except (ObdServiceError, TransportError, ElmError):
                            log.warning("could not return to the default session", exc_info=True)
            return self._uds_did_result(target, did_hex, responses, notes)

        return await self._read_op("uds_read_did", body)

    def _uds_did_result(self, target: safety.EcuTarget, did: str,
                        responses: list[EcuResponse], notes: list[str]) -> dict:
        if not responses:
            notes.append(f"No ECU answered at header {target.header}. Check the request header "
                         "and the response_id (the +8 rule only holds for 7E0-7E7).")
        results = []
        for response in responses:
            if response.is_negative:
                info = _negative_info(response)
                if response.is_pending:
                    notes.append("The ECU said 'response pending' but no final answer arrived.")
                results.append(info)
                continue
            try:
                got_did, data = parse_read_did(response.data)
            except ValueError as exc:
                results.append({"ecu": response.ecu, "error": str(exc),
                                "payload": response.data.hex().upper()})
                continue
            if f"{got_did:04X}" != did:
                results.append({"ecu": response.ecu,
                                "error": f"mismatched answer: DID {got_did:04X} instead of "
                                         f"{did}; discarded",
                                "payload": response.data.hex().upper()})
                continue
            results.append({"ecu": response.ecu, "did": f"{got_did:04X}",
                            "data": format_did_data(data)})
        if target.is_wildcard_filter and responses:
            notes.append(f"The response id was not given, so any diagnostic id was accepted; "
                         f"the ECU answered on {', '.join(sorted({r.ecu for r in responses}))}.")
        return {**self._target_info(target, responses), "did": did, "results": results,
                "notes": notes}

    @staticmethod
    def _status_mask(status_mask: int | str) -> int:
        if isinstance(status_mask, str):
            mask = int(safety.normalize_hex(status_mask, what="status_mask"), 16)
        elif isinstance(status_mask, int) and not isinstance(status_mask, bool):
            mask = status_mask
        else:
            raise SafetyError("status_mask must be a number 0-255 or 2 hex digits.")
        if not 0 <= mask <= 0xFF:
            raise SafetyError("status_mask must be between 0x00 and 0xFF.")
        return mask

    async def uds_read_dtcs(
        self, ecu_header: str, status_mask: int | str = 0x09, response_id: str | None = None
    ) -> dict:
        mask = self._status_mask(status_mask)
        request = safety.check_request(f"1902{mask:02X}", self.policy)
        target = self._uds_target(ecu_header, response_id, request)

        async def body() -> dict:
            await self._ensure_vehicle()
            async with self._ecu_header(target):
                responses = await self._request(request)
            notes: list[str] = []
            results = []
            if not responses:
                notes.append(f"No ECU answered at header {target.header}.")
            for response in responses:
                if response.is_negative:
                    results.append(_negative_info(response))
                    continue
                try:
                    dtcs = parse_uds_dtcs(response.data)
                except ValueError as exc:
                    results.append({"ecu": response.ecu, "error": str(exc)})
                    continue
                entries = [{"dtc_hex": d["dtc_hex"], "sae_style_code": d["code"],
                            "failure_type": d["failure_type"], "status": f"{d['status']:02X}",
                            "status_flags": d["status_flags"]} for d in dtcs]
                results.append({"ecu": response.ecu, "count": len(entries), "dtcs": entries})
            return {"note": UDS_DTC_NOTE, **self._target_info(target, responses),
                    "status_mask": f"{mask:02X}", "results": results, "notes": notes}

        return await self._read_op("uds_read_dtcs", body)

    # ------------------------------------------------------------------ explain faults

    async def explain_module_faults(
        self, profile: str, ecu_header: str | None = None, response_id: str | None = None,
        status_mask: int | str = 0x09,
    ) -> dict:
        """Read one module's identification and fault records (UDS 22 / 19 02) and
        interpret each code offline for ``profile``. An unrecognised profile still reads
        the module when ``ecu_header`` is given; every code is then ``unknown``."""
        profile_id = profile.strip().lower() if isinstance(profile, str) else ""
        prof = fault_defs.PROFILES.get(profile_id)
        known = ", ".join(sorted(fault_defs.PROFILES))
        if prof is None and not ecu_header:
            raise SafetyError(f"Unknown profile {profile!r}. Known profiles: {known}. To read "
                              "a module without a profile, also give ecu_header.")
        mask = self._status_mask(status_mask)
        request = safety.check_request(f"1902{mask:02X}", self.policy)
        header = prof.ecu_header if prof is not None and ecu_header is None else ecu_header
        resp_id = response_id
        if resp_id is None and prof is not None and \
                str(header).replace(" ", "").upper().removeprefix("0X") == prof.ecu_header:
            resp_id = prof.response_id  # same module as the profile: keep its reply id
        target = self._uds_target(header, resp_id, request)
        id_requests: dict[str, tuple[str, str]] = {}
        for name, did in (prof.identifiers if prof else {}).items():
            did_hex = safety.normalize_did(did)
            id_requests[name] = (did_hex, safety.check_request(f"22{did_hex}", self.policy))
        code_format = prof.code_format if prof else fault_defs.CODE_FORMAT_ISO14229_3BYTE
        dictionary = self.fault_dictionary
        # An unrecognised profile never consults the dictionary, even if a source happens
        # to be filed under the same id.
        lookup_id = profile_id if prof is not None else None

        async def body() -> dict:
            await self._ensure_vehicle()
            async with self._ecu_header(target):
                read, missing = await self._read_identifiers(id_requests)
                responses = await self._request(request)
            fault_read, availability, records = self._fault_read(target, responses)
            identifiers = {name: item["value"] for name, item in read.items()}
            faults = []
            for rec in records:
                entry = fault_defs.fault_record(rec["dtc_hex"], rec["status"], availability,
                                                prof)
                entry["interpretation"] = fault_defs.interpret(
                    rec["dtc_hex"], code_format, lookup_id, identifiers, dictionary)
                faults.append(entry)
            coverage = fault_defs.definition_coverage(
                (f["interpretation"] for f in faults), dictionary, lookup_id, code_format)
            notes = list(prof.notes) if prof else [
                (f"Profile {profile!r} is not recognised, so no definitions were applied "
                 f"(known profiles: {known}).")]
            if len({r.ecu for r in responses}) > 1:
                notes.append(f"Several ECUs answered ({', '.join(sorted({r.ecu for r in responses}))}"
                             f"); only {responses[0].ecu} is reported. Give response_id to "
                             "choose one.")
            if missing:
                notes.append("Identification is incomplete (" + ", ".join(
                    m["name"] for m in missing) + "): faults are still listed, but a source "
                    "that requires a missing identifier can only give a candidate match.")
            if fault_read["status"] != "ok":
                outcome = f"read_{fault_read['status']}"
            elif not faults:
                outcome = "no_faults"
            elif coverage["unknown"]:
                outcome = "faults_with_unknown_codes"
            else:
                outcome = "faults_interpreted"
            return {
                "note": EXPLAIN_NOTE, "outcome": outcome,
                "profile": (prof.describe() | {"recognized": True}) if prof
                else {"id": profile, "recognized": False},
                **self._target_info(target, responses), "status_mask": f"{mask:02X}",
                "coverage": {
                    "module_read": {"identification": {"read": read, "missing": missing},
                                    "faults": fault_read},
                    "definitions": coverage,
                },
                "faults": faults, "notes": notes,
            }

        return await self._read_op("explain_module_faults", body)

    async def _read_identifiers(
        self, requests: Mapping[str, tuple[str, str]],
    ) -> tuple[dict[str, dict], list[dict]]:
        """Read each identification DID; a refused or empty one is missing, not an error."""
        read: dict[str, dict] = {}
        missing: list[dict] = []
        for name, (did, request) in requests.items():
            responses = await self._request(request)
            reason = None
            if not responses:
                reason = "no answer"
            elif responses[0].is_negative:
                reason = describe_nrc(responses[0].nrc or 0)
            else:
                try:
                    got, data = parse_read_did(responses[0].data)
                except ValueError as exc:
                    reason = str(exc)
                else:
                    shown = format_did_data(data)
                    value = shown["ascii"] or (shown["hex"] if data else None)
                    if f"{got:04X}" != did:
                        reason = f"mismatched answer (DID {got:04X})"
                    elif not value:
                        reason = "empty value"
                    else:
                        read[name] = {"did": did, "value": value}
            if reason is not None:
                missing.append({"name": name, "did": did, "reason": reason})
        return read, missing

    @staticmethod
    def _fault_read(target: safety.EcuTarget,
                    responses: list[EcuResponse]) -> tuple[dict, int, list[dict]]:
        """Classify the 19 02 answer: ok, unsupported (the module refuses the service or
        sub-function) or failed (no answer, other refusal, unparsable)."""
        if not responses:
            return ({"status": "failed",
                     "detail": f"No ECU answered at header {target.header}."}, 0, [])
        response = responses[0]
        if response.is_negative:
            info = _negative_info(response)
            status = "unsupported" if response.nrc in _UNSUPPORTED_NRCS else "failed"
            detail = f"Negative response: {info['nrc_description']}."
            if response.is_pending:
                detail = "The ECU said 'response pending' but no final answer arrived."
            return {"status": status, "detail": detail}, 0, []
        try:
            availability, records = parse_uds_dtc_report(response.data)
        except ValueError as exc:
            return {"status": "failed", "detail": str(exc)}, 0, []
        return ({"status": "ok", "count": len(records),
                 "status_availability_mask": f"{availability:02X}"}, availability, records)

    # ------------------------------------------------------------------ clear codes

    async def _engine_rpm(self) -> float | None:
        values = await self._read_pid(PIDS[0x0C])
        numbers = [v["value"] for v in values if _is_number(v["value"])]
        return max(numbers) if numbers else None

    async def clear_dtcs(self, confirm_token: str | None = None) -> dict:
        safety.check_clear_request(self.policy)
        if confirm_token is None or (isinstance(confirm_token, str) and not
                                     confirm_token.strip()):
            return await self._read_op("clear_dtcs.prepare", self._clear_prepare)
        async with self._operation("clear_dtcs.execute"):
            snapshot = self._tokens.consume(confirm_token)
            try:
                return await self._clear_execute(snapshot)
            except TransportNotConnected as exc:
                await self._drop_link()
                raise ObdServiceError(
                    f"The adapter link was lost during the clear ({exc}). Whether the codes "
                    "were cleared is unknown: reconnect and read the codes again before "
                    "doing anything else."
                ) from exc

    async def _clear_refuse_if_running(self) -> float | None:
        rpm = await self._engine_rpm()
        if rpm is not None and rpm > 0:
            raise ObdServiceError(
                f"Refused: the engine is running ({rpm:.0f} rpm). Switch the engine off and "
                "leave the ignition ON, then call obd_clear_dtcs again."
            )
        return rpm

    async def _clear_prepare(self) -> dict:
        await self._ensure_vehicle()
        rpm = await self._clear_refuse_if_running()
        monitors = await self._monitor_status()
        codes, notes = await self._read_codes()
        has_freeze_frame = False
        for response in await self._request("020200"):
            try:
                item = parse_mode02(response.data).get(0x02) if not response.is_negative else None
            except ValueError:
                item = None
            if item and decode_pid(0x02, item[1])["value"]:
                has_freeze_frame = True
        stored, pending = _codes_of(codes, "stored"), _codes_of(codes, "pending")
        permanent = _codes_of(codes, "permanent")
        snapshot = {"stored": stored, "pending": pending}
        token = self._tokens.issue(snapshot)
        if rpm is None:
            notes.append("Engine speed could not be read; make sure the engine is OFF.")
        return {
            "step": 1,
            "confirm_token": token,
            "expires_in_s": int(self._tokens.lifetime),
            "will_clear": {"stored": stored, "pending": pending},
            "freeze_frame_present": has_freeze_frame,
            "permanent_codes_remain": permanent,
            "mil_on": any(m["mil_on"] for m in monitors.values()),
            "what_is_lost": [
                ("All stored and pending codes listed above, on every ECU that accepts the "
                 "request (service 04 is sent to all emissions ECUs at once)."),
                "The freeze frame data (the snapshot of conditions when a code was set).",
                ("All readiness monitors are reset to incomplete. The car can fail an "
                 "emissions/inspection test until enough drive cycles complete them again."),
                ("Other diagnostic data the ECUs keep since the last clear (for example "
                 "distance and time since codes cleared)."),
            ],
            "what_is_not_lost": [
                ("Permanent codes stay until the ECU itself sees the fault fixed over later "
                 "drive cycles."),
                "Clearing does not fix any fault; a real fault will set the code again.",
            ],
            "how_to_confirm": "Only after the user has explicitly agreed: call "
                              "obd_clear_dtcs again with confirm_token set to this token "
                              f"within {int(self._tokens.lifetime)} seconds.",
            "notes": notes,
        }

    async def _clear_execute(self, snapshot: dict) -> dict:
        if not self.is_connected or not self._detected:
            raise ObdServiceError(
                "The adapter is not connected to the vehicle any more. Start again with "
                "obd_clear_dtcs without a token."
            )
        assert self._session is not None
        if (self._needs_reinit or self._resync_on_init or self._session.resync_pending
                or self._session.header is not None):
            # Nothing is sent: the adapter state is not known to be clean (a previous
            # command timed out, the adapter reset, or a custom header is still set).
            raise ObdServiceError(
                "Refused: the adapter needs to be re-initialised first (an earlier command "
                "failed or left a custom header set), so the clear was not sent. Call "
                "obd_status, then start the clear flow again with obd_clear_dtcs without a "
                "token."
            )
        await self._clear_refuse_if_running()
        codes, _ = await self._read_codes()
        now = {"stored": _codes_of(codes, "stored"), "pending": _codes_of(codes, "pending")}
        if now != snapshot:
            raise ObdServiceError(
                "Refused: the codes changed since step one, so the confirmation no longer "
                "matches. Call obd_clear_dtcs without a token to review the new list."
            )
        acknowledged, refused = await self._send_clear()
        notes: list[str] = []
        after: dict[str, Any] | None
        try:
            after_codes, after_notes = await self._read_codes()
            notes += after_notes
            after = {kind: _codes_of(after_codes, kind) for kind, _ in _DTC_SERVICES}
        except (ObdServiceError, ElmError, TransportTimeout) as exc:
            after = None
            notes.append(f"Could not re-read the codes after clearing: {exc}")
        if after is not None and after["permanent"]:
            notes.append("Permanent codes remain by design until the ECU confirms the repair.")
        notes.append("Readiness monitors are now incomplete; normal driving completes them.")
        return {
            "step": 2,
            "cleared": bool(acknowledged),
            "acknowledged_by": acknowledged,
            "refused_by": refused,
            "before": snapshot,
            "after": after,
            "notes": notes,
        }

    async def _send_clear(self) -> tuple[list[str], list[dict]]:
        """Send service 04 exactly once. Never retried (see the module docstring)."""
        assert self._session is not None
        request = safety.check_clear_request(self.policy)
        log.warning("sending service 04 (clear DTCs)")
        unknown = ("Whether the codes were cleared is unknown: read the codes again with "
                   "obd_read_dtcs before doing anything else.")
        try:
            # Never interrupt the clear: an interrupting byte reaching an idle adapter could
            # be misread, and an empty line would repeat 04. Wait passively instead.
            responses = await self._session.request(
                request, timeout=self.clear_timeout_s, interrupt_on_timeout=False,
                grace_s=self.clear_grace_s)
        except TransportTimeout as exc:
            self._needs_reinit = True
            self._resync_on_init = True
            raise ObdServiceError(
                f"The clear request got no answer within "
                f"{self.clear_timeout_s + self.clear_grace_s:.0f} s; outcome unknown, re-read "
                f"the codes. Nothing was sent to interrupt it; the adapter will be "
                f"resynchronised and re-initialised on the next call. {unknown}") from exc
        except ElmNoData as exc:
            raise ObdServiceError(f"No ECU acknowledged the clear request. {unknown}") from exc
        except ElmError as exc:
            if isinstance(exc, ElmAdapterReset):
                self._mark_adapter_reset()
            raise ObdServiceError(f"The adapter reported an error: {exc}. {unknown}") from exc
        acknowledged = [r.ecu for r in _by_ecu(responses) if r.data[:1] == b"\x44"]
        refused = [_negative_info(r) for r in _by_ecu(responses) if r.is_negative]
        return acknowledged, refused

    # ------------------------------------------------------------------ raw

    async def send_raw(
        self, command: str, header: str | None = None, timeout_s: float | None = None
    ) -> dict:
        cmd = safety.check_raw_command(command, self.policy)
        if isinstance(header, str) and not header.strip():
            header = None  # an empty header means the default functional addressing
        if header is not None and cmd.kind == "at":
            raise SafetyError("header only applies to hex requests, not to AT/ST commands.")
        target = safety.resolve_target(header) if header is not None else None
        if cmd.kind == "obd":
            safety.check_service_addressing(cmd.text, target)
        if timeout_s is not None and not 0.1 <= float(timeout_s) <= 30.0:
            raise ObdServiceError("timeout_s must be between 0.1 and 30 seconds.")
        timeout = float(timeout_s) if timeout_s is not None else None

        async def body() -> dict:
            assert self._session is not None
            if cmd.kind == "at":
                lines = await self._session.command(cmd.text, timeout)
                return {"command": cmd.text, "kind": "adapter", "lines": lines}
            await self._ensure_vehicle()
            if target:
                async with self._ecu_header(target):
                    result = await self._raw_request(cmd.text, timeout)
            else:
                result = await self._raw_request(cmd.text, timeout)
            return {"command": cmd.text, "kind": "vehicle",
                    "header": target.header if target else "functional",
                    **({"response_filter": target.response_filter or "automatic"}
                       if target else {}),
                    **result}

        return await self._read_op("send_raw", body)

    async def _raw_request(self, request: str, timeout: float | None) -> dict:
        self._capture = []
        try:
            responses = _by_ecu(await self._send(request, timeout))
        except ElmError as exc:
            return {"error": str(exc), "adapter_lines": exc.lines}
        finally:
            raw_lines = [line.strip() for text in self._capture
                         for line in re.split(r"[\r\n]+", text.replace(">", ""))
                         if line.strip()]
            self._capture = None
        out = []
        for response in responses:
            item: dict[str, Any] = {"ecu": response.ecu, "payload": response.data.hex().upper()}
            if response.is_negative:
                item.update(_negative_info(response))
            out.append(item)
        return {"responses": out, "raw_lines": raw_lines}
