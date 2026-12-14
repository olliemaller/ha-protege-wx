"""Config and options flows for the ICT Protege WX integration."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)

from .coordinator import REFUSALS_BEFORE_EMPTY, AreaInfo, InputInfo, readable

try:  # Home Assistant 2025.8+: the entry reloads itself after options change.
    from homeassistant.config_entries import OptionsFlowWithReload as _BaseOptionsFlow
except ImportError:  # pragma: no cover - older Home Assistant
    _BaseOptionsFlow = OptionsFlow  # type: ignore[misc,assignment]
from aioprotegewx import (
    PROTOCOL_AUTO,
    TBL_AREAS,
    TBL_DOORS,
    TBL_INPUTS,
    ProtegeAuthError,
    ProtegeClient,
    ProtegeCommandError,
    ProtegeConnectionError,
    ProtegeError,
    normalise_host,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .compat import vol
from .const import (
    ALARMO_DIRECTIONS,
    CONF_MAC,
    CONF_PROTOCOL,
    CONF_SERIAL,
    DEFAULT_ARM_WHEN_READY_MINUTES,
    DEFAULT_IDLE_SCAN_INTERVAL,
    DEFAULT_INPUT_TYPE,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_VISITOR_MINUTES,
    DEFAULT_WEB_PORT,
    DOMAIN,
    INPUT_TYPES,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    NIGHT_MODES,
    OPT_ALARMO_AREA,
    OPT_ALARMO_CODE,
    OPT_ALARMO_DIRECTION,
    OPT_ALARMO_ENTITY,
    OPT_ARM_WHEN_READY_MINUTES,
    OPT_CODE_ARM_REQUIRED,
    OPT_CODE_UNLOCK_REQUIRED,
    OPT_DELAYS,
    OPT_IDLE_SCAN_INTERVAL,
    OPT_INPUT_TYPES,
    OPT_NIGHT_MODE,
    OPT_NOTIFY_FAILED_ARM,
    OPT_OUTPUTS,
    OPT_OUTPUTS_PIN,
    OPT_PANEL_CODE,
    OPT_SCAN_INTERVAL,
    OPT_SHOW_ARMING,
    OPT_USERS,
    OPT_VISITOR_MINUTES,
    USER_CAN_ARM,
    USER_CAN_DISARM,
    USER_DAYS,
    USER_ENABLED,
    USER_EXPIRES,
    USER_FROM,
    USER_NAME,
    USER_UNTIL,
    WEEKDAYS,
)
from .users import UserCodes, describe_schedule, make_user

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Optional(CONF_VERIFY_SSL, default=False): selector.BooleanSelector(),
    }
)
MIN_CODE_LENGTH = 4


async def validate_login(
    hass: HomeAssistant, host: str, username: str, password: str, verify_ssl: bool = False
) -> dict[str, Any]:
    """Log in once, read the serial number, log out. Returns entry data extras.

    ``host`` may start with https:// for an HTTPS web interface.
    """
    from . import create_session  # local import keeps the flow importable alone

    session = create_session(hass)
    client = ProtegeClient(
        session, host, username, password, protocol=PROTOCOL_AUTO, verify_ssl=verify_ssl
    )
    try:
        await client.login()
        try:
            health = await client.health_values()
        except ProtegeAuthError:
            raise
        except ProtegeError:
            health = {}
        # Prove the operator can at least read live status. A refused table is
        # reported by check_permissions instead of blocking setup.
        await readable(client.area_status())
        return {
            CONF_PROTOCOL: client.protocol,
            CONF_SERIAL: (health.get("SerialNumber") or "").strip() or None,
            "missing": await check_permissions(client, health),
        }
    finally:
        await client.close()  # logs out; Home Assistant cleans up the session


# What each missing permission costs, for the setup warning.
PERMISSION_EFFECTS = {
    "areas": "Areas: no alarm panels can be set up (give the operator the areas to view and control).",
    "area_status": "Area status: alarm states won't show.",
    "inputs": "Inputs: no zone sensors, bypass or open-zone checks.",
    "doors": "Doors: no locks or door sensors.",
    "details": "Record details: every zone is treated as in use, Stay and Instant arming are assumed, and delays use defaults.",
    "events": "Event log: no events, logbook, \"who did it\", failed-arm reasons, emergencies or last-seen sensors.",
    "health": "Health: no supply voltage, controller troubles or serial number (so the controller can't be told apart if its address changes).",
}


async def check_permissions(client: ProtegeClient, health: dict[str, str]) -> list[str]:
    """Which of the things this integration reads the operator can't see.

    A refused request reads as empty, so "empty" is taken as "not permitted".
    A "command failed" refusal is asked again, as polls do, since a busy
    controller refuses now and then too.
    """
    missing: list[str] = []

    async def empty(call: Callable[[], Awaitable[Any]]) -> bool:
        for _ in range(REFUSALS_BEFORE_EMPTY):
            try:
                return not await call()
            except ProtegeAuthError:
                raise
            except ProtegeCommandError:
                continue
            except ProtegeError:
                return True
        return True

    areas = {}
    try:
        areas = await client.list_records(TBL_AREAS)
    except ProtegeAuthError:
        raise
    except ProtegeError:
        pass
    if not areas:
        missing.append("areas")
    elif await empty(client.area_status):
        missing.append("area_status")
    if await empty(partial(client.list_records, TBL_INPUTS)) or await empty(client.input_status):
        missing.append("inputs")
    if not await empty(partial(client.list_records, TBL_DOORS)) and await empty(client.door_status):
        missing.append("doors")
    if areas and await empty(partial(client.get_record, TBL_AREAS, next(iter(areas)))):
        missing.append("details")
    if await empty(client.events):
        missing.append("events")
    if not health:
        missing.append("health")
    return missing


def _is_https(raw_host: str) -> bool:
    return raw_host.strip().lower().startswith("https://")


def _missing_https(raw_host: str) -> bool:
    """Port 443 without https:// in front: almost certainly an HTTPS web interface."""
    return not _is_https(raw_host) and normalise_host(raw_host).rsplit(":", 1)[-1] == "443"


