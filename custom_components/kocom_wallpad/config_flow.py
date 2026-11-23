"""Config flow for Kocom Wallpad."""

from __future__ import annotations

from typing import Any, cast

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    ACK_WAIT_RANGE,
    CONF_ACK_WAIT,
    CONF_CUTOFF_RELEASE_AFTER_LIGHT,
    CONF_REPORT_WAIT,
    DEFAULT_TCP_PORT,
    DOMAIN,
    REPORT_WAIT_RANGE,
    thermostat_wait_value,
    thermostat_waits,
)


class KocomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Config flow for Kocom Wallpad."""

    VERSION = 1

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

            # Preserve serial paths and existing host/unique ID spelling.
            if host.startswith("/"):
                port = None
            elif type(port) is not int or not 1 <= port <= 65535:
                errors[CONF_PORT] = "invalid_port"

            if not errors:
                await self.async_set_unique_id(host)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=host,
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_CUTOFF_RELEASE_AFTER_LIGHT: cutoff_release,
                    }
                )

        # Core 2026.11 types forms with probatio.Schema; voluptuous stays valid at runtime.
        schema = cast(Any, vol.Schema({
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_PORT, default=DEFAULT_TCP_PORT): int,
            vol.Required(CONF_CUTOFF_RELEASE_AFTER_LIGHT, default=False): bool,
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
        """Change the communication settings for this entry."""
        entry = self._get_reconfigure_entry()
        stored = entry.data.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT)
        ack_wait, report_wait, malformed = thermostat_waits(entry.data)
        if CONF_CUTOFF_RELEASE_AFTER_LIGHT in entry.data and type(stored) is not bool:
            malformed.add(CONF_CUTOFF_RELEASE_AFTER_LIGHT)
        current = {
            CONF_CUTOFF_RELEASE_AFTER_LIGHT: stored is True,
            CONF_ACK_WAIT: ack_wait,
            CONF_REPORT_WAIT: report_wait,
        }
        values = {**current, **(user_input or {})}
        errors: dict[str, str] = {}
        if user_input is not None:
            cutoff_release = values[CONF_CUTOFF_RELEASE_AFTER_LIGHT]
            ack = thermostat_wait_value(values[CONF_ACK_WAIT], ACK_WAIT_RANGE)
            report = thermostat_wait_value(values[CONF_REPORT_WAIT], REPORT_WAIT_RANGE)
            if type(cutoff_release) is not bool:
                errors[CONF_CUTOFF_RELEASE_AFTER_LIGHT] = "invalid_cutoff_release"
            if ack is None:
                errors[CONF_ACK_WAIT] = "invalid_ack_wait"
            if report is None:
                errors[CONF_REPORT_WAIT] = "invalid_report_wait"
            elif ack is not None and report < ack:
                errors[CONF_REPORT_WAIT] = "report_wait_shorter_than_ack_wait"
            if not errors:
                updates = {
                    CONF_CUTOFF_RELEASE_AFTER_LIGHT: cutoff_release,
                    CONF_ACK_WAIT: ack,
                    CONF_REPORT_WAIT: report,
                }
                if not malformed and updates == current:
                    return self.async_abort(reason="reconfigure_successful")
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
            vol.Optional(CONF_CUTOFF_RELEASE_AFTER_LIGHT): bool,
            vol.Optional(CONF_ACK_WAIT): NumberSelector(NumberSelectorConfig(
                mode=NumberSelectorMode.BOX, step=0.1, unit_of_measurement="s",
            )),
            vol.Optional(CONF_REPORT_WAIT): NumberSelector(NumberSelectorConfig(
                mode=NumberSelectorMode.BOX, step=0.5, unit_of_measurement="s",
            )),
        }))
        schema = self.add_suggested_values_to_schema(schema, values)
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)
