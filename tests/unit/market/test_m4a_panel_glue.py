"""Wave 2b Block D tests: Market backend glue seams for Milestone M4A.

Covers:
1. SourceAdmin.source_category() honors explicit descriptor['category'] (coinalyze -> 'crypto', coinglass -> 'paid').
2. BoardOverviewService.overview() for scope='perp:all' returns aggregateRows, aggregateLists, collisions,
   oiCoverage, scopes, benchmarks, breadth, mapGroups/oiMapGroups/capMapGroups, globalStats, news;
   single-venue perpetual scope returns lsRatios with zero disclaimer fields.
3. Panel recording routes (recordings, start_recording, stop_recording) cleanly support scope='exchange' | 'instrument',
   venueId, marketType ('swap', 'swap_cm'), kind='liquidations', and connection-based liveness (never false stall
   when connected with 0 liquidations).
4. parity.json keeps start_recording / stop_recording strictly userOnly.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from modules.market.backend.admin import SourceAdmin
from modules.market.backend.board_data import BoardService
from modules.market.backend.common import NS
from modules.market.backend.identity import IdentityStore
from modules.market.backend.panel import Panel
from modules.market.backend.panel_parts import recordings as recordings_panel
from modules.market.backend.routing import Registry
from modules.market.backend.sources.coinalyze import CoinalyzeSource
from modules.market.backend.sources.coinglass import CoinGlassSource
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.store import SeriesStore
from vocabulary.instruments import MarketInstrument


class _StubIntelStore:
    def query(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    def provider_switches(self, _lang: str) -> list[dict[str, Any]]:
        return []

    def query_crypto_news(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return []


class _StubNamedStore:
    def all(self, *_args: Any) -> list[dict[str, Any]]:
        return []


class _StubMarket:
    """Minimal real-Store + real-Identity + real-Registry Market fixture for glue seam tests."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.ctx = None
        self.egress = SimpleNamespace()
        self.store = SeriesStore(root / "series")
        self.identity = IdentityStore(root / "identity.sqlite")
        self.registry = Registry(root / "sources")
        self.admin = SourceAdmin(self)
        self.intel = SimpleNamespace(store=_StubIntelStore())
        self.workspace_store = SimpleNamespace(get_meta=lambda _k: None)
        self.screens = _StubNamedStore()
        self.watchlists = _StubNamedStore()
        self.board = BoardService(self)
        self.sessions = None
        self.panel = Panel(self)
        self._net_cfg: dict[str, Any] = {}

    def track_task(self, task: Any) -> Any:
        return task

    def source_ref(self, source_id: str) -> dict[str, str]:
        entry = self.registry.entry(source_id)
        return {"sourceId": source_id, "name": entry.descriptor["name"]}

    def source_network_view(self, _source_id: str) -> dict[str, Any]:
        return {"mode": "global", "protocol": "http", "host": "", "port": 0, "username": "", "passwordConfigured": False}


def test_source_category_honors_explicit_descriptor_category(tmp_path: Path) -> None:
    market = _StubMarket(tmp_path)
    market.registry.add(CoinalyzeSource(market))
    market.registry.add(CoinGlassSource(market))
    market.registry.add(CryptoSource(market))

    # Coinalyze declares category='crypto' with no 'bars' kind — must NOT fall into 'reference'!
    assert market.admin.source_category("coinalyze") == "crypto"
    assert market.admin.row("coinalyze")["category"] == "crypto"

    # CoinGlass declares category='paid' & paid=True -> 'paid'
    assert market.admin.source_category("coinglass") == "paid"
    assert market.admin.row("coinglass")["category"] == "paid"

    # Standard exchange without explicit category still routes to 'crypto'
    assert market.admin.source_category("binance") == "crypto"


