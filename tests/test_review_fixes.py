"""Behaviour added in 0.8.3: actions set up once, visitor re-lock safety,
an optional PIN for unlocking, poll tolerance and the per-entry PIN guard."""
from __future__ import annotations

import asyncio
import shutil
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from aioprotegewx import ProtegeCommandError, ProtegeConnectionError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.protege_wx import coordinator as coord
from custom_components.protege_wx import voice
from custom_components.protege_wx.alarm_control_panel import ProtegeArea
from custom_components.protege_wx.const import DOMAIN, EVENT_LOG
from custom_components.protege_wx.users import make_user

from .test_coverage import no_details  # noqa: F401 - fixture
from .test_integration import (  # noqa: F401 - fixtures
    ALARM,
    _door_commands,
    _entry,
    _refresh,
    _setup,
    _state,
    controller,
    fast_retries,
)

LOCK = "lock.front_door"


async def _broken(*_args, **_kwargs):
    raise ProtegeConnectionError("busy")


async def _tick(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


# ── actions ─────────────────────────────────────────────────────────────────


async def test_actions_exist_without_a_loaded_entry(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    for action in ("arm", "arm_when_ready", "set_user_enabled", "unlock_door",
                   "visitor_unlock", "bypass", "pulse_output", "disarm_all",
                   "set_24_hour", "door_lockdown", "reset_door_duress"):
        assert hass.services.has_service(DOMAIN, action)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.services.has_service(DOMAIN, "arm")  # still registered
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, "arm", {"entity_id": ALARM, "mode": "away"}, blocking=True
        )
    assert err.value.translation_key == "not_loaded"
    assert not controller.state.commands


# ── visitor unlock ──────────────────────────────────────────────────────────


async def test_failed_relocks_raise_and_clear_a_repair(hass: HomeAssistant, controller, monkeypatch) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": LOCK, "minutes": 1}, blocking=True)
    client = entry.runtime_data.client
    working = client.lock_door
    monkeypatch.setattr(client, "lock_door", _broken)
    issue_id = f"visitor_relock_failed_{entry.entry_id}_0"
    registry = ir.async_get(hass)
    await _tick(hass, 65)  # first try at the end of the minute
    await _tick(hass, 100)
    assert registry.async_get_issue(DOMAIN, issue_id) is None  # two failures: not yet
    await _tick(hass, 135)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders["door"] == "Front Door"
    monkeypatch.setattr(client, "lock_door", working)
    await _tick(hass, 170)
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert entry.runtime_data.visitors.until.get(0) is None
    assert _door_commands(controller)[-1] == 0


async def test_relock_repair_goes_when_the_next_setup_locks_the_door(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": LOCK, "minutes": 1}, blocking=True)
    monkeypatch.setattr(entry.runtime_data.client, "lock_door", _broken)
    issue_id = f"visitor_relock_failed_{entry.entry_id}_0"
    for seconds in (65, 100, 135):
        await _tick(hass, seconds)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _tick(hass, 140)
    assert _door_commands(controller)[-1] == 0
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_unload_locks_a_visitor_door(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": LOCK}, blocking=True)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _door_commands(controller) == [2, 0]  # locked now, not in 15 minutes


async def test_unload_that_cannot_lock_leaves_it_to_the_next_setup(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": LOCK}, blocking=True)
    monkeypatch.setattr(entry.runtime_data.client, "lock_door", _broken)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _door_commands(controller) == [2]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _tick(hass, 5)  # due straight away, not at the original end
    assert _door_commands(controller) == [2, 0]


async def test_removed_entry_hands_its_relock_to_the_next_one(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": LOCK}, blocking=True)
    monkeypatch.setattr(entry.runtime_data.client, "lock_door", _broken)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _door_commands(controller) == [2]
    assert not [k for k in hass.data.get(DOMAIN, {}) if isinstance(k, tuple) and entry.entry_id in k]
    again = _entry(controller)  # the same controller added back
    await _setup(hass, again)
    await _tick(hass, 5)
    assert _door_commands(controller) == [2, 0]


# ── PIN for unlocking ───────────────────────────────────────────────────────


async def test_unlock_needs_no_pin_by_default(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    assert hass.states.get(LOCK).attributes.get("code_format") is None
    await hass.services.async_call("lock", "unlock", {"entity_id": LOCK}, blocking=True)
    assert _door_commands(controller) == [1]


async def test_unlock_pin_when_turned_on(hass: HomeAssistant, controller) -> None:
    users = [make_user("Alex", "1234"), make_user("Cleaner", "5555", can_disarm=False)]
    entry = _entry(controller, users=users, code_unlock_required=True)
    await _setup(hass, entry)
    assert hass.states.get(LOCK).attributes["code_format"] == r"^\d*$"
    for data, reason in (({}, "no_code"), ({"code": "0000"}, "invalid_code"),
                         ({"code": "5555"}, "invalid_code")):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call("lock", "unlock", {"entity_id": LOCK, **data}, blocking=True)
        assert err.value.translation_key == reason
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": LOCK}, blocking=True)
    assert err.value.translation_key == "no_code"
    for domain, service, target in (("switch", "turn_on", "switch.front_door_hold_open"),
                                    ("button", "press", "button.front_door_visitor_unlock")):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(domain, service, {"entity_id": target}, blocking=True)
        assert err.value.translation_key == "unlock_needs_pin"
    assert not _door_commands(controller)
    await hass.services.async_call("lock", "unlock", {"entity_id": LOCK, "code": "1234"}, blocking=True)
    await hass.services.async_call(
        DOMAIN, "unlock_door", {"entity_id": LOCK, "hold_open": True, "code": "1234"}, blocking=True
    )
    await hass.services.async_call("lock", "lock", {"entity_id": LOCK}, blocking=True)  # no PIN to lock
    assert _door_commands(controller) == [1, 2, 0]


# ── PIN guard ───────────────────────────────────────────────────────────────


async def test_all_areas_counts_a_wrong_pin_once(hass: HomeAssistant, no_details) -> None:  # noqa: F811
    entry = _entry(no_details, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    all_areas = next(
        s.entity_id for s in hass.states.async_all("alarm_control_panel")
        if s.entity_id not in (ALARM, "alarm_control_panel.system_area")
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_arm_away", {"entity_id": all_areas, "code": "0000"}, blocking=True
        )
    assert len(entry.runtime_data.coordinator.pin_guard._failures) == 1
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_away", {"entity_id": all_areas, "code": "1234"}, blocking=True
    )
    assert _state(hass, all_areas) == "armed_away"


async def test_pin_lockout_survives_a_reload(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    for _ in range(5):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "0000"}, blocking=True
            )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "1234"}, blocking=True
        )
    assert err.value.translation_key == "pin_locked_out"
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ("pin_guard", entry.entry_id) not in hass.data.get(DOMAIN, {})


async def _wrong_pins(hass: HomeAssistant, count: int) -> None:
    for _ in range(count):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "0000"}, blocking=True
            )


async def test_pin_lockout_survives_a_restart_and_is_announced(
    hass: HomeAssistant, controller, hass_storage
) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    with patch(
        "custom_components.protege_wx.coordinator.persistent_notification.async_create"
    ) as create:
        await _wrong_pins(hass, 5)
    assert [c.kwargs["notification_id"] for c in create.call_args_list] == [
        f"{DOMAIN}_pin_lockout_{entry.entry_id}"
    ]
    await _tick(hass, 1)  # the store writes
    key = f"{DOMAIN}.{entry.entry_id}.pin_guard"
    assert hass_storage[key]["data"]["lockouts"] == 1

    # A restart: nothing in memory, only what was stored.
    await hass.config_entries.async_unload(entry.entry_id)
    hass.data[DOMAIN].pop(("pin_guard", entry.entry_id))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "1234"}, blocking=True
        )
    assert err.value.translation_key == "pin_locked_out"

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


