"""Unit tests for v0.4.0 Phase 1 Block 1A-2: external high-frequency adapters & live 1s fanout.

Covers:
1. ``tick_agg`` unique streaming tick-to-bar aggregator (quotes mid/bid + mean spread, trades OHLCV/flow,
   sparse empty seconds, arbitrary steps, bounded memory < 80 MiB, DaySpillBuffer).
2. Dukascopy hourly ``.bi5`` tick quotes & quote-synthesized 1s bars (browser UA, concurrency <= 2,
   local quotes reuse, partial-hour tolerance/resume, SwissquotePoller fanout).
3. MT5 temporary Parquet IPC (64 MiB pipe safety + immediate unlink), spread integer-points -> price-diff
   unification, MT5 1s history (FX/CFD Bid + exchange trade mode + local reuse), live 1s via ``_Mt5QuotePoller``.
4. Crypto streaming 1s & Gate M1/M2a: Binance spot native streaming 1s + UM/CM aggTrades->1s,
   Bybit (red line: active 1m stays native API) & OKX streaming 1s, Gate ``egress.stream`` day-spill +
   M1 spot post-2024-04 1m/5m + swap 404 honesty, M2a ``hyperliquid`` ``marketTypes`` empty-catalog sampling.
5. Live ``1s`` single-connection fanout & ``< 1m`` / ``>= 1m`` strict isolation (``live.upstream_for``,
   60s write cadence, sparse empty seconds, ``TradeStreamHub``, Binance ``@aggTrade`` WsPool fanout,
   footprint ``< 1m`` rejection).
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import io
import json
import lzma
import struct
import tracemalloc
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from modules.market.backend import admin, bars, calendars, live
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError
from modules.market.backend.microstructure_parts.session import footprint_session
from modules.market.backend.network import Egress
from modules.market.backend.sources import (
    binance_files,
    bybit_files,
    crypto_live,
    gate_files,
    mt5_worker,
    okx_files,
    tick_agg,
)
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.sources.mt5 import Mt5Source
from modules.market.backend.sources.mt5_helpers import spread_points_to_price_diff
from modules.market.backend.sources.precious import (
    DUKASCOPY_HEADERS,
    DUKASCOPY_LISTINGS,
    DUKASCOPY_MAX_CONCURRENCY,
    DukascopySource,
    decode_bi5_ticks,
)
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, ohlcv_series


def _pack_bi5_ticks(records: list[tuple[int, int, int, float, float]]) -> bytes:
    raw = b"".join(struct.pack(">3I2f", ms, ask_i, bid_i, ask_v, bid_v) for ms, ask_i, bid_i, ask_v, bid_v in records)
    return lzma.compress(raw)


def _zip_csv(filename: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, text.encode("utf-8"))
    return buf.getvalue()


class _FakeStreamEgress(Egress):
    """In-memory streaming egress double verifying headers, concurrency, and chunked streaming."""

    def __init__(self, responses: dict[str, tuple[int, bytes]] | None = None, *, delay: float = 0.0) -> None:
        super().__init__()
        self.responses: dict[str, tuple[int, bytes]] = dict(responses or {})
        self.delay = delay
        self.calls: list[tuple[str, str, dict | None]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def request(self, source_id: str, url: str, *, headers=None, accept_status=(), timeout=30, **_kw):
        self.calls.append((source_id, url, headers))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay > 0:
                await asyncio.sleep(self.delay)
            status, body = self.responses.get(url, (404, b""))
            if status >= 400 and status not in set(accept_status):
                raise MarketError("source_unavailable", f"HTTP {status}", source_id=source_id, status=status)
            return status, body, {}
        finally:
            self.in_flight -= 1

    @contextlib.asynccontextmanager
    async def stream(self, source_id: str, url: str, *, headers=None, accept_status=(), chunk_size=64, **_kw):
        self.calls.append((source_id, url, headers))
        status, body = self.responses.get(url, (404, b""))
        if status >= 400 and status not in set(accept_status):
            raise MarketError("source_unavailable", f"HTTP {status}", source_id=source_id, status=status)

        async def _chunks():
            for pos in range(0, len(body), max(1, min(chunk_size, 1024))):
                yield body[pos:pos + max(1, min(chunk_size, 1024))]

        yield status, {}, _chunks()


# ── 1. tick_agg: streaming quote & trade bar aggregator ──────────────────────


def test_tick_agg_quotes_mid_bid_mean_spread_sparse_and_ooo():
    base = 1_700_000_000 * NS
    # Second 0: 2 ticks; Second 1: empty (MUST stay sparse); Second 2: 2 ticks (one out-of-order back into sec 0).
    agg_mid = tick_agg.QuoteBarAggregator(NS, price_mode="mid")
    agg_mid.add(base + 100_000_000, 2000.00, 2000.40, 2.0)  # mid=2000.20, spread=0.40
    agg_mid.add(base + 500_000_000, 2000.20, 2000.80, 3.0)  # mid=2000.50, spread=0.60 -> mean spread=0.50
    agg_mid.add(base + 2 * NS + 50_000_000, 2001.00, 2001.20, 1.0)  # mid=2001.10, spread=0.20
    agg_mid.add(base + 2 * NS + 900_000_000, 2000.60, 2001.00, 4.0)  # mid=2000.80, spread=0.40 -> mean=0.30
    cols = agg_mid.finish()

    assert cols["time"].tolist() == [base, base + 2 * NS]  # empty second 1 NOT padded
    assert cols["close_time"].tolist() == [base + NS, base + 3 * NS]
    assert np.allclose(cols["open"], [2000.20, 2001.10])
    assert np.allclose(cols["high"], [2000.50, 2001.10])
    assert np.allclose(cols["low"], [2000.20, 2000.80])
    assert np.allclose(cols["close"], [2000.50, 2000.80])
    assert np.allclose(cols["volume"], [5.0, 5.0])
    assert np.allclose(cols["spread"], [0.50, 0.30])

    # Bid mode (MT5 FX/CFD) must use Bid for OHLC while still storing arithmetic mean (ask - bid) in spread.
    agg_bid = tick_agg.QuoteBarAggregator(NS, price_mode="bid")
    agg_bid.add_arrays(
        np.asarray([base + 100_000_000, base + 500_000_000, base + 2 * NS], dtype=np.int64),
        np.asarray([2000.00, 2000.20, 2001.00], dtype=np.float64),
        np.asarray([2000.40, 2000.80, 2001.20], dtype=np.float64),
    )
    bid_cols = agg_bid.finish()
    assert bid_cols["time"].tolist() == [base, base + 2 * NS]
    assert np.allclose(bid_cols["open"], [2000.00, 2001.00])
    assert np.allclose(bid_cols["close"], [2000.20, 2001.00])
    assert np.allclose(bid_cols["spread"], [0.50, 0.20])
    assert np.allclose(bid_cols["volume"], [2.0, 1.0])


def test_tick_agg_trades_flow_arbitrary_step_and_bounded_memory():
    base = 1_700_000_100 * NS  # exact 5-minute UTC boundary (1_700_000_100 % 300 == 0)
    agg = tick_agg.TradeBarAggregator(5 * 60 * NS)  # 5m step
    agg.add(base + 10 * NS, 100.0, 2.0, 1)
    agg.add(base + 20 * NS, 105.0, 3.0, -1)
    agg.add(base + 30 * NS, 98.0, 1.0, 1)
    # Skip bucket 1 (sparse), write bucket 2 with unknown side (0)
    agg.add(base + 10 * 60 * NS + 5 * NS, 110.0, 4.0, 0)
    cols = agg.finish()

    assert cols["time"].tolist() == [base, base + 10 * 60 * NS]
    assert cols["close_time"].tolist() == [base + 5 * 60 * NS, base + 15 * 60 * NS]
    assert np.allclose(cols["open"], [100.0, 110.0])
    assert np.allclose(cols["high"], [105.0, 110.0])
    assert np.allclose(cols["low"], [98.0, 110.0])
    assert np.allclose(cols["close"], [98.0, 110.0])
    assert np.allclose(cols["volume"], [6.0, 4.0])
    assert np.allclose(cols["turnover"], [100.0 * 2 + 105.0 * 3 + 98.0 * 1, 440.0])
    assert float(cols["buyVolume"][0]) == pytest.approx(3.0)
    assert float(cols["sellVolume"][0]) == pytest.approx(3.0)
    assert float(cols["delta"][0]) == pytest.approx(0.0)
    assert np.isnan(cols["buyVolume"][1])
    assert np.isnan(cols["sellVolume"][1])
    assert np.isnan(cols["delta"][1])

    # Bounded memory check: streaming 100,000 trades across 50,000 seconds must stay far below 80 MiB.
    tracemalloc.start()
    try:
        mem_agg = tick_agg.TradeBarAggregator(NS)
        for i in range(100_000):
            ts = base + (i // 2) * NS + (i % 2) * 100_000
            mem_agg.add(ts, 50_000.0 + (i % 10), 0.1, 1 if (i % 2 == 0) else -1)
        out = mem_agg.finish()
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert bars.length(out) == 50_000
    assert peak < 40 * 1024 * 1024  # < 40 MiB (hard target < 80 MiB)


def test_day_spill_buffer_writes_pops_and_deletes_temp_files(tmp_path: Path):
    day0 = int(datetime(2025, 5, 1, tzinfo=UTC).timestamp()) * NS
    day1 = day0 + DAY_NS
    spill = tick_agg.DaySpillBuffer(tmp_path / "spill")
    agg = tick_agg.TradeBarAggregator(NS)
    agg.add(day0 + 5 * NS, 100.0, 1.0, 1)
    agg.add(day1 + 5 * NS, 101.0, 2.0, -1)
    drained = agg.drain_before(day1)
    spill.write_columns(drained)
    spill.write_columns(agg.finish())

    assert spill.days() == [day0, day1]
    c0 = spill.pop_day(day0)
    assert c0["time"].tolist() == [day0 + 5 * NS]
    assert len(list(spill.dir.glob("*.parquet"))) == 1
    c1 = spill.pop_day(day1)
    assert c1["time"].tolist() == [day1 + 5 * NS]
    assert not spill.dir.exists()


# ── 2. Dukascopy .bi5 ticks, concurrency<=2 + UA, local quotes reuse ─────────


def test_dukascopy_bi5_ticks_concurrency_ua_and_local_quotes_reuse(tmp_path: Path):
    assert len(DUKASCOPY_LISTINGS) == 13
    assert DUKASCOPY_MAX_CONCURRENCY == 2
    assert "Mozilla/5.0" in DUKASCOPY_HEADERS["User-Agent"]

    # Pick a weekday: Monday 2025-05-05
    day_start = int(datetime(2025, 5, 5, 0, 0, tzinfo=UTC).timestamp()) * NS
    h10 = day_start + 10 * 3600 * NS
    h11 = day_start + 11 * 3600 * NS
    bi5_h10 = _pack_bi5_ticks([
        (100, 2500500, 2500000, 1.5, 2.5),   # bid=2500.00, ask=2500.50, mid=2500.25, spread=0.50
        (600, 2501300, 2501000, 0.5, 0.5),   # bid=2501.00, ask=2501.30, mid=2501.15, spread=0.30 -> mean spread=0.40
        (3200, 2502200, 2502000, 1.0, 1.0),  # sec +3 (sec +1, +2 empty -> sparse!)
    ])
    bi5_h11 = _pack_bi5_ticks([
        (500, 2503400, 2503000, 2.0, 1.0),   # bid=2503.00, ask=2503.40, mid=2503.20, spread=0.40
    ])
    decoded = decode_bi5_ticks(bi5_h10, h10, point_scale=1000.0)
    assert decoded["time"].tolist() == [h10 + 100_000_000, h10 + 600_000_000, h10 + 3_200_000_000]
    assert np.allclose(decoded["bid"], [2500.0, 2501.0, 2502.0])
    assert np.allclose(decoded["ask"], [2500.5, 2501.3, 2502.2])

    async def scenario():
        url_h10 = "https://datafeed.dukascopy.com/datafeed/XAUUSD/2025/04/05/10h_ticks.bi5"
        url_h11 = "https://datafeed.dukascopy.com/datafeed/XAUUSD/2025/04/05/11h_ticks.bi5"
        egress = _FakeStreamEgress({url_h10: (200, bi5_h10), url_h11: (200, bi5_h11)}, delay=0.01)
        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            src: DukascopySource = market.registry.entry("dukascopy").source
            src.tick_pace_seconds = 0.0
            cov = await src.describe("dukascopy")
            assert cov["concurrency"] <= 2
            bar_1s_rows = [r for r in cov["rows"] if r["kind"] == "bars" and any(p["timeframe"] == "1s" for p in r["periods"])]
            assert len(bar_1s_rows) == 2
            p1s = bar_1s_rows[0]["periods"][0]
            assert p1s["synthesizedFrom"] == "quotes"
            assert p1s["downloadBytesPerDay"] > 0 and p1s["diskBytesPerDay"] > 0
            q_rows = [r for r in cov["rows"] if r["kind"] == "quotes" and r.get("periods")]
            assert len(q_rows) == 2

            xau_id = market.identity.find_code("FX", "XAUUSD")
            rec = market.identity.record(xau_id)
            target = Target(rec, [])

            # 1. Fetch 1s bars via streaming .bi5 (concurrency <= 2 + browser UA).
            h_1s = await src.history(
                "dukascopy", target, "bars", "1s", "last",
                h10, h11 + 3600 * NS, ("day", day_start),
            )
            assert egress.max_in_flight <= 2
            assert all(hdrs and "Mozilla/5.0" in hdrs.get("User-Agent", "") for _sid, _u, hdrs in egress.calls)
            assert h_1s.columns["time"].tolist() == [h10, h10 + 3 * NS, h11]
            assert np.allclose(h_1s.columns["open"], [2500.25, 2502.10, 2503.20])
            assert np.allclose(h_1s.columns["close"], [2501.15, 2502.10, 2503.20])
            assert np.allclose(h_1s.columns["spread"], [0.40, 0.20, 0.40])

            # 2. Fetch quotes archive and persist locally; subsequent 1s must reuse local quotes with 0 HTTP calls.
            h_q = await src.history(
                "dukascopy", target, "quotes", None, "last",
                h10, h11 + 3600 * NS, ("day", day_start),
            )
            assert len(h_q.columns["time"]) == 4
            assert set(h_q.columns) == {"time", "bid", "ask", "flags"}
            q_key = SeriesKey(rec["instrumentId"], "quotes", "last", "continuous", None)
            market.store.write(q_key, h_q.columns, fetched=[(h10, h11 + 3600 * NS)], source="dukascopy")

            calls_before = len(egress.calls)
            h_1s_local = await src.history(
                "dukascopy", target, "bars", "1s", "last",
                h10, h11 + 3600 * NS, ("day", day_start),
            )
            assert len(egress.calls) == calls_before  # ZERO network requests!
            assert h_1s_local.columns["time"].tolist() == [h10, h10 + 3 * NS, h11]
            assert np.allclose(h_1s_local.columns["spread"], [0.40, 0.20, 0.40])
        finally:
            await market.close()

    asyncio.run(scenario())


def test_swissquote_poller_shares_single_poll_across_quotes_1s_and_1m(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        try:
            src: DukascopySource = market.registry.entry("dukascopy").source
            src.poll_seconds = 0.01
            poll_count = 0
            ticks = [
                {"bid": 2500.0, "ask": 2500.4, "mid": 2500.2, "ts": 1_700_000_000 * NS + 100_000_000},
                {"bid": 2500.2, "ask": 2500.8, "mid": 2500.5, "ts": 1_700_000_001 * NS + 100_000_000},
                {"bid": 2500.4, "ask": 2500.8, "mid": 2500.6, "ts": 1_700_000_002 * NS + 100_000_000},
            ]

            async def fake_bbo(code: str):
                nonlocal poll_count
                idx = min(poll_count, len(ticks) - 1)
                poll_count += 1
                return ticks[idx]

            src._swissquote_bbo = fake_bbo
            xau = market.identity.record(market.identity.find_code("FX", "XAUUSD"))
            target = Target(xau, [])

            s_q = src.live("dukascopy", target, "quotes", None)
            s_1s = src.live("dukascopy", target, "bars", "1s")
            s_1m = src.live("dukascopy", target, "bars", "1m")
            try:
                sub_q, sub_1s, sub_1m = await asyncio.gather(anext(s_q), anext(s_1s), anext(s_1m))
                assert sub_q["type"] == "subscribed"
                assert sub_1s["type"] == "subscribed"
                assert sub_1m["type"] == "subscribed"
                ev_q, b1, b_1m = await asyncio.gather(anext(s_q), anext(s_1s), anext(s_1m))
                assert ev_q["type"] == "ticker" and ev_q["quote"]["bid"] == "2500"
                # 1s stream produces forming bar for sec 0 then closed bar for sec 0 on rollover to sec 1.
                assert b1["type"] == "bar" and b1["closed"] is False
                assert b1["row"]["spread"] == pytest.approx(0.4)
                b2 = await anext(s_1s)
                assert b2["type"] == "bar" and b2["closed"] is True
                assert b2["row"]["time"] == 1_700_000_000 * NS
                assert b_1m["type"] == "bar" and b_1m["row"]["spread"] == pytest.approx(0.4)
                # Shared poller: only 1 task for XAUUSD, not 3!
                assert len(src._swissquote_poller._tasks) == 1
            finally:
                await s_q.aclose()
                await s_1s.aclose()
                await s_1m.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


# ── 3. MT5 Parquet IPC, spread price diff, 1s history & live poller ──────────


def test_mt5_parquet_ipc_cleanup_spread_price_diff_and_1s(tmp_path: Path):
    # Verify pure spread conversion helper.
    pts = np.asarray([20.0, 15.0, 0.0], dtype=np.float64)
    assert np.allclose(spread_points_to_price_diff(pts, 0.01), [0.20, 0.15, 0.0])
    assert np.isnan(spread_points_to_price_diff(20.0, None))

    # Verify mt5_worker._write_ticks_parquet writes readable Parquet.
    ipc_dir = tmp_path / "ipc_unit"
    res = mt5_worker._write_ticks_parquet(
        str(ipc_dir),
        "mt5_ticks",
        {
            "time_msc": np.asarray([1_700_000_000_100, 1_700_000_000_500, 1_700_000_002_100], dtype=np.int64),
            "bid": np.asarray([2000.0, 2000.2, 2001.0], dtype=np.float64),
            "ask": np.asarray([2000.4, 2000.8, 2001.2], dtype=np.float64),
            "flags": np.asarray([6, 6, 6], dtype=np.int32),
        },
    )
    assert res["rows"] == 3 and Path(res["parquetPath"]).is_file()

    async def scenario():
        fake_exe = tmp_path / "terminal64.exe"
        fake_exe.write_bytes(b"")
        day0 = int(datetime(2025, 5, 5, 0, 0, tzinfo=UTC).timestamp()) * NS
        t0_ms = day0 // 1_000_000

        written_paths: list[Path] = []
        worker_calls: list[tuple[str, dict]] = []

        class _FakeMt5Worker:
            async def call(self, op: str, **params):
                worker_calls.append((op, params))
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "DemoSrv", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_range":
                    t_s = day0 // NS
                    # Raw MT5 spread is integer 20 points; point=0.01 -> price diff 0.20!
                    return {"rows": [[t_s, 2000.0, 2001.0, 1999.5, 2000.5, 100.0, 0.0, 20]], "point": 0.01}
                if op == "ticks_range":
                    out_dir = params["out_dir"]
                    s_ms = int(params["start"]) * 1000
                    e_ms = int(params["end"]) * 1000
                    if s_ms <= t0_ms < e_ms:
                        pq_res = mt5_worker._write_ticks_parquet(
                            out_dir,
                            "mt5_ticks",
                            {
                                "time_msc": np.asarray([t0_ms + 100, t0_ms + 500, t0_ms + 2100], dtype=np.int64),
                                "bid": np.asarray([2000.0, 2000.2, 2001.0], dtype=np.float64),
                                "ask": np.asarray([2000.4, 2000.8, 2001.2], dtype=np.float64),
                                "flags": np.asarray([6, 6, 6], dtype=np.int32),
                            },
                        )
                        written_paths.append(Path(pq_res["parquetPath"]))
                        return pq_res
                    return {"parquetPath": None, "rows": 0}
                if op == "trades_range":
                    out_dir = params["out_dir"]
                    s_ms = int(params["start"]) * 1000
                    e_ms = int(params["end"]) * 1000
                    if s_ms <= t0_ms < e_ms:
                        pq_res = mt5_worker._write_ticks_parquet(
                            out_dir,
                            "mt5_trades",
                            {
                                "time_msc": np.asarray([t0_ms + 100, t0_ms + 500], dtype=np.int64),
                                "last": np.asarray([100.0, 102.0], dtype=np.float64),
                                "volume": np.asarray([5.0, 3.0], dtype=np.float64),
                                "flags": np.asarray([0x20, 0x40], dtype=np.int32),
                            },
                        )
                        written_paths.append(Path(pq_res["parquetPath"]))
                        return pq_res
                    return {"parquetPath": None, "rows": 0}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m")
        mt5_src: Mt5Source = market.registry.entry("mt5").source
        mt5_src.worker = _FakeMt5Worker()
        mt5_src.settings = {"terminalPath": str(fake_exe), "timezoneRule": "utc"}
        mt5_src._state["server"] = "DemoSrv"
        mt5_src._specs["DemoSrv"] = {
            "server": "DemoSrv",
            "symbols": {
                "XAUUSD": {"name": "XAUUSD", "point": 0.01, "digits": 2, "chartMode": 0},
                "FUTEX": {"name": "FUTEX", "point": 0.05, "digits": 2, "chartMode": 1},
            },
        }
        calendars.register_calendar("mt5:DemoSrv", timezone="UTC", day_start=None, verified=True)
        await market.start(load_catalogs=False)
        try:
            cov = await mt5_src.describe("mt5")
            row_1s = next(r for r in cov["rows"] if r["kind"] == "bars" and any(p["timeframe"] == "1s" for p in r["periods"]))
            assert row_1s["livePeriods"] == ["1s"]
            assert row_1s["periods"][0]["synthesizedFrom"] == "quotes"

            xau_id = market.identity.upsert_listings("mt5:DemoSrv", [{
                "code": "XAUUSD", "displaySymbol": "XAUUSD", "nativeId": "XAUUSD",
                "name": "Gold", "assetClass": "precious_metal", "calendarId": "mt5:DemoSrv",
            }], source="mt5")[0]
            xau = market.identity.record(xau_id)
            xau_target = Target(xau, [])

            # 1. MT5 1m bar spread must be price diff 0.20 (NOT integer 20).
            h_1m = await mt5_src.history("mt5", xau_target, "bars", "1m", "last", day0, day0 + 3600 * NS)
            assert float(h_1m.columns["spread"][0]) == pytest.approx(0.20)

            # 2. MT5 quotes via temp Parquet IPC -> sliced <=6h and temp Parquet unlinked immediately!
            h_q = await mt5_src.history("mt5", xau_target, "quotes", None, "last", day0, day0 + DAY_NS)
            assert len(h_q.columns["time"]) == 3
            ticks_calls = [c for c in worker_calls if c[0] == "ticks_range"]
            assert len(ticks_calls) == 4  # 24h / 6h = 4 slices
            assert written_paths and all(not p.exists() for p in written_paths)

            # 3. MT5 FX/CFD 1s bars: Bid prices + mean spread, sparse empty sec 1.
            h_1s = await mt5_src.history("mt5", xau_target, "bars", "1s", "last", day0, day0 + DAY_NS)
            assert h_1s.columns["time"].tolist() == [day0, day0 + 2 * NS]
            assert np.allclose(h_1s.columns["open"], [2000.0, 2001.0])
            assert np.allclose(h_1s.columns["close"], [2000.2, 2001.0])
            assert np.allclose(h_1s.columns["spread"], [0.50, 0.20])
            assert all(not p.exists() for p in written_paths)

            # 4. Local quotes reuse avoids IPC calls on MT5 1s.
            q_key = SeriesKey(xau_id, "quotes", "last", "continuous", None)
            market.store.write(q_key, h_q.columns, fetched=[(day0, day0 + DAY_NS)], source="mt5")
            calls_before = len(worker_calls)
            h_1s_local = await mt5_src.history("mt5", xau_target, "bars", "1s", "last", day0, day0 + DAY_NS)
            assert len(worker_calls) == calls_before
            assert np.allclose(h_1s_local.columns["spread"], [0.50, 0.20])

            # 5. MT5 exchange mode (chartMode == 1) 1s bars use trade prices + buy/sell flow.
            fut_id = market.identity.upsert_listings("mt5:DemoSrv", [{
                "code": "FUTEX", "displaySymbol": "FUTEX", "nativeId": "FUTEX",
                "name": "Exchange Future", "assetClass": "index", "calendarId": "mt5:DemoSrv",
            }], source="mt5")[0]
            fut_target = Target(market.identity.record(fut_id), [])
            h_fut_1s = await mt5_src.history("mt5", fut_target, "bars", "1s", "last", day0, day0 + 3600 * NS)
            assert h_fut_1s.columns["time"].tolist() == [day0]
            assert float(h_fut_1s.columns["open"][0]) == pytest.approx(100.0)
            assert float(h_fut_1s.columns["close"][0]) == pytest.approx(102.0)
            assert float(h_fut_1s.columns["buyVolume"][0]) == pytest.approx(5.0)
            assert float(h_fut_1s.columns["sellVolume"][0]) == pytest.approx(3.0)
            assert all(not p.exists() for p in written_paths)
        finally:
            await market.close()

    asyncio.run(scenario())


def test_mt5_live_1s_reuses_quote_poller(tmp_path: Path):
    async def scenario():
        fake_exe = tmp_path / "terminal64.exe"
        fake_exe.write_bytes(b"")
        tick_seq = [
            {"time_msc": 1_700_000_000_100, "bid": 2000.0, "ask": 2000.4, "last": 0.0, "volume": 1.0, "flags": 6},
            {"time_msc": 1_700_000_000_600, "bid": 2000.3, "ask": 2000.9, "last": 0.0, "volume": 1.0, "flags": 6},
            {"time_msc": 1_700_000_001_200, "bid": 2000.5, "ask": 2000.7, "last": 0.0, "volume": 1.0, "flags": 6},
        ]
        idx = 0
        polls = 0

        class _LiveWorker:
            async def call(self, op: str, **params):
                nonlocal idx, polls
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "DemoSrv", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "ticks_last":
                    polls += 1
                    t = tick_seq[min(idx, len(tick_seq) - 1)]
                    idx += 1
                    return {"connected": True, "ticks": {"XAUUSD": t}}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m")
        mt5_src: Mt5Source = market.registry.entry("mt5").source
        mt5_src.worker = _LiveWorker()
        mt5_src.poll_seconds = 0.01
        mt5_src.settings = {"terminalPath": str(fake_exe), "timezoneRule": "utc"}
        mt5_src._state["server"] = "DemoSrv"
        target = Target({"instrumentId": "vi2_xau", "symbol": "XAUUSD", "nativeId": "XAUUSD", "venueId": "mt5:DemoSrv"}, [])
        try:
            q_stream = mt5_src.live("mt5", target, "quotes", None)
            s1_stream = mt5_src.live("mt5", target, "bars", "1s")
            try:
                sub_q, sub_1s = await asyncio.gather(anext(q_stream), anext(s1_stream))
                assert sub_q["type"] == "subscribed"
                assert sub_1s["type"] == "subscribed"
                f1 = await anext(s1_stream)
                assert f1["type"] == "bar" and f1["closed"] is False and f1["row"]["open"] == 2000.0
                f2 = await anext(s1_stream)
                assert f2["type"] == "bar" and f2["closed"] is False and f2["row"]["spread"] == pytest.approx(0.5)
                c1 = await anext(s1_stream)
                assert c1["type"] == "bar" and c1["closed"] is True
                assert c1["row"]["time"] == 1_700_000_000 * NS
                assert c1["row"]["close"] == pytest.approx(2000.3)
                assert c1["row"]["spread"] == pytest.approx(0.5)
                assert len(mt5_src._quote_poller._subscribers["XAUUSD"]) == 2
            finally:
                await q_stream.aclose()
                await s1_stream.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


# ── 4. Crypto streaming 1s, Gate M1, Gate 404 honesty, M2a hyperliquid ──────


def test_binance_spot_streaming_1s_and_futures_aggtrades_to_1s(tmp_path: Path):
    day0 = int(datetime(2025, 5, 5, 0, 0, tzinfo=UTC).timestamp()) * NS
    t0_ms = day0 // 1_000_000
    spot_csv = (
        f"{t0_ms},100,102,99,101,10,0,1010,5,6,606,0\n"
        f"{t0_ms + 2000},101,103,100,102,8,0,816,4,3,306,0\n"
    )
    fut_agg_csv = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,100.0,2.0,1,1,{t0_ms + 100},false\n"
        f"2,102.0,1.0,2,2,{t0_ms + 600},true\n"
        f"3,105.0,4.0,3,3,{t0_ms + 3200},false\n"
    )
    spot_url = f"{binance_files.FILES}/spot/daily/klines/BTCUSDT/1s/BTCUSDT-1s-2025-05-05.zip"
    fut_url = f"{binance_files.FILES}/futures/um/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2025-05-05.zip"

    async def scenario():
        egress = _FakeStreamEgress({
            spot_url: (200, _zip_csv("BTCUSDT-1s-2025-05-05.csv", spot_csv)),
            fut_url: (200, _zip_csv("BTCUSDT-aggTrades-2025-05-05.csv", fut_agg_csv)),
        })
        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            src: CryptoSource = market.registry.entry("binance").source
            cov = await src.describe("binance")
            spot_1s_row = next(
                r for r in cov["rows"]
                if r["kind"] == "bars" and r["scope"].get("marketTypes") == ["spot"]
                and any(p["timeframe"] == "1s" for p in r["periods"])
            )
            assert "synthesizedFrom" not in spot_1s_row["periods"][0]
            fut_1s_row = next(
                r for r in cov["rows"]
                if r["kind"] == "bars" and "swap" in (r["scope"].get("marketTypes") or [])
                and any(p["timeframe"] == "1s" for p in r["periods"])
            )
            assert fut_1s_row["periods"][0]["synthesizedFrom"] == "trades"

            spot_rec = {
                "instrumentId": "vi1_btc_spot", "venueId": "binance", "symbol": "BTC/USDT",
                "nativeId": "BTCUSDT", "marketType": "spot", "contractOrientation": "none",
            }
            fut_rec = {
                "instrumentId": "vi1_btc_um", "venueId": "binance", "symbol": "BTC/USDT:USDT",
                "nativeId": "BTCUSDT", "marketType": "swap", "contractOrientation": "linear", "contractSize": "1",
            }
            bf = src.files["binance"]
            # Avoid live segment lookup network calls by seeding empty segments cache.
            bf._segments[("spot", "BTCUSDT")] = {"cuts": [], "none": []}
            bf._segments[("futures/um", "BTCUSDT")] = {"cuts": [], "none": []}
            src.markets = AsyncMock(return_value={"BTC/USDT:USDT": {"info": {}}})

            h_spot = await bf.history(Target(spot_rec, []), "bars", "1s", "last", day0, day0 + DAY_NS, ("day", day0))
            assert h_spot.columns["time"].tolist() == [day0, day0 + 2 * NS]
            assert np.allclose(h_spot.columns["buyVolume"], [6.0, 3.0])
            assert np.allclose(h_spot.columns["sellVolume"], [4.0, 5.0])

            h_fut = await bf.history(Target(fut_rec, []), "bars", "1s", "last", day0, day0 + DAY_NS, ("day", day0))
            assert h_fut.columns["time"].tolist() == [day0, day0 + 3 * NS]
            assert np.allclose(h_fut.columns["open"], [100.0, 105.0])
            assert np.allclose(h_fut.columns["close"], [102.0, 105.0])
            assert np.allclose(h_fut.columns["buyVolume"], [2.0, 4.0])
            assert np.allclose(h_fut.columns["sellVolume"], [1.0, 0.0])
            assert np.allclose(h_fut.columns["delta"], [1.0, 4.0])
            # Verify local trades reuse skips download.
            tr_key = SeriesKey(fut_rec["instrumentId"], "trades", "last", "continuous", None)
            market.store.write(
                tr_key,
                {
                    "time": np.asarray([day0 + 100_000_000], dtype=np.int64),
                    "price": np.asarray([100.0], dtype=np.float64),
                    "size": np.asarray([2.0], dtype=np.float64),
                    "side": np.asarray([1], dtype=np.int8),
                },
                fetched=[(day0, day0 + DAY_NS)],
                source="binance",
            )
            calls_before = len(egress.calls)
            h_fut_local = await bf.history(Target(fut_rec, []), "bars", "1s", "last", day0, day0 + DAY_NS, ("day", day0))
            assert len(egress.calls) == calls_before
            assert h_fut_local.columns["time"].tolist() == [day0]
        finally:
            await market.close()

    asyncio.run(scenario())


def test_bybit_and_okx_streaming_1s_and_bybit_1m_red_line(tmp_path: Path):
    day0 = int(datetime(2025, 5, 5, 0, 0, tzinfo=UTC).timestamp()) * NS
    t0_s = day0 // NS
    bybit_csv = (
        "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional,RPI\n"
        f"{t0_s}.1000,BTCUSDT,Buy,2.0,50000,PlusTick,m1,100000,2.0,100000,0\n"
        f"{t0_s}.8000,BTCUSDT,Sell,1.0,50100,MinusTick,m2,50100,1.0,50100,0\n"
        f"{t0_s + 4}.2000,BTCUSDT,Buy,3.0,50200,PlusTick,m3,150600,3.0,150600,0\n"
    )
    okx_csv = (
        "instrument_name,trade_id,side,price,size,created_time\n"
        f"BTC-USDT-SWAP,1,buy,50000,200,{t0_s * 1000 + 100}\n"  # contractSize=0.01 -> 2.0 BTC
        f"BTC-USDT-SWAP,2,sell,50050,100,{t0_s * 1000 + 500}\n"  # -> 1.0 BTC
    )
    bybit_url = f"{bybit_files.FILES}/trading/BTCUSDT/BTCUSDT2025-05-05.csv.gz"
    okx_url = f"{okx_files.FILES}/trades/daily/20250505/BTC-USDT-SWAP-trades-2025-05-05.zip"

    async def scenario():
        egress = _FakeStreamEgress({
            bybit_url: (200, gzip.compress(bybit_csv.encode("utf-8"))),
            okx_url: (200, _zip_csv("BTC-USDT-SWAP-trades-2025-05-05.csv", okx_csv)),
        })
        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            src: CryptoSource = market.registry.entry("bybit").source
            bybit_cov = await src.describe("bybit")
            # Red line: Bybit 1m stays native API (2018-11-01, no synthesizedFrom, no trade archives).
            bybit_swap_1m_row = next(
                r for r in bybit_cov["rows"]
                if r["kind"] == "bars" and "swap" in (r["scope"].get("marketTypes") or [])
                and any(p["timeframe"] == "1m" for p in r["periods"])
            )
            p1m = next(p for p in bybit_swap_1m_row["periods"] if p["timeframe"] == "1m")
            assert p1m["depth"] == "2018-11-01"
            assert "synthesizedFrom" not in p1m and "archives" not in p1m

            bybit_inst = {
                "instrumentId": "vi1_bybit_btc", "venueId": "bybit", "symbol": "BTC/USDT:USDT",
                "nativeId": "BTCUSDT", "marketType": "swap", "contractOrientation": "linear", "contractSize": "1",
            }
            hb = await src.files["bybit"].history(Target(bybit_inst, []), "bars", "1s", "last", day0, day0 + DAY_NS, ("day", day0))
            assert hb.columns["time"].tolist() == [day0, day0 + 4 * NS]
            assert np.allclose(hb.columns["buyVolume"], [2.0, 3.0])
            assert np.allclose(hb.columns["sellVolume"], [1.0, 0.0])

            okx_inst = {
                "instrumentId": "vi1_okx_btc", "venueId": "okx", "symbol": "BTC/USDT:USDT",
                "nativeId": "BTC-USDT-SWAP", "marketType": "swap", "contractOrientation": "linear", "contractSize": "0.01",
            }
            # OKX day boundary is UTC+8: 2025-05-05 UTC+8 starts at 2025-05-04 16:00 UTC.
            okx_day_start = day0 - 8 * 3600 * NS
            ho = await src.files["okx"].history(
                Target(okx_inst, []), "bars", "1s", "last", day0, day0 + DAY_NS, ("day", okx_day_start)
            )
            assert ho.columns["time"].tolist() == [day0]
            assert float(ho.columns["volume"][0]) == pytest.approx(3.0)
            assert float(ho.columns["buyVolume"][0]) == pytest.approx(2.0)
            assert float(ho.columns["sellVolume"][0]) == pytest.approx(1.0)
        finally:
            await market.close()

    asyncio.run(scenario())


def test_gate_streaming_day_spill_m1_spot_1m_5m_and_swap_404_honesty(tmp_path: Path):
    month_start = int(datetime(2024, 5, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
    day0 = month_start
    day1 = day0 + DAY_NS
    day2 = day1 + DAY_NS
    spot_deals_csv = (
        f"{day0 // NS + 10},d1,60000,1.5,buy\n"
        f"{day0 // NS + 40},d2,60100,0.5,sell\n"
        f"{day0 // NS + 75},d3,60200,2.0,buy\n"
        f"{day1 // NS + 15},d4,61000,1.0,sell\n"
    )
    spot_url = f"{gate_files.FILES}/spot/deals/202405/BTC_USDT-202405.csv.gz"
    swap_url_404 = f"{gate_files.FILES}/futures_usdt/deals/202611/BTC_USDT-202611.csv.gz"

    async def scenario():
        egress = _FakeStreamEgress({
            spot_url: (200, gzip.compress(spot_deals_csv.encode("utf-8"))),
            swap_url_404: (404, b""),
        })
        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            src: CryptoSource = market.registry.entry("gate").source
            cov = await src.describe("gate")
            spot_row = next(
                r for r in cov["rows"]
                if r["kind"] == "bars" and r["scope"].get("marketTypes") == ["spot"]
                and any(p["timeframe"] == "1m" for p in r["periods"])
            )
            p1m = next(p for p in spot_row["periods"] if p["timeframe"] == "1m")
            assert p1m["archives"][0]["until"] is None  # Precision M1: post-2024-04 no longer capped!

            spot_rec = {
                "instrumentId": "vi1_gate_spot", "venueId": "gate", "symbol": "BTC/USDT",
                "nativeId": "BTC_USDT", "marketType": "spot", "contractOrientation": "none",
            }
            gf = src.files["gate"]

            # 1. Precision M1: Gate spot 1m and 5m for 2024-05 synthesize from spot/deals via egress.stream.
            h_1m = await gf.history(Target(spot_rec, []), "bars", "1m", "last", day0, day2, ("month", month_start))
            assert h_1m.columns["time"].tolist() == [day0, day0 + 60 * NS, day1]
            assert np.allclose(h_1m.columns["volume"], [2.0, 2.0, 1.0])
            assert np.allclose(h_1m.columns["buyVolume"], [1.5, 2.0, 0.0])

            h_5m = await gf.history(Target(spot_rec, []), "bars", "5m", "last", day0, day2, ("month", month_start))
            assert h_5m.columns["time"].tolist() == [day0, day1]
            assert np.allclose(h_5m.columns["volume"], [4.0, 1.0])

            # 2. Multi-day Gate spot 1s uses day-by-day Parquet spill and pages day by day with next, cleaning up files.
            calls_before = len(egress.calls)
            h_1s_d0 = await gf.history(Target(spot_rec, []), "bars", "1s", "last", day0, day2, ("month", month_start))
            assert len(egress.calls) == calls_before + 1
            assert h_1s_d0.columns["time"].tolist() == [day0 + 10 * NS, day0 + 40 * NS, day0 + 75 * NS]
            assert h_1s_d0.next == day1

            h_1s_d1 = await gf.history(Target(spot_rec, []), "bars", "1s", "last", day1, day2, ("month", month_start))
            assert len(egress.calls) == calls_before + 1  # Served from day spill without re-downloading!
            assert h_1s_d1.columns["time"].tolist() == [day1 + 15 * NS]
            assert h_1s_d1.next is None
            assert not gf._spills  # All spill files cleaned up!

            # 3. Gate swap 1s 404 archive honestly returns missing=True.
            swap_rec = {
                "instrumentId": "vi1_gate_swap", "venueId": "gate", "symbol": "BTC/USDT:USDT",
                "nativeId": "BTC_USDT", "marketType": "swap", "settle": "USDT",
                "contractOrientation": "linear", "contractSize": "0.0001",
            }
            m_202611 = int(datetime(2026, 11, 1, tzinfo=UTC).timestamp()) * NS
            h_swap_404 = await gf.history(
                Target(swap_rec, []), "bars", "1s", "last", m_202611, m_202611 + DAY_NS, ("month", m_202611)
            )
            assert h_swap_404.missing is True
            assert bars.length(h_swap_404.columns) == 0
        finally:
            await market.close()

    asyncio.run(scenario())


def test_m2a_hyperliquid_declares_swap_market_type_for_empty_catalog_sampling(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m")
        await market.start(load_catalogs=False)
        try:
            entry = market.registry.entry("hyperliquid")
            cov = entry.coverage
            assert cov is not None
            for kind in ("bars", "quotes", "trades", "order_book"):
                kind_rows = [r for r in cov["rows"] if r["kind"] == kind]
                assert kind_rows
                assert kind_rows[0]["scope"].get("marketTypes") == ["swap"]
            sample = admin.sample_target(entry, identity=market.identity)
            assert sample is not None
            assert sample.instrument["marketType"] == "swap"
            assert sample.instrument["symbol"] == "BTC/USDT:USDT"
        finally:
            await market.close()

    asyncio.run(scenario())


# ── 5. Live 1s isolation, 60s flush cadence, TradeStreamHub, Binance @aggTrade ─


def test_live_upstream_for_strictly_isolates_sub_minute_from_minute_plus(tmp_path: Path):
    class _DualBandSource(Source):
        id = "dualband"
        descriptor = {
            "name": "DualBand",
            "sourceIds": ["dualband"],
            "kinds": ["bars"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": ["history", "live"],
        }

        async def describe(self, source_id: str) -> dict:
            # Deliberately list BOTH 1s and 1m in a single coverage row's livePeriods to prove upstream_for
            # enforces the < 1m vs >= 1m wall even when a source advertises both together.
            return coverage([
                row(
                    {"venues": ["dualband"]},
                    "bars",
                    [("1s", "2024-01-01", 1000), ("1m", "2024-01-01", 1000), ("1h", "2024-01-01", 1000)],
                    live="realtime",
                    live_periods=["1s", "1m"],
                    price_bases=["last"],
                ),
            ], concurrency=1, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
            return History(bars.empty(), empty_reason="source_has_none")

    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        src = _DualBandSource(market)
        market.registry.add(src)
        await market.registry.refresh("dualband")
        try:
            btc_id = market.identity.upsert_contracts("dualband", [{
                "venueId": "dualband", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                "marketType": "spot", "assetClass": "crypto", "base": "BTC", "quote": "USDT",
                "contractOrientation": "none", "calendarId": "24_7", "adjustmentEligible": False,
            }])[0]
            rec = market.identity.record(btc_id)
            inst = MarketInstrument.from_wire(rec)

            # 1h chart must select 1m live upstream, NEVER 1s!
            s_1h = ohlcv_series(inst, "1h")
            p_1h = market.data.plan(rec, s_1h, None)
            sess_1h = live.SeriesSession(market.sessions, ("1h",), rec, s_1h, p_1h, "production", 100, None)
            up_1h = market.sessions.upstream_for(sess_1h)
            assert up_1h is not None and up_1h.plan.base == "1m"
            assert up_1h._write_interval() == live.WRITE_EVERY

            # 5s / 15s / 30s must select 1s live upstream with ~60s write interval and sparse gap skip!
            for sub_tf in ("1s", "5s", "15s", "30s"):
                s_sub = ohlcv_series(inst, sub_tf)
                p_sub = market.data.plan(rec, s_sub, None)
                sess_sub = live.SeriesSession(market.sessions, (sub_tf,), rec, s_sub, p_sub, "production", 100, None)
                up_sub = market.sessions.upstream_for(sess_sub)
                assert up_sub is not None and up_sub.plan.base == "1s"
                assert up_sub._write_interval() == live.SUB_MINUTE_WRITE_EVERY
                assert await up_sub._missed_live_gap(10 * NS, 25 * NS) is None
        finally:
            await market.close()

    asyncio.run(scenario())


def test_trade_stream_hub_single_connection_fanout_and_binance_aggtrade_1s():
    async def scenario():
        # 1. TradeStreamHub shares ONE watch_trades task across trades consumer + 1s bars consumer + second trades consumer.
        trade_queue: asyncio.Queue = asyncio.Queue()
        watch_calls = 0

        class _FakePro:
            async def watch_trades(self, symbol: str):
                nonlocal watch_calls
                watch_calls += 1
                item = await trade_queue.get()
                if item is None:
                    raise StopAsyncIteration
                return item

            async def close(self):
                pass

        source = CryptoSource(SimpleNamespace(egress=None))
        fake_pro = _FakePro()
        inst = {
            "instrumentId": "vi1_bybit_btc", "venueId": "bybit", "symbol": "BTC/USDT:USDT",
            "nativeId": "BTCUSDT", "marketType": "swap", "contractOrientation": "linear", "contractSize": "1",
        }
        source.markets = AsyncMock(return_value={"BTC/USDT:USDT": {"id": "BTCUSDT", "spot": False, "linear": True}})
        source.pro_client = lambda venue, env="production": fake_pro
        target = Target(inst, [])

        try:
            bars_1s = source.live("bybit", target, "bars", "1s")
            obs_fp = source.live("bybit", target, "trades", None)
            obs_rec = source.live("bybit", target, "trades", None)

            # Start all three consumers concurrently so all attach to the hub BEFORE batch 1 arrives.
            t_b = asyncio.create_task(anext(bars_1s))
            t_fp = asyncio.create_task(anext(obs_fp))
            t_rec = asyncio.create_task(anext(obs_rec))
            await asyncio.sleep(0.02)
            assert source._trade_hub.active_streams() == 1

            await trade_queue.put([
                {"id": "1", "timestamp": 1_700_000_000_100, "price": 50000.0, "amount": 2.0, "side": "buy"},
                {"id": "2", "timestamp": 1_700_000_000_700, "price": 50010.0, "amount": 1.0, "side": "sell"},
            ])
            await trade_queue.put([
                {"id": "3", "timestamp": 1_700_000_002_200, "price": 50020.0, "amount": 3.0, "side": "buy"},
            ])

            # All 3 consumers receive subscribed + live data from the SINGLE hub stream!
            sub_b, sub_fp, sub_rec = await asyncio.gather(t_b, t_fp, t_rec)
            assert sub_b["type"] == "subscribed"
            assert sub_fp["type"] == "subscribed"
            assert sub_rec["type"] == "subscribed"
            assert source._trade_hub.active_streams() == 1

            ev_fp = await anext(obs_fp)
            ev_rec = await anext(obs_rec)
            assert len(ev_fp["rows"]) == 2 and len(ev_rec["rows"]) == 2

            b_form = await anext(bars_1s)
            assert b_form["type"] == "bar" and b_form["closed"] is False
            assert b_form["row"]["buyVolume"] == pytest.approx(2.0)
            assert b_form["row"]["sellVolume"] == pytest.approx(1.0)
            assert b_form["row"]["delta"] == pytest.approx(1.0)

            b_closed = await anext(bars_1s)
            assert b_closed["type"] == "bar" and b_closed["closed"] is True
            assert b_closed["row"]["time"] == 1_700_000_000 * NS

            b_next = await anext(bars_1s)
            assert b_next["type"] == "bar" and b_next["row"]["time"] == 1_700_000_002 * NS
            assert source._trade_hub.active_streams() == 1

            await bars_1s.aclose()
            await obs_fp.aclose()
            await obs_rec.aclose()
            assert source._trade_hub.active_streams() == 0

            # 2. Binance aggTrade route -> live 1s bars via WsPool.
            msg1 = json.dumps({
                "stream": "btcusdt@aggTrade",
                "data": {"e": "aggTrade", "E": 1_700_000_000_100, "T": 1_700_000_000_100,
                         "a": 10, "p": "60000.0", "q": "1.5", "m": False},
            })
            routed = crypto_live.binance_route(msg1)
            assert routed[0][0] == "btcusdt@aggTrade"
            assert routed[0][1]["type"] == "agg_trade" and routed[0][1]["isBuyerMaker"] is False
        finally:
            await source.close()

    asyncio.run(scenario())


def test_footprint_session_rejects_sub_minute_timeframes():
    async def scenario():
        with pytest.raises(MarketError) as exc_info:
            gen = footprint_session(SimpleNamespace(), {"timeframe": "15s", "instrument": {}})
            await anext(gen)
        assert exc_info.value.code == "unsupported"

    asyncio.run(scenario())


# ── 6. Review 1M: 1A-1 <-> 1A-2 end-to-end integration & edge-case guards ────


def test_cross_layer_1a1_1a2_dukascopy_1s_plan_fill_coverage_and_zerocopy_export(tmp_path: Path):
    """End-to-end seam test: Dukascopy 1s + Binance 1s/trades through Data.plan -> fill -> coverage_items -> Exports."""
    import pyarrow.parquet as pq

    from vocabulary.instruments import market_data_series

    day = datetime(2025, 3, 5, 0, 0, tzinfo=UTC)
    day_start = int(day.timestamp()) * NS
    h10_bi5 = _pack_bi5_ticks([
        (100, 110_010, 110_000, 1.0, 1.0),
        (500, 110_030, 110_010, 1.0, 1.0),
        (2_200, 110_040, 110_020, 2.0, 1.0),
    ])

    async def scenario():
        egress = _FakeStreamEgress({
            "https://datafeed.dukascopy.com/datafeed/EURUSD/2025/02/05/10h_ticks.bi5": (200, h10_bi5),
        })
        market = Market(None, tmp_path / "mkt_e2e", sources=[], egress=egress)
        try:
            await market.start(load_catalogs=False)
            duka = DukascopySource(market)
            crypto_src = CryptoSource(market)
            market.registry.add(duka)
            market.registry.add(crypto_src)
            await market.registry.refresh("dukascopy")
            await market.registry.refresh("binance")
            await market.registry.refresh("bybit")

            # 1) coverage_items MUST include 1s for BOTH Dukascopy AND Binance/Bybit (separate 1s coverage rows!).
            fx_id = market.identity.upsert_listings(
                "FX", [{"code": "EURUSD", "name": "EUR/USD", "assetClass": "fx", "calendarId": "FX_24_5"}],
                source="dukascopy",
            )[0]
            fx_rec = market.identity.record(fx_id)
            fx_cov = market.data.coverage_items(fx_rec, wanted={"ohlcv", "quotes"})
            fx_tfs = {item["timeframe"] for item in fx_cov if item["capability"] == "ohlcv"}
            assert "1s" in fx_tfs and "1m" in fx_tfs and "1d" in fx_tfs

            bn_inst = MarketInstrument(
                identityVersion=1, venueId="binance", symbol="BTC/USDT:USDT", displaySymbol="BTC/USDT:USDT",
                marketType="swap", assetClass="crypto", contractOrientation="linear", calendarId="24_7",
            ).wire_dict()
            bn_cov = market.data.coverage_items(bn_inst, wanted={"ohlcv"})
            assert "1s" in {item["timeframe"] for item in bn_cov}

            by_inst = MarketInstrument(
                identityVersion=1, venueId="bybit", symbol="BTC/USDT:USDT", displaySymbol="BTC/USDT:USDT",
                marketType="swap", assetClass="crypto", contractOrientation="linear", calendarId="24_7",
            ).wire_dict()
            by_cov = market.data.coverage_items(by_inst, wanted={"ohlcv"})
            assert "1s" in {item["timeframe"] for item in by_cov}
            assert "1m" in {item["timeframe"] for item in by_cov}

            # 2) Data.plan -> Data.fill on Dukascopy 1s through real planner/archive layers!
            s1s = ohlcv_series(MarketInstrument.from_wire(fx_rec), "1s")
            plan = market.data.plan(fx_rec, s1s, day_start)
            assert plan.source_id == "dukascopy" and plan.base == "1s"
            fill = await market.data.fill(plan, day_start, day_start + DAY_NS)
            assert fill.state == "done"

            local = market.data.local_rows(plan, day_start, day_start + DAY_NS)
            assert len(local["time"]) == 2
            assert local["spread"].tolist() == pytest.approx([0.00015, 0.0002])

            # 3) Internal handoff export of unadjusted 1s & trades hard-links (zero-copy) while user folder copies!
            k1s = plan.key
            ptr_1s = market.store.pointer(k1s)
            part_1s = market.store.directory(k1s) / ptr_1s["parts"]["2025-03-05"]
            stat_1s = part_1s.stat()

            handoff_res = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "selections": [{"instrument": fx_rec, "series": s1s.to_dict(), "start": day_start, "end": day_start + DAY_NS}],
                },
                workspace_id="ws1",
            )
            assert len(handoff_res["files"]) == 1
            handoff_path = Path(handoff_res["files"][0]["artifact"]["path"])
            assert handoff_path.stat().st_ino == stat_1s.st_ino
            assert part_1s.stat().st_mtime_ns == stat_1s.st_mtime_ns
            assert (handoff_path.parent / f"{handoff_path.name}.ttl").is_file()

            user_1s_dir = tmp_path / "user_1s"
            user_1s_res = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "destination": {"folder": str(user_1s_dir)},
                    "selections": [{"instrument": fx_rec, "series": s1s.to_dict(), "start": day_start, "end": day_start + DAY_NS}],
                },
                workspace_id="ws1",
            )
            user_1s_file = Path(user_1s_res["files"][0]["path"])
            assert user_1s_file.stat().st_ino != stat_1s.st_ino
            assert user_1s_file.stat().st_nlink == 1
            assert pq.read_table(user_1s_file).num_rows == 2

            # Also verify internal handoff hard-links trades without altering mtime.
            tr_key = SeriesKey(bn_inst["instrumentId"], "trades", "last", "continuous", None)
            market.store.write(
                tr_key,
                {
                    "time": np.array([day_start + NS, day_start + 2 * NS], dtype=np.int64),
                    "price": np.array([60000.0, 60010.0]),
                    "size": np.array([0.5, 1.0]),
                    "side": np.array([1, -1], dtype=np.int8),
                },
                fetched=[(day_start, day_start + DAY_NS)],
                source="binance",
            )
            tr_part = market.store.directory(tr_key) / market.store.pointer(tr_key)["parts"]["2025-03-05"]
            tr_stat = tr_part.stat()
            tr_series = market_data_series(MarketInstrument.from_wire(bn_inst), "trades")
            tr_handoff = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "selections": [{"instrument": bn_inst, "series": tr_series.to_dict(), "start": day_start, "end": day_start + DAY_NS}],
                },
                workspace_id="ws1",
            )
            tr_hp = Path(tr_handoff["files"][0]["artifact"]["path"])
            assert tr_hp.stat().st_ino == tr_stat.st_ino
            assert tr_part.stat().st_mtime_ns == tr_stat.st_mtime_ns
        finally:
            await market.close()

    asyncio.run(scenario())


def test_dukascopy_multiday_resume_guard_and_gate_spill_cancel_rerequest(tmp_path: Path):
    """Verify Dukascopy non-archive multi-day resume never drops earlier days, and Gate spill survives cancel+restart."""
    d1 = int(datetime(2025, 3, 4, 0, 0, tzinfo=UTC).timestamp()) * NS
    d2 = int(datetime(2025, 3, 5, 0, 0, tzinfo=UTC).timestamp()) * NS
    h0_bi5 = _pack_bi5_ticks([(100, 110_010, 110_000, 1.0, 1.0)])

    async def scenario():
        # 1) Dukascopy multi-day non-archive fetch where hour 1 of day 2 returns HTTP 500:
        #    MUST preserve fetched_start=d2 and mark [d2+1h, d2+1d) unavailable (never mark d1 empty 'have'!).
        egress = _FakeStreamEgress({
            "https://datafeed.dukascopy.com/datafeed/EURUSD/2025/02/05/00h_ticks.bi5": (200, h0_bi5),
            "https://datafeed.dukascopy.com/datafeed/EURUSD/2025/02/05/01h_ticks.bi5": (500, b"boom"),
        })
        duka = DukascopySource(SimpleNamespace(egress=egress, root=tmp_path / "duka", store=None))
        fx = {"instrumentId": "vi2_eurusd", "venueId": "FX", "symbol": "EURUSD", "assetClass": "fx", "calendarId": "FX_24_5"}
        res = await duka.history("dukascopy", Target(fx, []), "bars", "1s", "last", d1, d2 + DAY_NS, None)
        assert res.fetched_start == d2
        assert res.next is None
        assert len(res.unavailable) == 1
        assert res.unavailable[0][0] == d2 + 3600 * NS

        # 2) Gate spill buffer: pop day 1, then simulate cancellation and re-request from day 1 -> re-streams cleanly!
        m_start = int(datetime(2025, 4, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
        deals_csv = "\n".join([
            f"{m_start // NS + 10},1,100.0,1.0,buy",
            f"{(m_start + DAY_NS) // NS + 10},2,101.0,2.0,sell",
        ]).encode("utf-8")
        gz = gzip.compress(deals_csv)
        spot_rec = {
            "instrumentId": "vi1_gate_btc", "venueId": "gate", "symbol": "BTC/USDT",
            "nativeId": "BTC_USDT", "marketType": "spot", "contractOrientation": "none", "contractSize": "1",
        }
        tmp_gf = gate_files.GateFiles(SimpleNamespace(egress=_FakeStreamEgress(), market=SimpleNamespace(root=tmp_path / "gate0", store=None)))
        deals_url = tmp_gf._url("spot", "deals", spot_rec, m_start)
        g_egress = _FakeStreamEgress({deals_url: (200, gz)})
        gf = gate_files.GateFiles(SimpleNamespace(egress=g_egress, market=SimpleNamespace(root=tmp_path / "gate", store=None)))
        try:
            h1 = await gf.history(Target(spot_rec, []), "bars", "1s", "last", m_start, m_start + 3 * DAY_NS, ("month", m_start))
            assert len(h1.columns["time"]) == 1 and h1.next == m_start + DAY_NS
            # Re-request day 1 instead of day 2 (cancelled job restarted from start): must NOT return source_has_none!
            h1_retry = await gf.history(Target(spot_rec, []), "bars", "1s", "last", m_start, m_start + 3 * DAY_NS, ("month", m_start))
            assert h1_retry.empty_reason is None
            assert len(h1_retry.columns["time"]) == 1
            assert h1_retry.columns["close"].tolist() == pytest.approx([100.0])
        finally:
            gf.close()

    asyncio.run(scenario())


def test_mt5_1s_spread_decimals_clean_rounding(tmp_path: Path):
    """MT5 1s quote-synthesized bars round mean (ask - bid) cleanly by symbol precision without IEEE-754 float tails."""
    t0 = int(datetime(2025, 3, 5, 10, 0, 0, tzinfo=UTC).timestamp()) * NS

    class _FakeWorker:
        async def call(self, op: str, **kwargs):
            if op == "connect":
                return {
                    "pid": 1,
                    "terminal": {"maxbars": 100_000, "connected": True},
                    "account": {"server": "DemoSrv", "login": 1, "currency": "USD", "leverage": 100},
                }
            if op == "ticks_range":
                return mt5_worker._write_ticks_parquet(
                    kwargs["out_dir"],
                    "mt5_ticks",
                    {
                        "time_msc": np.asarray([t0 // 1_000_000 + 100, t0 // 1_000_000 + 500], dtype=np.int64),
                        "bid": np.asarray([1.10000, 1.10000], dtype=np.float64),
                        "ask": np.asarray([1.10014, 1.10014], dtype=np.float64),
                        "flags": np.asarray([6, 6], dtype=np.int32),
                    },
                )
            raise AssertionError(op)

        async def close(self):
            pass

    async def scenario():
        fake_term = tmp_path / "terminal64.exe"
        fake_term.write_bytes(b"MZ")
        mkt = SimpleNamespace(root=tmp_path / "mkt_mt5", store=None, egress=None)
        mt5 = Mt5Source(mkt, worker=_FakeWorker())
        mt5.settings["terminalPath"] = str(fake_term)
        mt5.settings["timezoneRule"] = "utc"
        mt5._specs["DemoSrv"] = {"server": "DemoSrv", "symbols": {"EURUSD": {"name": "EURUSD", "chartMode": 0, "point": 0.00001, "digits": 5}}}
        rec = {
            "instrumentId": "vi2_mt5_eur", "venueId": "mt5:DemoSrv", "symbol": "EURUSD",
            "nativeId": "EURUSD", "assetClass": "fx", "calendarId": "mt5:DemoSrv",
        }
        res = await mt5.history("mt5", Target(rec, []), "bars", "1s", "last", t0, t0 + 10 * NS)
        assert len(res.columns["time"]) == 1
        # Raw float 1.10014 - 1.10000 in Python is 0.00014000000000014; rounded to 7 decimals it is exact 0.00014!
        assert res.columns["spread"][0] == 0.00014

    asyncio.run(scenario())
