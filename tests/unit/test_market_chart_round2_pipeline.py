"""Round 2 Market <-> Chart 1s pipeline, MT5/Screener/Library specs, and Chart contract regression tests.

Strictly synthetic and offline: zero live network calls, zero restricted recorded fixtures.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from modules.chart.backend.flow_backfill import BackfillCoordinator
from modules.chart.backend.models import Operand, PanelSyncPatch
from modules.market.backend import bars, library
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.data_fill import _expand_subminute_day_archive_units
from modules.market.backend.planner import Layers, Unit
from modules.market.backend.screener_formula import _EvalContext
from modules.market.backend.screener_parts import snapshots, worker_pool
from modules.market.backend.screener_worker import MarketView
from modules.market.backend.sources import _recent_1s, gate_files, mt5_helpers, mt5_worker
from modules.market.backend.sources.base import History, Target
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.sources.precious import DukascopySource
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument

REPO_ROOT = Path(__file__).resolve().parents[2]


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


# ── Part 1: Market All 7 1s Sources Unified Refactor (D-01 + HF-02) ──


def test_okx_1s_sliding_window_rate_limit_no_3h_cliff_and_published_archive_preference(tmp_path: Path, monkeypatch):
    """OKX 1s strictly paces <= 9 req / 2.05s, scrolls continuously past 3h, and prefers published daily zips."""
    async def scenario():
        now = (now_ns() // NS) * NS
        market = Market(None, tmp_path / "m_okx")
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("okx").source
            okx_rec = _crypto_record(market, "okx", "BTC/USDT", "BTC-USDT", "spot")

            # 1. No 3-hour cliff: scrolling at stop = now - 6h still invokes _okx_trades_history instead of missing=True.
            stop_6h = now - 6 * 3600 * NS
            chunk_start = stop_6h - 30 * NS
            mock_hist = History(
                columns={
                    "time": np.asarray([chunk_start, stop_6h - NS], dtype=np.int64),
                    "price": np.asarray([50_000.0, 50_010.0]),
                    "size": np.asarray([0.2, 0.3]),
                    "side": np.asarray([1, -1], dtype=np.int8),
                },
                fetched_start=chunk_start,
            )
            seen_calls: list[tuple[int, int]] = []

            async def fake_okx_hist(_target, s, e, **_kw):
                seen_calls.append((s, e))
                return mock_hist

            orig_okx_hist = crypto._okx_trades_history
            crypto._okx_trades_history = fake_okx_hist  # type: ignore[method-assign]
            res_6h = await crypto.files["okx"].history(
                Target(okx_rec, []), "bars", "1s", "last", stop_6h - 3600 * NS, stop_6h, None
            )
            assert not res_6h.missing
            assert len(seen_calls) == 1
            assert res_6h.stop_after_chunk is True
            assert res_6h.fetched_start == chunk_start
            assert res_6h.unavailable == []
            assert bars.length(res_6h.columns) == 2

            # 2. Sliding-window pacer never exceeds 9 requests in any 2.05s window across anchor + parallel waves.
            crypto._okx_trades_history = orig_okx_hist  # type: ignore[method-assign]
            loop = asyncio.get_running_loop()
            fake_clock = [100.0]
            call_times: list[float] = []

            monkeypatch.setattr(loop, "time", lambda: fake_clock[0])

            async def fake_sleep(dt: float):
                fake_clock[0] += max(0.0, dt)

            monkeypatch.setattr(asyncio, "sleep", fake_sleep)

            class _FakeCcxtClient:
                pass

            _FakeCcxtClient.__module__ = "ccxt.async_support.okx"
            crypto.client = lambda *_a, **_kw: _FakeCcxtClient()
            crypto.markets = AsyncMock(return_value={"BTC/USDT": {"id": "BTC-USDT"}})

            async def fake_egress_json(_sid, _url, *, params=None, timeout=None):
                del timeout
                call_times.append(fake_clock[0])
                after = int((params or {}).get("after", "0"))
                if (params or {}).get("type") == "2":
                    base_id = 100_000
                else:
                    base_id = after
                rows = [
                    {
                        "tradeId": str(base_id - i),
                        "ts": str((stop_6h // 1_000_000) - (100_000 - (base_id - i)) * 20),
                        "px": "50000",
                        "sz": "0.1",
                        "side": "buy",
                    }
                    for i in range(100)
                ]
                return {"code": "0", "data": rows}

            crypto.egress = SimpleNamespace(json=fake_egress_json)
            await crypto._okx_trades_history(
                Target(okx_rec, []), stop_6h - 3600 * NS, stop_6h, max_pages=14, budget_s=4.5
            )
            assert len(call_times) >= 10
            for idx, ts in enumerate(call_times):
                in_window = sum(1 for t2 in call_times if ts <= t2 < ts + 2.0)
                assert in_window <= 9, f"OKX burst exceeded 9 req/2s at idx={idx}: {in_window} calls"

            # 3. Published day archive is preferred over REST API even on a 1000s jump_to window within P2D API depth.
            okx_cov = await crypto.describe("okx")
            p_1s = next(p for r in okx_cov["rows"] if r["kind"] == "bars" for p in r["periods"] if p["timeframe"] == "1s")
            layers = Layers(p_1s, "last", now, 4, lambda a, b: max(0, (b - a) // NS), NS)
            published_end = Layers.latest_archive_published_end(p_1s, "last", now)
            assert published_end is not None and published_end - 1000 * NS >= layers.api_from
            units = layers.units([(published_end - 1000 * NS, published_end)])
            assert len(units) == 1 and units[0].archive is not None and units[0].archive[0] == "day"
        finally:
            await market.close()

    asyncio.run(scenario())


def test_binance_futures_1s_backward_pagination_works_past_60s_without_forward_holes(tmp_path: Path):
    """Binance Futures 1s uses backward anchor+fromId pagination even when stop < now - 60s (zero unavailable holes)."""
    async def scenario():
        now = (now_ns() // NS) * NS
        stop = now - 30 * 60 * NS
        start = stop - 3600 * NS
        market = Market(None, tmp_path / "m_bin_hist")
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("binance").source
            rec = _crypto_record(market, "binance", "BTC/USDT:USDT", "BTCUSDT", "swap")
            seen_params: list[dict] = []

            async def fake_fetch_trades(_symbol, _since, limit, params):
                seen_params.append(dict(params or {}))
                if "startTime" in params:
                    # Anchor probe ending at stop: returns 200 trades in [stop - 5s, stop) with IDs 900_000..900_199
                    return [
                        {
                            "id": str(900_000 + i),
                            "timestamp": (stop - 5 * NS + i * 25_000_000) // 1_000_000,
                            "price": 70_000.0 + (i % 3),
                            "amount": 0.1,
                            "side": "buy",
                        }
                        for i in range(200)
                    ]
                from_id = int(params["fromId"])
                page_idx = (900_000 - from_id) // limit
                base_ts = stop - (5 + page_idx * 10) * NS
                return [
                    {
                        "id": str(from_id + i),
                        "timestamp": (base_ts + i * 10_000_000) // 1_000_000,
                        "price": 69_900.0 + (i % 3),
                        "amount": 0.1,
                        "side": "sell",
                    }
                    for i in range(limit)
                ]

            crypto.client = lambda *_a, **_kw: SimpleNamespace(fetch_trades=fake_fetch_trades)
            crypto.markets = AsyncMock(return_value={})
            crypto.files["binance"].segments = AsyncMock(return_value={})

            hist = await crypto.files["binance"].history(
                Target(rec, []), "bars", "1s", "last", start, stop, None
            )
            assert not hist.missing
            assert hist.unavailable == []
            assert hist.stop_after_chunk is True
            assert hist.fetched_start is not None and start < hist.fetched_start < stop
            assert hist.fetched_start % NS == 0
            # Anchor probe used startTime/endTime right before stop, followed by backward fromId walks!
            assert "startTime" in seen_params[0] and "endTime" in seen_params[0]
            assert any(p.get("fromId") == 899_000 for p in seen_params[1:])
            assert bars.length(hist.columns) >= 20
            assert int(hist.columns["time"][-1]) == stop - NS
        finally:
            await market.close()

    asyncio.run(scenario())


def test_bybit_1s_whole_second_alignment_and_restrained_api_ceiling_hint(tmp_path: Path):
    """Bybit 1s aligns oldest synthesized bar to whole second and surfaces a restrained API-limit hint on scrollback."""
    async def scenario():
        now = (now_ns() // NS) * NS + 400_000_000  # fractional wall-clock second
        sec_now = (now // NS) * NS
        market = Market(None, tmp_path / "m_bybit")
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("bybit").source
            rec = _crypto_record(market, "bybit", "BTC/USDT", "BTCUSDT", "spot")

            # Raw trades start mid-second at (sec_now - 10s + 600ms) -> oldest whole second covered is sec_now - 9s!
            oldest_trade_ns = sec_now - 10 * NS + 600_000_000
            raw_trades = [
                {"id": "1", "timestamp": oldest_trade_ns // 1_000_000, "price": 60_000.0, "amount": 0.5, "side": "buy"},
                {"id": "2", "timestamp": (sec_now - 9 * NS + 100_000_000) // 1_000_000, "price": 60_010.0, "amount": 0.4, "side": "sell"},
                {"id": "3", "timestamp": (sec_now - 1 * NS + 200_000_000) // 1_000_000, "price": 60_020.0, "amount": 0.3, "side": "buy"},
            ]

            crypto.client = lambda *_a, **_kw: SimpleNamespace(fetch_trades=AsyncMock(return_value=raw_trades))
            crypto.markets = AsyncMock(return_value={})

            # 1. Warmup: drops truncated partial oldest second, aligns covered_start to whole second!
            h_warm = await crypto.files["bybit"].history(
                Target(rec, []), "bars", "1s", "last", sec_now - 300 * NS, now, None
            )
            assert h_warm.fetched_start == sec_now - 9 * NS
            assert h_warm.fetched_start % NS == 0
            assert h_warm.stop_after_chunk is True
            assert int(h_warm.columns["time"][0]) == sec_now - 9 * NS
            assert h_warm.unavailable == []

            # 2. Scrolling left before oldest_trade_ns hits Bybit's 1,000-trade ceiling cleanly with restrained hint.
            h_older = await crypto.files["bybit"].history(
                Target(rec, []), "bars", "1s", "last", sec_now - 600 * NS, sec_now - 15 * NS, None
            )
            assert bars.length(h_older.columns) == 0
            assert len(h_older.unavailable) == 1
            prob = h_older.unavailable[0][3]
            assert prob["code"] == "no_data"
            assert "Bybit" in prob["message"] and "Go to date" in prob["message"]
        finally:
            await market.close()

    asyncio.run(scenario())


def test_gate_1s_single_day_monthly_spill_caches_whole_month_bidirectionally_and_aligns_seconds(tmp_path: Path):
    """Gate 1s single-day (<= DAY_NS) requests spill and cache the entire month ONCE across backward day scrolls."""
    month_start = int(datetime(2025, 3, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
    d26 = month_start + 25 * DAY_NS
    d27 = month_start + 26 * DAY_NS
    d28 = month_start + 27 * DAY_NS
    deals_csv = "\n".join([
        f"{d26 // NS + 5},1,80000.0,1.0,buy",
        f"{d27 // NS + 10},2,81000.0,1.5,sell",
        f"{d28 // NS + 20},3,82000.0,2.0,buy",
        f"{d28 // NS + 3605},4,82100.0,0.5,buy",
    ]).encode("utf-8")
    gz_body = gzip.compress(deals_csv)

    class _CountingStreamEgress:
        def __init__(self, payload: bytes):
            self.payload = payload
            self.calls: list[str] = []

        def stream(self, _source_id, url, **_kw):
            import contextlib

            @contextlib.asynccontextmanager
            async def _cm():
                self.calls.append(url)

                async def _chunks():
                    yield self.payload

                yield 200, {}, _chunks()

            return _cm()

    async def scenario():
        egress = _CountingStreamEgress(gz_body)
        gf = gate_files.GateFiles(SimpleNamespace(egress=egress, market=SimpleNamespace(root=tmp_path / "gate", store=None)))
        spot_rec = {
            "instrumentId": "vi1_gate_spot", "venueId": "gate", "symbol": "BTC/USDT",
            "nativeId": "BTC_USDT", "marketType": "spot", "contractOrientation": "none", "contractSize": "1",
        }
        try:
            # Scroll backward day-by-day (<= DAY_NS each): day 28 slice 2 -> day 28 slice 1 -> day 27 -> day 26.
            h28_b = await gf.history(Target(spot_rec, []), "bars", "1s", "last", d28 + 3600 * NS, d28 + DAY_NS, ("month", month_start))
            assert h28_b.columns["time"].tolist() == [d28 + 3605 * NS]
            assert len(egress.calls) == 1

            h28_a = await gf.history(Target(spot_rec, []), "bars", "1s", "last", d28, d28 + 3600 * NS, ("month", month_start))
            assert h28_a.columns["time"].tolist() == [d28 + 20 * NS]
            assert len(egress.calls) == 1  # Served from cached monthly spill!

            h27 = await gf.history(Target(spot_rec, []), "bars", "1s", "last", d27, d28, ("month", month_start))
            assert h27.columns["time"].tolist() == [d27 + 10 * NS]
            assert len(egress.calls) == 1  # Still only 1 HTTP download for the entire month!

            h26 = await gf.history(Target(spot_rec, []), "bars", "1s", "last", d26, d27, ("month", month_start))
            assert h26.columns["time"].tolist() == [d26 + 5 * NS]
            assert len(egress.calls) == 1
        finally:
            gf.close()

        # Whole-second helper check used by all 4 crypto sources:
        t0 = 1_750_000_000 * NS
        assert _recent_1s.align_covered_start_second(t0, t0 + 100 * NS, t0 + 10 * NS + 1) == t0 + 11 * NS
        assert _recent_1s.align_covered_start_second(t0, t0 + 100 * NS, t0 + 10 * NS) == t0 + 10 * NS

    asyncio.run(scenario())


def test_dukascopy_today_hourly_retry_non_expansion_and_1m_daily_retry(tmp_path: Path, monkeypatch):
    """Dukascopy never locks today until tomorrow UTC 02:00, skips 24-file day expansion, and retries _day_1m/_daily_history."""
    from modules.market.backend.sources import precious

    async def scenario():
        # Pick a fixed Wednesday 14:15 UTC so market is open and today's hours 00..11 are published, 12..14 pending.
        fixed_now = int(datetime(2025, 3, 5, 14, 15, 0, tzinfo=UTC).timestamp()) * NS
        day_start = int(datetime(2025, 3, 5, 0, 0, 0, tzinfo=UTC).timestamp()) * NS
        tomorrow_02 = day_start + DAY_NS + 2 * 3600 * NS
        monkeypatch.setattr(precious, "now_ns", lambda: fixed_now)

        duka = DukascopySource(SimpleNamespace(egress=None, root=tmp_path / "duka", store=None))
        duka._day_ticks = AsyncMock(return_value=(bars.empty(), False, None))  # type: ignore[method-assign]
        xau = {"instrumentId": "vi2_xau", "venueId": "FX", "symbol": "XAUUSD", "assetClass": "precious_metal", "calendarId": "FX_24_5"}

        hist = await duka._recent_tick_day_history(
            Target(xau, []), "XAUUSD", 1000.0, fixed_now - 3600 * NS, fixed_now, synthesize_1s=True
        )
        assert len(hist.unavailable) == 1
        retry_at = hist.unavailable[0][2]
        assert fixed_now < retry_at <= fixed_now + 3600 * NS
        assert retry_at < tomorrow_02  # NEVER locked until tomorrow UTC 02:00!

        # 2. _expand_subminute_day_archive_units skips multi-request hourly archives (requestsPerDay=24)
        #    while still expanding single-file daily zips (requestsPerDay=1/None).
        partial_unit = Unit(day_start + 3600 * NS, day_start + 2 * 3600 * NS, ("day", day_start))
        duka_plan = SimpleNamespace(kind="bars", base="1s", period={"requestsPerDay": 24})
        assert _expand_subminute_day_archive_units(duka_plan, object(), [partial_unit]) == [partial_unit]

        zip_plan = SimpleNamespace(kind="bars", base="1s", period={"requestsPerDay": 1})
        expanded = _expand_subminute_day_archive_units(zip_plan, object(), [partial_unit])
        assert len(expanded) == 1 and expanded[0].start == day_start and expanded[0].end == day_start + DAY_NS

        # 3. _day_1m and _daily_history retry transient transport errors up to 3 attempts, never proxy_unreachable.
        async def fast_sleep(_dt: float):
            return None

        monkeypatch.setattr(asyncio, "sleep", fast_sleep)
        attempts: dict[str, int] = {}

        async def flaky_fetch(url: str) -> bytes | None:
            attempts[url] = attempts.get(url, 0) + 1
            if attempts[url] == 1:
                raise MarketError(
                    "source_unavailable",
                    "TLS reset",
                    source_id="dukascopy",
                    details={"reason": "ClientConnectorError: TLS reset"},
                )
            return None

        duka._fetch_bi5 = flaky_fetch  # type: ignore[method-assign]
        res_1m = await duka._day_1m("XAUUSD", 1000.0, datetime(2025, 3, 4, tzinfo=UTC).date())
        assert res_1m is None
        assert all(cnt == 2 for cnt in attempts.values()) and len(attempts) == 2

        attempts.clear()
        res_daily = await duka._daily_history("XAUUSD", 1000.0, day_start - 10 * DAY_NS, day_start)
        assert res_daily.empty_reason == "source_has_none"
        assert all(cnt == 2 for cnt in attempts.values()) and len(attempts) == 2

        # Non-retryable proxy error fails immediately on attempt 1!
        proxy_calls = 0

        async def proxy_fail(_url: str) -> bytes | None:
            nonlocal proxy_calls
            proxy_calls += 1
            raise MarketError(
                "source_unavailable",
                "Proxy down",
                source_id="dukascopy",
                details={"reason": "proxy_unreachable"},
            )

        duka._fetch_bi5 = proxy_fail  # type: ignore[method-assign]
        with pytest.raises(MarketError):
            await duka._fetch_bi5_with_retry("https://datafeed.dukascopy.com/x")
        assert proxy_calls == 1

    asyncio.run(scenario())


# ── Part 2 Backend: 0-bar jump_to planning ──


def test_chart_flow_backfill_0_bar_empty_feed_plans_jump_to():
    """When switching to 1s with keepCenterOnTimeframe on an empty live warmup, BackfillCoordinator plans jump_to."""
    empty_base = SimpleNamespace(
        series={"timeframe": "1s"},
        columns={"time": []},
        has_more_before=True,
        has_more_after=False,
    )
    noop, need_jump = BackfillCoordinator._plan_backfill_locked(empty_base, to=1_700_000_000_000, direction="backward", in_replay=False)
    assert noop is None
    assert need_jump is True


# ── Part 3 Backend: MT5 marginHedged, Screener poc/limit_up/limit_down, Library fillableGaps ──


def test_mt5_margin_hedged_extracted_and_emitted_including_zero():
    """mt5_worker reads margin_hedged and mt5_helpers emits marginHedged including explicit 0.0."""
    sym_pos = SimpleNamespace(name="XAUUSD", margin_hedged=50.0, digits=2, point=0.01)
    sym_zero = SimpleNamespace(name="EURUSD", margin_hedged=0.0, digits=5, point=0.00001)
    sym_none = SimpleNamespace(name="LEGACY", digits=2, point=0.01)

    class _FakeMt5:
        def symbols_get(self):
            return [sym_pos, sym_zero, sym_none]

    worker = mt5_worker._WorkerState()
    worker.mt5 = _FakeMt5()
    worker.ensure_connected = lambda _path: {"account": {"currency": "USD"}, "terminal": {}}  # type: ignore[method-assign]
    payload = worker.symbols("terminal64.exe")
    by_name = {row["name"]: row for row in payload["symbols"]}
    assert by_name["XAUUSD"]["marginHedged"] == 50.0
    assert by_name["EURUSD"]["marginHedged"] == 0.0
    assert by_name["LEGACY"]["marginHedged"] is None

    mat_pos = mt5_helpers.symbol_to_cfd_material(by_name["XAUUSD"], "2026-01-01T00:00:00Z", timezone="Etc/UTC", day_start="00:00")
    mat_zero = mt5_helpers.symbol_to_cfd_material(by_name["EURUSD"], "2026-01-01T00:00:00Z", timezone="Etc/UTC", day_start="00:00")
    mat_none = mt5_helpers.symbol_to_cfd_material(by_name["LEGACY"], "2026-01-01T00:00:00Z", timezone="Etc/UTC", day_start="00:00")
    assert Decimal(mat_pos["marginHedged"]) == Decimal("50")
    assert Decimal(mat_zero["marginHedged"]) == Decimal("0")
    assert mat_none["marginHedged"] is None


def test_screener_script_bundle_exposes_poc_and_cn_limit_up_limit_down(tmp_path: Path):
    """Python screener scripts receive populated m.poc/s.poc and m.limit_up/limit_down matrices."""
    records = [
        {"instrumentId": "cn_main", "venueId": "CN", "symbol": "600519.SH", "name": "Moutai", "assetClass": "equity"},
        {"instrumentId": "cn_star", "venueId": "CN", "symbol": "688001.SH", "name": "StarCo", "assetClass": "equity"},
        {"instrumentId": "us_aapl", "venueId": "US", "symbol": "AAPL", "name": "Apple", "assetClass": "equity"},
    ]
    raw_close = np.asarray([[10.0, 11.0], [20.0, 24.0], [150.0, 155.0]], dtype=np.float64)
    raw_cols = {
        "open": raw_close.copy(),
        "high": raw_close.copy(),
        "low": raw_close.copy(),
        "close": raw_close.copy(),
        "volume": np.full((3, 2), 1000.0),
        "turnover": raw_close * 1000.0,
        "buyVolume": np.full((3, 2), 600.0),
        "sellVolume": np.full((3, 2), 400.0),
        "delta": np.full((3, 2), 200.0),
    }
    adj_cols = {k: v.copy() for k, v in raw_cols.items()}
    fake_market = SimpleNamespace(
        microstructure=SimpleNamespace(compute_poc=lambda rec, _t, _ct: np.asarray([10.95 if rec["venueId"] == "CN" else 154.5]))
    )
    as_of = int(datetime(2025, 3, 5, 8, 0, tzinfo=UTC).timestamp()) * NS
    last_t = np.asarray([as_of - DAY_NS, as_of - DAY_NS, as_of - DAY_NS], dtype=np.int64)
    last_ct = last_t + DAY_NS
    snapshots._compute_poc_columns(fake_market, records, raw_cols, adj_cols, last_t, last_ct, needs_poc=True)
    snap, _has_bars = snapshots._init_snapshot_arrays(3, [r["name"] for r in records], raw_cols)
    snapshots._compute_cn_limit_columns(records, [r["name"] for r in records], snap, raw_cols, adj_cols, as_of)

    ctx = _EvalContext(
        instrument_ids=[r["instrumentId"] for r in records],
        symbols=[r["symbol"] for r in records],
        names=[r["name"] for r in records],
        venues=[r["venueId"] for r in records],
        industries=["", "", ""],
        raw_cols=raw_cols,
        adj_cols=adj_cols,
        lengths=np.asarray([2, 2, 2], dtype=np.int32),
        financials={},
        snapshots=snap,
        text_cols={},
        is_historical=False,
    )
    bundle = tmp_path / "bundle"
    worker_pool.write_script_bundle(
        bundle, ctx, adjusted=True, requested_fields={"close", "poc", "limit_up", "limit_down"}
    )
    m = MarketView(bundle)
    assert m.poc.shape == (3, 2)
    assert m.poc[0, -1] == pytest.approx(10.95)
    assert m.instruments[0].poc[-1] == pytest.approx(10.95)
    assert m.instruments[2].poc[-1] == pytest.approx(154.5)
    # CN main board (10%): prev_close=10.0 -> limit_up=11.00, limit_down=9.00
    assert m.limit_up[0, -1] == pytest.approx(11.00)
    assert m.limit_down[0, -1] == pytest.approx(9.00)
    assert m.instruments[0].limit_up[-1] == pytest.approx(11.00)
    assert m.instruments[0].limit_down[-1] == pytest.approx(9.00)
    # CN STAR board (20%): prev_close=20.0 -> limit_up=24.00, limit_down=16.00
    assert m.instruments[1].limit_up[-1] == pytest.approx(24.00)
    assert m.instruments[1].limit_down[-1] == pytest.approx(16.00)
    # US stock has no CN price limit -> NaN
    assert np.isnan(m.instruments[2].limit_up[-1])
    assert np.isnan(m.instruments[2].limit_down[-1])


def test_market_library_excludes_active_unavailable_from_fillable_gaps(tmp_path: Path):
    """Unpublishable active unavailable spans (e.g. today's OKX/Bybit window) are NOT counted as orange fillableGaps."""
    async def scenario():
        market = Market(None, tmp_path / "m_lib")
        await market.start(load_catalogs=False)
        try:
            rec = _crypto_record(market, "okx", "BTC/USDT", "BTC-USDT", "spot")
            now = (now_ns() // NS) * NS
            d_start = ((now // DAY_NS) - 2) * DAY_NS
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", "continuous", "1s")
            # Write two bars separated by an active unavailable span [d_start + 1h, d_start + 2h) with retry > now.
            cols = {
                "time": np.asarray([d_start, d_start + 2 * 3600 * NS], dtype=np.int64),
                "close_time": np.asarray([d_start + NS, d_start + 2 * 3600 * NS + NS], dtype=np.int64),
                "open": np.asarray([100.0, 101.0]),
                "high": np.asarray([100.5, 101.5]),
                "low": np.asarray([99.5, 100.5]),
                "close": np.asarray([100.2, 101.2]),
                "volume": np.asarray([1.0, 2.0]),
            }
            market.store.write(
                key,
                cols,
                fetched=[(d_start, d_start + 3600 * NS), (d_start + 2 * 3600 * NS, d_start + 3 * 3600 * NS)],
                unavailable=[(d_start + 3600 * NS, d_start + 2 * 3600 * NS, now + 3600 * NS, {"code": "no_data", "message": "Fills in later"})],
                source="okx",
            )
            series = library.series_rows(market, {})
            assert len(series) == 1
            assert series[0]["gaps"] == 0
            datasets = library.dataset_rows(series, market=market)
            assert datasets[0]["fillableGaps"] == 0

            # Now write an expired unavailable span (retry <= now) -> MUST be counted as a repairable gap!
            key2 = SeriesKey(rec["instrumentId"], "ohlcv", "last", "continuous", "1m")
            market.store.write(
                key2,
                cols,
                fetched=[(d_start, d_start + 3600 * NS), (d_start + 2 * 3600 * NS, d_start + 3 * 3600 * NS)],
                unavailable=[(d_start + 3600 * NS, d_start + 2 * 3600 * NS, now - 60 * NS, {"code": "no_data", "message": "Fills in later"})],
                source="okx",
            )
            series2 = library.series_rows(market, {})
            by_tf = {row["timeframe"]: row for row in series2}
            assert by_tf["1s"]["gaps"] == 0
            assert by_tf["1m"]["gaps"] == 1
        finally:
            await market.close()

    asyncio.run(scenario())


# ── Part 4: Market GUIDE + Chart Backend Docs & Contract Drifts ──


def test_market_guide_and_chart_backend_docs_and_contracts():
    """Verify Market GUIDE.md and Chart backend docs/models/manifest match locked contracts."""
    market_guide = (REPO_ROOT / "modules/market/GUIDE.md").read_text(encoding="utf-8")
    assert "`categories`" in market_guide

    authoring = (REPO_ROOT / "modules/chart/backend/authoring.md").read_text(encoding="utf-8")
    assert 'name: "<provider>:<key>"' in authoring
    assert 'id: "<provider>:<key>"' not in authoring
    assert "@script.strategy(calc_on_every_tick=True)" not in authoring

    patch = PanelSyncPatch(
        symbol=True, interval=True, crosshair=True, time=False,
        dateRange=True, drawings=False, replay=True, timeZone=True,
    )
    assert patch.replay is True and patch.timeZone is True

    editing = (REPO_ROOT / "modules/chart/backend/editing.md").read_text(encoding="utf-8")
    for key in ("symbol?", "interval?", "crosshair?", "time?", "dateRange?", "drawings?", "replay?", "timeZone?"):
        assert key in editing

    assert "source" in (Operand.__doc__ or "") and "derived" in (Operand.__doc__ or "")

    manifest = json.loads((REPO_ROOT / "modules/chart/talyx.module.json").read_text(encoding="utf-8"))
    assert "chart:<chartId>" in manifest["panels"]["main"]["description"]

    pine_md = (REPO_ROOT / "modules/chart/backend/pine.md").read_text(encoding="utf-8")
    mql5_md = (REPO_ROOT / "modules/chart/backend/mql5.md").read_text(encoding="utf-8")
    assert 'platform.ai.guide {module:"quant", topic:"migration"}' in pine_md
    assert 'platform.ai.guide {module:"quant", topic:"migration"}' in mql5_md

    # Chart development_support.documentation uses sourceKey="indicators" matching ai.docs[0].topic (no duplicate doc).
    chart_docs = manifest["provides"]["developer.development_support"][0]["descriptor"]["documentation"]
    assert chart_docs[0]["source"]["sourceKey"] == "indicators"
    from modules.chart.backend import authoring as chart_authoring

    async def check_authoring_keys():
        doc_ind = await chart_authoring.read({"sourceKey": "indicators"})
        doc_legacy = await chart_authoring.read({"sourceKey": "guide"})
        assert doc_ind["content"] == doc_legacy["content"] and doc_ind["language"] == "markdown"

    asyncio.run(check_authoring_keys())


# ── Part 5: Independent Review Step 2 Regression Guards ──


def test_binance_futures_undrained_tail_does_not_create_silent_hole_and_20s_uses_anchor(tmp_path: Path):
    """Binance backward anchor discards undrained busy tails (zero silent holes) and triggers anchor probe at now - 20s."""
    async def scenario():
        now = (now_ns() // NS) * NS
        market = Market(None, tmp_path / "m_bin_safety")
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("binance").source
            rec = _crypto_record(market, "binance", "BTC/USDT:USDT", "BTCUSDT", "swap")

            # 1. Hyper-busy tail: every forward page has 1000 trades advancing only 100ms, never reaching stop in max_pages.
            async def hyper_busy_trades(_symbol, _since, limit, params):
                if "startTime" in params:
                    start_ms = int(params["startTime"])
                    return [
                        {"id": str(10_000 + i), "timestamp": start_ms + (i // 10), "price": 70_000.0, "amount": 0.1, "side": "buy"}
                        for i in range(limit)
                    ]
                from_id = int(params["fromId"])
                offset_ms = (from_id - 10_000) // 10
                return [
                    {"id": str(from_id + i), "timestamp": (stop_busy - 5 * NS) // 1_000_000 + offset_ms + (i // 10), "price": 70_000.0, "amount": 0.1, "side": "buy"}
                    for i in range(limit)
                ]

            stop_busy = now - 600 * NS
            crypto.client = lambda *_a, **_kw: SimpleNamespace(fetch_trades=hyper_busy_trades)
            crypto.markets = AsyncMock(return_value={})
            hist_busy = await crypto._binance_trades_history_backward(
                Target(rec, []), stop_busy - 300 * NS, stop_busy, max_pages=3, budget_s=2.0
            )
            assert bars.length(hist_busy.columns) == 0
            assert hist_busy.fetched_start == stop_busy  # NEVER advances fetched_start across an undrained tail!

            # 2. stop = now - 20s must NOT use near_now (5s threshold) and instead anchors directly at stop!
            seen_20s: list[dict] = []
            stop_20s = now - 20 * NS

            async def probe_20s(_symbol, _since, limit, params):
                del limit
                seen_20s.append(dict(params or {}))
                if "startTime" in params:
                    return [
                        {"id": str(500_000 + i), "timestamp": (stop_20s - 3 * NS + i * 500_000_000) // 1_000_000, "price": 70_000.0, "amount": 0.1, "side": "buy"}
                        for i in range(6)
                    ]
                return []

            crypto.client = lambda *_a, **_kw: SimpleNamespace(fetch_trades=probe_20s)
            hist_20s = await crypto._binance_trades_history_backward(
                Target(rec, []), stop_20s - 300 * NS, stop_20s, max_pages=3, budget_s=2.0
            )
            assert seen_20s and "startTime" in seen_20s[0] and "endTime" in seen_20s[0]
            assert bars.length(hist_20s.columns) == 6
        finally:
            await market.close()

    asyncio.run(scenario())


def test_okx_pacer_enforced_on_429_retry_deadline_and_sequential_fallback(tmp_path: Path, monkeypatch):
    """OKX 429 retry stops when pacer slot is denied past deadline, and non-fast-wave sequential loop is also paced."""
    async def scenario():
        now = (now_ns() // NS) * NS
        stop = now - 120 * NS
        market = Market(None, tmp_path / "m_okx_pace2")
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("okx").source
            okx_rec = _crypto_record(market, "okx", "BTC/USDT", "BTC-USDT", "spot")
            loop = asyncio.get_running_loop()
            fake_clock = [200.0]
            monkeypatch.setattr(loop, "time", lambda: fake_clock[0])

            async def fake_sleep(dt: float):
                fake_clock[0] += max(0.0, dt)

            monkeypatch.setattr(asyncio, "sleep", fake_sleep)

            # 1. Sequential fallback (custom publicGetMarketHistoryTrades client) MUST also stay <= 9 req / 2s.
            seq_times: list[float] = []

            class _SeqClient:
                async def publicGetMarketHistoryTrades(self, params: dict[str, str]):  # noqa: N802
                    seq_times.append(fake_clock[0])
                    base_id = 50_000 if params.get("type") == "2" else int(params["after"])
                    return {
                        "code": "0",
                        "data": [
                            {"tradeId": str(base_id - i), "ts": str((stop // 1_000_000) - (50_000 - (base_id - i)) * 20), "px": "50000", "sz": "0.1", "side": "buy"}
                            for i in range(100)
                        ],
                    }

            crypto.client = lambda *_a, **_kw: _SeqClient()
            crypto.markets = AsyncMock(return_value={"BTC/USDT": {"id": "BTC-USDT"}})
            await crypto._okx_trades_history(Target(okx_rec, []), stop - 3600 * NS, stop, max_pages=12, budget_s=4.5)
            assert len(seq_times) >= 10
            for idx, ts in enumerate(seq_times):
                in_win = sum(1 for t2 in seq_times if ts <= t2 < ts + 2.0)
                assert in_win <= 9, f"Sequential OKX exceeded 9 req/2s at idx={idx}: {in_win}"

            # 2. Fast-wave 429 retry whose pacer slot falls past deadline must NOT fire an unpaced retry call.
            crypto._okx_hist_times.clear()
            fake_clock[0] = 300.0
            egress_calls = 0

            class _FastCcxt:
                pass

            _FastCcxt.__module__ = "ccxt.async_support.okx"
            crypto.client = lambda *_a, **_kw: _FastCcxt()

            # Wave 1 gets slots, triggers 429, then pacer is full for 2.05s > budget_s=1.5s!
            async def wave_429_tight(_sid, _url, *, params=None, timeout=None):
                nonlocal egress_calls
                del timeout
                egress_calls += 1
                if (params or {}).get("type") == "2":
                    return {
                        "code": "0",
                        "data": [
                            {"tradeId": str(80_000 - i), "ts": str((stop // 1_000_000) - i * 10), "px": "50000", "sz": "0.1", "side": "buy"}
                            for i in range(100)
                        ],
                    }
                # Saturate remaining slots so retry's _reserve_okx_slots returns 0 before deadline.
                while len(crypto._okx_hist_times) < 9:
                    crypto._okx_hist_times.append(fake_clock[0])
                raise MarketError("rate_limited", "429", source_id="okx")

            crypto.egress = SimpleNamespace(json=wave_429_tight)
            await crypto._okx_trades_history(Target(okx_rec, []), stop - 3600 * NS, stop, max_pages=3, budget_s=1.5)
            # 1 anchor + 2 wave calls; ZERO unpaced 429 retries fired when pacer denied slot!
            assert egress_calls == 3
        finally:
            await market.close()

    asyncio.run(scenario())


def test_gate_futures_until_second_rounding_and_deprecated_last_id_fallback(tmp_path: Path):
    """Gate backward pagination preserves whole-second `until` ceiling and falls back from deprecated Futures `last_id`."""
    async def scenario():
        now = (now_ns() // NS) * NS
        stop = now - 120 * NS
        start = stop - 300 * NS
        market = Market(None, tmp_path / "m_gate_fut")
        await market.start(load_catalogs=False)
        try:
            crypto: CryptoSource = market.registry.entry("gate").source
            rec = _crypto_record(market, "gate", "BTC/USDT:USDT", "BTC_USDT", "swap")
            seen_params: list[dict] = []

            async def fake_gate_futures(_symbol, _since, limit, params):
                seen_params.append(dict(params or {}))
                if "last_id" in params:
                    # Simulate Gate Futures v4.9.0 rejecting deprecated `last_id`.
                    raise MarketError("invalid_input", "last_id deprecated", source_id="gate")
                until_s = int(params["until"]) // 1000
                if until_s >= stop // NS:
                    # Page 0: full 1000-trade page spanning [stop - 10s, stop - 1ms]
                    base_ms = (stop - 10 * NS) // 1_000_000
                    return [
                        {"id": str(200_000 - i), "timestamp": base_ms + (9_999 - i * 10), "price": 80_000.0, "amount": 1.0, "side": "buy"}
                        for i in range(limit)
                    ]
                # Fallback time-cursor page: older trades < until_s
                base_ms = (until_s - 5) * 1000
                return [
                    {"id": str(190_000 - i), "timestamp": base_ms + i * 50, "price": 79_900.0, "amount": 1.0, "side": "sell"}
                    for i in range(50)
                ]

            crypto.client = lambda *_a, **_kw: SimpleNamespace(fetch_trades=fake_gate_futures)
            crypto.markets = AsyncMock(return_value={})
            hist = await crypto._gate_trades_history_backward(Target(rec, []), start, stop, max_pages=5, budget_s=3.0)
            # Page 0 passed exact whole-second ceiling `stop // MS` (not `(stop - 1) // MS` which truncates 1s short!)
            assert seen_params[0]["until"] == stop // 1_000_000
            # Page 1 attempted `last_id`, fell back cleanly to time-cursor `until` on page 2 and collected older trades!
            assert "last_id" in seen_params[1]
            assert "until" in seen_params[2] and seen_params[2]["until"] < seen_params[0]["until"]
            assert bars.length(hist.columns) > 1000
        finally:
            await market.close()

    asyncio.run(scenario())


def test_screener_cn_limit_vectorized_matches_decimal_half_up_and_skips_intraday():
    """Vectorized CN limits match Decimal ROUND_HALF_UP across boards/ETFs and stay NaN on intraday timeframes."""
    from decimal import ROUND_HALF_UP

    records = [
        {"instrumentId": "cn_main", "venueId": "CN", "symbol": "600519.SH", "name": "Moutai", "assetClass": "equity"},
        {"instrumentId": "cn_st", "venueId": "CN", "symbol": "600001.SH", "name": "*ST样本", "assetClass": "equity"},
        {"instrumentId": "cn_star", "venueId": "CN", "symbol": "688001.SH", "name": "StarCo", "assetClass": "equity"},
        {"instrumentId": "cn_bse", "venueId": "CN", "symbol": "830001.BJ", "name": "BseCo", "assetClass": "equity"},
        {"instrumentId": "cn_etf", "venueId": "CN", "symbol": "510300.SH", "name": "HS300ETF", "assetClass": "fund"},
    ]
    # 10.05 * 1.1 = 11.055 (half-up -> 11.06); 1.005 * 1.1 = 1.1055 (half-up 3dp -> 1.106)
    close = np.asarray(
        [
            [10.05, 10.50, 11.15],
            [10.10, 10.20, 10.30],
            [10.025, 11.00, 12.00],
            [10.05, 11.00, 12.00],
            [1.005, 1.050, 1.100],
        ],
        dtype=np.float64,
    )
    raw_cols = {k: close.copy() for k in ("open", "high", "low", "close", "volume", "turnover", "buyVolume", "sellVolume", "delta")}
    adj_cols = {k: v.copy() for k, v in raw_cols.items()}
    as_of = int(datetime(2025, 3, 5, 8, 0, tzinfo=UTC).timestamp()) * NS
    names = [r["name"] for r in records]
    snap, _ = snapshots._init_snapshot_arrays(len(records), names, raw_cols)

    snapshots._compute_cn_limit_columns(records, names, snap, raw_cols, adj_cols, as_of, timeframe="1d")
    expected_ratios = [(Decimal("0.10"), Decimal("0.01")), (Decimal("0.05"), Decimal("0.01")),
                       (Decimal("0.20"), Decimal("0.01")), (Decimal("0.30"), Decimal("0.01")),
                       (Decimal("0.10"), Decimal("0.001"))]
    for i, (ratio, step) in enumerate(expected_ratios):
        assert np.isnan(raw_cols["limit_up"][i, 0])
        for j in range(1, close.shape[1]):
            prev = Decimal(str(close[i, j - 1]))
            exp_up = float((prev * (Decimal("1") + ratio)).quantize(step, rounding=ROUND_HALF_UP))
            exp_dn = float((prev * (Decimal("1") - ratio)).quantize(step, rounding=ROUND_HALF_UP))
            assert raw_cols["limit_up"][i, j] == pytest.approx(exp_up, abs=1e-9)
            assert raw_cols["limit_down"][i, j] == pytest.approx(exp_dn, abs=1e-9)

    # Intraday timeframe ("5m") must NOT compute daily price limits from previous 5m bar closes.
    raw_5m = {k: close.copy() for k in ("open", "high", "low", "close", "volume", "turnover", "buyVolume", "sellVolume", "delta")}
    adj_5m = {k: v.copy() for k, v in raw_5m.items()}
    snap_5m, _ = snapshots._init_snapshot_arrays(len(records), names, raw_5m)
    snapshots._compute_cn_limit_columns(records, names, snap_5m, raw_5m, adj_5m, as_of, timeframe="5m")
    assert np.all(np.isnan(raw_5m["limit_up"]))
    assert np.all(np.isnan(raw_5m["limit_down"]))


def test_panel_library_build_detail_excludes_expired_unavailable_spans(tmp_path: Path):
    """panel_parts/library.build_detail excludes expired unavailable spans consistently with library.series_rows."""
    from modules.market.backend.panel_parts import library as panel_library

    async def scenario():
        market = Market(None, tmp_path / "m_lib_detail")
        await market.start(load_catalogs=False)
        try:
            rec = _crypto_record(market, "okx", "BTC/USDT", "BTC-USDT", "spot")
            now = (now_ns() // NS) * NS
            d_start = ((now // DAY_NS) - 2) * DAY_NS
            cols = {
                "time": np.asarray([d_start, d_start + 2 * 3600 * NS], dtype=np.int64),
                "close_time": np.asarray([d_start + NS, d_start + 2 * 3600 * NS + NS], dtype=np.int64),
                "open": np.asarray([100.0, 101.0]),
                "high": np.asarray([100.5, 101.5]),
                "low": np.asarray([99.5, 100.5]),
                "close": np.asarray([100.2, 101.2]),
                "volume": np.asarray([1.0, 2.0]),
            }
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", "continuous", "1m")
            market.store.write(
                key,
                cols,
                fetched=[(d_start, d_start + 3600 * NS), (d_start + 2 * 3600 * NS, d_start + 3 * 3600 * NS)],
                unavailable=[
                    (d_start + 3600 * NS, d_start + 5400 * NS, now - 60 * NS, MarketError("no_data", "Fills in later", source_id="okx", retry_at=now - 60 * NS).problem()),
                    (d_start + 5400 * NS, d_start + 2 * 3600 * NS, now + 3600 * NS, MarketError("no_data", "Fills in later", source_id="okx", retry_at=now + 3600 * NS).problem()),
                ],
                source="okx",
            )
            detail = await panel_library.build_detail(
                market,
                {
                    "instrumentId": rec["instrumentId"],
                    "kind": "ohlcv",
                    "basis": "last",
                    "sessionScope": "continuous",
                    "timeframe": "1m",
                },
            )
            # Only the active future unavailable span stays "waiting"; the expired span becomes a fillable "missing" gap.
            waiting_gaps = [g for g in detail["gaps"] if g["reason"] == "waiting"]
            fillable_gaps = [g for g in detail["gaps"] if g["reason"] == "missing" and g["fillable"]]
            assert len(waiting_gaps) == 1
            assert len(fillable_gaps) == 1
        finally:
            await market.close()

    asyncio.run(scenario())


def test_chart_feed_localized_fills_in_later_uses_full_archive_hint(monkeypatch):
    """In zh-CN locale, generic Market `Fills in later` maps to full localized archive hint instead of bare `稍后自动补上`."""
    from modules.chart.backend import feeds as chart_feeds

    monkeypatch.setattr(
        chart_feeds,
        "t",
        lambda key, **_kw: {
            "Fills in later": "稍后自动补上",
            "Live only · full history available after daily archive": "仅实时 · 完整历史将在每日归档后提供",
        }.get(key, key),
    )

    async def scenario():
        fake_market = SimpleNamespace(
            older=AsyncMock(
                return_value={
                    "columns": {"time": [], "closeTime": [], "open": [], "high": [], "low": [], "close": [], "volume": []},
                    "hasMoreBefore": True,
                    "fill": {"state": "idle", "problem": None},
                    "gaps": [
                        {
                            "reason": "unavailable",
                            "start": str(1_749_999_000_000_000_000),
                            "end": str(1_750_000_000_000_000_000),
                            "problem": {"code": "no_data", "message": "稍后自动补上"},
                        },
                    ],
                }
            )
        )
        hub = SimpleNamespace(market=fake_market)
        feed = chart_feeds.Feed(
            hub,
            "binance:BTCUSDT:1s:last:continuous:raw",
            {"instrumentId": "binance:BTCUSDT", "calendarId": "24_7"},
            {"seriesId": "s1", "timeframe": "1s", "priceBasis": "last", "sessionScope": "continuous"},
            start=None,
            cap=10_000,
        )
        feed.columns = {
            "time": [1_750_000_000_000],
            "closeTime": [1_750_000_001_000],
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.5],
            "volume": [1.0],
        }
        feed.has_more_before = True
        res = await feed.extend(bars=5000)
        assert res["loaded"] == 0
        assert res["historyNotice"] == "仅实时 · 完整历史将在每日归档后提供"
        assert feed.live_only is True
        assert feed.history_notice == "仅实时 · 完整历史将在每日归档后提供"

    asyncio.run(scenario())
