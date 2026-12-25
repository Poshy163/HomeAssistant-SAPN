"""GloBird's FOUR4FREE plan: its bands, daily amounts, and changing over from ZEROHERO."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.sapn.const import DOMAIN, FOUR4FREE, NEM_TIME, ZEROHERO
from custom_components.sapn.tariff import (
    CRITICAL_PEAK_LINE,
    FIT_BALANCE_LINE,
    FIT_FIRST_LINE,
    OFFPEAK_BALANCE_LINE,
    OFFPEAK_FIRST_LINE,
    bill_report,
    hourly_increments,
    price_intervals,
)

from .test_cycles import PREFIX, _setup
from .test_import import all_sums, backfill, engine, slice_nem12

ADL = ZoneInfo("Australia/Adelaide")
START = date(2027, 1, 11)
ONE_DAY = timedelta(days=1)


def nem_days(first, count, imp=lambda local: 0.0, exp=lambda local: 0.0):
    """Whole NEM12 dates of half hours. `imp` and `exp` give kWh from the local start time."""
    midnight = datetime.combine(first, time(), NEM_TIME)
    moments = [(midnight + n * timedelta(minutes=30)).astimezone(ADL) for n in range(48 * count)]
    return [(local.astimezone(UTC), imp(local), exp(local)) for local in moments]


def lines(report):
    """{(plan, description): (quantity, rate, total)}."""
    return {
        (line["plan"], line["description"]): (line["quantity"], line["rate"], line["total"])
        for line in report["lines"]
    }


def test_a_day_lists_the_plan_document_lines():
    """One kWh each way every hour: 7 peak, 4 free and 13 shoulder in, 7 paid out."""
    data = price_intervals(nem_days(START, 1, lambda _: 0.5, lambda _: 0.5), ADL, (), START)
    report = bill_report(data, START, START)
    assert [
        (line["description"], line["quantity"], line["rate"], line["total"])
        for line in report["lines"]
    ] == [
        ("Daily Charge", 1, 1.98, 1.98),
        ("Peak Usage", 7.0, 0.638, 4.47),
        (OFFPEAK_FIRST_LINE, 4.0, 0.0, 0.0),
        (OFFPEAK_BALANCE_LINE, 0.0, 0.22, 0.0),
        ("Shoulder Usage", 13.0, 0.363, 4.72),
        (FIT_FIRST_LINE, 7.0, -0.08, -0.56),
        (FIT_BALANCE_LINE, 0.0, -0.05, 0.0),
        ("Solar/Generation Feed in (11pm-4pm)", 17.0, 0.0, 0.0),
    ]
    assert report["total"] == 10.61
    assert report["gst"] == 1.02  # (1.98 + 4.47 + 4.72) - (1.80 + 4.06 + 4.29)
    assert report["zerohero"] == {"earned": [], "missed": [], "pending": [], "nights": []}
    assert report["incomplete_days"] == []


@pytest.mark.parametrize("day", [START, date(2027, 6, 15)])  # daylight saving, then standard time
@pytest.mark.parametrize(
    ("clock", "band"),
    [
        (time(10, 30), "Shoulder Usage"),
        (time(11), OFFPEAK_FIRST_LINE),
        (time(14, 30), OFFPEAK_FIRST_LINE),
        (time(15), "Shoulder Usage"),
        (time(15, 30), "Shoulder Usage"),
        (time(16), "Peak Usage"),
        (time(22, 30), "Peak Usage"),
        (time(23), "Shoulder Usage"),
    ],
)
def test_bands_follow_the_local_clock(day, clock, band):
    usage = nem_days(day, 1, lambda local: float(local.time() == clock))
    report = bill_report(price_intervals(usage, ADL, (), START), day, day)
    used = {line["description"] for line in report["lines"] if line["unit"] == "kWh" and line["quantity"]}
    assert used == {band}


def test_daily_amounts_split_an_interval_and_start_again_each_day():
    """4.1 kWh per free half hour makes 32.8 a day, and 2.3 per paid half hour 32.2."""
    usage = nem_days(
        START, 2,
        lambda local: 4.1 if 11 <= local.hour < 15 else 0.0,
        lambda local: 2.3 if 16 <= local.hour < 23 else 0.0,
    )
    data = price_intervals(usage, ADL, (), START)
    report = bill_report(data, START, START + ONE_DAY)
    found = lines(report)
    assert found[FOUR4FREE, OFFPEAK_FIRST_LINE] == (60.0, 0.0, 0.0)
    assert found[FOUR4FREE, OFFPEAK_BALANCE_LINE] == (5.6, 0.22, 1.23)
    assert found[FOUR4FREE, FIT_FIRST_LINE] == (60.0, -0.08, -4.8)
    assert found[FOUR4FREE, FIT_BALANCE_LINE] == (4.4, -0.05, -0.22)
    assert report["gst"] == 0.47  # (3.96 + 1.23) - (3.60 + 1.12)

    hours = hourly_increments(data, ADL).values()
    assert sum(hour["import_cost"] for hour in hours) == pytest.approx(5.6 * 0.22)
    assert sum(hour["export_credit"] for hour in hours) == pytest.approx(60 * 0.08 + 4.4 * 0.05)
    assert sum(hour["import_offpeak"] for hour in hours) == pytest.approx(65.6)
    assert sum(hour["export_super"] for hour in hours) == 0


def test_the_change_lands_on_nem_midnight():
    """NEM 11 Jan starts at 00:30 in Adelaide, so the half hour from midnight is ZEROHERO's."""
    eve = START - ONE_DAY
    usage = nem_days(eve, 2, lambda local: float(local.date() == START and local.hour == 0))
    found = lines(bill_report(price_intervals(usage, ADL, (), START), eve, START))
    assert found[ZEROHERO, "Shoulder Usage"] == (1.0, 0.495, 0.5)
    assert found[FOUR4FREE, "Shoulder Usage"] == (1.0, 0.363, 0.36)


