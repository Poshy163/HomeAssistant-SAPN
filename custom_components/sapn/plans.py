"""Electricity plans as data: rates, their times, daily amounts and credits.

Pure Python with no Home Assistant imports. A plan arrives as the plain dict its
settings form saves, and leaves as a `Plan` that tariff.py can price with. No
retailer is known here: the ready-made plans in presets.py are only starting
points for the form.

Prices include GST. Times are local clock times, start inclusive and end
exclusive, so tariff windows follow daylight saving.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from itertools import product
from typing import Any

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_MINUTES = 24 * 60

# Above these many dollars, a price per kWh or per day was surely typed in cents.
MAX_RATE = 5
MAX_DAILY_CHARGE = 20

# Names that would collide with the integration's own statistics and sensors,
# such as import_cost or export_credit.
RESERVED_KEYS = frozenset(
    {"bill", "cost", "credit", "critical_peak", "export", "grid", "import", "paid", "unpaid"}
)

_CLOCK = re.compile(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?")
_RANGE = re.compile(r"\s*(?:-|–|—|\bto\b)\s*")


class PlanError(ValueError):
    """A plan setting that cannot be used. `code` is its key under "error" in strings.json."""

    def __init__(self, code: str, **placeholders: str) -> None:
        super().__init__(f"{code}: {placeholders}")
        self.code = code
        self.placeholders = placeholders


@dataclass(frozen=True, slots=True)
class Window:
    """A time of day, on some or all days of the week. An end before the start crosses midnight."""

    start: int  # minutes from local midnight
    end: int
    days: frozenset[int]  # Monday is 0

    def spans(self) -> list[tuple[int, int]]:
        """The window as [start, end) minutes of one calendar day."""
        if self.start < self.end:
            return [(self.start, self.end)]
        return [(0, self.end), (self.start, DAY_MINUTES)]


@dataclass(frozen=True, slots=True)
class Rate:
    """One price per kWh, with the line it makes on a bill."""

    key: str  # names its statistic, for example import_<key>
    name: str
    price: float
    line: str
    daily_kwh: float | None = None  # the price stops at this much a day
    price_after: float | None = None  # and this one takes over
    windows: tuple[Window, ...] = ()  # empty: every time no other rate covers

    def applies(self, weekday: int, minute: int) -> bool:
        """Whether this rate's own times hold a minute of a local calendar day."""
        return not self.windows or any(
            weekday in window.days and start <= minute < end
            for window in self.windows
            for start, end in window.spans()
        )

    def split(self, used: float, kwh: float) -> tuple[float, float]:
        """How much of `kwh` falls within the daily amount, and past it, after `used` today."""
        if self.daily_kwh is None:
            return kwh, 0.0
        within = min(kwh, max(self.daily_kwh - used, 0.0))
        return within, kwh - within


@dataclass(frozen=True, slots=True)
class DailyCredit:
    """A fixed credit for each day import stays under a limit in one time window."""

    key: str
    name: str
    amount: float
    line: str
    start: int  # minutes from local midnight
    end: int
    limit_kwh: float  # for the whole window: import has to be under it


class RateTable:
    """Rates that share out the week, looked up by local weekday and minute."""

    def __init__(self, rates: Sequence[Rate]) -> None:
        self.rates = tuple(rates)
        other = next((rate for rate in rates if not rate.windows), None)
        self._week: list[list[Rate | None]] = [[other] * DAY_MINUTES for _ in DAYS]
        for rate in rates:
            for window in rate.windows:
                for weekday, (start, end) in product(sorted(window.days), window.spans()):
                    self._fill(rate, other, weekday, start, end)

    def _fill(self, rate: Rate, other: Rate | None, weekday: int, start: int, end: int) -> None:
        day = self._week[weekday]
        for minute in range(start, end):
            held = day[minute]
            if held is not None and held is not other and held is not rate:
                raise PlanError(
                    "overlap", first=held.name, second=rate.name, time=_in_words(weekday, minute)
                )
            day[minute] = rate

    def at(self, weekday: int, minute: int) -> Rate | None:
        """The rate in force at a local time, or None if nothing covers it."""
        return self._week[weekday][minute]

    def first_gap(self) -> str | None:
        """The first time of the week without a rate, for example "Monday 3pm"."""
        for weekday, day in enumerate(self._week):
            if None in day:
                return _in_words(weekday, day.index(None))
        return None


