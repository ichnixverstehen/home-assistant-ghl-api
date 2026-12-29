# Home Assistant Integration: GHL API

![Version](https://img.shields.io/badge/version-1.0.0-blue)
![Status](https://img.shields.io/badge/status-production-success)
![Docs](https://img.shields.io/badge/docs-github-orange)
![License](https://img.shields.io/badge/license-MIT-green)

Unofficial Home Assistant integration for **GHL ProfiLux 4 / 4.1** and **Mitras LX7 / LX8** aquarium controllers, built on the [official GHL API](https://www.aquariumcomputer.com/software/ghl-api/) (reference v1.1).

> [!IMPORTANT]
> This is a **community-made** integration. It is **not** officially supported or developed by GHL Advanced Technology GmbH.

## ✨ Features

- **Plug & Play setup** — enter the device address once; the integration probes the hardware, detects the model (ProfiLux 4 vs. Mitras LX7/LX8) and creates entities only for the resources that actually exist.
- **Device-given names** — sensors, switches and illumination channels are labelled with the names you set in the GHL software (`DESCRIPTION`), e.g. "Filter Pump" instead of "Switch 1" (toggleable option).
- **Dynamic availability** — every resource is probed on the first refresh; channels that answer `NACK` are skipped automatically, so hardware changes never break the setup.
- **Dual transport** — **WebSocket (default, multi-client)** and **TCP (single-client fallback)**; switchable at any time in the options.
- **Self-tuning communication** — adaptive handling of firmware quirks (missing line terminators, duplicate replies, connection stalls) keeps polling fast and robust without configuration.
- **Full control surface** — switches with current sensors, dosers, flow/level sensors, illumination, KH/ION directors, plus ProfiLux special functions (Feed Pause, Water Change, Maintenance, Thunderstorm, Light Scenes) where available.
- **Diagnostics & issues** — built-in diagnostics download and an automatic HA issue when the GHL API is disabled on the device.

## 🔌 Transports: WebSocket vs. TCP

The GHL device offers two documented APIs:

| | **WebSocket (default)** | **TCP** |
|---|---|---|
| Endpoint | `ws://<host>/ghl-api/` (port 80) | port 10002 |
| Concurrent clients | up to **25** | **1** (exclusive) |
| Connection model | one persistent connection | one connection per command chunk |
| Runs beside GHL Control Center | ✅ yes | ❌ no — whoever connects first holds the port |
| Keep-alive | protocol PING/PONG | none |
| Observed behaviour (ProfiLux 4, fw 7.52) | replies in ~15–60 ms, occasional stall (~1 per 500 commands) auto-resumed | similar latency, occasional connection resets, chunk-level retries |

**Why WebSocket is the default:** it does not fight other software for the single TCP client slot, avoids per-chunk connection churn, and recovers from stalls by resuming only the unanswered commands. The TCP transport remains available (options → Transport) for setups where port 80 is blocked or a plain TCP client is preferred.

## 🛠 Installation

### Via HACS (recommended)

1. Open **HACS** in your Home Assistant instance.
2. Go to **Integrations** → **+** (or the three-dot menu → **Custom repositories**).
3. Add:
   - **Repository**: `https://github.com/ichnixverstehen/home-assistant-ghl-api`
   - **Category**: `Integration`
4. Search for **GHL API**, install, then **restart Home Assistant**.

### Manual installation

1. Download the latest release (or this repository) and copy `custom_components/ghl_api/` into your Home Assistant config directory's `custom_components/` folder.
2. Restart Home Assistant.

## ⚙️ Setup (Plug & Play)

**Settings → Devices & Services → Add Integration → "GHL API"**, then enter:

| Field | Meaning |
|---|---|
| **Host** | IP address or hostname of the ProfiLux / Mitras |
| **Transport** | `ws` (default, recommended) or `tcp` |
| **TCP port** | only used when Transport is `tcp` (default `10002`) |

The integration then probes the device, detects the model, and creates the entry. No further steps — entities appear as soon as the first refresh completes.

**Choosing the host — use `.local` or an IP.** An IP address always works. For a hostname, the **`.local` mDNS suffix** (e.g. `profilux.local`) is by far the most reliable: Home Assistant — especially HA OS — resolves `.local` via multicast DNS, which needs no DNS server at all. A **bare hostname** (without a dot) often fails to resolve in HA *even when your router resolves it*, because HA's resolver does not forward single-label names to the router's DNS by default. If the connection fails with a hostname, switch to `device.local` or the IP address.

### Requirements on the device

- **Firmware:** ProfiLux 4 ≥ 7.52, Mitras LX7 ≥ 1.22, Mitras LX8 ≥ 2.05
- **API enabled:** GHL software → `System → GHL API` → "Full access" (or "Read only"). The API resets to *disabled* after every firmware update — if all queries answer `NACK (-105)`, Home Assistant raises an issue with instructions.

## 🧩 Options

Configure via the integration's **Configure** button:

| Option | Default | Notes |
|---|---|---|
| Transport | `ws` | switching reloads the integration |
| TCP port | `10002` | only used when Transport is `tcp` |
| Scan interval | 10 s | polling period for all available resources (minimum 5 s) |
| Timeout (per command) | 10 s | see guidance below |
| Max sensor / switch / doser / flow / level / ion / illum slots | model-dependent | set automatically from the detected model; raise only if you add hardware |
| Thunderstorm duration | 5 min | for the Thunderstorm button |
| Use device-given names | on | `DESCRIPTION` from the device (ProfiLux) |
| Hide channels without a device-given name | on | see below |
| Sensor units / device classes | empty | see [Sensor units](#-sensor-units-and-device-classes) |

### Unused channels stay out of your entity list

GHL devices answer queries for *unused* channels with `ACK <0.000>` instead of `NACK` (only sensor slots really NACK), so a pure availability filter cannot tell a connected pump from an empty slot. The reliable "not wired up" signal is an **empty `DESCRIPTION`** in the GHL software.

With the default option **"Hide channels without a device-given name"** enabled, such channels get no entities — a typical ProfiLux setup ends up with a handful of meaningful entities instead of hundreds of zero-valued ones. Channels that *are* named in the GHL software always appear, with their device-given name ("Filter Pump", not "Switch 1").

To show a channel that is currently unnamed: give it a name in the GHL software, then reload the integration. To disable the filtering entirely: switch the option off (requires "Use device-given names" to be on, since the DESCRIPTION is the signal used).

### 🔧 Sensor units and device classes

Generic sensor slots carry whatever the device measures (water temperature, pH, …), and the GHL API **does not expose units** — so units cannot be derived from the device. Configure them in the option **"Sensor units / device classes"**:

```
0=°C:temperature;1=pH
```

- Entries are `index=unit:device_class`, separated by `;` (the device class is optional).
- Indices are **0-based**: entity "Sensor 1" (your water temperature) is slot `0`, "Sensor 2" (pH) is slot `1`.
- A valid device class (e.g. `temperature`) unlocks Home Assistant features: unit conversion (°C ↔ °F), proper graphs, energy-style handling. Units without a matching class (like `pH`) are passed through as-is.
- Invalid entries are ignored with a warning in the log; the rest still applies.

All other resources already have fixed, correct units (doser ml, flow l/h, switch current A, illumination %, KH dKH, heatsink °C).

Common aquarium parameters. **The index is the GHL sensor slot (`SENSOR[i]`), not the type of measurement** — the entries below just assume a device whose slot 0 measures water temperature, slot 1 pH, slot 2 Redox, and so on. Use the slot numbers from your own GHL software (the integration's diagnostics download also shows the slot-to-value mapping):

| Measured value (example slot) | Entry | Device class |
|---|---|---|
| Water temperature (slot 0) | `0=°C:temperature` | `temperature` (allows °C, °F, K) |
| pH (slot 1) | `1=pH` | — (free unit) |
| Redox / ORP (slot 2) | `2=mV` | — |
| Conductivity (slot 3) | `3=µS/cm` | — |
| Dissolved oxygen (slot 4) | `4=mg/l` | — |
| CO₂ (slot 5) | `5=ppm` | — |
| Relative air humidity (slot 6) | `6=%:humidity` | `humidity` (allows % only) |
| Flow rate (slot 7) | `7=l/h:volume_flow_rate` | `volume_flow_rate` (allows L/h, L/min, m³/h, …) |

Rules:

- **Unit:** any string — special characters (°, µ) work. Without a device class it is displayed as-is.
- **Device class:** must be a valid Home Assistant sensor device class; unknown ones are dropped with a log warning (the unit stays).
- **Matching:** if a converting class is set, the unit must be in that class's allowed list (e.g. `temperature`: °C/°F/K; `humidity`: %); otherwise Home Assistant logs a unit warning.

### Timeout guidance

The device normally answers within **15–200 ms**; stalls of several seconds are rare (roughly one per thousand commands, both transports). A per-command timeout of **10 s** (default) is therefore generous headroom for LAN setups without letting a dead device stall a poll cycle forever; **5–10 s** is a sensible range, values up to 30 s only make sense for slow remote links. The initial model probe and the availability scan use the same timeout — a full scan of ~300–550 commands typically completes in 15–30 s over WebSocket.

## 📟 CLI dry-test dashboard (troubleshooting tool)

The repository's `tools/ghl_dashboard.py` is a standalone CLI (no Home Assistant needed) that mirrors the integration's protocol logic against real hardware:

```bash
python3 tools/ghl_dashboard.py --host 192.0.2.50            # live dashboard (WebSocket, default)
python3 tools/ghl_dashboard.py --host 192.0.2.50 --once     # single snapshot
python3 tools/ghl_dashboard.py --host 192.0.2.50 --transport tcp   # TCP fallback
python3 tools/ghl_dashboard.py --host 192.0.2.50 --raw "Get Sensor[0] ActValue"
python3 tools/ghl_dashboard.py --host 192.0.2.50 --logging        # log every frame with timestamps + durations
python3 tools/ghl_dashboard.py --host 192.0.2.50 --logging --log-file ghl.log
python3 tools/ghl_dashboard.py --host 192.0.2.50 --history "SENSOR[0]"  # stored measurement records
```

`--logging` (plus optional `--log-file`) records every communication event: connections, handshakes, every sent/received frame or command with millisecond timestamps and measured round-trip durations, retries and reconnects.

Full option reference and protocol details: [tools/README.md](tools/README.md).

## 🔍 Troubleshooting

- **All queries answer `NACK (-105)`** — the GHL API is disabled (also after firmware updates): GHL software → `System → GHL API` → "Full access".
- **`NACK (-101)` on single resources** — normal: the channel does not exist on your hardware; the integration skips it automatically.
- **TCP: connection refused / timeouts** — port 10002 serves exactly **one** client; close GHL Control Center / GHL Connect, or switch to WebSocket.
- **WebSocket unreachable** — check that port 80 (HTTP) is not blocked by your firewall/ VLAN rules.
- **Hostname does not resolve / "Cannot connect" with a hostname** — use the `.local` mDNS name (e.g. `profilux.local`) or the IP address. HA resolves `.local` via multicast DNS; a bare hostname (without a dot) often does not resolve in HA even when your router resolves it.
- **Occasional multi-second stalls** — the embedded API server occasionally pauses; both transports recover automatically (TCP: chunk retry, WebSocket: resume of unanswered commands). Isolate network problems with `--probe` in the CLI dashboard.

## 📁 Repository layout

```
custom_components/ghl_api/   the integration (copy this to HA)
tools/                       standalone CLI tools (not part of the integration)
  ghl_dashboard.py           CLI dry-test / dashboard
  README.md                  CLI tool documentation
```

## 📄 License

MIT — see [LICENSE](LICENSE).

---
*Developed by [ichnixverstehen](https://github.com/ichnixverstehen) — community project, not affiliated with GHL Advanced Technology GmbH.*
