"""BleTransport against a fake bleak module (no Bluetooth stack needed)."""

import asyncio
import logging
import subprocess
import sys
import types
from pathlib import Path

import pytest

from obdlink_cx_mcp import transport as transport_mod
from obdlink_cx_mcp.elm import ElmSession
from obdlink_cx_mcp.sim import SimTransport
from obdlink_cx_mcp.transport import (
    CX_NOTIFY_UUID,
    CX_SERVICE_UUID,
    CX_WRITE_UUID,
    AdapterAdvert,
    BleTransport,
    TransportError,
    TransportNotConnected,
    TransportTimeout,
)

# ---------------------------------------------------------------- fake bleak


class BleakDeviceNotFoundError(Exception):
    pass


class BleakBluetoothNotAvailableError(Exception):
    pass


class FakeChar:
    def __init__(self, uuid, properties, max_write=20):
        self.uuid = uuid
        self.properties = properties
        self.max_write_without_response_size = max_write


class FakeService:
    def __init__(self, uuid, characteristics):
        self.uuid = uuid
        self.characteristics = characteristics

    def get_characteristic(self, uuid):
        return next((c for c in self.characteristics if c.uuid == uuid), None)


class FakeServices:
    def __init__(self, services):
        self._services = services

    def get_service(self, uuid):
        return next((s for s in self._services if s.uuid == uuid), None)

    def __iter__(self):
        return iter(self._services)


class FakeDevice:
    def __init__(self, address, name):
        self.address = address
        self.name = name


class FakeAdv:
    def __init__(self, local_name, rssi, service_uuids=()):
        self.local_name = local_name
        self.rssi = rssi
        self.service_uuids = list(service_uuids)


class Bench:
    """Controls the fake bleak and records what BleTransport did with it."""

    def __init__(self):
        self.max_write = 20
        self.seen = {}
        self.clients = []
        self.connect_error = None
        self.connect_hang = False
        self.notify_error = None
        self.services = None  # None = a proper CX service
        self.on_write = None  # async callable(client, data)
        self.write_delay = 0.0
        self.in_flight = 0
        self.max_in_flight = 0
        self.module = types.SimpleNamespace(BleakClient=self._client_factory,
                                            BleakScanner=self._scanner())

    def _scanner(self):
        bench = self

        class FakeScanner:
            @staticmethod
            async def discover(timeout, return_adv):
                assert return_adv is True
                return dict(bench.seen)

        return FakeScanner

    def _client_factory(self, target, disconnected_callback=None, services=None, timeout=30):
        client = FakeClient(self, target, disconnected_callback, services, timeout)
        self.clients.append(client)
        return client

    def add_device(self, address, name, rssi, service_uuids=()):
        self.seen[address] = (FakeDevice(address, name), FakeAdv(name, rssi, service_uuids))


class FakeClient:
    def __init__(self, bench, target, disconnected_callback, services, timeout):
        self.bench = bench
        self.target = target
        self.disconnected_callback = disconnected_callback
        self.service_filter = services
        self.timeout = timeout
        self.is_connected = False
        self.notify_callback = None
        self.notify_char = None
        self.writes = []
        self.calls = []
        self.write_char = FakeChar(CX_WRITE_UUID, ["write", "write-without-response"],
                                   bench.max_write)
        self.services = bench.services or FakeServices([
            FakeService("00001800-0000-1000-8000-00805f9b34fb", []),
            FakeService(CX_SERVICE_UUID, [FakeChar(CX_NOTIFY_UUID, ["notify"]),
                                          self.write_char]),
        ])

    @property
    def address(self):
        return getattr(self.target, "address", self.target)

    @property
    def name(self):
        return "OBDLink CX"

    @property
    def mtu_size(self):
        return self.bench.max_write + 3

    async def connect(self):
        self.calls.append("connect")
        if self.bench.connect_hang:
            await asyncio.Event().wait()
        if self.bench.connect_error:
            raise self.bench.connect_error
        self.is_connected = True

    async def start_notify(self, char, callback):
        self.calls.append("start_notify")
        if self.bench.notify_error:
            raise self.bench.notify_error
        self.notify_char, self.notify_callback = char, callback

    async def stop_notify(self, char):
        self.calls.append("stop_notify")

    async def disconnect(self):
        self.calls.append("disconnect")
        if self.is_connected:
            self.is_connected = False
            if self.disconnected_callback:
                self.disconnected_callback(self)

    async def write_gatt_char(self, char, data, response=None):
        bench = self.bench
        bench.in_flight += 1
        bench.max_in_flight = max(bench.max_in_flight, bench.in_flight)
        try:
            if bench.write_delay:
                await asyncio.sleep(bench.write_delay)
            self.writes.append((char, bytes(data), response))
            if bench.on_write:
                await bench.on_write(self, bytes(data))
        finally:
            bench.in_flight -= 1

    # test helpers
    def notify(self, data):
        self.notify_callback(self.notify_char, bytearray(data))

    def drop_link(self):
        self.is_connected = False
        self.disconnected_callback(self)


