"""Price interval data with a meter's electricity plans.

Pure Python with no Home Assistant imports, so it can be tested on its own.
Nothing here is specific to a retailer: see plans.py for what a plan holds.
"""

from __future__ import annotations

from calendar import monthrange
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, NamedTuple

from .const import CYCLE_MONTHS, GST_DIVISOR, NEM_TIME
from .plans import DailyCredit, Plan, Rate

HOUR = timedelta(hours=1)
ONE_DAY = timedelta(days=1)


class Reading(NamedTuple):
    """One metering interval: its UTC start, and the kWh each register counted."""

    start: datetime
    imported: float
    exported: float = 0.0
    controlled: float = 0.0  # controlled load, such as off-peak hot water


@dataclass(slots=True)
class BilledDay:
    """One NEM12 date: its metered kWh, and how much fell on each of its plan's rates."""

    plan: Plan | None
    step: timedelta
    intervals: int = 0
    imported: float = 0.0
    exported: float = 0.0
    event_export: float = 0.0
    # (list in the plan, rate key) -> [kWh within the daily amount, kWh past it]
    used: dict[tuple[str, str], list[float]] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        """NEM time has no daylight saving, so a whole date is always 24 hours."""
        return self.intervals >= round(ONE_DAY / self.step)


@dataclass(slots=True)
class CreditDay:
    """A daily credit's test for one local day, with the evidence behind it."""

    credit: DailyCredit
    covered: timedelta = timedelta()  # how much of the window has readings
    complete: bool = False
    earned: bool = False
    total: float = 0.0  # import kWh across the whole window
    export_total: float = 0.0
    hours: dict[int, list[float]] = field(default_factory=dict)  # 18 -> [import, export]
    halves: dict[str, list[float]] = field(default_factory=dict)  # "18:30" -> [import, export]

    def add(self, local: datetime, reading: Reading, step: timedelta) -> None:
        """Count one interval that starts inside the window."""
        self.covered += step
        for group, slot in (
            (self.hours, local.hour),
            (self.halves, f"{local.hour:02d}:{local.minute // 30 * 30:02d}"),
        ):
            pair = group.setdefault(slot, [0.0, 0.0])
            pair[0] += reading.imported
            pair[1] += reading.exported

    def judge(self, day: date, local_tz: tzinfo) -> None:
        """Decide the day: earned when the whole window is in and import is under the limit."""
        self.total = round(sum(pair[0] for pair in self.hours.values()), 4)
        self.export_total = round(sum(pair[1] for pair in self.hours.values()), 4)
        start, end = (
            local_time(day, minute, local_tz) for minute in (self.credit.start, self.credit.end)
        )
        self.complete = self.covered >= end - start
        self.earned = self.complete and self.total < round(self.credit.limit_kwh, 4)

    @property
    def worst_hour(self) -> int:
        """The local clock hour with the most import."""
        return max(self.hours, key=lambda hour: round(self.hours[hour][0], 4))

    def as_dict(self, day: date) -> dict[str, Any]:
        """The evidence, for a report or a sensor's attributes."""
        hours, halves = sorted(self.hours.items()), sorted(self.halves.items())
        return {
            "date": day.isoformat(),
            "earned": self.earned,
            "complete": self.complete,
            "limit_kwh": round(self.credit.limit_kwh, 4),
            "import_kwh": self.total,
            "export_kwh": self.export_total,
            "import_by_hour": {str(hour): round(pair[0], 4) for hour, pair in hours},
            "export_by_hour": {str(hour): round(pair[1], 4) for hour, pair in hours},
            "import_by_half_hour": {slot: round(pair[0], 4) for slot, pair in halves},
            "export_by_half_hour": {slot: round(pair[1], 4) for slot, pair in halves},
        }


@dataclass
class PricedData:
    """All readings for a period, priced."""

    step: timedelta
    plans: Sequence[Plan]
    days: dict[date, BilledDay] = field(default_factory=dict)  # by NEM12 date
    # Statistics per UTC hour, before supply and daily credits.
    hours: dict[datetime, Counter[str]] = field(default_factory=dict)
    local_days: set[date] = field(default_factory=set)
    # Credit key -> local day -> its test.
    credits: dict[str, dict[date, CreditDay]] = field(default_factory=dict)
    critical_peaks: list[tuple[datetime, datetime]] = field(default_factory=list)  # local time


