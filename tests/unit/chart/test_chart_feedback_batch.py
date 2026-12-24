"""Unit tests for the Chart feedback batch:
- F4A: Deep-history multi-year bar replay (5 confirmed bugs fixed)
- F4B Phase 1: Warm timeframe cache, worker orjson + columnar refactor, calc_bars_count slicing,
  cold filling anti-double-run, and load-aware worker placement.
"""
from __future__ import annotations

import asyncio
import math
import textwrap
from types import SimpleNamespace

import orjson

from modules.chart.backend.app import ChartApp
from modules.chart.backend.feeds import Hub
from modules.chart.backend.flow_replay import ReplayController
from modules.chart.backend.marketdata import Market
from modules.chart.backend.pine import worker as pine_worker
from modules.chart.backend.pine.engine import Definition, PineEngine
from modules.chart.backend.wire import Backfill, ChartCreate, ReplayStart, ReplayStep, ReplayStop
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, ns
from tests.unit.chart.test_chart_flow import Reader, commit
from tests.unit.chart.test_pine_engine import SYMINFO, Collector, columns


def _make_tf_bars(count: int, step_ms: int, start_ms: int = 1_640_995_200_000, base_price: float = 100.0) -> list[dict]:
    rows: list[dict] = []
    for i in range(count):
        t = start_ms + i * step_ms
        o = base_price + i * 0.25
        c = o + 0.1
        rows.append({
            "time": t,
            "closeTime": t + step_ms,
            "open": o,
            "high": c + 0.2,
            "low": o - 0.2,
            "close": c,
            "volume": 10.0 + (i % 7),
        })
    return rows


def _tf_columns(rows: list[dict], step_ms: int) -> dict:
    return {
        "time": [ns(row["time"]) for row in rows],
        "closeTime": [ns(row.get("closeTime", row["time"] + step_ms)) for row in rows],
        "open": [repr(row["open"]) for row in rows],
        "high": [repr(row["high"]) for row in rows],
        "low": [repr(row["low"]) for row in rows],
        "close": [repr(row["close"]) for row in rows],
        "volume": [repr(row["volume"]) for row in rows],
    }


class MultiTfMarket(FakeMarket):
    """FakeMarket subclass supporting per-(instrumentId, timeframe) histories with accurate closeTime."""

    def __init__(self, tf_histories: dict[tuple[str, str], tuple[list[dict], int]], instruments=(BTC, ETH)):
        super().__init__(instruments=instruments)
        self.tf_histories = tf_histories

    async def read(self, value):
        self.reads.append(value)
        inst_id = value["instrumentId"]
        tf = (value.get("series") or {}).get("timeframe", "1m")
        entry = self.tf_histories.get((inst_id, tf))
        if entry is None:
            return await super().read(value)
        history, step_ms = entry
        if value.get("before"):
            cutoff = int(value["before"]) // 1_000_000
            rows = [r for r in history if r["time"] < cutoff][-value["limit"]:]
        else:
            start = int(value["start"]) // 1_000_000
            end = (int(value["end"]) + 1) // 1_000_000
            rows = [r for r in history if start <= r["time"] < end][:value["limit"]]
        has_more = bool(rows) and bool(history) and rows[0]["time"] > history[0]["time"]
        return {
            "columns": _tf_columns(rows, step_ms),
            "hasMoreBefore": has_more,
            "gaps": [],
            "fill": {"state": "done", "problem": None},
        }


# ---------------------------------------------------------------------------
# F4A: Deep-history multi-year replay fixes
# ---------------------------------------------------------------------------


def test_f4a_deep_history_replay_jump_never_leaks_live_future_bars(tmp_path):
    """Bug 1: start_replay triggering jump_to must suppress live on_replaced so untruncated
    future bars are never emitted on the stream before the truncated replay=True snapshot."""
    async def main():
        step_ms = 3_600_000
        history = _make_tf_bars(400, step_ms)
        market = MultiTfMarket({(BTC["instrumentId"], "1h"): (history, step_ms)})
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            # Initial live window only contains the latest 40 bars (indices 360..399), with hasMoreBefore=True.
            session.replace(history[360:], has_more_before=True)
            initial = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace")
            assert initial["replay"] is False
            assert initial["time"][0] == history[360]["time"]

            # Jump deep into history (bar index 100 — well before bar 360).
            target_at = history[100]["time"]
            before_idx = len(reader.items)
            result = await app.start_replay("w1", ReplayStart(chartId=chart_id, at=target_at))
            assert result == {"warnings": []}

            replay_bars = await reader.until(lambda item: item["type"] == "bars" and item["replay"] is True)
            replay_state = await reader.until(lambda item: item["type"] == "replay" and item["active"] is True)
            assert replay_bars["op"] == "replace"
            assert replay_bars["time"][-1] == target_at
            assert replay_state["at"] == target_at

            # Every bars/update item emitted after start_replay MUST have replay=True and NO future timestamps.
            post_items = reader.items[before_idx:]
            leaked_live = [
                item for item in post_items
                if item["type"] in ("bars", "update") and not item.get("replay", False)
            ]
            assert leaked_live == [], f"Leaked untruncated live bars during jump_to: {leaked_live}"
            for item in post_items:
                if item["type"] == "bars":
                    assert max(item["time"]) <= target_at
        finally:
            await app.close()

    asyncio.run(main())


