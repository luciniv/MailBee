from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional, Sequence
from zoneinfo import ZoneInfo

MAX_RANGE_DAYS = 366
BUCKET_DAY_LIMIT = 90

TIMEZONES = {
    "UTC": "UTC",
    "US Eastern": "America/New_York",
    "US Pacific": "America/Los_Angeles",
    "UK": "Europe/London",
}

BLOCKS = "▁▂▃▄▅▆▇█"


class RangeError(ValueError):
    """A user-facing problem with the supplied dates or timezone."""


@dataclass
class Window:
    """A resolved date range, in both local and UTC terms."""

    start_date: date  # first day, inclusive, local
    end_date: date  # last day as requested, inclusive, local
    effective_end: date  # last day that has actually happened
    tz_value: str  # dropdown value, e.g. "US Eastern"
    zone_name: str  # IANA name, e.g. "America/New_York"
    start_utc: datetime  # naive UTC, inclusive
    end_utc: datetime  # naive UTC, exclusive
    truncated: bool  # True if end_date ran past today

    @property
    def days(self) -> int:
        """Number of days in the range that have actually occurred."""
        return (self.effective_end - self.start_date).days + 1

    @property
    def requested_days(self) -> int:
        return (self.end_date - self.start_date).days + 1

    @property
    def label(self) -> str:
        text = f"{self.start_date.isoformat()} → {self.effective_end.isoformat()}"
        text += f" • {self.days} day{'s' if self.days != 1 else ''} • {self.tz_value}"
        if self.truncated:
            text += "\n⚠️ End date is in the future, so the range stops at today."
        return text


def parse_date(text: str, field: str) -> date:
    """Parse YYYY-MM-DD, raising a friendly error otherwise."""
    cleaned = (text or "").strip().replace("/", "-")
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        raise RangeError(
            f"`{field}` must look like `YYYY-MM-DD` (for example `2026-05-01`)."
            f" Got `{text}`."
        )


def _local_midnight_utc(day: date, tz: ZoneInfo) -> datetime:
    """Local midnight on `day`, converted to a naive UTC datetime."""
    local = datetime.combine(day, time.min, tzinfo=tz)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def build_window(start_text: str, end_text: str, tz_value: str) -> Window:
    """Validate user input and resolve it into a Window."""
    zone_name = TIMEZONES.get(tz_value)
    if zone_name is None:
        raise RangeError(f"Unknown timezone `{tz_value}`.")

    tz = ZoneInfo(zone_name)
    start_date = parse_date(start_text, "start_date")
    end_date = parse_date(end_text, "end_date")

    if end_date < start_date:
        raise RangeError(
            f"`end_date` (`{end_date}`) is before `start_date` (`{start_date}`)."
        )

    requested = (end_date - start_date).days + 1
    if requested > MAX_RANGE_DAYS:
        raise RangeError(
            f"That range covers {requested} days."
            f" The maximum is {MAX_RANGE_DAYS} — please narrow it down."
        )

    today_local = datetime.now(tz).date()
    if start_date > today_local:
        raise RangeError(
            f"`start_date` (`{start_date}`) is in the future"
            f" — today is `{today_local}` in {tz_value}."
        )

    truncated = end_date > today_local
    effective_end = min(end_date, today_local)

    return Window(
        start_date=start_date,
        end_date=end_date,
        effective_end=effective_end,
        tz_value=tz_value,
        zone_name=zone_name,
        start_utc=_local_midnight_utc(start_date, tz),
        end_utc=_local_midnight_utc(effective_end + timedelta(days=1), tz),
        truncated=truncated,
    )


def previous_window(window: Window) -> Window:
    """
    The equally-long range immediately before this one.

    Built from local dates rather than by subtracting a raw timedelta, so the
    comparison period stays aligned to calendar days across a DST boundary.
    """
    tz = ZoneInfo(window.zone_name)
    span = window.days
    prev_end = window.start_date - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span - 1)

    return Window(
        start_date=prev_start,
        end_date=prev_end,
        effective_end=prev_end,
        tz_value=window.tz_value,
        zone_name=window.zone_name,
        start_utc=_local_midnight_utc(prev_start, tz),
        end_utc=_local_midnight_utc(prev_end + timedelta(days=1), tz),
        truncated=False,
    )


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile. pct is 0-100."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil((pct / 100.0) * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def median(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def mean(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return sum(values) / len(values)


