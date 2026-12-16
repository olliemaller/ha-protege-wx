"""Constants for the ICT Protege WX integration."""
from __future__ import annotations

from typing import Final

DOMAIN: Final = "protege_wx"
MANUFACTURER: Final = "Integrated Control Technology"

CONF_PROTOCOL: Final = "protocol"
CONF_SERIAL: Final = "serial"
CONF_MAC: Final = "mac"
#: The web interface's usual HTTP port, for controllers found by DHCP.
DEFAULT_WEB_PORT: Final = 7377

# Options
OPT_SCAN_INTERVAL: Final = "scan_interval"  # fast loop, seconds
# Slower poll while nothing is happening; equal to the fast loop turns it off.
OPT_IDLE_SCAN_INTERVAL: Final = "idle_scan_interval"
DEFAULT_IDLE_SCAN_INTERVAL: Final = 2
# How long the fast loop keeps going after the last sign of activity.
BUSY_SECONDS: Final = 60
OPT_SHOW_ARMING: Final = "show_arming"
OPT_OUTPUTS: Final = "outputs"
OPT_OUTPUTS_PIN: Final = "outputs_need_pin"
OPT_INPUT_TYPES: Final = "input_types"
OPT_USERS: Final = "users"
OPT_CODE_ARM_REQUIRED: Final = "code_arm_required"
# Off by default: unlocking a door needs a PIN only when this is turned on.
OPT_CODE_UNLOCK_REQUIRED: Final = "code_unlock_required"
OPT_NOTIFY_FAILED_ARM: Final = "notify_failed_arm"
OPT_PANEL_CODE: Final = "panel_code"  # v0.1 single code, migrated to OPT_USERS
# Per area (keyed by area id as a string)
OPT_NIGHT_MODE: Final = "night_mode"  # {"16": "instant" | "stay" | "off"}
OPT_DELAYS: Final = "delays"  # {"16": {"exit": 60, "entry": 45}}
# Doors
OPT_VISITOR_MINUTES: Final = "visitor_minutes"
DEFAULT_VISITOR_MINUTES: Final = 15
# Arm when ready: how long to wait for the zones to close
OPT_ARM_WHEN_READY_MINUTES: Final = "arm_when_ready_minutes"
DEFAULT_ARM_WHEN_READY_MINUTES: Final = 30
# Alarmo two-way sync
OPT_ALARMO_ENTITY: Final = "alarmo_entity"
OPT_ALARMO_AREA: Final = "alarmo_area"
OPT_ALARMO_CODE: Final = "alarmo_code"
OPT_ALARMO_DIRECTION: Final = "alarmo_direction"
ALARMO_HANDLES: Final = "alarmo"  # two-way, plus zones in Alarmo and alarms passed on
ALARMO_DIRECTIONS: Final = ("both", "to_alarmo", ALARMO_HANDLES)

NIGHT_MODES: Final = ("instant", "stay", "off")
# What the protege_wx.arm action accepts: the controller's own arm modes.
ARM_MODES: Final = ("away", "stay", "instant")
BYPASS_MODES: Final = ("none", "temporary", "permanent")
LOCKDOWN_MODES: Final = ("entry", "exit", "both", "full", "clear")
DEFAULT_EXIT_DELAY: Final = 60
DEFAULT_ENTRY_DELAY: Final = 30

# User records in OPT_USERS
USER_NAME: Final = "name"
USER_CODE_HASH: Final = "code_hash"
USER_SALT: Final = "salt"
USER_CAN_ARM: Final = "can_arm"
USER_CAN_DISARM: Final = "can_disarm"
# Optional limits on when a user's PIN works (a cleaner, a tradesperson).
USER_ENABLED: Final = "enabled"
USER_DAYS: Final = "days"  # ["mon", ...]; empty or missing = every day
USER_FROM: Final = "from_time"  # "08:00:00"
USER_UNTIL: Final = "until_time"  # "17:00:00"; before from_time = overnight
USER_EXPIRES: Final = "expires"  # "2026-12-31": the PIN stops working after this day
WEEKDAYS: Final = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

DEFAULT_SCAN_INTERVAL: Final = 1
MIN_SCAN_INTERVAL: Final = 1
MAX_SCAN_INTERVAL: Final = 30
FULL_REFRESH_SECONDS: Final = 5.0
HEALTH_REFRESH_SECONDS: Final = 60.0
EVENT_HISTORY: Final = 50

# Bus events
EVENT_FAILED_TO_ARM: Final = "protege_wx_failed_to_arm"
EVENT_LOG: Final = "protege_wx_event"
EVENT_EMERGENCY: Final = "protege_wx_emergency"
EVENT_ARM_WHEN_READY: Final = "protege_wx_arm_when_ready"
# Logbook-only: carries a ready-made sentence; not meant for automations.
EVENT_LOGBOOK: Final = "protege_wx_logbook"

# Repairs
UNREACHABLE_ISSUE_SECONDS: Final = 15 * 60
LOW_VOLTAGE: Final = 12.0  # volts: raise the issue below this...
LOW_VOLTAGE_CLEAR: Final = 12.5  # ...and clear it at or above this
LOW_VOLTAGE_SECONDS: Final = 5 * 60
EVENT_LOG_EMPTY_SECONDS: Final = 5 * 60
ISSUE_UNREACHABLE: Final = "controller_unreachable"
ISSUE_LOW_VOLTAGE: Final = "low_supply_voltage"
ISSUE_EVENT_LOG: Final = "event_log_unreadable"
ISSUE_CLOCK: Final = "clock_drift"
ISSUE_EMERGENCY: Final = "emergency"
# One per door: raised after this many failed re-locks of a visitor unlock.
ISSUE_VISITOR_RELOCK: Final = "visitor_relock_failed"
VISITOR_RELOCK_ATTEMPTS: Final = 3
CLOCK_DRIFT_SECONDS: Final = 120  # raise above this...
CLOCK_DRIFT_CLEAR: Final = 60  # ...clear below this

DEFAULT_INPUT_TYPE: Final = "motion"
INPUT_TYPES: Final = (
    "motion",
    "occupancy",
    "door",
    "window",
    "garage_door",
    "opening",
    "vibration",
    "smoke",
    "gas",
    "moisture",
    "safety",
)
