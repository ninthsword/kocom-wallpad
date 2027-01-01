"""Offline checks for thermostat bus admission and acknowledgement diagnostics."""

from __future__ import annotations

import asyncio
import logging
import unittest
from types import MappingProxyType, SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, create_autospec, patch

import test_control_path_safety as offline

# isort: split
# The offline fixtures install the Home Assistant shims before these imports.
from homeassistant.components.climate.const import HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from custom_components.kocom_wallpad import const, controller, gateway
from custom_components.kocom_wallpad.climate import KocomClimate
from custom_components.kocom_wallpad.const import DeviceType, SubType
from custom_components.kocom_wallpad.models import DeviceKey, DeviceState

_LIGHT = DeviceKey(DeviceType.LIGHT, 1, 0, SubType.NONE)
_CUTOFF = DeviceKey(DeviceType.LIGHTCUTOFF, 255, 0, SubType.NONE)
_SEND_SKIP = "송신 대기 시간 초과로 패킷 전송을 건너뜁니다"


def _room(index: int) -> DeviceKey:
    return DeviceKey(DeviceType.THERMOSTAT, index, 0, SubType.NONE)


def _frame(
    room: int, target: int = 25, *, code: int = 0xBC, command: int = 0x00,
    from_wallpad: bool = False, away: bool = False, current: int = 24, mode: int = 0x11,
    hot_temp: int = 0, heat_temp: int = 0,
) -> bytes:
    wallpad = b"\x01\x00"
    thermostat = bytes((0x36, room))
    addresses = thermostat + wallpad if from_wallpad else wallpad + thermostat
    payload = bytes((mode, away, target, hot_temp, current, heat_temp, 0, 0)) if command == 0 else bytes(8)
    body = bytes((0x30, code, 0)) + addresses + bytes((command,)) + payload
    return b"\xaa\x55" + body + bytes((sum(body) % 256, 0x0D, 0x0D))


class ThermostatEchoTests(unittest.TestCase):
    def test_acknowledgements_match_all_recent_attempts_without_a_gateway_hook(self) -> None:
        sink = offline._StateSink()
        parser = controller.KocomController(sink)
        now = 100.0
        context = object()
        with patch.object(controller, "time", SimpleNamespace(monotonic=lambda: now)):
            parser.feed(_frame(3))
            parser.note_transmitted(_frame(3, 26, from_wallpad=True, current=0))
            now += 0.2
            parser.note_transmitted(_frame(3, 27, from_wallpad=True, current=0), context)
            for target in (26, 27):
                published = len(sink.states)
                parser.feed(_frame(3, target, code=0xDC))
                self.assertEqual(published, len(sink.states))
                parser.feed(_frame(3, target))
            now += 2.1
            parser.feed(_frame(3, 26, code=0xDC) + _frame(3, 26))
        labels = offline._labels(sink.states)
        self.assertEqual(["integration", "integration", "wallpad"], [label["source"] for label in labels])
        self.assertIs(context, labels[0]["context"])

    def test_configured_ack_wait_extends_recent_attempt_attribution(self) -> None:
        sink = offline._StateSink()
        parser = controller.KocomController(SimpleNamespace(ack_wait=3.0, on_device_state=sink.on_device_state))
        now = 100.0
        context = object()
        with patch.object(controller, "time", SimpleNamespace(monotonic=lambda: now)):
            parser.feed(_frame(3))
            parser.note_transmitted(_frame(3, 26, from_wallpad=True, current=0), context)
            now += 2.5
            parser.feed(_frame(3, 26, code=0xDC) + _frame(3, 26))
            now += 0.6
            parser.feed(_frame(3, 26, code=0xDC) + _frame(3, 27))
        labels = offline._labels(sink.states)
        self.assertEqual(["integration", "wallpad"], [label["source"] for label in labels])
        self.assertIs(context, labels[0]["context"])

    def test_retransmitted_wallpad_command_notifies_and_labels_like_a_first_one(self) -> None:
        class Sink(offline._StateSink):
            def __init__(self) -> None:
                super().__init__()
                self.kinds: list[tuple[str, int]] = []

            def on_thermostat_frame(self, kind: str, frame) -> None:
                self.kinds.append((kind, frame.raw[3]))

        for code in (0xBC, 0xBD):
            with self.subTest(code=code):
                sink = Sink()
                parser = controller.KocomController(sink)
                parser.feed(_frame(3))
                parser.feed(_frame(3, 28, code=code, from_wallpad=True))
                parser.feed(_frame(3, 28))
                self.assertIn(("wallpad_command", code), sink.kinds)
                self.assertEqual(["wallpad"], [label["source"] for label in offline._labels(sink.states)])


class ThermostatBusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.now = 100.0
        loop = asyncio.get_running_loop()
        self.enterContext(patch.object(loop, "time", lambda: self.now))
        self.enterContext(patch.object(loop, "slow_callback_duration", float("inf")))
        self.enterContext(patch.object(gateway, "AsyncConnection", offline._FakeConnection))
        self._start_gateway({})
        self.logs = self.enterContext(self.assertLogs(const.LOGGER, level="DEBUG"))

    def _start_gateway(self, data: dict[str, object]) -> None:
        self.gateway = gateway.KocomGateway(
            create_autospec(HomeAssistant, instance=True),
            create_autospec(ConfigEntry, instance=True, data={**offline._CONVERTED, **data}, entry_id="entry"),
            "test", 1,
        )
        offline.carry_rooms(self.gateway)
        connection = self.gateway.conn
        assert isinstance(connection, offline._FakeConnection)
        self.connection = connection
        self.connection.on_send = self._confirm_command
        self.gateway._sync_connection_availability()
        self.gateway._task_sender = asyncio.create_task(self.gateway._sender_loop())
        self.stats = self.gateway.thermostat_bus_stats

    async def asyncTearDown(self) -> None:
        await self.gateway.async_stop()

    async def _advance(self, seconds: float = 0) -> None:
        self.now += seconds
        for _ in range(12):
            await asyncio.sleep(0)

    def _ack(self, room: int, target: int = 25, *, away: bool = False) -> None:
        self.gateway.controller.feed(_frame(room, target, code=0xDC, from_wallpad=True, away=away))

    def _report(self, room: int, target: int = 25, *, ack: bool = False, away: bool = False) -> None:
        self.gateway.controller.feed(_frame(room, target, away=away))
        if ack:
            self._ack(room, target, away=away)

    def _confirm_command(self, packet: bytes) -> None:
        if packet[5] == 0x36 and packet[9] == 0:
            self._report(packet[6], packet[12], ack=True)
        elif packet[5] == 0x0E and packet[9] == 0:
            self.gateway.on_device_state(DeviceState(_LIGHT, Platform.LIGHT, {}, packet[10] == 255))

    def _light(self) -> asyncio.Task[bool]:
        return asyncio.create_task(self.gateway.async_send_action(_LIGHT, "turn_on"))

    def _query(
        self, room: int, intent: Literal["bootstrap", "refresh"] = "bootstrap"
    ) -> asyncio.Task[bool]:
        return asyncio.create_task(self.gateway._async_send_status_query(
            _room(room), self.gateway._connection_generation, intent=intent
        ))

    def _assert_result(self, task: asyncio.Task[bool], expected: bool = True) -> None:
        self.assertTrue(task.done())
        self.assertIs(task.result(), expected)

    def _records(self, level: int, text: str) -> list[str]:
        return [
            record.getMessage() for record in self.logs.records
            if record.levelno == level and text in record.getMessage()
        ]

    def _assert_no_record(self, text: str) -> None:
        self.assertEqual([], [r.getMessage() for r in self.logs.records if text in r.getMessage()])

    def _enable_cutoff_release(self) -> None:
        self.gateway.entry.data = MappingProxyType({const.CONF_CUTOFF_RELEASE_AFTER_LIGHT: True})
        self.gateway._cutoff_release_enabled = True
        self.gateway.on_device_state(DeviceState(_CUTOFF, Platform.BINARY_SENSOR, {}, False))

    def _make_stale(self, room: int) -> None:
        self.gateway._primary_report_times[_room(room).key] -= gateway.THERMOSTAT_STALE_AFTER + 1

    async def _select_kinds(self, *kinds: str) -> None:
        await self.gateway.async_stop()
        self._start_gateway({"connected_devices": list(kinds)})

    async def test_unselected_reports_stop_before_state_publication(self) -> None:
        await self._select_kinds("thermostat")
        with patch.object(gateway, "async_dispatcher_send") as dispatch:
            self.gateway.controller.feed(offline._light_report(1, b"\xff" + bytes(7)))
            for name in ("cutoff_on", "vent_on", "gas_closed"):
                self.gateway.controller.feed(bytes.fromhex(offline._REPORTS[name]))
            dimming = DeviceKey(DeviceType.DIMMINGLIGHT, 1, 0, SubType.NONE)
            # Dimming is a device-key alias, not a new wire decoder.
            self.gateway.on_device_state(DeviceState(dimming, Platform.LIGHT, {}, True))
            self.assertEqual({}, self.gateway.registry.by_platform)
            self.assertEqual(set(), self.gateway._live_device_keys)
            dispatch.assert_not_called()

            self._report(1)
            self.assertIsNotNone(self.gateway.registry.get(_room(1)))
            self.assertTrue(self.gateway.is_device_state_confirmed(_room(1)))
            dispatch.assert_any_call(
                self.gateway.hass, self.gateway.async_signal_new_device(Platform.CLIMATE),
                [self.gateway.registry.get(_room(1))],
            )

    async def _assert_report_hold_with_selection(self, *, heating: bool) -> None:
        await self._select_kinds(*(("light", "thermostat") if heating else ("light",)))
        self._ack(1)
        with patch.object(gateway, "async_dispatcher_send") as dispatch:
            self.gateway.controller.feed(_frame(1, hot_temp=37, heat_temp=50))
            light = self._light()
            await self._advance(0.1)
            self.assertEqual([], self.connection.sent)
            self.gateway.controller.feed(_frame(1, code=0xDC, from_wallpad=True, hot_temp=37, heat_temp=50))
            await self._advance(0.02)
            self._assert_result(light)
            self.assertEqual([0x0E], [packet[5] for packet in self.connection.sent])
            states = [state for args in dispatch.call_args_list for state in args.args[2]]
            self.assertEqual(
                {SubType.NONE, SubType.HOTTEMP, SubType.HEATTEMP, SubType.ERRCODE} if heating else set(),
                {state.key.sub_type for state in states if state.key.device_type == DeviceType.THERMOSTAT},
            )
        for subtype in (SubType.NONE, SubType.HOTTEMP, SubType.HEATTEMP, SubType.ERRCODE):
            key = DeviceKey(DeviceType.THERMOSTAT, 1, 0, subtype)
            self.assertEqual(heating, self.gateway.registry.get(key) is not None)

    async def test_unselected_thermostat_still_holds_selected_light_write(self) -> None:
        await self._assert_report_hold_with_selection(heating=False)

    async def test_selected_thermostat_still_holds_selected_light_write(self) -> None:
        await self._assert_report_hold_with_selection(heating=True)

    async def test_unselected_thermostat_does_not_schedule_bootstrap_from_registry(self) -> None:
        await self._select_kinds("light")
        row = SimpleNamespace(entity_id="climate.test", unique_id="5-1_0-0:test")
        with (
            patch.object(gateway.er, "async_entries_for_config_entry", return_value=[row]),
            patch.object(self.gateway, "_async_put_entity_dispatch_packet", new=AsyncMock()),
        ):
            await self.gateway.async_get_entity_registry()
        self.assertEqual({_room(1)}, self.gateway._bootstrap_registry_keys)
        self.connection.connected = False
        self.gateway._sync_connection_availability()
        self.connection.connected = True
        self.gateway._sync_connection_availability()
        self.assertIsNone(self.gateway._task_bootstrap_queries)
        self.assertTrue(self.gateway._tx_queue.empty())
        self.assertEqual([], self.connection.sent)

    async def test_unselected_thermostat_does_not_create_refresh_item(self) -> None:
        await self._select_kinds("light")
        key = _room(1)
        self.gateway.registry.upsert(DeviceState(key, Platform.CLIMATE, {}, {}))
        self.gateway._live_device_keys.add(key.key)
        self.gateway._primary_report_times[key.key] = gateway.monotonic() - gateway.THERMOSTAT_STALE_AFTER - 1
        self.assertTrue(self.gateway._is_stale_thermostat(key))
        with patch.object(self.gateway, "_async_queue_item", new=AsyncMock(return_value=False)) as queue:
            await self.gateway._async_refresh_stale_thermostats()
        queue.assert_not_awaited()
        self.assertEqual([], self.connection.sent)

    async def test_unselected_thermostat_away_exit_does_not_queue_restore(self) -> None:
        await self._select_kinds("light")
        self._report(1, 22, ack=True)
        self._report(1, 10, ack=True, away=True)
        self._report(1, 10, ack=True)
        self.assertEqual(22, self.gateway.controller.home_target(1))
        self.assertTrue(self.gateway._tx_queue.empty())
        self.assertEqual([], self.connection.sent)

    async def test_unselected_commands_do_not_create_queue_items(self) -> None:
        await self._select_kinds("thermostat")
        with patch.object(self.gateway, "_async_queue_item", new=AsyncMock(return_value=False)) as queue:
            for device_type in (
                DeviceType.LIGHT, DeviceType.DIMMINGLIGHT, DeviceType.LIGHTCUTOFF,
                DeviceType.VENTILATION, DeviceType.GASVALVE,
            ):
                room = 255 if device_type == DeviceType.LIGHTCUTOFF else 1
                key = DeviceKey(device_type, room, 0, SubType.NONE)
                self.assertFalse(await self.gateway.async_send_action(key, "turn_off"))
        queue.assert_not_awaited()
        self.assertEqual([], self.connection.sent)

    async def test_sender_rejects_queued_unselected_keys_before_generation(self) -> None:
        await self._select_kinds("outlet")
        keys_and_actions = (
            (_LIGHT, "turn_off"),
            (DeviceKey(DeviceType.DIMMINGLIGHT, 1, 0, SubType.NONE), "turn_off"),
            (_CUTOFF, "turn_off"),
            (DeviceKey(DeviceType.VENTILATION, 0, 0, SubType.NONE), "turn_off"),
            (DeviceKey(DeviceType.GASVALVE, 1, 0, SubType.NONE), "turn_off"),
            (_room(1), "status_query"),
        )
        items = [
            gateway._CmdItem(key, action, {}, self.gateway._connection_generation)
            for key, action in keys_and_actions
        ]
        with patch.object(self.gateway.controller, "generate_command", side_effect=ValueError) as generate:
            for item in items:
                self.gateway._tx_queue.put_nowait(item)
            await self._advance()
        self.assertEqual([False] * len(items), [item.future.result() for item in items])
        generate.assert_not_called()
        self.assertEqual([], self.connection.sent)

    async def test_bus_wide_hold_matches_room_and_full_payload(self) -> None:
        self._ack(1)
        self._report(1)
        self._report(1, 31)
        light = self._light()
        thermostat = asyncio.create_task(self.gateway.async_send_action(
            _room(1), "set_temperature", target_temp=27
        ))
        await self._advance()
        self.gateway.controller.feed(_frame(1, 25, code=0xDC, from_wallpad=True, current=23))
        self._ack(2)
        await self._advance(0.1)
        self.assertEqual([], self.connection.sent)
        self._ack(1, 31)
        await self._advance(0.1)
        self.assertEqual([], self.connection.sent)
        self._ack(1)
        await self._advance(0.02)
        self._assert_result(light)
        self._assert_result(thermostat)
        self.assertEqual([0x0E, 0x36], [packet[5] for packet in self.connection.sent])

    async def test_report_during_idle_wait_delays_and_regenerates_command(self) -> None:
        self._report(1, ack=True)
        self.connection.idle = False
        task = asyncio.create_task(self.gateway.async_send_action(
            _room(1), "set_hvac", hvac_mode=HVACMode.HEAT
        ))
        await self._advance()
        self._report(1, 31)
        self.connection.idle = True
        await self._advance(0.3)
        self.assertEqual([], self.connection.sent)
        self._ack(1, 31)
        await self._advance(0.02)
        self._assert_result(task)
        self.assertEqual([31], [packet[12] for packet in self.connection.sent])

    async def test_busy_bus_drops_action_and_queries_without_writing(self) -> None:
        self.connection.idle = False
        self._report(3)
        self._make_stale(3)
        light = self._light()
        await self._advance()
        await self._advance(5.99)
        self.assertFalse(light.done())
        await self._advance(0.02)
        self._assert_result(light, False)
        self.assertEqual([], self.connection.sent)
        self.assertEqual([], self.gateway._pendings)

        intents: tuple[tuple[int, Literal["bootstrap", "refresh"]], ...] = ((2, "bootstrap"), (3, "refresh"))
        for room, intent in intents:
            with self.subTest(intent=intent):
                query = self._query(room, intent)
                await self._advance()
                await self._advance(6.99)
                self.assertFalse(query.done())
                await self._advance(0.02)
                self._assert_result(query, False)
                self.assertEqual([], self.connection.sent)
                self.assertEqual({}, self.gateway._query_observations)
        self.assertEqual(
            [
                f"{_SEND_SKIP} (제어 명령, 6010 ms 대기, 버스 유휴 시간 부족)",
                f"{_SEND_SKIP} (상태 조회, 7010 ms 대기, 버스 유휴 시간 부족)",
                f"{_SEND_SKIP} (상태 조회, 7010 ms 대기, 버스 유휴 시간 부족)",
            ],
            self._records(logging.DEBUG, _SEND_SKIP),
        )

    async def test_busy_bus_drops_away_exit_restore_without_consuming_pending_state(self) -> None:
        self.connection.idle = False
        self._report(1, 22, ack=True)
        self._report(1, 10, ack=True, away=True)
        self._report(1, 10, ack=True)
        await self._advance()
        item = self.gateway._active_item
        assert item is not None and item.restore is not None
        self.assertTrue(self.gateway._is_current_restore(item))

        await self._advance(6.01)
        self.assertTrue(item.future.done())
        self.assertIs(item.future.result(), False)
        self.assertEqual([], self.connection.sent)
        self.assertEqual([], self.gateway._pendings)
        self.assertTrue(self.gateway.controller.is_restore_pending(1, item.restore))
        self.assertEqual(22, self.gateway.controller.home_target(1))

    async def test_restore_report_during_retry_admission_completes_the_request(self) -> None:
        self.connection.on_send = None
        self._report(1, 22, ack=True)
        self._report(1, 10, ack=True, away=True)
        self._report(1, 10, ack=True)
        await self._advance()
        item = self.gateway._active_item
        assert item is not None and item.restore is not None
        self.connection.idle = False
        await self._advance(1.01)
        await self._advance(0.16)
        await self._advance(2.03)
        self._report(1, 22, ack=True)
        await self._advance(0.02)
        self.assertIs(item.future.result(), True)
        self.assertFalse(self.gateway.controller.is_restore_pending(1, item.restore))
        self.assertEqual([(0xBC, 22)], [(packet[3], packet[12]) for packet in self.connection.sent])
        self.assertEqual(1, self.stats.late_command_reports)
        self.assertEqual([], self.gateway._pendings)

    async def test_retry_rechecks_hold_and_recognizes_the_failed_attempt_echo(self) -> None:
        self._report(1, ack=True)

        async def send(packet: bytes) -> int:
            self.connection.sent.append(packet)
            if len(self.connection.sent) == 1:
                self.gateway.controller.feed(_frame(1, 31, mode=0))
                raise OSError("simulated drain failure")
            self.gateway.controller.feed(_frame(1, 25, code=0xDC))
            self._report(1, 30, ack=True)
            return len(packet)

        with patch.object(self.connection, "send", send):
            task = asyncio.create_task(self.gateway.async_send_action(
                _room(1), "set_hvac", hvac_mode=HVACMode.HEAT
            ))
            await self._advance()
            await self._advance(gateway.SEND_RETRY_GAP + 0.02)
            self.assertEqual([25], [packet[12] for packet in self.connection.sent])
            self.gateway.controller.feed(_frame(1, 31, code=0xDC, from_wallpad=True, mode=0))
            await self._advance(0.02)
            self._assert_result(task)
        self.assertEqual([25, 31], [packet[12] for packet in self.connection.sent])
        self.assertEqual([0xBC, 0xBC], [packet[3] for packet in self.connection.sent])
        state = self.gateway.registry.get(_room(1))
        assert state is not None
        self.assertEqual("integration", state._change_label["source"])

    async def test_retransmissions_extend_one_hold_and_keep_the_first_settings(self) -> None:
        self._report(1, ack=True)
        self._report(1, 31)
        task = self._light()
        await self._advance()
        for code in (0xBD, 0xBE):
            await self._advance(0.3)
            self.gateway.controller.feed(_frame(1, 31, code=code))
        await self._advance(0.58)
        self.assertFalse(task.done())
        self.assertEqual([], self.connection.sent)
        self.assertEqual(0, self.stats.missing_acks)
        await self._advance(0.03)
        self._assert_result(task)
        self.assertEqual(2, self.stats.retransmissions)
        self.assertEqual(
            ["난방 1번 방 상태 보고 재전송 (누적 1회)", "난방 1번 방 상태 보고 재전송 (누적 2회)"],
            self._records(logging.DEBUG, "상태 보고 재전송"),
        )
        self.assertEqual(1, self.stats.missing_acks)
        self.assertEqual(
            ["난방 1번 방 월패드 확인 없음 (누적 1회)"], self._records(logging.WARNING, "월패드 확인 없음")
        )
        await self._advance(2.3)
        self._report(1, ack=True)
        self.assertEqual(1, self.stats.possible_reverts)
        reverts = self._records(logging.WARNING, "1번 방 취소 의심")
        self.assertEqual(1, len(reverts))
        self.assertIn("31 °C", reverts[0])
        self.assertIn("25 °C", reverts[0])
        state = self.gateway.registry.get(_room(1))
        assert state is not None and isinstance(state.state, dict)
        self.assertEqual(25, state.state["target_temp"])
        self.assertEqual("device", state._change_label["source"])

    async def test_first_seen_retransmission_and_identical_first_attempt_share_one_hold(self) -> None:
        self._ack(1)
        self.gateway.controller.feed(_frame(1, code=0xBD))
        await self._advance(0.3)
        self._report(1)
        task = self._light()
        await self._advance(0.31)
        self.assertEqual([], self.connection.sent)
        self._ack(1)
        await self._advance(0.02)
        self._assert_result(task)
        await self._advance(0.6)
        self.assertEqual(1, self.stats.retransmissions)
        self.assertEqual(0, self.stats.missing_acks)

    async def test_cutoff_release_skips_when_thermostat_hold_outlasts_its_budget(self) -> None:
        self._enable_cutoff_release()
        self._ack(1)
        light = self._light()
        await self._advance()
        await self._advance(0.95)
        self._report(1)
        await self._advance(0.06)
        self.assertFalse(light.done())
        self.assertEqual(1, len(self.connection.sent))
        for _ in range(14):
            await self._advance(0.4)
            self._report(1)
        await self._advance(0.41)
        self._assert_result(light)
        self.assertEqual(1, len(self.connection.sent))
        self.assertEqual(
            [f"{_SEND_SKIP} (일괄소등 해제, 6010 ms 대기, 월패드 확인 대기)"],
            self._records(logging.DEBUG, _SEND_SKIP),
        )

    async def test_cutoff_release_written_when_hold_ends_in_its_last_poll_interval(self) -> None:
        self._enable_cutoff_release()
        self._ack(1)
        light = self._light()
        await self._advance()
        await self._advance(0.95)
        self._report(1)
        await self._advance(0.06)
        for _ in range(12):
            await self._advance(0.45)
            self._report(1)
        await self._advance(0.59)
        self.assertFalse(light.done())
        self.assertEqual(1, len(self.connection.sent))
        await self._advance(0.02)
        self._assert_result(light)
        self.assertEqual([0x01, 0xFF], [packet[6] for packet in self.connection.sent])
        self._assert_no_record(_SEND_SKIP)

    async def test_cutoff_release_follows_base_idle_rule_before_and_after_ack_seen(self) -> None:
        self._enable_cutoff_release()
        for ack_seen in (False, True):
            if ack_seen:
                self._ack(1)
            self.assertIs(ack_seen, self.stats.ack_seen)
            for turns_idle in (True, False):
                self.connection.sent.clear()
                light = self._light()
                await self._advance()
                self.connection.idle = False
                await self._advance(1.01)
                await self._advance(5.99)
                self.assertFalse(light.done())
                self.connection.idle = turns_idle
                await self._advance(0.02)
                self._assert_result(light)
                expected = [0x01, 0xFF] if turns_idle else [0x01]
                self.assertEqual(expected, [packet[6] for packet in self.connection.sent])
                self.connection.idle = True

    async def test_pre_activation_report_keeps_base_timing_even_when_another_room_activates(self) -> None:
        self.gateway._restore_mode = True
        self._ack(1)
        self.gateway._restore_mode = False
        self.gateway.controller.feed(_frame(1, code=0xBD))
        query = self._query(2)
        await self._advance()
        self._assert_result(query)
        self.assertFalse(self.stats.ack_seen)
        self._ack(3)
        light = self._light()
        await self._advance()
        await self._advance(0.99)
        self.assertFalse(light.done())
        await self._advance(0.02)
        self._assert_result(light)
        self.assertTrue(self.stats.ack_seen)
        await self._advance(1.1)
        self.assertEqual(1, self.stats.retransmissions)
        self.assertEqual(0, self.stats.missing_acks)

    async def test_reconnect_discards_partial_frame_and_holds_next_bootstrap_query(self) -> None:
        self._ack(1)
        partial = _frame(3, code=0xBD)
        self.gateway.controller.feed(partial[:13])
        self.connection.connected = False
        self.gateway._sync_connection_availability()
        self.gateway._bootstrap_registry_keys.update((_room(1), _room(2)))
        self.connection.on_send = lambda packet: self._report(packet[6], ack=packet[6] == 2)
        self.connection.connected = True
        self.gateway._sync_connection_availability()
        self.gateway.controller.feed(partial[13:])
        self.assertEqual(0, self.stats.retransmissions)
        self.assertFalse(self.gateway.is_device_state_confirmed(_room(3)))
        await self._advance()
        self.assertEqual([1], [packet[6] for packet in self.connection.sent])
        await self._advance(0.3)
        self.assertEqual(1, len(self.connection.sent))
        self._ack(1)
        await self._advance(0.98)
        self.assertEqual(1, len(self.connection.sent))
        await self._advance(0.03)
        self.assertEqual([(1, 0x3A), (2, 0x3A)], [(p[6], p[9]) for p in self.connection.sent])
        self.assertTrue(self.gateway.is_device_state_confirmed(_room(2)))

    async def test_query_gap_tracks_report_and_ack_within_admission_budget(self) -> None:
        self._ack(1)
        self._report(1)
        query = self._query(2)
        await self._advance()
        await self._advance(0.61)
        self.assertEqual(1, self.stats.missing_acks)
        self.assertEqual([], self.connection.sent)
        await self._advance(0.3)
        self._ack(1)
        await self._advance(0.98)
        self.assertEqual([], self.connection.sent)
        await self._advance(0.03)
        self._assert_result(query)
        self.assertEqual([0x3A], [packet[9] for packet in self.connection.sent])

    async def test_query_does_not_block_following_action_under_repeated_reports(self) -> None:
        self._report(1, ack=True)
        waiter = gateway._PendingWaiter(_room(2), lambda _dev: True, asyncio.get_running_loop())
        query = asyncio.create_task(self.gateway._async_send_status_query(
            _room(2), self.gateway._connection_generation, waiter=waiter
        ))
        light = self._light()
        await self._advance()
        for _ in range(13):
            await self._advance(0.5)
            self._report(1, ack=True)
            self.assertEqual([], self.connection.sent)
            self.assertFalse(query.done())

        await self._advance(0.51)
        self._assert_result(query, False)
        self._assert_result(light)
        self.assertEqual([(0x0E, 0)], [(packet[5], packet[9]) for packet in self.connection.sent])
        self.assertFalse(waiter.future.done())
        self.assertEqual([], self.gateway._pendings)
        self.assertEqual({}, self.gateway._query_observations)
        self.assertEqual(0, self.stats.ignored_queries)
        self.assertEqual(
            [f"{_SEND_SKIP} (상태 조회, 7010 ms 대기, 조회 간격 대기)"],
            self._records(logging.DEBUG, _SEND_SKIP),
        )

    async def test_command_has_no_query_gap_and_live_reports_drop_queued_queries(self) -> None:
        self._report(1, ack=True)
        light = self._light()
        await self._advance()
        self._assert_result(light)
        intents: tuple[tuple[int, Literal["bootstrap", "refresh"]], ...] = ((2, "bootstrap"), (3, "refresh"))
        for room, intent in intents:
            if intent == "refresh":
                self._report(room, ack=True)
                self._make_stale(room)
            query = self._query(room, intent)
            await self._advance()
            self.assertFalse(query.done())
            self._report(room, ack=True)
            await self._advance(0.02)
            self._assert_result(query, False)
        self.assertEqual(1, len(self.connection.sent))

    async def test_query_ack_inside_each_intent_write_is_counted_at_deadline(self) -> None:
        self._report(2)
        self._make_stale(2)
        self.connection.on_send = lambda packet: self.gateway.controller.feed(
            _frame(packet[6], code=0xDC, command=0x3A)
        )
        bootstrap, refresh = self._query(1), self._query(2, "refresh")
        await self._advance()
        self._assert_result(bootstrap)
        self.assertFalse(refresh.done())
        self.assertFalse(self.gateway.is_device_state_confirmed(_room(1)))
        await self._advance(4.99)
        self.assertEqual(0, self.stats.ignored_queries)
        await self._advance(0.02)
        self._assert_result(refresh)
        self.assertEqual(1, self.stats.ignored_queries)
        await self._advance(5.0)
        self.assertEqual(2, self.stats.ignored_queries)
        self.assertEqual(
            ["난방 1번 방 조회 무시 (누적 1회)", "난방 2번 방 조회 무시 (누적 2회)"],
            self._records(logging.DEBUG, "조회 무시"),
        )

    async def test_query_decision_drops_on_report_competing_query_replacement_or_reconnect(self) -> None:
        def reply(packet: bytes) -> None:
            room = packet[6]
            if room in (1, 2, 5):
                self.gateway.controller.feed(_frame(room, code=0xDC, command=0x3A))
            if room == 1:
                self._report(room)
            elif room == 2:
                self.gateway.controller.feed(_frame(room, command=0x3A, from_wallpad=True))

        self.connection.on_send = reply
        tasks = [self._query(room) for room in range(1, 5)]
        await self._advance()
        await self._advance(5.01)
        await self._advance(1.01)
        for task in tasks:
            self._assert_result(task)
        self.connection.on_send = None
        original = self.gateway._query_observations[4]
        await self._advance(1.01)
        replacement = self._query(4)
        await self._advance()
        self._assert_result(replacement)
        self.assertIsNot(original, self.gateway._query_observations[4])
        await self._advance(5.02)
        self.assertEqual(0, self.stats.ignored_queries)

        self.connection.on_send = reply
        interrupted = self._query(5)
        await self._advance()
        self._assert_result(interrupted)
        self.connection.connected = False
        self.gateway._sync_connection_availability()
        await self._advance(5.1)
        self.assertEqual(0, self.stats.ignored_queries)
        self._assert_no_record("조회 무시")

    async def test_echoed_query_drops_the_ignored_query_decision(self) -> None:
        def echo(packet: bytes) -> None:
            self.gateway.controller.feed(packet)
            self.gateway.controller.feed(_frame(packet[6], code=0xDC, command=0x3A))

        self.connection.on_send = echo
        query = self._query(1)
        await self._advance()
        self._assert_result(query)
        await self._advance(5.02)
        self.assertEqual(0, self.stats.ignored_queries)
        self._assert_no_record("조회 무시")

    async def test_query_decision_waits_for_write_result_and_ignores_late_acks(self) -> None:
        for room, early_ack, fails, report in (
            (1, True, True, True), (2, False, False, False), (3, True, False, True), (4, True, False, False)
        ):
            drain = asyncio.Event()

            async def send(packet: bytes, *, drain=drain, early_ack=early_ack, fails=fails) -> int:
                if early_ack:
                    self.gateway.controller.feed(_frame(packet[6], code=0xDC, command=0x3A))
                await drain.wait()
                if fails:
                    raise OSError("simulated drain failure")
                return len(packet)

            with patch.object(self.connection, "send", send):
                query = self._query(room)
                await self._advance()
                await self._advance(1.02)
                self.assertEqual(0, self.stats.ignored_queries)
                self.gateway.controller.feed(_frame(room, code=0xDC, command=0x3A))
                if report:
                    self._report(room)
                else:
                    await self._advance(4.0)
                    self.assertEqual(0, self.stats.ignored_queries)
                drain.set()
                await self._advance()
                self._assert_result(query, not fails)
                self.assertEqual({}, self.gateway._query_observations)
        self.assertEqual(1, self.stats.ignored_queries)
        self.assertEqual(["난방 4번 방 조회 무시 (누적 1회)"], self._records(logging.DEBUG, "조회 무시"))

    async def _write_bootstrap_query(self, room: int, seconds: float = 0) -> None:
        query = self._query(room)
        await self._advance(seconds)
        self._assert_result(query)

    def _reconnect(self) -> None:
        for connected in (False, True):
            self.connection.connected = connected
            self.gateway._sync_connection_availability()

    def _assert_unanswered_warnings(self, *room_lists: str) -> None:
        self.assertEqual(
            [
                f"난방 상태 보고 없음 ({rooms}). 변환기, 버스, 난방 조절기 모두 원인일 수 있습니다. "
                "이 진단은 연결이나 상태 표시에 영향을 주지 않습니다."
                for rooms in room_lists
            ],
            self._records(logging.WARNING, "난방 상태 보고 없음"),
        )

    def _recovery_logs(self) -> list[str]:
        return self._records(logging.WARNING, "상태 보고를 다시 받았습니다")

    async def test_registry_only_bootstrap_room_warns_at_ten_minutes(self) -> None:
        row = SimpleNamespace(entity_id="climate.test", unique_id="5-0_0-0:test")
        with (
            patch.object(gateway.er, "async_entries_for_config_entry", return_value=[row]),
            patch.object(gateway.restore_state, "async_get", return_value=SimpleNamespace(last_states={})),
        ):
            await self.gateway.async_get_entity_registry()
        self.assertEqual([], self.gateway.get_devices_from_platform(Platform.CLIMATE))
        self.gateway._schedule_bootstrap_queries()
        first_write = self.now
        await self._advance()
        await self._advance(self.gateway.report_wait + 0.01)
        await self._advance(const.SEND_RETRY_GAP + 0.01)
        self.assertEqual([(0, 0x3A), (0, 0x3A)], [(p[6], p[9]) for p in self.connection.sent])

        self.now = first_write + 599.99
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        self.now = first_write + 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("0번 방")
        self.assertEqual(2, len(self.connection.sent))
        self.assertEqual([], self.gateway.get_devices_from_platform(Platform.CLIMATE))

    async def test_queued_skipped_draining_and_failed_queries_do_not_count(self) -> None:
        await self._write_bootstrap_query(1)
        self.now += 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()

        self.connection.idle = False
        skipped = self._query(1)
        await self._advance()
        self.assertFalse(skipped.done())
        self.assertEqual(1, len(self.connection.sent))
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        await self._advance(7.01)
        self._assert_result(skipped, False)
        self.assertEqual(1, len(self.connection.sent))

        self.connection.idle = True
        drain = asyncio.Event()

        async def failed_send(packet: bytes) -> int:
            self.connection.sent.append(packet)
            await drain.wait()
            raise OSError("simulated drain failure")

        with patch.object(self.connection, "send", failed_send):
            failing = self._query(1)
            await self._advance()
            self.assertFalse(failing.done())
            self.assertEqual(2, len(self.connection.sent))
            await self.gateway._async_refresh_stale_thermostats()
            self._assert_unanswered_warnings()
            drain.set()
            await self._advance()
            self._assert_result(failing, False)
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()

        await self._write_bootstrap_query(1)
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방")

    async def test_echo_during_a_slow_first_write_does_not_reset_its_start(self) -> None:
        drain = asyncio.Event()

        async def echoing_send(packet: bytes) -> int:
            self.gateway.controller.feed(packet)
            await drain.wait()
            return len(packet)

        first_write = self.now
        with patch.object(self.connection, "send", echoing_send):
            first = self._query(1)
            await self._advance()
            self.assertFalse(first.done())
            await self._advance(4.0)
            drain.set()
            await self._advance()
            self._assert_result(first)
        await self._write_bootstrap_query(1)
        self.now = first_write + 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방")

    async def test_other_room_report_during_query_drain(self) -> None:
        await self._write_bootstrap_query(2)
        self.gateway._warned_thermostat_rooms.add(2)
        drain = asyncio.Event()

        async def blocked_send(packet: bytes) -> int:
            await drain.wait()
            return len(packet)

        with patch.object(self.connection, "send", blocked_send):
            query = self._query(1)
            await self._advance(1.0)
            self.assertEqual(1, self.gateway._pending_thermostat_query_room)
            self._report(2)
            drain.set()
            await self._advance()
            self._assert_result(query)

        counts = self.gateway._unanswered_thermostat_queries
        self.assertEqual(1, counts[1][1])
        self.assertNotIn(2, counts)
        self.assertNotIn(2, self.gateway._warned_thermostat_rooms)

    async def test_live_report_clears_earlier_query_and_invalidates_draining_write(self) -> None:
        await self._write_bootstrap_query(1)
        drain = asyncio.Event()

        async def blocked_send(packet: bytes) -> int:
            await drain.wait()
            return len(packet)

        with patch.object(self.connection, "send", blocked_send):
            interrupted = self._query(1)
            await self._advance(1.0)
            self.assertFalse(interrupted.done())
            self._report(1)
            drain.set()
            await self._advance()
            self._assert_result(interrupted)

        self._make_stale(1)
        await self.gateway._async_refresh_stale_thermostats()
        self.assertEqual(2, len(self.connection.sent))
        await self._advance(600)
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        self.assertEqual([], self._recovery_logs())

    async def test_reconnect_starts_over_even_if_an_old_query_is_still_draining(self) -> None:
        await self._write_bootstrap_query(1)
        drain = asyncio.Event()

        async def blocked_send(packet: bytes) -> int:
            await drain.wait()
            return len(packet)

        with patch.object(self.connection, "send", blocked_send):
            interrupted = self._query(1)
            await self._advance(600)
            old_write = self.now
            self.assertFalse(interrupted.done())
            await self._advance(2.0)
            self._reconnect()
            drain.set()
            await self._advance()
            self._assert_result(interrupted)

        new_write = self.now
        await self._write_bootstrap_query(1)
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        self.now = old_write + 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        await self._write_bootstrap_query(1)
        self.now = new_write + 599.99
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        self.now = new_write + 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방")

    async def test_unanswered_sweep_skips_no_queries_deselected_heating_and_disconnected_link(self) -> None:
        self.now += 1200
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        self.assertEqual([], self.connection.sent)

        await self._write_bootstrap_query(1)
        await self._write_bootstrap_query(1, 1.0)
        self.now += 600
        with patch.object(self.gateway, "_connected_devices", frozenset({"light"})):
            await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        with patch.object(self.connection, "connected", False):
            await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings()
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방")

    async def test_unanswered_sweep_names_only_new_rooms_even_across_reconnect(self) -> None:
        first_write = self.now
        for room, seconds in ((1, 0.0), (1, 1.0), (2, 1.0), (2, 1.0)):
            await self._write_bootstrap_query(room, seconds)

        self.now = first_write + 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방")
        self.now += 2
        await self.gateway._async_refresh_stale_thermostats()
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방", "2번 방")

        self._reconnect()
        for room, seconds in ((1, 0.0), (1, 1.0), (2, 1.0), (2, 1.0)):
            await self._write_bootstrap_query(room, seconds)
        self.now += 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방", "2번 방")
        self._report(2)
        await self._advance()
        self.assertEqual(["난방 2번 방 상태 보고를 다시 받았습니다"], self._recovery_logs())

    async def test_rooms_warn_together_recover_separately_and_warn_on_the_next_outage(self) -> None:
        for room, seconds in ((2, 0.0), (1, 1.0), (2, 1.0), (1, 1.0)):
            await self._write_bootstrap_query(room, seconds)
        self.now += 600
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방, 2번 방")

        with patch.object(self.gateway, "_restore_mode", True):
            self._report(1)
        self.assertFalse(self.gateway.is_device_state_confirmed(_room(1)))
        self._report(3)
        await self._advance()
        self.assertEqual([], self._recovery_logs())
        self.gateway.controller.feed(_frame(2) + _frame(1))
        self._report(1)
        await self._advance()
        recovered = ["난방 2번 방 상태 보고를 다시 받았습니다", "난방 1번 방 상태 보고를 다시 받았습니다"]
        self.assertEqual(recovered, self._recovery_logs())

        self._make_stale(1)
        await self.gateway._async_refresh_stale_thermostats()
        await self._advance(1.0)
        await self.gateway._async_refresh_stale_thermostats()
        self.now += 599
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방, 2번 방", "1번 방")
        self._report(1)
        await self._advance()
        self.assertEqual([*recovered, recovered[-1]], self._recovery_logs())

    async def test_stale_sweep_and_after_command_writes_count_without_changing_climate_or_packets(self) -> None:
        key = _room(1)

        def climate_state() -> tuple[HVACMode | None, float | None, float | None, bool, bool]:
            dev = self.gateway.registry.get(key)
            assert dev is not None
            climate = KocomClimate(self.gateway, dev)
            return (
                climate.hvac_mode, climate.native_current_temperature, climate.native_target_temperature,
                climate.available, climate.extra_state_attributes["physical_state_confirmed"],
            )

        self._report(1)
        self._make_stale(1)
        self.connection.on_send = None
        query_packet, _, _ = self.gateway.controller.generate_command(key, "status_query")
        command_packet, _, _ = self.gateway.controller.generate_command(key, "set_temperature", target_temp=27)
        first_write = self.now
        await self.gateway._async_refresh_stale_thermostats()
        command = asyncio.create_task(self.gateway.async_send_action(key, "set_temperature", target_temp=27))
        await self._advance(1.0)
        self.assertEqual([query_packet, command_packet], self.connection.sent)
        self.gateway.controller.feed(_frame(1, 27, code=0xDC))
        await self._advance(self.gateway.report_wait + 0.01)
        self._assert_result(command, False)
        self.assertEqual([query_packet, command_packet, query_packet], self.connection.sent)
        self.assertEqual(1, self.stats.missing_command_reports)

        self.now = first_write + 600
        warning_counts_at_write: list[int] = []
        self.connection.on_send = lambda _packet: warning_counts_at_write.append(
            len(self._records(logging.WARNING, "난방 상태 보고 없음"))
        )
        with patch.object(gateway, "async_dispatcher_send") as dispatch:
            await self.gateway._async_refresh_stale_thermostats()
            dispatch.assert_not_called()
        self._assert_unanswered_warnings("1번 방")
        self.assertEqual([1], warning_counts_at_write)
        self.assertEqual((HVACMode.HEAT, 24.0, 25.0, True, True), climate_state())
        self._report(1, 27)
        await self._advance()
        self.assertEqual(["난방 1번 방 상태 보고를 다시 받았습니다"], self._recovery_logs())
        self.assertEqual((HVACMode.HEAT, 24.0, 27.0, True, True), climate_state())
        self.assertEqual([query_packet, command_packet, query_packet, query_packet], self.connection.sent)

    async def test_unanswered_check_error_does_not_stop_the_stale_sweep(self) -> None:
        self._report(1)
        self._make_stale(1)
        with patch.object(self.gateway, "_warn_overdue_thermostat_rooms", side_effect=RuntimeError("check failed")):
            await self.gateway._async_refresh_stale_thermostats()
        self.assertEqual([(1, 0x3A)], [(p[6], p[9]) for p in self.connection.sent])
        self.assertEqual(
            ["난방 상태 보고 진단 중 오류가 발생했습니다"],
            self._records(logging.ERROR, "난방 상태 보고 진단"),
        )

        record = next(r for r in self.logs.records if "난방 상태 보고 진단" in r.getMessage())
        assert record.exc_info is not None
        self.assertIsInstance(record.exc_info[1], RuntimeError)

    async def test_diagnostic_accounting_errors_do_not_escape_send_or_receive(self) -> None:
        with patch.object(self.gateway, "_unanswered_thermostat_queries") as counts:
            counts.get.side_effect = RuntimeError("count failed")
            counts.pop.side_effect = RuntimeError("reset failed")
            await self._write_bootstrap_query(1)
            self.gateway.controller.feed(_frame(1, hot_temp=37))
            counts.get.assert_called_once()
            counts.pop.assert_called_once_with(1, None)
        self.assertEqual(1, len(self.connection.sent))
        self.assertTrue(self.gateway.is_device_state_confirmed(_room(1)))
        self.assertIsNotNone(self.gateway.registry.get(DeviceKey(DeviceType.THERMOSTAT, 1, 0, SubType.HOTTEMP)))
        self._assert_no_record("수신 패킷을 처리하지 못했습니다")

    async def test_slow_failing_recovery_log_does_not_delay_command_confirmation(self) -> None:
        await self._write_bootstrap_query(1)
        await self._write_bootstrap_query(1, 1.0)
        await self._advance(600)
        await self.gateway._async_refresh_stale_thermostats()
        self._assert_unanswered_warnings("1번 방")

        self.connection.on_send = None
        command = asyncio.create_task(self.gateway.async_send_action(_room(1), "set_temperature", target_temp=27))
        await self._advance()
        self.gateway.controller.feed(_frame(1, 27, code=0xDC))
        await self._advance(self.gateway.report_wait - 0.01)
        self.assertFalse(command.done())

        hot_temp_key = DeviceKey(DeviceType.THERMOSTAT, 1, 0, SubType.HOTTEMP)
        self.assertIsNone(self.gateway.registry.get(hot_temp_key))
        hot_temp_known_at_log: list[bool] = []

        def fail_to_log(*_args: object) -> None:
            hot_temp_known_at_log.append(self.gateway.registry.get(hot_temp_key) is not None)
            self.now += 1.0
            raise RuntimeError("recovery log failed")

        with (
            patch.object(const.LOGGER, "warning", side_effect=fail_to_log) as log,
            patch.object(asyncio.get_running_loop(), "call_exception_handler") as loop_error,
        ):
            self.gateway.controller.feed(_frame(1, 27, hot_temp=37))
            await self._advance()
        log.assert_called_once_with("난방 %d번 방 상태 보고를 다시 받았습니다", 1)
        self.assertEqual([True], hot_temp_known_at_log)
        loop_error.assert_not_called()
        self._assert_result(command)
        self.assertEqual([0x3A, 0x3A, 0], [p[9] for p in self.connection.sent])
        self._assert_no_record("수신 패킷을 처리하지 못했습니다")
        self._report(1, 27)
        await self._advance()
        self.assertEqual([], self._recovery_logs())

    async def test_pending_windows_expire_independently_without_a_queued_write(self) -> None:
        self._report(1, ack=True)
        self._report(1, 31)
        await self._advance(0.4)
        self._report(1, 28)
        await self._advance(0.21)
        self.assertEqual(1, self.stats.missing_acks)
        await self._advance(0.4)
        self.assertEqual(2, self.stats.missing_acks)
        self.assertEqual(
            ["난방 1번 방 월패드 확인 없음 (누적 1회)", "난방 1번 방 월패드 확인 없음 (누적 2회)"],
            self._records(logging.WARNING, "월패드 확인 없음"),
        )

    async def test_slow_state_listener_does_not_make_a_timely_answer_late(self) -> None:
        self._report(1, ack=True)
        chunks = [
            _frame(1, 31) + _frame(1, 31, code=0xDC, from_wallpad=True) + _frame(2, 28),
            _frame(2, 28, code=0xDC, from_wallpad=True),
            _frame(1, 28),
        ]

        async def recv(size: int, wait: float) -> bytes:
            # Due timers run before the reader gets the next chunk.
            for _ in range(3):
                await asyncio.sleep(0)
            return chunks.pop(0) if chunks else b""

        def slow_listener(*_: object) -> None:
            if len(chunks) == 2 and self.gateway.registry.get(_room(2)) is None:
                self.now += 1.9

        with (
            patch.object(self.connection, "recv", recv),
            patch.object(gateway, "async_dispatcher_send", side_effect=slow_listener),
        ):
            reader = asyncio.create_task(self.gateway._read_loop())
            await self._advance()
            await self._advance()
            answered = len(chunks), self.stats.missing_acks
            await self._advance(0.61)
            reader.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await reader
        self.assertGreater(self.now, 101.9)
        self.assertEqual((0, 0), answered)
        # Only the last report, which nobody answered, is missing its acknowledgement.
        self.assertEqual(1, self.stats.missing_acks)

    async def test_superseded_or_unchanged_reports_do_not_arm_revert_watches(self) -> None:
        for room in range(1, 5):
            self._report(room, ack=True)
            self._report(room, 31 if room != 4 else 25)
        await self._advance(0.2)
        self._report(1, 28, ack=True)
        self.gateway.controller.feed(_frame(2, 28, from_wallpad=True))
        self.gateway.controller.feed(_frame(3, 28, code=0xDC))
        await self._advance(0.42)
        self.assertEqual(4, self.stats.missing_acks)
        for room in range(1, 5):
            self._report(room, ack=True)
        self.assertEqual(0, self.stats.possible_reverts)

    async def test_late_ack_command_and_other_setting_end_revert_watches(self) -> None:
        for room in range(1, 5):
            self._report(room, ack=True)
            self._report(room, 31)
        await self._advance(0.61)
        self._ack(1, 31)
        self.gateway.controller.feed(_frame(2, 28, from_wallpad=True))
        self._report(3, 28, ack=True)
        for room in range(1, 4):
            self._report(room, ack=True)
        await self._advance(4.01)
        self._report(4, ack=True)
        self.assertEqual(4, self.stats.missing_acks)
        self.assertEqual(0, self.stats.possible_reverts)

    async def test_integration_write_at_hold_expiry_ends_the_revert_watch(self) -> None:
        self._report(1, ack=True)
        self._report(1, 31)
        self.connection.on_send = None
        task = asyncio.create_task(self.gateway.async_send_action(
            _room(1), "set_hvac", hvac_mode=HVACMode.HEAT
        ))
        await self._advance()
        await self._advance(0.61)
        self.assertEqual(1, self.stats.missing_acks)
        self.assertEqual([31], [packet[12] for packet in self.connection.sent])
        self._report(1, ack=True)
        await self._advance()
        self._assert_result(task)
        self.assertEqual(0, self.stats.possible_reverts)

    async def test_wallpad_ack_label_uses_existing_away_exit_restore_and_cancellation(self) -> None:
        labels: list[str] = []

        def reply(packet: bytes) -> None:
            room, target = packet[6], packet[12]
            if target == 10:
                self.gateway.controller.feed(_frame(room, 11, code=0xDC))
                self._report(room, 10, ack=True)
                state = self.gateway.registry.get(_room(room))
                assert state is not None
                labels.append(state._change_label["source"])
                if room == 2:
                    self._report(room, 24, ack=True)
            else:
                self._report(room, target, ack=True)

        self.connection.on_send = reply
        for room in (1, 2):
            self._report(room, 22, ack=True)
            self._report(room, 10, ack=True, away=True)
            command = asyncio.create_task(self.gateway.async_send_action(
                _room(room), "set_temperature", target_temp=10
            ))
            await self._advance()
            self._assert_result(command)
        self.assertEqual(["wallpad", "wallpad"], labels)
        self.assertEqual([(1, 10), (1, 22), (2, 10)], [(p[6], p[12]) for p in self.connection.sent])
        self.assertEqual(22, self.gateway.controller.home_target(1))
