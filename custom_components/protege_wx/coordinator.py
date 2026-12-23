"""Discovery, polling and event handling for the ICT Protege WX integration.

Polling is split so the controller isn't asked for more than it needs:

* every tick (default 1 s): area status, input status and the latest page of
  the event log. These carry arming, motion and "who did what";
* door, trouble-input and output status: when an event says something
  relevant changed, and at least every ``FULL_REFRESH_SECONDS``;
* controller health: every ``HEALTH_REFRESH_SECONDS``.

All of it goes over the client's single session, one request at a time.
"""
from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from aioprotegewx import (
    NO_RECORD,
    TBL_AREAS,
    TBL_DOORS,
    TBL_INPUT_TYPES,
    TBL_INPUTS,
    TBL_OUTPUTS,
    TBL_TROUBLE_INPUTS,
    AreaStatus,
    DoorStatus,
    EventParser,
    InputStatus,
    OutputStatus,
    ParsedEvent,
    ProtegeAuthError,
    ProtegeClient,
    ProtegeCommandError,
    ProtegeError,
    ProtegeEvent,
)
from aioprotegewx.events import (
    KIND_ACCESS,
    KIND_AREA,
    KIND_DOOR,
    KIND_EMERGENCY,
    KIND_INPUT,
    KIND_NOISE,
    KIND_TROUBLE,
)
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    BUSY_SECONDS,
    DEFAULT_ENTRY_DELAY,
    DEFAULT_EXIT_DELAY,
    DEFAULT_IDLE_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_EMERGENCY,
    EVENT_FAILED_TO_ARM,
    EVENT_HISTORY,
    EVENT_LOG,
    EVENT_LOGBOOK,
    FULL_REFRESH_SECONDS,
    HEALTH_REFRESH_SECONDS,
    OPT_CODE_UNLOCK_REQUIRED,
    OPT_DELAYS,
    OPT_IDLE_SCAN_INTERVAL,
    OPT_NOTIFY_FAILED_ARM,
    OPT_OUTPUTS,
    OPT_OUTPUTS_PIN,
    OPT_SCAN_INTERVAL,
)
from .describe import describe
from .health import entry_health
from .users import UserCodes

_LOGGER = logging.getLogger(__name__)

# Events that mean door / trouble / output status is worth re-reading now.
_FULL_REFRESH_KINDS = {KIND_DOOR, KIND_ACCESS, KIND_TROUBLE}
# Keep this many event keys to recognise lines already seen.
_SEEN_LIMIT = 500
# Events older than this are history after an outage, not news: kept, but not sent
# to automations. By the controller's clock: older than the newest line read or,
# when the log went unread for longer than this, than the controller's time now.
_STALE_SECONDS = 120
# On the first read after a start or restart, these events (and emergencies) from
# the last few minutes are still announced (marked replayed), so an alarm, duress or
# failure to arm that happened while Home Assistant was restarting isn't lost.
# After an outage they count as history only when older than this.
_REPLAY_SECONDS = 600
# The controller's clock may be this far from ours before a time isn't believed.
CLOCK_SLACK = timedelta(minutes=3)
_REPLAY_TYPES = {(KIND_AREA, "alarm"), (KIND_AREA, "failed_to_arm"), (KIND_DOOR, "forced_open")}
# After an outage the newest page may all be new; read back this many pages to
# find where we left off.
_MAX_PAGES_BACK = 3

# Polls that may fail in a row, keeping the last readings, before entities
# go unavailable: one dropped request shouldn't blank the whole controller.
TOLERATED_POLL_FAILURES = 2
# A status table refused this many polls in a row reads as empty (its
# entities go unavailable). Fewer keep the last readings: a busy controller
# refuses now and then too.
REFUSALS_BEFORE_EMPTY = 3

ARM_OK = "ok"
ARM_FAILED = "failed"
ARM_UNCONFIRMED = "unconfirmed"


class PinGuard:
    """Slows down PIN guessing: after ``MAX_FAILURES`` wrong PINs within
    ``WINDOW`` seconds, or ``DAY_FAILURES`` within a day, every PIN is refused
    for ``LOCKOUT`` seconds, doubling with each lockout up to ``MAX_LOCKOUT``. A
    day without a lockout starts afresh.

    A right PIN forgives nothing, or anyone with a PIN of their own could guess
    the others' without limit. ``MAX_LOCKOUT`` is short, so that neither a
    guesser nor a child with a tablet shuts the household out for long; it still
    leaves a guesser only about 40 tries a day.

    Kept in a Store (wall-clock times), so a restart doesn't reset it.
    """

    MAX_FAILURES = 5
    WINDOW = 300.0
    DAY_FAILURES = 20
    DAY = 86400.0
    LOCKOUT = 300.0  # not less than WINDOW, whose failures would lock again
    MAX_LOCKOUT = 3600.0

    def __init__(
        self, store: Store[dict[str, Any]] | None = None, saved: dict[str, Any] | None = None
    ) -> None:
        saved = saved or {}
        self.store = store
        self._failures: deque[float] = deque(float(t) for t in saved.get("failures", []))
        # Capped: 0.13.0 and earlier saved lockouts of up to a day.
        self._locked_until = min(
            float(saved.get("locked_until", 0.0)), time.time() + self.MAX_LOCKOUT
        )
        self.lockouts = int(saved.get("lockouts", 0))  # in a row, without a day's gap
        self.lock = asyncio.Lock()

    def _data(self) -> dict[str, Any]:
        return {
            "failures": list(self._failures),
            "locked_until": self._locked_until,
            "lockouts": self.lockouts,
        }

    def _save(self) -> None:
        if self.store is not None:
            self.store.async_delay_save(self._data, 0)

    def check_allowed(self) -> None:
        from homeassistant.exceptions import ServiceValidationError

        left = self._locked_until - time.time()
        if left > 0:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="pin_locked_out",
                translation_placeholders={"minutes": str(math.ceil(left / 60))},
            )

    def record_failure(self) -> float | None:
        """Count a wrong PIN. Returns the lockout in seconds if this started one."""
        now = time.time()
        if now - self._locked_until > self.DAY:
            self.lockouts = 0
        self._failures.append(now)
        while now - self._failures[0] > self.DAY:
            self._failures.popleft()
        recent = sum(now - when < self.WINDOW for when in self._failures)
        lockout = None
        if recent >= self.MAX_FAILURES or len(self._failures) >= self.DAY_FAILURES:
            lockout = min(self.MAX_LOCKOUT, self.LOCKOUT * 2**self.lockouts)
            self._locked_until = now + lockout
            self.lockouts += 1
        self._save()
        return lockout