def energy_statistics(plans: Iterable[Plan]) -> dict[str, str]:
    """The kWh statistics these plans need: key to display name."""
    out = {"grid_import": "grid import", "grid_export": "grid export"}
    events = False
    for plan in plans:
        for rate in (*plan.usage.rates, *plan.controlled_load.rates):
            out[f"import_{rate.key}"] = f"import {rate.name}"
        for rate in plan.feed_in.rates:
            out[f"export_{rate.key}"] = f"feed-in {rate.name}"
        for rate in plan.export_bonus:
            out[f"export_{rate.key}"] = f"{rate.name} export bonus"
        events = events or bool(plan.event_rate)
    if events:
        out["export_critical_peak"] = "critical peak export"
    return out


def money_statistics(plans: Sequence[Plan]) -> dict[str, str]:
    """The dollar statistics these plans need: key to display name. None without a plan."""
    if not plans:
        return {}
    out = {
        "import_cost": "import cost",
        "export_credit": "export credit",
        "supply_charge": "supply charge",
    }
    for plan in plans:
        for credit in plan.daily_credits:
            out[f"{credit.key}_credit"] = f"{credit.name} credit"
    if any(plan.event_rate for plan in plans):
        out["critical_peak_credit"] = "critical peak credit"
    if any(plan.discount for plan in plans):
        out["discount"] = "discount"
    out["bill_total"] = "bill total"
    return out


def steps_by(
    starts: Sequence[datetime], key: Callable[[datetime], date], fallback: timedelta
) -> dict[date, timedelta]:
    """The usual gap between interval starts within each group (day).

    Cached days can mix 5-minute downloads with a hand-imported file's
    half hours, so completeness is judged against each day's own step.
    """
    groups: dict[date, list[datetime]] = defaultdict(list)
    for start in starts:
        groups[key(start)].append(start)
    steps: dict[date, timedelta] = {}
    for group, times in groups.items():
        times.sort()
        gaps = Counter(b - a for a, b in zip(times, times[1:], strict=False))
        steps[group] = gaps.most_common(1)[0][0] if gaps else fallback
    return steps


def floor_hour(moment: datetime) -> datetime:
    """Floor an aware datetime to the start of its UTC hour."""
    moment = moment.astimezone(UTC)
    return moment.replace(minute=0, second=0, microsecond=0)


def ceil_hour(moment: datetime) -> datetime:
    """Ceil an aware datetime to the next UTC hour boundary (or itself)."""
    floored = floor_hour(moment)
    return floored if floored == moment.astimezone(UTC) else floored + HOUR


def local_midnight(day: date, local_tz: tzinfo) -> datetime:
    """Return local midnight for a date as an aware datetime."""
    return datetime.combine(day, time(), local_tz)


def local_time(day: date, minute: int, local_tz: tzinfo) -> datetime:
    """The UTC moment a local clock shows `minute` minutes past midnight on `day`."""
    wall = datetime.combine(day, time()) + timedelta(minutes=minute)
    return wall.replace(tzinfo=local_tz).astimezone(UTC)


def nem_date(moment: datetime) -> date:
    """The NEM12 date an interval starting at `moment` is filed under."""
    return moment.astimezone(NEM_TIME).date()


def plan_on(plans: Sequence[Plan], day: date) -> Plan | None:
    """The plan that bills this NEM12 date: the last to have started. `plans` is oldest first."""
    return next(
        (plan for plan in reversed(plans) if plan.start is None or plan.start <= day), None
    )


def plan_periods(
    plans: Sequence[Plan], first: date, last: date
) -> list[tuple[Plan | None, date, date]]:
    """[first, last] split wherever the plan changes, oldest part first."""
    starts = [first, *(plan.start for plan in plans if plan.start and first < plan.start <= last)]
    ends = [*(start - ONE_DAY for start in starts[1:]), last]
    return [(plan_on(plans, start), start, end) for start, end in zip(starts, ends, strict=True)]


