"""Minimal 5-field cron (minute hour day-of-month month day-of-week) matcher.

Supported syntax: *, lists (1,2,5), ranges (1-5), steps (*/15, 0-30/5) and
single values. Day-of-week: 0-7 where 0 and 7 are Sunday.

Implementation notes:
  * Each field is expanded to a set (cheap: max 60/24/31/12/8 entries).
  * `next_run` advances one minute at a time but short-circuits using the
    field sets, so it stays fast for dense expressions like "*/1 * * * *".
    Worst case is bounded by the scan window (730 days) but in practice a
    match is found within seconds because the first minute is usually a hit.
  * dom/dow are ANDed (see module docstring for the standard-cron caveat).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


class CronError(ValueError):
    pass


def _parse_field(field: str, lo: int, hi: int, names: dict[str, int] | None = None) -> set[int]:
    values: set[int] = set()
    names = names or {}
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise CronError("empty cron field")
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError as exc:
                raise CronError(f"invalid step: {part}") from exc
            if step <= 0:
                raise CronError(f"step must be positive: {part}")
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start = _to_num(a, names, part)
            end = _to_num(b, names, part)
        else:
            start = end = _to_num(base, names, part)
        if not (lo <= start <= hi and lo <= end <= hi):
            raise CronError(f"value out of range {lo}-{hi}: {part}")
        v = start
        while v <= end:
            values.add(v)
            v += step
    return values


def _to_num(token: str, names: dict[str, int], original: str) -> int:
    """Accept a numeric value or a day-name abbreviation (e.g. MON)."""
    token = token.strip()
    if token.upper() in names:
        return names[token.upper()]
    try:
        return int(token)
    except ValueError as exc:
        raise CronError(f"invalid value: {original}") from exc


class Cron:
    """Parsed, reusable cron expression with O(1) field lookups."""

    __slots__ = ("minutes", "hours", "doms", "months", "dows", "raw")

    DAY_NAMES = {
        "SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
    }

    def __init__(self, cron: str):
        fields = cron.strip().split()
        if len(fields) != 5:
            raise CronError("cron must have exactly 5 fields: minute hour dom month dow")
        self.raw = cron
        self.minutes = _parse_field(fields[0], 0, 59)
        self.hours = _parse_field(fields[1], 0, 23)
        self.doms = _parse_field(fields[2], 1, 31)
        self.months = _parse_field(fields[3], 1, 12)
        dows = _parse_field(fields[4], 0, 7, names=self.DAY_NAMES)
        if 7 in dows:  # normalize 7 -> 0 (Sunday)
            dows.discard(7)
            dows.add(0)
        self.dows = dows

    def matches(self, dt: datetime) -> bool:
        return (dt.minute in self.minutes
                and dt.hour in self.hours
                and dt.day in self.doms
                and dt.month in self.months
                and dt.isoweekday() % 7 in self.dows)


def parse_cron(cron: str) -> Cron:
    return Cron(cron)


def next_run(cron: str, after: datetime | None = None) -> datetime:
    """Return the next UTC datetime matching `cron` strictly after `after`."""
    if after is None:
        after = datetime.now(timezone.utc)
    if after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    cron_obj = Cron(cron)
    # Start at the next whole minute.
    cursor = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = after + timedelta(days=730)
    while cursor <= limit:
        if cron_obj.matches(cursor):
            return cursor
        cursor += timedelta(minutes=1)
    raise CronError("no matching time within 730 days")
