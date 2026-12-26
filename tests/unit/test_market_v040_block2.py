"""Behavioral unit tests for v0.4.0 Wave 1 Block 2:
Market billing safety & paid cancellation (M-01, M-06, M-08),
sub-minute 1s-30s history, live spans & exchange reliability (M-02, M-03, M-04, M-05, M-09),
Sources 5-group UX & lifecycle fixes (M-07, M-10), and MT5 auto-launch + notification (U-02).
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from modules.market.backend import app as market_app
from modules.market.backend import bars, capabilities, live, routing
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns, ns_of_date
from modules.market.backend.network import Egress
from modules.market.backend.sources import crypto_live, gate_files, tick_agg
from modules.market.backend.sources.base import History, SettleRule, Source, Target
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.sources.databento import (
    DatabentoSource,
    parse_databento_mbp10_jsonl,
    parse_databento_trades_jsonl,
)
from modules.market.backend.sources.mt5 import Mt5Source
from modules.market.backend.sources.precious import DukascopySource
from modules.market.backend.sources.tardis import TardisSource
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series


def _us_record(market: Market, symbol: str = "AAPL") -> dict:
    iid = f"vi2_{hashlib.sha256(f'US:{symbol}'.encode()).hexdigest()[:32]}"
    rec = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId="US",
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass="equity",
        contractOrientation="none",
        calendarId="XNYS",
        adjustmentEligible=True,
        currency="USD",
        name=f"{symbol} Inc.",
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _fx_record(market: Market, symbol: str = "XAUUSD", venue: str = "FX") -> dict:
    iid = f"vi2_{hashlib.sha256(f'{venue}:{symbol}'.encode()).hexdigest()[:32]}"
    rec = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass="precious_metal" if symbol.startswith("XAU") else "fx",
        contractOrientation="none",
        calendarId="FX_24_5",
        adjustmentEligible=False,
        nativeId=symbol,
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _crypto_record(market: Market, venue: str, symbol: str, native_id: str, market_type: str = "spot") -> dict:
    rec = MarketInstrument(
        identityVersion=1,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType=market_type,
        assetClass="crypto",
        contractOrientation="linear" if market_type != "spot" else "none",
        calendarId="24_7",
        adjustmentEligible=False,
        nativeId=native_id,
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _period(timeframe: str | None, depth: str, **extra) -> dict:
    row: dict = {"depth": depth, **extra}
    if timeframe is not None:
        row["timeframe"] = timeframe
    return row


class _StubSource(Source):
    accepts_billing_policy = True

    def __init__(
        self,
        source_id: str,
        *,
        name: str | None = None,
        paid: bool = False,
        usage_billed: bool = False,
        credentials: str = "none",
        key_configured: bool = False,
        default_role: str | None = None,
        coverage_rows: list[dict] | None = None,
        cost_usd: float = 0.15,
        history_fn=None,
        live_fn=None,
    ):
        self.id = source_id
        self.name = name or source_id.title()
        self.paid = paid
        self.usage_billed = usage_billed
        self.credentials = credentials
        self.key_configured = key_configured
        self.settings = {}
        self.secret_settings = ("apiKey",) if credentials != "none" else ()
        self._rows = coverage_rows or []
        self._cost_usd = cost_usd
        self._history_fn = history_fn
        self._live_fn = live_fn
        self.history_calls: list[tuple] = []
        desc: dict = {
            "sourceIds": [self.id],
            "name": self.name,
            "paid": self.paid,
            "usageBilled": self.usage_billed,
            "credentials": self.credentials,
            "supports": ["history"] + (["live"] if live_fn is not None else []),
            "kinds": sorted({r["kind"] for r in self._rows}),
            "assetClasses": ["equity"],
            "settings": [{"name": "apiKey", "type": "string", "secret": True}] if self.credentials != "none" else [],
        }
        if default_role is not None:
            desc["defaultRole"] = default_role
        self.descriptor = desc

    async def load_secrets(self, source_id: str) -> None:
        return None

    async def describe(self, source_id: str) -> dict:
        return {
            "rows": [{"live": "realtime" if self._live_fn else "none", **r} for r in self._rows],
            "concurrency": 2,
            "requestsPerMinute": 60,
            "plan": "paid" if self.paid else "free",
            "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }

    async def estimate_cost(self, source_id, symbols, timeframe, start, end, *, kind="bars", targets=None):
        return float(self._cost_usd)

    async def history(
        self,
        source_id,
        target,
        kind,
        timeframe,
        price_basis,
        start,
        end,
        archive=None,
        *,
        billing: routing.BillingPolicy = routing.FREE_BILLING,
    ):
        self.history_calls.append((target.instrument["symbol"], kind, timeframe, start, end, archive, billing.mode))
        if self._history_fn is not None:
            res = self._history_fn(source_id, target, kind, timeframe, price_basis, start, end, archive, billing)
            return await res if asyncio.iscoroutine(res) else res
        if self.usage_billed and not billing.is_paid:
            raise MarketError("payment_required", "Paid confirmation required", source_id=source_id, status=402)
        step = NS if timeframe == "1s" else 60 * NS if timeframe == "1m" else DAY_NS
        return History(
            columns={
                "time": np.asarray([start], dtype=np.int64),
                "close_time": np.asarray([start + step], dtype=np.int64),
                "open": np.asarray([100.0]),
                "high": np.asarray([101.0]),
                "low": np.asarray([99.0]),
                "close": np.asarray([100.5]),
                "volume": np.asarray([10.0]),
            }
        )

    async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
        assert self._live_fn is not None
        async for ev in self._live_fn(source_id, target, kind, timeframe, price_basis, depth):
            yield ev


class _StreamEgress(Egress):
    def __init__(self, responses: dict[str, tuple[int, bytes]] | None = None) -> None:
        super().__init__()
        self.responses = dict(responses or {})
        self.stream_calls: list[str] = []
        self.request_calls: list[tuple[str, dict | None]] = []

    async def request(self, source_id: str, url: str, *, data=None, accept_status=(), **_kw):
        self.request_calls.append((url, data))
        status, body = self.responses.get(url, (404, b""))
        if status >= 400 and status not in set(accept_status):
            raise MarketError("source_unavailable", f"HTTP {status}", source_id=source_id, status=status)
        return status, body, {}

    @contextlib.asynccontextmanager
    async def stream(self, source_id: str, url: str, *, accept_status=(), chunk_size=128, **_kw):
        self.stream_calls.append(url)
        status, body = self.responses.get(url, (404, b""))
        if status >= 400 and status not in set(accept_status):
            raise MarketError("source_unavailable", f"HTTP {status}", source_id=source_id, status=status)

        async def _chunks():
            step = max(1, min(chunk_size, 256))
            for pos in range(0, len(body), step):
                yield body[pos : pos + step]

        yield status, {}, _chunks()


async def _empty_async_gen():
    if False:
        yield {}


# ── M-01: Paid fetch cancellation stops backend job immediately ──────────────


def test_m01_cancelling_jobs_fetch_stops_paid_background_job(tmp_path: Path):
    async def scenario():
        started = asyncio.Event()
        chunk_calls = 0

        async def slow_paid_history(_sid, _target, _kind, _tf, _basis, start, end, _arch, _billing):
            nonlocal chunk_calls
            chunk_calls += 1
            started.set()
            await asyncio.sleep(10.0)
            return History(bars.empty())

        paid_src = _StubSource(
            "paid_feed",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            coverage_rows=[{"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2020-01-01")]}],
            history_fn=slow_paid_history,
        )
        market = Market(None, tmp_path / "m", sources=[paid_src])
        await market.start(load_catalogs=False)
        try:
            rec = _us_record(market, "AAPL")
            t0 = ns_of_date("2025-01-02")
            t1 = ns_of_date("2025-01-10")
            req = {
                "targets": [{"instrument": rec}],
                "kinds": [{"kind": "bars", "timeframe": "1d"}],
                "start": str(t0),
                "end": str(t1),
                "billing": "paid",
                "maxCostUsd": 5.0,
            }
            fetch_task = asyncio.create_task(market.jobs.fetch(req, workspace_id=None))
            await asyncio.wait_for(started.wait(), timeout=2.0)
            # Simulate platform.tasks.cancel cancelling the awaiting task.
            fetch_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await fetch_task
            await asyncio.sleep(0.05)
            summaries = market.jobs.list(None)
            assert summaries
            assert any(j["state"] == "cancelled" for j in summaries)
            assert chunk_calls == 1
        finally:
            await market.close()

    asyncio.run(scenario())


# ── M-06: Shallow cache 402 fallback (bars + non-bars) & Databento chunking ──


def test_m06_shallow_free_cache_upgrade_falls_back_on_402_for_bars_and_non_bars(tmp_path: Path):
    async def scenario():
        free_src = _StubSource(
            "free_shallow",
            paid=False,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1m", "P7D")]},
                {"kind": "trades", "scope": {"markets": ["US"]}, "periods": [_period("1m", "P7D")]},
            ],
            history_fn=lambda _s, _t, kind, _tf, _b, start, _e, _a, _bill: History(
                {
                    "time": np.asarray([start], dtype=np.int64),
                    "price": np.asarray([100.0]),
                    "size": np.asarray([2.0]),
                    "side": np.asarray([1], dtype=np.int8),
                }
                if kind == "trades"
                else {
                    "time": np.asarray([start], dtype=np.int64),
                    "close_time": np.asarray([start + 60 * NS], dtype=np.int64),
                    "open": np.asarray([100.0]),
                    "high": np.asarray([101.0]),
                    "low": np.asarray([99.0]),
                    "close": np.asarray([100.5]),
                    "volume": np.asarray([10.0]),
                }
            ),
        )
        paid_deep = _StubSource(
            "paid_deep",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            default_role="supplement",
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1m", "2020-01-01")]},
                {"kind": "trades", "scope": {"markets": ["US"]}, "periods": [_period("1m", "2020-01-01")]},
            ],
        )
        market = Market(None, tmp_path / "m", sources=[free_src, paid_deep])
        await market.start(load_catalogs=False)
        try:
            rec = _us_record(market, "AAPL")
            model = MarketInstrument.from_wire(rec)
            now = now_ns()
            t_recent = ((now - 2 * DAY_NS) // (60 * NS)) * (60 * NS)
            # Pre-populate shallow free cache on disk for 1m bars.
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", "regular", "1m")
            market.store.write(
                key,
                {
                    "time": np.asarray([t_recent], dtype=np.int64),
                    "close_time": np.asarray([t_recent + 60 * NS], dtype=np.int64),
                    "open": np.asarray([120.0]),
                    "high": np.asarray([121.0]),
                    "low": np.asarray([119.0]),
                    "close": np.asarray([120.5]),
                    "volume": np.asarray([50.0]),
                },
                source="free_shallow",
                fetched=[(t_recent, t_recent + 60 * NS)],
            )
            # Request 30d window (deeper than P7D shallow free cache) under FREE_BILLING:
            # must NOT raise 402 and must serve free_shallow / cached bars cleanly!
            bar_series = ohlcv_series(model, "1m")
            plan = market.data.plan(rec, bar_series, start=now - 30 * DAY_NS)
            assert plan.source_id == "paid_deep"
            assert plan.replace_source == "free_shallow"
            filled_plan, _st, _fill = await market.data.renderer._fill_for_page(
                rec,
                bar_series,
                plan,
                now - 30 * DAY_NS,
                now,
                explicit_start=True,
                before=None,
                request_limit=None,
                environment="production",
                billing=routing.FREE_BILLING,
            )
            assert filled_plan.source_id == "free_shallow"

            # Non-bar trades 402 fallback must also fall back to free_shallow without raising 402.
            tr_series = market_data_series(model, "trades")
            tr_plan = market.data.plan(rec, tr_series, start=now - 30 * DAY_NS)
            assert tr_plan.source_id == "paid_deep"
            fb_tr, _st_tr, _fill_tr = await market.data.renderer._fill_for_page(
                rec,
                tr_series,
                tr_plan,
                now - 30 * DAY_NS,
                now,
                explicit_start=True,
                before=None,
                request_limit=None,
                environment="production",
                billing=routing.FREE_BILLING,
            )
            assert fb_tr.source_id == "free_shallow"
        finally:
            await market.close()

    asyncio.run(scenario())


def test_m06_databento_chunks_multiday_1s_trades_orderbook_and_streams_jsonl(tmp_path: Path):
    # Monday 2025-05-05 14:00:00 UTC (10:00 AM EDT — active XNYS trading hours).
    t0 = int(datetime(2025, 5, 5, 14, 0, 0, tzinfo=UTC).timestamp()) * NS
    # Databento side: 'B' = Bid/Buy aggressor (+1), 'A' = Ask/Sell aggressor (-1).
    trade_jsonl = (
        json.dumps({"ts_event": t0 + 1_000_000, "price": "150.25", "size": 100, "side": "A"}) + "\n"
        + json.dumps({"ts_event": t0 + 2_000_000, "price": "150.30", "size": 50, "side": "B"}) + "\n"
    ).encode("utf-8")
    parsed_tr = parse_databento_trades_jsonl(trade_jsonl)
    assert parsed_tr["time"].tolist() == [t0 + 1_000_000, t0 + 2_000_000]
    assert np.allclose(parsed_tr["price"], [150.25, 150.30])
    assert parsed_tr["side"].tolist() == [-1, 1]

    mbp_jsonl = (
        json.dumps({
            "ts_event": t0 + 5_000_000,
            "levels": [{"bid_px": "150.00", "bid_sz": 10, "ask_px": "150.05", "ask_sz": 20}],
        }) + "\n"
    ).encode("utf-8")
    parsed_ob = parse_databento_mbp10_jsonl(mbp_jsonl)
    assert len(parsed_ob["time"]) == 1

    async def scenario():
        egress = _StreamEgress({DatabentoSource.history_url: (200, trade_jsonl)})
        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            src: DatabentoSource = market.registry.entry("databento").source
            src.secret = AsyncMock(return_value="db-test-key")
            rec = _us_record(market, "AAPL")
            target = Target(rec, [])

            # 3-day trades query -> must chunk to 1 day and return next=t0+DAY_NS!
            hist_tr = await src.history(
                "databento", target, "trades", None, "last", t0, t0 + 3 * DAY_NS, billing=routing.PAID_BILLING
            )
            assert hist_tr.next == t0 + DAY_NS
            assert len(hist_tr.columns["time"]) == 2

            # 1-day order_book query -> must chunk to 4 hours and return next=t0+4h!
            egress.responses[DatabentoSource.history_url] = (200, mbp_jsonl)
            hist_ob = await src.history(
                "databento", target, "order_book", None, "last", t0, t0 + DAY_NS, billing=routing.PAID_BILLING
            )
            assert hist_ob.next == t0 + 4 * 3600 * NS

            # 3-day 1s bar query -> must chunk to 1 day and return next=t0+DAY_NS!
            bar_jsonl = (
                json.dumps({
                    "hd": {"ts_event": t0},
                    "open": "150.0",
                    "high": "151.0",
                    "low": "149.5",
                    "close": "150.5",
                    "volume": 200,
                }) + "\n"
            ).encode("utf-8")
            egress.responses[DatabentoSource.history_url] = (200, bar_jsonl)
            hist_1s = await src.history(
                "databento", target, "bars", "1s", "last", t0, t0 + 3 * DAY_NS, billing=routing.PAID_BILLING
            )
            assert hist_1s.next == t0 + DAY_NS
            assert len(hist_1s.columns["time"]) == 1
        finally:
            await market.close()

    asyncio.run(scenario())


# ── M-08: split_fetch_batches accuracy + Dukascopy 24 req/day realistic ETA ──


def test_m08_split_fetch_uses_window_and_source_and_dukascopy_eta_accounts_for_hourly_bi5(tmp_path: Path):
    async def scenario():
        free_src = _StubSource(
            "free_us",
            paid=False,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2000-01-01"), _period("1m", "P7D")]},
            ],
        )
        paid_src = _StubSource(
            "paid_us",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            default_role="supplement",
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1s", "2020-01-01"), _period("1m", "2020-01-01"), _period("1d", "2020-01-01")]},
            ],
        )
        market = Market(None, tmp_path / "m", sources=[free_src, paid_src])
        market.registry.add(DukascopySource(market))
        await market.start(load_catalogs=False)
        try:
            rec = _us_record(market, "AAPL")
            now = now_ns()
            batches = capabilities.split_fetch_batches(
                market,
                [rec],
                [{"kind": "bars", "timeframe": "1d"}, {"kind": "bars", "timeframe": "1m"}],
                start=now - 30 * DAY_NS,
                end=now,
            )
            by_tf = {b["kinds"][0]["timeframe"]: b for b in batches}
            # 1d stays free; 1m deeper than P7D upgrades to paid_us!
            assert by_tf["1d"]["billing"] == "free"
            assert by_tf["1m"]["billing"] == "paid"

            # Explicit source_override="free_us" keeps 1m free.
            override_batches = capabilities.split_fetch_batches(
                market,
                [rec],
                [{"kind": "bars", "timeframe": "1m"}],
                start=now - 30 * DAY_NS,
                end=now,
                source_override="free_us",
            )
            assert override_batches[0]["billing"] == "free"

            # Dukascopy 90d FX:XAUUSD quotes & 1s declare requestsPerDay=24 and estimate >= 600s (~24 min), NOT ~60s!
            xau = _fx_record(market, "XAUUSD", "FX")
            req = {
                "targets": [{"instrument": xau}],
                "kinds": [{"kind": "quotes"}],
                "start": str(now - 90 * DAY_NS),
                "end": str(now),
            }
            job = await market.jobs.create(req, market.jobs.key(req), workspace_id=None)
            est = await market.jobs.estimate(job, include_cost=False)
            assert est["estimatedSeconds"] >= 600.0
        finally:
            await market.close()

    asyncio.run(scenario())


# ── M-02 & M-05: OKX/Bybit/Gate 1s warmup, Binance Futures bound, unpublished tail ──


def test_m02_m05_crypto_1s_recent_warmup_binance_bound_and_unpublished_tail(tmp_path: Path):
    async def scenario():
        now = now_ns()
        recent_ts = ((now - 30 * NS) // NS) * NS
        recent_trades_hist = History(
            columns={
                "time": np.asarray([recent_ts, recent_ts + 200_000_000], dtype=np.int64),
                "price": np.asarray([60_000.0, 60_005.0]),
                "size": np.asarray([0.5, 0.25]),
                "side": np.asarray([1, -1], dtype=np.int8),
            },
            fetched_start=recent_ts,
        )
        egress = _StreamEgress()
        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("okx").source
            crypto._okx_trades_history = AsyncMock(return_value=recent_trades_hist)
            crypto._trades_history = AsyncMock(return_value=recent_trades_hist)

            # 1. OKX 1s recent warmup synthesizes 1s bars via _okx_trades_history instead of missing=True; publishDelay == P1D.
            okx_cov = await crypto.describe("okx")
            okx_1s_p = next(
                p for r in okx_cov["rows"] if r["kind"] == "bars" for p in r["periods"] if p["timeframe"] == "1s"
            )
            assert okx_1s_p["archives"][0]["publishDelay"] == "P1D"
            okx_rec = _crypto_record(market, "okx", "BTC/USDT", "BTC-USDT", "spot")
            okx_hist = await crypto.files["okx"].history(
                Target(okx_rec, []), "bars", "1s", "last", now - 3600 * NS, now, None
            )
            assert not okx_hist.missing
            assert bars.length(okx_hist.columns) == 1
            assert crypto._okx_trades_history.await_count == 1
            call_kw = crypto._okx_trades_history.await_args.kwargs
            assert call_kw["max_pages"] <= 10 and call_kw["budget_s"] <= 3.0

            # 2. Bybit & Gate 1s recent warmup also synthesize bounded recent 1s bars.
            bybit_rec = _crypto_record(market, "bybit", "BTC/USDT", "BTCUSDT", "spot")
            bybit_hist = await crypto.files["bybit"].history(
                Target(bybit_rec, []), "bars", "1s", "last", now - 3600 * NS, now, None
            )
            assert not bybit_hist.missing
            assert bars.length(bybit_hist.columns) == 1

            gate_rec = _crypto_record(market, "gate", "BTC/USDT", "BTC_USDT", "spot")
            gate_hist = await crypto.files["gate"].history(
                Target(gate_rec, []), "bars", "1s", "last", now - 3600 * NS, now, None
            )
            assert not gate_hist.missing
            assert bars.length(gate_hist.columns) == 1

            # 3. Binance Futures 1s API warmup is strictly bounded (max_pages <= 6, next=None, <= 10m window).
            bin_um_rec = _crypto_record(market, "binance", "BTC/USDT:USDT", "BTCUSDT", "swap")
            crypto.markets = AsyncMock(return_value={})
            crypto.files["binance"].segments = AsyncMock(return_value={})
            crypto._binance_trades_history = AsyncMock(return_value=recent_trades_hist)
            bin_hist = await crypto.files["binance"].history(
                Target(bin_um_rec, []), "bars", "1s", "last", now - 6 * 3600 * NS, now, None
            )
            assert bin_hist.next is None
            assert bars.length(bin_hist.columns) == 1
            b_kw = crypto._binance_trades_history.await_args.kwargs
            assert b_kw["max_pages"] <= 6 and b_kw["budget_s"] <= 3.0

            # 4. Gate 1s capabilities expose publishedThrough for monthly archive lag.
            gate_caps = capabilities.capabilities_for_instruments(market, [gate_rec])
            gate_1s_cap = next(c for c in gate_caps["downloadKinds"] if c["id"] == "bars:1s")
            assert gate_1s_cap.get("publishedThrough") is not None
        finally:
            await market.close()

    asyncio.run(scenario())


def test_m02_unpublished_today_tail_does_not_fail_job_when_published_days_downloaded(tmp_path: Path):
    async def scenario():
        now = now_ns()
        today_start = (now // DAY_NS) * DAY_NS
        d_prev = today_start - 2 * DAY_NS

        def arch_hist(_sid, _target, _kind, _tf, _basis, start, end, archive, _bill):
            if archive is not None:
                return History(
                    columns={
                        "time": np.asarray([start], dtype=np.int64),
                        "close_time": np.asarray([start + NS], dtype=np.int64),
                        "open": np.asarray([100.0]),
                        "high": np.asarray([101.0]),
                        "low": np.asarray([99.0]),
                        "close": np.asarray([100.0]),
                        "volume": np.asarray([5.0]),
                    }
                )
            retry = today_start + 2 * DAY_NS
            prob = MarketError("no_data", "Fills in later", source_id="arch_1s", retry_at=retry).problem()
            return History(bars.empty(), unavailable=[(start, end, retry, prob)])

        src = _StubSource(
            "arch_1s",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"]},
                "periods": [_period(
                    "1s",
                    "PT10M",
                    archives=[{"unit": "day", "from": "2024-01-01", "until": None, "dayZone": "+00:00", "priceBases": ["last"], "publishDelay": "P1D"}],
                )],
            }],
            history_fn=arch_hist,
        )
        market = Market(None, tmp_path / "m", sources=[src])
        await market.start(load_catalogs=False)
        try:
            rec = _us_record(market, "AAPL")
            req = {
                "targets": [{"instrument": rec}],
                "kinds": [{"kind": "bars", "timeframe": "1s"}],
                "start": str(d_prev),
                "end": str(now),
            }
            res = await market.jobs.fetch(req, workspace_id=None)
            assert res["rows"] >= 1
            jobs = market.jobs.list(None)
            assert jobs[0]["state"] == "completed"
            assert jobs[0].get("failed", 0) == 0
        finally:
            await market.close()

    asyncio.run(scenario())


# ── M-03: Live 1s sparse spans & Dukascopy/MT5 provisional spans on 5s/15s/30s ──


def test_m03_live_1s_contiguous_spans_and_provisional_spans_preserved_on_5s(tmp_path: Path):
    async def scenario():
        now = now_ns()
        base = (now // (5 * NS)) * (5 * NS) - 20 * NS
        live_src = _StubSource(
            "prov_1s",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"venues": ["binance"]},
                "periods": [_period("1s", "2024-01-01")],
            }],
            live_fn=lambda *_a: _empty_async_gen(),
        )
        # Mark 1s as always_provisional (like Dukascopy / MT5 live 1s).
        live_src.archive_settle_rules = lambda _sid, _tf: SettleRule(always_provisional=True)
        market = Market(None, tmp_path / "m", sources=[live_src])
        await market.start(load_catalogs=False)
        try:
            rec = _crypto_record(market, "binance", "BTC/USDT", "BTCUSDT", "spot")
            model = MarketInstrument.from_wire(rec)
            plan_1s = market.data.plan(rec, ohlcv_series(model, "1s"), start=base)
            plan_5s = market.data.plan(rec, ohlcv_series(model, "5s"), start=base)

            up = live.Upstream(market.sessions, plan_1s.key, plan_1s.source_id, rec, plan_1s, "production")
            up.subscribed = True
            up.observed_start = base
            up.observed_end = base + 10 * NS
            # Sparse bars: only second +0 and second +3 (seconds +1, +2, +4 are quiet/empty!).
            up.unwritten = {
                "time": np.asarray([base, base + 3 * NS], dtype=np.int64),
                "close_time": np.asarray([base + NS, base + 4 * NS], dtype=np.int64),
                "open": np.asarray([100.0, 102.0]),
                "high": np.asarray([101.0, 103.0]),
                "low": np.asarray([99.0, 101.0]),
                "close": np.asarray([100.0, 102.0]),
                "volume": np.asarray([1.0, 1.0]),
            }
            market.sessions.upstreams[plan_1s.key] = up

            # 1. Before flush (in-memory unwritten buffer): 5s local_rows MUST keep the aggregated 5s bar!
            rows_mem = market.data.local_rows(plan_5s, base, base + 10 * NS, extra=up.unwritten)
            assert bars.length(rows_mem) == 1
            assert int(rows_mem["time"][0]) == base
            assert float(rows_mem["open"][0]) == pytest.approx(100.0)
            assert float(rows_mem["close"][0]) == pytest.approx(102.0)

            # 2. After flush (written with provisionalSpans, NOT fetched):
            #    - 5s local_rows MUST still preserve the provisional bar from disk!
            #    - planner missing() MUST still view provisional span as unsettled so archive replaces it!
            await up.flush()
            market.sessions.upstreams.pop(plan_1s.key, None)
            ptr = market.store.pointer(plan_1s.key)
            assert ptr is not None and ptr.get("provisionalSpans")
            rows_disk = market.data.local_rows(plan_5s, base, base + 10 * NS)
            assert bars.length(rows_disk) == 1
            assert int(rows_disk["time"][0]) == base
            assert market.data.missing(plan_1s, base, base + 5 * NS)
        finally:
            await market.close()

    asyncio.run(scenario())


# ── M-04: Unkeyed Tardis never hijacks >7d trades + streaming .csv.gz ────────


def test_m04_unkeyed_tardis_does_not_hijack_trades_and_streams_csv_gz(tmp_path: Path):
    assert not hasattr(TardisSource, "estimate_hint")

    async def scenario():
        egress = _StreamEgress()
        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            tardis: TardisSource = market.registry.entry("tardis").source
            assert market.registry.is_unkeyed_paid(market.registry.entry("tardis")) is True
            cb_rec = _crypto_record(market, "coinbase", "BTC/USDT", "BTC-USDT", "spot")
            cb_model = MarketInstrument.from_wire(cb_rec)
            now = now_ns()
            # Request 30d of Coinbase trades with unkeyed Tardis present: must stay on coinbase (NOT hijacked by tardis!).
            plan = market.data.plan(cb_rec, market_data_series(cb_model, "trades"), start=now - 30 * DAY_NS)
            assert plan.source_id == "coinbase"

            # Verify TardisSource.history uses egress.stream (streaming .csv.gz) on the 1st of month.
            t0 = int(datetime(2025, 5, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
            csv_body = (
                "exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
                f"coinbase,BTC-USDT,{t0 // 1000},{t0 // 1000},1,buy,95000.0,0.5\n"
            ).encode()
            gz_body = gzip.compress(csv_body)
            url = f"{tardis.base_url}/coinbase/trades/2025/05/01/BTC-USDT.csv.gz"
            egress.responses[url] = (200, gz_body)
            hist = await tardis.history("tardis", Target(cb_rec, []), "trades", None, "last", t0, t0 + DAY_NS)
            assert url in egress.stream_calls
            assert len(hist.columns["time"]) == 1
            assert float(hist.columns["price"][0]) == pytest.approx(95000.0)
        finally:
            await market.close()

    asyncio.run(scenario())


# ── M-09: Rollover timers, Dukascopy weekend, MT5 1s provisional, Gate spill ─


def test_m09_rollover_timers_dukascopy_weekend_mt5_provisional_and_gate_spill_pins(tmp_path: Path):
    # 1. LiveQuoteBarTracker & LiveTradeBarTracker wall-clock rollover.
    now = now_ns()
    bucket = (now // NS) * NS
    qt = tick_agg.LiveQuoteBarTracker()
    evts = qt.update(bucket, bucket + NS, 100.0, 0.2)
    assert len(evts) == 1 and evts[0]["closed"] is False
    assert qt.next_close_ns() == bucket + NS
    assert qt.flush_closed(bucket + 500_000_000) is None
    closed_q = qt.flush_closed(bucket + NS)
    assert closed_q is not None and closed_q["closed"] is True
    assert qt.next_close_ns() is None

    tt = tick_agg.LiveTradeBarTracker(NS)
    closed_none, updated = tt.add(bucket + 100_000_000, 50.0, 2.0, 1)
    assert closed_none is None and updated is True
    assert tt.next_close_ns() == bucket + NS
    closed_t = tt.flush_closed(bucket + NS)
    assert closed_t is not None and int(closed_t["time"]) == bucket
    assert tt.next_close_ns() is None

    # 1b. Clock-offset-aware rollover: local clock +670ms ahead of exchange must NOT close a 1s bar mid-second.
    skew_ns = 670_000_000
    tt_skew = tick_agg.LiveTradeBarTracker(NS)
    t1_ex = bucket + 600_000_000
    t1_local = t1_ex + skew_ns  # already 270ms past bucket+NS in local clock!
    tt_skew.observe_time(t1_ex, t1_local)
    c_none, upd = tt_skew.add(t1_ex, 45520.0, 0.05, 1, "id1")
    assert c_none is None and upd is True
    # Timeout must wait full remaining 400ms + 250ms grace (~0.65s), NOT 0.01s.
    wait_s = tt_skew.rollover_timeout(t1_local)
    assert wait_s is not None and 0.60 <= wait_s <= 0.70
    assert tt_skew.flush_closed(t1_local + 100_000_000) is None
    # Later trades in the same second still accumulate into OHLCV.
    t2_ex = bucket + 950_000_000
    tt_skew.observe_time(t2_ex, t2_ex + skew_ns)
    c_none2, upd2 = tt_skew.add(t2_ex, 45529.0, 0.15, 1, "id2")
    assert c_none2 is None and upd2 is True
    # Once estimated exchange time passes close_time, bar closes with full OHLCV and rejects late stragglers.
    closed_skew = tt_skew.flush_closed(bucket + NS + skew_ns + 250_000_000)
    assert closed_skew is not None
    assert closed_skew["open"] == 45520.0 and closed_skew["close"] == 45529.0
    assert abs(closed_skew["volume"] - 0.20) < 1e-9
    late_closed, late_upd = tt_skew.add(bucket + 990_000_000, 45500.0, 1.0, -1, "id3")
    assert late_closed is None and late_upd is False and tt_skew.current is None

    qt_skew = tick_agg.LiveQuoteBarTracker(tick_volume=1.0)
    qt_skew.observe_time(t1_ex, t1_local)
    assert len(qt_skew.update(bucket, bucket + NS, 100.0, 0.2)) == 1
    q_wait = qt_skew.rollover_timeout(t1_local)
    assert q_wait is not None and 0.60 <= q_wait <= 0.70
    assert qt_skew.flush_closed(t1_local + 100_000_000) is None
    assert len(qt_skew.update(bucket, bucket + NS, 101.5, 0.2)) == 1
    q_closed = qt_skew.flush_closed(bucket + NS + skew_ns + 250_000_000)
    assert q_closed is not None and q_closed["row"]["high"] == 101.5
    assert qt_skew.update(bucket, bucket + NS, 99.0, 0.2) == []

    # 2. Gate spill cache keeps default max_entries >= 16 and never evicts pinned in_use entries.
    cache = gate_files._ManagedSpillCache(max_entries=2)
    b1 = tick_agg.DaySpillBuffer(tmp_path / "s1")
    b2 = tick_agg.DaySpillBuffer(tmp_path / "s2")
    b3 = tick_agg.DaySpillBuffer(tmp_path / "s3")
    cache.put(("spot", "BTC_USDT", "1s", 1), b1, 1)
    cache.put(("spot", "ETH_USDT", "1s", 2), b2, 2)
    pinned = cache.acquire(("spot", "BTC_USDT", "1s", 1))
    assert pinned is not None
    cache.put(("spot", "SOL_USDT", "1s", 3), b3, 3)
    assert ("spot", "BTC_USDT", "1s", 1) in cache._entries
    assert ("spot", "ETH_USDT", "1s", 2) not in cache._entries
    cache.release(b1, retire=True, key=("spot", "BTC_USDT", "1s", 1))
    cache.clear()

    async def scenario():
        egress = _StreamEgress()
        market = Market(None, tmp_path / "m_m09", egress=egress)
        await market.start(load_catalogs=False)
        try:
            # 3. MT5 1s settle rule is always_provisional=True and 1m is NOT always_provisional.
            mt5: Mt5Source = market.registry.entry("mt5").source
            rule = mt5.archive_settle_rules("mt5", "1s")
            assert rule is not None and rule.always_provisional is True
            rule_1m = mt5.archive_settle_rules("mt5", "1m")
            assert rule_1m is None or rule_1m.always_provisional is False

            # 4. Dukascopy weekend FX window returns source_has_none (NOT unavailable "Fills in later").
            duk: DukascopySource = market.registry.entry("dukascopy").source
            duk.tick_pace_seconds = 0.0
            sat_start = int(datetime(2025, 5, 3, 0, 0, tzinfo=UTC).timestamp()) * NS
            sat_end = sat_start + DAY_NS
            xau = _fx_record(market, "XAUUSD", "FX")
            hist = await duk.history("dukascopy", Target(xau, []), "bars", "1s", "last", sat_start, sat_end, ("day", sat_start))
            assert hist.empty_reason == "source_has_none"
            assert not hist.unavailable

            # 5. trade_stream_bars emits wall-clock closed rollover without cancelling underlying async iterator.
            closed_from_stream: list[dict] = []

            async def _one_live_trade():
                ts_live = (now_ns() // NS) * NS
                yield {"type": "subscribed"}
                yield {"type": "trades", "rows": [{"time": str(ts_live), "price": "100.0", "amount": "1.0", "side": "buy"}]}
                await asyncio.sleep(3.0)

            async for ev in crypto_live.trade_stream_bars(_one_live_trade(), "1s", "okx"):
                if ev.get("type") == "bar" and ev.get("closed"):
                    closed_from_stream.append(ev)
                    break
            assert len(closed_from_stream) == 1

            # 6. MT5 _live_1s_bars in exchange_mode uses volume=0.0 (does not fabricate 1.0).
            q: asyncio.Queue = asyncio.Queue()
            mt5._quote_poller.subscribe = lambda *_a, **_kw: q
            mt5._quote_poller.unsubscribe = lambda *_a, **_kw: None
            ts_a = 1_700_000_000 * NS
            await q.put({"type": "ticker", "quote": {"asOf": str(ts_a), "bid": "100.0", "ask": "100.2", "last": "100.1"}})
            await q.put({"type": "ticker", "quote": {"asOf": str(ts_a + NS), "bid": "100.5", "ask": "100.7", "last": "100.6"}})
            emitted = []
            async for ev in mt5._live_1s_bars("AAPL", "auto", exchange_mode=True):
                emitted.append(ev)
                if ev.get("closed"):
                    break
            assert any(ev.get("closed") and ev["row"]["volume"] == 0.0 for ev in emitted)
        finally:
            await market.close()

    asyncio.run(scenario())


# ── M-07 / M-10: Declarative categories/overlap, disable lifecycle, rows sub-sec, panel ─


def test_m07_m10_declarative_sources_overlap_disable_lifecycle_and_subsecond_rows(tmp_path: Path):
    async def scenario():
        # 1. Verify full default official registry produces 5 clean categories & exact declarative overlap flags.
        egress = _StreamEgress()
        full_market = Market(None, tmp_path / "full", egress=egress)
        await full_market.start(load_catalogs=False)
        try:
            cats = {sid: full_market.admin.source_category(sid) for sid in full_market.registry.entries}
            assert set(cats.values()) == {"equities", "crypto", "fx_local", "paid", "reference"}
            assert cats["yfinance"] == "equities"
            assert cats["binance"] == "crypto"
            assert cats["mt5"] == "fx_local"
            assert cats["dukascopy"] == "fx_local"
            assert cats["databento"] == "paid"
            assert cats["sec"] == "reference"

            overlaps = {sid: full_market.admin.has_competing_overlap(sid) for sid in full_market.registry.entries}
            assert overlaps["binance"] is False
            assert overlaps["okx"] is False
            assert overlaps["mt5"] is False
            assert overlaps["sp500_history"] is False
            assert overlaps["sec"] is True  # overlaps with Sharadar SF1 on US financials
            assert overlaps["yfinance"] is True
            assert overlaps["alpaca"] is True
            assert overlaps["databento"] is True
            assert overlaps["tardis"] is True
            assert sum(1 for v in overlaps.values() if not v) >= 18
        finally:
            await full_market.close()

        # 2. Disabling a source with cached data: no silent overwrite, keeps cached data readable, stops bar Upstream!
        src_a = _StubSource(
            "src_a",
            coverage_rows=[{"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2020-01-01")]}],
            live_fn=lambda *_a: _empty_async_gen(),
        )
        src_b = _StubSource(
            "src_b",
            coverage_rows=[{"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2020-01-01")]}],
        )
        src_3p = _StubSource(
            "third_party_billed",
            paid=True,
            usage_billed=True,
            coverage_rows=[{"kind": "bars", "scope": {"markets": ["HK"]}, "periods": [_period("1d", "2020-01-01")]}],
        )
        delattr(src_3p, "usage_billed")
        market = Market(None, tmp_path / "m2", sources=[src_a, src_b, src_3p])
        await market.start(load_catalogs=False)
        try:
            rec = _us_record(market, "AAPL")
            model = MarketInstrument.from_wire(rec)
            t0 = ns_of_date("2025-05-05")
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", "regular", "1d")
            market.store.write(
                key,
                {
                    "time": np.asarray([t0], dtype=np.int64),
                    "close_time": np.asarray([t0 + DAY_NS], dtype=np.int64),
                    "open": np.asarray([100.0]),
                    "high": np.asarray([101.0]),
                    "low": np.asarray([99.0]),
                    "close": np.asarray([100.5]),
                    "volume": np.asarray([10.0]),
                },
                source="src_a",
                fetched=[(t0, t0 + DAY_NS)],
            )
            plan = market.data.plan(rec, ohlcv_series(model, "1d"), start=t0)
            up = live.Upstream(market.sessions, plan.key, plan.source_id, rec, plan, "production")
            market.sessions.upstreams[plan.key] = up
            start_switch_spy = AsyncMock()
            market.admin.start_switch = start_switch_spy

            await market.admin.write({"operation": {"op": "disable", "source": "src_a"}})
            assert start_switch_spy.await_count == 0
            assert up.state == "failed"
            assert market.data.planner.plan_background_moves() == []

            # Sub-second timestamp formatting in public_data (format="rows"):
            q_key = SeriesKey(rec["instrumentId"], "quotes", "last", "regular", None)
            market.store.write(
                q_key,
                {
                    "time": np.asarray([t0 + 250_000_000, t0 + NS], dtype=np.int64),
                    "bid": np.asarray([100.0, 100.1]),
                    "ask": np.asarray([100.1, 100.2]),
                    "flags": np.asarray([0, 0], dtype=np.int32),
                },
                source="src_b",
                fetched=[(t0, t0 + 3 * NS)],
            )
            q_out = await market.public.read(
                {
                    "symbols": ["US:AAPL"],
                    "data": "quotes",
                    "start": "2025-05-05T00:00:00Z",
                    "end": "2025-05-05T00:00:02Z",
                    "format": "rows",
                }
            )
            time_idx = next(i for i, col in enumerate(q_out["columns"]) if col["name"] == "time")
            assert q_out["rows"][0][time_idx] == "2025-05-05T00:00:00.25Z"
            assert q_out["rows"][1][time_idx] == "2025-05-05T00:00:01Z"

            # Panel preserves descriptor["usageBilled"] and sorts failing sources to top.
            market.registry.entry("src_b").failed = {"code": "source_unavailable", "message": "down"}
            panel_out = await market.panel._sources({}, None)
            by_id = {r["source"]["sourceId"]: r for r in panel_out["sources"]}
            assert by_id["third_party_billed"]["usageBilled"] is True
            assert panel_out["sources"][0]["source"]["sourceId"] == "src_b"
        finally:
            await market.close()

    asyncio.run(scenario())


# ── U-02: MT5 auto-launch on startup + failure notification ──────────────────


def test_u02_mt5_auto_launch_setting_guards_and_failure_notification(tmp_path: Path, monkeypatch):
    setting_by_name = {s["name"]: s for s in Mt5Source.descriptor["settings"]}
    assert "autoLaunchOnStartup" in setting_by_name
    assert setting_by_name["autoLaunchOnStartup"]["type"] == "boolean"
    assert setting_by_name["autoLaunchOnStartup"]["default"] is False

    async def scenario():
        toasts: list[tuple[str, dict, str | None]] = []
        open_ws: list[str] = ["ws-primary"]

        async def _call(action: str, payload: dict, *, workspace: str | None = None):
            # Enforce Host contract rule: navigation.workspaceId must match caller workspaceId.
            nav = payload.get("navigation")
            if nav is not None and nav.get("workspaceId") != workspace:
                raise AssertionError(f"permission_denied: nav workspace {nav.get('workspaceId')} != caller {workspace}")
            toasts.append((action, payload, workspace))
            return {"ok": True}

        async def _open_workspaces():
            return list(open_ws)

        fake_ctx = SimpleNamespace(
            call=_call,
            platform=SimpleNamespace(open_workspaces=_open_workspaces),
        )
        market = Market(fake_ctx, tmp_path / "m_u02", sources=[])
        mt5 = Mt5Source(market)
        market.registry.add(mt5)
        await market.start(load_catalogs=False)
        try:
            # Let the background auto-launch task scheduled by start() exit under PYTEST_CURRENT_TEST first.
            await asyncio.sleep(0)
            # Guard check: skipped under PYTEST_CURRENT_TEST, TALYX_NO_AUTO_LAUNCH=1, and TALYX_HEADLESS=1.
            monkeypatch.setattr(market_app, "_STARTUP_AUTO_LAUNCH_RAN", False)
            assert market._should_run_startup_auto_launch() is False
            monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
            monkeypatch.setenv("TALYX_NO_AUTO_LAUNCH", "1")
            assert market._should_run_startup_auto_launch() is False
            monkeypatch.delenv("TALYX_NO_AUTO_LAUNCH", raising=False)
            monkeypatch.setenv("TALYX_HEADLESS", "1")
            assert market._should_run_startup_auto_launch() is False
            monkeypatch.delenv("TALYX_HEADLESS", raising=False)
            assert market._should_run_startup_auto_launch() is True

            # 1. Default autoLaunchOnStartup=False -> silent no-op.
            launch_mock = AsyncMock(return_value={"source": "mt5", "launched": False, "alreadyRunning": True})
            market.launch_source = launch_mock
            res_off = await market.run_startup_auto_launch(force=True)
            assert res_off == []
            assert launch_mock.await_count == 0

            # 2. Enabled + autoLaunchOnStartup=True + already running -> silent no-op (no toast, no failure).
            mt5.settings["autoLaunchOnStartup"] = True
            res_running = await market.run_startup_auto_launch(force=True)
            assert len(res_running) == 1 and res_running[0]["alreadyRunning"] is True
            assert market.pending_startup_launch_failure() is None
            assert toasts == []

            # 3. Launch fails -> records failure, dispatches toast with workspace=ws_id and state.objectId='source:mt5',
            #    exposes in panel._sources, and clears once acknowledged!
            market.launch_source = AsyncMock(
                side_effect=MarketError("not_configured", "MetaTrader 5 executable was not found", source_id="mt5")
            )
            res_fail = await market.run_startup_auto_launch(force=True)
            assert res_fail[0]["launched"] is False
            pending = market.pending_startup_launch_failure()
            assert pending is not None
            assert pending["source"] == "mt5"
            assert pending["openTarget"] == "source:mt5"
            assert len(toasts) == 1
            assert toasts[0][0] == "platform.notifications.toast"
            assert toasts[0][2] == "ws-primary"
            assert toasts[0][1]["navigation"]["workspaceId"] == "ws-primary"
            assert toasts[0][1]["navigation"]["panel"] == "market.main"
            assert toasts[0][1]["navigation"]["state"] == {"objectId": "source:mt5"}

            panel_before = await market.panel._sources({}, None)
            assert panel_before["startupLaunchFailure"]["id"] == pending["id"]
            ack = await market.panel._ack_startup_launch_failure({"id": pending["id"]}, None)
            assert ack["acknowledged"] is True
            assert market.pending_startup_launch_failure() is None
            panel_after = await market.panel._sources({}, None)
            assert panel_after["startupLaunchFailure"] is None

            # 3b. Boot timing: if no workspace is open at launch failure time, toast defers until workspace opens once.
            toasts.clear()
            open_ws.clear()
            await market.run_startup_auto_launch(force=True)
            assert toasts == []
            sent_first = await market.notify_pending_startup_launch_failure("ws-chart")
            assert sent_first is True
            assert len(toasts) == 1
            assert toasts[0][2] == "ws-chart"
            assert toasts[0][1]["navigation"]["state"] == {"objectId": "source:mt5"}
            # Second workspace open must NOT spam duplicate toast.
            sent_second = await market.notify_pending_startup_launch_failure("ws-other")
            assert sent_second is False
            assert len(toasts) == 1

            # 4. Disabled MT5 -> silent no-op even when autoLaunchOnStartup=True.
            await market.admin.write({"operation": {"op": "disable", "source": "mt5"}})
            market.launch_source = AsyncMock()
            res_disabled = await market.run_startup_auto_launch(force=True)
            assert res_disabled == []
            assert market.launch_source.await_count == 0
        finally:
            await market.close()

    asyncio.run(scenario())


def test_w3_binance_futures_1s_backward_warmup_is_contiguous_to_now(tmp_path: Path):
    """Binance Futures 1s warmup paginates BACKWARD from newest aggTrades so no 9-minute gap opens before live ticks."""
    async def scenario():
        now = now_ns()
        sec_now = (now // NS) * NS
        market = Market(None, tmp_path / "m_bin_back")
        await market.start(load_catalogs=False)
        try:
            crypto = market.registry.entry("binance").source
            rec = _crypto_record(market, "binance", "BTC/USDT:USDT", "BTCUSDT", "swap")
            seen_params: list[dict] = []

            async def fake_fetch_trades(_symbol, _since, limit, params):
                seen_params.append(dict(params or {}))
                if not params:
                    # Latest 1000 trades: IDs 5000..5999 spanning [sec_now - 30s, sec_now)
                    return [
                        {
                            "id": str(5000 + i),
                            "timestamp": (sec_now - 30 * NS + (i * 30_000_000)) // 1_000_000,
                            "price": 100_000.0 + (i % 5),
                            "amount": 0.1,
                            "side": "buy",
                        }
                        for i in range(1000)
                    ]
                from_id = int(params["fromId"])
                assert from_id < 5000
                # Previous page: IDs 4000..4999 spanning [sec_now - 60s, sec_now - 30s)
                return [
                    {
                        "id": str(from_id + i),
                        "timestamp": (sec_now - 60 * NS + (i * 30_000_000)) // 1_000_000,
                        "price": 99_900.0 + (i % 5),
                        "amount": 0.1,
                        "side": "sell",
                    }
                    for i in range(1000)
                ]

            fake_client = SimpleNamespace(fetch_trades=fake_fetch_trades)
            crypto.client = lambda *_a, **_kw: fake_client
            crypto.markets = AsyncMock(return_value={})
            crypto.files["binance"].segments = AsyncMock(return_value={})

            hist = await crypto.files["binance"].history(
                Target(rec, []), "bars", "1s", "last", sec_now - 3600 * NS, sec_now, None
            )
            assert seen_params[0] == {}
            assert any("fromId" in p and p["fromId"] == 4000 for p in seen_params[1:])
            assert bars.length(hist.columns) > 0
            # Newest synthesized bar is immediately adjacent to sec_now (zero 9-minute tail gap!).
            assert int(hist.columns["time"][-1]) >= sec_now - 2 * NS
            # Locked D-01: continuous backward pagination NEVER poisons earlier unreached history as unavailable.
            assert hist.unavailable == []
        finally:
            await market.close()

    asyncio.run(scenario())


def test_w3_empty_page_next_before_jumps_to_published_archive_boundary(tmp_path: Path):
    """Left-scrolling across a multi-week unpublished monthly archive gap returns nextBefore at the published boundary."""
    async def scenario():
        now = int(datetime(2026, 6, 20, 12, 0, tzinfo=UTC).timestamp()) * NS
        may_end = int(datetime(2026, 6, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
        may_bar_t = may_end - 10 * NS

        def monthly_hist(_sid, _target, _kind, _tf, _basis, start, end, archive, _bill):
            if archive is not None and archive[0] == "month" and archive[1] < may_end:
                return History(
                    columns={
                        "time": np.asarray([may_bar_t], dtype=np.int64),
                        "close_time": np.asarray([may_bar_t + NS], dtype=np.int64),
                        "open": np.asarray([100.0]),
                        "high": np.asarray([101.0]),
                        "low": np.asarray([99.0]),
                        "close": np.asarray([100.5]),
                        "volume": np.asarray([2.0]),
                    }
                )
            return History(bars.empty(), missing=True)

        src = _StubSource(
            "gate_like",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"venues": ["gate"]},
                "periods": [_period(
                    "1s",
                    "PT5M",
                    archives=[{"unit": "month", "from": "2024-01-01", "until": None, "dayZone": "+00:00", "priceBases": ["last"], "publishDelay": "P3D"}],
                )],
            }],
            history_fn=monthly_hist,
        )
        market = Market(None, tmp_path / "m_hop", sources=[src])
        market.data.planner._clock = lambda: now
        market.data.fetcher._clock = lambda: now
        market.data.renderer._clock = lambda: now
        await market.start(load_catalogs=False)
        try:
            rec = _crypto_record(market, "gate", "BTC/USDT", "BTC_USDT", "spot")
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1s")
            # Scroll left from June 20 11:55 (inside 20-day unpublished June gap).
            empty_page = await market.data.page(
                rec, series, before=now - 5 * 60 * NS, limit=1000, fill="await", raise_on_problem=False
            )
            assert len(empty_page["columns"]["time"]) == 0
            assert empty_page["hasMoreBefore"] is True
            assert empty_page["nextBefore"] == str(may_end)

            # Next hop using nextBefore reaches May's published archive immediately in 1 step!
            may_page = await market.data.page(
                rec, series, before=int(empty_page["nextBefore"]), limit=1000, fill="await", raise_on_problem=False
            )
            assert len(may_page["columns"]["time"]) == 1
            assert int(may_page["columns"]["time"][0]) == may_bar_t

            # Bounded explicit-start empty window MUST return nextBefore=None (Quant read_window contract).
            bounded_empty = await market.data.page(
                rec, series, start=may_end, before=may_end + 10 * NS, limit=1000, fill="none", raise_on_problem=False
            )
            assert len(bounded_empty["columns"]["time"]) == 0
            assert bounded_empty["nextBefore"] is None
        finally:
            await market.close()

    asyncio.run(scenario())


def test_w3_pending_tail_and_sources_sort_not_configured(tmp_path: Path):
    """Re-fetching an already-cached archive series with unpublished today tail still completes, and unconfigured sources aren't sorted as broken."""
    async def scenario():
        now = now_ns()
        today_start = (now // DAY_NS) * DAY_NS
        d_prev = today_start - 2 * DAY_NS

        def arch_hist(_sid, _target, _kind, _tf, _basis, start, end, archive, _bill):
            if archive is not None:
                return History(
                    columns={
                        "time": np.asarray([start], dtype=np.int64),
                        "close_time": np.asarray([start + NS], dtype=np.int64),
                        "open": np.asarray([100.0]),
                        "high": np.asarray([101.0]),
                        "low": np.asarray([99.0]),
                        "close": np.asarray([100.0]),
                        "volume": np.asarray([5.0]),
                    }
                )
            retry = today_start + 2 * DAY_NS
            prob = MarketError("no_data", "Fills in later", source_id="arch_1s", retry_at=retry).problem()
            return History(bars.empty(), unavailable=[(start, end, retry, prob)])

        src = _StubSource(
            "arch_1s",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"]},
                "periods": [_period(
                    "1s",
                    "PT10M",
                    archives=[{"unit": "day", "from": "2024-01-01", "until": None, "dayZone": "+00:00", "priceBases": ["last"], "publishDelay": "P1D"}],
                )],
            }],
            history_fn=arch_hist,
        )
        unconfigured = _StubSource("unconf_key", coverage_rows=[])
        unconfigured.descriptor = {
            **unconfigured.descriptor,
            "credentials": "required",
        }
        market = Market(None, tmp_path / "m_rerun", sources=[src, unconfigured])
        await market.start(load_catalogs=False)
        try:
            rec = _us_record(market, "AAPL")
            req = {
                "targets": [{"instrument": rec}],
                "kinds": [{"kind": "bars", "timeframe": "1s"}],
                "start": str(d_prev),
                "end": str(now),
            }
            # First download caches D-2 & D-1.
            await market.jobs.fetch(req, workspace_id=None)
            # Re-running download with published days already cached (before_rows == after_rows > 0) must still succeed.
            req2 = {**req, "end": str(now + NS)}
            res2 = await market.jobs.fetch(req2, workspace_id=None)
            assert res2["rows"] >= 1
            latest_job = market.jobs.list(None)[0]
            assert latest_job["state"] == "completed"
            assert latest_job.get("failed", 0) == 0

            # Sources list sort: disabled/not_configured source MUST sort AFTER healthy enabled source.
            panel_res = await market.panel._sources({}, None)
            ids = [row["source"]["sourceId"] for row in panel_res["sources"]]
            assert ids.index("arch_1s") < ids.index("unconf_key")
        finally:
            await market.close()

    asyncio.run(scenario())


