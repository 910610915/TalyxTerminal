"""Unified archive-and-API fetcher, streaming disk-staged source replacement, and payment remedy factory.

``ArchiveFetcher`` owns the single month-archive -> day-archive -> API fallback loop used by incremental
reads/fetches, depth-upgrade replacements, and background source switches (``admin.switch``). Replacement
writes chunks directly to disk via ``SeriesStore.begin_replace`` without buffering full series in RAM.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from dataclasses import replace as dc_replace
from typing import Any, cast

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import MarketInstrument, ohlcv_series

from . import bar_gaps, bars, derived, fill_coord
from .common import DAY_NS, MarketError, iso_of_ns
from .common import now_ns as _common_now_ns
from .data_plan import FetchPlan, Planner, _is_subminute, _problem_error
from .planner import RETRY_REFUSED as _PLANNER_RETRY_REFUSED
from .planner import Unit
from .routing import FREE_BILLING, PRIORITY, BillingPolicy, in_worker
from .sources.base import Target
from .store import SeriesKey, Spans

_FAILOVER_ERRORS = {"forbidden", "network_unreachable", "source_unavailable", "rate_limited", "timeout"}
READ_REQUEST_LIMIT = 50
WINDOW_FILL_LIMIT = 400
FIRST_PAGE_MAX_ROWS = 1_000
MAX_PAGE = 10_000
_SKIP_UNAVAIL_ON_API_REFUSAL: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "market_skip_unavail_on_api_refusal", default=False
)


@dataclass
class Fill:
    state: str
    problem: dict | None = None
    requests: int = 0

    def wire(self) -> dict:
        return {"state": self.state, "problem": self.problem}


def _expand_subminute_day_archive_units(plan: FetchPlan, layers, units: list[Unit]) -> list[Unit]:
    """Expand partial published day-archive units on single-file daily zips so one download caches all 24h.

    Multi-request daily archives (e.g. Dukascopy's 24 independent hourly ``.bi5`` files with ``requestsPerDay > 1``)
    must NOT be expanded to a full day on a partial read.
    """
    if layers is None or plan.kind != "bars" or not _is_subminute(plan.base):
        return units
    if int((plan.period or {}).get("requestsPerDay") or 1) > 1:
        return units
    expanded: list[Unit] = []
    seen_days: set[int] = set()
    for unit in units:
        if (
            unit.archive is not None
            and unit.archive[0] == "day"
            and unit.retry_at is None
            and not unit.none
            and (unit.end - unit.start) < DAY_NS
        ):
            day_first = unit.archive[1]
            if day_first in seen_days:
                continue
            seen_days.add(day_first)
            expanded.append(Unit(day_first, day_first + DAY_NS, unit.archive))
        else:
            expanded.append(unit)
    return expanded


def resolve_history_step(history, cursor: int, end_cursor: int) -> tuple[str, int, int, int | None]:
    """Unified ``fetched_start`` / ``next`` boundary rule shared by ``ArchiveFetcher`` and ``Microstructure``."""
    if history.fetched_start is not None:
        if history.fetched_start >= end_cursor:
            return "stop_unfetched", end_cursor, end_cursor, None
        if cursor < history.fetched_start < end_cursor:
            if getattr(history, "stop_after_chunk", False):
                return "backward_stop", history.fetched_start, end_cursor, None
            return "backward", history.fetched_start, end_cursor, None
    stop = history.next if history.next is not None else end_cursor
    return "forward", cursor, stop, history.next


def build_payment_required_remedy(
    *,
    request: dict[str, Any] | None = None,
    instrument: dict[str, Any] | None = None,
    kind: str | None = None,
    timeframe: str | None = None,
    price_basis: str = "last",
    start: int | None = None,
    end: int | None = None,
    source_id: str | None = None,
    paid_sources: list[str] | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Single canonical ``payment_required`` Remedy factory aligned with ``Fetch`` and ``market.fetch_confirm``."""
    if request is not None:
        req_input: dict[str, Any] = {**request, "billing": "paid"}
    else:
        inst = instrument or {}
        eff_kind = kind or "bars"
        data_spec: dict[str, Any] = {"kind": eff_kind}
        if eff_kind == "bars":
            data_spec["timeframe"] = timeframe or "1d"
            if price_basis and price_basis != "last":
                data_spec["priceBasis"] = price_basis
        sym = (
            f"{inst['venueId']}:{inst['symbol']}"
            if inst.get("identityVersion") == 1 and inst.get("venueId")
            else str(inst.get("symbol") or "")
        )
        req_input = {"symbols": [sym], "data": [data_spec], "billing": "paid"}
        if start is not None:
            req_input["start"] = (iso_of_ns(max(start, 0)) or "")[:10]
        if end is not None:
            req_input["end"] = (iso_of_ns(max(end - 1, start or 0, 0)) or "")[:10]
    props: dict[str, Any] = {"request": req_input}
    if source_id:
        props["sourceId"] = source_id
    resolved_paid = list(dict.fromkeys(paid_sources or ([source_id] if source_id else [])))
    if resolved_paid:
        props["paidSources"] = resolved_paid
    return {
        "label": label or t("Check cost and fetch"),
        "action": "market.fetch",
        "input": req_input,
        "view": "market.fetch_confirm",
        "props": props,
    }


def build_payment_remedy(plan: FetchPlan, start: int, end: int) -> dict[str, Any]:
    """Convenience wrapper building the canonical ``payment_required`` Remedy from a ``FetchPlan``."""
    return build_payment_required_remedy(
        instrument=plan.instrument,
        kind=plan.kind,
        timeframe=plan.base or (plan.series.timeframe if plan.series else None),
        price_basis=plan.series.priceBasis if plan.series else "last",
        start=start,
        end=end,
        source_id=plan.source_id,
    )


def build_resume_paid_remedy(job_id: str) -> dict[str, Any]:
    """Canonical Remedy directing a paid interrupted download to ``downloads(op='resume_paid')``."""
    return {
        "label": t("Review cost and resume"),
        "action": "market.downloads",
        "input": {"operation": {"op": "resume_paid", "jobId": job_id}},
        "view": "market.fetch_confirm",
        "props": {"jobId": job_id},
    }


class _IncrementalFillSink:
    """Commit sink for incremental ``ArchiveFetcher.fill()``."""

    def __init__(
        self,
        fetcher: ArchiveFetcher,
        plan: FetchPlan,
        layers,
        target: Target,
        billing: BillingPolicy,
        *,
        has_archives: bool,
        api_refusal: tuple[int, dict] | None,
        priority: int,
        skip_unavail: bool,
        progress,
    ):
        self.fetcher = fetcher
        self.plan = plan
        self.layers = layers
        self.target = target
        self.billing = billing
        self.has_archives = has_archives
        self.api_refusal = api_refusal
        self.use_api = api_refusal is None
        self.priority = priority
        self.skip_unavail = skip_unavail
        self.progress = progress
        self.requests = 0
        self.problems: list[dict] = []

    async def execute_unit(self, unit: Unit, cause: MarketError | None = None) -> dict | None:
        if unit.retry_at is not None or unit.none:
            return await self.on_terminal(unit, cause)
        deduped, peer_problem = await self.fetcher._coord.execute_unit(
            self.plan.key,
            unit.start,
            unit.end,
            unit.archive,
            self.priority,
            lambda: self.fetcher._walk_archive_unit(self, unit, cause),
            source_id=self.plan.source_id,
            persist_refusal=not (unit.archive is None and self.skip_unavail),
        )
        if deduped and peer_problem is not None:
            self.problems.append(peer_problem)
        return peer_problem

    async def run_children(self, children: list[Unit], cause: MarketError | None) -> dict | None:
        if not children:
            return None
        probs = await asyncio.gather(*(self.execute_unit(child, cause) for child in children))
        return next((p for p in probs if p is not None), None)

    async def fetch_page(self, cursor: int, stop: int, archive):
        history = await self.fetcher.market.registry.call(
            self.plan.source_id, "history", self.target, self.plan.kind, self.plan.base,
            self.plan.key.price_basis, cursor, stop, archive, billing=self.billing,
        )
        self.requests += 1
        if self.plan.kind == "bars" and bars.inconsistent(history.columns).any():
            history = await self.fetcher.market.registry.call(
                self.plan.source_id, "history", self.target, self.plan.kind, self.plan.base,
                self.plan.key.price_basis, cursor, stop, archive, billing=self.billing,
            )
            self.requests += 1
        if self.progress:
            self.progress(self.requests)
        return history

    async def on_terminal(self, unit: Unit, cause: MarketError | None) -> dict | None:
        if cause is not None:
            return await self.on_error(unit.start, unit.end, cause, is_api=False)
        if self.api_refusal is not None and self.layers is not None and unit.end > self.layers.api_from:
            if unit.start < self.layers.api_from:
                if unit.none:
                    await self.fetcher._write_fill_state_locked(self.plan, "none", unit.start, self.layers.api_from)
                else:
                    late_prob = MarketError(
                        "no_data", t("Fills in later"), source_id=self.plan.source_id, retry_at=unit.retry_at
                    ).problem()
                    await self.fetcher._write_fill_state_locked(
                        self.plan, "unavailable", unit.start, self.layers.api_from, unit.retry_at, late_prob
                    )
            refusal_retry, refusal_problem = self.api_refusal
            await self.fetcher._write_fill_state_locked(
                self.plan, "unavailable", max(unit.start, self.layers.api_from), unit.end, refusal_retry, refusal_problem
            )
            self.problems.append(refusal_problem)
            return refusal_problem
        if unit.none:
            await self.fetcher._write_fill_state_locked(self.plan, "none", unit.start, unit.end)
            return None
        problem = MarketError("no_data", t("Fills in later"), source_id=self.plan.source_id, retry_at=unit.retry_at).problem()
        await self.fetcher._write_fill_state_locked(self.plan, "unavailable", unit.start, unit.end, unit.retry_at, problem)
        self.problems.append(problem)
        return problem

    async def on_chunk(self, history, start: int, end: int, *, exclude_spans: Sequence[tuple[int, int]] = ()) -> None:
        await self.fetcher._write_fill_state_locked(
            self.plan, "commit", history, start, end, exclude_spans=exclude_spans
        )

    async def on_stop_unfetched(self, history, end_cursor: int) -> None:
        if history.unavailable or history.none or bars.length(history.columns):
            await self.fetcher._write_fill_state_locked(self.plan, "commit", history, end_cursor, end_cursor)

    async def on_error(self, a: int, b: int, exc: MarketError, *, is_api: bool) -> dict:
        prob = exc.problem()
        if exc.code == "forbidden":
            retry_at = self.fetcher.now() + self.fetcher.retry_refused_ns()
            if is_api and self.has_archives and exc.status in (403, 451):
                self.fetcher.record_api_refusal(self.plan, retry_at, prob)
            if not (is_api and self.skip_unavail):
                await self.fetcher._write_fill_state_locked(self.plan, "unavailable", a, b, retry_at, prob)
        self.problems.append(prob)
        return prob


class _StreamingReplaceSink:
    """Disk-streaming sink for ``ArchiveFetcher.replace_series()`` via ``SeriesStore.begin_replace``."""

    def __init__(
        self,
        fetcher: ArchiveFetcher,
        plan: FetchPlan,
        layers,
        target: Target,
        billing: BillingPolicy,
        tx,
        *,
        cutoff_ns: int | None,
        progress,
    ):
        self.fetcher = fetcher
        self.plan = plan
        self.layers = layers
        self.target = target
        self.billing = billing
        self.tx = tx
        self.cutoff_ns = cutoff_ns
        self.progress = progress
        self.use_api = True
        self.requests = 0
        self.problems: list[dict] = []
        self.actions: list[dict] = []

    async def execute_unit(self, unit: Unit, cause: MarketError | None = None) -> dict | None:
        return await self.fetcher._walk_archive_unit(self, unit, cause)

    async def run_children(self, children: list[Unit], cause: MarketError | None) -> dict | None:
        first_prob: dict | None = None
        for child in children:
            prob = await self.execute_unit(child, cause)
            if prob is not None and first_prob is None:
                first_prob = prob
        return first_prob

    async def fetch_page(self, cursor: int, stop: int, archive):
        history = await self.fetcher.market.registry.call(
            self.plan.source_id, "history", self.target, self.plan.kind, self.plan.base,
            self.plan.key.price_basis, cursor, stop, archive, billing=self.billing,
        )
        self.requests += 1
        if self.progress:
            self.progress(self.requests)
        return history

    async def on_terminal(self, unit: Unit, cause: MarketError | None) -> dict | None:
        if cause is not None:
            return await self.on_error(unit.start, unit.end, cause, is_api=False)
        if unit.none:
            await in_worker(self.tx.write_staged, None, none=[(unit.start, unit.end)])
            return None
        problem = MarketError(
            "no_data",
            t("Fills in later"),
            source_id=self.plan.source_id,
            retry_at=unit.retry_at,
        ).problem()
        self.problems.append(problem)
        return problem

    async def on_chunk(self, history, start: int, end: int, *, exclude_spans: Sequence[tuple[int, int]] = ()) -> None:
        piece = None
        if bars.length(history.columns):
            piece = bars.window(history.columns, max(start, 0), end)
            if self.cutoff_ns is not None and bars.length(piece) and "close_time" in piece:
                piece = bars.take(piece, piece["close_time"] <= self.cutoff_ns)
            if self.plan.kind == "bars" and bars.length(piece) and bars.inconsistent(piece).any():
                piece = bars.contain(piece)
            if not bars.length(piece):
                piece = None
        span_list = bar_gaps.split_covered_spans(start, end, list(exclude_spans)) if exclude_spans else [(start, end)]
        fetched_spans = [] if history.empty_reason else span_list
        none_spans = span_list if history.empty_reason else []
        await in_worker(self.tx.write_staged, piece, fetched=fetched_spans, none=none_spans)
        extra_actions = history.extra.get("actions")
        if extra_actions:
            self.actions.extend(row for row in extra_actions if start <= int(row["exDate"]) < end)

    async def on_stop_unfetched(self, _history, _end_cursor: int) -> None:
        return None

    async def on_error(self, _a: int, _b: int, exc: MarketError, *, is_api: bool) -> dict:
        prob = exc.problem()
        self.problems.append(prob)
        return prob


class ArchiveFetcher:
    """Single archive/API fill executor with streaming replacement, refusal cooldowns, and store commits."""

    def __init__(
        self,
        market,
        planner: Planner,
        *,
        clock: Callable[[], int] = _common_now_ns,
        retry_refused: Callable[[], int] = lambda: _PLANNER_RETRY_REFUSED,
    ):
        self.market = market
        self.store = market.store
        self.planner = planner
        self._clock = clock
        self._retry_refused = retry_refused
        self._action_locks: dict[str, asyncio.Lock] = {}
        self._locks: dict[SeriesKey, asyncio.Lock] = {}
        self._partial_gaps = bar_gaps.PartialGapTracker()
        self._coord = fill_coord.FillCoordinator()
        self._api_refusals: dict[tuple[str, str], tuple[int, dict]] = {}

    def now(self) -> int:
        return self._clock()

    def retry_refused_ns(self) -> int:
        return int(self._retry_refused())

    def api_scope(self, plan: FetchPlan) -> tuple[str, str]:
        source_id = plan.source_id or ""
        entry = self.market.registry.entries.get(source_id)
        scope = entry.source.rate_limit_scope(source_id, plan.instrument) if entry is not None else "default"
        return (source_id, scope)

    def active_api_refusal(self, plan: FetchPlan, now: int | None = None) -> tuple[int, dict] | None:
        if not plan.source_id:
            return None
        key = self.api_scope(plan)
        entry = self._api_refusals.get(key)
        if entry is None:
            return None
        retry_at, problem = entry
        if retry_at <= (self.now() if now is None else now):
            self._api_refusals.pop(key, None)
            return None
        return retry_at, problem

    def record_api_refusal(self, plan: FetchPlan, retry_at: int, problem: dict) -> None:
        if plan.source_id:
            self._api_refusals[self.api_scope(plan)] = (retry_at, problem)

    def clear_api_refusals(self, *, source_id: str | None = None, scope: tuple[str, str] | None = None) -> None:
        if scope is not None:
            self._api_refusals.pop(scope, None)
            return
        if source_id is None:
            self._api_refusals.clear()
            return
        for key in [k for k in self._api_refusals if k[0] == source_id]:
            self._api_refusals.pop(key, None)

    def target(
        self,
        instrument: dict,
        environment: str,
        source_id: str,
        *,
        key: str | None = None,
        source_key: str | None = None,
    ) -> Target:
        if derived.is_any_global_instrument(instrument):
            return Target(instrument, [], source_key, key=key, environment=environment)
        codes = self.market.identity.codes(instrument["instrumentId"]) if instrument["identityVersion"] == 2 else []
        keys = self.market.identity.external_ids(instrument["instrumentId"])
        chosen_source_key = source_key if source_key is not None else keys.get(source_id)
        return Target(instrument, codes, chosen_source_key, key=key, environment=environment)

    def lock(self, key: SeriesKey) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def _assert_billing_allowed(self, plan: FetchPlan, start: int, end: int, billing: BillingPolicy) -> None:
        entry = self.market.registry.entries.get(plan.source_id)
        if entry is not None and self.market.registry.is_usage_billed(entry) and not billing.is_paid:
            raise MarketError(
                "payment_required",
                t(
                    "{Source} historical data is billed per request; estimate cost and run fetch with billing='paid'",
                    Source=entry.descriptor["name"],
                ),
                source_id=plan.source_id,
                status=402,
                remedy=build_payment_remedy(plan, start, end),
            )

    def _assert_request_limit(self, plan: FetchPlan, estimate: int, limit: int | None) -> None:
        if limit is not None and estimate > limit:
            raise MarketError(
                "fill_too_large",
                t(
                    "Filling this read takes about {estimate} requests to {source_id}; download it with the fetch action first",
                    estimate=estimate,
                    source_id=plan.source_id,
                ),
                source_id=plan.source_id,
                details={"estimatedRequests": estimate},
            )

    async def _walk_archive_unit(self, sink, unit: Unit, cause: MarketError | None = None) -> dict | None:
        """Single unified month -> day -> API recursive archive walker shared by fill and streaming replace."""
        if unit.none or unit.retry_at is not None:
            return await sink.on_terminal(unit, cause)
        cursor, end_cursor, unit_problem = unit.start, unit.end, None
        layers = sink.layers
        try:
            while cursor is not None and cursor < end_cursor:
                try:
                    history, lost = await sink.fetch_page(cursor, end_cursor, unit.archive), None
                except MarketError as exc:
                    if exc.status in (403, 451) or unit.archive is None or layers is None:
                        raise
                    history, lost = None, exc
                if lost is not None or history is None or history.missing:
                    if layers is None:
                        return await sink.on_error(cursor, end_cursor, lost, is_api=(unit.archive is None)) if lost else unit_problem
                    children = layers.below(Unit(cursor, end_cursor, unit.archive), api=sink.use_api)
                    child_prob = await sink.run_children(children, lost)
                    return unit_problem or child_prob
                action, commit_start, commit_end, next_cursor = resolve_history_step(history, cursor, end_cursor)
                if action == "stop_unfetched":
                    await sink.on_stop_unfetched(history, end_cursor)
                    break
                if action == "backward_stop":
                    await sink.on_chunk(history, commit_start, commit_end)
                    break
                if action == "backward":
                    await sink.on_chunk(history, commit_start, commit_end)
                    end_cursor = commit_start
                    continue
                unanswered: list[Unit] = []
                if unit.archive is not None and history.empty_reason is None and layers is not None:
                    times = history.columns["time"] if bars.length(history.columns) else []
                    unanswered = layers.unanswered(
                        Unit(cursor, min(commit_end, end_cursor), unit.archive), times, history.none, api=sink.use_api
                    )
                exclude = [(item.start, item.end) for item in unanswered if item.end > item.start]
                await sink.on_chunk(history, commit_start, commit_end, exclude_spans=exclude)
                if unanswered:
                    child_prob = await sink.run_children(unanswered, None)
                    unit_problem = unit_problem or child_prob
                cursor = next_cursor
        except MarketError as exc:
            return await sink.on_error(cursor, end_cursor, exc, is_api=(unit.archive is None))
        return unit_problem

    async def replace_series(
        self,
        plan: FetchPlan,
        spans: list[tuple[int, int]],
        *,
        billing: BillingPolicy = FREE_BILLING,
        min_overlap: float | None = None,
        fallback_from: str | None = None,
        cutoff_ns: int | None = None,
        limit: int | None = None,
        progress=None,
    ) -> tuple[Fill, bool]:
        """Stream whole-series replacement directly to disk via ``SeriesStore.begin_replace`` and swap atomically."""
        if not spans or plan.source_id is None:
            return Fill("not_needed"), False
        now = self.now() if cutoff_ns is None else cutoff_ns
        self._assert_billing_allowed(plan, spans[0][0], spans[-1][1], billing)
        layers = self.planner.layers(plan, now)
        units = layers.units(spans) if layers is not None else [Unit(a, b) for a, b in spans]
        self._assert_request_limit(plan, layers.requests(units) if layers is not None else len(units), limit)
        target = await in_worker(
            self.target, plan.instrument, plan.key.environment, plan.source_id,
            key=plan.series.key if plan.kind == "derived_value" and plan.series else None,
            source_key=plan.derived_asset,
        )
        tx = self.store.begin_replace(plan.key, plan.source_id)
        sink = _StreamingReplaceSink(
            self, plan, layers, target, billing, tx, cutoff_ns=cutoff_ns, progress=progress
        )
        try:
            for unit in units:
                await sink.execute_unit(unit)
            if sink.problems:
                await in_worker(tx.abort)
                return Fill("failed", sink.problems[0], sink.requests), False
            async with self.lock(plan.key):
                if fallback_from is not None:
                    before = await in_worker(self.store.pointer, plan.key)
                    if not tx.has_rows or (before and before.get("source") not in (None, fallback_from)):
                        await in_worker(tx.abort)
                        return Fill("not_needed", None, sink.requests), False
                committed = await in_worker(tx.commit, min_overlap=min_overlap)
                if committed is None:
                    return Fill("not_needed", None, sink.requests), False
                if sink.actions and committed.get("spans"):
                    revision = await in_worker(self.market.next_revision, plan.instrument["instrumentId"])
                    await in_worker(
                        self.market.actions.write,
                        plan.instrument["instrumentId"],
                        sink.actions,
                        start=committed["spans"][0][0],
                        end=committed["spans"][-1][1],
                        source=plan.source_id,
                        revision=revision,
                    )
        except BaseException:
            await in_worker(tx.abort)
            raise
        if self.market.sessions is not None:
            self.market.sessions.series_replaced(plan.key)
        return Fill("done", None, sink.requests), True

    async def _fill_replace(
        self,
        plan: FetchPlan,
        start: int,
        end: int,
        *,
        billing: BillingPolicy = FREE_BILLING,
        limit: int | None,
        progress=None,
    ) -> Fill:
        now = self.now()
        pointer = await in_worker(self.store.pointer, plan.key)
        full_start, full_end = self.planner.replace_window(plan, start, end, pointer, now)
        if full_end <= full_start:
            return Fill("not_needed")
        layers = self.planner.layers(plan, now)
        reach = layers.reach() if layers is not None else [(full_start, full_end)]
        spans = [(max(full_start, lo), min(full_end, hi)) for lo, hi in reach if full_start < hi and lo < full_end]
        if not spans:
            return Fill("not_needed")
        fill_res, _changed = await self.replace_series(plan, spans, billing=billing, limit=limit, progress=progress)
        return fill_res

    def _source_matches_and_unheld(
        self, plan: FetchPlan, a: int | None = None, b: int | None = None
    ) -> tuple[bool, list[tuple[int, int]]]:
        ptr = self.store.pointer(plan.key)
        if plan.kind == "bars" and ptr and ptr["parts"] and ptr["source"] != plan.source_id:
            return False, []
        if a is None or b is None or b <= a:
            return True, []
        have_spans = [span for span in (ptr["spans"] if ptr else ()) if span[2] == "have"]
        return True, Spans.missing(have_spans, a, b)

    async def _write_fill_state_locked(self, plan: FetchPlan, mode: str, *args, **kwargs) -> None:
        async with self.lock(plan.key):
            if mode == "commit":
                ok, _ = await in_worker(self._source_matches_and_unheld, plan)
                if ok:
                    await self.commit(plan, *args, **kwargs)
                return
            a, b = args[0], args[1]
            ok, spans = await in_worker(self._source_matches_and_unheld, plan, a, b)
            if not ok or not spans:
                return
            if mode == "none":
                await in_worker(self.store.write, plan.key, None, none=spans, source=plan.source_id)
            else:
                retry_at, problem = args[2], args[3]
                unavail = [(lo, hi, retry_at, problem) for lo, hi in spans]
                await in_worker(self.store.write, plan.key, None, unavailable=unavail, source=plan.source_id)

    async def fill(
        self, plan: FetchPlan, start: int, end: int, *, billing: BillingPolicy = FREE_BILLING,
        limit: int | None = READ_REQUEST_LIMIT, progress=None, retry_unavailable: bool = False,
    ) -> Fill:
        result = await self._fill_primary(plan, start, end, billing=billing, limit=limit,
                                          progress=progress, retry_unavailable=retry_unavailable)
        if not (plan.source_id == "baostock" and plan.kind == "bars" and plan.base == "1d"
                and plan.key.price_basis == "last" and plan.instrument.get("venueId") == "CN"
                and plan.instrument.get("assetClass") == "equity"
                and not plan.pinned and not plan.replace_source and not plan.key.import_id):
            return result
        problem = result.problem
        if not problem and result.state == "not_needed":
            problem = await in_worker(self.planner.waiting_problem, plan, start, end)
        if not problem or problem.get("sourceId") != "baostock" or problem.get("code") not in _FAILOVER_ERRORS:
            return result
        registry = self.market.registry
        if not registry.enabled("baostock") or "sina" not in registry.entries or not registry.enabled("sina"):
            return result
        period = self.planner.period_of("sina", plan.instrument, "1d")
        remaining = None if limit is None else limit - result.requests
        if not period or (remaining is not None and remaining < 1):
            return result
        # Never append another vendor's rows under a Baostock label. Stage the entire
        # range, including every cached session, then atomically change its provenance.
        fallback = dc_replace(plan, source_id="sina", period=period, paid_tier=False)
        async with self._coord.track(plan.key):
            pointer = await in_worker(self.store.pointer, plan.key)
            if pointer and pointer.get("source") != "baostock":
                return result
            lo, hi = await in_worker(self.planner.replace_window, fallback, start, end, pointer, self.now())
            if hi <= lo:
                return result
            try:
                other, changed = await self.replace_series(
                    fallback, [(lo, hi)], min_overlap=1.0, fallback_from="baostock",
                    billing=FREE_BILLING, limit=remaining, progress=progress,
                )
            except MarketError as exc:
                if exc.code not in ("fill_too_large", "forbidden", "network_unreachable", "source_unavailable",
                                    "rate_limited", "timeout", "not_found", "unsupported"):
                    raise
                return result
            if changed:
                return Fill("done", None, result.requests + other.requests)
            return Fill(result.state, result.problem or problem, result.requests + other.requests)

    async def _fill_primary(
        self,
        plan: FetchPlan,
        start: int,
        end: int,
        *,
        billing: BillingPolicy = FREE_BILLING,
        limit: int | None = READ_REQUEST_LIMIT,
        progress=None,
        retry_unavailable: bool = False,
    ) -> Fill:
        """Ask the source for what [start, end) is missing, unit by unit at once, committing every answer as it arrives."""
        if plan.source_id is None or plan.source_id.startswith("import:"):
            return Fill("not_needed")
        entry = self.market.registry.entries.get(plan.source_id)
        if entry is not None and self.market.registry.role(plan.source_id) == "disabled":
            return Fill("not_needed")
        self._assert_billing_allowed(plan, start, end, billing)
        if plan.replace_source is not None:
            async with self._coord.track(plan.key):
                return await self._fill_replace(plan, start, end, billing=billing, limit=limit, progress=progress)

        caller_priority = PRIORITY.get()
        skip_unavail = _SKIP_UNAVAIL_ON_API_REFUSAL.get()
        async with self._coord.track(plan.key):
            pointer = await in_worker(self.store.pointer, plan.key)
            if plan.kind == "bars" and pointer and pointer["parts"] and pointer["source"] != plan.source_id:
                if self.planner.is_disabled_source(pointer["source"]):
                    return Fill("not_needed")
                ptr_source = pointer["source"]
                plan = dc_replace(
                    plan,
                    source_id=ptr_source,
                    period=self.planner.period_of(ptr_source, plan.instrument, plan.base or "1d"),
                    paid_tier=self.planner.is_paid_tier(ptr_source),
                )
                self._assert_billing_allowed(plan, start, end, billing)
            now = self.now()
            gaps = await in_worker(self.planner.missing, plan, start, end, retry_unavailable, now=now)
            if not gaps:
                return Fill("not_needed")
            layers = self.planner.layers(plan, now)
            has_archives = bool(layers is not None and layers.archives)
            api_refusal = self.active_api_refusal(plan, now) if has_archives else None
            use_api = api_refusal is None
            units = layers.units(gaps, api=use_api) if layers is not None else [Unit(a, b) for a, b in gaps]
            units = _expand_subminute_day_archive_units(plan, layers, units)
            self._assert_request_limit(plan, layers.requests(units) if layers is not None else len(units), limit)
            target = await in_worker(
                self.target, plan.instrument, plan.key.environment, plan.source_id,
                key=plan.series.key if plan.kind == "derived_value" and plan.series else None,
                source_key=plan.derived_asset,
            )
            sink = _IncrementalFillSink(
                self, plan, layers, target, billing,
                has_archives=has_archives, api_refusal=api_refusal,
                priority=caller_priority, skip_unavail=skip_unavail, progress=progress,
            )
            await asyncio.gather(*(sink.execute_unit(unit) for unit in units))
            if sink.problems:
                return Fill("partial" if sink.requests else "failed", sink.problems[0], sink.requests)
            return Fill("done", None, sink.requests)

    async def unavailable(self, plan: FetchPlan, start: int, end: int, retry_at: int, problem: dict) -> None:
        await in_worker(
            self.store.write,
            plan.key,
            None,
            unavailable=[(start, end, retry_at, problem)],
            source=plan.source_id,
        )

    def held(self, plan: FetchPlan, start: int, end: int) -> tuple[Fill, int]:
        now = self.now()
        gaps = self.planner.missing(plan, start, end, now=now)
        if not gaps:
            return Fill("not_needed"), start
        newest = self.planner.reach_end(plan, end, now)
        older = [gap for gap in gaps if gap[1] < newest]
        return Fill("filling"), max(start, older[-1][1]) if older else start

    async def fill_newest(
        self, plan: FetchPlan, start: int, end: int, environment: str, *, billing: BillingPolicy = FREE_BILLING
    ) -> Fill:
        now = self.now()
        gaps = await in_worker(self.planner.missing, plan, start, end, now=now)
        if not gaps or gaps[-1][1] < self.planner.reach_end(plan, end, now):
            return Fill("not_needed")
        layers = self.planner.layers(plan, now)
        if layers is not None and layers.archives:
            refusal = self.active_api_refusal(plan, now)
            if refusal is not None:
                return Fill("failed", refusal[1], 0)
        gap_start = gaps[-1][0] if layers is None else max(gaps[-1][0], min(layers.api_from, gaps[-1][1] - 1))
        page_rows = min(layers.rows, FIRST_PAGE_MAX_ROWS) if layers is not None and layers.rows is not None else None
        page_start = (
            gap_start
            if page_rows is None
            else max(gap_start, self.planner.window_start(plan.instrument, plan.base or "1d", gaps[-1][1], page_rows))
        )
        skip_unavail = bool(layers is not None and layers.archives)
        token = _SKIP_UNAVAIL_ON_API_REFUSAL.set(skip_unavail)
        try:
            result = await self.fill(plan, page_start, end, billing=billing, limit=None)
        finally:
            _SKIP_UNAVAIL_ON_API_REFUSAL.reset(token)
        if plan.series is not None and plan.series.adjustment in ("split", "split_dividend") and plan.kind == "bars":
            await self.fill_actions(plan, page_start, end, READ_REQUEST_LIMIT, environment)
        return result

    async def commit(
        self,
        plan: FetchPlan,
        history,
        start: int,
        end: int,
        *,
        exclude_spans: Sequence[tuple[int, int]] = (),
    ) -> None:
        identity = self.market.identity
        instrument_id = plan.instrument["instrumentId"]
        revision = await in_worker(self.market.next_revision, plan.key.instrument_id)
        actions = history.extra.get("actions")
        if actions is not None:
            actions = [row for row in actions if start <= int(row["exDate"]) < end]
            await in_worker(
                self.market.actions.write,
                instrument_id,
                actions,
                start=start,
                end=end,
                source=plan.source_id,
                revision=revision,
            )
        columns = await in_worker(self.store_answer, plan, history, start, end, revision, exclude_spans)
        if plan.key.capability == "trades" and bars.length(columns):
            micro = getattr(self.market, "microstructure", None)
            if micro is not None:
                await micro.sync_bar_volumes_from_trades(
                    instrument_id, columns, environment=plan.key.environment, trades_key=plan.key
                )
        if bars.length(columns) and plan.instrument["identityVersion"] == 2 and plan.kind == "bars":
            first_bar_ns = int(columns["time"][0])
            source_listed_ns = history.extra.get("firstTradeDate") if isinstance(history.extra, dict) else None
            if await in_worker(
                identity.observe_first_bar,
                instrument_id,
                first_bar_ns,
                listed_from=source_listed_ns,
            ):
                self.market.instrument_changed(instrument_id)

    def _repaired_bars(self, columns: bars.Columns) -> tuple[bars.Columns, list[dict]]:
        bad = bars.inconsistent(columns)
        if not bad.any():
            return columns, []
        repaired = [
            {
                "time": str(int(columns["time"][i])),
                **{name: bars.decimal_text(columns[name][i : i + 1])[0] for name in ("open", "high", "low", "close")},
            }
            for i in np.flatnonzero(bad)
        ]
        return bars.contain(columns), repaired

    def _apply_partial_holes(
        self, plan: FetchPlan, history, columns: bars.Columns, start: int, eff_end: int,
        fetched: list, none: list, unavailable: list, clipped_ex: list, subminute: bool,
    ) -> list:
        raw_holes = () if subminute else (getattr(history, "partial_holes", ()) or ())
        if raw_holes and not history.empty_reason and not unavailable:
            clipped_holes = [
                (max(a, start, 0), min(b, eff_end))
                for a, b in raw_holes
                if min(b, eff_end) > max(a, start, 0)
            ]
            if clipped_holes:
                fetched = bar_gaps.split_covered_spans(start, eff_end, [*clipped_ex, *clipped_holes]) if eff_end > start else []
                if bars.length(columns) and fetched:
                    self._partial_gaps.resolve(plan.key, fetched)
                hole_unavail, hole_none = self._partial_gaps.classify(plan.key, clipped_holes, self.now(), plan.source_id)
                unavailable.extend(hole_unavail)
                none.extend(hole_none)
                if not bars.length(columns) and not hole_unavail and fetched:
                    none.extend(fetched)
                    return []
                return fetched
        if unavailable and not bars.length(columns):
            return []
        if bars.length(columns) and fetched:
            self._partial_gaps.resolve(plan.key, fetched)
        return fetched

    def _clip_against_existing_have(self, key: SeriesKey, none: list, unavailable: list) -> tuple[list, list]:
        existing_ptr = self.store.pointer(key)
        have_spans = [span for span in (existing_ptr.get("spans") or ()) if span[2] == "have"] if existing_ptr else []
        if not have_spans:
            return none, unavailable
        if none:
            none = [span for a, b in none for span in Spans.missing(have_spans, a, b)]
        if unavailable:
            unavailable = [
                (lo, hi, retry, prob)
                for a, b, retry, prob in unavailable
                for lo, hi in Spans.missing(have_spans, a, b)
            ]
        return none, unavailable

    def _initial_store_spans(
        self, plan: FetchPlan, history, columns: bars.Columns, start: int, end: int,
        exclude_spans: list[tuple[int, int]], subminute: bool,
    ) -> tuple[list, list, list, int]:
        none = (
            [(start, end)]
            if history.empty_reason
            else [(max(a, start), min(b, end)) for a, b in history.none if b > start and a < end]
        )
        fetched = [] if history.empty_reason else [(start, end)]
        late = (
            None
            if subminute
            else (self.late_from(plan, columns, start, end) if plan.kind == "bars" else self.late_point_from(plan, columns, start, end))
        )
        if late is not None:
            fetched = [(start, late)] if late > start else []
            none = [(a, min(b, late)) for a, b in none if a < late]
        eff_end = late if late is not None else end
        clipped_ex = [(max(a, start), min(b, eff_end)) for a, b in exclude_spans if min(b, eff_end) > max(a, start)]
        if clipped_ex and fetched:
            fetched = [piece for lo, hi in fetched for piece in bar_gaps.split_covered_spans(lo, hi, clipped_ex)]
        return fetched, none, clipped_ex, eff_end

    def store_answer(
        self,
        plan: FetchPlan,
        history,
        start: int,
        end: int,
        revision: int,
        exclude_spans: Sequence[tuple[int, int]] = (),
    ) -> bars.Columns:
        """Write one source answer for [start, end) into ``SeriesStore``."""
        columns = history.columns
        if bars.length(columns):
            times = columns["time"]
            columns = bars.take(columns, (times >= max(start, 0)) & (times < end))
        subminute = plan.kind == "bars" and _is_subminute(plan.base)
        fetched, none, clipped_ex, eff_end = self._initial_store_spans(
            plan, history, columns, start, end, list(exclude_spans), subminute
        )
        repaired: list[dict] = []
        if plan.kind == "bars" and bars.length(columns):
            columns, repaired = self._repaired_bars(columns)
        unavailable: list[tuple[int, int, int, dict]] = list(getattr(history, "unavailable", None) or ())
        fetched = self._apply_partial_holes(plan, history, columns, start, eff_end, fetched, none, unavailable, clipped_ex, subminute)
        if unavailable and fetched:
            unavail_ranges = [
                (max(a, start), min(b, eff_end))
                for a, b, _retry, _prob in unavailable
                if min(b, eff_end) > max(a, start)
            ]
            if unavail_ranges:
                fetched = [
                    piece
                    for lo, hi in fetched
                    for piece in bar_gaps.split_covered_spans(lo, hi, unavail_ranges)
                ]
        if none or unavailable:
            none, unavailable = self._clip_against_existing_have(plan.key, none, unavailable)
        self.store.write(
            plan.key, columns, fetched=fetched, none=none, unavailable=unavailable,
            source=plan.source_id, revision=revision, repaired=repaired,
        )
        return columns

    def late_from(self, plan: FetchPlan, columns: bars.Columns, start: int, end: int) -> int | None:
        if _is_subminute(plan.base) or not plan.base:
            return None
        calendar = plan.instrument["calendarId"]
        newest = self.planner.last_closed_open(calendar, plan.base, self.planner.published_through(plan, self.now()))
        if not start <= newest < end:
            return None
        last = self.last_held(plan, columns)
        before_newest = self.planner.last_closed_open(calendar, plan.base, newest)
        if last is None or not before_newest <= last < newest:
            return None
        return max(start, last + 1)

    def last_held(self, plan: FetchPlan, columns: bars.Columns) -> int | None:
        pointer = self.store.pointer(plan.key)
        held = [int(columns["time"][-1])] if bars.length(columns) else []
        if pointer and pointer["last"] is not None:
            held.append(int(pointer["last"]))
        return max(held, default=None)

    def late_point_from(self, plan: FetchPlan, columns: bars.Columns, start: int, end: int) -> int | None:
        if not plan.base:
            return None
        step = timeframe_nanoseconds(plan.base)
        if step is None or end + step <= self.planner.published_through(plan, self.now()):
            return None
        last = self.last_held(plan, columns)
        if last is None or last >= end or end - last >= 2 * step:
            return None
        return max(start, last + 1)

    async def fill_actions(self, plan: FetchPlan, start: int, end: int, request_limit, environment) -> None:
        async with self._action_locks.setdefault(plan.key.instrument_id, asyncio.Lock()):
            instrument = plan.instrument
            source, gaps = await in_worker(self.planner.action_gaps, plan, start, end)
            if gaps:
                target = await in_worker(self.target, instrument, environment, source)
            for gap_start, gap_end in gaps[:request_limit]:
                try:
                    history = await self.market.registry.call(
                        source, "history", target, "actions", None, "last", gap_start, gap_end
                    )
                except MarketError as exc:
                    # Keep split/dividend semantics. A raw series must never masquerade as adjusted.
                    if (source != "baostock" or plan.pinned or instrument.get("venueId") != "CN"
                            or instrument.get("assetClass") != "equity"
                            or exc.code not in _FAILOVER_ERRORS
                            or "yfinance" not in dict(self.market.registry.rank(instrument, "actions"))):
                        raise
                    source = "yfinance"
                    target = await in_worker(self.target, instrument, environment, source)
                    history = await self.market.registry.call(
                        source, "history", target, "actions", None, "last", gap_start, gap_end
                    )
                revision = await in_worker(self.market.next_revision, instrument["instrumentId"])
                rows = [row for row in history.extra.get("actions", []) if int(row["exDate"]) >= 0]
                await in_worker(
                    self.market.actions.write,
                    instrument["instrumentId"],
                    rows,
                    start=gap_start,
                    end=gap_end,
                    source=source,
                    revision=revision,
                )
        if plan.series is not None and plan.series.adjustment == "split_dividend":
            await self.fill_reference_closes(plan, request_limit, start, self.planner.base_end(plan, start, end))

    async def fill_reference_closes(self, plan: FetchPlan, request_limit, start=None, end=None):
        from .actions import reference_close

        def missing():
            anchor = plan.series.adjustmentAnchor if plan.series is not None else None
            scope = plan.series.sessionScope if plan.series is not None else plan.key.session_scope
            rows = self.market.actions.read(plan.key.instrument_id)["rows"]
            rows = self.market.actions.events(
                rows,
                start if anchor != "earliest" else None,
                end if anchor == "earliest" else None,
            )
            days = self.market.actions.reference_days(rows, plan.instrument["calendarId"])
            if not days:
                return None, []
            series = ohlcv_series(
                MarketInstrument.from_wire(plan.instrument),
                "1d",
                adjustment="raw",
                session_scope=cast(Any, scope),
            )
            daily = self.planner.plan(plan.instrument, series, None, environment=plan.key.environment)
            pointer = self.store.pointer(daily.key)
            prices = self.store.read(daily.key) if pointer else {}
            spans = pointer["spans"] if pointer else []
            return daily, [day for day in sorted(set(days.values())) if reference_close(prices, day, spans) is None]

        daily, days = await in_worker(missing)
        if not days:
            return
        if len(days) > 1 or (request_limit is not None and len(days) > request_limit):
            result = await self.fill(daily, days[0], days[-1] + DAY_NS, limit=request_limit)
            if result.problem:
                raise _problem_error(result.problem)
            return
        for day in days:
            result = await self.fill(daily, day, day + DAY_NS, limit=request_limit)
            if result.problem:
                raise _problem_error(result.problem)
