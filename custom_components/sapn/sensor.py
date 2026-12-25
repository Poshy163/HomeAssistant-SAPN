"""Sensors for the SAPN meter data integration.

Every meter gets the metered totals. Money sensors, and those for a rate, bonus
or credit, exist only when one of the meter's plans has that feature, and take
their name from the plan.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SapnConfigEntry
from .const import CURRENCY, DOMAIN
from .coordinator import SapnCoordinator, SapnStatus
from .plans import DailyCredit, Plan
from .tariff import cents

type Report = dict[str, Any] | None
type LineFilter = Callable[[dict[str, Any]], bool]

IMPORT_KINDS = ("usage", "controlled_load")
EXPORT_KINDS = ("feed_in", "export_bonus")


def _credit_days(report: Report, key: str, result: str) -> list[str]:
    """Dates in a report that earned or missed one daily credit."""
    days = report["daily_credits"].get(key, {}).get(result, []) if report else []
    return [day if isinstance(day, str) else day["date"] for day in days]


def _bill_attributes(report: Report) -> dict[str, Any] | None:
    """Invoice-style attributes shared by the cycle sensors."""
    if report is None:
        return None
    return {
        "start_date": report["start_date"],
        "end_date": report["end_date"],
        "days": report["days"],
        "lines": report["lines"],
        "gst": report["gst"],
        "import_kwh": report["metered"]["import_kwh"],
        "export_kwh": report["metered"]["export_kwh"],
        "unpriced_days": report["unpriced_days"],
    }


def _current_attributes(status: SapnStatus) -> dict[str, Any] | None:
    if status.cycle is None:
        return None
    return {
        **(_bill_attributes(status.cycle) or {}),
        **{key: status.cycle[key] for key in ("cycle_start", "cycle_end", "days_in_cycle", "data_to")},
    }


def _previous_attributes(status: SapnStatus) -> dict[str, Any] | None:
    if status.previous_cycle is None:
        return None
    return {
        **(_bill_attributes(status.previous_cycle) or {}),
        "complete": status.previous_cycle["complete"],
    }


def _projection_attributes(status: SapnStatus) -> dict[str, Any] | None:
    if status.cycle is None:
        return None
    return {
        "based_on_days": status.cycle["days"],
        "cycle_end": status.cycle["cycle_end"],
        "plan_change": status.cycle["plan_change"],
    }


def _import_attributes(status: SapnStatus) -> dict[str, Any]:
    return {
        "last_attempt": status.last_attempt.isoformat() if status.last_attempt else None,
        "error": status.error,
        "hours_imported": status.hours_imported,
        "import_first": status.import_first.isoformat() if status.import_first else None,
        "import_last": status.import_last.isoformat() if status.import_last else None,
    }


def _cycle_period_attributes(status: SapnStatus) -> dict[str, Any] | None:
    if status.cycle is None:
        return None
    return {
        key: status.cycle[key]
        for key in ("cycle_start", "cycle_end", "data_to", "days", "incomplete_days")
    }


def _critical_peak_attributes(status: SapnStatus) -> dict[str, Any] | None:
    if status.cycle is None:
        return None
    return {
        **(_cycle_period_attributes(status) or {}),
        "export_kwh": status.cycle["critical_peak"]["export_kwh"],
        "events": status.cycle["critical_peak"]["events"],
    }


def _day_attributes(status: SapnStatus) -> dict[str, Any] | None:
    if status.latest_day is None:
        return None
    return {
        "date": status.latest_day["start_date"],
        "period_start": status.latest_day["period_start"],
        "period_end": status.latest_day["period_end"],
    }


def _cycle_metered(status: SapnStatus, key: str) -> float | None:
    return status.cycle["metered"][key] if status.cycle else None


def _day_metered(status: SapnStatus, key: str) -> float | None:
    return status.latest_day["metered"][key] if status.latest_day else None


def _cycle_lines(
    status: SapnStatus, wanted: LineFilter, field_name: str, sign: int = 1
) -> float | None:
    """Add up one column of the bill lines a sensor covers, across a change of plan."""
    if status.cycle is None or status.cycle["total"] is None:
        return None
    return cents(
        sign * sum(line[field_name] for line in status.cycle["lines"] if wanted(line))
    )


def _of_kind(*kinds: str) -> LineFilter:
    return lambda line: line["kind"] in kinds


def _of_rate(key: str, *kinds: str) -> LineFilter:
    return lambda line: line["kind"] in kinds and line["key"] == key


def _has_credit(report: Report, key: str) -> bool:
    """Whether the plan behind a one-day report pays this daily credit."""
    return report is not None and any(
        line["kind"] == "daily_credit" and line["key"] == key for line in report["lines"]
    )


def _credit_evidence(status: SapnStatus, key: str) -> Report:
    """The latest day's test for one daily credit, once its window has readings."""
    if status.latest_day is None:
        return None
    return next(iter(status.latest_day["daily_credits"].get(key, {}).get("days", [])), None)


