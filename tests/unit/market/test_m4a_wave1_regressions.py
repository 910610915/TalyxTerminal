"""Wave 1 comprehensive regression suite covering all Market M4A Critical & High fixes."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import orjson
import pytest
from pydantic import ValidationError

from modules.market.backend import (
    bars,
    calendars,
    capabilities,
    crypto_aggregate,
    liquidation_synthesis,
    public_inputs,
    public_results,
)
from modules.market.backend import models as m
from modules.market.backend.board_services.crypto_overview import CryptoBoardService
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.data_fill import ArchiveFetcher
from modules.market.backend.data_plan import Planner
from modules.market.backend.data_render import SeriesRenderer
from modules.market.backend.identity import IdentityStore
from modules.market.backend.jobs import Job, Jobs
from modules.market.backend.live_aux import AuxSession
from modules.market.backend.microstructure_parts import daily_store, orderbook
from modules.market.backend.routing import Registry
from modules.market.backend.screener_parts import snapshots as screener_snapshots
from modules.market.backend.sources import (
    coinalyze,
    coinglass,
    crypto_derivatives,
    tardis,
)
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.store import DocumentStore, SeriesKey, SeriesStore
from vocabulary.instruments import MarketInstrument, market_data_series

MIN_NS = 60 * NS
HOUR_NS = 3600 * NS
MS = 1_000_000
# 2025-01-06 00:00:00 UTC is a Monday!
MON_T0 = int(datetime(2025, 1, 6, 0, 0, tzinfo=UTC).timestamp()) * NS


def _make_perp(
    venue: str,
    symbol: str,
    *,
    base: str | None = None,
    quote: str = "USDT",
    settle: str | None = None,
    orientation: str = "linear",
    contract_size: str = "1",
    native_id: str | None = None,
    market_type: str = "swap",
) -> dict[str, Any]:
    b = base or symbol.split("/", 1)[0]
    s = settle or ("BTC" if orientation == "inverse" else quote)
    inst = MarketInstrument(
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType=market_type,
        assetClass="crypto",
        base=b,
        quote=quote,
        settle=s,
        contractOrientation=orientation,
        contractSize=contract_size,
        calendarId="24_7",
        adjustmentEligible=False,
        nativeId=native_id or symbol.split(":", 1)[0].replace("/", ""),
        active=True,
    )
    return inst.wire_dict()


class _FakeEgress:
    def __init__(self, *, json_handler=None, req_handler=None) -> None:
        self._json = json_handler
        self._req = req_handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def json(self, source_id: str, url: str, *, params=None, headers=None, timeout=30, **kw):
        self.calls.append((source_id, url, dict(params or {})))
        if self._json is None:
            return {}
        return self._json(source_id, url, dict(params or {}), dict(headers or {}))

    async def request(self, source_id: str, url: str, *, params=None, headers=None, **kw):
        self.calls.append((source_id, url, dict(params or {})))
        if self._req is None:
            return 200, b"{}", {}
        return self._req(source_id, url, dict(params or {}), dict(headers or {}))


class _StubSource(Source):
    def __init__(self, market, sid: str, cov: dict[str, Any], *, supports: list[str] | None = None):
        self.id = sid
        self.descriptor = {
            "name": sid.capitalize(),
            "sourceIds": [sid],
            "kinds": ["liquidations", "open_interest", "funding_rate", "long_short_account_ratio"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": supports or ["history"],
        }
        super().__init__(market)
        self._cov = cov
        self.history_handler = None
        self.live_handler = None
        self.live_exchange_handler = None

    async def describe(self, source_id: str) -> dict:
        return self._cov

    async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
        if self.history_handler is not None:
            return await self.history_handler(source_id, target, kind, timeframe, start, end)
        return History(bars.empty_for_kind(kind, timeframe=timeframe), None, "source_has_none")

    async def live(self, source_id, target, kind, timeframe, price_basis, depth):
        if self.live_handler is not None:
            async for item in self.live_handler(source_id, target, kind):
                yield item
            return
        if False:
            yield {}

    async def live_exchange(self, source_id, market_type, kind, *, orientation=None):
        if self.live_exchange_handler is not None:
            async for item in self.live_exchange_handler(source_id, market_type, kind):
                yield item
            return
        if False:
            yield {}


def _build_env(tmp_path: Path):
    store = SeriesStore(tmp_path)
    identity = IdentityStore(tmp_path / "identity.sqlite")
    registry = Registry(tmp_path)
    market = SimpleNamespace(
        root=tmp_path,
        egress=_FakeEgress(),
        store=store,
        identity=identity,
        registry=registry,
        sessions=None,
        actions=None,
        microstructure=None,
        board=None,
        ctx=None,
        source_ref=lambda sid: {"sourceId": sid, "name": sid.capitalize()} if sid else None,
        next_revision=lambda _iid: 1,
        track_task=lambda task: task,
    )
    planner = Planner(market, clock=lambda: MON_T0 + 40 * DAY_NS)
    fetcher = ArchiveFetcher(market, planner, clock=lambda: MON_T0 + 40 * DAY_NS)
    renderer = SeriesRenderer(market, planner, fetcher, clock=lambda: MON_T0 + 40 * DAY_NS)
    locks: dict[SeriesKey, asyncio.Lock] = {}
    market.data = SimpleNamespace(
        page=renderer.page,
        plan=planner.plan,
        lock=lambda k: locks.setdefault(k, asyncio.Lock()),
        target=lambda inst, env, sid, **_kw: Target(inst, []),
    )
    return market, store, identity, registry, planner, renderer


# ── MK-C1: "source_has_none" / "none" never treated as covered ───────────────


def test_mk_c1_none_spans_never_enter_covered_or_block_deeper_sources(tmp_path: Path) -> None:
    market, store, identity, _registry, planner, _renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("gate", "BTC/USDT:USDT", native_id="BTC_USDT")
        identity.upsert_contracts("gate", [inst])

        # Write ONLY "none" spans into both tick liquidation store and 5m periodic store
        tkey = daily_store.liquidation_tick_key(inst)
        store.write(tkey, None, none=[(MON_T0, MON_T0 + DAY_NS)], source="gate")
        pkey_5m = SeriesKey(inst["instrumentId"], "liquidations", "last", "continuous", "5m")
        store.write(pkey_5m, None, none=[(MON_T0, MON_T0 + DAY_NS)], source="gate")

        assert daily_store.tick_covered_spans(market, inst, start=MON_T0, end=MON_T0 + DAY_NS) == []

        uncovered = liquidation_synthesis.uncovered_periodic_liq_spans(
            market, inst, "1h", MON_T0, MON_T0 + 4 * HOUR_NS, "production"
        )
        assert uncovered == [(MON_T0, MON_T0 + 4 * HOUR_NS)]

        ser_1h = market_data_series(MarketInstrument.from_wire(inst), "liquidations", timeframe="1h")
        plan = planner.plan(inst, ser_1h, MON_T0)
        cols, meta = liquidation_synthesis.synthesize_periodic_liquidations(
            market, plan, "1h", MON_T0, MON_T0 + 4 * HOUR_NS
        )
        assert len(cols["time"]) == 0
        assert meta["coveredSpans"] == []
        assert meta["tickCoveredSpans"] == []

        liq_24h = crypto_aggregate.summarize_liquidation_24h(market, inst, now_t=MON_T0 + DAY_NS)
        assert liq_24h["covered24h"] is False
        assert liq_24h["coverageRatio"] == 0.0
    finally:
        identity.close()


# ── MK-C2: Multiplier oiCoin matches live oiCoin (no 1,000x jump) ────────────


def test_mk_c2_multiplier_contract_historical_oi_coin_scaled_to_normalized_units(tmp_path: Path) -> None:
    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        bn_pepe = _make_perp("binance", "1000PEPE/USDT:USDT", base="1000PEPE", native_id="1000PEPEUSDT")
        okx_pepe = _make_perp("okx", "PEPE/USDT:USDT", base="PEPE", native_id="PEPE-USDT-SWAP")
        identity.upsert_contracts("binance", [bn_pepe])
        identity.upsert_contracts("okx", [okx_pepe])
        for vid in ("binance", "okx"):
            src = _StubSource(market, vid, coverage([], concurrency=1, rpm=None))
            registry.add(src)
            registry.entries[vid].coverage = src._cov

        # PEPE = $0.00001 -> 1000PEPE = $0.01.
        # Binance holds 500,000 units of 1000PEPE (= 500,000,000 PEPE, $5,000 USD).
        # OKX holds 500,000,000 PEPE ($5,000 USD). Total = $10,000 USD and 1,000,000,000 PEPE!
        ts = np.asarray([MON_T0 + i * HOUR_NS for i in range(6)], dtype=np.int64)
        store.write(
            SeriesKey(bn_pepe["instrumentId"], "open_interest", "last", "continuous", "1h"),
            {
                "time": ts,
                "value": np.full(6, 500_000.0, dtype=np.float64),
                "valueQuote": np.full(6, 5_000.0, dtype=np.float64),
            },
            fetched=[(MON_T0, MON_T0 + 6 * HOUR_NS)],
            source="binance",
        )
        store.write(
            SeriesKey(okx_pepe["instrumentId"], "open_interest", "last", "continuous", "1h"),
            {
                "time": ts,
                "value": np.full(6, 500_000_000.0, dtype=np.float64),
                "valueQuote": np.full(6, 5_000.0, dtype=np.float64),
            },
            fetched=[(MON_T0, MON_T0 + 6 * HOUR_NS)],
            source="okx",
        )
        market.board = SimpleNamespace(
            _crypto_snapshots={
                ("binance", "swap"): [{"instrumentId": bn_pepe["instrumentId"], "base": "1000PEPE", "name": bn_pepe["symbol"], "last": 0.01, "oi": 5_000.0}],
                ("okx", "swap"): [{"instrumentId": okx_pepe["instrumentId"], "base": "PEPE", "name": okx_pepe["symbol"], "last": 0.00001, "oi": 5_000.0}],
            }
        )

        page = asyncio.run(
            crypto_aggregate.read_crypto_aggregate_series(
                market,
                {
                    "instrumentId": bn_pepe["instrumentId"],
                    "metric": "open_interest",
                    "timeframe": "1h",
                    "start": str(MON_T0),
                    "end": str(MON_T0 + 6 * HOUR_NS),
                    "fill": "none",
                },
            )
        )
        assert page["coin"] == "PEPE"
        assert page["columns"]["oiUsd"][-1] == pytest.approx(10_000.0)
        assert page["columns"]["oiCoin"][-1] == pytest.approx(1_000_000_000.0)
        # Validate against strict Pydantic contract (MK-H9)
        validated = m.CryptoAggregateSeriesPage.model_validate(page)
        assert validated.sourceLabel
        assert validated.includedVenueNames == ["Binance", "OKX"]
    finally:
        identity.close()


# ── MK-C3: Capabilities & Jobs.plan periodic-only liquidations ───────────────


def test_mk_c3_capabilities_and_jobs_plan_periodic_only_liquidations(tmp_path: Path) -> None:
    market, _store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        identity.upsert_contracts("binance", [inst])

        # Only periodic liquidation history exists (e.g. Coinalyze); NO tick liquidation history!
        per_cov = coverage(
            [
                row(
                    {"venues": ["binance"], "marketTypes": ["swap"]},
                    "liquidations",
                    [("5m", "P6D", 1500), ("1h", "P60D", 1500)],
                    live="none",
                    granularity="periodic",
                )
            ],
            concurrency=2,
            rpm=40,
        )
        per_src = _StubSource(market, "coinalyze", per_cov)
        registry.add(per_src)
        registry.entries["coinalyze"].coverage = per_cov

        extras = capabilities._probe_extra_capabilities(market, [(inst, "24_7")], [inst], MON_T0 + 10 * DAY_NS)
        liq_item = next(e for e in extras if e["id"] == "liquidations")
        assert liq_item["fetchKind"] == {"kind": "liquidations", "timeframe": "5m"}
        assert liq_item["sourceId"] == "coinalyze"

        # Even if caller calls market.fetch with {"kind": "liquidations"} (no timeframe), Jobs.plan routes to 5m periodic!
        jobs = Jobs(market)
        job = Job({
            "jobId": "job_1",
            "workspaceId": "ws1",
            "environment": "production",
            "start": MON_T0,
            "end": MON_T0 + DAY_NS,
            "request": {},
        })
        plan = jobs.plan(job, {"instrument": inst, "kind": {"kind": "liquidations"}})
        assert plan is not None
        assert plan.source_id == "coinalyze"
        assert plan.series.timeframe == "5m"
    finally:
        identity.close()


# ── MK-C4: aggregate_session(liquidations) never fabricates 0.0 without live/rec


def test_mk_c4_aggregate_session_liquidations_never_fabricates_zero_and_streams_real_ws(tmp_path: Path) -> None:
    market, store, identity, registry, planner, renderer = _build_env(tmp_path)
    try:
        planner._clock = now_ns
        renderer._clock = now_ns
        bn = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        okx = _make_perp("okx", "BTC/USDT:USDT", native_id="BTC-USDT-SWAP")
        identity.upsert_contracts("binance", [bn])
        identity.upsert_contracts("okx", [okx])

        cur_hour = (now_ns() // HOUR_NS) * HOUR_NS
        hist_start = cur_hour - 205 * HOUR_NS
        hist_end = cur_hour  # Covers history BEFORE current hour, NOT current hour!

        for vid, inst in (("binance", bn), ("okx", okx)):
            src = _StubSource(market, vid, coverage([], concurrency=1, rpm=None))
            registry.add(src)
            registry.entries[vid].coverage = src._cov
            # Write periodic 1h history covering [hist_start, cur_hour) ONLY (no current-hour coverage!)
            ts = np.asarray([hist_start + i * HOUR_NS for i in range(205)], dtype=np.int64)
            store.write(
                SeriesKey(inst["instrumentId"], "liquidations", "last", "continuous", "1h"),
                {
                    "time": ts,
                    "longUsd": np.full(205, 1000.0, dtype=np.float64),
                    "shortUsd": np.full(205, 500.0, dtype=np.float64),
                },
                fetched=[(hist_start, hist_end)],
                source=vid,
            )

        # Case A: No live WS streams and no recording covering current hour -> MUST emit history_only and ZERO 0.0 bars!
        async def _check_no_fake_zero() -> list[dict[str, Any]]:
            evs: list[dict[str, Any]] = []
            async for ev in crypto_aggregate.aggregate_session(
                market,
                {"coin": "BTC", "metric": "liquidations", "timeframe": "1h"},
                poll_interval_s=0.01,
            ):
                evs.append(ev)
                if len(evs) >= 3:
                    break
            return evs

        evs_a = asyncio.run(_check_no_fake_zero())
        assert evs_a[0]["type"] == "replace"
        assert evs_a[1]["type"] == "status" and evs_a[1]["state"] == "history_only"
        assert len(evs_a) == 2  # Cleanly terminated; zero fabricated 0.0 update/append items!
        m.AggregateSessionItem1.model_validate(evs_a[0])
        m.AggregateSessionItem4.model_validate(evs_a[1])

        # Case B: Both venues provide real live WS liquidation streams -> streams real summed USD!
        for vid, notional in (("binance", 12_000.0), ("okx", 8_000.0)):
            live_cov = coverage(
                [row({"venues": [vid], "marketTypes": ["swap"]}, "liquidations", [], live="realtime", granularity="tick")],
                concurrency=1,
                rpm=None,
            )
            src = _StubSource(market, vid, live_cov, supports=["history", "live"])

            async def _live(_sid, _t, _k, _n=notional):
                yield {"type": "subscribed", "mode": "live"}
                await asyncio.sleep(0.02)
                yield {
                    "type": "liquidation",
                    "time": str(now_ns()),
                    "price": "100000",
                    "size": str(_n / 100_000.0),
                    "notionalUsd": str(_n),
                    "side": "long",
                    "eventId": f"{_sid}-1",
                }
                await asyncio.sleep(5.0)

            src.live_handler = _live
            registry.entries[vid].source = src
            registry.entries[vid].descriptor = src.descriptor
            registry.entries[vid].coverage = live_cov

        async def _check_live_ws() -> list[dict[str, Any]]:
            evs: list[dict[str, Any]] = []
            it = crypto_aggregate.aggregate_session(
                market,
                {"coin": "BTC", "metric": "liquidations", "timeframe": "1h"},
                poll_interval_s=0.05,
            )
            async for ev in it:
                evs.append(ev)
                if ev["type"] == "update" and ev["row"]["longUsd"] >= 20_000.0:
                    break
                if ev["type"] == "append" and ev["columns"]["longUsd"][0] >= 20_000.0:
                    break
            await it.aclose()
            return evs

        evs_b = asyncio.run(_check_live_ws())
        assert any(e["type"] == "status" and e["state"] == "live" for e in evs_b)
        last_pt = evs_b[-1]
        if last_pt["type"] == "append":
            m.AggregateSessionItem2.model_validate(last_pt)
            assert last_pt["columns"]["longUsd"][0] == pytest.approx(20_000.0)
        else:
            m.AggregateSessionItem3.model_validate(last_pt)
            assert last_pt["row"]["longUsd"] == pytest.approx(20_000.0)
    finally:
        identity.close()


# ── MK-C5: Multi-contract intersection & zero-key Binance 30d honest window ──


def test_mk_c5_multi_contract_intersection_and_binance_30d_honest_window(tmp_path: Path) -> None:
    # Part 1: Zero-key Binance 30d honest window even when Bybit+OKX already cover 200d
    ts_200 = np.asarray([MON_T0 + i * DAY_NS for i in range(200)], dtype=np.int64)
    ts_30 = ts_200[-30:]
    venue_series = {
        "binance": {"time": ts_30, "oiUsd": np.full(30, 8_000_000_000.0), "oiCoin": np.full(30, 80_000.0), "unitPrice": 100_000.0},
        "bybit": {"time": ts_200, "oiUsd": np.full(200, 3_000_000_000.0), "oiCoin": np.full(200, 30_000.0), "unitPrice": 100_000.0},
        "okx": {"time": ts_200, "oiUsd": np.full(200, 2_000_000_000.0), "oiCoin": np.full(200, 20_000.0), "unitPrice": 100_000.0},
    }
    res = crypto_aggregate.compute_local_sum_aggregate_series(
        coin="BTC",
        metric="open_interest",
        timeframe="1d",
        start=MON_T0,
        end=MON_T0 + 200 * DAY_NS,
        venue_series=venue_series,
        allow_recent_overlap=True,
    )
    # Binance MUST be included (NOT silently dropped to label Bybit+OKX as All Venues!)
    assert res["includedVenues"] == ["binance", "bybit", "okx"]
    assert len(res["columns"]["time"]) == 30
    assert res["columns"]["oiUsd"][-1] == pytest.approx(13_000_000_000.0)
    assert res["statusText"] == "Last 30d"
    assert res["statusDetail"] and "Binance" in res["statusDetail"]
    assert res["remedy"] is not None and res["remedy"]["action"] == "platform.panels.open_target"
    m.CryptoAggregateSeriesPage.model_validate(res)

    # Part 2: Intra-venue multi-contract omission guard (primary USDT-M missing -> never treat Coin-M as 100% of Binance)
    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        bn_um = _make_perp("binance", "BTC/USDT:USDT", orientation="linear", native_id="BTCUSDT")
        bn_cm = _make_perp("binance", "BTC/USD:BTC", quote="USD", settle="BTC", orientation="inverse", contract_size="100", native_id="BTCUSD_PERP")
        identity.upsert_contracts("binance", [bn_um, bn_cm])
        src = _StubSource(market, "binance", coverage([], concurrency=1, rpm=None))
        registry.add(src)
        registry.entries["binance"].coverage = src._cov

        # Only Coin-M has stored OI; primary USDT-M is empty!
        ts_10 = np.asarray([MON_T0 + i * HOUR_NS for i in range(10)], dtype=np.int64)
        store.write(
            SeriesKey(bn_cm["instrumentId"], "open_interest", "last", "continuous", "1h"),
            {"time": ts_10, "value": np.full(10, 500.0), "valueQuote": np.full(10, 50_000_000.0)},
            fetched=[(MON_T0, MON_T0 + 10 * HOUR_NS)],
            source="binance",
        )
        loaded_missing_primary = asyncio.run(
            crypto_aggregate._load_venue_series_for_aggregate(
                market, "binance", [bn_um, bn_cm], "open_interest", "1h", MON_T0, MON_T0 + 10 * HOUR_NS, "none"
            )
        )
        assert loaded_missing_primary is None

        # Now primary USDT-M covers all 10h, while Coin-M only covers 2h -> Coin-M excluded cleanly from includedContracts!
        store.write(
            SeriesKey(bn_um["instrumentId"], "open_interest", "last", "continuous", "1h"),
            {"time": ts_10, "value": np.full(10, 10_000.0), "valueQuote": np.full(10, 1_000_000_000.0)},
            fetched=[(MON_T0, MON_T0 + 10 * HOUR_NS)],
            source="binance",
        )
        store.delete(SeriesKey(bn_cm["instrumentId"], "open_interest", "last", "continuous", "1h"))
        store.write(
            SeriesKey(bn_cm["instrumentId"], "open_interest", "last", "continuous", "1h"),
            {"time": ts_10[-2:], "value": np.full(2, 500.0), "valueQuote": np.full(2, 50_000_000.0)},
            fetched=[(MON_T0 + 8 * HOUR_NS, MON_T0 + 10 * HOUR_NS)],
            source="binance",
        )
        loaded_partial_cm = asyncio.run(
            crypto_aggregate._load_venue_series_for_aggregate(
                market, "binance", [bn_um, bn_cm], "open_interest", "1h", MON_T0, MON_T0 + 10 * HOUR_NS, "none"
            )
        )
        assert loaded_partial_cm is not None
        assert loaded_partial_cm["includedContracts"] == [bn_um["instrumentId"]]
        assert np.allclose(loaded_partial_cm["oiUsd"], 1_000_000_000.0)
    finally:
        identity.close()


# ── MK-C6: Cross-source tick liquidation dedupe & replace_spans ──────────────


def test_mk_c6_tick_liquidation_cross_source_dedupe_and_replace_spans(tmp_path: Path) -> None:
    store = SeriesStore(tmp_path)
    inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
    key = daily_store.liquidation_tick_key(inst)

    # First write: WS tick WITH eventId="ev-1"
    store.write(
        key,
        {
            "time": np.asarray([MON_T0 + 1000], dtype=np.int64),
            "price": np.asarray([95_000.0], dtype=np.float64),
            "size": np.asarray([1.5], dtype=np.float64),
            "notionalUsd": np.asarray([142_500.0], dtype=np.float64),
            "side": np.asarray(["long"], dtype=object),
            "eventId": np.asarray(["ev-1"], dtype=object),
        },
        fetched=[],
        source="binance",
    )
    # Second write: REST/Tardis tick WITHOUT eventId ("") and another with different source prefix ("tardis-1")
    store.write(
        key,
        {
            "time": np.asarray([MON_T0 + 1000, MON_T0 + 1000], dtype=np.int64),
            "price": np.asarray([95_000.0, 95_000.0], dtype=np.float64),
            "size": np.asarray([1.5, 1.5], dtype=np.float64),
            "notionalUsd": np.asarray([142_500.0, 142_500.0], dtype=np.float64),
            "side": np.asarray(["long", "long"], dtype=object),
            "eventId": np.asarray(["", "tardis-1"], dtype=object),
        },
        fetched=[],
        source="tardis",
    )
    read_back = store.read(key, MON_T0, MON_T0 + HOUR_NS)
    assert len(read_back["time"]) == 1
    assert float(read_back["notionalUsd"][0]) == pytest.approx(142_500.0)

    # Authoritative replace_spans strips stale un-fetched tick inside [MON_T0, MON_T0 + HOUR_NS)
    store.write(
        key,
        {
            "time": np.asarray([MON_T0 + 2000], dtype=np.int64),
            "price": np.asarray([95_100.0], dtype=np.float64),
            "size": np.asarray([2.0], dtype=np.float64),
            "notionalUsd": np.asarray([190_200.0], dtype=np.float64),
            "side": np.asarray(["short"], dtype=object),
            "eventId": np.asarray(["auth-1"], dtype=object),
        },
        fetched=[(MON_T0, MON_T0 + HOUR_NS)],
        source="tardis",
    )
    after_replace = store.read(key, MON_T0, MON_T0 + HOUR_NS)
    assert after_replace["time"].tolist() == [MON_T0 + 2000]


# ── MK-H1: exchange_spans flush-before-advance order ─────────────────────────


def test_mk_h1_exchange_record_loop_flushes_parquet_before_advancing_ledger(tmp_path: Path, monkeypatch) -> None:
    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        identity.upsert_contracts("binance", [inst])

        events_order: list[str] = []
        orig_write = daily_store.write_daily_liquidations
        orig_advance = daily_store.advance_exchange_span

        def _spy_write(*args, **kwargs):
            events_order.append("flush_parquet")
            return orig_write(*args, **kwargs)

        def _spy_advance(*args, **kwargs):
            events_order.append("advance_ledger")
            return orig_advance(*args, **kwargs)

        monkeypatch.setattr(daily_store, "write_daily_liquidations", _spy_write)
        monkeypatch.setattr(daily_store, "advance_exchange_span", _spy_advance)

        src = _StubSource(market, "binance", coverage([], concurrency=1, rpm=None), supports=["live"])

        async def _live_ex(_sid, _mt, _kind):
            yield {"type": "subscribed", "mode": "live"}
            yield {
                "type": "liquidation",
                "nativeId": "BTCUSDT",
                "instrumentId": inst["instrumentId"],
                "time": str(now_ns()),
                "price": "100000",
                "size": "0.5",
                "notionalUsd": "50000",
                "side": "long",
                "eventId": "ev-h1",
            }
            await asyncio.sleep(0.05)

        src.live_exchange_handler = _live_ex
        registry.add(src)
        registry.entries["binance"].coverage = src._cov

        ms = SimpleNamespace(
            market=market,
            recordings_doc=DocumentStore(tmp_path, "recordings"),
            _stats={},
            _tasks={},
            _reconnect_backoff=(0.01,),
        )
        asyncio.run(
            orderbook.exchange_record_loop(
                ms, "rec_bn", "binance", "swap_linear", "liquidations", "production", span_flush_interval_s=0.02
            )
        )
        assert "flush_parquet" in events_order
        assert "advance_ledger" in events_order
        assert events_order.index("flush_parquet") < events_order.index("advance_ledger")
    finally:
        identity.close()


# ── MK-H2: Weekly 1w Monday-UTC alignment matching calendars.period_starts ───


def test_mk_h2_weekly_alignment_matches_monday_utc_calendars() -> None:
    # 2025-01-08 is a Wednesday; Monday of that week is 2025-01-06 (MON_T0)
    wed_ns = MON_T0 + 2 * DAY_NS + 13 * HOUR_NS
    expected_mon = int(calendars.period_starts("24_7", "1w", np.asarray([wed_ns], dtype=np.int64))[0])
    assert expected_mon == MON_T0
    assert datetime.fromtimestamp(expected_mon / NS, tz=UTC).weekday() == 0

    assert liquidation_synthesis.bucket_open_of(wed_ns, "1w") == expected_mon

    opens, closes = liquidation_synthesis.bucket_grid(MON_T0, MON_T0 + 4 * 7 * DAY_NS, "1w")
    assert len(opens) == 4
    for o, c in zip(opens.tolist(), closes.tolist(), strict=True):
        assert datetime.fromtimestamp(o / NS, tz=UTC).weekday() == 0
        assert c - o == 7 * DAY_NS

    # Aggregate 1w series also aligns strictly to Monday UTC
    venue_series = {
        "binance": {
            "time": np.asarray([MON_T0 + 2 * DAY_NS, MON_T0 + 9 * DAY_NS], dtype=np.int64),
            "oiUsd": np.asarray([5_000.0, 6_000.0]),
            "oiCoin": np.asarray([50.0, 60.0]),
            "unitPrice": 100.0,
        },
        "okx": {
            "time": np.asarray([MON_T0 + 3 * DAY_NS, MON_T0 + 10 * DAY_NS], dtype=np.int64),
            "oiUsd": np.asarray([4_000.0, 5_000.0]),
            "oiCoin": np.asarray([40.0, 50.0]),
            "unitPrice": 100.0,
        },
    }
    agg_1w = crypto_aggregate.compute_local_sum_aggregate_series(
        coin="BTC",
        metric="open_interest",
        timeframe="1w",
        start=MON_T0,
        end=MON_T0 + 2 * 7 * DAY_NS,
        venue_series=venue_series,
    )
    assert [int(t_s) for t_s in agg_1w["columns"]["time"]] == [MON_T0, MON_T0 + 7 * DAY_NS]


# ── MK-H3 / MK-H4 / MK-H5 / MK-H6 / MK-H7 / MK-H8 ───────────────────────────


def test_mk_h3_cold_aggregate_refreshes_and_mk_h5_covered_spans_20k_cap() -> None:
    # MK-H3: Cold read_crypto_derivatives_aggregate triggers refresh_crypto_snapshot_if_stale("all", "swap")
    refreshed: list[tuple[str, str]] = []

    class _ColdBoard:
        def __init__(self) -> None:
            self._crypto_snapshots: dict[tuple[str, str], list[dict[str, Any]]] = {}

        async def refresh_crypto_snapshot_if_stale(self, venue: str, mtype: str = "spot", **kw) -> bool:
            refreshed.append((venue, mtype))
            self._crypto_snapshots[("binance", "swap")] = [
                {"instrumentId": None, "base": "BTC", "name": "BTC/USDT:USDT", "last": 100_000.0, "oi": 5_000_000.0, "turnover": 1_000_000.0, "funding8h": 0.01}
            ]
            return True

    fake_market = SimpleNamespace(board=_ColdBoard(), registry=None, identity=None, store=None)
    ans = asyncio.run(crypto_aggregate.read_crypto_derivatives_aggregate(fake_market, {"includeVenues": True}))
    assert refreshed == [("all", "swap")]
    assert len(ans["rows"]) == 1
    assert ans["rows"][0]["venues"][0]["venueName"] == "Binance"
    assert ans["rows"][0]["venues"][0]["symbol"] == "BTC/USDT:USDT"
    public_results.CryptoDerivativesAggregateOutput.model_validate(ans)

    # MK-H5: 1,000 fragmented coveredSpans NEVER breach 20,000-char AI budget
    frag_spans = [
        {"start": str(MON_T0 + i * 2 * HOUR_NS), "end": str(MON_T0 + (i * 2 + 1) * HOUR_NS), "unit": "ns", "bounds": "[)"}
        for i in range(1000)
    ]
    huge_payload = {
        "coin": "BTC",
        "metric": "open_interest",
        "timeframe": "1h",
        "mode": "local_sum",
        "source": "local_sum",
        "sourceLabel": "Multi-exchange sum",
        "includedVenues": ["binance", "okx"],
        "includedVenueNames": ["Binance", "OKX"],
        "excludedVenues": [],
        "warnings": [],
        "statusText": None,
        "statusDetail": None,
        "remedy": None,
        "coveredSpans": frag_spans,
        "nextBefore": None,
        "columns": {
            "time": [str(MON_T0 + i * HOUR_NS) for i in range(500)],
            "oiUsd": [1_000_000.0] * 500,
            "oiCoin": [10.0] * 500,
        },
    }
    trimmed = crypto_aggregate._trim_columns_to_budget(huge_payload, limit=None)
    assert len(orjson.dumps(trimmed)) <= crypto_aggregate.MAX_PAGE_CHARS < 20_000
    m.CryptoAggregateSeriesPage.model_validate(trimmed)


def test_mk_h4_history_only_funding_next_due_never_deadlocks(tmp_path: Path) -> None:
    market, _store, identity, _registry, _planner, _renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT")
        ser = market_data_series(MarketInstrument.from_wire(inst), "funding_rate")
        sess = AuxSession.__new__(AuxSession)
        sess.capability = "funding_rate"
        sess.last_stored = MON_T0
        sess._has_live = False
        sess.observed = asyncio.Event()  # Never set!
        sess.latest = None
        sess.series = ser
        plan = SimpleNamespace(kind="funding_rate", base=None, period=None)
        due = asyncio.run(asyncio.wait_for(sess._next_due(plan), timeout=0.5))
        assert due > MON_T0
    finally:
        identity.close()


def test_mk_h6_h7_h8_collapse_honesty_funding_alignment_and_unknown_orientation(tmp_path: Path) -> None:
    # MK-H6: 5% Coin-M covered MUST NOT mark Binance 24h covered when 95% USDT-M is uncovered;
    # and higher-OI primary contract updates basisPct/lsRatio/symbol together.
    collapsed = crypto_aggregate._collapse_entries_by_venue([
        {
            "venueId": "binance",
            "instrumentId": "cm",
            "symbol": "BTC/USD:BTC",
            "unitPrice": 100_000.0,
            "oiUsd": 50_000_000.0,
            "basisPct": 0.5,
            "lsRatio": 1.1,
            "change24hPct": 1.0,
            "liqCovered24h": True,
            "liqLong24hUsd": 100_000.0,
            "liqShort24hUsd": 50_000.0,
        },
        {
            "venueId": "binance",
            "instrumentId": "um",
            "symbol": "BTC/USDT:USDT",
            "unitPrice": 100_010.0,
            "oiUsd": 950_000_000.0,
            "basisPct": 0.02,
            "lsRatio": 1.8,
            "change24hPct": 2.5,
            "liqCovered24h": False,
            "liqLong24hUsd": 999_999.0,
            "liqShort24hUsd": 999_999.0,
        },
    ])
    assert len(collapsed) == 1
    bn = collapsed[0]
    assert bn["symbol"] == "BTC/USDT:USDT"
    assert bn["basisPct"] == pytest.approx(0.02)
    assert bn["lsRatio"] == pytest.approx(1.8)
    assert bn["change24hPct"] == pytest.approx(2.5)
    assert bn["liqCovered24h"] is False
    assert bn["liqLong24hUsd"] is None

    # MK-H7: 1d funding never carries yesterday's settlement across a missing day;
    # 1h Hyperliquid funding never forward-fills a 7h outage!
    grid_3d, closes_3d = liquidation_synthesis.bucket_grid(MON_T0, MON_T0 + 3 * DAY_NS, "1d")
    aligned_1d = crypto_aggregate._align_funding_to_grid(
        grid_3d,
        closes_3d,
        DAY_NS,
        np.asarray([MON_T0, MON_T0 + 2 * DAY_NS], dtype=np.int64),
        np.asarray([0.0001, 0.0002], dtype=np.float64),
    )
    assert np.isfinite(aligned_1d[0]) and np.isnan(aligned_1d[1]) and np.isfinite(aligned_1d[2])

    grid_8h, closes_8h = liquidation_synthesis.bucket_grid(MON_T0, MON_T0 + 8 * HOUR_NS, "1h")
    aligned_hl = crypto_aggregate._align_funding_to_grid(
        grid_8h,
        closes_8h,
        HOUR_NS,
        np.asarray([MON_T0], dtype=np.int64),
        np.asarray([0.0008], dtype=np.float64),
        intervals_h=np.asarray([1.0], dtype=np.float64),
    )
    assert np.isfinite(aligned_hl[0]) and np.isnan(aligned_hl[1:]).all()

    # MK-H8: Unknown orientation on margin-separated venue (Binance) must NOT bleed swap_linear exchange_spans!
    daily_store.advance_exchange_span(tmp_path, "binance", "swap_linear", MON_T0, MON_T0 + HOUR_NS)
    assert daily_store.read_exchange_spans(tmp_path, "binance", "swap", orientation=None) == []
    assert daily_store.read_exchange_spans(tmp_path, "binance", "swap", orientation="linear") == [(MON_T0, MON_T0 + HOUR_NS)]


# ── Live-verified Turnover Math (OKX 100x & KuCoin Inverse) ──────────────────


def test_okx_volccy24h_and_kucoin_inverse_turnover_math() -> None:
    okx_rows = CryptoBoardService._parse_venue_tickers(
        "okx",
        True,
        {
            "BTC/USDT:USDT": {
                "last": 48_366.0,
                "quoteVolume": None,
                "baseVolume": 12_139_483.0,  # Contracts (0.01 BTC each) -> 100x too big if multiplied by last!
                "info": {"volCcy24h": "121394.83"},
            },
            "BTC/USD:BTC": {
                "last": 48_325.0,
                "quoteVolume": None,
                "baseVolume": 1_815_600.0,
                "info": {"volCcy24h": "3757.05"},
            },
        },
        {
            "BTC/USDT:USDT": {"contract": True, "linear": True, "contractSize": 0.01},
            "BTC/USD:BTC": {"contract": True, "inverse": True, "contractSize": 100.0},
        },
        {},
        {},
    )
    by_sym = dict(okx_rows)
    assert by_sym["BTC/USDT:USDT"]["turnover"] == pytest.approx(121_394.83 * 48_366.0, rel=1e-4)
    assert by_sym["BTC/USD:BTC"]["turnover"] == pytest.approx(3_757.05 * 48_325.0, rel=1e-4)

    kc_rows = CryptoBoardService._parse_venue_tickers(
        "kucoin",
        True,
        {
            "BTC/USD:BTC": {
                "last": 49_453.0,
                "quoteVolume": 63.47,  # BTC (base currency), NOT USD!
                "baseVolume": 3_138_816.0,  # USD contracts ($1 each)
                "info": {},
            },
        },
        {"BTC/USD:BTC": {"contract": True, "inverse": True, "contractSize": 1.0}},
        {},
        {},
    )
    assert dict(kc_rows)["BTC/USD:BTC"]["turnover"] == pytest.approx(3_138_816.0)


# ── Bitget V3 OI / WS / REST + Coinalyze + CoinGlass + Tardis ────────────────


def test_bitget_v3_oi_ws_and_rest_pagination_fixes(tmp_path: Path) -> None:
    egress = _FakeEgress(
        json_handler=lambda sid, url, params, headers: (
            {"code": "00000", "data": [{"ts": str(MON_T0 // MS), "openInterest": "1200", "openInterestValue": "120000000"}]}
            if "open-interest-history" in url
            else {
                "code": "00000",
                "data": {
                    # Return newer events > end so max_pages exhausts BEFORE reaching [MON_T0, MON_T0 + HOUR_NS)
                    "list": [{"ts": str((MON_T0 + 5 * DAY_NS) // MS), "side": "buy", "amount": "1", "price": "100000", "symbol": "BTCUSDT"}],
                    "cursor": "next-cursor-" + str(len(egress.calls)),
                },
            }
        )
    )
    market = SimpleNamespace(root=tmp_path, egress=egress, store=SeriesStore(tmp_path), identity=None)
    src = CryptoSource(market)
    bg_lin = _make_perp("bitget", "BTC/USDT:USDT", native_id="BTCUSDT")
    bg_inv = _make_perp("bitget", "BTC/USD:BTC", quote="USD", settle="BTC", orientation="inverse", contract_size="100", native_id="BTCUSD")

    # 1. Bitget v3 OI uses lowercase category + "period" (NOT "interval")
    asyncio.run(crypto_derivatives._fetch_bitget_oi_history(src, Target(bg_lin, []), "1h", MON_T0, MON_T0 + HOUR_NS, 100))
    _sid, _url, oi_params = egress.calls[0]
    assert oi_params["category"] == "usdt-futures"
    assert oi_params["period"] == "1h"
    assert "interval" not in oi_params

    # 2. Bitget v3 WS subscribe payload & route (topic="liquidation", symbol, lowercase instType) + inverse notional
    pool = crypto_derivatives.bitget_liquidation_pool(egress)
    assert "/v3/ws/public" in pool.url
    sub_msgs = pool.subscribe_messages(["usdt-futures:BTCUSDT"])
    assert sub_msgs == [{"op": "subscribe", "args": [{"instType": "usdt-futures", "topic": "liquidation", "symbol": "BTCUSDT"}]}]

    ack_events = crypto_derivatives.bitget_liquidation_route(
        json.dumps({"event": "subscribe", "arg": {"instType": "USDT-FUTURES", "topic": "liquidation", "symbol": "btcusdt"}})
    )
    assert ack_events == [("usdt-futures:BTCUSDT", {"type": "subscribed"})]

    parsed_inv = crypto_derivatives.parse_bitget_liquidation(
        {"time": str(MON_T0 // MS), "side": "buy", "amount": "10", "price": "50000", "symbol": "BTCUSD"},
        bg_inv,
    )
    assert parsed_inv is not None
    assert parsed_inv["side"] == "long"
    assert parsed_inv["notionalUsd"] == pytest.approx(1_000.0)
    assert parsed_inv["size"] == pytest.approx(1_000.0 / 50_000.0)

    # 3. Bitget REST pagination exhaustion MUST NOT return "source_has_none"
    hist = asyncio.run(
        crypto_derivatives.fetch_bitget_liquidations_history(src, Target(bg_lin, []), MON_T0, MON_T0 + HOUR_NS, max_pages=2)
    )
    assert hist.empty_reason is None


def test_coinalyze_funding_interval_coinglass_margin_scope_and_tardis_contract_size(tmp_path: Path) -> None:
    # 1. Coinalyze: funding_rate with timeframe=None and "8h" works; 1h bars preserve settlement intervalHours=8.0 (not 1.0!)
    egress = _FakeEgress(
        json_handler=lambda sid, url, params, headers: (
            [{"code": "A", "name": "Binance"}, {"code": "V", "name": "Hyperliquid"}]
            if url.endswith("/exchanges")
            else [
                {"symbol": "BTCUSDT_PERP.A", "exchange": "A", "symbol_on_exchange": "BTCUSDT", "base_asset": "BTC", "quote_asset": "USDT", "is_perpetual": True, "margined": "STABLE"},
                {"symbol": "BTCUSD_PERP.V", "exchange": "V", "symbol_on_exchange": "BTC", "base_asset": "BTC", "quote_asset": "USD", "is_perpetual": True, "margined": "STABLE"},
            ]
            if url.endswith("/future-markets")
            else [
                {
                    "symbol": sym,
                    "history": [
                        {"t": MON_T0 // NS, "c": 0.01},
                        {"t": (MON_T0 + HOUR_NS) // NS, "c": 0.01},
                    ],
                }
                for sym in params.get("symbols", "").split(",")
                if sym
            ]
        )
    )
    reg = Registry(tmp_path)
    market = SimpleNamespace(
        root=tmp_path,
        egress=egress,
        registry=reg,
        secrets=SimpleNamespace(get=lambda *a, **k: asyncio.sleep(0, result="test-key")),
    )
    cz = coinalyze.CoinalyzeSource(market)
    cz.secret = lambda _sid, _k: asyncio.sleep(0, result="test-key")  # type: ignore[method-assign]
    reg.add(cz)
    reg.entries["coinalyze"].coverage = asyncio.run(cz.describe("coinalyze"))
    reg.entries["coinalyze"].gate.configure(2, 40)
    bn_inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")

    h_none = asyncio.run(cz.history("coinalyze", Target(bn_inst, []), "funding_rate", None, "last", MON_T0, MON_T0 + 2 * HOUR_NS))
    assert len(h_none.columns["time"]) == 2
    assert h_none.columns["intervalHours"].tolist() == pytest.approx([8.0, 8.0])  # NOT 1.0!

    h_8h = asyncio.run(cz.history("coinalyze", Target(bn_inst, []), "funding_rate", "8h", "last", MON_T0, MON_T0 + 2 * HOUR_NS))
    assert len(h_8h.columns["time"]) == 2

    # In aggregate_series, Hyperliquid (1h settlement, 0.0001 -> 0.0008 per 8h) + Binance (8h settlement, 0.0001) -> mean 0.00045
    agg_fr = asyncio.run(cz.aggregate_series("coinalyze", "BTC", "funding_rate", "1h", MON_T0, MON_T0 + 2 * HOUR_NS))
    assert agg_fr["columns"]["rate8h"][0] == pytest.approx(0.00045)

    # 2. CoinGlass: rejects non-all_perp marginScope with unsupported + exchange-specific _pair_symbol
    cg = coinglass.CoinGlassSource(market)
    with pytest.raises(MarketError) as exc_info:
        asyncio.run(cg.aggregate_series("coinglass", "BTC", "open_interest", "4h", MON_T0, MON_T0 + DAY_NS, margin_scope="linear_only"))
    assert exc_info.value.code == "unsupported"
    assert cg._pair_symbol(_make_perp("okx", "BTC/USDT:USDT", native_id="BTC-USDT-SWAP")) == "BTC-USDT"
    assert cg._pair_symbol(_make_perp("gate", "BTC/USDT:USDT", native_id="BTC_USDT")) == "BTC_USDT"
    assert cg._pair_symbol(_make_perp("bybit", "BTC/USDT:USDT", native_id="BTCUSDT")) == "BTCUSDT"

    # 3. Tardis: rejects missing contractSize on contract-amount exchanges & maps bybit/gate inverse
    assert tardis.TARDIS_EXCHANGES[("bybit", "swap", "inverse")] == "bybit"
    assert tardis.TARDIS_EXCHANGES[("gate", "swap", "inverse")] == "gate-io-futures"
    with pytest.raises(MarketError) as t_err:
        tardis._tardis_liquidation_size_notional("okex-swap", 10.0, 100_000.0, {"contractOrientation": "linear"})
    assert t_err.value.code == "invalid_input"


# ── MS-C3 & MS-H3: Screener span_hi clamping & Contract Validation ───────────


def test_ms_c3_ratio_span_hi_clamped_to_last_bar_and_instrument_id_validation(tmp_path: Path) -> None:
    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        identity.upsert_contracts("binance", [inst])
        # Write a non-crypto equity instrument via IdentityStore to test unsupported rejection
        aapl_id = identity.upsert_listings(
            "US",
            [
                {
                    "code": "AAPL",
                    "name": "Apple Inc.",
                    "assetClass": "equity",
                    "marketType": "spot",
                    "calendarId": "XNYS",
                    "currency": "USD",
                }
            ],
            source="test",
        )[0]

        # Resolve coin rejects non-crypto equity with unsupported!
        with pytest.raises(MarketError) as err:
            crypto_aggregate.resolve_coin_from_request(market, {"instrumentId": aapl_id})
        assert err.value.code == "unsupported"

        # Pydantic input models require coin or instrumentId
        with pytest.raises(ValidationError):
            public_inputs.ReadCryptoAggregateSeries(metric="open_interest", timeframe="1h")
        with pytest.raises(ValidationError):
            m.AggregateSessionParams(metric="open_interest", timeframe="1h")
        ok_in = public_inputs.ReadCryptoAggregateSeries(instrumentId=inst["instrumentId"], metric="open_interest", timeframe="1h")
        assert ok_in.instrumentId == inst["instrumentId"]

        # MS-C3: Screener fetch_missing_ratios_for_candidates clamps span_hi to last closed bar, NOT now_ns()!
        cov = coverage(
            [row({"venues": ["binance"], "marketTypes": ["swap"]}, "long_short_account_ratio", [("5m", "P30D", 500)], live="delayed")],
            concurrency=2,
            rpm=None,
        )
        src = _StubSource(market, "binance", cov)
        now_t = MON_T0 + 2 * HOUR_NS + 3 * MIN_NS  # Mid-bar (3 minutes into the 02:00-02:05 bar!)
        last_closed_bar_open = MON_T0 + 2 * HOUR_NS - 5 * MIN_NS  # 01:55 bar closes at 02:00

        async def _ratio_hist(_sid, _t, _k, _tf, _s, _e):
            return History(
                {
                    "time": np.asarray([last_closed_bar_open], dtype=np.int64),
                    "ratio": np.asarray([1.42], dtype=np.float64),
                },
                None,
            )

        src.history_handler = _ratio_hist
        registry.add(src)
        registry.entries["binance"].coverage = cov

        screener_stub = SimpleNamespace(market=market)
        fetched = asyncio.run(
            screener_snapshots.fetch_missing_ratios_for_candidates(
                screener_stub, [inst], {"long_short_account_ratio"}, now_t=now_t
            )
        )
        assert fetched[(inst["instrumentId"], "long_short_account_ratio")] == pytest.approx(1.42)
        ptr = store.pointer(SeriesKey(inst["instrumentId"], "long_short_account_ratio", "last", "continuous", "5m"))
        assert ptr is not None
        max_have_hi = max(int(s[1]) for s in ptr["spans"] if s[2] == "have")
        assert max_have_hi == last_closed_bar_open + 5 * MIN_NS
        assert max_have_hi < now_t  # Never poisoned up to now_t!
    finally:
        identity.close()


# ── XHigh Review Regressions (All 15 Findings) ───────────────────────────────


def test_xhigh_h1_bitget_v3_ws_route_without_arg_symbol() -> None:
    """H1: Bitget v3 update frames omit arg.symbol and put symbol inside each data[] item."""
    update_frame = json.dumps({
        "action": "update",
        "arg": {"instType": "usdt-futures", "topic": "liquidation"},
        "data": [
            {"symbol": "BTCUSDT", "side": "buy", "amount": "0.5", "price": "95000", "ts": str(MON_T0 // MS)},
            {"symbol": "ETHUSDT", "side": "sell", "amount": "12", "price": "3200", "ts": str(MON_T0 // MS)},
        ],
    })
    routed = crypto_derivatives.bitget_liquidation_route(update_frame)
    assert len(routed) == 2
    assert routed[0][0] == "usdt-futures:BTCUSDT"
    assert routed[0][1]["type"] == "raw_liquidation"
    assert routed[1][0] == "usdt-futures:ETHUSDT"
    assert routed[1][1]["item"]["symbol"] == "ETHUSDT"

    # Subscribe ACK without symbol falls back to "*" so WsPool routes it cleanly.
    ack_no_sym = json.dumps({"event": "subscribe", "arg": {"instType": "usdt-futures", "topic": "liquidation"}})
    assert crypto_derivatives.bitget_liquidation_route(ack_no_sym) == [("*", {"type": "subscribed"})]
    # Subscribe ACK with symbol preserves exact key.
    ack_with_sym = json.dumps(
        {"event": "subscribe", "arg": {"instType": "usdt-futures", "topic": "liquidation", "symbol": "BTCUSDT"}}
    )
    assert crypto_derivatives.bitget_liquidation_route(ack_with_sym) == [("usdt-futures:BTCUSDT", {"type": "subscribed"})]


def test_xhigh_h2_m9_coinalyze_single_oi_call_8h_funding_resample_and_venue_coverage_gate(tmp_path: Path) -> None:
    """H2 + M9: Coinalyze OI makes 1 USD call only, funding 8h resamples 4h onto 8h boundaries, and <95% venues are gated."""
    calls: list[tuple[str, dict[str, Any]]] = []
    # 20 consecutive 4h bars -> 10 consecutive 8h bars
    ts_4h = [MON_T0 + i * 4 * HOUR_NS for i in range(20)]

    async def _cz_json(_sid: str, url: str, params: dict | None = None, **_kw):
        p = dict(params or {})
        calls.append((url, p))
        if url.endswith("/exchanges"):
            return [{"name": "Binance", "code": "A"}, {"name": "Bybit", "code": "6"}, {"name": "Gate", "code": "Y"}]
        if url.endswith("/future-markets"):
            return [
                {"symbol": "BTCUSDT_PERP.A", "exchange": "A", "symbol_on_exchange": "BTCUSDT", "base_asset": "BTC", "quote_asset": "USDT", "is_perpetual": True, "margined": "STABLE"},
                {"symbol": "BTCUSD_PERP.A", "exchange": "A", "symbol_on_exchange": "BTCUSD_PERP", "base_asset": "BTC", "quote_asset": "USD", "is_perpetual": True, "margined": "COIN"},
                {"symbol": "BTCUSDT_PERP.6", "exchange": "6", "symbol_on_exchange": "BTCUSDT", "base_asset": "BTC", "quote_asset": "USDT", "is_perpetual": True, "margined": "STABLE"},
                # Gate launched late: only last 2 bars (10% coverage -> MUST be excluded to prevent step cliff!)
                {"symbol": "BTCUSDT_PERP.Y", "exchange": "Y", "symbol_on_exchange": "BTC_USDT", "base_asset": "BTC", "quote_asset": "USDT", "is_perpetual": True, "margined": "STABLE"},
            ]
        syms = str(p.get("symbols") or "").split(",")
        if url.endswith("/open-interest-history"):
            assert p.get("convert_to_usd") == "true"  # NEVER burn 2x quota with convert_to_usd="false"!
            out = []
            for s in syms:
                rows_ts = ts_4h[-2:] if s.endswith(".Y") else ts_4h
                out.append({"symbol": s, "history": [{"t": t_ns // NS, "c": 100_000_000.0} for t_ns in rows_ts]})
            return out
        if url.endswith("/funding-rate-history"):
            out = []
            for s in syms:
                rows_ts = ts_4h[-2:] if s.endswith(".Y") else ts_4h
                # Alternate 0.01% (00:00) and 0.03% (04:00) -> 8h resampled mean = 0.02% = 0.0002 decimal
                out.append({
                    "symbol": s,
                    "history": [
                        {"t": t_ns // NS, "c": 0.01 if (idx % 2 == 0) else 0.03}
                        for idx, t_ns in enumerate(rows_ts)
                    ],
                })
            return out
        return []

    reg = Registry(tmp_path)
    market = SimpleNamespace(root=tmp_path, egress=SimpleNamespace(json=_cz_json), registry=reg)
    cz = coinalyze.CoinalyzeSource(market)
    cz.secret = lambda _sid, _k: asyncio.sleep(0, result="cz-k")  # type: ignore[method-assign]
    reg.add(cz)
    reg.entries["coinalyze"].gate.configure(2, 40)

    async def _run() -> None:
        end_ns = MON_T0 + 20 * 4 * HOUR_NS
        oi = await cz.aggregate_series("coinalyze", "BTC", "open_interest", "4h", MON_T0, end_ns, "all_perp")
        assert oi["includedVenues"] == ["binance", "bybit"]
        assert any(e["venueId"] == "gate" for e in oi["excludedVenues"])
        assert oi["warnings"]
        # Constant $300M (Binance linear + Binance inverse + Bybit linear) across all 20 bars — ZERO launch-date cliff!
        assert oi["columns"]["oiUsd"] == [300_000_000.0] * 20
        assert oi["columns"]["oiCoin"] == [None] * 20
        assert sum(1 for u, _p in calls if u.endswith("/open-interest-history")) == 1

        fr_8h = await cz.aggregate_series("coinalyze", "BTC", "funding_rate", "8h", MON_T0, end_ns, "all_perp")
        assert fr_8h["includedVenues"] == ["binance", "bybit"]
        assert any(e["venueId"] == "gate" for e in fr_8h["excludedVenues"])
        out_times = [int(t_v) for t_v in fr_8h["columns"]["time"]]
        assert len(out_times) == 10
        assert all(t_i % (8 * HOUR_NS) == 0 for t_i in out_times)
        assert fr_8h["columns"]["rate8h"] == pytest.approx([0.0002] * 10)

    asyncio.run(_run())


def test_xhigh_h3_aggregate_session_anti_cliff_non_5m_oi_and_funding_equal_weight(tmp_path: Path) -> None:
    """H3: Live aggregate_session never emits 50% cliff on venue poll failure, picks venue OI tf, and protects funding weight."""
    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        bn = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        okx = _make_perp("okx", "BTC/USDT:USDT", native_id="BTC-USDT-SWAP")
        identity.upsert_contracts("binance", [bn])
        identity.upsert_contracts("okx", [okx])

        cur_hour = (now_ns() // HOUR_NS) * HOUR_NS
        hist_times = [cur_hour - i * HOUR_NS for i in range(205, -1, -1)]
        t_arr = np.asarray(hist_times, dtype=np.int64)
        for inst, oi_v in ((bn, 100_000_000.0), (okx, 100_000_000.0)):
            store.write(
                SeriesKey(inst["instrumentId"], "ohlcv", "last", "continuous", "1h"),
                {
                    "time": t_arr,
                    "close_time": t_arr + HOUR_NS,
                    "open": np.full(len(t_arr), 100_000.0),
                    "high": np.full(len(t_arr), 100_000.0),
                    "low": np.full(len(t_arr), 100_000.0),
                    "close": np.full(len(t_arr), 100_000.0),
                    "volume": np.full(len(t_arr), 10.0),
                },
                fetched=[(hist_times[0], cur_hour + HOUR_NS)],
                source=inst["venueId"],
            )
            store.write(
                SeriesKey(inst["instrumentId"], "open_interest", "last", "continuous", "1h"),
                {"time": t_arr, "value": np.full(len(t_arr), oi_v / 100_000.0), "valueQuote": np.full(len(t_arr), oi_v)},
                fetched=[(hist_times[0], cur_hour + HOUR_NS)],
                source=inst["venueId"],
            )
            store.write(
                SeriesKey(inst["instrumentId"], "funding_rate", "last", "continuous", None),
                {
                    "time": t_arr,
                    "rate": np.full(len(t_arr), 0.0001 if inst["venueId"] == "binance" else 0.0003),
                    "intervalHours": np.full(len(t_arr), 8.0),
                },
                fetched=[(hist_times[0], cur_hour + HOUR_NS)],
                source=inst["venueId"],
            )

        # Binance supports ONLY 1h OI (not 5m); OKX fails on first LIVE poll, then recovers on second live poll!
        bn_oi_tfs: list[str | None] = []
        live_phase = {"active": False, "okx_live_polls": 0}

        bn_cov = coverage(
            [
                row({"venues": ["binance"], "marketTypes": ["swap"]}, "open_interest", [("1h", "P30D", 500)], live="none"),
                row({"venues": ["binance"], "marketTypes": ["swap"]}, "funding_rate", [], live="none"),
            ],
            concurrency=2,
            rpm=None,
        )
        okx_cov = coverage(
            [
                row({"venues": ["okx"], "marketTypes": ["swap"]}, "open_interest", [("5m", "P30D", 500)], live="none"),
                row({"venues": ["okx"], "marketTypes": ["swap"]}, "funding_rate", [], live="none"),
            ],
            concurrency=2,
            rpm=None,
        )
        bn_src = _StubSource(market, "binance", bn_cov)
        okx_src = _StubSource(market, "okx", okx_cov)

        async def _bn_hist(_sid, _t, kind, tf, _s, _e):
            if kind == "open_interest":
                if live_phase["active"]:
                    bn_oi_tfs.append(tf)
                return History(
                    {"time": np.asarray([cur_hour], dtype=np.int64), "value": np.asarray([1200.0]), "valueQuote": np.asarray([120_000_000.0])},
                    None,
                )
            return History(
                {"time": np.asarray([cur_hour], dtype=np.int64), "rate": np.asarray([0.0001]), "intervalHours": np.asarray([8.0])},
                None,
            )

        async def _okx_hist(_sid, _t, kind, _tf, _s, _e):
            if kind == "open_interest":
                if live_phase["active"]:
                    live_phase["okx_live_polls"] += 1
                    if live_phase["okx_live_polls"] == 1:
                        raise MarketError("source_unavailable", "transient error", source_id="okx")
                return History(
                    {"time": np.asarray([cur_hour], dtype=np.int64), "value": np.asarray([800.0]), "valueQuote": np.asarray([80_000_000.0])},
                    None,
                )
            return History(
                {"time": np.asarray([cur_hour], dtype=np.int64), "rate": np.asarray([0.0005]), "intervalHours": np.asarray([8.0])},
                None,
            )

        bn_src.history_handler = _bn_hist
        okx_src.history_handler = _okx_hist
        registry.add(bn_src)
        registry.add(okx_src)
        registry.entries["binance"].coverage = bn_cov
        registry.entries["okx"].coverage = okx_cov

        async def _run_oi() -> None:
            it = crypto_aggregate.aggregate_session(
                market,
                {"coin": "BTC", "metric": "open_interest", "timeframe": "1h"},
                poll_interval_s=0.02,
            )
            ev1 = await anext(it)
            assert ev1["type"] == "replace"
            assert ev1["page"]["includedVenues"] == ["binance", "okx"]
            ev2 = await anext(it)
            assert ev2["type"] == "status" and ev2["state"] == "live"
            live_phase["active"] = True
            # First live poll: OKX fails -> MUST NOT emit a 50% cliff ($120M)! Second poll: both succeed -> emits $200M!
            ev3 = await asyncio.wait_for(anext(it), timeout=2.0)
            await it.aclose()
            assert live_phase["okx_live_polls"] >= 2
            assert ev3["type"] in ("append", "update")
            oi_val = ev3["columns"]["oiUsd"][0] if ev3["type"] == "append" else ev3["row"]["oiUsd"]
            assert oi_val == pytest.approx(200_000_000.0)
            # Binance was polled with its supported "1h" timeframe (never hardcoded "5m"!)
            assert "1h" in bn_oi_tfs and "5m" not in bn_oi_tfs

        asyncio.run(_run_oi())

        # Funding rate: erase OKX OI so only Binance has OI weight -> live MUST fall back to equal-weighted (0.0001 + 0.0005)/2 = 0.0003!
        store.delete(SeriesKey(okx["instrumentId"], "open_interest", "last", "continuous", "1h"))

        async def _run_fr() -> None:
            it = crypto_aggregate.aggregate_session(
                market,
                {"coin": "BTC", "metric": "funding_rate", "timeframe": "1h"},
                poll_interval_s=0.02,
            )
            ev1 = await anext(it)
            assert ev1["type"] == "replace"
            ev2 = await anext(it)
            assert ev2["type"] == "status" and ev2["state"] == "live"
            ev3 = await asyncio.wait_for(anext(it), timeout=2.0)
            await it.aclose()
            rate_val = ev3["columns"]["rate8h"][0] if ev3["type"] == "append" else ev3["row"]["rate8h"]
            assert rate_val == pytest.approx(0.0003)  # Equal-weighted mean, NOT 0.0001 (100% Binance)!

        asyncio.run(_run_fr())
    finally:
        identity.close()


def test_xhigh_h4_aux_session_late_tick_drop_and_replace_rolled_bucket_persistence(tmp_path: Path) -> None:
    """H4: AuxSession drops late ticks for closed periodic buckets and merges rolled buckets across build_replace()."""
    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        identity.upsert_contracts("binance", [inst])
        cov = coverage(
            [row({"venues": ["binance"], "marketTypes": ["swap"]}, "liquidations", [], live="realtime", granularity="tick")],
            concurrency=2,
            rpm=None,
        )
        src = _StubSource(market, "binance", cov)
        registry.add(src)
        registry.entries["binance"].coverage = cov
        model = MarketInstrument.from_wire(inst)
        series = market_data_series(model, "liquidations", timeframe="1h")
        sessions_stub = SimpleNamespace(market=market, session_idle=lambda _s: None)
        sess = AuxSession(sessions_stub, ("k",), inst, series, "production", 100, 1, "binance")
        consumer = sess.add()
        consumer.items.clear()

        # Tick in hour 0 -> forming bar at MON_T0
        sess._on_liquidations([
            {"time": str(MON_T0 + 5 * MIN_NS), "price": "100000", "size": "0.1", "notionalUsd": "10000", "side": "long", "eventId": "e1"}
        ])
        # Tick in hour 1 -> closes hour 0 (MON_T0) and starts hour 1 (MON_T0 + 1h)
        sess._on_liquidations([
            {"time": str(MON_T0 + HOUR_NS + MIN_NS), "price": "100000", "size": "0.2", "notionalUsd": "20000", "side": "short", "eventId": "e2"}
        ])
        assert sess._last_closed_bucket_open == MON_T0
        assert MON_T0 in sess._rolled_liq_buckets
        items_before = list(consumer.items)
        # Late tick belonging to ALREADY-CLOSED hour 0 -> MUST be ignored (no duplicate append, no forming overwrite!)
        sess._on_liquidations([
            {"time": str(MON_T0 + 59 * MIN_NS), "price": "100000", "size": "0.5", "notionalUsd": "50000", "side": "long", "eventId": "e-late"}
        ])
        assert list(consumer.items) == items_before
        assert sess._rolled_liq_buckets[MON_T0]["longUsd"] == "10000"

        # Now call build_replace() with NO persisted SeriesStore rows -> MUST preserve rolled closed bar MON_T0 + forming!
        page = asyncio.run(sess.build_replace())
        assert page["columns"]["time"] == [str(MON_T0)]
        assert page["columns"]["longUsd"] == ["10000"]
        assert page["forming"] is not None
        assert page["forming"]["time"] == str(MON_T0 + HOUR_NS)
    finally:
        identity.close()


def test_xhigh_h5_coverage_merges_tardis_history_with_binance_realtime_liquidations(tmp_path: Path) -> None:
    """H5: History-only Tardis (live='none') must NEVER shadow Binance (live='realtime') in read_coverage."""
    market, store, identity, registry, _planner, renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        identity.upsert_contracts("binance", [inst])

        tardis_cov = coverage(
            [row({"venues": ["binance"], "marketTypes": ["swap"]}, "liquidations", [("1m", "2020-01-01", 1000)], live="none", granularity="tick")],
            concurrency=2,
            rpm=None,
        )
        bn_cov = coverage(
            [row({"venues": ["binance"], "marketTypes": ["swap"]}, "liquidations", [], live="realtime", granularity="tick")],
            concurrency=2,
            rpm=None,
        )
        t_src = _StubSource(market, "tardis", tardis_cov, supports=["history"])
        b_src = _StubSource(market, "binance", bn_cov, supports=["history", "live"])
        registry.add(t_src)
        registry.add(b_src)
        registry.entries["tardis"].coverage = tardis_cov
        registry.entries["binance"].coverage = bn_cov

        items = renderer.coverage_items(inst, {"liquidations"})
        tick_item = next(it for it in items if it["capability"] == "liquidations" and it["timeframe"] is None)
        assert tick_item["available"]["live"] == "realtime"

        # Even after Tardis writes stored ticks to SeriesStore (pointer.source == "tardis"), live stays "realtime"!
        tkey = daily_store.liquidation_tick_key(inst)
        store.write(
            tkey,
            {
                "time": np.asarray([MON_T0], dtype=np.int64),
                "price": np.asarray([100_000.0]),
                "size": np.asarray([0.1]),
                "notionalUsd": np.asarray([10_000.0]),
                "side": np.asarray(["long"], dtype=object),
                "eventId": np.asarray(["t1"], dtype=object),
            },
            fetched=[(MON_T0, MON_T0 + HOUR_NS)],
            source="tardis",
        )
        items_after = renderer.coverage_items(inst, {"liquidations"})
        tick_after = next(it for it in items_after if it["capability"] == "liquidations" and it["timeframe"] is None)
        assert tick_after["available"]["live"] == "realtime"
    finally:
        identity.close()


def test_xhigh_m7_summarize_liquidation_24h_partial_overlap_no_double_count(tmp_path: Path) -> None:
    """M7: Partial overlap between tick coverage and periodic bars must NEVER double-count overlapping intervals."""
    market, store, identity, _registry, _planner, _renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        identity.upsert_contracts("binance", [inst])
        end_ns = MON_T0 + DAY_NS

        # Ticks cover ONLY first 30m [MON_T0, MON_T0 + 30m) with $10,000 long
        store.write(
            daily_store.liquidation_tick_key(inst),
            {
                "time": np.asarray([MON_T0 + 5 * MIN_NS], dtype=np.int64),
                "price": np.asarray([100_000.0]),
                "size": np.asarray([0.1]),
                "notionalUsd": np.asarray([10_000.0]),
                "side": np.asarray(["long"], dtype=object),
                "eventId": np.asarray(["t1"], dtype=object),
            },
            fetched=[(MON_T0, MON_T0 + 30 * MIN_NS)],
            source="binance",
        )
        # 1h periodic covers all 24h: hour 0 has $15,000 (overlapping the $10,000 ticks!), hours 1..23 have $1,000 each
        h_times = np.asarray([MON_T0 + h * HOUR_NS for h in range(24)], dtype=np.int64)
        h_long = np.asarray([15_000.0] + [1_000.0] * 23, dtype=np.float64)
        h_short = np.zeros(24, dtype=np.float64)
        store.write(
            SeriesKey(inst["instrumentId"], "liquidations", "last", "continuous", "1h"),
            {"time": h_times, "longUsd": h_long, "shortUsd": h_short},
            fetched=[(MON_T0, end_ns)],
            source="coinalyze",
        )

        # Case 1: ticks (30m) + 1h bars (24h) -> hour 0 overlaps ticks so hour 0 is skipped (ZERO double-count!)
        s1 = crypto_aggregate.summarize_liquidation_24h(market, inst, now_t=end_ns)
        assert s1["totalUsd"] == pytest.approx(33_000.0)  # $10k ticks + 23 * $1k (NOT $48k!)
        assert s1["coveredHours"] == pytest.approx(23.5)
        assert s1["covered24h"] is True

        # Case 2: add 5m bars covering hour 0 ($10k in first 30m + $5k in second 30m) -> fills the exact disjoint [30m, 60m)!
        m5_times = np.asarray([MON_T0 + i * 5 * MIN_NS for i in range(12)], dtype=np.int64)
        m5_long = np.asarray([10_000.0] + [0.0] * 5 + [5_000.0] + [0.0] * 5, dtype=np.float64)
        store.write(
            SeriesKey(inst["instrumentId"], "liquidations", "last", "continuous", "5m"),
            {"time": m5_times, "longUsd": m5_long, "shortUsd": np.zeros(12, dtype=np.float64)},
            fetched=[(MON_T0, MON_T0 + HOUR_NS)],
            source="coinalyze",
        )
        s2 = crypto_aggregate.summarize_liquidation_24h(market, inst, now_t=end_ns)
        assert s2["totalUsd"] == pytest.approx(38_000.0)  # $10k ticks + $5k disjoint 5m + $23k disjoint 1h!
        assert s2["coveredHours"] == pytest.approx(24.0)
        assert s2["coverageRatio"] == pytest.approx(1.0)
    finally:
        identity.close()


def test_xhigh_m8_monthly_liquidation_page_clip_hi_uses_full_month_close(tmp_path: Path) -> None:
    """M8: data_render.py clips 1mo periodic liquidation meta to full calendar month close, never +1ns."""
    market, store, identity, _registry, _planner, renderer = _build_env(tmp_path)
    try:
        inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        identity.upsert_contracts("binance", [inst])
        jan = int(datetime(2025, 1, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
        feb = int(datetime(2025, 2, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
        mar = int(datetime(2025, 3, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
        apr = int(datetime(2025, 4, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
        store.write(
            SeriesKey(inst["instrumentId"], "liquidations", "last", "continuous", "1mo"),
            {
                "time": np.asarray([jan, feb, mar], dtype=np.int64),
                "longUsd": np.asarray([100.0, 200.0, 300.0]),
                "shortUsd": np.asarray([50.0, 60.0, 70.0]),
            },
            fetched=[(jan, apr)],
            source="coinalyze",
        )
        series = market_data_series(MarketInstrument.from_wire(inst), "liquidations", timeframe="1mo")
        page = asyncio.run(renderer.page(inst, series, start=jan, end=apr, limit=2, fill="none"))
        assert page["columns"]["time"] == [str(jan), str(feb)]
        assert len(page["coveredSpans"]) == 1
        assert page["coveredSpans"][0]["start"] == str(jan)
        assert page["coveredSpans"][0]["end"] == str(mar)  # Full Feb close (Mar 1), NOT feb + 1ns!
    finally:
        identity.close()


def test_xhigh_m10_l13_detail_perf_binance_top_oi_inverse_guard_and_orientation_unification(tmp_path: Path) -> None:
    """M10 + L13: Detail calls _compute_global_oi_share once w/o 24h reads; refresh_binance_top_oi skips unknown inverse & rebuilds perp:all."""
    from modules.market.backend.board_services.instrument_detail import InstrumentDetailService

    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        bn_btc = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        okx_btc = _make_perp("okx", "BTC/USDT:USDT", native_id="BTC-USDT-SWAP")
        identity.upsert_contracts("binance", [bn_btc])
        identity.upsert_contracts("okx", [okx_btc])
        registry.add(_StubSource(market, "binance", coverage([], concurrency=2, rpm=None)))
        registry.add(_StubSource(market, "okx", coverage([], concurrency=2, rpm=None)))

        # 1. Unified orientation inference across daily_store & screener pre-filter
        assert daily_store.infer_contract_orientation({"symbol": "BTC/USD:BTC"}) == "inverse"
        assert daily_store.infer_contract_orientation({"nativeId": "SOLUSD_PERP"}) == "inverse"
        assert daily_store.infer_contract_orientation({"symbol": "BTC/USDT:USDT"}) == "linear"
        assert daily_store.infer_contract_orientation({"venueId": "binance", "marketType": "swap"}) is None

        # Screener exchange_spans pre-filter finds swap_linear spans even when contractOrientation is omitted on BTC/USDT:USDT
        daily_store.advance_exchange_span(tmp_path, "binance", "swap", MON_T0, MON_T0 + DAY_NS, orientation="linear")
        rec_no_orient = {**bn_btc}
        rec_no_orient.pop("contractOrientation", None)
        snap = {
            "last": np.asarray([100_000.0]),
            "funding_8h": np.asarray([np.nan]),
            "funding": np.asarray([np.nan]),
            "funding_annual": np.asarray([np.nan]),
            "oi": np.asarray([np.nan]),
            "open_interest": np.asarray([np.nan]),
            "basis_pct": np.asarray([np.nan]),
            "long_short_account_ratio": np.asarray([np.nan]),
            "top_trader_account_ratio": np.asarray([np.nan]),
            "top_trader_position_ratio": np.asarray([np.nan]),
            "taker_volume": np.asarray([np.nan]),
            "liq_total_24h_usd": np.asarray([np.nan]),
            "liq_long_24h_usd": np.asarray([np.nan]),
            "liq_short_24h_usd": np.asarray([np.nan]),
        }
        screener_snapshots._overlay_stored_crypto_derivatives(snap, [rec_no_orient], market, now_t=MON_T0 + DAY_NS)
        assert snap["liq_total_24h_usd"][0] == pytest.approx(0.0)  # Covered 24h quiet contract picked up via inferred linear orientation!

        # 2. refresh_binance_top_oi skips unknown Coin-M inverse (rec is None) & triggers _rebuild_perp_all_from_cache()
        requested_urls: list[tuple[str, str]] = []

        async def _bn_json(_sid: str, url: str, params: dict | None = None, **_kw):
            sym = str((params or {}).get("symbol") or "")
            requested_urls.append((url, sym))
            return {"symbol": sym, "openInterest": "10000"}

        market.egress = SimpleNamespace(json=_bn_json)
        market.ctx = object()

        async def _run_refresh(_key, _ttl, coro_fn, **_kw):
            await coro_fn()
            return True

        board_stub = SimpleNamespace(
            market=market,
            _source_enabled=lambda v: v in ("binance", "okx"),
            _run_refresh=_run_refresh,
            _crypto_snapshots={
                ("binance", "swap"): [
                    {"instrumentId": bn_btc["instrumentId"], "name": "BTC/USDT:USDT", "base": "BTC", "ccy": "USDT", "last": 100_000.0, "turnover": 1e9, "oi": None},
                    {"instrumentId": None, "name": "SOL/USD:SOL", "base": "SOL", "ccy": "USD", "last": 200.0, "turnover": 5e8, "oi": None},
                ],
                ("okx", "swap"): [
                    {"instrumentId": okx_btc["instrumentId"], "name": "BTC/USDT:USDT", "base": "BTC", "ccy": "USDT", "last": 100_000.0, "turnover": 5e8, "oi": 500_000_000.0},
                ],
            },
            _fetch_coingecko_bundle=lambda **_kw: asyncio.sleep(0, result={"bySymbol": {}}),
            _local_summary=lambda r: {
                "instrumentId": r["instrumentId"],
                "symbol": r["symbol"],
                "venue": r["venueId"],
                "crypto": True,
                "last": 100_000.0,
            },
        )
        market.board = board_stub
        crypto_svc = CryptoBoardService(board_stub)
        asyncio.run(crypto_svc.refresh_binance_top_oi(pace_seconds=0.0, wait=True, force=True))
        # SOL/USD:SOL (unknown Coin-M inverse with rec is None) was skipped, NOT queried on fapi!
        assert requested_urls == [(crypto_svc.binance_um_oi_url, "BTCUSDT")]
        # _rebuild_perp_all_from_cache ran automatically -> ("all", "swap") now includes Binance $1B + OKX $500M = $1.5B!
        all_rows = board_stub._crypto_snapshots.get(("all", "swap")) or []
        btc_row = next(r for r in all_rows if r["code"] == "BTC")
        assert btc_row["oiUsd"] == pytest.approx(1_500_000_000.0)

        # 3. Detail calls _compute_global_oi_share ONCE (not twice!) and passes include_24h_oi_change=False
        detail_svc = InstrumentDetailService(board_stub)
        share_calls: list[float | None] = []
        snap_flags: list[bool] = []
        orig_share = detail_svc._compute_global_oi_share
        orig_snap_fn = crypto_aggregate._snapshot_entries_from_market

        def _spy_snap(*args, **kwargs):
            snap_flags.append(bool(kwargs.get("include_24h_oi_change", True)))
            return orig_snap_fn(*args, **kwargs)

        def _spy_share(rec, oi_override=None):
            share_calls.append(oi_override)
            return orig_share(rec, oi_override)

        crypto_aggregate._snapshot_entries_from_market = _spy_snap  # type: ignore[assignment]
        detail_svc._compute_global_oi_share = _spy_share  # type: ignore[method-assign]
        detail_svc._fetch_ccxt_detail_candles = lambda *_a, **_kw: asyncio.sleep(0)  # type: ignore[method-assign]
        detail_svc._enrich_filings = lambda *_a, **_kw: asyncio.sleep(0)  # type: ignore[method-assign]
        market.research = SimpleNamespace(stored=lambda *_a, **_kw: None)
        market.intel = SimpleNamespace(store=SimpleNamespace(provider_switches=lambda _l: [], query=lambda **_kw: []))
        try:
            res = asyncio.run(detail_svc.instrument_detail({"instrumentId": bn_btc["instrumentId"]}))
            assert len(share_calls) == 1
            assert snap_flags == [False]
            assert res["instrument"]["globalOiShare"]["share"] == pytest.approx(1_000_000_000.0 / 1_500_000_000.0, rel=1e-4)
        finally:
            crypto_aggregate._snapshot_entries_from_market = orig_snap_fn  # type: ignore[assignment]
    finally:
        identity.close()


def test_xhigh_l11_l14_l15_i18n_note_decimal_text_and_gate_subsecond_pagination(tmp_path: Path) -> None:
    """L11 + L14 + L15: Localized plan/note, no scientific notation on meme coins, and Gate sub-second boundary dedupe."""
    from talyx_sdk import i18n as sdk_i18n

    from modules.market.backend.sources import official

    # L11: Coinalyze & CoinGlass note() + plan localize cleanly under zh-CN
    prev_lang = sdk_i18n.language()
    try:
        zh_file = Path(__file__).resolve().parents[3] / "modules" / "market" / "locales" / "zh-CN.json"
        sdk_i18n.configure({"zh-CN": zh_file}, "zh-CN")
        stub_mkt = SimpleNamespace(registry=Registry(tmp_path), egress=None, secrets=None)
        cz = coinalyze.CoinalyzeSource(stub_mkt)
        cg = coinglass.CoinGlassSource(stub_mkt)
        assert cz.note("coinalyze", "liquidations") == "免费 API 密钥（40 次/分钟）"
        assert "Hobbyist" in (cg.note("coinglass", "liquidations") or "")
        assert "4h" in (cg.note("coinglass", "liquidations") or "")
    finally:
        sdk_i18n.set_language(prev_lang)

    # L14: Meme-coin floats never emit scientific notation ("1e-05")
    wire_liq = official.to_wire_event({
        "type": "liquidation",
        "time": MON_T0,
        "price": 1e-5,
        "size": 2.5e-6,
        "notionalUsd": 2.5e-11,
        "side": "long",
        "eventId": "m1",
    })
    assert "e" not in wire_liq["price"].lower() and wire_liq["price"] == "0.00001"
    assert "e" not in wire_liq["size"].lower() and wire_liq["size"] == "0.0000025"

    # L15: Gate REST pagination steps to page_min_s without skipping earlier ms in that second, & subtracts 1s if stalled
    boundary_s = (MON_T0 + 500 * NS) // NS
    page_calls: list[int] = []

    async def _gate_json(_sid: str, _url: str, params: dict | None = None, **_kw):
        to_s = int((params or {})["to"])
        page_calls.append(to_s)
        if len(page_calls) == 1:
            # 99 newer rows + 1 row at boundary_s + 800ms
            rows = [
                {"id": f"p1-{i}", "time_ms": (boundary_s + 100 - i) * 1000, "contract": "BTC_USDT", "order_size": -10, "fill_price": "100000"}
                for i in range(99)
            ]
            rows.append({"id": "b-late", "time_ms": boundary_s * 1000 + 800, "contract": "BTC_USDT", "order_size": -10, "fill_price": "100000"})
            return rows
        # Page 2 queried with to=boundary_s -> returns duplicate b-late + earlier ms b-early in the SAME second!
        return [
            {"id": "b-late", "time_ms": boundary_s * 1000 + 800, "contract": "BTC_USDT", "order_size": -10, "fill_price": "100000"},
            {"id": "b-early", "time_ms": boundary_s * 1000 + 100, "contract": "BTC_USDT", "order_size": -10, "fill_price": "100000"},
        ]

    src_stub = SimpleNamespace(egress=SimpleNamespace(json=_gate_json))
    gate_inst = _make_perp("gate", "BTC/USDT:USDT", contract_size="0.0001", native_id="BTC_USDT")
    hist = asyncio.run(
        crypto_derivatives.fetch_gate_liquidations_history(src_stub, Target(gate_inst, []), MON_T0, MON_T0 + 700 * NS)
    )
    assert page_calls[1] == boundary_s  # Stepped to boundary_s (NOT boundary_s - 1!)
    eids = set(hist.columns["eventId"].tolist())
    assert "b-early" in eids  # Earlier ms row in boundary second preserved!
    assert len(hist.columns["time"]) == 101  # b-late cleanly deduplicated (99 + b-late + b-early)

    # Pydantic contract strictly validates real collision enum codes
    ok_col = public_results.CryptoAggregateCollision(
        coin="BTC", venueId="mexc", unitPrice=120000.0, refPrice=90000.0, reason="ticker_collision"
    )
    assert ok_col.reason == "ticker_collision"
    with pytest.raises(ValidationError):
        public_results.CryptoAggregateCollision(
            coin="BTC", venueId="mexc", unitPrice=120000.0, refPrice=90000.0, reason="price_mismatch"  # type: ignore[arg-type]
        )


def test_browser_acceptance_venue_names_one_sided_oi_live_tickers_and_1d_parity(tmp_path: Path) -> None:
    """Browser-acceptance defect fixes 1, 2a-2d, 4:
    - Defect 1: venue_display_name resolves canonical exchange names (not 'Crypto exchanges').
    - Defect 2a/2b: Gate contract_stats & Bitget v3/v2 OI normalized to 1-sided matching Gate position_size.
    - Defect 2c: Live board ticker OI extraction for Gate/Bitget/MEXC/KuCoin + _fetch_venue_oi ref_price.
    - Defect 2d: Cached 2d 5m OI never blocks 1d fill; stale Coin-M secondary never chops primary's latest bar.
    - Defect 4: Tokenized equity perps (SKHYNIX, SOXL) filtered cleanly without dropping real crypto coins;
      zh-CN.json uses unified 未平仓合约量 terminology.
    """
    market, store, identity, registry, _planner, _renderer = _build_env(tmp_path)
    try:
        # 1. Register real CryptoSource (descriptor["name"] == "Crypto exchanges") + Coinalyze
        crypto_src = CryptoSource(market)
        registry.add(crypto_src)
        cz_src = coinalyze.CoinalyzeSource(market)
        registry.add(cz_src)
        assert registry.entries["binance"].descriptor["name"] == "Crypto exchanges"
        expected_names = {
            "binance": "Binance",
            "okx": "OKX",
            "bybit": "Bybit",
            "gate": "Gate",
            "bitget": "Bitget",
            "htx": "HTX",
            "kucoin": "KuCoin",
            "mexc": "MEXC",
            "hyperliquid": "Hyperliquid",
            "kraken": "Kraken",
            "coinalyze": "Coinalyze",
        }
        for vid, expected in expected_names.items():
            assert crypto_aggregate.venue_display_name(market, vid) == expected

        # 2a. Gate contract_stats OI is double-sided -> halved to match 1-sided fetch_gate_live_oi (position_size)
        gate_inst = _make_perp("gate", "BTC/USDT:USDT", contract_size="0.0001", native_id="BTC_USDT")

        class _FakeGateClient:
            async def fetch_open_interest_history(self, _sym, _tf, _since, _limit, _params):
                # 2-sided contract_stats: 821,280,000 contracts * 0.0001 = 82,128 BTC, $4.0B USD
                return [
                    {
                        "timestamp": MON_T0 // MS,
                        "openInterestAmount": 821_280_000.0,
                        "openInterestValue": 4_000_000_000.0,
                    }
                ]

        async def _gate_live_json(_sid, _url, **_kw):
            # 1-sided /contracts/BTC_USDT: 410,640,000 contracts * 0.0001 = 41,064 BTC, $2.0B USD
            return {
                "name": "BTC_USDT",
                "position_size": 410_640_000,
                "quanto_multiplier": "0.0001",
                "mark_price": "48704.4613286577",
            }

        gate_src_stub = SimpleNamespace(
            client=lambda _v, _e: _FakeGateClient(),
            markets=lambda _v, _e: asyncio.sleep(0, result={}),
            _call=lambda _v, fn, *args: fn(*args),
            egress=SimpleNamespace(json=_gate_live_json),
        )
        gate_hist = asyncio.run(
            crypto_derivatives.fetch_open_interest_history(
                gate_src_stub, "gate", Target(gate_inst, []), "1d", MON_T0, MON_T0 + DAY_NS
            )
        )
        gate_live = asyncio.run(crypto_derivatives.fetch_gate_live_oi(gate_src_stub, Target(gate_inst, [])))
        assert float(gate_hist.columns["value"][0]) == pytest.approx(41_064.0)
        assert float(gate_hist.columns["valueQuote"][0]) == pytest.approx(2_000_000_000.0)
        assert float(gate_live["value"]) == pytest.approx(float(gate_hist.columns["value"][0]), rel=1e-4)
        assert float(gate_live["valueQuote"]) == pytest.approx(float(gate_hist.columns["valueQuote"][0]), rel=1e-4)

        # 2b. Bitget v3 OI prefers oneSideOpenInterest/oneSideOpenInterestValue, fallback halves 2-sided; live v2 halves size
        bg_inst = _make_perp("bitget", "BTC/USDT:USDT", contract_size="1", native_id="BTCUSDT")

        async def _bg_json(_sid, _url, **_kw):
            return {
                "code": "00000",
                "data": {
                    "list": [
                        {
                            "ts": str(MON_T0 // MS),
                            "openInterest": "37404",
                            "openInterestValue": "1810000000",
                            "oneSideOpenInterest": "18702",
                            "oneSideOpenInterestValue": "905000000",
                        },
                        {
                            "ts": str((MON_T0 + DAY_NS) // MS),
                            "openInterest": "38000",
                            "openInterestValue": "1900000000",
                        },
                    ]
                },
            }

        bg_src_stub = SimpleNamespace(egress=SimpleNamespace(json=_bg_json))
        bg_hist = asyncio.run(
            crypto_derivatives.fetch_open_interest_history(
                bg_src_stub, "bitget", Target(bg_inst, []), "1d", MON_T0, MON_T0 + 2 * DAY_NS
            )
        )
        assert bg_hist.columns["value"].tolist() == pytest.approx([18_702.0, 19_000.0])
        assert bg_hist.columns["valueQuote"].tolist() == pytest.approx([905_000_000.0, 950_000_000.0])
        bg_live_norm = crypto_derivatives.normalize_bitget_live_oi(
            {"openInterestAmount": 37_404.0, "openInterestValue": None, "info": {"size": "37404"}}
        )
        assert bg_live_norm["openInterestAmount"] == pytest.approx(18_702.0)

        # 2c. Live board ticker OI extraction (Gate, Bitget, MEXC, KuCoin) & _fetch_venue_oi ref_price (KuCoin/Hyperliquid)
        gate_rows = CryptoBoardService._parse_venue_tickers(
            "gate",
            True,
            {
                "BTC/USDT:USDT": {"last": 50_000.0, "quoteVolume": 1e9, "info": {"total_size": "800000000"}},
                "BTC/USD:BTC": {"last": 50_000.0, "quoteVolume": 2e8, "info": {"total_size": "200000000"}},
                "SKHYNIX/USDT:USDT": {"last": 150.0, "quoteVolume": 1e7, "info": {"total_size": "1000"}},
                "SOXL/USDT:USDT": {"last": 25.0, "quoteVolume": 1e7, "info": {"total_size": "1000"}},
                "DIA/USDT:USDT": {"last": 0.8, "quoteVolume": 5e6, "info": {"total_size": "1000000"}},
            },
            {
                "BTC/USDT:USDT": {"contract": True, "linear": True, "inverse": False, "contractSize": 0.0001},
                "BTC/USD:BTC": {"contract": True, "linear": False, "inverse": True, "contractSize": 1.0},
                "SKHYNIX/USDT:USDT": {"contract": True, "linear": True, "inverse": False, "contractSize": 1.0},
                "SOXL/USDT:USDT": {"contract": True, "linear": True, "inverse": False, "contractSize": 1.0},
                "DIA/USDT:USDT": {"contract": True, "linear": True, "inverse": False, "contractSize": 1.0},
            },
            {},
            {},
        )
        gate_by_sym = {sym: r for sym, r in gate_rows}
        # Gate linear: 800M * 0.0001 * 50,000 / 2 = $2.0B (1-sided)
        assert gate_by_sym["BTC/USDT:USDT"]["oi"] == pytest.approx(2_000_000_000.0)
        # Gate inverse: 200M * 1.0 / 2 = $100M (1-sided)
        assert gate_by_sym["BTC/USD:BTC"]["oi"] == pytest.approx(100_000_000.0)
        # Defect 4: Tokenized equities filtered, real crypto coin DIA preserved
        assert "SKHYNIX/USDT:USDT" not in gate_by_sym
        assert "SOXL/USDT:USDT" not in gate_by_sym
        assert "DIA/USDT:USDT" in gate_by_sym

        bitget_rows = dict(
            CryptoBoardService._parse_venue_tickers(
                "bitget",
                True,
                {
                    "BTC/USDT:USDT": {"last": 50_000.0, "quoteVolume": 1e9, "info": {"holdingAmount": "36000"}},
                    "BTC/USD:BTC": {"last": 50_000.0, "quoteVolume": 1e8, "info": {"holdingAmount": "2000000"}},
                },
                {
                    "BTC/USDT:USDT": {"contract": True, "linear": True, "inverse": False, "contractSize": 1.0},
                    "BTC/USD:BTC": {"contract": True, "linear": False, "inverse": True, "contractSize": 100.0},
                },
                {},
                {},
            )
        )
        assert bitget_rows["BTC/USDT:USDT"]["oi"] == pytest.approx(900_000_000.0)
        assert bitget_rows["BTC/USD:BTC"]["oi"] == pytest.approx(100_000_000.0)

        mexc_rows = dict(
            CryptoBoardService._parse_venue_tickers(
                "mexc",
                True,
                {"BTC/USDT:USDT": {"last": 50_000.0, "quoteVolume": 5e8, "info": {"holdVol": "80000000"}}},
                {"BTC/USDT:USDT": {"contract": True, "linear": True, "inverse": False, "contractSize": 0.0001}},
                {},
                {},
            )
        )
        assert mexc_rows["BTC/USDT:USDT"]["oi"] == pytest.approx(400_000_000.0)

        kucoin_rows = dict(
            CryptoBoardService._parse_venue_tickers(
                "kucoin",
                True,
                {"BTC/USDT:USDT": {"last": 50_000.0, "quoteVolume": 5e8, "info": {"openInterest": "8000000"}}},
                {"BTC/USDT:USDT": {"contract": True, "linear": True, "inverse": False, "contractSize": 0.001}},
                {},
                {},
            )
        )
        assert kucoin_rows["BTC/USDT:USDT"]["oi"] == pytest.approx(400_000_000.0)

        # _fetch_venue_oi uses tickers ref_price for KuCoin/Hyperliquid openInterestAmount-only records
        class _FakeKuCoinOiClient:
            has = {"fetchOpenInterests": True}

            async def fetch_open_interests(self):
                return {"BTC/USDT:USDT": {"openInterestAmount": 8_000_000.0, "openInterestValue": None}}

        board_svc = CryptoBoardService(SimpleNamespace(market=market))
        kc_oi_map = asyncio.run(
            board_svc._fetch_venue_oi(
                "kucoin",
                _FakeKuCoinOiClient(),
                {"BTC/USDT:USDT": {"linear": True, "inverse": False, "contractSize": 0.001}},
                {"BTC/USDT:USDT": {"last": 50_000.0}},
            )
        )
        assert kc_oi_map["BTC/USDT:USDT"] == pytest.approx(400_000_000.0)

        # 2d. Cached 2-day 5m OI from intraday view MUST NOT block 1d fill; stale Coin-M MUST NOT chop latest primary bar
        bn_um = _make_perp("binance", "BTC/USDT:USDT", orientation="linear", native_id="BTCUSDT")
        bn_cm = _make_perp(
            "binance", "BTC/USD:BTC", quote="USD", settle="BTC", orientation="inverse", contract_size="100", native_id="BTCUSD_PERP"
        )
        identity.upsert_contracts("binance", [bn_um, bn_cm])

        # Pre-seed ONLY 2 days of 5m OI on bn_um (simulating user opened 15m chart first)
        start_30d = MON_T0 + 10 * DAY_NS
        end_30d = MON_T0 + 40 * DAY_NS
        ts_2d_5m = np.asarray([end_30d - 2 * DAY_NS + i * 300 * NS for i in range(48)], dtype=np.int64)
        store.write(
            SeriesKey(bn_um["instrumentId"], "open_interest", "last", "continuous", "5m"),
            {"time": ts_2d_5m, "value": np.full(48, 70_000.0), "valueQuote": np.full(48, 7_000_000_000.0)},
            fetched=[(end_30d - 2 * DAY_NS, end_30d)],
            source="binance",
        )

        # Stub Binance source offering 1d OI: primary UM has all 30d; secondary CM stopped 1d early (29d, missing day 29)
        bn_1d_cov = coverage(
            [row({"venues": ["binance"], "marketTypes": ["swap"]}, "open_interest", [("1d", "P30D", 500)], live="realtime")],
            concurrency=2,
            rpm=None,
        )
        bn_stub = _StubSource(market, "binance", bn_1d_cov)

        async def _bn_1d_hist(_sid, target, _kind, _tf, _s, _e):
            if target.instrument["instrumentId"] == bn_um["instrumentId"]:
                ts_all = np.asarray([start_30d + i * DAY_NS for i in range(30)], dtype=np.int64)
                return History(
                    {"time": ts_all, "value": np.full(30, 70_000.0), "valueQuote": np.full(30, 7_000_000_000.0)},
                    None,
                )
            # Coin-M stops 1 day early (only days 0..28, missing latest day 29!)
            ts_stale = np.asarray([start_30d + i * DAY_NS for i in range(29)], dtype=np.int64)
            return History(
                {"time": ts_stale, "value": np.full(29, 8_000.0), "valueQuote": np.full(29, 800_000_000.0)},
                None,
            )

        bn_stub.history_handler = _bn_1d_hist
        registry.entries["binance"].source = bn_stub
        registry.entries["binance"].coverage = bn_1d_cov

        loaded_bn = asyncio.run(
            crypto_aggregate._load_venue_series_for_aggregate(
                market, "binance", [bn_um, bn_cm], "open_interest", "1d", start_30d, end_30d, "await"
            )
        )
        assert loaded_bn is not None
        # Got full 30 days (NOT stuck on 2-day 5m cache!), and stale Coin-M did NOT chop off day 29!
        assert len(loaded_bn["time"]) == 30
        assert int(loaded_bn["time"][-1]) == start_30d + 29 * DAY_NS
        assert loaded_bn["includedContracts"] == [bn_um["instrumentId"]]

        # Defect 4: zh-CN.json terminology consistency (zero drift to 未平合约量)
        zh_text = (Path(__file__).resolve().parents[3] / "modules" / "market" / "locales" / "zh-CN.json").read_text(encoding="utf-8")
        assert "未平合约量" not in zh_text
        assert "未平仓合约量" in zh_text

        # Reverify fixes:
        # 1) timeframe=None local OI cache (from single-venue chart) is reused when fill="none" fallback runs
        bn_none_only = _make_perp("binance", "ETH/USDT:USDT", orientation="linear", native_id="ETHUSDT")
        identity.upsert_contracts("binance", [bn_none_only])
        ts_none = np.asarray([start_30d + i * DAY_NS for i in range(25)], dtype=np.int64)
        store.write(
            SeriesKey(bn_none_only["instrumentId"], "open_interest", "last", "continuous", None),
            {"time": ts_none, "value": np.full(25, 1_000_000.0), "valueQuote": np.full(25, 2_000_000_000.0)},
            fetched=[(start_30d, start_30d + 25 * DAY_NS)],
            source="binance",
        )
        loaded_none = asyncio.run(
            crypto_aggregate._load_venue_series_for_aggregate(
                market, "binance", [bn_none_only], "open_interest", "1d", start_30d, end_30d, "none"
            )
        )
        assert loaded_none is not None
        assert len(loaded_none["time"]) == 25

        # 2) Combined excluded OI share (>20%, e.g. Gate 19% + Bitget 10% + KuCoin 8% = 37%) triggers auto-anchor
        t200 = np.asarray([MON_T0 + i * DAY_NS for i in range(200)], dtype=np.int64)
        t30 = t200[-30:]
        vs_comb = {
            "bybit": {"time": t200, "oiUsd": np.full(200, 3.7e9), "oiCoin": np.full(200, 74_000.0), "unitPrice": 50_000.0, "oiUsdWeight": 3.7e9},
            "okx": {"time": t200, "oiUsd": np.full(200, 2.2e9), "oiCoin": np.full(200, 44_000.0), "unitPrice": 50_000.0, "oiUsdWeight": 2.2e9},
            "gate": {"time": t30, "oiUsd": np.full(30, 1.85e9), "oiCoin": np.full(30, 37_000.0), "unitPrice": 50_000.0, "oiUsdWeight": 1.85e9},
            "bitget": {"time": t30, "oiUsd": np.full(30, 0.90e9), "oiCoin": np.full(30, 18_000.0), "unitPrice": 50_000.0, "oiUsdWeight": 0.90e9},
            "kucoin": {"time": t30, "oiUsd": np.full(30, 0.75e9), "oiCoin": np.full(30, 15_000.0), "unitPrice": 50_000.0, "oiUsdWeight": 0.75e9},
        }
        page_comb = crypto_aggregate.compute_local_sum_aggregate_series(
            coin="BTC",
            metric="open_interest",
            timeframe="1d",
            start=int(t200[0]),
            end=int(t200[-1]) + DAY_NS,
            venue_series=vs_comb,
            allow_recent_overlap=True,
            market=market,
        )
        assert sorted(page_comb["includedVenues"]) == ["bitget", "bybit", "gate", "kucoin", "okx"]
        assert len(page_comb["columns"]["time"]) == 30
        assert page_comb["columns"]["oiUsd"][-1] == pytest.approx(9.4e9)
        assert page_comb["statusText"] is not None

        # 3) *STOCK tokenized equity perps & unambiguous TradFi perps filtered without affecting real crypto
        from modules.market.backend.board_services.crypto_rules import is_tokenized_equity_base
        for non_crypto in ("AAPLSTOCK", "SKHYSTOCK", "NVIDIA", "ANTHROPIC", "SPX500", "USOIL", "XAU"):
            assert is_tokenized_equity_base(non_crypto) is True
        for real_crypto in ("BTC", "ETH", "SOL", "HYPE", "PEPE", "ZEC", "XAUT", "PAXG"):
            assert is_tokenized_equity_base(real_crypto) is False
    finally:
        identity.close()
