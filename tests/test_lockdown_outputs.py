"""Behaviour added in 0.9.0: the lockdown action, and outputs found on the
controller without being chosen in the options."""
from __future__ import annotations

import pytest
from aioprotegewx import ProtegeConnectionError
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.protege_wx.const import (
    DOMAIN,
    EVENT_LOGBOOK,
    OPT_USERS,
    USER_ENABLED,
)
from custom_components.protege_wx.users import make_user

from .test_integration import (  # noqa: F401 - fixtures
    ALARM,
    _device,
    _entry,
    _setup,
    _state,
    controller,
    fast_retries,
)

BELL = "switch.protege_wx_controller_controller_bell_0"


# ── lockdown ────────────────────────────────────────────────────────────────


async def test_lockdown_locks_every_door_and_logs(
    hass: HomeAssistant, controller, hass_admin_user
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(
        DOMAIN, "unlock_door", {"entity_id": "lock.front_door", "hold_open": True}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "visitor_unlock", {"entity_id": "lock.gate", "minutes": 5}, blocking=True
    )
    assert _state(hass, "lock.front_door") == "unlocked"
    assert entry.runtime_data.visitors.until.get(1)
    logbook = async_capture_events(hass, EVENT_LOGBOOK)

    await hass.services.async_call(
        DOMAIN, "lockdown", {}, blocking=True, context=Context(user_id=hass_admin_user.id)
    )
    await hass.async_block_till_done()
    assert _state(hass, "lock.front_door") == "locked"
    assert _state(hass, "lock.gate") == "locked"
    assert not entry.runtime_data.visitors.until  # no visitor relock left pending
    assert [e.data["message"] for e in logbook if "lockdown" in e.data["message"]] == [
        f"lockdown by {hass_admin_user.name}: locked 2 door(s)"
    ]


async def test_lockdown_is_for_admins_only(hass: HomeAssistant, controller, hass_read_only_user) -> None:
    await _setup(hass, _entry(controller))
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "lockdown", {}, blocking=True, context=Context(user_id=hass_read_only_user.id)
        )
    assert not [c for c in controller.state.commands if "GXT_DOORS_TBL" in c]


async def test_set_user_enabled_is_for_admins_only(
    hass: HomeAssistant, controller, hass_read_only_user, hass_admin_user
) -> None:
    entry = _entry(controller, users=[{**make_user("Cleaner", "2468"), USER_ENABLED: False}])
    await _setup(hass, entry)
    call = {"entity_id": ALARM, "user": "Cleaner", "enabled": True}
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "set_user_enabled", call, blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    assert entry.options[OPT_USERS][0][USER_ENABLED] is False
    await hass.services.async_call(
        DOMAIN, "set_user_enabled", call, blocking=True, context=Context(user_id=hass_admin_user.id)
    )
    assert entry.options[OPT_USERS][0][USER_ENABLED] is True


async def test_lockdown_carries_on_past_a_failed_door(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    client = entry.runtime_data.client
    working = client.lock_door

    async def lock_door(door_id: int) -> None:
        if door_id == 0:
            raise ProtegeConnectionError("busy")
        await working(door_id)

    monkeypatch.setattr(client, "lock_door", lock_door)
    logbook = async_capture_events(hass, EVENT_LOGBOOK)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "lockdown", {}, blocking=True)
    assert err.value.translation_key == "lockdown_failed"
    assert err.value.translation_placeholders == {"doors": "Front Door"}
    assert "Command=0" in [c for c in controller.state.commands if "RecId=1" in c][-1]
    await hass.async_block_till_done()
    assert any(
        e.data["message"] == "lockdown by an automation: locked 1 door(s); didn't lock Front Door"
        for e in logbook
    )


async def test_lockdown_without_a_loaded_controller(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "lockdown", {}, blocking=True)
    assert err.value.translation_key == "not_loaded"


# ── outputs found on the controller ─────────────────────────────────────────


async def test_found_outputs_start_disabled_on_the_controller(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, outputs=["120"])
    await _setup(hass, entry)
    registry = er.async_get(hass)
    bell = registry.async_get(BELL)
    assert bell is not None and bell.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert bell.device_id == _device(hass, "A1B2C3D4").id  # no device of its own
    assert _device(hass, "A1B2C3D4_output_112") is None
    assert _state(hass, "switch.garage_door_open_close") == "off"  # the chosen one still works