def _credit_result(status: SapnStatus, key: str) -> str | None:
    if not _has_credit(status.latest_day, key):
        return None
    test = _credit_evidence(status, key)
    if test is None or not test["complete"]:
        return "pending"
    return "earned" if test["earned"] else "missed"


def _credit_import(status: SapnStatus, key: str) -> float | None:
    test = _credit_evidence(status, key)
    return test["import_kwh"] if test is not None else None


def _credit_day_attributes(status: SapnStatus, credit: DailyCredit) -> dict[str, Any] | None:
    attributes = _day_attributes(status)
    if attributes is None or not _has_credit(status.latest_day, credit.key):
        return attributes
    test = dict(_credit_evidence(status, credit.key) or {})
    return {**attributes, "threshold_kwh": test.pop("limit_kwh", credit.limit_kwh), **test}


def _credit_cycle_attributes(status: SapnStatus, key: str) -> dict[str, Any] | None:
    if status.cycle is None:
        return None
    return {result: _credit_days(status.cycle, key, result) for result in ("earned", "missed")}


@dataclass(frozen=True, kw_only=True)
class SapnSensorDescription(SensorEntityDescription):
    """Describes a SAPN sensor."""

    value_fn: Callable[[SapnStatus], Any]
    attributes_fn: Callable[[SapnStatus], dict[str, Any] | None] = lambda status: None
    placeholders: dict[str, str] = field(default_factory=dict)


def _sensor(
    key: str,
    value_fn: Callable[[SapnStatus], Any],
    attributes_fn: Callable[[SapnStatus], dict[str, Any] | None],
    translation_key: str | None = None,
    **options: Any,
) -> SapnSensorDescription:
    return SapnSensorDescription(
        key=key,
        translation_key=translation_key or key,
        value_fn=value_fn,
        attributes_fn=attributes_fn,
        **options,
    )


ENERGY: dict[str, Any] = {
    "device_class": SensorDeviceClass.ENERGY,
    "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    "suggested_display_precision": 2,
}
MONEY: dict[str, Any] = {
    "device_class": SensorDeviceClass.MONETARY,
    "native_unit_of_measurement": CURRENCY,
    "suggested_display_precision": 2,
}

