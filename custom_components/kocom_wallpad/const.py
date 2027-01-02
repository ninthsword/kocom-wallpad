"""Constants for Kocom Wallpad."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from enum import IntEnum
from typing import Any

from homeassistant.const import CONF_NAME, Platform

LOGGER = logging.getLogger(__package__)

DOMAIN = "kocom_wallpad"
PLATFORMS = [
    Platform.LIGHT,
    Platform.SWITCH,
    Platform.VALVE,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.FAN,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
]

PACKET_PREFIX = bytes([0xAA, 0x55])
PACKET_SUFFIX = bytes([0x0D, 0x0D])
PACKET_LEN = 21

CONF_CUTOFF_RELEASE_AFTER_LIGHT = "cutoff_release_after_light"
CONF_CONNECTED_DEVICES = "connected_devices"
# Ids stay when an address changes: entity ids hang on them, not on an address.
CONF_CONVERTERS = "converters"
CONF_WALLPAD_ID = "wallpad_id"
CONF_CONVERTER_ID = "id"
CONF_DISABLED = "disabled"
CONF_ELEVATOR_LINE = "elevator_line"
ELEVATOR_LINES = ("auto", "wallpad", "panel")
CONF_ACK_WAIT = "ack_wait"
CONF_REPORT_WAIT = "report_wait"
CONF_BOILER_TARGET_HOLD = "boiler_target_hold"
CONF_BOILER_POWER = "boiler_power"
CONF_BOILER_HEATING = "boiler_heating"
CONF_BOILER_HEATING_STATE = "boiler_heating_state"
CONF_BOILER_DHW = "boiler_dhw"
VIRTUAL_GASVALVE = "virtual_gasvalve"
CONF_VIRTUAL_GASVALVE_MASTER = "virtual_gasvalve_master"
CONF_VIRTUAL_GASVALVE_CUT_RELAY = "virtual_gasvalve_cut_relay"
CONF_VIRTUAL_GASVALVE_CUT_ON = "virtual_gasvalve_cut_on"
VIRTUAL_GASVALVE_FIELDS = (
    CONF_VIRTUAL_GASVALVE_MASTER, CONF_VIRTUAL_GASVALVE_CUT_RELAY, CONF_VIRTUAL_GASVALVE_CUT_ON,
)

DEFAULT_TCP_PORT = 8899
RECV_POLL_SEC = 0.05  # 50ms polling
IDLE_GAP_SEC = 0.20   # 보내기 전 라인 유휴로 보고 싶은 최소 간격
SEND_RETRY_MAX = 3
SEND_RETRY_GAP = 0.15
CMD_CONFIRM_TIMEOUT = 1.0  # 보낸 뒤 상태 확인을 기다리는 최대 시간
DEFAULT_ACK_WAIT_SEC = 1.0
DEFAULT_REPORT_WAIT_SEC = 5.0
ACK_WAIT_RANGE = (0.5, 3.0)
REPORT_WAIT_RANGE = (2.0, 10.0)
REQUEST_GAP_AFTER_REPORT_SEC = 1.0
ELEVATOR_CALL_POLL_TIMEOUT_SEC = 3.0
BUS_HOLD_SEC = 0.6
REVERT_WATCH_SEC = 4.0
TRANSPORT_SEND_TIMEOUT = 5.0
TRANSPORT_CLOSE_TIMEOUT = 2.0
BOOTSTRAP_REQUERY_INTERVAL = 60.0  # Seconds between re-asks of a thermostat still unknown in a session
THERMOSTAT_REFRESH_INTERVAL = 120.0  # Seconds between confirmed-room freshness sweeps
THERMOSTAT_STALE_AFTER = 120.0  # Accepted live primary report age before a refresh
THERMOSTAT_UNANSWERED_MIN_QUERIES = 2
THERMOSTAT_UNANSWERED_AFTER = 600.0  # Seconds since the first unanswered write started
CHANGE_SOURCE_WINDOW_SEC = 2.0  # Frames this long before a thermostat report decide its change source
EVENT_THERMOSTAT_CHANGED = f"{DOMAIN}_thermostat_changed"


def thermostat_wait_value(value: object, bounds: tuple[float, float]) -> float | None:
    """Return a finite numeric wait within its bounds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and bounds[0] <= value <= bounds[1]:
        return float(value)
    return None


