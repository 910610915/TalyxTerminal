"""Bar replay: the window up to a chosen bar, then bar by bar; the
replay's own indicator instances step to what a whole computation gives; live bars stay off the
stream until the replay stops, then the live state comes back."""
import asyncio
from datetime import UTC, datetime

import pytest
from talyx_sdk import ContractError

from modules.chart.backend.app import ChartApp
from modules.chart.backend.wire import ChartCreate, ChartTarget, ReplayStart, ReplayStep
from tests.unit.chart.fake_market import BTC, FakeMarket
from tests.unit.chart.test_chart_feedback_batch import MultiTfMarket, _make_tf_bars
from tests.unit.chart.test_chart_flow import Reader, commit
from tests.unit.chart.test_pine_engine import bars
from vocabulary.identity import instrument_id

pytestmark = pytest.mark.slow


def test_replay_steps_bars_and_its_own_indicators_and_stopping_brings_the_live_chart_back(tmp_path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
        reader = Reader(await app.chart_stream("w1", chart_id))
        await reader.until(lambda item: item["type"] == "document")
        rows = bars(1100, 5)
        session = await market.session(BTC["instrumentId"])
        session.replace(rows[:1000])
        live_bars = await reader.until(lambda item: item["type"] == "bars")
        await app.commit("w1", commit(chart_id, 1, {"type": "indicator.add", "value": {
            "id": "rsi", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "pane-rsi"}}))
        live_rsi = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
        assert live_rsi["replay"] is False and len(live_rsi["time"]) == 1000

        await app.start_replay("w1", ReplayStart(chartId=chart_id, at=rows[799]["time"]))
        replay_bars = await reader.until(lambda item: item["type"] == "bars")
        assert replay_bars["replay"] and replay_bars["op"] == "replace" and replay_bars["time"] == live_bars["time"][:800]
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": True, "at": rows[799]["time"], "end": False}
        replay_rsi = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
        assert replay_rsi["replay"] and replay_rsi["time"] == live_bars["time"][:800]
        assert replay_rsi["values"]["rsi"] == live_rsi["values"]["rsi"][:800]

        # Live bars keep coming from Market, but not onto the stream.
        session.append([rows[1000]])
        session.update(rows[1001])
        await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=3))
        stepped = await reader.until(lambda item: item["type"] == "bars")
        assert stepped["replay"] and stepped["op"] == "append" and stepped["time"] == live_bars["time"][800:803]
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": True, "at": rows[802]["time"], "end": False}
        appended = []
        while len(appended) < 3:
            item = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
            assert item["replay"] and item["op"] == "append"
            appended += item["values"]["rsi"]
        assert appended == live_rsi["values"]["rsi"][800:803]  # stepped equals the whole computation
        assert not [item for item in reader.items if item["type"] in ("bars", "update", "indicator")
                    and not item.get("replay", False) and reader.items.index(item) > reader.items.index(replay_bars)]

        await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=1000))  # past the copied window's end
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": True, "at": rows[999]["time"], "end": True}
        await app.stop_replay("w1", ChartTarget(chartId=chart_id))
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": False, "at": None, "end": False}
        back = await reader.until(lambda item: item["type"] == "bars" and not item["replay"])
        assert not back["replay"] and back["time"][-1] == rows[1000]["time"]
        assert (await reader.until(lambda item: item["type"] == "update"))["bar"]["time"] == rows[1001]["time"]
        rsi = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
        assert not rsi["replay"] and rsi["op"] == "replace"
        if rsi["time"][-1] != rows[1000]["time"]:  # the live instance was still computing the appended bar
            later = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi" and item["op"] == "append")
            assert not later["replay"] and later["time"] == [rows[1000]["time"]]
        await app.close()
    asyncio.run(main())


