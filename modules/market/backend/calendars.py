"""Exchange calendars: trading days, session times and bar boundaries.

The calendar data is bundled with exchange_calendars (no network). Stocks keep the
exchange's local trading day: a daily bar's ``time`` is the trading date's local
midnight as UTC and its ``closeTime`` the actual close. Crypto (24_7) uses UTC days.
"""

from __future__ import annotations

import threading
from datetime import date, time, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds
from vocabulary.trading_day import parse_day_start, trading_day_start_utc

from . import calendar_cache
from .common import DAY_NS, NS, MarketError

CONTINUOUS = "24_7"
FX_24_5 = "FX_24_5"
EXCHANGES = ("XNYS", "XSHG", "XHKG")
_ALIASES = {"XNAS": "XNYS", "XASE": "XNYS", "ARCX": "XNYS", "BATS": "XNYS", "OTCM": "XNYS", "XSHE": "XSHG",
            "XBSE": "XSHG", "ROCO": "XTAI"}
_KNOWN_TIMEZONES = {
    "XNYS": "America/New_York",
    "XSHG": "Asia/Shanghai",
    "XHKG": "Asia/Hong_Kong",
    "XTAI": "Asia/Taipei",
}
# Rule-driven 24/5 or broker calendars (e.g. FX_24_5 and mt5:<server>).
_RULE_CALENDARS: dict[str, dict] = {
    FX_24_5: {"timezone": "America/New_York", "day_start": "17:00", "weekdays": (0, 1, 2, 3, 4), "verified": True},
}


def register_calendar(
    calendar_id: str,
    *,
    timezone: str = "UTC",
    day_start: str | None = None,
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4),
    verified: bool = True,
) -> None:
    """Register or update a rule-based calendar (e.g. an MT5 broker server calendar)."""
    parse_day_start(day_start)
    ZoneInfo(timezone)
    _RULE_CALENDARS[calendar_id.strip()] = {
        "timezone": timezone,
        "day_start": day_start,
        "weekdays": tuple(sorted(set(weekdays))),
        "verified": verified,
    }


def _rule_spec(calendar_id: str) -> dict | None:
    raw = calendar_id.strip()
    if raw in _RULE_CALENDARS:
        return _RULE_CALENDARS[raw]
    upper = raw.upper()
    if upper in _RULE_CALENDARS:
        return _RULE_CALENDARS[upper]
    if raw.lower().startswith("mt5:"):
        for key, spec in _RULE_CALENDARS.items():
            if key.lower() == raw.lower():
                return spec
        # Unregistered MT5 calendar falls back to NY 17:00 rollover with evidence="unknown".
        return {"timezone": "America/New_York", "day_start": "17:00", "weekdays": (0, 1, 2, 3, 4), "verified": False}
    return None
# XSHG: Shanghai sessions start in 1991. XTAI (lazy-loaded on demand, not in EXCHANGES): Taiwan kept daylight
# saving until 1979 so 1960-1979 summer midnights do not exist in Asia/Taipei; 1980 is the first year without it.
_STARTS = {"XSHG": "1991-01-01", "XTAI": "1980-01-01"}
# US extended hours (pre-market 04:00, after hours until 20:00 New York time).
_EXTENDED = {"XNYS": (4 * 3600, 20 * 3600)}
# A-share closures published after the bundled exchange_calendars: the weekdays of the State Council's
# holiday notice for the year (2027: 国办发明电〔2026〕10号, 2026-11-05). The exchanges close on these and
# on every weekend, make-up working days included.
_XSHG_PUBLISHED_DATES: tuple[str, ...] = (
    "2027-01-01", "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
    "2027-04-05", "2027-05-03", "2027-05-04", "2027-05-05", "2027-06-09", "2027-09-15",
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
)
_BUNDLE_LOCKS: dict[str, threading.Lock] = {}
_BUNDLE_LOCK_GUARD = threading.Lock()


def set_cache_dir(path: Path | None) -> None:
    """Configure the on-disk directory used to cache built exchange calendars across boots."""
    calendar_cache.set_cache_dir(path)


def _bundle_lock(name: str) -> threading.Lock:
    with _BUNDLE_LOCK_GUARD:
        return _BUNDLE_LOCKS.setdefault(name, threading.Lock())


