"""General trading-day conversion from UTC instants using an IANA timezone and day-start cutoff.

When ``day_start`` is None or ``00:00``, each trading day runs from 00:00 to 24:00 in ``timezone``
(exchange local date, Europe/Athens, Etc/GMT-N, UTC).
When ``day_start`` is non-zero (e.g. ``"17:00"`` in ``America/New_York`` for FX 24/5 rollover, or
``"21:00"`` in ``Asia/Shanghai`` for night sessions), trading day D begins at ``day_start`` on
calendar day D-1: any instant whose local wall-clock time is >= ``day_start`` belongs to the next
calendar date (e.g. Sunday 18:00 New York -> Monday).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")
_MIDNIGHT = time(0, 0, 0)
_DIVISORS = {"s": 1.0, "ms": 1_000.0, "ns": 1_000_000_000.0}


def parse_day_start(value: str | time | None) -> time:
    """Parse a trading-day start cutoff (``HH:MM``, ``HH:MM:SS``, ``time``, or ``None`` for midnight)."""
    if value is None:
        return _MIDNIGHT
    if isinstance(value, time):
        if value.tzinfo is not None:
            raise ValueError("day_start must be a naive local wall-clock time")
        return value.replace(microsecond=0)
    if not isinstance(value, str):
        raise ValueError(f"invalid day_start: {value!r}")
    match = _TIME_RE.fullmatch(value.strip())
    if match is None:
        raise ValueError(f"invalid day_start {value!r}; expected HH:MM or HH:MM:SS")
    return time(int(match[1]), int(match[2]), int(match[3] or 0))


def _to_utc_datetime(instant: datetime | int | float | str, unit: Literal["s", "ms", "ns"]) -> datetime:
    if isinstance(instant, datetime):
        if instant.tzinfo is None:
            return instant.replace(tzinfo=UTC)
        return instant.astimezone(UTC)
    if isinstance(instant, str):
        stripped = instant.strip()
        if stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit()):
            value = int(stripped)
        else:
            parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    elif isinstance(instant, bool) or not isinstance(instant, (int, float)):
        raise ValueError(f"unsupported instant type: {type(instant).__name__}")
    else:
        value = instant
    if unit not in _DIVISORS:
        raise ValueError(f"unsupported timestamp unit: {unit!r}")
    if isinstance(value, int) and unit == "ns":
        secs, rem_ns = divmod(value, 1_000_000_000)
        return datetime.fromtimestamp(secs, UTC) + timedelta(microseconds=rem_ns // 1000)
    if isinstance(value, int) and unit == "ms":
        secs, rem_ms = divmod(value, 1_000)
        return datetime.fromtimestamp(secs, UTC) + timedelta(milliseconds=rem_ms)
    return datetime.fromtimestamp(float(value) / _DIVISORS[unit], UTC)


def trading_day(
    instant: datetime | int | float | str,
    timezone: str = "UTC",
    day_start: str | time | None = None,
    *,
    unit: Literal["s", "ms", "ns"] = "ns",
) -> date:
    """Map a UTC instant to its trading date under ``(timezone, day_start)``."""
    cutoff = parse_day_start(day_start)
    zone = ZoneInfo(timezone or "UTC")
    local = _to_utc_datetime(instant, unit).astimezone(zone)
    day = local.date()
    if cutoff != _MIDNIGHT and local.time() >= cutoff:
        return day + timedelta(days=1)
    return day


def trading_day_iso(
    instant: datetime | int | float | str,
    timezone: str = "UTC",
    day_start: str | time | None = None,
    *,
    unit: Literal["s", "ms", "ns"] = "ns",
) -> str:
    """ISO-8601 ``YYYY-MM-DD`` form of ``trading_day``."""
    return trading_day(instant, timezone, day_start, unit=unit).isoformat()


def trading_day_start_utc(
    day: date | str,
    timezone: str = "UTC",
    day_start: str | time | None = None,
) -> datetime:
    """The UTC instant when trading day ``day`` begins under ``(timezone, day_start)``."""
    target = date.fromisoformat(day) if isinstance(day, str) else day
    cutoff = parse_day_start(day_start)
    zone = ZoneInfo(timezone or "UTC")
    calendar_day = target if cutoff == _MIDNIGHT else target - timedelta(days=1)
    return datetime.combine(calendar_day, cutoff, tzinfo=zone).astimezone(UTC)