def test_a_period_on_both_plans_is_its_two_parts_together():
    first, last = date(2027, 1, 4), date(2027, 1, 17)
    usage = nem_days(
        first, 14,
        lambda local: 0.0 if 18 <= local.hour < 21 else 0.2,
        lambda local: 0.3 if 9 <= local.hour < 20 else 0.0,
    )
    data = price_intervals(usage, ADL, (), START)
    old = bill_report(data, first, START - ONE_DAY)
    new = bill_report(data, START, last)
    both = bill_report(data, first, last)
    assert both["lines"] == old["lines"] + new["lines"]
    assert both["total"] == pytest.approx(old["total"] + new["total"])
    assert both["gst"] == pytest.approx(old["gst"] + new["gst"])
    # ZeroHero nights stop with ZEROHERO, and the change alters nothing before it.
    assert len(old["zerohero"]["earned"]) == 7
    assert both["zerohero"] == old["zerohero"]
    assert new["zerohero"]["nights"] == []
    assert old == bill_report(price_intervals(usage, ADL), first, START - ONE_DAY)

    hours = hourly_increments(data, ADL).values()
    assert sum(hour["supply_charge"] for hour in hours) == pytest.approx(7 * 2.035 + 7 * 1.98)
    assert sum(hour["zerohero_credit"] for hour in hours) == 7
    assert sum(hour["bill_total"] for hour in hours) == pytest.approx(both["total"], abs=0.05)


def test_a_recorded_critical_peak_event_pays_on_either_plan():
    eve = START - ONE_DAY
    events = [
        (datetime.combine(day, time(17), ADL), datetime.combine(day, time(18), ADL))
        for day in (eve, START)
    ]
    data = price_intervals(nem_days(eve, 2, exp=lambda _: 0.5), ADL, events, START)
    report = bill_report(data, eve, START)
    assert lines(report)[ZEROHERO, CRITICAL_PEAK_LINE] == (1.0, -1.0, -1.0)
    assert lines(report)[FOUR4FREE, CRITICAL_PEAK_LINE] == (1.0, -1.0, -1.0)
    assert report["critical_peak"]["export_kwh"] == 2.0