def _pin_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.pin_guard")


async def async_entry_pin_guard(hass: HomeAssistant, entry_id: str) -> PinGuard:
    """The PIN guard for an entry, kept across reloads and restarts so neither
    resets a lockout. Removed with the entry."""
    data: dict[Any, Any] = hass.data.setdefault(DOMAIN, {})
    key = ("pin_guard", entry_id)
    if key not in data:
        store = _pin_store(hass, entry_id)
        saved = await store.async_load()
        data.setdefault(key, PinGuard(store, saved))
    guard: PinGuard = data[key]
    return guard


async def async_remove_pin_guard(hass: HomeAssistant, entry_id: str) -> None:
    guard: PinGuard | None = hass.data.get(DOMAIN, {}).pop(("pin_guard", entry_id), None)
    # The guard's own store, so a save it has scheduled is cancelled too.
    store = guard.store if guard and guard.store else _pin_store(hass, entry_id)
    await store.async_remove()


@dataclass
class AreaInfo:
    """Static details of an area."""

    id: int
    name: str
    stay_enabled: bool = True
    instant_enabled: bool = True
    has_inputs: bool | None = None  # None = unknown (details not readable)
    exit_delay: int | None = None  # seconds, when the controller says
    entry_delay: int | None = None
    # Timing fields from the area's programming, for diagnostics: the field
    # names vary between firmware versions.
    timing_fields: dict[str, str] = field(default_factory=dict)


@dataclass
class DoorInfo:
    """Static details of a door."""

    id: int
    name: str
    has_position_input: bool = False


@dataclass
class InputInfo:
    """Static details of an input (zone)."""

    id: int
    name: str
    areas: list[int] = field(default_factory=list)
    # area id -> zone type name ("Instant", "Stay Delay", ...)
    zone_types: dict[int, str] = field(default_factory=dict)
    details_known: bool = False

    @property
    def in_use(self) -> bool:
        """An input with no area is spare. Unknown details count as in use."""
        return bool(self.areas) or not self.details_known

    def armed_in_stay(self, area_id: int) -> bool:
        """Stay-type zones are left out when an area is stay-armed."""
        return "stay" not in self.zone_types.get(area_id, "").lower()


@dataclass
class ProtegeSite:
    """Everything discovered about a controller at setup."""

    serial: str | None
    firmware: str | None
    model: str
    areas: dict[int, AreaInfo]
    doors: dict[int, DoorInfo]
    inputs: dict[int, InputInfo]
    trouble_inputs: dict[int, str]
    outputs: dict[int, str]

    def area_by_name(self, name: str) -> AreaInfo | None:
        return next((a for a in self.areas.values() if a.name == name), None)

    def door_by_name(self, name: str) -> DoorInfo | None:
        return next((d for d in self.doors.values() if d.name == name), None)

    def input_by_name(self, name: str) -> InputInfo | None:
        return next((i for i in self.inputs.values() if i.name == name), None)


@dataclass
class ProtegeState:
    """One poll of live status."""

    areas: dict[int, AreaStatus] = field(default_factory=dict)
    doors: dict[int, DoorStatus] = field(default_factory=dict)
    inputs: dict[int, InputStatus] = field(default_factory=dict)
    trouble_inputs: dict[int, InputStatus] = field(default_factory=dict)
    outputs: dict[int, OutputStatus] = field(default_factory=dict)
    health: dict[str, str] = field(default_factory=dict)
    health_troubles: list[str] = field(default_factory=list)
    event_seq: int = 0  # increases whenever new events arrive
    # Number of the poll that last read door status (see polls_started).
    doors_poll_id: int = 0


def _valid_id(value: str | None) -> int | None:
    try:
        number = int(value or "")
    except ValueError:
        return None
    return None if number in (NO_RECORD, 4294967295) or number < 0 else number