def _fingerprint(name: str) -> str:
    extra = _XSHG_PUBLISHED_DATES if name == "XSHG" else ()
    return calendar_cache.fingerprint(name, _STARTS.get(name, "1960-01-01"), extra)


def canonical(calendar_id: str) -> str:
    raw = calendar_id.strip()
    if raw.lower().startswith("mt5:"):
        return raw
    value = raw.upper().replace("24/7", CONTINUOUS).replace("24/5", FX_24_5)
    return _ALIASES.get(value, value)


def exchange(calendar_id: str):
    return _exchange(canonical(calendar_id))


@lru_cache(maxsize=32)
def _exchange(name: str):
    import exchange_calendars as xcals

    if name == "XSHG":
        import pandas as pd
        from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar

        published = pd.to_datetime(list(_XSHG_PUBLISHED_DATES))

        class _XSHG(XSHGExchangeCalendar):
            """XSHG holidays are published lists, so the calendar runs to the end of the last published year."""

            @classmethod
            def precomputed_holidays(cls):
                return XSHGExchangeCalendar.precomputed_holidays().union(published)

        return _XSHG(start=_STARTS[name], end=_XSHG.bound_max())
    try:
        # From 1960: Yahoo's US and Hong Kong histories reach back past 1990, and dividend adjustment needs the
        # session before each ex-date.
        return xcals.get_calendar(name, start=_STARTS.get(name, "1960-01-01"))
    except xcals.errors.InvalidCalendarName as exc:
        raise MarketError("unsupported", t("Unknown trading calendar {name}", name=name)) from exc


@lru_cache(maxsize=32)
def _bundle(name: str) -> calendar_cache.CalendarBundle:
    fp = _fingerprint(name)
    with _bundle_lock(name):
        cached = calendar_cache.load_cached(name, fp)
        if cached is not None:
            return cached
        cal = _exchange(name)
        frame = cal.schedule
        days = frame.index.values.astype("datetime64[D]")
        opens = frame["open"].values.astype("datetime64[ns]").astype(np.int64)
        closes = frame["close"].values.astype("datetime64[ns]").astype(np.int64)
        break_start = frame["break_start"].values.astype("datetime64[ns]").astype(np.int64)
        break_end = frame["break_end"].values.astype("datetime64[ns]").astype(np.int64)
        tz_name = str(cal.tz)
        midnights = calendar_cache.local_midnight_zoneinfo(tz_name, days)
        close_t = cal.close_times[-1][1]
        close_offset_ns = (close_t.hour * 3600 + close_t.minute * 60) * NS
        regular_length = int(np.median(closes - opens))
        bundle = calendar_cache.CalendarBundle(
            calendar_id=name,
            timezone=tz_name,
            days=days,
            opens=opens,
            closes=closes,
            break_start=break_start,
            break_end=break_end,
            midnights=midnights,
            close_offset_ns=close_offset_ns,
            regular_length=regular_length,
        )
        calendar_cache.save_cached(bundle, fp)
        return bundle


def prepare(names: tuple[str, ...] = EXCHANGES) -> None:
    """Build or load the calendars of the exchanges Market's sources list."""
    for name in names:
        _schedule(name)


def prepare_cached() -> list[str]:
    """Load any ``EXCHANGES`` calendars already cached on disk (milliseconds, zero pandas/xcals import).
    Returns the exchange names that are not yet on disk so startup can warm them in the background."""
    missing: list[str] = []
    for name in EXCHANGES:
        cached = calendar_cache.load_cached(name, _fingerprint(name))
        if cached is not None:
            _schedule(name)
        else:
            missing.append(name)
    return missing


def timezone(calendar_id: str) -> str:
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        return "UTC"
    spec = _rule_spec(cid)
    if spec is not None:
        return spec["timezone"]
    known = _KNOWN_TIMEZONES.get(cid)
    if known is not None:
        return known
    return _bundle(cid).timezone


def day_start(calendar_id: str) -> str | None:
    spec = _rule_spec(canonical(calendar_id))
    return spec["day_start"] if spec is not None else None


