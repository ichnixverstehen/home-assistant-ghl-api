#!/usr/bin/env python3
"""GHL API dry-test / CLI dashboard.

Two documented transports, selectable via ``--transport``:

* ``ws``   - multi-client WebSocket ``ws://<host>/ghl-api/`` (default, up to
             25 clients, one persistent connection, works alongside other
             software),
* ``tcp``  - single-client TCP API on port 10002 (fallback).

Standalone tool - no Home Assistant needed. It mirrors the command strings
used by the HA integration (custom_components/ghl) so it can be used to
verify on real hardware which resources answer with ACK and which are
rejected with NACK before installing the integration.

Usage:
  python3 ghl_dashboard.py --host 192.0.2.50          # live dashboard (WS)
  python3 ghl_dashboard.py --host 192.0.2.50 --once   # single snapshot
  python3 ghl_dashboard.py --host 192.0.2.50 --transport tcp --once
  python3 ghl_dashboard.py --raw "Get Sensor[1] ActValue" --host ... --logging
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import os
import re
import struct
import sys
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

# ---------------------------------------------------------------------------
# Protocol layer (identical to custom_components/ghl/ghl_api.py logic)
# ---------------------------------------------------------------------------

_NACK_RE = re.compile(r"NACK\s*\((-?\d+)\)", re.IGNORECASE)

DEFAULT_PORT = 10002

# ---------------------------------------------------------------------------
# Communication logging (--logging / --log-file)
# ---------------------------------------------------------------------------

log = logging.getLogger("ghl.comm")

_OPNAMES = {0x1: "TEXT", 0x2: "BIN", 0x8: "CLOSE", 0x9: "PING", 0xA: "PONG"}


def _opname(opcode: int) -> str:
    return _OPNAMES.get(opcode, f"0x{opcode:X}")


def setup_logging(args) -> None:
    """Route every communication event (frames, timestamps, durations) to the log."""
    log.setLevel(logging.DEBUG)
    log.propagate = False
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if getattr(args, "log_file", None):
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    fmt = logging.Formatter("%(asctime)s.%(msecs)03d  %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)


class GHLConnectionError(Exception):
    """Device unreachable or protocol violated."""


def _decode(raw: bytes) -> str:
    """Decode device bytes: UTF-8 when valid, otherwise Latin-1.

    Device names (DESCRIPTION) come back as Latin-1 on some firmware (e.g.
    a German umlaut name), while the WebSocket spec demands UTF-8 for text frames -
    so tolerate both.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    return raw.decode("latin-1", "replace")


def parse_response(command: str, line: str) -> tuple[bool, object, Optional[int]]:
    """Parse one AP line. Returns (ok, value, error_code).

    Handles the documented API v1.1 reply format (``ACK <value>``, text in
    quotes: ``ACK <"Display tank">``) and plain old-firmware replies.
    """
    line = line.strip()
    upper = line.upper()
    if upper.startswith("ACK"):
        raw = line[3:].strip()
        if raw.startswith("<") and raw.endswith(">"):
            raw = raw[1:-1].strip()
        value: object
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            value = raw[1:-1]
        else:
            try:
                value = int(raw)
            except ValueError:
                try:
                    value = float(raw)
                except ValueError:
                    value = raw
        return (True, value if raw else "", None)
    if upper.startswith("NACK"):
        match = _NACK_RE.search(line)
        code = int(match.group(1)) if match else None
        return (False, None, code)
    raise GHLConnectionError(f"Unexpected response to {command!r}: {line!r}")


