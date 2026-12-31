"""Config flow for the Innodigym integration."""
from __future__ import annotations

from typing import Any, Dict, Optional

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import InnodigymBridgeClient, InnodigymBridgeError, normalize_url
from .const import CONF_URL, DEFAULT_BRIDGE_URL, DOMAIN


class InnodigymConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the user config flow and reconfigure."""

    VERSION = 1

    async def _validate(self, raw_url: str) -> tuple[Optional[str], Dict[str, str]]:
        try:
            url = normalize_url(raw_url)
        except ValueError:
            return None, {"url": "invalid_url"}
        client = InnodigymBridgeClient(async_get_clientsession(self.hass), url)
        try:
            await client.get_state()
        except InnodigymBridgeError as err:
            msg = str(err)
            if "does not look like" in msg or "non-JSON" in msg:
                return None, {"base": "not_bridge"}
            return None, {"base": "cannot_connect"}
        return url, {}

    async def async_step_user(self, user_input: Optional[Dict[str, Any]] = None) -> ConfigFlowResult:
        errors: Dict[str, str] = {}
        default_url = DEFAULT_BRIDGE_URL
        if user_input is not None:
            url, errors = await self._validate(user_input.get("url", ""))
            if url and not errors:
                await self.async_set_unique_id(url)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Innodigym P1 (BLE bridge)",
                    data={CONF_URL: url},
                )
            default_url = user_input.get("url", default_url)

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("url", default=default_url): str}),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: Optional[Dict[str, Any]] = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: Dict[str, str] = {}
        current_url = entry.data.get(CONF_URL, DEFAULT_BRIDGE_URL)
        if user_input is not None:
            url, errors = await self._validate(user_input.get("url", ""))
            if url and not errors:
                await self.async_set_unique_id(url)
                self._abort_if_unique_id_configured()
                return self.async_update_reload_and_abort(entry, data_updates={CONF_URL: url})
            current_url = user_input.get("url", current_url)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Required("url", default=current_url): str}),
            errors=errors,
        )