@lru_cache(maxsize=32)
def _schedule(calendar_id: str):
    bundle = _bundle(canonical(calendar_id))
    return (bundle.days, bundle.opens, bundle.closes, bundle.break_start, bundle.break_end)


@lru_cache(maxsize=32)
def _session_midnights(calendar_id: str) -> np.ndarray:
    """Local 00:00 of every session in the schedule: bar grids index it instead of converting each time."""
    return _bundle(canonical(calendar_id)).midnights


def _rule_day_starts(spec: dict, days: np.ndarray) -> np.ndarray:
    if len(days) == 0:
        return np.empty(0, dtype=np.int64)
    tz = spec["timezone"]
    cutoff = spec["day_start"]
    out = np.empty(len(days), dtype=np.int64)
    for idx, d in enumerate(days.astype(object)):
        dt = trading_day_start_utc(d, tz, cutoff)
        out[idx] = calendar_cache.to_utc_ns(dt)
    return out


def local_midnight(calendar_id: str, days: np.ndarray) -> np.ndarray:
    """Local 00:00 (or rule day_start) of each date (datetime64[D]) as UTC nanoseconds."""
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        return days.astype("datetime64[ns]").astype(np.int64)
    spec = _rule_spec(cid)
    if spec is not None:
        return _rule_day_starts(spec, days)
    if len(days) == 0:
        return np.empty(0, dtype=np.int64)
    bundle = _bundle(cid)
    days_d = days.astype("datetime64[D]")
    pos = np.searchsorted(bundle.days, days_d)
    pos_clipped = np.clip(pos, 0, len(bundle.days) - 1)
    found = bundle.days[pos_clipped] == days_d
    if found.all():
        return bundle.midnights[pos_clipped].copy()
    result = np.empty(len(days_d), dtype=np.int64)
    if found.any():
        result[found] = bundle.midnights[pos_clipped[found]]
    result[~found] = calendar_cache.local_midnight_zoneinfo(bundle.timezone, days_d[~found])
    return result


def trading_day(calendar_id: str, times: np.ndarray) -> np.ndarray:
    """The local calendar date (datetime64[D]) of UTC nanosecond instants."""
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        return times.astype("datetime64[ns]").astype("datetime64[D]")
    spec = _rule_spec(cid)
    if spec is not None:
        cutoff = parse_day_start(spec["day_start"])
        cutoff_sec = cutoff.hour * 3600 + cutoff.minute * 60 + cutoff.second if cutoff != time(0, 0, 0) else 0
        return calendar_cache.trading_day_zoneinfo(spec["timezone"], times, cutoff_sec=cutoff_sec)
    return calendar_cache.trading_day_zoneinfo(timezone(cid), times)


def trading_day_iso(calendar_id: str, value_ns: int) -> str:
    """Fast scalar ``YYYY-MM-DD`` trading day for one UTC nanosecond instant."""
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        return calendar_cache.trading_day_iso_zoneinfo("UTC", value_ns)
    spec = _rule_spec(cid)
    if spec is not None:
        cutoff = parse_day_start(spec["day_start"])
        cutoff_sec = cutoff.hour * 3600 + cutoff.minute * 60 + cutoff.second if cutoff != time(0, 0, 0) else 0
        return calendar_cache.trading_day_iso_zoneinfo(spec["timezone"], value_ns, cutoff_sec=cutoff_sec)
    return calendar_cache.trading_day_iso_zoneinfo(timezone(cid), value_ns)


def session_closes(calendar_id: str, days: np.ndarray) -> np.ndarray:
    """Close instant of each trading date; dates outside the calendar close at the
    calendar's latest regular close time on that date."""
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        return days.astype("datetime64[ns]").astype(np.int64) + DAY_NS
    spec = _rule_spec(cid)
    if spec is not None:
        return _rule_day_starts(spec, days + np.timedelta64(1, "D"))
    bundle = _bundle(cid)
    sessions, closes = bundle.days, bundle.closes
    position = np.searchsorted(sessions, days)
    position = np.clip(position, 0, len(sessions) - 1)
    found = sessions[position] == days
    result = np.empty(len(days), dtype=np.int64)
    result[found] = closes[position[found]]
    if (~found).any():
        result[~found] = local_midnight(cid, days[~found]) + bundle.close_offset_ns
    return result


