"""Market microstructure live routing, panel priceBasis, jobs expansion, MT5 status, and MergedStore tests."""
from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import json
from pathlib import Path

import numpy as np

from modules.market.backend.app import Market
from modules.market.backend.jobs import item_id
from modules.market.backend.merged_store import MergedStore
from modules.market.backend.panel import dataset_of
from modules.market.backend.sources import mt5 as mt5_mod
from modules.market.backend.sources.base import History
from modules.market.backend.sources.gate_files import parse_gate_orderbook_gz
from modules.market.backend.store import SeriesKey


def _make_market(tmp_path: Path):
    return Market(None, tmp_path / "market")


def _seed_mt5_source(market, server: str = "ICMarkets-Demo"):
    mt5_src = market.registry.entries["mt5"].source
    mt5_src._state["server"] = server
    mt5_src._state["inferredByServer"][server] = "eu"
    mt5_src._restore_cached_calendar()
    return mt5_src


def test_microstructure_live_shapes_dedup_resume_and_free_crypto_trades_routing(tmp_path):
    market = _make_market(tmp_path)

    market.identity.upsert_contracts("binance", [{
        "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT",
        "marketType": "spot", "assetClass": "crypto", "name": "BTC/USDT", "active": True,
        "calendarId": "24_7", "adjustmentEligible": False, "contractOrientation": "none",
    }])
    market.identity.upsert_contracts("okx", [{
        "venueId": "okx", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "base": "BTC", "quote": "USDT",
        "marketType": "spot", "assetClass": "crypto", "name": "BTC/USDT", "active": True,
        "calendarId": "24_7", "adjustmentEligible": False, "contractOrientation": "none",
    }])

    live_calls = []
    t0 = 1_704_067_200_000_000_000

    async def fake_live(_source_id, _target, kind, _tf, price_basis="last", depth=None):
        live_calls.append((kind, price_basis, depth))
        if kind == "trades":
            yield {"type": "subscribed", "mode": "live"}
            yield {"type": "trades", "rows": [
                {"id": "tx-1", "time": str(t0 + 1_000_000_000), "price": "42000.0", "amount": "0.5", "side": "buy"},
                {"id": "tx-2", "time": str(t0 + 2_000_000_000), "price": "42001.0", "amount": "0.25", "side": "sell"},
            ]}
            yield {"type": "trades", "rows": [
                {"id": "tx-1", "time": str(t0 + 1_000_000_000), "price": "42000.0", "amount": "0.5", "side": "buy"},
                {"id": "tx-3", "time": str(t0 + 3_000_000_000), "price": "42002.0", "amount": "0.1", "side": "buy"},
            ]}
        elif kind == "order_book":
            yield {"type": "observation", "row": {
                "time": t0 + 5_000_000_000,
                "bids": [[42000.0, 1.5]],
                "asks": [[42001.0, 2.0]],
            }}

    async def fake_history(*_args, **_kwargs):
        return History({}, empty_reason="source_has_none")

    ccxt_src = market.registry.entries["binance"].source
    ccxt_src.live = fake_live
    ccxt_src.history = fake_history

    async def run():
        for sid in ("binance_files", "binance", "okx", "tardis"):
            if sid in market.registry.entries:
                await market.registry.refresh(sid)
        rec = (await market.instruments.resolve({"text": "binance:BTC/USDT"}))["instrument"]
        okx_rec = (await market.instruments.resolve({"text": "okx:BTC/USDT"}))["instrument"]

        ranked_bn = market.registry.rank(rec, "trades")
        ranked_okx = market.registry.rank(okx_rec, "trades")
        assert ranked_bn and ranked_bn[0][0] == "binance"
        assert ranked_bn[0][1]["periods"][0].get("archives")
        assert ranked_okx and ranked_okx[0][0] == "okx"

        events = []
        async for ev in market.microstructure.footprint_session({
            "instrument": rec, "timeframe": "1m", "priceStep": 1.0,
        }):
            events.append(ev)
        updates = [e for e in events if e["type"] == "bar"]
        assert updates
        last_bar = updates[-1]["bar"]
        assert abs(last_bar["volume"] - 0.85) < 1e-9
        assert live_calls[0] == ("trades", "last", None)

        await market.microstructure._record_loop("rec-1", rec, "order_book", 0.0, "production")
        assert ("order_book", "last", 200) in live_calls
        ob_rows = market.microstructure.read_order_book(rec, t0, t0 + 10_000_000_000)
        assert len(ob_rows) == 1
        assert ob_rows[0]["bids"] and ob_rows[0]["asks"]

        market.microstructure.recordings_doc.write("rec-persisted", {
            "id": "rec-persisted",
            "instrumentId": rec["instrumentId"],
            "symbol": rec["displaySymbol"],
            "venue": rec["venueId"],
            "kind": "trades",
            "priceStep": 0.0,
            "environment": "production",
        })
        resumed = await market.microstructure.resume_recordings()
        assert resumed == 1
        assert "rec-persisted" in market.microstructure._tasks
        await asyncio.gather(*market.microstructure._tasks.values(), return_exceptions=True)
        await market.close()

    asyncio.run(run())


