"""Byte transports to an ELM327/STN-compatible adapter.

`Transport` is the abstract byte pipe used by :mod:`obdlink_cx_mcp.elm`.
`BleTransport` talks to an OBDLink CX over Bluetooth LE using bleak.

bleak is imported lazily (inside :func:`_import_bleak`) so this module imports on
machines without a Bluetooth stack, and tests can replace bleak with a fake by
monkeypatching ``_import_bleak``.

Logging: everything goes to ``logging.getLogger("obdlink_cx_mcp.transport")``.
Every TX/RX chunk is logged at DEBUG as hex plus a printable rendering. This module
never prints and never configures logging (stdout belongs to the MCP stdio channel).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from types import ModuleType
from typing import Any

log = logging.getLogger("obdlink_cx_mcp.transport")

CX_SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
CX_NOTIFY_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
CX_WRITE_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"

# ATT write payload = MTU - 3. The CX supports an MTU of up to 247 (payload 244) and
# does NOT support queued ("long") writes, so a chunk must never exceed one ATT PDU.
_MIN_CHUNK = 20  # payload for the BLE minimum MTU of 23
_MAX_CHUNK = 244  # payload for the CX's maximum MTU of 247

# bleak applies BleakClient(timeout=T) itself. When the target is an address string it
# may first scan for up to T to find the device, then spend up to T connecting and
# resolving services: worst case about 2 * T. The outer guard below only exists so a
# backend that never returns cannot hang us forever, so it is comfortably longer than
# that worst case: 2 * T + 15 s (75 s with the default T = 30 s).
_CONNECT_GUARD_MARGIN_S = 15.0
_ABANDON_DISCONNECT_TIMEOUT_S = 5.0  # best-effort disconnect after a failed open

HINT_POWER = "Make sure the adapter is plugged in and the ignition is ON (or the engine running)."
HINT_BONDING = (
    "Pairing only works during the first 5 minutes after the adapter powers on: unplug the "
    "adapter, plug it back in, and connect again within 5 minutes. If macOS shows a pairing "
    "prompt, accept it (legacy PIN, if asked: 123456). If it was paired before and keeps "
    "failing, remove it under System Settings > Bluetooth and retry."
)
HINT_OTHER_APPS = (
    "Close other apps that may hold the Bluetooth link to the adapter (OBDLink app, "
    "BimmerCode, Car Scanner, phone apps nearby); the adapter accepts one connection at a time "
    "and stops advertising while connected."
)
HINT_STALE_CONNECTION = (
    "A previous failed attempt or another app may still hold the connection to the adapter: "
    "quit that app, or turn the Mac's Bluetooth off and on, then retry."
)
HINT_PERMISSION = (
    "Grant Bluetooth permission to the app running this server (Terminal, iTerm, VS Code, "
    "Claude Desktop...) in macOS System Settings > Privacy & Security > Bluetooth, make sure "
    "Bluetooth is turned on, then restart that app."
)


def _hints(*hints: str) -> str:
    return "\n".join(f"- {h}" for h in hints)


class TransportError(Exception):
    """Any failure of the byte transport. The message is meant for a human."""


class TransportTimeout(TransportError):
    """No inbound bytes arrived within the requested time."""


class TransportNotConnected(TransportError):
    """The transport is closed or the link was lost."""


@dataclass(frozen=True)
class AdapterAdvert:
    """One adapter candidate seen while scanning."""

    address: str  # on macOS this is a CoreBluetooth UUID, not a MAC
    name: str | None
    rssi: int | None
    advertises_cx_service: bool


class Transport(ABC):
    """Bidirectional byte pipe to an ELM327-style adapter."""

    name: str

    @abstractmethod
    async def open(self) -> None:
        """Establish the link. Raises TransportError with an actionable message."""

    @abstractmethod
    async def close(self) -> None:
        """Release the link. Idempotent, never raises for an already closed transport."""

    @property
    @abstractmethod
    def is_open(self) -> bool:
        """True while the link is usable."""

    @abstractmethod
    async def write(self, data: bytes) -> None:
        """Send bytes to the adapter, chunking as the link requires."""

    @abstractmethod
    async def read_chunk(self, timeout: float) -> bytes:
        """Return the next inbound bytes (at least one). Raises TransportTimeout."""

    @abstractmethod
    def drain(self) -> None:
        """Discard any buffered inbound bytes."""


def hexdump(data: bytes) -> str:
    """Render bytes as ``hex |printable|`` for debug logs."""
    text = "".join(chr(b) if 32 <= b < 127 else "." for b in data)
    return f"{data.hex(' ')} |{text}|"


def _import_bleak() -> ModuleType:
    """Import bleak on demand. Tests monkeypatch this to inject a fake module."""
    try:
        import bleak
    except ImportError as exc:  # pragma: no cover - bleak is a declared dependency
        raise TransportError(f"The 'bleak' package is required for Bluetooth: {exc}") from exc
    return bleak


def _describe_bleak_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _is_unavailable_error(exc: BaseException) -> bool:
    """True for bleak's BleakBluetoothNotAvailableError (radio off / permission denied)."""
    return type(exc).__name__ == "BleakBluetoothNotAvailableError"