def _priced_uses(
    plan: Plan, reading: Reading, weekday: int, minute: int
) -> Iterator[tuple[str, Rate, float]]:
    """Every rate one interval counts towards: the plan's list, the rate and the kWh."""
    for name, table, kwh in (
        ("usage", plan.usage, reading.imported),
        ("controlled_load", plan.controlled_load, reading.controlled),
        ("feed_in", plan.feed_in, reading.exported),
    ):
        if kwh and (rate := table.at(weekday, minute)) is not None:
            yield name, rate, kwh
    if reading.exported:
        for rate in plan.export_bonus:
            if rate.applies(weekday, minute):
                yield "export_bonus", rate, reading.exported


def price_readings(
    readings: Iterable[Reading],
    local_tz: tzinfo,
    plans: Sequence[Plan],
    critical_peaks: Sequence[tuple[datetime, datetime]] = (),
) -> PricedData:
    """Price readings with the plan in force on each NEM12 date.

    An interval belongs to the rate in force when it starts, by the local clock.
    `critical_peaks` are (start, end) event windows as aware datetimes: export in
    an interval that starts inside one, end excluded, earns the plan's event rate
    as well as its feed-in. A daily amount starts again with each NEM12 date, the
    day bills are made of.
    """
    ordered = sorted({reading.start: reading for reading in readings}.values())
    starts = [reading.start for reading in ordered]
    gaps = Counter(b - a for a, b in zip(starts, starts[1:], strict=False))
    step = gaps.most_common(1)[0][0] if gaps else timedelta(minutes=30)
    steps = steps_by(starts, nem_date, step)
    data = PricedData(
        step=step,
        plans=plans,
        credits={credit.key: {} for plan in plans for credit in plan.daily_credits},
        critical_peaks=sorted(
            (begin.astimezone(local_tz), finish.astimezone(local_tz))
            for begin, finish in critical_peaks
        ),
    )
    for reading in ordered:
        day = nem_date(reading.start)
        if (billed := data.days.get(day)) is None:
            billed = data.days[day] = BilledDay(plan_on(plans, day), steps[day])
        hour = data.hours.setdefault(floor_hour(reading.start), Counter())
        local = reading.start.astimezone(local_tz)
        data.local_days.add(local.date())
        imported = reading.imported + reading.controlled
        billed.intervals += 1
        billed.imported += imported
        billed.exported += reading.exported
        hour["grid_import"] += imported
        hour["grid_export"] += reading.exported
        if (plan := billed.plan) is None:
            continue
        if reading.controlled and not plan.controlled_load.rates:
            # The plan has no price of its own for this circuit, so it is normal usage.
            reading = reading._replace(imported=imported, controlled=0.0)
        minute = local.hour * 60 + local.minute
        for name, rate, kwh in _priced_uses(plan, reading, local.weekday(), minute):
            used = billed.used.setdefault((name, rate.key), [0.0, 0.0])
            within, past = rate.split(used[0], kwh)
            if name == "export_bonus" and rate.price_after is None:
                past = 0.0  # a bonus with a daily amount simply stops there
            used[0] += within
            used[1] += past
            amount = within * rate.price + past * (rate.price_after or 0.0)
            if name in ("usage", "controlled_load"):
                hour[f"import_{rate.key}"] += within + past
                hour["import_cost"] += amount
                hour["discount"] += amount * plan.discount / 100
            else:
                hour[f"export_{rate.key}"] += within + past
                hour["export_credit"] += amount
        if plan.event_rate and any(b <= reading.start < f for b, f in critical_peaks):
            billed.event_export += reading.exported
            hour["export_critical_peak"] += reading.exported
            hour["critical_peak_credit"] += reading.exported * plan.event_rate
        for credit in plan.daily_credits:
            if credit.start <= minute < credit.end:
                days = data.credits[credit.key]
                days.setdefault(local.date(), CreditDay(credit)).add(local, reading, steps[day])
    for days in data.credits.values():
        for day, test in days.items():
            test.judge(day, local_tz)
    return data


