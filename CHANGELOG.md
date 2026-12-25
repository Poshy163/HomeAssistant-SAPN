# Changelog

## 0.7.0

Works with any retailer. Until now the code held two GloBird plans, and every meter was priced on them.

- Electricity plans are settings. **Add electricity plan** on the integration's page takes a daily charge, usage prices by time and day, solar feed-in prices, daily amounts after which a price changes, controlled load prices, export bonuses, daily credits, a critical peak export price and a discount. Start from one price all day, SA Power Networks' standard time-of-use hours, a ready-made GloBird ZEROHERO or FOUR4FREE plan, or a copy of a plan you already have.
- A meter can have any number of plans, each from its first day on. This replaces **First day on FOUR4FREE**.
- Adding, changing or removing a plan prices the days it touches again from stored data, without a download.
- Sensors and statistics follow your plans and take their names from them. Without a plan you get your usage in kWh.
- Billing cycles can be a number of months as well as days, and setup asks for yours.
- Homes without solar get their latest-day sensors too. Meters with several import or export registers add up, and the controlled load register (E2 unless you change it) can have its own price.
- The example dashboard works for any plan, without sensors from the author's own system.

**Upgrading:** your meter keeps its sensors, entity IDs, statistics and figures. It gets GloBird's ZEROHERO plan as a setting, and FOUR4FREE from the date you had set. If you are with another retailer, change the plan to yours and the stored days are priced again.

**Breaking changes:**

- In `sapn.bill_report`, `zerohero` is now `daily_credits`, with an entry for each credit: `daily_credits.zerohero`. Its `nights` are now `days`. Each bill line also has a `kind` and a `key`.
- "Bill this cycle" and "Last bill" no longer have the `zerohero_earned` and `zerohero_missed` attributes. "ZeroHero days this cycle" has the same dates as `earned` and `missed`.
- To go back to 0.6.0 after upgrading, remove the meter and add it again. The statistics stay.

## 0.6.0

- FOUR4FREE plan. Set **First day on FOUR4FREE** under **Configure** and every NEM12 date from then on is priced on it: import is free from 11am to 3pm for the first 30 kWh a day and $0.22/kWh after that, peak is $0.638, shoulder $0.363 and supply $1.98 a day. Export from 4pm to 11pm earns $0.08/kWh for the first 30 kWh a day and $0.05 after that. Earlier dates stay on ZEROHERO, and nothing changes while the date is empty.
- A billing period that spans the change lists both plans' lines. Each line in `bill_report` and in the bill sensors' attributes now names its `plan`, and the projected bill costs the days to come on the plan they fall under, with the date in its `plan_change` attribute.
- FOUR4FREE has no ZeroHero credit or super export top-up. Those statistics stop rising, and the two ZeroHero latest-day sensors read unknown for days on it.

## 0.5.2

- Catch-up retries skip the small hours. A retry that would fall between 1am and 8am waits until 8am. When SAPN was two days behind on 3 and 4 December 2026, the retries after the 22:15 run signed in every hour from 23:15 to 09:37 and never found a new day. Across November and December SAPN delivered days between about 10:00 and just after midnight, so the retries before 1am stay.

## 0.5.1

- Removed the Energy Dashboard fallback added in 0.5.0, and the `filled_from_dashboard` attribute. Tested against the portal, the dashboard serves each day no earlier than the detailed report: both carry the same load timestamps, and on 25 Nov 2026 the fallback ran every hour from 10:15 to 14:49 without finding the day the detailed report delivered at 15:49. It only added a second sign-in on late mornings. The hourly catch-up retries remain how late days arrive.
- Kept from 0.5.0: the cache never replaces a complete day with an incomplete or coarser read, completeness is judged per day, and the parser reads the Energy Dashboard's CSV layout (useful when importing its "Download Data" file by hand).

## 0.5.0