class BleTransport(Transport):
    """OBDLink CX over Bluetooth LE (custom UART service FFF0, notify FFF1, write FFF2).

    If ``address`` is None, :meth:`open` scans and picks the best candidate: devices that
    advertise the CX service or whose name contains ``name_hint`` (case-insensitive),
    strongest RSSI first.
    """

    def __init__(
        self,
        address: str | None = None,
        *,
        name_hint: str = "OBDLink",
        scan_timeout: float = 10.0,
        connect_timeout: float = 30.0,
        service_uuid: str = CX_SERVICE_UUID,
        notify_uuid: str = CX_NOTIFY_UUID,
        write_uuid: str = CX_WRITE_UUID,
    ) -> None:
        self.address = address
        self.name_hint = name_hint
        self.scan_timeout = scan_timeout
        self.connect_timeout = connect_timeout
        self.service_uuid = service_uuid.lower()
        self.notify_uuid = notify_uuid.lower()
        self.write_uuid = write_uuid.lower()
        self.name = f"ble:{address}" if address else "ble:(not connected)"

        self._client: Any = None
        self._write_char: Any = None
        self._connected = False
        self._closing = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self._inbound = bytearray()
        self._data_event = asyncio.Event()
        self._write_lock = asyncio.Lock()

    # ------------------------------------------------------------------ discovery

    @staticmethod
    async def discover(
        timeout: float = 8.0,
        name_hint: str = "OBDLink",
        *,
        include_all: bool = False,
        service_uuid: str = CX_SERVICE_UUID,
    ) -> list[AdapterAdvert]:
        """Scan for adapters, strongest signal first.

        By default only candidates are returned (advertise the CX service or the name
        contains ``name_hint``). ``include_all=True`` returns every device seen, which helps
        when the adapter's advertised name is not what we expect.
        """
        found = await BleTransport._scan(timeout, name_hint, service_uuid, include_all)
        return [advert for advert, _device in found]

    @staticmethod
    async def _scan(
        timeout: float, name_hint: str, service_uuid: str, include_all: bool
    ) -> list[tuple[AdapterAdvert, Any]]:
        bleak = _import_bleak()
        log.info("scanning for BLE devices for %.1fs (name hint %r)", timeout, name_hint)
        try:
            seen = await bleak.BleakScanner.discover(timeout=timeout, return_adv=True)
        except Exception as exc:
            raise TransportError(
                f"Bluetooth scan failed ({_describe_bleak_error(exc)}).\n"
                + _hints(HINT_PERMISSION)
            ) from exc

        service_uuid = service_uuid.lower()
        hint = name_hint.lower()
        results: list[tuple[AdapterAdvert, Any]] = []
        for device, adv in seen.values():
            name = getattr(adv, "local_name", None) or getattr(device, "name", None)
            uuids = [u.lower() for u in (getattr(adv, "service_uuids", None) or [])]
            advert = AdapterAdvert(
                address=device.address,
                name=name,
                rssi=getattr(adv, "rssi", None),
                advertises_cx_service=service_uuid in uuids,
            )
            is_candidate = advert.advertises_cx_service or (
                bool(hint) and name is not None and hint in name.lower()
            )
            log.debug(
                "seen %s name=%r rssi=%s services=%s candidate=%s",
                advert.address, name, advert.rssi, uuids, is_candidate,
            )
            if is_candidate or include_all:
                results.append((advert, device))
        results.sort(key=lambda item: item[0].rssi if item[0].rssi is not None else -999,
                     reverse=True)
        log.info("scan done: %d device(s) seen, %d returned", len(seen), len(results))
        return results

    # ------------------------------------------------------------------ lifecycle

    @property
    def is_open(self) -> bool:
        return self._client is not None and self._connected

    async def open(self) -> None:
        """Scan (if needed), connect, subscribe to notifications (triggers OS pairing)."""
        if self.is_open:
            return
        bleak = _import_bleak()
        self._loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        self._closing = False
        self._inbound.clear()
        self._data_event = asyncio.Event()

        target: Any = self.address
        display_name = self.address
        if target is None:
            target, display_name = await self._pick_adapter()

        log.info("connecting to %s (timeout %.0fs)", display_name, self.connect_timeout)
        client = bleak.BleakClient(
            target,
            disconnected_callback=self._on_disconnect,
            services=[self.service_uuid],
            timeout=self.connect_timeout,
        )
        try:
            try:
                # bleak enforces connect_timeout itself; see _CONNECT_GUARD_MARGIN_S.
                await asyncio.wait_for(
                    client.connect(), 2 * self.connect_timeout + _CONNECT_GUARD_MARGIN_S)
            except Exception as exc:
                raise TransportError(self._connect_failure_message(exc)) from exc
            self._client = client
            self._connected = True
            await self._setup_gatt(client)
        except BaseException:
            # Any failure or cancellation once the client exists: never leave a half-open
            # CoreBluetooth connection behind holding the adapter.
            await self._abandon(client)
            raise

        address = getattr(client, "address", None) or self.address
        try:
            device_name = client.name
        except Exception:  # noqa: BLE001 - cosmetic only; backends raise different errors
            device_name = None
        self.name = f"ble:{device_name or 'OBDLink'} ({address})"
        log.info("connected: %s, write chunk size %d bytes", self.name, self._chunk_size())

    async def _pick_adapter(self) -> tuple[Any, str]:
        found = await self._scan(self.scan_timeout, self.name_hint, self.service_uuid, False)
        if not found:
            raise TransportError(
                f"No OBDLink adapter found after scanning {self.scan_timeout:.0f}s "
                f"(looked for service FFF0 or a name containing {self.name_hint!r}).\n"
                + _hints(HINT_POWER, HINT_OTHER_APPS, HINT_STALE_CONNECTION, HINT_PERMISSION,
                         "Run the scan tool with all devices listed to see what is nearby, "
                         "then pass the address explicitly (OBDCX_ADDRESS).")
            )
        best, device = found[0]
        if len(found) > 1:
            log.warning(
                "%d candidate adapters found, using the strongest signal %s (%r, rssi %s); "
                "others: %s",
                len(found), best.address, best.name, best.rssi,
                ", ".join(f"{a.address} ({a.name!r}, rssi {a.rssi})" for a, _ in found[1:]),
            )
        self.address = best.address
        return device, f"{best.name or '?'} ({best.address})"

    async def _setup_gatt(self, client: Any) -> None:
        services = client.services
        service = services.get_service(self.service_uuid)
        if service is None:
            available = ", ".join(sorted(str(s.uuid) for s in services)) or "none"
            raise TransportError(
                f"Connected, but the device has no OBDLink CX UART service {self.service_uuid} "
                f"(services found: {available}). Is this really an OBDLink CX?"
            )
        notify_char = service.get_characteristic(self.notify_uuid)
        write_char = service.get_characteristic(self.write_uuid)
        if notify_char is None or write_char is None:
            available = ", ".join(str(c.uuid) for c in service.characteristics) or "none"
            raise TransportError(
                f"The CX service is missing its notify ({self.notify_uuid}) or write "
                f"({self.write_uuid}) characteristic (found: {available})."
            )
        self._write_char = write_char
        log.debug(
            "notify char %s props=%s; write char %s props=%s",
            notify_char.uuid, getattr(notify_char, "properties", "?"),
            write_char.uuid, getattr(write_char, "properties", "?"),
        )
        try:
            log.debug("negotiated ATT MTU %s", client.mtu_size)
        except Exception as exc:  # noqa: BLE001 - diagnostic only; not every backend has it
            log.debug("ATT MTU not available: %s", _describe_bleak_error(exc))

        # Subscribing is the first access to an encrypted characteristic, so on macOS
        # this is where the OS pairing prompt appears and where bonding failures surface.
        log.info("subscribing to notifications (may trigger the macOS pairing prompt)")
        try:
            await asyncio.wait_for(
                client.start_notify(notify_char, self._on_notify), self.connect_timeout
            )
        except Exception as exc:
            raise TransportError(
                "Connected, but subscribing to adapter notifications failed "
                f"({_describe_bleak_error(exc)}). This usually means pairing/encryption "
                "failed.\n" + _hints(HINT_BONDING, HINT_OTHER_APPS, HINT_PERMISSION)
            ) from exc

    async def _abandon(self, client: Any) -> None:
        """Best effort: reset our state and disconnect ``client``; never raises."""
        subscribed = self._client is client and self._connected
        self._client = None
        self._closing = True
        self._connected = False
        self._write_char = None
        self._data_event.set()
        if subscribed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.stop_notify(self.notify_uuid),
                                       _ABANDON_DISCONNECT_TIMEOUT_S)
        try:
            await asyncio.wait_for(client.disconnect(), _ABANDON_DISCONNECT_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            log.debug("disconnect after failed open failed (ignored): %s",
                      _describe_bleak_error(exc))

    def _connect_failure_message(self, exc: BaseException) -> str:
        detail = _describe_bleak_error(exc)
        if _is_unavailable_error(exc):
            return f"Bluetooth is not available ({detail}).\n" + _hints(HINT_PERMISSION)
        if type(exc).__name__ == "BleakDeviceNotFoundError":
            return (
                f"Adapter {self.address} was not found ({detail}).\n"
                + _hints(HINT_STALE_CONNECTION,
                         "On macOS the address is a per-Mac UUID, so an address from another "
                         "Mac does not work: run the scan on this Mac.",
                         HINT_POWER, HINT_OTHER_APPS, HINT_PERMISSION)
            )
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return (
                f"Timed out after {self.connect_timeout:.0f}s connecting to the adapter.\n"
                + _hints(HINT_POWER, HINT_OTHER_APPS, HINT_BONDING)
            )
        return f"Could not connect to the adapter ({detail}).\n" + _hints(
            HINT_POWER, HINT_OTHER_APPS, HINT_BONDING, HINT_PERMISSION
        )

    async def close(self) -> None:
        """Unsubscribe and disconnect. Safe to call repeatedly."""
        if self._client is None:
            return
        log.info("closing %s", self.name)
        await self._teardown()

    async def _teardown(self) -> None:
        client, self._client = self._client, None
        self._closing = True
        was_connected, self._connected = self._connected, False
        self._write_char = None
        self._data_event.set()  # wake readers so they fail fast
        if client is None:
            return
        if was_connected:
            try:
                await client.stop_notify(self.notify_uuid)
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                log.debug("stop_notify failed (ignored): %s", _describe_bleak_error(exc))
        try:
            await client.disconnect()
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            log.debug("disconnect failed (ignored): %s", _describe_bleak_error(exc))

    # ------------------------------------------------------------------ callbacks

    def _on_disconnect(self, _client: Any) -> None:
        if self._closing:
            log.debug("disconnected (requested)")
        else:
            log.warning(
                "adapter disconnected unexpectedly (out of range, unplugged, "
                "ignition off or taken over by another app)"
            )
        self._connected = False
        self._call_in_loop(self._data_event.set)

    def _on_notify(self, _char: Any, data: bytearray) -> None:
        chunk = bytes(data)
        log.debug("RX %d: %s", len(chunk), hexdump(chunk))
        self._call_in_loop(self._append_inbound, chunk)

    def _append_inbound(self, chunk: bytes) -> None:
        self._inbound.extend(chunk)
        self._data_event.set()

    def _call_in_loop(self, func: Any, *args: Any) -> None:
        """bleak delivers callbacks on the event loop; stay safe if one ever is not."""
        if self._loop is None or threading.get_ident() == self._loop_thread:
            func(*args)
        else:
            self._loop.call_soon_threadsafe(func, *args)

    # ------------------------------------------------------------------ I/O

    def _chunk_size(self) -> int:
        # max_write_without_response_size is MTU - 3 on every backend; read it on each
        # write because CoreBluetooth may report 20 until the MTU exchange finishes.
        try:
            size = int(self._write_char.max_write_without_response_size)
        except (AttributeError, TypeError, ValueError):
            size = _MIN_CHUNK
        return max(_MIN_CHUNK, min(size, _MAX_CHUNK))

    async def write(self, data: bytes) -> None:
        """Write ``data`` in MTU-sized chunks, each with response and awaited in order."""
        async with self._write_lock:
            if not self.is_open:
                raise TransportNotConnected("Not connected to the adapter.")
            size = self._chunk_size()
            for start in range(0, len(data), size):
                chunk = bytes(data[start:start + size])
                log.debug("TX %d: %s", len(chunk), hexdump(chunk))
                try:
                    await self._client.write_gatt_char(self._write_char, chunk, response=True)
                except Exception as exc:
                    if not self._connected:
                        raise TransportNotConnected(
                            "The adapter disconnected during a write."
                        ) from exc
                    raise TransportError(
                        f"Writing to the adapter failed ({_describe_bleak_error(exc)}).\n"
                        + _hints(HINT_BONDING, HINT_OTHER_APPS)
                    ) from exc

    async def read_chunk(self, timeout: float) -> bytes:
        """Return all buffered notification bytes, waiting up to ``timeout`` for some."""
        if not self._inbound:
            if not self.is_open:
                raise TransportNotConnected("Not connected to the adapter.")
            self._data_event.clear()
            try:
                await asyncio.wait_for(self._data_event.wait(), timeout)
            except TimeoutError:
                raise TransportTimeout(f"No data from the adapter within {timeout:.1f}s.") from None
            if not self._inbound:
                raise TransportNotConnected("The adapter disconnected.")
        chunk = bytes(self._inbound)
        self._inbound.clear()
        return chunk

    def drain(self) -> None:
        if self._inbound:
            log.debug("drained %d stale byte(s): %s", len(self._inbound), hexdump(self._inbound))
        self._inbound.clear()
        self._data_event.clear()