@pytest.fixture
def bench(monkeypatch):
    b = Bench()
    monkeypatch.setattr(transport_mod, "_import_bleak", lambda: b.module)
    return b


async def open_transport(bench, address="ABCD-UUID", **kwargs):
    if address and address not in bench.seen:
        bench.add_device(address, "OBDLink CX", -60)
    t = BleTransport(address, **kwargs)
    await t.open()
    return t, bench.clients[-1]


# ---------------------------------------------------------------- import / discovery


def test_modules_import_without_touching_bleak():
    code = ("import sys, obdlink_cx_mcp.transport, obdlink_cx_mcp.sim, obdlink_cx_mcp.elm; "
            "assert 'bleak' not in sys.modules, 'bleak imported eagerly'")
    src = Path(__file__).resolve().parent.parent / "src"
    subprocess.run([sys.executable, "-c", code], check=True, cwd=src)


async def test_discover_returns_candidates_strongest_first(bench):
    bench.add_device("AAA", "OBDLink CX", -80)
    bench.add_device("BBB", None, -50, [CX_SERVICE_UUID.upper()])
    bench.add_device("CCC", "Somebody's AirPods", -30)
    bench.add_device("DDD", "obdlink mx+", None)
    found = await BleTransport.discover(timeout=0.1)
    assert found == [
        AdapterAdvert("BBB", None, -50, True),
        AdapterAdvert("AAA", "OBDLink CX", -80, False),
        AdapterAdvert("DDD", "obdlink mx+", None, False),
    ]
    everything = await BleTransport.discover(timeout=0.1, include_all=True)
    assert [a.address for a in everything] == ["CCC", "BBB", "AAA", "DDD"]


async def test_discover_failure_mentions_permission(bench):
    async def broken(timeout, return_adv):
        raise BleakBluetoothNotAvailableError("denied")

    bench.module.BleakScanner = types.SimpleNamespace(discover=broken)
    with pytest.raises(TransportError, match="Privacy & Security > Bluetooth"):
        await BleTransport.discover(timeout=0.1)


# ---------------------------------------------------------------- open


async def test_open_scans_and_connects_to_strongest_with_device_object(bench, caplog):
    bench.add_device("FAR", "OBDLink CX", -90)
    bench.add_device("NEAR", "OBDLink CX", -40)
    caplog.set_level(logging.WARNING, logger="obdlink_cx_mcp.transport")
    t, client = await open_transport(bench, address=None)
    # The BLEDevice from the scan is passed (avoids a second scan on macOS).
    assert isinstance(client.target, FakeDevice) and client.target.address == "NEAR"
    assert client.service_filter == [CX_SERVICE_UUID]
    assert client.calls == ["connect", "start_notify"]
    assert client.notify_char.uuid == CX_NOTIFY_UUID
    assert t.is_open and t.address == "NEAR" and t.name == "ble:OBDLink CX (NEAR)"
    assert "FAR" in caplog.text  # ambiguity is logged


async def test_open_with_no_adapter_gives_actionable_error(bench):
    bench.add_device("CCC", "Somebody's AirPods", -30)
    with pytest.raises(TransportError) as info:
        await BleTransport(scan_timeout=0.1).open()
    message = str(info.value)
    assert "ignition is ON" in message and "BimmerCode" in message
    assert "Privacy & Security > Bluetooth" in message


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (BleakDeviceNotFoundError("gone"), "per-Mac UUID"),
        (BleakDeviceNotFoundError("gone"), "previous failed attempt"),
        (BleakBluetoothNotAvailableError("denied"), "Privacy & Security > Bluetooth"),
        (TimeoutError(), "Timed out"),
        (RuntimeError("weird"), "first 5 minutes"),
    ],
)
async def test_connect_failures_explain_what_to_do(bench, error, expected):
    bench.connect_error = error
    with pytest.raises(TransportError, match=expected):
        await open_transport(bench)


