"""Wave 2 Block 2C regressions: feed recovery, replay clock & multi-pane synthesis, zero future leaks,
order flow fixes, global watchlists & alerts, and Developer <-> Chart bidirectional sync."""
from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

from talyx_sdk import ContractError

from modules.chart.backend import actions, authoring
from modules.chart.backend import entry as chart_entry
from modules.chart.backend.app import ChartApp
from modules.chart.backend.feeds import Feed, Hub
from modules.chart.backend.orderflow import NativeInstance, _session_key
from modules.chart.backend.orderflow_alerts import FootprintAlertSession
from modules.chart.backend.pine.engine import Instance, PineEngine
from modules.chart.backend.replay import ReplayFeed, synthesize_developing_bar
from modules.chart.backend.wire import (
    Backfill,
    ChartCreate,
    ReplayStart,
    ReplayStep,
    ReplayStop,
)
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, series_of
from tests.unit.chart.test_chart_flow import Reader, commit


def _synthetic_bars(count: int, step_ms: int, start_ms: int = 1_700_000_000_000, *, base_price: float = 100.0):
    out = []
    for i in range(count):
        t_open = start_ms + i * step_ms
        o = base_price + i
        c = o + (1.0 if i % 2 == 0 else -0.5)
        out.append({
            "time": t_open,
            "closeTime": t_open + step_ms,
            "open": o,
            "high": max(o, c) + 2.0,
            "low": min(o, c) - 1.5,
            "close": c,
            "volume": 10.0 + i,
            "buyVolume": 7.0 + i,
            "sellVolume": 3.0,
            "delta": 4.0 + i,
        })
    return out


def _ns_columns(rows: list[dict]) -> dict:
    return {
        "time": [str(r["time"] * 1_000_000) for r in rows],
        "closeTime": [str(r["closeTime"] * 1_000_000) for r in rows],
        "open": [str(r["open"]) for r in rows],
        "high": [str(r["high"]) for r in rows],
        "low": [str(r["low"]) for r in rows],
        "close": [str(r["close"]) for r in rows],
        "volume": [str(r["volume"]) for r in rows],
        "buyVolume": [str(r["buyVolume"]) for r in rows],
        "sellVolume": [str(r["sellVolume"]) for r in rows],
        "delta": [str(r["delta"]) for r in rows],
    }


def test_feed_reconnect_continues_past_three_attempts_and_recovers_on_eof(monkeypatch):
    async def main():
        monkeypatch.setattr("modules.chart.backend.feeds.RECONNECT_DELAYS", (0.001, 0.001))
        rows = _synthetic_bars(5, 60_000)
        sub_calls = 0

        class _Sub:
            def __init__(self, items):
                self._items = list(items)
                self.closed = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._items:
                    return self._items.pop(0)
                raise StopAsyncIteration

            async def close(self):
                self.closed = True

        class _FakeMarketAPI:
            async def timezone(self, _cal):
                return "UTC"

            async def price_increment(self, _inst):
                return "0.01"

            async def subscribe(self, _inst, _ser, _warmup):
                nonlocal sub_calls
                sub_calls += 1
                if sub_calls == 1:
                    # Initial replace, then clean unexpected EOF.
                    return _Sub([
                        {"type": "replace", "page": {
                            "columns": _ns_columns(rows[:3]),
                            "fill": {"state": "complete", "problem": None},
                            "forming": None,
                            "hasMoreBefore": False,
                        }},
                    ])
                if sub_calls <= 5:
                    raise ContractError("unavailable", "temporary outage")
                # 6th call succeeds (beyond old 3-attempt / 17s death limit!)
                return _Sub([
                    {"type": "replace", "page": {
                        "columns": _ns_columns(rows),
                        "fill": {"state": "complete", "problem": None},
                        "forming": None,
                        "hasMoreBefore": False,
                    }},
                    {"type": "status", "state": "live", "problem": None, "since": str(rows[-1]["closeTime"] * 1_000_000)},
                ])

        hub = Hub(_FakeMarketAPI())  # type: ignore[arg-type]
        ser = series_of(BTC, "1m")
        feed = Feed(hub, ser["seriesId"], BTC, ser, None)
        await feed.open()
        # Wait until feed recovers on attempt 6 and receives all 5 bars.
        for _ in range(100):
            if len(feed.columns["time"]) == 5:
                break
            await asyncio.sleep(0.01)
        assert sub_calls >= 6
        assert len(feed.columns["time"]) == 5
        await feed.close()

    asyncio.run(main())


