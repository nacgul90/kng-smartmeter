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
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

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
    last_day_max_time: datetime | None = None


def anlage_key(name: str, index: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower().replace("ß", "ss")).strip("_")
    return slug or index


def statistic_id(key: str) -> str:
    return f"{DOMAIN}:verbrauch_{key}"


def power_statistic_id(key: str) -> str:
    return f"{DOMAIN}:leistung_{key}"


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
        session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar())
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
                    "\n\nDie zuletzt geladene Messwerte-Seite ist zur Fehlersuche auf diesem "
                    "Home Assistant gespeichert (nicht über das Netz abrufbar)."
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
        self._clear_debug()
        await self._async_store(result)
        return result

    def _save_debug(self, html: str) -> None:
        """Keep the last page on this Home Assistant (not web-served) for troubleshooting."""
        if not html:
            return
        from pathlib import Path

        path = Path(self.hass.config.path(f"{DOMAIN}_debug.html"))
        self.debug_file = str(path)
        self.hass.async_add_executor_job(path.write_text, html, "utf-8")

    def remove_old_debug_files(self) -> None:
        """Delete pages that older versions left under /local."""
        from pathlib import Path

        www = Path(self.hass.config.path("www"))

        def _clear() -> None:
            for old in www.glob("kng_debug_*.html"):
                old.unlink(missing_ok=True)

        self.hass.async_add_executor_job(_clear)

    def _clear_debug(self) -> None:
        from pathlib import Path

        www = Path(self.hass.config.path("www"))
        own = Path(self.hass.config.path(f"{DOMAIN}_debug.html"))

        def _clear() -> None:
            # Older versions put the page under /local (readable without login).
            for old in www.glob("kng_debug_*.html"):
                old.unlink(missing_ok=True)
            own.unlink(missing_ok=True)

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
                    last_day_max_time=(
                        datetime.fromisoformat(x["last_day_max_time"])
                        if x.get("last_day_max_time")
                        else None
                    ),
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
                    "last_day_max_time": (
                        v.last_day_max_time.isoformat() if v.last_day_max_time else None
                    ),
                }
                for k, v in data.items()
            }
        )

    async def _fetch(self, client: KngClient) -> dict[str, AnlageData]:
        yesterday = datetime.now(TZ).date() - timedelta(days=1)
        if self.data and all(v.last_day == yesterday for v in self.data.values()):
            # Everything up to yesterday is there: no login needed, unless the
            # power statistics (new in 0.2.0) still have to be filled.
            if all([await self._last_stat(power_statistic_id(k), "max") for k in self.data]):
                return self.data
        await client.login()
        anlagen = await client.open_consumption()
        if not anlagen:
            raise KngError("Messwerte", "Keine Anlagen gefunden")
        result: dict[str, AnlageData] = {}
        gesehen: set[str] = set()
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
            start_day = yesterday - timedelta(days=INITIAL_DAYS - 1)
            if rows:
                last_start = datetime.fromtimestamp(rows[0]["start"], TZ)
                total = float(rows[0].get("sum") or 0.0)
                first_day = last_start.date() + timedelta(days=1)
            else:
                total = 0.0
                first_day = start_day
            power_id = power_statistic_id(key)
            prow = await self._last_stat(power_id, "max")
            if prow:
                power_last = prow["start"]
                first_day = min(first_day, datetime.fromtimestamp(power_last, TZ).date() + timedelta(days=1))
            else:
                power_last = 0.0
                # Power is new: fill it for the same days as the energy.
                first_day = min(first_day, start_day)
            if first_day > yesterday and data.last_day is not None:
                continue
            await client.select_anlage(anlage)
            zp = anlage.zaehlpunkt
            if zp and zp in gesehen:
                raise KngError(
                    f"Anlage {anlage.name}",
                    "Der Wechsel zur nächsten Anlage hat nicht geklappt (gleicher Zählpunkt)",
                )
            gesehen.add(zp)
            day = min(first_day, yesterday)
            stats: list[StatisticData] = []
            pstats: list[StatisticData] = []
            gefunden: dict[date, list[tuple[int, int, float, float | None]]] = {}
            amtlich: dict[date, tuple[float | None, float] | None] = {}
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
                        amtlich.setdefault(d, client.official_day(d))
                    amtlich.setdefault(day, client.official_day(day))
                if not values:
                    leer.append(day)
                    if not gefunden and "kWh" in client.last_page:
                        # The page has values but none could be read: stop here
                        # instead of opening every day.
                        break
                    day += timedelta(days=1)
                    continue
                # The quarter-hour values are rounded to 0.01 kWh; scale them so the
                # day matches the portal's own total ("Verbrauch").
                peak_kw = None
                off = amtlich.get(day)
                roh = sum(v[2] for v in values)
                faktor = 1.0
                if off and roh > 0:
                    faktor = off[1] / roh
                    peak_kw = off[0]
                hourly: dict[datetime, float] = {}
                kw_hour: dict[datetime, list[float]] = {}
                peak: tuple[float, datetime] | None = None
                for hour, minute, kwh, kw in values:
                    start = datetime(day.year, day.month, day.day, hour, tzinfo=TZ)
                    hourly[start] = hourly.get(start, 0.0) + kwh * faktor
                    # Power of this quarter hour as the portal shows it.
                    p = kw if kw is not None else kwh * 4
                    kw_hour.setdefault(start, []).append(p)
                    if peak is None or p > peak[0]:
                        peak = (p, datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ))
                for start in sorted(hourly):
                    if not rows or start.timestamp() > rows[0]["start"]:
                        total += hourly[start]
                        stats.append(
                            StatisticData(start=start, state=round(hourly[start], 3), sum=round(total, 3))
                        )
                    if start.timestamp() > power_last:
                        # Mean = energy of the hour; max/min = highest/lowest quarter hour.
                        pstats.append(
                            StatisticData(
                                start=start,
                                mean=round(hourly[start], 3),
                                min=round(min(kw_hour[start]), 3),
                                max=round(max(kw_hour[start]), 3),
                            )
                        )
                data.last_day = day
                data.last_day_kwh = round(off[1] if off and roh > 0 else roh, 2)
                data.last_day_max_kw = round(peak_kw or (peak[0] if peak else 0), 2)
                data.last_day_max_time = peak[1] if peak else None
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
            if pstats:
                async_add_external_statistics(
                    self.hass,
                    StatisticMetaData(
                        mean_type=StatisticMeanType.ARITHMETIC,
                        has_sum=False,
                        name=f"KNG Leistung {anlage.name}",
                        source=DOMAIN,
                        statistic_id=power_id,
                        unit_class=PowerConverter.UNIT_CLASS,
                        unit_of_measurement=UnitOfPower.KILO_WATT,
                    ),
                    pstats,
                )
        return result

    async def _last_stat(self, stat_id: str, kind: str) -> dict[str, Any] | None:
        last = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stat_id, True, {kind}
        )
        rows = last.get(stat_id) or []
        return rows[0] if rows else None

