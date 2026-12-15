"""Fill Alarmo's sensor list with the Protege zones when Alarmo handles the alarm.

Alarmo has no public way for another integration to add sensors, so this calls
the same coordinator method Alarmo's own settings page uses. If a future Alarmo
changes it, a repair issue says so instead of failing quietly.

The zones go in switched off: the controller still detects and sounds the
siren, and the sync triggers Alarmo when the controller goes into alarm. So
Alarmo shows every zone but never raises a second alarm of its own. Only the
sensors added here are ever removed, and a zone already in Alarmo is never rewritten, so changes made on
Alarmo's own page stay.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import (
    ALARMO_HANDLES,
    DEFAULT_INPUT_TYPE,
    DOMAIN,
    OPT_ALARMO_AREA,
    OPT_ALARMO_DIRECTION,
    OPT_ALARMO_ENTITY,
    OPT_INPUT_TYPES,
    OPT_NIGHT_MODE,
)
from .entity import controller_uid

if TYPE_CHECKING:
    from . import ProtegeConfigEntry

_LOGGER = logging.getLogger(__name__)

ISSUE_ALARMO = "alarmo_unsupported"
_UNIQUE_PREFIX = "alarmo_area_"
# Zone types (binary sensor device classes, as in the options) -> Alarmo sensor types.
_TYPES = {
    "door": "door",
    "garage_door": "door",
    "opening": "door",
    "window": "window",
    "motion": "motion",
    "occupancy": "motion",
    "presence": "motion",
    "vibration": "motion",
    "tamper": "tamper",
    "smoke": "environmental",
    "gas": "environmental",
    "heat": "environmental",
    "moisture": "environmental",
    "carbon_monoxide": "environmental",
}


def handled_by_alarmo(entry: ProtegeConfigEntry) -> bool:
    return bool(entry.options.get(OPT_ALARMO_ENTITY)) and (
        entry.options.get(OPT_ALARMO_DIRECTION) == ALARMO_HANDLES
    )


def _store(hass: HomeAssistant, entry: ProtegeConfigEntry) -> Store[list[str]]:
    return Store(hass, 1, f"{DOMAIN}.alarmo_sensors.{entry.entry_id}")


def _coordinator(hass: HomeAssistant) -> Any:
    data = hass.data.get("alarmo")
    return data.get("coordinator") if isinstance(data, dict) else None


def _alarmo_area(hass: HomeAssistant, entity_id: str) -> str | None:
    entity = er.async_get(hass).async_get(entity_id)
    if entity is None or entity.platform != "alarmo":
        return None
    unique_id = str(entity.unique_id)
    return unique_id.removeprefix(_UNIQUE_PREFIX) if unique_id.startswith(_UNIQUE_PREFIX) else None


def _unread_zones(hass: HomeAssistant, entry: ProtegeConfigEntry) -> set[str]:
    """Zones whose areas couldn't be read this time: never removed for that."""
    runtime = entry.runtime_data
    registry = er.async_get(hass)
    uid = controller_uid(runtime.coordinator)
    return {
        entity_id
        for info in runtime.site.inputs.values()
        if not info.details_known
        and (entity_id := registry.async_get_entity_id("binary_sensor", DOMAIN, f"{uid}_input_{info.id}"))
    }


def wanted_sensors(
    hass: HomeAssistant, entry: ProtegeConfigEntry, alarmo_area: str
) -> dict[str, dict[str, Any]]:
    """Alarmo sensor settings for each zone of the synced Protege area."""
    runtime = entry.runtime_data
    area_id = int(entry.options[OPT_ALARMO_AREA])
    night = entry.options.get(OPT_NIGHT_MODE, {}).get(str(area_id), "instant")
    input_types: dict[str, str] = entry.options.get(OPT_INPUT_TYPES, {})
    registry = er.async_get(hass)
    uid = controller_uid(runtime.coordinator)
    wanted: dict[str, dict[str, Any]] = {}
    for info in runtime.coordinator.area_inputs(area_id):
        entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{uid}_input_{info.id}")
        if entity_id is None:
            continue
        in_stay = info.armed_in_stay(area_id)
        modes = ["armed_away", "armed_vacation"]
        if in_stay:
            modes.append("armed_home")
        if night != "stay" or in_stay:
            modes.append("armed_night")
        wanted[entity_id] = {
            "type": _TYPES.get(input_types.get(str(info.id), DEFAULT_INPUT_TYPE), "other"),
            "modes": modes,
            "use_exit_delay": False,
            "use_entry_delay": False,
            "area": alarmo_area,
            "enabled": False,  # the controller detects; Alarmo is triggered by the sync
        }
    return wanted


def _issue(hass: HomeAssistant, entry: ProtegeConfigEntry, problem: bool) -> None:
    issue_id = f"{ISSUE_ALARMO}_{entry.entry_id}"
    if problem:
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_ALARMO,
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_sync_alarmo_sensors(
    hass: HomeAssistant, entry: ProtegeConfigEntry, *, wanted_on: bool | None = None
) -> None:
    """Add the zones missing from Alarmo, or remove the ones added here before.

    A zone already in Alarmo is never rewritten, so changes made in Alarmo's
    own page (modes, groups, switching it on) stay.
    """
    want = handled_by_alarmo(entry) if wanted_on is None else wanted_on
    store = _store(hass, entry)
    added = set(await store.async_load() or [])
    coordinator = _coordinator(hass)
    if not want:
        _issue(hass, entry, False)
        if not added:
            return
        if coordinator is None:
            if not hass.config_entries.async_entries("alarmo"):
                await store.async_remove()  # Alarmo uninstalled: nothing left to take out
            return  # else Alarmo isn't loaded yet: try again next time
        try:
            for entity_id in added:
                if coordinator.store.async_get_sensor(entity_id):
                    coordinator.async_update_sensor_config(entity_id, {"remove": True})
        except (AttributeError, TypeError, ValueError) as err:
            _LOGGER.warning("Alarmo sensors: couldn't remove the zones added before: %s", err)
            return
        async_dispatcher_send(hass, "alarmo_update_frontend")
        await store.async_remove()
        return
    try:
        if coordinator is None:
            raise LookupError("Alarmo isn't loaded")
        alarmo_area = _alarmo_area(hass, entry.options[OPT_ALARMO_ENTITY])
        if alarmo_area is None:
            raise LookupError(f"{entry.options[OPT_ALARMO_ENTITY]} isn't an Alarmo area")
        wanted = wanted_sensors(hass, entry, alarmo_area)
        try:
            for entity_id, config in wanted.items():
                if coordinator.store.async_get_sensor(entity_id):
                    continue  # in Alarmo already (added here or by hand): leave it as it is
                coordinator.async_update_sensor_config(entity_id, dict(config))
                added.add(entity_id)
            unread = _unread_zones(hass, entry)
            for entity_id in added - wanted.keys() - unread:
                if coordinator.store.async_get_sensor(entity_id):
                    coordinator.async_update_sensor_config(entity_id, {"remove": True})
            added &= wanted.keys() | unread
        finally:
            await store.async_save(sorted(added))  # so a part-way failure isn't forgotten
        async_dispatcher_send(hass, "alarmo_update_frontend")
    except (LookupError, AttributeError, TypeError, ValueError) as err:
        _LOGGER.warning("Alarmo sensors: couldn't update Alarmo's sensor list: %s", err)
        _issue(hass, entry, True)
        return
    _issue(hass, entry, False)
