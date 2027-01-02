"""Real registry parent and entity identities survive setup and reload."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, create_autospec, patch

import pytest
from _ha_test_compat import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.valve.const import ValveDeviceClass, ValveEntityFeature
from homeassistant.config_entries import ConfigEntryState, ConfigFlowContext
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, ServiceCall, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform as ep
from homeassistant.helpers import entity_registry as er

from custom_components.kocom_wallpad import async_setup_entry
from custom_components.kocom_wallpad import controller as controller_module
from custom_components.kocom_wallpad import gateway as gateway_module
from custom_components.kocom_wallpad.binary_sensor import KocomBinarySensor
from custom_components.kocom_wallpad.button import KocomButton
from custom_components.kocom_wallpad.const import DOMAIN, DeviceType, SubType
from custom_components.kocom_wallpad.gateway import KocomGateway
from custom_components.kocom_wallpad.light import KocomLight
from custom_components.kocom_wallpad.models import DeviceKey, DeviceState
from custom_components.kocom_wallpad.sensor import KocomSensor
from custom_components.kocom_wallpad.transport import AsyncConnection
from custom_components.kocom_wallpad.valve import KocomValve

# What an entry holds once its migration step has run.
CONVERTED = {"host": "wallpad.invalid", "port": 8899, "wallpad_id": "wallpad.invalid", "id": "wallpad.invalid"}


async def _open_converter(hass, entry):
    """Open the form of the entry's only converter."""
    flows = hass.config_entries.flow
    listed = await flows.async_init(
        DOMAIN, context=ConfigFlowContext(source="reconfigure", entry_id=entry.entry_id),
    )
    return await flows.async_configure(listed["flow_id"], {"converter": f"converter:{entry.data['id']}"})


