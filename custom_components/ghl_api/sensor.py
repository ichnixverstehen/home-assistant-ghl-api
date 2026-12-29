"""Sensor platform for GHL readings."""

from __future__ import annotations

import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfElectricCurrent, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, UNIT_DKH, UNIT_L_PER_H, UNIT_ML
from .coordinator import GHLCoordinator
from .entity import GHLEntity

_LOGGER = logging.getLogger(__name__)

_CELSIUS = UnitOfTemperature.CELSIUS

class GHLSensor(GHLEntity, SensorEntity):
    """Numeric sensor backed by a coordinator query."""

    def __init__(
        self,
        coordinator: GHLCoordinator,
        entry: ConfigEntry,
        name: str,
        qname: str,
        unit: str | None = None,
        device_class: SensorDeviceClass | str | None = None,
        state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT,
        icon: str | None = None,
        precision: int | None = 3,
    ) -> None:
        super().__init__(coordinator, entry, name, qname)
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        # Without an icon and without a device class, Home Assistant falls
        # back to mdi:eye for every unit-less/%-sensor - so each resource
        # type gets a fitting icon here.
        self._attr_icon = icon
        # The GHL API delivers values with three decimals (e.g. 17.125).
        # Since HA 2025.5 device classes carry a *default* display precision
        # (temperature = 1 decimal), which would hide the device's precision;
        # suggested_display_precision restores it. It only affects the shown
        # value - the state keeps the full raw number for statistics.
        self._attr_suggested_display_precision = precision

    @property
    def native_value(self) -> object:
        value = self.coordinator.value(self._qname)
        # A numeric sensor (device class, unit, or measurement state class)
        # must receive a number - a stray non-numeric value (e.g. a DESCRIPTION
        # string that crossed over from the name queries) would crash HA's
        # state calculation with a ValueError. Report unavailable (None) for
        # that cycle instead. String sensors (firmware, serial) carry none of
        # those markers and pass through unchanged.
        if isinstance(value, str) and (
            self._attr_device_class is not None
            or self._attr_native_unit_of_measurement is not None
            or self._attr_state_class == SensorStateClass.MEASUREMENT
        ):
            _LOGGER.debug(
                "Non-numeric value %r for numeric sensor %s - reporting "
                "unavailable this cycle",
                value,
                self._qname,
            )
            return None
        return value

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GHL sensors."""
    coordinator: GHLCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[GHLSensor] = []

    def _name(qname: str, fallback: str) -> str:
        # display_for resolves suffixed value keys ("switch_3_state") to
        # their DESCRIPTION base key ("switch_3") before the lookup.
        return coordinator.display_for(qname) or fallback

    # Generic sensor slots carry whatever the device measures (temperature,
    # pH, ...) and the GHL API does not expose units - so units and device
    # classes come from the "sensor_config" option (e.g. "0=°C:temperature").
    # Without it the sensors stay unitless; the device-given DESCRIPTION name
    # (when use_names is on) says what they measure.
    for qname, index in coordinator.available_names("sensor_"):
        unit, device_class = coordinator.sensor_meta(index)
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                _name(qname, f"Sensor {index + 1}"),
                qname,
                unit=unit,
                device_class=device_class,
            )
        )

    if coordinator.available.get("heatsink"):
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                _name("heatsink", "Heatsink Temperature"),
                "heatsink",
                unit=_CELSIUS,
                device_class=SensorDeviceClass.TEMPERATURE,
            )
        )

    for qname, index in coordinator.available_names("doser_"):
        suffix = "fill" if qname.endswith("_fill") else "capacity"
        display = "Fill Level" if suffix == "fill" else "Capacity"
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                _name(qname, f"Dosing Pump {index + 1} {display}"),
                qname,
                unit=UNIT_ML,
                icon="mdi:cup-water" if suffix == "fill" else "mdi:beaker",
            )
        )

    for qname, index in coordinator.available_names("flow_"):
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                _name(qname, f"Flow Sensor {index + 1} Flow"),
                qname,
                unit=UNIT_L_PER_H,
                icon="mdi:waves",
            )
        )

    for qname, index in coordinator.available_names("switch_"):
        if qname.endswith("_current"):
            entities.append(
                GHLSensor(
                    coordinator,
                    coordinator.entry,
                    _name(qname, f"Switch Channel {index + 1} Current"),
                    qname,
                    unit=UnitOfElectricCurrent.AMPERE,
                    device_class=SensorDeviceClass.CURRENT,
                )
            )

    for qname, index in coordinator.available_names("ion_"):
        if qname.endswith("_value"):
            entities.append(
                GHLSensor(
                    coordinator,
                    coordinator.entry,
                    _name(qname, f"Ion Director {index + 1} Value"),
                    qname,
                    icon="mdi:flash-outline",
                )
            )
        else:
            entities.append(
                GHLSensor(
                    coordinator,
                    coordinator.entry,
                    _name(qname, f"Ion Director {index + 1} Setpoint"),
                    qname,
                    state_class=None,
                    icon="mdi:flash-outline",
                )
            )

    if coordinator.available.get("kh_value"):
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                "KH Director Value",
                "kh_value",
                unit=UNIT_DKH,
                icon="mdi:ph",
            )
        )
    if coordinator.available.get("kh_desvalue"):
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                "KH Director Setpoint",
                "kh_desvalue",
                unit=UNIT_DKH,
                state_class=None,
                icon="mdi:ph",
            )
        )

    for qname, index in coordinator.available_names("illum_"):
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                _name(qname, f"Illumination {index + 1} Brightness"),
                qname,
                unit=PERCENTAGE,
                icon="mdi:lightbulb",
            )
        )

    if coordinator.available.get("system_firmware"):
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                "Firmware",
                "system_firmware",
                state_class=None,
                icon="mdi:chip",
                precision=None,
            )
        )
    if coordinator.available.get("system_serial"):
        entities.append(
            GHLSensor(
                coordinator,
                coordinator.entry,
                "Serial Number",
                "system_serial",
                state_class=None,
                icon="mdi:identifier",
                precision=None,
            )
        )

    async_add_entities(entities)
