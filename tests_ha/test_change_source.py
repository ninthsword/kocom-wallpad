"""Thermostat change sources through a real entry with a patched transport."""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from _ha_test_compat import MockConfigEntry, MockUser
from homeassistant.components.climate.const import PRESET_AWAY, PRESET_NONE, HVACMode
from homeassistant.const import Platform
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.translation import async_get_translations

from custom_components.kocom_wallpad import controller as kocom_controller
from custom_components.kocom_wallpad import logbook as kocom_logbook
from custom_components.kocom_wallpad.const import (
    DOMAIN,
    EVENT_THERMOSTAT_CHANGED,
    DeviceType,
    SubType,
)
from custom_components.kocom_wallpad.gateway import KocomGateway
from custom_components.kocom_wallpad.models import DeviceKey
from custom_components.kocom_wallpad.transport import AsyncConnection

# Frames observed on 2026-10-23 (room 03), byte for byte.
COMMAND_21 = bytes.fromhex("aa5530bc00360301000011001500000000004c0d0d")
ACK_21 = bytes.fromhex("aa5530dc00010036030011001500000000006c0d0d")
STATUS_21 = bytes.fromhex("aa5530bc0001003603001100150018000000640d0d")
WALLPAD_ACK_21 = bytes.fromhex("aa5530dc0036030100001100150018000000840d0d")
COMMAND_20 = bytes.fromhex("aa5530bc00360301000011001400000000004b0d0d")
ACK_20 = bytes.fromhex("aa5530dc00010036030011001400000000006b0d0d")
STATUS_20 = bytes.fromhex("aa5530bc0001003603001100140018000000630d0d")
WALLPAD_ACK_20 = bytes.fromhex("aa5530dc0036030100001100140018000000830d0d")
QUERY_03 = bytes.fromhex("aa5530bc00360301003a0000000000000000600d0d")
QUERY_ACK_03 = bytes.fromhex("aa5530dc00010036033a0000000000000000800d0d")

WALLPAD_TO_21 = COMMAND_21 + ACK_21 + STATUS_21 + WALLPAD_ACK_21
WALLPAD_TO_20 = COMMAND_20 + ACK_20 + STATUS_20 + WALLPAD_ACK_20
ROOM_3 = DeviceKey(DeviceType.THERMOSTAT, 3, 0, SubType.NONE)


async def test_gateway_update_signals_are_host_scoped(hass: HomeAssistant) -> None:
    first = KocomGateway(hass, MockConfigEntry(domain=DOMAIN), "first", 1)
    second = KocomGateway(hass, MockConfigEntry(domain=DOMAIN), "second", 1)
    received: list[str] = []

    @callback
    def record(value: str) -> None:
        received.append(value)

    for local, remote in (
        (first.async_signal_device_updated, second.async_signal_device_updated),
        (first.async_signal_target_updated, second.async_signal_target_updated),
    ):
        received.clear()
        unsubscribe = async_dispatcher_connect(hass, local(ROOM_3.unique_id), record)
        try:
            async_dispatcher_send(hass, remote(ROOM_3.unique_id), "remote")
            async_dispatcher_send(hass, local(ROOM_3.unique_id), "local")
            await hass.async_block_till_done()
            assert received == ["local"]
        finally:
            unsubscribe()


class Wallpad:
    """A loaded entry whose transport answers the observed frames."""

    def __init__(self, hass: HomeAssistant, gateway: KocomGateway, entity_id: str) -> None:
        self.hass = hass
        self.gateway = gateway
        self.entity_id = entity_id
        self.connected: Any = None
        self.replies: dict[bytes, bytes] = {}
        self.sent: list[bytes] = []
        self.events: list[Event] = []
        self.state_changes: list[Event] = []

    def feed(self, data: bytes) -> None:
        self.gateway.controller.feed(data)

    @property
    def last_status(self) -> bytes:
        state = self.gateway.registry.get(ROOM_3)
        assert state is not None and isinstance(state.state, dict)
        return STATUS_21 if state.state["target_temp"] == 21.0 else STATUS_20


