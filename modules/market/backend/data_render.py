"""Read-only page assembly, adjustment/aggregation rendering, coverage, and gap reporting.

``SeriesRenderer`` depends unidirectionally on ``Planner``, ``ArchiveFetcher``, and ``SeriesStore``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import MarketSeries

from . import bars, calendars, liquidation_synthesis
from .common import DAY_NS, MarketError, time_range
from .common import now_ns as _common_now_ns
from .data_fill import MAX_PAGE, READ_REQUEST_LIMIT, ArchiveFetcher, Fill
from .data_plan import (
    SERIES_CAPABILITIES,
    FetchPlan,
    Planner,
    _columns_for,
    _is_subminute,
    _problem_error,
    _rebase,
)
from .planner import Layers
from .routing import FREE_BILLING, BillingPolicy, _in_scope, in_worker, period_start
from .store import SeriesKey, Spans


class SeriesRenderer:
    """Assembles ``SeriesPage`` outputs, renders adjusted/aggregated bars, and computes coverage & gaps."""

    def __init__(
        self,
        market,
        planner: Planner,
        fetcher: ArchiveFetcher,
        *,
        clock: Callable[[], int] = _common_now_ns,
    ):
        self.market = market
        self.store = market.store
        self.planner = planner
        self.fetcher = fetcher
        self._clock = clock

    def now(self) -> int:
        return self._clock()

    async def read(self, value: dict, *, encoded: bool = False, billing: BillingPolicy = FREE_BILLING) -> dict:
        """One page; ``encoded``: its columns as ``TextColumn`` (the public answer), else lists."""
        series = MarketSeries.from_wire(value["series"])
        if series.instrumentId != value["instrument"]["instrumentId"]:
            raise MarketError("invalid_input", t("series.instrumentId does not name the instrument"))
        instrument = await in_worker(self.planner.resolve_instrument, value["instrument"], series)
        if instrument["instrumentId"] != series.instrumentId:
            series = _rebase(series, instrument)
        limit = min(int(value.get("limit", 1000)), MAX_PAGE)
        fill_mode = value.get("fill", "await")
        environment = value.get("environment", "production")
        start = int(value["start"]) if value.get("start") else None
        end = int(value["end"]) if value.get("end") else None
        before = int(value["before"]) if value.get("before") else None
        return await self.page(
            instrument,
            series,
            start=start,
            end=end,
            before=before,
            limit=limit,
            fill=fill_mode,
            environment=environment,
            encoded=encoded,
            source_override=value.get("source"),
            billing=billing,
        )

    async def page(
        self,
        instrument: dict,
        series: MarketSeries,
        *,
        start=None,
        end=None,
        before=None,
        limit=1000,
        fill="await",
        environment="production",
        request_limit=READ_REQUEST_LIMIT,
        extra=None,
        sent=None,
        encoded=False,
        raise_on_problem: bool = True,
        source_override: str | None = None,
        billing: BillingPolicy = FREE_BILLING,
    ) -> dict:
        plan, start, window_end, explicit_start = await in_worker(
            self._plan_page_window,
            instrument,
            series,
            start,
            end,
            before,
            limit,
            fill,
            environment,
            source_override,
        )
        result = Fill("skipped" if fill == "none" else "not_needed")
        is_import = plan.key.import_id is not None or (plan.source_id is not None and plan.source_id.startswith("import:"))
        is_periodic_liq = series.capability == "liquidations" and series.timeframe is not None
        if fill == "await" and plan.source_id is not None and not is_import:
            if is_periodic_liq:
                uncovered = await in_worker(
                    liquidation_synthesis.uncovered_periodic_liq_spans,
                    self.market,
                    instrument,
                    series.timeframe,
                    start,
                    window_end,
                    environment,
                )
                seg_results: list[Fill] = []
                remaining_reqs = request_limit
                for u_lo, u_hi in uncovered:
                    if remaining_reqs is not None and remaining_reqs <= 0:
                        raise MarketError(
                            "fill_too_large",
                            t(
                                "This read needs more than {limit} source requests; run market.fetch first",
                                limit=request_limit,
                            ),
                        )
                    plan, _adj_start, step_res = await self._fill_for_page(
                        instrument,
                        series,
                        plan,
                        u_lo,
                        u_hi,
                        explicit_start=True,
                        before=before,
                        request_limit=remaining_reqs,
                        environment=environment,
                        billing=billing,
                    )
                    seg_results.append(step_res)
                    if remaining_reqs is not None:
                        remaining_reqs -= step_res.requests
                if seg_results:
                    total_reqs = sum(r.requests for r in seg_results)
                    first_prob = next((r.problem for r in seg_results if r.problem is not None), None)
                    any_done = any(r.state in ("done", "partial") for r in seg_results)
                    any_failed = any(r.state == "failed" or r.problem is not None for r in seg_results)
                    if any_failed:
                        result = Fill("partial" if any_done else "failed", first_prob, total_reqs)
                    elif any_done:
                        result = Fill("done", None, total_reqs)
                    else:
                        result = Fill("not_needed", None, total_reqs)
            else:
                plan, start, result = await self._fill_for_page(
                    instrument,
                    series,
                    plan,
                    start,
                    window_end,
                    explicit_start=explicit_start,
                    before=before,
                    request_limit=request_limit,
                    environment=environment,
                    billing=billing,
                )
        elif fill == "filling" and plan.source_id is not None and not is_import:
            if is_periodic_liq:
                uncovered = await in_worker(
                    liquidation_synthesis.uncovered_periodic_liq_spans,
                    self.market,
                    instrument,
                    series.timeframe,
                    start,
                    window_end,
                    environment,
                )
                if not uncovered:
                    result = Fill("not_needed")
                else:
                    seg_held = [await in_worker(self.fetcher.held, plan, u_lo, u_hi) for u_lo, u_hi in uncovered]
                    filling_seg = next((r for r, _ in seg_held if r.state == "filling"), None)
                    result = filling_seg if filling_seg is not None else Fill("not_needed")
            else:
                result, start = await in_worker(self.fetcher.held, plan, start, window_end)
        unwritten = extra(plan) if callable(extra) else None
        liq_meta: dict[str, Any] | None = None
        for attempt in range(3):
            try:
                rows, first, forming, pointer, revision, has_more, next_before, gaps, wire, result, liq_meta = await in_worker(
                    self._assemble_page,
                    plan,
                    series,
                    start,
                    window_end,
                    end,
                    before,
                    explicit_start,
                    limit,
                    result,
                    unwritten,
                    sent,
                    encoded,
                    raise_on_problem,
                )
                break
            except MarketError as exc:
                if exc.code != "conflict" or attempt == 2:
                    raise
        out: dict[str, Any] = {
            "instrumentId": instrument["instrumentId"],
            "seriesId": series.seriesId,
            "columns": wire,
            "forming": (self.market.sessions.forming(series, environment) if self.market.sessions else None) or forming,
            "range": time_range(first, int(rows["time"][-1]) + 1) if first is not None else None,
            "gaps": gaps[:500],
            "hasMoreBefore": has_more,
            "nextBefore": str(next_before) if next_before is not None else None,
            "source": self.market.source_ref(pointer["source"] if pointer and pointer.get("source") else plan.source_id),
            "fill": result.wire(),
            "revision": revision,
        }
        if liq_meta is not None:
            out.update(liq_meta)
        return out

    async def _fill_for_page(
        self,
        instrument,
        series,
        plan: FetchPlan,
        start: int,
        window_end: int,
        *,
        explicit_start: bool,
        before,
        request_limit,
        environment: str,
        billing: BillingPolicy,
    ) -> tuple[FetchPlan, int, Fill]:
        tried_sources: set[str] = {plan.source_id} if plan.source_id is not None else set()
        while True:
            try:
                result = await self.fetcher.fill(plan, start, window_end, billing=billing, limit=request_limit)
                break
            except MarketError as exc:
                if (
                    (exc.code == "payment_required" or exc.status == 402)
                    and not billing.is_paid
                    and plan.source_id is not None
                    and self.market.registry.role(plan.source_id) != "preferred"
                ):
                    if plan.replace_source is not None and plan.replace_source not in tried_sources:
                        fallback = self.planner.fallback_to_cached_source(instrument, series, plan, start)
                        if fallback is not None:
                            plan = fallback
                            if plan.source_id is not None:
                                tried_sources.add(plan.source_id)
                            if plan.source_id is None:
                                result = Fill("not_needed")
                                break
                            continue
                    ptr = await in_worker(self.store.pointer, plan.key)
                    if not ptr or not ptr.get("parts"):
                        fallback = self.planner.free_fallback_plan(instrument, series, plan, start, tried_sources)
                        if fallback is not None:
                            plan = fallback
                            if plan.source_id is not None:
                                tried_sources.add(plan.source_id)
                            continue
                if exc.code != "fill_too_large" or explicit_start or before is None or window_end - start < 2:
                    raise
                share = request_limit / exc.details["estimatedRequests"]
                start = window_end - max(1, int((window_end - start) * share * 0.9))
        if series.adjustment in ("split", "split_dividend") and plan.kind == "bars":
            await self.fetcher.fill_actions(plan, start, window_end, request_limit, environment)
        return plan, start, result

    def _extract_forming(self, plan: FetchPlan, series, columns):
        if plan.kind == "bars" and plan.base != series.timeframe and columns and bars.length(columns):
            closed = columns["close_time"] <= self.now()
            if not closed[-1]:
                last: dict[str, Any] = bars.to_wire(bars.take(columns, slice(-1, None)))
                return {key: values[0] for key, values in last.items()}, bars.take(columns, closed)
        return None, columns

    def _resolve_page_result(
        self, plan: FetchPlan, start: int, window_end: int, before, result: Fill, has_rows: bool, raise_on_problem: bool
    ) -> Fill:
        page_result = result
        if (
            page_result.problem is None
            and page_result.state != "filling"
            and (waiting := self.planner.waiting_problem(plan, start, window_end)) is not None
        ):
            page_result = Fill("partial" if has_rows else "failed", waiting)
        waits = (
            before is not None
            and page_result.problem is not None
            and page_result.problem.get("retryAt") is not None
            and page_result.problem["code"] in ("no_data", "rate_limited")
        )
        if raise_on_problem and not has_rows and page_result.problem is not None and page_result.state != "filling" and not waits:
            raise _problem_error(page_result.problem)
        return page_result

    def _assemble_page(
        self,
        plan: FetchPlan,
        series,
        start: int,
        window_end: int,
        end,
        before,
        explicit_start: bool,
        limit: int,
        result: Fill,
        unwritten,
        sent,
        encoded: bool,
        raise_on_problem: bool,
    ):
        read_revision = self.planner.revision(plan)
        liq_meta: dict[str, Any] | None = None
        if series.capability == "liquidations":
            if series.timeframe is not None:
                columns, liq_meta = liquidation_synthesis.synthesize_periodic_liquidations(
                    self.market, plan, series.timeframe, start, window_end
                )
            else:
                columns = self.store.read(plan.key, start, window_end)
                liq_meta = liquidation_synthesis.tick_liquidation_meta(self.market, plan, start, window_end)
            forming = None
        else:
            columns = self.local_rows(plan, start, window_end, unwritten, include_forming=True)
            forming, columns = self._extract_forming(plan, series, columns)
        if sent is not None and bars.length(sent):
            columns = bars.merge(bars.window(sent, start, window_end), columns)
        has_rows = bool(columns) and bars.length(columns) > 0
        page_result = self._resolve_page_result(plan, start, window_end, before, result, has_rows, raise_on_problem)
        if series.capability == "liquidations":
            if columns and bars.length(columns):
                rows = columns
            elif series.timeframe is None:
                rows = bars.empty_for_kind("liquidations", timeframe=None)
            else:
                rows = {
                    "time": np.empty(0, dtype=np.int64),
                    "longUsd": np.empty(0, dtype=np.float64),
                    "shortUsd": np.empty(0, dtype=np.float64),
                    "count": np.empty(0, dtype=np.float64),
                }
        else:
            rows = columns if columns else bars.empty(_columns_for(series))
        orig_row_count = bars.length(rows)
        rows = bars.take(rows, slice(max(orig_row_count - limit, 0), None)) if end is None else bars.take(rows, slice(0, limit))
        first = int(rows["time"][0]) if bars.length(rows) else None
        if liq_meta is not None and orig_row_count > limit and bars.length(rows):
            if end is None:
                clip_lo = int(rows["time"][0])
                clip_hi = None
            else:
                clip_lo = start
                last_ts = int(rows["time"][-1])
                clip_hi = (
                    liquidation_synthesis.bucket_close_of(last_ts, series.timeframe)
                    if series.timeframe is not None
                    else last_ts + 1
                )
            liq_meta = liquidation_synthesis.clip_liquidation_meta(liq_meta, clip_lo=clip_lo, clip_hi=clip_hi)
        pointer = self.store.pointer(plan.key)
        if read_revision != self.planner.revision(plan):
            raise MarketError("conflict", t("The series changed during the read. Retry the request."))
        has_more = self.planner.has_more_before(plan, first if first is not None else start)
        if not has_more and series.capability == "liquidations":
            cutoff_before = first if first is not None else start
            has_more = liquidation_synthesis.has_local_more_before(self.store, plan, cutoff_before)
        if not has_more:
            next_before = None
        elif first is not None:
            next_before = first
        elif not explicit_start and before is not None:
            next_before = self._empty_next_before(plan, pointer, start, window_end)
        else:
            next_before = None
        return (
            rows,
            first,
            forming,
            pointer,
            read_revision,
            has_more,
            next_before,
            self.gaps(plan, start, window_end),
            bars.to_wire(rows, encoded=encoded),
            page_result,
            liq_meta,
        )

    def _empty_next_before(self, plan: FetchPlan, pointer: dict | None, start: int, window_end: int) -> int | None:
        """Next ``before`` cursor (ns) when a page returned 0 rows with ``hasMoreBefore=True``.

        Skips contiguous ``unavailable`` / ``none`` spans covering ``start`` and jumps directly to the
        latest published archive boundary across unpublished tail windows (e.g. Gate monthly 1s archives).
        """
        now = self.now()
        cursor = start
        if pointer:
            skip_spans = [
                (int(a), int(b)) for a, b, state in (pointer.get("spans") or ()) if state == "none"
            ] + [
                (int(a), int(b)) for a, b, retry, _prob in (pointer.get("unavailable") or ()) if int(retry) > now
            ]
            changed = True
            while changed:
                changed = False
                for a, b in skip_spans:
                    if a < cursor <= b:
                        cursor = a
                        changed = True
        layers = self.planner.layers(plan, now)
        if layers is not None and layers.archives and plan.period is not None:
            pub_end = Layers.latest_archive_published_end(plan.period, plan.key.price_basis, now)
            if pub_end is not None and pub_end < cursor <= layers.api_from:
                have_spans = (pointer.get("spans") if pointer else None) or ()
                if not any(state == "have" and int(a) < cursor and int(b) > pub_end for a, b, state in have_spans):
                    cursor = pub_end
        return cursor if 0 < cursor < window_end else None

    def _plan_page_window(
        self,
        instrument,
        series,
        start,
        end,
        before,
        limit,
        fill_mode: str,
        environment: str,
        source_override: str | None = None,
    ):
        target_tf = series.timeframe
        explicit_start = start is not None
        start, window_end, latest = self.planner.window(instrument, series, start, end, before, limit)
        if before is not None and not explicit_start and series.capability == "ohlcv" and _is_subminute(target_tf) and window_end - start > DAY_NS:
            start = window_end - DAY_NS
        plan = self.planner.plan(
            instrument,
            series,
            start,
            local_only=(fill_mode == "none"),
            environment=environment,
            source_override=source_override,
            conflict_policy="keep_preferred",
        )
        if not explicit_start and series.capability == "derived_value" and target_tf is None and plan.base:
            start = self.planner.window_start(instrument, plan.base, min(window_end, self.now()), limit)
        if latest and (fill_mode == "none" or series.importId):
            pointer = self.store.pointer(plan.key)
            if pointer and pointer.get("last") is not None:
                last_end = int(pointer["last"]) + 1
                if series.importId:
                    if last_end < min(window_end, self.now()):
                        start = self.planner.window_start(
                            instrument, target_tf or plan.base or "1d", min(window_end, last_end), limit
                        )
                elif int(pointer["last"]) < start:
                    start = self.planner.window_start(
                        instrument, target_tf or plan.base or "1d", min(window_end, last_end), limit
                    )
        return plan, start, window_end, explicit_start

    # ── coverage ────────────────────────────────────────────────────────────

    async def coverage(self, value: dict) -> dict:
        instrument = self.market.instrument_record(value["instrument"])
        wanted = set(value.get("capabilities") or [])
        return {
            "instrumentId": instrument["instrumentId"],
            "items": await in_worker(
                self.coverage_items, instrument, wanted, value.get("environment", "production")
            ),
        }

    _LIVE_PRIORITY: dict[str, int] = {"realtime": 3, "delayed": 2, "polling": 1, "none": 0}

    def _collect_coverage_sources(self, instrument: dict, kind: str) -> dict:
        reg = self.market.registry
        if kind == "bars":
            ranked = reg.rank(instrument, kind, "1d") + reg.rank(instrument, kind, "intraday") + reg.rank(instrument, kind, "1s")
        elif kind == "liquidations":
            ranked = reg.rank(instrument, kind, None, granularity="any") + reg.rank(
                instrument, kind, None, history=False, granularity="any"
            )
        else:
            ranked = reg.rank(instrument, kind, None) + reg.rank(instrument, kind, None, history=False)
        ordered_sids: list[str] = list(dict.fromkeys(sid for sid, _row in ranked))
        if kind != "bars":
            for sid, entry in reg.entries.items():
                if sid not in ordered_sids and reg.usable(entry) and kind not in entry.denied_kinds:
                    ordered_sids.append(sid)
        sources: dict = {}
        for source_id in ordered_sids:
            entry = reg.entries.get(source_id)
            if entry is None:
                continue
            can_live = reg.usable(entry) and "live" in (entry.descriptor.get("supports") or ())
            for row in ((entry.coverage or {}).get("rows") or ()):
                if row["kind"] != kind or not _in_scope(row.get("scope") or {}, instrument):
                    continue
                row_periods = row.get("periods") or []
                if kind == "liquidations" and row.get("granularity") == "tick":
                    # Index tick liquidations strictly under timeframe=None so they never shadow periodic "1m",
                    # and merge the best live capability across enabled usable sources (e.g. Tardis history + Binance realtime).
                    if None not in sources:
                        sources[None] = (source_id, dict(row), row_periods[0] if row_periods else None)
                    elif can_live:
                        ex_sid, ex_row, ex_period = sources[None]
                        cand_live = row.get("live") or "none"
                        ex_live = ex_row.get("live") or "none"
                        if self._LIVE_PRIORITY.get(cand_live, 0) > self._LIVE_PRIORITY.get(ex_live, 0):
                            sources[None] = (ex_sid, {**ex_row, "live": cand_live}, ex_period)
                    continue
                if not row_periods:
                    sources.setdefault(None, (source_id, row, None))
                for period in row_periods:
                    sources.setdefault(period["timeframe"], (source_id, row, period))
        return sources

    def _coverage_status(
        self, instrument: dict, key: SeriesKey | None, pointer: dict | None, timeframe: str | None, cutoff: int, local: dict | None
    ) -> str:
        if instrument.get("active") is False or instrument.get("delistedAt"):
            return "delisted"
        if local is None or key is None or pointer is None:
            return "not_stored"
        lock = self.fetcher._locks.get(key)
        newest = self.planner.last_closed_open(instrument["calendarId"], timeframe, cutoff) if timeframe is not None else cutoff - DAY_NS
        if self.fetcher._coord.is_active(key) or (lock is not None and lock.locked()):
            return "updating"
        return "behind" if int(pointer["last"]) < newest else "current"

    def _build_coverage_item(
        self,
        instrument: dict,
        capability: str,
        kind: str,
        timeframe: str | None,
        price_basis: str,
        key: SeriesKey | None,
        sources: dict,
        now: int,
    ) -> dict:
        pointer = self.store.pointer(key) if key else None
        source_id, row, period = sources.get(timeframe, (None, None, None))
        merged_live = (row or {}).get("live") or "none"
        if pointer and pointer.get("source"):
            source_id = pointer["source"]
            if source_id in self.market.registry.entries:
                gran = ("tick" if timeframe is None else "periodic") if kind == "liquidations" else None
                row = self.market.registry.row(source_id, instrument, kind, timeframe, granularity=gran)
        row_live = (row or {}).get("live") or "none"
        effective_live = (
            merged_live
            if (kind == "liquidations" and timeframe is None and self._LIVE_PRIORITY.get(merged_live, 0) > self._LIVE_PRIORITY.get(row_live, 0))
            else row_live
        )
        cutoff = now - self.planner.publish_delay(source_id, instrument, kind, timeframe)
        local, plan, first = None, None, None
        if pointer and pointer["rows"] and key is not None:
            first, last = int(pointer["first"]), int(pointer["last"])
            step = (timeframe_nanoseconds(timeframe) if timeframe is not None else None) or DAY_NS
            plan = FetchPlan(
                instrument, None, kind, key, timeframe, source_id, period,
                paid_tier=self.planner.is_paid_tier(source_id),
            )
            gaps = self.gaps(plan, first, last + step) if period is not None and timeframe is not None else []
            local = {
                "range": time_range(first, last + step),
                "rows": pointer["rows"],
                "bytes": pointer["bytes"],
                "gaps": gaps[:200],
                "repaired": pointer.get("repaired", [])[:200],
            }
        earliest = (
            local["range"]["start"]
            if local is not None and plan is not None and not self.planner.has_more_before(plan, first)
            else str(max(period_start(period, price_basis, now), 0))
            if period is not None
            else None
        )
        available = {
            "periods": [p["timeframe"] for p in ((row or {}).get("periods") or ())],
            "earliest": earliest,
            "live": effective_live,
        }
        if source_id and source_id in self.market.registry.entries and kind == "bars":
            merged_bases = self.market.registry.price_bases(
                instrument,
                kind,
                timeframe,
                source_id=source_id,
                history=True,
                include_unusable=True,
                explicit_only=True,
                exact_timeframe=True,
            )
            if merged_bases:
                available["priceBases"] = merged_bases
        elif row and row.get("priceBases"):
            available["priceBases"] = list(row["priceBases"])
        return {
            "capability": capability,
            "timeframe": timeframe,
            "priceBasis": price_basis,
            "source": self.market.source_ref(source_id),
            "local": local,
            "available": available,
            "status": self._coverage_status(instrument, key, pointer, timeframe, cutoff, local),
            "problem": None,
            "revision": pointer["revision"] if pointer else 0,
            "publishDelay": (row or {}).get("publishDelay"),
            "publishedThrough": str(max(cutoff, 0)),
        }

    def coverage_items(self, instrument: dict, wanted: set[str] | None = None, environment="production") -> list[dict]:
        now = self.now()
        stored: dict[str, dict[tuple[str | None, str], SeriesKey]] = {}
        for key in self.store.keys(instrument["instrumentId"], environment=environment):
            if key.import_id is None and key.capability != "derived_value":
                stored.setdefault(key.capability, {})[(key.timeframe, key.price_basis)] = key
        kinds = {"ohlcv": "bars"}
        for capability in stored:
            if capability in SERIES_CAPABILITIES:
                kinds.setdefault(capability, capability)
        for entry in self.market.registry.entries.values():
            for row in ((entry.coverage or {}).get("rows") or ()):
                if row["kind"] in SERIES_CAPABILITIES and row["kind"] != "derived_value":
                    kinds.setdefault(row["kind"], row["kind"])
        items = []
        for capability, kind in kinds.items():
            if wanted and capability not in wanted:
                continue
            sources = self._collect_coverage_sources(instrument, kind)
            cap_stored = stored.get(capability, {})
            entries_keys = set(cap_stored.keys()) | {(tf, "last") for tf in sources}
            sorted_keys = sorted(
                entries_keys,
                key=lambda pair: (
                    timeframe_nanoseconds(pair[0]) if pair[0] is not None else 0,
                    0 if pair[1] == "last" else 1,
                    pair[1],
                ),
            )
            for timeframe, price_basis in sorted_keys:
                items.append(
                    self._build_coverage_item(
                        instrument, capability, kind, timeframe, price_basis,
                        cap_stored.get((timeframe, price_basis)), sources, now,
                    )
                )
        return items

    # ── local rows & rendering ──────────────────────────────────────────────

    def _covered_spans_for_local_rows(
        self, plan: FetchPlan, pointer: dict | None, extra: bars.Columns | None, subminute: bool
    ) -> list:
        spans = list(pointer["spans"]) if pointer else []
        if not subminute:
            return spans
        if pointer and pointer.get("provisionalSpans"):
            for p_lo, p_hi, p_kind in pointer["provisionalSpans"]:
                spans = Spans.add(spans, int(p_lo), int(p_hi), p_kind)
        sessions = getattr(self.market, "sessions", None)
        if sessions is not None:
            for l_lo, l_hi in sessions.live_covered_spans(plan.key):
                if l_hi > l_lo:
                    spans = Spans.add(spans, int(l_lo), int(l_hi), "have")
        if extra is not None and bars.length(extra):
            ex_lo = int(extra["time"][0])
            ex_hi = int(extra["close_time"][-1])
            if ex_hi > ex_lo:
                spans = Spans.add(spans, ex_lo, ex_hi, "have")
        return spans

    def local_rows(
        self,
        plan: FetchPlan,
        start: int,
        end: int,
        extra: bars.Columns | None = None,
        *,
        include_forming: bool = False,
    ) -> bars.Columns:
        series = plan.series
        if plan.kind == "liquidations" and series is not None and series.timeframe is not None:
            cols, _meta = liquidation_synthesis.synthesize_periodic_liquidations(
                self.market, plan, series.timeframe, start, end
            )
            return cols
        if plan.kind != "bars" or series is None:
            return self.store.read(plan.key, start, end)
        target = series.timeframe or plan.base or "1d"
        base_tf = plan.base or target
        read_end = self.planner.base_end(plan, start, end)
        raw = self.store.read(plan.key, start, read_end)
        if extra is not None and bars.length(extra):
            raw = bars.merge(raw, bars.window(extra, start, read_end))
        if not raw or not bars.length(raw):
            return {}
        if bars.inconsistent(raw).any():
            raw = bars.contain(raw)
        rows = bars.window(self.render(plan, raw), start, end)
        if plan.base == target or not bars.length(rows):
            return rows
        closed = rows["close_time"] <= self.now()
        keep = np.ones(len(closed), dtype=bool) if include_forming else closed.copy()
        if plan.key.import_id is not None:
            return bars.take(rows, keep)
        pointer = self.store.pointer(plan.key)
        subminute = _is_subminute(plan.base)
        spans = self._covered_spans_for_local_rows(plan, pointer, extra, subminute)
        for lo, hi in Spans.missing(spans, int(rows["time"][0]), int(rows["close_time"][-1])):
            for i in np.flatnonzero(closed & keep & (rows["time"] < hi) & (rows["close_time"] > lo)):
                if subminute:
                    keep[i] = False
                    continue
                expected, _ = calendars.bar_grid(
                    plan.instrument["calendarId"],
                    base_tf,
                    max(lo, int(rows["time"][i])),
                    min(hi, int(rows["close_time"][i])),
                    plan.key.session_scope,
                )
                if len(expected) and not np.isin(expected, raw["time"], assume_unique=True).all():
                    keep[i] = False
        return bars.take(rows, keep)

    def render(self, plan: FetchPlan, raw: bars.Columns) -> bars.Columns:
        series = plan.series
        if series is None:
            return raw
        target_tf = series.timeframe or plan.base or "1d"
        base_tf = plan.base or target_tf
        factors_args = None
        if bars.length(raw) and series.adjustment in ("split", "split_dividend"):
            daily = SeriesKey(plan.key.instrument_id, "ohlcv", "last", plan.key.session_scope, "1d")
            times, ratios, dividends = self.market.actions.factors(
                plan.key.instrument_id,
                daily if series.adjustment == "split_dividend" else None,
                plan.instrument["calendarId"],
                int(raw["time"][0]) if series.adjustmentAnchor != "earliest" else None,
                int(raw["time"][-1]) + 1 if series.adjustmentAnchor == "earliest" else None,
            )
            factors_args = (times, ratios, dividends)
            raw = bars.adjust(raw, times, ratios, dividends, series.adjustment, series.adjustmentAnchor)
        out = bars.aggregate(
            raw, base_tf, target_tf, plan.instrument["calendarId"], series.sessionScope
        )
        if bars.length(out) and plan.kind == "bars":
            if "buyVolume" in out and "sellVolume" in out and "delta" not in out:
                out = {**out, "delta": out["buyVolume"] - out["sellVolume"]}
            if not _is_subminute(target_tf) and plan.key.import_id is None:
                micro = getattr(self.market, "microstructure", None)
                if micro is not None:
                    trades_key = micro.trades_key(plan.instrument, plan.key.environment)
                    t_ptr = self.store.pointer(trades_key)
                    if t_ptr and t_ptr.get("rows") and t_ptr.get("first") is not None and t_ptr.get("last") is not None:
                        if int(t_ptr["last"]) >= int(out["time"][0]) and int(t_ptr["first"]) < int(out["close_time"][-1]):
                            price_mult = None
                            if factors_args is not None:
                                price_mult, _ = bars.multipliers(
                                    out["time"], *factors_args, series.adjustment, series.adjustmentAnchor
                                )
                            poc = micro.compute_poc(
                                plan.instrument,
                                out["time"],
                                out["close_time"],
                                price_mult=price_mult,
                                environment=plan.key.environment,
                            )
                            if not np.isnan(poc).all():
                                out = {**out, "poc": poc}
        return out

    def gaps(self, plan: FetchPlan, start: int, end: int) -> list[dict]:
        end = self.planner.base_end(plan, start, end)
        pointer = self.store.pointer(plan.key)
        spans = pointer["spans"] if pointer else []
        unavailable = pointer.get("unavailable", []) if pointer else []
        out = []
        for a, b, state in spans:
            if b <= start or a >= end:
                continue
            if state == "none":
                out.append({"start": str(max(a, start)), "end": str(min(b, end)), "reason": "source_has_none"})
        for a, b, retry, problem in unavailable:
            if a < end and start < b:
                out.append({
                    "start": str(max(a, start)),
                    "end": str(min(b, end)),
                    "reason": "unavailable",
                    "retryAt": str(retry),
                    "problem": self.planner.waiting_text(problem, retry),
                })
        if plan.key.import_id is not None:
            out.sort(key=lambda g: int(g["start"]))
            return out
        now = self.now()
        layers = self.planner.layers(plan, now)
        reach = layers.reach() if layers is not None else [(0, 2**62)]
        held = sorted(spans + [[a, b, "unavailable"] for a, b, _retry, _problem in unavailable])
        if plan.kind == "liquidations" and plan.series is not None and plan.series.timeframe is not None:
            uncovered = liquidation_synthesis.uncovered_periodic_liq_spans(
                self.market, plan.instrument, plan.series.timeframe, start, min(end, now), plan.key.environment
            )
            # Everything inside [start, min(end, now)) NOT in uncovered is already satisfied by ticks or fine rollup.
            cov_by_synth = Spans.missing([[a, b, "have"] for a, b in uncovered], start, min(end, now))
            for c_lo, c_hi in cov_by_synth:
                held = Spans.add(held, c_lo, c_hi, "have")
        holes = [(reach[i][1], reach[i + 1][0]) for i in range(len(reach) - 1)]
        for a, b in Spans.missing(held, start, min(end, now)):
            for lo, hi in reach:
                if a < hi and lo < b:
                    out.append({"start": str(max(a, lo)), "end": str(min(b, hi)), "reason": "not_fetched"})
            for lo, hi in holes:
                if a < hi and lo < b:
                    out.append({
                        "start": str(max(a, lo)),
                        "end": str(min(b, hi)),
                        "reason": "unavailable",
                        "retryAt": None,
                        "problem": MarketError(
                            "no_data", t("The source has no data here"), source_id=plan.source_id
                        ).problem(),
                    })
        out.sort(key=lambda g: int(g["start"]))
        return out
