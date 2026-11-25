"""Verify the setpoint projection with a native entry, services, and synthetic wire."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED, Platform
from homeassistant.core import (
    Context,
    Event,
    EventBus,
    EventOrigin,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_change_source import (
    ACK_21,
    COMMAND_20,
    COMMAND_21,
    QUERY_ACK_03,
    ROOM_3,
    STATUS_21,
    WALLPAD_ACK_21,
)

from custom_components.kocom_wallpad import gateway as gateway_module
from custom_components.kocom_wallpad.const import (
    CONF_BOILER_DHW,
    CONF_BOILER_HEATING,
    CONF_BOILER_HEATING_STATE,
    CONF_BOILER_POWER,
    CONF_BOILER_TARGET_HOLD,
    DOMAIN,
    EVENT_THERMOSTAT_CHANGED,
    LOGGER,
)
from custom_components.kocom_wallpad.gateway import KocomGateway
from custom_components.kocom_wallpad.transport import AsyncConnection

POWER = "sensor.synthetic_boiler_power"
HEATING = "binary_sensor.synthetic_boiler_heating"
COMBUSTION = "sensor.synthetic_boiler_combustion"
COMBUSTION_OPTIONS = {"options": ["idle", "firing", "cooling"]}
HOT_WATER = "binary_sensor.synthetic_boiler_hot_water"
ENTRY_DATA = {
    "host": "wallpad.invalid",
    "port": 8899,
    CONF_BOILER_TARGET_HOLD: True,
    CONF_BOILER_POWER: POWER,
    CONF_BOILER_HEATING: HEATING,
    CONF_BOILER_DHW: HOT_WATER,
}


def frame(template: bytes, **changes: int) -> bytes:
    positions = {
        "sequence": 3, "destination": 6, "source": 8, "mode": 10, "preset": 11,
        "target": 12, "current": 14, "other": 17,
    }
    data = bytearray(template)
    for name, value in changes.items():
        data[positions[name]] = value
    data[18] = sum(data[2:18]) % 256
    return bytes(data)


COMMAND_26 = frame(COMMAND_21, target=26)
ACK_26 = frame(ACK_21, target=26)
STATUS_26 = frame(STATUS_21, target=26)
WALLPAD_ACK_26 = frame(WALLPAD_ACK_21, target=26)


class Rig:
    def __init__(
        self, hass: HomeAssistant, gateway: KocomGateway, entity_id: str, connection: Mock,
    ) -> None:
        self.hass = hass
        self.gateway = gateway
        self.entity_id = entity_id
        self.connection = connection
        self.context = Context()
        self.states: list[Event] = []
        self.changes: list[Event] = []
        self.sent: list[bytes] = []
        self.writes: asyncio.Queue[bytes] = asyncio.Queue()
        self.send_block: asyncio.Event | None = None

    def feed(self, data: bytes) -> None:
        self.gateway.controller.feed(data)

    @property
    def attributes(self):
        state = self.hass.states.get(self.entity_id)
        assert state is not None
        return state.attributes

    @property
    def targets(self) -> list[float]:
        return [event.data["new_state"].attributes["temperature"] for event in self.states]

    async def setpoint(self, target: int = 26) -> asyncio.Task:
        task = self.hass.async_create_task(
            self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": self.entity_id, "temperature": target},
                blocking=True, context=self.context,
            )
        )
        async with asyncio.timeout(2):
            assert await self.writes.get() == (COMMAND_26 if target == 26 else COMMAND_20)
        return task

    async def confirm_and_revert(self) -> None:
        task = await self.setpoint()
        self.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26)
        await task
        self.feed(STATUS_21 + WALLPAD_ACK_21)
        assert self.attributes["temperature"] == 26
        assert self.attributes["reported_target_temperature"] == 21

    def set_power(self, power: str, unit: str = "W", **attributes: Any) -> None:
        self.hass.states.async_set(POWER, power, {"unit_of_measurement": unit, **attributes})

    def expire(self) -> None:
        held = self.gateway._target_holds[3]
        timer = held.timer
        assert timer is not None
        loop = asyncio.get_running_loop()
        with patch.object(loop, "time", return_value=timer.when()):
            self.gateway._expire_target_hold(3, held)
            self.gateway._expire_target_hold(3, held)


@pytest.fixture
async def rig(hass: HomeAssistant, request: pytest.FixtureRequest) -> AsyncIterator[Rig]:
    overrides = dict(getattr(request, "param", {}))
    initial = overrides.pop("initial", STATUS_21 + WALLPAD_ACK_21)
    entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, **overrides})
    entry.add_to_hass(hass)
    hass.states.async_set(POWER, "0.010", {"unit_of_measurement": "kW"})
    hass.states.async_set(HEATING, "off")
    hass.states.async_set(HOT_WATER, "off")
    holder: list[Rig] = []

    async def recv(_conn: AsyncConnection, *_args) -> bytes:
        await asyncio.Future()
        return b""

    async def send(_conn: AsyncConnection, packet: bytes) -> int:
        if holder:
            current = holder[0]
            current.sent.append(packet)
            if packet[9] == 0:
                current.writes.put_nowait(packet)
                if current.send_block is not None:
                    await current.send_block.wait()
        return len(packet)

    with (
        patch.object(AsyncConnection, "open", new=AsyncMock()),
        patch.object(AsyncConnection, "close", new=AsyncMock()),
        patch.object(AsyncConnection, "_is_connected", return_value=True) as connected,
        patch.object(AsyncConnection, "idle_since", return_value=99.0),
        patch.object(AsyncConnection, "recv", recv),
        patch.object(AsyncConnection, "send", send),
        patch.object(KocomGateway, "_schedule_bootstrap_queries"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        gateway = hass.data[DOMAIN][entry.entry_id]
        gateway.controller.feed(initial)
        await hass.async_block_till_done()
        entity = er.async_get(hass).async_get_entity_id(
            Platform.CLIMATE, DOMAIN, f"{ROOM_3.unique_id}:wallpad.invalid"
        )
        assert entity is not None
        current = Rig(hass, gateway, entity, connected)
        holder.append(current)

        @callback
        def changed(event: Event) -> None:
            current.changes.append(event)

        @callback
        def state_changed(event: Event) -> None:
            if event.data["entity_id"] == entity:
                current.states.append(event)

        remove = [
            hass.bus.async_listen(EVENT_THERMOSTAT_CHANGED, changed),
            hass.bus.async_listen("state_changed", state_changed),
        ]
        try:
            yield current
        finally:
            if current.send_block is not None:
                current.send_block.set()
            for unsubscribe in remove:
                unsubscribe()
            if entry.state is ConfigEntryState.LOADED:
                assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


@pytest.mark.parametrize("power_first", [True, False])
async def test_old_report_holds_without_a_blip_when_both_transitions_are_attributable(
    rig: Rig, power_first: bool
) -> None:
    await rig.confirm_and_revert()
    assert rig.targets == [26, 26]
    assert rig.attributes["hvac_action"] == "idle"
    raw = rig.gateway.registry.get(ROOM_3)
    assert raw is not None and isinstance(raw.state, dict) and raw.state["target_temp"] == 21
    assert rig.gateway.controller.home_target(3) == 21
    assert len(rig.changes) == 2
    assert rig.changes[0].context is rig.context
    assert rig.changes[-1].data["changes"]["target_temperature"] == {"old": 26.0, "new": 21.0}
    if power_first:
        rig.set_power("25")
    else:
        rig.hass.states.async_set(HEATING, "on")
    hold = rig.gateway._target_holds[3]
    pending_timer = hold.timer
    assert pending_timer is not None
    if power_first:
        rig.hass.states.async_set(HEATING, "on")
    else:
        rig.set_power("0.025", "kW")
    assert hold.confirmed and pending_timer.cancelled()
    assert hold.timer is not None and hold.timer is not pending_timer
    assert rig.targets == [26, 26, 26]
    assert rig.attributes["hvac_action"] == "heating"
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert rig.attributes["temperature"] == 26
    assert rig.sent == [COMMAND_26]
    assert len(rig.changes) == 2


@pytest.mark.parametrize("source", [POWER, HEATING], ids=["power", "heating"])
@pytest.mark.parametrize("publication", ["normal", "before confirmation", "at confirmation", "future"])
async def test_hold_requires_native_event_publication_within_confirmation_window(
    rig: Rig, source: str, publication: str,
) -> None:
    await rig.confirm_and_revert()
    hold = rig.gateway._target_holds[3]
    timer, observation = hold.timer, hold.observation
    assert timer is not None and observation is not None
    confirmed_at = observation.confirmed_at
    assert confirmed_at is not None
    if source == POWER:
        rig.hass.states.async_set(HEATING, "on")
    else:
        rig.set_power("25")
    assert (observation.heating_started, observation.power_crossed) == (source == POWER, source == HEATING)

    published_at = {
        "normal": None,
        "before confirmation": confirmed_at - timedelta(seconds=1),
        "at confirmation": confirmed_at,
        "future": datetime.now(UTC) + timedelta(minutes=1),
    }[publication]
    fire = EventBus.async_fire_internal

    def fire_with_publication(
        bus: EventBus, event_type: str, event_data: Any = None,
        origin: EventOrigin = EventOrigin.local, context: Context | None = None,
        time_fired: float | None = None,
    ) -> None:
        if (
            published_at is not None and bus is rig.hass.bus and event_type == EVENT_STATE_CHANGED
            and event_data is not None and event_data["entity_id"] == source
        ):
            time_fired = published_at.timestamp()
        fire(bus, event_type, event_data, origin, context, time_fired)

    received: list[Event[EventStateChangedData]] = []

    @callback
    def capture(event: Event[EventStateChangedData]) -> None:
        received.append(event)

    unsubscribe = async_track_state_change_event(rig.hass, source, capture)
    try:
        with patch.object(EventBus, "async_fire_internal", fire_with_publication):
            if source == POWER:
                rig.set_power("25")
            else:
                rig.hass.states.async_set(HEATING, "on")
    finally:
        unsubscribe()
    received_at = datetime.now(UTC)

    (event,) = received
    old, new = event.data["old_state"], event.data["new_state"]
    assert old is not None and new is not None
    assert (old.state, new.state) == (("0.010", "25") if source == POWER else ("off", "on"))
    assert received_at - timedelta(seconds=60) < old.last_reported <= confirmed_at
    assert confirmed_at < new.last_reported <= received_at
    if published_at is None:
        assert confirmed_at < event.time_fired <= received_at
        assert hold.confirmed and timer.cancelled()
        assert hold.timer is not None and hold.timer is not timer
        assert rig.targets == [26, 26, 26]
    else:
        assert event.time_fired == published_at
        assert event.time_fired <= confirmed_at or event.time_fired > received_at
        assert hold.timer is timer and not timer.cancelled()
        assert rig.targets == [26, 26]
        signal = rig.gateway.async_signal_target_updated(ROOM_3.unique_id)
        with patch.object(gateway_module, "async_dispatcher_send", wraps=gateway_module.async_dispatcher_send) as send:
            rig.expire()
            send.assert_called_once_with(rig.hass, signal)
        assert rig.targets == [26, 26, 21]
        assert "reported_target_temperature" not in rig.attributes
    assert len(rig.changes) == 2
    assert rig.sent == [COMMAND_26]


@pytest.mark.parametrize("ambiguity", [
    "absent", "below threshold", "refreshed high", "stale", "restored", "unavailable",
    "future", "negative baseline",
    "hot water", "old competing demand", "competing ACK", "unknown known room", "already heating",
])
async def test_uncorroborated_hold_releases_once_without_wire_or_change_events(
    rig: Rig, ambiguity: str,
) -> None:
    sibling_idle = frame(STATUS_21, source=2)
    sibling_busy = frame(STATUS_26, source=2)
    if ambiguity == "negative baseline":
        rig.set_power("-10")
    elif ambiguity == "refreshed high":
        rig.set_power("25")
    elif ambiguity == "already heating":
        rig.hass.states.async_set(HEATING, "on")
    elif ambiguity == "unknown known room":
        rig.gateway._bootstrap_registry_keys.add(type(ROOM_3)(
            ROOM_3.device_type, 2, ROOM_3.device_index, ROOM_3.sub_type
        ))
    task = await rig.setpoint()
    if ambiguity == "competing ACK":
        rig.feed(frame(ACK_21, source=2))
    if ambiguity == "old competing demand":
        rig.feed(sibling_busy + frame(WALLPAD_ACK_26, destination=2))
        rig.feed(sibling_idle + frame(WALLPAD_ACK_21, destination=2))
    rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26)
    await task
    if ambiguity == "hot water":
        rig.hass.states.async_set(HOT_WATER, "on")
        rig.hass.states.async_set(HOT_WATER, "off")
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    if ambiguity == "stale":
        power = rig.hass.states.get(POWER)
        assert power is not None
        power.last_reported = datetime.fromtimestamp(0, power.last_reported.tzinfo)
    if ambiguity == "future":
        power = rig.hass.states.get(POWER)
        assert power is not None
        power.last_reported = datetime.fromtimestamp(4_102_444_800, power.last_reported.tzinfo)
    if ambiguity == "unavailable":
        rig.set_power("unavailable")
    if ambiguity != "absent":
        level = {"below threshold": "24", "refreshed high": "25"}.get(ambiguity, "26")
        rig.set_power(level, restored=ambiguity == "restored")
        rig.hass.states.async_set(HEATING, "on")
    assert rig.attributes["temperature"] == 26
    assert rig.gateway._target_holds[3].timer is not None
    raw_events = len(rig.changes)
    rig.expire()
    assert rig.targets == [26, 26, 21]
    assert "reported_target_temperature" not in rig.attributes
    assert rig.sent == [COMMAND_26]
    assert len(rig.changes) == raw_events


@pytest.mark.parametrize("rig", [{
    CONF_BOILER_HEATING: COMBUSTION, CONF_BOILER_HEATING_STATE: "firing",
}], indirect=True)
@pytest.mark.parametrize("status", ["idle", "cooling"])
async def test_enum_combustion_requires_a_recognized_idle_baseline(rig: Rig, status: str) -> None:
    rig.hass.states.async_set(COMBUSTION, status, COMBUSTION_OPTIONS)
    await rig.confirm_and_revert()
    rig.hass.states.async_set(COMBUSTION, "firing", COMBUSTION_OPTIONS)
    rig.set_power("25")
    assert rig.gateway._target_holds[3].confirmed == (status == "idle")


async def test_evidence_during_command_watch_survives_until_older_report(rig: Rig) -> None:
    task = await rig.setpoint()
    rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26)
    await task
    rig.set_power("25")
    rig.hass.states.async_set(HEATING, "on")
    assert not rig.gateway._target_holds
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert rig.attributes["temperature"] == 26
    assert rig.attributes["target_hold"] == "confirmed"
    assert rig.attributes["hvac_action"] == "heating"
    assert rig.targets == [26, 26]


async def test_power_drop_needs_a_new_crossing_before_corroborating(rig: Rig) -> None:
    await rig.confirm_and_revert()
    rig.set_power("25")
    rig.set_power("24")
    rig.hass.states.async_set(HEATING, "on")
    assert rig.gateway._target_holds[3].timer is not None
    rig.set_power("25")
    assert rig.gateway._target_holds[3].confirmed


async def test_real_timer_republishes_exactly_once(rig: Rig) -> None:
    with patch.object(gateway_module, "TARGET_HOLD_SECONDS", 0.01):
        await rig.confirm_and_revert()
    await asyncio.sleep(0.03)
    assert rig.targets == [26, 26, 21]
    assert 3 not in rig.gateway._target_holds
    rig.set_power("25")
    rig.hass.states.async_set(HEATING, "on")
    assert rig.targets == [26, 26, 21]
    assert rig.sent == [COMMAND_26]
    assert len(rig.changes) == 2


async def test_evidence_received_after_deadline_cannot_confirm_a_hold(rig: Rig) -> None:
    await rig.confirm_and_revert()
    hold = rig.gateway._target_holds[3]
    assert hold.timer is not None
    loop = asyncio.get_running_loop()
    with patch.object(loop, "time", return_value=hold.timer.when()):
        rig.set_power("25")
        rig.hass.states.async_set(HEATING, "on")
        assert hold.timer is not None
    rig.expire()
    assert rig.targets == [26, 26, 21]


async def test_target_getter_keeps_hold_until_gateway_publishes_the_end(rig: Rig) -> None:
    await rig.confirm_and_revert()
    raw = rig.gateway.registry.get(ROOM_3)
    timer = rig.gateway._target_holds[3].timer
    assert raw is not None and timer is not None
    with patch.object(asyncio.get_running_loop(), "time", return_value=timer.when()):
        assert rig.gateway.held_target(raw) == 26
    rig.expire()
    assert rig.targets == [26, 26, 21]
    end = rig.states[-1].data["new_state"].attributes
    assert end["target_hold_end"] == "expired"
    assert "target_hold" not in end and "target_hold_until" not in end


async def test_confirmed_hold_uses_its_target_until_the_cap(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG", logger=LOGGER.name)
    before = datetime.now(UTC)
    await rig.confirm_and_revert()
    pending_until = datetime.fromisoformat(rig.attributes["target_hold_until"])
    assert rig.attributes["target_hold"] == "pending"
    assert pending_until.utcoffset() == timedelta(0)
    assert before <= pending_until - timedelta(seconds=60) <= datetime.now(UTC)

    rig.set_power("25")
    loop = asyncio.get_running_loop()
    before = datetime.now(UTC)
    before_loop = loop.time()
    rig.hass.states.async_set(HEATING, "on")
    hold = rig.gateway._target_holds[3]
    cap = hold.timer
    assert cap is not None
    assert before_loop <= cap.when() - 900 <= loop.time()
    confirmed = rig.states[-1].data["new_state"].attributes
    assert confirmed["target_hold"] == "confirmed"
    assert confirmed["hvac_action"] == "heating"
    until = datetime.fromisoformat(confirmed["target_hold_until"])
    assert until.utcoffset() == timedelta(0)
    assert before <= until - timedelta(seconds=900) <= datetime.now(UTC)

    rig.feed(frame(STATUS_21, current=26) + frame(WALLPAD_ACK_21, current=26))
    assert rig.attributes["target_hold"] == "confirmed"
    assert rig.attributes["temperature"] == 26
    assert rig.attributes["hvac_action"] == "idle"
    rig.expire()
    assert rig.targets == [26, 26, 26, 26, 21]
    assert rig.attributes["target_hold_end"] == "expired"
    assert "target_hold" not in rig.attributes and "target_hold_until" not in rig.attributes
    assert rig.attributes["hvac_action"] == "idle"
    stats = rig.gateway.thermostat_bus_stats
    assert (stats.target_holds_started, stats.target_holds_confirmed, stats.target_holds_expired) == (1, 1, 1)
    duration = f"{cap.when() - hold.started_at:.1f}초"
    assert any("(expired)" in record.getMessage() and duration in record.getMessage() for record in caplog.records)
    assert rig.sent == [COMMAND_26]
    assert len(rig.changes) == 2


@pytest.mark.parametrize(("end", "report", "after_deadline"), [
    ("adopted", STATUS_26 + WALLPAD_ACK_26, False),
    ("superseded", frame(STATUS_21, preset=1) + frame(WALLPAD_ACK_21, preset=1), False),
    ("expired", frame(STATUS_21, target=20) + frame(WALLPAD_ACK_21, target=20), True),
])
async def test_report_publishes_and_retains_hold_end_reason(
    rig: Rig, caplog: pytest.LogCaptureFixture, end: str, report: bytes, after_deadline: bool,
) -> None:
    caplog.set_level("DEBUG", logger=LOGGER.name)
    await rig.confirm_and_revert()
    hold = rig.gateway._target_holds[3]
    if end == "adopted":
        rig.set_power("25")
        rig.hass.states.async_set(HEATING, "on")
        assert rig.attributes["target_hold"] == "confirmed"
    if after_deadline:
        assert hold.timer is not None
        with patch.object(asyncio.get_running_loop(), "time", return_value=hold.timer.when() + 0.001):
            rig.feed(report)
    else:
        rig.feed(report)
    ended = rig.states[-1].data["new_state"].attributes
    assert ended["target_hold_end"] == end
    assert "target_hold" not in ended and "target_hold_until" not in ended
    assert "reported_target_temperature" not in ended
    assert getattr(rig.gateway.thermostat_bus_stats, f"target_holds_{end}") == 1
    assert sum(f"({end})" in record.getMessage() for record in caplog.records) == 1
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert rig.attributes["target_hold_end"] == end
    await rig.confirm_and_revert()
    assert "target_hold_end" not in rig.attributes


async def test_disconnect_clears_visible_end_and_logs_only_connection_end(
    rig: Rig, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger=LOGGER.name)
    await rig.confirm_and_revert()
    rig.expire()
    assert rig.attributes["target_hold_end"] == "expired"
    rig.connection.return_value = False
    rig.gateway._sync_connection_availability()
    rig.connection.return_value = True
    rig.gateway._sync_connection_availability()
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert "target_hold_end" not in rig.attributes
    await rig.confirm_and_revert()
    rig.connection.return_value = False
    rig.gateway._sync_connection_availability()
    rig.connection.return_value = True
    rig.gateway._sync_connection_availability()
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert "target_hold_end" not in rig.attributes
    assert rig.gateway.thermostat_bus_stats.target_holds_superseded == 1
    assert sum("(connection)" in record.getMessage() for record in caplog.records) == 1


@pytest.mark.parametrize("rig", [{}, {
    CONF_BOILER_HEATING: COMBUSTION, CONF_BOILER_HEATING_STATE: "연소",
}], ids=["binary", "status"], indirect=True)
async def test_on_change_sensors_and_older_confirmed_idle_room_allow_confirmation(rig: Rig) -> None:
    heating = rig.gateway.entry.data[CONF_BOILER_HEATING]
    options = {"options": ["대기", "연소"]}
    if heating == COMBUSTION:
        rig.hass.states.async_set(heating, "대기", options)
    for entity_id in (heating, HOT_WATER):
        state = rig.hass.states.get(entity_id)
        assert state is not None
        state.last_reported -= timedelta(minutes=10)
    rig.feed(frame(STATUS_21, source=2) + frame(WALLPAD_ACK_21, destination=2))
    sibling = type(ROOM_3)(ROOM_3.device_type, 2, ROOM_3.device_index, ROOM_3.sub_type)
    rig.gateway._primary_report_times[sibling.key] -= 200
    await rig.confirm_and_revert()
    rig.hass.states.async_set(HOT_WATER, "off", {"observed": True})
    rig.set_power("25")
    if heating == COMBUSTION:
        rig.hass.states.async_set(heating, "연소", options)
    else:
        rig.hass.states.async_set(heating, "on")
    assert rig.attributes["target_hold"] == "confirmed"


@pytest.mark.parametrize(("activity", "reason"), [
    ("baseline", "기준 상태에서 대기 중이 아님"),
    ("hot water", "온수 사용 중"),
    ("other room", "다른 방이 난방을 요청했거나 상태가 확인되지 않음"),
    ("stale power baseline", "마지막 보고에서 60초 이상 지남"),
    ("stale power watchdog", "마지막 보고에서 60초 이상 지남"),
    ("stale power record", "마지막 보고에서 60초 이상 지남"),
    ("no evidence", "난방 시작 미확인, 전력 상승 미확인"),
    ("late activity", "난방 시작 미확인, 전력 상승 미확인"),
    ("lost power", "난방 시작 확인, 전력 상승 확인 후 기준 미달"),
    ("early heating", "일치하는 보고 전에 난방이 시작됨"),
])
async def test_pending_expiry_logs_the_first_invalidation_or_missing_evidence(
    rig: Rig, caplog: pytest.LogCaptureFixture, activity: str, reason: str,
) -> None:
    caplog.set_level("DEBUG", logger=LOGGER.name)
    if activity == "baseline":
        rig.hass.states.async_set(HEATING, "on")
    if activity == "stale power baseline":
        power = rig.hass.states.get(POWER)
        assert power is not None
        power.last_reported -= timedelta(seconds=61)
    if activity == "early heating":
        task = await rig.setpoint()
        rig.hass.states.async_set(HEATING, "on")
        rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26)
        await task
        rig.feed(STATUS_21 + WALLPAD_ACK_21)
    else:
        await rig.confirm_and_revert()

    if activity == "hot water":
        rig.hass.states.async_set(HOT_WATER, "on")
        rig.feed(frame(STATUS_26, source=2))
    elif activity == "other room":
        rig.feed(frame(STATUS_26, source=2))
    elif activity in ("stale power watchdog", "stale power record"):
        power = rig.hass.states.get(POWER)
        assert power is not None
        power.last_reported -= timedelta(seconds=61)
        if activity == "stale power watchdog":
            timer = rig.gateway._boiler_freshness_timer
            assert timer is not None
            timer.cancel()
            rig.gateway._watch_boiler_freshness()
        else:
            rig.set_power("25")
    elif activity == "late activity":
        timer = rig.gateway._target_holds[3].timer
        assert timer is not None
        with patch.object(asyncio.get_running_loop(), "time", return_value=timer.when()):
            rig.hass.states.async_set(HEATING, "on")
            rig.set_power("25")
            rig.feed(frame(ACK_21, source=2) + frame(STATUS_26, source=2))
    elif activity == "lost power":
        rig.set_power("25")
        rig.set_power("24")
        rig.hass.states.async_set(HEATING, "on")
    elif activity == "no evidence":
        rig.set_power("11")
    assert rig.attributes["target_hold"] == "pending"
    rig.expire()
    messages = [record.getMessage() for record in caplog.records if "표시 유지 종료" in record.getMessage()]
    assert len(messages) == 1
    assert "(expired)" in messages[0] and reason in messages[0]


@pytest.mark.parametrize("elapsed", [0.0, 0.001], ids=["at deadline", "after deadline"])
@pytest.mark.parametrize("current", [23, 24], ids=["ambient change", "identical report"])
async def test_live_report_publishes_raw_once_when_hold_deadline_is_due(
    rig: Rig, elapsed: float, current: int,
) -> None:
    await rig.confirm_and_revert()
    hold = rig.gateway._target_holds[3]
    timer = hold.timer
    assert timer is not None
    raw = frame(STATUS_21, current=current)
    ack = frame(WALLPAD_ACK_21, current=current)
    with (
        patch.object(asyncio.get_running_loop(), "time", return_value=timer.when() + elapsed),
        patch.object(gateway_module, "async_dispatcher_send", wraps=gateway_module.async_dispatcher_send) as dispatch,
    ):
        rig.feed(raw + ack)
        assert rig.attributes["temperature"] == 21
        assert rig.attributes["current_temperature"] == current
        assert "reported_target_temperature" not in rig.attributes
        assert timer.cancelled()
        assert 3 not in rig.gateway._target_holds
        rig.gateway._expire_target_hold(3, hold)
        target_signal = rig.gateway.async_signal_target_updated(ROOM_3.unique_id)
        assert all(call.args[1] != target_signal for call in dispatch.call_args_list)
    assert rig.targets == [26, 26, 21]
    assert len(rig.changes) == 2
    assert rig.sent == [COMMAND_26]


@pytest.mark.parametrize("override", ["wallpad command", "thermostat ACK", "local write", "report"])
async def test_new_own_room_decision_immediately_replaces_the_overlay(rig: Rig, override: str) -> None:
    await rig.confirm_and_revert()
    # The two routine owned echoes may repeat without canceling the projection.
    rig.feed(COMMAND_26 + ACK_26 + WALLPAD_ACK_21)
    assert rig.attributes["temperature"] == 26
    raw_events = len(rig.changes)
    if override == "report":
        rig.feed(frame(STATUS_21, target=20))
        assert rig.attributes["temperature"] == 20
        assert len(rig.changes) == raw_events + 1
    else:
        task = None
        if override == "wallpad command":
            rig.feed(COMMAND_20)
        elif override == "thermostat ACK":
            rig.feed(frame(ACK_21, target=20))
        else:
            task = await rig.setpoint(20)
        assert rig.attributes["temperature"] == 21
        assert len(rig.changes) == raw_events
        if task is not None:
            rig.feed(frame(STATUS_21, target=20))
            await task
    assert "reported_target_temperature" not in rig.attributes
    assert 3 not in rig.gateway._target_holds


@pytest.mark.parametrize("seconds", [5.5, 8.5])
async def test_command_revert_follows_report_wait_plus_three_seconds(
    rig: Rig, caplog: pytest.LogCaptureFixture, seconds: float,
) -> None:
    caplog.set_level("DEBUG", logger=LOGGER.name)
    task = await rig.setpoint()
    started_at = rig.gateway._thermostat_writes[3].started_at
    rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26)
    await task
    with patch.object(asyncio.get_running_loop(), "time", return_value=started_at + seconds):
        rig.feed(STATUS_21 + WALLPAD_ACK_21)
    timely = seconds < 8.0
    assert ("target_hold" in rig.attributes) is timely
    assert rig.gateway.thermostat_bus_stats.command_reverts == int(timely)
    assert rig.targets == [26, 26 if timely else 21]
    assert sum("명령 후 되돌림" in record.getMessage() for record in caplog.records) == int(timely)
    assert sum("되돌림 보고가 감시 기한을 넘김" in record.getMessage() for record in caplog.records) == int(not timely)
    assert rig.sent == [COMMAND_26]


@pytest.mark.parametrize("phase", ["active transmission", "command watch", "target hold"])
async def test_identical_wallpad_command_is_unowned_after_four_seconds(rig: Rig, phase: str) -> None:
    gateway = rig.gateway
    task = await rig.setpoint()
    transmission = gateway._thermostat_writes[3]
    item = gateway._active_item
    assert item is not None
    loop = asyncio.get_running_loop()
    if phase == "active transmission":
        rig.feed(ACK_26)
        with patch.object(loop, "time", return_value=transmission.started_at + 4.5):
            assert transmission.command_ack is not None and not task.done()
            rig.feed(COMMAND_26)
            assert item.target_superseded
        with patch.object(loop, "time", return_value=transmission.started_at + 4.8):
            rig.feed(STATUS_26 + WALLPAD_ACK_26)
        await task
        revert_at = 5.5
    else:
        rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26)
        await task
        if phase == "target hold":
            rig.feed(STATUS_21 + WALLPAD_ACK_21)
            assert rig.attributes["target_hold"] == "pending"
        with patch.object(loop, "time", return_value=transmission.started_at + 6):
            rig.feed(COMMAND_26)
        if phase == "target hold":
            assert rig.attributes["target_hold_end"] == "superseded"
            assert gateway.thermostat_bus_stats.target_holds_superseded == 1
        revert_at = 7
    assert 3 not in gateway._command_watches
    with patch.object(loop, "time", return_value=transmission.started_at + revert_at):
        rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert rig.attributes["temperature"] == 21
    assert "target_hold" not in rig.attributes
    assert rig.sent == [COMMAND_26]


async def test_retry_after_four_seconds_cannot_start_hold_inside_revert_watch(rig: Rig) -> None:
    gateway = rig.gateway
    gateway.ack_wait = 0.02
    loop = asyncio.get_running_loop()
    real_time = loop.time
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        watch = gateway._command_watches[3]
        started_at = gateway._thermostat_writes[3].started_at
        offset = started_at + 4.5 - real_time()
        with patch.object(loop, "time", side_effect=lambda: real_time() + offset):
            async with asyncio.timeout(1):
                assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
            assert started_at + 4 < gateway._thermostat_writes[3].started_at < watch.deadline
            rig.feed(frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
            await task
    assert rig.targets == [26, 21]
    assert gateway.thermostat_bus_stats.target_holds_started == 0


@pytest.mark.parametrize(("failure", "reason"), [
    ("current temperature", "현재 온도가 이전 희망온도 이상, 명령 온도 미만 범위를 벗어남"),
    ("retransmitted report", "재전송된 상태 보고"),
    ("write draining", "명령 송신 처리 중"),
])
async def test_skipped_hold_logs_one_reason(
    rig: Rig, caplog: pytest.LogCaptureFixture, failure: str, reason: str,
) -> None:
    caplog.set_level("DEBUG", logger=LOGGER.name)
    if failure == "write draining":
        rig.send_block = asyncio.Event()
    task = await rig.setpoint()
    raw, raw_ack = STATUS_21, WALLPAD_ACK_21
    if failure == "current temperature":
        raw = frame(raw, current=26)
        raw_ack = frame(raw_ack, current=26)
    elif failure == "retransmitted report":
        raw = frame(raw, sequence=0xBD)
    rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26 + raw + raw_ack)
    if rig.send_block is not None:
        rig.send_block.set()
    await task
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    messages = [record.getMessage() for record in caplog.records if "표시 유지 시작 안 함" in record.getMessage()]
    assert len(messages) == 1 and reason in messages[0]
    assert rig.attributes["temperature"] == 21
    assert rig.gateway.thermostat_bus_stats.target_holds_started == 0
    assert rig.sent == [COMMAND_26]


async def test_late_readback_with_both_exact_acks_and_same_batch_reversion_fails(rig: Rig) -> None:
    gateway = rig.gateway
    gateway.ack_wait = 0.01
    gateway.report_wait = 0.02
    task = await rig.setpoint()
    transmission = gateway._thermostat_writes[3]
    loop = asyncio.get_running_loop()
    with patch.object(loop, "time", return_value=transmission.started_at + 0.005):
        rig.feed(ACK_26)
    with patch.object(loop, "time", return_value=transmission.started_at + 0.03):
        rig.feed(STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
    with pytest.raises(HomeAssistantError):
        await task
    assert rig.targets == [26, 21]
    assert not gateway._target_holds
    assert gateway.thermostat_bus_stats.command_reverts == 1


async def test_timely_same_batch_reversion_is_held_without_waiting_for_sender(rig: Rig) -> None:
    task = await rig.setpoint()
    rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
    assert rig.targets == [26, 26]
    await task
    assert rig.gateway._target_holds[3].timer is not None
    rig.feed(QUERY_ACK_03)
    assert rig.attributes["temperature"] == 26
    assert rig.targets == [26, 26]
    assert rig.sent == [COMMAND_26]


@pytest.mark.parametrize("exact_retry_ack", [True, False])
async def test_retry_needs_its_own_exact_ack_even_when_an_older_echo_arrives(
    rig: Rig, exact_retry_ack: bool,
) -> None:
    rig.gateway.ack_wait = 0.02
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        ack = frame(ACK_26, sequence=0xDD) if exact_retry_ack else b""
        rig.feed(ACK_26 + ack + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
        await task
    assert rig.targets == [26, 26 if exact_retry_ack else 21]
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


async def test_an_older_service_retry_cannot_rearm_after_an_external_own_room_command(
    rig: Rig,
) -> None:
    rig.gateway.ack_wait = 0.02
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        rig.feed(COMMAND_20)
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        rig.feed(
            frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21
        )
        await task
    assert rig.targets == [26, 21]
    assert not rig.gateway._target_holds


@pytest.mark.parametrize(("sequence", "raw_target"), [(0xBC, 22), (0xBD, 21)])
async def test_retry_after_unqualified_report_cannot_restore_projection(
    rig: Rig, sequence: int, raw_target: int,
) -> None:
    rig.gateway.ack_wait = 0.02
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        rig.feed(
            frame(STATUS_21, target=raw_target, sequence=sequence)
            + frame(WALLPAD_ACK_21, target=raw_target, sequence=0xD0 | (sequence & 0x0F))
        )
        assert rig.attributes["temperature"] == raw_target
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        rig.feed(
            frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26
            + frame(STATUS_21, target=raw_target) + frame(WALLPAD_ACK_21, target=raw_target)
        )
        await task
    assert rig.targets[-2:] == [26, raw_target]
    assert "reported_target_temperature" not in rig.attributes
    assert not rig.gateway._target_holds
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


@pytest.mark.parametrize("rig", [
    {"initial": frame(STATUS_21, mode=0) + frame(WALLPAD_ACK_21, mode=0)},
    {"initial": frame(STATUS_21, preset=1) + frame(WALLPAD_ACK_21, preset=1)},
], ids=["initial OFF", "initial AWAY"], indirect=True)
async def test_retry_cannot_acquire_eligibility_from_changed_first_preimage(rig: Rig) -> None:
    rig.gateway.ack_wait = 0.02
    raw = frame(STATUS_21, target=22)
    raw_ack = frame(WALLPAD_ACK_21, target=22)
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        assert 3 in rig.gateway._command_watches
        rig.feed(raw + raw_ack)
        assert rig.attributes["temperature"] == 22
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        rig.feed(frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + raw + raw_ack)
        await task
    assert rig.targets[-2:] == [26, 22]
    assert "reported_target_temperature" not in rig.attributes
    assert not rig.gateway._target_holds
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


@pytest.mark.parametrize("rig", [{"initial": STATUS_21}], indirect=True)
async def test_retry_cannot_acquire_eligibility_after_first_attempt_without_a_watch(rig: Rig) -> None:
    rig.gateway.ack_wait = 0.02
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        assert 3 not in rig.gateway._command_watches
        assert not rig.gateway.thermostat_bus_stats.ack_seen
        rig.feed(WALLPAD_ACK_21)
        assert rig.gateway.thermostat_bus_stats.ack_seen
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        rig.feed(frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
        await task
    assert rig.targets == [26, 21]
    assert "reported_target_temperature" not in rig.attributes
    assert not rig.gateway._target_holds
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


async def test_retry_cannot_acquire_eligibility_after_first_unconfirmed_attempt(rig: Rig) -> None:
    rig.connection.return_value = False
    rig.gateway._sync_connection_availability()
    rig.connection.return_value = True
    rig.gateway._sync_connection_availability()
    rig.states.clear()
    rig.gateway.ack_wait = 0.02
    assert not rig.gateway.is_device_state_confirmed(ROOM_3)
    raw = frame(STATUS_21, target=22)
    raw_ack = frame(WALLPAD_ACK_21, target=22)
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        assert 3 not in rig.gateway._command_watches
        rig.feed(raw + raw_ack)
        assert rig.gateway.is_device_state_confirmed(ROOM_3)
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        rig.feed(frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + raw + raw_ack)
        await task
    assert rig.targets == [22, 26, 22]
    assert "reported_target_temperature" not in rig.attributes
    assert not rig.gateway._target_holds
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


@pytest.mark.parametrize("loss", ["expiry", "removal"])
async def test_retry_after_watch_loss_cannot_overlook_untracked_reports(rig: Rig, loss: str) -> None:
    rig.gateway.ack_wait = 0.02
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        watch = rig.gateway._command_watches[3]
        assert watch.target_eligible
        if loss == "expiry":
            watch.deadline = asyncio.get_running_loop().time()
        else:
            del rig.gateway._command_watches[3]
        rig.feed(frame(STATUS_21, target=22) + frame(WALLPAD_ACK_21, target=22))
        assert 3 not in rig.gateway._command_watches
        assert rig.attributes["temperature"] == 22
        rig.feed(STATUS_21 + WALLPAD_ACK_21)
        assert rig.attributes["temperature"] == 21
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        rig.feed(frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
        await task
    assert rig.targets == [22, 21, 26, 21]
    assert "reported_target_temperature" not in rig.attributes
    assert not rig.gateway._target_holds
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


@pytest.mark.parametrize("discard_by_ack", [False, True], ids=["retained-expired", "ordinary-wallpad-ack"])
async def test_quiet_retry_after_watch_expiry_returns_raw_target(rig: Rig, discard_by_ack: bool) -> None:
    gateway = rig.gateway
    gateway.ack_wait = 0.02
    loop = asyncio.get_running_loop()
    real_time = loop.time
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        watch = gateway._command_watches[3]
        item = gateway._active_item
        assert item is not None and watch.item is item and watch.target_eligible
        assert watch.confirmed_report is None
        offset = watch.deadline - real_time()
        assert offset > 0
        with patch.object(loop, "time", side_effect=lambda: real_time() + offset):
            assert loop.time() >= watch.deadline
            if discard_by_ack:
                rig.feed(WALLPAD_ACK_21)
                assert 3 not in gateway._command_watches
            else:
                assert gateway._command_watches[3] is watch
            assert rig.targets == []
            assert rig.sent == [COMMAND_26]
            async with asyncio.timeout(1):
                assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
            rig.feed(frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
            await task
    assert item.future.result() is True
    assert rig.targets == [26, 21]
    assert "reported_target_temperature" not in rig.attributes
    assert not gateway._target_holds
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


async def test_retry_cannot_rearm_when_bd_report_expires_watch_during_dispatch(rig: Rig) -> None:
    gateway = rig.gateway
    gateway.ack_wait = 0.02
    loop = asyncio.get_running_loop()
    dispatch = gateway_module.async_dispatcher_send
    live_signal = gateway.async_signal_device_updated(ROOM_3.unique_id)

    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        watch = gateway._command_watches[3]
        assert watch.target_eligible and watch.confirmed_report is None
        watch.deadline = loop.time() + 0.001
        now = watch.deadline - 0.0005

        def cross_deadline(hass: HomeAssistant, signal: str, *args: Any) -> None:
            nonlocal now
            dispatch(hass, signal, *args)
            if signal == live_signal:
                assert now < watch.deadline
                assert gateway._command_watches.get(3) is watch
                now = watch.deadline

        with (
            patch.object(loop, "time", side_effect=lambda: now),
            patch.object(gateway_module, "async_dispatcher_send", side_effect=cross_deadline),
        ):
            rig.feed(frame(STATUS_21, sequence=0xBD, current=23))
            assert now == watch.deadline
            assert 3 not in gateway._command_watches
        rig.feed(frame(WALLPAD_ACK_21, sequence=0xDD, current=23))
        assert rig.attributes["current_temperature"] == 23
        assert rig.attributes["temperature"] == 21

        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        rig.feed(frame(ACK_26, sequence=0xDD) + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
        await task
    assert rig.targets == [21, 26, 21]
    assert "reported_target_temperature" not in rig.attributes
    assert not gateway._target_holds
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


async def test_exact_retry_ack_accepts_trailing_bytes_outside_command_identity(rig: Rig) -> None:
    rig.gateway.ack_wait = 0.02
    with patch.object(gateway_module, "SEND_RETRY_GAP", 0.001):
        task = await rig.setpoint()
        async with asyncio.timeout(1):
            assert await rig.writes.get() == frame(COMMAND_26, sequence=0xBD)
        ack = frame(ACK_26, sequence=0xDD, other=1)
        rig.feed(ack + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
        await task
    assert rig.targets == [26, 26]
    assert rig.attributes["reported_target_temperature"] == 21
    assert rig.sent == [COMMAND_26, frame(COMMAND_26, sequence=0xBD)]


@pytest.mark.parametrize("invalid", [
    "wrong ACK sequence", "wrong ACK command payload", "wrong wallpad ACK", "BD old report", "send in progress",
])
async def test_unqualified_old_reports_cannot_rearm_after_publishing_raw(rig: Rig, invalid: str) -> None:
    if invalid == "send in progress":
        rig.send_block = asyncio.Event()
    task = await rig.setpoint()
    ack = {
        "wrong ACK sequence": frame(ACK_26, sequence=0xDD),
        "wrong ACK command payload": frame(ACK_26, target=25),
    }.get(invalid, ACK_26)
    wallpad_ack = frame(WALLPAD_ACK_26, sequence=0xDD) if invalid == "wrong wallpad ACK" else WALLPAD_ACK_26
    old = frame(STATUS_21, sequence=0xBD) if invalid == "BD old report" else STATUS_21
    rig.feed(ack + STATUS_26 + wallpad_ack + old + WALLPAD_ACK_21)
    if rig.send_block is not None:
        rig.send_block.set()
    await task
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert rig.targets == [26, 21]
    assert not rig.gateway._target_holds
    assert rig.sent == [COMMAND_26]


@pytest.mark.parametrize("rig", [{CONF_BOILER_TARGET_HOLD: False}], indirect=True)
async def test_legacy_projection_and_wire_without_opt_in(rig: Rig) -> None:
    task = await rig.setpoint()
    rig.feed(ACK_26 + STATUS_26 + WALLPAD_ACK_26 + STATUS_21 + WALLPAD_ACK_21)
    await task
    assert rig.targets == [26, 21]
    assert rig.sent == [COMMAND_26]
    assert rig.gateway._boiler_unsubscribe is None


async def test_disconnect_drops_pending_projection_and_timer(rig: Rig) -> None:
    await rig.confirm_and_revert()
    timer = rig.gateway._target_holds[3].timer
    assert timer is not None
    rig.connection.return_value = False
    rig.gateway._sync_connection_availability()
    assert timer.cancelled()
    assert not rig.gateway._target_holds
    rig.connection.return_value = True
    rig.gateway._sync_connection_availability()
    rig.feed(STATUS_21 + WALLPAD_ACK_21)
    assert rig.attributes["temperature"] == 21
    assert "reported_target_temperature" not in rig.attributes


async def test_unload_cancels_pending_hold_timer_and_late_callback(rig: Rig) -> None:
    await rig.confirm_and_revert()
    hold = rig.gateway._target_holds[3]
    timer = hold.timer
    assert timer is not None
    assert await rig.hass.config_entries.async_unload(rig.gateway.entry.entry_id)
    assert timer.cancelled()
    assert not rig.gateway._target_holds
    assert rig.gateway._boiler_unsubscribe is None
    with (
        patch.object(asyncio.get_running_loop(), "time", return_value=timer.when()),
        patch.object(gateway_module, "async_dispatcher_send") as dispatch,
    ):
        rig.gateway._expire_target_hold(3, hold)
        rig.set_power("25")
        rig.hass.states.async_set(HEATING, "on")
        dispatch.assert_not_called()
    assert rig.sent == [COMMAND_26]