@pytest.fixture
async def wallpad(hass: HomeAssistant) -> AsyncIterator[Wallpad]:
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899})
    entry.add_to_hass(hass)
    replies = {
        COMMAND_21: ACK_21 + STATUS_21 + WALLPAD_ACK_21,
        COMMAND_20: ACK_20 + STATUS_20 + WALLPAD_ACK_20,
    }
    holder: list[Wallpad] = []

    async def start(gateway: KocomGateway) -> None:
        gateway._sync_connection_availability()
        gateway._task_sender = hass.async_create_background_task(
            gateway._sender_loop(), "kocom test sender"
        )
        gateway.controller.feed(STATUS_20 + WALLPAD_ACK_20)

    async def send(_conn: AsyncConnection, data: bytes) -> int:
        current = holder[0]
        current.sent.append(data)
        if data == QUERY_03:
            # A bootstrap query is answered with the unchanged report.
            current.feed(QUERY_ACK_03 + current.last_status + WALLPAD_ACK_20)
        elif reply := current.replies.get(data):
            current.feed(reply)
        return len(data)

    with (
        patch.object(KocomGateway, "async_start", start),
        patch.object(KocomGateway, "async_get_entity_registry", new=AsyncMock()),
        patch.object(AsyncConnection, "_is_connected", return_value=True) as connected,
        patch.object(AsyncConnection, "open", new=AsyncMock()),
        patch.object(AsyncConnection, "close", new=AsyncMock()),
        patch.object(AsyncConnection, "idle_since", return_value=99.0),
        patch.object(AsyncConnection, "send", send),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        gateway = next(iter(entry.runtime_data.running.values()))
        entity_id = er.async_get(hass).async_get_entity_id(
            Platform.CLIMATE, DOMAIN, f"{ROOM_3.unique_id}:wallpad.invalid"
        )
        assert entity_id is not None
        current = Wallpad(hass, gateway, entity_id)
        current.connected = connected
        current.replies = replies
        holder.append(current)

        @callback
        def changed(event: Event) -> None:
            current.events.append(event)

        @callback
        def state_changed(event: Event) -> None:
            if event.data["entity_id"] == entity_id:
                current.state_changes.append(event)

        remove = [
            hass.bus.async_listen(EVENT_THERMOSTAT_CHANGED, changed),
            hass.bus.async_listen("state_changed", state_changed),
        ]
        try:
            yield current
        finally:
            for unsubscribe in remove:
                unsubscribe()
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


Describer = Callable[[Event], dict[str, Any]]


@pytest.mark.asyncio
async def test_attributes_events_and_translations(hass: HomeAssistant, wallpad: Wallpad) -> None:
    for language, label in (
        ("ko", "단말기가 보고한 희망온도"),
        ("en", "Reported target temperature"),
    ):
        translated = await async_get_translations(hass, language, "entity", {DOMAIN})
        assert translated[
            f"component.{DOMAIN}.entity.climate.thermostat.state_attributes.reported_target_temperature.name"
        ] == label
    before = hass.states.get(wallpad.entity_id)
    assert before is not None and before.state == "heat"
    assert before.attributes["physical_state_confirmed"] is True
    assert "change_source" not in before.attributes
    assert "change_time" not in before.attributes

    wallpad.feed(STATUS_21 + WALLPAD_ACK_21)
    await hass.async_block_till_done()
    after = hass.states.get(wallpad.entity_id)
    assert after is not None
    assert after.attributes["temperature"] == 21
    assert after.attributes["change_source"] == "device"
    change_time = after.attributes["change_time"]
    assert isinstance(change_time, datetime) and change_time.utcoffset() == UTC.utcoffset(None)
    assert after.attributes["physical_state_confirmed"] is True
    assert [event.data for event in wallpad.events] == [
        {
            "entity_id": wallpad.entity_id,
            "source": "device",
            "changes": {"target_temperature": {"old": 20.0, "new": 21.0}},
        }
    ]

    wallpad.feed(WALLPAD_TO_20)
    await hass.async_block_till_done()
    changed = hass.states.get(wallpad.entity_id)
    assert changed is not None and changed.attributes["change_source"] == "wallpad"
    assert [event.data["source"] for event in wallpad.events] == ["device", "wallpad"]
    assert wallpad.events[1].data["changes"] == {
        "target_temperature": {"old": 21.0, "new": 20.0}
    }

    for language, names in (
        ("ko", ("변경 주체", "변경 시각", ("통합", "월패드", "단말기", "알 수 없음"))),
        ("en", ("Change source", "Change time", ("Integration", "Wallpad", "Thermostat", "Unknown"))),
    ):
        strings = await async_get_translations(hass, language, "entity", [DOMAIN])
        prefix = f"component.{DOMAIN}.entity.climate.thermostat.state_attributes"
        assert strings[f"{prefix}.change_source.name"] == names[0]
        assert strings[f"{prefix}.change_time.name"] == names[1]
        assert [
            strings[f"{prefix}.change_source.state.{source}"]
            for source in ("integration", "wallpad", "device", "unknown")
        ] == list(names[2])


@pytest.mark.asyncio
async def test_logbook_description(hass: HomeAssistant, wallpad: Wallpad) -> None:
    hass.config.language = "ko"
    described: dict[tuple[str, str], Describer] = {}

    def collect(domain: str, event_type: str, describe: Describer) -> None:
        described[(domain, event_type)] = describe

    kocom_logbook.async_describe_events(hass, collect)
    describe = described[(DOMAIN, EVENT_THERMOSTAT_CHANGED)]

    wallpad.feed(WALLPAD_TO_21)
    await hass.async_block_till_done()
    entry = describe(wallpad.events[0])
    assert entry["message"] == "희망온도 20 → 21 °C (월패드에서 변경)"
    hass.config.language = "en"
    assert describe(wallpad.events[0])["message"] == "Target 20 → 21 °C (changed by wallpad)"
    assert entry["entity_id"] == wallpad.entity_id

    examples = (
        ("device", {"hvac_mode": {"old": "off", "new": "heat"}, "preset_mode": {"old": "away", "new": "none"}},
         "난방 켜짐, 외출 해제 (단말기에서 변경)", "Heating turned on, Away mode cleared (changed by thermostat)"),
        ("integration", {"preset_mode": {"old": "none", "new": "away"}, "target_temperature": {"old": 22.0, "new": 23.0}},
         "희망온도 22 → 23 °C, 외출 설정 (통합에서 변경)", "Target 22 → 23 °C, Away mode set (changed by integration)"),
        ("unknown", {"hvac_mode": {"old": "heat", "new": "off"}}, "난방 꺼짐 (변경 주체 알 수 없음)", "Heating turned off (changed by unknown)"),
    )
    for source, changes, message, english in examples:
        event: Event = Event(
            EVENT_THERMOSTAT_CHANGED,
            {"entity_id": wallpad.entity_id, "source": source, "changes": changes},
        )
        hass.config.language = "en"
        assert describe(event)["message"] == english
        hass.config.language = "ko"
        entry = describe(event)
        assert entry["message"] == message
        assert entry["entity_id"] == wallpad.entity_id


@pytest.mark.asyncio
async def test_service_call_context_then_wallpad_change(
    hass: HomeAssistant, wallpad: Wallpad, hass_admin_user: MockUser
) -> None:
    user_id = hass_admin_user.id
    user_context = Context(user_id=user_id)
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": wallpad.entity_id, "temperature": 21},
        blocking=True,
        context=user_context,
    )
    await hass.async_block_till_done()
    assert wallpad.sent == [COMMAND_21]
    assert len(wallpad.events) == 1
    integration = wallpad.events[0]
    assert integration.data["source"] == "integration"
    assert integration.context.user_id == user_id
    assert integration.context.id == user_context.id
    state = hass.states.get(wallpad.entity_id)
    assert state is not None and state.attributes["change_source"] == "integration"
    assert state.context.user_id == user_id
    assert wallpad.state_changes[-1].context.user_id == user_id

    # Within 5 seconds of that call, a wallpad change gets its own context.
    wallpad.feed(WALLPAD_TO_20)
    await hass.async_block_till_done()
    assert len(wallpad.events) == 2
    elsewhere = wallpad.events[1]
    assert elsewhere.data["source"] == "wallpad"
    assert elsewhere.context.user_id is None
    assert elsewhere.context.parent_id is None
    assert elsewhere.context.id != user_context.id
    state = hass.states.get(wallpad.entity_id)
    assert state is not None and state.attributes["change_source"] == "wallpad"
    assert state.context.id == elsewhere.context.id
    assert state.context.user_id is None