def _errors_for(
    err: Exception, placeholders: dict[str, str], raw_host: str = ""
) -> dict[str, str]:
    if isinstance(err, ProtegeConnectionError) and _missing_https(raw_host):
        return {"base": "use_https"}
    if isinstance(err, ProtegeAuthError):
        if err.lockout_seconds:
            placeholders["seconds"] = str(err.lockout_seconds)
            return {"base": "locked_out"}
        return {"base": "invalid_auth"}
    if isinstance(err, ProtegeConnectionError):
        return {"base": "cannot_connect"}
    _LOGGER.exception("Unexpected error talking to the controller")
    return {"base": "unknown"}


def _other_controller(entry: ConfigEntry, serial: str | None) -> bool:
    """Is ``serial`` another controller's than the entry's? An entry found by
    DHCP whose serial wasn't readable then has its MAC as unique ID, which
    can't be compared with a serial."""
    unique_id = entry.unique_id
    if not serial or not unique_id or unique_id == entry.data.get(CONF_MAC):
        return False
    return serial != unique_id


class ProtegeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for a Protege WX controller."""

    VERSION = 1
    _mac: str | None = None

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """An ICT device (MAC 00:1B:C2) joined the network, or a known one moved."""
        mac = format_mac(discovery_info.macaddress)
        ip = discovery_info.ip
        for entry in self._async_current_entries(include_ignore=False):
            host = entry.data.get(CONF_HOST, "")
            name, _, port = host.partition(":")
            if entry.data.get(CONF_MAC) == mac:
                if name != ip:
                    new_host = f"{ip}:{port}" if port else ip
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_HOST: new_host}
                    )
                    if entry.state is ConfigEntryState.LOADED:
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="already_configured")
            if name == ip:
                # Set up by hand before: remember its MAC so a move is followed.
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_MAC: mac}
                )
                return self.async_abort(reason="already_configured")
        # Its serial number needs a login, so the MAC stands in until then.
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured()
        self._mac = mac
        self._discovered_host = f"{ip}:{DEFAULT_WEB_PORT}"
        self.context["title_placeholders"] = {"host": ip}
        return await self.async_step_user()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is None and getattr(self, "_discovered_host", None):
            user_input_defaults: dict[str, Any] | None = {CONF_HOST: self._discovered_host}
        else:
            user_input_defaults = user_input
        if user_input is not None:
            host = normalise_host(user_input[CONF_HOST])
            self._async_abort_entries_match({CONF_HOST: host})
            self._verify_ssl = bool(user_input.get(CONF_VERIFY_SSL, False))
            try:
                extra = await validate_login(
                    self.hass,
                    user_input[CONF_HOST],
                    user_input[CONF_USERNAME],
                    user_input[CONF_PASSWORD],
                    self._verify_ssl,
                )
            except Exception as err:  # noqa: BLE001 - mapped to form errors
                errors = _errors_for(err, placeholders, user_input[CONF_HOST])
            else:
                if extra[CONF_SERIAL]:
                    await self.async_set_unique_id(
                        extra[CONF_SERIAL], raise_on_progress=False
                    )
                    self._abort_if_unique_id_configured(
                        updates={CONF_HOST: host, CONF_SSL: _is_https(user_input[CONF_HOST])}
                    )
                self._pending = {
                    CONF_HOST: host,
                    CONF_SSL: _is_https(user_input[CONF_HOST]),
                    CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_PROTOCOL: extra[CONF_PROTOCOL],
                }
                if self._mac:
                    self._pending[CONF_MAC] = self._mac
                self._missing = extra["missing"]
                if self._missing:
                    return await self.async_step_permissions()
                return self._create()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input_defaults),
            errors=errors,
            description_placeholders=placeholders,
        )

    _pending: dict[str, Any]
    _missing: list[str]
    _verify_ssl = False

    def _create(self) -> ConfigFlowResult:
        return self.async_create_entry(
            title=f"Protege WX ({self._pending[CONF_HOST]})",
            data=self._pending,
            options={CONF_VERIFY_SSL: self._verify_ssl},
        )

    async def async_step_permissions(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Warn about what the operator can't see: fix it and re-check, or carry on."""
        return self.async_show_menu(
            step_id="permissions",
            menu_options=["recheck", "continue_anyway"],
            description_placeholders={
                "username": self._pending[CONF_USERNAME],
                "missing": "\n".join(f"- {PERMISSION_EFFECTS[m]}" for m in self._missing),
            },
        )

    async def async_step_recheck(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        from . import controller_address

        try:
            extra = await validate_login(
                self.hass,
                controller_address(self._pending),
                self._pending[CONF_USERNAME],
                self._pending[CONF_PASSWORD],
                self._verify_ssl,
            )
        except Exception as err:  # noqa: BLE001 - show the warning again
            _LOGGER.debug("Permission re-check failed: %s", err)
        else:
            self._missing = extra["missing"]
            if not self._missing:
                return self._create()
        return await self.async_step_permissions()

    async def async_step_continue_anyway(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._create()

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"host": entry.data[CONF_HOST]}
        if user_input is not None:
            from . import controller_address

            try:
                extra = await validate_login(
                    self.hass,
                    controller_address(entry.data),
                    user_input[CONF_USERNAME],
                    user_input[CONF_PASSWORD],
                    entry.options.get(CONF_VERIFY_SSL, False),
                )
            except Exception as err:  # noqa: BLE001
                errors = _errors_for(err, placeholders)
            else:
                if _other_controller(entry, extra[CONF_SERIAL]):
                    return self.async_abort(reason="wrong_controller")
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_PROTOCOL: extra[CONF_PROTOCOL],
                    },
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=entry.data[CONF_USERNAME]): str,
                vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            host = normalise_host(user_input[CONF_HOST])
            verify_ssl = bool(user_input.get(CONF_VERIFY_SSL, False))
            try:
                extra = await validate_login(
                    self.hass,
                    user_input[CONF_HOST],
                    user_input[CONF_USERNAME],
                    user_input[CONF_PASSWORD],
                    verify_ssl,
                )
            except Exception as err:  # noqa: BLE001
                errors = _errors_for(err, placeholders, user_input[CONF_HOST])
            else:
                if _other_controller(entry, extra[CONF_SERIAL]):
                    return self.async_abort(reason="wrong_controller")
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_HOST: host,
                        CONF_SSL: _is_https(user_input[CONF_HOST]),
                        CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_PROTOCOL: extra[CONF_PROTOCOL],
                    },
                    options={**entry.options, CONF_VERIFY_SSL: verify_ssl},
                )
        from . import controller_address

        suggested = {
            CONF_HOST: controller_address(entry.data),
            CONF_USERNAME: entry.data[CONF_USERNAME],
            CONF_VERIFY_SSL: entry.options.get(CONF_VERIFY_SSL, False),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input or suggested),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return ProtegeOptionsFlow()


