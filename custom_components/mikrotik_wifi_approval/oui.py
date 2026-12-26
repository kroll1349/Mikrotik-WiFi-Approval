"""Best-effort vendor (manufacturer) lookup from a MAC address' OUI.

Rather than bundling a static copy of the IEEE OUI registry (30k+
entries, several MB, and stale the day after it's embedded), this
calls the free api.macvendors.com lookup service and caches results
in memory for the lifetime of the HA process. A lookup failure (rate
limit, network error, unknown OUI) is never fatal - it just means no
vendor name gets shown, same as if this feature didn't exist.

Privacy: only the OUI prefix (first three octets, "AA:BB:CC") is sent to
the external service, never the full MAC address of the device.
"""

from __future__ import annotations

import logging
import time

import aiohttp

_LOGGER = logging.getLogger(__name__)

# How long a lookup result is remembered, depending on the outcome:
# a vendor name is stable, "unknown OUI" rarely changes, while errors
# (no internet, rate limit) are retried fairly soon - but not on every
# poll cycle, which would stall the coordinator for the request timeout
# each time while the internet connection is down.
_TTL_FOUND = 7 * 24 * 3600
_TTL_UNKNOWN = 24 * 3600
_TTL_ERROR = 10 * 60

# Cached by OUI prefix ("AA:BB:CC"): value is (vendor | None, expiry).
_CACHE: dict[str, tuple[str | None, float]] = {}


def is_randomized_mac(mac: str) -> bool:
    """Return True if the MAC has the 'locally administered' bit set.

    This is the standard signature of a privacy/random WiFi MAC (iOS,
    modern Android). The real hardware OUI is deliberately hidden in
    this case, so a vendor lookup would be meaningless (or actively
    misleading) - always skip it.
    """

    try:
        first_octet = int(mac.split(":")[0], 16)
    except (ValueError, IndexError):
        return False

    return bool(first_octet & 0x02)


async def lookup_vendor(
    session: aiohttp.ClientSession,
    mac: str,
) -> str | None:
    """Look up the manufacturer for a MAC address. Returns None on any
    failure or if the MAC is a randomized/private address.
    """

    if not mac or is_randomized_mac(mac):
        return None

    prefix = mac.upper()[:8]  # "AA:BB:CC"
    now = time.monotonic()

    cached = _CACHE.get(prefix)

    if cached is not None and cached[1] > now:
        return cached[0]

    try:
        async with session.get(
            f"https://api.macvendors.com/{prefix}",
            timeout=aiohttp.ClientTimeout(total=3),
        ) as resp:
            if resp.status == 200:
                vendor = (await resp.text()).strip() or None
                _CACHE[prefix] = (vendor, now + _TTL_FOUND)
                return vendor

            # 404 = OUI not in their database; anything else (429 rate
            # limited, 5xx) is treated as a temporary error.
            ttl = _TTL_UNKNOWN if resp.status == 404 else _TTL_ERROR
            _CACHE[prefix] = (None, now + ttl)
            return None
    except Exception as err:  # noqa: BLE001
        _CACHE[prefix] = (None, now + _TTL_ERROR)
        _LOGGER.debug("Vendor lookup failed for %s: %s", prefix, err)
        return None
