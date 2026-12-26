"""Wave 3 Block 4 unit tests — Full-market Screener Engine, MergedStore, TA parity, PIT financials, scripts & presets."""

from __future__ import annotations

import asyncio
import json
import random
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest
from talyx_sdk.errors import ContractError

from modules.market.backend import bars as bars_mod
from modules.market.backend import ta_vec
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.screener_formula import (
    _eval_formula_ast,
    _EvalContext,
    _to_bool_mask,
    analyze_formula,
    condition_to_formula,
)
from modules.market.backend.screens import parse_script_header
from modules.market.backend.store import SeriesKey

# ── Helpers ───────────────────────────────────────────────────────────────────


def _rows(res: dict) -> list[dict]:
    cols = [c["name"] for c in res["columns"]]
    return [dict(zip(cols, row, strict=True)) for row in res["rows"]]


def _pynecore_reference_ta(
    close: np.ndarray, high: np.ndarray, low: np.ndarray
) -> dict[str, np.ndarray]:
    """Exact port of PyneCore `pynecore/lib/ta.py` scalar recurrence for parity verification."""
    n = len(close)

    def pyne_sma(src: np.ndarray, length: int) -> np.ndarray:
        out = np.full(n, np.nan, dtype=np.float64)
        for i in range(length - 1, n):
            win = src[i - length + 1 : i + 1]
            if not np.any(np.isnan(win)):
                out[i] = float(np.mean(win))
        return out

    def pyne_ema(src: np.ndarray, length: int) -> np.ndarray:
        out = np.full(n, np.nan, dtype=np.float64)
        alpha = 2.0 / (length + 1.0)
        seeded = False
        prev = np.nan
        buf: list[float] = []
        for i in range(n):
            v = float(src[i])
            if np.isnan(v):
                continue
            if not seeded:
                buf.append(v)
                if len(buf) == length:
                    prev = sum(buf) / length
                    out[i] = prev
                    seeded = True
            else:
                prev = prev + alpha * (v - prev)
                out[i] = prev
        return out

    def pyne_rma(src: np.ndarray, length: int) -> np.ndarray:
        out = np.full(n, np.nan, dtype=np.float64)
        seeded = False
        prev = np.nan
        buf: list[float] = []
        for i in range(n):
            v = float(src[i])
            if np.isnan(v):
                continue
            if not seeded:
                buf.append(v)
                if len(buf) == length:
                    prev = sum(buf) / length
                    out[i] = prev
                    seeded = True
            else:
                prev = (prev * (length - 1) + v) / length
                out[i] = prev
        return out

    up = np.full(n, np.nan, dtype=np.float64)
    dn = np.full(n, np.nan, dtype=np.float64)
    for i in range(1, n):
        d = close[i] - close[i - 1]
        up[i] = max(d, 0.0)
        dn[i] = max(-d, 0.0)
    ru = pyne_rma(up, 14)
    rd = pyne_rma(dn, 14)
    rsi = np.full(n, np.nan, dtype=np.float64)
    for i in range(n):
        if np.isnan(ru[i]) or np.isnan(rd[i]):
            continue
        if rd[i] == 0.0:
            rsi[i] = 100.0
        elif ru[i] == 0.0:
            rsi[i] = 0.0
        else:
            rsi[i] = 100.0 - 100.0 / (1.0 + ru[i] / rd[i])

    fast = pyne_ema(close, 12)
    slow = pyne_ema(close, 26)
    macd_line = fast - slow
    signal_line = pyne_ema(macd_line, 9)
    hist_line = macd_line - signal_line

    tr = np.full(n, np.nan, dtype=np.float64)
    for i in range(n):
        if i == 0:
            tr[i] = high[i] - low[i]
        else:
            tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
    atr = pyne_rma(tr, 14)

    mid = pyne_sma(close, 20)
    upper = np.full(n, np.nan, dtype=np.float64)
    lower = np.full(n, np.nan, dtype=np.float64)
    for i in range(19, n):
        std = float(np.std(close[i - 19 : i + 1], ddof=0))
        upper[i] = mid[i] + 2.0 * std
        lower[i] = mid[i] - 2.0 * std

    return {
        "sma20": pyne_sma(close, 20),
        "ema20": pyne_ema(close, 20),
        "rsi14": rsi,
        "macd": macd_line,
        "macd_signal": signal_line,
        "macd_hist": hist_line,
        "atr14": atr,
        "bb_upper": upper,
        "bb_mid": mid,
        "bb_lower": lower,
    }


def _make_daily_columns(
    start_date: datetime,
    n_days: int,
    base_price: float,
    drift: float = 0.002,
    seed: int = 42,
    with_orderflow: bool = False,
) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    times, closes_t, opens, highs, lows, closes, vols, tos, buys, sells = (
        [], [], [], [], [], [], [], [], [], []
    )
    px = base_price
    cur = start_date
    for i in range(n_days):
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        ret = drift + float(rng.normal(0.0, 0.015))
        o = px
        c = max(1.0, o * (1.0 + ret))
        h = max(o, c) * (1.0 + abs(float(rng.normal(0.0, 0.008))))
        lo = min(o, c) * (1.0 - abs(float(rng.normal(0.0, 0.008))))
        v = float(100_000 + rng.integers(0, 80_000))
        ts = int(cur.replace(tzinfo=UTC).timestamp()) * NS
        times.append(ts)
        closes_t.append(ts + DAY_NS - 1)
        opens.append(round(o, 4))
        highs.append(round(h, 4))
        lows.append(round(lo, 4))
        closes.append(round(c, 4))
        vols.append(v)
        tos.append(round(v * c, 2))
        if with_orderflow:
            buy_ratio = 0.35 + 0.35 * ((i % 7) / 6.0)
            buys.append(round(v * buy_ratio, 2))
            sells.append(round(v * (1.0 - buy_ratio), 2))
        px = c
        cur += timedelta(days=1)
    cols: dict[str, np.ndarray] = {
        "time": np.asarray(times, dtype=np.int64),
        "close_time": np.asarray(closes_t, dtype=np.int64),
        "open": np.asarray(opens, dtype=np.float64),
        "high": np.asarray(highs, dtype=np.float64),
        "low": np.asarray(lows, dtype=np.float64),
        "close": np.asarray(closes, dtype=np.float64),
        "volume": np.asarray(vols, dtype=np.float64),
        "turnover": np.asarray(tos, dtype=np.float64),
    }
    if with_orderflow:
        cols["buyVolume"] = np.asarray(buys, dtype=np.float64)
        cols["sellVolume"] = np.asarray(sells, dtype=np.float64)
    return cols


