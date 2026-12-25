"""Ready-made plans to start from. Everything in them can be changed in the form.

These are only offered when someone adds a plan, and nothing else reads them,
except that upgrading from 0.6.0 or earlier turns that version's built-in plans
into settings. So when a retailer changes its prices, add a new entry here and
leave the old one alone.

Prices include GST. A rate without one has to be filled in before saving.
"""

from __future__ import annotations

from typing import Any, Final

PRESETS: Final[dict[str, dict[str, Any]]] = {
    # SA Power Networks' standard residential time-of-use windows in 2026-27, which
    # many retailers follow, each with their own prices.
    "time_of_use": {
        "name": "Time of use",
        "usage": [
            {"name": "Peak", "times": "6am-10am, 4pm-12am"},
            {"name": "Off-peak", "times": "12am-6am"},
            {"name": "Solar sponge", "times": "10am-4pm"},
        ],
        "feed_in": [{"name": "Solar", "bill_name": "Solar feed-in"}],
    },
    "globird_zerohero": {
        "name": "ZEROHERO",
        "daily_charge": 2.035,
        "usage": [
            {"name": "Peak", "rate": 0.572, "times": "4pm-11pm", "bill_name": "Peak Usage"},
            {"name": "Offpeak", "rate": 0.0, "times": "11am-2pm", "bill_name": "Offpeak Usage"},
            {"name": "Shoulder", "rate": 0.495, "bill_name": "Shoulder Usage"},
        ],
        "feed_in": [
            {
                "name": "4pm-11pm",
                "rate": 0.02,
                "times": "4pm-11pm",
                "bill_name": "Solar/Generation Feed in (4pm-11pm)",
            },
            {
                "name": "11pm-4pm",
                "rate": 0.0,
                "bill_name": "Solar/Generation Feed in (11pm-4pm)",
            },
        ],
        "export_bonus": [
            {
                "name": "Super",
                "rate": 0.08,
                "times": "6pm-9pm",
                "daily_kwh": 15,
                "bill_name": "Super Export top up",
            }
        ],
        # GloBird asks for under 0.03 kWh an hour averaged over the three hours, so
        # one busy hour does not cost the night: it credited 18 Sep 2026 with 0.045
        # kWh in its worst hour and missed 14 Sep with 0.041.
        "daily_credits": [
            {"name": "ZeroHero", "amount": 1.0, "times": "6pm-9pm", "limit_kwh": 0.09}
        ],
        "event_rate": 1.0,
    },
    # Leaves out the discount for paying on time by direct debit.
    "globird_four4free": {
        "name": "FOUR4FREE",
        "daily_charge": 1.98,
        "usage": [
            {"name": "Peak", "rate": 0.638, "times": "4pm-11pm", "bill_name": "Peak Usage"},
            {
                "name": "Offpeak",
                "rate": 0.0,
                "times": "11am-3pm",
                "daily_kwh": 30,
                "rate_after": 0.22,
                "bill_name": "Off-peak Usage",
            },
            {"name": "Shoulder", "rate": 0.363, "bill_name": "Shoulder Usage"},
        ],
        "feed_in": [
            {
                "name": "4pm-11pm",
                "rate": 0.08,
                "times": "4pm-11pm",
                "daily_kwh": 30,
                "rate_after": 0.05,
                "bill_name": "Solar/Generation Feed in (4pm-11pm)",
            },
            {
                "name": "11pm-4pm",
                "rate": 0.0,
                "bill_name": "Solar/Generation Feed in (11pm-4pm)",
            },
        ],
        "event_rate": 1.0,
    },
}
