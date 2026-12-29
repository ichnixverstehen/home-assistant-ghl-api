"""The GHL API integration (ProfiLux 4/4.1, Mitras LX7/LX8)."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_TRANSPORT,
    CONF_TIMEOUT,
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    DEFAULT_TRANSPORT,
    DOMAIN,
    PLATFORMS,
    TRANSPORT_WS,
    WS_DEFAULT_PORT,
)
from .coordinator import GHLCoordinator
from .ghl_api import GHLClient, GHLConnectionError, WSGHLClient

_LOGGER = logging.getLogger(__name__)

_ISSUE_API_DISABLED = "api_disabled"


def make_client(entry: ConfigEntry) -> GHLClient | WSGHLClient:
    """Build the API client for the entry's configured transport.

    WebSocket (default) uses the documented multi-client endpoint on port 80
    and keeps one persistent connection; the TCP transport uses the
    single-client API on the entry's port (default 10002).
    """
    merged = {**entry.data, **entry.options}
    host = str(merged[CONF_HOST])
    timeout = float(merged.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))
    transport = str(merged.get(CONF_TRANSPORT, DEFAULT_TRANSPORT))
    if transport == TRANSPORT_WS:
        # WebSocket always uses the fixed port 80 (WS_DEFAULT_PORT),
        # never the configurable TCP port (CONF_PORT).
        return WSGHLClient(host=host, port=WS_DEFAULT_PORT, timeout=timeout)
    return GHLClient(
        host=host,
        port=int(merged.get(CONF_PORT, DEFAULT_PORT)),
        timeout=timeout,
    )


async def _set_api_disabled_issue(
    hass: HomeAssistant, coordinator: GHLCoordinator
) -> None:
    """Show a Home Assistant issue when the device answers all GETs with NACK (-105)."""
    if coordinator.api_disabled:
        ir.async_create_issue(
            hass,
            DOMAIN,
            _ISSUE_API_DISABLED,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="api_disabled",
            translation_placeholders={
                "host": coordinator.host,
            },
            learn_more_url="https://www.aquariumcomputer.com/software/ghl-api/",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, _ISSUE_API_DISABLED)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a GHL entry."""
    client = make_client(entry)

    try:
        response = await client.send("Get Sensor[0] ActValue")
    except GHLConnectionError as err:
        raise ConfigEntryNotReady(
            f"GHL device at {entry.data[CONF_HOST]} is not reachable: {err}"
        ) from err
    if not response.ok:
        _LOGGER.debug(
            "First probe answered NACK (%s) - device is reachable",
            response.error_code,
        )

    coordinator = GHLCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    await _set_api_disabled_issue(hass, coordinator)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a GHL entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None and isinstance(coordinator.client, WSGHLClient):
            await coordinator.client.close()
    return unload_ok
