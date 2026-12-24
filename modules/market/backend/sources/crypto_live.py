"""Live crypto bars and tickers.

OKX and Binance spot use their own WebSocket protocols over shared connections
(``stream.WsPool``): many instruments per connection, the Binance 24-hour
disconnect handled by replacing the connection beforehand. Other venues use CCXT
Pro's watch methods. Every stream yields the source events Market expects:
``subscribed``, ``bar`` (row and closed flag), ``ticker`` (a Quote) and ``gap``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
from decimal import Decimal
from typing import Any

from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from ..common import MarketError, now_ns
from . import stream, tick_agg
from ._fanout import CLOSED as _HUB_CLOSED
from ._fanout import BoundedFanoutHub, BoundedSubscriberQueue
from .quotes import make_quote

MS = 1_000_000

OKX_BUSINESS = "wss://ws.okx.com/ws/v5/business"
OKX_PUBLIC = "wss://ws.okx.com/ws/v5/public"
BINANCE_SPOT = "wss://data-stream.binance.vision/stream"
# USD-M klines and tickers are "market" streams: Binance retired the legacy fstream /stream path on 2026-04-23 (it still
# accepts the connection but sends nothing).
BINANCE_USDM = "wss://fstream.binance.com/market/stream"
BINANCE_COINM = "wss://dstream.binance.com/stream"
BINANCE_ROTATE = 23.5 * 3600

_OKX_BAR = {"1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "2h": "2H", "4h": "4H",
            "6h": "6Hutc", "12h": "12Hutc", "1d": "1Dutc"}


def _number(value) -> float:
    return float("nan") if value in (None, "") else float(value)


# ── OKX ────────────────────────────────────────────────────────────────────


def okx_channel(timeframe: str, price_basis: str) -> str:
    bar = _OKX_BAR[timeframe]
    if price_basis == "mark":
        return f"mark-price-candle{bar}"
    if price_basis == "index":
        return f"index-candle{bar}"
    if price_basis == "last":
        return f"candle{bar}"
    raise MarketError("unsupported", t("OKX publishes no {price_basis} candles", price_basis=price_basis), source_id="okx")


_OKX_ERR_STREAM = re.compile(r"channel:([^\s,;]+)[,\s]+instId:([^\s,;]+)", re.IGNORECASE)


def _okx_error_event(message: dict) -> list[tuple[str, dict]]:
    code = str(message.get("code") or "")
    msg = str(message.get("msg") or t("OKX subscription failed"))
    low = msg.lower()
    if code == "60022" or "too many" in low or "rate limit" in low:
        err_code = "rate_limited"
    elif code.startswith("50"):
        err_code = "source_unavailable"
    elif code == "60018" or "doesn't exist" in low or "not exist" in low or "invalid instid" in low:
        err_code = "not_found"
    else:
        err_code = "unsupported"
    arg = message.get("arg")
    if isinstance(arg, dict) and arg.get("channel") and arg.get("instId"):
        key = f"{arg['channel']}:{arg['instId']}"
    else:
        match = _OKX_ERR_STREAM.search(msg)
        key = f"{match.group(1)}:{match.group(2)}" if match else "*"
    problem = MarketError(err_code, msg, source_id="okx").problem()
    return [(key, {"type": "gap", "problem": problem})]


def okx_route(contracts: dict[str, bool]):
    """Parse OKX pushes; ``contracts`` says whether an instId is a derivative (volume in volCcy)."""

    def route(data) -> list[tuple[str, dict]]:
        message = json.loads(data)
        if message.get("event") == "error":
            return _okx_error_event(message)
        if "event" in message or "data" not in message:
            return []
        arg = message["arg"]
        channel, inst = arg["channel"], arg["instId"]
        key = f"{channel}:{inst}"
        out = []
        if channel.startswith(("candle", "mark-price-candle", "index-candle")):
            step = timeframe_nanoseconds(_timeframe_of(channel))
            for item in message["data"]:
                time = int(item[0]) * MS
                if channel.startswith("candle"):
                    volume = _number(item[6] if contracts.get(inst) else item[5])
                    confirm = item[8]
                else:
                    volume, confirm = float("nan"), item[5]
                out.append((key, {"type": "bar", "closed": confirm == "1", "row": {
                    "time": time, "close_time": time + step, "open": _number(item[1]), "high": _number(item[2]),
                    "low": _number(item[3]), "close": _number(item[4]), "volume": volume}}))
        elif channel == "tickers":
            for item in message["data"]:
                opened = Decimal(item["open24h"]) if item.get("open24h") else None  # the basis is rolling_24h
                change = Decimal(item["last"]) - opened if opened else None
                out.append((key, {"type": "ticker", "quote": make_quote(
                    price=item.get("last"), last=item.get("last"), bid=item.get("bidPx"), ask=item.get("askPx"),
                    change=change, change_percent=None if change is None else change / opened * 100,
                    basis="rolling_24h", as_of=int(item["ts"]) * MS)}))
        return out

    return route


def _timeframe_of(channel: str) -> str:
    bar = channel.split("candle", 1)[1]
    for timeframe, name in _OKX_BAR.items():
        if name == bar:
            return timeframe
    raise ValueError(channel)


def okx_pool(egress, url: str, contracts: dict[str, bool]) -> stream.WsPool:
    def subscribe(keys):
        return [{"op": "subscribe", "args": [{"channel": k.split(":", 1)[0], "instId": k.split(":", 1)[1]}
                                             for k in keys]}]

    def unsubscribe(keys):
        return [{"op": "unsubscribe", "args": [{"channel": k.split(":", 1)[0], "instId": k.split(":", 1)[1]}
                                               for k in keys]}]

    pool = stream.WsPool(egress, "okx", url, route=okx_route(contracts), subscribe=subscribe,
                         unsubscribe=unsubscribe, max_streams=200, heartbeat=40.0, ping="ping",
                         ping_interval=20.0, pong="pong")
    pool.contracts = contracts
    return pool


# ── Binance ────────────────────────────────────────────────────────────────


def _binance_error_events(message: dict, pending_subs: dict[int, list[str]] | None,
                          pending_unsubs: set[int] | None = None) -> list[tuple[str, dict]]:
    req_id = message.get("id")
    if pending_unsubs is not None and req_id is not None and req_id in pending_unsubs:
        pending_unsubs.discard(req_id)
        return []
    err = message["error"] if isinstance(message.get("error"), dict) else message
    raw_code = err.get("code")
    msg = str(err.get("msg") or err.get("message") or t("Binance subscription failed"))
    low = msg.lower()
    if raw_code in (-1003, 429) or "too many" in low or "rate limit" in low:
        err_code = "rate_limited"
    elif "not exist" in low or "invalid symbol" in low or "invalid stream" in low:
        err_code = "not_found"
    else:
        err_code = "unsupported"
    targets = pending_subs.pop(req_id, None) if (pending_subs is not None and req_id is not None) else None
    if not targets:
        if req_id is not None and pending_subs is not None and err_code != "rate_limited":
            return []
        targets = ["*"]
    problem = MarketError(err_code, msg, source_id="binance").problem()
    return [(key, {"type": "gap", "problem": problem}) for key in targets]


def binance_route(data, *, inverse: bool = False,
                  pending_subs: dict[int, list[str]] | None = None,
                  pending_unsubs: set[int] | None = None) -> list[tuple[str, dict]]:
    message = json.loads(data)
    if "error" in message or ("code" in message and "msg" in message and "stream" not in message):
        return _binance_error_events(message, pending_subs, pending_unsubs)
    if "result" in message and "id" in message:
        if pending_subs is not None:
            pending_subs.pop(message["id"], None)
        if pending_unsubs is not None:
            pending_unsubs.discard(message["id"])
        return []
    if "stream" not in message:
        return []
    key, payload = message["stream"], message["data"]
    if payload.get("e") == "kline":
        k = payload["k"]
        vol_field = "q" if inverse else "v"
        buy_field = "Q" if inverse else "V"
        total_vol = float(k[vol_field])
        row_data: dict = {
            "time": int(k["t"]) * MS, "close_time": (int(k["T"]) + 1) * MS, "open": float(k["o"]),
            "high": float(k["h"]), "low": float(k["l"]), "close": float(k["c"]), "volume": total_vol,
        }
        if k.get(buy_field) not in (None, ""):
            buy_vol = float(k[buy_field])
            row_data["buyVolume"] = buy_vol
            row_data["sellVolume"] = max(0.0, total_vol - buy_vol)
        return [(key, {"type": "bar", "closed": bool(k["x"]), "row": row_data})]
    if payload.get("e") == "24hrTicker":
        return [(key, {"type": "ticker", "quote": make_quote(
            price=payload.get("c"), last=payload.get("c"), bid=payload.get("b"), ask=payload.get("a"),
            change=payload.get("p"), change_percent=payload.get("P"), basis="rolling_24h",
            as_of=int(payload["E"]) * MS)})]
    if payload.get("e") == "markPriceUpdate":
        return [(key, {
            "type": "mark_price",
            "time": int(payload["E"]) * MS,
            "mark": _number(payload.get("p")),
            "index": _number(payload.get("i")),
        })]
    if payload.get("e") == "aggTrade":
        raw_ts = payload.get("T") if payload.get("T") is not None else payload.get("E")
        return [(key, {
            "type": "agg_trade",
            "time": int(raw_ts) * MS,
            "price": float(payload["p"]),
            "amount": float(payload["q"]),
            "isBuyerMaker": bool(payload.get("m")),
            "id": str(payload.get("a") if payload.get("a") is not None else ""),
        })]
    return []


def _rollover_timeout(tracker: tick_agg.LiveTradeBarTracker) -> float | None:
    return tracker.rollover_timeout(now_ns())


async def binance_agg_trade_bars(
    pool: stream.WsPool,
    stream_key: str,
    timeframe: str,
    instrument: dict[str, Any] | None = None,
):
    """Build live 1s (or sub-minute) bars from Binance futures ``@aggTrade`` over the shared ``WsPool``."""
    step = timeframe_nanoseconds(timeframe)
    if step is None:
        raise MarketError(
            "unsupported",
            t("Binance has no live {timeframe} stream", timeframe=timeframe),
            source_id="binance",
        )
    tracker = tick_agg.LiveTradeBarTracker(step)
    it: Any = stream.events(pool, stream_key).__aiter__()
    pending: asyncio.Task[Any] | None = None
    try:
        while True:
            task = pending if pending is not None else asyncio.ensure_future(it.__anext__())
            pending = task
            wait_s = _rollover_timeout(tracker)
            done, _ = await asyncio.wait({task}, timeout=wait_s)
            if not done:
                closed = tracker.flush_closed(now_ns())
                if closed is not None:
                    yield {"type": "bar", "closed": True, "row": closed}
                continue
            pending = None
            try:
                event = task.result()
            except StopAsyncIteration:
                return
            etype = event["type"]
            if etype in ("subscribed", "gap"):
                yield event
                continue
            if etype != "agg_trade":
                continue
            px = float(event["price"])
            raw_amt = float(event["amount"])
            if not (math.isfinite(px) and px > 0.0 and math.isfinite(raw_amt) and raw_amt > 0.0):
                continue
            amt = trade_base_size(instrument, raw_amt, px) if instrument is not None else raw_amt
            side_int = -1 if bool(event.get("isBuyerMaker")) else 1
            trade_ts = int(event["time"])
            tracker.observe_time(trade_ts, now_ns())
            closed, updated = tracker.add(trade_ts, px, amt, side_int, str(event.get("id") or ""))
            if closed is not None:
                yield {"type": "bar", "closed": True, "row": closed}
            if updated and tracker.current is not None:
                yield {"type": "bar", "closed": False, "row": tracker.current.copy()}
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            await aclose()


async def binance_mark_index_bars(pool: stream.WsPool, stream_key: str, timeframe: str, price_basis: str):
    """Build live 1m/intraday mark or index bars from Binance ``@markPrice@1s`` ticks with ``volume=NaN``."""
    step = timeframe_nanoseconds(timeframe)
    if step is None:
        raise MarketError("unsupported", t("Binance has no live {timeframe} {basis} stream", timeframe=timeframe, basis=price_basis),
                          source_id="binance")
    field = "mark" if price_basis == "mark" else "index"
    current: dict | None = None
    async for event in stream.events(pool, stream_key):
        etype = event["type"]
        if etype in ("subscribed", "gap"):
            yield event
            continue
        if etype != "mark_price":
            continue
        price = event.get(field)
        if price is None or price != price:
            continue
        ts = int(event["time"])
        bucket = ts - (ts % step)
        if current is None:
            current = {
                "time": bucket,
                "close_time": bucket + step,
                "open": float(price),
                "high": float(price),
                "low": float(price),
                "close": float(price),
                "volume": float("nan"),
            }
        elif bucket > current["time"]:
            yield {"type": "bar", "closed": True, "row": current}
            current = {
                "time": bucket,
                "close_time": bucket + step,
                "open": float(price),
                "high": float(price),
                "low": float(price),
                "close": float(price),
                "volume": float("nan"),
            }
        elif bucket < current["time"]:
            continue
        else:
            px = float(price)
            current["high"] = max(current["high"], px)
            current["low"] = min(current["low"], px)
            current["close"] = px
        yield {"type": "bar", "closed": False, "row": current.copy()}


def binance_pool(egress, url: str, rotate_after: float = BINANCE_ROTATE, heartbeat: float = 60.0,
                 *, inverse: bool = False) -> stream.WsPool:
    counter = iter(range(1, 1 << 62))
    pending_subs: dict[int, list[str]] = {}
    pending_unsubs: set[int] = set()

    def subscribe(keys):
        req_id = next(counter)
        pending_subs[req_id] = list(keys)
        if len(pending_subs) > 2048:
            pending_subs.pop(next(iter(pending_subs)))
        return [{"method": "SUBSCRIBE", "params": list(keys), "id": req_id}]

    def unsubscribe(keys):
        req_id = next(counter)
        pending_unsubs.add(req_id)
        if len(pending_unsubs) > 2048:
            pending_unsubs.pop()
        return [{"method": "UNSUBSCRIBE", "params": list(keys), "id": req_id}]

    def route(data):
        return binance_route(data, inverse=inverse, pending_subs=pending_subs, pending_unsubs=pending_unsubs)

    return stream.WsPool(egress, "binance", url, route=route, subscribe=subscribe, unsubscribe=unsubscribe,
                         max_streams=1000, rotate_after=rotate_after, heartbeat=heartbeat)


# ── CCXT Pro (other venues) ────────────────────────────────────────────────


def _trade_id_key(value) -> tuple[int, int | str]:
    """Order numeric trade IDs numerically and non-numeric IDs (UUIDs/strings) safely."""
    if value is None:
        return (1, "")
    try:
        return (0, int(value))
    except (TypeError, ValueError):
        return (1, str(value))


async def coinbase_minutes(client, symbol: str, *, volume_scale: float = 1.0, inverse_volume: bool = False):
    """CCXT returns new trades at each watch. Keep the forming UTC minute between batches."""
    from ..microstructure import normalize_trade_side

    tracker = tick_agg.LiveTradeBarTracker(60_000 * MS, include_turnover=False)
    announced = False
    pending: asyncio.Task[Any] | None = None
    try:
        while True:
            task = pending if pending is not None else asyncio.ensure_future(client.watch_trades(symbol))
            pending = task
            wait_s = _rollover_timeout(tracker)
            done, _ = await asyncio.wait({task}, timeout=wait_s)
            if not done:
                closed = tracker.flush_closed(now_ns())
                if closed is not None:
                    yield {"type": "bar", "closed": True, "row": closed}
                continue
            pending = None
            batch = task.result()
            recv_ns = now_ns()
            for trade in sorted(batch, key=lambda trade: (trade["timestamp"], _trade_id_key(trade.get("id")))):
                price = float(trade["price"])
                amount = float(trade["amount"])
                if inverse_volume and price > 0:
                    amount = amount * volume_scale / price
                elif volume_scale != 1.0:
                    amount = amount * volume_scale
                side_int, _ = normalize_trade_side("coinbase", trade.get("side"), normalized_taker=True)
                tid = str(trade["id"]) if trade.get("id") is not None else ""
                order = (trade["timestamp"], _trade_id_key(trade.get("id")))
                if not announced:
                    announced = True
                    yield {"type": "subscribed", "mode": "live"}
                trade_ts = int(trade["timestamp"]) * MS
                tracker.observe_time(trade_ts, recv_ns)
                closed, _updated = tracker.add(
                    trade_ts, price, amount, side_int, tid, order_key=order,
                )
                if closed is not None:
                    yield {"type": "bar", "closed": True, "row": closed}
            if batch and tracker.current is not None:
                yield {"type": "bar", "closed": False, "row": tracker.current.copy()}
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending


async def ccxt_bars(client, symbol: str, timeframe: str, params: dict,
                    *, volume_scale: float = 1.0, inverse_volume: bool = False):
    """Stream CCXT Pro candles without relying on local wall clock to decide bar closure.

    A bar is emitted ``closed=True`` only once the exchange itself delivers a candle with a
    strictly newer open timestamp, preventing premature closure when the local clock runs ahead.
    """
    step = timeframe_nanoseconds(timeframe)
    announced = False
    forming_open: int | None = None
    forming_row: dict | None = None
    while True:
        candles = await client.watch_ohlcv(symbol, timeframe, None, None, params)
        if not announced:
            announced = True
            yield {"type": "subscribed", "mode": "live"}
        if not candles:
            continue
        parsed: list[dict] = []
        for item in candles[-3:]:
            bar_time = int(item[0]) * MS
            close = _number(item[4])
            vol = _number(item[5])
            if (inverse_volume or volume_scale != 1.0) and vol == vol:
                vol = vol * volume_scale / close if (inverse_volume and close > 0) else vol * volume_scale
            parsed.append({
                "time": bar_time,
                "close_time": bar_time + step,
                "open": _number(item[1]),
                "high": _number(item[2]),
                "low": _number(item[3]),
                "close": close,
                "volume": vol,
            })
        parsed.sort(key=lambda r: r["time"])
        latest_open = parsed[-1]["time"]
        batch_by_time = {r["time"]: r for r in parsed}
        if forming_open is not None and latest_open > forming_open and forming_open not in batch_by_time:
            if forming_row is not None:
                yield {"type": "bar", "closed": True, "row": forming_row}
        for row_item in parsed:
            is_closed = row_item["time"] < latest_open
            yield {"type": "bar", "closed": is_closed, "row": row_item}
        forming_open = latest_open
        forming_row = parsed[-1].copy()


async def ccxt_ticker(client, symbol: str):
    announced = False
    while True:
        ticker = await client.watch_ticker(symbol)
        if not announced:
            announced = True
            yield {"type": "subscribed", "mode": "live"}
        yield {"type": "ticker", "quote": quote_of_ticker(ticker)}


def quote_of_ticker(ticker: dict) -> dict:
    stamp = ticker.get("timestamp")
    info = ticker.get("info") if isinstance(ticker.get("info"), dict) else {}
    return make_quote(price=ticker.get("last"), last=ticker.get("last"), bid=ticker.get("bid"), ask=ticker.get("ask"),
                      mark=ticker.get("markPrice") or info.get("markPrice") or info.get("markPx"),
                      index=ticker.get("indexPrice") or info.get("indexPrice") or info.get("idxPx"),
                      change=ticker.get("change"), change_percent=ticker.get("percentage"),
                      basis="rolling_24h", as_of=int(stamp) * MS if stamp else None)


# ── observations (session stream: ticker, order book, trades, funding, open interest) ──


def text(value) -> str | None:
    """A number as a decimal string (vocabulary Decimal); None stays None."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    import numpy as np
    return np.format_float_positional(number, trim="-")