# ── smaller fixes ───────────────────────────────────────────────────────────


async def test_failed_to_arm_notification_is_per_entry(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.events.append("Sun 25/10/2026 19:30:00 Area Alarm Failure To ARM By User Jane Citizen")
    with patch(
        "custom_components.protege_wx.coordinator.persistent_notification.async_create"
    ) as create:
        await entry.runtime_data.coordinator.async_refresh()
        await hass.async_block_till_done()
    ids = [call.kwargs["notification_id"] for call in create.call_args_list]
    assert f"{DOMAIN}_failed_to_arm_{entry.entry_id}_Alarm" in ids


async def test_a_refused_but_known_pin_counts_and_answers_like_a_wrong_one(hass: HomeAssistant, controller) -> None:
    from custom_components.protege_wx.const import USER_ENABLED

    cleaner = {**make_user("Cleaner", "2468"), USER_ENABLED: False}
    entry = _entry(controller, users=[make_user("Alex", "1234"), cleaner])
    await _setup(hass, entry)
    for _ in range(2):
        await _wrong_pins(hass, 1)
        with pytest.raises(ServiceValidationError) as err:  # known PIN, but disabled
            await hass.services.async_call(
                "alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "2468"}, blocking=True
            )
        assert err.value.translation_key == "invalid_code"
        assert "Cleaner" not in f"{err.value} {err.value.translation_placeholders}"
    await _wrong_pins(hass, 1)  # the 5th wrong PIN
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "1234"}, blocking=True
        )
    assert err.value.translation_key == "pin_locked_out"


async def test_parallel_wrong_pins_cant_slip_past_the_lockout(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)

    coordinator = entry.runtime_data.coordinator

    async def attempt() -> str:
        # Straight to the coordinator: the PIN is shared by alarm panels, locks,
        # bypass and outputs, whose actions run in parallel with each other.
        try:
            await coordinator.async_authorise("0000", "disarm")
        except ServiceValidationError as err:
            return str(err.translation_key)
        return "allowed"

    results = await asyncio.gather(*(attempt() for _ in range(12)))
    assert results.count("invalid_code") == 5
    assert results.count("pin_locked_out") == 7
    assert coordinator.pin_guard.lockouts == 1


