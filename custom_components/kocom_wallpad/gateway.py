"""Gateway for Kocom Wallpad."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import isfinite
from time import monotonic
from typing import Any, Literal, cast

from homeassistant.components.climate.const import PRESET_AWAY, PRESET_NONE, HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event

from . import const
from .boiler import (
    HEATING_BEFORE_REPORT,
    POWER_BEFORE_REPORT,
    POWER_RISE_WATTS,
    TARGET_HOLD_CAP_SECONDS,
    TARGET_HOLD_SECONDS,
    BoilerObservation,
    boiler_sources,
)
from .const import (
    BOOTSTRAP_REQUERY_INTERVAL,
    CMD_CONFIRM_TIMEOUT,
    CONF_CONVERTER_ID,
    CONF_CUTOFF_RELEASE_AFTER_LIGHT,
    DEVICE_KIND_BY_TYPE,
    DOMAIN,
    ELEVATOR_CALL_POLL_TIMEOUT_SEC,
    IDLE_GAP_SEC,
    LOGGER,
    RECV_POLL_SEC,
    SEND_RETRY_GAP,
    SEND_RETRY_MAX,
    THERMOSTAT_REFRESH_INTERVAL,
    THERMOSTAT_STALE_AFTER,
    DeviceType,
    SubType,
    connected_devices,
    converter_name,
    converters,
    elevator_line,
    thermostat_waits,
)
from .controller import (
    KocomController,
    PacketFrame,
    ThermostatFrameKind,
    ThermostatSettings,
    elevator_states,
    normalize_ventil_modes,
)
from .functions import (
    async_store_converter,
    device_row,
    is_provided,
    row_device_type,
    stored_state,
)
from .models import DeviceKey, DeviceState
from .transport import AsyncConnection
from .virtual_gasvalve import VirtualGasValve, virtual_gasvalve_settings

# A dedicated queue item kind for the virtual gas valve's one-shot state report.
_VIRTUAL_GASVALVE_REPORT = "virtual_gasvalve_report"
_VIRTUAL_GASVALVE_KEY = DeviceKey(DeviceType.GASVALVE, 0, 0, SubType.NONE)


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
    prior_packets: tuple[bytes, ...] = ()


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
    boiler_observation: BoilerObservation | None = None
    target_preimage: ThermostatSettings | None = None
    target_superseded: bool = False
    elevator_panel: bool | None = None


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
    target_holds_started: int = 0
    target_holds_confirmed: int = 0
    target_holds_adopted: int = 0
    target_holds_expired: int = 0
    target_holds_superseded: int = 0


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
    owned_until: float
    thermostat_acknowledged: bool = False
    confirmed_report: tuple[ThermostatSettings, bytes] | None = None
    wallpad_acknowledged: bool = False
    written: bool = False
    reverted: bool = False
    item: _CmdItem | None = None
    transmission: _ThermostatWrite | None = None
    exact_ack_at: float | None = None
    exact_wallpad_ack: bool = False
    target_eligible: bool = False
    target_skip_logged: bool = False

    def disqualify_target(self) -> None:
        self.target_eligible = False
        if self.item is not None:
            # The raw report remains published across native attempts.
            self.item.target_superseded = True


@dataclass(slots=True)
class _TargetHold:
    key: DeviceKey
    previous: ThermostatSettings
    commanded_target: float
    owned_packets: tuple[bytes, ...]
    owned_until: float
    started_at: float
    until: datetime
    observation: BoilerObservation | None
    timer: asyncio.TimerHandle | None = None
    confirmed: bool = False

    def expired(self, now: float) -> bool:
        return self.timer is not None and now >= self.timer.when()


_TargetHoldEnd = Literal["adopted", "expired", "superseded", "connection"]
_OTHER_ROOM_NOT_IDLE = "다른 방이 난방을 요청했거나 상태가 확인되지 않음"
_NOT_HA_TARGET_RAISE = "Home Assistant가 올린 난방 희망온도가 아님"
_CURRENT_OUTSIDE_HOLD_RANGE = "현재 온도가 이전 희망온도 이상, 명령 온도 미만 범위를 벗어남"


def _is_exact_ack(frame: PacketFrame, packet: bytes) -> bool:
    return (
        len(packet) == const.PACKET_LEN
        and frame.raw[3] == (0xD0 | (packet[3] & 0x0F))
        and frame.dest == packet[7:9]
        and frame.src == packet[5:7]
        and frame.command == packet[9]
        and frame.payload[:3] == packet[10:13]
    )


def _temperature(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return value
    return None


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
        port: int | None,
        index: int = 0,
        converter_id: str | None = None,
    ) -> None:
        """Initialize the gateway."""
        self.hass = hass
        self.entry = entry
        self.index = index
        self.converter_id = converter_id
        settings = self.settings
        self._cutoff_release_enabled: bool = (
            isinstance(settings, Mapping) and settings.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT) is True
        )
        self.disabled_devices: set[str] = set()
        self.peers: tuple[KocomGateway, ...] = (self,)
        # Shared by the entry's converters: the one that carries each known device, by the device's unique id.
        # None stands for a device with a row that nothing carries at present.
        self.carriers: dict[str, KocomGateway | None] = {}
        self.platform_unsubs: list[Callable[[], None]] = []
        self._opening: asyncio.Task[bool] | None = None
        self.device_registry_id: str | None = None
        self.host = host
        self.port = port
        self.ack_wait, self.report_wait, _ = thermostat_waits(self.settings)
        self._connected_devices = frozenset(connected_devices(self.settings))
        self.elevator_line = elevator_line(self.settings)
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
        self._chunk_received_at: float | None = None
        self._last_tx_monotonic: float = 0.0
        self._elevator_call_polls: dict[int, tuple[asyncio.TimerHandle, bytes]] = {}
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
        self._unanswered_thermostat_queries: dict[int, tuple[float, int]] = {}
        self._pending_thermostat_query_room: int | None = None
        self._warned_thermostat_rooms: set[int] = set()
        self._thermostat_writes: dict[int, _ThermostatWrite] = {}
        self._after_command_queries: set[int] = set()
        self._command_watches: dict[int, _CommandWatch] = {}
        self._boiler_sources, _ = boiler_sources(self.settings)
        self._boiler_unsubscribe: Callable[[], None] | None = None
        self._boiler_freshness_timer: asyncio.TimerHandle | None = None
        self._target_holds: dict[int, _TargetHold] = {}
        self._target_hold_ends: dict[int, _TargetHoldEnd] = {}
        self.virtual_gasvalve: VirtualGasValve | None = None
        virtual_settings, virtual_problem = virtual_gasvalve_settings(self.settings)
        if virtual_settings is not None:
            self.virtual_gasvalve = VirtualGasValve(self, virtual_settings)
        elif virtual_problem is not None:
            LOGGER.warning("가스밸브 가상 단말기를 사용하지 않습니다: %s", virtual_problem)

    @property
    def settings(self) -> Mapping[str, Any]:
        data: Mapping[str, Any] = getattr(self.entry, "data", {})
        if self.converter_id is None:
            return data
        # By id: a deletion shifts the others before this converter's reload.
        return next((item for item in converters(data) if item[CONF_CONVERTER_ID] == self.converter_id), {})

    @property
    def name(self) -> str:
        """Return the name shown for this converter."""
        return converter_name(self.settings, self.index, self.hass.config.language)

    async def async_start(self) -> None:
        self._stopping = False
        LOGGER.info("게이트웨이를 시작합니다: %s:%s", self.host, self.port or "")
        if self.peers[0] is self:
            self._opening = asyncio.create_task(self.conn.open())
            try:
                await self._opening
            except asyncio.CancelledError:
                if not self._stopping:
                    raise
                return
            finally:
                self._opening = None
            if self._stopping:
                return
        self._last_rx_monotonic = self.conn.idle_since()
        self._last_tx_monotonic = self.conn.idle_since()
        self._task_reader = self.entry.async_create_background_task(
            self.hass, self._read_loop(), name=f"Kocom converter {self.index + 1} reader", eager_start=False
        )
        self._task_sender = self.entry.async_create_background_task(
            self.hass, self._sender_loop(), name=f"Kocom converter {self.index + 1} sender", eager_start=False
        )
        if self.virtual_gasvalve is not None:
            self.virtual_gasvalve.start()
        self._sync_connection_availability()
        self._task_freshness_queries = self.entry.async_create_background_task(
            self.hass, self._async_freshness_queries(), name=f"Kocom converter {self.index + 1} freshness", eager_start=False
        )
        if self._boiler_sources is not None:
            self._boiler_unsubscribe = async_track_state_change_event(
                self.hass, self._boiler_sources.entities, self._on_boiler_state_change
            )

    @staticmethod
    async def _async_end_task(task: asyncio.Task | None) -> None:
        """Cancel and join a task; one that had already failed must not stop the cleanup."""
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            LOGGER.exception("작업이 오류로 끝나 있었습니다")

    async def async_stop(self, event: Event | None = None) -> None:
        self._stopping = True
        await self._async_end_task(self._opening)
        for unsubscribe in self.platform_unsubs:
            unsubscribe()
        self.platform_unsubs.clear()
        self._cancel_elevator_call_polls()
        if self.virtual_gasvalve is not None:
            await self.virtual_gasvalve.async_stop()
        if self._boiler_unsubscribe is not None:
            self._boiler_unsubscribe()
            self._boiler_unsubscribe = None
        self._clear_thermostat_bus()
        self._warned_thermostat_rooms.clear()
        self.controller.clear_change_record()
        LOGGER.info("게이트웨이를 종료합니다: %s:%s", self.host, self.port or "")
        await self._async_end_task(self._task_reader)
        await self._async_end_task(self._task_freshness_queries)
        self._task_freshness_queries = None
        await self._cancel_bootstrap_queries()
        await self._async_end_task(self._task_sender)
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
            # A frame may be processed before a due timer gets its turn. State listeners run
            # inside earlier frames of a chunk and can take long, so its arrival decides.
            arrived = now if self._chunk_received_at is None else self._chunk_received_at
            for key, timer in tuple(self._pending_reports.items()):
                if timer.when() <= arrived:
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
                watch.exact_wallpad_ack |= frame.raw[3] == 0xDC
            return

        if self._boiler_sources is not None:
            transmission = self._thermostat_writes.get(room)
            hold = self._target_holds.get(room)
            packets: tuple[bytes, ...] = ()
            if (
                transmission is not None and transmission.command_ack is not None
                and now < transmission.started_at + const.REVERT_WATCH_SEC
            ):
                packets += (*transmission.prior_packets, transmission.packet)
            if watch is not None and now < watch.owned_until:
                packets += (watch.packet,)
                if watch.transmission is not None:
                    packets += watch.transmission.prior_packets
            if hold is not None and now < hold.owned_until:
                packets += hold.owned_packets
            owned = any(
                frame.raw == packet if kind == "wallpad_command" else _is_exact_ack(frame, packet)
                for packet in packets
            )
            if (
                kind == "thermostat_ack" and watch is not None and now < watch.owned_until
                and _is_exact_ack(frame, watch.packet)
            ):
                if watch.exact_ack_at is None:
                    watch.exact_ack_at = now
            self._invalidate_room_attribution(room)
            if not owned:
                self._override_target(room)

        if watch is not None:
            if now < watch.owned_until:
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

    def _observe_command_report(self, dev: DeviceState, *, before_dispatch: bool) -> None:
        room = dev.key.room_index
        watch = self._command_watches.get(room)
        expired = watch is not None and asyncio.get_running_loop().time() >= watch.deadline
        item = self._active_item
        if (
            item is not None and item.target_preimage is not None and item.key == dev.key
            and (watch is None or watch.item is not item or expired)
        ):
            # An untracked live report cannot be folded into this service's retry.
            item.target_superseded = True
        # Bind after the actual waiter hit and classify a later report before publishing it.
        if watch is None or before_dispatch != (watch.confirmed_report is not None):
            return
        raw = getattr(dev, "_packet", None)
        settings = self._thermostat_settings(dev)
        confirmed = watch.confirmed_report
        is_revert = (
            confirmed is not None and settings == watch.previous
            and watch.thermostat_acknowledged and watch.wallpad_acknowledged
        )
        if expired:
            if is_revert and isinstance(raw, bytes) and len(raw) == const.PACKET_LEN and raw[3] == 0xBC:
                self._log_target_hold_skipped(room, watch, "되돌림 보고가 감시 기한을 넘김", deduplicate=False)
            watch.disqualify_target()
            del self._command_watches[room]
            return
        if not isinstance(raw, bytes) or len(raw) != const.PACKET_LEN or settings is None:
            return
        if raw[3] & 0x0F != 0x0C:
            if confirmed is None or settings != confirmed[0]:
                if is_revert or watch.target_eligible:
                    self._log_target_hold_skipped(room, watch, "재전송된 상태 보고")
                watch.disqualify_target()
            return
        if raw[3] != 0xBC:
            if is_revert or watch.target_eligible:
                self._log_target_hold_skipped(room, watch, "일치하는 첫 상태 보고가 아님")
            watch.disqualify_target()
        if confirmed is None:
            future = watch.waiter.future
            if future.done() and not future.cancelled() and future.result() is dev:
                if settings == watch.previous:
                    del self._command_watches[room]
                else:
                    watch.confirmed_report = (settings, PacketFrame(raw).payload)
                    self._confirm_boiler_observation(watch, dev, settings)
            elif settings != watch.previous:
                if watch.target_eligible:
                    self._log_target_hold_skipped(room, watch, "명령과 일치하지 않는 상태 보고")
                watch.disqualify_target()
        elif settings != confirmed[0]:
            del self._command_watches[room]
            if is_revert:
                watch.reverted = True
                if watch.written:
                    self._log_command_revert(room, confirmed[0], settings)
                    self._maybe_hold_target(dev, watch, confirmed[0])
                else:
                    self._log_target_hold_skipped(room, watch, "명령 송신 처리 중", deduplicate=False)

    def _other_rooms_idle(self, room: int) -> bool:
        keys = self._bootstrap_registry_keys | {
            dev.key for dev in self.registry.all_by_platform(Platform.CLIMATE)
            if self._is_primary_thermostat(dev)
        }
        for key in keys:
            if key.room_index == room:
                continue
            dev = self.registry.get(key)
            settings = self._thermostat_settings(dev)
            if (
                dev is None or not isinstance(dev.state, dict) or settings is None
                or not self.is_device_state_confirmed(key)
            ):
                return False
            current = _temperature(dev.state.get("current_temp"))
            target = _temperature(settings[2])
            if current is None or target is None or (settings[0] == HVACMode.HEAT and current < target):
                return False
        return True

    def _pending_boiler_observations(self, *, published_at: datetime | None = None) -> dict[int, BoilerObservation]:
        now = asyncio.get_running_loop().time()
        observations = {
            room: watch.item.boiler_observation for room, watch in self._command_watches.items()
            if watch.item is not None and watch.item.boiler_observation is not None
            and now < watch.deadline
        }
        item = self._active_item
        if item is not None and item.boiler_observation is not None and self._is_current_action(item):
            room = item.key.room_index
            watch = self._command_watches.get(room)
            if room not in self._target_holds and (watch is None or watch.item is not item):
                observations.setdefault(room, item.boiler_observation)
        observations.update({
            room: hold.observation for room, hold in self._target_holds.items()
            if not hold.confirmed and hold.observation is not None and not hold.expired(now)
            and (published_at is None or published_at < hold.until)
        })
        return observations

    def _invalidate_room_attribution(self, room: int) -> None:
        for other, observation in self._pending_boiler_observations().items():
            if other != room:
                observation.invalidate("다른 방의 명령 또는 확인 응답을 받음")

    def _check_boiler_rooms(self, observations: dict[int, BoilerObservation]) -> None:
        for room, observation in observations.items():
            if observation.valid and not self._other_rooms_idle(room):
                observation.invalidate(_OTHER_ROOM_NOT_IDLE)

    def _confirm_boiler_observation(
        self, watch: _CommandWatch, dev: DeviceState, settings: ThermostatSettings
    ) -> None:
        if not watch.target_eligible:
            return
        assert isinstance(dev.state, dict) and watch.item is not None
        current = _temperature(dev.state.get("current_temp"))
        if settings[:2] != watch.previous[:2] or settings[2] <= watch.previous[2]:
            watch.target_eligible = False
            self._log_target_hold_skipped(dev.key.room_index, watch, _NOT_HA_TARGET_RAISE)
        elif current is None or not watch.previous[2] <= current < settings[2]:
            watch.target_eligible = False
            self._log_target_hold_skipped(dev.key.room_index, watch, _CURRENT_OUTSIDE_HOLD_RANGE)
        sources = self._boiler_sources
        observation = watch.item.boiler_observation
        if watch.target_eligible and observation is not None and sources is not None:
            now = datetime.now(UTC)
            snapshot = sources.snapshot(self.hass, now)
            if isinstance(snapshot, str):
                observation.invalidate(snapshot)
            elif snapshot[1]:
                observation.invalidate(HEATING_BEFORE_REPORT)
            elif snapshot[0] >= observation.threshold:
                observation.invalidate(POWER_BEFORE_REPORT)
            elif not self._other_rooms_idle(dev.key.room_index):
                observation.invalidate(_OTHER_ROOM_NOT_IDLE)
            observation.confirmed_at = now

    def _log_target_hold_skipped(
        self, room: int, watch: _CommandWatch, reason: str, *, deduplicate: bool = True,
    ) -> None:
        if self._boiler_sources is not None and (not deduplicate or not watch.target_skip_logged):
            watch.target_skip_logged = True
            LOGGER.debug("난방 %d번 방 희망온도 표시 유지 시작 안 함 (%s)", room, reason)

    def _maybe_hold_target(
        self, dev: DeviceState, watch: _CommandWatch, commanded: ThermostatSettings
    ) -> None:
        if self._boiler_sources is None:
            return
        room = dev.key.room_index
        item, transmission = watch.item, watch.transmission
        current = _temperature(dev.state.get("current_temp") if isinstance(dev.state, dict) else None)
        if not watch.target_eligible or item is None or transmission is None:
            reason = _NOT_HA_TARGET_RAISE
        elif self._stopping or self._connection_generation != item.connection_generation:
            reason = "게이트웨이가 종료 중이거나 연결이 바뀜"
        elif not self.is_device_available(dev.key):
            reason = "난방 단말기를 사용할 수 없음"
        elif item.future.done() and (item.future.cancelled() or not item.future.result()):
            reason = "명령이 실패함"
        elif (
            watch.exact_ack_at is None or not watch.exact_wallpad_ack
            or not transmission.started_at <= watch.exact_ack_at <= transmission.started_at + self.ack_wait
        ):
            reason = "대기 시간 내에 일치하는 명령 확인 응답을 받지 못함"
        elif (
            (report_at := watch.waiter.received_at) is None
            or not transmission.started_at <= report_at <= transmission.started_at + self.report_wait
        ):
            reason = "대기 시간 내에 일치하는 상태 보고를 받지 못함"
        elif current is None or not watch.previous[2] <= current < commanded[2]:
            reason = _CURRENT_OUTSIDE_HOLD_RANGE
        else:
            loop = asyncio.get_running_loop()
            started_at = loop.time()
            now = datetime.now(UTC)
            hold = _TargetHold(
                dev.key, watch.previous, commanded[2], (*transmission.prior_packets, watch.packet),
                watch.owned_until, started_at, now + timedelta(seconds=TARGET_HOLD_SECONDS),
                item.boiler_observation,
            )
            hold.timer = loop.call_at(started_at + TARGET_HOLD_SECONDS, self._expire_target_hold, room, hold)
            self._target_hold_ends.pop(room, None)
            self._target_holds[room] = hold
            self.thermostat_bus_stats.target_holds_started += 1
            self._corroborate_target_hold(room, hold, now)
            return
        self._log_target_hold_skipped(room, watch, reason)

    def _corroborate_target_hold(self, room: int, hold: _TargetHold, now: datetime) -> bool:
        sources = self._boiler_sources
        observation = hold.observation
        loop = asyncio.get_running_loop()
        if (
            hold.confirmed or hold.timer is None or sources is None or observation is None
            or hold.expired(loop.time()) or not self.is_device_available(hold.key)
        ):
            return False
        if not self._other_rooms_idle(room):
            observation.invalidate(_OTHER_ROOM_NOT_IDLE)
        if not observation.corroborated(sources, self.hass, now):
            return False
        hold.timer.cancel()
        hold.timer = loop.call_later(TARGET_HOLD_CAP_SECONDS, self._expire_target_hold, room, hold)
        hold.until = now + timedelta(seconds=TARGET_HOLD_CAP_SECONDS)
        hold.confirmed = True
        hold.observation = None
        self.thermostat_bus_stats.target_holds_confirmed += 1
        return True

    def _watch_boiler_freshness(self) -> None:
        self._boiler_freshness_timer = None
        sources = self._boiler_sources
        if sources is None:
            return
        pending = self._pending_boiler_observations()
        self._check_boiler_rooms(pending)
        observations = [observation for observation in pending.values() if observation.valid]
        if not observations:
            return
        remaining = sources.freshness_remaining(self.hass, datetime.now(UTC))
        if isinstance(remaining, str):
            for observation in observations:
                observation.invalidate(remaining)
            return
        self._boiler_freshness_timer = asyncio.get_running_loop().call_later(
            remaining, self._watch_boiler_freshness
        )

    @callback
    def _on_boiler_state_change(self, event: Event[EventStateChangedData]) -> None:
        sources = self._boiler_sources
        if sources is None or self._stopping or not self.conn._is_connected():
            return
        now = datetime.now(UTC)
        published_at = event.time_fired
        observations = self._pending_boiler_observations(published_at=published_at)
        self._check_boiler_rooms(observations)
        for room, observation in observations.items():
            observation.record(
                sources, self.hass, now, event.data["entity_id"],
                event.data["old_state"], event.data["new_state"], published_at=published_at,
            )
            hold = self._target_holds.get(room)
            if hold is not None and hold.observation is observation and self._corroborate_target_hold(room, hold, now):
                async_dispatcher_send(self.hass, self.async_signal_target_updated(hold.key.unique_id))

    def _expire_target_hold(self, room: int, hold: _TargetHold) -> None:
        if self._target_holds.get(room) is not hold or hold.timer is None:
            return
        loop = asyncio.get_running_loop()
        if loop.time() < hold.timer.when():
            hold.timer = loop.call_at(hold.timer.when(), self._expire_target_hold, room, hold)
            return
        if self._stopping or not self.is_transport_available():
            self._clear_target_hold(room, "connection")
        elif not self.is_device_state_confirmed(hold.key):
            self._clear_target_hold(room, "superseded")
        else:
            self._clear_target_hold(room, "expired", publish=True)

    def _clear_target_hold(self, room: int, reason: _TargetHoldEnd, *, publish: bool = False) -> None:
        hold = self._target_holds.pop(room, None)
        if hold is None:
            return
        if hold.timer is not None:
            hold.timer.cancel()
        if reason != "connection":
            self._target_hold_ends[room] = reason
        stats = self.thermostat_bus_stats
        detail = ""
        if reason == "adopted":
            stats.target_holds_adopted += 1
            end = "단말기가 희망온도를 채택함"
        elif reason == "expired":
            stats.target_holds_expired += 1
            end = "유지 시간 만료"
            if hold.observation is not None:
                detail = f", {hold.observation.expiry_detail()}"
        else:
            stats.target_holds_superseded += 1
            end = "연결이 바뀌거나 종료됨" if reason == "connection" else "다른 설정 또는 명령으로 종료"
        LOGGER.debug(
            "난방 %d번 방 희망온도 표시 유지 종료 (%s) %s, %.1f초%s",
            room, reason, end, asyncio.get_running_loop().time() - hold.started_at, detail,
        )
        if publish:
            async_dispatcher_send(self.hass, self.async_signal_target_updated(hold.key.unique_id))

    def _override_target(self, room: int) -> None:
        self._clear_target_hold(room, "superseded", publish=True)
        if (watch := self._command_watches.get(room)) is not None:
            if watch.target_eligible:
                self._log_target_hold_skipped(room, watch, "같은 방의 새 명령 또는 다른 확인 응답")
            watch.target_eligible = False
        item = self._active_item
        if item is not None and item.key.device_type == DeviceType.THERMOSTAT and item.key.room_index == room:
            # A retry of the same service must not undo a newer decision.
            item.target_superseded = True

    def held_target(self, dev: DeviceState, *, confirmed: bool = False) -> float | None:
        hold = self._target_holds.get(dev.key.room_index)
        if hold is not None and hold.key == dev.key and (not confirmed or hold.confirmed):
            return hold.commanded_target
        return None

    def target_hold_attributes(self, key: DeviceKey) -> dict[str, str]:
        room = key.room_index
        hold = self._target_holds.get(room)
        if hold is not None and hold.key == key:
            return {"target_hold": "confirmed" if hold.confirmed else "pending", "target_hold_until": hold.until.isoformat()}
        if (reason := self._target_hold_ends.get(room)) is not None:
            return {"target_hold_end": reason}
        return {}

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
        if self._boiler_freshness_timer is not None:
            self._boiler_freshness_timer.cancel()
            self._boiler_freshness_timer = None
        for timer in self._pending_reports.values():
            timer.cancel()
        for observation in self._query_observations.values():
            observation.timer.cancel()
        self._pending_reports.clear()
        self._query_observations.clear()
        self._unanswered_thermostat_queries.clear()
        self._pending_thermostat_query_room = None
        self._thermostat_writes.clear()
        self._after_command_queries.clear()
        self._command_watches.clear()
        for room in tuple(self._target_holds):
            self._clear_target_hold(room, "connection")
        self._target_hold_ends.clear()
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
                    self._chunk_received_at = self._last_rx_monotonic
                    try:
                        self.controller.feed(chunk)
                    finally:
                        self._chunk_received_at = None
                elif not self.conn._is_connected():
                    self._sync_connection_availability()
        except asyncio.CancelledError:
            LOGGER.debug("수신 작업이 취소되었습니다")
            raise

    def _is_device_selected(self, device_type: DeviceType) -> bool:
        return DEVICE_KIND_BY_TYPE.get(device_type) in self._connected_devices

    def can_use_elevator_up(self, key: DeviceKey) -> bool:
        if key.device_type != DeviceType.ELEVATOR or key.sub_type != SubType.UP or not self.controller.uses_panel_call(key):
            return False
        call_key = DeviceKey(DeviceType.ELEVATOR, key.room_index, 0, SubType.NONE)
        if self.converter_id is not None:
            return self.carries(call_key) and self.carries(key)
        return all(self.carriers.get(button.unique_id) in (None, self) for button in (call_key, key))

    async def async_send_action(
        self,
        key: DeviceKey,
        action: str,
        *,
        context: object | None = None,
        **kwargs,
    ) -> bool:
        if not self._is_device_selected(key.device_type):
            return False
        if key.device_type == DeviceType.ELEVATOR and (
            action != "press" or key.sub_type not in (SubType.NONE, SubType.UP)
            or (key.sub_type == SubType.NONE and self.converter_id is not None and not self.carries(key))
            or (key.sub_type == SubType.UP and not self.can_use_elevator_up(key))
        ):
            return False
        item = _CmdItem(
            key=key, action=action, kwargs=kwargs, context=context,
            connection_generation=self._connection_generation,
            elevator_panel=self.controller.uses_panel_call(key) if key.device_type == DeviceType.ELEVATOR else None,
        )
        if (
            self._boiler_sources is not None and key.device_type == DeviceType.THERMOSTAT
            and self._is_current_action(item) and self.is_device_state_confirmed(key)
        ):
            self._override_target(key.room_index)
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
        if not self._is_device_selected(key.device_type):
            return False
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
        # The sender already admitted the command for this same key.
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

    def queue_virtual_gasvalve_report(self) -> None:
        """Queue one stateless report item; the sender reads the valve state when it writes."""
        virtual = self.virtual_gasvalve
        if virtual is None or not virtual.active or self._stopping or not self.conn._is_connected():
            return
        self._tx_queue.put_nowait(_CmdItem(
            key=_VIRTUAL_GASVALVE_KEY,
            action=_VIRTUAL_GASVALVE_REPORT,
            kwargs={},
            connection_generation=self._connection_generation,
        ))

    async def _async_send_virtual_gasvalve_report(self, item: _CmdItem) -> bool:
        """Write one report after normal bus admission; no confirmation wait, no retry."""
        virtual = self.virtual_gasvalve

        def eligible() -> bool:
            return (
                virtual is not None
                and virtual.active
                and not item.future.done()
                and not self._stopping
                and self.conn._is_connected()
                and item.connection_generation == self._connection_generation
            )

        if virtual is None or not await self._async_wait_to_write(
            eligible, request_label="가스밸브 가상 단말기 보고", strict_deadline=True
        ):
            return False
        packet = virtual.take_report()
        if packet is None:
            return True
        try:
            await self.conn.send(packet)
        except (OSError, RuntimeError, TimeoutError) as err:
            LOGGER.warning("가스밸브 가상 단말기 상태 보고를 송신하지 못했습니다: %s", err)
            return False
        self._last_tx_monotonic = asyncio.get_running_loop().time()
        return True

    def queue_thermostat_restore(self, key: DeviceKey, target: float, restore: int) -> None:
        """Queue one restore set_temperature without awaiting its result."""
        # Only the carrier restores. With heating deselected, bootstrap scheduling and
        # the refresh sweep are skipped as well. Decoding still tracks bus activity.
        if not self.carries(key):
            return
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

    def refresh_device_state(self, key: DeviceKey) -> None:
        if (dev := self.registry.get(key)) is not None:
            async_dispatcher_send(self.hass, self.async_signal_device_updated(key.unique_id), dev)

    def on_device_state(self, dev: DeviceState, *, is_report: bool = True) -> None:
        """Take over a decoded state; one the integration made itself is no report and claims nothing."""
        if not self._is_device_selected(dev.key.device_type):
            LOGGER.debug("선택하지 않은 기기 유형의 상태를 무시합니다: %s", dev.key.device_type.name)
            return
        is_known = self.is_known(dev.key)
        if self._restore_mode and is_known and not self.carries(dev.key):
            # A stored packet can also hold devices that another converter carries.
            return
        if self._restore_mode and self.converter_id is not None and not is_known:
            # A saved frame may restore subtypes of its own slot, never discover adjacent slots.
            uid = self._force_register_uid
            same_slot = uid is not None and dev.key.unique_id.rpartition("-")[0] == uid.rpartition("-")[0]
            legacy_cutoff = dev.key.device_type == DeviceType.LIGHTCUTOFF and uid == "1-0_0-0"
            if not same_slot and not legacy_cutoff:
                return
        is_live = not self._restore_mode and self.conn._is_connected()
        is_primary_report = is_live and self._is_primary_thermostat(dev)
        if is_primary_report:
            if self._boiler_sources is not None:
                self._check_boiler_rooms(self._pending_boiler_observations())
            self._primary_report_times[dev.key.key] = monotonic()
        owns_call = True
        if dev.key.device_type == DeviceType.ELEVATOR and dev.key.sub_type == SubType.UP:
            call_key = DeviceKey(DeviceType.ELEVATOR, dev.key.room_index, 0, SubType.NONE)
            owns_call = self.carries(call_key) or (
                self.converter_id is None and self.carriers.get(call_key.unique_id) is None
            )
        availability_changed = False
        if owns_call and is_live and dev.key.key not in self._live_device_keys:
            self._live_device_keys.add(dev.key.key)
            availability_changed = True
        allow_insert = owns_call or is_known
        if dev.key.device_type in (DeviceType.LIGHT, DeviceType.OUTLET):
            allow_insert = bool(getattr(dev, "_is_register", True))
            if getattr(self, "_force_register_uid", None) == dev.key.unique_id or is_known:
                allow_insert = True

        is_new, changed = self.registry.upsert(dev, allow_insert=allow_insert)
        is_claimed = (
            owns_call and is_report and not self.carries(dev.key) and self.registry.get(dev.key) is not None
            and (not is_known or (is_live and self.may_carry(dev.key)))
        )
        if is_claimed:
            previous_carrier = self.carriers.get(dev.key.unique_id)
            self._claim(dev)
            if dev.key.device_type == DeviceType.ELEVATOR and dev.key.sub_type == SubType.NONE:
                up_key = DeviceKey(DeviceType.ELEVATOR, dev.key.room_index, 0, SubType.UP)
                if previous_carrier is not None and previous_carrier is not self:
                    previous_carrier.refresh_device_state(up_key)
                if self.carries(up_key):
                    self.refresh_device_state(up_key)
        if is_primary_report:
            if self._boiler_sources is not None:
                self._check_boiler_rooms(self._pending_boiler_observations())
            self._observe_command_report(dev, before_dispatch=True)
            room = dev.key.room_index
            hold = self._target_holds.get(room)
            if hold is not None:
                # This raw dispatch publishes the target and replaces the timer update.
                settings = self._thermostat_settings(dev)
                if hold.expired(self.hass.loop.time()):
                    self._clear_target_hold(room, "expired")
                elif settings != hold.previous:
                    adopted = settings == (*hold.previous[:2], hold.commanded_target)
                    self._clear_target_hold(room, "adopted" if adopted else "superseded")
        if is_new or is_claimed:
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
                self._observe_command_report(dev, before_dispatch=False)
                # Keep the diagnostic out of state publication and command confirmation.
                with contextlib.suppress(Exception):
                    room = dev.key.room_index
                    if self._pending_thermostat_query_room == room:
                        self._pending_thermostat_query_room = None
                    self._unanswered_thermostat_queries.pop(room, None)
                    if room in self._warned_thermostat_rooms:
                        self._warned_thermostat_rooms.remove(room)
                        # The controller still has to dispatch this frame's other states.
                        asyncio.get_running_loop().call_soon(self._log_thermostat_recovery, room)

    def _log_thermostat_recovery(self, room: int) -> None:
        with contextlib.suppress(Exception):
            LOGGER.warning("난방 %d번 방 상태 보고를 다시 받았습니다", room)

    def is_device_available(self, key: DeviceKey) -> bool:
        """A restored state is display-only until a live packet confirms it."""
        return self.is_transport_available() and self.is_device_state_confirmed(key)

    def is_transport_available(self) -> bool:
        """Return whether the gateway can currently send a confirmed command."""
        return self.conn._is_connected()

    def is_device_state_confirmed(self, key: DeviceKey) -> bool:
        """Return whether this device reported state in the current connection."""
        return key.key in self._live_device_keys

    def on_elevator_call_poll(self, room: int, raw: bytes) -> None:
        if (self._stopping or self._restore_mode or not self.conn._is_connected()
                or not self._is_device_selected(DeviceType.ELEVATOR)):
            return
        self.cancel_elevator_call_poll(room)
        timer = asyncio.get_running_loop().call_later(
            ELEVATOR_CALL_POLL_TIMEOUT_SEC, self._expire_elevator_call_poll, room
        )
        self._elevator_call_polls[room] = timer, raw

    def cancel_elevator_call_poll(self, room: int) -> None:
        pending = self._elevator_call_polls.pop(room, None)
        if pending:
            pending[0].cancel()

    def _cancel_elevator_call_polls(self) -> None:
        for timer, _ in self._elevator_call_polls.values():
            timer.cancel()
        self._elevator_call_polls.clear()

    def _expire_elevator_call_poll(self, room: int) -> None:
        timer, raw = self._elevator_call_polls.pop(room)
        if self._stopping or not self.conn._is_connected():
            return
        loop = asyncio.get_running_loop()
        if loop.time() < timer.when():
            # asyncio may run a timer up to one clock resolution early.
            timer = loop.call_at(timer.when(), self._expire_elevator_call_poll, room)
            self._elevator_call_polls[room] = timer, raw
            return
        # Silence ends only the call session. Preserve the poll for restoration.
        panel = self.controller.uses_panel_call(DeviceKey(DeviceType.ELEVATOR, room, 0, SubType.NONE))
        for dev in elevator_states(room, False, None, include_up=panel):
            dev._packet = raw
            self.on_device_state(dev, is_report=False)

    def _sync_connection_availability(self) -> None:
        """Refresh existing entities only when connection availability changes."""
        connected = self.conn._is_connected()
        if connected == self._connection_available:
            return
        self._connection_generation += 1
        self._cancel_elevator_call_polls()
        self._resolve_pending(False)
        self._clear_thermostat_bus()
        self.controller.clear_change_record()
        if self.virtual_gasvalve is not None:
            self.virtual_gasvalve.connection_changed()
        if self._connection_available and not connected:
            # A new socket session must receive a fresh physical report before
            # any restored or previously-live entity is considered available.
            self._live_device_keys.clear()
            self._primary_report_times.clear()
            self._cancel_bootstrap_queries_soon()
        self._connection_available = connected
        if connected:
            self._schedule_bootstrap_queries()
            self.queue_virtual_gasvalve_report()
        async_dispatcher_send(self.hass, self.async_signal_connection_updated())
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

    def _warn_overdue_thermostat_rooms(self) -> None:
        now = asyncio.get_running_loop().time()
        overdue = sorted(
            room
            for room, (first_write, count) in self._unanswered_thermostat_queries.items()
            if room not in self._warned_thermostat_rooms
            and count >= const.THERMOSTAT_UNANSWERED_MIN_QUERIES
            and now - first_write >= const.THERMOSTAT_UNANSWERED_AFTER
        )
        if overdue:
            LOGGER.warning(
                "난방 상태 보고 없음 (%s). 변환기, 버스, 난방 조절기 모두 원인일 수 있습니다. "
                "이 진단은 연결이나 상태 표시에 영향을 주지 않습니다.",
                ", ".join(f"{room}번 방" for room in overdue),
            )
            self._warned_thermostat_rooms.update(overdue)

    async def _async_refresh_stale_thermostats(self) -> None:
        """Queue one read for each stale confirmed primary in this connection."""
        if not self._is_device_selected(DeviceType.THERMOSTAT):
            return
        try:
            if self.conn._is_connected():
                self._warn_overdue_thermostat_rooms()
        except Exception:
            with contextlib.suppress(Exception):
                LOGGER.exception("난방 상태 보고 진단 중 오류가 발생했습니다")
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
        if not self._is_device_selected(DeviceType.THERMOSTAT):
            return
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
            task = self.entry.async_create_background_task(
                self.hass, self._async_bootstrap_queries(keys, generation), name=f"Kocom converter {self.index + 1} bootstrap", eager_start=False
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

    @property
    def _signal_scope(self) -> str:
        """Scope signals by the lasting id: an address may serve another entry later."""
        return self.converter_id or self.host

    @callback
    def async_signal_new_device(self, platform: Platform) -> str:
        return f"{DOMAIN}_new_{platform.value}_{self._signal_scope}"

    @callback
    def async_signal_device_updated(self, unique_id: str) -> str:
        return f"{DOMAIN}_updated_{self._signal_scope}_{unique_id}"

    def async_signal_target_updated(self, unique_id: str) -> str:
        return f"{DOMAIN}_target_updated_{self._signal_scope}_{unique_id}"

    def async_signal_connection_updated(self) -> str:
        return f"{DOMAIN}_connection_{self._signal_scope}"

    def get_devices_from_platform(self, platform: Platform) -> list[DeviceState]:
        return self.registry.all_by_platform(platform)

    def _restore_row(self, entity: er.RegistryEntry) -> tuple[datetime, dict[str, Any]] | None:
        from . import _entry_persistence

        state = stored_state(self.hass, entity.entity_id)
        if state and state.extra_data:
            data = state.extra_data.as_dict()
        elif state is None and entity.domain == Platform.BUTTON:
            seeds = _entry_persistence(self.hass, self.entry.entry_id).migrated_elevator_seeds
            data = seeds.pop(entity.entity_id, None)
        else:
            return None
        if not data:
            return None
        if "device_storage" in data:
            self.controller._device_storage = deepcopy(data["device_storage"])
            normalize_ventil_modes(self.controller._device_storage)
        if packet := data.get("packet"):
            self._force_register_uid = entity.unique_id.partition(":")[0] if entity.unique_id else None
            try:
                self.controller._dispatch_packet(bytes.fromhex(packet))
            finally:
                self._force_register_uid = None
        if "device_storage" in data:
            return (state.last_seen if state else datetime.min.replace(tzinfo=UTC), data["device_storage"])
        return None

    async def async_get_entity_registry(self) -> None:
        self._restore_mode = True
        try:
            entities = er.async_entries_for_config_entry(er.async_get(self.hass), self.entry.entry_id)
            # Preserve unrelated rows' positions when inferring the line from legacy packets.
            order = (SubType.NONE, SubType.UP, SubType.CALL, SubType.FLOOR, SubType.DIRECTION)
            ranks = {str(subtype.value): rank for rank, subtype in enumerate(order)}
            slots = [i for i, row in enumerate(entities) if row.unique_id and row_device_type(row) == DeviceType.ELEVATOR]
            ordered = sorted(
                (entities[i] for i in slots),
                key=lambda row: (
                    0 if row.disabled else 1,
                    ranks.get(row.unique_id.partition(":")[0].rpartition("-")[2], len(order)),
                ),
            )
            for i, row in zip(slots, ordered, strict=True):
                entities[i] = row
            self._bootstrap_registry_keys.clear()
            latest = latest_panel = None
            for entity in entities:
                if not self._restores(entity):
                    continue
                key = self._bootstrap_key_from_entity_entry(entity)
                if key is not None:
                    self._bootstrap_registry_keys.add(key)
                restored = self._restore_row(entity)
                if restored is None:
                    continue
                if latest is None or restored[0] > latest[0]:
                    latest = restored
                if "panel_elevators" in restored[1] and (latest_panel is None or restored[0] > latest_panel[0]):
                    latest_panel = restored
            if latest is not None:
                self.controller._device_storage = deepcopy(latest[1])
                normalize_ventil_modes(self.controller._device_storage)
            if latest_panel is not None:
                self.controller._panel_elevators = {
                    r for r in latest_panel[1]["panel_elevators"] if isinstance(r, int) and not isinstance(r, bool)
                }
                self.controller._device_storage["panel_elevators"] = sorted(self.controller._panel_elevators)
        finally:
            self._restore_mode = False

        for uid, carrier in self.carriers.items():
            if carrier is not self or not uid.startswith(f"{DeviceType.ELEVATOR.value}-"):
                continue
            room = uid.partition("-")[2].partition("_")[0]
            if len(room) <= 3 and room.isdecimal():
                key = DeviceKey(DeviceType.ELEVATOR, int(room), 0, SubType.NONE)
                if key.unique_id == uid and self.registry.get(key) is None:
                    self.registry.upsert(DeviceState(key, Platform.BUTTON, {}, False))

        # Restore UP only after the latest stored line has superseded stale packets.
        call_key = DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.NONE)
        up_key = DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.UP)
        if (
            self.carries(call_key) and self.controller.uses_panel_call(call_key)
            and (call_dev := self.registry.get(call_key)) is not None
        ):
            claim = self.carriers.get(up_key.unique_id) is None and up_key.unique_id not in self.disabled_devices
            if claim or (self.carries(up_key) and self.registry.get(up_key) is None):
                up_dev = DeviceState(up_key, Platform.BUTTON, {}, False)
                if hasattr(call_dev, "_packet"):
                    up_dev._packet = call_dev._packet
                if claim:
                    self._claim(up_dev)
                self.registry.upsert(up_dev)

        if any(peer.has_fixed_elevator for peer in self.peers):
            floor = DeviceState(DeviceKey(DeviceType.ELEVATOR, 0, 0, SubType.FLOOR), Platform.SENSOR, {}, None)
            for dev in [*elevator_states(0, None, None, include_up=self.elevator_line == "panel"), floor]:
                if dev.key.sub_type == SubType.UP and not self.carries(call_key):
                    continue
                if (
                    self.has_fixed_elevator and self.carriers.get(dev.key.unique_id) is None
                    and dev.key.unique_id not in self.disabled_devices
                ):
                    self._claim(dev)
                if self.carries(dev.key) and self.registry.get(dev.key) is None:
                    self.registry.upsert(dev)

    @property
    def has_fixed_elevator(self) -> bool:
        """Return whether the elevator can be called through this converter before it reports."""
        return self.elevator_line != "auto" and self._is_device_selected(DeviceType.ELEVATOR)

    def _restores(self, row: er.RegistryEntry) -> bool:
        """Return whether the row is the entity of a device that this converter carries."""
        return self.converter_id is None or (
            is_provided(row, self.entry) and self.carriers.get(row.unique_id.partition(":")[0]) is self
        )

    def is_known(self, key: DeviceKey) -> bool:
        """Return whether the entry already has this device, carried or not."""
        return key.unique_id in self.carriers

    def carries(self, key: DeviceKey) -> bool:
        """Return whether this converter carries the device and so may write to it by itself."""
        return self.carriers.get(key.unique_id) is self

    def may_carry(self, key: DeviceKey) -> bool:
        """Return whether this converter carries the device or a live report from it would make it the carrier."""
        carrier = self.carriers.get(key.unique_id)
        return carrier is self or (
            self._is_device_selected(key.device_type) and self.conn._is_connected()
            and (
                carrier is None or not carrier.is_device_state_confirmed(key)
                or (
                    key.device_type == DeviceType.ELEVATOR and key.sub_type == SubType.UP
                    and not carrier.carries(DeviceKey(DeviceType.ELEVATOR, key.room_index, 0, SubType.NONE))
                )
            )
        )

    def _claim(self, dev: DeviceState) -> None:
        """Become the carrier of a device, also in its entity row for the next start."""
        self.disabled_devices.discard(dev.key.unique_id)
        self.carriers[dev.key.unique_id] = self
        if self.converter_id is not None:
            row = device_row(self.hass, self.entry, dev.platform, dev.key.unique_id)
            if row is not None:
                async_store_converter(self.hass, row, self.converter_id)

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
            and self.carries(item.key)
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
            and self.carries(item.key)
            and self.controller.is_restore_pending(item.key.room_index, item.restore)
        )

    def _is_current_action(self, item: _CmdItem) -> bool:
        """Keep an ordinary command within its original caller and connection."""
        return (
            not item.future.done()
            and not self._stopping
            and self.conn._is_connected()
            and item.connection_generation == self._connection_generation
            and (item.elevator_panel is None or self.controller.uses_panel_call(item.key) == item.elevator_panel)
            and (
                item.key.device_type != DeviceType.ELEVATOR
                or (
                    self.can_use_elevator_up(item.key)
                    if item.key.sub_type == SubType.UP
                    else (self.converter_id is None or self.carries(item.key))
                )
            )
            and (item.restore is None or self._is_current_restore(item))
        )

    def _write_budget(self, query: bool = False) -> float:
        return (2.0 if query else 1.0) + self.report_wait

    async def _async_wait_to_write(
        self, eligible: Callable[[], bool], *, request_label: str, query: bool = False,
        strict_deadline: bool = False,
    ) -> bool:
        """Wait for write admission within one budget, including any query gap.

        With strict_deadline, idle admission is granted only before the deadline.
        """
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
            elif (not strict_deadline or now < deadline) and self.is_idle():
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
        # The sender drains one query at a time. A live report or reconnect can
        # invalidate this write without relying on the separate ACK observation.
        self._pending_thermostat_query_room = room
        try:
            await self.conn.send(packet)
            self._last_tx_monotonic = loop.time()
            observation.written = True
        finally:
            still_unanswered = self._pending_thermostat_query_room == room
            self._pending_thermostat_query_room = None
            if not observation.written:
                transmission.query_acknowledged = False
                if self._thermostat_writes.get(room) is transmission:
                    del self._thermostat_writes[room]
            if self._query_observations.get(room) is observation:
                if not observation.written:
                    self._discard_query_observation(room)
                elif observation.late_report_at is not None or self._last_tx_monotonic >= observation.timer.when():
                    self._finish_query_observation(room)

        with contextlib.suppress(Exception):
            if still_unanswered and self.conn._is_connected():
                first_write, count = self._unanswered_thermostat_queries.get(room, (started_at, 0))
                self._unanswered_thermostat_queries[room] = (first_write, count + 1)

    async def _async_write_command(self, item: _CmdItem, packet: bytes, waiter: _PendingWaiter) -> None:
        room = item.key.room_index
        generation = self._connection_generation
        watch = None
        if item.key.device_type == DeviceType.THERMOSTAT and 0x00 <= room <= 0xFE:
            self._end_late_query_report(room)
            prior_watch = self._command_watches.pop(room, None)
            if item.target_preimage is not None and (
                prior_watch is None or prior_watch.item is not item
                or asyncio.get_running_loop().time() >= prior_watch.owned_until
            ):
                item.target_superseded = True
            if self._boiler_sources is not None:
                self._clear_target_hold(room, "superseded", publish=True)
            if self.thermostat_bus_stats.ack_seen and self.is_device_state_confirmed(item.key):
                current = self.registry.get(item.key)
                previous = self._thermostat_settings(current)
                if previous is not None:
                    started_at = self._thermostat_writes[room].started_at
                    watch = _CommandWatch(
                        packet, waiter, previous, started_at + self.report_wait + 3.0,
                        started_at + const.REVERT_WATCH_SEC,
                    )
                    self._command_watches[room] = watch
                    if current is not None and self._is_primary_thermostat(current):
                        self._begin_target_watch(item, watch)
            if self._boiler_sources is not None:
                if item.target_preimage is not None and (watch is None or watch.item is not item):
                    item.target_superseded = True
                self._invalidate_room_attribution(room)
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

    def _begin_target_watch(self, item: _CmdItem, watch: _CommandWatch) -> None:
        sources = self._boiler_sources
        room = item.key.room_index
        transmission = self._thermostat_writes.get(room)
        if (
            sources is None or item.action != "set_temperature" or item.restore is not None
            or item.target_superseded or not isinstance(item.context, Context) or not self._is_current_action(item)
            or watch.previous[:2] != (HVACMode.HEAT, PRESET_NONE)
            or _temperature(watch.previous[2]) is None
            or transmission is None or transmission.packet != watch.packet
        ):
            return
        # Only the first native attempt can establish the service preimage.
        if transmission.prior_packets:
            if item.target_preimage != watch.previous:
                return
        else:
            item.target_preimage = watch.previous
        watch.item = item
        watch.transmission = transmission
        watch.target_eligible = True
        # Take one baseline before the first attempt, including when it is unusable.
        # A retry must not erase activity seen while the earlier attempt was on the bus.
        if item.boiler_observation is None:
            snapshot = sources.snapshot(self.hass, datetime.now(UTC))
            observation = BoilerObservation(threshold=0.0 if isinstance(snapshot, str) else snapshot[0] + POWER_RISE_WATTS)
            if isinstance(snapshot, str):
                observation.invalidate(f"보일러 기준 상태를 확인할 수 없음 ({snapshot})")
            elif snapshot[1]:
                observation.invalidate("보일러가 기준 상태에서 대기 중이 아님")
            elif not self._other_rooms_idle(room):
                observation.invalidate(_OTHER_ROOM_NOT_IDLE)
            elif any(other != room for other in self._pending_boiler_observations()):
                observation.invalidate("다른 방의 난방 시작을 확인 중")
            item.boiler_observation = observation
            if observation.valid and self._boiler_freshness_timer is None:
                self._watch_boiler_freshness()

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
                prior_packets = (
                    (*transmission.prior_packets, transmission.packet)
                    if self._boiler_sources is not None and transmission is not None else ()
                )
                transmission = _ThermostatWrite(packet, started_at, command_ack=ack, prior_packets=prior_packets)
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
                and self._cutoff_release_enabled
                and self.settings.get(CONF_CUTOFF_RELEASE_AFTER_LIGHT) is True
                and self.carries(item.key)
                and not item.future.done()
                and not self._stopping
                and self.conn._is_connected()
                and self._connection_generation == generation
                and self.is_device_state_confirmed(cutoff_key)
                and cutoff is not None
                and cutoff.state is False
                # The release recipe addresses the wallpad's own light line only.
                and not self.controller.cutoff_from_panel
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
                    if item.action == _VIRTUAL_GASVALVE_REPORT:
                        success = await self._async_send_virtual_gasvalve_report(item)
                        if not item.future.done():
                            item.future.set_result(success)
                        continue
                    if not self._is_device_selected(item.key.device_type):
                        item.future.set_result(False)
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
