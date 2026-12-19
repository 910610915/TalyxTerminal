"""Alerts as TradingView judges them: crossing needs a baseline, only real-time bars
fire, a replace rebuilds silently, frequencies, a fired bar stays fired across restarts,
watchlist alerts per member, indicator conditions, Market's failed state pauses."""
import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import entry, models, object_actions, wire
from modules.chart.backend import feeds as chart_feeds
from modules.chart.backend.alert_rules import Rule, Values
from modules.chart.backend.alerting import SeriesWatch, Tap, Watching
from modules.chart.backend.app import ChartApp
from modules.chart.backend.document import COMMANDS
from modules.chart.backend.feeds import Feed
from modules.chart.backend.pine.engine import MAX_BARS
from modules.chart.backend.watchlists import Watchlists
from modules.chart.backend.wire import (
    AlertCreate,
    AlertLog,
    AlertLogClear,
    AlertState,
    AlertUpdate,
    ChartCreate,
)
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, series_of
from tests.unit.chart.test_chart_flow import commit as flow_commit
from tests.unit.chart.test_pine_engine import bars
from tests.unit.chart.test_pine_lookahead import HOUR
from tests.unit.chart.test_public_actions import opened
from vocabulary.identity import instrument_id, series_id

XRP = {**BTC, "symbol": "XRP/USDT", "displaySymbol": "XRP/USDT", "base": "XRP"}
XRP["instrumentId"] = instrument_id({key: value for key, value in XRP.items() if key != "instrumentId"})

# ── the rule alone ──


def rule(op, frequency="once_per_bar", **extra):
    return Rule([{"op": op, "amount": extra.get("amount"), "bars": extra.get("bars")}], frequency)


def test_criterion_7_crossing_needs_a_baseline_and_only_real_time_fires():
    crossing = rule("crossing_up")
    assert not crossing.observe(1, False, [Values(101, 100)], True, 0)       # first observation: baseline only
    assert not crossing.observe(1, False, [Values(99, 100)], False, 0)       # not real time: baseline only
    assert crossing.observe(1, False, [Values(101, 100)], True, 0)
    assert not crossing.observe(1, False, [Values(99, 100)], True, 0)        # down is not up
    assert not crossing.observe(1, False, [Values(102, 100)], True, 0)       # once per bar
    assert crossing.observe(2, False, [Values(99, 100)], True, 0) is False
    assert crossing.observe(2, False, [Values(101, 100)], True, 0)           # the next bar may fire again
    crossing.rebase([[]])
    assert not crossing.observe(3, False, [Values(99, 100)], True, 0)        # a new window: baseline again
    assert crossing.observe(3, False, [Values(101, 100)], True, 0)


def test_frequencies():
    on_close = rule("greater", "once_per_bar_close")
    assert not on_close.observe(1, False, [Values(101, 100)], True, 0)
    assert on_close.observe(1, True, [Values(101, 100)], True, 0)
    minute = rule("greater", "once_per_minute")
    assert minute.observe(1, False, [Values(101, 100)], True, 0)
    assert not minute.observe(2, False, [Values(101, 100)], True, 59_999)
    assert minute.observe(2, False, [Values(101, 100)], True, 60_000)
    restarted = Rule([{"op": "greater", "amount": None, "bars": None}], "once_per_bar", fired_bar=7)
    assert not restarted.observe(7, False, [Values(101, 100)], True, 0)       # this bar already fired
    assert restarted.observe(8, False, [Values(101, 100)], True, 0)


def test_channels_and_moving():
    entering = rule("entering_channel")
    entering.observe(1, False, [Values(90, 100, 110)], True, 0)
    assert entering.observe(1, False, [Values(105, 110, 100)], True, 0)       # bounds in either order
    assert rule("outside_channel").observe(1, False, [Values(120, 100, 110)], True, 0)
    moving = rule("moving_up", amount=5, bars=2)
    moving.rebase([[100.0, 101.0, 102.0]])
    assert not moving.observe(4, False, [Values(105.9)], True, 0)             # 2 closed bars ago: 101
    assert moving.observe(4, False, [Values(106.0)], True, 0)
    percent = rule("moving_down_percent", "once_per_bar_close", amount=10, bars=1)
    percent.rebase([[100.0]])
    assert percent.observe(2, True, [Values(90.0)], True, 0)


# ── the service over a stand-in Market ──


class Notifier:
    def __init__(self):
        self.sent = []
        self.deliveries = []

    async def deliver(self, channels, title, body, notification_id, workspace=None, navigation=None):
        self.sent.append((title, body))
        self.deliveries.append({
            "channels": channels,
            "title": title,
            "body": body,
            "notificationId": notification_id,
            "workspace": workspace,
            "navigation": navigation,
        })
        return {"toast": "sent"}


def series_alert(instrument, op="crossing", value=100.0, frequency="once", **extra):
    return AlertCreate.model_validate({"spec": {
        "target": {"kind": "series", "instrument": instrument, "series": series_of(instrument)},
        "conditions": [{"left": {"kind": "price", "field": "close"}, "op": op,
                        "right": {"kind": "value", "value": value}}],
        "frequency": frequency, **extra}})


def flat(count, price=90.0, start=0):
    rows = bars(count, 1)
    return [{**row, "time": row["time"] + start * 60_000, "closeTime": row["closeTime"] + start * 60_000,
             "open": price, "high": price, "low": price, "close": price} for row in rows]


async def settle(predicate, timeout=60):
    for _ in range(int(timeout * 50)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("never happened")


def make(tmp_path, market):
    app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
    app.alerts.notifier = Notifier()
    app.store.put_object("seeded", {"id": "w1"}, "w1")
    return app


def test_a_price_alert_fires_once_on_real_time_bars_and_is_logged(tmp_path):
    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        stream = app.workspace_stream("w1")
        await anext(stream)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", series_alert(BTC))
        session = await market.session(BTC["instrumentId"])
        rows = flat(110)
        session.replace(rows[:100])
        session.status("recovering")
        session.append([{**rows[100], "close": 120.0}])  # a catch-up crossing: not real time
        session.status("live")
        session.update({**rows[101], "close": 95.0})
        session.update({**rows[101], "close": 101.0})  # crosses 100 live
        await settle(lambda: app.alerts.notifier.sent)
        current = app.alerts.get("w1", alert["id"])
        assert current["state"] == "triggered" and current["fireCount"] == 1
        page = await app.alert_log("w1", AlertLog(alertId=alert["id"]))
        assert len(page["events"]) == 1 and page["events"][0]["barTime"] == rows[101]["time"]
        assert page["events"][0]["message"] == "BTC/USDT: Close Crossing 100"
        await settle(lambda: app.store.fired("w1", alert["id"], None, 1)[0]["delivered"] == {"toast": "sent"})
        items = []
        while len(items) < 6:
            items.append(await asyncio.wait_for(anext(stream), 5))
        assert [item["type"] for item in items].count("fired") == 2  # the fire, then what was delivered
        assert alert["id"] not in app.alerts.running  # stop removes the watcher synchronously
        # The feed hub releases the last subscription in a separate task, independent of delivery.
        await settle(lambda: session.closed, timeout=5)
        await app.close()
    asyncio.run(main())


def test_criterion_7_a_fired_bar_stays_fired_across_a_restart(tmp_path):
    async def main():
        rows = flat(110)
        for attempt in range(2):
            market = FakeMarket()
            app = make(tmp_path, market)
            app.workspace_opened("w1")
            if attempt == 0:
                alert = await app.create_alert("w1", series_alert(BTC, frequency="once_per_bar"))
            session = await market.session(BTC["instrumentId"])
            session.replace(rows[:100])
            session.status("live")
            session.update({**rows[100], "close": 95.0})
            session.update({**rows[100], "close": 105.0})
            if attempt == 0:
                await settle(lambda: app.alerts.notifier.sent)
            else:
                await session.drained()
                assert app.alerts.notifier.sent == []  # the same bar does not fire again
                session.update({**rows[101], "close": 95.0})
                session.update({**rows[101], "close": 105.0})
                await settle(lambda: app.alerts.notifier.sent)
            assert app.alerts.get("w1", alert["id"])["state"] == "active"
            await app.close()
    asyncio.run(main())


def test_criterion_7_watchlist_member_two_crosses_and_a_removed_member_is_not_judged(tmp_path):
    """Three members; the second crosses → 1 notification with its code; after the third is
    removed, its crossing is not judged (its subscription ends)."""
    async def main():
        market = FakeMarket(instruments=(BTC, ETH, XRP))
        listed = market.add_watchlist("w1", "Three", [
            {"id": "a", "name": "", "members": [{"instrument": item} for item in (BTC, ETH, XRP)]}])
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "watchlist", "watchlistId": listed["id"], "timeframe": "1m"},
            "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "crossing_up",
                            "right": {"kind": "value", "value": 100}}], "frequency": "once_per_bar"}}))
        sessions = [await market.session(item["instrumentId"]) for item in (BTC, ETH, XRP)]
        rows = flat(52)
        for session in sessions:
            session.replace(rows[:50])
            session.status("live")
            session.update({**rows[50], "close": 95.0})
        sessions[1].update({**rows[50], "close": 101.0})
        await settle(lambda: app.alerts.notifier.sent)
        for session in sessions:
            await session.drained()
        events = app.store.fired("w1", alert["id"], None, 10)
        assert len(events) == 1 and events[0]["symbol"] == "ETH/USDT" and events[0]["instrumentId"] == ETH["instrumentId"]
        assert app.alerts.notifier.sent[0][1].startswith("ETH/USDT")
        market.update_watchlist("w1", listed["id"], [{"id": "a", "name": "", "members": [{"instrument": BTC}, {"instrument": ETH}]}])
        await settle(lambda: sessions[2].closed)
        sessions[2].update({**rows[50], "close": 101.0})  # would cross, but nothing reads XRP any more
        assert len(app.store.fired("w1", alert["id"], None, 10)) == 1
        assert not sessions[0].closed and not sessions[1].closed  # the others keep watching, not restarted
        market.delete_watchlist("w1", listed["id"])
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        current = app.alerts.get("w1", alert["id"])
        assert current["state"] == "paused" and current["reason"]["code"] == "watchlist_deleted"
        await app.close()
    asyncio.run(main())


