"""Named converters through the real flow manager, platforms and registries."""

import asyncio
import json
from collections import Counter, defaultdict
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

import attr
import pytest
from _ha_test_compat import MockConfigEntry, mock_restore_cache_with_extra_data
from homeassistant.config_entries import (
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.kocom_wallpad import gateways
from custom_components.kocom_wallpad.const import DOMAIN, DeviceType, SubType
from custom_components.kocom_wallpad.gateway import KocomGateway, _CmdItem
from custom_components.kocom_wallpad.models import DeviceKey, DeviceState
from custom_components.kocom_wallpad.transport import AsyncConnection

MAIN = "main.invalid"
FIRST = "first.invalid"
SECOND = "second.invalid"
LIGHT = DeviceKey(DeviceType.LIGHT, 1, 0, SubType.NONE)
REPORT = bytes.fromhex("aa5530bc0001000e0100ff00000000000000fb0d0d")
RELEASE = "cutoff_release_after_light"


async def _line(hass, entry, host, name="회선", **settings):
    manager = hass.config_entries.subentries
    form = await manager.async_init((entry.entry_id, "line"), context={"source": "user"})
    result = await manager.async_configure(form["flow_id"], {"name": name, "host": host, **settings})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    return next(key for key, line in entry.subentries.items() if line.data["host"] == host)


async def _edit(hass, entry, key, **settings):
    manager = hass.config_entries.subentries
    form = await manager.async_init(
        (entry.entry_id, "line"), context={"source": "reconfigure", "subentry_id": key}
    )
    result = await manager.async_configure(
        form["flow_id"], {"name": entry.subentries[key].title, **settings}
    )
    assert result.get("reason") == "reconfigure_successful"
    await hass.async_block_till_done()


def _running(hass, entry):
    return {gateway.host: gateway for gateway in gateways(hass, entry)}


def _device(hass, device_id):
    device = dr.async_get(hass).async_get(device_id)
    assert isinstance(device, dr.DeviceEntry)
    return device


def _rows(hass, entry, key):
    return {
        row.unique_id: (row.id, row.entity_id, row.device_id)
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if row.config_subentry_id == key
    }


@pytest.fixture
async def rig(hass, monkeypatch):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": MAIN, "port": 8899})
    entry.add_to_hass(hass)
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
    if entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(entry.entry_id)
    elif entry.state is ConfigEntryState.FAILED_UNLOAD:
        await hass.data[DOMAIN]["converters"][entry.entry_id].stop()


@pytest.mark.asyncio
async def test_hanging_line_does_not_block_control_or_share_statistics(hass, rig):
    entry = rig.entry
    first = await _line(hass, entry, FIRST, connected_devices=["light"])
    second = await _line(hass, entry, SECOND, elevator_line="panel")
    rig.pending[SECOND] = asyncio.Event()
    assert await asyncio.wait_for(hass.config_entries.async_setup(entry.entry_id), 5)
    await hass.async_block_till_done()
    running = _running(hass, entry)
    assert rig.started[SECOND].is_set()
    assert hass.states.get(_rows(hass, entry, second)[f"connectivity:{SECOND}"][1]).state == "off"
    assert any(row[1].startswith("switch.") for row in _rows(hass, entry, second).values())
    for host in (MAIN, FIRST):
        running[host].controller.feed(REPORT)
    await hass.async_block_till_done()
    assert f"{LIGHT.unique_id}:{MAIN}" in _rows(hass, entry, None)
    entity_id = _rows(hass, entry, first)[f"{LIGHT.unique_id}:{FIRST}"][1]
    await hass.services.async_call("light", "turn_off", {"entity_id": entity_id}, blocking=True)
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
async def test_registry_restore_rename_retained_groups_and_reload_counts(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    assert await manager.async_setup(entry.entry_id)
    _running(hass, entry)[MAIN].controller.feed(
        bytes.fromhex("aa5530bc00010036010011001600140000005f0d0d")
    )
    await hass.async_block_till_done()
    primary = _rows(hass, entry, None)
    assert any(row[1].startswith("climate.") for row in primary.values())
    assert f"connectivity:{MAIN}" in primary
    with patch.object(manager, "async_reload", wraps=manager.async_reload) as reload_entry:
        first = await _line(hass, entry, FIRST)
        second = await _line(hass, entry, SECOND)
        assert reload_entry.await_count == 2
        running = _running(hass, entry)
        for host in (FIRST, SECOND):
            running[host].controller.feed(REPORT)
        await hass.async_block_till_done()
        rows = _rows(hass, entry, first)
        _, entity_id, group = rows[f"{LIGHT.unique_id}:{FIRST}"]
        devices = dr.async_get(hass)
        parent = rows[f"connectivity:{FIRST}"][2]
        assert parent is not None and group is not None
        assert _device(hass, parent).name == "회선"
        assert _device(hass, group).via_device_id == parent
        assert _device(hass, group).name == "회선 KOCOM LIGHT"
        assert group != _rows(hass, entry, second)[f"{LIGHT.unique_id}:{SECOND}"][2]
        devices.async_update_device(group, name_by_user="사용자 이름")
        mock_restore_cache_with_extra_data(hass, [(hass.states.get(entity_id), {"packet": REPORT.hex()})])
        assert await manager.async_unload(entry.entry_id)
        assert await manager.async_setup(entry.entry_id)
        running = _running(hass, entry)
        assert running[FIRST].registry.get(LIGHT) is not None
        assert running[MAIN].registry.get(LIGHT) is None
        assert _rows(hass, entry, first) == rows
        await _edit(hass, entry, first, connected_devices=["outlet"])
        assert _running(hass, entry)[FIRST].registry.get(LIGHT) is None
        await _edit(hass, entry, first, name="조명")
        assert reload_entry.await_count == 4
        assert _device(hass, group).name == "조명 KOCOM LIGHT"
        assert _device(hass, group).name_by_user == "사용자 이름"
        assert _device(hass, parent).name == "조명"
        assert _rows(hass, entry, first) == rows
        await _edit(hass, entry, first, name="조명")
        manager.async_update_entry(entry, title="월패드")
        await hass.async_block_till_done()
        assert reload_entry.await_count == 4
        manager.async_update_subentry(entry, entry.subentries[first], title="변경")
        await hass.async_block_till_done()
        assert reload_entry.await_count == 5
        assert _device(hass, group).name == "변경 KOCOM LIGHT"
        form = await manager.flow.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
        await manager.flow.async_configure(form["flow_id"], {RELEASE: True})
        await hass.async_block_till_done()
        assert reload_entry.await_count == 6
        manager.async_remove_subentry(entry, first)
        await hass.async_block_till_done()
        assert reload_entry.await_count == 7
        assert not _rows(hass, entry, first)
        assert devices.async_get(group) is None and devices.async_get(parent) is None
        assert _rows(hass, entry, None) == primary


@pytest.mark.asyncio
async def test_virtual_valve_follows_switch_from_another_line(hass, rig):
    entry = rig.entry
    first = await _line(hass, entry, FIRST)
    assert await hass.config_entries.async_setup(entry.entry_id)
    packet = bytes.fromhex("aa5530bc0001003b0100ff00000000000000280d0d")
    _running(hass, entry)[FIRST].controller.feed(packet)
    await hass.async_block_till_done()
    master = next(row[1] for row in _rows(hass, entry, first).values() if row[1].startswith("switch."))
    hass.states.async_set("switch.relay", "off")
    second = await _line(
        hass, entry, SECOND, connected_devices=["virtual_gasvalve"],
        virtual_gasvalve_master=master, virtual_gasvalve_cut_relay="switch.relay",
    )
    _running(hass, entry)[FIRST].controller.feed(packet)
    await hass.async_block_till_done()
    _, sensor, device = _rows(hass, entry, second)[f"virtual_gasvalve:{SECOND}"]
    assert _device(hass, device).name == "회선 가스밸브 가상 단말기"
    assert hass.states.get(sensor).state == "on"
    hass.states.async_set(master, "off")
    await hass.async_block_till_done()
    assert hass.states.get(sensor).state == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", [False, True])
async def test_release_rechecks_line_and_removal_survives_refused_unload(hass, rig, remove):
    entry = rig.entry
    manager = hass.config_entries
    first = await _line(hass, entry, FIRST, cutoff_release_after_light=True)
    second = await _line(hass, entry, SECOND)
    assert await manager.async_setup(entry.entry_id)
    running = _running(hass, entry)
    for host in (MAIN, FIRST):
        running[host].controller.feed(bytes.fromhex("aa5530bc0001000eff660000000000000000600d0d"))
    await hass.async_block_till_done()

    async def release(gateway):
        await gateway._async_cutoff_release(_CmdItem(LIGHT, "turn_on", {}), gateway._connection_generation)

    await release(running[MAIN])
    await release(running[FIRST])
    assert list(rig.writes) == [FIRST] and len(rig.writes[FIRST]) == 1
    with patch.object(manager, "async_unload_platforms", return_value=False) as unload:
        task = asyncio.create_task(release(running[FIRST]))
        await asyncio.sleep(0)
        assert not task.done()
        if remove:
            manager.async_remove_subentry(entry, first)
        else:
            manager.async_update_subentry(
                entry, entry.subentries[first], data={**entry.subentries[first].data, RELEASE: False}
            )
        await hass.async_block_till_done()
        await task
        assert len(rig.writes[FIRST]) == 1
        assert entry.state is ConfigEntryState.FAILED_UNLOAD
        manager.async_update_entry(entry, title="월패드")
        await hass.async_block_till_done()
        assert unload.await_count == 1
        if not remove:
            manager.async_remove_subentry(entry, first)
        manager.async_remove_subentry(entry, second)
        await hass.async_block_till_done()
        for host, key in ((FIRST, first), (SECOND, second)):
            gateway = running[host]
            assert rig.stops[gateway] == 1 and not gateway.conn._is_connected()
            assert not gateway.platform_unsubs
            assert gateway._task_reader is not None and gateway._task_reader.done()
            assert not _rows(hass, entry, key)
            assert key not in hass.data[DOMAIN]["thermostat_bus_stats"][entry.entry_id]
        assert running[MAIN].conn._is_connected()


@pytest.mark.asyncio
async def test_attempted_revision_is_not_retried_on_entry_rename(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    key = await _line(hass, entry, FIRST)
    assert await manager.async_setup(entry.entry_id)
    with patch.object(manager, "async_reload", return_value=False) as refused:
        await _edit(hass, entry, key, name="변경")
        manager.async_update_entry(entry, title="월패드")
        await hass.async_block_till_done()
        refused.assert_awaited_once_with(entry.entry_id)
    await _edit(hass, entry, key, name="다시 변경")
    assert _running(hass, entry)[FIRST].line_name == "다시 변경"


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_changes_during_setup_and_after_failure(hass, rig, fail):
    entry = rig.entry
    manager = hass.config_entries
    first = await _line(hass, entry, FIRST)
    second = await _line(hass, entry, SECOND)
    forward = manager.async_forward_entry_setups
    initial = {}
    states = []
    entry.async_on_state_change(lambda: states.append(entry.state))

    async def during_setup(config_entry, platforms):
        if not initial:
            initial.update(_running(hass, entry))
            manager.async_update_subentry(entry, entry.subentries[first], title="변경")
            manager.async_remove_subentry(entry, second)
            await asyncio.sleep(0)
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
        assert states == [ConfigEntryState.SETUP_IN_PROGRESS] + (
            [ConfigEntryState.SETUP_ERROR] if fail else [
                ConfigEntryState.LOADED, ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.NOT_LOADED,
                ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.LOADED,
            ]
        )
        assert set(initial) == {MAIN, FIRST, SECOND}
        assert all(rig.stops[gateway] == 1 for gateway in initial.values())
        assert all(not gateway.conn._is_connected() for gateway in initial.values())
        if fail:
            assert entry.state is ConfigEntryState.SETUP_ERROR
            manager.async_update_subentry(entry, entry.subentries[first], title="다시 변경")
            extra = await _line(hass, entry, SECOND)
            manager.async_remove_subentry(entry, extra)
            await hass.async_block_till_done()
            reload_entry.assert_not_awaited()
            assert await manager.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert reload_entry.await_count == 1
        else:
            reload_entry.assert_awaited_once_with(entry.entry_id)
        running = _running(hass, entry)
        assert set(running) == {MAIN, FIRST}
        assert running[FIRST].line_name == entry.subentries[first].title


@pytest.mark.asyncio
async def test_changes_during_first_connect_reload_once(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    first = await _line(hass, entry, FIRST)
    rig.pending[MAIN] = asyncio.Event()
    with patch.object(manager, "async_reload", wraps=manager.async_reload) as reload_entry:
        setup = asyncio.create_task(manager.async_setup(entry.entry_id))
        await asyncio.wait_for(rig.started[MAIN].wait(), 5)
        initial = _running(hass, entry)
        manager.async_update_subentry(entry, entry.subentries[first], title="변경")
        form = await manager.subentries.async_init((entry.entry_id, "line"), context={"source": "user"})
        await manager.subentries.async_configure(form["flow_id"], {"name": "추가", "host": SECOND})
        reload_entry.assert_not_awaited()
        rig.pending[MAIN].set()
        await asyncio.wait_for(setup, 5)
        await hass.async_block_till_done()
        reload_entry.assert_awaited_once_with(entry.entry_id)
    assert set(initial) == {MAIN, FIRST} and initial[FIRST].line_name == "회선"
    assert all(rig.stops[gateway] == 1 for gateway in initial.values())
    running = _running(hass, entry)
    assert {host: gateway.line_name for host, gateway in running.items()} == {
        MAIN: None, FIRST: "변경", SECOND: "추가",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [MAIN, FIRST, None])
async def test_stop_joins_open_and_workers_once(hass, rig, caplog, pending):
    entry = rig.entry
    manager = hass.config_entries
    await _line(hass, entry, FIRST)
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
    await _line(hass, entry, FIRST)
    await _line(hass, entry, SECOND)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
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


async def _move(hass, entry, source, name="현관"):
    manager = hass.config_entries.subentries
    menu = await manager.async_init((entry.entry_id, "line"), context={"source": "user"})
    assert menu["type"] == "menu"
    form = await manager.async_configure(menu["flow_id"], {"next_step_id": "move"})
    assert form["type"] == "form" and form["step_id"] == "move"
    result = await manager.async_configure(form["flow_id"], {"name": name, "entry": source.entry_id})
    await hass.async_block_till_done()
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", [True, False])
async def test_separate_entry_becomes_a_line_with_its_rows(hass, rig, loaded):
    entry = rig.entry
    manager = hass.config_entries
    hass.states.async_set("switch.master", "on")
    hass.states.async_set("switch.relay", "off")
    source = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={
        "host": FIRST, "port": 8899, "ack_wait": 2.0, "connected_devices": ["light", "outlet", "thermostat", "virtual_gasvalve"],
        "virtual_gasvalve_master": "switch.master", "virtual_gasvalve_cut_relay": "switch.relay",
        "virtual_gasvalve_cut_on": True,
    })
    source.add_to_hass(hass)
    # Setting up one entry sets up every entry of the integration.
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert source.state is ConfigEntryState.LOADED
    packets = (
        REPORT,
        bytes.fromhex("aa5530bc0001003b0100ff00000000000000280d0d"),
        bytes.fromhex("aa5530bc00010036010011001600140000005f0d0d"),
    )
    for host in (entry, source):
        for gateway in gateways(hass, host):
            for packet in packets:
                gateway.controller.feed(packet)
    await hass.async_block_till_done()
    entities, devices = er.async_get(hass), dr.async_get(hass)
    primary, before = _rows(hass, entry, None), _rows(hass, source, None)
    assert {f"{LIGHT.unique_id}:{FIRST}", f"connectivity:{FIRST}", f"virtual_gasvalve:{FIRST}"} < before.keys()
    area = ar.async_get(hass).async_create("현관")
    _, light, group = before[f"{LIGHT.unique_id}:{FIRST}"]
    entities.async_update_entity(light, name="내 조명", area_id=area.id, new_entity_id="light.mine")
    heating = next(row[1] for row in before.values() if row[1].startswith("climate."))
    entities.async_update_entity(heating, name="내 난방", area_id=area.id)
    other = next(row[1] for row in before.values() if row[1].startswith("switch."))
    entities.async_update_entity(other, disabled_by=er.RegistryEntryDisabler.USER)
    assert group is not None
    devices.async_update_device(group, name_by_user="내 묶음", area_id=area.id)
    before = _rows(hass, source, None)
    old = next(iter(gateways(hass, source)))
    # Home Assistant 2026.8 split a formerly shared group into copies like this one.
    shared, main_parent = _device(hass, primary[f"{LIGHT.unique_id}:{MAIN}"][2]), primary[f"connectivity:{MAIN}"][2]
    devices._devices[group] = attr.evolve(
        _device(hass, group), via_device_id=main_parent, has_composite_identifiers=True,
        connections=_device(hass, group).connections | shared.connections,
    )
    # The receiving entry's own copy still lists the converter that moves.
    devices._devices[shared.id] = attr.evolve(
        shared, has_composite_identifiers=True, connections=_device(hass, group).connections,
    )
    if not loaded:
        assert await manager.async_unload(source.entry_id)
    with patch.object(manager, "async_reload", wraps=manager.async_reload) as reload_entry:
        result = await _move(hass, entry, source)
        assert result["type"] == "abort" and result["reason"] == "moved"
        reload_entry.assert_awaited_once_with(entry.entry_id)
    assert manager.async_entries(DOMAIN) == [entry]
    assert entry.state is ConfigEntryState.LOADED and rig.stops[old] == 1
    (key, line), = entry.subentries.items()
    assert (line.title, line.unique_id, dict(line.data)) == ("현관", FIRST, dict(source.data))
    assert _rows(hass, entry, key) == before and _rows(hass, entry, None) == primary
    row = entities.async_get("light.mine")
    assert row is not None and (row.name, row.area_id) == ("내 조명", area.id)
    climate = entities.async_get(heating)
    assert climate is not None
    assert (climate.name, climate.area_id, climate.disabled_by) == ("내 난방", area.id, None)
    disabled = entities.async_get(other)
    assert disabled is not None and disabled.disabled_by is er.RegistryEntryDisabler.USER
    moved = dr.async_entries_for_config_entry(devices, entry.entry_id)
    parent = before[f"connectivity:{FIRST}"][2]
    assert _device(hass, parent).name == "현관"
    assert _device(hass, group).identifiers == {(DOMAIN, f"KOCOM LIGHT:{FIRST}")}
    assert (_device(hass, group).name, _device(hass, group).name_by_user) == ("현관 KOCOM LIGHT", "내 묶음")
    assert _device(hass, group).via_device_id == parent
    identifiers = [value for device in moved for value in device.identifiers]
    assert len(identifiers) == len(set(identifiers))
    assert {device.id for device in moved} == {row[2] for row in (*primary.values(), *before.values())}
    _running(hass, entry)[FIRST].controller.feed(REPORT)
    await hass.async_block_till_done()
    assert hass.states.get("light.mine").state == "on"
    assert _rows(hass, entry, key) == before
    assert await manager.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _rows(hass, entry, key) == before and _rows(hass, entry, None) == primary
    assert {device.id for device in dr.async_entries_for_config_entry(devices, entry.entry_id)} == {
        device.id for device in moved
    }
    for device_id in {row[2] for row in before.values()}:
        assert {host for host, _ in _device(hass, device_id).connections} <= {FIRST}
        assert _device(hass, device_id).via_device_id == (None if device_id == parent else parent)
    assert _device(hass, group).area_id == area.id
    form = await manager.subentries.async_init((entry.entry_id, "line"), context={"source": "user"})
    assert form["type"] == "form" and form["step_id"] == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["source", "entry", "both"])
async def test_refused_move_changes_nothing(hass, rig, why):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={"host": FIRST, "port": 8899})
    source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = _rows(hass, source, None), _rows(hass, entry, None)
    if why != "source":
        assert await manager.async_unload(entry.entry_id)
    if why == "both":
        assert await manager.async_unload(source.entry_id)
    with patch.object(
        manager, "async_unload_platforms", return_value=False
    ) if why == "source" else patch.object(manager, "async_reload"):
        result = await _move(hass, entry, source)
    assert result["type"] == "abort" and result["reason"] == "move_failed"
    assert not entry.subentries
    assert (_rows(hass, source, None), _rows(hass, entry, None)) == before
    assert manager.async_get_entry(source.entry_id) is source
    if why == "source":
        await hass.data[DOMAIN]["converters"][source.entry_id].stop()
    elif why == "entry":
        assert source.state is ConfigEntryState.LOADED
        assert await manager.async_unload(source.entry_id)
    else:
        assert source.state is ConfigEntryState.NOT_LOADED


@pytest.mark.asyncio
async def test_move_form_errors_and_choices(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={"host": FIRST, "port": 8899})
    source.add_to_hass(hass)
    disabled = MockConfigEntry(
        domain=DOMAIN, data={"host": "disabled.invalid", "port": 8899}, disabled_by=ConfigEntryDisabler.USER
    )
    disabled.add_to_hass(hass)
    with_line = MockConfigEntry(domain=DOMAIN, data={"host": "lines.invalid", "port": 8899})
    with_line.add_to_hass(hass)
    manager.async_add_subentry(with_line, ConfigSubentry(
        data=MappingProxyType({"host": SECOND, "port": 8899}), subentry_type="line", title="회선", unique_id=SECOND,
    ))
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flows = manager.subentries
    menu = await flows.async_init((entry.entry_id, "line"), context={"source": "user"})
    form = await flows.async_configure(menu["flow_id"], {"next_step_id": "move"})
    # The disabled entry and the one with a line of its own are not offered.
    assert form["data_schema"].schema["entry"].config["options"] == [{"value": source.entry_id, "label": FIRST}]
    form = await flows.async_configure(form["flow_id"], {"name": " ", "entry": source.entry_id})
    assert form["errors"] == {"name": "invalid_name"}
    menu = await flows.async_init((entry.entry_id, "line"), context={"source": "user"})
    form = await flows.async_configure(menu["flow_id"], {"next_step_id": "user"})
    assert form["type"] == "form" and form["step_id"] == "user"
    result = await flows.async_configure(form["flow_id"], {"name": "현관", "host": FIRST})
    assert result["reason"] == "already_configured"
    assert not entry.subentries
    for item in (source, with_line):
        assert await manager.async_unload(item.entry_id)


@pytest.mark.asyncio
async def test_line_starts_only_after_the_whole_move(hass, rig, monkeypatch):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={"host": FIRST, "port": 8899})
    source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    old = next(iter(gateways(hass, source)))
    before = _rows(hass, source, None)
    seen = []
    start = KocomGateway.async_start

    async def started(gateway):
        if gateway.host == FIRST:
            (key,) = entry.subentries
            seen.append((
                old.conn._is_connected(), _rows(hass, entry, key) == before, manager.async_get_entry(source.entry_id)
            ))
        await start(gateway)

    monkeypatch.setattr(KocomGateway, "async_start", started)
    assert (await _move(hass, entry, source))["reason"] == "moved"
    assert seen == [(False, True, None)]
    key = next(iter(entry.subentries))
    after = {device.id for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)}
    assert await manager.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _rows(hass, entry, key) == before
    assert after == {device.id for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)}


