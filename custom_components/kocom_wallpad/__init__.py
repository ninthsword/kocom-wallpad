"""Component setup for Kocom Wallpad."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, PLATFORMS
from .gateway import KocomGateway, ThermostatBusStats

_BUS_STATS = "thermostat_bus_stats"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Kocom Wallpad from a config entry."""
    host: str = entry.data[CONF_HOST]
    port: int = entry.data[CONF_PORT]

    parent = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, str(host))},
        manufacturer="KOCOM",
        model="Kocom Wallpad",
        name="Kocom Wallpad",
    )

    gateway = KocomGateway(hass, entry, host=host, port=port)
    gateway.device_registry_id = parent.id
    data = hass.data.setdefault(DOMAIN, {})
    stats = data.setdefault(_BUS_STATS, {})
    gateway.thermostat_bus_stats = stats.setdefault(entry.entry_id, ThermostatBusStats())
    await gateway.async_get_entity_registry()
    await gateway.async_start()

    data[entry.entry_id] = gateway

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, gateway.async_stop)
    )
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await gateway.async_stop()
        data.pop(entry.entry_id, None)
        raise

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        gateway: KocomGateway = hass.data[DOMAIN].pop(entry.entry_id)
        await gateway.async_stop()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the thermostat bus observations when the entry is removed."""
    if (data := hass.data.get(DOMAIN)) is not None and (stats := data.get(_BUS_STATS)) is not None:
        stats.pop(entry.entry_id, None)