@pytest.mark.asyncio
async def test_connection_change_repeats_no_label(hass: HomeAssistant, wallpad: Wallpad) -> None:
    wallpad.feed(WALLPAD_TO_21)
    await hass.async_block_till_done()
    labelled = hass.states.get(wallpad.entity_id)
    assert labelled is not None
    attributes = (labelled.attributes["change_source"], labelled.attributes["change_time"])
    assert len(wallpad.events) == 1

    wallpad.connected.return_value = False
    wallpad.gateway._sync_connection_availability()
    await hass.async_block_till_done()
    wallpad.connected.return_value = True
    wallpad.gateway._sync_connection_availability()
    # The bootstrap query runs on the background sender; wait for its answer.
    for _ in range(200):
        if wallpad.gateway.is_device_state_confirmed(ROOM_3):
            break
        await asyncio.sleep(0.01)
    await hass.async_block_till_done()
    assert QUERY_03 in wallpad.sent

    after = hass.states.get(wallpad.entity_id)
    assert after is not None and after.state == "heat"
    assert after.attributes["physical_state_confirmed"] is True
    assert (after.attributes["change_source"], after.attributes["change_time"]) == attributes
    assert len(wallpad.events) == 1


def _room_3(code: int, payload: bytes, *, to_wallpad: bool) -> bytes:
    addresses = b"\x01\x00\x36\x03" if to_wallpad else b"\x36\x03\x01\x00"
    body = bytes((0x30, code, 0x00)) + addresses + b"\x00" + payload
    return b"\xaa\x55" + body + bytes((sum(body) % 256,)) + b"\x0d\x0d"