def _area_key(area: AreaInfo, field: str) -> str:
    """Field key shown as the label, since area names aren't translatable."""
    label = {"night": "Night arms as", "exit": "exit delay", "entry": "entry delay"}[field]
    return f"{area.name}: {label}"


def _input_key(info: InputInfo) -> str:
    """Field key shown as the label, since input names aren't translatable."""
    return f"{info.name} (input {info.id})"


class ProtegeOptionsFlow(_BaseOptionsFlow):
    """Settings, input types, and the users whose PINs arm and disarm."""

    def __init__(self) -> None:
        self._editing: str | None = None
        self._base: dict[str, Any] | None = None

    def _options(self) -> dict[str, Any]:
        return dict(self._base if self._base is not None else self.config_entry.options)

    def _users(self) -> list[dict[str, Any]]:
        return list(self._options().get(OPT_USERS, []))

    def _save(self, **changes: Any) -> ConfigFlowResult:
        return self.async_create_entry(data={**self._options(), **changes})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        options = dict(self.config_entry.options)
        # Convert a v0.1 single panel code into a hashed user (off the event loop).
        legacy = (options.pop(OPT_PANEL_CODE, "") or "").strip()
        if legacy and not options.get(OPT_USERS):
            options[OPT_USERS] = [
                await self.hass.async_add_executor_job(make_user, "Panel code", legacy)
            ]
        self._base = options
        return self.async_show_menu(step_id="init", menu_options=["settings", "areas", "inputs", "users", "alarmo"])

    # ── settings ───────────────────────────────────────────────────────────

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        site = self.config_entry.runtime_data.site
        options = self._options()
        if user_input is not None:
            return self._save(
                **{
                    OPT_SCAN_INTERVAL: int(user_input[OPT_SCAN_INTERVAL]),
                    OPT_IDLE_SCAN_INTERVAL: max(
                        int(user_input[OPT_SCAN_INTERVAL]),
                        int(user_input.get(OPT_IDLE_SCAN_INTERVAL, DEFAULT_IDLE_SCAN_INTERVAL)),
                    ),
                    OPT_SHOW_ARMING: bool(user_input.get(OPT_SHOW_ARMING, False)),
                    CONF_VERIFY_SSL: bool(user_input.get(CONF_VERIFY_SSL, False)),
                    OPT_NOTIFY_FAILED_ARM: bool(user_input.get(OPT_NOTIFY_FAILED_ARM, True)),
                    OPT_CODE_ARM_REQUIRED: bool(user_input.get(OPT_CODE_ARM_REQUIRED, True)),
                    OPT_CODE_UNLOCK_REQUIRED: bool(user_input.get(OPT_CODE_UNLOCK_REQUIRED, False)),
                    OPT_OUTPUTS: [str(rec_id) for rec_id in user_input.get(OPT_OUTPUTS, [])],
                    OPT_OUTPUTS_PIN: [str(rec_id) for rec_id in user_input.get(OPT_OUTPUTS_PIN, [])],
                    OPT_VISITOR_MINUTES: int(
                        user_input.get(OPT_VISITOR_MINUTES, DEFAULT_VISITOR_MINUTES)
                    ),
                    OPT_ARM_WHEN_READY_MINUTES: int(
                        user_input.get(OPT_ARM_WHEN_READY_MINUTES, DEFAULT_ARM_WHEN_READY_MINUTES)
                    ),
                }
            )
        output_choices = [
            selector.SelectOptionDict(value=str(rec_id), label=f"{name} ({rec_id})")
            for rec_id, name in site.outputs.items()
        ]
        schema = vol.Schema(
            {
                vol.Required(
                    OPT_SCAN_INTERVAL,
                    default=options.get(OPT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    OPT_IDLE_SCAN_INTERVAL,
                    default=options.get(OPT_IDLE_SCAN_INTERVAL, DEFAULT_IDLE_SCAN_INTERVAL),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    OPT_SHOW_ARMING, default=options.get(OPT_SHOW_ARMING, False)
                ): selector.BooleanSelector(),
                vol.Optional(
                    OPT_NOTIFY_FAILED_ARM, default=options.get(OPT_NOTIFY_FAILED_ARM, True)
                ): selector.BooleanSelector(),
                vol.Optional(
                    OPT_CODE_ARM_REQUIRED, default=options.get(OPT_CODE_ARM_REQUIRED, True)
                ): selector.BooleanSelector(),
                vol.Optional(
                    OPT_CODE_UNLOCK_REQUIRED, default=options.get(OPT_CODE_UNLOCK_REQUIRED, False)
                ): selector.BooleanSelector(),
                vol.Optional(
                    OPT_OUTPUTS, default=options.get(OPT_OUTPUTS, [])
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=output_choices,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    OPT_OUTPUTS_PIN, default=options.get(OPT_OUTPUTS_PIN, [])
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=output_choices,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    OPT_VISITOR_MINUTES,
                    default=options.get(OPT_VISITOR_MINUTES, DEFAULT_VISITOR_MINUTES),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=240, step=1, unit_of_measurement="min",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    OPT_ARM_WHEN_READY_MINUTES,
                    default=options.get(OPT_ARM_WHEN_READY_MINUTES, DEFAULT_ARM_WHEN_READY_MINUTES),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=240, step=1, unit_of_measurement="min",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_VERIFY_SSL, default=options.get(CONF_VERIFY_SSL, False)
                ): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="settings", data_schema=schema)

    # ── areas: night mode and delays ───────────────────────────────────────

    async def async_step_areas(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        runtime = self.config_entry.runtime_data
        areas = [a for a in runtime.site.areas.values() if a.has_inputs is not False]
        if not areas:
            return self.async_abort(reason="no_areas")
        options = self._options()
        night: dict[str, str] = dict(options.get(OPT_NIGHT_MODE, {}))
        delays: dict[str, dict[str, int]] = dict(options.get(OPT_DELAYS, {}))
        if user_input is not None:
            for area in areas:
                key = str(area.id)
                night[key] = user_input.get(_area_key(area, "night"), "off")
                # Keep only what differs from the controller's own programming,
                # so a later change on the controller still shows through.
                chosen = {
                    phase: int(user_input[_area_key(area, phase)])
                    for phase in ("exit", "entry")
                    if int(user_input[_area_key(area, phase)])
                    != (area.exit_delay if phase == "exit" else area.entry_delay)
                }
                if chosen:
                    delays[key] = chosen
                else:
                    delays.pop(key, None)
            return self._save(**{OPT_NIGHT_MODE: night, OPT_DELAYS: delays})
        seconds = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=600, step=1, unit_of_measurement="s",
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        fields: dict[Any, Any] = {}
        for area in areas:
            modes = [
                m for m in NIGHT_MODES
                if m == "off"
                or (m == "instant" and area.instant_enabled)
                or (m == "stay" and area.stay_enabled)
            ]
            current = night.get(str(area.id), "instant")
            if current not in modes:
                current = "off"
            fields[vol.Required(_area_key(area, "night"), default=current)] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=modes, translation_key="night_mode",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
            coordinator = runtime.coordinator
            fields[vol.Required(
                _area_key(area, "exit"), default=coordinator.area_delay(area.id, "exit")
            )] = seconds
            fields[vol.Required(
                _area_key(area, "entry"), default=coordinator.area_delay(area.id, "entry")
            )] = seconds
        return self.async_show_form(step_id="areas", data_schema=vol.Schema(fields))

    # ── Alarmo sync ────────────────────────────────────────────────────────

    async def async_step_alarmo(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        from homeassistant.helpers import entity_registry as er

        runtime = self.config_entry.runtime_data
        areas = [a for a in runtime.site.areas.values() if a.has_inputs is not False]
        if not areas:
            return self.async_abort(reason="no_areas")
        options = self._options()
        if user_input is not None:
            entity = user_input.get(OPT_ALARMO_ENTITY) or None
            changes: dict[str, Any] = {
                OPT_ALARMO_ENTITY: entity,
                OPT_ALARMO_AREA: int(user_input.get(OPT_ALARMO_AREA, areas[0].id)) if entity else None,
                OPT_ALARMO_DIRECTION: user_input.get(OPT_ALARMO_DIRECTION, "both"),
            }
            code = (user_input.get(OPT_ALARMO_CODE) or "").strip()
            if code:
                changes[OPT_ALARMO_CODE] = code
            elif user_input.get("clear_code") or not entity:
                changes[OPT_ALARMO_CODE] = None
            return self._save(**changes)
        own = [
            e.entity_id
            for e in er.async_entries_for_config_entry(er.async_get(self.hass), self.config_entry.entry_id)
            if e.domain == "alarm_control_panel"
        ]
        current_entity = options.get(OPT_ALARMO_ENTITY)
        schema = vol.Schema(
            {
                vol.Optional(
                    OPT_ALARMO_ENTITY,
                    description={"suggested_value": current_entity} if current_entity else None,
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="alarm_control_panel", exclude_entities=own)
                ),
                vol.Required(
                    OPT_ALARMO_AREA, default=str(options.get(OPT_ALARMO_AREA) or areas[0].id)
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[selector.SelectOptionDict(value=str(a.id), label=a.name) for a in areas],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    OPT_ALARMO_DIRECTION, default=options.get(OPT_ALARMO_DIRECTION, "both")
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(ALARMO_DIRECTIONS),
                        translation_key="alarmo_direction",
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(OPT_ALARMO_CODE): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional("clear_code", default=False): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="alarmo",
            data_schema=schema,
            description_placeholders={"code_set": "yes" if options.get(OPT_ALARMO_CODE) else "no"},
        )

    # ── input types ────────────────────────────────────────────────────────

    async def async_step_inputs(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        site = self.config_entry.runtime_data.site
        current: dict[str, str] = self._options().get(OPT_INPUT_TYPES, {})
        if not site.inputs:
            return self.async_abort(reason="no_inputs")
        if user_input is not None:
            types = {str(info.id): user_input[_input_key(info)] for info in site.inputs.values()}
            return self._save(**{OPT_INPUT_TYPES: types})
        type_selector = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(INPUT_TYPES),
                translation_key="input_type",
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
        schema = vol.Schema(
            {
                vol.Required(
                    _input_key(info), default=current.get(str(info.id), DEFAULT_INPUT_TYPE)
                ): type_selector
                for info in site.inputs.values()
            }
        )
        return self.async_show_form(step_id="inputs", data_schema=schema)

    # ── users ──────────────────────────────────────────────────────────────

    @staticmethod
    def _schedule_schema(current: dict[str, Any]) -> dict[Any, Any]:
        """When the PIN works: on/off, days, hours and an end date (all optional)."""
        fields: dict[Any, Any] = {
            vol.Required(USER_ENABLED, default=current.get(USER_ENABLED, True)): selector.BooleanSelector(),
            vol.Optional(USER_DAYS, default=current.get(USER_DAYS) or list(WEEKDAYS)): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(WEEKDAYS), multiple=True, translation_key="weekday",
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        }
        for key in (USER_FROM, USER_UNTIL):
            fields[vol.Optional(key, description={"suggested_value": current.get(key)})] = selector.TimeSelector()
        fields[vol.Optional(USER_EXPIRES, description={"suggested_value": current.get(USER_EXPIRES)})] = (
            selector.DateSelector()
        )
        return fields

    @staticmethod
    def _schedule_values(user_input: dict[str, Any]) -> dict[str, Any]:
        days = [d for d in user_input.get(USER_DAYS) or [] if d in WEEKDAYS]
        return {
            USER_ENABLED: bool(user_input.get(USER_ENABLED, True)),
            USER_DAYS: [] if len(days) == len(WEEKDAYS) else days,
            USER_FROM: user_input.get(USER_FROM) or None,
            USER_UNTIL: user_input.get(USER_UNTIL) or None,
            USER_EXPIRES: user_input.get(USER_EXPIRES) or None,
        }

    async def async_step_users(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        menu = ["add_user"]
        if self._users():
            menu += ["edit_user", "remove_user"]
        return self.async_show_menu(
            step_id="users",
            menu_options=menu,
            description_placeholders={
                "users": ", ".join(
                    u[USER_NAME] + (f" ({sched})" if (sched := describe_schedule(u)) else "")
                    for u in self._users()
                ) or "-",
            },
        )

    async def _code_in_use(self, code: str, ignore: str | None = None) -> bool:
        others = [u for u in self._users() if u[USER_NAME] != ignore]
        checker = UserCodes({OPT_USERS: others})
        result = await self.hass.async_add_executor_job(checker.check, code, "disarm")
        return result.reason != "invalid_code" and others != []

    def _code_errors(self, code: str, confirm: str) -> dict[str, str]:
        if not code.isdigit():
            return {"code": "code_not_numeric"}
        if len(code) < MIN_CODE_LENGTH:
            return {"code": "code_too_short"}
        if code != confirm:
            return {"confirm_code": "code_mismatch"}
        return {}

    async def async_step_add_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[USER_NAME].strip()
            code = user_input["code"].strip()
            if not name:
                errors[USER_NAME] = "name_required"
            elif any(u[USER_NAME].lower() == name.lower() for u in self._users()):
                errors[USER_NAME] = "name_in_use"
            errors |= self._code_errors(code, user_input["confirm_code"].strip())
            if not errors and await self._code_in_use(code):
                errors["code"] = "code_in_use"
            if not errors:
                user = await self.hass.async_add_executor_job(
                    make_user, name, code, user_input[USER_CAN_ARM], user_input[USER_CAN_DISARM]
                )
                user |= self._schedule_values(user_input)
                return self._save(**{OPT_USERS: [*self._users(), user]})
        schema = vol.Schema(
            {
                vol.Required(USER_NAME): str,
                vol.Required("code"): PASSWORD_SELECTOR,
                vol.Required("confirm_code"): PASSWORD_SELECTOR,
                vol.Required(USER_CAN_ARM, default=True): selector.BooleanSelector(),
                vol.Required(USER_CAN_DISARM, default=True): selector.BooleanSelector(),
                **self._schedule_schema({}),
            }
        )
        return self.async_show_form(
            step_id="add_user",
            data_schema=self.add_suggested_values_to_schema(
                schema, {k: v for k, v in (user_input or {}).items() if "code" not in k}
            ),
            errors=errors,
        )

    async def async_step_edit_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        names = [u[USER_NAME] for u in self._users()]
        if user_input is not None:
            self._editing = user_input[USER_NAME]
            return await self.async_step_edit_user_details()
        return self.async_show_form(
            step_id="edit_user",
            data_schema=vol.Schema(
                {vol.Required(USER_NAME): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=names, mode=selector.SelectSelectorMode.LIST)
                )}
            ),
        )

    async def async_step_edit_user_details(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        users = self._users()
        current = next((u for u in users if u[USER_NAME] == self._editing), None)
        if current is None:
            return self.async_abort(reason="user_not_found")
        errors: dict[str, str] = {}
        if user_input is not None:
            code = (user_input.get("code") or "").strip()
            updated = {
                **current,
                USER_CAN_ARM: user_input[USER_CAN_ARM],
                USER_CAN_DISARM: user_input[USER_CAN_DISARM],
                **self._schedule_values(user_input),
            }
            if code:
                errors = self._code_errors(code, (user_input.get("confirm_code") or "").strip())
                if not errors and await self._code_in_use(code, ignore=current[USER_NAME]):
                    errors["code"] = "code_in_use"
                if not errors:
                    fresh = await self.hass.async_add_executor_job(
                        make_user, current[USER_NAME], code
                    )
                    updated |= {k: fresh[k] for k in fresh if k not in (USER_CAN_ARM, USER_CAN_DISARM)}
            if not errors:
                return self._save(
                    **{OPT_USERS: [updated if u is current else u for u in users]}
                )
        schema = vol.Schema(
            {
                vol.Optional("code"): PASSWORD_SELECTOR,
                vol.Optional("confirm_code"): PASSWORD_SELECTOR,
                vol.Required(USER_CAN_ARM, default=current.get(USER_CAN_ARM, True)): selector.BooleanSelector(),
                vol.Required(
                    USER_CAN_DISARM, default=current.get(USER_CAN_DISARM, True)
                ): selector.BooleanSelector(),
                **self._schedule_schema(current),
            }
        )
        return self.async_show_form(
            step_id="edit_user_details",
            data_schema=schema,
            errors=errors,
            description_placeholders={"user": current[USER_NAME]},
        )

    async def async_step_remove_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        names = [u[USER_NAME] for u in self._users()]
        if user_input is not None:
            remove = set(user_input.get("remove", []))
            return self._save(**{OPT_USERS: [u for u in self._users() if u[USER_NAME] not in remove]})
        return self.async_show_form(
            step_id="remove_user",
            data_schema=vol.Schema(
                {vol.Required("remove"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=names, multiple=True, mode=selector.SelectSelectorMode.LIST
                    )
                )}
            ),
        )
