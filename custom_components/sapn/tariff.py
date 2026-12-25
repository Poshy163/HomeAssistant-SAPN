"""Price interval data against GloBird's ZEROHERO and FOUR4FREE plans.

Pure Python with no Home Assistant imports, so it can be tested on its own.
All interval timestamps passed in are timezone-aware UTC datetimes.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from .const import (
    ALL_STATS,
    CRITICAL_PEAK_EXPORT_RATE,
    FIT_RATE,
    FIT_WINDOW,
    FOUR4FREE,
    FOUR4FREE_FIT_BALANCE_RATE,
    FOUR4FREE_FIT_DAILY_KWH,
    FOUR4FREE_FIT_RATE,
    FOUR4FREE_IMPORT_BANDS,
    FOUR4FREE_OFFPEAK_BALANCE_RATE,
    FOUR4FREE_OFFPEAK_DAILY_KWH,
    FOUR4FREE_SHOULDER_RATE,
    FOUR4FREE_SUPPLY_PER_DAY,
    GST_DIVISOR,
    IMPORT_BANDS,
    NEM_TIME,
    SHOULDER_RATE,
    SUPER_DAILY_CAP_KWH,
    SUPER_TOPUP,
    SUPER_WINDOW,
    SUPPLY_PER_DAY,
    ZEROHERO,
    ZEROHERO_CREDIT,
    ZEROHERO_MAX_KWH_PER_HOUR,
    ZEROHERO_WINDOW,
)

HOUR = timedelta(hours=1)
CRITICAL_PEAK_LINE = "Critical Peak - Export ($1/kWh)"
# FOUR4FREE's invoice lines, named as in GloBird's plan document.
OFFPEAK_FIRST_LINE = "Off-peak Usage - First 30.00 kWh/Day"
OFFPEAK_BALANCE_LINE = "Off-peak Usage - Balance"
FIT_FIRST_LINE = "Solar/Generation Feed in (4pm-11pm) - First 30.00 kWh/Day"
FIT_BALANCE_LINE = "Solar/Generation Feed in (4pm-11pm) - Balance"


@dataclass(slots=True)
class PricedInterval:
    """One metering interval with its local classification and values."""

    utc: datetime
    day: date
    hour: int
    values: dict[str, float]
    plan: str = ZEROHERO
    # FOUR4FREE only: the part past the daily amount, already inside `values`.
    offpeak_over: float = 0.0
    fit_over: float = 0.0


@dataclass(slots=True)
class ZeroHeroDay:
    """GloBird's ZeroHero test for one local day, with the evidence behind it."""

    earned: bool
    complete: bool
    hours: dict[int, float]  # import kWh per local clock hour of the window
    worst_hour: int | None
    total: float = 0.0  # import kWh across the whole window
    exports: dict[int, float] = field(default_factory=dict)
    export_total: float = 0.0
    halves: dict[str, tuple[float, float]] = field(default_factory=dict)  # "18:30" -> (import, export)


@dataclass
class PricedData:
    """All intervals for a period, priced, plus the ZeroHero verdicts."""

    step: timedelta
    intervals: list[PricedInterval] = field(default_factory=list)
    zerohero: dict[date, ZeroHeroDay] = field(default_factory=dict)
    critical_peaks: list[tuple[datetime, datetime]] = field(default_factory=list)  # local time
    four4free_start: date | None = None

    def plan_on(self, day: date) -> str:
        """The plan that bills this NEM12 date."""
        start = self.four4free_start
        return FOUR4FREE if start is not None and day >= start else ZEROHERO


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


def _within_limit(used: float, amount: float, limit: float) -> float:
    """How much of `amount` still fits under a daily limit after `used`."""
    return min(amount, max(limit - used, 0.0))