async def test_subscribe_failure_points_at_bonding_window_and_disconnects(bench):
    bench.notify_error = RuntimeError("Encryption is insufficient")
    with pytest.raises(TransportError) as info:
        await open_transport(bench)
    message = str(info.value)
    assert "first 5 minutes" in message and "unplug" in message
    assert "Encryption is insufficient" in message
    client = bench.clients[-1]
    assert client.calls[-1] == "disconnect" and not client.is_connected


def test_not_found_hint_order(bench):
    message = BleTransport("ABCD")._connect_failure_message(BleakDeviceNotFoundError("gone"))
    stale = message.index("previous failed attempt or another app")
    assert "Bluetooth off and on" in message
    assert stale < message.index("another Mac")


@pytest.mark.parametrize("failure", ["connect", "service", "characteristic", "notify"])
async def test_every_open_failure_disconnects_the_client(bench, failure):
    if failure == "connect":
        bench.connect_error = RuntimeError("le connection failed")
    elif failure == "service":
        bench.services = FakeServices([FakeService("0000180a-0000-1000-8000-00805f9b34fb", [])])
    elif failure == "characteristic":
        bench.services = FakeServices([FakeService(CX_SERVICE_UUID, [])])
    else:
        bench.notify_error = RuntimeError("Encryption is insufficient")
    with pytest.raises(TransportError):
        await open_transport(bench)
    client = bench.clients[-1]
    assert client.calls[-1] == "disconnect"
    assert not client.is_connected


async def test_cancelled_connect_disconnects_the_client(bench):
    bench.connect_hang = True
    bench.add_device("ABCD-UUID", "OBDLink CX", -60)
    transport = BleTransport("ABCD-UUID")
    task = asyncio.create_task(transport.open())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client = bench.clients[-1]
    assert client.calls == ["connect", "disconnect"]
    assert not transport.is_open


async def test_connect_has_no_outer_guard_shorter_than_bleak(bench, monkeypatch):
    seen = []
    real_wait_for = asyncio.wait_for

    async def spy(aw, timeout):
        seen.append(timeout)
        return await real_wait_for(aw, timeout)

    monkeypatch.setattr(transport_mod.asyncio, "wait_for", spy)
    t, client = await open_transport(bench, connect_timeout=30.0)
    assert client.timeout == 30.0  # bleak applies its own timeout
    assert seen[0] >= 2 * 30.0  # outer guard covers bleak's scan + connect phases
    await t.close()


async def test_missing_cx_service_lists_what_was_found(bench):
    bench.services = FakeServices([FakeService("0000180a-0000-1000-8000-00805f9b34fb", [])])
    with pytest.raises(TransportError, match="0000180a"):
        await open_transport(bench)


async def test_open_is_idempotent_and_close_is_idempotent(bench):
    t, client = await open_transport(bench)
    await t.open()
    assert len(bench.clients) == 1
    await t.close()
    await t.close()
    assert client.calls == ["connect", "start_notify", "stop_notify", "disconnect"]
    assert not t.is_open


# ---------------------------------------------------------------- write


@pytest.mark.parametrize(("max_write", "chunks"),
                         [(20, [20, 20, 5]), (8, [20, 20, 5]), (30, [30, 15]), (500, [45])])
async def test_writes_are_chunked_to_mtu_payload_with_response(bench, max_write, chunks):
    bench.max_write = max_write
    t, client = await open_transport(bench)
    data = bytes(range(45))
    await t.write(data)
    assert [len(d) for _, d, _ in client.writes] == chunks
    assert b"".join(d for _, d, _ in client.writes) == data
    assert all(resp is True and char.uuid == CX_WRITE_UUID for char, _, resp in client.writes)


