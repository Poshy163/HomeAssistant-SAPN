# SA Power Networks Meter Data for Home Assistant

Imports your smart meter's interval data from SA Power Networks' [Your Meter Data](https://www.sapowernetworks.com.au/your-power/manage-your-power-use/your-meter-data/) portal into Home Assistant's long-term statistics, and prices it with your own electricity plan. It works with any retailer: prices, times, daily amounts and credits are all settings. Retailers bill from the same interval data, so you can check a bill line by line.

No extra Python packages: the portal client and NEM12 parser use the standard library plus `requests`, which Home Assistant already ships.

## Install

**HACS:** HACS → ⋮ → Custom repositories → add this repository as an Integration → download **SA Power Networks Meter Data** → restart Home Assistant.

**By hand:** copy `custom_components/sapn` into `/config/custom_components/` (the Samba `config` share works) and restart.

Then go to Settings → Devices & services → Add integration → **SA Power Networks Meter Data**. It asks for:

1. Your SAPN portal login. With one meter on the account it picks the NMI for you.
2. Your billing cycle: the first day of any bill, and how long each bill covers.
3. Your electricity plan. If this form does not open by itself (it needs a recent Home Assistant), choose **Add electricity plan** on the integration's page.

Two minutes later it downloads the last week. For more history, see [First run](#first-run).

## Your electricity plan

Start from **One price all day**, **Prices by time of day** (SA Power Networks' standard hours, ready for your prices), a ready-made GloBird plan, or a copy of a plan you already set up. You can change everything in the form, and later with the cog beside the plan. Without a plan you still get your usage in kWh.

Enter prices in dollars including GST. Times are clock times such as `6am-10am, 4pm-11pm` or `22:00-07:00`, and follow daylight saving.

| Setting | What to enter |
|---|---|
| First day on this plan | Nothing for your first plan, so it covers all your data. |
| Daily supply charge | Dollars a day. |
| Usage prices | A row for each price, with its times and days. Together they must cover the whole week, and one row without times covers whatever is left. A row can change price after a daily amount, for example free for the first 30 kWh a day and $0.22 after that. |
| Solar feed-in prices | The same, for what you are paid for export. Times you leave out are unpaid. |
| Controlled load prices | For a circuit metered on its own, such as off-peak hot water. Without one, it is billed at your usage prices. |
| Export bonuses | Paid on top of the feed-in price at certain times, up to a daily amount if there is one. |
| Daily credits | A fixed credit for each day you use less than a limit from the grid at certain times, such as GloBird's ZeroHero. |
| Critical peak export price | See [Critical peak events](#critical-peak-events). |
| Discount | A percentage off supply and usage. |

**When your prices change,** or you move to another plan, add a new plan with its first day and leave the old one in place. Starting from a copy saves typing. Earlier days keep their old prices, a bill that spans the change lists both plans' lines, and you can add the plan before it starts. Plans go by date, so prices that change with the season need one plan for each season.

**When you correct a plan,** the days it covers are priced again from stored data, up to 400 days back. Nothing is downloaded.

**Names matter.** A price's name also names its sensor and its statistic: a usage price called Solar sponge makes `import_solar_sponge`. If you rename a price, a new statistic takes over and the old one stops counting. You can delete the old one in Developer tools → Statistics.

Three things a plan cannot describe yet:

- demand charges
- prices that follow the wholesale market, such as Amber's
- an amount at one price that is counted over the whole bill. Daily amounts here start again each day.

### GloBird

The ready-made ZEROHERO and FOUR4FREE plans have the prices for South Australia as of December 2026. Check them against your own plan documents. GloBird bills every 28 days.

ZeroHero asks for under 0.03 kWh an hour averaged across 6pm to 9pm, so its limit is 0.09 kWh for the whole window. One busy hour does not lose the day on its own.

FOUR4FREE leaves out the conditional discount for paying on time by direct debit. If you get it, enter 3 under **Discount**.

## First run

Backfill, then check the result against a bill you already have. In Developer tools → Actions, switch to YAML mode:

```yaml
action: sapn.fetch
data:
  start_date: "2026-08-03"
```

Then rebuild that bill, with the dates printed on it:

```yaml
action: sapn.bill_report
data:
  start_date: "2026-08-31"
  end_date: "2026-09-27"
```

## What it creates

Statistics are named `sapn:<first ten digits of the NMI>_<name>`. Find them in Developer tools → Statistics or chart them with a Statistics Graph card.

| Name | Unit | Holds |
|---|---|---|
| `grid_import`, `grid_export` | kWh | Everything the meter counted. |
| `import_<price>` | kWh | Import at each usage and controlled load price. |
| `export_<price>` | kWh | Export at each feed-in price, and export that earned each bonus. |
| `export_critical_peak` | kWh | Export during critical peak events, if a plan pays for them. |
| `import_cost`, `export_credit`, `supply_charge` | AUD | The main parts of the bill. |
| `<credit>_credit`, `critical_peak_credit`, `discount` | AUD | If a plan has them. |
| `bill_total` | AUD | Charges less credits. Its change over a billing period is the bill. |

For the Energy dashboard, use `grid_import` with `import_cost` for consumption, and `grid_export` with `export_credit` for return to grid.

Each meter also gets these sensors. The ones in *italics* take their names from your plan.

| Sensor | Shows |
|---|---|
| Bill this cycle | The bill so far, counting only days SAPN has fully published. Attributes carry every line and the GST. |
| Projected bill | The whole cycle's bill if the days to come cost what the days so far did. If the plan changes during the cycle, the days to come are costed on the plan they fall under, and the `plan_change` attribute gives the date. |
| Last bill | The previous full cycle, with the same attributes. Compare it with your retailer's bill. |
| Grid import, Grid export this cycle | The cycle's metered totals. |
| *Peak* import this cycle | One for each usage and controlled load price. |
| Paid export, Unpaid export this cycle | Export at a feed-in price, and export at none. |
| *Super* export this cycle | Export that earned each bonus. Paid export includes it too. |
| Import cost, Export credit, Supply charge, Discount this cycle | Parts of the bill. Credits and discounts are positive amounts to take off the charges. |
| *ZeroHero* credit, *ZeroHero* days this cycle | What each daily credit came to, and how many days earned it, with the earned and missed dates as attributes. |
| Critical peak credit this cycle | What export during recorded events earned. Attributes list the events. |
| Latest complete day | The newest finished day with every interval in. |
| Grid import, Grid export, Cost latest day | That day's metered totals, and its net cost including supply and credits. |
| *ZeroHero* latest day, *ZeroHero* grid draw latest day | Earned, missed or pending, and the import that decided it. Attributes show it by hour and half hour. |
| Data up to, Last successful import | Diagnostics. The second carries the last error, if any. |

The sensors for a billing cycle stay unknown until **Billing cycle start** is set, during setup or later under **Configure**. The latest-day sensors work without it, and keep the last complete day while newer data is still arriving.

The sensors are snapshots of published meter data, not live readings. They update after an import and at start-up. Daily costs are rounded separately, so adding them up can differ by a few cents from the bill. For charts of history, use the statistics.

## Actions

| Action | Does |
|---|---|
| `sapn.fetch` | Downloads and imports from `start_date`, or re-imports the last few days. `download: false` rebuilds from stored data. |
| `sapn.import_file` | Imports a NEM12 CSV you downloaded yourself. Put it under `/media` (the Samba `media` share). |
| `sapn.bill_report` | Returns the bill for any period, rebuilt from stored data: its lines, total and GST, and which days earned each daily credit, with their import and export by hour and half hour. |
| `sapn.add_critical_peak` | Records a critical peak event from `start` to `end` (local time) and rebuilds the statistics from that day. The same start replaces an event. |
| `sapn.remove_critical_peak` | Deletes the event that starts at `start` and rebuilds from that day. |

With more than one meter, add `config_entry_id` to say which.

### Critical peak events

Some plans pay extra for export during events the retailer announces. GloBird's pay $1/kWh, for example. SAPN's data cannot show when they were, so give the plan a **Critical peak export price** and add each event, before or after it happens. Export in intervals that start during the event earns that price on top of the normal feed-in.

```yaml
action: sapn.add_critical_peak
data:
  start: "2026-12-10 17:00:00"
  end: "2026-12-10 20:00:00"
```

## Schedule and settings

It runs two minutes after start-up and at 10:15 and 22:15, re-importing the last 7 days each time so SAPN's corrections replace estimated reads. SAPN publishes yesterday at no fixed time, often well into the day. When a run finds yesterday still missing, it tries again every hour, up to 12 times, except between 1am and 8am. The next timed run replaces any retry still waiting, and a rejected password stops the retries.

**Configure** changes the times, the re-import window, the billing cycle and the controlled load register. Bills can cover a number of months or of days.

It keeps 400 days of interval data in `.storage`, so reports and rebuilds need no download.

If SAPN rejects the stored password, Home Assistant raises a repair asking you to sign in again. Home Assistant keeps the password in the config entry, as it does for every integration that signs in to a cloud account, so give SAPN a password you use nowhere else.

## How it counts

- **Time zones need no setting.** AEMO's file format puts NEM12 times on NEM time (UTC+10) all year, in every state. The integration converts them to Home Assistant's own time zone, so your plan's times follow the clock on the wall.
- **Bills are made of whole NEM12 dates**, midnight to midnight in NEM time: 23:30 to 23:30 in Adelaide, or 00:30 to 00:30 during daylight saving. This was checked against GloBird's invoices. Home Assistant's hourly statistics line up with the same dates.
- **Every E register counts as import and every B register as export**, so meters with several add up. The controlled load register is kept apart so that it can have its own price. It is usually E2. If yours differs, change it under **Configure**.
- **Gaps stay gaps.** Intervals the meter flags as null data (NEM12 quality `N`) are left out, not read as zero use, so that day counts as incomplete until SAPN fills them in.

## Dashboard

`examples/electricity-bill-dashboard.yaml` is a ready-made dashboard: the bill so far laid out like an invoice, the last bill, the latest day, and daily charts of cost, import and export.

1. Replace `20012345678` with your NMI and `2001234567` with its first ten digits.
2. In the **Import by price** chart, list your own usage prices. The file has the names that **Prices by time of day** gives.
3. Settings → Dashboards → Add dashboard → New dashboard from scratch, and open it.
4. ⋮ → Edit dashboard → ⋮ → Raw configuration editor, paste the file, save.

## Development

```bash
pip install pytest-homeassistant-custom-component
pytest
```

`plans.py` reads a plan's settings and `tariff.py` prices with them. Neither knows any retailer. To offer another ready-made plan, add it to `presets.py`, with its label under `start_from` in `strings.json` and `translations/en.json`.

The portal client is adapted from [sapnmeterdata](https://github.com/bfulham/sapnmeterdata) by Brady Fulham (MIT), with its licence kept in `portal.py`. SAPN can change its portal without notice; if sign-in starts failing, check that project for fixes.
