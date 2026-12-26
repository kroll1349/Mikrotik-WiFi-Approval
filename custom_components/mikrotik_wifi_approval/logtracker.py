"""Tracks connection attempts that were rejected by the access list.

A rejected device never reaches the registration-table, so the only trace
is a router log line. The router log is a ring buffer that the integration
reads on every poll; without bookkeeping every old line would be
re-processed forever and a device that gave up would stay "pending" for as
long as its line remained in the buffer.

This tracker
  * only processes log lines newer than the last one already seen (by the
    monotonically increasing hexadecimal ``.id``),
  * skips the history that was already in the buffer when it first looked
    (so a Home Assistant restart does not re-announce old attempts),
  * lets a device expire from the pending list when it has not tried again
    for ``ttl`` seconds - a device that keeps retrying is refreshed by each
    new log line and stays pending.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from typing import Any

MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")

# RouterOS wording can differ slightly between firmware versions, so this
# is intentionally loose - if it misses lines on your router, share a
# sample log line so the pattern can be tightened.
ATTEMPT_KEYWORDS = (
    "connection rejected",
    "forbidden by access-list",
)

DEFAULT_TTL = 600.0


def _log_id(raw: Any) -> int:
    """Convert a RouterOS '.id' such as '*1A2B' to an int (-1 if unusable)."""

    try:
        return int(str(raw).lstrip("*"), 16)
    except ValueError:
        return -1


class RejectedAttemptTracker:
    """Remember recently rejected MAC addresses from the router log."""

    def __init__(
        self,
        ttl: float = DEFAULT_TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._last_id = -1
        # mac (lower case) -> (mac as logged, time of the latest attempt)
        self._seen: dict[str, tuple[str, float]] = {}

    def reset(self) -> None:
        """Forget everything (for example when strict mode is switched off)."""

        self._last_id = -1
        self._seen.clear()

    def poll(
        self,
        entries: Iterable[dict[str, Any]],
        decided: set[str],
    ) -> tuple[list[str], list[str]]:
        """Process a fresh copy of the log.

        Returns ``(active, expired)``: the MACs that are still pending
        (as logged by the router) and the lower-case MACs that just
        expired because they stopped trying.
        """

        entries = list(entries)
        ids = [_log_id(e.get(".id")) for e in entries]
        newest = max(ids, default=-1)
        now = self._clock()

        if self._last_id < 0 and newest >= 0:
            # First look at the log: everything in it is history.
            self._last_id = newest
        else:
            if newest >= 0 and newest < self._last_id:
                # The ids went backwards: the router was rebooted or the
                # log was cleared, so this is a fresh buffer.
                self._last_id = -1

            for entry, entry_id in zip(entries, ids):
                if entry_id <= self._last_id:
                    continue

                message = entry.get("message", "")

                if not any(kw in message.lower() for kw in ATTEMPT_KEYWORDS):
                    continue

                match = MAC_RE.search(message)

                if match:
                    mac = match.group(1)
                    self._seen[mac.lower()] = (mac, now)

            self._last_id = max(self._last_id, newest)

        active: list[str] = []
        expired: list[str] = []

        for mac_lower, (mac, last_attempt) in list(self._seen.items()):
            if mac_lower in decided:
                del self._seen[mac_lower]
            elif now - last_attempt > self._ttl:
                del self._seen[mac_lower]
                expired.append(mac_lower)
            else:
                active.append(mac)

        return active, expired
