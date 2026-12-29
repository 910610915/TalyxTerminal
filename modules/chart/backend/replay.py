"""Bar replay on one chart: the chart's window up to a chosen bar, then one bar at
a time on request.

A replay has its own feed over a copy of the chart's window, so its indicator instances are its
own (they compute the history before the chosen bar in full, then step bar by bar as in real
time) and the live ones, alerts included, keep running untouched. Heikin Ashi and brick types
project the replayed bars as they come. Stopping drops the replay's feed and instances.
"""
from __future__ import annotations

import asyncio
import uuid
from bisect import bisect_left, bisect_right
from typing import Any

from .feeds import ALL_COLUMNS, Feed, ProjectedFeed
from .wire import MAX_WINDOW


def _bar_end(open_ms: int, close_ms: int) -> int:
    return (close_ms - 1) if close_ms > open_ms else open_ms


def synthesize_developing_bar(htf_open: int, htf_close: int, clock_ms: int, sub_all: dict) -> dict | None:
    """Synthesize a higher-timeframe developing bar from lower-timeframe closed bars with end <= ``clock_ms``.

    Never reads future sub-bars or the higher-timeframe bar's own future OHLCV.
    Sets ``closeTime = min(htf_close, clock_ms + 1)`` so downstream consumers can derive the exact
    effective observation cutoff without altering the replay stream schema.
    """
    sub_times = sub_all.get("time") or []
    if not sub_times:
        return None
    sub_closes = sub_all.get("closeTime") or []
    start = bisect_left(sub_times, htf_open)
    picked: list[int] = []
    for idx in range(start, len(sub_times)):
        t_open = sub_times[idx]
        if t_open >= htf_close or t_open > clock_ms:
            break
        t_close = sub_closes[idx] if idx < len(sub_closes) else t_open
        if _bar_end(t_open, t_close) <= clock_ms:
            picked.append(idx)
    if not picked:
        return None
    opens = sub_all["open"]
    highs = sub_all["high"]
    lows = sub_all["low"]
    closes = sub_all["close"]
    vols = sub_all.get("volume") or []
    buys = sub_all.get("buyVolume") or []
    sells = sub_all.get("sellVolume") or []
    deltas = sub_all.get("delta") or []

    first = picked[0]
    last = picked[-1]
    vol_vals = [vols[i] for i in picked if i < len(vols) and vols[i] is not None]
    buy_vals = [buys[i] for i in picked if i < len(buys) and buys[i] is not None]
    sell_vals = [sells[i] for i in picked if i < len(sells) and sells[i] is not None]
    delta_vals = [deltas[i] for i in picked if i < len(deltas) and deltas[i] is not None]

    buy_sum = sum(buy_vals) if buy_vals else None
    sell_sum = sum(sell_vals) if sell_vals else None
    if delta_vals:
        delta_sum: float | None = sum(delta_vals)
    elif buy_sum is not None and sell_sum is not None:
        delta_sum = buy_sum - sell_sum
    else:
        delta_sum = None

    effective_close = min(htf_close, clock_ms + 1) if htf_close > htf_open else clock_ms + 1
    return {
        "time": htf_open,
        "closeTime": effective_close,
        "open": opens[first],
        "high": max(highs[i] for i in picked),
        "low": min(lows[i] for i in picked),
        "close": closes[last],
        "volume": sum(vol_vals) if vol_vals else None,
        "buyVolume": buy_sum,
        "sellVolume": sell_sum,
        "delta": delta_sum,
    }


def _closed_count_at(times: list[int], closes: list[int], clock_ms: int) -> int:
    """Number of leading bars whose bar end ``<= clock_ms``."""
    count = bisect_right(times, clock_ms)
    while count > 0:
        idx = count - 1
        t_open = times[idx]
        t_close = closes[idx] if idx < len(closes) else t_open
        if _bar_end(t_open, t_close) <= clock_ms:
            break
        count -= 1
    return count