def test_sub_minute_live_flush_aligns_subsecond_clock_boundaries_zero_false_gaps(tmp_path: Path, monkeypatch):
    """Sub-minute live flush with non-integer-second wall-clock timestamps (e.g. .158s, .548s, .289s)
    must align spans to bar boundaries so Library reports 0 false gaps."""
    from modules.market.backend.store import Spans

    async def scenario():
        src = _StubSource(
            "bybit_stub",
            coverage_rows=[{"kind": "bars", "scope": {"venues": ["bybit"]}, "periods": [_period("1s", "PT10M")]}],
        )
        market = Market(None, tmp_path / "m_align", sources=[src])
        await market.start(load_catalogs=False)
        try:
            rec = _crypto_record(market, "bybit", "BTC/USDT", "BTCUSDT")
            model = MarketInstrument.from_wire(rec)
            t0 = 1_797_947_123 * NS
            plan = market.data.plan(rec, ohlcv_series(model, "1s"), start=t0)
            up = live.Upstream(market.sessions, plan.key, plan.source_id, rec, plan, "production")
            up.subscribed = True

            # Simulate real wall-clock fractional timestamps across 3 consecutive flushes
            fake_clock = [t0 + 158_000_000]
            monkeypatch.setattr(live, "now_ns", lambda: fake_clock[0])
            up.observed_start = (fake_clock[0] // NS) * NS
            up.observed_end = up.observed_start
            await up.on_bar({"time": t0, "close_time": t0 + NS, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1.0}, True)
            fake_clock[0] = t0 + NS + 548_000_000
            await up.flush()

            await up.on_bar({"time": t0 + NS, "close_time": t0 + 2 * NS, "open": 100.5, "high": 101.0, "low": 100.0, "close": 100.8, "volume": 2.0}, True)
            fake_clock[0] = t0 + 2 * NS + 289_155_000
            await up.flush()

            await up.on_bar({"time": t0 + 2 * NS, "close_time": t0 + 3 * NS, "open": 100.8, "high": 101.2, "low": 100.6, "close": 101.0, "volume": 3.0}, True)
            fake_clock[0] = t0 + 3 * NS + 451_097_200
            await up.flush()

            ptr = market.store.pointer(plan.key)
            assert ptr is not None and ptr["rows"] == 3
            gaps = Spans.missing(ptr["spans"], int(ptr["first"]), int(ptr["last"]) + 1)
            assert gaps == [], f"Expected 0 sub-second false gaps, got {gaps} from spans={ptr['spans']}"
        finally:
            await market.close()

    asyncio.run(scenario())


def test_okx_1s_scrollback_no_unavailable_poison_full_day_archive_cache_and_retry(tmp_path: Path, monkeypatch):
    """OKX 1s backward REST pagination must not poison unfetched recent history as unavailable,
    published day archives must cache the whole day on first partial read, archive streaming must
    retry transient TLS/transport resets, and Reachability.network_up must short-circuit on first ok."""
    import time

    from modules.market.backend.network import Reachability
    from modules.market.backend.sources import _archive_io

    monkeypatch.setattr(_archive_io, "ARCHIVE_RETRY_BACKOFFS", (0.01, 0.01))

    async def scenario():
        now = (now_ns() // NS) * NS
        egress = _StreamEgress()
        market = Market(None, tmp_path / "m_okx_scroll", egress=egress)
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("okx").source
            okx_rec = _crypto_record(market, "okx", "BTC/USDT", "BTC-USDT", "spot")
            okx_model = MarketInstrument.from_wire(okx_rec)
            ser_1s = ohlcv_series(okx_model, "1s")
            calls: list[tuple[int, int, int, float]] = []

            async def fake_okx_trades(_target, start, stop, *, max_pages=12, budget_s=2.5):
                calls.append((start, stop, max_pages, budget_s))
                # Each call returns a 120-second contiguous chunk ending at stop (simulating page/time cap).
                chunk_start = max(start, stop - 120 * NS)
                ts = np.arange(chunk_start, stop, NS, dtype=np.int64)
                return History(
                    columns={
                        "time": ts,
                        "price": np.full(len(ts), 45_000.0),
                        "size": np.full(len(ts), 0.1),
                        "side": np.ones(len(ts), dtype=np.int8),
                    },
                    fetched_start=chunk_start if chunk_start > start else None,
                )

            crypto._okx_trades_history = fake_okx_trades  # type: ignore[method-assign]

            # 1. Initial fill_newest covers [now-120s, now) without poisoning [now-1000s, now-120s) as unavailable.
            plan = market.data.plan(okx_rec, ser_1s, start=now - 10_000 * NS)
            await market.data.fill_newest(plan, now - 10_000 * NS, now, "production")
            ptr1 = market.store.pointer(plan.key)
            assert ptr1 is not None and ptr1["rows"] == 120
            assert ptr1["unavailable"] == []
            assert calls[-1][2] == 10  # live tail uses fast initial cap

            # 2. First interactive backward scroll (before=now-120s) immediately fetches [now-240s, now-120s)
            #    with larger scroll-back page budget and still leaves earlier history fetchable (zero unavailable).
            page1 = await market.data.page(okx_rec, ser_1s, before=now - 120 * NS, limit=5000)
            assert len(page1["columns"]["time"]) == 120
            assert calls[-1][2] == 24
            ptr2 = market.store.pointer(plan.key)
            assert ptr2 is not None and ptr2["unavailable"] == []

            # 3. Second backward scroll immediately fetches [now-360s, now-240s) with zero gap.
            page2 = await market.data.page(okx_rec, ser_1s, before=now - 240 * NS, limit=5000)
            assert len(page2["columns"]["time"]) == 120
            assert int(page2["columns"]["time"][-1]) == now - 241 * NS

            # 4. Partial read of a published day archive caches the FULL day so second read inside same day hits 0 network.
            day_first = ((now // DAY_NS) - 3) * DAY_NS
            day_end = day_first + DAY_NS
            day_calls: list[tuple[int, int]] = []

            async def fake_zip(_url, _inst, _step_ns, *, start, end):
                day_calls.append((start, end))
                ts = np.arange(start, end, 60 * NS, dtype=np.int64)
                return {
                    "time": ts,
                    "close_time": ts + NS,
                    "open": np.full(len(ts), 44_000.0),
                    "high": np.full(len(ts), 44_010.0),
                    "low": np.full(len(ts), 43_990.0),
                    "close": np.full(len(ts), 44_005.0),
                    "volume": np.full(len(ts), 1.0),
                }

            crypto.files["okx"]._stream_trades_zip_to_bars = fake_zip  # type: ignore[method-assign]
            p_arch1 = await market.data.page(okx_rec, ser_1s, before=day_end, limit=3600)
            assert len(p_arch1["columns"]["time"]) == 60
            assert len(day_calls) == 1
            assert day_calls[0][1] - day_calls[0][0] == DAY_NS
            # Second scroll earlier in the SAME day must NOT re-download the archive zip!
            p_arch2 = await market.data.page(okx_rec, ser_1s, before=day_end - 3600 * NS, limit=3600)
            assert len(p_arch2["columns"]["time"]) == 60
            assert len(day_calls) == 1

            # 5. _archive_io retries transient TLS/transport source_unavailable, never retries proxy_unreachable.
            flaky_attempts = 0

            class _FlakyEgress:
                @contextlib.asynccontextmanager
                async def stream(self, source_id, url, **_kw):
                    nonlocal flaky_attempts
                    flaky_attempts += 1
                    if flaky_attempts == 1:
                        raise MarketError(
                            "source_unavailable",
                            "Can't reach OKX",
                            source_id=source_id,
                            details={"reason": "ClientConnectorError: TLS reset"},
                        )

                    async def _chunks():
                        yield b"hello-zip"

                    yield 200, {}, _chunks()

            async with _archive_io.stream_url_to_spooled_file(_FlakyEgress(), "okx", "https://static.okx.com/a.zip") as fp:
                assert fp is not None and fp.read() == b"hello-zip"
            assert flaky_attempts == 2

            proxy_err = MarketError("source_unavailable", "Proxy down", source_id="okx", details={"reason": "proxy_unreachable"})
            assert _archive_io.is_retryable_transport_error(proxy_err) is False
            net_blip = MarketError("network_unreachable", "No network", source_id="okx", details={"reason": "ClientConnectorError: reset"})
            assert _archive_io.is_retryable_transport_error(net_blip) is True

            # 6. Reachability.network_up returns immediately on first healthy probe without waiting on slow probes.
            class _FastSlowEgress:
                async def probe(self, url: str) -> bool:
                    if "fast" in url:
                        return True
                    await asyncio.sleep(5.0)
                    return False

            reach = Reachability(probes=("https://fast.example/ok", "https://slow.example/hang"))
            t0 = time.monotonic()
            up = await reach.network_up(_FastSlowEgress(), "https://static.okx.com/x.zip")
            assert up is True
            assert (time.monotonic() - t0) < 0.5
        finally:
            await market.close()

    asyncio.run(scenario())
