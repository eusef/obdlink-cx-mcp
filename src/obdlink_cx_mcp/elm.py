"""ELM327/STN command session and response parsing.

`ElmSession` sends one command at a time over a `Transport`, reads up to the ``>``
prompt, and turns OBD/UDS responses into `EcuResponse` objects. All parsing is done by
pure module-level functions so it can be tested without a transport.

Comments marked ``UNVERIFIED:`` describe ELM/STN behaviour assumed from the ELM327
datasheet and common practice but not yet confirmed on a real OBDLink CX. They are
the first places to look when something misbehaves on hardware.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace

from . import safety
from .transport import Transport, TransportTimeout

log = logging.getLogger("obdlink_cx_mcp.elm")

PROMPT = b">"
SEARCH_TIMEOUT = 30.0  # automatic protocol search can take 10+ s on some cars
INTERRUPT_WAIT_S = 1.0  # after the interrupting space: wait this long for a prompt
RESYNC_TIMEOUT_S = 2.0  # then wait this long for the prompt after the resync command
RESYNC_COMMAND = "ATI"  # harmless: only prints the version string
TRANSCRIPT_LIMIT = 500
# ISO-TP flow control frame data: 30 = continue to send, 00 = no block limit, 00 = no
# minimum separation time between consecutive frames.
_FLOW_CONTROL_CONTINUE = "300000"

_PROTOCOL_RE = re.compile(r"A?[0-9A-C]")
_HEX_RE = re.compile(r"(?:[0-9A-F]{2})+")


class ElmError(Exception):
    """The adapter answered, but not with usable data. ``lines`` holds the raw response."""

    def __init__(self, message: str, lines: list[str] | tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.lines = list(lines)


class ElmNoData(ElmError):
    """``NO DATA``: no ECU answered this request (often: not supported)."""


class ElmNotConnectedToVehicle(ElmError):
    """The adapter could not talk to the car (``UNABLE TO CONNECT``, bus init failure...)."""


class ElmBusError(ElmError):
    """Bus or adapter level error (``CAN ERROR``, ``BUFFER FULL``, ``STOPPED``...)."""


class ElmUnknownCommand(ElmError):
    """``?``: the adapter did not understand the command."""


class ElmAdapterReset(ElmBusError):
    """The adapter lost its configuration (``LV RESET``, an unsolicited ``ELM327 v...``
    banner, or output in the power-on format: headers off / spaces on). The session must
    be re-initialised before further requests can be parsed."""


@dataclass(frozen=True)
class EcuResponse:
    """One complete response message from one ECU."""

    ecu: str  # responder id as uppercase hex ("7E8", "18DAF110"); "" if headers were off
    data: bytes  # reassembled service payload without ISO-TP PCI; data[0] = response SID

    @property
    def is_negative(self) -> bool:
        return bool(self.data) and self.data[0] == 0x7F

    @property
    def nrc(self) -> int | None:
        """Negative response code (data[2] of ``7F sid nrc``), or None."""
        return self.data[2] if self.is_negative and len(self.data) >= 3 else None

    @property
    def is_pending(self) -> bool:
        """True for ``7F xx 78`` (requestCorrectlyReceived-ResponsePending)."""
        return self.nrc == 0x78


@dataclass(frozen=True)
class AdapterInfo:
    """Identity and state of the adapter as read during initialize/detect_protocol."""

    elm_id: str
    device: str | None
    firmware: str | None
    protocol_number: str | None
    protocol_name: str | None
    voltage: float | None


# ---------------------------------------------------------------------------- parsing


def split_lines(text: str) -> list[str]:
    """Split raw adapter text into stripped, non-empty lines (prompt and NULs removed)."""
    text = text.replace("\x00", "").replace(">", "")
    return [line.strip() for line in re.split(r"[\r\n]+", text) if line.strip()]


_BUS_ERRORS = (
    "CAN ERROR", "BUS BUSY", "BUS ERROR", "FB ERROR", "DATA ERROR", "RX ERROR",
    "BUFFER FULL", "STOPPED", "ACT ALERT", "LP ALERT",
)
_RESET_MESSAGE = (
    "The adapter reset itself and lost its configuration ({detail}); this happens when the "
    "battery voltage dips, e.g. while cranking. It must be re-initialised."
)


def looks_like_default_format(lines: list[str]) -> bool:
    """True if response lines look like the adapter's power-on output format (spaces on,
    or headers off) rather than the headers-on / spaces-off format initialize() sets."""
    for line in lines:
        upper = line.strip().upper()
        if re.fullmatch(r"[0-9A-F]{2}(?: [0-9A-F]{2})+", upper):
            return True  # spaces on, no header: "41 0C 1A F8"
        if re.fullmatch(r"[0-9A-F]: ?[0-9A-F ]+", upper):
            return True  # headers-off multi-frame segment "0: 49 02 01 ..."
    return False


def check_errors(lines: list[str]) -> list[str]:
    """Raise the Elm* exception for adapter error lines; return the remaining data lines.

    ``SEARCHING...`` and successful ``BUS INIT: ...OK`` lines are dropped. ``NO DATA``
    after ``SEARCHING...`` means the protocol search failed, so it maps to
    `ElmNotConnectedToVehicle` rather than `ElmNoData`.
    """
    searching = False
    data: list[str] = []
    for line in lines:
        upper = line.upper()
        compact = upper.replace(" ", "")
        if compact.startswith("SEARCHING"):
            searching = True
            continue
        if compact.startswith("BUSINIT"):
            if "ERROR" in compact:
                raise ElmNotConnectedToVehicle(
                    f"The adapter could not initialise the vehicle bus ({line}). "
                    "Turn the ignition ON and check the adapter is fully seated.", lines)
            continue
        if upper == "NO DATA":
            if searching:
                raise ElmNotConnectedToVehicle(
                    "Protocol search found no vehicle (SEARCHING... NO DATA). "
                    "Turn the ignition ON.", lines)
            raise ElmNoData("No ECU answered this request (NO DATA); it may be unsupported.",
                            lines)
        if upper == "UNABLE TO CONNECT":
            raise ElmNotConnectedToVehicle(
                "The adapter could not talk to the vehicle (UNABLE TO CONNECT). Turn the "
                "ignition ON (engine running is fine) and check the adapter is fully seated.",
                lines)
        if upper == "?":
            raise ElmUnknownCommand("The adapter did not understand the command (?).", lines)
        if "LV RESET" in upper:
            raise ElmAdapterReset(_RESET_MESSAGE.format(detail=line), lines)
        if upper.startswith("ELM327"):
            raise ElmAdapterReset(_RESET_MESSAGE.format(detail=f"banner {line!r}"), lines)
        if any(err in upper for err in _BUS_ERRORS) or re.fullmatch(r"ERR\d{2}", upper):
            raise ElmBusError(f"Adapter reported a bus error: {line}", lines)
        data.append(line)
    return data


@dataclass
class _Reassembly:
    total: int
    buffer: bytearray
    next_seq: int


def parse_can_lines(lines: list[str], header_bits: int | None) -> list[EcuResponse]:
    """Parse CAN frames printed with headers on (spaces optional) into messages.

    Each line is ``<id><PCI><data>``: 3 hex digits of id for 11-bit, 8 for 29-bit. With
    ``header_bits=None`` the width is inferred per line (an 11-bit line has an odd number of
    hex digits). Single, first and consecutive frames are reassembled per ECU, so frames of
    different ECUs may interleave; flow-control frames are ignored; the declared length is
    honoured so padding is dropped. Messages are returned in the order they completed.
    Raises ElmError on malformed or incomplete data.
    """
    responses: list[EcuResponse] = []
    partial: dict[str, _Reassembly] = {}
    for line in lines:
        compact = line.replace(" ", "").upper()
        bits = header_bits or (11 if len(compact) % 2 else 29)
        id_len = 3 if bits == 11 else 8
        body = compact[id_len:]
        if len(compact) % 2 != (1 if bits == 11 else 0) or not _HEX_RE.fullmatch(body):
            raise ElmError(f"Unexpected response line for {bits}-bit CAN: {line!r}", lines)
        ecu, frame = compact[:id_len], bytes.fromhex(body)
        kind = frame[0] >> 4
        if kind == 0:  # single frame
            length, start = frame[0] & 0x0F, 1
            if length == 0 and len(frame) > 1:  # CAN FD escape: length in the next byte
                length, start = frame[1], 2
            if length == 0 or start + length > len(frame):
                raise ElmError(f"Malformed single frame from {ecu}: {line!r}", lines)
            responses.append(EcuResponse(ecu, frame[start:start + length]))
        elif kind == 1:  # first frame
            if len(frame) < 2:
                raise ElmError(f"Malformed first frame from {ecu}: {line!r}", lines)
            if ecu in partial:
                log.warning("ECU %s restarted a multi-frame message; discarding partial", ecu)
            total = ((frame[0] & 0x0F) << 8) | frame[1]
            partial[ecu] = _Reassembly(total, bytearray(frame[2:]), 1)
        elif kind == 2:  # consecutive frame
            state = partial.get(ecu)
            if state is None:
                raise ElmError(f"Consecutive frame from {ecu} without a first frame: {line!r}",
                               lines)
            seq = frame[0] & 0x0F
            if seq != state.next_seq:
                raise ElmError(
                    f"Lost a frame from {ecu}: expected sequence {state.next_seq:X}, got {seq:X}",
                    lines)
            state.buffer += frame[1:]
            state.next_seq = (seq + 1) & 0x0F
            if len(state.buffer) >= state.total:
                responses.append(EcuResponse(ecu, bytes(state.buffer[:state.total])))
                del partial[ecu]
        elif kind == 3:  # flow control from another node: not part of any answer
            log.debug("ignoring flow-control frame %s", line)
        else:
            raise ElmError(f"Unknown ISO-TP frame type from {ecu}: {line!r}", lines)
    if partial:
        detail = ", ".join(f"{ecu} {len(s.buffer)}/{s.total} bytes" for ecu, s in partial.items())
        raise ElmError(f"Incomplete multi-frame response ({detail}); try again.", lines)
    return responses


def parse_headerless_lines(lines: list[str]) -> list[EcuResponse]:
    """Parse ELM output with headers OFF (CAN auto-formatting on).

    Single frames are plain hex payloads. Multi-frame messages are a 3-hex-digit length
    line followed by ``0:``, ``1:`` ... segments. The responding ECU is unknown, so
    ``ecu`` is "". Responses from several ECUs cannot be told apart reliably in this mode.
    """
    responses: list[EcuResponse] = []
    total: int | None = None
    buffer = bytearray()
    for line in lines:
        compact = line.replace(" ", "").upper()
        segment = re.fullmatch(r"([0-9A-F]):([0-9A-F]*)", compact)
        if re.fullmatch(r"[0-9A-F]{3}", compact):
            total, buffer = int(compact, 16), bytearray()
        elif segment and total is not None and len(segment.group(2)) % 2 == 0:
            buffer += bytes.fromhex(segment.group(2))
            if len(buffer) >= total:
                responses.append(EcuResponse("", bytes(buffer[:total])))
                total = None
        elif _HEX_RE.fullmatch(compact) and total is None:
            responses.append(EcuResponse("", bytes.fromhex(compact)))
        else:
            raise ElmError(f"Unexpected response line (headers off): {line!r}", lines)
    if total is not None:
        raise ElmError(f"Incomplete multi-frame response ({len(buffer)}/{total} bytes).", lines)
    return responses


def parse_legacy_lines(lines: list[str]) -> list[EcuResponse]:
    """Best effort, UNTESTED on real cars: J1850/ISO 9141/KWP lines with headers on.

    Each line is a 3-byte header, data, and a trailing checksum byte. The ECU id is the
    header's source address byte. Multi-line answers (e.g. a VIN) come back as one
    EcuResponse per line; they are not merged.
    """
    responses = []
    for line in lines:
        compact = line.replace(" ", "").upper()
        if not _HEX_RE.fullmatch(compact) or len(compact) < 10:
            raise ElmError(f"Unexpected response line: {line!r}", lines)
        raw = bytes.fromhex(compact)
        responses.append(EcuResponse(f"{raw[2]:02X}", raw[3:-1]))
    return responses


def drop_pending(responses: list[EcuResponse]) -> list[EcuResponse]:
    """Remove ``7F xx 78`` response-pending messages that a later message from the same
    ECU supersedes. A pending message with no follow-up is kept, so the caller sees it.

    UNVERIFIED: whether the STN keeps listening after a 78 until the final answer. If its
    own response timeout (ATST, adaptive) expires first, the final answer is lost and the
    caller gets only the pending message (nrc 0x78); raising ATST would be the fix.
    """
    kept = []
    for index, response in enumerate(responses):
        superseded = response.is_pending and any(
            later.ecu == response.ecu and not later.is_pending
            for later in responses[index + 1:]
        )
        if not superseded:
            kept.append(response)
    return kept


def protocol_base(protocol_number: str | None) -> str | None:
    """"A6" -> "6", "6" -> "6", "A" (J1939) -> "A"."""
    if not protocol_number:
        return None
    number = protocol_number.strip().upper()
    return number[1:] if len(number) == 2 and number[0] == "A" else number


def _normalize(command: str) -> str:
    return command.replace(" ", "").upper()


# ---------------------------------------------------------------------------- session


class ElmSession:
    """Serialised command/response session with an ELM327/STN adapter.

    Typical use: ``await initialize()`` (adapter only, works with ignition off), then
    ``await detect_protocol()`` (needs the car), then ``request()`` calls.

    This class never transmits an empty line (a bare CR): on a real ELM327 an empty
    line repeats the previous command, which could be service 04.
    """

    def __init__(
        self, transport: Transport, *, default_timeout: float = 5.0, protocol: str = "0",
        interrupt_wait_s: float = INTERRUPT_WAIT_S, resync_timeout_s: float = RESYNC_TIMEOUT_S,
    ) -> None:
        protocol = _normalize(protocol)
        if not _PROTOCOL_RE.fullmatch(protocol):
            raise ValueError(f"Invalid ELM protocol {protocol!r}; use 0-9, A-C or A<n>.")
        self.transport = transport
        self.default_timeout = default_timeout
        self.protocol = protocol
        self.interrupt_wait_s = interrupt_wait_s
        self.resync_timeout_s = resync_timeout_s
        self.info: AdapterInfo | None = None
        self._lock = asyncio.Lock()
        self._transcript: deque[tuple[float, str, str]] = deque(maxlen=TRANSCRIPT_LIMIT)
        self._headers_on = False
        self._protocol_number: str | None = None
        self._header: str | None = None
        # True while the adapter's ISO-TP flow control is set to user-defined mode
        # (ATFCSM1) for a module that does not answer on request + 8.
        self._flow_control_custom = False
        self._resync_pending = False
        # Optional observer called as on_record(direction, text) for every transcript
        # entry (used by the service to write the JSONL transcript). Errors are ignored.
        self.on_record: Callable[[str, str], None] | None = None

    # ------------------------------------------------------------------ properties

    @property
    def transcript(self) -> list[tuple[float, str, str]]:
        """Copy of the last ~500 (monotonic time, "tx"|"rx"|"warn", text) entries."""
        return list(self._transcript)

    @property
    def is_can(self) -> bool:
        """True if the detected protocol is a CAN protocol (6-C)."""
        base = protocol_base(self._protocol_number)
        return base is not None and base in "6789ABC"

    @property
    def header_bits(self) -> int | None:
        """11 or 29 for known CAN protocols; None if unknown or not CAN."""
        return {"6": 11, "8": 11, "7": 29, "9": 29, "A": 29}.get(
            protocol_base(self._protocol_number) or ""
        )

    @property
    def header(self) -> str | None:
        """The custom header set with set_header(), or None for functional addressing."""
        return self._header

    @property
    def resync_pending(self) -> bool:
        """True if the adapter may still be busy or out of step: the next command first
        sends the interrupt + resync sequence (see :meth:`_interrupt_and_resync`)."""
        return self._resync_pending

    def request_resync(self) -> None:
        """Make the next command start with the interrupt + resync sequence."""
        self._resync_pending = True

    # ------------------------------------------------------------------ raw I/O

    def _record(self, direction: str, text: str) -> None:
        self._transcript.append((time.monotonic(), direction, text))
        log.debug("%s %r", direction, text)
        if self.on_record is not None:
            try:
                self.on_record(direction, text)
            except Exception:  # an observer must never break the session
                log.exception("transcript observer failed")

    async def _transmit(self, data: bytes, shown: str) -> None:
        """The only place bytes are written. Refuses an empty line (bare CR)."""
        if b"\r" in data and not data.split(b"\r")[0].strip():
            raise RuntimeError("refusing to transmit an empty line (it would repeat the "
                               "previous command on an ELM327)")
        self._record("tx", shown)
        await self.transport.write(data)

    async def command(
        self, text: str, timeout: float | None = None, *,
        interrupt_on_timeout: bool = True, grace_s: float = 0.0,
    ) -> list[str]:
        """Send one command line and return its response lines.

        Echo, prompt and empty lines are stripped. Adapter error strings are returned as
        lines, not raised. Raises TransportError (incl. TransportTimeout) only.

        On timeout the adapter is interrupted and resynchronised (see
        :meth:`_interrupt_and_resync`). With ``interrupt_on_timeout=False`` nothing is
        transmitted: the session keeps listening for ``grace_s`` more seconds, and if the
        prompt still does not arrive it raises TransportTimeout and marks itself so that the
        NEXT command starts with the resync sequence.
        """
        if any(c in text for c in "\r\n"):
            raise ValueError("command text must not contain CR or LF")
        if not text.strip():
            raise ValueError("command text must not be empty (an empty line repeats the "
                             "previous command on an ELM327)")
        async with self._lock:
            if self._resync_pending and not await self._interrupt_and_resync():
                raise TransportTimeout(
                    "The adapter did not answer the resynchronisation sequence before "
                    f"{text!r}; it is unresponsive. Disconnect and reconnect it.")
            lines = await self._exchange(text, timeout or self.default_timeout,
                                         interrupt_on_timeout, grace_s)
        self._track_settings(text)
        return lines

    async def _read_until_prompt(self, buffer: bytearray, timeout: float) -> bool:
        """Append inbound bytes to ``buffer`` until a prompt arrives (True) or ``timeout``
        passes (False)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while PROMPT not in buffer:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                buffer += await self.transport.read_chunk(remaining)
            except TransportTimeout:
                return False
        return True

    async def _exchange(self, text: str, timeout: float, interrupt_on_timeout: bool,
                        grace_s: float) -> list[str]:
        transport = self.transport
        transport.drain()
        await self._transmit(text.encode("ascii") + b"\r", text)
        buffer = bytearray()
        complete = await self._read_until_prompt(buffer, timeout)
        if not complete and not interrupt_on_timeout and grace_s > 0:
            log.warning("no prompt after %r within %.1fs; listening %.1fs more without "
                        "sending anything", text, timeout, grace_s)
            complete = await self._read_until_prompt(buffer, grace_s)
        if not complete:
            partial = buffer.decode("ascii", errors="replace")
            self._record("rx", partial)
            if not interrupt_on_timeout:
                self._resync_pending = True
                raise TransportTimeout(
                    f"No complete response to {text!r} within {timeout + grace_s:.1f}s "
                    f"(received {partial!r}). Nothing was sent to interrupt it, so the outcome "
                    "is unknown; the adapter will be resynchronised before the next command."
                )
            if await self._interrupt_and_resync():
                outcome = "The command was aborted and the adapter was resynchronised."
            else:
                outcome = ("The command was aborted, but the adapter did not answer the "
                           "resynchronisation either: it looks unresponsive.")
            raise TransportTimeout(
                f"No complete response to {text!r} within {timeout:.1f}s "
                f"(received {partial!r}). {outcome}"
            )
        response, _, extra = bytes(buffer).partition(PROMPT)
        if extra.strip():
            log.warning("discarding unexpected bytes after prompt: %r", extra)
        decoded = response.decode("ascii", errors="replace")
        self._record("rx", decoded)
        lines = split_lines(decoded)
        if lines and _normalize(lines[0]) == _normalize(text):
            lines = lines[1:]  # echo
        return lines

    async def _interrupt_and_resync(self) -> bool:
        """Stop a command that may still be running and get back in step with the adapter.

        Sends one space byte (no CR), waits up to ``interrupt_wait_s`` for a prompt, then
        sends the fixed harmless command ``ATI`` and waits up to ``resync_timeout_s`` for its
        prompt, then drains. Returns True if the ATI prompt arrived.

        Why a space and never a bare CR: per the ELM327 datasheet any character received
        while the adapter is busy interrupts it, and the interrupting character is
        discarded. If the adapter had already finished (its prompt was merely late), the
        space is ignored as whitespace in front of ``ATI``. In neither case can the
        previous command be repeated, which an empty line (bare CR) would do.
        UNVERIFIED: that STN firmware discards the interrupting character and ignores a
        leading space the same way the ELM327 does.
        """
        transport = self.transport
        await self._transmit(b" ", " ")
        buffer = bytearray()
        await self._read_until_prompt(buffer, self.interrupt_wait_s)
        if buffer:
            self._record("rx", buffer.decode("ascii", errors="replace"))
        transport.drain()
        await self._transmit(f"{RESYNC_COMMAND}\r".encode("ascii"), RESYNC_COMMAND)
        buffer = bytearray()
        ok = await self._read_until_prompt(buffer, self.resync_timeout_s)
        if buffer:
            self._record("rx", buffer.decode("ascii", errors="replace"))
        transport.drain()
        self._resync_pending = not ok
        if not ok:
            log.warning("adapter did not answer the resync command")
        return ok

    def _track_settings(self, text: str) -> None:
        """Follow settings that change how responses must be parsed."""
        cmd = _normalize(text)
        if cmd in ("ATH0", "ATH1"):
            self._headers_on = cmd == "ATH1"
        elif cmd in ("ATZ", "ATWS", "ATD"):
            # UNVERIFIED: ATD resetting headers to off (it does on the ELM327 datasheet's
            # list of defaults; the STN may differ).
            self._headers_on = False
            self._header = None
            self._flow_control_custom = False
        if cmd.startswith(("ATSP", "ATTP", "ATZ", "ATWS")):
            self._protocol_number = None

    # ------------------------------------------------------------------ AT helpers

    async def at(self, text: str, timeout: float | None = None) -> str:
        """Send an AT/ST command; return the response lines joined with newlines.

        Raises ElmUnknownCommand if the adapter answers ``?``.
        """
        lines = await self.command(text, timeout)
        if "?" in lines:
            raise ElmUnknownCommand(f"The adapter did not understand {text!r} (?).", lines)
        return "\n".join(lines)

    async def _at_ok(self, text: str) -> None:
        reply = await self.at(text)
        if "OK" not in reply.upper().split():
            raise ElmError(f"Unexpected reply to {text}: {reply!r}", reply.splitlines())

    async def _optional(self, text: str) -> str | None:
        """ST commands exist only on STN chips; a clone ELM327 answers '?'."""
        try:
            return await self.at(text) or None
        except ElmUnknownCommand:
            log.info("%s not supported by this adapter", text)
            return None

    async def voltage(self) -> float | None:
        """Battery voltage measured by the adapter at the OBD port (ATRV)."""
        match = re.search(r"\d+(?:\.\d+)?", await self.at("ATRV"))
        return float(match.group()) if match else None

    # ------------------------------------------------------------------ lifecycle

    def protocol_command(self) -> str:
        """``ATSP0`` for automatic, ``ATTP<h>`` for a fixed protocol.

        ``ATSP h`` would store the protocol in the adapter's non-volatile memory (a lasting
        change for every other app using the adapter); ``ATTP h`` only tries it for this
        session. UNVERIFIED: that the STN handles ATTP exactly like ATSP apart from not
        saving it (it is in the ELM327 command set the STN implements).
        """
        return "ATSP0" if self.protocol == "0" else f"ATTP{self.protocol}"

    async def initialize(self) -> AdapterInfo:
        """Reset and configure the adapter; read its identity and the battery voltage.

        Sends: ATZ, ATE0, ATL0, ATS0, ATH1, ATSP0 (or ATTP<h>), ATI, STDI, STI, ATDPN,
        ATDP, ATRV. Does not talk to the vehicle, so it works with the ignition off.
        UNVERIFIED: that ATZ on the CX resets only the interpreter and keeps the BLE link.
        """
        try:
            reset = await self.at("ATZ", max(self.default_timeout, 5.0))
        except (TransportTimeout, ElmUnknownCommand) as exc:
            # A half-typed command or a stray byte in the adapter's buffer can garble the
            # first ATZ; one retry recovers from that.
            log.info("ATZ failed (%s); retrying once", exc)
            reset = await self.at("ATZ", max(self.default_timeout, 5.0))
        if "ELM" not in reset.upper():
            log.warning("unexpected reset banner %r", reset)
        for setting in ("ATE0", "ATL0", "ATS0", "ATH1", self.protocol_command()):
            await self._at_ok(setting)
        elm_id = await self.at("ATI")
        device = await self._optional("STDI")
        firmware = await self._optional("STI")
        self._protocol_number = await self.at("ATDPN")
        protocol_name = await self.at("ATDP")
        self.info = AdapterInfo(
            elm_id=elm_id or reset,
            device=device,
            firmware=firmware,
            protocol_number=self._protocol_number,
            protocol_name=protocol_name,
            voltage=await self.voltage(),
        )
        log.info("adapter initialised: %s", self.info)
        return self.info

    async def _read_protocol(self) -> str:
        self._protocol_number = await self.at("ATDPN")
        protocol_name = await self.at("ATDP")
        base = self.info or AdapterInfo("", None, None, None, None, None)
        self.info = replace(base, protocol_number=self._protocol_number,
                            protocol_name=protocol_name)
        log.info("vehicle protocol: %s (%s)", protocol_name, self._protocol_number)
        return protocol_name

    async def detect_protocol(self) -> AdapterInfo:
        """Talk to the car (0100, tolerating SEARCHING...) and record the protocol in use.

        Sends: 0100, ATDPN, ATDP. Raises ElmNotConnectedToVehicle if the car does not answer.
        If the answer to 0100 cannot be parsed while the protocol is still unknown (a
        non-CAN car answers in a different line format), the protocol is read anyway and
        the same lines are parsed again with the parser for that protocol.
        """
        try:
            await self.request("0100", timeout=max(self.default_timeout, SEARCH_TIMEOUT))
        except (ElmNotConnectedToVehicle, ElmAdapterReset, ElmUnknownCommand):
            raise
        except (ElmNoData, ElmBusError) as exc:
            raise ElmNotConnectedToVehicle(
                f"The vehicle did not answer the first OBD request ({exc}). Turn the "
                "ignition ON and check the adapter is fully seated.", exc.lines
            ) from exc
        except ElmError as exc:
            # Parse failure: read the protocol, then re-parse with the matching parser.
            log.info("first answer did not parse (%s); reading the protocol and retrying", exc)
            await self._read_protocol()
            try:
                self._match(self._parse(exc.lines), "0100")
            except ElmError:
                raise exc from None
            return self.info  # type: ignore[return-value]
        await self._read_protocol()
        return self.info  # type: ignore[return-value]

    # ------------------------------------------------------------------ requests

    def _parse(self, lines: list[str]) -> list[EcuResponse]:
        if not self._headers_on:
            return parse_headerless_lines(lines)
        if protocol_base(self._protocol_number) in ("1", "2", "3", "4", "5"):
            return parse_legacy_lines(lines)
        # Unknown protocol (auto, not detected yet) is parsed as CAN: target cars are
        # CAN, and parse_can_lines infers 11/29-bit per line.
        return parse_can_lines(lines, self.header_bits)

    def _match(self, responses: list[EcuResponse], cmd: str) -> list[EcuResponse]:
        """Keep only answers to this request: positive SID + 0x40, or 7F <SID> <NRC>.

        Anything else is a stale or unrelated message (for example a late answer to the
        previous request); it is dropped and logged, and stays visible in the transcript.
        """
        sid = int(cmd[:2], 16)
        kept, dropped = [], []
        for response in drop_pending(responses):
            data = response.data
            if data[:1] == bytes([(sid + 0x40) & 0xFF]) or (
                len(data) >= 2 and data[0] == 0x7F and data[1] == sid
            ):
                kept.append(response)
            else:
                dropped.append(response)
        for response in dropped:
            text = (f"discarded a response that does not answer {cmd}: "
                    f"{response.ecu or '?'} {response.data.hex().upper()}")
            log.warning("%s", text)
            self._record("warn", text)
        if not kept:
            if dropped:
                raise ElmError(
                    f"Only a stale or mismatched response arrived for {cmd} and was "
                    "discarded (it answered a different request). Try again.",
                    [f"{r.ecu} {r.data.hex().upper()}" for r in dropped])
            raise ElmNoData("The vehicle sent no usable answer.")
        return kept

    async def request(
        self, hex_request: str, timeout: float | None = None, *,
        interrupt_on_timeout: bool = True, grace_s: float = 0.0,
    ) -> list[EcuResponse]:
        """Send an OBD/UDS request (hex, spaces allowed) and return one entry per message.

        Raises ElmNoData / ElmNotConnectedToVehicle / ElmBusError / ElmUnknownCommand for
        adapter error strings, ElmAdapterReset if the adapter lost its configuration,
        ElmError for unparseable data or when only mismatched answers arrived.
        Response-pending (7F xx 78) messages followed by a final answer from the same ECU
        are dropped, as is any message that does not answer this request's service.
        ``interrupt_on_timeout`` / ``grace_s``: see :meth:`command`.
        """
        cmd = _normalize(hex_request)
        if not _HEX_RE.fullmatch(cmd):
            raise ValueError(f"Not a hex request: {hex_request!r}")
        lines = check_errors(await self.command(
            cmd, timeout, interrupt_on_timeout=interrupt_on_timeout, grace_s=grace_s))
        try:
            responses = self._parse(lines)
        except ElmError as exc:
            if self._headers_on and looks_like_default_format(lines):
                raise ElmAdapterReset(_RESET_MESSAGE.format(
                    detail="its answers are back in the power-on format"), lines) from exc
            raise
        if not responses:
            raise ElmNoData("The vehicle sent no usable answer.", lines)
        return self._match(responses, cmd)

    async def set_header(self, header: str | None, *, response_id: str | None = None) -> None:
        """Address requests to one ECU (physical addressing) or back to all (None).

        The request id and the receive filter both come from :func:`safety.resolve_target`
        (only diagnostic ids are accepted) and must match the session's CAN width
        (:func:`safety.check_header_for_session`); refused ids raise SafetyError before
        anything is sent.

        * 11-bit ``"7E0"``: ATSH 7E0 + ATCRA 7E8 (request + 8, the ISO 15765-4 rule).
        * 11-bit OEM id such as ``"713"``: ATSH 713 + ATCRA 7XX (any diagnostic response id)
          unless ``response_id`` is given.
        * 29-bit ``"18DA10F1"``: ATCP 18 + ATSH DA10F1 + ATCRA 18DAF110.
        * ``None``: functional defaults (ATSH 7DF or ATCP 18 + ATSH DB33F1, then ATCRA to
          reset the filter). Echo/linefeed/space/header settings are untouched.
          Sends nothing if no custom header is set.
        """
        if header is None:
            if self._header is None and not self._flow_control_custom:
                return
            if self._flow_control_custom:
                # First, so a failure further down cannot leave flow control frames
                # addressed to a module that is no longer the target.
                await self._at_ok("ATFCSM0")
                self._flow_control_custom = False
            bits = self.header_bits or (
                11 if self._header is None or len(self._header) == 3 else 29)
            if bits == 29:
                functional = safety.FUNCTIONAL_HEADER_29
                await self._at_ok(f"ATCP{functional[:2]}")
                await self._at_ok(f"ATSH{functional[2:]}")
            else:
                await self._at_ok(f"ATSH{safety.FUNCTIONAL_HEADER_11}")
            # UNVERIFIED: "ATCRA" with no argument restores the automatic receive filter.
            await self._at_ok("ATCRA")
            self._header = None
            return

        target = safety.resolve_target(header, response_id)
        safety.check_header_for_session(target, self.header_bits)
        if target.bits == 11:
            await self._at_ok(f"ATSH{target.header}")
        else:
            # UNVERIFIED: priority via ATCP + 3-byte ATSH works on all ELM327 >= 1.3 and
            # STN; the 4-byte "ATSH 18DA10F1" form needs ELM327 v2.1+.
            await self._at_ok(f"ATCP{target.header[:2]}")
            await self._at_ok(f"ATSH{target.header[2:]}")
        await self._set_flow_control(target)
        if target.response_filter is None:
            await self._at_ok("ATCRA")
        else:
            # UNVERIFIED: 'X' wildcards in ATCRA (ELM327 v1.3+), used for 7XX (OEM 11-bit
            # ids without a known response id) and 18DAF1XX (29-bit functional).
            await self._at_ok(f"ATCRA{target.response_filter}")
        self._header = target.header

    async def _set_flow_control(self, target: safety.EcuTarget) -> None:
        """Address ISO-TP flow control frames to the module being read.

        Seen on a real OBDLink CX (STN2310 v5.10.1) and a 2017 VW-group car: with the
        adapter's automatic flow control, a module that answers on an id other than
        request + 8 (773 -> 7DD) sent its first frame and then stalled, so every answer
        longer than one CAN frame was lost. For the 11-bit OEM range (700 to 7DE) the
        flow control frame is therefore sent to the request id explicitly (ELM327 flow
        control mode 1: ATFCSH + ATFCSD must be set before ATFCSM1). The frame is
        ``30 00 00``: continue to send, no block limit, no separation time.

        7E0 to 7E7 and 29-bit targets keep the adapter's automatic flow control, which
        is proven on that path. An adapter that does not know the commands answers ``?``;
        single-frame reads still work there, so that is logged and not treated as an error.
        """
        if not (target.bits == 11 and int(target.header, 16) < 0x7DF):
            if self._flow_control_custom:
                await self._at_ok("ATFCSM0")
                self._flow_control_custom = False
            return
        was_custom = self._flow_control_custom
        try:
            await self._at_ok(f"ATFCSH{target.header}")
            await self._at_ok(f"ATFCSD{_FLOW_CONTROL_CONTINUE}")
            # Set before the mode switch: if that command fails after the adapter has
            # acted on it, the next set_header(None) still restores the default.
            self._flow_control_custom = True
            await self._at_ok("ATFCSM1")
        except ElmUnknownCommand:
            # A `?` changes nothing on the adapter, so it is still in whatever mode it was
            # in before (mode 1 if the previous target was also an OEM module).
            self._flow_control_custom = was_custom
            log.warning("adapter has no user-defined flow control; multi-frame answers "
                        "from %s may be incomplete", target.header)
