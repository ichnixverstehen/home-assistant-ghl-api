"""Shared entity base for GHL entities."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import GHLCoordinator


class GHLEntity(CoordinatorEntity[GHLCoordinator]):
    """Base entity providing stable unique ids and device info."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GHLCoordinator,
        entry: ConfigEntry,
        name: str,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_name = name
        # Query key (e.g. "sensor_0", "switch_3_state") - the platforms read
        # this to look up the coordinator value.
        self._qname = key
        self._attr_unique_id = f"{entry.entry_id}:{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"GHL {coordinator.host}",
            manufacturer=MANUFACTURER,
            model=coordinator.model,
        )