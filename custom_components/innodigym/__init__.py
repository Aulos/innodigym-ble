"""Innodigym Home Assistant integration (bridges to local innodigym-web over HTTP/SSE)."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm as ha_llm

from .const import DOMAIN
from .coordinator import InnodigymCoordinator
from .llm_api import InnodigymLLMAPI

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["binary_sensor", "sensor", "number", "select", "button"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Innodigym from a config entry."""
    coordinator = InnodigymCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    # Register native LLM API -> appears as "Innodigym" in assistant Tool Providers (and on MCP Server).
    entry.async_on_unload(ha_llm.async_register_api(hass, InnodigymLLMAPI(hass, entry, coordinator)))

    await coordinator.async_start_push()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload an Innodigym config entry and stop its background tasks."""
    coordinator: InnodigymCoordinator = entry.runtime_data
    await coordinator.async_stop_push()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    return unload_ok
