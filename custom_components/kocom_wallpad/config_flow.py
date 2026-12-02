"""Config flow for Kocom Wallpad."""

from __future__ import annotations

from typing import Any, cast

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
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
    CONF_REPORT_WAIT,
    CONNECTED_DEVICE_KINDS,
    DEFAULT_TCP_PORT,
    DOMAIN,
    REPORT_WAIT_RANGE,
    connected_devices,
    normalize_connected_devices,
    thermostat_wait_value,
    thermostat_waits,
)

_CONNECTED_DEVICES_SELECTOR = SelectSelector(SelectSelectorConfig(
    options=list(CONNECTED_DEVICE_KINDS),
    multiple=True,
    mode=SelectSelectorMode.LIST,
    translation_key=CONF_CONNECTED_DEVICES,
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


class KocomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Config flow for Kocom Wallpad."""

    VERSION = 1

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

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}

        if user_input is not None:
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

            # Preserve serial paths and existing host/unique ID spelling.
            if host.startswith("/"):
                port = None
            elif type(port) is not int or not 1 <= port <= 65535:
                errors[CONF_PORT] = "invalid_port"

            boiler = self._boiler_settings(user_input, errors)
            if not errors:
                await self.async_set_unique_id(host)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=host,
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_CONNECTED_DEVICES: devices,
                        CONF_CUTOFF_RELEASE_AFTER_LIGHT: cutoff_release,
                        **(boiler if CONF_BOILER_TARGET_HOLD in user_input else {}),
                    }
                )

        # Core 2026.11 types forms with probatio.Schema; voluptuous stays valid at runtime.
        schema = cast(Any, vol.Schema({
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_PORT, default=DEFAULT_TCP_PORT): int,
            vol.Required(CONF_CONNECTED_DEVICES, default=list(CONNECTED_DEVICE_KINDS)): _CONNECTED_DEVICES_SELECTOR,
            vol.Required(CONF_CUTOFF_RELEASE_AFTER_LIGHT, default=False): bool,
            **_BOILER_FORM,
        }))
        if user_input is not None:
            # Show the rejected values again so the user corrects them instead of retyping both.
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the settings for this entry."""
        entry = self._get_reconfigure_entry()
        stored = entry.data.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT)
        ack_wait, report_wait, malformed = thermostat_waits(entry.data)
        if CONF_CUTOFF_RELEASE_AFTER_LIGHT in entry.data and type(stored) is not bool:
            malformed.add(CONF_CUTOFF_RELEASE_AFTER_LIGHT)
        selected = connected_devices(entry.data)
        stored_devices = entry.data.get(CONF_CONNECTED_DEVICES)
        if CONF_CONNECTED_DEVICES in entry.data and (
            not isinstance(stored_devices, list) or stored_devices != selected
        ):
            malformed.add(CONF_CONNECTED_DEVICES)
        current = {
            CONF_CONNECTED_DEVICES: selected,
            CONF_CUTOFF_RELEASE_AFTER_LIGHT: stored is True,
            CONF_ACK_WAIT: ack_wait,
            CONF_REPORT_WAIT: report_wait,
        }
        boiler_current = {key: entry.data[key] for key in _BOILER_FIELDS if key in entry.data}
        sources, boiler_errors = boiler_sources(boiler_current)
        malformed.update(boiler_errors)
        current_boiler_enabled = sources is not None
        boiler_suggestions = {
            key: value for key, value in boiler_current.items()
            if key not in boiler_errors and isinstance(value, str)
        }
        values = {**current, **boiler_suggestions, CONF_BOILER_TARGET_HOLD: current_boiler_enabled}
        values.setdefault(CONF_BOILER_HEATING_STATE, DEFAULT_HEATING_STATE)
        if user_input is not None:
            if user_input.get(CONF_BOILER_TARGET_HOLD) is True:
                # Empty entity selectors are omitted by the frontend.
                values.update({key: None for key in (
                    CONF_BOILER_POWER, CONF_BOILER_HEATING, CONF_BOILER_DHW,
                )})
            values.update(user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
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
            if not errors:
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
                if not malformed and not boiler_changed and updates == current:
                    return self.async_abort(reason="reconfigure_successful")
                if devices == selected and CONF_CONNECTED_DEVICES not in malformed:
                    updates.pop(CONF_CONNECTED_DEVICES)
                if boiler_changed or boiler_errors:
                    updates.update(boiler)
                # Native equality treats numeric 0/1 as booleans. Remove
                # malformed equivalents if the native merge would skip the write.
                if malformed and all(entry.data.get(key) == value for key, value in updates.items()):
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={key: value for key, value in entry.data.items() if key not in malformed},
                    )
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates=updates,
                    reload_even_if_entry_is_unchanged=False,
                )
        schema = cast(Any, vol.Schema({
            vol.Optional(CONF_CONNECTED_DEVICES): _CONNECTED_DEVICES_SELECTOR,
            vol.Optional(CONF_CUTOFF_RELEASE_AFTER_LIGHT): bool,
            vol.Optional(CONF_ACK_WAIT): NumberSelector(NumberSelectorConfig(
                mode=NumberSelectorMode.BOX, step=0.1, unit_of_measurement="s",
            )),
            vol.Optional(CONF_REPORT_WAIT): NumberSelector(NumberSelectorConfig(
                mode=NumberSelectorMode.BOX, step=0.5, unit_of_measurement="s",
            )),
            **_BOILER_FORM,
        }))
        schema = self.add_suggested_values_to_schema(schema, values)
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)
