"""Gateway for Kocom Wallpad."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Literal, cast

from homeassistant.components.climate.const import PRESET_AWAY, HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import restore_state
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import const
from .const import (
    BOOTSTRAP_REQUERY_INTERVAL,
    CMD_CONFIRM_TIMEOUT,
    CONF_CUTOFF_RELEASE_AFTER_LIGHT,
    DOMAIN,
    IDLE_GAP_SEC,
    LOGGER,
    RECV_POLL_SEC,
    SEND_RETRY_GAP,
    SEND_RETRY_MAX,
    THERMOSTAT_REFRESH_INTERVAL,
    THERMOSTAT_STALE_AFTER,
    DeviceType,
    SubType,
    thermostat_waits,
)
from .controller import (
    KocomController,
    PacketFrame,
    ThermostatFrameKind,
    ThermostatSettings,
)
from .models import DeviceKey, DeviceState
from .transport import AsyncConnection


def _sequence_packet(packet: bytes, previous: bytes | None) -> bytes:
    if len(packet) != const.PACKET_LEN:
        return packet
    sequence = 0xBC
    if previous is not None and len(previous) == const.PACKET_LEN and previous[4:18] == packet[4:18]:
        sequence = previous[3] + 1
    body = packet[2:3] + bytes((sequence,)) + packet[4:18]
    return packet[:2] + body + bytes((sum(body) % 256,)) + packet[19:]


@dataclass(slots=True)
class _ThermostatWrite:
    """Track bus admission separately from a matching request acknowledgement."""

    packet: bytes
    started_at: float
    hold: Literal["answer", "report"] | None = "answer"
    query_acknowledged: bool = False
    command_ack: asyncio.Future[float] | None = None


@dataclass(slots=True)
class _CmdItem:
    key: DeviceKey
    action: str
    kwargs: dict
    connection_generation: int | None = None
    future: asyncio.Future[bool] = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    context: object | None = None
    query_intent: Literal["bootstrap", "refresh", "after_command"] = "bootstrap"
    query_waiter: _PendingWaiter | None = None
    bootstrap_writes: dict[int, _ThermostatWrite] | None = None
    # Identity of the pending thermostat restore this item belongs to.
    restore: int | None = None


@dataclass(slots=True)
class ThermostatBusStats:
    """Thermostat bus observations retained for an entry during this Home Assistant run."""

    ack_seen: bool = False
    retransmissions: int = 0
    missing_acks: int = 0
    ignored_queries: int = 0
    possible_reverts: int = 0
    late_query_reports: int = 0
    command_reverts: int = 0
    late_command_reports: int = 0
    missing_command_reports: int = 0


@dataclass(slots=True)
class _QueryObservation:
    timer: asyncio.TimerHandle
    transmission: _ThermostatWrite
    watch_late_report: bool
    written: bool = False
    late_report_at: float | None = None


class _PendingWaiter:

    __slots__ = ("future", "key", "predicate", "received_at", "request_long")

    def __init__(
        self, 
        key: DeviceKey,
        predicate: Callable[[DeviceState], bool],
        loop: asyncio.AbstractEventLoop,
        *,
        request_long: bool = False,
    ) -> None:
        self.key = key
        self.predicate = predicate
        self.future: asyncio.Future[DeviceState | Literal[False]] = loop.create_future()
        self.received_at: float | None = None
        self.request_long = request_long


@dataclass(slots=True)
class _CommandWatch:
    packet: bytes
    waiter: _PendingWaiter
    previous: ThermostatSettings
    deadline: float
    thermostat_acknowledged: bool = False
    confirmed_report: tuple[ThermostatSettings, bytes] | None = None
    wallpad_acknowledged: bool = False
    written: bool = False
    reverted: bool = False


def _describe_thermostat_settings(settings: ThermostatSettings) -> str:
    mode, preset, target = settings
    return (
        f"{'난방' if mode == HVACMode.HEAT else '꺼짐'}, "
        f"{'외출' if preset == PRESET_AWAY else '외출 해제'}, {target:g} °C"
    )


class EntityRegistry:
    """In-memory entity registry (for gateway internal use)."""

    def __init__(self) -> None:
        """Initialize the registry."""
        self._states: dict[tuple[int, int, int, int], DeviceState] = {}
        self._shadow: dict[tuple[int, int, int, int], DeviceState] = {}
        self.by_platform: dict[Platform, dict[str, DeviceState]] = {}

    def upsert(self, dev: DeviceState, allow_insert: bool = True) -> tuple[bool, bool]:
        k = dev.key.key
        old = self._states.get(k)
        is_new = old is None

        if is_new and not allow_insert:
            return False, False
        if is_new:
            self._states[k] = dev
            self.by_platform.setdefault(dev.platform, {})[dev.key.unique_id] = dev
            return True, True

        platform_changed = (old.platform != dev.platform)
        state_changed = (old.state != dev.state)
        attr_changed = (old.attribute != dev.attribute)
        changed = platform_changed or state_changed or attr_changed

        if changed:
            if platform_changed:
                self.by_platform.get(old.platform, {}).pop(old.key.unique_id, None)
            self.by_platform.setdefault(dev.platform, {})[dev.key.unique_id] = dev
            self._states[k] = dev
        return False, changed

    def get(self, key: DeviceKey, include_shadow: bool = False) -> DeviceState | None:
        dev = self._states.get(key.key)
        if dev is None and include_shadow:
            return self._shadow.get(key.key)
        return dev

    def promote(self, key: DeviceKey) -> bool:
        """shadow -> real promotion (becomes a target for entity creation)"""
        k = key.key
        dev = self._shadow.pop(k, None)
        if dev is None:
            return False
        self._states[k] = dev
        self.by_platform.setdefault(dev.platform, {})[dev.key.unique_id] = dev
        return True

    def all_by_platform(self, platform: Platform) -> list[DeviceState]:
        return list(self.by_platform.get(platform, {}).values())


class KocomGateway:
    """Connection/Receive Loop/Transmission Queue/Entity Registry Management Hub."""

    def __init__(
        self, 
        hass: HomeAssistant, 
        entry: ConfigEntry,
        host: str,
        port: int | None
    ) -> None:
        """Initialize the gateway."""
        self.hass = hass
        self.entry = entry
        self.device_registry_id: str | None = None
        self.host = host
        self.port = port
        self.ack_wait, self.report_wait, _ = thermostat_waits(getattr(entry, "data", None))
        self.conn = AsyncConnection(host=host, port=port)
        self.controller = KocomController(self)
        self.registry = EntityRegistry()
        self._tx_queue: asyncio.Queue[_CmdItem] = asyncio.Queue()
        self._task_reader: asyncio.Task | None = None
        self._task_sender: asyncio.Task | None = None
        self._task_freshness_queries: asyncio.Task | None = None
        self._primary_report_times: dict[tuple[int, int, int, int], float] = {}
        self._task_bootstrap_queries: asyncio.Task | None = None
        self._bootstrap_query_tasks: set[asyncio.Task] = set()
        self._pendings: list[_PendingWaiter] = []
        self._last_rx_monotonic: float = 0.0
        self._last_tx_monotonic: float = 0.0
        self._restore_mode: bool = False
        self._force_register_uid: str | None = None
        self._live_device_keys: set[tuple[int, int, int, int]] = set()
        self._active_item: _CmdItem | None = None
        self._stopping = False
        self._connection_available: bool = False
        self._connection_generation: int = 0
        self._bootstrap_scheduled_generation: int | None = None
        self._bootstrap_registry_keys: set[DeviceKey] = set()
        self.thermostat_bus_stats = ThermostatBusStats()
        self._last_thermostat_activity: float | None = None
        self._pending_reports: dict[tuple[int, bytes], asyncio.TimerHandle] = {}
        self._query_observations: dict[int, _QueryObservation] = {}
        self._thermostat_writes: dict[int, _ThermostatWrite] = {}
        self._after_command_queries: set[int] = set()
        self._command_watches: dict[int, _CommandWatch] = {}

    async def async_start(self) -> None:
        self._stopping = False
        LOGGER.info("게이트웨이를 시작합니다: %s:%s", self.host, self.port or "")
        await self.conn.open()
        self._last_rx_monotonic = self.conn.idle_since()
        self._last_tx_monotonic = self.conn.idle_since()
        self._task_reader = asyncio.create_task(self._read_loop())
        self._task_sender = asyncio.create_task(self._sender_loop())
        self._sync_connection_availability()
        self._task_freshness_queries = asyncio.create_task(self._async_freshness_queries())

    async def async_stop(self, event: Event | None = None) -> None:
        self._stopping = True
        self._clear_thermostat_bus()
        self.controller.clear_change_record()
        LOGGER.info("게이트웨이를 종료합니다: %s:%s", self.host, self.port or "")
        if self._task_reader:
            self._task_reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task_reader
        if self._task_freshness_queries:
            self._task_freshness_queries.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task_freshness_queries
            self._task_freshness_queries = None
        await self._cancel_bootstrap_queries()
        if self._task_sender:
            self._task_sender.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task_sender
        self._resolve_pending(False)
        self._resolve_queued(False)
        await self.conn.close()

    def is_idle(self) -> bool:
        return self.conn.idle_since() >= IDLE_GAP_SEC

    def on_thermostat_frame(
        self, kind: ThermostatFrameKind, frame: PacketFrame
    ) -> tuple[float, bool] | Literal[True] | None:
        """Observe a live bus frame and identify new reports and owned command ACKs."""
        if self._stopping or not self.conn._is_connected():
            return None
        loop = asyncio.get_running_loop()
        now = loop.time()
        room = frame.dev_room
        stats = self.thermostat_bus_stats

        matched_command_ack = False
        transmission = self._thermostat_writes.get(room)
        if transmission is not None:
            if kind == "report":
                transmission.hold = None
            elif kind == "thermostat_ack":
                matched_command_ack = self._observe_thermostat_answer(transmission, frame, now)

        if kind in ("report", "wallpad_query"):
            self._observe_query_frame(kind, frame, now)
        if kind in ("wallpad_command", "wallpad_ack") or (
            kind == "thermostat_ack" and frame.command == 0x00
        ):
            self._observe_command_frame(kind, frame, now)

        if kind == "report" and frame.raw[3] & 0x0F != 0x0C:
            stats.retransmissions += 1
            LOGGER.debug("난방 %d번 방 상태 보고 재전송 (누적 %d회)", room, stats.retransmissions)

        if kind == "wallpad_ack" or (kind == "report" and stats.ack_seen):
            self._last_thermostat_activity = now
            # A frame may be processed before a due timer gets its turn.
            for key, timer in tuple(self._pending_reports.items()):
                if timer.when() <= now:
                    self._expire_report(key)
            key = (room, frame.payload)
            previous = self._pending_reports.pop(key, None)
            if previous is not None:
                previous.cancel()
            if kind == "wallpad_ack":
                stats.ack_seen = True
            else:
                self._pending_reports[key] = loop.call_at(
                    now + const.BUS_HOLD_SEC, self._expire_report, key
                )
                return now, previous is None
        return True if matched_command_ack else None

    def _observe_thermostat_answer(
        self, transmission: _ThermostatWrite, frame: PacketFrame, now: float
    ) -> bool:
        packet = transmission.packet
        if (
            len(packet) != const.PACKET_LEN
            or frame.packet_type != 0x0D
            or frame.dest != b"\x01\x00"
            or frame.src != packet[5:7]
            or frame.command != packet[9]
        ):
            return False
        same_sequence = frame.raw[3] & 0x0F == packet[3] & 0x0F
        if frame.command == 0x3A:
            if (
                transmission.hold == "answer" and now <= transmission.started_at + self.ack_wait
                and same_sequence and frame.payload == bytes(8)
            ):
                transmission.query_acknowledged = True
                transmission.hold = "report"
        else:
            transmission.hold = None
            ack = transmission.command_ack
            if ack is not None and same_sequence and frame.payload[:3] == packet[10:13]:
                if not ack.done():
                    ack.set_result(now)
                return True
        return False

    def _expire_report(self, key: tuple[int, bytes]) -> None:
        timer = self._pending_reports.pop(key)
        timer.cancel()
        if self._stopping or not self.conn._is_connected():
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if now < timer.when():
            self._pending_reports[key] = loop.call_at(timer.when(), self._expire_report, key)
            return
        room, payload = key
        stats = self.thermostat_bus_stats
        stats.missing_acks += 1
        LOGGER.warning("난방 %d번 방 월패드 확인 없음 (누적 %d회)", room, stats.missing_acks)
        self.controller.watch_thermostat_revert(room, payload, now + const.REVERT_WATCH_SEC)

    def on_possible_thermostat_revert(
        self, room: int, previous: ThermostatSettings, reported: ThermostatSettings
    ) -> None:
        stats = self.thermostat_bus_stats
        stats.possible_reverts += 1
        LOGGER.warning(
            "난방 %d번 방 취소 의심: 보고한 설정 %s, 이전 설정 %s (누적 %d회)",
            room, _describe_thermostat_settings(reported), _describe_thermostat_settings(previous),
            stats.possible_reverts,
        )

    def _log_command_revert(
        self, room: int, commanded: ThermostatSettings, reported: ThermostatSettings
    ) -> None:
        stats = self.thermostat_bus_stats
        stats.command_reverts += 1
        LOGGER.warning(
            "난방 %d번 방 명령 후 되돌림: 명령 설정 %s, 보고 설정 %s (누적 %d회)",
            room, _describe_thermostat_settings(commanded), _describe_thermostat_settings(reported),
            stats.command_reverts,
        )

    def _observe_command_frame(self, kind: ThermostatFrameKind, frame: PacketFrame, now: float) -> None:
        room = frame.dev_room
        watch = self._command_watches.get(room)
        if watch is not None and now >= watch.deadline:
            del self._command_watches[room]
            watch = None
        if kind == "wallpad_ack":
            if (
                watch is not None
                and watch.confirmed_report is not None
                and frame.payload == watch.confirmed_report[1]
            ):
                watch.wallpad_acknowledged = True
            return
        if watch is not None:
            if kind == "wallpad_command" and frame.raw == watch.packet:
                return
            if kind == "thermostat_ack" and frame.payload[:3] == watch.packet[10:13]:
                watch.thermostat_acknowledged = True
                return
            del self._command_watches[room]
        self._end_late_query_report(room)

    @staticmethod
    def _thermostat_settings(dev: DeviceState | None) -> ThermostatSettings | None:
        if dev is None or not isinstance(dev.state, dict):
            return None
        mode = dev.state.get("hvac_mode")
        preset = dev.state.get("preset_mode")
        target = dev.state.get("target_temp")
        if mode in (HVACMode.HEAT, HVACMode.OFF) and isinstance(preset, str) and isinstance(target, (int, float)):
            return cast(HVACMode, mode), preset, target
        return None

    def _observe_command_report(self, dev: DeviceState) -> None:
        room = dev.key.room_index
        watch = self._command_watches.get(room)
        if watch is None:
            return
        if asyncio.get_running_loop().time() >= watch.deadline:
            del self._command_watches[room]
            return
        raw = getattr(dev, "_packet", None)
        if not isinstance(raw, bytes) or len(raw) != const.PACKET_LEN or raw[3] & 0x0F != 0x0C:
            return
        settings = self._thermostat_settings(dev)
        if settings is None:
            return
        if (confirmed := watch.confirmed_report) is None:
            # The live state has already hit the waiter, even during send().
            future = watch.waiter.future
            if future.done() and not future.cancelled() and future.result() is dev:
                if settings == watch.previous:
                    del self._command_watches[room]
                else:
                    watch.confirmed_report = (settings, PacketFrame(raw).payload)
        elif settings != confirmed[0]:
            del self._command_watches[room]
            if watch.thermostat_acknowledged and watch.wallpad_acknowledged and settings == watch.previous:
                watch.reverted = True
                if watch.written:
                    self._log_command_revert(room, confirmed[0], settings)

    def _discard_query_observation(self, room: int) -> None:
        if (observation := self._query_observations.pop(room, None)) is not None:
            observation.timer.cancel()

    def _end_late_query_report(self, room: int) -> None:
        if (observation := self._query_observations.get(room)) is not None:
            observation.watch_late_report = False

    def _observe_query_frame(self, kind: ThermostatFrameKind, frame: PacketFrame, now: float) -> None:
        room = frame.dev_room
        observation = self._query_observations.get(room)
        if observation is None or observation.late_report_at is not None:
            return
        elapsed = now - observation.transmission.started_at
        if now >= observation.timer.when():
            self._finish_query_observation(room)
        elif kind == "wallpad_query":
            if elapsed < CMD_CONFIRM_TIMEOUT:
                self._discard_query_observation(room)
            else:
                self._end_late_query_report(room)
        elif kind == "report":
            if elapsed > CMD_CONFIRM_TIMEOUT and observation.watch_late_report:
                # Defer logging if the receive task ran before send() settled.
                observation.late_report_at = now
                observation.timer.cancel()
                self._finish_query_observation(room)
            else:
                self._discard_query_observation(room)

    def _log_late_query_report(self, room: int, started_at: float, arrived_at: float) -> None:
        self._discard_query_observation(room)
        self.thermostat_bus_stats.late_query_reports += 1
        LOGGER.debug("난방 %d번 방 조회 응답 지연 (%.0f ms)", room, (arrived_at - started_at) * 1000)

    def _finish_query_observation(self, room: int) -> None:
        observation = self._query_observations[room]
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._stopping or not self.conn._is_connected():
            self._discard_query_observation(room)
        elif observation.late_report_at is not None:
            if observation.written:
                self._log_late_query_report(room, observation.transmission.started_at, observation.late_report_at)
        elif now < observation.timer.when():
            observation.timer = loop.call_at(
                observation.timer.when(), self._finish_query_observation, room
            )
        elif not observation.transmission.query_acknowledged:
            self._discard_query_observation(room)
        elif observation.written:
            stats = self.thermostat_bus_stats
            stats.ignored_queries += 1
            LOGGER.debug("난방 %d번 방 조회 무시 (누적 %d회)", room, stats.ignored_queries)
            self._discard_query_observation(room)

    def _clear_thermostat_bus(self) -> None:
        for timer in self._pending_reports.values():
            timer.cancel()
        for observation in self._query_observations.values():
            observation.timer.cancel()
        self._pending_reports.clear()
        self._query_observations.clear()
        self._thermostat_writes.clear()
        self._after_command_queries.clear()
        self._command_watches.clear()
        self._last_thermostat_activity = None

    async def _read_loop(self) -> None:
        try:
            LOGGER.debug("수신 작업을 시작합니다")
            while True:
                if not self.conn._is_connected():
                    self._sync_connection_availability()
                    await self.conn.open()
                    self._sync_connection_availability()
                    if not self.conn._is_connected():
                        await asyncio.sleep(5)
                    continue
                chunk = await self.conn.recv(512, RECV_POLL_SEC)
                if chunk:
                    self._last_rx_monotonic = asyncio.get_running_loop().time()
                    self.controller.feed(chunk)
                elif not self.conn._is_connected():
                    self._sync_connection_availability()
        except asyncio.CancelledError:
            LOGGER.debug("수신 작업이 취소되었습니다")
            raise

    async def async_send_action(
        self,
        key: DeviceKey,
        action: str,
        *,
        context: object | None = None,
        **kwargs,
    ) -> bool:
        if key.device_type == DeviceType.ELEVATOR and action != "turn_on":
            return False
        item = _CmdItem(
            key=key, action=action, kwargs=kwargs, context=context,
            connection_generation=self._connection_generation,
        )
        return await self._async_queue_item(item)

    async def _async_send_status_query(
        self,
        key: DeviceKey,
        connection_generation: int,
        *,
        intent: Literal["bootstrap", "refresh"] = "bootstrap",
        waiter: _PendingWaiter | None = None,
        bootstrap_writes: dict[int, _ThermostatWrite] | None = None,
    ) -> bool:
        item = _CmdItem(
            key=key,
            action="status_query",
            kwargs={},
            connection_generation=connection_generation,
            query_intent=intent,
            query_waiter=waiter,
            bootstrap_writes=bootstrap_writes,
        )
        return await self._async_queue_item(item)

    def _queue_after_command_query(self, command: _CmdItem) -> None:
        room = command.key.room_index
        if command.connection_generation == self._connection_generation:
            if room in self._after_command_queries:
                return
            self._after_command_queries.add(room)
        self._tx_queue.put_nowait(_CmdItem(
            key=command.key,
            action="status_query",
            kwargs={},
            connection_generation=command.connection_generation,
            query_intent="after_command",
        ))

    def queue_thermostat_restore(self, key: DeviceKey, target: float, restore: int) -> None:
        """Queue one restore set_temperature without awaiting its result."""
        item = _CmdItem(
            key=key,
            action="set_temperature",
            kwargs={"target_temp": target},
            connection_generation=self._connection_generation,
            restore=restore,
        )
        self._tx_queue.put_nowait(item)

    async def _async_queue_item(self, item: _CmdItem) -> bool:
        await self._tx_queue.put(item)
        try:
            res = await item.future   # 워커가 set_result(True/False)
            return bool(res)
        except asyncio.CancelledError:
            # 정지 중이라면 False로 정리
            if not item.future.done():
                item.future.set_result(False)
            raise

    def on_device_state(self, dev: DeviceState) -> None:  
        is_live = not self._restore_mode and self.conn._is_connected()
        is_primary_report = is_live and self._is_primary_thermostat(dev)
        if is_primary_report:
            self._primary_report_times[dev.key.key] = monotonic()
        availability_changed = False
        if is_live and dev.key.key not in self._live_device_keys:
            self._live_device_keys.add(dev.key.key)
            availability_changed = True
        allow_insert = True
        if dev.key.device_type in (DeviceType.LIGHT, DeviceType.OUTLET):
            allow_insert = bool(getattr(dev, "_is_register", True))
            if getattr(self, "_force_register_uid", None) == dev.key.unique_id:
                allow_insert = True

        is_new, changed = self.registry.upsert(dev, allow_insert=allow_insert)
        if is_new:
            LOGGER.info("새 기기를 발견하여 등록합니다: %s", dev.key)
            async_dispatcher_send(
                self.hass,
                self.async_signal_new_device(dev.platform),
                [dev],
            )
        else:
            is_live_thermostat_report = (
                is_live
                and dev.key.device_type == DeviceType.THERMOSTAT
                and dev.key.sub_type == SubType.NONE
                and dev.platform == Platform.CLIMATE
            )
            if changed or availability_changed or is_live_thermostat_report:
                LOGGER.debug("기기 상태를 갱신합니다: %s", dev.key)
                async_dispatcher_send(
                    self.hass,
                    self.async_signal_device_updated(dev.key.unique_id),
                    dev,
                )
        if is_live:
            self._notify_pendings(dev)
            if is_primary_report:
                self._observe_command_report(dev)

    def is_device_available(self, key: DeviceKey) -> bool:
        """A restored state is display-only until a live packet confirms it."""
        return self.is_transport_available() and self.is_device_state_confirmed(key)

    def is_transport_available(self) -> bool:
        """Return whether the gateway can currently send a confirmed command."""
        return self.conn._is_connected()

    def is_device_state_confirmed(self, key: DeviceKey) -> bool:
        """Return whether this device reported state in the current connection."""
        return key.key in self._live_device_keys

    def _sync_connection_availability(self) -> None:
        """Refresh existing entities only when connection availability changes."""
        connected = self.conn._is_connected()
        if connected == self._connection_available:
            return
        self._connection_generation += 1
        self._resolve_pending(False)
        self._clear_thermostat_bus()
        self.controller.clear_change_record()
        if self._connection_available and not connected:
            # A new socket session must receive a fresh physical report before
            # any restored or previously-live entity is considered available.
            self._live_device_keys.clear()
            self._primary_report_times.clear()
            self._cancel_bootstrap_queries_soon()
        self._connection_available = connected
        if connected:
            self._schedule_bootstrap_queries()
        for platform_states in self.registry.by_platform.values():
            for dev in platform_states.values():
                async_dispatcher_send(
                    self.hass,
                    self.async_signal_device_updated(dev.key.unique_id),
                    dev,
                )

    @staticmethod
    def _is_primary_thermostat(dev: DeviceState) -> bool:
        key = dev.key
        return (
            dev.platform == Platform.CLIMATE
            and key.device_type == DeviceType.THERMOSTAT
            and key.device_index == 0
            and key.sub_type == SubType.NONE
            and 0x00 <= key.room_index <= 0xFE
        )

    def _is_stale_thermostat(self, key: DeviceKey) -> bool:
        dev = self.registry.get(key)
        received = self._primary_report_times.get(key.key)
        return (
            dev is not None
            and self._is_primary_thermostat(dev)
            and self.is_device_state_confirmed(key)
            and received is not None
            and monotonic() - received >= THERMOSTAT_STALE_AFTER
        )

    async def _async_refresh_stale_thermostats(self) -> None:
        """Queue one read for each stale confirmed primary in this connection."""
        generation = self._connection_generation
        for dev in self.registry.all_by_platform(Platform.CLIMATE):
            if not self._is_bootstrap_session(generation):
                return
            if self._is_stale_thermostat(dev.key):
                await self._async_send_status_query(dev.key, generation, intent="refresh")

    async def _async_freshness_queries(self) -> None:
        """Sweep sequentially without holding the sender for a response."""
        while True:
            await asyncio.sleep(THERMOSTAT_REFRESH_INTERVAL)
            await self._async_refresh_stale_thermostats()

    def _schedule_bootstrap_queries(self) -> None:
        """Start one query task per socket session for every known primary thermostat."""
        generation = self._connection_generation
        if self._bootstrap_scheduled_generation == generation:
            return
        if self._task_sender is None or not self.conn._is_connected():
            return
        keys_by_identity = {
            key.key: key
            for key in self._bootstrap_registry_keys
        }
        for dev in self.registry.all_by_platform(Platform.CLIMATE):
            key = dev.key
            if (
                key.device_type == DeviceType.THERMOSTAT
                and key.device_index == 0
                and key.sub_type == SubType.NONE
                and 0x00 <= key.room_index <= 0xFE
            ):
                keys_by_identity[key.key] = key
        keys = [keys_by_identity[identity] for identity in sorted(keys_by_identity)]
        if keys:
            self._bootstrap_scheduled_generation = generation
            task = asyncio.create_task(
                self._async_bootstrap_queries(keys, generation)
            )
            self._task_bootstrap_queries = task
            self._bootstrap_query_tasks.add(task)
            task.add_done_callback(self._bootstrap_query_tasks.discard)

    async def _async_bootstrap_queries(
        self,
        keys: list[DeviceKey],
        connection_generation: int,
    ) -> None:
        """Ask every known room for its state until its own live report arrives.

        The first round asks each unknown room. The remaining rapid rounds
        retransmit unacknowledged requests. After that, each unknown room
        gets a new query every BOOTSTRAP_REQUERY_INTERVAL seconds.
        """
        rapid_writes: dict[int, _ThermostatWrite] = {}
        try:
            for attempt in range(1, SEND_RETRY_MAX + 1):
                if attempt > 1:
                    await asyncio.sleep(SEND_RETRY_GAP)
                if not await self._async_bootstrap_round(
                    keys, connection_generation, attempt, rapid_writes
                ):
                    return
            while True:
                await asyncio.sleep(BOOTSTRAP_REQUERY_INTERVAL)
                if not await self._async_bootstrap_round(
                    keys, connection_generation, None
                ):
                    return
        finally:
            if self._task_bootstrap_queries is asyncio.current_task():
                self._task_bootstrap_queries = None

    def _is_bootstrap_session(self, connection_generation: int) -> bool:
        return (
            self.conn._is_connected()
            and connection_generation == self._connection_generation
        )

    async def _async_bootstrap_round(
        self,
        keys: list[DeviceKey],
        connection_generation: int,
        attempt: int | None,
        rapid_writes: dict[int, _ThermostatWrite] | None = None,
    ) -> bool:
        """Try each unanswered room once; return whether any room is still unknown."""
        pending = False
        for key in keys:
            if not self._is_bootstrap_session(connection_generation):
                return False
            if self.is_device_state_confirmed(key):
                continue
            if rapid_writes is not None:
                previous = rapid_writes.get(key.room_index)
                if previous is not None and previous.query_acknowledged:
                    pending = True
                    continue
            if attempt is None:
                LOGGER.debug("상태가 확인되지 않은 난방에 다시 조회합니다: %s", key)
            elif attempt > 1:
                LOGGER.debug(
                    "상태 조회를 재시도합니다: %s (시도 %d/%d)",
                    key,
                    attempt,
                    SEND_RETRY_MAX,
                )
            if not await self._async_query_until_answered(key, connection_generation, rapid_writes):
                pending = True
        return pending and self._is_bootstrap_session(connection_generation)

    async def _async_query_until_answered(
        self,
        key: DeviceKey,
        connection_generation: int,
        rapid_writes: dict[int, _ThermostatWrite] | None = None,
    ) -> bool:
        """Send one status query, then wait for the room's own live report.

        The wait happens here, after the sender has settled the query item, so
        the shared sender queue is never held by it.
        """
        # The sender registers this only after admission, just before writing.
        waiter = _PendingWaiter(key, lambda _dev: True, asyncio.get_running_loop())
        try:
            if await self._async_send_status_query(
                key, connection_generation, waiter=waiter, bootstrap_writes=rapid_writes
            ):
                with contextlib.suppress(asyncio.TimeoutError):
                    await self._wait_for_confirmation(waiter, self.report_wait)
        finally:
            if waiter in self._pendings:
                self._pendings.remove(waiter)
        return self.is_device_state_confirmed(key)

    def _cancel_bootstrap_queries_soon(self) -> None:
        task = self._task_bootstrap_queries
        self._task_bootstrap_queries = None
        if task and not task.done():
            task.cancel()

    async def _cancel_bootstrap_queries(self) -> None:
        self._cancel_bootstrap_queries_soon()
        tasks = tuple(self._bootstrap_query_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bootstrap_query_tasks.clear()
        self._task_bootstrap_queries = None

    @callback
    def async_signal_new_device(self, platform: Platform) -> str:
        return f"{DOMAIN}_new_{platform.value}_{self.host}"

    @callback
    def async_signal_device_updated(self, unique_id: str) -> str:
        return f"{DOMAIN}_updated_{unique_id}"

    def get_devices_from_platform(self, platform: Platform) -> list[DeviceState]:
        return self.registry.all_by_platform(platform)

    async def _async_put_entity_dispatch_packet(self, entity_id: str) -> None:
        store = restore_state.async_get(self.hass)
        get_stored_state = getattr(store, "async_get_stored_state", None)
        if callable(get_stored_state):
            state = cast("restore_state.StoredState | None", get_stored_state(entity_id))
        else:
            # Core 2026.11 no longer declares last_states; older Cores reach this branch.
            state = cast("restore_state.StoredState | None", cast(Any, store).last_states.get(entity_id))
        if not (state and state.extra_data):
            return
        packet = state.extra_data.as_dict().get("packet")
        if not packet:
            return
        ent_reg = er.async_get(self.hass)
        ent_entry = ent_reg.async_get(entity_id)
        if ent_entry and ent_entry.unique_id:
            self._force_register_uid = ent_entry.unique_id.split(":")[0]
        LOGGER.debug("복원 상태의 패킷: %s", packet)
        self.controller._dispatch_packet(bytes.fromhex(packet))
        self._force_register_uid = None
        device_storage = state.extra_data.as_dict().get("device_storage", {})
        LOGGER.debug("복원 상태의 device_storage: %s", device_storage)
        self.controller._device_storage = device_storage

    async def async_get_entity_registry(self) -> None:
        self._restore_mode = True
        try:
            entity_registry = er.async_get(self.hass)
            entities = er.async_entries_for_config_entry(entity_registry, self.entry.entry_id)
            self._bootstrap_registry_keys.clear()
            for entity in entities:
                key = self._bootstrap_key_from_entity_entry(entity)
                if key is not None:
                    self._bootstrap_registry_keys.add(key)
                await self._async_put_entity_dispatch_packet(entity.entity_id)
        finally:
            self._restore_mode = False

    @staticmethod
    def _bootstrap_key_from_entity_entry(entity: object) -> DeviceKey | None:
        """Parse an exact primary thermostat key from a climate registry entry."""
        entity_id = getattr(entity, "entity_id", "")
        if not isinstance(entity_id, str):
            return None
        domain, separator, object_id = entity_id.partition(".")
        if domain != Platform.CLIMATE.value or separator != "." or not object_id:
            return None

        unique_id = getattr(entity, "unique_id", "")
        if not isinstance(unique_id, str):
            return None
        prefix, separator, host = unique_id.partition(":")
        if separator != ":" or not host:
            return None
        if not prefix.startswith("5-") or not prefix.endswith("_0-0"):
            return None
        room_text = prefix[2:-4]
        if (
            not room_text
            or len(room_text) > 3
            or not room_text.isascii()
            or not room_text.isdigit()
            or (len(room_text) > 1 and room_text.startswith("0"))
        ):
            return None
        room = int(room_text)
        if not 0x00 <= room <= 0xFE or prefix != f"5-{room}_0-0":
            return None
        return DeviceKey(DeviceType.THERMOSTAT, room, 0, SubType.NONE)

    def _notify_pendings(self, dev: DeviceState) -> None:
        if not self._pendings:
            return
        hit: list[_PendingWaiter] = []
        for p in self._pendings:
            if p.request_long and p.future.done():
                continue
            try:
                if p.key.key == dev.key.key and p.predicate(dev):
                    hit.append(p)
            except (AttributeError, KeyError, TypeError, ValueError):
                # predicate 내부 오류 방어
                continue
        if hit:
            for p in hit:
                if not p.future.done():
                    p.received_at = asyncio.get_running_loop().time()
                    p.future.set_result(dev)
                if p.request_long:
                    continue
                try:
                    self._pendings.remove(p)
                except ValueError:
                    pass

    def _register_confirmation(
        self,
        key: DeviceKey,
        predicate: Callable[[DeviceState], bool],
        *,
        request_long: bool = False,
    ) -> _PendingWaiter:
        waiter = _PendingWaiter(key, predicate, asyncio.get_running_loop(), request_long=request_long)
        self._pendings.append(waiter)
        return waiter

    async def _wait_for_confirmation(
        self,
        waiter: _PendingWaiter,
        timeout: float,
    ) -> DeviceState | Literal[False]:
        try:
            return await asyncio.wait_for(waiter.future, timeout=timeout)
        finally:
            # 타임아웃 등으로 끝났을 때 누수 방지
            if waiter in self._pendings:
                try:
                    self._pendings.remove(waiter)
                except ValueError:
                    pass

    def _resolve_pending(self, result: Literal[False]) -> None:
        for waiter in self._pendings:
            if not waiter.future.done():
                waiter.future.set_result(result)
        self._pendings.clear()

    def _resolve_queued(self, result: bool) -> None:
        if self._active_item is not None and not self._active_item.future.done():
            self._active_item.future.set_result(result)
        self._after_command_queries.clear()
        while True:
            try:
                item = self._tx_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not item.future.done():
                item.future.set_result(result)
            self._tx_queue.task_done()

    def _is_current_status_query(self, item: _CmdItem) -> bool:
        return (
            not item.future.done()
            and not self._stopping
            and self.conn._is_connected()
            and item.connection_generation == self._connection_generation
            and (
                item.query_intent == "after_command"
                or (item.query_intent == "refresh" and self._is_stale_thermostat(item.key))
                or (item.query_intent == "bootstrap" and not self.is_device_state_confirmed(item.key))
            )
        )

    def _is_current_restore(self, item: _CmdItem) -> bool:
        """Return whether a restore item may still be sent in this connection."""
        return (
            item.restore is not None
            and self.conn._is_connected()
            and item.connection_generation == self._connection_generation
            and self.is_device_state_confirmed(item.key)
            and self.controller.is_restore_pending(item.key.room_index, item.restore)
        )

    def _is_current_action(self, item: _CmdItem) -> bool:
        """Keep an ordinary command within its original caller and connection."""
        return (
            not item.future.done()
            and not self._stopping
            and self.conn._is_connected()
            and item.connection_generation == self._connection_generation
            and (item.restore is None or self._is_current_restore(item))
        )

    def _write_budget(self, query: bool = False) -> float:
        return (2.0 if query else 1.0) + self.report_wait

    async def _async_wait_to_write(
        self, eligible: Callable[[], bool], *, request_label: str, query: bool = False
    ) -> bool:
        """Wait for write admission within one budget, including any query gap."""
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        deadline = started_at + self._write_budget(query)
        while eligible():
            now = loop.time()
            last_activity = self._last_thermostat_activity
            if any(timer.when() > now for timer in self._pending_reports.values()):
                blocking_reason = "월패드 확인 대기"
            elif any(
                write.hold == "answer" and now < write.started_at + self.ack_wait
                for write in self._thermostat_writes.values()
            ):
                blocking_reason = "단말기 응답 대기"
            elif any(
                write.hold == "report" and now < write.started_at + self.report_wait
                for write in self._thermostat_writes.values()
            ):
                blocking_reason = "단말기 보고 대기"
            elif query and last_activity is not None and now < last_activity + const.REQUEST_GAP_AFTER_REPORT_SEC:
                blocking_reason = "조회 간격 대기"
            elif self.is_idle():
                return True
            else:
                blocking_reason = "버스 유휴 시간 부족"
            if now >= deadline:
                LOGGER.debug(
                    "송신 대기 시간 초과로 패킷 전송을 건너뜁니다 (%s, %.0f ms 대기, %s)",
                    request_label,
                    (now - started_at) * 1000,
                    blocking_reason,
                )
                return False
            await asyncio.sleep(0.01)
        return False

    async def _async_write_status_query(self, item: _CmdItem, packet: bytes) -> None:
        room = item.key.room_index
        rapid_writes = item.bootstrap_writes
        previous = rapid_writes.get(room) if rapid_writes is not None else None
        packet = _sequence_packet(packet, previous.packet if previous is not None else None)
        self.controller.note_transmitted(packet, item.context)
        self._discard_query_observation(room)
        self._command_watches.pop(room, None)
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        transmission = _ThermostatWrite(packet, started_at)
        self._thermostat_writes[room] = transmission
        if rapid_writes is not None:
            rapid_writes[room] = transmission
        observation = _QueryObservation(
            loop.call_at(started_at + self.report_wait, self._finish_query_observation, room),
            transmission,
            watch_late_report=self.thermostat_bus_stats.ack_seen,
        )
        self._query_observations[room] = observation
        try:
            await self.conn.send(packet)
            self._last_tx_monotonic = loop.time()
            observation.written = True
        finally:
            if not observation.written:
                transmission.query_acknowledged = False
                if self._thermostat_writes.get(room) is transmission:
                    del self._thermostat_writes[room]
            if self._query_observations.get(room) is observation:
                if not observation.written:
                    self._discard_query_observation(room)
                elif observation.late_report_at is not None or self._last_tx_monotonic >= observation.timer.when():
                    self._finish_query_observation(room)

    async def _async_write_command(self, item: _CmdItem, packet: bytes, waiter: _PendingWaiter) -> None:
        room = item.key.room_index
        generation = self._connection_generation
        watch = None
        if item.key.device_type == DeviceType.THERMOSTAT and 0x00 <= room <= 0xFE:
            self._end_late_query_report(room)
            self._command_watches.pop(room, None)
            if self.thermostat_bus_stats.ack_seen and self.is_device_state_confirmed(item.key):
                previous = self._thermostat_settings(self.registry.get(item.key))
                if previous is not None:
                    deadline = asyncio.get_running_loop().time() + const.REVERT_WATCH_SEC
                    watch = _CommandWatch(packet, waiter, previous, deadline)
                    self._command_watches[room] = watch
        try:
            await self.conn.send(packet)
        except BaseException:
            if watch is not None and self._command_watches.get(room) is watch:
                del self._command_watches[room]
            raise
        if watch is not None and generation == self._connection_generation and not self._stopping and self.conn._is_connected():
            watch.written = True
            if watch.reverted and watch.confirmed_report is not None:
                self._log_command_revert(room, watch.confirmed_report[0], watch.previous)

    @staticmethod
    def _log_unconfirmed_command(action: str, attempt: int) -> None:
        if attempt < SEND_RETRY_MAX:
            LOGGER.warning(
                "명령 '%s'의 응답을 확인하지 못했습니다 (시도 %d/%d). %.2f초 후 다시 시도합니다",
                action, attempt, SEND_RETRY_MAX, SEND_RETRY_GAP,
            )
        else:
            LOGGER.error("명령 '%s'이(가) %d회 시도 후 실패했습니다", action, SEND_RETRY_MAX)

    async def _async_send_thermostat_command(self, item: _CmdItem) -> bool:
        """Keep one confirmation waiter across writes and retry admission."""
        loop = asyncio.get_running_loop()
        room = item.key.room_index
        waiter: _PendingWaiter | None = None
        previous: bytes | None = None
        ack: asyncio.Future[float] | None = None
        transmission: _ThermostatWrite | None = None
        attempt = 0
        started_at = 0.0

        def eligible() -> bool:
            return (
                self._is_current_action(item)
                and (waiter is None or not waiter.future.done())
                and (ack is None or not ack.done())
            )

        def acknowledgement_time() -> float | None:
            if ack is not None and ack.done():
                arrived_at = ack.result()
                # Only an attempt with a retry still available can accept an ACK during admission.
                if attempt < SEND_RETRY_MAX or arrived_at <= started_at + self.ack_wait:
                    return arrived_at
            return None

        try:
            for next_attempt in range(1, SEND_RETRY_MAX + 1):
                if not eligible():
                    break
                LOGGER.debug("명령 '%s' 송신 전 유휴 상태를 최대 %.1f초 기다립니다", item.action, self._write_budget())
                if not await self._async_wait_to_write(eligible, request_label="제어 명령") or not eligible():
                    break
                try:
                    packet, predicate, _ = self.controller.generate_command(item.key, item.action, **item.kwargs)
                except (KeyError, RuntimeError, TypeError, ValueError):
                    LOGGER.exception("명령 패킷을 생성하지 못했습니다")
                    break
                if waiter is None:
                    waiter = self._register_confirmation(item.key, predicate, request_long=True)

                packet = _sequence_packet(packet, previous)
                previous = packet
                attempt = next_attempt
                self.controller.note_transmitted(packet, item.context)
                ack = loop.create_future()
                started_at = loop.time()
                transmission = _ThermostatWrite(packet, started_at, command_ack=ack)
                self._thermostat_writes[room] = transmission
                try:
                    await self._async_write_command(item, packet, waiter)
                except (OSError, RuntimeError, TimeoutError) as err:
                    if self._thermostat_writes.get(room) is transmission:
                        del self._thermostat_writes[room]
                    LOGGER.warning("송신에 실패했습니다 (시도 %d): %s", attempt, err)
                    if waiter.received_at is not None or acknowledgement_time() is not None:
                        return False
                else:
                    self._last_tx_monotonic = loop.time()
                    remaining = started_at + self.ack_wait - loop.time()
                    if not ack.done() and not waiter.future.done() and remaining > 0:
                        await asyncio.wait((ack, waiter.future), timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                    if waiter.future.done() or acknowledgement_time() is not None:
                        break
                    self._log_unconfirmed_command(item.action, attempt)
                if attempt < SEND_RETRY_MAX:
                    await asyncio.sleep(SEND_RETRY_GAP)

            if waiter is None:
                return False
            report_at = waiter.received_at
            ack_at = acknowledgement_time()
            if ack_at is not None and (report_at is None or ack_at < report_at):
                deadline = started_at + self.report_wait
                if not waiter.future.done() and loop.time() < deadline:
                    await asyncio.wait((waiter.future,), timeout=deadline - loop.time())
                report_at = waiter.received_at
                if report_at is None and (
                    self._stopping
                    or not self.conn._is_connected()
                    or item.connection_generation != self._connection_generation
                ):
                    return False
                if report_at is None or report_at > deadline:
                    stats = self.thermostat_bus_stats
                    stats.missing_command_reports += 1
                    LOGGER.warning(
                        "난방 %d번 방 명령 보고 없음, 상태를 조회합니다 (누적 %d회)",
                        room, stats.missing_command_reports,
                    )
                    self._queue_after_command_query(item)
                    return False
            if report_at is None:
                return False
            elapsed = report_at - started_at
            if elapsed > CMD_CONFIRM_TIMEOUT:
                self.thermostat_bus_stats.late_command_reports += 1
                LOGGER.debug("난방 %d번 방 명령 응답 지연 (%.0f ms)", room, elapsed * 1000)
            LOGGER.debug("명령 '%s' 확인 완료 (시도 %d).", item.action, attempt)
            return True
        except asyncio.CancelledError:
            if waiter is not None and (report_at := waiter.received_at) is not None and not item.future.done():
                ack_at = acknowledgement_time()
                item.future.set_result(
                    ack_at is None or report_at <= ack_at or report_at <= started_at + self.report_wait
                )
            raise
        finally:
            if transmission is not None:
                # A completed exchange no longer claims matching acknowledgements.
                transmission.command_ack = None
            if waiter is not None and waiter in self._pendings:
                self._pendings.remove(waiter)

    async def _async_cutoff_release(self, item: _CmdItem, generation: int) -> None:
        """Optionally supplement a confirmed light command in the serialized sender."""
        cutoff_key = DeviceKey(DeviceType.LIGHTCUTOFF, 255, 0, SubType.NONE)

        def eligible() -> bool:
            cutoff = self.registry.get(cutoff_key)
            return (
                item.key.device_type == DeviceType.LIGHT
                and item.key.room_index != 255
                and item.action in ("turn_on", "turn_off")
                and self.entry.data.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT) is True
                and not item.future.done()
                and not self._stopping
                and self.conn._is_connected()
                and self._connection_generation == generation
                and self.is_device_state_confirmed(cutoff_key)
                and cutoff is not None
                and cutoff.state is False
            )

        if not eligible():
            return
        await asyncio.sleep(1.0)
        if not await self._async_wait_to_write(eligible, request_label="일괄소등 해제"):
            return
        # This is the existing fork's model-specific recipe, not a status update.
        body = bytes((0x30, 0x9C, 0x00, 0x0E, 0xFF, 0x01, 0x00, 0x66)) + b"\xff" * 8
        packet = b"\xaa\x55" + body + bytes((sum(body) & 0xFF, 0x0D, 0x0D))
        try:
            self.controller.note_transmitted(packet, cutoff_release=True)
            await self.conn.send(packet)
            self._last_tx_monotonic = asyncio.get_running_loop().time()
        except (OSError, RuntimeError, TimeoutError) as err:
            LOGGER.warning("일괄소등 해제 추가 송신에 실패했습니다: %s", err)

    async def _sender_loop(self) -> None:
        LOGGER.debug("송신 작업을 시작합니다")
        try:
            while True:
                item = await self._tx_queue.get()
                self._active_item = item
                if item.query_intent == "after_command" and item.connection_generation == self._connection_generation:
                    self._after_command_queries.discard(item.key.room_index)
                acknowledged = False
                waiter: _PendingWaiter | None = None
                try:
                    if item is None or item.future.done():
                        continue

                    if item.action == "status_query":
                        success = False
                        if await self._async_wait_to_write(
                            lambda item=item: self._is_current_status_query(item),
                            request_label="상태 조회",
                            query=True,
                        ):
                            try:
                                packet, _, _ = self.controller.generate_command(
                                    item.key, item.action, **item.kwargs
                                )
                            except (KeyError, RuntimeError, TypeError, ValueError):
                                LOGGER.exception("상태 조회 패킷을 생성하지 못했습니다")
                                if not item.future.done():
                                    item.future.set_result(False)
                                continue
                            try:
                                if item.query_waiter is not None:
                                    self._pendings.append(item.query_waiter)
                                await self._async_write_status_query(item, packet)
                                success = True
                            except (OSError, RuntimeError, TimeoutError) as err:
                                LOGGER.warning("상태 조회 송신에 실패했습니다: %s", err)
                        if not item.future.done():
                            item.future.set_result(success)
                        continue

                    if item.key.device_type == DeviceType.THERMOSTAT and 0x00 <= item.key.room_index <= 0xFE:
                        success = await self._async_send_thermostat_command(item)
                        if not item.future.done():
                            item.future.set_result(success)
                        continue

                    success = False
                    previous: bytes | None = None
                    for attempt in range(1, SEND_RETRY_MAX + 1):
                        if not self._is_current_action(item):
                            break
                        LOGGER.debug("명령 '%s' 송신 전 유휴 상태를 최대 %.1f초 기다립니다", item.action, self._write_budget())
                        if not await self._async_wait_to_write(
                            lambda item=item: self._is_current_action(item),
                            request_label="제어 명령",
                        ):
                            break

                        # Refresh state-dependent bytes after admission on every attempt.
                        try:
                            packet, expect_predicate, timeout = self.controller.generate_command(
                                item.key, item.action, **item.kwargs
                            )
                        except (KeyError, RuntimeError, TypeError, ValueError):
                            LOGGER.exception("명령 패킷을 생성하지 못했습니다")
                            break

                        # Register before sending: a wallpad can acknowledge in
                        # the same event-loop turn as drain().
                        waiter = self._register_confirmation(item.key, expect_predicate)

                        # Note the transmission first: a reply can be read in the
                        # same turn; the note stays if the send then fails.
                        packet = _sequence_packet(packet, previous)
                        previous = packet
                        self.controller.note_transmitted(packet, item.context)
                        try:
                            await self._async_write_command(item, packet, waiter)
                        except asyncio.CancelledError:
                            if waiter in self._pendings:
                                self._pendings.remove(waiter)
                            raise
                        except (OSError, RuntimeError, TimeoutError) as err:
                            if waiter in self._pendings:
                                self._pendings.remove(waiter)
                            LOGGER.warning("송신에 실패했습니다 (시도 %d): %s", attempt, err)
                            if attempt < SEND_RETRY_MAX:
                                await asyncio.sleep(SEND_RETRY_GAP)
                                continue
                            break

                        self._last_tx_monotonic = asyncio.get_running_loop().time()

                        try:
                            confirmation = await self._wait_for_confirmation(waiter, timeout)
                            acknowledged = (
                                isinstance(confirmation, DeviceState)
                                and confirmation.key == item.key
                                and expect_predicate(confirmation)
                            )
                            if acknowledged:
                                LOGGER.debug(
                                    "명령 '%s' 확인 완료 (시도 %d).",
                                    item.action,
                                    attempt,
                                )
                            success = acknowledged
                            break
                        except asyncio.TimeoutError:
                            self._log_unconfirmed_command(item.action, attempt)
                            if attempt < SEND_RETRY_MAX:
                                await asyncio.sleep(SEND_RETRY_GAP)

                    if acknowledged and item.connection_generation is not None:
                        await self._async_cutoff_release(item, item.connection_generation)
                    if not item.future.done():
                        item.future.set_result(success)
                except asyncio.CancelledError:
                    if item is not None and not item.future.done():
                        if waiter is not None and waiter.future.done() and not waiter.future.cancelled():
                            confirmation = waiter.future.result()
                            acknowledged = (
                                isinstance(confirmation, DeviceState)
                                and confirmation.key == item.key
                                and waiter.predicate(confirmation)
                            )
                        item.future.set_result(acknowledged)
                    raise
                finally:
                    self._tx_queue.task_done()
                    if self._active_item is item:
                        self._active_item = None
        except asyncio.CancelledError:
            LOGGER.debug("송신 작업이 취소되었습니다")
            self._resolve_queued(False)
            raise