def test_f4a_covers_target_checks_upper_bound_when_has_more_after():
    """Bug 5a: _covers_target must reject windows with has_more_after=True whose last bar ends before target_ms."""
    base_short = SimpleNamespace(
        columns={"time": [1000, 2000, 3000], "closeTime": [2000, 3000, 4000]},
        has_more_after=True,
    )
    assert ReplayController._covers_target(base_short, 500) is False
    assert ReplayController._covers_target(base_short, 2500) is True
    assert ReplayController._covers_target(base_short, 4000) is True
    assert ReplayController._covers_target(base_short, 4001) is False

    base_live = SimpleNamespace(
        columns={"time": [1000, 2000, 3000], "closeTime": [2000, 3000, 4000]},
        has_more_after=False,
    )
    assert ReplayController._covers_target(base_live, 4001) is True


def test_f4a_backfill_forward_rejected_during_replay(tmp_path):
    """Bug 3: BackfillCoordinator must reject forward backfill and future-target `to` during active replay."""
    async def main():
        step_ms = 3_600_000
        history = _make_tf_bars(300, step_ms)
        market = MultiTfMarket({(BTC["instrumentId"], "1h"): (history, step_ms)})
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            session.replace(history[240:], has_more_before=True)
            await reader.until(lambda item: item["type"] == "bars")

            target_at = history[100]["time"]
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=target_at))
            await reader.until(lambda item: item["type"] == "replay" and item["active"] is True)

            reads_before = len(market.reads)
            fwd = await app.backfill("w1", Backfill(chartId=chart_id, bars=5000, direction="forward"))
            assert fwd["loaded"] == 0
            assert fwd["reattached"] is False
            assert len(market.reads) == reads_before

            # Also reject `to > last_t` during replay.
            future_to = await app.backfill("w1", Backfill(chartId=chart_id, to=history[250]["time"]))
            assert future_to["loaded"] == 0
            assert future_to["reattached"] is False
            assert len(market.reads) == reads_before

            # Replay remains active and uncorrupted at target_at.
            flow = app.flows[("w1", chart_id)][0]
            assert flow.replay is not None
            assert flow.replay.raw.columns["time"][-1] == target_at
        finally:
            await app.close()

    asyncio.run(main())


def test_f4a_synced_replay_reports_warning_when_peer_lacks_history(tmp_path):
    """Bug 5b: app.start_replay must return warnings when a synced peer chart cannot jump to the target date."""
    async def main():
        step_ms = 3_600_000
        btc_history = _make_tf_bars(300, step_ms)
        # ETH only has recent 30 bars — no history back at btc_history[50].
        eth_history = btc_history[270:]
        market = MultiTfMarket({
            (BTC["instrumentId"], "1h"): (btc_history, step_ms),
            (ETH["instrumentId"], "1h"): (eth_history, step_ms),
        })
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            c2 = (await app.create_chart("w1", ChartCreate(instrumentId=ETH["instrumentId"], timeframe="1h")))["chartId"]
            r1 = Reader(await app.chart_stream("w1", c1))
            r2 = Reader(await app.chart_stream("w1", c2))
            await r1.until(lambda item: item["type"] == "document")
            await r2.until(lambda item: item["type"] == "document")
            (await market.session(BTC["instrumentId"])).replace(btc_history[260:], has_more_before=True)
            (await market.session(ETH["instrumentId"])).replace(eth_history, has_more_before=False)
            await r1.until(lambda item: item["type"] == "bars")
            await r2.until(lambda item: item["type"] == "bars")

            result = await app.start_replay("w1", ReplayStart(
                chartId=c1,
                at=btc_history[50]["time"],
                syncChartIds=[c2],
            ))
            assert len(result["warnings"]) == 1
            assert "ETH/USDT" in result["warnings"][0]
            assert "1h" in result["warnings"][0]
            # Primary chart still started replay cleanly.
            assert app.flows[("w1", c1)][0].replay is not None
            assert app.flows[("w1", c2)][0].replay is None
        finally:
            await app.close()

    asyncio.run(main())


