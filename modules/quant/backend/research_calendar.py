"""Market's trading calendar as the research data needs it: verified sessions, annual counts, and bar clocks."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.trading_day import trading_day_start_utc

from ..native.market_facts import trading_segments
from .materials import plain


def require_clocks(info, bars, additional=()):
    """Execution requires frozen Market sessions. Archived report reads never call this."""
    ids = {item.get("calendarId") for item in info["instruments"]} | set(additional)
    clocks = info.get("calendars") or {}
    required = {"openAt", "closeAt", "knownAt", "sessionDate"}
    if (not ids or any(not clocks.get(cal, {}).get("sessions") for cal in ids)
            or (not bars.empty and not required.issubset(bars.columns))
            or (info["timeframe"] != "1d" and (not info.get("dailyAnnualization")
                                                or any("breaks" not in clocks[cal] for cal in ids)))):
        raise ContractError("unavailable", t("This historical freeze lacks the metadata required to rerun."))
    return clocks


async def trading_sessions(ctx, calendar_id, start, end, *, listing_days=0, intraday=False, include_next=False):
    """Freeze verified daily sessions once per calendar, including real opens and half days."""
    first = date.fromisoformat(start[:10])
    last = date.fromisoformat(end[:10]) if end else datetime.now(UTC).date()
    if len(start) != 10:
        first -= timedelta(days=1)
    if not end or len(end) != 10:
        last += timedelta(days=2)
    if last < first:
        raise ContractError("invalid_input", t("The end date precedes the start date."))
    if intraday:
        # A full preceding year lets short intraday windows use genuine session counts.
        first -= timedelta(days=365)
    if listing_days:
        buffer_days = max(listing_days * 2 + 20, int(listing_days * 1.7) + 25)
        first = min(first, date.fromisoformat(start[:10]) - timedelta(days=buffer_days))
    # Scheduling evidence for expiry and overnight accrual, never additional price coverage.
    if include_next:
        last += timedelta(days=35)
    sessions = {}
    breaks = {}
    clock = None
    while first <= last:
        stop = min(first + timedelta(days=3659), last)
        cursor = None
        count = 0
        while True:
            args = {"calendarId": calendar_id, "startDate": first.isoformat(), "endDate": stop.isoformat(),
                    "limit": 4000}
            if cursor is not None:
                args["cursor"] = cursor
            page = plain(await ctx.call("market.calendar.sessions", args))
            if not page["timezone"] or page["evidence"] != "verified":
                raise ContractError("unavailable", t("Market has no verified calendar for {calendar_id} in this interval.",
                                                     calendar_id=calendar_id))
            current = {"timezone": page["timezone"], "dayStart": page.get("dayStart") or "00:00"}
            if clock is not None and clock != current:
                raise ContractError("conflict", t("The trading calendar changed between pages."))
            clock = current
            for row in page["sessions"]:
                day = row["date"]
                if day in sessions or not first.isoformat() <= day <= stop.isoformat():
                    raise ContractError("conflict", t("Market returned a duplicate or out-of-range trading day."))
                sessions[day] = [int(datetime.fromisoformat(row[k]).timestamp() * 1000) for k in ("open", "close")]
                if row.get("breaks"):
                    breaks[day] = [[int(datetime.fromisoformat(b[k]).timestamp() * 1000) for k in ("start", "end")]
                                   for b in row["breaks"]]
            count += len(page["sessions"])
            cursor = page["nextCursor"]
            if cursor is None:
                break
            if not page["sessions"] or cursor != str(count):
                raise ContractError("conflict", t("Market returned an invalid trading calendar cursor."))
        first = stop + timedelta(days=1)
    return {**clock, "sessions": sessions, "breaks": breaks}


def annual_counts(clocks, timeframe, last):
    """Count the annual union of actual trading dates and scheduled bar openings."""
    since = (date.fromisoformat(last) - timedelta(days=365)).isoformat()
    step = pd.Timedelta(timeframe).value // 1_000_000
    days = set()
    bars = set()
    count = 0
    for clock in clocks:
        for day, start, end in trading_segments(clock):
            if since < day <= last:
                days.add(day)
                openings = range(start, end, step)
                if len(clocks) == 1:
                    count += len(openings)
                else:
                    bars.update(openings)
    if not days:
        raise ContractError("unavailable", t("Market's calendar lists no bars in the selected range."))
    return len(days), count + len(bars)


def availability_ms(raw, closes):
    """Both Market's closeTime and an explicit release are lower bounds on availability."""
    known = np.maximum(closes, -(-raw["closeTime"].astype("int64") // 1_000_000))
    if "knownAt" in raw:
        known = np.maximum(known, -(-raw["knownAt"].astype("int64") // 1_000_000))
    return known


def daily_times(days, clock, instrument_id):
    sessions = clock["sessions"]
    missing = set(days) - sessions.keys()
    if missing:
        raise ContractError("conflict", t("There is no verified trading session on {day}.", day=min(missing)),
                            {"instrumentId": instrument_id})
    return tuple(days.map({key: value[i] for key, value in sessions.items()}) for i in (0, 1))


def window_ns(clock, start, end):
    """Date bounds use trading-day starts. A timestamp must identify an instant."""
    def bound(value, last):
        if len(value) == 10:
            day = date.fromisoformat(value) + timedelta(days=int(last))
            dt = trading_day_start_utc(day, clock["timezone"], clock["dayStart"])
            return int(dt.timestamp()) * 1_000_000_000
        stamp = pd.Timestamp(value)
        if stamp.tzinfo is None:
            raise ContractError("invalid_input", t("Provide a trading date or a timestamp with a timezone."))
        return stamp.value + int(last)

    lower = bound(start, False)
    upper = bound(end, True) if end else None
    if upper is not None and lower >= upper:
        raise ContractError("invalid_input", t("The end date precedes the start date."))
    return lower, upper