def thermostat_waits(data: object) -> tuple[float, float, set[str]]:
    """Read effective waits and identify stored fields that need repair."""
    if not isinstance(data, Mapping):
        return DEFAULT_ACK_WAIT_SEC, DEFAULT_REPORT_WAIT_SEC, set()
    ack = thermostat_wait_value(data.get(CONF_ACK_WAIT, DEFAULT_ACK_WAIT_SEC), ACK_WAIT_RANGE)
    report = thermostat_wait_value(data.get(CONF_REPORT_WAIT, DEFAULT_REPORT_WAIT_SEC), REPORT_WAIT_RANGE)
    malformed = set()
    if ack is None:
        ack = DEFAULT_ACK_WAIT_SEC
        malformed.add(CONF_ACK_WAIT)
    if report is None:
        report = DEFAULT_REPORT_WAIT_SEC
        malformed.add(CONF_REPORT_WAIT)
    if report < ack:
        return DEFAULT_ACK_WAIT_SEC, DEFAULT_REPORT_WAIT_SEC, {CONF_ACK_WAIT, CONF_REPORT_WAIT}
    return ack, report, malformed


class DeviceType(IntEnum):
    """Device types."""
    UNKNOWN = 0
    LIGHT = 1
    LIGHTCUTOFF = 2
    DIMMINGLIGHT = 3
    OUTLET = 4
    THERMOSTAT = 5
    AIRCONDITIONER = 6
    VENTILATION = 7
    GASVALVE = 8
    ELEVATOR = 9
    MOTION = 10
    AIRQUALITY = 11


DEVICE_KIND_BY_TYPE = {
    DeviceType.LIGHT: "light",
    DeviceType.OUTLET: "outlet",
    DeviceType.THERMOSTAT: "thermostat",
    DeviceType.AIRCONDITIONER: "airconditioner",
    DeviceType.VENTILATION: "ventilation",
    DeviceType.GASVALVE: "gasvalve",
    DeviceType.ELEVATOR: "elevator",
    DeviceType.MOTION: "motion",
    DeviceType.AIRQUALITY: "airquality",
    DeviceType.DIMMINGLIGHT: "light",
    DeviceType.LIGHTCUTOFF: "light",
}
# Storage order is defined by the identifiers above, not by device codes or labels.
CONNECTED_DEVICE_KINDS = tuple(dict.fromkeys(DEVICE_KIND_BY_TYPE.values()))
# The virtual gas valve is an option after the real one, never part of the default selection.
CONNECTED_DEVICE_OPTIONS = tuple(
    option for kind in CONNECTED_DEVICE_KINDS
    for option in ((kind, VIRTUAL_GASVALVE) if kind == "gasvalve" else (kind,))
)


def is_converter_disabled(data: object) -> bool:
    """Only an explicit boolean disables a converter."""
    return isinstance(data, Mapping) and data.get(CONF_DISABLED) is True


def converters(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return each converter's settings; the first one is stored at the top level."""
    first = {key: value for key, value in data.items() if key not in (CONF_CONVERTERS, CONF_WALLPAD_ID)}
    return [first, *data.get(CONF_CONVERTERS, ())]


def with_converters(data: Mapping[str, Any], settings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Return the entry data with these converters; the wallpad's own id stays."""
    first, *others = settings
    return {
        CONF_WALLPAD_ID: data[CONF_WALLPAD_ID], **first,
        **({CONF_CONVERTERS: [dict(item) for item in others]} if others else {}),
    }


def converter_name(settings: Mapping[str, Any], index: int, language: str | None = None) -> str:
    """Return the name shown for one converter."""
    label = "변환기" if language is None or language.startswith("ko") else "Converter"
    return settings.get(CONF_NAME) or f"{label} {index + 1}"


def elevator_line(data: object) -> str:
    """Use automatic discovery for legacy or malformed entries."""
    value = data.get(CONF_ELEVATOR_LINE) if isinstance(data, Mapping) else None
    return value if isinstance(value, str) and value in ELEVATOR_LINES else "auto"


def normalize_connected_devices(value: object) -> list[str]:
    """Return only known identifiers in storage order, without duplicates."""
    return [kind for kind in CONNECTED_DEVICE_OPTIONS if kind in value] if isinstance(value, list) else []


def connected_devices(data: object) -> list[str]:
    """Read the effective selection, defaulting to the real kinds for legacy entries."""
    kinds = normalize_connected_devices(data.get(CONF_CONNECTED_DEVICES)) if isinstance(data, Mapping) else []
    return kinds or list(CONNECTED_DEVICE_KINDS)


class SubType(IntEnum):
    """Sub types."""
    NONE = 0
    DIRECTION = 1
    FLOOR = 2
    ERRCODE = 3
    HEATTEMP = 4
    HOTTEMP = 5
    CO2 = 6
    PM10 = 7
    PM25 = 8
    VOC = 9
    TEMP = 10
    HUMIDITY = 11
    CALL = 12
    UP = 13
