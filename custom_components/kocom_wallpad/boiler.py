"""Validate boiler sources and correlate new heating evidence with a readback."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from homeassistant.const import ATTR_RESTORED, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, State, valid_entity_id

from .const import (
    CONF_BOILER_DHW,
    CONF_BOILER_HEATING,
    CONF_BOILER_HEATING_STATE,
    CONF_BOILER_POWER,
    CONF_BOILER_TARGET_HOLD,
)

DEFAULT_HEATING_STATE = "heating"
IDLE_STATES = frozenset(("off", "idle", "꺼짐", "대기"))
FRESH_FOR = timedelta(seconds=60)
POWER_RISE_WATTS = 15.0
TARGET_HOLD_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class BoilerSources:
    power: str
    heating: str
    heating_state: str
    hot_water: str | None

    @property
    def entities(self) -> tuple[str, ...]:
        return (self.power, self.heating, self.hot_water) if self.hot_water else (self.power, self.heating)

    def snapshot(self, hass: HomeAssistant, now: datetime) -> tuple[float, bool] | None:
        power = read_power(hass.states.get(self.power), now)
        heating = self.read_heating(hass.states.get(self.heating), now)
        if power is None or heating is None:
            return None
        if self.hot_water and binary_value(hass.states.get(self.hot_water), now) is not False:
            return None
        return power, heating

    def accepts_heating_token(self, state: State | None) -> bool:
        options = state.attributes.get("options") if state is not None else None
        return not isinstance(options, (tuple, list)) or self.heating_state in options

    def freshness_remaining(self, hass: HomeAssistant, now: datetime) -> float:
        """Return the lifetime of the oldest live source sample."""
        remaining = FRESH_FOR.total_seconds()
        for entity in self.entities:
            state = hass.states.get(entity)
            if state is None or not fresh(state, now):
                return 0
            remaining = min(remaining, (state.last_reported + FRESH_FOR - now).total_seconds())
        return remaining

    def read_heating(self, state: State | None, now: datetime) -> bool | None:
        if self.heating.startswith("binary_sensor."):
            return binary_value(state, now)
        if fresh(state, now) and state is not None and self.accepts_heating_token(state):
            if state.state == self.heating_state:
                return True
            if state.state in IDLE_STATES:
                return False
        return None


def boiler_sources(data: object) -> tuple[BoilerSources | None, dict[str, str]]:
    """Validate native form and stored configuration with the same rules."""
    if not isinstance(data, Mapping):
        return None, {}
    enabled = data.get(CONF_BOILER_TARGET_HOLD, False)
    if type(enabled) is not bool:
        return None, {CONF_BOILER_TARGET_HOLD: "invalid_boiler_target_hold"}
    if not enabled:
        return None, {}

    errors: dict[str, str] = {}
    entities: dict[str, str] = {}
    for key, domains in (
        (CONF_BOILER_POWER, ("sensor",)),
        (CONF_BOILER_HEATING, ("sensor", "binary_sensor")),
        (CONF_BOILER_DHW, ("binary_sensor",)),
    ):
        value = data.get(key)
        if key == CONF_BOILER_DHW and value in (None, ""):
            continue
        if not isinstance(value, str) or not valid_entity_id(value) or value.split(".")[0] not in domains:
            errors[key] = "invalid_boiler_source"
        elif value in entities.values():
            errors[key] = "duplicate_boiler_source"
        else:
            entities[key] = value

    heating = entities.get(CONF_BOILER_HEATING, "")
    token = data.get(CONF_BOILER_HEATING_STATE, DEFAULT_HEATING_STATE)
    if token == "":
        token = DEFAULT_HEATING_STATE
    if not isinstance(token, str) or token != token.strip() or not token or (
        token.casefold() in IDLE_STATES | {"unknown", "unavailable"}
    ):
        errors[CONF_BOILER_HEATING_STATE] = "invalid_boiler_heating_state"
    if heating.startswith("sensor.") and CONF_BOILER_DHW not in entities:
        errors.setdefault(CONF_BOILER_DHW, "boiler_dhw_required")
    if errors or not isinstance(token, str):
        return None, errors
    return BoilerSources(entities[CONF_BOILER_POWER], heating, token, entities.get(CONF_BOILER_DHW)), {}


def fresh(state: State | None, now: datetime) -> bool:
    return (
        state is not None
        and not state.attributes.get(ATTR_RESTORED)
        and timedelta(0) <= now - state.last_reported < FRESH_FOR
    )


def read_power(state: State | None, now: datetime) -> float | None:
    if not fresh(state, now) or state is None:
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit not in ("W", "kW"):
        return None
    try:
        power = float(state.state) * (1000 if unit == "kW" else 1)
    except (ValueError, OverflowError):
        return None
    return power if isfinite(power) and power >= 0 else None


def binary_value(state: State | None, now: datetime) -> bool | None:
    if fresh(state, now) and state is not None and state.state in ("on", "off"):
        return state.state == "on"
    return None


@dataclass(slots=True)
class BoilerObservation:
    """Observations for a single HA command, carried into its report hold."""

    threshold: float
    confirmed_at: datetime | None = None
    valid: bool = True
    heating_started: bool = False
    power_crossed: bool = False

    def record(
        self, sources: BoilerSources, hass: HomeAssistant, now: datetime,
        entity_id: str, old: State | None, new: State | None, *, published_at: datetime,
    ) -> None:
        if not self.valid:
            return
        snapshot = sources.snapshot(hass, now)
        if snapshot is None or not fresh(old, now) or not fresh(new, now) or new is None:
            self.valid = False
            return
        power, heating = snapshot
        if entity_id == sources.hot_water and (
            binary_value(old, now) is not False or binary_value(new, now) is not False
        ):
            self.valid = False
            return
        confirmed_at = self.confirmed_at
        if confirmed_at is None:
            # A launch sample and later readback must bracket an idle boiler.
            if entity_id == sources.heating:
                heating = sources.read_heating(new, now)
            elif entity_id == sources.power:
                power = read_power(new, now)
            self.valid = heating is False and power is not None and power < self.threshold
            return
        timely = confirmed_at < published_at <= now and confirmed_at < new.last_reported <= now
        if entity_id == sources.power:
            old_power = read_power(old, now)
            new_power = read_power(new, now)
            if old_power is None or new_power is None:
                self.valid = False
            elif new_power < self.threshold:
                self.power_crossed = False
            elif old_power < self.threshold:
                self.power_crossed = timely
        elif entity_id == sources.heating:
            old_heating = sources.read_heating(old, now)
            new_heating = sources.read_heating(new, now)
            if old_heating is None or new_heating is None:
                self.valid = False
            elif not new_heating:
                self.heating_started = False
            elif not old_heating:
                self.heating_started = timely

    def corroborated(self, sources: BoilerSources, hass: HomeAssistant, now: datetime) -> bool:
        snapshot = sources.snapshot(hass, now)
        if snapshot is None:
            self.valid = False
        return (
            self.valid
            and self.power_crossed
            and self.heating_started
            and snapshot is not None
            and snapshot[0] >= self.threshold
            and snapshot[1]
        )
