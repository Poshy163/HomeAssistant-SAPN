"""Timed runs retry hourly while SAPN has not published yesterday yet."""

from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.sapn.const import CATCH_UP_RETRIES, CONF_NMI, CONF_RUN_TIMES, DOMAIN
from custom_components.sapn.coordinator import catch_up_delay
from custom_components.sapn.portal import SapnAuthError

from .test_import import FETCH, NMI, slice_nem12

DATA_UP_TO = "sensor.sapn_meter_20012345678_data_up_to"


@pytest.fixture
async def entry(hass, freezer):
    await hass.config.async_set_time_zone("Australia/Adelaide")
    # 12:30 in Adelaide, 13:00 on NEM12 date 29 Sep: yesterday is NEM12 28 Sep.
    freezer.move_to("2026-09-29T03:00:00+00:00")
    config_entry = MockConfigEntry(
        domain=DOMAIN, unique_id=NMI[:10], title=f"SAPN {NMI}",
        data={CONF_EMAIL: "me@example.com", CONF_PASSWORD: "pw", CONF_NMI: NMI},
        # Tests start at 12:30 and stay within the next day's morning, so a
        # noon run keeps the timed runs out of their way.
        options={CONF_RUN_TIMES: "12:00"},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


@pytest.fixture
def behind(nem12_text) -> str:
    """Data up to NEM12 27 Sep: yesterday (28 Sep) not published yet."""
    return slice_nem12(nem12_text, last="20260927")


async def advance(hass, freezer, seconds: int) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def test_retries_hourly_until_yesterday_arrives(hass, entry, freezer, behind, nem12_text):
    with patch(FETCH, side_effect=[behind, behind, nem12_text]) as fetch:
        await advance(hass, freezer, 121)  # start-up run: still behind
        assert fetch.call_count == 1
        assert entry.runtime_data.missing_yesterday()
        await advance(hass, freezer, 3600)  # first retry: still behind
        assert fetch.call_count == 2
        await advance(hass, freezer, 3600)  # second retry: yesterday is in
        assert fetch.call_count == 3
        await advance(hass, freezer, 3600)
        assert fetch.call_count == 3
    assert not entry.runtime_data.missing_yesterday()
    assert hass.states.get(DATA_UP_TO).state == "2026-09-29T14:00:00+00:00"


async def test_no_retry_when_up_to_date(hass, entry, freezer, nem12_text):
    with patch(FETCH, return_value=nem12_text) as fetch:
        await advance(hass, freezer, 121)
        await advance(hass, freezer, 3600)
    assert fetch.call_count == 1


async def test_retries_stop_at_the_limit(hass, entry, freezer, behind):
    with patch(FETCH, return_value=behind) as fetch:
        await advance(hass, freezer, 121)
        for _ in range(CATCH_UP_RETRIES + 2):
            await advance(hass, freezer, 3600)
    assert fetch.call_count == 1 + CATCH_UP_RETRIES


async def test_rejected_login_is_not_retried(hass, entry, freezer):
    with patch(FETCH, side_effect=SapnAuthError("rejected")) as fetch:
        await advance(hass, freezer, 121)
        await advance(hass, freezer, 3600)
    assert fetch.call_count == 1


async def test_a_timed_run_replaces_the_waiting_retry(hass, entry, freezer, behind):
    coordinator = entry.runtime_data
    with patch(FETCH, return_value=behind) as fetch:
        await advance(hass, freezer, 121)  # 12:32: behind, retry due 13:32
        await advance(hass, freezer, 600)  # 12:42
        await coordinator.async_scheduled_fetch()  # a timed run: retry now due 13:42
        await async_wait_recording_done(hass)
        assert fetch.call_count == 2
        await advance(hass, freezer, 3060)  # 13:33: the old retry must not fire
        assert fetch.call_count == 2
        await advance(hass, freezer, 600)  # 13:43
        assert fetch.call_count == 3


async def test_retries_wait_out_the_night(hass, entry, freezer, behind):
    coordinator = entry.runtime_data
    with patch(FETCH, return_value=behind) as fetch:
        await advance(hass, freezer, 121)  # 12:32: behind, retry due 13:32
        freezer.move_to("2026-09-29T14:15:00+00:00")  # 23:45 in Adelaide
        await coordinator.async_scheduled_fetch()  # a late run: retry due 00:45
        await async_wait_recording_done(hass)
        assert fetch.call_count == 2
        await advance(hass, freezer, 3600)  # 00:45: retry; 01:45 is quiet, so 08:00
        assert fetch.call_count == 3
        await advance(hass, freezer, 7 * 3600)  # 07:45: nothing overnight
        assert fetch.call_count == 3
        await advance(hass, freezer, 16 * 60)  # 08:01
        assert fetch.call_count == 4


ADELAIDE = ZoneInfo("Australia/Adelaide")


@pytest.mark.parametrize(
    ("now", "seconds"),
    [
        ("2026-09-29T12:32:00+09:30", 3600),
        ("2026-09-29T23:45:00+09:30", 3600),  # due 00:45, before the quiet hours
        ("2026-09-30T00:45:00+09:30", 7 * 3600 + 15 * 60),  # due 01:45, waits for 08:00
        ("2026-09-30T06:30:00+09:30", 90 * 60),  # due 07:30, waits for 08:00
        ("2026-09-30T07:30:00+09:30", 3600),  # due 08:30, after them
        # Daylight saving starts at 02:00 on 4 Oct: 00:30 ACST to 08:00 ACDT is 6.5 h.
        ("2026-10-04T00:30:00+09:30", 6 * 3600 + 30 * 60),
    ],
)
def test_catch_up_delay(now: str, seconds: int) -> None:
    assert catch_up_delay(datetime.fromisoformat(now), ADELAIDE) == seconds


async def test_unload_cancels_the_waiting_retry(hass, entry, freezer, behind):
    with patch(FETCH, return_value=behind) as fetch:
        await advance(hass, freezer, 121)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await advance(hass, freezer, 3600)
    assert fetch.call_count == 1
