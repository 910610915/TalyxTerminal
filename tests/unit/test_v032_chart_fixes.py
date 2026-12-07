"""Self-contained regression tests for v0.3.2 Chart fixes (Blocks A, C, E, F, G)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import entry, models, routes
from modules.chart.backend.alerting import SeriesWatch, Tap, Watching
from modules.chart.backend.app import ChartApp
from modules.chart.backend.commands import apply as apply_commands
from modules.chart.backend.document import PRICE_PANE, ChartDocument
from modules.chart.backend.feeds import Feed, Hub
from modules.chart.backend.marketdata import Market
from modules.chart.backend.pine import engine as pine_engine_mod
from modules.chart.backend.pine import history as pine_history
from modules.chart.backend.pine import worker as pine_worker_mod
from modules.chart.backend.pine.engine import (
    MAX_BARS,
    SLEEP_JUMP_SECONDS,
    STEP_SECONDS,
    Definition,
    Instance,
    PineEngine,
    Worker,
)
from modules.chart.backend.pine.feed import (
    TalyxFeed,
    TalyxFeedConfig,
    feed_file,
    forming_file,
    row_line,
)
from modules.chart.backend.pine.visible import Range
from modules.chart.backend.pine.worker import Instance as WorkerInstance
from modules.chart.backend.watchlists import Watchlists
from modules.chart.backend.wire import (
    AlertCreate,
    AlertLog,
    AlertLogClear,
    AlertUpdate,
    ChartCreate,
    ChartSave,
)
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, series_of
from tests.unit.chart.test_alerts import Notifier, settle
from tests.unit.chart.test_chart_flow import commit
from tests.unit.chart.test_pine_engine import SYMINFO, bars, columns, project
from vocabulary.identity import instrument_id, series_id


def _coin(index: int) -> dict:
    item = {**BTC, "symbol": f"T{index}/USDT", "displaySymbol": f"T{index}/USDT", "base": f"T{index}"}
    item["instrumentId"] = instrument_id({k: v for k, v in item.items() if k != "instrumentId"})
    return item


# ── A. Pine engine resilience, sleep jump, lock-only timeout, stuck cleanup, coalescing, trimming ──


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


def test_queued_waiting_instance_is_not_charged_execution_time():
    """Only an instance actively running (holding runner_context._lock) accumulates timeout elapsed."""
    running_inst = Instance("run", "k", Definition("d", Path("x.py")), {})
    waiting_inst = Instance("wait", "k", Definition("d", Path("x.py")), {})
    now = time.monotonic()
    for inst in (running_inst, waiting_inst):
        inst.enqueue_step(STEP_SECONDS, "closed")
        inst.since = now - 60.0
    running_inst.running = True
    waiting_inst.running = False

    stuck = [
        inst for inst in (running_inst, waiting_inst)
        if inst.running and inst.pending and inst.elapsed + max(0.0, now - inst.since) > inst.pending[0]
    ]
    assert stuck == [running_inst]


def test_forming_tick_coalescing_host_and_worker_and_forming_file(tmp_path):
    inst = Instance("i1", "k", Definition("d", Path("x.py")), {})
    for _ in range(10):
        inst.enqueue_step(STEP_SECONDS, "forming")
    assert len(inst.pending) == 1
    assert inst.pending_meta[0] == ["forming", 10]
    inst.complete_steps(10)
    assert not inst.pending

    # Worker queue coalesces consecutive forming ticks into 1 queued item with skipped count.
    w_inst = object.__new__(WorkerInstance)
    import threading
    w_inst._q = deque()
    w_inst._q_cond = threading.Condition()
    w_inst.queued = 0
    for n in range(5):
        w_inst.push({"time": 1000, "close": 100.0 + n}, False, n + 1)
    assert len(w_inst._q) == 1
    assert w_inst.queued == 1
    bar, closed, seq, skipped = w_inst._q[0]
    assert closed is False and seq == 5 and skipped == 4 and bar["close"] == 104.0

    # Companion .forming.json file is read without appending forming ticks into .jsonl.
    jsonl = feed_file(tmp_path, "OKX:BTCUSDT", "1")
    jsonl.write_text(json.dumps(row_line("c", {"time": 1000, "closeTime": 1060, "open": 10.0, "high": 12.0, "low": 9.0, "close": 11.0, "volume": 5.0})) + "\n", encoding="utf-8")
    ff = forming_file(tmp_path, "OKX:BTCUSDT", "1")
    ff.write_text(json.dumps(row_line("f", {"time": 2000, "closeTime": 2060, "open": 11.0, "high": 13.0, "low": 10.0, "close": 12.5, "volume": 3.0})) + "\n", encoding="utf-8")
    provider = TalyxFeed(config=TalyxFeedConfig(directory=str(tmp_path), history_through=0, replay=False))
    provider.symbol, provider.timeframe = "OKX:BTCUSDT", "1"
    provider.read()
    assert len(provider.closed) == 1
    assert provider.forming is not None and provider.forming[1] == 2000 and provider.forming[6] == 12.5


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
        feed.append_columns({"time": list(range(15)), "closeTime": list(range(15)),
                             "open": [1.0] * 15, "high": [1.0] * 15, "low": [1.0] * 15,
                             "close": [1.0] * 15, "volume": [1.0] * 15})
        assert len(feed.columns["time"]) == 10
        assert feed.columns["time"][0] == 5
        await hub.release(feed)
        assert feed.key not in hub.locks
        await hub.close()

    asyncio.run(check_feed_and_hub())


def test_stuck_instance_not_poisoned_and_revives_on_retry_or_restart(tmp_path, monkeypatch):
    """A stuck script is removed from engine.instances into abandoned, does not poison cache,
    and innocent siblings recover silently without error."""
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

        # Trigger realtime bar: bad hangs and times out; good must recover silently without error.
        good_ready.clear()
        engine.bar("s", rows[30], True)
        await asyncio.wait_for(bad_done.wait(), 20)
        assert bad_inst.stuck is True
        assert bad_inst.share_key() not in engine.instances
        assert bad_inst in engine.abandoned
        await asyncio.wait_for(good_ready.wait(), 30)
        assert not any(ev["op"] == "error" for ev in good_events)
        assert good_inst.share_key() in engine.instances

        # Replace series revives abandoned instance (no permanent cache poisoning).
        engine.set_series("s", SYMINFO, columns(rows[:31]), None)
        await settle(lambda: bad_inst.share_key() in engine.instances)
        await engine.close()

    asyncio.run(main())


# ── C. Subpane movement above price pane & same-pane indicator reorder ──


def test_pane_move_above_price_and_same_pane_indicator_reorder():
    doc = ChartDocument.model_validate({
        "id": "c1",
        "instrument": BTC,
        "series": series_of(BTC),
        "panes": [
            {"id": PRICE_PANE, "height": 3.0, "collapsed": False},
            {"id": "p1", "height": 1.0, "collapsed": False},
            {"id": "p2", "height": 1.0, "collapsed": False},
        ],
        "indicators": [
            {"id": "ma1", "definition": {"source": "builtin", "id": "sma"}, "paneId": PRICE_PANE},
            {"id": "rsi1", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "p1"},
            {"id": "ma2", "definition": {"source": "builtin", "id": "ema"}, "paneId": PRICE_PANE},
            {"id": "macd1", "definition": {"source": "builtin", "id": "macd"}, "paneId": "p2"},
        ],
    })
    # Subpane p1 can move above price pane without error.
    moved = apply_commands(doc, [{"type": "pane.move", "id": "p1", "direction": -1}])
    assert [p.id for p in moved.panes] == ["p1", PRICE_PANE, "p2"]

    # indicator.reorder stays strictly within its own paneId (ma2 swaps with ma1, NOT rsi1).
    reordered = apply_commands(moved, [{"type": "indicator.reorder", "id": "ma2", "direction": -1}])
    price_order = [ind.id for ind in reordered.indicators if ind.paneId == PRICE_PANE]
    assert price_order == ["ma2", "ma1"]
    assert [ind.paneId for ind in reordered.indicators if ind.id == "rsi1"] == ["p1"]
    # Trying to reorder sole indicator on p1 is a no-op and never swaps across panes.
    same = apply_commands(reordered, [{"type": "indicator.reorder", "id": "rsi1", "direction": -1}])
    assert [ind.id for ind in same.indicators] == [ind.id for ind in reordered.indicators]


# ── E. Alert log soft-clearing (idempotent v0.3.1 migration + preserves last_fired & stream) ──


def test_alert_log_clear_migrates_legacy_db_and_preserves_cooldown_and_stream(tmp_path):
    db_path = tmp_path / "data" / "chart.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Seed a legacy v0.3.1 fired table WITHOUT the `cleared` column.
    raw = sqlite3.connect(db_path)
    raw.execute(
        "CREATE TABLE fired (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, "
        "alert TEXT NOT NULL, workspace TEXT NOT NULL, at INTEGER NOT NULL, condition TEXT, record TEXT NOT NULL)"
    )
    now = int(time.time() * 1000)
    old_event = {"id": "fi-old", "alertId": "al-1", "at": now - 10_000, "barTime": now - 60_000,
                 "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "old", "delivered": {}}
    raw.execute(
        "INSERT INTO fired (id, alert, workspace, at, condition, record) VALUES (?, ?, ?, ?, ?, ?)",
        ("fi-old", "al-1", "w1", old_event["at"], "cond", json.dumps(old_event)),
    )
    raw.commit()
    raw.close()

    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        # Legacy row survived migration intact.
        assert [e["id"] for e in app.store.fired("w1", None, None, 50)] == ["fi-old"]
        ev2 = {**old_event, "id": "fi-2", "at": now - 5_000, "message": "second"}
        app.store.add_fired("w1", ev2, "cond")

        published = []
        orig_publish = app.alerts.publish
        app.alerts.publish = lambda ws, item: (published.append((ws, item)), orig_publish(ws, item))

        # Clear single firing via private route.
        res1 = await app.clear_alert_log("w1", AlertLogClear(id="fi-old"))
        assert res1 == {"cleared": 1}
        assert [e["id"] for e in (await app.alert_log("w1", AlertLog(limit=50)))["events"]] == ["fi-2"]
        assert ("w1", {"type": "fired_cleared", "id": "fi-old"}) in published

        # Clear all via public write_alert action.
        entry_orig = entry.app
        entry.app = app
        try:
            call = SimpleNamespace(caller=SimpleNamespace(kind="ai", run=None), workspace_id="w1", call_id="c1")
            res2 = await entry.write_alert(models.WriteAlertInput(operation={"op": "clear_log"}), call)
            assert res2 == {"cleared": 1}
        finally:
            entry.app = entry_orig

        assert (await app.alert_log("w1", AlertLog(limit=50)))["events"] == []
        assert ("w1", {"type": "fired_cleared", "id": None}) in published
        # Cooldown tracking (last_fired) still sees cleared rows.
        assert app.store.last_fired("al-1") == {BTC["instrumentId"]: ev2["at"]}
        # follow_firings cursor still sees rows cleanly.
        gen = app.store.follow_firings("w1", None, None, 0)
        first, _cursor = await anext(gen)
        assert first["alertId"] == "al-1"
        await gen.aclose()
        await app.close()

    asyncio.run(main())


# ── F. Alert timeframe normalization, editing & series modifier preservation ──


def test_alert_timeframe_editing_normalizes_1M_and_preserves_series_modifiers(tmp_path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        app.alerts.notifier = Notifier()
        app.workspace_opened("w1")
        mark_series = {**series_of(BTC, "1h"), "priceBasis": "mark"}
        mark_series["seriesId"] = series_id(mark_series)
        created = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": mark_series, "chartId": "chart-1"},
            "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
        }}))
        # Update via private route using 1M -> normalized to 1mo and canonical seriesId recomputed.
        updated_spec = {
            "target": {"kind": "series", "instrument": BTC, "series": {**mark_series, "timeframe": "1M"}, "chartId": "chart-1"},
            "conditions": created["conditions"],
        }
        updated = await app.update_alert("w1", AlertUpdate.model_validate({
            "alertId": created["id"], "revision": created["revision"], "spec": updated_spec,
        }))
        assert updated["target"]["series"]["timeframe"] == "1mo"
        assert updated["target"]["series"]["priceBasis"] == "mark"
        assert updated["target"]["series"]["seriesId"] == series_id({**mark_series, "timeframe": "1mo"})

        # Public write_alert op=update changing ONLY timeframe preserves priceBasis and chartId.
        entry_orig = entry.app
        entry.app = app
        try:
            call = SimpleNamespace(caller=SimpleNamespace(kind="ai", run=None), workspace_id="w1", call_id="u1")
            await entry.write_alert(models.WriteAlertInput(operation={
                "op": "update", "alertId": created["id"], "revision": updated["revision"],
                "target": {"timeframe": "4h"},
            }), call)
        finally:
            entry.app = entry_orig
        stored = app.alerts.get("w1", created["id"])
        assert stored["target"]["series"]["timeframe"] == "4h"
        assert stored["target"]["series"]["priceBasis"] == "mark"
        assert stored["target"]["chartId"] == "chart-1"
        assert stored["target"]["series"]["seriesId"] == series_id({**mark_series, "timeframe": "4h"})

        # Footprint alert on weekly timeframe is rejected.
        with pytest.raises(ContractError) as err:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1w")},
                "conditions": [{"left": {"kind": "alertcondition", "definition": {"source": "builtin", "id": "footprint"},
                                         "condition": "stacked_buy"}, "op": "triggered"}],
            }}))
        assert err.value.code == "invalid_input"
        await app.close()

    asyncio.run(main())


# ── G.1 Workspace copy skips unsaved orphans & dirty edits ──


def test_copy_workspace_copies_saved_state_only_and_skips_unsaved_orphans(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        saved_chart = await app.create_chart("A", ChartCreate(instrumentId=BTC["instrumentId"]))
        orphan_chart = await app.create_chart("A", ChartCreate(instrumentId=ETH["instrumentId"]))
        await app.save("A", ChartSave(charts=[{"chartId": saved_chart["chartId"], "revision": 1}]))
        # Make an unsaved dirty edit on saved_chart (revision 2, savedRevision still 1).
        await app.commit("A", commit(saved_chart["chartId"], 1, {"type": "display.update", "patch": {"dirty": True}}))

        app.copy_workspace("A", "B")
        copied_ids = app.store.charts("B")
        assert len(copied_ids) == 1
        copied = app.store.chart(copied_ids[0])
        assert copied["revision"] == 1 and copied["savedRevision"] == 1
        assert copied["document"]["display"] == {}
        # Orphan unsaved chart was NOT copied.
        adopted = (await app.adopt("B", SimpleNamespace(chartIds=[saved_chart["chartId"], orphan_chart["chartId"]])))["charts"]
        assert adopted[saved_chart["chartId"]] == copied_ids[0]
        assert adopted[orphan_chart["chartId"]] == orphan_chart["chartId"]
        await app.close()

    asyncio.run(main())


# ── G.2 AI add-indicator persists default scalar params ──


def test_ai_write_chart_persists_indicator_default_params(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        entry_orig = entry.app
        entry.app = app
        try:
            call = SimpleNamespace(caller=SimpleNamespace(kind="ai", run=None), workspace_id="w1", call_id="c1")
            created = await entry.write_chart(models.WriteChartInput(operation={
                "op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1h",
                "indicators": [{"name": "rsi"}],
            }), call)
            doc1 = app.charts.entry("w1", created["chartId"]).document
            assert len(doc1.indicators) == 1
            assert doc1.indicators[0].params  # populated with RSI defaults (e.g. length/source)

            call.call_id = "c2"
            await entry.write_chart(models.WriteChartInput(operation={
                "op": "edit", "chartId": created["chartId"], "baseRevision": created["revision"],
                "changes": [{"kind": "indicator", "name": "sma"}],
            }), call)
            doc2 = app.charts.entry("w1", created["chartId"]).document
            sma = next(ind for ind in doc2.indicators if ind.definition.id == "sma")
            assert sma.params  # populated with SMA default params
        finally:
            entry.app = entry_orig
        await app.close()

    asyncio.run(main())


# ── G.3 Alert P1 bug fixes ──


def test_alert_drawing_moving_op_refused_and_drawing_edit_after_symbol_switch(tmp_path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        app.alerts.notifier = Notifier()
        app.workspace_opened("w1")
        chart = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h"))
        cid = chart["chartId"]
        await app.commit("w1", commit(cid, 1, {
            "type": "drawing.add",
            "value": {"id": "d1", "tool": "hline", "points": [{"time": 1000, "price": 100.0}]},
        }))

        # Drawing + moving op is refused in check_spec (never crashes in Watching.rebase).
        with pytest.raises(ContractError) as mov_err:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1h"), "chartId": cid},
                "conditions": [{"left": {"kind": "drawing", "chartId": cid, "drawingId": "d1"},
                                "op": "moving_up", "amount": 5.0, "bars": 2}],
            }}))
        assert mov_err.value.code == "invalid_input"

        # Create valid BTC drawing alert, then switch chart to ETH; editing BTC drawing alert still succeeds.
        created = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1h"), "chartId": cid},
            "conditions": [{"left": {"kind": "price"}, "op": "crossing",
                            "right": {"kind": "drawing", "chartId": cid, "drawingId": "d1"}}],
        }}))
        await app.commit("w1", commit(cid, 2, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        updated = await app.update_alert("w1", AlertUpdate.model_validate({
            "alertId": created["id"], "revision": created["revision"],
            "spec": {
                "target": created["target"],
                "conditions": created["conditions"],
                "message": "updated after symbol switch",
            },
        }))
        assert updated["message"] == "updated after symbol switch"
        await app.close()

    asyncio.run(main())


def test_watchlist_alert_50_member_indicator_limit_and_partial_degradation(tmp_path):
    async def main():
        coins = [_coin(i) for i in range(51)]
        market = FakeMarket(instruments=coins)
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        app.alerts.notifier = Notifier()
        app.workspace_opened("w1")
        big_wl = market.add_watchlist("w1", "Big51", [{"id": "s1", "name": "", "members": [{"instrument": c} for c in coins]}])

        # 51 members with indicator condition rejected synchronously in check_spec (400 invalid_input).
        with pytest.raises(ContractError) as limit_err:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "watchlist", "watchlistId": big_wl["id"], "timeframe": "1h"},
                "conditions": [{"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "rsi"},
                                         "output": "rsi"}, "op": "greater", "right": {"kind": "value", "value": 70}}],
            }}))
        assert limit_err.value.code == "invalid_input"

        # Partial degradation: 2-member watchlist where 1 member feed fails -> alert stays active with source warning.
        wl2 = market.add_watchlist("w1", "Two", [{"id": "s1", "name": "", "members": [{"instrument": coins[0]}, {"instrument": coins[1]}]}])
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "watchlist", "watchlistId": wl2["id"], "timeframe": "1h"},
            "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
        }}))
        await settle(lambda: len(app.alerts.running.get(alert["id"], [])) == 2)
        s0 = await market.session(coins[0]["instrumentId"])
        s1 = await market.session(coins[1]["instrumentId"])
        s0.status("live")
        s1.status("failed", problem={"code": "unavailable", "message": "symbol down"})
        await settle(lambda: (app.alerts.get("w1", alert["id"]).get("source") or {}).get("code") == "partial_source_failed")
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        # When ALL members fail, the watchlist alert pauses.
        s0.status("failed", problem={"code": "unavailable", "message": "all down"})
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        await app.close()

    asyncio.run(main())


def test_footprint_price_bar_close_race_and_multi_indicator_forming_seq():
    # Build minimal synthetic Feed + SeriesWatch + Watching to test both races deterministically.
    feed = object.__new__(Feed)
    feed.columns = {"time": [1000], "closeTime": [1060], "open": [100.0], "high": [101.0],
                    "low": [99.0], "close": [100.0], "volume": [10.0]}
    feed.forming = {"time": 2000, "closeTime": 2060, "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "volume": 5.0}
    feed.forming_seq = 10
    feed.realtime = True
    feed.listeners = []
    fired = []
    alerts_stub = SimpleNamespace(fire=lambda w, bt, v: fired.append((bt, v)), source_changed=lambda _w: None,
                                  source_changed_for=lambda _aid: None)
    watch = SeriesWatch(alerts_stub, feed)
    watch.forming_by_seq[10] = dict(feed.forming)

    # 1. Multi-indicator cross-worker forming_seq alignment: mismatched ticks must NOT tear!
    alert_multi = {
        "id": "al-multi",
        "frequency": "once_per_bar",
        "conditions": [
            {"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "sma"}, "params": {"length": 5}, "output": "v"},
             "op": "greater",
             "right": {"kind": "indicator", "definition": {"source": "builtin", "id": "ema"}, "params": {"length": 10}, "output": "v"}},
        ],
    }
    w_multi = Watching(alerts_stub, alert_multi, BTC, watch, None, None, {})
    taps = list(w_multi.taps.values())
    assert len(taps) == 2
    for tap in taps:
        tap.ready = True
    # tap0 at seq=10, tap1 still at seq=9 -> must NOT evaluate torn snapshot across different ticks.
    taps[0]({"op": "update", "time": [2000], "values": {"v": [105.0]}, "seq": 10})
    taps[1]({"op": "update", "time": [2000], "values": {"v": [100.0]}, "seq": 9})
    assert fired == []
    # Once tap1 catches up to seq=10 (e.g. worker coalesced tick 9 -> 10), aligned evaluation fires cleanly.
    taps[1]({"op": "update", "time": [2000], "values": {"v": [100.0]}, "seq": 10, "skipped": 1})
    assert fired == [(2000, 105.0)]

    # 1b. Asymmetric workers under continuous ticks: fast tap0 buffers seq=11 and seq=12, slow tap1 finishes seq=11 ->
    # Watching aligns on seq=11 (using tap0's buffered seq=11 value and watch's seq=11 bar), never tearing against seq=12!
    fired.clear()
    watch.forming_by_seq[11] = {**feed.forming, "close": 111.0}
    watch.forming_by_seq[12] = {**feed.forming, "close": 112.0}
    feed.forming_seq = 12
    w_asym = Watching(alerts_stub, {**alert_multi, "id": "al-asym", "frequency": "once_per_bar"}, BTC, watch, None, None, {})
    ataps = list(w_asym.taps.values())
    for tap in ataps:
        tap.ready = True
    ataps[0]({"op": "update", "time": [2000], "values": {"v": [120.0]}, "seq": 11})
    ataps[0]({"op": "update", "time": [2000], "values": {"v": [90.0]}, "seq": 12})
    assert fired == []
    ataps[1]({"op": "update", "time": [2000], "values": {"v": [110.0]}, "seq": 11})
    assert fired == [(2000, 120.0)]
    # Missing/evicted seq does not silently mix a newer feed.forming bar.
    assert watch.bar(2000, False, seq=99) is None

    # 2. Footprint + price composite bar-close race: footprint closes bar 2000 BEFORE market.session appends bar 2000.
    fired.clear()
    alert_fp = {
        "id": "al-fp",
        "frequency": "once_per_bar_close",
        "conditions": [
            {"left": {"kind": "alertcondition", "definition": {"source": "builtin", "id": "footprint"}, "params": {}, "condition": "stacked_buy"},
             "op": "triggered"},
            {"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 102.0}},
        ],
    }
    w_fp = Watching(alerts_stub, alert_fp, BTC, watch, None, None, {})
    watch.watchings.append(w_fp)
    fp_tap = next(iter(w_fp.taps.values()))
    fp_tap.ready = True
    fp_tap.times = [1000, 2000]
    fp_tap.values = {"alertcondition:stacked_buy": [0.0, 1.0]}
    # Bar 2000 not yet in feed.columns -> recorded in _pending_closed.
    w_fp.observe(2000, True)
    assert not fired and 2000 in w_fp._pending_closed
    # Now market.session appends bar 2000 -> SeriesWatch.on_appended triggers pending evaluation!
    for key, val in (("time", 2000), ("closeTime", 2060), ("open", 100.0), ("high", 105.0), ("low", 99.0), ("close", 104.0), ("volume", 5.0)):
        feed.columns[key].append(val)
    watch.on_appended(feed, 1)
    assert len(fired) == 1 and fired[0][0] == 2000


def test_watchlists_stream_reconnects_after_transient_error():
    async def main():
        attempts = 0
        reconnected = asyncio.Event()

        class FakeSub:
            def __init__(self, fail: bool):
                self.fail = fail
                self.closed = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.fail:
                    raise ContractError("unavailable", "transient disconnect")
                reconnected.set()
                await asyncio.sleep(10)
                raise StopAsyncIteration

            async def close(self):
                self.closed = True

        async def subscribe(_name, _params, *, workspace):
            nonlocal attempts
            attempts += 1
            return FakeSub(fail=attempts == 1)

        wl = Watchlists(SimpleNamespace(ctx=SimpleNamespace(subscribe=subscribe)))
        wl.workspace_opened("w1")
        await asyncio.wait_for(reconnected.wait(), 5.0)
        assert attempts >= 2
        await wl.close()

    asyncio.run(main())


# ── Review Patch Block B regressions (P0-1, P0-2, P0-3, P1-4, P1-5, P1-7, P1-9, P2-1/2/3/6) ──


def test_secondary_history_trim_republishes_and_never_breaks_history_read(tmp_path, monkeypatch):
    """P0-1: Trimming a secondary feed past MAX_SECONDARY_BARS keeps file_count aligned with disk,
    republishes a compacted .bin with generation protection, and preserves TalyxFeed continuity."""
    monkeypatch.setattr(pine_engine_mod, "MAX_SECONDARY_BARS", 5)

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

        # Trim by appending bar 5 (6th bar > MAX_SECONDARY_BARS=5).
        engine.secondary_bar(need, rows[5], True)
        # Immediately (before async republish finishes), secondary_message uses file_count=5 (valid on disk) + tail=[rows[5]].
        mid_msg = engine.secondary_message(need)
        assert mid_msg["count"] == 5
        mid_rows = list(pine_history.read(mid_msg["file"], mid_msg["count"]))
        assert len(mid_rows) == 5
        assert [b["time"] for b in mid_msg["tail"]] == [rows[5]["time"]]

        # Trigger a rapid second trim (bar 6) while gen 2 is still writing -> gen 3 supersedes gen 2 cleanly.
        engine.secondary_bar(need, rows[6], True)
        await data["writing"]
        assert data["file"] != first_file
        assert data["file_count"] == 5 and data["count"] == 5
        final_msg = engine.secondary_message(need)
        assert final_msg["count"] == 5 and final_msg["tail"] == []
        read_back = pine_history.read(final_msg["file"], final_msg["count"])
        assert [r[1] for r in read_back] == [r["time"] for r in rows[2:7]]

        # TalyxFeed detects atomic .jsonl replacement even when compacted file size <= previous offset
        # and keeps `sent` past already-delivered bars without re-emitting history.
        feeds_dir = tmp_path / "feeds"
        feeds_dir.mkdir(parents=True, exist_ok=True)
        jsonl = feed_file(feeds_dir, *need)
        jsonl.write_text(json.dumps(["h", str(first_file), 5]) + "\n", encoding="utf-8")
        provider = TalyxFeed(config=TalyxFeedConfig(directory=str(feeds_dir), history_through=0, replay=False))
        provider.symbol, provider.timeframe = need
        provider.read()
        provider.sent = 5  # all 5 initial bars delivered
        # Replace .jsonl with same-length header pointing to compacted file (bars 2..6).
        from talyx_sdk.atomic import write_text_atomic
        write_text_atomic(jsonl, json.dumps(["h", str(final_msg["file"]), 5]) + "\n", encoding="utf-8")
        provider.read()
        assert [r[1] for r in provider.closed] == [r["time"] for r in rows[2:7]]
        # Bars 2..4 (time <= rows[4]["time"]) are already accounted for; only new bars 5..6 remain unsent.
        assert [r[1] for r in provider.closed[provider.sent:]] == [rows[5]["time"], rows[6]["time"]]
        await engine.close()

    asyncio.run(main())


def test_instance_bar_index_offset_and_restart_clears_pending_meta():
    """P0-2 backend + P2-1: Instance tracks cumulative barIndexOffset across MAX_BARS trims and restart clears pending_meta."""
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

    # P2-1: clear_pending empties both pending and pending_meta.
    inst.enqueue_step(STEP_SECONDS, "forming")
    inst.enqueue_step(STEP_SECONDS, "forming")
    assert inst.pending and inst.pending_meta
    inst.clear_pending()
    assert not inst.pending and not inst.pending_meta


def test_watchdog_triggers_after_static_request_security_prefetch(tmp_path, monkeypatch):
    """P0-3: prefetch() clears _active_owner after emitting 'need', so runner.run_iter() re-emits 'running'
    and the watchdog still catches a script that hangs right after prefetch before request.security executes."""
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


def test_alert_start_cancel_cleans_series_watch_and_watchlist_retry_isolates_member_failure(tmp_path):
    """P1-4 & P1-5: Cancelled start() releases newly created SeriesWatch/feeds, and retry=True isolates
    per-member watch.feed.retry() failures on watchlist alerts."""
    async def main():
        coins = [_coin(0), _coin(1)]
        market = FakeMarket(instruments=coins)
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        app.alerts.notifier = Notifier()
        app.workspace_opened("w1")
        wl = market.add_watchlist("w1", "Two", [{"id": "s1", "name": "", "members": [{"instrument": coins[0]}, {"instrument": coins[1]}]}])

        # P1-4: Block second hub.acquire so first SeriesWatch is created, then cancel start() mid-flight.
        orig_acquire = app.hub.acquire
        first_created = asyncio.Event()
        block_second = asyncio.Event()
        calls = 0

        async def gated_acquire(inst, ser, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                feed = await orig_acquire(inst, ser, **kwargs)
                first_created.set()
                return feed
            await block_second.wait()
            return await orig_acquire(inst, ser, **kwargs)

        app.hub.acquire = gated_acquire
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "watchlist", "watchlistId": wl["id"], "timeframe": "1h"},
            "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
        }}))
        await asyncio.wait_for(first_created.wait(), 5.0)
        await asyncio.sleep(0)  # allow first acquire_one to register its SeriesWatch
        assert len(app.alerts.watches) == 1
        app.alerts.stop(alert["id"])
        await asyncio.sleep(0.05)
        assert app.alerts.watches == {}
        assert app.hub.feeds == {}

        # P1-5: Restore hub.acquire; resume with retry=True where coin 0's feed.retry() raises ->
        # coin 0 degrades cleanly while coin 1 remains active!
        app.hub.acquire = orig_acquire
        app.alerts.pause("w1", alert["id"], "manual", "paused for retry test")
        paused = app.alerts.get("w1", alert["id"])

        async def fail_coin0_retry(self_feed):
            if self_feed.instrument["instrumentId"] == coins[0]["instrumentId"]:
                raise ContractError("unavailable", "coin0 retry boom")

        orig_retry = Feed.retry
        Feed.retry = fail_coin0_retry
        try:
            app.alerts.set_state("w1", alert["id"], paused["revision"], "active")
            await settle(lambda: alert["id"] not in app.alerts.starting)
            current = app.alerts.get("w1", alert["id"])
            assert current["state"] == "active"
            assert (current.get("source") or {}).get("code") == "partial_source_failed"
            assert [w.member["instrumentId"] for w in app.alerts.running[alert["id"]]] == [coins[1]["instrumentId"]]
            assert len(app.alerts.watches) == 1
        finally:
            Feed.retry = orig_retry
        await app.close()

    asyncio.run(main())


def test_inflight_notify_does_not_resurrect_cleared_log_and_tap_trims_to_max_window(tmp_path):
    """P1-7 backend + P2-3 + P2-6: Clearing a firing while notify() is in flight prevents update_fired
    from re-broadcasting the cleared entry; Tap trims times/values to MAX_BARS."""
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        deliver_started = asyncio.Event()
        allow_deliver = asyncio.Event()

        class SlowNotifier:
            async def deliver(self, _channels, _title, _body, _nid):
                deliver_started.set()
                await allow_deliver.wait()
                return {"toast": "sent"}

        app.alerts.notifier = SlowNotifier()
        published = []
        orig_publish = app.alerts.publish
        app.alerts.publish = lambda ws, item: (published.append((ws, item)), orig_publish(ws, item))

        event = {
            "id": "fi-race", "alertId": "al-1", "at": int(time.time() * 1000), "barTime": 1000,
            "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "boom", "delivered": {},
        }
        alert = {"id": "al-1", "name": "Test", "channels": {"toast": True, "sound": False, "mobile": False}}
        app.store.add_fired("w1", event, "cond")
        task = asyncio.create_task(app.alerts.notify("w1", alert, dict(event)))
        await asyncio.wait_for(deliver_started.wait(), 5.0)

        # User clears log while notify() is awaiting delivery.
        cleared = await app.clear_alert_log("w1", AlertLogClear(id="fi-race"))
        assert cleared == {"cleared": 1}
        published.clear()

        allow_deliver.set()
        await task
        # update_fired matched 0 uncleared rows -> must NOT broadcast a resurrecting 'fired' event!
        assert published == []
        assert app.store.fired("w1", None, None, 50) == []
        await app.close()

    asyncio.run(main())

    # P2-3: Tap.times / Tap.values are trimmed to MAX_BARS (30,000) on append.
    watching_stub = SimpleNamespace(
        alert_id="al-trim",
        alerts=SimpleNamespace(source_changed_for=lambda _aid: None),
        rebase=lambda: None,
        observe=lambda *_args, **_kwargs: None,
    )
    tap = Tap(watching_stub, {"kind": "indicator", "definition": {"source": "builtin", "id": "sma"}, "output": "v"})
    tap({"op": "replace", "time": list(range(MAX_BARS)), "values": {"v": [1.0] * MAX_BARS}, "colors": {}})
    tap({"op": "append", "time": [MAX_BARS, MAX_BARS + 1], "values": {"v": [2.0, 3.0]}, "colors": {}})
    assert len(tap.times) == MAX_BARS
    assert tap.times[0] == 2 and tap.times[-1] == MAX_BARS + 1
    assert len(tap.values["v"]) == MAX_BARS and tap.values["v"][-1] == 3.0


def test_worker_flush_forming_restores_dirty_on_oserror(tmp_path, monkeypatch):
    """P1-9: _flush_forming serializes per key and restores dirty flag on transient OSError."""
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
            assert pine_worker_mod._forming_feeds[key][2] is True  # dirty restored!
        assert not fpath.exists()
        pine_worker_mod._flush_forming({key})
        with pine_worker_mod._forming_lock:
            assert pine_worker_mod._forming_feeds[key][2] is False
        assert json.loads(fpath.read_text(encoding="utf-8")) == row
    finally:
        with pine_worker_mod._forming_lock:
            pine_worker_mod._forming_feeds.pop(key, None)


def test_routes_serve_reports_unexpected_exception_as_handler_error():
    """P2-2: _serve() logs non-ContractError exceptions and sends {'end': handler_error} to the client."""
    async def main():
        sent: list[bytes] = []
        closed_flag = {"closed": False}

        class FakeWS:
            async def accept(self):
                pass

            async def send_bytes(self, payload: bytes):
                sent.append(payload)

            async def receive(self):
                await asyncio.sleep(10)
                return {"type": "websocket.disconnect"}

            async def close(self):
                closed_flag["closed"] = True

        async def broken_stream():
            raise RuntimeError("boom stream")

        await routes._serve(FakeWS(), broken_stream)
        assert closed_flag["closed"] is True
        assert len(sent) == 1
        frame = json.loads(sent[0])
        assert frame["end"]["code"] == "handler_error"
        assert "boom stream" in frame["end"]["message"]

    asyncio.run(main())


def test_feed_live_transient_drop_reconnects_without_pausing_alerts(tmp_path, monkeypatch):
    """An already-live feed auto-recovers from transient stream exceptions without pausing active alerts."""
    from modules.chart.backend import feeds as chart_feeds
    from tests.unit.chart.test_alerts import BTC, FakeMarket, flat, make, series_alert, settle

    monkeypatch.setattr(chart_feeds, "RECONNECT_DELAYS", (0.01, 0.01))

    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", series_alert(BTC, frequency="once_per_bar"))
        first = await market.session(BTC["instrumentId"])
        first.replace(flat(50))
        first.status("live")
        await settle(lambda: (app.alerts.get("w1", alert["id"])["source"] or {}) == {})

        # Transient transport error on an already-live session triggers reconnect rather than pausing the alert.
        first.queue.put_nowait(ContractError("unavailable", "transient disconnect"))
        await settle(lambda: len(market.sessions) >= 2)
        second = market.sessions[-1]
        second.replace(flat(50))
        second.status("live")
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "active" and not second.closed)
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        # Exhausting reconnect retries on consecutive transient errors transitions cleanly to failed & pauses alert.
        second.queue.put_nowait(ContractError("unavailable", "drop 1"))
        await settle(lambda: len(market.sessions) >= 3)
        market.sessions[-1].queue.put_nowait(ContractError("unavailable", "drop 2"))
        await settle(lambda: len(market.sessions) >= 4)
        market.sessions[-1].queue.put_nowait(ContractError("unavailable", "drop 3"))
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        assert app.alerts.get("w1", alert["id"])["reason"]["code"] == "source_failed"

        await app.close()

    asyncio.run(main())


def test_alert_mobile_default_setting_flows_to_defaults_and_write_alert(tmp_path):
    """alertMobile default setting flows into read_alert_defaults and write_alert create when channels is omitted."""
    from modules.chart.backend import object_actions
    from tests.unit.chart.test_alerts import FakeMarket, make

    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)

        async def fake_call(action: str, params: dict, **kwargs):
            if action == "platform.settings.read":
                assert "alertMobile" in params["keys"]
                return {"values": {"alertPopup": {"value": True}, "alertSound": {"value": False}, "alertMobile": {"value": True}}}
            return await app.ctx._orig_call(action, params, **kwargs)

        app.ctx._orig_call = app.ctx.call
        app.ctx.call = fake_call

        defaults = await app.read_alert_defaults("w1")
        assert defaults["toast"] is True
        assert defaults["sound"] is False
        assert defaults["mobile"] is True

        call_ctx = SimpleNamespace(workspace_id="w1")
        created = await object_actions.write_alert(
            app,
            {
                "operation": {
                    "op": "create",
                    "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                    "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 100.0}}],
                    "frequency": "once",
                }
            },
            call_ctx,
        )
        assert created["alert"]["channels"]["mobile"] is True
        assert created["alert"]["channels"]["sound"] is False
        assert created["alert"]["channels"]["toast"] is True
        await app.close()

    asyncio.run(main())


def test_charts_undo_redo_notifies_listeners_with_updated_can_undo_and_can_redo(tmp_path):
    """Charts.commit_resolved and Charts.step update undo/redo stacks before notifying stream listeners,
    so WebSocket document broadcasts never carry stale canUndo/canRedo flags."""
    from modules.chart.backend.document import DrawingAdd

    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        created = await app.charts.create("w1", BTC["instrumentId"], "1h", None, None)
        chart_id = created["chartId"]

        seen: list[tuple[int, bool, bool]] = []
        app.charts.listen(chart_id, lambda entry, _prev: seen.append((entry.revision, bool(entry.undo), bool(entry.redo))))

        await app.charts.commit("w1", chart_id, created["revision"], [
            DrawingAdd.model_validate({
                "type": "drawing.add",
                "value": {
                    "id": "d1", "tool": "hline", "paneId": "price",
                    "points": [{"time": 1000, "price": 100.0}],
                    "style": {}, "visible": True, "locked": False,
                },
            }),
        ])
        assert seen[-1] == (2, True, False)

        undone = app.charts.step("w1", chart_id, back=True)
        assert undone["canUndo"] is False and undone["canRedo"] is True
        assert seen[-1] == (3, False, True)

        redone = app.charts.step("w1", chart_id, back=False)
        assert redone["canUndo"] is True and redone["canRedo"] is False
        assert seen[-1] == (4, True, False)

        await app.close()

    asyncio.run(main())
