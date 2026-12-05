"""Targeted regression tests for Block 5 Chart fixes, 3 completed features, and data_format 1 -> 2 migration."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic

from modules.chart.backend import (
    actions,
    bars,
    changes,
    entry,
    flows,
    object_actions,
    research,
    wire,
)
from modules.chart.backend.document import COMMANDS, ChartDocument
from modules.chart.backend.feeds import Feed, ProjectedFeed, syminfo_of
from modules.chart.backend.models import ResearchLayer
from modules.chart.backend.pine import visible
from modules.chart.backend.pine.engine import Instance, PineEngine
from modules.chart.backend.pine.feed import TalyxFeed, TalyxFeedConfig, feed_file
from modules.chart.backend.pine.indicators import Indicators, constants_of
from modules.chart.backend.pine.process import PineProcess
from modules.chart.backend.store import Store
from tests.unit.chart.fake_market import BTC
from tests.unit.chart.test_pine_engine import SYMINFO, Collector, columns, project, run
from tests.unit.chart.test_pine_lookahead import HISTORY, HOUR, OWN, SCRIPT, daily, hours
from tests.unit.chart.test_public_actions import AI, opened


def _sample_layer(layer_id: str = "run:mig") -> dict:
    return {
        "id": layer_id,
        "label": "Backtest #1",
        "instrumentId": BTC["instrumentId"],
        "timeframe": "1d",
        "adjustment": "raw",
        "window": {"from": "2025-06-02T00:00:00Z", "to": "2025-06-03T21:00:00Z"},
        "panes": [{"key": "equity", "title": "Equity", "position": "above"}],
        "series": [{
            "key": "nav",
            "name": "NAV",
            "pane": "equity",
            "role": "main",
            "style": "line",
            "points": [
                {"time": "2025-06-02T20:00:00Z", "value": 100.0},
                {"time": "2025-06-03T20:00:00Z", "value": 105.5},
            ],
        }],
        "markers": [
            {"time": "2025-06-02T13:30:00Z", "side": "buy", "price": 104.25, "quantity": 3.0},
        ],
    }


def test_data_format_v1_to_v2_externalizes_inline_research_layers(tmp_path):
    """v1 chart.db with inline research layers migrates cleanly to v2 sidecar references without losing data."""
    assert entry.module.format_version == 2
    assert 2 in entry.module.format_steps

    data_dir = tmp_path / "chart"
    data_dir.mkdir(parents=True)
    store = Store(data_dir / "chart.db")

    v1_layer = {**_sample_layer(), "visible": True, "version": "v1-ver", "symbol": "BTC/USDT"}
    v1_doc = {
        "id": "chart-v1",
        "instrument": BTC,
        "series": {
            "seriesId": "s:btc:1d",
            "instrumentId": BTC["instrumentId"],
            "timeframe": "1d",
            "priceBasis": "last",
            "adjustment": "raw",
            "sessionScope": "continuous",
        },
        "chartType": "candles",
        "projection": {"source": "close", "boxSize": None, "reversalBoxes": 3, "lineCount": 3, "rangeTicks": None},
        "panes": [{"id": "price", "height": 3.0, "collapsed": False}],
        "indicators": [],
        "drawings": {},
        "comparisons": [],
        "display": {},
        "layers": [v1_layer],
    }
    raw_v1 = json.dumps(v1_doc, separators=(",", ":"))
    store.db.execute(
        "INSERT INTO charts (id, workspace, revision, document, saved_revision, saved_document) VALUES (?, ?, ?, ?, ?, ?)",
        ("chart-v1", "w1", 2, raw_v1, 2, raw_v1),
    )
    store.db.execute(
        "INSERT INTO changes (call_id, run_id, workspace, kind, object_id, original, changed) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("call-1", "run-1", "w1", "chart", "chart-v1", None, raw_v1),
    )
    store.close()

    # Run v1 -> v2 migration twice to confirm idempotency.
    research.migrate_v1_to_v2(data_dir)
    research.migrate_v1_to_v2(data_dir)

    # Verify SQLite rows no longer contain inline series/markers.
    db = sqlite3.connect(data_dir / "chart.db")
    doc_row = json.loads(db.execute("SELECT document FROM charts WHERE id='chart-v1'").fetchone()[0])
    saved_row = json.loads(db.execute("SELECT saved_document FROM charts WHERE id='chart-v1'").fetchone()[0])
    chg_row = json.loads(db.execute("SELECT changed FROM changes WHERE call_id='call-1'").fetchone()[0])
    db.close()

    for container in (doc_row, saved_row, chg_row):
        layer_ref = container["layers"][0]
        assert "series" not in layer_ref and "markers" not in layer_ref
        assert len(layer_ref["digest"]) == 64
        assert (data_dir / "research_layers" / f"{layer_ref['digest']}.json").is_file()

    # Load through ChartApp and verify full ResearchLayer shape is intact and subsequent saves remain lightweight.
    async def check_loaded():
        _, app = opened(tmp_path)
        app.store.close()
        app.store = Store(data_dir / "chart.db")
        app.layer_store = research.LayerStore(data_dir / "research_layers")
        app.charts.store = app.store
        app.charts.layer_store = app.layer_store

        loaded_doc = app.charts.entry("w1", "chart-v1").document
        assert len(loaded_doc.layers) == 1
        assert loaded_doc.layers[0].id == "run:mig"
        stored = await app.stored_layer("w1", wire.LayerRead(chartId="chart-v1", id="run:mig"))
        assert stored == _sample_layer()
        read_res = await actions.read_chart(app, {"view": "layer", "chartId": "chart-v1", "layerId": "run:mig"}, AI)
        assert read_res == {"layer": _sample_layer()}

        # Edit chart (toggle visibility) and confirm SQLite stays lightweight.
        await app.charts.commit("w1", "chart-v1", 2, COMMANDS.validate_python([{"type": "layer.visible", "id": "run:mig", "visible": False}]))
        after = app.store.chart("chart-v1")["document"]
        assert "series" not in after["layers"][0] and "markers" not in after["layers"][0]
        await app.close()

    asyncio.run(check_loaded())


def test_write_chart_edit_layer_accepts_fileref(tmp_path):
    """write_chart(op='edit', changes=[{kind:'layer', layer: FileRef}]) resolves sidecar file without hitting body limit."""
    async def main():
        _, app = opened(tmp_path)
        created = await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, AI)
        snapshot = _sample_layer("run:file")
        file = tmp_path / "layer.json"
        raw = ResearchLayer.model_validate(snapshot).model_dump_json(by_alias=True).encode("utf-8")
        file.write_bytes(raw)
        ref = {"path": str(file), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        edited = await actions.write_chart(app, {
            "operation": {
                "op": "edit",
                "chartId": created["chartId"],
                "baseRevision": created["revision"],
                "changes": [{"kind": "layer", "layer": ref}],
            },
        }, AI)
        assert edited["revision"] == created["revision"] + 1
        stored = await app.stored_layer("w1", wire.LayerRead(chartId=created["chartId"], id="run:file"))
        assert stored == snapshot
        await app.close()

    asyncio.run(main())


def test_drawing_alert_historical_anchor_stays_active_and_pauses_on_delete(tmp_path):
    """C-P0-01 + C-P1-08: historical trendline alert stays active; deleting drawing pauses & blocks resume; brick rejected."""
    async def main():
        market, app = opened(tmp_path)
        app.alerts.open.add("w1")
        created = await app.create_chart("w1", wire.ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h"))
        chart_id = created["chartId"]
        now = 1_700_000_000_000
        bar_rows = [
            {"time": now + i * HOUR, "closeTime": now + (i + 1) * HOUR,
             "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 10.0}
            for i in range(10)
        ]

        # Draw a historical trendline whose furthest anchor is strictly before the last bar's closeTime.
        drawing = {
            "id": "tl-1",
            "tool": "trendline",
            "points": [{"time": bar_rows[2]["time"], "price": 99.0}, {"time": bar_rows[5]["time"], "price": 101.0}],
        }
        await app.charts.commit("w1", chart_id, 1, COMMANDS.validate_python([{"type": "drawing.add", "value": drawing}]))
        doc = app.charts.entry("w1", chart_id).document
        spec = wire.AlertSpec.model_validate({
            "target": {"kind": "series", "instrument": doc.instrument, "series": doc.series, "chartId": chart_id},
            "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "crossing_up",
                            "right": {"kind": "drawing", "chartId": chart_id, "drawingId": "tl-1"}}],
            "frequency": "once",
        }).model_dump()

        # Verify bar_times is NOT called with invalid start > end when creating the alert.
        called_bar_times = []
        orig_bar_times = app.market.bar_times

        async def guarded_bar_times(instrument, series, start, end):
            called_bar_times.append((start, end))
            assert end >= start, f"Invalid bar_times range: start={start} > end={end}"
            return await orig_bar_times(instrument, series, start, end)

        app.market.bar_times = guarded_bar_times
        alert = await app.alerts.create("w1", spec)
        session = await market.session(BTC["instrumentId"])
        session.replace(bar_rows)
        await asyncio.sleep(0.05)
        current = app.alerts.get("w1", alert["id"])
        assert current["state"] == "active", current
        assert called_bar_times == []

        # Deleting the drawing auto-pauses the alert and marks drawing_deleted.
        await app.charts.commit("w1", chart_id, 2, COMMANDS.validate_python([{"type": "drawing.delete", "id": "tl-1"}]))
        paused = app.alerts.get("w1", alert["id"])
        assert paused["state"] == "paused"
        assert paused["reason"]["code"] == "drawing_deleted"

        # Resuming a drawing_deleted alert is rejected cleanly.
        with pytest.raises(ContractError) as exc:
            app.alerts.set_state("w1", paused["id"], paused["revision"], "active")
        assert exc.value.code == "invalid_input"

        # Brick chart drawing alerts are refused.
        await app.charts.commit("w1", chart_id, 3, COMMANDS.validate_python([
            {"type": "chart_type.set", "chartType": "renko"},
            {"type": "drawing.add", "value": {"id": "hl-1", "tool": "hline", "points": [{"time": bar_rows[2]["time"], "price": 100.0}]}},
        ]))
        brick_spec = {**spec, "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "crossing_up",
                                              "right": {"kind": "drawing", "chartId": chart_id, "drawingId": "hl-1"}}]}
        with pytest.raises(ContractError) as exc2:
            await app.alerts.create("w1", brick_spec)
        assert exc2.value.code == "invalid_input"
        await app.close()

    asyncio.run(main())


def test_replay_security_does_not_peek_future_htf_bars(tmp_path):
    """C-P0-05: Replay mode with replay=True never leaks future closed HTF OHLCV when stepping mid-day."""
    async def main():
        rows = {OWN: hours(1), "OKX:ETHUSDT": hours(2)}
        engine = PineEngine(tmp_path / "logs")

        # Secondary daily feed ALREADY holds all 8 closed days (simulating live Market feed during Replay!).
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
            # Step hours 7..22 of day 5 (0-indexed day 5, HISTORY = 24*5 + 7 = 127).
            # Day 5 has NOT closed until index 143 (hour 23). None of hours 7..22 may leak day 5's EOD close!
            for index in range(HISTORY, 24 * 6):
                engine.bar("replay:1", rows[OWN][index], True)
                await live.wait(1 + index - HISTORY + 1)

            _times, values = live.rows()
            day4_close = all_day_closes[4]
            day5_close = all_day_closes[5]
            assert day4_close != day5_close
            # Historical bars of day 5 (hours 0..6) must see day 4's close, never day 5's EOD.
            for index in range(24 * 5, HISTORY):
                assert values["off0"][index] == pytest.approx(day4_close)
                assert values["on0"][index] != pytest.approx(day5_close)
            # Replay-stepped bars of day 5 (hours 7..22) must never leak day 5's future EOD close.
            for index in range(HISTORY, 24 * 6 - 1):
                assert values["off0"][index] != pytest.approx(day5_close), f"Lookahead leaked at bar {index}: got {values['off0'][index]}"
                assert values["on0"][index] != pytest.approx(day5_close), f"Lookahead on0 leaked at bar {index}: got {values['on0'][index]}"
            # On hour 23 (index 143), day 5 actually closes, so off0 updates to day 5's close.
            assert values["off0"][24 * 6 - 1] == pytest.approx(day5_close)
            assert values["on1"][24 * 6 - 1] == pytest.approx(day4_close)
        finally:
            await engine.close()

    run(main())


def test_replay_intrabars_does_not_peek_future(tmp_path):
    """C-P0-05: intrabars.Feed.window caps forming/future intrabars in replay mode."""
    from pynecore import lib

    from modules.chart.backend.pine import feed as pine_feed
    from modules.chart.backend.pine import intrabars

    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    path = pine_feed.feed_file(feeds_dir, "AAPL", "1")
    # Two closed 1m intrabars (one in [0, 300_000], one in future [300_000, 360_000]) plus a live forming bar inside [0, 300_000].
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
        lib.barstate.isconfirmed = False  # even if unconfirmed, replay never peeks live forming bar
        f = intrabars.Feed(replay_feed, ["close"], False)
        assert f.window() == [100.5]
    finally:
        lib._time = prev_time
        lib.barstate.isconfirmed = prev_confirmed
        intrabars.serve(None)


def test_pine_process_read_isolates_callback_errors(tmp_path):
    """C-P0-06: One failing on_message callback does not kill PineProcess._read or skip cleanup."""
    async def main():
        seen = []
        exited = []

        def on_message(msg):
            seen.append(msg)
            if msg.get("boom"):
                raise RuntimeError("boom in callback")

        proc = PineProcess((), tmp_path / "pine.log", tmp_path / "feeds", tmp_path / "pycache",
                           on_message, lambda: exited.append(True))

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
    """C-P0-04: TalyxFeed.read() with open_shared_read never fails under concurrent atomic replacements."""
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


def test_security_symbol_resolution_and_lossless_syminfo(tmp_path):
    """C-P0-08: Prefixless symbols like AAPL do not become 'aapl:', and derivative syminfo preserves canonical symbol."""
    async def main():
        looked_up = []

        class FakeMarket:
            async def records(self, symbols):
                looked_up.extend(symbols)
                raise ContractError("not_found", "stop after recording lookup")

            async def timezone(self, calendar_id):
                return "UTC"

        hub = SimpleNamespace(market=FakeMarket())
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
        info = await syminfo_of(FakeMarket(), swap, {"timeframe": "1h"})
        assert info["prefix"] == "OKX"
        assert info["ticker"] == "BTC/USDT:USDT"

    asyncio.run(main())


def test_projected_feed_isolates_projection_limit_errors():
    """C-P0-09: BarProjectionLimitError fails only the ProjectedFeed without killing the shared raw Feed or other listeners."""
    async def main():
        hub = SimpleNamespace(market=None)
        raw = Feed(hub, "s:1", BTC, {"seriesId": "s:1", "timeframe": "1m"}, None)
        raw.columns = {
            "time": [1000, 2000],
            "closeTime": [2000, 3000],
            "open": [100.0, 100.0],
            "high": [100.0, 100000.0],
            "low": [100.0, 100.0],
            "close": [100.0, 100000.0],
            "volume": [1.0, 1.0],
        }
        raw.ready.set()

        other_events = []

        class HealthyListener:
            def on_replaced(self, feed): other_events.append("replaced")
            def on_appended(self, feed, count): other_events.append(("appended", count))
            def on_forming(self, feed): other_events.append("forming")
            def on_status(self, feed): other_events.append("status")
            def on_format(self, feed): other_events.append("format")

        raw.listeners.append(HealthyListener())

        projected_statuses = []

        class ProjectedListener:
            def on_replaced(self, feed): pass
            def on_spliced(self, feed, start): pass
            def on_status(self, feed): projected_statuses.append(feed.status)
            def on_format(self, feed): pass

        # Tiny boxSize over a huge move triggers BarProjectionLimitError.
        proj = ProjectedFeed(hub, "s:1|renko", raw, "renko", {
            "source": "close", "boxSize": 0.001, "reversalBoxes": 3, "lineCount": 3, "rangeTicks": None,
        })
        proj.listeners.append(ProjectedListener())
        await proj.open()

        assert proj.status is not None and proj.status["state"] == "failed"
        assert projected_statuses and projected_statuses[-1]["state"] == "failed"
        # Raw feed remains healthy and still delivers appends to other listeners.
        assert raw.status is None
        raw.append_columns({
            "time": [3000], "closeTime": [4000],
            "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [1.0],
        })
        assert ("appended", 1) in other_events

    asyncio.run(main())


def test_decimals_scientific_notation_and_bom_and_edge_guards(tmp_path):
    """Covers C-P1-13 (decimals scientific/float), C-P1-11 (UTF-8 BOM), C-P1-06 (drawingChanges), C-P2-11 (visible/spec)."""
    assert bars.decimals("1e-05") == 5
    assert bars.decimals(0.00001) == 5
    assert bars.decimals("0.00012300") == 6
    assert bars.price_format(None, [0.00001, 0.00002]) == {"precision": 5, "minMove": 1e-5}

    bom_script = tmp_path / "bom_ind.py"
    bom_script.write_bytes(b'\xef\xbb\xbf"""@pyne"""\nDESCRIPTION = "Hello"\nCATEGORY = "Trend"\n')
    assert constants_of(bom_script) == {"description": "Hello", "category": "Trend", "alertConditions": []}

    # Instance.apply handles drawingChanges even when output['drawings'] is None.
    inst = Instance("i1", "k1", SimpleNamespace(), {})
    inst.apply({"op": "replace", "meta": [], "behindChart": True, "noScale": False, "time": [1], "values": {}, "colors": {}})
    assert inst.output["drawings"] is None
    inst.apply({"op": "update", "time": [1], "values": {}, "colors": {}, "drawingChanges": {"lines": {"set": [{"id": "l1"}], "drop": ["missing"]}}})
    assert inst.output["drawings"]["lines"]["l1"] == {"id": "l1"}

    # visible.Range.left() handles empty times without IndexError.
    orig_lib = visible._lib
    try:
        visible._lib = SimpleNamespace(last_bar_time=12345)
        assert visible.Range({"bars": 50}, []).left() == 12345
    finally:
        visible._lib = orig_lib

    # Unprojected chart types share one feed spec (no indicator restart on candles -> hlc_area / line).
    base_doc = ChartDocument(
        id="c1", instrument=BTC,
        series={"seriesId": "s:1", "instrumentId": BTC["instrumentId"], "timeframe": "1d", "priceBasis": "last", "adjustment": "raw"},
    )
    assert flows.series_spec(base_doc) == flows.series_spec(base_doc.model_copy(update={"chartType": "hlc_area"}))
    assert flows.series_spec(base_doc) == flows.series_spec(base_doc.model_copy(update={"chartType": "line"}))
    assert flows.series_spec(base_doc) != flows.series_spec(base_doc.model_copy(update={"chartType": "renko"}))


def test_changes_revert_preserves_manual_edits_and_undo_clears_dirty_and_8_chart_save_cap(tmp_path):
    """Covers C-P1-09 (changes.revert undo preservation), C-P2-14 (undo to saved, key validation), C-P0-03 (8-chart cap)."""
    async def main():
        _, app = opened(tmp_path)
        call = SimpleNamespace(caller=AI.caller, workspace_id="w1", call_id="ai-1")
        created = await app.create_chart("w1", wire.ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d"))
        chart_id = created["chartId"]
        app.charts.save("w1", [{"chartId": chart_id, "revision": 1}])

        # AI edits chart -> rev 2.
        with changes.recording(call):
            await actions.write_chart(app, {
                "operation": {
                    "op": "edit", "chartId": chart_id, "baseRevision": 1,
                    "changes": [{"kind": "chart_type", "chartType": "line"}],
                },
            }, call)
        assert app.charts.entry("w1", chart_id).document.chartType == "line"

        # User manually changes chart after AI -> rev 3 (hlc_area).
        await app.charts.commit("w1", chart_id, 2, COMMANDS.validate_python([{"type": "chart_type.set", "chartType": "hlc_area"}]))
        assert app.charts.entry("w1", chart_id).document.chartType == "hlc_area"

        # Agent Undo reverts to candles, BUT pushes user's hlc_area onto entry.undo so user can Ctrl+Z to recover it.
        changes.revert(app, "ai-1", "undo")
        entry_after = app.charts.entry("w1", chart_id)
        assert entry_after.document.chartType == "candles"
        assert entry_after.undo[-1].chartType == "hlc_area"
        # Because document equals saved_document again, is_saved is True!
        assert app.charts.is_saved(entry_after) is True

        # Missing conditional keys in object_actions raise ContractError("invalid_input"), not KeyError.
        with pytest.raises(ContractError) as exc:
            await object_actions.read_alert(app, {"view": "one"}, AI)
        assert exc.value.code == "invalid_input"

        # Backend save enforces max 8 charts per workspace.
        with pytest.raises(ContractError) as cap_exc:
            app.charts.save("w1", [{"chartId": f"c{i}", "revision": 1} for i in range(9)])
        assert cap_exc.value.code == "invalid_input"

        await app.close()

    asyncio.run(main())


def test_write_chart_create_enforces_8_chart_workspace_cap(tmp_path):
    """C-P0-03 / Decision #6: write_chart(op='create') enforces max 8 active/saved charts per workspace."""
    async def main():
        _, app = opened(tmp_path)
        saved = []
        # Create 7 standard charts + 1 research-layer chart and save all 8.
        for _ in range(7):
            res = await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, AI)
            saved.append({"chartId": res["chartId"], "revision": res["revision"]})
        layer_res = await actions.write_chart(app, {"operation": {"op": "create", "layers": [_sample_layer("run:cap")]}}, AI)
        saved.append({"chartId": layer_res["chartId"], "revision": layer_res["revision"]})
        app.charts.save("w1", saved)

        # 9th brand-new chart via write_chart(op='create') must fail cleanly.
        with pytest.raises(ContractError) as exc:
            await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, AI)
        assert exc.value.code == "invalid_input"
        assert "8" in exc.value.message

        # Updating the existing research-layer chart in place is still allowed at 8 charts.
        updated = await actions.write_chart(app, {"operation": {"op": "create", "layers": [_sample_layer("run:cap")]}}, AI)
        assert updated["chartId"] == layer_res["chartId"]
        assert updated["revision"] == layer_res["revision"] + 1

        # Also test unsaved live charts (tracked via listeners) in a second workspace 'w2'.
        w2_ai = SimpleNamespace(caller=AI.caller, workspace_id="w2")
        unlistens = []
        for _ in range(8):
            res = await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, w2_ai)
            unlistens.append(app.charts.listen(res["chartId"], lambda _e, _p: None))
        with pytest.raises(ContractError) as exc2:
            await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, w2_ai)
        assert exc2.value.code == "invalid_input"

        # Closing one live chart's listener frees a slot (empty listener list is not counted).
        unlistens.pop()()
        created_after_close = await actions.write_chart(
            app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, w2_ai,
        )
        assert created_after_close["chartId"]

        await app.close()

    asyncio.run(main())