def test_feed_force_retry_refreshes_healthy_feed_and_throttles(monkeypatch):
    async def main():
        now = 1_700_000_000_000
        monkeypatch.setattr("modules.chart.backend.feeds.now_ms", lambda: now)
        sub_calls = 0

        class _IdleSub:
            def __init__(self):
                self._q: asyncio.Queue = asyncio.Queue()

            def __aiter__(self):
                return self

            async def __anext__(self):
                item = await self._q.get()
                if item is None:
                    raise StopAsyncIteration
                return item

            async def close(self):
                self._q.put_nowait(None)

        class _FakeMarketAPI:
            async def timezone(self, _cal):
                return "UTC"

            async def price_increment(self, _inst):
                return "0.01"

            async def subscribe(self, _inst, _ser, _warmup):
                nonlocal sub_calls
                sub_calls += 1
                sub = _IdleSub()
                rows = _synthetic_bars(3, 60_000)
                sub._q.put_nowait({
                    "type": "replace",
                    "page": {
                        "columns": _ns_columns(rows),
                        "fill": {"state": "complete", "problem": None},
                        "forming": None,
                        "hasMoreBefore": False,
                    },
                })
                sub._q.put_nowait({"type": "status", "state": "live", "problem": None, "since": str(now * 1_000_000)})
                return sub

        hub = Hub(_FakeMarketAPI())  # type: ignore[arg-type]
        ser = series_of(BTC, "1m")
        feed = Feed(hub, ser["seriesId"], BTC, ser, None)
        await feed.open()
        await feed.wait_ready()
        await asyncio.sleep(0.01)
        assert sub_calls == 1

        # Regular retry is a no-op in healthy live state.
        assert await feed.retry() is False
        assert sub_calls == 1

        # Force retry triggers active resubscribe, keeping bars on screen.
        assert await feed.retry(force=True) is True
        assert sub_calls == 2
        assert len(feed.columns["time"]) == 3

        # Immediate second force retry is throttled (< 3s).
        now += 1_000
        assert await feed.retry(force=True) is False
        assert sub_calls == 2

        # After 3s throttle window passes, force retry works again.
        now += 3_000
        assert await feed.retry(force=True) is True
        assert sub_calls == 3
        await feed.close()

    asyncio.run(main())


def test_replay_feed_preserves_orderflow_columns_and_footprint_alerts_safe_on_replay():
    async def main():
        rows = _synthetic_bars(6, 60_000)
        base = SimpleNamespace(
            key="s1",
            hub=None,
            instrument=BTC,
            series=series_of(BTC, "1m"),
            syminfo={"timezone": "UTC"},
            price_format={"precision": 2, "minMove": 0.01},
            columns={k: [r[k] for r in rows] for k in rows[0]},
            whole=asyncio.Event(),
            has_more_before=True,
            limit_reached=False,
        )
        base.whole.set()
        rf = ReplayFeed(base, rows[2]["time"])  # type: ignore[arg-type]
        assert rf.columns["buyVolume"] == [r["buyVolume"] for r in rows[:3]]
        assert rf.columns["sellVolume"] == [r["sellVolume"] for r in rows[:3]]
        assert rf.columns["delta"] == [r["delta"] for r in rows[:3]]
        assert rf.hub is None

        # FootprintAlertSession must never crash with AttributeError on ReplayFeed (even when hub is None).
        emitted: list[dict] = []
        session = FootprintAlertSession(rf, rf, {}, emitted.append)  # type: ignore[arg-type]
        await session.run()
        assert emitted and emitted[0]["op"] == "replace"
        assert emitted[0]["time"] == [r["time"] for r in rows[:3]]

    asyncio.run(main())


def test_cvd_fx_24_5_resets_at_17_00_new_york_and_ltf_prefers_read_series_with_replay_cutoff():
    # EST (winter, UTC-5): 21:59 UTC == 16:59 NY (day D), 22:00 UTC == 17:00 NY (day D+1).
    before_ny_close = int(datetime(2026, 1, 15, 21, 59, tzinfo=UTC).timestamp() * 1000)
    at_ny_close = int(datetime(2026, 1, 15, 22, 0, tzinfo=UTC).timestamp() * 1000)
    assert _session_key(before_ny_close, "UTC", "FX_24_5", "fx") == "2026-01-15"
    assert _session_key(at_ny_close, "UTC", "FX_24_5", "fx") == "2026-01-16"

    # EDT (summer, UTC-4): 20:59 UTC == 16:59 NY (day D), 21:00 UTC == 17:00 NY (day D+1).
    before_edt_close = int(datetime(2026, 7, 15, 20, 59, tzinfo=UTC).timestamp() * 1000)
    at_edt_close = int(datetime(2026, 7, 15, 21, 0, tzinfo=UTC).timestamp() * 1000)
    assert _session_key(before_edt_close, "UTC", "FX_24_5", "fx") == "2026-07-15"
    assert _session_key(at_edt_close, "UTC", "FX_24_5", "fx") == "2026-07-16"

    # Auto CVD uses read_series (bypassing read_data 18KB cap) and clamps to replay.at.
    async def main():
        start = 1_700_000_000_000
        h1_ms = 3_600_000
        m5_ms = 300_000
        h1_rows = _synthetic_bars(3, h1_ms, start)
        for r in h1_rows:
            r["buyVolume"] = None
            r["sellVolume"] = None
            r["delta"] = None

        seen_series_reqs: list[dict] = []

        class _Client:
            async def read_series(self, req: dict) -> dict:
                seen_series_reqs.append(req)
                # Return 12 sub-bars for hour 0 and 12 sub-bars for hour 1 (each +10 buy, 2 sell -> +8 delta)
                sub_rows = []
                for i in range(24):
                    t_open = start + i * m5_ms
                    sub_rows.append({
                        "time": t_open,
                        "closeTime": t_open + m5_ms,
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.0,
                        "close": 100.5,
                        "volume": 12.0,
                        "buyVolume": 10.0,
                        "sellVolume": 2.0,
                        "delta": 8.0,
                    })
                return {"columns": _ns_columns(sub_rows), "hasMoreBefore": False}

        fake_market = SimpleNamespace(
            client=_Client(),
            default_series=lambda inst, tf, **_kw: series_of(inst, tf),
        )
        fake_raw = SimpleNamespace(
            key="replay:h1",
            projected=False,
            replay=True,
            at=start + h1_ms - 1,  # cutoff at end of hour 0!
            hub=SimpleNamespace(market=fake_market),
            instrument=BTC,
            series=series_of(BTC, "1h"),
            syminfo={"timezone": "UTC"},
            columns={k: [r[k] for r in h1_rows[:1]] for k in h1_rows[0]},
            forming=None,
            listeners=[],
            ready=asyncio.Event(),
        )
        fake_raw.ready.set()
        fake_raw.raw = fake_raw

        messages: list[dict] = []
        inst = NativeInstance(None, ("k",), fake_raw, "delta", {"mode": "auto"})  # type: ignore[arg-type]
        inst.listeners.append(messages.append)
        inst.start()
        if inst._lower_tf_task is not None:
            await inst._lower_tf_task
        assert len(seen_series_reqs) == 1
        assert int(seen_series_reqs[0]["before"]) == (fake_raw.at + 1) * 1_000_000
        assert messages[-1]["values"]["delta"] == [96.0]  # 12 * 8.0 strictly from hour 0
        inst.close()

    asyncio.run(main())


