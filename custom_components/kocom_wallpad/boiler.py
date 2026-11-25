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
TARGET_HOLD_CAP_SECONDS = 900.0

_POWER_UNREADABLE = "전력 센서 값을 읽을 수 없음"
_HEATING_UNREADABLE = "난방 센서 값을 읽을 수 없음"
_HOT_WATER_UNREADABLE = "온수 센서 값을 읽을 수 없음"
_HOT_WATER_ON = "온수 사용 중"
HEATING_BEFORE_REPORT = "일치하는 보고 전에 난방이 시작됨"
POWER_BEFORE_REPORT = "일치하는 보고 전에 전력이 상승함"


@dataclass(frozen=True, slots=True)
class BoilerSources:
    power: str
    heating: str
    heating_state: str
    hot_water: str | None

    @property
    def entities(self) -> tuple[str, ...]:
        return (self.power, self.heating, self.hot_water) if self.hot_water else (self.power, self.heating)

    def snapshot(self, hass: HomeAssistant, now: datetime) -> tuple[float, bool] | str:
        """Read current sources or return the first reason they are unusable."""
        power = read_power(hass.states.get(self.power), now)
        if isinstance(power, str):
            return power
        heating = self.read_heating(hass.states.get(self.heating))
        if heating is None:
            return _HEATING_UNREADABLE
        if self.hot_water:
            hot_water = binary_value(hass.states.get(self.hot_water))
            if hot_water is None:
                return _HOT_WATER_UNREADABLE
            if hot_water:
                return _HOT_WATER_ON
        return power, heating

    def accepts_heating_token(self, state: State | None) -> bool:
        options = state.attributes.get("options") if state is not None else None
        return not isinstance(options, (tuple, list)) or self.heating_state in options

    def freshness_remaining(self, hass: HomeAssistant, now: datetime) -> float | str:
        """Return the remaining lifetime of the power sample or a failure reason."""
        state = hass.states.get(self.power)
        return _POWER_UNREADABLE if state is None else _power_freshness(state, now)

    def read_heating(self, state: State | None) -> bool | None:
        if self.heating.startswith("binary_sensor."):
            return binary_value(state)
        if state is not None and not state.attributes.get(ATTR_RESTORED) and self.accepts_heating_token(state):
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


def _power_freshness(state: State, now: datetime) -> float | str:
    if state.attributes.get(ATTR_RESTORED):
        return _POWER_UNREADABLE
    age = now - state.last_reported
    if age < timedelta(0):
        return "전력 센서 보고 시각이 미래임"
    if age >= FRESH_FOR:
        return "전력 센서의 마지막 보고에서 60초 이상 지남"
    return (FRESH_FOR - age).total_seconds()


def read_power(state: State | None, now: datetime) -> float | str:
    if state is None:
        return _POWER_UNREADABLE
    remaining = _power_freshness(state, now)
    if isinstance(remaining, str):
        return remaining
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit not in ("W", "kW"):
        return _POWER_UNREADABLE
    try:
        power = float(state.state) * (1000 if unit == "kW" else 1)
    except (ValueError, OverflowError):
        return _POWER_UNREADABLE
    return power if isfinite(power) and power >= 0 else _POWER_UNREADABLE


def binary_value(state: State | None) -> bool | None:
    if state is not None and not state.attributes.get(ATTR_RESTORED) and state.state in ("on", "off"):
        return state.state == "on"
    return None


@dataclass(slots=True)
class BoilerObservation:
    """Observations for a single HA command, carried into its report hold."""

    threshold: float
    confirmed_at: datetime | None = None
    invalid_reason: str | None = None
    heating_started: bool = False
    power_crossed: bool = False
    heating_seen: bool = False
    power_seen: bool = False

    @property
    def valid(self) -> bool:
        return self.invalid_reason is None

    def invalidate(self, reason: str) -> None:
        if self.invalid_reason is None:
            self.invalid_reason = reason

    def expiry_detail(self) -> str:
        if self.invalid_reason is not None:
            return self.invalid_reason
        heating = "난방 시작 확인" if self.heating_started else (
            "난방 시작 확인 후 중단" if self.heating_seen else "난방 시작 미확인"
        )
        power = "전력 상승 확인" if self.power_crossed else (
            "전력 상승 확인 후 기준 미달" if self.power_seen else "전력 상승 미확인"
        )
        return f"{heating}, {power}"

    def record(
        self, sources: BoilerSources, hass: HomeAssistant, now: datetime,
        entity_id: str, old: State | None, new: State | None, *, published_at: datetime,
    ) -> None:
        if not self.valid:
            return
        snapshot = sources.snapshot(hass, now)
        if isinstance(snapshot, str):
            self.invalidate(snapshot)
            return
        power, heating = snapshot
        crossed = started = False
        if entity_id == sources.power:
            old_power, new_power = read_power(old, now), read_power(new, now)
            if isinstance(old_power, str):
                self.invalidate(old_power)
                return
            if isinstance(new_power, str):
                self.invalidate(new_power)
                return
            power = new_power
            crossed = old_power < self.threshold <= power
        elif entity_id == sources.heating:
            old_heating, new_heating = sources.read_heating(old), sources.read_heating(new)
            if old_heating is None or new_heating is None:
                self.invalidate(_HEATING_UNREADABLE)
                return
            heating = new_heating
            started = not old_heating and heating
        elif entity_id == sources.hot_water:
            old_hot_water, new_hot_water = binary_value(old), binary_value(new)
            if old_hot_water is None or new_hot_water is None:
                self.invalidate(_HOT_WATER_UNREADABLE)
                return
            if old_hot_water or new_hot_water:
                self.invalidate(_HOT_WATER_ON)
                return
        confirmed_at = self.confirmed_at
        if confirmed_at is None:
            # A launch sample and later readback must bracket an idle boiler.
            if heating:
                self.invalidate(HEATING_BEFORE_REPORT)
            elif power >= self.threshold:
                self.invalidate(POWER_BEFORE_REPORT)
            return
        if published_at < confirmed_at and (started or crossed):
            self.invalidate(HEATING_BEFORE_REPORT if started else POWER_BEFORE_REPORT)
            return
        timely = (
            new is not None and confirmed_at < published_at <= now
            and confirmed_at < new.last_reported <= now
        )
        if entity_id == sources.power:
            if power < self.threshold:
                self.power_crossed = False
            elif crossed:
                self.power_crossed = timely
                self.power_seen |= timely
        elif entity_id == sources.heating:
            if not heating:
                self.heating_started = False
            elif started:
                self.heating_started = timely
                self.heating_seen |= timely

    def corroborated(self, sources: BoilerSources, hass: HomeAssistant, now: datetime) -> bool:
        if not self.valid:
            return False
        snapshot = sources.snapshot(hass, now)
        if isinstance(snapshot, str):
            self.invalidate(snapshot)
            return False
        return self.power_crossed and self.heating_started and snapshot[0] >= self.threshold and snapshot[1]
