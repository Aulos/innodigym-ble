"""Base entity for Innodigym."""
from __future__ import annotations

from typing import Any, Dict

from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import InnodigymCoordinator


class InnodigymEntity(CoordinatorEntity[InnodigymCoordinator]):
    """Base entity attached to the single Innodigym device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: InnodigymCoordinator, translation_key: str) -> None:
        super().__init__(coordinator)
        self._attr_translation_key = translation_key

    @property
    def device_info(self) -> DeviceInfo:
        data = self.coordinator.data or {}
        model = data.get("model") or "Innodigym"
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.config_entry.entry_id)},
            name=f"Innodigym {model}" if not str(model).lower().startswith("innodigym") else str(model),
            manufacturer="Innodigym",
            model=str(model),
            sw_version=data.get("radio_fw"),
        )

    @property
    def available(self) -> bool:
        return super().available

    @property
    def machine_available(self) -> bool:
        """Available only when HA can reach bridge AND bridge is connected to the gym over BLE."""
        # Never call self.available here — subclasses implement available via machine_available.
        return bool(self.coordinator.last_update_success) and bool((self.coordinator.data or {}).get("connected"))

    def _data(self) -> Dict[str, Any]:
        return self.coordinator.data or {}

    def _tel(self) -> Dict[str, Any]:
        return (self.coordinator.data or {}).get("telemetry") or {}