def test_criterion_1_only_the_crossing_after_live_notifies_and_reopening_sends_nothing(tmp_path):
    """Market sends history to T−3h, then 180 caught-up 1m bars (the 90th closes above the
    alert price), then live, then one more bar crossing up → exactly 1 notification. Closed
    for 3 hours and opened again: 0."""
    async def main():
        start = 1_800
        rows = flat(start + 180 + 1 + 180, price=90.0)
        rows[start + 89] = {**rows[start + 89], "close": 110.0, "high": 110.0}   # the 90th caught-up bar
        rows[start + 180] = {**rows[start + 180], "close": 110.0, "high": 110.0}  # the live one
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", series_alert(BTC, op="crossing_up", frequency="once_per_bar"))
        session = await market.session(BTC["instrumentId"])
        session.replace(rows[:start])
        session.status("recovering")
        for row in rows[start:start + 180]:
            session.append([row])
        session.status("live")
        session.append([rows[start + 180]])
        await settle(lambda: app.alerts.notifier.sent)
        await session.drained()
        events = app.store.fired("w1", alert["id"], None, 10)
        assert len(events) == 1 and events[0]["barTime"] == rows[start + 180]["time"]
        await app.close()

        market = FakeMarket()  # three hours later
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        session = await market.session(BTC["instrumentId"])
        session.replace(rows)
        session.status("live")
        await session.drained()
        assert app.alerts.notifier.sent == [] and len(app.store.fired("w1", alert["id"], None, 10)) == 1
        await app.close()
    asyncio.run(main())


def test_criterion_7_four_frequencies_with_three_crossings_inside_one_bar(tmp_path, monkeypatch):
    """Price crosses up three times inside one bar and closes above: once → 1 and then stops;
    once per bar → 1; once per bar close → 1 (it holds at the close); once per minute → one
    per minute (the third crossing is 61 s after the first)."""
    from modules.chart.backend import alerting
    clock = {"now": 1_000_000}
    monkeypatch.setattr(alerting, "now_ms", lambda: clock["now"])

    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alerts = {frequency: await app.create_alert("w1", series_alert(BTC, op="crossing_up", frequency=frequency))
                  for frequency in ("once", "once_per_bar", "once_per_bar_close", "once_per_minute")}
        session = await market.session(BTC["instrumentId"])
        rows = flat(60)
        session.replace(rows[:50])
        session.status("live")
        for second, close in ((0, 95.0), (1, 101.0), (20, 95.0), (30, 102.0), (40, 95.0), (61, 103.0)):
            clock["now"] = 1_000_000 + second * 1000
            session.update({**rows[50], "close": close})
            await session.drained()  # judged at this clock
        session.append([{**rows[50], "close": 103.0}])
        session.update({**rows[51], "close": 95.0})
        session.update({**rows[51], "close": 104.0})  # a crossing on the next bar
        await session.drained()
        counts = {frequency: len(app.store.fired("w1", alert["id"], None, 10)) for frequency, alert in alerts.items()}
        assert counts == {"once": 1, "once_per_bar": 2, "once_per_bar_close": 1, "once_per_minute": 2}
        first_bar = {frequency: len([event for event in app.store.fired("w1", alert["id"], None, 10)
                                     if event["barTime"] == rows[50]["time"]]) for frequency, alert in alerts.items()}
        assert first_bar == {"once": 1, "once_per_bar": 1, "once_per_bar_close": 1, "once_per_minute": 2}
        assert app.alerts.get("w1", alerts["once"]["id"])["state"] == "triggered"
        await app.close()
    asyncio.run(main())


def test_once_per_minute_counts_from_the_last_fire_after_the_workspace_reopens(tmp_path, monkeypatch):
    """Reopening (or restarting) brought back only the fired bar: a crossing on the next bar fired again within the
    minute. The last fire's time comes from the log."""
    from modules.chart.backend import alerting
    clock = {"now": 1_000_000}
    monkeypatch.setattr(alerting, "now_ms", lambda: clock["now"])

    async def main():
        rows = flat(60)
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", series_alert(BTC, op="crossing_up", frequency="once_per_minute"))
        session = await market.session(BTC["instrumentId"])
        session.replace(rows[:50])
        session.status("live")
        for second, index, close in ((0, 50, 95.0), (1, 50, 101.0)):  # fires at 1 s
            clock["now"] = 1_000_000 + second * 1000
            session.update({**rows[index], "close": close})
            await session.drained()
        app.workspace_closed("w1")
        app.workspace_opened("w1")
        await settle(lambda: alert["id"] in app.alerts.running and not app.alerts.starting)
        session = await market.session(BTC["instrumentId"])
        session.replace(rows[:51])
        session.status("live")
        for second, close in ((20, 95.0), (30, 102.0), (40, 95.0), (61, 103.0)):  # 29 s and 60 s after the fire
            clock["now"] = 1_000_000 + second * 1000
            session.update({**rows[51], "close": close})
            await session.drained()
        times = sorted(event["at"] for event in app.store.fired("w1", alert["id"], None, 10))
        assert times == [1_001_000, 1_061_000]
        await app.close()
    asyncio.run(main())


@pytest.mark.slow
def test_an_indicator_condition_reads_the_instance_rows(tmp_path):
    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
            "conditions": [{"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "rsi"},
                                     "output": "rsi"}, "op": "greater", "right": {"kind": "value", "value": 0}}],
            "frequency": "once_per_bar_close"}}))
        session = await market.session(BTC["instrumentId"])
        rows = bars(300, 2)
        session.replace(rows[:290])
        session.status("live")
        await settle(lambda: all(tap.ready for watching in app.alerts.running.get(alert["id"], [])
                                 for tap in watching.taps.values()) and app.alerts.running.get(alert["id"]))
        session.update(rows[290])
        await settle(lambda: all(tap.forming for watching in app.alerts.running[alert["id"]]
                                 for tap in watching.taps.values()))  # the instance's forming row is in
        await asyncio.sleep(0)
        assert app.alerts.notifier.sent == [] and app.store.fired("w1", alert["id"], None, 1) == []  # bar close only
        session.append([rows[290]])
        await settle(lambda: app.alerts.notifier.sent)
        assert app.store.fired("w1", alert["id"], None, 1)[0]["barTime"] == rows[290]["time"]
        await app.close()
    asyncio.run(main())


def test_a_failed_series_pauses_until_the_user_retries_and_closing_the_workspace_stops_watching(tmp_path):
    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", series_alert(BTC, frequency="once_per_bar"))
        session = await market.session(BTC["instrumentId"])
        session.replace(flat(50))
        session.status("recovering", {"code": "network", "message": "Reconnecting to OKX"})
        await settle(lambda: (app.alerts.get("w1", alert["id"])["source"] or {}).get("code") == "recovering")
        session.status("failed", {"code": "refused", "message": "OKX refused the request"})
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        paused = app.alerts.get("w1", alert["id"])
        assert paused["reason"] == {"code": "source_failed", "message": "OKX refused the request"}
        resumed = await app.set_alert_state("w1", AlertState(alertId=alert["id"], revision=paused["revision"],
                                                             state="active"))
        assert resumed["state"] == "active"
        await settle(lambda: len(market.sessions) == 2)  # the retry subscribes again
        app.workspace_closed("w1")
        await settle(lambda: market.sessions[-1].closed)
        with pytest.raises(ContractError) as stale:
            await app.set_alert_state("w1", AlertState(alertId=alert["id"], revision=1, state="paused"))
        assert stale.value.code == "conflict"
        await app.close()
    asyncio.run(main())


