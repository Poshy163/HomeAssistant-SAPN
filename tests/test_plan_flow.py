"""Adding, copying, changing and removing plans, and what that does to stored data."""

from datetime import date
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER, FlowType
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.sapn.const import DOMAIN, SUBENTRY_PLAN
from custom_components.sapn.presets import PRESETS
from custom_components.sapn.tariff import bill_report

from .common import FETCH, FOUR_WEEKS, PREFIX, globird, meter
from .test_config_flow import LOGIN
from .test_cycles import _setup
from .test_import import all_sums, backfill, engine, slice_nem12

EXTRAS = ("controlled_load", "export_bonus", "daily_credits", "event_rate", "discount")
SIMPLE = {"name": "Flat", "daily_charge": 1.1, "usage_rate": 0.36, "feed_in_rate": 0.05}


def as_form(plan: dict) -> dict:
    """A plan's settings the way the full form sends them."""
    return {
        **{key: value for key, value in plan.items() if key not in EXTRAS},
        "extras": {key: value for key, value in plan.items() if key in EXTRAS},
    }


def shown(result) -> dict:
    """What a form is filled in with."""
    out = {}
    for key, field in result["data_schema"].schema.items():
        if key == "extras":
            inner = {k: (k.description or {}).get("suggested_value") for k in field.schema.schema}
            out[str(key)] = {str(k): v for k, v in inner.items() if v is not None}
        elif (value := (key.description or {}).get("suggested_value")) is not None:
            out[str(key)] = value
    return out


@pytest.fixture
async def empty(hass):
    """A meter without a plan."""
    entry = meter(plans=[])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def begin(hass, entry, start_from: str):
    flows = hass.config_entries.subentries
    result = await flows.async_init((entry.entry_id, SUBENTRY_PLAN), context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    return await flows.async_configure(result["flow_id"], {"start_from": start_from})


async def submit(hass, result, data):
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], data)
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def change(hass, entry, subentry):
    return await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)


def saved(entry) -> dict[str, dict]:
    return {subentry.title: dict(subentry.data) for subentry in entry.subentries.values()}


async def test_one_price_all_day(hass, empty):
    result = await begin(hass, empty, "single_rate")
    assert result["step_id"] == "single_rate" and shown(result) == {}
    for missing, code in (("daily_charge", "daily_charge"), ("usage_rate", "no_usage")):
        result = await submit(hass, result, {k: v for k, v in SIMPLE.items() if k != missing})
        assert result["errors"] == {"base": code}
    result = await submit(hass, result, {**SIMPLE, "usage_rate": 36})
    assert (result["errors"], result["description_placeholders"]) == ({"base": "cents"}, {"name": "Anytime"})
    assert shown(result) == {**SIMPLE, "usage_rate": 36}
    result = await submit(hass, result, SIMPLE)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert saved(empty) == {"Flat": {
        "name": "Flat", "daily_charge": 1.1,
        "usage": [{"name": "Anytime", "rate": 0.36, "bill_name": "Usage"}],
        "feed_in": [{"name": "Solar", "rate": 0.05, "bill_name": "Solar feed-in"}],
    }}
    # The meter reloaded with it: the sensors for money and for the rate are there.
    assert [plan.name for plan in empty.runtime_data.plans] == ["Flat"]
    assert hass.states.get(PREFIX + "anytime_import_this_cycle") is not None
    assert hass.states.get(PREFIX + "bill_this_cycle") is not None


async def test_one_price_without_solar(hass, empty):
    result = await begin(hass, empty, "single_rate")
    await submit(hass, result, {**{k: v for k, v in SIMPLE.items() if k != "feed_in_rate"}, "start_date": "2026-09-01"})
    (settings,) = saved(empty).values()
    assert "feed_in" not in settings and list(saved(empty)) == ["Flat from 1 Sep 2026"]
    assert hass.states.get(PREFIX + "paid_export_this_cycle") is None


