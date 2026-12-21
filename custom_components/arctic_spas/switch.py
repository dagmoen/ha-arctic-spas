"""Switch entities for spa equipment (pumps, lights, blowers, etc.)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import SWITCHES, equipment_installed
from .coordinator import SpaCoordinator
from .entity import SpaEntity


def _installed(coordinator: SpaCoordinator, spec: dict) -> bool:
    return equipment_installed(
        coordinator.get, spec.get("cfg"), spec.get("section", "live"), spec["field"]
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: SpaCoordinator = entry.runtime_data
    async_add_entities(
        SpaSwitch(coordinator, spec)
        for spec in SWITCHES
        if _installed(coordinator, spec)
    )


class SpaSwitch(SpaEntity, SwitchEntity):
    def __init__(self, coordinator: SpaCoordinator, spec: dict) -> None:
        super().__init__(coordinator, spec["key"])
        self._spec = spec
        self._attr_name = spec["name"]
        if spec.get("icon"):
            self._attr_icon = spec["icon"]
        if spec.get("section") == "sett":
            self._attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool | None:
        value = self._get(self._spec.get("section", "live"), self._spec["field"])
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        on_values = self._spec.get("on_values")
        if on_values is not None:
            return int(value) in on_values
        try:
            return int(value) > 0
        except (TypeError, ValueError):
            return bool(value)

    async def _send(self, value: int) -> None:
        if "set_command" in self._spec:  # a setting: set the value itself
            await self.coordinator.async_send_command({self._spec["set_command"]: bool(value)})
            return
        await self.coordinator.async_send_command(
            {key: value for key in self._spec["command"]}
        )

    # The `*next` commands toggle the equipment whatever value is sent, so
    # only send when the state actually has to change; otherwise turn_on on
    # something already running (automation, scene, double click) turns it off.
    async def async_turn_on(self, **kwargs: Any) -> None:
        if self.is_on is not True:
            await self._send(1)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self.is_on is not False:
            await self._send(0)