async def test_enabled_found_output_is_polled_and_switched(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    # Turned on by the user before setup, as after enabling it and the reload.
    registry.async_get_or_create(
        "switch", DOMAIN, "A1B2C3D4_output_112", config_entry=entry,
        suggested_object_id="protege_wx_controller_controller_bell_0",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.coordinator.async_refresh()  # the next poll reads outputs
    await hass.async_block_till_done()
    assert _state(hass, BELL) == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": BELL}, blocking=True)
    assert _state(hass, BELL) == "on"
    assert hass.states.get(BELL).name == "Protege WX controller Controller Bell 0"


# ── outputs that need a PIN ─────────────────────────────────────────────────


async def test_output_that_needs_a_pin(hass: HomeAssistant, controller) -> None:
    entry = _entry(
        controller, outputs=["120"], outputs_need_pin=["120"], users=[make_user("Alex", "1234")]
    )
    await _setup(hass, entry)
    garage = "switch.garage_door_open_close"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("switch", "turn_on", {"entity_id": garage}, blocking=True)
    assert err.value.translation_key == "output_needs_pin"
    for code in (None, "0000"):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, "pulse_output",
                {"entity_id": garage, "seconds": 5, **({"code": code} if code else {})},
                blocking=True,
            )
    assert not controller.state.commands
    assert len(entry.runtime_data.coordinator.pin_guard._failures) == 1  # the wrong one counts
    await hass.services.async_call(
        DOMAIN, "pulse_output", {"entity_id": garage, "seconds": 5, "code": "1234"}, blocking=True
    )
    assert controller.state.commands[-1].endswith("Command=2&Data1=5")
    await hass.services.async_call("switch", "turn_off", {"entity_id": garage}, blocking=True)
    assert _state(hass, garage) == "off"  # turning off never needs a PIN


async def test_output_pin_needs_users(hass: HomeAssistant, controller) -> None:
    """Without users there are no PINs, so the option does nothing."""
    entry = _entry(controller, outputs=["120"], outputs_need_pin=["120"])
    await _setup(hass, entry)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.garage_door_open_close"}, blocking=True
    )
    assert _state(hass, "switch.garage_door_open_close") == "on"


# ── 24-hour, disarm all, door lockdown modes, duress reset ─────────────────


def _commands(controller, table: str) -> list[str]:
    return [c.split("Command=")[1].split("&")[0] for c in controller.state.commands if table in c]


async def test_disarm_all_and_24_hour_need_the_right_pin(hass: HomeAssistant, controller) -> None:
    users = [make_user("Alex", "1234"), make_user("Cleaner", "5555", can_arm=True, can_disarm=False)]
    await _setup(hass, _entry(controller, users=users))
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "disarm_all", {"entity_id": ALARM, "code": "5555"}, blocking=True
        )
    await hass.services.async_call(
        DOMAIN, "set_24_hour", {"entity_id": ALARM, "armed": True, "code": "5555"}, blocking=True
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "set_24_hour", {"entity_id": ALARM, "armed": False, "code": "5555"}, blocking=True
        )
    await hass.services.async_call(
        DOMAIN, "set_24_hour", {"entity_id": ALARM, "armed": False, "code": "1234"}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "disarm_all", {"entity_id": ALARM, "code": "1234"}, blocking=True
    )
    assert _commands(controller, "GXT_AREAS_TBL") == ["11", "1", "2"]
    assert _state(hass, ALARM) == "disarmed"


async def test_door_lockdown_modes_and_duress_reset(hass: HomeAssistant, controller) -> None:
    users = [make_user("Alex", "1234")]
    entry = _entry(controller, users=users, code_unlock_required=True)
    await _setup(hass, entry)
    await hass.services.async_call(
        DOMAIN, "visitor_unlock", {"entity_id": "lock.gate", "minutes": 5, "code": "1234"}, blocking=True
    )
    # Lockdown makes a door safer: no PIN needed, and it ends a visitor unlock.
    await hass.services.async_call(DOMAIN, "door_lockdown", {"entity_id": "lock.gate", "mode": "full"}, blocking=True)
    assert _state(hass, "lock.gate") == "locked"
    assert hass.states.get("lock.gate").attributes["controller_state"] == "lockdown_denied"
    assert not entry.runtime_data.visitors.until.get(1)
    for mode in ("entry", "exit", "both"):
        await hass.services.async_call(DOMAIN, "door_lockdown", {"entity_id": "lock.gate", "mode": mode}, blocking=True)
    # Clearing it, or resetting a duress alarm, needs the unlock PIN.
    for action, data in (("door_lockdown", {"mode": "clear"}), ("reset_door_duress", {})):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, action, {"entity_id": "lock.gate", **data}, blocking=True)
        await hass.services.async_call(
            DOMAIN, action, {"entity_id": "lock.gate", **data, "code": "1234"}, blocking=True
        )
    assert _commands(controller, "GXT_DOORS_TBL")[-6:] == ["9", "3", "4", "5", "6", "11"]
    assert _state(hass, "lock.gate") == "locked"


async def test_full_door_lockdown_is_for_admins_only(
    hass: HomeAssistant, controller, hass_admin_user
) -> None:
    await _setup(hass, _entry(controller))
    user = await hass.auth.async_create_user("Guest", group_ids=["system-users"])
    assert not user.is_admin
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "door_lockdown", {"entity_id": "lock.gate", "mode": "full"},
            blocking=True, context=Context(user_id=user.id),
        )
    assert not [c for c in controller.state.commands if "GXT_DOORS_TBL" in c]
    # Other modes stay open to every user; admins can run a full lockdown.
    await hass.services.async_call(
        DOMAIN, "door_lockdown", {"entity_id": "lock.gate", "mode": "both"},
        blocking=True, context=Context(user_id=user.id),
    )
    await hass.services.async_call(
        DOMAIN, "door_lockdown", {"entity_id": "lock.gate", "mode": "full"},
        blocking=True, context=Context(user_id=hass_admin_user.id),
    )
    assert _commands(controller, "GXT_DOORS_TBL") == ["5", "9"]


async def test_open_zones_attribute_is_always_there(hass: HomeAssistant, controller) -> None:
    await _setup(hass, _entry(controller))
    assert hass.states.get(ALARM).attributes["open_zones"] == []
