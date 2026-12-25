"""Settings screens: sign in and pick a meter, import settings, and electricity plans."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    FlowType,
    OptionsFlow,
    SubentryFlowContext,
    SubentryFlowResult,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    ObjectSelectorConfig,
    Selector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_CONTROLLED_LOAD,
    CONF_CYCLE_LENGTH,
    CONF_CYCLE_START,
    CONF_CYCLE_UNIT,
    CONF_DAYS_BACK,
    CONF_NMI,
    CONF_RUN_TIMES,
    CYCLE_DAYS,
    CYCLE_MONTHS,
    DEFAULT_CONTROLLED_LOAD,
    DEFAULT_CYCLE_LENGTH,
    DEFAULT_CYCLE_UNIT,
    DEFAULT_DAYS_BACK,
    DEFAULT_RUN_TIMES,
    DOMAIN,
    SUBENTRY_PLAN,
)
from .coordinator import parse_run_times
from .plans import DAYS, PlanError, parse_plans, plan_title
from .portal import SapnAuthError, SapnError, login_and_list_nmis
from .presets import PRESETS

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
    }
)

# When bills start and how long they cover: asked during setup and in the settings.
CYCLE_FIELDS = {
    vol.Optional(CONF_CYCLE_START): DateSelector(),
    vol.Required(CONF_CYCLE_LENGTH): NumberSelector(
        NumberSelectorConfig(min=1, max=366, step=1, mode=NumberSelectorMode.BOX)
    ),
    vol.Required(CONF_CYCLE_UNIT): SelectSelector(
        SelectSelectorConfig(
            options=[CYCLE_DAYS, CYCLE_MONTHS],
            translation_key="cycle_unit",
            mode=SelectSelectorMode.DROPDOWN,
        )
    ),
}
DEFAULT_CYCLE = {CONF_CYCLE_LENGTH: DEFAULT_CYCLE_LENGTH, CONF_CYCLE_UNIT: DEFAULT_CYCLE_UNIT}
# Billing cycle lengths that make sense, by unit.
CYCLE_LENGTHS = {CYCLE_DAYS: range(7, 367), CYCLE_MONTHS: range(1, 13)}


def _cycle_errors(values: Mapping[str, Any]) -> dict[str, str]:
    if values[CONF_CYCLE_LENGTH] in CYCLE_LENGTHS[values[CONF_CYCLE_UNIT]]:
        return {}
    return {CONF_CYCLE_LENGTH: "invalid_cycle"}


class SapnConfigFlow(ConfigFlow, domain=DOMAIN):
    """Log in to SAPN's Your Meter Data and pick an NMI."""

    VERSION = 2

    def __init__(self) -> None:
        self._credentials: dict[str, str] = {}
        self._nmis: list[str] = []
        self._nmi = ""

    async def _async_login(self, email: str, password: str) -> tuple[list[str], dict[str, str]]:
        errors: dict[str, str] = {}
        nmis: list[str] = []
        try:
            nmis = await self.hass.async_add_executor_job(login_and_list_nmis, email, password)
        except SapnAuthError:
            errors["base"] = "invalid_auth"
        except SapnError:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error signing in to SAPN")
            errors["base"] = "unknown"
        else:
            if not nmis:
                errors["base"] = "no_nmis"
        return nmis, errors

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            nmis, errors = await self._async_login(user_input[CONF_EMAIL], user_input[CONF_PASSWORD])
            if not errors:
                self._credentials = {
                    CONF_EMAIL: user_input[CONF_EMAIL],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
                self._nmis = nmis
                if len(nmis) == 1:
                    return await self._async_pick(nmis[0])
                return await self.async_step_nmi()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, {CONF_EMAIL: (user_input or {}).get(CONF_EMAIL)}
            ),
            errors=errors,
        )

    async def async_step_nmi(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self._async_pick(user_input[CONF_NMI])
        return self.async_show_form(
            step_id="nmi",
            data_schema=vol.Schema(
                {vol.Required(CONF_NMI): SelectSelector(SelectSelectorConfig(options=self._nmis))}
            ),
        )

    async def _async_pick(self, nmi: str) -> ConfigFlowResult:
        await self.async_set_unique_id(nmi[:10])
        self._abort_if_unique_id_configured()
        self._nmi = nmi
        return await self.async_step_billing()

    async def async_step_billing(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The billing cycle, which the bill sensors need."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_CYCLE_LENGTH] = int(user_input[CONF_CYCLE_LENGTH])
            errors = _cycle_errors(user_input)
            if not errors:
                return self.async_create_entry(
                    title=f"SAPN {self._nmi}",
                    data={**self._credentials, CONF_NMI: self._nmi},
                    options=user_input,
                )
        return self.async_show_form(
            step_id="billing",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(CYCLE_FIELDS), user_input or DEFAULT_CYCLE
            ),
            errors=errors,
        )

    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Go straight on to the electricity plan.

        Home Assistant versions that cannot do this never call it, and there the
        plan is added from the integration's page.
        """
        plan = await self.hass.config_entries.subentries.async_init(
            (result["result"].entry_id, SUBENTRY_PLAN),
            context=SubentryFlowContext(source=SOURCE_USER),
        )
        result["next_flow"] = (FlowType.CONFIG_SUBENTRIES_FLOW, plan["flow_id"])
        return result

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            _nmis, errors = await self._async_login(entry.data[CONF_EMAIL], user_input[CONF_PASSWORD])
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SapnOptionsFlow:
        return SapnOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_PLAN: PlanFlow}


class SapnOptionsFlow(OptionsFlow):
    """Re-import window, schedule, billing cycle and controlled load."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            for key in (CONF_DAYS_BACK, CONF_CYCLE_LENGTH):
                user_input[key] = int(user_input[key])
            # An emptied field is left out of the input, and the default is not empty.
            register = user_input.get(CONF_CONTROLLED_LOAD, "").strip().upper()
            try:
                parse_run_times(user_input[CONF_RUN_TIMES])
            except ValueError:
                errors[CONF_RUN_TIMES] = "invalid_run_times"
            errors.update(_cycle_errors(user_input))
            if register and not re.fullmatch(r"E[0-9A-Z]", register):
                errors[CONF_CONTROLLED_LOAD] = "invalid_register"
            if not errors:
                return self.async_create_entry(data={**user_input, CONF_CONTROLLED_LOAD: register})
        current = user_input or {
            CONF_DAYS_BACK: DEFAULT_DAYS_BACK,
            CONF_RUN_TIMES: DEFAULT_RUN_TIMES,
            **DEFAULT_CYCLE,
            CONF_CONTROLLED_LOAD: DEFAULT_CONTROLLED_LOAD,
            **self.config_entry.options,
        }
        schema = vol.Schema(
            {
                vol.Required(CONF_DAYS_BACK): NumberSelector(
                    NumberSelectorConfig(min=1, max=60, step=1, mode=NumberSelectorMode.BOX)
                ),
                vol.Required(CONF_RUN_TIMES): TextSelector(),
                **CYCLE_FIELDS,
                vol.Optional(CONF_CONTROLLED_LOAD): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, current),
            errors=errors,
        )


def _number(unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(step="any", unit_of_measurement=unit, mode=NumberSelectorMode.BOX)
    )


PER_KWH = _number("$/kWh")
KWH = _number("kWh")


def _rows(translation_key: str, shown: str, fields: dict[str, Selector[Any]]) -> ObjectSelector:
    """A list edited row by row, each listed by its name and one other field.

    No field is marked as required, so that a missing one gets a message that
    names the row (see PlanError) and not Home Assistant's general one.
    """
    return ObjectSelector(
        ObjectSelectorConfig(
            # As plain dicts: older Home Assistant versions cannot check rows against selectors.
            fields={name: selector.serialize() for name, selector in fields.items()},  # type: ignore[misc]
            multiple=True,
            label_field="name",
            description_field=shown,
            translation_key=translation_key,
        )
    )


RATE_FIELDS: dict[str, Selector[Any]] = {
    "name": TextSelector(),
    "rate": PER_KWH,
    "times": TextSelector(),
    "days": SelectSelector(
        SelectSelectorConfig(
            options=list(DAYS),
            multiple=True,
            translation_key="weekday",
            mode=SelectSelectorMode.DROPDOWN,
        )
    ),
    "daily_kwh": KWH,
    "rate_after": PER_KWH,
    "bill_name": TextSelector(),
}
RATES = _rows("rate", "rate", RATE_FIELDS)
BONUSES = _rows("bonus", "rate", RATE_FIELDS)
CREDITS = _rows(
    "daily_credit",
    "amount",
    {
        "name": TextSelector(),
        "amount": _number("$"),
        "times": TextSelector(),
        "limit_kwh": KWH,
        "bill_name": TextSelector(),
    },
)

# A required number starts at 0 in the form, which is easy to overlook. An optional
# one starts empty, and parse_plan asks for it.
COMMON_FIELDS = {
    vol.Required("name"): TextSelector(),
    vol.Optional("start_date"): DateSelector(),
    vol.Optional("daily_charge"): _number("$/day"),
}
SINGLE_RATE_SCHEMA = vol.Schema(
    {
        **COMMON_FIELDS,
        vol.Optional("usage_rate"): PER_KWH,
        vol.Optional("feed_in_rate"): PER_KWH,
    }
)
EXTRAS = ("controlled_load", "export_bonus", "daily_credits", "event_rate", "discount")
DETAILS_SCHEMA = vol.Schema(
    {
        **COMMON_FIELDS,
        vol.Required("usage"): RATES,
        vol.Optional("feed_in"): RATES,
        vol.Required("extras"): section(
            vol.Schema(
                {
                    vol.Optional("controlled_load"): RATES,
                    vol.Optional("export_bonus"): BONUSES,
                    vol.Optional("daily_credits"): CREDITS,
                    vol.Optional("event_rate"): PER_KWH,
                    vol.Optional("discount"): _number("%"),
                }
            ),
            {"collapsed": True},
        ),
    }
)


def _without_blanks(values: Mapping[str, Any]) -> dict[str, Any]:
    """Drop what a form leaves empty, in list rows too."""
    out = {
        key: [_without_blanks(row) if isinstance(row, dict) else row for row in value]
        if isinstance(value, list)
        else value
        for key, value in values.items()
    }
    return {key: value for key, value in out.items() if value not in (None, "", [], {})}


class PlanFlow(ConfigSubentryFlow):
    """Add or change one electricity plan."""

    def __init__(self) -> None:
        self._plan: dict[str, Any] = {}

    def _copies(self) -> dict[str, tuple[str, dict[str, Any]]]:
        """Every plan set up so far, on any meter: choice to (label, settings)."""
        entries = self.hass.config_entries.async_entries(DOMAIN)
        return {
            f"{entry.entry_id}_{subentry.subentry_id}": (
                f"Copy of {subentry.title}" + (f" ({entry.title})" if len(entries) > 1 else ""),
                {key: value for key, value in subentry.data.items() if key != "start_date"},
            )
            for entry in entries
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_PLAN
        }

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Choose what to start from: a ready-made plan, or one already set up."""
        copies = self._copies()
        if user_input is not None:
            choice = user_input["start_from"]
            if choice == "single_rate":
                return await self.async_step_single_rate()
            self._plan = deepcopy(copies[choice][1] if choice in copies else PRESETS[choice])
            return await self.async_step_details()
        options = [
            *(SelectOptionDict(value=choice, label=choice) for choice in ("single_rate", *PRESETS)),
            *(SelectOptionDict(value=choice, label=copy[0]) for choice, copy in copies.items()),
        ]
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("start_from"): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            translation_key="start_from",
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_single_rate(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The short form for a plan with one price all day."""
        if user_input is None:
            return self._form("single_rate", SINGLE_RATE_SCHEMA, {})
        plan = _without_blanks(user_input)
        if (rate := plan.pop("usage_rate", None)) is not None:
            plan["usage"] = [{"name": "Anytime", "rate": rate, "bill_name": "Usage"}]
        if (rate := plan.pop("feed_in_rate", None)) is not None:
            plan["feed_in"] = [{"name": "Solar", "rate": rate, "bill_name": "Solar feed-in"}]
        if error := self._problem(plan):
            return self._form("single_rate", SINGLE_RATE_SCHEMA, user_input, error)
        return self._save(plan)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a plan."""
        self._plan = deepcopy(dict(self._get_reconfigure_subentry().data))
        return await self.async_step_details()

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The full form."""
        error = None
        if user_input is not None:
            extras = user_input.pop("extras")
            self._plan = _without_blanks({**user_input, **extras})
            if (error := self._problem(self._plan)) is None:
                return self._save(self._plan)
        shown = {**self._plan, "extras": {key: self._plan.get(key) for key in EXTRAS}}
        return self._form("details", DETAILS_SCHEMA, shown, error)

    def _form(
        self,
        step: str,
        schema: vol.Schema,
        values: Mapping[str, Any],
        error: PlanError | None = None,
    ) -> SubentryFlowResult:
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(schema, values),
            errors={"base": error.code} if error else {},
            description_placeholders=error.placeholders if error else None,
        )

    def _problem(self, plan: dict[str, Any]) -> PlanError | None:
        """What stops this plan from working beside the meter's others, if anything."""
        edited = self.context.get("subentry_id") if self.source == SOURCE_RECONFIGURE else None
        others = [
            subentry.data
            for subentry in self._get_entry().subentries.values()
            if subentry.subentry_type == SUBENTRY_PLAN and subentry.subentry_id != edited
        ]
        try:
            parse_plans([*others, plan])
        except PlanError as err:
            return err
        return None

    def _save(self, plan: dict[str, Any]) -> SubentryFlowResult:
        """Store the plan. The entry's update listener reloads it with the new prices."""
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=plan_title(plan),
                data=plan,
            )
        return self.async_create_entry(title=plan_title(plan), data=plan)
