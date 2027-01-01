"""Virtual gas valve that answers the wallpad from two Home Assistant switches."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeGuard

from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
    valid_entity_id,
)
from homeassistant.helpers.event import async_track_state_change_event

from .boiler import binary_value
from .const import (
    CONF_VIRTUAL_GASVALVE_CUT_ON,
    CONF_VIRTUAL_GASVALVE_CUT_RELAY,
    CONF_VIRTUAL_GASVALVE_MASTER,
    LOGGER,
    VIRTUAL_GASVALVE,
    connected_devices,
)

GASVALVE_DEVICE = 0x2C
WALLPAD_ADDRESS = b"\x01\x00"
REQUEST_TYPES = frozenset((0xBC, 0xBD, 0xBE, 0xBF))
COMMAND_QUERY = 0x3A
COMMAND_CLOSE = 0x02
REPORT_TYPE = 0xBC
REPORT_OPEN = 0x01
REPORT_CLOSED = 0x02


@dataclass(frozen=True, slots=True)
class VirtualGasValveSettings:
    """The two switches and the cut relay's polarity."""

    master: str
    cut_relay: str
    cut_on: bool


def is_switch_entity(value: object) -> TypeGuard[str]:
    """Return whether a stored or submitted value names a switch entity."""
    return isinstance(value, str) and value.startswith("switch.") and valid_entity_id(value)


def virtual_gasvalve_settings(data: object) -> tuple[VirtualGasValveSettings | None, str | None]:
    """Return the settings when selected and valid, else the reason it stays off (if selected)."""
    if not isinstance(data, Mapping) or VIRTUAL_GASVALVE not in connected_devices(data):
        return None, None
    if "gasvalve" in connected_devices(data):
        return None, "가스밸브와 함께 선택되었습니다"
    master = data.get(CONF_VIRTUAL_GASVALVE_MASTER)
    cut_relay = data.get(CONF_VIRTUAL_GASVALVE_CUT_RELAY)
    cut_on = data.get(CONF_VIRTUAL_GASVALVE_CUT_ON, True)
    if not is_switch_entity(master) or not is_switch_entity(cut_relay):
        return None, "차단기 릴레이와 인덕션 차단 릴레이가 모두 설정되지 않았습니다"
    if master == cut_relay:
        return None, "차단기 릴레이와 인덕션 차단 릴레이가 같은 엔티티입니다"
    if type(cut_on) is not bool:
        return None, "차단 방향 설정이 올바르지 않습니다"
    return VirtualGasValveSettings(master, cut_relay, cut_on), None


def valve_state(master: State | None, cut_relay: State | None, cut_on: bool) -> bool | None:
    """Return True for open, False for closed, None when the switches do not decide it."""
    master_on = binary_value(master)
    relay_on = binary_value(cut_relay)
    if master_on is False or (relay_on is not None and relay_on is cut_on):
        return False
    if master_on is True and relay_on is not None:
        return True
    return None


def gasvalve_frame(packet_type: int, instance: int, command: int) -> bytes:
    """Build one frame sent as the gas valve (2C rr) to the wallpad (01 00)."""
    body = bytes((0x30, packet_type, 0x00)) + WALLPAD_ADDRESS + bytes((GASVALVE_DEVICE, instance, command))
    body += bytes(8)
    return b"\xaa\x55" + body + bytes((sum(body) % 256, 0x0D, 0x0D))


def report_frame(instance: int, is_open: bool) -> bytes:
    return gasvalve_frame(REPORT_TYPE, instance, REPORT_OPEN if is_open else REPORT_CLOSED)


