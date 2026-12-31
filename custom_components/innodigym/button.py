"""Buttons (Unload, Load, Reconnect) for Innodigym."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import InnodigymCoordinator
from .entity import InnodigymEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: InnodigymCoordinator = entry.runtime_data
    async_add_entities([
        InnodigymButton(coordinator, "unload", "mdi:stop-circle"),
        InnodigymButton(coordinator, "load", "mdi:weight-lifter"),
        InnodigymButton(coordinator, "reconnect", "mdi:bluetooth-connect"),
    ])


class InnodigymButton(InnodigymEntity, ButtonEntity):
    """Action button calling the corresponding bridge endpoint."""

    def __init__(self, coordinator: InnodigymCoordinator, key: str, icon: str) -> None:
        super().__init__(coordinator, key)
        self._key = key
        self._attr_icon = icon
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{key}"

    @property
    def available(self) -> bool:
        if self._key == "reconnect":
            # Reconnect is needed most when BLE is down — only require bridge HTTP reachable.
            return super().available
        if not self.machine_available:
            return False
        if self._key == "load":
            # Load button is active only when bridge runs with --allow-load and machine is not loaded.
            data = self._data()
            return bool(data.get("allow_load")) and not bool(data.get("loaded"))
        return True

    async def async_press(self) -> None:
        client = self.coordinator.client
        if self._key == "unload":
            await self.coordinator.async_run_command(client.unload())
        elif self._key == "load":
            await self.coordinator.async_run_command(client.load(confirm=True))
        elif self._key == "reconnect":
            addr = self._data().get("address") or ""
            await self.coordinator.async_run_command(client.connect_machine(address=addr))
