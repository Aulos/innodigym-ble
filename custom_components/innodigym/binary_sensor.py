"""Binary sensors for Innodigym."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import InnodigymCoordinator
from .entity import InnodigymEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: InnodigymCoordinator = entry.runtime_data
    async_add_entities([
        InnodigymConnectedBinarySensor(coordinator),
        InnodigymLoadedBinarySensor(coordinator),
    ])


class InnodigymConnectedBinarySensor(InnodigymEntity, BinarySensorEntity):
    """BLE link between bridge and gym machine (stays available when bridge is reachable)."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: InnodigymCoordinator) -> None:
        super().__init__(coordinator, "ble_connected")
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_ble_connected"

    @property
    def is_on(self) -> bool:
        return bool(self._data().get("connected"))


class InnodigymLoadedBinarySensor(InnodigymEntity, BinarySensorEntity):
    """Whether motor resistance is currently engaged (LOADED). Unavailable on link loss (never stale-safe)."""

    _attr_icon = "mdi:weight-lifter"

    def __init__(self, coordinator: InnodigymCoordinator) -> None:
        super().__init__(coordinator, "loaded")
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_loaded"

    @property
    def available(self) -> bool:
        return self.machine_available

    @property
    def is_on(self) -> bool:
        return bool(self._data().get("loaded"))
