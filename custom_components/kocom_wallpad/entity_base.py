"""Base platform for Kocom Wallpad."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntityDescription
from homeassistant.components.climate import ClimateEntityDescription
from homeassistant.components.fan import FanEntityDescription
from homeassistant.components.light import LightEntityDescription
from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.components.switch import SwitchEntityDescription
from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .const import DOMAIN, LOGGER, DeviceType, SubType
from .gateway import KocomGateway

ENTITY_DESCRIPTION_MAP = {
    Platform.LIGHT: LightEntityDescription,
    Platform.SWITCH: SwitchEntityDescription,
    Platform.CLIMATE: ClimateEntityDescription,
    Platform.FAN: FanEntityDescription,
    Platform.SENSOR: SensorEntityDescription,
    Platform.BINARY_SENSOR: BinarySensorEntityDescription
}


def setup_entities(gateway: KocomGateway, platform: Platform, entity_type, async_add_entities) -> None:
    """Publish restored and newly discovered devices under the same converter."""
    @callback
    def add_devices(devices):
        if devices:
            async_add_entities(
                [entity_type(gateway, dev) for dev in devices],
                config_subentry_id=gateway.subentry_id,
            )

    gateway.platform_unsubs.append(async_dispatcher_connect(
        gateway.hass, gateway.async_signal_new_device(platform), add_devices
    ))
    add_devices(gateway.get_devices_from_platform(platform))


class KocomBaseEntity(RestoreEntity):
    """Base class for Kocom entities."""

    _attr_should_poll = False

    def __init__(self, gateway, device) -> None:
        """Initialize the base entity."""
        super().__init__()
        self.gateway = gateway
        self._device = device
        self._unsubs: list[Callable[[], None]] = []

        self._attr_unique_id = f"{device.key.unique_id}:{self.gateway.host}"
        self.entity_description = ENTITY_DESCRIPTION_MAP[self._device.platform](
            key=self.format_key,
            has_entity_name=True,
            translation_key=self.format_key,
            translation_placeholders={"id": self.format_translation_placeholders}
        )
        group = self.format_identifiers
        is_line = getattr(gateway, "subentry_id", None) is not None
        self._attr_device_info = DeviceInfo(
            connections={(self.gateway.host, self._attr_unique_id)},
            identifiers={(DOMAIN, f"{group}:{gateway.host}" if is_line else group)},
            manufacturer="KOCOM Co., Ltd",
            model="Smart Wallpad",
            name=f"{gateway.line_name} {group}" if is_line else group,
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

    @property
    def format_identifiers(self) -> str:
        if self._device.key.device_type in {
            DeviceType.VENTILATION, DeviceType.GASVALVE, DeviceType.ELEVATOR, DeviceType.MOTION
        }:
            return "KOCOM"
        elif self._device.key.device_type in {
            DeviceType.LIGHT, DeviceType.LIGHTCUTOFF, DeviceType.DIMMINGLIGHT
        }:
            return "KOCOM LIGHT"
        else:
            return f"KOCOM {self._device.key.device_type.name}"

    async def async_added_to_hass(self):
        sig = self.gateway.async_signal_device_updated(self._device.key.unique_id)

        @callback
        def _handle_update(dev):
            self._device = dev
            self.update_from_state()
        self._unsubs.append(async_dispatcher_connect(self.hass, sig, _handle_update))
        # A report can arrive after platform construction but before subscription.
        self._device = self.gateway.registry.get(self._device.key) or self._device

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
        description: str,
        action: str,
        *,
        context: object | None = None,
        **args: Any,
    ) -> None:
        """Send an action and surface transport/confirmation failures to HA."""
        if not self.available:
            raise HomeAssistantError("코콤 월패드에 연결할 수 없습니다")
        if context is None:
            sent = await self.gateway.async_send_action(self._device.key, action, **args)
        else:
            sent = await self.gateway.async_send_action(
                self._device.key, action, context=context, **args
            )
        if not sent:
            raise HomeAssistantError(f"코콤 월패드 명령에 실패했습니다: {description}")

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        return RestoredExtraData({
            "packet": getattr(self._device, "_packet", b"").hex(),
            "device_storage": self.gateway.controller._device_storage
        })