def _report(target: int, *, away: bool = False) -> bytes:
    """Return a room 3 status report and the wallpad's acknowledgement of it."""
    payload = bytes((0x11, int(away), target, 0x00, 0x18, 0x00, 0x00, 0x00))
    return _room_3(0xBC, payload, to_wallpad=True) + _room_3(0xDC, payload, to_wallpad=False)


def _thermostat_ack(command: bytes) -> bytes:
    """Return the thermostat's acknowledgement of a written command."""
    return _room_3(0xD0 | command[3] & 0x0F, command[10:18], to_wallpad=True)


class _Clock:
    """Shift the controller's clock; the gateway keeps the real loop clock."""

    def __init__(self) -> None:
        self.shift = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.shift


@pytest.fixture
def clock() -> Iterator[_Clock]:
    shifted = _Clock()
    with patch.object(kocom_controller, "time", SimpleNamespace(monotonic=shifted.monotonic)):
        yield shifted


async def _sent(wallpad: Wallpad, count: int) -> bytes:
    for _ in range(500):
        if len(wallpad.sent) >= count:
            return wallpad.sent[count - 1]
        await asyncio.sleep(0.01)
    raise AssertionError(f"{count} frames were not written")


def _call(
    hass: HomeAssistant, wallpad: Wallpad, service: str, data: dict[str, Any], context: Context
) -> asyncio.Task[None]:
    async def call() -> None:
        with contextlib.suppress(HomeAssistantError):
            await hass.services.async_call(
                "climate", service, {"entity_id": wallpad.entity_id, **data},
                blocking=True, context=context,
            )

    return asyncio.create_task(call())


