"""Group a wallpad's entities by function, whichever converter carries them."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_CONVERTER_ID,
    CONF_WALLPAD_ID,
    DEVICE_KIND_BY_TYPE,
    DOMAIN,
    LOGGER,
    VIRTUAL_GASVALVE,
    DeviceType,
    connected_devices,
    converters,
    elevator_line,
    is_converter_disabled,
    with_converters,
)

ENTRY_TITLE = "코콤 월패드"
FUNCTIONS = {
    DeviceType.LIGHT: ("KOCOM LIGHT", "조명"),
    DeviceType.DIMMINGLIGHT: ("KOCOM LIGHT", "조명"),
    DeviceType.LIGHTCUTOFF: ("KOCOM LIGHTCUTOFF", "일괄소등"),
    DeviceType.OUTLET: ("KOCOM OUTLET", "콘센트"),
    DeviceType.THERMOSTAT: ("KOCOM THERMOSTAT", "난방"),
    DeviceType.AIRCONDITIONER: ("KOCOM AIRCONDITIONER", "에어컨"),
    DeviceType.VENTILATION: ("KOCOM VENTILATION", "환기"),
    DeviceType.GASVALVE: ("KOCOM GASVALVE", "가스밸브"),
    DeviceType.ELEVATOR: ("KOCOM ELEVATOR", "엘리베이터"),
    DeviceType.MOTION: ("KOCOM MOTION", "움직임 감지기"),
    DeviceType.AIRQUALITY: ("KOCOM AIRQUALITY", "공기질"),
}

_FUNCTION_IDENTIFIERS = frozenset(identifier for identifier, _ in FUNCTIONS.values())


def wallpad_id(entry: ConfigEntry) -> str:
    """Return the lasting text that scopes the unique ids of the wallpad's devices."""
    return entry.data[CONF_WALLPAD_ID]


def wallpad_device_identifier(entry: ConfigEntry) -> str:
    """Keep the parent distinct from function devices even for a legacy host id."""
    wid = wallpad_id(entry)
    return f"wallpad:{wid}" if wid in _FUNCTION_IDENTIFIERS else wid


def row_converter(row: er.RegistryEntry) -> str | None:
    """Return the id of the converter that last carried the row's device."""
    return row.options.get(DOMAIN, {}).get("converter")


def row_device_type(row: er.RegistryEntry) -> DeviceType | None:
    """Return the device type of an entity row, or None for a converter's own sensors."""
    try:
        device_type = DeviceType(int(row.unique_id.partition("-")[0]))
    except ValueError:
        return None
    return device_type if device_type in FUNCTIONS else None


def is_provided(row: er.RegistryEntry, entry: ConfigEntry) -> bool:
    """Return whether the row is its bus device's one entity, not a second one a conversion left."""
    return row_device_type(row) is not None and row.unique_id.partition(":")[2] == wallpad_id(entry)


@callback
def device_row(hass: HomeAssistant, entry: ConfigEntry, domain: str, device: str) -> er.RegistryEntry | None:
    """Return the entity row of a bus device, also a disabled one."""
    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id(domain, DOMAIN, f"{device}:{wallpad_id(entry)}")
    return entities.async_get(entity_id) if entity_id else None


def _converter_of(row: er.RegistryEntry, entry: ConfigEntry) -> str | None:
    """Return the converter whose deletion takes the row along."""
    if is_provided(row, entry):
        return row_converter(row)
    kind, _, converter = row.unique_id.partition(":")
    return converter if kind in ("connectivity", VIRTUAL_GASVALVE) else None


@callback
def async_store_converter(hass: HomeAssistant, row: er.RegistryEntry, converter_id: str) -> None:
    """Remember in the row which converter carries its device."""
    if row_converter(row) != converter_id:
        er.async_get(hass).async_update_entity_options(row.entity_id, DOMAIN, {"converter": converter_id})


def _rows(hass: HomeAssistant, entry: ConfigEntry) -> list[er.RegistryEntry]:
    return er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


def _device_of(devices: dr.DeviceRegistry, device_id: str | None) -> dr.DeviceEntry | None:
    return cast("dr.DeviceEntry | None", devices.async_get(device_id)) if device_id else None