def hourly_increments(data: PricedData, local_tz: tzinfo) -> dict[datetime, dict[str, float]]:
    """Every statistic for every UTC hour, including daily supply and credits.

    Home Assistant keeps hourly statistics on UTC hours. Supply is booked in the
    first UTC hour that starts on or after local midnight, and a daily credit in
    the hour holding the end of its window, so both land on the right local day.
    """
    if not data.hours:
        return {}
    keys = (*energy_statistics(data.plans), *money_statistics(data.plans))
    hours: dict[datetime, dict[str, float]] = {}
    cursor, last = min(data.hours), max(data.hours)
    while cursor <= last:
        found = data.hours.get(cursor, {})
        hours[cursor] = {key: found.get(key, 0.0) for key in keys}
        cursor += HOUR
    for day in data.local_days:
        slot = ceil_hour(local_midnight(day, local_tz))
        if slot in hours and (plan := plan_on(data.plans, day)) is not None:
            hours[slot]["supply_charge"] += plan.daily_charge
            if plan.discount:
                hours[slot]["discount"] += plan.daily_charge * plan.discount / 100
    for key, days in data.credits.items():
        for day, test in days.items():
            slot = floor_hour(local_time(day, test.credit.end, local_tz) - timedelta(minutes=1))
            if test.earned and slot in hours:
                hours[slot][f"{key}_credit"] += test.credit.amount
    if data.plans:
        credits = ("export_credit", "critical_peak_credit", "discount") + tuple(
            f"{key}_credit" for key in data.credits
        )
        for bucket in hours.values():
            bucket["bill_total"] = (
                bucket["import_cost"]
                + bucket["supply_charge"]
                - sum(bucket.get(key, 0.0) for key in credits)
            )
    return hours


def half_up(value: float, places: int = 2) -> float:
    """Round as invoices do: halves go up, away from zero.

    Python's round() sends halves to the even digit and trips on binary floats,
    so 1.835 kWh came out 1.83 against an invoice's 1.84. Trimming float noise
    first makes 1.8349999999 read as 1.835. Adding 0.0 turns -0.0 (a credit that
    rounds away) into 0.0.
    """
    exact = Decimal(repr(round(value, 9)))
    return float(exact.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)) + 0.0


def cents(value: float) -> float:
    """Round money to the cent, half up."""
    return half_up(value, 2)


def _add_months(day: date, months: int) -> date:
    """The same day of the month `months` later, or that month's last day."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def cycle_bounds(anchor: date, length: int, unit: str, day: date) -> tuple[date, date]:
    """First and last day of the billing cycle containing `day`.

    `anchor` is any known cycle start. Cycles repeat either side of it, every
    `length` days, or on the same day of the month every `length` months.
    """
    if unit != CYCLE_MONTHS:
        start = day - timedelta(days=(day - anchor).days % length)
        return start, start + timedelta(days=length - 1)
    months = (day.year - anchor.year) * 12 + day.month - anchor.month
    months -= months % length
    if _add_months(anchor, months) > day:
        months -= length
    return _add_months(anchor, months), _add_months(anchor, months + length) - ONE_DAY


def _plan_lines(
    plan: Plan, days: int, billed: Sequence[BilledDay], credit_days: dict[str, int]
) -> list[dict[str, Any]]:
    """One plan's bill lines: supply, usage, export, credits, then any discount."""
    lines: list[dict[str, Any]] = []

    def add(
        kind: str, key: str, description: str, quantity: float, unit: str, rate: float
    ) -> None:
        lines.append(
            {
                "kind": kind,
                "key": key,
                "description": description,
                "quantity": quantity,
                "unit": unit,
                "rate": rate,
                "total": cents(quantity * rate),
                "plan": plan.name,
            }
        )

    def add_rates(kind: str, rates: Iterable[Rate], sign: int) -> None:
        for rate in rates:
            pairs = [day.used[kind, rate.key] for day in billed if (kind, rate.key) in day.used]
            within, past = (half_up(sum(pair[n] for pair in pairs)) for n in (0, 1))
            # 0.0 + keeps a free rate from showing as -0.0.
            price, after = (0.0 + sign * value for value in (rate.price, rate.price_after or 0.0))
            if rate.daily_kwh is None or rate.price_after is None:
                add(kind, rate.key, rate.line, within, "kWh", price)
            else:
                first = f"{rate.line} - First {rate.daily_kwh:.2f} kWh/Day"
                add(kind, rate.key, first, within, "kWh", price)
                add(kind, rate.key, f"{rate.line} - Balance", past, "kWh", after)

    add("supply", "supply", "Daily Charge", days, "Days", plan.daily_charge)
    add_rates("usage", plan.usage.rates, 1)
    add_rates("controlled_load", plan.controlled_load.rates, 1)
    charges = sum(line["total"] for line in lines)
    add_rates("export_bonus", plan.export_bonus, -1)
    add_rates("feed_in", plan.feed_in.rates, -1)
    for credit in plan.daily_credits:
        earned = credit_days.get(credit.key, 0)
        add("daily_credit", credit.key, credit.line, earned, "Days", 0.0 - credit.amount)
    event_kwh = half_up(sum(day.event_export for day in billed))
    if event_kwh > 0:
        # Only a period with export during an event has this line.
        add(
            "event", "critical_peak", f"Critical Peak - Export (${plan.event_rate:g}/kWh)",
            event_kwh, "kWh", 0.0 - plan.event_rate,
        )
    if plan.discount:
        add("discount", "discount", "Discount", plan.discount, "%", 0.0 - charges / 100)
    return lines


