"""MCP server: registers the OBD tools on an MCPServer (official SDK v2).

Tools for disabled capabilities are not registered at all. Every tool body runs through
:func:`_guard`, which turns expected failures into a clean one-paragraph ToolError and
logs unexpected ones (with traceback) to the debug log only.
"""

import logging
import os
from collections.abc import AsyncIterator, Awaitable, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .elm import ElmError
from .obd.faults import PROFILES
from .safety import Policy, SafetyError
from .service import ObdService, ObdServiceError
from .transport import TransportError

log = logging.getLogger("obdlink_cx_mcp.server")

SERVER_NAME = "obdlink-cx"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
HTTP_PATH = "/mcp"

INSTRUCTIONS = """\
Tools to read an OBD-II car through an OBDLink CX Bluetooth adapter.
Workflow: call obd_status first (connects, shows adapter, battery voltage, whether the car \
answers, MIL and code count, and which optional capabilities are enabled). Then use \
obd_read_dtcs, obd_read_freeze_frame and obd_read_live_data / obd_sample_live_data as needed.
Stance: read-only by default. Writing, coding, resets and actuator tests are never possible. \
Clearing codes (if enabled) is a two-step flow that needs the user's explicit consent.
Results describe one moment in time; check them against the vehicle's service documentation \
before recommending repairs. If the car does not answer, ask the user to turn the ignition on."""

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
LINK = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True,
                       openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False,
                              openWorldHint=False)
RAW = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

BASE_TOOLS = (
    "obd_scan_adapters", "obd_connect", "obd_disconnect", "obd_status", "obd_vehicle_info",
    "obd_supported_pids", "obd_read_live_data", "obd_sample_live_data", "obd_read_dtcs",
    "obd_read_freeze_frame",
)
UDS_TOOLS = ("obd_uds_read_did", "obd_uds_read_dtcs", "obd_explain_module_faults")
CLEAR_TOOLS = ("obd_clear_dtcs",)
RAW_TOOLS = ("obd_send_raw",)


def expected_tools(policy: Policy) -> list[str]:
    """Tool names registered under ``policy`` (used by tests and the `tools` command)."""
    names = list(BASE_TOOLS)
    if policy.allow_uds_read:
        names += UDS_TOOLS
    if policy.allow_clear:
        names += CLEAR_TOOLS
    if policy.allow_raw:
        names += RAW_TOOLS
    return names


def _one_paragraph(text: str) -> str:
    """Flatten multi-line messages (e.g. transport hints) into one paragraph."""
    parts = [line.strip().lstrip("-").strip() for line in str(text).splitlines()]
    return " ".join(p for p in parts if p)


async def _guard(tool: str, service: ObdService, call: Awaitable[dict]) -> dict:
    try:
        return await call
    except (ObdServiceError, SafetyError) as exc:
        raise ToolError(_one_paragraph(str(exc))) from None
    except TransportError as exc:
        raise ToolError(_one_paragraph(f"Adapter connection problem: {exc}")) from None
    except ElmError as exc:
        raise ToolError(_one_paragraph(f"The adapter reported an error: {exc}")) from None
    except Exception as exc:
        log.exception("tool %s failed unexpectedly", tool)
        raise ToolError(
            f"Internal error in {tool} ({type(exc).__name__}: {exc}). The traceback is in the "
            f"debug log {service.debug_log_path}. Try obd_status; if this repeats, call "
            "obd_disconnect and then obd_status."
        ) from None


