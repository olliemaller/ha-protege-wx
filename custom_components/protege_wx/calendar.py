"""Alarm history calendar: when each area was armed, by whom, and any alarms.

Each armed period is one calendar entry, from arming to disarming, titled with
the mode and who armed it ("Alarm armed away by Jane"). Alarms and failures to
arm are short entries of their own. The last 500 entries are kept across
restarts, so the calendar view answers "who armed it last night?".
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from aioprotegewx.events import KIND_AREA, KIND_EMERGENCY, ParsedEvent
from aioprotegewx.status import AREA_NOT_READY
from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import ProtegeConfigEntry
from .compat import AddConfigEntryEntitiesCallback
from .const import DOMAIN
from .coordinator import CLOCK_SLACK, ProtegeCoordinator
from .entity import ProtegeEntity

PARALLEL_UPDATES = 0
MAX_ENTRIES = 500
STORAGE_VERSION = 1
# A short entry (alarm, failure to arm) shows as this long.
_MARK = timedelta(minutes=1)
# The status is read just after the log, so it can be a poll ahead of it. When
# the next reading differs from the log too, the log has a gap.
_READINGS_TO_DIFFER = 2
_START_UNKNOWN = "Arming not in the log: the start is when Home Assistant noticed"
_END_UNKNOWN = "Disarming not in the log: the end is when Home Assistant noticed"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ProtegeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    calendar = ProtegeAlarmHistory(entry.runtime_data.coordinator)
    await calendar.async_load()
    async_add_entities([calendar])


def _when(parsed: ParsedEvent) -> datetime:
    """Controller times are local wall-clock time."""
    if parsed.event.time is None:
        return dt_util.now()
    return parsed.event.time.replace(tzinfo=dt_util.get_default_time_zone())


class ProtegeAlarmHistory(ProtegeEntity, CalendarEntity):
    """Arm/disarm periods and alarms for every area, as a calendar."""

    _attr_translation_key = "alarm_history"

    def __init__(self, coordinator: ProtegeCoordinator) -> None:
        super().__init__(coordinator, "controller", 0, key="alarm_history")
        self._store: Store[dict[str, Any]] = Store(
            coordinator.hass, STORAGE_VERSION,
            f"{DOMAIN}.{coordinator.config_entry.entry_id}.alarm_history",
        )
        # Finished entries: {"start", "end", "summary", "description", "area"}
        self._entries: list[dict[str, Any]] = []
        # Open armed periods per area: {"start", "summary", "description", "area"}
        self._open: dict[str, dict[str, Any]] = {}
        # Per area: readings in a row whose status differs from the above.
        self._differs: dict[str, int] = {}
        self._reading = coordinator.data.areas

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self._entries = list(data.get("entries", []))[-MAX_ENTRIES:]
        self._open = dict(data.get("open", {}))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # What the log says happened while Home Assistant wasn't running.
        for parsed in self.coordinator.history:
            self._record_late(parsed)
        self._reconcile(1)
        self._save()
        self.async_on_remove(self.coordinator.async_add_event_listener(self._on_event))
        self.async_on_remove(self.coordinator.async_add_late_listener(self._on_late))
        self.async_on_remove(self.coordinator.async_add_status_listener(self._on_poll))

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        await self._store.async_save(self._data())  # a reload reads it before a delayed save

    @property
    def available(self) -> bool:
        return True  # history is still worth reading while the controller is away

    def _save(self) -> None:
        self._entries = self._entries[-MAX_ENTRIES:]
        self._store.async_delay_save(self._data, 5)

    def _data(self) -> dict[str, Any]:
        return {"entries": self._entries, "open": self._open}

    @callback
    def _on_poll(self) -> None:
        """Called before the poll's own readings are in, so with the last ones."""
        if self.coordinator.data.areas is self._reading:
            return  # the last ones couldn't be read: these were kept from before
        self._reading = self.coordinator.data.areas
        if self._reconcile(_READINGS_TO_DIFFER):
            self._save()
            self.async_write_ha_state()

    def _is_armed(self, name: str) -> bool | None:
        """By the live status; None while that's unknown or in between. An area
        that no longer exists isn't armed."""
        codes = {
            status.state_code if (status := self.coordinator.data.areas.get(area.id)) and status.known else None
            for area in self.coordinator.site.areas.values()
            if area.name == name
        }
        if codes & {128, 130}:  # armed, entry delay
            return True
        return False if codes <= {0, *AREA_NOT_READY} else None

    def _reconcile(self, readings: int) -> bool:
        """The log can have gaps, so the live status decides what is armed."""
        if not self.coordinator.site.areas:
            return False  # the list couldn't be read
        changed = False
        for name in {area.name for area in self.coordinator.site.areas.values()} | set(self._open):
            armed = self._is_armed(name)
            if armed is None or armed == (name in self._open):
                self._differs.pop(name, None)
                continue
            self._differs[name] = self._differs.get(name, 0) + 1
            if self._differs[name] < readings:
                continue
            del self._differs[name]
            now = dt_util.now().replace(microsecond=0).isoformat()
            if armed:
                self._open[name] = {
                    "start": now, "summary": f"{name} armed", "description": _START_UNKNOWN, "area": name,
                }
            else:
                item = self._open.pop(name)
                self._entries.append(
                    {**item, "end": now, "description": f"{item['description']}\n{_END_UNKNOWN}"}
                )
            changed = True
        return changed

    @callback
    def _on_event(self, parsed: ParsedEvent) -> None:
        if self._record(parsed):
            self._save()
            self.async_write_ha_state()

    @callback
    def _on_late(self, parsed: ParsedEvent) -> None:
        if self._record_late(parsed):
            self._save()
            self.async_write_ha_state()

    def _record_late(self, parsed: ParsedEvent) -> bool:
        """Record an older line, which may be here already or be out of date."""
        if parsed.event.time is None:
            return False
        area, when = parsed.subject or "Controller", _when(parsed)
        for item in [*self._entries, *self._open.values()]:
            if item["area"] != area:
                continue
            if when.isoformat() in (item["start"], item.get("end")) and parsed.event.text in item["description"].split("\n"):
                return False
            # Older than a period that's over (an alarm's entry isn't one): so is this.
            over = "end" in item and item["summary"].startswith(f"{area} armed")
            if parsed.event_type == "armed" and over and when < datetime.fromisoformat(item["end"]):
                return False
        started = self._open.get(area)
        if (
            started
            and parsed.event_type == "armed"
            and when < datetime.fromisoformat(started["start"])
            and started["description"] != _START_UNKNOWN
        ):
            return False
        return self._record(parsed, late=True)

    def _record(self, parsed: ParsedEvent, *, late: bool = False) -> bool:
        if parsed.kind not in (KIND_AREA, KIND_EMERGENCY):
            return False
        area = parsed.subject or "Controller"
        when = _when(parsed).isoformat()
        who = self.coordinator.actor_name(parsed, late=late)
        by = f" by {who}" if who else ""
        kind = parsed.event_type
        self._differs.pop(area, None)  # the log has caught up
        if parsed.kind == KIND_AREA and kind == "armed":
            before = self._open.get(area)
            if before and before["start"] != when and not (
                # This line is the arming that wasn't in the log.
                before["description"] == _START_UNKNOWN
                and _when(parsed) <= datetime.fromisoformat(before["start"]) + CLOCK_SLACK
            ):
                self._entries.append({**before, "end": when})  # armed in another mode now
            self._open[area] = {
                "start": when,
                "summary": f"{area} armed {parsed.mode or 'away'}{by}",
                "description": parsed.event.text,
                "area": area,
            }
        elif parsed.kind == KIND_AREA and kind == "disarmed":
            started = self._open.get(area)
            if started and not (
                # Older than this period, so it's the disarm of the one before.
                (late or started["description"] == _START_UNKNOWN)
                and _when(parsed) < datetime.fromisoformat(started["start"])
            ):
                del self._open[area]
                self._entries.append(
                    {**started, "end": when, "description": f"{started['description']}\n{parsed.event.text}"}
                )
            else:
                return self._correct_end(area, parsed)
        elif kind in ("alarm", "failed_to_arm") or parsed.kind == KIND_EMERGENCY:
            label = {"alarm": "Alarm", "failed_to_arm": "Failed to arm"}.get(kind, kind.capitalize())
            self._entries.append(
                {
                    "start": when,
                    "end": (_when(parsed) + _MARK).isoformat(),
                    "summary": f"{label}: {area}{by}",
                    "description": parsed.event.text,
                    "area": area,
                }
            )
        else:
            return False
        return True

    def _correct_end(self, area: str, parsed: ParsedEvent) -> bool:
        """Put a disarm read late in the period that _reconcile had to end without it."""
        last = next(
            (e for e in reversed(self._entries) if e["area"] == area and e["summary"].startswith(f"{area} armed")),
            None,
        )
        if (
            last is None
            or not last["description"].endswith(_END_UNKNOWN)
            or not datetime.fromisoformat(last["start"])
            <= _when(parsed)
            <= datetime.fromisoformat(last["end"]) + CLOCK_SLACK
        ):
            return False
        last["end"] = _when(parsed).isoformat()
        last["description"] = last["description"].removesuffix(_END_UNKNOWN) + parsed.event.text
        return True

    def _all(self) -> list[CalendarEvent]:
        now = dt_util.now()
        events = []
        for item in self._entries:
            start, end = dt_util.parse_datetime(item["start"]), dt_util.parse_datetime(item["end"])
            if start and end:
                if item["summary"].startswith(f"{item['area']} armed"):
                    # Over, even if the controller's clock is ahead.
                    start, end = min(start, now - timedelta(seconds=1)), min(end, now)
                events.append(
                    CalendarEvent(start=start, end=max(end, start + timedelta(seconds=1)),
                                  summary=item["summary"], description=item.get("description"),
                                  location=item.get("area"))
                )
        for item in self._open.values():  # still armed: runs until now
            start = dt_util.parse_datetime(item["start"])
            if start:
                start = min(start, now)  # the controller's clock may be ahead
                events.append(
                    CalendarEvent(start=start, end=now + _MARK,
                                  summary=item["summary"], description=item.get("description"),
                                  location=item.get("area"))
                )
        return sorted(events, key=lambda e: e.start)

    @property
    def event(self) -> CalendarEvent | None:
        """The current armed period or alarm, else the most recent entry."""
        events = self._all()
        now = dt_util.now()
        return next((e for e in reversed(events) if e.start <= now < e.end), events[-1] if events else None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        return [e for e in self._all() if e.end > start_date and e.start < end_date]
