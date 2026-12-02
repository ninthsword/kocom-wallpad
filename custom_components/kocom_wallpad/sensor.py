"""Sensor platform for Kocom Wallpad."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, DeviceType
from .entity_base import KocomBaseEntity
from .gateway import KocomGateway
from .models import DeviceState


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kocom sensor platform."""
    gateway: KocomGateway = hass.data[DOMAIN][entry.entry_id]

    @callback
    def async_add_sensor(devices=None):
        """Add sensor entities."""
        if devices is None:
            devices = gateway.get_devices_from_platform(Platform.SENSOR)

        entities: list[KocomSensor] = []
        for dev in devices:
            entity = KocomSensor(gateway, dev)
            entities.append(entity)
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, gateway.async_signal_new_device(Platform.SENSOR), async_add_sensor
        )
    )
    async_add_sensor()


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