def test_synthesize_developing_bar_never_leaks_future_close():
    start = 1_700_000_000_000
    m5 = 300_000
    m30 = 1_800_000
    # 6 five-minute bars inside one 30m bar; bar 5 spikes wildly to 9999 (future!).
    sub_rows = _synthetic_bars(6, m5, start, base_price=100.0)
    sub_rows[5]["high"] = 9999.0
    sub_rows[5]["close"] = 9999.0
    sub_all = {k: [r[k] for r in sub_rows] for k in sub_rows[0]}

    # Clock at end of bar 2 (15 minutes into the 30m bar)
    clock_ms = sub_rows[2]["closeTime"] - 1
    dev = synthesize_developing_bar(start, start + m30, clock_ms, sub_all)
    assert dev is not None
    assert dev["time"] == start
    assert dev["closeTime"] == clock_ms + 1
    assert dev["open"] == sub_rows[0]["open"]
    assert dev["close"] == sub_rows[2]["close"]
    assert dev["high"] == max(r["high"] for r in sub_rows[:3])
    assert dev["high"] < 9000.0
    assert dev["volume"] == sum(r["volume"] for r in sub_rows[:3])


def _push_replace(session, rows: list[dict], *, has_more_before: bool = False) -> None:
    """Push a replace page preserving each row's exact ``closeTime`` (FakeMarket.replace hardcodes +60s)."""
    session.queue.put_nowait({
        "type": "replace",
        "page": {
            "instrumentId": session.params["instrument"]["instrumentId"],
            "seriesId": session.params["series"]["seriesId"],
            "columns": {
                "time": [str(r["time"] * 1_000_000) for r in rows],
                "closeTime": [str(r["closeTime"] * 1_000_000) for r in rows],
                "open": [repr(r["open"]) for r in rows],
                "high": [repr(r["high"]) for r in rows],
                "low": [repr(r["low"]) for r in rows],
                "close": [repr(r["close"]) for r in rows],
                "volume": [repr(r["volume"]) for r in rows],
            },
            "forming": None,
            "range": None,
            "gaps": [],
            "hasMoreBefore": has_more_before,
            "nextBefore": None,
            "source": None,
            "fill": {"state": "done", "problem": None},
            "revision": 1,
        },
    })


async def _wait_session(market: FakeMarket, instrument_id: str, timeframe: str):
    for _ in range(500):
        found = [
            s for s in market.sessions
            if not s.closed
            and s.params["instrument"]["instrumentId"] == instrument_id
            and s.params["series"].get("timeframe") == timeframe
        ]
        if found:
            return found[-1]
        await asyncio.sleep(0.01)
    raise AssertionError(f"No open session for {instrument_id} {timeframe}")


