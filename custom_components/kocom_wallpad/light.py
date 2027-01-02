"""Light platform for Kocom Wallpad."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import LightEntity
from homeassistant.components.light.const import ColorMode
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
    async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up Kocom light platform."""
    setup_entities(running_converters(hass, entry), Platform.LIGHT, KocomLight, async_add_entities)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomLight(KocomBaseEntity, LightEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Kocom light."""

    # HA types this instance attribute; preserve the existing shared, unmodified default.
    _attr_supported_color_modes: set[ColorMode] | None = {ColorMode.ONOFF}
    _attr_color_mode = ColorMode.ONOFF

    def __init__(self, gateway: KocomGateway, device: DeviceState) -> None:
        """Initialize the light."""
        super().__init__(gateway, device)

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.state

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send_or_raise("turn_on")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send_or_raise("turn_off")
