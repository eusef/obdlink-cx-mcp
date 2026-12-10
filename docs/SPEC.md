# obdlink-cx-mcp: interface spec (contract between modules)

> This is the original build contract, kept for reference. The code and README.md are
> authoritative. After an independent review, these points changed:
>
> - Timeouts no longer abort with a bare `\r` (a real ELM327 repeats the last command on an
>   empty line). The session sends one space, then resynchronises with `ATI`. Service 04 is
>   never interrupted at all.
> - ECU headers are no longer "any 3 or 8 hex digits". Only diagnostic ids are accepted:
>   11-bit 700-7E7 except 7DF for physical requests, 7DF for read-only OBD services only,
>   29-bit `18DAxxF1` (physical) and `18DB33F1` (functional, OBD services only). UDS services
>   always need a physical header. The header width must match the detected CAN protocol.
> - Responses that do not match the request's service id are discarded.
> - UDS DTC records are identified by `dtc_hex` (raw 3 bytes). The SAE-style code is a
>   labelled interpretation and carries no generic description.
> - A fixed `OBDCX_PROTOCOL` uses `ATTP h` (not saved to the adapter) instead of `ATSP h`.
> - Sampling is limited to 8 distinct numeric PIDs and 600 stored samples per call.

Goal: a local MCP server, run on the owner's Mac (macOS, Apple Silicon), that lets
Claude Code / Claude Desktop talk to an **OBDLink CX** OBD-II adapter over Bluetooth LE.
Read-only by default. Nobody building this has access to the real adapter or a car,
so everything must be testable against a built-in simulator, and the real-hardware
path must be defensive, well logged, and easy to debug on first contact.

Python >= 3.11. Runtime deps: `mcp>=2,<3` (official SDK, v2 API: `from mcp.server.mcpserver import MCPServer`;
`mcp.server.fastmcp` no longer exists) and `bleak>=3,<4`. Check the INSTALLED package
APIs in `.venv` before using them; do not rely on memory of older versions.

Run tests with: `.venv/bin/python -m pytest -q` (asyncio_mode=auto, `src` on pythonpath).

## Verified facts about the OBDLink CX (from the vendor's developer notes)

Source: https://support.obdlink.com/support/solutions/articles/43000746707-obdlink-cx-adapter-notes

- BLE only (Bluetooth 5.1 LE). No Classic Bluetooth, so no serial port ever appears.
- Custom "UART" GATT service: `0000FFF0-0000-1000-8000-00805F9B34FB`
  - Notify (adapter -> host): `0000FFF1-0000-1000-8000-00805F9B34FB`
  - Write / write-without-response (host -> adapter): `0000FFF2-0000-1000-8000-00805F9B34FB`
- Max MTU 247 bytes; the negotiated MTU may be lower. Data longer than (MTU - overhead)
  must be chunked. Adapter does NOT support queued (long) writes. Vendor sample waits
  for the write response before sending the next chunk.
- Bonding is only open for the first 5 minutes after the adapter powers on. BLE link
  encryption is always used. Pairing is triggered by subscribing to FFF1 or writing FFF2.
  Legacy PIN (older BLE stacks) is 123456.
- STN-family interpreter chip: ELM327 `AT` command set plus `ST` commands.
- Protocols: ISO 15765 (CAN, pins 6/14), ISO 11898 raw CAN, SAE J1939, ISO 9141, ISO 14230 (KWP).
- Operating current 55 mA, sleep < 2 mA.

Unverified (treat as assumptions, make configurable, log clearly):
- Advertised local name (probably contains "OBDLink"). Whether FFF0 is in the advertisement.
- Whether more than one central can connect at once (assume one).

Target cars are CAN (ISO 15765-4, 11-bit 500k typical). Full support for CAN 11-bit and
29-bit is required. Non-CAN protocols: best effort, clearly marked.

## Package layout and ownership

```
src/obdlink_cx_mcp/
  __init__.py            (exists)
  transport.py           AGENT A
  sim.py                 AGENT A
  elm.py                 AGENT A
  obd/__init__.py        AGENT B
  obd/pids.py            AGENT B
  obd/dtc.py             AGENT B
  obd/vehicle.py         AGENT B
  obd/uds.py             AGENT B
  safety.py              AGENT C
  service.py             AGENT C
  server.py              AGENT C
  cli.py                 AGENT C
tests/test_transport*.py, test_sim*.py, test_elm*.py     AGENT A
tests/test_pids*.py, test_dtc*.py, test_vehicle*.py, test_uds*.py   AGENT B
tests/test_safety*.py, test_service*.py, test_server*.py, test_cli*.py   AGENT C
pyproject.toml, README.md    AGENT C (A and B: do not edit; report needed changes)
```