def test_layout_synced_replay_and_timeframe_switch_and_zero_future_leaks(tmp_path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        # Create 5m chart and 30m chart on same instrument (BTC), plus remove default volume indicator to keep test fast (no Pine worker).
        c5_state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="5m"))
        c30_state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="30m"))
        c5, c30 = c5_state["chartId"], c30_state["chartId"]
        await app.commit("w1", commit(c5, 1, {"type": "indicator.delete", "id": "volume"}))
        await app.commit("w1", commit(c30, 1, {"type": "indicator.delete", "id": "volume"}))

        r5 = Reader(await app.chart_stream("w1", c5))
        r30 = Reader(await app.chart_stream("w1", c30))
        # WS connect/reconnect immediately sends initial replay: false right after document!
        d5 = await r5.until(lambda item: True)
        rep5_init = await r5.until(lambda item: True)
        assert d5["type"] == "document"
        assert rep5_init == {"type": "replay", "active": False, "at": None, "end": False}
        await r30.until(lambda item: item["type"] == "replay")

        start = 1_700_000_400_000  # aligned cleanly to 30m boundary
        start -= start % 1_800_000
        rows_5m = _synthetic_bars(36, 300_000, start, base_price=100.0)
        # Make 30m bar #3 (covering 5m bars 18..23) close at 9999 in the final 5m bar to catch any future leak!
        rows_5m[23]["close"] = 9999.0
        rows_5m[23]["high"] = 9999.0
        rows_30m = []
        for idx in range(6):
            chunk = rows_5m[idx * 6:(idx + 1) * 6]
            rows_30m.append({
                "time": chunk[0]["time"],
                "closeTime": chunk[-1]["closeTime"],
                "open": chunk[0]["open"],
                "high": max(r["high"] for r in chunk),
                "low": min(r["low"] for r in chunk),
                "close": chunk[-1]["close"],
                "volume": sum(r["volume"] for r in chunk),
            })

        s5 = await _wait_session(market, BTC["instrumentId"], "5m")
        s30 = await _wait_session(market, BTC["instrumentId"], "30m")
        _push_replace(s5, rows_5m)
        _push_replace(s30, rows_30m)
        await r5.until(lambda item: item["type"] == "bars" and item["op"] == "replace")
        await r30.until(lambda item: item["type"] == "bars" and item["op"] == "replace")

        # Start synced replay at 5m bar #19 (inside 30m bar #3, 10 minutes in — 30m bar #3 has NOT closed yet!).
        await app.start_replay("w1", ReplayStart(chartId=c5, at=rows_5m[19]["time"], syncChartIds=[c30]))
        b5 = await r5.until(lambda item: item["type"] == "bars" and item["replay"])
        assert len(b5["time"]) == 20
        b30 = await r30.until(lambda item: item["type"] == "bars" and item["replay"])
        # Only 30m bars 0, 1, 2 are closed (bar #3 is developing!).
        assert len(b30["time"]) == 3
        u30 = await r30.until(lambda item: item["type"] == "update" and item["replay"])
        assert u30["bar"]["time"] == rows_30m[3]["time"]
        assert u30["bar"]["close"] == rows_5m[19]["close"]
        assert u30["bar"]["high"] < 9000.0  # ZERO future leak from 5m bar #23!

        # Live status must be suppressed during replay.
        s5.status("live")
        await asyncio.sleep(0.01)
        assert not any(
            item["type"] == "status"
            for item in r5.items[r5.items.index(b5):]
        )

        # Step 5m forward 4 bars -> completes 5m bar #23 -> closes 30m bar #3!
        await app.step_replay("w1", ReplayStep(chartId=c5, bars=4, syncChartIds=[c30]))
        app30 = await r30.until(lambda item: item["type"] == "bars" and item["op"] == "append" and item["replay"])
        assert app30["time"] == [rows_30m[3]["time"]]
        assert app30["close"] == [9999.0]

        # Timeframe switch on c30 (30m -> 5m, same instrument) KEEPS replay active at the same position!
        await app.commit("w1", commit(c30, 2, {"type": "selection.set", "timeframe": "5m"}))
        switched_bars = await r30.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
        assert switched_bars["time"][-1] == rows_5m[23]["time"]
        switched_rep = await r30.until(lambda item: item["type"] == "replay" and item["active"])
        assert switched_rep["active"] is True

        # Symbol switch on c30 (BTC -> ETH) ENDS replay.
        await app.commit("w1", commit(c30, 3, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        ended_rep = await r30.until(lambda item: item["type"] == "replay" and not item["active"])
        assert ended_rep == {"type": "replay", "active": False, "at": None, "end": False}

        # Stopping replay on c5 stops replay and restores live status.
        await app.stop_replay("w1", ReplayStop(chartId=c5, syncChartIds=[c30]))
        assert await r5.until(lambda item: item["type"] == "replay" and not item["active"])
        restored_status = await r5.until(lambda item: item["type"] == "status")
        assert restored_status["state"] == "live"

        await app.close()

    asyncio.run(main())


def test_comparison_no_future_leak_and_vrvp_view_clamped_and_replay_backfill(tmp_path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        c_state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="5m"))
        cid = c_state["chartId"]
        await app.commit("w1", commit(cid, 1, {"type": "indicator.delete", "id": "volume"}))
        await app.commit("w1", commit(cid, 2, {"type": "comparison.add", "id": "cmp1", "instrumentId": ETH["instrumentId"]}))

        reader = Reader(await app.chart_stream("w1", cid))
        await reader.until(lambda item: item["type"] == "replay")

        start = 1_700_000_400_000
        start -= start % 1_800_000
        rows_btc = _synthetic_bars(12, 300_000, start, base_price=100.0)
        # Comparison ETH has a bar spanning [start, start + 30m) closing at 8888 (not closed yet at 5m bar #2!).
        rows_eth = [
            {"time": start - 1_800_000, "closeTime": start, "open": 50.0, "high": 51.0, "low": 49.0, "close": 50.5, "volume": 10.0},
            {"time": start, "closeTime": start + 1_800_000, "open": 50.5, "high": 9000.0, "low": 50.0, "close": 8888.0, "volume": 100.0},
        ]
        s_btc = await _wait_session(market, BTC["instrumentId"], "5m")
        s_eth = await _wait_session(market, ETH["instrumentId"], "5m")
        _push_replace(s_btc, rows_btc, has_more_before=True)
        _push_replace(s_eth, rows_eth)
        await reader.until(lambda item: item["type"] == "comparison" and item["comparisonId"] == "cmp1")

        # Set a future visible range before entering replay (simulates VRVP first-frame future viewport).
        flow = app.flow("w1", cid)
        flow.set_view({"left": rows_btc[0]["time"], "right": rows_btc[-1]["time"]})

        await app.start_replay("w1", ReplayStart(chartId=cid, at=rows_btc[2]["time"]))
        cmp_rep = await reader.until(
            lambda item: item["type"] == "comparison" and item["comparisonId"] == "cmp1" and len(item["time"]) == 3
        )
        # At 5m bar #2 (inside [start, start+30m)), ETH's unclosed 30m bar (8888) MUST NOT leak; must show prior closed bar 50.5!
        assert cmp_rep["value"] == [50.5, 50.5, 50.5]

        # IndicatorBinding._effective_view clamps right bound to replay's last revealed bar.
        from modules.chart.backend.flows import IndicatorBinding
        dummy_binding = IndicatorBinding(flow, "vrvp", {"source": "builtin", "id": "vrvp"}, {}, replay=True)
        clamped = dummy_binding._effective_view(flow.replay.feed)
        assert clamped["right"] == rows_btc[2]["time"]

        # Backfill during replay prepends older bars into ReplayFeed without exiting replay!
        older_btc = _synthetic_bars(4, 300_000, start - 4 * 300_000, base_price=90.0)
        market.histories[BTC["instrumentId"]] = older_btc + rows_btc
        backfill_task = asyncio.create_task(app.backfill("w1", Backfill(chartId=cid, bars=4)))
        # Switching to private extended feed opens a new Market session: feed it the current window.
        for _ in range(200):
            ext_sessions = [
                s for s in market.sessions
                if not s.closed and s is not s_btc and s.params["instrument"]["instrumentId"] == BTC["instrumentId"]
            ]
            if ext_sessions:
                _push_replace(ext_sessions[-1], rows_btc, has_more_before=True)
                break
            await asyncio.sleep(0.01)
        res = await backfill_task
        assert res["loaded"] == 4
        assert flow.replay is not None
        assert len(flow.replay.raw.columns["time"]) == 7
        assert flow.replay.raw.columns["time"][0] == older_btc[0]["time"]
        assert flow.replay.raw.columns["time"][-1] == rows_btc[2]["time"]

        await app.close()

    asyncio.run(main())


def test_pine_engine_does_not_restart_replay_on_live_secondary_and_feed_backfill_clamps(tmp_path):
    async def main():
        engine = PineEngine(tmp_path / "logs")
        engine.feeds["live:1"] = {"replay": False}
        engine.feeds["replay:1"] = {"replay": True}

        sent: list[dict] = []
        started: list[str] = []

        live_inst = Instance("i-live", "live:1", SimpleNamespace(digest="d", path=tmp_path), {}, {})
        live_inst.needs.add(("BTC", "1h"))
        replay_inst = Instance("i-replay", "replay:1", SimpleNamespace(digest="d", path=tmp_path), {}, {})
        replay_inst.needs.add(("BTC", "1h"))

        fake_worker = SimpleNamespace(
            state=lambda: ("ok", None),
            secondaries={("BTC", "1h")},
            instances={"i-live": live_inst, "i-replay": replay_inst},
            active=None,
            process=SimpleNamespace(send=sent.append),
            start=lambda inst: started.append(inst.id),
            close=lambda: asyncio.sleep(0),
        )
        engine.workers["w"] = fake_worker  # type: ignore[assignment]
        rows = _synthetic_bars(5, 3_600_000)
        cols = {k: [r[k] for r in rows] for k in ("time", "closeTime", "open", "high", "low", "close", "volume")}
        engine.set_secondary(("BTC", "1h"), cols, None)
        await engine.secondaries[("BTC", "1h")]["writing"]

        stop_ids = [msg["id"] for msg in sent if msg.get("op") == "stop"]
        assert stop_ids == ["i-live"]
        assert started == ["i-live"]
        assert "i-replay" not in stop_ids and "i-replay" not in started
        await engine.close()

        # TalyxFeed.backfill_closed_bars clamps strictly to history_through in replay mode.
        try:
            from modules.chart.backend.pine.feed import TalyxFeed, TalyxFeedConfig

            cfg = TalyxFeedConfig(directory=str(tmp_path), history_through=2000, replay=True)
            tfeed = TalyxFeed(symbol="BINANCE:BTC/USDT", timeframe="1m", config=cfg)
            tfeed.read = lambda: None  # type: ignore[method-assign]
            tfeed.closed = [
                ["c", 1000, 1500, 10, 11, 9, 10.5, 5],
                ["c", 1500, 2000, 10.5, 12, 10, 11.5, 6],
                ["c", 2000, 2500, 11.5, 99, 11, 99.0, 999],  # closes AFTER history_through=2000!
            ]
            got = await tfeed.backfill_closed_bars("BINANCE:BTC/USDT", "1m", 1000)
            assert [c.timestamp for c in got] == [1500]
        finally:
            sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "PyneImportHook"]

    asyncio.run(main())


