"""Ledger-backed lifetime meters and local-calendar diagnostics."""

from datetime import datetime, timezone

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.entity import DeviceInfo

from ..const import DOMAIN
from .usage import METHOD

# Only lifetime totals participate in long-term statistics. This avoids
# interpreting local midnight as a negative correction on a monetary sensor.
TOTALS = {
    "attempts": ("Analysis Attempts", "attempts"),
    "unmetered": ("Attempts Without Usage", "attempts"),
    "image_tokens": ("Image Tokens", "tokens"),
    "text_tokens": ("Prompt Text Tokens", "tokens"),
    "input_tokens": ("Input Tokens", "tokens"),
    "cached_tokens": ("Reported Cached Input Tokens", "tokens"),
    "thinking_tokens": ("Thinking Tokens", "tokens"),
    "output_tokens": ("Visible Output Tokens", "tokens"),
    "tokens": ("Total Tokens", "tokens"),
    "cost": ("Estimated Cost", "USD"),
    "failed": ("Failed or Unresolved Analyses", "captures"),
    "expired": ("Expired Analyses", "captures"),
}
CURRENT = {
    "today": ("Attempts Today", "attempts"),
    "remaining": ("Remaining Today", "attempts"),
    "tokens_today": ("Tokens Today", "tokens"),
    "cost_today": ("Estimated Cost Today", "USD"),
    "cost_month": ("Estimated Cost This Month", "USD"),
    "queued": ("Queue Depth", "captures"),
    "status": ("Analysis Status", None),
    "last_person": ("Last Person Detection", None),
    "last_animal": ("Last Animal Detection", None),
}


def meters(coordinator):
    """Account totals are registered once, even without a currently visible camera."""
    for key in (
        *TOTALS,
        "today",
        "remaining",
        "tokens_today",
        "cost_today",
        "cost_month",
        "queued",
        "status",
    ):
        yield Meter(coordinator, key)


def camera_meters(coordinator, pdi, camera):
    """Per-camera statistics for a discovered and approved camera."""
    for key in ("last_person", "last_animal", "attempts", "tokens", "cost"):
        yield Meter(coordinator, key, pdi, camera)


class Meter(SensorEntity):
    _attr_should_poll = False

    def __init__(self, coordinator, key, pdi=None, camera=None):
        self.worker = coordinator.analysis
        self.key = key
        self.device = str(camera["id"]) if camera else None
        account = coordinator.entry.entry_id
        label, unit = (TOTALS if key in TOTALS else CURRENT)[key]
        self._attr_native_unit_of_measurement = unit
        prefix = "Trail Camera"
        identifier = account
        if camera:
            prefix = camera["name"]
            identifier = f"{account}_{pdi}"
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, identifier)}, name=prefix)
            self._attr_entity_registry_enabled_default = key.startswith("last_")
        self._attr_unique_id = f"{identifier}_analysis_{key}"
        self._attr_name = f"{prefix} {label}"
        if key in TOTALS:
            self._attr_state_class = SensorStateClass.TOTAL
        if unit == "USD":
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_suggested_display_precision = 6
        elif key.startswith("last_"):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        if unit in ("USD", "tokens"):
            self._attr_extra_state_attributes = {
                "accounting_method": METHOD,
                "coverage": "Google counts only. Missing usage is excluded.",
            }

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.worker.listeners.add(self.async_write_ha_state)
        self.async_on_remove(lambda: self.worker.listeners.discard(self.async_write_ha_state))

    @property
    def native_value(self):
        if self.key == "status":
            return self.worker.status
        values = self.worker.values
        if not values:
            return None
        if self.device:
            values = values["cameras"].get(self.device, {})
        if self.key.startswith("last_"):
            stamp = values.get(self.key)
            return datetime.fromtimestamp(stamp, timezone.utc) if stamp is not None else None
        if (
            self.key in ("cost_today", "tokens_today")
            and values["today"]
            and not values["metered_today"]
        ):
            return None
        if self.key == "cost_month" and values["attempted_month"] and not values["metered_month"]:
            return None
        if (
            self.key in ("tokens", "input_tokens", "output_tokens", "thinking_tokens", "cost")
            and values.get("attempts")
            and values["attempts"] == values.get("unmetered")
        ):
            return None
        return values.get(self.key, 0)
