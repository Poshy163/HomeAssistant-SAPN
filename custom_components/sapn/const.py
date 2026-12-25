"""Constants for the SA Power Networks meter data integration."""

from __future__ import annotations

from datetime import timedelta, timezone
from typing import Final

DOMAIN: Final = "sapn"

CONF_NMI: Final = "nmi"
CONF_DAYS_BACK: Final = "days_back"
CONF_RUN_TIMES: Final = "run_times"
CONF_CYCLE_START: Final = "cycle_start"
CONF_CYCLE_DAYS: Final = "cycle_days"
CONF_FOUR4FREE_START: Final = "four4free_start"

# AEMO's meter data file format puts NEM12 interval times on NEM time (AEST,
# UTC+10) all year, with no daylight saving, in every NEM state including SA.
# Local tariff windows come from Home Assistant's time zone instead.
NEM_TIME: Final = timezone(timedelta(hours=10), "AEST")

DEFAULT_DAYS_BACK: Final = 7
DEFAULT_RUN_TIMES: Final = "10:15,22:15"
STARTUP_DELAY_SECONDS: Final = 120
# SAPN publishes yesterday at no fixed time: in November 2026 it missed the 10:15
# run on four days out of ten and waited for 22:15. A timed run that still lacks
# yesterday tries again every hour, up to 12 times (the gap between the default
# runs). The next timed run replaces any retry still waiting.
CATCH_UP_DELAY_SECONDS: Final = 3600
CATCH_UP_RETRIES: Final = 12
# Local hours, start inclusive, end exclusive, when no retry runs. In November and
# December 2026 SAPN delivered days between about 10:00 and just after midnight,
# never in the small hours, so a retry due in this window waits for its end.
CATCH_UP_QUIET_HOURS: Final = (1, 8)
DEFAULT_CYCLE_DAYS: Final = 28

STORE_VERSION: Final = 1
STORE_RETENTION_DAYS: Final = 400

IMPORT_SUFFIX: Final = "E1"
EXPORT_SUFFIX: Final = "B1"

ZEROHERO: Final = "ZEROHERO"
FOUR4FREE: Final = "FOUR4FREE"

# GloBird ZEROHERO (SA). Rates include GST. Windows are local clock hours,
# start inclusive, end exclusive. Edit these when GloBird changes the plan.
SUPPLY_PER_DAY: Final = 2.035
IMPORT_BANDS: Final = {"offpeak": (11, 14, 0.000), "peak": (16, 23, 0.572)}
SHOULDER_RATE: Final = 0.495
FIT_WINDOW: Final = (16, 23)
FIT_RATE: Final = 0.02
SUPER_WINDOW: Final = (18, 21)
SUPER_TOPUP: Final = 0.08
SUPER_DAILY_CAP_KWH: Final = 15.0
ZEROHERO_WINDOW: Final = (18, 21)
# Averaged over the window: a night earns under 0.03 kWh/hour x 3 hours = 0.09 kWh.
ZEROHERO_MAX_KWH_PER_HOUR: Final = 0.03
ZEROHERO_CREDIT: Final = 1.00

# GloBird FOUR4FREE (SA), used for NEM12 dates from the four4free_start option on.
# Rates include GST and leave out the conditional discount. Free import and the first
# feed-in rate stop at a daily amount; the balance has its own rate. The feed-in window
# is ZEROHERO's. There is no super export top-up and no ZeroHero credit.
FOUR4FREE_SUPPLY_PER_DAY: Final = 1.98
FOUR4FREE_IMPORT_BANDS: Final = {"offpeak": (11, 15, 0.000), "peak": (16, 23, 0.638)}
FOUR4FREE_SHOULDER_RATE: Final = 0.363
FOUR4FREE_OFFPEAK_DAILY_KWH: Final = 30.0
FOUR4FREE_OFFPEAK_BALANCE_RATE: Final = 0.22
FOUR4FREE_FIT_RATE: Final = 0.08
FOUR4FREE_FIT_DAILY_KWH: Final = 30.0
FOUR4FREE_FIT_BALANCE_RATE: Final = 0.05

# Critical peak events: GloBird pays this per kWh exported during an event it
# announces, on top of the normal feed-in lines ("Critical Peak - Export ($1/kWh)").
# Events have no fixed times, so they are entered with sapn.add_critical_peak.
CRITICAL_PEAK_EXPORT_RATE: Final = 1.00
GST_DIVISOR: Final = 1.1

CURRENCY: Final = "AUD"
ENERGY_STATS: Final = {
    "grid_import": "grid import",
    "grid_export": "grid export",
    "import_peak": "import peak",
    "import_offpeak": "import offpeak",
    "import_shoulder": "import shoulder",
    "export_4pm_11pm": "feed-in 4pm-11pm",
    "export_11pm_4pm": "feed-in 11pm-4pm",
    "export_super": "super export top-up",
    "export_critical_peak": "critical peak export",
}
MONEY_STATS: Final = {
    "import_cost": "import cost",
    "export_credit": "export credit",
    "supply_charge": "supply charge",
    "zerohero_credit": "ZeroHero credit",
    "critical_peak_credit": "critical peak credit",
    "bill_total": "bill total",
}
ALL_STATS: Final = (*ENERGY_STATS, *MONEY_STATS)