def test_global_watchlists_single_stream_and_cross_workspace_and_closed_workspace_reconcile(tmp_path):
    async def main():
        wl_id = "wl-global-1"
        wl_record = {
            "id": wl_id,
            "name": "Global List",
            "revision": 1,
            "sections": [{"id": "s1", "name": "", "members": [{"instrument": BTC}]}],
        }
        wl_queues: list[asyncio.Queue] = []

        class _GlobalWatchlistMarket(FakeMarket):
            def __init__(self):
                super().__init__()
                self.watchlist_sub_count = 0
                self.live_watchlists = {wl_id: wl_record}

            async def subscribe(self, stream_name: str, params: dict, workspace: str | None = None):
                if stream_name == "market.watchlists":
                    self.watchlist_sub_count += 1
                    q: asyncio.Queue = asyncio.Queue()
                    wl_queues.append(q)
                    q.put_nowait({"type": "snapshot", "watchlists": list(self.live_watchlists.values())})

                    class _Sub:
                        def __aiter__(self):
                            return self

                        async def __anext__(self):
                            item = await q.get()
                            if item is None:
                                raise StopAsyncIteration
                            return item

                        async def close(self):
                            q.put_nowait(None)

                    return _Sub()
                return await super().subscribe(stream_name, params)

            async def call(self, action: str, payload: dict, workspace: str | None = None):
                if action == "market.read_watchlist":
                    wl = self.live_watchlists.get(payload["watchlistId"])
                    if wl is None:
                        raise ContractError("not_found", "No watchlist")
                    return {
                        "watchlist": {"id": wl["id"], "name": wl["name"], "revision": wl["revision"], "sections": [{"id": "s1", "name": ""}]},
                        "members": [{"sectionId": "s1", "section": "", "instrument": BTC}],
                        "nextCursor": None,
                    }
                return await super().call(action, payload)

        market = _GlobalWatchlistMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        app.workspace_opened("w1")
        app.workspace_opened("w2")
        app.workspace_opened("w3")
        await asyncio.sleep(0.05)

        # Single global market.watchlists subscription across all 3 workspaces!
        assert market.watchlist_sub_count == 1

        spec = {
            "target": {"kind": "watchlist", "watchlistId": wl_id, "timeframe": "1m"},
            "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 999999}}],
            "frequency": "once",
            "expiresAt": None,
            "message": "hit",
            "name": "wl-alert",
            "channels": {"toast": True, "sound": False, "mobile": False},
        }
        a1 = await app.alerts.create("w1", spec)
        a2 = await app.alerts.create("w2", spec)
        a3 = await app.alerts.create("w3", spec)

        # Close w3 BEFORE the global watchlist is deleted.
        app.workspace_closed("w3")

        # Delete the global watchlist -> emits watchlist_removed on the single global stream.
        market.live_watchlists.pop(wl_id, None)
        wl_queues[0].put_nowait({"type": "watchlist_removed", "id": wl_id})
        await asyncio.sleep(0.05)

        # Both open workspaces (w1 and w2) pause their alerts with watchlist_deleted!
        assert app.alerts.get("w1", a1["id"])["state"] == "paused"
        assert app.alerts.get("w1", a1["id"])["reason"]["code"] == "watchlist_deleted"
        assert app.alerts.get("w2", a2["id"])["state"] == "paused"
        assert app.alerts.get("w2", a2["id"])["reason"]["code"] == "watchlist_deleted"

        # Reopen w3 -> reconciles against global snapshot and pauses its alert with watchlist_deleted!
        app.alerts.workspace_opened("w3")
        assert app.alerts.get("w3", a3["id"])["state"] == "paused"
        assert app.alerts.get("w3", a3["id"])["reason"]["code"] == "watchlist_deleted"

        await app.close()

    asyncio.run(main())