METER_SENSORS = (
    _sensor(
        "import_this_cycle", partial(_cycle_metered, key="import_kwh"),
        _cycle_period_attributes, **ENERGY,
    ),
    _sensor(
        "export_this_cycle", partial(_cycle_metered, key="export_kwh"),
        _cycle_period_attributes, **ENERGY,
    ),
    _sensor(
        "latest_complete_day",
        lambda status: (
            date.fromisoformat(status.latest_day["start_date"]) if status.latest_day else None
        ),
        _day_attributes,
        device_class=SensorDeviceClass.DATE,
    ),
    _sensor(
        "import_latest_day", partial(_day_metered, key="import_kwh"), _day_attributes, **ENERGY
    ),
    _sensor(
        "export_latest_day", partial(_day_metered, key="export_kwh"), _day_attributes, **ENERGY
    ),
    _sensor(
        "data_through",
        lambda status: status.data_through,
        lambda status: None,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    _sensor(
        "last_success",
        lambda status: status.last_success,
        _import_attributes,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

BILL_SENSORS = (
    _sensor(
        "bill_this_cycle",
        lambda status: status.cycle["total"] if status.cycle else None,
        _current_attributes,
        **MONEY,
    ),
    _sensor(
        "projected_bill", lambda status: status.projected_total, _projection_attributes, **MONEY
    ),
    _sensor(
        "last_bill",
        lambda status: status.previous_cycle["total"] if status.previous_cycle else None,
        _previous_attributes,
        **MONEY,
    ),
    _sensor(
        "import_cost_this_cycle",
        partial(_cycle_lines, wanted=_of_kind(*IMPORT_KINDS), field_name="total"),
        _cycle_period_attributes,
        **MONEY,
    ),
    _sensor(
        "supply_charge_this_cycle",
        partial(_cycle_lines, wanted=_of_kind("supply"), field_name="total"),
        _cycle_period_attributes,
        **MONEY,
    ),
    _sensor(
        "cost_latest_day",
        lambda status: status.latest_day["total"] if status.latest_day else None,
        _day_attributes,
        **MONEY,
    ),
)


def _rate_sensors(plan: Plan) -> Iterable[SapnSensorDescription]:
    """Sensors for what one plan charges and pays for."""
    for rate in (*plan.usage.rates, *plan.controlled_load.rates):
        yield _sensor(
            f"{rate.key}_import_this_cycle",
            partial(_cycle_lines, wanted=_of_rate(rate.key, *IMPORT_KINDS), field_name="quantity"),
            _cycle_period_attributes,
            "rate_import_this_cycle",
            placeholders={"rate": rate.name},
            **ENERGY,
        )
    if plan.feed_in.rates or plan.export_bonus:
        yield _sensor(
            "export_credit_this_cycle",
            partial(_cycle_lines, wanted=_of_kind(*EXPORT_KINDS), field_name="total", sign=-1),
            _cycle_period_attributes,
            **MONEY,
        )
    if any(rate.price or rate.price_after for rate in plan.feed_in.rates):
        yield _sensor(
            "paid_export_this_cycle",
            partial(
                _cycle_lines,
                wanted=lambda line: line["kind"] == "feed_in" and line["rate"] != 0,
                field_name="quantity",
            ),
            _cycle_period_attributes,
            **ENERGY,
        )
    if any(0 in (rate.price, rate.price_after) for rate in plan.feed_in.rates):
        yield _sensor(
            "unpaid_export_this_cycle",
            partial(
                _cycle_lines,
                wanted=lambda line: line["kind"] == "feed_in" and line["rate"] == 0,
                field_name="quantity",
            ),
            _cycle_period_attributes,
            **ENERGY,
        )
    for bonus in plan.export_bonus:
        yield _sensor(
            f"{bonus.key}_export_this_cycle",
            partial(_cycle_lines, wanted=_of_rate(bonus.key, "export_bonus"), field_name="quantity"),
            _cycle_period_attributes,
            "bonus_export_this_cycle",
            placeholders={"bonus": bonus.name},
            **ENERGY,
        )
    if plan.event_rate:
        yield _sensor(
            "critical_peak_credit_this_cycle",
            partial(_cycle_lines, wanted=_of_kind("event"), field_name="total", sign=-1),
            _critical_peak_attributes,
            **MONEY,
        )
    if plan.discount:
        yield _sensor(
            "discount_this_cycle",
            partial(_cycle_lines, wanted=_of_kind("discount"), field_name="total", sign=-1),
            _cycle_period_attributes,
            **MONEY,
        )


def _credit_sensors(credit: DailyCredit) -> Iterable[SapnSensorDescription]:
    """Sensors for one daily credit: the cycle's total and days, and the latest day."""
    key, names = credit.key, {"placeholders": {"credit": credit.name}}
    yield _sensor(
        f"{key}_credit_this_cycle",
        partial(_cycle_lines, wanted=_of_rate(key, "daily_credit"), field_name="total", sign=-1),
        _cycle_period_attributes,
        "credit_this_cycle",
        **names,
        **MONEY,
    )
    yield _sensor(
        f"{key}_this_cycle",
        lambda status: len(_credit_days(status.cycle, key, "earned")) if status.cycle else None,
        partial(_credit_cycle_attributes, key=key),
        "credit_days_this_cycle",
        **names,
    )
    yield _sensor(
        f"{key}_latest_day",
        partial(_credit_result, key=key),
        partial(_credit_day_attributes, credit=credit),
        "credit_latest_day",
        device_class=SensorDeviceClass.ENUM,
        options=["earned", "missed", "pending"],
        **names,
    )
    yield _sensor(
        f"{key}_import_latest_day",
        partial(_credit_import, key=key),
        partial(_credit_day_attributes, credit=credit),
        "credit_import_latest_day",
        **names,
        **{**ENERGY, "suggested_display_precision": 3},
    )


def sensors_for(plans: Iterable[Plan]) -> list[SapnSensorDescription]:
    """The sensors a meter on these plans needs, oldest plan first.

    A feature that several plans share gets one sensor, named by the newest.
    """
    found = {description.key: description for description in METER_SENSORS}
    for plan in plans:
        found.update({description.key: description for description in BILL_SENSORS})
        found.update({description.key: description for description in _rate_sensors(plan)})
        for credit in plan.daily_credits:
            found.update({description.key: description for description in _credit_sensors(credit)})
    return list(found.values())


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SapnConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors, and drop those for features no plan has any more."""
    coordinator = entry.runtime_data
    entities = [SapnSensor(coordinator, description) for description in sensors_for(coordinator.plans)]
    current = {entity.unique_id for entity in entities}
    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.unique_id not in current:
            registry.async_remove(registered.entity_id)
    async_add_entities(entities)


class SapnSensor(CoordinatorEntity[SapnCoordinator], SensorEntity):
    """A value derived from the stored SAPN interval data."""

    _attr_has_entity_name = True
    # Invoice lines and date lists are for cards, not for history.
    _unrecorded_attributes = frozenset(
        {
            "lines", "earned", "missed", "events",
            "import_by_hour", "export_by_hour", "import_by_half_hour", "export_by_half_hour",
        }
    )
    entity_description: SapnSensorDescription

    def __init__(self, coordinator: SapnCoordinator, description: SapnSensorDescription) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        nmi = coordinator.nmi[:10]
        self._attr_unique_id = f"{nmi}_{description.key}"
        self._attr_translation_placeholders = description.placeholders
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, nmi)},
            name=f"SAPN meter {coordinator.nmi}",
            manufacturer="SA Power Networks",
            model="NEM12 interval data",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://customer.portal.sapowernetworks.com.au/meterdata/",
        )

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.status)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return self.entity_description.attributes_fn(self.coordinator.status)
