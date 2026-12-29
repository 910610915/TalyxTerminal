"""Market's derived series read with request.security, in TradingView's spelling.

A script asks for ``request.security(syminfo.tickerid + "_OI", ...)``: the suffix names a Market
series of the symbol before it. ``SUFFIXES`` (point series) and ``PRICE_SUFFIXES`` (the
contract's mark and index price bars, read like any bars) are the whole table (the indicator
authoring doc repeats it). Market's session for such a series sends its stored points (a replace, then an
append per new point, the same rows a read gives later) and the latest live observation
(``update``). ``PointsFeed`` turns them into bars of the script's timeframe on Market's bar grid:
a bar's open is the value carried in from before it unless a point sits at its open, then its
points; a bar with no point is flat at the carried value. Closed bars come from stored points
only, so a bar that closed live equals a later recompute (when the point reached Chart before
its bar closed); the forming bar adds the live observation (open interest).
"""
from __future__ import annotations

import asyncio
import logging
import math
from bisect import bisect_left
from collections.abc import Callable

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import (
    DERIVED_IDENTIFIER,
    MarketInstrument,
    derived_value_series,
    market_data_series,
)

from .marketdata import Market, now_ms
from .wire import DEFAULT_WINDOW

# suffix: (Market capability, value column, whether the live observation shows on the forming bar)
SUFFIXES = {
    "_OI": ("open_interest", "value", True),
    "_FR": ("funding_rate", "rate", False),
    "_LSAR": ("long_short_account_ratio", "ratio", False),
    "_TTAR": ("top_trader_account_ratio", "ratio", False),
    "_TTPR": ("top_trader_position_ratio", "ratio", False),
    "_TVR": ("taker_volume", "ratio", False),
}
PRICE_SUFFIXES = {"_MARK": "mark", "_INDEX": "index"}  # suffix: the bars' price basis
DAY = 86_400_000
MAX_POINT_PAGES = 10  # backfill up to 10 pages (~100k points) for coarse timeframes
LOG = logging.getLogger(__name__)


def parse_derived_suffix(suffix: str) -> tuple[str, str] | None:
    """Parse ``@<provider>/<key>`` into ``(provider, key)``, or ``None`` if invalid."""
    if not isinstance(suffix, str) or not suffix.startswith("@"):
        return None
    body = suffix[1:]
    provider, sep, key = body.partition("/")
    if not sep or "/" in key:
        return None
    if not DERIVED_IDENTIFIER.fullmatch(provider) or not DERIVED_IDENTIFIER.fullmatch(key):
        return None
    return provider, key


def parse_derived_id(value: str) -> tuple[str, str] | None:
    """Parse ``<provider>:<key>`` (Chart indicator id for ``source='derived'``) into ``(provider, key)``."""
    if not isinstance(value, str):
        return None
    provider, sep, key = value.partition(":")
    if not sep or ":" in key:
        return None
    if not DERIVED_IDENTIFIER.fullmatch(provider) or not DERIVED_IDENTIFIER.fullmatch(key):
        return None
    return provider, key


def _capability_label(capability: str, *, provider: str | None = None, key: str | None = None) -> str:
    labels = {
        "open_interest": t("open interest"),
        "funding_rate": t("funding rate"),
        "long_short_account_ratio": t("long/short account ratio"),
        "top_trader_account_ratio": t("top trader account ratio"),
        "top_trader_position_ratio": t("top trader position ratio"),
        "taker_volume": t("taker buy/sell volume ratio"),
    }
    if capability in labels:
        return labels[capability]
    if capability == "derived_value" and provider and key:
        return f"{provider}:{key}"
    return capability


def suffix_label(suffix: str) -> str:
    """Human-readable label for a built-in derived suffix (``_OI``, ``_FR``, ``_MARK``, ``_INDEX``, ``_LSAR``, ...)."""
    if suffix == "_MARK":
        return t("mark price")
    if suffix == "_INDEX":
        return t("index price")
    if suffix in SUFFIXES:
        return _capability_label(SUFFIXES[suffix][0])
    return suffix


def derived_of(symbol: str) -> tuple[str, str] | None:
    """Return ``(base_symbol, suffix)`` for ``_OI``/``_FR``/``_MARK``/``_INDEX`` or ``@<provider>/<key>``."""
    if "@" in symbol:
        base, _, tail = symbol.rpartition("@")
        suffix = f"@{tail}"
        if parse_derived_suffix(suffix) is not None:
            return base, suffix
        return None
    for suffix in (*SUFFIXES, *PRICE_SUFFIXES):
        if symbol.endswith(suffix):
            return symbol[:-len(suffix)], suffix
    return None