def build_server(
    service: ObdService | None = None,
    policy: Policy | None = None,
    environ: Mapping[str, str] | None = None,
) -> MCPServer:
    """Create the MCP server. ``policy`` decides which tools are registered; it defaults
    to the service's policy, which defaults to the environment."""
    environ = os.environ if environ is None else environ
    if service is None:
        service = ObdService(environ=environ, policy=policy)
    policy = policy or service.policy
    svc = service

    @asynccontextmanager
    async def lifespan(_app: MCPServer) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {}
        finally:
            await svc.close()

    server = MCPServer(SERVER_NAME, instructions=INSTRUCTIONS, version=__version__,
                       lifespan=lifespan)

    # ---------------------------------------------------------------- base tools

    @server.tool(
        name="obd_scan_adapters", annotations=READ, structured_output=True,
        description=(
            "Scan for OBDLink CX adapters over Bluetooth LE. Use when obd_status cannot find "
            "the adapter or several adapters are nearby. Example: {\"timeout_s\": 8}. Returns "
            "adapters (address, name, rssi, advertises_cx_service), strongest first. "
            "include_all=true lists every BLE device (the adapter's advertised name is not "
            "verified). On macOS the address is a per-Mac CoreBluetooth UUID. A connected "
            "adapter stops advertising. Limits: timeout_s 1-30."
        ),
    )
    async def obd_scan_adapters(
        timeout_s: Annotated[float, Field(description="Scan time in seconds, 1-30.")] = 8.0,
        include_all: Annotated[bool, Field(description="List every BLE device seen.")] = False,
    ) -> dict[str, Any]:
        return await _guard("obd_scan_adapters", svc, svc.scan_adapters(timeout_s, include_all))

    @server.tool(
        name="obd_connect", annotations=LINK, structured_output=True,
        description=(
            "Connect to the adapter, initialise it and try to reach the vehicle. Usually not "
            "needed: every tool connects on first use. Use it to pick a specific adapter "
            "(address from obd_scan_adapters) or to retry after fixing a problem. Example: "
            "{\"address\": \"5A1B2C3D-0000-0000-0000-000000000000\"} or {}. Returns adapter "
            "ids, protocol and whether the vehicle answers (MIL, DTC count)."
        ),
    )
    async def obd_connect(
        address: Annotated[str | None, Field(
            description="BLE address / CoreBluetooth UUID; omit for the configured or "
                        "best adapter.")] = None,
    ) -> dict[str, Any]:
        return await _guard("obd_connect", svc, svc.connect(address))

    @server.tool(
        name="obd_disconnect", annotations=LINK, structured_output=True,
        description=(
            "Close the Bluetooth link so another app (OBDLink app, BimmerCode) can use the "
            "adapter. Cancels a pending clear-codes token. Tools reconnect on next use. "
            "Example: {}."
        ),
    )
    async def obd_disconnect() -> dict[str, Any]:
        return await _guard("obd_disconnect", svc, svc.disconnect())

    @server.tool(
        name="obd_status", annotations=READ, structured_output=True,
        description=(
            "Start here. Connects if needed and reports: connected, adapter ids, protocol, "
            "battery voltage at the OBD port, whether the vehicle answers (with MIL and "
            "confirmed DTC count), ECUs seen, which optional capabilities are enabled and the "
            "environment variable that enables each, and the log file paths. Never fails on "
            "connection problems: it returns them in 'error'. Example: {}."
        ),
    )
    async def obd_status() -> dict[str, Any]:
        return await _guard("obd_status", svc, svc.status())

    @server.tool(
        name="obd_vehicle_info", annotations=READ, structured_output=True,
        description=(
            "Read vehicle information (OBD service 09): VIN with a structural decode (region, "
            "manufacturer when certain, model-year candidates, check digit; an invalid check "
            "digit is normal for many non-North-American VINs), plus calibration IDs, CVNs "
            "and ECU names per ECU. Example: {}."
        ),
    )
    async def obd_vehicle_info() -> dict[str, Any]:
        return await _guard("obd_vehicle_info", svc, svc.vehicle_info())

    @server.tool(
        name="obd_supported_pids", annotations=READ, structured_output=True,
        description=(
            "List the live-data PIDs each ECU supports (service 01 bitmaps), with key, "
            "description and unit. Use before obd_read_live_data to know what the car "
            "offers. Example: {}. PIDs without a key are supported but not decoded here."
        ),
    )
    async def obd_supported_pids() -> dict[str, Any]:
        return await _guard("obd_supported_pids", svc, svc.supported_pids())

    pids_field = Field(
        description="PIDs as keys or hex, e.g. [\"engine_rpm\", \"coolant_temp\", \"0D\", "
                    "\"0x10\"]. Max 16.")

    @server.tool(
        name="obd_read_live_data", annotations=READ, structured_output=True,
        description=(
            "Read current values of service 01 PIDs once. Example: {\"pids\": [\"engine_rpm\", "
            "\"coolant_temp\", \"vehicle_speed\"]}. Returns one result per requested PID with "
            "value, unit, raw hex and the answering ECU (other_ecus if several answered). An "
            "unknown name gives an error for that item only; 'no data' means the car does not "
            "support or currently report it. Max 16 PIDs per call."
        ),
    )
    async def obd_read_live_data(
        pids: Annotated[list[str], pids_field],
    ) -> dict[str, Any]:
        return await _guard("obd_read_live_data", svc, svc.read_live_data(pids))

    @server.tool(
        name="obd_sample_live_data", annotations=READ, structured_output=True,
        description=(
            "Sample PIDs repeatedly to see how they change (warm-up, idle stability, fuel "
            "trims). Example: {\"pids\": [\"engine_rpm\", \"short_term_fuel_trim_bank1\"], "
            "\"duration_s\": 20, \"interval_s\": 1}. Returns per PID min/max/mean/count "
            "and samples as [seconds since start, value]. Only numeric PIDs are sampled; a "
            "PID whose value is a structure or text (monitor_status, fuel_system_status, O2 "
            "sensor pairs...) gets the note 'not numeric, use obd_read_live_data'. Duplicate "
            "PIDs are sampled once. Limits: at most 8 distinct PIDs, duration_s <= 60, "
            "interval_s >= 0.2, at most 600 stored samples in total across all PIDs (fewer "
            "rounds when needed, said in notes); the call blocks for the whole duration."
        ),
    )
    async def obd_sample_live_data(
        pids: Annotated[list[str], pids_field],
        duration_s: Annotated[float, Field(description="Total time, seconds (<= 60).")] = 10.0,
        interval_s: Annotated[float, Field(description="Time between rounds (>= 0.2).")] = 1.0,
    ) -> dict[str, Any]:
        return await _guard("obd_sample_live_data", svc,
                            svc.sample_live_data(pids, duration_s, interval_s))

    @server.tool(
        name="obd_read_dtcs", annotations=READ, structured_output=True,
        description=(
            "Read diagnostic trouble codes per ECU: stored/confirmed (service 03), pending "
            "(07) and permanent (0A), each with system, generic/manufacturer scope, area and "
            "a description when it is a known generic code (null otherwise: interpret "
            "manufacturer codes yourself and say so). Also returns MIL state and readiness "
            "monitors (incomplete_monitors). Example: {}."
        ),
    )
    async def obd_read_dtcs() -> dict[str, Any]:
        return await _guard("obd_read_dtcs", svc, svc.read_dtcs())

    @server.tool(
        name="obd_read_freeze_frame", annotations=READ, structured_output=True,
        description=(
            "Read the freeze frame (service 02, frame 0): the code that triggered it and the "
            "engine conditions (load, temperature, rpm, speed...) recorded at that moment. "
            "Use after obd_read_dtcs when codes are stored. Example: {}. Returns "
            "freeze_frame=false when none is stored."
        ),
    )
    async def obd_read_freeze_frame() -> dict[str, Any]:
        return await _guard("obd_read_freeze_frame", svc, svc.read_freeze_frame())

    # ---------------------------------------------------------------- gated tools

    header_field = Field(
        description="Physical ECU request CAN id. 11-bit: 7E0-7E7 (OBD ECUs, e.g. \"7E0\" "
                    "engine) or 700-7DE (manufacturer modules, e.g. \"713\"); 29-bit: "
                    "18DAxxF1 (e.g. \"18DA10F1\"). Must match the car's CAN width. Functional "
                    "ids (7DF, 18DB33F1) and non-diagnostic ids are refused.")
    response_field = Field(
        description="Optional ECU response id (11-bit 700-7FF, 29-bit 18DAF1xx). Default: "
                    "request+8 for 7E0-7E7, 18DAF1xx for 18DAxxF1, and any diagnostic id "
                    "(7XX) for 700-7DE; the id that actually answered is reported.")

    if policy.allow_uds_read:
        @server.tool(
            name="obd_uds_read_did", annotations=READ, structured_output=True,
            description=(
                "Manufacturer read (UDS 0x22 ReadDataByIdentifier) from one ECU. Example: "
                "{\"ecu_header\": \"7E0\", \"did\": \"F190\"} (F190 = VIN, F187 = part "
                "number, F18C = serial number, standard ISO 14229 DIDs; others are "
                "manufacturer specific). Returns data as hex, ascii and uint, or a decoded "
                "negative response (e.g. requestOutOfRange = DID not supported). "
                "session=\"extended\" sends 10 03 first and 10 01 afterwards; 10 03 means "
                "'extended diagnostic session' in UDS (ISO 14229) but can mean something "
                "else on non-UDS dialects such as GMLAN, so only use it on UDS vehicles. "
                "Physical addressing only. Read-only: writing is impossible."
            ),
        )
        async def obd_uds_read_did(
            ecu_header: Annotated[str, header_field],
            did: Annotated[str, Field(description="Data identifier, 4 hex digits, e.g. "
                                                  "\"F190\".")],
            response_id: Annotated[str | None, response_field] = None,
            session: Annotated[str | None, Field(
                description="Omit, \"default\" or \"extended\".")] = None,
        ) -> dict[str, Any]:
            return await _guard("obd_uds_read_did", svc,
                                svc.uds_read_did(ecu_header, did, response_id, session))

        @server.tool(
            name="obd_uds_read_dtcs", annotations=READ, structured_output=True,
            description=(
                "Read DTCs from one ECU with UDS 0x19 02 (reportDTCByStatusMask), including "
                "body/chassis/network modules that OBD service 03 does not cover. Example: "
                "{\"ecu_header\": \"7E0\", \"status_mask\": \"09\"} (09 = testFailed or "
                "confirmed; FF = everything). Each record's identifier is dtc_hex, the raw "
                "3-byte code (e.g. \"030100\"); sae_style_code (e.g. \"P0301\") is only an "
                "SAE-style rendering, because UDS DTC numbering is manufacturer-defined unless "
                "the ECU reports SAE format. No generic descriptions are given: look the codes "
                "up in manufacturer documentation. Also failure type, status and status flags, "
                "or a decoded negative response. Physical addressing only."
            ),
        )
        async def obd_uds_read_dtcs(
            ecu_header: Annotated[str, header_field],
            status_mask: Annotated[str, Field(
                description="Status mask, 2 hex digits (default \"09\").")] = "09",
            response_id: Annotated[str | None, response_field] = None,
        ) -> dict[str, Any]:
            return await _guard("obd_uds_read_dtcs", svc,
                                svc.uds_read_dtcs(ecu_header, status_mask, response_id))

        profiles = ", ".join(f"{p.id} ({p.manufacturer} {p.platform}, {p.ecu_family}, "
                             f"header {p.ecu_header})" for p in PROFILES.values())

        @server.tool(
            name="obd_explain_module_faults", annotations=READ, structured_output=True,
            description=(
                "Which faults are active in one module and what do they mean, in one call. "
                "Reads the module's identification DIDs (UDS 0x22) and fault records (UDS "
                "0x19 02), then looks each code up offline for the profile. Example: "
                "{\"profile\": \"audi-mlbevo-5f\"}. Profiles: " + profiles + ". Each fault "
                "keeps what the ECU reported (raw_code with leading zeros, status, "
                "currently_failing, confirmed, status_flags; null = status bit not supported) "
                "apart from its interpretation: exact, candidate or unknown, each with source "
                "and reason. outcome is read_unsupported, read_failed, no_faults, "
                "faults_with_unknown_codes or faults_interpreted. coverage reports module "
                "reads (including missing identifiers) and definitions separately. An "
                "unknown profile needs ecu_header and gives only unknown interpretations. "
                "Read-only."
            ),
        )
        async def obd_explain_module_faults(
            profile: Annotated[str, Field(
                description="Profile id, e.g. \"audi-mlbevo-5f\".")],
            ecu_header: Annotated[str | None, Field(
                description="Optional request id overriding the profile's; required for "
                            "an unknown profile. Same rules as obd_uds_read_dtcs.")] = None,
            response_id: Annotated[str | None, response_field] = None,
            status_mask: Annotated[str, Field(
                description="Status mask, 2 hex digits (default \"09\" = testFailed or "
                            "confirmed).")] = "09",
        ) -> dict[str, Any]:
            return await _guard("obd_explain_module_faults", svc,
                                svc.explain_module_faults(profile, ecu_header, response_id,
                                                          status_mask))

    if policy.allow_clear:
        @server.tool(
            name="obd_clear_dtcs", annotations=DESTRUCTIVE, structured_output=True,
            description=(
                "Clear stored and pending codes (OBD service 04). Two steps. Step 1: call "
                "with no arguments; nothing is cleared; it returns the codes that would be "
                "cleared, what is lost (freeze frame, readiness monitors, which can fail an "
                "emissions test until drive cycles complete) and a one-time confirm_token "
                "valid 120 s. Show this to the user and get explicit agreement. Step 2: call "
                "with the token. Example: {} for step 1, then "
                "{\"confirm_token\": \"3f9c0a1b2c3d4e5f\"} for step 2. Refused while the engine runs (rpm > 0). "
                "Permanent codes are not cleared. Never retried automatically."
            ),
        )
        async def obd_clear_dtcs(
            confirm_token: Annotated[str | None, Field(
                description="Token from step 1; omit to start step 1.")] = None,
        ) -> dict[str, Any]:
            return await _guard("obd_clear_dtcs", svc, svc.clear_dtcs(confirm_token))

    if policy.allow_raw:
        @server.tool(
            name="obd_send_raw", annotations=RAW, structured_output=True,
            description=(
                "Send one filtered raw command, for diagnosing the adapter or reading a "
                "service the other tools do not cover. Allowed: read-only adapter queries "
                "(ATI, AT@1, AT@2, ATRV, ATDP, ATDPN, ATIGN, ATCS, ATPPS, STDI, STI, STSN) and "
                "hex requests for read-only OBD services 01 02 03 06 07 09 0A (plus UDS 22 19 "
                "3E00 1001 1003 when UDS reads are enabled; UDS needs a physical header). "
                "Example: {\"command\": \"0100\"} or {\"command\": \"22F190\", "
                "\"header\": \"7E0\"}. Headers: diagnostic ids only (7E0-7E7, 700-7DE, 7DF; "
                "18DAxxF1, 18DB33F1), matching the car's CAN width. Settings, writes, resets "
                "and clearing are refused. Returns per-ECU payload hex and the raw lines."
            ),
        )
        async def obd_send_raw(
            command: Annotated[str, Field(description="One AT/ST query or one hex request.")],
            header: Annotated[str | None, Field(
                description="Optional ECU request id for hex requests, e.g. \"7E0\"; "
                            "required for UDS services.")] = None,
            timeout_s: Annotated[float | None, Field(
                description="Optional response timeout, 0.1-30 s.")] = None,
        ) -> dict[str, Any]:
            return await _guard("obd_send_raw", svc, svc.send_raw(command, header, timeout_s))

    return server


def check_loopback(host: str) -> str:
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing to serve HTTP on {host!r}: only loopback hosts "
            f"({', '.join(LOOPBACK_HOSTS)}) are allowed. This server talks to your car."
        )
    return host


def run(server: MCPServer, transport: str = "stdio", host: str = "127.0.0.1",
        port: int = 8765) -> None:
    """Run over stdio (default) or streamable HTTP on a loopback host only."""
    if transport == "stdio":
        server.run("stdio")
        return
    if transport != "http":
        raise ValueError(f"unknown transport {transport!r} (use stdio or http)")
    check_loopback(host)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    )
    import anyio
    import uvicorn

    app = server.streamable_http_app(streamable_http_path=HTTP_PATH,
                                     transport_security=security, host=host)
    # log_config=None: uvicorn's default config prints access logs to stdout; without
    # it uvicorn logs through the root logger, which the CLI sends to stderr.
    config = uvicorn.Config(app, host=host, port=port, log_config=None, log_level="info")
    anyio.run(uvicorn.Server(config).serve)
