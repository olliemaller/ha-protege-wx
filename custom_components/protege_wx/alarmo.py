"""Two-way sync between a Protege area and an Alarmo alarm.

Arming or disarming either one does the same to the other, so Alarmo's
automations, sensors and notifications follow the real alarm and the real
alarm follows Alarmo's keypads. The controller stays the authority:

* Protege armed (any way: keypad, card, app, Home Assistant) -> Alarmo is
  armed in the same mode, skipping Alarmo's own exit delay and forcing past
  Alarmo's open sensors, since the controller has already decided.
* Alarmo arming or armed -> the Protege area is armed in that mode. If the
  controller refuses (a zone is open), Alarmo is disarmed again so the two
  never disagree about whether the house is protected.
* Either disarmed -> the other is disarmed.

A change made by the sync itself is recognised and not sent back, so the two
can't bounce off each other. Alarmo's state being restored at start-up, or
Alarmo resetting itself after its own alarm, is never sent to the controller:
then the controller's state is pushed to Alarmo instead.

Arming or disarming through Alarmo uses Alarmo's own codes, not this
integration's PINs. The one-way setting ("Protege to Alarmo only") avoids that.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    ALARMO_HANDLES,
    OPT_ALARMO_AREA,
    OPT_ALARMO_CODE,
    OPT_ALARMO_DIRECTION,
    OPT_ALARMO_ENTITY,
)

if TYPE_CHECKING:
    from . import ProtegeConfigEntry
    from .alarm_control_panel import ProtegeArea

_LOGGER = logging.getLogger(__name__)

# A state the sync caused is ignored for this long when it comes back.
_ECHO_WINDOW = 90.0

_ARMED = {
    AlarmControlPanelState.ARMED_AWAY: "away",
    AlarmControlPanelState.ARMED_HOME: "home",
    AlarmControlPanelState.ARMED_NIGHT: "night",
    AlarmControlPanelState.ARMED_VACATION: "vacation",
    AlarmControlPanelState.ARMED_CUSTOM_BYPASS: "away",
}


def _target(state: State | None) -> str | None:
    """What a panel is (or is about to be): away/home/night/vacation/disarmed,
    or None when there's nothing to mirror (unavailable, triggered...)."""
    if state is None:
        return None
    value = state.state
    armed = {str(key): mode for key, mode in _ARMED.items()}
    if value in armed:
        return armed[value]
    if value == AlarmControlPanelState.DISARMED:
        return "disarmed"
    if value == AlarmControlPanelState.ARMING:
        # Alarmo names the mode it's heading for.
        mode = str(state.attributes.get("arm_mode") or "")
        return armed.get(mode) or (mode.removeprefix("armed_") or None)
    return None


