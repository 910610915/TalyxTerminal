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
from .routing import _in_scope, in_worker

log = logging.getLogger(__name__)
OBSERVATIONS = {
    "ticker",
    "order_book",
    "trades",
    "liquidations",
    "funding_rate",
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "derived_value",
}
KIND = {
    "ticker": "ticker",
    "order_book": "order_book",
    "trades": "trades",
    "liquidations": "liquidations",
    "funding_rate": "funding_rate",
    "open_interest": "open_interest",
    "long_short_account_ratio": "long_short_account_ratio",
    "top_trader_account_ratio": "top_trader_account_ratio",
    "top_trader_position_ratio": "top_trader_position_ratio",
    "taker_volume": "taker_volume",
    "derived_value": "derived_value",
}
STORED = {
    "funding_rate",
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "derived_value",
}
TRADE_COLUMNS = ("time", "price", "amount", "side", "id")
LIQUIDATION_COLUMNS = ("time", "price", "size", "notionalUsd", "side", "eventId")
MAX_TRADES = 500
_LIQ_ROLLOVER_GRACE_NS = 1_500_000_000
_MAX_ROLLED_LIQ_BUCKETS = 512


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


_UNSET = object()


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
        live_source_id: str | None | object = _UNSET,
    ):
        self.sessions, self.key = sessions, key
        self.market = sessions.market
        self.instrument, self.series, self.environment = instrument, series, environment
        self.warmup, self.depth, self.source_id = warmup, depth, source_id
        self.live_source_id: str | None = (
            source_id if live_source_id is _UNSET else live_source_id  # type: ignore[assignment]
        )
        self.plan = plan
        self.storage_key = plan.key if plan is not None else None
        self.live_mode = live_mode
        self.capability = series.capability
        self.consumers: set[Consumer] = set()
        self.latest: dict | None = None
        self.trades: list[dict] = []
        self.liquidations: list[dict] = []
        self._liq_bucket: dict | None = None
        self._last_closed_bucket_open: int | None = None
        self._rolled_liq_buckets: dict[int, dict[str, str]] = {}
        self._has_live: bool = False
        self._liq_rollover_task: asyncio.Task | None = None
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
            is_stored_like = self.capability in STORED or (
                self.capability == "liquidations" and self.series.timeframe is not None
            )
            consumer = _AuxBaseConsumer(self) if is_stored_like else AuxConsumer(self)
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
        if self.capability == "liquidations":
            if self.series.timeframe is not None or self.history_plan() is not None:
                try:
                    page = await self.window.page()
                except MarketError as exc:
                    self.set_status("failed" if exc.code in FATAL else self.state, exc.problem())
                    page = await self.market.data.page(
                        self.instrument, self.series, limit=self.warmup, fill="none", environment=self.environment
                    )
                    page["fill"] = {"state": "partial" if page["columns"]["time"] else "failed", "problem": exc.problem()}
                times = page["columns"].get("time") or []
                if times:
                    self.last_stored = max(int(times[-1]), self.last_stored or 0)
                if self.series.timeframe is not None:
                    page = self._merge_rolled_liq_buckets(page)
                return page
            page = await self.market.data.page(
                self.instrument, self.series, limit=self.warmup, fill="none", environment=self.environment
            )
            if not page["columns"].get("time") and self.liquidations:
                rows = self.liquidations[-self.warmup:] if self.warmup else []
                columns = {name: [row.get(name) for row in rows] for name in LIQUIDATION_COLUMNS}
                times = [t_v for t_v in (columns.get("time") or []) if t_v is not None]
                page = {
                    **page,
                    "columns": columns,
                    "range": time_range(int(times[0]), int(times[-1]) + 1) if times else None,
                    "source": self.market.source_ref(self.live_source_id or self.source_id),
                }
            return page
        if self.capability in STORED:
            if self.history_plan() is None:
                # A live observation (e.g. a predicted funding rate) is never a stored point.
                page = await self.market.data.page(self.instrument, self.series, limit=self.warmup, fill="none",
                                                   environment=self.environment)
                if not page["columns"]["time"] and self.capability != "derived_value":
                    message = t("No source provides {capability} history for {symbol}",
                                capability=_capability_label(self.capability),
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
        times = [t_v for t_v in (columns.get("time") or []) if t_v is not None]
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
            self._has_live = has_live
            if has_live:
                self.task = asyncio.ensure_future(self.run())
            else:
                self.set_status("history_only")
            if self.history_plan() is not None:
                self.follower = asyncio.ensure_future(self._follow_stored())
            return
        if self.capability in STORED or self.capability == "liquidations":
            live_sid = self.live_source_id
            if live_sid:
                if self.capability == "liquidations":
                    cov_row = self.market.registry.row(
                        live_sid, self.instrument, KIND[self.capability], granularity="tick"
                    ) or self.market.registry.row(live_sid, self.instrument, KIND[self.capability])
                else:
                    cov_row = self.market.registry.row(live_sid, self.instrument, KIND[self.capability])
            else:
                cov_row = None
            entry = self.market.registry.entries.get(live_sid) if live_sid else None
            has_live = (
                live_sid is not None
                and cov_row is not None
                and (cov_row.get("live") or "none") != "none"
                and entry is not None
                and "live" in entry.descriptor.get("supports", ())
            )
            self._has_live = has_live
            if has_live:
                self.task = asyncio.ensure_future(self.run())
                if self.capability == "liquidations" and self.series.timeframe is not None:
                    self._liq_rollover_task = asyncio.ensure_future(self._rollover_liq_buckets())
            else:
                self.set_status("history_only")
            # For liquidations:
            # - tick (timeframe=None): never run _follow_stored() to avoid duplicate REST broadcasts over live WS.
            # - periodic (timeframe!=None): when live WS is active, live events bucket directly into forming periodic bars
            #   without concurrent duplicate _follow_stored() broadcasts; only follow stored when history-only.
            should_follow = (
                self.capability in STORED
                or (self.capability == "liquidations" and self.series.timeframe is not None and not has_live)
            )
            if should_follow and self.history_plan() is not None:
                self.follower = asyncio.ensure_future(self._follow_stored())
            return
        self._has_live = True
        self.task = asyncio.ensure_future(self.run())

    async def end(self) -> None:
        for task in (self.task, self.follower, self._liq_rollover_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await self.window.stop()

    async def _next_due(self, plan) -> int:
        """When the next stored point is due: the settlement the live funding names, else one period on."""
        if self.last_stored is None:
            return now_ns()
        if self.capability == "funding_rate" and self._has_live:
            await self.observed.wait()
            settles = (self.latest or {}).get("nextFundingTime")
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
        active_sid = self.live_source_id or self.source_id
        if not isinstance(exc, MarketError):
            log.exception("Live %s stream %s failed", self.capability, self.key)
            exc = MarketError("source_unavailable", t("Can't reach {Source}. Check your network or proxy.",
                                  Source=self.market.source_ref(active_sid)["name"]),
                              source_id=active_sid)
        if exc.code in FATAL:
            self.set_status("failed", exc.problem())
            return True
        self.set_status("connecting" if self.state == "connecting" else "recovering", exc.problem())
        delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
        if exc.retry_at:
            delay = max(delay, (exc.retry_at - now_ns()) / 1e9)
        self.market.registry.unreached(active_sid, exc, now_ns() + int(delay * 1e9))
        await asyncio.sleep(delay)
        return False

    async def _on_derived_observation(self, event: dict, live_state: str) -> None:
        self.set_status(live_state)
        row = event["row"]
        self.latest = row
        self.observed.set()
        is_closed = bool(event.get("closed")) or (isinstance(row, dict) and bool(row.get("closed")))
        plan = self.plan
        if is_closed and plan is not None and isinstance(row, dict) and "time" in row and "value" in row:
            try:
                t_ns = int(row["time"])
                val = float(row["value"])
            except (TypeError, ValueError):
                t_ns, val = -1, math.nan
            if t_ns >= 0 and math.isfinite(val):
                def _write_point() -> int:
                    revision = self.market.next_revision(plan.key.instrument_id)
                    cols = {
                        "time": np.asarray([t_ns], dtype=np.int64),
                        "value": np.asarray([val], dtype=np.float64),
                    }
                    self.market.store.write(plan.key, cols, fetched=[], source=self.source_id, revision=revision)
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
        live_sid = self.live_source_id or self.source_id
        live_state = "delayed" if (self.capability == "derived_value" and self.live_mode == "delayed") else "live"
        while True:
            try:
                if target is None:
                    target = await in_worker(
                        self.market.data.target,
                        self.instrument,
                        self.environment,
                        live_sid,
                        key=self.series.key if self.capability == "derived_value" else None,
                        source_key=self.plan.derived_asset if self.plan is not None else None,
                    )
                entry = self.market.registry.entry(live_sid)
                tf = (
                    (self.series.timeframe or (self.plan.base if self.plan else None))
                    if self.capability == "derived_value"
                    else None
                )
                events = entry.source.live(live_sid, target, KIND[self.capability], tf, "last", self.depth)
                async for event in events:
                    kind = event["type"]
                    if kind == "subscribed":
                        attempt = 0
                        self.market.registry.reached(live_sid)
                        if had_gap:
                            had_gap = False
                            if self.capability == "trades" and self.warmup:
                                with contextlib.suppress(MarketError):
                                    recent = await self._recent_trades()
                                    if recent:
                                        self._on_trades(recent)
                            elif self.capability in STORED or self.capability == "liquidations":
                                self._follow_wake.set()
                        self.set_status(live_state)
                    elif kind == "gap":
                        had_gap = True
                        if self.capability == "liquidations" and self.series.timeframe is not None:
                            # Discard partial forming bucket on disconnect gap so reconnect never emits corrupt totals.
                            self._liq_bucket = None
                            self.forming = None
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
                    elif kind == "liquidation":
                        self.set_status(live_state)
                        self._on_liquidations([event])
                    elif kind == "liquidations":
                        self.set_status(live_state)
                        self._on_liquidations(event["rows"])
                had_gap = True
                raise MarketError("source_unavailable", t("Reconnecting…"),
                                  source_id=live_sid)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                had_gap = True
                exc = MarketError("source_unavailable", t("Reconnecting…"), source_id=live_sid)
                if await self._handle_run_error(exc, attempt):
                    return
                attempt += 1
            except Exception as exc:  # noqa: BLE001 - a live stream never dies of an unexpected error
                had_gap = True
                if await self._handle_run_error(exc, attempt):
                    return
                attempt += 1

    @staticmethod
    def _wire_liq_bucket(bucket: dict) -> dict[str, str]:
        vals = bars.decimal_text(np.asarray([bucket["longUsd"], bucket["shortUsd"]], dtype=np.float64))
        return {
            "time": str(bucket["time"]),
            "longUsd": vals[0] or "0",
            "shortUsd": vals[1] or "0",
            "count": str(int(bucket["count"])),
        }

    def _close_liq_bucket(self, bucket: dict) -> None:
        b_open = int(bucket["time"])
        closed_wire = self._wire_liq_bucket(bucket)
        self._last_closed_bucket_open = (
            b_open if self._last_closed_bucket_open is None else max(self._last_closed_bucket_open, b_open)
        )
        self._rolled_liq_buckets[b_open] = closed_wire
        while len(self._rolled_liq_buckets) > _MAX_ROLLED_LIQ_BUCKETS:
            self._rolled_liq_buckets.pop(next(iter(self._rolled_liq_buckets)))
        self.broadcast({
            "type": "append",
            "columns": {k: [v] for k, v in closed_wire.items()},
            "revision": 0,
        })

    def _merge_rolled_liq_buckets(self, page: dict) -> dict:
        """Preserve live-accumulated closed periodic buckets across ``_replace`` when not yet in ``SeriesStore``."""
        from . import liquidation_synthesis
        from .microstructure_parts import daily_store

        tf = self.series.timeframe
        if tf is None:
            return page
        cols = page.get("columns") or {}
        if not isinstance(cols.get("time"), list):
            return page
        existing_times = {int(t_v) for t_v in cols["time"]}
        missing = [
            (b_open, row)
            for b_open, row in self._rolled_liq_buckets.items()
            if b_open not in existing_times
        ]
        if not missing:
            if self.forming is not None and page.get("forming") is None:
                return {**page, "forming": self.forming}
            return page

        col_names = list(cols.keys())
        for req_name in ("time", "longUsd", "shortUsd", "count"):
            if req_name not in col_names:
                col_names.append(req_name)
        n_existing = len(cols["time"])
        rows_by_ts: dict[int, dict[str, object]] = {}
        for idx in range(n_existing):
            ts_i = int(cols["time"][idx])
            rows_by_ts[ts_i] = {
                name: (cols[name][idx] if name in cols and idx < len(cols[name]) else None)
                for name in col_names
            }
        for b_open, row in missing:
            rows_by_ts[b_open] = {name: row.get(name) for name in col_names}

        ordered_ts = sorted(rows_by_ts)
        if self.warmup and len(ordered_ts) > self.warmup:
            ordered_ts = ordered_ts[-self.warmup:]
        merged_cols = {
            name: [rows_by_ts[ts_i].get(name) for ts_i in ordered_ts]
            for name in col_names
        }
        updated = {
            **page,
            "columns": merged_cols,
            "range": time_range(
                ordered_ts[0],
                liquidation_synthesis.bucket_close_of(ordered_ts[-1], tf),
            ) if ordered_ts else page.get("range"),
        }
        if self.forming is not None and updated.get("forming") is None:
            updated["forming"] = self.forming
        if isinstance(page.get("coveredSpans"), list):
            raw_spans = [(int(s["start"]), int(s["end"])) for s in page["coveredSpans"] if isinstance(s, dict)]
            for b_open, _row in missing:
                if b_open >= ordered_ts[0]:
                    raw_spans.append((b_open, liquidation_synthesis.bucket_close_of(b_open, tf)))
            updated["coveredSpans"] = [time_range(a, b) for a, b in daily_store.merge_raw_spans(raw_spans)]
        if ordered_ts:
            self.last_stored = max(ordered_ts[-1], self.last_stored or 0)
        return updated

    async def _rollover_liq_buckets(self) -> None:
        """Roll over completed live periodic liquidation buckets after UTC close + grace period."""
        from . import liquidation_synthesis

        tf = self.series.timeframe
        if tf is None:
            return
        while True:
            cur_ns = now_ns()
            if self._liq_bucket is not None:
                target_close = (
                    liquidation_synthesis.bucket_close_of(int(self._liq_bucket["time"]), tf)
                    + _LIQ_ROLLOVER_GRACE_NS
                )
            else:
                b_open = liquidation_synthesis.bucket_open_of(cur_ns, tf)
                target_close = liquidation_synthesis.bucket_close_of(b_open, tf) + _LIQ_ROLLOVER_GRACE_NS
            sleep_s = max(0.05, min((target_close - cur_ns) / 1e9 + 0.05, 60.0))
            await asyncio.sleep(sleep_s)
            if self.state != "live":
                continue
            now_after = now_ns()
            if self._liq_bucket is not None:
                cur_close = liquidation_synthesis.bucket_close_of(int(self._liq_bucket["time"]), tf)
                if now_after >= cur_close + _LIQ_ROLLOVER_GRACE_NS:
                    self._close_liq_bucket(self._liq_bucket)
                    self._liq_bucket = None
                    self.forming = None

    def _on_liquidations(self, rows: list[dict]) -> None:
        from . import liquidation_synthesis
        from .sources import crypto_live

        normalized: list[dict] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            normalized.append({
                "time": str(row["time"]),
                "price": crypto_live.text(row["price"]) or str(row["price"]),
                "size": crypto_live.text(row["size"]) or str(row["size"]),
                "notionalUsd": crypto_live.text(row["notionalUsd"]) or str(row["notionalUsd"]),
                "side": str(row["side"]).strip().lower(),
                "eventId": None if row.get("eventId") is None else str(row["eventId"]),
            })
        if not normalized:
            return
        known = {
            row["eventId"]
            for row in self.liquidations[-MAX_TRADES:]
            if row.get("eventId")
        }
        fresh = [row for row in normalized if not row.get("eventId") or row["eventId"] not in known]
        if not fresh:
            return
        self.liquidations = (self.liquidations + fresh)[-MAX_TRADES:]

        if self.series.timeframe is not None:
            # Periodic liquidation session: bucket live ticks into calendar-aligned forming bars (MK-H2).
            tf = self.series.timeframe
            updated_current = False
            for row in fresh:
                try:
                    ts_ns = int(row["time"])
                    notional = float(row["notionalUsd"])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(notional) or notional < 0:
                    continue
                side = row["side"]
                if side not in ("long", "short"):
                    continue
                b_open = liquidation_synthesis.bucket_open_of(ts_ns, tf)
                if self._last_closed_bucket_open is not None and b_open <= self._last_closed_bucket_open:
                    # Late tick belonging to an already-closed bucket: drop without overwriting or duplicating bars.
                    continue
                if self._liq_bucket is not None and b_open > self._liq_bucket["time"]:
                    self._close_liq_bucket(self._liq_bucket)
                    self._liq_bucket = None
                if self._liq_bucket is None:
                    self._liq_bucket = {"time": b_open, "longUsd": 0.0, "shortUsd": 0.0, "count": 0}
                elif b_open < self._liq_bucket["time"]:
                    continue
                if side == "long":
                    self._liq_bucket["longUsd"] += notional
                else:
                    self._liq_bucket["shortUsd"] += notional
                self._liq_bucket["count"] += 1
                updated_current = True
            if updated_current and self._liq_bucket is not None:
                wire_row = self._wire_liq_bucket(self._liq_bucket)
                self.forming = wire_row
                self.latest = wire_row
                self.observed.set()
                self.broadcast({"type": "update", "row": wire_row, "receivedAt": str(now_ns())})
            return

        self.latest = fresh[-1]
        self.observed.set()
        self.broadcast({
            "type": "append",
            "columns": {name: [row.get(name) for row in fresh] for name in LIQUIDATION_COLUMNS},
            "revision": 0,
        })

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


def _capability_label(capability: str) -> str:
    """Human-readable, localized name for a capability used in user-facing error messages."""
    labels = {
        "order_book": t("order book"),
        "trades": t("trades"),
        "liquidations": t("liquidations"),
        "funding_rate": t("funding rate"),
        "open_interest": t("open interest"),
        "long_short_account_ratio": t("long/short account ratio"),
        "top_trader_account_ratio": t("top trader account ratio"),
        "top_trader_position_ratio": t("top trader position ratio"),
        "taker_volume": t("taker buy/sell ratio"),
        "ticker": t("live quote"),
    }
    return labels.get(capability, capability.replace("_", " "))


def live_source_for(market, instrument: dict, capability: str, *, series: MarketSeries | None = None) -> str | None:
    """Select the live stream source independently from history ranking.

    Filters strictly to ``live != "none"`` with ``"live"`` in ``descriptor["supports"]``,
    preferring free native venue live streams over paid history-only or third-party sources.
    """
    registry = market.registry
    if capability == "derived_value":
        if series is None or not series.provider or not series.key:
            raise MarketError("invalid_input", t("derived_value requires provider and key"))
        resolved = registry.resolve_derived(instrument, series.provider, series.key, series.timeframe)
        if resolved is None or resolved.live == "none":
            return None
        entry = registry.entries.get(resolved.source_id)
        if entry is None or "live" not in entry.descriptor.get("supports", ()):
            return None
        return resolved.source_id
    lookups = ("quotes", "ticker") if capability == "ticker" else (KIND[capability],)
    ranked: list[tuple[str, dict]] = []
    seen_sids: set[str] = set()
    for lookup in lookups:
        for sid, cov_row in registry.rank(
            instrument,
            lookup,
            None,
            history=False,
            granularity="any" if capability == "liquidations" else None,
        ):
            if sid not in seen_sids:
                seen_sids.add(sid)
                ranked.append((sid, cov_row))
    venue_id = instrument.get("venueId") if instrument.get("identityVersion") == 1 else None
    if venue_id is not None and venue_id not in seen_sids and venue_id in registry.entries:
        v_entry = registry.entries[venue_id]
        if registry.usable(v_entry) and "live" in v_entry.descriptor.get("supports", ()):
            for cov_row in ((v_entry.coverage or {}).get("rows") or ()):
                row_kind = cov_row.get("kind")
                if row_kind not in lookups or row_kind in v_entry.denied_kinds:
                    continue
                if (cov_row.get("live") or "none") == "none":
                    continue
                row_scope = dict(cov_row.get("scope") or {})
                if not row_scope.get("venues"):
                    row_scope["venues"] = [venue_id]
                if not _in_scope(row_scope, instrument):
                    continue
                seen_sids.add(venue_id)
                ranked.append((venue_id, cov_row))
                break
    candidates: list[tuple[tuple[int, int, int, int], str]] = []
    for idx, (sid, cov_row) in enumerate(ranked):
        live_flag = cov_row.get("live") or "none"
        if live_flag == "none":
            continue
        entry = registry.entries.get(sid)
        if entry is None or "live" not in entry.descriptor.get("supports", ()):
            continue
        is_paid = registry.is_paid_tier(entry)
        is_native_free = (venue_id is not None and sid == venue_id and not is_paid)
        live_prio = 0 if live_flag == "realtime" else 1
        candidates.append(((0 if is_native_free else 1, 1 if is_paid else 0, live_prio, idx), sid))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def source_for(market, instrument: dict, capability: str, *, series: MarketSeries | None = None) -> str:
    """Route live auxiliary sessions: prefer ``live_source_for``, falling back to history-only for stored kinds."""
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
    live_sid = live_source_for(market, instrument, capability, series=series)
    if live_sid is not None:
        return live_sid
    if capability in STORED or capability == "liquidations":
        tf = series.timeframe if series is not None else None
        ranked = registry.rank(
            instrument,
            KIND[capability],
            tf,
            history=True,
            granularity=("any" if capability == "liquidations" and tf is None else None),
        )
        if not ranked and capability == "liquidations":
            ranked = registry.rank(instrument, KIND[capability], None, history=True, granularity="any")
        if ranked:
            return ranked[0][0]
    raise MarketError(
        "unsupported",
        t("No source streams {capability} for {symbol}",
          capability=_capability_label(capability),
          symbol=instrument["displaySymbol"]),
    )