class GHLClient:
    """Async TCP client with retry-safe, chunked command sessions."""

    def __init__(self, host: str, port: int = DEFAULT_PORT, timeout: float = 5.0,
                 chunk_size: int = 6, max_attempts: int = 3):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.chunk_size = chunk_size
        self.max_attempts = max_attempts
        self.drain = False
        # Adaptive newline detection: some firmware terminates replies with
        # '\n', some do not. Waiting for a terminator that never comes would
        # waste the full grace period on EVERY command, so after a few
        # terminator-less replies we switch to plain buffer reads.
        self._no_nl_streak = 0
        self._raw_reads = False

    async def _connect(self):
        log.debug("TCP  connect -> %s:%s (timeout %.1fs)",
                  self.host, self.port, self.timeout)
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self.timeout
            )
        except Exception as err:
            log.debug("TCP  connect FAILED %s:%s: %s", self.host, self.port, err)
            raise GHLConnectionError(
                f"Cannot connect to {self.host}:{self.port}: {err}"
            ) from err
        log.debug("TCP  connected %s:%s", self.host, self.port)
        return reader, writer

    async def _recv(self, reader: asyncio.StreamReader) -> str:
        """Read one reply line, tolerant of missing newline terminators.

        Tries ``readuntil('\\n')`` with a short grace period first. If the
        reply arrives without a terminator, the bytes that already arrived
        are read from the buffer - and after a few such occurrences the
        readuntil attempt is skipped entirely (``_raw_reads``), so no command
        wastes a full second waiting for a terminator this firmware never
        sends.
        """
        if not self._raw_reads:
            grace = min(self.timeout, 1.0)
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\n"), grace)
                self._no_nl_streak = 0
                return _decode(raw).strip()
            except (TimeoutError, asyncio.IncompleteReadError):
                pass
            raw = await asyncio.wait_for(reader.read(65536), self.timeout)
            text = _decode(raw).strip()
            # Only count as "no terminator" when a complete reply arrived;
            # a partial/garbled buffer must not flip the mode.
            if text.upper().startswith(("ACK", "NACK")):
                self._no_nl_streak += 1
                if self._no_nl_streak >= 3:
                    self._raw_reads = True
                    log.debug("TCP  replies carry no line terminator - "
                              "switching to buffer reads (no more 1s waits)")
            else:
                self._no_nl_streak = 0
            return text
        raw = await asyncio.wait_for(reader.read(65536), self.timeout)
        return _decode(raw).strip()

    async def _drain_banner(self, reader: asyncio.StreamReader) -> Optional[str]:
        """Optionally consume one initial line that is not an API reply."""
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\n"), 0.3)
        except Exception:
            return None
        line = _decode(raw).strip()
        if line.upper().startswith(("ACK", "NACK")):
            return None  # already a reply (should not happen at connect)
        return line

    async def batch(self, commands: list[str]) -> list[tuple[bool, object, Optional[int]]]:
        """Send several commands over several short connections, retry-safe.

        The GHL TCP server serves ONE client at a time and resets new
        connections while another client (e.g. GHL Control Center) holds it.
        Commands are therefore split into small chunks, each sent over its
        own connection and retried a few times with backoff before giving up.
        """
        if not commands:
            return []
        results: list[tuple[bool, object, Optional[int]]] = []
        chunk_size = self.chunk_size
        max_attempts = self.max_attempts
        for start in range(0, len(commands), chunk_size):
            chunk = commands[start : start + chunk_size]
            last_error: Optional[GHLConnectionError] = None
            for attempt in range(max_attempts):
                try:
                    if attempt:
                        log.debug("TCP  retry chunk (%d/%d, %d commands)",
                                  attempt + 1, max_attempts, len(chunk))
                    results.extend(await self._batch_once(chunk))
                    last_error = None
                    break
                except GHLConnectionError as err:
                    last_error = err
                    log.debug("TCP  chunk failed (attempt %d/%d): %s",
                              attempt + 1, max_attempts, err)
                    # note: err already carries the exception type from _batch_once
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(0.5 * (attempt + 1))
            if last_error is not None and commands[:1]:
                raise GHLConnectionError(
                    f"Chunk of {len(chunk)} commands failed after {max_attempts} "
                    f"attempts: {last_error}"
                )
        return results

    async def _batch_once(self, commands: list[str]) -> list:
        """Send one chunk over a single connection with one reply per command."""
        reader, writer = await self._connect()
        try:
            if getattr(self, "drain", False) and commands:
                banner = await self._drain_banner(reader)
                if banner:
                    print(f"[banner] {banner!r}", file=sys.stderr)
            results = []
            for cmd in commands:
                t0 = time.perf_counter()
                log.debug("TCP  TX  %s", cmd)
                writer.write((cmd + "\n").encode("ascii"))
                await writer.drain()
                line = await self._recv(reader)
                log.debug("TCP  RX  (%6.1f ms) %s",
                          (time.perf_counter() - t0) * 1000.0, line)
                results.append(parse_response(cmd, line))
            return results
        except GHLConnectionError:
            raise
        except Exception as err:
            raise GHLConnectionError(
                f"Batch of {len(commands)} commands failed: {type(err).__name__}: {err}"
            ) from err
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class WSGHLClient:
    """Async WebSocket client for the documented multi-client API endpoint.

    The GHL reference offers ``ws://<ip>/ghl-api/`` as an alternative to the
    single-client TCP port. It uses plain text frames and supports up to 25
    clients at the same time. A few documented quirks are handled here:

    * on connect the device sends two unsolicited lines (``greetings client #x``
      and ``server->count() #y``) which are skipped,
    * replies are broadcast to every connected client, so only replies that look
      like ``ACK``/``NACK`` are consumed,
    * replies are currently delivered twice - the immediate duplicate is dropped.

    Implemented with the Python standard library only (no 'websockets' needed).
    """

    _DUP_GRACE = 0.04
    # Duplicate replies cost ~40 ms per command if waited for. Skip the wait
    # once a firmware has proven clean for _DUP_PROBE_AFTER commands, and
    # re-check every _DUP_RECHECK_EVERY commands so a firmware that starts
    # duplicating later is noticed again.
    _DUP_PROBE_AFTER = 10
    _DUP_RECHECK_EVERY = 100

    def __init__(self, host: str, port: int = 80, timeout: float = 5.0,
                 path: str = "/ghl-api/", max_attempts: int = 3):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.path = path
        self.max_attempts = max_attempts
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._prepend: deque = deque()
        self._reader_task: Optional[asyncio.Task] = None
        self._closed = True
        self._clean_sends = 0

    # ------------------------------------------------------------------ open

    async def ensure_connected(self) -> None:
        if self._writer is not None and not self._closed:
            return
        log.debug("WS   connect -> %s:%s (timeout %.1fs)",
                  self.host, self.port, self.timeout)
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self.timeout
            )
        except Exception as err:
            log.debug("WS   connect FAILED %s:%s: %s", self.host, self.port, err)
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
        t0 = time.perf_counter()
        log.debug("WS   TX handshake -> ws://%s:%s%s", self.host, self.port, self.path)
        try:
            writer.write(request.encode("ascii"))
            await writer.drain()
            response = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), self.timeout
            )
        except Exception as err:
            writer.close()
            log.debug("WS   handshake FAILED: %s", err)
            raise GHLConnectionError(f"WebSocket handshake failed: {err}") from err

        head = response.decode("iso-8859-1", "replace").split("\r\n")
        status = head[0].split(" ", 2) if head else []
        if len(status) < 2 or status[1] != "101":
            writer.close()
            log.debug("WS   handshake rejected: %s", head[0])
            raise GHLConnectionError(f"WebSocket handshake rejected: {head[0]!r}")
        log.debug("WS   handshake OK (%.1f ms) %s",
                  (time.perf_counter() - t0) * 1000.0, head[0])

        self._reader, self._writer = reader, writer
        self._closed = False
        self._queue = asyncio.Queue()
        self._prepend.clear()
        self._reader_task = asyncio.create_task(self._frame_loop())

    async def close(self) -> None:
        if self._writer is not None:
            log.debug("WS   closing connection")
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

    # ------------------------------------------------------------- framing

    async def _frame_loop(self) -> None:
        try:
            while not self._closed:
                opcode, payload = await self._read_frame()
                if opcode == 0x8:            # close
                    break
                text = _decode(payload).strip() if opcode in (0x1, 0x9, 0xA) else ""
                log.debug("WS   RX [%s, %d B] %s", _opname(opcode), len(payload), text)
                if opcode == 0x9:            # ping -> pong
                    await self._write_frame(0xA, payload)
                    continue
                if opcode == 0x1:            # text
                    await self._queue.put(text)
        except Exception as err:
            log.debug("WS   frame loop ended: %s: %s", type(err).__name__, err)
            await self._queue.put(None)      # sentinel: connection lost
        finally:
            self._closed = True
            await self._queue.put(None)

    async def _read_frame(self) -> tuple[int, bytes]:
        def recv(n: int):
            return asyncio.wait_for(self._reader.readexactly(n), self.timeout)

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
        shown = _decode(payload).strip() if opcode in (0x1, 0x9, 0xA) else ""
        log.debug("WS   TX [%s, %d B] %s", _opname(opcode), n, shown)

    # ------------------------------------------------------------ requests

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

    async def send(self, command: str) -> tuple[bool, object, Optional[int]]:
        """Send one command on the (reused) connection and return its reply."""
        await self.ensure_connected()
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.timeout
            t0 = time.perf_counter()
            await self._write_frame(0x1, (command + "\n").encode("ascii"))
            line = await self._pop_reply(deadline)
            log.debug("WS   reply for %r after %.1f ms: %s",
                      command, (time.perf_counter() - t0) * 1000.0, line)
            parsed = parse_response(command, line)
            # The reference notes replies are delivered twice. Swallow the
            # immediate duplicate so a following request is never confused -
            # but skip the wait once a firmware has proven not to duplicate
            # (firmware 7.52 does not), re-checking periodically.
            if (self._clean_sends < self._DUP_PROBE_AFTER
                    or (self._clean_sends > 0
                        and self._clean_sends % self._DUP_RECHECK_EVERY == 0)):
                try:
                    extra = await asyncio.wait_for(self._queue.get(), self._DUP_GRACE)
                    if extra is not None and extra.strip() == line.strip():
                        log.debug("WS   duplicate reply dropped: %s", line)
                        self._clean_sends = 0
                    else:
                        if extra is not None:
                            self._prepend.append(extra)  # preserve ordering
                        self._clean_sends += 1
                except asyncio.TimeoutError:
                    self._clean_sends += 1
            else:
                self._clean_sends += 1
            return parsed
        except GHLConnectionError as err:
            log.debug("WS   send failed: %s - reconnecting", err)
            await self.close()
            raise

    async def batch(self, commands: list[str]) -> list[tuple[bool, object, Optional[int]]]:
        """Run all commands over one persistent WebSocket connection.

        Unlike the TCP client there is no chunking: the connection is kept open
        (that is the point of the WebSocket interface). If the connection drops,
        only the commands that have not been answered yet are retried on a fresh
        connection (resume), not the whole batch.
        """
        if not commands:
            return []
        results: list[tuple[bool, object, Optional[int]]] = []
        pending = commands
        last_error: Optional[GHLConnectionError] = None
        for attempt in range(self.max_attempts):
            try:
                await self.ensure_connected()
                for cmd in pending:
                    results.append(await self.send(cmd))
                return results
            except GHLConnectionError as err:
                last_error = err
                log.debug("WS   batch failed (attempt %d/%d): %s",
                          attempt + 1, self.max_attempts, err)
                done = len(results)
                if done < len(commands):
                    pending = commands[done:]
                    log.debug("WS   resuming with %d of %d commands",
                              len(pending), len(commands))
                await self.close()
                if attempt < self.max_attempts - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        assert last_error is not None
        raise last_error