Only edit files you own. If the contract below is wrong or insufficient, deviate
minimally and REPORT the deviation in your final message.

## Module contracts

### transport.py (Agent A)

```python
CX_SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
CX_NOTIFY_UUID  = "0000fff1-0000-1000-8000-00805f9b34fb"
CX_WRITE_UUID   = "0000fff2-0000-1000-8000-00805f9b34fb"

class TransportError(Exception): ...
class TransportTimeout(TransportError): ...
class TransportNotConnected(TransportError): ...

@dataclass(frozen=True)
class AdapterAdvert:
    address: str          # on macOS this is a CoreBluetooth UUID, not a MAC
    name: str | None
    rssi: int | None
    advertises_cx_service: bool

class Transport(ABC):
    name: str                                  # human readable, e.g. "ble:OBDLink CX (UUID)" / "sim"
    async def open(self) -> None
    async def close(self) -> None              # idempotent
    @property
    def is_open(self) -> bool
    async def write(self, data: bytes) -> None # chunks as needed
    async def read_chunk(self, timeout: float) -> bytes   # next inbound bytes; raises TransportTimeout
    def drain(self) -> None                    # discard buffered inbound bytes

class BleTransport(Transport):
    def __init__(self, address: str | None = None, *, name_hint: str = "OBDLink",
                 scan_timeout: float = 10.0, connect_timeout: float = 30.0,
                 service_uuid=CX_SERVICE_UUID, notify_uuid=CX_NOTIFY_UUID, write_uuid=CX_WRITE_UUID): ...
    @staticmethod
    async def discover(timeout: float = 8.0, name_hint: str = "OBDLink") -> list[AdapterAdvert]
```

BleTransport requirements:
- If `address` is None: scan, pick the best match (advertises FFF0 or name contains
  `name_hint`, case-insensitive; strongest RSSI wins). Clear error if none or ambiguous info.
- Subscribe to notify char on open (this triggers OS pairing on macOS; bleak cannot call
  `pair()` on macOS, so do not depend on it). Error messages for connect/pair failures must
  tell the human what to do: unplug/replug the adapter (5-minute bonding window), ignition on,
  close other apps holding the BLE link (BimmerCode, OBDLink app), grant Bluetooth permission
  to the terminal / host app in macOS System Settings.
- Chunk writes to the usable payload size for the negotiated MTU; write WITH response and
  await each chunk. Detect disconnects (disconnected callback) and surface TransportNotConnected.
- Import bleak lazily or in a way that the module imports and all non-BLE tests run on
  Linux with no Bluetooth stack. BLE code must be unit-tested with a fake bleak client
  (dependency injection / monkeypatch), including chunking and notification reassembly.
- `logging.getLogger("obdlink_cx_mcp.transport")` with DEBUG hex dumps of every TX/RX chunk.
  Never log to stdout (stdout is the MCP stdio channel). Library code must not configure logging.

### sim.py (Agent A)

`SimTransport(Transport)` simulating an STN/ELM327 adapter plus a small CAN vehicle.

```python
@dataclass
class SimVehicle:  # sensible defaults for every field
    vin: str = "WA1ZZZ4M0HD000001"      # fake but 17 chars
    ignition_on: bool = True
    engine_running: bool = True
    stored_dtcs: list[str]  = ["P0301", "P0171"]
    pending_dtcs: list[str] = ["P0302"]
    permanent_dtcs: list[str] = ["P0301"]
    mil_on: bool = True
    ecus: ... engine at 7E8 (request 7E0), transmission at 7E9 (request 7E1)
    battery_voltage: float = 13.9
    uds_dids: dict  # e.g. {(0x7E0, 0xF190): vin bytes, (0x7E0, 0xF187): b"4M0907115C "}
class SimTransport(Transport):
    def __init__(self, vehicle: SimVehicle | None = None, *, chunk_size: int = 20, seed: int = 0): ...
    vehicle: SimVehicle
    tx_log: list[bytes]   # every command received, for tests
```