def test_criterion_7_expiry_and_back_adjusted_series_are_refused(tmp_path):
    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        from modules.chart.backend.alerting import now_ms
        alert = await app.create_alert("w1", series_alert(BTC, expiresAt=now_ms() + 300))
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "expired")
        await settle(lambda: market.sessions[0].closed)
        with pytest.raises(ContractError) as one_sided:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
                "conditions": [{"left": {"kind": "price"}, "op": "crossing"}]}}))
        assert one_sided.value.code == "invalid_input"
        back = {**series_of(BTC), "adjustmentAnchor": "earliest"}
        with pytest.raises(ContractError) as adjusted:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": back},
                "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 1}}]}}))
        assert "Back-adjusted" in adjusted.value.message
        await app.close()
    asyncio.run(main())


def test_criterion_7_drawing_alerts_follow_the_drawing_and_pause_when_it_is_deleted(tmp_path):
    """A horizontal line at 100: crossing it fires; moved to 200 in the chart, the alert's copy
    follows in the same commit; a trend line rising into the future (Market's calendar) is
    judged at the forming bar; deleting the drawing pauses the alert."""
    async def main():
        from modules.chart.backend.document import COMMANDS
        from modules.chart.backend.wire import ChartCommit, ChartCreate
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        chart = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        rows = flat(70)

        async def commit(revision, *commands):
            return await app.commit("w1", ChartCommit(chartId=chart["chartId"], baseRevision=revision,
                                                      commands=COMMANDS.validate_python(list(commands))))
        at = rows[0]["time"]
        await commit(1, {"type": "drawing.add", "value": {"id": "level", "tool": "hline",
                                                          "points": [{"time": at, "price": 100}]}},
                     {"type": "drawing.add", "value": {"id": "rise", "tool": "trendline", "points": [
                         {"time": rows[40]["time"], "price": 90}, {"time": rows[69]["time"] + 30 * 60_000, "price": 150}]}})

        def drawing_alert(drawing_id):
            return AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC), "chartId": chart["chartId"]},
                "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "crossing_up",
                                "right": {"kind": "drawing", "chartId": chart["chartId"], "drawingId": drawing_id}}],
                "frequency": "once_per_bar"}})
        app.charts.save("w1", [{"chartId": chart["chartId"], "revision": 2}])
        level = await app.create_alert("w1", drawing_alert("level"))
        rise = await app.create_alert("w1", drawing_alert("rise"))
        session = await market.session(BTC["instrumentId"])
        session.replace(rows[:50])
        session.status("live")
        await settle(lambda: all(watching.watch.future[0] for watching in app.alerts.running.get(rise["id"], [])))
        # the trend line at bar 50: 90 + 60 * 10 / 59 ≈ 100.17; at 100.1 the level fires, the line does not
        session.update({**rows[50], "close": 95.0})
        session.update({**rows[50], "close": 100.1})
        await settle(lambda: app.alerts.notifier.sent)
        await session.drained()
        assert len(app.store.fired("w1", level["id"], None, 10)) == 1 and app.store.fired("w1", rise["id"], None, 10) == []
        session.update({**rows[50], "close": 100.3})  # now above the line too
        await settle(lambda: len(app.alerts.notifier.sent) == 2)
        assert len(app.store.fired("w1", rise["id"], None, 10)) == 1

        await commit(2, {"type": "drawing.update", "id": "level", "patch": {"points": [{"time": at, "price": 200}]}})
        session.update({**rows[51], "close": 150.0})
        session.update({**rows[51], "close": 201.0})
        await settle(lambda: len(app.store.fired("w1", level["id"], None, 10)) == 2)
        assert app.store.fired("w1", level["id"], None, 1)[0]["barTime"] == rows[51]["time"]

        app.workspace_closed("w1")
        app.workspace_opened("w1")
        await app.opening["w1"]
        await settle(lambda: app.alerts.running.get(level["id"]))
        restored = app.alerts.running[level["id"]][0].shapes[f"{chart['chartId']}/level"]
        assert restored["points"][0]["price"] == 100
        await commit(2, {"type": "drawing.delete", "id": "level"})
        current = app.alerts.get("w1", level["id"])
        assert current["state"] == "paused" and current["reason"] == {"code": "drawing_deleted",
                                                                      "message": "The drawing was deleted"}
        assert app.alerts.get("w1", rise["id"])["state"] == "active"
        with pytest.raises(ContractError) as channel:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
                "conditions": [{"left": {"kind": "price"}, "op": "entering_channel",
                                "right": {"kind": "drawing", "chartId": chart["chartId"], "drawingId": "rise"}}]}}))
        assert channel.value.code == "invalid_input"
        await app.close()
    asyncio.run(main())


@pytest.mark.slow
def test_an_alertcondition_of_a_user_indicator_triggers_the_alert(tmp_path):
    """Pine's ``alertcondition``: its title is in the catalog; the alert fires when its value is
    true on a real-time bar; the chart stream does not carry its values."""
    async def main():
        (tmp_path / "indicators").mkdir(exist_ok=True)
        (tmp_path / "indicators" / "cond.py").write_text(
            '"""@pyne"""\nfrom pynecore.lib import alertcondition, close, plot, script\n\n\n'
            '@script.indicator("Cond")\ndef main():\n    alertcondition(close > 100, title="Above 100")\n'
            '    plot(close, "close")\n', encoding="utf-8")
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        entry = next(item for item in (await app.catalog_entries("w1", None))["entries"] if item["id"] == "cond.py")
        assert entry["alertConditions"] == ["Above 100"]
        definition = {"source": "user", "id": "cond.py"}
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
            "conditions": [{"left": {"kind": "alertcondition", "definition": definition, "condition": "Above 100"},
                            "op": "triggered"}], "frequency": "once_per_bar_close"}}))
        session = await market.session(BTC["instrumentId"])
        rows = flat(60)
        session.replace(rows[:50])
        session.status("live")
        await settle(lambda: app.alerts.running.get(alert["id"]) and all(
            tap.ready for watching in app.alerts.running[alert["id"]] for tap in watching.taps.values()))
        session.append([rows[50]])  # 90: false
        session.append([{**rows[51], "close": 110.0}])
        await settle(lambda: app.alerts.notifier.sent)
        event = app.store.fired("w1", alert["id"], None, 5)
        assert len(event) == 1 and event[0]["barTime"] == rows[51]["time"]
        assert event[0]["message"] == "BTC/USDT: Above 100 Triggered"
        with pytest.raises(ContractError):
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
                "conditions": [{"left": {"kind": "price"}, "op": "triggered"}]}}))
        await app.close()
    asyncio.run(main())


@pytest.mark.slow
def test_an_alert_keeps_the_indicator_code_it_was_made_with_and_says_it_is_outdated(tmp_path):
    async def main():
        folder = tmp_path / "indicators"
        folder.mkdir(exist_ok=True)
        script = folder / "level.py"
        source = '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n\n\n@script.indicator("Level")\ndef main():\n    plot({}, "out")\n'
        script.write_text(source.format("close"), encoding="utf-8")
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
            "conditions": [{"left": {"kind": "indicator", "definition": {"source": "user", "id": "level.py"},
                            "output": "out"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
            "frequency": "once_per_bar_close"}}))
        paused = await app.set_alert_state("w1", AlertState(alertId=alert["id"], revision=1, state="paused"))
        script.write_text(source.format("close * 0"), encoding="utf-8")  # the indicator changes
        resumed = await app.set_alert_state("w1", AlertState(alertId=alert["id"], revision=paused["revision"],
                                                             state="active"))
        session = await market.session(BTC["instrumentId"])
        rows = flat(60)
        session.replace(rows[:50])
        session.status("live")
        await settle(lambda: app.alerts.get("w1", alert["id"])["outdated"])
        await settle(lambda: all(tap.ready for watching in app.alerts.running[resumed["id"]]
                                 for tap in watching.taps.values()))
        session.append([{**rows[50], "close": 110.0}])  # the old code plots close: 110 > 100
        await settle(lambda: app.alerts.notifier.sent)
        await app.close()
    asyncio.run(main())


