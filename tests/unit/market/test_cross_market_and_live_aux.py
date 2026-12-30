"""Unit tests for Market M3 (multi-row price basis), M6 (Crypto Spot available lists), and Part B.1 (live_aux ratios)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from modules.market.backend import live_aux
from modules.market.backend.board_services.instrument_detail import InstrumentDetailService
from modules.market.backend.board_services.overview import BoardOverviewService
from modules.market.backend.data_plan import Planner
from modules.market.backend.data_render import SeriesRenderer
from modules.market.backend.routing import Registry
from modules.market.backend.sources.crypto import CryptoSource
from modules.market.backend.sources.yahoo import YahooSource
from modules.market.backend.store import SeriesStore
from vocabulary.instruments import MarketInstrument, market_data_series


def _build_real_registry(tmp_path: Path) -> tuple[Registry, SimpleNamespace]:
    store = SeriesStore(tmp_path / "store")
    registry = Registry(tmp_path)
    market = SimpleNamespace(
        store=store,
        registry=registry,
        root=tmp_path,
        egress=None,
        identity=None,
        source_ref=lambda sid: {"sourceId": sid, "name": sid} if sid else None,
    )
    crypto = CryptoSource(market)
    yahoo = YahooSource(market)
    registry.add(crypto)
    registry.add(yahoo)

    async def _describe_all() -> None:
        for sid in ("binance", "okx", "bybit", "gate", "bitget", "htx", "kucoin", "mexc", "deribit", "kraken", "hyperliquid"):
            registry.entries[sid].coverage = await crypto.describe(sid)
        registry.entries["yfinance"].coverage = await yahoo.describe("yfinance")

    asyncio.run(_describe_all())
    return registry, market


def test_live_aux_registers_ratio_capabilities_as_history_only_stored() -> None:
    ratios = (
        "long_short_account_ratio",
        "top_trader_account_ratio",
        "top_trader_position_ratio",
        "taker_volume",
    )
    for cap in ratios:
        assert cap in live_aux.OBSERVATIONS
        assert live_aux.KIND[cap] == cap
        assert cap in live_aux.STORED

    async def _run() -> None:
        statuses: list[str] = []
        followed = False
        inst = MarketInstrument(
            venueId="binance",
            symbol="BTC/USDT:USDT",
            displaySymbol="BTC/USDT:USDT",
            marketType="swap",
            assetClass="crypto",
            base="BTC",
            quote="USDT",
            settle="USDT",
            contractOrientation="linear",
            calendarId="24_7",
            currency="USDT",
        ).wire_dict()
        series = market_data_series(MarketInstrument.from_wire(inst), "long_short_account_ratio")

        class FakeMarket:
            registry = SimpleNamespace(
                entries={"binance": SimpleNamespace(descriptor={"supports": ["history", "live"]})},
                row=lambda sid, rec, kind: {"live": "none"},
            )
            data = SimpleNamespace(
                plan=lambda rec, ser, env_arg, environment="live": SimpleNamespace(period={"timeframe": "5m"}, base="5m", source_id="binance", key=None),
            )

        sessions = SimpleNamespace(market=FakeMarket())
        sess = live_aux.AuxSession(sessions, ("k",), inst, series, "live", 10, 0, "binance")

        orig_set_status = sess.set_status

        def _capture_status(state: str, problem=None):
            statuses.append(state)
            orig_set_status(state, problem)

        async def _fake_follow():
            nonlocal followed
            followed = True

        sess.set_status = _capture_status  # type: ignore[method-assign]
        sess._follow_stored = _fake_follow  # type: ignore[method-assign]
        await sess.begin()
        if sess.follower is not None:
            await sess.follower
        assert "history_only" in statuses
        assert followed is True
        assert sess.task is None

    asyncio.run(_run())


def test_crypto_spot_available_lists_exclude_perp_only_presets() -> None:
    fake_board = SimpleNamespace(
        market=SimpleNamespace(
            screens=SimpleNamespace(all=lambda ws: []),
            watchlists=SimpleNamespace(all=lambda: []),
        )
    )
    svc = BoardOverviewService(fake_board)
    spot_ids = {item["id"] for item in svc._build_available_lists("crypto", None, crypto_mtype="spot")}
    swap_ids = {item["id"] for item in svc._build_available_lists("crypto", None, crypto_mtype="swap")}

    assert "preset:crypto_gainers" in spot_ids
    assert "preset:crypto_market_cap" in spot_ids
    assert "preset:crypto_highest_funding" not in spot_ids
    assert "preset:crypto_oi" not in spot_ids

    assert "preset:crypto_highest_funding" in swap_ids
    assert "preset:crypto_oi" in swap_ids


def test_real_registry_multi_row_price_bases_detail_and_coverage(tmp_path: Path) -> None:
    registry, market = _build_real_registry(tmp_path)
    svc = InstrumentDetailService(SimpleNamespace(market=market))
    planner = Planner(market)
    renderer = SeriesRenderer(market, planner, SimpleNamespace(_locks={}, _coord=SimpleNamespace(is_active=lambda k: False)))

    # All 8 mark/index REST crypto venues (including multi-row Bybit, Gate, Bitget, HTX, KuCoin, MEXC)
    # must expose mark & index in Registry.price_bases, InstrumentDetailService._supports_price_basis,
    # Planner.probe_bars, and read_coverage items.
    for venue in ("binance", "okx", "bybit", "gate", "bitget", "htx", "kucoin", "mexc"):
        perp = MarketInstrument(
            venueId=venue,
            symbol="BTC/USDT:USDT",
            displaySymbol="BTC/USDT:USDT",
            marketType="swap",
            assetClass="crypto",
            base="BTC",
            quote="USDT",
            settle="USDT",
            contractOrientation="linear",
            calendarId="24_7",
            currency="USDT",
        ).wire_dict()
        bases = registry.price_bases(perp, "bars", history=True)
        assert "mark" in bases and "index" in bases, f"{venue} missing mark/index in {bases}"
        assert svc._supports_price_basis(perp) is True, f"{venue} detail must support price basis"
        # Synthesized record (instrumentId=None) also works through real Registry
        assert svc._supports_price_basis({**perp, "instrumentId": None}) is True
        assert planner.probe_bars(perp, "1h", "24_7", planner.now(), price_basis="mark") is not None
        cov = renderer.coverage_items(perp, wanted={"ohlcv"})
        cov_1m = next(item for item in cov if item["timeframe"] == "1m")
        assert "mark" in (cov_1m["available"].get("priceBases") or ()), f"{venue} 1m coverage missing mark"
        assert "index" in (cov_1m["available"].get("priceBases") or ()), f"{venue} 1m coverage missing index"
        cov_1s = [item for item in cov if item["timeframe"] == "1s"]
        for item in cov_1s:
            assert item["available"].get("priceBases") == ["last"], f"{venue} 1s should stay last-only"

    # Venues without mark/index candles (Deribit, Kraken, Hyperliquid) must NOT falsely claim mark/index
    for venue in ("deribit", "kraken", "hyperliquid"):
        perp = MarketInstrument(
            venueId=venue,
            symbol="BTC/USDT:USDT",
            displaySymbol="BTC/USDT:USDT",
            marketType="swap",
            assetClass="crypto",
            base="BTC",
            quote="USDT",
            settle="USDT",
            contractOrientation="linear",
            calendarId="24_7",
            currency="USDT",
        ).wire_dict()
        assert svc._supports_price_basis(perp) is False, f"{venue} must not report mark/index"

    # Spot token containing "SWAP" in its ticker must NOT enable mark/index basis
    swap_token = MarketInstrument(
        venueId="binance",
        symbol="SWAP/USDT",
        displaySymbol="SWAP/USDT",
        marketType="spot",
        assetClass="crypto",
        base="SWAP",
        quote="USDT",
        calendarId="24_7",
        currency="USDT",
    ).wire_dict()
    assert svc._supports_price_basis(swap_token) is False

    # Yahoo commodity/rate futures (CL=F, 2YY=F) must NOT enable crypto mark/index basis
    for sym, ac in (("CL=F", "commodity"), ("2YY=F", "rate")):
        fut = {
            "instrumentId": f"us:{sym}",
            "venueId": "US",
            "symbol": sym,
            "identityVersion": 2,
            "assetClass": ac,
            "marketType": "future",
            "calendarId": "XNYS",
        }
        assert svc._supports_price_basis(fut) is False
        assert svc._supports_price_basis({**fut, "instrumentId": None}) is False
