"""Wave 1 foundation tests for Milestone M4A (crypto derivatives depth).

Covers:
1. Dual-granularity ``liquidations`` storage, ``eventId`` string column, dedupe, and routing isolation.
2. Unified Market-side periodic liquidation synthesis (tick -> 100%-covered fine-to-coarse -> periodic).
3. Exchange-wide recording skeleton, single-file ``exchange_spans`` quiet-contract coverage, and v9 -> v10 migration.
4. ``WsPool`` (``ack_subscribe`` / ``allow_silent``), ``Gate`` variable batch cost & ``MeteredSource``, ``live_aux`` split.
5. Shared ``crypto_aggregate`` (multiplier/Hyperliquid-k normalization, 3+/2-venue collision guard,
   inverse/linear OI, anti-cliff >=95% gate, historical equal-weight funding fallback, 20k cap, same-source live).
6. OKX representative vertical slice (4 ratios including ``taker-volume-contract`` ``[ts, sellVol, buyVol]``
   and ``public/liquidation-orders`` contractSize/polarity normalization + WS route).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from modules.market.backend import bars, crypto_aggregate, derived, live_aux
from modules.market.backend.common import DAY_NS, NS, MarketError
from modules.market.backend.data_fill import ArchiveFetcher
from modules.market.backend.data_plan import Planner
from modules.market.backend.data_render import SeriesRenderer
from modules.market.backend.entry import upgrade_v10_recording_scope_sync
from modules.market.backend.microstructure import Microstructure
from modules.market.backend.microstructure_parts import daily_store
from modules.market.backend.models import (
    Row,
    SourceLiveItem7,
    SourceLiveParams,
)
from modules.market.backend.panel_parts.recordings import list_recordings_enriched
from modules.market.backend.routing import INTERACTIVE, Gate, Registry
from modules.market.backend.sources import crypto_derivatives, official, stream
from modules.market.backend.sources.base import (
    History,
    MeteredSource,
    Source,
    Target,
    coverage,
    row,
)
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.store import SeriesKey, SeriesStore, is_tick_series, partition_unit
from vocabulary.instruments import MarketInstrument, market_data_series

HOUR_NS = 3600 * NS
MIN_NS = 60 * NS
T0 = 1_735_689_600 * NS  # 2025-01-01T00:00:00Z


def _make_perp(
    venue: str = "okx",
    symbol: str = "BTC/USDT:USDT",
    *,
    base: str = "BTC",
    quote: str = "USDT",
    settle: str = "USDT",
    orientation: str = "linear",
    contract_size: str = "0.01",
    native_id: str = "BTC-USDT-SWAP",
    listed_from: str | None = None,
) -> dict[str, Any]:
    inst = MarketInstrument(
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="swap",
        assetClass="crypto",
        base=base,
        quote=quote,
        settle=settle,
        contractOrientation=orientation,
        contractSize=contract_size,
        calendarId="24_7",
        currency=quote,
        nativeId=native_id,
        listedFrom=listed_from,
    ).wire_dict()
    return inst


class _StubSource(Source):
    def __init__(self, market, sid: str, cov: dict, *, paid: bool = False, supports: list[str] | None = None):
        self.id = sid
        self.descriptor = {
            "name": sid,
            "sourceIds": [sid],
            "kinds": ["liquidations", "open_interest", "funding_rate"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": paid,
            "supports": supports or ["history", "live"],
        }
        super().__init__(market)
        self._cov = cov
        self.history_calls: list[tuple] = []
        self.history_handler = None
        self.agg_calls: list[tuple] = []
        self.agg_handler = None

    async def describe(self, source_id: str) -> dict:
        return self._cov

    async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
        self.history_calls.append((source_id, kind, timeframe, start, end))
        if self.history_handler is not None:
            return await self.history_handler(source_id, target, kind, timeframe, start, end)
        return History(bars.empty_for_kind(kind, timeframe=timeframe), None, "source_has_none")

    async def aggregate_series(self, source_id, coin, metric, timeframe, start, end, margin_scope):
        self.agg_calls.append((source_id, coin, metric, timeframe, start, end, margin_scope))
        if self.agg_handler is not None:
            return await self.agg_handler(source_id, coin, metric, timeframe, start, end, margin_scope)
        raise MarketError("unsupported", "not implemented", source_id=source_id)


def _mini_market(tmp_path: Path):
    store = SeriesStore(tmp_path)
    registry = Registry(tmp_path)
    market = SimpleNamespace(
        root=tmp_path,
        store=store,
        registry=registry,
        egress=None,
        identity=SimpleNamespace(
            record=lambda iid: None,
            db=lambda: None,
            external_ids=lambda iid: {},
            codes=lambda iid: [],
        ),
        sessions=None,
        source_ref=lambda sid: {"sourceId": sid, "name": sid} if sid else None,
        next_revision=lambda iid: 1,
        track_task=lambda task: None,
        public=SimpleNamespace(spelling=lambda rec: f"{rec['venueId']}:{rec['symbol']}"),
    )
    planner = Planner(market, clock=lambda: T0 + 10 * DAY_NS)
    fetcher = ArchiveFetcher(market, planner, clock=lambda: T0 + 10 * DAY_NS)
    renderer = SeriesRenderer(market, planner, fetcher, clock=lambda: T0 + 10 * DAY_NS)
    market.data = SimpleNamespace(
        planner=planner,
        fetcher=fetcher,
        renderer=renderer,
        plan=planner.plan,
        page=renderer.page,
        local_rows=renderer.local_rows,
        lock=fetcher.lock,
        target=fetcher.target,
    )
    return market, store, registry, planner, renderer


# ── 1. Dual-granularity storage, dedupe, wire & routing isolation ───────────


def test_dual_granularity_liquidations_storage_dedupe_and_isolation(tmp_path: Path) -> None:
    store = SeriesStore(tmp_path)
    inst = _make_perp()
    iid = inst["instrumentId"]

    assert is_tick_series("liquidations", None) is True
    assert is_tick_series("liquidations", "5m") is False
    assert is_tick_series("liquidations", "1d") is False
    assert partition_unit(None, "liquidations") == "day"
    assert partition_unit("1m", "liquidations") == "month"
    assert partition_unit("5m", "liquidations") == "year"
    assert partition_unit("1d", "liquidations") == "all"

    # Tick liquidations: eventId is string column, dedupes by eventId & (time, side, price, size), multi-source exempt
    tick_key = SeriesKey(iid, "liquidations", "last", "continuous", None)
    tick_cols_1 = {
        "time": np.asarray([T0 + 1000, T0 + 1000, T0 + 1000, T0 + 2000], dtype=np.int64),
        "price": np.asarray([100_000.0, 100_000.0, 100_050.0, 99_500.0], dtype=np.float64),
        "size": np.asarray([0.5, 0.5, 0.2, 1.0], dtype=np.float64),
        "notionalUsd": np.asarray([50_000.0, 50_000.0, 20_010.0, 99_500.0], dtype=np.float64),
        "side": np.asarray(["long", "long", "short", "long"], dtype=object),
        "eventId": np.asarray(["ev-1", "ev-1", "", ""], dtype=object),
    }
    store.write(tick_key, tick_cols_1, fetched=[(T0, T0 + HOUR_NS)], source="okx")

    # Second write from another source ("tardis") succeeds because tick liquidations are multi-source exempt;
    # duplicate empty-eventId row (time, side, price, size) is dropped while distinct same-ns row survives.
    tick_cols_2 = {
        "time": np.asarray([T0 + 1000, T0 + 2000, T0 + 2000], dtype=np.int64),
        "price": np.asarray([100_050.0, 99_500.0, 99_500.0], dtype=np.float64),
        "size": np.asarray([0.2, 1.0, 2.0], dtype=np.float64),
        "notionalUsd": np.asarray([20_010.0, 99_500.0, 199_000.0], dtype=np.float64),
        "side": np.asarray(["short", "long", "long"], dtype=object),
        "eventId": np.asarray(["", "", "ev-3"], dtype=object),
    }
    store.write(tick_key, tick_cols_2, fetched=[(T0, T0 + HOUR_NS)], source="tardis")
    got_ticks = store.read(tick_key, T0, T0 + HOUR_NS)
    assert len(got_ticks["time"]) == 4  # ev-1, (1000, short, 100050, 0.2), (2000, long, 99500, 1.0), ev-3
    assert set(got_ticks["eventId"].tolist()) == {"ev-1", "", "ev-3"}

    # Periodic liquidations: bar-partitioned, single-source strict, rejects NaN/negative
    per_key = SeriesKey(iid, "liquidations", "last", "continuous", "5m")
    per_cols = {
        "time": np.asarray([T0, T0 + 5 * MIN_NS], dtype=np.int64),
        "longUsd": np.asarray([12_000.0, 0.0], dtype=np.float64),
        "shortUsd": np.asarray([3_000.0, 8_500.0], dtype=np.float64),
    }
    store.write(per_key, per_cols, fetched=[(T0, T0 + 10 * MIN_NS)], source="coinalyze")
    with pytest.raises(MarketError, match="one source"):
        store.write(per_key, per_cols, fetched=[(T0, T0 + 10 * MIN_NS)], source="coinglass")

    bad_key = SeriesKey(iid, "liquidations", "last", "continuous", "1h")
    with pytest.raises(MarketError):
        store.write(
            bad_key,
            {
                "time": np.asarray([T0], dtype=np.int64),
                "longUsd": np.asarray([-1.0], dtype=np.float64),
                "shortUsd": np.asarray([0.0], dtype=np.float64),
            },
            source="coinalyze",
        )


def test_routing_granularity_isolates_tick_and_periodic_liquidation_sources(tmp_path: Path) -> None:
    market, _store, registry, _planner, _renderer = _mini_market(tmp_path)
    inst = _make_perp(venue="okx")

    tardis = _StubSource(
        market,
        "tardis",
        coverage(
            [row({"venues": ["okx"]}, "liquidations", [("1m", "2020-01-01", 1000)], live="none", granularity="tick")],
            concurrency=2,
            rpm=60,
        ),
    )
    coinalyze = _StubSource(
        market,
        "coinalyze",
        coverage(
            [
                row(
                    {"venues": ["okx"]},
                    "liquidations",
                    [("5m", "P30D", 200), ("1h", "P365D", 200), ("1d", "P1000D", 200)],
                    live="none",
                    granularity="periodic",
                )
            ],
            concurrency=2,
            rpm=40,
        ),
    )
    hobbyist = _StubSource(
        market,
        "coinglass",
        coverage(
            [
                row(
                    {"venues": ["okx"]},
                    "liquidations",
                    [("4h", "P365D", 200), ("1d", "P1000D", 200)],
                    live="none",
                    granularity="periodic",
                )
            ],
            concurrency=2,
            rpm=30,
        ),
        paid=True,
    )
    for src in (tardis, coinalyze, hobbyist):
        registry.add(src)
        registry.entries[src.id].coverage = src._cov

    # Periodic 5m query must NEVER pick Tardis (tick) or Hobbyist (4h-only)
    ranked_5m = [sid for sid, _r in registry.rank(inst, "liquidations", "5m", history=True)]
    assert ranked_5m == ["coinalyze"]

    # Periodic 1h query must exclude Hobbyist (4h does not divide 1h) and Tardis (tick)
    ranked_1h = [sid for sid, _r in registry.rank(inst, "liquidations", "1h", history=True)]
    assert ranked_1h == ["coinalyze"]

    # Periodic 4h query matches both periodic sources (never Tardis)
    ranked_4h = [sid for sid, _r in registry.rank(inst, "liquidations", "4h", history=True)]
    assert "tardis" not in ranked_4h
    assert set(ranked_4h) == {"coinalyze", "coinglass"}

    # Tick query (timeframe=None) must ONLY match Tardis (never periodic sources)
    ranked_tick = [sid for sid, _r in registry.rank(inst, "liquidations", None, history=True)]
    assert ranked_tick == ["tardis"]

    # Pydantic model validation for Row.granularity, SourceLiveParams, SourceLiveItem7, wire round-trip
    Row.model_validate(tardis._cov["rows"][0])
    SourceLiveParams.model_validate({
        "sourceId": "okx",
        "target": {"instrument": inst, "codes": [], "sourceKey": None},
        "kind": "liquidations",
    })
    wire_ev = official.to_wire_event({
        "type": "liquidation",
        "time": str(T0),
        "price": "100000",
        "size": "0.25",
        "notionalUsd": "25000",
        "side": "short",
        "eventId": "ev-9",
    })
    SourceLiveItem7.model_validate(wire_ev)
    back = official.from_wire_event(wire_ev)
    assert back == {
        "type": "liquidations",
        "rows": [{
            "time": str(T0),
            "price": "100000",
            "size": "0.25",
            "notionalUsd": "25000",
            "side": "short",
            "eventId": "ev-9",
        }],
    }


# ── 2. Unified Market-side periodic liquidation synthesis ───────────────────


def test_periodic_liquidation_synthesis_tick_rollup_and_strict_100pct_guard(tmp_path: Path) -> None:
    market, store, registry, _planner, renderer = _mini_market(tmp_path)
    inst = _make_perp(venue="okx")
    iid = inst["instrumentId"]

    coinalyze = _StubSource(
        market,
        "coinalyze",
        coverage(
            [
                row(
                    {"venues": ["okx"]},
                    "liquidations",
                    [("1h", "P365D", 200), ("1d", "P1000D", 200)],
                    live="none",
                    granularity="periodic",
                )
            ],
            concurrency=2,
            rpm=40,
        ),
    )
    registry.add(coinalyze)
    registry.entries["coinalyze"].coverage = coinalyze._cov

    # Hour 0 has 2 ticks (1 long=$10k, 1 short=$4k); hour 1 is quiet (0 ticks) but tick-covered.
    tick_key = SeriesKey(iid, "liquidations", "last", "continuous", None)
    store.write(
        tick_key,
        {
            "time": np.asarray([T0 + 10 * NS, T0 + 20 * NS], dtype=np.int64),
            "price": np.asarray([100_000.0, 100_100.0], dtype=np.float64),
            "size": np.asarray([0.1, 0.04], dtype=np.float64),
            "notionalUsd": np.asarray([10_000.0, 4_000.0], dtype=np.float64),
            "side": np.asarray(["long", "short"], dtype=object),
            "eventId": np.asarray(["a", "b"], dtype=object),
        },
        fetched=[(T0, T0 + 2 * HOUR_NS)],
        source="okx",
    )

    # Hour 2 is covered ONLY by coinalyze periodic 1h store
    per_1h_key = SeriesKey(iid, "liquidations", "last", "continuous", "1h")
    store.write(
        per_1h_key,
        {
            "time": np.asarray([T0 + 2 * HOUR_NS], dtype=np.int64),
            "longUsd": np.asarray([7_500.0], dtype=np.float64),
            "shortUsd": np.asarray([2_500.0], dtype=np.float64),
        },
        fetched=[(T0 + 2 * HOUR_NS, T0 + 3 * HOUR_NS)],
        source="coinalyze",
    )

    series_1h = market_data_series(MarketInstrument.from_wire(inst), "liquidations", timeframe="1h")
    page_1h = asyncio.run(
        renderer.page(inst, series_1h, start=T0, end=T0 + 3 * HOUR_NS, fill="await")
    )
    # Zero upstream fetch calls needed because hour 0..2 are tick-covered and hour 2..3 is stored locally
    assert len(coinalyze.history_calls) == 0
    assert page_1h["columns"]["time"] == [str(T0), str(T0 + 2 * HOUR_NS)]
    assert page_1h["columns"]["longUsd"] == ["10000", "7500"]
    assert page_1h["columns"]["shortUsd"] == ["4000", "2500"]
    assert page_1h["columns"]["count"] == ["2", None]
    assert page_1h["mixedSources"] is True
    assert len(page_1h["sourceSegments"]) == 2
    assert page_1h["sourceSegments"][0]["granularity"] == "tick"
    assert page_1h["sourceSegments"][1]["granularity"] == "periodic"
    assert page_1h["coveredSpans"] == [{"start": str(T0), "end": str(T0 + 3 * HOUR_NS), "unit": "ns", "bounds": "[)"}]
    assert page_1h["tickCoveredSpans"] == [{"start": str(T0), "end": str(T0 + 2 * HOUR_NS), "unit": "ns", "bounds": "[)"}]

    # Fine-to-coarse rollup: 18/24 1h bars MUST NOT roll up into an underestimated 1d bar!
    day1 = T0 + DAY_NS
    partial_times = np.asarray([day1 + h * HOUR_NS for h in range(18)], dtype=np.int64)
    store.write(
        per_1h_key,
        {
            "time": partial_times,
            "longUsd": np.full(18, 1000.0, dtype=np.float64),
            "shortUsd": np.full(18, 500.0, dtype=np.float64),
        },
        fetched=[(day1, day1 + 18 * HOUR_NS)],
        source="coinalyze",
    )
    series_1d = market_data_series(MarketInstrument.from_wire(inst), "liquidations", timeframe="1d")
    page_partial_1d = asyncio.run(
        renderer.page(inst, series_1d, start=day1, end=day1 + DAY_NS, fill="none")
    )
    assert page_partial_1d["columns"]["time"] == []
    assert page_partial_1d["coveredSpans"] == []

    # Completing the remaining 6/24 1h bars unlocks 100%-covered 1d rollup with ZERO upstream API calls!
    rest_times = np.asarray([day1 + h * HOUR_NS for h in range(18, 24)], dtype=np.int64)
    store.write(
        per_1h_key,
        {
            "time": rest_times,
            "longUsd": np.full(6, 1000.0, dtype=np.float64),
            "shortUsd": np.full(6, 500.0, dtype=np.float64),
        },
        fetched=[(day1 + 18 * HOUR_NS, day1 + DAY_NS)],
        source="coinalyze",
    )
    page_full_1d = asyncio.run(
        renderer.page(inst, series_1d, start=day1, end=day1 + DAY_NS, fill="await")
    )
    assert len(coinalyze.history_calls) == 0
    assert page_full_1d["columns"]["time"] == [str(day1)]
    assert page_full_1d["columns"]["longUsd"] == ["24000"]
    assert page_full_1d["columns"]["shortUsd"] == ["12000"]
    assert page_full_1d["columns"]["count"] == [None]
    assert page_full_1d["coveredSpans"] == [{"start": str(day1), "end": str(day1 + DAY_NS), "unit": "ns", "bounds": "[)"}]
    assert page_full_1d["tickCoveredSpans"] == []


# ── 3. Exchange-wide recording, exchange_spans & v9 -> v10 migration ────────


def test_exchange_spans_quiet_contract_coverage_and_v10_migration(tmp_path: Path) -> None:
    market, store, _registry, _planner, renderer = _mini_market(tmp_path)
    # Contract listed 30 minutes AFTER exchange recording started
    listed_at = T0 + 30 * MIN_NS
    quiet_inst = _make_perp(venue="okx", symbol="QUIET/USDT:USDT", base="QUIET", native_id="QUIET-USDT-SWAP", listed_from=str(listed_at))

    # Advance single-file exchange span ledger [T0, T0 + 3h) without touching any contract pointer.json
    daily_store.advance_exchange_span(tmp_path, "okx", "swap", T0, T0 + 3 * HOUR_NS)
    assert store.pointer(daily_store.liquidation_tick_key(quiet_inst)) is None
    assert daily_store.exchange_spans_path(tmp_path, "okx", "swap").is_file()

    # Quiet contract's tickCoveredSpans is clipped below to listedFrom!
    spans = daily_store.tick_covered_spans(market, quiet_inst)
    assert spans == [(listed_at, T0 + 3 * HOUR_NS)]

    # Periodic 1h read on quiet contract returns 0 rows, with hours 1..3 (full bars after listed_at) covered!
    series_1h = market_data_series(MarketInstrument.from_wire(quiet_inst), "liquidations", timeframe="1h")
    page = asyncio.run(renderer.page(quiet_inst, series_1h, start=T0, end=T0 + 3 * HOUR_NS, fill="none"))
    assert page["columns"]["time"] == []
    assert page["coveredSpans"] == [{"start": str(T0 + HOUR_NS), "end": str(T0 + 3 * HOUR_NS), "unit": "ns", "bounds": "[)"}]
    assert page["tickCoveredSpans"] == [{"start": str(listed_at), "end": str(T0 + 3 * HOUR_NS), "unit": "ns", "bounds": "[)"}]

    # v9 -> v10 idempotent migration adds scope="instrument" to legacy recordings/*.json, ignores exchange_spans/
    rec_dir = tmp_path / "recordings"
    rec_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = rec_dir / "vi1_abc__trades.json"
    legacy_doc = {"id": "vi1_abc__trades", "instrumentId": "vi1_abc", "kind": "trades", "rows": 42}
    legacy_path.write_text(json.dumps(legacy_doc), encoding="utf-8")

    first_run = upgrade_v10_recording_scope_sync(tmp_path)
    assert first_run == {"updated": 1, "skipped": 0}
    migrated = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert migrated["scope"] == "instrument"
    assert migrated["rows"] == 42

    second_run = upgrade_v10_recording_scope_sync(tmp_path)
    assert second_run == {"updated": 0, "skipped": 1}

    # Connection-liveness stall semantics for liquidations (no 120s quiet false-alarm!)
    ms = Microstructure(market)
    market.microstructure = ms
    rec_id = "venue__okx__swap__liquidations"
    ms.recordings_doc.write(
        rec_id,
        {
            "id": rec_id,
            "scope": "exchange",
            "instrumentId": None,
            "venue": "okx",
            "marketType": "swap",
            "kind": "liquidations",
            "createdAt": "2025-01-01T00:00:00Z",
            "rows": 0,
            "lastAt": None,
        },
    )
    fake_running = SimpleNamespace(done=lambda: False)
    ms._tasks[rec_id] = fake_running  # type: ignore[assignment]
    ms._stats[rec_id] = {"rows": 0, "connected": True, "error": None}
    enriched = list_recordings_enriched(market, now=T0 + 3600 * NS)  # 1 hour of zero events
    by_id = {item["id"]: item for item in enriched}
    assert set(by_id) == {rec_id, "vi1_abc__trades"}
    assert by_id["vi1_abc__trades"]["scope"] == "instrument"
    assert by_id[rec_id]["scope"] == "exchange"
    assert by_id[rec_id]["stalled"] is False
    # Disconnected -> stalled True
    ms._stats[rec_id]["connected"] = False
    enriched_down = {item["id"]: item for item in list_recordings_enriched(market, now=T0 + 3600 * NS)}
    assert enriched_down[rec_id]["stalled"] is True


# ── 4. WsPool ack_subscribe/allow_silent, Gate batch cost & live_aux split ──


def test_wspool_ack_subscribe_and_allow_silent() -> None:
    class _FakeMsg:
        def __init__(self, data: str, kind: str = "TEXT"):
            self.data = data
            self.type = SimpleNamespace(name=kind)

    class _FakeWs:
        def __init__(self):
            self.sent: list[str] = []
            self.incoming: asyncio.Queue = asyncio.Queue()
            self.closed = False

        async def send_str(self, msg: str) -> None:
            self.sent.append(msg)

        async def receive(self):
            return await self.incoming.get()

        async def close(self) -> None:
            self.closed = True
            self.incoming.put_nowait(_FakeMsg("", "CLOSED"))

    sockets: list[_FakeWs] = []

    class _FakeEgress:
        async def websocket(self, source_id: str, url: str, heartbeat: float = 6.0):
            ws = _FakeWs()
            sockets.append(ws)
            return ws

    async def _run() -> None:
        pool = stream.WsPool(
            _FakeEgress(),
            "okx",
            "wss://ws.okx.com/ws/v5/public",
            route=crypto_derivatives.okx_liquidation_route,
            subscribe=lambda keys: [{"op": "subscribe", "args": [{"channel": "liquidation-orders", "instType": "SWAP"}]}],
            unsubscribe=lambda keys: [],
            heartbeat=0.05,
            ack_subscribe=True,
            allow_silent=True,
        )
        q = await pool.subscribe("liquidation-orders:SWAP")
        assert len(sockets) == 1
        # Send OKX subscribe ACK frame (no liquidation data yet)
        sockets[0].incoming.put_nowait(
            _FakeMsg(json.dumps({"event": "subscribe", "arg": {"channel": "liquidation-orders", "instType": "SWAP"}}))
        )
        ev = await asyncio.wait_for(q.get(), timeout=1.0)
        assert ev == {"type": "subscribed", "mode": "live"}
        # first_message must be set immediately so 24h rotation does not stall!
        assert pool.connections[0].first_message.is_set() is True

        # Stay silent for > 3x heartbeat (0.15s > 0.05s): allow_silent must NOT kill/reconnect!
        await asyncio.sleep(0.15)
        assert q.empty() is True
        assert pool.opened_connections == 1
        await pool.close()

    asyncio.run(_run())


def test_gate_variable_batch_cost_and_metered_source(tmp_path: Path) -> None:
    async def _run() -> None:
        gate = Gate(concurrency=4, rpm=40)
        await gate.acquire(INTERACTIVE, cost=20)
        gate.release()
        await gate.acquire(INTERACTIVE, cost=20)
        gate.release()
        assert len(gate.sent) == 40

        # Next request must wait because all 40 tokens in the current minute are spent
        waiting_task = asyncio.create_task(gate.acquire(INTERACTIVE, cost=1))
        await asyncio.sleep(0.03)
        assert not waiting_task.done()
        waiting_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting_task

        # MeteredSource.request(..., cost=15) charges 15 tokens on the source's gate
        registry = Registry(tmp_path)
        market = SimpleNamespace(registry=registry, egress=None)

        class _BatchSource(MeteredSource):
            id = "coinalyze"
            default_rpm = 40
            descriptor = {
                "name": "Coinalyze",
                "sourceIds": ["coinalyze"],
                "kinds": ["liquidations"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["history"],
            }

        src = _BatchSource(market)
        registry.add(src)
        registry.entries["coinalyze"].gate.configure(2, 40)

        async def _fake_send(sid, url, **opts):
            return {"ok": True}

        ans = await src.request(_fake_send, "https://api.coinalyze.net/v1/liquidation-history", cost=15)
        assert ans == {"ok": True}
        assert len(registry.entries["coinalyze"].gate.sent) == 15

    asyncio.run(_run())


def test_live_aux_splits_free_native_live_from_paid_history_source(tmp_path: Path) -> None:
    market, _store, registry, _planner, _renderer = _mini_market(tmp_path)
    inst = _make_perp(venue="okx")

    okx_src = _StubSource(
        market,
        "okx",
        coverage(
            [row({"venues": ["okx"]}, "liquidations", [("1m", "P7D", 100)], live="realtime", granularity="tick")],
            concurrency=2,
            rpm=None,
        ),
        paid=False,
        supports=["history", "live"],
    )
    coinglass_src = _StubSource(
        market,
        "coinglass",
        coverage(
            [
                row(
                    {"venues": ["okx"]},
                    "liquidations",
                    [("1h", "P365D", 200)],
                    live="none",
                    granularity="periodic",
                )
            ],
            concurrency=2,
            rpm=30,
        ),
        paid=True,
        supports=["history"],
    )
    for src in (okx_src, coinglass_src):
        registry.add(src)
        registry.entries[src.id].coverage = src._cov

    series_1h = market_data_series(MarketInstrument.from_wire(inst), "liquidations", timeframe="1h")
    live_sid = live_aux.live_source_for(market, inst, "liquidations", series=series_1h)
    hist_plan = market.data.plan(inst, series_1h, None)

    assert live_sid == "okx"
    assert hist_plan.source_id == "coinglass"


# ── 5. Shared crypto_aggregate invariants ───────────────────────────────────


def test_crypto_aggregate_normalization_collision_oi_anti_cliff_funding_and_cap(tmp_path: Path) -> None:
    # Multiplier prefixes, XBT -> BTC, Hyperliquid lowercase k without touching KAS/KAVA/KSM/KNC
    assert crypto_aggregate.normalize_coin_and_scale("1000PEPE") == ("PEPE", 1000.0)
    assert crypto_aggregate.normalize_coin_and_scale("1000000MOG") == ("MOG", 1_000_000.0)
    assert crypto_aggregate.normalize_coin_and_scale("100000AIDOGE") == ("AIDOGE", 100_000.0)
    assert crypto_aggregate.normalize_coin_and_scale("10000SATS") == ("SATS", 10_000.0)
    assert crypto_aggregate.normalize_coin_and_scale("100BONK") == ("BONK", 100.0)
    assert crypto_aggregate.normalize_coin_and_scale("1MPEPE") == ("PEPE", 1_000_000.0)
    assert crypto_aggregate.normalize_coin_and_scale("XBT") == ("BTC", 1.0)
    assert crypto_aggregate.normalize_coin_and_scale("KPEPE", venue_id="hyperliquid", native_id="kPEPE") == ("PEPE", 1000.0)
    for safe_ticker in ("KAS", "KAVA", "KSM", "KNC"):
        assert crypto_aggregate.normalize_coin_and_scale(safe_ticker, venue_id="hyperliquid", native_id=safe_ticker) == (safe_ticker, 1.0)
    assert derived.strip_multiplier_prefix("100000AIDOGE") == "AIDOGE"
    assert derived.strip_multiplier_prefix("100BONK") == "BONK"

    # Binance Coin-M inverse OI: amount * contractSize = USD, openInterestValue = BTC
    cm_inst = _make_perp(
        venue="binance",
        symbol="BTC/USD:BTC",
        quote="USD",
        settle="BTC",
        orientation="inverse",
        contract_size="100",
        native_id="BTCUSD_PERP",
    )
    oi_usd, oi_coin = crypto_aggregate.oi_usd_and_coin(cm_inst, oi_amount=5000.0, oi_value=5.0, ref_price=100_000.0)
    assert oi_usd == pytest.approx(500_000.0)
    assert oi_coin == pytest.approx(5.0)

    # 3+ venue OI-weighted median collision guard
    kept3, ref3, col3 = crypto_aggregate.resolve_price_collisions(
        "FAKE",
        [
            {"venueId": "binance", "unitPrice": 1.00, "oiUsd": 50_000_000.0},
            {"venueId": "okx", "unitPrice": 1.01, "oiUsd": 30_000_000.0},
            {"venueId": "mexc", "unitPrice": 5.00, "oiUsd": 2_000_000.0},
        ],
    )
    assert [e["venueId"] for e in kept3] == ["binance", "okx"]
    assert ref3 == pytest.approx(1.00)
    assert len(col3) == 1 and col3[0]["venueId"] == "mexc" and col3[0]["reason"] == "ticker_collision"

    # 2-venue disagreement > 15% WITH CoinGecko tie-breaker
    kept2_cg, ref2_cg, col2_cg = crypto_aggregate.resolve_price_collisions(
        "NEIRO",
        [
            {"venueId": "binance", "unitPrice": 0.0010, "oiUsd": 20_000_000.0},
            {"venueId": "gate", "unitPrice": 0.1000, "oiUsd": 5_000_000.0},
        ],
        coingecko_price=0.00102,
    )
    assert [e["venueId"] for e in kept2_cg] == ["binance"]
    assert ref2_cg == pytest.approx(0.0010)
    assert len(col2_cg) == 1 and col2_cg[0]["venueId"] == "gate"

    # 2-venue disagreement > 15% WITHOUT CoinGecko tie-breaker -> refuse both
    kept2_no_cg, ref2_no_cg, col2_no_cg = crypto_aggregate.resolve_price_collisions(
        "NEIRO",
        [
            {"venueId": "binance", "unitPrice": 0.0010, "oiUsd": 20_000_000.0},
            {"venueId": "gate", "unitPrice": 0.1000, "oiUsd": 5_000_000.0},
        ],
        coingecko_price=None,
    )
    assert kept2_no_cg == []
    assert ref2_no_cg is None
    assert len(col2_no_cg) == 2
    assert all(c["reason"] == "ticker_collision_no_reference" for c in col2_no_cg)

    # Anti-cliff >= 95% fixed-venue-set local_sum for OI
    n_bars = 20
    grid_t = np.asarray([T0 + i * HOUR_NS for i in range(n_bars)], dtype=np.int64)
    agg_oi = crypto_aggregate.compute_local_sum_aggregate_series(
        coin="BTC",
        metric="open_interest",
        timeframe="1h",
        start=T0,
        end=T0 + n_bars * HOUR_NS,
        venue_series={
            "binance": {"time": grid_t, "oiUsd": np.full(n_bars, 100.0), "oiCoin": np.full(n_bars, 1.0)},
            "okx": {"time": grid_t, "oiUsd": np.full(n_bars, 50.0), "oiCoin": np.full(n_bars, 0.5)},
            # Only 10/20 bars (50% < 95%) -> excluded so no artificial cliff at bar 10!
            "bybit": {"time": grid_t[10:], "oiUsd": np.full(10, 80.0), "oiCoin": np.full(10, 0.8)},
        },
    )
    assert agg_oi["includedVenues"] == ["binance", "okx"]
    assert any(e["venueId"] == "bybit" for e in agg_oi["excludedVenues"])
    assert len(agg_oi["columns"]["oiUsd"]) == n_bars
    assert all(v == 150.0 for v in agg_oi["columns"]["oiUsd"])

    # Historical equal-weighted funding fallback when OI coverage < 2 venues
    agg_fr = crypto_aggregate.compute_local_sum_aggregate_series(
        coin="BTC",
        metric="funding_rate",
        timeframe="1h",
        start=T0,
        end=T0 + n_bars * HOUR_NS,
        venue_series={
            "binance": {"time": grid_t, "rate8h": np.full(n_bars, 0.0001)},
            "okx": {"time": grid_t, "rate8h": np.full(n_bars, 0.0003)},
        },
    )
    assert agg_fr["includedVenues"] == ["binance", "okx"]
    assert len(agg_fr["warnings"]) >= 1
    assert agg_fr["columns"]["rate8h"][0] == pytest.approx(0.0002)

    # Snapshot aggregate < 20,000 char cap & includeVenues <= 15 limit + decimal funding + highest-OI defaultInstrumentId
    many_entries: list[dict[str, Any]] = []
    for idx in range(40):
        coin_name = f"COIN{idx:02d}"
        for v_i, vid in enumerate(("binance", "okx", "bybit", "gate", "bitget")):
            many_entries.append({
                "coin": coin_name,
                "venueId": vid,
                "instrumentId": f"vi1_{idx:02d}_{vid}",
                "unitPrice": 100.0 + idx,
                "oiUsd": (10_000_000.0 - idx * 100_000.0) * (2.0 if vid == "okx" else 1.0),
                "turnover24hUsd": 50_000_000.0,
                "funding8h": 0.0001 * (v_i + 1),
            })
    page_no_venues = crypto_aggregate.compute_crypto_derivatives_aggregate(many_entries, include_venues=False, limit=50)
    assert len(json.dumps(page_no_venues)) < 20_000
    assert page_no_venues["rows"][0]["defaultInstrumentId"] == "vi1_00_okx"  # highest OI
    assert page_no_venues["rows"][0]["funding8h"] < 0.001  # decimal, NOT percent!

    page_with_venues = crypto_aggregate.compute_crypto_derivatives_aggregate(many_entries, include_venues=True, limit=50)
    assert len(page_with_venues["rows"]) <= 15
    assert len(json.dumps(page_with_venues)) < 20_000
    assert page_with_venues["nextCursor"] is not None

    # Same-source live invariant in aggregate_session: provider_aggregate polls ONLY the provider
    market, _store, registry, _planner, _renderer = _mini_market(tmp_path)
    cg_provider = _StubSource(
        market,
        "coinglass",
        coverage([], concurrency=2, rpm=30),
        paid=True,
    )

    async def _fake_agg(source_id, coin, metric, timeframe, start, end, margin_scope):
        return {
            "includedVenues": ["binance", "okx", "bybit", "deribit", "bitmex"],
            "excludedVenues": [],
            "warnings": [],
            "coveredSpans": [{"start": str(start), "end": str(end), "unit": "ns", "bounds": "[)"}],
            "columns": {"time": [str(T0)], "oiUsd": [999_000_000.0], "oiCoin": [9990.0]},
        }

    cg_provider.agg_handler = _fake_agg
    registry.add(cg_provider)
    registry.entries["coinglass"].coverage = cg_provider._cov

    async def _check_session() -> None:
        stream_it = crypto_aggregate.aggregate_session(
            market,
            {"coin": "BTC", "metric": "open_interest", "timeframe": "1h", "marginScope": "all_perp"},
            poll_interval_s=0.01,
        )
        items = []
        async for ev in stream_it:
            items.append(ev)
            if len(items) == 3:
                break
        await stream_it.aclose()
        assert items[0]["type"] == "replace"
        assert items[0]["page"]["mode"] == "provider_aggregate"
        assert items[0]["page"]["source"] == "coinglass"
        assert items[1]["type"] == "status" and items[1]["state"] == "live"
        assert items[2]["type"] == "update"
        assert len(cg_provider.agg_calls) >= 2  # both replace AND live update polled the exact same provider!

    asyncio.run(_check_session())


# ── 6. OKX representative vertical slice ────────────────────────────────────


def test_okx_four_ratios_and_liquidation_orders_vertical_slice(tmp_path: Path) -> None:
    # OKX taker-volume-contract strictly [ts, sellVol, buyVol] -> ratio = buyVol / sellVol
    parsed_taker = crypto_derivatives.parse_okx_ratio_rows(
        "taker_volume",
        [["1735689600000", "100", "300"], ["1735689900000", "200", "100"]],
    )
    assert parsed_taker["ratio"].tolist() == pytest.approx([3.0, 0.5])

    # OKX liquidation detail polarity & contractSize conversion (linear BTC-USDT-SWAP 0.01 BTC/contract)
    lin_inst = _make_perp(venue="okx", symbol="BTC/USDT:USDT", contract_size="0.01", orientation="linear", native_id="BTC-USDT-SWAP")
    d_short = crypto_derivatives.parse_okx_liquidation_detail(
        {"ts": "1735689600000", "bkPx": "100000", "sz": "25", "posSide": "short", "side": "buy"},
        lin_inst,
    )
    assert d_short is not None
    assert d_short["side"] == "short"
    assert d_short["size"] == pytest.approx(0.25)
    assert d_short["notionalUsd"] == pytest.approx(25_000.0)

    # Single-direction net mode falls back to order side: sell -> long liquidated, buy -> short liquidated
    d_net_long = crypto_derivatives.parse_okx_liquidation_detail(
        {"ts": "1735689600000", "bkPx": "100000", "sz": "10", "posSide": "net", "side": "sell"},
        lin_inst,
    )
    assert d_net_long is not None and d_net_long["side"] == "long"

    # Inverse BTC-USD-SWAP: contractSize=100 USD -> notionalUsd = sz * 100, size = notionalUsd / bkPx
    inv_inst = _make_perp(
        venue="okx", symbol="BTC/USD:BTC", quote="USD", settle="BTC",
        contract_size="100", orientation="inverse", native_id="BTC-USD-SWAP",
    )
    d_inv = crypto_derivatives.parse_okx_liquidation_detail(
        {"ts": "1735689600000", "bkPx": "100000", "sz": "50", "posSide": "long", "side": "sell"},
        inv_inst,
    )
    assert d_inv is not None
    assert d_inv["notionalUsd"] == pytest.approx(5_000.0)
    assert d_inv["size"] == pytest.approx(0.05)

    # End-to-end OKX CryptoSource describe + REST history for taker_volume & liquidations
    captured_urls: list[tuple[str, dict]] = []

    class _FakeEgress:
        async def json(self, source_id: str, url: str, params=None, timeout=30):
            captured_urls.append((url, dict(params or {})))
            if "taker-volume-contract" in url:
                return {"code": "0", "data": [[str(T0 // 1_000_000), "100", "300"]]}
            if "liquidation-orders" in url:
                return {
                    "code": "0",
                    "data": [{
                        "instId": "BTC-USDT-SWAP",
                        "details": [
                            {"ts": str(T0 // 1_000_000), "bkPx": "100000", "sz": "25", "posSide": "short", "side": "buy"},
                        ],
                    }],
                }
            return {"code": "0", "data": []}

    fake_market = SimpleNamespace(root=tmp_path, egress=_FakeEgress())
    src = CryptoSource(fake_market)

    async def _run_okx() -> None:
        cov = await src.describe("okx")
        kinds_declared = {r["kind"]: r for r in cov["rows"]}
        assert "liquidations" in kinds_declared
        assert kinds_declared["liquidations"]["granularity"] == "tick"
        assert kinds_declared["liquidations"]["live"] == "realtime"
        for ratio_k in (
            "long_short_account_ratio",
            "top_trader_account_ratio",
            "top_trader_position_ratio",
            "taker_volume",
        ):
            assert ratio_k in kinds_declared

        target = Target(lin_inst, [])
        h_ratio = await src.history("okx", target, "taker_volume", "5m", "last", T0, T0 + 10 * MIN_NS)
        assert h_ratio.columns["ratio"].tolist() == pytest.approx([3.0])

        h_liq = await src.history("okx", target, "liquidations", None, "last", T0, T0 + 10 * MIN_NS)
        assert h_liq.columns["side"].tolist() == ["short"]
        assert h_liq.columns["notionalUsd"].tolist() == pytest.approx([25_000.0])

    asyncio.run(_run_okx())


# ── 7. Gate 1 P0 & P1 Regression Tests ──────────────────────────────────────


def test_silent_recording_loops_survive_span_flush_timeout_without_killing_stream(tmp_path: Path) -> None:
    """P0 #1: Both exchange_record_loop and _drain_recording_stream must survive >timeout silence and keep receiving."""
    from modules.market.backend.identity import IdentityStore
    from modules.market.backend.microstructure_parts import orderbook

    market, store, registry, _planner, _renderer = _mini_market(tmp_path)
    identity = IdentityStore(tmp_path / "identity.sqlite")
    inst = _make_perp(venue="okx", symbol="BTC/USDT:USDT", native_id="BTC-USDT-SWAP")
    identity.upsert_contracts("okx", [inst])
    market.identity = identity
    ms = Microstructure(market)
    market.microstructure = ms

    ex_closed_early = False
    inst_closed_early = False
    event_ts = T0 + 120 * NS

    class _SilentThenActiveSource(Source):
        id = "okx"
        descriptor = {
            "name": "OKX",
            "sourceIds": ["okx"],
            "kinds": ["liquidations"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": ["live"],
        }

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"venues": ["okx"], "marketTypes": ["swap"]}, "liquidations", live="realtime", granularity="tick")],
                concurrency=2,
                rpm=None,
            )

        async def live(self, source_id, target, kind, timeframe=None, price_basis="last", depth=None):
            nonlocal inst_closed_early
            try:
                yield {"type": "subscribed", "mode": "live"}
                # Stay silent longer than 2x flush timeout (0.03s)
                await asyncio.sleep(0.09)
                yield {
                    "type": "liquidation",
                    "time": str(event_ts),
                    "price": "100000",
                    "size": "0.1",
                    "notionalUsd": "10000",
                    "side": "long",
                    "eventId": "inst-after-silence",
                }
            except asyncio.CancelledError:
                inst_closed_early = True
                raise

        async def live_exchange(self, source_id: str, market_type: str, kind: str):
            nonlocal ex_closed_early
            try:
                yield {"type": "subscribed", "mode": "live"}
                # Stay silent longer than 2x flush timeout (0.03s)
                await asyncio.sleep(0.09)
                yield {
                    "type": "liquidation",
                    "nativeId": "BTC-USDT-SWAP",
                    "instrumentId": inst["instrumentId"],
                    "time": str(event_ts + 1000),
                    "price": "100500",
                    "size": "0.2",
                    "notionalUsd": "20100",
                    "side": "short",
                    "eventId": "ex-after-silence",
                }
            except asyncio.CancelledError:
                ex_closed_early = True
                raise

    src = _SilentThenActiveSource(market)
    registry.add(src)
    registry.entries["okx"].coverage = asyncio.run(src.describe("okx"))

    async def _run() -> None:
        # 1) Exchange-wide recording loop survives silence, advances ledger, and writes post-silence event
        await orderbook.exchange_record_loop(
            ms, "venue__okx__swap__liquidations", "okx", "swap", "liquidations", "production",
            span_flush_interval_s=0.03,
        )
        assert ex_closed_early is False
        assert daily_store.read_exchange_spans(tmp_path, "okx", "swap") != []
        tick_key = daily_store.liquidation_tick_key(inst)
        got = store.read(tick_key)
        assert "ex-after-silence" in got["eventId"].tolist()

        # 2) Single-instrument _drain_recording_stream survives silence and writes post-silence event
        stats: dict[str, Any] = {"rows": 0, "lastAt": None, "error": None}
        state = orderbook._RecordingState(fixed_step=0.0, last_flush=asyncio.get_running_loop().time())
        target = Target(inst, [])
        await orderbook._drain_recording_stream(
            ms, f"{inst['instrumentId']}__liquidations", inst, "liquidations", "okx",
            registry.entry("okx"), target, "production", stats, state,
            span_flush_interval_s=0.03,
        )
        await orderbook._safe_flush_on_exit(ms, inst, "liquidations", state, "okx", "production", stats)
        assert inst_closed_early is False
        got2 = store.read(tick_key)
        assert "inst-after-silence" in got2["eventId"].tolist()

    try:
        asyncio.run(_run())
    finally:
        identity.close()