def _register_stock(market: Market, market_code: str, symbol: str, name: str, currency: str) -> str:
    ids = market.identity.upsert_listings(
        market_code,
        [{"code": symbol, "name": name, "currency": currency, "active": True}],
        source="test",
    )
    return ids[0]


def _register_perp(market: Market, venue: str, symbol: str, base: str, quote: str = "USDT") -> str:
    ids = market.identity.upsert_contracts(
        venue,
        [
            {
                "venueId": venue,
                "symbol": symbol,
                "displaySymbol": f"{base}/{quote}",
                "venueSymbol": symbol,
                "name": f"{base}/{quote} Perp",
                "baseAsset": base,
                "quoteAsset": quote,
                "marketType": "swap",
                "assetClass": "crypto",
                "active": True,
            }
        ],
    )
    return ids[0]


def _write_daily(market: Market, iid: str, cols: dict[str, np.ndarray], *, session_scope: str = "regular") -> None:
    key = SeriesKey(iid, "ohlcv", "last", session_scope, "1d")
    market.store.write(
        key,
        cols,
        fetched=[(int(cols["time"][0]), int(cols["close_time"][-1]))],
        source="test",
    )


# ── 1. MergedStore write-path sync + rebuild identity ─────────────────────────


def test_merged_store_write_path_sync_and_rebuild_identity(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid_a = _register_stock(market, "CN", "600519.SH", "Kweichow Moutai", "CNY")
            iid_b = _register_stock(market, "CN", "000001.SZ", "Ping An Bank", "CNY")
            start = datetime(2025, 1, 2, tzinfo=UTC)
            bars_a = _make_daily_columns(start, 60, 1500.0, drift=0.004, seed=1, with_orderflow=True)
            bars_b = _make_daily_columns(start, 60, 12.0, drift=-0.002, seed=2, with_orderflow=True)
            _write_daily(market, iid_a, bars_a)
            _write_daily(market, iid_b, bars_b)

            ex_ns = int(bars_a["time"][25])
            market.actions.write(
                iid_a,
                [{"exDate": ex_ns, "kind": "cash_dividend", "amount": 25.0, "currency": "CNY"}],
                start=int(bars_a["time"][0]),
                end=int(bars_a["close_time"][-1]),
                source="test",
                revision=1,
            )

            as_of_ns = int(bars_a["time"][-1])
            last_close_a = float(bars_a["close"][-1])
            p_end = int(datetime(2024, 12, 31, tzinfo=UTC).timestamp()) * NS
            k_at = int(datetime(2025, 1, 20, tzinfo=UTC).timestamp()) * NS
            market.research.write_financials(
                iid_a,
                {
                    "revision": 1,
                    "source": "baostock",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {"metric": "roe_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": 0.31, "knownAt": k_at, "currency": "CNY", "scope": "standard"},
                        {"metric": "net_income_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": 1_000_000_000.0, "knownAt": k_at, "currency": "CNY", "scope": "standard"},
                    ],
                },
                source="baostock",
            )
            market.research.write_shares(
                iid_a,
                {
                    "revision": 1,
                    "source": "baostock",
                    "pointInTime": True,
                    "rows": [
                        {"date": p_end, "shares": 100_000_000.0, "kind": "outstanding", "knownAt": k_at},
                    ],
                },
                source="baostock",
            )
            market.research.write_financials(
                iid_b,
                {
                    "revision": 1,
                    "source": "baostock",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {"metric": "roe_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": 0.11, "knownAt": k_at, "currency": "CNY", "scope": "standard"},
                    ],
                },
                source="baostock",
            )

            market.merged.ensure_synced()
            assert market.merged.financials_path.exists()
            assert market.merged.shares_path.exists()
            assert market.merged.factors_path.exists()

            req = {
                "mode": "formula",
                "scope": {"kind": "market", "market": "CN"},
                "formula": "close > 100 and roe_ttm > 0.20 and buyVolume > 0",
                "columns": ["close", "roe_ttm", "pe_ttm", "buyVolume", "sellVolume", "delta"],
                "asOf": datetime.fromtimestamp(as_of_ns / NS, tz=UTC).isoformat(),
                "fill": "none",
            }
            res_before = await market.screener.run(req)
            rows_before = _rows(res_before)
            assert res_before["total"] == 1
            assert rows_before[0]["instrumentId"] == iid_a
            assert rows_before[0]["roe_ttm"] == pytest.approx(0.31, rel=1e-6)
            assert rows_before[0]["pe_ttm"] == pytest.approx(last_close_a / 10.0, rel=1e-5)

            # Delete entire merged replica and rebuild — results MUST be 100% identical
            shutil.rmtree(market.merged.root)
            market.merged.rebuild()
            res_after = await market.screener.run(req)
            assert res_after["total"] == res_before["total"]
            assert res_after["rows"] == res_before["rows"]
        finally:
            await market.close()

    asyncio.run(run())


# ── 2. Exact < 1e-6 parity with Chart PyneCore TA on CN & US adjusted series ──


