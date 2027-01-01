"""Component setup for Kocom Wallpad."""

from __future__ import annotations

import asyncio
from collections import UserDict
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.translation import async_get_translations

from .const import (
    CONF_CONVERTER_ID,
    CONF_DISABLED,
    DOMAIN,
    LOGGER,
    PLATFORMS,
    DeviceType,
    SubType,
    converters,
    is_converter_disabled,
    with_converters,
)
from .functions import (
    async_assign_rows,
    async_migrate_registry,
    async_remove_deleted_converters,
    async_wallpad_device,
)
from .gateway import KocomGateway, ThermostatBusStats
from .models import DeviceKey

if TYPE_CHECKING:
    from .entity_base import KocomBaseEntity

_BUS_STATS = "thermostat_bus_stats"
_CONVERTERS = "converters"


class _HomeTargets(UserDict[int, float]):
    """The home targets all converters of an entry share; only a report that counts for the room changes them."""

    def __init__(self, gateway: KocomGateway, shared: dict[int, float]) -> None:
        self.gateway = gateway
        self.data = shared

    def __setitem__(self, room: int, target: float) -> None:
        if self.gateway.may_carry(DeviceKey(DeviceType.THERMOSTAT, room, 0, SubType.NONE)):
            self.data[room] = target


class _Converters:
    """Keep one entry's running gateways by converter id, what they share, and observations across reloads."""

    def __init__(self) -> None:
        self.running: dict[str, KocomGateway] = {}
        self.stopping: KocomGateway | None = None
        self.carriers: dict[str, KocomGateway | None] = {}
        self.disabled_devices: set[str] = set()
        self.entities: dict[tuple[int, int, int, int], KocomBaseEntity] = {}
        self.home_targets: dict[int, float] = {}
        self.stats: dict[str, ThermostatBusStats] = {}
        self.lock = asyncio.Lock()
        self.stop_listener: Callable[[], None] | None = None

    @callback
    def unlisten_stop(self) -> None:
        if self.stop_listener is not None:
            self.stop_listener()
            self.stop_listener = None

    async def stop(self, event: Event | None = None) -> None:
        if event is not None:
            # Home Assistant has already removed the one-time listener that fired.
            self.stop_listener = None
        async with self.lock:
            while self.running:
                await self.stop_one(next(reversed(self.running)))

    async def stop_one(self, converter_id: str) -> None:
        """Stop one gateway once; its address stays in use until then."""
        self.stopping = gateway = self.running.pop(converter_id)
        try:
            await gateway.async_stop()
        finally:
            self.stopping = None


def running_converters(hass: HomeAssistant, entry: ConfigEntry) -> _Converters:
    """Return the entry's running converters and the entities they feed."""
    return hass.data[DOMAIN][_CONVERTERS][entry.entry_id]


def is_address_running(hass: HomeAssistant, host: str) -> bool:
    """Return whether a gateway still uses this address, for example after a refused unload."""
    states: dict[str, _Converters] = hass.data.get(DOMAIN, {}).get(_CONVERTERS, {})
    return any(
        gateway is not None and gateway.host == host
        for state in states.values() for gateway in (*state.running.values(), state.stopping)
    )


def is_address_configured(hass: HomeAssistant, host: str) -> bool:
    """Return whether a converter uses this address, in storage or still running after a refused unload."""
    return any(
        item.get(CONF_HOST) == host
        for entry in hass.config_entries.async_entries(DOMAIN)
        # An entry that is not converted yet still stores its lines.
        for item in (*converters(entry.data), *(line.data for line in entry.subentries.values()))
    ) or is_address_running(hass, host)


def has_other_enabled(settings: list[Mapping[str, Any]], converter_id: str) -> bool:
    return any(not is_converter_disabled(item) for item in settings if item[CONF_CONVERTER_ID] != converter_id)


def _deletion_refusal(hass: HomeAssistant, entry: ConfigEntry, converter_id: str) -> str | None:
    settings = converters(entry.data)
    known = [item[CONF_CONVERTER_ID] for item in settings]
    if hass.config_entries.async_get_entry(entry.entry_id) is not entry or converter_id not in known:
        return "converter_gone"
    if len(known) == 1:
        return "last_converter"
    return None if has_other_enabled(settings, converter_id) else "last_enabled_converter"


async def _stop_and_notify(state: _Converters, converter_id: str, gateway: KocomGateway) -> None:
    """Reflect a single stop even if Home Assistant refuses the reload."""
    await state.stop_one(converter_id)
    gateway._sync_connection_availability()
    if gateway.virtual_gasvalve is not None:
        gateway.virtual_gasvalve.notify_listeners()


