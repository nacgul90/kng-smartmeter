"""Fetch KNG quarter-hour values and import them as statistics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging
import re
from typing import Any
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
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import EnergyConverter

from .api import KngAuthError, KngClient, KngError, parse_all_values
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
        self.debug_file: str | None = None
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")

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
                "**Verlauf:**\n" + "\n".join(f"- {t}" for t in client.trace[-12:])
                + (
                    f"\n\nDie zuletzt geladene Messwerte-Seite liegt zur Fehlersuche auf diesem "
                    f"Home Assistant unter `{self.debug_file}`."
                    if self.debug_file
                    else ""
                ),
                title="KNG Smart Meter",
                notification_id=NOTIFICATION_ID,
            )
            raise UpdateFailed(str(err)) from err
        finally:
            await session.close()
        notify_dismiss(self.hass, NOTIFICATION_ID)
        if self.debug_file:
            self._clear_debug()
        await self._async_store(result)
        return result

    def _save_debug(self, html: str) -> None:
        """Keep the last page locally (only on this Home Assistant) for troubleshooting."""
        if not html:
            return
        import secrets
        from pathlib import Path

        folder = Path(self.hass.config.path("www"))
        for old in folder.glob("kng_debug_*.html"):
            old.unlink(missing_ok=True)
        name = f"kng_debug_{secrets.token_hex(6)}.html"
        self.debug_file = f"/local/{name}"

        def _write() -> None:
            folder.mkdir(exist_ok=True)
            (folder / name).write_text(html, encoding="utf-8")

        self.hass.async_add_executor_job(_write)

    def _clear_debug(self) -> None:
        from pathlib import Path

        folder = Path(self.hass.config.path("www"))

        def _clear() -> None:
            for old in folder.glob("kng_debug_*.html"):
                old.unlink(missing_ok=True)

        self.debug_file = None
        self.hass.async_add_executor_job(_clear)

    async def async_load_stored(self) -> None:
        stored = await self._store.async_load() or {}
        data = {}
        for key, x in stored.items():
            try:
                data[key] = AnlageData(
                    key=key,
                    name=x["name"],
                    last_day=date.fromisoformat(x["last_day"]) if x.get("last_day") else None,
                    last_day_kwh=x.get("last_day_kwh"),
                    last_day_max_kw=x.get("last_day_max_kw"),
                )
            except (KeyError, ValueError):
                continue
        self.data = data

    async def _async_store(self, data: dict[str, AnlageData]) -> None:
        await self._store.async_save(
            {
                k: {
                    "name": v.name,
                    "last_day": v.last_day.isoformat() if v.last_day else None,
                    "last_day_kwh": v.last_day_kwh,
                    "last_day_max_kw": v.last_day_max_kw,
                }
                for k, v in data.items()
            }
        )

    async def _fetch(self, client: KngClient) -> dict[str, AnlageData]:
        yesterday = datetime.now(TZ).date() - timedelta(days=1)
        if self.data and all(v.last_day == yesterday for v in self.data.values()):
            # Everything up to yesterday is there: no login needed.
            return self.data
        await client.login()
        anlagen = await client.open_consumption()
        if not anlagen:
            raise KngError("Messwerte", "Keine Anlagen gefunden")
        result: dict[str, AnlageData] = {}
        for anlage in anlagen:
            key = anlage_key(anlage.name, anlage.index)
            data = (self.data or {}).get(key) or AnlageData(key=key, name=anlage.name)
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
            gefunden: dict[date, list[tuple[int, int, float]]] = {}
            leer: list[date] = []
            while day <= yesterday:
                values = gefunden.get(day)
                if values is None:
                    try:
                        values = await client.fetch_day(day)
                    except KngError as err:
                        if day == yesterday and data.last_day is not None:
                            _LOGGER.info("Gestern noch nicht wählbar: %s", err)
                            break
                        if rows or day == yesterday:
                            raise
                        _LOGGER.info("Tag %s übersprungen: %s", day, err)
                        day += timedelta(days=1)
                        continue
                    # The page also shows a second day: keep it for later.
                    for d, v in parse_all_values(client.last_page).items():
                        gefunden.setdefault(d, v)
                if not values:
                    leer.append(day)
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
            if data.last_day is None and leer:
                self._save_debug(client.last_page or "")
                raise KngError(
                    f"Werte {anlage.name}",
                    f"Keine Viertelstundenwerte erkannt ({len(leer)} Tage versucht): {client.page_info()}",
                )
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

