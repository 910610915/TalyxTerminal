"""Regression unit tests for v0.3.0 A-class hard bugs:

1. Precious metals: clean Bid/Ask mid rounding (no IEEE-754 float tails, half-pip preserved),
   Swissquote BBO mid rounding, backward year paging in DukascopySource._daily_history (newest
   year first, 404 on newest year stepping back to year - 1, base case year == start_dt.year),
   and instruments.terms priceIncrement for XAUUSD / XAGUSD / MT5.
2. Footprint auto sub-timeframe coverage: partial 1m coverage (1/20 days) falls back to 1h
   covering all 20 days; fill timeout on 1m falls back cleanly to coarser sub-timeframe;
   disjoint partial coverage merges per target bar without gaps.
3. Market persisted Problem dynamic re-localization: English catalog failure persisted in SQLite
   re-localizes to zh-CN when active UI language is zh-CN.
"""

from __future__ import annotations

import asyncio
import lzma
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import orjson
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend import bars
from modules.market.backend import public_results as outputs
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.microstructure import normalize_trade_side
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.precious import (
    DukascopySource,
    combine_bid_ask_candles,
    decode_bi5_candles,
    parse_swissquote_bbo,
)
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, ohlcv_series


def _pack_bi5_day(day_offset: int, o_raw: int, c_raw: int, l_raw: int, h_raw: int, vol: float = 10.0) -> bytes:
    rec = struct.pack(">5If", day_offset * 86400, o_raw, c_raw, l_raw, h_raw, vol)
    return lzma.compress(rec)


# ── 1. Precious Metals: rounding, backward paging, and terms priceIncrement ─


def test_precious_combine_and_swissquote_rounding_strips_float_noise():
    mon_ns = int(datetime(2026, 11, 2, 12, 0, tzinfo=UTC).timestamp()) * NS
    # (513.838 + 513.840) / 2.0 == 513.8389999999999 in IEEE-754 float64!
    # (513.838 + 513.839) / 2.0 == 513.8385 (half-pip must be preserved!)
    bid_rec = struct.pack(">5If", 0, 513838, 513838, 513830, 513850, 5.0)
    ask_rec = struct.pack(">5If", 0, 513840, 513839, 513832, 513852, 5.0)
    cols = combine_bid_ask_candles(
        decode_bi5_candles(lzma.compress(bid_rec), mon_ns, point_scale=1000.0),
        decode_bi5_candles(lzma.compress(ask_rec), mon_ns, point_scale=1000.0),
        60 * NS,
        point_scale=1000.0,
    )
    assert len(cols["time"]) == 1
    assert repr(float(cols["open"][0])) == "513.839"
    assert repr(float(cols["close"][0])) == "513.8385"
    assert repr(float(cols["low"][0])) == "513.831"
    assert repr(float(cols["high"][0])) == "513.851"
    wire = bars.to_wire(cols)
    assert wire["open"][0] == "513.839"
    assert wire["close"][0] == "513.8385"

    sq = parse_swissquote_bbo([
        {"ts": 1762000000000, "spreadProfilePrices": [
            {"spreadProfile": "prime", "bid": 513.838, "ask": 513.840},
        ]},
    ])
    assert sq is not None
    assert repr(sq["mid"]) == "513.839"