Must emulate faithfully enough to exercise the real code paths:
- AT/ST commands: ATZ, ATWS, ATD, ATE0/1 (echo really echoes), ATL0/1, ATS0/1, ATH0/1, ATSP x,
  ATDP, ATDPN, ATRV, ATI, AT@1, ATAT x, ATST xx, ATSH xxx, ATCRA [xxx], ATCAF0/1, ATFC*, STDI, STI,
  STSN. Unknown command -> `?`. Every response ends with `\r\r>` style prompt like a real ELM
  (prompt char `>`), honouring linefeed/echo/space/header settings.
- OBD services 01 (incl. supported-PID bitmaps 00/20/40, PID 01 monitor status, common PIDs
  with plausible values that vary over time deterministically from `seed`), 02 (freeze frame
  for the first stored DTC), 03, 07, 0A, 09 (PIDs 00, 02 VIN, 04 CALID, 0A ECU name), 04
  (clears stored+pending DTCs, MIL off, freeze frame; permanent DTCs stay).
- Multi-ECU answers (both ECUs answer 0100), ISO-TP multi-frame (VIN etc.) emitted as raw
  CAN frames with PCI bytes when headers are on, the way a real ELM327 prints them.
  With headers off, emulate the ELM327 formatted output (length line + `0:`/`1:` segments).
- UDS over physical addressing after `ATSH 7E0`: 0x22 for known DIDs, negative responses
  (7F 22 31) for unknown, 0x19 02 <mask> DTC read, 0x3E, 0x10. Also one "response pending"
  (7F xx 78) path that is followed by the real answer.
- Ignition off -> `UNABLE TO CONNECT` (or `NO DATA`) for OBD requests while ATRV still works.
- Unsupported PID -> `NO DATA`.
- Inbound data is delivered in small chunks (`chunk_size`) so reassembly is exercised.
- `SEARCHING...` line on the first request after ATSP0.

### elm.py (Agent A)

```python
class ElmError(Exception): ...
class ElmNoData(ElmError): ...            # "NO DATA"
class ElmNotConnectedToVehicle(ElmError): # "UNABLE TO CONNECT", "BUS INIT: ...ERROR", "NO DATA" during search
class ElmBusError(ElmError): ...          # CAN ERROR, BUS BUSY, BUS ERROR, FB ERROR, DATA ERROR, RX ERROR, BUFFER FULL, LV RESET, STOPPED, ERRxx ...
class ElmUnknownCommand(ElmError): ...    # "?"

@dataclass(frozen=True)
class EcuResponse:
    ecu: str                 # responder id as uppercase hex, "7E8" or "18DAF110"
    data: bytes              # reassembled service payload, ISO-TP PCI stripped. data[0] is the response SID (e.g. 0x41) or 0x7F
    @property is_negative -> bool   # data[0] == 0x7F
    @property nrc -> int | None

@dataclass(frozen=True)
class AdapterInfo:
    elm_id: str              # ATI text, e.g. "ELM327 v1.4b"
    device: str | None       # STDI text or None
    firmware: str | None     # STI text or None
    protocol_number: str | None   # ATDPN, e.g. "A6" or "6"
    protocol_name: str | None     # ATDP text
    voltage: float | None

class ElmSession:
    def __init__(self, transport: Transport, *, default_timeout: float = 5.0, protocol: str = "0"): ...
    transport: Transport
    info: AdapterInfo | None
    transcript: list[tuple[float, str, str]]   # (monotonic ts, "tx"|"rx", text) ring buffer, last ~500
    async def initialize(self) -> AdapterInfo  # reset + configure: echo off, linefeeds off, spaces off, headers on, protocol; read ids, voltage. Must NOT require the vehicle to answer.
    async def detect_protocol(self) -> AdapterInfo   # sends 0100, tolerates SEARCHING..., fills protocol fields; raises ElmNotConnectedToVehicle if the car does not answer
    async def command(self, text: str, timeout: float | None = None) -> list[str]   # raw response lines, echo and prompt stripped, empty lines dropped. Raises on transport errors only.
    async def at(self, text: str, timeout: float | None = None) -> str               # for AT/ST commands; joined text; raises ElmUnknownCommand on "?"
    async def request(self, hex_request: str, timeout: float | None = None) -> list[EcuResponse]  # OBD/UDS request; raises Elm* errors; reassembles ISO-TP per ECU; drops 7F xx 78 pending frames when a final answer follows
    async def set_header(self, header: str | None) -> None   # ATSH + matching receive filter; None restores functional addressing defaults (ATD-like state without losing settings)
    async def voltage(self) -> float | None
    @property is_can -> bool; header_bits -> int | None (11 or 29)
```