def test_f4a_synced_1h_5m_deep_history_replay_steps_without_future_leak(tmp_path):
    """Cross-timeframe 1H + 5M deep-history synced replay: 5M steps bar by bar, 1H synthesizes
    its developing bar strictly from revealed 5M sub-bars with zero future leakage."""
    async def main():
        tf_5m = 300_000
        tf_1h = 3_600_000
        start_ms = 1_640_995_200_000
        # 40 hours = 480 five-minute bars; initial live window only has the last 4 hours.
        bars_5m = _make_tf_bars(480, tf_5m, start_ms=start_ms, base_price=1000.0)
        bars_1h: list[dict] = []
        for h in range(40):
            chunk = bars_5m[h * 12 : (h + 1) * 12]
            bars_1h.append({
                "time": chunk[0]["time"],
                "closeTime": chunk[-1]["closeTime"],
                "open": chunk[0]["open"],
                "high": max(b["high"] for b in chunk),
                "low": min(b["low"] for b in chunk),
                "close": chunk[-1]["close"],
                "volume": sum(b["volume"] for b in chunk),
            })
        market = MultiTfMarket({
            (BTC["instrumentId"], "5m"): (bars_5m, tf_5m),
            (BTC["instrumentId"], "1h"): (bars_1h, tf_1h),
        })
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            c_5m = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="5m")))["chartId"]
            c_1h = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            r_5m = Reader(await app.chart_stream("w1", c_5m))
            r_1h = Reader(await app.chart_stream("w1", c_1h))
            await r_5m.until(lambda item: item["type"] == "document")
            await r_1h.until(lambda item: item["type"] == "document")

            # Find each session by timeframe and send recent live tails only.
            for _ in range(200):
                s_5m = next((s for s in market.sessions if s.params["series"]["timeframe"] == "5m" and not s.closed), None)
                s_1h = next((s for s in market.sessions if s.params["series"]["timeframe"] == "1h" and not s.closed), None)
                if s_5m and s_1h:
                    break
                await asyncio.sleep(0.01)
            assert s_5m is not None and s_1h is not None
            s_5m.replace(bars_5m[-48:], has_more_before=True)
            s_1h.replace(bars_1h[-4:], has_more_before=True)
            await r_5m.until(lambda item: item["type"] == "bars")
            await r_1h.until(lambda item: item["type"] == "bars")

            # Start synced replay at hour 10 boundary (bar index 120 in 5m, bar index 10 in 1h).
            target_at = bars_5m[120]["time"]
            res = await app.start_replay("w1", ReplayStart(chartId=c_5m, at=target_at, syncChartIds=[c_1h]))
            assert res == {"warnings": []}
            rb_5m = await r_5m.until(lambda item: item["type"] == "bars" and item["replay"] is True)
            rb_1h = await r_1h.until(lambda item: item["type"] == "bars" and item["replay"] is True)
            assert rb_5m["time"][-1] == target_at
            # 1H closed bars stop before hour 10; hour 10 is forming from the single revealed 5M bar.
            assert rb_1h["time"][-1] <= target_at

            # Step 3 bars on 5M (syncing 1H): 1H forming bar close must equal bars_5m[123]["close"] (no future close!).
            await app.step_replay("w1", ReplayStep(chartId=c_5m, bars=3, syncChartIds=[c_1h]))
            step_5m = await r_5m.until(lambda item: item["type"] == "bars" and item["replay"] and item["op"] == "append")
            assert step_5m["time"] == [bars_5m[121]["time"], bars_5m[122]["time"], bars_5m[123]["time"]]
            upd_1h = await r_1h.until(
                lambda item: item["type"] == "update" and item["replay"] and item["bar"]["close"] == bars_5m[123]["close"]
            )
            assert upd_1h["bar"]["time"] == bars_1h[10]["time"]
            assert upd_1h["bar"]["close"] != bars_1h[10]["close"]
        finally:
            await app.close()

    asyncio.run(main())


# ---------------------------------------------------------------------------
# F4B Phase 1: Warm cache, orjson + columnar worker, calc_bars_count, filling grace, load-aware place
# ---------------------------------------------------------------------------


