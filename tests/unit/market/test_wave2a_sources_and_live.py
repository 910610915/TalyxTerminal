"""Self-contained Wave 2A regression tests:
- Crypto funding/OI depth & stitching (7 venues no P90D, OKX 1h/1d, Bybit full OI, Bitget v3 OI,
  Coin-M OI continuity, Binance funding sec/ms dedupe, single-row intervalHours, Gate funding until,
  late-1s funding grace, Gate deals/hourly order_book, Binance monthly aggTrades/RATIOS/option/premium/filler,
  Binance forward aggTrades REST, Bybit recent-trade & gzip EOF check, CCXT burst/clock/mixed quotes,
  Binance mark/index WS isolation)
- Dukascopy + Swissquote FX expansion & all 5 stitching fixes
- Yahoo HK research, price_basis guard, delayed bar forming
- Tardis marketTypes restriction & unkeyed estimate hint
- Live streaming stability (midnight tail bar, settle span, WsPool rotation race, Consumer/forming,
  FATAL payment_required, Gate OI history_only, notify_history_updated, quote-driven temporary bar)
- MT5 defects (quotes periods, chartMode==1 trades filter, 13 timeframes, live spread, timezoneRule
  hot-reload + autumn DST fold, maxbars 1m depth, startup rollover + single reconnect catch_up,
  non-FX MT5 calendar gap guard)
"""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import lzma
import struct
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from modules.market.backend import bars, calendars, common, live
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS
from modules.market.backend.live_parts.quote_bar import QuoteBarDriver
from modules.market.backend.sources import (
    binance_files,
    bybit_files,
    crypto_live,
    gate_files,
    stream,
)
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.sources.mt5 import (
    _TIMEFRAMES,
    Mt5Source,
    mt5_uses_24_5_gap_calendar,
    server_to_utc_ns_array,
    server_to_utc_sec,
)
from modules.market.backend.sources.precious import (
    DukascopySource,
    _align_dukascopy_daily_fx,
    canonical_dukascopy_code,
)
from modules.market.backend.sources.tardis import TardisSource
from modules.market.backend.sources.yahoo import YahooSource
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, ohlcv_series

MS = 1_000_000
MINUTE = 60 * NS
HOUR = 3600 * NS


class _Clock:
    def __init__(self, value: int):
        self.value = value

    def __call__(self) -> int:
        return self.value


@pytest.fixture
def fixed_clock(monkeypatch):
    clk = _Clock(int(datetime(2026, 6, 10, 12, 0, tzinfo=UTC).timestamp()) * NS)
    common.set_clock(clk)
    monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "*"})
    yield clk
    common.set_clock(None)


def _pack_bi5_day(day_offset: int, o_raw: int, c_raw: int, l_raw: int, h_raw: int, vol: float = 10.0) -> bytes:
    return lzma.compress(struct.pack(">5If", day_offset * 86400, o_raw, c_raw, l_raw, h_raw, vol))


# ── 1. Crypto funding, OI, archives, REST, and WS fixes ─────────────────────


def test_crypto_funding_and_oi_depth_and_okx_bitget_declarations(tmp_path: Path, fixed_clock):
    async def run():
        market = Market(None, tmp_path / "m_crypto_desc")
        await market.start(load_catalogs=False)
        try:
            src: CryptoSource = market.registry.entry("binance").source
            for venue in ("bybit", "bitget", "htx", "kucoin", "mexc", "hyperliquid", "kraken"):
                cov = await src.describe(venue)
                fr_rows = [r for r in cov["rows"] if r["kind"] == "funding_rate"]
                assert fr_rows, f"{venue} missing funding_rate"
                depth = fr_rows[0]["periods"][0]["depth"]
                assert depth != "P90D", f"{venue} still hard-capped at P90D"

            # OKX OI supports 5m, 1h, 1d; Bybit OI has no P30D cap; Bitget has OI history.
            okx_cov = await src.describe("okx")
            okx_oi = next(r for r in okx_cov["rows"] if r["kind"] == "open_interest")
            assert {p["timeframe"]: p["depth"] for p in okx_oi["periods"]} == {
                "5m": "P5D", "1h": "P60D", "1d": "P1040D",
            }
            bybit_cov = await src.describe("bybit")
            bybit_oi = next(r for r in bybit_cov["rows"] if r["kind"] == "open_interest")
            assert bybit_oi["periods"][0]["depth"] == "2020-03-25"
            bitget_cov = await src.describe("bitget")
            bitget_oi = next(r for r in bitget_cov["rows"] if r["kind"] == "open_interest")
            assert bitget_oi["periods"][0]["depth"] == "P90D"

            # Binance declares monthly aggTrades archive, RATIOS 30d REST, and option marketType.
            bin_cov = await src.describe("binance")
            swap_trades = next(
                r for r in bin_cov["rows"]
                if r["kind"] == "trades" and "swap" in (r["scope"].get("marketTypes") or [])
            )
            archive_units = [a["unit"] for a in swap_trades["periods"][0]["archives"]]
            assert archive_units == ["month", "day"]
            ratio_row = next(r for r in bin_cov["rows"] if r["kind"] == "long_short_account_ratio")
            assert ratio_row["periods"][0]["depth"] == "P30D"
            assert any(
                r["kind"] == "bars" and "option" in (r["scope"].get("marketTypes") or [])
                for r in bin_cov["rows"]
            )

            # Deribit/Kraken/Hyperliquid no longer advertise fake mark/index bases.
            for venue in ("deribit", "kraken", "hyperliquid"):
                vcov = await src.describe(venue)
                bases = {b for r in vcov["rows"] if r["kind"] == "bars" for b in (r.get("priceBases") or [])}
                assert bases == {"last"}, f"{venue} advertised {bases}"
        finally:
            await market.close()

    asyncio.run(run())


