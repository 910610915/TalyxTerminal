"""Focused unit tests for Market trades unit normalization, OKX/Bybit daily archives,
OKX history-trades pagination, footprint auto-stitching via Layers, historical macro backfill,
and high-SNR crypto news coin linking + board surfaces."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import threading
import zipfile
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, iso_of_ns, now_ns
from modules.market.backend.intel import (
    extract_mainstream_coin,
    parse_eastmoney_live_news,
    parse_rss_feed,
    parse_sina_live_news,
    parse_wscn_lives,
)
from modules.market.backend.microstructure import backfill_bar_volumes_from_trades
from modules.market.backend.sources import bybit_files, crypto, crypto_live
from modules.market.backend.sources.base import History, Source, Target, archive, coverage, row
from modules.market.backend.sources.crypto_live import trade_base_size, trade_row
from modules.market.backend.store import SeriesKey
from tests.fixtures.market.replay import ReplayEgress

MS = 1_000_000
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _okx_swap_record() -> dict[str, Any]:
    return {
        "identityVersion": 1,
        "venueId": "okx",
        "symbol": "BTC/USDT:USDT",
        "displaySymbol": "BTC/USDT:USDT",
        "base": "BTC",
        "quote": "USDT",
        "settle": "USDT",
        "marketType": "swap",
        "assetClass": "crypto",
        "contractOrientation": "linear",
        "contractSize": "0.01",
        "expiry": None,
        "strike": None,
        "optionSide": None,
        "underlyingSymbol": None,
        "retiredAt": None,
        "calendarId": "24_7",
        "adjustmentEligible": False,
        "nativeId": "BTC-USDT-SWAP",
        "active": True,
    }


def _bybit_record(market_type: str, orientation: str) -> dict[str, Any]:
    if market_type == "spot":
        return {
            "identityVersion": 1, "venueId": "bybit", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
            "base": "BTC", "quote": "USDT", "settle": None, "marketType": "spot", "assetClass": "crypto",
            "contractOrientation": "none", "contractSize": None, "expiry": None, "strike": None,
            "optionSide": None, "underlyingSymbol": None, "retiredAt": None, "calendarId": "24_7",
            "adjustmentEligible": False, "nativeId": "BTCUSDT", "active": True,
        }
    if orientation == "inverse":
        return {
            "identityVersion": 1, "venueId": "bybit", "symbol": "BTC/USD:BTC", "displaySymbol": "BTC/USD:BTC",
            "base": "BTC", "quote": "USD", "settle": "BTC", "marketType": "swap", "assetClass": "crypto",
            "contractOrientation": "inverse", "contractSize": "1", "expiry": None, "strike": None,
            "optionSide": None, "underlyingSymbol": None, "retiredAt": None, "calendarId": "24_7",
            "adjustmentEligible": False, "nativeId": "BTCUSD", "active": True,
        }
    return {
        "identityVersion": 1, "venueId": "bybit", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT",
        "base": "BTC", "quote": "USDT", "settle": "USDT", "marketType": "swap", "assetClass": "crypto",
        "contractOrientation": "linear", "contractSize": "1", "expiry": None, "strike": None,
        "optionSide": None, "underlyingSymbol": None, "retiredAt": None, "calendarId": "24_7",
        "adjustmentEligible": False, "nativeId": "BTCUSDT", "active": True,
    }


def _make_zip_csv(filename: str, csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, csv_text.encode("utf-8"))
    return buf.getvalue()


class _FakeHttpServer:
    """Tiny local HTTP server recording requests for deterministic Intel / board tests."""

    def __init__(self, handler_fn):
        self.requests: list[tuple[str, dict[str, list[str]]]] = []
        self._handler_fn = handler_fn

    def __enter__(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parts = urlsplit(self.path)
                params = parse_qs(parts.query)
                parent.requests.append((parts.path, params))
                status, ctype, body = parent._handler_fn(parts.path, params)
                raw = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, _fmt, *_args):
                pass

        self._srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._srv.shutdown()
        self._srv.server_close()


# ── 1. trade_base_size + OKX 0.01 conversion (archive + REST + live + backfill) ──


def test_trade_base_size_and_live_trade_row_conversion():
    spot = _bybit_record("spot", "none")
    okx_swap = _okx_swap_record()
    bn_linear = _bybit_record("swap", "linear")
    inverse_100 = {**okx_swap, "contractOrientation": "inverse", "contractSize": "100"}

    assert trade_base_size(spot, 2.5, 60_000.0) == pytest.approx(2.5)
    assert trade_base_size(bn_linear, 2.5, 60_000.0) == pytest.approx(2.5)
    # OKX BTC-USDT-SWAP: 150 contracts * 0.01 = 1.5 BTC (never 150 BTC)
    assert trade_base_size(okx_swap, 150.0, 60_000.0) == pytest.approx(1.5)
    # Inverse $100 contract: 600 contracts * $100 / $60,000 = 1.0 BTC
    assert trade_base_size(inverse_100, 600.0, 60_000.0) == pytest.approx(1.0)

    row_converted = trade_row(
        {"timestamp": 1_700_000_000_000, "price": 60_000.0, "amount": 250.0, "side": "buy", "id": "42"},
        okx_swap,
    )
    assert float(row_converted["amount"]) == pytest.approx(2.5)


def test_ccxt_observations_converts_watch_trades_to_base_units():
    okx_swap = _okx_swap_record()

    class FakeProClient:
        id = "okx"

        async def watch_trades(self, _symbol: str):
            return [
                {"timestamp": 1_700_000_000_000, "price": 60_000.0, "amount": 300.0, "side": "buy", "id": "1"},
                {"timestamp": 1_700_000_001_000, "price": 60_010.0, "amount": 50.0, "side": "sell", "id": "2"},
            ]

    async def run():
        gen = crypto_live.ccxt_observations(FakeProClient(), "BTC/USDT:USDT", "trades", 0, instrument=okx_swap)
        ev1 = await anext(gen)
        ev2 = await anext(gen)
        await gen.aclose()
        assert ev1["type"] == "subscribed"
        assert ev2["type"] == "trades"
        assert float(ev2["rows"][0]["amount"]) == pytest.approx(3.0)
        assert float(ev2["rows"][1]["amount"]) == pytest.approx(0.5)

    asyncio.run(run())


def test_okx_daily_trades_zip_and_backfill_match_kline_volume(tmp_path: Path):
    okx_swap = _okx_swap_record()
    day_utc8 = datetime(2026, 11, 30, 0, 0, tzinfo=_SHANGHAI)
    day_start_ns = int(day_utc8.astimezone(UTC).timestamp()) * NS
    bar_open_ms = (day_start_ns + 3600 * NS) // MS
    bar_open_ns = bar_open_ms * MS

    csv_text = "\n".join([
        "instrument_name,trade_id,side,price,size,created_time,source",
        f"BTC-USDT-SWAP,1001,buy,60000.0,150.0,{bar_open_ms + 1_000},0",
        f"BTC-USDT-SWAP,1002,sell,60010.0,50.0,{bar_open_ms + 2_000},0",
        # Outside [bar_open_ns, bar_open_ns + 60s): should be filtered out
        f"BTC-USDT-SWAP,1003,buy,60020.0,500.0,{bar_open_ms + 90_000},0",
    ])
    zip_bytes = _make_zip_csv("BTC-USDT-SWAP-trades-2026-11-30.zip".replace(".zip", ".csv"), csv_text)

    async def run():
        egress = ReplayEgress()
        egress.add("20261130/BTC-USDT-SWAP-trades-2026-11-30.zip", zip_bytes)
        market = Market(None, tmp_path / "m", sources=[], egress=egress)
        try:
            src = crypto.CryptoSource(market)
            # Declare check: OKX trades declares day-only archive (never month)
            okx_rows = src.files["okx"].declare({"venues": ["okx"]}, [("1m", "2018-01-11", 300, {})])
            trade_rows = [r for r in okx_rows if r["kind"] == "trades" and "swap" in r["scope"].get("marketTypes", [])]
            assert len(trade_rows) == 1
            archives = trade_rows[0]["periods"][0]["archives"]
            assert [a["unit"] for a in archives] == ["day"]
            assert archives[0]["publishDelay"] == "PT2H"
            assert archives[0]["dayZone"] == "+08:00"
            assert trade_rows[0]["periods"][0]["depth"] == "P30D"

            iid = market.identity.upsert_contracts("okx", [okx_swap])[0]
            rec = market.identity.record(iid)
            # Seed a 1m K-line bar whose base volume is 2.0 BTC (1.5 buy + 0.5 sell)
            bar_key = SeriesKey(iid, "ohlcv", "last", "continuous", "1m")
            market.store.write(
                bar_key,
                {
                    "time": np.asarray([bar_open_ns], dtype=np.int64),
                    "close_time": np.asarray([bar_open_ns + 60 * NS], dtype=np.int64),
                    "open": np.asarray([60000.0]),
                    "high": np.asarray([60010.0]),
                    "low": np.asarray([60000.0]),
                    "close": np.asarray([60010.0]),
                    "volume": np.asarray([2.0]),
                },
                fetched=[(bar_open_ns, bar_open_ns + 60 * NS)],
                source="okx",
            )

            hist = await src.history(
                "okx", Target(rec, []), "trades", "1m", "last",
                bar_open_ns, bar_open_ns + 60 * NS, ("day", day_start_ns),
            )
            assert len(hist.columns["time"]) == 2
            assert hist.columns["size"].tolist() == pytest.approx([1.5, 0.5])
            assert hist.columns["side"].tolist() == [1, -1]

            updated = backfill_bar_volumes_from_trades(market.store, iid, hist.columns)
            assert updated == 1
            bar = market.store.read(bar_key)
            assert float(bar["buyVolume"][0]) == pytest.approx(1.5)
            assert float(bar["sellVolume"][0]) == pytest.approx(0.5)
            assert float(bar["buyVolume"][0] + bar["sellVolume"][0]) == pytest.approx(float(bar["volume"][0]))
        finally:
            await market.close()

    asyncio.run(run())


def test_okx_rest_history_trades_backward_pagination_and_unit_scaling(tmp_path: Path):
    okx_swap = _okx_swap_record()
    base_ms = 1_764_600_000_000
    # 250 trades descending from base_ms + 249_000 down to base_ms (1 trade per second, 10 contracts = 0.1 BTC each)
    all_trades = [
        {
            "instId": "BTC-USDT-SWAP",
            "tradeId": str(5000 + i),
            "px": "60000.0",
            "sz": "10",
            "side": "buy" if i % 2 == 0 else "sell",
            "ts": str(base_ms + i * 1000),
        }
        for i in range(250)
    ]
    all_trades_desc = list(reversed(all_trades))
    calls: list[dict[str, str]] = []

    class FakeOkxClient:
        markets = {"BTC/USDT:USDT": {"id": "BTC-USDT-SWAP"}}

        async def publicGetMarketHistoryTrades(self, params: dict[str, str]):  # noqa: N802
            calls.append(dict(params))
            limit = int(params.get("limit", "100"))
            ptype = params.get("type", "1")
            after = params.get("after")
            if ptype == "2":
                cutoff_ms = int(after)
                matched = [r for r in all_trades_desc if int(r["ts"]) < cutoff_ms]
            else:
                cutoff_id = int(after)
                matched = [r for r in all_trades_desc if int(r["tradeId"]) < cutoff_id]
            return {"code": "0", "msg": "", "data": matched[:limit]}

    async def run():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            src = crypto.CryptoSource(market)
            src._clients[("okx", "production")] = FakeOkxClient()
            iid = market.identity.upsert_contracts("okx", [okx_swap])[0]
            rec = market.identity.record(iid)

            start_ns = base_ms * MS
            stop_ns = (base_ms + 250_000) * MS
            hist = await src._okx_trades_history(Target(rec, []), start_ns, stop_ns, max_pages=10)
            assert hist.fetched_start is None
            assert len(hist.columns["time"]) == 250
            assert float(np.sum(hist.columns["size"])) == pytest.approx(25.0)  # 250 * 0.1 BTC (not 2500!)
            # First page uses type="2" (timestamp), subsequent pages use type="1" (tradeId)
            assert calls[0]["type"] == "2"
            assert calls[1]["type"] == "1"
            assert calls[2]["type"] == "1"

            # Also verify early page-cap continuation sets exact fetched_start with zero drops or duplicates
            calls.clear()
            h1 = await src._okx_trades_history(Target(rec, []), start_ns, stop_ns, max_pages=1)
            assert h1.fetched_start is not None
            assert start_ns < h1.fetched_start < stop_ns
            h2 = await src._okx_trades_history(Target(rec, []), start_ns, h1.fetched_start, max_pages=10)
            assert h2.fetched_start is None
            combined_times = np.concatenate([h2.columns["time"], h1.columns["time"]])
            assert len(combined_times) == 250
            assert len(set(combined_times.tolist())) == 250
        finally:
            await market.close()

    asyncio.run(run())


# ── 2. BybitFiles spot / linear / inverse streaming .csv.gz parser ───────────


def test_bybit_files_streaming_spot_linear_and_inverse_csv_gz(tmp_path: Path):
    spot_rec = _bybit_record("spot", "none")
    lin_rec = _bybit_record("swap", "linear")
    inv_rec = _bybit_record("swap", "inverse")

    # 1. Spot .csv.gz (ms timestamp, volume is base BTC)
    spot_csv = "\n".join([
        "id,timestamp,price,volume,side,rpi",
        "1,1796083200100,60000.0,0.25,buy,0",
        "2,1796083205250,60010.0,0.75,sell,0",
        "3,1796083299999,60020.0,5.00,buy,0",
    ])
    spot_gz = gzip.compress(spot_csv.encode("utf-8"))
    spot_cols = bybit_files.parse_bybit_trades_gz(
        spot_gz, spot_rec, start=1796083200 * NS, end=1796083260 * NS, chunk_size=32,
    )
    assert spot_cols["time"].tolist() == [1796083200100 * MS, 1796083205250 * MS]
    assert spot_cols["size"].tolist() == pytest.approx([0.25, 0.75])
    assert spot_cols["side"].tolist() == [1, -1]

    # 2. Linear trading .csv.gz (float seconds, homeNotional is BTC base)
    lin_csv = "\n".join([
        "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional,RPI",
        "1796083200.0902,BTCUSDT,Buy,0.003,60000.0,PlusTick,m1,1.8e10,0.003,180.0,0",
        "1796083201.5000,BTCUSDT,Sell,0.012,59990.0,MinusTick,m2,7.2e10,0.012,719.88,0",
    ])
    lin_gz = gzip.compress(lin_csv.encode("utf-8"))
    lin_cols = bybit_files.parse_bybit_trades_gz(lin_gz, lin_rec, chunk_size=40)
    assert lin_cols["time"].tolist() == [1796083200_090_200_000, 1796083201_500_000_000]
    assert lin_cols["size"].tolist() == pytest.approx([0.003, 0.012])
    assert lin_cols["side"].tolist() == [1, -1]

    # 3. Inverse trading .csv.gz (live-verified: homeNotional is USD contracts, foreignNotional is BTC base!)
    inv_csv = "\n".join([
        "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional,RPI",
        "1796083200.1144,BTCUSD,Buy,600,60000.0,PlusTick,i1,1000000,600,0.01,0",
        "1796083202.2500,BTCUSD,Sell,300,60000.0,MinusTick,i2,500000,300,,0",  # missing foreignNotional -> fallback size/price
    ])
    inv_gz = gzip.compress(inv_csv.encode("utf-8"))
    inv_cols = bybit_files.parse_bybit_trades_gz(inv_gz, inv_rec, chunk_size=36)
    assert inv_cols["time"].tolist() == [1796083200_114_400_000, 1796083202_250_000_000]
    assert inv_cols["size"].tolist() == pytest.approx([0.01, 0.005])
    assert inv_cols["side"].tolist() == [1, -1]

    # 4. BybitFiles.declare & streaming BybitFiles.history via ReplayEgress.stream
    async def run():
        egress = ReplayEgress()
        egress.add("spot/BTCUSDT/BTCUSDT_2026-12-01.csv.gz", spot_gz)
        egress.add("trading/BTCUSDT/BTCUSDT2026-12-01.csv.gz", lin_gz)
        egress.add("trading/BTCUSDT/BTCUSDT2026-11-30.csv.gz", b"", status=404)
        market = Market(None, tmp_path / "m", sources=[], egress=egress)
        try:
            src = crypto.CryptoSource(market)
            bybit_rows = src.files["bybit"].declare({"venues": ["bybit"]}, [("1m", "2018-11-01", 1000, {})])
            for r in bybit_rows:
                if r["periods"]:
                    assert [a["unit"] for a in r["periods"][0]["archives"]] == ["day"]
                    assert r["periods"][0]["archives"][0]["publishDelay"] == "PT2H"
                    assert r["periods"][0]["archives"][0]["dayZone"] == "+00:00"

            day_start = int(datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
            h_spot = await src.history("bybit", Target(spot_rec, []), "trades", "1m", "last", day_start, day_start + 60 * NS, ("day", day_start))
            assert h_spot.columns["size"].tolist() == pytest.approx([0.25, 0.75])
            h_lin = await src.history("bybit", Target(lin_rec, []), "trades", "1m", "last", day_start, day_start + 60 * NS, ("day", day_start))
            assert h_lin.columns["size"].tolist() == pytest.approx([0.003, 0.012])
            prev_day = day_start - DAY_NS
            h_404 = await src.history("bybit", Target(lin_rec, []), "trades", "1m", "last", prev_day, prev_day + DAY_NS, ("day", prev_day))
            assert h_404.missing is True
        finally:
            await market.close()

    asyncio.run(run())


# ── 3. read_footprint auto-stitching via Layers when right-hand live bars exist ─


def test_read_footprint_stitches_left_gap_through_layers_with_live_bars_and_skips_billed(tmp_path: Path):
    now = now_ns()
    # Align end to an exact UTC hour boundary right before now
    end_ns = now - (now % (3600 * NS))
    day_archive_end = end_ns - 2 * DAY_NS
    day_archive_start = day_archive_end - DAY_NS
    live_start = end_ns - 3600 * NS

    calls: list[tuple[int, int, tuple[str, int] | None]] = []

    class FakeArchiveTradesSource(Source):
        id = "fake_crypto"
        descriptor = {
            "name": "FakeCrypto",
            "sourceIds": ["okx"],
            "kinds": ["trades"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": ["history", "live"],
        }

        async def describe(self, source_id: str) -> dict:
            return coverage([
                row(
                    {"venues": ["okx"]},
                    "trades",
                    [("1m", "P30D", 100, {"archives": [archive("day", "2020-01-01", "P2D", day_zone="+00:00")]})],
                    live="realtime",
                ),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
            calls.append((start, end, archive))
            # Emit one trade in the first hour of the requested chunk
            t0 = start + 60 * NS
            if t0 >= end:
                return History({}, empty_reason="source_has_none")
            return History({
                "time": np.asarray([t0, t0 + 10 * NS], dtype=np.int64),
                "price": np.asarray([60_000.0, 60_010.0], dtype=np.float64),
                "size": np.asarray([1.25, 0.75], dtype=np.float64),
                "side": np.asarray([1, -1], dtype=np.int8),
            })

    class FakeUsageBilledSource(Source):
        id = "billed_src"
        usage_billed = True
        descriptor = {
            "name": "BilledSrc",
            "sourceIds": ["billed_src"],
            "kinds": ["trades"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": True,
            "supports": ["history"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.called = 0

        async def describe(self, source_id: str) -> dict:
            return coverage([row({"markets": ["US"]}, "trades", [("1m", "2020-01-01", 1000)])], concurrency=1, rpm=None)

        async def history(self, *args, **kwargs) -> History:
            self.called += 1
            raise AssertionError("usage_billed source must NEVER be auto-fetched by read_footprint")

    async def run():
        billed = None

        def _make_sources(m):
            nonlocal billed
            billed = FakeUsageBilledSource(m)
            return [FakeArchiveTradesSource(m), billed]

        market = Market(None, tmp_path / "m", sources=[])
        for src in _make_sources(market):
            market.registry.add(src)
            for sid in src.source_ids:
                await market.registry.refresh(sid)
        try:
            iid = market.identity.upsert_contracts("okx", [_okx_swap_record()])[0]
            rec = market.identity.record(iid)
            # Pre-seed a right-hand live-recorded bar (the exact condition that broke the old `if not all_bars:` gate!)
            market.microstructure.write_trades(
                rec,
                {
                    "time": np.asarray([live_start + 5 * NS], dtype=np.int64),
                    "price": np.asarray([60_500.0], dtype=np.float64),
                    "size": np.asarray([2.0], dtype=np.float64),
                    "side": np.asarray([1], dtype=np.int8),
                },
                source="okx",
                fetched=[(live_start, end_ns)],
            )

            res = await market.microstructure.read_footprint({
                "symbol": "okx:BTC/USDT:USDT",
                "timeframe": "1h",
                "mode": "trades",
                "start": iso_of_ns(day_archive_start),
                "end": iso_of_ns(end_ns),
                "priceStep": 10.0,
            })
            # Must have called archive layer AND recent REST layer, newest-first, without bailing on existing live bar
            assert any(arch is not None and arch[0] == "day" for _s, _e, arch in calls)
            assert any(arch is None for _s, _e, arch in calls)
            assert calls[0][1] > calls[-1][0]  # newest-first execution order
            bar_times = [int(b["time"]) for b in res["bars"]]
            assert live_start in bar_times
            assert any(t < live_start for t in bar_times)

            # Usage-billed source MUST be skipped cleanly
            us_id = market.identity.upsert_listings(
                "US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD"}], source="test"
            )[0]
            us_fp = await market.microstructure.read_footprint({
                "symbol": us_id,
                "timeframe": "1h",
                "start": iso_of_ns(end_ns - 6 * 3600 * NS),
                "end": iso_of_ns(end_ns),
                "priceStep": 1.0,
            })
            assert us_fp["bars"] == []
            assert billed is not None and billed.called == 0

            # Adaptive defaults & explicit caps match spec
            ms = market.microstructure
            assert ms._default_footprint_span(5 * 60 * NS) == 12 * 3600 * NS
            assert ms._default_footprint_span(15 * 60 * NS) == 2 * DAY_NS
            assert ms._default_footprint_span(3600 * NS) == 4 * DAY_NS
            assert ms._default_footprint_span(4 * 3600 * NS) == 7 * DAY_NS
            assert ms._default_footprint_span(DAY_NS) == 10 * DAY_NS
            assert ms._max_autofill_span(5 * 60 * NS) == 2 * DAY_NS
            assert ms._max_autofill_span(3600 * NS) == 5 * DAY_NS
            assert ms._max_autofill_span(2 * 3600 * NS) == 14 * DAY_NS
        finally:
            await market.close()

    asyncio.run(run())


# ── 4. Historical Chinese macro M backfill in read_events ────────────────────


def test_read_events_historical_wscn_macro_backfill_and_dedup(tmp_path: Path):
    now_s = int(now_ns() // NS)
    ev_ts_s = now_s - 7 * 86400

    def handler(path: str, _params: dict[str, list[str]]):
        if path == "/wscn_cal":
            body = json.dumps({
                "data": {
                    "items": [
                        {
                            "id": "hist_cpi_001",
                            "title": "美国未季调CPI年率",
                            "public_date": ev_ts_s,
                            "importance": 3,
                            "country_id": "US",
                            "country": "美国",
                            "actual": "2.7",
                            "forecast": "2.6",
                            "previous": "2.6",
                            "unit": "%",
                        }
                    ]
                }
            })
            return 200, "application/json", body
        return 404, "text/plain", "not found"

    async def run():
        with _FakeHttpServer(handler) as srv:
            market = Market(None, tmp_path / "m", sources=[])
            try:
                market.intel.wscn_calendar_url = f"{srv.base_url}/wscn_cal"
                market.intel._refreshed_at["wscn_calendar"] = 1e12
                start_ns = (now_s - 10 * 86400) * NS
                end_ns = now_s * NS

                # English UI does NOT call WSCN backfill
                en_res = await market.intel.read_events({
                    "kinds": ["macro"],
                    "start": iso_of_ns(start_ns),
                    "end": iso_of_ns(end_ns),
                    "language": "en",
                })
                assert len(en_res["events"]) == 0
                assert len(srv.requests) == 0

                # Chinese UI backfills historical WSCN macro calendar ONCE
                zh_res = await market.intel.read_events({
                    "kinds": ["macro"],
                    "start": iso_of_ns(start_ns),
                    "end": iso_of_ns(end_ns),
                    "language": "zh-CN",
                })
                assert len(srv.requests) == 1
                assert len(zh_res["events"]) == 1
                assert zh_res["events"][0]["mark"] == "M"
                assert "CPI" in zh_res["events"][0]["title"]

                # Repeat query within covered range must NOT trigger another HTTP call
                zh_res2 = await market.intel.read_events({
                    "kinds": ["macro"],
                    "start": iso_of_ns((now_s - 8 * 86400) * NS),
                    "end": iso_of_ns(end_ns),
                    "language": "zh-CN",
                })
                assert len(srv.requests) == 1
                assert len(zh_res2["events"]) == 1
            finally:
                await market.close()

    asyncio.run(run())


# ── 5. Crypto news tagging (<category> + mainstream glossary), detail & overview ─


def test_crypto_news_mainstream_coin_tagging_and_anti_false_positives():
    # Category / dc:subject tagging (including ambiguous tickers allowed ONLY in tags)
    assert extract_mainstream_coin("Protocol launches v3 upgrade", ["Markets", "LINK"]) == "LINK"
    assert extract_mainstream_coin("Rollup TVL hits milestone", ["Arbitrum"]) == "ARB"
    assert extract_mainstream_coin("DeFi liquidity climbs", ["UNI"]) == "UNI"

    # Headline matching: English + Chinese + CJK-adjacent ASCII tokens + Bitcoin Cash before Bitcoin
    assert extract_mainstream_coin("Bitcoin surges past $100k on ETF demand") == "BTC"
    assert extract_mainstream_coin("快讯：BTC突破10万美元关口") == "BTC"
    assert extract_mainstream_coin("比特币现货ETF净流入创新高") == "BTC"
    assert extract_mainstream_coin("以太坊Pectra升级上线测试网") == "ETH"
    assert extract_mainstream_coin("Bitcoin Cash rallies 15% ahead of halving") == "BCH"
    assert extract_mainstream_coin("Chainlink expands CCIP to institutional banks") == "LINK"
    assert extract_mainstream_coin("Uniswap v4 hooks cross $10B volume") == "UNI"
    assert extract_mainstream_coin("Near Protocol announces sharding milestone") == "NEAR"

    # Anti-false-positive: plain English words MUST NEVER match ambiguous tickers
    assert extract_mainstream_coin("Fed policy link near one apt op arb dot ton") is None
    assert extract_mainstream_coin("Method whether solid solutions link near one option") is None
    assert extract_mainstream_coin("Global macro outlook improves for equities") is None

    # RSS parsing: <category> + <dc:subject> extracted for crypto_rss, NOT for CNBC
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
      <channel>
        <title>CoinDesk</title>
        <item>
          <title>Institutional demand accelerates</title>
          <category>Markets</category>
          <dc:subject>LINK</dc:subject>
          <link>https://coindesk.com/link-1</link>
          <pubDate>Wed, 02 Dec 2026 10:00:00 GMT</pubDate>
        </item>
        <item>
          <title>Regulators link near one apt op arb rule</title>
          <category>Policy</category>
          <link>https://coindesk.com/policy-1</link>
          <pubDate>Wed, 02 Dec 2026 09:00:00 GMT</pubDate>
        </item>
      </channel>
    </rss>"""
    cd_items = parse_rss_feed(rss_xml, "coindesk")
    assert len(cd_items) == 2
    assert cd_items[0]["coin"] == "LINK"
    assert cd_items[0]["meta"]["categories"] == ["Markets", "LINK"]
    assert cd_items[0]["instrumentId"] is None
    assert cd_items[1]["coin"] is None

    cnbc_items = parse_rss_feed(rss_xml, "cnbc")
    assert all(it["coin"] is None for it in cnbc_items)

    # Financial flash headlines tag mainstream coins without guessing non-crypto flashes
    wscn = parse_wscn_lives({"data": {"items": [
        {"id": "w1", "content_text": "【比特币突破新高】机构资金持续流入。", "display_time": 1764600000, "score": 2},
        {"id": "w2", "content_text": "【央行开展逆回购】流动性保持充裕。", "display_time": 1764600060, "score": 1},
    ]}})
    assert wscn[0]["coin"] == "BTC"
    assert wscn[1]["coin"] is None

    em = parse_eastmoney_live_news({"data": {"fastNewsList": [
        {"code": "e1", "title": "以太坊突破4000美元", "summary": "以太坊突破4000美元", "showTime": "2026-12-02 10:00:00"},
    ]}})
    assert em[0]["coin"] == "ETH"

    sina = parse_sina_live_news({"result": {"data": {"feed": {"list": [
        {"id": "s1", "rich_text": "【狗狗币短线拉升】24小时涨幅超10%。", "create_time": "2026-12-02 10:01:00", "tag": []},
    ]}}}})
    assert sina[0]["coin"] == "DOGE"


