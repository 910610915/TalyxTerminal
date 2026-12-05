"""Regression tests for all 15 independent review #2 Market fixes.

Every test exercises real Market storage, real DuckDB/NumPy/calendar/HTTP logic,
and never mocks core module operators.
"""

from __future__ import annotations

import asyncio
import json
import lzma
import struct
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import numpy as np
import pytest
from talyx_sdk.errors import ContractError

from modules.market.backend import bars, calendars
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.intel import _is_sec_gov_url
from modules.market.backend.microstructure import (
    backfill_bar_volumes_from_trades,
    trade_session_scope,
)
from modules.market.backend.models import DataCoverageOutput
from modules.market.backend.panel import _dedup_display_coverage, dataset_of
from modules.market.backend.screener_formula import _eval_formula_ast, _EvalContext, analyze_formula
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.mt5 import TICK_FLAG_BUY, Mt5Source
from modules.market.backend.sources.precious import PRECIOUS_LISTINGS, DukascopySource
from modules.market.backend.sources.sina import SinaSource
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, MarketSeries, market_data_series


class _LocalHTTPServer:
    def __init__(self, handler_fn):
        self._handler_fn = handler_fn
        parent = self

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                status, ctype, body = parent._handler_fn(self.path)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self._srv = HTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._srv.server_port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()


# ── [P0 #1] SinaSource.history code_spans unpacking & multi-span merge ──


