"""Base entity for the ICT Protege WX integration."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aioprotegewx import ProtegeAuthError, ProtegeError
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MAC, DOMAIN, MANUFACTURER
from .coordinator import ProtegeCoordinator


def controller_uid(coordinator: ProtegeCoordinator) -> str:
    """Stable identifier for the controller.

    The config entry's unique ID is the serial number when it could be read at
    setup; otherwise the entry ID is used permanently, so identifiers never
    switch if the operator's permissions change later.
    """
    entry = coordinator.config_entry
    return entry.unique_id or entry.entry_id


def object_identifier(coordinator: ProtegeCoordinator, kind: str, rec_id: int) -> tuple[str, str]:
    """Device-registry identifier of an area, door or input."""
    return (DOMAIN, f"{controller_uid(coordinator)}_{kind}_{rec_id}")


def controller_device(coordinator: ProtegeCoordinator) -> DeviceInfo:
    site = coordinator.site
    mac = coordinator.config_entry.data.get(CONF_MAC)
    return DeviceInfo(
        connections={(CONNECTION_NETWORK_MAC, mac)} if mac else set(),
        identifiers={(DOMAIN, controller_uid(coordinator))},
        name="Protege WX controller",
        manufacturer=MANUFACTURER,
        model=site.model,
        serial_number=site.serial,
        sw_version=site.firmware,
        configuration_url=coordinator.client.url,
    )


def _entity_id_changed_hook(owner: type) -> Callable[[Any, str], None]:
    """A pass-through async_entity_id_changed bound to one class, so each
    class in a hierarchy hands on to the next one up exactly once."""

    @callback
    def async_entity_id_changed(self: Any, old_entity_id: str) -> None:
        parent_hook = getattr(super(owner, self), "async_entity_id_changed", None)
        if parent_hook is not None:
            parent_hook(old_entity_id)

    return async_entity_id_changed


class ProtegeEntity(CoordinatorEntity[ProtegeCoordinator]):
    """An entity attached to the controller or to one area, door or input."""

    _attr_has_entity_name = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Opt every entity class in to in-place entity ID changes.

        From Home Assistant 2026.11 an entity whose ID is renamed is updated in
        place, but only for classes (with their own add/remove hooks) that
        define async_entity_id_changed themselves. Nothing here is keyed on an
        entity's own ID, so a pass-through is all each class needs.
        """
        super().__init_subclass__(**kwargs)
        if "async_entity_id_changed" not in cls.__dict__:
            cls.async_entity_id_changed = _entity_id_changed_hook(cls)  # type: ignore[attr-defined]

    def __init__(
        self,
        coordinator: ProtegeCoordinator,
        kind: str,
        rec_id: int,
        *,
        key: str | None = None,
        own_device: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self.rec_id = rec_id
        uid = controller_uid(coordinator)
        self._attr_unique_id = f"{uid}_{kind}_{rec_id}" + (f"_{key}" if key else "")
        if own_device:
            # The device itself is registered at setup (linked to the
            # controller); here we only point at it.
            self._attr_device_info = DeviceInfo(
                identifiers={object_identifier(coordinator, kind, rec_id)}
            )
        else:
            self._attr_device_info = controller_device(coordinator)

    async def _send(self, action: Awaitable[None]) -> None:
        """Run a control command, translating failures for the user."""
        try:
            await action
        except ProtegeAuthError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except ProtegeError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def _command(
        self, action: Awaitable[None], done: Callable[[], None] | None = None
    ) -> None:
        """Run a control command, then re-read status straight away. ``done`` is
        called as soon as the command has run, before the (slower) re-read."""
        await self._send(action)
        if done:
            done()
        await self.coordinator.async_refresh_all()