def test_panel_jobs_mt5_status_gate_autostep_and_merged_store(tmp_path, monkeypatch):
    market = _make_market(tmp_path)

    assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "mark"}) == "binance|ohlcv|1h|mark"
    assert dataset_of({"venue": "binance", "kind": "ohlcv", "timeframe": "1h", "priceBasis": "last"}) == "binance|ohlcv|1h"
    assert item_id("binance:BTC/USDT", {"kind": "bars", "timeframe": "1h", "priceBasis": "mark"}) != item_id(
        "binance:BTC/USDT", {"kind": "bars", "timeframe": "1h", "priceBasis": "last"}
    )

    market.identity.upsert_contracts("binance", [{
        "venueId": "binance", "symbol": "ETH/USDT", "displaySymbol": "ETH/USDT", "base": "ETH", "quote": "USDT",
        "marketType": "spot", "assetClass": "crypto", "name": "ETH/USDT", "active": True,
        "calendarId": "24_7", "adjustmentEligible": False, "contractOrientation": "none",
    }])
    expanded, _unmapped, _failures = asyncio.run(market.jobs.expand([{"market": "crypto"}], None, None, "production"))
    assert any(r["venueId"] == "binance" and r["symbol"] == "ETH/USDT" for _lbl, r in expanded)

    monkeypatch.setattr(mt5_mod, "discover_terminals", lambda: [{
        "label": "MetaTrader 5",
        "path": r"C:\MT5\terminal64.exe",
        "running": True,
    }])
    mt5_src = _seed_mt5_source(market, "ICMarkets-Demo")
    mt5_src._state["terminalPath"] = r"C:\MT5\terminal64.exe"
    mt5_src._state["account"] = {"login": 123456}
    status = mt5_src.cached_status()
    assert status["effectiveTimezoneRule"] == "eu"
    assert status["timezoneInferred"] is True
    assert status["timezoneLabel"]
    assert status["terminals"][0]["account"] == "123456"
    assert status["terminals"][0]["server"] == "ICMarkets-Demo"
    assert status["terminals"][0]["folder"] == "MetaTrader 5"

    gz = tmp_path / "doge_ob.gz"
    rows_txt = "\n".join([
        json.dumps({"t": 1704067200000, "bids": [["0.08123", "100"]], "asks": [["0.08125", "200"]]}),
    ])
    gz.write_bytes(gzip.compress(rows_txt.encode("utf-8")))
    cols = parse_gate_orderbook_gz(gz.read_bytes())
    assert len(cols["time"]) == 1
    snap = json.loads(cols["levels"][0])
    assert snap["bids"] and snap["asks"]
    assert abs(snap["bids"][0][0] - 0.08123) < 0.001
    assert abs(snap["asks"][0][0] - 0.08125) < 0.001

    merged = MergedStore(market)
    demo_key = SeriesKey("vi2_demo_eurusd", "ohlcv", "last", "regular", "1d", None, "demo")
    prod_key = SeriesKey("vi2_demo_eurusd", "ohlcv", "last", "regular", "1d", None, "production")
    assert merged._eligible(demo_key) is False
    assert merged._eligible(prod_key) is True
    t_ns = int(dt.datetime(2024, 6, 1, tzinfo=dt.UTC).timestamp() * 1e9)
    market.store.write(prod_key, {
        "time": np.array([t_ns], dtype=np.int64),
        "close_time": np.array([t_ns + 86_400_000_000_000], dtype=np.int64),
        "open": np.array([1.1]), "high": np.array([1.2]), "low": np.array([1.0]), "close": np.array([1.15]), "volume": np.array([10.0]),
    }, source="mt5", revision=1)
    market.merged._dirty_years.clear()
    market.store.delete(prod_key)
    assert 2024 in market.merged._dirty_years
