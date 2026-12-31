"""Number entities (target weight per cable, buzzer volume) for Innodigym."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfMass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODES, VOLUME_MAX, VOLUME_MIN
from .coordinator import InnodigymCoordinator
from .entity import InnodigymEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: InnodigymCoordinator = entry.runtime_data
    async_add_entities([InnodigymWeightNumber(coordinator), InnodigymVolumeNumber(coordinator)])


class InnodigymWeightNumber(InnodigymEntity, NumberEntity):
    """Target weight per cable (kg). Server refuses changes while loaded or outside limits."""

    _attr_icon = "mdi:weight-kilogram"
    _attr_native_unit_of_measurement = UnitOfMass.KILOGRAMS
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: InnodigymCoordinator) -> None:
        super().__init__(coordinator, "target_weight")
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_target_weight"

    @property
    def available(self) -> bool:
        return self.machine_available

    def _bounds(self) -> tuple[float, float]:
        info = self._data().get("info") or {}
        lo = float(info.get("min_kg", 3.0))
        hi = float(info.get("max_kg", 45.0))
        # Keep current machine value inside entity min/max so HA never logs out-of-range warnings
        # if the firmware's stored setpoint is below its UI minimum (e.g. 1.0 kg vs 3.0 min).
        cur = self.native_value
        if cur is not None:
            lo = min(lo, cur)
            hi = max(hi, cur)
        return lo, hi

    @property
    def native_min_value(self) -> float:
        return self._bounds()[0]

    @property
    def native_max_value(self) -> float:
        return self._bounds()[1]

    @property
    def native_value(self) -> float | None:
        v = self._tel().get("set_kg_l")
        return float(v) if isinstance(v, (int, float)) else None

    async def async_set_native_value(self, value: float) -> None:
        mode = self._tel().get("mode")
        if mode not in MODES:
            mode = "standard"
        await self.coordinator.async_run_command(
            self.coordinator.client.set_weight(float(value), mode)
        )


class InnodigymVolumeNumber(InnodigymEntity, NumberEntity):
    """Buzzer volume 0 (mute) to 10."""

    _attr_icon = "mdi:volume-high"
    _attr_native_min_value = VOLUME_MIN
    _attr_native_max_value = VOLUME_MAX
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: InnodigymCoordinator) -> None:
        super().__init__(coordinator, "volume")
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_volume"

    @property
    def available(self) -> bool:
        return self.machine_available

    @property
    def native_value(self) -> float | None:
        v = self._data().get("volume")
        return float(v) if v is not None else None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_run_command(
            self.coordinator.client.set_volume(int(round(value)))
        )
