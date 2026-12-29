"""Constants for the GHL ProfiLux / Mitras integration."""

from typing import Final

DOMAIN: Final = "ghl_api"

PLATFORMS: Final = ["binary_sensor", "button", "number", "sensor", "switch"]

CONF_SCAN_INTERVAL: Final = "scan_interval"
CONF_TIMEOUT: Final = "timeout"
CONF_TRANSPORT: Final = "transport"
CONF_USE_NAMES: Final = "use_names"
CONF_HIDE_UNNAMED: Final = "hide_unnamed"
CONF_SENSOR_CONFIG: Final = "sensor_config"
CONF_THUNDERSTORM_DURATION: Final = "thunderstorm_duration"

CONF_MAX_DOSER: Final = "max_doser_index"
CONF_MAX_FLOW: Final = "max_flow_index"
CONF_MAX_ILLUM: Final = "max_illum_index"
CONF_MAX_ION: Final = "max_ion_index"
CONF_MAX_LEVEL: Final = "max_level_index"
CONF_MAX_SENSOR: Final = "max_sensor_index"
CONF_MAX_SWITCH: Final = "max_switch_index"

# Transports. WebSocket (documented endpoint ws://<host>/ghl-api/, port 80,
# up to 25 concurrent clients) is the default; the single-client TCP API on
# port 10002 remains available as a fallback.
TRANSPORT_TCP: Final = "tcp"
TRANSPORT_WS: Final = "ws"
DEFAULT_TRANSPORT: Final = TRANSPORT_WS

DEFAULT_PORT: Final = 10002
WS_DEFAULT_PORT: Final = 80
DEFAULT_SCAN_INTERVAL: Final = 10
# Per-command timeout. The device normally answers within 15-200 ms; stalls
# of several seconds are rare (roughly one per thousand commands), so 10 s
# gives generous headroom without letting a dead device stall a poll forever.
DEFAULT_TIMEOUT: Final = 10.0

DEFAULT_MAX_SENSOR: Final = 32
DEFAULT_MAX_SWITCH: Final = 8
DEFAULT_MAX_DOSER: Final = 8
DEFAULT_MAX_FLOW: Final = 4
DEFAULT_MAX_LEVEL: Final = 8
DEFAULT_MAX_ION: Final = 4
DEFAULT_MAX_ILLUM: Final = 4
DEFAULT_USE_NAMES: Final = False
# Slots the device describes with an empty DESCRIPTION are treated as unused
# and get no entities (the device ACKs unused slots with zeros, so the
# availability filter alone cannot remove them).
DEFAULT_HIDE_UNNAMED: Final = True
# Per-sensor units/device classes: "index=unit:device_class;..." (the GHL API
# does not expose units, so they cannot be derived from the device).
DEFAULT_SENSOR_CONFIG: Final = ""
DEFAULT_THUNDERSTORM_DURATION: Final = 5

MIN_SCAN_INTERVAL: Final = 5
MAX_SCAN_INTERVAL: Final = 3600

MIN_THUNDERSTORM_DURATION: Final = 1
MAX_THUNDERSTORM_DURATION: Final = 60

# GHL error codes (NACK). -105 means the API is disabled or read-only.
NACK_NO_ACCESS: Final = -105

MANUFACTURER: Final = "GHL Advanced Technology GmbH"

MODEL_PROFILUX: Final = "ProfiLux 4"
MODEL_MITRAS: Final = "Mitras LX7/LX8"
MODEL_GENERIC: Final = "GHL device"

UNIT_DKH: Final = "dKH"
UNIT_ML: Final = "ml"
UNIT_L_PER_H: Final = "l/h"
