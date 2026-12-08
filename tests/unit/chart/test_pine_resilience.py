"""Pine engine resilience, watchdog recovery, replay isolation, feed atomicity, and history trimming."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic

from modules.chart.backend.feeds import Hub, syminfo_of
from modules.chart.backend.marketdata import Market
from modules.chart.backend.pine import engine as pine_engine_mod
from modules.chart.backend.pine import history as pine_history
from modules.chart.backend.pine.engine import (
    MAX_BARS,
    SLEEP_JUMP_SECONDS,
    STEP_SECONDS,
    Definition,
    Instance,
    PineEngine,
    Worker,
)
from modules.chart.backend.pine.indicators import Indicators
from modules.chart.backend.pine.process import PineProcess
from modules.chart.backend.pine.visible import Range
from tests.unit.chart.fake_market import BTC, FakeMarket, series_of
from tests.unit.chart.test_alerts import settle
from tests.unit.chart.test_pine_engine import SYMINFO, Collector, bars, columns, project, run
from tests.unit.chart.test_pine_lookahead import HISTORY, OWN, SCRIPT, daily, hours


def _purge_pyne_import_hook() -> None:
    """Remove pynecore's PyneImportHook from sys.meta_path so Cython modules like zmq remain importable."""
    sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "PyneImportHook"]


def test_pine_engine_attach_replays_forming_frame(tmp_path: Path) -> None:
    async def _run() -> None:
        engine = PineEngine(tmp_path / "logs")
        defn = Definition(digest="d1", path=tmp_path / "vol.py")
        params: dict = {}
        share = ("feed-1", defn, json.dumps(params, sort_keys=True))
        inst = Instance("inst-1", "feed-1", defn, params)
        inst.output = {
            "meta": [{"id": "volume", "kind": "plot"}],
            "behindChart": False,
            "noScale": True,
            "time": [1000, 2000],
            "values": {"volume": [10.0, 20.0]},
            "colors": {},
            "drawings": None,
            "forming": {"op": "update", "time": [3000], "values": {"volume": [42.0]}, "colors": {}},
        }
        engine.instances[share] = inst

        received: list[dict] = []
        await engine.attach("feed-1", defn, params, received.append)
        assert [msg["op"] for msg in received] == ["replace", "update"]
        assert received[1]["values"]["volume"] == [42.0]

    asyncio.run(_run())


@pytest.mark.slow
def test_replay_security_does_not_peek_future_htf_bars(tmp_path):
    """Replay mode with replay=True never leaks future closed HTF OHLCV when stepping mid-day."""
    async def main():
        rows = {OWN: hours(1), "OKX:ETHUSDT": hours(2)}
        engine = PineEngine(tmp_path / "logs")

        def supply(symbol, timeframe, start):
            all_days = daily(rows[symbol], len(rows[symbol]))
            asyncio.get_running_loop().call_soon(engine.set_secondary, (symbol, timeframe), columns(all_days), None)
            return lambda: None

        engine.supply = supply
        try:
            engine.set_series("replay:1", {**SYMINFO, "period": "60"}, columns(rows[OWN][:HISTORY]), None, replay=True)
            live = Collector()
            await engine.attach("replay:1", project(tmp_path / "replay_la", {"main.py": SCRIPT}), {}, live)
            await live.wait(1)
            assert live.items[0]["op"] == "replace", live.items[0]

            all_day_closes = [bar["close"] for bar in daily(rows[OWN], len(rows[OWN]))]
            for index in range(HISTORY, 24 * 6):
                engine.bar("replay:1", rows[OWN][index], True)
                await live.wait(1 + index - HISTORY + 1)

            _times, values = live.rows()
            day4_close = all_day_closes[4]
            day5_close = all_day_closes[5]
            assert day4_close != day5_close
            for index in range(24 * 5, HISTORY):
                assert values["off0"][index] == pytest.approx(day4_close)
                assert values["on0"][index] != pytest.approx(day5_close)
            for index in range(HISTORY, 24 * 6 - 1):
                assert values["off0"][index] != pytest.approx(day5_close), f"Lookahead leaked at bar {index}: got {values['off0'][index]}"
                assert values["on0"][index] != pytest.approx(day5_close), f"Lookahead on0 leaked at bar {index}: got {values['on0'][index]}"
            assert values["off0"][24 * 6 - 1] == pytest.approx(day5_close)
            assert values["on1"][24 * 6 - 1] == pytest.approx(day4_close)
        finally:
            await engine.close()

    run(main())


