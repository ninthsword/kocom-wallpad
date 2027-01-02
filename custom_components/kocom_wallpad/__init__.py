"""Component setup for Kocom Wallpad."""

from __future__ import annotations

import asyncio
from collections import UserDict
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeAlias, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util.hass_dict import HassKey

from .const import (
    CONF_CONVERTER_ID,
    CONF_DISABLED,
    DOMAIN,
    LOGGER,
    PLATFORMS,
    VIRTUAL_GASVALVE,
    DeviceType,
    SubType,
    converters,
    is_converter_disabled,
    with_converters,
)
from .functions import (
    ENTRY_TITLE,
    FUNCTIONS,
    async_assign_rows,
    async_migrate_registry,
    async_migrate_v1_to_v2,
    async_remove_deleted_converters,
    async_wallpad_device,
    free_wallpad_id,
    wallpad_device_identifier,
)
from .gateway import KocomGateway, ThermostatBusStats
from .models import DeviceKey

if TYPE_CHECKING:
    from .entity_base import KocomBaseEntity


@dataclass
class _EntryPersistence:
    """Per-entry state shared across reloads."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stats: dict[str, ThermostatBusStats] = field(default_factory=dict)
    migrated_elevator_seeds: dict[str, dict[str, Any]] = field(default_factory=dict)


_PERSISTENT_KEY: HassKey[dict[str, _EntryPersistence]] = HassKey(f"{DOMAIN}_persistent")


def _entry_persistence(hass: HomeAssistant, entry_id: str) -> _EntryPersistence:
    return hass.data.setdefault(_PERSISTENT_KEY, {}).setdefault(entry_id, _EntryPersistence())


class _HomeTargets(UserDict[int, float]):
    """The home targets all converters of an entry share; only a report that counts for the room changes them."""

    def __init__(self, gateway: KocomGateway, shared: dict[int, float]) -> None:
        self.gateway = gateway
        self.data = shared

    def __setitem__(self, room: int, target: float) -> None:
        if self.gateway.may_carry(DeviceKey(DeviceType.THERMOSTAT, room, 0, SubType.NONE)):
            self.data[room] = target


class KocomRuntimeData:
    """Keep one entry's running gateways by converter id, what they share, and observations across reloads."""

    def __init__(self, lock: asyncio.Lock, stats: dict[str, ThermostatBusStats]) -> None:
        self.running: dict[str, KocomGateway] = {}
        self.stopping: KocomGateway | None = None
        self.carriers: dict[str, KocomGateway | None] = {}
        self.disabled_devices: set[str] = set()
        self.entities: dict[tuple[int, int, int, int], KocomBaseEntity] = {}
        self.home_targets: dict[int, float] = {}
        self.stats = stats
        self.lock = lock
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


KocomConfigEntry: TypeAlias = ConfigEntry[KocomRuntimeData]


def _get_runtime_data(entry: ConfigEntry) -> KocomRuntimeData | None:
    return getattr(entry, "runtime_data", None)


def running_converters(hass: HomeAssistant, entry: ConfigEntry) -> KocomRuntimeData:
    """Return the entry's running converters and the entities they feed."""
    return entry.runtime_data


def is_address_running(hass: HomeAssistant, host: str) -> bool:
    """Return whether a gateway still uses this address, for example after a refused unload."""
    return any(
        gateway is not None and gateway.host == host
        for entry in hass.config_entries.async_entries(DOMAIN)
        if (state := _get_runtime_data(entry)) is not None
        for gateway in (*state.running.values(), state.stopping)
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


async def _stop_and_notify(state: KocomRuntimeData, converter_id: str, gateway: KocomGateway) -> None:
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
    persistence = hass.data.get(_PERSISTENT_KEY, {}).get(entry.entry_id)
    async with persistence.lock if persistence else nullcontext():
        state = _get_runtime_data(entry)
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
            entry, data=with_converters(entry.data, replaced)
        )
        if state is not None and (gateway := state.running.get(converter_id)) is not None:
            await _stop_and_notify(state, converter_id, gateway)
            state.stats.pop(converter_id, None)
    return None