async def test_sensors_and_statistics_in_a_cycle_that_changes_plan(hass, freezer, nem12_text):
    """14 Sep to 11 Oct, on FOUR4FREE from 21 Sep, seen on 29 Sep with data to the 28th."""
    text = slice_nem12(nem12_text, last="20260928")
    first, change, last = date(2026, 9, 14), date(2026, 9, 21), date(2026, 9, 28)
    await _setup(
        hass, freezer,
        {"cycle_start": "2026-09-14", "cycle_days": 28, "four4free_start": "2026-09-21"},
    )
    await backfill(hass, text)
    await hass.async_block_till_done()

    def state(suffix):
        return hass.states.get(PREFIX + suffix)

    def value(suffix):
        return float(state(suffix).state)

    expected = bill_report(engine(text, change), first, last)
    assert state("bill_this_cycle").attributes["lines"] == expected["lines"]
    assert value("bill_this_cycle") == expected["total"]
    assert value("supply_charge_this_cycle") == 30.09  # 7 x $2.035 + 8 x $1.98
    assert value("bill_this_cycle") == pytest.approx(
        value("import_cost_this_cycle") + value("supply_charge_this_cycle")
        - value("export_credit_this_cycle") - value("zerohero_credit_this_cycle")
        - value("critical_peak_credit_this_cycle")
    )
    # Every band sums both plans' lines, each rounded to 0.01 kWh.
    assert value("peak_import_this_cycle") + value("free_offpeak_import_this_cycle") + value(
        "shoulder_import_this_cycle"
    ) == pytest.approx(value("grid_import_this_cycle"), abs=0.04)
    assert value("paid_export_this_cycle") + value("unpaid_export_this_cycle") == pytest.approx(
        value("grid_export_this_cycle"), abs=0.03
    )
    earned = state("zerohero_days_this_cycle").attributes["earned"]
    assert earned and max(earned) < "2026-09-21"
    assert value("zerohero_credit_this_cycle") == len(earned)

    # The other 13 days are all on FOUR4FREE, so they cost what these 15 would have on it.
    on_new_plan = bill_report(engine(text, first), first, last)["total"]
    assert value("projected_bill") == pytest.approx(expected["total"] + on_new_plan / 15 * 13, abs=0.006)
    assert state("projected_bill").attributes["plan_change"] == "2026-09-21"

    # 28 Sep has no ZeroHero result: unknown rather than pending, with no old evidence.
    assert value("cost_latest_day") == bill_report(engine(text, change), last, last)["total"]
    for suffix in ("zerohero_latest_day", "zerohero_grid_draw_latest_day"):
        assert state(suffix).state == "unknown"
        assert state(suffix).attributes["date"] == "2026-09-28"
        assert "threshold_kwh" not in state(suffix).attributes

    supply = await all_sums(hass, "supply_charge")
    assert supply[-1][1] == pytest.approx(21 * 2.035 + 8 * 1.98)  # from 31 Aug


async def test_setting_the_change_reprices_stored_data(hass, freezer, nem12_text):
    """Entered ahead of the change, the date moves only the projection until it arrives."""
    text = slice_nem12(nem12_text, last="20260928")
    first, last = date(2026, 9, 14), date(2026, 9, 28)
    cycle = {"cycle_start": "2026-09-14", "cycle_days": 28}
    entry = await _setup(hass, freezer, cycle)
    await backfill(hass, text)
    await hass.async_block_till_done()
    old = bill_report(engine(text), first, last)["total"]
    new = bill_report(engine(text, first), first, last)["total"]

    async def with_change(day, inside_cycle):
        hass.config_entries.async_update_entry(entry, options={**cycle, "four4free_start": day})
        await hass.async_block_till_done()
        plan_change = hass.states.get(PREFIX + "projected_bill").attributes["plan_change"]
        assert plan_change == (day if inside_cycle else None)
        return tuple(
            float(hass.states.get(PREFIX + key).state) for key in ("bill_this_cycle", "projected_bill")
        )

    # 5 Oct leaves six ZEROHERO days and seven on FOUR4FREE.
    assert await with_change("2026-10-05", True) == (old, pytest.approx(old + old / 15 * 6 + new / 15 * 7, abs=0.006))
    # After this cycle's last day the change has nothing to do with it.
    assert await with_change("2026-10-12", False) == (old, round(old / 15 * 28, 2))
    # On or before the cycle's first day, every day is on the new plan.
    assert await with_change("2026-09-14", False) == (new, round(new / 15 * 28, 2))

    before = await all_sums(hass, "supply_charge")
    await hass.services.async_call(
        DOMAIN, "fetch", {"start_date": "2026-09-14", "download": False}, blocking=True
    )
    after = await all_sums(hass, "supply_charge")
    assert before[-1][1] == pytest.approx(29 * 2.035)
    assert after[-1][1] == pytest.approx(14 * 2.035 + 15 * 1.98)