def _stamp(value) -> str:
    return str(int(value) * MS) if value else str(now_ns())


def ticker_row(ticker: dict) -> dict:
    info = ticker.get("info") if isinstance(ticker.get("info"), dict) else {}
    return {"time": _stamp(ticker.get("timestamp")), "last": text(ticker.get("last")),
            "change": text(ticker.get("change")), "changePercent": text(ticker.get("percentage")),
            "high": text(ticker.get("high")), "low": text(ticker.get("low")),
            "baseVolume": text(ticker.get("baseVolume")), "quoteVolume": text(ticker.get("quoteVolume")),
            "bid": text(ticker.get("bid")), "ask": text(ticker.get("ask")),
            "mark": text(ticker.get("markPrice") or info.get("markPrice") or info.get("markPx")),
            "index": text(ticker.get("indexPrice") or info.get("indexPrice") or info.get("idxPx"))}


def book_row(book: dict, depth: int) -> dict:
    limit = depth or 50
    return {"time": _stamp(book.get("timestamp")),
            "bids": [[text(level[0]), text(level[1])] for level in book.get("bids", [])[:limit]],
            "asks": [[text(level[0]), text(level[1])] for level in book.get("asks", [])[:limit]]}


def trade_base_size(instrument: dict | None, raw_amount: float, price: float = 0.0) -> float:
    """Convert a venue/CCXT trade quantity into base-currency units (e.g. BTC).

    Spot pairs pass through unchanged; linear contracts multiply by ``contractSize``
    (1 for Binance/Bybit, 0.01 for OKX BTC-USDT-SWAP, etc.); inverse contracts divide
    notional ``raw_amount * contractSize`` by ``price``.
    """
    amount = float(raw_amount)
    if not instrument:
        return amount
    if instrument.get("marketType") == "spot":
        return amount
    orientation = instrument.get("contractOrientation")
    if not orientation or orientation == "none":
        return amount
    raw_size = instrument.get("contractSize")
    if raw_size in (None, ""):
        return amount
    try:
        size = float(raw_size)
    except (TypeError, ValueError):
        return amount
    if size <= 0:
        return amount
    if orientation == "linear":
        return amount * size
    if orientation == "inverse" and price > 0:
        # Deribit reports trade amount directly in quote currency (USD notional), not contract count.
        if (instrument.get("venueId") or "").lower() == "deribit":
            return amount / float(price)
        return amount * size / float(price)
    return amount


