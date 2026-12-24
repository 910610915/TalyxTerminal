"""Wave 1 Taiwan Stock (TW) shared foundation unit tests.

Covers Taiwan Phase 1 foundation numerical and behavioral cases using pure
inline synthetic fixtures (no recorded fixtures, no local absolute paths):
1. Yahoo same-day stock-dividend + cash-dividend unadjustment (2892.TW 2022-2025) & typhoon ex-date shift.
2. TW 2-phase stock tick schedule, ETF 2-band tick schedule, exact integer-cent cross-band price limits,
   raw-mode cash dividend reference deduction, IPO 5-day no-limit, and safety valve.
3. Static terms (`tw_terms`): 1,000-share lots, odd-lot full sell, T+0 resale, 0.1425% commission with
   currency-keyed minimums (TWD 20 / USD 1 / CNY 5 / fallback 0), STT 0.3% vs 0.1% (TDR/ETF/REIT).
4. TWSE/TPEx 35-industry taxonomy, strict vocabulary SecurityType classification, fast catalog & MIS quote
   parsing (`z == '-'`, `v * 1000`, `LatesAskPrice`), per-source truststore TLS & `Egress.reset_global()`.
5. Routing (`covers_instrument` for `^TPEX`), `(market, family)` directory deduplication (preserving
   `sharadar` `delisted_listings` and `eastmoney` `bse_listings`), free Fugle 403 snapshot safety, and
   idempotent v0.3.x startup migration (`migrate_tw_listings`).
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import jsonschema
import numpy as np
import pytest
from talyx_sdk import network as sdk_network

from modules.market.backend import actions as actions_mod
from modules.market.backend import bars, calendars
from modules.market.backend.app import Market
from modules.market.backend.codes import market_codes, market_from_yahoo, yahoo_symbol
from modules.market.backend.common import DAY_NS, MarketError
from modules.market.backend.display import place_name
from modules.market.backend.network import Egress, source_name
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.eastmoney import EastmoneySource
from modules.market.backend.sources.fugle import FugleSource
from modules.market.backend.sources.listings import NasdaqListings
from modules.market.backend.sources.sharadar import SharadarSource
from modules.market.backend.sources.tw_industries import (
    TW_INDUSTRY_CODES,
    classify_tw_security,
    is_tw_warrant,
    resolve_tw_industry,
)
from modules.market.backend.sources.twse import (
    TwseSource,
    mis_channel_for,
    parse_mis_row,
    parse_roc_date,
    parse_tpex_institutional,
    parse_tpex_valuation,
    parse_twse_institutional,
    parse_twse_valuation,
    twse_ssl_context,
)
from modules.market.backend.sources.yahoo import YahooSource, _actions_rows, _align_ex_date, _splits
from modules.market.backend.store import SeriesKey
from modules.market.backend.terms import (
    VERSION,
    tick,
    tick_schedule,
    tick_vec,
    tw_price_limits,
    tw_price_limits_vec,
    tw_terms,
)
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import (
    SECURITY_TYPES,
    MarketInstrument,
    ohlcv_series,
    security_asset_class_compatible,
)

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = ROOT / "modules" / "market" / "public"
ZH_CN = ROOT / "modules" / "market" / "locales" / "zh-CN.json"
MANIFEST = ROOT / "modules" / "market" / "talyx.module.json"


def run(coro):
    return asyncio.run(coro)


def xtai_mid(day: str) -> int:
    return int(calendars.local_midnight("XTAI", np.asarray([np.datetime64(day, "D")]))[0])


def unix_sec(day: str) -> int:
    return int(datetime.fromisoformat(f"{day}T09:00:00+08:00").astimezone(UTC).timestamp())


def stock_schema():
    contract = json.loads((PUBLIC / "contract.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator({"$ref": "#/$defs/StockExecutionMaterial", "$defs": contract["$defs"]})


# ── 1. Yahoo same-day stock+cash dividend oracle & typhoon shift ───────────


def test_yahoo_same_day_split_and_dividend_oracle_2892_tw():
    """2892.TW (First Financial) 2022-2025 same-day stock + cash dividend unadjustment."""
    events = {
        "splits": {
            "2022": {"date": unix_sec("2022-08-11"), "numerator": 1020, "denominator": 1000},
            "2023": {"date": unix_sec("2023-08-10"), "numerator": 1030, "denominator": 1000},
            "2024": {"date": unix_sec("2024-08-08"), "numerator": 1030, "denominator": 1000},
            "2025": {"date": unix_sec("2025-08-07"), "numerator": 1025, "denominator": 1000},
        },
        "dividends": {
            "2022": {"date": unix_sec("2022-08-11"), "amount": 0.919606},
            "2023": {"date": unix_sec("2023-08-10"), "amount": 0.757755},
            "2024": {"date": unix_sec("2024-08-08"), "amount": 0.829268},
            "2025": {"date": unix_sec("2025-08-07"), "amount": 0.95},
        },
    }
    rows = _actions_rows(events, "XTAI", bars.empty())
    divs = [r for r in rows if r["kind"] == "cash_dividend"]
    assert len(divs) == 4
    expected = [1.00, 0.80, 0.85, 0.95]
    for row_item, exp in zip(divs, expected, strict=True):
        assert abs(float(row_item["amount"]) - exp) < 1e-4, (row_item, exp)

    # Verify exact Taiwan official ex-rights/ex-dividend reference price: (28.00 - 1.00) / 1.02 = 26.470588...
    prev_day = xtai_mid("2022-08-10")
    ex_day = xtai_mid("2022-08-11")
    closes = {"time": np.asarray([prev_day, ex_day], dtype=np.int64), "close": np.asarray([28.0, 26.5])}
    same_day_rows = [
        {"exDate": str(ex_day), "kind": "split", "ratio": "1.02", "amount": None},
        {"exDate": str(ex_day), "kind": "cash_dividend", "ratio": None, "amount": "1.0"},
    ]
    refs = actions_mod.Actions.reference_days(same_day_rows, "XTAI")
    t_arr, r_arr, d_arr = actions_mod.Actions._work_out(same_day_rows, closes, refs, [[prev_day, ex_day + DAY_NS, "have"]])
    combined_step = float(np.prod(d_arr / r_arr))
    p_ref = 28.0 * combined_step
    assert abs(p_ref - (28.0 - 1.0) / 1.02) < 1e-9


def test_yahoo_non_trading_day_ex_date_shifts_forward_and_terms_interval_matches(tmp_path):
    """Non-trading-day exDate shifts forward to next open XTAI session in Yahoo and interval-matches in Terms."""
    # Find an actual closed weekday/holiday in XTAI (e.g. 2024-06-10 Dragon Boat Festival -> opens 2024-06-11).
    # Also test a Sunday (2024-07-28 -> opens 2024-07-29) to guarantee non-trading behavior.
    closed_day = "2024-06-10"
    next_open = "2024-06-11"
    xtai_days = set(str(d) for d in calendars._schedule("XTAI")[0])
    assert closed_day not in xtai_days and next_open in xtai_days

    events = {
        "splits": {"s1": {"date": unix_sec(closed_day), "numerator": 1020, "denominator": 1000}},
        "dividends": {"d1": {"date": unix_sec(closed_day), "amount": 1.0}},
    }
    split_times, _ratios = _splits(events, "XTAI")
    assert int(split_times[0]) == xtai_mid(next_open)
    act_rows = _actions_rows(events, "XTAI", bars.empty())
    assert all(int(r["exDate"]) == xtai_mid(next_open) for r in act_rows)

    # Also test Terms._session_material defensive interval matching directly when an event timestamp
    # sits on a closed day (2024-07-25 simulated closure between 2024-07-23 and 2024-07-26):
    # (1) Event strictly between session[0] and session[1] applies to session[1] via `*=`
    # (2) Event strictly before session[0] (idx_val == 0) does NOT wrap around to session[-1]!
    record = MarketInstrument(
        instrumentId="vi2_" + "a" * 32,
        identityVersion=2,
        venueId="TW",
        symbol="2892.TW",
        displaySymbol="2892.TW",
        marketType="spot",
        assetClass="equity",
        securityType="common_stock",
        calendarId="XTAI",
        currency="TWD",
        adjustmentEligible=True,
        listedFrom=str(xtai_mid("2003-01-02")),
    ).wire_dict()
    d0 = xtai_mid("2024-07-23")
    d1 = xtai_mid("2024-07-26")
    d2 = xtai_mid("2024-07-29")
    c0, c1, c2 = calendars.session_closes("XTAI", np.asarray([np.datetime64(x, "D") for x in ("2024-07-23", "2024-07-26", "2024-07-29")]))
    raw = {
        "time": np.asarray([d0, d1, d2], dtype=np.int64),
        "close_time": np.asarray([c0, c1, c2], dtype=np.int64),
        "open": np.asarray([28.0, 26.5, 26.6], dtype=np.float64),
        "high": np.asarray([28.2, 26.8, 26.9], dtype=np.float64),
        "low": np.asarray([27.9, 26.4, 26.5], dtype=np.float64),
        "close": np.asarray([28.0, 26.5, 26.7], dtype=np.float64),
        "volume": np.asarray([10_000_000.0, 12_000_000.0, 9_000_000.0], dtype=np.float64),
    }
    series = ohlcv_series(MarketInstrument.from_wire(record), "1d", adjustment="raw")
    # Event 1 before d0 (must NOT wrap to d2!), Event 2 & 3 on typhoon day 2024-07-25 between d0 and d1
    pre_event = xtai_mid("2024-07-22")
    typhoon_event = xtai_mid("2024-07-25")
    times = np.asarray([pre_event, typhoon_event, typhoon_event], dtype=np.int64)
    ratios = np.asarray([2.0, 1.02, 1.0], dtype=np.float64)
    dividends = np.asarray([1.0, 1.0, 1.0 - 1.0 / 28.0], dtype=np.float64)

    from modules.market.backend.terms import Terms

    material = Terms._session_material(
        record, series, tw_terms(record), raw, raw, times, ratios, dividends, [], {"source": "yfinance"}, 1
    )
    s0, s1, s2 = material["sessions"]
    assert s0["rawReference"] is None
    # On 2024-07-26: theoretical (28.00 - 1.00) / 1.02 = 26.470588 -> aligned to 0.05 tick band = 26.45!
    assert s1["rawReference"] == "26.45"
    # On 2024-07-29: pre_event did NOT wrap around to last session!
    assert s2["rawReference"] == "26.50"


def test_yahoo_align_ex_date_guards_pre_calendar_and_rule_based_calendars():
    """Pre-calendar ex-dates (pre-1960 US, pre-1980 TW) and continuous/rule-based calendars stay unchanged."""
    pre_1960_us = int(datetime(1955, 6, 15, 4, 0, tzinfo=UTC).timestamp()) * 10**9
    pre_1980_tw = int(datetime(1975, 6, 15, 0, 0, tzinfo=UTC).timestamp()) * 10**9 - 8 * 3600 * 10**9
    fx_ts = int(datetime(2024, 6, 15, 21, 0, tzinfo=UTC).timestamp()) * 10**9

    assert _align_ex_date(pre_1960_us, "XNYS") == pre_1960_us
    assert _align_ex_date(pre_1980_tw, "XTAI") == pre_1980_tw
    assert _align_ex_date(fx_ts, "FX_24_5") == fx_ts
    assert _align_ex_date(fx_ts, "24_7") == fx_ts
    # In-range closed XTAI holiday still shifts forward to next open trading session.
    assert _align_ex_date(xtai_mid("2024-06-10"), "XTAI") == xtai_mid("2024-06-11")


# ── 2. TW tick schedule & exact integer-cent cross-band price limits ───────


def test_tw_tick_schedule_and_scalar_vs_vector_boundaries():
    stock_cases_p1 = [
        (9.99, "0.01"),
        (10.00, "0.05"),
        (49.95, "0.05"),
        (50.00, "0.1"),
        (99.90, "0.1"),
        (100.00, "0.5"),
        (499.50, "0.5"),
        (500.00, "1"),
        (999.00, "1"),
        (1000.00, "5"),
        (2120.00, "5"),
    ]
    prices = np.asarray([p for p, _ in stock_cases_p1], dtype=np.float64)
    days_p1 = np.full(len(prices), np.datetime64("2026-12-24", "D"))
    vec_f, vec_s = tick_vec("TW", prices, days_p1, "stock")
    for i, (price, exp) in enumerate(stock_cases_p1):
        assert str(tick("TW", price, "2026-12-24", "stock")) == exp
        assert vec_s[i] == exp
        assert abs(vec_f[i] - float(exp)) < 1e-12

    # 2027-07-04 still Phase 1 (5), 2027-07-05 switches to Phase 2 (1)
    assert str(tick("TW", 1000.00, "2027-07-04", "stock")) == "5"
    assert str(tick("TW", 1000.00, "2027-07-05", "stock")) == "1"
    assert str(tick("TW", 2120.00, "2027-07-05", "stock")) == "1"
    mixed_days = np.asarray(["2027-07-04", "2027-07-05", "2027-07-05"], dtype="datetime64[D]")
    _, mixed_s = tick_vec("TW", np.asarray([1000.0, 1000.0, 2120.0]), mixed_days, "stock")
    assert mixed_s == ["5", "1", "1"]

    # ETF boundaries
    etf_cases = [(49.99, "0.01"), (50.00, "0.05"), (87.05, "0.05")]
    etf_prices = np.asarray([p for p, _ in etf_cases], dtype=np.float64)
    etf_days = np.full(len(etf_cases), np.datetime64("2026-12-24", "D"))
    _, etf_s = tick_vec("TW", etf_prices, etf_days, "etf")
    for i, (price, exp) in enumerate(etf_cases):
        assert str(tick("TW", price, "2026-12-24", "etf")) == exp
        assert etf_s[i] == exp

    sched_stock = tick_schedule("TW", "stock")
    assert len(sched_stock) == 2
    assert sched_stock[0]["effectiveUntil"] == "2027-07-04" and sched_stock[0]["inclusiveUpper"] is False
    assert sched_stock[1]["effectiveFrom"] == "2027-07-05" and sched_stock[1]["inclusiveUpper"] is False
    sched_etf = tick_schedule("TW", "etf")
    assert len(sched_etf) == 1 and sched_etf[0]["inclusiveUpper"] is False


def test_tw_cross_band_price_limits_all_oracles():
    # 6488.TWO: 516 -> upper 567.00, lower 464.50 (crosses 500 boundary!)
    lo, hi, _ = tw_price_limits("2026-12-24", Decimal("516.00"))
    assert (lo, hi) == (Decimal("464.50"), Decimal("567.00"))

    # 2330.TW: 2065 -> 2026-12-24 (5-TWD band) vs 2027-07-05 (1-TWD band)
    lo_p1, hi_p1, _ = tw_price_limits("2026-12-24", Decimal("2065.00"))
    assert (lo_p1, hi_p1) == (Decimal("1860.00"), Decimal("2270.00"))
    lo_p2, hi_p2, _ = tw_price_limits("2027-07-05", Decimal("2065.00"))
    assert (lo_p2, hi_p2) == (Decimal("1859.00"), Decimal("2271.00"))

    # 1101.TW: 23.45 -> upper 25.75 (floor 25.795 to 0.05), lower 21.15 (ceil 21.105 to 0.05)
    lo, hi, _ = tw_price_limits("2026-12-24", Decimal("23.45"))
    assert (lo, hi) == (Decimal("21.15"), Decimal("25.75"))

    # Cross-band at 10.00: ref=9.10 -> upper 10.00 (floor 10.01 to 0.05), lower 8.19
    lo, hi, _ = tw_price_limits("2026-12-24", Decimal("9.10"))
    assert (lo, hi) == (Decimal("8.19"), Decimal("10.00"))

    # Min 1-tick rule (Art. 63): ref=0.05 -> upper 0.06, lower 0.04
    lo, hi, _ = tw_price_limits("2026-12-24", Decimal("0.05"))
    assert (lo, hi) == (Decimal("0.04"), Decimal("0.06"))

    # Pre-2015-06-01 old 7% regime: 2015-05-29 ref=100.00 -> upper 107.00, lower 93.00
    lo, hi, _ = tw_price_limits("2015-05-29", Decimal("100.00"))
    assert (lo, hi) == (Decimal("93.00"), Decimal("107.00"))

    # IPO first 5 trading days: days_since_listing < 5 -> no limit
    for dsl in range(5):
        lo, hi, ev = tw_price_limits("2026-12-24", Decimal("100.00"), trading_days_since_listing=dsl)
        assert lo is None and hi is None and "first 5 trading days" in ev
    lo5, hi5, _ = tw_price_limits("2026-12-24", Decimal("100.00"), trading_days_since_listing=5)
    assert (lo5, hi5) == (Decimal("90.00"), Decimal("110.00"))

    # Safety valve: raw_high > upper or raw_low < lower -> no limit
    lo_sv, hi_sv, ev_sv = tw_price_limits("2026-12-24", Decimal("100.00"), raw_high=Decimal("112.00"))
    assert lo_sv is None and hi_sv is None and "exceeded" in ev_sv
    lo_sv2, hi_sv2, _ = tw_price_limits("2026-12-24", Decimal("100.00"), raw_low=Decimal("88.00"))
    assert lo_sv2 is None and hi_sv2 is None

    # Vectorized multi-row consistency
    days = np.asarray(["2015-05-28", "2015-05-29", "2015-06-01", "2026-12-24", "2027-07-05"], dtype="datetime64[D]")
    rc = np.asarray([100.0, 100.0, 516.0, 2065.0, 2065.0], dtype=np.float64)
    rh = np.asarray([100.0, 106.0, 109.0, 565.0, 2260.0], dtype=np.float64)
    rl = np.asarray([100.0, 94.0, 91.0, 465.0, 1865.0], dtype=np.float64)
    ref_s, lo_s, hi_s, *_ = tw_price_limits_vec(days, rc, rh, rl, np.ones(5))
    assert ref_s == [None, "100.00", "100.00", "516.00", "2065.00"]
    assert lo_s == [None, "93.00", "90.00", "464.50", "1859.00"]
    assert hi_s == [None, "107.00", "110.00", "567.00", "2271.00"]


def test_tw_opening_auction_reference_tick_alignment_on_ex_dates():
    """TWSE Art. 58-3/63/67: ex-dividend/ex-right reference price aligns to nearest valid tick (half-up) before limits."""
    # 1. 2330.TW: prev_close=2065.00, cash div 6.00 -> theoretical 2059.00
    #    On 2026-12-24 (tick 5.00): aligned ref=2060.00 -> upper=2265.00 (floor(2266)), lower=1855.00 (ceil(1854))
    #    On 2027-07-05 (Phase 2 tick 1.00): aligned ref=2059.00 -> upper=2264.00 (floor(2264.9)), lower=1854.00 (ceil(1853.1))
    days_tsmc = np.asarray(["2026-12-23", "2026-12-24", "2027-07-05"], dtype="datetime64[D]")
    rc_tsmc = np.asarray([2065.0, 2065.0, 2060.0], dtype=np.float64)
    steps_tsmc = np.asarray([1.0, 1.0 - 6.0 / 2065.0, 1.0 - 6.0 / 2065.0], dtype=np.float64)
    nan3 = np.full(3, np.nan)
    ref_s, lo_s, hi_s, *_ = tw_price_limits_vec(days_tsmc, rc_tsmc, nan3, nan3, steps_tsmc)
    assert (ref_s[1], lo_s[1], hi_s[1]) == ("2060.00", "1855.00", "2265.00")
    assert (ref_s[2], lo_s[2], hi_s[2]) == ("2059.00", "1854.00", "2264.00")

    # 2. Boundary >=100 (tick 0.50): prev_close=102.00, cash div 1.80 -> theoretical 100.20 -> aligned 100.00 -> lower 90.00
    days_b = np.asarray(["2026-12-23", "2026-12-24"], dtype="datetime64[D]")
    rc_b = np.asarray([102.0, 100.0], dtype=np.float64)
    steps_b = np.asarray([1.0, 1.0 - 1.80 / 102.0], dtype=np.float64)
    nan2 = np.full(2, np.nan)
    ref_b, lo_b, hi_b, *_ = tw_price_limits_vec(days_b, rc_b, nan2, nan2, steps_b)
    assert (ref_b[1], lo_b[1], hi_b[1]) == ("100.00", "90.00", "110.00")

    # 3. 0.05 tick band: prev_close=27.97, cash div 1.50 -> theoretical 26.47 -> aligned 26.45
    rc_c = np.asarray([27.97, 26.50], dtype=np.float64)
    steps_c = np.asarray([1.0, 1.0 - 1.50 / 27.97], dtype=np.float64)
    ref_c, lo_c, hi_c, *_ = tw_price_limits_vec(days_b, rc_c, nan2, nan2, steps_c)
    assert ref_c[1] == "26.45"
    assert (lo_c[1], hi_c[1]) == ("23.85", "29.05")

    # 4. Exact midpoints round half-up: 2057.50 -> 2060.00 (tick 5); 100.25 -> 100.50 (tick 0.50); 26.475 -> 26.50 (tick 0.05)
    days_m = np.asarray(["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"], dtype="datetime64[D]")
    rc_m = np.asarray([2065.0, 102.0, 27.975, 26.50], dtype=np.float64)
    steps_m = np.asarray([1.0, 1.0 - 7.50 / 2065.0, 1.0 - 1.75 / 102.0, 1.0 - 1.50 / 27.975], dtype=np.float64)
    nan4 = np.full(4, np.nan)
    ref_m, *_ = tw_price_limits_vec(days_m, rc_m, nan4, nan4, steps_m)
    assert ref_m[1:] == ["2060.00", "100.50", "26.50"]


# ── 3. Static terms, multi-currency commission, STT & end-to-end Terms.read ─


def test_tw_static_terms_tax_rates_and_multi_currency_minimums():
    assert VERSION == "equity-rules-2026-12-25-v8"

    def make_rec(symbol: str, asset: str, sec: str, currency: str) -> dict:
        return {
            "instrumentId": "vi2_" + "1" * 32,
            "identityVersion": 2,
            "venueId": "TW",
            "symbol": symbol,
            "displaySymbol": symbol,
            "marketType": "spot",
            "assetClass": asset,
            "securityType": sec,
            "calendarId": "XTAI",
            "currency": currency,
            "adjustmentEligible": True,
        }

    # Common stock (TWD)
    t_tsmc = tw_terms(make_rec("2330.TW", "equity", "common_stock", "TWD"))
    assert t_tsmc["orderSize"]["minimum"] == 1000 and t_tsmc["orderSize"]["increment"] == 1000
    assert t_tsmc["orderSize"]["oddLotSellOnly"] is True and t_tsmc["orderSize"]["oddLotSellAll"] is True
    assert t_tsmc["settlement"]["sellAfterTradingDays"] == 0
    assert t_tsmc["commission"]["rate"] == "0.001425" and t_tsmc["commission"]["minimum"] == "20"
    assert t_tsmc["taxes"][0]["buyRate"] == "0" and t_tsmc["taxes"][0]["sellRate"] == "0.003"
    assert t_tsmc["spreadTable"] == "stock" and len(t_tsmc["limitations"]) >= 4

    # Preferred stock (TWD): 0.3% STT
    t_pref = tw_terms(make_rec("1101B.TW", "equity", "preferred_stock", "TWD"))
    assert t_pref["taxes"][0]["sellRate"] == "0.003"

    # TDR (TWD): statutory 0.1% STT, stock 6-band tick
    t_tdr = tw_terms(make_rec("910322.TW", "equity", "depositary_receipt", "TWD"))
    assert t_tdr["taxes"][0]["sellRate"] == "0.001"
    assert t_tdr["spreadTable"] == "stock"

    # TWD ETF: 0.1% STT, min 20 TWD, ETF 2-band tick
    t_etf = tw_terms(make_rec("0050.TW", "fund", "etf", "TWD"))
    assert t_etf["taxes"][0]["sellRate"] == "0.001"
    assert t_etf["commission"]["minimum"] == "20"
    assert t_etf["spreadTable"] == "etf"

    # USD ETF counter (00687C.TWO): min 1 USD (NEVER 20 USD!), taxCurrency USD
    t_usd = tw_terms(make_rec("00687C.TWO", "fund", "etf", "USD"))
    assert t_usd["commission"]["minimum"] == "1"
    assert t_usd["taxes"][0]["taxCurrency"] == "USD" and t_usd["taxes"][0]["sellRate"] == "0.001"

    # CNY ETF counter: min 5 CNY; unknown currency: fallback "0"
    assert tw_terms(make_rec("00639K.TW", "fund", "etf", "CNY"))["commission"]["minimum"] == "5"
    assert tw_terms(make_rec("00999K.TW", "fund", "etf", "EUR"))["commission"]["minimum"] == "0"

    # Defensive normalization: lowercase currency & unrefreshed v0.3.x 91xxxx.TW TDR without securityType
    t_usd_low = tw_terms(make_rec("00687C.TWO", "fund", "etf", "usd"))
    assert t_usd_low["currency"] == "USD"
    assert t_usd_low["commission"]["minimum"] == "1"
    assert t_usd_low["taxes"][0]["taxCurrency"] == "USD"

    legacy_tdr = make_rec("910322.TW", "equity", "", "twd")
    legacy_tdr["securityType"] = None
    t_legacy_tdr = tw_terms(legacy_tdr)
    assert t_legacy_tdr["currency"] == "TWD"
    assert t_legacy_tdr["taxes"][0]["sellRate"] == "0.001"


def test_terms_read_tw_equity_vs_fund_schema_and_raw_mode_cash_dividend(tmp_path):
    """End-to-end Terms.read() for TW equity (with raw-mode cash div & limits) and TW fund (no limits)."""
    async def scenario():
        egress = ReplayEgress()
        market = Market(None, tmp_path, egress=egress, sources=[])
        await market.start(load_catalogs=False)
        try:
            market.instruments.ingest([
                {
                    "type": "listing", "market": "TW", "code": "6488.TWO", "name": "環球晶",
                    "assetClass": "equity", "securityType": "common_stock", "currency": "TWD",
                    "mic": "ROCO", "calendarId": "XTAI", "listedFrom": str(xtai_mid("2015-09-25")),
                },
                {
                    "type": "listing", "market": "TW", "code": "0050.TW", "name": "元大台灣50",
                    "assetClass": "fund", "securityType": "etf", "currency": "TWD",
                    "mic": "XTAI", "calendarId": "XTAI", "listedFrom": str(xtai_mid("2003-06-30")),
                },
            ], "twse")
            rec_eq = (await market.instruments.resolve({"text": "6488.TWO"}))["instrument"]
            rec_etf = (await market.instruments.resolve({"text": "0050.TW"}))["instrument"]

            days = ["2024-07-22", "2024-07-23", "2024-07-26"]
            day_arr = np.asarray([np.datetime64(d, "D") for d in days], dtype="datetime64[D]")
            opens, closes = calendars.daily_times("XTAI", day_arr)
            span = [(int(opens[0]), int(opens[-1]) + DAY_NS)]

            # Store 6488.TWO raw bars + cash dividend of 16.00 on 2024-07-23 (prev close 532 -> ref 516 -> 567 / 464.5)
            key_eq = SeriesKey(rec_eq["instrumentId"], "ohlcv", "last", "regular", "1d")
            market.store.write(
                key_eq,
                {
                    "time": opens,
                    "close_time": closes,
                    "open": np.asarray([530.0, 515.0, 520.0]),
                    "high": np.asarray([535.0, 522.0, 525.0]),
                    "low": np.asarray([528.0, 510.0, 518.0]),
                    "close": np.asarray([532.0, 516.0, 522.0]),
                    "volume": np.asarray([1_000_000.0, 1_200_000.0, 900_000.0]),
                },
                fetched=span, source="yfinance", revision=1,
            )
            market.actions.write(
                rec_eq["instrumentId"],
                [{"exDate": str(int(opens[1])), "kind": "cash_dividend", "ratio": None, "amount": "16.0", "knownAt": str(int(opens[1]))}],
                start=int(opens[0]), end=int(opens[-1]) + DAY_NS, source="yfinance", revision=1,
            )

            # Store 0050.TW raw bars
            key_etf = SeriesKey(rec_etf["instrumentId"], "ohlcv", "last", "regular", "1d")
            market.store.write(
                key_etf,
                {
                    "time": opens,
                    "close_time": closes,
                    "open": np.asarray([49.5, 50.5, 87.0]),
                    "high": np.asarray([49.8, 51.0, 87.5]),
                    "low": np.asarray([49.2, 50.2, 86.8]),
                    "close": np.asarray([49.6, 50.8, 87.05]),
                    "volume": np.asarray([5_000_000.0, 6_000_000.0, 7_000_000.0]),
                },
                fetched=span, source="yfinance", revision=1,
            )
            market.actions.write(
                rec_etf["instrumentId"], [], start=int(opens[0]), end=int(opens[-1]) + DAY_NS, source="yfinance", revision=1,
            )

            s_eq_raw = ohlcv_series(MarketInstrument.from_wire(rec_eq), "1d", adjustment="raw").to_dict()
            s_etf_raw = ohlcv_series(MarketInstrument.from_wire(rec_etf), "1d", adjustment="raw").to_dict()

            res = await market.terms.read({
                "instruments": [rec_eq, rec_etf],
                "series": [s_eq_raw, s_etf_raw],
                "start": str(int(opens[0])),
                "end": str(int(opens[-1]) + DAY_NS),
                "allowMissingPrices": True,
            })
            validator = stock_schema()
            item_eq, item_etf = res["items"]
            validator.validate(item_eq["stock"])
            validator.validate(item_etf["stock"])

            # Latest close 522.0 -> stock tick "1"; 87.05 -> ETF tick "0.05"
            assert item_eq["priceIncrement"] == "1"
            assert item_etf["priceIncrement"] == "0.05"

            # Raw mode STILL deducts cash dividend 16.00 on 2024-07-23 -> ref 516.00 -> limits 464.50 / 567.00!
            sess_eq = item_eq["stock"]["sessions"]
            assert sess_eq[1]["rawReference"] == "516.00"
            assert sess_eq[1]["rawLower"] == "464.50" and sess_eq[1]["rawUpper"] == "567.00"
            assert sess_eq[1]["rawPriceIncrement"] == "1"
            assert sess_eq[2]["rawReference"] == "516.00"

            # Fund (0050.TW): variable ETF tick per day (49.2 -> 0.01, 50.2 -> 0.05), NO price limits!
            sess_etf = item_etf["stock"]["sessions"]
            assert [s["rawPriceIncrement"] for s in sess_etf] == ["0.01", "0.05", "0.05"]
            assert all(s["rawLower"] is None and s["rawUpper"] is None for s in sess_etf)
        finally:
            await market.close()

    run(scenario())


# ── 4. TWSE/TPEx industries, classification, parsers, catalog, MIS & TLS ──


def test_tw_industries_35_codes_and_strict_vocabulary_classification():
    active_codes = {f"{i:02d}" for i in range(1, 39)} - {"07", "13", "19", "34"} | {"91"}
    assert len(active_codes) == 35
    zh = json.loads(ZH_CN.read_text(encoding="utf-8"))
    for code in active_codes | {"07", "13", "19", "34"}:
        label = resolve_tw_industry(code)
        assert label is not None and label in TW_INDUSTRY_CODES.values()
        assert label in zh and zh[label].strip(), f"Missing zh-CN for {code}: {label}"
    assert resolve_tw_industry("1") == "Cement"
    assert resolve_tw_industry("24") == "Semiconductors"
    assert resolve_tw_industry("99") is None

    matrix = [
        ("2330.TW", "台積電", ("equity", "common_stock", "TWD")),
        ("6488.TWO", "環球晶", ("equity", "common_stock", "TWD")),
        ("4582.TW", "聚恆-創", ("equity", "common_stock", "TWD")),
        ("1101B.TW", "台泥乙特", ("equity", "preferred_stock", "TWD")),
        ("2002A.TW", "中鋼特", ("equity", "preferred_stock", "TWD")),
        ("2887Z1.TW", "台新辛特", ("equity", "preferred_stock", "TWD")),
        ("9103.TW", "美德醫療-DR", ("equity", "depositary_receipt", "TWD")),
        ("910322.TW", "康師傅-DR", ("equity", "depositary_receipt", "TWD")),
        ("00687C.TWO", "國泰20年美債+櫃U", ("fund", "etf", "USD")),
        ("00636K.TW", "國泰中國A50+U", ("fund", "etf", "USD")),
        ("00639K.TW", "富邦深100+R", ("fund", "etf", "CNY")),
        ("00631L.TW", "元大台灣50正2", ("fund", "leveraged_etf", "TWD")),
        ("00632R.TW", "元大台灣50反1", ("fund", "leveraged_etf", "TWD")),
        ("00679B.TWO", "元大美債20年", ("fund", "etf", "TWD")),
        ("0050.TW", "元大台灣50", ("fund", "etf", "TWD")),
        ("00400A.TW", "主動ETF", ("fund", "etf", "TWD")),
        ("01001T.TW", "土銀富邦R1", ("fund", "reit", "TWD")),
        ("020001.TW", "富邦特選蘋果N", ("fund", "etf", "TWD")),
        ("02001L.TW", "富邦蘋果正二N", ("fund", "leveraged_etf", "TWD")),
        ("02001R.TW", "富邦蘋果反一N", ("fund", "leveraged_etf", "TWD")),
    ]
    for code, name, expected in matrix:
        got = classify_tw_security(code, name)
        assert got == expected, (code, got, expected)
        ac, sec, _ccy = got
        assert sec in SECURITY_TYPES
        assert security_asset_class_compatible(ac, sec)

    # Warrants & CBBCs are strictly excluded
    for w in ("030001", "089999", "03001P", "08999F", "700001", "739999", "70123Q", "73999B"):
        assert is_tw_warrant(w) is True
        assert classify_tw_security(w) is None


def test_twse_parsers_catalog_mis_quotes_and_probe(tmp_path):
    assert parse_roc_date("1151224") == "2026-12-24"
    assert parse_roc_date("830905") == "1994-09-05"
    assert parse_roc_date("20261224") == "2026-12-24"
    assert mis_channel_for("^TWII") == "tse_t00.tw"
    assert mis_channel_for("^TPEX") == "otc_o00.tw"
    assert mis_channel_for("2330.TW") == "tse_2330.tw"
    assert mis_channel_for("6488.TWO") == "otc_6488.tw"

    # MIS deterministic z == "-" rule & v * 1000 shares
    q_normal = parse_mis_row({
        "ex": "tse", "c": "2330", "n": "台積電", "d": "20261224",
        "z": "2065.0000", "y": "2050.0000", "o": "2055.0000", "h": "2070.0000", "l": "2050.0000",
        "b": "2060.0000_2055.0000_", "a": "2065.0000_2070.0000_", "v": "15234", "tlong": "1798089000000",
    })
    assert q_normal["last"] == 2065.0 and q_normal["volume"] == 15_234_000.0
    assert q_normal["change"] == Decimal("15.0")

    q_lim_up = parse_mis_row({
        "ex": "otc", "c": "6488", "d": "20261224", "z": "-", "y": "516.0000",
        "b": "567.0000_566.0000_", "a": "-", "v": "500", "tlong": "1798089000000",
    })
    assert q_lim_up["last"] == 567.0 and q_lim_up["bid"] == 567.0 and q_lim_up["ask"] is None

    q_lim_dn = parse_mis_row({
        "ex": "otc", "c": "6488", "d": "20261224", "z": "-", "y": "516.0000",
        "b": "-", "a": "464.5000_465.0000_", "v": "200", "tlong": "1798089000000",
    })
    assert q_lim_dn["last"] == 464.5 and q_lim_dn["bid"] is None and q_lim_dn["ask"] == 464.5

    q_untraded = parse_mis_row({
        "ex": "tse", "c": "1101", "d": "20261224", "z": "-", "y": "23.45",
        "b": "23.40_", "a": "23.50_", "v": "0", "tlong": "1798089000000",
    })
    assert q_untraded["last"] is None  # NEVER coerced to 0

    # Valuation & institutional parsers
    v_d, v_tw = parse_twse_valuation([{"Date": "1151224", "Code": "2330", "PEratio": "25.4", "PBratio": "6.8", "DividendYield": "1.85"}])
    assert v_d == "2026-12-24" and v_tw["2330.TW"] == {"pe": 25.4, "pb": 6.8, "dy": 1.85}
    v_od, v_otc = parse_tpex_valuation([{"Date": "1151224", "SecuritiesCompanyCode": "6488", "PriceEarningRatio": "18.2", "PriceBookRatio": "3.4", "YieldRatio": "5.20"}])
    assert v_od == "2026-12-24" and v_otc["6488.TWO"] == {"pe": 18.2, "pb": 3.4, "dy": 5.2}

    inst_twse = parse_twse_institutional({
        "date": "20261224",
        "data": [
            ["自營商(自行買賣)", "100", "50", "50"],
            ["自營商(避險)", "200", "220", "-20"],
            ["投信", "500", "300", "200"],
            ["外資及陸資(不含外資自營商)", "1,000", "600", "400"],
            ["外資自營商", "10", "0", "10"],
            ["合計", "1,810", "1,170", "640"],
        ],
    })
    assert inst_twse == {"date": "2026-12-24", "foreign": 410.0, "trust": 200.0, "dealer": 30.0, "total": 640.0}

    # Real live TPEx tpex_3insti_summary 8-element per-investor schema (subtotal precedence, zero double-counting)
    inst_tpex = parse_tpex_institutional([
        {"Date": "1151224", "Investor": "外資及陸資合計", "PurchaseAmount": "30000000000", "SaleAmount": "23630297430", "Net": "6369702570"},
        {"Date": "1151224", "Investor": "\u3000外資及陸資(不含自營商)", "PurchaseAmount": "29900000000", "SaleAmount": "23530297430", "Net": "6369702570"},
        {"Date": "1151224", "Investor": "\u3000外資自營商", "PurchaseAmount": "100000000", "SaleAmount": "100000000", "Net": "0"},
        {"Date": "1151224", "Investor": "投信", "PurchaseAmount": "5000000000", "SaleAmount": "4500000000", "Net": "500000000"},
        {"Date": "1151224", "Investor": "自營商合計", "PurchaseAmount": "4000000000", "SaleAmount": "4200000000", "Net": "-200000000"},
        {"Date": "1151224", "Investor": "\u3000自營商(自行買賣)", "PurchaseAmount": "1500000000", "SaleAmount": "1400000000", "Net": "100000000"},
        {"Date": "1151224", "Investor": "\u3000自營商(避險)", "PurchaseAmount": "2500000000", "SaleAmount": "2800000000", "Net": "-300000000"},
        {"Date": "1151224", "Investor": "三大法人合計*", "PurchaseAmount": "39000000000", "SaleAmount": "32330297430", "Net": "6669702570"},
    ])
    assert inst_tpex == {
        "date": "2026-12-24",
        "foreign": 6_369_702_570.0,
        "trust": 500_000_000.0,
        "dealer": -200_000_000.0,
        "total": 6_669_702_570.0,
    }

    # Fallback when subtotal rows are absent -> sums indented detail rows without mixing foreign into dealer
    inst_tpex_fallback = parse_tpex_institutional([
        {"Date": "1151224", "Investor": "\u3000外資及陸資(不含自營商)", "Net": "100"},
        {"Date": "1151224", "Investor": "\u3000外資自營商", "Net": "15"},
        {"Date": "1151224", "Investor": "投信", "Net": "50"},
        {"Date": "1151224", "Investor": "\u3000自營商(自行買賣)", "Net": "20"},
        {"Date": "1151224", "Investor": "\u3000自營商(避險)", "Net": "-10"},
        {"Date": "1151224", "Investor": "三大法人合計*", "Net": "175"},
    ])
    assert inst_tpex_fallback == {
        "date": "2026-12-24",
        "foreign": 115.0,
        "trust": 50.0,
        "dealer": 10.0,
        "total": 175.0,
    }

    # Full TwseSource catalog, quotes batching (>50 symbols -> 2 batches), probe & manifest parity
    async def scenario():
        egress = ReplayEgress()
        egress.add("t187ap03_L", [
            {"公司代號": "2330", "公司簡稱": "台積電", "產業別": "24", "上市日期": "19940905", "已發行普通股數或TDR原股發行股數": "25932733242"},
            {"公司代號": "1101", "公司簡稱": "台泥", "產業別": "01", "上市日期": "19620209", "已發行普通股數或TDR原股發行股數": "7551181742"},
            {"公司代號": "2327", "公司簡稱": "國巨", "產業別": "28", "上市日期": "19931020", "已發行普通股數或TDR原股發行股數": "418000000"},
        ])
        egress.add("MI_INDEX", {
            "date": "20261224",
            "tables": [
                {"title": "價格指數(臺灣證券交易所)", "data": [["發行量加權股價指數", "23,000.00", "<p style=color:red>+</p>", "100.00", "0.44"]]},
                {"title": "大盤統計資訊", "data": [["總計", "350,000,000,000"]]},
                {"title": "每日收盤行情(全部(不含權證、牛熊證))", "data": [
                    ["2330", "台積電", "25,000,000", "10,000", "50,000,000,000", "2,055", "2,070", "2,050", "2,065", "<p style=color:red>+</p>", "15.00", "2,060", "100", "2,065", "50", "25.4"],
                    ["0050", "元大台灣50", "10,000,000", "5,000", "870,000,000", "86.8", "87.2", "86.7", "87.05", "+", "0.25", "87.00", "50", "87.05", "40", "-"],
                    ["910322", "康師傅-DR", "100,000", "50", "1,000,000", "10.0", "10.1", "9.9", "10.0", "+", "0.1", "9.95", "10", "10.0", "10", "-"],
                    ["030001", "假權證", "100,000", "10", "100,000", "1.0", "1.1", "0.9", "1.0", "+", "0.1", "0.95", "10", "1.0", "10", "-"],
                ]},
            ],
        })
        egress.add("mopsfin_t187ap03_O", [
            {"SecuritiesCompanyCode": "6488", "CompanyAbbreviation": "環球晶", "SecuritiesIndustryCode": "24", "DateOfListing": "1040925", "IssueShares": "478000000"},
        ])
        egress.add("tpex_mainboard_quotes", [
            {"Date": "1151224", "SecuritiesCompanyCode": "6488", "CompanyName": "環球晶", "Close": "516.00", "Change": "+6.00", "Open": "512.00", "High": "518.00", "Low": "510.00", "TradingShares": "2000000", "TransactionAmount": "1032000000", "LatestBidPrice": "515.00", "LatesAskPrice": "516.00"},
            {"Date": "1151224", "SecuritiesCompanyCode": "00687C", "CompanyName": "國泰20年美債+櫃U", "Close": "9.50", "Change": "0.05", "Open": "9.45", "High": "9.55", "Low": "9.45", "TradingShares": "50000", "TransactionAmount": "475000", "LatestBidPrice": "9.49", "LatesAskPrice": "9.50"},
        ])
        egress.add("getStockInfo.jsp", lambda _url, params: {
            "msgArray": [
                {
                    "ex": tok.split("_", 1)[0],
                    "c": tok.split("_", 1)[1].split(".", 1)[0],
                    "d": "20261224", "z": "2065.00", "y": "2050.00", "v": "100", "tlong": "1798089000000",
                }
                for tok in params["ex_ch"].split("|")
            ]
        })

        market = Market(None, tmp_path, egress=egress, sources=[])
        twse = TwseSource(market)
        market.registry.add(twse)
        await market.start(load_catalogs=False)
        try:
            manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
            entry_desc = {i["id"]: i["descriptor"] for i in manifest["provides"]["market.data_source"]}["twse"]
            assert entry_desc == twse.descriptor
            assert "bulk" not in twse.descriptor["supports"]
            assert market.admin.source_category("twse") == "equities"
            assert source_name("twse") == "TWSE / TPEx"
            assert place_name("twse") == "TWSE / TPEx"

            await market.instruments.load("twse", "TW", "listings")
            listed = {
                r["symbol"]: r
                for r in market.identity.catalog_page(
                    "TW", kinds=("listing",), asset_classes=None, market_types=None,
                    include_inactive=False, after=None, limit=100,
                )
            }
            assert set(listed) == {"1101.TW", "2327.TW", "2330.TW", "0050.TW", "910322.TW", "6488.TWO", "00687C.TWO", "^TWII", "^TPEX"}
            assert "030001.TW" not in listed  # warrant excluded
            assert listed["1101.TW"]["listedFrom"] == "0"  # pre-1970 safely clamped to epoch 0
            assert listed["2330.TW"]["listedFrom"] == str(xtai_mid("1994-09-05"))
            assert listed["00687C.TWO"]["currency"] == "USD"
            assert listed["910322.TW"]["securityType"] == "depositary_receipt"
            assert market.identity.industry(listed["2330.TW"]["instrumentId"]) == "Semiconductors"
            assert market.identity.industry(listed["6488.TWO"]["instrumentId"]) == "Semiconductors"
            assert twse.company_meta()["2327.TW"]["issuedShares"] == 418_000_000

            # Probe hits single 2330.TW MIS quote (not full catalog!)
            probe_res = await market.admin.probe("twse")
            assert probe_res["passed"] == 1 and probe_res["unreachable"] is None

            # Batching: 55 symbols split into 2 MIS calls (50 + 5)
            egress.requests.clear()
            syms = [f"{1000 + i}.TW" for i in range(55)]
            got = await twse.fetch_mis_quotes(syms)
            assert len(got) == 55
            assert egress.count("getStockInfo.jsp") == 2

            # Source.quotes() contract path for 2330.TW & ^TWII
            t_tsmc = Target(listed["2330.TW"], [])
            t_twii = Target(listed["^TWII"], [])
            q_map = await twse.quotes("twse", [t_tsmc, t_twii], "rolling_24h")
            assert q_map[listed["2330.TW"]["instrumentId"]]["quote"]["price"] == "2065"
            assert q_map[listed["2330.TW"]["instrumentId"]]["quote"]["delayed"] is True
            assert q_map[listed["^TWII"]["instrumentId"]]["quote"]["price"] == "2065"
        finally:
            await market.close()

    run(scenario())


def test_per_source_tls_isolation_and_reset_global(monkeypatch):
    # SSL_CERT_FILE overrides truststore -> falls back to True
    monkeypatch.setenv("SSL_CERT_FILE", "/custom/ca.pem")
    assert twse_ssl_context() is True
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    if sys.platform in ("win32", "darwin"):
        import truststore

        ctx = twse_ssl_context()
        assert isinstance(ctx, truststore.SSLContext)

    async def scenario():
        egress = Egress()
        egress.set_source_ssl("twse", lambda: True)
        egress.set_source_policy("binance", sdk_network.ProxyPolicy(mode="direct"))
        try:
            s_default = egress.session("yfinance")
            s_twse = egress.session("twse")
            s_binance = egress.session("binance")
            assert s_twse is not s_default
            assert egress.session("sec") is s_default
            assert s_binance is not s_default and s_binance is not s_twse

            # reset_global closes & pops default AND twse (no per-source policy), keeps binance (explicit policy)
            await egress.reset_global()
            assert s_default.closed is True
            assert s_twse.closed is True
            assert s_binance.closed is False
            assert "twse" not in egress._source_sessions
            assert "binance" in egress._source_sessions

            # Next twse request creates a fresh session
            s_twse_2 = egress.session("twse")
            assert s_twse_2 is not s_twse and not s_twse_2.closed
        finally:
            await egress.close()

    run(scenario())


# ── 5. Codes, covers_instrument, directory dedup, Fugle 403 & migration ───


def test_codes_ranking_covers_instrument_and_directory_deduplication(tmp_path):
    assert market_codes("TW", "^TWII") == ["^TWII"]
    assert market_codes("TW", "^TPEX") == ["^TPEX"]
    assert market_codes("TW", "2330") == ["2330.TW", "2330.TWO"]
    assert yahoo_symbol("TW", "^TWII") == "^TWII"
    assert yahoo_symbol("TW", "2330.TW") == "2330.TW"
    assert yahoo_symbol("TW", "6488.TWO") == "6488.TWO"
    with pytest.raises(MarketError) as tpex_err:
        yahoo_symbol("TW", "^TPEX")
    assert tpex_err.value.code == "unsupported"
    assert market_from_yahoo("2330.TW") == ("TW", "2330.TW")
    assert market_from_yahoo("6488.TWO") == ("TW", "6488.TWO")
    assert market_from_yahoo("^TWII") == ("TW", "^TWII")

    async def scenario():
        egress = ReplayEgress()
        market = Market(None, tmp_path, egress=egress, sources=[])
        twse = TwseSource(market)
        yahoo = YahooSource(market)
        fugle = FugleSource(market)
        nasdaq = NasdaqListings(market)
        sharadar = SharadarSource(market)
        eastmoney = EastmoneySource(market)
        for src in (twse, yahoo, fugle, nasdaq, sharadar, eastmoney):
            market.registry.add(src)
        await market.start(load_catalogs=False)
        market.identity.seed_builtin_benchmarks()
        try:
            # Resolve built-in ^TWII and ^TPEX (both bare and TW: prefixed)
            r_twii = (await market.instruments.resolve({"text": "^TWII"}))["instrument"]
            r_twii_pref = (await market.instruments.resolve({"text": "TW:^TWII"}))["instrument"]
            r_tpex = (await market.instruments.resolve({"text": "^TPEX"}))["instrument"]
            r_tpex_pref = (await market.instruments.resolve({"text": "TW:^TPEX"}))["instrument"]
            assert r_twii["instrumentId"] == r_twii_pref["instrumentId"] and r_twii["mic"] == "XTAI"
            assert r_tpex["instrumentId"] == r_tpex_pref["instrumentId"] and r_tpex["mic"] == "ROCO"

            tsmc_rec = {
                "instrumentId": "vi2_" + "2" * 32, "identityVersion": 2, "venueId": "TW",
                "symbol": "2330.TW", "displaySymbol": "2330.TW", "marketType": "spot",
                "assetClass": "equity", "calendarId": "XTAI", "adjustmentEligible": True,
            }

            # Without Fugle key: Yahoo covers ^TWII & 2330.TW, excludes ^TPEX; twse beats yfinance for quotes
            assert [s for s, _ in market.registry.rank(r_tpex, "bars", "1d")] == []
            assert [s for s, _ in market.registry.rank(r_twii, "bars", "1d")] == ["yfinance"]
            assert [s for s, _ in market.registry.rank(tsmc_rec, "bars", "1d")] == ["yfinance"]
            assert [s for s, _ in market.registry.rank(tsmc_rec, "quotes", history=False)] == ["twse", "yfinance"]

            # Configure Fugle & Sharadar keys
            await market.admin.configure("fugle", {"apiKey": "free-key-1"}, allow_secrets=True, defer_switch=True)
            await market.admin.configure("sharadar", {"apiKey": "sh-key"}, allow_secrets=True, defer_switch=True)

            # With Fugle key: ^TPEX ranks fugle #1; 2330.TW 1d ranks yfinance (1997) > fugle (2010);
            # 2330.TW 5m ranks fugle (2023-05-23) > yfinance (P60D); quotes ranks fugle (realtime) > twse
            assert [s for s, _ in market.registry.rank(r_tpex, "bars", "1d")] == ["fugle"]
            assert [s for s, _ in market.registry.rank(r_tpex, "quotes", history=False)] == ["fugle", "twse"]
            assert [s for s, _ in market.registry.rank(tsmc_rec, "bars", "1d")] == ["yfinance", "fugle"]
            assert [s for s, _ in market.registry.rank(tsmc_rec, "bars", "5m")] == ["fugle", "yfinance"]
            assert [s for s, _ in market.registry.rank(tsmc_rec, "quotes", history=False)] == ["fugle", "twse", "yfinance"]

            # Directory deduplication by (market, family):
            # TW/listings picks ONLY twse; US keeps BOTH nasdaqtrader (listings) & sharadar (delisted_listings);
            # CN keeps eastmoney (bse_listings).
            dirs = market.instruments.directories()
            tw_dirs = [d for d in dirs if d[1] == "TW"]
            assert tw_dirs == [("twse", "TW", "listings")]
            assert ("nasdaqtrader", "US", "listings") in dirs
            assert ("sharadar", "US", "delisted_listings") in dirs
            assert ("eastmoney", "CN", "bse_listings") in dirs

            # Disabling twse falls back smoothly to fugle for TW/listings
            market.registry.set_enabled("twse", False)
            assert [d for d in market.instruments.directories() if d[1] == "TW"] == [("fugle", "TW", "listings")]

            # Free Fugle key probing /snapshot/quotes/TSE gets JSON 403 -> cached locally, NEVER rejects fugle!
            egress.add(
                lambda url, _p: "/snapshot/quotes/TSE" in url,
                {"message": "Forbidden", "statusCode": 403},
                status=403,
            )
            assert await fugle.fetch_snapshot_quotes("TSE") is None
            assert egress.count("/snapshot/quotes/TSE") == 1
            # Second call hits local negative cache (zero extra HTTP calls)
            assert await fugle.fetch_snapshot_quotes("TSE") is None
            assert egress.count("/snapshot/quotes/TSE") == 1
            assert market.registry.entry("fugle").rejected is None
            assert market.registry.usable(market.registry.entry("fugle")) is True

            # Reconfiguring a new key resets snapshot probe cache and preserves top-level response date
            await market.admin.configure("fugle", {"apiKey": "paid-key-2"}, allow_secrets=True, defer_switch=True)
            egress.add(
                lambda url, _p: "/snapshot/quotes/TSE" in url,
                {"date": "2026-12-24", "data": [{"symbol": "2330", "closePrice": 2065.0}]},
            )
            snap = await fugle.fetch_snapshot_quotes("TSE")
            assert snap == [{"symbol": "2330", "closePrice": 2065.0, "date": "2026-12-24"}]
            assert await fugle.supports_snapshot_quotes() is True
        finally:
            await market.close()

    run(scenario())


def test_twse_mis_coalescing_cache_and_shield_cancellation_isolation(tmp_path):
    """Concurrent single-symbol quotes() coalesce into 1 MIS HTTP call, cache hits avoid network, and timeout on one waiter never cancels another."""
    async def scenario():
        egress = ReplayEgress()
        egress.add("getStockInfo.jsp", lambda _url, params: {
            "msgArray": [
                {
                    "ex": tok.split("_", 1)[0],
                    "c": tok.split("_", 1)[1].split(".", 1)[0],
                    "d": "20261224", "z": "100.00", "y": "98.00", "v": "50", "tlong": "1798089000000",
                }
                for tok in params["ex_ch"].split("|")
            ]
        })
        market = Market(None, tmp_path, egress=egress, sources=[])
        twse = TwseSource(market)
        twse._mis_coalesce_window = 0.05
        market.registry.add(twse)
        await market.start(load_catalogs=False)
        try:
            syms = [f"{2300 + i}.TW" for i in range(10)]
            market.instruments.ingest(
                [
                    {
                        "type": "listing", "market": "TW", "code": s, "name": s,
                        "assetClass": "equity", "securityType": "common_stock",
                        "currency": "TWD", "mic": "XTAI", "calendarId": "XTAI",
                    }
                    for s in syms
                ],
                "twse",
            )
            targets = [
                Target((await market.instruments.resolve({"text": s}))["instrument"], [])
                for s in syms
            ]

            # 1. 10 concurrent single-symbol registry.call("twse", "quotes", [t], ...) coalesce into 1 MIS request!
            results = await asyncio.gather(*(
                market.registry.call("twse", "quotes", [tgt], "rolling_24h")
                for tgt in targets
            ))
            assert egress.count("getStockInfo.jsp") == 1
            for tgt, res in zip(targets, results, strict=True):
                assert res[tgt.instrument["instrumentId"]]["quote"]["price"] == "100"

            # 2. Immediate follow-up within 4.5s TTL serves from short-TTL per-symbol quote cache (0 extra requests!)
            cached_res = await market.registry.call("twse", "quotes", [targets[0]], "rolling_24h")
            assert cached_res[targets[0].instrument["instrumentId"]]["quote"]["price"] == "100"
            assert egress.count("getStockInfo.jsp") == 1

            # 3. asyncio.shield: waiter 1 timing out on a slow shared MIS batch MUST NOT cancel waiter 2!
            twse._mis_cache.clear()
            release_http = asyncio.Event()
            orig_json = egress.json
            slow_calls = 0

            async def slow_json(source_id, url, **kwargs):
                nonlocal slow_calls
                if "getStockInfo.jsp" in url:
                    slow_calls += 1
                    await release_http.wait()
                return await orig_json(source_id, url, **kwargs)

            egress.json = slow_json  # type: ignore[method-assign]

            w1 = asyncio.create_task(asyncio.wait_for(twse.quotes("twse", [targets[0]], "rolling_24h"), timeout=0.08))
            w2 = asyncio.create_task(twse.quotes("twse", [targets[1]], "rolling_24h"))
            # Wait for w1 to time out while the coalesced HTTP request is still in-flight
            with pytest.raises(TimeoutError):
                await w1
            # Release the upstream response; w2 must succeed cleanly from that single shared HTTP call!
            release_http.set()
            r2 = await w2
            assert slow_calls == 1
            assert r2[targets[1].instrument["instrumentId"]]["quote"]["price"] == "100"
        finally:
            await market.close()

    run(scenario())


def test_v03x_tw_startup_migration_preserves_ids_merges_data_and_flips_adjustment(tmp_path):
    """Simulate a v0.3.x database with IX0001.TW, IX0043.TWO, duplicate ^TWII, adjustmentEligible=False, and late listedFrom."""
    from modules.market.backend.identity import IdentityStore
    from modules.market.backend.store import DocumentStore, SeriesStore

    root = tmp_path / "legacy_market"
    identity = IdentityStore(root / "identity.sqlite")
    store = SeriesStore(root)
    act_docs = DocumentStore(root, "actions")

    legacy_twii_id = "vi2_" + "1" * 32
    legacy_tpex_id = "vi2_" + "2" * 32
    dup_twii_id = "vi2_" + "3" * 32
    tsmc_id = "vi2_" + "4" * 32
    late_listed = str(xtai_mid("2024-01-02"))
    true_listed = str(xtai_mid("1994-09-05"))

    def insert_raw(iid: str, code: str, name: str, asset: str, mic: str, adj: bool, listed: str | None = None):
        rec = {
            "instrumentId": iid, "identityVersion": 2, "venueId": "TW", "symbol": code,
            "displaySymbol": code, "marketType": "spot", "assetClass": asset,
            "base": None, "quote": None, "settle": None, "contractOrientation": "none",
            "contractSize": None, "expiry": None, "strike": None, "optionSide": None,
            "underlyingSymbol": None, "retiredAt": None, "calendarId": "XTAI",
            "adjustmentEligible": adj, "name": name, "currency": "TWD", "mic": mic, "active": True,
        }
        if listed is not None:
            rec["listedFrom"] = listed
        db = identity.db()
        db.execute(
            "insert into instruments(id, kind, market, code, name, asset_class, active, record, created) "
            "values(?,?,?,?,?,?,?,?,?)",
            (iid, "listing", "TW", code, name, asset, 1, json.dumps(rec), 100),
        )
        db.execute("insert into codes(market, code, start, end, id, name) values(?,?,?,?,?,?)",
                   ("TW", code, -100, None, iid, name))

    insert_raw(legacy_twii_id, "IX0001.TW", "發行量加權股價指數", "index", "XTAI", False)
    insert_raw(legacy_tpex_id, "IX0043.TWO", "櫃買指數", "index", "ROCO", False)
    insert_raw(dup_twii_id, "^TWII", "TAIEX", "index", "XTAI", False)
    insert_raw(tsmc_id, "2330.TW", "台積電", "equity", "XTAI", False, listed=late_listed)

    # Put a stored series and an actions doc on dup_twii_id to verify migration moves them to legacy_twii_id
    day0 = xtai_mid("2024-07-01")
    close0 = int(calendars.session_closes("XTAI", np.asarray([np.datetime64("2024-07-01", "D")]))[0])
    dup_key = SeriesKey(dup_twii_id, "ohlcv", "last", "regular", "1d")
    store.write(
        dup_key,
        {
            "time": np.asarray([day0], dtype=np.int64),
            "close_time": np.asarray([close0], dtype=np.int64),
            "open": np.asarray([23000.0]), "high": np.asarray([23100.0]),
            "low": np.asarray([22900.0]), "close": np.asarray([23050.0]), "volume": np.asarray([1000.0]),
        },
        fetched=[(day0, day0 + DAY_NS)], source="yfinance", revision=1,
    )
    act_docs.write(dup_twii_id, {"revision": 1, "spans": [], "rows": [{"exDate": str(day0), "kind": "split", "ratio": "1"}], "source": "yfinance"})
    identity.close()

    # Boot Market -> triggers migrate_tw_listings(store=self.store) synchronously in __init__
    market = Market(None, root, egress=ReplayEgress(), sources=[])
    try:
        assert market.identity.find_code("TW", "^TWII") == legacy_twii_id
        assert market.identity.find_code("TW", "IX0001.TW") == legacy_twii_id
        assert market.identity.find_code("TW", "^TPEX") == legacy_tpex_id
        assert market.identity.find_code("TW", "IX0043.TWO") == legacy_tpex_id
        assert market.identity.survivor(dup_twii_id) == legacy_twii_id

        twii_rec = market.identity.record(legacy_twii_id)
        tpex_rec = market.identity.record(legacy_tpex_id)
        assert twii_rec["symbol"] == "^TWII" and twii_rec["mic"] == "XTAI"
        assert tpex_rec["symbol"] == "^TPEX" and tpex_rec["mic"] == "ROCO"

        # Series & actions migrated from dup_twii_id -> legacy_twii_id
        migrated_key = SeriesKey(legacy_twii_id, "ohlcv", "last", "regular", "1d")
        assert market.store.pointer(migrated_key) is not None
        assert market.store.pointer(dup_key) is None
        assert len(market.actions.read(legacy_twii_id)["rows"]) == 1
        assert market.actions.documents.read_uncached(dup_twii_id) is None

        # Persisted adjustmentEligible flipped False -> True for TW equity
        tsmc = market.identity.record(tsmc_id)
        assert tsmc["adjustmentEligible"] is True

        # Upserting official catalog with earlier listedFrom (1994-09-05) overrides late 2024-01-02 via min()
        market.identity.upsert_listings(
            "TW",
            [{"code": "2330.TW", "name": "台積電", "assetClass": "equity", "listedFrom": true_listed}],
            source="twse",
        )
        assert market.identity.record(tsmc_id)["listedFrom"] == true_listed

        # Idempotency: re-running migration does zero work
        second = market.identity.migrate_tw_listings(store=market.store)
        assert second == {"indices": 0, "merged": 0, "adjustmentFlipped": 0}
    finally:
        run(market.close())
