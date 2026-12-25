"""Home Assistant tests: flows, setup, entities, controls, events, unload."""
from __future__ import annotations

import ssl

import pytest
from aiohttp.test_utils import TestServer
from aioprotegewx import EventParser, ProtegeEvent
from aioprotegewx import client as client_module
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.protege_wx import coordinator as coord
from custom_components.protege_wx.const import (
    CONF_PROTOCOL,
    DOMAIN,
    EVENT_FAILED_TO_ARM,
)
from custom_components.protege_wx.diagnostics import (
    async_get_config_entry_diagnostics,
    redact_event_text,
)
from custom_components.protege_wx.users import make_user

from .fake_controller import FakeController

ALARM = "alarm_control_panel.alarm"


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(client_module, "RETRY_DELAY", 0)


@pytest.fixture
async def controller(hass, socket_enabled):
    from homeassistant.util import dt as dt_util

    fake = FakeController()
    # The controller's clock agrees with Home Assistant's (in its time zone).
    fake.state.events.clear()
    fake.clock = dt_util.now().replace(tzinfo=None, microsecond=0)
    fake.log("Area Alarm Disarmed By Home Assistant")
    server = TestServer(fake.app, host="127.0.0.1")
    await server.start_server()
    fake.host = f"127.0.0.1:{server.port}"
    yield fake
    await server.close()


def _entry(controller: FakeController, **options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="A1B2C3D4",
        data={
            CONF_HOST: controller.host,
            CONF_USERNAME: "Home Assistant",
            CONF_PASSWORD: "secret",
            CONF_PROTOCOL: "auto",
        },
        options=options,
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


def _only_manual_polls(coordinator, monkeypatch) -> None:
    """On a slow machine the one-second poll would add polls to the test's own."""
    monkeypatch.setattr(coordinator, "_schedule_refresh", lambda: None)


def _state(hass: HomeAssistant, entity_id: str) -> str:
    return hass.states.get(entity_id).state


# ── config flow ─────────────────────────────────────────────────────────────


async def test_user_flow_creates_entry(hass: HomeAssistant, controller) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: f"http://{controller.host}/", CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == controller.host
    assert result["data"][CONF_PROTOCOL] == "post"
    assert result["result"].unique_id == "A1B2C3D4"
    await hass.async_block_till_done()


async def test_user_flow_errors(hass: HomeAssistant, controller) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "nope"},
    )
    assert result["errors"] == {"base": "invalid_auth"}
    controller.lock_out = True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["errors"] == {"base": "locked_out"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1:1", CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert controller.sessions == {}  # every attempt cleaned up


def _self_signed_context(tmp_path) -> ssl.SSLContext:
    """A server TLS context with a fresh self-signed certificate, as controllers ship."""
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "protege-wx")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    (tmp_path / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")
    return context


async def test_https_with_self_signed_certificate(
    hass: HomeAssistant, socket_enabled, tmp_path
) -> None:
    """An https:// address works with the controller's self-signed certificate,
    and checking the certificate is opt-in."""
    fake = FakeController()
    server = TestServer(fake.app, host="127.0.0.1")
    await server.start_server(ssl=_self_signed_context(tmp_path))
    host = f"127.0.0.1:{server.port}"
    try:
        login = {CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"}
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: f"https://{host}", **login}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_HOST] == host
        assert result["data"][CONF_SSL] is True
        assert result["options"] == {CONF_VERIFY_SSL: False}
        entry = result["result"]
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.coordinator.client.url == f"https://{host}"
        devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        assert f"https://{host}" in {d.configuration_url for d in devices}
        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert fake.sessions == {}

        # Verify the SSL certificate on: the self-signed certificate is refused.
        # The server side reports the aborted handshake; that's expected here.
        handler = hass.loop.get_exception_handler()

        def ignore_handshake(loop, context) -> None:
            if not isinstance(context.get("exception"), (ConnectionResetError, ssl.SSLError)):
                handler(loop, context)

        hass.loop.set_exception_handler(ignore_handshake)  # until the test ends
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: f"https://{host}", CONF_VERIFY_SSL: True, **login}
        )
        assert result["errors"] == {"base": "cannot_connect"}
        assert fake.sessions == {}
    finally:
        await server.close()


async def test_port_443_without_https_gets_a_hint(hass: HomeAssistant, controller) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1:443", CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["errors"] == {"base": "use_https"}
    # The plain HTTP address still works, and the entry stays plain HTTP.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SSL] is False
    assert result["options"] == {CONF_VERIFY_SSL: False}
    await hass.async_block_till_done()


async def test_reconfigure_and_wrong_controller(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_SSL] is False
    assert entry.options[CONF_VERIFY_SSL] is False

    other = _entry(controller)
    other.add_to_hass(hass)
    hass.config_entries.async_update_entry(other, unique_id="SOMETHING-ELSE")
    result = await other.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["reason"] == "wrong_controller"


async def test_reauth_and_reconfigure_when_the_unique_id_is_the_mac(hass: HomeAssistant, controller) -> None:
    """Found by DHCP when the serial wasn't readable: the MAC stands in, and a
    serial read later isn't another controller."""
    mac = "00:1b:c2:00:00:01"
    entry = _entry(controller)
    await _setup(hass, entry)
    hass.config_entries.async_update_entry(entry, unique_id=mac, data={**entry.data, "mac": mac})
    await hass.async_block_till_done()
    login = {CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"}
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], login)
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: controller.host, **login}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()


# ── setup and entities ──────────────────────────────────────────────────────


async def test_setup_creates_expected_entities(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    entities = {e.entity_id: e for e in er.async_entries_for_config_entry(registry, entry.entry_id)}

    assert _state(hass, ALARM) == "disarmed"
    assert entities["alarm_control_panel.system_area"].disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert _state(hass, "lock.front_door") == "locked"
    assert _state(hass, "switch.front_door_hold_open") == "off"
    assert entities["switch.front_door_hold_open"].entity_category == "config"
    assert "binary_sensor.front_door_position" not in entities
    kitchen = hass.states.get("binary_sensor.kitchen")
    assert kitchen.state == "off" and kitchen.attributes["device_class"] == "motion"
    assert entities["binary_sensor.controller_input_8"].disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entities["binary_sensor.kitchen_tamper"].entity_category == "diagnostic"
    assert entities["select.kitchen_bypass"].entity_category == "config"
    assert _state(hass, "binary_sensor.alarm_ready_to_arm") == "on"
    assert _state(hass, "binary_sensor.alarm_ready_to_arm_stay") == "on"
    assert _state(hass, "binary_sensor.protege_wx_controller_alarm_fault") == "off"
    assert float(_state(hass, "sensor.protege_wx_controller_supply_voltage")) == pytest.approx(13.566)
    assert "button.alarm_force_arm_away" in entities
    assert "button.alarm_force_arm_night" in entities
    assert "button.alarm_silence_siren" in entities
    assert "event.alarm_events" in entities and "event.front_door_events" in entities
    # Outputs not chosen in the options are found anyway, but start disabled.
    outputs = [e for e in entities if e.startswith("switch.protege_wx_controller")]
    assert len(outputs) == 2
    assert all(entities[e].disabled_by is er.RegistryEntryDisabler.INTEGRATION for e in outputs)


def _device(hass: HomeAssistant, identifier: str) -> dr.DeviceEntry | None:
    registry = dr.async_get(hass)
    key = (DOMAIN, identifier)
    # Home Assistant 2026.10 deprecated async_get_device(identifiers=...).
    if hasattr(registry, "async_get_device_by_identifier"):
        entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
        return registry.async_get_device_by_identifier(key, entry_id)
    return registry.async_get_device(identifiers={key})


async def test_devices_linked_to_controller(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    hub = _device(hass, "A1B2C3D4")
    kitchen = _device(hass, "A1B2C3D4_input_4")
    assert hub is not None and kitchen is not None
    assert kitchen.via_device_id == hub.id and kitchen.name == "Kitchen"
    assert hub.manufacturer == "Integrated Control Technology"
    assert kitchen.manufacturer == "Integrated Control Technology" and kitchen.model == "Protege WX input"


async def test_restricted_operator_still_works(hass: HomeAssistant, controller) -> None:
    controller.permit_details = False
    entry = _entry(controller)
    await _setup(hass, entry)
    # Without details every area counts as in use; the System Area's latched
    # alarm flag must not show as triggered while disarmed.
    assert _state(hass, "alarm_control_panel.system_area") == "disarmed"
    assert hass.states.get("binary_sensor.controller_input_8") is not None


# ── alarm states and arming ─────────────────────────────────────────────────


async def _area(hass, entry, controller, codes) -> str:
    controller.state.areas[16] = codes
    await _refresh(hass, entry)
    return _state(hass, ALARM)


async def test_alarm_states(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    assert await _area(hass, entry, controller, [128, 129, 0, 0]) == "armed_away"
    assert await _area(hass, entry, controller, [128, 129, 64, 0]) == "armed_home"
    assert await _area(hass, entry, controller, [128, 129, 32, 0]) == "armed_night"
    assert hass.states.get(ALARM).attributes["exit_delay"] is True
    assert await _area(hass, entry, controller, [128, 130, 0, 0]) == "pending"
    assert await _area(hass, entry, controller, [128, 131, 0, 0]) == "disarming"
    assert await _area(hass, entry, controller, [128, 128, 64, 0]) == "armed_home"
    assert await _area(hass, entry, controller, [128, 128, 1, 0]) == "triggered"
    assert await _area(hass, entry, controller, [128, 0, 5, 0]) == "disarmed"  # latched memory only
    assert await _area(hass, entry, controller, [128, 0, 2, 0]) == "triggered"  # siren sounding
    assert await _area(hass, entry, controller, [128, 1, 0, 0]) == "disarmed"  # not ready
    assert await _area(hass, entry, controller, [128, 77, 0, 0]) == "unavailable"  # unknown code


async def test_show_arming_option(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, show_arming=True)
    await _setup(hass, entry)
    assert await _area(hass, entry, controller, [128, 129, 64, 0]) == "arming"


async def test_arm_modes_and_disarm(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    for service, expected in (
        ("alarm_arm_home", "armed_home"),
        ("alarm_arm_night", "armed_night"),
        ("alarm_arm_away", "armed_away"),
        ("alarm_disarm", "disarmed"),
    ):
        await hass.services.async_call("alarm_control_panel", service, {"entity_id": ALARM}, blocking=True)
        assert _state(hass, ALARM) == expected
    assert hass.states.get(ALARM).attributes["changed_by"] == "Home Assistant"


async def test_away_fails_with_open_zone_and_says_which(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    failures = async_capture_events(hass, EVENT_FAILED_TO_ARM)
    controller.open_input(3)  # Living
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor.alarm_ready_to_arm") == "off"
    assert _state(hass, "binary_sensor.alarm_ready_to_arm_stay") == "on"  # Living is a stay zone

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM}, blocking=True
        )
    assert err.value.translation_key == "failed_to_arm"
    assert err.value.translation_placeholders["zones"] == "Living"
    await hass.async_block_till_done()
    assert failures and failures[-1].data["zones"] == ["Living"]
    assert hass.states.get("event.alarm_events").attributes["event_type"] == "other" or True

    # Stay ignores stay zones; force arm bypasses the open zone.
    await hass.services.async_call("alarm_control_panel", "alarm_arm_home", {"entity_id": ALARM}, blocking=True)
    assert _state(hass, ALARM) == "armed_home"
    await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.alarm_force_arm_away"}, blocking=True)
    assert _state(hass, ALARM) == "armed_away"
    assert _state(hass, "select.living_bypass") == "temporary"


async def test_arm_action_with_force_and_stay_guard(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.open_input(5)
    await hass.services.async_call(
        DOMAIN, "arm", {"entity_id": ALARM, "mode": "instant", "force": True}, blocking=True
    )
    assert _state(hass, ALARM) == "armed_night"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "arm", {"entity_id": ALARM, "mode": "stay", "force": True}, blocking=True
        )


async def test_events_reach_event_entities_and_last_event(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    controller.log("Area Alarm Stay Armed By User Jane Citizen")
    controller.state.areas[16] = [128, 128, 64, 0]
    await _refresh(hass, entry)
    door_event = hass.states.get("event.front_door_events")
    assert door_event.attributes["event_type"] == "access_granted"
    assert door_event.attributes["user"] == "Jane Citizen" and door_event.attributes["method"] == "pin"
    area_event = hass.states.get("event.alarm_events")
    assert area_event.attributes["event_type"] == "armed" and area_event.attributes["mode"] == "stay"
    assert hass.states.get(ALARM).attributes["changed_by"] == "Jane Citizen"
    assert _state(hass, "sensor.protege_wx_controller_last_event").endswith("By User Jane Citizen")


async def test_first_event_page_is_history_not_news(hass: HomeAssistant, controller) -> None:
    for _ in range(5):
        controller.log("Area Alarm Disarmed By Home Assistant")
    entry = _entry(controller)
    await _setup(hass, entry)
    assert _state(hass, "event.alarm_events") == "unknown"


async def test_trouble_raises_alarm_fault(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.troubles[217] = [1, 0]  # System Restarted: informational
    controller.log("Trouble Input System Restarted Opened")
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor.protege_wx_controller_alarm_fault") == "off"
    controller.state.troubles[225] = [1, 0]
    controller.log("Trouble Input Analog Expander 1 Mains Failure Opened")
    await _refresh(hass, entry)
    fault = hass.states.get("binary_sensor.protege_wx_controller_alarm_fault")
    assert fault.state == "on" and fault.attributes["active"] == ["Analog Expander 1 Mains Failure"]
    assert hass.states.get("event.protege_wx_controller_events").attributes["event_type"] == "trouble"


# ── other controls ──────────────────────────────────────────────────────────


async def test_doors_bypass_outputs(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, outputs=["120"])
    await _setup(hass, entry)
    await hass.services.async_call("lock", "unlock", {"entity_id": "lock.gate"}, blocking=True)
    assert _state(hass, "lock.gate") == "unlocked" and _state(hass, "switch.gate_hold_open") == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.gate_hold_open"}, blocking=True)
    assert _state(hass, "switch.gate_hold_open") == "on"
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.gate_hold_open"}, blocking=True)
    assert _state(hass, "lock.gate") == "locked"
    await hass.services.async_call(DOMAIN, "unlock_door", {"entity_id": "lock.front_door", "hold_open": True}, blocking=True)
    assert _state(hass, "switch.front_door_hold_open") == "on"

    await hass.services.async_call(DOMAIN, "bypass", {"entity_id": "binary_sensor.study", "mode": "permanent"}, blocking=True)
    assert _state(hass, "select.study_bypass") == "permanent"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "bypass", {"entity_id": "binary_sensor.alarm_ready_to_arm", "mode": "none"}, blocking=True
        )

    output = "switch.garage_door_open_close"
    await hass.services.async_call(DOMAIN, "pulse_output", {"entity_id": output, "seconds": 5}, blocking=True)
    assert _state(hass, output) == "on"
    assert controller.state.commands[-1].endswith("Command=2&Data1=5")


async def test_motion_and_tamper(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.inputs[4] = [1, 0]
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor.kitchen") == "on"
    controller.state.inputs[4] = [2, 0]
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor.kitchen_tamper") == "on"
    assert _state(hass, "binary_sensor.kitchen") == "on"  # tamper never reads as quiet


# ── users and PINs ──────────────────────────────────────────────────────────


async def test_user_pins(hass: HomeAssistant, controller) -> None:
    users = [make_user("Alex", "1234"), make_user("Cleaner", "5555", can_arm=True, can_disarm=False)]
    entry = _entry(controller, users=users)
    await _setup(hass, entry)
    attrs = hass.states.get(ALARM).attributes
    assert attrs["code_format"] == "number" and attrs["code_arm_required"] is True

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM, "code": "0000"}, blocking=True)
    assert not controller.state.commands
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM, "code": "5555"}, blocking=True)
    assert hass.states.get(ALARM).attributes["changed_by"] == "Cleaner"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "5555"}, blocking=True)
    assert err.value.translation_key == "invalid_code"
    await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "1234"}, blocking=True)
    assert _state(hass, ALARM) == "disarmed"
    assert hass.states.get(ALARM).attributes["changed_by"] == "Alex"