def trade_row(trade: dict, instrument: dict | None = None) -> dict:
    px = trade.get("price")
    amt = trade.get("amount")
    if instrument is not None and amt is not None:
        amt = trade_base_size(instrument, float(amt), float(px) if px is not None else 0.0)
    return {"time": _stamp(trade.get("timestamp")), "price": text(px),
            "amount": text(amt), "side": trade.get("side"),
            "id": None if trade.get("id") is None else str(trade["id"])}


def funding_row(value: dict) -> dict:
    """``nextFundingTime`` is when ``rate`` is settled: CCXT's ``fundingTimestamp`` (its ``nextFundingTimestamp``
    is the settlement after that one, for the predicted next rate)."""
    settles = value.get("fundingTimestamp")
    return {"time": _stamp(value.get("timestamp")), "rate": text(value.get("fundingRate")),
            "nextFundingTime": str(int(settles) * MS) if settles else None,
            "mark": text(value.get("markPrice")), "index": text(value.get("indexPrice"))}


def open_interest_values(value: dict, instrument: dict) -> tuple[float | None, float | None]:
    """(base units, quote value) of one CCXT open interest record.

    - Linear contracts: ``openInterestAmount * contractSize`` is base units; ``openInterestValue`` is quote USD.
    - Inverse contracts (e.g. Binance Coin-M): Binance reports contracts in ``openInterestAmount`` (``* contractSize``
      = quote USD) and base coin (e.g. BTC) in ``openInterestValue``; other venues report quote USD in
      ``openInterestValue`` and optionally base in ``baseVolume``.
    """
    amount, size = value.get("openInterestAmount"), instrument.get("contractSize")
    orientation = instrument.get("contractOrientation")
    venue = str(instrument.get("venueId") or "").lower()
    if orientation == "inverse":
        if venue == "binance":
            raw_val = value.get("openInterestValue")
            base = float(raw_val) if raw_val is not None else None
            quote = float(amount) * float(size) if amount is not None and size is not None else None
            return base, quote
        raw_base = value.get("baseVolume")
        base = float(raw_base) if raw_base is not None else None
        raw_quote = value.get("openInterestValue")
        quote = float(raw_quote) if raw_quote is not None else (
            float(amount) * float(size) if amount is not None and size is not None else None
        )
        return base, quote
    base = float(amount) * float(size) if amount is not None and size is not None and orientation == "linear" else None
    quote = value.get("openInterestValue")
    return base, None if quote is None else float(quote)