@pytest.mark.asyncio
async def test_gateway_registry_identity_and_reload(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "wallpad.invalid")}
    )
    device = DeviceState(DeviceKey(DeviceType.LIGHT, 1, 1, SubType.NONE), Platform.LIGHT, {}, True)
    unique_id = f"{device.key.unique_id}:wallpad.invalid"
    child = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "KOCOM LIGHT")},
        connections={("wallpad.invalid", unique_id)},
        via_device_id=parent.id,
    )

    async def start(gateway):
        assert gateway.device_registry_id == parent.id
        gateway.on_device_state(device)

    with (
        patch.object(KocomGateway, "async_start", start),
        patch.object(KocomGateway, "async_stop", new=AsyncMock()) as stop,
        patch.object(KocomGateway, "async_get_entity_registry", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        gateway = next(iter(entry.runtime_data.running.values()))
        info = KocomLight(gateway, device).device_info
        if info is not None and not isinstance(info, dict):
            info = info.as_dict()
        assert info is not None and info.get("via_device_id") == parent.id
        assert "via_device" not in info
        assert "connections" not in info
        entity_id = er.async_get(hass).async_get_entity_id("light", DOMAIN, unique_id)
        assert entity_id is not None
        entity = er.async_get(hass).async_get(entity_id)
        assert entity is not None and entity.device_id == child.id
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        reloaded = er.async_get(hass).async_get(entity_id)
        assert reloaded is not None and reloaded.id == entity.id
        assert reloaded.device_id == child.id
        registered = registry.async_get(child.id)
        assert isinstance(registered, dr.DeviceEntry)
        assert registered.via_device_id == parent.id
        assert (registered.name, registered.connections) == ("Light", set())
        assert next(iter(entry.runtime_data.running.values())).device_registry_id == parent.id
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert not hasattr(entry, "runtime_data")
        assert stop.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_forward", [False, True], ids=["exception", "cancellation"])
async def test_platform_forward_failure_stops_gateway_before_retry(hass, cancel_forward):
    entry = MockConfigEntry(domain=DOMAIN, data=CONVERTED)
    entry.add_to_hass(hass)
    writers = [create_autospec(asyncio.StreamWriter, instance=True) for _ in range(2)]
    open_tcp = AsyncMock(side_effect=[(asyncio.StreamReader(), writer) for writer in writers])
    forwarded = asyncio.Event()
    failure = RuntimeError("test platform forwarding failure")
    gateways = []
    tasks = []

    async def forward(_entry, _platforms):
        gateway = next(iter(entry.runtime_data.running.values()))
        gateways.append(gateway)
        tasks.extend((gateway._task_reader, gateway._task_sender, gateway._task_freshness_queries))
        forwarded.set()
        if cancel_forward:
            await asyncio.Future()
        raise failure

    with (
        patch("asyncio.open_connection", new=open_tcp),
        patch.object(KocomGateway, "async_get_entity_registry", new=AsyncMock()),
        patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=forward) as forward_mock,
    ):
        setup = asyncio.create_task(async_setup_entry(hass, entry))
        try:
            await asyncio.wait_for(forwarded.wait(), 1)
            if cancel_forward:
                setup.cancel()
            with pytest.raises(asyncio.CancelledError if cancel_forward else RuntimeError) as raised:
                await asyncio.wait_for(setup, 1)
            if not cancel_forward:
                assert raised.value is failure

            (stopped,) = gateways
            assert all(task is not None and task.done() for task in tasks)
            assert not stopped.conn._is_connected()
            writers[0].close.assert_called_once()
            assert not entry.runtime_data.running and entry.runtime_data.stop_listener is None

            forward_mock.side_effect = None
            forward_mock.return_value = None
            assert await async_setup_entry(hass, entry)
            retry = next(iter(entry.runtime_data.running.values()))
            assert retry is not stopped and retry.conn._is_connected()
            assert open_tcp.await_count == 2
        finally:
            setup.cancel()
            await asyncio.gather(setup, return_exceptions=True)
            await entry.runtime_data.stop()
            entry.runtime_data.unlisten_stop()


@pytest.mark.asyncio
async def test_entities_from_all_kocom_platforms_are_push_only(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899})
    entry.add_to_hass(hass)

    async def start(gateway):
        for report in (
            "aa5530bc0001000e0100ff00000000000000fb0d0d",  # light
            "aa5530bc0001003b0100ff00000000000000280d0d",  # outlet
            "aa5530bc00010036010011001600140000005f0d0d",  # thermostat
            "aa5530bc000100390200100003001a1600006b0d0d",  # air conditioner
            "aa5530bc0001004800001102800007230200f40d0d",  # ventilation
            "aa5530dc002c0101000200000000000000003c0d0d",  # gas valve
            "aa5530bc0001004400000331320000000000970d0d",  # elevator button and sensors
            "aa5530bc0001006000040000000000000000510d0d",  # motion
            "aa5530bc00010098010023110258012c19328c0d0d",  # air quality
            "aa5530bc0001000eff6500000000000000005f0d0d",  # cutoff binary sensor
        ):
            gateway.controller.feed(bytes.fromhex(report))

    with (
        patch.object(KocomGateway, "async_start", start),
        patch.object(KocomGateway, "async_get_entity_registry", new=AsyncMock()),
        patch.object(AsyncConnection, "_is_connected", return_value=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        try:
            await hass.async_block_till_done()
            rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            connectivity = [row for row in rows if row.unique_id == "connectivity:wallpad.invalid"]
            assert len(connectivity) == 1
            assert {DeviceType(int(row.unique_id.split("-", 1)[0])) for row in rows if row not in connectivity} == {
                DeviceType.LIGHT, DeviceType.LIGHTCUTOFF, DeviceType.OUTLET, DeviceType.THERMOSTAT,
                DeviceType.AIRCONDITIONER, DeviceType.VENTILATION, DeviceType.GASVALVE,
                DeviceType.ELEVATOR, DeviceType.MOTION, DeviceType.AIRQUALITY,
            }
            platforms = ep.async_get_platforms(hass, DOMAIN)
            assert {platform.domain for platform in platforms} == {
                "light", "switch", "button", "valve", "climate", "fan", "sensor", "binary_sensor",
            }
            for platform in platforms:
                assert platform.entities, platform.domain
                for entity in platform.entities.values():
                    assert entity.should_poll is False, entity.entity_id
                    if isinstance(entity, KocomValve):
                        assert entity.device_class == ValveDeviceClass.GAS
                        assert entity.supported_features == ValveEntityFeature.CLOSE
                        assert not entity.reports_position and entity.is_closed
                    if isinstance(entity, KocomBinarySensor) and entity._device.key.sub_type == SubType.ERRCODE:
                        assert entity.entity_category == EntityCategory.DIAGNOSTIC
                        assert "error_code" in (entity.extra_state_attributes or {})
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_reconfigure_keeps_deselected_lighting_rows_without_restoring_or_readding_entities(
    hass: HomeAssistant,
) -> None:
    host = "wallpad.invalid"
    entry = MockConfigEntry(domain=DOMAIN, data={"host": host, "port": 8899})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    light_packets = (
        (DeviceKey(DeviceType.LIGHT, 1, 0, SubType.NONE), Platform.LIGHT,
         "aa5530bc0001000e0100ff00000000000000fb0d0d"),
        (DeviceKey(DeviceType.LIGHTCUTOFF, 255, 0, SubType.NONE), Platform.BINARY_SENSOR,
         "aa5530bc0001000eff6500000000000000005f0d0d"),
    )
    thermostat_key = DeviceKey(DeviceType.THERMOSTAT, 1, 0, SubType.NONE)
    thermostat_packet = bytes.fromhex("aa5530bc00010036010011001600140000005f0d0d")

    with (
        patch.object(KocomGateway, "async_start", new=AsyncMock()),
        patch.object(AsyncConnection, "_is_connected", return_value=True),
        patch.object(AsyncConnection, "send", new=AsyncMock()) as send,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        try:
            first: KocomGateway = next(iter(entry.runtime_data.running.values()))
            for _, _, packet in light_packets:
                first.controller.feed(bytes.fromhex(packet))
            first.controller.feed(thermostat_packet)
            await hass.async_block_till_done()
            rows = []
            cache = []
            for key, platform, packet in light_packets:
                entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{key.unique_id}:{host}")
                assert entity_id is not None
                row, state = registry.async_get(entity_id), hass.states.get(entity_id)
                assert row is not None and state is not None and state.state == "on"
                rows.append(row)
                cache.append((state, {"packet": packet}))
            mock_restore_cache_with_extra_data(hass, cache)

            flow = await _open_converter(hass, entry)
            result = await hass.config_entries.flow.async_configure(flow["flow_id"], {
                "connected_devices": ["thermostat"],
            })
            assert result.get("reason") == "reconfigure_successful"
            await hass.async_block_till_done()
            reloaded: KocomGateway = next(iter(entry.runtime_data.running.values()))
            assert reloaded is not first
            for key, _, packet in light_packets:
                assert reloaded.registry.get(key) is None
                reloaded.controller.feed(bytes.fromhex(packet))
                assert reloaded.registry.get(key) is None
                assert not reloaded.is_device_state_confirmed(key)
            reloaded.controller.feed(thermostat_packet)
            await hass.async_block_till_done()
            assert reloaded.is_device_available(thermostat_key)

            provided = {
                entity_id for platform in ep.async_get_platforms(hass, DOMAIN)
                for entity_id in platform.entities
            }
            for row in rows:
                retained = registry.async_get(row.entity_id)
                assert retained is not None and retained.id == row.id
                assert row.entity_id not in provided
            send.assert_not_awaited()
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)


GAS_CLOSE_REQUEST = bytes.fromhex("aa5530bc002c0001000200000000000000001b0d0d")
GAS_CLOSE_ANSWER_OPEN = bytes.fromhex(
    "aa5530dc0001002c000200000000000000003b0d0d"  # acknowledgement DC, close
    "aa5530bc0001002c000100000000000000001a0d0d"  # report BC, open
)
GAS_REPORT_CLOSED = bytes.fromhex("aa5530bc0001002c000200000000000000001b0d0d")


def _synthetic_switch_services(hass: HomeAssistant) -> list[tuple[str, str]]:
    """Register switch services whose turn_on/turn_off change the synthetic entities' states."""
    calls: list[tuple[str, str]] = []

    def register(service: str, value: str) -> None:
        async def handle(call: ServiceCall) -> None:
            entity_ids = call.data["entity_id"]
            for entity_id in [entity_ids] if isinstance(entity_ids, str) else entity_ids:
                calls.append((service, entity_id))
                hass.states.async_set(entity_id, value)

        hass.services.async_register("switch", service, handle)

    register("turn_off", "off")
    register("turn_on", "on")
    return calls


def _virtual_connection_patches(sent: list[bytes]):
    async def send(_connection, data):
        sent.append(data)
        return len(data)

    async def recv(_connection, _nbytes, timeout=0.05):
        await asyncio.sleep(timeout)
        return b""

    return (
        patch.object(AsyncConnection, "open", new=AsyncMock(return_value=True)),
        patch.object(AsyncConnection, "close", new=AsyncMock()),
        patch.object(AsyncConnection, "_is_connected", return_value=True),
        patch.object(AsyncConnection, "idle_since", return_value=99.0),
        patch.object(AsyncConnection, "recv", recv),
        patch.object(AsyncConnection, "send", send),
    )


async def _settle(hass: HomeAssistant) -> None:
    for _ in range(3):
        await hass.async_block_till_done()
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_virtual_gasvalve_cuts_follows_switches_and_stops_after_deselection(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    host = "wallpad.invalid"
    master, relay = "switch.synthetic_fire_breaker", "switch.synthetic_induction_cut"
    virtual_keys = ("virtual_gasvalve_master", "virtual_gasvalve_cut_relay", "virtual_gasvalve_cut_on")
    hass.states.async_set(master, "on")
    hass.states.async_set(relay, "off")
    entry = MockConfigEntry(domain=DOMAIN, data={
        "host": host, "port": 8899, "connected_devices": ["light", "virtual_gasvalve"],
        "virtual_gasvalve_master": master, "virtual_gasvalve_cut_relay": relay,
        "virtual_gasvalve_cut_on": True,
    })
    entry.add_to_hass(hass)
    sent: list[bytes] = []
    opened, closed, connected, idle, recv, send = _virtual_connection_patches(sent)

    async def settle():
        await _settle(hass)

    with opened, closed, connected as connected, idle, recv, send:
        assert await hass.config_entries.async_setup(entry.entry_id)
        try:
            await settle()
            # Synthetic switch services that change the switches replace the platform's ones.
            calls = _synthetic_switch_services(hass)
            gateway: KocomGateway = next(iter(entry.runtime_data.running.values()))
            by_identifier = {
                identifier: device
                for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
                for identifier in device.identifiers
            }
            parent = by_identifier[(DOMAIN, host)]
            virtual = by_identifier[(DOMAIN, f"virtual_gasvalve:{host}")]
            assert virtual.name == "Gas Valve" and virtual.via_device_id == parent.id
            assert "deprecated as device infos" not in caplog.text
            registry = er.async_get(hass)
            entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"virtual_gasvalve:{host}")
            assert entity_id is not None
            row = registry.async_get(entity_id)
            assert row is not None and row.device_id == virtual.id

            def sensor() -> State:
                state = hass.states.get(entity_id)
                assert state is not None
                return state

            assert sensor().state == "on" and sensor().attributes["device_class"] == "opening"
            # Availability follows the switches, not the bus.
            connected.return_value = False
            gateway._sync_connection_availability()
            await settle()
            assert sensor().state == "on"
            connected.return_value = True
            gateway._sync_connection_availability()
            hass.states.async_set(master, "off")
            await settle()
            assert sensor().state == "off"
            hass.states.async_set(master, "unavailable")
            await settle()
            assert sensor().state == "unavailable"
            hass.states.async_set(relay, "on")
            await settle()
            assert sensor().state == "off"
            hass.states.async_set(master, "on")
            hass.states.async_set(relay, "off")
            await settle()
            assert sensor().state == "on"

            sent.clear()
            gateway.controller.feed(GAS_CLOSE_REQUEST)
            await settle()
            assert sorted(calls) == [("turn_off", master), ("turn_on", relay)]
            assert hass.states.get(master).state == "off"  # type: ignore[union-attr]
            assert hass.states.get(relay).state == "on"  # type: ignore[union-attr]
            # The sensor follows the switches the close changed, and the change is reported.
            assert sensor().state == "off"
            assert sent == [GAS_CLOSE_ANSWER_OPEN, GAS_REPORT_CLOSED]

            # Reset both switches to their non-cut states, then deselect and reload.
            hass.states.async_set(master, "on")
            hass.states.async_set(relay, "off")
            await settle()
            assert sensor().state == "on"
            flow = await _open_converter(hass, entry)
            result = await hass.config_entries.flow.async_configure(flow["flow_id"], {
                "connected_devices": ["light"],
            })
            assert result.get("reason") == "reconfigure_successful"
            await settle()
            reloaded: KocomGateway = next(iter(entry.runtime_data.running.values()))
            assert reloaded is not gateway and reloaded.virtual_gasvalve is None
            assert all(key not in entry.data for key in virtual_keys)
            calls.clear()
            sent.clear()
            reloaded.controller.feed(GAS_CLOSE_REQUEST)
            hass.states.async_set(master, "off")
            await settle()
            assert calls == [] and sent == []
            retained = registry.async_get(entity_id)
            assert retained is not None and retained.id == row.id
            provided = {
                provided_id for platform in ep.async_get_platforms(hass, DOMAIN)
                for provided_id in platform.entities
            }
            assert entity_id not in provided
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_two_entries_update_only_their_own_virtual_gasvalve_sensor(hass: HomeAssistant) -> None:
    switches = {
        "first.invalid": ("switch.synthetic_first_breaker", "switch.synthetic_first_cut"),
        "second.invalid": ("switch.synthetic_second_breaker", "switch.synthetic_second_cut"),
    }
    entries = []
    for host, (master, relay) in switches.items():
        hass.states.async_set(master, "on")
        hass.states.async_set(relay, "off")
        entry = MockConfigEntry(domain=DOMAIN, unique_id=host, data={
            "host": host, "port": 8899, "connected_devices": ["light", "virtual_gasvalve"],
            "virtual_gasvalve_master": master, "virtual_gasvalve_cut_relay": relay,
            "virtual_gasvalve_cut_on": True,
        })
        entry.add_to_hass(hass)
        entries.append(entry)
    sent: list[bytes] = []
    opened, closed, connected, idle, recv, send = _virtual_connection_patches(sent)
    with opened, closed, connected, idle, recv, send:
        # Setting up the domain loads both entries.
        assert await hass.config_entries.async_setup(entries[0].entry_id)
        try:
            await _settle(hass)
            assert all(entry.state is ConfigEntryState.LOADED for entry in entries)
            registry = er.async_get(hass)
            entity_ids = {
                host: registry.async_get_entity_id("binary_sensor", DOMAIN, f"virtual_gasvalve:{host}")
                for host in switches
            }
            # The two real binary-sensor entities, observed through their state writes.
            sensors = {
                entity.entity_id: entity for platform in ep.async_get_platforms(hass, DOMAIN)
                if platform.domain == "binary_sensor"
                for entity in platform.entities.values()
                if entity.entity_id in entity_ids.values()
            }
            assert set(sensors) == set(entity_ids.values())
            writes: dict[str, int] = dict.fromkeys(sensors, 0)
            for entity_id, entity in sensors.items():
                original = entity.async_write_ha_state

                def counted(entity_id=entity_id, original=original) -> None:
                    writes[entity_id] += 1
                    original()

                entity.async_write_ha_state = counted  # type: ignore[method-assign]
            first, second = entity_ids["first.invalid"], entity_ids["second.invalid"]
            assert first is not None and second is not None
            hass.states.async_set(switches["first.invalid"][0], "off")
            await _settle(hass)
            assert hass.states.get(first).state == "off"  # type: ignore[union-attr]
            assert hass.states.get(second).state == "on"  # type: ignore[union-attr]
            assert writes == {first: 1, second: 0}
            hass.states.async_set(switches["second.invalid"][1], "on")
            await _settle(hass)
            assert hass.states.get(first).state == "off"  # type: ignore[union-attr]
            assert hass.states.get(second).state == "off"  # type: ignore[union-attr]
            assert writes == {first: 1, second: 1}
        finally:
            for entry in entries:
                assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_mode", [0x00, 0x02])
async def test_fan_first_and_later_known_presets_reach_real_consumer(hass, first_mode):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899})
    entry.add_to_hass(hass)

    def report(mode):
        packet = bytearray.fromhex("aa5530bc0001004800001102800007230200f40d0d")
        packet[11] = mode
        packet[18] = sum(packet[2:18]) % 256
        return bytes(packet)

    async def start(gateway):
        gateway.controller.feed(report(first_mode))

    with (
        patch.object(KocomGateway, "async_start", start),
        patch.object(KocomGateway, "async_stop", new=AsyncMock()),
        patch.object(KocomGateway, "async_get_entity_registry", new=AsyncMock()),
        patch.object(AsyncConnection, "_is_connected", return_value=True),
        patch.object(AsyncConnection, "send", new=AsyncMock()) as send,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        gateway = next(iter(entry.runtime_data.running.values()))
        key = DeviceKey(DeviceType.VENTILATION, 0, 0, SubType.NONE)
        entity_id = er.async_get(hass).async_get_entity_id("fan", DOMAIN, f"{key.unique_id}:wallpad.invalid")
        assert entity_id is not None
        before = hass.states.get(entity_id)
        assert before is not None and before.state == "on"
        original_flags = before.attributes["supported_features"]
        assert bool(original_flags & FanEntityFeature.PRESET_MODE) == (first_mode == 0x02)
        if first_mode == 0x02:
            assert before.attributes["preset_modes"] == ["ventilation", "auto"]
        for mode, token in ((0x02, "auto"), (0x08, "air_purification")):
            gateway.controller.feed(report(mode))
            await hass.async_block_till_done()
            state = hass.states.get(entity_id)
            assert state is not None and state.state == "on"
            assert state.attributes["preset_mode"] == token
            assert token in state.attributes["preset_modes"]
            assert state.attributes["supported_features"] == original_flags | FanEntityFeature.PRESET_MODE
            assert state.attributes["percentage"] == before.attributes["percentage"]
        send.assert_not_awaited()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


ELEVATOR_REQUEST = bytes.fromhex("aa5530bc0001004400010000000000000000320d0d")
ELEVATOR_ARRIVAL = bytes.fromhex("aa5530bc0001004400000331320000000000970d0d")
PANEL_UP_CALL = bytes.fromhex("aa5530bc0044ff5400010200000000000000860d0d")
PANEL_UP_ACK = bytes.fromhex("aa5530dc00540044ff010200000000000000a60d0d")
PANEL_ELEVATOR_CALL = bytes.fromhex("aa5530bc0044ff5400010100000000000000850d0d")
PANEL_ELEVATOR_ACK = bytes.fromhex("aa5530dc00540044ff010100000000000000a50d0d")
PANEL_ELEVATOR_ARRIVAL = bytes.fromhex("aa5530bc005400440001030c000000000000940d0d")


@asynccontextmanager
async def restored_elevator(hass, packet=ELEVATOR_ARRIVAL):
    """Persist real entity extra data and restore it into a fresh loaded gateway."""
    host = "wallpad.invalid"
    entry = MockConfigEntry(domain=DOMAIN, data=CONVERTED)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    source = KocomGateway(hass, entry, host, 8899)
    source._restore_mode = True
    source.controller.feed(bytes.fromhex("aa5530bc0001004400000182000000000000b40d0d"))
    source.controller.feed(packet)
    source._restore_mode = False
    ids, cache = {}, []
    for platform, subtype in ((Platform.BUTTON, SubType.NONE),
                              (Platform.BINARY_SENSOR, SubType.CALL),
                              (Platform.SENSOR, SubType.DIRECTION),
                              (Platform.SENSOR, SubType.FLOOR)):
        key = DeviceKey(DeviceType.ELEVATOR, 0, 0, subtype)
        device = source.registry.get(key)
        assert device is not None
        entity = {Platform.BUTTON: KocomButton, Platform.BINARY_SENSOR: KocomBinarySensor, Platform.SENSOR: KocomSensor}[platform](source, device)
        saved = entity.extra_restore_state_data.as_dict()
        assert saved["packet"] == packet.hex()
        unique_id = entity.unique_id
        assert unique_id is not None
        registered = registry.async_get_or_create(platform, DOMAIN, unique_id, config_entry=entry)
        if subtype == SubType.NONE:
            registry.async_update_entity(registered.entity_id, name="우리 호출", translation_key="elevator")
        ids[subtype] = registered.entity_id
        cache.append((State(registered.entity_id, "unknown"), saved))
    mock_restore_cache_with_extra_data(hass, cache)
    sent = []
    response = [ELEVATOR_ARRIVAL]
    holder = []

    async def start(gateway):
        gateway._sync_connection_availability()
        gateway._task_sender = hass.async_create_background_task(gateway._sender_loop(), "elevator test sender")

    async def send(_connection, data):
        sent.append(data)
        holder[0].controller.feed(response[0])
        return len(data)

    with (
        patch.object(KocomGateway, "async_start", start),
        patch.object(AsyncConnection, "_is_connected", return_value=True) as connected,
        patch.object(AsyncConnection, "open", new=AsyncMock()) as opened,
        patch.object(AsyncConnection, "close", new=AsyncMock()),
        patch.object(AsyncConnection, "idle_since", return_value=99.0),
        patch.object(AsyncConnection, "send", send),
        patch.object(controller_module, "CMD_CONFIRM_TIMEOUT", 0.01),
        patch.object(gateway_module, "SEND_RETRY_MAX", 1),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        gateway = next(iter(entry.runtime_data.running.values()))
        holder.append(gateway)
        assert gateway is not source
        assert sent == []
        opened.assert_not_awaited()
        for subtype, entity_id in ids.items():
            key = DeviceKey(DeviceType.ELEVATOR, 0, 0, subtype)
            assert registry.async_get_entity_id(entity_id.split(".")[0], DOMAIN, f"{key.unique_id}:{host}") == entity_id
            assert not gateway.is_device_state_confirmed(key)
        try:
            yield gateway, ids, sent, response, connected
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


async def elevator_service(hass, ids, subtype=SubType.NONE):
    await hass.services.async_call("button", "press", {"entity_id": ids[subtype]}, blocking=True)
    await hass.async_block_till_done()


def elevator_states(hass, ids):
    states = [hass.states.get(ids[subtype]) for subtype in (SubType.CALL, SubType.DIRECTION, SubType.FLOOR)]
    assert all(state is not None for state in states)
    return [state.state for state in states if state is not None]


def elevator_rows(hass, entry):
    return {
        row.unique_id: row for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if row.unique_id.startswith("9-")
    }


def fixed_elevator_ids(hass, entry):
    rows = elevator_rows(hass, entry)
    subtypes = (SubType.NONE, SubType.CALL, SubType.DIRECTION, SubType.FLOOR)
    if entry.data.get("elevator_line") == "panel":
        subtypes = (*subtypes, SubType.UP)
    expected = {subtype: f"9-0_0-{subtype.value}:wallpad.invalid" for subtype in subtypes}
    assert set(rows) == set(expected.values())
    return {subtype: rows[uid].entity_id for subtype, uid in expected.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize(("line", "subtype", "request_frame", "response", "states"), [
    ("wallpad", SubType.NONE, ELEVATOR_REQUEST, ELEVATOR_ARRIVAL, ["off", "arrival", "12"]),
    ("panel", SubType.NONE, PANEL_ELEVATOR_CALL, PANEL_ELEVATOR_ACK, ["on", "called", "unknown"]),
    ("panel", SubType.UP, PANEL_UP_CALL, PANEL_UP_ACK, ["on", "called", "unknown"]),
])
async def test_fixed_elevator_calls_before_any_report(hass, line, subtype, request_frame, response, states):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899, "elevator_line": line})
    entry.add_to_hass(hass)
    sent = []
    opened, closed, connected, idle, recv, send = _virtual_connection_patches(sent)
    with opened, closed, connected, idle, recv, send:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        ids = fixed_elevator_ids(hass, entry)
        assert elevator_states(hass, ids) == ["unknown"] * 3
        assert sent == []

        async def reply(_connection, data):
            sent.append(data)
            next(iter(entry.runtime_data.running.values())).controller.feed(response)
            return len(data)

        with patch.object(AsyncConnection, "send", reply):
            await elevator_service(hass, ids, subtype)
            assert sent == [request_frame]
        assert elevator_states(hass, ids) == states
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [
    {}, {"elevator_line": "auto"}, {"elevator_line": "other"}, {"elevator_line": ["panel"]},
    {"elevator_line": "wallpad", "connected_devices": ["light"]},
])
async def test_no_proactive_elevator_without_selected_fixed_line(hass, settings):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899, **settings})
    entry.add_to_hass(hass)
    sent = []
    opened, closed, connected, idle, recv, send = _virtual_connection_patches(sent)
    with opened, closed, connected, idle, recv, send:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        assert elevator_rows(hass, entry) == {}
        assert sent == []
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_fixed_elevator_fills_only_missing_states_after_restore(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899, "elevator_line": "wallpad"})
    entry.add_to_hass(hass)
    row = er.async_get(hass).async_get_or_create("switch", DOMAIN, "9-0_0-0:wallpad.invalid", config_entry=entry)
    mock_restore_cache_with_extra_data(hass, [(State(row.entity_id, "unknown"), {"packet": PANEL_ELEVATOR_ACK.hex()})])
    sent = []
    opened, closed, connected, idle, recv, send = _virtual_connection_patches(sent)
    with opened, closed, connected, idle, recv, send:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        ids = fixed_elevator_ids(hass, entry)
        assert ids[SubType.NONE] == row.entity_id.replace("switch.", "button.")
        assert elevator_states(hass, ids) == ["unknown"] * 3
        gateway = next(iter(entry.runtime_data.running.values()))
        for subtype in (SubType.NONE, SubType.CALL, SubType.DIRECTION):
            assert gateway.registry.get(DeviceKey(DeviceType.ELEVATOR, 0, 0, subtype))._packet == PANEL_ELEVATOR_ACK
        assert gateway.registry.get(DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.FLOOR)).state is None
        assert sent == []
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before_platforms", "before_subscription", "after_setup"])
async def test_fixed_elevator_first_report_is_shown_and_saved(hass, timing):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899, "elevator_line": "panel"})
    entry.add_to_hass(hass)
    sent = []
    opened, closed, connected, idle, recv, send = _virtual_connection_patches(sent)
    start = KocomGateway.async_start
    subscribe = KocomButton.async_added_to_hass

    async def start_gateway(gateway):
        await start(gateway)
        if timing == "before_platforms":
            gateway.controller.feed(ELEVATOR_ARRIVAL)

    async def subscribe_button(entity):
        if timing == "before_subscription":
            assert entity._device.state is None
            entity.gateway.controller.feed(ELEVATOR_ARRIVAL)
        await subscribe(entity)

    with opened, closed, connected, idle, recv, send:
        with (
            patch.object(KocomGateway, "async_start", start_gateway),
            patch.object(KocomButton, "async_added_to_hass", subscribe_button),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await _settle(hass)
        ids = fixed_elevator_ids(hass, entry)
        if timing == "after_setup":
            next(iter(entry.runtime_data.running.values())).controller.feed(ELEVATOR_ARRIVAL)
            await _settle(hass)
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]
        packets = {
            entity.entity_id: entity.extra_restore_state_data.as_dict()["packet"]
            for platform in ep.async_get_platforms(hass, DOMAIN)
            for entity in platform.entities.values()
            if isinstance(entity, (KocomButton, KocomBinarySensor, KocomSensor)) and entity.entity_id in ids.values()
        }
        assert packets == dict.fromkeys(ids.values(), ELEVATOR_ARRIVAL.hex())
        assert sent == []
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("reloads", [
    ({}, {"elevator_line": "auto"}, {"elevator_line": "panel", "connected_devices": ["light"]}),
    ({"elevator_line": "wallpad"},),
], ids=["panel-auto", "panel-wallpad"])
async def test_packetless_elevator_reload_keeps_registry_rows(hass, reloads):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "wallpad.invalid", "port": 8899, "elevator_line": "panel"})
    entry.add_to_hass(hass)
    sent = []
    opened, closed, connected, idle, recv, send = _virtual_connection_patches(sent)
    with opened, closed, connected, idle, recv, send:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        ids = fixed_elevator_ids(hass, entry)
        rows = {uid: row.id for uid, row in elevator_rows(hass, entry).items()}
        for settings in reloads:
            hass.config_entries.async_update_entry(entry, data={**entry.data, **settings})
            assert await hass.config_entries.async_reload(entry.entry_id)
            await _settle(hass)
            assert rows == {uid: row.id for uid, row in elevator_rows(hass, entry).items()}
            if settings.get("elevator_line") == "wallpad":
                row = er.async_get(hass).async_get(ids[SubType.NONE])
                assert row is not None and row.translation_key == "elevator"
                assert hass.states.get(ids[SubType.UP]).state == "unavailable"
                gateway = next(iter(entry.runtime_data.running.values()))
                assert gateway.registry.get(DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.UP)) is None
            elif not settings:
                assert elevator_states(hass, ids) == ["unknown"] * 3
            else:
                gateway = next(iter(entry.runtime_data.running.values()))
                for subtype in ids:
                    device = gateway.registry.get(DeviceKey(DeviceType.ELEVATOR, 0, 0, subtype))
                    if settings.get("elevator_line") == "auto" and subtype == SubType.NONE:
                        assert device is not None and device.platform == Platform.BUTTON
                    else:
                        assert device is None
        assert sent == []
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_restored_elevator_first_call_reaches_real_button_service(hass):
    async with restored_elevator(hass) as (gateway, ids, sent, _response, _connected):
        assert elevator_states(hass, ids) == ["unknown", "unknown", "unknown"]
        assert gateway.registry.get(DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.NONE)).state is False
        await elevator_service(hass, ids)
        assert sent == [ELEVATOR_REQUEST]
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]


