"""Exchange protocol corrections for the CCXT Pro clients used by Market."""

import ccxt.pro
from ccxt.async_support.base.ws.cache import ArrayCacheByTimestamp


class Gate(ccxt.pro.gate):
    async def watch_ohlcv(self, symbol, timeframe="1m", since=None, limit=None, params=None):
        params = params or {}
        if self.market(symbol)["option"]:
            params = {**params, "channel": "options.contract_candlesticks"}
        return await super().watch_ohlcv(symbol, timeframe, since, limit, params)

    async def watch_ticker(self, symbol, params=None):
        params = params or {}
        if self.market(symbol)["option"]:
            params = {**params, "channel": "options.contract_tickers"}
        return await super().watch_ticker(symbol, params)

    def handle_message(self, client, message):
        if message.get("event") == "update":
            channel = message["channel"]
            if channel == "options.contract_candlesticks":
                return self.handle_ohlcv(client, message)
            if channel == "options.contract_tickers":
                tick = message["result"]
                symbol = self.safe_symbol(tick["name"])
                ticker = self.safe_ticker({"symbol": symbol, "timestamp": message["time"] * 1000,
                                           "last": tick["last_price"], "bid": tick["bid1_price"],
                                           "ask": tick["ask1_price"], "markPrice": tick["mark_price"], "info": tick})
                self.tickers[symbol] = ticker
                client.resolve(ticker, "ticker:" + symbol)
                return
        return super().handle_message(client, message)


class Bitfinex(ccxt.pro.bitfinex):
    def handle_ohlcv(self, client, message, subscription):
        _, interval, market_id = subscription["key"].split(":", 2)
        market = self.safe_market(market_id)
        frames = self.ohlcvs.setdefault(market["symbol"], {})
        timeframe = self.find_timeframe(interval)
        if timeframe not in frames:
            frames[timeframe] = ArrayCacheByTimestamp(self.options.get("OHLCVLimit", 1000))
        candles = message[1]
        if candles and not isinstance(candles[0], list):
            candles = [candles]  # an update is one candle; a snapshot (empty for a quiet market) lists them newest first
        for candle in reversed(candles):
            frames[timeframe].append(self.parse_ohlcv(candle, market))
        client.resolve(frames[timeframe], f"candles:{interval}:{market_id}")


class Mexc(ccxt.pro.mexc):
    async def watch_ticker(self, symbol, params=None):
        market = self.market(symbol)
        if market["spot"]:
            channel = f"spot@public.miniTicker.v3.api.pb@{market['id']}@UTC+0"
            return await self.watch_spot_public(channel, "ticker:" + symbol, params or {})
        return await super().watch_ticker(symbol, params or {})

    def handle_protobuf_message(self, client, message):
        if "publicMiniTicker" in message:
            raw = message["publicMiniTicker"]
            symbol = self.safe_symbol(raw["symbol"], marketType="spot")
            rate = self.safe_number(raw, "rate")
            ticker = self.safe_ticker({
                "symbol": symbol, "timestamp": self.safe_integer(message, "sendTime"), "last": raw["price"],
                "high": raw.get("high"), "low": raw.get("low"), "baseVolume": raw.get("quantity"),
                "quoteVolume": raw.get("volume"), "percentage": rate * 100 if rate is not None else None, "info": raw})
            self.tickers[symbol] = ticker
            client.resolve(ticker, "ticker:" + symbol)
            return True
        return super().handle_protobuf_message(client, message)


PRO_EXCHANGES = {"gate": Gate, "bitfinex": Bitfinex, "mexc": Mexc}