def open_interest_row(value: dict, instrument: dict) -> dict:
    base, quote = open_interest_values(value, instrument)
    return {"time": _stamp(value.get("timestamp")), "value": text(base), "valueQuote": text(quote)}


# Valid public-channel order-book depth limits per exchange for CCXT Pro ``watch_order_book``.
# OKX MUST receive ``None`` so CCXT subscribes to the public 400-level ``books`` channel instead of
# VIP4-restricted ``books50-l2-tbt`` / ``books-l2-tbt``. Local slicing is applied afterwards in ``book_row``.
_ORDER_BOOK_LIMITS: dict[str, tuple[int, ...] | None] = {
    "okx": None,
    "coinbase": None,
    "hyperliquid": None,
    "kraken": (10, 25, 100, 500, 1000),
    "bybit": (1, 50, 200, 500),
    "kucoin": (5, 50),
    "binance": (5, 10, 20, 50, 100, 500, 1000),
    "bitget": (5, 15),
    "gate": (5, 10, 20, 50, 100),
    "htx": (5, 20, 150),
    "deribit": (1, 10, 20),
    "mexc": (5, 10, 20),
    "bitfinex": (1, 25, 100, 250),
    "cryptocom": (10, 50),
}


def order_book_watch_limit(exchange_id: str, depth: int | None) -> int | None:
    """Map a requested local slice depth to a legal public-channel ``watch_order_book`` limit."""
    ex = (exchange_id or "").strip().lower()
    if ex in _ORDER_BOOK_LIMITS:
        allowed = _ORDER_BOOK_LIMITS[ex]
        if allowed is None:
            return None
        want = int(depth) if depth and depth > 0 else allowed[0]
        for level in allowed:
            if level >= want:
                return level
        # Venues where full L2 accepts None when requesting deeper than partial depth channels.
        if ex in ("kucoin", "bitget", "gate", "htx", "deribit", "mexc"):
            return None
        return allowed[-1]
    return depth or None