def test_coinm_oi_continuity_and_binance_funding_dedupe_and_single_row_interval(tmp_path: Path, fixed_clock):
    # Coin-M OI consistency between daily metrics archive and REST/live open_interest_values.
    inst = {
        "instrumentId": "vi1_btcusd_cm",
        "venueId": "binance",
        "symbol": "BTC/USD:BTC",
        "nativeId": "BTCUSD_PERP",
        "marketType": "swap",
        "contractOrientation": "inverse",
        "contractSize": "100",
    }
    csv_rows = [["2026-05-01 00:05:00", "BTCUSD_PERP", "50000", "50.0", "", "", "", ""]]
    arch_cols = binance_files._metric_columns(csv_rows, "open_interest", inverse=True, contract_size=100.0)
    assert float(arch_cols["value"][0]) == pytest.approx(50.0)
    assert float(arch_cols["valueQuote"][0]) == pytest.approx(5_000_000.0)

    rest_base, rest_quote = crypto_live.open_interest_values(
        {"openInterestAmount": 50000.0, "openInterestValue": 50.0},
        inst,
    )
    assert rest_base == pytest.approx(50.0)
    assert rest_quote == pytest.approx(5_000_000.0)

    # Binance funding REST (ms) aligns to whole seconds like archive, and single-row append preserves 4h interval.
    async def run():
        market = Market(None, tmp_path / "m_fund")
        await market.start(load_catalogs=False)
        try:
            t0 = int(datetime(2026, 6, 10, 4, 0, 0, tzinfo=UTC).timestamp()) * NS
            t1 = int(datetime(2026, 6, 10, 8, 0, 0, tzinfo=UTC).timestamp()) * NS
            key = SeriesKey(inst["instrumentId"], "funding_rate", "last", "continuous", "8h")
            market.store.write(
                key,
                {
                    "time": np.asarray([t0], dtype=np.int64),
                    "rate": np.asarray([0.0001], dtype=np.float64),
                    "intervalHours": np.asarray([4.0], dtype=np.float64),
                },
                fetched=[(t0, t0 + 1)],
                source="binance",
                revision=1,
            )
            src: CryptoSource = market.registry.entry("binance").source

            class _FakeClient:
                markets = {"BTC/USD:BTC": {"id": "BTCUSD_PERP", "symbol": "BTC/USD:BTC"}}

                async def fetch_funding_rate_history(self, symbol, since, limit, params=None):
                    # 17 ms late timestamp from Binance REST, without explicit interval field
                    return [{"timestamp": t1 // MS + 17, "fundingRate": 0.0002, "info": {}}]

                async def close(self):
                    pass

            src._clients[("binance", "production")] = _FakeClient()
            target = Target(inst, [])
            hist = await src._funding("binance", target, t0 + NS, t1 + HOUR)
            assert int(hist.columns["time"][0]) == t1  # floored to whole second matching archive
            assert float(hist.columns["intervalHours"][0]) == pytest.approx(4.0)

            # Empty funding response 1 second after settlement near now must NOT return source_has_none.
            class _EmptyClient:
                markets = {"BTC/USD:BTC": {"id": "BTCUSD_PERP", "symbol": "BTC/USD:BTC"}}

                async def fetch_funding_rate_history(self, symbol, since, limit, params=None):
                    return []

                async def close(self):
                    pass

            src._clients[("bybit", "production")] = _EmptyClient()
            now = fixed_clock()
            late_hist = await src._funding("bybit", target, now - 5 * MINUTE, now + NS)
            assert late_hist.empty_reason is None
            assert late_hist.fetched_start == now + NS
        finally:
            await market.close()

    asyncio.run(run())


def test_gate_files_deals_and_hourly_orderbook_and_binance_filler_and_bybit_eof(tmp_path: Path, fixed_clock):
    # 1. Gate deals gzip parsing (futures signed size)
    raw_deals = gzip.compress(b"1780000000.1,10,50000.0\n1780000001.2,-5,49999.0\n")
    fut_inst = {"marketType": "swap", "settle": "USDT", "contractOrientation": "linear", "contractSize": "0.01"}
    parsed = gate_files.parse_gate_deals_gz(raw_deals, fut_inst)
    assert len(parsed["time"]) == 2
    assert parsed["side"].tolist() == [1, -1]
    assert parsed["size"].tolist() == pytest.approx([0.1, 0.05])

    # 2. Gate hourly order_book URL format + missing archive (file=None) does not crash unsupported.
    async def run():
        requested_urls: list[str] = []

        class _FakeEgress:
            async def request(self, source_id, url, **kwargs):
                requested_urls.append(url)
                body = gzip.compress(b"1780272000000,bid,100.0,2.0\n1780272000000,ask,100.5,3.0\n")
                return 200, body, {}

        fake_src = SimpleNamespace(egress=_FakeEgress())
        gf = gate_files.GateFiles(fake_src)
        rec = {"marketType": "swap", "settle": "USDT", "nativeId": "BTC_USDT", "symbol": "BTC/USDT:USDT"}
        target = Target(rec, [])
        day_start = int(datetime(2026, 6, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
        h_none = await gf.history(target, "order_book", "1m", "last", day_start, day_start + HOUR, None)
        assert h_none.missing is True
        h_ob = await gf.history(target, "order_book", "1m", "last", day_start, day_start + 2 * HOUR, ("day", day_start))
        assert len(h_ob.columns["time"]) >= 1
        assert any("BTC_USDT-2026060100.csv.gz" in u for u in requested_urls)
        assert any("BTC_USDT-2026060101.csv.gz" in u for u in requested_urls)

        # 3. Binance mark/index/premium flat 1m archive bars are NOT deleted by filler().
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("BTCUSDT-1m-2026-05-01.csv", f"{day_start // MS},100,100,100,100,0,0,0,0,0,0,0\n")
        zip_bytes = buf.getvalue()

        class _BinEgress:
            async def request(self, source_id, url, **kwargs):
                return 200, zip_bytes, {}

        bf = binance_files.BinanceFiles(SimpleNamespace(market=SimpleNamespace(root=tmp_path), egress=_BinEgress()))
        h_mark = await bf._file("futures/um", "BTCUSDT", "bars", "1m", "mark", ("day", day_start), day_start, day_start + DAY_NS, None, None)
        assert bars.length(h_mark.columns) == 1
        assert h_mark.none == []

    asyncio.run(run())

    # 4. BybitTradesParser detects truncated gzip missing EOF trailer.
    full_gz = gzip.compress(b"timestamp,symbol,side,size,price\n1780000000.0,BTCUSDT,Buy,1.0,60000.0\n")
    truncated = full_gz[:-10]
    parser = bybit_files.BybitTradesParser({"marketType": "swap", "contractOrientation": "linear"})
    parser.feed(truncated)
    with pytest.raises(zlib.error):
        parser.finish()


def test_binance_trades_forward_pagination_and_okx_mixed_quotes_and_ccxt_live_fixes(tmp_path: Path, fixed_clock):
    async def run():
        market = Market(None, tmp_path / "m_crypto_rest")
        await market.start(load_catalogs=False)
        try:
            src: CryptoSource = market.registry.entry("binance").source
            t0 = int(datetime(2026, 6, 10, 10, 0, tzinfo=UTC).timestamp()) * NS
            calls: list[dict] = []

            class _BinTradesClient:
                markets = {"BTC/USDT": {"id": "BTCUSDT", "symbol": "BTC/USDT", "type": "spot"}}

                async def fetch_trades(self, symbol, since, limit, params=None):
                    calls.append(dict(params or {}))
                    if "startTime" in (params or {}):
                        # Return 1000 trades in first minute, forcing forward fromId continuation.
                        return [
                            {"id": str(100 + i), "timestamp": t0 // MS + i, "price": 60000.0, "amount": 0.1,
                             "side": "buy", "info": {"m": False}}
                            for i in range(1000)
                        ]
                    if (params or {}).get("fromId") == 1100:
                        return [
                            {"id": "1100", "timestamp": (t0 + 45 * MINUTE) // MS, "price": 60100.0, "amount": 0.2,
                             "side": "sell", "info": {"m": True}}
                        ]
                    return []

                async def close(self):
                    pass

            src._clients[("binance", "production")] = _BinTradesClient()
            inst = {"instrumentId": "vi1_btc", "venueId": "binance", "symbol": "BTC/USDT", "marketType": "spot"}
            hist = await src._binance_trades_history(Target(inst, []), t0, t0 + HOUR)
            assert len(hist.columns["time"]) == 1001
            assert calls[0]["startTime"] == t0 // MS
            assert calls[1] == {"fromId": 1100}  # walked FORWARD, not backward!

            # OKX mixed spot + swap quotes split into separate fetch_tickers batches.
            okx_batches: list[list[str]] = []

            class _OkxClient:
                has = {"fetchTickers": True}
                markets = {
                    "BTC/USDT": {"id": "BTC-USDT", "symbol": "BTC/USDT", "type": "spot", "linear": False, "inverse": False},
                    "BTC/USDT:USDT": {"id": "BTC-USDT-SWAP", "symbol": "BTC/USDT:USDT", "type": "swap", "linear": True, "inverse": False},
                    "ETH/USDT": {"id": "ETH-USDT", "symbol": "ETH/USDT", "type": "spot", "linear": False, "inverse": False},
                    "ETH/USDT:USDT": {"id": "ETH-USDT-SWAP", "symbol": "ETH/USDT:USDT", "type": "swap", "linear": True, "inverse": False},
                }

                async def fetch_tickers(self, symbols):
                    okx_batches.append(list(symbols))
                    return {s: {"last": 100.0, "timestamp": t0 // MS} for s in symbols}

                async def close(self):
                    pass

            src._clients[("okx", "production")] = _OkxClient()
            targets = [
                Target({"instrumentId": "i1", "symbol": "BTC/USDT"}, []),
                Target({"instrumentId": "i2", "symbol": "BTC/USDT:USDT"}, []),
                Target({"instrumentId": "i3", "symbol": "ETH/USDT"}, []),
                Target({"instrumentId": "i4", "symbol": "ETH/USDT:USDT"}, []),
            ]
            q_out = await src.quotes("okx", targets, "rolling_24h")
            assert len(okx_batches) == 2
            assert all("quote" in q_out[tid] for tid in ("i1", "i2", "i3", "i4"))

            # ccxt_observations does NOT truncate >100 trades; ccxt_bars does NOT close by local wall clock.
            class _ProClient:
                id = "bybit"

                async def watch_trades(self, symbol):
                    return [{"id": str(i), "timestamp": t0 // MS + i, "price": 100.0, "amount": 1.0, "side": "buy"} for i in range(150)]

                def __init__(self):
                    self._n = 0

                async def watch_ohlcv(self, symbol, tf, since, limit, params):
                    self._n += 1
                    if self._n == 1:
                        # Local clock is 2 hours ahead of t0, yet exchange only sent t0 -> MUST remain forming!
                        return [[t0 // MS, 100, 101, 99, 100.5, 10]]
                    return [[t0 // MS, 100, 102, 99, 101.5, 25], [(t0 + MINUTE) // MS, 101.5, 102, 101, 101.8, 3]]

            pro = _ProClient()
            obs = crypto_live.ccxt_observations(pro, "BTC/USDT", "trades", 0)
            _sub = await anext(obs)
            ev = await anext(obs)
            assert len(ev["rows"]) == 150
            await obs.aclose()

            bar_gen = crypto_live.ccxt_bars(pro, "BTC/USDT", "1m", {})
            _sub2 = await anext(bar_gen)
            b1 = await anext(bar_gen)
            assert b1["closed"] is False  # NOT closed by local clock!
            b2 = await anext(bar_gen)
            assert b2["closed"] is True and b2["row"]["close"] == 101.5  # closed ONLY after t0+1m arrived!
            await bar_gen.aclose()
        finally:
            await market.close()

    asyncio.run(run())


# ── 2. Dukascopy FX expansion & 5 stitching fixes ───────────────────────────


def test_dukascopy_fx_expansion_and_five_stitching_fixes(tmp_path: Path, fixed_clock):
    # 1. FX expansion + manifest has "fx"
    manifest = json.loads((Path(__file__).resolve().parents[3] / "modules/market/talyx.module.json").read_text("utf-8"))
    duka_entry = next(x for x in manifest["provides"]["market.data_source"] if x["id"] == "dukascopy")
    assert "fx" in duka_entry["descriptor"]["assetClasses"]
    for pair in ("EURUSD", "USDJPY", "GBPUSD", "AUDUSD", "USDCAD", "USDCHF", "USDCNH"):
        assert canonical_dukascopy_code(pair) == pair

    # 2. Sunday ghost bar dropped by _align_dukascopy_daily_fx
    sun_ns = int(datetime(2026, 6, 7, 0, 0, tzinfo=UTC).timestamp()) * NS  # Sunday
    mon_ns = int(datetime(2026, 6, 8, 0, 0, tzinfo=UTC).timestamp()) * NS  # Monday
    raw_daily = {
        "time": np.asarray([sun_ns, mon_ns], dtype=np.int64),
        "close_time": np.asarray([sun_ns + DAY_NS, mon_ns + DAY_NS], dtype=np.int64),
        "open": np.asarray([1.10, 1.11]),
        "high": np.asarray([1.105, 1.12]),
        "low": np.asarray([1.095, 1.105]),
        "close": np.asarray([1.102, 1.115]),
        "volume": np.asarray([5.0, 100.0]),
    }
    aligned = _align_dukascopy_daily_fx(raw_daily)
    assert bars.length(aligned) == 1
    assert float(aligned["close"][0]) == pytest.approx(1.115)

    # 3. Cross-day fetch including today does NOT poison today as "have", and Jan 1 daily bar is NOT clipped.
    async def run():
        market = Market(None, tmp_path / "m_duka", sources=[])
        market.registry.add(DukascopySource(market))
        await market.start(load_catalogs=False)
        try:
            src: DukascopySource = market.registry.entry("dukascopy").source
            eur_id = market.identity.find_code("FX", "EURUSD")
            if eur_id is None:
                cands, _ = await src.catalog("dukascopy", {}, "production", None)
                eur_id = market.identity.upsert_listings("FX", cands, source="dukascopy")[0]
                eur_id = market.identity.find_code("FX", "EURUSD")
            rec = market.identity.record(eur_id)
            assert rec is not None and rec["assetClass"] == "fx"

            today_start = int(datetime(2026, 6, 10, 0, 0, tzinfo=UTC).timestamp()) * NS
            yest_start = today_start - DAY_NS

            async def fake_day_1m(code, scale, day, *, use_http=False):
                if day.day == 10:
                    return None  # today's bundle not published yet
                return {
                    "time": np.asarray([yest_start], dtype=np.int64),
                    "close_time": np.asarray([yest_start + MINUTE], dtype=np.int64),
                    "open": np.asarray([1.10]), "high": np.asarray([1.11]),
                    "low": np.asarray([1.09]), "close": np.asarray([1.105]), "volume": np.asarray([10.0]),
                }

            src._day_1m = fake_day_1m
            target = Target(rec, [])
            h_cross = await src.history("dukascopy", target, "bars", "1m", "last", yest_start, today_start + 6 * HOUR)
            assert h_cross.unavailable and h_cross.unavailable[0][0] == today_start
            assert h_cross.fetched_start == today_start

            # Jan 1 daily bar preservation across multi-year backward paging (2025-01-01 opens 2024-12-31 22:00 UTC).
            jan1_2025 = _pack_bi5_day(0, 110000, 110500, 109500, 111000)

            async def fake_fetch_bi5(url: str) -> bytes | None:
                if "/2025/" in url:
                    return jan1_2025
                return None

            src._fetch_bi5 = fake_fetch_bi5
            series_1d = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
            plan_1d = market.data.plan(rec, series_1d, None)
            s_multi = int(datetime(2024, 6, 1, tzinfo=UTC).timestamp()) * NS
            e_multi = int(datetime(2025, 6, 1, tzinfo=UTC).timestamp()) * NS
            await market.data.fill(plan_1d, s_multi, e_multi, limit=10)
            stored_1d = market.store.read(plan_1d.key, s_multi, e_multi)
            assert bars.length(stored_1d) == 1
            jan1_fx_open = int(calendars.daily_times(calendars.FX_24_5, np.asarray([np.datetime64("2025-01-01", "D")]))[0][0])
            assert int(stored_1d["time"][0]) == jan1_fx_open
        finally:
            await market.close()

    asyncio.run(run())


# ── 3. Yahoo & Tardis fixes ─────────────────────────────────────────────────


def test_yahoo_hk_research_delayed_bar_and_tardis_restrictions(tmp_path: Path, fixed_clock):
    async def run():
        market = Market(None, tmp_path / "m_yh_td")
        await market.start(load_catalogs=False)
        try:
            yh: YahooSource = market.registry.entry("yfinance").source
            cov = await yh.describe("yfinance")
            cls_row = next(r for r in cov["rows"] if r["kind"] == "classification")
            sh_row = next(r for r in cov["rows"] if r["kind"] == "shares")
            assert "HK" in cls_row["scope"]["markets"]
            assert "HK" in sh_row["scope"]["markets"]

            # Delayed intraday bar must stay closed=False on first poll when delayed by 15m.
            now = fixed_clock()
            bar_open = now - 17 * MINUTE  # 11:43 -> [11:43, 11:48), while delayed clock is 11:45!
            async def fake_chart(symbol, params, *, missing_ok=False):
                return {
                    "meta": {"exchangeDataDelayedBy": 15, "regularMarketTime": (now - 15 * MINUTE) // NS},
                    "timestamp": [bar_open // NS],
                    "indicators": {"quote": [{"open": [10.0], "high": [10.5], "low": [9.9], "close": [10.2], "volume": [100.0]}]},
                }
            yh._chart = fake_chart
            inst = {"instrumentId": "vi2_hk", "venueId": "HK", "symbol": "00700.HK", "calendarId": "24_7"}
            gen = yh.live("yfinance", Target(inst, []), "bars", "5m")
            _sub = await anext(gen)
            bar_ev = await anext(gen)
            assert bar_ev["closed"] is False
            await gen.aclose()

            # Tardis restricts marketTypes (never matches "option") and unkeyed Tardis never hijacks auto routing.
            td: TardisSource = market.registry.entry("tardis").source
            td_cov = await td.describe("tardis")
            for r in td_cov["rows"]:
                assert "marketTypes" in r["scope"]
                assert "option" not in r["scope"]["marketTypes"]
            assert td.note("tardis", "trades") is not None
            assert market.registry.is_unkeyed_paid(market.registry.entry("tardis")) is True
            from vocabulary.instruments import MarketInstrument, market_data_series
            btc_inst = MarketInstrument(
                identityVersion=1, venueId="binance", symbol="BTC/USDT", displaySymbol="BTC/USDT",
                assetClass="crypto", marketType="spot", calendarId="24_7",
                base="BTC", quote="USDT", contractOrientation="none",
            ).to_dict()
            plan = market.data.plan(
                btc_inst, market_data_series(MarketInstrument.from_wire(btc_inst), "trades"), start=now - 30 * DAY_NS
            )
            assert plan.source_id != "tardis"
        finally:
            await market.close()

    asyncio.run(run())


# ── 4. Live streaming, WsPool rotation race, midnight tail bar, settle, quote-driven bar ──


def test_wspool_rotation_race_delivers_subscribed_after_old_connection_dies():
    async def run():
        gate = asyncio.Event()

        class _FakeWs:
            def __init__(self, idx: int):
                self.idx = idx
                self.closed = False
                self.q: asyncio.Queue = asyncio.Queue()

            async def send_str(self, msg):
                pass

            async def receive(self):
                return await self.q.get()

            async def close(self):
                self.closed = True

        sockets: list[_FakeWs] = []

        class _FakeEgress:
            async def websocket(self, sid, url, heartbeat=None):
                ws = _FakeWs(len(sockets))
                sockets.append(ws)
                if ws.idx == 1:
                    await gate.wait()
                return ws

        pool = stream.WsPool(
            _FakeEgress(), "binance", "wss://fake",
            route=lambda data: [("btcusdt@kline_1m", {"type": "bar", "closed": False, "row": {"c": data}})],
            subscribe=lambda keys: ["sub"],
            unsubscribe=lambda keys: ["unsub"],
            rotate_after=0.02,
            heartbeat=5.0,
        )
        try:
            q = await pool.subscribe("btcusdt@kline_1m")
            # Deliver first frame on conn 0
            sockets[0].q.put_nowait(SimpleNamespace(type="TEXT", data="1"))
            ev1 = await asyncio.wait_for(q.get(), 1.0)
            ev2 = await asyncio.wait_for(q.get(), 1.0)
            assert ev1["type"] == "subscribed" and ev2["type"] == "bar"

            # Wait until rotation starts opening conn 1, then kill conn 0 mid-rotation!
            for _ in range(50):
                if len(sockets) == 2:
                    break
                await asyncio.sleep(0.01)
            assert len(sockets) == 2
            sockets[0].q.put_nowait(SimpleNamespace(type="CLOSED", data=None))
            gap_ev = await asyncio.wait_for(q.get(), 1.0)
            assert gap_ev["type"] == "gap"

            # Now allow conn 1 to finish opening and send its first frame -> MUST emit "subscribed"!
            gate.set()
            await asyncio.sleep(0.02)
            sockets[1].q.put_nowait(SimpleNamespace(type="TEXT", data="2"))
            seen_types = []
            for _ in range(3):
                item = await asyncio.wait_for(q.get(), 1.0)
                seen_types.append(item["type"])
                if "subscribed" in seen_types:
                    break
            assert "subscribed" in seen_types
        finally:
            await pool.close()

    asyncio.run(run())


def test_live_midnight_tail_bar_and_settle_span_and_quote_bar_driver_and_notify(tmp_path: Path, fixed_clock):
    assert "payment_required" in live.FATAL

    async def run():
        # 1. History-only A-share (Sina) + Tencent quote drives forming temporary bar without writing to store!
        class _FakeSina(Source):
            id = "sina"
            descriptor = {"name": "Sina", "sourceIds": ["sina"], "kinds": ["bars"], "assetClasses": ["equity"],
                          "credentials": "none", "paid": False, "supports": ["history"]}

            async def describe(self, source_id):
                return coverage([row({"markets": ["CN"]}, "bars", [("1d", "2020-01-01", 1000)], price_bases=["last"])],
                                concurrency=1, rpm=60)

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                d_open = int(calendars.daily_times("XSHG", np.asarray([np.datetime64("2026-06-09", "D")]))[0][0])
                d_close = int(calendars.daily_times("XSHG", np.asarray([np.datetime64("2026-06-09", "D")]))[1][0])
                return History({
                    "time": np.asarray([d_open], dtype=np.int64),
                    "close_time": np.asarray([d_close], dtype=np.int64),
                    "open": np.asarray([100.0]), "high": np.asarray([102.0]),
                    "low": np.asarray([99.0]), "close": np.asarray([101.0]), "volume": np.asarray([1000.0]),
                })

        class _FakeTencent(Source):
            id = "tencent"
            descriptor = {"name": "Tencent", "sourceIds": ["tencent"], "kinds": ["quotes"], "assetClasses": ["equity"],
                          "credentials": "none", "paid": False, "supports": ["live"]}

            async def describe(self, source_id):
                return coverage([row({"markets": ["CN"]}, "quotes", live="realtime")], concurrency=2, rpm=None)

            async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
                yield {"type": "subscribed", "mode": "live"}
                # 2026-06-10 10:00 Shanghai = 02:00 UTC (inside XSHG trading session)
                ts_ns = int(datetime(2026, 6, 10, 2, 0, tzinfo=UTC).timestamp()) * NS
                yield {"type": "ticker", "quote": {"price": "103.5", "last": "103.5", "asOf": str(ts_ns), "delayed": False}}
                await asyncio.sleep(0.02)
                yield {"type": "ticker", "quote": {"price": "104.2", "last": "104.2", "asOf": str(ts_ns + 5 * NS), "delayed": False}}
                await asyncio.sleep(60)

        # Set clock to 2026-06-10 10:01 Shanghai (02:01 UTC) while market is open
        fixed_clock.value = int(datetime(2026, 6, 10, 2, 1, tzinfo=UTC).timestamp()) * NS
        market = Market(None, tmp_path / "m_quote_bar", sources=[])
        market.registry.add(_FakeSina(market))
        market.registry.add(_FakeTencent(market))
        await market.start(load_catalogs=False)
        try:
            cn_id = market.identity.upsert_listings(
                "CN", [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity", "calendarId": "XSHG"}],
                source="sina",
            )[0]
            rec = market.identity.record(cn_id)
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
            session = await market.sessions._session({"instrument": rec, "series": series.to_dict()})
            assert isinstance(session._quote_driver, QuoteBarDriver)
            consumer = session.add()

            # Drain initial replace + wait for forming updates driven by Tencent quote
            got_update = None
            for _ in range(10):
                item = await asyncio.wait_for(consumer.next(), 2.0)
                if item["type"] == "update" and item["row"]["close"] == "104.2":
                    got_update = item
                    break
            assert got_update is not None
            assert got_update["row"]["open"] == "103.5"
            assert got_update["row"]["high"] == "104.2"

            # Verify QuoteBarDriver NEVER wrote temporary forming bar to store!
            stored = market.store.read(session.plan.key, 0, fixed_clock() + DAY_NS)
            today_open = int(calendars.daily_times("XSHG", np.asarray([np.datetime64("2026-06-10", "D")]))[0][0])
            assert today_open not in stored["time"].tolist()

            # Verify notify_history_updated pushes _replace to active sessions.
            market.sessions.notify_history_updated([session.plan.key])
            ev_rep = await asyncio.wait_for(consumer.next(), 1.0)
            assert ev_rep["type"] == "replace"
            session.remove(consumer)
        finally:
            await market.close()

    asyncio.run(run())


def test_missing_midnight_tail_bar_still_emits_daily_bar_and_settle_uses_full_close_time(tmp_path: Path, fixed_clock):
    async def run():
        market = Market(None, tmp_path / "m_midnight")
        await market.start(load_catalogs=False)
        try:
            inst_id = market.identity.upsert_contracts("binance", [{
                "identityVersion": 1, "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                "base": "BTC", "quote": "USDT", "settle": None, "marketType": "spot", "assetClass": "crypto",
                "contractOrientation": "none", "contractSize": None, "expiry": None, "strike": None,
                "optionSide": None, "underlyingSymbol": None, "retiredAt": None, "calendarId": "24_7",
                "adjustmentEligible": False, "nativeId": "BTCUSDT", "active": True,
            }])[0]
            rec = market.identity.record(inst_id)
            day1 = int(datetime(2026, 6, 9, 0, 0, tzinfo=UTC).timestamp()) * NS
            day2 = day1 + DAY_NS
            fixed_clock.value = day2 + 2 * MINUTE

            series_1d = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
            plan_1d = market.data.plan(rec, series_1d, None)
            plan_1m = live.Plan(
                rec, series_1d, "bars",
                SeriesKey(inst_id, "ohlcv", "last", "continuous", "1m"), "1m", "binance", None,
            )
            sess = live.SeriesSession(market.sessions, (series_1d.seriesId, "production"), rec, series_1d, plan_1d, "production", 10, None)
            up = live.Upstream(market.sessions, ("binance", inst_id), "binance", rec, plan_1m, "production")
            up.subscribed = True
            up.sessions.add(sess)
            sess.upstream = up
            sess.live_plan = plan_1m
            sess.window.done.set()

            # Feed 23:58 bar of Day 1, skip 23:59 (missing midnight tail bar!), then deliver 00:00 of Day 2!
            await up.on_bar({
                "time": day2 - 2 * MINUTE, "close_time": day2 - MINUTE,
                "open": 100.0, "high": 105.0, "low": 98.0, "close": 102.0, "volume": 10.0,
            }, True)
            await up.on_bar({
                "time": day2, "close_time": day2 + MINUTE,
                "open": 103.0, "high": 104.0, "low": 102.5, "close": 103.5, "volume": 5.0,
            }, True)

            # Day 1 MUST be emitted (last_closed == day1) and Day 1 MUST be in sess.holes!
            assert sess.last_closed == day1
            assert any(a <= day1 < b for a, b in sess.holes)

            # Verify Upstream.settle() calls data.fill with full [time, close_time), not time + 1ns.
            fill_calls: list[tuple[int, int]] = []

            async def fake_fill(plan, s, e, limit=None):
                fill_calls.append((s, e))
                return live.Fill("done")

            market.data.fill = fake_fill
            up.provisional = {
                "time": np.asarray([day2 - 5 * MINUTE], dtype=np.int64),
                "close_time": np.asarray([day2 - 4 * MINUTE], dtype=np.int64),
                "open": np.asarray([100.0]), "high": np.asarray([101.0]),
                "low": np.asarray([99.0]), "close": np.asarray([100.5]), "volume": np.asarray([1.0]),
            }
            await up.settle()
            assert fill_calls == [(day2 - 5 * MINUTE, day2 - 4 * MINUTE)]
            await sess.end()
        finally:
            await market.close()

    asyncio.run(run())


# ── 5. MT5 9 defects regressions ────────────────────────────────────────────


def test_mt5_defects_timeframes_quotes_chartmode_spread_fold_hotreload_nonfx(tmp_path: Path, fixed_clock):
    # 1. All 13 timeframes exposed
    for tf in ("2m", "3m", "2h", "6h", "8h", "12h"):
        assert tf in _TIMEFRAMES

    # 2. Autumn DST fold disambiguation (Europe/Athens last Sunday Oct 2026: 2026-10-25 03:00 repeats!)
    # 03:00 EEST (fold=0) is 00:00 UTC; 03:00 EET (fold=1) is 01:00 UTC.
    t_0300_srv = int(datetime(2026, 10, 25, 3, 0, tzinfo=UTC).timestamp())
    assert server_to_utc_sec(t_0300_srv, "eu", fold=0) == int(datetime(2026, 10, 25, 0, 0, tzinfo=UTC).timestamp())
    assert server_to_utc_sec(t_0300_srv, "eu", fold=1) == int(datetime(2026, 10, 25, 1, 0, tzinfo=UTC).timestamp())
    # Chronological array across the repeated hour must map monotonically to 00:30 UTC then 01:00 UTC!
    srv_ms = np.asarray([(t_0300_srv + 1800) * 1000, t_0300_srv * 1000], dtype=np.int64)
    utc_ns = server_to_utc_ns_array(srv_ms, "eu")
    assert int(utc_ns[0]) == int(datetime(2026, 10, 25, 0, 30, tzinfo=UTC).timestamp()) * NS
    assert int(utc_ns[1]) == int(datetime(2026, 10, 25, 1, 0, tzinfo=UTC).timestamp()) * NS

    # 3. Non-FX MT5 symbols do NOT apply FX_24_5 gap calendar
    assert mt5_uses_24_5_gap_calendar({"venueId": "mt5:Demo", "assetClass": "fx"}) is True
    assert mt5_uses_24_5_gap_calendar({"venueId": "mt5:Demo", "assetClass": "crypto"}) is True
    assert mt5_uses_24_5_gap_calendar({"venueId": "mt5:Demo", "assetClass": "precious_metal"}) is False
    assert mt5_uses_24_5_gap_calendar({"venueId": "mt5:Demo", "assetClass": "equity"}) is False

    # 4. describe() quotes periods, maxbars 1m depth, chartMode==0 omits trades, live spread + startup rollover + single reconnect
    async def run():
        exe = tmp_path / "terminal64.exe"
        exe.write_bytes(b"MZ")
        market = Market(None, tmp_path / "m_mt5")
        await market.start(load_catalogs=False)
        try:
            mt5: Mt5Source = market.registry.entry("mt5").source
            mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
            mt5._state["server"] = "BrokerDemo"
            mt5._state["maxbars"] = 100_000
            mt5._specs["BrokerDemo"] = {
                "server": "BrokerDemo",
                "symbols": {"EURUSD": {"name": "EURUSD", "chartMode": 0, "point": 0.00001, "digits": 5}},
            }
            cov = await mt5.describe("mt5")
            assert not any(r["kind"] == "trades" for r in cov["rows"])
            q_row = next(r for r in cov["rows"] if r["kind"] == "quotes")
            assert len(q_row["periods"]) >= 1
            bars_row = next(r for r in cov["rows"] if r["kind"] == "bars")
            p_map = {p["timeframe"]: p["depth"] for p in bars_row["periods"]}
            assert p_map["1m"] > "2025-01-01"  # realistic maxbars depth, NOT static 2010-01-01
            assert p_map["1d"] == "2010-01-01"

            # Live spread column + startup previous bar emitted + single reconnect subscribed + timezoneRule hot-reload.
            t_b1 = int(datetime(2026, 6, 10, 12, 0, tzinfo=UTC).timestamp())
            t_b2 = t_b1 + 60
            t_b4 = t_b1 + 3 * 3600
            poll_step = 0

            class _FakeWorker:
                async def call(self, op, **params):
                    nonlocal poll_step
                    if op == "connect":
                        return {
                            "account": {"server": "BrokerDemo", "login": 1, "currency": "USD"},
                            "terminal": {"maxbars": 100_000, "connected": True},
                        }
                    if op == "rates_last":
                        poll_step += 1
                        if poll_step == 1:
                            return {"connected": True, "rows": [
                                [t_b1, 1.10, 1.11, 1.09, 1.105, 10, 0, 14],
                                [t_b2, 1.105, 1.12, 1.10, 1.115, 5, 0, 16],
                            ]}
                        if poll_step == 2:
                            return {"connected": False, "rows": []}
                        # Hot-change timezoneRule to fixed:2 before poll 3!
                        mt5.settings["timezoneRule"] = "fixed:2"
                        return {"connected": True, "rows": [
                            [t_b4 - 60, 1.12, 1.13, 1.11, 1.125, 8, 0, 12],
                            [t_b4, 1.125, 1.14, 1.12, 1.135, 3, 0, 18],
                        ]}
                    return {}

                async def close(self):
                    pass

            mt5.worker = _FakeWorker()
            mt5.poll_seconds = 0.005
            inst = {"instrumentId": "vi2_mt5_eur", "venueId": "mt5:BrokerDemo", "symbol": "EURUSD",
                    "nativeId": "EURUSD", "assetClass": "fx", "calendarId": "mt5:BrokerDemo"}
            gen = mt5.live("mt5", Target(inst, []), "bars", "1m")
            events = [await anext(gen) for _ in range(7)]
            await gen.aclose()

            # Initial subscribed, startup closed bar b1 (with spread=14*0.00001), forming b2 (spread=16*0.00001)
            assert events[0]["type"] == "subscribed"
            assert events[1]["type"] == "bar" and events[1]["closed"] is True and events[1]["row"]["spread"] == pytest.approx(0.00014)
            assert events[2]["type"] == "bar" and events[2]["closed"] is False and events[2]["row"]["spread"] == pytest.approx(0.00016)
            # Poll 2 disconnect gap, then Poll 3 reconnect emits ONLY ONE subscribed (no duplicate gap+subscribed!)
            assert events[3]["type"] == "gap"
            assert events[4]["type"] == "subscribed"
            assert events[5]["type"] == "bar" and events[5]["closed"] is True
            # Hot-reloaded timezoneRule fixed:2 shifted bar timestamp by -2h!
            assert events[5]["row"]["time"] == (t_b4 - 60 - 7200) * NS
        finally:
            await market.close()

    asyncio.run(run())
