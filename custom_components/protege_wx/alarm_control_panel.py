"""Areas as alarm control panels."""
from __future__ import annotations

import time
from collections.abc import Awaitable
from typing import Any

from aioprotegewx import AreaStatus
from aioprotegewx.events import KIND_AREA, ParsedEvent
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.restore_state import RestoreEntity

from . import ProtegeConfigEntry
from .arm_when_ready import night_mode_for
from .compat import AddConfigEntryEntitiesCallback
from .const import (
    DEFAULT_ARM_WHEN_READY_MINUTES,
    DOMAIN,
    OPT_ARM_WHEN_READY_MINUTES,
    OPT_NIGHT_MODE,
    OPT_SHOW_ARMING,
)
from .coordinator import ARM_FAILED, ARM_OK, AreaInfo, ProtegeCoordinator
from .entity import ProtegeEntity
from .users import UserCodes

PARALLEL_UPDATES = 1

# A Home Assistant user is credited for controller events within this window.
_ACTOR_WINDOW = 15.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ProtegeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    data = entry.runtime_data
    codes = data.coordinator.codes
    show_arming = entry.options.get(OPT_SHOW_ARMING, False)
    night_modes: dict[str, str] = entry.options.get(OPT_NIGHT_MODE, {})
    entities = [
        ProtegeArea(
            data.coordinator, area, codes, show_arming,
            night_modes.get(str(area.id), "instant"),
        )
        for area in data.site.areas.values()
    ]
    data.areas = {entity.rec_id: entity for entity in entities}
    extra: list[AlarmControlPanelEntity] = []
    if sum(1 for area in data.site.areas.values() if area.has_inputs is not False) > 1:
        extra.append(ProtegeAllAreas(data.coordinator, codes))
    async_add_entities([*entities, *extra])


