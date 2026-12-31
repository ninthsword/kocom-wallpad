"""Config flow for Kocom Wallpad."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, cast

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .boiler import DEFAULT_HEATING_STATE, boiler_sources
from .const import (
    ACK_WAIT_RANGE,
    CONF_ACK_WAIT,
    CONF_BOILER_DHW,
    CONF_BOILER_HEATING,
    CONF_BOILER_HEATING_STATE,
    CONF_BOILER_POWER,
    CONF_BOILER_TARGET_HOLD,
    CONF_CONNECTED_DEVICES,
    CONF_CUTOFF_RELEASE_AFTER_LIGHT,
    CONF_ELEVATOR_LINE,
    CONF_REPORT_WAIT,
    CONF_VIRTUAL_GASVALVE_CUT_ON,
    CONF_VIRTUAL_GASVALVE_CUT_RELAY,
    CONF_VIRTUAL_GASVALVE_MASTER,
    CONNECTED_DEVICE_KINDS,
    CONNECTED_DEVICE_OPTIONS,
    DEFAULT_TCP_PORT,
    DOMAIN,
    ELEVATOR_LINES,
    REPORT_WAIT_RANGE,
    VIRTUAL_GASVALVE,
    VIRTUAL_GASVALVE_FIELDS,
    connected_devices,
    elevator_line,
    normalize_connected_devices,
    thermostat_wait_value,
    thermostat_waits,
)
from .virtual_gasvalve import is_switch_entity

_CONNECTED_DEVICES_SELECTOR = SelectSelector(SelectSelectorConfig(
    options=list(CONNECTED_DEVICE_OPTIONS),
    multiple=True,
    mode=SelectSelectorMode.LIST,
    translation_key=CONF_CONNECTED_DEVICES,
))

_ELEVATOR_LINE_SELECTOR = SelectSelector(SelectSelectorConfig(
    options=list(ELEVATOR_LINES),
    translation_key=CONF_ELEVATOR_LINE,
))

_BOILER_FIELDS = (
    CONF_BOILER_TARGET_HOLD, CONF_BOILER_POWER, CONF_BOILER_HEATING,
    CONF_BOILER_HEATING_STATE, CONF_BOILER_DHW,
)
_BOILER_FORM = {
    vol.Optional(CONF_BOILER_TARGET_HOLD): bool,
    vol.Optional(CONF_BOILER_POWER): EntitySelector(EntitySelectorConfig(domain="sensor")),
    vol.Optional(CONF_BOILER_HEATING): EntitySelector(
        EntitySelectorConfig(domain=["binary_sensor", "sensor"])
    ),
    vol.Optional(CONF_BOILER_HEATING_STATE): str,
    vol.Optional(CONF_BOILER_DHW): EntitySelector(EntitySelectorConfig(domain="binary_sensor")),
}
_VIRTUAL_GASVALVE_FORM = {
    vol.Optional(CONF_VIRTUAL_GASVALVE_MASTER): EntitySelector(EntitySelectorConfig(domain="switch")),
    vol.Optional(CONF_VIRTUAL_GASVALVE_CUT_RELAY): EntitySelector(EntitySelectorConfig(domain="switch")),
}


def _virtual_gasvalve_settings(
    values: dict[str, Any], devices: list[str], errors: dict[str, str]
) -> dict[str, Any]:
    """Validate the virtual gas valve fields; return what to store (nothing when deselected)."""
    if VIRTUAL_GASVALVE not in devices:
        return {}
    if "gasvalve" in devices:
        errors[CONF_CONNECTED_DEVICES] = "virtual_gasvalve_with_gasvalve"
    master = values.get(CONF_VIRTUAL_GASVALVE_MASTER)
    cut_relay = values.get(CONF_VIRTUAL_GASVALVE_CUT_RELAY)
    cut_on = values.get(CONF_VIRTUAL_GASVALVE_CUT_ON, True)
    # An emptied picker (None or "") counts as missing.
    if not is_switch_entity(master):
        errors[CONF_VIRTUAL_GASVALVE_MASTER] = "virtual_gasvalve_switch_required"
    if not is_switch_entity(cut_relay):
        errors[CONF_VIRTUAL_GASVALVE_CUT_RELAY] = "virtual_gasvalve_switch_required"
    elif master == cut_relay:
        errors[CONF_VIRTUAL_GASVALVE_CUT_RELAY] = "virtual_gasvalve_same_switch"
    if type(cut_on) is not bool:
        errors[CONF_VIRTUAL_GASVALVE_CUT_ON] = "invalid_virtual_gasvalve_cut_on"
    return {
        CONF_VIRTUAL_GASVALVE_MASTER: master,
        CONF_VIRTUAL_GASVALVE_CUT_RELAY: cut_relay,
        CONF_VIRTUAL_GASVALVE_CUT_ON: cut_on,
    }


def _configured(hass: HomeAssistant, host: str) -> bool:
    return any(
        entry.data.get(CONF_HOST) == host
        or any(line.data.get(CONF_HOST) == host for line in entry.subentries.values())
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


def _line_devices(
    registry: dr.DeviceRegistry, source: ConfigEntry
) -> list[tuple[dr.DeviceEntry, set[tuple[str, str]]]]:
    """Pair each device of a separate entry with its identifiers below a line, parent first."""
    host: str = source.data[CONF_HOST]
    parent = (DOMAIN, host)
    return sorted((
        (device, {
            (domain, value if (domain, value) == parent or value.endswith(f":{host}") else f"{value}:{host}")
            for domain, value in device.identifiers
        })
        for device in dr.async_entries_for_config_entry(registry, source.entry_id)
    ), key=lambda item: parent not in item[1])


def _move_refusal(hass: HomeAssistant, source: ConfigEntry, entry: ConfigEntry) -> str | None:
    """Return the abort reason when the source cannot become a line of the entry now."""
    if (
        entry.state is not ConfigEntryState.LOADED
        or hass.config_entries.async_get_entry(source.entry_id) is not source
        or source.disabled_by is not None
        or source.subentries
        # Waiting for it instead could deadlock with a move in the other direction.
        or source.setup_lock.locked()
        or not source.state.recoverable
    ):
        return "move_failed"
    registry = dr.async_get(hass)
    # The line's setup registers its parent even when the source has no devices yet.
    wanted = {(DOMAIN, source.data[CONF_HOST])}.union(
        *(identifiers for _, identifiers in _line_devices(registry, source))
    )
    if any(
        wanted & device.identifiers
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
    ):
        return "move_collision"
    return None


async def _async_move_entry(
    hass: HomeAssistant, source: ConfigEntry, entry: ConfigEntry, name: str
) -> str:
    """Turn a separate converter entry into a line, keeping its registry rows; return the abort reason."""
    manager = hass.config_entries
    entities, registry = er.async_get(hass), dr.async_get(hass)
    # Waits for a reload under way, and holds back the one for the new line until all is moved.
    async with entry.setup_lock:
        if refusal := _move_refusal(hass, source, entry):
            return refusal
        was_active = source.state is not ConfigEntryState.NOT_LOADED
        if not await manager.async_unload(source.entry_id):
            return "move_failed"
        # Let a change that queued behind the unload take the lock, so that it is seen here.
        await asyncio.sleep(0)
        if refusal := _move_refusal(hass, source, entry):
            present = manager.async_get_entry(source.entry_id) is source
            if was_active and present and source.disabled_by is None:
                manager.async_schedule_reload(source.entry_id)
            return refusal
        # No await from here to the removal, so nothing sees a half-moved converter.
        host: str = source.data[CONF_HOST]
        line = ConfigSubentry(
            data=MappingProxyType(dict(source.data)), subentry_type="line", title=name, unique_id=host
        )
        manager.async_add_subentry(entry, line)
        # Entities go first: Home Assistant deletes those left behind by a moved device.
        for row in er.async_entries_for_config_entry(entities, source.entry_id):
            entities.async_update_entity(
                row.entity_id, config_entry_id=entry.entry_id, config_subentry_id=line.subentry_id
            )
        parent_id: str | None = None
        for device, identifiers in _line_devices(registry, source):
            registry.async_update_device(
                device.id,
                new_identifiers=identifiers,
                # Setup lists them again; until then they could clash with a device of the
                # receiving entry that Home Assistant split off a formerly shared one.
                new_connections=set(),
                new_config_entry_id=entry.entry_id,
                new_config_subentry_id=line.subentry_id,
                via_device_id=parent_id,
            )
            if (DOMAIN, host) in identifiers:
                parent_id = device.id
        await manager.async_remove(source.entry_id)
    return "moved"


class _ConverterForm:
    """Validate and suggest the same converter settings in both flows."""

    def __init__(self, hass: HomeAssistant, *, named: bool = False) -> None:
        self.hass = hass
        self.name_field = {vol.Required(CONF_NAME): str} if named else {}
        self.errors: dict[str, str] = {}
        self.suggestions: dict[str, Any] = {}
        self.updates: dict[str, Any] = {}
        self.malformed: set[str] = set()
        self.removed: set[str] = set()

    def _validate_name(self, values: dict[str, Any]) -> None:
        if self.name_field and not values.get(CONF_NAME, "").strip():
            self.errors[CONF_NAME] = "invalid_name"

    def _boiler_settings(
        self, values: dict[str, Any], errors: dict[str, str]
    ) -> dict[str, Any]:
        sources, boiler_errors = boiler_sources(values)
        errors.update(boiler_errors)
        if sources is None:
            return {CONF_BOILER_TARGET_HOLD: False}
        if sources.heating.startswith("sensor.") and not sources.accepts_heating_token(
            self.hass.states.get(sources.heating)
        ):
            errors[CONF_BOILER_HEATING_STATE] = "invalid_boiler_heating_state"
        return {
            CONF_BOILER_TARGET_HOLD: True,
            CONF_BOILER_POWER: sources.power,
            CONF_BOILER_HEATING: sources.heating,
            CONF_BOILER_HEATING_STATE: sources.heating_state,
            CONF_BOILER_DHW: sources.hot_water,
        }

    def initial(self, user_input: dict[str, Any] | None) -> Any:
        errors = self.errors
        if user_input is not None:
            self._validate_name(user_input)
            self.suggestions = user_input
            host: str = user_input[CONF_HOST]
            port: int | None = user_input[CONF_PORT]

            if not host.strip():
                errors[CONF_HOST] = "invalid_host"

            cutoff_release = user_input.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT, False)
            if type(cutoff_release) is not bool:
                errors[CONF_CUTOFF_RELEASE_AFTER_LIGHT] = "invalid_cutoff_release"
            devices = normalize_connected_devices(user_input.get(CONF_CONNECTED_DEVICES, list(CONNECTED_DEVICE_KINDS)))
            if not devices:
                errors[CONF_CONNECTED_DEVICES] = "no_connected_devices"

            if user_input.get(CONF_ELEVATOR_LINE, "auto") not in ELEVATOR_LINES:
                errors[CONF_ELEVATOR_LINE] = "invalid_elevator_line"

            # Preserve serial paths and existing host/unique ID spelling.
            if host.startswith("/"):
                port = None
            elif type(port) is not int or not 1 <= port <= 65535:
                errors[CONF_PORT] = "invalid_port"

            boiler = self._boiler_settings(user_input, errors)
            virtual = _virtual_gasvalve_settings(user_input, devices, errors)
            if not errors:
                self.updates = {
                    CONF_HOST: host,
                    CONF_PORT: port,
                    CONF_CONNECTED_DEVICES: devices,
                    CONF_CUTOFF_RELEASE_AFTER_LIGHT: cutoff_release,
                    **({CONF_ELEVATOR_LINE: user_input[CONF_ELEVATOR_LINE]} if CONF_ELEVATOR_LINE in user_input else {}),
                    **(boiler if CONF_BOILER_TARGET_HOLD in user_input else {}),
                    **virtual,
                }

        # Core 2026.11 types forms with probatio.Schema; voluptuous stays valid at runtime.
        return cast(Any, vol.Schema({
            **self.name_field,
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_PORT, default=DEFAULT_TCP_PORT): int,
            vol.Required(CONF_CONNECTED_DEVICES, default=list(CONNECTED_DEVICE_KINDS)): _CONNECTED_DEVICES_SELECTOR,
            vol.Required(CONF_CUTOFF_RELEASE_AFTER_LIGHT, default=False): bool,
            vol.Optional(CONF_ELEVATOR_LINE, default="auto"): _ELEVATOR_LINE_SELECTOR,
            **_BOILER_FORM,
            **_VIRTUAL_GASVALVE_FORM,
            vol.Optional(CONF_VIRTUAL_GASVALVE_CUT_ON, default=True): bool,
        }))

    def reconfigure(
        self, data: Mapping[str, Any], user_input: dict[str, Any] | None
    ) -> Any:
        stored = data.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT)
        ack_wait, report_wait, malformed = thermostat_waits(data)
        if CONF_CUTOFF_RELEASE_AFTER_LIGHT in data and type(stored) is not bool:
            malformed.add(CONF_CUTOFF_RELEASE_AFTER_LIGHT)
        selected = connected_devices(data)
        stored_devices = data.get(CONF_CONNECTED_DEVICES)
        if CONF_CONNECTED_DEVICES in data and (
            not isinstance(stored_devices, list) or stored_devices != selected
        ):
            malformed.add(CONF_CONNECTED_DEVICES)
        current = {
            CONF_CONNECTED_DEVICES: selected,
            CONF_CUTOFF_RELEASE_AFTER_LIGHT: stored is True,
            CONF_ACK_WAIT: ack_wait,
            CONF_REPORT_WAIT: report_wait,
        }
        boiler_current = {key: data[key] for key in _BOILER_FIELDS if key in data}
        sources, boiler_errors = boiler_sources(boiler_current)
        malformed.update(boiler_errors)
        current_boiler_enabled = sources is not None
        boiler_suggestions = {
            key: value for key, value in boiler_current.items()
            if key not in boiler_errors and isinstance(value, str)
        }
        stored_virtual = {key: data[key] for key in VIRTUAL_GASVALVE_FIELDS if key in data}
        stored_cut_on = stored_virtual.get(CONF_VIRTUAL_GASVALVE_CUT_ON)
        if CONF_VIRTUAL_GASVALVE_CUT_ON in stored_virtual and type(stored_cut_on) is not bool:
            malformed.add(CONF_VIRTUAL_GASVALVE_CUT_ON)
        # A picker absent from a submission keeps its stored switch (partial edit).
        virtual_suggestions: dict[str, Any] = {
            key: value for key, value in stored_virtual.items()
            if key != CONF_VIRTUAL_GASVALVE_CUT_ON and is_switch_entity(value)
        }
        virtual_suggestions[CONF_VIRTUAL_GASVALVE_CUT_ON] = (
            stored_cut_on if type(stored_cut_on) is bool else True
        )
        line = elevator_line(data)
        values = {
            CONF_ELEVATOR_LINE: line,
            **current, **boiler_suggestions, **virtual_suggestions,
            CONF_BOILER_TARGET_HOLD: current_boiler_enabled,
        }
        values.setdefault(CONF_BOILER_HEATING_STATE, DEFAULT_HEATING_STATE)
        if user_input is not None:
            if user_input.get(CONF_BOILER_TARGET_HOLD) is True:
                # Empty entity selectors are omitted by the frontend.
                values.update({key: None for key in (
                    CONF_BOILER_POWER, CONF_BOILER_HEATING, CONF_BOILER_DHW,
                )})
            if CONF_CONNECTED_DEVICES in user_input and CONF_VIRTUAL_GASVALVE_CUT_ON in user_input:
                # A full form omits a cleared entity picker, so it starts from no switch.
                values.update({CONF_VIRTUAL_GASVALVE_MASTER: None, CONF_VIRTUAL_GASVALVE_CUT_RELAY: None})
            values.update(user_input)
        self.malformed = malformed
        self.suggestions = suggestions = values.copy()
        if CONF_VIRTUAL_GASVALVE_CUT_ON in malformed:
            suggestions[CONF_VIRTUAL_GASVALVE_CUT_ON] = True
            if user_input is not None and CONF_VIRTUAL_GASVALVE_CUT_ON not in user_input:
                values[CONF_VIRTUAL_GASVALVE_CUT_ON] = stored_cut_on
        errors = self.errors
        if user_input is not None:
            self._validate_name(user_input)
            if values[CONF_ELEVATOR_LINE] not in ELEVATOR_LINES:
                errors[CONF_ELEVATOR_LINE] = "invalid_elevator_line"
            devices = normalize_connected_devices(values[CONF_CONNECTED_DEVICES])
            cutoff_release = values[CONF_CUTOFF_RELEASE_AFTER_LIGHT]
            ack = thermostat_wait_value(values[CONF_ACK_WAIT], ACK_WAIT_RANGE)
            report = thermostat_wait_value(values[CONF_REPORT_WAIT], REPORT_WAIT_RANGE)
            if not devices:
                errors[CONF_CONNECTED_DEVICES] = "no_connected_devices"
            if type(cutoff_release) is not bool:
                errors[CONF_CUTOFF_RELEASE_AFTER_LIGHT] = "invalid_cutoff_release"
            if ack is None:
                errors[CONF_ACK_WAIT] = "invalid_ack_wait"
            if report is None:
                errors[CONF_REPORT_WAIT] = "invalid_report_wait"
            elif ack is not None and report < ack:
                errors[CONF_REPORT_WAIT] = "report_wait_shorter_than_ack_wait"
            boiler = self._boiler_settings(values, errors)
            virtual = _virtual_gasvalve_settings(values, devices, errors)
            if not errors:
                # Native equality treats a numeric polarity as equal to a boolean one.
                virtual_changed = virtual != stored_virtual or CONF_VIRTUAL_GASVALVE_CUT_ON in malformed
                boiler_changed = any(
                    boiler_current.get(key, False if key == CONF_BOILER_TARGET_HOLD else None) != value
                    for key, value in boiler.items()
                )
                updates: dict[str, Any] = {
                    CONF_CONNECTED_DEVICES: devices,
                    CONF_CUTOFF_RELEASE_AFTER_LIGHT: cutoff_release,
                    CONF_ACK_WAIT: ack,
                    CONF_REPORT_WAIT: report,
                }
                if not malformed and not boiler_changed and not virtual_changed and updates == current:
                    updates.clear()
                elif devices == selected and CONF_CONNECTED_DEVICES not in malformed:
                    updates.pop(CONF_CONNECTED_DEVICES)
                if values[CONF_ELEVATOR_LINE] != data.get(CONF_ELEVATOR_LINE, "auto"):
                    updates[CONF_ELEVATOR_LINE] = values[CONF_ELEVATOR_LINE]
                if boiler_changed or boiler_errors:
                    updates.update(boiler)
                if virtual_changed:
                    updates.update(virtual)
                self.removed = set(stored_virtual) - set(virtual)
                self.updates = updates
        return cast(Any, vol.Schema({
            **self.name_field,
            vol.Optional(CONF_CONNECTED_DEVICES): _CONNECTED_DEVICES_SELECTOR,
            vol.Optional(CONF_CUTOFF_RELEASE_AFTER_LIGHT): bool,
            vol.Optional(CONF_ACK_WAIT): NumberSelector(NumberSelectorConfig(
                mode=NumberSelectorMode.BOX, step=0.1, unit_of_measurement="s",
            )),
            vol.Optional(CONF_REPORT_WAIT): NumberSelector(NumberSelectorConfig(
                mode=NumberSelectorMode.BOX, step=0.5, unit_of_measurement="s",
            )),
            vol.Optional(CONF_ELEVATOR_LINE): _ELEVATOR_LINE_SELECTOR,
            **_BOILER_FORM,
            **_VIRTUAL_GASVALVE_FORM,
            vol.Optional(CONF_VIRTUAL_GASVALVE_CUT_ON): bool,
        }))


class KocomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Config flow for Kocom Wallpad."""

    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {"line": LineFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        form = _ConverterForm(self.hass)
        schema = form.initial(user_input)
        if form.updates:
            host = form.updates[CONF_HOST]
            await self.async_set_unique_id(host)
            self._abort_if_unique_id_configured()
            if _configured(self.hass, host):
                return self.async_abort(reason="already_configured")
            return self.async_create_entry(title=host, data=form.updates)
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="user", data_schema=schema, errors=form.errors)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        form = _ConverterForm(self.hass)
        schema = form.reconfigure(entry.data, user_input)
        if user_input is not None and not form.errors:
            updates, malformed, data = form.updates, form.malformed, entry.data
            if not updates:
                return self.async_abort(reason="reconfigure_successful")
            if removed := form.removed:
                # Deselection removes the stored keys, which a merge cannot do.
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **{key: value for key, value in data.items()
                           if key not in malformed and key not in removed},
                        **updates,
                    },
                    reload_even_if_entry_is_unchanged=False,
                )
            # Native equality treats numeric 0/1 as booleans. Remove
            # malformed equivalents if the native merge would skip the write.
            if malformed and all(data.get(key) == value for key, value in updates.items()):
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={key: value for key, value in data.items() if key not in malformed},
                )
            return self.async_update_reload_and_abort(
                entry,
                data_updates=updates,
                reload_even_if_entry_is_unchanged=False,
            )
        schema = self.add_suggested_values_to_schema(schema, form.suggestions)
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=form.errors)