def test_replay_intrabars_does_not_peek_future(tmp_path):
    """intrabars.Feed.window caps forming/future intrabars in replay mode."""
    try:
        from pynecore import lib

        from modules.chart.backend.pine import feed as pine_feed
        from modules.chart.backend.pine import intrabars

        feeds_dir = tmp_path / "feeds"
        feeds_dir.mkdir()
        path = pine_feed.feed_file(feeds_dir, "AAPL", "1")
        lines = [
            ["c", 0, 60_000, 100.0, 101.0, 99.0, 100.5, 1.0],
            ["c", 300_000, 360_000, 200.0, 205.0, 195.0, 204.0, 2.0],
            ["f", 60_000, 120_000, 300.0, 301.0, 299.0, 300.5, 3.0],
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in lines), encoding="utf-8")

        replay_feed = pine_feed.TalyxFeed(
            symbol="AAPL",
            timeframe="1",
            config=pine_feed.TalyxFeedConfig(directory=str(feeds_dir), history_through=0, replay=True),
        )
        intrabars.serve(replay_feed)
        intrabars.closing(0, 300_000)
        prev_time = getattr(lib, "_time", 0)
        prev_confirmed = lib.barstate.isconfirmed
        try:
            lib._time = 0
            lib.barstate.isconfirmed = False
            f = intrabars.Feed(replay_feed, ["close"], False)
            assert f.window() == [100.5]
        finally:
            lib._time = prev_time
            lib.barstate.isconfirmed = prev_confirmed
            intrabars.serve(None)
    finally:
        _purge_pyne_import_hook()


def test_pine_process_read_isolates_callback_errors(tmp_path):
    """One failing on_message callback does not kill PineProcess._read or skip cleanup."""
    async def main():
        seen = []
        exited = []

        def on_message(msg):
            seen.append(msg)
            if msg.get("boom"):
                raise RuntimeError("boom in callback")

        proc = PineProcess(
            (), tmp_path / "pine.log", tmp_path / "feeds", tmp_path / "pycache",
            on_message, lambda: exited.append(True),
        )

        class FakeStdout:
            def __init__(self, lines):
                self._lines = list(lines)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._lines:
                    raise StopAsyncIteration
                return self._lines.pop(0)

        class FakeProcess:
            stdout = FakeStdout([b'{"id":"1","boom":true}\n', b'{"id":"2","ok":true}\n'])

            async def wait(self):
                return 0

        class FakeJob:
            closed = False

            def close(self):
                self.closed = True

        proc.process = FakeProcess()
        proc.job = FakeJob()
        await proc._read()
        assert len(seen) == 2 and seen[1]["id"] == "2"
        assert exited == [True] and proc.job.closed is True

    asyncio.run(main())


def test_talyx_feed_atomic_concurrent_read_write(tmp_path):
    """TalyxFeed.read() with open_shared_read never fails under concurrent atomic replacements."""
    try:
        from modules.chart.backend.pine.feed import TalyxFeed, TalyxFeedConfig, feed_file

        path = feed_file(tmp_path, "OKX:BTC/USDT", "1")
        write_text_atomic(path, json.dumps(["c", 1000, 2000, 1.0, 2.0, 0.5, 1.5, 10.0]) + "\n")
        feed = TalyxFeed(symbol="OKX:BTC/USDT", timeframe="1", config=TalyxFeedConfig(directory=str(tmp_path), history_through=0))
        errors = []
        stop = threading.Event()

        def writer():
            for i in range(40):
                try:
                    content = "".join(
                        json.dumps(["c", 1000 + j * 1000, 2000 + j * 1000, 1.0, 2.0, 0.5, 1.5, 10.0]) + "\n"
                        for j in range(1, (i % 5) + 2)
                    )
                    write_text_atomic(path, content)
                except Exception as err:  # noqa: BLE001
                    errors.append(err)
                time.sleep(0.001)
            stop.set()

        thread = threading.Thread(target=writer)
        thread.start()
        while not stop.is_set():
            try:
                feed.read()
            except Exception as err:  # noqa: BLE001
                errors.append(err)
        thread.join()
        assert errors == []
    finally:
        _purge_pyne_import_hook()