def _flag(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() == "true"


async def _names(client: ProtegeClient, table: str) -> dict[int, str]:
    try:
        return await client.list_records(table)
    except ProtegeAuthError:
        raise
    except ProtegeError as err:
        _LOGGER.debug("Could not list %s: %s", table, err)
        return {}


async def readable[T](read: Awaitable[dict[int, T]]) -> dict[int, T]:
    """A status table the controller refuses reads as empty, as a "FAIL" reply
    does. For one-off reads (discovery, setup); polls use ``_status``, which
    keeps the last readings through a refusal or two.
    """
    try:
        return await read
    except ProtegeCommandError as err:
        _LOGGER.debug("Status read refused: %s", err)
        return {}


async def _detail(client: ProtegeClient, table: str, rec_id: int) -> dict[str, str]:
    try:
        return await client.get_record(table, rec_id)
    except ProtegeAuthError:
        raise
    except ProtegeError as err:
        _LOGGER.debug("Could not read %s %s: %s", table, rec_id, err)
        return {}


# Field names the controller may use for an area's delays (seconds).
_EXIT_DELAY_FIELDS = ("ExitTimeSeconds", "ExitDelay", "ExitDelayTime", "ExitTime", "AreaExitDelay")
_ENTRY_DELAY_FIELDS = ("EntryTimeSeconds", "EntryDelay", "EntryDelayTime", "EntryTime", "AreaEntryDelay")


def _seconds(detail: dict[str, str], fields: tuple[str, ...]) -> int | None:
    for field_name in fields:
        try:
            value = int(str(detail.get(field_name, "")).strip())
        except ValueError:
            continue
        if 0 < value <= 3600:
            return value
    return None


async def async_discover(client: ProtegeClient) -> ProtegeSite:
    """Read names and the details that decide which entities make sense.

    A restricted operator may not be allowed to read programming records; every
    step falls back to the live status so the integration still works.
    """
    try:
        health = await client.health_values()
    except ProtegeAuthError:
        raise
    except ProtegeError:
        health = {}

    area_names = await _names(client, TBL_AREAS)
    door_names = await _names(client, TBL_DOORS)
    input_names = await _names(client, TBL_INPUTS)
    trouble_names = await _names(client, TBL_TROUBLE_INPUTS)
    output_names = await _names(client, TBL_OUTPUTS)
    zone_type_names = await _names(client, TBL_INPUT_TYPES)

    # Fall back to whatever the live status reports, with generic names.
    for ids, names, label in (
        (await readable(client.area_status()), area_names, "Area"),
        (await readable(client.door_status()), door_names, "Door"),
        (await readable(client.input_status()), input_names, "Input"),
        (await readable(client.trouble_input_status()), trouble_names, "Trouble input"),
        (await readable(client.output_status()), output_names, "Output"),
    ):
        for rec_id in ids:
            names.setdefault(rec_id, f"{label} {rec_id}")

    inputs: dict[int, InputInfo] = {}
    for rec_id, name in sorted(input_names.items()):
        detail = await _detail(client, TBL_INPUTS, rec_id)
        member_of: list[int] = []
        zone_types: dict[int, str] = {}
        for slot in ("1", "2", "3", "4"):
            area = _valid_id(detail.get(f"Area{slot}"))
            if area is None:
                continue
            member_of.append(area)
            zone_type = _valid_id(detail.get(f"ZoneType{slot}"))
            if zone_type is not None:
                zone_types[area] = zone_type_names.get(zone_type, "")
        inputs[rec_id] = InputInfo(rec_id, name, member_of, zone_types, details_known=bool(detail))

    details_known = any(info.details_known for info in inputs.values())
    areas: dict[int, AreaInfo] = {}
    for rec_id, name in sorted(area_names.items()):
        detail = await _detail(client, TBL_AREAS, rec_id)
        areas[rec_id] = AreaInfo(
            rec_id,
            name,
            stay_enabled=_flag(detail.get("EnableStayArming"), True),
            instant_enabled=_flag(detail.get("EnableInstantArming"), True),
            exit_delay=_seconds(detail, _EXIT_DELAY_FIELDS),
            entry_delay=_seconds(detail, _ENTRY_DELAY_FIELDS),
            timing_fields={
                k: str(v) for k, v in detail.items()
                if any(word in k.lower() for word in ("delay", "time", "exit", "entry"))
            },
            has_inputs=(
                any(rec_id in info.areas for info in inputs.values()) if details_known else None
            ),
        )

    doors: dict[int, DoorInfo] = {}
    for rec_id, name in sorted(door_names.items()):
        detail = await _detail(client, TBL_DOORS, rec_id)
        doors[rec_id] = DoorInfo(
            rec_id,
            name,
            has_position_input=_valid_id(detail.get("DoorPositionInput")) is not None,
        )

    return ProtegeSite(
        serial=(health.get("SerialNumber") or "").strip() or None,
        firmware=(health.get("WXVersion") or "").strip() or None,
        model="Protege WX",
        areas=areas,
        doors=doors,
        inputs=inputs,
        trouble_inputs=dict(sorted(trouble_names.items())),
        outputs=dict(sorted(output_names.items())),
    )


class ProtegeCoordinator(DataUpdateCoordinator[ProtegeState]):
    """Polls live status and the event log over the client's single session."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ProtegeClient,
        site: ProtegeSite,
        pin_guard: PinGuard,
    ) -> None:
        interval = entry.options.get(OPT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
            always_update=False,
        )
        self.client = client
        self.site = site
        # Adaptive polling: the fast interval while anything is happening, the idle one otherwise.
        self.fast_interval = timedelta(seconds=interval)
        self.idle_interval = timedelta(
            seconds=max(interval, int(entry.options.get(OPT_IDLE_SCAN_INTERVAL, DEFAULT_IDLE_SCAN_INTERVAL)))
        )
        self._busy_until = time.monotonic() + BUSY_SECONDS
        self.parser = EventParser(
            (a.name for a in site.areas.values()),
            (d.name for d in site.doors.values()),
            (i.name for i in site.inputs.values()),
            site.trouble_inputs.values(),
        )
        self._poll_outputs = bool(entry.options.get(OPT_OUTPUTS))
        self._notify_failed_arm = entry.options.get(OPT_NOTIFY_FAILED_ARM, True)
        # None = never read, so the first poll always reads everything.
        self._last_full: float | None = None
        # Polls are numbered so a caller can tell a fresh door reading from
        # one that was already under way when it sent a command.
        self.polls_started = 0
        self._last_health: float | None = None
        self._seen: set[tuple[Any, ...]] = set()
        self._seen_order: deque[tuple[Any, ...]] = deque()
        self._events_primed = False
        self._events_read_at: datetime | None = None
        # id() of events announced late on the first read; each is removed
        # once dispatched, so ids can't be reused by later events.
        self._replayed: set[int] = set()
        self._event_seq = 0
        self.history: deque[ParsedEvent] = deque(maxlen=EVENT_HISTORY)
        self._event_listeners: list[Callable[[ParsedEvent], None]] = []
        self._late_listeners: list[Callable[[ParsedEvent], None]] = []
        # Who used Home Assistant to control an area: area id -> (name, time).
        self.ha_actor: dict[int, tuple[str, float]] = {}
        # Per area: the mode Home Assistant last asked to arm in, and when.
        self.arm_attempts: dict[int, tuple[str, float]] = {}
        self.events_supported = True
        # Home Assistant arm modes turned off per area ("away", "home", "night"),
        # set by the area's "Allow arm ..." switches.
        self.blocked_modes: dict[int, set[str]] = {}
        self.pin_guard = pin_guard
        self.codes = UserCodes(dict(entry.options))
        # (monotonic time received, area name, zones) for recent arm failures.
        self.recent_failures: deque[tuple[float, str, list[str]]] = deque(maxlen=10)
        # Connection health, for the connection sensor and Repairs.
        self.last_success: datetime | None = None
        self.response_times: deque[float] = deque(maxlen=30)  # seconds per poll
        self._last_page_empty = False
        self._health_read_at: float | None = None  # when health was last read OK
        self.health = entry_health(hass, entry.entry_id)
        self._delay_options: dict[str, Any] = dict(entry.options.get(OPT_DELAYS, {}))
        # Per area: the zone that set the alarm off (kept until disarmed), and
        # when the current exit or entry delay ends.
        self.alarm_cause: dict[int, str | None] = {}
        self.delay_ends: dict[int, tuple[str, datetime] | None] = {}
        # Per input: when it last opened.
        self.last_triggered: dict[int, datetime] = {}
        # Controller clock minus Home Assistant's, from fresh event lines (s).
        self.clock_drift: deque[float] = deque(maxlen=7)
        # Polls failed in a row (see TOLERATED_POLL_FAILURES).
        self.poll_failures = 0
        # Status table -> reads refused in a row (see REFUSALS_BEFORE_EMPTY).
        self.refusals: dict[str, int] = {}
        # Told after every poll, failed or not (the coordinator itself only
        # tells entities about the first of a run of failures).
        self._status_listeners: list[Callable[[], None]] = []

    # ── event listeners ────────────────────────────────────────────────────

    @callback
    def async_add_event_listener(self, listener: Callable[[ParsedEvent], None]) -> CALLBACK_TYPE:
        """Call ``listener`` for every new, meaningful event-log line."""
        self._event_listeners.append(listener)

        @callback
        def remove() -> None:
            self._event_listeners.remove(listener)

        return remove

    @callback
    def async_add_late_listener(self, listener: Callable[[ParsedEvent], None]) -> CALLBACK_TYPE:
        """Call ``listener`` for lines that are history, not news: for keeping
        records only. Those read before it was added are in ``history``."""
        self._late_listeners.append(listener)

        @callback
        def remove() -> None:
            self._late_listeners.remove(listener)

        return remove

    def input_area_armed(self, input_id: int) -> bool:
        """Is any area this input belongs to armed, arming or in entry delay?"""
        info = self.site.inputs.get(input_id)
        if self.data is None or info is None:
            return True  # unknown: assume armed (safer)
        for area_id in info.areas or list(self.site.areas):
            status = self.data.areas.get(area_id)
            if status is None or not status.known or status.is_armed_or_arming:
                return True
        return False

    async def async_authorise(self, code: str | None, action: str) -> str | None:
        """Check a PIN for ``action`` ("arm" or "disarm") through the PIN guard.
        Returns the user's name (None when PINs are off); raises when refused."""
        from homeassistant.exceptions import ServiceValidationError

        # One check at a time, so parallel guesses can't all pass the lockout
        # check before any of them is counted.
        async with self.pin_guard.lock:
            self.pin_guard.check_allowed()
            result = await self.hass.async_add_executor_job(self.codes.check, code, action)
            if result.allowed:
                return result.user
            if result.reason == "no_code":
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_code")
            # A disabled, expired, out-of-schedule or not permitted user's PIN
            # counts and answers like a wrong one, so a guesser can't tell that
            # it's real, or whose it is. The reason is only in Home Assistant's log.
            _LOGGER.info("A PIN was refused: %s", result.reason)
            if lockout := self.pin_guard.record_failure():
                persistent_notification.async_create(
                    self.hass,
                    "Too many wrong PINs, so every Home Assistant PIN for this controller is "
                    f"blocked for {int(lockout // 60)} minutes. Each lockout within a day of the "
                    "last one doubles, up to an hour. The controller's own keypads still work. If "
                    "that wasn't someone you know, check who can reach your dashboards.",
                    title="Protege WX PINs locked",
                    notification_id=f"{DOMAIN}_pin_lockout_{self.config_entry.entry_id}",
                )
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_code")

    @property
    def unlock_needs_code(self) -> bool:
        """Unlocking a door needs a PIN: turned on in the options, and users exist."""
        return self.codes.enabled and bool(
            self.config_entry.options.get(OPT_CODE_UNLOCK_REQUIRED, False)
        )

    def output_needs_code(self, rec_id: int) -> bool:
        """Turning this output on needs a PIN: picked in the options, and users exist."""
        return self.codes.enabled and str(rec_id) in self.config_entry.options.get(OPT_OUTPUTS_PIN, [])

    async def async_authorise_unlock(self, code: str | None) -> None:
        """When unlocking needs a PIN, check it like a disarm PIN."""
        if self.unlock_needs_code:
            await self.async_authorise(code, "disarm")

    async def async_authorise_bypass(self, input_id: int, code: str | None) -> None:
        """Bypassing weakens the alarm. When PINs are set up, it needs a PIN
        allowed to disarm; without a PIN it's only allowed while disarmed."""
        from homeassistant.exceptions import ServiceValidationError

        if not self.codes.enabled:
            return
        if code:
            await self.async_authorise(code, "disarm")
            return
        if self.input_area_armed(input_id):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="bypass_while_armed"
            )

    def is_own_operator(self, by: str) -> bool:
        """Was this event done by the operator this integration logs in as?
        Events show the operator's display name ("Home Assistant"), which can
        differ from the login name ("homeassistant") only in case and spaces."""
        def norm(text: str) -> str:
            return "".join(text.lower().split())

        return norm(by) == norm(self.client.username)

    def last_area_event(self, area_name: str) -> ParsedEvent | None:
        for parsed in reversed(self.history):
            if parsed.kind == KIND_AREA and parsed.subject == area_name and parsed.by:
                return parsed
        return None

    # ── polling ────────────────────────────────────────────────────────────

    @callback
    def async_poll_outputs(self) -> None:
        """An output switch is enabled: read outputs too, from the next poll."""
        if not self._poll_outputs:
            self._poll_outputs = True
            self._last_full = None

    async def async_refresh(self) -> None:
        """Finish the read even if the caller is cancelled (an automation restarted
        mid-command): a cancelled read makes every entity unavailable until the next
        poll, and Home Assistant skips commands to unavailable entities."""
        await asyncio.shield(
            self.config_entry.async_create_task(self.hass, super().async_refresh(), "protege_wx refresh")
        )

    async def async_refresh_all(self) -> None:
        """Re-read everything now (after a command), not just areas and inputs."""
        self._last_full = None
        self.mark_busy()
        await self.async_refresh()

    def mark_busy(self) -> None:
        """Poll fast for a while (after a command, an event or a change)."""
        self._busy_until = time.monotonic() + BUSY_SECONDS
        if self.update_interval != self.fast_interval:
            self.update_interval = self.fast_interval

    @staticmethod
    def _activity(previous: ProtegeState | None, state: ProtegeState) -> bool:
        """Something is going on: a delay running, an alarm, or zones/doors changing."""
        for area in state.areas.values():
            if area.state in ("exit_delay", "entry_delay", "disarm_delay", "code_delay"):
                return True
            if area.in_alarm:
                return True
        if previous is None:
            return True
        if any(
            (old := previous.inputs.get(rec)) is None or old.is_open != new.is_open
            for rec, new in state.inputs.items()
        ):
            return True
        return any(
            (was := previous.doors.get(rec)) is None
            or (was.lock_code, was.position_code) != (now.lock_code, now.position_code)
            for rec, now in state.doors.items()
        )

    @staticmethod
    def _keys(page: list[ProtegeEvent]) -> list[tuple[Any, ...]]:
        """Identity of each line in a page. Identical lines in the same second
        (e.g. two denied cards) are told apart by their order in the page."""
        counts: dict[tuple[str, str], int] = {}
        keys = []
        for event in page:
            base = event.key
            counts[base] = counts.get(base, 0) + 1
            keys.append((*base, counts[base]))
        return keys

    async def _read_events(self) -> list[tuple[tuple[Any, ...], ProtegeEvent]]:
        """Read the latest page; return the (key, event) pairs not seen yet.

        Nothing is marked as seen here: that happens only once the whole update
        has succeeded, so a failed poll can't swallow a "Failure To ARM" line.
        """
        if not self.events_supported:
            return []
        try:
            page = await self.client.events("Latest")
        except ProtegeAuthError:
            raise
        except ProtegeError as err:
            _LOGGER.debug("Event log not readable: %s", err)
            self._last_page_empty = True
            return []
        # A real controller's log is never empty; an empty page usually means
        # the operator isn't allowed to read it (the reply is a bare FAIL).
        self._last_page_empty = not page
        fresh = [(key, event) for key, event in zip(self._keys(page), page, strict=True)
                 if key not in self._seen]
        if self._events_primed and self._seen and page and len(fresh) == len(page):
            # Every line on the newest page is new: more happened since the last
            # read than one page holds. Read back until a known line turns up.
            known = {key for key, _ in fresh}
            for _ in range(_MAX_PAGES_BACK):
                try:
                    older = await self.client.events("Previous")
                except ProtegeAuthError:
                    raise
                except ProtegeError:
                    break
                if not older:
                    break
                new = [(key, event) for key, event in zip(self._keys(older), older, strict=True)
                       if key not in self._seen and key not in known]
                known.update(key for key, _ in new)
                fresh = new + fresh
                if len(new) < len(older):
                    break  # reached lines we had already seen
        return fresh

    def _file(self, parsed: ParsedEvent) -> None:
        self.history.append(parsed)
        self.hass.loop.call_soon(self._tell, self._late_listeners, parsed)

    def _commit_events(self, fresh: list[tuple[tuple[Any, ...], ProtegeEvent]]) -> list[ParsedEvent]:
        """Mark lines as seen; return the meaningful ones that are news."""
        read_at = dt_util.utcnow()
        # After a gap, even the newest line may be from long ago.
        gap = (
            self._events_read_at is not None
            and (read_at - self._events_read_at).total_seconds() > _STALE_SECONDS
        )
        if not self._last_page_empty:
            self._events_read_at = read_at
        for key, _ in fresh:
            self._seen.add(key)
            self._seen_order.append(key)
        while len(self._seen_order) > _SEEN_LIMIT:
            self._seen.discard(self._seen_order.popleft())
        parsed = [self.parser.parse(event) for _, event in fresh]
        meaningful = [p for p in parsed if p.kind != KIND_NOISE]
        if not self._events_primed:
            if self._last_page_empty:
                return []  # not read yet: the first page that is will be the history
            # The first page is history, not news: keep it for context only,
            # except alarms, emergencies and failures to arm from the last few
            # minutes, which happened while Home Assistant wasn't watching.
            self._events_primed = True
            local_now = dt_util.now().replace(tzinfo=None)
            late = []
            for p in meaningful:
                # abs: the controller's clock may be ahead of ours.
                recent = p.event.time and abs((local_now - p.event.time).total_seconds()) <= _REPLAY_SECONDS
                urgent = p.kind == KIND_EMERGENCY or (p.kind, p.event_type) in _REPLAY_TYPES
                if recent and urgent:
                    late.append(p)
                    self._replayed.add(id(p))
                else:
                    self._file(p)
            if late:
                _LOGGER.info("Announcing %d alarm event(s) from while Home Assistant was starting", len(late))
            return late
        times = [p.event.time for p in meaningful if p.event.time]
        if not times:
            return meaningful
        newest = max(times)
        if gap:
            drift = statistics.median(self.clock_drift) if self.clock_drift else 0.0
            newest = max(newest, dt_util.now().replace(tzinfo=None) + timedelta(seconds=drift))
        news = []
        for p in meaningful:
            limit = _REPLAY_SECONDS if (p.kind, p.event_type) in _REPLAY_TYPES else _STALE_SECONDS
            if (
                p.kind != KIND_EMERGENCY  # an emergency is always news, however late
                and p.event.time
                and (newest - p.event.time).total_seconds() > limit
            ):
                self._file(p)  # caught up after an outage: not news
            else:
                news.append(p)
        if news and len(fresh) <= 3 and not gap:
            # A line read within a poll of happening says how far the
            # controller's clock is from ours (controller time is local).
            local_now = dt_util.now().replace(tzinfo=None)
            self.clock_drift.append((newest - local_now).total_seconds())
            self.health.check_clock(self.clock_drift)
        return news

    async def _async_update_data(self) -> ProtegeState:
        started = time.monotonic()
        try:
            state = await self._async_poll()
        except UpdateFailed as err:
            self.poll_failures += 1
            self._record_failure()
            if self.data is not None and self.poll_failures <= TOLERATED_POLL_FAILURES:
                _LOGGER.debug("Poll failed (%d in a row), keeping the last readings: %s",
                              self.poll_failures, err)
                return self.data
            raise
        except ConfigEntryAuthFailed:
            self.health.record_success()  # it answered, and polling stops here
            self._notify_status()
            raise
        self.poll_failures = 0
        if state.event_seq != (self.data.event_seq if self.data else 0) or self._activity(self.data, state):
            self.mark_busy()
        elif time.monotonic() >= self._busy_until:
            self.update_interval = self.idle_interval
        self._track_changes(self.data, state)
        self._record_success(started, state)
        return state

    async def _async_poll(self) -> ProtegeState:
        previous = self.data or ProtegeState()
        now = time.monotonic()
        self.polls_started += 1
        poll_id = self.polls_started
        try:
            fresh = await self._read_events()
            fresh_kinds = {self.parser.parse(event).kind for _, event in fresh}
            state = ProtegeState(
                areas=await self._status("areas", self.client.area_status(), previous.areas),
                inputs=await self._status("inputs", self.client.input_status(), previous.inputs),
                doors=previous.doors,
                trouble_inputs=previous.trouble_inputs,
                outputs=previous.outputs,
                health=previous.health,
                health_troubles=previous.health_troubles,
                event_seq=previous.event_seq,
                doors_poll_id=previous.doors_poll_id,
            )
            if (
                self._last_full is None
                or now - self._last_full >= FULL_REFRESH_SECONDS
                or fresh_kinds & _FULL_REFRESH_KINDS
                or not previous.doors
            ):
                state.doors = await self._status("doors", self.client.door_status(), previous.doors)
                state.doors_poll_id = poll_id
                state.trouble_inputs = await self._status("trouble_inputs", self.client.trouble_input_status(), previous.trouble_inputs)
                if self._poll_outputs:
                    state.outputs = await self._status("outputs", self.client.output_status(), previous.outputs)
                self._last_full = now
            if self._last_health is None or now - self._last_health >= HEALTH_REFRESH_SECONDS:
                try:
                    state.health = await self.client.health_values()
                    state.health_troubles = await self.client.health_troubles()
                    self._health_read_at = now
                except ProtegeAuthError:
                    raise
                except ProtegeError as err:
                    _LOGGER.debug("Health not readable: %s", err)
                self._last_health = now
        except ProtegeAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="poll_auth_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except (TimeoutError, ProtegeError) as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        meaningful = self._commit_events(fresh)
        if meaningful:
            self._event_seq += 1
            state.event_seq = self._event_seq
            self.hass.loop.call_soon(self._dispatch, meaningful, state)
        return state

    async def _status[T](
        self, table: str, read: Awaitable[dict[int, T]], last: dict[int, T]
    ) -> dict[int, T]:
        """A status table, or the last readings while the controller refuses
        it, until REFUSALS_BEFORE_EMPTY refusals in a row make it empty."""
        try:
            result = await read
            if last and not result:
                # An empty or "FAIL" reply: records don't vanish all at once.
                raise ProtegeCommandError("empty reply")
        except ProtegeCommandError as err:
            refusals = self.refusals[table] = self.refusals.get(table, 0) + 1
            _LOGGER.debug("Status read %s refused (%d in a row): %s", table, refusals, err)
            return {} if refusals >= REFUSALS_BEFORE_EMPTY else last
        self.refusals.pop(table, None)
        return result

    @callback
    def _dispatch(self, events: list[ParsedEvent], state: ProtegeState) -> None:
        for parsed in events:
            self.history.append(parsed)
            # True for an alarm that happened while Home Assistant was restarting.
            replayed = id(parsed) in self._replayed
            self._replayed.discard(id(parsed))
            zones = (
                self.zones_behind_failure(parsed, events, state)
                if parsed.kind == KIND_AREA and parsed.event_type == "failed_to_arm"
                else None
            )
            self._log(parsed, zones)
            self.hass.bus.async_fire(
                EVENT_LOG,
                {
                    "entry_id": self.config_entry.entry_id,
                    "kind": parsed.kind,
                    "subject": parsed.subject,
                    "type": parsed.event_type,
                    "by": parsed.by,
                    "mode": parsed.mode,
                    "method": parsed.method,
                    "text": parsed.event.text,
                    "time": parsed.event.time.isoformat() if parsed.event.time else None,
                    "replayed": replayed,
                },
            )
            if zones is not None:
                self._failed_to_arm(parsed, zones)
            if parsed.kind == KIND_EMERGENCY:
                self._emergency(parsed, replayed)
            self._tell(self._event_listeners, parsed)

    @callback
    def _tell(self, listeners: list[Callable[[ParsedEvent], None]], parsed: ParsedEvent) -> None:
        for listener in list(listeners):
            try:
                listener(parsed)
            except Exception:  # one broken listener mustn't drop the rest
                _LOGGER.exception("Error handling Protege event %s", parsed.event.text)

    # ── per-poll tracking: alarm cause, delays, zone activity ─────────────

    def area_delay(self, area_id: int, phase: str) -> int:
        """Exit or entry delay in seconds: the options, else the controller, else a default."""
        configured = self._delay_options.get(str(area_id), {}).get(phase)
        if configured is not None:
            return int(configured)  # 0 is a valid (instant) delay
        area = self.site.areas.get(area_id)
        known = (area.exit_delay if phase == "exit" else area.entry_delay) if area else None
        return known or (DEFAULT_EXIT_DELAY if phase == "exit" else DEFAULT_ENTRY_DELAY)

    def _track_changes(self, previous: ProtegeState | None, state: ProtegeState) -> None:
        now = dt_util.utcnow()
        for area_id, status in state.areas.items():
            if not status.known:
                continue
            before = previous.areas.get(area_id) if previous else None
            # Exit / entry delay countdown.
            phase = {"exit_delay": "exit", "entry_delay": "entry"}.get(status.state)
            if phase is None:
                self.delay_ends[area_id] = None
            elif before is None or before.state != status.state or not self.delay_ends.get(area_id):
                self.delay_ends[area_id] = (
                    phase, now + timedelta(seconds=self.area_delay(area_id, phase))
                )
            # What set the alarm off.
            if status.in_alarm and not (before and before.in_alarm) and self.alarm_cause.get(area_id) is None:
                self.alarm_cause[area_id] = self._find_cause(area_id, state)
            elif status.state_code is not None and status.state_code < 128:
                self.alarm_cause[area_id] = None  # disarmed: the alarm is over
        for input_id, zone in state.inputs.items():
            zone_before = previous.inputs.get(input_id) if previous else None
            if zone.is_open and zone_before is not None and zone_before.is_open is False:
                self.last_triggered[input_id] = now

    def controller_time_utc(self, when: datetime | None) -> datetime | None:
        """A controller timestamp (local, naive) as UTC, corrected for the
        controller's clock drift once that's known."""
        if when is None:
            return None
        zone = dt_util.get_default_time_zone()
        # In the hour the clocks go back, a local time happens twice: take
        # whichever of the two is nearer now (the controller's log is recent).
        now = dt_util.utcnow()
        candidates = {dt_util.as_utc(when.replace(tzinfo=zone, fold=fold)) for fold in (0, 1)}
        # Prefer a time that isn't in the future (allowing for clock drift).
        past = [c for c in candidates if c <= now + timedelta(minutes=5)] or list(candidates)
        utc = min(past, key=lambda candidate: abs((now - candidate).total_seconds()))
        if len(self.clock_drift) >= 3:
            utc -= timedelta(seconds=statistics.median(self.clock_drift))
        return utc

    def _find_cause(self, area_id: int, state: ProtegeState) -> str | None:
        """The zone most likely to have set the alarm off: the last one in the
        area logged as opening shortly before, else one that's open now."""
        names = {info.name for info in self._area_inputs(area_id, stay=False)}
        cutoff = dt_util.utcnow() - timedelta(seconds=90)
        for parsed in reversed(self.history):
            if parsed.kind == KIND_INPUT and parsed.subject in names and parsed.event_type in ("opened", "alarm"):
                when = self.controller_time_utc(parsed.event.time)
                if when is None or when >= cutoff:
                    return parsed.subject
                break
        recent = [
            (stamp, self.site.inputs[input_id].name)
            for input_id, stamp in self.last_triggered.items()
            if input_id in self.site.inputs and self.site.inputs[input_id].name in names and stamp >= cutoff
        ]
        if recent:
            return max(recent)[1]
        open_now = self.open_zones(area_id, state)
        return open_now[0] if open_now else None

    def _emergency(self, parsed: ParsedEvent, replayed: bool = False) -> None:
        who = self.actor_name(parsed)
        area = parsed.subject
        self.hass.bus.async_fire(
            EVENT_EMERGENCY,
            {
                "entry_id": self.config_entry.entry_id,
                "type": parsed.event_type,
                "area": area,
                "by": who,
                "text": parsed.event.text,
                "time": parsed.event.time.isoformat() if parsed.event.time else None,
                "replayed": replayed,
            },
        )
        self.health.raise_emergency(parsed.event_type, area or "", who or "", parsed.event.text)
        persistent_notification.async_create(
            self.hass,
            f"The controller logged a {parsed.event_type} alarm"
            f"{' in ' + area if area else ''}{' by ' + who if who else ''}: {parsed.event.text}",
            title="Protege WX emergency",
            notification_id=f"{DOMAIN}_emergency_{self.config_entry.entry_id}",
        )

    # ── logbook ────────────────────────────────────────────────────────────

    def actor_name(self, parsed: ParsedEvent, *, late: bool = False) -> str | None:
        """Who did it, naming the Home Assistant user when this integration did
        (not for a ``late`` line: it may be older than that user's command)."""
        if not parsed.by or not self.is_own_operator(parsed.by):
            return parsed.by
        area = self.site.area_by_name(parsed.subject or "") if parsed.kind == KIND_AREA else None
        actor = self.ha_actor.get(area.id) if area and not late else None
        if actor and time.monotonic() - actor[1] < 30:
            return f"{actor[0]} (Home Assistant)"
        return "Home Assistant"

    def _event_entity_id(self, parsed: ParsedEvent) -> str | None:
        """The event entity a line belongs to, so the logbook links to it."""
        obj: AreaInfo | DoorInfo | None
        if parsed.kind == KIND_AREA:
            obj, kind = self.site.area_by_name(parsed.subject or ""), "area"
        elif parsed.kind in (KIND_DOOR, KIND_ACCESS):
            obj, kind = self.site.door_by_name(parsed.subject or ""), "door"
        else:
            obj, kind = None, "controller"
        from .entity import controller_uid

        uid = controller_uid(self)
        unique_id = f"{uid}_{kind}_{obj.id}_events" if obj else f"{uid}_controller_0_events"
        return er.async_get(self.hass).async_get_entity_id("event", DOMAIN, unique_id)

    @callback
    def _log(self, parsed: ParsedEvent, zones: list[str] | None) -> None:
        described = describe(parsed, zones, by=self.actor_name(parsed))
        if described is None:
            return
        name, message = described
        # Lines read late (after an outage) say when they really happened.
        when = self.controller_time_utc(parsed.event.time)
        if when is not None and (dt_util.utcnow() - when).total_seconds() > 90:
            local = dt_util.as_local(when)
            stamp = local.strftime("%H:%M") if local.date() == dt_util.now().date() else local.strftime("%d %b %H:%M")
            message = f"{message} (at {stamp})"
        self.hass.bus.async_fire(
            EVENT_LOGBOOK,
            {"name": name, "message": message, "entity_id": self._event_entity_id(parsed)},
        )

    # ── connection health and Repairs ──────────────────────────────────────

    @property
    def connection_state(self) -> str:
        """connected / reconnecting / backing_off / login_failed."""
        if self.client.auth_failed:
            return "login_failed"
        if time.monotonic() < self.client.guard.backoff_until:
            return "backing_off"
        return "connected" if self.last_update_success and not self.poll_failures else "reconnecting"

    def logins_last_window(self) -> int:
        from aioprotegewx.client import LOGIN_WINDOW

        now = time.monotonic()
        return sum(1 for t in self.client.guard.login_times if now - t <= LOGIN_WINDOW)

    @callback
    def async_add_status_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call ``listener`` after every poll, including repeated failures."""
        self._status_listeners.append(listener)

        @callback
        def remove() -> None:
            self._status_listeners.remove(listener)

        return remove

    @callback
    def _notify_status(self) -> None:
        for listener in list(self._status_listeners):
            listener()

    def _record_failure(self) -> None:
        self.health.record_failure(self.client.host, time.monotonic())
        self._notify_status()

    def _record_success(self, started: float, state: ProtegeState) -> None:
        now = time.monotonic()
        self.response_times.append(now - started)
        self.last_success = dt_util.utcnow()
        self.health.record_success()
        self.health.check_voltage(self._fresh_voltage(state, now), now)
        if self.events_supported:
            self.health.check_event_log(self._last_page_empty, self.client.username, now)
        self._notify_status()

    def _fresh_voltage(self, state: ProtegeState, now: float) -> float | None:
        """The supply voltage, only if health was read recently."""
        if self._health_read_at is None or now - self._health_read_at > 2 * HEALTH_REFRESH_SECONDS:
            return None
        try:
            return float((state.health.get("NetworkVoltage") or "").strip()) / 1000
        except ValueError:
            return None

    @callback
    def async_clear_issues(self) -> None:
        """Remove every issue this entry raised (on unload or removal)."""
        self.health.clear_all()

    # ── arm-failure feedback ───────────────────────────────────────────────

    def area_inputs(self, area_id: int) -> list[InputInfo]:
        """The zones known to be in an area (not ones whose areas aren't read yet)."""
        return [info for info in self.site.inputs.values() if area_id in info.areas]

    def _area_inputs(self, area_id: int, stay: bool) -> Iterator[InputInfo]:
        for info in self.site.inputs.values():
            if area_id not in info.areas and (info.details_known or not info.in_use):
                continue
            if stay and not info.armed_in_stay(area_id):
                continue
            yield info

    def open_zones(self, area_id: int, state: ProtegeState | None = None, *, stay: bool = False) -> list[str]:
        """Names of zones in an area that are open and not bypassed."""
        state = state or self.data
        names = []
        for info in self._area_inputs(area_id, stay):
            status = state.inputs.get(info.id) if state else None
            if status is not None and status.is_open and status.bypass == "none":
                names.append(info.name)
        return names

    def zones_known(self, area_id: int, *, stay: bool = False) -> bool:
        """True when every relevant zone's status is known."""
        if self.data is None:
            return False
        for info in self._area_inputs(area_id, stay):
            status = self.data.inputs.get(info.id)
            if status is None or not status.known:
                return False
        return True

    def zones_behind_failure(
        self, failure: ParsedEvent, events: list[ParsedEvent], state: ProtegeState | None = None
    ) -> list[str]:
        """Zones that stopped an arm: inputs logged as opened at the same moment,
        else the area's currently open zones."""
        same_time = [
            p.subject for p in events
            if p.kind == KIND_INPUT and p.event_type == "opened" and p.subject
            and p.event.time == failure.event.time
        ]
        if same_time:
            return same_time
        area = self.site.area_by_name(failure.subject or "")
        if area is None:
            return []
        # A stay arm only checks the zones armed in stay mode.
        attempt = self.arm_attempts.get(area.id)
        stay = bool(attempt and attempt[0] == "stay" and time.monotonic() - attempt[1] < 60)
        return self.open_zones(area.id, state, stay=stay)

    def _failed_to_arm(self, failure: ParsedEvent, zones: list[str]) -> None:
        self.recent_failures.append((time.monotonic(), failure.subject or "", zones))
        area = self.site.area_by_name(failure.subject or "")
        attempt = self.arm_attempts.get(area.id) if area else None
        runtime = getattr(self.config_entry, "runtime_data", None)
        panel = runtime.areas.get(area.id) if runtime is not None and area else None
        self.hass.bus.async_fire(
            EVENT_FAILED_TO_ARM,
            {
                "entry_id": self.config_entry.entry_id,
                "entity_id": panel.entity_id if panel else None,
                # The controller mode Home Assistant asked for (away / stay /
                # instant), or None when the arm came from a keypad.
                "mode": attempt[0] if attempt and time.monotonic() - attempt[1] < 60 else None,
                "area": failure.subject,
                "by": failure.by,
                "zones": zones,
                "time": failure.event.time.isoformat() if failure.event.time else None,
            },
        )
        if self._notify_failed_arm:
            zone_text = ", ".join(zones) if zones else "a zone that was open"
            persistent_notification.async_create(
                self.hass,
                f"{failure.subject} didn't arm because {zone_text} "
                f"{'was' if len(zones) <= 1 else 'were'} open. Close it or use force arm.",
                title="Alarm didn't arm",
                notification_id=f"{DOMAIN}_failed_to_arm_{self.config_entry.entry_id}_{failure.subject}",
            )

    async def async_check_arm_result(
        self, area_id: int, since: float, *, stay: bool = False
    ) -> tuple[str, list[str]]:
        """After an arm command, confirm it took.

        Returns ``(ARM_OK, [])``, ``(ARM_FAILED, zones)`` or
        ``(ARM_UNCONFIRMED, [])``. ``since`` is ``time.monotonic()`` taken just
        before the command. Looks at fresh status and events for about 2 s;
        an arm is only reported as working when fresh status shows it armed
        or in its exit delay.
        """
        area = self.site.areas.get(area_id)
        name = area.name if area else ""
        attempts = 4
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(0.6)
            await self.async_refresh()
            await asyncio.sleep(0)  # let queued event dispatch run
            for received, area_name, zones in reversed(self.recent_failures):
                if received >= since and area_name == name:
                    return ARM_FAILED, zones
            if not self.last_update_success or self.poll_failures:
                continue
            status = self.data.areas.get(area_id) if self.data else None
            if status is not None and status.is_armed_or_arming:
                return ARM_OK, []
        if not self.last_update_success or self.poll_failures:
            return ARM_UNCONFIRMED, []
        return ARM_FAILED, self.open_zones(area_id, stay=stay)