@pytest.mark.asyncio
async def test_second_move_waits_for_the_reload_of_the_first(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    sources = []
    for host in (FIRST, SECOND):
        source = MockConfigEntry(domain=DOMAIN, title=host, unique_id=host, data={"host": host, "port": 8899})
        source.add_to_hass(hass)
        sources.append(source)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = [_rows(hass, source, None) for source in sources]
    flows = manager.subentries
    forms = []
    for _ in sources:
        menu = await flows.async_init((entry.entry_id, "line"), context={"source": "user"})
        forms.append(await flows.async_configure(menu["flow_id"], {"next_step_id": "move"}))
    rig.pending[MAIN] = asyncio.Event()
    rig.started[MAIN].clear()
    values = [{"name": source.title, "entry": source.entry_id} for source in sources]
    assert (await flows.async_configure(forms[0]["flow_id"], values[0]))["reason"] == "moved"
    await asyncio.wait_for(rig.started[MAIN].wait(), 5)
    assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    second = asyncio.create_task(flows.async_configure(forms[1]["flow_id"], values[1]))
    await asyncio.sleep(0.05)
    assert not second.done() and sources[1].state is ConfigEntryState.LOADED
    rig.pending[MAIN].set()
    assert (await asyncio.wait_for(second, 5))["reason"] == "moved"
    await hass.async_block_till_done()
    assert manager.async_entries(DOMAIN) == [entry] and entry.state is ConfigEntryState.LOADED
    assert [_rows(hass, entry, key) for key in entry.subentries] == before
    assert set(_running(hass, entry)) == {MAIN, FIRST, SECOND}


@pytest.mark.asyncio
async def test_opposite_moves_at_once_do_not_block_each_other(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    other = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={"host": FIRST, "port": 8899})
    other.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    results = await asyncio.wait_for(asyncio.gather(_move(hass, entry, other), _move(hass, other, entry)), 10)
    assert sorted(result["reason"] for result in results) in (["move_failed", "moved"], ["move_failed", "move_failed"])
    await hass.async_block_till_done()
    left = manager.async_entries(DOMAIN)
    hosts = [part.data["host"] for item in left for part in (item, *item.subentries.values())]
    assert sorted(hosts) == sorted([MAIN, FIRST])
    for item in left:
        if item is not entry:
            assert await manager.async_unload(item.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["removed", "line", "disabled", "reload"])
async def test_entry_that_changed_meanwhile_is_not_moved(hass, rig, why):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title="주방", unique_id=FIRST, data={"host": FIRST, "port": 8899})
    source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flows = manager.subentries
    menu = await flows.async_init((entry.entry_id, "line"), context={"source": "user"})
    form = await flows.async_configure(menu["flow_id"], {"next_step_id": "move"})
    options = form["data_schema"].schema["entry"].config["options"]
    assert options == [{"value": source.entry_id, "label": f"주방 ({FIRST})"}]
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
        if why == "line" and not source.subentries:
            manager.async_add_subentry(source, ConfigSubentry(
                data=MappingProxyType({"host": SECOND, "port": 8899}),
                subentry_type="line", title="추가", unique_id=SECOND,
            ))
        return result

    if why == "removed":
        await manager.async_remove(source.entry_id)
        result = await flows.async_configure(form["flow_id"], {"name": "현관", "entry": source.entry_id})
    else:
        before = _rows(hass, source, None), _rows(hass, entry, None)
        with patch.object(manager, "async_unload", side_effect=unloaded):
            result = await flows.async_configure(form["flow_id"], {"name": "현관", "entry": source.entry_id})
            await hass.async_block_till_done()
        assert (_rows(hass, source, None), _rows(hass, entry, None)) == before
        if why == "disabled":
            assert source.state is ConfigEntryState.NOT_LOADED
        else:
            assert source.state is ConfigEntryState.LOADED
            assert len(source.subentries) == (why == "line")
            assert await manager.async_unload(source.entry_id)
    assert result["reason"] == "move_failed" and not entry.subentries