def test_security_symbol_resolution_and_lossless_syminfo(tmp_path):
    """Prefixless symbols like AAPL do not become 'aapl:', and derivative syminfo preserves canonical symbol."""
    async def main():
        looked_up = []

        class FakeMarketLookup:
            async def records(self, symbols):
                looked_up.extend(symbols)
                raise ContractError("not_found", "stop after recording lookup")

            async def timezone(self, calendar_id):
                return "UTC"

        hub = SimpleNamespace(market=FakeMarketLookup())
        failed_msgs = []
        engine = SimpleNamespace(secondary_failed=lambda need, msg: failed_msgs.append((need, msg)), supply=None)
        indicators = Indicators(engine, SimpleNamespace(), hub)

        await indicators.follow_secondary("AAPL", "1D", None)
        await indicators.follow_secondary("OKX:BTC/USDT:USDT", "60", None)
        assert looked_up == ["AAPL", "okx:BTC/USDT:USDT"]

        swap = {
            "venueId": "okx",
            "symbol": "BTC/USDT:USDT",
            "displaySymbol": "BTCUSDT.P",
            "name": "BTC Perpetual",
            "assetClass": "crypto",
            "calendarId": "24_7",
        }
        info = await syminfo_of(FakeMarketLookup(), swap, {"timeframe": "1h"})
        assert info["prefix"] == "OKX"
        assert info["ticker"] == "BTC/USDT:USDT"

    asyncio.run(main())


def test_sleep_jump_shifts_pending_since_and_prevents_false_timeout():
    worker = object.__new__(Worker)
    worker.last_tick = 100.0
    inst = Instance("i1", "k1", Definition("d", Path("x.py")), {})
    inst.enqueue_step(STEP_SECONDS, "closed")
    inst.running = True
    inst.since = 99.5
    worker.instances = {"i1": inst}

    jumped = worker._shift_sleep(100.0 + SLEEP_JUMP_SECONDS + 30.0)
    assert jumped is True
    assert inst.since == pytest.approx(99.5 + SLEEP_JUMP_SECONDS + 30.0)


def test_forming_tick_coalescing_host_and_worker_and_forming_file(tmp_path):
    try:
        from modules.chart.backend.pine.feed import (
            TalyxFeed,
            TalyxFeedConfig,
            feed_file,
            forming_file,
            row_line,
        )
        from modules.chart.backend.pine.worker import Instance as WorkerInstance

        inst = Instance("i1", "k", Definition("d", Path("x.py")), {})
        for _ in range(10):
            inst.enqueue_step(STEP_SECONDS, "forming")
        assert len(inst.pending) == 1
        assert inst.pending_meta[0] == ["forming", 10]
        inst.complete_steps(10)
        assert not inst.pending

        w_inst = object.__new__(WorkerInstance)
        w_inst._q = deque()
        w_inst._q_cond = threading.Condition()
        w_inst.queued = 0
        for n in range(5):
            w_inst.push({"time": 1000, "close": 100.0 + n}, False, n + 1)
        assert len(w_inst._q) == 1
        assert w_inst.queued == 1
        bar, closed, seq, skipped = w_inst._q[0]
        assert closed is False and seq == 5 and skipped == 4 and bar["close"] == 104.0

        jsonl = feed_file(tmp_path, "OKX:BTCUSDT", "1")
        jsonl.write_text(json.dumps(row_line("c", {"time": 1000, "closeTime": 1060, "open": 10.0, "high": 12.0, "low": 9.0, "close": 11.0, "volume": 5.0})) + "\n", encoding="utf-8")
        ff = forming_file(tmp_path, "OKX:BTCUSDT", "1")
        ff.write_text(json.dumps(row_line("f", {"time": 2000, "closeTime": 2060, "open": 11.0, "high": 13.0, "low": 10.0, "close": 12.5, "volume": 3.0})) + "\n", encoding="utf-8")
        provider = TalyxFeed(config=TalyxFeedConfig(directory=str(tmp_path), history_through=0, replay=False))
        provider.symbol, provider.timeframe = "OKX:BTCUSDT", "1"
        provider.read()
        assert len(provider.closed) == 1
        assert provider.forming is not None and provider.forming[1] == 2000 and provider.forming[6] == 12.5
    finally:
        _purge_pyne_import_hook()