def test_coingecko_spot_prices_reads_real_markets_cache_and_ties_collision(tmp_path: Path) -> None:
    """P0 #2: _coingecko_spot_prices must read CoinGecko._markets_cache['bySymbol'] in production."""
    from modules.market.backend.sources.coingecko import CoinGecko

    market, _store, registry, _planner, _renderer = _mini_market(tmp_path)
    cg = CoinGecko(market)
    cg._markets_cache = {
        "coins": [],
        "bySymbol": {
            "NEIRO": {"id": "neiro-3", "symbol": "NEIRO", "price": 0.0010, "marketCap": 420_000_000.0},
        },
    }
    registry.add(cg)
    market.board = SimpleNamespace(
        _coingecko_source=lambda: cg,
        _crypto_snapshots={
            ("binance", "swap"): [{
                "instrumentId": "vi1_b_neiro", "base": "NEIRO", "name": "NEIRO/USDT:USDT",
                "last": 0.00101, "oi": 20_000_000.0, "turnover": 80_000_000.0, "funding8h": 0.01, "ccy": "USDT",
            }],
            ("gate", "swap"): [{
                "instrumentId": "vi1_g_neiro", "base": "NEIRO", "name": "NEIRO/USDT:USDT",
                "last": 0.10, "oi": 5_000_000.0, "turnover": 10_000_000.0, "funding8h": 0.02, "ccy": "USDT",
            }],
        },
    )
    # Register binance & gate as enabled in registry
    for vid in ("binance", "gate"):
        s = _StubSource(market, vid, coverage([], concurrency=1, rpm=None))
        registry.add(s)
        registry.entries[vid].coverage = s._cov

    prices, mcaps = crypto_aggregate._coingecko_spot_prices(market)
    assert prices["NEIRO"] == pytest.approx(0.0010)
    assert mcaps["NEIRO"] == pytest.approx(420_000_000.0)

    out = asyncio.run(crypto_aggregate.read_crypto_derivatives_aggregate(market, {"coins": ["NEIRO"], "includeVenues": True}))
    assert len(out["rows"]) == 1
    assert out["rows"][0]["coin"] == "NEIRO"
    assert out["rows"][0]["marketCapUsd"] == pytest.approx(420_000_000.0)
    assert out["rows"][0]["oiToMarketCap"] == pytest.approx(20_000_000.0 / 420_000_000.0, rel=1e-4)
    assert [v["venueId"] for v in out["rows"][0]["venues"]] == ["binance"]
    assert len(out["collisions"]) == 1 and out["collisions"][0]["venueId"] == "gate"


