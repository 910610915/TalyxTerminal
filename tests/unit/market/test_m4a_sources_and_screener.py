"""Wave 2a Block A comprehensive tests for Milestone M4A.

Covers:
1. Multi-exchange Long/Short ratios & polling (Binance, Bybit cursor pagination, Gate contract_stats
   4 ratios + 5m periodic liquidations + 30s live OI, Bitget 4 ratios).
2. 5-venue thin WsPool liquidation streams (Binance UM/CM, Gate !all + REST, Bybit position-side,
   Bitget position-side + REST cursor) & 3-venue exchange-wide recording (Binance, OKX, Gate).
3. Tardis tick liquidations (order-side polarity incl. Bybit + okex-swap contractSize 100x fix).
4. Coinalyze (free key, supplement, batch cost=len(symbols), future-markets mapping, *.A aggregate).
5. CoinGlass v4 (paid, supplement, CG-API-KEY, HTTP-200 code=="403" -> "unsupported" NEVER "forbidden",
   aggregate fallback to Coinalyze).
6. Board (scope="perp:all" across all 10 perp venues, Binance Top-80 OI poller, active L/S leaderboard
   with zero disclaimer fields) & Detail (basisPct, omit unsupported ratios, honest 24h vs partial liq,
   globalOiShare).
7. Screener (OI timeframe="5m" fix, 4 ratio fields, >=90% 24h liq guard, preset:crypto_crowded_longs,
   fast-filter-first post-filter on-demand ratio hydration + SeriesStore caching).
"""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from modules.market.backend import (
    crypto_aggregate,
    display,
    network,
    screener_formula,
)
from modules.market.backend.app import _official_source_classes
from modules.market.backend.board_data import BoardService
from modules.market.backend.common import DAY_NS, NS, MarketError
from modules.market.backend.microstructure_parts import daily_store
from modules.market.backend.routing import PRIORITY, QUOTES, Registry
from modules.market.backend.screener import Screener
from modules.market.backend.screener_parts.output import (
    compile_screen_request,
    evaluate_formula_screen,
)
from modules.market.backend.screener_parts.presets import PRESETS_BY_ID
from modules.market.backend.screener_parts.snapshots import load_columnar_data
from modules.market.backend.sources import (
    coinalyze,
    coinglass,
    crypto_derivatives,
    tardis,
)
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.crypto import FUNDING_VENUES, CryptoSource
from modules.market.backend.store import SeriesKey, SeriesStore
from vocabulary.instruments import MarketInstrument

HOUR_NS = 3600 * NS
MIN_NS = 60 * NS
MS = 1_000_000
T0 = 1_735_689_600 * NS  # 2025-01-01T00:00:00Z


def _make_perp(
    venue: str = "binance",
    symbol: str = "BTC/USDT:USDT",
    *,
    base: str = "BTC",
    quote: str = "USDT",
    settle: str = "USDT",
    orientation: str = "linear",
    contract_size: str = "1",
    native_id: str = "BTCUSDT",
) -> dict[str, Any]:
    return MarketInstrument(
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
    ).wire_dict()


class _FakeWsMsg:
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
        self.incoming.put_nowait(_FakeWsMsg("", "CLOSED"))


class _FakeEgress:
    def __init__(self, json_handler=None, req_handler=None) -> None:
        self.json_handler = json_handler
        self.req_handler = req_handler
        self.json_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.req_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.sockets: list[tuple[str, str, _FakeWs]] = []

    async def json(self, source_id: str, url: str, **kwargs):
        self.json_calls.append((source_id, url, kwargs))
        if self.json_handler is not None:
            return await self.json_handler(source_id, url, **kwargs)
        return {}

    async def request(self, source_id: str, url: str, **kwargs):
        self.req_calls.append((source_id, url, kwargs))
        if self.req_handler is not None:
            return await self.req_handler(source_id, url, **kwargs)
        return 200, b"{}", {}

    async def websocket(self, source_id: str, url: str, heartbeat: float = 6.0):
        del heartbeat
        ws = _FakeWs()
        self.sockets.append((source_id, url, ws))
        return ws


def _stub_market(tmp_path: Path, egress: Any = None, records: list[dict[str, Any]] | None = None):
    store = SeriesStore(tmp_path)
    registry = Registry(tmp_path)
    rec_by_id = {r["instrumentId"]: r for r in (records or ())}
    secrets: dict[str, str] = {}

    async def _secret_get(k: str) -> str | None:
        return secrets.get(k)

    async def _secrets_set(k: str, v: str | None) -> None:
        if v is None:
            secrets.pop(k, None)
        else:
            secrets[k] = v

    async def _secret_configured(k: str) -> bool:
        return k in secrets

    market = SimpleNamespace(
        ctx=None,
        root=tmp_path,
        store=store,
        registry=registry,
        egress=egress or _FakeEgress(),
        identity=SimpleNamespace(
            revision=1,
            record=lambda iid: rec_by_id.get(iid),
            find_code=lambda v, s: next(
                (r["instrumentId"] for r in rec_by_id.values() if r["venueId"] == v and r["symbol"] == s),
                None,
            ),
            db=lambda: SimpleNamespace(execute=lambda *a, **kw: SimpleNamespace(fetchall=lambda: [])),
            industries=lambda _ids: {},
            external_ids=lambda iid: {},
            codes=lambda iid: [],
        ),
        research=SimpleNamespace(
            stored=lambda *a, **kw: None,
            documents={"classification": SimpleNamespace(ids=lambda: []), "market_cap": SimpleNamespace(read=lambda _iid: None)},
        ),
        intel=SimpleNamespace(
            store=SimpleNamespace(
                provider_switches=lambda _lang: [],
                query=lambda **kw: [],
                query_crypto_news=lambda *a, **kw: [],
            ),
            refresh_flashes_if_stale=lambda *a, **kw: asyncio.sleep(0),
            refresh_instrument_filings_if_stale=lambda *a, **kw: asyncio.sleep(0),
            _can_refresh=lambda _url: False,
        ),
        merged=SimpleNamespace(ensure_synced=lambda: None, daily_dir=tmp_path / "daily", factors_path=tmp_path / "factors.parquet"),
        actions=SimpleNamespace(factors=lambda *a, **kw: (np.empty(0), np.empty(0), np.empty(0))),
        quotes=SimpleNamespace(feeds={}),
        screens=SimpleNamespace(all=lambda _ws: []),
        watchlists=SimpleNamespace(all=lambda: []),
        secrets=secrets,
        secret_get=_secret_get,
        secrets_set=_secrets_set,
        secret_configured=_secret_configured,
        source_ref=lambda sid: {"sourceId": sid, "name": display.place_name(sid)} if sid else None,
        track_task=lambda task: task,
        public=SimpleNamespace(
            spelling=lambda rec: f"{rec['venueId']}:{rec['symbol']}",
            record=lambda _sym: None,
        ),
    )
    market.board = BoardService(market)
    return market


# ── 1. Multi-exchange ratios, Gate 5m periodic liq & Gate 30s live OI ──────


