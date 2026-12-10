"""CLI: tools, probe (sim, ignition off, connect failure), scan, argument errors."""

import io
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from obdlink_cx_mcp import cli
from obdlink_cx_mcp.sim import SimTransport, SimVehicle
from obdlink_cx_mcp.transport import AdapterAdvert, BleTransport, TransportError

SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture(autouse=True)
def clean_env_and_logging(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("OBDCX_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("OBDCX_LOG_DIR", str(tmp_path / "logs"))
    root, pkg = logging.getLogger(), logging.getLogger("obdlink_cx_mcp")
    root_level, pkg_level = root.level, pkg.level
    yield
    for logger in (root, pkg):
        for handler in list(logger.handlers):
            if getattr(handler, "_obdcx", False):
                logger.removeHandler(handler)
                handler.close()
    root.setLevel(root_level)
    pkg.setLevel(pkg_level)


def run(argv, **kwargs) -> tuple[int, str]:
    out = io.StringIO()
    code = cli.main(argv, out=out, **kwargs)
    return code, out.getvalue()


# ---------------------------------------------------------------------------- tools


def test_tools_default(monkeypatch):
    code, text = run(["tools"])
    assert code == 0
    assert text.startswith("10 tools registered")
    assert "obd_read_dtcs" in text and "[read-only]" in text
    assert "obd_clear_dtcs" not in text.split("Optional capabilities:")[0]
    assert "off clear_dtcs    enable with OBDCX_ALLOW_CLEAR=1" in text


def test_tools_with_all_flags(monkeypatch):
    for var in ("OBDCX_ALLOW_UDS_READ", "OBDCX_ALLOW_CLEAR", "OBDCX_ALLOW_RAW"):
        monkeypatch.setenv(var, "1")
    code, text = run(["tools"])
    assert code == 0 and text.startswith("15 tools registered")
    assert "obd_clear_dtcs           [destructive]" in text
    assert "ON  raw_commands" in text


def test_tools_reports_bad_config(monkeypatch):
    monkeypatch.setenv("OBDCX_PROTOCOL", "Q")
    code, text = run(["tools"])
    assert code == 1 and "OBDCX_PROTOCOL" in text


# ---------------------------------------------------------------------------- probe


def test_probe_sim_ok(tmp_path):
    code, text = run(["probe", "--sim"])
    assert code == 0, text
    for expected in ("ELM id: ELM327 v1.4b", "device: OBDLink CX (simulated)", "13.9 V",
                     "ISO 15765-4 (CAN 11/500)", "VIN: WA1ZZZ4M0HD000001",
                     "7E8: MIL ON, 2 confirmed DTC(s)", "stored (03) 7E8: 2 P0301 P0171",
                     "pending (07) 7E8: 1 P0302", "permanent (0A) 7E8: 1 P0301", "PROBE OK"):
        assert expected in text, expected
    # stages are printed in order
    stages = [line for line in text.splitlines() if line.startswith("== ")]
    assert [s.split()[1] for s in stages] == [
        "configuration", "scan", "connect,", "initialize", "adapter", "battery", "protocol",
        "VIN", "DTC"]
    assert "transcript:" in text and "debug log:" in text
    transcripts = list((tmp_path / "logs").glob("transcript-*.jsonl"))
    assert transcripts and '"op": "probe"' in transcripts[0].read_text()


def test_probe_ignition_off(tmp_path):
    def factory(_address):
        return SimTransport(SimVehicle(ignition_on=False, battery_voltage=12.2))

    code, text = run(["probe"], transport_factory=factory)
    assert code == 1
    assert "12.2 V" in text
    assert "FAIL vehicle not answering" in text and "Turn the ignition ON" in text
    assert "last adapter transcript" in text and "tx '0100'" in text
    assert "VIN" not in text.split("protocol detection")[1]


def test_probe_connect_failure_prints_hints_and_logs():
    class Broken(SimTransport):
        async def open(self):
            raise TransportError("Could not connect (BleakError).\n- Unplug and replug.")

    code, text = run(["probe"], transport_factory=lambda _a: Broken())
    assert code == 1
    assert "FAILED at stage: connect, pair and subscribe" in text
    assert "TransportError: Could not connect (BleakError).\n- Unplug and replug." in text
    assert "debug log:" in text


def test_probe_scan_finds_nothing(monkeypatch):
    async def discover(timeout, name_hint, *, include_all=False):
        return []

    monkeypatch.setattr(BleTransport, "discover", staticmethod(discover))
    code, text = run(["probe"])
    assert code == 1 and "FAILED at stage: scan" in text and "scan --all" in text


def test_probe_scan_uses_strongest_and_passes_address(monkeypatch):
    async def discover(timeout, name_hint, *, include_all=False):
        return [AdapterAdvert("UUID-A", "OBDLink CX", -50, True),
                AdapterAdvert("UUID-B", "OBDLink CX", -80, True)]

    monkeypatch.setattr(BleTransport, "discover", staticmethod(discover))
    seen = []

    class Recording(BleTransport):
        async def open(self):
            seen.append(self.address)
            raise TransportError("stop here")

    monkeypatch.setattr(cli, "BleTransport", Recording)
    code, text = run(["probe"])
    assert code == 1 and seen == ["UUID-A"]
    assert "using UUID-A (strongest signal)" in text


def test_probe_address_option_skips_scan(monkeypatch):
    calls = []
    code, _text = run(["probe", "--address", "AA-BB"],
                     transport_factory=lambda a: calls.append(a) or SimTransport())
    assert code == 0 and calls == ["AA-BB"]


# ---------------------------------------------------------------------------- scan


def test_scan_sim(monkeypatch):
    monkeypatch.setenv("OBDCX_SIM", "1")
    code, text = run(["scan"])
    assert code == 0 and "Simulator mode" in text


def test_scan_prints_table(monkeypatch):
    async def discover(timeout, name_hint, *, include_all=False):
        assert include_all is True and timeout == 3.0
        return [AdapterAdvert("5A1B-UUID", "OBDLink CX", -61, True),
                AdapterAdvert("OTHER", None, None, False)]

    monkeypatch.setattr(BleTransport, "discover", staticmethod(discover))
    code, text = run(["scan", "--all", "--timeout", "3"])
    assert code == 0
    assert "5A1B-UUID" in text and "-61" in text and "(no name)" in text
    assert "OBDCX_ADDRESS" in text


def test_scan_failure(monkeypatch):
    async def discover(timeout, name_hint, *, include_all=False):
        raise TransportError("Bluetooth scan failed.\n- Grant Bluetooth permission.")

    monkeypatch.setattr(BleTransport, "discover", staticmethod(discover))
    code, text = run(["scan"])
    assert code == 1 and "Grant Bluetooth permission" in text


# ---------------------------------------------------------------------------- arguments


@pytest.mark.parametrize("argv", [
    ["serve", "--transport", "tcp"], ["serve", "--port", "abc"], ["frobnicate"],
    ["probe", "--unknown"], ["scan", "--timeout", "x"],
])
def test_argument_errors_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2


def test_scan_timeout_range():
    assert cli.main(["scan", "--timeout", "0"]) == 2


def test_serve_http_refuses_non_loopback(capsys):
    assert cli.main(["serve", "--transport", "http", "--host", "0.0.0.0", "--sim"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "loopback" in captured.err


def test_serve_bad_protocol(monkeypatch, capsys):
    monkeypatch.setenv("OBDCX_PROTOCOL", "Z")
    assert cli.main(["serve", "--sim"]) == 1
    assert capsys.readouterr().out == ""


def test_python_dash_m_entry_point(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("OBDCX_")}
    env.update({"PYTHONPATH": SRC, "OBDCX_LOG_DIR": str(tmp_path)})
    done = subprocess.run([sys.executable, "-m", "obdlink_cx_mcp", "--version"],
                          capture_output=True, text=True, env=env, timeout=30, check=False)
    assert done.returncode == 0 and done.stdout.startswith("obdlink-cx-mcp 0.1.0")
    done = subprocess.run([sys.executable, "-m", "obdlink_cx_mcp", "tools"],
                          capture_output=True, text=True, env=env, timeout=30, check=False)
    assert done.returncode == 0 and "10 tools registered" in done.stdout
