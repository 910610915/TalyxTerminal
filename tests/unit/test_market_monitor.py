"""Deterministic live-feed replay, without touching the user's alerts or fetching historical K-lines."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.market.backend.monitor import Monitor, initials
from modules.market.backend.monitor_rules import (
    MINUTE,
    condition,
    description,
    midnight,
    minutes,
    needs_bars,
    session,
    validate,
)
from modules.market.backend.workspace_store import WorkspaceStore

OPEN = int(datetime.fromisoformat("2026-12-10T09:30:00+08:00").timestamp() * 1000)
S = "000425.SZ"


def quote(t, price):
    return {"price": price, "time": t, "high": 11, "low": 9, "prevClose": 10, "limitUp": 11}


def rule(kind, value=10):
    return {"kind": kind, "value": value, "minutes": 5}


def test_session_and_rules():
    assert initials("徐工机械") == "XGJX"
    assert initials("拓维信息") == "TWXX"
    assert session(OPEN) == "交易中"
    assert session(OPEN + 121 * MINUTE) == "午休"
    assert session(OPEN + 330 * MINUTE) == "已收盘"
    assert session(OPEN + 2 * 86400000) == "休市"
    grid = minutes(midnight(OPEN))
    assert len(grid) == 240
    bars = {m: [m, 10, 10, 10, 10, 100] for m in grid[:120]}
    bars[grid[119]][5] = 300
    prev, q = quote(grid[119], 10), quote(grid[120], 11)
    assert condition(rule("rise"), prev, q, bars)
    assert condition(rule("volume", 3), prev, q, bars)
    assert condition(rule("volume", 3), prev, q, {}) is None
    assert condition(rule("rise"), prev, q, {}) is None
    assert condition(rule("unseal"), q, prev, bars)
    assert condition(rule("gain"), prev, q, bars)
    assert condition(rule("crossUp"), prev, q, bars)
    assert not condition(rule("crossUp"), quote(OPEN, 9), prev, bars)
    with pytest.raises(ValueError):
        validate({"cooldown": 5, "rules": [rule("gain", -1)]})


def test_relative_references_and_legacy_labels():
    old = [rule(k, 3) for k in ("gain", "loss", "rise", "fall", "pullback", "bounce")]
    new = validate({"cooldown": 10, "rules": old})["rules"]
    assert [description(r) for r in new] == [description(r) for r in old]
    assert all(r["cooldown"] == 10 for r in new)
    assert [r["basis"] for r in new] == ["prevClose", "prevClose", "minutes", "minutes", "high", "low"]
    assert [needs_bars(r) for r in new] == [False, False, True, True, False, False]
    q = dict(quote(OPEN, 10.3), open=10.2, start=10)
    assert condition(new[0], q, q, {})
    assert condition(new[4], q, q, {})
    assert condition(new[5], q, q, {})
    assert not condition(dict(new[0], basis="open"), q, q, {})
    assert condition(dict(new[0], basis="open"), q, dict(q, open=0), {}) is None
    assert condition(dict(new[0], basis="start"), q, q, {})
    assert condition(dict(new[0], basis="custom", customPrice=10), q, q, {})
    with pytest.raises(ValueError):
        validate({"cooldown": 5, "rules": [dict(new[0], basis="high")]})


def test_batch_custom_start_and_individual_edit(tmp_path, monkeypatch):
    async def run():
        store = WorkspaceStore(tmp_path / "workspace.sqlite")
        other = "002261.SZ"
        tasks = []
        source = SimpleNamespace(quotes_url="", _fetch_text=AsyncMock(return_value=""))
        registry = SimpleNamespace(enabled=lambda _: True, entry=lambda _: SimpleNamespace(source=source))
        market = SimpleNamespace(workspace_store=store, registry=registry, ctx=SimpleNamespace(call=AsyncMock()),
                                 track_task=tasks.append)
        m = Monitor(market)
        m.start = lambda: None
        m.catalog = lambda: {S: "徐工机械", other: "拓维信息"}
        custom = dict(rule("gain", 3), basis="custom", prices={S: 10}, cooldown=0)
        settings = {"rules": [custom, dict(rule("gain", 3), basis="start", cooldown=5)], "cooldown": 5}
        request = dict(action="add", query="000425 002261", revision=0, settings=settings)
        assert "error" in await m.request(request)
        assert not m.config["stocks"]
        custom["prices"][other] = 20
        await m.request(request)
        stocks = m.config["stocks"]
        assert [stocks[s]["rules"][0]["customPrice"] for s in (S, other)] == [10, 20]
        assert "prices" not in stocks[S]["rules"][0]
        tick = OPEN + MINUTE
        monkeypatch.setattr("modules.market.backend.monitor.now", lambda: tick)
        async def feed(seconds, price, delay=0):
            nonlocal tick
            tick = OPEN + MINUTE + 1000 * seconds
            monkeypatch.setattr("modules.market.backend.monitor.parse_tencent_quotes",
                                lambda _: {code: {"price": p, "asOfNs": (tick-delay)*1_000_000}
                                           for code, p in (("sz000425", price), ("sz002261", 20))})
            await m.poll()
        await feed(0, 9, 45000)
        assert "startPrice" not in stocks[S]
        await feed(3, 10)
        await feed(6, 10.3)
        await feed(9, 10)
        await feed(12, 10.4)
        assert len(m.events) == 3  # custom twice, start only once during cooldown
        await asyncio.gather(*tasks)
        restored = Monitor(market)
        restored.start = lambda: None
        assert restored.config["stocks"][S]["startPrice"] == 10
        await restored.request(dict(action="save", revision=1, symbols=[S], resetStart=True,
                                    settings={"rules": [settings["rules"][1]], "cooldown": 5}))
        assert restored.config["stocks"][other] == stocks[other]
        assert "startPrice" not in restored.config["stocks"][S]
        m = restored
        await feed(15, 10.5)
        assert Monitor(market).config["stocks"][S]["startPrice"] == 10.5
        store.close()
    asyncio.run(run())


def test_candidate_lookup_never_starts_monitoring(tmp_path):
    async def run():
        store = WorkspaceStore(tmp_path / "workspace.sqlite")
        try:
            monitor = Monitor(SimpleNamespace(workspace_store=store))
            monitor.catalog = lambda: {S: "徐工机械", "002261.SZ": "拓维信息", "000301.SZ": "东方盛虹"}
            for query in ("00042", "徐工", "xgjx"):
                assert (await monitor.request(dict(action="search", query=query)))["matches"] == {S: "徐工机械"}
            result = await monitor.request(dict(action="search", exact=True, query="000425，拓维信息 000425 0003"))
            assert result["matches"] == {S: "徐工机械", "002261.SZ": "拓维信息"}
            assert result["missing"] == ["0003"]
            assert monitor.config["stocks"] == {} and monitor.worker is None
        finally:
            store.close()
    asyncio.run(run())


def test_background_edges_cooldown_pause_and_recovery(tmp_path):
    async def run():
        store = WorkspaceStore(tmp_path / "monitor.sqlite")
        tasks = []
        ctx = SimpleNamespace(call=AsyncMock())
        market = SimpleNamespace(workspace_store=store, ctx=ctx, track_task=tasks.append)
        monitor = Monitor(market)
        monitor.start = lambda: None
        monitor.catalog = lambda: {S: "徐工机械"}
        settings = {"rules": [rule("crossUp"), rule("gain", 5)], "sound": True, "cooldown": 5}
        await monitor.request(dict(action="add", query="000425 000425", revision=0, settings=settings))
        assert list(monitor.config["stocks"]) == [S]

        def feed(seconds, price, age=0):
            t = OPEN + seconds * 1000
            monitor.accept(S, quote(t, price), t + age)

        feed(0, 9)
        feed(3, 10.5)
        feed(3, 10.5)
        feed(6, 9)
        feed(9, 11)
        assert len(monitor.events) == 2
        feed(302, 9)
        feed(305, 11, 45000)
        feed(355, 11)
        assert len(monitor.events) == 2
        feed(358, 9)
        feed(361, 11)
        assert len(monitor.events) == 4
        await monitor.request(dict(action="enable", symbols=[S], enabled=False, revision=1))
        feed(680, 9)
        feed(683, 11)
        await asyncio.gather(*tasks)
        assert ctx.call.await_count == 4
        assert ctx.call.await_args.args[0] == "platform.notifications.toast"
        assert ctx.call.await_args.args[1]["silent"] is False
        restored = Monitor(market)
        assert len(restored.events) == 4
        assert not restored.config["stocks"][S]["enabled"]
        assert "error" in await restored.request(dict(action="remove", revision=1, symbols=[S]))
        store.close()
    asyncio.run(run())


def test_restored_monitor_runs_without_panel(tmp_path, monkeypatch):
    async def run():
        store = WorkspaceStore(tmp_path / "workspace.sqlite")
        tasks = []
        ctx = SimpleNamespace(call=AsyncMock())
        source = SimpleNamespace(quotes_url="https://example.invalid/", _fetch_text=AsyncMock(return_value="snapshot"))
        registry = SimpleNamespace(enabled=lambda key: True, entry=lambda key: SimpleNamespace(source=source),
                                   call=AsyncMock())
        market = SimpleNamespace(workspace_store=store, ctx=ctx, track_task=lambda t: tasks.append(t) or t,
                                 registry=registry)
        initial = Monitor(market)
        initial.start = lambda: None
        initial.catalog = lambda: {S: "徐工机械"}
        settings = {"rules": [rule("crossUp")], "sound": False, "cooldown": 5}
        await initial.request(dict(action="add", query="000425", revision=0, settings=settings))
        tick = OPEN + 3000
        price = 9
        monkeypatch.setattr("modules.market.backend.monitor.now", lambda: tick)
        monkeypatch.setattr("modules.market.backend.monitor.parse_tencent_quotes",
                            lambda _: {"sz000425": {"price": price, "asOfNs": tick * 1_000_000}})
        restored = Monitor(market)
        restored.start()
        try:
            await asyncio.sleep(0)
            assert restored.quotes[S]["price"] == 9
            tick += 3000
            price = 11
            restored.wake.set()
            for _ in range(20):
                await asyncio.sleep(0)
                if ctx.call.await_count:
                    break
            assert ctx.call.await_count == 1
            assert ctx.call.await_args.args[1]["silent"]
            registry.call.assert_not_awaited()
        finally:
            restored.worker.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            store.close()
    asyncio.run(run())


def test_import_global_watchlists_in_display_order_without_mutating_monitor(tmp_path):
    store = WorkspaceStore(tmp_path / "workspace.sqlite")
    try:
        monitor = Monitor(SimpleNamespace(workspace_store=store))

        def member(symbol, venue="CN", asset="equity"):
            return {"instrument": {"symbol": symbol, "assetClass": asset, "venueId": venue}}

        for pos, name, members in [
            (2, "B", [member("000425.SZ"), member("600519.SH")]),
            (1, "A", [member("000710.SZ"), member("SPY", "US"), member("000300.SH", asset="index")]),
        ]:
            store.put_watchlist({"id": name, "name": name, "revision": 1,
                                 "sections": [{"members": members}]}, position=pos)
        assert store.list_watchlists("one") == store.list_watchlists("two")
        assert monitor.lists() == {"lists": [
            {"name": "A", "symbols": ["000710.SZ"]},
            {"name": "B", "symbols": ["000425.SZ", "600519.SH"]},
        ]}
        store.delete_watchlist("A")
        assert [item["name"] for item in monitor.lists()["lists"]] == ["B"]
        assert not monitor.config["stocks"]
    finally:
        store.close()
