"""Model detection and model-aware resource defaults for GHL devices."""

from __future__ import annotations

import logging
from typing import Optional

from . import ghl_api as api
from .const import (
    CONF_MAX_DOSER,
    CONF_MAX_FLOW,
    CONF_MAX_ILLUM,
    CONF_MAX_ION,
    CONF_MAX_LEVEL,
    CONF_MAX_SENSOR,
    CONF_MAX_SWITCH,
    DEFAULT_MAX_DOSER,
    DEFAULT_MAX_FLOW,
    DEFAULT_MAX_ILLUM,
    DEFAULT_MAX_ION,
    DEFAULT_MAX_LEVEL,
    DEFAULT_MAX_SENSOR,
    DEFAULT_MAX_SWITCH,
    MODEL_GENERIC,
    MODEL_MITRAS,
    MODEL_PROFILUX,
)

_LOGGER = logging.getLogger(__name__)


class ModelScanner:
    """Identify the GHL model and derive sensible resource defaults.

    The scanner reuses an existing client (TCP or WebSocket) so the config
    flow pays for exactly one connection/transport, and ``probe`` only sends
    the small command subset needed for classification.
    """

    def __init__(self, client: api.GHLClient | api.WSGHLClient) -> None:
        self.client = client

    async def probe(self) -> tuple[Optional[str], int]:
        """Detect the model and its illumination channel count.

        Indices differ per model (reference: "Indexes and ranges"):
          ProfiLux:    SENSOR 0-31, ILLUMINATION 0-31, SWITCHCHANNEL 0-63,
                       TIMER 0-31, DOSER 0-31, FLOWSENSOR 0-3,
                       LEVELSENSOR 0-15, IONDIRECTOR 0-4
          Mitras LX7:  only ILLUMINATION 0-7 + indexless SENSOR (heatsink)
          Mitras LX8:  ILLUMINATION 0-12 + indexless SENSOR (heatsink)

        Returns ``(model, illum_max)``; on any error the result degrades to
        ``(MODEL_GENERIC, 32)`` so setup can continue with full ranges.
        """
        probe_cmds = [
            api.sensor_heatsink(),
            api.switch_state(0),
            api.illum_brightness(0),
            api.doser_fill(0),
            api.flow_act(0),
            api.level_state(0),
            api.ion_value(0),
            api.kh_value(),
            api.system_firmware(),
            api.system_serial_number(),
        ]
        try:
            results = await self.client.batch(probe_cmds)
        except api.GHLConnectionError as err:
            _LOGGER.error("Model probe failed: %s", err)
            return MODEL_GENERIC, 32
        probe_data = dict(zip(probe_cmds, results))

        # A living SwitchChannel[0] identifies a ProfiLux.
        if probe_data.get(api.switch_state(0)) is not None \
                and probe_data[api.switch_state(0)].ok:
            return MODEL_PROFILUX, 32

        # The indexless SENSOR (heatsink) only answers on Mitras.
        heatsink = probe_data.get(api.sensor_heatsink())
        if heatsink is not None and heatsink.ok:
            # Distinguish LX7 (illumination 0-7) from LX8 (0-12) by probing
            # channel 8.
            try:
                r = await self.client.send(api.illum_brightness(8))
                return (MODEL_MITRAS, 13) if r.ok else (MODEL_MITRAS, 8)
            except api.GHLConnectionError:
                return MODEL_MITRAS, 8

        return MODEL_GENERIC, 32

    @staticmethod
    def default_resource_counts(model: str, illum_max: int) -> dict[str, int]:
        """Map the detected model to probed-resource counts.

        Only resources the hardware actually has are probed, so a Mitras
        does not create (and poll with NACKs) dozens of ProfiLux-only
        slots. Unknown models fall back to the full ProfiLux ranges - the
        availability scan then marks anything NACKing as unavailable.
        """
        if model == MODEL_PROFILUX:
            return {
                CONF_MAX_SENSOR: 32,
                CONF_MAX_SWITCH: 64,
                CONF_MAX_DOSER: 32,
                CONF_MAX_FLOW: 4,
                CONF_MAX_LEVEL: 16,
                CONF_MAX_ION: 5,
                CONF_MAX_ILLUM: 32,
            }
        if model == MODEL_MITRAS:
            return {
                CONF_MAX_SENSOR: 0,
                CONF_MAX_SWITCH: 0,
                CONF_MAX_DOSER: 0,
                CONF_MAX_FLOW: 0,
                CONF_MAX_LEVEL: 0,
                CONF_MAX_ION: 0,
                CONF_MAX_ILLUM: illum_max,
            }
        return {
            CONF_MAX_SENSOR: DEFAULT_MAX_SENSOR,
            CONF_MAX_SWITCH: DEFAULT_MAX_SWITCH,
            CONF_MAX_DOSER: DEFAULT_MAX_DOSER,
            CONF_MAX_FLOW: DEFAULT_MAX_FLOW,
            CONF_MAX_LEVEL: DEFAULT_MAX_LEVEL,
            CONF_MAX_ION: DEFAULT_MAX_ION,
            CONF_MAX_ILLUM: DEFAULT_MAX_ILLUM,
        }
