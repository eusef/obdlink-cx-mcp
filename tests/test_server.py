"""MCP server: tool registration per flag set, annotations, every tool against the sim,
clean errors, loopback-only HTTP, and real subprocess smoke tests (stdio and HTTP)."""

import itertools
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from obdlink_cx_mcp import server as server_mod
from obdlink_cx_mcp.safety import Policy
from obdlink_cx_mcp.server import (
    BASE_TOOLS,
    CLEAR_TOOLS,
    RAW_TOOLS,
    UDS_TOOLS,
    build_server,
    check_loopback,
    expected_tools,
)
from obdlink_cx_mcp.service import ObdService, ServiceConfig
from obdlink_cx_mcp.sim import SimTransport, SimVehicle
from obdlink_cx_mcp.transport import TransportError

SRC = str(Path(__file__).resolve().parents[1] / "src")
ALL = Policy(True, True, True)
READ_ONLY_TOOLS = set(BASE_TOOLS) - {"obd_connect", "obd_disconnect"} | set(UDS_TOOLS)


def make(tmp_path, policy=ALL, vehicle=None):
    sim = SimTransport(vehicle)
    service = ObdService(ServiceConfig(sim=True, log_dir=tmp_path), policy=policy,
                         transport_factory=lambda _a: sim, default_timeout=0.5)
    return build_server(service), service, sim


async def call(client, name, args=None):
    result = await client.call_tool(name, args or {})
    return result


def error_text(result) -> str:
    assert result.is_error, result
    return result.content[0].text


# ---------------------------------------------------------------------------- registration


@pytest.mark.parametrize("flags", list(itertools.product([False, True], repeat=3)))
async def test_tools_registered_per_flag_combination(tmp_path, flags):
    policy = Policy(*flags)
    server, _, _ = make(tmp_path, policy)
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    expected = set(BASE_TOOLS)
    if policy.allow_uds_read:
        expected |= set(UDS_TOOLS)
    if policy.allow_clear:
        expected |= set(CLEAR_TOOLS)
    if policy.allow_raw:
        expected |= set(RAW_TOOLS)
    assert names == expected == set(expected_tools(policy))


async def test_default_is_exactly_the_ten_base_tools(tmp_path):
    server = build_server(environ={"OBDCX_SIM": "1", "OBDCX_LOG_DIR": str(tmp_path)})
    async with Client(server) as client:
        names = sorted(t.name for t in (await client.list_tools()).tools)
        assert client.instructions and "obd_status first" in client.instructions
    assert len(names) == 10 and names == sorted(BASE_TOOLS)


async def test_flags_from_environment(tmp_path):
    env = {"OBDCX_SIM": "1", "OBDCX_LOG_DIR": str(tmp_path), "OBDCX_ALLOW_CLEAR": "1",
           "OBDCX_ALLOW_RAW": "yes"}
    server = build_server(environ=env)
    names = {t.name for t in await server.list_tools()}
    assert names == set(BASE_TOOLS) | {"obd_clear_dtcs"}


async def test_annotations_and_descriptions(tmp_path):
    server, _, _ = make(tmp_path)
    tools = {t.name: t for t in await server.list_tools()}
    for name in READ_ONLY_TOOLS:
        assert tools[name].annotations.read_only_hint is True, name
        assert tools[name].annotations.destructive_hint is False, name
    clear = tools["obd_clear_dtcs"].annotations
    assert clear.destructive_hint is True and clear.read_only_hint is False
    for name in ("obd_connect", "obd_disconnect"):
        ann = tools[name].annotations
        assert ann.read_only_hint is False and ann.destructive_hint is False
    raw = tools["obd_send_raw"].annotations
    assert raw.read_only_hint is False and raw.destructive_hint is False
    for tool in tools.values():
        assert "Example" in tool.description and len(tool.description) > 80, tool.name
        assert tool.output_schema is not None
    live = tools["obd_read_live_data"].input_schema
    assert live["required"] == ["pids"] and live["properties"]["pids"]["type"] == "array"


# ---------------------------------------------------------------------------- every tool