def test_retry_writes_an_alert_a_failed_save_left_in_memory_and_watches_it(tmp_path):
    async def scenario():
        app = make(tmp_path, FakeMarket())
        app.workspace_opened("w1")
        app.store.db.execute("CREATE TRIGGER full BEFORE INSERT ON objects WHEN NEW.kind = 'alert' "
                             "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with pytest.raises(sqlite3.Error):
            await app.create_alert("w1", series_alert(BTC))
        assert app.health()["alertStore"]["state"] == "failing" and app.store.objects("alert", "w1") == []
        app.store.db.execute("DROP TRIGGER full")
        app.alerts.retry_saves("w1")
        assert app.health()["alertStore"]["state"] == "ok"
        [alert] = app.alerts.all("w1")
        assert [record["value"] for record in app.store.objects("alert", "w1")] == [alert]
        await settle(lambda: alert["id"] in app.alerts.running)
        await app.close()
    asyncio.run(scenario())


def _coin(index: int) -> dict:
    item = {**BTC, "symbol": f"T{index}/USDT", "displaySymbol": f"T{index}/USDT", "base": f"T{index}"}
    item["instrumentId"] = instrument_id({k: v for k, v in item.items() if k != "instrumentId"})
    return item


def test_drawing_alert_historical_anchor_stays_active_and_pauses_on_delete(tmp_path):
    """Historical trendline alert stays active; deleting drawing pauses & blocks resume; brick charts rejected."""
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
        drawing = {"id": "tl-1", "tool": "trendline",
                   "points": [{"time": bar_rows[2]["time"], "price": 99.0}, {"time": bar_rows[5]["time"], "price": 101.0}]}
        await app.charts.commit("w1", chart_id, 1, COMMANDS.validate_python([{"type": "drawing.add", "value": drawing}]))
        doc = app.charts.entry("w1", chart_id).document
        spec = wire.AlertSpec.model_validate({
            "target": {"kind": "series", "instrument": doc.instrument, "series": doc.series, "chartId": chart_id},
            "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "crossing_up",
                            "right": {"kind": "drawing", "chartId": chart_id, "drawingId": "tl-1"}}],
            "frequency": "once",
        }).model_dump()

        called_bar_times, orig_bar_times = [], app.market.bar_times

        async def guarded_bar_times(instrument, series, start, end):
            called_bar_times.append((start, end))
            assert end >= start, f"Invalid bar_times range: start={start} > end={end}"
            return await orig_bar_times(instrument, series, start, end)

        app.market.bar_times = guarded_bar_times
        alert = await app.alerts.create("w1", spec)
        (await market.session(BTC["instrumentId"])).replace(bar_rows)
        await asyncio.sleep(0.05)
        assert app.alerts.get("w1", alert["id"])["state"] == "active" and called_bar_times == []

        await app.charts.commit("w1", chart_id, 2, COMMANDS.validate_python([{"type": "drawing.delete", "id": "tl-1"}]))
        paused = app.alerts.get("w1", alert["id"])
        assert paused["state"] == "paused" and paused["reason"]["code"] == "drawing_deleted"
        with pytest.raises(ContractError) as exc:
            app.alerts.set_state("w1", paused["id"], paused["revision"], "active")
        assert exc.value.code == "invalid_input"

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


def test_alert_log_clear_migrates_legacy_db_and_preserves_cooldown_and_stream(tmp_path):
    db_path = tmp_path / "data" / "chart.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "CREATE TABLE fired (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, "
        "alert TEXT NOT NULL, workspace TEXT NOT NULL, at INTEGER NOT NULL, condition TEXT, record TEXT NOT NULL)"
    )
    now = int(time.time() * 1000)
    old_event = {"id": "fi-old", "alertId": "al-1", "at": now - 10_000, "barTime": now - 60_000,
                 "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "old", "delivered": {}}
    raw.execute("INSERT INTO fired (id, alert, workspace, at, condition, record) VALUES (?, ?, ?, ?, ?, ?)",
                ("fi-old", "al-1", "w1", old_event["at"], "cond", json.dumps(old_event)))
    raw.commit()
    raw.close()

    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        assert [e["id"] for e in app.store.fired("w1", None, None, 50)] == ["fi-old"]
        ev2 = {**old_event, "id": "fi-2", "at": now - 5_000, "message": "second"}
        app.store.add_fired("w1", ev2, "cond")
        published, orig_publish = [], app.alerts.publish
        app.alerts.publish = lambda ws, item: (published.append((ws, item)), orig_publish(ws, item))

        assert await app.clear_alert_log("w1", AlertLogClear(id="fi-old")) == {"cleared": 1}
        assert [e["id"] for e in (await app.alert_log("w1", AlertLog(limit=50)))["events"]] == ["fi-2"]
        assert ("w1", {"type": "fired_cleared", "id": "fi-old"}) in published

        entry_orig, entry.app = entry.app, app
        try:
            call = SimpleNamespace(caller=SimpleNamespace(kind="ai", run=None), workspace_id="w1", call_id="c1")
            assert await entry.write_alert(models.WriteAlertInput(operation={"op": "clear_log"}), call) == {"cleared": 1}
        finally:
            entry.app = entry_orig

        assert (await app.alert_log("w1", AlertLog(limit=50)))["events"] == []
        assert ("w1", {"type": "fired_cleared", "id": None}) in published
        assert app.store.last_fired("al-1") == {BTC["instrumentId"]: ev2["at"]}
        gen = app.store.follow_firings("w1", None, None, 0)
        assert (await anext(gen))[0]["alertId"] == "al-1"
        await gen.aclose()
        await app.close()

    asyncio.run(main())


def test_alert_timeframe_editing_normalizes_1M_and_preserves_series_modifiers(tmp_path):
    async def main():
        app = make(tmp_path, FakeMarket())
        app.workspace_opened("w1")
        mark_series = {**series_of(BTC, "1h"), "priceBasis": "mark"}
        mark_series["seriesId"] = series_id(mark_series)
        created = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": mark_series, "chartId": "chart-1"},
            "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
        }}))
        updated = await app.update_alert("w1", AlertUpdate.model_validate({
            "alertId": created["id"], "revision": created["revision"],
            "spec": {"target": {"kind": "series", "instrument": BTC, "series": {**mark_series, "timeframe": "1M"}, "chartId": "chart-1"},
                     "conditions": created["conditions"]},
        }))
        assert updated["target"]["series"]["timeframe"] == "1mo" and updated["target"]["series"]["priceBasis"] == "mark"
        assert updated["target"]["series"]["seriesId"] == series_id({**mark_series, "timeframe": "1mo"})

        entry_orig, entry.app = entry.app, app
        try:
            call = SimpleNamespace(caller=SimpleNamespace(kind="ai", run=None), workspace_id="w1", call_id="u1")
            await entry.write_alert(models.WriteAlertInput(operation={
                "op": "update", "alertId": created["id"], "revision": updated["revision"], "target": {"timeframe": "4h"},
            }), call)
        finally:
            entry.app = entry_orig
        stored = app.alerts.get("w1", created["id"])
        assert stored["target"]["series"]["timeframe"] == "4h" and stored["target"]["series"]["priceBasis"] == "mark"
        assert stored["target"]["chartId"] == "chart-1" and stored["target"]["series"]["seriesId"] == series_id({**mark_series, "timeframe": "4h"})

        with pytest.raises(ContractError) as err:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1w")},
                "conditions": [{"left": {"kind": "alertcondition", "definition": {"source": "builtin", "id": "footprint"},
                                         "condition": "stacked_buy"}, "op": "triggered"}],
            }}))
        assert err.value.code == "invalid_input"
        await app.close()

    asyncio.run(main())


def test_alert_drawing_moving_op_refused_and_drawing_edit_after_symbol_switch(tmp_path):
    async def main():
        app = make(tmp_path, FakeMarket())
        app.workspace_opened("w1")
        cid = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
        await app.commit("w1", flow_commit(cid, 1, {
            "type": "drawing.add", "value": {"id": "d1", "tool": "hline", "points": [{"time": 1000, "price": 100.0}]},
        }))
        with pytest.raises(ContractError) as mov_err:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1h"), "chartId": cid},
                "conditions": [{"left": {"kind": "drawing", "chartId": cid, "drawingId": "d1"},
                                "op": "moving_up", "amount": 5.0, "bars": 2}],
            }}))
        assert mov_err.value.code == "invalid_input"

        created = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1h"), "chartId": cid},
            "conditions": [{"left": {"kind": "price"}, "op": "crossing",
                            "right": {"kind": "drawing", "chartId": cid, "drawingId": "d1"}}],
        }}))
        await app.commit("w1", flow_commit(cid, 2, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        updated = await app.update_alert("w1", AlertUpdate.model_validate({
            "alertId": created["id"], "revision": created["revision"],
            "spec": {"target": created["target"], "conditions": created["conditions"], "message": "updated after symbol switch"},
        }))
        assert updated["message"] == "updated after symbol switch"
        await app.close()

    asyncio.run(main())


def test_watchlist_alert_50_member_indicator_limit_and_partial_degradation(tmp_path):
    async def main():
        coins = [_coin(i) for i in range(51)]
        market = FakeMarket(instruments=coins)
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        big_wl = market.add_watchlist("w1", "Big51", [{"id": "s1", "name": "", "members": [{"instrument": c} for c in coins]}])

        with pytest.raises(ContractError) as limit_err:
            await app.create_alert("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "watchlist", "watchlistId": big_wl["id"], "timeframe": "1h"},
                "conditions": [{"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "rsi"},
                                         "output": "rsi"}, "op": "greater", "right": {"kind": "value", "value": 70}}],
            }}))
        assert limit_err.value.code == "invalid_input"

        wl2 = market.add_watchlist("w1", "Two", [{"id": "s1", "name": "", "members": [{"instrument": coins[0]}, {"instrument": coins[1]}]}])
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "watchlist", "watchlistId": wl2["id"], "timeframe": "1h"},
            "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
        }}))
        await settle(lambda: len(app.alerts.running.get(alert["id"], [])) == 2)
        s0, s1 = await market.session(coins[0]["instrumentId"]), await market.session(coins[1]["instrumentId"])
        s0.status("live")
        s1.status("failed", problem={"code": "unavailable", "message": "symbol down"})
        await settle(lambda: (app.alerts.get("w1", alert["id"]).get("source") or {}).get("code") == "partial_source_failed")
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        s0.status("failed", problem={"code": "unavailable", "message": "all down"})
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        await app.close()

    asyncio.run(main())