async def _finish(hass: HomeAssistant, task: asyncio.Task[None], *, settles: bool) -> None:
    if settles:
        await asyncio.wait_for(task, timeout=2.0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()


async def _labelled_report(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, user_context: Context,
    *, delay: float, report: bytes, between: bytes = b"", service: str = "set_temperature",
    data: dict[str, Any] | None = None, settles: bool = True,
) -> Event:
    wallpad.replies = {}
    events = len(wallpad.events)
    task = _call(hass, wallpad, service, data or {"temperature": 21}, user_context)
    command = await _sent(wallpad, len(wallpad.sent) + 1)
    wallpad.feed(_thermostat_ack(command) + between)
    clock.shift += delay
    wallpad.feed(report)
    await _finish(hass, task, settles=settles)
    assert len(wallpad.events) == events + 1
    return wallpad.events[-1]


@pytest.mark.asyncio
async def test_commanded_report_within_report_wait_is_labelled_integration(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, hass_admin_user: MockUser
) -> None:
    user_context = Context(user_id=hass_admin_user.id)
    event = await _labelled_report(hass, wallpad, clock, user_context, delay=4.5, report=_report(21))
    assert event.data["source"] == "integration"
    assert event.context.id == user_context.id
    assert event.context.user_id == hass_admin_user.id
    state = hass.states.get(wallpad.entity_id)
    assert state is not None and state.attributes["change_source"] == "integration"
    assert state.context.id == user_context.id


@pytest.mark.asyncio
async def test_report_with_other_settings_keeps_the_base_label(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, hass_admin_user: MockUser
) -> None:
    user_context = Context(user_id=hass_admin_user.id)
    event = await _labelled_report(
        hass, wallpad, clock, user_context, delay=2.5, report=_report(22), settles=False
    )
    assert event.data["source"] == "device"
    assert event.context.id != user_context.id
    assert event.context.user_id is None


@pytest.mark.asyncio
async def test_commanded_report_after_report_wait_keeps_the_base_label(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, hass_admin_user: MockUser
) -> None:
    user_context = Context(user_id=hass_admin_user.id)
    event = await _labelled_report(hass, wallpad, clock, user_context, delay=5.5, report=_report(21))
    assert event.data["source"] == "device"
    assert event.context.id != user_context.id
    assert event.context.user_id is None


@pytest.mark.asyncio
async def test_received_wallpad_command_in_between_keeps_the_base_label(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, hass_admin_user: MockUser
) -> None:
    user_context = Context(user_id=hass_admin_user.id)
    event = await _labelled_report(
        hass, wallpad, clock, user_context, delay=2.5, report=_report(21), between=COMMAND_20
    )
    assert event.data["source"] == "device"
    assert event.context.id != user_context.id


@pytest.mark.asyncio
async def test_own_command_echo_in_between_keeps_the_integration_label(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, hass_admin_user: MockUser
) -> None:
    user_context = Context(user_id=hass_admin_user.id)
    event = await _labelled_report(
        hass, wallpad, clock, user_context, delay=2.5, report=_report(21), between=COMMAND_21
    )
    assert wallpad.sent[-1] == COMMAND_21
    assert event.data["source"] == "integration"
    assert event.context.id == user_context.id


@pytest.mark.asyncio
async def test_away_command_report_with_own_away_target_is_labelled_integration(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, hass_admin_user: MockUser
) -> None:
    user_context = Context(user_id=hass_admin_user.id)
    event = await _labelled_report(
        hass, wallpad, clock, user_context, delay=2.5, report=_report(15, away=True),
        service="set_preset_mode", data={"preset_mode": PRESET_AWAY},
    )
    assert wallpad.sent[-1][12] == 0
    assert event.data["source"] == "integration"
    assert event.context.id == user_context.id


@pytest.mark.asyncio
async def test_panel_away_exit_to_another_target_keeps_the_base_restore(
    hass: HomeAssistant, wallpad: Wallpad, clock: _Clock, hass_admin_user: MockUser
) -> None:
    controller = wallpad.gateway.controller
    wallpad.feed(_report(15, away=True))
    await hass.async_block_till_done()
    assert controller.home_target(3) == 20.0
    user_context = Context(user_id=hass_admin_user.id)
    with patch.object(wallpad.gateway, "queue_thermostat_restore") as queue_restore:
        event = await _labelled_report(
            hass, wallpad, clock, user_context, delay=2.5, report=_report(22), settles=False
        )
    assert wallpad.sent[-1][10:13] == bytes((0x11, 0x00, 21))
    assert event.data["source"] == "device"
    assert event.data["changes"]["target_temperature"] == {"old": 15.0, "new": 22.0}
    queue_restore.assert_called_once_with(ROOM_3, 20.0, controller._restore_sequence)
    assert controller.is_restore_pending(3, controller._restore_sequence)
    assert controller._pending_restores[3][1] == (HVACMode.HEAT, PRESET_NONE, 22.0)
    assert controller.home_target(3) == 20.0