def test_long_running_window_trims_to_max_bars_and_hub_cleans_locks():
    rng = Range({"bars": 50}, [])
    for idx in range(MAX_BARS + 25):
        rng.bar(idx * 60_000)
    assert len(rng.times) == MAX_BARS

    inst = Instance("i1", "k", Definition("d", Path("x.py")), {})
    inst.apply({
        "op": "replace", "meta": [], "behindChart": True, "noScale": False,
        "time": list(range(MAX_BARS)), "values": {"a": [1.0] * MAX_BARS}, "colors": {},
    })
    inst.apply({"op": "append", "time": [MAX_BARS, MAX_BARS + 1], "values": {"a": [2.0, 3.0]}, "colors": {}})
    assert len(inst.output["time"]) == MAX_BARS
    assert inst.output["time"][-1] == MAX_BARS + 1

    async def check_feed_and_hub():
        hub = Hub(Market(FakeMarket()))
        feed = await hub.acquire(BTC, series_of(BTC))
        assert feed.key in hub.locks
        feed.cap = 10
        feed.append_columns({
            "time": list(range(15)), "closeTime": list(range(15)),
            "open": [1.0] * 15, "high": [1.0] * 15, "low": [1.0] * 15,
            "close": [1.0] * 15, "volume": [1.0] * 15,
        })
        assert len(feed.columns["time"]) == 10
        assert feed.columns["time"][0] == 5
        await hub.release(feed)
        assert feed.key not in hub.locks
        await hub.close()

    asyncio.run(check_feed_and_hub())


@pytest.mark.slow
def test_stuck_instance_not_poisoned_and_revives_on_retry_or_restart(tmp_path, monkeypatch):
    """A stuck script is moved into abandoned, does not poison cache, and innocent siblings recover silently."""
    monkeypatch.setattr(pine_engine_mod, "POOL", 1)
    monkeypatch.setattr(pine_engine_mod, "STEP_SECONDS", 1.0)
    monkeypatch.setattr(pine_engine_mod, "START_SECONDS", 10.0)

    hang_on_live = '''"""@pyne"""
from pynecore.lib import close, plot, script, barstate

@script.indicator("HangLive", overlay=False)
def main():
    if barstate.isrealtime:
        while True:
            pass
    plot(close, "v")
'''
    healthy_src = '''"""@pyne"""
from pynecore.lib import close, plot, script

@script.indicator("Healthy", overlay=False)
def main():
    plot(close * 2, "v")
'''

    async def main():
        engine = PineEngine(tmp_path / "logs")
        rows = bars(40, 1)
        engine.set_series("s", SYMINFO, columns(rows[:30]), None)
        bad_def = project(tmp_path / "bad", {"main.py": hang_on_live})
        good_def = project(tmp_path / "good", {"main.py": healthy_src})
        bad_events, good_events = [], []
        bad_done = asyncio.Event()
        good_ready = asyncio.Event()

        def on_bad(msg):
            bad_events.append(msg)
            if msg["op"] == "error":
                bad_done.set()

        def on_good(msg):
            good_events.append(msg)
            if msg["op"] == "replace":
                good_ready.set()

        bad_inst = await engine.attach("s", bad_def, {}, on_bad)
        good_inst = await engine.attach("s", good_def, {}, on_good)
        await asyncio.wait_for(good_ready.wait(), 30)
        await settle(lambda: len(bad_events) >= 1)

        good_ready.clear()
        engine.bar("s", rows[30], True)
        await asyncio.wait_for(bad_done.wait(), 20)
        assert bad_inst.stuck is True
        assert bad_inst.share_key() not in engine.instances
        assert bad_inst in engine.abandoned
        await asyncio.wait_for(good_ready.wait(), 30)
        assert not any(ev["op"] == "error" for ev in good_events)
        assert good_inst.share_key() in engine.instances

        engine.set_series("s", SYMINFO, columns(rows[:31]), None)
        await settle(lambda: bad_inst.share_key() in engine.instances)
        await engine.close()

    asyncio.run(main())