def price_intervals(
    intervals: list[tuple[datetime, float, float]],
    local_tz: tzinfo,
    critical_peaks: Sequence[tuple[datetime, datetime]] = (),
    four4free_start: date | None = None,
) -> PricedData:
    """Classify and price (utc_start, import_kwh, export_kwh) intervals.

    `critical_peaks` are (start, end) event windows as aware datetimes. An
    interval starting inside one, start inclusive and end exclusive, earns
    the critical peak rate on its export as well as its normal feed-in.

    NEM12 dates from `four4free_start` on are priced on FOUR4FREE, and every
    other date on ZEROHERO.
    """
    ordered = sorted({start: (imp, exp) for start, imp, exp in intervals}.items())
    diffs = Counter(b[0] - a[0] for a, b in zip(ordered, ordered[1:], strict=False))
    step = diffs.most_common(1)[0][0] if diffs else timedelta(minutes=30)
    data = PricedData(
        step=step,
        critical_peaks=sorted(
            (begin.astimezone(local_tz), finish.astimezone(local_tz))
            for begin, finish in critical_peaks
        ),
        four4free_start=four4free_start,
    )

    super_used: dict[date, float] = defaultdict(float)
    offpeak_used: dict[date, float] = defaultdict(float)
    fit_used: dict[date, float] = defaultdict(float)
    zh_sums: dict[date, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    zh_exports: dict[date, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    zh_counts: dict[date, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    zh_halves: dict[date, dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))

    for start, (imp, exp) in ordered:
        local = start.astimezone(local_tz)
        day, hour = local.date(), local.hour
        plan = data.plan_on(nem_date(start))
        four4free = plan == FOUR4FREE
        band, rate = "shoulder", FOUR4FREE_SHOULDER_RATE if four4free else SHOULDER_RATE
        bands = FOUR4FREE_IMPORT_BANDS if four4free else IMPORT_BANDS
        for name, (first, last, band_rate) in bands.items():
            if first <= hour < last:
                band, rate = name, band_rate
        in_fit = FIT_WINDOW[0] <= hour < FIT_WINDOW[1]
        fit_kwh = exp if in_fit else 0.0
        super_kwh = offpeak_over = fit_over = 0.0
        if four4free:
            # Both windows sit inside one NEM12 date, so the local date counts the day.
            if band == "offpeak":
                offpeak_over = imp - _within_limit(offpeak_used[day], imp, FOUR4FREE_OFFPEAK_DAILY_KWH)
                offpeak_used[day] += imp
            fit_over = fit_kwh - _within_limit(fit_used[day], fit_kwh, FOUR4FREE_FIT_DAILY_KWH)
            fit_used[day] += fit_kwh
            import_cost = (imp - offpeak_over) * rate + offpeak_over * FOUR4FREE_OFFPEAK_BALANCE_RATE
            export_credit = (
                (fit_kwh - fit_over) * FOUR4FREE_FIT_RATE + fit_over * FOUR4FREE_FIT_BALANCE_RATE
            )
        else:
            if SUPER_WINDOW[0] <= hour < SUPER_WINDOW[1]:
                super_kwh = _within_limit(super_used[day], exp, SUPER_DAILY_CAP_KWH)
                super_used[day] += exp
            import_cost = imp * rate
            export_credit = fit_kwh * FIT_RATE + super_kwh * SUPER_TOPUP
        critical_kwh = (
            exp if any(begin <= start < finish for begin, finish in critical_peaks) else 0.0
        )
        values = {
            "grid_import": imp,
            "grid_export": exp,
            "import_peak": imp if band == "peak" else 0.0,
            "import_offpeak": imp if band == "offpeak" else 0.0,
            "import_shoulder": imp if band == "shoulder" else 0.0,
            "export_4pm_11pm": fit_kwh,
            "export_11pm_4pm": 0.0 if in_fit else exp,
            "export_super": super_kwh,
            "export_critical_peak": critical_kwh,
            "import_cost": import_cost,
            "export_credit": export_credit,
            "critical_peak_credit": critical_kwh * CRITICAL_PEAK_EXPORT_RATE,
        }
        data.intervals.append(
            PricedInterval(start, day, hour, values, plan, offpeak_over, fit_over)
        )
        if not four4free and ZEROHERO_WINDOW[0] <= hour < ZEROHERO_WINDOW[1]:
            zh_sums[day][hour] += imp
            zh_exports[day][hour] += exp
            zh_counts[day][hour] += 1
            half = zh_halves[day][f"{hour:02d}:{local.minute // 30 * 30:02d}"]
            half[0] += imp
            half[1] += exp

    # GloBird's threshold is 0.03 kWh/hour averaged over the window, so a night
    # earns the credit when the whole 6-9pm window draws under 0.09 kWh. One
    # busy hour does not cost the night: GloBird credited 18 Sep 2026 with
    # 0.045 kWh in its worst hour and missed 14 Sep with 0.041.
    window = range(ZEROHERO_WINDOW[0], ZEROHERO_WINDOW[1])
    limit = round(ZEROHERO_MAX_KWH_PER_HOUR * len(window), 4)
    day_steps = steps_by(
        [start for start, _ in ordered], lambda moment: moment.astimezone(local_tz).date(), step
    )
    for day, sums in zh_sums.items():
        hours = {h: round(v, 4) for h, v in sums.items()}
        exports = {h: round(v, 4) for h, v in zh_exports[day].items()}
        total = round(sum(sums.values()), 4)
        needed = max(int(round(HOUR / day_steps.get(day, step))), 1)
        complete = all(zh_counts[day].get(h, 0) >= needed for h in window)
        earned = complete and total < limit
        worst = max(hours, key=lambda h: hours[h]) if hours else None
        halves = {
            slot: (round(pair[0], 4), round(pair[1], 4))
            for slot, pair in sorted(zh_halves[day].items())
        }
        data.zerohero[day] = ZeroHeroDay(
            earned, complete, hours, worst, total, exports, round(sum(exports.values()), 4), halves
        )
    return data


def hourly_increments(data: PricedData, local_tz: tzinfo) -> dict[datetime, dict[str, float]]:
    """Sum every statistic per UTC hour, including daily supply and ZeroHero.

    Home Assistant keeps hourly statistics on UTC hours. Supply is booked in the
    first UTC hour that starts on or after local midnight, and a ZeroHero credit
    in the hour holding the end of the window, so both land on the right local day.
    """
    if not data.intervals:
        return {}
    first = floor_hour(data.intervals[0].utc)
    last = floor_hour(data.intervals[-1].utc)
    hours: dict[datetime, dict[str, float]] = {}
    cursor = first
    while cursor <= last:
        hours[cursor] = dict.fromkeys(ALL_STATS, 0.0)
        cursor += HOUR
    for interval in data.intervals:
        bucket = hours[floor_hour(interval.utc)]
        for key, value in interval.values.items():
            bucket[key] += value
    for day in sorted({i.day for i in data.intervals}):
        slot = ceil_hour(local_midnight(day, local_tz))
        if slot in hours:
            hours[slot]["supply_charge"] += (
                FOUR4FREE_SUPPLY_PER_DAY if data.plan_on(day) == FOUR4FREE else SUPPLY_PER_DAY
            )
    for day, verdict in data.zerohero.items():
        if verdict.earned:
            close = datetime.combine(day, time(ZEROHERO_WINDOW[1] - 1, 59), local_tz)
            slot = floor_hour(close)
            if slot in hours:
                hours[slot]["zerohero_credit"] += ZEROHERO_CREDIT
    for bucket in hours.values():
        bucket["bill_total"] = (
            bucket["import_cost"]
            + bucket["supply_charge"]
            - bucket["export_credit"]
            - bucket["zerohero_credit"]
            - bucket["critical_peak_credit"]
        )
    return hours


def half_up(value: float, places: int = 2) -> float:
    """Round like GloBird's invoices: halves go up, away from zero.

    Python's round() sends halves to the even digit and trips on binary floats,
    so September 2026's 1.835 kWh of super export came out 1.83 against the
    invoice's 1.84. Trimming float noise first makes 1.8349999999 read as 1.835.
    Adding 0.0 turns -0.0 (a credit that rounds away) into 0.0.
    """
    exact = Decimal(repr(round(value, 9)))
    return float(exact.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)) + 0.0


def cents(value: float) -> float:
    """Round money to the cent, half up."""
    return half_up(value, 2)


def nem_date(moment: datetime) -> date:
    """The NEM12 date an interval starting at `moment` is filed under."""
    return moment.astimezone(NEM_TIME).date()


def cycle_bounds(anchor: date, length: int, day: date) -> tuple[date, date]:
    """First and last day of the billing cycle containing `day`.

    `anchor` is any known cycle start; cycles repeat every `length` days either side.
    """
    start = day - timedelta(days=(day - anchor).days % length)
    return start, start + timedelta(days=length - 1)


def _plan_periods(data: PricedData, first: date, last: date) -> list[tuple[str, date, date]]:
    """[first, last] split where the plan changes, oldest part first."""
    change = data.four4free_start
    if change is None or not first < change <= last:
        return [(data.plan_on(first), first, last)]
    return [(ZEROHERO, first, change - timedelta(days=1)), (FOUR4FREE, change, last)]


def _kwh(part: Sequence[PricedInterval], key: str) -> float:
    """One quantity summed over `part` and rounded like the invoice."""
    return half_up(sum(i.values[key] for i in part), 2)


def _plan_lines(
    plan: str, days: int, part: Sequence[PricedInterval], zerohero_days: int
) -> list[dict[str, Any]]:
    """One plan's invoice lines, in GloBird's order."""
    if plan == FOUR4FREE:
        free_over = sum(i.offpeak_over for i in part)
        fit_over = sum(i.fit_over for i in part)
        free = half_up(sum(i.values["import_offpeak"] for i in part) - free_over)
        fit = half_up(sum(i.values["export_4pm_11pm"] for i in part) - fit_over)
        # The plan also lists a "Meter Charge" of $0.00 a day, left out here.
        lines = [
            ("Daily Charge", days, "Days", FOUR4FREE_SUPPLY_PER_DAY),
            ("Peak Usage", _kwh(part, "import_peak"), "kWh", FOUR4FREE_IMPORT_BANDS["peak"][2]),
            (OFFPEAK_FIRST_LINE, free, "kWh", FOUR4FREE_IMPORT_BANDS["offpeak"][2]),
            (OFFPEAK_BALANCE_LINE, half_up(free_over), "kWh", FOUR4FREE_OFFPEAK_BALANCE_RATE),
            ("Shoulder Usage", _kwh(part, "import_shoulder"), "kWh", FOUR4FREE_SHOULDER_RATE),
            (FIT_FIRST_LINE, fit, "kWh", -FOUR4FREE_FIT_RATE),
            (FIT_BALANCE_LINE, half_up(fit_over), "kWh", -FOUR4FREE_FIT_BALANCE_RATE),
            ("Solar/Generation Feed in (11pm-4pm)", _kwh(part, "export_11pm_4pm"), "kWh", 0.0),
        ]
    else:
        lines = [
            ("Daily Charge", days, "Days", SUPPLY_PER_DAY),
            ("Peak Usage", _kwh(part, "import_peak"), "kWh", IMPORT_BANDS["peak"][2]),
            ("Offpeak Usage", _kwh(part, "import_offpeak"), "kWh", IMPORT_BANDS["offpeak"][2]),
            ("Shoulder Usage", _kwh(part, "import_shoulder"), "kWh", SHOULDER_RATE),
            ("Super Export top up", _kwh(part, "export_super"), "kWh", -SUPER_TOPUP),
            ("Solar/Generation Feed in (4pm-11pm)", _kwh(part, "export_4pm_11pm"), "kWh", -FIT_RATE),
            ("Solar/Generation Feed in (11pm-4pm)", _kwh(part, "export_11pm_4pm"), "kWh", 0.0),
            ("ZeroHero", zerohero_days, "Days", -ZEROHERO_CREDIT),
        ]
    critical = _kwh(part, "export_critical_peak")
    if critical > 0:
        # GloBird adds this line only for a period with critical peak export.
        lines.append((CRITICAL_PEAK_LINE, critical, "kWh", -CRITICAL_PEAK_EXPORT_RATE))
    return [
        {
            "description": description,
            "quantity": quantity,
            "unit": unit,
            "rate": rate,
            "total": cents(quantity * rate),
            "plan": plan,
        }
        for description, quantity, unit, rate in lines
    ]


def bill_report(data: PricedData, first: date, last: date) -> dict[str, Any]:
    """Rebuild GloBird's invoice lines, GST and ZeroHero days for a period.

    GloBird bills whole NEM12 dates, midnight to midnight in NEM time (23:30 to
    23:30 in Adelaide outside daylight saving), and prices each interval by local
    clock time. ZeroHero days are local dates.

    A period that changes plan partway lists ZEROHERO's lines, then FOUR4FREE's,
    each covering its own dates. Every line names its plan.
    """
    days = (last - first).days + 1
    part = [i for i in data.intervals if first <= nem_date(i.utc) <= last]
    verdicts = {d: v for d, v in data.zerohero.items() if first <= d <= last}
    earned = sorted(d for d, v in verdicts.items() if v.earned)
    lines = [
        line
        for plan, begin, end in _plan_periods(data, first, last)
        for line in _plan_lines(
            plan, (end - begin).days + 1, [i for i in part if i.plan == plan], len(earned)
        )
    ]
    period_start = datetime.combine(first, time(), NEM_TIME)
    period_end = datetime.combine(last + timedelta(days=1), time(), NEM_TIME)
    events = [
        {"start": begin.isoformat(), "end": finish.isoformat()}
        for begin, finish in data.critical_peaks
        if begin < period_end and finish > period_start
    ]
    grand_total = cents(sum(line["total"] for line in lines))
    # GloBird's GST: GST-inclusive line totals minus ex-GST line totals, each rounded.
    # Credits carry none, and a zero rate adds nothing.
    charged = [line for line in lines if line["rate"] > 0]
    gst = cents(
        sum(line["total"] for line in charged)
        - sum(cents(line["quantity"] * line["rate"] / GST_DIVISOR) for line in charged)
    )
    counts = Counter(nem_date(i.utc) for i in part)
    day_steps = steps_by([i.utc for i in part], nem_date, data.step)
    incomplete = [
        (first + timedelta(days=n)).isoformat()
        for n in range(days)
        # NEM time has no daylight saving, so a whole date is always 24 hours.
        if counts.get(first + timedelta(days=n), 0)
        < int(round(timedelta(days=1) / day_steps.get(first + timedelta(days=n), data.step)))
    ]
    missed = [
        {
            "date": d.isoformat(),
            "kwh": v.total,
            "hour": v.worst_hour,
            "hour_kwh": v.hours.get(v.worst_hour, 0.0),
        }
        for d, v in sorted(verdicts.items())
        if v.complete and not v.earned
    ]
    nights = [
        {
            "date": d.isoformat(),
            "earned": v.earned,
            "complete": v.complete,
            "import_kwh": v.total,
            "export_kwh": v.export_total,
            "import_by_hour": {str(h): kwh for h, kwh in sorted(v.hours.items())},
            "export_by_hour": {str(h): kwh for h, kwh in sorted(v.exports.items())},
            "import_by_half_hour": {slot: pair[0] for slot, pair in v.halves.items()},
            "export_by_half_hour": {slot: pair[1] for slot, pair in v.halves.items()},
        }
        for d, v in sorted(verdicts.items())
    ]
    return {
        "start_date": first.isoformat(),
        "end_date": last.isoformat(),
        "days": days,
        "interval_minutes": int(data.step.total_seconds() // 60),
        "lines": lines,
        "total": grand_total,
        "gst": gst,
        "metered": {"import_kwh": _kwh(part, "grid_import"), "export_kwh": _kwh(part, "grid_export")},
        "zerohero": {
            "earned": [d.isoformat() for d in earned],
            "missed": missed,
            "pending": [d.isoformat() for d, v in sorted(verdicts.items()) if not v.complete],
            "nights": nights,
        },
        "critical_peak": {"export_kwh": _kwh(part, "export_critical_peak"), "events": events},
        "incomplete_days": incomplete,
    }
