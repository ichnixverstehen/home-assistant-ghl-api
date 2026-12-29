"""Number platform for GHL setpoints (write path, requires full-access API)."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ghl_api as api
from .const import DOMAIN, UNIT_DKH
from .coordinator import GHLCoordinator
from .entity import GHLEntity


class GHLSetpointNumber(GHLEntity, NumberEntity):
    """Number entity writing a setpoint via ``SET <resource> <feature>``."""

    def __init__(
        self,
        coordinator: GHLCoordinator,
        entry: ConfigEntry,
        name: str,
        qname: str,
        command_fn,
        unit: str | None,
        min_value: float,
        max_value: float,
        step: float,
    ) -> None:
        super().__init__(coordinator, entry, name, qname)
        self._command_fn = command_fn
        self._attr_native_unit_of_measurement = unit
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step
        self._attr_mode = NumberMode.BOX
        self._attr_icon = "mdi:target"

    @property
    def native_value(self) -> float | None:
        value = self.coordinator.value(self._qname)
        if value is None:
            return None
        return float(value)

    async def async_set_native_value(self, value: float) -> None:
        try:
            await self.coordinator.client.set_value(self._command_fn(value))
        except (api.GHLCommandError, api.GHLConnectionError) as err:
            raise HomeAssistantError(
                f"GHL could not set {self.name}: {err}"
            ) from err
        await self.coordinator.async_request_refresh()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GHL setpoint numbers."""
    coordinator: GHLCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[GHLSetpointNumber] = []

    if coordinator.available.get("kh_desvalue"):
        name = coordinator.display_name("kh_desvalue") or "KH Director"
        entities.append(
            GHLSetpointNumber(
                coordinator,
                entry,
                f"{name} Setpoint",
                "kh_desvalue",
                api.kh_set_desvalue,
                unit=UNIT_DKH,
                min_value=0.0,
                max_value=50.0,
                step=0.1,
            )
        )

    async_add_entities(entities)