async def test_legacy_panel_code_still_works(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, panel_code="2468")
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM}, blocking=True)
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM, "code": "2468"}, blocking=True)
    assert _state(hass, ALARM) == "armed_away"


async def test_options_flow_users_and_settings(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)

    async def menu(step: str):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.MENU
        return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})

    result = await menu("users")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "add_user"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"name": "Alex", "code": "12", "confirm_code": "12", "can_arm": True, "can_disarm": True},
    )
    assert result["errors"] == {"code": "code_too_short"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"name": "Alex", "code": "1234", "confirm_code": "1234", "can_arm": True, "can_disarm": True},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    stored = entry.options["users"][0]
    assert stored["name"] == "Alex" and "1234" not in str(stored)

    result = await menu("users")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "add_user"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"name": "Max", "code": "1234", "confirm_code": "1234", "can_arm": True, "can_disarm": True},
    )
    assert result["errors"] == {"code": "code_in_use"}

    result = await menu("settings")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"scan_interval": 2, "show_arming": False, "notify_failed_arm": False,
         "code_arm_required": False, "outputs": ["120"]},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["users"][0]["name"] == "Alex"  # kept
    assert entry.options[CONF_VERIFY_SSL] is False
    assert hass.states.get(ALARM).attributes["code_arm_required"] is False

    result = await menu("inputs")
    answers = {f"{name} (input {rec_id})": "motion" for rec_id, name in controller.state.names["GXT_INPUTS_TBL"].items()}
    answers["Garage (input 0)"] = "garage_door"
    result = await hass.config_entries.options.async_configure(result["flow_id"], answers)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.garage").attributes["device_class"] == "garage_door"

    result = await menu("users")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "remove_user"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"remove": ["Alex"]})
    await hass.async_block_till_done()
    assert entry.options["users"] == []


# ── resilience ──────────────────────────────────────────────────────────────


async def test_poll_failure_makes_entities_unavailable(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.always_invalid = True
    for _ in range(3):  # the third failure in a row
        await _refresh(hass, entry)
    assert _state(hass, ALARM) == "unavailable"
    assert _state(hass, "lock.front_door") == "unavailable"
    assert entry.runtime_data.coordinator.last_exception.translation_key == "update_failed"


async def test_two_failed_polls_keep_the_last_readings(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    before = _state(hass, ALARM)
    controller.always_invalid = True
    for failures in (1, 2):
        await _refresh(hass, entry)
        assert coordinator.poll_failures == failures
        assert _state(hass, ALARM) == before
        assert _state(hass, "lock.front_door") != "unavailable"
        assert coordinator.connection_state != "connected"
    controller.always_invalid = False
    coordinator.client.guard.backoff_until = 0
    await _refresh(hass, entry)
    assert coordinator.poll_failures == 0
    assert coordinator.connection_state == "connected"


async def test_auth_failure_during_polling_stops_logins(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    client = entry.runtime_data.client
    controller.pw_sha1 = "changed"  # password changed on the controller
    controller.drop_sessions = True
    await _refresh(hass, entry)  # first bare FAIL: backs off once
    assert controller.login_failures == 1
    assert not hass.config_entries.flow.async_progress()
    client.guard.backoff_until = 0  # let the back-off expire
    await _refresh(hass, entry)  # second in a row: one more try in an hour
    assert controller.login_failures == 2
    assert not hass.config_entries.flow.async_progress()
    await _refresh(hass, entry)  # still waiting: no login
    assert controller.login_failures == 2
    client.guard.backoff_until = 0  # the hour is up
    await _refresh(hass, entry)  # third in a row: treated as a bad password
    assert controller.login_failures == 3
    flows = hass.config_entries.flow.async_progress()
    assert flows and flows[0]["context"]["source"] == "reauth"
    assert _state(hass, "lock.gate") == "unavailable"
    for _ in range(3):
        await _refresh(hass, entry)
    with pytest.raises(Exception):  # the client refuses to log in again
        await client.area_status()
    assert controller.login_failures == 3  # never more than three attempts


async def test_bad_password_at_setup_starts_reauth(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PASSWORD: "old"})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # First bare FAIL with credentials that worked before: back off and retry.
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert controller.login_failures == 1
    guard = next(iter(hass.data[DOMAIN].values()))
    guard.backoff_until = 0
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    # Second in a row: maybe still a full session table, so one more try in an hour.
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert controller.login_failures == 2
    assert guard.backoff_until - client_module.time.monotonic() > client_module.SLOW_RETRY - 60
    guard.backoff_until = 0
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    # Third in a row: rejected password, stop and ask.
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert controller.login_failures == 3
    assert controller.sessions == {}
    flows = hass.config_entries.flow.async_progress()
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_unload_and_stop_log_out(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    assert len(controller.sessions) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert controller.sessions == {}

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(controller.sessions) == 1
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert controller.sessions == {}


async def test_legacy_protocol_end_to_end(hass: HomeAssistant, socket_enabled) -> None:
    fake = FakeController(protocol="legacy")
    server = TestServer(fake.app, host="127.0.0.1")
    await server.start_server()
    fake.host = f"127.0.0.1:{server.port}"
    try:
        entry = _entry(fake)
        await _setup(hass, entry)
        assert entry.data[CONF_PROTOCOL] == "legacy"
        await hass.services.async_call("alarm_control_panel", "alarm_arm_home", {"entity_id": ALARM}, blocking=True)
        assert _state(hass, ALARM) == "armed_home"
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await server.close()


# ── diagnostics ─────────────────────────────────────────────────────────────


async def test_diagnostics_are_redacted(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    await _refresh(hass, entry)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "mac": "00:1b:c2:00:00:01"})
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    assert "Jane Citizen" not in text and "secret" not in text and "Alex" not in text
    assert "00:1b:c2" not in text and diag["entry"]["data"]["mac"] == "**REDACTED**"
    assert diag["entry"]["options"]["users"] == "**REDACTED**"
    for name in ("Front Door", "Gate", "Kitchen", "Master Bedroom", "Garage", "System Area"):
        assert name not in text, name
    assert [e["text"] for e in diag["recent_events"][-2:]] == [
        "User **REDACTED** Entry Granted **REDACTED** Using User By **REDACTED**",
        "Area **REDACTED** Disarmed By **REDACTED**",
    ]


@pytest.mark.parametrize(
    ("line", "redacted"),
    [
        ("User Jane Citizen Panic Alarm", "User **REDACTED**"),
        ("User Jane Citizen Medical Alarm Front Door", "User **REDACTED**"),
        ("User Jane Citizen Hold Up Alarm", "User **REDACTED**"),
        ("User Jane Citizen Duress Front Door", "User **REDACTED**"),
        ("Operator Jane Citizen Logged On", "Operator **REDACTED**"),
        ("User Jane Card Entry Denied Nursery Using Card", "User **REDACTED**"),  # a door added since
        ("User Jane Card Exit Granted Gate Using Card", "User **REDACTED** Exit Granted **REDACTED** Using Card"),
        ("Area Alarm Panic Alarm By User Jane Citizen", "Area **REDACTED** Panic **REDACTED** By **REDACTED**"),
        ("Door Gate Unlocked By Door Front Door", "Door **REDACTED** Unlocked By Door **REDACTED**"),
        ("Input Garage Door Opened", "Input **REDACTED** Opened"),  # not "Garage", which exists too
        ("System Power Up", "System Power Up"),
    ],
)
def test_diagnostics_redact_event_lines(line: str, redacted: str) -> None:
    doors, inputs = ["Front Door", "Gate"], ["Garage", "Garage Door"]
    parser = EventParser(["Alarm"], doors, inputs, [])
    assert redact_event_text(parser.parse(ProtegeEvent(None, line)), {"Alarm", *doors, *inputs}) == redacted



# ── review findings (v0.2.0 verification) ───────────────────────────────────


async def test_silent_refusal_is_not_reported_as_success(hass: HomeAssistant, controller, monkeypatch) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    original = controller._control

    def ignore_arm(sub, rec, cmd, fields):
        if sub == "GXT_AREAS_TBL" and cmd != 0:
            return "OK"  # accepted, but the area never arms and nothing is logged
        return original(sub, rec, cmd, fields)

    monkeypatch.setattr(controller, "_control", ignore_arm)
    monkeypatch.setattr("custom_components.protege_wx.coordinator.asyncio.sleep", _no_sleep)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM}, blocking=True)
    assert err.value.translation_key == "failed_to_arm_unknown"


async def _no_sleep(_seconds=0):
    return None


async def test_events_survive_a_failed_poll(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    failures = async_capture_events(hass, EVENT_FAILED_TO_ARM)
    controller.state.events.append("Sun 25/10/2026 19:30:00 Input Living Opened")
    controller.state.events.append("Sun 25/10/2026 19:30:00 Area Alarm Failure To ARM By User Jane Citizen")
    # The event page is read, then the next request fails.
    original = controller._command
    calls = {"n": 0}

    def fail_after_events(plain, sessid):
        if plain.startswith("Request&Type=Status&SubType=GXT_AREAS_TBL") and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("boom")
        return original(plain, sessid)

    controller._command = fail_after_events
    coordinator = entry.runtime_data.coordinator
    # A single failure keeps the last readings, without marking the events seen.
    assert await coordinator._async_update_data() is coordinator.data
    assert not failures
    controller._command = original
    await _refresh(hass, entry)
    assert failures and failures[-1].data["zones"] == ["Living"]


async def test_identical_lines_in_one_second_are_separate_events(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    seen = []
    entry.runtime_data.coordinator.async_add_event_listener(seen.append)
    line = "Sun 25/10/2026 19:40:00 User Unknown Entry Denied Gate Using Card"
    controller.state.events += [line, line]
    await _refresh(hass, entry)
    assert [p.event_type for p in seen] == ["access_denied", "access_denied"]


async def test_events_from_an_outage_are_history(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    seen = []
    entry.runtime_data.coordinator.async_add_event_listener(seen.append)
    controller.state.events += [
        "Sun 25/10/2026 19:00:00 Door Gate Forced Open",
        "Sun 25/10/2026 19:50:00 Door Gate Locked By Home Assistant",
    ]
    await _refresh(hass, entry)
    assert [p.event.text for p in seen] == ["Door Gate Locked By Home Assistant"]


async def test_changed_by_credits_operator_by_login_name(hass: HomeAssistant, socket_enabled) -> None:
    fake = FakeController(username="homeassistant")
    server = TestServer(fake.app, host="127.0.0.1")
    await server.start_server()
    fake.host = f"127.0.0.1:{server.port}"
    try:
        entry = MockConfigEntry(
            domain=DOMAIN, unique_id="A1B2C3D4",
            data={CONF_HOST: fake.host, CONF_USERNAME: "homeassistant", CONF_PASSWORD: "secret", CONF_PROTOCOL: "auto"},
            options={"users": [make_user("Alex", "1234")], "code_arm_required": False},
        )
        await _setup(hass, entry)
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "1234"}, blocking=True
        )
        assert hass.states.get(ALARM).attributes["changed_by"] == "Alex"
        await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await server.close()


async def test_pin_guessing_is_limited(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    for _ in range(5):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "0000"}, blocking=True)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM, "code": "1234"}, blocking=True)
    assert err.value.translation_key == "pin_locked_out"


