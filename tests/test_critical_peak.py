"""GloBird critical peak events: export during one earns $1/kWh on top of feed-in."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.sapn.const import DOMAIN, NEM_TIME
from custom_components.sapn.tariff import (
    CRITICAL_PEAK_LINE,
    bill_report,
    hourly_increments,
    price_intervals,
)

from .test_import import all_sums, backfill, entry  # noqa: F401  (entry is a fixture)

ADL = ZoneInfo("Australia/Adelaide")
STEP = timedelta(minutes=5)
DAY = date(2026, 11, 12)
# 17:00 to 19:00 in Adelaide daylight time, inside NEM12 date 12 Nov.
EVENT = (datetime(2026, 11, 12, 17, 0, tzinfo=ADL), datetime(2026, 11, 12, 19, 0, tzinfo=ADL))


def nem_day(export: float = 0.01) -> list[tuple[datetime, float, float]]:
    """One whole NEM12 date of 5-minute intervals, each exporting `export` kWh."""
    start = datetime.combine(DAY, time(), NEM_TIME)
    return [((start + n * STEP).astimezone(UTC), 0.002, export) for n in range(288)]


def lines(report) -> dict[str, dict]:
    return {line["description"]: line for line in report["lines"]}


def test_export_inside_the_event_earns_a_dollar_on_top_of_feed_in():
    with_event = bill_report(price_intervals(nem_day(), ADL, [EVENT]), DAY, DAY)
    without = bill_report(price_intervals(nem_day(), ADL), DAY, DAY)
    line = lines(with_event)[CRITICAL_PEAK_LINE]
    # Two hours of 5-minute intervals: 24 x 0.01 kWh. Start inclusive, end exclusive.
    assert (line["quantity"], line["unit"], line["rate"], line["total"]) == (0.24, "kWh", -1.0, -0.24)
    assert with_event["total"] == pytest.approx(without["total"] - 0.24)
    assert with_event["gst"] == without["gst"]  # a credit, like the invoice's GST
    for description, item in lines(without).items():  # feed-in still counts every kWh
        assert lines(with_event)[description] == item
    assert with_event["critical_peak"] == {
        "export_kwh": 0.24,
        "events": [{"start": "2026-11-12T17:00:00+10:30", "end": "2026-11-12T19:00:00+10:30"}],
    }


def test_no_line_without_critical_peak_export():
    report = bill_report(price_intervals(nem_day(), ADL), DAY, DAY)
    assert CRITICAL_PEAK_LINE not in lines(report)
    assert report["critical_peak"] == {"export_kwh": 0.0, "events": []}
    # An event with no export lists the event but adds no line, as GloBird does.
    quiet = bill_report(price_intervals(nem_day(export=0.0), ADL, [EVENT]), DAY, DAY)
    assert CRITICAL_PEAK_LINE not in lines(quiet)
    assert len(quiet["critical_peak"]["events"]) == 1


def test_events_outside_the_period_are_not_listed():
    other_day = (EVENT[0] + timedelta(days=3), EVENT[1] + timedelta(days=3))
    report = bill_report(price_intervals(nem_day(), ADL, [other_day]), DAY, DAY)
    assert report["critical_peak"] == {"export_kwh": 0.0, "events": []}


def test_hourly_statistics_carry_the_credit():
    with_event = hourly_increments(price_intervals(nem_day(), ADL, [EVENT]), ADL)
    without = hourly_increments(price_intervals(nem_day(), ADL), ADL)
    assert sum(h["export_critical_peak"] for h in with_event.values()) == pytest.approx(0.24)
    assert sum(h["critical_peak_credit"] for h in with_event.values()) == pytest.approx(0.24)
    assert sum(h["bill_total"] for h in with_event.values()) == pytest.approx(
        sum(h["bill_total"] for h in without.values()) - 0.24
    )
    credited = sorted(hour for hour, h in with_event.items() if h["critical_peak_credit"])
    assert credited[0] == EVENT[0].astimezone(UTC).replace(minute=0)  # 17:00 ACDT sits in the 06:00 UTC hour
    assert credited[-1] < EVENT[1].astimezone(UTC)


async def call(hass, service: str, data: dict) -> None:
    await hass.services.async_call(DOMAIN, service, data, blocking=True)
    await async_wait_recording_done(hass)


async def report_for(hass, day: str) -> dict:
    return await hass.services.async_call(
        DOMAIN, "bill_report", {"start_date": day, "end_date": day},
        blocking=True, return_response=True,
    )


async def test_add_persist_and_remove_an_event(hass, entry, nem12_text):  # noqa: F811
    """The fixture exports 0.05 kWh every half hour from 18:00 to 21:00 local on 20 Sep."""
    await backfill(hass, nem12_text)
    await call(hass, "add_critical_peak", {"start": "2026-09-20 18:00:00", "end": "2026-09-20 19:00:00"})
    report = await report_for(hass, "2026-09-20")
    line = lines(report)[CRITICAL_PEAK_LINE]
    assert (line["quantity"], line["total"]) == (0.1, -0.1)
    assert report["critical_peak"]["events"] == [
        {"start": "2026-09-20T18:00:00+09:30", "end": "2026-09-20T19:00:00+09:30"}
    ]
    sums = await all_sums(hass, "critical_peak_credit")
    assert sums[-1][1] == pytest.approx(0.1)
    assert (await all_sums(hass, "export_critical_peak"))[-1][1] == pytest.approx(0.1)

    # The event survives a reload, and the same start replaces it.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert lines(await report_for(hass, "2026-09-20"))[CRITICAL_PEAK_LINE]["quantity"] == 0.1
    await call(hass, "add_critical_peak", {"start": "2026-09-20 18:00:00", "end": "2026-09-20 18:30:00"})
    report = await report_for(hass, "2026-09-20")
    assert lines(report)[CRITICAL_PEAK_LINE]["quantity"] == 0.05
    assert len(report["critical_peak"]["events"]) == 1

    await call(hass, "remove_critical_peak", {"start": "2026-09-20 18:00:00"})
    report = await report_for(hass, "2026-09-20")
    assert CRITICAL_PEAK_LINE not in lines(report)
    assert report["critical_peak"]["events"] == []
    assert (await all_sums(hass, "critical_peak_credit"))[-1][1] == pytest.approx(0.0)


async def test_future_event_is_saved_without_data(hass, entry, nem12_text):  # noqa: F811
    await backfill(hass, nem12_text)
    await call(hass, "add_critical_peak", {"start": "2026-12-10 17:00:00", "end": "2026-12-10 20:00:00"})
    assert entry.runtime_data.critical_peaks == [
        (datetime(2026, 12, 10, 6, 30, tzinfo=UTC), datetime(2026, 12, 10, 9, 30, tzinfo=UTC))
    ]


@pytest.mark.parametrize(
    ("service", "data", "message"),
    [
        ("add_critical_peak", {"start": "2026-09-20 19:00:00", "end": "2026-09-20 18:00:00"}, "after start"),
        ("add_critical_peak", {"start": "2026-09-20 18:00:00", "end": "2026-09-21 19:00:00"}, "24 hours"),
        ("remove_critical_peak", {"start": "2026-09-20 18:00:00"}, "No critical peak event"),
    ],
)
async def test_bad_requests_are_rejected(hass, entry, service, data, message):  # noqa: F811
    with pytest.raises(ServiceValidationError, match=message):
        await hass.services.async_call(DOMAIN, service, data, blocking=True)
