"""Diagnostics for the ICT Protege WX integration.

Diagnostics are meant to be attached to bug reports, so credentials, the
host, serial number, MAC address, PIN hashes and every name (people, areas, doors,
inputs, outputs) are redacted. Areas, doors and inputs keep their record numbers.
Nothing extra is requested from the controller.
"""
from __future__ import annotations

import re
from dataclasses import asdict
from typing import Any

from aioprotegewx import ParsedEvent
from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from . import ProtegeConfigEntry
from .const import CONF_MAC, CONF_SERIAL, OPT_ALARMO_CODE, OPT_PANEL_CODE, OPT_USERS

TO_REDACT = {
    CONF_PASSWORD, CONF_USERNAME, CONF_HOST, CONF_SERIAL, CONF_MAC, OPT_PANEL_CODE, OPT_USERS,
    OPT_ALARMO_CODE, "serial", "SerialNumber", "IPAddress",
}

# "... By User Jane Citizen", "... By Jane Citizen"
_BY = re.compile(r" By (?!Group |Door |Home Assistant\b|Schedule\b).+$")


def redact_names(text: str, names: set[str]) -> str:
    """Take known names out of a text, the longest first."""
    known = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True) if name)
    return re.sub(rf"(?<!\w)(?:{known})(?!\w)", REDACTED, text) if known else text


def redact_event_text(parsed: ParsedEvent, names: set[str]) -> str:
    """An event-log line without people's names or ``names`` (areas, doors...)."""
    text = parsed.event.text
    if parsed.event_type == "power_up":
        return text
    if parsed.subject not in names:
        # An emergency raised by a user, or a line that isn't recognised:
        # there's no telling where a name in it starts or ends.
        return f"{text.partition(' ')[0]} {REDACTED}"
    if parsed.user:
        text = text.replace(f"User {parsed.user} ", f"User {REDACTED} ", 1)
    return redact_names(_BY.sub(f" By {REDACTED}", text), names)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ProtegeConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data
    coordinator = data.coordinator
    state = coordinator.data
    site = data.site
    names = {
        *(item.name for table in (site.areas, site.doors, site.inputs) for item in table.values()),
        *site.trouble_inputs.values(),
        *site.outputs.values(),
    }
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "protocol": data.client.protocol,
        "events_supported": coordinator.events_supported,
        "connection": {
            "state": coordinator.connection_state,
            "last_success": coordinator.last_success.isoformat() if coordinator.last_success else None,
            "response_times_ms": [round(t * 1000) for t in coordinator.response_times],
            "logins_last_10_min": coordinator.logins_last_window(),
        },
        "site": {
            **async_redact_data(asdict(site), {*TO_REDACT, "name"}),
            "trouble_inputs": sorted(site.trouble_inputs),
            "outputs": sorted(site.outputs),
        },
        "status": {
            "areas": {
                k: {"state": v.state, "flags": sorted(v.flags), "raw": v.raw}
                for k, v in state.areas.items()
            },
            "doors": {k: {"lock": v.lock, "position": v.position} for k, v in state.doors.items()},
            "inputs": {k: {"state": v.state, "bypass": v.bypass} for k, v in state.inputs.items()},
            "trouble_inputs": {k: v.state for k, v in state.trouble_inputs.items()},
            "outputs": {k: v.state for k, v in state.outputs.items()},
            "health": async_redact_data(
                {k: v for k, v in state.health.items() if "mac" not in k.lower()}, TO_REDACT
            ),
            "health_troubles": [redact_names(text, names) for text in state.health_troubles],
        },
        "recent_events": [
            {
                "time": parsed.event.time.isoformat() if parsed.event.time else None,
                "kind": parsed.kind,
                "type": parsed.event_type,
                "text": redact_event_text(parsed, names),
            }
            for parsed in coordinator.history
        ],
    }
