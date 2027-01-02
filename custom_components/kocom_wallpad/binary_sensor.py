"""Binary Sensor platform for Kocom Wallpad."""

from __future__ import annotations

from typing import Any, cast

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KocomConfigEntry, running_converters
from .const import DOMAIN, VIRTUAL_GASVALVE, DeviceType, SubType, converters
from .entity_base import KocomBaseEntity, setup_entities
from .functions import wallpad_device_identifier
from .gateway import KocomGateway
from .models import DeviceState
from .virtual_gasvalve import VirtualGasValve

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KocomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kocom binary sensor platform."""
    state = running_converters(hass, entry)
    setup_entities(state, Platform.BINARY_SENSOR, KocomBinarySensor, async_add_entities)
    for gateway in tuple(state.running.values()):
        async_add_entities([KocomConnectivity(gateway)])
        if gateway.virtual_gasvalve is not None:
            async_add_entities([KocomVirtualGasValve(gateway, gateway.virtual_gasvalve)])


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomBinarySensor(KocomBaseEntity, BinarySensorEntity):
    """Representation of a Kocom binary sensor."""

    def __init__(self, gateway: KocomGateway, device: DeviceState) -> None:
        """Initialize the binary sensor."""
        super().__init__(gateway, device)
        if device.key.sub_type == SubType.ERRCODE:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        if self._device.key.device_type == DeviceType.ELEVATOR:
            return self.gateway.is_transport_available()
        return super().available

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        if self._device.key.device_type == DeviceType.ELEVATOR and not self.gateway.is_device_state_confirmed(self._device.key):
            return None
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
    _attr_translation_key = VIRTUAL_GASVALVE
    _attr_device_class = BinarySensorDeviceClass.OPENING

    def __init__(self, gateway: KocomGateway, valve: VirtualGasValve) -> None:
        """Initialize the host-scoped virtual device and entity."""
        self._valve = valve
        identity = f"{VIRTUAL_GASVALVE}:{gateway.converter_id}"
        self._attr_unique_id = identity
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identity)},
            manufacturer="KOCOM",
            model="Virtual Gas Valve",
            translation_key=VIRTUAL_GASVALVE,
            # Setup registers the parent device before it creates entities.
            via_device_id=cast(str, gateway.device_registry_id),
        )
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
        self._attr_unique_id = f"connectivity:{gateway.converter_id}"
        if len(converters(gateway.entry.data)) > 1:
            self._attr_translation_key = "converter_connectivity"
            self._attr_translation_placeholders = {"converter": gateway.name}
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, wallpad_device_identifier(gateway.entry))})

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