def _identifiers(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Map the identifiers of the entry's devices to their ids."""
    return {
        value: device.id for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        for domain, value in device.identifiers if domain == DOMAIN
    }


@callback
def async_wallpad_device(hass: HomeAssistant, entry: ConfigEntry) -> dr.DeviceEntry:
    """Create or return the device that stands for the wallpad itself."""
    identifier = wallpad_device_identifier(entry)
    parent = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, identifier)},
        manufacturer="KOCOM",
        model="Kocom Wallpad",
        name=ENTRY_TITLE,
    )
    if identifier != wallpad_id(entry) and entry.minor_version >= 2:
        # Earlier conversions could leave the parent and function sharing a device.
        _async_group_by_function(hass, entry, parent)
    return parent


def _function_device(
    hass: HomeAssistant, entry: ConfigEntry, device_type: DeviceType, parent: dr.DeviceEntry,
    former: dr.DeviceEntry | None,
) -> dr.DeviceEntry:
    """Return a function's device; a missing one is created with the former device's area."""
    identifier, name = FUNCTIONS[device_type]
    devices = dr.async_get(hass)
    is_new = identifier not in _identifiers(hass, entry)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, identifier)},
        manufacturer="KOCOM Co., Ltd",
        model="Smart Wallpad",
        name=name,
    )
    if device.via_device_id is None:
        # Set together, so that the next start sees and completes a device that an error left without them.
        changes: dict[str, Any] = {"via_device_id": parent.id}
        if former is not None and former.area_id and (is_new or device.area_id is None):
            changes["area_id"] = former.area_id
        return devices.async_update_device(device.id, **changes) or device
    return device


@callback
def _async_join(
    hass: HomeAssistant, row: er.RegistryEntry, device: dr.DeviceEntry, former: dr.DeviceEntry | None,
    **changes: Any,
) -> None:
    """Put a row on another device; it keeps the area it took from its former one, and its disabled state."""
    # Home Assistant gives no area of its own to an entity without a name.
    named = row.name if row.name is not None else row.original_name
    if named and row.area_id is None and former is not None and former.area_id not in (None, device.area_id):
        changes["area_id"] = former.area_id
    if row.disabled_by is er.RegistryEntryDisabler.DEVICE and row.device_id != device.id:
        # Home Assistant would enable it on a device that is not disabled.
        changes["disabled_by"] = er.RegistryEntryDisabler.USER
    er.async_get(hass).async_update_entity(row.entity_id, device_id=device.id, **changes)


@callback
def async_remove_empty_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the devices, except the wallpad's own, that have no entity of the entry."""
    devices = dr.async_get(hass)
    used = {row.device_id for row in _rows(hass, entry)}
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        if device.id not in used and (DOMAIN, wallpad_device_identifier(entry)) not in device.identifiers:
            devices.async_remove_device(device.id)


@callback
def _async_group_by_function(hass: HomeAssistant, entry: ConfigEntry, parent: dr.DeviceEntry) -> None:
    """Give each function its own device; a former group stays the device of its first function."""
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        if device.config_subentry_id is not None:
            continue
        rows: dict[str, list[tuple[DeviceType, er.RegistryEntry]]] = defaultdict(list)
        for row in er.async_entries_for_device(entities, device.id, include_disabled_entities=True):
            if row.config_entry_id != entry.entry_id:
                continue
            if row.unique_id.startswith("connectivity:") and device.id != parent.id:
                _async_join(hass, row, parent, device)
            elif kind := row_device_type(row):
                rows[FUNCTIONS[kind][0]].append((kind, row))
        own = next((identifier for identifier, _ in FUNCTIONS.values() if identifier in rows), None)
        if own is None:
            continue
        if device.id == parent.id or _identifiers(hass, entry).get(own, device.id) != device.id:
            own = None
        else:
            devices.async_update_device(
                device.id, new_identifiers={(DOMAIN, own)}, new_connections=set(),
                name=FUNCTIONS[rows[own][0][0]][1], via_device_id=parent.id,
            )
        for identifier, items in rows.items():
            if identifier != own:
                target = _function_device(hass, entry, items[0][0], parent, device)
                for _, row in items:
                    _async_join(hass, row, target, device)