def test_ta_parity_with_pynecore_cn_and_us_adjusted(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid_cn = _register_stock(market, "CN", "600519.SH", "Moutai", "CNY")
            iid_us = _register_stock(market, "US", "AAPL", "Apple", "USD")
            start = datetime(2024, 1, 2, tzinfo=UTC)
            bars_cn = _make_daily_columns(start, 180, 120.0, drift=0.001, seed=11)
            bars_us = _make_daily_columns(start, 180, 180.0, drift=0.0015, seed=12)

            for col in ("open", "high", "low", "close"):
                bars_cn[col][90:] /= 2.0
                bars_us[col][90:] /= 2.0

            _write_daily(market, iid_cn, bars_cn)
            _write_daily(market, iid_us, bars_us)
            ex_cn = int(bars_cn["time"][90])
            ex_us = int(bars_us["time"][90])
            market.actions.write(
                iid_cn,
                [
                    {"exDate": ex_cn, "kind": "split", "ratio": 2.0},
                    {"exDate": ex_cn, "kind": "cash_dividend", "amount": 3.5, "currency": "CNY"},
                ],
                start=int(bars_cn["time"][0]),
                end=int(bars_cn["close_time"][-1]),
                source="test",
                revision=1,
            )
            market.actions.write(
                iid_us,
                [
                    {"exDate": ex_us, "kind": "split", "ratio": 2.0},
                    {"exDate": ex_us, "kind": "cash_dividend", "amount": 0.25, "currency": "USD"},
                ],
                start=int(bars_us["time"][0]),
                end=int(bars_us["close_time"][-1]),
                source="test",
                revision=1,
            )

            for iid, mkt, adj_mode, raw_cols in [
                (iid_cn, "CN", "split_dividend", bars_cn),
                (iid_us, "US", "split", bars_us),
            ]:
                rec = market.identity.record(iid)
                cal = str(rec.get("calendarId") or "24_7")
                key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
                f_times, f_ratios, f_divs = market.actions.factors(iid, key, cal)
                adj = bars_mod.adjust(raw_cols, f_times, f_ratios, f_divs, adj_mode, int(raw_cols["time"][-1]))
                c, h, lo = adj["close"], adj["high"], adj["low"]
                ref = _pynecore_reference_ta(c, h, lo)

                c2, h2, l2 = c[None, :], h[None, :], lo[None, :]
                m_line, m_sig, m_hist = ta_vec.macd(c2, 12, 26, 9)
                bb_m, bb_u, bb_l = ta_vec.bbands(c2, 20, 2.0)
                vec = {
                    "sma20": ta_vec.sma(c2, 20)[0],
                    "ema20": ta_vec.ema(c2, 20)[0],
                    "rsi14": ta_vec.rsi(c2, 14)[0],
                    "macd": m_line[0],
                    "macd_signal": m_sig[0],
                    "macd_hist": m_hist[0],
                    "atr14": ta_vec.atr(h2, l2, c2, 14)[0],
                    "bb_upper": bb_u[0],
                    "bb_mid": bb_m[0],
                    "bb_lower": bb_l[0],
                }
                for key_name in ref:
                    mask = ~np.isnan(ref[key_name])
                    assert mask.any(), f"no valid values for {key_name}"
                    max_diff = float(np.max(np.abs(vec[key_name][mask] - ref[key_name][mask])))
                    assert max_diff < 1e-6, f"{mkt} {key_name} drift={max_diff}"

                as_of = datetime.fromtimestamp(int(raw_cols["time"][-1]) / NS, tz=UTC).isoformat()
                res = await market.screener.run({
                    "mode": "formula",
                    "scope": {"kind": "market", "market": mkt},
                    "formula": "close > 0",
                    "columns": [
                        "sma(close, 20)",
                        "ema(close, 20)",
                        "rsi(close, 14)",
                        "macd(close, 12, 26, 9)",
                        "atr(14)",
                        "bb_upper(close, 20, 2)",
                        "bb_lower(close, 20, 2)",
                    ],
                    "asOf": as_of,
                    "fill": "none",
                })
                assert res["total"] == 1
                vals = _rows(res)[0]
                assert abs(vals["sma(close, 20)"] - ref["sma20"][-1]) < 1e-6
                assert abs(vals["ema(close, 20)"] - ref["ema20"][-1]) < 1e-6
                assert abs(vals["rsi(close, 14)"] - ref["rsi14"][-1]) < 1e-6
                assert abs(vals["macd(close, 12, 26, 9)"] - ref["macd"][-1]) < 1e-6
                assert abs(vals["atr(14)"] - ref["atr14"][-1]) < 1e-6
                assert abs(vals["bb_upper(close, 20, 2)"] - ref["bb_upper"][-1]) < 1e-6
                assert abs(vals["bb_lower(close, 20, 2)"] - ref["bb_lower"][-1]) < 1e-6
        finally:
            await market.close()

    asyncio.run(run())


# ── 3. Raw price level vs adjusted indicator semantics ────────────────────────


def test_raw_price_level_vs_adjusted_indicator_semantics(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid = _register_stock(market, "US", "NVDA", "NVIDIA", "USD")
            start = datetime(2024, 6, 3, tzinfo=UTC)
            bars = _make_daily_columns(start, 40, 100.0, drift=0.0, seed=7)
            for col in ("open", "high", "low", "close"):
                bars[col][:20] = 100.0
                bars[col][20:] = 10.5
            _write_daily(market, iid, bars)
            market.actions.write(
                iid,
                [{"exDate": int(bars["time"][20]), "kind": "split", "ratio": 10.0}],
                start=int(bars["time"][0]),
                end=int(bars["close_time"][-1]),
                source="test",
                revision=1,
            )

            as_of = datetime.fromtimestamp(int(bars["time"][25]) / NS, tz=UTC).isoformat()
            res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 10 and close < 15 and close > sma(close, 20)",
                "columns": ["close", "sma(close, 20)"],
                "asOf": as_of,
                "fill": "none",
            })
            assert res["total"] == 1
            row = _rows(res)[0]
            assert row["close"] == pytest.approx(10.5, abs=1e-6)
            assert row["sma(close, 20)"] < 10.5
        finally:
            await market.close()

    asyncio.run(run())


# ── 4. Randomized multi-asOf PIT financials property test (knownAt <= asOf) ───


def test_pit_financials_property_zero_lookahead(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            start = datetime(2024, 1, 2, tzinfo=UTC)
            bars = _make_daily_columns(start, 260, 50.0, drift=0.001, seed=99)
            rng = random.Random(2026)

            truth: dict[str, list[tuple[int, float]]] = {}
            for idx in range(12):
                iid = _register_stock(market, "CN", f"6001{idx:02d}.SH", f"Stock {idx}", "CNY")
                _write_daily(market, iid, bars)
                rows: list[dict] = []
                pairs: list[tuple[int, float]] = []
                for q in range(4):
                    period_dt = datetime(2024, 3 * (q + 1), 28, tzinfo=UTC)
                    known_dt = period_dt + timedelta(days=rng.randint(15, 45))
                    val = round(0.05 + 0.08 * q + rng.uniform(0.0, 0.03), 5)
                    known_ns = int(known_dt.timestamp()) * NS
                    rows.append({
                        "metric": "roe_ttm",
                        "periodEnd": int(period_dt.timestamp()) * NS,
                        "periodKind": "TTM",
                        "value": val,
                        "knownAt": known_ns,
                        "currency": "CNY",
                        "scope": "standard",
                    })
                    pairs.append((known_ns, val))
                market.research.write_financials(
                    iid,
                    {"revision": 1, "source": "baostock", "pointInTime": True, "filingDateMode": "strict", "rows": rows},
                    source="baostock",
                )
                truth[iid] = sorted(pairs, key=lambda x: x[0])

            for _ in range(15):
                bar_idx = rng.randint(5, len(bars["time"]) - 1)
                as_of_ns = int(bars["time"][bar_idx])
                as_of_iso = datetime.fromtimestamp(as_of_ns / NS, tz=UTC).isoformat()
                res = await market.screener.run({
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "CN"},
                    "formula": "close > 0",
                    "columns": ["roe_ttm"],
                    "asOf": as_of_iso,
                    "fill": "none",
                })
                seen = {row["instrumentId"]: row.get("roe_ttm") for row in _rows(res)}
                for iid, pairs in truth.items():
                    eligible = [val for k_ns, val in pairs if k_ns <= as_of_ns]
                    expected = eligible[-1] if eligible else None
                    got = seen.get(iid)
                    if expected is None:
                        assert got is None, f"Lookahead leaked for {iid} at {as_of_iso}: got {got}"
                    else:
                        assert got == pytest.approx(expected, abs=1e-6)
        finally:
            await market.close()

    asyncio.run(run())