def make_client(args, timeout: Optional[float] = None):
    """Build the transport selected via ``--transport`` (tcp or ws)."""
    if getattr(args, "transport", "tcp") == "ws":
        return WSGHLClient(args.host, args.port or 80,
                           timeout or args.timeout, max_attempts=args.retries)
    client = GHLClient(args.host, args.port or DEFAULT_PORT,
                       timeout or args.timeout,
                       chunk_size=args.chunk, max_attempts=args.retries)
    client.drain = getattr(args, "drain", False)
    return client


# ---------------------------------------------------------------------------
# Command builders (mirror of the HA integration)
# ---------------------------------------------------------------------------

def sensor_actvalue(i): return f"Get Sensor[{i}] ActValue"
def sensor_desvalue(i): return f"Get Sensor[{i}] DesValue"
def sensor_heatsink(): return "Get Sensor ActValue"
def switch_state(i): return f"Get SwitchChannel[{i}] ActState"
def switch_current(i): return f"Get SwitchChannel[{i}] ActCurrent"
def doser_fill(i): return f"Get Doser[{i}] FillLevel"
def doser_capacity(i): return f"Get Doser[{i}] Capacity"
def flow_act(i): return f"Get FlowSensor[{i}] ActFlow"
def level_state(i): return f"Get LevelSensor[{i}] ActState"
def kh_value(): return "Get KHDirector ActValue"
def kh_desvalue(): return "Get KHDirector DesValue"
def ion_value(i): return f"Get IonDirector[{i}] ActValue"
def ion_desvalue(i): return f"Get IonDirector[{i}] DesValue"
def illum_brightness(i): return f"Get Illumination[{i}] ActBrightness"
def illum_masterbrightness(): return "Get Illumination MasterBrightness"
def system_firmware(): return "Get System Firmware"
def system_serial(): return "Get System SerialNumber"
def system_unixtime(): return "Get System UnixTime"


