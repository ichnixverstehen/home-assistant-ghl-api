"""Config and options flow for the GHL integration.

The setup is deliberately a single step ("Plug & Play"): host (+ transport)
in, a quick probe runs, the model is detected, and the entry is created with
model-appropriate resource counts. Everything the probe could not know (which
channels actually answer) is resolved dynamically by the coordinator's
availability scan, and can be tuned later in the options flow.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    OptionsFlowWithConfigEntry,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .const import (
    CONF_HIDE_UNNAMED,
    CONF_SENSOR_CONFIG,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    CONF_MAX_DOSER,
    CONF_MAX_FLOW,
    CONF_MAX_ILLUM,
    CONF_MAX_ION,
    CONF_MAX_LEVEL,
    CONF_MAX_SENSOR,
    CONF_MAX_SWITCH,
    CONF_SCAN_INTERVAL,
    CONF_THUNDERSTORM_DURATION,
    CONF_TIMEOUT,
    CONF_TRANSPORT,
    CONF_USE_NAMES,
    DEFAULT_HIDE_UNNAMED,
    DEFAULT_SENSOR_CONFIG,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_THUNDERSTORM_DURATION,
    DEFAULT_TIMEOUT,
    DEFAULT_TRANSPORT,
    DEFAULT_USE_NAMES,
    DOMAIN,
    TRANSPORT_TCP,
    TRANSPORT_WS,
    WS_DEFAULT_PORT,
)
from .ghl_api import GHLClient, GHLConnectionError, WSGHLClient
from .scanner import ModelScanner

_LOGGER = logging.getLogger(__name__)


def make_client(host: str, transport: str, port: int | None,
                timeout: float) -> GHLClient | WSGHLClient:
    """Build the client for the selected transport.

    WebSocket always uses the documented endpoint port (80); the configured
    port only applies to the TCP transport.
    """
    if transport == TRANSPORT_WS:
        return WSGHLClient(host=host, port=WS_DEFAULT_PORT, timeout=timeout)
    return GHLClient(host=host, port=port or DEFAULT_PORT, timeout=timeout)


class GHLConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for GHL devices."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(entry: ConfigEntry):  # type: ignore[override]
        """Get the options flow."""
        return GHLOptionsFlow(entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Probe the device, detect the model, create the entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            transport = str(user_input.get(CONF_TRANSPORT, DEFAULT_TRANSPORT))
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))

            await self.async_set_unique_id(host)
            self._abort_if_unique_id_configured()

            client = make_client(host, transport, port, DEFAULT_TIMEOUT)
            try:
                # Reachability probe; NACKs are fine (e.g. read-only API),
                # a connection error is not.
                await client.send("Get System Firmware")
                model, illum_max = await ModelScanner(client).probe()
            except GHLConnectionError as err:
                _LOGGER.error("GHL setup probe failed for %s: %s", host, err)
                errors["base"] = "cannot_connect"
            else:
                counts = ModelScanner.default_resource_counts(model, illum_max)
                data = {
                    CONF_HOST: host,
                    # Always store the TCP port; WS ignores it internally.
                    # (Storing the WS port 80 here made a later WS->TCP switch
                    # connect to the HTTP port and fail with "empty response".)
                    CONF_PORT: port,
                    CONF_TRANSPORT: transport,
                    CONF_TIMEOUT: DEFAULT_TIMEOUT,
                    CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                    # Device-given names (DESCRIPTION) make the entities
                    # self-explanatory ("Filter Pump" instead of "Switch 1");
                    # can be switched off in the options.
                    CONF_USE_NAMES: True,
                    CONF_THUNDERSTORM_DURATION: DEFAULT_THUNDERSTORM_DURATION,
                    **counts,
                }
                _LOGGER.info(
                    "GHL device at %s configured via %s (model: %s)",
                    host, transport.upper(), model,
                )
                return self.async_create_entry(
                    title=f"GHL @ {host}",
                    data=data,
                )
            finally:
                if isinstance(client, WSGHLClient):
                    await client.close()

        data_schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(
                    CONF_TRANSPORT, default=DEFAULT_TRANSPORT
                ): vol.In([TRANSPORT_WS, TRANSPORT_TCP]),
                vol.Optional(
                    CONF_PORT, default=DEFAULT_PORT
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=65535, step=1,
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=data_schema, errors=errors
        )


class GHLOptionsFlow(OptionsFlowWithConfigEntry):
    """Handle an options flow for GHL entries."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=_build_options_schema(self.config_entry),
        )


def _build_options_schema(entry: ConfigEntry) -> vol.Schema:
    merged = {**entry.data, **entry.options}
    return vol.Schema(
        {
            vol.Required(
                CONF_TRANSPORT,
                default=merged.get(CONF_TRANSPORT, DEFAULT_TRANSPORT),
            ): vol.In([TRANSPORT_WS, TRANSPORT_TCP]),
            vol.Required(
                CONF_PORT,
                default=int(merged.get(CONF_PORT, DEFAULT_PORT)),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=65535, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_SCAN_INTERVAL,
                default=merged.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            # Timeout is a float (seconds); step="any" keeps decimal values
            # possible, matching the previous vol.Coerce(float) behaviour.
            vol.Required(
                CONF_TIMEOUT, default=merged.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=2.0, max=30.0, step="any",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            # Number selectors in BOX mode: the value stays permanently
            # visible and can be typed directly. (A plain int + vol.Range
            # renders as a slider, whose value only shows while dragging.)
            vol.Required(
                CONF_MAX_SENSOR,
                default=merged.get(CONF_MAX_SENSOR, 32),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=32, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_SWITCH,
                default=merged.get(CONF_MAX_SWITCH, 64),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=64, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_DOSER,
                default=merged.get(CONF_MAX_DOSER, 32),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=32, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_FLOW,
                default=merged.get(CONF_MAX_FLOW, 4),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=8, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_LEVEL,
                default=merged.get(CONF_MAX_LEVEL, 16),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=16, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_ION,
                default=merged.get(CONF_MAX_ION, 5),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=8, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_ILLUM,
                default=merged.get(CONF_MAX_ILLUM, 32),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=32, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_THUNDERSTORM_DURATION,
                default=merged.get(
                    CONF_THUNDERSTORM_DURATION, DEFAULT_THUNDERSTORM_DURATION
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=60, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_USE_NAMES,
                default=bool(merged.get(CONF_USE_NAMES, DEFAULT_USE_NAMES)),
            ): bool,
            vol.Required(
                CONF_HIDE_UNNAMED,
                default=bool(merged.get(CONF_HIDE_UNNAMED, DEFAULT_HIDE_UNNAMED)),
            ): bool,
            vol.Required(
                CONF_SENSOR_CONFIG,
                default=str(
                    merged.get(CONF_SENSOR_CONFIG, DEFAULT_SENSOR_CONFIG) or ""
                ),
            ): str,
        }
    )