@callback
def _async_absorb_lines(hass: HomeAssistant, entry: ConfigEntry, parent: dr.DeviceEntry) -> None:
    """Turn version 2.7 lines into converters of the entry; their rows become the wallpad's."""
    devices, entities = dr.async_get(hass), er.async_get(hass)
    lines = [line for line in entry.subentries.values() if line.subentry_type == "line"]
    for line in lines:
        for row in _rows(hass, entry):
            if row.config_subentry_id != line.subentry_id:
                continue
            async_store_converter(hass, row, line.data[CONF_HOST])
            if row.unique_id.startswith(f"{VIRTUAL_GASVALVE}:"):
                entities.async_update_entity(row.entity_id, config_subentry_id=None)
                continue
            former = _device_of(devices, row.device_id)
            if (kind := row_device_type(row)) is None:
                _async_join(hass, row, parent, former, config_subentry_id=None)
                continue
            changes: dict[str, Any] = {}
            if kept := device_row(hass, entry, row.domain, row.unique_id.partition(":")[0]):
                # Nothing provides the second row any more; the user decides about removing it.
                LOGGER.warning(
                    "같은 장치의 엔티티가 둘입니다. 앞으로 %s만 갱신하고 %s은(는) 사용할 수 없음으로 남깁니다. "
                    "이 엔티티를 쓰던 자동화를 고치세요. 가스밸브 가상 단말기의 스위치로 선택했다면 "
                    "코콤 월패드 재구성의 변환기 설정에서 스위치를 다시 선택하세요",
                    kept.entity_id, row.entity_id,
                )
            else:
                changes["new_unique_id"] = f"{row.unique_id.partition(':')[0]}:{wallpad_id(entry)}"
            target = _function_device(hass, entry, kind, parent, former)
            _async_join(hass, row, target, former, config_subentry_id=None, **changes)
        # A virtual gas valve keeps its own device. Its row went first: Home Assistant deletes those left behind.
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
            if device.config_subentry_id == line.subentry_id and er.async_entries_for_device(
                entities, device.id, include_disabled_entities=True
            ) and any(value.startswith(f"{VIRTUAL_GASVALVE}:") for _, value in device.identifiers):
                devices.async_update_device(device.id, new_config_subentry_id=None, via_device_id=parent.id)
    known = {item[CONF_CONVERTER_ID] for item in converters(entry.data)}
    settings = [*converters(entry.data), *(
        {CONF_NAME: line.title, **line.data, CONF_CONVERTER_ID: line.data[CONF_HOST]} for line in lines
        # A conversion that an error ended may have stored it already.
        if line.data[CONF_HOST] not in known
    )]
    hass.config_entries.async_update_entry(entry, data=with_converters(entry.data, settings))
    for line in lines:
        hass.config_entries.async_remove_subentry(entry, line.subentry_id)


@callback
def _async_rename(hass: HomeAssistant, entry: ConfigEntry, names: Mapping[str, str]) -> None:
    """Shorten the default names, also of rows that nothing provides at present."""
    for row in _rows(hass, entry):
        # Version 2.7 stored the virtual gas valve's row without a name and a translation key.
        key = VIRTUAL_GASVALVE if row.unique_id.startswith(f"{VIRTUAL_GASVALVE}:") else row.translation_key
        name = names.get(f"component.{DOMAIN}.entity.{row.domain}.{key}.name")
        if name is None or row.unique_id.startswith("connectivity:"):
            continue
        if row_device_type(row) is not None:
            name = name.replace("{id}", row.unique_id.split("-")[1].replace("_", "-"))
        er.async_get(hass).async_update_entity(row.entity_id, original_name=name)
    devices = dr.async_get(hass)
    for value, device_id in _identifiers(hass, entry).items():
        if value.startswith(f"{VIRTUAL_GASVALVE}:"):
            devices.async_update_device(device_id, name=FUNCTIONS[DeviceType.GASVALVE][1])


@callback
def async_migrate_registry(hass: HomeAssistant, entry: ConfigEntry, names: Mapping[str, str]) -> None:
    """Move an entry of version 1.1 to one wallpad grouped by function.

    Every step looks for what is still in the old form, so a conversion that an error ended goes on
    at the next start.
    """
    host: str = entry.data[CONF_HOST]
    if CONF_WALLPAD_ID not in entry.data:
        # The first address is in every unique id already, so it becomes the lasting id.
        hass.config_entries.async_update_entry(
            entry, data={CONF_WALLPAD_ID: host, CONF_CONVERTER_ID: host, **entry.data}
        )
    for row in _rows(hass, entry):
        if row.config_subentry_id is None and row_converter(row) is None:
            async_store_converter(hass, row, host)
    parent = async_wallpad_device(hass, entry)
    _async_group_by_function(hass, entry, parent)
    _async_absorb_lines(hass, entry, parent)
    _async_rename(hass, entry, names)
    async_remove_empty_devices(hass, entry)
    titles = {other.title for other in hass.config_entries.async_entries(DOMAIN)}
    changes: dict[str, Any] = {"minor_version": 2}
    if entry.title == host and ENTRY_TITLE not in titles:
        changes["title"] = ENTRY_TITLE
    hass.config_entries.async_update_entry(entry, **changes)


