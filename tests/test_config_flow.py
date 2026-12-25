"""Signing in, picking a meter, and the import settings."""

from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType

from custom_components.sapn.const import CONF_NMI, DOMAIN
from custom_components.sapn.portal import SapnAuthError

from .common import meter

LOGIN = "custom_components.sapn.config_flow.login_and_list_nmis"


async def test_one_meter_goes_straight_to_its_billing_cycle(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(LOGIN, return_value=["20012345678"]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "pw"}
        )
    assert result["step_id"] == "billing"
    suggested = {key: (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    assert suggested == {"cycle_start": None, "cycle_length": 1, "cycle_unit": "months"}
    cycle = {"cycle_start": "2026-08-03", "cycle_length": 28, "cycle_unit": "days"}
    with patch("custom_components.sapn.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**cycle, "cycle_unit": "months"}
        )
        assert result["errors"] == {"cycle_length": "invalid_cycle"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], cycle)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "SAPN 20012345678"
    assert result["data"] == {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "pw", CONF_NMI: "20012345678"}
    assert result["options"] == cycle
    assert result["result"].unique_id == "2001234567"


async def test_bad_password_shows_error(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(LOGIN, side_effect=SapnAuthError("nope")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "bad"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_multiple_nmis_asks_which(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(LOGIN, return_value=["20012345678", "20099999990"]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "pw"}
        )
    assert result["step_id"] == "nmi"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_NMI: "20099999990"})
    with patch("custom_components.sapn.async_setup_entry", return_value=True):
        # The start can be filled in later.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"cycle_length": 1, "cycle_unit": "months"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_NMI] == "20099999990"


async def test_a_meter_is_set_up_once(hass):
    meter().add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(LOGIN, return_value=["20012345678"]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "pw"}
        )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "already_configured")


async def test_reauth_updates_password(hass):
    entry = meter()
    entry.add_to_hass(hass)
    assert entry.data[CONF_PASSWORD] == "pw"
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    with patch(LOGIN, return_value=["20012345678"]), patch("custom_components.sapn.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PASSWORD: "new"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"


SETTINGS = {
    "days_back": 7, "run_times": "10:15,22:15", "cycle_start": "2026-08-03",
    "cycle_length": 28, "cycle_unit": "days", "controlled_load_register": "E2",
}


async def submit(hass, entry, settings):
    shown = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(shown["flow_id"], settings)


@pytest.mark.parametrize(
    ("wrong", "errors"),
    [
        ({"run_times": "ten past ten"}, {"run_times": "invalid_run_times"}),
        ({"cycle_unit": "months"}, {"cycle_length": "invalid_cycle"}),  # 28 months
        ({"cycle_length": 1}, {"cycle_length": "invalid_cycle"}),  # 1 day
        ({"controlled_load_register": "hot water"}, {"controlled_load_register": "invalid_register"}),
        ({"controlled_load_register": "B1"}, {"controlled_load_register": "invalid_register"}),
    ],
)
async def test_import_settings_are_checked(hass, wrong, errors):
    entry = meter()
    entry.add_to_hass(hass)
    result = await submit(hass, entry, {**SETTINGS, **wrong})
    assert result["errors"] == errors
    # What was typed stays in the form, and a corrected one saves.
    suggested = {key: key.description["suggested_value"] for key in result["data_schema"].schema}
    assert suggested == {**SETTINGS, **wrong}
    result = await hass.config_entries.options.async_configure(result["flow_id"], SETTINGS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == SETTINGS


async def test_import_settings_start_from_defaults_and_can_be_cleared(hass):
    entry = meter()
    entry.add_to_hass(hass)
    shown = await hass.config_entries.options.async_init(entry.entry_id)
    suggested = {key: (key.description or {}).get("suggested_value") for key in shown["data_schema"].schema}
    assert suggested == {
        "days_back": 7, "run_times": "10:15,22:15", "cycle_start": None,
        "cycle_length": 1, "cycle_unit": "months", "controlled_load_register": "E2",
    }
    await submit(hass, entry, {**SETTINGS, "controlled_load_register": " e3 "})
    assert entry.options["controlled_load_register"] == "E3"
    # A field emptied in the form is left out of what it sends.
    cleared = {k: v for k, v in SETTINGS.items() if k not in ("cycle_start", "controlled_load_register")}
    await submit(hass, entry, cleared)
    assert entry.options == {**cleared, "controlled_load_register": ""}