class TradeStreamHub:
    """Single-connection CCXT Pro ``watch_trades`` bounded fanout hub shared by 1s live bars, footprint, and recording.

    One background ``watch_trades(symbol)`` task runs per ``(source_id, environment, symbol)`` and fans out
    normalized ``{"type": "trades", "rows": [...]}`` events to bounded consumer queues (drop-oldest backpressure).
    """

    def __init__(self, source, *, maxsize: int = 256) -> None:
        self.source = source
        self._hub = BoundedFanoutHub(maxsize=maxsize, policy="drop_oldest", sentinel=_HUB_CLOSED)
        self._tasks: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._subscribed: set[tuple[str, str, str]] = set()
        self._lock = asyncio.Lock()

    def active_streams(self) -> int:
        return len(self._tasks)

    async def subscribe(self, source_id: str, target) -> tuple[tuple[str, str, str], BoundedSubscriberQueue]:
        symbol = target.instrument["symbol"]
        key = (source_id, target.environment, symbol)
        async with self._lock:
            queue = self._hub.subscribe(key)
            if key in self._subscribed:
                queue.put_nowait({"type": "subscribed", "mode": "live"})
            task = self._tasks.get(key)
            if task is None or task.done():
                self._tasks[key] = asyncio.ensure_future(self._pump(key, target.instrument))
        return key, queue

    async def unsubscribe(self, key: tuple[str, str, str], queue: BoundedSubscriberQueue) -> None:
        task_to_cancel: asyncio.Task[None] | None = None
        async with self._lock:
            if self._hub.unsubscribe(key, queue):
                self._subscribed.discard(key)
                task_to_cancel = self._tasks.pop(key, None)
        if task_to_cancel is not None and not task_to_cancel.done():
            task_to_cancel.cancel()
            with contextlib.suppress(BaseException):
                await task_to_cancel

    def _broadcast(self, key: tuple[str, str, str], item: Any) -> None:
        self._hub.broadcast(key, item)

    async def _pump(self, key: tuple[str, str, str], instrument: dict[str, Any]) -> None:
        source_id, environment, symbol = key
        client = self.source.pro_client(source_id, environment)
        announced = False
        try:
            while self._hub.has_key(key):
                try:
                    batch = await client.watch_trades(symbol)
                except StopAsyncIteration:
                    break
                if not announced:
                    announced = True
                    self._subscribed.add(key)
                    self._broadcast(key, {"type": "subscribed", "mode": "live"})
                if batch:
                    rows = [trade_row(item, instrument) for item in batch]
                    self._broadcast(key, {"type": "trades", "rows": rows})
        except asyncio.CancelledError:
            raise
        except MarketError as exc:
            self._broadcast(key, {"type": "_error", "error": exc})
        except _watch_boundary_errors() as exc:
            mapped = await self.source._mapped(source_id, exc)
            self._broadcast(key, {"type": "_error", "error": mapped})
        finally:
            self._subscribed.discard(key)
            self._broadcast(key, _HUB_CLOSED)
            if self._tasks.get(key) is asyncio.current_task():
                self._tasks.pop(key, None)

    async def events(self, source_id: str, target):
        key, queue = await self.subscribe(source_id, target)
        try:
            while True:
                item = await queue.get()
                if item is _HUB_CLOSED:
                    return
                if item.get("type") == "_error":
                    raise item["error"]
                yield item
        finally:
            await self.unsubscribe(key, queue)

    async def close_venue(self, venue: str) -> None:
        keys = [k for k in list(self._tasks) if k[0] == venue]
        tasks = []
        async with self._lock:
            for key in keys:
                self._subscribed.discard(key)
                self._hub.close_key(key)
                task = self._tasks.pop(key, None)
                if task is not None and not task.done():
                    task.cancel()
                    tasks.append(task)
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task

    async def close(self) -> None:
        tasks = []
        async with self._lock:
            self._hub.close_all()
            self._subscribed.clear()
            for task in self._tasks.values():
                if not task.done():
                    task.cancel()
                    tasks.append(task)
            self._tasks.clear()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task


