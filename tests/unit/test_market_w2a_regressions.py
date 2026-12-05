"""Wave 2A Market backend regression tests covering all P0, P1, and P2 fixes
using real storage, real computation, and zero mocking of core module operators."""

from __future__ import annotations

import asyncio
import gzip
import io
import lzma
import struct
import threading
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import numpy as np
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend import bars
from modules.market.backend.app import Market
from modules.market.backend.board_common import (
    DEFAULT_GLOBAL_GROUPS,
    annualized_volatility_pct,
    compute_adjusted_metrics,
    parse_eastmoney_boards,
    parse_eastmoney_hk_list,
    parse_eastmoney_stock_clist,
)
from modules.market.backend.board_crypto import is_excluded_crypto_base
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.data import resolve_history_step
from modules.market.backend.exports import _export_filename
from modules.market.backend.intel_parsers import (
    _parse_iso_or_rfc_dt,
    clean_news_text,
    parse_nasdaq_earnings,
    parse_wscn_lives,
)
from modules.market.backend.microstructure_calc import normalize_trade_side
from modules.market.backend.models import CfdExecutionMaterial
from modules.market.backend.screener_formula import _to_bool_mask
from modules.market.backend.sources.base import History, Source, coverage, row
from modules.market.backend.sources.crypto_live import coinbase_minutes, trade_base_size
from modules.market.backend.sources.eastmoney import _safe_dec
from modules.market.backend.sources.gate_files import _candles as gate_candles
from modules.market.backend.sources.gate_files import _rows as gate_rows
from modules.market.backend.sources.mt5 import (
    Mt5Source,
    _off_error,
    infer_server_timezone,
    symbol_to_cfd_material,
)
from modules.market.backend.sources.precious import PRECIOUS_LISTINGS, DukascopySource
from modules.market.backend.sources.tencent import TencentSource
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketSeries


class _LocalServer:
    def __init__(self, routes: dict[str, tuple[int, str, bytes]]) -> None:
        self.routes = routes
        parent = self

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                status, ctype, body = parent.routes.get(path, (404, "text/plain", b"not found"))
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