def test_heikin_ashi_replay_projects_bar_by_bar_like_the_whole_window(tmp_path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
        reader = Reader(await app.chart_stream("w1", chart_id))
        await reader.until(lambda item: item["type"] == "document")
        session = await market.session(BTC["instrumentId"])
        session.replace(bars(600, 6))
        await reader.until(lambda item: item["type"] == "bars")
        await app.commit("w1", commit(chart_id, 1, {"type": "chart_type.set", "chartType": "heikin_ashi"}))
        whole = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace")
        await app.start_replay("w1", ReplayStart(chartId=chart_id, at=whole["time"][399]))
        replay = await reader.until(lambda item: item["type"] == "bars" and item["replay"])
        assert replay["time"] == whole["time"][:400]
        columns = {name: list(replay[name]) for name in ("time", "open", "high", "low", "close")}
        for _ in range(20):
            await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=1))
            splice = await reader.until(lambda item: item["type"] == "bars" and item["replay"] and item["op"] == "splice")
            for name in columns:
                columns[name][splice["start"]:] = splice[name]
        for name in columns:
            assert columns[name] == whole[name][:420], name
        # Switching chart type on the same instrument keeps replay active at the same position.
        await app.commit("w1", commit(chart_id, 2, {"type": "chart_type.set", "chartType": "candles"}))
        kept_bars = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
        assert kept_bars["time"][-1] == whole["time"][419]
        kept_replay = await reader.until(lambda item: item["type"] == "replay" and item["active"])
        assert kept_replay == {"type": "replay", "active": True, "at": whole["time"][419], "end": False}
        await app.close()
    asyncio.run(main())


def test_recutting_replay_to_earlier_bar_never_emits_live_bars_or_stops_replay(tmp_path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
        reader = Reader(await app.chart_stream("w1", chart_id))
        await reader.until(lambda item: item["type"] == "document")
        rows = bars(1100, 5)
        session = await market.session(BTC["instrumentId"])
        session.replace(rows[:1000])
        live_bars = await reader.until(lambda item: item["type"] == "bars")
        await app.commit("w1", commit(chart_id, 1, {"type": "indicator.add", "value": {
            "id": "rsi", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "pane-rsi"}}))
        live_rsi = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
        assert live_rsi["replay"] is False and len(live_rsi["time"]) == 1000

        # Start replay at bar 799 (800 bars shown).
        await app.start_replay("w1", ReplayStart(chartId=chart_id, at=rows[799]["time"]))
        first_bars = await reader.until(lambda item: item["type"] == "bars")
        assert first_bars["replay"] and first_bars["op"] == "replace" and first_bars["time"] == live_bars["time"][:800]
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": True, "at": rows[799]["time"], "end": False}
        first_rsi = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
        assert first_rsi["replay"] and first_rsi["time"] == live_bars["time"][:800]
        assert first_rsi["values"]["rsi"] == live_rsi["values"]["rsi"][:800]
        replay_start_idx = reader.items.index(first_bars)

        # Live market updates keep arriving while replaying.
        session.append([rows[1000]])
        session.update(rows[1001])
        await session.drained()

        # Re-cut directly to an earlier bar (599 -> 600 bars shown) while already replaying.
        await app.start_replay("w1", ReplayStart(chartId=chart_id, at=rows[599]["time"]))
        recut_bars = await reader.until(lambda item: item["type"] == "bars")
        assert recut_bars["replay"] and recut_bars["op"] == "replace" and recut_bars["time"] == live_bars["time"][:600]
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": True, "at": rows[599]["time"], "end": False}
        recut_rsi = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
        assert recut_rsi["replay"] and recut_rsi["op"] == "replace" and recut_rsi["time"] == live_bars["time"][:600]
        assert recut_rsi["values"]["rsi"] == live_rsi["values"]["rsi"][:600]

        # More live updates arrive; stepping forward after re-cut stays strictly in replay.
        session.append([rows[1001]])
        session.update(rows[1002])
        await session.drained()
        await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=2))
        stepped_bars = await reader.until(lambda item: item["type"] == "bars")
        assert stepped_bars["replay"] and stepped_bars["op"] == "append" and stepped_bars["time"] == live_bars["time"][600:602]
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": True, "at": rows[601]["time"], "end": False}
        stepped_rsi = []
        while len(stepped_rsi) < 2:
            item = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
            assert item["replay"] and item["op"] == "append"
            stepped_rsi += item["values"]["rsi"]
        assert stepped_rsi == live_rsi["values"]["rsi"][600:602]

        # During the entire replay + re-cut + step window, zero replay-inactive and zero live items were emitted.
        during_replay = reader.items[replay_start_idx:]
        assert not [item for item in during_replay if item["type"] == "replay" and not item["active"]]
        assert not [
            item for item in during_replay
            if item["type"] in ("bars", "update", "indicator") and not item.get("replay", False)
        ]

        # Explicit stop_replay cleanly restores live bars, forming update, and live indicator.
        await app.stop_replay("w1", ChartTarget(chartId=chart_id))
        assert await reader.until(lambda item: item["type"] == "replay") == {
            "type": "replay", "active": False, "at": None, "end": False}
        back_bars = await reader.until(lambda item: item["type"] == "bars" and not item["replay"])
        assert not back_bars["replay"] and back_bars["time"][-1] == rows[1001]["time"]
        back_update = await reader.until(lambda item: item["type"] == "update")
        assert not back_update["replay"] and back_update["bar"]["time"] == rows[1002]["time"]
        back_rsi = await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")
        assert not back_rsi["replay"] and back_rsi["op"] == "replace"
        seen_last = back_rsi["time"][-1]
        while seen_last < rows[1001]["time"]:
            later = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi" and item["op"] == "append"
            )
            assert not later["replay"]
            seen_last = later["time"][-1]
        assert seen_last == rows[1001]["time"]
        await app.close()
    asyncio.run(main())