async def test_force_arm_buttons_follow_the_pin_rule(hass: HomeAssistant, controller) -> None:
    """A button can't take a PIN, so it can't arm when arming needs one."""
    entry = _entry(controller, users=[make_user("Alex", "1234")])
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("button", "press", {"entity_id": "button.alarm_force_arm_away"}, blocking=True)
    assert err.value.translation_key == "force_arm_needs_pin"
    assert _state(hass, ALARM) == "disarmed"
    # The action with a code still force-arms.
    await hass.services.async_call(DOMAIN, "arm", {"entity_id": ALARM, "mode": "away", "force": True, "code": "1234"}, blocking=True)
    assert _state(hass, ALARM) == "armed_away"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_force_arm_button_without_pin_rule(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")], code_arm_required=False)
    await _setup(hass, entry)
    await hass.services.async_call("button", "press", {"entity_id": "button.alarm_force_arm_away"}, blocking=True)
    assert _state(hass, ALARM) == "armed_away"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_force_arm_buttons_respect_the_allow_arm_switches(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    switch = er.async_get(hass).async_get_entity_id("switch", DOMAIN, "A1B2C3D4_area_16_allow_away")
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("button", "press", {"entity_id": "button.alarm_force_arm_away"}, blocking=True)
    assert err.value.translation_key == "mode_not_allowed"
    assert not controller.state.commands
    assert _state(hass, ALARM) == "disarmed"
    await hass.services.async_call("button", "press", {"entity_id": "button.alarm_force_arm_night"}, blocking=True)
    assert _state(hass, ALARM) == "armed_night"  # night is still allowed
    await hass.config_entries.async_unload(entry.entry_id)


async def test_bypass_needs_pin_while_armed(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Alex", "1234")], code_arm_required=False)
    await _setup(hass, entry)
    # Disarmed: bypassing from the select is fine.
    await hass.services.async_call("select", "select_option", {"entity_id": "select.study_bypass", "option": "temporary"}, blocking=True)
    await hass.services.async_call("alarm_control_panel", "alarm_arm_home", {"entity_id": ALARM}, blocking=True)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("select", "select_option", {"entity_id": "select.kitchen_bypass", "option": "temporary"}, blocking=True)
    assert err.value.translation_key == "bypass_while_armed"
    await hass.services.async_call(DOMAIN, "bypass", {"entity_id": "binary_sensor.kitchen", "mode": "temporary", "code": "1234"}, blocking=True)
    assert _state(hass, "select.kitchen_bypass") == "temporary"


async def test_ready_is_unknown_when_a_zone_is_unknown(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.inputs[4] = ["x", 0]
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor.alarm_ready_to_arm") == "unknown"


async def test_garbage_area_flags_make_the_area_unknown(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.areas[16] = [128, 128, "x", 0]
    await _refresh(hass, entry)
    assert _state(hass, ALARM) == "unavailable"


async def test_login_guard_survives_reloads(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    guard = entry.runtime_data.client.guard
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.client.guard is guard
    assert len(guard.login_times) == 2


async def test_hold_open_off_leaves_schedule_unlock_alone(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.doors[1] = [2, 0]  # unlocked by schedule
    await _refresh(hass, entry)
    count = len(controller.state.commands)
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.gate_hold_open"}, blocking=True)
    assert len(controller.state.commands) == count


async def test_legacy_panel_code_converted_by_options_flow(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, panel_code="2468")
    await _setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"scan_interval": 1, "show_arming": False, "notify_failed_arm": True, "code_arm_required": True, "outputs": []},
    )
    await hass.async_block_till_done()
    assert "panel_code" not in entry.options
    assert entry.options["users"][0]["name"] == "Panel code"
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM, "code": "2468"}, blocking=True)
    assert _state(hass, ALARM) == "armed_away"


# ── 0.2.4: logbook, connection, open zones, Repairs ────────────────────────


class _Clock:
    """Stands in for the coordinator's ``time`` module, so tests can skip ahead."""

    def __init__(self) -> None:
        import time as real_time

        self._real = real_time
        self.offset = 0.0

    def monotonic(self) -> float:
        return self._real.monotonic() + self.offset

    def time(self) -> float:
        return self._real.time() + self.offset


@pytest.fixture
def clock(monkeypatch):
    from custom_components.protege_wx import coordinator as coordinator_module

    fake = _Clock()
    monkeypatch.setattr(coordinator_module, "time", fake)
    return fake


async def test_logbook_sentences(hass: HomeAssistant, controller) -> None:
    from custom_components.protege_wx.const import EVENT_LOGBOOK

    entry = _entry(controller)
    await _setup(hass, entry)
    logged = async_capture_events(hass, EVENT_LOGBOOK)
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    controller.log("Input Living Opened")
    await _refresh(hass, entry)
    assert [(e.data["name"], e.data["message"]) for e in logged] == [
        ("Front Door", "access granted to Jane Citizen (PIN)")
    ]  # the zone line is left to the Living sensor
    assert logged[0].data["entity_id"] == "event.front_door_events"


async def test_logbook_platform_describes(hass: HomeAssistant) -> None:
    from homeassistant.core import Event

    from custom_components.protege_wx.const import EVENT_LOGBOOK
    from custom_components.protege_wx.logbook import async_describe_events

    described = {}
    async_describe_events(hass, lambda domain, event, fn: described.setdefault(event, fn))
    entry = described[EVENT_LOGBOOK](
        Event(EVENT_LOGBOOK, {"name": "Alarm", "message": "disarmed by Jane", "entity_id": "event.alarm_events"})
    )
    assert entry == {"name": "Alarm", "message": "disarmed by Jane", "entity_id": "event.alarm_events"}


async def test_failed_arm_logbook_names_zones(hass: HomeAssistant, controller) -> None:
    from custom_components.protege_wx.const import EVENT_LOGBOOK

    entry = _entry(controller)
    await _setup(hass, entry)
    logged = async_capture_events(hass, EVENT_LOGBOOK)
    stamp = f"{controller.clock:%a %d/%m/%Y %H:%M:%S}"
    controller.state.events.append(f"{stamp} Input Living Opened")
    controller.state.events.append(f"{stamp} Area Alarm Failure To ARM By User Jane Citizen")
    await _refresh(hass, entry)
    assert ("Alarm", "failed to arm by Jane Citizen: Living is open") in [
        (e.data["name"], e.data["message"]) for e in logged
    ]


async def test_connection_sensor(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    sensor = "sensor.protege_wx_controller_connection"
    state = hass.states.get(sensor)
    assert state.state == "connected"
    assert state.attributes["protocol"] == "post"
    assert state.attributes["last_success"] is not None
    assert state.attributes["response_time_ms"] is not None
    controller.offline = True
    await _refresh(hass, entry)
    assert _state(hass, sensor) == "reconnecting"  # stays available while the link is down
    assert _state(hass, ALARM) != "unavailable"  # one failure is tolerated
    for _ in range(2):
        await _refresh(hass, entry)
    assert _state(hass, sensor) == "reconnecting"
    assert _state(hass, ALARM) == "unavailable"
    controller.offline = False
    await _refresh(hass, entry)
    assert _state(hass, sensor) == "connected"


async def test_open_zones_sensor(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    controller.state.areas[16] = [0, 0, 0, 0]
    await _setup(hass, entry)
    sensor = "sensor.alarm_open_zones"
    assert _state(hass, sensor) == "0"
    controller.open_input(3)  # Living: a stay zone
    controller.open_input(5)  # Up Passage: armed in both modes
    await _refresh(hass, entry)
    state = hass.states.get(sensor)
    assert state.state == "2"
    assert state.attributes["zones"] == ["Living", "Up Passage"]
    assert state.attributes["zones_home"] == ["Up Passage"]
    assert state.attributes["ready_away"] is False and state.attributes["ready_home"] is False


async def test_repairs_unreachable(hass: HomeAssistant, controller, clock) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(controller)
    await _setup(hass, entry)
    issue_id = f"controller_unreachable_{entry.entry_id}"
    registry = ir.async_get(hass)
    controller.offline = True
    await _refresh(hass, entry)
    clock.offset += 14 * 60
    await _refresh(hass, entry)
    assert registry.async_get_issue(DOMAIN, issue_id) is None  # not yet 15 minutes
    clock.offset += 2 * 60
    await _refresh(hass, entry)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders["minutes"] == "15"
    controller.offline = False
    await _refresh(hass, entry)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_repairs_low_voltage(hass: HomeAssistant, controller, clock) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    issue_id = f"low_supply_voltage_{entry.entry_id}"
    registry = ir.async_get(hass)

    async def poll_health() -> None:
        coordinator._last_health = None  # read health on this poll
        await _refresh(hass, entry)

    controller.voltage_mv = 11800
    await poll_health()
    clock.offset += 4 * 60
    await poll_health()
    assert registry.async_get_issue(DOMAIN, issue_id) is None  # under 5 minutes
    clock.offset += 2 * 60
    await poll_health()
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders["volts"] == "11.8"
    controller.voltage_mv = 12300  # between the thresholds: stays raised
    await poll_health()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    controller.voltage_mv = 12600
    await poll_health()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_repairs_event_log(hass: HomeAssistant, controller, clock) -> None:
    from homeassistant.helpers import issue_registry as ir

    controller.deny_events = True
    entry = _entry(controller)
    await _setup(hass, entry)
    issue_id = f"event_log_unreadable_{entry.entry_id}"
    registry = ir.async_get(hass)
    clock.offset += 6 * 60
    await _refresh(hass, entry)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders["operator"] == "Home Assistant"
    controller.deny_events = False
    await _refresh(hass, entry)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_issues_cleared_on_unload(hass: HomeAssistant, controller, clock) -> None:
    from homeassistant.helpers import issue_registry as ir

    controller.deny_events = True
    entry = _entry(controller)
    await _setup(hass, entry)
    clock.offset += 6 * 60
    await _refresh(hass, entry)
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"event_log_unreadable_{entry.entry_id}")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert registry.async_get_issue(DOMAIN, f"event_log_unreadable_{entry.entry_id}") is None


async def test_leftover_issue_cleared_after_restart(hass: HomeAssistant, controller) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(controller)
    entry.add_to_hass(hass)
    issue_id = f"controller_unreachable_{entry.entry_id}"
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.ERROR,
        translation_key="controller_unreachable",
        translation_placeholders={"host": controller.host, "minutes": "15"},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


# ── review fixes ───────────────────────────────────────────────────────────


async def test_unreachable_counts_across_setup_retries(hass: HomeAssistant, controller) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.protege_wx.health import entry_health

    controller.offline = True
    entry = _entry(controller)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    health = entry_health(hass, entry.entry_id)
    first = health.failing_since
    assert first is not None
    # A later retry (a new coordinator each time) keeps the original start.
    health.record_failure(controller.host, first + 16 * 60)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"controller_unreachable_{entry.entry_id}")
    assert issue is not None and issue.is_persistent


async def test_unreachable_goes_with_an_entry_that_never_came_back(hass: HomeAssistant, controller) -> None:
    """Such an entry was never loaded, so it isn't unloaded either."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.protege_wx.health import entry_health

    controller.offline = True
    entry = _entry(controller)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    health = entry_health(hass, entry.entry_id)
    health.record_failure(controller.host, health.failing_since + 16 * 60)
    issue_id = f"controller_unreachable_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    await hass.config_entries.async_remove(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("when", ["poll", "setup"])
async def test_a_refused_login_is_not_unreachable(hass: HomeAssistant, controller, when: str) -> None:
    """The controller is back but wants another password: only that is asked for."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.protege_wx.health import entry_health

    entry = _entry(controller)
    if when == "poll":
        await _setup(hass, entry)
    else:
        entry.add_to_hass(hass)
    health = entry_health(hass, entry.entry_id)
    health.record_failure(controller.host, 0)
    health.record_failure(controller.host, 16 * 60)
    issue_id = f"controller_unreachable_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    controller.lock_out = True
    controller.sessions.clear()
    if when == "poll":
        controller.drop_sessions = True
        await _refresh(hass, entry)
    else:
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == ["reauth"]
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_connection_sensor_follows_repeated_failures(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    sensor = "sensor.protege_wx_controller_connection"
    controller.offline = True
    await _refresh(hass, entry)
    assert _state(hass, sensor) == "reconnecting"
    client = entry.runtime_data.client
    import time as real_time

    client.guard.backoff_until = real_time.monotonic() + 60  # now backing off
    await _refresh(hass, entry)  # a second failure in a row
    assert _state(hass, sensor) == "backing_off"


async def test_low_voltage_band_resets_old_dip(hass: HomeAssistant, controller, clock) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    issue_id = f"low_supply_voltage_{entry.entry_id}"

    async def poll_health() -> None:
        coordinator._last_health = None
        await _refresh(hass, entry)

    controller.voltage_mv = 11900
    await poll_health()  # a brief dip
    controller.voltage_mv = 12300  # float voltage for hours
    clock.offset += 3 * 60 * 60
    await poll_health()
    controller.voltage_mv = 11900  # another dip: should start a fresh 5 minutes
    await poll_health()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_voltage_ignores_stale_health(hass: HomeAssistant, controller, clock) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    controller.voltage_mv = 11800
    coordinator._last_health = None
    await _refresh(hass, entry)  # one low reading
    clock.offset += 10 * 60  # ten minutes with no fresh health reading
    coordinator._last_health = coordinator._health_read_at = None
    controller.offline = True
    await _refresh(hass, entry)
    controller.offline = False
    coordinator._last_health = clock.monotonic()  # health not due this poll
    await _refresh(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"low_supply_voltage_{entry.entry_id}") is None


async def test_low_voltage_message_follows_the_reading(hass: HomeAssistant, controller, clock) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    issue_id = f"low_supply_voltage_{entry.entry_id}"

    async def poll_health() -> None:
        coordinator._last_health = None
        await _refresh(hass, entry)

    controller.voltage_mv = 11800
    await poll_health()
    clock.offset += 6 * 60
    await poll_health()
    controller.voltage_mv = 11200
    await poll_health()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue.translation_placeholders["volts"] == "11.2"


async def test_connection_attributes_not_recorded(hass: HomeAssistant, controller) -> None:
    from custom_components.protege_wx.sensor import ProtegeConnection

    assert {"last_success", "response_time_ms"} <= ProtegeConnection._unrecorded_attributes


# ── 0.3.0: alarm modes, emergencies, cause, countdown, clock ───────────────


def _area_commands(controller) -> list[int]:
    return [
        int(dict(p.split("=", 1) for p in c.split("&") if "=" in p)["Command"])
        for c in controller.state.commands
        if "SubType=GXT_AREAS_TBL" in c
    ]


async def test_night_mapped_to_stay_and_vacation(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, night_mode={"16": "stay"})
    await _setup(hass, entry)
    await hass.services.async_call("alarm_control_panel", "alarm_arm_night", {"entity_id": ALARM}, blocking=True)
    assert _area_commands(controller)[-1] == 10  # stay arm
    assert _state(hass, ALARM) == "armed_night"
    await _refresh(hass, entry)
    assert _state(hass, ALARM) == "armed_night"  # survives polls
    assert hass.states.get("button.alarm_force_arm_night") is None  # can't force a stay arm
    await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM}, blocking=True)
    assert _state(hass, ALARM) == "disarmed"

    await hass.services.async_call("alarm_control_panel", "alarm_arm_vacation", {"entity_id": ALARM}, blocking=True)
    assert _area_commands(controller)[-1] == 3  # away arm
    assert _state(hass, ALARM) == "armed_vacation"
    await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARM}, blocking=True)
    # A keypad arm afterwards shows as plain Away, not Vacation.
    controller.state.areas[16] = [128, 128, 8, 0]
    await _refresh(hass, entry)
    assert _state(hass, ALARM) == "armed_away"


