"""Regression tests for v0.3.1 Market stream lifecycle, WS errors, and market_closed recovery (build.md A.1-A.5)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import warnings
from datetime import UTC, datetime

import pytest

from modules.market.backend import calendars, common, live, live_aux, quotes
from modules.market.backend.app import Market
from modules.market.backend.common import NS, MarketError, ns_of_date
from modules.market.backend.sources import crypto_live, stream
from tests.fixtures.market.fake_ws import FakeBinance, FakeOkx
from tests.fixtures.market.replay import CcxtReplay, ReplayEgress, synthetic_row
from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series

OKX_SYNTHETIC_CATALOG = [
    {"url": "https://www.okx.com/api/v5/public/instruments?instType=SPOT", "body": {"code": "0", "msg": "", "data": []}},
    {"url": "https://www.okx.com/api/v5/public/instruments?instType=FUTURES", "body": {"code": "0", "msg": "", "data": []}},
    {"url": "https://www.okx.com/api/v5/public/instruments?instType=OPTION&uly=BTC-USD", "body": {"code": "0", "msg": "", "data": []}},
    {"url": "https://www.okx.com/api/v5/public/instruments?instType=OPTION&uly=ETH-USD", "body": {"code": "0", "msg": "", "data": []}},
    {
        "url": "https://www.okx.com/api/v5/public/instruments?instType=SWAP",
        "body": {
            "code": "0",
            "msg": "",
            "data": [{
                "alias": "", "baseCcy": "", "category": "1", "ctMult": "1", "ctType": "linear",
                "ctVal": "0.01", "ctValCcy": "BTC", "expTime": "", "instFamily": "BTC-USDT",
                "instId": "BTC-USDT-SWAP", "instType": "SWAP", "lever": "100",
                "listTime": "1573557408000", "lotSz": "0.01", "minSz": "0.01", "optType": "",
                "quoteCcy": "", "settleCcy": "USDT", "state": "live", "stk": "", "tickSz": "0.1",
                "uly": "BTC-USDT",
            }],
        },
    },
]
MINUTE = 60 * NS
T0 = ns_of_date("2025-01-06")  # Monday 00:00 UTC


class _Clock:
    def __init__(self, value: int):
        self.value = value

    def __call__(self) -> int:
        return self.value


@pytest.fixture
def clock(monkeypatch):
    clk = _Clock(T0 + 10 * NS)
    common.set_clock(clk)
    monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "*"})
    yield clk
    common.set_clock(None)


async def _okx_market(tmp_path, monkeypatch, server: FakeOkx) -> tuple[Market, CcxtReplay]:
    replay = CcxtReplay(monkeypatch, synthetic=True)
    replay.entries.extend(OKX_SYNTHETIC_CATALOG)
    market = Market(None, tmp_path, egress=ReplayEgress())
    source = market.registry.entry("okx").source
    source.urls = {
        **source.urls,
        "okx:business": server.url("/ws/v5/business"),
        "okx:public": server.url("/ws/v5/public"),
    }
    await market.start(load_catalogs=False)
    await market.instruments.load("okx", "okx", "contracts")
    return market, replay


async def _drain(iterator, into: list, stop: asyncio.Event):
    try:
        while not stop.is_set():
            into.append(await iterator.__anext__())
    except (StopAsyncIteration, asyncio.CancelledError):
        pass


# ── A.1: WsPool.close() unblocks waiting subscribers & _rotate_later() syncs added streams ──


def test_wspool_close_unblocks_events_and_triggers_upstream_rebuild(tmp_path, monkeypatch, clock):
    """A.1: WsPool.close() must wake waiting stream.events() immediately and trigger Upstream to rebuild a new pool."""
    monkeypatch.setattr(live, "BACKOFF", (0.02, 0.05))

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            # 1. Direct WsPool.close() test: stream.events() blocked on queue.get() must wake and exit.
            pool = crypto_live.okx_pool(market.egress, server.url("/ws/v5/business"), {})
            received = []

            async def consume():
                async for ev in stream.events(pool, "candle1m:BTC-USDT-SWAP"):
                    received.append(ev)

            consumer_task = asyncio.create_task(consume())
            for _ in range(100):
                if server.subscribed("candle1m:BTC-USDT-SWAP") == 1:
                    break
                await asyncio.sleep(0.02)
            assert server.subscribed("candle1m:BTC-USDT-SWAP") == 1

            await pool.close()
            await asyncio.wait_for(consumer_task, timeout=2.0)
            assert any(ev["type"] == "gap" for ev in received)

            # 2. Full Upstream integration: close_venue() closes old pool -> Upstream wakes and rebuilds a fresh pool.
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            items, stop = [], asyncio.Event()
            reader = market.sessions.open({"instrument": btc, "series": series, "start": str(T0)})
            task = asyncio.create_task(_drain(reader, items, stop))
            try:
                source = market.registry.entry("okx").source
                for _ in range(100):
                    if "okx:business" in source._pools and server.open_connections:
                        break
                    await asyncio.sleep(0.02)
                first_pool = source._pools["okx:business"]

                # Simulate proxy/route reset closing the venue pool while Upstream is still in connecting!
                await source.close_venue("okx")
                assert "okx:business" not in source._pools

                # Upstream must wake from old pool.close(), create a brand-new pool, and reach live.
                for _ in range(150):
                    if "okx:business" in source._pools and source._pools["okx:business"] is not first_pool:
                        if server.open_connections and any(c["subs"] for c in server.open_connections):
                            break
                    await asyncio.sleep(0.02)
                assert source._pools.get("okx:business") is not None
                assert source._pools["okx:business"] is not first_pool

                row = synthetic_row(T0 // 10**6, 60_000)
                await server.candle("BTC-USDT-SWAP", row, False)
                for _ in range(100):
                    if any(i["type"] == "status" and i["state"] == "live" for i in items):
                        break
                    await asyncio.sleep(0.02)
                assert any(i["type"] == "status" and i["state"] == "live" for i in items)
            finally:
                stop.set()
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                await reader.aclose()
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


def test_wspool_rotate_subscribes_streams_added_during_rotation_window(tmp_path, monkeypatch, clock):
    """A.1 (rotation race): streams subscribed during _rotate_later() must be subscribed on the new socket."""

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            pool = crypto_live.okx_pool(market.egress, server.url("/ws/v5/business"), {})
            pool.rotate_after = 0.05

            rotate_started = asyncio.Event()
            allow_finish_open = asyncio.Event()
            orig_open = stream._Connection.open
            open_calls = 0

            async def paused_open(self_conn):
                nonlocal open_calls
                open_calls += 1
                if open_calls == 2:
                    rotate_started.set()
                    await allow_finish_open.wait()
                await orig_open(self_conn)

            monkeypatch.setattr(stream._Connection, "open", paused_open)

            q1 = await pool.subscribe("candle1m:BTC-USDT-SWAP")
            await asyncio.wait_for(rotate_started.wait(), timeout=2.0)

            # Subscribe a second stream while rotation is mid-flight!
            q2 = await pool.subscribe("candle1m:ETH-USDT-SWAP")
            allow_finish_open.set()

            # Deliver a message on the new connection so first_message completes rotation.
            row = synthetic_row(T0 // 10**6, 60_000)
            for _ in range(100):
                if len(server.open_connections) >= 2:
                    await server.candle("BTC-USDT-SWAP", row, False)
                if pool.opened_connections >= 2:
                    break
                await asyncio.sleep(0.02)
            assert pool.opened_connections >= 2

            # After rotation completes, the new connection must have BOTH streams subscribed on the server!
            for _ in range(50):
                if server.open_connections and "candle1m:ETH-USDT-SWAP" in server.open_connections[-1]["subs"]:
                    break
                await asyncio.sleep(0.02)
            assert len(server.open_connections) == 1
            assert "candle1m:BTC-USDT-SWAP" in server.open_connections[0]["subs"]
            assert "candle1m:ETH-USDT-SWAP" in server.open_connections[0]["subs"]

            await server.candle("ETH-USDT-SWAP", row, False)
            got = []
            for _ in range(5):
                ev = await asyncio.wait_for(q2.get(), timeout=2.0)
                got.append(ev["type"])
                if ev["type"] == "bar":
                    break
            assert "bar" in got
            await pool.unsubscribe("candle1m:BTC-USDT-SWAP", q1)
            await pool.unsubscribe("candle1m:ETH-USDT-SWAP", q2)
            await pool.close()
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


# ── A.2: CancelledError distinguishes self-cancel from cancelled shared task ──


def test_cancelled_shared_loading_task_retries_but_self_cancel_exits(tmp_path, monkeypatch, clock):
    """A.2: Upstream.run(), AuxSession.run(), and Quotes.Feed.run() must retry when an awaited shared
    task is cancelled externally (cancelling() == 0), and exit cleanly when cancelled themselves."""
    monkeypatch.setattr(live, "BACKOFF", (0.01, 0.02))
    monkeypatch.setattr(live_aux, "BACKOFF", (0.01, 0.02))
    monkeypatch.setattr(quotes, "BACKOFF", (0.01, 0.02))

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            model = MarketInstrument.from_wire(btc)
            source = market.registry.entry("okx").source

            # 1) Upstream.run(): shared task cancelled externally -> retries and becomes live; self-cancel exits.
            shared_bar_task = asyncio.create_task(asyncio.sleep(60))
            bar_attempts = 0

            async def fake_bar_live(source_id, target, kind, timeframe, price_basis="last", depth=None):
                nonlocal bar_attempts
                bar_attempts += 1
                if bar_attempts == 1:
                    await shared_bar_task  # cancelled externally while Upstream.task is NOT cancelled!
                yield {"type": "subscribed", "mode": "live"}
                await asyncio.sleep(60)

            monkeypatch.setattr(source, "live", fake_bar_live)
            bar_series = ohlcv_series(model, "1m").to_dict()
            bar_items, bar_stop = [], asyncio.Event()
            bar_reader = market.sessions.open({"instrument": btc, "series": bar_series, "start": str(T0)})
            bar_drain = asyncio.create_task(_drain(bar_reader, bar_items, bar_stop))
            for _ in range(100):
                if bar_attempts == 1:
                    break
                await asyncio.sleep(0.01)
            shared_bar_task.cancel()  # external cancellation of shared task
            for _ in range(100):
                if any(i["type"] == "status" and i["state"] == "live" for i in bar_items):
                    break
                await asyncio.sleep(0.02)
            assert bar_attempts >= 2
            assert any(i["type"] == "status" and i["state"] == "live" for i in bar_items)
            upstream = next(iter(market.sessions.upstreams.values()))
            assert upstream.task is not None and not upstream.task.done()
            # Self-cancel exits cleanly.
            upstream.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await upstream.task
            bar_stop.set()
            bar_drain.cancel()
            with contextlib.suppress(BaseException):
                await bar_drain
            await bar_reader.aclose()

            # 2) AuxSession.run(): shared task cancelled externally -> retries and becomes live; self-cancel exits.
            shared_aux_task = asyncio.create_task(asyncio.sleep(60))
            aux_attempts = 0

            async def fake_aux_live(source_id, target, kind, timeframe, price_basis="last", depth=None):
                nonlocal aux_attempts
                aux_attempts += 1
                if aux_attempts == 1:
                    await shared_aux_task
                yield {"type": "subscribed", "mode": "live"}
                await asyncio.sleep(60)

            monkeypatch.setattr(source, "live", fake_aux_live)
            ticker_series = market_data_series(model, "ticker").to_dict()
            aux_items, aux_stop = [], asyncio.Event()
            aux_reader = market.sessions.open({"instrument": btc, "series": ticker_series})
            aux_drain = asyncio.create_task(_drain(aux_reader, aux_items, aux_stop))
            for _ in range(100):
                if aux_attempts == 1:
                    break
                await asyncio.sleep(0.01)
            shared_aux_task.cancel()
            for _ in range(100):
                if any(i["type"] == "status" and i["state"] == "live" for i in aux_items):
                    break
                await asyncio.sleep(0.02)
            assert aux_attempts >= 2
            aux_session = next(s for s in market.sessions.sessions.values() if isinstance(s, live_aux.AuxSession))
            assert aux_session.task is not None and not aux_session.task.done()
            aux_session.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await aux_session.task
            aux_stop.set()
            aux_drain.cancel()
            with contextlib.suppress(BaseException):
                await aux_drain
            await aux_reader.aclose()

            # 3) Quotes.Feed.run(): shared task cancelled externally -> retries and delivers quote; self-cancel exits.
            shared_q_task = asyncio.create_task(asyncio.sleep(60))
            q_attempts = 0

            async def fake_q_live(source_id, target, kind, timeframe=None, price_basis="last", depth=None):
                nonlocal q_attempts
                q_attempts += 1
                if q_attempts == 1:
                    await shared_q_task
                yield {"type": "subscribed", "mode": "live"}
                yield {"type": "ticker", "quote": crypto_live.make_quote(price="88000", last="88000", as_of=T0)}
                await asyncio.sleep(60)

            monkeypatch.setattr(source, "live", fake_q_live)
            feed = market.quotes.feed(btc, "production")
            consumer = quotes.QuoteConsumer(market.quotes)
            feed.attach(consumer)
            for _ in range(100):
                if q_attempts == 1:
                    break
                await asyncio.sleep(0.01)
            shared_q_task.cancel()
            for _ in range(100):
                if feed.quote is not None and feed.quote.get("price") == "88000":
                    break
                await asyncio.sleep(0.02)
            assert q_attempts >= 2
            assert feed.quote["price"] == "88000"
            assert feed.task is not None and not feed.task.done()
            feed.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await feed.task
            feed.detach(consumer)
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


def test_close_venue_cancelling_shared_loading_does_not_kill_upstream(tmp_path, monkeypatch, clock):
    """A.2 (real CryptoSource._loading): close_venue() cancelling _loading recovers instead of killing Upstream."""
    monkeypatch.setattr(live, "BACKOFF", (0.02, 0.05))

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            source = market.registry.entry("okx").source
            # Clear cached markets and stall the first _load so close_venue() cancels _loading mid-flight.
            orig_load = source._load
            load_started = asyncio.Event()
            load_calls = 0

            async def controlled_load(venue, client, environment):
                nonlocal load_calls
                load_calls += 1
                if load_calls == 1:
                    load_started.set()
                    await asyncio.sleep(60)
                await orig_load(venue, client, environment)

            monkeypatch.setattr(source, "_load", controlled_load)
            source._clients.clear()

            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            items, stop = [], asyncio.Event()
            reader = market.sessions.open({"instrument": btc, "series": series, "start": str(T0)})
            task = asyncio.create_task(_drain(reader, items, stop))
            try:
                await asyncio.wait_for(load_started.wait(), timeout=2.0)
                await source.close_venue("okx")

                # Upstream must stay alive, retry _load, subscribe on server, and go live.
                for _ in range(150):
                    if server.subscribed("candle1m:BTC-USDT-SWAP") >= 1:
                        break
                    await asyncio.sleep(0.02)
                assert load_calls >= 2
                await server.candle("BTC-USDT-SWAP", synthetic_row(T0 // 10**6, 60_000), False)
                for _ in range(100):
                    if any(i["type"] == "status" and i["state"] == "live" for i in items):
                        break
                    await asyncio.sleep(0.02)
                assert any(i["type"] == "status" and i["state"] == "live" for i in items)
            finally:
                stop.set()
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                await reader.aclose()
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


def test_target_lookup_error_inside_run_retries_instead_of_killing_task(tmp_path, monkeypatch, clock):
    """target = await in_worker(...) must be inside try loop in Upstream, AuxSession, and Quotes.Feed."""
    monkeypatch.setattr(live, "BACKOFF", (0.01,))

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            orig_target = market.data.target
            calls = 0

            def flaky_target(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise MarketError("source_unavailable", "transient target error", source_id="okx")
                return orig_target(*args, **kwargs)

            monkeypatch.setattr(market.data, "target", flaky_target)
            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            items, stop = [], asyncio.Event()
            reader = market.sessions.open({"instrument": btc, "series": series, "start": str(T0)})
            task = asyncio.create_task(_drain(reader, items, stop))
            try:
                for _ in range(150):
                    if server.subscribed("candle1m:BTC-USDT-SWAP") >= 1:
                        break
                    await asyncio.sleep(0.02)
                assert calls >= 2
                await server.candle("BTC-USDT-SWAP", synthetic_row(T0 // 10**6, 60_000), False)
                for _ in range(100):
                    if any(i["type"] == "status" and i["state"] == "live" for i in items):
                        break
                    await asyncio.sleep(0.02)
                assert any(i["type"] == "status" and i["state"] == "live" for i in items)
            finally:
                stop.set()
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                await reader.aclose()
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


# ── A.3: Zero-grace teardown on unhealthy/done session, zombie rebuild, route_changed, series_replaced ──


@pytest.mark.parametrize("bad_state", ["connecting", "recovering", "failed", "done_task"])
def test_unhealthy_or_done_session_tears_down_immediately_and_rebuilds_upstream(
    tmp_path, monkeypatch, clock, bad_state
):
    """A.3: Last consumer leaving a connecting/recovering/failed or upstream.task.done() session tears down
    with 0s grace (even when grace=10.0), so immediate resubscribe gets a fresh SeriesSession and Upstream."""

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        market.sessions.grace = 10.0
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            params = {"instrument": btc, "series": series, "start": str(T0)}

            s1 = await market.sessions._session(params)
            c1 = s1.add()
            up1 = s1.upstream
            assert up1 is not None

            if bad_state == "done_task":
                s1.state = "live"
                up1.state = "live"
                up1.task.cancel()
                with contextlib.suppress(BaseException):
                    await up1.task
                assert up1.task.done()
            else:
                s1.state = bad_state
                up1.state = bad_state

            # Remove last consumer -> must tear down immediately (0s grace), NOT wait 10s!
            s1.remove(c1)
            assert s1.key not in market.sessions.sessions
            assert up1.key not in market.sessions.upstreams

            # Immediate resubscribe gets a brand-new SeriesSession and brand-new Upstream!
            s2 = await market.sessions._session(params)
            assert s2 is not s1
            assert s2.upstream is not None and s2.upstream is not up1
            await s2.end()
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


def test_session_lookup_rebuilds_when_existing_upstream_task_is_done(tmp_path, monkeypatch, clock):
    """A.3: Sessions._session() must rebuild a fresh session when an existing session's upstream.task.done()."""

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            params = {"instrument": btc, "series": series, "start": str(T0)}

            s1 = await market.sessions._session(params)
            c1 = s1.add()
            up1 = s1.upstream
            assert up1 is not None and up1.task is not None
            # Simulate zombie session whose upstream task silently exited while state stayed connecting.
            up1.task.cancel()
            with contextlib.suppress(BaseException):
                await up1.task
            assert up1.task.done() and s1.state == "connecting"

            s2 = await market.sessions._session(params)
            assert s2 is not s1
            assert s2.upstream is not None and s2.upstream.task is not None and not s2.upstream.task.done()
            s1.consumers.discard(c1)
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


