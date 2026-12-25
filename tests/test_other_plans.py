"""Plans and homes unlike GloBird's: other hours, weekdays, hot water, a discount, no solar, no plan."""

from datetime import UTC, date, datetime, time, timedelta

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import list_statistic_ids
from homeassistant.helpers import entity_registry as er

from custom_components.sapn.const import NEM_TIME
from custom_components.sapn.tariff import bill_report, hourly_increments

from .common import ADL, FOUR_WEEKS, MONTHLY, PREFIX, price
from .test_cycles import _setup
from .test_four4free import nem_days
from .test_import import all_sums, backfill, slice_nem12

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]
MONDAY = date(2026, 11, 16)  # daylight saving time: a NEM12 date runs from 00:30 local
TIME_OF_USE = {
    "name": "Any retailer",
    "daily_charge": 1.0,
    "usage": [
        {"name": "Peak", "rate": 0.5, "times": "6am-10am, 4pm-12am"},
        {"name": "Off-peak", "rate": 0.25, "times": "12am-6am"},
        {"name": "Solar sponge", "rate": 0.1, "times": "10am-4pm"},
    ],
    "feed_in": [{"name": "Solar", "rate": 0.05, "bill_name": "Solar feed-in"}],
}


def found(report) -> dict[str, tuple]:
    return {line["description"]: (line["quantity"], line["rate"], line["total"]) for line in report["lines"]}


def total(data, key: str) -> float:
    return sum(hour[key] for hour in hourly_increments(data, ADL).values())


def test_time_of_use_with_two_peaks_and_a_window_to_midnight():
    data = price(nem_days(MONDAY, 1, lambda _: 0.5, lambda _: 0.5), [TIME_OF_USE])
    report = bill_report(data, MONDAY, MONDAY)
    assert found(report) == {
        "Daily Charge": (1, 1.0, 1.0),
        "Peak": (12.0, 0.5, 6.0),
        "Off-peak": (6.0, 0.25, 1.5),
        "Solar sponge": (6.0, 0.1, 0.6),
        "Solar feed-in": (24.0, -0.05, -1.2),
    }
    assert (report["total"], report["unpriced_days"]) == (7.9, 0)
    assert report["daily_credits"] == {}


def test_weekend_prices():
    plan = {
        **TIME_OF_USE,
        "usage": [
            {"name": "Peak", "rate": 0.5, "times": "4pm-9pm", "days": WEEKDAYS},
            {"name": "Off-peak", "rate": 0.2},
        ],
    }
    week = bill_report(price(nem_days(MONDAY, 7, lambda _: 1.0), [plan]), MONDAY, MONDAY + timedelta(days=6))
    assert found(week)["Peak"][0] == 5 * 10 and found(week)["Off-peak"][0] == 7 * 48 - 50


def test_a_daily_amount_of_usage_across_the_whole_day():
    """The first 10 kWh of each day at one price, then another."""
    plan = {**TIME_OF_USE, "usage": [{"name": "Usage", "rate": 0.2, "daily_kwh": 10, "rate_after": 0.4}]}
    data = price(nem_days(MONDAY, 2, lambda local: 0.5 if local.date() == MONDAY else 0.125), [plan])
    lines = found(bill_report(data, MONDAY, MONDAY + timedelta(days=1)))
    # The first date holds 47 of Monday's half hours and one of Tuesday's: 23.625 kWh. The next has 6.
    assert lines["Usage - First 10.00 kWh/Day"] == (16.0, 0.2, 3.2)
    assert lines["Usage - Balance"] == (13.63, 0.4, 5.45)
    assert total(data, "import_cost") == pytest.approx(16 * 0.2 + 13.625 * 0.4)


def test_hot_water_on_its_own_register():
    hot = {**TIME_OF_USE, "controlled_load": [{"name": "Hot water", "rate": 0.15}]}
    rows = [(*row, 0.25) for row in nem_days(MONDAY, 1, lambda _: 0.5)]
    data = price(rows, [hot])
    report = bill_report(data, MONDAY, MONDAY)
    assert found(report)["Hot water"] == (12.0, 0.15, 1.8)
    assert found(report)["Peak"] == (12.0, 0.5, 6.0)
    assert report["metered"]["import_kwh"] == 36.0
    assert total(data, "import_hot_water") == pytest.approx(12) and total(data, "grid_import") == pytest.approx(36)

    # Without a price of its own it is billed as normal usage, so no kWh go missing.
    plain = price(rows, [TIME_OF_USE])
    assert found(bill_report(plain, MONDAY, MONDAY))["Peak"] == (18.0, 0.5, 9.0)
    assert total(plain, "import_peak") == pytest.approx(18)