def description_of(resource: str, i: int) -> str:
    return f"Get {resource}[{i}] Description"


# ---------------------------------------------------------------------------
# Query registry
# ---------------------------------------------------------------------------

@dataclass
class Query:
    name: str
    label: str
    unit: str
    cmd: str
    kind: str
    name_cmd: Optional[str] = None   # DESCRIPTION query; reply replaces the label
    set_cmd: Optional[str] = None    # DESVALUE query; reply shown inline on the value row


def _queries_range(name: str, count: int, resource: str, kind: str, label: str,
                   unit: str, cmd_builder, with_name: bool, set_builder=None) -> list[Query]:
    out = []
    for i in range(count):
        out.append(Query(
            f"{name}_{i}",
            f"{label} {i + 1}",
            unit,
            cmd_builder(i),
            kind,
            name_cmd=description_of(resource, i) if with_name else None,
            set_cmd=set_builder(i) if set_builder else None,
        ))
    return out


def build_queries(max_sensor=32, max_switch=64, max_doser=32, max_flow=4,
                  max_level=16, max_ion=5, max_illum=32, max_timer=32) -> list[Query]:
    """Full documented per-model index ranges (ProfiLux-Volumen; the scan then
    narrows these down to the detected model, see _classify/_allowed)."""
    queries: list[Query] = []
    queries += _queries_range("sensor", max_sensor, "Sensor", "sensor",
                              "Sensor", "", sensor_actvalue,
                              with_name=True, set_builder=sensor_desvalue)
    queries.append(Query("heatsink", "Heatsink Temp", "°C", sensor_heatsink(), "heatsink"))
    for i in range(max_switch):
        queries.append(Query(f"switch_{i}_state", f"Switch {i + 1}", "", switch_state(i),
                             "switch", name_cmd=description_of("SwitchChannel", i)))
        queries.append(Query(f"switch_{i}_current", f"Switch {i + 1} I", "A",
                             switch_current(i), "switch"))
    for i in range(max_doser):
        queries.append(Query(f"doser_{i}_fill", f"Doser {i + 1} Fill", "ml", doser_fill(i),
                             "doser", name_cmd=description_of("Doser", i)))
        queries.append(Query(f"doser_{i}_capacity", f"Doser {i + 1} Cap", "ml",
                             doser_capacity(i), "doser"))
    for i in range(max_flow):
        queries.append(Query(f"flow_{i}_rate", f"Flow {i + 1}", "l/h", flow_act(i), "flow",
                             name_cmd=description_of("FlowSensor", i)))
    for i in range(max_level):
        queries.append(Query(f"level_{i}_state", f"Level {i + 1}", "", level_state(i),
                             "level", name_cmd=description_of("LevelSensor", i)))
    for i in range(max_timer):
        queries.append(Query(f"timer_{i}", f"Timer {i + 1}", "", description_of("Timer", i),
                             "timer"))
    for i in range(max_ion):
        queries.append(Query(f"ion_{i}_value", f"Ion {i + 1}", "", ion_value(i), "ion"))
        queries.append(Query(f"ion_{i}_desvalue", f"Ion {i + 1} Set", "", ion_desvalue(i), "ion"))
    queries.append(Query("kh_value", "KH Value", "dKH", kh_value(), "kh"))
    queries.append(Query("kh_desvalue", "KH Setpoint", "dKH", kh_desvalue(), "kh"))
    queries.append(Query("illum_master", "Master", "%", illum_masterbrightness(), "illum"))
    queries += _queries_range("illum", max_illum, "Illumination", "illum",
                              "Illum", "%", illum_brightness, with_name=True)
    queries.append(Query("system_firmware", "Firmware", "", system_firmware(), "system"))
    queries.append(Query("system_serial", "Serial No", "", system_serial(), "system"))
    queries.append(Query("system_unixtime", "Unix Time", "", system_unixtime(), "system"))
    return queries


# ---------------------------------------------------------------------------
# Dashboard rendering
# ---------------------------------------------------------------------------

_GROUP_TITLES = [
    ("sensor", "Sensors (SENSOR[i] ACTVALUE, DESVALUE)"),
    ("heatsink", "Heatsink temperature (SENSOR ACTVALUE - Mitras)"),
    ("switch", "Switch channels (SWITCHCHANNEL ACTSTATE / ACTCURRENT)"),
    ("doser", "Dosing pumps (DOSER FILLLEVEL / CAPACITY)"),
    ("flow", "Flow sensors (FLOWSENSOR ACTFLOW)"),
    ("level", "Level sensors (LEVELSENSOR ACTSTATE)"),
    ("timer", "Timers (TIMER DESCRIPTION - names only)"),
    ("kh", "KH Director"),
    ("ion", "ION Director"),
    ("illum", "Illumination (ACTBRIGHTNESS / MASTERBRIGHTNESS)"),
    ("system", "System"),
]


def _fmt(value: object) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _sw_state(value: object) -> str:
    return "ON " if value and value != 0 else "OFF"


def _lv_state(value: object) -> str:
    return "TRIPPED" if value and value != 0 else "clear"