def _seed_cn_equity(market: Market, code: str, name: str, closes: list[float], *, iid_out: list[str] | None = None) -> str:
    iid = market.identity.upsert_listings(
        "CN",
        [{"code": code, "name": name, "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
        source="test",
    )[0]
    now = now_ns()
    today_0 = (now // DAY_NS) * DAY_NS
    n = len(closes)
    times = np.asarray([today_0 - (n - i) * DAY_NS for i in range(n)], dtype=np.int64)
    c_arr = np.asarray(closes, dtype=np.float64)
    key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
    market.store.write(
        key,
        {
            "time": times,
            "close_time": times + DAY_NS,
            "open": c_arr,
            "high": c_arr * 1.01,
            "low": c_arr * 0.99,
            "close": c_arr,
            "volume": np.full(n, 1_000_000.0, dtype=np.float64),
            "turnover": c_arr * 1_000_000.0,
        },
        source="test",
        fetched=[(int(times[0]), int(times[-1]) + DAY_NS)],
    )
    if iid_out is not None:
        iid_out.append(iid)
    return iid


# ── [P0-1] Partial trade backfill must not overwrite full bar; locks & unclosed guard ──


def test_p0_1_backfill_bar_volumes_requires_full_bar_coverage_and_skips_unclosed(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            iid = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": "BTC/USDT",
                    "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTCUSDT",
                    "name": "BTC/USDT",
                    "base": "BTC",
                    "quote": "USDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "calendarId": "24_7",
                    "active": True,
                }],
            )[0]
            rec = m.identity.record(iid)
            now = now_ns()
            cur_h = now - (now % (3600 * NS))
            b1_open = cur_h - 2 * 3600 * NS
            b2_open = cur_h - 3600 * NS
            b3_open = cur_h  # unclosed forming bar

            bar_key = SeriesKey(iid, "ohlcv", "last", "continuous", "1h")
            m.store.write(
                bar_key,
                {
                    "time": np.asarray([b1_open, b2_open, b3_open], dtype=np.int64),
                    "close_time": np.asarray([b1_open + 3600 * NS, b2_open + 3600 * NS, b3_open + 3600 * NS], dtype=np.int64),
                    "open": np.asarray([100.0, 101.0, 102.0]),
                    "high": np.asarray([101.0, 102.0, 103.0]),
                    "low": np.asarray([99.0, 100.0, 101.0]),
                    "close": np.asarray([100.5, 101.5, 102.5]),
                    "volume": np.asarray([50.0, 10.0, 20.0]),
                },
                source="binance",
                fetched=[(b1_open, b3_open + 3600 * NS)],
            )

            # Bar 1: only 10 minutes fetched (incomplete coverage!) -> must NOT overwrite bar 1 buy/sell.
            m.microstructure.write_trades(
                rec,
                {
                    "time": np.asarray([b1_open + 60 * NS], dtype=np.int64),
                    "price": np.asarray([100.0]),
                    "size": np.asarray([1.5]),
                    "side": np.asarray([1], dtype=np.int8),
                },
                source="binance",
                fetched=[(b1_open, b1_open + 600 * NS)],
            )
            # Bar 2: written in TWO separate halves covering the full [b2_open, b2_open + 3600s) bar.
            m.microstructure.write_trades(
                rec,
                {
                    "time": np.asarray([b2_open + 100 * NS, b2_open + 200 * NS], dtype=np.int64),
                    "price": np.asarray([101.0, 101.1]),
                    "size": np.asarray([3.0, 2.0]),
                    "side": np.asarray([1, -1], dtype=np.int8),
                },
                source="binance",
                fetched=[(b2_open, b2_open + 1800 * NS)],
            )
            m.microstructure.write_trades(
                rec,
                {
                    "time": np.asarray([b2_open + 2000 * NS, b2_open + 2500 * NS], dtype=np.int64),
                    "price": np.asarray([101.2, 101.3]),
                    "size": np.asarray([4.0, 1.0]),
                    "side": np.asarray([1, -1], dtype=np.int8),
                },
                source="binance",
                fetched=[(b2_open + 1800 * NS, b2_open + 3600 * NS)],
            )
            # Bar 3: unclosed bar with trades -> must be skipped.
            m.microstructure.write_trades(
                rec,
                {
                    "time": np.asarray([b3_open + 10 * NS], dtype=np.int64),
                    "price": np.asarray([102.0]),
                    "size": np.asarray([5.0]),
                    "side": np.asarray([1], dtype=np.int8),
                },
                source="binance",
                fetched=[(b3_open, b3_open + 3600 * NS)],
            )

            all_trades = m.store.read(m.microstructure.trades_key(rec), b1_open, b3_open + 3600 * NS)
            updated = await m.microstructure.sync_bar_volumes_from_trades(iid, all_trades)
            assert updated == 1
            out = m.store.read(bar_key, b1_open, b3_open + 3600 * NS)
            # Bar 1 untouched (NaN)
            assert np.isnan(out["buyVolume"][0]) and np.isnan(out["sellVolume"][0])
            # Bar 2 recomputed from ALL persisted trades across both halves (3+4=7 buy, 2+1=3 sell)
            assert out["buyVolume"][1] == pytest.approx(7.0)
            assert out["sellVolume"][1] == pytest.approx(3.0)
            # Bar 3 unclosed -> untouched (NaN)
            assert np.isnan(out["buyVolume"][2]) and np.isnan(out["sellVolume"][2])
        finally:
            await m.close()

    asyncio.run(run())


# ── [P0-2] SeriesStore trades deduplication & authoritative span replacement ──


def test_p0_2_store_merge_ticks_dedup_and_authoritative_span_replace(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            t0 = int(datetime(2026, 6, 1, 12, 0, tzinfo=UTC).timestamp()) * NS
            key = SeriesKey("inst-dedup", "trades", "last", "continuous", None)

            # Write overlapping identical trades twice + two distinct trades at the SAME nanosecond
            batch_1 = {
                "time": np.asarray([t0, t0, t0 + NS], dtype=np.int64),
                "price": np.asarray([100.0, 100.5, 101.0]),
                "size": np.asarray([2.0, 1.0, 3.0]),
                "side": np.asarray([1, -1, 1], dtype=np.int8),
            }
            m.store.write(key, batch_1, source="binance", fetched=[])
            m.store.write(key, batch_1, source="binance", fetched=[])

            got = m.store.read(key, t0 - NS, t0 + 10 * NS)
            assert len(got["time"]) == 3
            assert float(np.sum(got["size"])) == pytest.approx(6.0)

            # Authoritative fetched span [t0, t0 + 2*NS) replaces stale rows in that interval
            # while leaving rows outside the span intact.
            outside_t = t0 + 5 * NS
            m.store.write(
                key,
                {
                    "time": np.asarray([outside_t], dtype=np.int64),
                    "price": np.asarray([105.0]),
                    "size": np.asarray([4.0]),
                    "side": np.asarray([-1], dtype=np.int8),
                },
                source="binance",
                fetched=[],
            )
            m.store.write(
                key,
                {
                    "time": np.asarray([t0 + 500_000_000], dtype=np.int64),
                    "price": np.asarray([100.25]),
                    "size": np.asarray([9.0]),
                    "side": np.asarray([1], dtype=np.int8),
                },
                source="binance",
                fetched=[(t0, t0 + 2 * NS)],
            )
            after = m.store.read(key, t0 - NS, t0 + 10 * NS)
            assert after["time"].tolist() == [t0 + 500_000_000, outside_t]
            assert after["size"].tolist() == pytest.approx([9.0, 4.0])
        finally:
            await m.close()

    asyncio.run(run())


# ── [P0-3] CN limit pools case-matching, margin idx=0, atomic load_cn_pool, '-' guard ──


def test_p0_3_cn_limit_pools_case_matching_margin_idx0_and_atomic_load_cn_pool(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            id0 = _seed_cn_equity(m, "000001.SZ", "平安银行", [10.0, 11.0])
            id1 = _seed_cn_equity(m, "600519.SH", "贵州茅台", [1500.0, 1650.0])
            assert any(ch.islower() for ch in id0)

            # Eastmoney limit pool with '-' fields AND empty hybk must not crash and must attach instrumentId
            payload = {
                "data": {
                    "pool": [
                        {
                            "c": "000001", "m": 0, "n": "平安银行", "p": 11000,
                            "zdp": "10.0", "amount": "2000000000", "ltsz": "-", "tshare": "-",
                            "hs": "-", "lbc": "-", "fbt": "-", "lbt": 145500, "fund": "-", "zbc": "-",
                            "hybk": "",
                        },
                        {
                            "c": "600519", "m": 1, "n": "贵州茅台", "p": 1650000,
                            "zdp": 10.0, "amount": 5e9, "lbc": 2, "hybk": "酿酒",
                        },
                    ]
                }
            }
            assembled = m.board.load_cn_pool("limit_up", payload)
            assert len(assembled) == 2
            assert assembled[0]["instrumentId"] == id0
            assert assembled[0]["boards"] == 1
            assert assembled[0]["breaks"] == 0
            assert assembled[0]["floatCap"] is None
            assert assembled[1]["instrumentId"] == id1

            # Preset CN limit-up screen must match lowercase instrumentId (not return 0 rows)
            res = await m.screener.run({"presetId": "preset:cn_limit_up", "mode": "formula", "fill": "none"}, None)
            cols = [c["name"] for c in res["columns"]]
            iid_col = cols.index("instrumentId")
            matched_ids = {r[iid_col] for r in res["rows"]}
            assert {id0, id1} <= matched_ids

            # Margin overlay on index 0 must not be skipped by `0 or None`
            m.screener.set_margin_snapshot([
                {"code": "000001.SZ", "name": "平安银行", "financingBalance": 5e9, "financingNetBuy": 1.25e8},
            ])
            res_m = await m.screener.run(
                {
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "CN"},
                    "formula": "financing_net_buy > 100000000",
                    "fill": "none",
                },
                None,
            )
            m_cols = [c["name"] for c in res_m["columns"]]
            assert any(r[m_cols.index("instrumentId")] == id0 for r in res_m["rows"])
        finally:
            await m.close()

    asyncio.run(run())


# ── [P0-4] Coinbase CCXT taker side must NOT be double-inverted ──


def test_p0_4_coinbase_ccxt_not_double_inverted_vs_raw_maker():
    assert normalize_trade_side("coinbase", "buy", normalized_taker=True)[0] == 1
    assert normalize_trade_side("coinbase", "sell", normalized_taker=True)[0] == -1
    assert normalize_trade_side("coinbase", "buy", normalized_taker=False)[0] == -1
    assert normalize_trade_side("coinbase", "sell", normalized_taker=False)[0] == 1

    t_ms = int(datetime(2026, 6, 1, 10, 0, 5, tzinfo=UTC).timestamp() * 1000)

    class _FakeCbClient:
        def __init__(self):
            self._step = 0

        async def watch_trades(self, symbol: str):
            self._step += 1
            if self._step == 1:
                return [
                    {"id": "1", "timestamp": t_ms, "price": 90000.0, "amount": 2.5, "side": "buy"},
                    {"id": "2", "timestamp": t_ms + 1000, "price": 90010.0, "amount": 1.0, "side": "sell"},
                ]
            raise asyncio.CancelledError

    async def run():
        gen = coinbase_minutes(_FakeCbClient(), "BTC/USD")
        msg = await gen.__anext__()
        if msg.get("type") == "subscribed":
            msg = await gen.__anext__()
        await gen.aclose()
        assert msg["row"]["buyVolume"] == pytest.approx(2.5)
        assert msg["row"]["sellVolume"] == pytest.approx(1.0)

    asyncio.run(run())


# ── [P0-5] Stock footprint sub-bar read honors adjustmentAnchor='earliest' ──


def test_p0_5_stock_footprint_read_sub_bars_earliest_anchor(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            iid = m.identity.upsert_listings(
                "US",
                [{"code": "SPLT", "name": "Split Corp", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="test",
            )[0]
            rec = m.identity.record(iid)
            d1 = int(datetime(2026, 3, 2, 14, 30, tzinfo=UTC).timestamp()) * NS
            d2 = int(datetime(2026, 3, 3, 14, 30, tzinfo=UTC).timestamp()) * NS
            ex_day = int(datetime(2026, 3, 3, 0, 0, tzinfo=UTC).timestamp()) * NS

            m.actions.write(
                iid,
                [{"exDate": ex_day, "kind": "split", "ratio": 2.0}],
                start=d1 - DAY_NS,
                end=d2 + DAY_NS,
                source="test",
                revision=1,
            )
            k1m = SeriesKey(iid, "ohlcv", "last", "regular", "1m")
            m.store.write(
                k1m,
                {
                    "time": np.asarray([d1, d2], dtype=np.int64),
                    "close_time": np.asarray([d1 + 60 * NS, d2 + 60 * NS], dtype=np.int64),
                    "open": np.asarray([200.0, 100.0]),
                    "high": np.asarray([202.0, 101.0]),
                    "low": np.asarray([198.0, 99.0]),
                    "close": np.asarray([200.0, 100.0]),
                    "volume": np.asarray([1000.0, 2000.0]),
                },
                source="test",
                fetched=[(d1, d2 + 60 * NS)],
            )

            s_earliest = MarketSeries(
                instrumentId=iid, capability="ohlcv", priceBasis="last", sessionScope="regular",
                timeframe="1m", adjustment="split", adjustmentAnchor="earliest",
            )
            s_latest = MarketSeries(
                instrumentId=iid, capability="ohlcv", priceBasis="last", sessionScope="regular",
                timeframe="1m", adjustment="split", adjustmentAnchor="latest",
            )
            p_earliest = m.data.plan(rec, s_earliest, d1)
            p_latest = m.data.plan(rec, s_latest, d1)
            out_e = m.microstructure._read_sub_bars_local(p_earliest, d1, d2 + 60 * NS)
            out_l = m.microstructure._read_sub_bars_local(p_latest, d1, d2 + 60 * NS)
            # Earliest anchor keeps bar 0 at 200.0 and scales bar 1 (post-split) to 200.0
            assert out_e["close"].tolist() == pytest.approx([200.0, 200.0])
            # Latest anchor scales bar 0 (pre-split) to 100.0 and keeps bar 1 at 100.0
            assert out_l["close"].tolist() == pytest.approx([100.0, 100.0])
        finally:
            await m.close()

    asyncio.run(run())


# ── [P0-6] Tencent live trades output format matches all consumers ──


def test_p0_6_tencent_live_trades_unified_format(tmp_path: Path):
    # Tencent snapshot line: fields[30] is timestamp YYYYMMDDHHMMSS
    fields = ["0"] * 45
    fields[1] = "贵州茅台"
    fields[2] = "600519"
    fields[3] = "1500.00"
    fields[4] = "1490.00"
    fields[30] = "20261204101500"
    snap_body = f'v_sh600519="{"~".join(fields)}";\n'.encode("gbk")
    detail_body = b'v_detail_data_sh600519=[0,"101/09:30:05/1500.00/0.00/12/1800000/B|102/09:30:08/1499.50/-0.50/8/1199600/S"];'

    class _PatchedTencent(TencentSource):
        def __init__(self, market, base_url: str):
            super().__init__(market)
            self._base = base_url

    async def run():
        with _LocalServer({"/q": (200, "text/plain", snap_body), "/detail": (200, "text/plain", detail_body)}) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                src = _PatchedTencent(m, srv.base_url)
                src.quotes_url = f"{srv.base_url}/q?"
                src.ticks_url = f"{srv.base_url}/detail"
                iid = m.identity.upsert_listings(
                    "CN",
                    [{"code": "600519.SH", "name": "贵州茅台", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
                    source="test",
                )[0]
                target = m.data.target(m.identity.record(iid), "production", "tencent")
                gen = src.live("tencent", target, "trades", None, "last")
                evt = await asyncio.wait_for(gen.__anext__(), timeout=3.0)
                if evt.get("type") == "subscribed":
                    evt = await asyncio.wait_for(gen.__anext__(), timeout=3.0)
                await gen.aclose()
                assert evt["type"] == "trades"
                rows = evt["rows"]
                assert len(rows) == 2
                assert rows[0]["id"] == "101"
                assert float(rows[0]["price"]) == pytest.approx(1500.0)
                assert float(rows[0]["amount"]) == pytest.approx(1200.0)  # 12 lots * 100 shares
                assert rows[0]["side"] == "buy"
                assert rows[1]["side"] == "sell"
            finally:
                await m.close()

    asyncio.run(run())


# ── [P0-7] resolve_history_step & Data.fill handle fetched_start >= end_cursor ──


def test_p0_7_resolve_history_step_and_data_fill_unfetched_guard(tmp_path: Path):
    t0 = 1_700_000_000 * NS
    t1 = t0 + 3600 * NS
    act, cs, ce, nxt = resolve_history_step(History({}, fetched_start=t1), t0, t1)
    assert (act, cs, ce, nxt) == ("stop_unfetched", t1, t1, None)

    class _BudgetStopSource(Source):
        id = "budget_stop"
        descriptor = {
            "name": "BudgetStop",
            "sourceIds": ["budget_stop"],
            "kinds": ["trades"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": ["history"],
        }

        async def describe(self, source_id: str) -> dict:
            return coverage([row({"venues": ["budget_stop"]}, "trades", [("1m", "P30D", 1000)])], concurrency=1, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
            # Simulates a source hitting its pagination budget without fetching any part of [start, end)
            return History({}, fetched_start=end)

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        src = _BudgetStopSource(m)
        m.registry.add(src)
        await m.registry.refresh("budget_stop")
        try:
            iid = m.identity.upsert_contracts(
                "budget_stop",
                [{
                    "venueId": "budget_stop", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC/USDT", "base": "BTC", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            rec = m.identity.record(iid)
            ser = MarketSeries(instrumentId=iid, capability="trades", priceBasis="last", sessionScope="continuous", timeframe=None)
            plan = m.data.plan(rec, ser, t0)
            await m.data.fill(plan, t0, t1)
            ptr = m.store.pointer(plan.key)
            # Must NOT permanently mark [t0, t1) as "have"!
            have_spans = [s for s in (ptr.get("spans") or []) if s[2] == "have"] if ptr else []
            assert have_spans == []
        finally:
            await m.close()

    asyncio.run(run())


# ── [P0-8] Intel read_event_body enforces SSRF public_only check ──


def test_p0_8_intel_read_event_body_ssrf_blocked(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            now = now_ns()
            urls = [
                ("ssrf-1", "Alpha loopback news item", "http://127.0.0.1:8080/internal"),
                ("ssrf-2", "Bravo localhost secret feed", "http://localhost:9000/secret"),
                ("ssrf-3", "Charlie cloud metadata probe", "http://169.254.169.254/latest/meta-data/"),
                ("ssrf-4", "Delta local filesystem path", "file:///etc/passwd"),
            ]
            m.intel.store.upsert_many([
                {
                    "kind": "news", "provider": "cnbc", "externalId": eid,
                    "title": title, "url": u, "eventTimeNs": now,
                }
                for eid, title, u in urls
            ])
            rows = m.intel.store.query(kinds=["news"], limit=10)
            assert len(rows) == 4
            for r in rows:
                with pytest.raises(MarketError) as exc_info:
                    await m.intel.read_event_body(r["id"])
                assert exc_info.value.code == "invalid_input"
        finally:
            await m.close()

    asyncio.run(run())


# ── [P0-11] XAUUSD English names, Chinese alias search, current-year 404 daily synthesis ──


def test_p0_11_precious_english_names_zh_search_and_current_year_daily_fallback(tmp_path: Path):
    names_by_code = {item["code"]: item["name"] for item in PRECIOUS_LISTINGS}
    assert names_by_code["XAUUSD"] == "Gold Spot (XAU/USD)"
    assert names_by_code["XAGUSD"] == "Silver Spot (XAG/USD)"

    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            m.identity.upsert_listings("FX", list(PRECIOUS_LISTINGS), source="dukascopy")
            gold_hits = m.identity.search("黄金", limit=10)
            silver_hits = m.identity.search("白银", limit=10)
            assert any(h["instrument"]["symbol"] == "XAUUSD" for h in gold_hits)
            assert any(h["instrument"]["symbol"] == "XAGUSD" for h in silver_hits)

            # Simulate Dukascopy returning 404 for current-year BID_candles_day_1.bi5 over real HTTP
            # while 1m day .bi5 files return valid LZMA candles -> _daily_history synthesizes daily bars!
            duk = DukascopySource(m)
            now = now_ns()
            today = datetime.fromtimestamp(now // NS, UTC).date()
            target_day = today
            while target_day.weekday() >= 5:
                target_day -= timedelta(days=1)
            day_open_ns = int(datetime(target_day.year, target_day.month, target_day.day, tzinfo=UTC).timestamp()) * NS

            # Pack two real Dukascopy 24-byte >5If 1m candles (offset, open, close, low, high, volume)
            raw_bid = (
                struct.pack(">5If", 60, 2700000, 2705000, 2695000, 2710000, 10.0)
                + struct.pack(">5If", 120, 2705000, 2715000, 2702000, 2720000, 15.0)
            )
            bi5_1m = lzma.compress(raw_bid)
            m0 = target_day.month - 1  # Dukascopy uses 0-indexed month (00..11)
            p_bid_1m = f"/XAUUSD/{target_day.year:04d}/{m0:02d}/{target_day.day:02d}/BID_candles_min_1.bi5"
            p_ask_1m = f"/XAUUSD/{target_day.year:04d}/{m0:02d}/{target_day.day:02d}/ASK_candles_min_1.bi5"
            routes = {
                p_bid_1m: (200, "application/octet-stream", bi5_1m),
                p_ask_1m: (200, "application/octet-stream", bi5_1m),
            }
            with _LocalServer(routes) as srv:
                duk.dukascopy_url = srv.base_url
                start_ns = day_open_ns - 2 * DAY_NS
                end_ns = day_open_ns + DAY_NS
                h = await duk._daily_history("XAUUSD", 1000.0, start_ns, end_ns)
            assert bars.length(h.columns) >= 1
            assert float(h.columns["open"][-1]) == pytest.approx(2700.0)
            assert float(h.columns["high"][-1]) == pytest.approx(2720.0)
            assert float(h.columns["low"][-1]) == pytest.approx(2695.0)
            assert float(h.columns["close"][-1]) == pytest.approx(2715.0)
            # Timestamps must be in target_day's year (never 1987!)
            dt_out = datetime.fromtimestamp(int(h.columns["time"][-1]) / NS, tz=UTC)
            assert dt_out.year == target_day.year
        finally:
            await m.close()

    asyncio.run(run())


# ── [P0-NEW] MT5 probe catalog auto-load, localized error, portable terminal, TZ, JPY tickValueCurrency ──


def test_p0_new_mt5_probe_catalog_error_i18n_portable_tz_and_tick_value_ccy(tmp_path: Path):
    # 1. Localized error message for mt5_not_running (no raw error code)
    prev_files = dict(sdk_i18n._files)
    prev_platform = dict(sdk_i18n._platform_files)
    prev_lang = sdk_i18n.language()
    try:
        sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")
        err_en = _off_error("mt5_not_running")
        assert "mt5_not_running" not in str(err_en)
        assert "MetaTrader 5" in str(err_en)
        sdk_i18n.set_language("zh-CN")
        err_zh = _off_error("mt5_not_running")
        assert "mt5_not_running" not in str(err_zh)
        assert "数据源" in str(err_zh)
    finally:
        sdk_i18n.configure(prev_files, prev_lang, prev_platform)

    # 2. swapRollover3Days == 0 preserved + tickValueCurrency populated & Pydantic-valid
    mat = symbol_to_cfd_material(
        {
            "name": "USDJPY",
            "contractSize": 100000.0,
            "volumeMin": 0.01,
            "volumeStep": 0.01,
            "volumeMax": 100.0,
            "tickSize": 0.001,
            "tickValue": 100.0,
            "digits": 3,
            "spread": 12,
            "spreadFloat": True,
            "swapLong": -2.5,
            "swapShort": 1.1,
            "swapMode": 1,
            "swapRollover3Days": 0,
            "currencyBase": "USD",
            "currencyProfit": "JPY",
            "currencyMargin": "USD",
            "calcMode": 0,
            "marginInitial": 0.0,
        },
        "2026-12-04T00:00:00Z",
        account_currency="JPY",
    )
    assert mat["swapRollover3Days"] == 0
    assert mat["tickValueCurrency"] == "JPY"
    validated = CfdExecutionMaterial.model_validate(mat)
    assert validated.tickValueCurrency == "JPY"
    assert validated.swapRollover3Days == 0

    # 3. infer_server_timezone filters out an in-progress Friday and infers ny17 across 365d H1
    # Synthesize 12 full weeks of NY17 (UTC+2 winter / UTC+3 summer) H1 server timestamps,
    # PLUS an in-progress current Friday with only 10 hours of bars.
    from zoneinfo import ZoneInfo
    ny_tz = ZoneInfo("America/New_York")
    h1_ts: list[int] = []
    # 12 Mondays starting 2026-02-02 (spans March US/EU DST transition weeks so ny17 uniquely wins!)
    base_mon = date(2026, 2, 2)
    for w in range(12):
        mon = base_mon + timedelta(days=7 * w)
        # In NY17 convention, Monday 00:00 server == Sunday 17:00 NY
        # Friday 23:00 server == Friday 16:00 NY (24 bars per day Mon-Fri = 120 bars/week)
        sun_ny = datetime(mon.year, mon.month, mon.day, 17, 0, tzinfo=ny_tz) - timedelta(days=1)
        for h in range(120):
            utc_dt = (sun_ny + timedelta(hours=h)).astimezone(UTC)
            # Server time in NY17 is UTC + (7h + ny_offset)
            ny_off = int((utc_dt.astimezone(ny_tz).utcoffset() or timedelta()).total_seconds() // 3600)
            srv_off = ny_off + 7  # +2 winter, +3 summer
            h1_ts.append(int(utc_dt.timestamp()) + srv_off * 3600)
    # Add an incomplete Friday (only 10 bars: 00:00..09:00 server time) — must be ignored!
    inc_fri = base_mon + timedelta(days=7 * 12 + 4)
    for h in range(10):
        h1_ts.append(int(datetime(inc_fri.year, inc_fri.month, inc_fri.day, h, 0, tzinfo=UTC).timestamp()))
    h1_rows = [(ts, 1.0, 1.0, 1.0, 1.0, 10) for ts in h1_ts]
    tz_info = infer_server_timezone(h1_rows)
    assert tz_info["inferred"] is True
    assert tz_info["rule"] == "ny17"

    # 4. Portable terminalPath included in cached_status().terminals & probe() auto-loads listings
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        mt5 = Mt5Source(m)
        m.registry.add(mt5)
        await m.registry.refresh("mt5")
        try:
            portable_exe = tmp_path / "PortableMT5" / "terminal64.exe"
            portable_exe.parent.mkdir(parents=True, exist_ok=True)
            portable_exe.write_bytes(b"MZ")
            mt5.settings = {"terminalPath": str(portable_exe)}
            st = mt5.cached_status()
            assert st["selectedPath"] == str(portable_exe)
            assert st["path"] == str(portable_exe)
            assert any(t_item["path"] == str(portable_exe) for t_item in st["terminals"])

            # Seed stale failed catalog_state for mt5:* before connecting
            m.identity.catalog_state("mt5:*", "listings", "failed", {"code": "local_program_off", "message": "mt5_not_running"})

            async def fake_worker_call(method: str, **params):
                term_d = {"name": "MetaTrader 5", "path": str(portable_exe), "maxbars": 100000, "connected": True}
                acct_d = {"server": "MetaQuotes-Demo", "login": 12345, "currency": "JPY", "leverage": 100, "trade_mode": 0}
                if method == "connect":
                    return {"terminal": term_d, "account": acct_d}
                if method == "symbols":
                    return {
                        "terminal": term_d,
                        "account": acct_d,
                        "symbols": [
                            {"name": "EURUSD", "description": "Euro vs US Dollar", "path": "Forex\\EURUSD", "digits": 5, "currencyBase": "EUR", "currencyProfit": "USD", "visible": True},
                            {"name": "XAUUSD", "description": "Gold vs US Dollar", "path": "Metals\\XAUUSD", "digits": 2, "currencyBase": "XAU", "currencyProfit": "USD", "visible": True},
                        ],
                    }
                if method == "rates_range":
                    return {"rows": h1_rows}
                return {}

            mt5.worker.call = fake_worker_call  # type: ignore[method-assign]
            info = await mt5.probe("mt5")
            assert info["account"]["server"] == "MetaQuotes-Demo"
            hits = m.identity.search("EURUSD", limit=10)
            assert any(h["instrument"].get("venueId") == "mt5:MetaQuotes-Demo" for h in hits)
            # Stale ("mt5:*", "listings") failure must be cleared
            assert not any(c["venue"] == "mt5:*" and c["family"] == "listings" for c in m.identity.catalogs())
            # Entry coverage updated with server market
            cov = m.registry.entries["mt5"].coverage or {}
            markets_in_cov = [mk for r in cov.get("rows", []) for mk in (r.get("scope", {}).get("markets") or [])]
            assert "mt5:MetaQuotes-Demo" in markets_in_cov
        finally:
            await m.close()

    asyncio.run(run())


# ── [P1/P2] Screener NaN bool, crypto collision, Bitget R-stocks, ST/689, POC adj, board metrics ──


def test_p1_screener_nan_bool_crypto_isolation_tokenized_st_poc_and_board_metrics(tmp_path: Path):
    # 1. NaN booleanization must strictly evaluate to False
    arr = np.asarray([np.nan, 0.0, 1.0, -2.5, np.inf], dtype=np.float64)
    assert _to_bool_mask(arr).tolist() == [False, False, True, True, False]

    # 2. Bitget R-prefixed tokenized stocks excluded, genuine R-crypto preserved
    for tok in ("RANT", "RSNDK", "RNVDA", "RTSLA", "RAAPL"):
        assert is_excluded_crypto_base(tok), f"{tok} must be excluded"
    for coin in ("RUNE", "RNDR", "RENDER", "RAY", "RSR", "RPL", "ROSE"):
        assert not is_excluded_crypto_base(coin), f"{coin} must be preserved"

    # 3. Rates group includes ^IRX alongside ^FVX/^TNX/^TYX
    rates_syms = {it["symbol"] for g in DEFAULT_GLOBAL_GROUPS if g["name"] == "Rates" for it in g["items"]}
    assert {"^IRX", "^FVX", "^TNX", "^TYX"} <= rates_syms

    # 4. Missing turnover stays None (not 0.0) in Eastmoney parsers, and _safe_dec('-') doesn't crash
    assert _safe_dec("-") is None
    assert _safe_dec("--") is None
    assert _safe_dec("12.34") is not None
    b_rows = parse_eastmoney_boards({"data": {"diff": [{"f12": "BK01", "f14": "Test", "f3": 1.2, "f6": "-", "f104": "-", "f105": "-"}]}})
    assert b_rows[0]["turnover"] is None
    assert b_rows[0]["up"] == 0
    s_rows = parse_eastmoney_stock_clist({"data": {"diff": [{"f12": "600519", "f13": 1, "f14": "贵州茅台", "f2": 1500, "f3": 1.0, "f6": "-"}]}})
    assert s_rows[0]["turnover"] is None
    hk_res = parse_eastmoney_hk_list({"data": {"diff": [{"f12": "00700", "f14": "腾讯", "f2": 400, "f3": 1.0, "f6": "-"}]}})
    assert hk_res["rows"][0]["turnover"] is None

    # 5. Unified adjusted metrics: 2:1 split produces 0% return (not -50%) + 365 vs 252 volatility
    raw_c = [200.0, 200.0, 200.0, 200.0, 200.0, 100.0]
    adj_c = [100.0, 100.0, 100.0, 100.0, 100.0, 100.0]
    met_eq = compute_adjusted_metrics(raw_c, adj_closes=adj_c, is_crypto=False)
    assert met_eq["last"] == 100.0
    assert met_eq["pct"] == 0.0
    assert met_eq["p5"] == 0.0
    v_series = [100.0, 102.0, 99.0, 103.0, 101.0, 105.0]
    v_eq = annualized_volatility_pct(v_series, is_crypto=False)
    v_cr = annualized_volatility_pct(v_series, is_crypto=True)
    assert v_eq is not None and v_cr is not None and v_cr > v_eq

    # 6. Screener: ST regex ('EASTMONEY' != ST), crypto cross-exchange no bare collision, tokenized_equity excluded
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            id_east = _seed_cn_equity(m, "300059.SZ", "EASTMONEY", [20.0, 21.0])
            id_st = _seed_cn_equity(m, "600001.SH", "*ST示例", [5.0, 5.25])
            res_st = await m.screener.run(
                {"mode": "formula", "scope": {"kind": "market", "market": "CN"}, "formula": "st == 1", "fill": "none"},
                None,
            )
            c_idx = [c["name"] for c in res_st["columns"]].index("instrumentId")
            st_ids = {r[c_idx] for r in res_st["rows"]}
            assert id_st in st_ids
            assert id_east not in st_ids

            # Crypto cross-exchange quote isolation + tokenized_equity exclusion
            id_bn = m.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTCUSDT", "name": "BTC/USDT", "base": "BTC", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            id_okx = m.identity.upsert_contracts(
                "okx",
                [{
                    "venueId": "okx", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTC-USDT", "name": "BTC/USDT", "base": "BTC", "quote": "USDT",
                    "marketType": "spot", "assetClass": "crypto", "calendarId": "24_7", "active": True,
                }],
            )[0]
            id_tok = m.identity.upsert_contracts(
                "bitget",
                [{
                    "venueId": "bitget", "symbol": "RANT/USDT", "displaySymbol": "RANT/USDT",
                    "venueSymbol": "RANTUSDT", "name": "RANT", "base": "RANT", "quote": "USDT",
                    "marketType": "spot", "assetClass": "tokenized_equity", "calendarId": "24_7", "active": True,
                }],
            )[0]
            recs = [m.identity.record(id_bn), m.identity.record(id_okx), m.identity.record(id_tok)]
            # Only binance:BTC/USDT has a quote; okx:BTC/USDT must NOT inherit binance's price!
            live_q = {"binance:BTC/USDT": {"price": 99_999.0, "turnover": 1e9}}
            pair_recs = recs[:2]
            empty_cols = {c: np.empty((2, 0), dtype=np.float64) for c in ("open", "high", "low", "close", "volume", "turnover")}
            snap, _ = m.screener._build_snapshots(
                pair_recs,
                [r["symbol"] for r in pair_recs],
                [r["name"] for r in pair_recs],
                [r["venueId"] for r in pair_recs],
                ["", ""],
                empty_cols,
                np.zeros(2, dtype=np.int64),
                None,
                live_q,
            )
            assert snap["last"][0] == pytest.approx(99_999.0)
            assert np.isnan(snap["last"][1])
            # Crypto market scope excludes tokenized_equity
            scope_recs = await m.screener._resolve_scope({"kind": "market", "market": "crypto"}, None)
            assert id_tok not in {r["instrumentId"] for r in scope_recs}
        finally:
            await m.close()

    asyncio.run(run())


# ── [P1/P2] Intel SEC whitelist/first-known, HTML clean, microsecond timestamps, source parsers ──


def test_p1_intel_parsers_and_source_fixes():
    # 1. HTML stripping & entity unescaping
    assert clean_news_text("<p>Fed &amp; ECB cut &#x2f; hold</p>") == "Fed & ECB cut / hold"
    assert clean_news_text("&lt;p&gt;Headline&lt;/p&gt;") == "Headline"

    # 2. Microsecond timestamps & bad timestamp -> None
    us_ts = 1_735_689_600_000_000  # 2025-01-01T00:00:00Z in microseconds
    items = parse_wscn_lives({"data": {"items": [
        {"id": "1", "title": "<p>Test micro</p>", "content_text": "Body", "display_time": us_ts, "score": 2},
    ]}})
    assert len(items) == 1
    assert items[0]["title"] == "Test micro"
    assert items[0]["eventTimeNs"] == us_ts * 1_000
    assert _parse_iso_or_rfc_dt("definitely-not-a-timestamp") is None

    # 3. Nasdaq earnings "$N/A" / "$--" -> None
    earn = parse_nasdaq_earnings({
        "data": {
            "rows": [{
                "symbol": "NVDA", "name": "NVIDIA", "fiscalQuarterEnding": "Jan/2026",
                "eps": "$N/A", "epsForecast": "$0.85", "lastYearEPS": "$--", "time": "time-after-hours",
            }]
        }
    }, report_date="2026-02-26")
    assert len(earn) == 1
    assert earn[0]["actual"] is None
    assert earn[0]["forecast"] == "$0.85"
    assert earn[0]["previous"] is None

    # 4. Gate spot klines: turnover stored as quote turnover, volume = turnover / close
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(b"1735689600,1000000.0,100.0,105.0,95.0,100.0\n")
    g_cols = gate_candles(gate_rows(buf.getvalue()), 60 * NS, 1.0, is_spot=True)
    assert g_cols["turnover"][0] == pytest.approx(1_000_000.0)
    assert g_cols["volume"][0] == pytest.approx(10_000.0)

    # 5. Deribit inverse trade_base_size = amount / price (no extra * contractSize)
    inv_sz = trade_base_size(
        {"venueId": "deribit", "marketType": "swap", "contractOrientation": "inverse", "contractSize": 10.0, "quote": "USD"},
        1000.0,
        50_000.0,
    )
    assert inv_sz == pytest.approx(1000.0 / 50_000.0)

    # 6. Export filename omits not_applicable from content_of(series) wire keys
    assert _export_filename("ohlcv:1m:mark:not_applicable", "csv") == "ohlcv_1m_mark.csv"
    assert _export_filename("ohlcv:1d:not_applicable", "parquet") == "ohlcv_1d.parquet"

    # 7. bars.group flags NaN-volume rows as missing orderflow (does not treat NaN vol as 0-vol complete)
    t_b = 1_700_000_000 * NS
    nan_vol_bars = {
        "time": np.asarray([t_b, t_b + 60 * NS], dtype=np.int64),
        "close_time": np.asarray([t_b + 60 * NS, t_b + 120 * NS], dtype=np.int64),
        "open": np.asarray([100.0, 100.0]),
        "high": np.asarray([101.0, 101.0]),
        "low": np.asarray([99.0, 99.0]),
        "close": np.asarray([100.5, 100.5]),
        "volume": np.asarray([10.0, np.nan]),
        "buyVolume": np.asarray([6.0, np.nan]),
        "sellVolume": np.asarray([4.0, np.nan]),
    }
    grp = bars.group(
        nan_vol_bars,
        np.asarray([t_b, t_b], dtype=np.int64),
        np.asarray([t_b + 120 * NS, t_b + 120 * NS], dtype=np.int64),
    )
    assert np.isnan(grp["buyVolume"][0])
    assert np.isnan(grp["sellVolume"][0])


def test_p1_sec_financials_exact_whitelist_and_first_disclosure_known_at(tmp_path: Path):
    """SEC financials: CostOfRevenue never overwrites Revenues; knownAtNs keeps earliest disclosure."""
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            iid = m.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="test",
            )[0]
            t_q1 = int(datetime(2025, 3, 31, tzinfo=UTC).timestamp()) * NS
            k_early = int(datetime(2025, 5, 1, tzinfo=UTC).timestamp()) * NS
            k_late = int(datetime(2026, 5, 1, tzinfo=UTC).timestamp()) * NS

            m.research.documents["financials"].write(
                iid,
                {
                    "rows": [
                        # Earlier 10-Q disclosure of Revenues
                        {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_early, "metric": "Revenues", "value": 95_000_000_000.0},
                        # Later comparative filing re-reporting same period (must NOT overwrite knownAtNs with k_late!)
                        {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_late, "metric": "Revenues", "value": 95_000_000_000.0},
                        # CostOfRevenue contains "revenue" substring — must NOT overwrite Revenues!
                        {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_late, "metric": "CostOfRevenue", "value": 52_000_000_000.0},
                        {"periodEnd": t_q1, "periodKind": "FQ", "knownAt": k_early, "metric": "NetIncomeLoss", "value": 24_000_000_000.0},
                    ]
                },
            )
            periods = m.intel._financial_periods_pit(
                iid, int(datetime(2027, 1, 1, tzinfo=UTC).timestamp()) * NS
            )
            assert len(periods) == 1
            p0 = periods[0]
            assert p0["revenue"] == pytest.approx(95_000_000_000.0)
            assert p0["netIncome"] == pytest.approx(24_000_000_000.0)
            # First-disclosure knownAt preserved (2025-05-01, NOT 2026-05-01!)
            assert p0["knownAtNs"] == k_early
        finally:
            await m.close()

    asyncio.run(run())