def test_footprint_price_bar_close_race_and_multi_indicator_forming_seq():
    feed = object.__new__(Feed)
    feed.columns = {"time": [1000], "closeTime": [1060], "open": [100.0], "high": [101.0],
                    "low": [99.0], "close": [100.0], "volume": [10.0]}
    feed.forming = {"time": 2000, "closeTime": 2060, "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "volume": 5.0}
    feed.forming_seq, feed.realtime, feed.listeners = 10, True, []
    fired = []
    alerts_stub = SimpleNamespace(
        fire=lambda w, bt, v: fired.append((bt, v)),
        source_changed=lambda _w: None,
        source_changed_for=lambda _aid: None,
    )
    watch = SeriesWatch(alerts_stub, feed)
    watch.forming_by_seq[10] = dict(feed.forming)

    alert_multi = {
        "id": "al-multi", "frequency": "once_per_bar",
        "conditions": [{"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "sma"}, "params": {"length": 5}, "output": "v"},
                        "op": "greater",
                        "right": {"kind": "indicator", "definition": {"source": "builtin", "id": "ema"}, "params": {"length": 10}, "output": "v"}}],
    }
    taps = list(Watching(alerts_stub, alert_multi, BTC, watch, None, None, {}).taps.values())
    assert len(taps) == 2
    for tap in taps:
        tap.ready = True
    taps[0]({"op": "update", "time": [2000], "values": {"v": [105.0]}, "seq": 10})
    taps[1]({"op": "update", "time": [2000], "values": {"v": [100.0]}, "seq": 9})
    assert fired == []
    taps[1]({"op": "update", "time": [2000], "values": {"v": [100.0]}, "seq": 10, "skipped": 1})
    assert fired == [(2000, 105.0)]

    fired.clear()
    watch.forming_by_seq[11] = {**feed.forming, "close": 111.0}
    watch.forming_by_seq[12] = {**feed.forming, "close": 112.0}
    feed.forming_seq = 12
    ataps = list(Watching(alerts_stub, {**alert_multi, "id": "al-asym"}, BTC, watch, None, None, {}).taps.values())
    for tap in ataps:
        tap.ready = True
    ataps[0]({"op": "update", "time": [2000], "values": {"v": [120.0]}, "seq": 11})
    ataps[0]({"op": "update", "time": [2000], "values": {"v": [90.0]}, "seq": 12})
    assert fired == []
    ataps[1]({"op": "update", "time": [2000], "values": {"v": [110.0]}, "seq": 11})
    assert fired == [(2000, 120.0)] and watch.bar(2000, False, seq=99) is None

    fired.clear()
    alert_fp = {
        "id": "al-fp", "frequency": "once_per_bar_close",
        "conditions": [
            {"left": {"kind": "alertcondition", "definition": {"source": "builtin", "id": "footprint"}, "params": {}, "condition": "stacked_buy"}, "op": "triggered"},
            {"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 102.0}},
        ],
    }
    w_fp = Watching(alerts_stub, alert_fp, BTC, watch, None, None, {})
    watch.watchings.append(w_fp)
    fp_tap = next(iter(w_fp.taps.values()))
    fp_tap.ready, fp_tap.times, fp_tap.values = True, [1000, 2000], {"alertcondition:stacked_buy": [0.0, 1.0]}
    w_fp.observe(2000, True)
    assert not fired and 2000 in w_fp._pending_closed
    for key, val in (("time", 2000), ("closeTime", 2060), ("open", 100.0), ("high", 105.0), ("low", 99.0), ("close", 104.0), ("volume", 5.0)):
        feed.columns[key].append(val)
    watch.on_appended(feed, 1)
    assert len(fired) == 1 and fired[0][0] == 2000


def test_watchlists_stream_reconnects_after_transient_error():
    async def main():
        attempts, reconnected = 0, asyncio.Event()

        class FakeSub:
            def __init__(self, fail: bool):
                self.fail, self.closed = fail, False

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

        async def subscribe(_name, _params, *, workspace=None):
            nonlocal attempts
            attempts += 1
            return FakeSub(fail=attempts == 1)

        wl = Watchlists(SimpleNamespace(ctx=SimpleNamespace(subscribe=subscribe)))
        wl.workspace_opened("w1")
        await asyncio.wait_for(reconnected.wait(), 5.0)
        assert attempts >= 2
        await wl.close()

    asyncio.run(main())


def test_alert_start_cancel_cleans_series_watch_and_watchlist_retry_isolates_member_failure(tmp_path):
    """Cancelled start() releases newly created SeriesWatch/feeds, and retry=True isolates member failures."""
    async def main():
        coins = [_coin(0), _coin(1)]
        market = FakeMarket(instruments=coins)
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        wl = market.add_watchlist("w1", "Two", [{"id": "s1", "name": "", "members": [{"instrument": coins[0]}, {"instrument": coins[1]}]}])

        orig_acquire = app.hub.acquire
        first_created, block_second, calls = asyncio.Event(), asyncio.Event(), 0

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
        await asyncio.sleep(0)
        assert len(app.alerts.watches) == 1
        app.alerts.stop(alert["id"])
        await asyncio.sleep(0.05)
        assert app.alerts.watches == {} and app.hub.feeds == {}

        app.hub.acquire = orig_acquire
        app.alerts.pause("w1", alert["id"], "manual", "paused for retry test")
        paused = app.alerts.get("w1", alert["id"])

        async def fail_coin0_retry(self_feed):
            if self_feed.instrument["instrumentId"] == coins[0]["instrumentId"]:
                raise ContractError("unavailable", "coin0 retry boom")

        orig_retry, Feed.retry = Feed.retry, fail_coin0_retry
        try:
            app.alerts.set_state("w1", alert["id"], paused["revision"], "active")
            await settle(lambda: alert["id"] not in app.alerts.starting)
            current = app.alerts.get("w1", alert["id"])
            assert current["state"] == "active" and (current.get("source") or {}).get("code") == "partial_source_failed"
            assert [w.member["instrumentId"] for w in app.alerts.running[alert["id"]]] == [coins[1]["instrumentId"]]
            assert len(app.alerts.watches) == 1
        finally:
            Feed.retry = orig_retry
        await app.close()

    asyncio.run(main())


def test_inflight_notify_does_not_resurrect_cleared_log_and_tap_trims_to_max_window(tmp_path):
    """Clearing a firing while notify() is in flight prevents update_fired from resurrecting it; Tap trims to MAX_BARS."""
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        deliver_started, allow_deliver = asyncio.Event(), asyncio.Event()

        class SlowNotifier:
            async def deliver(self, _channels, _title, _body, _nid, _workspace=None, _navigation=None):
                deliver_started.set()
                await allow_deliver.wait()
                return {"toast": "sent"}

        app.alerts.notifier = SlowNotifier()
        published, orig_publish = [], app.alerts.publish
        app.alerts.publish = lambda ws, item: (published.append((ws, item)), orig_publish(ws, item))

        event = {"id": "fi-race", "alertId": "al-1", "at": int(time.time() * 1000), "barTime": 1000,
                 "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "boom", "delivered": {}}
        alert = {"id": "al-1", "name": "Test", "channels": {"toast": True, "sound": False, "mobile": False}}
        app.store.add_fired("w1", event, "cond")
        task = asyncio.create_task(app.alerts.notify("w1", alert, dict(event)))
        await asyncio.wait_for(deliver_started.wait(), 5.0)
        assert await app.clear_alert_log("w1", AlertLogClear(id="fi-race")) == {"cleared": 1}
        published.clear()
        allow_deliver.set()
        await task
        assert published == [] and app.store.fired("w1", None, None, 50) == []
        await app.close()

    asyncio.run(main())

    watching_stub = SimpleNamespace(
        alert_id="al-trim", alerts=SimpleNamespace(source_changed_for=lambda _aid: None),
        rebase=lambda: None, observe=lambda *_args, **_kwargs: None,
    )
    tap = Tap(watching_stub, {"kind": "indicator", "definition": {"source": "builtin", "id": "sma"}, "output": "v"})
    tap({"op": "replace", "time": list(range(MAX_BARS)), "values": {"v": [1.0] * MAX_BARS}, "colors": {}})
    tap({"op": "append", "time": [MAX_BARS, MAX_BARS + 1], "values": {"v": [2.0, 3.0]}, "colors": {}})
    assert len(tap.times) == MAX_BARS and tap.times[0] == 2 and tap.times[-1] == MAX_BARS + 1
    assert len(tap.values["v"]) == MAX_BARS and tap.values["v"][-1] == 3.0


def test_feed_live_transient_drop_reconnects_without_pausing_alerts(tmp_path, monkeypatch):
    """An already-live feed auto-recovers from transient stream exceptions without pausing active alerts."""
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

        first.queue.put_nowait(ContractError("unavailable", "transient disconnect"))
        await settle(lambda: len(market.sessions) >= 2)
        second = market.sessions[-1]
        second.replace(flat(50))
        second.status("live")
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "active" and not second.closed)
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        # Repeated transient drops keep reconnecting with capped backoff without pausing active alerts.
        for i, sess in enumerate((second,), start=1):
            sess.queue.put_nowait(ContractError("unavailable", f"drop {i}"))
            await settle(lambda n=i + 2: len(market.sessions) >= n)
        market.sessions[-1].queue.put_nowait(ContractError("unavailable", "drop 2"))
        await settle(lambda: len(market.sessions) >= 4)
        market.sessions[-1].queue.put_nowait(ContractError("unavailable", "drop 3"))
        await settle(lambda: len(market.sessions) >= 5)
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        # A terminal error stops reconnecting and pauses the alert with source_failed.
        market.sessions[-1].queue.put_nowait(ContractError("forbidden", "access revoked"))
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        assert app.alerts.get("w1", alert["id"])["reason"]["code"] == "source_failed"
        await app.close()

    asyncio.run(main())


def test_alert_mobile_default_setting_flows_to_defaults_and_write_alert(tmp_path):
    """alertMobile defaults on only when at least one enabled configured channel exists and alertMobile is not disabled."""
    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        market.settings["alertSound"] = False
        market.settings["alertMobile"] = True

        # 1. Default alertMobile=True with no enabled+configured channels -> mobile resolves to False.
        market.notification_channels = [
            {"id": "disabled", "enabled": False, "configured": True},
            {"id": "unconfigured", "enabled": True, "configured": False},
        ]
        defaults_none = await app.read_alert_defaults("w1")
        assert (defaults_none["toast"], defaults_none["sound"], defaults_none["mobile"]) == (True, False, False)

        created_no_ch = await object_actions.write_alert(
            app,
            {"operation": {"op": "create", "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                           "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 100.0}}],
                           "frequency": "once"}},
            SimpleNamespace(workspace_id="w1"),
        )
        ch0 = created_no_ch["alert"]["channels"]
        assert (ch0["toast"], ch0["sound"], ch0["mobile"]) == (True, False, False)

        # 2. Enabling a configured channel in the same session flips live write_alert & read_alert_defaults mobile to True.
        market.notification_channels.append({"id": "tg1", "enabled": True, "configured": True})
        created_with_ch = await object_actions.write_alert(
            app,
            {"operation": {"op": "create", "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                           "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 100.0}}],
                           "frequency": "once"}},
            SimpleNamespace(workspace_id="w1"),
        )
        ch1 = created_with_ch["alert"]["channels"]
        assert (ch1["toast"], ch1["sound"], ch1["mobile"]) == (True, False, True)
        defaults_active = await app.read_alert_defaults("w1")
        assert (defaults_active["toast"], defaults_active["sound"], defaults_active["mobile"]) == (True, False, True)

        # 3. Explicitly turning alertMobile OFF suppresses mobile even when active channels exist.
        market.settings["alertMobile"] = False
        defaults_off = await app.read_alert_defaults("w1")
        assert (defaults_off["toast"], defaults_off["sound"], defaults_off["mobile"]) == (True, False, False)
        created_off = await object_actions.write_alert(
            app,
            {"operation": {"op": "create", "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                           "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 100.0}}],
                           "frequency": "once"}},
            SimpleNamespace(workspace_id="w1"),
        )
        ch2 = created_off["alert"]["channels"]
        assert (ch2["toast"], ch2["sound"], ch2["mobile"]) == (True, False, False)
        await app.close()

    asyncio.run(main())


