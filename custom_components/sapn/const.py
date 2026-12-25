"""Constants for the SA Power Networks meter data integration."""

from __future__ import annotations

from datetime import timedelta, timezone
from typing import Final

DOMAIN: Final = "sapn"

CONF_NMI: Final = "nmi"
CONF_DAYS_BACK: Final = "days_back"
CONF_RUN_TIMES: Final = "run_times"
CONF_CYCLE_START: Final = "cycle_start"
CONF_CYCLE_LENGTH: Final = "cycle_length"
CONF_CYCLE_UNIT: Final = "cycle_unit"
CONF_CONTROLLED_LOAD: Final = "controlled_load_register"

# A meter's electricity plans are config subentries of this type.
SUBENTRY_PLAN: Final = "plan"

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

CYCLE_DAYS: Final = "days"
CYCLE_MONTHS: Final = "months"
DEFAULT_CYCLE_LENGTH: Final = 1
DEFAULT_CYCLE_UNIT: Final = CYCLE_MONTHS

STORE_VERSION: Final = 1
STORE_RETENTION_DAYS: Final = 400

# NEM12 names a meter's registers with a letter and a number: E for energy from the
# grid, B for energy sent to it. E1 is general use, and by convention E2 is the
# controlled load, such as off-peak hot water, where a home has one.
DEFAULT_CONTROLLED_LOAD: Final = "E2"

GST_DIVISOR: Final = 1.1
CURRENCY: Final = "AUD"