# ── safety fixes: arm when ready and disarming ──────────────────────────────


async def _start_waiting(hass: HomeAssistant, controller, **options) -> MockConfigEntry:
    """An area waiting for a zone to close before it arms."""
    entry = _entry(controller, **options)
    await _setup(hass, entry)
    controller.open_input(5)  # Up Passage: armed in every mode
    await _refresh(hass, entry)
    code = {"code": "1234"} if options.get("users") else {}
    await hass.services.async_call(DOMAIN, "arm_when_ready", {"entity_id": ALARM, **code}, blocking=True)
    assert entry.runtime_data.arm_when_ready.waiting(16)
    return entry


async def _close_and_check_not_armed(hass: HomeAssistant, controller, entry) -> None:
    controller.state.inputs[5][0] = 0
    await _refresh(hass, entry)
    await hass.async_block_till_done()
    assert not entry.runtime_data.arm_when_ready.waiting(16)
    assert _state(hass, ALARM) == "disarmed"
    assert not [c for c in controller.state.commands if "Command=3" in c]


@pytest.mark.parametrize(
    ("domain", "service", "target"),
    [
        ("alarm_control_panel", "alarm_disarm", ALARM),  # also voice, HomeKit and notifications
        (DOMAIN, "disarm_all", ALARM),
        ("alarm_control_panel", "alarm_disarm", "alarm_control_panel.protege_wx_controller_all_areas"),
    ],
)
async def test_disarming_stops_arm_when_ready(
    hass: HomeAssistant, no_details, domain: str, service: str, target: str  # noqa: F811
) -> None:
    controller = no_details
    entry = await _start_waiting(hass, controller, users=[make_user("Alex", "1234")])
    with pytest.raises(ServiceValidationError):  # a wrong PIN stops nothing
        await hass.services.async_call(domain, service, {"entity_id": target, "code": "0000"}, blocking=True)
    assert entry.runtime_data.arm_when_ready.waiting(16)
    await hass.services.async_call(domain, service, {"entity_id": target, "code": "1234"}, blocking=True)
    await _close_and_check_not_armed(hass, controller, entry)


async def test_a_failed_disarm_still_stops_arm_when_ready(hass: HomeAssistant, controller) -> None:
    entry = await _start_waiting(hass, controller)
    with (
        patch.object(entry.runtime_data.client, "disarm_area", AsyncMock(side_effect=ProtegeConnectionError("x"))),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM}, blocking=True)
    await _close_and_check_not_armed(hass, controller, entry)


async def test_a_keypad_disarm_stops_arm_when_ready(hass: HomeAssistant, controller) -> None:
    entry = await _start_waiting(hass, controller)
    results = async_capture_events(hass, "protege_wx_arm_when_ready")
    # Home Assistant's own line may belong to a disarm from before the wait.
    controller.log("Area Alarm Disarmed By Home Assistant")
    await _refresh(hass, entry)
    assert entry.runtime_data.arm_when_ready.waiting(16)
    # Read in the same poll as the zone closing: the disarm still wins.
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    await _close_and_check_not_armed(hass, controller, entry)
    assert [r.data["result"] for r in results] == ["cancelled"]


async def test_a_keypad_disarm_during_an_outage_stops_arm_when_ready(
    hass: HomeAssistant, controller, freezer
) -> None:
    controller.log("Area Alarm Disarmed By User Jane Citizen")  # before the wait: no matter
    entry = await _start_waiting(hass, controller)
    await _refresh(hass, entry)
    assert entry.runtime_data.arm_when_ready.waiting(16)
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    freezer.tick(timedelta(minutes=10))
    await _close_and_check_not_armed(hass, controller, entry)


async def test_an_alarmo_disarm_stops_arm_when_ready(hass: HomeAssistant, controller) -> None:
    hass.states.async_set("alarm_control_panel.alarmo", "disarmed")
    entry = await _start_waiting(
        hass, controller, alarmo_entity="alarm_control_panel.alarmo", alarmo_area="16"
    )
    await entry.runtime_data.areas[16].async_sync_to("disarmed")
    assert not entry.runtime_data.arm_when_ready.waiting(16)
    await hass.services.async_call(DOMAIN, "arm_when_ready", {"entity_id": ALARM}, blocking=True)
    # Armed in Alarmo only (still disarmed on the controller), then disarmed there.
    with patch.object(entry.runtime_data.areas[16], "async_sync_to", AsyncMock()):
        hass.states.async_set("alarm_control_panel.alarmo", "armed_away")
        await hass.async_block_till_done()
    assert entry.runtime_data.arm_when_ready.waiting(16)
    hass.states.async_set("alarm_control_panel.alarmo", "disarmed")
    await hass.async_block_till_done()
    await _close_and_check_not_armed(hass, controller, entry)


# ── safety fixes: visitor unlock ────────────────────────────────────────────