@pytest.mark.asyncio
async def test_moved_line_survives_a_refused_reload(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={"host": FIRST, "port": 8899})
    source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for item in (entry, source):
        next(iter(gateways(hass, item))).controller.feed(REPORT)
    await hass.async_block_till_done()
    before = _rows(hass, source, None)
    parent, group = before[f"connectivity:{FIRST}"][2], before[f"{LIGHT.unique_id}:{FIRST}"][2]
    main_parent = _rows(hass, entry, None)[f"connectivity:{MAIN}"][2]
    assert group is not None and main_parent is not None
    dr.async_get(hass).async_update_device(group, via_device_id=main_parent)
    with patch.object(manager, "async_reload", return_value=False):
        assert (await _move(hass, entry, source))["reason"] == "moved"
    (key,) = entry.subentries
    assert _device(hass, group).via_device_id == parent
    assert _rows(hass, entry, key) == before and set(_running(hass, entry)) == {MAIN}
    assert await manager.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _rows(hass, entry, key) == before and set(_running(hass, entry)) == {MAIN, FIRST}


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["line", "disabled", "collision"])
async def test_entry_that_changed_during_the_wait_is_never_unloaded(hass, rig, why):
    entry = rig.entry
    manager = hass.config_entries
    host = "KOCOM" if why == "collision" else FIRST
    source = MockConfigEntry(domain=DOMAIN, title=host, unique_id=host, data={"host": host, "port": 8899})
    source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    old = next(iter(gateways(hass, source)))
    flows = manager.subentries
    menu = await flows.async_init((entry.entry_id, "line"), context={"source": "user"})
    form = await flows.async_configure(menu["flow_id"], {"next_step_id": "move"})
    rig.pending[MAIN] = asyncio.Event()
    rig.started[MAIN].clear()
    reload_entry = asyncio.create_task(manager.async_reload(entry.entry_id))
    await asyncio.wait_for(rig.started[MAIN].wait(), 5)
    with patch.object(manager, "async_unload", wraps=manager.async_unload) as unload:
        move = asyncio.create_task(
            flows.async_configure(form["flow_id"], {"name": "현관", "entry": source.entry_id})
        )
        await asyncio.sleep(0.05)
        assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS and not move.done()
        if why == "line":
            manager.async_add_subentry(source, ConfigSubentry(
                data=MappingProxyType({"host": SECOND, "port": 8899}),
                subentry_type="line", title="추가", unique_id=SECOND,
            ))
            await asyncio.sleep(0.05)
            assert source.state is ConfigEntryState.LOADED and not source.setup_lock.locked()
            unload.reset_mock()
            old = next(gateway for gateway in gateways(hass, source) if gateway.host == host)
        elif why == "disabled":
            # Only the flag: its own unload would hide whether the move unloads the entry.
            source.disabled_by = ConfigEntryDisabler.USER
        else:
            dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, host)})
        before = _rows(hass, source, None)
        rig.pending[MAIN].set()
        result = await asyncio.wait_for(move, 5)
        assert await reload_entry
        await hass.async_block_till_done()
        unload.assert_not_called()
    assert result["reason"] == ("move_collision" if why == "collision" else "move_failed")
    assert source.state is ConfigEntryState.LOADED and rig.stops[old] == 0
    assert not entry.subentries and _rows(hass, source, None) == before
    assert await manager.async_unload(source.entry_id)