# ── 5. Intraday snapshot stitching & zero-local-history sub-second snapshot ───


def test_intraday_stitch_and_zero_history_snapshot_screen(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            live_quotes: dict[str, dict] = {}
            now_t = int(datetime.now(UTC).timestamp()) * NS
            for i in range(50):
                iid = _register_stock(market, "US", f"US{i:03d}", f"Co {i}", "USD")
                live_quotes[iid] = {
                    "price": 10.0 + i,
                    "prevClose": 10.0,
                    "changePct": i * 1.0,
                    "volume": 1_000_000.0 + i * 10_000.0,
                    "turnover": (10.0 + i) * 1_000_000.0,
                    "time": now_t,
                }

            duck_calls = 0
            orig_load = market.screener._load_bars_duckdb

            def _spy_duck(*a, **kw):
                nonlocal duck_calls
                duck_calls += 1
                return orig_load(*a, **kw)

            market.screener._load_bars_duckdb = _spy_duck  # type: ignore[method-assign]
            res = await market.screener.run({
                "mode": "conditions",
                "scope": {"kind": "market", "market": "US"},
                "conditions": [
                    {"field": "close", "op": ">=", "rhs": 45},
                    {"field": "pct", "op": ">=", "rhs": 35},
                ],
                "liveQuotes": live_quotes,
                "fill": "none",
            })
            assert duck_calls == 0
            assert res["total"] == 15  # i = 35..49

            # Intraday stitching on stock with local history up to yesterday
            iid_hist = _register_stock(market, "CN", "600000.SH", "SPDB", "CNY")
            hist_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=45)
            hist_bars = _make_daily_columns(hist_start, 25, 10.0, drift=0.0, seed=5)
            for col in ("open", "high", "low", "close"):
                hist_bars[col][:] = 10.0
            _write_daily(market, iid_hist, hist_bars)
            res_stitch = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "CN"},
                "formula": "close > sma(close, 10) and close > 11.0",
                "columns": ["close", "sma(close, 10)"],
                "liveQuotes": {
                    iid_hist: {
                        "price": 11.5,
                        "open": 10.2,
                        "high": 11.6,
                        "low": 10.1,
                        "prevClose": 10.0,
                        "changePct": 15.0,
                        "volume": 500_000.0,
                        "turnover": 5_750_000.0,
                        "time": now_t,
                    }
                },
                "fill": "none",
            })
            assert res_stitch["total"] == 1
            assert _rows(res_stitch)[0]["close"] == pytest.approx(11.5, abs=1e-6)
        finally:
            await market.close()

    asyncio.run(run())


# ── 6. Order-flow columns (buyVolume, sellVolume, delta, streaming poc) ───────


def test_order_flow_columns_and_streaming_poc(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid_btc = _register_perp(market, "binance", "BTCUSDT", "BTC")
            iid_eth = _register_perp(market, "binance", "ETHUSDT", "ETH")
            start = datetime(2025, 1, 1, tzinfo=UTC)
            bars_btc = _make_daily_columns(start, 20, 95000.0, drift=0.002, seed=21, with_orderflow=True)
            bars_eth = _make_daily_columns(start, 20, 3200.0, drift=-0.002, seed=22, with_orderflow=True)
            bars_btc["buyVolume"][-1] = 80000.0
            bars_btc["sellVolume"][-1] = 20000.0
            bars_eth["buyVolume"][-1] = 20000.0
            bars_eth["sellVolume"][-1] = 80000.0
            _write_daily(market, iid_btc, bars_btc, session_scope="continuous")
            _write_daily(market, iid_eth, bars_eth, session_scope="continuous")

            last_day_ns = int(bars_btc["time"][-1])
            trade_key = SeriesKey(iid_btc, "trades", "last", "continuous", None)
            market.store.write(
                trade_key,
                {
                    "time": np.asarray([last_day_ns + 1000, last_day_ns + 2000, last_day_ns + 3000, last_day_ns + 4000], dtype=np.int64),
                    "price": np.asarray([96100.0, 96123.5, 96123.5, 96200.0], dtype=np.float64),
                    "size": np.asarray([1.0, 50.0, 40.0, 2.0], dtype=np.float64),
                    "side": np.asarray([1, 1, -1, 1], dtype=np.int8),
                },
                fetched=[(last_day_ns, last_day_ns + DAY_NS)],
                source="binance",
            )

            as_of = datetime.fromtimestamp(last_day_ns / NS, tz=UTC).isoformat()
            res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "swap"},
                "formula": "delta > 0 and buyVolume > sellVolume",
                "columns": ["buyVolume", "sellVolume", "delta", "poc"],
                "asOf": as_of,
                "fill": "none",
            })
            assert res["total"] == 1
            row = _rows(res)[0]
            assert row["instrumentId"] == iid_btc
            assert row["delta"] == pytest.approx(60000.0, abs=1e-3)
            assert row["poc"] == pytest.approx(96123.5, abs=0.5)
        finally:
            await market.close()

    asyncio.run(run())


# ── 7. Missing-history estimator (<= 60s auto-fill vs > 60s partial) ──────────