class LineFlow(ConfigSubentryFlow):
    """Add, move in or edit one named converter."""

    _offered = False

    def _separate_entries(self) -> list[ConfigEntry]:
        """Return the other entries that can become a line of this one."""
        return [
            entry for entry in self.hass.config_entries.async_entries(
                DOMAIN, include_ignore=False, include_disabled=False
            )
            if entry.entry_id != self._entry_id and not entry.subentries
        ]

    async def async_step_source(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        self._offered = True
        return self.async_show_menu(step_id="source", menu_options=["user", "move"])

    async def async_step_move(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_NAME].strip():
                # Either entry may have been removed while the form was open.
                source = self.hass.config_entries.async_get_entry(user_input["entry"])
                target = self.hass.config_entries.async_get_entry(self._entry_id)
                if source is None or target is None:
                    return self.async_abort(reason="move_failed")
                return self.async_abort(
                    reason=await _async_move_entry(self.hass, source, target, user_input[CONF_NAME])
                )
            errors[CONF_NAME] = "invalid_name"
        schema = cast(Any, vol.Schema({
            vol.Required(CONF_NAME): str,
            vol.Required("entry"): SelectSelector(SelectSelectorConfig(options=[
                SelectOptionDict(value=entry.entry_id, label=(
                    entry.title if entry.title == entry.data[CONF_HOST]
                    else f"{entry.title} ({entry.data[CONF_HOST]})"
                )) for entry in self._separate_entries()
            ])),
        }))
        return self.async_show_form(
            step_id="move",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None and not self._offered and self._separate_entries():
            return await self.async_step_source()
        form = _ConverterForm(self.hass, named=True)
        schema = form.initial(user_input)
        if user_input is not None:
            if form.updates:
                host = form.updates[CONF_HOST]
                if _configured(self.hass, host):
                    return self.async_abort(reason="already_configured")
                return self.async_create_entry(
                    title=user_input[CONF_NAME], unique_id=host, data=form.updates
                )
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="user", data_schema=schema, errors=form.errors)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        line = self._get_reconfigure_subentry()
        form = _ConverterForm(self.hass, named=True)
        schema = form.reconfigure(line.data, user_input)
        if user_input is not None and not form.errors:
            title = user_input[CONF_NAME]
            if title != line.title or form.updates:
                data = {key: value for key, value in line.data.items() if key not in form.removed}
                self.hass.config_entries.async_update_subentry(
                    entry, line, title=title, data={**data, **form.updates}
                )
            return self.async_abort(reason="reconfigure_successful")
        form.suggestions.setdefault(CONF_NAME, line.title)
        schema = self.add_suggested_values_to_schema(schema, form.suggestions)
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=form.errors)