def test_f4b_warm_cache_hit_eviction_and_cleanup(tmp_path):
    """Same-instrument timeframe switch reuses warm Feed/PineLink without re-subscribing;
    instrument switch, LRU overflow, timer expiry, indicator removal, and workspace/app close evict cleanly."""
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            s_1m = await market.session(BTC["instrumentId"])
            s_1m.replace(_make_tf_bars(40, 60_000))
            await reader.until(lambda item: item["type"] == "bars")

            # Switch BTC 1m -> 5m: 1m feed stays warm (NOT closed).
            await app.commit("w1", commit(chart_id, 1, {"type": "selection.set", "timeframe": "5m"}))
            for _ in range(200):
                s_5m = next((s for s in market.sessions if s.params["series"]["timeframe"] == "5m" and not s.closed), None)
                if s_5m is not None:
                    break
                await asyncio.sleep(0.01)
            assert s_5m is not None
            s_5m.replace(_make_tf_bars(40, 300_000))
            await reader.until(lambda item: item["type"] == "bars" and item["time"][1] - item["time"][0] == 300_000)
            assert not s_1m.closed, "Same-instrument timeframe switch should keep 1m feed warm"
            sessions_before_back = len(market.sessions)

            # Switch BTC 5m -> 1m: hits warm cache (ZERO new market.session subscriptions!).
            await app.commit("w1", commit(chart_id, 2, {"type": "selection.set", "timeframe": "1m"}))
            await reader.until(lambda item: item["type"] == "bars" and item["time"][1] - item["time"][0] == 60_000)
            assert len(market.sessions) == sessions_before_back
            assert not s_5m.closed

            # Instrument switch BTC -> ETH immediately evicts BTC warm entries (both 5m warm and old 1m).
            await app.commit("w1", commit(chart_id, 3, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
            s_eth = await market.session(ETH["instrumentId"])
            s_eth.replace(_make_tf_bars(30, 60_000))
            await reader.until(lambda item: item["type"] == "bars")
            assert s_1m.closed and s_5m.closed
            assert len(app.hub._warm) == 0

            # Warm LRU & grace timer directly on Hub.
            hub = Hub(Market(market), warm_grace=0.05, warm_max=2)
            evicted: list[str] = []
            hub.add_warm_evict_listener(evicted.append)
            f1 = await hub.acquire(BTC, {"seriesId": "s1", "timeframe": "1m"})
            f2 = await hub.acquire(BTC, {"seriesId": "s2", "timeframe": "5m"})
            f3 = await hub.acquire(BTC, {"seriesId": "s3", "timeframe": "15m"})
            for f in (f1, f2, f3):
                f.ready.set()
            await hub.release(f1, keep_warm=True)
            await hub.release(f2, keep_warm=True)
            assert len(hub._warm) == 2
            # Releasing a 3rd warm feed evicts LRU (f1).
            await hub.release(f3, keep_warm=True)
            assert f1.key in evicted
            assert len(hub._warm) == 2
            # Grace timer expires remaining entries.
            await asyncio.sleep(0.12)
            assert len(hub._warm) == 0
            assert f2.key in evicted and f3.key in evicted
            await hub.close()
        finally:
            await app.close()

    asyncio.run(main())


def test_f4b_worker_orjson_columnar_and_large_drawings(tmp_path):
    """worker.py uses orjson + columnar Series storage with zero loss on NaN/Inf scrubbing and large drawing payloads."""
    # Verify _dumps_bytes / _dumps_text / _scrub_json round-trip.
    payload = {"ok": True, "vals": [1.5, float("nan"), float("inf"), None], "nested": {"x": -float("inf")}}
    scrubbed = pine_worker._scrub_json(payload)
    raw_bytes = pine_worker._dumps_bytes(scrubbed)
    assert isinstance(raw_bytes, bytes)
    decoded = orjson.loads(raw_bytes)
    assert decoded == {"ok": True, "vals": [1.5, None, None, None], "nested": {"x": None}}

    # Verify columnar Series append_bar / append_bars.
    rows = _make_tf_bars(20, 60_000)
    series = pine_worker.Series(SYMINFO, columns(rows[:10]), replay=False, scope="")
    assert len(series.time) == 10
    assert series.time[0] == rows[0]["time"]
    assert series.close[9] == rows[9]["close"]
    series.append_bar(rows[10])
    assert len(series.time) == 11 and series.time[10] == rows[10]["time"]
    series.append_bars(rows[11:15])
    assert len(series.time) == 15
    assert series.time[14] == rows[14]["time"]
    assert series.close[14] == rows[14]["close"]

    # Real worker execution emitting hundreds of boxes/lines/labels over orjson protocol.
    async def main():
        script_dir = tmp_path / "big_drawings"
        script_dir.mkdir()
        script_path = script_dir / "main.py"
        script_path.write_text(textwrap.dedent("""
            \"\"\"
            @pyne
            \"\"\"
            from pynecore import lib
            from pynecore.lib import script

            @script.indicator("BigDrawings", overlay=True, max_boxes_count=200, max_lines_count=200, max_labels_count=200)
            def main():
                if lib.bar_index % 2 == 0 and lib.bar_index < 240:
                    lib.box.new(lib.bar_index, lib.high, lib.bar_index + 1, lib.low)
                    lib.line.new(lib.bar_index, lib.low, lib.bar_index + 1, lib.high)
                    lib.label.new(lib.bar_index, lib.high, text="H")
                lib.plot(lib.close, "c")
        """).lstrip(), encoding="utf-8")
        engine = PineEngine(tmp_path / "logs")
        try:
            engine.set_series("s-draw", SYMINFO, columns(_make_tf_bars(250, 60_000)), None)
            collector = Collector()
            await engine.attach("s-draw", Definition(digest="big-draw", path=script_path), {}, collector)
            await collector.wait(1)
            snap = collector.items[0]
            assert snap["op"] == "replace", f"Unexpected worker response: {snap}"
            drawings = snap.get("drawings") or {}
            assert len(drawings.get("boxes", [])) == 120
            assert len(drawings.get("lines", [])) == 120
            assert len(drawings.get("labels", [])) == 120
        finally:
            await engine.close()

    asyncio.run(main())


def test_f4b_calc_bars_count_slices_history_and_shrinks_time_from(tmp_path):
    """Scripts declaring @script.indicator(calc_bars_count=N) only execute the last N bars,
    receive bar_index=0..N-1 with shrunken _time_from, and stay exact on live appends."""
    async def main():
        script_dir = tmp_path / "calc_window"
        script_dir.mkdir()
        script_path = script_dir / "main.py"
        script_path.write_text(textwrap.dedent("""
            \"\"\"
            @pyne
            \"\"\"
            from pynecore import lib
            from pynecore.lib import script

            @script.indicator("CalcWindow", overlay=True, calc_bars_count=50)
            def main():
                lib.plot(lib.close, "c")
                lib.plot(float(lib.bar_index), "idx")
                lib.plot(float(lib.last_bar_index), "last_idx")
        """).lstrip(), encoding="utf-8")
        engine = PineEngine(tmp_path / "logs")
        try:
            all_rows = _make_tf_bars(305, 60_000)
            engine.set_series("s-calc", SYMINFO, columns(all_rows[:300]), None)
            collector = Collector()
            await engine.attach("s-calc", Definition(digest="calc-50", path=script_path), {}, collector)
            await collector.wait(1)
            snap = collector.items[0]
            assert snap["op"] == "replace", f"Unexpected worker response: {snap}"
            # Only the last 50 bars were executed!
            assert len(snap["time"]) == 50
            assert snap["time"][0] == all_rows[250]["time"]
            assert snap["time"][-1] == all_rows[299]["time"]
            assert snap["values"]["idx"][0] == 0.0
            assert snap["values"]["idx"][-1] == 49.0
            assert snap["values"]["last_idx"][0] == 49.0
            assert math.isclose(snap["values"]["c"][-1], all_rows[299]["close"])

            # Live append advances cleanly to bar_index=50.
            engine.bar("s-calc", all_rows[300], closed=True)
            await collector.wait(2)
            app_item = collector.items[1]
            assert app_item["op"] == "append"
            assert app_item["time"] == [all_rows[300]["time"]]
            assert app_item["values"]["idx"] == [50.0]
        finally:
            await engine.close()

    asyncio.run(main())


def test_f4b_cold_filling_defers_pine_until_whole_and_falls_back_after_grace(tmp_path, monkeypatch):
    """Cold timeframe arriving with fill='filling' defers Pine start until whole arrives (zero double-run),
    and falls back after FILLING_GRACE_SECONDS if filling stalls."""
    async def main():
        # Case 1: whole arrives quickly -> Pine attaches ONCE (never on partial filling page).
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data1", tmp_path / "ind1")
        try:
            attach_calls: list[tuple[str, int]] = []
            orig_attach = app.indicators.attach

            async def spy_attach(feed, ref, params, sink, **kwargs):
                attach_calls.append((str(ref.get("id")), len(feed.columns["time"])))
                return await orig_attach(feed, ref, params, sink, **kwargs)

            monkeypatch.setattr(app.indicators, "attach", spy_attach)

            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            await app.commit("w1", commit(chart_id, 1, {"type": "indicator.add", "value": {
                "id": "rsi", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "pane-rsi",
            }}))

            session = await market.session(BTC["instrumentId"])
            rows = _make_tf_bars(100, 60_000)
            # Partial filling page (10 bars) -> Pine must NOT run yet.
            session.replace(rows[:10], fill="filling")
            await reader.until(lambda item: item["type"] == "bars" and item.get("partial") is True)
            await asyncio.sleep(0.05)
            assert attach_calls == [], f"Pine should defer during filling, got {attach_calls}"

            # Whole page (100 bars) arrives -> each Pine indicator (default volume + added rsi) runs ONCE on full 100 bars.
            session.replace(rows, fill="done")
            ind = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
            assert len(ind["time"]) == 100
            assert attach_calls == [("volume", 100), ("rsi", 100)]
        finally:
            await app.close()

        # Case 2: filling takes longer than grace -> fallback attaches so user never sees permanent blank.
        monkeypatch.setattr("modules.chart.backend.flows.FILLING_GRACE_SECONDS", 0.08)
        market2 = FakeMarket()
        app2 = ChartApp(market2, tmp_path / "data2", tmp_path / "ind2")
        try:
            chart_id = (await app2.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app2.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            await app2.commit("w1", commit(chart_id, 1, {"type": "indicator.add", "value": {
                "id": "rsi", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "pane-rsi",
            }}))
            session = await market2.session(BTC["instrumentId"])
            session.replace(_make_tf_bars(30, 60_000), fill="filling")
            ind = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
            assert len(ind["time"]) == 30
        finally:
            await app2.close()

    asyncio.run(main())


def test_f4b_load_aware_place_balances_busy_workers(tmp_path, monkeypatch):
    """PineEngine.place() assigns new instances to idle workers rather than piling onto workers
    that already have busy/warming instances."""
    monkeypatch.setattr("modules.chart.backend.pine.engine.POOL", 3)
    engine = PineEngine(tmp_path / "logs")
    # Worker 0 has 1 actively warming/running instance; worker 1 has 1 warm-idle (no listeners) instance;
    # worker 2 has 1 live-listener idle instance.
    w0 = SimpleNamespace(instances={"i0": SimpleNamespace(pending=[30.0], running=True, listeners=[object()])})
    w1 = SimpleNamespace(instances={"i1": SimpleNamespace(pending=[], running=False, listeners=[])})
    w2 = SimpleNamespace(instances={"i2": SimpleNamespace(pending=[], running=False, listeners=[object()])})
    engine.workers = {((), 0): w0, ((), 1): w1, ((), 2): w2}  # type: ignore[assignment]

    # Picks w1 (0 busy, 0 live listeners) over w2 (0 busy, 1 live listener) and w0 (1 busy).
    assert engine.place((), {}) is w1

    # Once w1 also becomes busy warming, picks w2 (0 busy) over busy w0 and w1.
    w1.instances["i1"].running = True
    assert engine.place((), {}) is w2


def test_f4a_stop_replay_keeps_historical_window_until_jump_latest_and_suppresses_live_indicators_during_jump(tmp_path):
    """Exiting deep-history replay keeps the extended historical window (Plan A) until explicit
    jump_latest restores the shared live feed; live indicator output is also suppressed while
    _replay_transitioning is active."""
    async def main():
        step_ms = 3_600_000
        # 7,500 bars so jump_to(index 100) leaves has_more_after=True (true deep-history HISTORICAL_WINDOW).
        history = _make_tf_bars(7_500, step_ms)
        market = MultiTfMarket({(BTC["instrumentId"], "1h"): (history, step_ms)})
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            s_live = await market.session(BTC["instrumentId"])
            s_live.replace(history[-40:], has_more_before=True)
            await reader.until(lambda item: item["type"] == "bars" and not item["replay"])

            flow = app.flow("w1", chart_id)
            assert flow.extended is False

            # Guard check: live IndicatorBinding drops messages while _replay_transitioning > 0.
            from modules.chart.backend.flows import IndicatorBinding
            probe = IndicatorBinding(flow, "probe", {"source": "builtin", "id": "rsi"}, {}, replay=False)
            probe.feed = flow.feed
            flow.bindings["probe"] = probe
            out_before = len(reader.items)
            flow.replay_controller.suppressing_live += 1
            try:
                probe({"op": "replace", "time": [1], "values": {"x": [1.0]}, "colors": {}})
            finally:
                flow.replay_controller.suppressing_live -= 1
                flow.bindings.pop("probe", None)
            await asyncio.sleep(0.01)
            assert len(reader.items) == out_before

            # Jump from live into deep history replay.
            target_at = history[100]["time"]
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=target_at))
            await reader.until(lambda item: item["type"] == "replay" and item["active"] is True)
            assert flow.extended is True
            assert flow.feed.raw.has_more_after is True
            assert flow.replay_controller._jumped_from_live is True

            # Stopping replay keeps the extended historical window (hasMoreAfter=True) instead of jumping to latest.
            sessions_before = len(market.sessions)
            await app.stop_replay("w1", ReplayStop(chartId=chart_id))
            assert flow.replay is None
            assert flow.extended is True
            assert len(market.sessions) == sessions_before
            historical = await reader.until(
                lambda item: item["type"] == "bars" and not item["replay"] and item["hasMoreAfter"] is True
            )
            assert historical["time"][-1] > target_at
            assert historical["time"][-1] < history[-1]["time"]

            # Explicit jump_latest restores the shared live feed (extended=False, hasMoreAfter=False).
            jump_task = asyncio.create_task(app.jump_latest("w1", ReplayStop(chartId=chart_id)))
            for _ in range(200):
                if len(market.sessions) > sessions_before:
                    break
                await asyncio.sleep(0.01)
            s_reopen = market.sessions[-1]
            s_reopen.replace(history[-40:], has_more_before=True)
            await jump_task

            assert flow.extended is False
            restored = await reader.until(
                lambda item: item["type"] == "bars" and not item["replay"] and item["time"][-1] == history[-1]["time"]
            )
            assert restored["hasMoreAfter"] is False
        finally:
            await app.close()

    asyncio.run(main())


def test_f4b_calc_bars_count_shrinks_secondary_start_and_scoped_no_pingpong(tmp_path):
    """PineEngine.need shrinks secondary supply `start` to the calc_bars_count tail, and scoped
    historical/replay secondaries expand monotonically without ping-ponging between indicators."""
    async def main():
        engine = PineEngine(tmp_path / "logs")
        try:
            all_rows = _make_tf_bars(300, 60_000)
            calls: list[tuple[str, str, str, int | None, int | None]] = []
            stopped: list[tuple[str, int | None]] = []

            def fake_supply_scoped(scope: str, symbol: str, timeframe: str, start: int | None, end: int | None):
                calls.append((scope, symbol, timeframe, start, end))
                return lambda sc=scope, st=start: stopped.append((sc, st))

            engine.supply_scoped = fake_supply_scoped
            engine.set_series("s-live", SYMINFO, columns(all_rows), None, whole=True, historical=False)
            engine.set_series("s-hist", SYMINFO, columns(all_rows), None, whole=True, historical=True)

            dummy_worker = SimpleNamespace(secondaries=set(), instances={}, state=lambda: ("ok", None))
            inst_live = SimpleNamespace(key="s-live")
            engine.need(dummy_worker, ("OKX:BTCUSDT", "60"), inst_live, calc_bars_count=50)
            assert calls[-1] == ("", "OKX:BTCUSDT", "60", all_rows[250]["time"], None)

            # Scoped historical series: first calc_bars_count=50, then full-window indicator, then calc_bars_count=50 again.
            inst_hist = SimpleNamespace(key="s-hist")
            engine.need(dummy_worker, ("s-hist", "OKX:BTCUSDT", "60"), inst_hist, calc_bars_count=50)
            assert calls[-1][0] == "s-hist" and calls[-1][3] == all_rows[250]["time"]
            engine.need(dummy_worker, ("s-hist", "OKX:BTCUSDT", "60"), inst_hist, calc_bars_count=None)
            assert calls[-1][0] == "s-hist" and calls[-1][3] == all_rows[0]["time"]
            calls_after_expand = len(calls)
            # Re-requesting narrower calc_bars_count=50 MUST reuse wider [all_rows[0], end] without replacing!
            engine.need(dummy_worker, ("s-hist", "OKX:BTCUSDT", "60"), inst_hist, calc_bars_count=50)
            assert len(calls) == calls_after_expand
        finally:
            await engine.close()

    asyncio.run(main())


def test_f4b_warm_cache_evicts_on_errored_warm_instance_user_edit_and_workspace_close(tmp_path):
    """Errored zero-listener warm instances are evicted immediately; user indicator edits evict warm
    user instances; closing the last workspace flushes warm feeds & links cleanly."""
    async def main():
        # 1. Errored zero-listener warm instance must not poison subsequent direct attach().
        engine = PineEngine(tmp_path / "logs1")
        try:
            script_path = tmp_path / "err_ind.py"
            script_path.write_text('"""@pyne"""\n', encoding="utf-8")
            defn = Definition(digest="d-err", path=script_path)
            engine.set_series("s1", SYMINFO, columns(_make_tf_bars(10, 60_000)), None)
            from modules.chart.backend.pine.engine import Instance as EngineInstance
            inst = EngineInstance("id1", "s1", defn, {}, worker=((), 0), run=1)
            share = inst.share_key()
            engine.instances[share] = inst
            fake_proc = SimpleNamespace(send=lambda _msg: None)
            worker = SimpleNamespace(
                engine=engine,
                key=((), 0),
                instances={"id1": inst},
                active=None,
                last_tick=0.0,
                process=fake_proc,
                state=lambda: ("ok", None),
                _shift_sleep=lambda _now: False,
                _pause_active=lambda _now: None,
                _handle_error=lambda _inst, _msg: False,
            )
            engine.workers[((), 0)] = worker  # type: ignore[assignment]
            listener = lambda _item: None
            inst.listeners.append(listener)
            engine.detach(inst, listener, keep_warm=True)
            assert share in engine._warm_instances

            # Worker reports error while instance is warm (zero listeners) -> evicted immediately!
            from modules.chart.backend.pine.engine import Worker as EngineWorker
            EngineWorker.received(worker, {"id": "id1", "run": 1, "op": "error", "code": "script_error", "message": "boom", "line": 1})
            assert share not in engine._warm_instances
            assert share not in engine.instances
        finally:
            engine.workers.clear()
            await engine.close()

        # 2. User indicator edit evicts warm user instances & workspace_closed flushes warm feeds/links.
        market = FakeMarket()
        ind_dir = tmp_path / "user_ind"
        ind_dir.mkdir()
        user_file = ind_dir / "custom_a.py"
        user_file.write_text('"""@pyne"""\nfrom pynecore import lib\nfrom pynecore.lib import script\n@script.indicator("A")\ndef main():\n    lib.plot(lib.close, "c")\n', encoding="utf-8")
        app = ChartApp(market, tmp_path / "data2", ind_dir)
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            s_1m = await market.session(BTC["instrumentId"])
            s_1m.replace(_make_tf_bars(30, 60_000))
            await reader.until(lambda item: item["type"] == "bars")

            # Switch 1m -> 5m so 1m stays warm.
            await app.commit("w1", commit(chart_id, 1, {"type": "selection.set", "timeframe": "5m"}))
            for _ in range(200):
                s_5m = next((s for s in market.sessions if s.params["series"]["timeframe"] == "5m" and not s.closed), None)
                if s_5m is not None:
                    break
                await asyncio.sleep(0.01)
            assert s_5m is not None
            s_5m.replace(_make_tf_bars(30, 300_000))
            await reader.until(lambda item: item["type"] == "bars" and item["time"][1] - item["time"][0] == 300_000)
            assert len(app.hub._warm) == 1

            # Plant a warm user instance directly and verify notify_indicators_changed evicts it.
            from modules.chart.backend.pine.engine import Instance as EngineInstance
            user_def = Definition(digest="u1", path=user_file)
            warm_inst = EngineInstance("u-id", "s-u", user_def, {})
            app.engine.feeds["s-u"] = {"bars": {"time": [1]}, "whole": True, "replay": False, "historical": False}
            app.engine.instances[warm_inst.share_key()] = warm_inst
            handle = asyncio.get_running_loop().call_later(60.0, lambda: None)
            app.engine._warm_instances[warm_inst.share_key()] = (warm_inst, handle)
            app.notify_indicators_changed()
            assert warm_inst.share_key() not in app.engine._warm_instances

            # Closing the last workspace terminates open flows cleanly (via Outbox.end) and flushes warm feeds.
            app.workspace_closed("w1")
            async for _ in reader.stream:
                pass
            if app.hub._evict_tasks:
                await asyncio.gather(*list(app.hub._evict_tasks), return_exceptions=True)
            assert len(app.hub._warm) == 0
            assert s_1m.closed
            assert s_5m.closed
        finally:
            await app.close()

    asyncio.run(main())
