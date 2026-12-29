"""Switch platform for GHL special functions.

The GHL API exposes these as set-only commands, so the switch state is
optimistic (assumed_state). Home Assistant therefore shows a warning badge
until the user toggles the switch the first time.
"""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ghl_api as api
from .const import DOMAIN
from .coordinator import GHLCoordinator
from .entity import GHLEntity


class GHLSpecialSwitch(GHLEntity, SwitchEntity):
    """Optimistic switch for a set-only GHL special function."""

    _attr_assumed_state = True

    def __init__(
        self,
        coordinator: GHLCoordinator,
        entry: ConfigEntry,
        name: str,
        key: str,
        icon: str | None = None,
    ) -> None:
        super().__init__(coordinator, entry, name, key)
        self._attr_icon = icon
        self._attr_is_on = False

    async def _apply(self, desired: bool) -> None:
        previous = self._attr_is_on
        self._attr_is_on = desired
        self.async_write_ha_state()
        try:
            await self.coordinator.client.set_value(self._command_for(desired))
        except (api.GHLCommandError, api.GHLConnectionError) as err:
            self._attr_is_on = previous
            self.async_write_ha_state()
            raise HomeAssistantError(
                f"GHL could not {'start' if desired else 'stop'} {self.name}: {err}"
            ) from err

    async def async_turn_on(self, **kwargs) -> None:
        await self._apply(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._apply(False)

    def _command_for(self, start: bool) -> str:
        raise NotImplementedError


class FeedPauseSwitch(GHLSpecialSwitch):
    """Feed pause program switch."""

    def __init__(self, coordinator, entry, index: int) -> None:
        super().__init__(
            coordinator,
            entry,
            f"Feed Pause {index + 1}",
            f"feed_pause_{index}",
            icon="mdi:pause",
        )
        self._feed_index = index

    def _command_for(self, start: bool) -> str:
        return api.feed_pause(self._feed_index, start)


class WaterChangeSwitch(GHLSpecialSwitch):
    """Water change mode switch (one of up to four automatic programs)."""

    def __init__(self, coordinator, entry, index: int) -> None:
        super().__init__(
            coordinator,
            entry,
            f"Water Change {index + 1}",
            f"water_change_{index}",
            icon="mdi:water-sync",
        )
        self._wc_index = index

    def _command_for(self, start: bool) -> str:
        return api.water_change(self._wc_index, start)


class MaintenanceSwitch(GHLSpecialSwitch):
    """Maintenance mode switch (one of up to four maintenance programs)."""

    def __init__(self, coordinator, entry, index: int) -> None:
        super().__init__(
            coordinator,
            entry,
            f"Maintenance {index + 1}",
            f"maintenance_{index}",
            icon="mdi:wrench",
        )
        self._maint_index = index

    def _command_for(self, start: bool) -> str:
        return api.maintenance(self._maint_index, start)


class ThunderstormSwitch(GHLSpecialSwitch):
    """Thunderstorm simulation switch.

    On = start a thunderstorm of the configured duration (in minutes), as
    stored in the integration options (default 5). Off = stop it.
    """

    def __init__(self, coordinator, entry) -> None:
        super().__init__(
            coordinator,
            entry,
            "Thunderstorm",
            "thunderstorm",
            icon="mdi:weather-lightning",
        )

    def _command_for(self, start: bool) -> str:
        duration = self.coordinator.thunderstorm_duration if start else 0
        return api.thunderstorm(duration)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GHL special-function switches."""
    coordinator: GHLCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[GHLSpecialSwitch] = []

    if coordinator.profilux:
        for i in range(coordinator.feed_pause_programs):
            entities.append(FeedPauseSwitch(coordinator, entry, i))
        for i in range(coordinator.feed_pause_programs):
            entities.append(WaterChangeSwitch(coordinator, entry, i))
        entities.append(ThunderstormSwitch(coordinator, entry))

    for i in range(coordinator.feed_pause_programs):
        entities.append(MaintenanceSwitch(coordinator, entry, i))

    async_add_entities(entities)