Rules:
- One command at a time (internal asyncio.Lock). Send `cmd + "\r"`, read until `>`.
- Before each command drain stale input. On timeout, send a bare `\r` to abort, drain, raise.
- Parsing must work with headers ON and spaces OFF (the state set by initialize()), for
  11-bit (`7E8` + PCI + data) and 29-bit (`18DAF110` + PCI + data) CAN, tolerate spaces if
  present, tolerate `SEARCHING...`, ignore flow-control frames, handle single/first/consecutive
  frames, out-of-order ECUs interleaved. Non-CAN protocols: best effort (3-byte header,
  trailing checksum), documented as untested.
- Never send anything on its own initiative other than what the method documents.
- Pure parsing logic lives in module-level functions (e.g. `parse_can_lines(lines, header_bits)`)
  so it is unit-testable without a transport.

### obd/ package (Agent B): pure functions, no I/O, no asyncio

Input convention: `payload` is always the reassembled service payload exactly as in
`EcuResponse.data` (first byte = response SID such as 0x41/0x42/0x43/0x47/0x4A/0x49/0x62/0x59/0x7F).

```python
# obd/pids.py
@dataclass(frozen=True)
class PidDef:
    pid: int; key: str        # snake_case stable key, e.g. "engine_rpm"
    description: str; unit: str; length: int   # data bytes
    decode: Callable[[bytes], float | int | str | dict | list]
PIDS: dict[int, PidDef]          # Mode 01 PIDs per SAE J1979; cover at least 0x01-0x5E commonly supported ones + 0xA6 odometer
PIDS_BY_KEY: dict[str, PidDef]
def resolve_pid(ref: str | int) -> PidDef     # accepts "engine_rpm", "0C", "0x0C", 12 ; raises KeyError with a helpful message
def decode_pid(pid: int, data: bytes) -> dict   # {"pid": "0C", "key":..., "description":..., "value":..., "unit":..., "raw": "1AF8"}; unknown pid -> value None with raw
def decode_supported_pids(base_pid: int, data: bytes) -> list[int]   # base 0x00, 0x20, 0x40, ...
def parse_mode01(payload: bytes) -> dict[int, bytes]    # payload starts 0x41; handles several PIDs in one response using known lengths
def parse_mode02(payload: bytes) -> dict[int, tuple[int, bytes]]  # payload starts 0x42; pid -> (frame_no, data)

# obd/dtc.py
def decode_dtc(b1: int, b2: int) -> str             # "P0301", "U0100", ...
def parse_dtcs(payload: bytes, *, can: bool = True) -> list[str]  # 0x43 / 0x47 / 0x4A; CAN form has a count byte; skip 0000 padding
def classify_dtc(code: str) -> dict   # {"system": "powertrain", "scope": "generic"|"manufacturer", "area": "..."} from the code structure per SAE J2012
def describe_dtc(code: str) -> str | None    # small curated table of generic codes. ONLY include definitions you are certain of; None otherwise
@dataclass(frozen=True) class MonitorStatus: mil_on: bool; dtc_count: int; ignition: "spark"|"compression"; monitors: dict[str, dict]  # name -> {"available": bool, "complete": bool}
def decode_monitor_status(data: bytes) -> MonitorStatus   # the 4 data bytes of PID 01 (or PID 41 layout)

# obd/vehicle.py   (Mode 09, payload starts 0x49)
def parse_vin(payload: bytes) -> str | None        # CAN form: 49 02 01 + 17 ASCII; tolerate padding / missing count byte
def parse_calibration_ids(payload: bytes) -> list[str]
def parse_cvns(payload: bytes) -> list[str]
def parse_ecu_name(payload: bytes) -> str | None
def decode_vin_basics(vin: str) -> dict            # WMI, model-year candidates, check-digit validity. No guessing of make/model beyond a tiny certain WMI table.

# obd/uds.py
NRC_NAMES: dict[int, str]
def describe_nrc(nrc: int) -> str
def parse_negative(payload: bytes) -> tuple[int, int] | None     # (rejected SID, NRC)
def parse_read_did(payload: bytes) -> tuple[int, bytes]          # payload starts 0x62 -> (did, data)
def format_did_data(data: bytes) -> dict    # {"hex":..., "ascii": printable-or-None, "uint": int if len<=4}
def parse_uds_dtcs(payload: bytes) -> list[dict]   # payload starts 0x59 0x02: [{"code": "P0301", "failure_type": "00", "status": 0x09, "status_flags": [...]}]
```

