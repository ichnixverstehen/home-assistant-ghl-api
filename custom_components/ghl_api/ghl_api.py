"""Async TCP client and command builders for the documented GHL API.

Transport: plain-text commands over TCP on port 10002, terminated by "\n".
Responses are either "ACK <value>" (documented API v1.1: value inside
angle brackets, text inside quotes, e.g. "ACK <24.412>" or
"ACK <\"Display tank\">") or "NACK (<errorcode>)".
"""

import asyncio
import base64
import logging
import os
import re
import struct
from collections import deque
from dataclasses import dataclass
from typing import Final, Sequence

from .const import (
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    WS_DEFAULT_PORT,
)

_LOGGER = logging.getLogger(__name__)

_NACK_RE: Final = re.compile(r"NACK\s*\((-?\d+)\)", re.IGNORECASE)

# Commands per TCP connection. The device serves one TCP client at a time and
# may reset connections; small chunks limit the blast radius of a drop.
TCP_CHUNK_SIZE: Final = 6

class GHLConnectionError(Exception):
    """Raised when the device cannot be reached or the protocol is violated."""
    pass

class GHLCommandError(Exception):
    """Raised when the device answers a command with NACK."""
    def __init__(self, command: str, error_code: int | None) -> None:
        self.command = command
        self.error_code = error_code
        code = f" ({error_code})" if error_code is not None else ""
        super().__init__(f"GHL rejected {command!r} with NACK{code}")

@dataclass
class GHLResponse:
    """Parsed device response for a single command."""
    ok: bool
    value: object = None
    error_code: int | None = None

    def to_value(self, command: str) -> object:
        if not self.ok:
            raise GHLCommandError(command, self.error_code)
        return self.value

def _parse_value(raw: str) -> object:
    text = raw.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        return text[1:-1]
    if text == "":
        return ""
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text

def _parse_response(command: str, line: str) -> GHLResponse:
    line = line.strip()
    if not line:
        raise GHLConnectionError(f"Received an empty response to {command!r}")
    if line.upper().startswith("ACK"):
        return GHLResponse(ok=True, value=_parse_value(line[3:]))
    if line.upper().startswith("NACK"):
        match = _NACK_RE.search(line)
        error_code = int(match.group(1)) if match else None
        return GHLResponse(ok=False, error_code=error_code)
    raise GHLConnectionError(f"Unexpected response to {command!r}: {line!r}")