def test_alert_notify_builds_workspace_and_navigation_for_series_and_watchlist(tmp_path):
    """Alert notifications include source workspace and target navigation (chart:<id> while symbol matches, else instrument:...)."""
    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)

        created_chart = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        chart_id = created_chart["chartId"]

        event_btc = {
            "id": "fi-1", "alertId": "al-1", "at": 1_700_000_000_000, "barTime": 1_700_000_000_000,
            "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "BTC crossed", "delivered": {},
        }
        alert_with_chart = {
            "id": "al-1", "name": "BTC Chart Alert",
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1m"), "chartId": chart_id},
            "channels": {"toast": True, "sound": False, "mobile": False},
        }
        app.store.add_fired("w1", event_btc, "cond")
        await app.alerts.notify("w1", alert_with_chart, dict(event_btc))
        assert app.alerts.notifier.deliveries[-1]["workspace"] == "w1"
        assert app.alerts.notifier.deliveries[-1]["navigation"] == {
            "workspaceId": "w1",
            "panel": "chart.main",
            "state": {"objectId": f"chart:{chart_id}"},
        }

        # Switch that chart's symbol to ETH -> navigation falls back to instrument:<btc>/1m instead of stale chart pane.
        await app.commit("w1", flow_commit(chart_id, 1, {"type": "selection.set", "instrumentId": ETH["instrumentId"]}))
        event_btc_2 = {**event_btc, "id": "fi-2"}
        app.store.add_fired("w1", event_btc_2, "cond")
        await app.alerts.notify("w1", alert_with_chart, dict(event_btc_2))
        assert app.alerts.notifier.deliveries[-1]["navigation"] == {
            "workspaceId": "w1",
            "panel": "chart.main",
            "state": {"objectId": f"instrument:{BTC['instrumentId']}/1m"},
        }

        # Series alert without chartId preserving non-default priceBasis and importId.
        custom_series = {**series_of(BTC, "1h"), "priceBasis": "mark", "importId": "imp-42"}
        alert_no_chart = {
            "id": "al-2", "name": "Mark Alert",
            "target": {"kind": "series", "instrument": BTC, "series": custom_series},
            "channels": {"toast": True, "sound": False, "mobile": False},
        }
        event_btc_3 = {**event_btc, "id": "fi-3", "alertId": "al-2"}
        app.store.add_fired("w1", event_btc_3, "cond")
        await app.alerts.notify("w1", alert_no_chart, dict(event_btc_3))
        assert app.alerts.notifier.deliveries[-1]["navigation"] == {
            "workspaceId": "w1",
            "panel": "chart.main",
            "state": {"objectId": f"instrument:{BTC['instrumentId']}/1h;basis=mark;import=imp-42"},
        }

        # Watchlist alert routes directly to the firing member instrument and alert timeframe.
        alert_wl = {
            "id": "al-3", "name": "Watchlist Alert",
            "target": {"kind": "watchlist", "watchlistId": "wl-1", "timeframe": "5m"},
            "channels": {"toast": True, "sound": False, "mobile": False},
        }
        event_eth = {
            "id": "fi-4", "alertId": "al-3", "at": 1_700_000_000_000, "barTime": 1_700_000_000_000,
            "instrumentId": ETH["instrumentId"], "symbol": "ETH/USDT", "message": "ETH crossed", "delivered": {},
        }
        app.store.add_fired("w1", event_eth, "cond")
        await app.alerts.notify("w1", alert_wl, dict(event_eth))
        assert app.alerts.notifier.deliveries[-1]["workspace"] == "w1"
        assert app.alerts.notifier.deliveries[-1]["navigation"] == {
            "workspaceId": "w1",
            "panel": "chart.main",
            "state": {"objectId": f"instrument:{ETH['instrumentId']}/5m"},
        }
        await app.close()

    asyncio.run(main())