Accuracy matters more than coverage: every formula must match SAE J1979 / ISO 15031-5
(e.g. RPM = (256A+B)/4, MAF = (256A+B)/100 g/s, fuel trim = (A-128)*100/128 %). If unsure
about a PID's formula, leave it out or return raw only. Unit tests must use worked examples.

### safety.py, service.py, server.py, cli.py (Agent C), built after A and B land

Environment configuration (all optional):

| Variable | Default | Meaning |
|---|---|---|
| `OBDCX_SIM` | unset | `1` = use SimTransport instead of BLE |
| `OBDCX_ADDRESS` | unset | BLE address (CoreBluetooth UUID on macOS) to connect to |
| `OBDCX_NAME_HINT` | `OBDLink` | name substring used when scanning |
| `OBDCX_PROTOCOL` | `0` | ELM protocol number for ATSP (0 = auto, 6 = CAN 11/500) |
| `OBDCX_LOG_DIR` | `~/.obdlink-cx-mcp/logs` | JSONL transcript + debug log directory |
| `OBDCX_ALLOW_UDS_READ` | unset | `1` registers manufacturer read tools (UDS 0x22, 0x19) |
| `OBDCX_ALLOW_CLEAR` | unset | `1` registers the clear-codes tool |
| `OBDCX_ALLOW_RAW` | unset | `1` registers the raw command tool (still filtered) |

Safety policy (hard rules, enforced in `safety.py`, unit-tested exhaustively):
- Default surface is strictly read-only: OBD services 01, 02, 03, 07, 09, 0A only.
- Tools for disabled capabilities are NOT registered at all. `obd_status` reports which
  capabilities are off and which variable enables each.
- UDS read tier allows only: 0x22 ReadDataByIdentifier, 0x19 ReadDTCInformation,
  0x3E TesterPresent, 0x10 with sub-function 01 or 03.
- Never allowed, under any flag (no "write" tier exists in v1): 0x2E, 0x2F, 0x31, 0x34-0x37,
  0x3D, 0x11, 0x27, 0x28, 0x85, 0x14, 0x23, 0x2C, 0x3B, 0x30, 0x83-0x87, and anything not on an allowlist.
  The raw tool validates hex requests against an ALLOWLIST of service IDs (the read-only
  OBD services + UDS read tier; 0x04 never via raw), and AT/ST commands against an
  ALLOWLIST of harmless prefixes (no ATPP, no baud/BT/name/power-save/bootloader/firmware
  commands, no ATMA/STMA monitor floods). Normalise input first (strip spaces, case, reject
  non-hex, reject embedded `\r`/`\n`/`;` and multiple commands).
- Clearing codes (service 04): two-step. First call returns exactly what will be lost
  (stored/pending codes, freeze frame, readiness monitors reset, which can fail an emissions
  test until drive cycles complete) plus a one-time token valid 120 s. Second call with the
  token executes. Refuse if engine RPM > 0 is readable. Permanent codes are not cleared.
- All tool errors are returned as clear, actionable messages; no stack traces to the model.

MCP tools (names fixed; all return JSON-serialisable dicts; read tools carry readOnlyHint):
`obd_scan_adapters`, `obd_connect`, `obd_disconnect`, `obd_status`, `obd_vehicle_info`,
`obd_supported_pids`, `obd_read_live_data`, `obd_sample_live_data` (duration <= 60 s,
>= 0.2 s interval, returns per-PID min/max/mean + samples), `obd_read_dtcs` (stored, pending,
permanent per ECU, classification + description, MIL, readiness monitors),
`obd_read_freeze_frame`, and gated: `obd_uds_read_did`, `obd_uds_read_dtcs`,
`obd_explain_module_faults` (one module's identification and fault records, each code
interpreted offline per manufacturer profile as exact, candidate or unknown),
`obd_clear_dtcs`, `obd_send_raw`.

Server: stdio by default; optional streamable HTTP bound to 127.0.0.1 only (for the case
where the MCP host app lacks macOS Bluetooth permission and the server must run from a
terminal). Lazy connect: tools connect on first use and reconnect once on link loss.
One asyncio.Lock around the adapter. Nothing may print to stdout except the MCP protocol.

CLI (`obdlink-cx-mcp`): `serve [--transport stdio|http] [--port N] [--sim]`, `scan`,
`probe [--sim] [--debug]` (connect, print adapter ids, protocol, voltage, VIN, DTC counts and
the raw transcript: the first thing the owner runs on real hardware), `tools` (list
registered tools under current flags).