@dataclass(frozen=True, eq=False)
class Plan:
    """Everything needed to price a meter reading from `start` on."""

    name: str
    start: date | None  # None: from the first day of data
    daily_charge: float
    usage: RateTable
    controlled_load: RateTable
    feed_in: RateTable
    export_bonus: tuple[Rate, ...] = ()
    daily_credits: tuple[DailyCredit, ...] = ()
    event_rate: float = 0.0
    discount: float = 0.0  # percent off usage and supply


def rate_key(name: str) -> str:
    """The part of a statistic or sensor id a name gives: "Solar sponge" is solar_sponge.

    Retailers spell off-peak every way there is, so all of them share one id.
    """
    key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return key.replace("off_peak", "offpeak")


def plan_title(data: Mapping[str, Any]) -> str:
    """How a plan is listed: its name, and its first day if it has one."""
    if not data.get("start_date"):
        return str(data["name"])
    start = date.fromisoformat(data["start_date"])
    return f"{data['name']} from {start.day} {start:%b %Y}"


def parse_clock(text: str) -> int:
    """Minutes from midnight for "4pm", "4:30 pm" or "16:30". Raises ValueError.

    A bare number is refused: in "4-11pm" the 4 could be read as 4am.
    """
    text = text.strip().lower()
    if text in ("noon", "midday"):
        return 12 * 60
    if text == "midnight":
        return 0
    match = _CLOCK.fullmatch(text)
    if match is None:
        raise ValueError(f"Not a time: {text!r}")
    hour, minute, half = int(match[1]), int(match[2] or 0), match[3]
    if half:
        if not 1 <= hour <= 12:
            raise ValueError(f"Not a time: {text!r}")
        hour = hour % 12 + (12 if half == "pm" else 0)
    elif match[2] is None:
        raise ValueError(f"Needs am or pm: {text!r}")
    if minute > 59 or hour * 60 + minute > DAY_MINUTES:
        raise ValueError(f"Not a time: {text!r}")
    return hour * 60 + minute


def parse_times(text: str) -> list[tuple[int, int]]:
    """Read "6am-10am, 15:00-01:00" as (start, end) minutes. Raises ValueError."""
    out = []
    for part in text.split(","):
        ends = _RANGE.split(part.strip())
        if len(ends) != 2:
            raise ValueError(f"Not a time range: {part.strip()!r}")
        start, end = parse_clock(ends[0]) % DAY_MINUTES, parse_clock(ends[1])
        out.append((start, end or DAY_MINUTES))
    return out


def _in_words(weekday: int, minute: int) -> str:
    """A minute of the week for an error message, for example "Monday 3:30pm"."""
    day = date(2024, 1, 1 + weekday)  # 1 Jan 2024 was a Monday
    hour, minutes = divmod(minute, 60)
    past = f":{minutes:02d}" if minutes else ""
    return f"{day:%A} {hour % 12 or 12}{past}{'am' if hour < 12 else 'pm'}"


def _name(row: Mapping[str, Any]) -> tuple[str, str]:
    """A row's name and the id it gives. Raises PlanError."""
    name = str(row.get("name") or "").strip()
    key = rate_key(name)
    if not key:
        raise PlanError("no_name")
    if key in RESERVED_KEYS:
        raise PlanError("reserved_name", name=name)
    return name, key


def _dollars(value: Any, name: str) -> float:
    """A price per kWh as a number. Raises PlanError if it can only be in cents."""
    price = float(value)
    if abs(price) > MAX_RATE:
        raise PlanError("cents", name=name)
    return price


def _line(row: Mapping[str, Any], name: str) -> str:
    """The bill's own wording for a row, if given."""
    return str(row.get("bill_name") or "").strip() or name


def _windows(row: Mapping[str, Any], name: str) -> tuple[Window, ...]:
    """When a rate applies. Nothing given means every time no other rate covers."""
    times = str(row.get("times") or "").strip()
    days = frozenset(DAYS.index(day) for day in row.get("days") or DAYS)
    if not times:
        return (Window(0, DAY_MINUTES, days),) if len(days) < len(DAYS) else ()
    try:
        return tuple(Window(start, end, days) for start, end in parse_times(times))
    except ValueError as err:
        raise PlanError("bad_times", name=name, times=times) from err