def test_missing_history_auto_fill_and_partial_degrade(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid1 = _register_stock(market, "US", "AAPL", "Apple", "USD")
            _register_stock(market, "US", "MSFT", "Microsoft", "USD")
            start = datetime(2025, 1, 2, tzinfo=UTC)
            _write_daily(market, iid1, _make_daily_columns(start, 60, 200.0, seed=1))

            async def fake_prepare(params, key, workspace_id=None):
                return {"params": params, "key": key}

            async def slow_estimate(_job):
                return {"estimatedSeconds": 360.0, "estimatedBytes": 50_000_000}

            market.jobs.prepare = fake_prepare  # type: ignore[method-assign]
            market.jobs.estimate = slow_estimate  # type: ignore[method-assign]
            res_slow = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > sma(close, 20)",
                "fill": "auto",
            })
            mh = res_slow.get("missingHistory")
            assert mh is not None
            assert mh["needed"] == 1
            assert mh["have"] == 1
            assert mh["total"] == 2
            assert mh["estimatedSeconds"] == 360.0

            called = {"count": 0}

            async def fast_estimate(_job):
                return {"estimatedSeconds": 5.0, "estimatedBytes": 50_000}

            async def fake_fetch(params, workspace_id=None):
                called["count"] += 1
                for t_item in params["targets"]:
                    _write_daily(market, t_item["instrument"]["instrumentId"], _make_daily_columns(start, 60, 400.0, drift=0.01, seed=3))
                return {"ok": True}

            market.jobs.estimate = fast_estimate  # type: ignore[method-assign]
            market.jobs.fetch = fake_fetch  # type: ignore[method-assign]
            res_fast = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > sma(close, 20)",
                "fill": "auto",
            })
            assert called["count"] == 1
            assert res_fast.get("missingHistory") is None
        finally:
            await market.close()

    asyncio.run(run())


# ── 8. Saved scripts in userDir/screens/<id>.py, AST header, isolated timeout ─


@pytest.mark.slow
def test_script_screens_user_dir_ast_header_and_worker_timeout(tmp_path):
    side_effect_file = tmp_path / "pwned.txt"
    malicious = (
        f"SCREEN = {{'lookback_days': 60, 'x': open({str(side_effect_file)!r}, 'w').write('bad')}}\n"
        "def screen(m): return m.close[:, -1] > 0\n"
    )
    with pytest.raises(ContractError):
        parse_script_header(malicious)
    assert not side_effect_file.exists()

    valid_src = (
        "SCREEN = {'lookback_days': 90, 'fields': ['close', 'volume'], 'adjusted': True}\n"
        "def screen(m):\n"
        "    return m.close[:, -1] > m.ta.sma(m.close, 10)[:, -1]\n"
    )
    hdr = parse_script_header(valid_src)
    assert hdr["lookback_days"] == 90
    assert hdr["fields"] == ["close", "volume"]
    assert hdr["adjusted"] is True

    async def run():
        user_dir = tmp_path / "user"
        market = Market(None, tmp_path / "m", user_dir=user_dir)
        try:
            iid = _register_stock(market, "CN", "600519.SH", "Moutai", "CNY")
            bars = _make_daily_columns(datetime(2025, 1, 2, tzinfo=UTC), 40, 100.0, drift=0.01, seed=8)
            bars["close"][-1] = float(np.max(bars["close"])) * 1.25
            _write_daily(market, iid, bars)

            saved = (
                await market.screens.write_action(
                    {
                        "operation": {
                            "op": "save_script",
                            "name": "My momentum script",
                            "scope": {"kind": "market", "market": "CN"},
                            "timeframe": "1d",
                            "script": valid_src,
                        }
                    },
                    "ws1",
                )
            )["screen"]
            script_path = user_dir / saved["scriptPath"]
            assert script_path.exists()
            assert script_path.parent == user_dir / "screens"

            market.screens.copy_workspace("ws1", "ws2", {})
            ws2_list = market.screens.all("ws2")
            assert len(ws2_list) == 1
            ws2_path = user_dir / ws2_list[0]["scriptPath"]
            assert ws2_path.exists()
            assert ws2_path != script_path

            market.screens.delete_workspace("ws2", preview=False)
            assert not ws2_path.exists()
            assert script_path.exists()

            as_of = datetime.fromtimestamp(int(bars["time"][-1]) / NS, tz=UTC).isoformat()
            res = await market.screener.run(
                {"mode": "script", "screenId": saved["id"], "asOf": as_of, "fill": "none"},
                workspace_id="ws1",
            )
            assert res["total"] == 1
            assert _rows(res)[0]["instrumentId"] == iid

            # Hanging script times out cleanly and kills worker without affecting Market
            hanging_src = (
                "SCREEN = {'lookback_days': 20, 'fields': ['close']}\n"
                "def screen(m):\n"
                "    while True:\n"
                "        pass\n"
            )
            with pytest.raises(MarketError) as exc:
                await market.screener.run(
                    {
                        "mode": "script",
                        "scope": {"kind": "market", "market": "CN"},
                        "script": hanging_src,
                        "asOf": as_of,
                        "timeoutSeconds": 1,
                        "fill": "none",
                    }
                )
            assert exc.value.code == "timeout"

            res_after = await market.screener.run(
                {"mode": "script", "screenId": saved["id"], "asOf": as_of, "fill": "none"},
                workspace_id="ws1",
            )
            assert res_after["total"] == 1
        finally:
            await market.close()

    asyncio.run(run())


# ── 9. Contract EffectBranches, 20,000-char limit, format="file" Parquet ──────


def test_screen_contract_effects_limit_and_parquet_export(tmp_path):
    contract = json.loads(Path("modules/market/public/contract.json").read_text(encoding="utf-8"))
    screen_action = contract["actions"]["screen"]
    assert screen_action["effects"] == ["read", "code"]
    assert screen_action["effectBranches"] == {
        "path": "mode",
        "branches": {
            "conditions": {"effects": ["read"]},
            "formula": {"effects": ["read"]},
            "script": {"effects": ["read", "code"]},
        },
    }

    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            live_quotes: dict[str, dict] = {}
            now_t = int(datetime.now(UTC).timestamp()) * NS
            for i in range(120):
                iid = _register_stock(market, "US", f"S{i:04d}", f"Very Long Company Name Number {i:04d}", "USD")
                live_quotes[iid] = {
                    "price": 100.0 + i,
                    "prevClose": 95.0 + i,
                    "changePct": 5.0,
                    "volume": 100_000.0,
                    "turnover": 10_000_000.0,
                    "time": now_t,
                }

            page1 = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 0",
                "liveQuotes": live_quotes,
                "limit": 120,
                "fill": "none",
            })
            assert len(json.dumps(page1, ensure_ascii=False)) <= 20_000
            assert page1["total"] == 120
            if len(page1["rows"]) < 120:
                assert page1["nextCursor"] is not None

            exported = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "close > 0",
                "liveQuotes": live_quotes,
                "format": "file",
                "fill": "none",
            })
            out_path = Path(exported["file"]["path"])
            assert out_path.exists()
            tbl = pq.read_table(out_path)
            assert tbl.num_rows == 120
        finally:
            await market.close()

    asyncio.run(run())


# ── 10. Official presets (CN 4 limit pools + boards grouping + crypto OI/funding) ─