def test_route_changed_wakes_connecting_and_recovering_streams(tmp_path, monkeypatch, clock):
    """A.3: Market.route_changed() wakes streams stuck in connecting/recovering immediately."""
    monkeypatch.setattr(live, "BACKOFF", (60.0,))  # huge backoff: only route_changed() can wake it in < 2s!

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            source = market.registry.entry("okx").source

            attempts = 0
            fail_first = True

            async def flaky_live(source_id, target, kind, timeframe, price_basis="last", depth=None):
                nonlocal attempts
                attempts += 1
                if fail_first:
                    raise MarketError("source_unavailable", "proxy down", source_id="okx")
                yield {"type": "subscribed", "mode": "live"}
                await asyncio.sleep(60)

            monkeypatch.setattr(source, "live", flaky_live)
            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            items, stop = [], asyncio.Event()
            reader = market.sessions.open({"instrument": btc, "series": series, "start": str(T0)})
            task = asyncio.create_task(_drain(reader, items, stop))
            try:
                for _ in range(100):
                    if any(i["type"] == "status" and i["state"] == "connecting" and i["problem"] for i in items):
                        break
                    await asyncio.sleep(0.02)
                assert attempts == 1

                # Network comes back and route_changed() fires: must wake immediately (not wait 60s)!
                fail_first = False
                await market.route_changed()

                for _ in range(100):
                    if any(i["type"] == "status" and i["state"] == "live" for i in items):
                        break
                    await asyncio.sleep(0.02)
                assert attempts >= 2
                assert any(i["type"] == "status" and i["state"] == "live" for i in items)
            finally:
                stop.set()
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                await reader.aclose()
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