def test_bybit_gate_bitget_binance_ratios_and_gate_live_oi(tmp_path: Path) -> None:
    async def _json_handler(source_id: str, url: str, params: dict | None = None, **_kw):
        params = params or {}
        if source_id == "bybit" and "account-ratio" in url:
            if not params.get("cursor"):
                return {
                    "retCode": 0,
                    "result": {
                        "list": [
                            {"symbol": "BTCUSDT", "buyRatio": "0.60", "sellRatio": "0.40", "timestamp": str((T0 + 10 * MIN_NS) // MS)},
                            {"symbol": "BTCUSDT", "buyRatio": "0.75", "sellRatio": "0.25", "timestamp": str((T0 + 5 * MIN_NS) // MS)},
                        ],
                        "nextPageCursor": "page-2",
                    },
                }
            return {
                "retCode": 0,
                "result": {
                    "list": [
                        {"symbol": "BTCUSDT", "buyRatio": "0.50", "sellRatio": "0.50", "timestamp": str(T0 // MS)},
                    ],
                    "nextPageCursor": "",
                },
            }
        if source_id == "gate" and "/contracts/" in url:
            return {
                "name": "BTC_USDT",
                "position_size": 510_000,
                "quanto_multiplier": "0.0001",
                "mark_price": "95000",
            }
        if source_id == "gate" and "contract_stats" in url:
            return [
                {
                    "time": T0 // NS,
                    "lsr_account": 1.42,
                    "top_lsr_account": 1.65,
                    "top_lsr_size": 1.88,
                    "lsr_taker": 0.91,
                    "open_interest": 500_000,
                    "open_interest_usd": 4_750_000.0,
                    "long_liq_usd": 125_000.5,
                    "short_liq_usd": 42_000.25,
                },
                {
                    "time": (T0 + 5 * MIN_NS) // NS,
                    "lsr_account": 1.55,
                    "top_lsr_account": 1.70,
                    "top_lsr_size": 1.92,
                    "lsr_taker": 1.15,
                    "open_interest": 510_000,
                    "open_interest_usd": 4_845_000.0,
                    "long_liq_usd": 0.0,
                    "short_liq_usd": 88_000.0,
                },
            ]
        if source_id == "bitget":
            if "futures-long-short" in url:
                return {"code": "00000", "data": [{"ts": str(T0 // MS), "longShortRatio": "1.33"}]}
            if "futures-account-long-short" in url:
                return {"code": "00000", "data": [{"ts": str(T0 // MS), "longShortAccountRatio": "1.77"}]}
            if "futures-position-long-short" in url:
                return {"code": "00000", "data": [{"ts": str(T0 // MS), "longShortPositionRatio": "2.05"}]}
            if "taker-buy-sell" in url:
                return {"code": "00000", "data": [{"ts": str(T0 // MS), "buyVolume": "300", "sellVolume": "100"}]}
        return {}

    egress = _FakeEgress(json_handler=_json_handler)
    market = _stub_market(tmp_path, egress=egress)
    src = CryptoSource(market)

    async def _run() -> None:
        # Coverage declarations: Binance ratios have live="delayed", Gate OI has live="realtime" + periodic/tick liq
        bn_cov = await src.describe("binance")
        bn_ratio_rows = [r for r in bn_cov["rows"] if r["kind"] == "long_short_account_ratio"]
        assert bn_ratio_rows and bn_ratio_rows[0]["live"] == "delayed"
        bn_liq_rows = [r for r in bn_cov["rows"] if r["kind"] == "liquidations"]
        assert bn_liq_rows and bn_liq_rows[0]["granularity"] == "tick" and bn_liq_rows[0]["live"] == "realtime"

        gate_cov = await src.describe("gate")
        gate_oi = [r for r in gate_cov["rows"] if r["kind"] == "open_interest"]
        assert gate_oi and gate_oi[0]["live"] == "realtime"
        gate_liqs = {r["granularity"]: r for r in gate_cov["rows"] if r["kind"] == "liquidations"}
        assert set(gate_liqs) == {"tick", "periodic"}

        # Bybit cursor pagination & buyRatio / sellRatio
        bybit_inst = _make_perp("bybit", "BTC/USDT:USDT", native_id="BTCUSDT")
        bybit_hist = await crypto_derivatives.fetch_bybit_ratio_history(
            src, Target(bybit_inst, []), "long_short_account_ratio", "5m", T0, T0 + 15 * MIN_NS
        )
        assert len(bybit_hist.columns["time"]) == 3
        assert bybit_hist.columns["ratio"].tolist() == pytest.approx([1.0, 3.0, 1.5])

        # Gate contract_stats: all 4 ratios + 5m periodic liquidations + 30s live OI
        gate_inst = _make_perp("gate", "BTC/USDT:USDT", contract_size="0.0001", native_id="BTC_USDT")
        for kind, expected_last in (
            ("long_short_account_ratio", 1.55),
            ("top_trader_account_ratio", 1.70),
            ("top_trader_position_ratio", 1.92),
            ("taker_volume", 1.15),
        ):
            gh = await crypto_derivatives.fetch_gate_contract_stats(
                src, Target(gate_inst, []), kind, "5m", T0, T0 + 10 * MIN_NS
            )
            assert gh.columns["ratio"][-1] == pytest.approx(expected_last)

        gate_liq_5m = await crypto_derivatives.fetch_gate_contract_stats(
            src, Target(gate_inst, []), "liquidations", "5m", T0, T0 + 10 * MIN_NS
        )
        assert gate_liq_5m.columns["longUsd"].tolist() == pytest.approx([125_000.5, 0.0])
        assert gate_liq_5m.columns["shortUsd"].tolist() == pytest.approx([42_000.25, 88_000.0])

        gate_oi_row = await crypto_derivatives.fetch_gate_live_oi(src, Target(gate_inst, []))
        # 510,000 contracts * 0.0001 = 51.0 BTC, valueQuote = 4,845,000 USD
        assert float(gate_oi_row["value"]) == pytest.approx(51.0)
        assert float(gate_oi_row["valueQuote"]) == pytest.approx(4_845_000.0)

        # Bitget all 4 ratios
        bg_inst = _make_perp("bitget", "BTC/USDT:USDT", native_id="BTCUSDT")
        for kind, expected_v in (
            ("long_short_account_ratio", 1.33),
            ("top_trader_account_ratio", 1.77),
            ("top_trader_position_ratio", 2.05),
            ("taker_volume", 3.0),
        ):
            bh = await crypto_derivatives.fetch_bitget_ratio_history(
                src, Target(bg_inst, []), kind, "5m", T0, T0 + 10 * MIN_NS
            )
            assert bh.columns["ratio"][0] == pytest.approx(expected_v)

    asyncio.run(_run())


# ── 2. 5-Venue Liquidation Polarity, Units, Thin WsPool & 3-Venue live_exchange


def test_five_venue_liquidation_polarity_units_ws_and_exchange_wide(tmp_path: Path) -> None:
    bn_um = _make_perp("binance", "BTC/USDT:USDT", orientation="linear", contract_size="1", native_id="BTCUSDT")
    bn_cm = _make_perp("binance", "BTC/USD:BTC", quote="USD", settle="BTC", orientation="inverse", contract_size="100", native_id="BTCUSD_PERP")
    gate_perp = _make_perp("gate", "BTC/USDT:USDT", orientation="linear", contract_size="0.0001", native_id="BTC_USDT")
    bybit_lin = _make_perp("bybit", "BTC/USDT:USDT", orientation="linear", contract_size="1", native_id="BTCUSDT")
    bybit_inv = _make_perp("bybit", "BTC/USD:BTC", quote="USD", settle="BTC", orientation="inverse", contract_size="1", native_id="BTCUSD")
    bitget_perp = _make_perp("bitget", "BTC/USDT:USDT", orientation="linear", contract_size="1", native_id="BTCUSDT")

    # Binance UM: order-side S=="SELL" -> "long", prefers ap (94950) & z (0.5) over p/q
    p_bn_um = crypto_derivatives.parse_binance_liquidation(
        {"e": "forceOrder", "o": {"s": "BTCUSDT", "S": "SELL", "p": "94000", "ap": "94950", "q": "1.0", "z": "0.5", "T": T0 // MS}},
        bn_um,
    )
    assert p_bn_um is not None
    assert p_bn_um["side"] == "long"
    assert p_bn_um["price"] == pytest.approx(94_950.0)
    assert p_bn_um["size"] == pytest.approx(0.5)
    assert p_bn_um["notionalUsd"] == pytest.approx(47_475.0)

    # Binance CM inverse: S=="BUY" -> "short", z=20 contracts * contractSize=100 = $2000 USD
    p_bn_cm = crypto_derivatives.parse_binance_liquidation(
        {"e": "forceOrder", "o": {"s": "BTCUSD_PERP", "S": "BUY", "ap": "100000", "z": "20", "T": T0 // MS}},
        bn_cm,
        inverse=True,
    )
    assert p_bn_cm is not None
    assert p_bn_cm["side"] == "short"
    assert p_bn_cm["notionalUsd"] == pytest.approx(2_000.0)
    assert p_bn_cm["size"] == pytest.approx(0.02)

    # Gate: size < 0 -> "long", abs(size) * contractSize(0.0001) * price
    p_gate = crypto_derivatives.parse_gate_liquidation(
        {"contract": "BTC_USDT", "price": "100000", "size": -500, "time_ms": T0 // MS},
        gate_perp,
    )
    assert p_gate is not None
    assert p_gate["side"] == "long"
    assert p_gate["size"] == pytest.approx(0.05)
    assert p_gate["notionalUsd"] == pytest.approx(5_000.0)

    # Bybit POSITION-side: S=="Buy" -> "long", S=="Sell" -> "short"
    p_byb_l = crypto_derivatives.parse_bybit_liquidation(
        {"T": T0 // MS, "s": "BTCUSDT", "S": "Buy", "v": "0.25", "p": "96000"},
        bybit_lin,
    )
    p_byb_i = crypto_derivatives.parse_bybit_liquidation(
        {"T": T0 // MS, "s": "BTCUSD", "S": "Sell", "v": "5000", "p": "100000"},
        bybit_inv,
    )
    assert p_byb_l is not None and p_byb_l["side"] == "long" and p_byb_l["notionalUsd"] == pytest.approx(24_000.0)
    assert p_byb_i is not None and p_byb_i["side"] == "short" and p_byb_i["notionalUsd"] == pytest.approx(5_000.0) and p_byb_i["size"] == pytest.approx(0.05)

    # Bitget POSITION-side: "buy" -> "long", "sell" -> "short", amount * price
    p_bg = crypto_derivatives.parse_bitget_liquidation(
        {"symbol": "BTCUSDT", "side": "buy", "amount": "0.0638", "price": "100000", "ts": str(T0 // MS)},
        bitget_perp,
    )
    assert p_bg is not None
    assert p_bg["side"] == "long"
    assert p_bg["size"] == pytest.approx(0.0638)
    assert p_bg["notionalUsd"] == pytest.approx(6_380.0)

    # Live WsPool behavior: Binance emits subscribed immediately on connect (no ACK frame!), Gate !all exchange-wide
    async def _json_handler(source_id: str, url: str, params: dict | None = None, **_kw):
        params = params or {}
        if source_id == "bitget" and "liquidations" in url:
            if not params.get("cursor"):
                return {
                    "code": "00000",
                    "data": {
                        "list": [{"symbol": "BTCUSDT", "side": "sell", "amount": "0.1", "price": "95000", "ts": str((T0 + MIN_NS) // MS)}],
                        "cursor": "bg-c2",
                    },
                }
            return {"code": "00000", "data": {"list": [], "cursor": ""}}
        if source_id == "gate" and "liq_orders" in url:
            return [{"time": T0 // NS, "contract": "BTC_USDT", "order_size": 1000, "fill_price": "95000"}]
        return {}

    egress = _FakeEgress(json_handler=_json_handler)
    market = _stub_market(tmp_path, egress=egress, records=[bn_um, bn_cm, gate_perp, bybit_lin, bitget_perp])
    src = CryptoSource(market)
    src._native_id_cache["binance"] = {"BTCUSDT": bn_um, "BTCUSD_PERP": bn_cm}
    src._native_id_cache_at["binance"] = 1e12
    src._native_id_cache["gate"] = {"BTC_USDT": gate_perp}
    src._native_id_cache_at["gate"] = 1e12

    async def _run_streams() -> None:
        # 1. Binance live_exchange UM: emits subscribed IMMEDIATELY before any WS frame arrives!
        bn_gen = src.live_exchange("binance", "swap", "liquidations")
        ev0 = await asyncio.wait_for(bn_gen.__anext__(), timeout=1.0)
        assert ev0 == {"type": "subscribed", "mode": "live"}
        assert egress.sockets[-1][1] == crypto_derivatives.BINANCE_USDM_LIQ_WS
        ws_bn = egress.sockets[-1][2]
        ws_bn.incoming.put_nowait(_FakeWsMsg(json.dumps({
            "e": "forceOrder",
            "o": {"s": "BTCUSDT", "S": "SELL", "ap": "95000", "z": "0.2", "T": T0 // MS},
        })))
        ev1 = await asyncio.wait_for(bn_gen.__anext__(), timeout=1.0)
        assert ev1["type"] == "liquidation"
        assert ev1["side"] == "long"
        assert ev1["instrumentId"] == bn_um["instrumentId"]
        assert float(ev1["notionalUsd"]) == pytest.approx(19_000.0)
        await bn_gen.aclose()

        # 2. Gate live_exchange !all
        gate_gen = src.live_exchange("gate", "swap", "liquidations")
        gate_task = asyncio.create_task(gate_gen.__anext__())
        await asyncio.sleep(0.02)
        ws_gate = egress.sockets[-1][2]
        assert any("!all" in s for s in ws_gate.sent)
        ws_gate.incoming.put_nowait(_FakeWsMsg(json.dumps({
            "channel": "futures.public_liquidates", "event": "subscribe", "result": {"status": "success"},
        })))
        g0 = await asyncio.wait_for(gate_task, timeout=1.0)
        assert g0 == {"type": "subscribed", "mode": "live"}
        ws_gate.incoming.put_nowait(_FakeWsMsg(json.dumps({
            "channel": "futures.public_liquidates",
            "event": "update",
            "result": [{"contract": "BTC_USDT", "price": "100000", "size": 200, "time_ms": T0 // MS}],
        })))
        g1 = await asyncio.wait_for(gate_gen.__anext__(), timeout=1.0)
        assert g1["type"] == "liquidation"
        assert g1["side"] == "short"
        assert float(g1["notionalUsd"]) == pytest.approx(2_000.0)
        await gate_gen.aclose()

        # 3. Bitget REST cursor pagination & Gate REST liq_orders
        bg_rest = await crypto_derivatives.fetch_bitget_liquidations_history(
            src, Target(bitget_perp, []), T0, T0 + 10 * MIN_NS
        )
        assert len(bg_rest.columns["time"]) == 1
        assert bg_rest.columns["side"][0] == "short"
        assert bg_rest.columns["notionalUsd"][0] == pytest.approx(9_500.0)

        gate_rest = await crypto_derivatives.fetch_gate_liquidations_history(
            src, Target(gate_perp, []), T0, T0 + 10 * MIN_NS
        )
        assert len(gate_rest.columns["time"]) == 1
        assert gate_rest.columns["side"][0] == "short"
        assert gate_rest.columns["notionalUsd"][0] == pytest.approx(9_500.0)

        await src.close()

    asyncio.run(_run_streams())


# ── 3. Tardis Liquidations (okex-swap contractSize 100x fix + Bybit polarity)


def test_tardis_liquidations_okex_swap_contract_size_and_order_side_polarity(tmp_path: Path) -> None:
    okx_perp = _make_perp("okx", "BTC/USDT:USDT", contract_size="0.01", native_id="BTC-USDT-SWAP")
    bybit_perp = _make_perp("bybit", "BTC/USDT:USDT", contract_size="1", native_id="BTCUSDT")

    # Live-verified Tardis CSV columns: exchange,symbol,timestamp(us),local_timestamp,id,side,price,amount
    # okex-swap amount=50 contracts * 0.01 BTC/contract = 0.5 BTC * 100,000 = $50,000 (NOT $5,000,000!)
    csv_okx = (
        "exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
        f"okex-swap,BTC-USDT-SWAP,{T0 // 1000},{T0 // 1000},id-1,sell,100000,50\n"
        f"okex-swap,BTC-USDT-SWAP,{(T0 + NS) // 1000},{(T0 + NS) // 1000},id-2,buy,100200,10\n"
    ).encode()
    parsed_okx = tardis.parse_tardis_liquidations_csv(gzip.compress(csv_okx), instrument=okx_perp)
    assert parsed_okx["side"].tolist() == ["long", "short"]
    assert parsed_okx["size"].tolist() == pytest.approx([0.5, 0.1])
    assert parsed_okx["notionalUsd"].tolist() == pytest.approx([50_000.0, 10_020.0])
    assert parsed_okx["eventId"].tolist() == ["id-1", "id-2"]

    # Tardis normalizes Bybit to ORDER side ("sell" -> "long", "buy" -> "short"), amount in base coin
    csv_bybit = (
        "exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
        f"bybit,BTCUSDT,{T0 // 1000},{T0 // 1000},b-1,sell,95000,0.4\n"
        f"bybit,BTCUSDT,{(T0 + NS) // 1000},{(T0 + NS) // 1000},b-2,buy,96000,0.25\n"
    ).encode()
    parsed_bybit = tardis.parse_tardis_liquidations_csv(csv_bybit, instrument=bybit_perp)
    assert parsed_bybit["side"].tolist() == ["long", "short"]
    assert parsed_bybit["size"].tolist() == pytest.approx([0.4, 0.25])
    assert parsed_bybit["notionalUsd"].tolist() == pytest.approx([38_000.0, 24_000.0])

    # Describe declares liquidations with granularity="tick" only on derivatives, and non-1st without key raises 402
    market = _stub_market(tmp_path)
    tsrc = tardis.TardisSource(market)
    cov = asyncio.run(tsrc.describe("tardis"))
    liq_rows = [r for r in cov["rows"] if r["kind"] == "liquidations"]
    assert liq_rows and all(r["granularity"] == "tick" for r in liq_rows)
    assert all("spot" not in r["scope"]["marketTypes"] for r in liq_rows)

    day2 = T0 + DAY_NS  # 2025-01-02 (not 1st of month)
    with pytest.raises(MarketError) as exc_info:
        asyncio.run(tsrc.history("tardis", Target(okx_perp, []), "liquidations", None, "last", day2, day2 + HOUR_NS))
    assert exc_info.value.code == "payment_required"


# ── 4 & 5. Coinalyze & CoinGlass v4 Sources + Registration + Aggregate Wiring


def test_coinalyze_batch_cost_mapping_and_coinglass_403_unsupported_guard(tmp_path: Path) -> None:
    # Verify official registration in app.py, display.py, network.py
    official_ids = {cls.id for cls in _official_source_classes()}
    assert "coinalyze" in official_ids
    assert "coinglass" in official_ids
    assert display.SOURCE_NAMES["coinalyze"] == "Coinalyze"
    assert display.SOURCE_NAMES["coinglass"] == "CoinGlass"
    assert network.source_name("coinalyze") == "Coinalyze"
    assert network.source_name("coinglass") == "CoinGlass"

    async def _coinalyze_json(source_id: str, url: str, params: dict | None = None, headers: dict | None = None, **_kw):
        assert source_id == "coinalyze"
        assert (headers or {}).get("api_key") == "cz-free-key"
        params = params or {}
        if url.endswith("/exchanges"):
            return [{"name": "Binance", "code": "A"}, {"name": "OKX", "code": "3"}]
        if url.endswith("/future-markets"):
            return [
                {
                    "symbol": "BTCUSDT_PERP.A",
                    "exchange": "A",
                    "symbol_on_exchange": "BTCUSDT",
                    "base_asset": "BTC",
                    "quote_asset": "USDT",
                    "is_perpetual": True,
                    "margined": "STABLE",
                },
            ]
        syms = [s for s in str(params.get("symbols") or "").split(",") if s]
        if url.endswith("/liquidation-history"):
            assert params.get("convert_to_usd") == "true"
            return [{"symbol": s, "history": [{"t": T0 // NS, "l": 12000.0, "s": 8000.0}]} for s in syms]
        if url.endswith("/open-interest-history"):
            return [{"symbol": s, "history": [{"t": T0 // NS, "o": 1e9, "h": 1.1e9, "l": 0.9e9, "c": 1.05e9}]} for s in syms]
        if url.endswith("/funding-rate-history"):
            return [{"symbol": s, "history": [{"t": T0 // NS, "o": 0.01, "h": 0.02, "l": 0.01, "c": 0.015}]} for s in syms]
        if url.endswith("/long-short-ratio-history"):
            return [{"symbol": s, "history": [{"t": T0 // NS, "r": 1.85, "l": 64.9, "s": 35.1}]} for s in syms]
        return []

    cg_mode = {"code": "0"}

    async def _coinglass_req(source_id: str, url: str, params: dict | None = None, headers: dict | None = None, **_kw):
        assert source_id == "coinglass"
        assert (headers or {}).get("CG-API-KEY") == "cg-paid-key"
        params = params or {}
        if cg_mode["code"] == "403_http200":
            # CoinGlass Hobbyist <4h returns HTTP 200 with JSON envelope code == "403"!
            body = json.dumps({"code": "403", "msg": "Upgrade plan for <4h interval"}).encode("utf-8")
            return 200, body, {}
        if cg_mode["code"] == "401_http200":
            body = json.dumps({"code": "401", "msg": "Invalid API key"}).encode("utf-8")
            return 200, body, {}
        if "liquidation/aggregated-history" in url:
            body = json.dumps({
                "code": "0",
                "data": [{"time": T0 // MS, "aggregated_long_liquidation_usd": 500_000.0, "aggregated_short_liquidation_usd": 250_000.0}],
            }).encode("utf-8")
            return 200, body, {}
        if "open-interest/aggregated-history" in url:
            body = json.dumps({
                "code": "0",
                "data": [{"time": T0 // MS, "open": "10e9", "high": "11e9", "low": "9e9", "close": "10500000000"}],
            }).encode("utf-8")
            return 200, body, {}
        if "funding-rate/oi-weight-history" in url:
            body = json.dumps({
                "code": "0",
                "data": [{"time": T0 // MS, "open": "0.01", "high": "0.02", "low": "0.01", "close": "0.012"}],
            }).encode("utf-8")
            return 200, body, {}
        body = json.dumps({
            "code": "0",
            "data": [{"time": T0 // MS, "long_liquidation_usd": 90_000.0, "short_liquidation_usd": 30_000.0}],
        }).encode("utf-8")
        return 200, body, {}

    egress = _FakeEgress(json_handler=_coinalyze_json, req_handler=_coinglass_req)
    market = _stub_market(tmp_path, egress=egress)
    cz = coinalyze.CoinalyzeSource(market)
    cg = coinglass.CoinGlassSource(market)
    market.registry.add(cz)
    market.registry.add(cg)

    assert cz.descriptor["category"] == "crypto"
    assert cz.descriptor["paid"] is False
    assert cz.descriptor["credentials"] == "required"
    assert market.registry.default_role(market.registry.entry("coinalyze")) == "supplement"

    assert cg.descriptor["category"] == "paid"
    assert cg.descriptor["paid"] is True
    assert cg.descriptor["credentials"] == "required"
    assert market.registry.default_role(market.registry.entry("coinglass")) == "supplement"

    async def _run() -> None:
        await cz.configure("coinalyze", {"apiKey": "cz-free-key"})
        await cg.configure("coinglass", {"apiKey": "cg-paid-key"})
        await market.registry.refresh("coinalyze")
        await market.registry.refresh("coinglass")

        # 1. Coinalyze batch cost = len(symbols): 25 symbols -> chunks of 20 + 5 = 25 tokens on Gate!
        syms_25 = [f"SYM{i}USDT_PERP.A" for i in range(25)]
        batch_out = await cz.fetch_batch("/liquidation-history", syms_25, "1hour", T0 // NS, (T0 + HOUR_NS) // NS, extra_params={"convert_to_usd": "true"})
        assert len(batch_out) == 25
        assert len(market.registry.entry("coinalyze").gate.sent) == 25

        # Reset gate tokens for remaining calls in test
        market.registry.entry("coinalyze").gate.sent.clear()

        bn_inst = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
        h_liq = await cz.history("coinalyze", Target(bn_inst, []), "liquidations", "1h", "last", T0, T0 + 2 * HOUR_NS)
        assert h_liq.columns["longUsd"][0] == pytest.approx(12_000.0)
        assert h_liq.columns["shortUsd"][0] == pytest.approx(8_000.0)

        h_fr = await cz.history("coinalyze", Target(bn_inst, []), "funding_rate", "1h", "last", T0, T0 + 2 * HOUR_NS)
        assert h_fr.columns["rate"][0] == pytest.approx(0.00015)

        h_lsr = await cz.history("coinalyze", Target(bn_inst, []), "long_short_account_ratio", "1h", "last", T0, T0 + 2 * HOUR_NS)
        assert h_lsr.columns["ratio"][0] == pytest.approx(1.85)

        # 2. CoinGlass HTTP-200 JSON envelope code == "403" -> STRICTLY "unsupported" (NEVER "forbidden"!)
        cg_mode["code"] = "403_http200"
        with pytest.raises(MarketError) as exc_403:
            await market.registry.call(
                "coinglass", "history", Target(bn_inst, []), "liquidations", "1h", "last", T0, T0 + 2 * HOUR_NS
            )
        assert exc_403.value.code == "unsupported"
        assert market.registry.entry("coinglass").rejected is None
        assert "liquidations" not in market.registry.entry("coinglass").denied_kinds

        # 3. Aggregate series: CoinGlass (paid) tries first; on 1h "403->unsupported" falls through cleanly to Coinalyze (*.A)!
        agg_fallback = await crypto_aggregate.read_crypto_aggregate_series(
            market, {"coin": "BTC", "metric": "liquidations", "timeframe": "1h", "start": str(T0), "end": str(T0 + 2 * HOUR_NS)}
        )
        assert agg_fallback["mode"] == "provider_aggregate"
        assert agg_fallback["source"] == "coinalyze"
        assert agg_fallback["columns"]["longUsd"] == [12_000.0]

        # 4. CoinGlass HTTP-200 code == "0" succeeds for native aggregated OI/funding/liquidations
        cg_mode["code"] = "0"
        agg_cg = await crypto_aggregate.read_crypto_aggregate_series(
            market, {"coin": "BTC", "metric": "funding_rate", "timeframe": "4h", "start": str(T0), "end": str(T0 + 8 * HOUR_NS)}
        )
        assert agg_cg["mode"] == "provider_aggregate"
        assert agg_cg["source"] == "coinglass"
        assert agg_cg["columns"]["rate8h"][0] == pytest.approx(0.00012)

        # 5. CoinGlass HTTP-200 code == "401" -> "unauthorized"
        cg_mode["code"] = "401_http200"
        with pytest.raises(MarketError) as exc_401:
            await cg.history("coinglass", Target(bn_inst, []), "liquidations", "4h", "last", T0, T0 + 8 * HOUR_NS)
        assert exc_401.value.code == "unauthorized"

    asyncio.run(_run())


# ── 6. Board (perp:all, Binance Top-80 OI, L/S Leaderboard) & Detail ───────


def test_board_perp_all_binance_top80_oi_and_detail_honest_metrics(tmp_path: Path) -> None:
    bn_btc = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT", contract_size="1")
    bn_cm = _make_perp("binance", "BTC/USD:BTC", quote="USD", settle="BTC", orientation="inverse", contract_size="100", native_id="BTCUSD_PERP")
    okx_btc = _make_perp("okx", "BTC/USDT:USDT", native_id="BTC-USDT-SWAP", contract_size="0.01")
    byb_btc = _make_perp("bybit", "BTC/USDT:USDT", native_id="BTCUSDT", contract_size="1")

    async def _bn_oi_json(source_id: str, url: str, params: dict | None = None, **_kw):
        params = params or {}
        if source_id == "binance" and "openInterest" in url:
            if params.get("symbol") == "BTCUSDT":
                return {"symbol": "BTCUSDT", "openInterest": "80000.0"}  # 80k BTC * $100k = $8B
            if params.get("symbol") == "BTCUSD_PERP":
                return {"symbol": "BTCUSD_PERP", "openInterest": "10000000"}  # 10M contracts * $100 = $1B
        return {}

    egress = _FakeEgress(json_handler=_bn_oi_json)
    market = _stub_market(tmp_path, egress=egress, records=[bn_btc, bn_cm, okx_btc, byb_btc])
    crypto_src = CryptoSource(market)
    market.registry.add(crypto_src)
    for vid in FUNDING_VENUES:
        market.registry.entries[vid].coverage = {"rows": [], "concurrency": 2, "requestsPerMinute": None}

    board = market.board
    # Scope list includes perp:all at top of perpetuals and resolves to ("all", "swap")
    scopes = board._crypto._crypto_scopes()
    assert scopes[0]["id"] == "perp:all"
    assert board._crypto.resolve_scope("perp:all", "") == ("all", "swap")

    # Seed snapshots across ALL 10 enabled perp venues (Binance initially missing OI -> filled by Top-80 poller!)
    board._crypto_snapshots[("binance", "swap")] = [
        {"instrumentId": bn_btc["instrumentId"], "symbol": "binance:BTC/USDT:USDT", "name": "BTC/USDT:USDT", "base": "BTC", "venue": "binance", "ccy": "USDT", "last": 100_000.0, "pct": 2.0, "turnover": 20e9, "funding8h": 0.01, "oi": None, "mark": 100_050.0, "index": 100_000.0, "basisPct": 0.05, "lsRatio": 1.65},
        {"instrumentId": bn_cm["instrumentId"], "symbol": "binance:BTC/USD:BTC", "name": "BTC/USD:BTC", "base": "BTC", "venue": "binance", "ccy": "USD", "last": 100_000.0, "pct": 2.0, "turnover": 2e9, "funding8h": 0.012, "oi": None},
    ]
    for idx, vid in enumerate(v for v in FUNDING_VENUES if v != "binance"):
        board._crypto_snapshots[(vid, "swap")] = [
            {"instrumentId": okx_btc["instrumentId"] if vid == "okx" else byb_btc["instrumentId"] if vid == "bybit" else f"vi1_{vid}_btc",
             "symbol": f"{vid}:BTC/USDT:USDT", "name": "BTC/USDT:USDT", "base": "BTC", "venue": vid, "ccy": "USDT",
             "last": 100_000.0, "pct": 2.0, "turnover": 1e9, "funding8h": 0.01 + idx * 0.001, "oi": 1e9},
        ]

    # Run Binance Top-80 OI poller (QUOTES priority)
    priority_seen: list[int] = []
    orig_json = egress.json

    async def _spy_json(source_id: str, url: str, **kw):
        priority_seen.append(PRIORITY.get())
        return await orig_json(source_id, url, **kw)

    egress.json = _spy_json  # type: ignore[assignment]
    asyncio.run(board._crypto.refresh_binance_top_oi(wait=True, force=True, pace_seconds=0.0))
    assert priority_seen and all(p == QUOTES for p in priority_seen)
    assert board._crypto_snapshots[("binance", "swap")][0]["oi"] == pytest.approx(8e9)
    assert board._crypto_snapshots[("binance", "swap")][1]["oi"] == pytest.approx(1e9)

    # perp:all overview aggregates ALL 10 enabled perp venues (Binance $9B + 9 other venues * $1B = $18B!)
    perp_all = asyncio.run(board._crypto.perp_all_overview(force=False))
    assert perp_all["scope"] == "perp:all"
    btc_row = perp_all["rows"][0]
    assert btc_row["coin"] == "BTC"
    assert btc_row["oiUsd"] == pytest.approx(18e9)
    assert len(btc_row["venues"]) == 10
    assert btc_row["defaultInstrumentId"] == bn_btc["instrumentId"]  # Highest OI venue (Binance)

    # Active L/S ratio leaderboard: zero disclaimer fields
    lb = board._crypto.active_ls_ratio_leaderboard("binance")
    assert set(lb) == {"crowdedLongs", "crowdedShorts"}
    assert lb["crowdedLongs"][0]["lsRatio"] == pytest.approx(1.65)
    assert "covered" not in lb and "coverageLabel" not in lb

    # Detail service: basisPct, omit unsupported ratios on Bybit, honest partial vs 24h liq, globalOiShare
    now_t = T0 + 2 * DAY_NS
    # Bybit only supports long_short_account_ratio; store both account + top_trader to verify unsupported is omitted!
    market.store.write(
        SeriesKey(byb_btc["instrumentId"], "long_short_account_ratio", "last", "continuous", "5m"),
        {"time": np.asarray([now_t - 5 * MIN_NS], dtype=np.int64), "ratio": np.asarray([1.85], dtype=np.float64)},
        fetched=[(now_t - HOUR_NS, now_t)],
        source="bybit",
    )
    market.store.write(
        SeriesKey(byb_btc["instrumentId"], "top_trader_position_ratio", "last", "continuous", "5m"),
        {"time": np.asarray([now_t - 5 * MIN_NS], dtype=np.int64), "ratio": np.asarray([2.50], dtype=np.float64)},
        fetched=[(now_t - HOUR_NS, now_t)],
        source="bybit",
    )
    # Bybit has only 6h recorded liquidations (< 90% of 24h) -> MUST report liqPartialHours/liqPartialUsd and liq24hUsd=None!
    market.store.write(
        daily_store.liquidation_tick_key(byb_btc),
        {
            "time": np.asarray([now_t - 2 * HOUR_NS], dtype=np.int64),
            "price": np.asarray([100_000.0], dtype=np.float64),
            "size": np.asarray([0.5], dtype=np.float64),
            "notionalUsd": np.asarray([50_000.0], dtype=np.float64),
            "side": np.asarray(["long"], dtype=object),
            "eventId": np.asarray(["byb-1"], dtype=object),
        },
        fetched=[(now_t - 6 * HOUR_NS, now_t)],
        source="bybit",
    )
    # Patch summarize_liquidation_24h clock via monkeypatching now_ns in crypto_aggregate for deterministic check
    orig_now = crypto_aggregate.now_ns
    crypto_aggregate.now_ns = lambda: now_t  # type: ignore[assignment]
    try:
        byb_derivs = board._detail._load_local_derivatives(byb_btc["instrumentId"], {"last": 100_000.0, "mark": 100_100.0, "index": 100_000.0}, rec=byb_btc)
        assert byb_derivs["basisPct"] == pytest.approx(0.1)
        assert list(byb_derivs["ratios"]) == ["longShortAccountRatio"]
        assert "topTraderPositionRatio" not in byb_derivs["ratios"]
        assert "topTraderPositionRatio" not in byb_derivs
        assert byb_derivs["liq24hUsd"] is None
        assert byb_derivs["liqPartialHours"] == pytest.approx(6.0)
        assert byb_derivs["liqPartialUsd"] == pytest.approx(50_000.0)
        assert byb_derivs["globalOiShare"]["globalOiUsd"] == pytest.approx(18e9)
        assert byb_derivs["globalOiShare"]["venueOiUsd"] == pytest.approx(1e9)
        assert byb_derivs["globalOiShare"]["sharePct"] == pytest.approx(5.56)

        # OKX has 23h (>= 90%) recorded -> MUST report liq24hUsd and NOT liqPartialHours!
        market.store.write(
            daily_store.liquidation_tick_key(okx_btc),
            {
                "time": np.asarray([now_t - HOUR_NS], dtype=np.int64),
                "price": np.asarray([100_000.0], dtype=np.float64),
                "size": np.asarray([1.2], dtype=np.float64),
                "notionalUsd": np.asarray([120_000.0], dtype=np.float64),
                "side": np.asarray(["short"], dtype=object),
                "eventId": np.asarray(["okx-1"], dtype=object),
            },
            fetched=[(now_t - 23 * HOUR_NS, now_t)],
            source="okx",
        )
        okx_derivs = board._detail._load_local_derivatives(okx_btc["instrumentId"], {"last": 100_000.0}, rec=okx_btc)
        assert okx_derivs["liq24hUsd"] == pytest.approx(120_000.0)
        assert okx_derivs["liqShort24hUsd"] == pytest.approx(120_000.0)
        assert okx_derivs["liqPartialHours"] is None
    finally:
        crypto_aggregate.now_ns = orig_now  # type: ignore[assignment]


# ── 7. Screener: OI 5m fix, 4 ratios, >=90% 24h liq guard, preset & post-filter fetch


def test_screener_oi_5m_fix_24h_liq_guard_preset_and_post_filter_ratio_fetch(tmp_path: Path) -> None:
    assert "preset:crypto_crowded_longs" in PRESETS_BY_ID
    preset = PRESETS_BY_ID["preset:crypto_crowded_longs"]
    assert "long_short_account_ratio" in preset["formula"]
    assert "long_short_account_ratio" in screener_formula.SNAPSHOT_ONLY_FIELDS
    assert "liq_total_24h_usd" in screener_formula.SNAPSHOT_ONLY_FIELDS

    btc = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
    eth = _make_perp("binance", "ETH/USDT:USDT", base="ETH", native_id="ETHUSDT")
    sol = _make_perp("binance", "SOL/USDT:USDT", base="SOL", native_id="SOLUSDT")
    records = [btc, eth, sol]

    market = _stub_market(tmp_path, records=records)
    now_t = T0 + 2 * DAY_NS

    # Stub ratio source tracking which instruments were fetched on demand!
    fetched_symbols: list[str] = []

    class _RatioStub(Source):
        id = "binance"
        descriptor = {
            "name": "Binance",
            "sourceIds": ["binance"],
            "kinds": ["long_short_account_ratio", "top_trader_account_ratio", "top_trader_position_ratio", "taker_volume"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": ["history"],
        }

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [
                    row({"venues": ["binance"], "marketTypes": ["swap"]}, kind, [("5m", "P30D", 500)])
                    for kind in ("long_short_account_ratio", "top_trader_account_ratio", "top_trader_position_ratio", "taker_volume")
                ],
                concurrency=4,
                rpm=None,
            )

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
            sym = target.instrument["symbol"]
            fetched_symbols.append(sym)
            ratio_v = 2.1 if sym == "BTC/USDT:USDT" else 1.2
            return History(
                {"time": np.asarray([now_t - 5 * MIN_NS], dtype=np.int64), "ratio": np.asarray([ratio_v], dtype=np.float64)},
                None,
            )

    ratio_src = _RatioStub(market)
    market.registry.add(ratio_src)
    market.registry.entries["binance"].coverage = asyncio.run(ratio_src.describe("binance"))

    # Store OI at timeframe="5m" (verifying snapshots.py:347 bug fix!)
    market.store.write(
        SeriesKey(btc["instrumentId"], "open_interest", "last", "continuous", "5m"),
        {
            "time": np.asarray([now_t - 5 * MIN_NS], dtype=np.int64),
            "value": np.asarray([80_000.0], dtype=np.float64),
            "valueQuote": np.asarray([8_000_000_000.0], dtype=np.float64),
        },
        fetched=[(now_t - HOUR_NS, now_t)],
        source="binance",
    )
    # BTC has 23h (>=90%) liquidation coverage -> numeric liq_total_24h_usd
    market.store.write(
        daily_store.liquidation_tick_key(btc),
        {
            "time": np.asarray([now_t - 2 * HOUR_NS], dtype=np.int64),
            "price": np.asarray([100_000.0], dtype=np.float64),
            "size": np.asarray([2.0], dtype=np.float64),
            "notionalUsd": np.asarray([200_000.0], dtype=np.float64),
            "side": np.asarray(["long"], dtype=object),
            "eventId": np.asarray(["bn-1"], dtype=object),
        },
        fetched=[(now_t - 23 * HOUR_NS, now_t)],
        source="binance",
    )
    # ETH has only 10h (<90%) liquidation coverage -> MUST stay NaN!
    market.store.write(
        daily_store.liquidation_tick_key(eth),
        {
            "time": np.asarray([now_t - 2 * HOUR_NS], dtype=np.int64),
            "price": np.asarray([3_500.0], dtype=np.float64),
            "size": np.asarray([10.0], dtype=np.float64),
            "notionalUsd": np.asarray([35_000.0], dtype=np.float64),
            "side": np.asarray(["short"], dtype=object),
            "eventId": np.asarray(["bn-2"], dtype=object),
        },
        fetched=[(now_t - 10 * HOUR_NS, now_t)],
        source="binance",
    )

    scr = Screener(market)
    market.screener = scr
    live_quotes = {
        btc["instrumentId"]: {"price": 100_000.0, "turnover": 50_000_000.0, "funding8h": 0.02},  # passes fast filter!
        eth["instrumentId"]: {"price": 3_500.0, "turnover": 5_000_000.0, "funding8h": 0.02},     # FAILS turnover >= 10M!
        sol["instrumentId"]: {"price": 200.0, "turnover": 30_000_000.0, "funding8h": 0.001},     # FAILS funding >= 0.01!
    }

    orig_now_agg = crypto_aggregate.now_ns
    crypto_aggregate.now_ns = lambda: now_t  # type: ignore[assignment]
    try:
        ctx = load_columnar_data(
            scr,
            records,
            lookback_bars=0,
            as_of_ns=now_t,
            needs_history=False,
            needs_orderflow=False,
            needs_poc=False,
            financial_metrics=set(),
            live_quotes=live_quotes,
        )
        # 1. OI stored at timeframe="5m" was read accurately!
        assert ctx.snapshots["oi"][0] == pytest.approx(8_000_000_000.0)
        # 2. Honest 24h liquidation guard: BTC (>=90%) has 200k; ETH (<90%) is strictly NaN; SOL (0%) is NaN
        assert ctx.snapshots["liq_long_24h_usd"][0] == pytest.approx(200_000.0)
        assert ctx.snapshots["liq_total_24h_usd"][0] == pytest.approx(200_000.0)
        assert np.isnan(ctx.snapshots["liq_total_24h_usd"][1])
        assert np.isnan(ctx.snapshots["liq_total_24h_usd"][2])

        # 3. Evaluate preset:crypto_crowded_longs: ONLY BTC passes fast filters -> ONLY BTC is fetched on demand!
        compiled = compile_screen_request(
            {"mode": "conditions", "presetId": "preset:crypto_crowded_longs"},
            preset,
            "conditions",
            [],
            preset["sortBy"],
        )
        assert compiled.tree is not None
        matched, counts = evaluate_formula_screen(ctx, compiled.tree, compiled.cond_trees)
        assert matched == [0]
        assert counts == [2, 1, 1]
        assert fetched_symbols == ["BTC/USDT:USDT"]  # ETH & SOL were filtered out BEFORE ratio fetch!

        # 4. Cached into SeriesStore: second screen performs ZERO upstream fetches!
        fetched_symbols.clear()
        ctx2 = load_columnar_data(
            scr,
            records,
            lookback_bars=0,
            as_of_ns=now_t,
            needs_history=False,
            needs_orderflow=False,
            needs_poc=False,
            financial_metrics=set(),
            live_quotes=live_quotes,
        )
        assert ctx2.snapshots["long_short_account_ratio"][0] == pytest.approx(2.1)
        matched2, _ = evaluate_formula_screen(ctx2, compiled.tree, compiled.cond_trees)
        assert matched2 == [0]
        assert fetched_symbols == []
    finally:
        crypto_aggregate.now_ns = orig_now_agg  # type: ignore[assignment]
        asyncio.run(scr.close())


# ── Gate 2 Stage 2.2 Regression Tests (P0 #4/#5/#6, P1 #10/#11, P2 #2/#3/#13/#14, M4)


def test_coinalyze_multi_venue_batch_aggregate_aliases_and_oicoin(tmp_path: Path) -> None:
    """P0 #5 + M2 + P2 #14: .A is Binance (not global); batch-aggregate all matching venues + oiCoin + aliases."""
    batch_calls: list[tuple[str, list[str], dict[str, Any]]] = []

    async def _cz_json(source_id: str, url: str, params: dict | None = None, **_kw):
        assert source_id == "coinalyze"
        params = params or {}
        if url.endswith("/exchanges"):
            return [
                {"name": "Binance", "code": "A"},
                {"name": "OKEx", "code": "3"},
                {"name": "Gate.io", "code": "Y"},
                {"name": "Huobi", "code": "H"},
            ]
        if url.endswith("/future-markets"):
            return [
                {"symbol": "BTCUSDT_PERP.A", "exchange": "A", "symbol_on_exchange": "BTCUSDT", "base_asset": "BTC", "quote_asset": "USDT", "is_perpetual": True, "margined": "STABLE"},
                {"symbol": "BTCUSD_PERP.A", "exchange": "A", "symbol_on_exchange": "BTCUSD_PERP", "base_asset": "BTC", "quote_asset": "USD", "is_perpetual": True, "margined": "COIN"},
                {"symbol": "BTCUSDT_PERP.3", "exchange": "3", "symbol_on_exchange": "BTC-USDT-SWAP", "base_asset": "BTC", "quote_asset": "USDT", "is_perpetual": True, "margined": "STABLE"},
                {"symbol": "BTCUSDT_PERP.Y", "exchange": "Y", "symbol_on_exchange": "BTC_USDT", "base_asset": "BTC", "quote_asset": "USDT", "is_perpetual": True, "margined": "STABLE"},
            ]
        syms = [s for s in str(params.get("symbols") or "").split(",") if s]
        batch_calls.append((url, syms, dict(params)))
        if url.endswith("/liquidation-history"):
            return [{"symbol": s, "history": [{"t": T0 // NS, "l": 1000.0, "s": 500.0}]} for s in syms]
        if url.endswith("/open-interest-history"):
            if params.get("convert_to_usd") == "true":
                return [{"symbol": s, "history": [{"t": T0 // NS, "c": 100_000_000.0}]} for s in syms]
            return [{"symbol": s, "history": [{"t": T0 // NS, "c": 1_000.0}]} for s in syms]
        return []

    async def _cg_req(source_id: str, url: str, params: dict | None = None, **_kw):
        assert source_id == "coinglass"
        params = params or {}
        if "open-interest/aggregated-history" in url:
            val = "10500000000" if params.get("unit") == "usd" else "105000"
            return 200, json.dumps({"code": "0", "data": [{"time": T0 // MS, "close": val}]}).encode(), {}
        return 200, b'{"code":"0","data":[]}', {}

    egress = _FakeEgress(json_handler=_cz_json, req_handler=_cg_req)
    market = _stub_market(tmp_path, egress=egress)
    cz = coinalyze.CoinalyzeSource(market)
    cg = coinglass.CoinGlassSource(market)
    market.registry.add(cz)
    market.registry.add(cg)

    async def _run() -> None:
        await cz.configure("coinalyze", {"apiKey": "cz-k"})
        await cg.configure("coinglass", {"apiKey": "cg-k"})
        await cz.ensure_markets()
        assert cz._venue_to_code["okx"] == "3"
        assert cz._venue_to_code["gate"] == "Y"
        assert cz._venue_to_code["htx"] == "H"

        # 1. all_perp aggregates ALL 4 contracts (3 linear + 1 inverse) across binance, gate, okx!
        liq_all = await cz.aggregate_series("coinalyze", "BTC", "liquidations", "1h", T0, T0 + 2 * HOUR_NS, "all_perp")
        assert liq_all["includedVenues"] == ["binance", "gate", "okx"]
        assert liq_all["columns"]["longUsd"] == [4000.0]
        assert liq_all["columns"]["shortUsd"] == [2000.0]

        # 2. linear_only aggregates only the 3 linear contracts; inverse_only aggregates only BTCUSD_PERP.A
        liq_lin = await cz.aggregate_series("coinalyze", "BTC", "liquidations", "1h", T0, T0 + 2 * HOUR_NS, "linear_only")
        assert liq_lin["columns"]["longUsd"] == [3000.0]
        liq_inv = await cz.aggregate_series("coinalyze", "BTC", "liquidations", "1h", T0, T0 + 2 * HOUR_NS, "inverse_only")
        assert liq_inv["includedVenues"] == ["binance"]
        assert liq_inv["columns"]["longUsd"] == [1000.0]

        # 3. Coinalyze OI fetches convert_to_usd="true" ONLY ONCE (never burning 2x quota or summing heterogeneous units)
        oi_calls_before = len(batch_calls)
        oi_cz = await cz.aggregate_series("coinalyze", "BTC", "open_interest", "1h", T0, T0 + 2 * HOUR_NS, "all_perp")
        oi_new_calls = batch_calls[oi_calls_before:]
        assert len(oi_new_calls) == 1
        assert oi_new_calls[0][2].get("convert_to_usd") == "true"
        assert oi_cz["columns"]["oiUsd"] == [400_000_000.0]
        # Without aligned local reference price history, oiCoin is safely None (never corrupted raw sums)
        assert oi_cz["columns"]["oiCoin"] == [None]

        # With aligned local OHLCV close ($100,000), oiCoin is accurately derived as oiUsd / ref_price = 4,000 BTC
        from modules.market.backend.identity import IdentityStore

        real_id = IdentityStore(tmp_path / "id.sqlite")
        try:
            market.identity = real_id
            btc_bn = _make_perp("binance", "BTC/USDT:USDT", native_id="BTCUSDT")
            real_id.upsert_contracts("binance", [btc_bn])
            market.registry.entries["binance"] = SimpleNamespace(enabled=True)
            market.registry.enabled = lambda sid: True  # type: ignore[method-assign]
            market.store.write(
                SeriesKey(btc_bn["instrumentId"], "ohlcv", "last", "continuous", "1h"),
                {
                    "time": np.asarray([T0], dtype=np.int64),
                    "close_time": np.asarray([T0 + HOUR_NS], dtype=np.int64),
                    "open": np.asarray([99_500.0], dtype=np.float64),
                    "high": np.asarray([100_500.0], dtype=np.float64),
                    "low": np.asarray([99_000.0], dtype=np.float64),
                    "close": np.asarray([100_000.0], dtype=np.float64),
                    "volume": np.asarray([100.0], dtype=np.float64),
                },
                fetched=[(T0, T0 + HOUR_NS)],
                source="binance",
            )
            oi_cz_with_px = await cz.aggregate_series("coinalyze", "BTC", "open_interest", "1h", T0, T0 + 2 * HOUR_NS, "all_perp")
            assert oi_cz_with_px["columns"]["oiUsd"] == [400_000_000.0]
            assert oi_cz_with_px["columns"]["oiCoin"] == [4_000.0]
        finally:
            real_id.close()

        # 4. CoinGlass OI returns BOTH oiUsd and oiCoin (via unit="coin")
        oi_cg = await cg.aggregate_series("coinglass", "BTC", "open_interest", "4h", T0, T0 + 8 * HOUR_NS, "all_perp")
        assert oi_cg["columns"]["oiUsd"] == [10_500_000_000.0]
        assert oi_cg["columns"]["oiCoin"] == [105_000.0]

        # 5. Ratio parser reads "r" first with fallback to "ratio"
        cols_r = coinalyze.parse_coinalyze_ratio_history([
            {"t": T0 // NS, "r": 1.9, "ratio": 0.5},
            {"t": (T0 + HOUR_NS) // NS, "ratio": 1.4},
        ])
        assert cols_r["ratio"].tolist() == pytest.approx([1.9, 1.4])

    asyncio.run(_run())


def test_screener_run_e2e_ratio_hydration_page_cap_conflict_historical_and_turnover_order(tmp_path: Path) -> None:
    """P0 #4 + P1 #10 + M4: Real Screener.run() hydration, 5h single-page cap, single-source conflict tolerance,
    historical asOf anti-leak, sortBy/extra_columns hydration, and turnover-descending candidate priority."""
    btc = _make_perp("okx", "BTC/USDT:USDT", native_id="BTC-USDT-SWAP")
    eth = _make_perp("okx", "ETH/USDT:USDT", base="ETH", native_id="ETH-USDT-SWAP")
    sol = _make_perp("okx", "SOL/USDT:USDT", base="SOL", native_id="SOL-USDT-SWAP")
    records = [sol, eth, btc]  # Intentionally unsorted by turnover!

    market = _stub_market(tmp_path, records=records)
    # Add a real per-key asyncio.Lock provider mimicking Market.data.lock
    locks: dict[Any, asyncio.Lock] = {}
    market.data = SimpleNamespace(lock=lambda k: locks.setdefault(k, asyncio.Lock()))
    now_t = T0 + 2 * DAY_NS
    hist_calls: list[tuple[str, str, int, int]] = []

    class _CappedOkxRatioStub(Source):
        id = "okx"
        descriptor = {
            "name": "OKX",
            "sourceIds": ["okx"],
            "kinds": ["long_short_account_ratio", "top_trader_account_ratio"],
            "assetClasses": ["crypto"],
            "credentials": "none",
            "paid": False,
            "supports": ["history"],
        }

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [
                    row({"venues": ["okx"], "marketTypes": ["swap"]}, kind, [("5m", "P5D", 100)])
                    for kind in ("long_short_account_ratio", "top_trader_account_ratio")
                ],
                concurrency=4,
                rpm=None,
            )

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None) -> History:
            sym = target.instrument["symbol"]
            hist_calls.append((sym, kind, start, end))
            # Enforce real OKX 100-row forward page cap!
            step = 5 * MIN_NS
            stop = min(end, start + 100 * step)
            val = 2.4 if sym == "BTC/USDT:USDT" else 1.8 if sym == "ETH/USDT:USDT" else 1.1
            return History(
                {"time": np.asarray([stop - step], dtype=np.int64), "ratio": np.asarray([val], dtype=np.float64)},
                stop if stop < end else None,
            )

    stub = _CappedOkxRatioStub(market)
    market.registry.add(stub)
    market.registry.entries["okx"].coverage = asyncio.run(stub.describe("okx"))

    # Pre-occupy ETH's ratio series with "coinalyze" to force a real single-source conflict on SeriesStore.write!
    market.store.write(
        SeriesKey(eth["instrumentId"], "long_short_account_ratio", "last", "continuous", "5m"),
        {"time": np.asarray([now_t - 48 * HOUR_NS], dtype=np.int64), "ratio": np.asarray([0.9], dtype=np.float64)},
        fetched=[(now_t - 49 * HOUR_NS, now_t - 48 * HOUR_NS)],
        source="coinalyze",
    )

    scr = Screener(market)
    market.screener = scr

    async def _resolve_scope(_scope, _ws):
        return records

    scr._resolve_scope = _resolve_scope  # type: ignore[method-assign]

    live_quotes = {
        sol["instrumentId"]: {"price": 200.0, "turnover": 5_000_000.0, "funding8h": 0.02},      # filtered out by turnover
        eth["instrumentId"]: {"price": 3_500.0, "turnover": 40_000_000.0, "funding8h": 0.02},   # passes, conflicts with coinalyze on write
        btc["instrumentId"]: {"price": 100_000.0, "turnover": 100_000_000.0, "funding8h": 0.02},  # highest turnover!
    }

    async def _run_screens() -> None:
        # 1. Real Screener.run() with sortBy + extra column on ratios (even when formula doesn't mention top_trader!)
        res = await scr.run(
            {
                "mode": "formula",
                "scope": {"kind": "market", "market": "crypto", "venue": "okx", "marketType": "swap"},
                "formula": "turnover >= 10000000 and long_short_account_ratio >= 1.5",
                "sortBy": "long_short_account_ratio",
                "sortDir": "desc",
                "columns": ["top_trader_account_ratio"],
                "liveQuotes": live_quotes,
            }
        )
        col_names = [c["name"] for c in res["columns"]]
        assert "long_short_account_ratio" in col_names
        assert "top_trader_account_ratio" in col_names
        # BTC passes (2.4); ETH already had stale 0.9 in store, OR fresh hydrated top_trader!
        assert res["total"] >= 1
        # Verify window requested was <= 5h (60 * 5m, strictly <= 100-row OKX page cap!)
        assert hist_calls
        for _sym, _k, s_ns, e_ns in hist_calls:
            assert (e_ns - s_ns) <= 60 * 5 * MIN_NS
        # Verify BTC (highest turnover) was queued BEFORE ETH!
        btc_pos = next(i for i, c in enumerate(hist_calls) if c[0] == "BTC/USDT:USDT")
        eth_pos = next(i for i, c in enumerate(hist_calls) if c[0] == "ETH/USDT:USDT")
        assert btc_pos < eth_pos
        # Verify SOL (failed fast turnover filter) was NEVER fetched!
        assert all(c[0] != "SOL/USDT:USDT" for c in hist_calls)

        # 2. Historical asOf screen MUST skip _overlay_stored_crypto_derivatives so current oi/funding_8h
        #    NEVER leak into historical screens AND zero 24h liquidation scans are executed!
        market.store.write(
            SeriesKey(btc["instrumentId"], "open_interest", "last", "continuous", "5m"),
            {
                "time": np.asarray([now_t - 5 * MIN_NS], dtype=np.int64),
                "value": np.asarray([90_000.0], dtype=np.float64),
                "valueQuote": np.asarray([9_000_000_000.0], dtype=np.float64),
            },
            fetched=[(now_t - HOUR_NS, now_t)],
            source="okx",
        )
        market.store.write(
            SeriesKey(btc["instrumentId"], "funding_rate", "last", "continuous", None),
            {
                "time": np.asarray([now_t - 5 * MIN_NS], dtype=np.int64),
                "rate": np.asarray([0.0005], dtype=np.float64),
                "intervalHours": np.asarray([8.0], dtype=np.float64),
            },
            fetched=[(now_t - HOUR_NS, now_t)],
            source="okx",
        )
        liq_scan_calls = 0
        orig_liq_sum = crypto_aggregate.summarize_liquidation_24h

        def _counting_liq_sum(*args, **kwargs):
            nonlocal liq_scan_calls
            liq_scan_calls += 1
            return orig_liq_sum(*args, **kwargs)

        crypto_aggregate.summarize_liquidation_24h = _counting_liq_sum  # type: ignore[assignment]
        try:
            hist_calls.clear()
            ctx_hist = load_columnar_data(
                scr,
                records,
                lookback_bars=0,
                as_of_ns=now_t - 5 * DAY_NS,
                needs_history=False,
                needs_orderflow=False,
                needs_poc=False,
                financial_metrics=set(),
                live_quotes=live_quotes,
                is_historical=True,
            )
        finally:
            crypto_aggregate.summarize_liquidation_24h = orig_liq_sum  # type: ignore[assignment]
        assert liq_scan_calls == 0
        for fld in (
            "oi", "open_interest", "funding", "funding_8h", "funding_annual",
            "long_short_account_ratio", "top_trader_account_ratio", "liq_total_24h_usd",
        ):
            assert np.all(np.isnan(ctx_hist.snapshots[fld])), f"Historical asOf leaked current stored {fld}"
        res_hist = await scr.run(
            {
                "mode": "formula",
                "scope": {"kind": "market", "market": "crypto", "venue": "okx", "marketType": "swap"},
                "formula": "long_short_account_ratio >= 0.1",
                "asOf": "2024-12-20",
                "liveQuotes": live_quotes,
            }
        )
        assert res_hist["total"] == 0
        assert hist_calls == []

    try:
        asyncio.run(_run_screens())
    finally:
        asyncio.run(scr.close())


def test_perp_all_no_ai_budget_truncation_oi_change_24h_and_inverse_venue_oi(tmp_path: Path) -> None:
    """P0 #6 + P2 #13 + P2 #14: perp:all returns full 40-coin panorama (not truncated at 19.5k),
    computes real oiChange24hPct from stored 24h-ago OI, and _fetch_venue_oi handles inverse contracts."""
    records: list[dict[str, Any]] = []
    bn_rows: list[dict[str, Any]] = []
    okx_rows: list[dict[str, Any]] = []
    for idx in range(40):
        coin = f"COIN{idx:02d}"
        b_rec = _make_perp("binance", f"{coin}/USDT:USDT", base=coin, native_id=f"{coin}USDT")
        o_rec = _make_perp("okx", f"{coin}/USDT:USDT", base=coin, native_id=f"{coin}-USDT-SWAP")
        records.extend([b_rec, o_rec])
        bn_rows.append({
            "instrumentId": b_rec["instrumentId"], "symbol": f"binance:{coin}/USDT:USDT", "name": f"{coin}/USDT:USDT",
            "base": coin, "venue": "binance", "ccy": "USDT", "last": 100.0, "pct": 1.0,
            "turnover": 50_000_000.0 - idx * 100_000.0, "funding8h": 0.01, "oi": 20_000_000.0,
        })
        okx_rows.append({
            "instrumentId": o_rec["instrumentId"], "symbol": f"okx:{coin}/USDT:USDT", "name": f"{coin}/USDT:USDT",
            "base": coin, "venue": "okx", "ccy": "USDT", "last": 100.0, "pct": 1.0,
            "turnover": 30_000_000.0 - idx * 100_000.0, "funding8h": 0.015, "oi": 10_000_000.0,
        })

    market = _stub_market(tmp_path, records=records)
    market.registry.add(CryptoSource(market))
    for vid in ("binance", "okx"):
        market.registry.entries[vid].coverage = {"rows": [], "concurrency": 2, "requestsPerMinute": None}

    # Write 24h-ago OI for COIN00 on both Binance ($15M -> $20M) and OKX ($10M -> $10M): total $25M -> $30M (+20.0%)!
    now_t = crypto_aggregate.now_ns()
    t_24h_ago = now_t - DAY_NS
    for iid, prev_oi in ((records[0]["instrumentId"], 15_000_000.0), (records[1]["instrumentId"], 10_000_000.0)):
        market.store.write(
            SeriesKey(iid, "open_interest", "last", "continuous", "5m"),
            {
                "time": np.asarray([t_24h_ago], dtype=np.int64),
                "value": np.asarray([prev_oi / 100.0], dtype=np.float64),
                "valueQuote": np.asarray([prev_oi], dtype=np.float64),
            },
            fetched=[(t_24h_ago - HOUR_NS, t_24h_ago + HOUR_NS)],
            source="binance" if iid == records[0]["instrumentId"] else "okx",
        )

    market.board._crypto_snapshots[("binance", "swap")] = bn_rows
    market.board._crypto_snapshots[("okx", "swap")] = okx_rows

    # 1. Internal board perp_all_overview returns ALL 40 coins with full venues (NOT truncated to ~10 by 19.5k cap!)
    board_res = asyncio.run(market.board._crypto.perp_all_overview(force=False))
    assert len(board_res["rows"]) == 40
    coin00 = next(r for r in board_res["rows"] if r["coin"] == "COIN00")
    assert len(coin00["venues"]) == 2
    assert coin00["oiChange24hPct"] == pytest.approx(20.0)

    # 2. Public AI action read_crypto_derivatives_aggregate STILL enforces <20k char budget & returns nextCursor
    ai_res = asyncio.run(
        crypto_aggregate.read_crypto_derivatives_aggregate(market, {"includeVenues": True, "limit": 50})
    )
    assert len(ai_res["rows"]) <= 15
    assert ai_res["nextCursor"] is not None

    # 3. _fetch_venue_oi converts inverse contracts properly (amount=10,000 contracts * $100 = $1,000,000, NOT BTC value!)
    class _FakeOiClient:
        has = {"fetchOpenInterests": True}

        async def fetch_open_interests(self):
            return {
                "BTC/USD:BTC": {"openInterestAmount": 10_000.0, "openInterestValue": 10.0},
                "BTC/USDT:USDT": {"openInterestAmount": 500.0, "openInterestValue": 50_000_000.0},
            }

    oi_map = asyncio.run(
        market.board._crypto._fetch_venue_oi(
            "binance",
            _FakeOiClient(),
            {
                "BTC/USD:BTC": {"inverse": True, "contractSize": 100.0},
                "BTC/USDT:USDT": {"inverse": False, "contractSize": 1.0},
            },
        )
    )
    assert oi_map["BTC/USD:BTC"] == pytest.approx(1_000_000.0)
    assert oi_map["BTC/USDT:USDT"] == pytest.approx(50_000_000.0)


def test_gate_liq_rest_pagination_bitget_v2_lowercase_and_okx_strict_instid(tmp_path: Path) -> None:
    """P1 #11 + P2 #2 + P2 #3: Gate 100-row REST pagination/fetched_start, Bitget v2 lowercase period,
    OKX strict instId filtering, and Gate contract_stats long_liq_usd_new fallback."""
    seen_params: list[tuple[str, str, dict[str, Any]]] = []

    async def _handler(source_id: str, url: str, params: dict | None = None, **_kw):
        params = dict(params or {})
        seen_params.append((source_id, url, params))
        if source_id == "gate" and "liq_orders" in url:
            # Return 100 rows on page 1 (newest-first, 1s apart) so pagination is triggered!
            to_s = int(params["to"])
            return [
                {"time": to_s - i, "contract": "BTC_USDT", "order_size": -100, "fill_price": "100000"}
                for i in range(100)
            ]
        if source_id == "bitget":
            return {"code": "00000", "data": [{"ts": str(T0 // MS), "buyVolume": "200", "sellVolume": "100", "longShortRatio": "1.5"}]}
        if source_id == "okx" and "liquidation-orders" in url:
            return {
                "code": "0",
                "data": [
                    {
                        "instId": "BTC-USDT-250328",  # Delivery future sharing uly -> MUST be excluded!
                        "details": [{"ts": str(T0 // MS), "bkPx": "100000", "sz": "50", "posSide": "long", "side": "sell"}],
                    },
                    {
                        # Missing instId -> MUST be excluded!
                        "details": [{"ts": str(T0 // MS), "bkPx": "100000", "sz": "50", "posSide": "long", "side": "sell"}],
                    },
                    {
                        "instId": "BTC-USDT-SWAP",
                        "details": [{"ts": str(T0 // MS), "bkPx": "100000", "sz": "10", "posSide": "short", "side": "buy"}],
                    },
                ],
            }
        return {}

    egress = _FakeEgress(json_handler=_handler)
    market = _stub_market(tmp_path, egress=egress)
    src = CryptoSource(market)

    async def _run() -> None:
        gate_inst = _make_perp("gate", "BTC/USDT:USDT", contract_size="0.0001", native_id="BTC_USDT")
        # Limit max_pages=2 across a 1-hour window -> boundary second overlaps and dedupes to 199 unique rows + fetched_start
        g_hist = await crypto_derivatives.fetch_gate_liquidations_history(
            src, Target(gate_inst, []), T0, T0 + HOUR_NS, max_pages=2
        )
        assert len(g_hist.columns["time"]) == 199
        assert g_hist.fetched_start is not None
        assert g_hist.fetched_start > T0

        # Gate contract_stats fallback across long_liq_usd / long_liq_usd_new & 0.0 preservation
        stats_cols = crypto_derivatives.parse_gate_contract_stats_liquidations([
            {"time": T0 // NS, "long_liq_usd": None, "long_liq_usd_new": 45_000.0, "short_liq_usd": 0.0},
            {"time": (T0 + 5 * MIN_NS) // NS, "long_liq_usd": 0.0, "short_liq_usd_new": 12_500.0},
        ])
        assert stats_cols["longUsd"].tolist() == pytest.approx([45_000.0, 0.0])
        assert stats_cols["shortUsd"].tolist() == pytest.approx([0.0, 12_500.0])

        # Bitget v2 taker-buy-sell sends lowercase period="1h" (NOT "1H")!
        bg_inst = _make_perp("bitget", "BTC/USDT:USDT", native_id="BTCUSDT")
        await crypto_derivatives.fetch_bitget_ratio_history(
            src, Target(bg_inst, []), "taker_volume", "1h", T0, T0 + 2 * HOUR_NS
        )
        taker_call = next(p for s, u, p in seen_params if s == "bitget" and "taker-buy-sell" in u)
        assert taker_call["period"] == "1h"

        # OKX REST strictly filters instId == native_id (excludes delivery future & missing instId)
        okx_inst = _make_perp("okx", "BTC/USDT:USDT", contract_size="0.01", native_id="BTC-USDT-SWAP")
        o_hist = await crypto_derivatives.fetch_okx_liquidations_history(
            src, Target(okx_inst, []), T0 - NS, T0 + HOUR_NS
        )
        assert len(o_hist.columns["time"]) == 1
        assert o_hist.columns["side"][0] == "short"
        assert o_hist.columns["notionalUsd"][0] == pytest.approx(10_000.0)

    asyncio.run(_run())
