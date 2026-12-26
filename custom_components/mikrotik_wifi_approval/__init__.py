"""The MikroTik WiFi Approval integration."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service

from .api import MikrotikApiClient
from .const import (
    ATTR_COMMENT,
    ATTR_MAC,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USE_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USE_SSL,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
    SERVICE_APPROVE,
    SERVICE_APPROVE_ALL_CURRENT,
    SERVICE_DISCONNECT,
    SERVICE_ENABLE_STRICT_MODE,
    SERVICE_MAKE_STATIC,
    SERVICE_REJECT,
)
from .coordinator import MikrotikWifiCoordinator
from .exceptions import ApiError
from .mac import clean_comment, normalize_mac

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

SERVICES = (
    SERVICE_APPROVE,
    SERVICE_REJECT,
    SERVICE_DISCONNECT,
    SERVICE_MAKE_STATIC,
    SERVICE_APPROVE_ALL_CURRENT,
    SERVICE_ENABLE_STRICT_MODE,
)

SERVICE_MAC_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_MAC): normalize_mac,
        vol.Optional(ATTR_COMMENT, default=""): clean_comment,
    }
)

SERVICE_MAC_ONLY_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_MAC): normalize_mac,
    }
)


def _option(entry: ConfigEntry, key: str, default):
    """Return a setting, preferring options over the initial entry data."""

    return entry.options.get(key, entry.data.get(key, default))


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the integration from YAML."""
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Set up a config entry."""

    session = async_get_clientsession(hass)

    api = MikrotikApiClient(
        host=entry.data[CONF_HOST],
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        session=session,
        use_ssl=_option(entry, CONF_USE_SSL, DEFAULT_USE_SSL),
        verify_ssl=_option(entry, CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL),
    )

    coordinator = MikrotikWifiCoordinator(
        hass,
        api,
        entry,
        int(_option(entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
    )

    try:
        await api.ensure_logging_rule()
    except Exception as err:  # noqa: BLE001
        # Non-fatal: strict-mode log-based detection just won't work
        # until the logging rule can be created (e.g. permissions).
        _LOGGER.debug("Could not ensure the WiFi logging rule: %s", err)

    # Raises ConfigEntryAuthFailed (starts the re-authentication flow) on
    # bad credentials and ConfigEntryNotReady when the router is unreachable.
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(
        entry,
        PLATFORMS,
    )

    _async_register_services(hass)

    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Unload a config entry."""

    unload_ok = await hass.config_entries.async_unload_platforms(
        entry,
        PLATFORMS,
    )

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

        if not hass.data[DOMAIN]:
            for service in SERVICES:
                hass.services.async_remove(DOMAIN, service)

    return unload_ok


def _get_all_apis(hass: HomeAssistant) -> list[MikrotikApiClient]:
    """Return the API clients of every configured entry (AX2, AC2, ...).

    With more than one router/AP configured, a MAC that's currently
    associated to one won't exist on the other's registration-table -
    calling an action against the wrong one fails even though the
    device is perfectly reachable on a sibling router.
    """

    coordinators = list(hass.data.get(DOMAIN, {}).values())

    if not coordinators:
        raise ApiError("No MikroTik WiFi Approval config entry is set up")

    return [c.api for c in coordinators]


def _async_register_services(hass: HomeAssistant) -> None:
    """Register the approve/reject/disconnect/make_static services.

    These change who may join the WiFi, so they are registered as
    admin-only services: a call made on behalf of a non-administrator
    user (for example from a dashboard button) is refused. Automations
    and scripts are not tied to a user and keep working.
    """

    if hass.services.has_service(DOMAIN, SERVICE_APPROVE):
        return

    async def handle_approve(call: ServiceCall) -> None:
        # Apply to every router - a device can roam between AX2 and AC2,
        # so the approval has to exist everywhere, not on just one.
        errors: list[str] = []
        for api in _get_all_apis(hass):
            try:
                await api.approve(call.data[ATTR_MAC], call.data.get(ATTR_COMMENT, ""))
            except Exception as err:  # noqa: BLE001
                errors.append(str(err))

        if errors and len(errors) == len(_get_all_apis(hass)):
            raise ApiError("; ".join(errors))

    async def handle_reject(call: ServiceCall) -> None:
        errors: list[str] = []
        for api in _get_all_apis(hass):
            try:
                await api.reject(call.data[ATTR_MAC], call.data.get(ATTR_COMMENT, ""))
            except Exception as err:  # noqa: BLE001
                errors.append(str(err))

        if errors and len(errors) == len(_get_all_apis(hass)):
            raise ApiError("; ".join(errors))

    async def handle_disconnect(call: ServiceCall) -> None:
        # Only the router the device is actually connected to has an
        # active registration-table entry - try them in turn.
        last_error: Exception | None = None
        for api in _get_all_apis(hass):
            try:
                await api.disconnect(call.data[ATTR_MAC])
                return
            except ApiError as err:
                last_error = err
                continue

        if last_error is not None:
            raise last_error

    async def handle_make_static(call: ServiceCall) -> None:
        for api in _get_all_apis(hass):
            lease = await api.find_lease_by_mac(call.data[ATTR_MAC])
            if lease is not None:
                await api.make_static(lease[".id"])
                return

        raise ApiError(f"No DHCP lease found for {call.data[ATTR_MAC]}")

    async def handle_approve_all_current(call: ServiceCall) -> None:
        for api in _get_all_apis(hass):
            await api.approve_all_current()

    async def handle_enable_strict_mode(call: ServiceCall) -> None:
        for api in _get_all_apis(hass):
            await api.enable_strict_mode()

    async_register_admin_service(
        hass, DOMAIN, SERVICE_APPROVE, handle_approve, schema=SERVICE_MAC_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_REJECT, handle_reject, schema=SERVICE_MAC_SCHEMA
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DISCONNECT,
        handle_disconnect,
        schema=SERVICE_MAC_ONLY_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_MAKE_STATIC,
        handle_make_static,
        schema=SERVICE_MAC_ONLY_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_APPROVE_ALL_CURRENT,
        handle_approve_all_current,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_ENABLE_STRICT_MODE,
        handle_enable_strict_mode,
    )
