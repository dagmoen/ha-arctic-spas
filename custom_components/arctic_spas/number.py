"""Number entities: the spa's filtration schedule (cycles per day, hours each)."""
from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import SpaCoordinator
from .entity import SpaEntity

# key (kept from the former read-only sensors), name, sett field, command,
# const min/max fields, fallback min/max, unit, device class, icon
NUMBERS = [
    {"key": "filtration_frequency", "name": "Filtration Frequency", "field": "FF",
     "command": "setFF", "min": ("setFFmin", 1), "max": ("setFFmax", 12),
     "unit": None, "device_class": None, "icon": "mdi:calendar-clock"},
    {"key": "filtration_duration", "name": "Filtration Duration", "field": "FD",
     "command": "setFD", "min": ("setFDmin", 0), "max": ("setFDmax", 2),
     "unit": UnitOfTime.HOURS, "device_class": NumberDeviceClass.DURATION,
     "icon": "mdi:timer-outline"},
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: SpaCoordinator = entry.runtime_data
    async_add_entities(
        SpaNumber(coordinator, spec)
        for spec in NUMBERS
        if coordinator.get("sett", spec["field"]) is not None
    )


class SpaNumber(SpaEntity, NumberEntity):
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SpaCoordinator, spec: dict) -> None:
        super().__init__(coordinator, spec["key"])
        self._spec = spec
        self._attr_name = spec["name"]
        self._attr_icon = spec["icon"]
        self._attr_native_unit_of_measurement = spec["unit"]
        self._attr_device_class = spec["device_class"]

    def _limit(self, which: str) -> float:
        field, fallback = self._spec[which]
        value = self._get("const", field)
        return float(value) if value is not None else float(fallback)

    @property
    def native_min_value(self) -> float:
        return self._limit("min")

    @property
    def native_max_value(self) -> float:
        return self._limit("max")

    @property
    def native_value(self) -> float | None:
        value = self._get("sett", self._spec["field"])
        return None if value is None else float(value)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_send_command({self._spec["command"]: int(value)})
