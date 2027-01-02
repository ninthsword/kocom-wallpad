"""Button platform for Kocom Wallpad."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KocomConfigEntry, running_converters
from .const import DeviceType, SubType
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
    def format_key(self) -> str:
        key = self._device.key
        if key.device_type == DeviceType.ELEVATOR and key.sub_type == SubType.NONE and self.gateway.controller.uses_panel_call(key):
            return "elevator-down"
        return super().format_key

    @callback
    def _sync_button_description(self) -> None:
        key = self.format_key
        if self.entity_description.key == key:
            return
        self.entity_description = ButtonEntityDescription(
            key=key, has_entity_name=True, translation_key=key,
            translation_placeholders={"id": self.format_translation_placeholders},
        )
        for attr in ("translation_key", "_name_translation_key", "name"):
            vars(self).pop(attr, None)
        if self.hass is not None and self.entity_id is not None:
            registry = er.async_get(self.hass)
            if registry.async_get(self.entity_id) is not None:
                original_name = self.name if isinstance(self.name, str) else None
                registry.async_update_entity(self.entity_id, translation_key=key, original_name=original_name)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._sync_button_description()

    @callback
    def update_from_state(self) -> None:
        self._sync_button_description()
        super().update_from_state()

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        if not self.gateway.is_transport_available():
            return False
        key = self._device.key
        if key.device_type == DeviceType.ELEVATOR and key.sub_type == SubType.UP:
            return self.gateway.can_use_elevator_up(key)
        return True

    async def async_press(self) -> None:
        await self._async_send_or_raise("press")