def test_crypto_detail_news_and_overview_news_block(tmp_path: Path):
    yahoo_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Yahoo BTC-USD</title>
      <item>
        <title>Bitcoin ETF inflows reach record weekly pace</title>
        <link>https://finance.yahoo.com/news/btc-etf-1</link>
        <pubDate>Wed, 03 Dec 2026 08:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Bitcoin miners expand renewable capacity</title>
        <link>https://finance.yahoo.com/news/btc-miners-2</link>
        <pubDate>Wed, 03 Dec 2026 07:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""

    coindesk_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>CoinDesk</title>
      <item>
        <title>Bitcoin holds steady ahead of Fed decision</title>
        <category>Bitcoin</category>
        <link>https://coindesk.com/btc-fed-1</link>
        <pubDate>Wed, 03 Dec 2026 09:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Global crypto volumes climb across major venues</title>
        <category>Markets</category>
        <link>https://coindesk.com/volumes-2</link>
        <pubDate>Wed, 03 Dec 2026 08:30:00 GMT</pubDate>
      </item>
    </channel></rss>"""

    def handler(path: str, _params: dict[str, list[str]]):
        if path == "/yahoo_rss":
            return 200, "application/xml", yahoo_rss
        if path == "/coindesk_rss":
            return 200, "application/xml", coindesk_rss
        return 404, "text/plain", "not found"

    async def run():
        with _FakeHttpServer(handler) as srv:
            market = Market(None, tmp_path / "m", sources=[])
            try:
                market.intel.yahoo_symbol_rss_url = f"{srv.base_url}/yahoo_rss"
                market.intel.rss_urls["coindesk"] = f"{srv.base_url}/coindesk_rss"
                market.intel.set_provider_enabled("coindesk", True)

                iid = market.identity.upsert_contracts("okx", [_okx_swap_record()])[0]
                # Seed 1 CoinDesk BTC item; detail has < 3 items so it refreshes + falls back to Yahoo BTC-USD
                await market.intel.fetch_rss(f"{srv.base_url}/coindesk_rss", "coindesk")
                detail = await market.board.instrument_detail({"instrumentId": iid})
                assert detail["found"] is True
                titles = [f["title"] for f in detail["filings"]]
                assert any("Bitcoin holds steady" in title for title in titles)
                assert any("Bitcoin ETF inflows" in title for title in titles)
                assert len(titles) >= 3
                # Yahoo symbol news MUST NOT pollute global intel errors
                assert "yahoo_news" not in market.intel.errors("en")

                # Overview for crypto includes `news` (enabled crypto_rss + coin-tagged flashes, newest first, <= 8)
                ov = await market.board.overview({"market": "crypto"}, None)
                assert "news" in ov
                assert len(ov["news"]) >= 2
                assert any("Global crypto volumes" in n["title"] for n in ov["news"])
            finally:
                await market.close()

    asyncio.run(run())


def test_binance_rest_aggtrades_forward_pagination_and_auto_footprint_step(tmp_path: Path):
    from modules.market.backend.microstructure import _auto_footprint_step

    base_ms = 1_764_700_000_000
    all_rows = [
        {
            "id": str(10_000 + i),
            "timestamp": base_ms + i * 100,
            "price": 50_000.0 + (i % 10) * 5.0,
            "amount": 0.02,
            "side": "sell" if i % 3 == 0 else "buy",
            "info": {"m": bool(i % 3 == 0)},
        }
        for i in range(2_400)
    ]
    calls: list[dict] = []

    class FakeBinanceClient:
        markets = {"BTC/USDT": {"id": "BTCUSDT"}}

        async def fetch_trades(self, _symbol, _since=None, limit=1000, params=None):
            params = params or {}
            calls.append(dict(params))
            if "fromId" in params:
                from_id = int(params["fromId"])
                matched = [r for r in all_rows if int(r["id"]) >= from_id]
                return matched[:limit]
            start_ms = int(params.get("startTime", 0))
            end_ms = int(params["endTime"])
            matched = [r for r in all_rows if start_ms <= r["timestamp"] <= end_ms]
            return matched[:limit]

    async def run():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            src = crypto.CryptoSource(market)
            src._clients[("binance", "production")] = FakeBinanceClient()
            iid = market.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": "BTC/USDT",
                    "displaySymbol": "BTC/USDT",
                    "nativeId": "BTCUSDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "base": "BTC",
                    "quote": "USDT",
                    "contractOrientation": "none",
                    "active": True,
                }],
            )[0]
            rec = market.identity.record(iid)
            start_ns = base_ms * MS
            stop_ns = (base_ms + 240_000) * MS

            h1 = await src._binance_trades_history(Target(rec, []), start_ns, stop_ns, max_pages=2)
            assert h1.next is not None
            assert "startTime" in calls[0] and "endTime" in calls[0]
            assert "fromId" in calls[1]
            h2 = await src._binance_trades_history(Target(rec, []), h1.next, stop_ns, max_pages=4)
            assert h2.next is None
            combined = np.concatenate([h1.columns["time"], h2.columns["time"]])
            assert len(combined) == 2_400
            assert len(set(combined.tolist())) == 2_400
        finally:
            await market.close()

    asyncio.run(run())

    # Auto footprint step keeps 1m narrow bars at base step (10.0) and coarsens wide 15m/1d crash bars cleanly
    narrow_trades = {
        "time": np.asarray([100 * NS, 110 * NS], dtype=np.int64),
        "price": np.asarray([50_000.0, 50_080.0], dtype=np.float64),
    }
    assert _auto_footprint_step(narrow_trades, np.asarray([60 * NS]), np.asarray([120 * NS])) == 10.0
    wide_trades = {
        "time": np.asarray([100 * NS, 500 * NS], dtype=np.int64),
        "price": np.asarray([50_000.0, 51_600.0], dtype=np.float64),
    }
    wide_step = _auto_footprint_step(wide_trades, np.asarray([0]), np.asarray([900 * NS]))
    assert wide_step >= 50.0
    assert 1_600.0 / wide_step <= 32.0


def test_okx_trades_history_time_budget_graceful_return_and_no_none_poison(tmp_path: Path):
    """_okx_trades_history stops cleanly when budget_s expires, returning partial trades + exact fetched_start,
    commits them via ensure_footprint_trades without discarding data, and never writes 'none' spans."""
    okx_swap = _okx_swap_record()
    now = now_ns()
    stop_ns = now - 60 * NS
    start_ns = stop_ns - 600 * NS
    stop_ms = stop_ns // MS
    # 500 trades descending (1 per second across 500 seconds)
    all_trades_desc = [
        {
            "instId": "BTC-USDT-SWAP",
            "tradeId": str(90_000 - i),
            "px": str(60_000.0 + (i % 5) * 10.0),
            "sz": "20",  # 20 * 0.01 = 0.2 BTC
            "side": "buy" if i % 2 == 0 else "sell",
            "ts": str(stop_ms - 1000 - i * 1000),
        }
        for i in range(500)
    ]

    class SlowFakeOkxClient:
        markets = {"BTC/USDT:USDT": {"id": "BTC-USDT-SWAP"}}

        def __init__(self):
            self.calls = 0

        async def close(self):
            return

        async def publicGetMarketHistoryTrades(self, params: dict[str, str]):  # noqa: N802
            self.calls += 1
            if self.calls >= 2:
                await asyncio.sleep(0.06)
            limit = int(params.get("limit", "100"))
            if params.get("type") == "2":
                cutoff_ms = int(params["after"])
                matched = [r for r in all_trades_desc if int(r["ts"]) < cutoff_ms]
            else:
                cutoff_id = int(params["after"])
                matched = [r for r in all_trades_desc if int(r["tradeId"]) < cutoff_id]
            return {"code": "0", "msg": "", "data": matched[:limit]}

    async def run():
        market = Market(None, tmp_path / "m_budget", sources=[])
        try:
            src = crypto.CryptoSource(market)
            fake_client = SlowFakeOkxClient()
            src._clients[("okx", "production")] = fake_client
            market.registry.add(src)
            await market.registry.refresh("okx")
            iid = market.identity.upsert_contracts("okx", [okx_swap])[0]
            rec = market.identity.record(iid)

            # Budget expires after ~2 pages -> must return partial trades + accurate fetched_start, NOT TimeoutError!
            hist = await src._okx_trades_history(Target(rec, []), start_ns, stop_ns, max_pages=12, budget_s=0.05)
            assert hist.empty_reason is None
            assert hist.fetched_start is not None
            assert start_ns < hist.fetched_start < stop_ns
            assert len(hist.columns["time"]) >= 99
            assert int(hist.columns["time"][0]) >= hist.fetched_start
            assert fake_client.calls < 5

            # Through ensure_footprint_trades: trades commit to disk and pointer.json has ZERO "none" spans
            t_key = market.microstructure.trades_key(rec)
            # Also verify a near-now empty tail (last 2 seconds) does NOT poison pointer.json with "none"
            empty_tail_start = now - 2 * NS
            empty_tail_stop = now
            tail_hist = await src._okx_trades_history(Target(rec, []), empty_tail_start, empty_tail_stop, max_pages=4, budget_s=1.0)
            assert tail_hist.empty_reason is None
            assert tail_hist.fetched_start == empty_tail_stop

            # Commit budgeted partial result through ensure_footprint_trades
            orig_okx = src._okx_trades_history

            async def _short_budget(target, s, e, **kw):
                return await orig_okx(target, s, e, max_pages=12, budget_s=0.05)

            src._okx_trades_history = _short_budget  # type: ignore[method-assign]
            await market.microstructure.ensure_footprint_trades(
                rec,
                start_ns,
                stop_ns,
                max_units=2,
                archive_max_units=0,
                rest_max_calls=1,
                rest_timeout_s=5.0,
            )
            ptr = market.store.pointer(t_key)
            assert ptr is not None and ptr["rows"] >= 99
            assert all(state != "none" for _a, _b, state in ptr.get("spans", []))
        finally:
            await market.close()

    asyncio.run(run())


def test_read_footprint_auto_vs_trades_mode_ohlcv_hybrid_and_today_guard(tmp_path: Path):
    """mode='auto' builds full footprint from sub-bars on US equities & unarchived today crypto bars while
    preferring complete local real trades per-bar; mode='trades' strictly excludes sub-bar estimates and
    avoids crawling/fragmenting unarchived today 1d bars."""
    from modules.market.backend.microstructure import build_footprint_bars_from_ohlcv

    # 1. Pure unit check of TradingView Intrabar direction: real-volume markets keep vol=0 as 0 (never fabricate 1.0)
    b0 = 1_764_547_200 * NS  # 2025-12-01T00:00:00Z
    sub = {
        "time": np.asarray([b0, b0 + 60 * NS, b0 + 120 * NS, b0 + 180 * NS], dtype=np.int64),
        "open": np.asarray([100.0, 102.0, 102.0, 101.0]),
        "high": np.asarray([102.0, 102.0, 102.0, 101.5]),
        "low": np.asarray([100.0, 102.0, 100.0, 100.5]),
        "close": np.asarray([102.0, 102.0, 100.0, 101.0]),
        "volume": np.asarray([30.0, 10.0, 40.0, 0.0]),  # bar 0: buy 30 across 3 bins; bar 1: flat -> inherits buy (+10); bar 2: sell 40; bar 3: zero-volume bar stays 0.0
    }
    fp_est = build_footprint_bars_from_ohlcv(
        np.asarray([b0], dtype=np.int64),
        np.asarray([b0 + 300 * NS], dtype=np.int64),
        sub,
        price_step=1.0,
    )
    assert len(fp_est) == 1
    assert fp_est[0]["sideKind"] == "inferred"
    assert fp_est[0]["buyVolume"] == pytest.approx(40.0)
    assert fp_est[0]["sellVolume"] == pytest.approx(40.0)
    assert fp_est[0]["delta"] == pytest.approx(0.0)
    assert fp_est[0]["volume"] == pytest.approx(80.0)
    assert fp_est[0]["poc"] == 102.0

    # Pure volumeless series (e.g. FX/CFD with all-zero/NaN volume) falls back to equal weight 1.0 per sub-bar
    sub_novol = {**sub, "volume": np.asarray([0.0, 0.0, 0.0, 0.0])}
    fp_novol = build_footprint_bars_from_ohlcv(
        np.asarray([b0], dtype=np.int64),
        np.asarray([b0 + 300 * NS], dtype=np.int64),
        sub_novol,
        price_step=1.0,
    )
    assert len(fp_novol) == 1
    assert fp_novol[0]["buyVolume"] == pytest.approx(3.0)
    assert fp_novol[0]["sellVolume"] == pytest.approx(1.0)
    assert fp_novol[0]["volume"] == pytest.approx(4.0)

    # 2. End-to-end Market tests: US equity auto mode vs trades mode, and Crypto hybrid 1d + today guard
    async def run():
        now = now_ns()
        today_mid = (now // DAY_NS) * DAY_NS
        yest_mid = today_mid - DAY_NS
        # Ensure today has at least 2 hours elapsed for realistic today-bar test; if near UTC midnight, shift bar test gracefully
        elapsed_today_mins = max(10, min(180, int((now - today_mid) // (60 * NS))))

        rest_trade_calls: list[tuple[int, int, Any]] = []

        class MockArchiveTradesSource(Source):
            id = "okx"
            descriptor = {
                "name": "OKX",
                "sourceIds": ["okx"],
                "kinds": ["trades"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["history", "live"],
            }

            async def describe(self, source_id: str) -> dict:
                return coverage([
                    row(
                        {"venues": ["okx"]},
                        "trades",
                        [("1m", "P30D", 100, {"archives": [archive("day", "2020-01-01", "PT2H", day_zone="+00:00")]})],
                        live="realtime",
                    ),
                ], concurrency=2, rpm=None)

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
                rest_trade_calls.append((start, end, archive))
                return History({}, empty_reason="source_has_none")

        market = Market(None, tmp_path / "m_auto", sources=[])
        src = MockArchiveTradesSource(market)
        market.registry.add(src)
        await market.registry.refresh("okx")
        try:
            # 2A. US equity AAPL (no trades source, only 1m OHLCV stored)
            us_id = market.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="test",
            )[0]
            # 2025-12-01 14:30 UTC = 09:30 EST (XNYS regular open), 30 minutes of 1m bars
            us_open = int(datetime(2025, 12, 1, 14, 30, tzinfo=UTC).timestamp()) * NS
            us_times = np.asarray([us_open + m * 60 * NS for m in range(30)], dtype=np.int64)
            us_opens = np.asarray([220.0 + m * 0.15 for m in range(30)], dtype=np.float64)
            us_closes = us_opens + np.where(np.arange(30) % 3 == 0, -0.10, 0.25)
            us_highs = np.maximum(us_opens, us_closes) + 0.20
            us_lows = np.minimum(us_opens, us_closes) - 0.15
            us_vols = np.full(30, 1000.0, dtype=np.float64)
            us_key = SeriesKey(us_id, "ohlcv", "last", "regular", "1m")
            market.store.write(
                us_key,
                {
                    "time": us_times,
                    "close_time": us_times + 60 * NS,
                    "open": us_opens,
                    "high": us_highs,
                    "low": us_lows,
                    "close": us_closes,
                    "volume": us_vols,
                },
                fetched=[(us_open, us_open + 30 * 60 * NS)],
                source="yfinance",
            )

            # mode="auto" on 5m -> builds 6 footprint bars with sensible auto priceStep, POC, Delta
            us_auto = await market.microstructure.read_footprint({
                "symbol": us_id,
                "timeframe": "5m",
                "mode": "auto",
                "start": iso_of_ns(us_open),
                "end": iso_of_ns(us_open + 30 * 60 * NS),
            })
            assert len(us_auto["bars"]) == 6
            assert us_auto["sideKind"] == "inferred"
            assert 0.01 <= us_auto["priceStep"] <= 1.0
            for b in us_auto["bars"]:
                assert b["sideKind"] == "inferred"
                assert 2 <= len(b["levels"]) <= 40
                assert b["poc"] > 0
                assert b["delta"] == pytest.approx(b["buyVolume"] - b["sellVolume"])

            # mode="trades" on US equity -> strictly empty (never mixes in sub-bars!)
            us_trades_only = await market.microstructure.read_footprint({
                "symbol": us_id,
                "timeframe": "5m",
                "mode": "trades",
                "start": iso_of_ns(us_open),
                "end": iso_of_ns(us_open + 30 * 60 * NS),
            })
            assert us_trades_only["bars"] == []

            # 2B. Crypto OKX 1d hybrid: yesterday has complete real trades, today has 1m OHLCV + tiny 5s trade fragment
            btc_id = market.identity.upsert_contracts("okx", [_okx_swap_record()])[0]
            btc_rec = market.identity.record(btc_id)
            # Yesterday complete real trades (non-today fully covered span)
            market.microstructure.write_trades(
                btc_rec,
                {
                    "time": np.asarray([yest_mid + 60 * NS, yest_mid + 120 * NS], dtype=np.int64),
                    "price": np.asarray([90_000.0, 90_200.0], dtype=np.float64),
                    "size": np.asarray([50.0, 20.0], dtype=np.float64),
                    "side": np.asarray([1, -1], dtype=np.int8),
                },
                source="okx",
                fetched=[(yest_mid, today_mid)],
            )
            # Today tiny 5-second partial trade fragment (far below 85% of today's 1m volume)
            market.microstructure.write_trades(
                btc_rec,
                {
                    "time": np.asarray([today_mid + 5 * NS], dtype=np.int64),
                    "price": np.asarray([91_000.0], dtype=np.float64),
                    "size": np.asarray([0.1], dtype=np.float64),
                    "side": np.asarray([1], dtype=np.int8),
                },
                source="okx",
                fetched=[(today_mid, today_mid + 10 * NS)],
            )
            # Today 1m OHLCV bars (total volume >> 0.1 BTC)
            t_1m = np.asarray([today_mid + m * 60 * NS for m in range(elapsed_today_mins)], dtype=np.int64)
            o_1m = np.asarray([90_500.0 + (m % 10) * 50.0 for m in range(elapsed_today_mins)], dtype=np.float64)
            c_1m = o_1m + np.where(np.arange(elapsed_today_mins) % 2 == 0, 80.0, -40.0)
            h_1m = np.maximum(o_1m, c_1m) + 60.0
            l_1m = np.minimum(o_1m, c_1m) - 60.0
            v_1m = np.full(elapsed_today_mins, 10.0, dtype=np.float64)
            btc_1m_key = SeriesKey(btc_id, "ohlcv", "last", "continuous", "1m")
            market.store.write(
                btc_1m_key,
                {
                    "time": t_1m,
                    "close_time": t_1m + 60 * NS,
                    "open": o_1m,
                    "high": h_1m,
                    "low": l_1m,
                    "close": c_1m,
                    "volume": v_1m,
                },
                fetched=[(today_mid, today_mid + elapsed_today_mins * 60 * NS)],
                source="okx",
            )

            rest_trade_calls.clear()
            auto_1d = await market.microstructure.read_footprint({
                "symbol": btc_id,
                "timeframe": "1d",
                "mode": "auto",
                "start": iso_of_ns(yest_mid),
                "end": iso_of_ns(now),
                "priceStep": 100.0,
            })
            # Auto mode MUST NOT download trade archives or crawl REST!
            assert rest_trade_calls == []
            assert len(auto_1d["bars"]) == 2
            by_time = {int(b["time"]): b for b in auto_1d["bars"]}
            # Yesterday uses real trades (sideKind="exchange", volume=70.0)
            assert by_time[yest_mid]["sideKind"] == "exchange"
            assert by_time[yest_mid]["volume"] == pytest.approx(70.0)
            # Today seamlessly filled from 1m OHLCV (sideKind="inferred", volume=elapsed_today_mins * 10)
            assert by_time[today_mid]["sideKind"] == "inferred"
            assert by_time[today_mid]["volume"] == pytest.approx(elapsed_today_mins * 10.0)

            # mode="trades" on 1d: MUST NOT crawl today's REST gap and MUST NOT return today's fragmented bar!
            rest_trade_calls.clear()
            trades_1d = await market.microstructure.read_footprint({
                "symbol": btc_id,
                "timeframe": "1d",
                "mode": "trades",
                "start": iso_of_ns(yest_mid),
                "end": iso_of_ns(now),
                "priceStep": 100.0,
            })
            assert all(arch is not None for _s, _e, arch in rest_trade_calls)
            assert [int(b["time"]) for b in trades_1d["bars"]] == [yest_mid]
            assert trades_1d["bars"][0]["sideKind"] == "exchange"
        finally:
            await market.close()

    asyncio.run(run())


def test_network_proxy_error_messages_guide_settings_network():
    from talyx_sdk import i18n as sdk_i18n

    from modules.market.backend.common import MarketError
    from modules.market.backend.network import localize_error

    prev_files = dict(sdk_i18n._files)
    prev_platform_files = dict(sdk_i18n._platform_files)
    prev_lang = sdk_i18n.language()
    try:
        sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")
        err_unreach = MarketError(
            "source_unavailable", "raw", source_id="okx",
            details={"reason": "proxy_unreachable", "proxy": "http://127.0.0.1:7890"},
        )
        err_auth = MarketError("source_unavailable", "raw", source_id="okx", details={"reason": "proxy_auth_failed"})
        err_cfg = MarketError("source_unavailable", "raw", source_id="okx", details={"kind": "config_error"})

        assert "Settings → Network" in localize_error(err_unreach, ui_language="en")
        assert "Settings → Network" in localize_error(err_auth, ui_language="en")
        assert "Settings → Network" in localize_error(err_cfg, ui_language="en")
        assert "设置 → 网络" in localize_error(err_unreach, ui_language="zh-CN")
        assert "设置 → 网络" in localize_error(err_auth, ui_language="zh-CN")
        assert "设置 → 网络" in localize_error(err_cfg, ui_language="zh-CN")
    finally:
        sdk_i18n.configure(prev_files, prev_lang, prev_platform_files)


def test_footprint_session_backfills_forming_bar_from_open_before_live_stream(tmp_path: Path):
    """Opening a 5m footprint_session backfills the current forming bar from bar open to now before
    WebSocket trades arrive so the forming bar starts complete instead of floating on the last 5 seconds."""
    async def run():
        now = now_ns()
        step_ns = 5 * 60 * NS
        cur_open = now - (now % step_ns)
        # Ensure we have at least 2 seconds elapsed in the current 5m bar (if right on boundary, still >= cur_open)
        hist_trade_ts = cur_open + NS if (now - cur_open) >= 2 * NS else cur_open
        live_trade_ts = max(now, hist_trade_ts + NS)
        hist_calls: list[tuple[int, int]] = []

        class FormingBackfillSource(Source):
            id = "okx"
            descriptor = {
                "name": "OKX",
                "sourceIds": ["okx"],
                "kinds": ["trades"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["history", "live"],
            }

            async def describe(self, source_id: str) -> dict:
                return coverage([
                    row({"venues": ["okx"]}, "trades", [("1m", "P7D", 100)], live="realtime"),
                ], concurrency=2, rpm=None)

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
                hist_calls.append((start, end))
                return History({
                    "time": np.asarray([hist_trade_ts], dtype=np.int64),
                    "price": np.asarray([90_000.0], dtype=np.float64),
                    "size": np.asarray([12.5], dtype=np.float64),
                    "side": np.asarray([1], dtype=np.int8),
                })

            async def live(self, source_id, target, kind, timeframe, price_basis, depth):
                yield {"type": "subscribed"}
                yield {"type": "trade", "id": "ws-1", "time": live_trade_ts, "price": 90_010.0, "size": 2.5, "side": "sell"}
                await asyncio.sleep(5)

        market = Market(None, tmp_path / "m_forming", sources=[])
        src = FormingBackfillSource(market)
        market.registry.add(src)
        await market.registry.refresh("okx")
        try:
            iid = market.identity.upsert_contracts("okx", [_okx_swap_record()])[0]
            rec = market.identity.record(iid)
            events: list[dict[str, Any]] = []
            stream = market.microstructure.footprint_session({"instrument": rec, "timeframe": "5m", "priceStep": 10.0})
            async for item in stream:
                events.append(item)
                if item.get("type") == "bar":
                    break
            await stream.aclose()

            assert len(hist_calls) >= 1
            assert hist_calls[0][0] == cur_open
            snap = next(e for e in events if e["type"] == "snapshot")
            assert snap["bars"] and snap["bars"][-1]["volume"] == pytest.approx(12.5)
            live_bar = next(e for e in events if e["type"] == "bar")["bar"]
            # Must combine bar-open backfilled 12.5 + live WS 2.5 = 15.0 (never wiped to 2.5!)
            assert live_bar["volume"] == pytest.approx(15.0)
            assert live_bar["buyVolume"] == pytest.approx(12.5)
            assert live_bar["sellVolume"] == pytest.approx(2.5)
        finally:
            await market.close()

    asyncio.run(run())
