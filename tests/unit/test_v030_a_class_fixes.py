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

import numpy as np
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend import bars
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError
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
