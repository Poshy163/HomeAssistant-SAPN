"""The interval cache keeps the best read of each day, and mixed resolutions bill alike."""

from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.sapn.const import DOMAIN, NEM_TIME
from custom_components.sapn.coordinator import day_complete, replaces
from custom_components.sapn.tariff import bill_report, price_intervals

from .test_import import FETCH, entry  # noqa: F401  (entry is a fixture)

ADL = ZoneInfo("Australia/Adelaide")


def day(step: int, fill: float | None = 0.1, gaps: int = 0) -> dict:
    count = 1440 // step
    values = [fill] * count
    for n in range(gaps):
        values[n] = None
    return {"step": step, "imp": list(values), "exp": [None if v is None else 0.0 for v in values]}


@pytest.mark.parametrize(
    ("new", "old", "expected"),
    [
        (day(30), None, True),  # anything beats nothing
        (day(30), day(5), False),  # a complete 5-minute day is never downgraded
        (day(5), day(30), True),  # 5-minute data replaces a half-hourly import
        (day(5), day(5), True),  # a newer read of the same kind wins (SAPN corrections)
        (day(5, gaps=3), day(30), False),  # never give up a complete day for a gappy one
        (day(30), day(5, gaps=3), True),  # but a complete half-hourly day fills a gappy one
    ],
)
def test_which_read_wins(new, old, expected):
    assert replaces(new, old) is expected


def test_day_complete_counts_either_channel():
    no_solar = {"step": 30, "imp": [0.1] * 48, "exp": [None] * 48}
    assert day_complete(no_solar)
    assert not day_complete(day(30, gaps=1))


def with_gaps(nem12_text: str, day_code: str, blanks: int) -> str:
    """Blank the first `blanks` readings of `day_code` on every channel."""
    out = []
    for line in nem12_text.splitlines():
        if line.startswith(f"300,{day_code},"):
            fields = line.split(",")
            fields[2 : 2 + blanks] = [""] * blanks
            line = ",".join(fields)
        out.append(line)
    return "\n".join(out) + "\n"


async def report(hass, day_iso: str) -> dict:
    return await hass.services.async_call(
        DOMAIN, "bill_report", {"start_date": day_iso, "end_date": day_iso},
        blocking=True, return_response=True,
    )


async def test_a_gappy_re_download_never_undoes_a_complete_day(hass, entry, nem12_text):  # noqa: F811
    with patch(FETCH, return_value=nem12_text):
        await hass.services.async_call(DOMAIN, "fetch", {"start_date": "2026-09-20"}, blocking=True)
    complete = await report(hass, "2026-09-27")
    assert complete["incomplete_days"] == []
    with patch(FETCH, return_value=with_gaps(nem12_text, "20260927", 6)):
        await hass.services.async_call(DOMAIN, "fetch", {"start_date": "2026-09-20"}, blocking=True)
    assert await report(hass, "2026-09-27") == complete
    assert entry.runtime_data._days["2026-09-27"]["imp"][0] is not None


def intervals(nem_day: date, step_minutes: int, imp: float, exp: float):
    start = datetime.combine(nem_day, time(), NEM_TIME)
    step = timedelta(minutes=step_minutes)
    return [((start + n * step).astimezone(UTC), imp * step_minutes / 30, exp * step_minutes / 30)
            for n in range(1440 // step_minutes)]


def test_half_hourly_day_bills_the_same_as_five_minute_data():
    """A 30-minute day next to 5-minute days is complete, and ZeroHero is judged."""
    five = intervals(date(2026, 11, 22), 5, 0.001, 0.0)
    half = intervals(date(2026, 11, 23), 30, 0.001, 0.0)
    as_five = intervals(date(2026, 11, 23), 5, 0.001, 0.0)
    mixed = bill_report(price_intervals(five + half, ADL), date(2026, 11, 22), date(2026, 11, 23))
    fine = bill_report(price_intervals(five + as_five, ADL), date(2026, 11, 22), date(2026, 11, 23))
    assert mixed["incomplete_days"] == []
    assert mixed["lines"] == fine["lines"]
    assert mixed["total"] == fine["total"]
    nights = {night["date"]: night for night in mixed["zerohero"]["nights"]}
    assert nights["2026-11-23"]["complete"] is True
    assert nights["2026-11-23"]["earned"] is True  # 0.006 kWh across the window
    assert mixed["zerohero"]["earned"] == fine["zerohero"]["earned"]