async def test_chunk_size_capped_at_cx_maximum(bench):
    bench.max_write = 509
    t, client = await open_transport(bench)
    await t.write(bytes(300))
    assert [len(d) for _, d, _ in client.writes] == [244, 56]


async def test_chunks_are_awaited_one_at_a_time_even_with_concurrent_writers(bench):
    bench.write_delay = 0.01
    t, client = await open_transport(bench)
    await asyncio.gather(t.write(b"A" * 45), t.write(b"B" * 45))
    assert bench.max_in_flight == 1
    payload = b"".join(d for _, d, _ in client.writes)
    assert payload == b"A" * 45 + b"B" * 45  # writers do not interleave


async def test_write_when_closed_raises_not_connected(bench):
    t = BleTransport("X")
    with pytest.raises(TransportNotConnected):
        await t.write(b"ATI\r")


# ---------------------------------------------------------------- notifications


async def test_notifications_are_buffered_and_read(bench):
    t, client = await open_transport(bench)
    client.notify(b"41 0C ")
    client.notify(b"1A F8\r\r>")
    assert await t.read_chunk(0.1) == b"41 0C 1A F8\r\r>"
    with pytest.raises(TransportTimeout):
        await t.read_chunk(0.05)


async def test_read_waits_for_a_later_notification(bench):
    t, client = await open_transport(bench)
    asyncio.get_running_loop().call_later(0.02, client.notify, b"OK\r\r>")
    assert await t.read_chunk(1.0) == b"OK\r\r>"


async def test_drain_discards_stale_bytes(bench):
    t, client = await open_transport(bench)
    client.notify(b"STALE")
    t.drain()
    client.notify(b"FRESH")
    assert await t.read_chunk(0.1) == b"FRESH"


async def test_unexpected_disconnect_wakes_reader_and_blocks_writes(bench, caplog):
    caplog.set_level(logging.WARNING, logger="obdlink_cx_mcp.transport")
    t, client = await open_transport(bench)
    asyncio.get_running_loop().call_later(0.02, client.drop_link)
    with pytest.raises(TransportNotConnected):
        await t.read_chunk(5.0)  # fails fast, not after 5 s
    assert not t.is_open
    with pytest.raises(TransportNotConnected):
        await t.write(b"ATI\r")
    assert "disconnected unexpectedly" in caplog.text


async def test_bytes_received_before_disconnect_are_still_readable(bench):
    t, client = await open_transport(bench)
    client.notify(b"41 00")
    client.drop_link()
    assert await t.read_chunk(0.1) == b"41 00"
    with pytest.raises(TransportNotConnected):
        await t.read_chunk(0.1)


async def test_requested_close_is_not_reported_as_unexpected(bench, caplog):
    caplog.set_level(logging.WARNING, logger="obdlink_cx_mcp.transport")
    t, _ = await open_transport(bench)
    await t.close()
    assert "unexpectedly" not in caplog.text


async def test_tx_rx_are_logged_as_hex_at_debug_and_nothing_is_printed(bench, caplog, capsys):
    caplog.set_level(logging.DEBUG, logger="obdlink_cx_mcp.transport")
    t, client = await open_transport(bench)
    await t.write(b"ATI\r")
    client.notify(b"OK\r>")
    await t.read_chunk(0.1)
    assert "TX 4: 41 54 49 0d |ATI.|" in caplog.text
    assert "RX 4: 4f 4b 0d 3e |OK.>|" in caplog.text
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


# ---------------------------------------------------------------- full stack


async def test_elm_session_over_ble_with_simulated_adapter_behind_it(bench):
    """Bridge the fake BLE link to SimTransport: real chunking both ways."""
    sim = SimTransport(chunk_size=20)
    await sim.open()

    async def adapter(client, data):
        await sim.write(data)
        while True:
            try:
                client.notify(await sim.read_chunk(0))
            except TransportTimeout:
                break

    bench.on_write = adapter  # responses arrive as several 20-byte notifications
    t, _ = await open_transport(bench)
    session = ElmSession(t, default_timeout=1.0)
    info = await session.initialize()
    assert info.device == "OBDLink CX (simulated)"
    await session.detect_protocol()
    [vin] = await session.request("0902")
    assert vin.data[3:] == b"WA1ZZZ4M0HD000001"
    assert sim.tx_log[:2] == [b"ATZ", b"ATE0"]