def test_alert_notify_tracks_async_mobile_delivery_failure(tmp_path, monkeypatch):
    """When platform.notifications.read_delivery resolves to failed, Chart updates the alert log and republishes."""
    import modules.chart.backend.alerting as alerting_mod

    monkeypatch.setattr(alerting_mod, "MOBILE_DELIVERY_POLL_DELAYS", (0.01, 0.01, 0.01))

    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        published: list[tuple[str, dict]] = []
        orig_publish = app.alerts.publish

        def capture(workspace: str, message: dict) -> None:
            published.append((workspace, message))
            orig_publish(workspace, message)

        app.alerts.publish = capture

        polls: dict[str, list[dict]] = {
            "fi-fail": [
                {"deliveries": [{"channelId": "c1", "status": "pending"}]},
                {"deliveries": [{"channelId": "c1", "status": "failed", "error": "refused"}]},
            ],
            "fi-ok": [
                {"deliveries": [{"channelId": "c1", "status": "sent"}]},
            ],
        }

        class FakeCtx:
            async def call(self, action: str, payload: dict, **_kwargs):
                if action == "platform.notifications.channels":
                    return [{"id": "c1", "enabled": True, "configured": True}]
                if action == "platform.notifications.send":
                    return {"deliveries": [{"channelId": "c1", "status": "pending"}]}
                if action == "platform.notifications.read_delivery":
                    seq = polls[payload["notificationId"]]
                    return seq.pop(0) if len(seq) > 1 else seq[0]
                raise AssertionError(f"Unexpected action: {action}")

        app.alerts.notifier = alerting_mod.Notifier(FakeCtx())

        alert = {
            "id": "al-1",
            "name": "BTC Push Alert",
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1m")},
            "channels": {"toast": False, "sound": False, "mobile": True},
        }
        ev_fail = {
            "id": "fi-fail", "alertId": "al-1", "at": 1_700_000_000_000, "barTime": 1_700_000_000_000,
            "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "Failed push", "delivered": {},
        }
        ev_ok = {
            "id": "fi-ok", "alertId": "al-1", "at": 1_700_000_001_000, "barTime": 1_700_000_001_000,
            "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "Good push", "delivered": {},
        }
        app.store.add_fired("w1", ev_fail, "cond")
        app.store.add_fired("w1", ev_ok, "cond")

        await app.alerts.notify("w1", alert, dict(ev_fail))
        await app.alerts.notify("w1", alert, dict(ev_ok))
        assert len(app.alerts.tracking) == 2
        await settle(lambda: not app.alerts.tracking)

        stored = {row["id"]: row for row in app.store.fired("w1", None, None, 10)}
        assert stored["fi-fail"]["delivered"]["mobile"] == "failed"
        assert stored["fi-ok"]["delivered"]["mobile"] == "sent"
        fail_events = [msg["event"] for _ws, msg in published if msg.get("type") == "fired" and msg["event"]["id"] == "fi-fail"]
        assert fail_events[-1]["delivered"]["mobile"] == "failed"
        await app.close()

    asyncio.run(main())


def test_alert_fired_log_snapshots_name_and_timeframe_and_enriches_legacy_entries(tmp_path):
    """Fired log entries snapshot alertName & timeframe (surviving rename/delete), and legacy entries backfill from existing alerts."""
    async def main():
        market = FakeMarket(instruments=(BTC, ETH))
        wl = market.add_watchlist("w1", "Majors", [{"id": "s1", "name": "", "members": [{"instrument": ETH}]}])
        app = make(tmp_path, market)
        published, orig_publish = [], app.alerts.publish
        app.alerts.publish = lambda ws, item: (published.append((ws, item)), orig_publish(ws, item))
        app.workspace_opened("w1")
        created = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "5m")},
            "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
            "frequency": "once_per_bar",
            "name": "BTC 5m Long Signal",
            "message": "BTC/USDT Triggered",
        }}))
        wl_alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "watchlist", "watchlistId": wl["id"], "timeframe": "15m"},
            "conditions": [{"left": {"kind": "price"}, "op": "greater", "right": {"kind": "value", "value": 100}}],
            "frequency": "once_per_bar",
            "name": "Watchlist 15m Signal",
            "message": "Breakout",
        }}))
        await settle(lambda: len(app.alerts.running.get(created["id"], [])) == 1
                     and len(app.alerts.running.get(wl_alert["id"], [])) == 1)
        btc_session = await market.session(BTC["instrumentId"])
        eth_session = await market.session(ETH["instrumentId"])
        rows = flat(110)
        for sess in (btc_session, eth_session):
            sess.replace(rows[:100])
            sess.status("live")
            sess.update({**rows[100], "close": 101.0})
        await settle(lambda: len(app.store.fired("w1", created["id"], None, 10)) == 1
                     and len(app.store.fired("w1", wl_alert["id"], None, 10)) == 1)

        # Live workspace stream push carries snapshotted alertName and timeframe for both series and watchlist alerts.
        stream_fired = {
            msg["event"]["alertId"]: msg["event"]
            for _ws, msg in published if msg.get("type") == "fired"
        }
        assert stream_fired[created["id"]]["alertName"] == "BTC 5m Long Signal"
        assert stream_fired[created["id"]]["timeframe"] == "5m"
        assert stream_fired[wl_alert["id"]]["alertName"] == "Watchlist 15m Signal"
        assert stream_fired[wl_alert["id"]]["timeframe"] == "15m"

        now = int(time.time() * 1000)
        # Insert legacy fired entries (missing alertName & timeframe) plus an explicitly unnamed snapshot.
        legacy_same = {
            "id": "fi-legacy-existing", "alertId": created["id"], "at": now - 5_000, "barTime": now - 300_000,
            "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "BTC/USDT Triggered", "delivered": {},
        }
        legacy_wl = {
            "id": "fi-legacy-wl", "alertId": wl_alert["id"], "at": now - 7_000, "barTime": now - 900_000,
            "instrumentId": ETH["instrumentId"], "symbol": "ETH/USDT", "message": "ETH/USDT: Breakout", "delivered": {},
        }
        unnamed_snapshot = {
            "id": "fi-unnamed-snap", "alertId": created["id"], "alertName": None, "timeframe": "5m",
            "at": now - 8_000, "barTime": now - 300_000,
            "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "BTC/USDT Triggered", "delivered": {},
        }
        legacy_deleted = {
            "id": "fi-legacy-deleted", "alertId": "al-gone", "at": now - 10_000, "barTime": now - 600_000,
            "instrumentId": BTC["instrumentId"], "symbol": "BTC/USDT", "message": "Old msg", "delivered": {},
        }
        for row in (legacy_same, legacy_wl, unnamed_snapshot, legacy_deleted):
            app.store.add_fired("w1", row, "cond")

        # Rename the alert after firing: snapshots keep their trigger-time name (including None); legacy rows backfill current info.
        renamed = await app.update_alert("w1", AlertUpdate.model_validate({
            "alertId": created["id"], "revision": created["revision"],
            "spec": {"target": created["target"], "conditions": created["conditions"],
                     "frequency": "once_per_bar", "name": "BTC 5m Renamed", "message": "BTC/USDT Triggered"},
        }))
        log_page = await app.alert_log("w1", AlertLog(limit=50))
        by_id = {ev["id"]: ev for ev in log_page["events"]}
        synthetic_ids = {"fi-legacy-existing", "fi-legacy-wl", "fi-unnamed-snap", "fi-legacy-deleted"}
        live_ev = next(ev for ev in log_page["events"] if ev["id"] not in synthetic_ids and ev["alertId"] == created["id"])
        live_wl = next(ev for ev in log_page["events"] if ev["id"] not in synthetic_ids and ev["alertId"] == wl_alert["id"])
        assert live_ev["alertName"] == "BTC 5m Long Signal"
        assert live_ev["timeframe"] == "5m"
        assert live_wl["alertName"] == "Watchlist 15m Signal"
        assert live_wl["timeframe"] == "15m"
        assert by_id["fi-legacy-existing"]["alertName"] == "BTC 5m Renamed"
        assert by_id["fi-legacy-existing"]["timeframe"] == "5m"
        assert by_id["fi-legacy-wl"]["alertName"] == "Watchlist 15m Signal"
        assert by_id["fi-legacy-wl"]["timeframe"] == "15m"
        assert by_id["fi-unnamed-snap"]["alertName"] is None
        assert by_id["fi-unnamed-snap"]["timeframe"] == "5m"
        assert by_id["fi-legacy-deleted"]["alertName"] is None
        assert by_id["fi-legacy-deleted"]["timeframe"] is None

        # Delete the alert: the snapshotted firing still preserves its alertName and timeframe.
        app.alerts.delete("w1", renamed["id"])
        after_delete = {ev["id"]: ev for ev in (await app.alert_log("w1", AlertLog(limit=50)))["events"]}
        assert after_delete[live_ev["id"]]["alertName"] == "BTC 5m Long Signal"
        assert after_delete[live_ev["id"]]["timeframe"] == "5m"
        await app.close()

    asyncio.run(main())