def test_aggregate_series_and_session_local_sum_multi_contract_and_forming_bar(tmp_path: Path) -> None:
    """P0 #3: Combine all contracts per venue (incl. inverse), collapse before collision check, and never emit 24h liq totals."""
    from modules.market.backend.common import now_ns
    from modules.market.backend.identity import IdentityStore

    market, store, registry, _planner, _renderer = _mini_market(tmp_path)
    identity = IdentityStore(tmp_path / "identity.sqlite")
    market.identity = identity

    b_lin = _make_perp(venue="binance", symbol="BTC/USDT:USDT", contract_size="1", orientation="linear", native_id="BTCUSDT")
    b_inv = _make_perp(
        venue="binance", symbol="BTC/USD:BTC", quote="USD", settle="BTC",
        contract_size="100", orientation="inverse", native_id="BTCUSD_PERP",
    )
    okx_lin = _make_perp(venue="okx", symbol="BTC/USDT:USDT", contract_size="0.01", orientation="linear", native_id="BTC-USDT-SWAP")
    identity.upsert_contracts("binance", [b_lin, b_inv])
    identity.upsert_contracts("okx", [okx_lin])
    for vid in ("binance", "okx"):
        s = _StubSource(market, vid, coverage([], concurrency=1, rpm=None))
        registry.add(s)
        registry.entries[vid].coverage = s._cov

    # Align bars to current UTC hour so aggregate_session reads the exact forming bucket
    cur_now = now_ns()
    cur_hour = cur_now - (cur_now % HOUR_NS)
    hist_start = cur_hour - 4 * HOUR_NS
    hist_end = cur_hour + HOUR_NS
    grid = np.asarray([hist_start + i * HOUR_NS for i in range(5)], dtype=np.int64)

    # Write OI for BOTH Binance linear ($100M) + Binance inverse ($50M) and OKX ($40M)
    for inst_rec, usd_val, coin_val in ((b_lin, 100_000_000.0, 1000.0), (b_inv, 50_000_000.0, 500.0), (okx_lin, 40_000_000.0, 400.0)):
        k = SeriesKey(inst_rec["instrumentId"], "open_interest", "last", "continuous", "1h")
        store.write(
            k,
            {
                "time": grid,
                "value": np.full(len(grid), coin_val, dtype=np.float64),
                "valueQuote": np.full(len(grid), usd_val, dtype=np.float64),
            },
            fetched=[(hist_start, hist_end)],
            source=inst_rec["venueId"],
        )

    # Write tick liquidations ONLY in the current forming hour: Binance linear $12k + inverse $8k + OKX $5k = $25k long
    for inst_rec, notional in ((b_lin, 12_000.0), (b_inv, 8_000.0), (okx_lin, 5_000.0)):
        tk = daily_store.liquidation_tick_key(inst_rec)
        store.write(
            tk,
            {
                "time": np.asarray([cur_hour + 5 * NS], dtype=np.int64),
                "price": np.asarray([100_000.0], dtype=np.float64),
                "size": np.asarray([notional / 100_000.0], dtype=np.float64),
                "notionalUsd": np.asarray([notional], dtype=np.float64),
                "side": np.asarray(["long"], dtype=object),
                "eventId": np.asarray([f"ev-{inst_rec['nativeId']}"], dtype=object),
            },
            fetched=[(hist_start, hist_end)],
            source=inst_rec["venueId"],
        )

    # Poison board snapshot with huge 24h liquidation totals to prove aggregate_session NEVER emits them as forming bar
    market.board = SimpleNamespace(
        _coingecko_source=lambda: None,
        _crypto_snapshots={
            ("binance", "swap"): [
                {"instrumentId": b_lin["instrumentId"], "base": "BTC", "name": "BTC/USDT:USDT", "last": 100_000.0, "oi": 100_000_000.0, "liqCovered24h": True, "liqLong24hUsd": 99_999_999.0, "liqShort24hUsd": 88_888_888.0, "ccy": "USDT"},
                {"instrumentId": b_inv["instrumentId"], "base": "BTC", "name": "BTC/USD:BTC", "last": 100_000.0, "oi": 50_000_000.0, "liqCovered24h": True, "liqLong24hUsd": 77_777_777.0, "liqShort24hUsd": 66_666_666.0, "ccy": "USD"},
            ],
            ("okx", "swap"): [
                {"instrumentId": okx_lin["instrumentId"], "base": "BTC", "name": "BTC/USDT:USDT", "last": 100_000.0, "oi": 40_000_000.0, "liqCovered24h": True, "liqLong24hUsd": 55_555_555.0, "liqShort24hUsd": 44_444_444.0, "ccy": "USDT"},
            ],
        },
    )

    try:
        # 1) read_crypto_aggregate_series combines BOTH Binance linear+inverse ($150M) + OKX ($40M) = $190M
        oi_page = asyncio.run(
            crypto_aggregate.read_crypto_aggregate_series(
                market,
                {
                    "coin": "BTC", "metric": "open_interest", "timeframe": "1h",
                    "start": str(hist_start), "end": str(hist_end), "marginScope": "all_perp", "fill": "none",
                },
            )
        )
        assert oi_page["includedVenues"] == ["binance", "okx"]
        assert oi_page["columns"]["oiUsd"][-1] == pytest.approx(190_000_000.0)
        assert oi_page["columns"]["oiCoin"][-1] == pytest.approx(1900.0)

        # 2) aggregate_session(liquidations) emits exact forming bucket ($25,000), NOT 24h totals!
        async def _check_liq_session() -> None:
            # Make renderer clock match real wall-clock for this live session test
            _planner._clock = now_ns
            _renderer._clock = now_ns
            # Cover default 200h lookback with exchange spans so local_sum includes both venues (UM + CM separately)
            daily_store.advance_exchange_span(tmp_path, "binance", "swap_linear", cur_hour - 250 * HOUR_NS, hist_end)
            daily_store.advance_exchange_span(tmp_path, "binance", "swap_inverse", cur_hour - 250 * HOUR_NS, hist_end)
            daily_store.advance_exchange_span(tmp_path, "okx", "swap", cur_hour - 250 * HOUR_NS, hist_end)
            it = crypto_aggregate.aggregate_session(
                market,
                {"coin": "BTC", "metric": "liquidations", "timeframe": "1h", "marginScope": "all_perp"},
                poll_interval_s=0.01,
            )
            evs = []
            async for ev in it:
                evs.append(ev)
                if len(evs) == 3:
                    break
            await it.aclose()
            assert evs[0]["type"] == "replace"
            assert evs[1]["type"] == "status" and evs[1]["state"] == "live"
            assert evs[2]["type"] == "update"
            assert evs[2]["row"]["longUsd"] == pytest.approx(25_000.0)
            assert evs[2]["row"]["shortUsd"] == pytest.approx(0.0)

        asyncio.run(_check_liq_session())

        # 3) Multi-contract venue collapsed before collision check (2 real venues disagreeing >15% with no CoinGecko -> both refused)
        collapsed = crypto_aggregate._collapse_entries_by_venue([
            {"venueId": "binance", "unitPrice": 100.0, "oiUsd": 50.0},
            {"venueId": "binance", "unitPrice": 100.0, "oiUsd": 50.0},
            {"venueId": "okx", "unitPrice": 200.0, "oiUsd": 40.0},
        ])
        assert len(collapsed) == 2
        kept, ref, cols = crypto_aggregate.resolve_price_collisions("BTC", collapsed, coingecko_price=None)
        assert kept == [] and ref is None and len(cols) == 2
    finally:
        identity.close()