def test_overview_perp_all_and_single_venue_ls_ratios(tmp_path: Path) -> None:
    market = _StubMarket(tmp_path)
    crypto_src = CryptoSource(market)
    market.registry.add(crypto_src)
    # Seed two enabled perp venues (binance + okx) with BTC and ETH contracts.
    btc_bn = MarketInstrument(
        instrumentId=None,
        identityVersion=1,
        venueId="binance",
        symbol="BTC/USDT:USDT",
        displaySymbol="BTC/USDT:USDT",
        marketType="swap",
        assetClass="crypto",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contractOrientation="linear",
        contractSize="1",
        calendarId="24_7",
        adjustmentEligible=False,
        nativeId="BTCUSDT",
    ).wire_dict()
    btc_okx = MarketInstrument(
        instrumentId=None,
        identityVersion=1,
        venueId="okx",
        symbol="BTC/USDT:USDT",
        displaySymbol="BTC/USDT:USDT",
        marketType="swap",
        assetClass="crypto",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contractOrientation="linear",
        contractSize="0.01",
        calendarId="24_7",
        adjustmentEligible=False,
        nativeId="BTC-USDT-SWAP",
    ).wire_dict()
    eth_bn = MarketInstrument(
        instrumentId=None,
        identityVersion=1,
        venueId="binance",
        symbol="ETH/USDT:USDT",
        displaySymbol="ETH/USDT:USDT",
        marketType="swap",
        assetClass="crypto",
        base="ETH",
        quote="USDT",
        settle="USDT",
        contractOrientation="linear",
        contractSize="1",
        calendarId="24_7",
        adjustmentEligible=False,
        nativeId="ETHUSDT",
    ).wire_dict()

    bn_btc_id, bn_eth_id = market.identity.upsert_contracts("binance", [btc_bn, eth_bn])
    (okx_btc_id,) = market.identity.upsert_contracts("okx", [btc_okx])

    market.board._crypto_snapshots[("binance", "swap")] = [
        {
            "instrumentId": bn_btc_id,
            "symbol": "binance:BTC/USDT:USDT",
            "code": "binance:BTC/USDT:USDT",
            "name": "BTC/USDT:USDT",
            "base": "BTC",
            "venue": "binance",
            "market": "CR",
            "kind": "perp",
            "assetClass": "crypto",
            "ccy": "USDT",
            "dp": 2,
            "last": 90_000.0,
            "pct": 2.4,
            "turnover": 5_000_000_000.0,
            "oi": 4_000_000_000.0,
            "funding8h": 0.012,
            "fundingAnnual": 13.14,
            "basisPct": 0.04,
            "lsRatio": 1.85,
            "liqCovered24h": True,
            "liqLong24hUsd": 22_000_000.0,
            "liqShort24hUsd": 14_000_000.0,
        },
        {
            "instrumentId": bn_eth_id,
            "symbol": "binance:ETH/USDT:USDT",
            "code": "binance:ETH/USDT:USDT",
            "name": "ETH/USDT:USDT",
            "base": "ETH",
            "venue": "binance",
            "market": "CR",
            "kind": "perp",
            "assetClass": "crypto",
            "ccy": "USDT",
            "dp": 2,
            "last": 3_100.0,
            "pct": -1.2,
            "turnover": 2_000_000_000.0,
            "oi": 1_500_000_000.0,
            "funding8h": -0.005,
            "fundingAnnual": -5.48,
            "basisPct": -0.02,
            "lsRatio": 0.72,
        },
    ]
    market.board._crypto_snapshots[("okx", "swap")] = [
        {
            "instrumentId": okx_btc_id,
            "symbol": "okx:BTC/USDT:USDT",
            "code": "okx:BTC/USDT:USDT",
            "name": "BTC/USDT:USDT",
            "base": "BTC",
            "venue": "okx",
            "market": "CR",
            "kind": "perp",
            "assetClass": "crypto",
            "ccy": "USDT",
            "dp": 2,
            "last": 90_050.0,
            "pct": 2.5,
            "turnover": 2_500_000_000.0,
            "oi": 2_000_000_000.0,
            "funding8h": 0.008,
            "fundingAnnual": 8.76,
            "basisPct": 0.03,
            "lsRatio": 1.42,
        },
    ]

    # 1. scope="perp:all" routes through CryptoBoardService.perp_all_overview()
    perp_all = asyncio.run(market.board.overview({"market": "crypto", "scope": "perp:all"}, None))
    assert perp_all["activeScope"] == "perp:all"
    assert perp_all["scopes"][0]["id"] == "perp:all"
    assert isinstance(perp_all["aggregateRows"], list) and len(perp_all["aggregateRows"]) == 2
    btc_agg = next(r for r in perp_all["aggregateRows"] if r["coin"] == "BTC")
    assert btc_agg["oiUsd"] == pytest.approx(6_000_000_000.0)
    assert btc_agg["defaultInstrumentId"] == bn_btc_id
    assert len(btc_agg["venues"]) == 2
    assert set(perp_all["aggregateLists"].keys()) == {"topOi", "fundingArb", "crowdedLeverage", "topLiquidations"}
    assert "collisions" in perp_all
    assert "oiCoverage" in perp_all
    assert "oiMapGroups" in perp_all and len(perp_all["oiMapGroups"]) > 0
    assert "benchmarks" in perp_all and "breadth" in perp_all and "news" in perp_all

    # 2. Single-venue perpetual scope includes active L/S ratio leaderboard with ZERO disclaimer metadata
    single_bn = asyncio.run(market.board.overview({"market": "crypto", "scope": "perp:binance"}, None))
    assert single_bn["activeScope"] == "perp:binance"
    ls = single_bn["lsRatios"]
    assert set(ls.keys()) == {"crowdedLongs", "crowdedShorts"}
    assert ls["crowdedLongs"][0]["base"] == "BTC"
    assert ls["crowdedShorts"][0]["base"] == "ETH"
    assert "covered" not in ls and "total" not in ls


