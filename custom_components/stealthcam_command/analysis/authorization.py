"""Bind consent to one generation of the account's Gemini credential."""

import re
from collections.abc import Mapping

from ..const import (
    CONF_EMAIL,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_KEY_ID,
    CONF_PASSWORD,
    DOMAIN,
)
from .observation import MODEL


def resembles_key(value):
    """Catch recognizable Google keys pasted into a non-key field."""
    return bool(re.search(r"(?:AIza|AQ\.)[a-zA-Z0-9_.-]{20,}", value))


def _contains(value, credential):
    """Match complete credentials and prevent embedding long ones in other text."""
    credential = credential.strip().casefold()
    value = value.strip().casefold()
    return bool(credential) and (
        value == credential or (len(credential) >= 8 and credential in value)
    )


def valid_key(key, data):
    """Reject unsafe headers and credential mix-ups before contacting either service."""
    return (
        isinstance(key, str)
        and 16 <= len(key) <= 1024
        and key.isascii()
        and key.isprintable()
        and " " not in key
        and "@" not in key
        and all(
            not _contains(key, value) and not _contains(value, key)
            for value in (data[CONF_EMAIL], data[CONF_PASSWORD])
        )
    )


def valid_regions(data, settings):
    """Check every value that could reach prompt text, confirmation or archive metadata."""
    overrides = settings.get("regions", {})
    if not isinstance(overrides, Mapping):
        return False
    for region in (settings.get("region", ""), *overrides.values()):
        if (
            not isinstance(region, str)
            or len(region) > 100
            or resembles_key(region)
            or any(
                _contains(region, data.get(field, ""))
                for field in (CONF_EMAIL, CONF_PASSWORD, CONF_GEMINI_API_KEY)
            )
        ):
            return False
    return True


def destination(entry):
    """Only a random reference, never the API key or its hash, may enter options."""
    if (
        not valid_key(entry.data.get(CONF_GEMINI_API_KEY), entry.data)
        or not entry.data.get(CONF_GEMINI_KEY_ID)
        or not valid_regions(entry.data, entry.options.get("analysis", {}))
    ):
        return None
    return {"model": MODEL, "key_id": entry.data[CONF_GEMINI_KEY_ID]}


def conflict(hass, entry_id, cameras):
    for other in hass.config_entries.async_entries("trail_observer"):
        # Legacy observers can watch the same archive under a different account ID.
        if other.disabled_by is None or other.state.value != "not_loaded":
            return "legacy_active"
    for other in hass.config_entries.async_entries(DOMAIN):
        selected = other.options.get("analysis", {}).get("cameras", {})
        if other.entry_id != entry_id and (
            set(cameras).intersection(selected)
            or set(cameras.values()).intersection(selected.values())
        ):
            return "duplicate_camera"
    return None