- Yesterday from the Energy Dashboard. The portal's Energy Dashboard (`getMeterData`) has each day, half-hourly, from about 02:25 the next morning, while the detailed report the integration downloads lagged it by 9 to 20 hours in November 2026. When a run's download still lacks yesterday, the integration now reads the last three days from the dashboard to fill the gap. Dashboard days only fill missing or incomplete days; the 5-minute detailed report replaces them when it arrives, and a dashboard failure never fails the run. "Last successful import" lists the dates it filled under `filled_from_dashboard`.
- The parser reads the dashboard's layout, which puts one extra number between the 48 readings and the quality flag.
- Completeness is judged per day, so a half-hourly day counts as complete next to 5-minute days in the billing cycle, the bill report and ZeroHero.
- A complete cached day is never replaced by an incomplete read, and a complete 5-minute day never by a half-hourly one.

## 0.4.0

- Critical peak events. GloBird pays $1/kWh for export during a critical peak event it announces, on top of the normal feed-in, and bills it as "Critical Peak - Export ($1/kWh)". Record an event with `sapn.add_critical_peak` (local start and end) and remove one with `sapn.remove_critical_peak`. The bill report, the cycle sensors and a new "Critical peak credit this cycle" sensor include it, and two new statistics (`export_critical_peak`, `critical_peak_credit`) feed the bill total. Adding or removing an event rebuilds the statistics from that day. The November 2026 invoice's 0.21 kWh critical peak export is what this reproduces.

## 0.3.1

- When a timed run finds yesterday still unpublished, try again every hour (up to 12 times) instead of waiting for the next run. In November 2026 SAPN missed the 10:15 run on four days out of ten, so yesterday's data and latest-day sensors sat 12 hours behind. The next timed run replaces a waiting retry, and a rejected password stops them.
- NEM12 null data (quality `N` on a 300 record, or on a 400 record under a variable-quality day) is left out instead of being read as zero use, so a day with gaps counts as incomplete. Estimated and substituted reads are kept as before.

## 0.3.0

- Add 12 billing-cycle sensors for metered import and export, tariff bands, paid and unpaid export, super export, charges and credits.
- Add six latest-day sensors for the complete NEM12 date, import, export, net cost, ZeroHero result and evening grid draw.
- Latest-day summaries require every interval on both channels, skip unfinished dates, work without a billing-cycle setting, and load from the cache after a restart.
- Show the daily period and local ZeroHero evidence as attributes. Existing statistics and sensor identities are preserved.

## 0.2.3

- Quantities, money and GST round half up, as GloBird's invoices do. September 2026's super export (1.835 kWh) now reads 1.84 like the invoice instead of 1.83. The dollars were already right.

## 0.2.2

- ZeroHero is judged on the whole 6pm to 9pm window: under 0.09 kWh (0.03 kWh an hour averaged), not under 0.03 kWh in every hour. The per-hour test credited 14 of the 19 nights on GloBird's September 2026 invoice; GloBird credited nights with up to 0.045 kWh in one hour.
- `bill_report` returns every night's import and export by hour and by half hour under `zerohero.nights`, and each missed night's window total.

## 0.2.1

- A credit that rounds to nothing totals $0.00, not -$0.00, so cards stop showing "$-0.00".

## 0.2.0

- Billing cycle options: cycle start date and length.
- New sensors: Bill this cycle, Projected bill, Last bill, ZeroHero days this cycle. Invoice lines ride along as attributes and stay out of the recorder's history.
- Example dashboard in `examples/`.

## 0.1.3

- `bill_report` bills whole NEM12 dates, midnight to midnight in NEM time, as GloBird does.

## 0.1.2

- NEM12 timestamps are read as NEM time (UTC+10), as AEMO's file format requires. The timestamp basis option is gone.

## 0.1.1

- Reads NEM12 files that have no 100 header record or start with a byte-order mark, as SAPN's portal sends them.
- Brand icon.

## 0.1.0

- First release: SAPN login, NEM12 cache, hourly statistics, `fetch`, `import_file` and `bill_report` actions.
