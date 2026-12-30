"""Microstructure storage, bar buy/sell backfill, footprint coordinator, and live recordings.

Pure computational kernels (trade normalization, footprint bucketing, OHLCV intrabar
approximation, streaming POC, order-book binning, auto price-step) live in
``microstructure_calc.py``; cohesive storage, backfill, footprint, live-session, and
order-book/recording helpers live under ``microstructure_parts/``. All public and
internal symbols are re-exported here for full caller compatibility.

Design invariants (v0.3.0):
- Base K-line Parquet files store nullable raw ``turnover``, ``buyVolume``, ``sellVolume``;
  legacy 5-column OHLCV files remain untouched and readable.
- ``delta = buyVolume - sellVolume`` is derived on read (not stored as a separate K-line column).
- Backfilling ``trades`` only updates closed base K-line bars whose full ``[open, close)`` span is
  authoritatively covered in stored trades, recomputing from all persisted trades inside each bar
  under both the trades lock and the OHLCV lock (never overwriting a whole bar from a partial batch).
- ``poc`` (Point of Control) is NOT additive across timeframes and is NOT stored in K-line
  Parquet files: it is computed on-the-fly from partitioned ``trades`` over each target bar
  window (and scaled by the price adjustment multiplier on adjusted reads).
- Crypto live recordings support 1m price-binned ``order_book`` snapshots and ``trades``;
  CN A-share recordings support ``trades`` ONLY (no order-book recording).
"""

from __future__ import annotations

import asyncio
import threading
from collections import OrderedDict
from typing import Any

import numpy as np

from .microstructure_calc import (  # noqa: F401 - re-exported for full caller compatibility
    MAKER_SIDE_VENUES,
    MS,
    US,
    _assemble_footprint_bar_dense,
    _assemble_footprint_bar_sparse,
    _auto_footprint_step,
    _auto_footprint_step_from_spans,
    _auto_footprint_step_mixed,
    _auto_price_step,
    _extract_live_trades,
    _finalize_footprint_bar,
    _imbalance_runs,
    _nice_step_value,
    _parse_live_trade,
    bin_order_book,
    bin_price,
    build_footprint_bars,
    build_footprint_bars_from_ohlcv,
    compute_poc_for_windows,
    normalize_timestamp_ns,
    normalize_trade_side,
)
from .microstructure_parts import backfill as _backfill
from .microstructure_parts import footprint as _footprint
from .microstructure_parts import orderbook as _orderbook
from .microstructure_parts import session as _session
from .microstructure_parts import storage as _storage
from .microstructure_parts import sub_bars as _sub_bars
from .microstructure_parts.backfill import _SHANGHAI  # noqa: F401 - re-exported for compatibility
from .microstructure_parts.storage import (  # noqa: F401 - re-exported for compatibility
    backfill_bar_volumes_from_trades,
    trade_session_scope,
)
from .store import DocumentStore, SeriesKey