class PointsFeed:
    """Bars of one timeframe from a Market point series; listeners as for ``feeds.Feed``
    (``on_replaced``, ``on_appended``, ``on_forming``). ``failed`` hears why the series stopped."""

    status = None  # failures go to ``failed``

    def __init__(self, market: Market, instrument: dict, suffix: str, timeframe: str,
                 failed: Callable[[str], None], *, derived_timeframe: str | None = None,
                 start_ms: int | None = None, end_ms: int | None = None):
        parsed = parse_derived_suffix(suffix)
        self.market, self.instrument, self.failed = market, instrument, failed
        self.start_ms = start_ms
        self.end_ms = end_ms
        if parsed is not None:
            provider, key = parsed
            self.column = "value"
            self.observes = True
            self.series = derived_value_series(
                MarketInstrument.from_wire(instrument),
                provider,
                key,
                timeframe=derived_timeframe,
            ).to_dict()
        else:
            capability, self.column, self.observes = SUFFIXES[suffix]
            self.series = market_data_series(MarketInstrument.from_wire(instrument), capability).to_dict()
        self.grid_series = market.default_series(instrument, timeframe)
        self.length = (timeframe_nanoseconds(timeframe) or 31 * DAY * 1_000_000) // 1_000_000
        self.times: list[int] = []  # stored points, ms
        self.values: list[float] = []
        self.observed: tuple[int, float] | None = None
        self.opens: list[int] = []  # Market's bar grid from the window's start
        self.opens_from = 0
        self.closes: list[int] = []
        self.next = 0  # grid index of the first bar not closed yet
        self.columns = {name: [] for name in ("time", "closeTime", "open", "high", "low", "close", "volume")}
        self.forming: dict | None = None
        self.listeners: list = []
        self.ready = asyncio.Event()
        self.subscription = None
        self.task: asyncio.Task | None = None
        self.timer: asyncio.TimerHandle | None = None
        self.lock = asyncio.Lock()  # Market's items and the closing timer take turns

    async def open(self) -> None:
        if self.end_ms is not None:
            await self.guarded(self._load_bounded())
            return
        self.subscription = await self.market.subscribe(self.instrument, self.series, DEFAULT_WINDOW)
        self.task = asyncio.create_task(self.run())

    async def _load_bounded(self) -> None:
        """Load stored points bounded to ``[start_ms, end_ms]`` without opening a live ``market.session``."""
        assert self.end_ms is not None
        self.times, self.values = [], []
        before = self.end_ms + 1
        target_start = self.start_ms if self.start_ms is not None else self.end_ms - min(365 * DAY, DEFAULT_WINDOW * self.length)
        for _ in range(MAX_POINT_PAGES):
            try:
                page = await self.market.older(self.instrument, self.series, before, DEFAULT_WINDOW)
            except ContractError as error:
                if not self.times:
                    self.failed(error.message)
                    return
                break
            cols = page.get("columns") or {}
            raw_times = cols.get("time") or []
            if not raw_times:
                break
            older_times: list[int] = []
            older_values: list[float] = []
            for raw_time, raw_val in zip(raw_times, cols.get(self.column) or [], strict=False):
                ms = int(raw_time) // 1_000_000
                if raw_val is not None and ms < before and (not older_times or ms > older_times[-1]):
                    fval = float(raw_val)
                    if math.isfinite(fval):
                        older_times.append(ms)
                        older_values.append(fval)
            if not older_times:
                break
            self.times[:0] = older_times
            self.values[:0] = older_values
            before = older_times[0]
            if before <= target_start or not page.get("hasMoreBefore"):
                break
        if not self.times:
            self.failed(t(
                "Market returned no historical {series} points for {symbol}",
                series=_capability_label(
                    self.series["capability"],
                    provider=self.series.get("provider"),
                    key=self.series.get("key"),
                ),
                symbol=self.instrument["displaySymbol"],
            ))
            return
        await self.rebuild()

    async def run(self) -> None:
        try:
            async for delivered in self.subscription:
                await self.guarded(self.take(delivered))
        except ContractError as error:  # Market ended the subscription with its reason
            self.failed(error.message)

    async def tick(self) -> None:
        await self.guarded(self.advance())

    async def guarded(self, work) -> None:
        async with self.lock:
            try:
                await work
            except Exception as error:  # noqa: BLE001 -- the scripts reading the series say why
                LOG.exception("Derived series %s stopped", self.series["seriesId"])
                self.failed(str(error))

    async def take(self, item: dict) -> None:
        if item["type"] == "status" and item["state"] == "failed":
            self.failed(item["problem"]["message"] if item["problem"] else t("Market stopped the series"))
        elif item["type"] == "replace":
            page = item["page"]
            self.times, self.values = [], []
            self.add(page["columns"])
            if not self.times and page["fill"]["state"] != "filling":
                problem = page["fill"]["problem"]
                self.failed(problem["message"] if problem else t(
                    "Market returned no historical {series} points for {symbol}",
                    series=_capability_label(
                        self.series["capability"],
                        provider=self.series.get("provider"),
                        key=self.series.get("key"),
                    ),
                    symbol=self.instrument["displaySymbol"],
                ))
                return
            if self.times and page.get("hasMoreBefore") and self.length >= 3_600_000:
                await self._backfill_points()
            await self.rebuild()
        elif item["type"] == "append":
            self.add(item["columns"])
            await self.advance()
        elif item["type"] == "update":  # funding's (a predicted rate) only tells the time
            if self.observes and item["row"].get(self.column) is not None:
                fval = float(item["row"][self.column])
                if math.isfinite(fval):
                    self.observed = (int(item["row"]["time"]) // 1_000_000, fval)
            await self.advance()

    async def _backfill_points(self) -> None:
        """Extend dense point series (e.g. 5m OI) further back for hourly/daily/weekly charts."""
        target_start = now_ms() - min(365 * DAY, DEFAULT_WINDOW * self.length)
        for _ in range(MAX_POINT_PAGES):
            if not self.times or self.times[0] <= target_start:
                break
            try:
                page = await self.market.older(self.instrument, self.series, self.times[0], DEFAULT_WINDOW)
            except ContractError:
                break
            cols = page.get("columns") or {}
            raw_times = cols.get("time") or []
            if not raw_times:
                break
            older_times: list[int] = []
            older_values: list[float] = []
            first = self.times[0]
            for raw_time, raw_val in zip(raw_times, cols.get(self.column) or [], strict=True):
                ms = int(raw_time) // 1_000_000
                if raw_val is not None and ms < first and (not older_times or ms > older_times[-1]):
                    fval = float(raw_val)
                    if math.isfinite(fval):
                        older_times.append(ms)
                        older_values.append(fval)
            if not older_times:
                break
            self.times[:0] = older_times
            self.values[:0] = older_values
            if not page.get("hasMoreBefore"):
                break

    def add(self, columns: dict) -> None:
        if not columns["time"]:
            return  # Market's empty page names no value column
        for time, value in zip(columns["time"], columns[self.column], strict=True):
            time = int(time) // 1_000_000
            if value is not None and (not self.times or time > self.times[-1]):
                fval = float(value)
                if math.isfinite(fval):
                    self.times.append(time)
                    self.values.append(fval)

    # ── bars ──

    async def grid_through(self, time: int) -> None:
        """Market's bars from the window's start until one closes after ``time``."""
        while not self.closes or self.closes[-1] <= time:
            start = self.closes[-1] if self.closes else self.opens_from
            end = start + min(366 * DAY, max(DAY, self.length * 2_000))
            opens, closes, _covered = await self.market.bar_times(self.instrument, self.grid_series, start, end)
            if not opens:
                raise LookupError(f"Market's calendar has no bars after {start}")
            self.opens += opens
            self.closes += closes

    def bar(self, index: int, live: bool) -> dict | None:
        opens, closes = self.opens[index], self.closes[index]
        first, end = bisect_left(self.times, opens), bisect_left(self.times, closes)
        values = self.values[first:end]
        if first > 0 and (not values or self.times[first] > opens):
            values = [self.values[first - 1], *values]
        if live and self.observed is not None and opens <= self.observed[0] < closes:
            values.append(self.observed[1])
        if not values:
            return None
        return {"time": opens, "closeTime": closes, "open": values[0], "high": max(values), "low": min(values),
                "close": values[-1], "volume": None}

    async def rebuild(self) -> None:
        cutoff = self.end_ms if self.end_ms is not None else now_ms()
        self.opens, self.closes = [], []
        self.columns = {name: [] for name in self.columns}
        if not self.times:
            self.next, self.forming = 0, None
        else:
            default_start = self.start_ms if self.start_ms is not None else (cutoff - DEFAULT_WINDOW * self.length)
            self.opens_from = max(self.times[0], default_start) - self.length
            await self.grid_through(cutoff)
            self.next = 0
            self.close_through(cutoff)
            self.forming = None if self.end_ms is not None else self.bar(self.next, True)
        if self.times:
            self.ready.set()
        self.notify("on_replaced")
        if self.end_ms is None:
            self.schedule()

    async def advance(self) -> None:
        if not self.opens:
            await self.rebuild()
            return
        now = now_ms()
        await self.grid_through(now)
        count = self.close_through(now)
        if count:
            self.notify("on_appended", count)
        self.forming = self.bar(self.next, True)
        self.notify("on_forming")
        self.schedule()

    def close_through(self, now: int) -> int:
        start = len(self.columns["time"])
        while self.closes[self.next] <= now:
            bar = self.bar(self.next, False)
            if bar is not None:
                for name, value in bar.items():
                    self.columns[name].append(value)
            self.next += 1
        return len(self.columns["time"]) - start

    def schedule(self) -> None:
        """The forming bar closes on time, whether or not Market sends anything then."""
        if self.timer is not None:
            self.timer.cancel()
        if self.opens:
            delay = max(0.0, (self.closes[self.next] - now_ms()) / 1000)
            self.timer = asyncio.get_running_loop().call_later(delay, lambda: asyncio.ensure_future(self.tick()))

    def notify(self, event: str, *args) -> None:
        for listener in list(self.listeners):
            getattr(listener, event)(self, *args)

    async def close(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        if self.task is not None:
            self.task.cancel()
        if self.subscription is not None:
            await self.subscription.close()
