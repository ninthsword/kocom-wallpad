"""Sensor platform for Kocom Wallpad."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import gateways
from .const import DeviceType
from .entity_base import KocomBaseEntity, setup_entities
from .gateway import KocomGateway
from .models import DeviceState


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kocom sensor platform."""
    for gateway in gateways(hass, entry):
        setup_entities(gateway, Platform.SENSOR, KocomSensor, async_add_entities)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomSensor(KocomBaseEntity, SensorEntity):
    """Representation of a Kocom sensor."""
    
    def __init__(self, gateway: KocomGateway, device: DeviceState) -> None:
        """Initialize the sensor."""
        super().__init__(gateway, device)
        if self.device_class in (
            SensorDeviceClass.TEMPERATURE,
            SensorDeviceClass.HUMIDITY,
            SensorDeviceClass.CO2,
            SensorDeviceClass.PM10,
            SensorDeviceClass.PM25,
            SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS,
        ):
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        if self._device.key.device_type == DeviceType.ELEVATOR:
            return self.gateway.is_transport_available()
        return super().available

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> str | int | float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        if self._device.key.device_type == DeviceType.ELEVATOR and not self.gateway.is_device_state_confirmed(self._device.key):
            return None
        return self._device.state
    
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def device_class(self) -> SensorDeviceClass | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.attribute.get("device_class", None)
    
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_unit_of_measurement(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.attribute.get("unit_of_measurement", None)
