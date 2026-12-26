"""Market screener DuckDB/cache/stitching/presets, wire validation, and MergedStore invalidation tests."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow.parquet as pq
import pytest
from talyx_sdk.errors import ContractError
from talyx_sdk.process import Codec

from modules.market.backend import public_results as outputs
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.screener_worker import MarketView, _normalize_result
from modules.market.backend.screens import parse_script_header
from modules.market.backend.store import SeriesKey


def _run(coro):
    return asyncio.run(coro)


def _make_daily(start_day: str, closes: list[float], *, vol: float = 10_000.0) -> dict[str, np.ndarray]:
    base = int(datetime.fromisoformat(start_day).replace(tzinfo=UTC).timestamp()) * NS
    n = len(closes)
    t_arr = np.asarray([base + i * DAY_NS for i in range(n)], dtype=np.int64)
    c_arr = np.asarray(closes, dtype=np.float64)
    v_arr = np.full(n, vol, dtype=np.float64)
    return {
        "time": t_arr,
        "close_time": t_arr + DAY_NS,
        "open": c_arr * 0.99,
        "high": c_arr * 1.02,
        "low": c_arr * 0.98,
        "close": c_arr,
        "volume": v_arr,
        "turnover": c_arr * v_arr,
    }


def _daily_bars(start_day: str, closes: list[float], *, volumes: list[float] | None = None,
                step_ns: int = DAY_NS) -> dict[str, np.ndarray]:
    base = int(datetime.fromisoformat(start_day).replace(tzinfo=UTC).timestamp()) * NS
    n = len(closes)
    t_arr = np.asarray([base + i * step_ns for i in range(n)], dtype=np.int64)
    c_arr = np.asarray(closes, dtype=np.float64)
    v_arr = np.asarray(volumes if volumes is not None else [10_000.0] * n, dtype=np.float64)
    return {
        "time": t_arr,
        "close_time": t_arr + step_ns,
        "open": c_arr * 0.99,
        "high": c_arr * 1.02,
        "low": c_arr * 0.98,
        "close": c_arr,
        "volume": v_arr,
        "turnover": c_arr * v_arr,
    }


def _recent_start_day(count: int) -> str:
    return (datetime.now(UTC) - timedelta(days=max(count, 1) + 3)).date().isoformat()


def _seed_equity(market: Market, market_code: str, code: str, name: str, *, industry: str | None = None,
                 closes: list[float] | None = None, volumes: list[float] | None = None,
                 start_day: str | None = None) -> str:
    row: dict[str, Any] = {
        "code": code,
        "name": name,
        "assetClass": "equity",
        "currency": "CNY" if market_code == "CN" else "HKD" if market_code == "HK" else "USD",
    }
    if industry:
        row["industry"] = industry
    iid = market.identity.upsert_listings(market_code, [row], source="test")[0]
    if closes is not None:
        key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
        day0 = start_day or _recent_start_day(len(closes))
        market.store.write(key, _daily_bars(day0, closes, volumes=volumes), source="test")
    return iid


def test_screener_no_swallowed_errors_stitch_shape_duckdb_cache_and_presets(tmp_path: Path):
    async def scenario():
        # 7a. Path containing single quotes works in DuckDB bars & financials queries + memory_limit set
        quoted_root = tmp_path / "O'Brien's Market"
        market = Market(None, quoted_root, sources=[])
        try:
            mem = market.screener._duck.execute("SELECT current_setting('memory_limit')").fetchone()[0]
            assert mem is not None and str(mem).strip() != ""

            iid_a = market.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple Inc.", "assetClass": "equity", "currency": "USD"}], source="test")[0]
            iid_b = market.identity.upsert_listings("US", [{"code": "MSFT", "name": "Microsoft", "assetClass": "equity", "currency": "USD"}], source="test")[0]
            start_day = (datetime.now(UTC) - timedelta(days=15)).date().isoformat()
            market.store.write(SeriesKey(iid_a, "ohlcv", "last", "regular", "1d"), _make_daily(start_day, [180.0, 185.0, 190.0]), source="test")
            market.store.write(SeriesKey(iid_b, "ohlcv", "last", "regular", "1d"), _make_daily(start_day, [400.0, 405.0, 410.0]), source="test")
            k_ns = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * NS
            k_ns = now_ns() - 10 * DAY_NS
            market.research.write_financials(iid_a, {
                "source": "sec", "pointInTime": True, "filingDateMode": "strict", "fetchedAt": now_ns(), "revision": 1,
                "rows": [{"metric": "roe_ttm", "periodEnd": str(k_ns), "periodKind": "TTM", "value": 0.25, "knownAt": str(k_ns), "currency": "USD", "scope": "standard"}],
            }, source="sec")
            market.research.write_financials(iid_b, {
                "source": "sec", "pointInTime": True, "filingDateMode": "strict", "fetchedAt": now_ns(), "revision": 1,
                "rows": [{"metric": "roe_ttm", "periodEnd": str(k_ns), "periodKind": "TTM", "value": 0.10, "knownAt": str(k_ns), "currency": "USD", "scope": "standard"}],
            }, source="sec")
            market.merged.ensure_synced()

            # Consecutive default-asOf queries MUST hit _bar_cache and _fin_cache!
            duck_calls = {"count": 0}
            orig_load_bars = market.screener._load_bars_duckdb
            orig_load_fin = market.screener._load_financials_duckdb
            bar_cache_size_before = len(market.screener._bar_cache)

            def _counting_bars(*args, **kwargs):
                before = len(market.screener._bar_cache)
                res = orig_load_bars(*args, **kwargs)
                if len(market.screener._bar_cache) > before:
                    duck_calls["count"] += 1
                return res

            fin_cache_misses = {"count": 0}

            def _counting_fin(*args, **kwargs):
                before = len(market.screener._fin_cache)
                res = orig_load_fin(*args, **kwargs)
                if len(market.screener._fin_cache) > before:
                    fin_cache_misses["count"] += 1
                return res

            market.screener._load_bars_duckdb = _counting_bars  # type: ignore[method-assign]
            market.screener._load_financials_duckdb = _counting_fin  # type: ignore[method-assign]

            req_cache = {
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > sma(close, 2) and roe_ttm > 0.20",
                "columns": ["roe_ttm"],
            }
            r1 = await market.screener.run(req_cache)
            r2 = await market.screener.run(req_cache)
            assert r1["total"] == 1 and r2["total"] == 1
            assert len(market.screener._bar_cache) == bar_cache_size_before + 1
            assert duck_calls["count"] == 1
            assert fin_cache_misses["count"] == 1

            # 7b. _stitch_live_quotes aligns unloaded (n, 0) columns with close's (n, max_len + 1) shape
            recs = [market.identity.record(iid_a), market.identity.record(iid_b)]
            raw_cols = {
                "open": np.full((2, 0), np.nan, dtype=np.float64),
                "high": np.full((2, 0), np.nan, dtype=np.float64),
                "low": np.full((2, 0), np.nan, dtype=np.float64),
                "close": np.asarray([[180.0, 185.0, 190.0], [400.0, 405.0, 410.0]], dtype=np.float64),
                "volume": np.asarray([[100.0, 100.0, 100.0], [200.0, 200.0, 200.0]], dtype=np.float64),
                "turnover": np.asarray([[18000.0, 18500.0, 19000.0], [80000.0, 81000.0, 82000.0]], dtype=np.float64),
                "buyVolume": np.full((2, 0), np.nan, dtype=np.float64),
                "sellVolume": np.full((2, 0), np.nan, dtype=np.float64),
                "delta": np.full((2, 0), np.nan, dtype=np.float64),
            }
            adj_cols = {k: v.copy() for k, v in raw_cols.items()}
            t_old = now_ns() - 2 * DAY_NS
            stitched_raw, stitched_adj, stitched_lens = market.screener._stitch_live_quotes(
                recs,
                raw_cols,
                adj_cols,
                np.asarray([3, 3], dtype=np.int32),
                np.asarray([t_old, t_old], dtype=np.int64),
                {iid_a: {"price": 195.0, "open": 191.0, "high": 196.0, "low": 190.5, "volume": 500.0, "turnover": 97500.0, "asOf": str(now_ns())}},
            )
            for target in (stitched_raw, stitched_adj):
                for col_name, mat in target.items():
                    assert mat.shape == (2, 4), f"{col_name} shape mismatch: {mat.shape}"
            assert stitched_raw["open"][0, -1] == pytest.approx(191.0)
            assert np.all(np.isnan(stitched_raw["open"][0, :-1]))
            assert stitched_raw["close"][0, -1] == pytest.approx(195.0)
            assert stitched_raw["close"][1, -1] == pytest.approx(410.0)
            assert np.isnan(stitched_raw["close"][1, 0])
            assert stitched_lens.tolist() == [4, 3]

            # 7c. DuckDB error is caught and wrapped into MarketError
            market.screener._bar_cache.clear()
            corrupt_parquet = market.merged.daily_dir / "2026.parquet"
            corrupt_parquet.write_bytes(b"not a parquet file")
            with pytest.raises(MarketError) as duck_err:
                market.screener._load_bars_duckdb(
                    [str(corrupt_parquet)], [iid_a], {iid_a: 0}, ["raw"], 5, now_ns(), False
                )
            assert duck_err.value.code == "source_unavailable"
            assert not isinstance(duck_err.value, duckdb.Error)
        finally:
            await market.close()

        # 7d. Live snapshot fetch failure raises MarketError("source_unavailable") instead of silently returning 0 rows
        market_err = Market(None, tmp_path / "m_err", sources=[])
        try:
            async def _boom(*_args, **_kwargs):
                raise MarketError("source_unavailable", "Upstream Nasdaq API 503", source_id="yfinance")

            market_err.board.screener_live_snapshot = _boom  # type: ignore[method-assign]
            with pytest.raises(MarketError) as raised:
                await market_err.screener.run({"mode": "formula", "presetId": "preset:us_gainers"})
            assert raised.value.code == "source_unavailable"
            assert "Upstream Nasdaq API 503" in raised.value.message

            # Also raises when board._errors records an upstream error with 0 local data
            async def _empty(*_args, **_kwargs):
                return [], {}

            market_err.board.screener_live_snapshot = _empty  # type: ignore[method-assign]
            market_err.board._errors["hk_snapshot"] = "Eastmoney HK timeout"
            with pytest.raises(MarketError) as raised2:
                await market_err.screener.run({"mode": "formula", "presetId": "preset:hk_gainers"})
            assert raised2.value.code == "source_unavailable"
            assert "Eastmoney HK timeout" in raised2.value.message
        finally:
            await market_err.close()

        # 7e. US & HK gainers/losers presets filter out penny stocks, low-turnover illiquids, and warrants
        market_p = Market(None, tmp_path / "m_presets", sources=[])
        try:
            us_good = market_p.identity.upsert_listings("US", [{"code": "NVDA", "name": "NVIDIA Corp", "assetClass": "equity", "currency": "USD"}], source="test")[0]
            us_penny = market_p.identity.upsert_listings("US", [{"code": "PENY", "name": "Penny Co", "assetClass": "equity", "currency": "USD"}], source="test")[0]
            us_illiquid = market_p.identity.upsert_listings("US", [{"code": "TINY", "name": "Illiquid Co", "assetClass": "equity", "currency": "USD"}], source="test")[0]
            us_warrant = market_p.identity.upsert_listings("US", [{"code": "ACME.W", "name": "Acme Warrant", "assetClass": "warrant", "currency": "USD"}], source="test")[0]
            us_loser = market_p.identity.upsert_listings("US", [{"code": "DROP", "name": "Drop Corp", "assetClass": "equity", "currency": "USD"}], source="test")[0]

            us_quotes: dict[str, dict[str, Any]] = {
                us_good: {"price": 135.0, "changePct": 8.5, "volume": 20_000_000.0, "turnover": 2_700_000_000.0},
                us_penny: {"price": 0.04, "changePct": 120.0, "volume": 50_000_000.0, "turnover": 2_000_000.0},
                us_illiquid: {"price": 5.0, "changePct": 45.0, "volume": 500.0, "turnover": 2_500.0},
                us_warrant: {"price": 2.5, "changePct": 90.0, "volume": 1_000_000.0, "turnover": 2_500_000.0},
                us_loser: {"price": 25.0, "changePct": -12.0, "volume": 100_000.0, "turnover": 2_500_000.0},
            }
            us_g = await market_p.screener.run({"mode": "formula", "presetId": "preset:us_gainers", "liveQuotes": us_quotes})
            us_l = await market_p.screener.run({"mode": "formula", "presetId": "preset:us_losers", "liveQuotes": us_quotes})
            assert [r[0] for r in us_g["rows"]] == ["NVDA"]
            assert [r[0] for r in us_l["rows"]] == ["DROP"]

            hk_good = market_p.identity.upsert_listings("HK", [{"code": "00700.HK", "name": "Tencent", "assetClass": "equity", "currency": "HKD"}], source="test")[0]
            hk_penny = market_p.identity.upsert_listings("HK", [{"code": "08999.HK", "name": "HK Penny", "assetClass": "equity", "currency": "HKD"}], source="test")[0]
            hk_illiquid = market_p.identity.upsert_listings("HK", [{"code": "01999.HK", "name": "HK Tiny", "assetClass": "equity", "currency": "HKD"}], source="test")[0]
            hk_warrant = market_p.identity.upsert_listings("HK", [{"code": "12345.HK", "name": "HSBC Warrant", "assetClass": "warrant", "currency": "HKD"}], source="test")[0]
            hk_loser = market_p.identity.upsert_listings("HK", [{"code": "09988.HK", "name": "Alibaba", "assetClass": "equity", "currency": "HKD"}], source="test")[0]

            hk_quotes: dict[str, dict[str, Any]] = {
                hk_good: {"price": 420.0, "changePct": 4.2, "volume": 5_000_000.0, "turnover": 2_100_000_000.0},
                hk_penny: {"price": 0.08, "changePct": 80.0, "volume": 30_000_000.0, "turnover": 2_400_000.0},
                hk_illiquid: {"price": 2.0, "changePct": 30.0, "volume": 10_000.0, "turnover": 20_000.0},
                hk_warrant: {"price": 0.9, "changePct": 50.0, "volume": 3_000_000.0, "turnover": 2_700_000.0},
                hk_loser: {"price": 85.0, "changePct": -6.5, "volume": 200_000.0, "turnover": 17_000_000.0},
            }
            hk_g = await market_p.screener.run({"mode": "formula", "presetId": "preset:hk_gainers", "liveQuotes": hk_quotes})
            hk_l = await market_p.screener.run({"mode": "formula", "presetId": "preset:hk_losers", "liveQuotes": hk_quotes})
            assert [r[0] for r in hk_g["rows"]] == ["00700.HK"]
            assert [r[0] for r in hk_l["rows"]] == ["09988.HK"]
        finally:
            await market_p.close()

    _run(scenario())


def test_screen_wire_validation_rows_and_file(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            _seed_equity(market, "US", "AAPL", "Apple", industry="Technology", closes=[180.0, 185.0, 190.0])
            _seed_equity(market, "US", "MSFT", "Microsoft", industry="Technology", closes=[400.0, 410.0, 420.0])

            rows_res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 100",
                "format": "rows",
            })
            validated_rows = outputs.ScreenResult.model_validate(rows_res)
            assert validated_rows.total == 2
            assert all(c.unit is None for c in validated_rows.columns)
            # Strict SDK Codec check (exact wire boundary check used by ModuleProcess)
            codec = Codec(outputs.ScreenResult | outputs.ScreenFileResult)
            assert codec.check(rows_res)

            file_res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 100",
                "format": "file",
            })
            validated_file = outputs.ScreenFileResult.model_validate(file_res)
            assert validated_file.total == 2
            assert all(c.unit is None for c in validated_file.columns)
            assert codec.check(file_res)
        finally:
            await market.close()

    _run(main())


def test_screener_cache_intraday_projection_sortby_stitch_and_validation(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            id_a = _seed_equity(market, "US", "AAA", "Alpha", closes=[10.0, 12.0, 15.0], volumes=[1000.0, 1000.0, 1000.0])
            id_b = _seed_equity(market, "US", "BBB", "Beta", closes=[50.0, 52.0, 55.0], volumes=[1000.0, 1000.0, 1000.0])
            id_c = _seed_equity(market, "US", "CCC", "Gamma", closes=[20.0, 21.0, 22.0], volumes=[1000.0, 1000.0, 0.0])  # halted!
            id_d = _seed_equity(market, "US", "DDD", "Delta", closes=[5.0, 4.0, 3.0], volumes=[1000.0, 1000.0, 1000.0])

            # Write financials for PIT + cache collision + sortBy omitted-from-columns tests
            k_ns = now_ns() - 10 * DAY_NS
            for iid, roe_val in ((id_a, 0.30), (id_b, 0.10), (id_c, 0.20), (id_d, 0.50)):
                market.research.write_financials(iid, {
                    "source": "sec", "pointInTime": True, "filingDateMode": "strict", "fetchedAt": now_ns(), "revision": 1,
                    "rows": [{"metric": "roe_ttm", "periodEnd": str(k_ns), "periodKind": "TTM", "value": roe_val, "knownAt": str(k_ns), "currency": "USD", "scope": "standard"}],
                }, source="sec")

            # #5: Two 3-symbol scopes sharing first (AAA) and last (CCC) must NOT collide in _bar_cache or _fin_cache
            r1 = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a, id_b, id_c]},
                "formula": "close > 40 and roe_ttm < 0.15",
            })
            r2 = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a, id_d, id_c]},
                "formula": "close > 40 and roe_ttm < 0.15",
            })
            assert r1["total"] == 1
            assert r2["total"] == 0

            # #6: Intraday timeframe reads stored 15m bars instead of 1d bars
            key_15m = SeriesKey(id_a, "ohlcv", "last", "regular", "15m")
            market.store.write(key_15m, _daily_bars("2025-01-05", [99.0, 101.0, 105.0], step_ns=15 * 60 * NS), source="test")
            r_15m = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a]},
                "timeframe": "15m", "formula": "close > 100",
            })
            assert r_15m["total"] == 1
            r_1d = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_a]},
                "timeframe": "1d", "formula": "close > 100",
            })
            assert r_1d["total"] == 0

            # #7a: not halted filters out volume == 0 even when formula doesn't mention volume
            r_halt = await market.screener.run({
                "mode": "formula", "scope": {"kind": "market", "market": "US"},
                "formula": "close >= highest(close, 2) and not halted",
            })
            matched_syms = {row[0] for row in r_halt["rows"]}
            assert "CCC" not in matched_syms
            assert "AAA" in matched_syms and "BBB" in matched_syms
            vol_idx = [c["name"] for c in r_halt["columns"]].index("volume")
            to_idx = [c["name"] for c in r_halt["columns"]].index("turnover")
            assert all(row[vol_idx] is not None and row[to_idx] is not None for row in r_halt["rows"])

            # #7b: sortBy="roe_ttm" works even when "roe_ttm" is NOT in columns
            r_sorted = await market.screener.run({
                "mode": "formula", "scope": {"kind": "market", "market": "US"},
                "formula": "close > 0", "sortBy": "roe_ttm", "sortDir": "asc",
            })
            assert [row[0] for row in r_sorted["rows"]] == ["BBB", "CCC", "AAA", "DDD"]

            # #7c: _stitch_live_quotes reads q["asOf"] (ns string)
            future_ts = str(now_ns() + DAY_NS)
            r_stitch = await market.screener.run({
                "mode": "formula", "scope": {"kind": "instruments", "symbols": [id_d]},
                "formula": "close > 50",
                "liveQuotes": {id_d: {"price": 75.0, "asOf": future_ts}},
            })
            assert r_stitch["total"] == 1

            # #7d: screens AnnAssign validation + screenId path traversal sanitization
            with pytest.raises(ContractError):
                parse_script_header("SCREEN: dict = {'lookback_days': 99999}\ndef screen(m): return []\n")
            with pytest.raises(ContractError):
                market.screens.script_file("../escape")

            # #7d: screener_worker _normalize_result bool handling
            bdir = tmp_path / "bundle"
            bdir.mkdir()
            np.save(bdir / "lengths.npy", np.asarray([1, 1], dtype=np.int32))
            (bdir / "meta.json").write_text(json.dumps({
                "instrumentIds": [id_a, id_b], "symbols": ["AAA", "BBB"], "names": ["A", "B"],
                "venues": ["US", "US"], "industries": ["", ""], "cols": 1,
            }))
            mv = MarketView(bdir)
            assert _normalize_result([False, True], mv)[0] == [id_b]
            with pytest.raises(TypeError):
                _normalize_result([True], mv)

            # #7e: SeriesStore.replace & SeriesStore.move invalidate MergedStore
            cur_year = datetime.now(UTC).year
            prev_year = cur_year - 1
            market.merged.ensure_synced()
            key_a = SeriesKey(id_a, "ohlcv", "last", "regular", "1d")
            # Replace id_a with prev_year bars only -> cur_year.parquet must drop id_a
            market.store.replace(key_a, _daily_bars(f"{prev_year}-06-01", [11.0, 12.0]), [], "test")
            market.merged.ensure_synced()
            tbl_cur = pq.read_table(market.merged.daily_dir / f"{cur_year}.parquet")
            assert id_a not in set(tbl_cur["instrumentId"].to_pylist())
            # Move id_b -> id_a -> id_b must disappear from cur_year.parquet and id_a must appear
            key_b = SeriesKey(id_b, "ohlcv", "last", "regular", "1d")
            market.store.move(key_b, key_a)
            market.merged.ensure_synced()
            tbl_cur_after = pq.read_table(market.merged.daily_dir / f"{cur_year}.parquet")
            ids_cur = set(tbl_cur_after["instrumentId"].to_pylist())
            assert id_b not in ids_cur
            assert id_a in ids_cur
        finally:
            await market.close()

    _run(main())