@pytest.mark.asyncio
async def test_receiver_removed_while_the_form_is_open(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={"host": FIRST, "port": 8899})
    source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = _rows(hass, source, None)
    flows = manager.subentries
    menu = await flows.async_init((entry.entry_id, "line"), context={"source": "user"})
    form = await flows.async_configure(menu["flow_id"], {"next_step_id": "move"})
    await manager.async_remove(entry.entry_id)
    result = await flows.async_configure(form["flow_id"], {"name": "현관", "entry": source.entry_id})
    assert result["type"] == "abort" and result["reason"] == "move_failed"
    assert manager.async_entries(DOMAIN) == [source] and source.state is ConfigEntryState.LOADED
    assert _rows(hass, source, None) == before
    assert await manager.async_unload(source.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during unload", "source without devices"])
async def test_host_named_like_a_group_of_the_receiver_is_not_moved(hass, rig, when):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title="KOCOM", unique_id="KOCOM", data={"host": "KOCOM", "port": 8899})
    if when != "source without devices":
        source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    if when == "source without devices":
        source.add_to_hass(hass)
    state = source.state
    before = _rows(hass, source, None), _rows(hass, entry, None)
    unload = manager.async_unload

    def group():
        dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "KOCOM")})

    async def unloaded(entry_id, **kwargs):
        group()
        return await unload(entry_id, **kwargs)

    if when != "during unload":
        group()
    with patch.object(manager, "async_unload", side_effect=unloaded) as unloads:
        assert (await _move(hass, entry, source))["reason"] == "move_collision"
        assert unloads.called == (when == "during unload")
    assert source.state is state and not entry.subentries
    assert (_rows(hass, source, None), _rows(hass, entry, None)) == before
    if state is ConfigEntryState.LOADED:
        assert await manager.async_unload(source.entry_id)