class GHLClient:
    def __init__(self, host: str, port: int = DEFAULT_PORT, timeout: float = DEFAULT_TIMEOUT, attempts: int = 2) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.attempts = attempts
        # Serializes command/response transactions: an entity write (switch,
        # button) must not interleave with a coordinator scan on the same
        # device connection - the GHL TCP port serves a single client, and on
        # WS interleaved replies would be misattributed to the wrong command.
        self._lock = asyncio.Lock()
        # Adaptive newline detection: some firmware terminates replies with
        # "\n", some does not. Waiting for a terminator that never comes would
        # waste the grace period on EVERY command, so after a few
        # terminator-less replies we switch to plain buffer reads. The flag
        # lives on the client instance, which HA keeps for the whole entry.
        self._no_nl_streak = 0
        self._raw_reads = False

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
        except ConnectionRefusedError:
            _LOGGER.error("GHL Connection Refused: Is another client (GHL Control Center) connected?")
            raise GHLConnectionError(f"Connection refused at {self.host}:{self.port}. Please ensure no other apps are using the GHL API.") from None
        except asyncio.TimeoutError:
            _LOGGER.error("GHL Connection Timeout: Device at %s:%s did not respond in time.", self.host, self.port)
            raise GHLConnectionError(f"Connection timed out at {self.host}:{self.port}. Check your network and device status.") from None
        except Exception as err:
            _LOGGER.error("GHL Connection Error: %s", err)
            raise GHLConnectionError(f"Could not connect to {self.host}:{self.port}: {type(err).__name__} - {err}") from err

    async def _recv(self, reader: asyncio.StreamReader) -> str:
        """Read one reply line, tolerant of missing newline terminators.

        Tries ``readuntil('\\n')`` with a short grace period first. If the
        reply arrives without a terminator, the bytes that already arrived
        are read from the buffer - and after a few such occurrences the
        readuntil attempt is skipped entirely (``_raw_reads``), so no command
        wastes a full second+ waiting for a terminator this firmware never
        sends. A partial/garbled buffer never flips the mode.
        """
        try:
            if not self._raw_reads:
                try:
                    raw = await asyncio.wait_for(reader.readuntil(b"\n"), 1.5)
                    self._no_nl_streak = 0
                    decoded = _decode_payload(raw).strip()
                    _LOGGER.debug("Received (with newline): %r", raw)
                    return decoded
                except asyncio.TimeoutError:
                    pass
                raw = await asyncio.wait_for(reader.read(65536), max(self.timeout - 1.5, 0.5))
                decoded = _decode_payload(raw).strip()
                _LOGGER.debug("Received (no newline): %r", raw)
                if decoded.upper().startswith(("ACK", "NACK")):
                    self._no_nl_streak += 1
                    if self._no_nl_streak >= 3:
                        self._raw_reads = True
                        _LOGGER.info(
                            "GHL replies carry no line terminator - switching "
                            "to buffer reads (no more 1.5s waits per command)"
                        )
                else:
                    self._no_nl_streak = 0
                return decoded
            raw = await asyncio.wait_for(reader.read(65536), self.timeout)
            decoded = _decode_payload(raw).strip()
            _LOGGER.debug("Received (raw): %r", raw)
            return decoded
        except asyncio.TimeoutError:
            _LOGGER.error("GHL Read Timeout: No data received within %s seconds.", self.timeout)
            return "TIMEOUT"
        except Exception as err:
            _LOGGER.error("GHL Read Error: %s: %s", type(err).__name__, err)
            return ""

    async def _transact(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, command: str) -> GHLResponse:
        _LOGGER.debug("Sending command: %r", command)
        writer.write((command + "\n").encode("utf-8"))
        await writer.drain()
        line = await self._recv(reader)
        _LOGGER.debug("Received response: %r", line)
        if line == "TIMEOUT":
            raise GHLConnectionError(f"Timeout waiting for response to {command!r}")
        return _parse_response(command, line)

    async def _close(self, writer: asyncio.StreamWriter | None) -> None:
        if writer is None:
            return
        writer.close()
        try:
            await writer.wait_closed()
        except (GHLConnectionError, OSError):
            pass

    async def send(self, command: str) -> GHLResponse:
        async with self._lock:
            return await self._send_unlocked(command)

    async def _send_unlocked(self, command: str) -> GHLResponse:
        last_error: Exception | None = None
        for attempt in range(self.attempts):
            reader = writer = None
            try:
                reader, writer = await self._connect()
                response = await self._transact(reader, writer, command)
                return response
            except Exception as err:
                last_error = err
                if attempt < self.attempts - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
            finally:
                await self._close(writer)
        if isinstance(last_error, GHLConnectionError):
            raise last_error
        raise GHLConnectionError(f"Command {command!r} failed: {last_error}") from last_error

    async def _batch_once(self, commands: Sequence[str]) -> list[GHLResponse]:
        reader, writer = await self._connect()
        results: list[GHLResponse] = []
        try:
            for command in commands:
                results.append(await self._transact(reader, writer, command))
        except GHLConnectionError:
            raise
        except Exception as err:
            raise GHLConnectionError(f"Batch of {len(commands)} commands failed: {err}") from err
        finally:
            await self._close(writer)
        return results

    async def batch(self, commands: Sequence[str]) -> list[GHLResponse]:
        """Run commands in small chunks, each over its own connection.

        Chunking limits the blast radius of a dropped connection: only the
        commands of the failed chunk are retried, not the whole batch.
        """
        if not commands:
            return []
        async with self._lock:
            results: list[GHLResponse] = []
            for start in range(0, len(commands), TCP_CHUNK_SIZE):
                chunk = list(commands[start : start + TCP_CHUNK_SIZE])
                last_error: GHLConnectionError | None = None
                for attempt in range(self.attempts):
                    try:
                        results.extend(await self._batch_once(chunk))
                        last_error = None
                        break
                    except GHLConnectionError as err:
                        last_error = err
                        _LOGGER.debug(
                            "TCP chunk failed (attempt %d/%d, %d commands): %s",
                            attempt + 1, self.attempts, len(chunk), err,
                        )
                        if attempt < self.attempts - 1:
                            await asyncio.sleep(0.5 * (attempt + 1))
                if last_error is not None:
                    raise last_error
            return results

    async def set_value(self, command: str) -> object:
        response = await self.send(command)
        return response.to_value(command)