async def async_delete_converter(hass: HomeAssistant, entry: ConfigEntry, converter_id: str) -> str | None:
    """Stop a converter for good and store its deletion; return why it cannot be deleted.

    It stops here and not in the reload, which Home Assistant may refuse.
    """
    persistence = hass.data.get(_PERSISTENT_KEY, {}).get(entry.entry_id)
    # The lock keeps two deletions apart, so that they cannot take the last converter together.
    async with persistence.lock if persistence else nullcontext():
        state = _get_runtime_data(entry)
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
            entry, data=with_converters(entry.data, settings)
        )
    return None


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Upgrade legacy lines before replacing their switches."""
    if entry.version > 2:
        return False
    await async_get_translations(hass, hass.config.language, "device", {DOMAIN})
    names = await async_get_translations(hass, hass.config.language, "entity", {DOMAIN})
    titles = await async_get_translations(hass, hass.config.language, "title", {DOMAIN})
    if entry.version == 1:
        if entry.minor_version < 2:
            async_migrate_registry(hass, entry, names, entry_title=titles.get(f"component.{DOMAIN}.title", ENTRY_TITLE))
        async_migrate_v1_to_v2(hass, entry, names)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: KocomConfigEntry) -> bool:
    """Set up Kocom Wallpad from a config entry."""
    if entry.version >= 2 and (changes := free_wallpad_id(hass, entry)):
        hass.config_entries.async_update_entry(entry, **changes)
    await async_get_translations(hass, hass.config.language, "device", {DOMAIN})
    parent = async_wallpad_device(hass, entry)
    persistence = _entry_persistence(hass, entry.entry_id)
    settings = converters(entry.data)
    for key in persistence.stats.keys() - {item[CONF_CONVERTER_ID] for item in settings if not is_converter_disabled(item)}:
        del persistence.stats[key]
    state = KocomRuntimeData(lock=persistence.lock, stats=persistence.stats)
    entry.runtime_data = state
    state.stop_listener = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, state.stop)
    entry.async_on_unload(state.unlisten_stop)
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
            state.unlisten_stop()
            del entry.runtime_data
            LOGGER.warning("활성화된 변환기가 없습니다")
            raise ConfigEntryError(translation_domain=DOMAIN, translation_key="no_enabled_converters")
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
        async with state.lock:
            if not state.running:
                state.unlisten_stop()
                return False
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        for device in async_remove_deleted_converters(hass, entry):
            # The entry does not have it any more, so only a report that registers a new device brings it back.
            state.carriers.pop(device, None)
    except BaseException:
        await state.stop()
        state.unlisten_stop()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KocomConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.stop()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: KocomConfigEntry) -> None:
    """Forget the thermostat bus observations when the entry is removed."""
    hass.data.get(_PERSISTENT_KEY, {}).pop(entry.entry_id, None)
    if state := _get_runtime_data(entry):
        await state.stop()


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: KocomConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removal only when no running converter provides the device."""
    if (DOMAIN, wallpad_device_identifier(config_entry)) in device_entry.identifiers:
        return False
    if (state := _get_runtime_data(config_entry)) is None:
        return True
    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        if identifier.startswith(f"{VIRTUAL_GASVALVE}:"):
            gateway = state.running.get(identifier.partition(":")[2])
            if gateway is not None and gateway.virtual_gasvalve is not None:
                return False
            continue
        types = {dt for dt, (ident, _) in FUNCTIONS.items() if ident == identifier}
        if not types:
            continue
        for device_uid, carrier in state.carriers.items():
            if carrier not in state.running.values():
                continue
            try:
                device_type = DeviceType(int(device_uid.partition("-")[0]))
            except ValueError:
                continue
            if device_type in types:
                return False
    return True
