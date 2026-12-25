"""Fetch, cache and import SAPN interval data for one NMI."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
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
    CONF_CONTROLLED_LOAD,
    CONF_CYCLE_LENGTH,
    CONF_CYCLE_START,
    CONF_CYCLE_UNIT,
    CONF_DAYS_BACK,
    CONF_NMI,
    DEFAULT_CONTROLLED_LOAD,
    DEFAULT_CYCLE_LENGTH,
    DEFAULT_CYCLE_UNIT,
    DEFAULT_DAYS_BACK,
    DOMAIN,
    NEM_TIME,
    STORE_RETENTION_DAYS,
    STORE_VERSION,
    SUBENTRY_PLAN,
)
from .importer import async_import, async_last_day
from .nem12 import Nem12Error, nem12_days, parse_nem12
from .plans import Plan, parse_plans
from .portal import SapnAuthError, SapnError, fetch_nem12
from .tariff import (
    ONE_DAY,
    PricedData,
    Reading,
    bill_report,
    ceil_hour,
    cycle_bounds,
    floor_hour,
    hourly_increments,
    local_midnight,
    plan_periods,
    price_readings,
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


def register_complete(entry: dict[str, Any], register: str) -> bool:
    """One register ("imp", "exp" or "cl") has a value for every interval of the day."""
    values = entry.get(register) or []
    return len(values) == 1440 // entry["step"] and None not in values


def plan_settings_on(plans: Sequence[dict[str, Any]], day_iso: str) -> dict[str, Any] | None:
    """The settings of the plan in force on a day. ISO dates sort as text."""
    started = [plan for plan in plans if (plan.get("start_date") or "") <= day_iso]
    return max(started, key=lambda plan: plan.get("start_date") or "", default=None)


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
        self._plan_settings = [
            dict(subentry.data)
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_PLAN
        ]
        self.plans: tuple[Plan, ...] = parse_plans(self._plan_settings)  # oldest first
        # The plan settings the imported statistics were priced with. None before plans
        # were settings: the ones that upgrade made give the same prices.
        self._priced_with: list[dict[str, Any]] | None = None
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
        self._priced_with = stored.get("plans")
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
                "plans": self._priced_with,
            }
        )

    def _ingest(self, text: str) -> tuple[date, date]:
        """Merge NEM12 text into the cache. Returns the NEM12 date range.

        A cached day is replaced only when the new read is at least as good
        (see `replaces`), so a partial re-download never undoes a full day.
        """
        days = nem12_days(
            parse_nem12(text),
            self.nmi,
            self.config_entry.options.get(CONF_CONTROLLED_LOAD, DEFAULT_CONTROLLED_LOAD),
        )
        if not days:
            raise Nem12Error("The NEM12 data held no intervals for this NMI")
        for day, entry in days.items():
            if replaces(entry, self._days.get(day.isoformat())):
                self._days[day.isoformat()] = entry
        return min(days), max(days)

    def _readings(self, first: date | None, last: date | None) -> list[Reading]:
        """Cached readings whose NEM12 date falls in [first, last]."""
        out: list[Reading] = []
        for day_iso in sorted(self._days):
            day = date.fromisoformat(day_iso)
            if (first and day < first) or (last and day > last):
                continue
            entry = self._days[day_iso]
            step = timedelta(minutes=entry["step"])
            midnight = datetime.combine(day, time(), NEM_TIME).astimezone(UTC)
            controlled = entry.get("cl") or [None] * len(entry["imp"])
            for index, values in enumerate(zip(entry["imp"], entry["exp"], controlled, strict=True)):
                if any(value is not None for value in values):
                    out.append(Reading(midnight + index * step, *(value or 0.0 for value in values)))
        return out

    def _price(self, readings: list[Reading], local_tz: tzinfo) -> PricedData:
        """Price readings with the stored events and each date's own plan."""
        return price_readings(readings, local_tz, self.plans, self._critical_peaks)

    # ---------------------------------------------------------------- cycles
    def _compute_cycles(
        self, today: date, local_tz: tzinfo
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, float | None]:
        """Bill so far this cycle, the previous full cycle, and a projection.

        Only NEM12 dates with every interval count, so SAPN's one-day lag never
        shows up as a half-billed day.
        """
        if (anchor := self.cycle_anchor) is None or not self._days:
            return None, None, None
        options = self.config_entry.options
        length = int(options.get(CONF_CYCLE_LENGTH, DEFAULT_CYCLE_LENGTH))
        unit = options.get(CONF_CYCLE_UNIT, DEFAULT_CYCLE_UNIT)
        start, end = cycle_bounds(anchor, length, unit, today)
        previous_start, previous_end = cycle_bounds(anchor, length, unit, start - ONE_DAY)
        readings = self._readings(previous_start - timedelta(days=2), None)
        # Each cached date knows its own interval length (5-minute downloads,
        # or half hours from a file imported by hand), so judge completeness per date.
        last_complete = max(
            (
                day
                for day_iso, entry in self._days.items()
                if previous_start <= (day := date.fromisoformat(day_iso)) <= today
                and day_complete(entry)
            ),
            default=None,
        )
        if not readings or last_complete is None:
            return None, None, None
        priced = self._price(readings, local_tz)
        changes = [plan.start for plan in self.plans if plan.start and start < plan.start <= end]
        # A cycle whose first days are not published yet has nothing billed.
        current = bill_report(priced, start, max(min(last_complete, end), start - ONE_DAY))
        current.update(
            cycle_start=start.isoformat(),
            cycle_end=end.isoformat(),
            days_in_cycle=(end - start).days + 1,
            data_to=last_complete.isoformat() if last_complete >= start else None,
            plan_change=changes[0].isoformat() if changes else None,
        )
        projected = self._project(current, start, end, readings, local_tz)
        previous = bill_report(priced, previous_start, previous_end)
        previous["complete"] = not previous["incomplete_days"] and not previous["unpriced_days"]
        return current, previous, projected

    def _project(
        self,
        current: dict[str, Any],
        start: date,
        end: date,
        readings: list[Reading],
        local_tz: tzinfo,
    ) -> float | None:
        """The whole cycle's bill if the days to come cost what the days so far did.

        When the plan changes inside the cycle, the days to come on each plan cost
        what the days so far would average on that plan.
        """
        days = current["days"]
        if days <= 0 or current["total"] is None:
            return None
        periods = plan_periods(self.plans, start, end)
        if len(periods) == 1:
            return round(current["total"] / days * current["days_in_cycle"], 2)
        ahead = start + timedelta(days=days)  # the first day not billed yet
        projected = current["total"]
        for plan, begin, finish in periods:
            left = (finish - max(ahead, begin)).days + 1
            if plan is not None and left > 0:
                always = (replace(plan, start=None),)
                priced = price_readings(readings, local_tz, always, self._critical_peaks)
                so_far = bill_report(priced, start, ahead - ONE_DAY)
                projected += so_far["total"] / days * left
        return round(projected, 2)

    def _registers(self, day: date) -> set[str]:
        """The registers a day should have: the ones the meter used that week.

        Homes without solar have no export register, and most have no controlled load.
        """
        week = [self._days.get((day - timedelta(days=n)).isoformat(), {}) for n in range(8)]
        return {"imp"} | {
            register
            for register in ("exp", "cl")
            if any(value is not None for entry in week for value in entry.get(register) or ())
        }

    def _compute_latest_day(self, now: datetime, local_tz: tzinfo) -> dict[str, Any] | None:
        """Summarise the newest finished NEM12 day with every register complete."""
        for day_iso in sorted(self._days, reverse=True):
            day = date.fromisoformat(day_iso)
            end = datetime.combine(day + ONE_DAY, time(), NEM_TIME)
            if end > now or not all(
                register_complete(self._days[day_iso], register) for register in self._registers(day)
            ):
                continue
            readings = []
            for offset in (-1, 0, 1):
                neighbour = day + timedelta(days=offset)
                cached = self._days.get(neighbour.isoformat())
                if cached and len(cached["imp"]) == len(cached["exp"]) == 1440 // cached["step"]:
                    readings.extend(self._readings(neighbour, neighbour))
            report = bill_report(self._price(readings, local_tz), day, day)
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
        readings = self._readings(start - timedelta(days=2), None)
        if not readings:
            raise SapnError(f"No cached SAPN data from {start}")
        increments = await self.hass.async_add_executor_job(
            lambda: hourly_increments(self._price(readings, local_tz), local_tz)
        )
        first_row = floor_hour(local_midnight(start, local_tz))
        first_full = ceil_hour(readings[0].start)
        # A statistic only the plans before an edit had stays flat over the days redone.
        plans = (*parse_plans(self._priced_with or ()), *self.plans)
        result = await async_import(
            self.hass, self.nmi, plans, increments, max(first_row, first_full)
        )
        if result is None:
            raise SapnError(f"No complete hours to import from {start}")
        self.status.import_first, self.status.import_last, self.status.hours_imported = result
        _LOGGER.info(
            "Imported %d SAPN hours for %s (%s to %s UTC)",
            result[2], self.nmi, result[0].isoformat(), result[1].isoformat(),
        )

    async def async_apply_plan_changes(self) -> None:
        """Rebuild the statistics from the first stored day that changed price.

        Plans can be added, edited or removed at any time, for days already
        imported too. Nothing is downloaded.
        """
        old, new = self._priced_with, self._plan_settings
        changed = [
            day
            for day in self._days
            if old is not None and plan_settings_on(old, day) != plan_settings_on(new, day)
        ]
        if changed:
            await self.async_fetch(start=date.fromisoformat(min(changed)), download=False)
            if self.status.error:
                return  # try again at the next start
        if old != new:
            self._priced_with = new
            async with self._lock:
                await self._async_save()

    async def async_bill_report(self, first: date, last: date) -> dict[str, Any]:
        """Rebuild a billing period from the cache."""
        local_tz = dt_util.get_default_time_zone()
        readings = self._readings(first - ONE_DAY, last + ONE_DAY)
        report = bill_report(self._price(readings, local_tz), first, last)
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