def _render(app) -> str:
    lines = []
    use_color = app.color
    color = lambda code, s: f"\033[{code}m{s}\033[0m" if use_color else s

    green = lambda s: color("32", s)
    red = lambda s: color("31", s)
    yellow = lambda s: color("33", s)
    dim = lambda s: color("2", s)
    bold = lambda s: color("1", s)

    model = app.model
    ack = sum(1 for r in app.available.values() if r[0])
    total = len(app.available)
    stamp = time.strftime("%H:%M:%S", time.localtime(app.last_ok))

    lines.append(bold("GHL API dry-test / dashboard"))
    lines.append(
        f"{app.host}:{app.port}  {dim('model:')} {model}  "
        f"{green(f'ACK {ack}/{total}')}  {dim('last update:')} {stamp}"
        + (f"  {red('CONNECTION LOST - retrying')}" if app.connection_lost else "")
    )
    lines.append("")

    for kind, title in _GROUP_TITLES:
        rows = [(q, app.values.get(q.name)) for q in app.queries if q.kind == kind]
        avail = [(q, v) for q, v in rows if app.available.get(q.name, (False,))[0]]
        if not avail:
            continue
        lines.append(bold(title))
        for q, v in avail:
            name = _display_name(app, q)
            if kind == "switch":
                if q.name.endswith("_current"):
                    lines.append(f"  {name:<16} {_fmt(v):>10} {q.unit}")
                else:
                    lines.append(f"  {name:<16} {green(_sw_state(v))}")
            elif kind == "level":
                lines.append(f"  {name:<16} {red(_lv_state(v)) if v else green(_lv_state(v))}")
            elif kind == "sensor" and app.sets.get(q.name) is not None:
                setpoint = f"  {dim('set')} {_fmt(app.sets[q.name])}"
                lines.append(f"  {name:<16} {_fmt(v):>10} {q.unit}{setpoint}")
            elif q.name == "system_unixtime":
                try:
                    epoch = int(str(v).rstrip(".0"))
                    human = time.strftime("%Y-%m-%d %H:%M:%S",
                                          time.localtime(epoch))
                    lines.append(f"  {name:<16} {_fmt(v):>10}  {dim(human)}")
                    continue
                except (TypeError, ValueError):
                    pass
                lines.append(f"  {name:<16} {_fmt(v):>12}")
            elif kind == "doser":
                lines.append(f"  {name:<16} {_fmt(v):>10} {q.unit}")
            else:
                lines.append(f"  {name:<16} {_fmt(v):>12} {q.unit}")
        lines.append("")

    unavailable = [q for q in app.queries if not app.available.get(q.name, (False,))[0]]
    if unavailable and not app.hide_unavailable:
        if len(unavailable) > 12:
            code_count: dict = {}
            for q in unavailable:
                c = app.available.get(q.name, (False, None))[1]
                code_count[c] = code_count.get(c, 0) + 1
            codes_txt = ", ".join(
                f"{-abs(c)} x{n}" if c else f"(NACK) x{n}"
                for c, n in sorted(code_count.items())
            )
            lines.append(bold(f"Not available: {len(unavailable)}/{len(app.available)} "
                              f"slots NACK - skipped automatically"))
            lines.append(dim(f"  {codes_txt}"))
        else:
            lines.append(bold("Not available (NACK) - skipped automatically"))
            for q in unavailable:
                code = app.available.get(q.name, (False, None))[1]
                code_txt = f"(-{abs(code)})" if code else "(NACK)"
                lines.append(f"  {dim(f'{q.label:<16} {q.cmd:<45} {code_txt}')}")
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

@dataclass
class App:
    host: str
    port: int
    transport: str
    interval: float
    timeout: float
    once: bool
    verbose: bool
    hide_unavailable: bool
    color: bool
    drain: bool
    max_sensor: int
    max_switch: int
    max_doser: int
    max_flow: int
    max_level: int
    max_ion: int
    max_illum: int
    max_timer: int

    queries: list  = None
    available: dict = None
    values: dict = None
    names: dict = None
    sets: dict = None
    probe: dict = None
    model: str = "GHL device"
    last_ok: float = 0.0
    connection_lost: bool = False
    api_disabled: bool = False
    chunk: int = 6
    retries: int = 3


def _model_probe_commands() -> list[str]:
    """Small probe batch used to classify the device before the full scan."""
    return [
        sensor_heatsink(),
        switch_state(0),
        illum_brightness(0),
        doser_fill(0),
        flow_act(0),
        level_state(0),
        ion_value(0),
        kh_value(),
        system_firmware(),
        system_serial(),
    ]


def _classify(probe: dict) -> tuple[Optional[str], int]:
    """Return (model, illum_max) from the probe results.

    Indices differ per model (reference: "Indexes and ranges"):
      ProfiLux:  SENSOR 0-31, ILLUMINATION 0-31, SWITCHCHANNEL 0-63, TIMER 0-31,
                 DOSER 0-31, FLOWSENSOR 0-3, LEVELSENSOR 0-15, IONDIRECTOR 0-4
      Mitras LX7: only ILLUMINATION 0-7 + indexless SENSOR (heatsink)
      Mitras LX8: ILLUMINATION 0-12 + indexless SENSOR (heatsink)
    """
    ok = {cmd: res[0] for cmd, res in probe.items()}
    if ok.get(switch_state(0)):
        return "ProfiLux 4", 32
    if ok.get(sensor_heatsink()):
        # Mitras: distinguish LX7 (0-7) vs LX8 (0-12) by probing channel 8.
        return "Mitras LX7", 8
    return None, 32


def _commands_and_slots(queries: list) -> tuple[list[str], list[tuple]]:
    commands: list[str] = []
    slots: list[tuple] = []
    for q in queries:
        slots.append((q, "value"))
        commands.append(q.cmd)
        if q.name_cmd:
            slots.append((q, "name"))
            commands.append(q.name_cmd)
        if q.set_cmd:
            slots.append((q, "set"))
            commands.append(q.set_cmd)
    return commands, slots


