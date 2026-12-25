"""Reading a plan's settings: times, days, names, and everything a form can get wrong."""

from datetime import date

import pytest

from custom_components.sapn.plans import (
    DAY_MINUTES,
    PlanError,
    parse_clock,
    parse_plan,
    parse_plans,
    parse_times,
    plan_title,
    rate_key,
)
from custom_components.sapn.presets import PRESETS

WEEKDAYS, WEEKEND = ["mon", "tue", "wed", "thu", "fri"], ["sat", "sun"]


def plan(**settings) -> dict:
    return {"name": "Mine", "daily_charge": 1.1, "usage": [{"name": "Day", "rate": 0.3}], **settings}


def at(table, weekday: int, clock: str) -> str:
    return table.at(weekday, parse_clock(clock)).name


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("12am", 0), ("midnight", 0), ("1am", 60), ("6:30 am", 390), ("12pm", 720), ("noon", 720),
        ("4PM", 960), ("16:00", 960), ("16.30", 990), ("11:59pm", 1439), ("24:00", DAY_MINUTES),
    ],
)
def test_clock(text, minutes):
    assert parse_clock(text) == minutes


@pytest.mark.parametrize("text", ["", "4", "13pm", "0am", "25:00", "24:01", "4:75pm", "later", "-1am"])
def test_what_is_not_a_time(text):
    with pytest.raises(ValueError):
        parse_clock(text)


@pytest.mark.parametrize(
    ("text", "ranges"),
    [
        ("6am-10am", [(360, 600)]),
        ("6am - 10am, 15:00 to 01:00", [(360, 600), (900, 60)]),
        ("4pm–12am", [(960, DAY_MINUTES)]),
        ("16:00-24:00", [(960, DAY_MINUTES)]),
        ("00:00-24:00", [(0, DAY_MINUTES)]),
    ],
)
def test_times(text, ranges):
    assert parse_times(text) == ranges


@pytest.mark.parametrize("text", ["4-11pm", "6am", "6am-10am-1pm", "6am-10am,", "peak"])
def test_what_is_not_a_time_range(text):
    with pytest.raises(ValueError):
        parse_times(text)


def test_windows_can_repeat_cross_midnight_and_pick_days():
    usage = parse_plan(plan(usage=[
        {"name": "Peak", "rate": 0.5, "times": "7am-10am, 4pm-9pm", "days": WEEKDAYS},
        {"name": "Night", "rate": 0.1, "times": "11pm-5am"},
        {"name": "Weekend", "rate": 0.2, "times": "5am-11pm", "days": WEEKEND},
        {"name": "Shoulder", "rate": 0.3},
    ])).usage
    for weekday, clock, name in (
        (0, "6:59am", "Shoulder"), (0, "7am", "Peak"), (0, "9:59am", "Peak"), (0, "10am", "Shoulder"),
        (4, "8:59pm", "Peak"), (4, "9pm", "Shoulder"), (4, "11pm", "Night"),
        # A window past midnight covers both ends of every day it lists.
        (5, "12am", "Night"), (5, "4:59am", "Night"), (5, "5am", "Weekend"), (6, "5pm", "Weekend"),
        (6, "11pm", "Night"), (0, "2am", "Night"),
    ):
        assert at(usage, weekday, clock) == name, (weekday, clock)


def test_a_rate_can_have_other_times_on_other_days():
    usage = parse_plan(plan(usage=[
        {"name": "Peak", "rate": 0.5, "times": "4pm-9pm", "days": WEEKDAYS},
        {"name": "Peak", "rate": 0.5, "times": "5pm-7pm", "days": WEEKEND},
        {"name": "Off-peak", "rate": 0.2},
    ])).usage
    assert [rate.name for rate in usage.rates] == ["Peak", "Off-peak"]
    assert [at(usage, 0, clock) for clock in ("4pm", "7pm")] == ["Peak", "Peak"]
    assert [at(usage, 6, clock) for clock in ("4pm", "5pm", "7pm")] == ["Off-peak", "Peak", "Off-peak"]


def test_days_without_times_are_whole_days():
    usage = parse_plan(plan(usage=[
        {"name": "Weekend", "rate": 0.2, "days": WEEKEND}, {"name": "Weekday", "rate": 0.3},
    ])).usage
    assert (at(usage, 5, "12am"), at(usage, 4, "11:59pm")) == ("Weekend", "Weekday")


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Peak", "peak"), ("Off-peak", "offpeak"), ("Off Peak", "offpeak"), ("OFFPEAK", "offpeak"),
        ("Solar sponge", "solar_sponge"), ("4pm-11pm", "4pm_11pm"), ("  EV (night) ", "ev_night"),
    ],
)
def test_names_make_ids(name, key):
    assert rate_key(name) == key


ONE = {"name": "Day", "rate": 0.3}
CREDIT = {"name": "Quiet", "amount": 1, "times": "6pm-9pm", "limit_kwh": 0.09}


