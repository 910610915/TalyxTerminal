"""Live observation sessions: ticker, order book, trades, funding, open interest, and derived_value.

These are the ``session`` stream for capabilities that are not bars. One session per
(series, environment, book depth) — or per physical storage key for ``derived_value`` —
runs the source's live stream and shares it with every consumer: the first item is a
``replace`` (recent trades for ``trades``, stored points for funding/open interest/derived_value,
the latest observation for ticker and book), then ``update`` items carry the newest
observation (a slow reader only gets the latest), and ``append`` items carry new trades
or stored points. Until the source first goes live a stream is ``connecting`` (or
``history_only`` when a ``derived_value`` metric declares ``live == "none"``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import MarketSeries

from . import bars
from .common import DAY_NS, MarketError, now_ns, time_range
from .data import Plan, _default_timeframe
from .live import BACKOFF, CATCH_UP_REQUESTS, FATAL, Consumer, WindowFill
from .routing import in_worker

log = logging.getLogger(__name__)
OBSERVATIONS = {"ticker", "order_book", "trades", "funding_rate", "open_interest", "derived_value"}
KIND = {
    "ticker": "ticker",
    "order_book": "order_book",
    "trades": "trades",
    "funding_rate": "funding_rate",
    "open_interest": "open_interest",
    "derived_value": "derived_value",
}
STORED = {"funding_rate", "open_interest", "derived_value"}
TRADE_COLUMNS = ("time", "price", "amount", "side", "id")
MAX_TRADES = 500


def _poll_step_ns(plan: Plan | None) -> int:
    """Safe polling interval in nanoseconds; guards ``None`` and calendar-variable periods (``1mo``, ``1y``)."""
    if plan is None or not plan.base:
        return DAY_NS
    return timeframe_nanoseconds(plan.base) or DAY_NS


class _AuxBaseConsumer(Consumer):
    """Aux consumer preserving trailing live updates while an async ``_replace`` is queued."""

    def push(self, item: dict) -> None:
        if item["type"] == "update" and any(entry["type"] == "_replace" for entry in self.items):
            if self.items and self.items[-1]["type"] == "update":
                self.items.pop()
            self.items.append(item)
            self.event.set()
            return
        super().push(item)


class AuxConsumer(_AuxBaseConsumer):
    """Trades share timestamps, so appends are passed through as they come."""

    async def next(self) -> dict:
        while True:
            while not self.items:
                self.event.clear()
                await self.event.wait()
            item = self.items.popleft()
            if item["type"] == "_replace":
                return await self.replace(item)
            if item["type"] == "append":
                self.pending_rows = max(0, self.pending_rows - len(item["columns"]["time"]))
            return item


class ProjectedConsumer(_AuxBaseConsumer):
    """Consumer on a shared physical session (asset/global derived_value) that projects subscriber headers."""

    def __init__(self, session, instrument_id: str | None, series_id: str | None):
        super().__init__(session)
        self.instrument_id = instrument_id
        self.series_id = series_id

    async def replace(self, item: dict) -> dict:
        result = await super().replace(item)
        if self.instrument_id is not None or self.series_id is not None:
            page = dict(result["page"])
            if self.instrument_id is not None:
                page["instrumentId"] = self.instrument_id
            if self.series_id is not None:
                page["seriesId"] = self.series_id
            result = {**result, "page": page}
        return result


class AuxSession:
    def __init__(
        self,
        sessions,
        key,
        instrument: dict,
        series: MarketSeries,
        environment: str,
        warmup: int,
        depth: int,
        source_id: str,
        *,
        plan: Plan | None = None,
        live_mode: str = "realtime",
    ):
        self.sessions, self.key = sessions, key
        self.market = sessions.market
        self.instrument, self.series, self.environment = instrument, series, environment
        self.warmup, self.depth, self.source_id = warmup, depth, source_id
        self.plan = plan
        self.storage_key = plan.key if plan is not None else None
        self.live_mode = live_mode
        self.capability = series.capability
        self.consumers: set[Consumer] = set()
        self.latest: dict | None = None
        self.trades: list[dict] = []
        self.state, self.problem, self.since = "connecting", None, now_ns()
        self.task: asyncio.Task | None = None
        self.follower: asyncio.Task | None = None
        self.last_stored: int | None = None
        self.observed = asyncio.Event()
        self._follow_wake = asyncio.Event()
        self.forming = None
        self.window = WindowFill(self)

    # consumers (the interface live.Sessions expects)

    def add(self, *, instrument_id: str | None = None, series_id: str | None = None) -> Consumer:
        # Stored points are passed on once each, as for bars; trades share timestamps.
        if self.capability == "derived_value" or instrument_id is not None or series_id is not None:
            consumer: Consumer = ProjectedConsumer(
                self,
                instrument_id or self.instrument["instrumentId"],
                series_id or self.series.seriesId,
            )
        else:
            consumer = _AuxBaseConsumer(self) if self.capability in STORED else AuxConsumer(self)
        consumer.push({"type": "_replace"})
        consumer.push(self.status_item())
        self.consumers.add(consumer)
        return consumer

    def remove(self, consumer) -> None:
        self.consumers.discard(consumer)
        if not self.consumers:
            self.sessions.session_idle(self)

    def broadcast(self, item: dict) -> None:
        for consumer in tuple(self.consumers):
            consumer.push(item)

    def status_item(self) -> dict:
        return {"type": "status", "state": self.state, "problem": self.problem, "since": str(self.since)}

    def set_status(self, state: str, problem: dict | None = None) -> None:
        if (state, problem) == (self.state, self.problem):
            return
        self.state, self.problem, self.since = state, problem, now_ns()
        self.broadcast(self.status_item())

    def history_plan(self):
        """The stored series' plan, or None when no source declares its history (then only updates come)."""
        plan = self.market.data.plan(self.instrument, self.series, None, environment=self.environment)
        if self.capability == "derived_value":
            return plan if plan.source_id is not None else None
        return plan if plan.period is not None else None

    async def build_replace(self) -> dict:
        if self.capability in STORED:
            if self.history_plan() is None:
                # A live observation (e.g. a predicted funding rate) is never a stored point.
                page = await self.market.data.page(self.instrument, self.series, limit=self.warmup, fill="none",
                                                   environment=self.environment)
                if not page["columns"]["time"] and self.capability != "derived_value":
                    message = t("No source provides {capability} history for {symbol}", capability=self.capability,
                                symbol=self.instrument["displaySymbol"])
                    page["fill"] = {"state": "failed", "problem": MarketError("unsupported", message).problem()}
            else:
                try:
                    page = await self.window.page()
                except MarketError as exc:
                    self.set_status("failed" if exc.code in FATAL else self.state, exc.problem())
                    page = await self.market.data.page(self.instrument, self.series, limit=self.warmup, fill="none",
                                                       environment=self.environment)
                    page["fill"] = {"state": "partial" if page["columns"]["time"] else "failed",
                                    "problem": exc.problem()}
            times = page["columns"]["time"]
            if times:
                self.last_stored = max(int(times[-1]), self.last_stored or 0)
            return page
        if self.capability == "trades":
            rows = self.trades[-self.warmup:] if self.warmup else []
            columns = {name: [row.get(name) for row in rows] for name in TRADE_COLUMNS}
        elif self.latest is not None:
            columns = {name: [value] for name, value in self.latest.items()}
        else:
            columns = {"time": []}
        times = columns.get("time") or []
        return {"instrumentId": self.instrument["instrumentId"], "seriesId": self.series.seriesId,
                "columns": columns, "forming": None,
                "range": time_range(int(times[0]), int(times[-1]) + 1) if times else None,
                "gaps": [], "hasMoreBefore": False, "nextBefore": None,
                "source": self.market.source_ref(self.source_id), "fill": {"state": "not_needed", "problem": None},
                "revision": 0}

    # lifecycle

    async def begin(self) -> None:
        if self.capability == "trades" and self.warmup:
            with contextlib.suppress(MarketError):
                self.trades = await self._recent_trades()
        if self.capability == "derived_value":
            entry = self.market.registry.entries.get(self.source_id)
            has_live = (
                self.live_mode != "none"
                and entry is not None
                and "live" in entry.descriptor.get("supports", ())
            )
            if has_live:
                self.task = asyncio.ensure_future(self.run())
            else:
                self.set_status("history_only")
            if self.history_plan() is not None:
                self.follower = asyncio.ensure_future(self._follow_stored())
            return
        if self.capability in STORED:
            cov_row = self.market.registry.row(self.source_id, self.instrument, KIND[self.capability])
            entry = self.market.registry.entries.get(self.source_id)
            has_live = (
                cov_row is not None
                and (cov_row.get("live") or "none") != "none"
                and entry is not None
                and "live" in entry.descriptor.get("supports", ())
            )
            if has_live:
                self.task = asyncio.ensure_future(self.run())
            else:
                self.set_status("history_only")
            if self.history_plan() is not None:
                self.follower = asyncio.ensure_future(self._follow_stored())
            return
        self.task = asyncio.ensure_future(self.run())

    async def end(self) -> None:
        for task in (self.task, self.follower):
            if task is not None:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await self.window.stop()

    async def _next_due(self, plan) -> int:
        """When the next stored point is due: the settlement the live funding names, else one period on."""
        if self.last_stored is None:
            return now_ns()
        if self.capability == "funding_rate":
            await self.observed.wait()
            settles = self.latest.get("nextFundingTime")
            if settles is not None and int(settles) > self.last_stored:
                return int(settles)
        return self.last_stored + _poll_step_ns(plan)

    async def _follow_stored(self) -> None:
        """First what was stored or published since the replace's rows, then each point once it is due. A fetch
        the source refuses for good ends following with the series failed; other failures are tried again."""
        attempt, due = 0, None
        await self.window.done.wait()  # the opening replace fills the window first
        while True:
            plan = self.history_plan()
            if plan is None:
                return
            if due is not None and due > now_ns():
                wait = (due - now_ns()) / 1e9
                self._follow_wake.clear()
                try:
                    await asyncio.wait_for(self._follow_wake.wait(), wait)
                except TimeoutError:
                    pass
            problem = await self._append_stored(plan)
            if problem is not None and problem["code"] in FATAL:
                self.set_status("failed", problem)
                return
            if due is None or (self.last_stored is not None and self.last_stored >= due):
                attempt, due = 0, await self._next_due(plan)
            else:
                self._follow_wake.clear()
                try:
                    await asyncio.wait_for(self._follow_wake.wait(), BACKOFF[min(attempt, len(BACKOFF) - 1)])
                    attempt = 0
                except TimeoutError:
                    attempt += 1

    async def _append_stored(self, plan) -> dict | None:
        """Fill the series up to the publish cutoff and send the points stored since the last one sent; the fill's
        problem, if any."""
        data = self.market.data
        now = now_ns()
        tf = plan.base or _default_timeframe(self.series)
        start = self.last_stored + 1 if self.last_stored is not None else \
            data.window_start(self.instrument, tf, now, self.warmup)
        end = data.published_through(plan, now) + 1
        problem = None
        try:
            problem = (await data.fill(plan, start, end, limit=CATCH_UP_REQUESTS)).problem
        except MarketError as exc:
            if exc.code != "fill_too_large":
                raise
            # More requests than a catch-up makes: what is stored still goes out.
        rows = await in_worker(data.local_rows, plan, start, end)
        if rows and bars.length(rows):
            self.last_stored = int(rows["time"][-1])
            self.broadcast({"type": "append", "columns": bars.to_wire(rows), "revision": data.revision(plan)})
        return problem

    async def _recent_trades(self) -> list[dict]:
        entry = self.market.registry.entry(self.source_id)
        recent = getattr(entry.source, "recent_trades", None)
        if recent is None:
            return []
        target = await in_worker(self.market.data.target, self.instrument, self.environment, self.source_id)
        return (await recent(self.source_id, target, self.warmup))[-self.warmup:]

    async def _handle_run_error(self, exc: Exception, attempt: int) -> bool:
        if not isinstance(exc, MarketError):
            log.exception("Live %s stream %s failed", self.capability, self.key)
            exc = MarketError("source_unavailable", t("Can't reach {Source}. Check your network or proxy.",
                                  Source=self.market.source_ref(self.source_id)["name"]),
                              source_id=self.source_id)
        if exc.code in FATAL:
            self.set_status("failed", exc.problem())
            return True
        self.set_status("connecting" if self.state == "connecting" else "recovering", exc.problem())
        delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
        if exc.retry_at:
            delay = max(delay, (exc.retry_at - now_ns()) / 1e9)
        self.market.registry.unreached(self.source_id, exc, now_ns() + int(delay * 1e9))
        await asyncio.sleep(delay)
        return False

    async def _on_derived_observation(self, event: dict, live_state: str) -> None:
        self.set_status(live_state)
        row = event["row"]
        self.latest = row
        self.observed.set()
        is_closed = bool(event.get("closed")) or (isinstance(row, dict) and bool(row.get("closed")))
        if is_closed and self.plan is not None and isinstance(row, dict) and "time" in row and "value" in row:
            try:
                t_ns = int(row["time"])
                val = float(row["value"])
            except (TypeError, ValueError):
                t_ns, val = -1, math.nan
            if t_ns >= 0 and math.isfinite(val):
                def _write_point() -> int:
                    revision = self.market.next_revision(self.plan.key.instrument_id)
                    cols = {
                        "time": np.asarray([t_ns], dtype=np.int64),
                        "value": np.asarray([val], dtype=np.float64),
                    }
                    self.market.store.write(self.plan.key, cols, fetched=[], source=self.source_id, revision=revision)
                    return revision

                revision = await in_worker(_write_point)
                self.last_stored = t_ns if self.last_stored is None else max(self.last_stored, t_ns)
                self.broadcast({
                    "type": "append",
                    "columns": {
                        "time": [str(t_ns)],
                        "value": [bars.decimal_text(np.asarray([val], dtype=np.float64))[0]],
                    },
                    "revision": revision,
                })
                return
        self.broadcast({"type": "update", "row": row, "receivedAt": str(now_ns())})

    async def run(self) -> None:
        attempt = 0
        had_gap = False
        target = None
        live_state = "delayed" if (self.capability == "derived_value" and self.live_mode == "delayed") else "live"
        while True:
            try:
                if target is None:
                    target = await in_worker(
                        self.market.data.target,
                        self.instrument,
                        self.environment,
                        self.source_id,
                        key=self.series.key if self.capability == "derived_value" else None,
                        source_key=self.plan.derived_asset if self.plan is not None else None,
                    )
                entry = self.market.registry.entry(self.source_id)
                tf = (
                    (self.series.timeframe or (self.plan.base if self.plan else None))
                    if self.capability == "derived_value"
                    else None
                )
                events = entry.source.live(self.source_id, target, KIND[self.capability], tf, "last", self.depth)
                async for event in events:
                    kind = event["type"]
                    if kind == "subscribed":
                        attempt = 0
                        self.market.registry.reached(self.source_id)
                        if had_gap:
                            had_gap = False
                            if self.capability == "trades" and self.warmup:
                                with contextlib.suppress(MarketError):
                                    recent = await self._recent_trades()
                                    if recent:
                                        self._on_trades(recent)
                            elif self.capability in STORED:
                                self._follow_wake.set()
                        self.set_status(live_state)
                    elif kind == "gap":
                        had_gap = True
                        problem = event.get("problem")
                        if problem is not None and problem["code"] in FATAL:  # a reconnect the source refused
                            self.set_status("failed", problem)
                            return
                        self.set_status("connecting" if self.state == "connecting" else "recovering", problem)
                    elif kind == "observation":
                        if self.capability == "derived_value":
                            await self._on_derived_observation(event, live_state)
                        else:
                            self.set_status(live_state)
                            self.latest = event["row"]
                            self.observed.set()
                            self.broadcast({"type": "update", "row": event["row"], "receivedAt": str(now_ns())})
                    elif kind == "ticker":
                        self.set_status(live_state)
                        row = event.get("quote") or event.get("row")
                        if row is not None:
                            self.latest = row
                            self.observed.set()
                            self.broadcast({"type": "update", "row": row, "receivedAt": str(now_ns())})
                    elif kind == "trades":
                        self.set_status(live_state)
                        self._on_trades(event["rows"])
                had_gap = True
                raise MarketError("source_unavailable", t("Reconnecting…"),
                                  source_id=self.source_id)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                had_gap = True
                exc = MarketError("source_unavailable", t("Reconnecting…"), source_id=self.source_id)
                if await self._handle_run_error(exc, attempt):
                    return
                attempt += 1
            except Exception as exc:  # noqa: BLE001 - a live stream never dies of an unexpected error
                had_gap = True
                if await self._handle_run_error(exc, attempt):
                    return
                attempt += 1

    def _on_trades(self, rows: list[dict]) -> None:
        normalized = [
            {
                **row,
                "amount": row["amount"] if row.get("amount") is not None else row.get("size"),
            }
            for row in rows
        ]
        known = {row["id"] for row in self.trades[-MAX_TRADES:] if row.get("id") is not None}
        fresh = [row for row in normalized if row.get("id") is None or row["id"] not in known]
        if not fresh:
            return
        self.trades = (self.trades + fresh)[-MAX_TRADES:]
        self.broadcast({"type": "append", "columns": {name: [row.get(name) for row in fresh] for name in TRADE_COLUMNS},
                        "revision": 0})


def source_for(market, instrument: dict, capability: str, *, series: MarketSeries | None = None) -> str:
    """Route live auxiliary sessions: derived_value strictly by (provider, key), contracts by venue, else ranked."""
    registry = market.registry
    if capability == "derived_value":
        if series is None or not series.provider or not series.key:
            raise MarketError("invalid_input", t("derived_value requires provider and key"))
        resolved = registry.resolve_derived(instrument, series.provider, series.key, series.timeframe)
        if resolved is None:
            raise MarketError(
                "unsupported",
                t("No source provides derived_value {provider}:{key} for {symbol}",
                  provider=series.provider, key=series.key, symbol=instrument["symbol"]),
            )
        return resolved.source_id
    if instrument["identityVersion"] == 1 and instrument["venueId"] in registry.entries:
        return instrument["venueId"]
    ranked = registry.rank(instrument, "quotes" if capability == "ticker" else KIND[capability], history=False)
    if capability == "ticker":
        ranked = [(sid, row) for sid, row in ranked if row.get("live", "none") != "none"]
    if not ranked:
        raise MarketError("unsupported", t("No source streams {capability} for {symbol}", capability=capability, symbol=instrument['symbol']))
    return ranked[0][0]