def _gst(lines: Iterable[dict[str, Any]]) -> float:
    """The GST inside a bill: line totals less their ex-GST amounts, each rounded.

    Credits for export and the like carry none. A discount takes some back off.
    """
    taxed = [line for line in lines if line["rate"] > 0 or line["kind"] == "discount"]
    return cents(
        sum(line["total"] for line in taxed)
        - sum(cents(line["quantity"] * line["rate"] / GST_DIVISOR) for line in taxed)
    )


def _credit_report(days: dict[date, CreditDay]) -> dict[str, Any]:
    """Which days earned a daily credit, which missed it, and the evidence."""
    tests = sorted(days.items())
    return {
        "earned": [day.isoformat() for day, test in tests if test.earned],
        "missed": [
            {
                "date": day.isoformat(),
                "kwh": test.total,
                "hour": test.worst_hour,
                "hour_kwh": round(test.hours[test.worst_hour][0], 4),
            }
            for day, test in tests
            if test.complete and not test.earned
        ],
        "pending": [day.isoformat() for day, test in tests if not test.complete],
        "days": [test.as_dict(day) for day, test in tests],
    }


def bill_report(data: PricedData, first: date, last: date) -> dict[str, Any]:
    """Rebuild a bill's lines, GST and daily credits for a period.

    Bills cover whole NEM12 dates, midnight to midnight in NEM time (23:30 to
    23:30 in Adelaide outside daylight saving), and price each interval by local
    clock time. Daily credits go by the local date.

    A period that changes plan partway lists the first plan's lines, then the
    next one's, each covering its own dates. Every line names its plan. Days
    before the first plan have no lines and are counted in `unpriced_days`.
    """
    dates = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    part = {day: data.days[day] for day in dates if day in data.days}
    tests = {
        key: {day: test for day, test in days.items() if first <= day <= last}
        for key, days in data.credits.items()
    }
    lines: list[dict[str, Any]] = []
    unpriced = 0
    for plan, begin, end in plan_periods(data.plans, first, last):
        length = (end - begin).days + 1
        if plan is None:
            unpriced += length
            continue
        earned = {
            key: sum(test.earned for day, test in days.items() if begin <= day <= end)
            for key, days in tests.items()
        }
        billed = [day_data for day, day_data in part.items() if begin <= day <= end]
        lines += _plan_lines(plan, length, billed, earned)
    period_start = datetime.combine(first, time(), NEM_TIME)
    period_end = datetime.combine(last + ONE_DAY, time(), NEM_TIME)
    return {
        "start_date": first.isoformat(),
        "end_date": last.isoformat(),
        "days": len(dates),
        "interval_minutes": int(data.step.total_seconds() // 60),
        "lines": lines,
        # Without a plan there is nothing to price, which is not a bill of $0.
        "total": cents(sum(line["total"] for line in lines)) if lines else None,
        "gst": _gst(lines) if lines else None,
        "metered": {
            "import_kwh": half_up(sum(day.imported for day in part.values())),
            "export_kwh": half_up(sum(day.exported for day in part.values())),
        },
        "daily_credits": {key: _credit_report(days) for key, days in tests.items()},
        "critical_peak": {
            "export_kwh": half_up(sum(day.event_export for day in part.values())),
            "events": [
                {"start": begin.isoformat(), "end": finish.isoformat()}
                for begin, finish in data.critical_peaks
                if begin < period_end and finish > period_start
            ],
        },
        "incomplete_days": [
            day.isoformat() for day in dates if day not in part or not part[day].complete
        ],
        "unpriced_days": unpriced,
    }
