"""Component setup for Kocom Wallpad."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, ValuesView
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import DOMAIN, PLATFORMS, VIRTUAL_GASVALVE
from .gateway import KocomGateway, ThermostatBusStats

_BUS_STATS = "thermostat_bus_stats"
_CONVERTERS = "converters"


def _stored_lines(entry: ConfigEntry) -> dict[str, tuple[str, dict[str, Any]]]:
    """Copy the stored lines by value; Home Assistant changes a subentry in place."""
    return {key: (line.title, dict(line.data)) for key, line in entry.subentries.items()}


class _Converters:
    """Keep one set of running gateways and observations across entry reloads."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.running: dict[str | None, KocomGateway] = {}
        self.stats: dict[str | None, ThermostatBusStats] = {}
        self.lock = asyncio.Lock()
        self.applied: dict[str, tuple[str, dict[str, Any]]] = {}
        self.attempted = self.applied
        self.stop_listener: Callable[[], None] | None = None
        self.unsubscribe = async_dispatcher_connect(
            hass, SIGNAL_CONFIG_ENTRY_CHANGED, self.changed
        )

    async def changed(self, _change: object, entry: ConfigEntry) -> None:
        if entry is not self.entry:
            return
        async with self.lock:
            # Look again after each stop: another line may have been removed meanwhile.
            while removed := self.stats.keys() - {None, *entry.subentries}:
                key = removed.pop()
                self.stats.pop(key)
                if gateway := self.running.pop(key, None):
                    await gateway.async_stop()
            stored = _stored_lines(entry)
            if (entry.state is ConfigEntryState.LOADED and self.running
                    and stored != self.attempted):
                self.attempted = stored
                if stored != self.applied:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)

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
                _, gateway = self.running.popitem()
                await gateway.async_stop()


def gateways(hass: HomeAssistant, entry: ConfigEntry) -> ValuesView[KocomGateway]:
    """Return the converters currently running for this entry."""
    converters: _Converters = hass.data[DOMAIN][_CONVERTERS][entry.entry_id]
    return converters.running.values()


def _rename_groups(registry: dr.DeviceRegistry, entry: ConfigEntry, gateway: KocomGateway) -> None:
    """Include retained groups without active entities in a line rename."""
    suffix = f":{gateway.host}"
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if device.via_device_id != gateway.device_registry_id:
            continue
        for domain, identifier in device.identifiers:
            if domain != DOMAIN or not identifier.endswith(suffix):
                continue
            group = identifier.removesuffix(suffix)
            if group == VIRTUAL_GASVALVE:
                group = "가스밸브 가상 단말기"
            elif not group.startswith("KOCOM"):
                continue
            name = f"{gateway.line_name} {group}"
            if device.name != name:
                registry.async_update_device(device.id, name=name)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Kocom Wallpad from a config entry."""
    host: str = entry.data[CONF_HOST]
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, str(host))},
        manufacturer="KOCOM",
        model="Kocom Wallpad",
        name="Kocom Wallpad",
    )
    data = hass.data.setdefault(DOMAIN, {})
    entries = data.setdefault(_CONVERTERS, {})
    if entry.entry_id not in entries:
        entries[entry.entry_id] = _Converters(hass, entry)
    converters: _Converters = entries[entry.entry_id]
    converters.applied = converters.attempted = _stored_lines(entry)
    data.setdefault(_BUS_STATS, {})[entry.entry_id] = converters.stats
    converters.stop_listener = hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_STOP, converters.stop
    )
    entry.async_on_unload(converters.unlisten_stop)
    try:
        # Build every gateway before the first await, so each matches the applied snapshot.
        gateway = KocomGateway(hass, entry, host=host, port=entry.data[CONF_PORT])
        gateway.device_registry_id = parent.id
        gateway.thermostat_bus_stats = converters.stats.setdefault(None, ThermostatBusStats())
        converters.running[None] = gateway
        for key, line in entry.subentries.items():
            host = line.data[CONF_HOST]
            parent = registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                config_subentry_id=key,
                identifiers={(DOMAIN, host)},
                manufacturer="KOCOM",
                model="Kocom Wallpad",
                name=line.title,
            )
            gateway = KocomGateway(hass, entry, host, line.data[CONF_PORT], key, line.title)
            gateway.device_registry_id = parent.id
            gateway.thermostat_bus_stats = converters.stats.setdefault(key, ThermostatBusStats())
            converters.running[key] = gateway
            _rename_groups(registry, entry, gateway)
        for key, gateway in tuple(converters.running.items()):
            # A line removed, or everything stopped, since the last await starts nothing.
            if key in converters.running:
                await gateway.async_get_entity_registry()
            if key in converters.running:
                await gateway.async_start()
            if None not in converters.running:
                data.pop(entry.entry_id, None)
                return False
            if key is None:
                data[entry.entry_id] = gateway
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await converters.stop()
        data.pop(entry.entry_id, None)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        data = hass.data[DOMAIN]
        data.pop(entry.entry_id)
        await data[_CONVERTERS][entry.entry_id].stop()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the thermostat bus observations when the entry is removed."""
    if (data := hass.data.get(DOMAIN)) is not None:
        data.get(_BUS_STATS, {}).pop(entry.entry_id, None)
        if converters := data.get(_CONVERTERS, {}).pop(entry.entry_id, None):
            converters.unsubscribe()
            await converters.stop()
