"""Base platform for Kocom Wallpad."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntityDescription
from homeassistant.components.button import ButtonEntityDescription
from homeassistant.components.climate import ClimateEntityDescription
from homeassistant.components.fan import FanEntityDescription
from homeassistant.components.light import LightEntityDescription
from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.components.switch import SwitchEntityDescription
from homeassistant.components.valve.entity import ValveEntityDescription
from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .const import DOMAIN, LOGGER, SubType
from .functions import (
    FUNCTIONS,
    async_store_converter,
    device_row,
    wallpad_id,
)
from .gateway import KocomGateway

ENTITY_DESCRIPTION_MAP = {
    Platform.LIGHT: LightEntityDescription,
    Platform.VALVE: ValveEntityDescription,
    Platform.BUTTON: ButtonEntityDescription,
    Platform.SWITCH: SwitchEntityDescription,
    Platform.CLIMATE: ClimateEntityDescription,
    Platform.FAN: FanEntityDescription,
    Platform.SENSOR: SensorEntityDescription,
    Platform.BINARY_SENSOR: BinarySensorEntityDescription
}


def setup_entities(state, platform: Platform, entity_type, async_add_entities) -> None:
    """Publish each restored or newly discovered device once, through the converter that carries it."""
    @callback
    def add_devices(gateway, devices):
        new = []
        for dev in devices:
            if not gateway.carries(dev.key):
                continue
            if (entity := state.entities.get(dev.key.key)) is None:
                state.entities[dev.key.key] = entity = entity_type(gateway, dev)
                new.append(entity)
            else:
                entity.async_reported(gateway, dev)
        if new:
            async_add_entities(new)

    for gateway in tuple(state.running.values()):
        gateway.platform_unsubs.append(async_dispatcher_connect(
            gateway.hass, gateway.async_signal_new_device(platform), partial(add_devices, gateway)
        ))
        add_devices(gateway, gateway.get_devices_from_platform(platform))


class KocomBaseEntity(RestoreEntity):
    """Base class for Kocom entities."""

    _attr_should_poll = False

    def __init__(self, gateway, device) -> None:
        """Initialize the base entity."""
        super().__init__()
        self.gateway = gateway
        self._device: Any = device
        self._unsubs: list[Callable[[], None]] = []

        self._attr_unique_id = f"{device.key.unique_id}:{wallpad_id(gateway.entry)}"
        self.entity_description = ENTITY_DESCRIPTION_MAP[self._device.platform](
            key=self.format_key,
            has_entity_name=True,
            translation_key=self.format_key,
            translation_placeholders={"id": self.format_translation_placeholders}
        )
        identifier, device_key = FUNCTIONS[device.key.device_type]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer="KOCOM",
            model="Wallpad",
            translation_key=device_key,
            via_device_id=self.gateway.device_registry_id,
        )
        
    @property
    def format_key(self) -> str:
        if self._device.key.sub_type == SubType.NONE:
            return self._device.key.device_type.name.lower()
        else:
            return f"{self._device.key.device_type.name.lower()}-{self._device.key.sub_type.name.lower()}"

    @property
    def format_translation_placeholders(self) -> str:
        if self._device.key.sub_type == SubType.NONE:
            return f"{self._device.key.room_index!s}-{self._device.key.device_index!s}"
        else:
            return f"{self._device.key.room_index!s}-{self._device.key.device_index!s}"

    @callback
    def add_to_platform_abort(self) -> None:
        """Remember the new carrier even when a recreated row is disabled."""
        if (
            self.hass is not None and self.registry_entry is not None
            and self.registry_entry.disabled and self.gateway.converter_id is not None
        ):
            async_store_converter(self.hass, self.registry_entry, self.gateway.converter_id)
        super().add_to_platform_abort()

    async def async_added_to_hass(self):
        for gateway in self.gateway.peers:
            self._unsubs.append(async_dispatcher_connect(
                self.hass,
                gateway.async_signal_device_updated(self._device.key.unique_id),
                partial(self.async_reported, gateway),
            ))
        # Home Assistant gives a row it deleted earlier its former options back.
        row = device_row(self.hass, self.gateway.entry, self._device.platform, self._device.key.unique_id)
        if row is not None and self.gateway.converter_id is not None:
            async_store_converter(self.hass, row, self.gateway.converter_id)
        # A report can arrive after platform construction but before subscription.
        self._device = self.gateway.registry.get(self._device.key) or self._device

    def get_initial_entity_options(self) -> Mapping[str, Mapping[str, Any]]:
        """Remember the carrier in a new row, also in one that is created disabled."""
        return {
            **(super().get_initial_entity_options() or {}), DOMAIN: {"converter": self.gateway.converter_id},
        }

    @callback
    def async_reported(self, gateway: KocomGateway, dev: Any) -> None:
        """Follow the converter that carries the device; what another one reports changes nothing."""
        if not gateway.carries(dev.key):
            return
        self.gateway = gateway
        self._device = dev
        if self._unsubs:
            self.update_from_state()

    async def async_will_remove_from_hass(self) -> None:
        for unsub in self._unsubs:
            try:
                unsub()
            except (RuntimeError, ValueError) as err:
                LOGGER.debug("엔티티 구독 해제에 실패했습니다: %s", err)
        self._unsubs.clear()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the subscription on an entity_id change; signals use the device key."""
        base_changed = getattr(super(), "async_entity_id_changed", None)
        if base_changed is not None:
            base_changed(old_entity_id)

    @callback
    def update_from_state(self) -> None:
        self.async_write_ha_state()

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self.gateway.is_device_available(self._device.key)

    async def _async_send_or_raise(
        self,
        action: str,
        *,
        context: object | None = None,
        **args: Any,
    ) -> None:
        """Send an action and surface transport/confirmation failures to HA."""
        if not self.available:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_connected")
        if context is None:
            sent = await self.gateway.async_send_action(self._device.key, action, **args)
        else:
            sent = await self.gateway.async_send_action(
                self._device.key, action, context=context, **args
            )
        if not sent:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="command_failed")

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        return RestoredExtraData({
            "packet": getattr(self._device, "_packet", b"").hex(),
            "device_storage": self.gateway.controller._device_storage
        })
