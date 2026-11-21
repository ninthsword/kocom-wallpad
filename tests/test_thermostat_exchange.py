"""Offline checks for query answer holds and completed thermostat exchanges."""

from __future__ import annotations

import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

from test_control_path_safety import _FakeConnection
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
        self.gateway = gateway.KocomGateway(
            create_autospec(HomeAssistant, instance=True),
            create_autospec(ConfigEntry, instance=True, data={}),
            "test", 1,
        )
        connection = self.gateway.conn
        assert isinstance(connection, _FakeConnection)
        self.connection = connection
        self.connection.on_send = self._confirm_light
        self.gateway._sync_connection_availability()
        self.gateway._task_sender = asyncio.create_task(self.gateway._sender_loop())
        self.stats = self.gateway.thermostat_bus_stats
        self.logs = self.enterContext(self.assertLogs(const.LOGGER, level="DEBUG"))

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

    def _query_ack(self, room: int) -> bytes:
        return _frame(room, code=0xDC, command=0x3A)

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

    async def test_answer_hold_expires_from_first_ack_without_a_report(self) -> None:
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
        await self._advance(0.29)
        self.assertFalse(light.done())
        await self._advance(0.02)
        self._assert_result(light)

    async def test_only_an_owned_query_ack_can_start_a_hold(self) -> None:
        cases = ("before activation", "wrong command", "wrong room", "expired", "already reported")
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
                elif case == "expired":
                    await self._advance(0.61)
                    self._feed(self._query_ack(room))
                elif case == "already reported":
                    self._feed(_frame(room), self._wallpad_ack(room), self._query_ack(room))
                else:
                    self._feed(self._query_ack(room))
                light = self._light()
                await self._advance()
                self._assert_result(light)

    async def test_command_admission_can_expire_during_either_hold(self) -> None:
        for room, reason in enumerate(("단말기 보고 대기", "월패드 확인 대기")):
            with self.subTest(reason=reason):
                await self._activate()
                query = self._query(room)
                await self._advance()
                self._assert_result(query)
                self.connection.idle = False
                light = self._light()
                await self._advance()
                await self._advance(0.15 if room else 0.5)
                self._feed(self._query_ack(room))
                self.connection.idle = True
                if room:
                    await self._advance(0.3)
                    self.assertFalse(light.done())
                    self._feed(_frame(room))
                await self._advance(0.56 if room else 0.51)
                self._assert_result(light, False)
                self.assertIn(reason, self._messages(logging.DEBUG, "송신 대기 시간 초과")[-1])
        self.assertEqual([0x36, 0x36], [packet[5] for packet in self.connection.sent])

    async def test_late_report_settles_a_due_ignored_query_before_the_timer_runs(self) -> None:
        await self._activate()
        self.now = 102.0
        query = self._query(0)
        await self._advance()
        self._assert_result(query)
        await self._advance(0.15)
        self._feed(self._query_ack(0))
        self.assertEqual(0, self.stats.ignored_queries)
        self.now = 103.36
        self._feed(_frame(0), self._wallpad_ack(0))
        self.assertEqual((1, 1), (self.stats.ignored_queries, self.stats.late_query_reports))
        self.assertEqual(
            ["난방 0번 방 조회 무시 (누적 1회)", "난방 0번 방 조회 응답 지연 (1360 ms)"],
            self._messages(logging.DEBUG, "난방 0번 방 조회"),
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
        self.assertEqual((1, 1), (self.stats.ignored_queries, self.stats.late_query_reports))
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
                self.assertEqual(room + 1, self.stats.ignored_queries)
                if competing is None:
                    await self._advance(0.99)
                else:
                    self._feed(competing)
                    await self._advance(0.35)
                self._feed(_frame(room), self._wallpad_ack(room))
                self.assertEqual(0, self.stats.late_query_reports)
                await self._advance(1.01)
        self.assertEqual([], self._messages(logging.DEBUG, "조회 응답 지연"))

    async def test_bootstrap_retry_replaces_the_previous_late_window(self) -> None:
        await self._activate()
        bootstrap = asyncio.create_task(self.gateway._async_bootstrap_queries(
            [_room(0)], self.gateway._connection_generation
        ))
        await self._advance()
        self._feed(self._query_ack(0))
        await self._advance(1.01)
        self.assertEqual(1, self.stats.ignored_queries)
        await self._advance(0.16)
        self.assertEqual([0x3A, 0x3A], [packet[9] for packet in self.connection.sent])
        await self._advance(0.19)
        self._feed(_frame(0), self._wallpad_ack(0))
        await self._advance()
        self.assertTrue(bootstrap.done())
        await bootstrap
        self.assertEqual((1, 0), (self.stats.ignored_queries, self.stats.late_query_reports))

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
                        command.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await command
                        await self._advance(0.16)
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
                await self._advance(4.01 if case == "expired" else 3.2)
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
            self._feed(self._query_ack(room))
            await self._advance(1.01)
            first, second = self._query(room + 1), self._query(room + 2)
            await self._advance()
            self._assert_result(first)
            self._assert_result(second)
            self._feed(self._query_ack(room + 2))
            self.assertTrue(self.gateway._query_observations[room].ignored)
            self.assertIn(room + 1, self.gateway._query_ownership)
            self.assertIn(room + 2, self.gateway._answer_holds)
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
            self.assertEqual({}, self.gateway._query_ownership)
            self.assertEqual({}, self.gateway._answer_holds)
            self.assertEqual({}, self.gateway._command_watches)
        self.assertEqual((1, 1), (self.stats.late_query_reports, self.stats.command_reverts))