async def test_every_tool_against_the_simulator(tmp_path):
    server, _service, sim = make(tmp_path, vehicle=SimVehicle(engine_running=False))
    async with Client(server) as client:
        status = (await call(client, "obd_status")).structured_content
        assert status["connected"] and status["vehicle"]["dtc_count"] == 2

        scan = (await call(client, "obd_scan_adapters")).structured_content
        assert scan["adapters"][0]["address"] == "sim"

        connect = (await call(client, "obd_connect")).structured_content
        assert connect["connected"] is True

        info = (await call(client, "obd_vehicle_info")).structured_content
        assert info["vin"] == "WA1ZZZ4M0HD000001"

        pids = (await call(client, "obd_supported_pids")).structured_content
        assert any(p["key"] == "engine_rpm" for p in pids["ecus"]["7E8"]["pids"])

        live = (await call(client, "obd_read_live_data",
                           {"pids": ["coolant_temp", "nonsense"]})).structured_content
        assert live["results"][0]["value"] == 20 and "error" in live["results"][1]

        sample = (await call(client, "obd_sample_live_data",
                             {"pids": ["coolant_temp"], "duration_s": 0.4,
                              "interval_s": 0.2})).structured_content
        assert sample["results"][0]["stats"]["min"] == 20

        dtcs = (await call(client, "obd_read_dtcs")).structured_content
        assert dtcs["totals"] == {"stored": 2, "pending": 1, "permanent": 1}

        ff = (await call(client, "obd_read_freeze_frame")).structured_content
        assert ff["ecus"]["7E8"]["trigger_dtc"]["code"] == "P0301"

        did = (await call(client, "obd_uds_read_did",
                          {"ecu_header": "7E0", "did": "F190"})).structured_content
        assert did["results"][0]["data"]["ascii"] == "WA1ZZZ4M0HD000001"

        uds = (await call(client, "obd_uds_read_dtcs", {"ecu_header": "7E0"})).structured_content
        assert uds["results"][0]["count"] == 2

        raw = (await call(client, "obd_send_raw", {"command": "STDI"})).structured_content
        assert raw["lines"] == ["OBDLink CX (simulated)"]

        step1 = (await call(client, "obd_clear_dtcs")).structured_content
        assert step1["step"] == 1 and b"04" not in sim.tx_log
        step2 = (await call(client, "obd_clear_dtcs",
                            {"confirm_token": step1["confirm_token"]})).structured_content
        assert step2["cleared"] is True and sim.tx_log.count(b"04") == 1

        disconnect = (await call(client, "obd_disconnect")).structured_content
        assert disconnect["connected"] is False
    assert not sim.is_open  # lifespan closed the transport


# ---------------------------------------------------------------------------- errors


def assert_clean(text: str) -> None:
    assert "Traceback" not in text and "\n" not in text, text
    assert 'File "' not in text


async def test_errors_are_clean_paragraphs(tmp_path):
    server, _service, sim = make(tmp_path)
    async with Client(server) as client:
        text = error_text(await call(client, "obd_read_live_data", {"pids": []}))
        assert_clean(text)
        assert "non-empty list" in text

        text = error_text(await call(client, "obd_send_raw", {"command": "ATZ"}))
        assert_clean(text)
        assert "Refused" in text and b"ATZ" not in sim.tx_log[-1:]

        text = error_text(await call(client, "obd_send_raw", {"command": "0100\r04"}))
        assert_clean(text)
        assert "forbidden character" in text

        text = error_text(await call(client, "obd_clear_dtcs"))
        assert_clean(text)
        assert "engine is running" in text

        text = error_text(await call(client, "obd_clear_dtcs", {"confirm_token": "abc"}))
        assert "No clear is pending" in text


async def test_ignition_off_error(tmp_path):
    server, _, _ = make(tmp_path, vehicle=SimVehicle(ignition_on=False, battery_voltage=12.3))
    async with Client(server) as client:
        text = error_text(await call(client, "obd_read_dtcs"))
        assert_clean(text)
        assert "12.3 V" in text and "Turn the ignition ON" in text
        status = (await call(client, "obd_status")).structured_content
        assert status["vehicle"]["responding"] is False


async def test_transport_error_hints_are_flattened(tmp_path):
    class Broken(SimTransport):
        async def open(self):
            raise TransportError("Could not connect.\n- Unplug and replug.\n- Close BimmerCode.")

    service = ObdService(ServiceConfig(sim=True, log_dir=tmp_path),
                         transport_factory=lambda _a: Broken())
    async with Client(build_server(service)) as client:
        text = error_text(await call(client, "obd_read_dtcs"))
        assert_clean(text)
        assert text.endswith("Could not connect. Unplug and replug. Close BimmerCode.")


