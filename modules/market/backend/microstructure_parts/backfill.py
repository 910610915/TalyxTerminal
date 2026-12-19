"""On-demand trade history backfill, venue pagination, and in-flight lock/dedupe coordination."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from vocabulary.instruments import MarketSeries

from .. import bars
from ..common import DAY_NS, NS, MarketError, now_ns
from ..data import resolve_history_step
from ..planner import Unit
from ..routing import in_worker
from ..store import SeriesKey
from .storage import trade_session_scope

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def default_footprint_span(step_ns: int) -> int:
    if step_ns <= 5 * 60 * NS:
        return 12 * 3600 * NS
    if step_ns <= 30 * 60 * NS:
        return 2 * DAY_NS
    if step_ns <= 2 * 3600 * NS:
        return 4 * DAY_NS
    if step_ns <= 12 * 3600 * NS:
        return 7 * DAY_NS
    return 10 * DAY_NS


def max_autofill_span(step_ns: int) -> int:
    if step_ns <= 5 * 60 * NS:
        return 2 * DAY_NS
    if step_ns <= 3600 * NS:
        return 5 * DAY_NS
    return 14 * DAY_NS


def source_supports_free_history(market, source_id: str | None, *, require_bars: bool = False) -> bool:
    if source_id is None or source_id.startswith("import:"):
        return False
    entry = market.registry.entries.get(source_id)
    if (
        entry is None
        or not market.registry.usable(entry)
        or getattr(entry.source, "usage_billed", False)
        or "history" not in entry.descriptor.get("supports", ())
    ):
        return False
    if require_bars and "bars" not in entry.descriptor.get("kinds", ()):
        return False
    if (
        entry.descriptor.get("paid")
        and entry.descriptor.get("credentials") == "optional"
        and not getattr(entry.source, "key_configured", False)
    ):
        return False
    return True


def _clip_cn_today_fill_start(record: dict[str, Any], fill_start: int, end_ns: int, now: int) -> int | None:
    if str(record.get("venueId") or "").upper() != "CN":
        return fill_start
    now_sh = datetime.fromtimestamp(now / NS, tz=UTC).astimezone(_SHANGHAI)
    today_open = int(
        datetime(now_sh.year, now_sh.month, now_sh.day, 9, 15, tzinfo=_SHANGHAI).astimezone(UTC).timestamp()
    ) * NS
    if end_ns <= today_open:
        return None
    clipped = max(fill_start, today_open)
    return clipped if end_ns > clipped else None


async def call_history_dedup(
    ms,
    key: SeriesKey,
    source_id: str,
    target: Any,
    base: str | None,
    cursor: int,
    end_cursor: int,
    archive: Any,
    timeout: float,
):
    inflight_key = (key, cursor, end_cursor, repr(archive))
    task = ms._inflight_units.get(inflight_key)
    if task is None or task.done():
        task = asyncio.create_task(
            ms.market.registry.call(
                source_id, "history", target, "trades", base, "last", cursor, end_cursor, archive
            )
        )
        ms._inflight_units[inflight_key] = task

        def _cleanup(_fut: asyncio.Future, k=inflight_key, expected=task) -> None:
            if ms._inflight_units.get(k) is expected:
                ms._inflight_units.pop(k, None)

        task.add_done_callback(_cleanup)
    return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)


@dataclass
class _BackfillContext:
    ms: Any
    record: dict[str, Any]
    plan: Any
    target: Any
    layers: Any
    environment: str
    now: int
    today_utc_start: int
    max_units: int
    deadline: float
    rest_deadline: float
    rest_timeout_s: float
    rest_cap_total: int
    arch_cap_total: int
    skip_today_rest: bool
    incomplete_out: list[tuple[int, int]] | None
    completed: int = 0
    rest_calls: int = 0
    archive_calls: int = 0

    def mark_incomplete(self, a: int, b: int) -> None:
        if self.incomplete_out is not None and a < b:
            self.incomplete_out.append((a, b))

    async def commit_locked(self, history: Any, a: int, b: int) -> None:
        async with self.ms.market.data.lock(self.plan.key):
            await self.ms.market.data.commit(self.plan, history, a, b)
            self.ms._invalidate_trades_cache(self.plan.key)


async def _apply_history_step(
    ctx: _BackfillContext, history: Any, cursor: int, end_cursor: int, *, is_rest: bool
) -> tuple[str, int, int]:
    action, commit_start, commit_end, next_cursor = resolve_history_step(history, cursor, end_cursor)
    if action == "stop_unfetched":
        if bars.length(history.columns):
            async with ctx.ms.market.data.lock(ctx.plan.key):
                await in_worker(
                    ctx.ms.write_trades,
                    ctx.record,
                    history.columns,
                    source=ctx.plan.source_id,
                    fetched=[],
                    environment=ctx.environment,
                )
        ctx.mark_incomplete(cursor, end_cursor)
        return "stop_false", cursor, end_cursor
    if action == "backward":
        await ctx.commit_locked(history, commit_start, commit_end)
        return "continue", cursor, commit_start
    if (
        is_rest
        and history.empty_reason
        and not bars.length(history.columns)
        and (commit_end >= ctx.now - 30 * NS or (commit_end - cursor) <= 5 * NS)
    ):
        ctx.mark_incomplete(cursor, commit_end)
        return "stop_false", cursor, end_cursor
    await ctx.commit_locked(history, commit_start, commit_end)
    if next_cursor is None or next_cursor <= cursor:
        return "done_true", cursor, end_cursor
    return "continue", next_cursor, end_cursor


async def _run_backfill_unit(ctx: _BackfillContext, unit: Unit) -> bool:
    if unit.none or unit.retry_at is not None:
        return False
    is_rest = unit.archive is None
    if is_rest and ctx.skip_today_rest and unit.end > ctx.today_utc_start:
        ctx.mark_incomplete(unit.start, unit.end)
        return False
    unit_deadline = ctx.rest_deadline if is_rest else ctx.deadline
    cursor, end_cursor = unit.start, unit.end
    while (
        cursor is not None
        and cursor < end_cursor
        and ctx.completed < ctx.max_units
        and (ctx.rest_calls < ctx.rest_cap_total if is_rest else ctx.archive_calls < ctx.arch_cap_total)
    ):
        rem = unit_deadline - asyncio.get_running_loop().time()
        if rem <= 0 or (is_rest and ctx.rest_calls > 0 and rem < 1.5):
            ctx.mark_incomplete(cursor, end_cursor)
            return False
        ctx.completed += 1
        if is_rest:
            ctx.rest_calls += 1
        else:
            ctx.archive_calls += 1
        call_timeout = max(rem, min(ctx.rest_timeout_s, 5.0)) if is_rest else rem
        try:
            history = await ctx.ms._call_history_dedup(
                ctx.plan.key, ctx.plan.source_id, ctx.target, ctx.plan.base, cursor, end_cursor,
                unit.archive, call_timeout,
            )
            lost = False
        except TimeoutError:
            ctx.mark_incomplete(cursor, end_cursor)
            return False
        except MarketError:
            if is_rest:
                ctx.mark_incomplete(cursor, end_cursor)
                return False
            history, lost = None, True
        if lost or history.missing:
            if ctx.layers is not None and unit.archive is not None:
                for fallback in reversed(ctx.layers.below(Unit(cursor, end_cursor, unit.archive))):
                    await _run_backfill_unit(ctx, fallback)
            return False
        status, cursor, end_cursor = await _apply_history_step(ctx, history, cursor, end_cursor, is_rest=is_rest)
        if status == "stop_false":
            return False
        if status == "done_true":
            return True
    if cursor is not None and cursor < end_cursor:
        ctx.mark_incomplete(cursor, end_cursor)
    return False


async def ensure_footprint_trades(
    ms,
    record: dict[str, Any],
    fill_start: int,
    end_ns: int,
    *,
    environment: str = "production",
    max_units: int = 30,
    archive_max_units: int | None = None,
    timeout_s: float = 35.0,
    rest_max_calls: int = 3,
    rest_timeout_s: float = 10.0,
    skip_today_rest: bool = False,
    incomplete_out: list[tuple[int, int]] | None = None,
) -> int:
    """Stitch missing historical trades newest-first sharing ``resolve_history_step`` boundary semantics
    with ``Data.fill``, without holding ``data.lock(plan.key)`` across network I/O."""
    if end_ns <= fill_start or max_units <= 0 or timeout_s <= 0:
        return 0
    now = now_ns()
    clipped_start = _clip_cn_today_fill_start(record, fill_start, end_ns, now)
    if clipped_start is None:
        return 0
    fill_start = clipped_start

    series = MarketSeries(
        instrumentId=record["instrumentId"], capability="trades", priceBasis="last",
        sessionScope=trade_session_scope(record), timeframe=None,
    )
    plan = await in_worker(ms.market.data.plan, record, series, fill_start, environment=environment)
    if not source_supports_free_history(ms.market, plan.source_id):
        return 0

    gaps = await in_worker(ms.market.data.missing, plan, fill_start, end_ns, now=now)
    if len(gaps) >= 2 and gaps[-1][0] >= now - 60 * NS and (gaps[-1][1] - gaps[-1][0]) < 30 * NS:
        gaps = gaps[:-1]
    if not gaps:
        return 0
    layers = ms.market.data.layers(plan, now)
    units = layers.units(gaps) if layers is not None else [Unit(a, b) for a, b in gaps]
    if not units:
        return 0
    target = await in_worker(ms.market.data.target, record, environment, plan.source_id)

    start_mono = asyncio.get_running_loop().time()
    deadline = start_mono + timeout_s
    ctx = _BackfillContext(
        ms=ms, record=record, plan=plan, target=target, layers=layers, environment=environment,
        now=now, today_utc_start=(now // DAY_NS) * DAY_NS, max_units=max_units,
        deadline=deadline, rest_deadline=min(deadline, start_mono + rest_timeout_s),
        rest_timeout_s=rest_timeout_s, rest_cap_total=max(0, min(max_units, rest_max_calls)),
        arch_cap_total=max_units if archive_max_units is None else max(0, min(max_units, archive_max_units)),
        skip_today_rest=skip_today_rest, incomplete_out=incomplete_out,
    )

    skip_adjacent_rest_before: int | None = None
    for unit in reversed(units):
        if ctx.completed >= max_units or asyncio.get_running_loop().time() >= deadline:
            if not unit.none and unit.retry_at is None:
                ctx.mark_incomplete(unit.start, unit.end)
            continue
        if unit.archive is None and skip_adjacent_rest_before is not None and unit.end == skip_adjacent_rest_before:
            ctx.mark_incomplete(unit.start, unit.end)
            skip_adjacent_rest_before = unit.start
            continue
        skip_adjacent_rest_before = None
        finished = await _run_backfill_unit(ctx, unit)
        if unit.archive is None and not finished:
            skip_adjacent_rest_before = unit.start
    return ctx.completed