def format_seconds(seconds: Optional[float]) -> str:
    """Human duration from a second count. Mirrors the tone of format_time."""
    if seconds is None:
        return "No data"

    total = int(round(seconds))
    if total < 0:
        total = 0
    if total < 60:
        return f"{total}s"

    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"

    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"

    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def ratio(local: int, total: int) -> str:
    """The `X / Y - Z%` shape used by the existing stats embeds."""
    if not total:
        return f"**{local}** / {total}"
    pct = (local / total) * 100
    return f"**{local}** / {total} — {pct:.0f}%"


def share(part: int, whole: int) -> str:
    if not whole:
        return "No data"
    return f"**{part}** / {whole} — {(part / whole) * 100:.0f}%"


def percent(value: Optional[float]) -> str:
    if value is None:
        return "No data"
    return f"**{value * 100:.0f}%**"


def compare_duration(local: Optional[float], server: Optional[float]) -> str:
    """Relative speed against the server, for stats where a share makes no
    sense because the value is a duration rather than a count."""
    if local is None or not server:
        return ""
    difference = (local - server) / server
    if abs(difference) < 0.02:
        return "*about the same as the server*"
    if difference < 0:
        return f"*{abs(difference) * 100:.0f}% faster than the server*"
    return f"*{difference * 100:.0f}% slower than the server*"


def compare_rate(local: Optional[float], server: Optional[float]) -> str:
    """Server reference point for a stat that is already a percentage."""
    if server is None:
        return "*No server data*"
    return f"Server: **{server * 100:.0f}%**"


def delta(current: int, previous: Optional[int]) -> str:
    """Change against the preceding period of equal length."""
    if previous is None:
        return "*no prior data*"

    diff = current - previous
    if diff > 0:
        return f"▲ +{diff} (was {previous})"
    if diff < 0:
        return f"▼ {diff} (was {previous})"
    return f"▬ no change (was {previous})"


def sparkline(counts: Sequence[int]) -> str:
    """24 block characters, one per hour, scaled to the busiest hour."""
    if not counts or not any(counts):
        return "```\nno activity\n```"

    peak = max(counts)
    line = ""
    for value in counts:
        if value <= 0:
            line += "‥ "
        else:
            step = int((value / peak) * (len(BLOCKS) - 1))
            line += BLOCKS[step]

    scale = "0    4    8    12   16   20  23"
    return f"```\n{line}\n{scale}\n```"

@dataclass
class Bucket:
    """One reporting period inside a Window."""

    label: str
    start: date
    end: date


def bucket_label(day: date, mode: str, window: "Window") -> str:
    """The bucket a given local date belongs to."""
    if mode == "Day":
        return day.isoformat()
    if mode == "Week":
        iso = day.isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"
    if mode == "Month":
        return f"{day.year}-{day.month:02d}"
    return f"{window.start_date.isoformat()} to {window.effective_end.isoformat()}"


def iter_buckets(window: "Window", mode: str) -> List[Bucket]:
    """
    Every bucket in the window, in order, including ones with no data.

    Boundaries are clipped to the window, so a range starting mid-week gets a
    partial first bucket rather than one that overstates its coverage. ISO week
    numbering comes from Python's isocalendar rather than MySQL's YEARWEEK, so
    the labels match what the team sees elsewhere.
    """
    if mode == "Day" and window.days > BUCKET_DAY_LIMIT:
        raise RangeError(
            f"Daily grouping is limited to {BUCKET_DAY_LIMIT} days"
            f" and that range covers {window.days}."
            " Use weekly or monthly grouping instead."
        )

    ordered: List[str] = []
    spans = {}

    day = window.start_date
    while day <= window.effective_end:
        label = bucket_label(day, mode, window)
        if label not in spans:
            spans[label] = [day, day]
            ordered.append(label)
        else:
            spans[label][1] = day
        day += timedelta(days=1)

    return [Bucket(label, spans[label][0], spans[label][1]) for label in ordered]