def test_stop_replay_after_deep_history_jump_stays_on_historical_window_until_jump_latest(tmp_path):
    async def main():
        step_ms = 3_600_000
        # 7,500 bars so jump_to(index 100) leaves has_more_after=True (deep historical window).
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
            await app.commit("w1", commit(chart_id, 1, {"type": "indicator.add", "value": {
                "id": "rsi", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "pane-rsi",
            }}))
            await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi")

            flow = app.flow("w1", chart_id)
            target_at = history[100]["time"]
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=target_at))
            await reader.until(lambda item: item["type"] == "replay" and item["active"] is True)
            assert flow.extended is True
            assert flow.feed.raw.has_more_after is True
            assert flow.replay_controller._jumped_from_live is True

            # Step 5 bars forward before exiting replay.
            await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=5))
            await reader.until(lambda item: item["type"] == "replay" and item["at"] == history[105]["time"])

            # Exiting replay keeps the extended historical window (does NOT force-restore today's live feed),
            # releases future bars after the replay cut with hasMoreAfter=True, and re-emits indicators on it.
            sessions_before_stop = len(market.sessions)
            await app.stop_replay("w1", ChartTarget(chartId=chart_id))
            assert await reader.until(lambda item: item["type"] == "replay") == {
                "type": "replay", "active": False, "at": None, "end": False,
            }
            hist_bars = await reader.until(lambda item: item["type"] == "bars" and not item["replay"])
            assert flow.replay is None
            assert flow.extended is True
            assert len(market.sessions) == sessions_before_stop
            assert hist_bars["hasMoreAfter"] is True
            assert hist_bars["time"][0] == history[0]["time"]
            assert hist_bars["time"][-1] > history[105]["time"]
            assert hist_bars["time"][-1] < history[-1]["time"]
            hist_rsi = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "rsi" and not item["replay"]
            )
            assert hist_rsi["time"][-1] == hist_bars["time"][-1]

            # Explicit jump_latest cleanly switches back to the shared live feed.
            jump_task = asyncio.create_task(app.jump_latest("w1", ChartTarget(chartId=chart_id)))
            for _ in range(200):
                if len(market.sessions) > sessions_before_stop:
                    break
                await asyncio.sleep(0.01)
            market.sessions[-1].replace(history[-40:], has_more_before=True)
            res = await jump_task
            assert res["switched"] is True
            assert flow.extended is False
            latest_bars = await reader.until(
                lambda item: item["type"] == "bars" and not item["replay"] and item["time"][-1] == history[-1]["time"]
            )
            assert latest_bars["hasMoreAfter"] is False
        finally:
            await app.close()

    asyncio.run(main())


