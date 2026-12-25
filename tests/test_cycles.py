"""Billing-cycle sensors."""

from datetime import date, timedelta
from unittest.mock import patch

import pytest

from custom_components.sapn.const import DOMAIN
from custom_components.sapn.tariff import bill_report, cycle_bounds

from .common import FETCH, FOUR_WEEKS, PREFIX, meter
from .test_import import engine, slice_nem12


def test_cycles_of_days_reproduce_globird_periods():
    anchor = date(2026, 8, 3)
    for day, first, last in (
        (date(2026, 8, 30), date(2026, 8, 3), date(2026, 8, 30)),
        (date(2026, 8, 31), date(2026, 8, 31), date(2026, 9, 27)),
        (date(2026, 9, 29), date(2026, 9, 28), date(2026, 10, 25)),
        (date(2026, 7, 20), date(2026, 7, 6), date(2026, 8, 2)),
    ):
        assert cycle_bounds(anchor, 28, "days", day) == (first, last)


@pytest.mark.parametrize(
    ("anchor", "months", "day", "first", "last"),
    [
        (date(2026, 8, 12), 1, date(2026, 8, 12), date(2026, 8, 12), date(2026, 9, 11)),
        (date(2026, 8, 12), 1, date(2027, 1, 11), date(2026, 12, 12), date(2027, 1, 11)),
        (date(2026, 8, 12), 1, date(2026, 3, 1), date(2026, 2, 12), date(2026, 3, 11)),
        (date(2026, 8, 12), 3, date(2026, 11, 11), date(2026, 8, 12), date(2026, 11, 11)),
        (date(2026, 8, 12), 3, date(2026, 8, 11), date(2026, 5, 12), date(2026, 8, 11)),
        # A cycle from the 31st starts on the last day of a shorter month, then on the 31st again.
        (date(2026, 1, 31), 1, date(2026, 2, 27), date(2026, 1, 31), date(2026, 2, 27)),
        (date(2026, 1, 31), 1, date(2026, 2, 28), date(2026, 2, 28), date(2026, 3, 30)),
        (date(2026, 1, 31), 1, date(2026, 3, 31), date(2026, 3, 31), date(2026, 4, 29)),
        (date(2026, 1, 31), 12, date(2028, 2, 1), date(2028, 1, 31), date(2029, 1, 30)),
    ],
)
def test_cycles_of_months(anchor, months, day, first, last):
    assert cycle_bounds(anchor, months, "months", day) == (first, last)


def test_every_day_is_in_exactly_one_cycle_of_months():
    for anchor in (date(2026, 1, 31), date(2026, 8, 12), date(2024, 2, 29)):
        for months in (1, 2, 3, 12):
            day = date(2025, 1, 1)
            first, last = cycle_bounds(anchor, months, "months", day)
            for _ in range(1500):
                assert first <= day <= last and cycle_bounds(anchor, months, "months", day) == (first, last)
                day += timedelta(days=1)
                if day > last:
                    first, last = cycle_bounds(anchor, months, "months", day)
                    assert first == day


async def _setup(hass, freezer, options, plans=None):
    await hass.config.async_set_time_zone("Australia/Adelaide")
    freezer.move_to("2026-09-29T00:30:00+00:00")  # 10:00 in Adelaide
    entry = meter(options, plans)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_cycle_sensors_match_bill_report(hass, freezer, nem12_text):
    # At 10:00 on 29 Sep, SAPN has published NEM12 dates up to 28 Sep.
    published = slice_nem12(nem12_text, last="20260928")
    entry = await _setup(hass, freezer, {"cycle_start": "2026-08-31", **FOUR_WEEKS})
    with patch(FETCH, return_value=published):
        await hass.services.async_call(DOMAIN, "fetch", {"start_date": "2026-08-31"}, blocking=True)
    await hass.async_block_till_done()

    priced = engine(published)
    last = bill_report(priced, date(2026, 8, 31), date(2026, 9, 27))
    # 29 Sep is still arriving, so the cycle to date covers 28 Sep only.
    current = bill_report(priced, date(2026, 9, 28), date(2026, 9, 28))

    last_bill = hass.states.get(PREFIX + "last_bill")
    assert float(last_bill.state) == pytest.approx(last["total"])
    assert last_bill.attributes["complete"] is True
    assert last_bill.attributes["lines"] == last["lines"]
    assert last_bill.attributes["gst"] == last["gst"]
    assert last_bill.attributes["unit_of_measurement"] == "AUD"

    bill = hass.states.get(PREFIX + "bill_this_cycle")
    assert float(bill.state) == pytest.approx(current["total"])
    assert bill.attributes["cycle_start"] == "2026-09-28"
    assert bill.attributes["cycle_end"] == "2026-10-25"
    assert bill.attributes["data_to"] == "2026-09-28"
    assert bill.attributes["days"] == 1 and bill.attributes["days_in_cycle"] == 28

    projected = hass.states.get(PREFIX + "projected_bill")
    assert float(projected.state) == pytest.approx(round(current["total"] * 28, 2))

    zerohero = hass.states.get(PREFIX + "zerohero_days_this_cycle")
    assert int(zerohero.state) == len(current["daily_credits"]["zerohero"]["earned"])

    # Values come back from the cache after a reload, before any new download.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(hass.states.get(PREFIX + "last_bill").state) == pytest.approx(last["total"])


async def test_cycle_sensors_unknown_without_anchor(hass, freezer, nem12_text):
    await _setup(hass, freezer, {})
    with patch(FETCH, return_value=nem12_text):
        await hass.services.async_call(DOMAIN, "fetch", {"start_date": "2026-08-31"}, blocking=True)
    await hass.async_block_till_done()
    for key in ("bill_this_cycle", "projected_bill", "last_bill", "zerohero_days_this_cycle"):
        assert hass.states.get(PREFIX + key).state == "unknown", key