class WSGHLClient:
    """Async WebSocket client for the documented multi-client API endpoint.

    ``ws://<host>/ghl-api/`` (port 80) is the documented alternative to the
    single-client TCP port: it supports up to 25 concurrent clients and keeps
    ONE persistent connection, so Home Assistant can run alongside other
    software (e.g. GHL Control Center on the TCP port) and no per-command
    TCP handshake is needed.

    Documented and observed quirks handled here:

    * the device sends unsolicited lines on connect (``greetings client #x``,
      ``server->count() #y``) - only ``ACK``/``NACK`` lines are consumed as
      replies, everything else is skipped,
    * some firmwares deliver every reply twice - the immediate duplicate is
      dropped. The duplicate wait costs ~40 ms per command, so it is skipped
      once a firmware has proven clean for ``_DUP_PROBE_AFTER`` commands and
      re-checked every ``_DUP_RECHECK_EVERY`` commands,
    * the device pings periodically - pings are answered with pongs,
    * if the connection drops mid-batch, only the commands that have not
      been answered yet are retried on a fresh connection (resume).

    Implemented with the Python standard library only (no third-party
    dependency); masking and framing follow RFC 6455.
    """

    _DUP_GRACE: Final = 0.04
    _DUP_PROBE_AFTER: Final = 10
    _DUP_RECHECK_EVERY: Final = 100

    def __init__(
        self,
        host: str,
        port: int = WS_DEFAULT_PORT,
        timeout: float = DEFAULT_TIMEOUT,
        attempts: int = 2,
        path: str = "/ghl-api/",
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.attempts = attempts
        self.path = path
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._prepend: deque = deque()
        self._reader_task: asyncio.Task | None = None
        self._closed = True
        self._clean_sends = 0
        # Serializes transactions on the one shared connection: an entity
        # write must not interleave with a coordinator scan, or the replies
        # would be pulled off the queue by the wrong sender.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ open

    async def ensure_connected(self) -> None:
        if self._writer is not None and not self._closed:
            return
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self.timeout
            )
        except Exception as err:
            raise GHLConnectionError(
                f"Cannot connect to {self.host}:{self.port}: {err}"
            ) from err

        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            writer.write(request.encode("ascii"))
            await writer.drain()
            response = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), self.timeout
            )
        except Exception as err:
            writer.close()
            raise GHLConnectionError(f"WebSocket handshake failed: {err}") from err

        head = response.decode("iso-8859-1", "replace").split("\r\n")
        status = head[0].split(" ", 2) if head else []
        if len(status) < 2 or status[1] != "101":
            writer.close()
            raise GHLConnectionError(f"WebSocket handshake rejected: {head[0]!r}")

        self._reader, self._writer = reader, writer
        self._closed = False
        self._queue = asyncio.Queue()
        self._prepend.clear()
        self._reader_task = asyncio.create_task(self._frame_loop())

    async def close(self) -> None:
        if self._writer is not None:
            try:
                await self._write_frame(0x8, b"")
            except Exception:
                pass
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, GHLConnectionError):
                pass
            self._reader_task = None
        self._closed = True

    # -------------------------------------------------------------- framing

    async def _frame_loop(self) -> None:
        try:
            while not self._closed:
                opcode, payload = await self._read_frame()
                if opcode == 0x8:            # close
                    break
                if opcode == 0x9:            # ping -> pong
                    await self._write_frame(0xA, payload)
                    continue
                if opcode == 0x1:            # text
                    self._queue.put_nowait(_decode_payload(payload).strip())
        except Exception as err:
            _LOGGER.debug("WS frame loop ended: %s: %s", type(err).__name__, err)
            self._queue.put_nowait(None)     # sentinel: connection lost
        finally:
            self._closed = True
            self._queue.put_nowait(None)

    async def _read_frame(self) -> tuple[int, bytes]:
        assert self._reader is not None

        async def recv(n: int) -> bytes:
            return await asyncio.wait_for(self._reader.readexactly(n), self.timeout)

        b0, b1 = await recv(2)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", await recv(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await recv(8))[0]
        mask = await recv(4) if masked else b""
        payload = b""
        if length:
            payload = await recv(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    async def _write_frame(self, opcode: int, payload: bytes) -> None:
        if self._writer is None:
            raise GHLConnectionError("WebSocket not connected")
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._writer.write(bytes(header) + mask + masked)
        await self._writer.drain()

    # -------------------------------------------------------------- requests

    async def _pop_reply(self, deadline: float) -> str:
        loop = asyncio.get_running_loop()
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise GHLConnectionError(
                    f"Timeout waiting for reply after {self.timeout:g}s")
            if self._prepend:
                line = self._prepend.popleft()
            else:
                try:
                    line = await asyncio.wait_for(self._queue.get(), remaining)
                except TimeoutError:
                    raise GHLConnectionError(
                        f"Timeout waiting for reply after {self.timeout:g}s")
            if line is None:
                raise GHLConnectionError("WebSocket connection lost")
            if line and line.upper().startswith(("ACK", "NACK")):
                return line
            # otherwise: greeting line or foreign broadcast noise -> skip

    async def send(self, command: str) -> GHLResponse:
        async with self._lock:
            return await self._send_unlocked(command)

    async def _send_unlocked(self, command: str) -> GHLResponse:
        """Send one command on the (reused) connection and return its reply."""
        await self.ensure_connected()
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.timeout
            await self._write_frame(0x1, (command + "\n").encode("ascii"))
            line = await self._pop_reply(deadline)
            parsed = _parse_response(command, line)
            # Some firmwares deliver every reply twice. Wait briefly for the
            # duplicate and drop it. Once a firmware has proven clean the
            # wait is skipped (it would only add ~40 ms per command) and
            # re-checked periodically, so a firmware that starts duplicating
            # later is noticed again.
            if (self._clean_sends < self._DUP_PROBE_AFTER
                    or (self._clean_sends > 0
                        and self._clean_sends % self._DUP_RECHECK_EVERY == 0)):
                try:
                    extra = await asyncio.wait_for(
                        self._queue.get(), self._DUP_GRACE)
                    if extra is not None and extra.strip() == line.strip():
                        _LOGGER.debug("Duplicate WS reply dropped: %s", line)
                        self._clean_sends = 0
                    else:
                        if extra is not None:
                            self._prepend.append(extra)  # preserve ordering
                        self._clean_sends += 1
                except TimeoutError:
                    self._clean_sends += 1
            else:
                self._clean_sends += 1
            return parsed
        except GHLConnectionError as err:
            _LOGGER.debug("WS send failed: %s - reconnecting", err)
            await self.close()
            raise

    async def batch(self, commands: Sequence[str]) -> list[GHLResponse]:
        """Run all commands over one persistent WebSocket connection.

        If the connection drops, only the commands that have not been
        answered yet are retried on a fresh connection (resume), not the
        whole batch.
        """
        if not commands:
            return []
        async with self._lock:
            total = len(commands)
            results: list[GHLResponse] = []
            pending = list(commands)
            last_error: GHLConnectionError | None = None
            for attempt in range(self.attempts):
                try:
                    await self.ensure_connected()
                    for cmd in pending:
                        results.append(await self._send_unlocked(cmd))
                    return results
                except GHLConnectionError as err:
                    last_error = err
                    _LOGGER.debug("WS batch failed (attempt %d/%d): %s",
                                  attempt + 1, self.attempts, err)
                    done = len(results)
                    if done < total:
                        pending = list(commands)[done:]
                        _LOGGER.debug("WS resuming with %d of %d commands",
                                      len(pending), total)
                    await self.close()
                    if attempt < self.attempts - 1:
                        await asyncio.sleep(0.5 * (attempt + 1))
            assert last_error is not None
            raise last_error

    async def set_value(self, command: str) -> object:
        response = await self.send(command)
        return response.to_value(command)


def _decode_payload(raw: bytes) -> str:
    """Decode device bytes: UTF-8 when valid, otherwise Latin-1.

    Device names (DESCRIPTION) come back as Latin-1 on some firmware (e.g.
    a German umlaut name). The WebSocket spec demands UTF-8 for text frames
    and raw TCP has no encoding rule at all, so both transports tolerate
    either encoding here.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    return raw.decode("latin-1", "replace")


# --- GHL API command builders ---

def sensor_actvalue(index: int) -> str:
    return f"Get Sensor[{index}] ActValue"

def sensor_heatsink() -> str:
    return "Get Sensor ActValue"

def doser_fill(index: int) -> str:
    return f"Get Doser[{index}] FillLevel"

def doser_capacity(index: int) -> str:
    return f"Get Doser[{index}] Capacity"

def flow_act(index: int) -> str:
    return f"Get FlowSensor[{index}] ActFlow"

def switch_state(index: int) -> str:
    return f"Get SwitchChannel[{index}] ActState"

def switch_current(index: int) -> str:
    return f"Get SwitchChannel[{index}] ActCurrent"

def level_state(index: int) -> str:
    return f"Get LevelSensor[{index}] ActState"

def kh_value() -> str:
    return "Get KHDirector ActValue"

def kh_desvalue() -> str:
    return "Get KHDirector DesValue"

def ion_value(index: int) -> str:
    return f"Get IonDirector[{index}] ActValue"

def ion_desvalue(index: int) -> str:
    return f"Get IonDirector[{index}] DesValue"

def illum_brightness(index: int) -> str:
    return f"Get Illumination[{index}] ActBrightness"

def system_firmware() -> str:
    return "Get System Firmware"

def system_serial_number() -> str:
    return "Get System SerialNumber"

def system_unixtime() -> str:
    return "Get System UnixTime"

def description(resource: str, index: int) -> str:
    return f"Get {resource}[{index}] Description"

def data_record(resource: str, index: int | None, record: int) -> str:
    prefix = f"{resource}[{index}]" if index is not None else resource
    return f"Get {prefix} DataRecord[{record}]"

def feed_pause(index: int, start: bool) -> str:
    return f"Set SpecialFunction FeedPause[{index}] {'1' if start else '0'}"

def water_change(index: int, start: bool) -> str:
    return f"Set SpecialFunction WaterChange[{index}] {'1' if start else '0'}"

def maintenance(index: int, start: bool) -> str:
    return f"Set SpecialFunction Maintenance[{index}] {'1' if start else '0'}"

def thunderstorm(duration: int) -> str:
    return f"Set SpecialFunction Thunderstorm {duration}"

def light_scene(index: int, state: bool, fadetime: int | None = None) -> str:
    command = f"Set SpecialFunction LightScene[{index}] {'1' if state else '0'}"
    if fadetime is not None:
        command += f", {fadetime}"
    return command

def kh_start_action() -> str:
    return "Set KHDirector StartAction 1"

def kh_set_desvalue(value: float) -> str:
    return f"Set KHDirector DesValue {value:g}"

def ion_start_action(index: int) -> str:
    return f"Set IonDirector[{index}] StartAction 1"
