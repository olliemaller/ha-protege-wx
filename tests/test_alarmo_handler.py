"""0.13.0: "Alarmo handles everything" (zones put in Alarmo, alarms passed on)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.const import EVENT_CALL_SERVICE, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.protege_wx import alarmo_sensors
from custom_components.protege_wx.const import DOMAIN

from .test_integration import (  # noqa: F401 - fixtures
    ALARM,
    ALARMO,
    _alarmo,
    _entry,
    _refresh,
    _setup,
    _state,
    controller,
    fast_retries,
)


class FakeAlarmo:
    """Alarmo's coordinator, as far as the integration uses it."""

    def __init__(self) -> None:  # noqa: F811
        self.sensors: dict[str, dict[str, Any]] = {}
        self.store = SimpleNamespace(async_get_sensor=self.sensors.get)

    def async_update_sensor_config(self, entity_id: str, data: dict[str, Any]) -> None:  # noqa: F811
        if data.get("remove"):
            self.sensors.pop(entity_id, None)
        else:
            self.sensors.setdefault(entity_id, {}).update(data)


_REAL_ALARMO_AREA = alarmo_sensors._alarmo_area


@pytest.fixture(autouse=True)
def _alarmo_area_one(monkeypatch):
    """The stand-in panel isn't Alarmo's own entity, so say it's Alarmo area 1."""
    monkeypatch.setattr(alarmo_sensors, "_alarmo_area", lambda hass, entity_id: "1")


async def test_alarmo_area_comes_from_the_registry(hass: HomeAssistant) -> None:
    """The real lookup: only an Alarmo area entity gives an area ID."""
    registry = er.async_get(hass)
    area = registry.async_get_or_create("alarm_control_panel", "alarmo", "alarmo_area_7")
    other = registry.async_get_or_create("alarm_control_panel", "manual", "x")
    assert _REAL_ALARMO_AREA(hass, area.entity_id) == "7"
    assert _REAL_ALARMO_AREA(hass, other.entity_id) is None


async def _fake_alarmo(hass: HomeAssistant) -> FakeAlarmo:
    await _alarmo(hass)
    fake = FakeAlarmo()
    hass.data["alarmo"] = {"coordinator": fake}
    return fake


async def test_zones_go_into_alarmo_switched_off(hass: HomeAssistant, controller) -> None:  # noqa: F811
    fake = await _fake_alarmo(hass)
    fake.sensors["binary_sensor.kitchen"] = {"enabled": True, "area": "1"}  # set up by hand
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="alarmo")
    await _setup(hass, entry)
    await hass.async_block_till_done()
    ours = {k: v for k, v in fake.sensors.items() if k != "binary_sensor.kitchen"}
    assert ours, "zones were added"
    assert all(v["enabled"] is False and v["area"] == "1" for v in ours.values())
    assert all("armed_away" in v["modes"] for v in ours.values())
    assert any("armed_home" not in v["modes"] for v in ours.values())  # stay zones left out of Home
    assert fake.sensors["binary_sensor.kitchen"] == {"enabled": True, "area": "1"}  # left alone

    # Switching back to Protege takes out only the zones it added.
    hass.config_entries.async_update_entry(entry, options={**entry.options, "alarmo_direction": "to_alarmo"})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert list(fake.sensors) == ["binary_sensor.kitchen"]


async def test_controller_alarm_triggers_alarmo(hass: HomeAssistant, controller) -> None:  # noqa: F811
    await _fake_alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="alarmo")
    await _setup(hass, entry)
    calls = async_capture_events(hass, EVENT_CALL_SERVICE)
    controller.state.areas[16] = [128, 128, 8, 0]
    await _refresh(hass, entry)
    assert _state(hass, ALARMO) == "armed_away"
    controller.state.areas[16] = [128, 128, 9, 0]  # alarm
    await _refresh(hass, entry)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "triggered"
    triggers = [c for c in calls if c.data["service"] == "alarm_trigger"]
    assert [c.data["service_data"]["entity_id"] for c in triggers] == [ALARMO]
    await _refresh(hass, entry)  # still in alarm: not triggered again
    assert len([c for c in calls if c.data["service"] == "alarm_trigger"]) == 1


async def test_one_way_never_triggers_alarmo(hass: HomeAssistant, controller) -> None:  # noqa: F811
    await _fake_alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="to_alarmo")
    await _setup(hass, entry)
    controller.state.areas[16] = [128, 128, 8, 0]
    calls = async_capture_events(hass, EVENT_CALL_SERVICE)
    await _refresh(hass, entry)
    controller.state.areas[16] = [128, 128, 9, 0]
    await _refresh(hass, entry)
    await hass.async_block_till_done()
    assert not [c for c in calls if c.data["service"] == "alarm_trigger"]


async def test_repair_when_alarmo_cant_take_sensors(hass: HomeAssistant, controller) -> None:  # noqa: F811
    await _alarmo(hass)  # a panel, but no Alarmo coordinator
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="alarmo")
    await _setup(hass, entry)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"alarmo_unsupported_{entry.entry_id}")


async def test_zones_added_after_a_cold_start(hass: HomeAssistant, controller, caplog) -> None:  # noqa: F811
    fake = await _fake_alarmo(hass)
    hass.set_state(CoreState.not_running)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="alarmo")
    await _setup(hass, entry)
    assert not fake.sensors  # waits for Home Assistant (and Alarmo) to finish starting
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert fake.sensors
    await hass.config_entries.async_reload(entry.entry_id)  # unloading after start is clean
    await hass.async_block_till_done()
    assert "Unable to remove" not in caplog.text


async def test_changes_made_in_alarmo_survive_a_reload(hass: HomeAssistant, controller) -> None:  # noqa: F811
    fake = await _fake_alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="alarmo")
    await _setup(hass, entry)
    await hass.async_block_till_done()
    zone = next(iter(fake.sensors))
    fake.sensors[zone]["enabled"] = True  # switched on in Alarmo's page
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.sensors[zone]["enabled"] is True


async def test_switching_away_after_alarmo_is_gone(hass: HomeAssistant, controller) -> None:  # noqa: F811
    await _fake_alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="alarmo")
    await _setup(hass, entry)
    await hass.async_block_till_done()
    hass.data.pop("alarmo")  # Alarmo uninstalled
    hass.config_entries.async_update_entry(entry, options={**entry.options, "alarmo_direction": "to_alarmo"})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, f"alarmo_unsupported_{entry.entry_id}")


async def test_unread_zone_is_not_taken_out_of_alarmo(hass: HomeAssistant, controller) -> None:  # noqa: F811
    fake = await _fake_alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="alarmo")
    await _setup(hass, entry)
    await hass.async_block_till_done()
    before = set(fake.sensors)
    info = next(iter(entry.runtime_data.site.inputs.values()))
    info.areas, info.details_known = [], False  # its detail read failed this time
    await alarmo_sensors.async_sync_alarmo_sensors(hass, entry)
    assert set(fake.sensors) == before  # a failed read doesn't remove the zone
