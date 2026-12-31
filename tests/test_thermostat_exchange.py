"""Offline checks for query answer holds and completed thermostat exchanges."""

from __future__ import annotations

import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

from test_control_path_safety import _FakeConnection, carry_rooms
from test_thermostat_bus import _LIGHT, _frame, _room

# isort: split
from homeassistant.components.climate.const import PRESET_AWAY
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from custom_components.kocom_wallpad import const, controller, gateway
from custom_components.kocom_wallpad.models import DeviceState


class ThermostatExchangeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.now = 100.0
        loop = asyncio.get_running_loop()
        self.enterContext(patch.object(loop, "time", lambda: self.now))
        self.enterContext(patch.object(loop, "slow_callback_duration", float("inf")))
        self.enterContext(patch.object(controller, "time", SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch.object(gateway, "AsyncConnection", _FakeConnection))
        self._start_gateway()
        self.logs = self.enterContext(self.assertLogs(const.LOGGER, level="DEBUG"))

    def _start_gateway(self, **data: object) -> None:
        self.gateway = gateway.KocomGateway(
            create_autospec(HomeAssistant, instance=True),
            create_autospec(ConfigEntry, instance=True, data=data),
            "test", 1,
        )
        carry_rooms(self.gateway)
        connection = self.gateway.conn
        assert isinstance(connection, _FakeConnection)
        self.connection = connection
        self.connection.on_send = self._confirm_light
        self.gateway._sync_connection_availability()
        self.gateway._task_sender = asyncio.create_task(self.gateway._sender_loop())
        self.stats = self.gateway.thermostat_bus_stats

    async def asyncTearDown(self) -> None:
        if not self.gateway._stopping:
            await self.gateway.async_stop()

    async def _advance(self, seconds: float = 0) -> None:
        self.now += seconds
        for _ in range(12):
            await asyncio.sleep(0)

    def _feed(self, *packets: bytes) -> None:
        self.gateway.controller.feed(b"".join(packets))

    def _confirm_light(self, packet: bytes) -> None:
        if packet[5] == 0x0E and packet[9] == 0:
            self.gateway.on_device_state(DeviceState(_LIGHT, Platform.LIGHT, {}, True))

    def _query_ack(self, room: int, code: int = 0xDC) -> bytes:
        return _frame(room, code=code, command=0x3A)

    def _wallpad_ack(self, room: int, target: int = 25, *, away: bool = False) -> bytes:
        return _frame(room, target, code=0xDC, from_wallpad=True, away=away)

    def _query(self, room: int) -> asyncio.Task[bool]:
        return asyncio.create_task(self.gateway._async_send_status_query(
            _room(room), self.gateway._connection_generation
        ))

    def _light(self) -> asyncio.Task[bool]:
        return asyncio.create_task(self.gateway.async_send_action(_LIGHT, "turn_on"))

    def _command(self, room: int, target: int = 31) -> asyncio.Task[bool]:
        return asyncio.create_task(self.gateway.async_send_action(
            _room(room), "set_temperature", target_temp=target
        ))

    def _command_exchange(self, room: int, target: int = 31) -> None:
        self._feed(_frame(room, target, code=0xDC), _frame(room, target), self._wallpad_ack(room, target))

    def _assert_result(self, task: asyncio.Task[bool], expected: bool = True) -> None:
        self.assertTrue(task.done())
        self.assertIs(task.result(), expected)

    def _messages(self, level: int, phrase: str) -> list[str]:
        return [
            record.getMessage() for record in self.logs.records
            if record.levelno == level and phrase in record.getMessage()
        ]

    async def _activate(self) -> None:
        self._feed(self._wallpad_ack(0xFE))
        await self._advance(1.01)

    def test_invalid_stored_waits_fall_back_to_effective_defaults(self) -> None:
        ack, report = const.CONF_ACK_WAIT, const.CONF_REPORT_WAIT
        for data, waits in (
            ({}, (1.0, 5.0)),
            (None, (1.0, 5.0)),
            ([1.0, 8.0], (1.0, 5.0)),
            ({ack: "abc", report: 8}, (1.0, 8.0)),
            ({ack: 2, report: float("nan")}, (2.0, 5.0)),
            ({ack: float("inf"), report: 10.5}, (1.0, 5.0)),
            ({ack: True, report: False}, (1.0, 5.0)),
            ({ack: 3.0, report: 2.0}, (1.0, 5.0)),
            ({ack: 0.5, report: 2}, (0.5, 2.0)),
            ({ack: 3, report: 10}, (3.0, 10.0)),
        ):
            with self.subTest(data=data):
                instance = gateway.KocomGateway(
                    self.gateway.hass, create_autospec(ConfigEntry, instance=True, data=data), "test", 1
                )
                self.assertEqual(waits, (instance.ack_wait, instance.report_wait))

    async def test_acknowledged_query_waits_for_its_report_then_obeys_query_gap(self) -> None:
        await self._activate()
        first = self._query(0)
        await self._advance()
        self._assert_result(first)
        self.connection.idle = False
        second = self._query(1)
        await self._advance()
        await self._advance(0.15)
        self._feed(self._query_ack(0))
        self.connection.idle = True
        await self._advance(0.21)
        self.assertEqual([0], [packet[6] for packet in self.connection.sent])
        self._feed(_frame(0), self._wallpad_ack(0))
        await self._advance(0.99)
        self.assertFalse(second.done())
        await self._advance(0.02)
        self._assert_result(second)
        self.assertEqual([0, 1], [packet[6] for packet in self.connection.sent])

    async def test_echo_and_ack_inside_query_write_hold_light_until_room_report(self) -> None:
        await self._activate()

        def reply(packet: bytes) -> None:
            if packet[9] == 0x3A:
                self._feed(packet, self._query_ack(packet[6]))
            else:
                self._confirm_light(packet)

        self.connection.on_send = reply
        query, light = self._query(0), self._light()
        await self._advance()
        self._assert_result(query)
        self.assertFalse(light.done())
        self._feed(_frame(2), self._wallpad_ack(2))
        await self._advance(0.02)
        self.assertFalse(light.done())
        self._feed(_frame(0), self._wallpad_ack(0))
        await self._advance(0.02)
        self._assert_result(light)
        self.assertEqual([0x36, 0x0E], [packet[5] for packet in self.connection.sent])

    async def test_answer_hold_expires_from_query_write_without_a_report(self) -> None:
        await self._activate()
        query = self._query(0)
        await self._advance()
        self._assert_result(query)
        await self._advance(0.15)
        self._feed(self._query_ack(0))
        light = self._light()
        await self._advance()
        await self._advance(0.3)
        self._feed(self._query_ack(0))
        await self._advance(4.54)
        self.assertFalse(light.done())
        await self._advance(0.02)
        self._assert_result(light)

    async def test_only_an_owned_query_ack_can_start_a_hold(self) -> None:
        cases = ("before activation", "wrong command", "wrong room", "wrong nibble", "expired", "already reported")
        for room, case in enumerate(cases):
            with self.subTest(case=case):
                if room > 0:
                    await self._activate()
                query = self._query(room)
                await self._advance()
                self._assert_result(query)
                if case == "wrong command":
                    self._feed(_frame(room, code=0xDC))
                elif case == "wrong room":
                    self._feed(self._query_ack(9))
                elif case == "wrong nibble":
                    self._feed(self._query_ack(room, 0xDD))
                elif case == "expired":
                    await self._advance(1.01)
                    self._feed(self._query_ack(room))
                elif case == "already reported":
                    self._feed(_frame(room), self._wallpad_ack(room), self._query_ack(room))
                else:
                    self._feed(self._query_ack(room))
                light = self._light()
                await self._advance()
                if case == "before activation":
                    await self._advance(1.01)
                    self.assertFalse(light.done())
                    self._feed(_frame(room))
                    await self._advance(0.02)
                elif case.startswith("wrong"):
                    self.assertFalse(light.done())
                    await self._advance(1.01)
                self._assert_result(light)

    async def test_command_admission_outlasts_a_query_hold_but_can_expire_waiting_for_wallpad(self) -> None:
        for room, wallpad_holds in enumerate((False, True)):
            with self.subTest(wallpad_holds=wallpad_holds):
                await self._activate()
                query = self._query(room)
                await self._advance()
                self._assert_result(query)
                self.connection.idle = False
                light = self._light()
                await self._advance()
                await self._advance(0.5)
                self._feed(self._query_ack(room))
                self.connection.idle = True
                if wallpad_holds:
                    self._feed(_frame(room))
                    for _ in range(13):
                        await self._advance(0.4)
                        self._feed(_frame(room))
                    await self._advance(0.31)
                    self._assert_result(light, False)
                    self.assertIn("월패드 확인 대기", self._messages(logging.DEBUG, "송신 대기 시간 초과")[-1])
                else:
                    await self._advance(4.49)
                    self.assertFalse(light.done())
                    await self._advance(0.02)
                    self._assert_result(light)
        self.assertEqual([0x36, 0x0E, 0x36], [packet[5] for packet in self.connection.sent])

    async def test_late_report_before_report_deadline_does_not_count_as_ignored(self) -> None:
        self._feed(_frame(1, 22), self._wallpad_ack(1, 22))
        self.gateway._primary_report_times[_room(1).key] -= const.THERMOSTAT_STALE_AFTER + 1.0
        await self._activate()
        query = asyncio.create_task(self.gateway._async_send_status_query(
            _room(1), self.gateway._connection_generation, intent="refresh"
        ))
        await self._advance()
        self._assert_result(query)
        await self._advance(0.171)
        self._feed(self._query_ack(1))
        self.assertEqual(0, self.stats.ignored_queries)
        await self._advance(2.917)
        self._feed(_frame(1), self._wallpad_ack(1))
        self.assertEqual((0, 1), (self.stats.ignored_queries, self.stats.late_query_reports))
        self.assertEqual(
            ["난방 1번 방 조회 응답 지연 (3088 ms)"],
            self._messages(logging.DEBUG, "난방 1번 방 조회"),
        )
        await self._advance(1.0)
        self.assertEqual({}, self.gateway._query_observations)

    async def test_late_report_during_drain_counts_only_after_successful_write(self) -> None:
        await self._activate()
        for room, fails in enumerate((True, False)):
            with self.subTest(fails=fails):
                drain = asyncio.Event()

                async def send(packet: bytes, *, drain=drain, fails=fails) -> int:
                    self._feed(self._query_ack(packet[6]))
                    await drain.wait()
                    if fails:
                        raise OSError("simulated drain failure")
                    return len(packet)

                with patch.object(self.connection, "send", send):
                    query = self._query(room)
                    await self._advance()
                    await self._advance(1.36)
                    self._feed(_frame(room), self._wallpad_ack(room))
                    self.assertEqual((0, 0), (self.stats.ignored_queries, self.stats.late_query_reports))
                    drain.set()
                    await self._advance(0.14)
                    self._assert_result(query, not fails)
                await self._advance(1.01)
        self.assertEqual((0, 1), (self.stats.ignored_queries, self.stats.late_query_reports))
        self.assertEqual(["난방 1번 방 조회 응답 지연 (1360 ms)"], self._messages(logging.DEBUG, "조회 응답 지연"))

    async def test_late_query_attribution_ends_on_competing_traffic_or_expiry(self) -> None:
        await self._activate()
        cases = (
            _frame(0, command=0x3A, from_wallpad=True),
            _frame(1, 31, from_wallpad=True),
            _frame(2, 31, code=0xDC),
            None,
        )
        for room, competing in enumerate(cases):
            with self.subTest(room=room):
                query = self._query(room)
                await self._advance()
                self._assert_result(query)
                self._feed(self._query_ack(room))
                await self._advance(1.01)
                self.assertEqual(0, self.stats.ignored_queries)
                if competing is None:
                    await self._advance(4.0)
                    self.assertEqual(1, self.stats.ignored_queries)
                else:
                    self._feed(competing)
                    await self._advance(0.35)
                self._feed(_frame(room), self._wallpad_ack(room))
                self.assertEqual(0, self.stats.late_query_reports)
                await self._advance(1.01)
        self.assertEqual([], self._messages(logging.DEBUG, "조회 응답 지연"))

    async def test_bootstrap_acknowledged_room_waits_for_a_periodic_query(self) -> None:
        await self._activate()
        bootstrap = asyncio.create_task(self.gateway._async_bootstrap_queries(
            [_room(0)], self.gateway._connection_generation
        ))
        await self._advance()
        self._feed(self._query_ack(0))
        await self._advance(5.01)
        self.assertEqual(1, self.stats.ignored_queries)
        await self._advance(0.16)
        await self._advance(0.16)
        await self._advance(gateway.BOOTSTRAP_REQUERY_INTERVAL - 0.01)
        self.assertFalse(bootstrap.done())
        self.assertEqual([(0xBC, 0x3A)], [(packet[3], packet[9]) for packet in self.connection.sent])
        await self._advance(0.02)
        self.assertEqual([(0xBC, 0x3A)] * 2, [(packet[3], packet[9]) for packet in self.connection.sent])
        await self._advance(0.19)
        self._feed(_frame(0), self._wallpad_ack(0))
        await self._advance()
        self.assertTrue(bootstrap.done())
        await bootstrap
        self.assertEqual((1, 0), (self.stats.ignored_queries, self.stats.late_query_reports))

    async def test_answered_command_waits_for_a_slow_report_with_decoded_settings_and_context(self) -> None:
        self._feed(_frame(1, 22), self._wallpad_ack(1, 22))
        context = object()
        command = asyncio.create_task(self.gateway.async_send_action(
            _room(1), "set_temperature", context=context, target_temp=25
        ))
        await self._advance()
        await self._advance(0.274)
        self._feed(_frame(1, 25, code=0xDC))
        await self._advance(0.5)
        self._feed(self.connection.sent[0])
        await self._advance(2.324)
        self.assertFalse(command.done())
        self.assertEqual(1, len(self.connection.sent))
        self._feed(_frame(1, 25, mode=0x10), _frame(1, 25, code=0xDC, from_wallpad=True, mode=0x10))
        await self._advance()
        self._assert_result(command)
        state = self.gateway.registry.get(_room(1))
        assert state is not None
        self.assertEqual("integration", state._change_label["source"])
        self.assertIs(context, state._change_label["context"])
        self.assertEqual(1, self.stats.late_command_reports)
        self.assertEqual(
            ["난방 1번 방 명령 응답 지연 (3098 ms)"], self._messages(logging.DEBUG, "명령 응답 지연")
        )
        self.assertEqual([], self._messages(logging.WARNING, "명령 보고 없음"))
        self.assertEqual(
            ["명령 'set_temperature' 송신 전 유휴 상태를 최대 6.0초 기다립니다"],
            self._messages(logging.DEBUG, "송신 전 유휴 상태"),
        )
        self.assertEqual(set(), self.gateway._after_command_queries)
        self.assertEqual(1, len(self.connection.sent))

    async def test_acknowledged_commands_without_reports_queue_one_read_for_a_confirmed_room(self) -> None:
        self._feed(_frame(0))
        first, second = self._command(0, 31), self._command(0, 30)
        await self._advance()
        started_at = self.now
        await self._advance(0.274)
        self._feed(_frame(0, 31, code=0xDC))
        await self._advance(4.716)
        self.assertFalse(first.done())
        self.now = started_at + 5.0
        await self._advance()
        self._assert_result(first, False)
        self.assertEqual(1, self.gateway._tx_queue.qsize())
        self._feed(_frame(0, 30, code=0xDC))
        await self._advance(5.01)
        self._assert_result(second, False)
        self.assertTrue(self.gateway.is_device_state_confirmed(_room(0)))
        self.assertEqual([(0xBC, 0, 0), (0xBC, 0, 0), (0xBC, 0, 0x3A)], [
            (packet[3], packet[6], packet[9]) for packet in self.connection.sent
        ])
        self.assertEqual(2, self.stats.missing_command_reports)
        self.assertEqual(2, len(self._messages(logging.WARNING, "명령 보고 없음")))

    async def test_report_wait_uses_saved_entry_value(self) -> None:
        for report_wait, elapsed, succeeds in ((3.0, 3.098, False), (8.0, 7.0, True)):
            with self.subTest(report_wait=report_wait):
                await self.gateway.async_stop()
                self._start_gateway(**{const.CONF_REPORT_WAIT: report_wait})
                self._feed(_frame(1, 22))
                command = self._command(1, 25)
                await self._advance()
                await self._advance(0.274)
                self._feed(_frame(1, 25, code=0xDC))
                await self._advance(elapsed - 0.274)
                self.assertIs(command.done(), not succeeds)
                self._feed(_frame(1, 25))
                await self._advance()
                self._assert_result(command, succeeds)
                self.assertEqual(0 if succeeds else 1, self.stats.missing_command_reports)
                self.assertEqual(1 if succeeds else 0, self.stats.late_command_reports)
                self.assertIn(
                    f"명령 'set_temperature' 송신 전 유휴 상태를 최대 {1.0 + report_wait:.1f}초 기다립니다",
                    self._messages(logging.DEBUG, "송신 전 유휴 상태"),
                )

    async def test_configured_ack_wait_bounds_bus_hold_and_retransmission(self) -> None:
        await self.gateway.async_stop()
        self._start_gateway(**{const.CONF_ACK_WAIT: 2.0})
        query = self._query(0)
        await self._advance()
        self._assert_result(query)
        light = self._light()
        await self._advance()
        await self._advance(1.99)
        self.assertFalse(light.done())
        await self._advance(0.02)
        self._assert_result(light)
        self.assertEqual(
            ["명령 'turn_on' 송신 전 유휴 상태를 최대 6.0초 기다립니다"],
            self._messages(logging.DEBUG, "송신 전 유휴 상태"),
        )

        command = self._command(1)
        await self._advance()
        await self._advance(1.99)
        self.assertEqual([], self._messages(logging.WARNING, "응답을 확인하지 못했습니다"))
        await self._advance(0.02)
        self.assertEqual(1, len(self._messages(logging.WARNING, "응답을 확인하지 못했습니다")))
        await self._advance(gateway.SEND_RETRY_GAP + 0.01)
        self.assertEqual([0xBC, 0xBD], [packet[3] for packet in self.connection.sent[2:]])
        self._feed(_frame(1, 31, code=0xDD), _frame(1, 31))
        await self._advance()
        self._assert_result(command)

    async def test_configured_ack_wait_accepts_query_ack_after_one_second(self) -> None:
        await self.gateway.async_stop()
        self._start_gateway(**{const.CONF_ACK_WAIT: 2.0})
        query = self._query(0)
        await self._advance()
        self._assert_result(query)
        await self._advance(1.5)
        self._feed(self._query_ack(0))
        light = self._light()
        await self._advance()
        await self._advance(0.51)
        self.assertFalse(light.done())
        await self._advance(2.99)
        self._assert_result(light)
        self.assertEqual(1, self.stats.ignored_queries)

    async def test_away_exit_with_late_owned_ack_keeps_context_and_home_target(self) -> None:
        for ack_wait in (1.0, 3.0):
            with self.subTest(ack_wait=ack_wait):
                await self.gateway.async_stop()
                self._start_gateway(**{const.CONF_ACK_WAIT: ack_wait})
                self._feed(_frame(1, 22), _frame(1, 15, away=True))
                self.assertEqual(22.0, self.gateway.controller.home_target(1))
                context = object()
                command = asyncio.create_task(self.gateway.async_send_action(
                    _room(1), "set_temperature", context=context, target_temp=25
                ))
                await self._advance()
                written_at = self.now
                if ack_wait == 1.0:
                    self.connection.idle = False
                    await self._advance(1.01)
                    await self._advance(gateway.SEND_RETRY_GAP + 0.01)
                    self.assertEqual(2, len(self._messages(logging.DEBUG, "송신 전 유휴 상태")))
                    self.assertEqual(1, len(self.connection.sent))
                self.now = written_at + 2.5
                self._feed(_frame(1, 25, code=0xDC))
                await self._advance()
                self.assertFalse(command.done())
                self.now = written_at + 3.1
                self._feed(_frame(1, 25))
                await self._advance()
                self._assert_result(command)
                state = self.gateway.registry.get(_room(1))
                assert state is not None
                self.assertEqual("integration", state._change_label["source"])
                self.assertIs(context, state._change_label["context"])
                self.assertEqual(25.0, self.gateway.controller.home_target(1))
                self.assertEqual({}, self.gateway.controller._pending_restores)
                self.assertEqual(1, len(self.connection.sent))

    async def test_unanswered_command_increments_sequence_and_rejects_wrong_or_late_acks(self) -> None:
        command = self._command(0)
        await self._advance()
        self._feed(_frame(0, 31, code=0xDD), _frame(0, 29, code=0xDC))
        for attempt in (1, 2):
            await self._advance(0.99)
            self.assertEqual(attempt, len(self.connection.sent))
            await self._advance(0.02)
            self.assertEqual(attempt, len(self.connection.sent))
            await self._advance(gateway.SEND_RETRY_GAP + 0.01)
        self.now += 1.05
        self._feed(_frame(0, 31, code=0xDE))
        await self._advance()
        self._assert_result(command, False)
        self.assertEqual(0, self.stats.missing_command_reports)
        self.assertEqual(1, len(self._messages(logging.ERROR, "3회 시도 후 실패")))
        self.assertEqual([0xBC, 0xBD, 0xBE], [packet[3] for packet in self.connection.sent])
        for packet in self.connection.sent:
            self.assertEqual(self.connection.sent[0][4:18], packet[4:18])
            self.assertEqual(sum(packet[2:18]) % 256, packet[18])

    def _assert_sequenced(self, sequences: list[int]) -> None:
        self.assertEqual(sequences, [packet[3] for packet in self.connection.sent])
        for packet in self.connection.sent:
            self.assertEqual(sum(packet[2:18]) % 256, packet[18])

    async def test_unconfirmed_light_command_increments_sequence_on_identical_bodies(self) -> None:
        def reply(packet: bytes) -> None:
            if len(self.connection.sent) == 3:
                self._confirm_light(packet)

        self.connection.on_send = reply
        light = self._light()
        await self._advance()
        for _ in range(2):
            await self._advance(1.01)
            await self._advance(gateway.SEND_RETRY_GAP + 0.01)
        self._assert_result(light)
        self._assert_sequenced([0xBC, 0xBD, 0xBE])
        for packet in self.connection.sent:
            self.assertEqual(self.connection.sent[0][:3], packet[:3])
            self.assertEqual(self.connection.sent[0][4:18], packet[4:18])
            self.assertEqual(self.connection.sent[0][19:], packet[19:])

    async def test_regenerated_body_restarts_the_sequence(self) -> None:
        original = self.gateway.controller.generate_command
        calls: list[bytes] = []

        def generate(key, action, **kwargs):
            packet, predicate, timeout = original(key, action, **kwargs)
            calls.append(packet)
            if len(calls) > 1:
                changed = bytearray(packet)
                changed[17] ^= 0x01
                packet = bytes(changed)
            return packet, predicate, timeout

        def reply(packet: bytes) -> None:
            if len(self.connection.sent) == 3:
                self._confirm_light(packet)

        self.connection.on_send = reply
        with patch.object(self.gateway.controller, "generate_command", generate):
            light = self._light()
            await self._advance()
            for _ in range(2):
                await self._advance(1.01)
                await self._advance(gateway.SEND_RETRY_GAP + 0.01)
        self._assert_result(light)
        self._assert_sequenced([0xBC, 0xBC, 0xBD])
        first, second, third = self.connection.sent
        self.assertNotEqual(first[4:18], second[4:18])
        self.assertEqual(second[4:18], third[4:18])

    async def test_failed_thermostat_write_is_retried_with_the_next_sequence_after_the_gap(self) -> None:
        self._feed(_frame(0), self._wallpad_ack(0))

        async def send(packet: bytes) -> int:
            self.connection.sent.append(packet)
            if len(self.connection.sent) == 1:
                raise OSError("simulated write failure")
            self._feed(
                _frame(0, 31, code=0xD0 | packet[3] & 0x0F), _frame(0, 31), self._wallpad_ack(0, 31)
            )
            return len(packet)

        with patch.object(self.connection, "send", send):
            command = self._command(0)
            await self._advance()
            self.assertEqual(1, len(self.connection.sent))
            self.assertNotIn(0, self.gateway._thermostat_writes)
            await self._advance(gateway.SEND_RETRY_GAP + 0.01)
            self._assert_result(command)
        self._assert_sequenced([0xBC, 0xBD])
        self.assertEqual(self.connection.sent[0][4:18], self.connection.sent[1][4:18])

    async def test_echo_of_a_retransmission_keeps_the_command_watch(self) -> None:
        self._feed(_frame(0), self._wallpad_ack(0))
        self.connection.on_send = None
        command = self._command(0)
        await self._advance()
        await self._advance(1.01)
        await self._advance(gateway.SEND_RETRY_GAP + 0.01)
        self._assert_sequenced([0xBC, 0xBD])
        self._feed(self.connection.sent[1])
        self.assertIn(0, self.gateway._command_watches)
        await self._advance(0.13)
        self._feed(_frame(0, 31, code=0xDD))
        await self._advance(0.25)
        self._feed(_frame(0, 31))
        await self._advance(0.15)
        self._feed(self._wallpad_ack(0, 31))
        self._assert_result(command)
        self.assertIn(0, self.gateway._command_watches)

        await self._advance(2.54)
        self._feed(_frame(0), self._wallpad_ack(0), _frame(0))
        self.assertEqual(1, self.stats.command_reverts)
        self.assertEqual(1, len(self._messages(logging.WARNING, "명령 후 되돌림")))

    async def test_connection_change_or_stop_during_report_wait_ends_without_a_missing_report(self) -> None:
        for reconnect in (True, False):
            with self.subTest(reconnect=reconnect):
                self._feed(_frame(0))
                command = self._command(0)
                await self._advance()
                self._feed(_frame(0, 31, code=0xDC))
                await self._advance(1.5)
                self.assertFalse(command.done())
                if reconnect:
                    self.connection.connected = False
                    self.gateway._sync_connection_availability()
                    await self._advance()
                    self.connection.connected = True
                    self.gateway._sync_connection_availability()
                    await self.gateway._cancel_bootstrap_queries()
                else:
                    await self.gateway.async_stop()
                await self._advance()
                self._assert_result(command, False)
                self.assertEqual([], [
                    item for item in self.gateway._tx_queue._queue  # type: ignore[attr-defined]
                    if item.query_intent == "after_command"
                ])
        self.assertEqual(0, self.stats.missing_command_reports)
        self.assertEqual([], self._messages(logging.WARNING, "명령 보고 없음"))

    async def test_fully_acknowledged_command_logs_one_first_attempt_revert(self) -> None:
        self._feed(_frame(0), self._wallpad_ack(0))
        command = self._command(0)
        await self._advance()
        await self._advance(0.13)
        self._feed(_frame(0, 31, code=0xDC))
        await self._advance(0.25)
        self._feed(_frame(0, 31))
        await self._advance(0.15)
        self._feed(self._wallpad_ack(0, 31))
        self._assert_result(command)
        commanded = self.gateway.registry.get(_room(0))
        assert commanded is not None
        self.assertEqual("integration", commanded._change_label["source"])

        await self._advance(2.54)
        self._feed(_frame(0, code=0xBD))
        self.assertEqual(0, self.stats.command_reverts)
        await self._advance(0.13)
        self._feed(_frame(0), self._wallpad_ack(0), _frame(0))
        self.assertEqual(1, self.stats.command_reverts)
        self.assertEqual(
            ["난방 0번 방 명령 후 되돌림: 명령 설정 난방, 외출 해제, 31 °C, 보고 설정 난방, 외출 해제, 25 °C (누적 1회)"],
            self._messages(logging.WARNING, "명령 후 되돌림"),
        )
        reverted = self.gateway.registry.get(_room(0))
        assert reverted is not None and isinstance(reverted.state, dict)
        self.assertEqual(25.0, reverted.state["target_temp"])
        self.assertEqual("device", reverted._change_label["source"])

    async def test_away_uses_the_waiter_hit_target_and_keeps_own_command_echo(self) -> None:
        self._feed(_frame(0), self._wallpad_ack(0))

        def reply(packet: bytes) -> None:
            self.assertEqual(0, packet[12])
            self._feed(
                packet, _frame(0, 0, code=0xDC, away=True),
                _frame(0, 12, away=True), self._wallpad_ack(0, 12, away=True),
            )

        self.connection.on_send = reply
        command = asyncio.create_task(self.gateway.async_send_action(
            _room(0), "set_preset", preset_mode=PRESET_AWAY
        ))
        await self._advance()
        self._assert_result(command)
        await self._advance(3.2)
        self._feed(_frame(0))
        self.assertEqual(1, self.stats.command_reverts)
        self.assertIn("명령 설정 난방, 외출, 12 °C", self._messages(logging.WARNING, "명령 후 되돌림")[0])

    async def test_command_revert_during_drain_counts_only_after_successful_write(self) -> None:
        for room, fails in enumerate((True, False)):
            with self.subTest(fails=fails):
                self._feed(_frame(room), self._wallpad_ack(room))
                drain = asyncio.Event()

                async def send(packet: bytes, *, drain=drain, fails=fails) -> int:
                    self._command_exchange(packet[6])
                    await drain.wait()
                    if fails:
                        raise OSError("simulated drain failure")
                    return len(packet)

                with patch.object(self.connection, "send", send):
                    command = self._command(room)
                    await self._advance()
                    await self._advance(3.2)
                    self._feed(_frame(room), self._wallpad_ack(room))
                    self.assertEqual(0, self.stats.command_reverts)
                    drain.set()
                    await self._advance()
                    if fails:
                        self._assert_result(command, False)
                        self.assertNotIn(room, self.gateway._command_watches)
                        self.assertEqual([], self.gateway._pendings)
                    else:
                        self._assert_result(command)
        self.assertEqual(1, self.stats.command_reverts)
        self.assertEqual(1, len(self._messages(logging.WARNING, "명령 후 되돌림")))

    async def test_incomplete_or_superseded_commands_do_not_log_reverts(self) -> None:
        cases = (
            "no thermostat ack", "no wallpad ack", "different payload ack", "foreign command",
            "foreign thermostat ack", "expired", "retransmitted confirmation", "other setting",
            "later integration write", "idempotent",
        )
        for room, case in enumerate(cases):
            with self.subTest(case=case):
                previous = 31 if case == "idempotent" else 25
                self._feed(_frame(room, previous), self._wallpad_ack(room, previous))
                command = self._command(room)
                await self._advance()
                if case != "no thermostat ack":
                    self._feed(_frame(room, 31, code=0xDC))
                self._feed(_frame(room, 31, code=0xBD if case == "retransmitted confirmation" else 0xBC))
                if case == "different payload ack":
                    self._feed(
                        _frame(room, 31, current=23),
                        _frame(room, 31, code=0xDC, from_wallpad=True, current=23),
                    )
                elif case != "no wallpad ack":
                    self._feed(self._wallpad_ack(room, 31))
                await self._advance()
                self._assert_result(command)
                if case == "foreign command":
                    self._feed(_frame(room, 28, from_wallpad=True))
                elif case == "foreign thermostat ack":
                    self._feed(_frame(room, 28, code=0xDC))
                elif case == "other setting":
                    self._feed(_frame(room, 28), self._wallpad_ack(room, 28))
                elif case == "later integration write":
                    later = self._command(room)
                    await self._advance()
                    self._command_exchange(room)
                    await self._advance()
                    self._assert_result(later)
                await self._advance(8.5 if case == "expired" else 3.2)
                possible_reverts = self.stats.possible_reverts
                self._feed(_frame(room, previous), self._wallpad_ack(room, previous))
                self.assertEqual(0, self.stats.command_reverts)
                if case == "no wallpad ack":
                    self.assertEqual(possible_reverts + 1, self.stats.possible_reverts)
        self.assertEqual([], self._messages(logging.WARNING, "명령 후 되돌림"))

    async def test_connection_change_and_stop_clear_records_and_retain_counts(self) -> None:
        self._feed(_frame(0), self._wallpad_ack(0))
        command = self._command(0)
        await self._advance()
        self._command_exchange(0)
        await self._advance()
        self._assert_result(command)
        self._feed(_frame(0), self._wallpad_ack(0))
        await self._advance(1.01)
        query = self._query(1)
        await self._advance()
        self._assert_result(query)
        self._feed(self._query_ack(1))
        await self._advance(1.01)
        self._feed(_frame(1), self._wallpad_ack(1))

        for room, reconnect in ((2, True), (5, False)):
            command = self._command(0)
            await self._advance()
            self._command_exchange(0)
            await self._advance()
            self._assert_result(command)
            await self._advance(1.01)
            query = self._query(room)
            await self._advance()
            self._assert_result(query)
            if reconnect:
                self._feed(self._query_ack(room))
            self.assertIn(room, self.gateway._query_observations)
            self.assertEqual("report" if reconnect else "answer", self.gateway._thermostat_writes[room].hold)
            self.assertIn(0, self.gateway._command_watches)
            if reconnect:
                self.connection.connected = False
                self.gateway._sync_connection_availability()
                self.connection.connected = True
                self.gateway._sync_connection_availability()
                await self.gateway._cancel_bootstrap_queries()
                self._feed(_frame(room), self._wallpad_ack(room), _frame(0), self._wallpad_ack(0))
            else:
                await self.gateway.async_stop()
            self.assertEqual({}, self.gateway._query_observations)
            self.assertEqual({}, self.gateway._thermostat_writes)
            self.assertEqual({}, self.gateway._command_watches)
        self.assertEqual((1, 1), (self.stats.late_query_reports, self.stats.command_reverts))
