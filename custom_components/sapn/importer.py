"""Write SAPN interval data into Home Assistant long-term statistics."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant

from .const import CURRENCY, DOMAIN
from .plans import Plan
from .tariff import energy_statistics, money_statistics


def statistic_id(nmi: str, key: str) -> str:
    """Statistic id for one NMI, for example sapn:2001234567_grid_import."""
    return f"{DOMAIN}:{nmi[:10].lower()}_{key}"


def statistics_for(nmi: str, plans: Sequence[Plan]) -> dict[str, StatisticMetaData]:
    """Every statistic these plans need: key to metadata."""

    def metadata(key: str, name: str, unit: str, unit_class: str | None) -> StatisticMetaData:
        return StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=f"SAPN {nmi[:10]} {name}",
            source=DOMAIN,
            statistic_id=statistic_id(nmi, key),
            unit_class=unit_class,
            unit_of_measurement=unit,
        )

    return {
        **{key: metadata(key, name, "kWh", "energy") for key, name in energy_statistics(plans).items()},
        **{key: metadata(key, name, CURRENCY, None) for key, name in money_statistics(plans).items()},
    }


async def async_last_day(hass: HomeAssistant, nmi: str, local_tz: tzinfo) -> date | None:
    """Local date of the newest SAPN hour already in the recorder."""
    sid = statistic_id(nmi, "grid_import")
    result = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, sid, False, {"sum"}
    )
    rows = result.get(sid)
    if not rows:
        return None
    return datetime.fromtimestamp(rows[0]["start"], tz=UTC).astimezone(local_tz).date()


async def async_base_sums(
    hass: HomeAssistant, nmi: str, keys: Iterable[str], before: datetime
) -> dict[str, float]:
    """Running total of each statistic just before `before`, 0 if it has none.

    Reads hourly rows: for day, week and month periods the recorder stretches
    end_time to the end of that calendar period, which would pull in later sums.
    """
    wanted = {statistic_id(nmi, key): key for key in keys}
    found: dict[str, float] = {}
    for lookback in (timedelta(days=2), timedelta(days=3650)):
        missing = set(wanted) - set(found)
        if not missing:
            break
        result = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            before - lookback,
            before,
            missing,
            "hour",
            None,
            {"sum"},
        )
        for sid in missing:
            rows = [r for r in result.get(sid, []) if r.get("sum") is not None]
            if rows:
                found[sid] = float(rows[-1]["sum"])
    return {key: found.get(sid, 0.0) for sid, key in wanted.items()}


async def async_import(
    hass: HomeAssistant,
    nmi: str,
    plans: Sequence[Plan],
    increments: dict[datetime, dict[str, float]],
    first_hour: datetime,
) -> tuple[datetime, datetime, int] | None:
    """Import hourly rows from `first_hour` on, continuing each running total."""
    hours = sorted(hour for hour in increments if hour >= first_hour)
    if not hours:
        return None
    statistics = statistics_for(nmi, plans)
    bases = await async_base_sums(hass, nmi, statistics, hours[0])
    for key, metadata in statistics.items():
        running = bases[key]
        rows: list[StatisticData] = []
        for hour in hours:
            running += increments[hour].get(key, 0.0)
            rows.append(StatisticData(start=hour, state=round(running, 6), sum=round(running, 6)))
        async_add_external_statistics(hass, metadata, rows)
    await get_instance(hass).async_block_till_done()
    return hours[0], hours[-1], len(hours)