def test_developer_chart_sync_optional_degrade_and_folder_indicator_authoring(tmp_path):
    async def main():
        # 1. Missing Developer module (unknown_capability) degrades silently without raising.
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        chart_entry._developer_watch_names.clear()

        class _NoDevCtx:
            async def subscribe(self, name: str):
                raise ContractError("unknown_capability", f"no {name}")

        await chart_entry._subscribe_developer_events(_NoDevCtx(), app)  # type: ignore[arg-type]
        assert not chart_entry._developer_watch_names

        # 2. When Developer is present, saving a user indicator triggers notify_indicators_changed;
        #    unrelated document saves (indicator dir unchanged) do NOT spam catalog refreshes.
        queues: dict[str, asyncio.Queue] = {}

        class _DevCtx:
            async def subscribe(self, name: str):
                q: asyncio.Queue = asyncio.Queue()
                queues[name] = q

                class _Sub:
                    def __init__(self, stream_name: str):
                        self.name = stream_name

                    def __aiter__(self):
                        return self

                    async def __anext__(self):
                        item = await q.get()
                        if item is None:
                            raise StopAsyncIteration
                        return item

                    async def close(self):
                        q.put_nowait(None)

                return _Sub(name)

        reloads: list[str] = []
        orig_notify = app.notify_indicators_changed

        def spy_notify():
            reloads.append("reloaded")
            orig_notify()

        app.notify_indicators_changed = spy_notify  # type: ignore[method-assign]
        await chart_entry._subscribe_developer_events(_DevCtx(), app)  # type: ignore[arg-type]

        # Unrelated save outside user_indicators -> no reload.
        queues["developer.document_changed"].put_nowait({"documentId": "d1", "version": 2, "kind": "saved", "origin": "user", "externalState": "present"})
        await asyncio.sleep(0.15)
        assert reloads == []

        # Create a folder-based indicator (<name>/main.py) and fire Developer event -> triggers reload!
        folder_ind = tmp_path / "indicators" / "my_folder_ind"
        folder_ind.mkdir(parents=True)
        main_py = folder_ind / "main.py"
        main_py.write_text('"""@pyne"""\n', encoding="utf-8")
        queues["developer.document_changed"].put_nowait({"documentId": "d2", "version": 1, "kind": "saved", "origin": "user", "externalState": "present"})
        await asyncio.sleep(0.15)
        assert len(reloads) == 1

        # 3. authoring.invoke discovers folder-based indicator <name>/main.py.
        call = SimpleNamespace(
            process=SimpleNamespace(
                ctx=SimpleNamespace(
                    platform=SimpleNamespace(
                        storage=lambda: asyncio.sleep(0, result={"userDir": str(tmp_path)}),
                    )
                )
            )
        )
        opened = await authoring.invoke({"capability": "entry", "command": "open", "target": {"entryId": "indicator_script"}}, call)
        assert opened["openTarget"]["objectId"] == "file:" + main_py.resolve().as_uri()

        await app.close()
        chart_entry._developer_watch_names.clear()

    asyncio.run(main())