def _allowed(model: Optional[str], illum_max: int, q: Query) -> bool:
    if model is None:
        return True  # unclassified - probe everything, NACKs will tell
    if model == "ProfiLux 4":
        return True
    # Mitras
    if q.kind == "heatsink":
        return True
    if q.kind == "illum":
        if q.name == "illum_master":
            return True
        return int(q.name.split("_")[1]) < illum_max
    return False


def _display_name(app, q: Query) -> str:
    cands = [q.name]
    if q.name.endswith("_current"):
        cands.append(q.name[: -len("_current")] + "_state")
    elif q.name.endswith("_capacity"):
        cands.append(q.name[: -len("_capacity")] + "_fill")
    for c in cands:
        n = app.names.get(c)
        if n:
            return str(n)
    return q.label


async def _scan(app: App, client: GHLClient) -> None:
    app.available = {}

    probe_cmds = _model_probe_commands()
    probe_results = await client.batch(probe_cmds)
    app.probe = dict(zip(probe_cmds, probe_results))

    model, illum_max = _classify(app.probe)
    if model is not None:
        app.model = model
        eff_queries = [q for q in app.queries if _allowed(model, illum_max, q)]
        if model.startswith("Mitras"):
            r8 = (await client.batch([illum_brightness(8)]))[0]
            if r8[0]:
                app.model = "Mitras LX8"
                illum_max = 13
            eff_queries = [q for q in app.queries if _allowed(app.model, illum_max, q)]
    else:
        eff_queries = app.queries

    if app.verbose:
        print(f"model={app.model}  eff_queries={len(eff_queries)} "
              f"(of {len(app.queries)} possible)",
              file=sys.stderr, flush=True)

    commands, slots = _commands_and_slots(eff_queries)
    print(f"probing {len(commands)} commands across {len(eff_queries)} resources "
          f"({app.model}) ...",
          file=sys.stderr, flush=True)
    responses = await client.batch(commands)
    for (q, role), res in zip(slots, responses):
        ok, value, code = res
        if role == "value":
            app.available[q.name] = (ok, code)
        elif ok:
            if role == "name":
                app.names[q.name] = value
            else:  # set_cmd (DESVALUE)
                app.sets[q.name] = value

    codes = {code for (ok, code) in app.available.values() if not ok and code is not None}
    all_off = app.available and not any(ok for ok, _code in app.available.values())
    if all_off and codes == {-105}:
        app.api_disabled = True
        use_color = app.color
        red = lambda s: f"\033[31m{s}\033[0m" if use_color else s
        print(
            red("\n!! All GET commands answered NACK (-105) - the GHL API is "
                "DISABLED (or read-only) on the device.\n"
                "   Enable it in your GHL software: System -> GHL API -> "
                "\"Full access\" or \"Read only\", then run again.\n"),
            file=sys.stderr,
            flush=True,
        )
    else:
        app.api_disabled = False

    if app.verbose:
        print(f"scan: {sum(r[0] for r in app.available.values())}/{len(app.available)} "
              f"resources answered ACK, model={app.model}", file=sys.stderr, flush=True)


async def _poll(app: App, client: GHLClient) -> None:
    """Fetch values for currently available queries, keeping last values."""
    active = [q for q in app.queries if app.available.get(q.name, (False, None))[0]]
    if active:
        responses = await client.batch([q.cmd for q in active])
        for q, (ok, value, code) in zip(active, responses):
            if ok:
                app.values[q.name] = value
            elif app.verbose:
                print(f"poll {q.name}: NACK ({code}) - kept last value", file=sys.stderr, flush=True)
    app.last_ok = time.time()


def _print_hints() -> None:
    """Print troubleshooting guidance after a connection/reply problem."""
    print(
        "\nTroubleshooting:\n"
        "  1) Is the port reachable?  nc -zvw3 <host> 10002   (or on Windows: "
        "Test-NetConnection <host> -Port 10002)\n"
        "  2) WSL2/NAT: if Windows can reach the device but WSL2 cannot, "
        "the Windows Firewall usually blocks the WSL vNIC. Try mirrored "
        "networking (networkingMode=mirrored in .wslconfig), or run this script "
        "with Python directly on Windows first to isolate the network layer.\n"
        "  3) API enabled? The GHL API is switched OFF by default (also after "
        "every firmware update). Enable it in your GHL software under "
        "System -> GHL API and set it to 'Full access' or 'Read only'. When it "
        "is off, every command answers NACK (-105).\n"
        "  4) Required firmware: ProfiLux 4 >= 7.52, Mitras LX7 >= 1.22, "
        "Mitras LX8 >= 2.05.\n"
        "  5) Quick single-command test:\n"
        "     python3 ghl_dashboard.py --host <host> --probe --timeout 3\n"
        "  6) If the device replies without line breaks, --drain does not help; "
        "the tool detects terminator-less firmware automatically after a few "
        "replies and then reads from the buffer without waiting for '\\n' "
        "(otherwise every command would waste ~1s). Show raw replies "
        "with --probe.\n"
        "  7) Multi-client access: the default transport is the documented "
        "WebSocket interface (ws://<host>/ghl-api/, up to 25 clients) and "
        "works alongside other software. The TCP port 10002 (--transport tcp) "
        "serves exactly ONE client at a time, so parallel tools only work "
        "when nothing else is connected.",
        file=sys.stderr,
        flush=True,
    )