def test_dukascopy_daily_history_pages_backward_and_handles_newest_year_404(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        try:
            src: DukascopySource = market.registry.entry("dukascopy").source
            requested_years: list[int] = []

            # Simulate 2026 returning 404 (not published yet), while 2025 & 2024 have data.
            payloads: dict[int, tuple[bytes, bytes]] = {
                2025: (
                    _pack_bi5_day(5, 2700000, 2710000, 2690000, 2720000),
                    _pack_bi5_day(5, 2700200, 2710200, 2690200, 2720200),
                ),
                2024: (
                    _pack_bi5_day(5, 2050000, 2060000, 2040000, 2070000),
                    _pack_bi5_day(5, 2050200, 2060200, 2040200, 2070200),
                ),
            }

            async def fake_fetch_bi5(url: str) -> bytes | None:
                # URL format: .../XAUUSD/{year:04d}/{BID|ASK}_candles_day_1.bi5
                parts = url.split("/")
                year = int(parts[-2])
                side = parts[-1]
                if side.startswith("BID"):
                    requested_years.append(year)
                pair = payloads.get(year)
                if pair is None:
                    return None
                return pair[0] if side.startswith("BID") else pair[1]

            src._fetch_bi5 = fake_fetch_bi5

            xau_id = market.identity.find_code("FX", "XAUUSD")
            assert xau_id is not None
            rec = market.identity.record(xau_id)
            assert rec is not None
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
            plan = market.data.plan(rec, series, None)
            assert plan.source_id == "dukascopy"

            start = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp()) * NS
            end = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp()) * NS
            fill_res = await market.data.fill(plan, start, end, limit=20)
            assert fill_res.state == "done"
            # Must request newest year first: 2026 (404 -> step back) -> 2025 -> 2024!
            assert requested_years == [2026, 2025, 2024]

            stored = market.store.read(plan.key, start, end)
            assert bars.length(stored) == 2
            assert float(stored["close"][0]) == pytest.approx(2060.1)
            assert float(stored["close"][1]) == pytest.approx(2710.1)

            # Direct single-year base case returns fetched_start=None.
            target = market.data.target(rec, "production", "dukascopy")
            h_single = await src.history(
                "dukascopy",
                target,
                "bars",
                "1d",
                "last",
                int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * NS,
                int(datetime(2025, 12, 31, tzinfo=UTC).timestamp()) * NS,
            )
            assert h_single.fetched_start is None
            assert h_single.next is None
            assert bars.length(h_single.columns) == 1
        finally:
            await market.close()

    asyncio.run(run())