def test_restarting_triggered_and_paused_alerts_clears_fired_bar_and_rejects_expired(tmp_path, monkeypatch):
    """Restarting a triggered or paused alert clears its bar dedup state so it can fire again on the current
    forming bar, while restarting an expired alert is rejected with invalid_input."""
    from modules.chart.backend import alerting
    clock = {"now": 10_000_000}
    monkeypatch.setattr(alerting, "now_ms", lambda: clock["now"])

    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        once_alert = await app.create_alert("w1", series_alert(BTC, op="crossing_up", frequency="once"))
        bar_alert = await app.create_alert("w1", series_alert(BTC, op="crossing_up", frequency="once_per_bar"))
        expiring_alert = await app.create_alert(
            "w1",
            series_alert(BTC, op="crossing_up", value=500.0, frequency="once", expiresAt=clock["now"] + 60_000),
        )
        session = await market.session(BTC["instrumentId"])
        rows = flat(60)
        session.replace(rows[:50])
        session.status("live")

        # Cross up on forming bar 50: both once_alert and bar_alert fire.
        session.update({**rows[50], "close": 95.0})
        session.update({**rows[50], "close": 105.0})
        await settle(
            lambda: app.alerts.get("w1", once_alert["id"])["state"] == "triggered"
            and len(app.store.fired("w1", bar_alert["id"], None, 10)) == 1
        )
        assert app.store.object("alert_fired_bar", once_alert["id"]) is not None
        assert app.store.object("alert_fired_bar", bar_alert["id"]) is not None

        # Restart triggered once_alert and pause->restart bar_alert on the SAME bar 50.
        once_cur = app.alerts.get("w1", once_alert["id"])
        restarted_once = await app.set_alert_state("w1", AlertState(alertId=once_alert["id"], revision=once_cur["revision"], state="active"))
        assert restarted_once["state"] == "active"
        assert app.store.object("alert_fired_bar", once_alert["id"]) is None

        bar_cur = app.alerts.get("w1", bar_alert["id"])
        paused_bar = await app.set_alert_state("w1", AlertState(alertId=bar_alert["id"], revision=bar_cur["revision"], state="paused"))
        restarted_bar = await app.set_alert_state("w1", AlertState(alertId=bar_alert["id"], revision=paused_bar["revision"], state="active"))
        assert restarted_bar["state"] == "active"
        assert app.store.object("alert_fired_bar", bar_alert["id"]) is None

        await settle(
            lambda: once_alert["id"] in app.alerts.running and bar_alert["id"] in app.alerts.running
            and not app.alerts.starting
        )
        # Re-cross on the SAME forming bar 50: both fire again because alert_fired_bar was cleared!
        session.update({**rows[50], "close": 95.0})
        session.update({**rows[50], "close": 106.0})
        await settle(
            lambda: len(app.store.fired("w1", once_alert["id"], None, 10)) == 2
            and len(app.store.fired("w1", bar_alert["id"], None, 10)) == 2
        )

        # Advance clock past expiration and verify restarting expired alert is rejected without mutating state/revision.
        clock["now"] += 120_000
        app.alerts.expire("w1", expiring_alert["id"])
        expired = app.alerts.get("w1", expiring_alert["id"])
        assert expired["state"] == "expired"
        with pytest.raises(ContractError) as exc:
            await app.set_alert_state("w1", AlertState(alertId=expired["id"], revision=expired["revision"], state="active"))
        assert exc.value.code == "invalid_input"
        after_reject = app.alerts.get("w1", expired["id"])
        assert after_reject["state"] == "expired" and after_reject["revision"] == expired["revision"]
        # Even if wall clock moves back before expiresAt, an already-expired alert cannot be restarted via set_state.
        clock["now"] -= 100_000
        with pytest.raises(ContractError) as exc_skew:
            await app.set_alert_state("w1", AlertState(alertId=expired["id"], revision=expired["revision"], state="active"))
        assert exc_skew.value.code == "invalid_input"
        assert app.alerts.get("w1", expired["id"])["state"] == "expired"
        await app.close()

    asyncio.run(main())


def test_batch_alert_operations_pause_restart_and_delete_inactive(tmp_path, monkeypatch):
    """pause_all pauses only active alerts; restart_inactive restarts paused/triggered alerts while skipping
    expired and tolerating per-alert failures; delete_inactive removes all non-active alerts."""
    from modules.chart.backend import alerting
    clock = {"now": 20_000_000}
    monkeypatch.setattr(alerting, "now_ms", lambda: clock["now"])

    async def main():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        active_1 = await app.create_alert("w1", series_alert(BTC, op="crossing_up", frequency="once_per_bar"))
        paused_2 = await app.create_alert("w1", series_alert(BTC, op="crossing_down", frequency="once_per_bar"))
        paused_2 = await app.set_alert_state("w1", AlertState(alertId=paused_2["id"], revision=paused_2["revision"], state="paused"))
        triggered_3 = await app.create_alert("w1", series_alert(BTC, op="greater", value=100.0, frequency="once"))
        expired_4 = await app.create_alert("w1", series_alert(BTC, op="less", value=50.0, frequency="once", expiresAt=clock["now"] + 10_000))

        # Create a drawing alert and then delete its drawing so restarting it raises ContractError.
        chart = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        await app.commit("w1", flow_commit(chart["chartId"], chart["revision"], {
            "type": "drawing.add",
            "value": {"id": "d-line", "tool": "hline", "paneId": "price", "points": [{"time": 60_000, "price": 100.0}]},
        }))
        broken_5 = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC), "chartId": chart["chartId"]},
            "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "crossing",
                            "right": {"kind": "drawing", "chartId": chart["chartId"], "drawingId": "d-line"}}],
            "frequency": "once",
        }}))
        latest_chart = app.charts.entry("w1", chart["chartId"])
        await app.commit("w1", flow_commit(chart["chartId"], latest_chart.revision, {"type": "drawing.delete", "id": "d-line"}))
        assert app.alerts.get("w1", broken_5["id"])["state"] == "paused"
        assert app.alerts.get("w1", broken_5["id"])["reason"]["code"] == "drawing_deleted"

        # Create a watchlist alert and then delete its watchlist so restarting it fails synchronously too.
        wl = market.add_watchlist("w1", "GoneList", [{"id": "s1", "name": "", "members": [{"instrument": BTC}]}])
        wl_broken_6 = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "watchlist", "watchlistId": wl["id"], "timeframe": "1m"},
            "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 999.0}}],
            "frequency": "once",
        }}))
        await settle(lambda: wl["id"] in [item["id"] for item in app.watchlists.all("w1")])
        market.delete_watchlist("w1", wl["id"])
        await settle(lambda: app.alerts.get("w1", wl_broken_6["id"])["state"] == "paused")
        assert app.alerts.get("w1", wl_broken_6["id"])["reason"]["code"] == "watchlist_deleted"

        # Trigger triggered_3 and expire expired_4.
        session = await market.session(BTC["instrumentId"])
        rows = flat(60)
        session.replace(rows[:50])
        session.status("live")
        session.update({**rows[50], "close": 105.0})
        await settle(lambda: app.alerts.get("w1", triggered_3["id"])["state"] == "triggered")
        clock["now"] += 20_000
        app.alerts.expire("w1", expired_4["id"])

        # 1. Pause all: only active_1 is currently active.
        paused_res = await app.pause_all_alerts("w1", wire.Empty())
        assert paused_res == {"paused": 1}
        assert app.alerts.get("w1", active_1["id"])["state"] == "paused"

        # 2. Restart all inactive: active_1, paused_2, triggered_3 restart; expired_4 skipped; broken_5 & wl_broken_6 fail cleanly.
        restart_res = await app.restart_inactive_alerts("w1", wire.Empty())
        assert restart_res == {"restarted": 3, "skippedExpired": 1, "failed": 2}
        assert app.alerts.get("w1", active_1["id"])["state"] == "active"
        assert app.alerts.get("w1", paused_2["id"])["state"] == "active"
        assert app.alerts.get("w1", triggered_3["id"])["state"] == "active"
        assert app.alerts.get("w1", expired_4["id"])["state"] == "expired"
        assert app.alerts.get("w1", broken_5["id"])["state"] == "paused"
        assert app.alerts.get("w1", wl_broken_6["id"])["state"] == "paused"
        assert app.alerts.get("w1", wl_broken_6["id"])["reason"]["code"] == "watchlist_deleted"

        # 3. Delete all inactive: removes expired_4, broken_5, wl_broken_6, keeps the 3 active alerts intact.
        deleted_res = await app.delete_inactive_alerts("w1", wire.Empty())
        assert deleted_res == {"deleted": 3}
        remaining_ids = {item["id"] for item in app.alerts.all("w1")}
        assert remaining_ids == {active_1["id"], paused_2["id"], triggered_3["id"]}
        await app.close()

    asyncio.run(main())