async def run_dashboard(app: App) -> int:
    if app.transport == "ws":
        client = WSGHLClient(app.host, app.port or 80, app.timeout,
                             max_attempts=app.retries)
    else:
        client = GHLClient(app.host, app.port or DEFAULT_PORT, app.timeout,
                           chunk_size=app.chunk, max_attempts=app.retries)
        client.drain = app.drain

    use_color = app.color
    clr = lambda c, s: f"\033[{c}m{s}\033[0m" if use_color else s

    print(
        f"connecting to {app.host}:{app.port} (timeout {app.timeout:g}s) "
        f"[{app.transport.upper()}] ...",
        file=sys.stderr,
        flush=True,
    )
    while True:
        try:
            await _scan(app, client)
            await _poll(app, client)
            app.connection_lost = False
            break
        except GHLConnectionError as err:
            print(clr("31", f"[scan] {err}"), file=sys.stderr, flush=True)
            _print_hints()
            if app.once:
                return 2
            print(f"retrying in {app.interval:.0f}s ...", file=sys.stderr, flush=True)
            await asyncio.sleep(app.interval)

    if app.once:
        print(_render(app))
        return 0

    failed_polls = 0
    while True:
        try:
            await _poll(app, client)
            app.connection_lost = False
            failed_polls = 0
        except GHLConnectionError:
            failed_polls += 1
            app.connection_lost = True
            if failed_polls == 1:
                print(clr("31", "[poll] connection lost - retrying"), file=sys.stderr, flush=True)

        if use_color:
            print("\033[2J\033[H", end="")
        print(_render(app))
        try:
            await asyncio.sleep(app.interval)
        except asyncio.CancelledError:
            break
    return 0


def _create_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="GHL API dry-test / CLI dashboard. Default transport is "
                    "the documented multi-client WebSocket ws://<host>/ghl-api/ "
                    "(port 80, up to 25 clients); --transport tcp falls back "
                    "to the single-client TCP API on port 10002."
    )
    p.add_argument("--host", required=True, help="Device IP or hostname")
    p.add_argument("--port", type=int, default=None,
                   help="Port (default: 80 for WebSocket, 10002 for TCP)")
    p.add_argument("--transport", choices=["ws", "tcp"], default="ws",
                   help="Transport: 'ws' (default; documented WebSocket "
                        "/ghl-api/, multi-client) or 'tcp' "
                        "(port 10002, single client)")
    p.add_argument("--interval", type=float, default=5.0, help="Poll interval in seconds")
    p.add_argument("--timeout", type=float, default=5.0, help="Per-reply timeout in seconds")
    p.add_argument("--chunk", type=int, default=6,
                   help="Commands per connection (TCP only; default 6)")
    p.add_argument("--retries", type=int, default=3,
                   help="Attempts per chunk before giving up (default 3)")
    p.add_argument("--once", action="store_true", help="Run a single snapshot and exit")
    p.add_argument("--drain", action="store_true",
                   help="Ignore one initial banner line per connection (only if your device sends one)")
    p.add_argument("--logging", action="store_true",
                    help="Log every communication event (frames sent/received with "
                         "timestamps and durations) to stderr")
    p.add_argument("--log-file", metavar="PATH",
                    help="Additionally write the communication log to this file")
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--hide-unavailable", action="store_true")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--sensors", type=int, default=32, help="Max sensor slots (ProfiLux 0-31)")
    p.add_argument("--switches", type=int, default=64, help="Max switch channels (ProfiLux 0-63)")
    p.add_argument("--dosers", type=int, default=32, help="Max dosing pumps (ProfiLux 0-31)")
    p.add_argument("--flows", type=int, default=4, help="Max flow sensors (0-3)")
    p.add_argument("--levels", type=int, default=16, help="Max level sensors (0-15)")
    p.add_argument("--ions", type=int, default=5, help="Max ION director channels (0-4)")
    p.add_argument("--illums", type=int, default=32, help="Max illumination channels (ProfiLux 0-31)")
    p.add_argument("--timers", type=int, default=32, help="Max timer names (ProfiLux 0-31)")
    p.add_argument("--raw", help="Send one raw command and print the response, then exit")
    p.add_argument("--probe", action="store_true",
                   help="Single command over one connection; show raw bytes, latency and parse "
                        "result (best first step to isolate network problems)")
    p.add_argument("--probe-command", default="Get Sensor[0] ActValue",
                   help="Command used by --probe (default: 'Get Sensor[0] ActValue')")
    p.add_argument("--history", metavar="RESOURCE",
                   help="Read stored measurement records, e.g. 'SENSOR[0]', "
                        "'KHDIRECTOR', 'DOSER[0]', then exit")
    p.add_argument("--records", type=int, default=120,
                   help="Max DATARECORD entries to read with --history (default 120)")
    return p


async def _probe_recv(reader: asyncio.StreamReader, timeout: float) -> Optional[bytes]:
    """Return raw reply bytes (or None on total timeout), newline-agnostic."""
    grace = min(timeout, 1.0)
    try:
        return await asyncio.wait_for(reader.readuntil(b"\n"), grace)
    except (TimeoutError, asyncio.IncompleteReadError):
        pass
    try:
        return await asyncio.wait_for(reader.read(4096), timeout)
    except TimeoutError:
        return None