async def test_prices_by_time_of_day_have_to_be_filled_in(hass, empty):
    result = await begin(hass, empty, "time_of_use")
    form = shown(result)
    assert [(row["name"], row.get("rate")) for row in form["usage"]] == [
        ("Peak", None), ("Off-peak", None), ("Solar sponge", None),
    ]
    result = await submit(hass, result, {**form, "daily_charge": 1.05})
    assert (result["errors"], result["description_placeholders"]) == ({"base": "no_price"}, {"name": "Peak"})
    form = shown(result)
    assert form["daily_charge"] == 1.05  # nothing typed is lost
    for key in ("usage", "feed_in"):
        form[key] = [{**row, "rate": 0.2} for row in form[key]]
    result = await submit(hass, result, form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert hass.states.get(PREFIX + "solar_sponge_import_this_cycle") is not None


@pytest.mark.parametrize("preset", ["globird_zerohero", "globird_four4free"])
async def test_a_ready_made_plan_saves_as_it_is(hass, empty, preset):
    result = await begin(hass, empty, preset)
    assert shown(result) == {"extras": {}, **as_form(PRESETS[preset])}
    result = await submit(hass, result, shown(result))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert saved(empty) == {PRESETS[preset]["name"]: PRESETS[preset]}


async def test_blanks_are_not_stored(hass, empty):
    result = await begin(hass, empty, "globird_zerohero")
    form = shown(result)
    form["usage"][0] = {**form["usage"][0], "days": [], "bill_name": ""}
    form["extras"]["controlled_load"] = []
    result = await submit(hass, result, form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (settings,) = saved(empty).values()
    assert settings["usage"][0] == {"name": "Peak", "rate": 0.572, "times": "4pm-11pm"}
    assert "controlled_load" not in settings


async def test_a_copy_needs_its_own_first_day(hass, empty):
    await submit(hass, await begin(hass, empty, "single_rate"), SIMPLE)
    (subentry,) = empty.subentries.values()
    choice = f"{empty.entry_id}_{subentry.subentry_id}"
    flows = hass.config_entries.subentries
    result = await flows.async_init((empty.entry_id, SUBENTRY_PLAN), context={"source": SOURCE_USER})
    (options,) = (field.config["options"] for field in result["data_schema"].schema.values())
    assert options[-1] == {"value": choice, "label": "Copy of Flat"}
    result = await flows.async_configure(result["flow_id"], {"start_from": choice})
    form = shown(result)
    assert form["usage"] == subentry.data["usage"]
    result = await submit(hass, result, form)
    assert (result["errors"], result["description_placeholders"]) == ({"base": "same_start"}, {"name": "Flat"})
    form["usage"] = [{**form["usage"][0], "rate": 0.4}]
    await submit(hass, result, {**form, "start_date": "2026-07-01"})
    assert list(saved(empty)) == ["Flat", "Flat from 1 Jul 2026"]
    assert subentry.data["usage"][0]["rate"] == 0.36  # the original is as it was


async def test_a_plan_can_be_copied_from_another_meter(hass, empty):
    plan = {"data": globird()[0], "subentry_type": SUBENTRY_PLAN, "title": "ZEROHERO", "unique_id": None}
    MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="2009999999", title="SAPN 20099999990", subentries_data=[plan]
    ).add_to_hass(hass)
    result = await hass.config_entries.subentries.async_init(
        (empty.entry_id, SUBENTRY_PLAN), context={"source": SOURCE_USER}
    )
    (options,) = (field.config["options"] for field in result["data_schema"].schema.values())
    assert options[-1]["label"] == "Copy of ZEROHERO (SAPN 20099999990)"
    result = await submit(hass, result, {"start_from": options[-1]["value"]})
    await submit(hass, result, shown(result))
    assert saved(empty) == {"ZEROHERO": globird()[0]}


async def test_setting_up_a_meter_leads_on_to_its_plan(hass):
    if not hasattr(FlowType, "CONFIG_SUBENTRIES_FLOW"):
        pytest.skip("This Home Assistant version cannot open the plan form by itself")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(LOGIN, return_value=["20012345678"]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "pw"}
        )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"cycle_length": 1, "cycle_unit": "months"}
    )
    await hass.async_block_till_done()
    kind, flow_id = result["next_flow"]
    assert kind is FlowType.CONFIG_SUBENTRIES_FLOW
    (flow,) = hass.config_entries.subentries.async_progress()
    assert (flow["flow_id"], flow["step_id"]) == (flow_id, "user")