async def test_a_visitor_unlock_whose_reply_is_lost_still_relocks(
    hass: HomeAssistant, controller, hass_storage
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    client = entry.runtime_data.client
    unlock = client.unlock_door
    key = f"{DOMAIN}.{entry.entry_id}.visitor"

    async def unlock_then_time_out(door_id, *, latched=False):
        assert "0" in hass_storage[key]["data"]["doors"]  # already saved, in case of a crash
        await unlock(door_id, latched=latched)
        raise ProtegeConnectionError("timed out")

    with patch.object(client, "unlock_door", unlock_then_time_out), pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "visitor_unlock", {"entity_id": LOCK, "minutes": 2}, blocking=True
        )
    await _refresh(hass, entry)
    assert controller.state.doors[0][0] == 9  # latched open
    await _tick(hass, 125)
    assert _door_commands(controller) == [2, 0]


async def test_a_refused_visitor_unlock_leaves_no_relock(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    visitors = entry.runtime_data.visitors
    refused = patch.object(
        entry.runtime_data.client, "unlock_door", AsyncMock(side_effect=ProtegeCommandError("FAIL"))
    )
    with refused, pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": LOCK}, blocking=True)
    assert not visitors.until and not visitors._timers
    assert not (await visitors._store.async_load() or {}).get("doors")

    # Refused while the door is already open for a visitor: that re-lock stays.
    await hass.services.async_call(
        DOMAIN, "visitor_unlock", {"entity_id": LOCK, "minutes": 2}, blocking=True
    )
    until = visitors.until[0]
    with refused, pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "visitor_unlock", {"entity_id": LOCK, "minutes": 60}, blocking=True
        )
    assert visitors.until == {0: until}
    await _tick(hass, 125)
    assert _door_commands(controller) == [2, 0]


# ── safety fixes: PIN guessing ──────────────────────────────────────────────


async def test_a_right_pin_does_not_clear_the_wrong_ones(hass: HomeAssistant, controller) -> None:
    """Someone with a PIN of their own mustn't get endless guesses at the others."""
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    await _wrong_pins(hass, 4)
    assert await coordinator.async_authorise("1234", "disarm") == "Alex"
    await _wrong_pins(hass, 1)
    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_authorise("1234", "disarm")
    assert err.value.translation_key == "pin_locked_out"


def test_slow_pin_guessing_locks_too() -> None:
    guard = coord.PinGuard()
    now, tries = 1000.0, 0
    for _ in range(24 * 60):  # a guess whenever one's allowed, never 5 in 5 minutes
        now += 80
        with patch.object(coord.time, "time", return_value=now):
            try:
                guard.check_allowed()
            except ServiceValidationError:
                continue
            guard.record_failure()
            tries += 1
    assert tries < 60  # was every one of the 1440
    assert tries >= guard.DAY_FAILURES


async def _visit(hass: HomeAssistant, minutes: int) -> None:
    await hass.services.async_call(
        DOMAIN, "visitor_unlock", {"entity_id": LOCK, "minutes": minutes}, blocking=True
    )


@pytest.mark.parametrize("queued", [True, False])  # behind the lock, or after it during its re-read
@pytest.mark.parametrize(
    "lock", [("switch", "turn_off", "switch.front_door_hold_open"), ("lock", "lock", LOCK)]
)
async def test_a_lock_still_finishing_keeps_a_new_visitors_relock(
    hass: HomeAssistant, controller, lock: tuple[str, str, str], queued: bool
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    data = entry.runtime_data
    domain, service, entity_id = lock
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.front_door_hold_open"}, blocking=True
    )
    unlock, refresh = data.client.unlock_door, data.coordinator.async_refresh_all
    locked, unlocked, go = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_unlock(door_id: int, *, latched: bool = False) -> None:
        if queued:
            await go.wait()
        await unlock(door_id, latched=latched)
        unlocked.set()

    async def slow_refresh() -> None:
        if not locked.is_set():  # the lock's own
            locked.set()
            await (go if queued else unlocked).wait()
        await refresh()

    with (
        patch.object(data.client, "unlock_door", slow_unlock),
        patch.object(data.coordinator, "async_refresh_all", slow_refresh),
    ):
        locking = hass.async_create_task(
            hass.services.async_call(domain, service, {"entity_id": entity_id}, blocking=True)
        )
        await locked.wait()
        visit = hass.async_create_task(  # the button: calls to the lock itself wait their turn
            hass.services.async_call(
                "button", "press", {"entity_id": "button.front_door_visitor_unlock"}, blocking=True
            )
        )
        await asyncio.sleep(0.05)
        go.set()
        await asyncio.gather(locking, visit)
    assert _door_commands(controller) == [2, 0, 2]
    await _tick(hass, 3600)
    assert _door_commands(controller) == [2, 0, 2, 0]


