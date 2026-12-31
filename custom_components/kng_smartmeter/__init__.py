"""KNG Smart Meter (Kärnten Netz) integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import KngCoordinator

PLATFORMS = [Platform.SENSOR]

type KngConfigEntry = ConfigEntry[KngCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: KngConfigEntry) -> bool:
    coordinator = KngCoordinator(hass, entry)
    # Do not fail the setup on errors: a failed setup is retried quickly by
    # Home Assistant, and every retry would be a new login at KNG. Errors are
    # shown as a notification and the next try is in a few hours.
    await coordinator.async_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KngConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
