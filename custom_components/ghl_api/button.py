"""Button platform for GHL one-shot actions (KH / ION measurement)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ghl_api as api
from .const import DOMAIN
from .coordinator import GHLCoordinator
from .entity import GHLEntity


class GHLButton(GHLEntity, ButtonEntity):
    """Button that triggers a GHL action."""

    def __init__(
        self,
        coordinator: GHLCoordinator,
        entry: ConfigEntry,
        name: str,
        key: str,
        command: str,
        icon: str | None = None,
    ) -> None:
        super().__init__(coordinator, entry, name, key)
        self._command = command
        self._attr_icon = icon

    async def async_press(self) -> None:
        try:
            await self.coordinator.client.set_value(self._command)
        except (api.GHLCommandError, api.GHLConnectionError) as err:
            raise HomeAssistantError(f"GHL action {self.name} failed: {err}") from err


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GHL action buttons."""
    coordinator: GHLCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[GHLButton] = []

    if coordinator.available.get("kh_value"):
        entities.append(
            GHLButton(
                coordinator,
                entry,
                "KH Director Start Measurement",
                "kh_start",
                api.kh_start_action(),
                icon="mdi:test-tube",
            )
        )

    for qname, index in coordinator.available_names("ion_"):
        if not qname.endswith("_value"):
            continue
        entities.append(
            GHLButton(
                coordinator,
                entry,
                f"Ion Director {index + 1} Start Measurement",
                f"ion_{index}_start",
                api.ion_start_action(index),
                icon="mdi:test-tube",
            )
        )

    for scene in range(8):
        entities.append(
            GHLButton(
                coordinator,
                entry,
                f"Light Scene {scene + 1}",
                f"light_scene_{scene}",
                api.light_scene(scene, True),
                icon="mdi:lightbulb-on-outline",
            )
        )

    async_add_entities(entities)