async def test_a_relock_answered_late_keeps_a_new_visitors_relock(
    hass: HomeAssistant, controller, hass_storage
) -> None:
    """The first visitor's time runs out while the second unlock is on its way."""
    entry = _entry(controller)
    await _setup(hass, entry)
    client, visitors = entry.runtime_data.client, entry.runtime_data.visitors
    await _visit(hass, 1)
    lock, unlock = client.lock_door, client.unlock_door
    started, go, locked = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_lock(door_id: int) -> None:
        started.set()
        await go.wait()
        await lock(door_id)
        locked.set()

    async def slow_unlock(door_id: int, *, latched: bool = False) -> None:
        await locked.wait()
        await asyncio.sleep(0.05)
        await unlock(door_id, latched=latched)

    with patch.object(client, "lock_door", slow_lock), patch.object(client, "unlock_door", slow_unlock):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=65))
        await started.wait()
        visit = hass.async_create_task(_visit(hass, 15))
        await asyncio.sleep(0.05)
        go.set()
        await visit
    assert _door_commands(controller) == [2, 0, 2]
    assert 0 in visitors.until and 0 in visitors._timers
    assert "0" in hass_storage[f"{DOMAIN}.{entry.entry_id}.visitor"]["data"]["doors"]
    await _tick(hass, 16 * 60)
    assert _door_commands(controller) == [2, 0, 2, 0]


async def test_a_visitor_unlock_that_ends_after_the_unload_stays_saved(
    hass: HomeAssistant, controller, hass_storage
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    visitors = entry.runtime_data.visitors
    started, go = asyncio.Event(), asyncio.Event()

    async def slow_unlock(_door_id: int, *, latched: bool = False) -> None:
        started.set()
        await go.wait()

    with patch.object(entry.runtime_data.client, "unlock_door", slow_unlock):
        visit = hass.async_create_task(visitors.async_unlock(0, 5))
        await started.wait()
        await hass.config_entries.async_unload(entry.entry_id)
        go.set()
        await visit
    assert not visitors._timers
    assert "0" in hass_storage[f"{DOMAIN}.{entry.entry_id}.visitor"]["data"]["doors"]


async def test_a_failed_relock_is_not_retried_during_a_new_visit(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    client = entry.runtime_data.client
    await _visit(hass, 1)
    started, go = asyncio.Event(), asyncio.Event()

    async def failing_lock(_door_id: int) -> None:
        started.set()
        await go.wait()
        raise ProtegeConnectionError("lost")

    with patch.object(client, "lock_door", failing_lock):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=65))
        await started.wait()
        await _visit(hass, 15)
        go.set()
        await asyncio.sleep(0.05)
    await _tick(hass, 100)  # past the 30 s retry
    assert _door_commands(controller) == [2, 2]
    await _tick(hass, 16 * 60)
    assert _door_commands(controller) == [2, 2, 0]


async def test_a_relock_that_comes_due_leaves_a_new_visit_alone(hass: HomeAssistant, controller) -> None:
    """The new unlock runs while the old re-lock is still reading the door."""
    entry = _entry(controller)
    await _setup(hass, entry)
    client = entry.runtime_data.client
    await _visit(hass, 1)
    read = client.door_status
    started, go = asyncio.Event(), asyncio.Event()

    async def slow_read():
        if started.is_set():
            return await read()
        started.set()
        result = await read()
        await go.wait()
        return result

    with patch.object(client, "door_status", slow_read):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=65))
        await started.wait()
        await _visit(hass, 15)
        go.set()
        await asyncio.sleep(0.05)
    assert _door_commands(controller) == [2, 2]
    await _tick(hass, 16 * 60)
    assert _door_commands(controller) == [2, 2, 0]


# ── safety fixes: doors held open ───────────────────────────────────────────

HOLD_OPEN = "switch.front_door_hold_open"


async def _door_on_a_schedule(hass: HomeAssistant, controller, **inputs: str) -> MockConfigEntry:
    """The door schedule blueprint, with the schedule on and the door held open."""
    entry = _entry(controller)
    await _setup(hass, entry)
    name = "protege_wx_door_schedule.yaml"
    source = Path(__file__).parent.parent / "blueprints/automation/protege_wx" / name
    target = Path(hass.config.path("blueprints/automation/protege_wx"))
    await hass.async_add_executor_job(lambda: target.mkdir(parents=True, exist_ok=True))
    await hass.async_add_executor_job(shutil.copy, source, target / name)
    hass.states.async_set("schedule.office_hours", "off")
    assert await async_setup_component(
        hass,
        "automation",
        {"automation": {"id": "x", "use_blueprint": {"path": f"protege_wx/{name}", "input": {
            "schedule": "schedule.office_hours", "hold_open": HOLD_OPEN, **inputs,
        }}}},
    )
    await hass.async_block_till_done()
    hass.states.async_set("schedule.office_hours", "on")
    await hass.async_block_till_done()
    assert _state(hass, HOLD_OPEN) == "on"
    return entry


async def _go_offline(hass: HomeAssistant, controller, entry) -> None:
    controller.offline = True
    for _ in range(coord.TOLERATED_POLL_FAILURES + 1):
        await _refresh(hass, entry)
    assert _state(hass, HOLD_OPEN) == "unavailable"


async def test_door_schedule_that_ends_while_offline_locks_when_back(hass: HomeAssistant, controller) -> None:
    entry = await _door_on_a_schedule(hass, controller)
    await _go_offline(hass, controller, entry)
    hass.states.async_set("schedule.office_hours", "off")
    await hass.async_block_till_done()
    controller.offline = False
    await _refresh(hass, entry)
    assert _door_commands(controller) == [2, 0]
    assert _state(hass, HOLD_OPEN) == "off"


