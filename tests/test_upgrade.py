"""Meters set up by 0.6.0 and earlier, whose GloBird plans were built in."""

from datetime import date
from pathlib import Path

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.sapn.const import DOMAIN

from .common import FOUR_WEEKS, NMI, globird, meter
from .test_import import ALL_STATS, all_sums, backfill, slice_nem12

# Every sensor of 0.6.0. Losing one would lose its history, name and place on dashboards.
KEYS = {
    "import_this_cycle", "export_this_cycle", "peak_import_this_cycle", "offpeak_import_this_cycle",
    "shoulder_import_this_cycle", "paid_export_this_cycle", "unpaid_export_this_cycle",
    "super_export_this_cycle", "import_cost_this_cycle", "export_credit_this_cycle",
    "supply_charge_this_cycle", "zerohero_credit_this_cycle", "critical_peak_credit_this_cycle",
    "latest_complete_day", "import_latest_day", "export_latest_day", "cost_latest_day",
    "zerohero_latest_day", "zerohero_import_latest_day", "bill_this_cycle", "projected_bill",
    "last_bill", "zerohero_this_cycle", "data_through", "last_success",
}
STORED = {"days_back": 7, "run_times": "10:15,22:15", "cycle_start": "2026-08-03", "cycle_days": 28}


def old_meter(options: dict):
    """An entry as 0.6.0 left it."""
    return MockConfigEntry(
        domain=DOMAIN, version=1, unique_id=NMI[:10], title=f"SAPN {NMI}",
        data=dict(meter().data), options=options,
    )


@pytest.mark.parametrize("change", [None, "2027-01-11"])
async def test_built_in_plans_become_settings(hass, change):
    entry = old_meter({**STORED, **({"four4free_start": change} if change else {})})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    renamed = {
        key: registry.async_get_or_create(
            "sensor", DOMAIN, f"{NMI[:10]}_{key}", config_entry=entry, suggested_object_id=f"my_own_{key}"
        ).entity_id
        for key in KEYS
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 2
    assert entry.options == {"days_back": 7, "run_times": "10:15,22:15", "cycle_start": "2026-08-03", **FOUR_WEEKS}
    plans = globird(date.fromisoformat(change) if change else None)
    assert [dict(subentry.data) for subentry in entry.subentries.values()] == plans
    assert [subentry.title for subentry in entry.subentries.values()] == [
        "ZEROHERO", "FOUR4FREE from 11 Jan 2027",
    ][: len(plans)]
    # The same sensors as before, under whatever ids they had.
    registered = {
        item.unique_id.removeprefix(f"{NMI[:10]}_"): item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert registered == renamed
    # A second start changes nothing more.
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert len(entry.subentries) == len(plans)


async def test_a_meter_that_never_opened_its_options(hass):
    entry = old_meter({})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.options == FOUR_WEEKS and [plan.name for plan in entry.runtime_data.plans] == ["ZEROHERO"]


async def test_a_meter_from_a_later_version_is_left_alone(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=dict(meter().data), options={"days_back": 3})
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.options == {"days_back": 3} and entry.version == 3


async def test_upgrading_rewrites_no_history(hass, hass_storage, freezer, nem12_text):
    """Data stored by 0.6.0 has no record of the plans used, and its statistics are already right."""
    await hass.config.async_set_time_zone("Australia/Adelaide")
    freezer.move_to("2026-09-29T00:30:00+00:00")
    entry = old_meter(STORED)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await backfill(hass, slice_nem12(nem12_text, first="20260922", last="20260928"))
    await hass.async_block_till_done(wait_background_tasks=True)
    key = f"{DOMAIN}.{NMI[:10]}"
    assert hass_storage[key]["data"]["plans"] == globird()
    before = {name: await all_sums(hass, name) for name in ALL_STATS}
    assert await hass.config_entries.async_unload(entry.entry_id)
    del hass_storage[key]["data"]["plans"]  # as 0.6.0 wrote it
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    assert entry.runtime_data.status.last_attempt is None  # nothing was imported again
    assert {name: await all_sums(hass, name) for name in ALL_STATS} == before
    assert hass_storage[key]["data"]["plans"] == globird()


def test_wording_files_match():
    folder = Path(__file__).parent.parent / "custom_components/sapn"
    assert (folder / "strings.json").read_text() == (folder / "translations/en.json").read_text()
