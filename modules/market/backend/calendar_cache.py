"""Disk cache and pure-Python timezone conversions for exchange calendars.

Exchange schedules from ``exchange_calendars`` are pure functions of the installed package version and
Market's published holiday overrides, yet rebuilding 66 years of pandas schedules takes ~1.3 s on every
boot. Caching the extracted numpy arrays under ``<market_root>/calendar-cache`` lets warm startups load
them in milliseconds without importing ``pandas`` or ``exchange_calendars``.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
import threading
import zipfile
import zlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from .common import NS

FORMAT_VERSION = 1
EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
EPOCH_ORD = date(1970, 1, 1).toordinal()

_cache_dir: Path | None = None
_cache_lock = threading.Lock()


@dataclass(frozen=True)
class CalendarBundle:
    calendar_id: str
    timezone: str
    days: np.ndarray          # datetime64[D]
    opens: np.ndarray         # int64 UTC ns
    closes: np.ndarray        # int64 UTC ns
    break_start: np.ndarray   # int64 UTC ns (negative / NaT int64 when absent)
    break_end: np.ndarray     # int64 UTC ns
    midnights: np.ndarray     # int64 UTC ns (local 00:00 for each session in days)
    close_offset_ns: int      # regular close time offset from local midnight
    regular_length: int       # median session duration (ns)


def set_cache_dir(path: Path | None) -> None:
    global _cache_dir
    with _cache_lock:
        _cache_dir = Path(path) if path is not None else None


def get_cache_dir() -> Path | None:
    with _cache_lock:
        return _cache_dir


@lru_cache(maxsize=64)
def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


@lru_cache(maxsize=1)
def _xcals_version() -> str:
    try:
        return importlib.metadata.version("exchange-calendars")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def fingerprint(calendar_id: str, start: str, extra_dates: tuple[str, ...] = ()) -> str:
    payload = f"v{FORMAT_VERSION}|{calendar_id}|{_xcals_version()}|{start}|{','.join(extra_dates)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _cache_path(calendar_id: str) -> Path | None:
    root = get_cache_dir()
    if root is None:
        return None
    safe = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in calendar_id)
    return root / f"{safe}.npz"


def load_cached(calendar_id: str, expected_fp: str) -> CalendarBundle | None:
    path = _cache_path(calendar_id)
    if path is None or not path.is_file():
        return None
    try:
        with np.load(path, allow_pickle=False) as data:
            fp = str(data["fingerprint"].item())
            if fp != expected_fp:
                return None
            days_i64 = np.array(data["days"], dtype=np.int64, copy=True)
            opens = np.array(data["opens"], dtype=np.int64, copy=True)
            closes = np.array(data["closes"], dtype=np.int64, copy=True)
            break_start = np.array(data["break_start"], dtype=np.int64, copy=True)
            break_end = np.array(data["break_end"], dtype=np.int64, copy=True)
            midnights = np.array(data["midnights"], dtype=np.int64, copy=True)
            n = len(days_i64)
            if (
                days_i64.ndim != 1
                or n == 0
                or any(arr.ndim != 1 or len(arr) != n for arr in (opens, closes, break_start, break_end, midnights))
            ):
                return None
            return CalendarBundle(
                calendar_id=calendar_id,
                timezone=str(data["timezone"].item()),
                days=days_i64.view("datetime64[D]"),
                opens=opens,
                closes=closes,
                break_start=break_start,
                break_end=break_end,
                midnights=midnights,
                close_offset_ns=int(data["close_offset_ns"].item()),
                regular_length=int(data["regular_length"].item()),
            )
    except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile, zlib.error, AttributeError):
        return None


def has_cached(calendar_id: str, expected_fp: str) -> bool:
    """Quick check whether a valid cached ``.npz`` for ``calendar_id`` is on disk."""
    return load_cached(calendar_id, expected_fp) is not None


def save_cached(bundle: CalendarBundle, fp: str) -> None:
    path = _cache_path(bundle.calendar_id)
    if path is None:
        return
    tmp = path.parent / f".{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npz"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(
            tmp,
            fingerprint=np.asarray(fp),
            timezone=np.asarray(bundle.timezone),
            days=bundle.days.astype("datetime64[D]").view(np.int64),
            opens=bundle.opens,
            closes=bundle.closes,
            break_start=bundle.break_start,
            break_end=bundle.break_end,
            midnights=bundle.midnights,
            close_offset_ns=np.int64(bundle.close_offset_ns),
            regular_length=np.int64(bundle.regular_length),
        )
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        return


def to_utc_ns(dt: datetime) -> int:
    """Convert an aware datetime to UTC nanoseconds (Windows-safe for pre-1970 dates)."""
    delta = dt - EPOCH_UTC
    return (delta.days * 86400 + delta.seconds) * NS + delta.microseconds * 1000


def local_midnight_zoneinfo(tz_name: str, days: np.ndarray) -> np.ndarray:
    """Local 00:00 of each ``datetime64[D]`` date in ``tz_name`` as UTC int64 nanoseconds."""
    if len(days) == 0:
        return np.empty(0, dtype=np.int64)
    tz = _zone(tz_name)
    out = np.empty(len(days), dtype=np.int64)
    for idx, d in enumerate(days.astype("datetime64[D]").astype(object)):
        out[idx] = to_utc_ns(datetime(d.year, d.month, d.day, tzinfo=tz))
    return out


def trading_day_zoneinfo(tz_name: str, times: np.ndarray, *, cutoff_sec: int = 0) -> np.ndarray:
    """Local calendar date (``datetime64[D]``) of UTC int64 nanoseconds, with optional rollover ``cutoff_sec``."""
    n = len(times)
    if n == 0:
        return np.empty(0, dtype="datetime64[D]")
    tz = _zone(tz_name)
    if cutoff_sec == 0:
        ords = np.fromiter(
            ((EPOCH_UTC + timedelta(seconds=t // NS)).astimezone(tz).date().toordinal() - EPOCH_ORD
             for t in times.tolist()),
            dtype=np.int64,
            count=n,
        )
        return ords.view("datetime64[D]")
    out = np.empty(n, dtype=np.int64)
    for idx, t in enumerate(times.tolist()):
        local = (EPOCH_UTC + timedelta(seconds=t // NS)).astimezone(tz)
        ord_val = local.date().toordinal() - EPOCH_ORD
        if local.hour * 3600 + local.minute * 60 + local.second >= cutoff_sec:
            ord_val += 1
        out[idx] = ord_val
    return out.view("datetime64[D]")


def trading_day_iso_zoneinfo(tz_name: str, value_ns: int, *, cutoff_sec: int = 0) -> str:
    """Fast scalar ISO date ``YYYY-MM-DD`` for one UTC nanosecond timestamp."""
    local = (EPOCH_UTC + timedelta(seconds=value_ns // NS)).astimezone(_zone(tz_name))
    day = local.date()
    if cutoff_sec and (local.hour * 3600 + local.minute * 60 + local.second) >= cutoff_sec:
        day = day + timedelta(days=1)
    return day.isoformat()


def utc_iso_ns(value_ns: int) -> str:
    """Exact UTC ISO-8601 string matching ``pd.Timestamp(value, unit='ns', tz='UTC').isoformat()`` with ``Z``."""
    sec, rem = divmod(value_ns, NS)
    dt = EPOCH_UTC + timedelta(seconds=sec)
    if rem == 0:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if rem % 1000 == 0:
        return dt.replace(microsecond=rem // 1000).isoformat().replace("+00:00", "Z")
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{rem:09d}Z"
