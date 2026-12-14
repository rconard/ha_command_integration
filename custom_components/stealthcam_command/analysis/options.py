"""Explicit opt-in. No preview or settings operation calls the AI provider."""

import sqlite3
import uuid
from datetime import UTC, datetime

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from . import ledger
from .authorization import conflict, destination, valid_regions


def choices(labels):
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[selector.SelectOptionDict(value=k, label=v) for k, v in labels.items()],
            multiple=True,
            mode=selector.SelectSelectorMode.LIST,
        )
    )


class Options(getattr(config_entries, "OptionsFlowWithReload", config_entries.OptionsFlow)):
    def __init__(self, entry):
        self._account = entry
        self.previous = entry.options.get("analysis", {})

    async def async_step_init(self, user_input=None):
        if user_input is not None:
            if not user_input["enabled"]:
                options = dict(self._account.options)
                options.pop("analysis", None)
                return self.async_create_entry(title="", data=options)
            if not hasattr(config_entries, "OptionsFlowWithReload"):
                return self.async_abort(reason="unsupported")
            if not valid_regions(self._account.data, self.previous):
                return self.async_abort(reason="invalid_region")
            self.approved = destination(self._account)
            if not self.approved:
                return self.async_abort(reason="missing_key")
            self.coord = getattr(self._account, "runtime_data", None)
            if not self.coord or not self.coord.cache_dir or not self.coord.data:
                return self.async_abort(reason="no_archive")
            self.devices = {str(p): str(c["id"]) for p, c in self.coord.data.items() if c.get("id")}
            if not self.devices or len(set(self.devices.values())) != len(self.devices):
                return self.async_abort(reason="no_archive")
            return await self.async_step_select()
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Required("enabled", default=bool(self.previous)): bool}),
        )

    async def async_step_select(self, user_input=None):
        previous = self.previous
        if not valid_regions(self._account.data, previous):
            return self.async_abort(reason="invalid_region")
        errors = {}
        if user_input is not None:
            cameras = {p: self.devices[p] for p in user_input["cameras"] if p in self.devices}
            reason = conflict(self.hass, self._account.entry_id, cameras)
            if reason:
                errors["base"] = reason
            elif not cameras or not user_input["kinds"]:
                errors["base"] = "empty"
            elif not valid_regions(self._account.data, user_input):
                errors["base"] = "invalid_region"
            else:
                self.selected = {
                    "destination": self.approved,
                    "cameras": cameras,
                    "kinds": sorted(user_input["kinds"]),
                    "region": user_input.get("region", "").strip(),
                    "limit": int(user_input["limit"]),
                    "regions": {},
                }
                if user_input.get("overrides"):
                    return await self.async_step_regions()
                return await self.async_step_confirm()
        labels = {
            str(p): f"{c['name']} ({c['id']})"
            for p, c in self.coord.data.items()
            if str(p) in self.devices
        }
        kinds = {"photos": "Single photos", "previews": "Three-frame video previews"}
        selected = [p for p, d in previous.get("cameras", {}).items() if self.devices.get(p) == d]
        return self.async_show_form(
            step_id="select",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("cameras", default=selected): choices(labels),
                    vol.Required("kinds", default=previous.get("kinds", list(kinds))): choices(
                        kinds
                    ),
                    vol.Optional("region", default=previous.get("region", "")): vol.All(
                        str, vol.Length(max=100)
                    ),
                    vol.Required("overrides", default=bool(previous.get("regions"))): bool,
                    vol.Required("limit", default=previous.get("limit", 50)): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=10000)
                    ),
                }
            ),
        )

    async def async_step_regions(self, user_input=None):
        if not valid_regions(self._account.data, self.previous):
            return self.async_abort(reason="invalid_region")
        errors = {}
        if user_input is not None:
            regions = {
                d: user_input[d].strip()
                for d in self.selected["cameras"].values()
                if user_input.get(d, "").strip()
            }
            if valid_regions(self._account.data, {"regions": regions}):
                self.selected["regions"] = regions
                return await self.async_step_confirm()
            errors["base"] = "invalid_region"
        return self.async_show_form(
            step_id="regions",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional(d, default=self.previous.get("regions", {}).get(d, "")): vol.All(
                        str, vol.Length(max=100)
                    )
                    for d in self.selected["cameras"].values()
                }
            ),
        )

    async def async_step_confirm(self, user_input=None):
        cfg = self.selected
        if self._account.options.get("analysis", {}) != self.previous:
            return self.async_abort(reason="settings_changed")
        if not valid_regions(self._account.data, cfg):
            return self.async_abort(reason="invalid_region")
        if destination(self._account) != self.approved:
            return self.async_abort(reason="missing_key")
        reason = conflict(self.hass, self._account.entry_id, cfg["cameras"])
        if reason:
            return self.async_abort(reason=reason)
        if user_input and user_input["consent"]:
            options = dict(self._account.options)
            try:
                token = await self.hass.async_add_executor_job(
                    ledger.initialize,
                    self.coord.video_state.with_suffix(".sqlite3"),
                    options.get("analysis_ledger"),
                )
            except (OSError, sqlite3.Error, ValueError):
                return self.async_abort(reason="no_archive")
            # Key rotation or revocation can overlap the disk operation.
            if destination(self._account) != self.approved or self._account.options != options:
                return self.async_abort(reason="settings_changed")
            if not valid_regions(self._account.data, cfg):
                return self.async_abort(reason="invalid_region")
            same = all(
                self.previous.get(k) == cfg[k]
                for k in ("destination", "cameras", "kinds", "region", "regions")
            )
            cfg.update(
                ledger=token,
                since=self.previous["since"] if same else datetime.now(UTC).timestamp(),
                window=self.previous["window"] if same else uuid.uuid4().hex,
                zone=self.hass.config.time_zone,
            )
            return self.async_create_entry(
                title="", data={**options, "analysis": cfg, "analysis_ledger": token}
            )
        camera_list = ", ".join(
            f"{d} ({cfg['regions'].get(d, cfg['region']) or 'no region'})"
            for d in cfg["cameras"].values()
        )
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={
                "cameras": camera_list,
                "kinds": ", ".join(cfg["kinds"]),
                "limit": str(cfg["limit"]),
            },
            errors={"base": "consent"} if user_input else {},
            data_schema=vol.Schema({vol.Required("consent", default=False): bool}),
        )
