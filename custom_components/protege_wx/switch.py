"""Switches: "Hold open" per door, walk test per area, and outputs (PGMs):
those chosen in the options, and the rest disabled until turned on."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from aioprotegewx import DoorStatus, OutputStatus
from aioprotegewx.events import KIND_AREA, ParsedEvent
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.restore_state import RestoreEntity

from . import ProtegeConfigEntry
from .compat import AddConfigEntryEntitiesCallback
from .const import DOMAIN, OPT_OUTPUTS
from .coordinator import AreaInfo, DoorInfo, ProtegeCoordinator
from .entity import ProtegeEntity

if TYPE_CHECKING:
    from .alarm_control_panel import ProtegeArea
    from .arm_when_ready import ArmWhenReady


PARALLEL_UPDATES = 1

ALLOW_MODES = ("away", "home", "night")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ProtegeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    data = entry.runtime_data
    chosen = {int(rec_id) for rec_id in entry.options.get(OPT_OUTPUTS, [])}
    entities: list[SwitchEntity] = [
        ProtegeHoldOpenSwitch(data.coordinator, door) for door in data.site.doors.values()
    ]
    entities += [
        ProtegeWalkTestSwitch(data.coordinator, area)
        for area in data.site.areas.values()
        if area.has_inputs is not False
    ]
    entities += [
        ProtegeArmWhenReadySwitch(data.coordinator, area)
        for area in data.site.areas.values()
        if area.has_inputs is not False
    ]
    entities += [
        ProtegeAllowArmSwitch(data.coordinator, area, mode)
        for area in data.site.areas.values()
        if area.has_inputs is not False
        for mode in ALLOW_MODES
        if mode != "home" or area.stay_enabled
    ]
    entities += [
        ProtegeOutputSwitch(data.coordinator, rec_id, name, chosen=rec_id in chosen)
        for rec_id, name in data.site.outputs.items()
    ]
    async_add_entities(entities)


class ProtegeHoldOpenSwitch(ProtegeEntity, SwitchEntity):
    """Latch a door unlocked until switched off (which locks it).

    A config entity, so voice assistants and the HomeKit Bridge leave it out by
    default: "turn on all switches" must never hold every door open.
    """

    _attr_translation_key = "hold_open"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ProtegeCoordinator, door: DoorInfo) -> None:
        super().__init__(coordinator, "door", door.id, key="hold_open", own_device=True)

    @property
    def _status(self) -> DoorStatus | None:
        return self.coordinator.data.doors.get(self.rec_id)

    @property
    def available(self) -> bool:
        status = self._status
        return super().available and status is not None and status.is_latched is not None

    @property
    def is_on(self) -> bool | None:
        status = self._status
        return None if status is None else status.is_latched

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """For the door schedule blueprint, which sees only this entity."""
        visitors = self.coordinator.config_entry.runtime_data.visitors
        until = visitors.until.get(self.rec_id) if visitors else None
        return {"visitor_until": until.isoformat() if until else None}

    def _cancel_visitor(self) -> None:
        visitors = self.coordinator.config_entry.runtime_data.visitors
        if visitors:
            visitors.cancel(self.rec_id)

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self.coordinator.unlock_needs_code:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="unlock_needs_pin")
        # Held open on purpose: no visitor relock.
        await self._command(
            self.coordinator.client.unlock_door(self.rec_id, latched=True), self._cancel_visitor
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        # Only undo our own latch; don't lock a door a schedule has unlocked.
        if self.is_on:
            await self._command(self.coordinator.client.lock_door(self.rec_id), self._cancel_visitor)

    async def async_service_pulse(self, seconds: int, code: str | None = None) -> None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_an_output",
            translation_placeholders={"entity": self.entity_id},
        )


class ProtegeOutputSwitch(ProtegeEntity, SwitchEntity):
    """A Protege output.

    One chosen in the options is the main entity of its own device (a child of
    the controller), so it takes the output's name and can be given its own
    area. Every other output found on the controller sits on the controller,
    disabled until someone turns it on: outputs include keypad beepers, the
    bell and door strikes, which shouldn't be switchable by accident.
    """

    def __init__(
        self, coordinator: ProtegeCoordinator, rec_id: int, name: str, *, chosen: bool = True
    ) -> None:
        super().__init__(coordinator, "output", rec_id, own_device=chosen)
        self._attr_name = None if chosen else name
        self._attr_entity_registry_enabled_default = chosen

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.coordinator.async_poll_outputs()  # only enabled entities get here

    @property
    def _status(self) -> OutputStatus | None:
        return self.coordinator.data.outputs.get(self.rec_id)

    @property
    def available(self) -> bool:
        status = self._status
        return super().available and status is not None and status.is_on is not None

    @property
    def is_on(self) -> bool | None:
        status = self._status
        return None if status is None else status.is_on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status = self._status
        return {} if status is None else {"controller_state": status.state}

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self.coordinator.output_needs_code(self.rec_id):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="output_needs_pin")
        await self._command(self.coordinator.client.set_output(self.rec_id, True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._command(self.coordinator.client.set_output(self.rec_id, False))

    async def async_service_pulse(self, seconds: int, code: str | None = None) -> None:
        """Turn the output on for ``seconds``; the controller turns it off."""
        if self.coordinator.output_needs_code(self.rec_id):
            await self.coordinator.async_authorise(code, "disarm")
        await self._command(self.coordinator.client.set_output(self.rec_id, True, seconds))


class ProtegeWalkTestSwitch(ProtegeEntity, SwitchEntity):
    """Walk test: zones chime as they're tested instead of setting off the alarm.

    The controller doesn't report walk-test status, so this follows what Home
    Assistant asked for and any walk-test lines in the event log, and turns
    itself off when the area arms.
    """

    _attr_translation_key = "walk_test"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_assumed_state = True

    def __init__(self, coordinator: ProtegeCoordinator, area: AreaInfo) -> None:
        super().__init__(coordinator, "area", area.id, key="walk_test", own_device=True)
        self._area_name = area.name
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_event_listener(self._on_event))

    @callback
    def _on_event(self, parsed: ParsedEvent) -> None:
        if parsed.kind != KIND_AREA or parsed.subject != self._area_name:
            return
        # Only the action, not the area's or the user's name ("Office").
        action = str((parsed.extra or {}).get("action", "")).lower()
        if "walk test" not in action:
            return
        words = set(re.findall(r"[a-z]+", action))
        on = not words & {"end", "ended", "ends", "stop", "stopped", "finish", "finished", "cancel", "cancelled", "off", "disabled"}
        if on != self._attr_is_on:
            self._attr_is_on = on
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        status = self.coordinator.data.areas.get(self.rec_id)
        if self._attr_is_on and status is not None and status.is_armed_or_arming:
            self._attr_is_on = False  # arming ends a walk test
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._command(self.coordinator.client.walk_test(self.rec_id, True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._command(self.coordinator.client.walk_test(self.rec_id, False))
        self._attr_is_on = False
        self.async_write_ha_state()

    async def async_service_pulse(self, seconds: int, code: str | None = None) -> None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_an_output",
            translation_placeholders={"entity": self.entity_id},
        )


class ProtegeArmWhenReadySwitch(ProtegeEntity, SwitchEntity):
    """On while the area waits for its zones to close before arming.

    Turning it on arms straight away if the area is ready, otherwise as soon as
    it is, in the mode chosen on the area's "Arm when ready mode" select.
    Turning it off stops waiting. It turns itself off when the area arms or
    the time limit runs out.
    """

    _attr_translation_key = "arm_when_ready"
    # A config entity: voice assistants don't get it by default, and turning
    # on a whole area or device (or a scene) doesn't arm the alarm.
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ProtegeCoordinator, area: AreaInfo) -> None:
        super().__init__(coordinator, "area", area.id, key="arm_when_ready", own_device=True)

    @property
    def _waits(self) -> ArmWhenReady:
        waits: ArmWhenReady | None = self.coordinator.config_entry.runtime_data.arm_when_ready
        assert waits is not None
        return waits

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._waits.async_add_listener(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        return bool(self._waits.waiting(self.rec_id))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        details = self._waits.details(self.rec_id)
        if not details:
            return {"mode": self._waits.preferred.get(self.rec_id, "away")}
        panel = self.coordinator.config_entry.runtime_data.areas.get(self.rec_id)
        stay = panel is not None and panel.controller_mode_for(details["mode"]) == "stay"
        details["open_zones"] = self.coordinator.open_zones(self.rec_id, stay=stay)
        return details

    def _panel(self) -> ProtegeArea:
        panel: ProtegeArea | None = self.coordinator.config_entry.runtime_data.areas.get(self.rec_id)
        if panel is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="area_not_ready")
        return panel

    async def async_turn_on(self, **kwargs: Any) -> None:
        # A switch can't carry a PIN: when arming needs one, use the
        # protege_wx.arm_when_ready action (the alarm card does) instead.
        codes = self.coordinator.codes
        if codes.enabled and codes.arm_requires_code:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="arm_when_ready_needs_pin"
            )
        mode = self._waits.preferred.get(self.rec_id, "away")
        await self._panel().async_begin_arm_when_ready(mode, user=await self._user_name())

    async def _user_name(self) -> str | None:
        """The Home Assistant user who turned it on, to credit the arm to."""
        user_id = self._context.user_id if self._context else None
        if not user_id:
            return None
        user = await self.hass.auth.async_get_user(user_id)
        return user.name if user else None

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._waits.async_cancel(self._panel())

    async def async_service_pulse(self, seconds: int, code: str | None = None) -> None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_an_output",
            translation_placeholders={"entity": self.entity_id},
        )


class ProtegeAllowArmSwitch(ProtegeEntity, SwitchEntity, RestoreEntity):
    """Offer (on) or hide (off) one arm mode for an area in Home Assistant.

    For an area that's never armed at home or at night: its alarm panel, the
    alarm card and voice assistants stop offering that mode. The controller's
    own keypads are unaffected.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ProtegeCoordinator, area: AreaInfo, mode: str) -> None:
        super().__init__(coordinator, "area", area.id, key=f"allow_{mode}", own_device=True)
        self._mode = mode
        self._attr_translation_key = f"allow_arm_{mode}"

    @property
    def available(self) -> bool:
        return True  # a setting: change it even while the controller is unreachable

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        self._set(last is None or last.state != "off")

    def _set(self, allowed: bool) -> None:
        blocked = self.coordinator.blocked_modes.setdefault(self.rec_id, set())
        if allowed:
            blocked.discard(self._mode)
        else:
            blocked.add(self._mode)

    @property
    def is_on(self) -> bool:
        return self._mode not in self.coordinator.blocked_modes.get(self.rec_id, set())

    async def _apply(self, allowed: bool) -> None:
        self._set(allowed)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()  # the alarm panel shows the new modes

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._apply(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._apply(False)

    async def async_service_pulse(self, seconds: int, code: str | None = None) -> None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_an_output",
            translation_placeholders={"entity": self.entity_id},
        )
