"""Deterministic unit tests for Market Wave 0 prep items:
1. Top-level timezone/dayStart on instruments.terms, A-share zero date-label shift,
   vectorized _session_material parity (US/CN/HK), A-share price limits & HK dynamic tick,
   stale simulated-share limitation removal, strict Pydantic validation.
2. Persisted per-market identity_revision across all 7 structural mapping write paths
   vs non-increment on upsert_listings / upsert_contracts, and independent surfacing in
   research coverage/meta (CoverageItem1) without max(doc_rev, id_rev) masking.
3. Baostock daily & minute amount/turnover parsing (including r[7] in _minutes).
4. Tushare amount (thousand-CNY -> CNY, amount * 1000) parsing & unchanged CN free daily routing.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from modules.market.backend import bars, calendars, terms
from modules.market.backend.app import Market
from modules.market.backend.common import NS
from modules.market.backend.identity import IdentityStore
from modules.market.backend.models.actions import StockExecutionMaterial
from modules.market.backend.models.materials import CoverageItem1, ResearchReadOutput
from modules.market.backend.public_results import InstrumentTerms
from modules.market.backend.sources import baostock as baostock_mod
from modules.market.backend.sources import tushare as tushare_mod
from modules.market.backend.sources.base import Target
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, ohlcv_series
from vocabulary.trading_day import trading_day_iso

# ── 1. Top-level timezone/dayStart & A-share zero date-label shift ───────────


def test_terms_top_level_timezone_daystart_and_ashare_zero_shift(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path / "m", sources=[])
        await market.start(load_catalogs=False)
        try:
            cn_id = market.identity.upsert_listings(
                "CN",
                [{"code": "000001.SZ", "name": "Ping An Bank", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
                source="baostock",
            )[0]
            us_id = market.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple Inc.", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="yfinance",
            )[0]
            hk_id = market.identity.upsert_listings(
                "HK",
                [{"code": "00700.HK", "name": "Tencent", "assetClass": "equity", "currency": "HKD", "calendarId": "XHKG"}],
                source="hkex",
            )[0]
            market.terms.board_lots.write(
                "HK",
                {"date": "2026-01-01", "listings": {"00700.HK": {"size": 100, "stampDuty": True, "spreadTable": "01"}}},
            )
            btc_id = market.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": "BTC/USDT",
                    "displaySymbol": "BTCUSDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "base": "BTC",
                    "quote": "USDT",
                    "contractOrientation": "none",
                    "calendarId": "24_7",
                    "adjustmentEligible": False,
                }],
            )[0]
            xau_id = market.identity.find_code("FX", "XAUUSD")
            xag_id = market.identity.find_code("FX", "XAGUSD")
            assert xau_id is not None and xag_id is not None

            # Seed A-share daily bars for 2024-01-02..2024-01-04 (local midnights in Asia/Shanghai -> UTC previous day 16:00Z).
            cn_days = np.asarray(["2024-01-02", "2024-01-03", "2024-01-04"], dtype="datetime64[D]")
            cn_opens, cn_closes = calendars.daily_times("XSHG", cn_days)
            cn_rec = market.identity.record(cn_id)
            assert cn_rec is not None
            market.store.write(
                SeriesKey(cn_id, "ohlcv", "last", "regular", "1d"),
                {
                    "time": cn_opens,
                    "close_time": cn_closes,
                    "open": np.asarray([9.39, 9.20, 9.18]),
                    "high": np.asarray([9.42, 9.25, 9.22]),
                    "low": np.asarray([9.21, 9.15, 9.10]),
                    "close": np.asarray([9.21, 9.20, 9.15]),
                    "volume": np.asarray([100000.0, 120000.0, 110000.0]),
                },
                fetched=[(int(cn_opens[0]), int(cn_closes[-1]))],
                source="sina",
            )
            market.actions.documents.write(
                cn_id,
                {"source": "baostock", "revision": 1, "spans": [(int(cn_opens[0]), int(cn_closes[-1]))], "rows": []},
            )
            market.research.documents["st"].write(
                cn_id,
                {
                    "source": "baostock",
                    "fetchedAt": int(cn_closes[-1]),
                    "revision": 1,
                    "parts": ["2024..2024"],
                    "rows": [{"date": str(int(t)), "isST": False, "knownAt": str(int(t))} for t in cn_opens],
                },
            )

            # Check public terms action + strict Pydantic validation across all asset classes.
            public_res = await market.public.terms({"symbols": [cn_id, us_id, hk_id, xau_id, xag_id, btc_id]})
            by_id = {item["instrumentId"]: InstrumentTerms.model_validate(item) for item in public_res["items"]}

            assert (by_id[cn_id].timezone, by_id[cn_id].dayStart) == ("Asia/Shanghai", "00:00")
            assert by_id[cn_id].stock is not None
            assert (by_id[cn_id].stock.timezone, by_id[cn_id].stock.dayStart) == ("Asia/Shanghai", "00:00")
            assert not any("simulated share" in text for text in by_id[cn_id].stock.limitations)

            assert (by_id[us_id].timezone, by_id[us_id].dayStart) == ("America/New_York", "00:00")
            assert by_id[us_id].stock is not None
            assert not any("simulated share" in text for text in by_id[us_id].stock.limitations)

            assert (by_id[hk_id].timezone, by_id[hk_id].dayStart) == ("Asia/Hong_Kong", "00:00")
            assert by_id[hk_id].stock is not None and by_id[hk_id].stock.spreadTable == "01"

            assert (by_id[xau_id].timezone, by_id[xau_id].dayStart) == ("America/New_York", "17:00")
            assert (by_id[xag_id].timezone, by_id[xag_id].dayStart) == ("America/New_York", "17:00")
            assert (by_id[btc_id].timezone, by_id[btc_id].dayStart) == ("UTC", "00:00")

            # Verify A-share trading day labels have ZERO -1 day shift when computed from top-level timezone/dayStart.
            windowed = await market.public.terms({
                "symbols": [cn_id],
                "start": "2024-01-02",
                "end": "2024-01-04",
            })
            cn_term = InstrumentTerms.model_validate(windowed["items"][0])
            assert cn_term.stock is not None and len(cn_term.stock.sessions) == 3
            session_dates = [str(s.sessionDate) for s in cn_term.stock.sessions]
            label_dates = [
                trading_day_iso(int(t), cn_term.timezone or "UTC", cn_term.dayStart, unit="ns")
                for t in cn_opens
            ]
            assert session_dates == ["2024-01-02", "2024-01-03", "2024-01-04"]
            assert label_dates == session_dates
            # Session openAt is 09:30 CST (01:30 UTC), closeAt is 15:00 CST (07:00 UTC)
            assert cn_term.stock.sessions[0].openAt == "2024-01-02T01:30:00Z"
            assert cn_term.stock.sessions[0].closeAt == "2024-01-02T07:00:00Z"
            # Day 2 (2024-01-03) mainboard 10% limit around prev close 9.21 -> 8.29 / 10.13
            assert cn_term.stock.sessions[1].rawReference == "9.21"
            assert (cn_term.stock.sessions[1].rawLower, cn_term.stock.sessions[1].rawUpper) == ("8.29", "10.13")
        finally:
            await market.close()

    asyncio.run(run())


# ── 2. Vectorized tick_vec, cn_price_limits_vec & _session_material parity ───


def test_tick_vec_and_cn_price_limits_vec_exact_parity():
    # US + HK Part A (3 phases), Part B, Part D (before/after 2020-06-01)
    prices = np.asarray([0.12, 0.25, 0.30, 0.50, 0.9999, 1.0, 5.0, 10.0, 15.0, 20.0, 35.0, 50.0, 120.0, 600.0, 1500.0, 12000.0])
    hk_days_str = [
        "2020-05-15", "2020-06-01", "2024-03-01", "2025-08-01",
        "2025-08-04", "2025-09-10", "2026-08-02", "2026-08-03",
        "2026-08-10", "2025-08-04", "2025-08-05", "2026-08-04",
        "2020-05-01", "2020-06-05", "2025-08-04", "2026-08-10",
    ]
    hk_days = np.asarray(hk_days_str, dtype="datetime64[D]")

    us_f, us_s = terms.tick_vec("US", prices, hk_days)
    for idx, (p, d) in enumerate(zip(prices.tolist(), hk_days_str, strict=True)):
        expected = terms.tick("US", p, d)
        assert us_s[idx] == str(expected)
        assert us_f[idx] == pytest.approx(float(expected))

    for spread in ("01", "03", "05"):
        hk_f, hk_s = terms.tick_vec("HK", prices, hk_days, spread)
        for idx, (p, d) in enumerate(zip(prices.tolist(), hk_days_str, strict=True)):
            expected = terms.tick("HK", p, d, spread)
            assert hk_s[idx] == str(expected), (spread, p, d)
            assert hk_f[idx] == pytest.approx(float(expected))

    # CN price limits across all boards, ST transitions, IPO days, reform dates, and exceeded range
    cases = [
        ("600000.SH", "equity", "0.01", "2023-04-10", "浦发银行",
         ["2023-04-10", "2023-04-11", "2023-04-17", "2025-05-01", "2026-07-03", "2026-07-06", "2026-07-07", "2026-07-08"],
         {"2023-04-17": False, "2025-05-01": False, "2026-07-03": True, "2026-07-06": True, "2026-07-07": None, "2026-07-08": False},
         [10.00, 10.15, 10.15, 10.15, 10.00, 10.00, 10.00, 10.00],
         [11.00, 10.50, 10.50, 11.17, 10.50, 11.00, 10.50, 15.00],  # last day exceeds 10% limit
         [9.50, 9.80, 9.80, 9.14, 9.50, 9.00, 9.50, 9.50],
         [1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0],
         [0, 1, 5, 500, 700, 701, 702, 703]),
        ("300750.SZ", "equity", "0.01", "2018-06-11", "宁德时代",
         ["2020-08-20", "2020-08-21", "2020-08-24", "2020-08-25"],
         {"2020-08-20": False, "2020-08-21": True, "2020-08-24": True},
         [100.00, 100.00, 100.00, 100.00],
         [105.00, 104.00, 119.00, 118.00],
         [95.00, 96.00, 82.00, 85.00],
         [1.0, 1.0, 0.99, 1.0],
         [500, 501, 502, 503]),
        ("688981.SH", "equity", "0.01", "2020-07-16", "中芯国际",
         ["2020-07-16", "2020-07-17", "2020-07-23"],
         {},
         [80.00, 82.00, 80.00],
         [90.00, 85.00, 95.00],
         [75.00, 78.00, 70.00],
         [1.0, 1.0, 1.0],
         [0, 1, 5]),
        ("920000.BJ", "equity", "0.01", "2024-05-01", "北交测试",
         ["2024-05-01", "2024-05-02", "2024-05-03"],
         {},
         [10.00, 10.00, 10.50],
         [14.00, 12.00, 13.00],
         [9.00, 8.00, 8.50],
         [1.0, 1.0, 1.0],
         [0, 1, 2]),
        ("159915.SZ", "fund", "0.001", "2011-12-09", "创业板ETF",
         ["2020-08-20", "2020-08-21", "2020-08-24"],
         {},
         [2.500, 2.505, 2.500],
         [2.600, 2.600, 2.950],
         [2.400, 2.400, 2.100],
         [1.0, 1.0, 1.0],
         [2000, 2001, 2002]),
    ]
    for code, asset_class, inc_s, listed_date, name, day_strs, st_map, closes, highs, lows, steps, dsl in cases:
        days_d = np.asarray(day_strs, dtype="datetime64[D]")
        ref_v, lo_v, hi_v, _rt, _lt, _ht, _ec, ev_v = terms.cn_price_limits_vec(
            code, asset_class, days_d, day_strs,
            np.asarray(closes, dtype=np.float64),
            np.asarray(highs, dtype=np.float64),
            np.asarray(lows, dtype=np.float64),
            np.asarray(steps, dtype=np.float64),
            inc_s, st_map,
            listed_date=listed_date,
            days_since_listing=np.asarray(dsl, dtype=np.int64),
            name=name,
        )
        inc_dec = Decimal(inc_s)
        for i, day in enumerate(day_strs):
            ref_dec = None
            if i > 0:
                ref_dec = Decimal(terms._price(closes[i - 1] * steps[i])).quantize(inc_dec, rounding=terms.ROUND_HALF_UP)
            exp_lo, exp_hi, exp_ev = terms.cn_price_limits(
                code, asset_class, day, ref_dec, inc_dec, st_map.get(day),
                listed_date=listed_date,
                trading_days_since_listing=dsl[i],
                raw_high=Decimal(terms._price(highs[i])),
                raw_low=Decimal(terms._price(lows[i])),
                name=name,
            )
            assert ref_v[i] == (None if ref_dec is None else str(ref_dec)), (code, day)
            assert lo_v[i] == (None if exp_lo is None else str(exp_lo)), (code, day)
            assert hi_v[i] == (None if exp_hi is None else str(exp_hi)), (code, day)
            assert ev_v[i] == exp_ev, (code, day)


def test_session_material_vectorized_parity_us_cn_hk():
    # US split_dividend with split + dividend
    us_days = np.asarray(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"], dtype="datetime64[D]")
    us_o, us_c = calendars.daily_times("XNYS", us_days)
    us_raw = {
        "time": us_o,
        "close_time": us_c,
        "open": np.asarray([200.0, 202.0, 101.0, 102.0]),
        "high": np.asarray([204.0, 205.0, 103.0, 104.0]),
        "low": np.asarray([198.0, 200.0, 100.0, 101.0]),
        "close": np.asarray([202.0, 204.0, 102.0, 103.0]),
        "volume": np.asarray([1000.0, 1100.0, 2200.0, 2100.0]),
    }
    ev_t = np.asarray([us_o[2]], dtype=np.int64)
    ev_r = np.asarray([2.0], dtype=np.float64)
    ev_d = np.asarray([0.99], dtype=np.float64)
    us_adj = bars.adjust(us_raw, ev_t, ev_r, ev_d, "split_dividend", "latest")
    us_rec = {
        "instrumentId": "vi2_" + "1" * 32,
        "identityVersion": 2,
        "venueId": "US",
        "symbol": "AAPL",
        "displaySymbol": "AAPL",
        "marketType": "spot",
        "assetClass": "equity",
        "contractOrientation": "none",
        "calendarId": "XNYS",
        "adjustmentEligible": True,
        "currency": "USD",
        "active": True,
    }
    us_series = ohlcv_series(MarketInstrument.from_wire(us_rec), "1d", adjustment="split_dividend")
    mat = terms.Terms._session_material(
        us_rec, us_series, terms.static_terms(us_rec), us_raw, us_adj, ev_t, ev_r, ev_d, [], {"source": "test"}, 1
    )
    validated = StockExecutionMaterial.model_validate(mat)
    assert len(validated.sessions) == 4
    # First 2 sessions scaled by 0.99 / 2.0 = 0.495; last 2 unadjusted (scale=1)
    assert validated.sessions[0].priceMap.scale == "0.495"
    assert validated.sessions[0].rawPriceIncrement == "0.01"
    assert validated.sessions[0].priceIncrement == "0.00495"
    assert validated.sessions[2].priceMap.scale == "1"
    assert validated.sessions[2].priceMap.maxError == "0"
    assert validated.sessions[2].rawOHLC == validated.sessions[2].adjustedOHLC

    # Mutating a single close changes sourceVersion and materialVersion
    us_raw2 = {**us_raw, "close": us_raw["close"].copy()}
    us_raw2["close"][3] = 104.5
    us_adj2 = bars.adjust(us_raw2, ev_t, ev_r, ev_d, "split_dividend", "latest")
    mat2 = terms.Terms._session_material(
        us_rec, us_series, terms.static_terms(us_rec), us_raw2, us_adj2, ev_t, ev_r, ev_d, [], {"source": "test"}, 1
    )
    assert mat2["sourceVersion"] != mat["sourceVersion"]
    assert mat2["materialVersion"] != mat["materialVersion"]

    # HK dynamic tick spread across Phase 1 (2025-08-04) and Phase 2 (2026-08-03)
    hk_days = np.asarray(["2025-08-01", "2025-08-04", "2026-08-03"], dtype="datetime64[D]")
    hk_o, hk_c = calendars.daily_times("XHKG", hk_days)
    hk_raw = {
        "time": hk_o,
        "close_time": hk_c,
        "open": np.asarray([15.0, 15.0, 5.0]),
        "high": np.asarray([16.0, 16.0, 6.0]),
        "low": np.asarray([14.5, 14.5, 4.8]),
        "close": np.asarray([15.5, 15.5, 5.2]),
        "volume": np.asarray([5000.0, 6000.0, 7000.0]),
    }
    hk_rec = {
        "instrumentId": "vi2_" + "2" * 32,
        "identityVersion": 2,
        "venueId": "HK",
        "symbol": "00700.HK",
        "displaySymbol": "00700.HK",
        "marketType": "spot",
        "assetClass": "equity",
        "contractOrientation": "none",
        "calendarId": "XHKG",
        "adjustmentEligible": True,
        "currency": "HKD",
        "active": True,
    }
    hk_stock = terms.hk_terms(hk_rec, {"size": 100, "stampDuty": True, "spreadTable": "01"}, "2026-01-01")
    hk_series = ohlcv_series(MarketInstrument.from_wire(hk_rec), "1d", adjustment="raw")
    hk_mat = terms.Terms._session_material(
        hk_rec, hk_series, hk_stock, hk_raw, hk_raw,
        np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64),
        [], {"source": "test"}, 1, hk_spread="01",
    )
    hk_val = StockExecutionMaterial.model_validate(hk_mat)
    assert [s.rawPriceIncrement for s in hk_val.sessions] == ["0.02", "0.01", "0.005"]

    # Pre-1970 listedFrom (negative epoch ns on Windows) & CN adjusted path + NaN guard in cn_price_limits_vec
    cn_days = np.asarray(["2024-01-02", "2024-01-03", "2024-01-04"], dtype="datetime64[D]")
    cn_o, cn_c = calendars.daily_times("XSHG", cn_days)
    cn_raw = {
        "time": cn_o,
        "close_time": cn_c,
        "open": np.asarray([10.0, 10.2, 5.1]),
        "high": np.asarray([10.5, 10.6, 5.4]),
        "low": np.asarray([9.9, 10.0, 5.0]),
        "close": np.asarray([10.2, 10.4, 5.2]),
        "volume": np.asarray([10000.0, 11000.0, 22000.0]),
    }
    cn_ev_t = np.asarray([cn_o[2]], dtype=np.int64)
    cn_ev_r = np.asarray([2.0], dtype=np.float64)
    cn_ev_d = np.asarray([1.0], dtype=np.float64)
    cn_adj = bars.adjust(cn_raw, cn_ev_t, cn_ev_r, cn_ev_d, "split_dividend", "latest")
    cn_rec = {
        "instrumentId": "vi2_" + "3" * 32,
        "identityVersion": 2,
        "venueId": "CN",
        "symbol": "600000.SH",
        "displaySymbol": "600000.SH",
        "marketType": "spot",
        "assetClass": "equity",
        "contractOrientation": "none",
        "calendarId": "XSHG",
        "adjustmentEligible": True,
        "currency": "CNY",
        "listedFrom": str(int(datetime(1999, 11, 10, tzinfo=UTC).timestamp()) * NS),
        "active": True,
    }
    cn_series = ohlcv_series(MarketInstrument.from_wire(cn_rec), "1d", adjustment="split_dividend")
    cn_rec_pre1970 = {**cn_rec, "listedFrom": str(-365 * 86_400 * NS)}  # 1969-01-01 (negative epoch ns)
    cn_mat = terms.Terms._session_material(
        cn_rec_pre1970, cn_series, terms.static_terms(cn_rec), cn_raw, cn_adj,
        cn_ev_t, cn_ev_r, cn_ev_d, [], {"source": "test"}, 1,
        st_by_day={"2024-01-02": False, "2024-01-03": False, "2024-01-04": False},
    )
    cn_val = StockExecutionMaterial.model_validate(cn_mat)
    assert cn_val.sessions[1].rawReference == "10.20"
    assert (cn_val.sessions[1].rawLower, cn_val.sessions[1].rawUpper) == ("9.18", "11.22")
    assert (cn_val.sessions[1].lower, cn_val.sessions[1].upper) == ("4.59", "5.61")
    # Ex-split day (2024-01-04): reference is 10.4 * 0.5 = 5.20, +/-10% = 4.68 / 5.72
    assert cn_val.sessions[2].rawReference == "5.20"
    assert (cn_val.sessions[2].rawLower, cn_val.sessions[2].rawUpper) == ("4.68", "5.72")
    assert all(type(s) is dict for s in cn_mat["sessions"])

    # _format_prices_fast exact parity across 2-decimal, sub-cent, large, and zero prices
    sample_prices = np.asarray([0.0, 0.01, 0.1, 1.0, 10.0, 12.34, 499.99, 500.0, 10.000000005, 1234.5678])
    assert terms._format_prices_fast(sample_prices[:7]) == terms._format_floats(sample_prices[:7])
    assert terms._format_prices_fast(sample_prices) == terms._format_floats(sample_prices)

    # NaN high/low in cn_price_limits_vec must not emit RuntimeWarning or corrupt limits
    ref_s, lo_s, hi_s, *_ = terms.cn_price_limits_vec(
        "600000.SH", "equity", cn_days[:2], ["2024-01-02", "2024-01-03"],
        np.asarray([10.0, 10.2]), np.asarray([10.5, np.nan]), np.asarray([9.5, np.nan]),
        np.asarray([1.0, 1.0]), "0.01", {"2024-01-02": False, "2024-01-03": False},
    )
    assert ref_s[1] == "10.00" and (lo_s[1], hi_s[1]) == ("9.00", "11.00")


# ── 3. identity_revision: 7 structural paths vs catalog non-increment & research ─


def test_identity_revision_all_7_structural_paths_and_research_surfacing(tmp_path: Path):
    db_path = tmp_path / "identity.sqlite"
    store = IdentityStore(db_path)
    try:
        assert store.identity_revision("US") == 0
        assert store.identity_revision("CN") == 0
        assert store.identity_revision("binance") == 0

        # Routine catalog writes MUST NOT increment identity_revision.
        t_2020 = int(datetime(2020, 1, 2, tzinfo=UTC).timestamp()) * NS
        t_2021 = int(datetime(2021, 1, 4, tzinfo=UTC).timestamp()) * NS
        t_2022 = int(datetime(2022, 1, 3, tzinfo=UTC).timestamp()) * NS
        t_2019 = int(datetime(2019, 1, 2, tzinfo=UTC).timestamp()) * NS

        us_a, us_b = store.upsert_listings(
            "US",
            [
                {"code": "META", "name": "Meta Platforms", "assetClass": "equity", "codeFrom": str(t_2020), "listedFrom": str(t_2020)},
                {"code": "OLDM", "name": "Old Meta", "assetClass": "equity", "codeFrom": str(t_2020)},
            ],
            source="nasdaq",
        )
        cn_a = store.upsert_listings(
            "CN",
            [{"code": "000043.SZ", "name": "China Merchants", "assetClass": "equity", "codeFrom": str(t_2020), "listedFrom": str(t_2020)}],
            source="baostock",
        )[0]
        bn_cur = store.upsert_contracts(
            "binance",
            [{
                "venueId": "binance", "symbol": "FOO/USDT", "displaySymbol": "FOOUSDT",
                "marketType": "spot", "assetClass": "crypto", "base": "FOO", "quote": "USDT",
                "contractOrientation": "none", "calendarId": "24_7", "adjustmentEligible": False,
            }],
        )[0]
        store.set_industries({us_a: "Technology"})
        store.seed_builtin_benchmarks()
        store.seed_builtin_precious_metals()

        assert store.identity_revision("US") == 0
        assert store.identity_revision("CN") == 0
        assert store.identity_revision("binance") == 0
        assert store.identity_revision("FX") == 0

        # Path 1: merge
        store.merge(us_a, us_b)
        assert store.identity_revision("US") == 1
        assert store.identity_revision("CN") == 0
        # No-op self-merge does not bump
        store.merge(us_a, us_a)
        assert store.identity_revision("US") == 1

        # Path 2: apply_rename (only when state == "applied")
        res_unknown = store.apply_rename("US", "NOPE", "MISSING", t_2021, "alpaca")
        assert res_unknown["state"] == "unknown"
        assert store.identity_revision("US") == 1

        res_applied = store.apply_rename("US", "FB", "META", t_2022, "alpaca")
        assert res_applied["state"] == "applied"
        assert store.identity_revision("US") == 2

        # Duplicate rename returns "known" -> no bump
        res_known = store.apply_rename("US", "FB", "META", t_2022, "alpaca")
        assert res_known["state"] == "known"
        assert store.identity_revision("US") == 2

        # Path 3: set_code_periods
        store.set_code_periods(cn_a, "CN", [("000043.SZ", t_2020, t_2021), ("001914.SZ", t_2021, None)])
        assert store.identity_revision("CN") == 1
        assert store.identity_revision("US") == 2

        # Path 4: save_segments (empty cuts/retired does NOT bump; real cuts DO bump)
        store.save_segments("binance", "spot", "BTCUSDT", {"cuts": []}, None, [])
        assert store.identity_revision("binance") == 0

        store.save_segments(
            "binance",
            "spot",
            "FOOUSDT",
            {"cuts": [{"cut": str(t_2022), "retiredAt": str(t_2021)}]},
            bn_cur,
            [{
                "venueId": "binance", "symbol": "FOO/USDT", "displaySymbol": "FOOUSDT",
                "marketType": "spot", "assetClass": "crypto", "base": "FOO", "quote": "USDT",
                "contractOrientation": "none", "calendarId": "24_7", "adjustmentEligible": False,
                "retiredAt": str(t_2021), "active": False,
            }],
        )
        assert store.identity_revision("binance") == 1

        # Path 5: alias
        meta_rec = store.record(us_a)
        assert meta_rec is not None
        store.alias("vi2_" + "a" * 32, us_a, meta_rec)
        assert store.identity_revision("US") == 3

        # Path 6: adopt
        adopted_rec = {
            **meta_rec,
            "instrumentId": "vi2_" + "b" * 32,
            "symbol": "ADOPT",
            "displaySymbol": "ADOPT",
        }
        store.adopt(adopted_rec)
        assert store.identity_revision("US") == 4

        # Path 7: observe_first_bar (only bumps when start shifts earlier!)
        assert store.observe_first_bar(us_a, t_2022) is False
        assert store.identity_revision("US") == 4
        assert store.observe_first_bar(us_a, t_2019) is True
        assert store.identity_revision("US") == 5
        # Observing the same or later time again does not bump
        assert store.observe_first_bar(us_a, t_2019) is False
        assert store.identity_revision("US") == 5
    finally:
        store.close()

    # Persistence across restart
    reopened = IdentityStore(db_path)
    try:
        assert reopened.identity_revision("US") == 5
        assert reopened.identity_revision("CN") == 1
        assert reopened.identity_revision("binance") == 1
    finally:
        reopened.close()

    # Verify research material returns surface identityRevision independently (no max(doc_rev, id_rev) masking)
    async def run_research():
        market = Market(None, tmp_path / "m_res", sources=[])
        try:
            idx_id = market.identity.upsert_listings(
                "US",
                [{"code": "^GSPC", "name": "S&P 500", "assetClass": "index", "calendarId": "XNYS"}],
                source="test",
            )[0]
            s1, s2 = market.identity.upsert_listings(
                "US",
                [
                    {"code": "AAA", "name": "Alpha", "assetClass": "equity", "calendarId": "XNYS"},
                    {"code": "BBB", "name": "Beta", "assetClass": "equity", "calendarId": "XNYS"},
                ],
                source="test",
            )
            t0 = int(datetime(2024, 1, 2, tzinfo=UTC).timestamp()) * NS
            # Set doc revision = 10 while identity_revision = 0 -> identity_revision move 0 -> 1 MUST NOT be masked!
            market.research.documents["members"].write(
                idx_id,
                {
                    "source": "sp500_history",
                    "fetchedAt": t0,
                    "revision": 10,
                    "rows": [{"code": "AAA", "from": str(t0), "until": None, "knownAt": str(t0)}],
                },
            )
            r0 = await market.research.read({"kind": "members", "index": {"instrumentId": idx_id}, "fill": "none"})
            validated0 = ResearchReadOutput.model_validate({k: v for k, v in r0.items() if k != "total"})
            assert validated0.coverage[0].revision == 10
            assert validated0.coverage[0].identityRevision == 0

            # Structural merge increments US identity_revision 0 -> 1 (doc revision stays 10)
            market.identity.merge(s1, s2)
            r1 = await market.research.read({"kind": "members", "index": {"instrumentId": idx_id}, "fill": "none"})
            validated1 = ResearchReadOutput.model_validate({k: v for k, v in r1.items() if k != "total"})
            assert validated1.coverage[0].revision == 10
            assert validated1.coverage[0].identityRevision == 1

            # Also verify public read_research passes both revision and identityRevision in meta
            pub = await market.public.research({"data": "members", "index": {"symbol": idx_id}, "fill": "none"})
            assert pub["meta"][0]["revision"] == 10
            assert pub["meta"][0]["identityRevision"] == 1

            # Validate CoverageItem1 extra="forbid"
            CoverageItem1.model_validate(r1["coverage"][0])
        finally:
            await market.close()

    asyncio.run(run_research())


# ── 4. Baostock daily + minute amount/turnover & Tushare amount * 1000 ───────


def test_baostock_daily_and_minute_amount_turnover_parsing(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path / "m_bs", sources=[])
        try:
            src = baostock_mod.BaostockSource(market)
            queries: list[tuple[str, tuple]] = []

            async def fake_query(name: str, *args):
                queries.append((name, args))
                freq = args[4]
                if freq == "d":
                    return (
                        ["date", "open", "high", "low", "close", "volume", "amount", "tradestatus"],
                        [
                            ["2024-01-02", "10.00", "10.50", "9.90", "10.20", "100000", "1025000.50", "1"],
                            ["2024-01-03", "", "", "", "", "0", "", "0"],  # suspended -> skipped
                            ["2024-01-04", "10.20", "10.80", "10.10", "10.60", "200000", "2100000.00", "1"],
                        ],
                    )
                return (
                    ["date", "time", "open", "high", "low", "close", "volume", "amount"],
                    [
                        ["2024-01-02", "20240102093500000", "10.00", "10.20", "9.95", "10.10", "5000", "50450.25"],
                        ["2024-01-02", "20240102094000000", "10.10", "10.30", "10.05", "10.25", "8000", "81600.00"],
                    ],
                )

            src.client.query = fake_query  # type: ignore[method-assign]
            iid = market.identity.upsert_listings(
                "CN",
                [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity", "calendarId": "XSHG"}],
                source="baostock",
            )[0]
            rec = market.identity.record(iid)
            assert rec is not None
            target = Target(rec, [])
            start = baostock_mod.day_ns("2024-01-02")
            end = baostock_mod.day_ns("2024-01-05")

            h_daily = await src.history("baostock", target, "bars", "1d", "last", start, end)
            assert queries[0][1][1] == "date,open,high,low,close,volume,amount,tradestatus"
            assert bars.length(h_daily.columns) == 2
            assert h_daily.columns["turnover"].tolist() == pytest.approx([1025000.50, 2100000.00])

            h_min = await src.history("baostock", target, "bars", "5m", "last", start, end)
            assert queries[1][1][1] == "date,time,open,high,low,close,volume,amount"
            assert bars.length(h_min.columns) == 2
            assert h_min.columns["turnover"].tolist() == pytest.approx([50450.25, 81600.00])

            # Partial empty amount becomes NaN; legacy 7-col minute rows still parse without turnover
            cols_partial = src._minutes(
                [
                    ["2024-01-02", "20240102093500000", "10.0", "10.2", "9.9", "10.1", "5000", "50500.0"],
                    ["2024-01-02", "20240102094000000", "10.1", "10.3", "10.0", "10.2", "6000", ""],
                ],
                "5m",
            )
            assert cols_partial["turnover"][0] == pytest.approx(50500.0)
            assert np.isnan(cols_partial["turnover"][1])

            cols_legacy = src._minutes(
                [["2024-01-02", "20240102093500000", "10.0", "10.2", "9.9", "10.1", "5000"]],
                "5m",
            )
            assert "turnover" not in cols_legacy
            assert bars.length(cols_legacy) == 1
        finally:
            await market.close()

    asyncio.run(run())


def test_tushare_amount_thousand_cny_to_cny_and_default_cn_routing(tmp_path: Path):
    fields = ["ts_code", "trade_date", "open", "high", "low", "close", "pre_close", "change", "pct_chg", "vol", "amount"]
    items = [
        ["000001.SZ", "20240102", 9.39, 9.42, 9.21, 9.21, 9.39, -0.18, -1.92, 1158366.45, 1075742.296],
        ["000001.SZ", "20240103", 9.20, 9.25, 9.15, 9.20, 9.21, -0.01, -0.11, 733610.31, None],
    ]
    cols = tushare_mod._columns(fields, items)
    assert cols["volume"].tolist() == pytest.approx([115836645.0, 73361031.0])
    assert cols["turnover"][0] == pytest.approx(1075742296.0)
    assert np.isnan(cols["turnover"][1])

    # Bulk path (keep_code=True) also converts amount * 1000 cleanly
    bulk = tushare_mod._columns(fields, items, keep_code=True)
    assert bulk["turnover"][0] == pytest.approx(1075742296.0)
    assert bulk["code"].tolist() == ["000001.SZ", "000001.SZ"]

    # Missing amount column or all-None omits turnover
    no_amt = tushare_mod._columns(fields[:-1], [row[:-1] for row in items])
    assert "turnover" not in no_amt
    all_none = tushare_mod._columns(fields, [[*items[1]]])
    assert "turnover" not in all_none

    # Default A-share free daily routing stays Sina (unchanged)
    async def check_routing():
        market = Market(None, tmp_path / "m_rt")
        await market.start(load_catalogs=False)
        try:
            cn_inst = {"identityVersion": 2, "venueId": "CN", "assetClass": "equity", "marketType": "spot"}
            ranked = [sid for sid, _ in market.registry.rank(cn_inst, "bars", "1d", history=True)]
            assert ranked and ranked[0] == "sina"
        finally:
            await market.close()

    asyncio.run(check_routing())
