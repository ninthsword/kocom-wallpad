"""Config flow for Kocom Wallpad."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any, cast
from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    UnknownEntry,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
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
from homeassistant.helpers.translation import async_get_translations

from . import (
    async_delete_converter,
    async_disable_converter,
    has_other_enabled,
    is_address_configured,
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
    CONF_CONVERTER_ID,
    CONF_CUTOFF_RELEASE_AFTER_LIGHT,
    CONF_DISABLED,
    CONF_ELEVATOR_LINE,
    CONF_REPORT_WAIT,
    CONF_VIRTUAL_GASVALVE_CUT_ON,
    CONF_VIRTUAL_GASVALVE_CUT_RELAY,
    CONF_VIRTUAL_GASVALVE_MASTER,
    CONF_WALLPAD_ID,
    CONNECTED_DEVICE_KINDS,
    CONNECTED_DEVICE_OPTIONS,
    DEFAULT_TCP_PORT,
    DOMAIN,
    ELEVATOR_LINES,
    REPORT_WAIT_RANGE,
    VIRTUAL_GASVALVE,
    VIRTUAL_GASVALVE_FIELDS,
    connected_devices,
    converter_name,
    converters,
    elevator_line,
    is_converter_disabled,
    normalize_connected_devices,
    thermostat_wait_value,
    thermostat_waits,
    with_converters,
)
from .functions import (
    ENTRY_TITLE,
    async_conflicting_rows,
    async_take_rows,
)
from .virtual_gasvalve import is_switch_entity

_CONNECTED_DEVICES_SELECTOR = SelectSelector(SelectSelectorConfig(
    options=list(CONNECTED_DEVICE_OPTIONS),
    multiple=True,
    mode=SelectSelectorMode.LIST,
    translation_key=CONF_CONNECTED_DEVICES,
))

_REMOVE = "remove_converter"
# Keeps a converter apart from the actions in the list; an id can be any text.
_CHOSEN = "converter:"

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


def _merge_refusal(
    hass: HomeAssistant, source: ConfigEntry, entry: ConfigEntry, chosen: Mapping[str, Any]
) -> str | None:
    """Return the abort reason when the source's converters cannot join the entry now."""
    if (
        entry.state is not ConfigEntryState.LOADED
        or hass.config_entries.async_get_entry(source.entry_id) is not source
        or source.disabled_by is not None
        # Waiting for it instead could deadlock with a merge in the other direction.
        or source.setup_lock.locked()
        or not source.state.recoverable
        or source.version < 2
        # The user chose what the source held when the form was sent.
        or source.data != chosen
    ):
        return "merge_failed"
    return "merge_conflict" if async_conflicting_rows(hass, source, entry) else None


async def _async_merge_entry(
    hass: HomeAssistant, source: ConfigEntry, entry: ConfigEntry, name: str
) -> str:
    """Bring a separate entry's converters and registry rows into this one; return the abort reason."""
    manager = hass.config_entries
    chosen = source.data
    await async_get_translations(hass, hass.config.language, "device", {DOMAIN})
    # Waits for a reload under way, and holds back the one below until all is moved.
    async with entry.setup_lock:
        if refusal := _merge_refusal(hass, source, entry, chosen):
            return refusal
        was_active = source.state is not ConfigEntryState.NOT_LOADED
        if not await manager.async_unload(source.entry_id):
            return "merge_failed"
        # Let a change that queued behind the unload take the lock, so that it is seen here.
        await asyncio.sleep(0)
        if refusal := _merge_refusal(hass, source, entry, chosen):
            present = manager.async_get_entry(source.entry_id) is source
            if was_active and present and source.disabled_by is None:
                manager.async_schedule_reload(source.entry_id)
            return refusal
        # No await from here to the removal, so nothing sees a half-moved converter.
        first, *others = converters(source.data)
        manager.async_update_entry(entry, data=with_converters(entry.data, [
            *converters(entry.data), {**first, CONF_NAME: name}, *others,
        ]))
        async_take_rows(hass, source, entry)
        await manager.async_remove(source.entry_id)
    manager.async_schedule_reload(entry.entry_id)
    return "merged"


