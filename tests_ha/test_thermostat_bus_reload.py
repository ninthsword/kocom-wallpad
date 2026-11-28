"""Thermostat bus protection through a real config-entry reload."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kocom_wallpad import const
from custom_components.kocom_wallpad.gateway import KocomGateway
from custom_components.kocom_wallpad.models import DeviceKey
from custom_components.kocom_wallpad.transport import AsyncConnection

HOST = "wallpad.invalid"
QUERY_GAP = 0.1


def _frame(room: int, target: int, code: int = 0xBC, *, from_wallpad: bool = False) -> bytes:
    wallpad, thermostat = b"\x01\x00", bytes((0x36, room))
    addresses = thermostat + wallpad if from_wallpad else wallpad + thermostat
    body = bytes((0x30, code, 0)) + addresses + bytes((0, 0x11, 0, target, 0, 24, 0, 0, 0))
    return b"\xaa\x55" + body + bytes((sum(body) % 256, 0x0D, 0x0D))


@pytest.mark.asyncio
async def test_reload_holds_bootstrap_and_retains_diagnostic_counts(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=const.DOMAIN, data={"host": HOST, "port": 8899})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    loop = asyncio.get_running_loop()
    gateways: list[KocomGateway] = []
    writes: list[tuple[float, bytes]] = []
    written = asyncio.Event()

    async def start(gateway: KocomGateway) -> None:
        gateways.append(gateway)
        gateway._task_sender = hass.async_create_background_task(
            gateway._sender_loop(), "kocom test sender"
        )
        gateway._sync_connection_availability()
        if len(gateways) == 1:
            gateway.controller.feed(_frame(3, 25, 0xBD) + _frame(3, 25, 0xDC, from_wallpad=True))
        else:
            gateway.controller.feed(_frame(3, 26))

    async def send(_connection: AsyncConnection, packet: bytes) -> int:
        writes.append((loop.time(), packet))
        gateways[-1].controller.feed(_frame(4, 25) + _frame(4, 25, 0xDC, from_wallpad=True))
        written.set()
        return len(packet)

    with (
        patch.object(KocomGateway, "async_start", start),
        patch.object(AsyncConnection, "_is_connected", return_value=True),
        patch.object(AsyncConnection, "idle_since", return_value=99.0),
        patch.object(AsyncConnection, "close", new=AsyncMock()),
        patch.object(AsyncConnection, "send", send),
        patch.object(const, "REQUEST_GAP_AFTER_REPORT_SEC", QUERY_GAP),
        patch.object(const, "BUS_HOLD_SEC", 5.0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        try:
            await hass.async_block_till_done()
            entity_id = registry.async_get_entity_id(Platform.CLIMATE, const.DOMAIN, f"5-3_0-0:{HOST}")
            assert entity_id is not None
            before = hass.states.get(entity_id)
            assert before is not None
            initial = gateways[0]
            initial.controller.feed(_frame(3, 26, 0xDC))
            await hass.async_block_till_done()
            assert hass.states.get(entity_id) is before
            initial.controller.feed(_frame(3, 26) + _frame(3, 26, 0xDC, from_wallpad=True))
            await hass.async_block_till_done()
            changed = hass.states.get(entity_id)
            assert changed is not None and changed.attributes["change_source"] == "wallpad"

            room_4 = DeviceKey(const.DeviceType.THERMOSTAT, 4, 0, const.SubType.NONE)
            registry.async_get_or_create(
                Platform.CLIMATE, const.DOMAIN, f"{room_4.unique_id}:{HOST}", config_entry=entry,
            )
            assert await hass.config_entries.async_reload(entry.entry_id)
            reloaded = gateways[-1]
            assert reloaded is not initial
            assert reloaded.thermostat_bus_stats.ack_seen
            assert reloaded.thermostat_bus_stats.retransmissions == 1
            await asyncio.sleep(QUERY_GAP + 0.05)
            active = reloaded._active_item
            assert active is not None and active.key == room_4 and active.action == "status_query"
            assert writes == []

            ack_at = loop.time()
            reloaded.controller.feed(_frame(3, 26, 0xDC, from_wallpad=True))
            await asyncio.wait_for(written.wait(), 2.0)
            [(sent_at, packet)] = writes
            assert sent_at >= ack_at + QUERY_GAP
            assert (packet[6], packet[9]) == (4, 0x3A)
            assert reloaded.is_device_state_confirmed(room_4)
        finally:
            await hass.config_entries.async_remove(entry.entry_id)
    assert entry.entry_id not in hass.data[const.DOMAIN]["thermostat_bus_stats"]
