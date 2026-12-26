"""Data update coordinator for MikroTik WiFi Approval."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import MikrotikApiClient
from .const import (
    ATTR_COMMENT,
    ATTR_INTERFACE,
    ATTR_IP,
    ATTR_MAC,
    ATTR_NAME,
    ATTR_VENDOR,
    CATCHALL_COMMENT,
    DOMAIN,
    EVENT_NEW_DEVICE,
)

from .exceptions import ApiError, CannotConnect, InvalidAuth

_LOGGER = logging.getLogger(__name__)

MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")

# Heuristics for recognizing a connection-attempt log line. RouterOS
# wording can differ slightly between firmware versions, so this is
# intentionally loose - if it misses lines on your router, share a
# sample log line so the pattern can be tightened.
ATTEMPT_KEYWORDS = (
    "connection rejected",
    "forbidden by access-list",
)


class MikrotikWifiCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll RouterOS and detect new/unapproved WiFi clients."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: MikrotikApiClient,
        entry: ConfigEntry,
        scan_interval: int,
    ) -> None:
        """Initialize the coordinator."""

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=scan_interval),
        )

        self.api = api

        # Set once the catch-all (strict mode) rule has been seen, so a
        # later disappearance can be reported instead of going unnoticed.
        self._strict_seen = False
        self._strict_alerted = False

        # MAC addresses we have already notified about, so we don't spam
        # the event bus on every poll while a device is still pending
        # (or repeatedly retrying and getting rejected).
        self._known_pending: set[str] = set()

        # Devices that were already connected the first time we polled.
        # These are treated as "already there" and never trigger a
        # notification/pending state - only devices that show up AFTER
        # this baseline is captured count as genuinely new. (Only
        # relevant before strict mode / the catch-all rule is enabled.)
        self._baseline: set[str] | None = None

        # Highest RouterOS log ".id" (hex, monotonically increasing)
        # already processed, so we don't reprocess old log lines.
        self._last_log_id: int = -1

        # RouterOS doesn't track "how long has this wired client been
        # connected" anywhere - the bridge host table only shows current
        # presence, not history. We approximate it ourselves: the first
        # time we see a MAC on a physical ether port, we remember the
        # timestamp; if it later disappears (unplugged) and comes back,
        # the timer restarts.
        self._lan_first_seen: dict[str, Any] = {}

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch registration table, access list, and new log entries."""

        try:
            registration = await self.api.registration_table()
            access_list = await self.api.get_access_list()
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed("Invalid RouterOS credentials") from err
        except (CannotConnect, ApiError) as err:
            raise UpdateFailed(f"RouterOS request failed: {err}") from err

        # DHCP leases + ARP table are only used to extend device_tracker
        # coverage to wired/LAN clients (phones, tablets, laptops) that
        # never touch the WiFi registration-table. They play no role in
        # the approve/reject/strict-mode logic below, which stays
        # WiFi-only on purpose.
        try:
            leases = await self.api.get_leases()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Failed to fetch DHCP leases: %s", err)
            leases = []

        try:
            arp_table = await self.api.get_arp_table()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Failed to fetch ARP table: %s", err)
            arp_table = []

        try:
            bridge_hosts = await self.api.get_bridge_hosts()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Failed to fetch bridge host table: %s", err)
            bridge_hosts = []

        # Track "connected since" for wired clients: remember the first
        # time each MAC is seen on a physical ether port, and forget it
        # again once it's no longer there (so unplug/replug restarts
        # the timer, matching what "connected since" should mean).
        now = dt_util.utcnow()
        currently_wired: set[str] = set()

        for host in bridge_hosts:
            mac_lower = host.get("mac-address", "").lower()
            on_interface = host.get("on-interface", "")

            if not mac_lower or not on_interface.lower().startswith("ether"):
                continue

            currently_wired.add(mac_lower)

            if mac_lower not in self._lan_first_seen:
                self._lan_first_seen[mac_lower] = now

        for mac_lower in list(self._lan_first_seen):
            if mac_lower not in currently_wired:
                del self._lan_first_seen[mac_lower]

        decided_macs = {
            entry.get("mac-address", "").lower()
            for entry in access_list
            if entry.get("mac-address")
        }

        strict_mode = any(
            entry.get("comment") == CATCHALL_COMMENT for entry in access_list
        )

        self._check_catchall_still_present(strict_mode)

        seen_macs: set[str] = {
            entry.get("mac-address", "").lower()
            for entry in registration
            if entry.get("mac-address")
        }

        pending: list[dict[str, Any]] = []

        # --- 1. Devices connected but not yet decided ---

        if strict_mode:
            # Once strict mode is on, the access-list is the ONLY source
            # of truth. The pre-strict-mode "baseline" (whatever was
            # connected before strict mode existed) no longer grants a
            # free pass - otherwise a device that happened to be
            # connected during an integration reload would be exempted
            # forever, even after being removed and reconnecting.
            for entry in registration:
                mac = entry.get("mac-address", "")

                if not mac:
                    continue

                mac_lower = mac.lower()

                if mac_lower in decided_macs:
                    continue

                await self._notify_pending(
                    pending,
                    mac=mac,
                    interface=entry.get("interface"),
                    ip=entry.get("last-ip"),
                    comment=entry.get("comment", ""),
                )

                # Backstop: on some RouterOS/wifi-qcom firmware, the
                # access-list reject rule doesn't reliably block every
                # connection attempt (a known quirk - the device can
                # slip through on a retry). Actively kick anything
                # that isn't approved, every poll cycle, so it never
                # stays connected for more than ~DEFAULT_SCAN_INTERVAL
                # seconds while undecided.
                try:
                    await self.api.disconnect(mac)
                except Exception as err:  # noqa: BLE001
                    # Already gone by the time we tried, or a
                    # transient API error - the next poll will try
                    # again if it's still there.
                    _LOGGER.debug("Could not disconnect %s: %s", mac, err)
        elif self._baseline is None:
            # First poll ever, strict mode not enabled yet: everything
            # currently connected is considered "already known", not a
            # pending approval. This is purely informational until you
            # run enable_strict_mode.
            self._baseline = set(seen_macs)
        else:
            for entry in registration:
                mac = entry.get("mac-address", "")

                if not mac:
                    continue

                mac_lower = mac.lower()

                if mac_lower in decided_macs or mac_lower in self._baseline:
                    continue

                await self._notify_pending(
                    pending,
                    mac=mac,
                    interface=entry.get("interface"),
                    ip=entry.get("last-ip"),
                    comment=entry.get("comment", ""),
                )

        # --- 2. Blocked attempts, detected via the router log ---

        if strict_mode:
            try:
                log_entries = await self.api.get_logs()
                _LOGGER.debug("Fetched %d log entries", len(log_entries))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to fetch RouterOS logs: %s", err)
                log_entries = []

            seen_in_log: set[str] = set()

            for entry in log_entries:
                message = entry.get("message", "")

                if not any(kw in message.lower() for kw in ATTEMPT_KEYWORDS):
                    continue

                match = MAC_RE.search(message)

                if not match:
                    continue

                mac = match.group(1)
                mac_lower = mac.lower()

                if mac_lower in decided_macs or mac_lower in seen_in_log:
                    continue

                seen_in_log.add(mac_lower)

                await self._notify_pending(
                    pending, mac=mac, interface=None, ip=None, comment=""
                )

        # A MAC that has been decided (approved/rejected) no longer
        # needs to be remembered - if it's later removed from the
        # access-list and tries again, it should notify again.
        self._known_pending -= decided_macs

        return {
            "pending": pending,
            "registration": registration,
            "access_list": access_list,
            "strict_mode": strict_mode,
            "leases": leases,
            "arp": arp_table,
            "bridge_hosts": bridge_hosts,
            "lan_first_seen": {
                mac: ts.isoformat() for mac, ts in self._lan_first_seen.items()
            },
        }

    def _check_catchall_still_present(self, strict_mode: bool) -> None:
        """Warn if strict mode was on and the catch-all rule vanished.

        Without the catch-all rule the router accepts every device that
        knows the WiFi password. The rule can disappear if it is deleted
        by hand or an API call fails half-way, and nothing else would
        tell you. Strict mode is NOT re-enabled automatically, because
        removing the rule by hand is also the (only) way to turn strict
        mode off on purpose.
        """

        if strict_mode:
            self._strict_seen = True
            self._strict_alerted = False
            return

        if not self._strict_seen or self._strict_alerted:
            return

        self._strict_alerted = True

        _LOGGER.warning(
            "Catch-all reject rule is missing on %s - strict mode is OFF",
            self.api._base_url,  # noqa: SLF001
        )

        persistent_notification.async_create(
            self.hass,
            "The catch-all reject rule (comment `ha_catchall_reject`) is "
            "no longer in the WiFi access list, so unapproved devices are "
            "not blocked any more. If this was not intentional, run the "
            "`mikrotik_wifi_approval.enable_strict_mode` action.",
            title="MikroTik WiFi Approval: strict mode is off",
            notification_id=f"{DOMAIN}_catchall_missing_{id(self)}",
        )

    async def _notify_pending(
        self,
        pending: list[dict[str, Any]],
        *,
        mac: str,
        interface: str | None,
        ip: str | None,
        comment: str,
    ) -> None:
        """Add a device to the pending list and fire the event once."""

        mac_lower = mac.lower()
        vendor = await self.api.lookup_vendor(mac)

        pending.append(
            {
                ATTR_MAC: mac,
                ATTR_INTERFACE: interface,
                ATTR_NAME: comment or interface or mac,
                ATTR_VENDOR: vendor,
            }
        )

        if mac_lower in self._known_pending:
            return

        self._known_pending.add(mac_lower)

        self.hass.bus.async_fire(
            EVENT_NEW_DEVICE,
            {
                ATTR_MAC: mac,
                ATTR_INTERFACE: interface,
                ATTR_IP: ip,
                ATTR_COMMENT: comment,
                ATTR_VENDOR: vendor,
            },
        )