def test_start_replay_date_boundaries_weekend_after_close_and_before_earliest(tmp_path):
    async def main():
        day_ms = 86_400_000
        # 2024-06-13 (Thu), 2024-06-14 (Fri), [weekend gap Sat/Sun], 2024-06-17 (Mon), 2024-06-18 (Tue).
        def utc_ms(y: int, m: int, d: int, h: int = 0) -> int:
            return int(datetime(y, m, d, h, 0, 0, tzinfo=UTC).timestamp() * 1000)

        daily_times = [
            utc_ms(2024, 6, 13),
            utc_ms(2024, 6, 14),
            utc_ms(2024, 6, 17),
            utc_ms(2024, 6, 18),
        ]
        daily_rows = [
            {
                "time": t,
                "closeTime": t + day_ms,
                "open": 100.0 + i,
                "high": 102.0 + i,
                "low": 99.0 + i,
                "close": 101.0 + i,
                "volume": 50.0,
            }
            for i, t in enumerate(daily_times)
        ]
        market = MultiTfMarket({(BTC["instrumentId"], "1d"): (daily_rows, day_ms)})
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            # Deliver only the last 2 bars with hasMoreBefore=True so jump_to triggers for earlier dates.
            session.replace(daily_rows[2:], has_more_before=True)
            await reader.until(lambda item: item["type"] == "bars" and not item["replay"])

            # 1. Weekend / between-bars timestamp (Sunday 2024-06-16 12:00 UTC) snaps to Friday 2024-06-14
            #    and does NOT reveal Monday 2024-06-17.
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=utc_ms(2024, 6, 16, 12)))
            wk_bars = await reader.until(lambda item: item["type"] == "bars" and item["replay"])
            assert wk_bars["time"] == [daily_times[0], daily_times[1]]
            wk_state = await reader.until(lambda item: item["type"] == "replay" and item["active"])
            assert wk_state == {"type": "replay", "active": True, "at": daily_times[1], "end": False}

            # Stepping 1 bar reveals Monday 2024-06-17.
            await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=1))
            mon_bars = await reader.until(lambda item: item["type"] == "bars" and item["replay"] and item["op"] == "append")
            assert mon_bars["time"] == [daily_times[2]]

            # 2. Choosing a date earlier than earliest available history (2024-01-01 < 2024-06-13) while already
            #    replaying raises a clear earliest-date error and leaves active replay intact!
            with pytest.raises(ContractError) as exc_info:
                await app.start_replay("w1", ReplayStart(chartId=chart_id, at=utc_ms(2024, 1, 1)))
            assert exc_info.value.code == "invalid_input"
            assert "2024-06-13" in exc_info.value.message
            flow = app.flow("w1", chart_id)
            assert flow.replay is not None
            assert flow.replay.raw.columns["time"][-1] == daily_times[2]

            # 3. Choosing a timestamp after the last closed bar when has_more_after=False (e.g. after market close)
            #    snaps cleanly to the latest closed bar without error.
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=utc_ms(2024, 6, 20, 12)))
            end_bars = await reader.until(lambda item: item["type"] == "bars" and item["replay"] and item["op"] == "replace")
            assert end_bars["time"] == daily_times
            end_state = await reader.until(lambda item: item["type"] == "replay" and item["active"])
            assert end_state == {"type": "replay", "active": True, "at": daily_times[-1], "end": True}
        finally:
            await app.close()

    asyncio.run(main())


