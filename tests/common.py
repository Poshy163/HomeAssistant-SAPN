"""Helpers shared by the tests: example plans, pricing without Home Assistant, and a meter."""

from collections.abc import Iterable, Sequence
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sapn.const import CONF_NMI, DOMAIN, SUBENTRY_PLAN
from custom_components.sapn.plans import parse_plans, plan_title
from custom_components.sapn.presets import PRESETS
from custom_components.sapn.tariff import PricedData, Reading, price_readings

ADL = ZoneInfo("Australia/Adelaide")
NMI = "20012345678"
PREFIX = "sensor.sapn_meter_20012345678_"
FETCH = "custom_components.sapn.coordinator.fetch_nem12"
MONTHLY = {"cycle_length": 1, "cycle_unit": "months"}
FOUR_WEEKS = {"cycle_length": 28, "cycle_unit": "days"}

type Settings = dict[str, Any]


def globird(change: date | None = None) -> list[Settings]:
    """ZEROHERO, then FOUR4FREE from `change` if given: real plans with invoices to match."""
    plans = [PRESETS["globird_zerohero"]]
    if change is not None:
        plans.append({**PRESETS["globird_four4free"], "start_date": change.isoformat()})
    return plans


def price(
    rows: Iterable[tuple[datetime, float, float]],
    plans: Sequence[Settings] | None = None,
    events: Sequence[tuple[datetime, datetime]] = (),
) -> PricedData:
    """Price (start, import, export[, controlled load]) rows, on ZEROHERO by default."""
    settings = globird() if plans is None else plans
    return price_readings([Reading(*row) for row in rows], ADL, parse_plans(settings), events)


def meter(options: Settings | None = None, plans: Sequence[Settings] | None = None) -> MockConfigEntry:
    """A meter's config entry, on ZEROHERO by default."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=NMI[:10],
        title=f"SAPN {NMI}",
        data={CONF_EMAIL: "me@example.com", CONF_PASSWORD: "pw", CONF_NMI: NMI},
        options=options or {},
        subentries_data=[
            {"data": plan, "subentry_type": SUBENTRY_PLAN, "title": plan_title(plan), "unique_id": None}
            for plan in (globird() if plans is None else plans)
        ],
    )