@callback
def async_conflicting_rows(hass: HomeAssistant, source: ConfigEntry, entry: ConfigEntry) -> bool:
    """Return whether both entries already hold an entity for the same device."""
    held, wanted = (
        {(row.domain, row.unique_id.partition(":")[0]) for row in _rows(hass, item) if row_device_type(row)}
        for item in (entry, source)
    )
    return not held.isdisjoint(wanted)


@callback
def async_take_rows(hass: HomeAssistant, source: ConfigEntry, entry: ConfigEntry) -> None:
    """Move every device and entity of an unloaded entry to another wallpad entry."""
    devices = dr.async_get(hass)
    source_parent, parent = async_wallpad_device(hass, source), async_wallpad_device(hass, entry)
    own = _identifiers(hass, entry)
    targets = {source_parent.id: parent.id}
    for value, device_id in _identifiers(hass, source).items():
        targets.setdefault(device_id, own.get(value, device_id))
    # Entities go first: Home Assistant deletes those left behind by a moved device.
    for row in _rows(hass, source):
        changes: dict[str, Any] = {}
        if is_provided(row, source):
            changes["new_unique_id"] = f"{row.unique_id.partition(':')[0]}:{wallpad_id(entry)}"
            if row_converter(row) is None:
                async_store_converter(hass, row, source.data[CONF_CONVERTER_ID])
        former = _device_of(devices, row.device_id)
        target = _device_of(devices, targets.get(row.device_id or "")) or parent
        _async_join(
            hass, row, target, former, config_entry_id=entry.entry_id, config_subentry_id=None, **changes
        )
    for device_id, target_id in targets.items():
        if device_id == target_id:
            devices.async_update_device(
                device_id, new_config_entry_id=entry.entry_id, new_config_subentry_id=None,
                new_connections=set(), via_device_id=parent.id,
            )


@callback
def async_assign_rows(
    hass: HomeAssistant, entry: ConfigEntry, disabled_devices: set[str] | None = None
) -> dict[str, str | None]:
    """Give a row whose converter does not select its kind any more to the first that does.

    Return the converter that carries each device with a row, None where nothing does.
    """
    carriers: dict[str, str | None] = {}
    settings = converters(entry.data)
    enabled = [item for item in settings if not is_converter_disabled(item)]
    disabled_ids = {item[CONF_CONVERTER_ID] for item in settings if is_converter_disabled(item)}
    known = {item[CONF_CONVERTER_ID] for item in settings}
    for row in _rows(hass, entry):
        if not is_provided(row, entry):
            continue
        converter = row_converter(row)
        device = row.unique_id.partition(":")[0]
        if converter in disabled_ids:
            carriers[device] = None
            if disabled_devices is not None:
                disabled_devices.add(device)
            continue
        kind = cast(DeviceType, row_device_type(row))
        selecting = [item for item in enabled if DEVICE_KIND_BY_TYPE[kind] in connected_devices(item)]
        # The row of a deleted converter goes with it, unless another one reports the device first. One of a kind
        # that nothing selects stays as it is, neither restored nor written, until a converter selects it again.
        if not selecting or (converter is not None and converter not in known):
            carriers[device] = None
            continue
        if converter not in {item[CONF_CONVERTER_ID] for item in selecting}:
            if kind is DeviceType.ELEVATOR:
                # Only a converter with a fixed call form can call an elevator that never reported.
                selecting.sort(key=lambda item: elevator_line(item) == "auto")
            converter = selecting[0][CONF_CONVERTER_ID]
            async_store_converter(hass, row, cast(str, converter))
        carriers[device] = converter
    return carriers


@callback
def async_remove_deleted_converters(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    """Remove the entities of converters that the entry no longer has, and the devices this leaves empty.

    Return the bus devices that lost their entity.
    """
    removed: list[str] = []
    known = {item[CONF_CONVERTER_ID] for item in converters(entry.data)}
    for row in _rows(hass, entry):
        converter = _converter_of(row, entry)
        if converter is not None and converter not in known:
            er.async_get(hass).async_remove(row.entity_id)
            if is_provided(row, entry):
                removed.append(row.unique_id.partition(":")[0])
    async_remove_empty_devices(hass, entry)
    return removed
