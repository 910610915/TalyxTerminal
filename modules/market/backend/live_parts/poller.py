"""History-only tail polling and hole-mending schedulers for ``SeriesSession``."""

from __future__ import annotations

import asyncio
import sys

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import MarketError, now_ns
from ..data import Plan
from ..routing import LIVE, PRIORITY, in_worker
from .common import BACKOFF, _merge_spans, _same_rows, log


def _backoff() -> tuple[float, ...]:
    mod = sys.modules.get("modules.market.backend.live")
    return getattr(mod, "BACKOFF", BACKOFF) if mod is not None else BACKOFF


async def poll_history_loop(session) -> None:
    """History-only tail poller with full exception protection so transient errors never kill the loop."""
    attempt = 0
    while True:
        try:
            await session.on_filled(fill_self=True)
            attempt = 0
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - keep history poller alive across transient source/network errors
            log.exception("History poll failed for %s", session.key)
            bo = _backoff()
            delay = bo[min(attempt, len(bo) - 1)]
            attempt += 1
            await asyncio.sleep(delay)
            continue
        step = timeframe_nanoseconds(session.plan.base or session.target) or 86_400 * 10**9
        now = now_ns()
        wait = max(5.0, min(300.0, ((now // step + 1) * step - now) / 1e9 + 2))
        await asyncio.sleep(wait)


def record_missed_spans(
    session,
    start: int,
    end: int,
    *,
    live: bool = False,
    current_period: tuple[int, int] | None = None,
) -> None:
    """Schedule missing window or live-base spans for background mending.

    For aggregated timeframes whose stored base differs from the live base, spans strictly before
    the active target period enter ``session.holes`` so already-closed periods (e.g. a daily bar
    whose midnight tail 1m bar was dropped) are reconciled on ``session.plan``; mid-period gaps
    inside a period that just closed on this bar (passed via ``current_period``) enter
    ``session.live_holes`` so ``mend_loop`` heals the live base and rebuilds ``session.sent``.
    """
    if start >= end:
        return
    now = now_ns()
    holes = session.holes
    live_holes = session.live_holes
    if live and not session.same_base() and session.live_plan is not None:
        if current_period is not None:
            cur_start, cur_end = current_period
        else:
            now_start, now_end = session.period_of(now)
            cur_start, cur_end = now_start, now_end
            if session.period is not None and session.period[0] >= now_start:
                cur_start = min(cur_start, session.period[0])
                cur_end = max(cur_end, session.period[1])
        if start < cur_start:
            closed_end = min(end, cur_start)
            p_start = max(session.period_of(start)[0], session.window_start(now))
            p_end = session.period_of(closed_end - 1)[1]
            if p_start < p_end:
                holes = _merge_spans([*holes, (p_start, p_end)])
        if end > cur_start:
            l_start = max(start, cur_start)
            l_end = min(end, cur_end)
            if l_start < l_end:
                live_holes = _merge_spans([*live_holes, (l_start, l_end)])
    else:
        start = max(start, session.window_start(now))
        if start >= end:
            return
        holes = _merge_spans([*holes, (start, end)])
    changed = holes != session.holes or live_holes != session.live_holes
    session.holes = holes
    session.live_holes = live_holes
    if not session.holes and not session.live_holes:
        return
    if session._mender is None or session._mender.done():
        session._mender = asyncio.ensure_future(mend_loop(session))
        session.market.track_task(session._mender)
    elif changed:
        session._mend_wake.set()


async def fill_holes(session, plan: Plan, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Fill missing spans on ``plan`` and return only spans where stored rows actually changed."""
    data = session.market.data
    store = session.market.store
    changed: list[tuple[int, int]] = []
    for start, end in spans:
        before = await in_worker(store.read, plan.key, start, end)
        try:
            result = await data.fill(plan, start, end, limit=None)
        except MarketError:
            continue
        if result.state not in ("done", "partial"):
            continue
        after = await in_worker(store.read, plan.key, start, end)
        if bars.length(after) and not _same_rows(before, after):
            changed.append((start, end))
    return changed


def lacking_for(session, plan: Plan, holes: list[tuple[int, int]]) -> tuple[list[tuple[int, int]], int | None, bool]:
    data, now = session.market.data, now_ns()
    pointer = session.market.store.pointer(plan.key)
    waiting = pointer.get("unavailable", []) if pointer else []
    left, retries, due = [], [], False
    for start, end in holes:
        closed = end <= data.reach_end(plan, end, now)
        if closed and not data.missing(plan, start, end, retry_unavailable=True, now=now):
            continue
        left.append((start, end))
        due = due or not closed or bool(data.missing(plan, start, end, now=now))
        retries += [int(retry) for a, b, retry, _problem in waiting if a < end and start < b and int(retry) > now]
    return left, (min(retries) if retries else None), due


def lacking_all(
    session,
    holes: list[tuple[int, int]],
    live_holes: list[tuple[int, int]],
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], int | None]:
    left, retry_main, due_main = lacking_for(session, session.plan, holes) if holes else ([], None, False)
    if live_holes and session.live_plan is not None:
        left_live, retry_live, due_live = lacking_for(session, session.live_plan, live_holes)
    else:
        left_live, retry_live, due_live = [], None, False
    retries = [r for r in (retry_main, retry_live) if r is not None]
    retry_at = None if (due_main or due_live or not retries) else min(retries)
    return left, left_live, retry_at


async def mend_loop(session) -> None:
    attempt = 0
    while True:
        session._mend_wake.clear()
        asked = list(session.holes)
        asked_live = list(session.live_holes)
        left, left_live, retry_at = await in_worker(lacking_all, session, asked, asked_live)
        session.holes = _merge_spans([*left, *(hole for hole in session.holes if hole not in asked)])
        session.live_holes = _merge_spans([*left_live, *(hole for hole in session.live_holes if hole not in asked_live)])
        if not session.holes and not session.live_holes:
            return
        bo = _backoff()
        wait = bo[min(attempt, len(bo) - 1)] if retry_at is None else (retry_at - now_ns()) / 1e9
        if wait > 0:
            try:
                await asyncio.wait_for(session._mend_wake.wait(), wait)
                attempt = 0
                continue
            except TimeoutError:
                pass
        token = PRIORITY.set(LIVE)
        try:
            changed_main = await fill_holes(session, session.plan, list(session.holes)) if session.holes else []
            changed_live = (
                await fill_holes(session, session.live_plan, list(session.live_holes))
                if session.live_holes and session.live_plan is not None
                else []
            )
        finally:
            PRIORITY.reset(token)
        need_replace = False
        reload_forming = False
        if changed_main:
            if not session.same_timeframe() and session.same_base():
                for s, e in changed_main:
                    if session.period is not None and s < session.period[1] and e > session.period[0]:
                        reload_forming = True
                    if session.period is None or s < session.period[0]:
                        need_replace = True
            else:
                need_replace = True
        if changed_live and session.live_plan is not None:
            now = now_ns()
            cur_start, cur_end = session.period if session.period is not None else session.period_of(now)
            closed_periods: set[tuple[int, int]] = set()
            for s, e in changed_live:
                if s < cur_end and e > cur_start:
                    reload_forming = True
                if s < cur_start:
                    p_limit = min(e, cur_start)
                    if s < p_limit:
                        p_start, p_end = session.period_of(s)
                        while p_start < p_limit and p_end > p_start:
                            if p_end <= cur_start and p_end <= now:
                                closed_periods.add((p_start, p_end))
                            p_start, p_end = session.period_of(p_end)
            if closed_periods:
                for p_start, p_end in sorted(closed_periods):
                    raw = await in_worker(session.market.store.read, session.live_plan.key, p_start, p_end)
                    unwritten = session.upstream.unwritten if session.upstream else None
                    if unwritten is not None and bars.length(unwritten):
                        raw = bars.merge(raw, bars.window(unwritten, p_start, p_end))
                    if bars.length(raw):
                        rebuilt = session._render(raw)
                        if bars.length(rebuilt):
                            sent = bars.merge(session.sent, rebuilt)
                            session.sent = bars.take(sent, slice(max(bars.length(sent) - session.warmup, 0), None))
                need_replace = True
        if reload_forming:
            await session._reload_forming_period()
        if need_replace:
            session.broadcast({"type": "_replace"})
        if changed_main or changed_live:
            attempt = 0
        else:
            attempt += 1