class AlarmoSync:
    """Keeps one Protege area and one Alarmo entity in step."""

    def __init__(self, hass: HomeAssistant, entry: ProtegeConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.alarmo_entity: str = entry.options[OPT_ALARMO_ENTITY]
        self.area_id = int(entry.options[OPT_ALARMO_AREA])
        self.code: str | None = entry.options.get(OPT_ALARMO_CODE) or None
        direction = entry.options.get(OPT_ALARMO_DIRECTION, "both")
        # "Alarmo handles everything" is two-way, and passes the controller's alarms on.
        self.handles = direction == ALARMO_HANDLES
        self.two_way = direction in ("both", ALARMO_HANDLES)
        # What the sync last told the Protege area, matched once.
        self._sent_protege: tuple[str, float] | None = None
        # Contexts of the sync's own calls to Alarmo.
        self._contexts: deque[str] = deque(maxlen=20)
        self._remove: CALLBACK_TYPE | None = None

    @property
    def _area(self) -> ProtegeArea | None:
        return self.entry.runtime_data.areas.get(self.area_id)

    @callback
    def async_start(self) -> None:
        area = self._area
        if area is None or area.entity_id is None:
            _LOGGER.warning("Alarmo sync: Protege area %s isn't set up", self.area_id)
            return
        self._remove = async_track_state_change_event(
            self.hass, [area.entity_id, self.alarmo_entity], self._on_change
        )
        self._reconcile()

    @callback
    def async_restart(self) -> None:
        """Track the panels again, e.g. after the Protege panel's entity ID changed."""
        self.async_stop()
        self.async_start()

    @callback
    def async_stop(self) -> None:
        if self._remove:
            self._remove()
            self._remove = None

    @callback
    def _reconcile(self) -> None:
        """Protege is the authority: when either side (re)appears, e.g. after a
        restart, bring Alarmo into line with the controller, never the reverse."""
        area = self._area
        if area is None or area.entity_id is None:
            return
        protege = _target(self.hass.states.get(area.entity_id))
        alarmo = _target(self.hass.states.get(self.alarmo_entity))
        if protege is not None and alarmo is not None and protege != alarmo:
            self.entry.async_create_task(
                self.hass, self._to_alarmo(protege), "protege_wx alarmo sync"
            )

    def _ours(self, state: State) -> bool:
        context = state.context
        return context.id in self._contexts or (
            context.parent_id is not None and context.parent_id in self._contexts
        )

    @callback
    def _on_change(self, event: Event[EventStateChangedData]) -> None:
        area = self._area
        if area is None:
            return
        entity_id = event.data["entity_id"]
        old: State | None = event.data.get("old_state")
        new: State | None = event.data.get("new_state")
        new_target = _target(new)
        if (
            self.handles
            and entity_id == area.entity_id
            and new is not None
            and new.state == AlarmControlPanelState.TRIGGERED
            and old is not None
            # Not after a reconnect: Alarmo may have finished that alarm already.
            and old.state not in (AlarmControlPanelState.TRIGGERED, STATE_UNAVAILABLE, STATE_UNKNOWN)
        ):
            self.entry.async_create_task(self.hass, self._trigger_alarmo(), "protege_wx alarmo trigger")
            return
        if new is None or new_target is None:
            return
        if old is None or old.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            # Restored or reconnected, not a change anyone made.
            self._reconcile()
            return
        if new_target == _target(old):
            return

        if entity_id == area.entity_id:
            sent = self._sent_protege
            if sent and sent[0] == new_target and time.monotonic() - sent[1] < _ECHO_WINDOW:
                self._sent_protege = None  # the sync did this; match it once only
                return
            if _target(self.hass.states.get(self.alarmo_entity)) != new_target:
                self.entry.async_create_task(
                    self.hass, self._to_alarmo(new_target), "protege_wx alarmo sync"
                )
            return

        # Alarmo changed.
        if self._ours(new) or not self.two_way:
            return
        if old.state in (AlarmControlPanelState.TRIGGERED, AlarmControlPanelState.PENDING) and (
            new.context.user_id is None
        ):
            # Alarmo resetting itself after its own alarm, not a person disarming.
            return
        if _target(self.hass.states.get(area.entity_id)) != new_target:
            self.entry.async_create_task(
                self.hass, self._to_protege(new_target), "protege_wx alarmo sync"
            )
        elif new_target == "disarmed":
            area.cancel_arm_when_ready()

    async def _to_alarmo(self, target: str) -> None:
        context = Context()
        self._contexts.append(context.id)
        data: dict[str, Any] = {ATTR_ENTITY_ID: self.alarmo_entity}
        if self.code:
            data["code"] = self.code
        try:
            if target == "disarmed":
                await self.hass.services.async_call(
                    "alarm_control_panel", "alarm_disarm", data, blocking=True, context=context
                )
            elif self.hass.services.has_service("alarmo", "arm"):
                await self.hass.services.async_call(
                    "alarmo", "arm",
                    {**data, "mode": target, "skip_delay": True, "force": True},
                    blocking=True, context=context,
                )
            else:
                await self.hass.services.async_call(
                    "alarm_control_panel", f"alarm_arm_{target}", data, blocking=True, context=context
                )
        except HomeAssistantError as err:
            _LOGGER.warning("Alarmo sync: couldn't set %s to %s: %s", self.alarmo_entity, target, err)

    async def _trigger_alarmo(self) -> None:
        """The controller is in alarm: let Alarmo run its own alarm actions too."""
        state = self.hass.states.get(self.alarmo_entity)
        if state is None or state.state == AlarmControlPanelState.TRIGGERED:
            return
        context = Context()
        self._contexts.append(context.id)
        try:
            await self.hass.services.async_call(
                "alarm_control_panel", "alarm_trigger",
                {ATTR_ENTITY_ID: self.alarmo_entity, **({"code": self.code} if self.code else {})},
                blocking=True, context=context,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Alarmo sync: couldn't trigger %s: %s", self.alarmo_entity, err)

    async def _to_protege(self, target: str) -> None:
        area = self._area
        if area is None:
            return
        self._sent_protege = (target, time.monotonic())
        try:
            await area.async_sync_to(target)
        except HomeAssistantError as err:
            self._sent_protege = None
            _LOGGER.warning("Alarmo sync: the controller refused %s: %s", target, err)
            if target != "disarmed":
                # Don't leave Alarmo saying armed while the house isn't.
                await self._to_alarmo("disarmed")