class Microstructure:
    """Manages trades storage, bar backfill, streaming POC, footprint reads/streams, order-book snapshots,
    and live recordings (independent of the ``autoUpdate`` setting)."""

    def __init__(self, market):
        self.market = market
        self.recordings_doc = DocumentStore(market.root, "recordings")
        self._tasks: dict[str, asyncio.Task] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._reconnect_backoff: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)
        self._inflight_units: dict[tuple[SeriesKey, int, int, str], asyncio.Task] = {}
        self._cache_lock = threading.Lock()
        self._trade_day_cache: OrderedDict[tuple[SeriesKey, int, tuple], dict[str, np.ndarray]] = OrderedDict()
        self._closed_bar_cache: OrderedDict[tuple, dict[int, dict[str, Any] | None]] = OrderedDict()
        self._auto_step_cache: OrderedDict[tuple, float] = OrderedDict()
        self._poc_cache: OrderedDict[tuple, float] = OrderedDict()

    # ── storage keys, bounded caches, trades I/O, bar backfill & POC ────────

    def _pointer_sig(self, key: SeriesKey) -> tuple:
        return _storage.pointer_sig(self.market.store, key)

    def _invalidate_trades_cache(self, key: SeriesKey) -> None:
        _storage.invalidate_trades_cache(self, key)

    def _get_auto_step_cached(self, key: tuple) -> float | None:
        return _storage.get_auto_step_cached(self, key)

    def _set_auto_step_cached(self, key: tuple, step: float) -> None:
        _storage.set_auto_step_cached(self, key, step)

    def _closed_bar_snapshot(self, key: tuple) -> dict[int, dict[str, Any] | None]:
        return _storage.closed_bar_snapshot(self, key)

    def _closed_bar_put(self, key: tuple, entries: dict[int, dict[str, Any] | None]) -> None:
        _storage.closed_bar_put(self, key, entries)

    def _read_trades_cached(
        self,
        record: dict[str, Any],
        start: int,
        end: int,
        *,
        environment: str = "production",
        sig: tuple | None = None,
    ) -> dict[str, np.ndarray]:
        return _storage.read_trades_cached(self, record, start, end, environment=environment, sig=sig)

    def trades_key(self, instrument: dict, environment: str = "production") -> SeriesKey:
        return _storage.trades_key(instrument, environment)

    def order_book_key(self, instrument: dict, environment: str = "production") -> SeriesKey:
        return _storage.order_book_key(instrument, environment)

    async def sync_bar_volumes_from_trades(
        self,
        instrument_id: str,
        trades: dict[str, np.ndarray],
        *,
        environment: str = "production",
        trades_key: SeriesKey | None = None,
    ) -> int:
        return await _storage.sync_bar_volumes_from_trades(
            self, instrument_id, trades, environment=environment, trades_key=trades_key
        )

    def write_trades(
        self,
        instrument: dict,
        trades: dict[str, np.ndarray],
        *,
        source: str,
        fetched: list[tuple[int, int]] = (),
        environment: str = "production",
    ) -> dict[str, Any]:
        return _storage.write_trades(self, instrument, trades, source=source, fetched=fetched, environment=environment)

    def read_trades(
        self, instrument: dict, start: int | None, end: int | None, *, environment: str = "production"
    ) -> dict[str, np.ndarray]:
        return _storage.read_trades(self, instrument, start, end, environment=environment)

    def compute_poc(
        self,
        instrument: dict,
        opens: np.ndarray,
        closes: np.ndarray,
        *,
        price_step: float | None = None,
        price_mult: np.ndarray | None = None,
        environment: str = "production",
    ) -> np.ndarray:
        return _storage.compute_poc(
            self, instrument, opens, closes, price_step=price_step, price_mult=price_mult, environment=environment
        )

    # ── on-demand trade backfill & sub-timeframe OHLCV reads ────────────────

    @staticmethod
    def _default_footprint_span(step_ns: int) -> int:
        return _backfill.default_footprint_span(step_ns)

    @staticmethod
    def _max_autofill_span(step_ns: int) -> int:
        return _backfill.max_autofill_span(step_ns)

    async def _call_history_dedup(
        self,
        key: SeriesKey,
        source_id: str,
        target: Any,
        base: str | None,
        cursor: int,
        end_cursor: int,
        archive: Any,
        timeout: float,
    ):
        return await _backfill.call_history_dedup(
            self, key, source_id, target, base, cursor, end_cursor, archive, timeout
        )

    async def ensure_footprint_trades(
        self,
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
        return await _backfill.ensure_footprint_trades(
            self,
            record,
            fill_start,
            end_ns,
            environment=environment,
            max_units=max_units,
            archive_max_units=archive_max_units,
            timeout_s=timeout_s,
            rest_max_calls=rest_max_calls,
            rest_timeout_s=rest_timeout_s,
            skip_today_rest=skip_today_rest,
            incomplete_out=incomplete_out,
        )

    @staticmethod
    def _sub_timeframe_candidates(tf: str, step_ns: int, span_ns: int) -> list[str]:
        return _sub_bars.sub_timeframe_candidates(tf, step_ns, span_ns)

    def _read_sub_bars_local(self, plan, start_ns: int, end_ns: int) -> dict[str, np.ndarray]:
        return _sub_bars.read_sub_bars_local(self, plan, start_ns, end_ns)

    async def _read_footprint_sub_bars(
        self,
        record: dict[str, Any],
        tf: str,
        step_ns: int,
        scope: str,
        need_start: int,
        need_end: int,
        *,
        environment: str,
        now: int,
        allow_fill: bool = True,
        target_opens: np.ndarray | None = None,
        target_closes: np.ndarray | None = None,
        fill_timeout_s: float = 15.0,
    ) -> tuple[str | None, SeriesKey | None, dict[str, np.ndarray], tuple]:
        return await _sub_bars.read_footprint_sub_bars(
            self,
            record,
            tf,
            step_ns,
            scope,
            need_start,
            need_end,
            environment=environment,
            now=now,
            allow_fill=allow_fill,
            target_opens=target_opens,
            target_closes=target_closes,
            fill_timeout_s=fill_timeout_s,
        )

    # ── footprint reads & live footprint_session stream ─────────────────────

    async def _fallback_price_step(self, record: dict[str, Any], environment: str = "production") -> float:
        return await _footprint.fallback_price_step(self, record, environment=environment)

    def _bucket_bounds(self, cal_id: str, tf: str, step_ns: int, ts: int) -> tuple[int, int]:
        return _footprint.bucket_bounds(cal_id, tf, step_ns, ts)

    async def read_footprint(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._read_footprint_impl(request)

    async def _read_footprint_impl(
        self,
        request: dict[str, Any],
        *,
        autofill_max_span_ns: int | None = None,
        max_units: int = 30,
        archive_max_units: int = 1,
        timeout_s: float = 25.0,
        rest_max_calls: int = 3,
        rest_timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        return await _footprint.read_footprint_impl(
            self,
            request,
            autofill_max_span_ns=autofill_max_span_ns,
            max_units=max_units,
            archive_max_units=archive_max_units,
            timeout_s=timeout_s,
            rest_max_calls=rest_max_calls,
            rest_timeout_s=rest_timeout_s,
        )

    async def footprint_session(self, params: dict[str, Any]):
        stream = _session.footprint_session(self, params)
        try:
            async for event in stream:
                yield event
        finally:
            await stream.aclose()

    # ── order-book snapshots & live recording manager ───────────────────────

    def write_order_book_snapshot(
        self,
        instrument: dict,
        ts_ns: int,
        bids: list,
        asks: list,
        *,
        price_step: float,
        source: str,
        environment: str = "production",
    ) -> None:
        _orderbook.write_order_book_snapshot(
            self, instrument, ts_ns, bids, asks, price_step=price_step, source=source, environment=environment
        )

    def read_order_book(
        self, instrument: dict, start: int | None, end: int | None, *, environment: str = "production"
    ) -> list[dict[str, Any]]:
        return _orderbook.read_order_book(self, instrument, start, end, environment=environment)

    def list_recordings(self) -> list[dict[str, Any]]:
        return _orderbook.list_recordings(self)

    async def start_recording(
        self, instrument: dict, kind: str, *, price_step: float = 0.0, environment: str = "production"
    ) -> dict[str, Any]:
        return await _orderbook.start_recording(
            self, instrument, kind, price_step=price_step, environment=environment
        )

    async def start_exchange_recording(
        self,
        venue_id: str,
        market_type: str = "swap",
        *,
        kind: str = "liquidations",
        orientation: str | None = None,
        environment: str = "production",
    ) -> dict[str, Any]:
        return await _orderbook.start_exchange_recording(
            self, venue_id, market_type, kind=kind, orientation=orientation, environment=environment
        )

    async def stop_recording(self, rec_id: str) -> dict[str, Any]:
        return await _orderbook.stop_recording(self, rec_id)

    async def resume_recordings(self) -> int:
        return await _orderbook.resume_recordings(self)

    async def _record_loop(
        self, rec_id: str, instrument: dict, kind: str, price_step: float, environment: str
    ) -> None:
        await _orderbook.record_loop(self, rec_id, instrument, kind, price_step, environment)

    async def _flush_trades(
        self,
        instrument: dict,
        buf: list[tuple[int, float, float, int] | tuple[int, float, float, int, str]],
        source_id: str,
        environment: str,
        stats: dict,
        *,
        fetched: list[tuple[int, int]] | tuple[tuple[int, int], ...] | None = None,
    ) -> None:
        await _orderbook.flush_trades(self, instrument, buf, source_id, environment, stats, fetched=fetched)

    async def close(self) -> None:
        await _orderbook.close_recordings(self)
