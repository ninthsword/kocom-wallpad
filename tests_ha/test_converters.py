"""Several converters of one wallpad through the real flow manager, platforms and registries."""

import asyncio
import json
from collections import Counter, defaultdict
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import attr
import pytest
from _ha_test_compat import MockConfigEntry, mock_restore_cache_with_extra_data
from homeassistant.config_entries import (
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.kocom_wallpad import gateway as gateway_module
from custom_components.kocom_wallpad import running_converters
from custom_components.kocom_wallpad.climate import KocomClimate
from custom_components.kocom_wallpad.const import (
    DOMAIN,
    PLATFORMS,
    DeviceType,
    SubType,
    converters,
)
from custom_components.kocom_wallpad.gateway import KocomGateway, _CmdItem
from custom_components.kocom_wallpad.models import DeviceKey, DeviceState
from custom_components.kocom_wallpad.transport import AsyncConnection

MAIN = "main.invalid"
FIRST = "first.invalid"
SECOND = "second.invalid"
WALLPAD = "코콤 월패드"
RELEASE = "cutoff_release_after_light"
LIGHT = DeviceKey(DeviceType.LIGHT, 1, 0, SubType.NONE)
ROOM = DeviceKey(DeviceType.THERMOSTAT, 1, 0, SubType.NONE)
CALL = DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.NONE)
COOLER = DeviceKey(DeviceType.AIRCONDITIONER, 2, 0, SubType.NONE)


def _packet(body):
    """Complete a frame body with its prefix, checksum and suffix."""
    raw = bytes.fromhex(body)
    assert len(raw) == 16
    return b"\xaa\x55" + raw + bytes((sum(raw) % 256, 0x0D, 0x0D))


def _heating(target, away=False, room=1, hot=0, heat=0):
    return _packet(f"30bc00010036{room:02x}0011{int(away):02x}{target:02x}{hot:02x}14{heat:02x}0000")


def _air(pm10, pm25):
    return _packet(f"30bc000100980100{pm10:02x}{pm25:02x}000000000000")


REPORT = _packet("30bc0001000e0100ff00000000000000")
OFF = _packet("30bc0001000e01000000000000000000")
OUTLET = _packet("30bc0001003b0100ff00000000000000")
HEATING = _heating(0x16)
CUTOFF = _packet("30bc0001000eff650000000000000000")
CUTOFF_RELEASED = _packet("30bc0001000eff660000000000000000")
COOLING = _packet("30bc000100390200100003001a160000")
VENTILATION = _packet("30bc0001004800001102800007230200")
GAS = _packet("30dc002c010100020000000000000000")
ELEVATOR = _packet("30bc0001004400000331320000000000")
POLL = _packet("30bc0044000100010300000000000000")
MOTION = _packet("30bc0001006000040000000000000000")
AIR = _packet("30bc00010098010023110258012c1932")
EVERY_KIND = (REPORT, OUTLET, _heating(0x16, hot=40, heat=50), CUTOFF, COOLING, VENTILATION, GAS, ELEVATOR, MOTION, AIR)


def _running(hass, entry):
    return {gateway.host: gateway for gateway in running_converters(hass, entry).running.values()}


def _registry_rows(hass, entry):
    return er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


def _rows(hass, entry):
    return {row.unique_id: (row.id, row.entity_id) for row in _registry_rows(hass, entry)}


def _entity(hass, entry, key):
    return next(row.entity_id for row in _registry_rows(hass, entry) if row.unique_id.startswith(f"{key.unique_id}:"))


def _state(hass, entity_id):
    state = hass.states.get(entity_id)
    assert state is not None
    return state


def _unprovided(hass, entity_id):
    state = hass.states.get(entity_id)
    return state is None or state.state == "unavailable"


def _row(hass, entity_id):
    row = er.async_get(hass).async_get(entity_id)
    assert row is not None
    return row


def _carrier(hass, entity_id):
    return _row(hass, entity_id).options[DOMAIN]["converter"]


def _devices(hass, entry):
    return {
        device.name: device for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    }


def _device(hass, device_id):
    device = dr.async_get(hass).async_get(device_id)
    assert isinstance(device, dr.DeviceEntry)
    return device


def _area(hass, entity_id):
    """Return the effective area of an entity, as Home Assistant shows it."""
    row = _row(hass, entity_id)
    device = dr.async_get(hass).async_get(row.device_id) if row.device_id else None
    return row.area_id or (device.area_id if device else None)


def _id(entry, host):
    return next(item["id"] for item in converters(entry.data) if item["host"] == host)


async def _choose(hass, entry, choice):
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    return await hass.config_entries.flow.async_configure(
        form["flow_id"], {"converter": choice if choice in ("add", "merge") else f"converter:{choice}"}
    )


async def _submit(hass, target, choice, **values):
    form = await _choose(hass, target, choice)
    result = await hass.config_entries.flow.async_configure(form["flow_id"], values)
    await hass.async_block_till_done()
    return result


async def _add(hass, entry, host, name="둘째", **settings):
    result = await _submit(hass, entry, "add", name=name, host=host, **settings)
    assert result["reason"] == "reconfigure_successful"
    return _id(entry, host)


async def _edit(hass, entry, key, **values):
    result = await _submit(hass, entry, key, **values)
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful", result


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _feed(hass, gateway, *packets):
    for packet in packets:
        gateway.controller.feed(packet)
    await hass.async_block_till_done()


async def _disconnect(hass, gateway):
    gateway.conn._connected = False
    gateway._sync_connection_availability()
    await hass.async_block_till_done()


def _separate(hass, host=FIRST, title=None, **data):
    entry = MockConfigEntry(
        domain=DOMAIN, title=title or host, unique_id=host, data={"host": host, "port": 8899, **data}
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def rig(hass, monkeypatch):
    entry = _separate(hass, MAIN)
    pending = {}
    started = defaultdict(asyncio.Event)
    writes = defaultdict(list)
    stops = Counter()
    stop = KocomGateway.async_stop

    async def opened(connection):
        started[connection.host].set()
        if connection.host in pending:
            await pending[connection.host].wait()
        connection._connected = True
        return True

    async def recv(connection, size, timeout):
        await asyncio.sleep(timeout)
        return b""

    async def send(connection, packet):
        writes[connection.host].append(packet)
        if packet[5] == 0x0E and packet[6] != 255:
            _running(hass, entry)[connection.host].on_device_state(
                DeviceState(LIGHT, Platform.LIGHT, {}, packet[10] == 255)
            )
        return len(packet)

    async def stopped(gateway, event=None):
        stops[gateway] += 1
        await stop(gateway, event)

    monkeypatch.setattr(AsyncConnection, "open", opened)
    monkeypatch.setattr(AsyncConnection, "recv", recv)
    monkeypatch.setattr(AsyncConnection, "send", send)
    monkeypatch.setattr(AsyncConnection, "idle_since", lambda self: 99.0)
    monkeypatch.setattr(KocomGateway, "async_stop", stopped)
    yield SimpleNamespace(entry=entry, pending=pending, started=started, writes=writes, stops=stops)
    for left in hass.config_entries.async_entries(DOMAIN):
        if left.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(left.entry_id)
        elif left.state is ConfigEntryState.FAILED_UNLOAD:
            await running_converters(hass, left).stop()


# Names and devices


KOREAN_NAMES = {
    "조명 1-0", "조명 디밍 1-0", "일괄소등 255-0", "콘센트 1-0", "난방 1-0", "난방 보일러 오류코드 1-0",
    "난방 보일러 난방수 온도 1-0", "난방 보일러 온수 온도 1-0", "에어컨 2-0", "환기 0-0", "환기 CO2 0-0",
    "환기 오류코드 0-0", "가스밸브 1-0", "엘리베이터 호출 0-0", "엘리베이터 방향 0-0", "엘리베이터 층수 0-0",
    "움직임 감지기 현관 0-0", "공기질 PM10 1-0", "공기질 PM2.5 1-0", "공기질 CO2 1-0", "공기질 VOC 1-0",
    "공기질 온도 1-0", "공기질 습도 1-0",
}
ENGLISH_NAMES = {
    "조명 1-0", "조명 Dimming 1-0", "일괄소등 255-0", "콘센트 1-0", "난방 1-0", "난방 Boiler Error Code 1-0",
    "난방 Boiler Heat Water Temperature 1-0", "난방 Boiler Hot Water Temperature 1-0", "에어컨 2-0", "환기 0-0",
    "환기 CO2 0-0", "환기 Error Code 0-0", "가스밸브 1-0", "엘리베이터 Call 0-0", "엘리베이터 Direction 0-0",
    "엘리베이터 Floor 0-0", "움직임 감지기 Entrance 0-0", "공기질 PM10 1-0", "공기질 PM2.5 1-0", "공기질 CO2 1-0",
    "공기질 VOC 1-0", "공기질 Temperature 1-0", "공기질 Humidity 1-0",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "names", "status", "valve"), [
    ("ko", KOREAN_NAMES, "연결 상태", "가상 단말기"),
    ("en", ENGLISH_NAMES, "Connectivity", "Virtual Terminal"),
])
async def test_names_say_the_function_once(hass, rig, language, names, status, valve):
    entry = rig.entry
    hass.config.language = language
    await _setup(hass, entry)
    gateway = _running(hass, entry)[MAIN]
    gateway.on_device_state(
        DeviceState(DeviceKey(DeviceType.DIMMINGLIGHT, 1, 0, SubType.NONE), Platform.LIGHT, {}, True)
    )
    await _feed(hass, gateway, *EVERY_KIND)

    def shown():
        return {_state(hass, row.entity_id).name for row in _registry_rows(hass, entry)}

    def functions():
        return {name for name in _devices(hass, entry)}

    devices = {
        WALLPAD, "조명", "일괄소등", "콘센트", "난방", "에어컨", "환기", "가스밸브", "엘리베이터", "움직임 감지기", "공기질",
    }
    assert shown() == names | {f"{WALLPAD} {status}"}
    assert functions() == devices
    parent = _devices(hass, entry)[WALLPAD]
    assert {
        device.via_device_id for name, device in _devices(hass, entry).items() if name != WALLPAD
    } == {parent.id}
    for switch in ("switch.breaker", "switch.cut"):
        hass.states.async_set(switch, "on")
    await _add(
        hass, entry, FIRST, name="현관", connected_devices=["light", "virtual_gasvalve"],
        virtual_gasvalve_master="switch.breaker", virtual_gasvalve_cut_relay="switch.cut",
    )
    # Restored states carry the same names before any new report.
    assert names | {f"{WALLPAD} 변환기 1 {status}", f"{WALLPAD} 현관 {status}", f"가스밸브 {valve}"} >= shown()
    await _feed(hass, _running(hass, entry)[MAIN], *EVERY_KIND)
    assert shown() == names | {
        f"{WALLPAD} 변환기 1 {status}", f"{WALLPAD} 현관 {status}", f"가스밸브 {valve}",
    }
    assert functions() == devices
    for name in map(str, (*shown(), *functions())):
        assert MAIN not in name and FIRST not in name
        assert "현관" not in name or name in (f"{WALLPAD} 현관 {status}", "움직임 감지기 현관 0-0")