def _watch_boundary_errors() -> tuple[type[BaseException], ...]:
    """Concrete network/CCXT/client exception boundary for ``TradeStreamHub._pump``."""
    from ..network import TRANSPORT_ERRORS

    errs: list[type[BaseException]] = [*TRANSPORT_ERRORS, RuntimeError]
    try:
        import ccxt
        errs.append(ccxt.BaseError)
    except ImportError:
        pass
    return tuple(errs)


async def trade_stream_bars(events_iter, timeframe: str, source_id: str):
    """Aggregate normalized ``{"type": "trades", "rows": [...]}`` events (e.g. from ``TradeStreamHub``) into live bars."""
    from ..microstructure import normalize_trade_side
    from . import tick_agg

    step = timeframe_nanoseconds(timeframe)
    if step is None:
        raise MarketError(
            "unsupported",
            t("{Source} has no live {timeframe} stream", Source=source_id, timeframe=timeframe),
            source_id=source_id,
        )
    tracker = tick_agg.LiveTradeBarTracker(step)
    it: Any = events_iter.__aiter__()
    pending: asyncio.Task[Any] | None = None
    try:
        while True:
            task = pending if pending is not None else asyncio.ensure_future(it.__anext__())
            pending = task
            wait_s = _rollover_timeout(tracker)
            done, _ = await asyncio.wait({task}, timeout=wait_s)
            if not done:
                closed = tracker.flush_closed(now_ns())
                if closed is not None:
                    yield {"type": "bar", "closed": True, "row": closed}
                continue
            pending = None
            try:
                event = task.result()
            except StopAsyncIteration:
                return
            etype = event.get("type")
            if etype in ("subscribed", "gap"):
                yield event
                continue
            if etype != "trades":
                continue
            updated = False
            recv_ns = now_ns()
            for item in event.get("rows") or ():
                parsed = _parse_trade_stream_item(item, source_id, normalize_trade_side)
                if parsed is None:
                    continue
                tracker.observe_time(parsed[0], recv_ns)
                closed, did_update = tracker.add(*parsed)
                if closed is not None:
                    yield {"type": "bar", "closed": True, "row": closed}
                updated = updated or did_update
            if updated and tracker.current is not None:
                yield {"type": "bar", "closed": False, "row": tracker.current.copy()}
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending
        if hasattr(events_iter, "aclose"):
            await events_iter.aclose()