@pytest.mark.asyncio
async def test_restored_legacy_elevator_request_packet_allows_first_call(hass):
    async with restored_elevator(hass, ELEVATOR_REQUEST) as (gateway, ids, sent, _response, _connected):
        assert elevator_states(hass, ids) == ["unknown", "unknown", "unknown"]
        assert gateway.registry.get(DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.NONE))._packet == ELEVATOR_REQUEST
        await elevator_service(hass, ids)
        assert sent == [ELEVATOR_REQUEST]
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("subtype", "request_frame", "ack"), [
    (SubType.NONE, PANEL_ELEVATOR_CALL, PANEL_ELEVATOR_ACK),
    (SubType.UP, PANEL_UP_CALL, PANEL_UP_ACK),
])
async def test_restored_panel_elevator_sends_the_panel_call(hass, subtype, request_frame, ack):
    async with restored_elevator(hass, PANEL_ELEVATOR_ARRIVAL) as (gateway, ids, sent, response, _connected):
        assert elevator_states(hass, ids) == ["unknown", "unknown", "unknown"]
        assert not gateway._elevator_call_polls
        registry = er.async_get(hass)
        row = registry.async_get(ids[SubType.NONE])
        assert row is not None
        assert (row.name, row.translation_key) == ("우리 호출", "elevator-down")
        ids[SubType.UP] = registry.async_get_entity_id("button", DOMAIN, "9-0_0-13:wallpad.invalid")
        up = gateway.registry.get(DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.UP))
        assert up is not None and up._packet == PANEL_ELEVATOR_ARRIVAL
        assert hass.states.get(ids[SubType.UP]).state == "unknown"
        response[0] = ack
        await elevator_service(hass, ids, subtype)
        assert sent == [request_frame]
        assert elevator_states(hass, ids) == ["on", "called", "unknown"]
        gateway.controller.feed(PANEL_ELEVATOR_ARRIVAL)
        await hass.async_block_till_done()
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]