class ReplayFeed:
    """A raw feed's closed bars up to the replay's position; ``step`` or ``advance_to`` reveals the next ones."""
    projected = False
    replay = True

    def __init__(
        self,
        base: Feed,
        at: int,
        *,
        clock_ms: int | None = None,
        sub_source: ReplayFeed | None = None,
    ):
        self.base = base
        self.hub = getattr(base, "hub", None)
        self.at = at if clock_ms is None else clock_ms
        self.key = f"replay:{uuid.uuid4().hex[:12]}:{base.key}"
        self.instrument, self.series, self.syminfo = base.instrument, base.series, dict(base.syminfo)
        self.price_format = base.price_format
        total = len(base.columns["time"])
        self.all: dict[str, list[Any]] = {
            name: list(base.columns[name]) if name in base.columns else [None] * total
            for name in ALL_COLUMNS
        }
        self.forming: dict | None = None
        self.forming_seq = 0
        self.columns: dict[str, list[Any]]

        if clock_ms is None:
            self.shown = max(1, bisect_right(self.all["time"], at)) if total else 0
            self.columns = {name: values[:self.shown] for name, values in self.all.items()}
            if self.columns["time"]:
                anchor_end = _bar_end(self.columns["time"][-1], self.columns["closeTime"][-1])
                if anchor_end > self.at:
                    self.at = anchor_end
        else:
            self.shown = _closed_count_at(self.all["time"], self.all["closeTime"], clock_ms)
            self.columns = {name: values[:self.shown] for name, values in self.all.items()}
            self._refresh_forming(clock_ms, sub_source)
            if sub_source is None and self.columns["time"]:
                self.at = _bar_end(self.columns["time"][-1], self.columns["closeTime"][-1])

        self.status = None
        self.realtime = True
        self.cap = getattr(base, "cap", MAX_WINDOW)
        self.has_more_before = getattr(base, "has_more_before", False)
        self.has_more_after = getattr(base, "has_more_after", False)
        self.limit_reached = getattr(base, "limit_reached", False)
        self.revision = int(getattr(base, "revision", 0))
        self.listeners: list = []
        self.users = 0
        self.ready = asyncio.Event()
        self.ready.set()
        self.whole = asyncio.Event()  # the base's window when the replay started
        if base.whole.is_set():
            self.whole.set()

    def _refresh_forming(self, clock_ms: int, sub_source: ReplayFeed | None) -> bool:
        """Update ``self.forming`` from ``sub_source`` for the bar spanning ``clock_ms``; returns True if changed."""
        prev = self.forming
        if sub_source is None or self.shown >= len(self.all["time"]):
            self.forming = None
            return prev is not None
        next_open = self.all["time"][self.shown]
        next_close = self.all["closeTime"][self.shown]
        if next_open <= clock_ms:
            self.forming = synthesize_developing_bar(next_open, next_close, clock_ms, sub_source.all)
        else:
            self.forming = None
        if self.forming != prev:
            if self.forming is not None:
                self.forming_seq += 1
            return True
        return False

    @property
    def raw(self) -> ReplayFeed:
        return self

    async def wait_ready(self) -> bool:
        return True

    def peek_next_open(self) -> int | None:
        """Open timestamp of the first bar to be revealed by the next ``step()``, or ``None`` at end."""
        if self.shown >= len(self.all["time"]):
            return None
        return self.all["time"][self.shown]

    def peek_step_at(self, count: int) -> int | None:
        """Compute the next replay ``at`` timestamp after stepping ``count`` bars, without mutating state."""
        actual = min(count, len(self.all["time"]) - self.shown)
        if actual <= 0:
            return None
        idx = self.shown + actual - 1
        stepped_at = _bar_end(self.all["time"][idx], self.all["closeTime"][idx])
        return max(self.at, stepped_at)

    def _trim_shown(self) -> int:
        """Keep the visible replay window bounded to ``self.cap`` by left-trimming old bars."""
        drop = len(self.columns["time"]) - self.cap
        if drop > 0:
            for name in ALL_COLUMNS:
                del self.columns[name][:drop]
                del self.all[name][:drop]
            self.shown = max(0, self.shown - drop)
            self.has_more_before = True
            return drop
        return 0

    def step(self, count: int) -> int:
        count = min(count, len(self.all["time"]) - self.shown)
        if count:
            self.forming = None
            for name, values in self.all.items():
                self.columns[name].extend(values[self.shown:self.shown + count])
            self.shown += count
            dropped = self._trim_shown()
            stepped_at = _bar_end(self.columns["time"][-1], self.columns["closeTime"][-1])
            if stepped_at > self.at:
                self.at = stepped_at
            if dropped > 0 and (self.cap != MAX_WINDOW or count >= self.cap):
                for listener in list(self.listeners):
                    listener.on_replaced(self)
            else:
                emitted = min(count, len(self.columns["time"]))
                for listener in list(self.listeners):
                    listener.on_appended(self, emitted)
        return count

    def advance_to(self, clock_ms: int, sub_source: ReplayFeed | None = None) -> int:
        """Advance this follower replay feed to ``clock_ms``: close any bars whose end <= ``clock_ms``
        and synthesize the developing bar from ``sub_source`` without leaking future closes."""
        target_shown = _closed_count_at(self.all["time"], self.all["closeTime"], clock_ms)
        count = max(0, target_shown - self.shown)
        if clock_ms > self.at:
            self.at = clock_ms
        if count:
            self.forming = None
            for name, values in self.all.items():
                self.columns[name].extend(values[self.shown:self.shown + count])
            self.shown += count
            dropped = self._trim_shown()
            if dropped > 0 and (self.cap != MAX_WINDOW or count >= self.cap):
                for listener in list(self.listeners):
                    listener.on_replaced(self)
            else:
                emitted = min(count, len(self.columns["time"]))
                for listener in list(self.listeners):
                    listener.on_appended(self, emitted)
        forming_changed = self._refresh_forming(self.at, sub_source)
        if forming_changed and self.forming is not None:
            for listener in list(self.listeners):
                listener.on_forming(self)
        return count

    def append_future(self, newer_columns: dict, has_more_after: bool) -> int:
        """Append additional future unrevealed bars into ``self.all`` for continuous deep-history replay."""
        new_times = newer_columns.get("time") or []
        last = self.all["time"][-1] if self.all["time"] else -1
        keep = [idx for idx, t_val in enumerate(new_times) if t_val > last]
        if keep:
            for name in ALL_COLUMNS:
                src = newer_columns.get(name)
                if src is not None:
                    self.all[name].extend(src[idx] for idx in keep)
                else:
                    self.all[name].extend([None] * len(keep))
        self.has_more_after = has_more_after
        return len(keep)

    def prepend_history(self, older_columns: dict) -> int:
        """Prepend newly backfilled historical bars strictly older than ``self.all["time"][0]``."""
        old_times = older_columns.get("time") or []
        if not old_times:
            return 0
        if self.all["time"]:
            first = self.all["time"][0]
            take = bisect_left(old_times, first)
        else:
            take = len(old_times)
        if take <= 0:
            return 0
        for name in ALL_COLUMNS:
            src = older_columns.get(name)
            prefix = list(src[:take]) if src is not None else [None] * take
            self.all[name][:0] = prefix
            self.columns[name][:0] = list(prefix)
        self.shown += take
        self.has_more_before = getattr(self.base, "has_more_before", False)
        self.limit_reached = getattr(self.base, "limit_reached", False)
        for listener in list(self.listeners):
            listener.on_replaced(self)
        return take


class Replay:
    """The replay's feed as the chart shows it (projected for Heikin Ashi and brick types)."""

    def __init__(
        self,
        base: Feed,
        at: int,
        chart_type: str,
        projection: dict | None,
        *,
        clock_ms: int | None = None,
        sub_source: ReplayFeed | None = None,
    ):
        self.raw = ReplayFeed(base, at, clock_ms=clock_ms, sub_source=sub_source)
        self.feed = self.raw
        if projection is not None:
            self.feed = ProjectedFeed(None, self.raw.key + f"|{chart_type}", self.raw, chart_type, projection)

    async def open(self) -> None:
        if self.feed is not self.raw:
            await self.feed.open()

    def close(self) -> None:
        if self.feed is not self.raw:
            self.raw.listeners.remove(self.feed)