def _parse_trade_stream_item(item: dict[str, Any], source_id: str, normalize_trade_side) -> tuple[int, float, float, int, str] | None:
    raw_t, raw_p, raw_a = item.get("time"), item.get("price"), item.get("amount")
    if raw_t in (None, "") or raw_p in (None, "") or raw_a in (None, ""):
        return None
    try:
        ts, px, amt = int(raw_t), float(raw_p), float(raw_a)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(px) and px > 0.0 and math.isfinite(amt) and amt > 0.0):
        return None
    side_int, _ = normalize_trade_side(source_id, item.get("side"), normalized_taker=True)
    return ts, px, amt, side_int, str(item.get("id") or "")


async def ccxt_observations(client, symbol: str, kind: str, depth: int, *, instrument: dict | None = None):
    """CCXT Pro watch methods as session events (incremental books are kept by CCXT)."""
    announced = False
    exchange_id = str(getattr(client, "id", "") or "")
    while True:
        if kind == "ticker":
            event = {"type": "observation", "row": ticker_row(await client.watch_ticker(symbol))}
        elif kind == "order_book":
            req_limit = order_book_watch_limit(exchange_id, depth)
            book = await client.watch_order_book(symbol, req_limit)
            event = {"type": "observation", "row": book_row(book, depth)}
        else:
            trades = await client.watch_trades(symbol)
            event = {"type": "trades", "rows": [trade_row(item, instrument) for item in trades]}
        if not announced:
            announced = True
            yield {"type": "subscribed", "mode": "live"}
        yield event
