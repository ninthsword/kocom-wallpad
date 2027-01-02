"""Expose operational data without converter addresses or user-selected entities."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import KocomConfigEntry
from .const import (
    CONF_BOILER_TARGET_HOLD,
    CONF_CONVERTER_ID,
    CONF_CUTOFF_RELEASE_AFTER_LIGHT,
    VIRTUAL_GASVALVE,
    connected_devices,
    converters,
    elevator_line,
    is_converter_disabled,
    thermostat_waits,
)

_REDACT = {
    "host", "port", "wallpad_id", "id", "unique_id", "title", "name",
    "boiler_power", "boiler_heating", "boiler_dhw", "virtual_gasvalve_master", "virtual_gasvalve_cut_relay",
}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: KocomConfigEntry) -> dict[str, Any]:
    """Pair settings and bus counters by position, since legacy IDs can be addresses."""
    runtime = getattr(entry, "runtime_data", None)
    settings = []
    bus_stats = []
    for index, item in enumerate(converters(entry.data)):
        key = item.get(CONF_CONVERTER_ID)
        gateway = runtime.running.get(key) if runtime else None
        stats = runtime.stats.get(key) if runtime else None
        data = async_redact_data(item, _REDACT)
        ack, report, _ = thermostat_waits(data)
        kinds = connected_devices(data)
        settings.append({
            "index": index,
            "disabled": is_converter_disabled(data),
            "connected_devices": kinds,
            "elevator_line": elevator_line(data),
            "ack_wait": ack,
            "report_wait": report,
            "cutoff_release_after_light": data.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT) is True,
            "boiler_target_hold": data.get(CONF_BOILER_TARGET_HOLD) is True,
            "virtual_gasvalve_enabled": VIRTUAL_GASVALVE in kinds,
            "running": gateway is not None,
            "connected": gateway is not None and gateway.is_transport_available(),
            "known_device_count": sum(map(len, gateway.registry.by_platform.values())) if gateway else 0,
        })
        bus_stats.append({"index": index, **(asdict(stats) if stats else {})})
    return {
        "version": entry.version,
        "minor_version": entry.minor_version,
        "converters": settings,
        "bus_stats": bus_stats,
    }