@pytest.mark.asyncio
async def test_device_lasts_as_long_as_it_has_an_entity(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    await _feed(hass, _running(hass, entry)[MAIN], REPORT, HEATING)
    assert set(_devices(hass, entry)) == {WALLPAD, "조명", "난방"}
    er.async_get(hass).async_remove(_entity(hass, entry, LIGHT))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert set(_devices(hass, entry)) == {WALLPAD, "난방"}


# The converter that carries a device


async def _thermostat_writes(rig, count=0):
    """Return (host, command, target) of the packets written to a thermostat, once there are enough of them."""
    def seen():
        return [
            (host, "query" if packet[9] == 0x3A else "set", packet[12])
            for host in list(rig.writes) for packet in rig.writes[host] if packet[5] == 0x36
        ]

    for _ in range(500):
        if len(seen()) >= count:
            break
        await asyncio.sleep(0.01)
    # What must not be written gets the time to appear.
    await asyncio.sleep(0.1)
    return seen()


async def _reconnect(hass, gateway):
    gateway.conn._connected = True
    gateway._sync_connection_availability()
    await hass.async_block_till_done()


async def _two(hass, rig, **settings):
    entry = rig.entry
    await _setup(hass, entry)
    await _add(hass, entry, FIRST, **settings)
    running = _running(hass, entry)
    return running[MAIN], running[FIRST]


@pytest.mark.asyncio
async def test_another_converter_takes_over_and_commands_follow(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    await _feed(hass, main, REPORT)
    rows = _rows(hass, entry)
    light = _entity(hass, entry, LIGHT)
    assert _state(hass, light).state == "on"
    # As long as the carrier has a confirmed state, other reports change nothing.
    await _feed(hass, first, OFF)
    assert _state(hass, light).state == "on" and _carrier(hass, light) == MAIN
    await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
    assert list(rig.writes) == [MAIN]
    await _feed(hass, main, REPORT)
    await _disconnect(hass, main)
    assert _state(hass, light).state == "unavailable"
    # The second converter reports what it has reported before.
    await _feed(hass, first, OFF)
    assert _state(hass, light).state == "off" and _carrier(hass, light) == _id(entry, FIRST)
    rig.writes.clear()
    await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)
    assert list(rig.writes) == [FIRST]
    # The former carrier comes back, but the present one has a confirmed state.
    main.conn._connected = True
    main._sync_connection_availability()
    await _feed(hass, main, OFF)
    assert _state(hass, light).state == "on" and _carrier(hass, light) == _id(entry, FIRST)
    assert _rows(hass, entry) == rows


@pytest.mark.asyncio
async def test_carrier_keeps_its_device_across_restarts_without_restore_data(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    await _feed(hass, first, HEATING)
    room = _entity(hass, entry, ROOM)
    assert _carrier(hass, room) == _id(entry, FIRST)
    assert await hass.config_entries.async_unload(entry.entry_id)
    mock_restore_cache_with_extra_data(hass, [])
    await _setup(hass, entry)
    running = _running(hass, entry)
    assert running[FIRST]._bootstrap_registry_keys == {ROOM} and not running[MAIN]._bootstrap_registry_keys
    await asyncio.sleep(0.05)
    assert rig.writes[FIRST] and not rig.writes[MAIN]
    assert _carrier(hass, room) == _id(entry, FIRST)
    # Both have reported before the platforms start: the remembered one keeps the device.
    start = KocomGateway.async_start

    async def reported(gateway):
        await start(gateway)
        gateway.conn._connected = True
        gateway._sync_connection_availability()
        gateway.controller.feed(HEATING)

    with patch.object(KocomGateway, "async_start", reported):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert _carrier(hass, room) == _id(entry, FIRST) and _state(hass, room).state == "heat"
    assert main is not running[MAIN]


@pytest.mark.asyncio
async def test_disabled_entity_remembers_its_new_carrier(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    await _feed(hass, main, REPORT)
    await _feed(hass, first, REPORT)
    light = _entity(hass, entry, LIGHT)
    er.async_get(hass).async_update_entity(light, disabled_by=er.RegistryEntryDisabler.USER)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    running = _running(hass, entry)
    for host in (MAIN, FIRST):
        await _feed(hass, running[host], REPORT)
    assert _carrier(hass, light) == MAIN
    await _disconnect(hass, running[MAIN])
    await _feed(hass, running[FIRST], REPORT)
    assert _carrier(hass, light) == _id(entry, FIRST)
    assert _row(hass, light).disabled_by is er.RegistryEntryDisabler.USER and hass.states.get(light) is None
    # After a restart the first to report it is another one again.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _feed(hass, _running(hass, entry)[MAIN], REPORT)
    assert _carrier(hass, light) == MAIN


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_off_report_transfers_only_a_known_light(hass, rig, known):
    entry = rig.entry
    main, first = await _two(hass, rig)
    if known:
        await _feed(hass, main, REPORT)
    rows = _rows(hass, entry)
    await _disconnect(hass, main)
    await _feed(hass, first, OFF)
    assert _rows(hass, entry) == rows
    if known:
        light = _entity(hass, entry, LIGHT)
        assert _state(hass, light).state == "off" and _carrier(hass, light) == _id(entry, FIRST)
    else:
        assert not [uid for uid in rows if uid.startswith("1-")]


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_particulate_zero_transfers_only_a_known_sensor(hass, rig, known):
    entry = rig.entry
    main, first = await _two(hass, rig)
    if known:
        await _feed(hass, main, _air(8, 7))
    rows = _rows(hass, entry)
    await _feed(hass, first, _air(0, 0))
    await _disconnect(hass, main)
    await _feed(hass, first, _air(0, 0))
    assert _rows(hass, entry) == rows
    assert len([uid for uid in rows if uid.startswith("11-")]) == (2 if known else 0)
    for subtype in (SubType.PM10, SubType.PM25) if known else ():
        sensor = _entity(hass, entry, DeviceKey(DeviceType.AIRQUALITY, 1, 0, subtype))
        assert _state(hass, sensor).state == "0" and _carrier(hass, sensor) == _id(entry, FIRST)


@pytest.mark.asyncio
async def test_takeover_keeps_the_home_target_and_passes_the_change_event(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    events = []
    hass.bus.async_listen("kocom_wallpad_thermostat_changed", lambda event: events.append(event.data["changes"]))
    for target in (22, 24):
        for gateway in (main, first):
            await _feed(hass, gateway, _heating(target))
    changed = {"target_temperature": {"old": 22.0, "new": 24.0}}
    assert events == [changed]
    room = _entity(hass, entry, ROOM)
    # What only the other converter sees does not touch the carrier's home target.
    await _feed(hass, first, _heating(10))
    assert _state(hass, room).attributes["temperature"] == 24.0
    assert main.controller.home_target(1) == first.controller.home_target(1) == 24.0
    await _feed(hass, first, _heating(24))
    await _disconnect(hass, main)
    await _feed(hass, first, _heating(24, away=True))
    assert _carrier(hass, room) == _id(entry, FIRST)
    assert events == [changed, {"preset_mode": {"old": "none", "new": "away"}}]
    assert first.controller.home_target(1) == 24.0
    # An availability change afterwards repeats no old change.
    await _disconnect(hass, first)
    assert len(events) == 2


@pytest.mark.asyncio
async def test_takeover_by_an_unchanged_report_repeats_no_old_event(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    for target in (22, 24):
        for gateway in (main, first):
            await _feed(hass, gateway, _heating(target))
    events = []
    hass.bus.async_listen("kocom_wallpad_thermostat_changed", events.append)
    await _disconnect(hass, main)
    await _feed(hass, first, _heating(24))
    assert _carrier(hass, _entity(hass, entry, ROOM)) == _id(entry, FIRST)
    await _disconnect(hass, first)
    assert events == []


@pytest.mark.asyncio
async def test_away_exit_that_causes_a_takeover_restores_nothing(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    await _feed(hass, main, _heating(24))
    await _disconnect(hass, main)
    main.conn._connected = True
    main._sync_connection_availability()
    await _feed(hass, main, _heating(22))
    await _feed(hass, first, _heating(20), _heating(20, away=True))
    await _disconnect(hass, main)
    rig.writes.clear()
    await _feed(hass, first, _heating(10))
    room = _entity(hass, entry, ROOM)
    assert _carrier(hass, room) == _id(entry, FIRST)
    assert first._tx_queue.empty()
    await asyncio.sleep(0.05)
    assert not [packet for host in (MAIN, FIRST) for packet in rig.writes[host] if packet[9] == 0]
    assert _state(hass, room).attributes["temperature"] == 10.0
    assert first.controller.home_target(1) == 22.0


@pytest.mark.asyncio
async def test_only_the_carrier_writes_by_itself(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    for gateway in (main, first):
        # Hold the queue, so that what is queued can be seen and the carrier can change meanwhile.
        await gateway._async_end_task(gateway._task_sender)
        await _feed(hass, gateway, _heating(24), _heating(24, away=True))
    assert main.carries(ROOM) and not first.carries(ROOM)
    rig.writes.clear()
    await _feed(hass, main, _heating(10))
    await _feed(hass, first, _heating(10))
    assert main._tx_queue.qsize() == 1 and first._tx_queue.empty()
    restore = main._tx_queue.get_nowait()
    main._tx_queue.task_done()
    assert restore.kwargs == {"target_temp": 24.0} and main._is_current_action(restore)
    queries = [
        _CmdItem(ROOM, "status_query", {}, connection_generation=gateway._connection_generation,
                 query_intent="after_command")
        for gateway in (main, first)
    ]
    assert main._is_current_status_query(queries[0]) and not first._is_current_status_query(queries[1])
    # A second converter that sees the same room asks nothing, though it does not know the state.
    for gateway in (main, first):
        gateway._primary_report_times[ROOM.key] = -10000.0
    first._task_sender = asyncio.create_task(first._sender_loop())
    await asyncio.wait_for(first._async_refresh_stale_thermostats(), 5)
    assert not rig.writes[FIRST]
    # The carrier changes while both are queued: neither is sent any more.
    main._live_device_keys.clear()
    await _feed(hass, first, _heating(10))
    main._live_device_keys.add(ROOM.key)
    assert _carrier(hass, _entity(hass, entry, ROOM)) == _id(entry, FIRST)
    assert not main._is_current_action(restore) and not main._is_current_status_query(queries[0])
    assert first._is_current_status_query(queries[1])


@pytest.mark.asyncio
async def test_room_keeps_one_writer_while_the_first_connect_is_pending(hass, rig):
    """The room's climate and water temperature rows remember different converters, as after a takeover of the first."""
    entry = rig.entry
    main, first = await _two(hass, rig)
    first_id = _id(entry, FIRST)
    await _feed(hass, main, _heating(22))
    await _feed(hass, first, _heating(22, hot=40))
    room = _entity(hass, entry, ROOM)
    water = _entity(hass, entry, DeviceKey(DeviceType.THERMOSTAT, 1, 0, SubType.HOTTEMP))
    assert (_carrier(hass, room), _carrier(hass, water)) == (MAIN, first_id)
    mock_restore_cache_with_extra_data(hass, [
        (_state(hass, room), {"packet": _heating(22).hex()}),
        (_state(hass, water), {"packet": _heating(22, hot=40).hex()}),
    ])
    assert await hass.config_entries.async_unload(entry.entry_id)
    rig.pending[MAIN] = asyncio.Event()
    rig.started[MAIN].clear()
    rig.writes.clear()
    setup = asyncio.create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.wait_for(rig.started[MAIN].wait(), 5)
    running = _running(hass, entry)
    main, first = running[MAIN], running[FIRST]
    # The first converter carries the room, so the second does not ask for it.
    assert await _thermostat_writes(rig) == [] and first._connection_available
    # A report makes the second one the carrier at once, before any entity exists.
    for packet in (_heating(20), _heating(20, away=True)):
        first.controller.feed(packet)
    assert running_converters(hass, entry).entities == {}
    assert _carrier(hass, room) == first_id
    # The first one comes back and reports other values: it neither asks, restores nor changes the home target.
    rig.pending[MAIN].set()
    assert await asyncio.wait_for(setup, 5)
    await hass.async_block_till_done()
    await _feed(hass, main, _heating(25), _heating(25, away=True), _heating(10))
    assert await _thermostat_writes(rig) == []
    await _feed(hass, first, _heating(10))
    assert await _thermostat_writes(rig, 1) == [(FIRST, "set", 20)]
    assert _carrier(hass, room) == first_id
    assert running_converters(hass, entry).entities[ROOM.key].gateway is first


@pytest.mark.asyncio
async def test_room_keeps_one_writer_while_the_platforms_are_delayed(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    main, _ = await _two(hass, rig)
    await _feed(hass, main, _heating(22))
    room = _entity(hass, entry, ROOM)
    assert await manager.async_unload(entry.entry_id)
    rig.writes.clear()
    forwarding, finish = asyncio.Event(), asyncio.Event()
    forward = manager.async_forward_entry_setups

    async def delayed(config_entry, platforms):
        forwarding.set()
        await finish.wait()
        await forward(config_entry, platforms)

    with patch.object(manager, "async_forward_entry_setups", side_effect=delayed):
        setup = asyncio.create_task(manager.async_setup(entry.entry_id))
        await asyncio.wait_for(forwarding.wait(), 5)
        running = _running(hass, entry)
        main, first = running[MAIN], running[FIRST]
        # Only the remembered carrier asks for the room.
        assert await _thermostat_writes(rig, 1) == [(MAIN, "query", 0)]
        rig.writes.clear()
        main.controller.feed(_heating(24))
        for packet in (_heating(25), _heating(25, away=True), _heating(10)):
            first.controller.feed(packet)
        assert await _thermostat_writes(rig) == []
        for packet in (_heating(24, away=True), _heating(10)):
            main.controller.feed(packet)
        assert await _thermostat_writes(rig, 1) == [(MAIN, "set", 24)]
        assert running_converters(hass, entry).entities == {}
        finish.set()
        assert await asyncio.wait_for(setup, 5)
    await hass.async_block_till_done()
    assert _carrier(hass, room) == MAIN and _state(hass, room).attributes["temperature"] == 10.0
    assert running_converters(hass, entry).entities[ROOM.key].gateway is main


@pytest.mark.asyncio
async def test_converter_without_heating_does_not_touch_the_home_target(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig, connected_devices=["light"])
    await _feed(hass, main, _heating(22))
    await _disconnect(hass, main)
    await _feed(hass, first, _heating(25), _heating(25, away=True), _heating(10), _heating(25))
    assert _carrier(hass, _entity(hass, entry, ROOM)) == MAIN
    rig.writes.clear()
    await _reconnect(hass, main)
    await _feed(hass, main, _heating(22, away=True), _heating(10))
    assert [write for write in await _thermostat_writes(rig, 1) if write[1] == "set"] == [(MAIN, "set", 22)]


OFF_AND_ZERO = [
    (REPORT, OFF, [LIGHT]),
    (OUTLET, _packet("30bc0001003b01000000000000000000"), [DeviceKey(DeviceType.OUTLET, 1, 0, SubType.NONE)]),
    (_air(8, 7), _air(0, 0), [DeviceKey(DeviceType.AIRQUALITY, 1, 0, sub) for sub in (SubType.PM10, SubType.PM25)]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("report", "off", "keys"), OFF_AND_ZERO)
async def test_off_and_zero_transfer_a_known_row_without_restore_data(hass, rig, report, off, keys):
    entry = rig.entry
    main, _ = await _two(hass, rig)
    await _feed(hass, main, report)
    assert await hass.config_entries.async_unload(entry.entry_id)
    mock_restore_cache_with_extra_data(hass, [])
    await _setup(hass, entry)
    rows = _rows(hass, entry)
    running = _running(hass, entry)
    await _disconnect(hass, running[MAIN])
    await _feed(hass, running[FIRST], off)
    assert _rows(hass, entry) == rows
    for key in keys:
        entity_id = _entity(hass, entry, key)
        assert _state(hass, entity_id).state in ("off", "0") and _carrier(hass, entity_id) == _id(entry, FIRST)
    if keys == [LIGHT]:
        rig.writes.clear()
        await hass.services.async_call("light", "turn_on", {"entity_id": _entity(hass, entry, LIGHT)}, blocking=True)
        assert list(rig.writes) == [FIRST]


@pytest.mark.asyncio
@pytest.mark.parametrize(("report", "off", "keys"), OFF_AND_ZERO)
async def test_off_and_zero_register_nothing_after_a_deletion(hass, rig, report, off, keys):
    entry = rig.entry
    _, first = await _two(hass, rig)
    await _feed(hass, first, report)
    deleted = {f"{key.unique_id}:{MAIN}" for key in keys}
    assert deleted <= set(_rows(hass, entry))
    await _edit(hass, entry, _id(entry, FIRST), remove_converter=True)
    rows = _rows(hass, entry)
    assert not deleted & set(rows)
    (main,) = _running(hass, entry).values()
    await _feed(hass, main, off)
    assert _rows(hass, entry) == rows and not any(main.is_known(key) for key in keys)
    # What the remaining converter really has is found like any new device.
    await _feed(hass, main, report)
    assert deleted <= set(_rows(hass, entry))
    assert all(_carrier(hass, _entity(hass, entry, key)) == MAIN for key in keys)


@pytest.mark.asyncio
async def test_end_of_an_elevator_call_changes_no_carrier(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    with patch.object(gateway_module, "ELEVATOR_CALL_POLL_TIMEOUT_SEC", 0.1):
        await _feed(hass, main, POLL)
        call, rows = _entity(hass, entry, CALL), _rows(hass, entry)
        direction = _entity(hass, entry, DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.DIRECTION))
        assert _state(hass, call).state == "on" and _state(hass, direction).state == "called"
        await asyncio.sleep(0.2)
        assert _state(hass, call).state == "off" and _state(hass, direction).state == "unknown"
        # Both see the next call; the carrier is gone before the other one's timer ends.
        await _feed(hass, main, POLL)
        await _feed(hass, first, POLL)
        await _disconnect(hass, main)
        await asyncio.sleep(0.2)
    await hass.async_block_till_done()
    assert not first._elevator_call_polls
    own = first.registry.get(CALL)
    assert own is not None and own.state is False
    assert _carrier(hass, call) == _carrier(hass, direction) == MAIN and main.carries(CALL)
    assert _state(hass, call).state == "unknown"
    # A report of it does change the carrier.
    await _feed(hass, first, ELEVATOR)
    assert _carrier(hass, call) == _id(entry, FIRST) and _state(hass, call).state in ("on", "off")
    assert rows.items() <= _rows(hass, entry).items()


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_stored_packet_restores_no_device_of_another_or_a_deleted_converter(hass, rig, delete):
    entry = rig.entry
    main, first = await _two(hass, rig)
    first_id = _id(entry, FIRST)
    theirs, unseen = (DeviceKey(DeviceType.LIGHT, 1, slot, SubType.NONE) for slot in (1, 2))
    await _feed(hass, main, REPORT)
    await _feed(hass, first, _packet("30bc0001000e010000ff000000000000"))
    lights = _entity(hass, entry, LIGHT), _entity(hass, entry, theirs)
    assert [_carrier(hass, light) for light in lights] == [MAIN, first_id]
    stored = _state(hass, lights[0])
    if delete:
        with patch.object(hass.config_entries, "async_schedule_reload"):
            await _edit(hass, entry, first_id, remove_converter=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    # The first light's packet also holds the second one's and one that has no entity.
    mock_restore_cache_with_extra_data(hass, [
        (stored, {"packet": _packet("30bc0001000e0100ffffff0000000000").hex()}),
    ])
    await _setup(hass, entry)
    main = _running(hass, entry)[MAIN]
    assert main.registry.get(LIGHT) is not None and main.registry.get(unseen) is None
    assert main.registry.get(theirs) is None and theirs.key not in running_converters(hass, entry).entities
    if delete:
        assert er.async_get(hass).async_get(lights[1]) is None and not main.is_known(theirs)
    else:
        assert _carrier(hass, lights[1]) == first_id
    await _feed(hass, main, _packet("30bc0001000e0100ffffff0000000000"))
    assert main.registry.get(unseen) is not None


@pytest.mark.asyncio
async def test_entity_created_disabled_remembers_its_carrier(hass, rig):
    entry = rig.entry
    _, first = await _two(hass, rig)
    hass.config_entries.async_update_entry(entry, pref_disable_new_entities=True)
    await _feed(hass, first, REPORT)
    light = _entity(hass, entry, LIGHT)
    assert _row(hass, light).disabled and _carrier(hass, light) == _id(entry, FIRST)


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_all_lights_off_release_ends_with_the_carrier(hass, rig, lost):
    entry = rig.entry
    main, first = await _two(hass, rig)
    await _edit(hass, entry, MAIN, **{RELEASE: True})
    running = _running(hass, entry)
    main, first = running[MAIN], running[FIRST]
    for gateway in (main, first):
        await _feed(hass, gateway, REPORT, CUTOFF_RELEASED)
    rig.writes.clear()
    release = asyncio.create_task(
        main._async_cutoff_release(_CmdItem(LIGHT, "turn_on", {}), main._connection_generation)
    )
    await asyncio.sleep(0.05)
    assert not release.done()
    if lost:
        main._live_device_keys.discard(LIGHT.key)
        await _feed(hass, first, REPORT)
        assert not main.carries(LIGHT)
    await release
    assert len(rig.writes[MAIN]) == (0 if lost else 1) and not rig.writes[FIRST]


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_waiting_release_ends_with_the_option_or_the_converter(hass, rig, delete):
    """The option belongs to the second converter, and Home Assistant refuses the unload."""
    entry = rig.entry
    main, first = await _two(hass, rig, **{RELEASE: True})
    await _feed(hass, main, CUTOFF_RELEASED, _packet("30bc0001000e0200ff00000000000000"))
    await _feed(hass, first, CUTOFF_RELEASED, REPORT)
    light = _entity(hass, entry, LIGHT)
    assert _carrier(hass, light) == _id(entry, FIRST)
    # The first converter does not have the option.
    other = DeviceKey(DeviceType.LIGHT, 2, 0, SubType.NONE)
    assert main.carries(other)
    await main._async_cutoff_release(_CmdItem(other, "turn_on", {}), main._connection_generation)
    rig.writes.clear()

    def command():
        return hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)

    await command()
    assert not rig.writes[MAIN] and [packet[6] for packet in rig.writes[FIRST]] == [1, 255]
    rig.writes.clear()
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False) as unload:
        waiting = asyncio.create_task(command())
        for _ in range(100):
            if rig.writes[FIRST]:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert not waiting.done()
        await _edit(hass, entry, _id(entry, FIRST), **({"remove_converter": True} if delete else {RELEASE: False}))
        assert entry.state is ConfigEntryState.FAILED_UNLOAD and rig.stops[first] == int(delete)
        await asyncio.wait([waiting], timeout=5)
        hass.config_entries.async_update_entry(entry, title="월패드")
        await hass.async_block_till_done()
        assert unload.await_count == 1
    assert waiting.done()
    await asyncio.sleep(1.2)
    assert not rig.writes[MAIN] and [packet[6] for packet in rig.writes[FIRST]] == [1]


@pytest.mark.asyncio
async def test_first_command_goes_through_the_remembered_converter(hass, rig):
    """An air conditioner and an elevator accept a command before any report."""
    entry = rig.entry
    _, first = await _two(hass, rig)
    await _feed(hass, first, COOLING, ELEVATOR)
    cooler, call = _entity(hass, entry, COOLER), _entity(hass, entry, CALL)
    mock_restore_cache_with_extra_data(hass, [
        (_state(hass, cooler), {"packet": COOLING.hex()}), (_state(hass, call), {"packet": ELEVATOR.hex()}),
    ])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    rig.writes.clear()
    assert _state(hass, cooler).attributes["physical_state_confirmed"] is False
    with patch.object(gateway_module, "SEND_RETRY_MAX", 1):
        for domain, service, data in (
            ("climate", "set_temperature", {"entity_id": cooler, "temperature": 24}),
            ("switch", "turn_on", {"entity_id": call}),
        ):
            with pytest.raises(HomeAssistantError):
                await hass.services.async_call(domain, service, data, blocking=True)
    assert [packet[5] for packet in rig.writes[FIRST]] == [0x39, 0x01] and not rig.writes[MAIN]


@pytest.mark.asyncio
async def test_fixed_call_form_comes_before_automatic_discovery(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    second = await _add(hass, entry, FIRST, elevator_line="panel")
    call = _entity(hass, entry, CALL)
    assert _carrier(hass, call) == second
    rows = _rows(hass, entry)
    # The remembered converter wins over the first with a fixed form, also without restore data.
    await _edit(hass, entry, MAIN, elevator_line="wallpad")
    assert _carrier(hass, call) == second
    assert running_converters(hass, entry).entities[CALL.key].gateway.host == FIRST
    # Without it the first with a fixed form carries the elevator.
    await _edit(hass, entry, second, connected_devices=["light"])
    assert _carrier(hass, call) == MAIN and _rows(hass, entry) == rows
    # An automatic converter that is remembered keeps the elevator beside a fixed one.
    await _edit(hass, entry, MAIN, elevator_line="auto")
    await _edit(hass, entry, second, connected_devices=["light", "elevator"])
    assert _carrier(hass, call) == MAIN
    assert running_converters(hass, entry).entities[CALL.key].gateway.host == MAIN
    # Without a remembered one, the fixed form comes first though its converter is the second.
    er.async_get(hass).async_update_entity_options(call, DOMAIN, None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _carrier(hass, call) == second
    # After its deletion the remaining fixed form takes the elevator over without a report.
    await _edit(hass, entry, MAIN, elevator_line="wallpad")
    await _edit(hass, entry, second, remove_converter=True)
    assert _carrier(hass, call) == MAIN and _rows(hass, entry)[f"{CALL.unique_id}:{MAIN}"] == rows[f"{CALL.unique_id}:{MAIN}"]
    assert running_converters(hass, entry).entities[CALL.key].gateway.host == MAIN


@pytest.mark.asyncio
async def test_kind_goes_to_the_first_converter_that_selects_it(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    first = await _add(hass, entry, FIRST)
    second = await _add(hass, entry, SECOND)
    await _feed(hass, _running(hass, entry)[FIRST], REPORT)
    light = _entity(hass, entry, LIGHT)
    mock_restore_cache_with_extra_data(hass, [(_state(hass, light), {"packet": REPORT.hex()})])
    await _edit(hass, entry, MAIN, connected_devices=["thermostat"])
    assert _carrier(hass, light) == first
    await _edit(hass, entry, first, connected_devices=["thermostat"])
    assert _carrier(hass, light) == second
    assert _running(hass, entry)[SECOND].registry.get(LIGHT) is not None
    # A row without a remembered converter, for example a restored backup.
    er.async_get(hass).async_update_entity_options(light, DOMAIN, None)
    await _edit(hass, entry, first, connected_devices=["light"])
    assert _carrier(hass, light) == first


@pytest.mark.asyncio
async def test_kind_no_converter_selects_rests_until_it_is_selected_again(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    first = await _add(hass, entry, FIRST)
    await _edit(hass, entry, MAIN, connected_devices=["thermostat"])
    await _feed(hass, _running(hass, entry)[FIRST], REPORT)
    light, rows = _entity(hass, entry, LIGHT), _rows(hass, entry)
    mock_restore_cache_with_extra_data(hass, [(_state(hass, light), {"packet": REPORT.hex()})])
    await _edit(hass, entry, first, connected_devices=["thermostat"])
    for _ in range(2):
        for gateway in _running(hass, entry).values():
            assert gateway.registry.get(LIGHT) is None
            await _feed(hass, gateway, REPORT)
        assert _rows(hass, entry) == rows and _carrier(hass, light) == first
        assert _unprovided(hass, light)
        assert LIGHT.key not in running_converters(hass, entry).entities
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    # Both select it again: the remembered one comes first.
    with patch.object(hass.config_entries, "async_schedule_reload"):
        await _edit(hass, entry, MAIN, connected_devices=["light"])
    await _edit(hass, entry, first, connected_devices=["light"])
    assert _carrier(hass, light) == first
    assert running_converters(hass, entry).entities[LIGHT.key].gateway.host == FIRST
    # Resting again, it goes with its remembered converter.
    for key in (MAIN, first):
        await _edit(hass, entry, key, connected_devices=["thermostat"])
    await _edit(hass, entry, first, remove_converter=True)
    assert er.async_get(hass).async_get(light) is None


# The reconfigure dialog


@pytest.mark.asyncio
async def test_submission_applies_to_the_converter_by_its_id(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    first, second = await _add(hass, entry, FIRST), await _add(hass, entry, SECOND, name="셋째")
    form = await manager.flow.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
    assert [option["label"] for option in form["data_schema"].schema["converter"].config["options"]] == [
        f"변환기 1 ({MAIN})", f"둘째 ({FIRST})", f"셋째 ({SECOND})", "변환기 추가",
    ]
    manager.flow.async_abort(form["flow_id"])
    forms = [await _choose(hass, entry, key) for key in (first, second)]
    # Its place in the list changes before the second form is sent.
    assert (await manager.flow.async_configure(forms[0]["flow_id"], {"remove_converter": True}))["reason"]
    await hass.async_block_till_done()
    result = await manager.flow.async_configure(forms[1]["flow_id"], {"name": "새 이름"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert [(item["id"], item.get("name")) for item in converters(entry.data)] == [(MAIN, None), (second, "새 이름")]
    status = _rows(hass, entry)[f"connectivity:{second}"][1]
    assert _state(hass, status).name == f"{WALLPAD} 새 이름 Connectivity"
    gone = await _choose(hass, entry, second)
    manager.async_update_entry(entry, data={key: value for key, value in entry.data.items() if key != "converters"})
    result = await manager.flow.async_configure(gone["flow_id"], {"name": "다시"})
    assert result["reason"] == "converter_gone"


@pytest.mark.asyncio
async def test_every_step_ends_when_the_entry_is_gone(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    listed = await manager.flow.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
    steps = [
        (listed, {"converter": "add"}),
        (await _choose(hass, entry, MAIN), {"name": "새 이름"}),
        (await _choose(hass, entry, "add"), {"name": "둘째", "host": FIRST}),
    ]
    await manager.async_remove(entry.entry_id)
    for form, values in steps:
        result = await manager.flow.async_configure(form["flow_id"], values)
        assert (result["type"], result["reason"]) == ("abort", "entry_gone")
    assert manager.async_entries(DOMAIN) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["add", "merge"])
async def test_converter_named_like_an_action_opens_its_own_form(hass, rig, host):
    await _setup(hass, rig.entry)
    entry = _separate(hass, host)
    await _setup(hass, entry)
    flows = hass.config_entries.flow
    form = await flows.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
    options = form["data_schema"].schema["converter"].config["options"]
    assert len({option["value"] for option in options}) == 3
    form = await flows.async_configure(form["flow_id"], {"converter": options[0]["value"]})
    assert form["step_id"] == "converter"
    result = await flows.async_configure(form["flow_id"], {"name": "새 이름"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful" and converters(entry.data)[0]["name"] == "새 이름"


@pytest.mark.asyncio
@pytest.mark.parametrize("at_once", [False, True])
async def test_last_converter_is_not_deleted_from_a_stale_form(hass, rig, at_once):
    entry = rig.entry
    await _setup(hass, entry)
    await _add(hass, entry, FIRST)
    running = _running(hass, entry)
    forms = [await _choose(hass, entry, _id(entry, host)) for host in (FIRST, MAIN)]
    steps = [hass.config_entries.flow.async_configure(form["flow_id"], {"remove_converter": True}) for form in forms]
    if at_once:
        results = await asyncio.gather(*steps)
    else:
        results = []
        for step in steps:
            results.append(await step)
            await hass.async_block_till_done()
    await hass.async_block_till_done()
    assert [result["reason"] for result in results] == ["reconfigure_successful", "last_converter"]
    assert set(_running(hass, entry)) == {MAIN} and rig.stops[running[FIRST]] == 1
    form = await _choose(hass, entry, MAIN)
    assert "remove_converter" not in form["data_schema"].schema


@pytest.mark.asyncio
async def test_changes_during_the_stop_of_a_deleted_converter_count(hass, rig):
    """The deletion judges the stored list again when its gateway has stopped."""
    entry = rig.entry
    await _two(hass, rig)
    first = _id(entry, FIRST)
    closing, finish = asyncio.Event(), asyncio.Event()
    close = AsyncConnection.close

    async def held(connection):
        if connection.host == FIRST:
            closing.set()
            await finish.wait()
        await close(connection)

    flow = hass.config_entries.flow
    forms = [await _choose(hass, entry, key) for key in (first, MAIN, MAIN)]
    with patch.object(AsyncConnection, "close", held):
        deletion = asyncio.create_task(flow.async_configure(forms[0]["flow_id"], {"remove_converter": True}))
        await asyncio.wait_for(closing.wait(), 5)
        other = asyncio.create_task(flow.async_configure(forms[1]["flow_id"], {"remove_converter": True}))
        edited = await flow.async_configure(forms[2]["flow_id"], {"name": "거실", "ack_wait": 2.0})
        await asyncio.sleep(0.05)
        assert not deletion.done() and not other.done() and len(converters(entry.data)) == 2
        finish.set()
        results = [await asyncio.wait_for(task, 5) for task in (deletion, other)]
        await hass.async_block_till_done()
    assert [result["reason"] for result in (edited, *results)] == [
        "reconfigure_successful", "reconfigure_successful", "last_converter",
    ]
    (left,) = converters(entry.data)
    assert (left["id"], left["name"], left["ack_wait"]) == (MAIN, "거실", 2.0)
    assert entry.state is ConfigEntryState.LOADED and set(_running(hass, entry)) == {MAIN}


@pytest.mark.asyncio
async def test_every_stored_change_reloads_once(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    with patch.object(manager, "async_reload", wraps=manager.async_reload) as reload_entry:
        for count, (choice, values) in enumerate((
            ("add", {"name": "둘째", "host": FIRST}),
            (FIRST, {"name": "현관"}),
            (FIRST, {"name": "현관", "host": FIRST, "port": 8899}),
            (FIRST, {"host": SECOND}),
            (MAIN, {RELEASE: True}),
            (MAIN, {}),
            (SECOND, {"remove_converter": True}),
        ), 1):
            result = await _submit(hass, entry, choice if choice == "add" else _id(entry, choice), **values)
            assert result["reason"] == "reconfigure_successful"
            assert reload_entry.await_count == count - (count > 2) - (count > 5), (choice, values)
        manager.async_update_entry(entry, title="월패드")
        await hass.async_block_till_done()
        assert reload_entry.await_count == 5
    assert set(_running(hass, entry)) == {MAIN} and entry.title == "월패드"


@pytest.mark.asyncio
async def test_refused_reload_is_not_retried_on_entry_rename(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    await _add(hass, entry, FIRST)
    with patch.object(manager, "async_reload", return_value=False) as refused:
        await _edit(hass, entry, _id(entry, FIRST), name="변경")
        manager.async_update_entry(entry, title="월패드")
        await hass.async_block_till_done()
        refused.assert_awaited_once_with(entry.entry_id)
    await _edit(hass, entry, _id(entry, FIRST), name="다시 변경")
    assert _running(hass, entry)[FIRST].name == "다시 변경"


@pytest.mark.asyncio
async def test_refused_unload_keeps_the_former_address_in_use(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    await _add(hass, entry, FIRST)
    running = _running(hass, entry)
    with patch.object(manager, "async_unload_platforms", return_value=False):
        await _edit(hass, entry, MAIN, host=SECOND)
    assert entry.state is ConfigEntryState.FAILED_UNLOAD and _running(hass, entry) == running
    assert not any(rig.stops[gateway] for gateway in running.values())
    for host in (MAIN, SECOND):
        form = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        result = await manager.flow.async_configure(form["flow_id"], {"host": host, "port": 8899})
        assert result["reason"] == "already_configured"
    form = await _choose(hass, entry, _id(entry, FIRST))
    result = await manager.flow.async_configure(form["flow_id"], {"host": MAIN})
    assert result["errors"] == {"host": "already_configured"}
    await running_converters(hass, entry).stop()


@pytest.mark.asyncio
async def test_former_address_is_in_use_until_its_gateway_has_stopped(hass, rig):
    entry = rig.entry
    flows = hass.config_entries.flow
    await _setup(hass, entry)
    used = []
    close = AsyncConnection.close

    async def closing(connection):
        form = await flows.async_init(DOMAIN, context={"source": "user"})
        used.append((await flows.async_configure(form["flow_id"], {"host": MAIN, "port": 8899})).get("reason"))
        await close(connection)

    with patch.object(AsyncConnection, "close", closing):
        await _edit(hass, entry, MAIN, host=SECOND)
    assert used == ["already_configured"] and set(_running(hass, entry)) == {SECOND}


@pytest.mark.asyncio
async def test_line_of_an_unconverted_entry_keeps_its_address_in_use(hass, rig):
    await _setup(hass, rig.entry)
    old = MockConfigEntry(
        domain=DOMAIN, data={"host": SECOND, "port": 8899}, disabled_by=ConfigEntryDisabler.USER, minor_version=1
    )
    old.add_to_hass(hass)
    hass.config_entries.async_add_subentry(old, _line_of(FIRST))
    for host in (FIRST, SECOND):
        assert (await _submit(hass, rig.entry, "add", name="둘째", host=host))["reason"] == "already_configured"
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": old.entry_id}
    )
    assert form["type"] == "abort" and form["reason"] == "not_converted"


# Replacing and deleting a converter


def _valve(prefix):
    return {
        "connected_devices": ["light", "outlet", "thermostat", "virtual_gasvalve"],
        "virtual_gasvalve_master": f"switch.{prefix}_breaker", "virtual_gasvalve_cut_relay": f"switch.{prefix}_cut",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("which", [MAIN, FIRST])
async def test_new_address_keeps_every_entity(hass, rig, which):
    entry = rig.entry
    devices = dr.async_get(hass)
    for prefix in ("main", "first"):
        for switch in ("breaker", "cut"):
            hass.states.async_set(f"switch.{prefix}_{switch}", "on")
    hass.config_entries.async_update_entry(entry, data={**entry.data, **_valve("main")})
    await _setup(hass, entry)
    await _add(hass, entry, FIRST, **_valve("first"))
    running = _running(hass, entry)
    await _feed(hass, running[MAIN], HEATING)
    await _feed(hass, running[FIRST], REPORT)
    light = _entity(hass, entry, LIGHT)
    hall = ar.async_get(hass).async_create("거실").id
    er.async_get(hass).async_update_entity(light, name="내 조명", area_id=hall)
    for device in _devices(hass, entry).values():
        devices.async_update_device(device.id, name_by_user=f"내 {device.name}", area_id=hall)
    rows = _registry_rows(hass, entry)

    def shown():
        return {
            (device.id, device.name, device.name_by_user, device.area_id, *device.identifiers)
            for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
        }

    def identity(row):
        return row.id, row.unique_id, row.entity_id, row.device_id, row.name, row.area_id, row.options

    before = shown()
    assert sum(name == "가스밸브" for _, name, *_ in before) == 2
    key = _id(entry, which)
    await _edit(hass, entry, key, host=SECOND)
    assert entry.unique_id == (SECOND if which == MAIN else MAIN)
    for _ in range(2):
        gateways = _running(hass, entry)
        assert set(gateways) == {MAIN, FIRST, SECOND} - {which} and gateways[SECOND].converter_id == key
        await _feed(hass, gateways[SECOND if which == MAIN else MAIN], HEATING)
        await _feed(hass, gateways[SECOND if which == FIRST else FIRST], REPORT)
        assert sorted(map(identity, _registry_rows(hass, entry)), key=str) == sorted(map(identity, rows), key=str)
        assert shown() == before
        assert _state(hass, light).state == "on"
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    # The former address is free for a new converter, and then for a new entry.
    added = await _add(hass, entry, which, name="새 변환기")
    assert added not in (MAIN, FIRST, SECOND, key)
    sensors = [row.entity_id for row in _registry_rows(hass, entry) if row.unique_id.startswith("connectivity:")]
    assert len(sensors) == 3 and all(_state(hass, sensor).state == "on" for sensor in sensors)
    await _edit(hass, entry, added, remove_converter=True)
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {"host": which, "port": 8899})
    await hass.async_block_till_done()
    created = result["result"]
    assert (result["type"], created.title, created.state) == ("create_entry", WALLPAD, ConfigEntryState.LOADED)
    ids = {item for old in (entry.data["wallpad_id"], *(part["id"] for part in converters(entry.data))) for item in [old]}
    assert not ids & {created.data["wallpad_id"], created.data["id"]}
    await _feed(hass, _running(hass, created)[which], REPORT)
    assert len(_rows(hass, created)) == 2
    assert sorted(map(identity, _registry_rows(hass, entry)), key=str) == sorted(map(identity, rows), key=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("which", [MAIN, FIRST])
async def test_deletion_removes_only_what_the_converter_carries(hass, rig, which):
    entry = rig.entry
    for prefix in ("main", "first"):
        for switch in ("breaker", "cut"):
            hass.states.async_set(f"switch.{prefix}_{switch}", "on")
    hass.config_entries.async_update_entry(entry, data={**entry.data, **_valve("main")})
    await _setup(hass, entry)
    first = await _add(hass, entry, FIRST, **_valve("first"))
    running = _running(hass, entry)
    await _feed(hass, running[MAIN], HEATING)
    await _feed(hass, running[FIRST], REPORT, HEATING)
    rows = _rows(hass, entry)
    key, kept = (MAIN, first) if which == MAIN else (first, MAIN)
    carried = {
        MAIN: {uid for uid in rows if uid.startswith("5-")}, first: {f"{LIGHT.unique_id}:{MAIN}"},
    }
    left = {
        uid: row for uid, row in rows.items()
        if uid in carried[kept] or uid in (f"connectivity:{kept}", f"virtual_gasvalve:{kept}")
    }
    assert len(left) == len(rows) - len(carried[key]) - 2
    await _edit(hass, entry, key, remove_converter=True)
    assert _rows(hass, entry) == left
    assert rig.stops[running[which]] == 1 and "converters" not in entry.data
    (gateway,) = _running(hass, entry).values()
    assert gateway.converter_id == kept and entry.unique_id == gateway.host != which
    assert entry.data["wallpad_id"] == MAIN
    assert set(_devices(hass, entry)) == {WALLPAD, "가스밸브", "조명" if which == MAIN else "난방"}
    assert list(running_converters(hass, entry).stats) == [kept]


@pytest.mark.asyncio
async def test_new_entry_at_a_deleted_address_does_not_reach_the_former_entities(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    _, first = await _two(hass, rig)
    await _feed(hass, first, HEATING)
    room = _entity(hass, entry, ROOM)
    with patch.object(manager, "async_unload_platforms", return_value=False):
        await _edit(hass, entry, _id(entry, FIRST), remove_converter=True)
    other = MockConfigEntry(domain=DOMAIN, unique_id=FIRST, minor_version=2, data={
        "wallpad_id": "other", "id": "other", "host": FIRST, "port": 8899,
    })
    other.add_to_hass(hass)
    await _setup(hass, other)
    updated = []
    with patch.object(
        KocomClimate, "update_from_state", autospec=True, side_effect=lambda entity: updated.append(entity.entity_id)
    ):
        await _feed(hass, _running(hass, other)[FIRST], HEATING, HEATING)
    assert updated and room not in updated
    assert _state(hass, room).state == "unavailable"
    await running_converters(hass, entry).stop()
    assert await manager.async_unload(other.entry_id)


@pytest.mark.asyncio
async def test_deleted_converter_stops_though_the_unload_is_refused(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    main, first = await _two(hass, rig)
    await _feed(hass, first, REPORT, HEATING)
    await _feed(hass, main, REPORT, HEATING)
    light, room, rows = _entity(hass, entry, LIGHT), _entity(hass, entry, ROOM), _rows(hass, entry)
    first_id = _id(entry, FIRST)
    used = []
    close = AsyncConnection.close

    async def closing(connection):
        form = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        used.append((await manager.flow.async_configure(form["flow_id"], {"host": FIRST, "port": 1}))["reason"])
        await close(connection)

    with (
        patch.object(manager, "async_unload_platforms", return_value=False),
        patch.object(AsyncConnection, "close", closing),
    ):
        await _edit(hass, entry, first_id, remove_converter=True)
    # Its address stayed in use until it had stopped.
    assert used == ["already_configured"]
    assert entry.state is ConfigEntryState.FAILED_UNLOAD and "converters" not in entry.data
    assert rig.stops[first] == 1 and not first.conn._is_connected() and not first.platform_unsubs
    assert first._task_reader is not None and first._task_reader.done()
    assert rig.stops[main] == 0 and main.conn._is_connected() and _running(hass, entry) == {MAIN: main}
    assert first_id not in hass.data[DOMAIN]["thermostat_bus_stats"][entry.entry_id]
    # Its entities go at the next setup, except one that another converter carries by then.
    assert _rows(hass, entry) == rows
    assert _state(hass, light).state == "unavailable"
    await _feed(hass, main, HEATING)
    assert _carrier(hass, room) == MAIN
    await running_converters(hass, entry).stop()
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    with patch.object(manager, "async_forward_entry_setups", new=AsyncMock()):
        await _setup(hass, entry)
    left = {row[1] for row in _rows(hass, entry).values()}
    assert room in left and light not in left
    assert f"connectivity:{first_id}" not in _rows(hass, entry)
    await running_converters(hass, entry).stop()
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


@pytest.mark.asyncio
async def test_converters_deleted_after_a_refused_unload_stop_at_once(hass, rig, caplog):
    entry = rig.entry
    await _two(hass, rig)
    await _add(hass, entry, SECOND)
    running = _running(hass, entry)
    main = running[MAIN]
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        await _edit(hass, entry, _id(entry, FIRST), **{RELEASE: True})
        assert entry.state is ConfigEntryState.FAILED_UNLOAD
        assert not any(rig.stops[gateway] for gateway in running.values())
        for host in (FIRST, SECOND):
            key = _id(entry, host)
            with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload:
                result = await _submit(hass, entry, key, remove_converter=True)
                assert result["reason"] == "reconfigure_restart_required"
                reload.assert_not_called()
            assert "OperationNotAllowed" not in caplog.text
            gateway = running[host]
            assert rig.stops[gateway] == 1 and not gateway.conn._is_connected() and not gateway.platform_unsubs
            assert gateway._task_reader is not None and gateway._task_reader.done()
            assert key not in hass.data[DOMAIN]["thermostat_bus_stats"][entry.entry_id]
    assert "converters" not in entry.data and _running(hass, entry) == {MAIN: main}
    assert rig.stops[main] == 0 and main.conn._is_connected()


@pytest.mark.asyncio
async def test_rows_of_a_deleted_converter_go_only_after_a_good_setup(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    _, first = await _two(hass, rig)
    first_id = _id(entry, FIRST)
    await _feed(hass, first, REPORT, HEATING)
    light, room, rows = _entity(hass, entry, LIGHT), _entity(hass, entry, ROOM), _rows(hass, entry)
    with patch.object(manager, "async_forward_entry_setups", side_effect=RuntimeError("synthetic forwarding failure")):
        await _edit(hass, entry, first_id, remove_converter=True)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert _rows(hass, entry) == rows and _carrier(hass, light) == first_id
    forward = manager.async_forward_entry_setups

    async def reported(config_entry, platforms):
        _running(hass, entry)[MAIN].controller.feed(HEATING)
        await forward(config_entry, platforms)

    # The other converter reports the room before the rows go.
    with patch.object(manager, "async_forward_entry_setups", side_effect=reported):
        assert await manager.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _rows(hass, entry) == {
        uid: row for uid, row in rows.items() if uid.startswith("5-") or uid == f"connectivity:{MAIN}"
    }
    assert _carrier(hass, room) == MAIN and _state(hass, room).state == "heat"
    assert set(_devices(hass, entry)) == {WALLPAD, "난방"}


# Conversion of an entry stored by an earlier version


def _line_of(host, title="현관", **data):
    return ConfigSubentry(
        data=MappingProxyType({"host": host, "port": 8899, **data}), subentry_type="line", title=title, unique_id=host,
    )


class _Old:
    """An entry as version 2.7.0 stored it, with its devices and entity rows."""

    def __init__(self, hass, *lines, title=MAIN, **data):
        self.hass = hass
        self.entry = MockConfigEntry(
            domain=DOMAIN, title=title, unique_id=MAIN, data={"host": MAIN, "port": 8899, **data}, minor_version=1
        )
        self.entry.add_to_hass(hass)
        self.lines = {None: None}
        for line in lines:
            hass.config_entries.async_add_subentry(self.entry, line)
            self.lines[line.unique_id] = line.subentry_id
        self.areas = {}
        self.devices = {}
        for host in (MAIN, *(line.unique_id for line in lines)):
            self.device(host, host if host != MAIN else None)

    def area(self, name):
        if name is not None and name not in self.areas:
            areas = ar.async_get(self.hass)
            self.areas[name] = (areas.async_get_area_by_name(name) or areas.async_create(name)).id
        return self.areas.get(name)

    def device(self, identifier, line=None, area=None, name=None):
        registry = dr.async_get(self.hass)
        host = line or MAIN
        parent = self.devices.get(host)
        device = registry.async_get_or_create(
            config_entry_id=self.entry.entry_id, config_subentry_id=self.lines[line],
            identifiers={(DOMAIN, identifier)}, name=identifier,
            connections={(host, identifier)} if parent else None,
            via_device_id=parent,
        )
        registry.async_update_device(device.id, area_id=self.area(area), name_by_user=name)
        self.devices[identifier] = device.id
        return device.id

    def row(self, domain, prefix, device, line=None, **changes):
        registry = er.async_get(self.hass)
        kind = prefix.partition("-")[0]
        row = registry.async_get_or_create(
            domain, DOMAIN, f"{prefix}:{line or MAIN}", config_entry=self.entry,
            config_subentry_id=self.lines[line], device_id=self.devices[device], has_entity_name=True,
            original_name=changes.pop("original_name", f"옛 이름 {kind}"),
        )
        if changes:
            registry.async_update_entity(row.entity_id, **changes)
        return row.entity_id

    async def start(self):
        await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()

    def snapshot(self):
        """Everything of the entry that a later start must not change."""
        return (
            dict(self.entry.data), self.entry.title, self.entry.minor_version,
            sorted((
                (row.id, row.entity_id, row.unique_id, row.name, row.icon, row.disabled_by, row.area_id,
                 row.device_id, row.options.get(DOMAIN), row.original_name)
                for row in _registry_rows(self.hass, self.entry)
            ), key=str),
            sorted((
                (device.id, device.name, device.name_by_user, device.area_id, device.via_device_id,
                 tuple(device.identifiers))
                for device in dr.async_entries_for_config_entry(dr.async_get(self.hass), self.entry.entry_id)
            ), key=str),
        )


def _elevator_house(hass):
    """Heating and a virtual gas valve on the entry, the elevator on a line, two empty group devices."""
    for switch in ("switch.main_breaker", "switch.main_cut"):
        hass.states.async_set(switch, "on")
    old = _Old(
        hass, _line_of(FIRST, "승강기", connected_devices=["elevator"], elevator_line="panel"),
        **{**_valve("main"), "connected_devices": ["thermostat", "virtual_gasvalve"], "ack_wait": 2.0},
    )
    old.device("KOCOM THERMOSTAT", area="거실", name="우리 난방")
    old.device(f"virtual_gasvalve:{MAIN}", area="주방", name="우리 밸브")
    old.device("KOCOM", area="창고")
    old.device("KOCOM LIGHT")
    old.device(f"KOCOM:{FIRST}", FIRST, area="현관")
    ids = {
        "status": old.row("binary_sensor", "connectivity", MAIN),
        "room": old.row("climate", "5-1_0-0", "KOCOM THERMOSTAT", name="안방 난방", icon="mdi:fire"),
        "error": old.row("binary_sensor", "5-1_0-3", "KOCOM THERMOSTAT", disabled_by=er.RegistryEntryDisabler.USER),
        "valve": old.row("binary_sensor", "virtual_gasvalve", f"virtual_gasvalve:{MAIN}", name="밸브"),
        "line": old.row("binary_sensor", "connectivity", FIRST, FIRST),
        "call": old.row("switch", "9-0_0-0", f"KOCOM:{FIRST}", FIRST, name="승강기 호출"),
        "direction": old.row("sensor", "9-0_0-1", f"KOCOM:{FIRST}", FIRST),
        "floor": old.row("sensor", "9-0_0-2", f"KOCOM:{FIRST}", FIRST, area_id=old.area("서재")),
    }
    return old, ids


def _assert_elevator_house(hass, old, ids, before):
    entry = old.entry
    assert (entry.title, entry.minor_version, entry.unique_id) == (WALLPAD, 2, MAIN) and not entry.subentries
    first, second = converters(entry.data)
    assert first["id"] == entry.data["wallpad_id"] == MAIN and first["ack_wait"] == 2.0
    assert second == {
        "id": FIRST, "name": "승강기", "host": FIRST, "port": 8899, "connected_devices": ["elevator"],
        "elevator_line": "panel",
    }
    assert _rows(hass, entry) == {
        (uid.replace(FIRST, MAIN) if uid[0] == "9" else uid): row for uid, row in before.items()
    }
    devices = _devices(hass, entry)
    assert set(devices) == {WALLPAD, "난방", "가스밸브", "엘리베이터"}
    assert devices["난방"].id == old.devices["KOCOM THERMOSTAT"] and devices["난방"].name_by_user == "우리 난방"
    assert devices["가스밸브"].id == old.devices[f"virtual_gasvalve:{MAIN}"]
    assert devices["가스밸브"].name_by_user == "우리 밸브"
    assert devices[WALLPAD].id == old.devices[MAIN]
    # The new device took the area over, so its entities need none of their own.
    assert devices["엘리베이터"].area_id == old.area("현관") and _row(hass, ids["call"]).area_id is None
    assert all(device.via_device_id == old.devices[MAIN] for name, device in devices.items() if name != WALLPAD)
    for name, area in {
        "room": "거실", "error": "거실", "valve": "주방", "call": "현관", "direction": "현관", "floor": "서재",
    }.items():
        assert _area(hass, ids[name]) == old.area(area), name
    assert (_row(hass, ids["room"]).name, _row(hass, ids["room"]).icon) == ("안방 난방", "mdi:fire")
    assert _row(hass, ids["error"]).disabled_by is er.RegistryEntryDisabler.USER
    for name, converter in (("room", MAIN), ("error", MAIN), ("call", FIRST), ("direction", FIRST), ("floor", FIRST)):
        assert _carrier(hass, ids[name]) == converter


@pytest.mark.asyncio
async def test_elevator_line_becomes_a_converter(hass, rig):
    await hass.config_entries.async_remove(rig.entry.entry_id)
    old, ids = _elevator_house(hass)
    before = _rows(hass, old.entry)
    await old.start()
    assert old.entry.state is ConfigEntryState.LOADED
    _assert_elevator_house(hass, old, ids, before)
    converted = old.snapshot()
    assert set(_running(hass, old.entry)) == {MAIN, FIRST}
    rig.writes.clear()
    # The call reaches the elevator's own converter before any report.
    with patch.object(gateway_module, "SEND_RETRY_MAX", 1), pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_on", {"entity_id": ids["call"]}, blocking=True)
    assert [packet.hex() for packet in rig.writes[FIRST]] == ["aa5530bc0044ff5400010100000000000000850d0d"]
    assert not [packet for packet in rig.writes[MAIN] if packet[5] == 0x44]
    assert await hass.config_entries.async_reload(old.entry.entry_id)
    await hass.async_block_till_done()
    assert old.snapshot() == converted


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["options", "rows", "device", "area", "store", "line", "remove_device"])
async def test_interrupted_conversion_is_completed_by_the_next_start(hass, rig, step):
    await hass.config_entries.async_remove(rig.entry.entry_id)
    manager = hass.config_entries
    old, ids = _elevator_house(hass)
    before = _rows(hass, old.entry)
    entities, devices = er.async_get(hass), dr.async_get(hass)
    target, name = {
        "options": (entities, "async_update_entity_options"), "rows": (entities, "async_update_entity"),
        "device": (devices, "async_get_or_create"), "area": (devices, "async_update_device"),
        "store": (manager, "async_update_entry"), "line": (manager, "async_remove_subentry"),
        "remove_device": (devices, "async_remove_device"),
    }[step]
    original = getattr(target, name)
    calls = 0
    fail_at = None

    def counted(*args, **kwargs):
        nonlocal calls
        if old.entry.minor_version < 2:
            calls += 1
            if calls == fail_at:
                raise RuntimeError("synthetic conversion failure")
        return original(*args, **kwargs)

    with patch.object(target, name, side_effect=counted):
        await old.start()
    assert old.entry.state is ConfigEntryState.LOADED
    total = calls
    assert total > 0
    for pos in range(total):
        await manager.async_remove(old.entry.entry_id)
        await hass.async_block_till_done()
        entities.deleted_entities.clear()
        devices._deleted_devices.clear()
        old, ids = _elevator_house(hass)
        before = _rows(hass, old.entry)
        assert old.entry.minor_version == 1
        assert all("converter" not in row.options.get(DOMAIN, {}) for row in _registry_rows(hass, old.entry))
        calls, fail_at = 0, pos + 1
        with patch.object(target, name, side_effect=counted):
            await old.start()
        assert calls >= fail_at and old.entry.minor_version == 1
        assert old.entry.state is not ConfigEntryState.LOADED
        assert entities.async_get(ids["room"]) is not None
        old.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        await old.start()
        assert old.entry.state is ConfigEntryState.LOADED
        _assert_elevator_house(hass, old, ids, before)


@pytest.mark.asyncio
async def test_mixed_group_and_customised_rows(hass, rig):
    await hass.config_entries.async_remove(rig.entry.entry_id)
    old = _Old(hass, title="우리 집")
    old.device("KOCOM", area="현관", name="모둠")
    old.device("KOCOM LIGHT", area="거실")
    rows = {
        "gas": old.row("switch", "8-0_0-0", "KOCOM", name="밸브", new_entity_id="switch.my_valve"),
        "fan": old.row("fan", "7-0_0-0", "KOCOM"),
        "call": old.row("switch", "9-0_0-0", "KOCOM", area_id=old.area("서재")),
        "motion": old.row("binary_sensor", "10-0_0-0", "KOCOM", hidden_by=er.RegistryEntryHider.USER),
        "light": old.row("light", "1-1_0-0", "KOCOM LIGHT"),
        "cutoff": old.row("binary_sensor", "2-255_0-0", "KOCOM LIGHT"),
        "unknown": old.row("sensor", "99-0_0-0", "KOCOM LIGHT"),
    }
    rows["gas"] = "switch.my_valve"
    # A device the user disabled: its rows stay disabled on an enabled one.
    dr.async_get(hass).async_update_device(old.devices["KOCOM LIGHT"], disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    before = _rows(hass, old.entry)
    await old.start()
    assert old.entry.title == "우리 집" and "converters" not in old.entry.data
    assert before.items() <= _rows(hass, old.entry).items()
    devices = _devices(hass, old.entry)
    assert set(devices) == {WALLPAD, "조명", "일괄소등", "환기", "가스밸브", "엘리베이터", "움직임 감지기"}
    assert devices["환기"].id == old.devices["KOCOM"] and devices["환기"].name_by_user == "모둠"
    assert devices["조명"].id == old.devices["KOCOM LIGHT"] and devices["조명"].disabled
    assert all(devices[name].name_by_user is None for name in ("가스밸브", "엘리베이터", "움직임 감지기", "일괄소등"))
    for name, area in {
        "gas": "현관", "fan": "현관", "call": "서재", "motion": "현관", "light": "거실", "cutoff": "거실",
    }.items():
        assert _area(hass, rows[name]) == old.area(area), name
        assert _row(hass, rows[name]).disabled == (name in ("light", "cutoff")), name
        assert _carrier(hass, rows[name]) == MAIN


@pytest.mark.asyncio
async def test_default_names_of_resting_rows_are_shortened(hass, rig):
    await hass.config_entries.async_remove(rig.entry.entry_id)
    old = _Old(hass, connected_devices=["light"])
    hass.config.language = "ko"
    old.device("KOCOM THERMOSTAT")
    old.device(f"virtual_gasvalve:{MAIN}")
    room = old.row("climate", "5-1_0-0", "KOCOM THERMOSTAT", original_name="난방 1-0", translation_key="thermostat")
    # Version 2.7.0 gave the virtual valve's entity neither a name nor a translation key.
    valve = old.row("binary_sensor", "virtual_gasvalve", f"virtual_gasvalve:{MAIN}", original_name=None)
    await old.start()
    for entity_id in (room, valve):
        # Home Assistant does this for every row at its own start.
        _row(hass, entity_id).write_unavailable_state(hass)
    assert _state(hass, room).name == "난방 1-0" and _state(hass, valve).name == "가스밸브 가상 단말기"
    assert (_row(hass, room).original_name, _row(hass, valve).original_name) == ("1-0", "가상 단말기")


@pytest.mark.asyncio
async def test_rooms_of_one_function_keep_their_areas(hass, rig):
    await hass.config_entries.async_remove(rig.entry.entry_id)
    old = _Old(hass, _line_of(FIRST), _line_of(SECOND, "별채"))
    old.device("KOCOM THERMOSTAT", area="거실")
    old.device(f"KOCOM THERMOSTAT:{FIRST}", FIRST, area="안방")
    old.device(f"KOCOM THERMOSTAT:{SECOND}", SECOND)
    rows = [
        old.row("climate", "5-1_0-0", "KOCOM THERMOSTAT"),
        old.row("climate", "5-2_0-0", f"KOCOM THERMOSTAT:{FIRST}", FIRST),
        # Home Assistant gives no area of its own to an entity without a name.
        old.row("climate", "5-3_0-0", f"KOCOM THERMOSTAT:{FIRST}", FIRST, original_name=None),
        old.row("climate", "5-4_0-0", f"KOCOM THERMOSTAT:{SECOND}", SECOND),
    ]
    before = _rows(hass, old.entry)
    await old.start()
    assert old.entry.state is ConfigEntryState.LOADED
    assert sorted(_rows(hass, old.entry).values())  == sorted({**before, **{
        uid: row for uid, row in _rows(hass, old.entry).items() if uid.startswith("connectivity:")
    }}.values())
    assert [_area(hass, row) for row in rows] == [old.area(name) for name in ("거실", "안방", "거실", "거실")]
    assert {_row(hass, row).device_id for row in rows} == {old.devices["KOCOM THERMOSTAT"]}
    assert [_carrier(hass, row) for row in rows] == [MAIN, FIRST, FIRST, SECOND]
    assert set(_devices(hass, old.entry)) == {WALLPAD, "난방"}


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [True, False])
async def test_one_of_two_entities_for_the_same_device_goes_on(hass, rig, caplog, own):
    await hass.config_entries.async_remove(rig.entry.entry_id)
    old = _Old(hass, _line_of(FIRST), _line_of(SECOND, "별채"))
    rows = []
    for line in ((None,) if own else ()) + (FIRST, SECOND):
        group = old.device(f"KOCOM OUTLET:{line}" if line else "KOCOM OUTLET", line)
        assert group
        rows.append(old.row("switch", "4-1_0-0", f"KOCOM OUTLET:{line}" if line else "KOCOM OUTLET", line))
    kept, *others = rows
    before = {row: _row(hass, row).unique_id for row in rows}
    hass.states.async_set("switch.relay", "off")
    hass.config_entries.async_update_entry(old.entry, data={
        **old.entry.data, "connected_devices": ["outlet", "virtual_gasvalve"],
        "virtual_gasvalve_master": others[-1], "virtual_gasvalve_cut_relay": "switch.relay",
    })
    await old.start()
    assert _row(hass, kept).unique_id == f"4-1_0-0:{MAIN}" and _carrier(hass, kept) == (MAIN if own else FIRST)
    assert {_row(hass, row).device_id for row in rows} == {_devices(hass, old.entry)["콘센트"].id}
    for row in others:
        assert _row(hass, row).unique_id == before[row]
        assert any(kept in record.message and row in record.message and "가상 단말기" in record.message
                   and record.levelname == "WARNING" for record in caplog.records)
    valve = next(row.entity_id for row in _registry_rows(hass, old.entry) if row.unique_id.startswith("virtual"))
    for _ in range(2):
        for gateway in _running(hass, old.entry).values():
            await _feed(hass, gateway, OUTLET)
        assert _state(hass, kept).state == "on"
        assert all(_unprovided(hass, row) for row in others)
        # The valve reports nothing rather than open when it cannot see one of its switches.
        assert _state(hass, valve).state == "unavailable"
        assert getattr(_running(hass, old.entry)[MAIN].virtual_gasvalve, "state", True) is None
        assert await hass.config_entries.async_reload(old.entry.entry_id)
        await hass.async_block_till_done()
    # A cut request still calls both switches in the safe direction, and the other one alone can prove it closed.
    calls = []
    hass.bus.async_listen("call_service", lambda event: calls.append(
        (event.data["service"], event.data["service_data"]["entity_id"])
    ))
    await _feed(hass, _running(hass, old.entry)[MAIN], _packet("30bc002c000100020000000000000000"))
    assert sorted(calls) == sorted([("turn_off", others[-1]), ("turn_on", "switch.relay")])
    hass.states.async_set("switch.relay", "on")
    await hass.async_block_till_done()
    assert _state(hass, valve).state == "off"
    # They belong to the user now, also when their former converter is deleted.
    await _edit(hass, old.entry, SECOND, remove_converter=True)
    assert _row(hass, others[-1]).unique_id == before[others[-1]]


@pytest.mark.asyncio
async def test_virtual_valve_stays_apart_from_a_leftover_real_one(hass, rig):
    await hass.config_entries.async_remove(rig.entry.entry_id)
    for switch in ("breaker", "cut"):
        for prefix in ("main", "first"):
            hass.states.async_set(f"switch.{prefix}_{switch}", "on")
    old = _Old(hass, _line_of(FIRST, **_valve("first")), **_valve("main"))
    old.device("KOCOM", area="창고", name="옛 밸브")
    real = old.row("switch", "8-0_0-0", "KOCOM")
    valves = {}
    for host, line, area in ((MAIN, None, "주방"), (FIRST, FIRST, "다용도실")):
        old.device(f"virtual_gasvalve:{host}", line, area=area, name=f"밸브 {area}")
        valves[host] = old.row("binary_sensor", "virtual_gasvalve", f"virtual_gasvalve:{host}", line)
    before = _rows(hass, old.entry)
    await old.start()
    after = _rows(hass, old.entry)
    assert before.items() <= after.items()
    group = _device(hass, old.devices["KOCOM"])
    assert (group.name, group.name_by_user, group.identifiers) == ("가스밸브", "옛 밸브", {(DOMAIN, "KOCOM GASVALVE")})
    assert group.area_id == old.area("창고")
    assert _row(hass, real).device_id == group.id and _unprovided(hass, real)
    for host, area in ((MAIN, "주방"), (FIRST, "다용도실")):
        device = _device(hass, old.devices[f"virtual_gasvalve:{host}"])
        assert (device.name, device.name_by_user, device.area_id) == ("가스밸브", f"밸브 {area}", old.area(area))
        assert device.identifiers == {(DOMAIN, f"virtual_gasvalve:{host}")} and device.config_subentry_id is None
        assert _row(hass, valves[host]).device_id == device.id
        assert _state(hass, valves[host]).state != "unavailable"


# Bringing in another entry


async def _merge(hass, entry, source, name="현관"):
    return await _submit(hass, entry, "merge", name=name, entry=source.entry_id)


async def _merge_form(hass, entry):
    form = await _choose(hass, entry, "merge")
    assert form["type"] == "form" and form["step_id"] == "merge"
    return form["flow_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", [True, False])
async def test_separate_entry_joins_with_its_rows(hass, rig, loaded):
    entry = rig.entry
    manager = hass.config_entries
    for switch in ("switch.first_breaker", "switch.first_cut"):
        hass.states.async_set(switch, "on")
    source = _separate(hass, ack_wait=2.0, **_valve("first"))
    await _setup(hass, entry)
    assert source.state is ConfigEntryState.LOADED
    third = await _add(hass, source, SECOND, name="별채")
    await _feed(hass, _running(hass, entry)[MAIN], HEATING)
    running = _running(hass, source)
    await _feed(hass, running[FIRST], REPORT, OUTLET, _heating(22, room=2))
    await _feed(hass, running[SECOND], _heating(22, room=3))
    entities, devices = er.async_get(hass), dr.async_get(hass)
    areas = {name: ar.async_get(hass).async_create(name).id for name in ("현관", "거실", "안방")}
    light = _entity(hass, source, LIGHT)
    entities.async_update_entity(light, name="내 조명", area_id=areas["현관"], new_entity_id="light.mine", icon="mdi:lamp")
    outlet = _entity(hass, source, DeviceKey(DeviceType.OUTLET, 1, 0, SubType.NONE))
    entities.async_update_entity(outlet, disabled_by=er.RegistryEntryDisabler.USER)
    unnamed = _entity(hass, source, DeviceKey(DeviceType.THERMOSTAT, 3, 0, SubType.NONE))
    named = _entity(hass, source, DeviceKey(DeviceType.THERMOSTAT, 2, 0, SubType.NONE))
    own, theirs = _devices(hass, entry), _devices(hass, source)
    devices.async_update_device(own["난방"].id, area_id=areas["거실"])
    devices.async_update_device(theirs["난방"].id, area_id=areas["안방"])
    devices.async_update_device(theirs["조명"].id, name_by_user="내 묶음", area_id=areas["거실"])
    assert await manager.async_unload(source.entry_id)
    entities.async_update_entity(unnamed, original_name=None)
    # Home Assistant 2026.8 split a formerly shared group into copies like this one.
    group = _device(hass, theirs["조명"].id)
    devices._devices[group.id] = attr.evolve(
        group, via_device_id=own[WALLPAD].id, has_composite_identifiers=True, connections={(MAIN, "copy")},
    )
    devices._devices[own["난방"].id] = attr.evolve(
        _device(hass, own["난방"].id), has_composite_identifiers=True, connections={(MAIN, "copy")},
    )
    if loaded:
        await _setup(hass, source)  # its entity names itself again
    before, theirs_before = _rows(hass, entry), _rows(hass, source)
    old = _running(hass, source) if loaded else {}
    with patch.object(manager, "async_reload", wraps=manager.async_reload) as reload_entry:
        result = await _merge(hass, entry, source)
        assert result["type"] == "abort" and result["reason"] == "merged"
        reload_entry.assert_awaited_once_with(entry.entry_id)
    assert manager.async_entries(DOMAIN) == [entry] and entry.state is ConfigEntryState.LOADED
    assert all(rig.stops[gateway] == 1 for gateway in old.values())
    _, joined, further = converters(entry.data)
    assert joined == {**converters(source.data)[0], "name": "현관"} and joined["ack_wait"] == 2.0
    assert further == converters(source.data)[1] and further["id"] == third
    expected = {
        **before,
        **{(uid if uid[0] in "cv" else uid.replace(FIRST, MAIN)): row for uid, row in theirs_before.items()},
    }
    row = _row(hass, "light.mine")
    assert (row.name, row.area_id, row.icon) == ("내 조명", areas["현관"], "mdi:lamp")
    assert _row(hass, outlet).disabled_by is er.RegistryEntryDisabler.USER
    assert [_carrier(hass, name) for name in ("light.mine", outlet, named, unnamed)] == [FIRST, FIRST, FIRST, third]
    after = _devices(hass, entry)
    assert set(after) == {WALLPAD, "난방", "조명", "콘센트", "가스밸브"}
    assert {name: after[name].id for name in after} == {**{name: theirs[name].id for name in theirs}, **{
        name: own[name].id for name in own
    }}
    assert after["조명"].name_by_user == "내 묶음"
    assert not any(after[name].connections for name in ("조명", "콘센트", "가스밸브"))
    assert all(len(device.identifiers) == 1 for device in after.values())
    # A named room keeps its area; one without a name takes that of the device it joined.
    assert (_area(hass, named), _area(hass, unnamed)) == (areas["안방"], areas["안방" if loaded else "거실"])
    assert all(device.via_device_id == (None if name == WALLPAD else own[WALLPAD].id) for name, device in after.items())
    for _ in range(2):
        gateways = _running(hass, entry)
        assert set(gateways) == {MAIN, FIRST, SECOND}
        await _feed(hass, gateways[FIRST], REPORT)
        assert _state(hass, "light.mine").state == "on"
        assert _rows(hass, entry) == expected
        assert {device.id for device in _devices(hass, entry).values()} == {device.id for device in after.values()}
        assert await manager.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    form = await manager.flow.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
    options = form["data_schema"].schema["converter"].config["options"]
    assert "merge" not in {option["value"] for option in options}


@pytest.mark.asyncio
async def test_named_row_without_an_area_takes_that_of_the_device_it_joins(hass, rig):
    entry = rig.entry
    source = _separate(hass)
    await _setup(hass, entry)
    await _feed(hass, _running(hass, entry)[MAIN], HEATING)
    await _feed(hass, _running(hass, source)[FIRST], _heating(22, room=2))
    area = ar.async_get(hass).async_create("거실").id
    device = _devices(hass, entry)["난방"]
    dr.async_get(hass).async_update_device(device.id, area_id=area)
    named = _entity(hass, source, DeviceKey(DeviceType.THERMOSTAT, 2, 0, SubType.NONE))
    assert _row(hass, named).original_name and _area(hass, named) is None
    assert (await _merge(hass, entry, source))["reason"] == "merged"
    row = _row(hass, named)
    assert (row.device_id, row.area_id, _area(hass, named)) == (device.id, None, area)


@pytest.mark.asyncio
async def test_second_entity_of_a_converted_entry_joins_too(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    old = _Old.__new__(_Old)
    old.hass, old.entry = hass, _separate(hass, SECOND)
    hass.config_entries.async_add_subentry(old.entry, _line_of(FIRST))
    (line,) = old.entry.subentries
    rows = [
        er.async_get(hass).async_get_or_create(
            "switch", DOMAIN, f"4-1_0-0:{host}", config_entry=old.entry, config_subentry_id=sub,
        ).entity_id
        for host, sub in ((SECOND, None), (FIRST, line))
    ]
    await old.start()
    assert old.entry.state is ConfigEntryState.LOADED
    assert (await _merge(hass, entry, old.entry))["reason"] == "merged"
    assert [_row(hass, row).unique_id for row in rows] == [f"4-1_0-0:{MAIN}", f"4-1_0-0:{FIRST}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["source", "entry", "both", "conflict"])
async def test_refused_merge_changes_nothing(hass, rig, why):
    entry = rig.entry
    manager = hass.config_entries
    source = _separate(hass)
    await _setup(hass, entry)
    if why == "conflict":
        for item, host in ((entry, MAIN), (source, FIRST)):
            await _feed(hass, _running(hass, item)[host], REPORT)
    before = _rows(hass, source), _rows(hass, entry), dict(source.data), dict(entry.data)
    if why in ("entry", "both"):
        assert await manager.async_unload(entry.entry_id)
    if why == "both":
        assert await manager.async_unload(source.entry_id)
    with patch.object(
        manager, "async_unload_platforms", return_value=False
    ) if why == "source" else patch.object(manager, "async_reload"):
        result = await _merge(hass, entry, source)
    assert result["type"] == "abort" and result["reason"] == ("merge_conflict" if why == "conflict" else "merge_failed")
    assert (_rows(hass, source), _rows(hass, entry), dict(source.data), dict(entry.data)) == before
    assert manager.async_get_entry(source.entry_id) is source
    assert source.state is {
        "source": ConfigEntryState.FAILED_UNLOAD, "both": ConfigEntryState.NOT_LOADED,
    }.get(why, ConfigEntryState.LOADED)


@pytest.mark.asyncio
async def test_merge_form_errors_and_choices(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    source = _separate(hass)
    named = _separate(hass, SECOND, title="주방")
    disabled = MockConfigEntry(
        domain=DOMAIN, data={"host": "disabled.invalid", "port": 8899}, disabled_by=ConfigEntryDisabler.USER
    )
    disabled.add_to_hass(hass)
    await _setup(hass, entry)
    source_title = source.title
    form = await _choose(hass, entry, "merge")
    assert form["data_schema"].schema["entry"].config["options"] == [
        {"value": source.entry_id, "label": f"{source_title} ({FIRST})" if source_title != FIRST else FIRST},
        {"value": named.entry_id, "label": f"주방 ({SECOND})"},
    ]
    form = await manager.flow.async_configure(form["flow_id"], {"name": " ", "entry": source.entry_id})
    assert form["errors"] == {"name": "invalid_name"}
    assert (await _submit(hass, entry, "add", name="현관", host=FIRST))["reason"] == "already_configured"
    assert "converters" not in entry.data


@pytest.mark.asyncio
async def test_converter_starts_only_after_the_whole_merge(hass, rig, monkeypatch):
    entry = rig.entry
    manager = hass.config_entries
    source = _separate(hass)
    await _setup(hass, entry)
    old = _running(hass, source)[FIRST]
    await _feed(hass, old, REPORT)
    before = sorted(_rows(hass, source).values())
    seen = []
    start = KocomGateway.async_start

    async def started(gateway):
        if gateway.host == FIRST:
            seen.append((
                old.conn._is_connected(), set(before) <= set(_rows(hass, entry).values()),
                manager.async_get_entry(source.entry_id),
            ))
        await start(gateway)

    monkeypatch.setattr(KocomGateway, "async_start", started)
    assert (await _merge(hass, entry, source))["reason"] == "merged"
    assert seen == [(False, True, None)]


@pytest.mark.asyncio
async def test_second_merge_waits_for_the_reload_of_the_first(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    sources = [_separate(hass, host) for host in (FIRST, SECOND)]
    await _setup(hass, entry)
    before = [row for item in (entry, *sources) for row in _rows(hass, item).values()]
    # Both dialogs are open before either is sent.
    listed = [
        await manager.flow.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
        for _ in sources
    ]
    forms = [await manager.flow.async_configure(form["flow_id"], {"converter": "merge"}) for form in listed]
    rig.pending[MAIN] = asyncio.Event()
    rig.started[MAIN].clear()
    values = [{"name": source.data["host"], "entry": source.entry_id} for source in sources]
    assert (await manager.flow.async_configure(forms[0]["flow_id"], values[0]))["reason"] == "merged"
    await asyncio.wait_for(rig.started[MAIN].wait(), 5)
    assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    second = asyncio.create_task(manager.flow.async_configure(forms[1]["flow_id"], values[1]))
    await asyncio.sleep(0.05)
    assert not second.done() and sources[1].state is ConfigEntryState.LOADED
    rig.pending[MAIN].set()
    assert (await asyncio.wait_for(second, 5))["reason"] == "merged"
    await hass.async_block_till_done()
    assert manager.async_entries(DOMAIN) == [entry] and entry.state is ConfigEntryState.LOADED
    assert sorted(_rows(hass, entry).values()) == sorted(before)
    assert set(_running(hass, entry)) == {MAIN, FIRST, SECOND}


@pytest.mark.asyncio
async def test_opposite_merges_at_once_do_not_block_each_other(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    other = _separate(hass)
    await _setup(hass, entry)
    forms = [(await _merge_form(hass, target), source) for target, source in ((entry, other), (other, entry))]
    results = await asyncio.wait_for(asyncio.gather(*(
        manager.flow.async_configure(form, {"name": "현관", "entry": source.entry_id}) for form, source in forms
    )), 10)
    assert sorted(result["reason"] for result in results) in (["merge_failed", "merged"], ["merge_failed"] * 2)
    await hass.async_block_till_done()
    hosts = [part["host"] for item in manager.async_entries(DOMAIN) for part in converters(item.data)]
    assert sorted(hosts) == sorted([MAIN, FIRST])


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["removed", "converter", "settings", "disabled", "reload"])
async def test_entry_that_changed_meanwhile_is_not_merged(hass, rig, why):
    entry = rig.entry
    manager = hass.config_entries
    source = _separate(hass, title="주방")
    await _setup(hass, entry)
    flow = await _merge_form(hass, entry)
    unload = manager.async_unload

    async def unloaded(entry_id, **kwargs):
        first = source.state is ConfigEntryState.LOADED and "_lock" not in kwargs
        if first and why == "reload":
            hass.loop.call_soon(manager.async_schedule_reload, source.entry_id)
        if first and why == "disabled":
            hass.loop.call_soon(
                hass.async_create_task, manager.async_set_disabled_by(source.entry_id, ConfigEntryDisabler.USER)
            )
        result = await unload(entry_id, **kwargs)
        if first and why == "converter":
            manager.async_update_entry(source, data={
                **source.data, "converters": [{"id": "added", "name": "추가", "host": SECOND, "port": 8899}],
            })
        if first and why == "settings":
            manager.async_update_entry(source, data={**source.data, "ack_wait": 3.0})
        return result

    values = {"name": "현관", "entry": source.entry_id}
    if why == "removed":
        other = _separate(hass, SECOND)
        await manager.async_remove(source.entry_id)
        result = await manager.flow.async_configure(flow, values)
        assert manager.async_entries(DOMAIN) == [entry, other]
    else:
        before = _rows(hass, source), _rows(hass, entry)
        with patch.object(manager, "async_unload", side_effect=unloaded):
            result = await manager.flow.async_configure(flow, values)
            await hass.async_block_till_done()
        if why == "converter":
            assert before[0].items() <= _rows(hass, source).items() and _rows(hass, entry) == before[1]
        else:
            assert (_rows(hass, source), _rows(hass, entry)) == before
        # Unloaded for the merge, it is loaded again unless the user disabled it.
        assert source.state is (ConfigEntryState.NOT_LOADED if why == "disabled" else ConfigEntryState.LOADED)
    assert result["reason"] == "merge_failed" and "converters" not in entry.data


@pytest.mark.asyncio
async def test_receiver_removed_while_the_form_is_open(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    source = _separate(hass)
    await _setup(hass, entry)
    await _feed(hass, _running(hass, source)[FIRST], REPORT)
    before = _rows(hass, source), dict(source.data)
    flow = await _merge_form(hass, entry)
    await manager.async_remove(entry.entry_id)
    result = await manager.flow.async_configure(flow, {"name": "현관", "entry": source.entry_id})
    assert (result["type"], result["reason"]) == ("abort", "merge_failed")
    await hass.async_block_till_done()
    assert manager.async_entries(DOMAIN) == [source] and source.state is ConfigEntryState.LOADED
    assert (_rows(hass, source), dict(source.data)) == before


@pytest.mark.asyncio
async def test_merged_converter_survives_a_refused_reload(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    source = _separate(hass)
    await _setup(hass, entry)
    await _feed(hass, _running(hass, entry)[MAIN], HEATING)
    await _feed(hass, _running(hass, source)[FIRST], REPORT)
    before = sorted([*_rows(hass, source).values(), *_rows(hass, entry).values()])
    with patch.object(manager, "async_reload", return_value=False):
        assert (await _merge(hass, entry, source))["reason"] == "merged"
    assert sorted(_rows(hass, entry).values()) == before and set(_running(hass, entry)) == {MAIN}
    group = _device(hass, _row(hass, _entity(hass, entry, LIGHT)).device_id)
    assert group.via_device_id == _devices(hass, entry)[WALLPAD].id
    assert await manager.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert sorted(_rows(hass, entry).values()) == before and set(_running(hass, entry)) == {MAIN, FIRST}


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["settings", "disabled", "conflict"])
async def test_entry_that_changed_during_the_wait_is_never_unloaded(hass, rig, why):
    entry = rig.entry
    manager = hass.config_entries
    source = _separate(hass)
    await _setup(hass, entry)
    old = _running(hass, source)[FIRST]
    await _feed(hass, old, REPORT)
    flow = await _merge_form(hass, entry)
    rig.pending[MAIN] = asyncio.Event()
    rig.started[MAIN].clear()
    reload_entry = asyncio.create_task(manager.async_reload(entry.entry_id))
    await asyncio.wait_for(rig.started[MAIN].wait(), 5)
    with patch.object(manager, "async_unload", wraps=manager.async_unload) as unload:
        merge = asyncio.create_task(
            manager.flow.async_configure(flow, {"name": "현관", "entry": source.entry_id})
        )
        await asyncio.sleep(0.05)
        assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS and not merge.done()
        if why == "settings":
            manager.async_update_entry(source, data={**source.data, "ack_wait": 3.0})
        elif why == "disabled":
            # Only the flag: its own unload would hide whether the merge unloads the entry.
            source.disabled_by = ConfigEntryDisabler.USER
        else:
            er.async_get(hass).async_get_or_create(
                "light", DOMAIN, f"{LIGHT.unique_id}:{MAIN}", config_entry=entry,
            )
        before = _rows(hass, source)
        rig.pending[MAIN].set()
        result = await asyncio.wait_for(merge, 5)
        assert await reload_entry
        await hass.async_block_till_done()
        unload.assert_not_called()
    assert result["reason"] == ("merge_conflict" if why == "conflict" else "merge_failed")
    assert source.state is ConfigEntryState.LOADED and rig.stops[old] == 0
    assert "converters" not in entry.data and _rows(hass, source) == before


@pytest.mark.asyncio
async def test_host_named_like_a_function_device_does_not_mix_devices(hass, rig):
    entry = rig.entry
    source = _separate(hass, "KOCOM")
    await _setup(hass, entry)
    await _feed(hass, _running(hass, source)["KOCOM"], VENTILATION)
    await _feed(hass, _running(hass, entry)[MAIN], REPORT)
    before = sorted([*_rows(hass, source).values(), *_rows(hass, entry).values()])
    assert (await _merge(hass, entry, source))["reason"] == "merged"
    assert sorted(_rows(hass, entry).values()) == before
    assert set(_devices(hass, entry)) == {WALLPAD, "환기", "조명"}


@pytest.mark.asyncio
async def test_empty_function_device_of_the_receiver_does_not_stop_a_merge(hass, rig):
    entry = rig.entry
    source = _separate(hass)
    await _setup(hass, entry)
    await _feed(hass, _running(hass, source)[FIRST], REPORT)
    before = sorted([*_rows(hass, source).values(), *_rows(hass, entry).values()])
    light = _entity(hass, source, LIGHT)
    group = _devices(hass, source)["조명"]
    devices = dr.async_get(hass)
    idle = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers=group.identifiers, name="조명")
    devices._devices[idle.id] = attr.evolve(
        idle, name_by_user="내 묶음", connections={(FIRST, "copy")}, has_composite_identifiers=True
    )
    assert (await _merge(hass, entry, source))["reason"] == "merged"
    await _feed(hass, _running(hass, entry)[FIRST], REPORT)
    assert sorted(_rows(hass, entry).values()) == before and _state(hass, light).state == "on"
    assert set(_devices(hass, entry)) == {WALLPAD, "조명"}
    assert _row(hass, light).device_id == idle.id and _device(hass, idle.id).name_by_user == "내 묶음"


# Running several converters


@pytest.mark.asyncio
async def test_hanging_converter_does_not_block_control_or_share_statistics(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    await _add(hass, entry, FIRST, connected_devices=["light"])
    second = await _add(hass, entry, SECOND, elevator_line="panel")
    assert await hass.config_entries.async_unload(entry.entry_id)
    rig.pending[SECOND] = asyncio.Event()
    rig.started[SECOND].clear()
    await asyncio.wait_for(_setup(hass, entry), 5)
    running = _running(hass, entry)
    assert rig.started[SECOND].is_set()
    assert _state(hass, _rows(hass, entry)[f"connectivity:{second}"][1]).state == "off"
    call = _entity(hass, entry, CALL)
    assert call.startswith("switch.") and _carrier(hass, call) == second
    assert running_converters(hass, entry).entities[CALL.key].gateway is running[SECOND]
    await _feed(hass, running[FIRST], REPORT)
    rig.writes.clear()
    await hass.services.async_call("light", "turn_off", {"entity_id": _entity(hass, entry, LIGHT)}, blocking=True)
    assert list(rig.writes) == [FIRST]
    stats = running[FIRST].thermostat_bus_stats
    stats.retransmissions = 3
    assert running[MAIN].thermostat_bus_stats.retransmissions == 0
    stop_listeners = hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP]
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP] == stop_listeners
    assert _running(hass, entry)[FIRST].thermostat_bus_stats is stats
    assert all(rig.stops[gateway] == 1 for gateway in running.values())


@pytest.mark.asyncio
async def test_others_start_before_an_unreachable_first_converter(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    await _add(hass, entry, FIRST)
    assert await hass.config_entries.async_unload(entry.entry_id)
    rig.pending[MAIN] = asyncio.Event()
    for host in (MAIN, FIRST):
        rig.started[host].clear()
    setup = asyncio.create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.wait_for(rig.started[MAIN].wait(), 5)
    await asyncio.wait_for(rig.started[FIRST].wait(), 5)
    assert _running(hass, entry)[FIRST].conn._is_connected() and not setup.done()
    rig.pending[MAIN].set()
    assert await asyncio.wait_for(setup, 5)


@pytest.mark.asyncio
async def test_virtual_valve_follows_a_switch_of_another_converter(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    await _add(hass, entry, FIRST)
    await _feed(hass, _running(hass, entry)[FIRST], OUTLET)
    master = _entity(hass, entry, DeviceKey(DeviceType.OUTLET, 1, 0, SubType.NONE))
    hass.states.async_set("switch.relay", "off")
    second = await _add(
        hass, entry, SECOND, connected_devices=["virtual_gasvalve"],
        virtual_gasvalve_master=master, virtual_gasvalve_cut_relay="switch.relay",
    )
    await _feed(hass, _running(hass, entry)[FIRST], OUTLET)
    sensor = _rows(hass, entry)[f"virtual_gasvalve:{second}"][1]
    assert _state(hass, sensor).state == "on"
    hass.states.async_set(master, "off")
    await hass.async_block_till_done()
    assert _state(hass, sensor).state == "off"


@pytest.mark.asyncio
async def test_failed_setup_stops_every_gateway_and_the_next_one_works(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    first = await _add(hass, entry, FIRST)
    assert await manager.async_unload(entry.entry_id)
    initial = {}

    async def fail(config_entry, platforms):
        initial.update(_running(hass, entry))
        raise RuntimeError("synthetic forwarding failure")

    with patch.object(manager, "async_forward_entry_setups", side_effect=fail):
        assert not await manager.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR and set(initial) == {MAIN, FIRST}
    assert all(rig.stops[gateway] == 1 and not gateway.conn._is_connected() for gateway in initial.values())
    # A change is stored while the entry is not loaded, and its reload loads the entry.
    await _edit(hass, entry, first, name="다시")
    assert entry.state is ConfigEntryState.LOADED
    assert {host: gateway.name for host, gateway in _running(hass, entry).items()} == {MAIN: "변환기 1", FIRST: "다시"}


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_changes_while_the_platforms_start_are_applied_after_it(hass, rig, fail):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    first = await _add(hass, entry, FIRST)
    second = await _add(hass, entry, SECOND)
    assert await manager.async_unload(entry.entry_id)
    rename, delete, add = [await _choose(hass, entry, choice) for choice in (first, second, "add")]
    forward = manager.async_forward_entry_setups
    initial = {}
    states = []
    entry.async_on_state_change(lambda: states.append(entry.state))

    async def during_setup(config_entry, platforms):
        if not initial:
            initial.update(_running(hass, entry))
            for form, values in (
                (rename, {"name": "변경"}), (delete, {"remove_converter": True}),
                (add, {"name": "추가", "host": "third.invalid"}),
            ):
                result = await manager.flow.async_configure(form["flow_id"], values)
                assert result["reason"] == "reconfigure_successful"
            if fail:
                raise RuntimeError("synthetic forwarding failure")
        await forward(config_entry, platforms)

    with (
        patch.object(manager, "async_forward_entry_setups", side_effect=during_setup),
        patch.object(manager, "async_reload", wraps=manager.async_reload) as reload_entry,
    ):
        # The first setup's own result may already show the reload that follows it.
        await manager.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # One for each of the three stored changes.
        assert reload_entry.await_count == 3
    assert states[:2] == [
        ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.SETUP_ERROR if fail else ConfigEntryState.LOADED,
    ]
    assert entry.state is ConfigEntryState.LOADED and set(initial) == {MAIN, FIRST, SECOND}
    assert all(rig.stops[gateway] == 1 and not gateway.conn._is_connected() for gateway in initial.values())
    assert {host: gateway.name for host, gateway in _running(hass, entry).items()} == {
        MAIN: "변환기 1", FIRST: "변경", "third.invalid": "추가",
    }
    assert f"connectivity:{second}" not in _rows(hass, entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_change_during_the_first_connect_reloads_once(hass, rig, delete):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    first = await _add(hass, entry, FIRST)
    second = await _add(hass, entry, SECOND)
    assert await manager.async_unload(entry.entry_id)
    form = await _choose(hass, entry, MAIN if delete else first)
    rig.pending[MAIN] = asyncio.Event()
    rig.started[MAIN].clear()
    with patch.object(manager, "async_reload", wraps=manager.async_reload) as reload_entry:
        setup = asyncio.create_task(manager.async_setup(entry.entry_id))
        await asyncio.wait_for(rig.started[MAIN].wait(), 5)
        initial = _running(hass, entry)
        result = await manager.flow.async_configure(
            form["flow_id"], {"remove_converter": True} if delete else {"name": "변경"}
        )
        assert result["reason"] == "reconfigure_successful"
        rig.pending[MAIN].set()
        await asyncio.wait_for(setup, 5)
        await hass.async_block_till_done()
        reload_entry.assert_awaited_once_with(entry.entry_id)
    assert set(initial) == {MAIN, FIRST, SECOND}
    assert all(rig.stops[gateway] == 1 and not gateway.conn._is_connected() for gateway in initial.values())
    for gateway in initial.values():
        for task in (gateway._task_reader, gateway._task_sender, gateway._task_freshness_queries):
            assert task is None or task.done()
    assert {gateway.converter_id for gateway in _running(hass, entry).values()} == (
        {first, second} if delete else {MAIN, first, second}
    )
    assert _running(hass, entry)[FIRST].name == ("둘째" if delete else "변경")


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [MAIN, FIRST, None])
async def test_stop_joins_open_and_workers_once(hass, rig, caplog, pending):
    entry = rig.entry
    manager = hass.config_entries
    await _setup(hass, entry)
    await _add(hass, entry, FIRST)
    assert await manager.async_unload(entry.entry_id)
    for host in (MAIN, FIRST):
        rig.started[host].clear()
    if pending:
        rig.pending[pending] = asyncio.Event()
    forwarding = asyncio.Event()
    finish = asyncio.Event()

    async def forward(config_entry, platforms):
        forwarding.set()
        await finish.wait()

    with patch.object(manager, "async_forward_entry_setups", side_effect=forward):
        setup = asyncio.create_task(manager.async_setup(entry.entry_id))
        try:
            await asyncio.wait_for(rig.started[pending or FIRST].wait(), 5)
            if pending != MAIN:
                await asyncio.wait_for(forwarding.wait(), 5)
            running = _running(hass, entry)
            assert set(running) == {MAIN, FIRST}
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await asyncio.sleep(0)
        finally:
            finish.set()
            await asyncio.wait_for(setup, 5)
        await hass.async_block_till_done()
        if entry.state is ConfigEntryState.LOADED:
            assert await manager.async_unload(entry.entry_id)
        assert "Unable to remove unknown job listener" not in caplog.text
        for gateway in running.values():
            assert rig.stops[gateway] == 1
            assert gateway._opening is None and not gateway.conn._is_connected()
            for task in (gateway._task_reader, gateway._task_sender, gateway._task_freshness_queries):
                assert task is None or task.done()


@pytest.mark.asyncio
async def test_failed_worker_does_not_keep_other_converters_running(hass, rig, caplog):
    entry = rig.entry
    await _setup(hass, entry)
    await _add(hass, entry, FIRST)
    await _add(hass, entry, SECOND)
    running = _running(hass, entry)
    assert set(running) == {MAIN, FIRST, SECOND}

    async def fail():
        raise LookupError("synthetic worker failure")

    for gateway in running.values():
        await gateway._async_end_task(gateway._task_reader)
        gateway._task_reader = asyncio.create_task(fail())
    await asyncio.sleep(0)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert caplog.text.count("LookupError: synthetic worker failure") == 3
    for gateway in running.values():
        assert rig.stops[gateway] == 1 and not gateway.conn._is_connected()
        assert gateway._task_sender is not None and gateway._task_sender.done()


def test_both_locale_files_have_the_same_keys():
    def keys(node, path=()):
        if isinstance(node, dict):
            return {key for name, value in node.items() for key in keys(value, (*path, name))}
        return {path}

    folder = Path(__file__).parents[1] / "custom_components/kocom_wallpad/translations"
    english, korean = (
        keys(json.loads((folder / name).read_text(encoding="utf-8"))) for name in ("en.json", "ko.json")
    )
    assert english == korean


@pytest.mark.asyncio
async def test_deleted_sibling_stays_deleted_on_second_restore(hass, rig):
    entry = rig.entry
    main, first = await _two(hass, rig)
    theirs = DeviceKey(DeviceType.LIGHT, 1, 1, SubType.NONE)
    await _feed(hass, main, REPORT)
    await _feed(hass, first, _packet("30bc0001000e010000ff000000000000"))
    stored = _state(hass, _entity(hass, entry, LIGHT))
    other = _entity(hass, entry, theirs)
    await _edit(hass, entry, _id(entry, FIRST), remove_converter=True)
    assert er.async_get(hass).async_get(other) is None
    packet = _packet("30bc0001000e0100ffff000000000000")
    mock_restore_cache_with_extra_data(hass, [(stored, {"packet": packet.hex()})])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    main = _running(hass, entry)[MAIN]
    assert main.registry.get(LIGHT) is not None and main.registry.get(theirs) is None
    assert er.async_get(hass).async_get(other) is None
    await _feed(hass, main, packet)
    assert main.registry.get(theirs) is not None and _entity(hass, entry, theirs) == other


@pytest.mark.asyncio
async def test_disabled_light_recreated_on_surviving_converter(hass, rig):
    entry = rig.entry
    _, first = await _two(hass, rig)
    await _feed(hass, first, REPORT)
    light = _entity(hass, entry, LIGHT)
    entities = er.async_get(hass)
    entities.async_update_entity(light, disabled_by=er.RegistryEntryDisabler.USER)
    await _edit(hass, entry, _id(entry, FIRST), remove_converter=True)
    assert entities.async_get(light) is None
    await _feed(hass, _running(hass, entry)[MAIN], REPORT)
    assert _row(hass, light).disabled and _carrier(hass, light) == MAIN
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _row(hass, light).disabled and _carrier(hass, light) == MAIN


@pytest.mark.asyncio
@pytest.mark.parametrize("minor", [1, 2])
async def test_group_identifier_collision(hass, rig, minor):
    host = "KOCOM LIGHT"
    data = {"host": host, "port": 8899}
    if minor == 2:
        data.update(id=host, wallpad_id=host)
    entry = MockConfigEntry(domain=DOMAIN, title=host, unique_id=host, data=data, minor_version=minor)
    entry.add_to_hass(hass)
    shared = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, host)}, name=WALLPAD,
    )
    light, status = [
        er.async_get(hass).async_get_or_create(
            domain, DOMAIN, f"{prefix}:{host}", config_entry=entry, device_id=shared.id,
        ).entity_id
        for domain, prefix in (("light", LIGHT.unique_id), ("binary_sensor", "connectivity"))
    ]
    await _setup(hass, entry)
    for _ in range(2):
        parent = _device(hass, _row(hass, status).device_id)
        group = _device(hass, _row(hass, light).device_id)
        assert (DOMAIN, f"wallpad:{host}") in parent.identifiers and parent.via_device_id is None
        assert (DOMAIN, host) in group.identifiers and group.name == "조명" and group.via_device_id == parent.id
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_legacy_cutoff_restore_with_converter_id(hass, rig):
    entry = rig.entry
    legacy = er.async_get(hass).async_get_or_create("light", DOMAIN, f"1-0_0-0:{MAIN}", config_entry=entry)
    mock_restore_cache_with_extra_data(hass, [(State(legacy.entity_id, "on"), {"packet": CUTOFF.hex()})])
    await _setup(hass, entry)
    main = _running(hass, entry)[MAIN]
    assert main.converter_id == MAIN
    assert main.registry.get(DeviceKey(DeviceType.LIGHTCUTOFF, 255, 0, SubType.NONE)) is not None


@pytest.mark.asyncio
async def test_cutoff_release_enable_needs_successful_setup(hass, rig):
    entry = rig.entry
    await _setup(hass, entry)
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        await _edit(hass, entry, MAIN, name="거실")
    assert entry.state is ConfigEntryState.FAILED_UNLOAD
    assert (await _submit(hass, entry, MAIN, **{RELEASE: True}))["reason"] == "reconfigure_restart_required"
    for expected in ([1], [1, 255]):
        main = _running(hass, entry)[MAIN]
        await _feed(hass, main, REPORT, CUTOFF_RELEASED)
        rig.writes.clear()
        await hass.services.async_call("light", "turn_on", {"entity_id": _entity(hass, entry, LIGHT)}, blocking=True)
        assert [packet[6] for packet in rig.writes[MAIN]] == expected
        if entry.state is ConfigEntryState.FAILED_UNLOAD:
            assert await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
            await running_converters(hass, entry).stop()
            entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
            await _setup(hass, entry)


@pytest.mark.asyncio
async def test_disabled_converter_keeps_rows_until_live_takeover(hass, rig):
    entry = rig.entry
    _, first = await _two(hass, rig, elevator_line="panel")
    second = _id(entry, FIRST)
    await _feed(hass, first, REPORT)
    light, call = (_entity(hass, entry, key) for key in (LIGHT, CALL))
    await _edit(hass, entry, MAIN, elevator_line="wallpad")
    rows = _rows(hass, entry)
    devices = {device.id for device in _devices(hass, entry).values()}
    status = rows[f"connectivity:{MAIN}"][1]
    name = _state(hass, status).name
    first = _running(hass, entry)[FIRST]
    await _edit(hass, entry, second, disabled=True)
    assert rig.stops[first] == 1 and set(_running(hass, entry)) == {MAIN}
    assert _state(hass, status).name == name and _state(hass, status).state == "on"
    assert _unprovided(hass, rows[f"connectivity:{second}"][1])
    assert _rows(hass, entry) == rows and devices == {device.id for device in _devices(hass, entry).values()}
    assert all(_carrier(hass, entity) == second and _unprovided(hass, entity) for entity in (light, call))
    main = _running(hass, entry)[MAIN]
    assert CALL.unique_id in main.disabled_devices and not main.carries(CALL)
    await _feed(hass, main, ELEVATOR, REPORT)
    assert all(_carrier(hass, entity) == MAIN for entity in (light, call))
    assert CALL.unique_id not in main.disabled_devices
    await _edit(hass, entry, second, disabled=False)
    assert "disabled" not in converters(entry.data)[1]
    assert _running(hass, entry)[FIRST].converter_id == second and _rows(hass, entry) == rows
    assert _state(hass, rows[f"connectivity:{second}"][1]).state == "on"


@pytest.mark.asyncio
async def test_first_enabled_gateway_waits_for_open(hass, rig):
    entry = rig.entry
    await _two(hass, rig)
    rig.started[FIRST].clear()
    rig.pending[FIRST] = asyncio.Event()
    with patch.object(hass.config_entries, "async_forward_entry_setups", new=AsyncMock()) as forward:
        task = asyncio.create_task(_edit(hass, entry, MAIN, disabled=True))
        try:
            await asyncio.wait_for(rig.started[FIRST].wait(), 5)
            first = _running(hass, entry)[FIRST]
            assert first.index == 1 and first.peers == (first,) and first._opening is not None
            forward.assert_not_called()
        finally:
            rig.pending[FIRST].set()
            await task
    assert set(_running(hass, entry)) == {FIRST}
    assert MAIN not in running_converters(hass, entry).stats


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["disable", "delete", "shutdown"])
async def test_single_stop_notifies_valve_except_at_shutdown(hass, rig, action):
    entry = rig.entry
    for switch in ("switch.first_breaker", "switch.first_cut"):
        hass.states.async_set(switch, "on")
    main, first = await _two(hass, rig, **_valve("first"))
    key = _id(entry, FIRST)
    valve = _rows(hass, entry)[f"virtual_gasvalve:{key}"][1]
    initial = _state(hass, valve)
    assert initial.state != "unavailable"
    if action == "shutdown":
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert rig.stops[first] == 1 and _state(hass, valve) is initial
        return
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        await _edit(hass, entry, MAIN, name="거실")
    assert entry.state is ConfigEntryState.FAILED_UNLOAD
    values = {"disabled": True} if action == "disable" else {"remove_converter": True}
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule:
        assert (await _submit(hass, entry, key, **values))["reason"] == "reconfigure_restart_required"
        assert rig.stops[first] == 1 and not rig.stops[main] and not first.conn._is_connected()
        assert key not in running_converters(hass, entry).stats
        stopped = _state(hass, valve)
        assert stopped.state == "unavailable"
        hass.states.async_set("switch.first_cut", "off")
        await hass.async_block_till_done()
        assert _state(hass, valve) is stopped
        if action == "disable":
            assert (await _submit(hass, entry, key, disabled=False))["reason"] == "reconfigure_restart_required"
            assert "disabled" not in converters(entry.data)[1] and set(_running(hass, entry)) == {MAIN}
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_disable_reserves_both_addresses_and_preserves_changes_during_stop(hass, rig):
    entry = rig.entry
    await _two(hass, rig)
    key = _id(entry, FIRST)
    flow = hass.config_entries.flow
    forms = [await _choose(hass, entry, choice) for choice in (key, MAIN, "add", "add", "add")]
    closing, finish = asyncio.Event(), asyncio.Event()
    close = AsyncConnection.close

    async def held(connection):
        if connection.host == FIRST:
            closing.set()
            await finish.wait()
        await close(connection)

    with patch.object(AsyncConnection, "close", held), patch.object(hass.config_entries, "async_schedule_reload"):
        task = asyncio.create_task(flow.async_configure(forms[0]["flow_id"], {"disabled": True, "host": SECOND}))
        try:
            await asyncio.wait_for(closing.wait(), 5)
            assert converters(entry.data)[1]["disabled"] is True
            await flow.async_configure(forms[1]["flow_id"], {"name": "거실"})
            for form, host in zip(forms[2:], (FIRST, SECOND, "third.invalid"), strict=True):
                result = await flow.async_configure(form["flow_id"], {"name": "셋째", "host": host})
                assert result["reason"] == ("reconfigure_successful" if host == "third.invalid" else "already_configured")
        finally:
            finish.set()
            assert (await task)["reason"] == "reconfigure_successful"
    main, disabled, third = converters(entry.data)
    assert main["name"] == "거실" and third["host"] == "third.invalid"
    assert disabled["host"] == SECOND and disabled["id"] == key and disabled["disabled"] is True


@pytest.mark.asyncio
async def test_merge_keeps_disabled_converter(hass, rig):
    entry = rig.entry
    source = _separate(hass)
    await _setup(hass, entry)
    await _add(hass, source, SECOND)
    await _edit(hass, source, FIRST, disabled=True)
    assert (await _merge(hass, entry, source))["reason"] == "merged"
    assert converters(entry.data)[1]["disabled"] is True and _id(entry, FIRST) == FIRST
    assert set(_running(hass, entry)) == {MAIN, SECOND}


@pytest.mark.asyncio
@pytest.mark.parametrize("multiple", [False, True])
async def test_no_enabled_converter_fails_closed_and_can_be_repaired(hass, rig, caplog, multiple):
    entry = rig.entry
    data = {**entry.data, "wallpad_id": MAIN, "id": MAIN, "disabled": True}
    if multiple:
        data["converters"] = [{"id": FIRST, "host": FIRST, "port": 8899, "disabled": True}]
    hass.config_entries.async_update_entry(entry, minor_version=2, data=data)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert "활성화된 변환기가 없습니다" in caplog.text and not rig.started
    assert not _running(hass, entry) and running_converters(hass, entry).stop_listener is None
    form = await _choose(hass, entry, MAIN)
    field = next(k for k in form["data_schema"].schema if str(k) == "disabled")
    assert field.description["suggested_value"] is False
    for values in ({"disabled": True}, {"name": "거실"}):
        assert (await _submit(hass, entry, MAIN, **values))["errors"] == {"disabled": "last_enabled_converter"}
    if multiple:
        assert (await _submit(hass, entry, MAIN, remove_converter=True))["reason"] == "last_enabled_converter"
    await _edit(hass, entry, MAIN, disabled=False)
    assert set(_running(hass, entry)) == {MAIN}


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", [True, False])
async def test_disable_rechecks_storage_after_waiting_for_lock(hass, rig, claim):
    entry = rig.entry
    _, first = await _two(hass, rig)
    key = _id(entry, FIRST)
    form = await _choose(hass, entry, key)
    with patch.object(hass.config_entries, "async_schedule_reload"):
        async with running_converters(hass, entry).lock:
            task = asyncio.create_task(hass.config_entries.flow.async_configure(
                form["flow_id"], {"disabled": True, "host": SECOND},
            ))
            await asyncio.sleep(0)
            assert not task.done()
            await _edit(hass, entry, MAIN, name="거실")
            added = await _add(hass, entry, SECOND if claim else "third.invalid")
        result = await task
    main, edited, third = converters(entry.data)
    assert main["name"] == "거실" and third["id"] == added
    if claim:
        assert result["reason"] == "already_configured" and not rig.stops[first]
        assert edited["host"] == FIRST and "disabled" not in edited
    else:
        assert result["reason"] == "reconfigure_successful" and rig.stops[first] == 1
        assert edited["host"] == SECOND and edited["disabled"] is True


@pytest.mark.asyncio
async def test_deselected_kind_skips_disabled_fallback(hass, rig):
    entry = rig.entry
    await _two(hass, rig)
    second = await _add(hass, entry, SECOND)
    await _feed(hass, _running(hass, entry)[MAIN], REPORT)
    light = _entity(hass, entry, LIGHT)
    await _edit(hass, entry, _id(entry, FIRST), disabled=True)
    await _edit(hass, entry, MAIN, connected_devices=["thermostat"])
    assert _carrier(hass, light) == second
