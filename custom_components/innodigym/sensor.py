"""Sensors for Innodigym."""
from __future__ import annotations

from typing import Any, Optional

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfMass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import InnodigymCoordinator
from .entity import InnodigymEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: InnodigymCoordinator = entry.runtime_data
    async_add_entities([
        InnodigymTelemetrySensor(coordinator, "force_left", "force_kg_l", unit=UnitOfMass.KILOGRAMS, state_class=SensorStateClass.MEASUREMENT, icon="mdi:arm-flex-left"),
        InnodigymTelemetrySensor(coordinator, "force_right", "force_kg_r", unit=UnitOfMass.KILOGRAMS, state_class=SensorStateClass.MEASUREMENT, icon="mdi:arm-flex-right"),
        InnodigymTelemetrySensor(coordinator, "reps_left", "reps_l", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:counter"),
        InnodigymTelemetrySensor(coordinator, "reps_right", "reps_r", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:counter"),
        InnodigymModeSensor(coordinator),
        InnodigymTelemetrySensor(coordinator, "position_left", "pos_l", diagnostic=True, icon="mdi:arrow-left-right"),
        InnodigymTelemetrySensor(coordinator, "position_right", "pos_r", diagnostic=True, icon="mdi:arrow-left-right"),
        InnodigymTelemetrySensor(coordinator, "velocity", "vel_signed", diagnostic=True, disabled_default=True, icon="mdi:speedometer"),
    ])


class InnodigymTelemetrySensor(InnodigymEntity, SensorEntity):
    """Numeric telemetry field; None (unknown) while machine BLE link is down."""

    def __init__(
        self,
        coordinator: InnodigymCoordinator,
        key: str,
        field: str,
        *,
        unit: Optional[str] = None,
        state_class: Optional[str] = None,
        icon: Optional[str] = None,
        diagnostic: bool = False,
        disabled_default: bool = False,
    ) -> None:
        super().__init__(coordinator, key)
        self._field = field
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{key}"
        self._attr_native_unit_of_measurement = unit
        self._attr_state_class = state_class
        self._attr_icon = icon
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if disabled_default:
            self._attr_entity_registry_enabled_default = False

    @property
    def available(self) -> bool:
        return self.machine_available

    @property
    def native_value(self) -> Any:
        return self._tel().get(self._field)


class InnodigymModeSensor(InnodigymEntity, SensorEntity):
    """Current resistance mode reported by machine telemetry."""

    _attr_icon = "mdi:cog-play"

    def __init__(self, coordinator: InnodigymCoordinator) -> None:
        super().__init__(coordinator, "mode")
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_mode_sensor"

    @property
    def available(self) -> bool:
        return self.machine_available

    @property
    def native_value(self) -> Optional[str]:
        return self._tel().get("mode")