def _rates(rows: Iterable[Mapping[str, Any]], *, balance: bool) -> list[Rate]:
    """Read a list of rates. Rows that share a name are one rate at more times.

    With `balance`, kWh past a daily amount must have a price of their own.
    """
    rates: dict[str, Rate] = {}
    for row in rows:
        name, key = _name(row)
        if row.get("rate") is None:
            raise PlanError("no_price", name=name)
        daily, after = row.get("daily_kwh") or None, row.get("rate_after")
        if (daily is None and after is not None) or (balance and daily is not None and after is None):
            raise PlanError("daily_amount", name=name)
        rate = Rate(
            key=key,
            name=name,
            price=_dollars(row["rate"], name),
            line=_line(row, name),
            daily_kwh=None if daily is None else float(daily),
            price_after=None if after is None else _dollars(after, name),
            windows=_windows(row, name),
        )
        if (known := rates.get(key)) is not None:
            if (
                replace(known, name=name, windows=()) != replace(rate, windows=())
                or not known.windows
                or not rate.windows
            ):
                raise PlanError("same_name", name=name)
            rate = replace(known, windows=known.windows + rate.windows)
        rates[key] = rate
    return list(rates.values())


def _shared(rows: Iterable[Mapping[str, Any]], *, cover_all: bool = False) -> RateTable:
    """Rates of which one applies at a time, with `cover_all` at every time."""
    rates = _rates(rows, balance=True)
    others = [rate.name for rate in rates if not rate.windows]
    if len(others) > 1:
        raise PlanError("two_others", first=others[0], second=others[1])
    table = RateTable(rates)
    if cover_all and rates and (gap := table.first_gap()):
        raise PlanError("gap", time=gap)
    return table


def _daily_credits(rows: Iterable[Mapping[str, Any]]) -> tuple[DailyCredit, ...]:
    out: dict[str, DailyCredit] = {}
    for row in rows:
        name, key = _name(row)
        if key in out:
            raise PlanError("name_taken", name=name)
        times = str(row.get("times") or "")
        try:
            ((start, end),) = parse_times(times)
            if start >= end:
                raise ValueError("Crosses midnight")
        except ValueError as err:
            raise PlanError("bad_credit_times", name=name) from err
        if not row.get("amount") or not row.get("limit_kwh"):
            raise PlanError("credit_amounts", name=name)
        out[key] = DailyCredit(
            key=key,
            name=name,
            amount=float(row["amount"]),
            line=_line(row, name),
            start=start,
            end=end,
            limit_kwh=float(row["limit_kwh"]),
        )
    return tuple(out.values())


def _no_clash(taken: Iterable[Rate], added: Iterable[Rate]) -> None:
    """Two lists that feed the same statistics must not share a name."""
    keys = {rate.key for rate in taken}
    for rate in added:
        if rate.key in keys:
            raise PlanError("name_taken", name=rate.name)


def parse_plan(data: Mapping[str, Any]) -> Plan:
    """Check a plan's settings and turn them into a Plan. Raises PlanError."""
    name = str(data.get("name") or "").strip()
    if not name:
        raise PlanError("no_name")
    usage = _shared(data.get("usage") or (), cover_all=True)
    if not usage.rates:
        raise PlanError("no_usage")
    controlled_load = _shared(data.get("controlled_load") or (), cover_all=True)
    _no_clash(usage.rates, controlled_load.rates)
    feed_in = _shared(data.get("feed_in") or ())
    if feed_in.rates and feed_in.first_gap():
        # Export outside the times given is unpaid, and gets a line that says so.
        unpaid = Rate("other_times", "Other times", 0.0, "Feed-in at other times")
        _no_clash(feed_in.rates, [unpaid])
        feed_in = RateTable([*feed_in.rates, unpaid])
    export_bonus = tuple(_rates(data.get("export_bonus") or (), balance=False))
    _no_clash(feed_in.rates, export_bonus)
    daily_charge = data.get("daily_charge")
    if daily_charge is None or abs(daily_charge) > MAX_DAILY_CHARGE:
        raise PlanError("daily_charge")
    start = data.get("start_date")
    return Plan(
        name=name,
        start=date.fromisoformat(start) if start else None,
        daily_charge=float(daily_charge),
        usage=usage,
        controlled_load=controlled_load,
        feed_in=feed_in,
        export_bonus=export_bonus,
        daily_credits=_daily_credits(data.get("daily_credits") or ()),
        event_rate=_dollars(data.get("event_rate") or 0.0, "critical peak export"),
        discount=float(data.get("discount") or 0.0),
    )


def parse_plans(plans: Iterable[Mapping[str, Any]]) -> tuple[Plan, ...]:
    """A meter's plans, oldest first. Raises PlanError if two start together."""
    parsed = sorted((parse_plan(data) for data in plans), key=lambda plan: plan.start or date.min)
    for earlier, later in zip(parsed, parsed[1:], strict=False):
        if earlier.start == later.start:
            raise PlanError("same_start", name=earlier.name)
    return tuple(parsed)
