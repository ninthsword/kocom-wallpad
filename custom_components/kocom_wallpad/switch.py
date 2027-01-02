"""Switch platform for Kocom Wallpad."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KocomConfigEntry, running_converters
from .entity_base import KocomBaseEntity, setup_entities
from .gateway import KocomGateway
from .models import DeviceState

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KocomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kocom switch platform."""
    setup_entities(running_converters(hass, entry), Platform.SWITCH, KocomSwitch, async_add_entities)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomSwitch(KocomBaseEntity, SwitchEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Kocom switch."""

    def __init__(self, gateway: KocomGateway, device: DeviceState) -> None:
        """Initialize the switch."""
        super().__init__(gateway, device)
        
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def device_class(self) -> SwitchDeviceClass:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.attribute.get("device_class", SwitchDeviceClass.SWITCH)

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.state

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send_or_raise("turn_on")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send_or_raise("turn_off")