def test_live_aux_rejects_spot_scope_and_buckets_periodic_liquidations(tmp_path: Path) -> None:
    """P0 #4: live_source_for must enforce scope (rejecting spot pairs); AuxSession must not mix tick/periodic schemas."""
    market, _store, registry, _planner, _renderer = _mini_market(tmp_path)
    spot = MarketInstrument(
        venueId="okx", symbol="BTC/USDT", displaySymbol="BTC/USDT",
        marketType="spot", assetClass="crypto", base="BTC", quote="USDT",
        contractOrientation="none", calendarId="24_7", currency="USDT", nativeId="BTC-USDT",
    ).wire_dict()
    swap = _make_perp(venue="okx")

    okx_src = _StubSource(
        market,
        "okx",
        coverage(
            [
                row({"venues": ["okx"], "marketTypes": ["swap", "future"]}, "liquidations", [("1m", "P7D", 100)], live="realtime", granularity="tick"),
                row({"venues": ["okx"], "marketTypes": ["swap"]}, "open_interest", [("5m", "P5D", 100)], live="realtime"),
            ],
            concurrency=2,
            rpm=None,
        ),
    )
    registry.add(okx_src)
    registry.entries["okx"].coverage = okx_src._cov

    # Spot pair MUST NOT match swap/future-only derivatives even on native venue!
    assert live_aux.live_source_for(market, spot, "liquidations") is None
    assert live_aux.live_source_for(market, spot, "open_interest") is None
    assert live_aux.live_source_for(market, swap, "liquidations") == "okx"

    # AuxSession tick liquidations: follower disabled (no duplicate REST polling over WS)
    sessions = SimpleNamespace(market=market, session_idle=lambda s: None)
    tick_series = market_data_series(MarketInstrument.from_wire(swap), "liquidations", timeframe=None)
    tick_sess = live_aux.AuxSession(sessions, ("t",), swap, tick_series, "production", 10, 0, "okx", live_source_id="okx")
    # Stub run so begin() doesn't loop forever
    async def _noop_run():
        return None
    tick_sess.run = _noop_run  # type: ignore[method-assign]
    asyncio.run(tick_sess.begin())
    assert tick_sess.follower is None

    # AuxSession periodic liquidations: buckets live ticks into (time, longUsd, shortUsd, count) update + rollover append
    per_series = market_data_series(MarketInstrument.from_wire(swap), "liquidations", timeframe="5m")
    per_sess = live_aux.AuxSession(sessions, ("p",), swap, per_series, "production", 10, 0, "okx", live_source_id="okx")
    per_sess.run = _noop_run  # type: ignore[method-assign]
    broadcasts: list[dict] = []
    per_sess.broadcast = broadcasts.append  # type: ignore[method-assign]
    asyncio.run(per_sess.begin())
    assert per_sess.follower is None

    per_sess._on_liquidations([
        {"time": str(T0 + 10 * NS), "price": "100000", "size": "0.1", "notionalUsd": "10000", "side": "long", "eventId": "e1"},
        {"time": str(T0 + 20 * NS), "price": "100000", "size": "0.05", "notionalUsd": "5000", "side": "short", "eventId": "e2"},
    ])
    assert broadcasts[-1]["type"] == "update"
    assert broadcasts[-1]["row"] == {"time": str(T0), "longUsd": "10000", "shortUsd": "5000", "count": "2"}

    # Event in next 5m bucket flushes bucket 0 via periodic append and updates bucket 1
    per_sess._on_liquidations([
        {"time": str(T0 + 5 * MIN_NS + 10 * NS), "price": "100000", "size": "0.2", "notionalUsd": "20000", "side": "long", "eventId": "e3"},
    ])
    appends = [b for b in broadcasts if b["type"] == "append"]
    assert len(appends) == 1
    assert appends[0]["columns"] == {"time": [str(T0)], "longUsd": ["10000"], "shortUsd": ["5000"], "count": ["2"]}
    assert broadcasts[-1]["type"] == "update"
    assert broadcasts[-1]["row"] == {"time": str(T0 + 5 * MIN_NS), "longUsd": "20000", "shortUsd": "0", "count": "1"}