async def _probe(args) -> int:
    if getattr(args, "transport", "tcp") == "ws":
        return await _probe_ws(args)

    print(f"connecting to {args.host}:{args.port} (up to {args.retries} attempts) ...",
          file=sys.stderr, flush=True)
    last_error: Optional[Exception] = None
    for attempt in range(args.retries):
        client = GHLClient(args.host, args.port, args.timeout)
        reader = writer = None
        try:
            reader, writer = await client._connect()
        except GHLConnectionError as err:
            last_error = err
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        elapsed_ms = 0.0
        raw: Optional[bytes] = None
        try:
            t0 = time.perf_counter()
            log.debug("TCP  TX (probe) %s", args.probe_command)
            writer.write((args.probe_command + "\n").encode("ascii"))
            await writer.drain()
            raw = await _probe_recv(reader, args.timeout)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            log.debug("TCP  RX (probe, %.1f ms) %r", elapsed_ms, raw)
        except Exception as err:
            last_error = err
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
        if raw is None:
            print(f"sent {args.probe_command!r} but got no reply within {args.timeout:g}s",
                  file=sys.stderr, flush=True)
            _print_hints()
            return 2
        text = _decode(raw).strip()
        ok, value, code = parse_response(args.probe_command, text)
        print(f"reply in {elapsed_ms:.0f} ms", flush=True)
        print(f"raw bytes: {raw!r}", flush=True)
        print(f"parsed:    ok={ok} value={value!r} error_code={code}", flush=True)
        return 0 if ok else 1

    print(f"error: {last_error}", file=sys.stderr, flush=True)
    _print_hints()
    return 2


async def _probe_ws(args) -> int:
    print(f"connecting to {args.host}:{args.port} [WS] (up to {args.retries} attempts) ...",
          file=sys.stderr, flush=True)
    client = WSGHLClient(args.host, args.port or 80, args.timeout,
                         max_attempts=args.retries)
    last_error: Optional[Exception] = None
    for attempt in range(args.retries):
        try:
            t0 = time.perf_counter()
            ok, value, code = await client.send(args.probe_command)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        except GHLConnectionError as err:
            last_error = err
            await client.close()
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        print(f"reply in {elapsed_ms:.0f} ms", flush=True)
        print(f"reply text:  ACK <{value!r}>" if ok else f"reply text:  NACK ({code})",
              flush=True)
        print(f"parsed:      ok={ok} value={value!r} error_code={code}", flush=True)
        return 0 if ok else 1
    await client.close()
    print(f"error: {last_error}", file=sys.stderr, flush=True)
    _print_hints()
    return 2


async def _history(args) -> int:
    """Read stored measurement records (DATARECORD) for a resource.

    Usage: --history "SENSOR[0]"   (also KHDIRECTOR, DOSER[0], IONDIRECTOR[0])
    Reads records until the device reports NACK (-104) = no more records.
    """
    import datetime

    resource = args.history
    client = make_client(args)
    print(f"reading history of {resource} (DATARECORD[0..]) ...",
          file=sys.stderr, flush=True)

    def record_cmd(record: int) -> str:
        return f"GET {resource} DATARECORD[{record}]"

    rows = []
    last_code: Optional[int] = None
    for record in range(args.records):
        try:
            ok, value, code = (await client.batch([record_cmd(record)]))[0]
        except GHLConnectionError as err:
            print(f"error: {err}", file=sys.stderr, flush=True)
            _print_hints()
            return 2
        if not ok:
            last_code = code
            if code == -104:
                break
            if record == 0:
                print(f"NACK ({code}) - {resource} has no DATARECORD support here.",
                      file=sys.stderr, flush=True)
                return 1
            break
        if isinstance(value, str):
            fields = value.split(",")
            if len(fields) >= 2:
                try:
                    ts = int(fields[0])
                    mask = int(fields[-1])
                    row_values = fields[1:-1]
                    rows.append((record, ts, row_values, mask))
                    continue
                except ValueError:
                    pass
        rows.append((record, value, [], 0))

    if not rows:
        if last_code:
            print(f"no records returned (last NACK: {last_code})",
                  file=sys.stderr, flush=True)
        return 1

    print(f"{'#':>3}  {'timestamp (local)':<20} {'values':<28} mask")
    for record, ts, row_values, mask in rows:
        stamp = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        vals = ", ".join(str(v) for v in row_values) if row_values else "-"
        print(f"{record:>3}  {stamp:<20} {vals:<28} {mask}")
    return 0


def main(argv=None) -> int:
    args = _create_parser().parse_args(argv)
    args.port = args.port or (80 if args.transport == "ws" else DEFAULT_PORT)
    if args.logging:
        setup_logging(args)

    if args.raw:
        async def _raw():
            client = make_client(args)
            try:
                ok, value, code = (await client.batch([args.raw]))[0]
            except GHLConnectionError as err:
                print(f"error: {err}", file=sys.stderr, flush=True)
                return 2
            if ok:
                print(f"ACK  <{value!r}>")
            else:
                print(f"NACK ({code})")
            return 0
        return asyncio.run(_raw())

    if args.probe:
        return asyncio.run(_probe(args))

    if args.history:
        return asyncio.run(_history(args))

    app = App(
        host=args.host,
        port=args.port,
        transport=args.transport,
        interval=args.interval,
        timeout=args.timeout,
        once=args.once,
        verbose=args.verbose,
        hide_unavailable=args.hide_unavailable,
        color=(not args.no_color) and sys.stdout.isatty(),
        drain=args.drain,
        chunk=args.chunk,
        retries=args.retries,
        max_sensor=args.sensors,
        max_switch=args.switches,
        max_doser=args.dosers,
        max_flow=args.flows,
        max_level=args.levels,
        max_ion=args.ions,
        max_illum=args.illums,
        max_timer=args.timers,
    )
    app.queries = build_queries(
        max_sensor=args.sensors, max_switch=args.switches, max_doser=args.dosers,
        max_flow=args.flows, max_level=args.levels, max_ion=args.ions,
        max_illum=args.illums, max_timer=args.timers,
    )
    app.available = {}
    app.values = {}
    app.names = {}
    app.sets = {}
    app.probe = {}

    try:
        return asyncio.run(run_dashboard(app))
    except KeyboardInterrupt:
        print("aborted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())