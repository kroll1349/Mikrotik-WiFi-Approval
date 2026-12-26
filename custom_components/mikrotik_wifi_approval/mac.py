"""MAC address and free-text validation for the services."""

from __future__ import annotations

import re

import voluptuous as vol

_COLON_OR_DASH = re.compile(r"^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")
_PLAIN = re.compile(r"^[0-9A-Fa-f]{12}$")

MAX_COMMENT_LENGTH = 255


def normalize_mac(value) -> str:
    """Validate a MAC address and return it as upper-case 'AA:BB:CC:DD:EE:FF'.

    Accepts ``AA:BB:CC:DD:EE:FF``, ``aa-bb-cc-dd-ee-ff`` and
    ``aabbccddeeff``. Rejects everything else, plus addresses that can
    never belong to a single client (multicast/broadcast bit set) and the
    all-zero address, so a typo cannot create a meaningless or
    over-broad access-list rule.
    """

    if not isinstance(value, str):
        raise vol.Invalid("MAC address must be a string")

    text = value.strip()

    if _PLAIN.match(text):
        parts = [text[i : i + 2] for i in range(0, 12, 2)]
    elif _COLON_OR_DASH.match(text):
        parts = re.split(r"[:-]", text)
    else:
        raise vol.Invalid(f"Invalid MAC address: {value!r}")

    if int(parts[0], 16) & 0x01:
        raise vol.Invalid(
            f"{value!r} is a multicast/broadcast address, not a device"
        )

    mac = ":".join(parts).upper()

    if mac == "00:00:00:00:00:00":
        raise vol.Invalid("The all-zero MAC address is not allowed")

    return mac


def clean_comment(value) -> str:
    """Strip control characters and limit the length of a free-text comment."""

    if value is None:
        return ""

    if not isinstance(value, str):
        raise vol.Invalid("Comment must be a string")

    text = "".join(ch for ch in value if ch.isprintable()).strip()

    if len(text) > MAX_COMMENT_LENGTH:
        raise vol.Invalid(f"Comment is longer than {MAX_COMMENT_LENGTH} characters")

    return text