async def test_unexpected_exception_is_logged_not_leaked(tmp_path, monkeypatch, caplog):
    server, service, _ = make(tmp_path)

    async def boom():
        raise RuntimeError("kaboom")

    monkeypatch.setattr(service, "read_dtcs", boom)
    async with Client(server) as client:
        text = error_text(await call(client, "obd_read_dtcs"))
    assert_clean(text)
    assert "Internal error in obd_read_dtcs (RuntimeError: kaboom)" in text
    assert str(service.debug_log_path) in text
    assert any(r.exc_info and r.name == "obdlink_cx_mcp.server" for r in caplog.records)


async def test_disabled_tool_cannot_be_called(tmp_path):
    server, _, sim = make(tmp_path, policy=Policy())
    async with Client(server) as client:
        result = await call(client, "obd_clear_dtcs")
        assert result.is_error
    assert sim.tx_log == []


# ---------------------------------------------------------------------------- loopback


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "example.com", "127.0.0.2",
                                  ""])
def test_http_refuses_non_loopback(tmp_path, host):
    server, _, _ = make(tmp_path)
    with pytest.raises(ValueError, match="loopback"):
        server_mod.run(server, "http", host=host, port=1)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_hosts_allowed(host):
    assert check_loopback(host) == host


def test_unknown_transport(tmp_path):
    server, _, _ = make(tmp_path)
    with pytest.raises(ValueError, match="unknown transport"):
        server_mod.run(server, "sse")


# ---------------------------------------------------------------------------- subprocesses


def _subprocess_env(tmp_path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OBDCX_")}
    env.update({"PYTHONPATH": SRC, "OBDCX_LOG_DIR": str(tmp_path / "logs")})
    return env


def test_stdio_subprocess_smoke(tmp_path):
    """Spawn `python -m obdlink_cx_mcp serve --sim` and speak real MCP over stdio."""
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "obdlink_cx_mcp", "serve", "--sim"],
        env=_subprocess_env(tmp_path), cwd=str(tmp_path))
    transport_faults: list[BaseException] = []

    async def on_message(message):
        if isinstance(message, Exception):
            transport_faults.append(message)

    async def session(errlog):
        async with Client(stdio_client(params, errlog=errlog), message_handler=on_message,
                          read_timeout_seconds=30) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert names == set(BASE_TOOLS)
            status = await client.call_tool("obd_status", {})
            assert not status.is_error
            assert status.structured_content["connected"] is True
            assert status.structured_content["vehicle"]["dtc_count"] == 2
            dtcs = await client.call_tool("obd_read_dtcs", {})
            assert not dtcs.is_error
            assert dtcs.structured_content["totals"]["stored"] == 2

    stderr_path = tmp_path / "stderr.txt"
    with open(stderr_path, "w") as errlog:
        anyio.run(session, errlog)
    stderr = stderr_path.read_text()
    assert transport_faults == [], transport_faults  # stdout carried only MCP messages
    assert "Traceback" not in stderr, stderr
    transcripts = list((tmp_path / "logs").glob("transcript-*.jsonl"))
    assert len(transcripts) == 1 and '"op": "read_dtcs"' in transcripts[0].read_text()
    assert (tmp_path / "logs" / "debug.log").exists()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_http_subprocess_smoke(tmp_path):
    """Streamable HTTP on loopback at /mcp; DNS-rebinding protection rejects other hosts."""
    import http.client

    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "obdlink_cx_mcp", "serve", "--transport", "http", "--port",
         str(port), "--sim"],
        env=_subprocess_env(tmp_path), cwd=str(tmp_path),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(proc.stderr.read().decode()) from None
                time.sleep(0.1)

        async def session():
            async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                status = await client.call_tool("obd_status", {})
                assert status.structured_content["connected"] is True

        anyio.run(session)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/mcp", body=b"{}", headers={
            "Host": "evil.example:80", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"})
        assert conn.getresponse().status in (400, 403, 421)
        conn.close()
    finally:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
    assert out == b""  # nothing printed to stdout in HTTP mode either
    assert b"Traceback" not in err, err.decode()
