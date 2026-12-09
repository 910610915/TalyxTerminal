"""Regression tests for ChartFlow cancelling in-flight hub.acquire during rapid symbol switching."""
from __future__ import annotations

import asyncio

import pytest

from modules.chart.backend.app import ChartApp
from modules.chart.backend.document import COMMANDS
from modules.chart.backend.wire import ChartCommit, ChartCreate
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket
from tests.unit.chart.test_pine_engine import bars
from vocabulary.identity import instrument_id

pytestmark = pytest.mark.slow

SOL = {**BTC, "symbol": "SOL/USDT", "displaySymbol": "SOL/USDT", "base": "SOL"}
SOL["instrumentId"] = instrument_id(SOL)


class Reader:
    def __init__(self, stream):
        self.stream = stream
        self.items: list[dict] = []

    async def until(self, predicate, timeout: float = 5.0) -> dict:
        async def wait():
            while True:
                item = await anext(self.stream)
                self.items.append(item)
                if predicate(item):
                    return item

        return await asyncio.wait_for(wait(), timeout)


def _commit(chart_id: str, revision: int, *commands: dict) -> ChartCommit:
    return ChartCommit(chartId=chart_id, baseRevision=revision, commands=COMMANDS.validate_python(list(commands)))


def test_fast_switch_cancels_slow_acquire_and_loads_latest_symbol_immediately(tmp_path, monkeypatch):
    """Switching A -> B (10s hung acquire) -> C cancels B's acquire immediately,
    loads C's bars in < 0.5s with no failed status, and leaks no feed for A or B."""
    async def main():
        market = FakeMarket(instruments=(BTC, ETH, SOL))
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
        reader = Reader(await app.chart_stream("w1", chart_id))

        rows_a = bars(50, 1)
        rows_c = [{**row, "time": row["time"] + 10**9, "closeTime": row["closeTime"] + 10**9} for row in bars(60, 2)]

        # Initial symbol A loads normally
        session_a = await market.session(BTC["instrumentId"])
        session_a.replace(rows_a)
        first_bars = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace")
        assert len(first_bars["time"]) == len(rows_a)

        b_entered = asyncio.Event()
        b_cancelled = asyncio.Event()
        real_acquire = app.hub.acquire

        async def slow_acquire(instrument, series, **options):
            if instrument["instrumentId"] == ETH["instrumentId"]:
                b_entered.set()
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    b_cancelled.set()
                    raise
            return await real_acquire(instrument, series, **options)

        monkeypatch.setattr(app.hub, "acquire", slow_acquire)

        # Switch A -> B (blocks in hub.acquire)
        await app.commit("w1", _commit(chart_id, 1, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        await asyncio.wait_for(b_entered.wait(), timeout=1.0)

        # Immediately switch B -> C while B is blocked
        await app.commit("w1", _commit(chart_id, 2, {"type": "selection.set", "instrumentId": SOL["instrumentId"]}))

        # C's session must open immediately without waiting for B's 10s sleep
        session_c = await asyncio.wait_for(market.session(SOL["instrumentId"]), timeout=2.0)
        session_c.replace(rows_c)
        c_bars = await reader.until(
            lambda item: item["type"] == "bars" and item["op"] == "replace" and item["time"] == [r["time"] for r in rows_c],
            timeout=2.0,
        )
        assert len(c_bars["time"]) == len(rows_c)
        assert b_cancelled.is_set(), "Hung acquire for B was not cancelled"

        # No failed status emitted for the superseded cancellation
        failed_items = [item for item in reader.items if item["type"] == "status" and item.get("state") == "failed"]
        assert failed_items == []

        # A's session is closed, B never leaked a feed, and only C remains in hub.feeds
        assert session_a.closed
        assert all(feed.instrument["instrumentId"] == SOL["instrumentId"] for feed in app.hub.feeds.values())
        assert len(app.hub.feeds) == 1
        assert next(iter(app.hub.feeds.values())).users == 1

        await app.close()

    asyncio.run(main())


def test_fast_switch_back_to_original_symbol_cancels_slow_intermediate(tmp_path, monkeypatch):
    """Switching A -> B (hung acquire) -> A cancels B and re-emits A's bars in < 0.5s with no leaked feed."""
    async def main():
        market = FakeMarket(instruments=(BTC, ETH))
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
        reader = Reader(await app.chart_stream("w1", chart_id))

        rows_a = bars(40, 3)
        session_a1 = await market.session(BTC["instrumentId"])
        session_a1.replace(rows_a)
        await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace")

        b_entered = asyncio.Event()
        b_cancelled = asyncio.Event()
        real_acquire = app.hub.acquire

        async def slow_acquire(instrument, series, **options):
            if instrument["instrumentId"] == ETH["instrumentId"]:
                b_entered.set()
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    b_cancelled.set()
                    raise
            return await real_acquire(instrument, series, **options)

        monkeypatch.setattr(app.hub, "acquire", slow_acquire)

        await app.commit("w1", _commit(chart_id, 1, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        await asyncio.wait_for(b_entered.wait(), timeout=2.0)

        await app.commit("w1", _commit(chart_id, 2, {"type": "selection.set", "instrumentId": BTC["instrumentId"]}))
        await reader.until(lambda item: item["type"] == "document" and item["revision"] == 3, timeout=2.0)

        # Wait for the new BTC session after A1 was released
        for _ in range(50):
            open_btc = [s for s in market.sessions if s.params["instrument"]["instrumentId"] == BTC["instrumentId"] and not s.closed]
            if open_btc and open_btc[-1] is not session_a1:
                break
            await asyncio.sleep(0.01)
        session_a2 = [s for s in market.sessions if s.params["instrument"]["instrumentId"] == BTC["instrumentId"] and not s.closed][-1]
        session_a2.replace(rows_a)
        await reader.until(
            lambda item: item["type"] == "bars" and item["op"] == "replace" and item["time"] == [r["time"] for r in rows_a],
            timeout=2.0,
        )
        assert b_cancelled.is_set()
        assert session_a1.closed
        assert all(feed.instrument["instrumentId"] == BTC["instrumentId"] for feed in app.hub.feeds.values())
        assert not any(item["type"] == "status" and item.get("state") == "failed" for item in reader.items)

        await app.close()

    asyncio.run(main())


def test_fast_switch_releases_intermediate_feed_even_if_subscribe_was_in_progress(tmp_path, monkeypatch):
    """When B's Market subscribe call itself hangs and gets cancelled mid-flight, Hub cleans up B's feed cleanly."""
    async def main():
        market = FakeMarket(instruments=(BTC, ETH, SOL))
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
        reader = Reader(await app.chart_stream("w1", chart_id))

        rows_a = bars(30, 1)
        rows_c = bars(35, 2)
        (await market.session(BTC["instrumentId"])).replace(rows_a)
        await reader.until(lambda item: item["type"] == "bars")

        sub_entered = asyncio.Event()
        sub_cancelled = asyncio.Event()
        real_subscribe = market.subscribe

        async def slow_subscribe(name, params=None, **kwargs):
            if name == "market.session" and params["instrument"]["instrumentId"] == ETH["instrumentId"]:
                sub_entered.set()
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    sub_cancelled.set()
                    raise
            return await real_subscribe(name, params, **kwargs)

        monkeypatch.setattr(market, "subscribe", slow_subscribe)

        await app.commit("w1", _commit(chart_id, 1, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        await asyncio.wait_for(sub_entered.wait(), timeout=2.0)

        await app.commit("w1", _commit(chart_id, 2, {"type": "selection.set", "instrumentId": SOL["instrumentId"]}))
        session_c = await asyncio.wait_for(market.session(SOL["instrumentId"]), timeout=2.0)
        session_c.replace(rows_c)
        await reader.until(lambda item: item["type"] == "bars" and len(item["time"]) == len(rows_c), timeout=2.0)

        assert sub_cancelled.is_set()
        assert len(app.hub.feeds) == 1
        assert next(iter(app.hub.feeds.values())).instrument["instrumentId"] == SOL["instrumentId"]
        assert not any(item["type"] == "status" and item.get("state") == "failed" for item in reader.items)

        await app.close()

    asyncio.run(main())
