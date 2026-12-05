"""Characterization and regression-locking tests for Market microstructure refactoring.

Covers all public and internal exports, sessionScope consistency, trade_id & MAKER_SIDE_VENUES
invariants, bar buy/sell backfill, streaming POC, bounded multi-page trade backfill & dedupe,
footprint trades/auto-hybrid assembly & pagination, live footprint_session, order-book snapshots,
and live recording lifecycle — exercising real Market storage and compute kernels.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from modules.market.backend import bars, calendars
from modules.market.backend import microstructure as ms_mod
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, iso_of_ns, now_ns
from modules.market.backend.sources.base import History, Source, coverage, row
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, market_data_series


def _seed_crypto(market: Market, venue: str = "binance", symbol: str = "BTC/USDT") -> dict[str, Any]:
    iid = market.identity.upsert_contracts(
        venue,
        [
            {
                "venueId": venue,
                "symbol": symbol,
                "displaySymbol": symbol,
                "base": symbol.split("/")[0],
                "quote": symbol.split("/")[1],
                "marketType": "spot",
                "assetClass": "crypto",
                "name": symbol,
                "active": True,
                "calendarId": "24_7",
                "adjustmentEligible": False,
                "contractOrientation": "none",
            }
        ],
    )[0]
    rec = market.identity.record(iid)
    assert rec is not None
    return rec


def _seed_listing(
    market: Market,
    venue: str,
    code: str,
    *,
    asset_class: str = "equity",
    currency: str = "USD",
    calendar_id: str = "XNYS",
) -> dict[str, Any]:
    iid = market.identity.upsert_listings(
        venue,
        [
            {
                "code": code,
                "name": code,
                "assetClass": asset_class,
                "currency": currency,
                "calendarId": calendar_id,
            }
        ],
        source="test",
    )[0]
    rec = market.identity.record(iid)
    assert rec is not None
    return rec


# ── 1. Preserved module exports and Microstructure API surface ──────────────


def test_preserved_module_exports_and_microstructure_api_surface(tmp_path: Path):
    expected_module_exports = (
        "MAKER_SIDE_VENUES",
        "MS",
        "US",
        "_SHANGHAI",
        "_assemble_footprint_bar_dense",
        "_assemble_footprint_bar_sparse",
        "_auto_footprint_step",
        "_auto_footprint_step_from_spans",
        "_auto_footprint_step_mixed",
        "_auto_price_step",
        "_extract_live_trades",
        "_finalize_footprint_bar",
        "_imbalance_runs",
        "_nice_step_value",
        "_parse_live_trade",
        "bin_order_book",
        "bin_price",
        "build_footprint_bars",
        "build_footprint_bars_from_ohlcv",
        "compute_poc_for_windows",
        "normalize_timestamp_ns",
        "normalize_trade_side",
        "trade_session_scope",
        "backfill_bar_volumes_from_trades",
        "Microstructure",
    )
    for name in expected_module_exports:
        assert hasattr(ms_mod, name), f"Missing module export: {name}"

    expected_methods = (
        "_pointer_sig",
        "_invalidate_trades_cache",
        "_get_auto_step_cached",
        "_set_auto_step_cached",
        "_closed_bar_snapshot",
        "_closed_bar_put",
        "_read_trades_cached",
        "trades_key",
        "order_book_key",
        "sync_bar_volumes_from_trades",
        "write_trades",
        "read_trades",
        "write_order_book_snapshot",
        "read_order_book",
        "compute_poc",
        "_default_footprint_span",
        "_max_autofill_span",
        "_call_history_dedup",
        "ensure_footprint_trades",
        "_fallback_price_step",
        "_bucket_bounds",
        "_sub_timeframe_candidates",
        "_read_sub_bars_local",
        "_read_footprint_sub_bars",
        "read_footprint",
        "_read_footprint_impl",
        "footprint_session",
        "list_recordings",
        "start_recording",
        "stop_recording",
        "resume_recordings",
        "_record_loop",
        "_flush_trades",
        "close",
    )
    expected_attrs = (
        "market",
        "recordings_doc",
        "_tasks",
        "_stats",
        "_reconnect_backoff",
        "_inflight_units",
        "_cache_lock",
        "_trade_day_cache",
        "_closed_bar_cache",
        "_auto_step_cache",
    )
    market = Market(None, tmp_path / "m", sources=[])
    try:
        ms = market.microstructure
        for name in expected_methods:
            assert callable(getattr(ms, name, None)), f"Missing Microstructure method: {name}"
        for name in expected_attrs:
            assert hasattr(ms, name), f"Missing Microstructure attribute: {name}"
    finally:
        asyncio.run(market.close())


# ── 2. Unified trade_session_scope, trades_key, order_book_key ──────────────


def test_trade_session_scope_and_keys_match_vocabulary(tmp_path: Path):
    market = Market(None, tmp_path / "m", sources=[])
    try:
        crypto = _seed_crypto(market, "binance", "BTC/USDT")
        fx = _seed_listing(market, "FX", "EURUSD", asset_class="fx", currency="USD", calendar_id="FX_24_5")
        us = _seed_listing(market, "US", "AAPL", asset_class="equity", currency="USD", calendar_id="XNYS")
        cn = _seed_listing(market, "CN", "600519.SH", asset_class="equity", currency="CNY", calendar_id="XSHG")
        mt5 = _seed_listing(market, "mt5:Demo", "XAUUSD", asset_class="fx", currency="USD", calendar_id="mt5:Demo")

        expected_scopes = [
            (crypto, "continuous"),
            (fx, "continuous"),
            (us, "regular"),
            (cn, "regular"),
            (mt5, "regular"),
        ]
        for rec, expected_scope in expected_scopes:
            model = MarketInstrument.from_wire(rec)
            vocab_series = market_data_series(model, "trades")
            assert ms_mod.trade_session_scope(rec) == expected_scope
            assert vocab_series.sessionScope == expected_scope
            t_key = market.microstructure.trades_key(rec, environment="paper")
            ob_key = market.microstructure.order_book_key(rec, environment="paper")
            assert t_key == SeriesKey(rec["instrumentId"], "trades", "last", expected_scope, None, None, "paper")
            assert ob_key == SeriesKey(rec["instrumentId"], "order_book", "last", expected_scope, "1m", None, "paper")
    finally:
        asyncio.run(market.close())


# ── 3. MAKER_SIDE_VENUES, trade_id preservation, cache invalidation ─────────


def test_maker_side_venues_trade_id_preservation_and_cache_invalidation(tmp_path: Path):
    assert ms_mod.MAKER_SIDE_VENUES == frozenset({"coinbase"})
    assert ms_mod.normalize_trade_side("coinbase", "buy", normalized_taker=False) == (-1, "exchange")
    assert ms_mod.normalize_trade_side("coinbase", "sell", normalized_taker=False) == (1, "exchange")
    assert ms_mod.normalize_trade_side("coinbase", "buy", normalized_taker=True) == (1, "exchange")
    assert ms_mod.normalize_trade_side("coinbase", "sell", normalized_taker=True) == (-1, "exchange")

    market = Market(None, tmp_path / "m", sources=[])
    try:
        btc = _seed_crypto(market, "binance", "BTC/USDT")
        eth = _seed_crypto(market, "binance", "ETH/USDT")
        t0 = int(datetime(2026, 4, 1, 10, 0, tzinfo=UTC).timestamp()) * NS

        market.microstructure.write_trades(
            btc,
            {
                "time": np.asarray([t0, t0 + NS], dtype=np.int64),
                "price": np.asarray([80_000.0, 80_010.0]),
                "size": np.asarray([1.2, 0.8]),
                "side": np.asarray([1, -1], dtype=np.int8),
                "trade_id": np.asarray(["tid-1", "tid-2"], dtype=object),
            },
            source="binance",
            fetched=[(t0, t0 + 60 * NS)],
        )
        # Re-writing duplicate trade_id must not double-count
        market.microstructure.write_trades(
            btc,
            {
                "time": np.asarray([t0, t0 + 2 * NS], dtype=np.int64),
                "price": np.asarray([80_000.0, 80_020.0]),
                "size": np.asarray([1.2, 0.5]),
                "side": np.asarray([1, 1], dtype=np.int8),
                "trade_id": np.asarray(["tid-1", "tid-3"], dtype=object),
            },
            source="binance",
            fetched=[],
        )
        stored = market.microstructure.read_trades(btc, t0, t0 + 60 * NS)
        assert len(stored["time"]) == 3
        assert "trade_id" in stored
        assert stored["trade_id"].tolist() == ["tid-1", "tid-2", "tid-3"]

        # Populate caches for both btc and eth, then verify write_trades(btc) only invalidates btc
        btc_key = market.microstructure.trades_key(btc)
        eth_key = market.microstructure.trades_key(eth)
        cached = market.microstructure._read_trades_cached(btc, t0, t0 + 60 * NS)
        assert len(cached["time"]) == 3
        market.microstructure._set_auto_step_cached((btc_key, "1m"), 10.0)
        market.microstructure._set_auto_step_cached((eth_key, "1m"), 1.0)
        market.microstructure._closed_bar_put((btc_key, "1m"), {t0: {"time": str(t0)}})
        market.microstructure._closed_bar_put((eth_key, "1m"), {t0: {"time": str(t0)}})

        market.microstructure.write_trades(
            btc,
            {
                "time": np.asarray([t0 + 3 * NS], dtype=np.int64),
                "price": np.asarray([80_030.0]),
                "size": np.asarray([0.25]),
                "side": np.asarray([-1], dtype=np.int8),
            },
            source="binance",
            fetched=[],
        )
        assert market.microstructure._get_auto_step_cached((btc_key, "1m")) is None
        assert market.microstructure._closed_bar_snapshot((btc_key, "1m")) == {}
        assert market.microstructure._get_auto_step_cached((eth_key, "1m")) == 1.0
        assert market.microstructure._closed_bar_snapshot((eth_key, "1m")) == {t0: {"time": str(t0)}}
    finally:
        asyncio.run(market.close())


# ── 4. Bar volume backfill & compute_poc ────────────────────────────────────


def test_backfill_bar_volumes_preserves_repaired_and_compute_poc_scales(tmp_path: Path):
    market = Market(None, tmp_path / "m", sources=[])
    try:
        btc = _seed_crypto(market, "binance", "BTC/USDT")
        iid = btc["instrumentId"]
        t0 = int(datetime(2026, 2, 1, 12, 0, tzinfo=UTC).timestamp()) * NS
        t1 = t0 + 3600 * NS
        bar_key = SeriesKey(iid, "ohlcv", "last", "continuous", "1h")
        market.store.write(
            bar_key,
            {
                "time": np.asarray([t0, t1], dtype=np.int64),
                "close_time": np.asarray([t1, t1 + 3600 * NS], dtype=np.int64),
                "open": np.asarray([100.0, 102.0]),
                "high": np.asarray([105.0, 106.0]),
                "low": np.asarray([99.0, 101.0]),
                "close": np.asarray([102.0, 105.0]),
                "volume": np.asarray([10.0, 20.0]),
            },
            source="binance",
            fetched=[(t0, t1 + 3600 * NS)],
            repaired=[{"time": str(t0), "open": "100", "high": "104", "low": "99", "close": "102"}],
        )
        res = market.microstructure.write_trades(
            btc,
            {
                "time": np.asarray([t0 + 60 * NS, t0 + 120 * NS, t0 + 180 * NS], dtype=np.int64),
                "price": np.asarray([101.0, 102.0, 102.0]),
                "size": np.asarray([3.0, 4.0, 2.0]),
                "side": np.asarray([1, 1, -1], dtype=np.int8),
            },
            source="binance",
            fetched=[(t0, t1)],
        )
        assert res["barsUpdated"] == 1
        updated_bars = market.store.read(bar_key, t0, t1 + 3600 * NS)
        assert updated_bars["buyVolume"][0] == pytest.approx(7.0)
        assert updated_bars["sellVolume"][0] == pytest.approx(2.0)
        assert np.isnan(updated_bars["buyVolume"][1])
        bar_ptr = market.store.pointer(bar_key)
        assert bar_ptr is not None and len(bar_ptr.get("repaired") or []) == 1
        assert int(bar_ptr["repaired"][0]["time"]) == t0

        # compute_poc with and without price_mult, plus empty opens
        opens = np.asarray([t0, t1], dtype=np.int64)
        closes = np.asarray([t1, t1 + 3600 * NS], dtype=np.int64)
        poc = market.microstructure.compute_poc(btc, opens, closes, price_step=1.0)
        assert poc[0] == pytest.approx(102.0)
        assert np.isnan(poc[1])
        scaled = market.microstructure.compute_poc(
            btc, opens, closes, price_step=1.0, price_mult=np.asarray([0.5, 0.5])
        )
        assert scaled[0] == pytest.approx(51.0)
        assert len(market.microstructure.compute_poc(btc, np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64))) == 0
    finally:
        asyncio.run(market.close())


# ── 5. Bounded backfill, dedupe, fallback, and sub-bar merge ────────────────


def test_call_history_dedup_and_ensure_footprint_trades_pagination(tmp_path: Path):
    async def run():
        t0 = int(datetime(2026, 3, 10, 0, 0, tzinfo=UTC).timestamp()) * NS
        t_mid = t0 + 1800 * NS
        t_end = t0 + 3600 * NS
        calls: list[tuple[int, int, Any]] = []
        entered = asyncio.Event()
        release = asyncio.Event()

        class PaginatedTradesSource(Source):
            id = "mocktr"
            descriptor = {
                "name": "MockTrades",
                "sourceIds": ["mocktr"],
                "kinds": ["trades"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["history"],
            }

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"venues": ["mocktr"], "assetClasses": ["crypto"]}, "trades", [("1m", "2025-01-01", 100)])],
                    concurrency=2,
                    rpm=None,
                )

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                calls.append((start, end, archive))
                if len(calls) == 1:
                    entered.set()
                    await release.wait()
                if start < t_mid:
                    return History(
                        {
                            "time": np.asarray([t0 + 60 * NS], dtype=np.int64),
                            "price": np.asarray([50_000.0]),
                            "size": np.asarray([2.0]),
                            "side": np.asarray([1], dtype=np.int8),
                        },
                        next=t_mid,
                    )
                return History(
                    {
                        "time": np.asarray([t_mid + 60 * NS], dtype=np.int64),
                        "price": np.asarray([50_100.0]),
                        "size": np.asarray([3.0]),
                        "side": np.asarray([-1], dtype=np.int8),
                    }
                )

        market = Market(None, tmp_path / "m", sources=[])
        src = PaginatedTradesSource(market)
        market.registry.add(src)
        await market.registry.refresh("mocktr")
        try:
            rec = _seed_crypto(market, "mocktr", "BTC/USDT")
            key = market.microstructure.trades_key(rec)
            target = market.data.target(rec, "production", "mocktr")

            # Verify concurrent _call_history_dedup coalesces into 1 underlying source call
            task_a = asyncio.create_task(
                market.microstructure._call_history_dedup(key, "mocktr", target, None, t0, t_end, None, 5.0)
            )
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            task_b = asyncio.create_task(
                market.microstructure._call_history_dedup(key, "mocktr", target, None, t0, t_end, None, 5.0)
            )
            release.set()
            res_a, res_b = await asyncio.gather(task_a, task_b)
            assert len(calls) == 1
            assert res_a is res_b
            assert market.microstructure._inflight_units == {}

            # Verify multi-page forward pagination via ensure_footprint_trades
            calls.clear()
            completed = await market.microstructure.ensure_footprint_trades(
                rec, t0, t_end, max_units=5, rest_max_calls=5, rest_timeout_s=5.0
            )
            assert completed == 2
            stored = market.microstructure.read_trades(rec, t0, t_end)
            assert stored["time"].tolist() == [t0 + 60 * NS, t_mid + 60 * NS]
            assert stored["size"].tolist() == pytest.approx([2.0, 3.0])
        finally:
            await market.close()

    asyncio.run(run())


def test_footprint_empty_fallback_validation_pagination_and_sub_bar_merge(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            btc = _seed_crypto(market, "binance", "BTC/USDT")
            btc_with_tick = {**btc, "tickSize": "0.25"}
            assert await market.microstructure._fallback_price_step(btc_with_tick) == pytest.approx(0.25)
            assert await market.microstructure._fallback_price_step(btc) == pytest.approx(0.01)

            # Empty trades graceful fallback
            empty_fp = await market.microstructure.read_footprint(
                {"symbol": btc["instrumentId"], "timeframe": "1m", "mode": "trades"}
            )
            assert empty_fp["bars"] == []
            assert empty_fp["total"] == 0
            assert empty_fp["nextCursor"] is None
            assert empty_fp["priceStep"] > 0

            # Validation errors
            with pytest.raises(MarketError) as e_tf:
                await market.microstructure.read_footprint({"symbol": btc["instrumentId"], "timeframe": "1w"})
            assert e_tf.value.code == "invalid_input"
            with pytest.raises(MarketError) as e_mode:
                await market.microstructure.read_footprint(
                    {"symbol": btc["instrumentId"], "timeframe": "1m", "mode": "bogus"}
                )
            assert e_mode.value.code == "invalid_input"
            with pytest.raises(MarketError) as e_cur:
                await market.microstructure.read_footprint(
                    {"symbol": btc["instrumentId"], "timeframe": "1m", "cursor": "before:abc"}
                )
            assert e_cur.value.code == "invalid_input"

            # Explicit start forward pagination with limit & numeric cursor
            t0 = int(datetime(2026, 3, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
            times = [t0 + i * 60 * NS + 5 * NS for i in range(5)]
            market.microstructure.write_trades(
                btc,
                {
                    "time": np.asarray(times, dtype=np.int64),
                    "price": np.asarray([100.0 + i for i in range(5)]),
                    "size": np.asarray([1.0] * 5),
                    "side": np.asarray([1, -1, 1, -1, 1], dtype=np.int8),
                },
                source="binance",
                fetched=[(t0, t0 + 5 * 60 * NS)],
            )
            p1 = await market.microstructure.read_footprint(
                {
                    "symbol": btc["instrumentId"],
                    "timeframe": "1m",
                    "mode": "trades",
                    "start": iso_of_ns(t0),
                    "end": iso_of_ns(t0 + 5 * 60 * NS),
                    "priceStep": 1.0,
                    "limit": 2,
                }
            )
            assert len(p1["bars"]) == 2
            assert p1["total"] == 5
            assert p1["nextCursor"] == "2"

            p2 = await market.microstructure.read_footprint(
                {
                    "symbol": btc["instrumentId"],
                    "timeframe": "1m",
                    "mode": "trades",
                    "start": iso_of_ns(t0),
                    "end": iso_of_ns(t0 + 5 * 60 * NS),
                    "priceStep": 1.0,
                    "limit": 2,
                    "cursor": "2",
                }
            )
            assert [int(b["time"]) for b in p2["bars"]] == [t0 + 2 * 60 * NS, t0 + 3 * 60 * NS]
            assert p2["nextCursor"] == "4"

            # Sub-bar gap merge: 1m covers 4 of 5 days (80% >= adequate 75%), 1h covers day 0 missing from 1m
            base_day = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
            day_opens = np.asarray([int((base_day + timedelta(days=i)).timestamp()) * NS for i in range(5)], dtype=np.int64)
            day_closes = day_opens + DAY_NS
            k1m = SeriesKey(btc["instrumentId"], "ohlcv", "last", "continuous", "1m")
            k1h = SeriesKey(btc["instrumentId"], "ohlcv", "last", "continuous", "1h")
            t_1m = np.asarray([int(day_opens[d]) + 60 * NS for d in range(1, 5)], dtype=np.int64)
            market.store.write(
                k1m,
                {
                    "time": t_1m,
                    "close_time": t_1m + 60 * NS,
                    "open": np.full(4, 50_000.0),
                    "high": np.full(4, 50_100.0),
                    "low": np.full(4, 49_900.0),
                    "close": np.full(4, 50_050.0),
                    "volume": np.full(4, 10.0),
                },
                source="binance",
                fetched=[(int(day_opens[1]), int(day_closes[-1]))],
            )
            t_1h = np.asarray([int(day_opens[0]) + 3600 * NS], dtype=np.int64)
            market.store.write(
                k1h,
                {
                    "time": t_1h,
                    "close_time": t_1h + 3600 * NS,
                    "open": np.asarray([49_500.0]),
                    "high": np.asarray([49_600.0]),
                    "low": np.asarray([49_400.0]),
                    "close": np.asarray([49_550.0]),
                    "volume": np.asarray([25.0]),
                },
                source="binance",
                fetched=[(int(day_opens[0]), int(day_closes[0]))],
            )
            sub_tf, _sub_key, merged_cols, sig = await market.microstructure._read_footprint_sub_bars(
                btc,
                "1d",
                DAY_NS,
                "continuous",
                int(day_opens[0]),
                int(day_closes[-1]),
                environment="production",
                now=int(day_closes[-1]) + DAY_NS,
                allow_fill=False,
                target_opens=day_opens,
                target_closes=day_closes,
            )
            assert sub_tf == "1m"
            assert sig[0] == "merged"
            assert bars.length(merged_cols) == 5

            # Bucket bounds check for continuous, daily, and regular calendars
            lo_c, hi_c = market.microstructure._bucket_bounds("24_7", "5m", 5 * 60 * NS, t0 + 123 * NS)
            assert (lo_c, hi_c) == (t0, t0 + 5 * 60 * NS)
            lo_d, hi_d = market.microstructure._bucket_bounds("24_7", "1d", DAY_NS, t0 + 3600 * NS)
            assert (lo_d, hi_d) == (t0, t0 + DAY_NS)
            expected_opens, expected_closes = calendars.bar_grid("XSHG", "1h", t0, t0 + 7 * DAY_NS, "regular")
            if len(expected_opens):
                mid_bar = int(expected_opens[0]) + 10 * NS
                lo_r, hi_r = market.microstructure._bucket_bounds("XSHG", "1h", 3600 * NS, mid_bar)
                assert (lo_r, hi_r) == (int(expected_opens[0]), int(expected_closes[0]))
        finally:
            await market.close()

    asyncio.run(run())


# ── 6. Order-book snapshots, live recordings, and footprint_session ─────────


def test_order_book_snapshots_recordings_and_footprint_session_rollover(tmp_path: Path):
    async def run():
        t0 = int(datetime(2026, 3, 15, 8, 0, tzinfo=UTC).timestamp()) * NS

        class LiveMockSource(Source):
            id = "mocklive"
            descriptor = {
                "name": "MockLive",
                "sourceIds": ["mocklive"],
                "kinds": ["trades", "order_book"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["live"],
            }

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [
                        row({"venues": ["mocklive"], "assetClasses": ["crypto"]}, "trades", [], live="realtime"),
                        row({"venues": ["mocklive"], "assetClasses": ["crypto"]}, "order_book", [], live="realtime"),
                    ],
                    concurrency=2,
                    rpm=None,
                )

            async def live(self, source_id, target, kind, timeframe, price_basis, depth):
                if kind == "trades":
                    yield {"type": "subscribed"}
                    yield {"type": "trade", "id": "t1", "time": t0 + 10 * NS, "price": 100.0, "size": 2.0, "side": "buy"}
                    # Next minute bucket triggers closed=True on first bucket + closed=False on second
                    yield {
                        "type": "trade",
                        "id": "t2",
                        "time": t0 + 65 * NS,
                        "price": 101.0,
                        "size": 3.0,
                        "side": "sell",
                    }
                elif kind == "order_book":
                    yield {"type": "subscribed"}
                    yield {
                        "type": "book",
                        "time": t0 + 15 * NS,
                        "bids": [[99.9, 5.0], [99.5, 2.0]],
                        "asks": [[100.1, 4.0], [100.5, 1.0]],
                    }

        market = Market(None, tmp_path / "m", sources=[])
        src = LiveMockSource(market)
        market.registry.add(src)
        await market.registry.refresh("mocklive")
        try:
            rec = _seed_crypto(market, "mocklive", "BTC/USDT")
            cn_rec = _seed_listing(market, "CN", "600519.SH", calendar_id="XSHG")

            # Order-book direct write/read floors timestamp to 1m bucket
            market.microstructure.write_order_book_snapshot(
                rec, t0 + 42 * NS, [[100.4, 2.0], [100.1, 1.0]], [[100.6, 3.0]], price_step=1.0, source="mocklive"
            )
            ob = market.microstructure.read_order_book(rec, t0, t0 + 60 * NS)
            assert len(ob) == 1
            assert int(ob[0]["time"]) == t0
            assert ob[0]["bids"] == [[100.0, 3.0]]
            assert ob[0]["asks"] == [[101.0, 3.0]]

            # Recording validations
            with pytest.raises(MarketError) as e_kind:
                await market.microstructure.start_recording(rec, "invalid")
            assert e_kind.value.code == "invalid_input"
            with pytest.raises(MarketError) as e_cn:
                await market.microstructure.start_recording(cn_rec, "order_book")
            assert e_cn.value.code == "unsupported"
            with pytest.raises(MarketError) as e_nolive:
                await market.microstructure.start_recording(cn_rec, "trades")
            assert e_nolive.value.code == "unsupported"

            # Start order_book recording -> finishes mock stream -> updates doc priceStep -> list & stop
            started = await market.microstructure.start_recording(rec, "order_book", price_step=0.0)
            rec_id = started["id"]
            await asyncio.gather(*market.microstructure._tasks.values(), return_exceptions=True)
            recs = market.microstructure.list_recordings()
            assert len(recs) == 1 and recs[0]["id"] == rec_id and recs[0]["rows"] == 1
            assert recs[0]["priceStep"] > 0
            stopped = await market.microstructure.stop_recording(rec_id)
            assert stopped == {"id": rec_id, "stopped": True}
            assert market.microstructure.list_recordings() == []

            # footprint_session rollover emits closed=True on bucket 1 and closed=False on bucket 2
            events: list[dict[str, Any]] = []
            async for ev in market.microstructure.footprint_session(
                {"instrument": rec, "timeframe": "1m", "priceStep": 1.0}
            ):
                events.append(ev)
            bar_events = [e for e in events if e["type"] == "bar"]
            assert any(e["closed"] is True and int(e["bar"]["time"]) == t0 for e in bar_events)
            assert any(e["closed"] is False and int(e["bar"]["time"]) == t0 + 60 * NS for e in bar_events)

            # No live trades source -> snapshot + degraded status
            no_live_events = [
                ev
                async for ev in market.microstructure.footprint_session(
                    {"instrument": cn_rec, "timeframe": "1m", "priceStep": 1.0}
                )
            ]
            assert no_live_events[0]["type"] == "snapshot"
            assert no_live_events[1]["type"] == "status" and no_live_events[1]["state"] == "degraded"

            # Start trades recording -> flushes buffered trades to disk and updates stats
            tr_started = await market.microstructure.start_recording(rec, "trades")
            tr_id = tr_started["id"]
            await asyncio.gather(*market.microstructure._tasks.values(), return_exceptions=True)
            tr_recs = market.microstructure.list_recordings()
            assert len(tr_recs) == 1 and tr_recs[0]["id"] == tr_id and tr_recs[0]["rows"] == 2
            tr_stored = market.microstructure.read_trades(rec, t0, t0 + 120 * NS)
            assert len(tr_stored["time"]) == 2
            await market.microstructure.stop_recording(tr_id)
        finally:
            await market.close()

    asyncio.run(run())


def test_ensure_footprint_trades_backward_stop_unfetched_and_skip_today_rest(tmp_path: Path):
    async def run():
        now = now_ns()
        today_mid = (now // DAY_NS) * DAY_NS
        yest_start = today_mid - DAY_NS
        yest_mid = yest_start + 12 * 3600 * NS

        class BackwardAndUnfetchedSource(Source):
            id = "mockbw"
            descriptor = {
                "name": "MockBW",
                "sourceIds": ["mockbw"],
                "kinds": ["trades"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["history"],
            }

            def __init__(self, market):
                super().__init__(market)
                self.mode = "backward"
                self.calls: list[tuple[int, int]] = []

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"venues": ["mockbw"], "assetClasses": ["crypto"]}, "trades", [("1m", "P7D", 100)])],
                    concurrency=2,
                    rpm=None,
                )

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                self.calls.append((start, end))
                if self.mode == "backward":
                    if end > yest_mid:
                        return History(
                            {
                                "time": np.asarray([yest_mid + 60 * NS], dtype=np.int64),
                                "price": np.asarray([60_100.0]),
                                "size": np.asarray([1.5]),
                                "side": np.asarray([1], dtype=np.int8),
                            },
                            fetched_start=yest_mid,
                        )
                    return History(
                        {
                            "time": np.asarray([yest_start + 60 * NS], dtype=np.int64),
                            "price": np.asarray([60_000.0]),
                            "size": np.asarray([2.5]),
                            "side": np.asarray([-1], dtype=np.int8),
                        },
                        fetched_start=start,
                    )
                # stop_unfetched: fetched_start == end with partial rows -> saved unfetched and marked incomplete
                return History(
                    {
                        "time": np.asarray([start + 30 * NS], dtype=np.int64),
                        "price": np.asarray([60_200.0]),
                        "size": np.asarray([0.75]),
                        "side": np.asarray([1], dtype=np.int8),
                    },
                    fetched_start=end,
                )

        market = Market(None, tmp_path / "m", sources=[])
        src = BackwardAndUnfetchedSource(market)
        market.registry.add(src)
        await market.registry.refresh("mockbw")
        try:
            rec = _seed_crypto(market, "mockbw", "BTC/USDT")
            # 1. Backward pagination stitches yesterday in 2 calls
            completed = await market.microstructure.ensure_footprint_trades(
                rec, yest_start, today_mid, max_units=4, rest_max_calls=4, rest_timeout_s=5.0
            )
            assert completed == 2
            got = market.microstructure.read_trades(rec, yest_start, today_mid)
            assert got["time"].tolist() == [yest_start + 60 * NS, yest_mid + 60 * NS]

            # 2. skip_today_rest marks today's gap incomplete without hitting REST
            src.calls.clear()
            inc_today: list[tuple[int, int]] = []
            c2 = await market.microstructure.ensure_footprint_trades(
                rec, today_mid, now, skip_today_rest=True, incomplete_out=inc_today
            )
            assert c2 == 0 and src.calls == []
            assert len(inc_today) >= 1

            # 3. stop_unfetched persists partial rows without fetched span and marks incomplete
            src.mode = "unfetched"
            inc_uf: list[tuple[int, int]] = []
            c3 = await market.microstructure.ensure_footprint_trades(
                rec, today_mid, today_mid + 300 * NS, incomplete_out=inc_uf
            )
            assert c3 == 1
            assert len(inc_uf) == 1
            got_today = market.microstructure.read_trades(rec, today_mid, today_mid + 300 * NS)
            assert len(got_today["time"]) == 1
        finally:
            await market.close()

    asyncio.run(run())

