# GHL CLI Dashboard & Dry-Test Tool

`ghl_dashboard.py` is a standalone command-line tool for **GHL ProfiLux 4 / 4.1** and **Mitras LX7 / LX8** controllers. It talks the [documented GHL API](https://www.aquariumcomputer.com/software/ghl-api/) directly — no Home Assistant, no third-party Python packages needed (Python ≥ 3.10, standard library only).

Use it to:

- verify on real hardware which resources answer with `ACK` and which are rejected with `NACK` **before** installing the integration,
- watch live values in a terminal dashboard,
- debug communication in detail with the built-in protocol log,
- send single commands (`--raw`), isolate network problems (`--probe`), or read stored measurement records (`--history`).

It mirrors the exact protocol logic of the `ghl_api` Home Assistant integration, so what you see here is what the integration sees.

> [!IMPORTANT]
> Community-made tool, not officially supported by GHL Advanced Technology GmbH.

## Quick start

```bash
# Live dashboard over WebSocket (default transport)
python3 tools/ghl_dashboard.py --host 192.0.2.50

# Single snapshot and exit
python3 tools/ghl_dashboard.py --host 192.0.2.50 --once

# TCP fallback (single-client API on port 10002)
python3 tools/ghl_dashboard.py --host 192.0.2.50 --transport tcp --once

# Log every communication event with timestamps and durations
python3 tools/ghl_dashboard.py --host 192.0.2.50 --logging --log-file ghl.log
```

Replace `192.0.2.50` with your device's address (the example uses the RFC 5737 documentation range, which is reserved for docs and never routed).

## Transports

| Flag | Endpoint | Clients | Notes |
|---|---|---|---|
| `--transport ws` (default) | `ws://<host>/ghl-api/`, port 80 | up to 25 | one persistent connection, PING/PONG keep-alive, works alongside GHL Control Center |
| `--transport tcp` | port 10002 | **1** | single-client API; commands are chunked over short-lived connections with per-chunk retries |

`--port` overrides the port for either transport (defaults: 80 for WebSocket, 10002 for TCP).

## Communication log (`--logging`)

`--logging` writes every communication event to stderr; add `--log-file PATH` to also store it in a file. Each line carries a millisecond timestamp:

- TCP: connect attempts, every command sent (`TX`) and its reply (`RX`) with measured round-trip duration, chunk retries,
- WebSocket: connect, HTTP handshake (with duration), **every frame in both directions** (opcode, length, payload), per-command reply durations, duplicate-reply drops, PING/PONG, reconnects and resumes.

Example:

```
2026-01-01 12:00:00.123  WS   connect -> 192.0.2.50:80 (timeout 5.0s)
2026-01-01 12:00:00.140  WS   handshake OK (9.9 ms) HTTP/1.1 101 Switching Protocols
2026-01-01 12:00:00.141  WS   TX [TEXT, 23 B] Get Sensor[0] ActValue
2026-01-01 12:00:00.166  WS   RX [TEXT, 12 B] ACK <17.125>
2026-01-01 12:00:00.166  WS   reply for 'Get Sensor[0] ActValue' after 25.1 ms: ACK <17.125>
```

## Protocol robustness (built in, no configuration)

The tool — and the integration — handle the firmware quirks observed on real devices automatically:

- **Missing line terminators:** some firmware does not end replies with `\n`. After a few such replies the tool switches from "wait for newline" to buffer reads, so no command wastes a full second.
- **Duplicate replies:** some firmware delivers every reply twice. The immediate duplicate is dropped; the wait is skipped adaptively on firmware that does not duplicate (and re-checked periodically).
- **Stalls and drops:** the embedded server occasionally pauses for several seconds (roughly one event per ~500–1000 commands). TCP retries the failed chunk; WebSocket reconnects and **resumes only the unanswered commands**.
- **Encoding:** device names may arrive as UTF-8 or Latin-1; both are tolerated.

## Options

### Connection & runtime

| Option | Default | Description |
|---|---|---|
| `--host` | *(required)* | Device IP or hostname |
| `--port` | 80 (ws) / 10002 (tcp) | Override the port |
| `--transport` | `ws` | `ws` or `tcp` |
| `--interval` | 5.0 | Dashboard refresh interval (seconds) |
| `--timeout` | 5.0 | Per-reply timeout (seconds) |
| `--chunk` | 6 | Commands per TCP connection (TCP only) |
| `--retries` | 3 | Attempts per chunk/batch before giving up |
| `--once` | – | Run a single snapshot and exit |
| `--drain` | – | Ignore one initial banner line per TCP connection (only if your device sends one) |

### Output

| Option | Default | Description |
|---|---|---|
| `--no-color` | – | Disable ANSI colors |
| `--hide-unavailable` | – | Do not list NACK-ing slots in the summary |
| `--verbose`, `-v` | – | Extra scan/poll diagnostics on stderr |
| `--logging` | – | Log every communication event (see above) |
| `--log-file` | – | Additionally write the communication log to this file |

### Resource ranges (probed slots)

| Option | Default | Range on ProfiLux |
|---|---|---|
| `--sensors` | 32 | 0–31 |
| `--switches` | 64 | 0–63 |
| `--dosers` | 32 | 0–31 |
| `--flows` | 4 | 0–3 |
| `--levels` | 16 | 0–15 |
| `--ions` | 5 | 0–4 |
| `--illums` | 32 | 0–31 |
| `--timers` | 32 | 0–31 |

Slots that answer `NACK (-101)` are detected during the scan and skipped automatically; the ranges only control how much is probed.

### One-shot modes

| Option | Description |
|---|---|
| `--raw "Get Sensor[0] ActValue"` | Send one command, print `ACK <...>` / `NACK (code)`, exit |
| `--probe` | Send one command over a fresh connection and show raw bytes, latency and parse result — the best first step to isolate network problems |
| `--probe-command "..."` | Command used by `--probe` (default `Get Sensor[0] ActValue`) |
| `--history "SENSOR[0]"` | Read stored measurement records (`DATARECORD`) until the device reports "no more records"; also works with `KHDIRECTOR`, `DOSER[0]`, `IONDIRECTOR[0]` |
| `--records` | Max records to read with `--history` (default 120) |

## Troubleshooting

On connection problems the tool prints a hint list. The short version:

1. **Reachability:** `nc -zvw3 192.0.2.50 80` (WebSocket) or `... 10002` (TCP).
2. **API enabled:** GHL software → `System → GHL API` → "Full access" or "Read only". When disabled (also after firmware updates) every command answers `NACK (-105)`.
3. **Firmware:** ProfiLux 4 ≥ 7.52, Mitras LX7 ≥ 1.22, Mitras LX8 ≥ 2.05.
4. **TCP conflicts:** port 10002 serves exactly one client — close GHL Control Center / GHL Connect, or use the default WebSocket transport.
5. **Isolate with `--probe`:** shows raw reply bytes and latency for a single command.

---
*Part of the [home-assistant-ghl-api](https://github.com/ichnixverstehen/home-assistant-ghl-api) repository — see the [main README](../README.md).*