def test_secondary_history_trim_republishes_and_never_breaks_history_read(tmp_path, monkeypatch):
    """Trimming a secondary feed past MAX_SECONDARY_BARS keeps file_count aligned and preserves TalyxFeed continuity."""
    monkeypatch.setattr(pine_engine_mod, "MAX_SECONDARY_BARS", 5)

    try:
        from modules.chart.backend.pine.feed import TalyxFeed, TalyxFeedConfig, feed_file

        async def main():
            engine = PineEngine(tmp_path / "logs")
            rows = bars(9, 1)
            need = ("OKX:ETHUSDT", "1")
            engine.set_secondary(need, columns(rows[:5]), None)
            data = engine.secondaries[need]
            await data["writing"]
            first_file = data["file"]
            assert first_file is not None
            assert data["file_count"] == 5 and data["count"] == 5
            assert [r[1] for r in pine_history.read(first_file, 5)] == [r["time"] for r in rows[:5]]

            engine.secondary_bar(need, rows[5], True)
            mid_msg = engine.secondary_message(need)
            assert mid_msg["count"] == 5
            mid_rows = list(pine_history.read(mid_msg["file"], mid_msg["count"]))
            assert len(mid_rows) == 5
            assert [b["time"] for b in mid_msg["tail"]] == [rows[5]["time"]]

            engine.secondary_bar(need, rows[6], True)
            await data["writing"]
            assert data["file"] != first_file
            assert data["file_count"] == 5 and data["count"] == 5
            final_msg = engine.secondary_message(need)
            assert final_msg["count"] == 5 and final_msg["tail"] == []
            read_back = pine_history.read(final_msg["file"], final_msg["count"])
            assert [r[1] for r in read_back] == [r["time"] for r in rows[2:7]]

            feeds_dir = tmp_path / "feeds"
            feeds_dir.mkdir(parents=True, exist_ok=True)
            jsonl = feed_file(feeds_dir, *need)
            jsonl.write_text(json.dumps(["h", str(first_file), 5]) + "\n", encoding="utf-8")
            provider = TalyxFeed(config=TalyxFeedConfig(directory=str(feeds_dir), history_through=0, replay=False))
            provider.symbol, provider.timeframe = need
            provider.read()
            provider.sent = 5
            write_text_atomic(jsonl, json.dumps(["h", str(final_msg["file"]), 5]) + "\n", encoding="utf-8")
            provider.read()
            assert [r[1] for r in provider.closed] == [r["time"] for r in rows[2:7]]
            assert [r[1] for r in provider.closed[provider.sent:]] == [rows[5]["time"], rows[6]["time"]]
            await engine.close()

        asyncio.run(main())
    finally:
        _purge_pyne_import_hook()


