"""DataUpdateCoordinator for the GHL integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import timedelta

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import ghl_api as api
from .const import (
    CONF_HIDE_UNNAMED,
    CONF_SENSOR_CONFIG,
    CONF_MAX_DOSER,
    CONF_MAX_FLOW,
    CONF_MAX_ILLUM,
    CONF_MAX_ION,
    CONF_MAX_LEVEL,
    CONF_MAX_SENSOR,
    CONF_MAX_SWITCH,
    CONF_SCAN_INTERVAL,
    CONF_THUNDERSTORM_DURATION,
    CONF_USE_NAMES,
    DEFAULT_HIDE_UNNAMED,
    DEFAULT_SENSOR_CONFIG,
    DEFAULT_MAX_DOSER,
    DEFAULT_MAX_FLOW,
    DEFAULT_MAX_ILLUM,
    DEFAULT_MAX_ION,
    DEFAULT_MAX_LEVEL,
    DEFAULT_MAX_SENSOR,
    DEFAULT_MAX_SWITCH,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_THUNDERSTORM_DURATION,
    DEFAULT_USE_NAMES,
    DOMAIN,
    MODEL_GENERIC,
    MODEL_MITRAS,
    MODEL_PROFILUX,
    NACK_NO_ACCESS,
)

_LOGGER = logging.getLogger(__name__)

_PROFILUX_ONLY_PREFIXES = ("switch_", "doser_", "level_", "flow_", "ion_")

# qname suffixes for controls that only exist on ProfiLux
_PROFILUX_CONTROL_PREFIXES = ("feed_pause_", "water_change", "thunderstorm")


class GHLCoordinator(DataUpdateCoordinator[dict[str, object]]):
    """Poll all discovered GHL readings and cache their availability."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: api.GHLClient,
    ) -> None:
        merged = {**entry.data, **entry.options}
        interval = int(merged.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
            always_update=True,
        )
        self.entry = entry
        self.client = client
        self.host = str(entry.data["host"])

        self.model = MODEL_GENERIC
        self.profilux = False
        self.mitras = False
        self.api_disabled = False

        self.available: dict[str, bool] = {}
        self._queries: dict[str, str] = self._build_queries(merged)
        self._name_queries: dict[str, str] = self._build_name_queries(merged)
        self._names: dict[str, str] = {}
        self._last_data: dict[str, object] = {}

        self.use_names = bool(merged.get(CONF_USE_NAMES, DEFAULT_USE_NAMES))
        self.hide_unnamed = bool(merged.get(CONF_HIDE_UNNAMED, DEFAULT_HIDE_UNNAMED))
        self._sensor_meta = self._parse_sensor_config(
            str(merged.get(CONF_SENSOR_CONFIG, DEFAULT_SENSOR_CONFIG) or "")
        )
        self.thunderstorm_duration = int(
            merged.get(
                CONF_THUNDERSTORM_DURATION, DEFAULT_THUNDERSTORM_DURATION
            )
        )

    @staticmethod
    def _parse_sensor_config(
        raw: str,
    ) -> dict[int, tuple[str | None, str | None]]:
        """Parse the ``sensor_config`` option into {index: (unit, class)}.

        Syntax: ``index=unit:device_class`` entries separated by ``;`` (or
        ``,``). The device class is optional and must be a valid HA sensor
        device class (e.g. ``temperature``); invalid classes are dropped
        with a warning, the unit is kept.
        """
        meta: dict[int, tuple[str | None, str | None]] = {}
        for part in raw.replace(",", ";").split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            idx_str, rest = part.split("=", 1)
            try:
                index = int(idx_str.strip())
            except ValueError:
                _LOGGER.warning("sensor_config: ignoring malformed entry %r", part)
                continue
            unit, _, device_class = rest.partition(":")
            unit = unit.strip() or None
            device_class = device_class.strip() or None
            if device_class is not None:
                try:
                    SensorDeviceClass(device_class)
                except ValueError:
                    _LOGGER.warning(
                        "sensor_config: unknown device class %r for sensor %d; "
                        "using the unit without a device class",
                        device_class, index,
                    )
                    device_class = None
            meta[index] = (unit, device_class)
        return meta

    def sensor_meta(self, index: int) -> tuple[str | None, str | None]:
        """Configured (unit, device_class) for a sensor slot, else (None, None)."""
        return self._sensor_meta.get(index, (None, None))

    # ------------------------------------------------------------------
    # Naming / unused-slot helpers
    # ------------------------------------------------------------------

    # Value-query keys carry these suffixes; the DESCRIPTION query for the
    # same channel uses the bare base key ("switch_3" -> "switch_3_state").
    _NAME_SUFFIXES = (
        "_state", "_current", "_fill", "_capacity", "_rate",
        "_brightness", "_value",
    )

    def _name_base(self, qname: str) -> str:
        """Map a value-query key to its DESCRIPTION-query key, if any."""
        for suffix in self._NAME_SUFFIXES:
            if qname.endswith(suffix):
                base = qname[: -len(suffix)]
                if base in self._name_queries:
                    return base
        return qname

    def is_unnamed(self, qname: str) -> bool:
        """True when the device answered DESCRIPTION with an empty string.

        Unused channels are ACKed with zeros by the device (only sensors
        NACK), so the availability filter alone cannot remove them; an empty
        DESCRIPTION is the reliable "not wired up" signal.
        """
        if not (self.use_names and self.hide_unnamed):
            return False
        base = self._name_base(qname)
        return base in self._names and not self._names[base]

    def display_for(self, qname: str) -> str | None:
        """Device-given DESCRIPTION label for a value query, if available.

        Resolves suffixed value keys ("switch_3_state") to their DESCRIPTION
        base key ("switch_3") before the lookup.
        """
        return self.display_name(self._name_base(qname))

    # ------------------------------------------------------------------
    # Query table
    # ------------------------------------------------------------------
    @staticmethod
    def _build_queries(opts: Mapping[str, object]) -> dict[str, str]:
        queries: dict[str, str] = {}

        max_sensor = int(opts.get(CONF_MAX_SENSOR, DEFAULT_MAX_SENSOR))
        for i in range(max_sensor):
            queries[f"sensor_{i}"] = api.sensor_actvalue(i)
        queries["heatsink"] = api.sensor_heatsink()

        max_switch = int(opts.get(CONF_MAX_SWITCH, DEFAULT_MAX_SWITCH))
        for i in range(max_switch):
            queries[f"switch_{i}_state"] = api.switch_state(i)
            queries[f"switch_{i}_current"] = api.switch_current(i)

        max_doser = int(opts.get(CONF_MAX_DOSER, DEFAULT_MAX_DOSER))
        for i in range(max_doser):
            queries[f"doser_{i}_fill"] = api.doser_fill(i)
            queries[f"doser_{i}_capacity"] = api.doser_capacity(i)

        max_flow = int(opts.get(CONF_MAX_FLOW, DEFAULT_MAX_FLOW))
        for i in range(max_flow):
            queries[f"flow_{i}_rate"] = api.flow_act(i)

        max_level = int(opts.get(CONF_MAX_LEVEL, DEFAULT_MAX_LEVEL))
        for i in range(max_level):
            queries[f"level_{i}_state"] = api.level_state(i)

        max_ion = int(opts.get(CONF_MAX_ION, DEFAULT_MAX_ION))
        for i in range(max_ion):
            queries[f"ion_{i}_value"] = api.ion_value(i)
            queries[f"ion_{i}_desvalue"] = api.ion_desvalue(i)

        queries["kh_value"] = api.kh_value()
        queries["kh_desvalue"] = api.kh_desvalue()

        max_illum = int(opts.get(CONF_MAX_ILLUM, DEFAULT_MAX_ILLUM))
        for i in range(max_illum):
            queries[f"illum_{i}_brightness"] = api.illum_brightness(i)

        queries["system_firmware"] = api.system_firmware()
        queries["system_serial"] = api.system_serial_number()
        queries["system_unixtime"] = api.system_unixtime()

        return queries

    @staticmethod
    def _build_name_queries(opts: Mapping[str, object]) -> dict[str, str]:
        """Return DESCRIPTION queries (user labels) for indexed resources.

        Always returned so the scan decides; platforms only use them when
        the use_names option is enabled. DESCRIPTION is a ProfiLux feature;
        Mitras replies NACK and the fallback names are kept.
        """
        queries: dict[str, str] = {}
        if not bool(opts.get(CONF_USE_NAMES, DEFAULT_USE_NAMES)):
            return queries

        scan = {
            "sensor_": ("Sensor", CONF_MAX_SENSOR, DEFAULT_MAX_SENSOR),
            "switch_": ("SwitchChannel", CONF_MAX_SWITCH, DEFAULT_MAX_SWITCH),
            "doser_": ("Doser", CONF_MAX_DOSER, DEFAULT_MAX_DOSER),
            "flow_": ("FlowSensor", CONF_MAX_FLOW, DEFAULT_MAX_FLOW),
            "level_": ("LevelSensor", CONF_MAX_LEVEL, DEFAULT_MAX_LEVEL),
            "illum_": ("Illumination", CONF_MAX_ILLUM, DEFAULT_MAX_ILLUM),
        }
        for prefix, (resource, conf_key, default) in scan.items():
            count = int(opts.get(conf_key, default))
            for index in range(count):
                queries[f"{prefix}{index}"] = api.description(resource, index)
        return queries

    # ------------------------------------------------------------------
    # Availability scan
    # ------------------------------------------------------------------
    async def _scan(self) -> None:
        commands = list(self._queries.values())
        try:
            responses = await self.client.batch(commands)
        except api.GHLConnectionError as err:
            raise UpdateFailed(f"GHL scan failed: {err}") from err

        available: dict[str, bool] = {}
        unavailable_codes = set()
        for name, response in zip(self._queries, responses, strict=True):
            available[name] = response.ok
            if not response.ok and response.error_code is not None:
                unavailable_codes.add(response.error_code)
        self.available = available

        self.api_disabled = (
            bool(available)
            and not any(available.values())
            and unavailable_codes == {NACK_NO_ACCESS}
        )

        if self._name_queries:
            bases = list(self._name_queries)
            try:
                name_responses = await self.client.batch(
                    [self._name_queries[base] for base in bases]
                )
            except api.GHLConnectionError as err:
                raise UpdateFailed(f"GHL name scan failed: {err}") from err
            for base, response in zip(bases, name_responses, strict=True):
                if response.ok:
                    self._names[base] = str(response.value)

        has_profi = any(
            available[name] and name.startswith(_PROFILUX_ONLY_PREFIXES)
            for name in available
        )
        self.profilux = has_profi
        self.mitras = available.get("heatsink", False) and not has_profi
        if has_profi:
            self.model = MODEL_PROFILUX
        elif self.mitras:
            self.model = MODEL_MITRAS
        else:
            self.model = MODEL_GENERIC

        unavailable = [name for name, ok in available.items() if not ok]
        if unavailable:
            _LOGGER.debug(
                "GHL capabilities at %s:%s: %d of %d available, missing: %s",
                self.host,
                self.client.port,
                len(available) - len(unavailable),
                len(available),
                ", ".join(unavailable),
            )

    def enables_profilux_only(self, name: str) -> bool:
        """Controls (Set-only, no readable state) gated to ProfiLux hardware."""
        return self.profilux and name.startswith(_PROFILUX_CONTROL_PREFIXES)

    # ------------------------------------------------------------------
    # Data refresh
    # ------------------------------------------------------------------
    async def _async_update_data(self) -> dict[str, object]:
        if not self.available:
            await self._scan()

        # Hidden (unnamed) slots are neither polled nor displayed; they
        # reappear after a reload once they are named in the GHL software.
        names = [
            name for name, _cmd in self._queries.items()
            if self.available.get(name) and not self.is_unnamed(name)
        ]
        if not names:
            return dict(self._last_data)

        # Value queries only. The DESCRIPTION names are fetched once by
        # _scan() and consumed at setup (entity names are fixed there), so
        # re-polling them every cycle would be wasted queries.
        commands = [self._queries[n] for n in names]
        try:
            responses = await self.client.batch(commands)
        except api.GHLConnectionError as err:
            raise UpdateFailed(f"GHL poll failed: {err}") from err

        for name, response in zip(names, responses, strict=True):
            if not response.ok:
                _LOGGER.debug(
                    "Keep last value for %s, device answered NACK (%s)",
                    name,
                    response.error_code,
                )
                continue
            self._last_data[name] = response.value

        return dict(self._last_data)

    # ------------------------------------------------------------------
    # Helpers for platforms
    # ------------------------------------------------------------------
    def available_names(self, prefix: str) -> list[tuple[str, int]]:
        """Return (qname, index) pairs for available queries of a prefix.

        The index is parsed from the trailing part of the qname and is None
        for non-indexed names such as 'kh_value'.
        """
        result: list[tuple[str, int]] = []
        for name, cmd in self._queries.items():
            if not name.startswith(prefix) or not self.available.get(name):
                continue
            if self.is_unnamed(name):
                continue
            try:
                index = int(name[len(prefix) :].split("_")[0])
            except (ValueError, IndexError):
                index = -1
            result.append((name, index))
        return sorted(result, key=lambda item: item[1])

    def value(self, name: str) -> object:
        return self._last_data.get(name)

    def display_name(self, base: str) -> str | None:
        """Return the device-given DESCRIPTION label for a query, if enabled."""
        if not self.use_names:
            return None
        return self._names.get(base)

    @property
    def feed_pause_programs(self) -> int:
        return 4