def test_official_presets_cn_limit_pools_and_crypto(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            _register_stock(market, "CN", "000001.SZ", "Ping An", "CNY")
            _register_stock(market, "CN", "000002.SZ", "Vanke", "CNY")
            _register_stock(market, "CN", "600519.SH", "Moutai", "CNY")
            _register_stock(market, "CN", "300750.SZ", "CATL", "CNY")
            _register_stock(market, "CN", "002001.SZ", "NHU", "CNY")
            _register_stock(market, "CN", "600036.SH", "CMB", "CNY")

            market.screener.set_pool_snapshot(
                "limit_up",
                [
                    {"code": "000001", "name": "Ping An", "last": 12.10, "pct": 10.0, "boards": 3, "industry": "银行"},
                    {"code": "000002", "name": "Vanke", "last": 9.90, "pct": 10.0, "boards": 1, "industry": "房地产开发"},
                    {"code": "600519", "name": "Moutai", "last": 1650.0, "pct": 10.0, "boards": 3, "industry": "酿酒行业"},
                ],
            )
            market.screener.set_pool_snapshot(
                "broken",
                [{"code": "300750", "name": "CATL", "last": 210.0, "pct": 5.2, "breaks": 2}],
            )
            market.screener.set_pool_snapshot(
                "limit_down",
                [{"code": "002001", "name": "NHU", "last": 18.0, "pct": -10.0}],
            )
            market.screener.set_pool_snapshot(
                "yesterday_limit_up",
                [{"code": "600036", "name": "CMB", "last": 39.5, "pct": 2.1, "yboards": 2}],
            )

            res_zt = await market.screener.run({"mode": "conditions", "presetId": "preset:cn_limit_up", "fill": "none"})
            assert res_zt["total"] == 3
            assert res_zt["groupBy"] == "boards"
            boards_seq = [r["boards"] for r in _rows(res_zt)]
            assert boards_seq == [3, 3, 1]

            res_zb = await market.screener.run({"mode": "conditions", "presetId": "preset:cn_broken_limit", "fill": "none"})
            assert res_zb["total"] == 1
            res_dt = await market.screener.run({"mode": "conditions", "presetId": "preset:cn_limit_down", "fill": "none"})
            assert res_dt["total"] == 1
            res_yz = await market.screener.run({"mode": "conditions", "presetId": "preset:cn_yesterday_limit_up", "fill": "none"})
            assert res_yz["total"] == 1

            iid_btc = _register_perp(market, "binance", "BTCUSDT", "BTC")
            res_fund = await market.screener.run({
                "mode": "formula",
                "presetId": "preset:crypto_highest_funding",
                "liveQuotes": {
                    iid_btc: {
                        "price": 95000.0,
                        "prevClose": 92000.0,
                        "changePct": 3.26,
                        "volume": 50_000.0,
                        "turnover": 4_750_000_000.0,
                        "funding8h": 0.00015,
                        "oi": 12_500_000_000.0,
                        "time": int(datetime.now(UTC).timestamp()) * NS,
                    }
                },
                "fill": "none",
            })
            assert res_fund["total"] == 1
            row_f = _rows(res_fund)[0]
            assert row_f["funding_8h"] == pytest.approx(0.00015, abs=1e-8)
            assert row_f["funding_annual"] == pytest.approx(0.00015 * 3 * 365, abs=1e-6)
        finally:
            await market.close()

    asyncio.run(run())


def test_screener_bar_cache_isolation_and_between_null_guard(tmp_path: Path):
    from modules.market.backend.screener_parts.bar_loader import (
        _DEFAULT_PROJ_COLS,
        load_bars_duckdb,
    )

    for bad_cond in ({"field": "close", "op": ">"}, {"field": "close", "op": "between", "lo": 10}):
        with pytest.raises(ContractError) as exc_c:
            condition_to_formula(bad_cond)
        assert exc_c.value.code == "invalid_input"

    ctx = _EvalContext(
        instrument_ids=["i1"], symbols=["AAPL"], names=["Apple"], venues=["US"], industries=["Tech"],
        raw_cols={"close": np.asarray([[10.0]])}, adj_cols={"close": np.asarray([[10.0]])},
        lengths=np.asarray([1], dtype=np.int32), financials={}, snapshots={}, text_cols={},
    )
    for bad_formula in ("close.between(None, 20)", "close > None"):
        tree, _ = analyze_formula(bad_formula)
        with pytest.raises(ContractError) as exc:
            _eval_formula_ast(tree, ctx)
        assert exc.value.code == "invalid_input"

    async def scenario():
        m = Market(None, tmp_path / "m_bar_iso", sources=[])
        try:
            key = ((("i1",), m.identity.revision), m.screener._file_sig([]), 5, 1_000_000, False, False, _DEFAULT_PROJ_COLS)
            m.screener._bar_cache[key] = (
                {"close": np.asarray([[100.0]])}, {"close": np.asarray([[100.0]])},
                np.asarray([1], dtype=np.int32), np.asarray([100], dtype=np.int64), np.asarray([200], dtype=np.int64),
            )
            r1, a1, *_ = load_bars_duckdb(m.screener, [], ["i1"], {"i1": 0}, ["none"], 5, 1_000_000, False)
            r1["close"], r1["poc"], a1["close"] = np.asarray([[999.0]]), np.asarray([[888.0]]), np.asarray([[999.0]])
            r2, a2, *_ = load_bars_duckdb(m.screener, [], ["i1"], {"i1": 0}, ["none"], 5, 1_000_000, False)
            assert r2["close"][0, 0] == pytest.approx(100.0) and "poc" not in r2 and a2["close"][0, 0] == pytest.approx(100.0)
        finally:
            await m.close()

    asyncio.run(scenario())


def test_screener_live_snapshots_not_shadowed_by_nan_financials(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            id_btc = m.identity.upsert_contracts("binance", [{"venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "venueSymbol": "BTCUSDT", "name": "Bitcoin", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True}])[0]
            id_eth = m.identity.upsert_contracts("binance", [{"venueId": "binance", "symbol": "ETH/USDT", "displaySymbol": "ETH/USDT", "venueSymbol": "ETHUSDT", "name": "Ethereum", "base": "ETH", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True}])[0]
            assert not m.merged.financials_path.exists()

            res_cap = await m.screener.run({"presetId": "preset:crypto_market_cap", "mode": "formula", "fill": "none", "liveQuotes": {
                id_btc: {"price": 90_000.0, "changePct": 2.5, "volume": 1000.0, "turnover": 9e7, "marketCap": 1.8e12},
                id_eth: {"price": 3_000.0, "changePct": 1.5, "volume": 5000.0, "turnover": 1.5e7, "marketCap": 3.6e11},
            }}, None)
            rows_cap = _rows(res_cap)
            assert [r["instrumentId"] for r in rows_cap] == [id_btc, id_eth]
            assert [r["market_cap"] for r in rows_cap] == [pytest.approx(1.8e12), pytest.approx(3.6e11)]

            res_sort = await m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "crypto"}, "formula": "pct > 0", "sortBy": "market_cap", "sortDir": "asc", "fill": "none", "liveQuotes": {
                id_btc: {"price": 90_000.0, "changePct": 2.5, "marketCap": 1.8e12},
                id_eth: {"price": 3_000.0, "changePct": 1.5, "marketCap": 3.6e11},
            }}, None)
            rows_sort = _rows(res_sort)
            assert [r["instrumentId"] for r in rows_sort] == [id_eth, id_btc]

            id_a = m.identity.upsert_listings("US", [
                {"code": "VALA", "name": "Value A", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"},
                {"code": "EXPZ", "name": "Expensive Z", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"},
            ], source="test")
            res_val = await m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "US"}, "formula": "pe < 20 and pb < 3 and market_cap > 1000000000", "sortBy": "pe", "sortDir": "asc", "fill": "none", "liveQuotes": {
                "VALA": {"price": 50.0, "pe": 12.5, "pb": 1.8, "marketCap": 5e9},
                "EXPZ": {"price": 200.0, "pe": 45.0, "pb": 8.0, "marketCap": 2e10},
            }}, None)
            rows_val = _rows(res_val)
            assert len(rows_val) == 1 and rows_val[0]["instrumentId"] == id_a[0] and rows_val[0]["pe"] == pytest.approx(12.5) and rows_val[0]["pb"] == pytest.approx(1.8)

            # Historical asOf blanks live-only `pe` (no live-quote lookahead) and computes canonical `pe_ttm` from PIT financials + shares + historical price
            known_t = int(datetime(2025, 4, 1, tzinfo=UTC).timestamp()) * NS
            period_t = int(datetime(2025, 3, 31, tzinfo=UTC).timestamp()) * NS
            bar_t = int(datetime(2025, 4, 30, tzinfo=UTC).timestamp()) * NS
            _write_daily(m, id_a[0], {
                "time": np.asarray([bar_t], dtype=np.int64),
                "close_time": np.asarray([bar_t + DAY_NS - 1], dtype=np.int64),
                "open": np.asarray([40.0]),
                "high": np.asarray([40.0]),
                "low": np.asarray([40.0]),
                "close": np.asarray([40.0]),
                "volume": np.asarray([1000.0]),
                "turnover": np.asarray([40000.0]),
            })
            m.research.write_financials(
                id_a[0],
                {"source": "sec", "pointInTime": True, "filingDateMode": "strict", "rows": [{"periodEnd": period_t, "periodKind": "TTM", "knownAt": known_t, "metric": "net_income_ttm", "value": 5_000_000.0, "currency": "USD", "scope": "standard"}]},
                source="sec",
            )
            m.research.write_shares(
                id_a[0],
                {"source": "sec", "pointInTime": True, "rows": [{"date": period_t, "shares": 1_000_000.0, "kind": "outstanding", "knownAt": known_t}]},
                source="sec",
            )
            m.merged.rebuild()
            res_live_leak = await m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "US"}, "formula": "pe < 40", "asOf": "2025-05-01", "fill": "none", "liveQuotes": {"VALA": {"price": 50.0, "pe": 30.0}}}, None)
            assert res_live_leak["total"] == 0
            res_hist = await m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "US"}, "formula": "pe_ttm < 10", "asOf": "2025-05-01", "fill": "none", "liveQuotes": {"VALA": {"price": 50.0, "pe": 30.0}}}, None)
            assert len(res_hist["rows"]) == 1 and _rows(res_hist)[0]["pe_ttm"] == pytest.approx(8.0)
        finally:
            await m.close()

    asyncio.run(run())