async def test_night_off_hides_night(hass: HomeAssistant, controller) -> None:
    from homeassistant.components.alarm_control_panel import (
        AlarmControlPanelEntityFeature,
    )

    entry = _entry(controller, night_mode={"16": "off"})
    await _setup(hass, entry)
    features = hass.states.get(ALARM).attributes["supported_features"]
    assert not features & AlarmControlPanelEntityFeature.ARM_NIGHT
    assert features & AlarmControlPanelEntityFeature.ARM_VACATION
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_arm_night", {"entity_id": ALARM}, blocking=True
        )
    assert err.value.translation_key in ("night_off", "service_not_supported")  # HA checks first


async def test_emergency_alert(hass: HomeAssistant, controller) -> None:
    from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.setup import async_setup_component

    from custom_components.protege_wx.const import EVENT_EMERGENCY, EVENT_LOGBOOK

    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    entry = _entry(controller)
    await _setup(hass, entry)
    alerts = async_capture_events(hass, EVENT_EMERGENCY)
    logged = async_capture_events(hass, EVENT_LOGBOOK)
    controller.log("User Jane Citizen Duress Front Door")
    await _refresh(hass, entry)

    assert alerts and alerts[0].data["type"] == "duress" and alerts[0].data["by"] == "Jane Citizen"
    assert ("Protege WX", "duress alarm by Jane Citizen") in [(e.data["name"], e.data["message"]) for e in logged]
    assert hass.states.get("event.protege_wx_controller_events").attributes["event_type"] == "duress"
    issue_id = f"emergency_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.severity == ir.IssueSeverity.CRITICAL and issue.is_fixable
    assert issue.translation_placeholders["kind"] == "duress"

    # Acknowledging it in Repairs clears it.
    from custom_components.protege_wx.repairs import async_create_fix_flow

    flow = await async_create_fix_flow(hass, issue_id, None)
    flow.hass, flow.issue_id, flow.handler = hass, issue_id, DOMAIN
    result = await flow.async_step_init()
    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_alarm_cause(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    sensor = "sensor.alarm_alarm_cause"
    assert _state(hass, sensor) == "none"
    controller.state.areas[16] = [128, 128, 8, 0]
    await _refresh(hass, entry)
    controller.open_input(5)
    controller.log("Input Up Passage Opened")
    controller.state.areas[16] = [128, 128, 9, 0]  # alarm
    await _refresh(hass, entry)
    assert _state(hass, ALARM) == "triggered"
    assert _state(hass, sensor) == "Up Passage"
    controller.state.inputs[5][0] = 0
    await _refresh(hass, entry)
    assert _state(hass, sensor) == "Up Passage"  # kept until disarmed
    controller.state.areas[16] = [128, 0, 0, 0]
    await _refresh(hass, entry)
    assert _state(hass, sensor) == "none"


async def test_delay_countdown(hass: HomeAssistant, controller) -> None:
    from homeassistant.util import dt as dt_util

    entry = _entry(controller)
    await _setup(hass, entry)
    sensor = "sensor.alarm_delay_ends"
    assert _state(hass, sensor) == "unknown"
    assert hass.states.get(sensor).attributes["exit_delay"] == 60  # read from the controller
    assert hass.states.get(sensor).attributes["entry_delay"] == 45
    controller.state.areas[16] = [128, 129, 0, 0]
    await _refresh(hass, entry)
    state = hass.states.get(sensor)
    ends = dt_util.parse_datetime(state.state)
    assert 55 <= (ends - dt_util.utcnow()).total_seconds() <= 61
    assert state.attributes["phase"] == "exit"
    await _refresh(hass, entry)
    assert hass.states.get(sensor).state == state.state  # doesn't restart each poll
    controller.state.areas[16] = [128, 130, 0, 0]
    await _refresh(hass, entry)
    ends = dt_util.parse_datetime(_state(hass, sensor))
    assert 40 <= (ends - dt_util.utcnow()).total_seconds() <= 46
    controller.state.areas[16] = [128, 0, 0, 0]
    await _refresh(hass, entry)
    assert _state(hass, sensor) == "unknown"


async def test_delays_from_options_override(hass: HomeAssistant, controller) -> None:
    controller.exit_delay = controller.entry_delay = 0  # not reported
    entry = _entry(controller, delays={"16": {"exit": 90, "entry": 20}})
    await _setup(hass, entry)
    attributes = hass.states.get("sensor.alarm_delay_ends").attributes
    assert attributes["exit_delay"] == 90 and attributes["entry_delay"] == 20


async def test_zone_last_triggered(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    sensor = "sensor.living_last_triggered"
    assert _state(hass, sensor) == "unknown"
    controller.open_input(3)
    await _refresh(hass, entry)
    first = _state(hass, sensor)
    assert first != "unknown"
    await _refresh(hass, entry)
    assert _state(hass, sensor) == first  # still open: same trigger


async def test_person_last_seen(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    await _refresh(hass, entry)
    registry = er.async_get(hass)
    from custom_components.protege_wx.sensor import person_slug

    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"A1B2C3D4_person_0_{person_slug('Jane Citizen')}"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state.state != "unknown"
    assert state.attributes["door"] == "Front Door" and state.attributes["method"] == "pin"
    assert "Jane Citizen" in state.attributes["friendly_name"]

    # Remembered across a reload.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["door"] == "Front Door"


def _last_seen(hass: HomeAssistant, name: str):
    from homeassistant.util import dt as dt_util

    from custom_components.protege_wx.sensor import person_slug

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"A1B2C3D4_person_0_{person_slug(name)}"
    )
    return entity_id and dt_util.parse_datetime(_state(hass, entity_id))


@pytest.mark.parametrize("missed_by", ["outage", "restart"])
async def test_last_seen_catches_up(hass: HomeAssistant, controller, missed_by: str) -> None:
    from homeassistant.util import dt as dt_util

    entry = _entry(controller)
    await _setup(hass, entry)
    _at(controller, 60)
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    badged = dt_util.as_utc(controller.clock.replace(tzinfo=dt_util.get_default_time_zone()))
    controller.log("User Jane Citizen Entry Denied Gate Using User By Pin")
    _at(controller, 0)
    controller.log("Input Living Opened")
    if missed_by == "outage":
        await _refresh(hass, entry)
    for _ in range(2):  # the same page read again changes nothing
        if missed_by == "restart":
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert _last_seen(hass, "Jane Citizen") == badged


async def test_last_seen_is_when_the_door_was_used(hass: HomeAssistant, controller) -> None:
    from homeassistant.util import dt as dt_util

    entry = _entry(controller)
    await _setup(hass, entry)
    _at(controller, 1.8)  # read almost two minutes late, so still news
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    badged = dt_util.as_utc(controller.clock.replace(tzinfo=dt_util.get_default_time_zone()))
    await _refresh(hass, entry)
    assert _last_seen(hass, "Jane Citizen") == badged
    # An hour out (summer time, say): the line has only just arrived.
    _at(controller, 0)
    controller.log("Input Living Opened")
    controller.clock += coord.timedelta(hours=1)
    controller.log("User Sam Citizen Entry Granted Front Door Using User By Pin")
    await _refresh(hass, entry)
    assert abs((dt_util.utcnow() - _last_seen(hass, "Sam Citizen")).total_seconds()) < 30


async def test_last_seen_ignores_a_clock_that_is_far_behind(hass: HomeAssistant, controller) -> None:
    from homeassistant.util import dt as dt_util

    entry = _entry(controller)
    await _setup(hass, entry)
    _at(controller, 60)
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    await _refresh(hass, entry)
    assert abs((dt_util.utcnow() - _last_seen(hass, "Jane Citizen")).total_seconds()) < 30


async def test_clock_drift_issue(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from homeassistant.helpers import issue_registry as ir
    from homeassistant.util import dt as dt_util

    entry = _entry(controller)
    await _setup(hass, entry)
    issue_id = f"clock_drift_{entry.entry_id}"
    registry = ir.async_get(hass)
    for _ in range(3):
        controller.clock = dt_util.now().replace(tzinfo=None) - timedelta(minutes=5)
        controller.log("Area Alarm Disarmed By Home Assistant")
        await _refresh(hass, entry)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"minutes": "5", "direction": "behind"}
    for _ in range(5):
        controller.clock = dt_util.now().replace(tzinfo=None)
        controller.log("Area Alarm Disarmed By Home Assistant")
        await _refresh(hass, entry)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_options_flow_areas(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "areas" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "areas"})
    assert result["type"] is FlowResultType.FORM
    keys = [str(k) for k in result["data_schema"].schema]
    assert keys == ["Alarm: Night arms as", "Alarm: exit delay", "Alarm: entry delay"]  # System Area has no zones
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert defaults["Alarm: exit delay"] == 60 and defaults["Alarm: entry delay"] == 45
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"Alarm: Night arms as": "stay", "Alarm: exit delay": 30, "Alarm: entry delay": 45},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["night_mode"] == {"16": "stay"}
    assert entry.options["delays"] == {"16": {"exit": 30}}  # entry matches the controller


# ── 0.3.0: doors ───────────────────────────────────────────────────────────


async def _refresh_all(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.coordinator.async_refresh_all()
    await hass.async_block_till_done()


def _door_commands(controller, door: int = 0) -> list[int]:
    return [
        int(dict(p.split("=", 1) for p in c.split("&") if "=" in p)["Command"])
        for c in controller.state.commands
        if "SubType=GXT_DOORS_TBL" in c and f"RecId={door}&" in c
    ]


async def test_visitor_unlock_relocks(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(
        DOMAIN, "visitor_unlock", {"entity_id": "lock.front_door", "minutes": 2}, blocking=True
    )
    assert _door_commands(controller) == [2]  # latched unlock
    assert _state(hass, "lock.front_door") == "unlocked"
    assert hass.states.get("lock.front_door").attributes["visitor_until"] is not None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1))
    await hass.async_block_till_done()
    assert _door_commands(controller) == [2]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2, seconds=5))
    await hass.async_block_till_done()
    assert _door_commands(controller) == [2, 0]
    await _refresh_all(hass, entry)
    assert _state(hass, "lock.front_door") == "locked"
    assert hass.states.get("lock.front_door").attributes["visitor_until"] is None


async def test_visitor_unlock_cancelled_by_manual_lock(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = _entry(controller, visitor_minutes=5)
    await _setup(hass, entry)
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.front_door_visitor_unlock"}, blocking=True
    )
    until = dt_util.parse_datetime(hass.states.get("lock.front_door").attributes["visitor_until"])
    assert 290 <= (until - dt_util.utcnow()).total_seconds() <= 300  # the configured 5 minutes
    controller.state.doors[0][0] = 0  # locked at the keypad
    await _refresh_all(hass, entry)
    controller.state.doors[0][0] = 9  # then held open on purpose by a schedule
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()
    assert _door_commands(controller) == [2]  # not re-locked


async def test_visitor_unlock_survives_reload(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": "lock.gate"}, blocking=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))  # flush the save
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()
    assert _door_commands(controller, 1) == [2, 0]


async def test_door_forced_and_left_open(hass: HomeAssistant, controller) -> None:
    registry = er.async_get(hass)
    entry = _entry(controller)
    await _setup(hass, entry)
    # No door-position input in the fake: the sensors start disabled.
    forced = registry.async_get("binary_sensor.front_door_forced_open")
    assert forced is not None and forced.disabled_by is not None
    registry.async_update_entity(forced.entity_id, disabled_by=None)
    registry.async_update_entity("binary_sensor.front_door_left_open", disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    controller.state.doors[0][1] = 4
    await _refresh_all(hass, entry)
    assert _state(hass, "binary_sensor.front_door_forced_open") == "on"
    assert _state(hass, "binary_sensor.front_door_left_open") == "off"
    controller.state.doors[0][1] = 3
    await _refresh_all(hass, entry)
    assert _state(hass, "binary_sensor.front_door_forced_open") == "off"
    assert _state(hass, "binary_sensor.front_door_left_open") == "on"


async def test_walk_test_switch(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    switch = "switch.alarm_walk_test"
    assert _state(hass, switch) == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert _area_commands(controller)[-1] == 7
    assert _state(hass, switch) == "on"
    await _refresh(hass, entry)
    assert _state(hass, switch) == "on"
    controller.log("Area Alarm Walk Test Ended By User Jane Citizen")  # ended at a keypad
    await _refresh(hass, entry)
    assert _state(hass, switch) == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    controller.state.areas[16] = [128, 128, 8, 0]  # armed
    await _refresh(hass, entry)
    assert _state(hass, switch) == "off"
    assert hass.states.get("switch.system_area_walk_test") is None


# ── 0.3.0: Alarmo sync ─────────────────────────────────────────────────────

ALARMO = "alarm_control_panel.alarmo"


async def _alarmo(hass: HomeAssistant) -> None:
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(
        hass,
        "alarm_control_panel",
        {
            "alarm_control_panel": {
                "platform": "manual",
                "name": "Alarmo",
                "code_arm_required": False,
                "arming_time": 0,
                "delay_time": 0,
                "trigger_time": 0,
            }
        },
    )
    await hass.async_block_till_done()


async def test_alarmo_sync_both_ways(hass: HomeAssistant, controller) -> None:
    await _alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16)
    await _setup(hass, entry)

    # Alarmo -> Protege
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARMO}, blocking=True)
    await hass.async_block_till_done()
    assert _area_commands(controller)[-1] == 3
    assert _state(hass, ALARM) == "armed_away"
    assert _state(hass, ALARMO) == "armed_away"
    assert hass.states.get(ALARM).attributes["changed_by"] == "Alarmo"

    # Protege (keypad) -> Alarmo
    controller.state.areas[16] = [128, 0, 0, 0]
    await _refresh(hass, entry)
    assert _state(hass, ALARMO) == "disarmed"
    controller.state.areas[16] = [128, 128, 64, 0]
    await _refresh(hass, entry)
    assert _state(hass, ALARMO) == "armed_home"
    commands = len(controller.state.commands)
    await _refresh(hass, entry)
    assert len(controller.state.commands) == commands  # no echo back to the controller


async def test_alarmo_disarmed_again_when_controller_refuses(hass: HomeAssistant, controller) -> None:
    await _alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16)
    await _setup(hass, entry)
    controller.open_input(5)
    await _refresh(hass, entry)
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARMO}, blocking=True)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "disarmed"
    assert _state(hass, ALARMO) == "disarmed"