def test_liquidation_read_span_clipping_gate_5m_to_1d_routing_and_okx_tick_no_fill_too_large(tmp_path: Path) -> None:
    """P0 #5 & P1 #3/#5: limit/end span clipping, Gate 5m->1d routing, coverage tick indexing, OKX 7d tick no fill_too_large."""
    market, store, registry, _planner, renderer = _mini_market(tmp_path)
    inst_okx = _make_perp(venue="okx")
    inst_gate = _make_perp(venue="gate", symbol="BTC/USDT:USDT", native_id="BTC_USDT")

    okx_src = _StubSource(
        market,
        "okx",
        coverage(
            [row({"venues": ["okx"], "marketTypes": ["swap"]}, "liquidations", [("1m", "P7D", 100)], live="realtime", granularity="tick")],
            concurrency=4,
            rpm=None,
        ),
    )
    gate_src = _StubSource(
        market,
        "gate",
        coverage(
            [
                row({"venues": ["gate"], "marketTypes": ["swap"]}, "liquidations", [("1m", "P7D", 100)], live="realtime", granularity="tick"),
                row({"venues": ["gate"], "marketTypes": ["swap"]}, "liquidations", [("5m", "P30D", 100)], live="none", granularity="periodic"),
            ],
            concurrency=4,
            rpm=None,
        ),
    )
    for s in (okx_src, gate_src):
        registry.add(s)
        registry.entries[s.id].coverage = s._cov

    # 1) OKX 7-day tick read_series MUST NOT throw fill_too_large and must pass timeframe=None to source.history
    tick_series = market_data_series(MarketInstrument.from_wire(inst_okx), "liquidations", timeframe=None)
    tick_page = asyncio.run(renderer.page(inst_okx, tick_series, start=T0 + 3 * DAY_NS, end=T0 + 10 * DAY_NS, fill="await"))
    assert tick_page["fill"]["state"] in ("done", "not_needed")
    assert okx_src.history_calls and okx_src.history_calls[0][2] is None

    # 2) Gate 5m-only periodic liquidation source matches 1d queries (5m divides 1d)
    ranked_gate_1d = [sid for sid, _r in registry.rank(inst_gate, "liquidations", "1d", history=True)]
    assert ranked_gate_1d == ["gate"]

    # 3) Coverage items index tick row under timeframe=None (never shadowing periodic "1m")
    cov_gate = renderer.coverage_items(inst_gate, wanted={"liquidations"})
    tfs = {item["timeframe"] for item in cov_gate}
    assert None in tfs and "5m" in tfs and "1m" not in tfs

    # 4) Limit slicing clips coveredSpans/tickCoveredSpans/sourceSegments; inclusive end keeps final bar tickCoveredSpans
    tkey = daily_store.liquidation_tick_key(inst_okx)
    store.write(
        tkey,
        {
            "time": np.asarray([T0 + 10 * NS, T0 + HOUR_NS + 10 * NS, T0 + 2 * HOUR_NS + 10 * NS], dtype=np.int64),
            "price": np.asarray([100_000.0, 100_000.0, 100_000.0], dtype=np.float64),
            "size": np.asarray([0.1, 0.2, 0.3], dtype=np.float64),
            "notionalUsd": np.asarray([10_000.0, 20_000.0, 30_000.0], dtype=np.float64),
            "side": np.asarray(["long", "short", "long"], dtype=object),
            "eventId": np.asarray(["h0", "h1", "h2"], dtype=object),
        },
        fetched=[(T0, T0 + 3 * HOUR_NS)],
        source="okx",
    )
    series_1h = market_data_series(MarketInstrument.from_wire(inst_okx), "liquidations", timeframe="1h")
    # Limit=2 with end set -> keeps bars 0 & 1 ONLY, clipping spans to [T0, T0 + 2h)
    sliced = asyncio.run(renderer.page(inst_okx, series_1h, start=T0, end=T0 + 3 * HOUR_NS, limit=2, fill="none"))
    assert sliced["columns"]["time"] == [str(T0), str(T0 + HOUR_NS)]
    assert sliced["coveredSpans"] == [{"start": str(T0), "end": str(T0 + 2 * HOUR_NS), "unit": "ns", "bounds": "[)"}]
    assert sliced["tickCoveredSpans"] == [{"start": str(T0), "end": str(T0 + 2 * HOUR_NS), "unit": "ns", "bounds": "[)"}]
    assert len(sliced["sourceSegments"]) == 1 and sliced["sourceSegments"][0]["end"] == str(T0 + 2 * HOUR_NS)

    # Inclusive end = T0 + 2h + 1 -> bar 2 [T0 + 2h, T0 + 3h) MUST stay intact in tickCoveredSpans too!
    incl = asyncio.run(renderer.page(inst_okx, series_1h, start=T0, end=T0 + 2 * HOUR_NS + 1, limit=10, fill="none"))
    assert incl["columns"]["time"] == [str(T0), str(T0 + HOUR_NS), str(T0 + 2 * HOUR_NS)]
    assert incl["coveredSpans"] == [{"start": str(T0), "end": str(T0 + 3 * HOUR_NS), "unit": "ns", "bounds": "[)"}]
    assert incl["tickCoveredSpans"] == [{"start": str(T0), "end": str(T0 + 3 * HOUR_NS), "unit": "ns", "bounds": "[)"}]


