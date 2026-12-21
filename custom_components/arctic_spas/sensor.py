"""Sensor entities: temperatures, power, SpaBoy chemistry, status enums."""
from __future__ import annotations

import time

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ENUM_SENSORS, SENSORS, decode_errors, equipment_installed, spa_power_w
from .coordinator import SpaCoordinator
from .entity import SpaEntity

_CATEGORY = {"diagnostic": EntityCategory.DIAGNOSTIC}


def _create(coordinator: SpaCoordinator, spec: dict) -> bool:
    return equipment_installed(
        coordinator.get, spec.get("cfg"), spec["section"], spec["field"]
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: SpaCoordinator = entry.runtime_data
    entities: list[SensorEntity] = []
    for spec in SENSORS:
        if _create(coordinator, spec):
            entities.append(SpaSensor(coordinator, spec))
    for spec in ENUM_SENSORS:
        if _create(coordinator, spec):
            entities.append(SpaEnumSensor(coordinator, spec))
    if "error" in (coordinator.data or {}):
        entities.append(SpaErrorSensor(coordinator))
    if coordinator.get("live", "Current") is not None:
        entities += [SpaPowerSensor(coordinator), SpaEnergySensor(coordinator)]
    if coordinator.client.transport == "mqtt":
        entities.append(SpaWifiSensor(coordinator))
    async_add_entities(entities)


class _Base(SpaEntity, SensorEntity):
    def __init__(self, coordinator: SpaCoordinator, spec: dict) -> None:
        super().__init__(coordinator, spec["key"])
        self._spec = spec
        self._attr_name = spec["name"]
        if spec.get("icon"):
            self._attr_icon = spec["icon"]
        if spec.get("unit"):
            self._attr_native_unit_of_measurement = spec["unit"]
        if spec.get("device_class"):
            self._attr_device_class = spec["device_class"]
        if spec.get("state_class") == "measurement":
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if spec.get("category"):
            self._attr_entity_category = _CATEGORY[spec["category"]]


class SpaSensor(_Base):
    @property
    def native_value(self):
        value = self._get(self._spec["section"], self._spec["field"])
        if value is None:
            return None
        if self._spec.get("divisor"):
            value = value / self._spec["divisor"]
        if self._spec.get("multiplier"):
            value = value * self._spec["multiplier"]
        if "round" in self._spec:
            value = round(value, self._spec["round"])
            if self._spec["round"] == 0:
                value = int(value)
        return value


class SpaEnumSensor(_Base):
    _attr_device_class = None

    @property
    def native_value(self):
        idx = self._get(self._spec["section"], self._spec["field"])
        if idx is None:
            return None
        try:
            return self._spec["map"].get(int(idx))
        except (ValueError, TypeError):
            return None


class SpaErrorSensor(SpaEntity, SensorEntity):
    """Human-readable active-error summary, with the full list as an attribute."""

    _attr_name = "Error"
    _attr_icon = "mdi:alert-circle"

    def __init__(self, coordinator: SpaCoordinator) -> None:
        super().__init__(coordinator, "error_detail")

    @property
    def native_value(self):
        active = decode_errors((self.coordinator.data or {}).get("error"))
        return "OK" if not active else "; ".join(active)

    @property
    def extra_state_attributes(self):
        return {"active_errors": decode_errors((self.coordinator.data or {}).get("error"))}


class SpaPowerSensor(SpaEntity, SensorEntity):
    """Estimated power draw: `Current` ADC x 1.87 W, plus a heater correction."""

    _attr_name = "Power"
    _attr_icon = "mdi:flash"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator: SpaCoordinator) -> None:
        super().__init__(coordinator, "power")

    @property
    def native_value(self) -> int | None:
        return spa_power_w(self.coordinator.get)


# Longer gaps than this (spa offline, HA stopped) are not integrated, rather
# than assuming the last power held throughout.
_ENERGY_MAX_GAP_S = 300


class SpaEnergySensor(SpaEntity, RestoreSensor):
    """Energy used, integrated from the power estimate; survives restarts."""

    _attr_name = "Energy"
    _attr_icon = "mdi:lightning-bolt"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: SpaCoordinator) -> None:
        super().__init__(coordinator, "energy")
        self._kwh = 0.0
        self._last_ts: float | None = None
        self._last_w: int | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None:
            try:
                self._kwh = float(last.native_value)
            except (TypeError, ValueError):
                pass
        self._sample()

    def _sample(self) -> None:
        """Add the energy since the last sample (left Riemann sum)."""
        now = time.monotonic()
        if self._last_ts is not None and self._last_w is not None:
            elapsed = now - self._last_ts
            if 0 < elapsed <= _ENERGY_MAX_GAP_S:
                self._kwh += self._last_w * elapsed / 3_600_000
        self._last_ts = now
        self._last_w = spa_power_w(self.coordinator.get) if self.coordinator.last_update_success else None

    @callback
    def _handle_coordinator_update(self) -> None:
        self._sample()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> float:
        return round(self._kwh, 3)


class SpaWifiSensor(SpaEntity, SensorEntity):
    """The spa's Wi-Fi link state as it reports it (e.g. internet_ok)."""

    _attr_name = "Wi-Fi Status"
    _attr_icon = "mdi:wifi"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SpaCoordinator) -> None:
        super().__init__(coordinator, "wifi_status")

    def _wlan(self) -> dict:
        return ((self.coordinator.data or {}).get("network") or {}).get("wlan0") or {}

    @property
    def native_value(self) -> str | None:
        return self._wlan().get("state")

    @property
    def extra_state_attributes(self) -> dict:
        wlan = self._wlan()
        return {"ip_address": wlan.get("ip"), "reason": wlan.get("reason")}