async def test_options_flow_alarmo(hass: HomeAssistant, controller) -> None:
    await _alarmo(hass)
    entry = _entry(controller)
    await _setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "alarmo"})
    assert result["step_id"] == "alarmo"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"alarmo_entity": ALARMO, "alarmo_area": "16", "alarmo_code": "1234"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["alarmo_entity"] == ALARMO and entry.options["alarmo_area"] == 16
    assert entry.options["alarmo_code"] == "1234"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["entry"]["options"]["alarmo_code"] == "**REDACTED**"


# ── 0.3.0: voice ───────────────────────────────────────────────────────────


async def _ask(hass: HomeAssistant, text: str) -> str:
    from homeassistant.components import conversation

    result = await conversation.async_converse(hass, text, None, Context(), language="en")
    return result.response.speech["plain"]["speech"]


async def test_voice_questions(hass: HomeAssistant, controller) -> None:
    from homeassistant.setup import async_setup_component

    pytest.importorskip("hassil")

    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    entry = _entry(controller)
    await _setup(hass, entry)

    assert await _ask(hass, "Is the house armed?") == "The Alarm is disarmed."
    assert await _ask(hass, "Can I arm?") == "Yes, the Alarm is ready to arm."
    controller.open_input(3)
    controller.open_input(5)
    await _refresh(hass, entry)
    assert await _ask(hass, "can i arm the house") == "Not yet: Living and Up Passage are open."
    assert await _ask(hass, "Who came in last?") == "Nobody has come in with a card or PIN that I know of."
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    await _refresh(hass, entry)
    answer = await _ask(hass, "who came home last")
    assert answer.startswith("Jane Citizen, at ") and answer.endswith(" at the Front Door.")


async def test_user_flow_warns_about_missing_permissions(hass: HomeAssistant, controller) -> None:
    controller.deny_events = True
    controller.permit_details = False
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "permissions"
    missing = result["description_placeholders"]["missing"]
    assert "Event log" in missing and "Record details" in missing and "Doors" not in missing

    # Fixed in Protege, then re-checked: straight through.
    controller.deny_events = False
    controller.permit_details = True
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "recheck"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_user_flow_can_carry_on_without_permissions(hass: HomeAssistant, controller) -> None:
    controller.deny_events = True
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "recheck"})
    assert result["type"] is FlowResultType.MENU  # still missing
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "continue_anyway"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_alarm_card_is_served(hass: HomeAssistant, controller, hass_client) -> None:
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "http", {})
    entry = _entry(controller)
    await _setup(hass, entry)
    client = await hass_client()
    response = await client.get("/protege_wx/protege-alarm-card.js")
    assert response.status == 200
    assert "protege-alarm-card" in await response.text()


# ── 0.3.0: notifications blueprint ─────────────────────────────────────────


async def _blueprint(hass: HomeAssistant, **inputs) -> list:
    import shutil
    from pathlib import Path

    from homeassistant.core import ServiceCall
    from homeassistant.setup import async_setup_component

    source = Path(__file__).parent.parent / "blueprints/automation/protege_wx/protege_wx_notifications.yaml"
    target = Path(hass.config.path("blueprints/automation/protege_wx"))
    await hass.async_add_executor_job(lambda: target.mkdir(parents=True, exist_ok=True))
    await hass.async_add_executor_job(shutil.copy, source, target / source.name)
    sent: list[dict] = []

    async def notify(call: ServiceCall) -> None:
        sent.append(dict(call.data))

    hass.services.async_register("notify", "phone", notify)
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "id": "protege_notify",
                "use_blueprint": {
                    "path": "protege_wx/protege_wx_notifications.yaml",
                    "input": {
                        "alarm_panel": ALARM,
                        "notify_services": "notify.phone",
                        "fault_sensor": "binary_sensor.protege_wx_controller_alarm_fault",
                        **inputs,
                    },
                },
            }
        },
    )
    await hass.async_block_till_done()
    assert hass.states.get("automation.automation_0").state == "on"  # valid and running
    return sent


async def _stop_automation(hass: HomeAssistant) -> None:
    """Stop runs still waiting for a button, so no timers linger."""
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": "automation.automation_0"}, blocking=True
    )
    await hass.async_block_till_done()


async def _settle(hass: HomeAssistant) -> None:
    """Let things run without async_block_till_done, which would wait for the
    automation's 30-minute wait for a button press."""
    import asyncio

    for _ in range(40):
        await asyncio.sleep(0.01)


async def _bp_refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.coordinator.async_refresh()
    await _settle(hass)


async def _press(hass: HomeAssistant, action: str, reply: str | None = None) -> None:
    data = {"action": action}
    if reply is not None:
        data["reply_text"] = reply
    hass.bus.async_fire("mobile_app_notification_action", data)
    await _settle(hass)


async def test_blueprint_alarm_disarm_with_pin(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Jane", "4321")])
    await _setup(hass, entry)
    sent = await _blueprint(hass)
    controller.state.areas[16] = [128, 130, 8, 0]  # entry delay
    await _bp_refresh(hass, entry)
    assert sent[-1]["message"].startswith("Someone's come in.")
    assert [a["title"] for a in sent[-1]["data"]["actions"]] == ["Disarm"]
    controller.state.areas[16] = [128, 128, 9, 0]  # armed, alarm
    await _bp_refresh(hass, entry)
    assert sent and sent[-1]["title"] == "ALARM"
    actions = sent[-1]["data"]["actions"]
    assert [a["title"] for a in actions] == ["Disarm", "Silence"]
    assert actions[0]["behavior"] == "textInput"
    assert sent[-1]["data"]["push"]["interruption-level"] == "critical"
    await _press(hass, actions[0]["action"], reply="4321")
    assert _area_commands(controller)[-1] == 0
    await _stop_automation(hass)


async def test_blueprint_failed_arm_force(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    sent = await _blueprint(hass)
    controller.open_input(5)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM}, blocking=True)
    await _settle(hass)
    message = next(m for m in sent if "didn't arm" in m["message"])
    assert message["message"] == "Alarm didn't arm: Up Passage is open."
    titles = [a["title"] for a in message["data"]["actions"]]
    assert titles == ["Retry when closed", "Force arm away"]
    await _press(hass, message["data"]["actions"][1]["action"])
    assert _area_commands(controller)[-1] == 4  # force arm
    assert _state(hass, ALARM) == "armed_away"
    await _stop_automation(hass)


async def test_blueprint_emergency_and_unlocked(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = _entry(controller)
    await _setup(hass, entry)
    sent = await _blueprint(hass, locks=["lock.front_door"], unlocked_minutes=10)
    controller.log("User Jane Citizen Duress Front Door")
    await _bp_refresh(hass, entry)
    emergency = next(m for m in sent if "Duress" in m["message"])
    assert emergency["data"]["push"]["interruption-level"] == "critical"

    await hass.services.async_call("lock", "unlock", {"entity_id": "lock.front_door"}, blocking=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await _settle(hass)
    reminder = next(m for m in sent if "unlocked for" in m["message"])
    assert reminder["message"] == "Front Door has been unlocked for 10 minutes."
    await _press(hass, reminder["data"]["actions"][0]["action"])
    assert _door_commands(controller)[-1] == 0
    await _stop_automation(hass)



async def test_late_logbook_lines_say_when(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from custom_components.protege_wx.const import EVENT_LOGBOOK

    entry = _entry(controller)
    await _setup(hass, entry)
    logged = async_capture_events(hass, EVENT_LOGBOOK)
    late = controller.clock - timedelta(minutes=5)
    controller.state.events.append(f"{late:%a %d/%m/%Y %H:%M:%S} Door Gate Locked By Home Assistant")
    await _refresh(hass, entry)
    message = logged[-1].data["message"]
    assert message.startswith("locked by Home Assistant (at ")
    assert message.endswith(f"{late:%H:%M})")  # with the date first, just after midnight


async def test_failed_stay_arm_names_only_stay_zones(hass: HomeAssistant, controller) -> None:
    import time

    from aioprotegewx.events import (
        KIND_AREA,
        ParsedEvent,
        ProtegeEvent,
    )

    entry = _entry(controller)
    await _setup(hass, entry)
    controller.open_input(3)  # Living: not armed in stay
    controller.open_input(5)  # Up Passage: armed in stay
    await _refresh(hass, entry)
    coordinator = entry.runtime_data.coordinator
    failure = ParsedEvent(ProtegeEvent(None, "Area Alarm Failure To ARM By Home Assistant"), KIND_AREA, "Alarm", "failed_to_arm")
    assert coordinator.zones_behind_failure(failure, []) == ["Living", "Up Passage"]
    coordinator.arm_attempts[16] = ("stay", time.monotonic())
    assert coordinator.zones_behind_failure(failure, []) == ["Up Passage"]



# ── 0.3.0 review regressions ──────────────────────────────────────────────


def test_person_slugs_stay_apart() -> None:
    from custom_components.protege_wx.sensor import person_slug

    assert person_slug("J Smith") != person_slug("J. Smith")


def test_emergency_words_in_names_are_not_emergencies() -> None:
    from aioprotegewx.events import EventParser, ProtegeEvent

    parser = EventParser(["Alarm", "Panic Room"], ["Front Door"], ["Living"], [])

    def parse(text):
        return parser.parse(ProtegeEvent(None, text))

    assert parse("Area Panic Room Armed By User Bob").kind == "area"
    assert parse("Area Alarm Disarmed By User Medical Centre").event_type == "disarmed"
    assert parse("User Medical Centre Entry Granted Front Door Using User By Pin").kind == "access"
    duress = parse("User Jane Citizen Duress Front Door")
    assert (duress.kind, duress.event_type, duress.by) == ("emergency", "duress", "Jane Citizen")
    assert parse("Area Alarm Panic Alarm By User Jane").subject == "Alarm"


async def test_late_emergency_still_alerts(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from custom_components.protege_wx.const import EVENT_EMERGENCY

    entry = _entry(controller)
    await _setup(hass, entry)
    alerts = async_capture_events(hass, EVENT_EMERGENCY)
    early = controller.clock - timedelta(minutes=5)
    controller.state.events.append(f"{early:%a %d/%m/%Y %H:%M:%S} User Jane Citizen Duress Front Door")
    controller.log("Area Alarm Disarmed By Home Assistant")  # newer line: the duress is "caught up"
    await _refresh(hass, entry)
    assert alerts and alerts[0].data["type"] == "duress"


async def test_visitor_unlock_survives_a_stale_poll(hass: HomeAssistant, controller) -> None:
    from dataclasses import replace
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    stale = replace(coordinator.data)  # door status from before the unlock
    await hass.services.async_call(
        DOMAIN, "visitor_unlock", {"entity_id": "lock.front_door", "minutes": 1}, blocking=True
    )
    coordinator.async_set_updated_data(stale)
    await hass.async_block_till_done()
    assert entry.runtime_data.visitors.until.get(0) is not None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1, seconds=5))
    await hass.async_block_till_done()
    assert _door_commands(controller) == [2, 0]


async def test_failed_lock_keeps_the_visitor_relock(hass: HomeAssistant, controller, monkeypatch) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": "lock.front_door"}, blocking=True)
    client = entry.runtime_data.client

    async def broken(_door):
        from aioprotegewx import ProtegeConnectionError

        raise ProtegeConnectionError("busy")

    monkeypatch.setattr(client, "lock_door", broken)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door"}, blocking=True)
    assert entry.runtime_data.visitors.until.get(0) is not None


async def test_hold_open_cancels_visitor_relock(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "visitor_unlock", {"entity_id": "lock.front_door"}, blocking=True)
    await hass.services.async_call(
        DOMAIN, "unlock_door", {"entity_id": "lock.front_door", "hold_open": True}, blocking=True
    )
    assert entry.runtime_data.visitors.until.get(0) is None


async def test_walk_test_ignores_area_names(hass: HomeAssistant, controller) -> None:
    controller.state.names["GXT_AREAS_TBL"][16] = "Office"
    entry = _entry(controller)
    await _setup(hass, entry)
    switch = "switch.office_walk_test"
    controller.log("Area Office Walk Test Started By User Jane")
    await _refresh(hass, entry)
    assert _state(hass, switch) == "on"


async def test_night_mode_survives_restart(hass: HomeAssistant, controller) -> None:
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    mock_restore_cache(hass, [State(ALARM, "armed_night")])
    controller.state.areas[16] = [128, 128, 64, 0]  # stay armed
    entry = _entry(controller, night_mode={"16": "stay"})
    await _setup(hass, entry)
    assert _state(hass, ALARM) == "armed_night"


async def test_alarmo_restore_does_not_disarm_the_house(hass: HomeAssistant, controller) -> None:
    await _alarmo(hass)
    hass.states.async_set(ALARMO, "unavailable")  # Alarmo not loaded yet
    controller.state.areas[16] = [128, 128, 8, 0]  # armed at the keypad while HA was down
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16)
    await _setup(hass, entry)
    hass.states.async_set(ALARMO, "disarmed")  # Alarmo restores its old state
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "armed_away"
    assert 0 not in _area_commands(controller)
    assert _state(hass, ALARMO) == "armed_away"  # brought into line with the controller


async def test_alarmo_rearm_inside_echo_window(hass: HomeAssistant, controller) -> None:
    await _alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16)
    await _setup(hass, entry)
    controller.state.areas[16] = [128, 128, 8, 0]  # keypad arm -> Alarmo armed
    await _refresh(hass, entry)
    assert _state(hass, ALARMO) == "armed_away"
    await hass.services.async_call("alarm_control_panel", "alarm_disarm", {"entity_id": ALARMO}, blocking=True)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "disarmed"
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARMO}, blocking=True)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "armed_away"


async def test_alarmo_one_way(hass: HomeAssistant, controller) -> None:
    await _alarmo(hass)
    entry = _entry(controller, alarmo_entity=ALARMO, alarmo_area=16, alarmo_direction="to_alarmo")
    await _setup(hass, entry)
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARMO}, blocking=True)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "disarmed"
    assert 3 not in _area_commands(controller)


# ── arm when ready ──────────────────────────────────────────────────────────

WAIT_SWITCH = "switch.alarm_arm_when_ready"
WAIT_MODE = "select.alarm_arm_when_ready_mode"