@pytest.mark.parametrize(
    ("settings", "code", "placeholders"),
    [
        ({"name": " "}, "no_name", {}),
        ({"usage": []}, "no_usage", {}),
        ({"usage": [{"rate": 0.3}]}, "no_name", {}),
        ({"usage": [{"name": "Peak"}]}, "no_price", {"name": "Peak"}),
        ({"usage": [{"name": "Peak", "rate": 36.3}]}, "cents", {"name": "Peak"}),
        ({"usage": [{**ONE, "daily_kwh": 10, "rate_after": 25}]}, "cents", {"name": "Day"}),
        ({"daily_charge": None}, "daily_charge", {}),
        ({"daily_charge": 110}, "daily_charge", {}),
        ({"event_rate": 100}, "cents", {"name": "critical peak export"}),
        ({"usage": [{"name": "Critical peak", "rate": 0.3}]}, "reserved_name", {"name": "Critical peak"}),
        ({"usage": [{**ONE, "times": "4-11pm"}]}, "bad_times", {"name": "Day", "times": "4-11pm"}),
        ({"usage": [ONE, {"name": "Night", "rate": 0.1}]}, "two_others", {"first": "Day", "second": "Night"}),
        ({"usage": [ONE, {**ONE, "times": "1am-2am"}]}, "same_name", {"name": "Day"}),
        ({"usage": [{**ONE, "times": "1am-2am"}, {**ONE, "rate": 0.4, "times": "3am-4am"}]},
         "same_name", {"name": "Day"}),
        ({"usage": [{**ONE, "daily_kwh": 10}]}, "daily_amount", {"name": "Day"}),
        ({"usage": [{**ONE, "rate_after": 0.1}]}, "daily_amount", {"name": "Day"}),
        ({"usage": [{"name": "Peak", "rate": 0.5, "times": "3pm-9pm"}]}, "gap", {"time": "Monday 12am"}),
        ({"usage": [{"name": "Peak", "rate": 0.5, "times": "12:30pm-12pm"}]}, "gap", {"time": "Monday 12pm"}),
        ({"usage": [{"name": "Peak", "rate": 0.5, "days": WEEKDAYS}]}, "gap", {"time": "Saturday 12am"}),
        ({"usage": [ONE, {"name": "Peak", "rate": 0.5, "times": "3pm-9pm"},
                    {"name": "Sponge", "rate": 0.1, "times": "10am-3:30pm", "days": ["wed"]}]},
         "overlap", {"first": "Peak", "second": "Sponge", "time": "Wednesday 3pm"}),
        ({"controlled_load": [ONE]}, "name_taken", {"name": "Day"}),
        ({"controlled_load": [{"name": "Hot water", "rate": 0.2, "times": "11pm-6am"}]},
         "gap", {"time": "Monday 6am"}),
        ({"feed_in": [{"name": "Day", "rate": 0.1}], "export_bonus": [{"name": "DAY", "rate": 0.1}]},
         "name_taken", {"name": "DAY"}),
        ({"daily_credits": [CREDIT, CREDIT]}, "name_taken", {"name": "Quiet"}),
        ({"daily_credits": [{**CREDIT, "times": "9pm-6am"}]}, "bad_credit_times", {"name": "Quiet"}),
        ({"daily_credits": [{**CREDIT, "times": "6am-7am, 6pm-9pm"}]}, "bad_credit_times", {"name": "Quiet"}),
        ({"daily_credits": [{**CREDIT, "times": ""}]}, "bad_credit_times", {"name": "Quiet"}),
        ({"daily_credits": [{**CREDIT, "limit_kwh": None}]}, "credit_amounts", {"name": "Quiet"}),
    ],
)
def test_mistakes_are_named(settings, code, placeholders):
    with pytest.raises(PlanError) as err:
        parse_plan(plan(**settings))
    assert (err.value.code, err.value.placeholders) == (code, placeholders)


def test_feed_in_may_leave_times_unpaid():
    feed_in = parse_plan(plan(feed_in=[{"name": "Evening", "rate": 0.1, "times": "4pm-9pm"}])).feed_in
    assert at(feed_in, 0, "5pm") == "Evening" and at(feed_in, 0, "3pm") == "Other times"
    assert feed_in.at(0, 0).price == 0
    assert parse_plan(plan()).feed_in.at(0, 0) is None  # no solar


def test_plans_come_back_oldest_first_and_cannot_start_together():
    later, first = plan(start_date="2027-01-11"), plan(name="Old")
    assert [(p.name, p.start) for p in parse_plans([later, first])] == [("Old", None), ("Mine", date(2027, 1, 11))]
    for clash in ([first, plan()], [first, later, plan(name="Third", start_date="2027-01-11")]):
        with pytest.raises(PlanError) as err:
            parse_plans(clash)
        assert err.value.code == "same_start"
    assert (plan_title(first), plan_title(later)) == ("Old", "Mine from 11 Jan 2027")


def test_ready_made_plans_work_once_every_price_is_filled_in():
    for settings in PRESETS.values():
        filled = {
            **settings,
            "daily_charge": settings.get("daily_charge", 1.1),
            **{
                key: [{"rate": 0.3, **row} for row in settings[key]] for key in ("usage", "feed_in")
            },
        }
        assert parse_plan(filled).name == settings["name"]
