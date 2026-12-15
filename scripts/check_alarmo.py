"""Check that an Alarmo source tree still has what alarmo_sensors.py relies on.

Usage: python scripts/check_alarmo.py <path to alarmo's custom_components/alarmo>
Exits 1 with the list of what's missing. Reads the source only; nothing is run.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

CHECKS = {
    "__init__.py": [
        ('hass.data[const.DOMAIN] = {"coordinator"', "the coordinator in hass.data['alarmo']"),
        ("def async_update_sensor_config(self, entity_id", "coordinator.async_update_sensor_config(entity_id, data)"),
        ("const.ATTR_REMOVE in data", "removing a sensor with {'remove': True}"),
        ("self.store.async_get_sensor(entity_id)", "coordinator.store"),
    ],
    "store.py": [("def async_get_sensor(self, entity_id)", "store.async_get_sensor(entity_id)")],
    "const.py": [('ATTR_REMOVE = "remove"', "the 'remove' key")],
    "alarm_control_panel.py": [
        ('f"{const.DOMAIN}_area_{', "area unique IDs 'alarmo_area_<id>'"),
        ("async def async_alarm_trigger(", "alarm_control_panel.alarm_trigger"),
    ],
}
SENSOR_FIELDS = {"type", "modes", "use_exit_delay", "use_entry_delay", "area", "enabled"}
SENSOR_TYPES = {"door", "window", "motion", "tamper", "environmental", "other"}


def _sensor_fields(store: str) -> set[str]:
    """Attribute names of the SensorEntry class in store.py."""
    for node in ast.walk(ast.parse(store)):
        if isinstance(node, ast.ClassDef) and node.name == "SensorEntry":
            return {
                t.id
                for stmt in node.body
                if isinstance(stmt, ast.Assign)
                for t in stmt.targets
                if isinstance(t, ast.Name)
            }
    return set()


def missing(root: Path) -> list[str]:
    problems = []
    for name, needles in CHECKS.items():
        path = root / name
        text = path.read_text() if path.exists() else ""
        problems += [f"{name}: {what}" for needle, what in needles if needle not in text]
    store = (root / "store.py").read_text() if (root / "store.py").exists() else ""
    if lost := SENSOR_FIELDS - _sensor_fields(store):
        problems.append(f"store.py: SensorEntry fields {sorted(lost)}")
    sensors = (root / "sensors.py").read_text() if (root / "sensors.py").exists() else ""
    if lost := {t for t in SENSOR_TYPES if f'= "{t}"' not in sensors}:
        problems.append(f"sensors.py: sensor types {sorted(lost)}")
    return problems


if __name__ == "__main__":
    problems = missing(Path(sys.argv[1]))
    print("\n".join(problems) or "Alarmo still has everything the integration uses.")
    sys.exit(1 if problems else 0)
