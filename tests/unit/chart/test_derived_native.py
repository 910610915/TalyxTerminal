"""Native external derived_value indicators, alerts, AI parity, and PyneCore @<provider>/<key> parsing."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import actions, object_actions
from modules.chart.backend.app import ChartApp
from modules.chart.backend.derived import (
    PointsFeed,
    derived_of,
    parse_derived_id,
    parse_derived_suffix,
)
from modules.chart.backend.derived_native import (
    NativeDerivedManager,
    align_forming_point,
    align_points_to_bars,
)
from modules.chart.backend.document import COMMANDS, IndicatorRef
from modules.chart.backend.feeds import Hub
from modules.chart.backend.marketdata import Market
from modules.chart.backend.pine.engine import series_unavailable
from modules.chart.backend.pine.symbols import split_symbol
from modules.chart.backend.wire import AlertCreate
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, series_of
from tests.unit.chart.test_pine_engine import Collector, bars
from vocabulary.identity import instrument_id

MINUTE = 60_000
HOUR = 60 * MINUTE
T0 = 1_700_000_000_000 // HOUR * HOUR

BINANCE_BTC_PERP = {
    "identityVersion": 1,
    "venueId": "binance",
    "symbol": "BTC/USDT:USDT",
    "displaySymbol": "BTC/USDT:USDT",
    "marketType": "swap",
    "assetClass": "crypto",
    "base": "BTC",
    "quote": "USDT",
    "contractOrientation": "linear",
    "calendarId": "24_7",
    "adjustmentEligible": False,
}
BINANCE_BTC_PERP["instrumentId"] = instrument_id(BINANCE_BTC_PERP)

AAPL = {
    "identityVersion": 1,
    "venueId": "US",
    "symbol": "AAPL",
    "displaySymbol": "AAPL",
    "marketType": "spot",
    "assetClass": "equity",
    "currency": "USD",
    "contractOrientation": "none",
    "calendarId": "us_equity",
    "adjustmentEligible": True,
}
AAPL["instrumentId"] = instrument_id(AAPL)


def _provider_module(
    source_id: str = "assetfeed",
    *,
    module_id: str = "ext.assetfeed",
    enabled: bool = True,
    state: str = "ready",
    digest: str = "sha256:v1",
    pid: int = 1001,
) -> dict:
    return {
        "id": module_id,
        "enabled": enabled,
        "state": state,
        "digest": digest,
        "pid": pid,
        "manifest": {
            "provides": {
                "market.data_source": [
                    {"id": source_id, "descriptor": {"sourceIds": [source_id]}},
                ],
            },
        },
    }


def _sentiment_item(*, live: str = "realtime", periods: list[str] | None = None) -> dict:
    p = periods if periods is not None else ["1h", "1d"]
    return {
        "id": "assetfeed:sentiment",
        "provider": "assetfeed",
        "sourceId": "assetfeed",
        "sourceName": "AssetFeed",
        "key": "sentiment",
        "label": "Sentiment",
        "unit": "score",
        "description": "Crypto asset sentiment index",
        "binding": "asset",
        "defaultStyle": "line",
        "periods": p,
        "defaultTimeframe": p[0] if p else None,
        "live": live,
        "assetClasses": ["crypto"],
        "assets": ["BTC", "ETH"],
    }


def _fear_greed_item(*, live: str = "none") -> dict:
    return {
        "id": "assetfeed:fear_greed",
        "provider": "assetfeed",
        "sourceId": "assetfeed",
        "sourceName": "AssetFeed",
        "key": "fear_greed",
        "label": "Fear & Greed",
        "unit": None,
        "description": "Global market sentiment",
        "binding": "global",
        "defaultStyle": "area",
        "periods": ["1d"],
        "defaultTimeframe": "1d",
        "live": live,
    }


def _call(workspace: str = "w1", call_id: str = "c1"):
    return SimpleNamespace(workspace_id=workspace, call_id=call_id, run_id="r1")


async def _settle(steps: int = 30) -> None:
    for _ in range(steps):
        await asyncio.sleep(0)


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Condition did not become true within timeout")


def _make_bars(count: int, *, start: int = T0, step: int = MINUTE) -> list[dict]:
    raw = bars(count, 11)
    return [
        {**row, "time": start + idx * step, "closeTime": start + (idx + 1) * step}
        for idx, row in enumerate(raw)
    ]


# ── 1. Symbol parsing & PyneCore @<provider>/<key> ──


def test_split_symbol_and_derived_suffix_preserve_colons_and_builtins():
    assert split_symbol("US:AAPL") == ("US", "AAPL")
    assert split_symbol("BINANCE:BTC/USDT:USDT") == ("BINANCE", "BTC/USDT:USDT")
    assert split_symbol("MT5:Demo:EURUSD") == ("MT5:Demo", "EURUSD")
    assert split_symbol("MT5:Demo:EURUSD@assetfeed/sentiment") == ("MT5:Demo", "EURUSD@assetfeed/sentiment")
    assert split_symbol("OKX:BTC/USDT:USDT_OI") == ("OKX", "BTC/USDT:USDT_OI")
    assert split_symbol("OKX:BTC/USDT:USDT_FR") == ("OKX", "BTC/USDT:USDT_FR")
    assert split_symbol("OKX:BTC/USDT:USDT_MARK") == ("OKX", "BTC/USDT:USDT_MARK")
    assert split_symbol("OKX:BTC/USDT:USDT_INDEX") == ("OKX", "BTC/USDT:USDT_INDEX")

    # @<provider>/<key> stripped before splitting on ':'
    assert split_symbol("US:AAPL@assetfeed/sentiment") == ("US", "AAPL@assetfeed/sentiment")
    assert split_symbol("BINANCE:BTC/USDT:USDT@assetfeed/sentiment") == ("BINANCE", "BTC/USDT:USDT@assetfeed/sentiment")
    assert split_symbol("@assetfeed/fear_greed") == ("", "@assetfeed/fear_greed")

    assert parse_derived_suffix("@assetfeed/sentiment") == ("assetfeed", "sentiment")
    assert parse_derived_suffix("@bad/UPPER") is None
    assert parse_derived_id("assetfeed:sentiment") == ("assetfeed", "sentiment")
    assert parse_derived_id("bad") is None

    assert derived_of("US:AAPL@assetfeed/sentiment") == ("US:AAPL", "@assetfeed/sentiment")
    assert derived_of("BINANCE:BTC/USDT:USDT@assetfeed/sentiment") == ("BINANCE:BTC/USDT:USDT", "@assetfeed/sentiment")
    assert derived_of("@assetfeed/fear_greed") == ("", "@assetfeed/fear_greed")
    assert derived_of("OKX:BTC/USDT:USDT_OI") == ("OKX:BTC/USDT:USDT", "_OI")
    assert "assetfeed:sentiment" in series_unavailable("OKX:BTC/USDT@assetfeed/sentiment", "1D", "no source")
    assert "assetfeed:fear_greed" in series_unavailable("@assetfeed/fear_greed", "1D", "no source")


def test_points_feed_derived_value_supports_global_and_history_only():
    async def main():
        fake = FakeMarket(instruments=(BTC, AAPL))
        market = Market(fake)
        errors: list[str] = []
        feed = PointsFeed(
            market,
            BTC,
            "@assetfeed/fear_greed",
            "1d",
            errors.append,
            derived_timeframe="1d",
        )
        await feed.open()
        session = await fake.derived_session("assetfeed", "fear_greed")
        assert session.params["series"]["provider"] == "assetfeed"
        assert session.params["series"]["key"] == "fear_greed"
        assert session.params["series"]["timeframe"] == "1d"
        # history_only is stable and valid, not an error.
        session.status("history_only")
        session.replace_points({"time": [T0, T0 + 24 * HOUR], "value": [32.0, 58.0]})
        await _settle()
        assert not errors
        assert feed.ready.is_set()
        await feed.close()

    asyncio.run(main())


# ── 2. Strict no-lookahead alignment & replay isolation ──


def test_align_points_strict_no_lookahead_and_forming_isolation():
    opens = [1000, 2000, 3000, 4000]
    closes = [2000, 3000, 4000, 5000]
    # Points at 2000 (exact close of bar 0), 3500 (inside bar 2), 5001 (strictly future)
    p_times = [2000, 3500, 5001]
    p_vals = [10.0, 25.0, 99.0]

    aligned = align_points_to_bars(opens, closes, p_times, p_vals)
    # bar 0 closeTime=2000 includes point at 2000; bar 1 holds 10.0; bar 2 closeTime=4000 includes 3500;
    # bar 3 closeTime=5000 MUST NOT see point at 5001!
    assert aligned == [10.0, 10.0, 25.0, 25.0]

    # Bars before first point are None
    early = align_points_to_bars([500, 1000], [1000, 2000], [2000], [10.0])
    assert early == [None, 10.0]

    # Forming bar sees live_obs <= closeTime when allow_live=True, never when allow_live=False (replay)
    assert align_forming_point(4000, 5000, p_times, p_vals, (4500, 77.0), allow_live=True) == 77.0
    assert align_forming_point(4000, 5000, p_times, p_vals, (5001, 88.0), allow_live=True) == 25.0
    assert align_forming_point(4000, 5000, p_times, p_vals, (4500, 77.0), allow_live=False) == 25.0


# ── 3. NativeDerivedManager streaming, history_only, backfill, symbol switch & degradation ──


def test_native_derived_history_only_live_updates_and_left_scroll_backfill():
    async def main():
        fake = FakeMarket(instruments=(BTC, BINANCE_BTC_PERP, AAPL))
        fake.module_definitions = [_provider_module()]
        fake.derived_catalog_items = [_sentiment_item(live="realtime"), _fear_greed_item(live="none")]
        # Historical points earlier than initial session page for left-scroll backfill
        fake.derived_histories[("assetfeed", "sentiment")] = [
            {"time": T0 - 20 * MINUTE, "value": 11.0},
            {"time": T0 - 10 * MINUTE, "value": 22.0},
        ]
        market = Market(fake)
        hub = Hub(market)
        mgr = NativeDerivedManager(market)

        feed = await hub.acquire(BTC, market.default_series(BTC, "1m"))
        ohlcv = await fake.session(BTC["instrumentId"])
        initial_bars = _make_bars(10, start=T0, step=MINUTE)
        ohlcv.replace(initial_bars)
        await _settle()

        # Attach history_only global metric
        col_global = Collector()
        inst_global = await mgr.attach(feed, {"source": "derived", "id": "assetfeed:fear_greed"}, {"style": "area"}, col_global)
        s_global = await fake.derived_session("assetfeed", "fear_greed")
        s_global.status("history_only")
        s_global.replace_points({"time": [T0 + 2 * MINUTE], "value": [64.0]})
        await col_global.wait(1)
        assert col_global.items[0]["op"] == "replace"
        assert col_global.items[0]["values"]["value"][:1] == [None]
        assert col_global.items[0]["values"]["value"][1] == 64.0  # bar 1 closeTime == T0 + 2m

        # Attach live asset metric with has_more_before=True
        col_sent = Collector()
        inst_sent = await mgr.attach(
            feed,
            {"source": "derived", "id": "assetfeed:sentiment"},
            {"style": "histogram", "label": "Sentiment"},
            col_sent,
        )
        s_sent = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
        s_sent.status("live")
        s_sent.replace_points({"time": [T0 + 5 * MINUTE], "value": [50.0]}, has_more_before=True)
        await col_sent.wait(1)
        assert col_sent.items[0]["op"] == "replace"
        assert col_sent.items[0]["meta"][0]["style"] == "histogram"
        # Because initial bar 0 is T0 and earliest point is T0 + 5m, backfill runs automatically!
        await _wait_until(lambda: len(col_sent.items) >= 2 and col_sent.items[-1]["values"]["value"][0] == 22.0)
        assert col_sent.items[-1]["values"]["value"][0] == 22.0
        assert col_sent.items[-1]["values"]["value"][-1] == 50.0

        # Live forming bar update + derived update tick
        forming_bar = {
            "time": T0 + 10 * MINUTE,
            "closeTime": T0 + 11 * MINUTE,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 10.0,
        }
        before_count = len(col_sent.items)
        ohlcv.update(forming_bar)
        await col_sent.wait(before_count + 1)
        assert col_sent.items[-1]["op"] == "update"
        assert col_sent.items[-1]["values"]["value"] == [50.0]

        s_sent.observe({"time": T0 + 10 * MINUTE + 30_000, "value": 81.5})
        await col_sent.wait(before_count + 2)
        assert col_sent.items[-1]["op"] == "update"
        assert col_sent.items[-1]["values"]["value"] == [81.5]

        # Closed derived append + closed bar append (live_obs 81.5 must NOT leak into closed bar if stored is 72.0)
        s_sent.append_points({"time": [T0 + 11 * MINUTE], "value": [72.0]})
        await _settle()
        ohlcv.append([forming_bar])
        await _wait_until(lambda: any(it["op"] == "append" and it["values"]["value"] == [72.0] for it in col_sent.items))

        mgr.detach(inst_global, col_global)
        mgr.detach(inst_sent, col_sent)
        await hub.close()

    asyncio.run(main())


def test_chart_symbol_switch_degradation_recovery_and_provider_states(tmp_path):
    async def main():
        fake = FakeMarket(instruments=(BTC, BINANCE_BTC_PERP, AAPL))
        fake.module_definitions = [_provider_module()]
        fake.derived_catalog_items = [_sentiment_item(), _fear_greed_item()]
        app = ChartApp(fake, tmp_path / "data", tmp_path / "user")
        app.workspace_opened("w1")

        # 1. Create chart on okx:BTC/USDT with derived sentiment indicator
        created = await actions.write_chart(
            app,
            {
                "operation": {
                    "op": "create",
                    "symbol": "okx:BTC/USDT",
                    "timeframe": "1m",
                    "indicators": [{"name": "assetfeed:sentiment", "source": "derived"}],
                }
            },
            _call(),
        )
        chart_id = created["chartId"]
        stream = await app.chart_stream("w1", chart_id)

        received: list[dict] = []

        async def pump():
            async for item in stream:
                received.append(item)

        task = asyncio.create_task(pump())
        s_btc = await fake.session(BTC["instrumentId"])
        s_btc.replace(_make_bars(8))
        s_sent = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
        s_sent.replace_points({"time": [T0], "value": [42.0]})
        await _wait_until(lambda: any(m["type"] == "indicator" and m["values"].get("value") == [42.0] * 8 for m in received))

        # 2. Switch to cross-exchange binance:BTC/USDT:USDT (asset-bound metric stays covered!)
        rev = app.charts.entry("w1", chart_id).revision
        await app.charts.commit("w1", chart_id, rev, COMMANDS.validate_python([{"type": "selection.set", "instrumentId": BINANCE_BTC_PERP["instrumentId"]}]))
        s_bin = await fake.session(BINANCE_BTC_PERP["instrumentId"])
        s_bin.replace(_make_bars(8))
        s_sent_bin = await fake.derived_session("assetfeed", "sentiment", instrument_id=BINANCE_BTC_PERP["instrumentId"])
        s_sent_bin.replace_points({"time": [T0], "value": [55.0]})
        await _wait_until(lambda: any(m["type"] == "indicator" and m["values"].get("value") == [55.0] * 8 for m in received))

        # 3. Switch to uncovered US:AAPL -> document preserves indicator slot, emits symbol_not_covered
        rev = app.charts.entry("w1", chart_id).revision
        await app.charts.commit("w1", chart_id, rev, COMMANDS.validate_python([{"type": "selection.set", "instrumentId": AAPL["instrumentId"]}]))
        s_aapl = await fake.session(AAPL["instrumentId"])
        s_aapl.replace(_make_bars(8))
        await _wait_until(lambda: any(m["type"] == "indicator_error" and m["code"] == "symbol_not_covered" for m in received))
        doc = app.charts.entry("w1", chart_id).document
        assert any(ind.definition.source == "derived" and ind.definition.id == "assetfeed:sentiment" for ind in doc.indicators)

        # 4. Switch back to okx:BTC/USDT -> automatically restores plots!
        received.clear()
        rev = app.charts.entry("w1", chart_id).revision
        await app.charts.commit("w1", chart_id, rev, COMMANDS.validate_python([{"type": "selection.set", "instrumentId": BTC["instrumentId"]}]))
        s_btc2 = await fake.session(BTC["instrumentId"])
        s_btc2.replace(_make_bars(8))
        s_sent2 = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
        s_sent2.replace_points({"time": [T0], "value": [61.0]})
        await _wait_until(lambda: any(m["type"] == "indicator" and m["values"].get("value") == [61.0] * 8 for m in received))

        # 5. Provider disabled vs uninstalled: distinct error codes, document opens cleanly
        received.clear()
        fake.derived_catalog_items = []
        fake.module_definitions = [_provider_module(enabled=False, state="stopped")]
        await app.modules_changed()
        await _wait_until(lambda: any(m["type"] == "indicator_error" and m["code"] == "source_disabled" for m in received))

        received.clear()
        fake.module_definitions = []
        await app.modules_changed()
        await _wait_until(lambda: any(m["type"] == "indicator_error" and m["code"] == "source_uninstalled" for m in received))

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await app.close()

    asyncio.run(main())


# ── 4. Alert full lifecycle, anti-silent-failure, watchlist isolation & reload recovery ──


def test_derived_alert_pins_firing_placeholders_and_anti_silent_failure(tmp_path):
    async def main():
        fake = FakeMarket(instruments=(BTC, ETH, AAPL))
        fake.module_definitions = [_provider_module()]
        fake.derived_catalog_items = [_sentiment_item(live="realtime")]
        app = ChartApp(fake, tmp_path / "data", tmp_path / "user")
        app.workspace_opened("w1")
        await _settle()

        # 1. Pins never falsely mark derived alerts outdated
        alert = await app.create_alert(
            "w1",
            AlertCreate(
                spec={
                    "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1m")},
                    "conditions": [{
                        "left": {
                            "kind": "indicator",
                            "definition": {"source": "derived", "id": "assetfeed:sentiment"},
                            "params": {"label": "Sentiment", "style": "line"},
                            "output": "value",
                        },
                        "op": "crossing_up",
                        "right": {"kind": "value", "value": 60.0},
                    }],
                    "frequency": "once_per_bar",
                    "message": '{{ticker}} sent={{plot("Sentiment")}} p0={{plot_0}}',
                    "channels": {"toast": False, "sound": False, "mobile": False},
                }
            ),
        )
        assert alert["outdated"] is False
        app.alerts.check_health("w1")
        assert app.alerts.get("w1", alert["id"])["outdated"] is False

        # Feed bars + derived stream -> crosses 60 on realtime bar -> fires with placeholders!
        s_btc = await fake.session(BTC["instrumentId"])
        s_btc.replace(_make_bars(5, start=T0, step=MINUTE))
        s_btc.status("live")
        s_sent = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
        s_sent.status("live")
        s_sent.replace_points({"time": [T0], "value": [40.0]})
        await _settle(50)

        # Forming bar crosses 60 -> fires!
        bar5 = {"time": T0 + 5 * MINUTE, "closeTime": T0 + 6 * MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 5.0}
        s_btc.update(bar5)
        await _settle()
        s_sent.observe({"time": T0 + 5 * MINUTE + 15_000, "value": 75.5})
        await _wait_until(lambda: app.alerts.get("w1", alert["id"])["fireCount"] == 1)
        events = app.alerts.log("w1", alert["id"], None, 10)["events"]
        assert events[0]["message"] == "BTC/USDT sent=75.5 p0=75.5"

        # 2. Provider reload/upgrade (starting -> ready with new pid/digest): alert stays active and recovers!
        fake.derived_catalog_items = []
        fake.module_definitions = [_provider_module(state="starting", digest="sha256:v2", pid=2002)]
        await app.modules_changed()
        await _settle()
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        fake.derived_catalog_items = [_sentiment_item(live="realtime")]
        fake.module_definitions = [_provider_module(state="ready", digest="sha256:v2", pid=2002)]
        await app.modules_changed()
        s_sent_v2 = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
        assert s_sent_v2 is not s_sent
        s_sent_v2.status("live")
        s_sent_v2.replace_points({"time": [T0], "value": [45.0]})
        await _settle(40)
        bar6 = {"time": T0 + 6 * MINUTE, "closeTime": T0 + 7 * MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 5.0}
        s_btc.update(bar6)
        await _settle()
        s_sent_v2.observe({"time": T0 + 6 * MINUTE + 15_000, "value": 82.0})
        await _wait_until(lambda: app.alerts.get("w1", alert["id"])["fireCount"] == 2)

        # 3. Provider disabled -> IMMEDIATELY pauses alert with explicit source_disabled!
        fake.derived_catalog_items = []
        fake.module_definitions = [_provider_module(enabled=False, state="stopped")]
        await app.modules_changed()
        await _wait_until(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        paused = app.alerts.get("w1", alert["id"])
        assert paused["reason"]["code"] == "source_disabled"

        # 4. Provider uninstalled while another alert is active -> IMMEDIATELY pauses with source_uninstalled!
        fake.derived_catalog_items = [_sentiment_item(live="realtime")]
        fake.module_definitions = [_provider_module(enabled=True, state="ready")]
        alert2 = await app.create_alert(
            "w1",
            AlertCreate(
                spec={
                    "target": {"kind": "series", "instrument": ETH, "series": series_of(ETH, "1m")},
                    "conditions": [{
                        "left": {
                            "kind": "indicator",
                            "definition": {"source": "derived", "id": "assetfeed:sentiment"},
                            "params": {"label": "Sentiment"},
                            "output": "value",
                        },
                        "op": "greater",
                        "right": {"kind": "value", "value": 80.0},
                    }],
                    "frequency": "once_per_bar",
                    "message": "eth",
                    "channels": {"toast": False, "sound": False, "mobile": False},
                }
            ),
        )
        s_eth = await fake.session(ETH["instrumentId"])
        s_eth.replace(_make_bars(5))
        s_eth.status("live")
        s_sent_eth = await fake.derived_session("assetfeed", "sentiment", instrument_id=ETH["instrumentId"])
        s_sent_eth.replace_points({"time": [T0], "value": [30.0]})
        await _settle(40)
        assert app.alerts.get("w1", alert2["id"])["state"] == "active"

        fake.derived_catalog_items = []
        fake.module_definitions = []
        await app.modules_changed()
        await _wait_until(lambda: app.alerts.get("w1", alert2["id"])["state"] == "paused")
        assert app.alerts.get("w1", alert2["id"])["reason"]["code"] == "source_uninstalled"

        await app.close()

    asyncio.run(main())


def test_derived_watchlist_alert_isolates_uncovered_member_and_single_symbol_pauses(tmp_path):
    async def main():
        fake = FakeMarket(instruments=(BTC, AAPL))
        fake.module_definitions = [_provider_module()]
        fake.derived_catalog_items = [_sentiment_item(live="realtime")]
        wl = fake.add_watchlist(
            "w1",
            "Mixed",
            [{"id": "s1", "name": "", "members": [{"instrument": BTC}, {"instrument": AAPL}]}],
        )
        app = ChartApp(fake, tmp_path / "data", tmp_path / "user")
        app.workspace_opened("w1")
        await _settle()

        # 1. Watchlist alert with BTC (covered) + AAPL (uncovered): isolates AAPL, keeps BTC active and firing!
        wl_alert = await app.create_alert(
            "w1",
            AlertCreate(
                spec={
                    "target": {"kind": "watchlist", "watchlistId": wl["id"], "timeframe": "1m"},
                    "conditions": [{
                        "left": {
                            "kind": "indicator",
                            "definition": {"source": "derived", "id": "assetfeed:sentiment"},
                            "params": {"label": "Sentiment"},
                            "output": "value",
                        },
                        "op": "crossing_up",
                        "right": {"kind": "value", "value": 50.0},
                    }],
                    "frequency": "once_per_bar",
                    "message": "{{ticker}} crossed",
                    "channels": {"toast": False, "sound": False, "mobile": False},
                }
            ),
        )
        s_btc = await fake.session(BTC["instrumentId"])
        s_aapl = await fake.session(AAPL["instrumentId"])
        s_btc.replace(_make_bars(5))
        s_btc.status("live")
        s_aapl.replace(_make_bars(5))
        s_aapl.status("live")
        s_sent_btc = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
        s_sent_btc.status("live")
        s_sent_btc.replace_points({"time": [T0], "value": [30.0]})

        await _wait_until(
            lambda: (app.alerts.get("w1", wl_alert["id"]).get("source") or {}).get("code") == "partial_source_failed"
        )
        assert app.alerts.get("w1", wl_alert["id"])["state"] == "active"
        assert "AAPL" in app.alerts._watchlist_failures[wl_alert["id"]]

        # Covered BTC still fires!
        bar5 = {"time": T0 + 5 * MINUTE, "closeTime": T0 + 6 * MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 5.0}
        s_btc.update(bar5)
        await _settle()
        s_sent_btc.observe({"time": T0 + 5 * MINUTE + 10_000, "value": 65.0})
        await _wait_until(lambda: app.alerts.get("w1", wl_alert["id"])["fireCount"] == 1)

        # 2. Single-symbol alert on uncovered AAPL pauses immediately with symbol_not_covered
        aapl_alert = await app.create_alert(
            "w1",
            AlertCreate(
                spec={
                    "target": {"kind": "series", "instrument": AAPL, "series": series_of(AAPL, "1m")},
                    "conditions": [{
                        "left": {
                            "kind": "indicator",
                            "definition": {"source": "derived", "id": "assetfeed:sentiment"},
                            "params": {"label": "Sentiment"},
                            "output": "value",
                        },
                        "op": "greater",
                        "right": {"kind": "value", "value": 50.0},
                    }],
                    "frequency": "once_per_bar",
                    "message": "aapl",
                    "channels": {"toast": False, "sound": False, "mobile": False},
                }
            ),
        )
        s_aapl2 = await fake.session(AAPL["instrumentId"])
        s_aapl2.replace(_make_bars(5))
        await _wait_until(lambda: app.alerts.get("w1", aapl_alert["id"])["state"] == "paused")
        assert app.alerts.get("w1", aapl_alert["id"])["reason"]["code"] == "symbol_not_covered"

        await app.close()

    asyncio.run(main())


# ── 5. AI parity: read_indicator, write_chart, read_data, write_alert ──


def test_ai_actions_parity_for_derived_indicators(tmp_path):
    async def main():
        fake = FakeMarket(instruments=(BTC, AAPL))
        fake.module_definitions = [_provider_module()]
        fake.derived_catalog_items = [_sentiment_item(live="realtime"), _fear_greed_item(live="none")]
        app = ChartApp(fake, tmp_path / "data", tmp_path / "user")
        app.workspace_opened("w1")

        # read_indicator view=list & view=one
        listed = await actions.read_indicator(app, {"view": "list", "source": "derived"}, _call())
        ids = {item["name"] for item in listed["indicators"]}
        assert ids == {"assetfeed:sentiment", "assetfeed:fear_greed"}

        one = await actions.read_indicator(
            app,
            {"view": "one", "name": "assetfeed:sentiment", "source": "derived"},
            _call(),
        )
        assert one["source"] == "derived"
        assert one["outputs"] == ["value"]
        assert one["overlay"] is False
        assert one["binding"] == "asset"

        with pytest.raises(ContractError) as exc_src:
            await actions.read_indicator(
                app,
                {"view": "one", "name": "assetfeed:sentiment", "source": "derived", "includeSource": True},
                _call(),
            )
        assert exc_src.value.code == "unsupported"

        # write_chart op=create & op=edit
        created = await actions.write_chart(
            app,
            {
                "operation": {
                    "op": "create",
                    "symbol": "okx:BTC/USDT",
                    "timeframe": "1m",
                    "indicators": [{"name": "assetfeed:sentiment", "source": "derived", "params": {"style": "histogram"}}],
                }
            },
            _call(),
        )
        chart_id = created["chartId"]
        rev = created["revision"]
        edited = await actions.write_chart(
            app,
            {
                "operation": {
                    "op": "edit",
                    "chartId": chart_id,
                    "baseRevision": rev,
                    "changes": [{"kind": "indicator", "name": "assetfeed:fear_greed", "source": "derived"}],
                }
            },
            _call(),
        )
        assert edited["revision"] == rev + 1
        doc = app.charts.entry("w1", chart_id).document
        derived_inds = [i for i in doc.indicators if i.definition.source == "derived"]
        assert {i.definition.id for i in derived_inds} == {"assetfeed:sentiment", "assetfeed:fear_greed"}
        assert all(i.paneId != "price" for i in derived_inds)

        # read_data ad-hoc with source="derived"
        read_task = asyncio.create_task(
            actions.read_data(
                app,
                {
                    "symbol": "okx:BTC/USDT",
                    "timeframe": "1m",
                    "indicators": [{"name": "assetfeed:sentiment", "source": "derived"}],
                    "limit": 5,
                },
                _call(),
            )
        )
        s_btc = await fake.session(BTC["instrumentId"])
        s_btc.replace(_make_bars(5, start=T0, step=MINUTE))
        s_sent = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
        s_sent.replace_points({"time": [T0], "value": [37.5]})
        data = await read_task
        out_col = next(iter(data["indicators"][0]["outputs"]))
        assert out_col.endswith(".value")
        assert data["indicators"][0]["outputs"][out_col] == "Sentiment"
        col_idx = data["columns"].index(out_col)
        assert [row[col_idx] for row in data["rows"]] == [37.5] * 5

        # write_alert op=create with source="derived" (default output="value") and reject alertcondition/bad output
        alert_res = await object_actions.write_alert(
            app,
            {
                "operation": {
                    "op": "create",
                    "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                    "conditions": [{
                        "left": {"kind": "indicator", "name": "assetfeed:sentiment", "source": "derived"},
                        "op": "greater",
                        "right": {"kind": "value", "value": 50},
                    }],
                }
            },
            _call(),
        )
        left_out = alert_res["alert"]["conditions"][0]["left"]
        assert left_out["output"] == "value"
        assert left_out["source"] == "derived"
        assert left_out["name"] == "assetfeed:sentiment"

        with pytest.raises(ContractError) as exc_ac:
            await object_actions.write_alert(
                app,
                {
                    "operation": {
                        "op": "create",
                        "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                        "conditions": [{
                            "left": {
                                "kind": "alertcondition",
                                "name": "assetfeed:sentiment",
                                "source": "derived",
                                "condition": "spike",
                            },
                            "op": "triggered",
                        }],
                    }
                },
                _call(),
            )
        assert exc_ac.value.code == "invalid_input"

        with pytest.raises(ContractError) as exc_out:
            await object_actions.write_alert(
                app,
                {
                    "operation": {
                        "op": "create",
                        "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                        "conditions": [{
                            "left": {
                                "kind": "indicator",
                                "name": "assetfeed:sentiment",
                                "source": "derived",
                                "output": "wrong",
                            },
                            "op": "greater",
                            "right": {"kind": "value", "value": 50},
                        }],
                    }
                },
                _call(),
            )
        assert exc_out.value.code == "invalid_input"

        # Verify document IndicatorRef model accepts derived source cleanly
        ref = IndicatorRef(source="derived", id="assetfeed:sentiment")
        assert ref.source == "derived"

        await app.close()

    asyncio.run(main())


def test_review_regressions_global_pynecore_tf_late_attach_and_dedup(tmp_path):
    async def main():
        fake = FakeMarket(instruments=(BTC, AAPL))
        fake.module_definitions = [_provider_module()]
        fake.derived_catalog_items = [_sentiment_item(live="realtime"), _fear_greed_item(live="none")]

        # Enforce real Market read_derived_catalog behavior: rejecting unknown synthetic instrumentId!
        orig_call = fake.call
        catalog_reqs: list[dict] = []

        async def strict_call(action: str, payload: dict, *, workspace: str | None = None):
            if action == "market.read_derived_catalog":
                catalog_reqs.append(dict(payload))
                iid = payload.get("instrumentId")
                if iid is not None and iid not in (BTC["instrumentId"], AAPL["instrumentId"]):
                    raise ContractError("not_found", f"Unknown instrument {iid}")
            return await orig_call(action, payload, **({"workspace": workspace} if workspace is not None else {}))

        fake.call = strict_call  # type: ignore[assignment]
        app = ChartApp(fake, tmp_path / "data", tmp_path / "user")
        try:
            # 1. PyneCore global @assetfeed/fear_greed resolves 1h -> 1d via binding="global" (no synthetic instrumentId!)
            sec_task = asyncio.create_task(app.indicators.follow_secondary("@assetfeed/fear_greed", "60", None))
            s_glob = await fake.derived_session("assetfeed", "fear_greed")
            assert s_glob.params["series"]["timeframe"] == "1d"
            assert any(req.get("binding") == "global" and "instrumentId" not in req for req in catalog_reqs)
            sec_task.cancel()
            await asyncio.gather(sec_task, return_exceptions=True)

            # 2. Late attach during worker_restarted receives both replace AND worker_restarted,
            #    and unrelated module changes do not spam duplicate unavailable errors.
            feed = await app.hub.acquire(BTC, app.market.default_series(BTC, "1m"))
            s_btc = await fake.session(BTC["instrumentId"])
            s_btc.replace(_make_bars(5))
            await _settle()

            c1 = Collector()
            inst = await app.indicators.derived.attach(feed, {"source": "derived", "id": "assetfeed:sentiment"}, {}, c1)
            s_sent = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
            s_sent.replace_points({"time": [T0], "value": [55.0]})
            await c1.wait(1)

            fake.derived_catalog_items = []
            fake.module_definitions = [_provider_module(state="starting", digest="sha256:v2", pid=3003)]
            await app.modules_changed()
            await _wait_until(lambda: inst.error is not None and inst.error.get("code") == "worker_restarted")

            c2 = Collector()
            await app.indicators.derived.attach(feed, {"source": "derived", "id": "assetfeed:sentiment"}, {}, c2)
            assert [m["op"] for m in c2.items] == ["replace", "error"]
            assert c2.items[1]["code"] == "worker_restarted"

            # Disabled provider emits source_disabled ONCE; repeat unrelated module change does NOT duplicate
            fake.module_definitions = [_provider_module(enabled=False, state="stopped")]
            await app.modules_changed()
            await _wait_until(lambda: any(m["op"] == "error" and m["code"] == "source_disabled" for m in c2.items))
            err_count = sum(1 for m in c2.items if m["op"] == "error" and m["code"] == "source_disabled")
            await app.modules_changed()
            assert sum(1 for m in c2.items if m["op"] == "error" and m["code"] == "source_disabled") == err_count

            app.indicators.derived.detach(inst, c1)
            app.indicators.derived.detach(inst, c2)
            await app.hub.release(feed)
        finally:
            await app.close()

    asyncio.run(main())


def test_derived_late_backfill_updates_tap_silently_without_firing_or_corrupting_moving_window(tmp_path):
    """Late derived_value backfill revising already-closed bars updates stored Tap values WITHOUT
    replaying alerts, corrupting moving_up/moving_down windows, or dropping active forming state."""
    async def main():
        fake = FakeMarket(instruments=(BTC,))
        fake.module_definitions = [_provider_module()]
        fake.derived_catalog_items = [_sentiment_item(live="realtime")]
        app = ChartApp(fake, tmp_path / "data", tmp_path / "user")
        app.workspace_opened("w1")
        try:
            # 1) Alert on crossing_up 60 (already closed bars had 30; late backfill revises bar 2 to 90 -> MUST NOT fire!)
            cross_alert = await app.create_alert(
                "w1",
                AlertCreate(
                    spec={
                        "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1m")},
                        "conditions": [{
                            "left": {
                                "kind": "indicator",
                                "definition": {"source": "derived", "id": "assetfeed:sentiment"},
                                "params": {"label": "Sentiment"},
                                "output": "value",
                            },
                            "op": "greater",
                            "right": {"kind": "value", "value": 60.0},
                        }],
                        "frequency": "once_per_bar",
                        "message": "sent={{plot_0}}",
                        "channels": {"toast": False, "sound": False, "mobile": False},
                    }
                ),
            )
            # 2) Moving-up alert (amount=10 over 2 bars): backfill must NOT duplicate history deque entries!
            move_alert = await app.create_alert(
                "w1",
                AlertCreate(
                    spec={
                        "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1m")},
                        "conditions": [{
                            "left": {
                                "kind": "indicator",
                                "definition": {"source": "derived", "id": "assetfeed:sentiment"},
                                "params": {"label": "Sentiment"},
                                "output": "value",
                            },
                            "op": "moving_up",
                            "amount": 10.0,
                            "bars": 2,
                        }],
                        "frequency": "once_per_bar",
                        "message": "moved={{plot_0}}",
                        "channels": {"toast": False, "sound": False, "mobile": False},
                    }
                ),
            )
            s_btc = await fake.session(BTC["instrumentId"])
            s_btc.replace(_make_bars(5, start=T0, step=MINUTE))
            s_btc.status("live")
            s_sent = await fake.derived_session("assetfeed", "sentiment", instrument_id=BTC["instrumentId"])
            s_sent.status("live")
            s_sent.replace_points({"time": [T0], "value": [30.0]})
            await _settle(50)

            # Set an active forming bar (bar 5) below both thresholds (35.0: < 60, and 35 - 30 = 5 < 10)
            bar5 = {
                "time": T0 + 5 * MINUTE,
                "closeTime": T0 + 6 * MINUTE,
                "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 5.0,
            }
            s_btc.update(bar5)
            await _settle()
            s_sent.observe({"time": T0 + 5 * MINUTE + 5_000, "value": 35.0})
            await _settle()

            # Late historical backfill arrives for already-closed bar 2 (revising bars 2..4 to 85.0 > 60.0!)
            s_sent.append_points({"time": [T0 + 2 * MINUTE + 5_000], "value": [85.0]})
            await _settle(50)

            # Neither alert fired on the historical backfill!
            assert app.alerts.get("w1", cross_alert["id"])["fireCount"] == 0
            assert app.alerts.get("w1", move_alert["id"])["fireCount"] == 0

            # Stored Tap values WERE updated to 85.0, moving window reflects clean 3-bar tail [85, 85, 85],
            # and active forming bar 5 is still intact!
            cross_watching = app.alerts.running[cross_alert["id"]][0]
            cross_tap = next(iter(cross_watching.taps.values()))
            assert cross_tap.value("value", T0 + 2 * MINUTE, True) == 85.0
            assert cross_tap.forming is not None and cross_tap.forming[0] == bar5["time"]

            move_watching = app.alerts.running[move_alert["id"]][0]
            assert list(move_watching.rule.history[0]) == [85.0, 85.0, 85.0]

            # Real new bar 5 closes at 96.0 (96 - 85 = 11 >= 10, > 60) -> BOTH alerts fire normally!
            s_sent.append_points({"time": [T0 + 5 * MINUTE + 30_000], "value": [96.0]})
            s_btc.append([bar5])
            await _wait_until(
                lambda: app.alerts.get("w1", cross_alert["id"])["fireCount"] == 1
                and app.alerts.get("w1", move_alert["id"])["fireCount"] == 1
            )
        finally:
            await app.close()

    asyncio.run(main())


def test_points_feed_ignores_non_finite_values():
    from modules.chart.backend.derived import PointsFeed
    from modules.chart.backend.marketdata import Market

    market = Market(FakeMarket(instruments=(BTC,)))
    feed = PointsFeed(market, BTC, "@assetfeed/sentiment", "1m", lambda _msg: None)
    feed.add({
        "time": [1_700_000_000_000_000_000, 1_700_000_060_000_000_000, 1_700_000_120_000_000_000],
        "value": [float("nan"), float("inf"), 42.5],
    })
    assert feed.times == [1_700_000_120_000]
    assert feed.values == [42.5]
