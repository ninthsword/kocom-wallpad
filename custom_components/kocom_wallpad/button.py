"""Button platform for Kocom Wallpad."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KocomConfigEntry, running_converters
from .entity_base import KocomBaseEntity, setup_entities

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KocomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kocom button platform."""
    setup_entities(running_converters(hass, entry), Platform.BUTTON, KocomButton, async_add_entities)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomButton(KocomBaseEntity, ButtonEntity):
    """Representation of a Kocom button."""

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self.gateway.is_transport_available()

    async def async_press(self) -> None:
        await self._async_send_or_raise("press")
