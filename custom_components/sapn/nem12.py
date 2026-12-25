"""Minimal NEM12 (AEMO meter data file format) interval parser.

Only the records needed for energy interval data are read: 100 (header),
200 (channel), 300 (interval values), 400 (interval quality) and 900 (end).
Reactive channels such as kVArh are skipped. A later 300 record for the same
date replaces an earlier one.

Null data (quality "N") means the meter supplied nothing for those intervals,
even though the file still carries a value, usually 0. A 300 record flagged N,
or a 400 record flagged N under a 300 record of variable quality (V), leaves
its intervals out, so a day with null intervals reads as incomplete rather than
as a day of zero use. Actual, estimated and substituted reads are all kept.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

UOM_TO_KWH = {"KWH": 1.0, "WH": 0.001, "MWH": 1000.0}


class Nem12Error(ValueError):
    """Raised when text is not usable NEM12 interval data."""


@dataclass
class Channel:
    """One NMI suffix (for example E1 or B1) from a NEM12 file."""

    nmi: str
    suffix: str
    interval_minutes: int
    values: dict[datetime, float] = field(default_factory=dict)


def parse_nem12(text: str) -> list[Channel]:
    """Parse NEM12 text into energy channels keyed by naive interval start.

    A file without a 100 header is read as NEM12, as nemreader does when not
    strict (the mode sapnmeterdata used). SAPN's portal download fails a strict
    header check.
    """
    channels: dict[tuple[str, str, int], Channel] = {}
    current: tuple[Channel, float] | None = None
    # The channel, date and interval count the next 400 records refer to.
    last_day: tuple[Channel, datetime, int] | None = None
    saw_header = saw_channel = False
    first_record: str | None = None
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        record = row[0].replace("\ufeff", "").strip()
        if not record:
            continue
        if first_record is None:
            first_record = record
        if record == "100":
            saw_header = True
            if len(row) > 1 and row[1].strip().upper() != "NEM12":
                raise Nem12Error(f"Not NEM12 data (header says {row[1].strip()})")
        elif record == "200":
            if len(row) < 9:
                raise Nem12Error("Malformed 200 record")
            saw_channel = True
            last_day = None
            factor = UOM_TO_KWH.get(row[7].strip().upper())
            try:
                interval = int(row[8])
            except ValueError as err:
                raise Nem12Error(f"Bad interval length {row[8]!r}") from err
            if factor is None or interval <= 0 or 1440 % interval:
                current = None
                continue
            key = (row[1].strip(), row[4].strip().upper(), interval)
            channel = channels.setdefault(key, Channel(key[0], key[1], interval))
            current = (channel, factor)
        elif record == "300":
            last_day = None
            if current is None:
                continue
            channel, factor = current
            count = 1440 // channel.interval_minutes
            try:
                day = datetime.strptime(row[1].strip(), "%Y%m%d")
            except (IndexError, ValueError) as err:
                raise Nem12Error(f"Bad 300 record date in {row[:2]}") from err
            values = row[2 : 2 + count]
            if len(values) < count:
                raise Nem12Error(f"300 record for {row[1]} has {len(values)} of {count} values")
            # The CSV from the portal's Energy Dashboard ("Download Data") puts one
            # extra number between the readings and the quality flag, so take the
            # first field after them that isn't a number.
            quality = next(
                (field.strip().upper() for field in row[2 + count : 4 + count]
                 if field.strip()[:1].isalpha()),
                "",
            )
            if quality.startswith("N"):
                _drop(channel, day, 0, count)
                continue
            step = timedelta(minutes=channel.interval_minutes)
            for index, raw in enumerate(values):
                raw = raw.strip()
                if raw:
                    channel.values[day + index * step] = float(raw) * factor
            last_day = (channel, day, count)
        elif record == "400":
            if last_day is None:
                continue
            channel, day, count = last_day
            try:
                first, last = int(row[1]), int(row[2])
            except (IndexError, ValueError) as err:
                raise Nem12Error(f"Malformed 400 record {row[:4]}") from err
            quality = row[3].strip().upper() if len(row) > 3 else ""
            if quality.startswith("N"):
                # StartInterval and EndInterval are 1-based and inclusive.
                _drop(channel, day, max(first, 1) - 1, min(last, count))
        elif record == "900":
            break
    if not saw_header and not saw_channel:
        if first_record is None:
            raise Nem12Error("The NEM12 data is empty")
        raise Nem12Error(
            f"Not NEM12 data: no 100 or 200 record (first field {first_record[:20]!r})"
        )
    return list(channels.values())


def _drop(channel: Channel, day: datetime, first: int, stop: int) -> None:
    """Forget intervals [first, stop) of one day: the meter supplied no data."""
    step = timedelta(minutes=channel.interval_minutes)
    for index in range(first, stop):
        channel.values.pop(day + index * step, None)


def nmis_match(wanted: str, found: str) -> bool:
    """Match an NMI with or without its trailing checksum digit."""
    wanted, found = wanted.strip(), found.strip()
    if not wanted or wanted == found:
        return True
    shorter, longer = sorted((wanted, found), key=len)
    return len(longer) == len(shorter) + 1 and longer.startswith(shorter)


def nem12_days(
    channels: list[Channel], nmi: str, controlled_load: str = ""
) -> dict[date, dict]:
    """Group one meter's energy by NEM12 date.

    Returns {date: {"step": minutes, "imp": [...], "exp": [...]}} with None for
    intervals the file did not supply. "imp" adds up the E registers (energy from
    the grid) and "exp" the B registers (energy sent to it). The E register named
    by `controlled_load` is billed at its own rate, so it goes in "cl" instead,
    which only days that have it carry. Where registers differ in interval length,
    the longer intervals are spread evenly over the shortest.
    """
    selected = [c for c in channels if nmis_match(nmi, c.nmi) and c.suffix[:1] in ("E", "B")]
    if not selected:
        found = sorted({f"{c.nmi}/{c.suffix}" for c in channels})
        raise Nem12Error(f"No energy data for NMI {nmi}. File has {found}.")
    days: dict[date, dict] = {}
    for channel in sorted(selected, key=lambda channel: channel.interval_minutes):
        kind = "exp" if channel.suffix.startswith("B") else "imp"
        if channel.suffix == controlled_load.strip().upper():
            kind = "cl"
        for start, value in channel.values.items():
            # The shortest intervals come first, so they set each date's step.
            step = days.setdefault(start.date(), {"step": channel.interval_minutes})["step"]
            entry, count = days[start.date()], 1440 // step
            parts, rest = divmod(channel.interval_minutes, step)
            if rest:
                raise Nem12Error(f"Mixed interval lengths on {start.date()}")
            for register in ("imp", "exp", kind):
                entry.setdefault(register, [None] * count)
            first = (start.hour * 60 + start.minute) // step
            for slot in range(first, first + parts):
                entry[kind][slot] = (entry[kind][slot] or 0.0) + value / parts
    return days
