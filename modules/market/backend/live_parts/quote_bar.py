"""Intraday temporary forming-bar driver backed by a live/delayed quote source.

Used strictly when a series' authoritative deep history source has no live bar stream
(e.g. A-shares Sina/Baostock + Tencent quotes, US Alpaca + live/delayed quotes, TW Fugle + Fugle quotes).

Hard invariants:
- NEVER writes to ``market.store`` (authoritative history remains strictly single-source).
- NEVER emits ``append`` (closed bars arrive only from the history source's poll/fill).
- Only updates the in-memory forming bar (``session._update``) for the currently open trading bar
  slot strictly newer than ``session.last_closed``.
"""

from __future__ import annotations

import math

import numpy as np

from vocabulary.identity import timeframe_nanoseconds

from .. import bars, calendars
from ..common import DAY_NS, NS, now_ns
from .common import _row_columns


def can_drive_from_quotes(session) -> bool:
    """True when ``session`` can drive its forming intraday bar from a ranked quote source."""
    plan = session.plan
    if plan.source_id is None or plan.source_id.startswith("import:"):
        return False
    if session.series.priceBasis != "last":
        return False
    if getattr(session.market, "quotes", None) is None:
        return False
    ranked = session.market.registry.rank(session.instrument, "quotes", history=False)
    return bool(ranked)


def _slot_for_timestamp(calendar_id: str, target: str, session_scope: str, ts_ns: int) -> tuple[int, int] | None:
    """Return ``(open_ns, close_ns)`` if ``ts_ns`` falls inside an open trading slot, else ``None``."""
    step = timeframe_nanoseconds(target)
    if bars.is_intraday(target):
        if step is None:
            return None
        if calendars.canonical(calendar_id) == calendars.CONTINUOUS:
            start = ts_ns - (ts_ns % step)
            return start, start + step
        opens, closes = calendars.bar_grid(calendar_id, target, ts_ns - 3 * DAY_NS, ts_ns + step + 1, session_scope)
        if not len(opens):
            return None
        idx = int(np.searchsorted(opens, ts_ns, "right") - 1)
        if idx < 0:
            return None
        o_ns, c_ns = int(opens[idx]), int(closes[idx])
        if o_ns <= ts_ns < c_ns:
            return o_ns, c_ns
        return None
    if target == "1d":
        if calendars.canonical(calendar_id) == calendars.CONTINUOUS:
            start = ts_ns - (ts_ns % DAY_NS)
            return start, start + DAY_NS
        opens, closes = calendars.bar_grid(calendar_id, "1d", ts_ns - 3 * DAY_NS, ts_ns + DAY_NS + 1, session_scope)
        if not len(opens):
            return None
        idx = int(np.searchsorted(opens, ts_ns, "right") - 1)
        if idx < 0:
            return None
        o_ns, c_ns = int(opens[idx]), int(closes[idx])
        if o_ns <= ts_ns < c_ns:
            return o_ns, c_ns
        return None
    # Higher non-daily timeframes (1w/1mo): only accept when ts_ns lies within an open daily session.
    daily_slot = _slot_for_timestamp(calendar_id, "1d", session_scope, ts_ns)
    if daily_slot is None:
        return None
    start = int(calendars.period_starts(calendar_id, target, np.asarray([ts_ns], dtype=np.int64))[0])
    end = calendars.period_end(calendar_id, target, start)
    return (start, end) if start <= ts_ns < end else None


class QuoteBarDriver:
    """Listens to ``market.quotes.feed(...)`` and updates a history-only ``SeriesSession``'s forming bar."""

    def __init__(self, session):
        self.session = session
        self._feed = None
        self._bar: dict | None = None
        self._started = False

    def start(self) -> bool:
        if self._started or not can_drive_from_quotes(self.session):
            return False
        quotes = self.session.market.quotes
        self._feed = quotes.feed(self.session.instrument, self.session.environment)
        self._started = True
        self._feed.attach(self)
        if self._feed.quote is not None:
            self._apply_quote(self._feed.quote)
        return True

    def stop(self) -> None:
        if self._feed is not None:
            self._feed.detach(self)
            self._feed = None
        self._started = False
        self._bar = None

    def reconcile(self, last_closed: int | None) -> None:
        """Drop any temporary forming bar once authoritative history covers or passes its open timestamp."""
        if last_closed is None or self._bar is None:
            return
        if int(self._bar["time"]) <= last_closed:
            self._bar = None
            if self.session.forming is not None and int(self.session.forming["time"]) <= last_closed:
                self.session.forming = None

    def changed(self, instrument_id: str) -> None:
        """Callback invoked by ``quotes.Feed.set()`` whenever a new quote arrives."""
        if not self._started or self._feed is None:
            return
        quote = self._feed.quote
        if quote is not None:
            self._apply_quote(quote)

    def _apply_quote(self, quote: dict) -> None:
        raw_px = quote.get("price") if quote.get("price") is not None else quote.get("last")
        if raw_px in (None, ""):
            return
        try:
            price = float(raw_px)
        except (TypeError, ValueError):
            return
        if not math.isfinite(price) or price <= 0:
            return
        now = now_ns()
        raw_as_of = quote.get("asOf")
        try:
            ts = int(raw_as_of) if raw_as_of not in (None, "") else now
        except (TypeError, ValueError):
            ts = now
        delayed = bool(quote.get("delayed"))
        session = self.session
        cal_id = session.instrument["calendarId"]
        slot = _slot_for_timestamp(cal_id, session.target, session.series.sessionScope, ts)
        if slot is None:
            return
        slot_open, slot_close = slot
        # Never build a forming bar for an already-closed historical bar or an expired non-delayed slot.
        if session.last_closed is not None and slot_open <= session.last_closed:
            return
        if not delayed and now >= slot_close:
            return
        if delayed and now - ts > 2 * 3600 * NS:
            return

        if self._bar is None or self._bar["time"] != slot_open:
            self._bar = {
                "time": slot_open,
                "close_time": slot_close,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": 0.0,
            }
        else:
            self._bar["high"] = max(self._bar["high"], price)
            self._bar["low"] = min(self._bar["low"], price)
            self._bar["close"] = price

        session.set_status("delayed" if delayed else "live")
        session._update(_row_columns(self._bar))
