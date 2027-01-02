"""Offline checks for the virtual gas valve: settings, state, wallpad answers, calls and reports."""

from __future__ import annotations

import asyncio
import itertools
import logging
import unittest
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import test_control_path_safety as offline
from test_thermostat_bus import _LIGHT, _frame, _room

# isort: split
# The offline fixtures install the Home Assistant shims before these imports.
from homeassistant.const import Platform

from custom_components.kocom_wallpad import const, gateway, virtual_gasvalve
from custom_components.kocom_wallpad.const import DeviceType, SubType
from custom_components.kocom_wallpad.models import DeviceKey, DeviceState

MASTER = "switch.fire_breaker"
RELAY = "switch.induction_cut"
SETTINGS: dict[str, object] = {
    "connected_devices": ["light", "virtual_gasvalve"],
    "virtual_gasvalve_master": MASTER,
    "virtual_gasvalve_cut_relay": RELAY,
    "virtual_gasvalve_cut_on": True,
}
QUERY, CLOSE = 0x3A, 0x02
OFF_WARNING = "가스밸브 가상 단말기를 사용하지 않습니다"


def _request(code: int, command: int, instance: int = 0, *, src: bytes = b"\x01\x00", device: int = 0x2C) -> bytes:
    body = bytes((0x30, code, 0x00, device, instance)) + src + bytes((command,)) + bytes(8)
    return b"\xaa\x55" + body + bytes((sum(body) % 256, 0x0D, 0x0D))


def _from_valve(code: int, instance: int, command: int) -> bytes:
    body = bytes((0x30, code, 0x00, 0x01, 0x00, 0x2C, instance, command)) + bytes(8)
    return b"\xaa\x55" + body + bytes((sum(body) % 256, 0x0D, 0x0D))


def _report(instance: int, is_open: bool) -> bytes:
    return _from_valve(0xBC, instance, 0x01 if is_open else 0x02)


def _state(value: str | None, *, restored: bool = False) -> SimpleNamespace | None:
    if value is None:
        return None
    return SimpleNamespace(state=value, attributes={"restored": True} if restored else {})


class _States:
    def __init__(self) -> None:
        self.values: dict[str, SimpleNamespace | None] = {}

    def get(self, entity_id: str) -> SimpleNamespace | None:
        return self.values.get(entity_id)


class _Connection(offline._FakeConnection):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.block: asyncio.Event | None = None
        self.fail: Exception | None = None
        self.incoming: asyncio.Queue[bytes] = asyncio.Queue()

    async def recv(self, nbytes: int, timeout: float = 0.05) -> bytes:
        # The reader waits for the next synthetic chunk from the wallpad.
        return await self.incoming.get()

    async def send(self, data: bytes) -> int:
        # The bytes are handed off first; a failure or stall happens in the drain.
        self.sent.append(data)
        if self.on_send:
            self.on_send(data)
        if self.fail is not None:
            raise self.fail
        if self.block is not None:
            await self.block.wait()
        return len(data)


class VirtualGasValveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.now = 100.0
        loop = asyncio.get_running_loop()
        self.enterContext(patch.object(loop, "time", lambda: self.now))
        self.enterContext(patch.object(loop, "slow_callback_duration", float("inf")))
        self.enterContext(patch.object(gateway, "AsyncConnection", _Connection))
        self.subscriptions: list[tuple[list[str], Callable[[Any], None], Mock]] = []
        self.enterContext(patch.object(virtual_gasvalve, "async_track_state_change_event", self._track))
        self.states = _States()
        self.services = AsyncMock()
        self.hass = SimpleNamespace(states=self.states, services=SimpleNamespace(async_call=self.services))
        self.gateways: list[gateway.KocomGateway] = []
        self.logs = self.enterContext(self.assertLogs(const.LOGGER, level="DEBUG"))
        self._set("on", "off")
        self.gw = self._start(SETTINGS)

    async def asyncTearDown(self) -> None:
        for started in self.gateways:
            await started.async_stop()

    def _track(self, _hass: object, entities: list[str], action: Callable[[Any], None]) -> Mock:
        unsubscribe = Mock()
        self.subscriptions.append((list(entities), action, unsubscribe))
        return unsubscribe

    def _start(self, data: dict[str, object], host: str = "test") -> gateway.KocomGateway:
        entry = SimpleNamespace(data=data, entry_id=host, async_create_background_task=offline.background_task)
        started = gateway.KocomGateway(cast(Any, self.hass), cast(Any, entry), host, 1)
        started._task_sender = asyncio.create_task(started._sender_loop())
        # The same order as async_start: the valve starts before the connection is synced.
        if started.virtual_gasvalve is not None:
            started.virtual_gasvalve.start()
        started._sync_connection_availability()
        self.gateways.append(started)
        return started

    @property
    def connection(self) -> _Connection:
        connection = self.gw.conn
        assert isinstance(connection, _Connection)
        return connection

    def _set(
        self, master: str | None, relay: str | None, *, master_restored: bool = False, relay_restored: bool = False
    ) -> None:
        self.states.values[MASTER] = _state(master, restored=master_restored)
        self.states.values[RELAY] = _state(relay, restored=relay_restored)

    def _changed(self, *entity_ids: str) -> None:
        """Deliver a state-change event to every subscription of the changed entities."""
        changed = entity_ids or (MASTER, RELAY)
        for entities, action, _unsubscribe in tuple(self.subscriptions):
            if any(entity in entities for entity in changed):
                action(SimpleNamespace(data={}))

    async def _advance(self, seconds: float = 0) -> None:
        self.now += seconds
        for _ in range(12):
            await asyncio.sleep(0)

    def _service_calls(self) -> list[tuple[str, str]]:
        return [(c.args[1], c.args[2]["entity_id"]) for c in self.services.await_args_list]

    def _records(self, level: int, text: str) -> list[str]:
        return [r.getMessage() for r in self.logs.records if r.levelno == level and text in r.getMessage()]

    async def _settle_initial_report(self) -> None:
        await self._advance()
        self.assertEqual([_report(0, True)], self.connection.sent)
        self.connection.sent.clear()

    # G1 -----------------------------------------------------------------

    async def test_invalid_stored_settings_keep_the_virtual_valve_off_with_one_warning(self) -> None:
        for variant in (
            {"virtual_gasvalve_master": None},
            {"virtual_gasvalve_cut_relay": ""},
            {"virtual_gasvalve_cut_relay": MASTER},
            {"virtual_gasvalve_master": "light.kitchen"},
            {"virtual_gasvalve_cut_on": "false"},
            {"virtual_gasvalve_cut_on": 1},
            {"connected_devices": ["gasvalve", "virtual_gasvalve"]},
        ):
            with self.subTest(variant=variant):
                self.logs.records.clear()
                self.services.reset_mock()
                subscriptions = len(self.subscriptions)
                built = self._start({**SETTINGS, **variant}, host=f"invalid-{len(self.gateways)}")
                self.assertIsNone(built.virtual_gasvalve)
                self.assertEqual(1, len(self._records(logging.WARNING, OFF_WARNING)))
                self.assertEqual(subscriptions, len(self.subscriptions))
                connection = built.conn
                assert isinstance(connection, _Connection)
                with patch.object(built, "on_device_state", wraps=built.on_device_state) as decoded:
                    built.controller.feed(_request(0xBC, CLOSE) + _request(0xBD, QUERY))
                    built.controller.feed(bytes.fromhex(offline._REPORTS["gas_closed"]))
                    await self._advance()
                self.assertEqual([], connection.sent)
                self.services.assert_not_awaited()
                # The real gas valve path keeps today's handling.
                key = DeviceKey(DeviceType.GASVALVE, 1, 0, SubType.NONE)
                with_real = "gasvalve" in cast(list, built.entry.data["connected_devices"])
                self.assertEqual(with_real, built.registry.get(key) is not None)
                self.assertEqual(1, decoded.call_count)

    async def test_unselected_option_logs_no_warning(self) -> None:
        self.logs.records.clear()
        built = self._start({"connected_devices": ["light"], "virtual_gasvalve_master": MASTER})
        self.assertIsNone(built.virtual_gasvalve)
        self.assertEqual([], self._records(logging.WARNING, OFF_WARNING))
        built = self._start({"host": "legacy"}, host="legacy")
        self.assertIsNone(built.virtual_gasvalve)

    # G2 -----------------------------------------------------------------

    def test_state_for_every_switch_combination_and_both_polarities(self) -> None:
        values: tuple[tuple[str | None, bool], ...] = (
            ("on", False), ("off", False), ("unavailable", False), ("unknown", False),
            (None, False), ("on", True), ("off", True),
        )
        for (master, master_restored), (relay, relay_restored), cut_on in itertools.product(
            values, values, (True, False)
        ):
            with self.subTest(master=master, relay=relay, cut_on=cut_on,
                              master_restored=master_restored, relay_restored=relay_restored):
                known_master = None if master_restored or master not in ("on", "off") else master == "on"
                known_relay = None if relay_restored or relay not in ("on", "off") else relay == "on"
                if known_master is False or (known_relay is not None and known_relay is cut_on):
                    expected = False
                elif known_master is True and known_relay is not None:
                    expected = True
                else:
                    expected = None
                result = virtual_gasvalve.valve_state(
                    cast(Any, _state(master, restored=master_restored)),
                    cast(Any, _state(relay, restored=relay_restored)), cut_on,
                )
                self.assertIs(expected, result)

    async def test_listener_follows_changes_and_notifications_stay_gateway_local(self) -> None:
        other_master, other_relay = "switch.other_master", "switch.other_relay"
        self.states.values[other_master] = _state("on")
        self.states.values[other_relay] = _state("off")
        other = self._start({
            **SETTINGS, "virtual_gasvalve_master": other_master, "virtual_gasvalve_cut_relay": other_relay,
        }, host="other")
        valve, other_valve = self.gw.virtual_gasvalve, other.virtual_gasvalve
        assert valve is not None and other_valve is not None
        seen: list[str] = []
        valve.add_listener(lambda: seen.append("test"))
        remove_other = other_valve.add_listener(lambda: seen.append("other"))
        self.assertIs(True, valve.state)
        self._set("off", "off")
        self._changed(MASTER)
        self.assertEqual(["test"], seen)
        self.assertIs(False, valve.state)
        self.assertIs(True, other_valve.state)
        self._changed(MASTER)  # No change of the valve state, no notification.
        self.assertEqual(["test"], seen)
        self._set("unavailable", "unknown")
        self._changed(RELAY)
        self.assertEqual(["test", "test"], seen)
        self.assertIsNone(valve.state)
        remove_other()
        self.states.values[other_master] = _state("off")
        self._changed(other_master)
        self.assertEqual(["test", "test"], seen)

    # G3 -----------------------------------------------------------------

    async def test_each_request_gets_one_write_of_acknowledgement_then_report(self) -> None:
        await self._settle_initial_report()
        # A literal pin of one answer: acknowledgement DC 3A, then report BC 01 (open).
        self.gw.controller.feed(_request(0xBC, QUERY))
        await self._advance()
        self.assertEqual([bytes.fromhex(
            "aa5530dc0001002c003a0000000000000000730d0d"
            "aa5530bc0001002c000100000000000000001a0d0d"
        )], self.connection.sent)
        for (code, command, instance), is_open in itertools.product(
            itertools.product((0xBC, 0xBD, 0xBE, 0xBF), (QUERY, CLOSE), (0x00, 0x01)), (True, False)
        ):
            with self.subTest(code=hex(code), command=command, instance=instance, is_open=is_open):
                self._set("on", "off") if is_open else self._set("off", "on")
                self.connection.sent.clear()
                self.gw.controller.feed(_request(code, command, instance))
                expected = _from_valve(0xD0 | (code & 0x0F), instance, command) + _report(instance, is_open)
                self.assertEqual([expected], self.connection.sent)
                for frame in (expected[:21], expected[21:]):
                    self.assertEqual(sum(frame[2:18]) % 256, frame[18])
                    self.assertEqual(b"\x0d\x0d", frame[19:])
                await self._advance()

    async def test_unknown_state_and_other_frames_write_nothing(self) -> None:
        await self._settle_initial_report()
        self._set("unavailable", "off")
        for command in (QUERY, CLOSE):
            self.gw.controller.feed(_request(0xBC, command))
        await self._advance()
        self.assertEqual([], self.connection.sent)
        self._set("on", "off")
        self.services.reset_mock()
        for frame in (
            _request(0xB0, CLOSE), _request(0xBB, CLOSE), _request(0xC0, QUERY), _request(0xDC, CLOSE),
            _request(0xBC, 0x01), _request(0xBC, 0x00), _request(0xBC, QUERY, src=b"\x02\x00"),
            _request(0xBC, CLOSE, device=0x2B),
        ):
            with self.subTest(frame=frame.hex()):
                self.gw.controller.feed(frame)
                await self._advance()
                self.assertEqual([], self.connection.sent)
                self.services.assert_not_awaited()

    async def test_answer_is_written_during_a_thermostat_hold_that_still_holds_queued_items(self) -> None:
        self.gw = self._start({**SETTINGS, "connected_devices": ["light", "thermostat", "virtual_gasvalve"]},
                              host="held")
        await self._settle_initial_report()

        def confirm(packet: bytes) -> None:
            if packet[5] == 0x0E:
                self.gw.on_device_state(DeviceState(_LIGHT, Platform.LIGHT, {}, packet[10] == 255))

        self.connection.on_send = confirm
        self.gw.controller.feed(_frame(1, code=0xDC, from_wallpad=True))
        self.gw.controller.feed(_frame(1, hot_temp=37, heat_temp=50))
        light = asyncio.create_task(self.gw.async_send_action(_LIGHT, "turn_on"))
        await self._advance(0.1)
        self.assertEqual([], self.connection.sent)
        self.assertTrue(any(timer.when() > self.now for timer in self.gw._pending_reports.values()))
        self.gw.controller.feed(_request(0xBC, QUERY))
        await self._advance(0.01)
        self.assertEqual([_from_valve(0xDC, 0, QUERY) + _report(0, True)], self.connection.sent)
        self.assertFalse(light.done())
        self.gw.controller.feed(_frame(1, code=0xDC, from_wallpad=True, hot_temp=37, heat_temp=50))
        await self._advance(0.02)
        self.assertTrue(light.done())
        self.assertIs(True, light.result())
        self.assertEqual(0x0E, self.connection.sent[-1][5])

    async def test_answer_passes_an_integration_query_hold_that_blocks_an_ordinary_command(self) -> None:
        self.gw = self._start({**SETTINGS, "connected_devices": ["light", "thermostat", "virtual_gasvalve"]},
                              host="query-hold")
        offline.carry_rooms(self.gw)
        await self._settle_initial_report()
        query_packet = _frame(1, command=QUERY, from_wallpad=True)

        def confirm(packet: bytes) -> None:
            if packet == query_packet:
                self.gw.controller.feed(_frame(1, code=0xDC, command=QUERY))
            elif packet[5] == 0x0E:
                self.gw.on_device_state(DeviceState(_LIGHT, Platform.LIGHT, {}, packet[10] == 255))

        self.connection.on_send = confirm
        query = asyncio.create_task(self.gw._async_send_status_query(_room(1), self.gw._connection_generation))
        await self._advance()
        self.assertIs(True, query.result())
        self.assertEqual([query_packet], self.connection.sent)
        self.assertIsNone(self.gw._active_item)
        hold = self.gw._thermostat_writes[1]
        self.connection.sent.clear()

        with patch.object(self.gw, "_async_wait_to_write", wraps=self.gw._async_wait_to_write) as admit:
            light = asyncio.create_task(self.gw.async_send_action(_LIGHT, "turn_on"))
            await self._advance()
            admit.assert_awaited_once()
        self.assertEqual([], self.connection.sent)
        item = self.gw._active_item
        assert item is not None
        self.assertEqual(_LIGHT, item.key)

        def assert_held() -> None:
            self.assertIs(hold, self.gw._thermostat_writes[1])
            self.assertEqual("report", hold.hold)
            self.assertLess(self.now, hold.started_at + self.gw.report_wait)
            self.assertEqual({}, self.gw._pending_reports)
            self.assertTrue(self.gw.is_idle())
            self.assertIs(item, self.gw._active_item)
            self.assertFalse(light.done())

        assert_held()
        self.gw.controller.feed(_request(0xBC, QUERY))
        reply = _from_valve(0xDC, 0, QUERY) + _report(0, True)
        self.assertEqual([reply], self.connection.sent)
        assert_held()
        await self._advance(0.02)
        self.assertEqual([reply], self.connection.sent)
        assert_held()

        self.gw.controller.feed(_frame(1))
        await self._advance(0.02)
        self.assertIsNone(hold.hold)
        self.assertIs(True, light.result())
        self.assertEqual(2, len(self.connection.sent))
        self.assertEqual(0x0E, self.connection.sent[1][5])

    # G4 -----------------------------------------------------------------

    async def test_close_issues_safe_direction_calls_and_skips_targets_already_reached(self) -> None:
        await self._settle_initial_report()
        for cut_on in (True, False):
            built = self._start({**SETTINGS, "virtual_gasvalve_cut_on": cut_on}, host=f"polarity-{cut_on}")
            cut, safe = ("turn_on", "on") if cut_on else ("turn_off", "off")
            no_cut = "off" if cut_on else "on"
            for master, relay, expected in (
                ("on", no_cut, [("turn_off", MASTER), (cut, RELAY)]),
                ("off", no_cut, [(cut, RELAY)]),
                ("on", safe, [("turn_off", MASTER)]),
                ("off", safe, []),
                ("unavailable", "unknown", [("turn_off", MASTER), (cut, RELAY)]),
                (None, None, [("turn_off", MASTER), (cut, RELAY)]),
            ):
                with self.subTest(cut_on=cut_on, master=master, relay=relay):
                    self._set(master, relay)
                    self.services.reset_mock()
                    built.controller.feed(_request(0xBD, CLOSE))
                    await self._advance()
                    self.assertEqual(expected, self._service_calls())
                    for call in self.services.await_args_list:
                        self.assertEqual("switch", call.args[0])
                        self.assertIs(True, call.kwargs["blocking"])
            # A restored value never satisfies the already-in-target check.
            self._set("off", safe, master_restored=True, relay_restored=True)
            self.services.reset_mock()
            built.controller.feed(_request(0xBC, CLOSE))
            await self._advance()
            self.assertEqual([("turn_off", MASTER), (cut, RELAY)], self._service_calls())
        # Queries never call anything, and the master is never turned on.
        self.services.reset_mock()
        self._set("on", "off")
        self.gw.controller.feed(_request(0xBC, QUERY))
        await self._advance()
        self.services.assert_not_awaited()

    async def test_close_calls_do_not_depend_on_the_reply_write(self) -> None:
        await self._settle_initial_report()
        expected = [("turn_off", MASTER), ("turn_on", RELAY)]
        # The reply write raises.
        self.connection.fail = OSError("synthetic write failure")
        self.gw.controller.feed(_request(0xBC, CLOSE))
        await self._advance()
        self.assertEqual(expected, self._service_calls())
        self.assertEqual(1, len(self.connection.sent))
        self.assertEqual(1, len(self._records(logging.WARNING, "응답을 송신하지 못했습니다")))
        # The state is unknown, so there is no reply at all.
        self.connection.fail = None
        self.connection.sent.clear()
        self.services.reset_mock()
        self._set("unknown", "unavailable")
        self.gw.controller.feed(_request(0xBD, CLOSE))
        await self._advance()
        self.assertEqual([], self.connection.sent)
        self.assertEqual(expected, self._service_calls())

    async def test_close_through_the_reader_is_served_while_a_query_reply_drain_is_pending(self) -> None:
        await self._settle_initial_report()
        reader = asyncio.create_task(self.gw._read_loop())
        self.addAsyncCleanup(self._cancel, reader)
        drain = asyncio.Event()
        self.connection.block = drain
        # The query and the close arrive as separate chunks through the running reader.
        self.connection.incoming.put_nowait(_request(0xBC, QUERY))
        await self._advance()
        self.assertEqual([_from_valve(0xDC, 0, QUERY) + _report(0, True)], self.connection.sent)
        self.services.assert_not_awaited()
        self.connection.incoming.put_nowait(_request(0xBC, CLOSE))
        await self._advance()
        self.assertFalse(drain.is_set())
        self.assertEqual([("turn_off", MASTER), ("turn_on", RELAY)], self._service_calls())
        self.assertEqual(2, len(self.connection.sent))
        self.assertFalse(reader.done())
        drain.set()
        await self._advance()

    async def test_reply_task_is_bound_to_the_running_loop(self) -> None:
        await self._settle_initial_report()
        self.gw._last_tx_monotonic = 0.0
        loops: list[object] = []
        real_task = asyncio.Task

        def task(coro: Any, *, loop: Any = None, **kwargs: Any) -> asyncio.Task[Any]:
            loops.append(loop)
            return real_task(coro, loop=loop, **kwargs)

        with patch.object(virtual_gasvalve.asyncio, "Task", task):
            self.gw.controller.feed(_request(0xBC, QUERY))
        self.assertEqual([asyncio.get_running_loop()], loops)
        # Eager start: the bytes are handed to the transport before control returns.
        self.assertEqual([_from_valve(0xDC, 0, QUERY) + _report(0, True)], self.connection.sent)
        await self._advance()
        # The written reply updates the gateway's last-transmit time, as the sender does.
        self.assertEqual(self.now, self.gw._last_tx_monotonic)

    async def _cancel(self, task: asyncio.Task[Any]) -> None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_failed_call_is_logged_once_at_warning_without_retry(self) -> None:
        await self._settle_initial_report()
        self.services.side_effect = [RuntimeError("synthetic refusal"), None]
        self.gw.controller.feed(_request(0xBC, CLOSE))
        await self._advance(1.0)
        self.assertEqual([("turn_off", MASTER), ("turn_on", RELAY)], self._service_calls())
        self.assertEqual(1, len(self._records(logging.WARNING, "차단 동작에 실패했습니다")))
        await self._advance(5.0)
        self.assertEqual(2, self.services.await_count)

    async def test_close_does_not_retry_when_a_switch_call_returns_without_a_state_change(self) -> None:
        await self._settle_initial_report()
        self.services.return_value = None
        self.gw.controller.feed(_request(0xBC, CLOSE))
        await self._advance()
        expected = [("turn_off", MASTER), ("turn_on", RELAY)]
        self.assertEqual(expected, self._service_calls())

        for _ in range(5):
            await self._advance(1.0)
        master = self.states.get(MASTER)
        assert master is not None
        self.assertEqual("on", master.state)
        self.assertEqual(expected, self._service_calls())
        self.assertEqual(2, self.services.call_count)
        self.assertEqual([], self._records(logging.WARNING, ""))

    # G5 -----------------------------------------------------------------

    async def test_state_changes_queue_stateless_reports_read_at_write_time(self) -> None:
        await self._settle_initial_report()
        self._set("off", "off")
        self._changed()
        await self._advance()
        self.assertEqual([_report(0, False)], self.connection.sent)
        # A quick closed -> open -> closed before the write writes nothing (closed already written).
        self.connection.sent.clear()
        self.connection.idle = False
        self._set("on", "off")
        self._changed()
        self._set("off", "off")
        self._changed()
        self.connection.idle = True
        await self._advance(0.02)
        self.assertEqual([], self.connection.sent)
        # open -> closed -> open writes open, never a stale closed.
        self.connection.idle = False
        self._set("on", "off")
        self._changed()
        self._set("off", "off")
        self._changed()
        self._set("on", "off")
        self._changed()
        self.connection.idle = True
        await self._advance(0.02)
        self.assertEqual([_report(0, True)], self.connection.sent)

    async def test_unknown_at_write_time_writes_nothing_and_recovery_reports_again(self) -> None:
        await self._settle_initial_report()
        self._set("off", "on")
        self._changed()
        await self._advance()
        self.assertEqual([_report(0, False)], self.connection.sent)
        self.connection.sent.clear()
        self._set("unavailable", "unavailable")
        self._changed()
        await self._advance()
        self.assertEqual([], self.connection.sent)
        self._set("off", "on")
        self._changed()
        await self._advance()
        self.assertEqual([_report(0, False)], self.connection.sent)

    async def test_answer_counts_as_written_and_instance_follows_latest_request(self) -> None:
        await self._settle_initial_report()
        self.gw.controller.feed(_request(0xBC, QUERY, 0x01))
        self._set("off", "off")
        self._changed()
        await self._advance()
        self.assertEqual([_from_valve(0xDC, 1, QUERY) + _report(1, True), _report(1, False)],
                         self.connection.sent)
        # An answer already wrote closed for 01, so a report of closed is not repeated.
        self.connection.sent.clear()
        self.gw.controller.feed(_request(0xBD, QUERY, 0x01))
        self._set("on", "off")
        self._changed()
        self._set("off", "off")
        self._changed()
        await self._advance()
        self.assertEqual([_from_valve(0xDD, 1, QUERY) + _report(1, False)], self.connection.sent)

    async def test_reconnect_queues_one_report_and_ended_connection_items_are_dropped(self) -> None:
        await self._settle_initial_report()
        self.connection.idle = False
        self._set("off", "off")
        self._changed()
        self.connection.connected = False
        self.gw._sync_connection_availability()
        self.connection.idle = True
        await self._advance()
        self.assertEqual([], self.connection.sent)
        self.connection.connected = True
        self.gw._sync_connection_availability()
        await self._advance()
        self.assertEqual([_report(0, False)], self.connection.sent)
        self.assertTrue(self.gw._tx_queue.empty())
        # A disconnected bus queues nothing for a change.
        self.connection.sent.clear()
        self.connection.connected = False
        self.gw._sync_connection_availability()
        self._set("on", "off")
        self._changed()
        self.assertTrue(self.gw._tx_queue.empty())

    async def test_reconnect_rejects_the_old_report_already_waiting_for_admission(self) -> None:
        await self._settle_initial_report()
        self.connection.idle = False
        self._set("off", "off")
        self._changed()
        deadline = self.now + self.gw._write_budget()
        with patch.object(self.gw, "_async_wait_to_write", wraps=self.gw._async_wait_to_write) as admit:
            await self._advance()
            admit.assert_awaited_once()
        old = self.gw._active_item
        assert old is not None
        self.assertEqual(gateway._VIRTUAL_GASVALVE_REPORT, old.action)
        self.assertEqual(self.gw._connection_generation, old.connection_generation)
        self.assertTrue(self.gw._tx_queue.empty())
        self.assertFalse(self.gw.is_idle())
        self.assertFalse(old.future.done())

        self.connection.connected = False
        self.gw._sync_connection_availability()
        self.assertFalse(self.gw.is_transport_available())
        self.connection.connected = True
        self.gw._sync_connection_availability()
        self.assertTrue(self.gw.is_transport_available())
        self.assertIs(old, self.gw._active_item)
        self.assertFalse(old.future.done())
        self.assertNotEqual(old.connection_generation, self.gw._connection_generation)
        self.assertEqual(1, self.gw._tx_queue.qsize())
        self.assertEqual([], self.connection.sent)

        handoffs: list[gateway._CmdItem | None] = []
        self.connection.on_send = lambda _packet: handoffs.append(self.gw._active_item)
        self.connection.idle = True
        await self._advance(0.02)
        self.assertLess(self.now, deadline)
        self.assertIs(False, old.future.result())
        self.assertEqual([_report(0, False)], self.connection.sent)
        self.assertEqual(1, len(handoffs))
        replacement = handoffs[0]
        assert replacement is not None
        self.assertIsNot(old, replacement)
        self.assertEqual(self.gw._connection_generation, replacement.connection_generation)
        self.assertIs(True, replacement.future.result())

    async def test_reconnect_reports_the_same_state_again_without_a_switch_change(self) -> None:
        await self._advance()
        self.assertEqual([_report(0, True)], self.connection.sent)
        self.connection.connected = False
        self.gw._sync_connection_availability()
        await self._advance()
        self.connection.connected = True
        self.gw._sync_connection_availability()
        await self._advance()
        self.assertEqual([_report(0, True), _report(0, True)], self.connection.sent)

    async def test_admission_deadline_and_failed_write_drop_the_item_and_sender_continues(self) -> None:
        await self._settle_initial_report()
        self.connection.idle = False
        self._set("off", "off")
        self._changed()
        await self._advance()
        await self._advance(gateway.const.DEFAULT_REPORT_WAIT_SEC + 2.0)
        self.assertEqual([], self.connection.sent)
        self.assertTrue(self._records(logging.DEBUG, "가스밸브 가상 단말기 보고"))
        self.connection.idle = True
        self._set("on", "off")
        self._changed()
        self._set("off", "off")
        self._changed()
        await self._advance()
        self.assertEqual([_report(0, False)], self.connection.sent)
        # A drain failure after the handoff: no retry, the next item is served.
        self.connection.sent.clear()
        self.connection.fail = OSError("synthetic drain failure")
        self._set("on", "off")
        self._changed()
        await self._advance(1.0)
        self.assertEqual([_report(0, True)], self.connection.sent)
        self.assertEqual(1, len(self._records(logging.WARNING, "상태 보고를 송신하지 못했습니다")))
        self.connection.fail = None
        self._set("off", "off")
        self._changed()
        await self._advance()
        self.assertEqual([_report(0, True), _report(0, False)], self.connection.sent)
        # The handed-off state stays the last written one.
        self._set("on", "on")
        self._changed()
        self._set("off", "off")
        self._changed()
        await self._advance()
        self.assertEqual([_report(0, True), _report(0, False)], self.connection.sent)

    async def test_bus_turning_idle_after_the_deadline_writes_nothing(self) -> None:
        await self._settle_initial_report()
        self.connection.idle = False
        self._set("off", "off")
        self._changed()
        await self._advance()
        # The bus turns idle only once the admission deadline has passed.
        self.connection.idle = True
        await self._advance(self.gw._write_budget() + 0.5)
        self.assertEqual([], self.connection.sent)
        self.assertTrue(self._records(logging.DEBUG, "가스밸브 가상 단말기 보고"))
        self.assertTrue(self.gw._tx_queue.empty())

    async def test_flip_while_an_answer_drain_is_pending_is_still_reported(self) -> None:
        # The last completed report was open; an answer hands off closed and stalls in its drain.
        await self._settle_initial_report()
        self.connection.idle = False
        self._set("off", "off")
        self._changed()
        self.connection.block = asyncio.Event()
        self.gw.controller.feed(_request(0xBC, QUERY))
        await self._advance()
        self.assertEqual([_from_valve(0xDC, 0, QUERY) + _report(0, False)], self.connection.sent)
        # The switches return to open while that drain is pending: the correction is handed off.
        self.connection.block = None
        self._set("on", "off")
        self._changed()
        self.connection.idle = True
        await self._advance(0.02)
        self.assertEqual([_from_valve(0xDC, 0, QUERY) + _report(0, False), _report(0, True)],
                         self.connection.sent)

    async def test_items_still_queued_at_stop_settle_without_writing(self) -> None:
        await self._settle_initial_report()
        self.connection.idle = False
        self._set("off", "off")
        self._changed()
        await self._advance()
        self._set("on", "off")
        self._changed()
        queued = list(self.gw._tx_queue._queue)  # type: ignore[attr-defined]
        await self.gw.async_stop()
        self.assertTrue(all(item.future.done() and item.future.result() is False for item in queued))
        self.assertEqual([], self.connection.sent)

    # G6 -----------------------------------------------------------------

    async def test_unselected_option_has_no_answer_call_or_subscription(self) -> None:
        self.subscriptions.clear()
        built = self._start({"connected_devices": ["light", "gasvalve"]}, host="plain")
        self.assertEqual([], self.subscriptions)
        connection = built.conn
        assert isinstance(connection, _Connection)
        for command in (QUERY, CLOSE):
            built.controller.feed(_request(0xBC, command))
        await self._advance()
        self.assertEqual([], connection.sent)
        self.services.assert_not_awaited()
        built.controller.feed(bytes.fromhex(offline._REPORTS["gas_closed"]))
        state = built.registry.get(DeviceKey(DeviceType.GASVALVE, 1, 0, SubType.NONE))
        assert state is not None
        self.assertIs(False, state.state)

    async def test_stopped_gateway_does_nothing_and_unsubscribes(self) -> None:
        await self._settle_initial_report()
        (entities, _action, unsubscribe), = self.subscriptions
        self.assertEqual([MASTER, RELAY], entities)
        await self.gw.async_stop()
        unsubscribe.assert_called_once_with()
        self._set("off", "off")
        self._changed()
        self.gw.controller.feed(_request(0xBC, CLOSE))
        await self._advance()
        self.assertEqual([], self.connection.sent)
        self.services.assert_not_awaited()
        self.assertTrue(self.gw._tx_queue.empty())


if __name__ == "__main__":
    unittest.main()
