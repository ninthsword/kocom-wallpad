"""Controller for Kocom Wallpad."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.climate.const import (
    FAN_LOW,
    PRESET_AWAY,
    PRESET_NONE,
    HVACMode,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.const import (
    PERCENTAGE,
    Platform,
    UnitOfDensity,
    UnitOfRatio,
    UnitOfTemperature,
)

from .const import (
    CHANGE_SOURCE_WINDOW_SEC,
    CMD_CONFIRM_TIMEOUT,
    DEFAULT_ACK_WAIT_SEC,
    DEFAULT_REPORT_WAIT_SEC,
    LOGGER,
    PACKET_LEN,
    PACKET_PREFIX,
    PACKET_SUFFIX,
    DeviceType,
    SubType,
)
from .models import (
    AIRCONDITIONER_FAN_MAP,
    AIRCONDITIONER_HVAC_MAP,
    DEVICE_TYPE_MAP,
    ELEVATOR_DIRECTION_MAP,
    ELEVATOR_DIRECTIONS,
    VENTILATION_PRESET_MAP,
    DeviceKey,
    DeviceState,
)

Predicate = Callable[[DeviceState], bool]
ThermostatSettings = tuple[HVACMode, str, float]
ThermostatFrameKind = Literal[
    "report", "wallpad_ack", "thermostat_ack", "wallpad_query", "wallpad_command"
]

REV_DT_MAP = {v: k for k, v in DEVICE_TYPE_MAP.items()}
REV_AC_HVAC_MAP = {v: k for k, v in AIRCONDITIONER_HVAC_MAP.items()}
REV_AC_FAN_MAP = {v: k for k, v in AIRCONDITIONER_FAN_MAP.items()}
REV_VENT_PRESET_MAP = {v: k for k, v in VENTILATION_PRESET_MAP.items()}


def normalize_ventil_modes(storage: dict[str, Any]) -> None:
    """Upgrade only discovered presets, leaving first discovery to the controller."""
    modes = storage.get("ventil_modes")
    if not isinstance(modes, list):
        return
    valid = []
    for mode in modes:
        if mode == "air purification":
            mode = "air_purification"
        if isinstance(mode, str) and mode in REV_VENT_PRESET_MAP and mode not in valid:
            valid.append(mode)
    if valid:
        storage["ventil_modes"] = valid
    else:
        del storage["ventil_modes"]


def elevator_states(room: int, active: bool | None, motion: str | None, *, include_up: bool = False) -> list[DeviceState]:
    """Keep call confirmation, call status and direction on the same report."""
    key = DeviceKey(DeviceType.ELEVATOR, room, 0, SubType.NONE)
    states = [DeviceState(key, Platform.BUTTON, {}, active)]
    if include_up and room == 0:
        states.append(DeviceState(replace(key, sub_type=SubType.UP), Platform.BUTTON, {}, active))
    return [*states,
        DeviceState(replace(key, sub_type=SubType.CALL), Platform.BINARY_SENSOR, {}, active),
        DeviceState(replace(key, sub_type=SubType.DIRECTION), Platform.SENSOR, {
            "device_class": SensorDeviceClass.ENUM, "options": list(ELEVATOR_DIRECTIONS),
        }, motion),
    ]


# An elevator can talk to the entrance panel instead of the wallpad. Room FF
# carries its calls and means room 0.
ENTRANCE_PANEL = b"\x54\x00"
PANEL_ELEVATOR_CALL = b"\x44\xff"
ALL_LIGHTS = b"\x0e\xff"


@dataclass(slots=True, frozen=True)
class PacketFrame:
    """Packet frame."""
    raw: bytes

    @property
    def packet_type(self) -> int:
        return (self.raw[3] >> 4) & 0x0F

    @property
    def dest(self) -> bytes:
        return self.raw[5:7]

    @property
    def src(self) -> bytes:
        return self.raw[7:9]

    @property
    def command(self) -> int:
        return self.raw[9]

    @property
    def payload(self) -> bytes:
        return self.raw[10:18]

    @property
    def checksum(self) -> int:
        return self.raw[18]

    @property
    def peer(self) -> tuple[int, int]:
        if self.dest[0] == 0x01:
            return (self.src[0], self.src[1])
        elif self.src[0] == 0x01:
            return (self.dest[0], self.dest[1])
        for panel, device in ((self.dest, self.src), (self.src, self.dest)):
            if panel == ENTRANCE_PANEL and device[0] == 0x44:
                return (0x44, 0 if device == PANEL_ELEVATOR_CALL else device[1])
            if panel == ENTRANCE_PANEL and device == ALL_LIGHTS:
                return (0x0E, 0xFF)
        return (0, 0)

    @property
    def is_from_or_to_panel(self) -> bool:
        return ENTRANCE_PANEL in (self.dest, self.src)

    @property
    def dev_type(self) -> DeviceType:
        dev_type = DEVICE_TYPE_MAP.get(self.peer[0], None)
        if dev_type is None:
            LOGGER.debug("알 수 없는 기기 유형입니다: code=%s, raw=%s", hex(self.peer[0]), self.raw.hex())
            dev_type = DeviceType.UNKNOWN
        return dev_type

    @property
    def dev_room(self) -> int:
        return self.peer[1]


@dataclass(slots=True)
class _RevertCandidate:
    payload: bytes
    previous: ThermostatSettings
    reported: ThermostatSettings
    watch_until: float | None = None


class KocomController:
    """Controller for Kocom Wallpad."""

    def __init__(self, gateway) -> None:
        """Initialize the controller."""
        self.gateway = gateway
        self._rx_buf = bytearray()
        self._device_storage: dict[str, Any] = {}
        # Change-source record per primary thermostat room, for the current
        # connection only: previous live settings, the latest command frame
        # (time, transmitted by the integration, its context) and the latest
        # status query time.  It only labels changes; it never sets state.
        self._thermo_settings: dict[int, ThermostatSettings] = {}
        self._thermo_commands: dict[int, tuple[float, bool, object | None]] = {}
        self._thermo_transmissions: dict[int, tuple[float, bytes, object | None]] = {}
        self._thermo_queries: dict[int, float] = {}
        self._thermo_attempts: defaultdict[int, deque[tuple[float, bytes]]] = defaultdict(deque)
        # A different setting or a command supersedes the room's current candidate.
        self._revert_candidates: dict[int, _RevertCandidate] = {}
        self._change_sequence = 0
        self._cutoff_release_echo: bytes | None = None
        # Form of the latest cutoff report; the registry keeps an older packet when the state is equal.
        self.cutoff_from_panel = False
        self._warned_peers: set[tuple[bytes, bytes]] = set()
        # Rooms whose latest elevator state frame came from the entrance panel line.
        self._panel_elevators: set[int] = set()
        # Home target per primary thermostat room: the target of its latest
        # live heat-mode report with preset none.  A pending restore (after a
        # wallpad exit from away) is (identity, exit setting), this connection only.
        self._home_targets: dict[int, float] = {}
        self._pending_restores: dict[int, tuple[int, ThermostatSettings]] = {}
        self._restore_sequence = 0

    @staticmethod
    def _thermostat_request(frame: PacketFrame) -> tuple[int, int] | None:
        """Return (room, command) of a thermostat command or status query frame."""
        if (
            frame.packet_type == 0x0B
            and frame.dest[0] == 0x36
            and 0x00 <= frame.dest[1] <= 0xFE
            and frame.src == b"\x01\x00"
            and frame.command in (0x00, 0x3A)
        ):
            return frame.dest[1], frame.command
        return None

    def _note_request(self, frame: PacketFrame, transmitted: bool, context: object | None) -> None:
        request = self._thermostat_request(frame)
        if request is None:
            return
        room, command = request
        now = time.monotonic()
        if command == 0x00:
            if transmitted:
                self._recent_attempts(room, now).append((now, frame.payload[:3]))
                self._thermo_transmissions[room] = (now, frame.raw, context)
            elif (previous := self._thermo_transmissions.get(room)) is not None and frame.raw != previous[1]:
                del self._thermo_transmissions[room]
            self._note_command(room, now, transmitted, context)
            if not transmitted and 0xBC <= frame.raw[3] <= 0xBF and not getattr(self.gateway, "_restore_mode", False):
                self._notify_thermostat_frame("wallpad_command", frame)
        else:
            self._thermo_queries[room] = now
            if not transmitted and not getattr(self.gateway, "_restore_mode", False):
                self._notify_thermostat_frame("wallpad_query", frame)

    def _note_command(self, room: int, now: float, transmitted: bool, context: object | None) -> None:
        self._thermo_commands[room] = (now, transmitted, context)
        if not getattr(self.gateway, "_restore_mode", False):
            self._revert_candidates.pop(room, None)

    def _recent_attempts(self, room: int, now: float) -> deque[tuple[float, bytes]]:
        attempts = self._thermo_attempts[room]
        window = max(CHANGE_SOURCE_WINDOW_SEC, getattr(self.gateway, "ack_wait", DEFAULT_ACK_WAIT_SEC))
        while attempts and now - attempts[0][0] > window:
            attempts.popleft()
        return attempts

    def _notify_thermostat_frame(
        self, kind: ThermostatFrameKind, frame: PacketFrame
    ) -> tuple[float, bool] | Literal[True] | None:
        if (notify := getattr(self.gateway, "on_thermostat_frame", None)) is not None:
            return notify(kind, frame)
        return None

    def _note_thermostat_ack(self, frame: PacketFrame) -> None:
        matched_command_ack = self._notify_thermostat_frame("thermostat_ack", frame) is True
        if frame.command == 0x00 and not matched_command_ack:
            room = frame.dev_room
            now = time.monotonic()
            payload = frame.payload[:3]
            if not any(attempt == payload for _, attempt in self._recent_attempts(room, now)):
                self._thermo_transmissions.pop(room, None)
                self._note_command(room, now, False, None)

    def _note_report_for_revert(
        self, frame: PacketFrame, previous: ThermostatSettings | None, settings: ThermostatSettings
    ) -> None:
        observation = self._notify_thermostat_frame("report", frame)
        if not isinstance(observation, tuple):
            return
        now, new_pending = observation
        room = frame.dev_room
        candidate = self._revert_candidates.get(room)
        if candidate is not None:
            deadline = candidate.watch_until
            if settings != candidate.reported or (deadline is not None and now >= deadline):
                del self._revert_candidates[room]
                if deadline is not None and now < deadline and settings == candidate.previous:
                    self.gateway.on_possible_thermostat_revert(room, candidate.previous, candidate.reported)
        if new_pending and previous is not None and previous != settings:
            self._revert_candidates[room] = _RevertCandidate(frame.payload, previous, settings)

    def watch_thermostat_revert(self, room: int, payload: bytes, deadline: float) -> None:
        """Watch a changed report that expired without a matching wallpad acknowledgement."""
        candidate = self._revert_candidates.get(room)
        if candidate is not None and candidate.payload == payload and candidate.watch_until is None:
            candidate.watch_until = deadline

    def note_transmitted(
        self, packet: bytes, context: object | None = None, *, cutoff_release: bool = False
    ) -> None:
        """Note a frame the gateway is about to transmit, for change labels."""
        if cutoff_release:
            self._cutoff_release_echo = packet
        if len(packet) == PACKET_LEN:
            self._note_request(PacketFrame(packet), True, context)

    def clear_change_record(self) -> None:
        """Forget previous live settings and frame windows (new connection)."""
        self._rx_buf.clear()
        self._cutoff_release_echo = None
        self._thermo_settings.clear()
        self._thermo_commands.clear()
        self._thermo_transmissions.clear()
        self._thermo_queries.clear()
        self._thermo_attempts.clear()
        self._revert_candidates.clear()
        self._pending_restores.clear()

    @staticmethod
    def _home_target_value(value: Any) -> float | None:
        """Return a whole-degree target within 5..40, otherwise None."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        target = float(value)
        if not target.is_integer() or not 5 <= target <= 40:
            return None
        return target

    def home_target(self, room: int) -> float | None:
        """Return the room's home target, or None when it is unknown."""
        return self._home_targets.get(room)

    def restore_home_target(self, room: int, value: Any) -> None:
        """Use a value from the room's own thermostat snapshot until a live one."""
        target = self._home_target_value(value)
        if target is not None and room not in self._home_targets:
            self._home_targets[room] = target

    def is_restore_pending(self, room: int, restore: int) -> bool:
        """Return whether this restore is still pending and the room still shows its exit setting."""
        pending = self._pending_restores.get(room)
        return (
            pending is not None
            and pending[0] == restore
            and self._thermo_settings.get(room) == pending[1]
        )

    def _note_home_setting(
        self,
        key: DeviceKey,
        previous: ThermostatSettings | None,
        settings: ThermostatSettings,
        label: dict[str, Any] | None,
    ) -> None:
        """Update the home target from a live report, or start a restore after an exit."""
        room = key.room_index
        pending = self._pending_restores.get(room)
        if pending is not None:
            if settings == pending[1]:
                return
            del self._pending_restores[room]
        mode, preset, target = settings
        # The exit decision uses the home target as it was before this report,
        # and the triggering report never updates it.
        home = self._home_targets.get(room)
        if (
            previous is not None
            and previous[1] == PRESET_AWAY
            and preset == PRESET_NONE
            and label is not None
            and label["source"] != "integration"
            and mode == HVACMode.HEAT
            and home is not None
            and target != home
        ):
            self._restore_sequence += 1
            self._pending_restores[room] = (self._restore_sequence, settings)
            self.gateway.queue_thermostat_restore(key, home, self._restore_sequence)
            return
        if mode == HVACMode.HEAT and preset == PRESET_NONE:
            value = self._home_target_value(target)
            if value is not None:
                self._home_targets[room] = value

    def _change_label(self, room: int, settings: ThermostatSettings) -> dict[str, Any] | None:
        previous = self._thermo_settings.get(room)
        self._thermo_settings[room] = settings
        if previous is None or previous == settings:
            return None
        now = time.monotonic()
        context = None
        command = self._thermo_commands.get(room)
        query = self._thermo_queries.get(room)
        if command is not None and now - command[0] <= CHANGE_SOURCE_WINDOW_SEC:
            source = "integration" if command[1] else "wallpad"
            if command[1]:
                context = command[2]
        elif query is not None and now - query <= CHANGE_SOURCE_WINDOW_SEC:
            source = "unknown"
        else:
            source = "device"
        if (transmission := self._thermo_transmissions.get(room)) is not None:
            sent_at, packet, sent_context = transmission
            report_wait = getattr(self.gateway, "report_wait", DEFAULT_REPORT_WAIT_SEC)
            if CHANGE_SOURCE_WINDOW_SEC < now - sent_at <= report_wait:
                mode, preset, target = self._decode_thermostat_settings(packet[10:13])
                if settings[:2] == (mode, preset) and (preset == PRESET_AWAY or settings[2] == target):
                    source = "integration"
                    context = sent_context
        changes: dict[str, dict[str, Any]] = {}
        old_mode, old_preset, old_target = previous
        new_mode, new_preset, new_target = settings
        if old_target != new_target:
            changes["target_temperature"] = {"old": old_target, "new": new_target}
        if old_mode != new_mode:
            changes["hvac_mode"] = {"old": str(old_mode), "new": str(new_mode)}
        if old_preset != new_preset:
            changes["preset_mode"] = {"old": str(old_preset), "new": str(new_preset)}
        self._change_sequence += 1
        return {
            "sequence": self._change_sequence,
            "source": source,
            "changes": changes,
            "context": context,
        }

    @staticmethod
    def _checksum(buf: bytes) -> int:
        return sum(buf) % 256

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._rx_buf.extend(chunk)
        for pkt in self._split_buf():
            LOGGER.debug("패킷을 수신했습니다: raw=%s", pkt.hex())
            try:
                self._dispatch_packet(pkt)
            except Exception:
                LOGGER.exception("수신 패킷을 처리하지 못했습니다: raw=%s", pkt.hex())

    def _split_buf(self) -> list[bytes]:
        packets: list[bytes] = []
        buf = self._rx_buf
        while True:
            start = buf.find(PACKET_PREFIX)
            if start < 0:
                # Keep a trailing partial prefix for the next transport chunk.
                keep = 0
                for size in range(1, len(PACKET_PREFIX)):
                    if buf.endswith(PACKET_PREFIX[:size]):
                        keep = size
                del buf[:len(buf) - keep]
                break
            if start > 0:
                del buf[:start]
            if len(buf) < PACKET_LEN:
                # 더 받을 때까지 대기
                break
            # 고정 길이 확인 후 서픽스 검사
            candidate = bytes(buf[:PACKET_LEN])
            if not candidate.endswith(PACKET_SUFFIX):
                # 한 바이트 밀어서 재탐색 (프레이밍 어긋남 복구)
                del buf[0]
                continue
            packets.append(candidate)
            del buf[:PACKET_LEN]
        return packets

    def _dispatch_packet(self, packet: bytes) -> None:
        frame = PacketFrame(packet)
        if self._checksum(packet[2:18]) != frame.checksum:
            LOGGER.debug("패킷 체크섬이 올바르지 않습니다: raw=%s", frame.raw.hex())
            return

        if packet == self._cutoff_release_echo:
            return

        # While selected, the virtual gas valve takes every wallpad frame to 2C rr,
        # ahead of the echo filter; restored packets never reach it.
        virtual = getattr(self.gateway, "virtual_gasvalve", None)
        if virtual is not None and frame.dest[0] == 0x2C and frame.src == b"\x01\x00":
            if not getattr(self.gateway, "_restore_mode", False):
                virtual.on_wallpad_request(frame)
            return

        pair = (frame.dest, frame.src)
        if (
            frame.dest[0] != 0x01 and frame.src[0] != 0x01
            and frame.peer == (0, 0) and pair not in self._warned_peers
        ):
            self._warned_peers.add(pair)
            LOGGER.warning("통신 상대를 식별하지 못했습니다: dest=%s, src=%s", frame.dest.hex(), frame.src.hex())

        device_type = frame.dev_type
        # A wallpad B-family request can be echoed as received data.
        if (
            device_type in (DeviceType.AIRCONDITIONER, DeviceType.VENTILATION, DeviceType.GASVALVE)
            and frame.packet_type == 0x0B
            and frame.src[0] == 0x01
        ):
            return

        line_changed = False
        dev_state = None
        if device_type == DeviceType.LIGHT:
            if frame.dev_room == 0xFF:
                dev_state = self._handle_cutoff_switch(frame)
            else:
                dev_state = self._handle_switch(frame)
        elif device_type == DeviceType.OUTLET:
            dev_state = self._handle_switch(frame)
        elif device_type == DeviceType.THERMOSTAT:
            dev_state = self._handle_thermostat(frame)
        elif device_type == DeviceType.AIRCONDITIONER:
            dev_state = self._handle_airconditioner(frame)
        elif device_type == DeviceType.VENTILATION:
            dev_state = self._handle_ventilation(frame)
        elif device_type == DeviceType.GASVALVE:
            dev_state = self._handle_gasvalve(frame)
        elif device_type == DeviceType.ELEVATOR:
            call_key = DeviceKey(DeviceType.ELEVATOR, frame.dev_room, 0, SubType.NONE)
            was_panel = self.uses_panel_call(call_key)
            dev_state = self._handle_elevator(frame)
            line_changed = (
                not getattr(self.gateway, "_restore_mode", False) and frame.dev_room == 0
                and self.uses_panel_call(call_key) != was_panel
            )
        elif device_type == DeviceType.MOTION:
            dev_state = self._handle_motion(frame)
        elif device_type == DeviceType.AIRQUALITY:
            dev_state = self._handle_airquality(frame)
        else:
            LOGGER.debug("처리할 수 없는 기기 유형입니다: %s (raw=%s)", device_type.name, frame.raw.hex())
            return

        if not dev_state:
            return

        if isinstance(dev_state, list):
            for state in dev_state:
                state._packet = packet
                self.gateway.on_device_state(state)
        else:
            dev_state._packet = packet
            self.gateway.on_device_state(dev_state)
        if line_changed and (refresh := getattr(self.gateway, "refresh_device_state", None)):
            for subtype in (SubType.NONE, SubType.UP):
                refresh(DeviceKey(DeviceType.ELEVATOR, 0, 0, subtype))
            
    def _handle_cutoff_switch(self, frame: PacketFrame) -> DeviceState | None:
        if frame.is_from_or_to_panel:
            # The panel's button counts only once it is acknowledged; its zeros mean all lights off.
            accepted = (
                frame.raw[2] == 0x30
                and 0xDC <= frame.raw[3] <= 0xDF
                and frame.raw[4] == 0x00
                and frame.dest == ENTRANCE_PANEL
                and frame.command == 0x00
                and frame.payload in (bytes(8), b"\xff" * 8)
            )
            cutoff = frame.payload == bytes(8)
        else:
            accepted = frame.command in (0x65, 0x66)
            cutoff = frame.command == 0x65
        if accepted:
            self.cutoff_from_panel = frame.is_from_or_to_panel
            key = DeviceKey(
                device_type=DeviceType.LIGHTCUTOFF,
                room_index=255,
                device_index=0,
                sub_type=SubType.NONE,
            )
            dev = DeviceState(key=key, platform=Platform.BINARY_SENSOR, attribute={}, state=cutoff)
            return dev

    def _handle_switch(self, frame: PacketFrame) -> list[DeviceState] | None:
        states: list[DeviceState] = []
        if frame.dest != b"\x01\x00" or frame.src[0] != REV_DT_MAP[frame.dev_type]:
            if not getattr(self.gateway, "_restore_mode", False):
                return None
        if frame.command == 0x00:
            for idx in range(8):
                key = DeviceKey(
                    device_type=frame.dev_type,
                    room_index=frame.dev_room,
                    device_index=idx,
                    sub_type=SubType.NONE,
                )
                platform = Platform.LIGHT if frame.dev_type == DeviceType.LIGHT else Platform.SWITCH      
                attribute = {}
                if platform == Platform.SWITCH:
                    attribute = {"device_class": SwitchDeviceClass.OUTLET}
                state = frame.payload[idx] == 0xFF        
                dev = DeviceState(key=key, platform=platform, attribute=attribute, state=state)
                if state:
                    dev._is_register = True
                else:
                    dev._is_register = False
                states.append(dev)
            return states

    @staticmethod
    def _decode_thermostat_settings(payload: bytes) -> ThermostatSettings:
        mode = HVACMode.HEAT if payload[0] >> 4 == 0x01 else HVACMode.OFF
        preset = PRESET_AWAY if payload[1] & 0x0F == 0x01 else PRESET_NONE
        return mode, preset, float(payload[2])

    def _handle_thermostat(self, frame: PacketFrame) -> list[DeviceState] | None:
        states: list[DeviceState] = []
        # Received command and query frames only label a later change.
        self._note_request(frame, False, None)
        restore_mode = bool(getattr(self.gateway, "_restore_mode", False))
        from_thermostat = (
            frame.dest == b"\x01\x00"
            and frame.src[0] == 0x36
            and 0x00 <= frame.src[1] <= 0xFE
        )
        is_live_status = from_thermostat and frame.packet_type == 0x0B and frame.command == 0x00
        is_wallpad_ack = (
            frame.packet_type == 0x0D
            and frame.dest[0] == 0x36
            and 0x00 <= frame.dest[1] <= 0xFE
            and frame.src == b"\x01\x00"
            and frame.command == 0x00
        )
        if not restore_mode:
            if is_wallpad_ack:
                self._notify_thermostat_frame("wallpad_ack", frame)
                candidate = self._revert_candidates.get(frame.dev_room)
                if candidate is not None and candidate.payload == frame.payload:
                    del self._revert_candidates[frame.dev_room]
            elif from_thermostat and frame.packet_type == 0x0D and frame.command in (0x00, 0x3A):
                self._note_thermostat_ack(frame)
        # A captured DC mirror may seed restored entity keys only while the
        # gateway is restoring. It is never live physical confirmation.
        if is_live_status or (restore_mode and is_wallpad_ack):
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.NONE,
            )
            settings = self._decode_thermostat_settings(frame.payload)
            hvac_mode, preset_mode, target_temp = settings
            current_temp = float(frame.payload[4])
            hot_temp = frame.payload[3]
            heat_temp = frame.payload[5]
            error_code = frame.payload[6]

            # The thermostat protocol carries whole-degree values.  Keep the
            # cache only as a restore aid; a valid report must always win.
            self._device_storage[f"{key.unique_id}_thermo_target"] = target_temp
            self._device_storage[f"{key.unique_id}_thermo_current"] = current_temp

            attribute = {
                "hvac_modes": [HVACMode.HEAT, HVACMode.OFF],
                "feature_preset": True,
                "preset_modes": [PRESET_AWAY, PRESET_NONE],
                "temp_step": 1.0,
            }
            state = {
                "hvac_mode": hvac_mode,
                "preset_mode": preset_mode,
                "target_temp": target_temp,
                "current_temp": current_temp,
            }
            dev = DeviceState(key=key, platform=Platform.CLIMATE, attribute=attribute, state=state)
            if is_live_status and not restore_mode:
                previous = self._thermo_settings.get(frame.dev_room)
                self._note_report_for_revert(frame, previous, settings)
                label = self._change_label(frame.dev_room, settings)
                if label is not None:
                    dev._change_label = label
                self._note_home_setting(key, previous, settings, label)
            states.append(dev)
            
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.HOTTEMP,
            )
            attribute = {
                "device_class": SensorDeviceClass.TEMPERATURE,
                "unit_of_measurement": UnitOfTemperature.CELSIUS
            }
            if hot_temp > 0:
                dev = DeviceState(key=key, platform=Platform.SENSOR, attribute=attribute, state=hot_temp)
                states.append(dev)
            
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.HEATTEMP,
            )
            attribute = {
                "device_class": SensorDeviceClass.TEMPERATURE,
                "unit_of_measurement": UnitOfTemperature.CELSIUS
            }
            if heat_temp > 0:
                dev = DeviceState(key=key, platform=Platform.SENSOR, attribute=attribute, state=heat_temp)
                states.append(dev)
            
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.ERRCODE,
            )
            attribute = {
                "extra_state": {
                    "error_code": f"{error_code:02}"
                },
                "device_class": BinarySensorDeviceClass.PROBLEM
            }
            state = error_code != 0x00
            dev = DeviceState(key=key, platform=Platform.BINARY_SENSOR, attribute=attribute, state=state)
            states.append(dev)
            return states
        
    def _handle_airconditioner(self, frame: PacketFrame) -> DeviceState | None:
        if frame.command == 0x00:
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.NONE,
            )
            if frame.payload[0] == 0x10:
                havc_mode = AIRCONDITIONER_HVAC_MAP.get(frame.payload[1], HVACMode.OFF) 
            else:
                havc_mode = HVACMode.OFF
            fan_mode = AIRCONDITIONER_FAN_MAP.get(frame.payload[2], FAN_LOW)
            current_temp = float(frame.payload[4])
            target_temp = float(frame.payload[5])

            attribute = {
                "hvac_modes": [*AIRCONDITIONER_HVAC_MAP.values(), HVACMode.OFF],
                "fan_modes": [*AIRCONDITIONER_FAN_MAP.values()],
                "feature_fan": True,
                "temp_step": 1.0,
            }
            state = {
                "hvac_mode": havc_mode,
                "fan_mode": fan_mode,
                "current_temp": current_temp,
                "target_temp": target_temp,
            }
            dev = DeviceState(key=key, platform=Platform.CLIMATE, attribute=attribute, state=state)
            return dev
    
    def _handle_ventilation(self, frame: PacketFrame) -> list[DeviceState] | None:
        states: list[DeviceState] = []
        if frame.command == 0x00:
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.NONE,
            )
            state = frame.payload[0] >> 4 == 0x01
            preset_mode = VENTILATION_PRESET_MAP.get(frame.payload[1])
            speed = frame.payload[2]
            co2_value = (frame.payload[4] * 100) + frame.payload[5]
            error_code = frame.payload[6]

            if preset_mode is not None and preset_mode != "ventilation":
                if self._device_storage.get("ventil_modes") is None:
                    LOGGER.debug("기본값 이외의 새 환기 모드를 발견했습니다.")
                    self._device_storage["ventil_feature"] = True
                    self._device_storage["ventil_modes"] = ["ventilation"]
                if preset_mode not in self._device_storage["ventil_modes"]:
                    LOGGER.debug(f"추가한 환기 모드: {preset_mode}")
                    self._device_storage["ventil_modes"].append(preset_mode)
            attribute = {
                "feature_preset": self._device_storage.get("ventil_feature", False),
                "preset_modes": self._device_storage.get("ventil_modes", []),
                "speed_list": [0x40, 0x80, 0xC0]
            }
            state = {
                "state": state,
                "preset_mode": preset_mode,
                "speed": speed,
            }
            dev = DeviceState(key=key, platform=Platform.FAN, attribute=attribute, state=state)
            states.append(dev)
            
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.CO2,
            )
            attribute = {
                "device_class": SensorDeviceClass.CO2,
                "unit_of_measurement": UnitOfRatio.PARTS_PER_MILLION
            }
            if co2_value > 0:
                dev = DeviceState(key=key, platform=Platform.SENSOR, attribute=attribute, state=co2_value)
                states.append(dev)
            
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.ERRCODE,
            )
            attribute = {
                "extra_state": {
                    "error_code": f"{error_code:02}"
                },
                "device_class": BinarySensorDeviceClass.PROBLEM
            }
            state = error_code != 0x00
            dev = DeviceState(key=key, platform=Platform.BINARY_SENSOR, attribute=attribute, state=state)
            states.append(dev)
            return states

    def _handle_gasvalve(self, frame: PacketFrame) -> DeviceState | None:
        if frame.command in (0x01, 0x02):
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.NONE,
            )
            state = frame.command == 0x01
            dev = DeviceState(key=key, platform=Platform.VALVE, attribute={}, state=state)
            return dev

    @staticmethod
    def _is_panel_call_ack(frame: PacketFrame, direction: int | None = None) -> bool:
        return (
            0xDC <= frame.raw[3] <= 0xDF
            and frame.dest == ENTRANCE_PANEL
            and frame.src == PANEL_ELEVATOR_CALL
            and frame.command == 0x01
            and (frame.payload[0] in (0x01, 0x02) if direction is None else frame.payload[0] == direction)
        )

    def _handle_panel_elevator(self, frame: PacketFrame) -> list[DeviceState]:
        """Decode the elevator's own reports and call acknowledgements to the entrance panel."""
        if frame.raw[2] != 0x30 or frame.raw[4] != 0x00:
            return []
        room = frame.dev_room
        direction = DeviceKey(DeviceType.ELEVATOR, room, 0, SubType.DIRECTION)
        floor = 0
        if self._is_panel_call_ack(frame):
            motion = "called"
        elif (
            0xBC <= frame.raw[3] <= 0xBF
            and frame.dest == ENTRANCE_PANEL
            and frame.src != PANEL_ELEVATOR_CALL
            and frame.command == 0x01
            and frame.payload[0] in ELEVATOR_DIRECTION_MAP
        ):
            motion = ELEVATOR_DIRECTION_MAP[frame.payload[0]]
            floor = frame.payload[1]
            current = self.gateway.registry.get(direction)
            if (
                motion == "idle" and current is not None and current.state == "called"
                and self.gateway.is_device_state_confirmed(direction)
            ):
                # The elevator reports idle between a call and its first movement.
                motion = "called"
        else:
            return []

        self._panel_elevators.add(room)
        active = motion in ("called", "downward", "upward")
        restoring = bool(getattr(self.gateway, "_restore_mode", False))
        if not restoring:
            self._device_storage["panel_elevators"] = sorted(self._panel_elevators)
            if active:
                self.gateway.on_elevator_call_poll(room, frame.raw)
            else:
                self.gateway.cancel_elevator_call_poll(room)
        panel = self.uses_panel_call(DeviceKey(DeviceType.ELEVATOR, room, 0, SubType.NONE))
        states = elevator_states(room, active, motion, include_up=not restoring and panel)
        label = None
        if floor:
            self._device_storage["available_floor"] = True
            label = f"B{floor & 0x0F}" if floor >> 4 == 0x08 else str(floor)
        if self._device_storage.get("available_floor"):
            states.append(DeviceState(replace(direction, sub_type=SubType.FLOOR), Platform.SENSOR, {}, label))
        return states

    def _handle_elevator(self, frame: PacketFrame) -> list[DeviceState]:
        if frame.is_from_or_to_panel:
            return self._handle_panel_elevator(frame)
        if (
            frame.raw[2] == 0x30
            and 0xBC <= frame.raw[3] <= 0xBF
            and frame.raw[4] == 0x00
            and frame.dest == b"\x01\x00"
            and frame.src[0] == 0x44
            and frame.command == 0x01
            and frame.payload == bytes(8)
            and not getattr(self.gateway, "_restore_mode", False)
        ):
            return []
        restoring = getattr(self.gateway, "_restore_mode", False)
        room = frame.dev_room
        self._panel_elevators.discard(room)
        include_up = not restoring and self.uses_panel_call(DeviceKey(DeviceType.ELEVATOR, room, 0, SubType.NONE))
        if not restoring:
            self._device_storage["panel_elevators"] = sorted(self._panel_elevators)
        if (
            frame.raw[2] == 0x30
            and 0xBC <= frame.raw[3] <= 0xBF
            and frame.raw[4] == 0x00
            and frame.dest[0] == 0x44
            and frame.src == b"\x01\x00"
            and frame.command == 0x01
            and frame.payload == b"\x03" + bytes(7)
        ):
            direction = DeviceKey(DeviceType.ELEVATOR, room, 0, SubType.DIRECTION)
            registry = getattr(self.gateway, "registry", None)
            confirmed = getattr(self.gateway, "is_device_state_confirmed", None)
            current = registry.get(direction) if registry is not None else None
            motion = "called"
            if current and current.state in ("upward", "downward") and confirmed and confirmed(direction):
                motion = current.state
            on_poll = getattr(self.gateway, "on_elevator_call_poll", None)
            if not restoring and on_poll:
                on_poll(room, frame.raw)
            return elevator_states(room, True, motion, include_up=include_up)

        # Even a moving report supersedes polling. Silence after it cannot end motion.
        if not restoring and frame.dest == b"\x01\x00" and frame.src[0] == 0x44 and frame.command == 0:
            cancel = getattr(self.gateway, "cancel_elevator_call_poll", None)
            if cancel:
                cancel(room)

        code = frame.payload[0]
        active = code in (1, 2) or (code != 3 and frame.packet_type == 0x0D)
        motion = "called" if code == 0 and active else ELEVATOR_DIRECTION_MAP.get(code)
        states = elevator_states(room, active, motion, include_up=include_up)
        key = DeviceKey(DeviceType.ELEVATOR, room, 0, SubType.FLOOR)
        state = None
        if frame.payload[1] != 0x00:
            if frame.payload[2] != 0x00:
                state = f"{chr(frame.payload[1])}{chr(frame.payload[2])}"
            else:
                if frame.payload[1] >> 4 == 0x08:
                    state = f"B{frame.payload[1] & 0x0F!s}"
                else:
                    state = str(frame.payload[1])
        if state is not None and state != "":
            self._device_storage["available_floor"] = True
        if self._device_storage.get("available_floor", False):
            dev = DeviceState(key=key, platform=Platform.SENSOR, attribute={}, state=state)
            states.append(dev)
        return states
    
    def _handle_motion(self, frame: PacketFrame) -> DeviceState | None:
        if frame.command in (0x00, 0x04):
            key = DeviceKey(
                device_type=frame.dev_type,
                room_index=frame.dev_room,
                device_index=0,
                sub_type=SubType.NONE,
            )
            attribute = {
                "device_class": BinarySensorDeviceClass.MOTION
            }
            state = frame.command == 0x04
            dev = DeviceState(key=key, platform=Platform.BINARY_SENSOR, attribute=attribute, state=state)
            return dev
        
    def _handle_airquality(self, frame: PacketFrame) -> list[DeviceState] | None:
        states: list[DeviceState] = []
        if frame.command in (0x00, 0x3A):
            data_mapping = {
                SubType.PM10: (SensorDeviceClass.PM10, UnitOfDensity.MICROGRAMS_PER_CUBIC_METER, frame.payload[0]),
                SubType.PM25: (SensorDeviceClass.PM25, UnitOfDensity.MICROGRAMS_PER_CUBIC_METER, frame.payload[1]),
                SubType.CO2: (SensorDeviceClass.CO2, UnitOfRatio.PARTS_PER_MILLION, int.from_bytes(frame.payload[2:4], 'big')),
                SubType.VOC: (SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS, UnitOfDensity.MICROGRAMS_PER_CUBIC_METER, int.from_bytes(frame.payload[4:6], 'big')),
                SubType.TEMP: (SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS, frame.payload[6]),
                SubType.HUMIDITY: (SensorDeviceClass.HUMIDITY, PERCENTAGE, frame.payload[7]),
            }
            for key, value in data_mapping.items():
                device_class, native_unit, state = value
                key = DeviceKey(
                    device_type=frame.dev_type,
                    room_index=frame.dev_room,
                    device_index=0,
                    sub_type=key,
                )
                attribute = {
                    "device_class": device_class,
                    "unit_of_measurement": native_unit
                }
                known_pm_zero = (
                    state == 0
                    and key.sub_type in (SubType.PM10, SubType.PM25)
                    and (
                        self.gateway.registry.get(key) is not None
                        or getattr(self.gateway, "is_known", lambda _key: False)(key)
                        or (
                            getattr(self.gateway, "_restore_mode", False)
                            and getattr(self.gateway, "_force_register_uid", None) == key.unique_id
                        )
                    )
                )
                if state > 0 or known_pm_zero:
                    dev = DeviceState(key=key, platform=Platform.SENSOR, attribute=attribute, state=state)
                    states.append(dev)
            return states
    
    # TODO: 명령 상태 비교 로직 통합 (gateway.py)
    def _match_key_and(self, key: DeviceKey, cond: Predicate) -> Predicate:
        def _inner(dev: DeviceState) -> bool:
            if dev.key.key != key.key:
                return False
            return cond(dev)
        return _inner

    def _expect_for_switch_like(self, key: DeviceKey, action: str, **kwargs: Any) -> tuple[Predicate, float]:
        def _on(dev: DeviceState) -> bool:  return bool(dev.state) is True
        def _off(dev: DeviceState) -> bool: return bool(dev.state) is False

        if action == "turn_on":
            return self._match_key_and(key, _on), CMD_CONFIRM_TIMEOUT
        if action == "turn_off":
            return self._match_key_and(key, _off), CMD_CONFIRM_TIMEOUT
        return self._match_key_and(key, lambda _d: False), CMD_CONFIRM_TIMEOUT

    def uses_panel_call(self, key: DeviceKey) -> bool:
        # Only room 0 has a known panel call.
        if key.room_index != 0:
            return False
        line = getattr(self.gateway, "elevator_line", "auto")
        return line == "panel" or (line == "auto" and 0 in self._panel_elevators)

    def _elevator_call_direction(self, key: DeviceKey, action: str, panel: bool) -> int:
        if (
            action != "press" or key.sub_type not in (SubType.NONE, SubType.UP)
            or (key.sub_type == SubType.UP and not panel)
        ):
            raise ValueError(f"엘리베이터에서 지원하지 않는 동작입니다: {action}")
        return 0x02 if key.sub_type == SubType.UP else 0x01

    def _expect_for_elevator(self, key: DeviceKey, action: str) -> tuple[Predicate, float]:
        panel = self.uses_panel_call(key)
        direction = self._elevator_call_direction(key, action, panel)

        def reported(dev: DeviceState) -> bool:
            raw = getattr(dev, "_packet", None)
            if (
                key.sub_type not in (SubType.NONE, SubType.UP)
                or key.device_index != 0
                or not isinstance(raw, bytes)
                or len(raw) != PACKET_LEN
                or not raw.startswith(PACKET_PREFIX)
                or not raw.endswith(PACKET_SUFFIX)
                or raw[2] != 0x30
                or raw[4] != 0x00
                or self._checksum(raw[2:18]) != raw[18]
            ):
                return False
            frame = PacketFrame(raw)
            if panel:
                # An expiry republishes the last frame, but with the switch off.
                return dev.state is True and self._is_panel_call_ack(frame, direction=direction)
            peer = bytes((0x44, key.room_index))
            if (frame.dest, frame.src) not in ((b"\x01\x00", peer), (peer, b"\x01\x00")):
                return False
            if 0xBC <= raw[3] <= 0xBF:
                return (
                    frame.dest == b"\x01\x00"
                    and frame.command == 0x00
                    and frame.payload[0] in (0x01, 0x02, 0x03)
                )
            return 0xDC <= raw[3] <= 0xDF and frame.payload[0] in (0x00, 0x01, 0x02)

        return self._match_key_and(key, reported), CMD_CONFIRM_TIMEOUT

    def _expect_for_ventilation(self, key: DeviceKey, action: str, **kwargs: Any) -> tuple[Predicate, float]:
        def is_on(d: DeviceState) -> bool:
            return isinstance(d.state, dict) and d.state.get("state") is True
        def is_off(d: DeviceState) -> bool:
            return isinstance(d.state, dict) and d.state.get("state") is False

        if action == "turn_on":
            return self._match_key_and(key, is_on), CMD_CONFIRM_TIMEOUT
        if action == "turn_off":
            return self._match_key_and(key, is_off), CMD_CONFIRM_TIMEOUT

        if action == "set_preset":
            pm = kwargs["preset_mode"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("preset_mode") == pm), CMD_CONFIRM_TIMEOUT
        if action == "set_percentage":
            speed = kwargs["speed"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("speed") == speed), CMD_CONFIRM_TIMEOUT

        return self._match_key_and(key, lambda _d: False), CMD_CONFIRM_TIMEOUT

    def _expect_for_gasvalve(self, key: DeviceKey, action: str, **kwargs: Any) -> tuple[Predicate, float]:
        # 밸브는 동작이 느릴 수 있으니 기본 타임아웃 상향
        base_timeout = max(CMD_CONFIRM_TIMEOUT, 1.5)
        if action != "close_valve":
            raise ValueError(f"가스 밸브에서 지원하지 않는 동작입니다: {action}")
        return self._match_key_and(key, lambda d: bool(d.state) is False), base_timeout

    def _expect_for_thermostat(self, key: DeviceKey, action: str, **kwargs: Any) -> tuple[Predicate, float]:
        if action == "set_hvac":
            hm = kwargs["hvac_mode"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("hvac_mode") == hm), CMD_CONFIRM_TIMEOUT
        if action == "set_preset":
            pm = kwargs["preset_mode"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("preset_mode") == pm), CMD_CONFIRM_TIMEOUT
        if action == "set_temperature":
            tt = kwargs["target_temp"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("target_temp") == tt), max(CMD_CONFIRM_TIMEOUT, 1.5)
        if action == "turn_on":
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("state") is True), CMD_CONFIRM_TIMEOUT
        if action == "turn_off":
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("state") is False), CMD_CONFIRM_TIMEOUT
        return self._match_key_and(key, lambda _d: False), CMD_CONFIRM_TIMEOUT
    
    def _expect_for_airconditioner(self, key: DeviceKey, action: str, **kwargs: Any) -> tuple[Predicate, float]:
        if action == "set_hvac":
            hm = kwargs["hvac_mode"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("hvac_mode") == hm), CMD_CONFIRM_TIMEOUT
        if action == "set_fan":
            fm = kwargs["fan_mode"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("fan_mode") == fm), CMD_CONFIRM_TIMEOUT
        if action == "set_preset":
            pm = kwargs["preset_mode"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("preset_mode") == pm), CMD_CONFIRM_TIMEOUT
        if action == "set_temperature":
            tt = kwargs["target_temp"]
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("target_temp") == tt), max(CMD_CONFIRM_TIMEOUT, 1.5)
        if action == "turn_on":
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("state") is True), CMD_CONFIRM_TIMEOUT
        if action == "turn_off":
            return self._match_key_and(key, lambda d: isinstance(d.state, dict) and d.state.get("state") is False), CMD_CONFIRM_TIMEOUT
        return self._match_key_and(key, lambda _d: False), CMD_CONFIRM_TIMEOUT

    def build_expectation(self, key: DeviceKey, action: str, **kwargs: Any) -> tuple[Predicate, float]:
        dt = key.device_type
        if dt == DeviceType.ELEVATOR:
            return self._expect_for_elevator(key, action)
        if dt in (DeviceType.LIGHT, DeviceType.LIGHTCUTOFF, DeviceType.OUTLET):
            return self._expect_for_switch_like(key, action, **kwargs)
        if dt == DeviceType.VENTILATION:
            return self._expect_for_ventilation(key, action, **kwargs)
        if dt == DeviceType.GASVALVE:
            return self._expect_for_gasvalve(key, action, **kwargs)
        if dt == DeviceType.THERMOSTAT:
            return self._expect_for_thermostat(key, action, **kwargs)
        if dt == DeviceType.AIRCONDITIONER:
            return self._expect_for_airconditioner(key, action, **kwargs)            
        return self._match_key_and(key, lambda _d: False), CMD_CONFIRM_TIMEOUT

    def generate_command(self, key: DeviceKey, action: str, **kwargs) -> tuple[bytes, Predicate, float]:
        device_type = key.device_type
        room_index = key.room_index

        if device_type == DeviceType.LIGHTCUTOFF or (device_type == DeviceType.LIGHT and room_index == 255):
            raise ValueError("일괄소등은 읽기 전용입니다")

        if device_type not in REV_DT_MAP:
            raise ValueError(f"올바르지 않은 기기 유형입니다: {device_type}")

        type_bytes = bytes([0x30, 0xBC])
        padding = bytes([0x00])
        dest_dev = bytes([REV_DT_MAP[device_type]])
        dest_room = bytes([room_index & 0xFF])
        src_dev = bytes([0x01])
        src_room = bytes([0x00])
        command = bytes([0x00])
        data = bytearray(8)

        if action == "status_query":
            if device_type != DeviceType.THERMOSTAT:
                raise ValueError("상태 조회는 난방에서만 지원합니다")
            if not 0x00 <= room_index <= 0xFE:
                raise ValueError("상태 조회에는 실제 난방 방 번호가 필요합니다")
            command = bytes([0x3A])
        elif device_type in (DeviceType.LIGHT, DeviceType.OUTLET):
            data = self._generate_switch(key, action, data)
        elif device_type == DeviceType.VENTILATION:
            data = self._generate_ventilation(action, data, **kwargs)
        elif device_type == DeviceType.THERMOSTAT:
            data = self._generate_thermostat(key, action, data, **kwargs)
        elif device_type == DeviceType.AIRCONDITIONER:
            data = self._generate_airconditioner(action, data, **kwargs)
        elif device_type == DeviceType.GASVALVE:
            if action != "close_valve":
                raise ValueError(f"가스 밸브에서 지원하지 않는 동작입니다: {action}")
            command = bytes([0x02])
        elif device_type == DeviceType.ELEVATOR:
            panel = self.uses_panel_call(key)
            direction = self._elevator_call_direction(key, action, panel)
            dest_dev = bytes([0x01])
            dest_room = bytes([0x00])
            src_dev = bytes([0x44])
            src_room = bytes([room_index & 0xFF])
            command = bytes([0x01])
            if panel:
                dest_dev, dest_room = PANEL_ELEVATOR_CALL[:1], PANEL_ELEVATOR_CALL[1:]
                src_dev, src_room = ENTRANCE_PANEL[:1], ENTRANCE_PANEL[1:]
                data[0] = direction
        else:
            raise ValueError(f"명령을 생성할 수 없는 기기 유형입니다: {device_type}")

        body = b"".join([type_bytes, padding, dest_dev, dest_room, src_dev, src_room, command, bytes(data)])
        checksum = bytes([self._checksum(body)])
        packet = bytes([0xAA, 0x55]) + body + checksum + bytes([0x0D, 0x0D])

        expect, timeout = self.build_expectation(key, action, **kwargs)
        return packet, expect, timeout

    def _generate_switch(self, key: DeviceKey, action: str, data: bytearray) -> bytearray:
        for idx in range(8):
            new_key = replace(key, device_index=idx)
            st = self.gateway.registry.get(new_key)
            if idx != key.device_index:
                bit = 0xFF if (st and st.state is True) else 0x00
                data[idx] = bit
            else:
                data[idx] = 0xFF if action == "turn_on" else 0x00
        return data

    def _generate_ventilation(self, action: str, data: bytearray, **kwargs: Any) -> bytearray:
        if action == "set_preset":
            pm = kwargs["preset_mode"]
            data[0] = 0x11
            data[1] = REV_VENT_PRESET_MAP[pm]
        elif action == "set_percentage":
            speed = kwargs["speed"]
            data[0] = 0x00 if speed == 0 else 0x11
            data[2] = speed
        else:
            data[0] = 0x11 if action == "turn_on" else 0x00
        return data

    def _generate_thermostat(self, key: DeviceKey, action: str, data: bytearray, **kwargs: Any) -> bytearray:
        if action == "set_hvac":
            hm = kwargs["hvac_mode"]
            data[0] = 0x11 if hm == HVACMode.HEAT else 0x01
            data[1] = 0x00
            data[2] = self._preset_none_target(key)
        elif action == "set_preset":
            pm = kwargs["preset_mode"]
            self._require_confirmed_thermostat(key)
            data[0] = 0x11
            data[1] = 0x01 if pm == PRESET_AWAY else 0x00
            if pm != PRESET_AWAY:
                # Away keeps target 0 so the wallpad applies its own away target.
                data[2] = self._preset_none_target(key)
        elif action == "set_temperature":
            tt = self._encode_whole_temperature(kwargs["target_temp"])
            data[0] = 0x11
            data[2] = tt
        else:
            raise ValueError(f"난방에서 지원하지 않는 동작입니다: {action}")
        return data

    def _require_confirmed_thermostat(self, key: DeviceKey) -> None:
        if not self.gateway.is_device_state_confirmed(key):
            raise RuntimeError("현재 연결에서 난방 상태를 아직 수신하지 못했습니다")

    def _preset_none_target(self, key: DeviceKey) -> int:
        """Return the target byte of a frame whose preset byte is none."""
        # A zero target byte makes the wallpad fall back to its minimum.
        self._require_confirmed_thermostat(key)
        dev = self.gateway.registry.get(key)
        state = dev.state if dev is not None else None
        if not isinstance(state, dict):
            raise RuntimeError("난방 상태를 알 수 없습니다")
        target = self._home_target_value(state.get("target_temp"))
        home = self._home_targets.get(key.room_index)
        if home is not None and (state.get("preset_mode") == PRESET_AWAY or target is None):
            return int(home)
        if target is None:
            raise RuntimeError("난방 희망온도가 5..40 범위를 벗어났습니다")
        return int(target)

    @staticmethod
    def _encode_whole_temperature(value: Any) -> int:
        """Return a protocol-safe whole-degree temperature without truncation."""
        if isinstance(value, bool):
            raise TypeError("희망온도는 정수여야 합니다")
        try:
            temperature = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("희망온도는 정수여야 합니다") from exc
        if not temperature.is_integer():
            raise ValueError("희망온도는 정수여야 합니다")
        encoded = int(temperature)
        if not 0 <= encoded <= 255:
            raise ValueError("희망온도가 프로토콜 범위를 벗어났습니다")
        return encoded
    
    def _generate_airconditioner(self, action: str, data: bytearray, **kwargs: Any) -> bytearray:
        if action == "set_hvac":
            hm = kwargs["hvac_mode"]
            if hm == HVACMode.OFF:
                data[0] = 0x00
            else:
                data[0] = 0x10
                data[1] = REV_AC_HVAC_MAP[hm]
        elif action == "set_fan":
            fm = kwargs["fan_mode"]
            data[0] = 0x10
            data[2] = REV_AC_FAN_MAP[fm]
        elif action == "set_temperature":
            tt = self._encode_whole_temperature(kwargs["target_temp"])
            data[0] = 0x10
            data[5] = tt
        return data
