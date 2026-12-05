"""Unit tests for v0.3.0 core Market backend fixes (benchmarks, precious metals, bars, routing, tencent/terms, watchlists, screener, chaos_market)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pytest

from modules.market.backend import bars, codes
from modules.market.backend import models as m
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.identity import BUILTIN_BENCHMARKS
from modules.market.backend.sources.base import History, Source, coverage, row
from modules.market.backend.sources.tencent import (
    _volume_multiplier,
    parse_tencent_quotes,
    parse_tencent_ticks,
)
from modules.market.backend.store import SeriesKey
from modules.market.backend.terms import cn_limit_pct, cn_price_limits
from vocabulary.instruments import MarketInstrument, ohlcv_series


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


# ── 1. Cold-start built-in benchmarks & Yahoo code translation ───────────────


def test_builtin_benchmarks_cold_start_resolve_idempotent_and_yahoo_codes(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        await market.start(load_catalogs=True)
        try:
            # Every built-in benchmark is seeded and passes strict MarketInstrument & Instrument validation
            for item in BUILTIN_BENCHMARKS:
                iid = market.identity.find_code(item["market"], item["code"])
                assert iid is not None, item
                rec = market.identity.record(iid)
                assert rec is not None
                assert rec["assetClass"] == item["assetClass"]
                assert rec["calendarId"] == item["calendarId"]
                assert rec["currency"] == item["currency"]
                assert rec["adjustmentEligible"] is False
                MarketInstrument.from_wire(rec)
                m.Instrument.model_validate(rec)

            # Zero-ambiguity resolve for ^GSPC (qualified and unqualified), HK indices, FX/DXY, WTI, CN indices
            gspc_plain = (await market.instruments.resolve({"text": "^GSPC"}))["instrument"]
            gspc_qual = (await market.instruments.resolve({"text": "US:^GSPC"}))["instrument"]
            assert gspc_plain["instrumentId"] == gspc_qual["instrumentId"]
            assert (gspc_plain["venueId"], gspc_plain["assetClass"]) == ("US", "index")

            hsi = (await market.instruments.resolve({"text": "^HSI"}))["instrument"]
            hsi_qual = (await market.instruments.resolve({"text": "HK:^HSI"}))["instrument"]
            assert hsi["instrumentId"] == hsi_qual["instrumentId"]
            assert (hsi["venueId"], hsi["calendarId"], hsi["currency"]) == ("HK", "XHKG", "HKD")

            dxy = (await market.instruments.resolve({"text": "DX-Y.NYB"}))["instrument"]
            assert (dxy["venueId"], dxy["assetClass"]) == ("FX", "index")
            assert (await market.instruments.resolve({"text": "USDCNY=X"}))["instrument"]["symbol"] == "CNY=X"
            assert (await market.instruments.resolve({"text": "USDJPY=X"}))["instrument"]["symbol"] == "JPY=X"
            assert (await market.instruments.resolve({"text": "^TNX"}))["instrument"]["assetClass"] == "rate"
            assert (await market.instruments.resolve({"text": "CL=F"}))["instrument"]["assetClass"] == "commodity"
            assert (await market.instruments.resolve({"text": "000300.SH"}))["instrument"]["venueId"] == "CN"
            assert (await market.instruments.resolve({"text": "899050.BJ"}))["instrument"]["venueId"] == "CN"

            # Idempotent & never overwrites existing records
            custom_id = market.identity.upsert_listings(
                "US",
                [{"code": "^GSPC", "name": "Custom S&P Name", "assetClass": "index"}],
                source="user",
            )[0]
            assert custom_id == gspc_plain["instrumentId"]
            ids_again = market.identity.seed_builtin_benchmarks()
            assert gspc_plain["instrumentId"] in ids_again
            assert market.identity.record(gspc_plain["instrumentId"])["name"] == "Custom S&P Name"
        finally:
            await market.close()

    _run(scenario())

    # codes.yahoo_symbol & market_from_yahoo edge cases
    assert codes.yahoo_symbol("HK", "^HSI") == "^HSI"
    assert codes.yahoo_symbol("HK", "^HSTECH") == "^HSTECH"
    assert codes.yahoo_symbol("HK", "^HSCE") == "^HSCE"
    assert codes.yahoo_symbol("HK", "00700.HK") == "0700.HK"
    assert codes.yahoo_symbol("US", "DX-Y.NYB") == "DX-Y.NYB"
    assert codes.yahoo_symbol("FX", "DX-Y.NYB") == "DX-Y.NYB"
    assert codes.yahoo_symbol("US", "CL=F") == "CL=F"
    assert codes.yahoo_symbol("US", "BRK.B") == "BRK-B"
    assert codes.market_from_yahoo("^HSI") == ("HK", "^HSI")
    assert codes.market_from_yahoo("DX-Y.NYB") == ("FX", "DX-Y.NYB")
    assert codes.market_from_yahoo("USDCNY=X") == ("FX", "CNY=X")


# ── 2. Precious metals: single-key yfinance clear & orphan-free store.move ───


def test_precious_dukascopy_write_only_clears_current_timeframe_key(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        try:
            xau_id = market.identity.find_code("FX", "XAUUSD")
            assert xau_id is not None
            rec = market.identity.record(xau_id)
            assert rec is not None

            key_1d = SeriesKey(xau_id, "ohlcv", "last", "continuous", "1d")
            key_1m = SeriesKey(xau_id, "ohlcv", "last", "continuous", "1m")
            t0 = int(datetime(2026, 1, 5, 12, 0, tzinfo=UTC).timestamp()) * NS
            old_1d = {
                "time": np.asarray([t0], dtype=np.int64),
                "close_time": np.asarray([t0 + DAY_NS], dtype=np.int64),
                "open": np.asarray([2600.0]), "high": np.asarray([2610.0]),
                "low": np.asarray([2590.0]), "close": np.asarray([2605.0]), "volume": np.asarray([100.0]),
            }
            old_1m = {
                "time": np.asarray([t0], dtype=np.int64),
                "close_time": np.asarray([t0 + 60 * NS], dtype=np.int64),
                "open": np.asarray([2600.0]), "high": np.asarray([2601.0]),
                "low": np.asarray([2599.0]), "close": np.asarray([2600.5]), "volume": np.asarray([10.0]),
            }
            market.store.write(key_1d, old_1d, fetched=[(t0, t0 + DAY_NS)], source="yfinance")
            market.store.write(key_1m, old_1m, fetched=[(t0, t0 + 60 * NS)], source="yfinance")

            # Write Dukascopy 1m bars: MUST replace ONLY 1m and MUST NOT delete 1d!
            s_1m = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
            plan_1m = market.data.plan(rec, s_1m, None)
            assert plan_1m.source_id == "dukascopy" and plan_1m.key == key_1m
            t1 = t0 + 60 * NS
            new_1m = {
                "time": np.asarray([t1], dtype=np.int64),
                "close_time": np.asarray([t1 + 60 * NS], dtype=np.int64),
                "open": np.asarray([2610.0]), "high": np.asarray([2612.0]),
                "low": np.asarray([2609.0]), "close": np.asarray([2611.0]), "volume": np.asarray([25.0]),
            }
            market.data._store_answer(plan_1m, History(columns=new_1m), t1, t1 + 60 * NS, 1)

            assert market.store.pointer(key_1m)["source"] == "dukascopy"
            assert market.store.read(key_1m, None, None)["time"].tolist() == [t1]
            # 1d yfinance series MUST remain completely intact!
            ptr_1d = market.store.pointer(key_1d)
            assert ptr_1d is not None and ptr_1d["source"] == "yfinance"
            assert market.store.read(key_1d, None, None)["close"][0] == pytest.approx(2605.0)
        finally:
            await market.close()

    _run(scenario())


def test_precious_metals_merge_moves_series_and_leaves_no_orphan_parquet(tmp_path: Path):
    async def scenario():
        root = tmp_path / "m"
        market = Market(None, root, sources=[])
        try:
            # Manufacture separate existing_id (XAUUSD) and legacy_id (XAUUSD=X) with Parquet under existing_id
            existing_id = market.identity.find_code("FX", "XAUUSD")
            assert existing_id is not None
            db = market.identity.db()
            db.execute("delete from codes where market='FX' and code='XAUUSD=X'")
            legacy_id = market.identity.upsert_listings(
                "FX",
                [{"code": "XAUUSD=X", "name": "Legacy Gold", "assetClass": "commodity"}],
                source="yfinance",
            )[0]
            assert legacy_id != existing_id

            old_key = SeriesKey(existing_id, "ohlcv", "last", "continuous", "1d")
            t0 = int(datetime(2026, 1, 5, tzinfo=UTC).timestamp()) * NS
            cols = {
                "time": np.asarray([t0], dtype=np.int64),
                "close_time": np.asarray([t0 + DAY_NS], dtype=np.int64),
                "open": np.asarray([2650.0]), "high": np.asarray([2660.0]),
                "low": np.asarray([2640.0]), "close": np.asarray([2655.0]), "volume": np.asarray([50.0]),
            }
            market.store.write(old_key, cols, fetched=[(t0, t0 + DAY_NS)], source="dukascopy")
            assert (market.store.root / existing_id).is_dir()

            # Re-open Market -> __init__ runs seed_builtin_precious_metals(store=self.store)
            await market.close()
            reopened = Market(None, root, sources=[])
            try:
                assert reopened.identity.survivor(existing_id) == legacy_id
                assert reopened.identity.find_code("FX", "XAUUSD") == legacy_id
                assert reopened.store.keys(existing_id, environment=None) == []
                assert not (reopened.store.root / existing_id).exists()
                moved_key = SeriesKey(legacy_id, "ohlcv", "last", "continuous", "1d")
                moved = reopened.store.read(moved_key, None, None)
                assert len(moved["time"]) == 1 and moved["close"][0] == pytest.approx(2655.0)
            finally:
                await reopened.close()
        except Exception:
            await market.close()
            raise

    _run(scenario())


# ── 3. bars.group orderflow NaN & adjust/unadjust_splits columns ─────────────


def test_bars_group_orderflow_nan_rule_and_adjust_unadjust_all_columns():
    t0 = int(datetime(2026, 2, 2, 10, 0, tzinfo=UTC).timestamp()) * NS
    t1 = t0 + 60 * NS
    keys = np.asarray([t0, t0], dtype=np.int64)
    closes = np.asarray([t0 + 300 * NS, t0 + 300 * NS], dtype=np.int64)

    # Sub-bar with volume > 0 and NaN orderflow MUST produce NaN (never treat NaN as 0)
    cols_incomplete = {
        "time": np.asarray([t0, t1], dtype=np.int64),
        "open": np.asarray([10.0, 10.5]),
        "high": np.asarray([10.8, 11.0]),
        "low": np.asarray([9.8, 10.2]),
        "close": np.asarray([10.5, 10.9]),
        "volume": np.asarray([100.0, 50.0]),
        "buyVolume": np.asarray([60.0, np.nan]),
        "sellVolume": np.asarray([40.0, np.nan]),
        "delta": np.asarray([20.0, np.nan]),
    }
    g_inc = bars.group(cols_incomplete, keys, closes)
    assert np.isnan(g_inc["buyVolume"][0])
    assert np.isnan(g_inc["sellVolume"][0])
    assert np.isnan(g_inc["delta"][0])

    # Sub-bar with volume == 0 and NaN orderflow keeps the valid sub-bar's sum
    cols_zero_vol = {**cols_incomplete, "volume": np.asarray([100.0, 0.0])}
    g_zv = bars.group(cols_zero_vol, keys, closes)
    assert g_zv["buyVolume"][0] == pytest.approx(60.0)
    assert g_zv["sellVolume"][0] == pytest.approx(40.0)
    assert g_zv["delta"][0] == pytest.approx(20.0)

    # Without a volume column, any NaN sub-bar marks the group incomplete -> NaN
    cols_no_vol = {k: v for k, v in cols_incomplete.items() if k != "volume"}
    g_nv = bars.group(cols_no_vol, keys, closes)
    assert np.isnan(g_nv["buyVolume"][0])
    assert np.isnan(g_nv["sellVolume"][0])
    assert np.isnan(g_nv["delta"][0])

    # adjust() scales spread + poc + orderflow; unadjust_splits() inverses them cleanly preserving NaN
    ex = t1 + DAY_NS
    raw_bars = {
        "time": np.asarray([t0, t1], dtype=np.int64),
        "open": np.asarray([100.0, 102.0]),
        "high": np.asarray([104.0, 106.0]),
        "low": np.asarray([98.0, 100.0]),
        "close": np.asarray([102.0, 104.0]),
        "poc": np.asarray([101.0, np.nan]),
        "spread": np.asarray([0.20, np.nan]),
        "volume": np.asarray([1000.0, 2000.0]),
        "buyVolume": np.asarray([600.0, np.nan]),
        "sellVolume": np.asarray([400.0, np.nan]),
        "delta": np.asarray([200.0, np.nan]),
    }
    adj = bars.adjust(
        raw_bars,
        np.asarray([ex], dtype=np.int64),
        np.asarray([4.0]),
        np.asarray([1.0]),
        "split",
        "latest",
    )
    assert adj["close"][0] == pytest.approx(25.5)
    assert adj["poc"][0] == pytest.approx(25.25)
    assert np.isnan(adj["poc"][1])
    assert adj["spread"][0] == pytest.approx(0.05)
    assert np.isnan(adj["spread"][1])
    assert adj["buyVolume"][0] == pytest.approx(2400.0)
    assert adj["sellVolume"][0] == pytest.approx(1600.0)
    assert adj["delta"][0] == pytest.approx(800.0)
    assert np.isnan(adj["delta"][1])

    restored = bars.unadjust_splits(adj, np.asarray([ex], dtype=np.int64), np.asarray([4.0]))
    assert restored["close"][0] == pytest.approx(102.0)
    assert restored["poc"][0] == pytest.approx(101.0)
    assert np.isnan(restored["poc"][1])
    assert restored["spread"][0] == pytest.approx(0.20)
    assert np.isnan(restored["spread"][1])
    assert restored["volume"][0] == pytest.approx(1000.0)
    assert restored["buyVolume"][0] == pytest.approx(600.0)
    assert restored["sellVolume"][0] == pytest.approx(400.0)
    assert restored["delta"][0] == pytest.approx(200.0)
    assert np.isnan(restored["buyVolume"][1])


# ── 4. HTTP 501 no cooldown & intraday timeframe ranking ─────────────────────


def test_http_501_does_not_cool_gate_and_intraday_rank_checks_divisibility(tmp_path: Path):
    class _StubSource(Source):
        def __init__(self, market, sid: str, periods: list[tuple], *, fail_status: int | None = None):
            super().__init__(market)
            self.id = sid
            self.descriptor = {
                "name": sid, "sourceIds": [sid], "kinds": ["bars"], "assetClasses": ["equity"],
                "credentials": "none", "paid": False, "supports": ["history"],
            }
            self._periods = periods
            self._fail_status = fail_status

        async def describe(self, source_id: str):
            return coverage([row({"markets": ["CN"], "assetClasses": ["equity"]}, "bars", self._periods)], concurrency=2, rpm=None)

        async def probe_call(self, source_id: str):
            if self._fail_status == 501:
                raise MarketError("unsupported", "Not implemented", source_id=source_id, status=501)
            if self._fail_status == 429:
                raise MarketError("rate_limited", "Too many requests", source_id=source_id, status=429)
            return "ok"

    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        deep_5m = _StubSource(market, "deep5m", [("5m", "2000-01-01", 1000), ("1h", "2000-01-01", 1000)], fail_status=501)
        shallow_1m = _StubSource(market, "shallow1m", [("1m", "P30D", 1000), ("5m", "P60D", 1000)], fail_status=429)
        market.registry.add(deep_5m)
        market.registry.add(shallow_1m)
        await market.registry.refresh("deep5m")
        await market.registry.refresh("shallow1m")
        try:
            # HTTP 501 MUST NOT cool down the source gate
            with pytest.raises(MarketError) as e501:
                await market.registry.call("deep5m", "probe_call")
            assert e501.value.status == 501
            assert market.registry.entry("deep5m").gate.cool_until == 0

            # HTTP 429 MUST still cool down the source gate
            with pytest.raises(MarketError) as e429:
                await market.registry.call("shallow1m", "probe_call")
            assert e429.value.status == 429
            assert market.registry.entry("shallow1m").gate.cool_until > now_ns()

            # Intraday ranking: 1m MUST NOT select 5m-only source; 5m & 1h still prefer deeper 5m source
            inst = {"identityVersion": 2, "venueId": "CN", "assetClass": "equity", "marketType": "spot"}
            rank_1m = [sid for sid, _ in market.registry.rank(inst, "bars", "1m")]
            rank_5m = [sid for sid, _ in market.registry.rank(inst, "bars", "5m")]
            rank_1h = [sid for sid, _ in market.registry.rank(inst, "bars", "1h")]
            assert rank_1m == ["shallow1m"]
            assert rank_5m[0] == "deep5m"
            assert rank_1h[0] == "deep5m"
        finally:
            await market.close()

    _run(scenario())


# ── 5. Tencent volume multiplier & STAR/ChiNext ETF 20% limits ───────────────


def test_tencent_volume_multiplier_bonds_indices_and_cn_20pct_etf_limits():
    # Multiplier rules
    assert _volume_multiplier("hk00700") == 1.0
    assert _volume_multiplier("usAAPL") == 1.0
    assert _volume_multiplier("sh688981") == 1.0
    assert _volume_multiplier("sh689009") == 1.0
    assert _volume_multiplier("sz399001") == 1.0
    assert _volume_multiplier("sz399006") == 1.0
    for bond in ("sh110059", "sh111000", "sh113050", "sh118000", "sz123100", "sz127012", "sz128081"):
        assert _volume_multiplier(bond) == 10.0, bond
    for hands_code in ("sh600519", "sz000001", "sz300750", "bj920000", "sh000001", "sh000300", "bj899050"):
        assert _volume_multiplier(hands_code) == 100.0, hands_code

    def _quote_line(tcode: str, raw_vol: int) -> str:
        fields = ["1", "NAME", tcode[2:], "100.00", "99.00", "99.50", str(raw_vol)] + ["0"] * 23 + [
            "20261203103000", "1.00", "1.01", "101.00", "99.00", f"100.00/{raw_vol}/1000000", "0", "0", "0",
        ]
        return f'v_{tcode}="{"~".join(fields)}";\n'

    parsed = parse_tencent_quotes(
        _quote_line("sh113050", 250) + _quote_line("sz399001", 50000) + _quote_line("sh000001", 50000)
    )
    assert parsed["sh113050"]["volume"] == pytest.approx(2500.0)  # 10 bonds/hand
    assert parsed["sz399001"]["volume"] == pytest.approx(50000.0)  # raw shares
    assert parsed["sh000001"]["volume"] == pytest.approx(5_000_000.0)  # 100 shares/hand

    ticks = parse_tencent_ticks('v_detail_data_sz123100=[0,"1/09:30:03/120.5/0.5/12/14460/B"];', "sz123100")
    assert ticks[0]["size"] == pytest.approx(120.0)  # 12 hands × 10 bonds

    # STAR / ChiNext / Dual-Innovation ETF 20% daily price limits
    assert cn_limit_pct("588000.SH", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("589000.SH", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("159915.SZ", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("159781.SZ", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    assert cn_limit_pct("159500.SZ", "fund", "2025-05-01", None)[0] == Decimal("0.20")
    # Pre-2020-08-24 remains 10%
    assert cn_limit_pct("159915.SZ", "fund", "2020-08-21", None)[0] == Decimal("0.10")
    # Name-based recognition & non-20% ETFs remain 10% (no false positive on 创新药)
    assert cn_limit_pct("159999.SZ", "fund", "2025-05-01", None, name="科创创业50ETF")[0] == Decimal("0.20")
    assert cn_limit_pct("159999.SZ", "fund", "2025-05-01", None, name="创新药ETF")[0] == Decimal("0.10")
    assert cn_limit_pct("510300.SH", "fund", "2025-05-01", None, name="沪深300ETF")[0] == Decimal("0.10")

    lo, hi, _ = cn_price_limits("588000.SH", "fund", "2025-05-01", Decimal("1.000"), Decimal("0.001"), None)
    assert (lo, hi) == (Decimal("0.800"), Decimal("1.200"))


# ── 6. Watchlists: no cross-module disk probe, 60s timeout, pending cleanup ──


def test_watchlists_no_chart_db_probe_timeout_and_migrate_done_clears_pending(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        try:
            assert not hasattr(market.watchlists, "has_legacy_chart_db")
            assert market.watchlists.migration_timeout_s == pytest.approx(60.0)

            # With migration pending, check_migration_pending MUST NOT probe ../chart/chart.db or clear immediately
            market.watchlists.set_migration_pending(True)
            market.watchlists.migration_timeout_s = 0.05
            market.watchlists.check_migration_pending()
            assert market.watchlists.migration_pending() is True
            assert market.watchlists._migration_timer is not None

            # Queued workspace waits while pending, then timeout unlocks and clears _pending_seed_workspaces
            market.watchlists.seed_if_needed("ws-timeout")
            assert "ws-timeout" in market.watchlists._pending_seed_workspaces
            await asyncio.sleep(0.12)
            assert market.watchlists.migration_pending() is False
            assert "ws-timeout" not in market.watchlists._pending_seed_workspaces

            # migrate(done=True) MUST call _seed_pending_workspaces() and clear _pending_seed_workspaces
            seeded_calls: list[str] = []
            orig_seed = market.watchlists.seed_if_needed

            def _record_seed(ws: str) -> None:
                seeded_calls.append(ws)
                orig_seed(ws)

            market.watchlists.seed_if_needed = _record_seed  # type: ignore[method-assign]
            market.watchlists.set_migration_pending(True)
            market.watchlists.migration_timeout_s = 60.0
            market.watchlists._pending_seed_workspaces.add("ws-queued-only")
            market.watchlists.migrate([], done=True)
            assert market.watchlists.migration_pending() is False
            assert market.watchlists._pending_seed_workspaces == set()
            assert "ws-queued-only" in seeded_calls
        finally:
            await market.close()

    _run(scenario())


# ── 7. Screener: no swallowed errors, stitch shape, DuckDB safety, cache, presets ─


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
            market.research.write_financials(iid_a, {
                "source": "test", "fetchedAt": now_ns(), "revision": 1,
                "rows": [{"metric": "pe", "periodEnd": str(k_ns), "periodKind": "FQ", "value": 25.0, "knownAt": str(k_ns)}],
            })
            market.research.write_financials(iid_b, {
                "source": "test", "fetchedAt": now_ns(), "revision": 1,
                "rows": [{"metric": "pe", "periodEnd": str(k_ns), "periodKind": "FQ", "value": 30.0, "knownAt": str(k_ns)}],
            })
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
                "formula": "close > sma(close, 2) and pe < 28",
                "columns": ["pe"],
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


# ── 8. scripts/chaos_market.py portable output path ──────────────────────────


def test_chaos_market_has_no_hardcoded_repo_path():
    repo_root = Path(__file__).resolve().parents[2]
    src = (repo_root / "scripts" / "chaos_market.py").read_text(encoding="utf-8")
    assert str(repo_root) not in src
    assert repo_root.as_posix() not in src
    assert 'TMP = ROOT / "output" / "tmp"' in src
