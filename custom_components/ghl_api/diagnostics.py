"""Diagnostics support for the GHL integration."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import GHLCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: GHLCoordinator = hass.data[DOMAIN][entry.entry_id]
    return {
        "host": coordinator.client.host,
        "port": coordinator.client.port,
        "detected_model": coordinator.model,
        "profilux": coordinator.profilux,
        "mitras": coordinator.mitras,
        "available": {
            name: ok for name, ok in sorted(coordinator.available.items()) if ok
        },
        "values": {
            name: value
            for name, value in sorted(coordinator._last_data.items())
            if value is not None
        },
    }