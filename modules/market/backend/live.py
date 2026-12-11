"""Live series (the ``session`` stream): shared upstreams, per-consumer buffers, recovery.

One **upstream** per (source, instrument, kind, live base period, price basis,
session scope, environment) carries the source's live events; every period open on
that instrument shares it (crypto streams one-minute bars; Yahoo is polled at the
series' base period). Closed rows go to sessions at once and are written to storage
in the background.

One **session** per series id turns base rows into the series' rows with the same
adjustment and aggregation as reads (``Data.render``): closed target rows become
``append`` items, the forming one ``update``. One **consumer** per subscription
buffers what its reader has not taken yet: updates are coalesced (latest wins); if
unsent appends pass 500 rows or 1 MB they collapse into one ``replace`` built when
sent. Until the source first goes live a session is ``connecting`` (failed attempts keep
it there, with the problem). Recovery is Market's: a lost connection is ``recovering``; after the source
resubscribes, the gap is filled through ``history`` and the rows go out as append
(or replace when many), then ``live``. What such a catch-up or the opening window could not
get (the source refusing it, a failed request) is a hole the session asks for again, at the
span's retry time or after a backoff, and every consumer gets a replace once it came. A
closed row sent before the source's publish cutoff is provisional: once past it, the
upstream fetches it from history and sends a replace when the final values differ.

A series stored on another period than the live one (five-minute bars from the one-minute
stream) sends the bars it built as appends; they are not stored as its bars, so the session
keeps them and puts them in every later replace where its store does not hold the bar: a
subscriber joining a running session gets what one open all along holds.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from dataclasses import replace as dc_replace

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import MarketSeries

from . import bars, calendars
from .common import DAY_NS, NS, MarketError, now_ns
from .data import WINDOW_FILL_LIMIT, Fill, Plan
from .routing import LIVE, PRIORITY, in_worker
from .store import SeriesKey

GRACE = 10.0
APPEND_ROWS = 500
APPEND_BYTES = 1_000_000
ROW_BYTES = 120
BACKOFF = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)
CATCH_UP_REQUESTS = 200
WRITE_EVERY = 2.0
log = logging.getLogger(__name__)
FATAL = {"not_found", "unsupported", "unauthorized", "forbidden"}


def _wire_row(rows: bars.Columns, index: int = -1) -> dict:
    wire = bars.to_wire(bars.take(rows, slice(index, None if index == -1 else index + 1)))
    return {name: values[0] for name, values in wire.items()}


def _row_columns(row: dict) -> bars.Columns:
    return {name: np.asarray([value], dtype=np.int64 if name in ("time", "close_time") else np.float64)
            for name, value in row.items()}


def live_periods(row: dict | None) -> list[str]:
    if not row:
        return []
    if "livePeriods" in row:
        return list(row["livePeriods"])
    return [period["timeframe"] for period in row.get("periods", [])]


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


# ── consumer ───────────────────────────────────────────────────────────────


class Consumer:
    def __init__(self, session: SeriesSession):
        self.session = session
        self.items: deque[dict] = deque()
        self.event = asyncio.Event()
        self.last_time: int | None = None
        self.pending_rows = 0

    def push(self, item: dict) -> None:
        kind = item["type"]
        if kind == "_replace":
            if "fill" not in item:  # one replace is built at send time; the window fill's outcome stays with it
                item = next((entry for entry in self.items if entry["type"] == "_replace" and "fill" in entry), item)
            self.items.clear()
            self.pending_rows = 0
        elif any(entry["type"] == "_replace" for entry in self.items) and kind == "append":
            return  # the replace built at send time will carry these rows
        elif kind == "update":
            if self.items and self.items[-1]["type"] == "update":
                self.items.pop()
        elif kind == "append":
            self.items = deque(entry for entry in self.items if entry["type"] != "update")
            self.pending_rows += len(item["columns"]["time"])
            if self.pending_rows > APPEND_ROWS or self.pending_rows * ROW_BYTES > APPEND_BYTES:
                self.items = deque(entry for entry in self.items if entry["type"] not in ("append",))
                self.items.appendleft({"type": "_replace"})
                self.pending_rows = 0
                self.event.set()
                return
        elif kind == "status":
            if self.items and self.items[-1]["type"] == "status":
                self.items.pop()
        self.items.append(item)
        self.event.set()

    async def next(self) -> dict:
        while True:
            while not self.items:
                self.event.clear()
                await self.event.wait()
            item = self.items.popleft()
            kind = item["type"]
            if kind == "_replace":
                replace = await self.replace(item)
                times = replace["page"]["columns"]["time"]
                self.last_time = int(times[-1]) if times else None
                return replace
            if kind == "append":
                self.pending_rows = max(0, self.pending_rows - len(item["columns"]["time"]))
                times = [int(t) for t in item["columns"]["time"]]
                keep = [i for i, t in enumerate(times) if self.last_time is None or t > self.last_time]
                if not keep:
                    continue
                if len(keep) != len(times):
                    item = {**item, "columns": {name: [values[i] for i in keep]
                                                for name, values in item["columns"].items()}}
                self.last_time = times[keep[-1]]
            return item

    async def replace(self, item: dict) -> dict:
        page = await self.session.build_replace()
        if "fill" in item and page["fill"]["problem"] is None:
            # The window fill's outcome, for every consumer; a span stored as unavailable says why itself.
            page["fill"] = item["fill"]
        return {"type": "replace", "page": page}


# ── the opening window ─────────────────────────────────────────────────────


class WindowFill:
    """A session's opening replace, shared by bar and stored-observation sessions.

    The first replace is what Market holds, at once, without asking the source (Chart's design: a chart is drawn
    within half a second, its missing tail follows). When anything of the window is missing the page says
    ``fill.state`` "filling" and the window is filled in the background: first the newest source page when the
    newest published bar is missing (every consumer then gets a replace with it, still "filling" when more is
    missing), then the rest (``Data.fill``, its own request bound), and every consumer gets one replace carrying the
    window and the fill's outcome. The fill asks every layer for what the newest page did not give (a refused API
    leaves the files). Replaces after that are what is stored; the tail is the live catch-up's.
    """

    def __init__(self, session, missed=None):
        self.session = session
        self.missed = missed  # called with the span of the window the fill could not get
        self.task: asyncio.Task | None = None
        self.done = asyncio.Event()  # the window is filled (or needed no filling)
        self.opening = asyncio.Lock()  # consumers opening together: one fill

    async def page(self, extra=None, sent=None) -> dict:
        session = self.session
        data = session.market.data
        start = getattr(session, "start", None)
        async with self.opening:
            if self.done.is_set():
                return await data.page(session.instrument, session.series, start=start, limit=session.warmup,
                                       fill="none", environment=session.environment, extra=extra, sent=sent)
            try:
                page = await data.page(session.instrument, session.series, start=start, limit=session.warmup,
                                       fill="filling", environment=session.environment, extra=extra, sent=sent)
            except MarketError:
                self.done.set()  # no plan for the series: replaces read what is stored
                raise
            if page["fill"]["state"] != "filling":
                self.done.set()
                if page["fill"]["problem"] is not None and self.missed is not None:
                    w_start, w_end, _ = data.window(session.instrument, session.series, start, None, None, session.warmup)
                    self.missed(w_start, data.reach_end(session.plan, w_end, now_ns()))
            elif self.task is None:
                self.task = asyncio.ensure_future(self._fill(start))
                session.market.track_task(self.task)
            return page

    async def _fill(self, start: int | None) -> None:
        session = self.session
        data = session.market.data
        start, end, _latest = data.window(session.instrument, session.series, start, None, None, session.warmup)
        plan = await in_worker(data.plan, session.instrument, session.series, start, environment=session.environment)
        # The newest page first, at the opening's priority: the chart waits for its newest bars. What it does not give
        # (the source failing or refusing it) the window fill asks for again and reports.
        newest = Fill("not_needed")
        with contextlib.suppress(MarketError):
            newest = await data.fill_newest(plan, start, end, session.environment)
            if newest.state in ("done", "partial") and (await in_worker(data.held, plan, start, end))[0].state == "filling":
                session.broadcast({"type": "_replace"})
        token = PRIORITY.set(LIVE)
        try:
            try:
                result = await data.fill(plan, start, end, limit=WINDOW_FILL_LIMIT)
                if session.series.adjustment in ("split", "split_dividend") and plan.kind == "bars":
                    await data.fill_actions(plan, start, end, WINDOW_FILL_LIMIT, session.environment)
            except MarketError as exc:
                result = Fill("failed", exc.problem())
        finally:
            PRIORITY.reset(token)
        if ((result.problem or newest.problem) is not None or
                await in_worker(data.waiting_problem, plan, start, end) is not None) and self.missed is not None:
            self.missed(start, data.reach_end(plan, end, now_ns()))
        self.done.set()
        session.broadcast({"type": "_replace", "fill": result.wire()})

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task


# ── session (one series) ───────────────────────────────────────────────────


class SeriesSession:
    def __init__(self, live: Sessions, key, instrument: dict, series: MarketSeries, plan: Plan,
                 environment: str, warmup: int, start: int | None):
        self.live, self.key = live, key
        self.market = live.market
        self.instrument, self.series, self.plan = instrument, series, plan
        self.environment, self.warmup, self.start = environment, warmup, start
        self.target = series.timeframe
        self.consumers: set[Consumer] = set()
        self.upstream: Upstream | None = None
        self.live_plan: Plan | None = None
        self.period: tuple[int, int] | None = None
        self.period_rows: bars.Columns = bars.empty()
        self.forming: dict | None = None
        self.last_closed: int | None = None
        self.revision: int | None = None
        self.state, self.problem, self.since = "connecting", None, now_ns()
        self._poller: asyncio.Task | None = None
        self.window = WindowFill(self, self.missed)
        self.sent: bars.Columns = bars.empty()  # bars built from another base's live rows and sent (see the module)
        self.holes: list[tuple[int, int]] = []  # spans of the window the source did not give, asked for again
        self._mender: asyncio.Task | None = None
        self._mend_wake = asyncio.Event()
        self.closer: asyncio.Task | None = None
        self._closed_span: tuple[int, int] | None = None

    # consumers

    def add(self) -> Consumer:
        if self.closer is not None:
            self.closer.cancel()
            self.closer = None
        consumer = Consumer(self)
        consumer.push({"type": "_replace"})
        consumer.push(self.status_item())
        self.consumers.add(consumer)
        return consumer

    def _is_unhealthy(self) -> bool:
        if self.state in ("connecting", "recovering", "failed"):
            return True
        upstream = self.upstream
        if upstream is not None:
            if upstream.state in ("connecting", "recovering", "failed"):
                return True
            if upstream.task is not None and upstream.task.done():
                return True
        return False

    def remove(self, consumer: Consumer) -> None:
        self.consumers.discard(consumer)
        if not self.consumers:
            if self._is_unhealthy():
                if self.closer is not None:
                    self.closer.cancel()
                    self.closer = None
                if self.upstream is not None:
                    upstream = self.upstream
                    self.upstream = None
                    upstream.detach(self)
                self.live.session_idle(self)
            elif self.closer is None:
                self.closer = asyncio.ensure_future(self._close_later())

    async def _close_later(self) -> None:
        await asyncio.sleep(self.live.grace)
        if not self.consumers:
            self.closer = None
            self.live.session_idle(self)

    def broadcast(self, item: dict) -> None:
        for consumer in tuple(self.consumers):
            consumer.push(item)

    def status_item(self) -> dict:
        problem = self.problem
        if problem and problem.get("sourceId"):
            problem = {**problem, "sourceName": self.market.source_ref(problem["sourceId"])["name"]}
        status = {"type": "status", "state": self.state, "problem": problem, "since": str(self.since)}
        if self.state == "delayed" and self.upstream is not None:
            status["delayMinutes"] = self.upstream.delay_minutes
        return status

    def set_status(self, state: str, problem: dict | None = None) -> None:
        if state in ("live", "delayed") and self._market_closed():
            state = "market_closed"
        if (state, problem) == (self.state, self.problem):
            return
        self.state, self.problem, self.since = state, problem, now_ns()
        self.broadcast(self.status_item())

    def _market_closed(self) -> bool:
        calendar = self.instrument["calendarId"]
        if calendars.canonical(calendar) == calendars.CONTINUOUS:
            return False
        now = now_ns()
        if self._closed_span is not None and self._closed_span[0] <= now < self._closed_span[1]:
            return True
        opens, closes = calendars.bar_grid(calendar, "1d", now - 3 * 86_400 * 10**9, now + 10 * 86_400 * 10**9)
        if bool(np.any((opens <= now) & (closes > now))):
            self._closed_span = None
            return False
        future_opens = opens[opens > now]
        next_open = int(future_opens[0]) if len(future_opens) else now + 3600 * 10**9
        self._closed_span = (now, next_open)
        return True

    def _recheck_market_open(self) -> None:
        if self.state == "market_closed" and self.upstream is not None and self.upstream.state in ("live", "delayed"):
            self.set_status(self.upstream.mode)

    # lifecycle

    async def begin(self) -> None:
        upstream = self.live.upstream_for(self)
        if upstream is None:
            self.set_status("history_only")
            self._poller = asyncio.ensure_future(self._poll_history())
            return
        self.upstream = upstream
        self.live_plan = upstream.plan
        await upstream.attach(self)

    async def end(self) -> None:
        for task in (self._poller, self._mender, self.closer):
            if task is not None:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await self.window.stop()
        if self.upstream is not None:
            self.upstream.detach(self)

    async def _poll_history(self) -> None:
        """No live source: fill the tail at each bar close."""
        while True:
            await self.on_filled(fill_self=True)
            step = timeframe_nanoseconds(self.plan.base or self.target) or 86_400 * 10**9
            now = now_ns()
            wait = max(5.0, min(300.0, ((now // step + 1) * step - now) / 1e9 + 2))
            await asyncio.sleep(wait)

    # building items

    def same_base(self) -> bool:
        return (self.live_plan is not None and self.live_plan.key == self.plan.key
                and self.live_plan.source_id == self.plan.source_id)

    def same_timeframe(self) -> bool:
        return self.live_plan is not None and self.live_plan.base == self.target

    def _unwritten(self, plan: Plan) -> bars.Columns | None:
        if self.upstream is not None and plan.key == self.upstream.plan.key:
            return self.upstream.unwritten
        return None

    async def build_replace(self) -> dict:
        sent = None if self.same_base() else self.sent
        try:
            page = await self.window.page(extra=self._unwritten, sent=sent)
        except MarketError as exc:  # the stored rows go out with the source's reason on the status
            self.set_status("failed" if exc.code in FATAL else self.state, exc.problem())
            page = await self.market.data.page(self.instrument, self.series, start=self.start, limit=self.warmup,
                                               fill="none", environment=self.environment, extra=self._unwritten,
                                               sent=sent)
        times = page["columns"]["time"]
        if times:
            last = int(times[-1])
            self.last_closed = last if self.last_closed is None else max(self.last_closed, last)
        self.revision = page["revision"]
        page["forming"] = self.forming or page["forming"]
        return page

    def need_from(self) -> int | None:
        """Where this session needs live-base rows from (for the upstream's catch-up): its forming period's start,
        or on its own base the rows after its window; None until that window is filled (the opening replace fills
        it)."""
        now = now_ns()
        step = timeframe_nanoseconds(self.target) or 86_400 * 10**9
        if self.same_timeframe():
            if not self.window.done.is_set():
                return None
            if self.last_closed is not None:
                return self.last_closed + step
            return self.window_start(now)
        start, _end = self.period_of(now)
        return start

    def window_start(self, now: int) -> int:
        if self.start is not None:
            return self.start
        return self.market.data.window_start(self.instrument, self.target, now, self.warmup)

    def period_of(self, time: int) -> tuple[int, int]:
        calendar = self.instrument["calendarId"]
        target = self.target
        step = timeframe_nanoseconds(target)
        if bars.is_intraday(target):
            if calendars.canonical(calendar) == calendars.CONTINUOUS:
                start = time - time % step
                return start, start + step
            opens, closes = calendars.bar_grid(calendar, target, time - 3 * 86_400 * 10**9, time + 1,
                                               self.series.sessionScope)
            index = np.searchsorted(opens, time, "right") - 1
            if index < 0:
                return time, time + step
            return int(opens[index]), int(closes[index])
        start = int(calendars.period_starts(calendar, target, np.asarray([time], dtype=np.int64))[0])
        return start, calendars.period_end(calendar, target, start)

    def _read_period(self, time: int, live_key: SeriesKey) -> tuple[tuple[int, int], bars.Columns]:
        period = self.period_of(time)
        start, end = period
        return period, self.market.store.read(live_key, start, end)

    async def _load_period(self, time: int) -> None:
        live_plan = self.live_plan
        if live_plan is None:
            return
        period, raw = await in_worker(self._read_period, time, live_plan.key)
        start, end = period
        unwritten = self.upstream.unwritten if self.upstream else None
        if unwritten is not None and bars.length(unwritten):
            raw = bars.merge(raw, bars.window(unwritten, start, end))
        self.period = period
        self.period_rows = raw if raw and bars.length(raw) else bars.empty()

    def _render(self, raw: bars.Columns) -> bars.Columns:
        plan = dc_replace(self.plan, base=self.live_plan.base if self.live_plan else self.plan.base)
        return self.market.data.render(plan, raw)

    def _append(self, rows: bars.Columns) -> None:
        if not bars.length(rows):
            return
        if self.last_closed is not None:
            rows = bars.take(rows, rows["time"] > self.last_closed)
        if not bars.length(rows):
            return
        self.last_closed = int(rows["time"][-1])
        if not self.same_base():
            sent = bars.merge(self.sent, rows)
            self.sent = bars.take(sent, slice(max(bars.length(sent) - self.warmup, 0), None))
        self.broadcast({"type": "append", "columns": bars.to_wire(rows),
                        "revision": self.market.data.revision(self.plan)})

    def _update(self, rows: bars.Columns) -> None:
        if not bars.length(rows):
            return
        row = _wire_row(rows)
        self.forming = row
        self.broadcast({"type": "update", "row": row, "receivedAt": str(now_ns())})

    # events from the upstream

    async def on_closed(self, row: dict) -> None:
        self._recheck_market_open()
        if self.same_timeframe():
            self._append(self._render(_row_columns(row)))
            return
        if self.period is None or row["time"] >= self.period[1] or row["time"] < self.period[0]:
            await self._load_period(row["time"])
        self.period_rows = bars.merge(self.period_rows, _row_columns(row))
        if row["close_time"] >= self.period[1]:
            self._append(self._render(self.period_rows))
            self.period, self.period_rows, self.forming = None, bars.empty(), None
        else:
            self._update(self._render(self.period_rows))

    async def on_forming(self, row: dict) -> None:
        self._recheck_market_open()
        if self.same_timeframe():
            self._update(self._render(_row_columns(row)))
            return
        if self.period is None or row["time"] >= self.period[1] or row["time"] < self.period[0]:
            await self._load_period(row["time"])
        rows = bars.merge(bars.window(self.period_rows, None, row["time"]), _row_columns(row))
        self._update(self._render(rows))

    async def on_filled(self, *, fill_self: bool = False) -> None:
        """New stored rows (catch-up after subscribe or reconnect): send what closed since."""
        if not self.window.done.is_set():  # the opening replace carries them
            await self._form_from_store()
            return
        data = self.market.data
        now = now_ns()
        start = self.last_closed + 1 if self.last_closed is not None else self.window_start(now)
        end = data.closed_until(self.instrument, self.target, data.published_through(self.plan, now))
        if (fill_self or not self.same_base()) and self.plan.source_id is not None and start < end:
            try:
                result = await data.fill(self.plan, start, end, limit=CATCH_UP_REQUESTS)
            except MarketError as exc:
                result = Fill("failed", exc.problem())
            if result.problem is not None:
                self.missed(start, end)
        revision = data.revision(self.plan)
        if self.revision is not None and revision != self.revision and self._adjusted():
            self.revision = revision
            self.broadcast({"type": "_replace"})
            return
        self.revision = revision
        if start < end:
            rows = await in_worker(data.local_rows, self.plan, start, end, self._unwritten(self.plan))
            if rows and bars.length(rows):
                rows = bars.take(rows, rows["close_time"] <= max(end, now))
                if bars.length(rows) > APPEND_ROWS:
                    self.last_closed = int(rows["time"][-1])
                    self.broadcast({"type": "_replace"})
                else:
                    self._append(rows)
        await self._form_from_store()

    async def _form_from_store(self) -> None:
        """An aggregated series' forming bar from the stored live-base rows of its period."""
        if not self.same_timeframe() and self.live_plan is not None:
            await self._load_period(now_ns())
            if bars.length(self.period_rows):
                self._update(self._render(self.period_rows))

    def _adjusted(self) -> bool:
        return self.series.adjustment in ("split", "split_dividend")

    # holes

    def missed(self, start: int, end: int) -> None:
        """[start, end) of the window was asked for and not all given (refused, a failed request): it is asked for
        again until held, and every consumer gets a replace each time more of it came. On another base than the live
        one a hole is whole bars of the series."""
        if start >= end:
            return
        if not self.same_timeframe():
            start, end = self.period_of(start)[0], self.period_of(end - 1)[1]
        start = max(start, self.window_start(now_ns()))
        if start >= end:
            return
        holes = _merge_spans([*self.holes, (start, end)])
        changed = holes != self.holes
        self.holes = holes
        if self._mender is None or self._mender.done():
            self._mender = asyncio.ensure_future(self._mend())
            self.market.track_task(self._mender)
        elif changed:
            self._mend_wake.set()

    async def _mend(self) -> None:
        data = self.market.data
        attempt = 0
        while True:
            self._mend_wake.clear()
            asked = list(self.holes)
            left, retry_at = await in_worker(self._lacking, asked)
            self.holes = _merge_spans([*left, *(hole for hole in self.holes if hole not in asked)])  # and those missed meanwhile
            if not self.holes:
                return
            wait = BACKOFF[min(attempt, len(BACKOFF) - 1)] if retry_at is None else (retry_at - now_ns()) / 1e9
            if wait > 0:
                try:
                    await asyncio.wait_for(self._mend_wake.wait(), wait)
                    attempt = 0
                    continue
                except TimeoutError:
                    pass
            token = PRIORITY.set(LIVE)
            try:
                results = [await data.fill(self.plan, start, end, limit=None) for start, end in list(self.holes)]
            finally:
                PRIORITY.reset(token)
            if any(result.state in ("done", "partial") for result in results):  # the source answered some of it
                attempt = 0
                self.broadcast({"type": "_replace"})
            else:
                attempt += 1

    def _lacking(self, holes: list[tuple[int, int]]) -> tuple[list[tuple[int, int]], int | None]:
        """The holes not wholly held yet, and when to ask again: the earliest retry time of the spans the source
        refused, or None (after a backoff) when a part can be asked again now or has not closed yet."""
        data, now = self.market.data, now_ns()
        pointer = self.market.store.pointer(self.plan.key)
        waiting = pointer.get("unavailable", []) if pointer else []
        left, retries, due = [], [], False
        for start, end in holes:
            closed = end <= data.reach_end(self.plan, end, now)
            if closed and not data.missing(self.plan, start, end, retry_unavailable=True, now=now):
                continue
            left.append((start, end))
            due = due or not closed or bool(data.missing(self.plan, start, end, now=now))
            retries += [int(retry) for a, b, retry, _problem in waiting if a < end and start < b and int(retry) > now]
        return left, None if due or not retries else min(retries)


# ── upstream (one source live stream) ──────────────────────────────────────


class Upstream:
    def __init__(self, live: Sessions, key, source_id: str, instrument: dict, plan: Plan, environment: str):
        self.live, self.key = live, key
        self.market = live.market
        self.source_id, self.instrument, self.plan, self.environment = source_id, instrument, plan, environment
        self.sessions: set[SeriesSession] = set()
        pointer = self.market.store.pointer(plan.key)
        self.last_closed: int | None = int(pointer["last"]) if pointer and pointer.get("last") is not None else None
        self.unwritten: bars.Columns = bars.empty()
        self.provisional: bars.Columns = bars.empty()  # rows sent before the source's publish cutoff
        self.state, self.problem = "connecting", None
        self.delay_minutes = None
        self.mode = "live"
        self.task: asyncio.Task | None = None
        self.writer: asyncio.Task | None = None
        self.closer: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.subscribed = False

    async def attach(self, session: SeriesSession) -> None:
        if self.closer:
            self.closer.cancel()
            self.closer = None
        self.sessions.add(session)
        if self.task is None or self.task.done():
            self.state, self.problem, self.subscribed = "connecting", None, False
            session.set_status(self.state, self.problem)
            self.task = asyncio.ensure_future(self.run())
            self.writer = asyncio.ensure_future(self.write_loop())
        elif self.subscribed:
            self.live.market.track_task(asyncio.ensure_future(self.join(session)))
        else:
            session.set_status(self.state, self.problem)

    async def join(self, session: SeriesSession) -> None:
        """A session joining a live upstream says live only after its caught-up bars went out."""
        await self.catch_up()
        if session in self.sessions:
            session.set_status(self.state, self.problem)

    def detach(self, session: SeriesSession) -> None:
        self.sessions.discard(session)
        if not self.sessions:
            unhealthy = self.state in ("connecting", "recovering", "failed") or (
                self.task is not None and self.task.done()
            )
            if unhealthy:
                if self.closer is not None:
                    self.closer.cancel()
                    self.closer = None
                if self.live.upstreams.get(self.key) is self:
                    del self.live.upstreams[self.key]
                self.live.market.track_task(asyncio.ensure_future(self.stop()))
            elif self.closer is None:
                self.closer = asyncio.ensure_future(self._close_later())

    async def _close_later(self) -> None:
        await asyncio.sleep(self.live.grace)
        if not self.sessions:
            await self.stop()
            self.live.upstreams.pop(self.key, None)

    async def stop(self) -> None:
        for task in (self.task, self.writer):
            if task is not None:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await self.flush()

    def set_state(self, state: str, problem: dict | None = None) -> None:
        self.state, self.problem = state, problem
        for session in tuple(self.sessions):
            session.set_status(state, problem)

    async def _handle_run_error(self, exc: Exception, attempt: int) -> bool:
        """Handle a run() error: return True if fatal (caller should exit), else sleep backoff and return False."""
        if not isinstance(exc, MarketError):
            log.exception("Live stream %s failed", self.key)
            exc = MarketError("source_unavailable", t("Can't reach {Source}. Check your network or proxy.",
                                  Source=self.market.source_ref(self.source_id)["name"]),
                              source_id=self.source_id)
        self.subscribed = False
        if exc.code in FATAL:
            if self.writer is not None and not self.writer.done():
                self.writer.cancel()
            self.set_state("failed", exc.problem())
            return True
        self.set_state("connecting" if self.state == "connecting" else "recovering", exc.problem())
        delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
        if exc.retry_at:
            delay = max(delay, (exc.retry_at - now_ns()) / 1e9)
        self.market.registry.unreached(self.source_id, exc, now_ns() + int(delay * 1e9))
        await asyncio.sleep(delay)
        return False

    async def run(self) -> None:
        attempt = 0
        registry = self.market.registry
        target = None
        while True:
            try:
                if target is None:
                    target = await in_worker(self.market.data.target, self.instrument, self.environment, self.source_id)
                entry = registry.entry(self.source_id)
                events = entry.source.live(self.source_id, target, self.plan.kind, self.plan.base,
                                           self.plan.series.priceBasis)
                async for event in events:
                    kind = event["type"]
                    if kind == "subscribed":
                        attempt = 0
                        registry.reached(self.source_id)
                        self.delay_minutes = event.get("delayMinutes")
                        self.mode = "delayed" if event.get("mode") == "delayed" else "live"
                        await self.catch_up()
                        self.subscribed = True
                        self.set_state(self.mode)
                    elif kind == "gap":
                        self.subscribed = False
                        problem = event.get("problem")
                        if problem is not None and problem["code"] in FATAL:  # a reconnect the source refused
                            if self.writer is not None and not self.writer.done():
                                self.writer.cancel()
                            self.set_state("failed", problem)
                            return
                        self.set_state("connecting" if self.state == "connecting" else "recovering", problem)
                    elif kind == "bar":
                        await self.on_bar(event["row"], event["closed"])
                raise MarketError("source_unavailable", t("Reconnecting…"),
                                  source_id=self.source_id)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                exc = MarketError("source_unavailable", t("Reconnecting…"), source_id=self.source_id)
                if await self._handle_run_error(exc, attempt):
                    return
                attempt += 1
            except Exception as exc:  # noqa: BLE001 - a live stream never dies of an unexpected error
                if await self._handle_run_error(exc, attempt):
                    return
                attempt += 1

    async def on_bar(self, row: dict, closed: bool) -> None:
        if closed:
            if self.last_closed is not None and row["time"] <= self.last_closed:
                return
            self.last_closed = row["time"]
            self.unwritten = bars.merge(self.unwritten, _row_columns(row))
            for session in tuple(self.sessions):
                await session.on_closed(row)
        else:
            if self.last_closed is not None and row["time"] <= self.last_closed:
                return
            for session in tuple(self.sessions):
                await session.on_forming(row)

    async def catch_up(self) -> None:
        """Fill the live base from where the sessions need it up to the last closed bar."""
        async with self.lock:
            data = self.market.data
            now = now_ns()
            step = timeframe_nanoseconds(self.plan.base)
            end = data.closed_until(self.instrument, self.plan.base, data.published_through(self.plan, now))
            wanted = [moment for session in self.sessions if (moment := session.need_from()) is not None]
            start = min(wanted) if wanted else end
            if start < end:
                await self.flush()
                rows = self.plan.period.get("requestRows") if self.plan.period else None
                if rows:
                    start = max(start, end - CATCH_UP_REQUESTS * rows * step)
                try:
                    result = await data.fill(self.plan, start, end, limit=None)
                except MarketError as exc:
                    self.problem = exc.problem()
                    result = Fill("failed", self.problem)
                if result.problem is not None:  # every session reading these rows has a hole
                    for session in tuple(self.sessions):
                        session.missed(start, end)
                pointer = self.market.store.pointer(self.plan.key)
                if pointer and pointer.get("last") is not None:
                    last = int(pointer["last"])
                    self.last_closed = last if self.last_closed is None else max(self.last_closed, last)
        for session in tuple(self.sessions):
            await session.on_filled()

    async def write_loop(self) -> None:
        while True:
            await asyncio.sleep(WRITE_EVERY)
            for session in tuple(self.sessions):
                session._recheck_market_open()
            await self.flush()
            problem = await self.settle()
            if problem is not None and problem["code"] in FATAL:
                self.task.cancel()
                self.set_state("failed", problem)
                return

    async def flush(self) -> None:
        rows = self.unwritten
        if not bars.length(rows):
            return
        # Rows not yet past the publish cutoff are stored but not counted as fetched: once past it, the next read
        # fetches them from history and the final values replace them.
        cutoff = self.market.data.published_through(self.plan, now_ns())
        # Coinbase's WebSocket supplies trades, and a subscription can begin partway into a minute.
        # Only REST can declare that minute final, even when the next trade arrives after its close.
        provisional = rows["close_time"] > cutoff
        if self.source_id == "coinbase" and self.plan.base == "1m":
            provisional[:] = True
        spans = [(int(a), int(b)) for a, b in zip(rows["time"][~provisional], rows["close_time"][~provisional], strict=True)]
        def write():  # the revision lists the instrument's stored series (a directory): in the worker too
            revision = self.market.next_revision(self.instrument["instrumentId"])
            self.market.store.write(self.plan.key, rows, fetched=spans, none=[], source=self.source_id,
                                    revision=revision)
        await in_worker(write)
        self.provisional = bars.merge(self.provisional, bars.take(rows, provisional))
        written = rows["time"]
        if bars.length(self.unwritten):
            self.unwritten = bars.take(self.unwritten, ~np.isin(self.unwritten["time"], written))


    async def settle(self) -> dict | None:
        """Rows sent before the source published them are fetched again once it has (Yahoo's daily bar four hours
        after the close, the Hong Kong closing auction): when the final values differ from what went out, every
        session gets a replace. A fetch that fails keeps the rows for the next settle and returns its problem."""
        rows = self.provisional
        if not bars.length(rows):
            return None
        data = self.market.data
        due = rows["close_time"] <= data.published_through(self.plan, now_ns())
        if not due.any():
            return None
        sent = bars.take(rows, due)
        start, end = int(sent["time"][0]), int(sent["time"][-1]) + 1
        fill = await data.fill(self.plan, start, end, limit=None)
        if fill.problem is not None:
            return fill.problem
        self.provisional = bars.take(self.provisional, ~np.isin(self.provisional["time"], sent["time"]))
        final = await in_worker(self.market.store.read, self.plan.key, start, end)
        if not _same_rows(sent, final):
            for session in tuple(self.sessions):
                session.broadcast({"type": "_replace"})
        return None


class TencentUpstream(Upstream):
    """A shared, memory-only tail. The original provider owns all historical rows and revisions."""

    snapshot: tuple[int, bars.Columns] | None = None

    async def join(self, session: SeriesSession) -> None:
        async with self.lock:
            if session in self.sessions:
                if self.snapshot is not None:
                    await self._deliver(session, *self.snapshot)
                session.set_status(self.state, self.problem)

    async def _deliver(self, session: SeriesSession, stamp: int, raw: bars.Columns) -> None:
        if self.plan.base == "1d" and session.target != "1d":
            # Week/month bars also need the preceding sessions from the daily history.
            row = {key: values[-1].item() for key, values in raw.items()}
            if stamp >= row["close_time"]:
                await session.on_closed(row)
            else:
                await session.on_forming(row)
            return
        rows = await in_worker(session._render, raw)
        if session not in self.sessions or not bars.length(rows):
            return
        closed = rows["close_time"] <= stamp
        if closed.any():
            session._append(bars.take(rows, closed))
        if closed[-1]:
            session.forming = None
        elif session.last_closed is None or rows["time"][-1] > session.last_closed:
            session._update(rows)

    async def run(self) -> None:
        registry = self.market.registry
        source = registry.entry(self.source_id).source
        attempt = 0
        while True:
            now = now_ns()
            midnight = (now + 8 * 3600 * NS) // DAY_NS * DAY_NS - 8 * 3600 * NS
            opens, closes = calendars.bar_grid("XSHG", "1m", midnight, midnight + DAY_NS)
            active = bool(np.any((opens <= now) & (now < closes)))
            past = closes[closes <= now]
            cutoff = int(past[-1]) if len(past) else 0
            if not registry.enabled(self.source_id):
                self.snapshot = None
                self.subscribed = False
                self.set_state("history_only")
                await asyncio.sleep(source.poll_seconds)
                continue
            # During lunch and after the close, obtain the last completed bar once, then
            # check the clock locally. Do not turn yesterday's snapshot into a live tick.
            if (not active and self.snapshot is not None
                    and (self.snapshot[0] >= cutoff or now - cutoff >= 120 * NS)):
                self.set_state("market_closed")
                await asyncio.sleep(source.poll_seconds)
                continue
            try:
                stamp, rows = await registry.call(self.source_id, "chart_snapshot", self.instrument,
                                                  self.plan.base, priority=LIVE)
                now = now_ns()
                if (stamp > now + 5 * NS or (active and stamp < max(int(opens[0]), now - 90 * NS))
                        or (self.snapshot is not None and stamp < self.snapshot[0])
                        or (self.plan.base == "1m" and active and rows["close_time"][-1] < stamp - 60 * NS)):
                    raise MarketError("no_data", t("No quote returned for {symbol}", symbol=self.instrument["symbol"]),
                                      source_id=self.source_id)
                async with self.lock:
                    if self.snapshot is not None and stamp - self.snapshot[0] > 90 * NS and self.state == "live":
                        self.set_state("recovering")
                    self.snapshot = stamp, rows
                    for session in tuple(self.sessions):
                        await self._deliver(session, stamp, rows)
                    self.subscribed = True
                    self.set_state("live" if active else "market_closed")
                attempt = 0
                await asyncio.sleep(source.poll_seconds)
            except Exception as exc:
                if await self._handle_run_error(exc, attempt):
                    return
                attempt += 1


def _same_rows(a: bars.Columns, b: bars.Columns) -> bool:
    if not b or bars.length(a) != bars.length(b) or not np.array_equal(a["time"], b["time"]):
        return False
    return all(np.array_equal(a[name], b[name], equal_nan=True) for name in bars.BAR_COLUMNS[2:])


# ── the manager ────────────────────────────────────────────────────────────


class Sessions:
    def __init__(self, market):
        self.market = market
        self.sessions: dict[tuple, SeriesSession] = {}
        self.upstreams: dict[tuple, Upstream] = {}
        self.grace = GRACE

    def open(self, params: dict):
        return self._items(params)

    async def _items(self, params: dict):
        session = await self._session(params)
        consumer = session.add()
        try:
            while True:
                yield await consumer.next()
        finally:
            session.remove(consumer)

    async def _session(self, params: dict) -> SeriesSession:
        data = self.market.data
        instrument = await in_worker(self.market.instrument_record, params["instrument"])
        series = MarketSeries.from_wire(params["series"])
        if series.instrumentId != params["instrument"]["instrumentId"]:
            raise MarketError("invalid_input", t("series.instrumentId does not name the instrument"))
        if instrument["instrumentId"] != series.instrumentId:
            from .data import _rebase
            series = _rebase(series, instrument)
        environment = params.get("environment", "production")
        warmup = int(params.get("warmup", 500))
        if series.capability != "ohlcv":
            from . import live_aux
            if series.capability not in live_aux.OBSERVATIONS:
                raise MarketError("unsupported", t("Live {capability} sessions are not available", capability=series.capability))
            depth = int(params.get("depth") or 0)
            key = (series.seriesId, environment, depth)
            session = self.sessions.get(key)
            if session is not None and (session.state == "failed" or (session.task is not None and session.task.done())):
                self.sessions.pop(key, None)
                await session.end()
                if session.source_id in self.market.registry.entries:
                    self.market.registry.entry(session.source_id).failed = None
                if instrument["identityVersion"] == 1 and instrument["venueId"] in self.market.registry.entries:
                    self.market.registry.entry(instrument["venueId"]).failed = None
                if series.capability in live_aux.STORED:
                    from .store import SeriesKey
                    aux_key = SeriesKey(instrument["instrumentId"], series.capability, series.priceBasis,
                                        series.sessionScope, series.timeframe, series.importId, environment)
                    await in_worker(self.market.store.clear_region_refusals, [aux_key])
                session = None
            if session is None:
                source_id = live_aux.source_for(self.market, instrument, series.capability)
                session = live_aux.AuxSession(self, key, instrument, series, environment, warmup, depth, source_id)
                self.sessions[key] = session
                try:
                    await session.begin()
                except BaseException:
                    if self.sessions.get(key) is session:
                        del self.sessions[key]
                    await session.end()
                    raise
            return session
        key = (series.seriesId, environment)
        session = self.sessions.get(key)
        if session is not None:
            upstream = session.upstream
            dead = (
                session.state == "failed"
                or (upstream is not None and (
                    upstream.state == "failed"
                    or (upstream.task is not None and upstream.task.done())
                ))
            )
            if not dead:
                return session
            self.sessions.pop(key, None)
            if upstream is not None and upstream.source_id in self.market.registry.entries:
                self.market.registry.entry(upstream.source_id).failed = None
            await session.end()
        start = int(params["start"]) if params.get("start") else None
        plan = await in_worker(data.plan, instrument, series, start, environment=environment)
        await in_worker(self.market.store.clear_region_refusals, [plan.key])
        session = self.sessions.get(key)  # another subscriber may have opened it meanwhile
        if session is not None:
            return session
        session = SeriesSession(self, key, instrument, series, plan, environment, warmup, start)
        self.sessions[key] = session
        try:
            await session.begin()
        except BaseException:
            if self.sessions.get(key) is session:
                del self.sessions[key]
            await session.end()
            raise
        return session

    def series_replaced(self, key) -> None:
        """A stored series was swapped whole (another source): its sessions re-plan, rebind upstream and resend a replace."""
        for session in list(self.sessions.values()):
            plan = getattr(session, "plan", None)
            if plan is None or plan.key != key:
                continue
            old_source = plan.source_id
            session.plan = self.market.data.plan(session.instrument, session.series, session.start, environment=session.environment)
            if session.plan.source_id != old_source:
                if session.upstream is not None:
                    session.upstream.detach(session)
                    session.upstream = None
                    session.live_plan = None
                fresh = self.upstream_for(session)
                if fresh is not None:
                    session.upstream = fresh
                    session.live_plan = fresh.plan
                    self.market.track_task(asyncio.ensure_future(fresh.attach(session)))
                else:
                    session.set_status("history_only")
            session.revision = None
            session.broadcast({"type": "_replace"})

    def session_idle(self, session: SeriesSession) -> None:
        if self.sessions.get(session.key) is session:
            del self.sessions[session.key]
        self.market.track_task(asyncio.ensure_future(session.end()))

    def upstream_for(self, session: SeriesSession) -> Upstream | None:
        plan = session.plan
        registry = self.market.registry
        instrument = session.instrument
        tencent = registry.entries.get("tencent")
        if (instrument.get("venueId") == "CN" and instrument.get("assetClass") == "equity"
                and not instrument.get("delistedAt") and not instrument.get("retiredAt")
                and (instrument["symbol"].endswith((".SH", ".SZ"))
                     or (instrument["symbol"].endswith(".BJ") and not bars.is_intraday(session.target)))
                and not instrument["symbol"].startswith(("200", "900", "43", "83", "87"))
                and session.series.priceBasis == "last" and session.series.sessionScope == "regular"
                and plan.source_id in ("baostock", "sina", "yfinance", None) and not session.series.importId
                and tencent is not None and registry.usable(tencent) and "quotes" not in tencent.denied_kinds):
            base = "1m" if bars.is_intraday(session.target) else "1d"
            key = ("tencent", instrument["instrumentId"], plan.kind, base, "last", "regular", session.environment)
            if key not in self.upstreams:
                live_plan = dc_replace(plan, source_id="tencent", base=base,
                                       key=dc_replace(plan.key, timeframe=base), period=None)
                self.upstreams[key] = TencentUpstream(self, key, "tencent", instrument, live_plan, session.environment)
            return self.upstreams[key]
        if plan.source_id is None or plan.source_id.startswith("import:"):
            return None
        entry = registry.entries.get(plan.source_id)
        if entry is None or "live" not in entry.descriptor["supports"]:
            return None
        row = registry.row(plan.source_id, session.instrument, plan.kind, plan.base)
        if not row or row.get("live", "none") == "none":
            return None
        periods = live_periods(row)
        target = session.target
        if plan.base in periods:
            base = plan.base
        else:
            dividing = [tf for tf in periods if bars.divides(tf, target, session.instrument["calendarId"])]
            if not dividing:
                return None
            base = min(dividing, key=lambda tf: timeframe_nanoseconds(tf) or 0)
        series = session.series
        key = (plan.source_id, session.instrument["instrumentId"], plan.kind, base, series.priceBasis,
               series.sessionScope, session.environment)
        upstream = self.upstreams.get(key)
        if upstream is None:
            store_key = SeriesKey(session.instrument["instrumentId"], series.capability, series.priceBasis,
                                  series.sessionScope, base, environment=session.environment)
            period = next((p for p in registry.periods(plan.source_id, session.instrument, plan.kind)
                           if p["timeframe"] == base), None)
            live_plan = Plan(session.instrument, series, plan.kind, store_key, base, plan.source_id, period)
            upstream = Upstream(self, key, plan.source_id, session.instrument, live_plan, session.environment)
            self.upstreams[key] = upstream
        return upstream

    def retry_region_refusals(self, source_id: str | None = None) -> None:
        from .live_aux import AuxSession

        streams = [*self.upstreams.values(), *(s for s in self.sessions.values() if isinstance(s, AuxSession))]
        for stream in streams:
            if source_id is not None and stream.source_id != source_id:
                continue
            entry = self.market.registry.entries.get(stream.source_id)
            if source_id is None and entry is not None and entry.descriptor.get("localGateway"):
                continue
            has_consumers = bool(stream.consumers) if isinstance(stream, AuxSession) else bool(stream.sessions)
            if not has_consumers:
                continue
            region_refused = stream.state == "failed" and stream.problem and stream.problem.get("status") in (403, 451)
            stuck = (
                stream.state in ("connecting", "recovering")
                or (stream.state != "failed" and stream.task is not None and stream.task.done())
            )
            if not (region_refused or stuck):
                continue
            prev = stream.task
            if prev is not None and not prev.done():
                prev.cancel()
            next_state = "connecting" if stream.state == "connecting" else "recovering"
            if isinstance(stream, AuxSession):
                stream.set_status(next_state)
                if stream.follower is not None and stream.follower.done():
                    stream.follower = asyncio.create_task(stream._follow_stored())
            else:
                stream.subscribed = False
                stream.set_state(next_state)
                if stream.writer is None or stream.writer.done():
                    stream.writer = asyncio.create_task(stream.write_loop())

            async def _restart(old_task, runner):
                if old_task is not None and not old_task.done():
                    await asyncio.gather(old_task, return_exceptions=True)
                await runner()

            stream.task = asyncio.create_task(_restart(prev, stream.run))
        for session in self.sessions.values():
            if isinstance(session, SeriesSession) and session.holes:
                session._mend_wake.set()

    def forming(self, series: MarketSeries, environment: str) -> dict | None:
        # Keys start with the series id: (series, environment) for bars, plus the book depth for observations.
        for key, session in self.sessions.items():
            if key[:2] == (series.seriesId, environment):
                return session.forming
        return None

    async def close(self) -> None:
        for session in list(self.sessions.values()):
            await session.end()
        for upstream in list(self.upstreams.values()):
            await upstream.stop()
        self.sessions.clear()
        self.upstreams.clear()
