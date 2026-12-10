"""Command line: ``obdlink-cx-mcp serve | scan | probe | tools``.

* ``serve`` speaks MCP. In stdio mode stdout carries only the protocol; all human
  output and logging go to stderr and to the log files.
* ``scan``, ``probe`` and ``tools`` print human-readable text to stdout.
Exit codes: 0 ok, 1 failure (2 for argument errors, from argparse).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Callable, Mapping
from typing import TextIO

from . import __version__
from .elm import ElmError, ElmNoData, ElmSession
from .obd import decode_monitor_status, parse_dtcs, parse_mode01, parse_vin
from .safety import Policy
from .service import ObdService, ObdServiceError, ServiceConfig, TranscriptLog, configure_logging
from .transport import BleTransport, Transport, TransportError

DEFAULT_PORT = 8765


def _environ(sim: bool) -> dict[str, str]:
    environ = dict(os.environ)
    if sim:
        environ["OBDCX_SIM"] = "1"
    return environ


# ---------------------------------------------------------------------------- serve


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import build_server, check_loopback, run

    environ = _environ(args.sim)
    try:
        config = ServiceConfig.from_env(environ)
        if args.transport == "http":
            check_loopback(args.host)
    except (ObdServiceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    debug_log = configure_logging(config.log_dir, debug_stderr=args.debug)
    service = ObdService(config, environ=environ)
    server = build_server(service)
    logging.getLogger("obdlink_cx_mcp").info(
        "serving (%s, %s); debug log %s; transcript %s", args.transport,
        "simulator" if config.sim else "bluetooth", debug_log, service.transcript.path)
    if args.transport == "http":
        print(f"MCP endpoint: http://{_url_host(args.host)}:{args.port}/mcp "
              f"(simulator: {config.sim}). Ctrl-C to stop.", file=sys.stderr)
    try:
        run(server, args.transport, host=args.host, port=args.port)
    except KeyboardInterrupt:
        pass
    return 0


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


# ---------------------------------------------------------------------------- scan


def cmd_scan(args: argparse.Namespace, out: TextIO) -> int:
    config = ServiceConfig.from_env(os.environ)
    configure_logging(config.log_dir, debug_stderr=args.debug)
    if config.sim:
        print("Simulator mode (OBDCX_SIM=1): no Bluetooth scan.", file=out)
        return 0
    print(f"Scanning for {args.timeout:.0f} s (name hint {config.name_hint!r}"
          f"{', all devices' if args.all else ''})...", file=out, flush=True)
    try:
        found = asyncio.run(BleTransport.discover(args.timeout, config.name_hint,
                                                  include_all=args.all))
    except TransportError as exc:
        print(f"Scan failed: {exc}", file=out)
        return 1
    if not found:
        print("No adapter found. Plug the adapter in, turn the ignition on, close other apps "
              "using it, then retry. 'scan --all' lists every Bluetooth LE device.", file=out)
        return 1
    print(f"{'ADDRESS':<38} {'RSSI':>5}  FFF0  NAME", file=out)
    for advert in found:
        rssi = "?" if advert.rssi is None else str(advert.rssi)
        print(f"{advert.address:<38} {rssi:>5}  {'yes' if advert.advertises_cx_service else 'no':<4}"
              f"  {advert.name or '(no name)'}", file=out)
    print("\nSet OBDCX_ADDRESS to the address of your adapter. On macOS it is a "
          "CoreBluetooth UUID specific to this Mac.", file=out)
    return 0


# ---------------------------------------------------------------------------- probe


class _Probe:
    """Runs the first-contact stages one by one and reports each as it goes."""

    def __init__(self, out: TextIO, config: ServiceConfig, address: str | None,
                 transport_factory: Callable[[str | None], Transport] | None,
                 debug_log: str | None) -> None:
        self.out = out
        self.config = config
        self.address = address or config.address
        self.factory = transport_factory
        self.debug_log = debug_log
        self.transcript = TranscriptLog(config.log_dir)
        self.transcript.operation = "probe"
        self.transport: Transport | None = None
        self.session: ElmSession | None = None
        self.stage = ""

    def say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def begin(self, stage: str) -> None:
        self.stage = stage
        self.say(f"\n== {stage}")

    def ok(self, text: str) -> None:
        self.say(f"   OK  {text}")

    def info(self, text: str) -> None:
        self.say(f"   ..  {text}")

    async def run(self) -> int:
        try:
            return await self._stages()
        except (TransportError, ElmError, ObdServiceError, OSError, ValueError) as exc:
            self.failed(exc)
            return 1
        finally:
            if self.transport is not None:
                try:
                    await self.transport.close()
                except Exception:  # best effort
                    logging.getLogger("obdlink_cx_mcp").debug("close failed", exc_info=True)
            self.transcript.close()

    async def _stages(self) -> int:
        self.begin("configuration")
        mode = "simulator" if self.config.sim else "bluetooth"
        self.info(f"mode {mode}; address {self.address or '(scan)'}; name hint "
                  f"{self.config.name_hint!r}; protocol {self.config.protocol}")
        self.info(f"logs: {self.config.log_dir}")

        if self.factory is not None or self.config.sim:
            self.begin("scan (skipped: simulator)")
        elif self.address:
            self.begin(f"scan (skipped: address {self.address} given)")
        else:
            self.begin("scan")
            found = await BleTransport.discover(8.0, self.config.name_hint)
            if not found:
                raise TransportError(
                    "No adapter found.\n- Plug the adapter in and turn the ignition on.\n"
                    "- Close other apps using it (OBDLink app, BimmerCode).\n"
                    "- Run 'obdlink-cx-mcp scan --all' to list every nearby device.")
            for advert in found:
                self.info(f"{advert.address} rssi={advert.rssi} name={advert.name!r} "
                          f"fff0={advert.advertises_cx_service}")
            self.address = found[0].address
            self.ok(f"using {self.address} (strongest signal)")

        self.begin("connect, pair and subscribe to notifications")
        if self.factory is not None:
            self.transport = self.factory(self.address)
        elif self.config.sim:
            from .sim import SimTransport

            self.transport = SimTransport()
        else:
            self.transport = BleTransport(self.address, name_hint=self.config.name_hint)
        await self.transport.open()
        self.ok(f"link open: {self.transport.name}")

        self.begin("initialize adapter (ATZ, echo/linefeeds/spaces off, headers on)")
        self.session = ElmSession(self.transport, protocol=self.config.protocol)
        self.session.on_record = self.transcript.record
        info = await self.session.initialize()
        self.ok("adapter answered")

        self.begin("adapter ids")
        self.ok(f"ELM id: {info.elm_id}")
        self.ok(f"device: {info.device or '(no STDI answer: not an STN chip?)'}")
        self.ok(f"firmware: {info.firmware or '(no STI answer)'}")

        self.begin("battery voltage")
        self.ok(f"{info.voltage} V" if info.voltage is not None else "not reported")

        self.begin("protocol detection (talks to the car)")
        try:
            info = await self.session.detect_protocol()
        except ElmError as exc:
            self.say(f"   FAIL vehicle not answering: {exc}")
            self.say("   The adapter works but the car does not answer. Turn the ignition ON "
                     "(engine running is fine), check the adapter is fully seated, and run "
                     "probe again.")
            self.footer(show_transcript=True)
            return 1
        self.ok(f"{info.protocol_name} (number {info.protocol_number})")

        self.begin("VIN (service 09 02)")
        try:
            vins = [parse_vin(r.data) for r in await self.session.request("0902")]
            self.ok(f"VIN: {next((v for v in vins if v), None) or '(not readable)'}")
        except ElmNoData:
            self.info("no ECU answered 0902 (older cars may not report the VIN)")

        self.begin("DTC counts")
        for response in await self.session.request("0101"):
            status = parse_mode01(response.data).get(0x01)
            if status:
                ms = decode_monitor_status(status)
                self.ok(f"{response.ecu}: MIL {'ON' if ms.mil_on else 'off'}, "
                        f"{ms.dtc_count} confirmed DTC(s) reported in PID 01")
        for label, request in (("stored", "03"), ("pending", "07"), ("permanent", "0A")):
            try:
                responses = await self.session.request(request)
            except ElmNoData:
                self.info(f"{label}: no ECU answered {request} (none)")
                continue
            for response in responses:
                codes = parse_dtcs(response.data, can=self.session.is_can) \
                    if not response.is_negative else []
                self.ok(f"{label} ({request}) {response.ecu}: {len(codes)} "
                        f"{' '.join(codes)}".rstrip())
        self.say("\nPROBE OK: adapter and vehicle both answer. Next: connect it to Claude "
                 "(see README).")
        self.footer(show_transcript=False)
        return 0

    def failed(self, exc: BaseException) -> None:
        self.say(f"\nFAILED at stage: {self.stage}")
        self.say(f"{type(exc).__name__}: {exc}")
        self.footer(show_transcript=True)

    def footer(self, *, show_transcript: bool) -> None:
        if show_transcript and self.session is not None:
            self.say("\n-- last adapter transcript (tx = sent, rx = received) --")
            for _, direction, text in self.session.transcript[-40:]:
                self.say(f"   {direction} {text!r}")
        self.say("\nLogs:")
        self.say(f"   transcript: {self.transcript.path}")
        self.say(f"   debug log:  {self.debug_log or '(not writable)'}")


def cmd_probe(args: argparse.Namespace, out: TextIO,
              transport_factory: Callable[[str | None], Transport] | None = None) -> int:
    try:
        config = ServiceConfig.from_env(_environ(args.sim))
    except ObdServiceError as exc:
        print(f"error: {exc}", file=out)
        return 1
    debug_log = configure_logging(config.log_dir, debug_stderr=args.debug)
    probe = _Probe(out, config, args.address, transport_factory,
                   str(debug_log) if debug_log else None)
    return asyncio.run(probe.run())


# ---------------------------------------------------------------------------- tools


def cmd_tools(args: argparse.Namespace, out: TextIO,
              environ: Mapping[str, str] | None = None) -> int:
    from .server import build_server

    environ = dict(os.environ if environ is None else environ)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        server = build_server(environ=environ)
    except ObdServiceError as exc:
        print(f"error: {exc}", file=out)
        return 1
    policy = Policy.from_env(environ)
    tools = asyncio.run(server.list_tools())
    print(f"{len(tools)} tools registered under the current environment:", file=out)
    for tool in tools:
        ann = tool.annotations
        kind = "destructive" if ann and ann.destructive_hint else (
            "read-only" if ann and ann.read_only_hint else "state")
        first = (tool.description or "").split(". ")[0].rstrip(".")
        print(f"  {tool.name:<24} [{kind}] {first}.", file=out)
    print("\nOptional capabilities:", file=out)
    for name, cap in policy.capabilities().items():
        state = "ON " if cap["enabled"] else "off"
        print(f"  {state} {name:<13} enable with {cap['enable_with']}: "
              f"{', '.join(cap['tools'])}", file=out)
    return 0


# ---------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="obdlink-cx-mcp",
        description="MCP server for the OBDLink CX Bluetooth LE OBD-II adapter.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="run the MCP server (default: stdio)")
    serve.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    serve.add_argument("--host", default="127.0.0.1", help="HTTP only; loopback hosts only")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT, help="HTTP only")
    serve.add_argument("--sim", action="store_true", help="use the built-in simulator")
    serve.add_argument("--debug", action="store_true", help="debug logging to stderr")

    scan = sub.add_parser("scan", help="scan for adapters over Bluetooth LE")
    scan.add_argument("--all", action="store_true", help="list every BLE device")
    scan.add_argument("--timeout", type=float, default=8.0, help="seconds (default 8)")
    scan.add_argument("--debug", action="store_true", help="debug logging to stderr")

    probe = sub.add_parser("probe", help="step-by-step first contact with adapter and car")
    probe.add_argument("--sim", action="store_true", help="use the built-in simulator")
    probe.add_argument("--debug", action="store_true", help="debug logging to stderr")
    probe.add_argument("--address", help="adapter address (default: OBDCX_ADDRESS or scan)")

    sub.add_parser("tools", help="list the tools registered under the current environment")
    return parser


def main(argv: list[str] | None = None, *, out: TextIO | None = None,
         transport_factory: Callable[[str | None], Transport] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out = out or sys.stdout
    if args.command in (None, "serve"):
        if args.command is None:
            args = build_parser().parse_args(["serve"])
        return cmd_serve(args)
    if args.command == "scan":
        if not 1.0 <= args.timeout <= 60.0:
            print("error: --timeout must be between 1 and 60 seconds", file=sys.stderr)
            return 2
        return cmd_scan(args, out)
    if args.command == "probe":
        return cmd_probe(args, out, transport_factory)
    return cmd_tools(args, out)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