def _is_full_form(values: Mapping[str, Any]) -> bool:
    """Return whether the whole form was sent; the frontend leaves emptied fields out of it."""
    return CONF_CONNECTED_DEVICES in values and CONF_VIRTUAL_GASVALVE_CUT_ON in values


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

    def validate_address(self, host: str, port: int | None) -> None:
        if not host.strip():
            self.errors[CONF_HOST] = "invalid_host"
        # A serial path has no port.
        if not host.startswith("/") and (type(port) is not int or not 1 <= port <= 65535):
            self.errors[CONF_PORT] = "invalid_port"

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
        if CONF_DISABLED in data and type(data[CONF_DISABLED]) is not bool:
            malformed.add(CONF_DISABLED)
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
            if _is_full_form(user_input):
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

    VERSION = 2
    MINOR_VERSION = 1

    _converter: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        form = _ConverterForm(self.hass)
        schema = form.initial(user_input)
        if form.updates:
            host = form.updates[CONF_HOST]
            titles = await async_get_translations(self.hass, self.hass.config.language, "title", {DOMAIN})
            title = titles.get(f"component.{DOMAIN}.title", ENTRY_TITLE)
            wid = uuid4().hex
            await self.async_set_unique_id(wid)
            if is_address_configured(self.hass, host) or any(
                flow["flow_id"] != self.flow_id and flow.get("context", {}).get("kocom_host") == host
                for flow in self.hass.config_entries.flow.async_progress_by_handler(DOMAIN)
            ):
                return self.async_abort(reason="already_configured")
            cast(dict[str, Any], self.context)["kocom_host"] = host
            return self.async_create_entry(title=title, data={
                CONF_WALLPAD_ID: wid, CONF_CONVERTER_ID: uuid4().hex, **form.updates,
            })
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="user", data_schema=schema, errors=form.errors)

    def _entry(self) -> ConfigEntry | None:
        """Return the entry being reconfigured, None when it was removed meanwhile."""
        try:
            return self._get_reconfigure_entry()
        except UnknownEntry:
            return None

    def _separate_entries(self, entry_id: str) -> dict[str, ConfigEntry]:
        """Return the other entries whose converters can join this one."""
        return {
            entry.entry_id: entry for entry in self.hass.config_entries.async_entries(
                DOMAIN, include_ignore=False, include_disabled=False
            )
            if entry.entry_id != entry_id
        }

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a converter to edit, or how to bring in another one."""
        if (entry := self._entry()) is None:
            return self.async_abort(reason="entry_gone")
        if entry.version < 2:
            return self.async_abort(reason="not_converted")
        settings = converters(entry.data)
        if user_input is not None:
            choice = user_input["converter"]
            if choice == "add":
                return await self.async_step_add()
            if choice == "merge":
                return await self.async_step_merge()
            self._converter = choice.removeprefix(_CHOSEN)
            return await self.async_step_converter()
        language = self.hass.config.language
        korean = language.startswith("ko")
        disabled = ", 비활성화됨" if korean else ", disabled"
        options = [
            SelectOptionDict(
                value=_CHOSEN + item[CONF_CONVERTER_ID],
                label=f"{converter_name(item, index, language)} ({item[CONF_HOST]}{disabled if is_converter_disabled(item) else ''})",
            )
            for index, item in enumerate(settings)
        ]
        options.append(SelectOptionDict(value="add", label="변환기 추가" if korean else "Add converter"))
        if self._separate_entries(entry.entry_id):
            options.append(SelectOptionDict(
                value="merge", label="다른 설정 항목의 변환기 합치기" if korean else "Merge converter from another entry",
            ))
        return self.async_show_form(step_id="reconfigure", data_schema=cast(Any, vol.Schema({
            vol.Required("converter", default=options[0]["value"]): SelectSelector(
                # Translates the two actions; a converter keeps its label.
                SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST, translation_key="converter")
            ),
        })))

    def _reload_or_restart(self, entry: ConfigEntry) -> ConfigFlowResult:
        if entry.state is ConfigEntryState.FAILED_UNLOAD:
            return self.async_abort(reason="reconfigure_restart_required")
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reconfigure_successful")

    def _save(self, entry: ConfigEntry, settings: list[Mapping[str, Any]]) -> ConfigFlowResult:
        data = with_converters(entry.data, settings)
        if data == entry.data:
            return self.async_abort(reason="reconfigure_successful")
        self.hass.config_entries.async_update_entry(entry, data=data)
        return self._reload_or_restart(entry)

    async def async_step_converter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit or remove one converter."""
        if (entry := self._entry()) is None:
            return self.async_abort(reason="entry_gone")
        settings = converters(entry.data)
        index = next(
            (i for i, item in enumerate(settings) if item[CONF_CONVERTER_ID] == self._converter), None
        )
        if index is None:
            return self.async_abort(reason="converter_gone")
        current = settings[index]
        shown = {
            CONF_NAME: converter_name(current, index, self.hass.config.language),
            CONF_HOST: current[CONF_HOST],
            CONF_PORT: current.get(CONF_PORT) or DEFAULT_TCP_PORT,
        }
        if user_input is not None:
            if user_input.pop(_REMOVE, False):
                if refusal := await async_delete_converter(self.hass, entry, current[CONF_CONVERTER_ID]):
                    return self.async_abort(reason=refusal)
                return self._reload_or_restart(entry)
            emptied = {CONF_NAME: "", CONF_HOST: "", CONF_PORT: None}
            user_input = {**(emptied if _is_full_form(user_input) else shown), **user_input}
        form = _ConverterForm(self.hass, named=True)
        schema = form.reconfigure(current, user_input)
        converter_id = current[CONF_CONVERTER_ID]
        other_enabled = has_other_enabled(settings, converter_id)
        stored_disabled = is_converter_disabled(current)
        disabled = user_input.get(CONF_DISABLED) if user_input is not None else None
        form.suggestions[CONF_DISABLED] = disabled if type(disabled) is bool else stored_disabled and other_enabled
        if user_input is not None:
            disabled = user_input.get(CONF_DISABLED, current.get(CONF_DISABLED, False))
            host, port = user_input[CONF_HOST], user_input[CONF_PORT]
            form.validate_address(host, port)
            if host != current[CONF_HOST] and CONF_HOST not in form.errors and is_address_configured(self.hass, host):
                form.errors[CONF_HOST] = "already_configured"
            if type(disabled) is not bool:
                form.errors[CONF_DISABLED] = "invalid_disabled"
            elif disabled and not other_enabled:
                form.errors[CONF_DISABLED] = "last_enabled_converter"
            if not form.errors:
                if user_input[CONF_NAME] != shown[CONF_NAME]:
                    form.updates[CONF_NAME] = user_input[CONF_NAME]
                if (host, port) != (shown[CONF_HOST], shown[CONF_PORT]):
                    form.updates.update({CONF_HOST: host, CONF_PORT: None if host.startswith("/") else port})
                if disabled and not stored_disabled:
                    refusal = await async_disable_converter(
                        self.hass, entry, converter_id,
                        updates=form.updates, removed=form.removed, malformed=form.malformed,
                    )
                    if refusal:
                        return self.async_abort(reason=refusal)
                    return self._reload_or_restart(entry)
                if not disabled:
                    form.removed.add(CONF_DISABLED)
                kept = {key: value for key, value in current.items()
                        if key not in form.malformed and key not in form.removed}
                changed = {**kept, **form.updates}
                replaced = [changed if item is current else item for item in settings]
                # Native equality treats numeric 0/1 as booleans. Remove
                # malformed equivalents if the native merge would skip the write.
                if form.malformed and with_converters(entry.data, replaced) == entry.data:
                    self.hass.config_entries.async_update_entry(
                        entry, data=with_converters(
                            entry.data, [kept if item is current else item for item in settings]
                        )
                    )
                return self._save(entry, replaced)
        fields: dict[Any, Any] = {
            vol.Optional(CONF_NAME): str,
            vol.Optional(CONF_HOST): str,
            vol.Optional(CONF_PORT): int,
            **{key: value for key, value in schema.schema.items() if key != CONF_NAME},
        }
        if len(settings) > 1 or stored_disabled or CONF_DISABLED in form.malformed:
            fields[vol.Optional(CONF_DISABLED)] = bool
        if len(settings) > 1:
            fields[vol.Optional(_REMOVE, default=False)] = bool
        return self.async_show_form(
            step_id="converter",
            data_schema=self.add_suggested_values_to_schema(
                cast(Any, vol.Schema(fields)), {**shown, **form.suggestions}
            ),
            errors=form.errors,
        )

    async def async_step_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add one named converter."""
        if (entry := self._entry()) is None:
            return self.async_abort(reason="entry_gone")
        form = _ConverterForm(self.hass, named=True)
        schema = form.initial(user_input)
        if user_input is not None:
            if form.updates:
                if is_address_configured(self.hass, form.updates[CONF_HOST]):
                    return self.async_abort(reason="already_configured")
                return self._save(entry, [
                    *converters(entry.data),
                    {CONF_CONVERTER_ID: uuid4().hex, CONF_NAME: user_input[CONF_NAME], **form.updates},
                ])
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="add", data_schema=schema, errors=form.errors)

    async def async_step_merge(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Bring in the converters of another entry with their entities."""
        errors: dict[str, str] = {}
        if (entry := self._entry()) is None or not (sources := self._separate_entries(entry.entry_id)):
            return self.async_abort(reason="merge_failed")
        if user_input is not None:
            if user_input[CONF_NAME].strip():
                source = sources.get(user_input["entry"])
                return self.async_abort(reason="merge_failed" if source is None else await _async_merge_entry(
                    self.hass, source, entry, user_input[CONF_NAME]
                ))
            errors[CONF_NAME] = "invalid_name"
        schema = cast(Any, vol.Schema({
            vol.Required(CONF_NAME): str,
            vol.Required("entry"): SelectSelector(SelectSelectorConfig(options=[
                SelectOptionDict(value=key, label=(
                    other.title if other.title == other.data[CONF_HOST]
                    else f"{other.title} ({other.data[CONF_HOST]})"
                )) for key, other in sources.items()
            ])),
        }))
        return self.async_show_form(
            step_id="merge",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )
