"""Fan platform for Kocom Wallpad."""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.percentage import (
    ordered_list_item_to_percentage,
    percentage_to_ordered_list_item,
)

from . import KocomConfigEntry, running_converters
from .const import DOMAIN
from .entity_base import KocomBaseEntity, setup_entities
from .gateway import KocomGateway
from .models import DeviceState

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KocomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kocom fan platform."""
    setup_entities(running_converters(hass, entry), Platform.FAN, KocomFan, async_add_entities)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class KocomFan(KocomBaseEntity, FanEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Kocom fan."""

    def __init__(self, gateway: KocomGateway, device: DeviceState) -> None:
        """Initialize the fan."""
        super().__init__(gateway, device)
        self._attr_supported_features = (
            FanEntityFeature.SET_SPEED |
            FanEntityFeature.TURN_OFF |
            FanEntityFeature.TURN_ON
        )
        if device.attribute["feature_preset"]:
            self._attr_supported_features |= FanEntityFeature.PRESET_MODE

    @callback
    def update_from_state(self) -> None:
        """Refresh only preset support when a later report discovers modes."""
        if self._device.attribute["feature_preset"]:
            self._attr_supported_features |= FanEntityFeature.PRESET_MODE
        else:
            self._attr_supported_features &= ~FanEntityFeature.PRESET_MODE
        super().update_from_state()

    @property
    def is_on(self) -> bool:
        return self._device.state["state"]
    
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def speed_count(self) -> int:  # pyright: ignore[reportIncompatibleVariableOverride]
        return len(self._device.attribute["speed_list"])

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def percentage(self) -> int:  # pyright: ignore[reportIncompatibleVariableOverride]
        if not self._device.state["state"] or self._device.state["speed"] == 0:
            return 0
        return ordered_list_item_to_percentage(self._device.attribute["speed_list"], self._device.state["speed"])
    
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def preset_mode(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.state["preset_mode"]
    
    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def preset_modes(self) -> list[str]:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._device.attribute["preset_modes"]

    async def async_set_percentage(self, percentage: int) -> None:
        args = {"speed": 0}
        if percentage > 0:
            args["speed"] = percentage_to_ordered_list_item(self._device.attribute["speed_list"], percentage)
        await self._async_send_or_raise("set_percentage", **args)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode not in self.preset_modes:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unsupported_preset_mode",
                translation_placeholders={"preset_mode": preset_mode},
            )
        args = {"preset_mode": preset_mode}
        await self._async_send_or_raise("set_preset", **args)

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        if preset_mode is not None:
            await self.async_set_preset_mode(preset_mode)
        elif percentage is not None:
            await self.async_set_percentage(percentage)
        else:
            await self._async_send_or_raise("turn_on")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send_or_raise("turn_off")