def test_instance_bar_index_offset_and_restart_clears_pending_meta():
    """Instance tracks cumulative barIndexOffset across MAX_BARS trims and clear_pending clears pending_meta."""
    inst = Instance("i1", "k", Definition("d", Path("x.py")), {})
    line = {"id": 1, "x1": MAX_BARS - 2, "y1": 10.0, "x2": MAX_BARS - 1, "y2": 12.0, "xloc": "bar_index"}
    rep = inst.apply({
        "op": "replace", "meta": [], "behindChart": True, "noScale": False,
        "time": list(range(MAX_BARS)), "values": {"a": [1.0] * MAX_BARS}, "colors": {},
        "drawings": {"lines": [line], "labels": [], "boxes": [], "polylines": [], "linefills": [], "tables": []},
    })
    assert rep["barIndexOffset"] == 0
    app = inst.apply({
        "op": "append", "time": [MAX_BARS, MAX_BARS + 1, MAX_BARS + 2],
        "values": {"a": [2.0, 3.0, 4.0]}, "colors": {},
        "drawingChanges": {"lines": {"set": [{**line, "id": 2, "x1": MAX_BARS + 1, "x2": MAX_BARS + 2}], "drop": []}},
    })
    assert app["barIndexOffset"] == 3
    snap = inst.replace()
    assert snap["barIndexOffset"] == 3
    assert [item["id"] for item in snap["drawings"]["lines"]] == [1, 2]

    inst.enqueue_step(STEP_SECONDS, "forming")
    inst.enqueue_step(STEP_SECONDS, "forming")
    assert inst.pending and inst.pending_meta
    inst.clear_pending()
    assert not inst.pending and not inst.pending_meta


@pytest.mark.slow
def test_watchdog_triggers_after_static_request_security_prefetch(tmp_path, monkeypatch):
    """prefetch() clears _active_owner after emitting 'need', so the watchdog catches hangs after prefetch."""
    monkeypatch.setattr(pine_engine_mod, "POOL", 1)
    monkeypatch.setattr(pine_engine_mod, "STEP_SECONDS", 1.0)
    monkeypatch.setattr(pine_engine_mod, "START_SECONDS", 2.0)

    hang_with_sec = '''"""@pyne"""
from pynecore.lib import close, plot, request, script

@script.indicator("HangSec", overlay=False)
def main():
    while True:
        pass
    other = request.security("OKX:ETHUSDT", "60", close)
    plot(other, "v")
'''

    async def main():
        engine = PineEngine(tmp_path / "logs")
        rows = bars(20, 60)
        needs_seen: list[tuple[str, str]] = []

        def supply(symbol: str, timeframe: str, _start):
            needs_seen.append((symbol, timeframe))
            engine.set_secondary((symbol, timeframe), columns(rows[:15]), None)
            return lambda: None

        engine.supply = supply
        engine.set_series("s", SYMINFO, columns(rows[:15]), None)
        defn = project(tmp_path / "hang_sec", {"main.py": hang_with_sec})
        errored = asyncio.Event()

        def on_msg(msg):
            if msg["op"] == "error":
                errored.set()

        inst = await engine.attach("s", defn, {}, on_msg)
        await asyncio.wait_for(errored.wait(), 15)
        assert needs_seen == [("OKX:ETHUSDT", "60")]
        assert inst.stuck is True
        await engine.close()

    asyncio.run(main())


def test_worker_flush_forming_restores_dirty_on_oserror(tmp_path, monkeypatch):
    """_flush_forming serializes per key and restores dirty flag on transient OSError."""
    try:
        from modules.chart.backend.pine import worker as pine_worker_mod

        key = "OKX:BTCUSDT@1"
        fpath = tmp_path / "forming.json"
        row = ["f", 2000, 2060, 10.0, 12.0, 9.0, 11.0, 5.0]
        with pine_worker_mod._forming_lock:
            pine_worker_mod._forming_feeds[key] = (fpath, row, True, 1)

        orig_write = pine_worker_mod.write_text_atomic
        fail_once = {"fail": True}

        def flaky_write(path, content, encoding="utf-8"):
            if fail_once["fail"]:
                fail_once["fail"] = False
                raise PermissionError("transient lock")
            return orig_write(path, content, encoding=encoding)

        monkeypatch.setattr(pine_worker_mod, "write_text_atomic", flaky_write)
        try:
            pine_worker_mod._flush_forming({key})
            with pine_worker_mod._forming_lock:
                assert pine_worker_mod._forming_feeds[key][2] is True
            assert not fpath.exists()
            pine_worker_mod._flush_forming({key})
            with pine_worker_mod._forming_lock:
                assert pine_worker_mod._forming_feeds[key][2] is False
            assert json.loads(fpath.read_text(encoding="utf-8")) == row
        finally:
            with pine_worker_mod._forming_lock:
                pine_worker_mod._forming_feeds.pop(key, None)
    finally:
        _purge_pyne_import_hook()
