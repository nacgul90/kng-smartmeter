"""Fetch KNG quarter-hour values and import them as statistics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging
import re
from zoneinfo import ZoneInfo

import aiohttp

from homeassistant.components.persistent_notification import (
    async_create as notify_create,
    async_dismiss as notify_dismiss,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import EnergyConverter

from .api import KngAuthError, KngClient, KngError
from .const import DOMAIN, INITIAL_DAYS, TIMEZONE, UPDATE_HOURS

_LOGGER = logging.getLogger(__name__)
TZ = ZoneInfo(TIMEZONE)
NOTIFICATION_ID = f"{DOMAIN}_fehler"


@dataclass
class AnlageData:
    """What the sensors show for one metering point."""

    key: str
    name: str
    last_day: date | None = None
    last_day_kwh: float | None = None
    last_day_max_kw: float | None = None


def anlage_key(name: str, index: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower().replace("ß", "ss")).strip("_")
    return slug or index


def statistic_id(key: str) -> str:
    return f"{DOMAIN}:verbrauch_{key}"


class KngCoordinator(DataUpdateCoordinator[dict[str, AnlageData]]):
    """Fetch once every few hours, import days that are missing."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(hours=UPDATE_HOURS),
        )
        self.data = {}

    async def _async_update_data(self) -> dict[str, AnlageData]:
        session = async_create_clientsession(
            self.hass, cookie_jar=aiohttp.CookieJar(), auto_cleanup=False
        )
        client = KngClient(
            session,
            self.config_entry.data[CONF_EMAIL],
            self.config_entry.data[CONF_PASSWORD],
        )
        try:
            result = await self._fetch(client)
        except KngAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except KngError as err:
            notify_create(
                self.hass,
                "Fehler beim Abrufen der KNG-Daten.\n\n"
                f"**Schritt:** {err.step}\n\n**Details:** {err.detail}\n\n"
                "**Verlauf:**\n" + "\n".join(f"- {t}" for t in client.trace[-12:]),
                title="KNG Smart Meter",
                notification_id=NOTIFICATION_ID,
            )
            raise UpdateFailed(str(err)) from err
        finally:
            await session.close()
        notify_dismiss(self.hass, NOTIFICATION_ID)
        return result

    async def _fetch(self, client: KngClient) -> dict[str, AnlageData]:
        await client.login()
        anlagen = await client.open_consumption()
        if not anlagen:
            raise KngError("Messwerte", "Keine Anlagen gefunden")
        yesterday = datetime.now(TZ).date() - timedelta(days=1)
        result: dict[str, AnlageData] = {}
        for anlage in anlagen:
            key = anlage_key(anlage.name, anlage.index)
            data = self.data.get(key) or AnlageData(key=key, name=anlage.name)
            data.name = anlage.name
            result[key] = data
            stat_id = statistic_id(key)
            last = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, stat_id, True, {"sum"}
            )
            rows = last.get(stat_id) or []
            if rows:
                last_start = datetime.fromtimestamp(rows[0]["start"], TZ)
                total = float(rows[0].get("sum") or 0.0)
                first_day = last_start.date() + timedelta(days=1)
            else:
                total = 0.0
                first_day = yesterday - timedelta(days=INITIAL_DAYS - 1)
            if first_day > yesterday and data.last_day is not None:
                continue
            await client.select_anlage(anlage)
            day = min(first_day, yesterday)
            stats: list[StatisticData] = []
            while day <= yesterday:
                try:
                    values = await client.fetch_day(day)
                except KngError as err:
                    if rows or day == yesterday:
                        raise
                    _LOGGER.info("Tag %s übersprungen: %s", day, err)
                    day += timedelta(days=1)
                    continue
                if not values:
                    if day == yesterday:
                        _LOGGER.info("Noch keine Werte für %s", day)
                        break
                    day += timedelta(days=1)
                    continue
                hourly: dict[datetime, float] = {}
                for hour, minute, kwh in values:
                    start = datetime(day.year, day.month, day.day, hour, tzinfo=TZ)
                    hourly[start] = hourly.get(start, 0.0) + kwh
                for start in sorted(hourly):
                    if rows and start.timestamp() <= rows[0]["start"]:
                        continue
                    total += hourly[start]
                    stats.append(
                        StatisticData(start=start, state=round(hourly[start], 3), sum=round(total, 3))
                    )
                data.last_day = day
                data.last_day_kwh = round(sum(v[2] for v in values), 2)
                data.last_day_max_kw = round(max(v[2] for v in values) * 4, 2)
                day += timedelta(days=1)
            if stats:
                async_add_external_statistics(
                    self.hass,
                    StatisticMetaData(
                        mean_type=StatisticMeanType.NONE,
                        has_sum=True,
                        name=f"KNG Verbrauch {anlage.name}",
                        source=DOMAIN,
                        statistic_id=stat_id,
                        unit_class=EnergyConverter.UNIT_CLASS,
                        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    ),
                    stats,
                )
        return result

