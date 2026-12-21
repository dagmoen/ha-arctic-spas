"""The Arctic Spas (Local) integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback

from .const import CONF_HOST, CONF_PORT, CONF_TRANSPORT, DEFAULT_PORT
from .coordinator import TRANSPORT_WS, SpaCoordinator, SpaWebSocketClient

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
]

SpaConfigEntry = ConfigEntry[SpaCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: SpaConfigEntry) -> bool:
    """Set up Arctic Spas from a config entry."""
    client = SpaWebSocketClient(
        hass,
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, DEFAULT_PORT),
        entry.data.get(CONF_TRANSPORT, TRANSPORT_WS),
    )

    @callback
    def _remember_transport(transport: str) -> None:
        # Next start goes straight to the transport that works.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TRANSPORT: transport}
        )

    client.on_transport_change = _remember_transport
    await client.async_start()

    coordinator = SpaCoordinator(hass, entry, client)
    try:
        # First refresh: {"query": 0} returns a full snapshot (live/sett/const),
        # so entities are created from real data and config flags.
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await client.async_stop()
        raise

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SpaConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.client.async_stop()
    return unload_ok