def test_gate_cancellation_wakes_smaller_waiter_and_refunds_resolved_tokens() -> None:
    """P1 #2: Cancelling a blocked large-cost head wakes smaller waiters; post-resolution cancel refunds tokens."""
    async def _run() -> None:
        gate = Gate(concurrency=4, rpm=40)
        await gate.acquire(INTERACTIVE, cost=35)
        gate.release()
        assert len(gate.sent) == 35

        # Large head (cost=10) blocks (35+10 > 40); smaller waiter (cost=3) behind it would fit (35+3 <= 40)
        big_task = asyncio.create_task(gate.acquire(INTERACTIVE, cost=10))
        small_task = asyncio.create_task(gate.acquire(INTERACTIVE + 1, cost=3))
        await asyncio.sleep(0.02)
        assert not big_task.done() and not small_task.done()

        # Cancel big_task -> small_task must wake immediately!
        big_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await big_task
        await asyncio.wait_for(small_task, timeout=0.5)
        gate.release()
        assert len(gate.sent) == 38

        # Post-resolution cancel before caller resumes must refund the granted tokens
        gate2 = Gate(concurrency=1, rpm=40)
        await gate2.acquire(INTERACTIVE, cost=1)  # hold active=1
        t_wait = asyncio.create_task(gate2.acquire(INTERACTIVE, cost=10))
        await asyncio.sleep(0.01)
        gate2.release()  # resolves t_wait's future and appends 10 tokens BEFORE t_wait resumes!
        t_wait.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_wait
        assert len(gate2.sent) == 1  # the 10 tokens were refunded cleanly!

    asyncio.run(_run())


def test_gate1_residuals_inverse_oi_and_zero_upstream_on_filling(tmp_path: Path) -> None:
    """Gate 1 Residuals #1 & #2:
    1) Stored inverse OI rows with valueQuote=None scale normalized base coin by ref_price (not double-converted).
    2) 100%-tick-covered periodic liquidations make 0 upstream requests on fill='filling' and WindowFill._fill.
    """
    from modules.market.backend.crypto_aggregate import _load_venue_series_for_aggregate
    from modules.market.backend.data_fill import Fill
    from modules.market.backend.live import WindowFill

    # Residual #1: Binance Coin-M BTC inverse stored OI with value=100 BTC, valueQuote=None, ref_price=60000 -> $6M
    inst_inv = _make_perp(
        venue="binance",
        symbol="BTC/USD:BTC",
        base="BTC",
        quote="USD",
        settle="BTC",
        orientation="inverse",
        contract_size="100",
        native_id="BTCUSD_PERP",
    )
    inst_inv["_unitScale"] = 1.0

    class _FakeData:
        def __init__(self) -> None:
            self.store = SeriesStore(tmp_path / "inv_store")
            self.store.write(
                SeriesKey(inst_inv["instrumentId"], "ohlcv", "last", "continuous", "1h"),
                {
                    "time": np.asarray([T0], dtype=np.int64),
                    "close_time": np.asarray([T0 + HOUR_NS], dtype=np.int64),
                    "open": np.asarray([60000.0], dtype=np.float64),
                    "high": np.asarray([60000.0], dtype=np.float64),
                    "low": np.asarray([60000.0], dtype=np.float64),
                    "close": np.asarray([60000.0], dtype=np.float64),
                    "volume": np.asarray([10.0], dtype=np.float64),
                },
                fetched=[(T0, T0 + HOUR_NS)],
                source="binance",
            )

        async def page(self, inst, series, *, start, end, limit, fill, raise_on_problem=False):
            return {
                "columns": {
                    "time": [str(T0)],
                    "value": [100.0],
                    "valueQuote": [None],
                }
            }

    fake_data = _FakeData()
    fake_market = SimpleNamespace(data=fake_data, store=fake_data.store, board=None)
    loaded = asyncio.run(
        _load_venue_series_for_aggregate(
            fake_market, "binance", [inst_inv], "open_interest", "1h", T0, T0 + HOUR_NS, "none",
        )
    )
    assert loaded is not None
    assert float(loaded["oiUsd"][0]) == pytest.approx(6_000_000.0)
    assert float(loaded["oiCoin"][0]) == pytest.approx(100.0)

    # Residual #2: 100%-tick-covered periodic liquidations -> fill='filling' returns not_needed & WindowFill._fill makes 0 upstream calls
    market, store, registry, planner, renderer = _mini_market(tmp_path / "fill_env")
    inst_okx = _make_perp(venue="okx")
    tkey = daily_store.liquidation_tick_key(inst_okx)
    store.write(
        tkey,
        {
            "time": np.asarray([T0 + 10 * NS], dtype=np.int64),
            "price": np.asarray([60000.0], dtype=np.float64),
            "size": np.asarray([10.0], dtype=np.float64),
            "notionalUsd": np.asarray([6000.0], dtype=np.float64),
            "side": np.asarray(["long"], dtype=object),
            "eventId": np.asarray(["e1"], dtype=object),
        },
        fetched=[(T0, T0 + 2 * HOUR_NS)],
        source="okx",
    )
    coinalyze_src = _StubSource(
        market,
        "coinalyze",
        coverage(
            [row({"venues": ["okx"], "marketTypes": ["swap"]}, "liquidations", [("1h", "P30D", 500)], live="none", granularity="periodic")],
            concurrency=4,
            rpm=None,
        ),
    )
    registry.add(coinalyze_src)
    registry.entries[coinalyze_src.id].coverage = coinalyze_src._cov

    series_1h = market_data_series(MarketInstrument.from_wire(inst_okx), "liquidations", timeframe="1h")
    page = asyncio.run(renderer.page(inst_okx, series_1h, start=T0, end=T0 + 2 * HOUR_NS, limit=10, fill="filling"))
    assert page["fill"]["state"] == "not_needed"
    assert coinalyze_src.history_calls == []

    upstream_calls: list[str] = []

    class _DataFacade:
        def __init__(self) -> None:
            self.store = store
            self.renderer = renderer

        def window(self, inst, ser, start, end, before, warmup):
            return T0, T0 + 2 * HOUR_NS, True

        def plan(self, inst, ser, start, environment=None):
            return planner.plan(inst, ser, start, environment=environment)

        async def fill_newest(self, plan, start, end, environment=None):
            upstream_calls.append("fill_newest")
            return Fill("done", None, 1)

        async def fill(self, plan, start, end, limit=50):
            upstream_calls.append("fill")
            return Fill("done", None, 1)

        def waiting_problem(self, plan, start, end):
            return None

    class _Sess:
        instrument = inst_okx
        series = series_1h
        warmup = 0
        environment = "production"
        market = SimpleNamespace(data=_DataFacade(), track_task=lambda t: None)
        events: list[dict[str, Any]] = []

        def broadcast(self, msg: dict[str, Any]) -> None:
            self.events.append(msg)

    wf = WindowFill(_Sess())
    asyncio.run(wf._fill(T0))
    assert upstream_calls == []


# ── Gate 2 Stage 2.2 Regression Tests (P0 #2, P0 #3, P1 #7, P1 #8, P1 #9, P2 #12)