@pytest.mark.asyncio
async def test_elevator_fresh_arrival_completes_service_with_off_direction_and_floor(hass):
    async with restored_elevator(hass) as (gateway, ids, sent, _response, _connected):
        gateway.controller.feed(ELEVATOR_ARRIVAL)
        await hass.async_block_till_done()
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]
        await elevator_service(hass, ids)
        assert sent == [ELEVATOR_REQUEST]
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]


@pytest.mark.asyncio
async def test_elevator_only_exposes_press(hass):
    async with restored_elevator(hass) as (_, ids, sent, _, _):
        assert ids[SubType.NONE].startswith("button.")
        assert ids[SubType.CALL].startswith("binary_sensor.")
        assert not hass.services.has_service("button", "turn_off")
        assert sent == []


@pytest.mark.asyncio
async def test_elevator_echo_only_call_fails_without_confirming_state(hass):
    async with restored_elevator(hass) as (gateway, ids, sent, response, _connected):
        response[0] = ELEVATOR_REQUEST
        with pytest.raises(HomeAssistantError) as error:
            await elevator_service(hass, ids)
        assert error.value.translation_key == "command_failed"
        assert sent == [ELEVATOR_REQUEST]
        assert elevator_states(hass, ids) == ["unknown", "unknown", "unknown"]
        assert not gateway.is_device_state_confirmed(DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.NONE))
        gateway.controller.feed(ELEVATOR_ARRIVAL)
        await hass.async_block_till_done()
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]
        assert sent == [ELEVATOR_REQUEST]