def test_r2_p0_1_sina_history_single_and_renamed_code_spans(tmp_path: Path):
    seen_symbols: list[str] = []

    def handle(path: str):
        from urllib.parse import parse_qs, urlsplit

        qs = parse_qs(urlsplit(path).query)
        sym = (qs.get("symbol") or [""])[0]
        seen_symbols.append(sym)
        if sym == "sh600001":
            rows = [
                {"day": "2024-01-02", "open": "10.0", "high": "10.5", "low": "9.9", "close": "10.2", "volume": "1000"},
                {"day": "2024-01-03", "open": "10.2", "high": "10.8", "low": "10.1", "close": "10.6", "volume": "1200"},
            ]
        elif sym == "sh600999":
            rows = [
                {"day": "2024-01-04", "open": "10.6", "high": "11.0", "low": "10.5", "close": "10.9", "volume": "1500"},
                {"day": "2024-01-05", "open": "10.9", "high": "11.2", "low": "10.7", "close": "11.1", "volume": "1800"},
            ]
        else:
            rows = []
        return 200, "application/json", json.dumps(rows).encode("utf-8")

    async def run():
        with _LocalHTTPServer(handle) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                src = SinaSource(m)
                src.kline_url = f"{srv.base_url}/kline"
                src.min_interval_seconds = 0.0

                iid = m.identity.upsert_listings(
                    "CN",
                    [{"code": "600999.SH", "name": "Renamed CN", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
                    source="test",
                )[0]
                rec = m.identity.record(iid)

                t_start = int(calendars.local_midnight("XSHG", np.asarray([np.datetime64("2024-01-02", "D")]))[0])
                t_cut = int(calendars.local_midnight("XSHG", np.asarray([np.datetime64("2024-01-04", "D")]))[0])
                t_end = int(calendars.local_midnight("XSHG", np.asarray([np.datetime64("2024-01-06", "D")]))[0])

                # 1. Single span
                single_target = Target(rec, [])
                h1 = await src.history("sina", single_target, "bars", "1d", "last", t_cut, t_end)
                assert bars.length(h1.columns) == 2
                assert h1.columns["close"].tolist() == pytest.approx([10.9, 11.1])

                # 2. Multi-span across ticker rename (600001.SH -> 600999.SH)
                seen_symbols.clear()
                renamed_target = Target(
                    rec,
                    [
                        {"code": "600001.SH", "from": None, "until": str(t_cut)},
                        {"code": "600999.SH", "from": str(t_cut), "until": None},
                    ],
                )
                h2 = await src.history("sina", renamed_target, "bars", "1d", "last", t_start, t_end)
                assert seen_symbols == ["sh600001", "sh600999"]
                assert bars.length(h2.columns) == 4
                assert h2.columns["close"].tolist() == pytest.approx([10.2, 10.6, 10.9, 11.1])
                assert np.all(np.diff(h2.columns["time"]) > 0)
            finally:
                await m.close()

    asyncio.run(run())


# ── [P0 #2] Live snapshots must never be shadowed by all-NaN financials ──


def test_r2_p0_2_screener_live_snapshots_not_shadowed_by_nan_financials(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            # 1. Crypto instruments with NO financials.parquet -> preset:crypto_market_cap & sortBy="market_cap"
            id_btc = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTCUSDT", "name": "Bitcoin", "base": "BTC", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            id_eth = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "ETH/USDT", "displaySymbol": "ETH/USDT",
                    "venueSymbol": "ETHUSDT", "name": "Ethereum", "base": "ETH", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            assert not m.merged.financials_path.exists()

            res_cap = await m.screener.run(
                {
                    "presetId": "preset:crypto_market_cap",
                    "mode": "formula",
                    "fill": "none",
                    "liveQuotes": {
                        id_btc: {"price": 90_000.0, "changePct": 2.5, "volume": 1000.0, "turnover": 9e7, "marketCap": 1.8e12},
                        id_eth: {"price": 3_000.0, "changePct": 1.5, "volume": 5000.0, "turnover": 1.5e7, "marketCap": 3.6e11},
                    },
                },
                None,
            )
            cols = [c["name"] for c in res_cap["columns"]]
            assert res_cap["total"] == 2
            mc_idx = cols.index("market_cap")
            id_idx = cols.index("instrumentId")
            assert [r[id_idx] for r in res_cap["rows"]] == [id_btc, id_eth]
            assert [r[mc_idx] for r in res_cap["rows"]] == [pytest.approx(1.8e12), pytest.approx(3.6e11)]

            # Clicking sortBy="market_cap" on a pct formula must still populate & sort market_cap column!
            res_sort = await m.screener.run(
                {
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "crypto"},
                    "formula": "pct > 0",
                    "sortBy": "market_cap",
                    "sortDir": "asc",
                    "fill": "none",
                    "liveQuotes": {
                        id_btc: {"price": 90_000.0, "changePct": 2.5, "marketCap": 1.8e12},
                        id_eth: {"price": 3_000.0, "changePct": 1.5, "marketCap": 3.6e11},
                    },
                },
                None,
            )
            s_cols = [c["name"] for c in res_sort["columns"]]
            assert [r[s_cols.index("instrumentId")] for r in res_sort["rows"]] == [id_eth, id_btc]
            assert [r[s_cols.index("market_cap")] for r in res_sort["rows"]] == [pytest.approx(3.6e11), pytest.approx(1.8e12)]

            # 2. Live equity pe / pb / market_cap with NO financials.parquet
            id_a = m.identity.upsert_listings(
                "US",
                [
                    {"code": "VALA", "name": "Value A", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"},
                    {"code": "EXPZ", "name": "Expensive Z", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"},
                ],
                source="test",
            )
            res_val = await m.screener.run(
                {
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "US"},
                    "formula": "pe < 20 and pb < 3 and market_cap > 1000000000",
                    "sortBy": "pe",
                    "sortDir": "asc",
                    "fill": "none",
                    "liveQuotes": {
                        "VALA": {"price": 50.0, "pe": 12.5, "pb": 1.8, "marketCap": 5e9},
                        "EXPZ": {"price": 200.0, "pe": 45.0, "pb": 8.0, "marketCap": 2e10},
                    },
                },
                None,
            )
            v_cols = [c["name"] for c in res_val["columns"]]
            assert res_val["total"] == 1
            assert res_val["rows"][0][v_cols.index("instrumentId")] == id_a[0]
            assert res_val["rows"][0][v_cols.index("pe")] == pytest.approx(12.5)
            assert res_val["rows"][0][v_cols.index("pb")] == pytest.approx(1.8)

            # 3. Historical asOf prioritizes finite historical financials over live snapshot
            known_t = int(datetime(2025, 4, 1, tzinfo=UTC).timestamp()) * NS
            period_t = int(datetime(2025, 3, 31, tzinfo=UTC).timestamp()) * NS
            m.research.documents["financials"].write(
                id_a[0],
                {"rows": [{"periodEnd": period_t, "periodKind": "FQ", "knownAt": known_t, "metric": "pe", "value": 8.0}]},
            )
            m.merged.rebuild()
            res_hist = await m.screener.run(
                {
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "US"},
                    "formula": "pe < 10",
                    "asOf": "2025-05-01",
                    "fill": "none",
                    "liveQuotes": {"VALA": {"price": 50.0, "pe": 30.0}},
                },
                None,
            )
            h_cols = [c["name"] for c in res_hist["columns"]]
            assert res_hist["total"] == 1
            assert res_hist["rows"][0][h_cols.index("pe")] == pytest.approx(8.0)
        finally:
            await m.close()

    asyncio.run(run())


# ── [P1 #3] screens._normalize_scope preserves pool, venue, marketType, includeInactive ──


def test_r2_p1_3_screens_normalize_scope_roundtrip_and_validation(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            ws = "ws-r2-scope"
            saved_cn = await m.screens.write_action(
                {
                    "operation": {
                        "op": "save",
                        "name": "CN Limit Up Copy",
                        "mode": "formula",
                        "scope": {"kind": "market", "market": "CN", "pool": "limit_up", "includeInactive": True},
                        "timeframe": "1d",
                        "formula": "is_limit_up == True",
                    }
                },
                ws,
            )
            sc_cn = saved_cn["screen"]
            reloaded_cn = (await m.screens.read_action({"view": "one", "screenId": sc_cn["id"]}, ws))["screen"]
            assert reloaded_cn["scope"] == {
                "kind": "market",
                "market": "CN",
                "pool": "limit_up",
                "includeInactive": True,
            }

            saved_cr = await m.screens.write_action(
                {
                    "operation": {
                        "op": "save",
                        "name": "Binance Perp OI",
                        "mode": "formula",
                        "scope": {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "swap"},
                        "timeframe": "1d",
                        "formula": "oi > 0",
                    }
                },
                ws,
            )
            reloaded_cr = (await m.screens.read_action({"view": "one", "screenId": saved_cr["screen"]["id"]}, ws))["screen"]
            assert reloaded_cr["scope"] == {
                "kind": "market",
                "market": "crypto",
                "venue": "binance",
                "marketType": "swap",
            }

            with pytest.raises(ContractError) as exc_pool:
                await m.screens.write_action(
                    {
                        "operation": {
                            "op": "save",
                            "name": "Bad Pool",
                            "mode": "formula",
                            "scope": {"kind": "market", "market": "CN", "pool": "nonexistent_pool"},
                            "timeframe": "1d",
                            "formula": "pct > 0",
                        }
                    },
                    ws,
                )
            assert exc_pool.value.code == "invalid_input"

            with pytest.raises(ContractError) as exc_mt:
                await m.screens.write_action(
                    {
                        "operation": {
                            "op": "save",
                            "name": "Bad MT",
                            "mode": "formula",
                            "scope": {"kind": "market", "market": "crypto", "venue": "binance", "marketType": "bogus"},
                            "timeframe": "1d",
                            "formula": "pct > 0",
                        }
                    },
                    ws,
                )
            assert exc_mt.value.code == "invalid_input"
        finally:
            await m.close()

    asyncio.run(run())


# ── [P1 #4] Equity with marketType='spot' matches bare live_quotes while crypto stays isolated ──


def test_r2_p1_4_screener_equity_spot_hits_bare_live_quotes_crypto_isolated(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            id_aapl = m.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple Inc", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="test",
            )[0]
            id_bn = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC", "base": "BTC", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            id_okx = m.identity.upsert_contracts(
                "okx",
                [{
                    "venueId": "okx", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTC-USDT", "name": "BTC", "base": "BTC", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            rec_aapl = m.identity.record(id_aapl)
            assert rec_aapl.get("marketType") == "spot"
            assert rec_aapl.get("assetClass") == "equity"

            recs = [rec_aapl, m.identity.record(id_bn), m.identity.record(id_okx)]
            empty_cols = {c: np.empty((3, 0), dtype=np.float64) for c in ("open", "high", "low", "close", "volume", "turnover")}
            live_q = {
                "AAPL": {"price": 225.5, "changePct": 1.8},
                "BTC/USDT": {"price": 99999.0},  # bare crypto symbol MUST NOT leak into either exchange
                "binance:BTC/USDT": {"price": 88000.0},
            }
            snap, _ = m.screener._build_snapshots(
                recs,
                [r["symbol"] for r in recs],
                [r["name"] for r in recs],
                [r["venueId"] for r in recs],
                ["", "", ""],
                empty_cols,
                np.zeros(3, dtype=np.int32),
                None,
                live_q,
            )
            assert snap["last"][0] == pytest.approx(225.5)
            assert snap["last"][1] == pytest.approx(88000.0)
            assert np.isnan(snap["last"][2])
        finally:
            await m.close()

    asyncio.run(run())


# ── [P1 #5] Consistent trades sessionScope across jobs/data/microstructure for US & MT5 ──


def test_r2_p1_5_trades_session_scope_consistent_for_us_and_mt5(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            id_us = m.identity.upsert_listings(
                "US",
                [{"code": "MSFT", "name": "Microsoft", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="test",
            )[0]
            id_mt5 = m.identity.upsert_listings(
                "mt5:Demo",
                [{"code": "EURUSD", "name": "Euro vs USD", "assetClass": "fx", "currency": "USD", "calendarId": "mt5:Demo"}],
                source="mt5",
            )[0]
            for iid, _cal in ((id_us, "XNYS"), (id_mt5, "mt5:Demo")):
                rec = m.identity.record(iid)
                model = MarketInstrument.from_wire(rec)
                vocab_series = market_data_series(model, "trades")
                assert vocab_series.sessionScope == "regular"
                assert trade_session_scope(rec) == vocab_series.sessionScope
                assert m.microstructure.trades_key(rec).session_scope == vocab_series.sessionScope

                # Seed one closed 1h OHLCV bar
                b_open = int(datetime(2026, 3, 2, 15, 0, tzinfo=UTC).timestamp()) * NS
                b_close = b_open + 3600 * NS
                bar_key = SeriesKey(iid, "ohlcv", "last", "regular", "1h")
                m.store.write(
                    bar_key,
                    {
                        "time": np.asarray([b_open], dtype=np.int64),
                        "close_time": np.asarray([b_close], dtype=np.int64),
                        "open": np.asarray([100.0]),
                        "high": np.asarray([102.0]),
                        "low": np.asarray([99.0]),
                        "close": np.asarray([101.0]),
                        "volume": np.asarray([15.0]),
                    },
                    source="test",
                    fetched=[(b_open, b_close)],
                )

                # Commit trades via Data.commit using market_data_series (same path as jobs.plan / read_data)
                plan = m.data.plan(rec, vocab_series, b_open)
                plan.source_id = "test_trades"
                tr_hist = History({
                    "time": np.asarray([b_open + 60 * NS, b_open + 120 * NS, b_open + 180 * NS], dtype=np.int64),
                    "price": np.asarray([100.5, 101.0, 101.0]),
                    "size": np.asarray([4.0, 6.0, 5.0]),
                    "side": np.asarray([1, 1, -1], dtype=np.int8),
                })
                await m.data.commit(plan, tr_hist, b_open, b_close)

                # 1. OHLCV buyVolume/sellVolume backfilled from the exact same regular trades key
                stored_bar = m.store.read(bar_key, b_open, b_close)
                assert stored_bar["buyVolume"][0] == pytest.approx(10.0)
                assert stored_bar["sellVolume"][0] == pytest.approx(5.0)

                # 2. Data.render computes streaming POC from the same trades key
                bar_series = MarketSeries(
                    instrumentId=iid, capability="ohlcv", timeframe="1h",
                    priceBasis="last", sessionScope="regular", adjustment="raw",
                )
                bar_plan = m.data.plan(rec, bar_series, b_open, local_only=True)
                rendered = m.data.render(bar_plan, stored_bar)
                assert "poc" in rendered
                assert rendered["poc"][0] == pytest.approx(101.0)

                # 3. Footprint reads the exact same trades key
                fp = await m.microstructure.read_footprint({
                    "symbol": iid,
                    "timeframe": "1h",
                    "mode": "trades",
                    "start": "2026-03-02T14:00:00Z",
                    "end": "2026-03-02T17:00:00Z",
                    "priceStep": 0.5,
                })
                assert fp["total"] == 1
                assert fp["bars"][0]["buyVolume"] == pytest.approx(10.0)
                assert fp["bars"][0]["sellVolume"] == pytest.approx(5.0)
        finally:
            await m.close()

    asyncio.run(run())


# ── [P1 #6] Jobs terminal state never overwritten by slow in-flight progress save ──


def test_r2_p1_6_jobs_concurrent_save_never_overwrites_terminal_state(tmp_path: Path, monkeypatch):
    import modules.market.backend.jobs as jobs_mod

    orig_write_atomic = jobs_mod.write_atomic
    slow_entered = threading.Event()
    release_slow = threading.Event()

    def slow_first_running_write(path, data: bytes):
        parsed = json.loads(data)
        if parsed.get("state") == "running" and not slow_entered.is_set():
            slow_entered.set()
            release_slow.wait(timeout=5.0)
        return orig_write_atomic(path, data)

    monkeypatch.setattr(jobs_mod, "write_atomic", slow_first_running_write)

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            job = jobs_mod.Job({
                "jobId": "job_race_test",
                "key": "k-race",
                "request": {"targets": [], "kinds": []},
                "createdAt": now_ns(),
                "workspaceId": "ws-1",
                "state": "running",
                "start": None,
                "end": None,
                "environment": "production",
                "items": [{"id": "i1", "state": "pending", "rows": 0, "bytes": 0, "problem": None}],
                "unmappedMembers": 0,
                "expansionFailures": [],
                "waitingFor": None,
                "waitingUntil": None,
                "interruption": None,
            })
            m.jobs.jobs[job.id] = job
            job.saved_at = 0.0

            # Kick off throttled background progress save ("running") that blocks in worker write_atomic.
            m.jobs.save_progress(job)
            assert job._save_task is not None
            await asyncio.to_thread(slow_entered.wait, 3.0)
            assert slow_entered.is_set()

            # Mutate job.record to terminal "completed" and concurrent item mutation while slow save is in flight.
            job.record["items"][0]["state"] = "done"
            job.record["items"].append({"id": "i2", "state": "done", "rows": 5, "bytes": 160, "problem": None})
            job.record["state"] = "completed"

            # Launch terminal save concurrently while slow save is still inside write_atomic.
            terminal_task = asyncio.create_task(m.jobs.save_async(job))
            await asyncio.sleep(0.05)
            release_slow.set()
            await asyncio.gather(job._save_task, terminal_task)

            on_disk = json.loads((m.jobs.root / f"{job.id}.json").read_text(encoding="utf-8"))
            assert on_disk["state"] == "completed"
            assert len(on_disk["items"]) == 2
        finally:
            release_slow.set()
            await m.close()

    asyncio.run(run())


# ── [P1 #7] Precious synth fetched_start, FX_24_5 first-bar lookback & board_global trading dates ──


def test_r2_p1_7_precious_fetched_start_fx_first_bar_and_board_global_dates(tmp_path: Path):
    def make_bi5(candles: list[tuple[int, float, float, float, float, float]]) -> bytes:
        # (offset_sec, open, close, low, high, vol) with point_scale=1000
        raw = b"".join(
            struct.pack(">5If", off, int(o * 1000), int(c * 1000), int(lo * 1000), int(hi * 1000), vol)
            for off, o, c, lo, hi, vol in candles
        )
        return lzma.compress(raw)

    # Pick a fixed Wednesday in the current year (guaranteed < now if we go back 7 days from today)
    now = now_ns()
    today_utc = datetime.fromtimestamp(now // NS, UTC).date()
    ref_day = today_utc - timedelta(days=5)
    while ref_day.weekday() != 2:  # Wednesday
        ref_day -= timedelta(days=1)
    prev_day = ref_day - timedelta(days=1)  # Tuesday

    # FX_24_5 Wednesday bar opens Tuesday 17:00 NY (21:00 or 22:00 UTC) and closes Wednesday 17:00 NY.
    # Put an opening-session 1m candle at Tuesday 23:00 UTC (open=2500, low=2490) and
    # a main-session 1m candle at Wednesday 10:00 UTC (high=2600, close=2580).
    tue_bi5 = make_bi5([(23 * 3600, 2500.0, 2510.0, 2490.0, 2515.0, 10.0)])
    wed_bi5 = make_bi5([(10 * 3600, 2520.0, 2580.0, 2515.0, 2600.0, 20.0)])

    tue_path_b = f"/XAUUSD/{prev_day.year:04d}/{prev_day.month - 1:02d}/{prev_day.day:02d}/BID_candles_min_1.bi5"
    tue_path_a = f"/XAUUSD/{prev_day.year:04d}/{prev_day.month - 1:02d}/{prev_day.day:02d}/ASK_candles_min_1.bi5"
    wed_path_b = f"/XAUUSD/{ref_day.year:04d}/{ref_day.month - 1:02d}/{ref_day.day:02d}/BID_candles_min_1.bi5"
    wed_path_a = f"/XAUUSD/{ref_day.year:04d}/{ref_day.month - 1:02d}/{ref_day.day:02d}/ASK_candles_min_1.bi5"

    routes = {
        tue_path_b: (200, "application/octet-stream", tue_bi5),
        tue_path_a: (200, "application/octet-stream", tue_bi5),
        wed_path_b: (200, "application/octet-stream", wed_bi5),
        wed_path_a: (200, "application/octet-stream", wed_bi5),
    }

    async def run():
        with _LocalHTTPServer(lambda p: routes.get(p.split("?", 1)[0], (404, "text/plain", b""))) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                duk = DukascopySource(m)
                duk.dukascopy_url = srv.base_url
                m.registry.add(duk)
                await m.registry.refresh("dukascopy")

                # 1. Truncated synthesis (request 20 days, max_synth_days=1 ending at ref_day+1)
                # MUST return fetched_start == synth_start_ns (NOT None / Jan 1) and include Tuesday 23:00 UTC in Wednesday's FX bar!
                wed_open_ns = int(calendars.local_midnight(calendars.FX_24_5, np.asarray([np.datetime64(ref_day, "D")]))[0])
                req_start = wed_open_ns - 20 * DAY_NS
                req_end = wed_open_ns + DAY_NS
                h = await duk._daily_history("XAUUSD", 1000.0, req_start, req_end, max_synth_days=1)
                assert h.fetched_start is not None
                assert req_start < h.fetched_start < req_end
                assert bars.length(h.columns) == 1
                # First FX_24_5 bar MUST include prior-day 23:00 UTC candle (open=2500, low=2490) AND Wednesday 10:00 UTC (high=2600, close=2580)!
                assert float(h.columns["open"][0]) == pytest.approx(2500.0)
                assert float(h.columns["low"][0]) == pytest.approx(2490.0)
                assert float(h.columns["high"][0]) == pytest.approx(2600.0)
                assert float(h.columns["close"][0]) == pytest.approx(2580.0)

                # 2. board_global: FX_24_5 and XSHG daily dates use calendar trading day (not UTC date 1 day early!)
                # Test XSHG stored daily bar (2026-06-10 Beijing midnight = 2026-06-09T16:00:00Z)
                iid_cn = m.identity.upsert_listings(
                    "CN",
                    [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
                    source="test",
                )[0]
                cn_days = np.asarray(["2026-06-09", "2026-06-10"], dtype="datetime64[D]")
                cn_o, cn_c = calendars.daily_times("XSHG", cn_days)
                m.store.write(
                    SeriesKey(iid_cn, "ohlcv", "last", "regular", "1d"),
                    {
                        "time": cn_o,
                        "close_time": cn_c,
                        "open": np.asarray([1500.0, 1520.0]),
                        "high": np.asarray([1530.0, 1540.0]),
                        "low": np.asarray([1495.0, 1510.0]),
                        "close": np.asarray([1515.0, 1535.0]),
                        "volume": np.asarray([1000.0, 1200.0]),
                    },
                    source="test",
                    fetched=[(int(cn_o[0]), int(cn_c[-1]))],
                )
                detail_cn = await m.board.instrument_detail({"instrumentId": iid_cn})
                assert [d["t"] for d in detail_cn["daily"]] == ["2026-06-09", "2026-06-10"]

                # Test FX_24_5 prev_close selection when now is 2026-06-09T23:00:00Z (already inside FX trading day 2026-06-10!)
                m.identity.upsert_listings("FX", list(PRECIOUS_LISTINGS), source="dukascopy")
                fx_days = np.asarray(["2026-06-09", "2026-06-10"], dtype="datetime64[D]")
                fx_o, fx_c = calendars.daily_times(calendars.FX_24_5, fx_days)
                # Confirm FX_24_5 2026-06-10 bar opens on UTC 2026-06-09T21:00:00Z
                assert datetime.fromtimestamp(int(fx_o[1]) / NS, tz=UTC).strftime("%Y-%m-%d") == "2026-06-09"

                class _FakeDuk:
                    async def _daily_history(self, code, scale, lo, hi):
                        return History({
                            "time": fx_o,
                            "close_time": fx_c,
                            "open": np.asarray([2600.0, 2620.0]),
                            "high": np.asarray([2630.0, 2650.0]),
                            "low": np.asarray([2590.0, 2610.0]),
                            "close": np.asarray([2620.0, 2645.0]),
                            "volume": np.asarray([100.0, 50.0]),
                        })

                paginated = await m.board._fetch_precious_daily_paginated(
                    _FakeDuk(), "XAUUSD", int(fx_o[0]), int(fx_c[-1]), timeout=5.0
                )
                assert [d["t"] for d in paginated] == ["2026-06-09", "2026-06-10"]
                # At 2026-06-09T23:00:00Z (NY 19:00), today in FX_24_5 is 2026-06-10, so prior[-1] is 2026-06-09 (2620.0), NOT 2026-06-10 (2645.0)!
                from modules.market.backend.board_global import _daily_date_text
                now_fx = int(datetime(2026, 6, 9, 23, 0, tzinfo=UTC).timestamp()) * NS
                today_fx = _daily_date_text(calendars.FX_24_5, now_fx)
                assert today_fx == "2026-06-10"
                prior = [r for r in paginated if r["t"] < today_fx]
                assert prior[-1]["c"] == pytest.approx(2620.0)
            finally:
                await m.close()

    asyncio.run(run())


# ── [P1 #8] Panel dataset_of isolates priceBasis & _dedup_display_coverage keeps multi-basis rows ──


def test_r2_p1_8_panel_dataset_of_and_dedup_coverage(tmp_path: Path):
    assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "last"}) == "binance|ohlcv|1h"
    assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "mark"}) == "binance|ohlcv|1h|mark"
    assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "index"}) == "binance|ohlcv|1h|index"

    # Real library_view separation for same venue+timeframe across last & mark
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            iid = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC Perp", "base": "BTC", "quote": "USDT", "settle": "USDT",
                    "marketType": "swap", "contractOrientation": "linear", "assetClass": "crypto",
                    "calendarId": "24_7", "active": True,
                }],
            )[0]
            t0 = int(datetime(2026, 5, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
            bar_cols = {
                "time": np.asarray([t0], dtype=np.int64),
                "close_time": np.asarray([t0 + 3600 * NS], dtype=np.int64),
                "open": np.asarray([90000.0]),
                "high": np.asarray([90500.0]),
                "low": np.asarray([89500.0]),
                "close": np.asarray([90200.0]),
                "volume": np.asarray([100.0]),
            }
            for basis in ("last", "mark", "index"):
                m.store.write(
                    SeriesKey(iid, "ohlcv", basis, "continuous", "1h"),
                    bar_cols,
                    source="binance",
                    fetched=[(t0, t0 + 3600 * NS)],
                )
            view = m.panel.library_view()
            by_id = {d["id"]: d for d in view["datasets"]}
            assert {"binance|ohlcv|1h", "binance|ohlcv|1h|mark", "binance|ohlcv|1h|index"} <= set(by_id)
            assert by_id["binance|ohlcv|1h"]["instruments"] == 1
            assert by_id["binance|ohlcv|1h"]["priceBasis"] == "last"
            assert by_id["binance|ohlcv|1h|mark"]["instruments"] == 1
            assert by_id["binance|ohlcv|1h|mark"]["priceBasis"] == "mark"
            assert by_id["binance|ohlcv|1h|index"]["instruments"] == 1
            assert by_id["binance|ohlcv|1h|index"]["priceBasis"] == "index"
        finally:
            await m.close()

    asyncio.run(run())

    # _dedup_display_coverage preserves swap/future multi-basis row alongside spot row
    cov_rows = [
        {
            "scope": {"venues": ["bitget"], "marketTypes": ["spot"]},
            "kind": "bars",
            "periods": [{"timeframe": "1m", "depth": "P30D"}],
            "historyRole": "bulk",
            "live": "realtime",
            "priceBases": ["last"],
        },
        {
            "scope": {"venues": ["bitget"], "marketTypes": ["swap", "future", "option"]},
            "kind": "bars",
            "periods": [{"timeframe": "1m", "depth": "P30D"}],
            "historyRole": "bulk",
            "live": "realtime",
            "priceBases": ["last", "mark", "index"],
        },
    ]
    deduped = _dedup_display_coverage(cov_rows)
    assert len(deduped) == 2
    assert [r["priceBases"] for r in deduped] == [["last"], ["last", "mark", "index"]]


# ── [P2 #10] Intel strict sec.gov hostname check, SEC secondary SSRF check & max_bytes cap ──


def test_r2_p2_10_intel_sec_host_whitelist_follow_ssrf_and_max_bytes(tmp_path: Path):
    assert _is_sec_gov_url("https://www.sec.gov/Archives/edgar/data/1/a-index.htm") is True
    assert _is_sec_gov_url("https://sec.gov/Archives/edgar/data/1/a.htm") is True
    assert _is_sec_gov_url("https://evil.com/sec.gov/Archives/a-index.htm") is False
    assert _is_sec_gov_url("https://evilsec.gov/Archives/a.htm") is False
    assert _is_sec_gov_url("javascript://sec.gov/alert(1)") is False

    # 1. Malicious SEC index page pointing to external / private host must be rejected before second fetch
    second_fetch_attempted = []

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            now = now_ns()
            m.intel.store.upsert_many([
                {
                    "kind": "filing",
                    "provider": "sec_edgar",
                    "externalId": "sec-ssrf-follow",
                    "title": "8-K Filing",
                    "url": "https://www.sec.gov/Archives/edgar/data/1/0001-index.htm",
                    "eventTimeNs": now,
                },
            ])
            ev = m.intel.store.query(kinds=["filing"], limit=5)[0]

            orig_request = m.egress.request

            async def fake_request(source_id, url, **kwargs):
                if url.endswith("-index.htm"):
                    malicious_html = (
                        b'<table><tr><td>8-K</td><td><a href="https://evil.example/steal.htm">doc</a></td></tr></table>'
                    )
                    return 200, malicious_html, {"Content-Type": "text/html"}
                second_fetch_attempted.append(url)
                return await orig_request(source_id, url, **kwargs)

            m.egress.request = fake_request  # type: ignore[method-assign]
            with pytest.raises(MarketError) as exc_info:
                await m.intel.read_event_body(ev["id"])
            assert exc_info.value.code == "invalid_input"
            assert second_fetch_attempted == []
        finally:
            await m.close()

    asyncio.run(run())

    # 2. Large HTTP response is bounded to max_bytes without OOM
    para = b"<p>Quarterly revenue rose strongly across core operating segments.</p>\n"
    big_payload = b"<html><body>" + (para * 5000) + b"</body></html>"

    async def run_cap():
        with _LocalHTTPServer(lambda _p: (200, "text/html; charset=utf-8", big_payload)) as srv:
            m = Market(None, tmp_path / "m_cap", sources=[])
            try:
                _st, raw, _hdr = await m.egress.request("cnbc", f"{srv.base_url}/big", max_bytes=4096)
                assert len(raw) == 4096

                m.intel.public_body_only = False
                m.intel.max_body_bytes = 2048
                m.intel.store.upsert_many([{
                    "kind": "news",
                    "provider": "cnbc",
                    "externalId": "big-body",
                    "title": "Big Article",
                    "url": f"{srv.base_url}/big",
                    "eventTimeNs": now_ns(),
                }])
                ev = m.intel.store.query(kinds=["news"], limit=5)[0]
                res = await m.intel.read_event_body(ev["id"])
                assert len(res["body"]) <= 2048
                assert "Quarterly revenue rose strongly" in res["body"]
            finally:
                await m.close()

    asyncio.run(run_cap())


# ── [P2 #11] store._merge_ticks trade_id preservation, replace() tick dedupe, backfill repaired + DST margin ──


def test_r2_p2_11_store_ticks_trade_id_replace_and_backfill_repaired_dst(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            t0 = int(datetime(2026, 6, 1, 12, 0, tzinfo=UTC).timestamp()) * NS
            key = SeriesKey("inst-tid", "trades", "last", "continuous", None)

            # Previous batch has NO trade_id; incoming batch HAS two same-ns identical-price/size trades with distinct trade_ids
            m.store.write(
                key,
                {
                    "time": np.asarray([t0 - NS], dtype=np.int64),
                    "price": np.asarray([99.0]),
                    "size": np.asarray([1.0]),
                    "side": np.asarray([1], dtype=np.int8),
                },
                source="binance",
                fetched=[],
            )
            m.store.write(
                key,
                {
                    "time": np.asarray([t0, t0], dtype=np.int64),
                    "price": np.asarray([100.0, 100.0]),
                    "size": np.asarray([2.0, 2.0]),
                    "side": np.asarray([1, 1], dtype=np.int8),
                    "trade_id": np.asarray(["t-1", "t-2"], dtype=object),
                },
                source="binance",
                fetched=[],
            )
            got = m.store.read(key, t0 - 2 * NS, t0 + 2 * NS)
            assert len(got["time"]) == 3
            assert "trade_id" in got
            assert sorted(x for x in got["trade_id"].tolist() if x) == ["t-1", "t-2"]

            # SeriesStore.replace() on tick capability keeps same-ns distinct trades (uses _dedupe_ticks, not bars.sort_unique)
            m.store.replace(
                key,
                {
                    "time": np.asarray([t0, t0], dtype=np.int64),
                    "price": np.asarray([100.0, 100.0]),
                    "size": np.asarray([2.0, 2.0]),
                    "side": np.asarray([1, 1], dtype=np.int8),
                    "trade_id": np.asarray(["r-1", "r-2"], dtype=object),
                },
                [[t0, t0 + NS, "have"]],
                source="okx",
            )
            rep = m.store.read(key, t0 - NS, t0 + 2 * NS)
            assert len(rep["time"]) == 2
            assert sorted(rep["trade_id"].tolist()) == ["r-1", "r-2"]

            # Backfill on a 25-hour DST daily bar preserves pointer['repaired'] without dropping or duplicating it!
            # 2025-11-02 America/New_York fall-back DST day spans 25 hours.
            bar_open = int(datetime(2025, 11, 2, 0, 0, tzinfo=UTC).timestamp()) * NS
            bar_close = bar_open + 25 * 3600 * NS
            bar_key = SeriesKey("inst-dst", "ohlcv", "last", "regular", "1d")
            repaired_entry = {"time": str(bar_open), "open": "100", "high": "99", "low": "98", "close": "100"}
            m.store.write(
                bar_key,
                {
                    "time": np.asarray([bar_open], dtype=np.int64),
                    "close_time": np.asarray([bar_close], dtype=np.int64),
                    "open": np.asarray([100.0]),
                    "high": np.asarray([100.0]),
                    "low": np.asarray([98.0]),
                    "close": np.asarray([100.0]),
                    "volume": np.asarray([10.0]),
                },
                source="test",
                fetched=[(bar_open, bar_close)],
                repaired=[repaired_entry],
            )
            tr_key = SeriesKey("inst-dst", "trades", "last", "regular", None)
            # Single trade at hour 24.5 (beyond DAY_NS=24h from bar_open, inside 25h DST bar!)
            t_late = bar_open + 24 * 3600 * NS + 1800 * NS
            tr_cols = {
                "time": np.asarray([t_late], dtype=np.int64),
                "price": np.asarray([100.0]),
                "size": np.asarray([7.5]),
                "side": np.asarray([1], dtype=np.int8),
            }
            m.store.write(tr_key, tr_cols, source="test", fetched=[(bar_open, bar_close)])
            updated = backfill_bar_volumes_from_trades(
                m.store, "inst-dst", tr_cols, only_key=bar_key, trades_key=tr_key
            )
            assert updated == 1
            after_bar = m.store.read(bar_key, bar_open, bar_close)
            assert after_bar["buyVolume"][0] == pytest.approx(7.5)
            after_ptr = m.store.pointer(bar_key)
            assert after_ptr is not None
            assert after_ptr["repaired"] == [repaired_entry]
        finally:
            await m.close()

    asyncio.run(run())


# ── [P2 #12] MT5 live trades multiset tail dedup & stable per-ms sequence IDs ──


def test_r2_p2_12_mt5_live_trades_multiset_dedup_and_stable_ids(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            mt5 = Mt5Source(m)
            mt5.poll_seconds = 0.0
            fake_exe = tmp_path / "terminal64.exe"
            fake_exe.write_bytes(b"MZ")
            mt5.settings = {"terminalPath": str(fake_exe)}

            # Base server ms strictly ahead of initial cursor
            t_ms = int((now_ns() // NS + 3600) * 1000)
            polls = [
                # Poll 1: TWO identical trades in the SAME millisecond t_ms -> BOTH must be emitted!
                {
                    "time_msc": [t_ms, t_ms],
                    "last": [100.5, 100.5],
                    "volume": [1.0, 1.0],
                    "flags": [TICK_FLAG_BUY, TICK_FLAG_BUY],
                },
                # Poll 2: Returns the previous 2 trades PLUS a 3rd identical trade in the SAME ms t_ms,
                # plus a trade in t_ms + 1 -> must emit ONLY the 3rd trade at t_ms (id=t_ms:2) and the new ms trade (id=(t_ms+1):0)!
                {
                    "time_msc": [t_ms, t_ms, t_ms, t_ms + 1],
                    "last": [100.5, 100.5, 100.5, 100.75],
                    "volume": [1.0, 1.0, 1.0, 2.0],
                    "flags": [TICK_FLAG_BUY, TICK_FLAG_BUY, TICK_FLAG_BUY, TICK_FLAG_BUY],
                },
            ]
            poll_idx = 0

            async def fake_connect():
                return {"account": {"server": "TestSrv"}, "terminal": {"path": str(fake_exe)}}

            async def fake_tz(path, server):
                return "utc"

            async def fake_worker_call(method: str, **kwargs):
                nonlocal poll_idx
                if method == "ticks_from":
                    if poll_idx < len(polls):
                        out = polls[poll_idx]
                        poll_idx += 1
                        return out
                    raise asyncio.CancelledError
                return {}

            mt5._connect = fake_connect  # type: ignore[method-assign]
            mt5._ensure_timezone = fake_tz  # type: ignore[method-assign]
            mt5.worker.call = fake_worker_call  # type: ignore[method-assign]

            iid = m.identity.upsert_listings(
                "mt5:TestSrv",
                [{"code": "EURUSD", "name": "EURUSD", "assetClass": "fx", "currency": "USD", "calendarId": "mt5:TestSrv"}],
                source="mt5",
            )[0]
            target = m.data.target(m.identity.record(iid), "production", "mt5")
            gen = mt5.live("mt5", target, "trades", None, "last")

            sub = await gen.__anext__()
            assert sub["type"] == "subscribed"
            ev1 = await gen.__anext__()
            ev2 = await gen.__anext__()
            await gen.aclose()

            assert [r["id"] for r in ev1["rows"]] == [f"{t_ms}:0", f"{t_ms}:1"]
            assert [r["id"] for r in ev2["rows"]] == [f"{t_ms}:2", f"{t_ms + 1}:0"]
            assert float(ev2["rows"][0]["price"]) == pytest.approx(100.5)
            assert float(ev2["rows"][1]["price"]) == pytest.approx(100.75)
        finally:
            await m.close()

    asyncio.run(run())


# ── [P2 #13] Single-venue crypto without marketType covers spot+swap & NaN != 0 is False ──


def test_r2_p2_13_screener_single_venue_crypto_spot_swap_and_nan_not_eq(tmp_path: Path):
    # 1. NaN != 0 must return False (consistent with >, <, ==), while string != still works
    ctx = _EvalContext(
        instrument_ids=["i1", "i2", "i3"],
        symbols=["A", "B", "C"],
        names=["A", "B", "C"],
        venues=["US", "US", "US"],
        industries=["", "", ""],
        raw_cols={"close": np.asarray([[np.nan], [0.0], [5.0]], dtype=np.float64)},
        adj_cols={"close": np.asarray([[np.nan], [0.0], [5.0]], dtype=np.float64)},
        lengths=np.asarray([1, 1, 1], dtype=np.int32),
        financials={},
        snapshots={"pct": np.asarray([np.nan, 0.0, 2.5], dtype=np.float64)},
        text_cols={"assetClass": np.asarray(["equity", "warrant", "equity"], dtype=object)},
    )
    t_num, _ = analyze_formula("pct != 0")
    assert _eval_formula_ast(t_num, ctx).tolist() == [False, False, True]
    t_str, _ = analyze_formula("assetClass != 'warrant'")
    assert _eval_formula_ast(t_str, ctx).tolist() == [True, False, True]

    # 2. scope = {kind: "market", market: "crypto", venue: "binance"} without marketType fetches BOTH spot & swap
    seen_calls: list[tuple[str | None, str | None]] = []

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            async def fake_snapshot(scope, pool_name, records, live_quotes, *, force=False):
                ven = scope.get("venue")
                mt = scope.get("marketType")
                seen_calls.append((ven, mt))
                if mt == "spot":
                    rec = {
                        "instrumentId": "live-binance-BTC_USDT", "symbol": "BTC/USDT", "name": "BTC/USDT",
                        "venueId": "binance", "identityVersion": 1, "assetClass": "crypto",
                        "marketType": "spot", "calendarId": "24_7",
                    }
                    return [rec], {rec["instrumentId"]: {"price": 90000.0, "changePct": 1.2}}
                rec = {
                    "instrumentId": "live-binance-BTC_USDT_USDT", "symbol": "BTC/USDT:USDT", "name": "BTC Perp",
                    "venueId": "binance", "identityVersion": 1, "assetClass": "crypto",
                    "marketType": "swap", "calendarId": "24_7",
                }
                return [rec], {rec["instrumentId"]: {"price": 90010.0, "changePct": 1.5}}

            m.board.screener_live_snapshot = fake_snapshot  # type: ignore[method-assign]
            res = await m.screener.run(
                {
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "crypto", "venue": "binance"},
                    "formula": "pct > 0",
                    "fill": "none",
                },
                None,
            )
            assert set(seen_calls) == {("binance", "spot"), ("binance", "swap")}
            assert res["total"] == 2
        finally:
            await m.close()

    asyncio.run(run())


# ── [P2 #15] Available / CoverageItem models match Data.coverage() output (priceBasis & priceBases) ──


def test_r2_p2_15_models_data_coverage_output_accepts_price_basis_fields(tmp_path: Path):
    class _MultiBasisSource(Source):
        id = "mbx"
        descriptor = {
            "name": "MultiBasis",
            "sourceIds": ["mbx"],
            "kinds": ["bars"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": ["history"],
        }

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"venues": ["mbx"]}, "bars", [("1h", "P30D", 500)], live="realtime", price_bases=["last", "mark", "index"])],
                concurrency=1,
                rpm=None,
            )

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        src = _MultiBasisSource(m)
        m.registry.add(src)
        await m.registry.refresh("mbx")
        try:
            iid = m.identity.upsert_contracts(
                "mbx",
                [{
                    "venueId": "mbx", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTC/USDT:USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC Perp", "base": "BTC", "quote": "USDT", "settle": "USDT",
                    "marketType": "swap", "contractOrientation": "linear", "assetClass": "crypto",
                    "calendarId": "24_7", "active": True,
                }],
            )[0]
            rec = m.identity.record(iid)
            out = await m.data.coverage({"instrument": rec})
            validated = DataCoverageOutput.model_validate(out)
            ohlcv_items = [it for it in validated.items if it.capability == "ohlcv"]
            assert len(ohlcv_items) >= 1
            assert ohlcv_items[0].priceBasis == "last"
            assert ohlcv_items[0].available.priceBases == ["last", "mark", "index"]
        finally:
            await m.close()

    asyncio.run(run())


def test_live_mt5_prefix_search_returns_broker_listings(tmp_path: Path):
    """Searching 'mt5:', 'mt5:XAU', 'mt5:Gold', 'mt5:MetaQuotes-Demo:', or 'mt5:MetaQuotes-Demo:EUR'
    through Instruments.search returns MT5 broker listings even when 'mt5' is a catalog venue and
    250 non-MT5 decoy symbols share the prefix/name."""
    from types import SimpleNamespace

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            # Register a stub 'mt5' catalog source so Instruments._venues() contains 'mt5' (as in production).
            m.registry.entries["mt5"] = SimpleNamespace(
                descriptor={"id": "mt5", "supports": ["catalog", "ohlcv"]},
                enabled=True,
                state="ready",
            )
            # Insert 250 non-MT5 decoy listings with shorter codes / 'Gold' names to verify market-scoped SQL avoids limit-200 starvation.
            m.identity.upsert_listings(
                "US",
                [
                    {
                        "code": f"XAU{i:03d}",
                        "displaySymbol": f"XAU{i:03d}",
                        "name": f"Gold Decoy Fund {i:03d}",
                        "assetClass": "equity",
                        "calendarId": "XNYS",
                        "currency": "USD",
                        "active": True,
                    }
                    for i in range(250)
                ],
                source="us_decoy",
            )
            m.identity.upsert_listings(
                "mt5:MetaQuotes-Demo",
                [
                    {
                        "code": "XAUUSD",
                        "displaySymbol": "XAUUSD",
                        "name": "Gold vs US Dollar",
                        "assetClass": "precious_metal",
                        "marketType": "cfd",
                        "calendarId": "FX_24_5",
                        "currency": "USD",
                        "active": True,
                    },
                    {
                        "code": "EURUSD",
                        "displaySymbol": "EURUSD",
                        "name": "Euro vs US Dollar",
                        "assetClass": "fx",
                        "marketType": "cfd",
                        "calendarId": "FX_24_5",
                        "currency": "USD",
                        "active": True,
                    },
                ],
                source="mt5",
            )
            all_mt5 = await m.instruments.search({"query": "mt5:"})
            assert {r["instrument"]["symbol"] for r in all_mt5["results"]} == {"XAUUSD", "EURUSD"}

            by_prefix = await m.instruments.search({"query": "mt5:XAU"})
            assert [r["instrument"]["symbol"] for r in by_prefix["results"]] == ["XAUUSD"]

            by_name = await m.instruments.search({"query": "mt5:Gold"})
            assert [r["instrument"]["symbol"] for r in by_name["results"]] == ["XAUUSD"]

            by_broker_browse = await m.instruments.search({"query": "mt5:MetaQuotes-Demo:"})
            assert {r["instrument"]["symbol"] for r in by_broker_browse["results"]} == {"XAUUSD", "EURUSD"}

            by_broker = await m.instruments.search({"query": "mt5:MetaQuotes-Demo:EUR"})
            assert [r["instrument"]["symbol"] for r in by_broker["results"]] == ["EURUSD"]

            disjoint = await m.instruments.search({"query": "mt5:XAU", "markets": ["US"]})
            assert disjoint["results"] == []
        finally:
            m.registry.entries.pop("mt5", None)
            await m.close()

    asyncio.run(run())


def test_live_screener_null_rhs_raises_invalid_input_not_type_error():
    """Missing rhs in conditions or ordered comparison with None returns ContractError('invalid_input'), not TypeError."""
    from talyx_sdk import ContractError

    from modules.market.backend.screener_formula import (
        _eval_formula_ast,
        _EvalContext,
        analyze_formula,
        condition_to_formula,
    )

    with pytest.raises(ContractError) as exc1:
        condition_to_formula({"field": "close", "op": ">"})
    assert exc1.value.code == "invalid_input"

    with pytest.raises(ContractError) as exc2:
        condition_to_formula({"field": "close", "op": "between", "lo": 10})
    assert exc2.value.code == "invalid_input"

    tree, _ = analyze_formula("close > None")
    ctx = _EvalContext(
        instrument_ids=["i1"],
        symbols=["AAPL"],
        names=["Apple"],
        venues=["US"],
        industries=["Tech"],
        raw_cols={"close": np.asarray([[100.0]])},
        adj_cols={"close": np.asarray([[100.0]])},
        lengths=np.asarray([1], dtype=np.int64),
        financials={},
        snapshots={},
        text_cols={},
    )
    with pytest.raises(ContractError) as exc3:
        _eval_formula_ast(tree, ctx)
    assert exc3.value.code == "invalid_input"