class VirtualGasValve:
    """Gateway-local virtual gas valve: state, wallpad answers and safe-direction calls."""

    def __init__(self, gateway: Any, settings: VirtualGasValveSettings) -> None:
        self._gateway = gateway
        self.hass: HomeAssistant = gateway.hass
        self.settings = settings
        self.active = False
        self._stopped: bool = False
        # The latest wallpad request's instance byte; 00 before any request.
        self.instance = 0x00
        self._notified: bool | None = None
        self._listeners: list[Callable[[], None]] = []
        self._unsubscribe: Callable[[], None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        # The last state handed to the transport on this connection, per instance byte.
        self._written: dict[int, bool] = {}

    @property
    def state(self) -> bool | None:
        if self._stopped:
            return None
        states = self.hass.states
        return valve_state(
            states.get(self.settings.master), states.get(self.settings.cut_relay), self.settings.cut_on
        )

    def start(self) -> None:
        self._stopped = False
        self.active = True
        self._notified = self.state
        self._unsubscribe = async_track_state_change_event(
            self.hass, [self.settings.master, self.settings.cut_relay], self._on_switch_change
        )

    async def async_stop(self) -> None:
        self.active = False
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._stopped = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._written.clear()

    @callback
    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)
        return remove

    @callback
    def _on_switch_change(self, _event: Event[EventStateChangedData]) -> None:
        if not self.active:
            return
        state = self.state
        if state == self._notified:
            return
        self._notified = state
        if state is None:
            # The first known state after an unknown one is always reported again.
            self._written.clear()
        self.notify_listeners()
        self._gateway.queue_virtual_gasvalve_report()

    @callback
    def notify_listeners(self) -> None:
        for listener in tuple(self._listeners):
            listener()

    def connection_changed(self) -> None:
        self._written.clear()

    def take_report(self) -> bytes | None:
        """Return the report to hand to the transport now, recording it as written."""
        state = self.state
        if state is None or self._written.get(self.instance) is state:
            return None
        self._written[self.instance] = state
        return report_frame(self.instance, state)

    def on_wallpad_request(self, frame: Any) -> None:
        """Answer a wallpad request to 2C rr like the real valve; never awaits a write."""
        raw: bytes = frame.raw
        if (
            not self.active
            or raw[3] not in REQUEST_TYPES
            or frame.dest[0] != GASVALVE_DEVICE
            or frame.src != WALLPAD_ADDRESS
            or frame.command not in (COMMAND_QUERY, COMMAND_CLOSE)
        ):
            return
        instance = frame.dest[1]
        self.instance = instance
        if frame.command == COMMAND_CLOSE:
            self._close()
        state = self.state
        if state is None or not self._gateway.conn._is_connected():
            return
        packet = gasvalve_frame(0xD0 | (raw[3] & 0x0F), instance, frame.command) + report_frame(instance, state)
        LOGGER.debug("가스밸브 가상 단말기가 응답합니다: %s", packet.hex())
        # Eager start on the running loop (as create_eager_task does) hands the bytes to
        # the transport now; the drain is not awaited here.
        self._track(asyncio.Task(
            self._async_send(packet, instance, state), loop=asyncio.get_running_loop(), eager_start=True
        ))

    def _track(self, task: asyncio.Task[None]) -> None:
        if not task.done():
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _async_send(self, packet: bytes, instance: int, state: bool) -> None:
        # The handoff to the transport is what counts as written (G5 dedupes against it).
        self._written[instance] = state
        try:
            await self._gateway.conn.send(packet)
        except (OSError, RuntimeError, TimeoutError) as err:
            LOGGER.warning("가스밸브 가상 단말기 응답을 송신하지 못했습니다: %s", err)
            return
        self._gateway._last_tx_monotonic = asyncio.get_running_loop().time()

    def _close(self) -> None:
        """Schedule the safe-direction calls; they never depend on the reply write."""
        states = self.hass.states
        settings = self.settings
        if binary_value(states.get(settings.master)) is not False:
            self._schedule_call("turn_off", settings.master)
        if binary_value(states.get(settings.cut_relay)) is not settings.cut_on:
            self._schedule_call("turn_on" if settings.cut_on else "turn_off", settings.cut_relay)

    def _schedule_call(self, service: str, entity_id: str) -> None:
        self._track(asyncio.get_running_loop().create_task(self._async_call(service, entity_id)))

    async def _async_call(self, service: str, entity_id: str) -> None:
        try:
            await self.hass.services.async_call(
                "switch", service, {"entity_id": entity_id}, blocking=True
            )
        except Exception as err:  # Any refusal is logged and not retried.
            LOGGER.warning("가스밸브 가상 단말기의 차단 동작에 실패했습니다: %s.%s %s: %r",
                           "switch", service, entity_id, err)