def test_replay_rapid_tf_switch_coalesced_roundtrip_sub_source_and_comparison_add(tmp_path):
    """Verify: (1) _pick_sub_source requires matching series attributes; (2) stream sends replay active before initial
    forming update; (3) rapid superseded TF switches & coalesced A->B->A preserve replay while instrument round-trip ends it;
    (4) comparison added during replay populates via on_replaced without leaking future bars; (5) read_chart agrees."""

    async def main():
        # 1. _pick_sub_source series attributes isolation
        doc_split = SimpleNamespace(
            instrument={"instrumentId": BTC["instrumentId"]},
            series={"timeframe": "30m", "adjustment": "split", "sessionScope": "regular", "priceBasis": "last", "importId": None},
        )
        raw_mismatched = SimpleNamespace(
            instrument={"instrumentId": BTC["instrumentId"]},
            series={"timeframe": "5m", "adjustment": "raw", "sessionScope": "regular", "priceBasis": "last", "importId": None},
        )
        raw_matched = SimpleNamespace(
            instrument={"instrumentId": BTC["instrumentId"]},
            series={"timeframe": "5m", "adjustment": "split", "sessionScope": "regular", "priceBasis": "last", "importId": None},
        )
        target_flow = SimpleNamespace(document=doc_split, latest_document=None)
        assert ChartApp._pick_sub_source(target_flow, [raw_mismatched]) is None  # type: ignore[arg-type]
        assert ChartApp._pick_sub_source(target_flow, [raw_mismatched, raw_matched]) is raw_matched  # type: ignore[arg-type]

        class _SlowAcquireMarket(FakeMarket):
            def __init__(self):
                super().__init__()
                self.delay_next_tf: dict[str, asyncio.Event] = {}

            async def subscribe(self, name, params=None, *, workspace=None, cursor=None):
                if name == "market.session" and isinstance(params, dict):
                    tf = (params.get("series") or {}).get("timeframe")
                    gate = self.delay_next_tf.pop(tf, None) if tf else None
                    if gate is not None:
                        await gate.wait()
                return await super().subscribe(name, params, workspace=workspace, cursor=cursor)

        market = _SlowAcquireMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        c5_state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="5m"))
        c30_state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="30m"))
        c5, c30 = c5_state["chartId"], c30_state["chartId"]
        await app.commit("w1", commit(c5, 1, {"type": "indicator.delete", "id": "volume"}))
        await app.commit("w1", commit(c30, 1, {"type": "indicator.delete", "id": "volume"}))

        r5 = Reader(await app.chart_stream("w1", c5))
        r30 = Reader(await app.chart_stream("w1", c30))
        await r5.until(lambda item: item["type"] == "replay")
        await r30.until(lambda item: item["type"] == "replay")

        start = 1_700_000_400_000
        start -= start % 1_800_000
        rows_5m = _synthetic_bars(24, 300_000, start, base_price=100.0)
        rows_30m = []
        for idx in range(4):
            chunk = rows_5m[idx * 6:(idx + 1) * 6]
            rows_30m.append({
                "time": chunk[0]["time"],
                "closeTime": chunk[-1]["closeTime"],
                "open": chunk[0]["open"],
                "high": max(r["high"] for r in chunk),
                "low": min(r["low"] for r in chunk),
                "close": chunk[-1]["close"],
                "volume": sum(r["volume"] for r in chunk),
            })
        s5 = await _wait_session(market, BTC["instrumentId"], "5m")
        s30 = await _wait_session(market, BTC["instrumentId"], "30m")
        _push_replace(s5, rows_5m)
        _push_replace(s30, rows_30m)
        await r5.until(lambda item: item["type"] == "bars" and item["op"] == "replace")
        await r30.until(lambda item: item["type"] == "bars" and item["op"] == "replace")

        # 2. start_replay emits bars(replay) -> replay(active) -> update(replay) in exact order for store.ts
        await app.start_replay("w1", ReplayStart(chartId=c5, at=rows_5m[14]["time"], syncChartIds=[c30]))
        u30 = await r30.until(lambda item: item["type"] == "update" and item["replay"])
        assert [it["type"] for it in r30.items[-3:]] == ["bars", "replay", "update"]
        assert r30.items[-2]["active"] is True
        assert u30["bar"]["time"] == rows_30m[2]["time"]

        # Verify read_chart view=one matches replay_item forming timestamp & end=False
        view_one = await actions.read_chart(app, {"view": "one", "chartId": c30}, SimpleNamespace(workspace_id="w1"))
        assert view_one["replay"]["active"] is True
        assert view_one["replay"]["end"] is False
        assert view_one["replay"]["at"] is not None

        # 3. Comparison added WHILE replay is active waits for async replace and populates up to replay.at only
        await app.commit("w1", commit(c5, 2, {"type": "comparison.add", "id": "cmp-late", "instrumentId": ETH["instrumentId"]}))
        eth_rows = [
            {"time": start - 300_000, "closeTime": start, "open": 40.0, "high": 41.0, "low": 39.0, "close": 40.5, "volume": 5.0},
            *_synthetic_bars(24, 300_000, start, base_price=50.0),
        ]
        eth_rows[-1]["close"] = 9999.0  # future close past replay!
        s_eth = await _wait_session(market, ETH["instrumentId"], "5m")
        _push_replace(s_eth, eth_rows)
        cmp_msg = await r5.until(
            lambda item: item["type"] == "comparison" and item["comparisonId"] == "cmp-late" and any(v is not None for v in item["value"])
        )
        assert len(cmp_msg["time"]) == 15
        assert cmp_msg["value"][-1] == eth_rows[15]["close"]
        assert 9999.0 not in cmp_msg["value"]

        # 4. Rapid superseded timeframe switch: 30m -> (slow 15m superseded by 5m) stays in replay on 5m!
        gate_15 = asyncio.Event()
        market.delay_next_tf["15m"] = gate_15
        await app.commit("w1", commit(c30, 2, {"type": "selection.set", "timeframe": "15m"}))
        await asyncio.sleep(0.02)
        await app.commit("w1", commit(c30, 3, {"type": "selection.set", "timeframe": "5m"}))
        gate_15.set()
        switched_bars = await r30.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
        assert switched_bars["time"][-1] == rows_5m[14]["time"]
        assert (await r30.until(lambda item: item["type"] == "replay" and item["active"]))["active"] is True

        # 5. Coalesced A -> B -> A same-instrument switch (5m -> 15m -> 5m back-to-back) preserves replay!
        await app.commit("w1", commit(c30, 4, {"type": "selection.set", "timeframe": "15m"}))
        await app.commit("w1", commit(c30, 5, {"type": "selection.set", "timeframe": "5m"}))
        aba_bars = await r30.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
        assert aba_bars["time"][-1] == rows_5m[14]["time"]
        assert (await r30.until(lambda item: item["type"] == "replay" and item["active"]))["active"] is True

        # 6. Coalesced BTC -> ETH -> BTC round-trip ends replay cleanly
        await app.commit("w1", commit(c30, 6, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        await app.commit("w1", commit(c30, 7, {"type": "selection.set", "instrumentId": BTC["instrumentId"]}))
        ended = await r30.until(lambda item: item["type"] == "replay" and not item["active"])
        assert ended == {"type": "replay", "active": False, "at": None, "end": False}

        await app.close()

    asyncio.run(main())


def test_footprint_alert_session_replay_never_leaks_developing_bar():
    """When HTF ReplayFeed has empty closed bars (bar #0 still developing), FootprintAlertSession must never leak bar #0."""

    async def main():
        t0 = 1_700_000_000_000
        m30 = 1_800_000
        client = SimpleNamespace(
            read_footprint=lambda _req: asyncio.sleep(
                0,
                result={
                    "bars": [
                        {
                            "time": str(t0 * 1_000_000),
                            "open": 100.0, "high": 120.0, "low": 90.0, "close": 115.0,
                            "volume": 900.0, "buyVolume": 700.0, "sellVolume": 200.0, "delta": 500.0,
                            "poc": 112.0, "sideKind": "exchange",
                            "buyImbalanceRuns": [{"fromPrice": 105.0, "toPrice": 115.0, "count": 4}],
                            "sellImbalanceRuns": [],
                        }
                    ]
                },
            )
        )
        fake_raw = SimpleNamespace(
            key="replay:htf-0",
            replay=True,
            at=t0 + 600_000,  # 10m inside bar [t0, t0 + 30m)
            hub=SimpleNamespace(market=SimpleNamespace(client=client)),
            instrument=BTC,
            series=series_of(BTC, "30m"),
            all={"time": [t0], "closeTime": [t0 + m30]},
            columns={"time": [], "closeTime": []},  # zero closed bars revealed yet!
            listeners=[],
            ready=asyncio.Event(),
        )
        fake_raw.ready.set()
        emitted: list[dict] = []
        session = FootprintAlertSession(fake_raw, fake_raw, {}, emitted.append)  # type: ignore[arg-type]
        await session.run()
        assert len(emitted) == 1
        assert emitted[0]["op"] == "replace"
        # Must emit empty times — NEVER leak unclosed developing bar t0!
        assert emitted[0]["time"] == []
        assert emitted[0]["values"]["delta"] == []
        assert session.bars_by_time == {}

        # Once bar t0 closes and replay_append runs, bar t0 is revealed cleanly.
        session.replay_append([t0])
        assert emitted[-1]["op"] == "append"
        assert emitted[-1]["time"] == [t0]
        assert emitted[-1]["values"]["delta"] == [500.0]

    asyncio.run(main())