def test_screens_normalize_scope_roundtrip_and_validation(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            ws = "ws-r2-scope"
            sc_cn = (await m.screens.write_action({"operation": {"op": "save", "name": "CN Limit Up Copy", "mode": "formula", "scope": {"kind": "market", "market": "CN", "pool": "limit_up", "includeInactive": True}, "timeframe": "1d", "formula": "is_limit_up == True"}}, ws))["screen"]
            assert (await m.screens.read_action({"view": "one", "screenId": sc_cn["id"]}, ws))["screen"]["scope"] == {"kind": "market", "market": "CN", "pool": "limit_up", "includeInactive": True}

            sc_cr = (await m.screens.write_action({"operation": {"op": "save", "name": "Binance Perp OI", "mode": "formula", "scope": {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "swap"}, "timeframe": "1d", "formula": "oi > 0"}}, ws))["screen"]
            assert (await m.screens.read_action({"view": "one", "screenId": sc_cr["id"]}, ws))["screen"]["scope"] == {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "swap"}

            for bad_scope in ({"kind": "market", "market": "CN", "pool": "nonexistent_pool"}, {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "bogus"}):
                with pytest.raises(ContractError) as exc:
                    await m.screens.write_action({"operation": {"op": "save", "name": "Bad", "mode": "formula", "scope": bad_scope, "timeframe": "1d", "formula": "pct > 0"}}, ws)
                assert exc.value.code == "invalid_input"
        finally:
            await m.close()

    asyncio.run(run())


def test_screener_equity_spot_crypto_isolation_tokenized_st_and_nan_bool(tmp_path: Path):
    # NaN booleanization & NaN != 0 must both evaluate to False while string != works
    assert _to_bool_mask(np.asarray([np.nan, 0.0, 1.0, -2.5, np.inf], dtype=np.float64)).tolist() == [False, False, True, True, False]
    ctx = _EvalContext(
        instrument_ids=["i1", "i2", "i3"], symbols=["A", "B", "C"], names=["A", "B", "C"], venues=["US", "US", "US"], industries=["", "", ""],
        raw_cols={"close": np.asarray([[np.nan], [0.0], [5.0]])}, adj_cols={"close": np.asarray([[np.nan], [0.0], [5.0]])},
        lengths=np.asarray([1, 1, 1], dtype=np.int32), financials={}, snapshots={"pct": np.asarray([np.nan, 0.0, 2.5])},
        text_cols={"assetClass": np.asarray(["equity", "warrant", "equity"], dtype=object)},
    )
    assert _eval_formula_ast(analyze_formula("pct != 0")[0], ctx).tolist() == [False, False, True]
    assert _eval_formula_ast(analyze_formula("assetClass != 'warrant'")[0], ctx).tolist() == [True, False, True]

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            id_aapl = m.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple Inc", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}], source="test")[0]
            id_bn = m.identity.upsert_contracts("binance", [{"venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "venueSymbol": "BTCUSDT", "name": "BTC", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True}])[0]
            id_okx = m.identity.upsert_contracts("okx", [{"venueId": "okx", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "venueSymbol": "BTC-USDT", "name": "BTC", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True}])[0]
            id_tok = m.identity.upsert_contracts("bitget", [{"venueId": "bitget", "symbol": "RANT/USDT", "displaySymbol": "RANT/USDT", "venueSymbol": "RANTUSDT", "name": "RANT", "base": "RANT", "quote": "USDT", "marketType": "spot", "assetClass": "tokenized_equity", "calendarId": "24_7", "active": True}])[0]

            # Equity spot matches bare symbol while crypto stays isolated per-exchange; tokenized_equity excluded from crypto scope
            recs = [m.identity.record(id_aapl), m.identity.record(id_bn), m.identity.record(id_okx)]
            empty_cols = {c: np.empty((3, 0), dtype=np.float64) for c in ("open", "high", "low", "close", "volume", "turnover")}
            snap, _ = m.screener._build_snapshots(recs, [r["symbol"] for r in recs], [r["name"] for r in recs], [r["venueId"] for r in recs], ["", "", ""], empty_cols, np.zeros(3, dtype=np.int32), None, {"AAPL": {"price": 225.5, "changePct": 1.8}, "BTC/USDT": {"price": 99999.0}, "binance:BTC/USDT": {"price": 88000.0}})
            assert snap["last"][0] == pytest.approx(225.5) and snap["last"][1] == pytest.approx(88000.0) and np.isnan(snap["last"][2])
            assert id_tok not in {r["instrumentId"] for r in await m.screener._resolve_scope({"kind": "market", "market": "crypto"}, None)}

            # ST regex does not match 'EASTMONEY'
            today_0 = (now_ns() // DAY_NS) * DAY_NS
            for code, name, closes in (("300059.SZ", "EASTMONEY", [20.0, 21.0]), ("600001.SH", "*ST示例", [5.0, 5.25])):
                iid = m.identity.upsert_listings("CN", [{"code": code, "name": name, "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test")[0]
                t_arr = np.asarray([today_0 - 2 * DAY_NS, today_0 - DAY_NS], dtype=np.int64)
                c_arr = np.asarray(closes)
                m.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), {"time": t_arr, "close_time": t_arr + DAY_NS, "open": c_arr, "high": c_arr, "low": c_arr, "close": c_arr, "volume": np.full(2, 1e6)}, source="test", fetched=[(int(t_arr[0]), int(t_arr[-1]) + DAY_NS)])
            res_st = await m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "CN"}, "formula": "st == 1", "fill": "none"}, None)
            assert {r["symbol"] for r in _rows(res_st)} == {"600001.SH"}

            # Single-venue crypto without marketType fetches BOTH spot & swap
            seen_calls: list[tuple[str | None, str | None]] = []

            async def fake_snapshot(scope, pool_name, records, live_quotes, *, force=False):
                ven, mt = scope.get("venue"), scope.get("marketType")
                seen_calls.append((ven, mt))
                sym = "BTC/USDT" if mt == "spot" else "BTC/USDT:USDT"
                rec = {"instrumentId": f"live-{ven}-{mt}", "symbol": sym, "name": sym, "venueId": ven, "identityVersion": 1, "assetClass": "crypto", "marketType": mt, "calendarId": "24_7"}
                return [rec], {rec["instrumentId"]: {"price": 90000.0, "changePct": 1.2}}

            m.board.screener_live_snapshot = fake_snapshot  # type: ignore[method-assign]
            res_both = await m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "crypto", "venue": "bybit"}, "formula": "pct > 0", "fill": "none"}, None)
            assert set(seen_calls) == {("bybit", "spot"), ("bybit", "swap")} and res_both["total"] == 2
        finally:
            await m.close()

    asyncio.run(run())


