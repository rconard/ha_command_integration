"""Pair a camera account and, optionally, a dedicated Gemini credential."""

from __future__ import annotations

import logging
import re
import uuid

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector

from .analysis import gemini
from .analysis.authorization import resembles_key, valid_key
from .analysis.options import Options
from .camera_api.client import TrailCameraAuthError, TrailCameraClient
from .const import (
    CONF_EMAIL,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_KEY_ID,
    CONF_PASSWORD,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_PASSWORD_FIELD = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)
_KEY_FIELD = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.PASSWORD, autocomplete="new-password"
    )
)
STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): cv.string,
        vol.Required(CONF_PASSWORD): _PASSWORD_FIELD,
        vol.Optional(CONF_GEMINI_API_KEY): _KEY_FIELD,
    }
)


def _valid_login(email, password):
    """Keep pasted API keys out of account IDs, titles and camera login requests."""
    return (
        re.fullmatch(r"[^@\s]+@[^@\s]+", email) is not None
        and email.isprintable()
        and bool(password.strip())
        and not resembles_key(email)
        and not resembles_key(password)
    )


async def _check_login(hass, email, password):
    """Keep passwords out of executor callback arguments and tracebacks."""

    def login():
        client = TrailCameraClient(email=email, password=password)
        try:
            client.login()
        finally:
            client.session.close()

    try:
        await hass.async_add_executor_job(login)
    except TrailCameraAuthError:
        return "invalid_auth"
    except Exception:  # noqa: BLE001 - never log provider exceptions verbatim
        _LOGGER.error("Unable to connect to the camera service")
        return "cannot_connect"
    return None


async def _check_key(hass, key):
    try:
        await gemini.validate_key(hass, key)
    except gemini.GeminiError as err:
        if err.code in ("invalid_key", "model_unavailable", "rate_limited"):
            return err.code
        return "google_unavailable"
    return None


class TrailCameraConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Trail Camera Monitor."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return Options(config_entry)

    async def async_step_user(self, user_input=None) -> config_entries.ConfigFlowResult:
        """Validate the two credentials independently. No analysis consent is implied."""
        errors = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            key = user_input.get(CONF_GEMINI_API_KEY, "").strip()
            data = {CONF_EMAIL: email, CONF_PASSWORD: password}
            if key and not valid_key(key, data):
                errors[CONF_GEMINI_API_KEY] = "invalid_key"
            elif not _valid_login(email, password):
                errors["base"] = "invalid_auth"
            else:
                await self.async_set_unique_id(email.lower())
                self._abort_if_unique_id_configured()
                if error := await _check_login(self.hass, email, password):
                    errors["base"] = error
            if not errors and key:
                if error := await _check_key(self.hass, key):
                    errors[CONF_GEMINI_API_KEY] = error
                else:
                    data[CONF_GEMINI_API_KEY] = key
                    data[CONF_GEMINI_KEY_ID] = uuid.uuid4().hex
            if not errors:
                return self.async_create_entry(title=f"Trail Camera Monitor ({email})", data=data)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def async_step_reauth(self, entry_data) -> config_entries.ConfigFlowResult:
        """Use the account bound to the entry, never credentials from flow input."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None) -> config_entries.ConfigFlowResult:
        """Change only the password, retaining the archive, usage and existing consent."""
        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            email = entry.data[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]
            key = entry.data.get(CONF_GEMINI_API_KEY)
            if not _valid_login(email, password) or (
                key and not valid_key(key, {CONF_EMAIL: email, CONF_PASSWORD: password})
            ):
                errors["base"] = "invalid_auth"
            else:
                await self.async_set_unique_id(email.lower())
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                if error := await _check_login(self.hass, email, password):
                    errors["base"] = error
                else:
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_PASSWORD: password}
                    )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD_FIELD}),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input=None) -> config_entries.ConfigFlowResult:
        """Add, replace, or explicitly remove a key without changing the vendor login."""
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input is not None:
            key = user_input.get(CONF_GEMINI_API_KEY, "").strip()
            remove = user_input.get("remove_key", False)
            if bool(key) == remove:
                errors["base"] = "choose_key_action"
            elif key and not valid_key(key, entry.data):
                errors[CONF_GEMINI_API_KEY] = "invalid_key"
            elif key and (error := await _check_key(self.hass, key)):
                errors[CONF_GEMINI_API_KEY] = error
            else:
                data = dict(entry.data)
                options = dict(entry.options)
                # A new Google project requires a fresh consent window, never a fresh allowance.
                options.pop("analysis", None)
                if remove:
                    data.pop(CONF_GEMINI_API_KEY, None)
                    data.pop(CONF_GEMINI_KEY_ID, None)
                else:
                    data[CONF_GEMINI_API_KEY] = key
                    data[CONF_GEMINI_KEY_ID] = uuid.uuid4().hex
                return self.async_update_reload_and_abort(entry, data=data, options=options)
        fields = {vol.Optional(CONF_GEMINI_API_KEY): _KEY_FIELD}
        if entry.data.get(CONF_GEMINI_API_KEY):
            fields[vol.Optional("remove_key", default=False)] = bool
        return self.async_show_form(
            step_id="reconfigure", data_schema=vol.Schema(fields), errors=errors
        )