@pytest.mark.asyncio
async def test_inactive_split_group_of_the_receiver_does_not_stop_a_move(hass, rig):
    entry = rig.entry
    manager = hass.config_entries
    source = MockConfigEntry(domain=DOMAIN, title=FIRST, unique_id=FIRST, data={"host": FIRST, "port": 8899})
    source.add_to_hass(hass)
    assert await manager.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    next(iter(gateways(hass, source))).controller.feed(REPORT)
    await hass.async_block_till_done()
    before = _rows(hass, source, None)
    group = _device(hass, before[f"{LIGHT.unique_id}:{FIRST}"][2])
    devices = dr.async_get(hass)
    idle = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers=group.identifiers)
    devices._devices[idle.id] = attr.evolve(
        idle, name_by_user="내 묶음", connections=group.connections, has_composite_identifiers=True
    )
    assert (await _move(hass, entry, source))["reason"] == "moved"
    (key,) = entry.subentries
    _running(hass, entry)[FIRST].controller.feed(REPORT)
    await hass.async_block_till_done()
    assert _rows(hass, entry, key) == before
    assert hass.states.get(before[f"{LIGHT.unique_id}:{FIRST}"][1]).state == "on"
    kept = _device(hass, idle.id)
    assert kept.name_by_user == "내 묶음" and kept.config_subentry_id is None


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