def test_exchange_recording_real_spot_linear_inverse_isolation_and_stats_persistence(tmp_path: Path) -> None:
    """P0 #2 + P0 #3 + P2 #12: Real IdentityStore + Microstructure + CryptoSource.live_exchange.

    Verifies:
    - Spot BTCUSDT / BTC_USDT inserted alongside Swap NEVER shadows Swap or inflates Gate notional 10,000x.
    - Binance swap_linear (UM) vs swap_inverse (CM) are completely isolated in WS filtering & exchange_spans.
    - Persisted exchange recording stats (rows/bytes/symbolsCount) survive Microstructure restart.
    """
    from modules.market.backend.identity import IdentityStore

    class _FakeMsg:
        def __init__(self, data: str, kind: str = "TEXT"):
            self.data = data
            self.type = SimpleNamespace(name=kind)

    class _FakeWs:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.incoming: asyncio.Queue = asyncio.Queue()
            self.closed = False

        async def send_str(self, msg: str) -> None:
            self.sent.append(msg)

        async def receive(self):
            return await self.incoming.get()

        async def close(self) -> None:
            self.closed = True
            self.incoming.put_nowait(_FakeMsg("", "CLOSED"))

    sockets: list[tuple[str, str, _FakeWs]] = []

    class _WsEgress:
        async def websocket(self, source_id: str, url: str, heartbeat: float = 6.0):
            del heartbeat
            ws = _FakeWs()
            sockets.append((source_id, url, ws))
            return ws

    market, store, registry, _planner, _renderer = _mini_market(tmp_path)
    identity = IdentityStore(tmp_path / "identity.sqlite")
    market.identity = identity
    market.egress = _WsEgress()
    crypto_src = CryptoSource(market)
    registry.add(crypto_src)
    for vid in ("binance", "gate", "okx"):
        registry.entries[vid].coverage = {"rows": [], "concurrency": 2, "requestsPerMinute": None}

    bn_lin = _make_perp(venue="binance", symbol="BTC/USDT:USDT", contract_size="1", orientation="linear", native_id="BTCUSDT")
    bn_inv = _make_perp(
        venue="binance", symbol="BTC/USD:BTC", quote="USD", settle="BTC",
        contract_size="100", orientation="inverse", native_id="BTCUSD_PERP",
    )
    bn_spot = MarketInstrument(
        venueId="binance", symbol="BTC/USDT", displaySymbol="BTC/USDT",
        marketType="spot", assetClass="crypto", base="BTC", quote="USDT",
        contractOrientation="none", calendarId="24_7", currency="USDT", nativeId="BTCUSDT",
    ).wire_dict()
    gate_lin = _make_perp(venue="gate", symbol="BTC/USDT:USDT", contract_size="0.0001", orientation="linear", native_id="BTC_USDT")
    gate_spot = MarketInstrument(
        venueId="gate", symbol="BTC/USDT", displaySymbol="BTC/USDT",
        marketType="spot", assetClass="crypto", base="BTC", quote="USDT",
        contractOrientation="none", calendarId="24_7", currency="USDT", nativeId="BTC_USDT",
    ).wire_dict()

    # Insert Swap BEFORE Spot so a naive un-filtered query would let Spot overwrite Swap!
    identity.upsert_contracts("binance", [bn_lin, bn_inv, bn_spot])
    identity.upsert_contracts("gate", [gate_lin, gate_spot])

    ms = Microstructure(market)
    market.microstructure = ms

    async def _scenario() -> None:
        async def _wait_ws(pred):
            deadline = asyncio.get_running_loop().time() + 5.0
            while True:
                found = next((ws for sid, url, ws in sockets if pred(sid, url)), None)
                if found is not None:
                    return found
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError(f"Expected mock websocket not opened; got {[(sid, url) for sid, url, _ in sockets]}")
                await asyncio.sleep(0.01)

        async def _wait_drained(*wss) -> None:
            deadline = asyncio.get_running_loop().time() + 5.0
            while any(not ws.incoming.empty() for ws in wss):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)

        # 1. Start Binance UM (swap_linear) and Gate USDT (swap_linear) exchange recordings
        rec_um = await ms.start_exchange_recording("binance", "swap_linear", kind="liquidations")
        assert rec_um["id"] == "venue__binance__swap_linear__liquidations"
        assert rec_um["marketType"] == "swap_linear"

        rec_gate = await ms.start_exchange_recording("gate", "swap_linear", kind="liquidations")
        assert rec_gate["id"] == "venue__gate__swap_linear__liquidations"

        bn_ws = await _wait_ws(lambda sid, url: sid == "binance" and "fstream" in url)
        gate_ws = await _wait_ws(lambda sid, _url: sid == "gate")

        # Send BOTH a rogue COIN-M event and a valid UM event on Binance UM socket
        bn_ws.incoming.put_nowait(_FakeMsg(json.dumps({
            "e": "forceOrder",
            "o": {"s": "BTCUSD_PERP", "S": "SELL", "ap": "100000", "z": "10", "T": T0 // 1_000_000},
        })))
        bn_ws.incoming.put_nowait(_FakeMsg(json.dumps({
            "e": "forceOrder",
            "o": {"s": "BTCUSDT", "S": "SELL", "ap": "95000", "z": "0.5", "T": T0 // 1_000_000},
        })))
        # Send Gate subscribe ACK + BTC_USDT liquidation (-500 contracts * 0.0001 = 0.05 BTC * $100,000 = $5,000, NOT $50M!)
        gate_ws.incoming.put_nowait(_FakeMsg(json.dumps({
            "channel": "futures.public_liquidates", "event": "subscribe", "result": {"status": "success"},
        })))
        gate_ws.incoming.put_nowait(_FakeMsg(json.dumps({
            "channel": "futures.public_liquidates",
            "event": "update",
            "result": [{"contract": "BTC_USDT", "price": "100000", "size": -500, "time_ms": T0 // 1_000_000}],
        })))
        await _wait_drained(bn_ws, gate_ws)

        # Cancel & close loops so buffers + exchange_spans flush cleanly (keep recording docs on disk!)
        await ms.close()

        # Verify UM liquidation wrote ONLY to bn_lin (NEVER to bn_spot, NEVER to bn_inv)
        um_rows = store.read(daily_store.liquidation_tick_key(bn_lin), T0 - NS, T0 + NS)
        assert len(um_rows["time"]) == 1
        assert um_rows["notionalUsd"][0] == pytest.approx(47_500.0)
        assert store.pointer(daily_store.liquidation_tick_key(bn_spot)) is None
        assert store.pointer(daily_store.liquidation_tick_key(bn_inv)) is None

        # Verify exchange_spans isolation: UM span exists for linear, ZERO bleed into COIN-M inverse!
        assert daily_store.read_exchange_spans(tmp_path, "binance", "swap", orientation="linear") != []
        assert daily_store.read_exchange_spans(tmp_path, "binance", "swap", orientation="inverse") == []

        # Verify Gate liquidation resolved to gate_lin (contractSize=0.0001 -> $5,000, NEVER spot $50,000,000!)
        gate_rows = store.read(daily_store.liquidation_tick_key(gate_lin), T0 - NS, T0 + NS)
        assert len(gate_rows["time"]) == 1
        assert gate_rows["notionalUsd"][0] == pytest.approx(5_000.0)
        assert store.pointer(daily_store.liquidation_tick_key(gate_spot)) is None

        # Verify persisted recording stats survive recreating a fresh Microstructure instance!
        ms_restarted = Microstructure(market)
        listed = {r["id"]: r for r in ms_restarted.list_recordings()}
        assert listed["venue__binance__swap_linear__liquidations"]["rows"] == 1
        assert listed["venue__binance__swap_linear__liquidations"]["symbolsCount"] == 1
        assert listed["venue__binance__swap_linear__liquidations"]["bytes"] > 0

        # 2. Now start Binance CM (swap_inverse): routes to dstream, drops rogue USDT, records BTCUSD_PERP
        rec_cm = await ms_restarted.start_exchange_recording("binance", "swap_inverse", kind="liquidations")
        assert rec_cm["id"] == "venue__binance__swap_inverse__liquidations"
        cm_ws = await _wait_ws(lambda sid, url: sid == "binance" and "dstream" in url)
        cm_ws.incoming.put_nowait(_FakeMsg(json.dumps({
            "e": "forceOrder",
            "o": {"s": "BTCUSDT", "S": "SELL", "ap": "95000", "z": "1.0", "T": T0 // 1_000_000},
        })))
        cm_ws.incoming.put_nowait(_FakeMsg(json.dumps({
            "e": "forceOrder",
            "o": {"s": "BTCUSD_PERP", "S": "BUY", "ap": "100000", "z": "25", "T": T0 // 1_000_000},
        })))
        await _wait_drained(cm_ws)
        await ms_restarted.close()
        await crypto_src.close()

        cm_rows = store.read(daily_store.liquidation_tick_key(bn_inv), T0 - NS, T0 + NS)
        assert len(cm_rows["time"]) == 1
        assert cm_rows["side"][0] == "short"
        assert cm_rows["notionalUsd"][0] == pytest.approx(2_500.0)  # 25 contracts * $100
        assert daily_store.read_exchange_spans(tmp_path, "binance", "swap", orientation="inverse") != []

    try:
        asyncio.run(_scenario())
    finally:
        identity.close()


def test_wspool_silent_no_ack_rotation_and_reconnect_subscribed() -> None:
    """P1 #9: Binance silent no-ACK WsPool rotates cleanly without waiting for first_message & emits subscribed on reconnect."""

    class _FakeMsg:
        def __init__(self, data: str, kind: str = "TEXT"):
            self.data = data
            self.type = SimpleNamespace(name=kind)

    class _FakeWs:
        def __init__(self) -> None:
            self.incoming: asyncio.Queue = asyncio.Queue()
            self.closed = False

        async def send_str(self, _msg: str) -> None:
            pass

        async def receive(self):
            return await self.incoming.get()

        async def close(self) -> None:
            self.closed = True
            self.incoming.put_nowait(_FakeMsg("", "CLOSED"))

    sockets: list[_FakeWs] = []

    class _FakeEgress:
        async def websocket(self, _sid: str, _url: str, heartbeat: float = 6.0):
            del heartbeat
            ws = _FakeWs()
            sockets.append(ws)
            return ws

    async def _scenario() -> None:
        pool = stream.WsPool(
            _FakeEgress(),
            "binance",
            "wss://fstream.binance.com/market/ws/!forceOrder@arr",
            route=crypto_derivatives.binance_liquidation_route,
            subscribe=lambda _k: [],
            unsubscribe=lambda _k: [],
            rotate_after=0.05,
            heartbeat=0.03,
            ack_subscribe=False,
            allow_silent=True,
        )
        q = await pool.subscribe("!forceOrder@arr")
        assert pool.opened_connections == 1
        # Silent no-ACK pool emits initial subscribed inside WsPool.subscribe() while carrier is connected.
        init_sub = await asyncio.wait_for(q.get(), timeout=1.0)
        assert init_sub == {"type": "subscribed", "mode": "live"}
        # Wait past rotate_after (0.05s) + heartbeat (0.03s) with ZERO messages: rotation MUST succeed!
        await asyncio.sleep(0.12)
        assert pool.opened_connections >= 2
        assert q.empty()  # Silent seamless rotation emits no spurious gap

        # Now kill active socket -> lost() emits gap -> while reconnecting, a 2nd subscriber must NOT get a false subscribed!
        active_ws = pool.connections[0].ws
        active_ws.incoming.put_nowait(_FakeMsg("", "CLOSED"))
        ev_gap = await asyncio.wait_for(q.get(), timeout=1.0)
        assert ev_gap["type"] == "gap"
        q2 = await pool.subscribe("!forceOrder@arr")
        assert q2.empty()  # Carrier is reconnecting -> no premature subscribed!
        ev_sub = await asyncio.wait_for(q.get(), timeout=2.0)
        assert ev_sub == {"type": "subscribed", "mode": "live"}
        ev_sub2 = await asyncio.wait_for(q2.get(), timeout=2.0)
        assert ev_sub2 == {"type": "subscribed", "mode": "live"}
        await pool.close()

    asyncio.run(_scenario())


def test_local_sum_oi_5m_resampling_and_boardless_aggregate_session_append(tmp_path: Path) -> None:
    """P1 #7 + P1 #8: Resample 5m OI onto 1h/8h buckets (last-per-bucket, never sum), & boardless aggregate_session append."""
    from modules.market.backend.common import now_ns
    from modules.market.backend.identity import IdentityStore

    market, store, registry, _planner, _renderer = _mini_market(tmp_path)
    identity = IdentityStore(tmp_path / "identity.sqlite")
    market.identity = identity
    market.board = None  # Crypto board NEVER opened!

    b_lin = _make_perp(venue="binance", symbol="BTC/USDT:USDT", contract_size="1", orientation="linear", native_id="BTCUSDT")
    okx_lin = _make_perp(venue="okx", symbol="BTC/USDT:USDT", contract_size="0.01", orientation="linear", native_id="BTC-USDT-SWAP")
    identity.upsert_contracts("binance", [b_lin])
    identity.upsert_contracts("okx", [okx_lin])

    cur_now = now_ns()
    cur_hour = cur_now - (cur_now % HOUR_NS)
    hist_start = cur_hour - 3 * HOUR_NS
    hist_end = cur_hour  # Last historical bar is cur_hour - HOUR_NS, so cur_hour is a BRAND NEW bucket!

    for vid, inst, base_usd in (("binance", b_lin, 100_000_000.0), ("okx", okx_lin, 50_000_000.0)):
        src = _StubSource(market, vid, coverage([], concurrency=1, rpm=None))

        async def _oi_hist(_sid, _t, kind, _tf, _s, _e, _u=base_usd):
            if kind == "open_interest":
                return History(
                    {
                        "time": np.asarray([cur_hour + 5 * MIN_NS], dtype=np.int64),
                        "value": np.asarray([(_u + 5_000_000.0) / 100_000.0], dtype=np.float64),
                        "valueQuote": np.asarray([_u + 5_000_000.0], dtype=np.float64),
                    },
                    None,
                )
            return History(bars.empty_for_kind(kind, timeframe=None), None, "source_has_none")

        src.history_handler = _oi_hist
        registry.add(src)
        registry.entries[vid].coverage = src._cov

        # Write 5m OI bars ONLY (no 1h or 8h OI!): 3 observations per hour (base-20M, base-10M, base)
        t_5m: list[int] = []
        v_q: list[float] = []
        v_b: list[float] = []
        for h in range(3):
            h_open = hist_start + h * HOUR_NS
            for j, delta in enumerate((-20_000_000.0, -10_000_000.0, 0.0)):
                t_5m.append(h_open + j * 5 * MIN_NS)
                v_q.append(base_usd + delta)
                v_b.append((base_usd + delta) / 100_000.0)
        store.write(
            SeriesKey(inst["instrumentId"], "open_interest", "last", "continuous", "5m"),
            {
                "time": np.asarray(t_5m, dtype=np.int64),
                "value": np.asarray(v_b, dtype=np.float64),
                "valueQuote": np.asarray(v_q, dtype=np.float64),
            },
            fetched=[(hist_start, hist_end)],
            source=vid,
        )
        # Write 1h OHLCV close for unit price lookup (no board snapshot needed!)
        store.write(
            SeriesKey(inst["instrumentId"], "ohlcv", "last", "continuous", "1h"),
            {
                "time": np.asarray([hist_start], dtype=np.int64),
                "close_time": np.asarray([hist_start + HOUR_NS], dtype=np.int64),
                "open": np.asarray([100_000.0]),
                "high": np.asarray([100_000.0]),
                "low": np.asarray([100_000.0]),
                "close": np.asarray([100_000.0]),
                "volume": np.asarray([10.0]),
            },
            fetched=[(hist_start, hist_end)],
            source=vid,
        )
        # Write funding rate (different per venue: binance 0.0003, okx 0.0000 -> OI-weighted 2/3 * 0.0003 = 0.0002!)
        fr_val = 0.0003 if vid == "binance" else 0.0
        store.write(
            SeriesKey(inst["instrumentId"], "funding_rate", "last", "continuous", None),
            {
                "time": np.asarray([hist_start + h * HOUR_NS for h in range(3)], dtype=np.int64),
                "rate": np.full(3, fr_val, dtype=np.float64),
                "intervalHours": np.full(3, 8.0, dtype=np.float64),
            },
            fetched=[(hist_start, hist_end)],
            source=vid,
        )

    try:
        # 1. 1h OI resamples from 5m taking LAST observation per hour ($100M + $50M = $150M, NOT 3x!)
        oi_1h = asyncio.run(
            crypto_aggregate.read_crypto_aggregate_series(
                market,
                {
                    "coin": "BTC", "metric": "open_interest", "timeframe": "1h",
                    "start": str(hist_start), "end": str(hist_end), "fill": "none",
                },
            )
        )
        assert oi_1h["includedVenues"] == ["binance", "okx"]
        assert oi_1h["columns"]["oiUsd"] == pytest.approx([150_000_000.0, 150_000_000.0, 150_000_000.0])

        # 2. 1h funding rate gets OI weights from resampled 5m OI (0.0002, NOT equal-weight 0.00015!)
        fr_1h = asyncio.run(
            crypto_aggregate.read_crypto_aggregate_series(
                market,
                {
                    "coin": "BTC", "metric": "funding_rate", "timeframe": "1h",
                    "start": str(hist_start), "end": str(hist_end), "fill": "none",
                },
            )
        )
        assert fr_1h["warnings"] == []
        assert fr_1h["columns"]["rate8h"][-1] == pytest.approx(0.0002)

        # 3. Boardless aggregate_session: works with market.board=None AND emits "append" on new bucket cur_hour!
        full_start = cur_hour - 205 * HOUR_NS
        for vid, inst, base_usd in (("binance", b_lin, 100_000_000.0), ("okx", okx_lin, 50_000_000.0)):
            ts_all = np.asarray([full_start + i * HOUR_NS for i in range(205)], dtype=np.int64)
            store.write(
                SeriesKey(inst["instrumentId"], "open_interest", "last", "continuous", "5m"),
                {
                    "time": ts_all,
                    "value": np.full(len(ts_all), base_usd / 100_000.0, dtype=np.float64),
                    "valueQuote": np.full(len(ts_all), base_usd, dtype=np.float64),
                },
                fetched=[(full_start, hist_end)],
                source=vid,
            )

        async def _run_session() -> None:
            _planner._clock = now_ns
            _renderer._clock = now_ns
            it = crypto_aggregate.aggregate_session(
                market,
                {"coin": "BTC", "metric": "open_interest", "timeframe": "1h", "marginScope": "all_perp"},
                poll_interval_s=0.01,
            )
            evs = []
            async for ev in it:
                evs.append(ev)
                if len(evs) == 4:
                    break
            await it.aclose()
            assert evs[0]["type"] == "replace"
            assert evs[1]["type"] == "status" and evs[1]["state"] == "live"
            # cur_hour > hist_end - HOUR_NS -> FIRST live point emits "append"!
            assert evs[2]["type"] == "append"
            assert evs[2]["columns"]["time"] == [str(cur_hour)]
            assert evs[2]["columns"]["oiUsd"] == [pytest.approx(160_000_000.0)]
            # Second poll in same bucket cur_hour emits "update"!
            assert evs[3]["type"] == "update"
            assert evs[3]["row"]["oiUsd"] == pytest.approx(160_000_000.0)

        asyncio.run(_run_session())
    finally:
        identity.close()


def test_aggregate_session_refreshes_stale_snapshots_and_polls_zero_oi_venue(tmp_path: Path) -> None:
    """Gate 2 R2 #1: local_sum refreshes stale snapshots on every tick (no frozen values) and polls venues with oi=None."""
    from modules.market.backend.common import now_ns
    from modules.market.backend.identity import IdentityStore

    market, store, registry, _planner, _renderer = _mini_market(tmp_path)
    identity = IdentityStore(tmp_path / "identity.sqlite")
    market.identity = identity
    market.ctx = object()
    try:
        b_lin = _make_perp(venue="binance", symbol="BTC/USDT:USDT", contract_size="1", orientation="linear", native_id="BTCUSDT")
        okx_lin = _make_perp(venue="okx", symbol="BTC/USDT:USDT", contract_size="0.01", orientation="linear", native_id="BTC-USDT-SWAP")
        identity.upsert_contracts("binance", [b_lin])
        identity.upsert_contracts("okx", [okx_lin])

        cur_now = now_ns()
        cur_hour = cur_now - (cur_now % HOUR_NS)
        full_start = cur_hour - 205 * HOUR_NS
        hist_end = cur_hour
        bn_oi_polls = 0

        for vid, inst, base_usd, live_oi in (
            ("binance", b_lin, 100_000_000.0, 110_000_000.0),
            ("okx", okx_lin, 50_000_000.0, 55_000_000.0),
        ):
            ts_all = np.asarray([full_start + i * HOUR_NS for i in range(205)], dtype=np.int64)
            store.write(
                SeriesKey(inst["instrumentId"], "open_interest", "last", "continuous", "5m"),
                {
                    "time": ts_all,
                    "value": np.full(len(ts_all), base_usd / 100_000.0, dtype=np.float64),
                    "valueQuote": np.full(len(ts_all), base_usd, dtype=np.float64),
                },
                fetched=[(full_start, hist_end)],
                source=vid,
            )
            store.write(
                SeriesKey(inst["instrumentId"], "ohlcv", "last", "continuous", "1h"),
                {
                    "time": np.asarray([hist_end - HOUR_NS], dtype=np.int64),
                    "close_time": np.asarray([hist_end], dtype=np.int64),
                    "open": np.asarray([100_000.0], dtype=np.float64),
                    "high": np.asarray([100_000.0], dtype=np.float64),
                    "low": np.asarray([100_000.0], dtype=np.float64),
                    "close": np.asarray([100_000.0], dtype=np.float64),
                    "volume": np.asarray([10.0], dtype=np.float64),
                },
                fetched=[(hist_end - HOUR_NS, hist_end)],
                source=vid,
            )
            src = _StubSource(market, vid, coverage([], concurrency=1, rpm=None))
            okx_poll_count = 0

            async def _oi_hist(_sid, _t, kind, _tf, _s, _e, _v=vid, _u=live_oi):
                nonlocal bn_oi_polls, okx_poll_count
                if kind == "open_interest":
                    if _v == "binance":
                        bn_oi_polls += 1
                        cur_u = _u
                    else:
                        okx_poll_count += 1
                        cur_u = _u + (okx_poll_count - 1) * 10_000_000.0
                    return History(
                        {
                            "time": np.asarray([cur_hour + 5 * MIN_NS], dtype=np.int64),
                            "value": np.asarray([cur_u / 100_000.0], dtype=np.float64),
                            "valueQuote": np.asarray([cur_u], dtype=np.float64),
                        },
                        None,
                    )
                return History(bars.empty_for_kind(kind, timeframe=None), None, "source_has_none")

            src.history_handler = _oi_hist
            registry.add(src)
            registry.entries[vid].coverage = src._cov

        # MK-H3: aggregate_session polls ONLY this coin's per-symbol OI endpoints without triggering
        # the 400-symbol exchange-wide refresh_crypto_snapshot_if_stale storm!
        refresh_calls: list[tuple[str, float]] = []

        class _StubBoard:
            def __init__(self) -> None:
                self._crypto_snapshots: dict[tuple[str, str], list[dict[str, Any]]] = {
                    ("binance", "swap"): [
                        {"instrumentId": b_lin["instrumentId"], "symbol": b_lin["symbol"], "base": "BTC", "last": 100_000.0, "oi": None, "funding8h": 0.01}
                    ],
                    ("okx", "swap"): [
                        {"instrumentId": okx_lin["instrumentId"], "symbol": okx_lin["symbol"], "base": "BTC", "last": 100_000.0, "oi": 55_000_000.0, "funding8h": 0.01}
                    ],
                }

            async def refresh_crypto_snapshot_if_stale(self, venue: str, market_type: str = "spot", *, ttl_seconds: float = 10.0, wait: bool = False, timeout: float = 8.0) -> bool:
                refresh_calls.append((venue, ttl_seconds))
                return True

        market.board = _StubBoard()

        async def _run() -> None:
            _planner._clock = now_ns
            _renderer._clock = now_ns
            it = crypto_aggregate.aggregate_session(
                market,
                {"coin": "BTC", "metric": "open_interest", "timeframe": "1h", "marginScope": "all_perp"},
                poll_interval_s=0.01,
            )
            evs = []
            async for ev in it:
                evs.append(ev)
                if len(evs) == 4:
                    break
            await it.aclose()
            # Tick 1 (append): Binance polled ($110M, NOT zeroed from snapshot!) + OKX ($55M) = $165M
            assert evs[2]["type"] == "append"
            assert evs[2]["columns"]["oiUsd"] == [pytest.approx(165_000_000.0)]
            # Tick 2 (update): OKX per-symbol poll updated to $65M -> $175M, with ZERO 400-symbol board refreshes!
            assert evs[3]["type"] == "update"
            assert evs[3]["row"]["oiUsd"] == pytest.approx(175_000_000.0)
            assert bn_oi_polls >= 2
            assert refresh_calls == []

        asyncio.run(_run())
    finally:
        identity.close()


def test_aggregated_oi_handles_fill_too_large_and_trims_default_long_window_to_recent_overlap(tmp_path: Path) -> None:
    """Browser acceptance P0 fix: 1D default 200d OI never crashes on single-venue fill_too_large and trims to
    cliff-free recent multi-venue overlap when explicit start is omitted, while explicit start stays strict."""
    end_ns = T0 + 200 * DAY_NS
    start_ns = T0
    # OKX covers all 200 days; Binance & Gate cover only recent 30 days (15% of 200d); KuCoin covers recent 6 days.
    ts_200 = np.asarray([start_ns + i * DAY_NS for i in range(200)], dtype=np.int64)
    ts_30 = ts_200[-30:]
    ts_6 = ts_200[-6:]
    venue_series = {
        "okx": {"time": ts_200, "oiUsd": np.full(200, 4_000_000_000.0), "oiCoin": np.full(200, 40_000.0), "unitPrice": 100_000.0},
        "binance": {"time": ts_30, "oiUsd": np.full(30, 8_000_000_000.0), "oiCoin": np.full(30, 80_000.0), "unitPrice": 100_000.0},
        "gate": {"time": ts_30, "oiUsd": np.full(30, 1_000_000_000.0), "oiCoin": np.full(30, 10_000.0), "unitPrice": 100_000.0},
        "kucoin": {"time": ts_6, "oiUsd": np.full(6, 200_000_000.0), "oiCoin": np.full(6, 2_000.0), "unitPrice": 100_000.0},
    }

    # 1. Explicit start (allow_recent_overlap=False): strict 95% gate excludes 30d venues (< 2 venues)
    strict = crypto_aggregate.compute_local_sum_aggregate_series(
        coin="BTC", metric="open_interest", timeframe="1d", start=start_ns, end=end_ns,
        venue_series=venue_series, allow_recent_overlap=False,
    )
    assert strict["includedVenues"] == ["okx"]
    assert strict["columns"]["time"] == []
    assert strict["warnings"] and "open_interest" not in strict["warnings"][0]

    # 2. Default chart window (allow_recent_overlap=True): trims cleanly to 30d overlap of Binance+Gate+OKX (no cliff, excludes 6d KuCoin!)
    trimmed = crypto_aggregate.compute_local_sum_aggregate_series(
        coin="BTC", metric="open_interest", timeframe="1d", start=start_ns, end=end_ns,
        venue_series=venue_series, allow_recent_overlap=True,
    )
    assert trimmed["includedVenues"] == ["binance", "gate", "okx"]
    assert len(trimmed["columns"]["time"]) == 30
    assert trimmed["columns"]["oiUsd"][0] == pytest.approx(13_000_000_000.0)
    assert any(e["venueId"] == "kucoin" for e in trimmed["excludedVenues"])

    # 3. _safe_page_fill catches fill_too_large (estimatedRequests=172), shrinks start, and succeeds on retry
    seen_starts: list[int] = []

    class _FakeData:
        async def page(self, clean, series, *, start, end, limit, fill, raise_on_problem):
            seen_starts.append(start)
            if fill == "await" and (end - start) > 60 * DAY_NS:
                raise MarketError("fill_too_large", "too many requests", details={"estimatedRequests": 172})
            return {"columns": {"time": [str(end - DAY_NS)], "valueQuote": [8_000_000_000.0], "value": [80_000.0]}}

    inst = _make_perp(venue="binance", symbol="BTC/USDT:USDT", native_id="BTCUSDT")
    ser = market_data_series(MarketInstrument.from_wire(inst), "open_interest", timeframe="5m")
    res = asyncio.run(
        crypto_aggregate._safe_page_fill(
            SimpleNamespace(data=_FakeData()), inst, ser,
            start=start_ns, end=end_ns, limit=5000, fill_mode="await", min_step_ns=DAY_NS,
        )
    )
    assert len(seen_starts) == 2
    assert seen_starts[1] > seen_starts[0]
    assert len(res["columns"]["time"]) == 1

    # 4. Concurrent multi-venue aggregate_series isolates a stalled venue via per-venue timeout without hanging fast venues
    market, store, registry, _planner, _renderer = _mini_market(tmp_path / "timeout_iso")
    from modules.market.backend.identity import IdentityStore

    identity = IdentityStore(tmp_path / "timeout_iso" / "identity.sqlite")
    market.identity = identity
    try:
        bn = _make_perp(venue="binance", symbol="BTC/USDT:USDT", native_id="BTCUSDT")
        okx = _make_perp(venue="okx", symbol="BTC/USDT:USDT", native_id="BTC-USDT-SWAP")
        slow = _make_perp(venue="kraken", symbol="BTC/USDT:USDT", native_id="PI_XBTUSD")
        identity.upsert_contracts("binance", [bn])
        identity.upsert_contracts("okx", [okx])
        identity.upsert_contracts("kraken", [slow])
        for vid in ("binance", "okx", "kraken"):
            src = _StubSource(market, vid, coverage([], concurrency=1, rpm=None))
            registry.add(src)
            registry.entries[vid].coverage = src._cov

        t_grid = np.asarray([T0 + i * DAY_NS for i in range(5)], dtype=np.int64)
        for vid, inst in (("binance", bn), ("okx", okx)):
            store.write(
                SeriesKey(inst["instrumentId"], "funding_rate", "last", "continuous", None),
                {"time": t_grid, "rate": np.full(5, 0.0001), "intervalHours": np.full(5, 8.0)},
                fetched=[(T0, T0 + 5 * DAY_NS)],
                source=vid,
            )

        orig_page = market.data.page

        async def _stalling_page(clean, series, **kwargs):
            if clean.get("venueId") == "kraken" and kwargs.get("fill") == "await":
                await asyncio.sleep(5.0)
            return await orig_page(clean, series, **kwargs)

        market.data.page = _stalling_page  # type: ignore[method-assign]
        res_fast = asyncio.run(
            crypto_aggregate.read_crypto_aggregate_series(
                market,
                {
                    "coin": "BTC", "metric": "funding_rate", "timeframe": "1d",
                    "start": str(T0), "end": str(T0 + 5 * DAY_NS), "fill": "await",
                    "_venueTimeoutSeconds": 0.15,
                },
            )
        )
        assert res_fast["includedVenues"] == ["binance", "okx"]
        assert len(res_fast["columns"]["time"]) == 5
    finally:
        identity.close()