def test_series_replaced_schedules_attach_without_unawaited_warning(tmp_path, monkeypatch, clock):
    """A.3: Sessions.series_replaced() properly schedules fresh.attach(session) with no RuntimeWarning."""

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            s = await market.sessions._session({"instrument": btc, "series": series, "start": str(T0)})
            c = s.add()
            old_up = s.upstream
            from dataclasses import replace as dc_replace

            # Pretend the session previously came from another source so series_replaced rebinds upstream.
            s.plan = dc_replace(s.plan, source_id="other_source")

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", RuntimeWarning)
                market.sessions.series_replaced(s.plan.key)
                await asyncio.sleep(0.05)

            unawaited = [w for w in caught if "never awaited" in str(w.message)]
            assert not unawaited, f"Unawaited coroutine warnings: {[str(w.message) for w in unawaited]}"
            assert s.upstream is not None
            assert s.upstream.task is not None
            assert s.live_plan is s.upstream.plan
            assert old_up is not None
            s.remove(c)
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


# ── A.4: OKX & Binance WS subscription error frames fail immediately ──


def test_okx_and_binance_ws_error_frames_fail_immediately(tmp_path, monkeypatch, clock):
    """A.4: OKX and Binance WS subscription errors must immediately fail the bad stream, not hang in connecting."""

    async def scenario():
        # 1. OKX WS error frame over FakeOkx: bad stream fails, healthy sibling on same connection keeps working.
        okx_server = FakeOkx()
        await okx_server.start()
        market_okx, _ = await _okx_market(tmp_path / "okx", monkeypatch, okx_server)
        try:
            pool = crypto_live.okx_pool(market_okx.egress, okx_server.url("/ws/v5/business"), {})
            q_good = await pool.subscribe("candle1m:BTC-USDT-SWAP")
            q_bad = await pool.subscribe("candle1m:DELISTED-USDT-SWAP")
            for _ in range(50):
                if okx_server.open_connections and len(okx_server.open_connections[0]["subs"]) == 2:
                    break
                await asyncio.sleep(0.02)

            ws = okx_server.open_connections[0]["ws"]
            await ws.send_str(json.dumps({
                "event": "error",
                "code": "60018",
                "msg": "Wrong URL or channel:candle1m,instId:DELISTED-USDT-SWAP doesn't exist.",
            }))
            bad_ev = await asyncio.wait_for(q_bad.get(), timeout=2.0)
            assert bad_ev["type"] == "gap"
            assert bad_ev["problem"]["code"] == "not_found"
            assert "60018" in bad_ev["problem"]["message"] or "doesn't exist" in bad_ev["problem"]["message"]

            # Healthy sibling stream must NOT have received the error and must still receive bars.
            assert q_good.empty()
            await okx_server.candle("BTC-USDT-SWAP", synthetic_row(T0 // 10**6, 60_000), False)
            ev1 = await asyncio.wait_for(q_good.get(), timeout=2.0)
            ev2 = await asyncio.wait_for(q_good.get(), timeout=2.0)
            assert [ev1["type"], ev2["type"]] == ["subscribed", "bar"]
            await pool.close()
        finally:
            await market_okx.close()
            await okx_server.stop()

        # 2. Binance WS error frame over FakeBinance: matched via request id to the bad stream only.
        class _ErroringBinance(FakeBinance):
            async def on_text(self, connection, text):
                message = json.loads(text)
                self.messages.append(message)
                params = message.get("params", [])
                if "invalid@kline_1m" in params:
                    await connection["ws"].send_str(
                        json.dumps({"error": {"code": 2, "msg": "Invalid stream name"}, "id": message["id"]})
                    )
                    return
                for s in params:
                    if message["method"] == "SUBSCRIBE":
                        connection["subs"].add(s)
                    else:
                        connection["subs"].discard(s)
                await connection["ws"].send_str(json.dumps({"result": None, "id": message["id"]}))

        bn_server = _ErroringBinance()
        await bn_server.start()
        egress = ReplayEgress()
        pool_bn = crypto_live.binance_pool(egress, bn_server.url("/stream"))
        try:
            q_good = await pool_bn.subscribe("btcusdt@kline_1m")
            q_bad = await pool_bn.subscribe("invalid@kline_1m")
            bad_ev = await asyncio.wait_for(q_bad.get(), timeout=2.0)
            assert bad_ev["type"] == "gap"
            assert bad_ev["problem"]["code"] in ("not_found", "unsupported")
            assert q_good.empty()

            # Healthy sibling stream on the same Binance socket still receives klines!
            await bn_server.kline("btcusdt@kline_1m", "BTCUSDT", synthetic_row(T0 // 10**6, 60_000), 60_000, False)
            g1 = await asyncio.wait_for(q_good.get(), timeout=2.0)
            g2 = await asyncio.wait_for(q_good.get(), timeout=2.0)
            assert [g1["type"], g2["type"]] == ["subscribed", "bar"]

            # Unattributed Binance error frame falls back to wildcard "*" with fatal code.
            bn_routes = crypto_live.binance_route(json.dumps({"error": {"code": 2, "msg": "Invalid value"}}))
            assert bn_routes and bn_routes[0][0] == "*"
            assert bn_routes[0][1]["problem"]["code"] in live.FATAL
            await pool_bn.close()
        finally:
            await egress.close()
            await bn_server.stop()

    asyncio.run(scenario())


# ── A.5: market_closed recovery on open bar & _load_period off event loop ──


@pytest.mark.parametrize("upstream_mode", ["live", "delayed"])
def test_market_closed_transitions_back_to_live_or_delayed_on_open_bar(tmp_path, monkeypatch, clock, upstream_mode):
    """A.5: A session opened while market is closed transitions back to live/delayed when open bars arrive."""

    async def scenario():
        calendars.register_calendar("mt5:TestBroker", timezone="UTC", day_start=None, verified=True)
        # Sunday 2026-06-07 12:00 UTC -> market closed on 24/5 calendar.
        sun_noon = int(datetime(2026, 6, 7, 12, 0, tzinfo=UTC).timestamp()) * NS
        mon_open = int(datetime(2026, 6, 8, 1, 0, tzinfo=UTC).timestamp()) * NS
        clock.value = sun_noon

        market = Market(None, tmp_path, egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_listings(
                "mt5:TestBroker",
                [{
                    "code": "EURUSD", "name": "EURUSD", "assetClass": "fx",
                    "marketType": "cfd", "calendarId": "mt5:TestBroker",
                }],
                source="mt5",
            )[0]
            rec = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1m")

            bar_trigger = asyncio.Event()

            async def fake_mt5_live(*_args, **_kwargs):
                yield {"type": "subscribed", "mode": upstream_mode}
                await bar_trigger.wait()
                yield {
                    "type": "bar",
                    "closed": False,
                    "row": {
                        "time": mon_open, "close_time": mon_open + MINUTE,
                        "open": 1.1, "high": 1.11, "low": 1.09, "close": 1.105, "volume": 10.0,
                    },
                }
                await asyncio.sleep(60)

            mt5_src = market.registry.entry("mt5").source
            mt5_src._state["server"] = "TestBroker"
            market.registry.entry("mt5").coverage = await mt5_src.describe("mt5")
            monkeypatch.setattr(mt5_src, "live", fake_mt5_live)

            items, stop = [], asyncio.Event()
            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "start": str(sun_noon)})
            task = asyncio.create_task(_drain(reader, items, stop))
            try:
                for _ in range(100):
                    if any(i["type"] == "status" and i["state"] == "market_closed" for i in items):
                        break
                    await asyncio.sleep(0.02)
                assert [i["state"] for i in items if i["type"] == "status"][-1] == "market_closed"

                # Market opens on Monday and a live bar arrives -> status must flip to live/delayed BEFORE the bar!
                clock.value = mon_open + 5 * NS
                bar_trigger.set()
                for _ in range(100):
                    if any(i["type"] == "update" for i in items):
                        break
                    await asyncio.sleep(0.02)
                status_idx = next(
                    idx for idx, it in enumerate(items) if it["type"] == "status" and it["state"] == upstream_mode
                )
                update_idx = next(idx for idx, it in enumerate(items) if it["type"] == "update")
                assert status_idx < update_idx
            finally:
                stop.set()
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_load_period_runs_store_read_off_event_loop(tmp_path, monkeypatch, clock):
    """A.5: SeriesSession._load_period must execute Parquet/store reads on a worker thread, not the event loop."""

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _replay = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            four = ohlcv_series(MarketInstrument.from_wire(btc), "4h").to_dict()
            s = await market.sessions._session({"instrument": btc, "series": four, "start": str(T0)})
            assert not s.same_base()

            read_on_main: list[bool] = []
            orig_read = market.store.read

            def spy_read(*args, **kwargs):
                read_on_main.append(threading.current_thread() is threading.main_thread())
                return orig_read(*args, **kwargs)

            monkeypatch.setattr(market.store, "read", spy_read)
            await s.on_forming({
                "time": T0, "close_time": T0 + MINUTE,
                "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 5.0,
            })
            assert read_on_main, "store.read was never called"
            assert not any(read_on_main), f"store.read ran on main event-loop thread: {read_on_main}"
            await s.end()
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())


def test_aggregated_mt5_weekly_on_daily_live_base_does_not_emit_monday_as_closed_week(tmp_path, monkeypatch, clock):
    """P0 regression: live_plan.key == plan.key with live_plan.base='1d' != target='1w' must aggregate, not close on Monday."""

    async def scenario():
        calendars.register_calendar("mt5:TestBroker", timezone="UTC", day_start=None, verified=True)
        mon = int(datetime(2026, 6, 8, 0, 0, tzinfo=UTC).timestamp()) * NS
        tue = mon + 86_400 * NS
        clock.value = mon + 3600 * NS

        market = Market(None, tmp_path, egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_listings(
                "mt5:TestBroker",
                [{
                    "code": "EURUSD", "name": "EURUSD", "assetClass": "fx",
                    "marketType": "cfd", "calendarId": "mt5:TestBroker",
                }],
                source="mt5",
            )[0]
            rec = market.identity.record(iid)
            mt5_src = market.registry.entry("mt5").source
            mt5_src._state["server"] = "TestBroker"
            market.registry.entry("mt5").coverage = await mt5_src.describe("mt5")

            weekly = ohlcv_series(MarketInstrument.from_wire(rec), "1w").to_dict()
            s = await market.sessions._session({"instrument": rec, "series": weekly, "start": str(mon - 14 * 86_400 * NS)})
            # Plan stores 1d bars and aggregates to 1w; live_plan also streams 1d -> same_base() True, same_timeframe() False!
            assert s.same_base()
            assert not s.same_timeframe()

            emitted: list[dict] = []
            monkeypatch.setattr(s, "broadcast", emitted.append)
            await s.on_closed({
                "time": mon, "close_time": tue,
                "open": 1.10, "high": 1.12, "low": 1.09, "close": 1.11, "volume": 100.0,
            })
            # Monday 1d close MUST emit an updating forming 1w bar, NOT an append (closed 1w bar)!
            assert [e["type"] for e in emitted] == ["update"]
            assert s.last_closed is None or s.last_closed < mon

            # Tuesday forming bar must combine Monday's open/high/low/volume with Tuesday's bar.
            await s.on_forming({
                "time": tue, "close_time": tue + 86_400 * NS,
                "open": 1.11, "high": 1.15, "low": 1.10, "close": 1.14, "volume": 50.0,
            })
            assert emitted[-1]["type"] == "update"
            row = emitted[-1]["row"]
            assert float(row["open"]) == pytest.approx(1.10)
            assert float(row["high"]) == pytest.approx(1.15)
            assert float(row["low"]) == pytest.approx(1.09)
            assert float(row["volume"]) == pytest.approx(150.0)
            await s.end()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_retry_region_refusals_does_not_restart_permanent_failed_stream(tmp_path, monkeypatch, clock):
    """P1 regression: route_changed / retry_region_refusals must not restart permanently failed (non-403/451) streams."""

    async def scenario():
        server = FakeOkx()
        await server.start()
        market, _ = await _okx_market(tmp_path, monkeypatch, server)
        try:
            btc = (await market.instruments.resolve({"text": "okx:BTC/USDT:USDT"}))["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(btc), "1m").to_dict()
            s = await market.sessions._session({"instrument": btc, "series": series, "start": str(T0)})
            c = s.add()
            up = s.upstream
            assert up is not None
            if up.task is not None and not up.task.done():
                up.task.cancel()
                with contextlib.suppress(BaseException):
                    await up.task
            up.set_state("failed", MarketError("not_found", "Symbol delisted", source_id="okx").problem())
            old_task = up.task
            market.sessions.retry_region_refusals()
            assert up.task is old_task
            assert up.state == "failed"
            s.remove(c)
        finally:
            await market.close()
            await server.stop()

    asyncio.run(scenario())