class ProtegeArea(ProtegeEntity, AlarmControlPanelEntity, RestoreEntity):
    """A Protege area."""

    _attr_name = None

    def __init__(
        self,
        coordinator: ProtegeCoordinator,
        area: AreaInfo,
        codes: UserCodes,
        show_arming: bool,
        night_mode: str = "instant",
    ) -> None:
        super().__init__(coordinator, "area", area.id, own_device=True)
        self.area = area
        self._codes = codes
        self._show_arming = show_arming
        # What Home Assistant's "Night" arms on the controller: instant, stay or nothing.
        self.night_mode = night_mode_for(area, night_mode)
        # The Home Assistant mode last asked for (night, vacation), shown while
        # the controller is armed in the matching controller mode.
        self._requested: tuple[str, AlarmControlPanelState] | None = None
        self._seen_armed = False
        # Areas with no inputs (e.g. the "System Area" that only carries
        # troubles) start disabled; they can be enabled by hand.
        self._attr_entity_registry_enabled_default = area.has_inputs is not False
        features = (
            AlarmControlPanelEntityFeature.ARM_AWAY | AlarmControlPanelEntityFeature.ARM_VACATION
        )
        if area.stay_enabled:
            features |= AlarmControlPanelEntityFeature.ARM_HOME
        if self.night_mode != "off":
            features |= AlarmControlPanelEntityFeature.ARM_NIGHT
        self._all_features = features
        if codes.enabled:
            self._attr_code_format = CodeFormat.NUMBER
            self._attr_code_arm_required = codes.arm_requires_code
        else:
            self._attr_code_format = None
            self._attr_code_arm_required = False
        self._changed_by: str | None = None

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:
        """The modes this area offers, less any turned off with its "Allow arm" switches."""
        features = self._all_features
        blocked = self.coordinator.blocked_modes.get(self.rec_id, set())
        if "away" in blocked:
            features &= ~(AlarmControlPanelEntityFeature.ARM_AWAY | AlarmControlPanelEntityFeature.ARM_VACATION)
        if "home" in blocked:
            features &= ~AlarmControlPanelEntityFeature.ARM_HOME
        if "night" in blocked:
            features &= ~AlarmControlPanelEntityFeature.ARM_NIGHT
        return features

    def ha_mode(self, mode: str, as_state: AlarmControlPanelState | None) -> str:
        """Which Home Assistant mode an arm request is: away, home or night."""
        if as_state == AlarmControlPanelState.ARMED_NIGHT or mode == "instant":
            return "night"
        return "home" if mode == "stay" else "away"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Night (as stay) and Vacation exist only in Home Assistant: carry
        # them over a restart while the controller is still armed that way.
        restored = await self.async_get_last_state()
        if restored is not None:
            if restored.state == AlarmControlPanelState.ARMED_NIGHT and self.night_mode != "off":
                self._requested = (self.night_mode, AlarmControlPanelState.ARMED_NIGHT)
            elif restored.state == AlarmControlPanelState.ARMED_VACATION:
                self._requested = ("away", AlarmControlPanelState.ARMED_VACATION)
            self._seen_armed = self._requested is not None
        last = self.coordinator.last_area_event(self.area.name)
        if last is not None:
            self._changed_by = self._credit(last)
        self.async_on_remove(self.coordinator.async_add_event_listener(self._on_event))

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Home Assistant 2026.11+: renamed in place. The Alarmo sync follows
        this panel by entity ID, so point it at the new one."""
        parent_hook = getattr(super(), "async_entity_id_changed", None)
        if parent_hook is not None:
            parent_hook(old_entity_id)
        runtime = getattr(self.coordinator.config_entry, "runtime_data", None)
        if runtime is not None and runtime.alarmo is not None:
            self.hass.loop.call_soon(runtime.alarmo.async_restart)

    def _credit(self, parsed: ParsedEvent) -> str | None:
        """Who to show as having changed the area. Actions by this integration's
        own operator are credited to the Home Assistant user whose PIN was used."""
        by = parsed.by
        actor = self.coordinator.ha_actor.get(self.rec_id)
        if (
            by
            and self.coordinator.is_own_operator(by)
            and actor
            and time.monotonic() - actor[1] < _ACTOR_WINDOW
        ):
            return actor[0]
        return by

    @callback
    def _on_event(self, parsed: ParsedEvent) -> None:
        if (
            parsed.kind == KIND_AREA
            and parsed.subject == self.area.name
            and parsed.by
            and parsed.event_type in ("armed", "arming_started", "disarmed", "arming_cancelled")
        ):
            self._changed_by = self._credit(parsed)
            self.async_write_ha_state()

    @property
    def changed_by(self) -> str | None:
        return self._changed_by

    @property
    def _status(self) -> AreaStatus | None:
        return self.coordinator.data.areas.get(self.rec_id)

    @property
    def available(self) -> bool:
        status = self._status
        return super().available and status is not None and status.known

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        status = self._status
        if status is None or not status.known:
            return None
        if status.in_alarm:
            return AlarmControlPanelState.TRIGGERED
        if status.state == "exit_delay":
            # Apple Home (via the HomeKit Bridge) shows every "arming" state as
            # Away, so by default report the mode being armed instead. The
            # controller already sets the stay/instant flags during the delay.
            if self._show_arming:
                return AlarmControlPanelState.ARMING
            return self._armed_mode(status)
        if status.state == "disarm_delay":
            return AlarmControlPanelState.DISARMING
        if status.state in ("entry_delay", "code_delay"):
            return AlarmControlPanelState.PENDING
        if status.state == "armed":
            return self._armed_mode(status)
        return AlarmControlPanelState.DISARMED  # 0, or 1-5 = disarmed, not ready

    @staticmethod
    def _controller_mode(status: AreaStatus) -> str:
        if "partial_armed" in status.flags:
            return "stay"
        if "instant_armed" in status.flags:
            return "instant"
        return "away"

    def _armed_mode(self, status: AreaStatus) -> AlarmControlPanelState:
        mode = self._controller_mode(status)
        if self._requested and self._requested[0] == mode:
            return self._requested[1]  # e.g. Night mapped to stay, or Vacation
        if mode == "stay":
            return AlarmControlPanelState.ARMED_HOME
        if mode == "instant":
            return AlarmControlPanelState.ARMED_NIGHT
        return AlarmControlPanelState.ARMED_AWAY

    @callback
    def _handle_coordinator_update(self) -> None:
        status = self._status
        if status is not None and status.known:
            if status.is_armed_or_arming:
                self._seen_armed = True
            elif self._seen_armed:
                # Armed, then disarmed: the request is over.
                self._seen_armed = False
                self._requested = None
        super()._handle_coordinator_update()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status = self._status
        if status is None:
            return {}
        attributes: dict[str, Any] = {
            "controller_state": status.state,
            "exit_delay": status.state == "exit_delay",
            "flags": sorted(status.flags),
            "alarms_in_memory": "alarms_in_memory" in status.flags,
            # Always present (empty when ready), so templates and checks can rely on it.
            "open_zones": self.coordinator.open_zones(self.rec_id) if status.not_ready else [],
        }
        return attributes

    # ── commands ───────────────────────────────────────────────────────────

    async def _authorise(self, code: str | None, action: str) -> str | None:
        """Check the code; return the user's name (or None if codes are off)."""
        user = await self.coordinator.async_authorise(code, action)
        if user:
            self.coordinator.ha_actor[self.rec_id] = (user, time.monotonic())
        return user

    async def _arm_now(self, mode: str, force: bool) -> None:
        started = time.monotonic()
        self.coordinator.arm_attempts[self.rec_id] = (mode, started)
        await self._send(self.coordinator.client.arm_area(self.rec_id, mode, force=force))
        result, zones = await self.coordinator.async_check_arm_result(
            self.rec_id, started, stay=mode == "stay"
        )
        if result == ARM_OK:
            return
        if result == ARM_FAILED and zones:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="failed_to_arm",
                translation_placeholders={"area": self.area.name, "zones": ", ".join(zones)},
            )
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="failed_to_arm_unknown" if result == ARM_FAILED else "arm_unconfirmed",
            translation_placeholders={"area": self.area.name},
        )

    async def _arm(
        self,
        mode: str,
        force: bool,
        code: str | None,
        as_state: AlarmControlPanelState | None = None,
        *,
        authorise: bool = True,
    ) -> None:
        if mode == "stay" and force:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="force_stay_unsupported"
            )
        wanted = self.ha_mode(mode, as_state)
        if wanted in self.coordinator.blocked_modes.get(self.rec_id, set()):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="mode_not_allowed",
                translation_placeholders={"area": self.area.name, "mode": wanted},
            )
        if authorise:
            await self._authorise(code, "arm")
        self._requested = (mode, as_state) if as_state else None
        self._seen_armed = False
        try:
            await self._arm_now(mode, force)
        except HomeAssistantError as err:
            # Not confirmed yet isn't refused: it may still arm.
            if getattr(err, "translation_key", None) != "arm_unconfirmed":
                self._requested = None
            raise
        except Exception:
            self._requested = None
            raise

    def cancel_arm_when_ready(self) -> None:
        """Someone wants the area disarmed: don't arm it when the last zone closes."""
        if waits := self.coordinator.config_entry.runtime_data.arm_when_ready:
            waits.async_cancel(self)

    async def _disarm(self, command: Awaitable[None]) -> None:
        # First, so the area doesn't arm later even if the controller misses the disarm.
        self.cancel_arm_when_ready()
        await self._command(command)

    async def async_action(self, action: str, code: str | None, *, authorise: bool = True) -> None:
        """Disarm or arm ("disarm", "arm_away", "arm_home", "arm_night" or
        "arm_vacation"). ``authorise=False`` when the PIN was already checked."""
        if action == "disarm":
            if authorise:
                await self._authorise(code, "disarm")
            await self._disarm(self.coordinator.client.disarm_area(self.rec_id))
        elif action == "arm_away":
            await self._arm("away", False, code, authorise=authorise)
        elif action == "arm_home":
            await self._arm("stay", False, code, authorise=authorise)
        elif action == "arm_night":
            if self.night_mode == "off":
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="night_off")
            await self._arm(
                self.night_mode, False, code,
                as_state=AlarmControlPanelState.ARMED_NIGHT, authorise=authorise,
            )
        else:
            await self._arm(
                "away", False, code,
                as_state=AlarmControlPanelState.ARMED_VACATION, authorise=authorise,
            )

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        await self.async_action("disarm", code)

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        await self.async_action("arm_away", code)

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        await self.async_action("arm_home", code)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        await self.async_action("arm_night", code)

    async def async_alarm_arm_vacation(self, code: str | None = None) -> None:
        await self.async_action("arm_vacation", code)

    async def async_service_disarm_all(self, code: str | None = None) -> None:
        """Disarm the area and its 24-hour part."""
        await self._authorise(code, "disarm")
        await self._disarm(self.coordinator.client.disarm_all(self.rec_id))

    async def async_service_set_24_hour(self, armed: bool, code: str | None = None) -> None:
        """Arm or disarm only the area's 24-hour part."""
        await self._authorise(code, "arm" if armed else "disarm")
        await self._command(self.coordinator.client.set_24_hour(self.rec_id, armed))

    async def async_service_set_user_enabled(self, user: str, enabled: bool) -> None:
        """Turn a user's PIN on or off without opening the options."""
        from .const import OPT_USERS, USER_ENABLED, USER_NAME

        entry = self.coordinator.config_entry
        users = [dict(u) for u in entry.options.get(OPT_USERS, [])]
        match = next((u for u in users if u[USER_NAME].casefold() == user.strip().casefold()), None)
        if match is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="user_not_found",
                translation_placeholders={"user": user},
            )
        if match.get(USER_ENABLED, True) == enabled:
            return
        match[USER_ENABLED] = enabled
        # Takes effect straight away; saved in the options for after a restart.
        self.coordinator.codes.users = users
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, OPT_USERS: users})

    async def async_service_arm(self, mode: str, force: bool = False, code: str | None = None) -> None:
        """The protege_wx.arm action: arm in a mode, optionally forcing."""
        await self._arm(mode, force, code)

    async def async_force_arm(self, mode: str) -> None:
        """Used by the force-arm buttons. Buttons can't carry a code, so when
        arming needs a PIN they refuse and point to the action instead."""
        codes = self.coordinator.codes
        if codes.enabled and codes.arm_requires_code:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="force_arm_needs_pin"
            )
        # Through _arm, so the area's "Allow arm ..." switches apply here too.
        await self._arm(mode, True, None, authorise=False)

    async def async_sync_to(self, target: str) -> None:
        """Follow another alarm (Alarmo): it has already checked the user."""
        self.coordinator.ha_actor[self.rec_id] = ("Alarmo", time.monotonic())
        if target == "disarmed":
            await self._disarm(self.coordinator.client.disarm_area(self.rec_id))
        elif target == "home":
            if not self.area.stay_enabled:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stay_off")
            await self._arm("stay", False, None, authorise=False)
        elif target == "night":
            if self.night_mode == "off":
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="night_off")
            await self._arm(
                self.night_mode, False, None, as_state=AlarmControlPanelState.ARMED_NIGHT, authorise=False
            )
        elif target == "vacation":
            await self._arm("away", False, None, as_state=AlarmControlPanelState.ARMED_VACATION, authorise=False)
        else:
            await self._arm("away", False, None, authorise=False)

    # ── arm when ready ─────────────────────────────────────────────────────

    def controller_mode_for(self, mode: str) -> str:
        """away / home / night -> the controller mode it arms (away, stay, instant)."""
        if mode == "home":
            return "stay"
        if mode == "night":
            return self.night_mode
        return "away"

    def check_mode_available(self, mode: str) -> None:
        if mode == "home" and not self.area.stay_enabled:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stay_off")
        if mode == "night" and self.night_mode == "off":
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="night_off")

    async def async_arm_mode(self, mode: str) -> None:
        """Arm in a Home Assistant mode, already authorised (arm when ready)."""
        self.check_mode_available(mode)
        if mode == "night":
            await self._arm(
                self.night_mode, False, None,
                as_state=AlarmControlPanelState.ARMED_NIGHT, authorise=False,
            )
        else:
            await self._arm(self.controller_mode_for(mode), False, None, authorise=False)

    async def async_service_arm_when_ready(
        self, mode: str = "away", minutes: int | None = None, code: str | None = None
    ) -> None:
        """The protege_wx.arm_when_ready action."""
        user = await self._authorise(code, "arm")
        await self.async_begin_arm_when_ready(mode, minutes, user)

    async def async_begin_arm_when_ready(
        self, mode: str, minutes: int | None = None, user: str | None = None
    ) -> None:
        if minutes is None:
            minutes = int(
                self.coordinator.config_entry.options.get(
                    OPT_ARM_WHEN_READY_MINUTES, DEFAULT_ARM_WHEN_READY_MINUTES
                )
            )
        if user:
            self.coordinator.ha_actor[self.rec_id] = (user, time.monotonic())
        await self.coordinator.config_entry.runtime_data.arm_when_ready.async_begin(
            self, mode, minutes, user
        )

    async def async_silence(self) -> None:
        await self._command(self.coordinator.client.silence_area(self.rec_id))


