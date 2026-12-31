"""Mode select entity for Innodigym."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODES
from .coordinator import InnodigymCoordinator
from .entity import InnodigymEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: InnodigymCoordinator = entry.runtime_data
    async_add_entities([InnodigymModeSelect(coordinator)])


class InnodigymModeSelect(InnodigymEntity, SelectEntity):
    """Resistance mode (keeps current weight setpoint)."""

    _attr_options = MODES
    _attr_icon = "mdi:tune-variant"

    def __init__(self, coordinator: InnodigymCoordinator) -> None:
        super().__init__(coordinator, "mode_select")
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_mode_select"

    @property
    def available(self) -> bool:
        return self.machine_available

    @property
    def current_option(self) -> str | None:
        m = self._tel().get("mode")
        return m if m in MODES else None

    async def async_select_option(self, option: str) -> None:
        data = self._data()
        info = data.get("info") or {}
        w = self._tel().get("set_kg_l")
        w = float(w) if isinstance(w, (int, float)) and w > 0 else float(info.get("min_kg", 5.0))
        # Bridge applies min-weight guard to /api/weight unless force_limits is set; clamp only
        # this internal target weight so switching modes still works when stored setpoint < min.
        if not data.get("force_limits"):
            lo = float(info.get("min_kg", 0.0))
            hi = float(info.get("max_kg", 45.0))
            w = min(max(w, lo), hi)
        await self.coordinator.async_run_command(self.coordinator.client.set_weight(w, option))