async def test_changing_a_plan_redoes_the_past_without_a_download(hass, freezer, nem12_text):
    """ZEROHERO, then FOUR4FREE added, corrected and removed, with data to 28 Sep."""
    text = slice_nem12(nem12_text, first="20260912", last="20260928")
    first, last = date(2026, 9, 14), date(2026, 9, 28)
    entry = await _setup(hass, freezer, {"cycle_start": "2026-09-14", **FOUR_WEEKS})
    await backfill(hass, text)
    await hass.async_block_till_done(wait_background_tasks=True)
    supply = {"before": await all_sums(hass, "supply_charge")}
    days = 17  # 12 to 28 Sep
    assert supply["before"][-1][1] == pytest.approx(days * 2.035)
    old = bill_report(engine(text), first, last)["total"]

    async def figures():
        await async_wait_recording_done(hass)
        states = {key: hass.states.get(PREFIX + key) for key in ("bill_this_cycle", "projected_bill")}
        return (
            *(float(state.state) for state in states.values()),
            states["projected_bill"].attributes["plan_change"],
            (await all_sums(hass, "supply_charge"))[-1][1],
        )

    with patch(FETCH, side_effect=AssertionError("Nothing may be downloaded")):
        # Added ahead of the day it starts, it moves only the projection.
        result = await begin(hass, entry, "globird_four4free")
        await submit(hass, result, {**shown(result), "start_date": "2026-10-05"})
        new = bill_report(engine(text, first), first, last)["total"]
        assert await figures() == (
            old, pytest.approx(old + old / 15 * 6 + new / 15 * 7, abs=0.006), "2026-10-05",
            pytest.approx(days * 2.035),
        )
        # With an earlier first day, the days since then are redone and those before are not.
        added = list(entry.subentries.values())[-1]
        result = await change(hass, entry, added)
        assert shown(result)["start_date"] == "2026-10-05"
        result = await submit(hass, result, {**shown(result), "start_date": "2026-09-21"})
        assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
        assert added.title == "FOUR4FREE from 21 Sep 2026"
        mixed = bill_report(engine(text, date(2026, 9, 21)), first, last)["total"]
        assert await figures() == (
            mixed, pytest.approx(mixed + new / 15 * 13, abs=0.006), "2026-09-21",
            pytest.approx(9 * 2.035 + 8 * 1.98),
        )
        # Removed, everything is as it was.
        hass.config_entries.async_remove_subentry(entry, added.subentry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await figures() == (old, round(old / 15 * 28, 2), None, pytest.approx(days * 2.035))
        after = await all_sums(hass, "supply_charge")
        assert [value for _, value in after] == pytest.approx([value for _, value in supply["before"]])


async def test_a_renamed_price_takes_its_history_along(hass, freezer, nem12_text):
    text = slice_nem12(nem12_text, first="20260922", last="20260928")
    entry = await _setup(hass, freezer, {})
    await backfill(hass, text)
    await hass.async_block_till_done(wait_background_tasks=True)
    shoulder = await all_sums(hass, "import_shoulder")
    assert shoulder[-1][1] > 0
    (subentry,) = entry.subentries.values()
    result = await change(hass, entry, subentry)
    form = shown(result)
    form["usage"][2] = {**form["usage"][2], "name": "Day"}
    await submit(hass, result, form)
    await async_wait_recording_done(hass)
    assert [value for _, value in await all_sums(hass, "import_day")] == pytest.approx(
        [value for _, value in shoulder]
    )
    # The old statistic stays, but counts nothing over the days that were redone.
    assert {value for _, value in await all_sums(hass, "import_shoulder")} == {0}
    assert hass.states.get(PREFIX + "day_import_this_cycle") is not None
    assert hass.states.get(PREFIX + "shoulder_import_this_cycle") is None


async def test_a_rebuild_cut_short_is_done_at_the_next_start(hass, freezer, nem12_text):
    entry = await _setup(hass, freezer, {})
    await backfill(hass, slice_nem12(nem12_text, first="20260922", last="20260928"))
    await hass.async_block_till_done(wait_background_tasks=True)
    (subentry,) = entry.subentries.values()
    with patch("custom_components.sapn.coordinator.async_import", side_effect=ValueError("disk full")):
        hass.config_entries.async_update_subentry(entry, subentry, data={**subentry.data, "daily_charge": 1.0})
        await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    assert entry.runtime_data.status.error == "disk full"
    assert (await all_sums(hass, "supply_charge"))[-1][1] == pytest.approx(7 * 2.035)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    assert (await all_sums(hass, "supply_charge"))[-1][1] == pytest.approx(7 * 1.0)
