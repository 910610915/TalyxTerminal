"""Replay exchange frames at CCXT's socket boundary, after the Market client subscribes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.market.backend.sources.base import Target
from modules.market.backend.sources.crypto import CryptoSource


def market(symbol, native, kind):
    return {"symbol": symbol, "id": native, "base": "BTC", "quote": "USDT", "baseId": "BTC", "quoteId": "USDT",
            "settle": "USDT" if kind != "spot" else None, "type": kind, "spot": kind == "spot", "swap": kind == "swap",
            "option": kind == "option", "contract": kind != "spot", "linear": kind != "spot", "inverse": False,
            "contractSize": 1, "precision": {}, "limits": {}, "info": {}}


@pytest.mark.parametrize(("venue", "kind", "symbol", "native"), [
    ("kucoin", "spot", "BTC/USDT", "BTC-USDT"),
    ("bitfinex", "swap", "BTC/USDT:USDT", "tBTCF0:USTF0"),
    ("gate", "option", "BTC/USDT:USDT-261231-60000-C", "BTC_USDT-20261231-60000-C"),
    ("mexc", "spot", "BTC/USDT", "BTCUSDT"),
    ("binance", "spot", "BTC/USDT", "BTCUSDT"),
])
def test_market_subscription_receives_its_exchange_frame(venue, kind, symbol, native, monkeypatch):
    async def scenario():
        source = CryptoSource(SimpleNamespace(egress=None))
        client = source.pro_client(venue)
        markets = [market(symbol, native, kind)]
        if venue == "binance":
            markets.append(market("BTC/USDT:USDT", native, "swap"))
        client.set_markets(markets)
        pending = {}
        def resolve(value, key):
            pending[key] = value

        def replay(url, hashes, request, *_args):
            socket = SimpleNamespace(url=url, resolve=resolve, subscriptions={})
            if venue == "bitfinex":
                assert request["key"] == "trade:1m:tBTCF0:USTF0"
                client.handle_ohlcv(socket, [12, [60_000, 99, 100, 101, 98, 3]], request)
            elif venue == "kucoin":
                assert request["topic"] == "/market/candles:BTC-USDT_1min"
                client.handle_ohlcv(socket, {"topic": request["topic"], "data": {
                    "symbol": native, "candles": ["60", "99", "100", "101", "98", "3", "300"]}})
            elif venue == "gate":
                assert request["payload"][-1] == native
                if request["channel"] == "options.contract_tickers":
                    result = {"name": native, "last_price": "100", "bid1_price": "99", "ask1_price": "101", "mark_price": "100"}
                else:
                    assert request["channel"] == "options.contract_candlesticks"
                    result = [{"n": "1m_" + native, "t": 60, "o": "99", "h": "101", "l": "98", "c": "100", "v": 3}]
                client.handle_message(socket, {"event": "update", "channel": request["channel"], "time": 60, "result": result})
            elif venue == "mexc":
                channel, = request["params"]
                assert channel == "spot@public.miniTicker.v3.api.pb@BTCUSDT@UTC+0"
                client.handle_protobuf_message(socket, {"channel": channel, "sendTime": "60000",
                    "publicMiniTicker": {"symbol": native, "price": "100", "rate": "0.01", "quantity": "3", "volume": "300"}})
            else:
                assert url.startswith("wss://data-stream.binance.vision/ws")
                client.handle_tickers(socket, {"e": "24hrTicker", "E": 60000, "s": native, "c": "100"})
            key = hashes[0] if isinstance(hashes, list) else hashes
            return pending[key]

        async def watch(*args):
            return replay(*args)
        monkeypatch.setattr(client, "watch", watch)
        monkeypatch.setattr(client, "watch_multiple", watch)
        if venue == "kucoin":
            monkeypatch.setattr(client, "negotiate_helper", AsyncMock(return_value="wss://kucoin.test"))
        try:
            if venue in ("kucoin", "bitfinex", "gate"):
                rows = await client.watch_ohlcv(symbol, "1m")
                assert rows[-1] == [60_000, 99, 101, 98, 100, 3]
            if venue in ("gate", "mexc", "binance"):
                row = await client.watch_ticker(symbol)
                assert row["symbol"] == symbol and row["last"] == 100
        finally:
            await source.close()
    asyncio.run(scenario())


def test_coinbase_forms_one_utc_minute_across_trade_messages(monkeypatch):
    async def scenario():
        def trade(identity, timestamp, price):
            return {"id": str(identity), "timestamp": timestamp, "amount": 2, "price": price}
        first = trade(1, 60_000, 99)
        source = CryptoSource(SimpleNamespace(egress=None))
        symbol = "BTC/USD"
        listing = market(symbol, "BTC-USD", "spot")
        monkeypatch.setattr(source, "markets", AsyncMock(return_value={symbol: listing}))
        client = source.pro_client("coinbase")
        client.set_markets([listing])
        monkeypatch.setattr(client, "watch_trades", AsyncMock(side_effect=[
            [first], [first, trade(2, 100_000, 101)], [trade(3, 120_000, 98)]]))
        stream = source.live("coinbase", Target({"symbol": symbol}, []), "bars", "1m")
        try:
            assert (await anext(stream))["type"] == "subscribed"
            snapshot = (await anext(stream))["row"]
            assert snapshot["volume"] == 2
            assert (await anext(stream))["row"]["volume"] == 4
            assert await anext(stream) == {"type": "bar", "closed": True, "row": {
                "time": 60_000_000_000, "close_time": 120_000_000_000, "open": 99, "high": 101, "low": 99, "close": 101, "volume": 4}}
            assert (await anext(stream))["row"]["open"] == 98
            assert snapshot["volume"] == 2
        finally:
            await stream.aclose()
            await source.close()
    asyncio.run(scenario())


def test_usdm_subscribes_at_the_market_endpoint():
    async def scenario():
        from modules.market.backend.network import Egress
        from tests.fixtures.market.fake_ws import FakeBinance
        endpoint = FakeBinance()
        port = await endpoint.start()
        egress = Egress()
        source = CryptoSource(SimpleNamespace(egress=egress))
        pool = source._pool("binance:usdm")
        assert pool.url == "wss://fstream.binance.com/market/stream"
        pool.url = f"ws://127.0.0.1:{port}/market/stream"
        key = "aiotusdt@kline_1m"
        try:
            queue = await pool.subscribe(key)
            async with asyncio.timeout(2):
                while not await endpoint.kline(key, "AIOTUSDT", [60000, 1, 2, 1, 2, 0, 3], 60000, False):
                    await asyncio.sleep(0.01)
                assert (await queue.get())["type"] == "subscribed"
                assert (await queue.get())["row"]["close"] == 2
        finally:
            await source.close()
            await egress.close()
            await endpoint.stop()
    asyncio.run(scenario())


def test_an_empty_bitfinex_candle_snapshot_is_no_candles():
    async def scenario():
        source = CryptoSource(SimpleNamespace(egress=None))
        client = source.pro_client("bitfinex")
        client.set_markets([market("BTC/USDT:USDT", "tBTCF0:USTF0", "swap")])
        resolved = {}
        socket = SimpleNamespace(resolve=lambda value, key: resolved.update({key: value}))
        try:
            client.handle_ohlcv(socket, [12, []], {"key": "trade:1m:tBTCF0:USTF0"})
            assert list(resolved["candles:1m:tBTCF0:USTF0"]) == []
        finally:
            await source.close()
    asyncio.run(scenario())
