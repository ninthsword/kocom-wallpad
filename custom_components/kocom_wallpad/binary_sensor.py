"""Binary Sensor platform for Kocom Wallpad."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, VIRTUAL_GASVALVE
from .entity_base import KocomBaseEntity
from .gateway import KocomGateway
from .models import DeviceState
from .virtual_gasvalve import VirtualGasValve


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kocom binary sensor platform."""
    gateway: KocomGateway = hass.data[DOMAIN][entry.entry_id]

    @callback
    def async_add_binary_sensor(devices=None):
        """Add binary sensor entities."""
        if devices is None:
            devices = gateway.get_devices_from_platform(Platform.BINARY_SENSOR)

        entities: list[KocomBinarySensor] = []
        for dev in devices:
            entity = KocomBinarySensor(gateway, dev)
            entities.append(entity)
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, gateway.async_signal_new_device(Platform.BINARY_SENSOR), async_add_binary_sensor
        )
    )
    async_add_binary_sensor()
    async_add_entities([KocomConnectivity(gateway)])
    if gateway.virtual_gasvalve is not None:
        async_add_entities([KocomVirtualGasValve(gateway, gateway.virtual_gasvalve)])
    

# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomBinarySensor(KocomBaseEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Kocom binary sensor."""

    def __init__(self, gateway: KocomGateway, device: DeviceState) -> None:
        """Initialize the binary sensor."""
        super().__init__(gateway, device)

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.state
    
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def device_class(self) -> BinarySensorDeviceClass | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.attribute.get("device_class", None)
    
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.attribute.get("extra_state", None)


class KocomVirtualGasValve(BinarySensorEntity):
    """The virtual gas valve's state inferred from its two switches (on = open)."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = None
    _attr_device_class = BinarySensorDeviceClass.OPENING

    def __init__(self, gateway: KocomGateway, valve: VirtualGasValve) -> None:
        """Initialize the host-scoped virtual device and entity."""
        self._valve = valve
        identity = f"{VIRTUAL_GASVALVE}:{gateway.host}"
        self._attr_unique_id = identity
        info = DeviceInfo(
            identifiers={(DOMAIN, identity)},
            manufacturer="KOCOM",
            model="가스밸브 가상 단말기",
            name="가스밸브 가상 단말기",
        )
        if gateway.device_registry_id is not None:
            info["via_device_id"] = gateway.device_registry_id
        self._attr_device_info = info
        self._refresh()

    @callback
    def _refresh(self) -> None:
        state = self._valve.state
        self._attr_available = state is not None
        self._attr_is_on = state

    @callback
    def _handle_change(self) -> None:
        self._refresh()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self._refresh()
        self.async_on_remove(self._valve.add_listener(self._handle_change))


class KocomConnectivity(BinarySensorEntity):
    """Whether the transport is connected; stays available to show a lost connection."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "connectivity"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, gateway: KocomGateway) -> None:
        """Attach a host-scoped connectivity sensor to the gateway's parent device."""
        self._gateway = gateway
        self._attr_unique_id = f"connectivity:{gateway.host}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, str(gateway.host))})

    @callback
    def _handle_change(self) -> None:
        self._attr_is_on = self._gateway.is_transport_available()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self._attr_is_on = self._gateway.is_transport_available()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                self._gateway.async_signal_connection_updated(),
                self._handle_change,
            )
        )