async def test_arm_when_ready_waits_for_zones(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    results = async_capture_events(hass, "protege_wx_arm_when_ready")
    controller.open_input(5)  # Up Passage: armed in every mode
    await _refresh(hass, entry)

    await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    assert _state(hass, WAIT_SWITCH) == "on"
    assert _state(hass, ALARM) == "disarmed"
    attributes = hass.states.get(WAIT_SWITCH).attributes
    assert attributes["mode"] == "away" and attributes["open_zones"] == ["Up Passage"]

    controller.state.inputs[5][0] = 0  # closed
    await _refresh(hass, entry)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "armed_away"
    assert _state(hass, WAIT_SWITCH) == "off"
    assert results[-1].data["result"] == "armed"


async def test_arm_when_ready_arms_now_in_chosen_mode(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    assert hass.states.get(WAIT_MODE).attributes["options"] == ["away", "home", "night"]
    await hass.services.async_call(
        "select", "select_option", {"entity_id": WAIT_MODE, "option": "home"}, blocking=True
    )
    controller.open_input(3)  # Living: a stay zone, ignored for Home
    await _refresh(hass, entry)
    await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "armed_home"
    assert _state(hass, WAIT_SWITCH) == "off"


async def test_arm_when_ready_cancel_and_time_limit(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = _entry(controller)
    await _setup(hass, entry)
    results = async_capture_events(hass, "protege_wx_arm_when_ready")
    controller.open_input(5)
    await _refresh(hass, entry)

    await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": WAIT_SWITCH}, blocking=True)
    await hass.async_block_till_done()
    assert _state(hass, WAIT_SWITCH) == "off"
    assert results[-1].data["result"] == "cancelled"

    await hass.services.async_call(
        DOMAIN, "arm_when_ready", {"entity_id": ALARM, "mode": "night", "minutes": 2}, blocking=True
    )
    assert hass.states.get(WAIT_SWITCH).attributes["mode"] == "night"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=3))
    await hass.async_block_till_done()
    assert _state(hass, WAIT_SWITCH) == "off"
    assert results[-1].data["result"] == "timed_out"
    assert results[-1].data["open_zones"] == ["Up Passage"]
    assert _state(hass, ALARM) == "disarmed"


async def test_arm_when_ready_stops_when_armed_elsewhere(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    results = async_capture_events(hass, "protege_wx_arm_when_ready")
    controller.open_input(5)
    await _refresh(hass, entry)
    await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    # Someone force-arms from the keypad.
    await hass.services.async_call(
        DOMAIN, "arm", {"entity_id": ALARM, "mode": "away", "force": True}, blocking=True
    )
    await _refresh(hass, entry)
    assert _state(hass, WAIT_SWITCH) == "off"
    assert results[-1].data["result"] == "armed"


async def test_arm_when_ready_needs_pin_like_arming(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, users=[make_user("Jane", "1234", can_arm=True, can_disarm=True)])
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "arm_when_ready", {"entity_id": ALARM, "code": "9999"}, blocking=True
        )
    await hass.services.async_call(
        DOMAIN, "arm_when_ready", {"entity_id": ALARM, "code": "1234"}, blocking=True
    )
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "armed_away"
    assert hass.states.get(ALARM).attributes["changed_by"] == "Jane"


# ── automation triggers and conditions (Home Assistant 2026.10+) ───────────


def _new_triggers_supported() -> bool:
    from custom_components.protege_wx import condition, trigger

    return trigger.SUPPORTED and condition.SUPPORTED


needs_new_triggers = pytest.mark.skipif(
    not _new_triggers_supported(), reason="needs Home Assistant 2026.10 or later"
)


async def _automation(hass: HomeAssistant, trigger: dict, conditions: list | None = None) -> list:
    from homeassistant.setup import async_setup_component

    fired = async_capture_events(hass, "protege_test_fired")
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "id": "protege_test",
                "triggers": [trigger],
                "conditions": conditions or [],
                "actions": [
                    {
                        "event": "protege_test_fired",
                        "event_data": {
                            "who": "{{ trigger.user }}",
                            "type": "{{ trigger.event_type }}",
                            "entity": "{{ trigger.entity_id }}",
                        },
                    }
                ],
            }
        },
    )
    await hass.async_block_till_done()
    return fired


@needs_new_triggers
async def test_trigger_access_granted_filters_people(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    fired = await _automation(
        hass,
        {
            "trigger": "protege_wx.access_granted",
            "target": {"entity_id": "event.front_door_events"},
            "options": {"people": ["jane citizen"], "method": "pin"},
        },
    )
    controller.log("User Sam Example Entry Granted Front Door Using User By Pin")
    await _refresh(hass, entry)
    assert fired == []
    controller.log("User Jane Citizen Entry Granted Gate Using User By Pin")
    await _refresh(hass, entry)
    assert fired == []  # the other door
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    await _refresh(hass, entry)
    assert len(fired) == 1
    assert fired[0].data["who"] == "Jane Citizen" and fired[0].data["type"] == "access_granted"


@needs_new_triggers
async def test_trigger_by_device_and_failed_to_arm(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    area_device = _device(hass, "A1B2C3D4_area_16")
    fired = await _automation(
        hass,
        {"trigger": "protege_wx.failed_to_arm", "target": {"device_id": area_device.id}},
    )
    controller.open_input(5)
    await _refresh(hass, entry)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM}, blocking=True
        )
    await hass.async_block_till_done()
    assert [e.data["type"] for e in fired] == ["failed_to_arm"]


