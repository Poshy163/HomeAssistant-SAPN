"""Fetch, cache and import SAPN interval data for one NMI."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CATCH_UP_DELAY_SECONDS,
    CATCH_UP_QUIET_HOURS,
    CATCH_UP_RETRIES,
    CONF_CYCLE_DAYS,
    CONF_CYCLE_START,
    CONF_DAYS_BACK,
    CONF_FOUR4FREE_START,
    CONF_NMI,
    DEFAULT_CYCLE_DAYS,
    DEFAULT_DAYS_BACK,
    DOMAIN,
    EXPORT_SUFFIX,
    IMPORT_SUFFIX,
    NEM_TIME,
    STORE_RETENTION_DAYS,
    STORE_VERSION,
)
from .importer import async_import, async_last_day
from .nem12 import Nem12Error, nem12_days, parse_nem12
from .portal import SapnAuthError, SapnError, fetch_nem12
from .tariff import (
    PricedData,
    bill_report,
    ceil_hour,
    cycle_bounds,
    floor_hour,
    hourly_increments,
    local_midnight,
    price_intervals,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)


def day_complete(entry: dict[str, Any]) -> bool:
    """Every interval of the day has an import or an export value."""
    count = 1440 // entry["step"]
    return (
        len(entry["imp"]) == count
        and len(entry["exp"]) == count
        and all(imp is not None or exp is not None for imp, exp in zip(entry["imp"], entry["exp"], strict=True))
    )


def replaces(new: dict[str, Any], old: dict[str, Any] | None) -> bool:
    """Whether a freshly read day should replace the cached one.

    A complete day is never given up for an incomplete one, and a complete
    5-minute day is never given up for a coarser copy (a half-hourly NEM12
    file imported by hand). Otherwise the newer read wins, so SAPN's
    corrections still land.
    """
    if old is None:
        return True
    new_complete, old_complete = day_complete(new), day_complete(old)
    if new_complete != old_complete:
        return new_complete
    return new["step"] <= old["step"]


def catch_up_delay(now: datetime, local_tz: tzinfo) -> float:
    """Seconds from `now` (aware) until the next catch-up retry.

    An hour, unless that lands in the quiet hours: then the retry waits for
    them to end, since overnight sign-ins only find the same day missing.
    """
    due = (now + timedelta(seconds=CATCH_UP_DELAY_SECONDS)).astimezone(local_tz)
    start, end = CATCH_UP_QUIET_HOURS
    if start <= due.hour < end:
        due = due.replace(hour=end, minute=0, second=0, microsecond=0)
    # Timestamps, not wall clocks, so a daylight saving change in between counts.
    return due.timestamp() - now.timestamp()


def parse_run_times(value: str) -> list[time]:
    """Parse "10:15,22:15" into times. Raises ValueError on bad input."""
    times = [time.fromisoformat(part.strip()) for part in value.split(",") if part.strip()]
    if not times:
        raise ValueError("No run times given")
    return times


@dataclass
class SapnStatus:
    """What the last run did, for the diagnostic sensors."""

    last_attempt: datetime | None = None
    last_success: datetime | None = None
    data_through: datetime | None = None
    hours_imported: int = 0
    import_first: datetime | None = None
    import_last: datetime | None = None
    error: str | None = None
    cycle: dict[str, Any] | None = None
    previous_cycle: dict[str, Any] | None = None
    projected_total: float | None = None
    latest_day: dict[str, Any] | None = None


class SapnCoordinator(DataUpdateCoordinator[SapnStatus]):
    """Owns the NEM12 cache and every import for one config entry."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.data[CONF_NMI]}",
            update_interval=None,
        )
        self.nmi: str = entry.data[CONF_NMI]
        self.status = SapnStatus()
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.{self.nmi[:10].lower()}"
        )
        self._days: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._catch_up: CALLBACK_TYPE | None = None
        self._login_rejected = False
        self._critical_peaks: list[tuple[datetime, datetime]] = []  # UTC

    @property
    def days_back(self) -> int:
        return int(self.config_entry.options.get(CONF_DAYS_BACK, DEFAULT_DAYS_BACK))

    @property
    def cycle_anchor(self) -> date | None:
        value = self.config_entry.options.get(CONF_CYCLE_START)
        return date.fromisoformat(value) if value else None

    @property
    def cycle_days(self) -> int:
        return int(self.config_entry.options.get(CONF_CYCLE_DAYS, DEFAULT_CYCLE_DAYS))

    @property
    def four4free_start(self) -> date | None:
        """First day on GloBird's FOUR4FREE plan, or None to stay on ZEROHERO."""
        value = self.config_entry.options.get(CONF_FOUR4FREE_START)
        return date.fromisoformat(value) if value else None

    async def _async_update_data(self) -> SapnStatus:
        return self.status

    # ----------------------------------------------------------------- cache
    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self._days = stored.get("days", {})
        self._critical_peaks = sorted(
            (dt_util.as_utc(start), dt_util.as_utc(end))
            for event in stored.get("critical_peaks", [])
            if (start := dt_util.parse_datetime(event["start"]))
            and (end := dt_util.parse_datetime(event["end"]))
        )
        if last := stored.get("last_success"):
            self.status.last_success = dt_util.parse_datetime(last)
        self.status.data_through = self._data_through()
        await self._async_update_cycles()
        self.data = self.status

    def _data_through(self) -> datetime | None:
        latest: datetime | None = None
        for day_iso, entry in self._days.items():
            step = timedelta(minutes=entry["step"])
            for index in range(len(entry["imp"]) - 1, -1, -1):
                if entry["imp"][index] is not None or entry["exp"][index] is not None:
                    naive = datetime.combine(date.fromisoformat(day_iso), time()) + (index + 1) * step
                    end = naive.replace(tzinfo=NEM_TIME).astimezone(UTC)
                    latest = end if latest is None or end > latest else latest
                    break
        return latest

    async def _async_save(self) -> None:
        cutoff = (dt_util.now().date() - timedelta(days=STORE_RETENTION_DAYS)).isoformat()
        self._days = {d: v for d, v in self._days.items() if d >= cutoff}
        await self._store.async_save(
            {
                "days": self._days,
                "last_success": self.status.last_success.isoformat()
                if self.status.last_success
                else None,
                "critical_peaks": [
                    {"start": start.isoformat(), "end": end.isoformat()}
                    for start, end in self._critical_peaks
                ],
            }
        )

    def _ingest(self, text: str) -> tuple[date, date]:
        """Merge NEM12 text into the cache. Returns the NEM12 date range.

        A cached day is replaced only when the new read is at least as good
        (see `replaces`), so a partial re-download never undoes a full day.
        """
        days = nem12_days(parse_nem12(text), self.nmi, IMPORT_SUFFIX, EXPORT_SUFFIX)
        if not days:
            raise Nem12Error("The NEM12 data held no intervals for this NMI")
        for day, entry in days.items():
            if replaces(entry, self._days.get(day.isoformat())):
                self._days[day.isoformat()] = entry
        return min(days), max(days)

    def _intervals(
        self, first: date | None, last: date | None
    ) -> list[tuple[datetime, float, float]]:
        """Cached intervals whose NEM12 date falls in [first, last], as UTC starts."""
        out: list[tuple[datetime, float, float]] = []
        for day_iso in sorted(self._days):
            day = date.fromisoformat(day_iso)
            if (first and day < first) or (last and day > last):
                continue
            entry = self._days[day_iso]
            step = timedelta(minutes=entry["step"])
            midnight = datetime.combine(day, time())
            for index, (imp, exp) in enumerate(zip(entry["imp"], entry["exp"], strict=True)):
                if imp is None and exp is None:
                    continue
                start = (midnight + index * step).replace(tzinfo=NEM_TIME).astimezone(UTC)
                out.append((start, imp or 0.0, exp or 0.0))
        return out

    def _price(
        self, intervals: list[tuple[datetime, float, float]], local_tz: tzinfo
    ) -> PricedData:
        """Price intervals with the stored events and each date's own plan."""
        return price_intervals(intervals, local_tz, self._critical_peaks, self.four4free_start)

    # ---------------------------------------------------------------- cycles
    def _compute_cycles(
        self, today: date, local_tz: tzinfo
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, float | None]:
        """Bill so far this cycle, the previous full cycle, and a projection.

        Only NEM12 dates with every interval count, so SAPN's one-day lag never
        shows up as a half-billed day.
        """
        anchor, length = self.cycle_anchor, self.cycle_days
        if anchor is None or not self._days:
            return None, None, None
        start, end = cycle_bounds(anchor, length, today)
        previous_start = start - timedelta(days=length)
        intervals = self._intervals(previous_start - timedelta(days=2), None)
        if not intervals:
            return None, None, None
        priced = self._price(intervals, local_tz)
        # Each cached date knows its own interval length (5-minute downloads,
        # or half hours from a file imported by hand), so judge completeness per date.
        complete = {
            date.fromisoformat(day_iso) for day_iso, entry in self._days.items() if day_complete(entry)
        }
        last_complete = next(
            (
                day
                for day in (today - timedelta(days=n) for n in range(2 * length + 1))
                if day in complete
            ),
            None,
        )
        if last_complete is None:
            return None, None, None
        change = self.four4free_start
        if change is not None and not start < change <= end:
            change = None  # the whole cycle is on one plan
        current = bill_report(priced, start, min(last_complete, end))
        current.update(
            cycle_start=start.isoformat(),
            cycle_end=end.isoformat(),
            days_in_cycle=length,
            data_to=last_complete.isoformat() if last_complete >= start else None,
            plan_change=change.isoformat() if change else None,
        )
        projected = self._project(current, start, end, change, intervals, local_tz)
        previous = bill_report(priced, previous_start, start - timedelta(days=1))
        previous["complete"] = not previous["incomplete_days"]
        return current, previous, projected

    def _project(
        self,
        current: dict[str, Any],
        start: date,
        end: date,
        change: date | None,
        intervals: list[tuple[datetime, float, float]],
        local_tz: tzinfo,
    ) -> float | None:
        """The whole cycle's bill if the days to come cost what the days so far did.

        When the plan changes inside the cycle, on `change`, the days to come on
        each plan cost what the days so far would average on that plan.
        """
        days = current["days"]
        if days <= 0:
            return None
        if change is None:
            return round(current["total"] / days * ((end - start).days + 1), 2)
        ahead = start + timedelta(days=days)  # the first day not billed yet
        projected = current["total"]
        for plan_start, left in (
            (None, (change - ahead).days),
            (start, (end - max(ahead, change)).days + 1),
        ):
            if left > 0:
                priced = price_intervals(intervals, local_tz, self._critical_peaks, plan_start)
                so_far = bill_report(priced, start, ahead - timedelta(days=1))
                projected += so_far["total"] / days * left
        return round(projected, 2)

    def _compute_latest_day(self, now: datetime, local_tz: tzinfo) -> dict[str, Any] | None:
        """Summarise the newest finished NEM12 day with both channels complete."""
        for day_iso in sorted(self._days, reverse=True):
            day = date.fromisoformat(day_iso)
            end = datetime.combine(day + timedelta(days=1), time(), NEM_TIME)
            if end > now:
                continue
            entry = self._days[day_iso]
            expected = 1440 // entry["step"]
            if any(
                len(entry[channel]) != expected or any(value is None for value in entry[channel])
                for channel in ("imp", "exp")
            ):
                continue
            intervals = []
            for offset in (-1, 0, 1):
                neighbour = day + timedelta(days=offset)
                cached = self._days.get(neighbour.isoformat())
                if cached is None:
                    continue
                count = 1440 // cached["step"]
                if any(len(cached[channel]) != count for channel in ("imp", "exp")):
                    continue
                intervals.extend(self._intervals(neighbour, neighbour))
            report = bill_report(self._price(intervals, local_tz), day, day)
            report["period_start"] = (
                datetime.combine(day, time(), NEM_TIME).astimezone(local_tz).isoformat()
            )
            report["period_end"] = end.astimezone(local_tz).isoformat()
            return report
        return None

    async def _async_update_cycles(self) -> None:
        local_tz = dt_util.get_default_time_zone()
        current, previous, projected = await self.hass.async_add_executor_job(
            self._compute_cycles, dt_util.now().date(), local_tz
        )
        self.status.cycle = current
        self.status.previous_cycle = previous
        self.status.projected_total = projected
        self.status.latest_day = await self.hass.async_add_executor_job(
            self._compute_latest_day, dt_util.utcnow(), local_tz
        )

    # ------------------------------------------------------------------ runs
    async def async_fetch(self, start: date | None = None, download: bool = True) -> SapnStatus:
        """Download (optionally) and import from `start`, or from DAYS_BACK ago."""
        async with self._lock:
            local_tz = dt_util.get_default_time_zone()
            today = dt_util.now().date()
            self.status.last_attempt = dt_util.utcnow()
            try:
                if start is None:
                    start = today - timedelta(days=self.days_back)
                    last = await async_last_day(self.hass, self.nmi, local_tz)
                    if last is not None and last < start:
                        start = last
                if download:
                    text = await self.hass.async_add_executor_job(
                        fetch_nem12,
                        self.config_entry.data[CONF_EMAIL],
                        self.config_entry.data[CONF_PASSWORD],
                        self.nmi,
                        start - timedelta(days=2),
                        today + timedelta(days=1),
                    )
                    self._ingest(text)
                await self._async_import_from(start, local_tz)
            except SapnAuthError as err:
                self._login_rejected = True
                self.status.error = f"SAPN rejected the login: {err}"
                self.config_entry.async_start_reauth(self.hass)
            except (SapnError, Nem12Error, ValueError) as err:
                self.status.error = str(err)
                _LOGGER.warning("SAPN import failed: %s", err)
            else:
                self._login_rejected = False
                self.status.error = None
                self.status.last_success = dt_util.utcnow()
            self.status.data_through = self._data_through()
            await self._async_save()
            await self._async_update_cycles()
            self.async_set_updated_data(self.status)
            return self.status

    def missing_yesterday(self) -> bool:
        """True while the data stops before today's NEM12 date begins."""
        today = dt_util.utcnow().astimezone(NEM_TIME).date()
        through = self.status.data_through
        return through is None or through < datetime.combine(today, time(), NEM_TIME)

    async def async_scheduled_fetch(self, retries: int = CATCH_UP_RETRIES) -> None:
        """A timed run. While yesterday is still missing, try again every hour.

        Retries that would fall in the quiet hours wait for them to end.
        """
        self.async_cancel_catch_up()
        await self.async_fetch()
        if retries <= 0 or self._login_rejected or not self.missing_yesterday():
            return
        delay = catch_up_delay(dt_util.utcnow(), dt_util.get_default_time_zone())
        _LOGGER.debug(
            "SAPN data ends at %s; trying again in %d s (%d retries left)",
            self.status.data_through, delay, retries,
        )

        @callback
        def _retry(_now: datetime) -> None:
            self._catch_up = None
            self.config_entry.async_create_background_task(
                self.hass, self.async_scheduled_fetch(retries - 1), f"{DOMAIN} catch-up fetch"
            )

        # A run that finished while this one waited on the lock may have queued a retry.
        self.async_cancel_catch_up()
        self._catch_up = async_call_later(self.hass, delay, _retry)

    @callback
    def async_cancel_catch_up(self) -> None:
        """Drop a retry that has not started yet."""
        if self._catch_up is not None:
            self._catch_up()
            self._catch_up = None

    async def async_import_text(self, text: str) -> SapnStatus:
        """Import a NEM12 file the user downloaded themselves."""
        async with self._lock:
            local_tz = dt_util.get_default_time_zone()
            self.status.last_attempt = dt_util.utcnow()
            try:
                first, _last = self._ingest(text)
                await self._async_import_from(first, local_tz)
            except (SapnError, Nem12Error, ValueError) as err:
                self.status.error = str(err)
                raise
            else:
                self.status.error = None
                self.status.last_success = dt_util.utcnow()
            finally:
                self.status.data_through = self._data_through()
                await self._async_save()
                await self._async_update_cycles()
                self.async_set_updated_data(self.status)
            return self.status

    async def _async_import_from(self, start: date, local_tz: tzinfo) -> None:
        intervals = self._intervals(start - timedelta(days=2), None)
        if not intervals:
            raise SapnError(f"No cached SAPN data from {start}")
        priced = self._price(intervals, local_tz)
        increments = hourly_increments(priced, local_tz)
        first_row = floor_hour(local_midnight(start, local_tz))
        first_full = ceil_hour(intervals[0][0])
        result = await async_import(self.hass, self.nmi, increments, max(first_row, first_full))
        if result is None:
            raise SapnError(f"No complete hours to import from {start}")
        self.status.import_first, self.status.import_last, self.status.hours_imported = result
        _LOGGER.info(
            "Imported %d SAPN hours for %s (%s to %s UTC)",
            result[2], self.nmi, result[0].isoformat(), result[1].isoformat(),
        )

    async def async_bill_report(self, first: date, last: date) -> dict[str, Any]:
        """Rebuild a billing period from the cache."""
        local_tz = dt_util.get_default_time_zone()
        intervals = self._intervals(first - timedelta(days=1), last + timedelta(days=1))
        report = bill_report(self._price(intervals, local_tz), first, last)
        report["nmi"] = self.nmi
        return report

    @property
    def critical_peaks(self) -> list[tuple[datetime, datetime]]:
        """Stored critical peak events, oldest first, as UTC (start, end)."""
        return list(self._critical_peaks)

    async def async_set_critical_peak(
        self, start: datetime, end: datetime | None, *, add: bool
    ) -> None:
        """Add (or replace) or remove the event starting at `start`, then rebuild.

        Naive times are local. The statistics are re-imported from the event's
        local date so its credit lands in history; an event still in the future
        has nothing to rebuild yet and is priced as the data arrives.
        """
        start = dt_util.as_utc(start)
        async with self._lock:
            events = [event for event in self._critical_peaks if event[0] != start]
            if add:
                if end is None or dt_util.as_utc(end) <= start:
                    raise ValueError("A critical peak event must end after it starts")
                events.append((start, dt_util.as_utc(end)))
            elif len(events) == len(self._critical_peaks):
                raise ValueError(f"No critical peak event starts at {start.isoformat()}")
            self._critical_peaks = sorted(events)
            local_tz = dt_util.get_default_time_zone()
            try:
                await self._async_import_from(start.astimezone(local_tz).date(), local_tz)
            except SapnError as err:
                _LOGGER.debug("Critical peak event saved; nothing to re-import yet: %s", err)
            await self._async_save()
            await self._async_update_cycles()
            self.async_set_updated_data(self.status)
