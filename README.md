# obdlink-cx-mcp

[![Support this project on Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20this%20project-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/philj2)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A local MCP server that lets Claude (Claude Code or Claude Desktop on your Mac) talk to an
OBDLink CX OBD-II adapter over Bluetooth LE. Claude can read trouble codes, freeze frames,
live sensor data and vehicle information, and explain what it sees.

<p align="center">
  <a href="https://github.com/eusef/obdlink-cx-mcp/releases/download/v0.1.0/obdlink-cx-mcp-0.1.0.mcpb"><img alt="Download for Claude Desktop" height="56" src="https://img.shields.io/badge/Download%20for%20Claude%20Desktop-Apple%20Silicon%20Mac-D97757?style=for-the-badge&logo=claude&logoColor=white"></a>
</p>
<p align="center">
  Mac with Apple Silicon. Open the downloaded file to install it in
  <a href="https://claude.ai/download">Claude Desktop</a>, then follow
  <a href="#quick-start-claude-desktop">Quick start</a>.
  <a href="https://github.com/eusef/obdlink-cx-mcp/releases/latest">All releases</a>
</p>

Safety stance: read-only by default. Only allowlisted read-type diagnostic services are ever
transmitted, and only to diagnostic CAN ids. No write, coding, reset, security-access or
actuation service exists in any mode. Manufacturer (UDS) reads, clearing codes and a
filtered raw command tool exist, but each one is off until you turn it on with an
environment variable. UDS reads are always addressed to one ECU, never broadcast. Clearing
codes always takes two steps and an explicit confirmation. How an ECU reacts to a read
request is defined by its manufacturer; this server can only control what it sends.

## Why this is useful

A code reader hands you a code and stops. This hands Claude the car's diagnostic port, so
you can describe a problem and have it worked through with you.

- **Ask in plain language.** "Why is my check-engine light on?" or "Is my alternator
  charging?" instead of looking up PIDs and code tables.
- **One conversation, many reads.** Claude can read the codes, then the freeze frame, then
  sample the live values that would confirm or rule out a cause, and tell you what each
  result means and what it does not prove.
- **Reaches modules a generic reader cannot.** With UDS reads enabled it can identify and
  read fault records from manufacturer modules (infotainment, gateway, body) that the
  legislated OBD services do not cover.
- **Cannot change the car.** There is no write, coding, reset or actuator path in the
  code. Clearing codes is off by default and takes two steps when enabled.
- **Everything is logged.** Every byte sent and received is written to a local transcript
  you can watch live (see "Watch the adapter traffic").
- **Try it without a car.** A built-in simulator answers like an adapter plugged into a
  CAN car, so you can see the tools work before you buy or plug in anything.

### A real session

On a 2017 Audi Q7 whose MMI display would not rise, one conversation covered all of this:

1. No engine or transmission codes, no freeze frame, all readiness monitors complete.
2. Battery voltage with the engine off, then charging voltage with it running.
3. Fuel trims sampled over the warm-up, showing a steady lean correction at idle.
4. The infotainment main unit identified at request id 773, and four stored fault records
   read from it. A generic OBD reader shows none of these.

That session also found and fixed a real bug (multi-frame answers from manufacturer modules
stalled; see "Status").

## What you need

| Item | Notes |
|---|---|
| OBDLink CX adapter | Bluetooth LE. Other adapters are not supported: the transport is written for the CX's GATT service. |
| A Mac with Bluetooth | Developed and tested on macOS (Apple Silicon). Linux and Windows are untested. |
| Python 3.11 or newer | Only for Claude Code, the manual Claude Desktop setup and development (developed on 3.13). The Claude Desktop extension fetches its own. |
| Claude Code or Claude Desktop | Tested hosts: Claude Code started from a terminal, Claude Desktop with the server added to its config file, and the one-click Claude Desktop extension on an Apple Silicon Mac. |
| `jq` | Only for the optional live traffic viewer. |

## Quick start (Claude Desktop)

The easiest way in: install the Claude Desktop extension, plug in the adapter, and ask.
You need a Mac with Apple Silicon, [Claude Desktop](https://claude.ai/download), an OBDLink
CX, and an internet connection the first time the extension starts. On an Intel Mac or
with Claude Code, see "Connect to Claude Desktop" (manual setup) or "Connect to Claude
Code" instead.

### Install (once)

1. Download the extension file,
   [`obdlink-cx-mcp-0.1.0.mcpb`](https://github.com/eusef/obdlink-cx-mcp/releases/download/v0.1.0/obdlink-cx-mcp-0.1.0.mcpb)
   (or the newest one from the [Releases page](https://github.com/eusef/obdlink-cx-mcp/releases/latest)).
2. Double-click the downloaded file, or drag it onto the Claude Desktop window, and confirm the
   install. You can also use Settings > Extensions > Advanced settings > Install
   Extension.
3. Open Settings > Extensions and choose **OBDLink CX (OBD-II)**:
   - Leave **Adapter address (optional)** empty. The extension then uses the strongest OBDLink
     adapter in range.
   - Switch on **Allow manufacturer reads (UDS)** if you want Claude to read modules
     beyond the engine and transmission (infotainment, body, gateway) and explain their
     fault codes. These reads are read-only; leave it off if you only want standard OBD.
4. Quit Claude Desktop (Cmd-Q) and open it again.

### Start up (each time)

1. Plug the CX into the car's OBD port (usually under the dashboard on the driver's
   side) and turn the ignition on. The engine can be running or off.
2. Close any other app that may be connected to the adapter: the OBDLink app,
   BimmerCode, or a phone app nearby. The adapter accepts one Bluetooth connection at a
   time.
3. In a new Claude chat, ask: "Run obd_status." If macOS asks whether Claude may use
   Bluetooth, allow it. If it asks to pair with the adapter and wants a PIN, the vendor's
   PIN is `123456`. The first time after installing, Claude Desktop also has to download
   Python and the extension's dependencies, so the tools may take a while to appear; if
   they are still missing, quit and reopen Claude Desktop.
4. Check the answer: it should say the adapter is connected, show a battery voltage, and
   say the vehicle is responding.
5. Ask what you want to know, for example "What codes does my car have, and what do they
   mean?" or "Is my battery charging?".
6. When you are done, ask Claude to run `obd_disconnect`, so the adapter is free for
   another app, then unplug it.

If something does not connect:

| What you see | What to do |
|---|---|
| No OBDLink adapter found | Make sure it is plugged in and the ignition is on, and that no other app holds it. Then ask for `obd_status` again. |
| A pairing error, or "subscribing to adapter notifications failed" | The adapter only accepts a new pairing for 5 minutes after it powers up. Unplug it, plug it back in, and ask for `obd_status` again within 5 minutes. If macOS asks for a PIN, use `123456`. |
| The adapter answers but the vehicle does not | Turn the ignition on (or start the engine) and check the adapter is pushed fully into the port. |
| The UDS tools are missing | Switch on **Allow manufacturer reads (UDS)** in the extension's settings, then quit and reopen Claude Desktop. |
| Anything else | See "Troubleshooting" further down. |

## Quick start for developers (no car needed)

From a clone, with the built-in simulator:

```sh
git clone https://github.com/eusef/obdlink-cx-mcp.git
cd obdlink-cx-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/obdlink-cx-mcp probe --sim
```

The last command runs the full first-contact sequence against the built-in simulator and
should end with `PROBE OK`. Then:

1. Try it in Claude with the simulator: see "Connect to Claude Code" (simulator first).
   The Claude Desktop extension never runs the simulator.
2. Plug the adapter into the car and follow "First run on real hardware".
3. Register the real adapter and ask Claude something like "What codes does my car have,
   and what do they mean?".

## Status

> **Tested against the built-in simulator (1328 tests) and on one real car: a 2017 Audi Q7
> (CAN 11-bit, 500 kbit/s) through an OBDLink CX r1.7.1, firmware STN2310 v5.10.1, from
> Claude Code in iTerm on macOS. Claude Desktop was also tried on that Mac (Apple Silicon):
> with a config-file entry it reached the adapter over Bluetooth, and the one-click extension
> installed and started with its settings applied; no car was read through the extension.
> Nothing else has been tried on hardware.**

The adapter facts in this project come from the vendor's developer notes
(https://support.obdlink.com/support/solutions/articles/43000746707-obdlink-cx-adapter-notes).

Confirmed on that car:

| Behaviour | What was seen |
|---|---|
| The adapter advertises a name containing `OBDLink` and the `FFF0` service | `scan` listed `OBDLink CX` with `FFF0` |
| The adapter accepts one Bluetooth connection at a time | A second server process could not find the adapter while the first held it |
| `ATZ` resets only the command interpreter and keeps the Bluetooth link | `probe` passed the "initialize adapter" stage and carried on |
| Automatic protocol detection | `ISO 15765-4 (CAN 11/500)` |
| OBD reads | Codes (none stored), readiness, freeze frame (none stored), vehicle information, live data and sampling from two ECUs (7E8, 7E9) |
| UDS reads from an OBD ECU | `F190` (VIN) from 7E0, a multi-frame answer |
| `ATCRA 7XX` (wildcard receive filter) | A module addressed on 773 was heard on 7DD without a `response_id` |
| `ATCRA` with no argument restores the automatic receive filter | Both ECUs answered normal reads after a UDS read |
| The STN keeps listening after a "response pending" (`7F xx 78`) | The final answer arrived and was parsed |
| `obd_explain_module_faults` with the `audi-mlbevo-5f` profile | All six identifiers read, including the ASAM dataset on `F19E` and its version on `F1A2`. The four fault records and their statuses matched `obd_uds_read_dtcs`. Status bits the module does not support (availability mask `19`) came back as null. An unrecognised profile with header 773 read the same records, all `unknown` |
| A server started by Claude Code inherits the terminal's Bluetooth permission | Worked from Claude Code in iTerm |
| A server started by Claude Desktop gets macOS Bluetooth permission | Worked with the server added to Claude Desktop's config file |

Confirmed on the Mac, without the car: the Claude Desktop extension (`.mcpb`) installed by
double-click on an Apple Silicon Mac that has no `uv` installed, started, and `obd_status`
reported UDS reads enabled, as set in the extension's settings.

Found wrong on that car, and fixed:

| Assumption | What happened | Fix |
|---|---|---|
| The adapter's automatic ISO-TP flow control reaches a module that does not answer on request + 8 | The module on 773 (answers on 7DD) sent its first frame and stalled; every answer longer than one CAN frame failed with "Incomplete multi-frame response" | For 11-bit ids 700 to 7DE the server now sets the flow control id explicitly (`ATFCSH`, `ATFCSD 30 00 00`, `ATFCSM1`) and restores `ATFCSM0` afterwards. Verified on the car: identification and fault records from 773 read completely, and multi-frame reads from 7E0 still work after |

Still assumed, not yet seen on hardware. Each row says how a wrong assumption would show
up:

| Assumption | If it is wrong, you will see |
|---|---|
| Any character interrupts a busy STN and is discarded, and a leading space before `ATI` is ignored (both true for the ELM327 per its datasheet). After a timeout the server sends one space, then `ATI`, never an empty line | After one timeout, the next command also times out or returns garbage, or the debug log says the adapter did not answer the resync. |
| `ATTP h` (try protocol) works like `ATSP h` without saving it, when `OBDCX_PROTOCOL` is not `0` | With a fixed protocol, `probe` fails at the "initialize adapter" stage. |
| 29-bit headers work as `ATCP` + 3-byte `ATSH`, and `X` wildcards work in `ATCRA` | UDS reads on a 29-bit CAN car get no answer. |
| A car that goes quiet after the protocol was detected answers `NO DATA` or a bus error | Reads report a misleading error instead of "vehicle not answering". |
| Non-CAN protocols (ISO 9141, KWP2000, J1850) parse correctly | Garbled or missing values on older non-CAN cars. CAN cars (most cars from 2008 on) are the target. |
| Claude Code accepts a plain `http://` loopback URL | `claude mcp add --transport http` fails or the server shows as failed in `/mcp`. |
| Clearing codes and the raw command tool behave on a car as they do in the simulator | Neither has been enabled on hardware yet. |

### Known issues

| Issue | Effect | Workaround |
|---|---|---|
| PID 56 (long term secondary O2 trim) is decoded as two bytes; the test car sends one | That PID returns "expected 2 data bytes, got 1" with the raw byte | Decode the raw byte by hand: (value - 128) x 100 / 128 percent |
| After reconnecting the server in Claude Code, the previous server process can keep running and keep the Bluetooth link (seen once) | The new server reports "Adapter ... was not found" | Call `obd_disconnect` before reconnecting, or quit the older `obdlink-cx-mcp serve` process |

## Install

Requires Python 3.11 or newer.

```sh
git clone https://github.com/eusef/obdlink-cx-mcp.git
cd obdlink-cx-mcp
```

With uv (https://docs.astral.sh/uv/):

```sh
uv venv
uv pip install -e .
```

With plain pip:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
```

Either way you get the executable `.venv/bin/obdlink-cx-mcp`. Check it:

```sh
.venv/bin/obdlink-cx-mcp probe --sim
```

This runs the full first-contact sequence against the built-in simulator and should end
with `PROBE OK`.

## First run on real hardware

Do this from Terminal or iTerm, not from Claude.

1. Plug the CX into the car's OBD port and turn the ignition on (engine running is fine).
2. Close BimmerCode, the OBDLink app and any other app that may hold the adapter. Assume
   the adapter accepts one Bluetooth connection at a time.
3. The adapter only accepts new pairing (bonding) during the first 5 minutes after it
   powers on. If pairing fails later, unplug the adapter, plug it back in, and try again
   within 5 minutes. If macOS asks for a PIN, the vendor's legacy PIN is `123456`.
4. Run `obdlink-cx-mcp scan` (use the full path to `.venv/bin/obdlink-cx-mcp` if the venv
   is not active).
5. macOS will ask to allow Bluetooth for your terminal app. Allow it. You can check it
   later in System Settings > Privacy & Security > Bluetooth. A terminal without this
   permission can make the process die with `SIGABRT` ("Abort trap: 6") instead of
   showing an error. This is documented bleak/macOS behaviour: the Bluetooth permission is
   inherited from the terminal app. After you grant it, quit and reopen the terminal.
6. Run `obdlink-cx-mcp probe --debug`. It prints each stage as it goes: scan, connect,
   pair and subscribe, initialize, adapter ids, battery voltage, protocol detection, VIN
   and code counts. `--debug` also prints every Bluetooth chunk to stderr.
7. A good probe ends with `PROBE OK`, shows an `ELM327 v...` id, an OBDLink device id,
   a battery voltage, a protocol such as `ISO 15765-4 (CAN 11/500)`, your VIN and the
   number of stored, pending and permanent codes. If a stage fails, the probe prints the
   exact error with hints, the last adapter transcript and the log file paths. Keep that
   output: it is the fastest way to debug.
8. Set `OBDCX_ADDRESS` to the address `scan` printed. On macOS this is a CoreBluetooth UUID
   that is specific to your Mac (not a MAC address), so an address from another computer
   will not work. Without `OBDCX_ADDRESS` the server scans and picks the strongest match
   each time it connects.

## Connect to Claude Code

The Claude Code syntax is `claude mcp add [options] <name> -- <command> [args...]`.
`--env KEY=value` passes an environment variable (one `--env` per variable). Put another
option such as `--transport stdio` between the last `--env` and the server name.
`--scope user` makes the server available in all your projects (the default scope, local,
is the current project only).

Replace `/ABSOLUTE/PATH/TO/obdlink-cx-mcp` with the real folder.

Simulator first (no car needed):

```sh
claude mcp add --scope user --env OBDCX_SIM=1 --transport stdio obdlink-cx-sim \
  -- /ABSOLUTE/PATH/TO/obdlink-cx-mcp/.venv/bin/obdlink-cx-mcp serve
```

Real adapter:

```sh
claude mcp add --scope user --env OBDCX_ADDRESS=YOUR-ADAPTER-UUID --transport stdio obdlink-cx \
  -- /ABSOLUTE/PATH/TO/obdlink-cx-mcp/.venv/bin/obdlink-cx-mcp serve
```

To enable optional capabilities, add more `--env` options, for example
`--env OBDCX_ALLOW_CLEAR=1`.

Manage it with `claude mcp list`, `claude mcp get obdlink-cx` and
`claude mcp remove obdlink-cx`. Inside a Claude Code session, `/mcp` shows the server
status. Then ask something like "What codes does my car have, and what do they mean?".

Recommended host: Claude Code started from a terminal that already has Bluetooth
permission. The server runs as a child process of Claude Code, which runs in your terminal,
and inherits the terminal's permission (confirmed with iTerm).

After changing the server's environment variables, reconnect it from `/mcp`. Call
`obd_disconnect` first so an older server process is not left holding the Bluetooth link.

## Connect to Claude Desktop

### One-click install (extension)

The repository builds a Claude Desktop extension (an MCP Bundle, `.mcpb`), so nobody has to
clone the code or edit JSON. It needs a Mac with Apple Silicon: some dependencies ship no
prebuilt Intel versions, and the extension never compiles code on the user's Mac (it runs
`uv run --frozen --no-build`). On an Intel Mac, use the manual setup below.

Install and start-up steps are in "Quick start (Claude Desktop)" at the top.

The first start needs an internet connection: Claude Desktop uses `uv` to fetch Python and
the exact dependency versions pinned in `uv.lock`. Clearing codes and raw commands cannot be
switched on from the extension. The adapter takes one Bluetooth connection, so do not also
keep a manual `obdlink-cx` entry (below) or a Claude Code registration connected at the same
time; call `obd_disconnect` in the other app first.

To build the extension from a clone (Node.js required; the files to leave out are listed in
`.mcpbignore`):

```sh
npx @anthropic-ai/mcpb validate manifest.json
npx @anthropic-ai/mcpb pack . obdlink-cx-mcp-0.1.0.mcpb
```

Keep `version` in `manifest.json` equal to the one in `pyproject.toml`; a test checks it.
After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`, so the
extension installs the versions you tested. Nothing is built on the user's Mac:
`[tool.uv] package = false` makes uv install only the pinned dependencies, and
`server/main.py` imports the package from `src/`.

### Manual setup (config file)

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` and add the server
under `mcpServers`, with absolute paths:

```json
{
  "mcpServers": {
    "obdlink-cx": {
      "command": "/ABSOLUTE/PATH/TO/obdlink-cx-mcp/.venv/bin/obdlink-cx-mcp",
      "args": ["serve"],
      "env": {
        "OBDCX_ADDRESS": "YOUR-ADAPTER-UUID"
      }
    }
  }
}
```

Use `"env": {"OBDCX_SIM": "1"}` to try the simulator first. Restart Claude Desktop after
editing the file.

A server started this way got macOS Bluetooth permission on the test Mac. If yours dies on
its first Bluetooth use, add Claude under System Settings > Privacy & Security > Bluetooth,
or run the server in HTTP mode from a terminal (below), or use Claude Code.

## HTTP mode (loopback only)

Use this when the app that hosts MCP servers cannot get Bluetooth permission. The server
runs in your terminal (which has the permission) and the client connects over HTTP on
your own machine.

```sh
obdlink-cx-mcp serve --transport http --port 8765
```

The MCP endpoint is `http://127.0.0.1:8765/mcp`. The server refuses any host other than
`127.0.0.1`, `localhost` or `::1`, and it rejects requests whose `Host` header is not a
loopback name (DNS-rebinding protection). For Claude Code:

```sh
claude mcp add --transport http obdlink-cx http://127.0.0.1:8765/mcp
```

Unverified: whether Claude Code accepts a plain `http://` loopback URL here.

## Tools

| Tool | What it does | Gated by |
|---|---|---|
| `obd_status` | Start here. Connects, reports adapter ids, protocol, battery voltage, whether the car answers (MIL, code count), enabled capabilities, log paths. | always on |
| `obd_scan_adapters` | Scans for adapters over Bluetooth LE. | always on |
| `obd_connect` | Connects to the configured adapter or a given address. | always on |
| `obd_disconnect` | Releases the Bluetooth link so another app can use the adapter. | always on |
| `obd_vehicle_info` | VIN with a structural decode, calibration IDs, CVNs, ECU names. | always on |
| `obd_supported_pids` | Live-data PIDs each ECU supports. | always on |
| `obd_read_live_data` | Reads up to 16 PIDs once (by key such as `engine_rpm` or hex such as `0C`). | always on |
| `obd_sample_live_data` | Samples numeric PIDs for up to 60 s (interval at least 0.2 s), with min, max and mean. At most 8 distinct PIDs per call, duplicates sampled once, at most 600 stored samples in total (fewer rounds when needed, said in the notes). Non-numeric PIDs (monitor status, fuel system status...) are not sampled; read them with `obd_read_live_data`. | always on |
| `obd_read_dtcs` | Stored, pending and permanent codes per ECU, MIL, readiness monitors. | always on |
| `obd_read_freeze_frame` | The freeze frame: trigger code and conditions when it was set. | always on |
| `obd_uds_read_did` | Manufacturer read (UDS 0x22) from one ECU, for example DID `F190`. `session="extended"` sends `10 03` first and `10 01` after; see the note below the table. | `OBDCX_ALLOW_UDS_READ=1` |
| `obd_uds_read_dtcs` | Codes from one ECU via UDS 0x19 02, including body and chassis modules. Each code is identified by `dtc_hex`, the raw 3-byte value (for example `030100`); `sae_style_code` (for example `P0301`) is only an SAE-style rendering, because UDS DTC numbering is manufacturer defined unless the ECU reports SAE format. No generic descriptions are attached; look the codes up in the manufacturer's documentation. | `OBDCX_ALLOW_UDS_READ=1` |
| `obd_explain_module_faults` | One call for "which faults are active in this module, and what do they mean?". Reads the module's identification and fault records for a profile (manufacturer, platform, ECU family), reports each raw code and its status, and looks it up in an offline dictionary (`exact`, `candidate` or `unknown`, with source and reason). See [Explaining module faults](#explaining-module-faults). | `OBDCX_ALLOW_UDS_READ=1` |
| `obd_clear_dtcs` | Clears stored and pending codes, in two steps. | `OBDCX_ALLOW_CLEAR=1` |
| `obd_send_raw` | One filtered raw command (read-only adapter queries and allowlisted requests). | `OBDCX_ALLOW_RAW=1` |

`obdlink-cx-mcp tools` lists the tools registered under your current environment.

UDS sessions: `session="extended"` sends `10 03`, which means "extended diagnostic session"
in UDS (ISO 14229). On non-UDS diagnostic dialects such as GMLAN the same bytes can mean
something else, so only use it on vehicles that speak UDS.

### Explaining module faults

`obd_explain_module_faults` reads one module and keeps two things apart: what the ECU
reported, and what a diagnostic reference says the code means.

Audi 5F infotainment (MMI main unit) on an MLB evo car such as the Q7 4M, with
`OBDCX_ALLOW_UDS_READ=1`:

```json
{"profile": "audi-mlbevo-5f"}
```

The profile supplies the address (request 773, reply 7DD), the code format and the
identification DIDs to read: part number `F187`, software version `F189`, hardware number
`F191`, system name `F197`, and the ASAM dataset `F19E` and its version `F1A2`. All six were
read from the test car. A refused identifier is reported as missing, not as a failed read.

Each fault carries:

| Field | Meaning |
|---|---|
| `raw_code` | The 3-byte code as sent, leading zeros kept (`000214`) |
| `native_subcode` | The manufacturer's subcode when the profile's format has one; null for Audi, where all three bytes are the code |
| `status`, `status_flags` | Status byte and each ISO 14229 flag; null when the ECU says it does not support that bit |
| `currently_failing`, `confirmed` | testFailed and confirmedDTC, reported separately (true, false or null) |
| `interpretation` | `exact`, `candidate` or `unknown`, with the source cited and the reason |

`exact` means the code is in a source for this profile and code format, and every ECU
identifier that source requires was read and matches. `candidate` means the code was found
but a required identifier is missing or different, or the source names no criteria.
`outcome` separates `read_unsupported` (the module refuses 19 02), `read_failed` (no answer,
another refusal or a garbled reply), `no_faults`, `faults_with_unknown_codes` and
`faults_interpreted`. `coverage.module_read` (identification and fault read) and
`coverage.definitions` (dictionary version, sources, counts per match) are reported
separately.

The bundled dictionary, `src/obdlink_cx_mcp/obd/fault_definitions.json`, ships with no
definitions: only definitions with documented redistribution rights may be bundled, and
the loader refuses a source without them. Until a source is added, every code comes back
`unknown` with its raw value and status intact.

**Adding a second manufacturer profile** (for example BMW):

1. Add a `FaultProfile` to `PROFILES` in `src/obdlink_cx_mcp/obd/faults.py`: an id such as
   `bmw-g05-headunit`, manufacturer, platform, ECU family, request and reply ids, code
   format, and the DIDs for the identifiers its sources need (part number, software
   version, calibration id...). Set `third_byte_is_subcode=True` if the format's third byte
   is a separate subcode.
2. Add a source to `fault_definitions.json`, only if you have the right to redistribute
   its definitions:

   ```json
   {"id": "bmw-headunit-example", "title": "Example source", "version": "1",
    "profile": "bmw-g05-headunit", "code_format": "iso14229_3byte",
    "redistribution": {"permitted": true, "basis": "licence or permission, with a link"},
    "applies_to": {"part_number": ["1234567"], "software_version": ["010203"]},
    "definitions": {"0A0001": "Text of the definition"}}
   ```

   `applies_to` lists the identifiers an exact match needs and the values the source
   covers. Codes are 6 hex digits. Sources are used only for their own profile, so the same
   code can mean different things under different profiles.
3. Add tests with synthetic codes and definitions, as in `tests/test_faults.py`.

## Safety model

Tools for disabled capabilities are not registered at all, so Claude never sees them.
`obd_status` reports which capabilities are off and which variable enables each one.

What is enforced, in `safety.py` (table driven and unit tested):

- Only allowlisted read-type diagnostic services are ever transmitted (the tiers below).
- Only to diagnostic CAN ids. Requests: 11-bit 7E0 to 7E7 (the legislated OBD ECU ids) and
  700 to 7DE (the common manufacturer diagnostic range, for example VW/Audi modules such as
  713 or 714), plus the functional broadcast id 7DF; 29-bit 18DAxxF1 (physical) and
  18DB33F1 (functional). Everything below 700 and above 7E7 (other than 7DF) is refused,
  because those ids carry normal vehicle control messages or ECU responses. Response
  filters: 11-bit 700 to 7FF, 29-bit 18DAF1xx. The id must have the same width as the
  car's CAN protocol (11 or 29 bit); on an unknown or non-CAN protocol, header-addressed
  requests are refused.
- Without a `response_id`, an ECU on 7E0 to 7E7 is heard on request + 8, a 29-bit ECU on
  18DAF1xx, and a module on 700 to 7DE on any id from 700 to 7FF (only the addressed module
  answers a physical request; the result reports the id it answered on).
- UDS services only with physical addressing (one ECU). The functional ids 7DF and
  18DB33F1, and the default broadcast, are only used for the read-only OBD services.
- Clearing codes only through the two-step flow below.
- No write, coding, reset, security-access or actuation service exists in any mode.
- The only other frames sent to the vehicle are ISO-TP flow control frames, which a
  receiver must send to get the rest of a multi-frame answer. The adapter sends them
  itself; for modules on 700 to 7DE the server tells it to address them to the module
  being read (`30 00 00`: continue, no block limit, no delay). They carry no diagnostic
  service.

How an ECU reacts to a read request is defined by its manufacturer; the server controls what
is sent, not how a given module responds to it.

| Tier | Allows | Enabled by |
|---|---|---|
| Read-only OBD (default) | OBD services 01, 02, 03, 06, 07, 09, 0A | always on |
| UDS reads | 0x22 ReadDataByIdentifier, 0x19 ReadDTCInformation, 0x3E00 TesterPresent, 0x1001 and 0x1003 session control, physically addressed only | `OBDCX_ALLOW_UDS_READ=1` |
| Clear codes | OBD service 04, only through the two-step `obd_clear_dtcs` flow | `OBDCX_ALLOW_CLEAR=1` |
| Raw commands | One allowlisted command per call: read-only adapter queries (`ATI`, `AT@1`, `AT@2`, `ATRV`, `ATDP`, `ATDPN`, `ATIGN`, `ATCS`, `ATPPS`, `STDI`, `STI`, `STSN`) and requests from the tiers above (never service 04). The optional header follows the CAN id rules above; UDS requests need a physical header | `OBDCX_ALLOW_RAW=1` |

Only the exact value `1` enables a capability.

Never possible, under any setting: writing data (0x2E), I/O control and actuator tests
(0x2F, service 08), routines (0x31), downloads and uploads (0x34 to 0x37), memory reads and
writes (0x23, 0x3D), ECU reset (0x11), security access (0x27), communication control
(0x28), DTC setting control (0x85), UDS clear (0x14), the programming session (0x1002) and
every other service that is not on an allowlist. Raw input is normalised and checked first:
line breaks, semicolons and control characters are refused, so one call is exactly one
command. Adapter settings (protocol, headers, baud rate, Bluetooth, sleep, firmware) cannot
be changed through the raw tool.

Clearing codes, step by step:

1. Claude calls `obd_clear_dtcs` with no arguments. Nothing is cleared. The server reads
   the codes and returns exactly what would be cleared, what is lost, and a one-time token
   valid for 120 seconds. It refuses if the engine is running (rpm above 0).
2. Claude shows this to you and asks. Only after you agree does it call again with the
   token. The server cannot check that you agreed: the token only proves step 1 ran
   first. Your consent is enforced by your client's tool approval prompt, so do not
   auto-approve `obd_clear_dtcs`. The server checks the token, checks the engine is still off and that the codes
   have not changed, sends service 04 exactly once, then reads the codes again and reports
   before and after.

What clearing costs: the freeze frame is erased, and all readiness monitors reset to
incomplete. Until enough drive cycles complete them again, the car can fail an emissions or
inspection test. Permanent codes are not cleared; the ECU removes them itself once it sees
the fault is fixed. Clearing never fixes a fault. The clear is never retried automatically
and never interrupted: if the adapter's answer is late, the server keeps listening for a
further grace period without sending anything. If the link drops or no answer arrives, the
server says the outcome is unknown and asks for a fresh read; the adapter is resynchronised
and re-initialised on the next call. The server never sends an empty line to the adapter
(on an ELM327 an empty line repeats the previous command).

## Configuration

All variables are optional.

| Variable | Default | Meaning |
|---|---|---|
| `OBDCX_SIM` | unset | `1` uses the built-in simulator instead of Bluetooth |
| `OBDCX_ADDRESS` | unset | Adapter address from `scan` (a CoreBluetooth UUID on macOS) |
| `OBDCX_NAME_HINT` | `OBDLink` | Name substring used when scanning |
| `OBDCX_PROTOCOL` | `0` | ELM protocol number (`0` automatic, `6` CAN 11-bit 500k, `7` CAN 29-bit 500k). `0` is set with `ATSP0`; any other value with `ATTP` (try protocol), which is not saved in the adapter's memory |
| `OBDCX_LOG_DIR` | `~/.obdlink-cx-mcp/logs` | Transcript and debug log folder |
| `OBDCX_ALLOW_UDS_READ` | unset | `1` registers the UDS read tools |
| `OBDCX_ALLOW_CLEAR` | unset | `1` registers the clear-codes tool |
| `OBDCX_ALLOW_RAW` | unset | `1` registers the raw command tool |

Logs, in `OBDCX_LOG_DIR`:

- `transcript-<date>-<time>-<pid>.jsonl`: one file per server run (and per `probe`). Each
  line has the wall-clock time, the tool or operation name, and either the text sent
  (`tx`) or received (`rx`), or an operation event (start, end, error, reconnect).
- `debug.log`: rotating debug log (2 MB, 3 backups) with every Bluetooth chunk and the
  traceback of any unexpected error.

Transcripts contain your VIN. They stay on your local disk; nothing is uploaded.

### Watch the adapter traffic

To see what is being sent to and received from the adapter while Claude works, run this in
a second terminal:

```sh
bash scripts/watch-obd.sh
```

It follows the newest transcript and prints one line per command (`TX`), reply (`RX`) and
tool start or end. It is read-only and needs `jq`. The server starts a new transcript each
time it starts, so run it again after a reconnect.

In stdio mode nothing but MCP protocol messages is written to stdout. Warnings go to
stderr.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| The process exits with `SIGABRT` or "Abort trap: 6" on first Bluetooth use | The terminal (or host app) has no Bluetooth permission | Allow it in System Settings > Privacy & Security > Bluetooth, quit and reopen the terminal |
| `scan` finds nothing | Adapter not powered, another app holds it, or its name does not contain `OBDLink` | Ignition on, close other apps, run `scan --all` and set `OBDCX_ADDRESS` |
| "subscribing to adapter notifications failed" or pairing errors | The 5-minute bonding window has passed, or an old pairing is stale | Unplug and replug the adapter and connect within 5 minutes. If it is listed under System Settings > Bluetooth, remove it there. If it does not appear there, unplug and replug the adapter and turn the Mac's Bluetooth off and on (unverified) |
| "Adapter ... was not found" with an address | A previous failed attempt or another app still holds the connection, or the address came from another Mac | Quit other apps using the adapter or turn Bluetooth off and on; otherwise run `scan` on this Mac and use its address |
| "The adapter is reachable ... but the vehicle is not answering" | Ignition off, or adapter not fully seated | Turn the ignition on, reseat the adapter, retry |
| Timeouts | Weak link, or one of the unverified STN behaviours above | Run `probe --debug` and read the transcript |
| UDS read: "No ECU answered at header ..." | Wrong header, or the ECU answers on an id other than the default | Pass `response_id` (the +8 rule only holds for 7E0 to 7E7) |
| "Incomplete multi-frame response" from a module on 700 to 7DE | The module did not get a flow control frame (see "Status") | Update to a version with the flow control fix. If it still happens, keep the transcript and open an issue |
| "Adapter ... was not found" right after reconnecting the server in Claude Code | The previous server process is still running and holds the link | Quit the older `obdlink-cx-mcp serve` process. Next time call `obd_disconnect` before reconnecting |
| "Refused: header ... is not a diagnostic request id" | The id is outside the diagnostic ranges | Use 7E0 to 7E7, 700 to 7DE, or 18DAxxF1 (see "Safety model") |
| The UDS, clear or raw tools are missing | The capability is off | Add the `OBDCX_ALLOW_...=1` variable to the server config and restart it |
| `/mcp` in Claude Code shows the server as failed | Wrong path, or the venv was moved | Run the exact command from the config in a terminal and read the error |
| A code has `description: null` | Not in the built-in generic table (always for manufacturer codes) | Expected; Claude interprets the code from its structure and documentation |

## Development

```sh
uv pip install -e ".[dev]"          # or: .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q        # whole suite, a few seconds
.venv/bin/ruff check src tests
obdlink-cx-mcp serve --sim           # MCP over stdio against the simulator
obdlink-cx-mcp probe --sim           # first-contact sequence against the simulator
```

The suite includes real subprocess smoke tests: one starts `python -m obdlink_cx_mcp serve
--sim` and speaks MCP over stdio, one does the same over HTTP on loopback.

Layout:

| Path | Role |
|---|---|
| `docs/SPEC.md` | The original build contract, kept for reference (the code and this README are authoritative) |
| `scripts/watch-obd.sh` | Live view of the adapter transcript |
| `src/obdlink_cx_mcp/transport.py` | Bluetooth LE byte pipe (bleak), chunking, reconnect hints |
| `src/obdlink_cx_mcp/sim.py` | Simulated adapter and CAN car |
| `src/obdlink_cx_mcp/elm.py` | ELM327/STN command session and response parsing |
| `src/obdlink_cx_mcp/obd/` | Pure decoders: PIDs, DTCs, vehicle info, UDS |
| `src/obdlink_cx_mcp/safety.py` | The safety policy (allowlists, input checks, clear tokens) |
| `src/obdlink_cx_mcp/service.py` | Connection, locking, reconnect, transcript, every operation |
| `src/obdlink_cx_mcp/server.py` | MCP tool registration and error handling |
| `src/obdlink_cx_mcp/cli.py` | `serve`, `scan`, `probe`, `tools` |
| `src/obdlink_cx_mcp/obd/faults.py`, `obd/fault_definitions.json` | Fault profiles, the offline dictionary and matching for `obd_explain_module_faults` |
| `manifest.json`, `.mcpbignore`, `server/main.py`, `src/obdlink_cx_mcp/mcpb.py` | The Claude Desktop extension: manifest, files left out of the bundle, entry point, and the launcher that maps the extension's settings to the server's environment |

Where to extend:

- New live-data PIDs: add a `PidDef` to `_DEFS` in `obd/pids.py` with the SAE J1979
  formula, plus a unit test with a worked example. If you are not sure of a formula, leave
  the PID out; unknown PIDs still come back as raw hex.
- DTC descriptions: add generic codes to `_build_descriptions()` in `obd/dtc.py`. Only add
  definitions you are certain of; manufacturer codes stay without a description.
- Manufacturer DIDs: read them with `obd_uds_read_did`. There is no name table for DIDs
  yet; one would belong in `obd/uds.py`.
- Manufacturer fault codes: `obd_uds_read_dtcs` returns raw 3-byte codes.
  `obd_explain_module_faults` looks them up in the offline dictionary, which bundles only
  definitions with documented redistribution rights; see
  [Explaining module faults](#explaining-module-faults) to add a profile or a source.
- New services: add them to the tables in `safety.py` only if they are read-only, and add
  tests. Do not add a write tier.

## Notes for VW and Audi

Seen on the 2017 Audi Q7 test car; other models and years may differ:

| Module | Request id | Answers on | Notes |
|---|---|---|---|
| Engine | 7E0 | 7E8 | Legislated OBD id |
| Transmission | 7E1 | 7E9 | Legislated OBD id |
| Infotainment main unit (address 5F) | 773 | 7DD | Needs `OBDCX_ALLOW_UDS_READ=1`. Identification (`F187`, `F189`, `F191`, `F197`, ASAM dataset `F19E`, ASAM version `F1A2`) and fault records read in the default session |

## Support

If this saved you a trip to the dealer, you can support the work on Ko-fi:
https://ko-fi.com/philj2

Bug reports are most useful with the transcript of the failing call (remove your VIN
first) and the adapter and vehicle model.

## License

MIT. See [LICENSE](LICENSE).

This software talks to a vehicle's diagnostic port. It is provided without warranty; you
use it on your own vehicle at your own risk.
