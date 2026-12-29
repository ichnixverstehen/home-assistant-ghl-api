"""Binary sensor platform for GHL switch channels and level sensors."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import GHLCoordinator
from .entity import GHLEntity


class GHLBinarySensor(GHLEntity, BinarySensorEntity):
    """Binary state backed by a coordinator query."""

    def __init__(
        self,
        coordinator: GHLCoordinator,
        entry: ConfigEntry,
        name: str,
        qname: str,
        device_class: BinarySensorDeviceClass | str | None = None,
    ) -> None:
        super().__init__(coordinator, entry, name, qname)
        self._attr_device_class = device_class

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.value(self._qname)
        if value is None:
            return None
        return bool(value)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GHL binary sensors."""
    coordinator: GHLCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[GHLBinarySensor] = []

    def _name(qname: str, fallback: str) -> str:
        # display_for resolves suffixed value keys ("switch_3_state") to
        # their DESCRIPTION base key ("switch_3") before the lookup.
        return coordinator.display_for(qname) or fallback

    for qname, index in coordinator.available_names("switch_"):
        if not qname.endswith("_state"):
            continue
        entities.append(
            GHLBinarySensor(
                coordinator,
                entry,
                _name(qname, f"Switch Channel {index + 1}"),
                qname,
                device_class=BinarySensorDeviceClass.POWER,
            )
        )

    for qname, index in coordinator.available_names("level_"):
        entities.append(
            GHLBinarySensor(
                coordinator,
                entry,
                _name(qname, f"Level Sensor {index + 1}"),
                qname,
            )
        )

    async_add_entities(entities)