def test_cn_limit_pools_case_matching_margin_idx0_and_atomic_load_cn_pool(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            today_0 = (now_ns() // DAY_NS) * DAY_NS
            ids = []
            for code, name, closes in (("000001.SZ", "平安银行", [10.0, 11.0]), ("600519.SH", "贵州茅台", [1500.0, 1650.0])):
                iid = m.identity.upsert_listings("CN", [{"code": code, "name": name, "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test")[0]
                t_arr = np.asarray([today_0 - 2 * DAY_NS, today_0 - DAY_NS], dtype=np.int64)
                c_arr = np.asarray(closes)
                m.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), {"time": t_arr, "close_time": t_arr + DAY_NS, "open": c_arr, "high": c_arr, "low": c_arr, "close": c_arr, "volume": np.full(2, 1e6)}, source="test", fetched=[(int(t_arr[0]), int(t_arr[-1]) + DAY_NS)])
                ids.append(iid)
            id0, id1 = ids
            assert any(ch.islower() for ch in id0)

            assembled = m.board.load_cn_pool("limit_up", {"data": {"pool": [
                {"c": "000001", "m": 0, "n": "平安银行", "p": 11000, "zdp": "10.0", "amount": "2000000000", "ltsz": "-", "tshare": "-", "hs": "-", "lbc": "-", "fbt": "-", "lbt": 145500, "fund": "-", "zbc": "-", "hybk": ""},
                {"c": "600519", "m": 1, "n": "贵州茅台", "p": 1650000, "zdp": 10.0, "amount": 5e9, "lbc": 2, "hybk": "酿酒"},
            ]}})
            assert len(assembled) == 2 and assembled[0]["instrumentId"] == id0 and assembled[0]["boards"] == 1 and assembled[0]["breaks"] == 0 and assembled[0]["floatCap"] is None and assembled[1]["instrumentId"] == id1

            res = await m.screener.run({"presetId": "preset:cn_limit_up", "mode": "formula", "fill": "none"}, None)
            assert {id0, id1} <= {r["instrumentId"] for r in _rows(res)}

            # Margin overlay on index 0 must not be skipped by `0 or None`
            m.screener.set_margin_snapshot([{"code": "000001.SZ", "name": "平安银行", "financingBalance": 5e9, "financingNetBuy": 1.25e8}])
            res_m = await m.screener.run({"mode": "formula", "scope": {"kind": "market", "market": "CN"}, "formula": "financing_net_buy > 100000000", "fill": "none"}, None)
            assert any(r["instrumentId"] == id0 for r in _rows(res_m))
        finally:
            await m.close()

    asyncio.run(run())