def test_start_replay_before_earliest_preserves_extended_feed_and_formats_exchange_timezone(tmp_path):
    async def main():
        # Part 1: Deep multi-year history (13,000 1h bars) so jumping to index 5,000 leaves BOTH
        # has_more_before=True and has_more_after=True. Requesting a date before history[0] must
        # reject with earliest date WITHOUT mutating the active extended feed, and jumping later
        # across has_more_after=True while replaying must succeed without leaking live bars.
        step_ms = 3_600_000
        start_ms = int(datetime(2022, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
        history = _make_tf_bars(13_000, step_ms, start_ms=start_ms)
        market = MultiTfMarket({(BTC["instrumentId"], "1h"): (history, step_ms)})
        app = ChartApp(market, tmp_path / "data1", tmp_path / "ind1")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            session.replace(history[-40:], has_more_before=True)
            await reader.until(lambda item: item["type"] == "bars" and not item["replay"])

            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=history[5_000]["time"]))
            await reader.until(lambda item: item["type"] == "replay" and item["active"] is True)
            flow = app.flow("w1", chart_id)
            assert flow.extended is True
            assert flow.feed.raw.has_more_before is True
            assert flow.feed.raw.has_more_after is True
            saved_first = flow.feed.raw.columns["time"][0]
            saved_last = flow.feed.raw.columns["time"][-1]
            replay_start_idx = len(reader.items)

            # Target strictly before earliest available bar (2021-01-01 < 2022-01-01) triggers need_jump=True.
            too_early = int(datetime(2021, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
            with pytest.raises(ContractError) as exc_info:
                await app.start_replay("w1", ReplayStart(chartId=chart_id, at=too_early))
            assert exc_info.value.code == "invalid_input"
            assert "2022-01-01" in exc_info.value.message
            # Active replay AND underlying extended feed window must be completely untouched.
            assert flow.replay is not None
            assert flow.replay.raw.columns["time"][-1] == history[5_000]["time"]
            assert flow.feed.raw.columns["time"][0] == saved_first
            assert flow.feed.raw.columns["time"][-1] == saved_last
            assert flow.feed.raw.has_more_before is True
            assert flow.feed.raw.has_more_after is True

            # Explicitly jumping LATER (index 12,500 > saved_last) while already replaying succeeds with zero live leak.
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=history[12_500]["time"]))
            later_bars = await reader.until(
                lambda item: item["type"] == "bars" and item["replay"] and item["time"][-1] == history[12_500]["time"]
            )
            assert later_bars["op"] == "replace"
            later_state = await reader.until(lambda item: item["type"] == "replay" and item["at"] == history[12_500]["time"])
            assert later_state["active"] is True
            leaked = [
                item for item in reader.items[replay_start_idx:]
                if item["type"] in ("bars", "update") and not item.get("replay", False)
            ]
            assert leaked == []
        finally:
            await app.close()

        # Part 2: Non-UTC exchange (Asia/Shanghai) daily bars open at 16:00Z (00:00 CST next calendar day).
        # Earliest-date error must report the trading date in exchange timezone ("2024-06-13"), not UTC ("2024-06-12").
        day_ms = 86_400_000
        cn_stock = {
            **BTC,
            "venueId": "cn",
            "symbol": "600519.SH",
            "displaySymbol": "600519.SH",
            "assetClass": "equity",
            "calendarId": "SSE",
        }
        cn_stock.pop("instrumentId", None)
        cn_stock["instrumentId"] = instrument_id(cn_stock)
        cn_times = [
            int(datetime(2024, 6, 12, 16, 0, tzinfo=UTC).timestamp() * 1000),  # 2024-06-13 00:00 CST
            int(datetime(2024, 6, 13, 16, 0, tzinfo=UTC).timestamp() * 1000),  # 2024-06-14 00:00 CST
        ]
        cn_rows = [
            {"time": t, "closeTime": t + day_ms, "open": 1500.0, "high": 1520.0, "low": 1490.0, "close": 1510.0, "volume": 100.0}
            for t in cn_times
        ]

        class CnMarket(MultiTfMarket):
            async def calendar_sessions(self, value):
                return {"timezone": "Asia/Shanghai", "sessions": []}

        cn_market = CnMarket({(cn_stock["instrumentId"], "1d"): (cn_rows, day_ms)}, instruments=(cn_stock,))
        app2 = ChartApp(cn_market, tmp_path / "data2", tmp_path / "ind2")
        try:
            cid = (await app2.create_chart("w1", ChartCreate(instrumentId=cn_stock["instrumentId"], timeframe="1d")))["chartId"]
            r2 = Reader(await app2.chart_stream("w1", cid))
            await r2.until(lambda item: item["type"] == "document")
            s2 = await cn_market.session(cn_stock["instrumentId"])
            s2.replace(cn_rows, has_more_before=False)
            await r2.until(lambda item: item["type"] == "bars" and not item["replay"])

            with pytest.raises(ContractError) as cn_exc:
                await app2.start_replay(
                    "w1",
                    ReplayStart(chartId=cid, at=int(datetime(2024, 6, 1, 4, 0, tzinfo=UTC).timestamp() * 1000)),
                )
            assert cn_exc.value.code == "invalid_input"
            assert "2024-06-13" in cn_exc.value.message
        finally:
            await app2.close()

    asyncio.run(main())