def test_terms_exposes_price_increment_for_precious_metals_and_mt5(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        try:
            xau_id = market.identity.find_code("FX", "XAUUSD")
            xag_id = market.identity.find_code("FX", "XAGUSD")
            assert xau_id is not None and xag_id is not None

            ans = await market.terms.read({
                "instruments": [market.identity.record(xau_id), market.identity.record(xag_id)],
            })
            by_id = {item["instrumentId"]: item for item in ans["items"]}
            assert by_id[xau_id]["priceIncrement"] == "0.01"
            assert "priceIncrement" not in by_id[xau_id]["unavailable"]
            assert by_id[xag_id]["priceIncrement"] == "0.001"
            assert "priceIncrement" not in by_id[xag_id]["unavailable"]

            # MT5 CFD instrument exposes tickSize / point as priceIncrement cleanly.
            mt5_src = market.registry.entry("mt5").source
            mt5_src._specs["DemoSrv"] = {
                "server": "DemoSrv",
                "observedAt": "2026-11-01T00:00:00Z",
                "symbols": {
                    "XAUUSD": {
                        "name": "XAUUSD",
                        "digits": 2,
                        "point": 0.01,
                        "tickSize": 0.01,
                        "contractSize": 100.0,
                        "volumeMin": 0.01,
                        "volumeStep": 0.01,
                        "volumeMax": 100.0,
                    },
                },
            }
            mt5_id = market.identity.upsert_listings(
                "mt5:DemoSrv",
                [{
                    "code": "XAUUSD",
                    "displaySymbol": "XAUUSD",
                    "nativeId": "XAUUSD",
                    "name": "Gold CFD",
                    "marketType": "cfd",
                    "assetClass": "precious_metal",
                    "currency": "USD",
                    "calendarId": "FX_24_5",
                }],
                source="mt5",
            )[0]
            mt5_ans = await market.terms.read({"instruments": [market.identity.record(mt5_id)]})
            assert mt5_ans["items"][0]["priceIncrement"] == "0.01"
        finally:
            await market.close()

    asyncio.run(run())


# ── 2. Footprint Auto Sub-Timeframe Coverage ────────────────────────────────


def _make_sub_ohlcv(day_opens: list[int], per_day: int, step_ns: int, base_price: float = 200.0) -> dict[str, np.ndarray]:
    times: list[int] = []
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    vols: list[float] = []
    for d_idx, day_open in enumerate(day_opens):
        for k in range(per_day):
            t = day_open + k * step_ns
            px = base_price + d_idx * 0.5 + (k % 3) * 0.1
            times.append(t)
            opens.append(px)
            highs.append(px + 0.4)
            lows.append(px - 0.3)
            closes.append(px + 0.2)
            vols.append(100.0)
    t_arr = np.asarray(times, dtype=np.int64)
    return {
        "time": t_arr,
        "close_time": t_arr + step_ns,
        "open": np.asarray(opens, dtype=np.float64),
        "high": np.asarray(highs, dtype=np.float64),
        "low": np.asarray(lows, dtype=np.float64),
        "close": np.asarray(closes, dtype=np.float64),
        "volume": np.asarray(vols, dtype=np.float64),
    }


def test_footprint_auto_partial_1m_falls_back_to_full_1h(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            aapl_id = market.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="test",
            )[0]
            rec = market.identity.record(aapl_id)
            assert rec is not None

            # 20 trading days in 2026-09 (regular US equity sessions).
            start_dt = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
            end_dt = datetime(2026, 9, 30, 23, 59, tzinfo=UTC)
            start_ns = int(start_dt.timestamp()) * NS
            end_ns = int(end_dt.timestamp()) * NS
            from modules.market.backend import calendars
            opens, closes = calendars.bar_grid("XNYS", "1d", start_ns, end_ns, "regular")
            assert len(opens) >= 18

            # Store 1m bars covering ONLY the last 1 day (simulating partial Yahoo 1m),
            # and store 1h bars covering ALL trading days in the window.
            key_1m = SeriesKey(aapl_id, "ohlcv", "last", "regular", "1m")
            key_1h = SeriesKey(aapl_id, "ohlcv", "last", "regular", "1h")
            one_day_1m = _make_sub_ohlcv([int(opens[-1])], per_day=30, step_ns=60 * NS)
            all_days_1h = _make_sub_ohlcv([int(o) for o in opens], per_day=6, step_ns=3600 * NS)
            market.store.write(key_1m, one_day_1m, fetched=[(int(opens[-1]), int(closes[-1]))], source="yfinance")
            market.store.write(key_1h, all_days_1h, fetched=[(int(opens[0]), int(closes[-1]))], source="yfinance")

            sub_tf, _sub_key, sub_cols, _sig = await market.microstructure._read_footprint_sub_bars(
                rec,
                "1d",
                DAY_NS,
                "regular",
                int(opens[0]),
                int(closes[-1]),
                environment="production",
                now=int(closes[-1]) + DAY_NS,
                allow_fill=False,
                target_opens=opens,
                target_closes=closes,
            )
            assert sub_tf == "1h"
            assert bars.length(sub_cols) == len(opens) * 6

            # End-to-end read_footprint(mode="auto") must produce footprint bars for EVERY day (no 19 plain + 1 footprint).
            fp = await market.microstructure.read_footprint({
                "symbol": aapl_id,
                "timeframe": "1d",
                "mode": "auto",
                "start": "2026-09-01",
                "end": "2026-09-30",
                "priceStep": 0.5,
            })
            assert fp["total"] == len(opens)
        finally:
            await market.close()

    asyncio.run(run())


def test_footprint_auto_fill_timeout_on_1m_falls_back_to_coarser_sub_timeframe(tmp_path: Path):
    async def run():
        base_day = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
        day_opens = [int((base_day + timedelta(days=i)).timestamp()) * NS for i in range(15)]
        start_ns = day_opens[0]
        end_ns = day_opens[-1] + DAY_NS
        partial_1m = _make_sub_ohlcv(day_opens[-2:], per_day=10, step_ns=60 * NS, base_price=60_000.0)
        full_5m = _make_sub_ohlcv(day_opens, per_day=12, step_ns=5 * 60 * NS, base_price=60_000.0)

        class Timeout1mSource(Source):
            id = "mockcrypto"
            descriptor = {
                "name": "MockCrypto",
                "sourceIds": ["mockcrypto"],
                "kinds": ["bars"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["history"],
            }

            async def describe(self, source_id: str) -> dict:
                return coverage([
                    row(
                        {"venues": ["mockcrypto"], "assetClasses": ["crypto"]},
                        "bars",
                        [("1m", "2025-01-01", 1000), ("5m", "2025-01-01", 1000)],
                    ),
                ], concurrency=1, rpm=None)

            async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None,
                              price_basis: str, start: int, end: int, archive=None) -> History:
                if timeframe == "1m":
                    # Simulate writing partial data then hanging past fill_timeout_s.
                    key_1m = SeriesKey(target.instrument["instrumentId"], "ohlcv", "last", "continuous", "1m")
                    self.market.store.write(key_1m, partial_1m, source=source_id)
                    await asyncio.sleep(5.0)
                    return History(partial_1m)
                if timeframe == "5m":
                    return History(full_5m)
                return History(bars.empty(), empty_reason="source_has_none")

        market = Market(None, tmp_path / "m", sources=[])
        src = Timeout1mSource(market)
        market.registry.add(src)
        await market.registry.refresh("mockcrypto")
        try:
            btc_id = market.identity.upsert_contracts("mockcrypto", [{
                "venueId": "mockcrypto",
                "symbol": "BTC/USDT",
                "displaySymbol": "BTCUSDT",
                "marketType": "spot",
                "assetClass": "crypto",
                "base": "BTC",
                "quote": "USDT",
                "contractOrientation": "none",
                "calendarId": "24_7",
                "adjustmentEligible": False,
            }])[0]
            rec = market.identity.record(btc_id)
            assert rec is not None
            t_opens = np.asarray(day_opens, dtype=np.int64)
            t_closes = t_opens + DAY_NS

            sub_tf, _sub_key, sub_cols, _sig = await market.microstructure._read_footprint_sub_bars(
                rec,
                "1d",
                DAY_NS,
                "continuous",
                start_ns,
                end_ns,
                environment="production",
                now=end_ns + DAY_NS,
                allow_fill=True,
                target_opens=t_opens,
                target_closes=t_closes,
                fill_timeout_s=0.1,
            )
            assert sub_tf == "5m"
            assert bars.length(sub_cols) == 15 * 12
        finally:
            await market.close()

    asyncio.run(run())


# ── 3. Market persisted catalog Problem re-localization in zh-CN ────────────


def test_persisted_english_catalog_error_relocalizes_to_zh_cn(tmp_path: Path):
    prev_lang = sdk_i18n.language()
    market = Market(None, tmp_path / "m", sources=[])
    try:
        sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")
        en_err = MarketError(
            "source_unavailable",
            "Can't reach OKX. Check your network or proxy.",
            source_id="okx",
        )
        market.identity.catalog_state("okx", "contracts", "failed", en_err.problem())

        # User switches UI to zh-CN; persisted English catalog problem must report in Chinese.
        sdk_i18n.set_language("zh-CN")
        with pytest.raises(MarketError) as ei:
            market.instruments._directory_failed("okx")
        assert ei.value.message == "连不上 OKX，检查网络或代理"

        states = market.instruments.venue_states({})
        okx_state = next(s for s in states if s["venue"] == "okx")
        assert okx_state["problem"]["message"] == "连不上 OKX，检查网络或代理"
    finally:
        sdk_i18n.set_language(prev_lang)
        asyncio.run(market.close())

# ── Precious metals single-key replacement, merge, and footprint budget/reconnect ──

def _pf_daily_bars(start_day: str, closes: list[float], *, volumes: list[float] | None = None,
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


def _pf_recent_start_day(count: int) -> str:
    return (datetime.now(UTC) - timedelta(days=max(count, 1) + 3)).date().isoformat()


def _pf_seed_equity(market: Market, market_code: str, code: str, name: str, *, closes: list[float]) -> str:
    row_rec = {
        "code": code,
        "name": name,
        "assetClass": "equity",
        "currency": "CNY" if market_code == "CN" else "USD",
    }
    iid = market.identity.upsert_listings(market_code, [row_rec], source="test")[0]
    key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
    market.store.write(key, _pf_daily_bars(_pf_recent_start_day(len(closes)), closes), source="test")
    return iid


def _pf_seed_crypto_perp(market: Market, venue: str, base: str, *, closes: list[float]) -> str:
    sym = f"{base}/USDT:USDT"
    iid = market.identity.upsert_contracts(venue, [{
        "venueId": venue,
        "symbol": sym,
        "displaySymbol": f"{base}USDT.P",
        "marketType": "swap",
        "assetClass": "crypto",
        "base": base,
        "quote": "USDT",
        "settle": "USDT",
        "contractOrientation": "linear",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }])[0]
    market.store.write(SeriesKey(iid, "ohlcv", "last", "continuous", "1d"),
                       _pf_daily_bars(_pf_recent_start_day(len(closes)), closes), source=venue)
    return iid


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

            # Explicit replaceSource=True on 1m switches ONLY 1m to Dukascopy and leaves 1d intact!
            s_1m = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
            plan_1m = market.data.plan(rec, s_1m, None, source_override="dukascopy", replace_source=True)
            assert plan_1m.source_id == "dukascopy" and plan_1m.replace_source == "yfinance" and plan_1m.key == key_1m
            t1 = t0 + 60 * NS
            new_1m = {
                "time": np.asarray([t1], dtype=np.int64),
                "close_time": np.asarray([t1 + 60 * NS], dtype=np.int64),
                "open": np.asarray([2610.0]), "high": np.asarray([2612.0]),
                "low": np.asarray([2609.0]), "close": np.asarray([2611.0]), "volume": np.asarray([25.0]),
            }
            market.store.replace(key_1m, new_1m, [[t1, t1 + 60 * NS, "have"]], "dukascopy")

            assert market.store.pointer(key_1m)["source"] == "dukascopy"
            assert market.store.read(key_1m, None, None)["time"].tolist() == [t1]
            # 1d yfinance series MUST remain completely intact!
            ptr_1d = market.store.pointer(key_1d)
            assert ptr_1d is not None and ptr_1d["source"] == "yfinance"
            assert market.store.read(key_1d, None, None)["close"][0] == pytest.approx(2605.0)
            # And the one-time v8 migration purges legacy yfinance precious-metal series without touching dukascopy.
            from modules.market.backend.entry import purge_legacy_yfinance_precious_series

            assert purge_legacy_yfinance_precious_series(market.root, market.store) == 1
            assert market.store.pointer(key_1d) is None
            assert market.store.pointer(key_1m)["source"] == "dukascopy"
        finally:
            await market.close()

    asyncio.run(scenario())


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

    asyncio.run(scenario())


def test_read_footprint_20k_budget_and_cn_inferred_side_kind(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            btc_id = _pf_seed_crypto_perp(market, "binance", "BTC", closes=[60_000.0, 61_000.0])
            btc_rec = market.identity.record(btc_id)
            end_ns = now_ns()
            start_ns = end_ns - 24 * 3600 * NS
            # 1,440 1-minute bars × 3 trades/bar = 4,320 trades across a full 24h day
            t_list, p_list, s_list, side_list = [], [], [], []
            base_min = start_ns - (start_ns % (60 * NS)) + 60 * NS
            for m_idx in range(1440):
                bt = base_min + m_idx * 60 * NS
                if bt >= end_ns:
                    break
                for k in range(3):
                    t_list.append(bt + k * 5 * NS)
                    p_list.append(60_000.0 + k * 10.0)
                    s_list.append(1.5 + k * 0.5)
                    side_list.append(1 if k % 2 == 0 else -1)
            market.microstructure.write_trades(btc_rec, {
                "time": np.asarray(t_list, dtype=np.int64),
                "price": np.asarray(p_list, dtype=np.float64),
                "size": np.asarray(s_list, dtype=np.float64),
                "side": np.asarray(side_list, dtype=np.int8),
            }, source="binance")

            # Default call (start omitted) MUST fit under 20,000 chars and paginate cleanly
            res = await market.microstructure.read_footprint({
                "symbol": "binance:BTC/USDT:USDT",
                "timeframe": "1m",
                "priceStep": 10.0,
            })
            validated = outputs.FootprintResult.model_validate(res)
            wire_bytes = orjson.dumps(res)
            assert len(wire_bytes) < 20_000
            assert validated.total is not None and validated.total > 100
            assert len(validated.bars) > 0
            assert validated.nextCursor is not None

            # Follow nextCursor for earlier bars
            page2 = await market.microstructure.read_footprint({
                "symbol": "binance:BTC/USDT:USDT",
                "timeframe": "1m",
                "priceStep": 10.0,
                "cursor": validated.nextCursor,
            })
            assert len(orjson.dumps(page2)) < 20_000
            assert page2["bars"]
            assert int(page2["bars"][-1]["time"]) < int(res["bars"][0]["time"])

            # CN sideKind MUST be "inferred" (use explicit XSHG session window so test is wall-clock independent)
            assert normalize_trade_side("CN", "B") == (1, "inferred")
            assert normalize_trade_side("CN", "S") == (-1, "inferred")
            cn_id = _pf_seed_equity(market, "CN", "600519.SH", "贵州茅台", closes=[1500.0, 1510.0])
            cn_rec = market.identity.record(cn_id)
            cn_base = 1_704_247_500 * NS  # 2024-01-03 02:05:00 UTC = 10:05 CST (XSHG morning session)
            market.microstructure.write_trades(cn_rec, {
                "time": np.asarray([cn_base + 5 * NS, cn_base + 15 * NS], dtype=np.int64),
                "price": np.asarray([1500.0, 1501.0], dtype=np.float64),
                "size": np.asarray([100.0, 200.0], dtype=np.float64),
                "side": np.asarray([1, -1], dtype=np.int8),
            }, source="tencent")
            cn_fp = await market.microstructure.read_footprint({
                "symbol": cn_id,
                "timeframe": "1m",
                "start": "2024-01-03T02:04:00Z",
                "end": "2024-01-03T02:07:00Z",
                "priceStep": 1.0,
            })
            assert cn_fp["sideKind"] == "inferred"
            assert cn_fp["bars"] and cn_fp["bars"][0]["sideKind"] == "inferred"
        finally:
            await market.close()

    asyncio.run(main())


# ── #19 #3b: footprint_session seeds forming bar & reconnects on MarketError ─

def test_footprint_session_seeds_forming_bar_and_reconnects(tmp_path: Path):
    async def main():
        now = now_ns()
        bucket_open = now - (now % (60 * NS))

        class FakeTradesSource:
            id = "binance"
            source_ids = ("binance",)
            descriptor = {"name": "Binance", "sourceIds": ["binance"], "kinds": ["trades"], "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["live"]}
            key_configured = True

            def __init__(self):
                self.calls = 0
                self.settings: dict[str, Any] = {}

            async def load_secrets(self, source_id: str) -> None:
                return

            async def describe(self, source_id: str) -> dict:
                return {
                    "concurrency": 2,
                    "requestsPerMinute": 120,
                    "rows": [{
                        "scope": {"venues": ["binance"], "assetClasses": ["crypto"]},
                        "kind": "trades",
                        "live": "realtime",
                        "historyRole": "full",
                        "periods": [],
                    }],
                }

            async def live(self, source_id, target, kind, timeframe, price_basis, depth):
                self.calls += 1
                if self.calls == 1:
                    yield {"type": "subscribed"}
                    yield {"type": "trade", "id": "live-1", "time": bucket_open + 20 * NS, "price": 60_010.0, "size": 3.0, "side": "buy"}
                    raise MarketError("source_unavailable", "WS disconnected", source_id=source_id)
                yield {"type": "subscribed"}
                yield {"type": "trade", "id": "live-2", "time": bucket_open + 30 * NS, "price": 60_010.0, "size": 2.0, "side": "sell"}
                await asyncio.sleep(10)

            async def close(self) -> None:
                return

        fake_src = FakeTradesSource()
        market = Market(None, tmp_path / "m", sources=[fake_src])
        market.microstructure._reconnect_backoff = (0.01,)
        try:
            await market.registry.refresh("binance")
            btc_id = _pf_seed_crypto_perp(market, "binance", "BTC", closes=[60_000.0])
            btc_rec = market.identity.record(btc_id)
            # Seed prior stored trade inside the current forming bucket
            market.microstructure.write_trades(btc_rec, {
                "time": np.asarray([bucket_open + 5 * NS], dtype=np.int64),
                "price": np.asarray([60_000.0], dtype=np.float64),
                "size": np.asarray([4.0], dtype=np.float64),
                "side": np.asarray([1], dtype=np.int8),
            }, source="binance")

            seen: list[dict[str, Any]] = []
            stream = market.microstructure.footprint_session({"instrument": btc_rec, "timeframe": "1m", "priceStep": 10.0})
            async for item in stream:
                seen.append(item)
                if len([x for x in seen if x["type"] == "bar"]) >= 2:
                    break
            await stream.aclose()

            bars_seen = [x["bar"] for x in seen if x["type"] == "bar"]
            statuses = [x for x in seen if x["type"] == "status"]
            # First live bar MUST include prior stored trade (4.0) + live-1 (3.0) = 7.0 (not wiped to 3.0!)
            assert bars_seen[0]["volume"] == pytest.approx(7.0)
            assert any(s.get("state") == "degraded" for s in statuses)
            # Second live bar after reconnect MUST retain 7.0 + live-2 (2.0) = 9.0!
            assert bars_seen[1]["volume"] == pytest.approx(9.0)
            assert fake_src.calls == 2
        finally:
            await market.close()

    asyncio.run(main())


def test_footprint_reconnect_backfill_dedupes_buffered_overlap_without_dropping_duplicate_live_prints(tmp_path: Path):
    async def main():
        now = now_ns()
        bucket_open = now - (now % (60 * NS))
        overlap_ts = bucket_open + 1_000
        missed_ts = overlap_ts + 1_000

        class GapSource:
            id = "binance"
            source_ids = ("binance",)
            descriptor = {"name": "Binance", "sourceIds": ["binance"], "kinds": ["trades"], "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["live"]}
            key_configured = True

            def __init__(self):
                self.calls = 0
                self.settings: dict[str, Any] = {}

            async def load_secrets(self, source_id: str) -> None:
                return

            async def describe(self, source_id: str) -> dict:
                return {
                    "concurrency": 2,
                    "requestsPerMinute": 120,
                    "rows": [{"scope": {"venues": ["binance"], "assetClasses": ["crypto"]}, "kind": "trades", "live": "realtime", "historyRole": "full", "periods": []}],
                }

            async def live(self, source_id, target, kind, timeframe, price_basis, depth):
                self.calls += 1
                if self.calls == 1:
                    yield {"type": "subscribed"}
                    # Two legitimate identical live prints at different IDs must both be preserved (2 x 1.5 = 3.0).
                    yield {"type": "trade", "id": "t1", "time": overlap_ts, "price": 60_000.0, "size": 1.5, "side": "buy"}
                    yield {"type": "trade", "id": "t2", "time": overlap_ts, "price": 60_000.0, "size": 1.5, "side": "buy"}
                    gap_emitted["on"] = True
                    yield {"type": "gap", "problem": {"code": "source_unavailable", "message": "drop"}}
                    return
                yield {"type": "subscribed"}
                await asyncio.sleep(10)

            async def close(self) -> None:
                return

        gap_emitted = {"on": False}
        market = Market(None, tmp_path / "m_bf", sources=[GapSource()])
        market.microstructure._reconnect_backoff = (0.01,)
        try:
            await market.registry.refresh("binance")
            btc_id = _pf_seed_crypto_perp(market, "binance", "BTC", closes=[60_000.0])
            btc_rec = market.identity.record(btc_id)

            async def fake_ensure(record, start, end, **_kwargs):
                if not gap_emitted["on"]:
                    return
                # Flush overlapping buffered trade (1.5) + missed outage trade (4.0) into store.
                market.microstructure.write_trades(
                    record,
                    {
                        "time": np.asarray([overlap_ts, missed_ts], dtype=np.int64),
                        "price": np.asarray([60_000.0, 60_000.0], dtype=np.float64),
                        "size": np.asarray([1.5, 4.0], dtype=np.float64),
                        "side": np.asarray([1, 1], dtype=np.int8),
                    },
                    source="binance",
                )

            market.microstructure.ensure_footprint_trades = fake_ensure

            seen: list[dict[str, Any]] = []
            stream = market.microstructure.footprint_session({"instrument": btc_rec, "timeframe": "1m", "priceStep": 10.0})
            async for ev in stream:
                seen.append(ev)
                if ev.get("type") == "status" and ev.get("state") == "subscribed" and len([x for x in seen if x["type"] == "bar"]) >= 2:
                    break
            await stream.aclose()

            bars_seen = [x["bar"] for x in seen if x["type"] == "bar"]
            assert [round(b["volume"], 6) for b in bars_seen] == [1.5, 3.0, 7.0]
        finally:
            await market.close()

    asyncio.run(main())