def test_hot_water_does_not_cost_a_daily_credit():
    plan = {
        **TIME_OF_USE,
        "controlled_load": [{"name": "Hot water", "rate": 0.15}],
        "daily_credits": [
            {"name": "Quiet evening", "amount": 0.5, "times": "17:30-20:00", "limit_kwh": 0.1},
            {"name": "Quiet morning", "amount": 2, "times": "6am-9am", "limit_kwh": 0.1, "bill_name": "Morning"},
        ],
    }
    rows = [(*row, 1.0) for row in nem_days(MONDAY, 1, lambda local: 0.0 if 17 <= local.hour < 20 else 0.4)]
    data = price(rows, [plan])
    report = bill_report(data, MONDAY, MONDAY)
    assert found(report)["Quiet evening"] == (1, -0.5, -0.5)
    assert found(report)["Morning"] == (0, -2.0, 0.0)
    assert report["daily_credits"]["quiet_evening"]["earned"] == ["2026-11-16"]
    assert report["daily_credits"]["quiet_morning"]["missed"] == [
        {"date": "2026-11-16", "kwh": 2.4, "hour": 6, "hour_kwh": 0.8}
    ]
    assert total(data, "quiet_evening_credit") == 0.5 and total(data, "quiet_morning_credit") == 0


def test_a_discount_comes_off_supply_and_usage():
    plan = {**TIME_OF_USE, "controlled_load": [{"name": "Hot water", "rate": 0.15}], "discount": 10}
    rows = [(*row, 0.25) for row in nem_days(MONDAY, 1, lambda _: 0.5, lambda _: 0.5)]
    data = price(rows, [plan])
    report = bill_report(data, MONDAY, MONDAY)
    # 10% of 1.00 + 6.00 + 1.50 + 0.60 + 1.80. The feed-in is not touched.
    assert found(report)["Discount"] == (10, pytest.approx(-0.109), -1.09)
    assert report["total"] == pytest.approx(10.9 - 1.09 - 1.2)
    assert report["gst"] == pytest.approx((10.9 - 1.09) / 11, abs=0.02)
    assert total(data, "discount") == pytest.approx(1.09)
    assert total(data, "bill_total") == pytest.approx(report["total"])


def test_export_can_cost_money_and_a_bonus_need_not_stop():
    plan = {
        **TIME_OF_USE,
        "feed_in": [
            {"name": "Midday", "rate": -0.02, "times": "10am-2pm"},
            {"name": "Rest", "rate": 0.05, "daily_kwh": 5, "rate_after": 0},
        ],
        "export_bonus": [
            {"name": "Evening", "rate": 0.1, "times": "6pm-9pm"},
            {"name": "First", "rate": 0.01, "daily_kwh": 6, "rate_after": 0.005},
        ],
    }
    data = price(nem_days(MONDAY, 1, exp=lambda _: 0.5), [plan])
    lines = found(bill_report(data, MONDAY, MONDAY))
    assert lines["Midday"] == (4.0, 0.02, 0.08)
    assert lines["Rest - First 5.00 kWh/Day"] == (5.0, -0.05, -0.25)
    assert lines["Rest - Balance"] == (15.0, 0.0, 0.0)
    assert lines["Evening"] == (3.0, -0.1, -0.3)
    assert lines["First - First 6.00 kWh/Day"] == (6.0, -0.01, -0.06)
    assert lines["First - Balance"] == (18.0, -0.005, -0.09)
    assert total(data, "export_credit") == pytest.approx(-0.08 + 0.25 + 0.3 + 0.06 + 0.09)


def test_days_before_the_first_plan_have_no_price():
    later = {**TIME_OF_USE, "start_date": (MONDAY + timedelta(days=2)).isoformat()}
    data = price(nem_days(MONDAY, 3, lambda _: 0.5), [later])
    whole = bill_report(data, MONDAY, MONDAY + timedelta(days=2))
    assert found(whole)["Daily Charge"][0] == 1 and whole["unpriced_days"] == 2
    assert whole["metered"]["import_kwh"] == 72.0
    before = bill_report(data, MONDAY, MONDAY)
    assert (before["lines"], before["total"], before["gst"], before["unpriced_days"]) == ([], None, None, 1)


def test_a_credit_window_needs_every_reading():
    """1 am to 5 am holds three or five hours on the days the clocks change."""
    plan = {**TIME_OF_USE, "daily_credits": [{"name": "Night", "amount": 1, "times": "1am-5am", "limit_kwh": 0.1}]}
    for day in (date(2026, 10, 4), date(2027, 4, 4), date(2026, 11, 16)):
        rows = nem_days(day - timedelta(days=1), 3)
        assert day.isoformat() in bill_report(price(rows, [plan]), day, day)["daily_credits"]["night"]["earned"], day
        missing = datetime.combine(day, time(4), NEM_TIME).astimezone(UTC)
        gappy = [row for row in rows if row[0] != missing]
        assert len(gappy) == len(rows) - 1
        night = bill_report(price(gappy, [plan]), day, day)["daily_credits"]["night"]
        assert (night["earned"], night["pending"]) == ([], [day.isoformat()]), day