async def test_door_schedule_does_not_unlock_a_door_when_back(hass: HomeAssistant, controller) -> None:
    entry = await _door_on_a_schedule(hass, controller)
    await hass.services.async_call("lock", "lock", {"entity_id": LOCK}, blocking=True)  # on purpose
    await _go_offline(hass, controller, entry)
    controller.offline = False
    await _refresh(hass, entry)
    assert _door_commands(controller) == [2, 0]


async def test_door_schedule_tries_again_when_locking_fails(hass: HomeAssistant, controller) -> None:
    entry = await _door_on_a_schedule(hass, controller)
    with patch.object(entry.runtime_data.client, "lock_door", side_effect=_broken) as lock:
        hass.states.async_set("schedule.office_hours", "off")
        while not lock.called:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # async_block_till_done would sit out the 30 s
    assert _door_commands(controller) == [2]
    await _tick(hass, 31)
    assert _door_commands(controller) == [2, 0]


async def test_door_schedule_leaves_a_running_visitor_unlock_alone_when_back(
    hass: HomeAssistant, controller
) -> None:
    entry = await _door_on_a_schedule(hass, controller)
    hass.states.async_set("schedule.office_hours", "off")
    await hass.async_block_till_done()
    await _visit(hass, 30)
    await _go_offline(hass, controller, entry)
    controller.offline = False
    await _refresh(hass, entry)
    await hass.async_block_till_done()
    assert _state(hass, HOLD_OPEN) == "on"
    assert _door_commands(controller) == [2, 0, 2]
    await _tick(hass, 31 * 60)
    assert _door_commands(controller) == [2, 0, 2, 0]


async def _back_online(hass: HomeAssistant, controller, entry, first: str) -> None:
    """The controller answers again; ``first`` is written just before every other entity."""
    listeners = entry.runtime_data.coordinator._listeners
    ordered = sorted(
        listeners.items(),
        key=lambda item: getattr(getattr(item[1][0], "__self__", None), "entity_id", None) != first,
    )
    assert ordered[0][1][0].__self__.entity_id == first
    listeners.clear()
    listeners.update(ordered)
    controller.offline = False
    await _refresh(hass, entry)
    await hass.async_block_till_done()


@pytest.mark.parametrize("first", [HOLD_OPEN, ALARM])
async def test_door_schedule_with_an_area_keeps_the_door_open_when_back(
    hass: HomeAssistant, controller, first: str
) -> None:
    entry = await _door_on_a_schedule(hass, controller, alarm_panel=ALARM)
    await _go_offline(hass, controller, entry)
    await _back_online(hass, controller, entry, first)
    assert _door_commands(controller) == [2]
    assert _state(hass, HOLD_OPEN) == "on"


@pytest.mark.parametrize("first", [HOLD_OPEN, ALARM])
async def test_door_schedule_with_an_area_leaves_a_visitor_unlock_alone_when_back(
    hass: HomeAssistant, controller, first: str
) -> None:
    entry = await _door_on_a_schedule(hass, controller, alarm_panel=ALARM)
    hass.states.async_set("schedule.office_hours", "off")
    await hass.async_block_till_done()
    await _visit(hass, 30)
    await _go_offline(hass, controller, entry)
    await _back_online(hass, controller, entry, first)
    assert _door_commands(controller) == [2, 0, 2]
    await _tick(hass, 31 * 60)
    assert _door_commands(controller) == [2, 0, 2, 0]


@pytest.mark.parametrize("first", [HOLD_OPEN, ALARM])
async def test_door_schedule_with_an_area_that_ends_while_offline_locks_when_back(
    hass: HomeAssistant, controller, first: str
) -> None:
    entry = await _door_on_a_schedule(hass, controller, alarm_panel=ALARM)
    await _go_offline(hass, controller, entry)
    hass.states.async_set("schedule.office_hours", "off")
    await hass.async_block_till_done()
    await _back_online(hass, controller, entry, first)
    # Older Home Assistant versions run both triggers, so the lock may be sent twice.
    assert _door_commands(controller) in ([2, 0], [2, 0, 0])
    assert _state(hass, HOLD_OPEN) == "off"


@pytest.mark.parametrize("visitor", [False, True])
async def test_door_schedule_that_ends_while_offline_locks_when_the_area_never_returns(
    hass: HomeAssistant, controller, visitor: bool
) -> None:
    entry = await _door_on_a_schedule(hass, controller, alarm_panel=ALARM)
    if visitor:
        await _visit(hass, 30)
    await _go_offline(hass, controller, entry)
    hass.states.async_set("schedule.office_hours", "off")
    await hass.async_block_till_done()
    before = _door_commands(controller)
    with patch.object(ProtegeArea, "available", False):
        await _back_online(hass, controller, entry, HOLD_OPEN)
        assert _state(hass, ALARM) == "unavailable"
        assert _door_commands(controller) == before + ([] if visitor else [0])
        assert _state(hass, HOLD_OPEN) == ("on" if visitor else "off")


