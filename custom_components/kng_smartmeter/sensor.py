"""Sensors for KNG Smart Meter."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import KngConfigEntry
from .const import DOMAIN
from .coordinator import KngCoordinator, power_statistic_id, statistic_id


async def async_setup_entry(
    hass: HomeAssistant, entry: KngConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        entities: list[SensorEntity] = []
        for key in coordinator.data or {}:
            if key in known:
                continue
            known.add(key)
            entities += [
                KngDaySensor(coordinator, key),
                KngMaxPowerSensor(coordinator, key),
                KngDateSensor(coordinator, key),
            ]
        if entities:
            async_add_entities(entities)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class _Base(CoordinatorEntity[KngCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: KngCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        name = coordinator.data[key].name
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{key}_{self.kind}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{coordinator.config_entry.entry_id}_{key}")},
            name=f"Strom {name}",
            manufacturer="Kärnten Netz",
            model="Smart Meter (Mein Portal)",
        )

    kind = ""

    @property
    def _data(self):
        return self.coordinator.data.get(self._key)

    @property
    def available(self) -> bool:
        # Keep showing the last known values even if a fetch failed.
        return self._data is not None and self._data.last_day is not None


class KngDaySensor(_Base):
    kind = "verbrauch_vortag"
    _attr_name = "Verbrauch letzter Tag"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    @property
    def native_value(self):
        return self._data.last_day_kwh

    @property
    def extra_state_attributes(self):
        return {"tag": self._data.last_day.isoformat(), "statistik": statistic_id(self._key)}


class KngMaxPowerSensor(_Base):
    kind = "spitze_vortag"
    _attr_name = "Spitzenleistung letzter Tag"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_suggested_display_precision = 2

    @property
    def native_value(self):
        return self._data.last_day_max_kw

    @property
    def extra_state_attributes(self):
        zeit = self._data.last_day_max_time
        return {
            "zeit": zeit.isoformat() if zeit else None,
            "statistik": power_statistic_id(self._key),
        }


class KngDateSensor(_Base):
    kind = "datenstand"
    _attr_name = "Datenstand"
    _attr_device_class = SensorDeviceClass.DATE

    @property
    def native_value(self):
        return self._data.last_day