async def statistic_ids(hass) -> set[str]:
    listed = await get_instance(hass).async_add_executor_job(list_statistic_ids, hass)
    return {item["statistic_id"].removeprefix("sapn:2001234567_") for item in listed}


async def test_a_meter_without_a_plan_still_reports_kwh(hass, freezer, nem12_text):
    entry = await _setup(hass, freezer, {"cycle_start": "2026-08-31", **FOUR_WEEKS}, [])
    await backfill(hass, slice_nem12(nem12_text, first="20260925", last="20260928"))
    await hass.async_block_till_done()
    names = {state.entity_id.removeprefix(PREFIX) for state in hass.states.async_all("sensor")}
    assert names == {
        "grid_import_this_cycle", "grid_export_this_cycle", "latest_complete_day",
        "grid_import_latest_day", "grid_export_latest_day", "data_up_to", "last_successful_import",
    }
    assert float(hass.states.get(PREFIX + "grid_import_latest_day").state) > 0
    assert await statistic_ids(hass) == {"grid_import", "grid_export"}
    report = await entry.runtime_data.async_bill_report(date(2026, 9, 28), date(2026, 9, 28))
    assert (report["total"], report["unpriced_days"]) == (None, 1)


def e1_only(text: str) -> str:
    """The same file from a home without solar: the B1 register is gone."""
    lines = text.splitlines()
    cut = next(n for n, line in enumerate(lines) if line.startswith("200,") and ",B1," in line)
    return "\n".join([*lines[:cut], "900"]) + "\n"


async def test_a_home_without_solar(hass, freezer, nem12_text):
    plan = {key: value for key, value in TIME_OF_USE.items() if key != "feed_in"}
    await _setup(hass, freezer, {"cycle_start": "2026-09-12", **MONTHLY}, [plan])
    await backfill(hass, e1_only(slice_nem12(nem12_text, first="20260910", last="20260928")))
    await hass.async_block_till_done()
    assert hass.states.get(PREFIX + "latest_complete_day").state == "2026-09-28"
    assert float(hass.states.get(PREFIX + "grid_export_latest_day").state) == 0
    bill = hass.states.get(PREFIX + "bill_this_cycle")
    assert (bill.attributes["cycle_start"], bill.attributes["cycle_end"]) == ("2026-09-12", "2026-10-11")
    assert (bill.attributes["days"], bill.attributes["days_in_cycle"]) == (17, 30)
    projected = float(hass.states.get(PREFIX + "projected_bill").state)
    assert projected == pytest.approx(round(float(bill.state) / 17 * 30, 2))
    for missing in ("export_credit_this_cycle", "paid_export_this_cycle", "unpaid_export_this_cycle"):
        assert hass.states.get(PREFIX + missing) is None
    assert float(hass.states.get(PREFIX + "solar_sponge_import_this_cycle").state) > 0


async def test_statistics_add_up_to_the_bill(hass, freezer, nem12_text):
    plan = {**TIME_OF_USE, "discount": 5}
    entry = await _setup(hass, freezer, {}, [plan])
    await backfill(hass, slice_nem12(nem12_text, first="20260924", last="20260928"))
    assert await statistic_ids(hass) == {
        "grid_import", "grid_export", "import_peak", "import_offpeak", "import_solar_sponge",
        "export_solar", "import_cost", "export_credit", "supply_charge", "discount", "bill_total",
    }
    report = await entry.runtime_data.async_bill_report(date(2026, 9, 25), date(2026, 9, 28))
    sums = {key: await all_sums(hass, key) for key in ("bill_total", "discount")}
    # Local midnight falls half an hour into both NEM12 dates, at a night's trickle of use.
    first = next(value for start, value in sums["bill_total"] if start >= datetime(2026, 9, 24, 13, tzinfo=UTC).timestamp())
    assert sums["bill_total"][-1][1] - first == pytest.approx(report["total"], abs=0.1)
    assert sums["discount"][-1][1] > 0


async def test_sensors_for_features_no_plan_has_are_removed(hass, freezer, nem12_text):
    entry = await _setup(hass, freezer, {}, [{**TIME_OF_USE, "discount": 5}])
    registry = er.async_get(hass)
    before = {item.unique_id for item in er.async_entries_for_config_entry(registry, entry.entry_id)}
    (subentry,) = entry.subentries.values()
    hass.config_entries.async_update_subentry(entry, subentry, data=TIME_OF_USE)
    await hass.async_block_till_done()
    after = {item.unique_id for item in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert before - after == {"2001234567_discount_this_cycle"} and not after - before