@pytest.mark.asyncio
async def test_elevator_disconnect_rejects_service_and_reconnect_is_unknown(hass, caplog):
    async with restored_elevator(hass) as (gateway, ids, sent, _response, connected):
        gateway.controller.feed(ELEVATOR_ARRIVAL)
        await hass.async_block_till_done()
        connected.return_value = False
        gateway._sync_connection_availability()
        await hass.async_block_till_done()
        assert elevator_states(hass, ids) == ["unavailable", "unavailable", "unavailable"]
        caplog.clear()
        await elevator_service(hass, ids)
        assert any(record.name == "homeassistant.helpers.service" and ids[SubType.NONE] in record.getMessage() for record in caplog.records)
        assert sent == []
        connected.return_value = True
        gateway._sync_connection_availability()
        await hass.async_block_till_done()
        assert elevator_states(hass, ids) == ["unknown", "unknown", "unknown"]
        await elevator_service(hass, ids)
        assert sent == [ELEVATOR_REQUEST]
        assert elevator_states(hass, ids) == ["off", "arrival", "12"]


@pytest.mark.asyncio
async def test_connectivity_sensor_follows_transport_on_the_parent_device(hass: HomeAssistant) -> None:
    host = "wallpad.invalid"
    entry = MockConfigEntry(domain=DOMAIN, data={"host": host, "port": 8899})
    entry.add_to_hass(hass)
    opened, closed, connected, idle, recv, send = _virtual_connection_patches([])
    with opened, closed, connected as connected, idle, recv, send:
        connected.return_value = False
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        gateway: KocomGateway = next(iter(entry.runtime_data.running.values()))
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"connectivity:{host}")
        assert entity_id is not None
        row = registry.async_get(entity_id)
        assert row is not None and row.device_id is not None
        assert row.device_id == gateway.device_registry_id and row.entity_category == EntityCategory.DIAGNOSTIC
        parent = dr.async_get(hass).async_get(row.device_id)
        assert parent is not None and parent.identifiers == {(DOMAIN, host)}
        assert parent.name == "Kocom Wallpad"

        # A converter that is unreachable from the start already shows as disconnected.
        for value, expected in ((False, "off"), (True, "on"), (False, "off"), (True, "on")):
            connected.return_value = value
            gateway._sync_connection_availability()
            await _settle(hass)
            state = hass.states.get(entity_id)
            assert state is not None and state.state == expected
            assert state.attributes["device_class"] == "connectivity"

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
