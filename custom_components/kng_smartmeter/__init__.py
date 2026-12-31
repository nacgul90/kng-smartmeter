"""KNG Smart Meter (Kärnten Netz) integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import KngCoordinator

PLATFORMS = [Platform.SENSOR]

type KngConfigEntry = ConfigEntry[KngCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: KngConfigEntry) -> bool:
    coordinator = KngCoordinator(hass, entry)
    # Show the last known values right away, fetch in the background so the
    # start of Home Assistant is not held up. A failed fetch does not fail the
    # setup (that would be retried quickly, each retry a new login at KNG);
    # errors are shown as a notification and the next try is in a few hours.
    await coordinator.async_load_stored()
    coordinator.remove_old_debug_files()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN} first refresh"
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KngConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
