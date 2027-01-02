"""Valve platform for Kocom Wallpad."""

from __future__ import annotations

from homeassistant.components.valve.const import ValveDeviceClass, ValveEntityFeature
from homeassistant.components.valve.entity import ValveEntity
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
    """Set up Kocom valve platform."""
    setup_entities(running_converters(hass, entry), Platform.VALVE, KocomValve, async_add_entities)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomValve(KocomBaseEntity, ValveEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Kocom valve."""

    _attr_device_class = ValveDeviceClass.GAS
    _attr_reports_position = False
    _attr_supported_features = ValveEntityFeature.CLOSE

    @property
    def is_closed(self) -> bool | None:
        return None if self._device.state is None else not bool(self._device.state)

    async def async_close_valve(self) -> None:
        await self._async_send_or_raise("close_valve")