def daily_times(calendar_id: str, days: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return local_midnight(calendar_id, days), session_closes(calendar_id, days)


def coverage(calendar_id: str) -> tuple[date | None, date | None]:
    cid = canonical(calendar_id)
    if cid == CONTINUOUS or _rule_spec(cid) is not None:
        return None, None
    bundle = _bundle(cid)
    return bundle.days[0].astype(object), bundle.days[-1].astype(object)


def sessions(calendar_id: str, start: date, end: date) -> dict:
    if end < start or (end - start).days > 3660:
        raise MarketError("invalid_input", t("sessions take a window of at most ten years"))
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        items = [{"date": day.isoformat(), "open": str(_utc(day)), "close": str(_utc(day) + DAY_NS), "breaks": [],
                  "short": False} for day in days]
        return {"calendarId": CONTINUOUS, "timezone": "UTC", "dayStart": None, "mode": "continuous", "evidence": "verified",
                "coveredFrom": None, "coveredUntil": None, "sessions": items}
    spec = _rule_spec(cid)
    if spec is not None:
        weekdays = set(spec["weekdays"])
        days_list = [start + timedelta(days=i) for i in range((end - start).days + 1)
                     if (start + timedelta(days=i)).weekday() in weekdays]
        arr = np.asarray(days_list, dtype="datetime64[D]") if days_list else np.empty(0, dtype="datetime64[D]")
        opens = _rule_day_starts(spec, arr)
        closes = _rule_day_starts(spec, arr + np.timedelta64(1, "D")) if len(arr) else np.empty(0, dtype=np.int64)
        items = [{"date": d.isoformat(), "open": str(int(o)), "close": str(int(c)), "breaks": [], "short": False}
                 for d, o, c in zip(days_list, opens, closes, strict=True)]
        return {"calendarId": cid, "timezone": spec["timezone"], "dayStart": spec["day_start"], "mode": "continuous",
                "evidence": "verified" if spec["verified"] else "unknown",
                "coveredFrom": None, "coveredUntil": None, "sessions": items}
    first, last = coverage(cid)
    days, opens, closes, breaks_start, breaks_end = _schedule(cid)
    lo, hi = np.searchsorted(days, np.datetime64(start)), np.searchsorted(days, np.datetime64(end), side="right")
    regular = _regular_length(cid)
    items = []
    for i in range(lo, hi):
        breaks = []
        if breaks_start[i] > 0:
            breaks.append({"start": str(int(breaks_start[i])), "end": str(int(breaks_end[i])), "unit": "ns",
                           "bounds": "[)"})
        items.append({"date": str(days[i]), "open": str(int(opens[i])), "close": str(int(closes[i])),
                      "breaks": breaks, "short": int(closes[i] - opens[i]) < regular})
    evidence = "verified" if first <= start and end <= last else "unknown"
    return {"calendarId": cid, "timezone": timezone(cid), "dayStart": None, "mode": "exchange",
            "evidence": evidence, "coveredFrom": first.isoformat(), "coveredUntil": last.isoformat(),
            "sessions": items}


def _utc(day: date) -> int:
    return int(np.datetime64(day, "D").astype("datetime64[ns]").astype(np.int64))


@lru_cache(maxsize=32)
def _regular_length(calendar_id: str) -> int:
    return _bundle(canonical(calendar_id)).regular_length


def bar_times(calendar_id: str, timeframe: str, scope: str, start: int, end: int, after: int | None,
              limit: int) -> dict:
    """Open and close instants of the bars of one timeframe inside [start, end)."""
    timeframe = normalize_timeframe(timeframe)
    if end <= start or end - start > 366 * DAY_NS:
        raise MarketError("invalid_input", t("bar_times takes a window of at most 366 days"))
    opens, closes = bar_grid(calendar_id, timeframe, start, end, scope)
    if after is not None:
        keep = opens > after
        opens, closes = opens[keep], closes[keep]
    more = len(opens) > limit
    opens, closes = opens[:limit], closes[:limit]
    cid = canonical(calendar_id)
    spec = _rule_spec(cid)
    continuous = cid == CONTINUOUS
    if spec is not None:
        evidence = "verified" if spec["verified"] else "unknown"
        return {"timezone": spec["timezone"], "evidence": evidence,
                "coveredFrom": None, "coveredUntil": None,
                "open": [str(int(x)) for x in opens], "close": [str(int(x)) for x in closes],
                "next": str(int(opens[-1])) if more and len(opens) else None,
                "reason": None if evidence == "verified" else t("Broker server timezone rule not verified yet")}
    first, last = coverage(cid)
    evidence = "verified" if continuous or (first and _date(start) >= first and _date(end - 1) <= last) else "unknown"
    return {"timezone": timezone(cid), "evidence": evidence,
            "coveredFrom": None if continuous else first.isoformat(),
            "coveredUntil": None if continuous else last.isoformat(),
            "open": [str(int(x)) for x in opens], "close": [str(int(x)) for x in closes],
            "next": str(int(opens[-1])) if more and len(opens) else None,
            "reason": None if evidence == "verified" else t("Outside the bundled exchange calendar")}


def _date(ns: int) -> date:
    return (np.datetime64(ns, "ns").astype("datetime64[D]")).astype(object)


def bar_grid(calendar_id: str, timeframe: str, start: int, end: int, scope: str = "regular"
             ) -> tuple[np.ndarray, np.ndarray]:
    """Every bar [open, close) of a timeframe whose open lies in [start, end)."""
    timeframe = normalize_timeframe(timeframe)
    step = timeframe_nanoseconds(timeframe)
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        if step is None or step >= DAY_NS:
            days = np.arange(np.datetime64(_date(start)), np.datetime64(_date(end - 1)) + np.timedelta64(1, "D")).astype("datetime64[D]")
            opens = period_starts(CONTINUOUS, timeframe, days.astype("datetime64[ns]").astype(np.int64))
            opens = np.unique(opens)
            closes = period_ends(CONTINUOUS, timeframe, opens)
        else:
            first = -(-start // step) * step
            opens = np.arange(first, end, step, dtype=np.int64)
            closes = opens + step
        keep = (opens >= start) & (opens < end)
        return opens[keep], closes[keep]
    spec = _rule_spec(cid)
    if spec is not None:
        weekdays = set(spec["weekdays"])
        lo_day = _date(start) - timedelta(days=2)
        hi_day = _date(end - 1) + timedelta(days=2)
        days_list = [lo_day + timedelta(days=i) for i in range((hi_day - lo_day).days + 1)
                     if (lo_day + timedelta(days=i)).weekday() in weekdays]
        if not days_list:
            return np.empty(0, np.int64), np.empty(0, np.int64)
        arr = np.asarray(days_list, dtype="datetime64[D]")
        s_open = _rule_day_starts(spec, arr)
        s_close = _rule_day_starts(spec, arr + np.timedelta64(1, "D"))
        if step is None or step >= DAY_NS:
            if step == DAY_NS:
                opens, closes = s_open, s_close
            else:
                opens = np.unique(period_starts(cid, timeframe, s_open))
                closes = period_ends(cid, timeframe, opens)
            keep = (opens >= start) & (opens < end)
            return opens[keep], closes[keep]
        out_open, out_close = [], []
        for o, c in zip(s_open.tolist(), s_close.tolist(), strict=True):
            if c <= start or o >= end:
                continue
            bars = np.arange(o, c, step, dtype=np.int64)
            out_open.append(bars)
            out_close.append(np.minimum(bars + step, c))
        if not out_open:
            return np.empty(0, np.int64), np.empty(0, np.int64)
        opens, closes = np.concatenate(out_open), np.concatenate(out_close)
        keep = (opens >= start) & (opens < end)
        return opens[keep], closes[keep]
    days, s_open, s_close, b_start, b_end = _schedule(calendar_id)
    # One session either side catches bars whose local day differs from the UTC day; past the calendar's last session there are none.
    lo = max(np.searchsorted(days, np.datetime64(_date(start))) - 1, 0)
    hi = min(np.searchsorted(days, np.datetime64(_date(end - 1)), side="right") + 1, len(days))
    if step is None or step >= DAY_NS:
        mids = _session_midnights(calendar_id)[lo:hi]
        if step == DAY_NS:
            opens, closes = mids, s_close[lo:hi]
        else:
            opens = np.unique(period_starts(calendar_id, timeframe, mids))
            closes = period_ends(calendar_id, timeframe, opens)
        keep = (opens >= start) & (opens < end)
        return opens[keep], closes[keep]
    out_open, out_close = [], []
    for i in range(lo, hi):
        o, c = int(s_open[i]), int(s_close[i])
        if scope in ("extended", "all") and canonical(calendar_id) in _EXTENDED:
            mid = int(_session_midnights(calendar_id)[i])
            o, c = mid + _EXTENDED[canonical(calendar_id)][0] * NS, mid + _EXTENDED[canonical(calendar_id)][1] * NS
            pieces = [(o, c)]
        elif b_start[i] > 0:
            pieces = [(o, int(b_start[i])), (int(b_end[i]), c)]
        else:
            pieces = [(o, c)]
        for a, b in pieces:
            bars = np.arange(a, b, step, dtype=np.int64)
            out_open.append(bars)
            out_close.append(np.minimum(bars + step, b))
    if not out_open:
        return np.empty(0, np.int64), np.empty(0, np.int64)
    opens, closes = np.concatenate(out_open), np.concatenate(out_close)
    keep = (opens >= start) & (opens < end)
    return opens[keep], closes[keep]


def period_starts(calendar_id: str, timeframe: str, times: np.ndarray) -> np.ndarray:
    """Start of the daily-or-longer period containing each bar time (bar times are local midnights)."""
    timeframe = normalize_timeframe(timeframe)
    count = int(timeframe.rstrip("dwmoy"))
    unit = timeframe[len(str(count)):]
    days = trading_day(calendar_id, times)
    if unit == "d":
        epoch = days.astype(np.int64)
        start = days - (epoch % count).astype("timedelta64[D]")
    elif unit == "w":
        # ISO weeks start on Monday; 1970-01-01 was a Thursday.
        epoch = days.astype(np.int64)
        monday = epoch - (epoch + 3) % 7
        start = (monday - (monday // 7 % count) * 7).astype("datetime64[D]")
    elif unit == "mo":
        months = days.astype("datetime64[M]").astype(np.int64)
        start = (months - months % count).astype("datetime64[M]").astype("datetime64[D]")
    else:
        years = days.astype("datetime64[Y]").astype(np.int64)
        start = (years - years % count).astype("datetime64[Y]").astype("datetime64[D]")
    return local_midnight(calendar_id, start.astype("datetime64[D]"))


def period_end(calendar_id: str, timeframe: str, start: int) -> int:
    """The instant the daily-or-longer period starting at ``start`` ends."""
    return int(period_ends(calendar_id, timeframe, np.array([start], dtype=np.int64))[0])


def period_ends(calendar_id: str, timeframe: str, starts: np.ndarray) -> np.ndarray:
    """``period_end`` of many period starts at once (a weekly chart's 2,000 periods: one pandas call, not 2,000)."""
    timeframe = normalize_timeframe(timeframe)
    count = int(timeframe.rstrip("dwmoy"))
    unit = timeframe[len(str(count)):]
    days = trading_day(calendar_id, starts)
    if unit == "d":
        nxt = days + np.timedelta64(count, "D")
    elif unit == "w":
        nxt = days + np.timedelta64(7 * count, "D")
    elif unit == "mo":
        nxt = (days.astype("datetime64[M]") + np.timedelta64(count, "M")).astype("datetime64[D]")
    else:
        nxt = (days.astype("datetime64[Y]") + np.timedelta64(count, "Y")).astype("datetime64[D]")
    cid = canonical(calendar_id)
    if cid == CONTINUOUS:
        return nxt.astype("datetime64[ns]").astype(np.int64)
    if _rule_spec(cid) is not None:
        return local_midnight(cid, nxt)
    # The period closes at the last session close before the next period starts.
    sessions, _o, closes, _bs, _be = _schedule(cid)
    index = np.searchsorted(sessions, nxt) - 1
    inside = (index >= 0) & (sessions[np.maximum(index, 0)] >= days)
    ends = np.empty(len(days), dtype=np.int64)
    ends[inside] = closes[index[inside]]
    if not inside.all():
        ends[~inside] = local_midnight(calendar_id, nxt[~inside])
    return ends