async def async_disable_converter(
    hass: HomeAssistant, entry: ConfigEntry, converter_id: str, *,
    updates: dict[str, Any], removed: set[str], malformed: set[str],
) -> str | None:
    """Validate and store only this edit under the deletion lock before awaiting shutdown."""
    state: _Converters | None = hass.data.get(DOMAIN, {}).get(_CONVERTERS, {}).get(entry.entry_id)
    async with nullcontext() if state is None else state.lock:
        settings = converters(entry.data)
        current = next((item for item in settings if item[CONF_CONVERTER_ID] == converter_id), None)
        if hass.config_entries.async_get_entry(entry.entry_id) is not entry or current is None:
            return "converter_gone"
        if not has_other_enabled(settings, converter_id):
            return "last_enabled_converter"
        if CONF_HOST in updates and updates[CONF_HOST] != current[CONF_HOST] and is_address_configured(hass, updates[CONF_HOST]):
            return "already_configured"
        kept = {key: value for key, value in current.items() if key not in removed and key not in malformed}
        changed = {**kept, **updates, CONF_DISABLED: True}
        replaced = [changed if item is current else item for item in settings]
        # Force a real write for malformed numeric values equal to booleans.
        if malformed and with_converters(entry.data, replaced) == entry.data:
            hass.config_entries.async_update_entry(
                entry, data=with_converters(entry.data, [kept if item is current else item for item in settings])
            )
        hass.config_entries.async_update_entry(
            entry, unique_id=replaced[0][CONF_HOST], data=with_converters(entry.data, replaced)
        )
        if state is not None and (gateway := state.running.get(converter_id)) is not None:
            await _stop_and_notify(state, converter_id, gateway)
            state.stats.pop(converter_id, None)
    return None


async def async_delete_converter(hass: HomeAssistant, entry: ConfigEntry, converter_id: str) -> str | None:
    """Stop a converter for good and store its deletion; return why it cannot be deleted.

    It stops here and not in the reload, which Home Assistant may refuse.
    """
    state: _Converters | None = hass.data.get(DOMAIN, {}).get(_CONVERTERS, {}).get(entry.entry_id)
    # The lock keeps two deletions apart, so that they cannot take the last converter together.
    async with nullcontext() if state is None else state.lock:
        if refusal := _deletion_refusal(hass, entry, converter_id):
            return refusal
        if state is not None and (gateway := state.running.get(converter_id)) is not None:
            await _stop_and_notify(state, converter_id, gateway)
            # Other settings may have changed during the stop.
            if refusal := _deletion_refusal(hass, entry, converter_id):
                return refusal
        if state is not None:
            state.stats.pop(converter_id, None)
        settings = [item for item in converters(entry.data) if item[CONF_CONVERTER_ID] != converter_id]
        hass.config_entries.async_update_entry(
            entry, unique_id=settings[0][CONF_HOST], data=with_converters(entry.data, settings)
        )
    return None


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Group an older entry's devices by function and take in its lines."""
    if entry.version == 1 and entry.minor_version < 2:
        async_migrate_registry(
            hass, entry, await async_get_translations(hass, hass.config.language, "entity", {DOMAIN})
        )
    return entry.version == 1


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Kocom Wallpad from a config entry."""
    parent = async_wallpad_device(hass, entry)
    data = hass.data.setdefault(DOMAIN, {})
    state: _Converters = data.setdefault(_CONVERTERS, {}).setdefault(entry.entry_id, _Converters())
    state.carriers.clear()
    state.disabled_devices.clear()
    state.entities.clear()
    state.home_targets.clear()
    state.stop_listener = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, state.stop)
    entry.async_on_unload(state.unlisten_stop)
    settings = converters(entry.data)
    for key in state.stats.keys() - {item[CONF_CONVERTER_ID] for item in settings if not is_converter_disabled(item)}:
        del state.stats[key]
    data.setdefault(_BUS_STATS, {})[entry.entry_id] = state.stats
    try:
        for index, item in enumerate(settings):
            if is_converter_disabled(item):
                continue
            key: str = item[CONF_CONVERTER_ID]
            gateway = KocomGateway(hass, entry, item[CONF_HOST], item[CONF_PORT], index, key)
            gateway.device_registry_id = parent.id
            gateway.carriers = state.carriers
            gateway.disabled_devices = state.disabled_devices
            cast(Any, gateway.controller)._home_targets = _HomeTargets(gateway, state.home_targets)
            gateway.thermostat_bus_stats = state.stats.setdefault(key, ThermostatBusStats())
            state.running[key] = gateway
        if not state.running:
            LOGGER.warning("활성화된 변환기가 없습니다")
            state.unlisten_stop()
            return False
        # Before any gateway starts, so that no report or write is judged without it.
        carriers = async_assign_rows(hass, entry, disabled_devices=state.disabled_devices)
        state.carriers.update({
            device: state.running.get(converter or "") for device, converter in carriers.items()
        })
        gateways = tuple(state.running.values())
        for gateway in gateways:
            gateway.peers = gateways
        for gateway in gateways:
            await gateway.async_get_entity_registry()
        # Only the first waits for its connection, so the others start before it.
        for gateway in reversed(gateways):
            # One deleted or stopped since the last await starts nothing.
            if state.running.get(gateway.converter_id or "") is gateway:
                await gateway.async_start()
        if not state.running:
            return False
        data[entry.entry_id] = gateways[0]
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        for device in async_remove_deleted_converters(hass, entry):
            # The entry does not have it any more, so only a report that registers a new device brings it back.
            state.carriers.pop(device, None)
    except BaseException:
        await state.stop()
        data.pop(entry.entry_id, None)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
        await running_converters(hass, entry).stop()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the thermostat bus observations when the entry is removed."""
    if (data := hass.data.get(DOMAIN)) is not None:
        data.get(_BUS_STATS, {}).pop(entry.entry_id, None)
        if state := data.get(_CONVERTERS, {}).pop(entry.entry_id, None):
            await state.stop()
