"""Shared recent 1-second bar synthesis helper for trade-backed crypto sources.

Unifies local stored-trade reuse, whole-second boundary alignment (``stop`` and
``covered_start``), OHLCV+orderflow aggregation, and continuous backward chunking vs.
bounded-API ceiling handling across OKX, Binance Futures, Bybit, and Gate.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from talyx_sdk.i18n import t

from .. import bars
from ..common import NS, MarketError, now_ns
from ..routing import in_worker
from . import tick_agg
from .base import History, Target

FetchTradesFn = Callable[[int, int], Awaitable[History]]


def align_covered_start_second(start: int, stop: int, fetched_start: int | None) -> int:
    """Align the oldest covered trade timestamp up to a whole-second bar boundary.

    Ensures the earliest emitted 1-second bar never contains truncated sub-second trades
    when REST pagination stops mid-second.
    """
    raw_covered = max(start, fetched_start if fetched_start is not None else start)
    return min(stop, ((raw_covered + NS - 1) // NS) * NS)


async def synthesize_recent_1s(
    *,
    source_id: str,
    market,
    target: Target,
    basis: str,
    start: int,
    end: int,
    fetch_trades: FetchTradesFn,
    upper: int | None = None,
    continuous: bool = True,
    max_window_ns: int | None = None,
    unavailable_problem_fn: Callable[[int, int, int], tuple[int, dict]] | None = None,
) -> History:
    """Synthesize recent 1s bars for ``[start, end)`` from local trades or REST trade history.

    When ``continuous=True`` (OKX, Binance Futures, Gate), partial backward chunks return
    ``fetched_start=covered_start, stop_after_chunk=True`` with zero ``unavailable`` poison so
    the next left-scroll seamlessly continues right where the previous chunk stopped.

    When ``continuous=False`` (Bybit recent-trades ceiling), any unreached prefix or empty
    ceiling response emits an honest ``unavailable`` span with a restrained user hint without
    erroring out.
    """
    if basis != "last":
        raise MarketError(
            "unsupported",
            t("{source} 1s bars only support last price", source=source_id),
            source_id=source_id,
        )

    now = now_ns()
    raw_stop = min(end, upper, now) if upper is not None else min(end, now)
    stop = (raw_stop // NS) * NS
    none_tail = [(max(upper, start), end)] if upper is not None and end > upper else []

    if stop <= start:
        return History(bars.empty(), none=none_tail, missing=not none_tail)

    local_tr = await in_worker(
        tick_agg.local_day_trades,
        market,
        target.instrument,
        start,
        stop,
        environment=target.environment,
    )
    if local_tr is not None:
        cols = await in_worker(tick_agg.aggregate_trades_columns, local_tr, NS, start=start, end=stop)
        return History(cols if bars.length(cols) else bars.empty(), none=none_tail)

    req_start = max(start, stop - max_window_ns) if max_window_ns is not None else start
    tr_hist = await fetch_trades(req_start, stop)

    none_spans = list(tr_hist.none) + none_tail
    if tr_hist.missing and not bars.length(tr_hist.columns) and not tr_hist.unavailable:
        return History(bars.empty(), none=none_spans, missing=True)

    # Whole-second boundary alignment so the oldest bar is never truncated mid-second.
    covered_start = align_covered_start_second(req_start, stop, tr_hist.fetched_start)
    cols = (
        await in_worker(tick_agg.aggregate_trades_columns, tr_hist.columns, NS, start=covered_start, end=stop)
        if bars.length(tr_hist.columns) and covered_start < stop
        else bars.empty()
    )

    if continuous:
        if covered_start > start:
            return History(
                cols,
                none=none_spans,
                unavailable=list(tr_hist.unavailable),
                fetched_start=covered_start,
                stop_after_chunk=True,
            )
        if not bars.length(cols):
            return History(
                bars.empty(),
                empty_reason=tr_hist.empty_reason if not tr_hist.unavailable else None,
                none=none_spans,
                unavailable=list(tr_hist.unavailable),
            )
        return History(cols, none=none_spans, unavailable=list(tr_hist.unavailable))

    # Bounded recent-only REST API (e.g. Bybit ~1,000 recent trades, no historical time cursor):
    # - If bars were synthesized for [covered_start, stop), return them with fetched_start=covered_start
    #   and stop_after_chunk=True so initial warmup succeeds cleanly without poisoning earlier hours yet.
    # - When the caller scrolls left past covered_start (0 trades < stop), surface the honest unavailable
    #   span with retry_at and restrained user guidance so Chart stops cleanly without skipping time.
    if bars.length(cols):
        if covered_start > start:
            return History(
                cols,
                none=none_spans,
                fetched_start=covered_start,
                stop_after_chunk=True,
            )
        return History(cols, none=none_spans)

    unavail = list(tr_hist.unavailable)
    if not unavail and unavailable_problem_fn is not None:
        retry_at, prob = unavailable_problem_fn(start, stop, now)
        unavail.append((start, stop, retry_at, prob))
    if unavail:
        return History(bars.empty(), none=none_spans, unavailable=unavail)
    return History(bars.empty(), empty_reason=tr_hist.empty_reason, none=none_spans)