def test_panel_exchange_recording_start_stop_and_listening_liveness(tmp_path: Path) -> None:
    started_calls: list[tuple[str, str, str]] = []
    stopped_ids: list[str] = []
    active_recs: dict[str, dict[str, Any]] = {}

    class _StubMicrostructure:
        def list_recordings(self) -> list[dict[str, Any]]:
            return list(active_recs.values())

        async def start_exchange_recording(self, venue: str, market_type: str, *, kind: str = "liquidations") -> dict[str, Any]:
            started_calls.append((venue, market_type, kind))
            rec_id = f"venue__{venue}__{market_type}__{kind}"
            rec = {
                "id": rec_id,
                "scope": "exchange",
                "instrumentId": None,
                "symbol": f"{venue}:{market_type}",
                "venue": venue,
                "marketType": market_type,
                "kind": kind,
                "active": True,
                "connected": True,
                "rows": 0,
                "bytes": 0,
                "symbolsCount": 0,
                "gaps": 0,
                "createdAt": "2026-01-01T00:00:00+00:00",
                "lastAt": None,
                "error": None,
            }
            active_recs[rec_id] = rec
            return rec

        async def stop_recording(self, rec_id: str) -> dict[str, Any]:
            stopped_ids.append(rec_id)
            active_recs.pop(rec_id, None)
            return {"id": rec_id, "stopped": True}

    market = _StubMarket(tmp_path)
    market.microstructure = _StubMicrostructure()

    # Start using venueId (Binance COIN-M: canonical swap_inverse, also normalizing legacy swap_cm)
    res_start = asyncio.run(
        recordings_panel.start_recording_panel(
            market,
            {"scope": "exchange", "venueId": "binance", "marketType": "swap_cm", "kind": "liquidations"},
            None,
        )
    )
    assert started_calls == [("binance", "swap_inverse", "liquidations")]
    assert len(res_start["recordings"]) == 1
    row = res_start["recordings"][0]
    assert row["id"] == "venue__binance__swap_inverse__liquidations"
    assert row["scope"] == "exchange"
    assert row["venueId"] == "binance"
    assert row["connected"] is True
    # Quiet liquidation stream with 0 rows hours later MUST NOT report stalled=True!
    enriched_later = recordings_panel.list_recordings_enriched(market, now=1_800_000_000 * NS)
    assert enriched_later[0]["stalled"] is False

    # Disconnected liquidation stream DOES report stalled=True
    active_recs["venue__binance__swap_inverse__liquidations"]["connected"] = False
    enriched_disc = recordings_panel.list_recordings_enriched(market, now=1_800_000_000 * NS)
    assert enriched_disc[0]["stalled"] is True

    # Stop by exchange selector (without explicit id, with orientation="inverse") works cleanly too
    res_stop = asyncio.run(
        recordings_panel.stop_recording_panel(
            market,
            {"scope": "exchange", "venueId": "binance", "marketType": "swap", "orientation": "inverse", "kind": "liquidations"},
        )
    )
    assert res_stop["stopped"] is True
    assert stopped_ids == ["venue__binance__swap_inverse__liquidations"]
    assert res_stop["recordings"] == []


def test_parity_keeps_recording_strictly_user_only() -> None:
    parity_path = Path(__file__).resolve().parents[3] / "modules" / "market" / "parity.json"
    parity = json.loads(parity_path.read_text(encoding="utf-8"))
    assert "userOnly" in parity["panel:start_recording"]
    assert "actions" not in parity["panel:start_recording"]
    assert "liquidation" in parity["panel:start_recording"]["userOnly"].lower() or "爆仓" in parity["panel:start_recording"]["userOnly"]
    assert "userOnly" in parity["panel:stop_recording"]
    assert "actions" not in parity["panel:stop_recording"]