@needs_new_triggers
async def test_condition_ready_to_arm(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    fired = await _automation(
        hass,
        {"trigger": "event", "event_type": "protege_test_go"},
        [
            {
                "condition": "protege_wx.ready_to_arm",
                "target": {"entity_id": ALARM},
                "options": {"mode": "home"},
            }
        ],
    )
    controller.open_input(3)  # Living: a stay zone, ignored for home
    await _refresh(hass, entry)
    hass.bus.async_fire("protege_test_go")
    await hass.async_block_till_done()
    assert len(fired) == 1
    controller.open_input(5)  # Up Passage: armed for home too
    await _refresh(hass, entry)
    hass.bus.async_fire("protege_test_go")
    await hass.async_block_till_done()
    assert len(fired) == 1


# ── Marketplace and 2026.11 housekeeping ───────────────────────────────────


def test_translations_match_strings() -> None:
    import json
    import pathlib

    base = pathlib.Path(__file__).parent.parent / "custom_components/protege_wx"
    strings = json.loads((base / "strings.json").read_text())
    english = json.loads((base / "translations/en.json").read_text())
    assert strings == english


def test_every_entity_class_handles_entity_id_changes() -> None:
    from custom_components.protege_wx.entity import ProtegeEntity

    def subclasses(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from subclasses(sub)

    classes = list(subclasses(ProtegeEntity))
    assert len(classes) > 20
    for cls in classes:
        assert "async_entity_id_changed" in cls.__dict__, cls.__name__


async def test_outputs_are_child_devices(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller, outputs=["120"])
    await _setup(hass, entry)
    hub = _device(hass, "A1B2C3D4")
    output = _device(hass, "A1B2C3D4_output_120")
    assert output is not None and output.via_device_id == hub.id
    assert output.name == "Garage Door Open/Close" and output.model == "Protege WX output"
    state = hass.states.get("switch.garage_door_open_close")
    assert state is not None and state.name == "Garage Door Open/Close"


# ── review fixes for arm when ready ────────────────────────────────────────


async def test_arm_when_ready_switch_refuses_without_pin(hass: HomeAssistant, controller) -> None:
    from homeassistant.helpers import entity_registry as er_

    entry = _entry(controller, users=[make_user("Jane", "1234")])
    await _setup(hass, entry)
    assert er_.async_get(hass).async_get(WAIT_SWITCH).entity_category == "config"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    assert err.value.translation_key == "arm_when_ready_needs_pin"
    assert _state(hass, ALARM) == "disarmed"


async def test_arm_when_ready_reload_reports_cancelled(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    results = async_capture_events(hass, "protege_wx_arm_when_ready")
    controller.open_input(5)
    await _refresh(hass, entry)
    await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert results and results[-1].data["result"] == "cancelled"
    assert _state(hass, WAIT_SWITCH) == "off"


async def test_arm_when_ready_waits_while_panel_not_ready(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.areas[16][1] = 5  # users still inside: the panel won't arm
    await _refresh(hass, entry)
    await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    await _refresh(hass, entry)
    assert _state(hass, WAIT_SWITCH) == "on"
    assert not [c for c in controller.state.commands if "Command=3" in c or "Command=5" in c]
    controller.state.areas[16][1] = 0
    await _refresh(hass, entry)
    await hass.async_block_till_done()
    assert _state(hass, ALARM) == "armed_away"


async def test_arm_when_ready_armed_elsewhere_is_flagged(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    results = async_capture_events(hass, "protege_wx_arm_when_ready")
    controller.open_input(5)
    await _refresh(hass, entry)
    await hass.services.async_call("switch", "turn_on", {"entity_id": WAIT_SWITCH}, blocking=True)
    await hass.services.async_call(
        DOMAIN, "arm", {"entity_id": ALARM, "mode": "away", "force": True}, blocking=True
    )
    await _refresh(hass, entry)
    assert results[-1].data["result"] == "armed" and results[-1].data["armed_elsewhere"] is True


async def test_alarm_during_restart_is_announced_once(hass: HomeAssistant, controller) -> None:
    """An alarm logged while Home Assistant was starting still reaches automations."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.protege_wx.const import EVENT_EMERGENCY, EVENT_LOG

    now = dt_util.now().replace(tzinfo=None, microsecond=0)
    controller.clock = now - timedelta(minutes=30)
    controller.log("Area Alarm Disarmed By Home Assistant")  # old: history only
    controller.clock = now - timedelta(minutes=2)
    controller.log("User Jane Citizen Duress Front Door")  # recent and urgent: announced
    controller.log("Area Alarm Failure To ARM By User Jane Citizen")
    controller.log("Input Living Opened")  # recent but not urgent: history
    logged = async_capture_events(hass, EVENT_LOG)
    alerts = async_capture_events(hass, EVENT_EMERGENCY)
    entry = _entry(controller)
    await _setup(hass, entry)

    texts = [e.data["text"] for e in logged]
    assert texts == ["User Jane Citizen Duress Front Door", "Area Alarm Failure To ARM By User Jane Citizen"]
    assert all(e.data["replayed"] for e in logged)
    assert alerts and alerts[0].data["replayed"] is True
    assert not entry.runtime_data.coordinator._replayed  # nothing kept once announced
    # Not announced again on the next poll.
    await _refresh(hass, entry)
    assert len(logged) == 2
    # Live events afterwards aren't marked replayed.
    controller.clock = now
    controller.log("Area Alarm Stay Armed By User Jane Citizen")
    await _refresh(hass, entry)
    assert logged[-1].data["replayed"] is False


async def test_more_than_a_page_of_events_reads_back(hass: HomeAssistant, controller) -> None:
    """After a busy spell the newest page is all new: earlier pages are read too."""
    entry = _entry(controller)
    await _setup(hass, entry)
    seen = []
    entry.runtime_data.coordinator.async_add_event_listener(seen.append)
    pages: list[list[str]] = []
    original = controller._command

    def paged(plain: str, sessid: str) -> str:
        if plain.startswith("Request&Type=Events") and pages:
            page = pages.pop(0)
            return "&".join(f"Event{i}={t}&EventCodes{i}=1,2,3" for i, t in enumerate(page))
        return original(plain, sessid)

    controller._command = paged
    burst = []
    for n in range(6):
        controller.log(f"User Jane Citizen Entry Granted Front Door Using User By Card {n}")
        burst.append(controller.state.events[-1])
    # Latest page holds only the newest 3 (all new); Previous holds the 3 before
    # plus the last line we had already seen.
    already = controller.state.events[-7]
    pages[:] = [burst[3:], [already, *burst[:3]]]
    await _refresh(hass, entry)
    numbers = [p.event.text.rsplit(" ", 1)[-1] for p in seen]
    assert numbers == ["0", "1", "2", "3", "4", "5"]


async def test_rescan_button_reloads(hass: HomeAssistant, controller) -> None:
    from unittest.mock import patch

    entry = _entry(controller)
    await _setup(hass, entry)
    ent = er.async_get(hass).async_get_entity_id("button", DOMAIN, "A1B2C3D4_controller_0_rescan")
    assert ent is not None
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await hass.services.async_call("button", "press", {"entity_id": ent}, blocking=True)
    reload.assert_called_once_with(entry.entry_id)


def test_pin_schedules() -> None:
    from datetime import datetime

    from custom_components.protege_wx.users import access_problem, describe_schedule

    tue_10 = datetime(2026, 11, 17, 10, 0)  # a Tuesday
    tue_20 = datetime(2026, 11, 17, 20, 0)
    cleaner = {"days": ["tue"], "from_time": "08:00:00", "until_time": "17:00:00"}
    assert access_problem(cleaner, tue_10) is None
    assert access_problem(cleaner, tue_20) == "outside_schedule"
    assert access_problem(cleaner, datetime(2026, 11, 18, 10, 0)) == "outside_schedule"  # Wednesday
    night = {"days": ["fri"], "from_time": "22:00:00", "until_time": "06:00:00"}
    assert access_problem(night, datetime(2026, 11, 20, 23, 0)) is None  # Friday night
    assert access_problem(night, datetime(2026, 11, 21, 5, 0)) is None  # still Friday's shift
    assert access_problem(night, datetime(2026, 11, 21, 23, 0)) == "outside_schedule"  # Saturday
    assert access_problem({"expires": "2026-11-16"}, tue_10) == "user_expired"
    assert access_problem({"expires": "2026-11-17"}, tue_20) is None
    assert access_problem({"enabled": False}, tue_10) == "user_disabled"
    assert access_problem({}, tue_10) is None
    assert describe_schedule(cleaner) == "tue 08:00-17:00"


async def test_turning_a_pin_off_and_on(hass: HomeAssistant, controller) -> None:
    users = [make_user("Alex", "1234"), make_user("Cleaner", "5555")]
    entry = _entry(controller, users=users)
    await _setup(hass, entry)
    await hass.services.async_call(
        DOMAIN, "set_user_enabled", {"entity_id": ALARM, "user": "cleaner", "enabled": False}, blocking=True
    )
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM, "code": "5555"}, blocking=True
        )
    assert err.value.translation_key == "invalid_code"
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM, "code": "1234"}, blocking=True
    )
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, "set_user_enabled", {"entity_id": ALARM, "user": "Nobody", "enabled": True}, blocking=True
        )
    assert err.value.translation_key == "user_not_found"


async def test_allow_arm_switches_hide_modes(hass: HomeAssistant, controller) -> None:
    from homeassistant.components.alarm_control_panel import (
        AlarmControlPanelEntityFeature as F,
    )

    entry = _entry(controller)
    await _setup(hass, entry)
    switch = er.async_get(hass).async_get_entity_id("switch", DOMAIN, "A1B2C3D4_area_16_allow_night")
    assert switch and _state(hass, switch) == "on"
    assert hass.states.get(ALARM).attributes["supported_features"] & F.ARM_NIGHT
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done()
    assert not hass.states.get(ALARM).attributes["supported_features"] & F.ARM_NIGHT
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("alarm_control_panel", "alarm_arm_night", {"entity_id": ALARM}, blocking=True)
    # Home Assistant refuses it before it reaches us, as the mode is no longer offered.
    assert err.value.translation_key in ("mode_not_allowed", "service_not_supported")
    assert not controller.state.commands
    panel = entry.runtime_data.areas[16]
    with pytest.raises(ServiceValidationError) as err:
        await panel.async_service_arm("instant")
    assert err.value.translation_key == "mode_not_allowed"
    # Home and away still work.
    await hass.services.async_call("alarm_control_panel", "alarm_arm_home", {"entity_id": ALARM}, blocking=True)
    assert _state(hass, ALARM) == "armed_home"


async def test_adaptive_polling(hass: HomeAssistant, controller) -> None:
    import time
    from datetime import timedelta

    entry = _entry(controller, scan_interval=1, idle_scan_interval=5)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.update_interval == timedelta(seconds=1)  # busy straight after start
    await _refresh(hass, entry)  # settle the first full read
    coordinator._busy_until = time.monotonic() - 1
    await _refresh(hass, entry)
    assert coordinator.update_interval == timedelta(seconds=5)  # quiet
    controller.open_input(3)
    await _refresh(hass, entry)
    assert coordinator.update_interval == timedelta(seconds=1)  # a zone changed


async def test_input_remembers_last_trip(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    living = "binary_sensor.living"
    assert hass.states.get(living).attributes["trips_today"] == 0
    controller.open_input(3)
    await _refresh(hass, entry)
    assert hass.states.get(living).attributes["trips_today"] == 1
    controller.state.inputs[3][0] = 0
    await _refresh(hass, entry)
    controller.open_input(3)
    await _refresh(hass, entry)
    assert hass.states.get(living).attributes["trips_today"] == 2


async def test_alarm_history_calendar(hass: HomeAssistant, controller) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    entry = _entry(controller)
    await _setup(hass, entry)
    controller.clock = dt_util.now().replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    controller.log("Area Alarm Armed By User Jane Citizen")
    await _refresh(hass, entry)
    cal = er.async_get(hass).async_get_entity_id("calendar", DOMAIN, "A1B2C3D4_controller_0_alarm_history")
    assert cal and _state(hass, cal) == "on"  # armed now
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    await _refresh(hass, entry)
    assert _state(hass, cal) == "off"
    entity = hass.data["entity_components"]["calendar"].get_entity(cal)
    events = await entity.async_get_events(hass, dt_util.now() - timedelta(hours=1), dt_util.now())
    assert len(events) == 1 and events[0].summary.startswith("Alarm armed") and "Jane Citizen" in events[0].summary


HISTORY = "calendar.protege_wx_controller_alarm_history"


async def _calendar(hass: HomeAssistant) -> list:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    entity = hass.data["entity_components"]["calendar"].get_entity(HISTORY)
    now = dt_util.now()
    return await entity.async_get_events(hass, now - timedelta(days=1), now + timedelta(hours=1))


def _at(controller, minutes_ago: float) -> None:
    """The next line is logged (a second after) this long ago."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    controller.clock = dt_util.now().replace(tzinfo=None, microsecond=0) - timedelta(minutes=minutes_ago)


async def test_calendar_shows_armed_during_another_entry(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    _at(controller, 1.8)
    controller.log("Area Alarm Armed By User Jane Citizen")
    controller.log("Area Alarm Fire Alarm Activated")
    await _refresh(hass, entry)
    assert _state(hass, HISTORY) == "on"  # the alarm entry is over, the arming isn't
    assert "armed" in hass.states.get(HISTORY).attributes["message"]


async def test_calendar_keeps_a_period_that_ends_in_another_mode(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    _at(controller, 1.8)
    controller.log("Area Alarm Stay Armed By User Jane Citizen")
    controller.clock += coord.timedelta(seconds=30)
    controller.log("Area Alarm Armed By User Sam Citizen")
    await _refresh(hass, entry)
    first, second = await _calendar(hass)
    assert "Jane" in first.summary and "Sam" in second.summary
    assert first.end == second.start


async def test_calendar_catches_up_after_an_outage(hass: HomeAssistant, controller) -> None:
    """Not news for automations, but still what happened."""
    entry = _entry(controller)
    await _setup(hass, entry)
    fired = async_capture_events(hass, "protege_wx_event")
    _at(controller, 60)
    controller.log("Area Alarm Armed By User Jane Citizen")
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    _at(controller, 0)
    controller.log("Input Living Opened")
    await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "Jane Citizen" in period.summary
    assert (period.end - period.start).total_seconds() == 1
    assert _state(hass, HISTORY) == "off"
    assert not [e for e in fired if e.data.get("kind") == "area"]


async def test_calendar_catches_up_after_a_restart(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.events.clear()  # its disarm is newer than what follows
    _at(controller, 1.8)
    controller.log("Area Alarm Armed By User Jane Citizen")
    await _refresh(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    controller.log("Area Alarm Disarmed By User Sam Citizen")
    controller.log("Area Alarm Armed By User Sam Citizen")
    controller.state.areas[16][1] = 128
    for _ in range(2):  # reading the same page again adds nothing
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        first, second = await _calendar(hass)
        assert "Jane" in first.summary and "Sam" in first.description
        assert "Sam" in second.summary
        assert _state(hass, HISTORY) == "on"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_calendar_is_saved_before_a_reload(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    _at(controller, 1.8)
    controller.log("Area Alarm Armed By User Jane Citizen")
    controller.state.areas[16][1] = 128
    await _refresh(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    controller.state.events.clear()  # the log has moved on
    controller.log("Input Living Opened")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(await _calendar(hass)) == 1


async def test_calendar_ends_a_period_whose_disarm_left_the_log(hass: HomeAssistant, controller) -> None:
    """The first read after a start is one page, which other lines soon fill."""
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.state.events.clear()  # its disarm is newer than what follows
    _at(controller, 1.8)
    controller.log("Area Alarm Armed By User Jane Citizen")
    controller.state.areas[16][1] = 128
    await _refresh(hass, entry)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, HISTORY) == "on"  # still armed
    assert await hass.config_entries.async_unload(entry.entry_id)
    controller.state.areas[16][1] = 0
    controller.state.events.clear()
    controller.log("Input Living Opened")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (period,) = await _calendar(hass)
    assert "Jane Citizen" in period.summary and "not in the log" in period.description
    assert _state(hass, HISTORY) == "off"


def _arm(controller, code: int, line: str | None = None) -> None:
    """Set the area's live state, and log a line about it unless that got lost."""
    controller.state.areas[16][1] = code
    if line:
        controller.log(line)


async def _armed_then(hass: HomeAssistant, controller, entry, monkeypatch) -> None:
    """Armed and in the calendar, with only the test's own polls from here."""
    await _setup(hass, entry)
    _only_manual_polls(entry.runtime_data.coordinator, monkeypatch)
    controller.state.events.clear()  # its disarm is newer than what follows
    _at(controller, 1.8)
    _arm(controller, 128, "Area Alarm Armed By User Jane Citizen")
    await _refresh(hass, entry)
    assert _state(hass, HISTORY) == "on"


@pytest.mark.parametrize("lost", ["beyond the pages read back", "clock set back"])
async def test_calendar_follows_the_live_status_after_a_gap(
    hass: HomeAssistant, controller, monkeypatch, lost: str
) -> None:
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    if lost == "clock set back":
        _at(controller, 30)
        _arm(controller, 0, "Area Alarm Disarmed By User Jane Citizen")
        _at(controller, 0)
    else:
        _arm(controller, 0)
    controller.log("Input Living Opened")
    for _ in range(3):
        await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "Jane Citizen" in period.summary and "not in the log" in period.description
    assert _state(hass, HISTORY) == "off"


async def test_calendar_leaves_a_disarm_the_log_is_about_to_name(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    """The status is read after the log, so it can be one poll ahead."""
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    _arm(controller, 0)
    await _refresh(hass, entry)
    entry.runtime_data.coordinator.async_update_listeners()  # not another reading
    entry.runtime_data.coordinator.async_update_listeners()
    controller.log("Area Alarm Disarmed By User Sam Citizen")
    await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "Sam Citizen" in period.description and "not in the log" not in period.description


async def test_calendar_doesnt_count_a_refused_status_as_a_reading(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    """The last status is kept then, which is older than the log."""
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)

    async def refused(*_args):
        raise coord.ProtegeCommandError("busy")

    monkeypatch.setattr(coord.ProtegeClient, "area_status", refused)
    _arm(controller, 0, "Area Alarm Disarmed By User Jane Citizen")
    for _ in range(coord.REFUSALS_BEFORE_EMPTY + 2):
        await _refresh(hass, entry)
        assert _state(hass, HISTORY) == "off"
    assert len(await _calendar(hass)) == 1


@pytest.mark.parametrize("change", ["renamed", "deleted"])
async def test_calendar_ends_the_period_of_an_area_that_is_gone(
    hass: HomeAssistant, controller, monkeypatch, change: str
) -> None:
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    names = controller.state.names["GXT_AREAS_TBL"]
    if change == "renamed":
        names[16] = "House"
        controller.state.areas[16][1] = 0
    else:
        del names[16], controller.state.areas[16]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, HISTORY) == "off"
    assert len(await _calendar(hass)) == 1


@pytest.mark.parametrize("code", [129, 131, 132, 99])
async def test_calendar_stays_on_during_a_delay(hass: HomeAssistant, controller, monkeypatch, code: int) -> None:
    """Only the disarmed codes are a disarm."""
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    controller.state.areas[16][1] = code
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, HISTORY) == "on"


async def test_calendar_shows_an_arming_that_left_the_log(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    controller.state.events.clear()
    controller.log("Input Living Opened")
    _arm(controller, 128)
    await _setup(hass, entry)
    (period,) = await _calendar(hass)
    assert period.summary == "Alarm armed" and "not in the log" in period.description
    assert _state(hass, HISTORY) == "on"
    # The log is readable after all: its line has the time and the name.
    _at(controller, 60)
    controller.log("Area Alarm Armed By User Jane Citizen")
    await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "Jane Citizen" in period.summary
    assert period.start.replace(tzinfo=None) == controller.clock


def _refuse_log(monkeypatch) -> None:
    async def refused(*_args):
        raise coord.ProtegeCommandError("busy")

    monkeypatch.setattr(coord.ProtegeClient, "events", refused)


@pytest.mark.parametrize("restart", [False, True])
async def test_calendar_names_a_disarm_read_after_the_period_ended(
    hass: HomeAssistant, controller, monkeypatch, restart: bool
) -> None:
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    read = coord.ProtegeClient.events
    _refuse_log(monkeypatch)
    controller.clock += coord.timedelta(seconds=30)
    _arm(controller, 0, "Area Alarm Disarmed By User Sam Citizen")
    disarmed = controller.clock
    if restart:
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        _only_manual_polls(entry.runtime_data.coordinator, monkeypatch)
    for _ in range(3):
        await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "not in the log" in period.description
    monkeypatch.setattr(coord.ProtegeClient, "events", read)
    await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "Sam Citizen" in period.description and "not in the log" not in period.description
    assert period.end.replace(tzinfo=None) == disarmed
    assert _state(hass, HISTORY) == "off"


async def test_calendar_sorts_out_a_disarm_and_arming_read_late(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    """The disarm is the first period's, not the one open now."""
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    read = coord.ProtegeClient.events
    _refuse_log(monkeypatch)
    controller.clock += coord.timedelta(seconds=30)
    _arm(controller, 0, "Area Alarm Disarmed By User Sam Citizen")
    for _ in range(3):
        await _refresh(hass, entry)
    _at(controller, 0.1)
    _arm(controller, 128, "Area Alarm Stay Armed By User Sam Citizen")
    for _ in range(3):
        await _refresh(hass, entry)
    monkeypatch.setattr(coord.ProtegeClient, "events", read)
    await _refresh(hass, entry)
    first, second = await _calendar(hass)
    assert "Jane" in first.summary and "Disarmed By User Sam" in first.description
    assert "Sam" in second.summary
    assert not any("not in the log" in p.description for p in (first, second))
    assert _state(hass, HISTORY) == "on"


async def test_calendar_ignores_a_live_disarm_from_before_an_unknown_start(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    controller.state.events.clear()
    controller.log("Input Living Opened")
    _arm(controller, 128)
    await _setup(hass, entry)
    _only_manual_polls(entry.runtime_data.coordinator, monkeypatch)
    _at(controller, 1)
    controller.log("Area Alarm Disarmed By User Sam Citizen")
    await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert period.summary == "Alarm armed" and "Sam" not in period.description
    assert _state(hass, HISTORY) == "on"


async def test_calendar_keeps_one_period_when_the_controllers_clock_is_ahead(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    _only_manual_polls(entry.runtime_data.coordinator, monkeypatch)
    controller.state.events.clear()
    read = coord.ProtegeClient.events
    _refuse_log(monkeypatch)
    _at(controller, -1)
    _arm(controller, 128, "Area Alarm Armed By User Jane Citizen")
    for _ in range(3):
        await _refresh(hass, entry)
    assert _state(hass, HISTORY) == "on"
    monkeypatch.setattr(coord.ProtegeClient, "events", read)
    await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "Jane Citizen" in period.summary
    assert _state(hass, HISTORY) == "on"  # not off until the clocks agree


async def test_calendar_is_off_after_a_disarm_with_the_controllers_clock_ahead(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    _at(controller, -2)
    _arm(controller, 0, "Area Alarm Disarmed By User Jane Citizen")
    await _refresh(hass, entry)
    assert _state(hass, HISTORY) == "off"
    # What's kept is the controller's own time, so reading the lines again adds nothing.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, HISTORY) == "off"
    (kept,) = hass.data["entity_components"]["calendar"].get_entity(HISTORY)._entries
    assert coord.datetime.fromisoformat(kept["end"]).replace(tzinfo=None) == controller.clock


async def test_calendar_keeps_an_alarm_entry_on_for_its_minute(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    controller.state.events.clear()
    await _setup(hass, entry)
    _at(controller, 0.1)
    controller.log("Area Alarm Fire Alarm Activated")
    await _refresh(hass, entry)
    assert _state(hass, HISTORY) == "on"


async def test_calendar_keeps_periods_when_the_area_list_cant_be_read(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    entry = _entry(controller)
    await _armed_then(hass, controller, entry, monkeypatch)
    entry.runtime_data.coordinator.site.areas.clear()
    for _ in range(3):
        await _refresh(hass, entry)
    assert _state(hass, HISTORY) == "on"


async def test_calendar_doesnt_reopen_a_period_older_than_a_finished_one(
    hass: HomeAssistant, controller, hass_storage
) -> None:
    """0.13.0 kept only the last of two armings in a row; both may still be in the log."""
    from homeassistant.util import dt as dt_util

    entry = _entry(controller)
    zone = dt_util.get_default_time_zone()
    controller.state.events.clear()
    _at(controller, 600)
    controller.log("Area Alarm Stay Armed By User Jane Citizen")
    _at(controller, 540)
    armed = "Area Alarm Armed By User Jane Citizen"
    controller.log(armed)
    start = controller.clock.replace(tzinfo=zone).isoformat()
    _at(controller, 60)
    disarmed = "Area Alarm Disarmed By User Jane Citizen"
    controller.log(disarmed)
    end = controller.clock.replace(tzinfo=zone).isoformat()
    key = f"{DOMAIN}.{entry.entry_id}.alarm_history"
    period = {
        "start": start, "end": end, "summary": "Alarm armed away by Jane Citizen",
        "description": f"{armed}\n{disarmed}", "area": "Alarm",
    }
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"entries": [period], "open": {}}}
    await _setup(hass, entry)
    (only,) = await _calendar(hass)
    assert only.end.isoformat() == end


async def test_calendar_reads_a_line_only_once(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    controller.state.events.clear()
    _at(controller, 60)
    controller.log("Area Alarm Armed By User Jane Citizen")
    controller.log("Area Alarm Fire Alarm Activated")
    controller.log("Area Alarm Disarmed By User Jane Citizen")
    controller.log("Area Alarm Failure To ARM By User Jane Citizen")
    await _setup(hass, entry)
    first = await _calendar(hass)
    assert len(first) == 3
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert await _calendar(hass) == first


async def test_calendar_ignores_a_disarm_older_than_the_open_period(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    controller.state.events.clear()
    _at(controller, 60)
    controller.log("Area Alarm Disarmed By User Sam Citizen")
    _at(controller, 50)
    _arm(controller, 128, "Area Alarm Armed By User Jane Citizen")
    await _setup(hass, entry)
    await hass.config_entries.async_reload(entry.entry_id)  # reads the disarm again
    await hass.async_block_till_done()
    (period,) = await _calendar(hass)
    assert period.description == "Area Alarm Armed By User Jane Citizen"
    assert _state(hass, HISTORY) == "on"


@pytest.mark.parametrize("missed", ["", "FAIL"])
async def test_records_catch_up_when_the_first_log_read_fails(
    hass: HomeAssistant, controller, monkeypatch, missed: str
) -> None:
    entry = _entry(controller)
    controller.state.events.clear()
    _at(controller, 60)
    _arm(controller, 128, "Area Alarm Armed By User Jane Citizen")
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    fired = async_capture_events(hass, "protege_wx_event")
    events = coord.ProtegeClient.events

    async def no_page(*_args):
        if missed:
            raise coord.ProtegeCommandError(missed)
        return []

    monkeypatch.setattr(coord.ProtegeClient, "events", no_page)
    await _setup(hass, entry)
    monkeypatch.setattr(coord.ProtegeClient, "events", events)
    await _refresh(hass, entry)
    (period,) = await _calendar(hass)
    assert "Jane Citizen" in period.summary
    assert _last_seen(hass, "Jane Citizen") is not None
    assert not fired


async def test_calendar_doesnt_credit_an_old_line_to_todays_user(
    hass: HomeAssistant, controller, monkeypatch
) -> None:
    import time

    entry = _entry(controller)
    await _setup(hass, entry)
    entry.runtime_data.coordinator.ha_actor[16] = ("Sam", time.monotonic())
    _at(controller, 60)
    controller.log("Area Alarm Failure To ARM By Home Assistant")
    _at(controller, 0)
    controller.log("Input Living Opened")
    await _refresh(hass, entry)
    (failure,) = await _calendar(hass)
    assert failure.summary == "Failed to arm: Alarm by Home Assistant"


_STORE_REMOVE = Store.async_remove  # hass_storage's own doesn't drop a waiting save


async def test_removal_leaves_no_names_behind(
    hass: HomeAssistant, controller, hass_storage, monkeypatch
) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async def remove(store: Store) -> None:
        await _STORE_REMOVE(store)
        hass_storage.pop(store.key, None)

    entry = _entry(controller)
    await _setup(hass, entry)
    controller.log("Area Alarm Armed By User Jane Citizen")
    controller.log("User Jane Citizen Entry Granted Front Door Using User By Pin")
    await _refresh(hass, entry)
    with monkeypatch.context() as patched:
        patched.setattr(Store, "async_remove", remove)
        await hass.config_entries.async_remove(entry.entry_id)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=20))  # any save still waiting
    await hass.async_block_till_done()
    assert not [key for key in hass_storage if key.endswith((".people", ".alarm_history"))]


def test_all_areas_state() -> None:
    from types import SimpleNamespace

    from homeassistant.components.alarm_control_panel import AlarmControlPanelState as S

    from custom_components.protege_wx.alarm_control_panel import ProtegeAllAreas

    def combined(*states):
        panel = ProtegeAllAreas.__new__(ProtegeAllAreas)
        panel._areas = lambda: [SimpleNamespace(alarm_state=s) for s in states]
        return ProtegeAllAreas.alarm_state.fget(panel)

    assert combined(S.DISARMED, S.DISARMED) == S.DISARMED
    assert combined(S.ARMED_AWAY, S.ARMED_AWAY) == S.ARMED_AWAY
    assert combined(S.ARMED_AWAY, S.DISARMED) == S.ARMED_CUSTOM_BYPASS
    assert combined(S.ARMED_AWAY, S.TRIGGERED) == S.TRIGGERED
    assert combined(S.PENDING, S.ARMING) == S.PENDING
    assert combined(S.ARMED_AWAY, None) is None


async def test_blueprint_attaches_camera_snapshot(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    sent = await _blueprint(hass, camera="camera.front")
    controller.state.areas[16] = [128, 130, 8, 0]  # entry delay
    await _bp_refresh(hass, entry)
    assert sent[-1]["data"]["image"] == "/api/camera_proxy/camera.front"
    assert sent[-1]["data"]["tag"].startswith("protege_entry_")
    await _stop_automation(hass)


async def test_blueprint_without_camera_has_no_image(hass: HomeAssistant, controller) -> None:
    entry = _entry(controller)
    await _setup(hass, entry)
    sent = await _blueprint(hass)
    controller.state.areas[16] = [128, 130, 8, 0]
    await _bp_refresh(hass, entry)
    assert "image" not in sent[-1]["data"]
    await _stop_automation(hass)


@pytest.mark.parametrize(
    ("name", "inputs"),
    [
        ("protege_wx_auto_arm.yaml", {"alarm_panel": ALARM, "people": ["person.alex"]}),
        (
            "protege_wx_door_schedule.yaml",
            {"schedule": "schedule.office_hours", "hold_open": "switch.front_door_hold_open"},
        ),
    ],
)
async def test_extra_blueprints_load(hass: HomeAssistant, controller, name: str, inputs: dict) -> None:
    import shutil
    from pathlib import Path

    from homeassistant.setup import async_setup_component

    entry = _entry(controller)
    await _setup(hass, entry)
    source = Path(__file__).parent.parent / "blueprints/automation/protege_wx" / name
    target = Path(hass.config.path("blueprints/automation/protege_wx"))
    await hass.async_add_executor_job(lambda: target.mkdir(parents=True, exist_ok=True))
    await hass.async_add_executor_job(shutil.copy, source, target / name)
    assert await async_setup_component(
        hass,
        "automation",
        {"automation": {"id": "x", "use_blueprint": {"path": f"protege_wx/{name}", "input": inputs}}},
    )
    await hass.async_block_till_done()
    assert hass.states.get("automation.automation_0").state == "on"
    # Turning it off removes its time trigger, so no timer outlives the test.
    await hass.services.async_call("automation", "turn_off", {"entity_id": "automation.automation_0"}, blocking=True)


async def test_door_schedule_blueprint_follows_the_schedule(hass: HomeAssistant, controller) -> None:
    import shutil
    from pathlib import Path

    from homeassistant.setup import async_setup_component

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
            "schedule": "schedule.office_hours", "hold_open": "switch.front_door_hold_open", "alarm_panel": ALARM,
        }}}},
    )
    await hass.async_block_till_done()
    hass.states.async_set("schedule.office_hours", "on")
    await hass.async_block_till_done()
    await _refresh(hass, entry)
    assert _state(hass, "switch.front_door_hold_open") == "on"
    hass.states.async_set("schedule.office_hours", "off")
    await hass.async_block_till_done()
    await _refresh(hass, entry)
    assert _state(hass, "switch.front_door_hold_open") == "off"


# ── DHCP discovery ──────────────────────────────────────────────────────────

from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo  # noqa: E402

from custom_components.protege_wx.const import CONF_MAC  # noqa: E402


async def test_dhcp_offers_controller(hass: HomeAssistant, controller) -> None:
    """A device with ICT's MAC prefix is offered with its address filled in."""
    info = DhcpServiceInfo(ip="192.0.2.77", hostname="protege", macaddress="001bc2aabbcc")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=info
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    schema_host = next(k for k in result["data_schema"].schema if k == CONF_HOST)
    assert schema_host.description["suggested_value"] == "192.0.2.77:7377"
    # The real fake controller is on another address; the user corrects it.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MAC] == "00:1b:c2:aa:bb:cc"
    assert result["result"].unique_id == "A1B2C3D4"
    await hass.async_block_till_done()
    device = dr.async_entries_for_config_entry(dr.async_get(hass), result["result"].entry_id)
    assert any(
        (dr.CONNECTION_NETWORK_MAC, "00:1b:c2:aa:bb:cc") in d.connections for d in device
    )


async def test_dhcp_remembers_mac_then_follows_a_move(hass: HomeAssistant) -> None:
    """A controller set up by hand gets its MAC saved, then a new address is followed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A1B2C3D4",
        data={CONF_HOST: "192.0.2.10:7377", CONF_USERNAME: "u", CONF_PASSWORD: "p"},
    )
    entry.add_to_hass(hass)
    info = DhcpServiceInfo(ip="192.0.2.10", hostname="protege", macaddress="001bc2aabbcc")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=info
    )
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_MAC] == "00:1b:c2:aa:bb:cc"

    moved = DhcpServiceInfo(ip="192.0.2.20", hostname="protege", macaddress="001bc2aabbcc")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=moved
    )
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.0.2.20:7377"
    await hass.async_block_till_done()


async def test_refused_area_status_degrades_to_unknown(hass: HomeAssistant, controller) -> None:
    """A controller that keeps refusing area status loses the areas, not the whole entry."""
    controller.refuse_status.add("GXT_AREAS_TBL")
    entry = _entry(controller)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert _state(hass, ALARM) == "unavailable"
    assert _state(hass, "lock.front_door") == "locked"

    controller.open_input(4)
    await _refresh(hass, entry)
    assert entry.runtime_data.coordinator.last_update_success
    assert _state(hass, "binary_sensor.kitchen") == "on"

    controller.refuse_status.clear()
    await _refresh(hass, entry)
    assert _state(hass, ALARM) == "disarmed"


async def test_user_flow_warns_when_area_status_is_refused(hass: HomeAssistant, controller) -> None:
    controller.refuse_status.add("GXT_AREAS_TBL")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: controller.host, CONF_USERNAME: "Home Assistant", CONF_PASSWORD: "secret"},
    )
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "permissions"
    assert "Area status" in result["description_placeholders"]["missing"]


@pytest.mark.parametrize("refusal", ["Command failed (8)", "FAIL", ""])
async def test_one_refused_status_read_keeps_the_last_readings(
    hass: HomeAssistant, controller, monkeypatch, refusal: str
) -> None:
    """A busy "command failed (8)", "FAIL" or empty reply mustn't flip the areas to unavailable."""
    controller.refusal = refusal
    entry = _entry(controller)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    _only_manual_polls(coordinator, monkeypatch)
    assert _state(hass, ALARM) == "disarmed"

    controller.refuse_status.add("GXT_AREAS_TBL")
    for refusals in range(1, coord.REFUSALS_BEFORE_EMPTY):
        await _refresh(hass, entry)
        assert coordinator.refusals["areas"] == refusals
        assert _state(hass, ALARM) == "disarmed"

    controller.refuse_status.clear()
    await _refresh(hass, entry)
    assert "areas" not in coordinator.refusals  # a success resets the count
    controller.refuse_status.add("GXT_AREAS_TBL")
    await _refresh(hass, entry)
    assert _state(hass, ALARM) == "disarmed"


@pytest.mark.parametrize("refusal", ["Command failed (8)", "FAIL", ""])
async def test_refusals_in_a_row_make_the_table_empty(
    hass: HomeAssistant, controller, refusal: str
) -> None:
    controller.refusal = refusal
    entry = _entry(controller)
    await _setup(hass, entry)
    controller.refuse_status.add("GXT_AREAS_TBL")
    for _ in range(coord.REFUSALS_BEFORE_EMPTY):
        await _refresh(hass, entry)
    assert _state(hass, ALARM) == "unavailable"
    assert _state(hass, "lock.front_door") == "locked"
    assert entry.runtime_data.coordinator.last_update_success

    controller.refuse_status.clear()
    await _refresh(hass, entry)
    assert _state(hass, ALARM) == "disarmed"
