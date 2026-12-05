"""Characterization & locking unit tests for Market Screener refactoring (Lane 1 Task 1.4).

Covers:
1. Public/internal exports, constants, and preset localization contract.
2. Scope resolution across CN / HK / US / crypto / MT5 / watchlist / symbols / instruments + caching.
3. Multi-layer snapshot merge (bars + financials + live quotes + pools + margin + crypto funding/OI),
   all-NaN financials non-shadowing invariant, equity spot vs crypto venue:symbol isolation,
   live-quote stitching, and intraday bar loading.
4. Formula AST evaluation, indicators, raw-vs-adjusted semantics, NaN != 0 -> False,
   and missing rhs/lo/hi or ordered None comparison ContractError('invalid_input') guards.
5. Filtering (conditionCounts), numeric/string sorting (NaN/None always last), grouping,
   computed extra columns, cursor pagination, and Parquet file export.
6. ScreenerWorkerPool script execution isolation, timeout recovery, error formatting, and cleanup.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import pytest
from talyx_sdk.errors import ContractError

from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.screener import (
    AUTO_FILL_MAX_SECONDS,
    DEFAULT_SCRIPT_TIMEOUT_SECONDS,
    FINANCIAL_ALIASES,
    INDICATOR_FUNCS,
    OFFICIAL_PRESETS,
    PRESETS_BY_ID,
    PRICE_FIELDS,
    SCRIPT_SIGNATURE_HINT,
    SERIES_FIELDS,
    SNAPSHOT_ONLY_FIELDS,
    Screener,
    ScreenerWorkerPool,
    _clean_num,
)
from modules.market.backend.screener_formula import (
    _eval_formula_ast,
    _EvalContext,
    _FormulaRequirements,
    _looks_like_text_field,
    _record_asset_class,
    _sql_quote_path,
    _to_bool_mask,
    analyze_formula,
    condition_to_formula,
    conditions_to_formula,
)
from modules.market.backend.store import SeriesKey


def _make_daily(start_date: str, closes: list[float], *, volume: float = 1000.0) -> dict[str, np.ndarray]:
    base = datetime.fromisoformat(start_date).replace(tzinfo=UTC)
    times = np.asarray([int((base + timedelta(days=i)).timestamp()) * NS for i in range(len(closes))], dtype=np.int64)
    c = np.asarray(closes, dtype=np.float64)
    v = np.full(len(closes), volume, dtype=np.float64)
    return {
        "time": times,
        "close_time": times + DAY_NS - 1,
        "open": c * 0.99,
        "high": c * 1.02,
        "low": c * 0.98,
        "close": c,
        "volume": v,
        "turnover": c * v,
    }


def _make_hourly(start_dt: datetime, closes: list[float], *, volume: float = 500.0) -> dict[str, np.ndarray]:
    hour_ns = 3600 * NS
    times = np.asarray([int((start_dt + timedelta(hours=i)).timestamp()) * NS for i in range(len(closes))], dtype=np.int64)
    c = np.asarray(closes, dtype=np.float64)
    v = np.full(len(closes), volume, dtype=np.float64)
    return {
        "time": times,
        "close_time": times + hour_ns - 1,
        "open": c,
        "high": c * 1.01,
        "low": c * 0.99,
        "close": c,
        "volume": v,
        "turnover": c * v,
    }


# ── 1. Exports, Presets & Request Validation Contract ────────────────────────


def test_exports_presets_and_validation_contract(tmp_path: Path):
    assert Screener is not None
    assert ScreenerWorkerPool is not None
    assert AUTO_FILL_MAX_SECONDS == 60.0
    assert DEFAULT_SCRIPT_TIMEOUT_SECONDS == 15.0
    assert len(OFFICIAL_PRESETS) >= 15
    assert set(PRESETS_BY_ID.keys()) == {p["id"] for p in OFFICIAL_PRESETS}
    assert "pe" in FINANCIAL_ALIASES and "market_cap" in FINANCIAL_ALIASES
    assert {"open", "high", "low", "close"} == PRICE_FIELDS
    assert "close" in SERIES_FIELDS and "poc" in SERIES_FIELDS
    assert "funding_8h" in SNAPSHOT_ONLY_FIELDS and "market_cap" in SNAPSHOT_ONLY_FIELDS
    assert {"sma", "ema", "rsi", "macd", "atr"} <= INDICATOR_FUNCS
    assert "SCREEN" in SCRIPT_SIGNATURE_HINT
    assert _looks_like_text_field("industry") and not _looks_like_text_field("close")
    assert _sql_quote_path("C:\\O'Brien\\2026.parquet") == "'C:/O''Brien/2026.parquet'"
    assert _clean_num(np.nan) is None
    assert _clean_num(np.inf) is None
    assert _clean_num(np.bool_(True)) is True
    assert _clean_num(np.int64(7)) == 7
    assert _clean_num(np.float64(1.23456789)) == 1.234568

    async def scenario():
        m = Market(None, tmp_path / "m_exp", sources=[])
        try:
            # presets() returns fresh copies without mutating OFFICIAL_PRESETS
            first_raw_name = OFFICIAL_PRESETS[0]["name"]
            localized = m.screener.presets()
            assert len(localized) == len(OFFICIAL_PRESETS)
            localized[0]["name"] = "MUTATED"
            assert OFFICIAL_PRESETS[0]["name"] == first_raw_name

            with pytest.raises(ContractError) as e_mode:
                await m.screener.run({"mode": "invalid_mode"})
            assert e_mode.value.code == "invalid_input"

            with pytest.raises(ContractError) as e_preset:
                await m.screener.run({"presetId": "preset:does_not_exist"})
            assert e_preset.value.code == "not_found"

            with pytest.raises(ContractError) as e_ws:
                await m.screener.run({"screenId": "scr-1"})
            assert e_ws.value.code == "invalid_input"

            with pytest.raises(ContractError) as e_wl:
                await m.screener.run({"mode": "formula", "scope": {"kind": "watchlist", "watchlistId": "wl-1"}, "formula": "pct > 0"})
            assert e_wl.value.code == "invalid_input"
        finally:
            await m.close()

    asyncio.run(scenario())


# ── 2. Scope Resolution across CN / HK / US / Crypto / MT5 / Watchlist ───────


def test_scope_resolution_markets_crypto_mt5_watchlist_and_cache(tmp_path: Path):
    async def scenario():
        m = Market(None, tmp_path / "m_scope", sources=[])
        try:
            id_cn = m.identity.upsert_listings(
                "CN", [{"code": "600519.SH", "name": "贵州茅台", "assetClass": "equity", "currency": "CNY"}], source="test",
            )[0]
            id_cn_inactive = m.identity.upsert_listings(
                "CN", [{"code": "600999.SH", "name": "退市示例", "assetClass": "equity", "currency": "CNY"}], source="test",
            )[0]
            m.identity.db().execute("UPDATE instruments SET active = 0 WHERE id = ?", (id_cn_inactive,))
            m.identity.db().commit()
            m.identity.revision += 1
            id_hk = m.identity.upsert_listings(
                "HK", [{"code": "00700.HK", "name": "Tencent", "assetClass": "equity", "currency": "HKD"}], source="test",
            )[0]
            id_us = m.identity.upsert_listings(
                "US", [{"code": "NVDA", "name": "NVIDIA", "assetClass": "equity", "currency": "USD"}], source="test",
            )[0]
            id_mt5 = m.identity.upsert_listings(
                "MT5", [{"code": "EURUSD", "name": "Euro / USD", "assetClass": "fx", "currency": "USD"}], source="test",
            )[0]
            id_bn_spot = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC", "base": "BTC", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            id_bn_swap = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC Perp", "base": "BTC", "quote": "USDT",
                    "marketType": "swap", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            id_okx_spot = m.identity.upsert_contracts(
                "okx",
                [{
                    "venueId": "okx", "symbol": "RUNE/USDT", "displaySymbol": "RUNE/USDT",
                    "venueSymbol": "RUNE-USDT", "name": "THORChain", "base": "RUNE", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            id_tok_eq = m.identity.upsert_contracts(
                "bitget",
                [{
                    "venueId": "bitget", "symbol": "RANT/USDT", "displaySymbol": "RANT/USDT",
                    "venueSymbol": "RANTUSDT", "name": "RANT", "base": "RANT", "quote": "USDT",
                    "marketType": "spot", "assetClass": "tokenized_equity", "calendarId": "24_7", "active": True,
                }],
            )[0]

            # CN active vs includeInactive
            cn_active = await m.screener._resolve_scope({"kind": "market", "market": "CN"}, None)
            assert [r["instrumentId"] for r in cn_active] == [id_cn]
            cn_all = await m.screener._resolve_scope({"kind": "market", "market": "CN", "includeInactive": True}, None)
            assert {r["instrumentId"] for r in cn_all} == {id_cn, id_cn_inactive}

            # Scope cache returns identical list object on repeat hit, invalidates on identity revision bump
            cn_cached = await m.screener._resolve_scope({"kind": "market", "market": "CN"}, None)
            assert cn_cached is cn_active
            id_cn2 = m.identity.upsert_listings(
                "CN", [{"code": "000001.SZ", "name": "平安银行", "assetClass": "equity", "currency": "CNY"}], source="test",
            )[0]
            cn_after = await m.screener._resolve_scope({"kind": "market", "market": "CN"}, None)
            assert {r["instrumentId"] for r in cn_after} == {id_cn, id_cn2}

            # HK / US / MT5 scopes
            assert [r["instrumentId"] for r in await m.screener._resolve_scope({"kind": "market", "market": "HK"}, None)] == [id_hk]
            assert [r["instrumentId"] for r in await m.screener._resolve_scope({"kind": "market", "market": "US"}, None)] == [id_us]
            assert [r["instrumentId"] for r in await m.screener._resolve_scope({"kind": "market", "market": "MT5"}, None)] == [id_mt5]

            # Crypto scope excludes tokenized_equity, preserves genuine RUNE, filters by venue & marketType
            cr_all = await m.screener._resolve_scope({"kind": "market", "market": "crypto"}, None)
            cr_ids = {r["instrumentId"] for r in cr_all}
            assert {id_bn_spot, id_bn_swap, id_okx_spot} <= cr_ids
            assert id_tok_eq not in cr_ids

            cr_swap = await m.screener._resolve_scope({"kind": "market", "market": "crypto", "marketType": "perp"}, None)
            assert [r["instrumentId"] for r in cr_swap] == [id_bn_swap]

            cr_bn = await m.screener._resolve_scope({"kind": "market", "market": "crypto", "venue": "binance"}, None)
            assert {r["instrumentId"] for r in cr_bn} == {id_bn_spot, id_bn_swap}

            # Explicit instruments & symbols scopes
            inst_recs = await m.screener._resolve_scope({"instruments": [{"instrumentId": id_us}, {"instrumentId": id_hk}]}, None)
            assert [r["instrumentId"] for r in inst_recs] == [id_us, id_hk]
            sym_recs = await m.screener._resolve_scope({"symbols": ["NVDA"]}, None)
            assert [r["instrumentId"] for r in sym_recs] == [id_us]

            # Watchlist scope collects members across sections
            wl = m.watchlists.create(
                "ws-scope",
                "Core",
                [
                    {"id": "sec-1", "name": "US", "members": [{"instrument": m.identity.record(id_us)}]},
                    {"id": "sec-2", "name": "HK", "members": [{"instrument": m.identity.record(id_hk)}]},
                ],
            )
            wl_recs = await m.screener._resolve_scope({"kind": "watchlist", "watchlistId": wl["id"]}, "ws-scope")
            assert [r["instrumentId"] for r in wl_recs] == [id_us, id_hk]

            # Single-venue crypto live snapshot fetch covers spot + swap cleanly
            calls: list[tuple[str | None, str | None]] = []

            async def fake_live(scope, pool_name, records, live_quotes, *, force=False):
                calls.append((scope.get("venue"), scope.get("marketType")))
                if scope.get("marketType") == "spot":
                    return [], {id_bn_spot: {"price": 95000.0, "changePct": 3.0}}
                return [], {id_bn_swap: {"price": 95050.0, "changePct": 3.2}}

            m.board.screener_live_snapshot = fake_live  # type: ignore[method-assign]
            res = await m.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "crypto", "venue": "binance"},
                "formula": "pct > 0",
                "fill": "none",
            })
            assert set(calls) == {("binance", "spot"), ("binance", "swap")}
            assert res["total"] == 2
        finally:
            await m.close()

    asyncio.run(scenario())


# ── 3. Multi-layer Snapshot Merge, Bars, Financials & Critical Invariants ────


def test_snapshot_merge_bars_financials_live_quotes_and_invariants(tmp_path: Path):
    assert _record_asset_class({"venueId": "US", "symbol": "ACME.W", "name": "Acme"}) == "warrant"
    assert _record_asset_class({"venueId": "US", "symbol": "XYZ", "name": "XYZ Warrant"}) == "warrant"
    assert _record_asset_class({"venueId": "US", "symbol": "AAPL", "name": "Apple", "assetClass": "equity"}) == "equity"

    async def scenario():
        m = Market(None, tmp_path / "m_snap", sources=[])
        try:
            id_us = m.identity.upsert_listings(
                "US", [{"code": "AAPL", "name": "Apple Inc", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}], source="test",
            )[0]
            id_cn1 = m.identity.upsert_listings(
                "CN", [{"code": "600519.SH", "name": "贵州茅台", "assetClass": "equity", "currency": "CNY"}], source="test",
            )[0]
            id_cn_st = m.identity.upsert_listings(
                "CN", [{"code": "600001.SH", "name": "*ST测试", "assetClass": "equity", "currency": "CNY"}], source="test",
            )[0]
            id_cn_east = m.identity.upsert_listings(
                "CN", [{"code": "300059.SZ", "name": "EASTMONEY", "assetClass": "equity", "currency": "CNY"}], source="test",
            )[0]
            id_bn_perp = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC Perp", "base": "BTC", "quote": "USDT",
                    "marketType": "swap", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                    "contractOrientation": "linear", "contractSize": 0.01,
                }],
            )[0]
            id_okx_perp = m.identity.upsert_contracts(
                "okx",
                [{
                    "venueId": "okx", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT",
                    "venueSymbol": "BTC-USDT-SWAP", "name": "OKX BTC Perp", "base": "BTC", "quote": "USDT",
                    "marketType": "swap", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                    "contractOrientation": "inverse", "contractSize": 100.0,
                }],
            )[0]

            # Seed daily bars for CN stocks (including halted volume=0 on id_cn_east)
            start_day = (datetime.now(UTC) - timedelta(days=10)).date().isoformat()
            m.store.write(SeriesKey(id_cn1, "ohlcv", "last", "regular", "1d"), _make_daily(start_day, [100.0, 110.0], volume=2000.0), source="test")
            m.store.write(SeriesKey(id_cn_st, "ohlcv", "last", "regular", "1d"), _make_daily(start_day, [10.0, 10.5], volume=500.0), source="test")
            m.store.write(SeriesKey(id_cn_east, "ohlcv", "last", "regular", "1d"), _make_daily(start_day, [20.0, 20.0], volume=0.0), source="test")

            # Seed intraday 1h bars for AAPL
            m.store.write(
                SeriesKey(id_us, "ohlcv", "last", "regular", "1h"),
                _make_hourly(datetime.now(UTC) - timedelta(hours=8), [190.0, 192.0, 195.0, 198.0]),
                source="test",
            )
            m.merged.ensure_synced()

            # 1) Equity spot matches bare live_quotes, crypto stays exchange-isolated + linear/inverse OI
            recs = [m.identity.record(id_us), m.identity.record(id_bn_perp), m.identity.record(id_okx_perp)]
            assert recs[0].get("marketType") == "spot"
            empty_cols = {c: np.empty((3, 0), dtype=np.float64) for c in ("open", "high", "low", "close", "volume", "turnover")}
            live_q = {
                "AAPL": {"price": 230.0, "changePct": 2.1, "marketCap": 3.5e12, "pe": 28.0},
                "BTC/USDT:USDT": {"price": 1.0, "marketCap": 1.0},  # bare crypto MUST be ignored
                "binance:BTC/USDT:USDT": {"price": 90000.0, "openInterest": 500.0, "funding8h": 0.01, "marketCap": 1.8e12},
                "okx:BTC/USDT:USDT": {"price": 90010.0, "openInterest": 200.0},
            }
            snap, text = m.screener._build_snapshots(
                recs,
                [r["symbol"] for r in recs],
                [r["name"] for r in recs],
                [r["venueId"] for r in recs],
                ["Tech", "", ""],
                empty_cols,
                np.zeros(3, dtype=np.int32),
                None,
                live_q,
            )
            assert snap["last"][0] == pytest.approx(230.0)
            assert snap["market_cap"][0] == pytest.approx(3.5e12)
            assert snap["last"][1] == pytest.approx(90000.0)
            assert snap["oi"][1] == pytest.approx(500.0 * 0.01 * 90000.0)
            assert snap["funding_annual"][1] == pytest.approx(0.01 * 3.0 * 365.0)
            assert snap["oi"][2] == pytest.approx(200.0 * 100.0)  # inverse: raw_oi * contractSize
            assert text["industry"].tolist() == ["Tech", "", ""]

            # 2) CN pool + margin overlay (including index 0) + ST detection + halted zero-volume detection
            m.screener.set_pool_snapshot("limit_up", [{"instrumentId": id_cn1, "boards": 3, "sealed": 1.2e8, "industry": "白酒"}])
            m.screener.set_margin_snapshot([{"instrumentId": id_cn1, "financingNetBuy": 5.5e7, "financingBalance": 2.0e9}])
            ctx_cn = m.screener._load_columnar_data(
                [m.identity.record(id_cn1), m.identity.record(id_cn_st), m.identity.record(id_cn_east)],
                lookback_bars=5,
                as_of_ns=now_ns(),
                needs_history=True,
                needs_orderflow=False,
                needs_poc=False,
                financial_metrics={"market_cap", "pe"},
                pool_name="limit_up",
                live_quotes={id_cn1: {"price": 110.0, "marketCap": 2.2e12, "pe": 25.0}},
            )
            assert bool(ctx_cn.snapshots["is_limit_up"][0]) is True
            assert ctx_cn.snapshots["boards"][0] == pytest.approx(3.0)
            assert ctx_cn.snapshots["financing_net_buy"][0] == pytest.approx(5.5e7)
            assert bool(ctx_cn.snapshots["st"][1]) is True
            assert bool(ctx_cn.snapshots["st"][2]) is False
            assert bool(ctx_cn.snapshots["halted"][2]) is True
            assert ctx_cn.industries[0] == "白酒"

            # 3) metric_1d: all-NaN ctx.financials MUST NOT shadow live ctx.snapshots!
            assert np.all(np.isnan(ctx_cn.financials["market_cap"]))
            mc_merged = ctx_cn.metric_1d("market_cap")
            assert mc_merged is not None
            assert mc_merged[0] == pytest.approx(2.2e12)

            # Historical mode prioritizes finite financials over live snapshot, falls back when fin is NaN
            ctx_hist = _EvalContext(
                instrument_ids=["a", "b"],
                symbols=["A", "B"],
                names=["A", "B"],
                venues=["US", "US"],
                industries=["", ""],
                raw_cols={"close": np.asarray([[10.0], [20.0]])},
                adj_cols={"close": np.asarray([[10.0], [20.0]])},
                lengths=np.asarray([1, 1], dtype=np.int32),
                financials={"pe": np.asarray([12.0, np.nan])},
                snapshots={"pe": np.asarray([30.0, 40.0])},
                text_cols={},
                is_historical=True,
            )
            pe_hist = ctx_hist.metric_1d("pe")
            assert pe_hist is not None and pe_hist.tolist() == [12.0, 40.0]

            # 4) Intraday 1h screening reads from SeriesStore cleanly
            res_1h = await m.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "timeframe": "1h",
                "formula": "close > sma(close, 3)",
                "fill": "none",
            })
            assert res_1h["total"] == 1
            assert res_1h["rows"][0][0] == "AAPL"
        finally:
            await m.close()

    asyncio.run(scenario())


# ── 4. Formula AST Eval, Indicators, NaN != 0 & Null/None Guards ─────────────


def test_formula_ast_eval_indicators_nan_and_null_guards():
    # Build synthetic 2D raw vs adjusted series (inst 0 split 2:1 -> raw=50, adj=50; prior raw=100, adj=50)
    raw_close = np.asarray([
        [100.0, 100.0, 100.0, 100.0, 50.0],
        [10.0, 12.0, 14.0, 16.0, 18.0],
        [np.nan, np.nan, np.nan, np.nan, np.nan],
    ], dtype=np.float64)
    adj_close = np.asarray([
        [50.0, 50.0, 50.0, 50.0, 50.0],
        [10.0, 12.0, 14.0, 16.0, 18.0],
        [np.nan, np.nan, np.nan, np.nan, np.nan],
    ], dtype=np.float64)
    raw_high = raw_close * 1.05
    adj_high = adj_close * 1.05
    raw_low = raw_close * 0.95
    adj_low = adj_close * 0.95
    vol = np.asarray([
        [100.0, 100.0, 100.0, 100.0, 200.0],
        [50.0, 60.0, 70.0, 80.0, 90.0],
        [np.nan, np.nan, np.nan, np.nan, np.nan],
    ], dtype=np.float64)
    ctx = _EvalContext(
        instrument_ids=["i1", "i2", "i3"],
        symbols=["SPLIT", "TREND", "EMPTY"],
        names=["Split Co", "Trend Co", "Empty Co"],
        venues=["US", "US", "US"],
        industries=["Tech", "Energy", ""],
        raw_cols={"open": raw_close, "high": raw_high, "low": raw_low, "close": raw_close, "volume": vol, "turnover": raw_close * vol},
        adj_cols={"open": adj_close, "high": adj_high, "low": adj_low, "close": adj_close, "volume": vol, "turnover": adj_close * vol},
        lengths=np.asarray([5, 5, 0], dtype=np.int32),
        financials={"roe": np.asarray([15.0, np.nan, np.nan])},
        snapshots={"pct": np.asarray([0.0, 12.5, np.nan]), "halted": np.asarray([False, False, True])},
        text_cols={"industry": np.asarray(["Tech", "Energy", ""], dtype=object), "assetClass": np.asarray(["equity", "warrant", "equity"], dtype=object)},
    )

    def eval_f(expr: str):
        tree, _ = analyze_formula(expr)
        return _eval_formula_ast(tree, ctx)

    # NaN != 0 MUST be False, while string != works
    assert eval_f("pct != 0").tolist() == [False, True, False]
    assert eval_f("assetClass != 'warrant'").tolist() == [True, False, True]
    assert eval_f("industry in ('Tech', 'Finance')").tolist() == [True, False, False]
    assert eval_f("industry not in ('Energy', '')").tolist() == [True, False, False]
    assert _to_bool_mask(np.asarray([np.nan, np.inf, -np.inf, 0.0, -1.5, 2.0])).tolist() == [False, False, False, False, True, True]

    # Raw price level vs adjusted indicator semantics
    assert eval_f("close == 50").tolist() == [True, False, False]
    assert eval_f("sma(close, 5)")[0] == pytest.approx(50.0)  # adjusted, NOT raw mean 90.0
    assert eval_f("raw_close")[0] == pytest.approx(50.0)
    assert eval_f("adj_close")[0] == pytest.approx(50.0)

    # Chained comparisons, boolean ops, arithmetic, indicators, math functions, between()
    assert eval_f("10 < close < 25").tolist() == [False, True, False]
    assert eval_f("close.between(15, 55) and not halted").tolist() == [True, True, False]
    assert eval_f("ema(close, 3)")[1] > 14.0
    assert eval_f("rma(close, 3)")[1] > 13.0
    assert eval_f("rsi(close, 3)")[1] == pytest.approx(100.0)
    assert np.isfinite(eval_f("macd(close, 2, 3, 2)")[1])
    assert np.isfinite(eval_f("atr(3)")[1])
    assert eval_f("bb_upper(close, 3, 2.0)")[1] > eval_f("bb_mid(close, 3, 2.0)")[1] > eval_f("bb_lower(close, 3, 2.0)")[1]
    assert eval_f("stdev(close, 3)")[0] == pytest.approx(0.0)
    assert eval_f("change(close, 1)")[0] == pytest.approx(0.0)
    assert eval_f("diff(close, 1)")[1] == pytest.approx(2.0)
    assert eval_f("highest(high, 3)")[1] == pytest.approx(18.0 * 1.05)
    assert eval_f("lowest(low, 3)")[1] == pytest.approx(14.0 * 0.95)
    assert eval_f("sum(volume, 3)")[1] == pytest.approx(240.0)
    assert eval_f("ref(close, 1)")[1] == pytest.approx(16.0)
    assert eval_f("rank(close)")[0] == pytest.approx(1.0)
    assert eval_f("abs(-close)")[1] == pytest.approx(18.0)
    assert eval_f("sqrt(close)")[1] == pytest.approx(np.sqrt(18.0))
    assert eval_f("log(close)")[1] == pytest.approx(np.log(18.0))
    assert eval_f("min(close, 20)").tolist()[:2] == [20.0, 18.0]
    assert eval_f("max(close, 20)").tolist()[:2] == [50.0, 20.0]

    # Static analyzer requirements
    _, req_ind = analyze_formula("close > sma(close, 200) and roe > 10 and poc > 0")
    assert isinstance(req_ind, _FormulaRequirements)
    assert req_ind.needs_history is True
    assert req_ind.lookback_bars >= 205
    assert req_ind.needs_orderflow is True
    assert req_ind.needs_poc is True
    assert "roe" in req_ind.financial_metrics

    # Conditions translation & missing rhs/lo/hi ContractError('invalid_input') guards
    assert conditions_to_formula([{"field": "close", "op": ">", "rhs": 10}, {"field": "pct", "op": "between", "lo": 1, "hi": 5}]) == "((close) > (10)) and ((pct).between(1, 5))"
    for bad_cond in (
        {"field": "close", "op": ">"},
        {"field": "close", "op": ">=", "rhs": None},
        {"field": "close", "op": "<"},
        {"field": "close", "op": "<=", "rhs": None},
        {"field": "close", "op": "between", "lo": 10},
        {"field": "close", "op": "between", "hi": 20},
        {"field": "close", "op": "unsupported_op", "rhs": 1},
    ):
        with pytest.raises(ContractError) as exc:
            condition_to_formula(bad_cond)
        assert exc.value.code == "invalid_input"

    # Ordered comparisons against None raise ContractError('invalid_input') (not TypeError)
    for bad_expr in ("close > None", "close >= None", "close < None", "close <= None", "None < close"):
        with pytest.raises(ContractError) as exc:
            eval_f(bad_expr)
        assert exc.value.code == "invalid_input"

    # Invalid syntax / unknown field / unknown func / unsupported method
    for bad_expr in ("", "close >", "lambda x: x", "close.evil()", "unknown_xyz > 1", "evil_fn(close)"):
        with pytest.raises(ContractError) as exc:
            eval_f(bad_expr)
        assert exc.value.code == "invalid_input"


# ── 5. Filtering, Sorting, Grouping, Pagination & Parquet Export ─────────────


def test_filtering_sorting_grouping_pagination_and_file_export(tmp_path: Path):
    async def scenario():
        m = Market(None, tmp_path / "m_out", sources=[])
        try:
            ids = m.identity.upsert_listings(
                "US",
                [
                    {"code": "BBB", "name": "Beta", "assetClass": "equity", "currency": "USD"},
                    {"code": "AAA", "name": "Alpha", "assetClass": "equity", "currency": "USD"},
                    {"code": "CCC", "name": "Gamma", "assetClass": "equity", "currency": "USD"},
                    {"code": "DDD", "name": "Delta", "assetClass": "equity", "currency": "USD"},
                ],
                source="test",
            )
            live_q: dict[str, dict[str, Any]] = {
                ids[0]: {"price": 20.0, "changePct": 5.0, "pe": 15.0, "volume": 1000.0},
                ids[1]: {"price": 10.0, "changePct": 1.0, "pe": 10.0, "volume": 2000.0},
                ids[2]: {"price": 30.0, "changePct": 3.0, "volume": 3000.0},  # pe is NaN -> MUST sort LAST
                ids[3]: {"price": 40.0, "changePct": -2.0, "pe": 8.0, "volume": 4000.0},
            }

            # Conditions mode + progressive conditionCounts + numeric sort (NaN last) + computed extra column + groupBy
            res = await m.screener.run({
                "mode": "conditions",
                "scope": {"kind": "market", "market": "US"},
                "conditions": [
                    {"field": "close", "op": ">=", "rhs": 10},
                    {"field": "pct", "op": ">", "rhs": 0},
                ],
                "columns": ["pe", "close * 2"],
                "sortBy": "pe",
                "sortDir": "asc",
                "groupBy": "venueId",
                "liveQuotes": live_q,
                "fill": "none",
            })
            assert res["total"] == 3
            assert res["conditionCounts"] == [4, 3]
            assert res["groupBy"] == "venueId"
            cols = [c["name"] for c in res["columns"]]
            assert "close * 2" in cols
            assert [r[0] for r in res["rows"]] == ["AAA", "BBB", "CCC"]  # pe=10, pe=15, pe=None (LAST)
            c2_idx = cols.index("close * 2")
            assert [r[c2_idx] for r in res["rows"]] == [20.0, 40.0, 60.0]

            # Numeric sort DESC still places NaN LAST
            res_desc = await m.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "pct > 0",
                "columns": ["pe"],
                "sortBy": "pe",
                "sortDir": "desc",
                "liveQuotes": live_q,
                "fill": "none",
            })
            assert [r[0] for r in res_desc["rows"]] == ["BBB", "AAA", "CCC"]

            # String sort asc & desc + cursor pagination
            page1 = await m.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 0",
                "sortBy": "symbol",
                "sortDir": "asc",
                "limit": 2,
                "liveQuotes": live_q,
                "fill": "none",
            })
            assert [r[0] for r in page1["rows"]] == ["AAA", "BBB"]
            assert page1["nextCursor"] == "2"

            page2 = await m.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 0",
                "sortBy": "symbol",
                "sortDir": "asc",
                "limit": 2,
                "cursor": page1["nextCursor"],
                "liveQuotes": live_q,
                "fill": "none",
            })
            assert [r[0] for r in page2["rows"]] == ["CCC", "DDD"]
            assert page2["nextCursor"] is None

            # Parquet file export
            exported = await m.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "pct > 0",
                "sortBy": "symbol",
                "sortDir": "asc",
                "format": "file",
                "liveQuotes": live_q,
                "fill": "none",
            })
            assert exported["total"] == 3
            pq_path = Path(exported["file"]["path"])
            assert pq_path.is_file()
            tbl = pq.read_table(pq_path)
            assert tbl["symbol"].to_pylist() == ["AAA", "BBB", "CCC"]
        finally:
            await m.close()

    asyncio.run(scenario())


# ── 6. ScreenerWorkerPool Isolation, Timeout, Error Formatting & Cleanup ─────


def test_worker_pool_isolation_timeout_error_formatting_and_cleanup(tmp_path: Path):
    async def scenario():
        m = Market(None, tmp_path / "m_worker", sources=[])
        try:
            ids = m.identity.upsert_listings(
                "US",
                [
                    {"code": "FAST", "name": "Fast", "assetClass": "equity", "currency": "USD"},
                    {"code": "SLOW", "name": "Slow", "assetClass": "equity", "currency": "USD"},
                ],
                source="test",
            )
            start_day = (datetime.now(UTC) - timedelta(days=10)).date().isoformat()
            m.store.write(SeriesKey(ids[0], "ohlcv", "last", "regular", "1d"), _make_daily(start_day, [100.0, 120.0]), source="test")
            m.store.write(SeriesKey(ids[1], "ohlcv", "last", "regular", "1d"), _make_daily(start_day, [50.0, 45.0]), source="test")
            m.merged.ensure_synced()

            # 1) Script returning custom columns & explicit ordering
            ok_script = (
                'SCREEN = {"lookback_days": 5, "fields": ["close"], "adjusted": False}\n'
                "def screen(m):\n"
                "    by_sym = {s.symbol: s for s in m.instruments if len(s.close) and s.close[-1] > 40}\n"
                "    out = []\n"
                "    for sym in ('SLOW', 'FAST'):\n"
                "        s = by_sym[sym]\n"
                "        out.append({'instrumentId': s.instrumentId, 'columns': {'edge': round(float(s.close[-1] - s.close[0]), 2)}})\n"
                "    return out\n"
            )
            res = await m.screener.run({
                "mode": "script",
                "scope": {"kind": "market", "market": "US"},
                "script": ok_script,
                "fill": "none",
            })
            cols = [c["name"] for c in res["columns"]]
            assert [r[0] for r in res["rows"]] == ["SLOW", "FAST"]
            assert res["rows"][0][cols.index("edge")] == pytest.approx(-5.0)
            assert res["rows"][1][cols.index("edge")] == pytest.approx(20.0)

            # 2) Error formatting includes SCRIPT_SIGNATURE_HINT when missing screen()
            bad_script = 'SCREEN = {"lookback_days": 5, "fields": ["close"]}\nx = 1\n'
            with pytest.raises(ContractError) as exc_sig:
                await m.screener.run({
                    "mode": "script",
                    "scope": {"kind": "market", "market": "US"},
                    "script": bad_script,
                    "fill": "none",
                })
            assert exc_sig.value.code == "invalid_input"
            assert "Expected: SCREEN" in exc_sig.value.message

            # 3) Timeout kills worker cleanly and next run recovers automatically
            timeout_script = (
                'import time\n'
                'SCREEN = {"lookback_days": 5, "fields": ["close"]}\n'
                "def screen(m):\n"
                "    time.sleep(5.0)\n"
                "    return []\n"
            )
            with pytest.raises(MarketError) as exc_to:
                await m.screener.run({
                    "mode": "script",
                    "scope": {"kind": "market", "market": "US"},
                    "script": timeout_script,
                    "timeoutSeconds": 0.4,
                    "fill": "none",
                })
            assert exc_to.value.code == "timeout"

            # Worker recovers and bundle dirs are cleaned up
            res_after = await m.screener.run({
                "mode": "script",
                "scope": {"kind": "market", "market": "US"},
                "script": ok_script,
                "fill": "none",
            })
            assert res_after["total"] == 2
            leftover = list(m.screener.tmp_root.glob("run-*")) if m.screener.tmp_root.exists() else []
            assert leftover == []
        finally:
            await m.close()

    asyncio.run(scenario())


# ── 7. Refactored Pipeline Compatibility & Structure Lock ────────────────────


def test_screener_parts_exports_and_facade_signatures(tmp_path: Path):
    from modules.market.backend.screener import PRESETS
    from modules.market.backend.screener_formula import PRESETS as FORMULA_PRESETS
    from modules.market.backend.screener_parts import (
        ast_eval,
        bar_loader,
        output,
        presets,
        scope,
        snapshots,
        worker_pool,
    )

    assert PRESETS is OFFICIAL_PRESETS
    assert FORMULA_PRESETS is OFFICIAL_PRESETS
    assert presets.PRESETS is OFFICIAL_PRESETS
    assert presets.PRESETS_BY_ID is PRESETS_BY_ID
    assert callable(ast_eval.eval_formula_ast)
    assert callable(bar_loader.load_bars_duckdb)
    assert callable(snapshots.build_snapshots)
    assert callable(scope.resolve_scope)
    assert callable(output.sort_and_materialize)
    assert worker_pool.ScreenerWorkerPool is ScreenerWorkerPool

    async def scenario():
        m = Market(None, tmp_path / "m_facade", sources=[])
        try:
            for attr in (
                "close", "set_pool_snapshot", "set_margin_snapshot", "presets", "run",
                "_resolve_scope", "_check_missing_history", "_board_snapshot_error",
                "_load_columnar_data", "_select_daily_files", "_file_sig",
                "_load_intraday_bars", "_load_bars_duckdb", "_apply_factors",
                "_stitch_live_quotes", "_load_financials_duckdb", "_build_snapshots",
                "_run_script_worker", "_export_file_result",
            ):
                assert callable(getattr(m.screener, attr)), f"Missing callable Screener.{attr}"
        finally:
            await m.close()

    asyncio.run(scenario())


def test_review2_screener_bar_cache_isolation_and_between_null_guard(tmp_path: Path):
    """Covers Review #2 pre-existing Screener catches:
    1. load_bars_duckdb returns shallow-copied dicts so callers mutating raw_cols/adj_cols cannot corrupt _bar_cache.
    2. field.between(None, hi) / between(lo, None) raises ContractError('invalid_input'), not TypeError."""
    from talyx_sdk import ContractError

    from modules.market.backend.screener_parts.bar_loader import (
        _DEFAULT_PROJ_COLS,
        load_bars_duckdb,
    )

    # 1. between(None, 20) -> ContractError('invalid_input')
    tree, _ = analyze_formula("close.between(None, 20)")
    ctx = _EvalContext(
        instrument_ids=["i1"],
        symbols=["AAPL"],
        names=["Apple"],
        venues=["US"],
        industries=["Tech"],
        raw_cols={"close": np.asarray([[10.0]])},
        adj_cols={"close": np.asarray([[10.0]])},
        lengths=np.asarray([1], dtype=np.int32),
        financials={},
        snapshots={},
        text_cols={},
    )
    with pytest.raises(ContractError) as exc:
        _eval_formula_ast(tree, ctx)
    assert exc.value.code == "invalid_input"

    # 2. _bar_cache dict isolation
    async def scenario():
        m = Market(None, tmp_path / "m_bar_iso", sources=[])
        try:
            cached_raw = {"close": np.asarray([[100.0]])}
            cached_adj = {"close": np.asarray([[100.0]])}
            key = ((("i1",), m.identity.revision), m.screener._file_sig([]), 5, 1_000_000, False, False, _DEFAULT_PROJ_COLS)
            m.screener._bar_cache[key] = (
                cached_raw,
                cached_adj,
                np.asarray([1], dtype=np.int32),
                np.asarray([100], dtype=np.int64),
                np.asarray([200], dtype=np.int64),
            )
            r1, a1, *_ = load_bars_duckdb(m.screener, [], ["i1"], {"i1": 0}, ["none"], 5, 1_000_000, False)
            r1["close"] = np.asarray([[999.0]])
            r1["poc"] = np.asarray([[888.0]])
            a1["close"] = np.asarray([[999.0]])
            r2, a2, *_ = load_bars_duckdb(m.screener, [], ["i1"], {"i1": 0}, ["none"], 5, 1_000_000, False)
            assert r2["close"][0, 0] == pytest.approx(100.0)
            assert "poc" not in r2
            assert a2["close"][0, 0] == pytest.approx(100.0)
        finally:
            await m.close()

    asyncio.run(scenario())