async def _fire(hass: HomeAssistant, seconds: float) -> None:
    """Like _tick, but doesn't sit out the blueprint's next 30 s wait."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await asyncio.sleep(0.2)


async def _wait_for_commands(controller, expected: list[int]) -> None:
    async with asyncio.timeout(5):
        while _door_commands(controller) != expected:
            await asyncio.sleep(0.01)


async def _failed_lock_after_hours(hass: HomeAssistant, controller) -> MockConfigEntry:
    """The schedule has ended, the lock failed, and the blueprint is waiting to try again."""
    entry = await _door_on_a_schedule(hass, controller)
    with patch.object(entry.runtime_data.client, "lock_door", side_effect=_broken) as lock:
        hass.states.async_set("schedule.office_hours", "off")
        while not lock.called:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
    assert _door_commands(controller) == [2]
    return entry


async def test_door_schedule_leaves_a_visitor_who_unlocks_during_the_retry_alone(
    hass: HomeAssistant, controller
) -> None:
    await _failed_lock_after_hours(hass, controller)
    await _visit(hass, 30)
    for _ in range(3):
        await _fire(hass, 31)
    assert _door_commands(controller) == [2, 2]
    await _fire(hass, 31 * 60)
    await _wait_for_commands(controller, [2, 2, 0])
    await _tick(hass, 31)  # the door is locked, so the blueprint is done
    assert _door_commands(controller) == [2, 2, 0]


async def test_door_schedule_keeps_trying_to_lock_when_a_visitor_unlock_is_refused(
    hass: HomeAssistant, controller
) -> None:
    entry = await _failed_lock_after_hours(hass, controller)
    refuse = asyncio.Event()

    async def refused_later(*_args, **_kwargs):
        await refuse.wait()
        raise ProtegeCommandError("refused")

    with patch.object(entry.runtime_data.client, "unlock_door", refused_later):
        visit = hass.async_create_task(_visit(hass, 30))
        await asyncio.sleep(0.05)
        entry.runtime_data.coordinator.async_update_listeners()
        assert hass.states.get(HOLD_OPEN).attributes["visitor_until"]
        await _fire(hass, 31)  # the retry falls while the controller is still deciding
        refuse.set()
        with pytest.raises(HomeAssistantError):
            await visit
    await entry.runtime_data.coordinator.async_refresh()
    await _fire(hass, 31)
    await _wait_for_commands(controller, [2, 0])
    await _tick(hass, 31)


# ── safety fixes: a cancelled command ───────────────────────────────────────


async def _cancel_during_the_refresh(
    hass: HomeAssistant, entry, action: tuple[str, str, str] = ("switch", "turn_on", HOLD_OPEN)
) -> asyncio.Event:
    """Run a command, cancelled (as a restarted automation does) during the
    status refresh after the command. Setting the event lets that refresh go on."""
    client = entry.runtime_data.client
    read, reading, go_on = client.area_status, asyncio.Event(), asyncio.Event()

    async def slow():
        reading.set()
        await go_on.wait()
        return await read()

    with patch.object(client, "area_status", slow):
        command = asyncio.create_task(
            hass.services.async_call(action[0], action[1], {"entity_id": action[2]}, blocking=True)
        )
        await reading.wait()
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
    return go_on


@pytest.mark.parametrize(
    "action", [("switch", "turn_on", HOLD_OPEN), ("alarm_control_panel", "alarm_arm_away", ALARM)]
)
async def test_a_cancelled_command_does_not_block_a_disarm(
    hass: HomeAssistant, controller, action: tuple[str, str, str]
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    go_on = await _cancel_during_the_refresh(hass, entry, action)
    sent = len(controller.state.commands)
    assert entry.runtime_data.coordinator.last_update_success
    go_on.set()
    await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM}, blocking=True)
    assert any("SubType=GXT_AREAS_TBL" in c for c in controller.state.commands[sent:])
    assert _state(hass, ALARM) == "disarmed"


async def test_a_cancelled_commands_refresh_ends_with_the_entry(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    client, coordinator = entry.runtime_data.client, entry.runtime_data.coordinator
    go_on = await _cancel_during_the_refresh(hass, entry)

    async def logout() -> None:  # no request: Home Assistant may be closing the web session at the same time
        client._key = client._sessid = None

    with patch.object(client, "logout", logout):
        unload = asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))
        async with asyncio.timeout(5):
            while not client._closed:
                await asyncio.sleep(0.01)
        go_on.set()
        assert await unload
    await hass.async_block_till_done()
    assert client._key is None  # didn't log in again
    assert coordinator._unsub_refresh is None  # nor schedule another read
    assert not hass.config_entries.flow.async_progress()  # nor ask for the password


# ── safety fixes: old events ────────────────────────────────────────────────


async def test_an_empty_first_read_does_not_make_the_history_news(hass: HomeAssistant, controller) -> None:
    controller.clock -= timedelta(hours=3)
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    controller.clock += timedelta(hours=3)
    controller.deny_events = True  # the first reads are refused or empty
    entry = _entry(controller)
    await _setup(hass, entry)
    await _refresh(hass, entry)
    events = async_capture_events(hass, EVENT_LOG)
    controller.deny_events = False
    await _refresh(hass, entry)
    assert not events
    controller.log("Area Alarm Armed By User Jane Citizen")
    await _refresh(hass, entry)
    assert [e.data["type"] for e in events] == ["armed"]


async def test_events_from_early_in_a_quiet_outage_are_history(
    hass: HomeAssistant, controller, freezer
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    events = async_capture_events(hass, EVENT_LOG)
    # Nobody reads the log for 3 hours; the only line is from the first minute.
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    freezer.tick(timedelta(hours=3))
    controller.clock += timedelta(hours=3)
    await _refresh(hass, entry)
    assert not events and not coordinator.clock_drift
    assert coordinator.history[-1].by == "Jane Citizen"  # kept as history

    # After another gap, something that has only just happened is still news.
    freezer.tick(timedelta(hours=1))
    controller.clock += timedelta(hours=1)
    controller.log("Area Alarm Armed By User Jane Citizen")
    await _refresh(hass, entry)
    assert [e.data["type"] for e in events] == ["armed"]


async def test_events_after_an_outage_allow_for_the_controllers_clock(
    hass: HomeAssistant, controller, freezer
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.clock -= timedelta(minutes=30)  # the controller's clock is slow
    for _ in range(3):
        controller.log("Input Kitchen Opened")
        await _refresh(hass, entry)
    events = async_capture_events(hass, EVENT_LOG)
    freezer.tick(timedelta(hours=1))
    controller.clock += timedelta(hours=1)
    controller.log("Area Alarm Armed By User Jane Citizen")
    await _refresh(hass, entry)
    assert [e.data["type"] for e in events] == ["armed"]


@pytest.mark.parametrize("ahead", [-30, 30])  # seconds the controller's clock is ahead
@pytest.mark.parametrize("empty_first", [False, True])
async def test_a_recent_emergency_on_the_first_read_is_announced(
    hass: HomeAssistant, controller, empty_first: bool, ahead: int
) -> None:
    events = async_capture_events(hass, "protege_wx_emergency")
    controller.clock = dt_util.now().replace(tzinfo=None) + timedelta(seconds=ahead)
    controller.deny_events = empty_first
    entry = _entry(controller)
    if empty_first:
        await _setup(hass, entry)
    controller.log("User Jane Citizen Duress Front Door")
    controller.deny_events = False
    if empty_first:
        await _refresh(hass, entry)
    else:
        await _setup(hass, entry)
    assert len(events) == 1


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        ("Area Alarm Fire Alarm Activated", "alarm"),
        ("Door Front Door Forced Open", "forced_open"),
    ],
)
@pytest.mark.parametrize(("slow", "ago", "news"), [(0, 180, True), (300, 0, True), (0, 900, False)])
async def test_recent_alarms_from_an_outage_are_announced(
    hass: HomeAssistant, controller, freezer, line: str, kind: str, slow: int, ago: int, news: bool
) -> None:
    controller.clock = dt_util.now().replace(tzinfo=None) - timedelta(seconds=slow)
    entry = _entry(controller)
    await _setup(hass, entry)
    events = async_capture_events(hass, EVENT_LOG)
    freezer.tick(timedelta(minutes=20))
    controller.clock += timedelta(minutes=20) - timedelta(seconds=ago)
    controller.log(line)
    await _refresh(hass, entry)
    assert [e.data["type"] for e in events] == ([kind] if news else [])


def test_a_lockout_saved_by_an_earlier_version_is_cut_short() -> None:
    now = coord.time.time()
    guard = coord.PinGuard(None, {"failures": [], "locked_until": now + 80000, "lockouts": 9})
    assert guard._locked_until <= now + guard.MAX_LOCKOUT + 1


# ── safety fixes: voice ─────────────────────────────────────────────────────


async def test_voice_does_not_say_ready_from_old_readings(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    assert voice.answer_ready(hass) == "Yes, the Alarm is ready to arm."
    assert voice.answer_armed(hass) == "The Alarm is disarmed."
    unreachable = "I can't reach the Alarm right now."
    unsure = "I can't tell if the Alarm is ready right now."
    controller.open_input(5)
    controller.offline = True
    for _ in range(coord.TOLERATED_POLL_FAILURES + 2):  # from the first failure, not only once unavailable
        await _refresh(hass, entry)
        assert voice.answer_ready(hass) == unsure
        assert voice.answer_armed(hass) == unreachable
    controller.offline = False
    await _refresh(hass, entry)
    assert voice.answer_ready(hass).startswith("Not yet: Up Passage is open")
    controller.refuse_status.add("GXT_INPUTS_TBL")
    await _refresh(hass, entry)
    assert voice.answer_ready(hass) == unsure
    assert voice.answer_armed(hass) == "The Alarm is disarmed."  # the areas were read
    controller.refuse_status.add("GXT_AREAS_TBL")
    await _refresh(hass, entry)
    assert voice.answer_armed(hass) == unreachable