# Most urgent first: the all-areas panel shows the first state any area is in.
_URGENCY = (
    AlarmControlPanelState.TRIGGERED,
    AlarmControlPanelState.PENDING,
    AlarmControlPanelState.ARMING,
    AlarmControlPanelState.DISARMING,
)


class ProtegeAllAreas(ProtegeEntity, AlarmControlPanelEntity):
    """One panel for every area: arm or disarm the whole site in one go.

    Shows triggered / pending / arming if any area is; an armed mode when every
    area is armed the same way; disarmed when all are; otherwise "armed custom
    bypass", meaning partly armed. Each action goes through the areas' own
    panels, so PINs, modes and "Allow arm" switches all still apply.
    """

    _attr_translation_key = "all_areas"

    def __init__(self, coordinator: ProtegeCoordinator, codes: UserCodes) -> None:
        super().__init__(coordinator, "controller", 0, key="all_areas")
        if codes.enabled:
            self._attr_code_format = CodeFormat.NUMBER
            self._attr_code_arm_required = codes.arm_requires_code
        else:
            self._attr_code_format = None
            self._attr_code_arm_required = False

    def _areas(self) -> list[ProtegeArea]:
        panels = self.coordinator.config_entry.runtime_data.areas.values()
        return [p for p in panels if p.area.has_inputs is not False and p.enabled]

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:
        areas = self._areas()
        if not areas:
            return AlarmControlPanelEntityFeature(0)
        features = areas[0].supported_features
        for area in areas[1:]:
            features &= area.supported_features
        return features

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        states = [area.alarm_state for area in self._areas()]
        if not states or any(state is None for state in states):
            return None
        for urgent in _URGENCY:
            if urgent in states:
                return urgent
        if len(set(states)) == 1:
            return states[0]
        return AlarmControlPanelState.ARMED_CUSTOM_BYPASS  # partly armed

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "areas": {
                area.area.name: area.alarm_state.value if area.alarm_state else None
                for area in self._areas()
            }
        }

    async def _each(self, action: str, code: str | None) -> None:
        """Check the PIN once, then run the action on every area; report the
        first failure after trying them all."""
        if action == "disarm":
            waits = self.coordinator.config_entry.runtime_data.arm_when_ready
            areas = [
                a for a in self._areas()
                if a.alarm_state != AlarmControlPanelState.DISARMED or (waits and waits.waiting(a.rec_id))
            ]
        else:  # leave areas already armed or arming alone
            areas = [a for a in self._areas() if a.alarm_state in (AlarmControlPanelState.DISARMED, None)]
        user = None
        if areas:
            # Once for the whole site, so a wrong PIN counts once, not once per area.
            user = await self.coordinator.async_authorise(code, "disarm" if action == "disarm" else "arm")
        first_error: Exception | None = None
        for area in areas:
            if user:
                self.coordinator.ha_actor[area.rec_id] = (user, time.monotonic())
            try:
                await area.async_action(action, None, authorise=False)
            except HomeAssistantError as err:
                first_error = first_error or err
        self.async_write_ha_state()
        if first_error:
            raise first_error

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        await self._each("disarm", code)

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        await self._each("arm_away", code)

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        await self._each("arm_home", code)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        await self._each("arm_night", code)

    async def async_alarm_arm_vacation(self, code: str | None = None) -> None:
        await self._each("arm_vacation", code)
