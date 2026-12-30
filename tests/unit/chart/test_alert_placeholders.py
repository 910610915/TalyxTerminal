"""Unit tests for Chart alert title and message placeholder substitution."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from modules.chart.backend.alert_placeholders import (
    PlaceholderContext,
    PlotValue,
    format_clean_number,
    format_fixed,
    format_utc_iso,
    has_ticker_placeholder,
    render_template,
    resolve_exchange,
)
from modules.chart.backend.app import ChartApp
from modules.chart.backend.wire import AlertCreate
from tests.unit.chart.fake_market import BTC, FakeMarket, series_of


def _btc_instrument(**overrides):
    return {
        "instrumentId": "vi1_okx_btc",
        "identityVersion": 1,
        "venueId": "okx",
        "venueName": "OKX",
        "symbol": "BTC/USDT",
        "displaySymbol": "BTC/USDT",
        "marketType": "spot",
        "assetClass": "crypto",
        "base": "BTC",
        "quote": "USDT",
        "calendarId": "24_7",
        "adjustmentEligible": False,
        **overrides,
    }


def _mt5_instrument(**overrides):
    return {
        "instrumentId": "vi2_mt5_xau",
        "identityVersion": 2,
        "venueId": "mt5:MetaQuotes-Demo",
        "symbol": "XAUUSD",
        "displaySymbol": "XAUUSD",
        "marketType": "cfd",
        "assetClass": "precious_metal",
        "base": "XAU",
        "quote": "USD",
        "currency": "USD",
        "calendarId": "MT5:METAQUOTES-DEMO",
        "adjustmentEligible": False,
        **overrides,
    }


def test_placeholder_substitution_general_bar_currency_and_plots():
    bar_time = int(datetime(2026, 12, 11, 8, 40, 0, tzinfo=UTC).timestamp() * 1000)
    fired_at = int(datetime(2026, 12, 11, 8, 40, 12, 750000, tzinfo=UTC).timestamp() * 1000)
    ctx = PlaceholderContext(
        instrument=_btc_instrument(),
        interval="15m",
        bar_time=bar_time,
        fired_at=fired_at,
        bar={
            "time": bar_time,
            "open": 95100.1,
            "high": 95420.25,
            "low": 94980.0,
            "close": 95321.59999999999,
            "volume": 1234.5000000000002,
        },
        price_precision=2,
        plots=(
            PlotValue(id="rsi", title="RSI", value=71.23456789, precision=2),
            PlotValue(id="ema", title="EMA 20", value=95200.5, overlay=True),
            PlotValue(id="empty", title="Empty", value=None),
        ),
    )

    tpl = (
        "{{ticker}}@{{exchange}} {{interval}} t={{time}} now={{timenow}} "
        "O={{open}} H={{high}} L={{low}} C={{close}} V={{volume}} "
        "cur={{syminfo.currency}} base={{syminfo.basecurrency}} "
        "p0={{plot_0}} p1={{plot_1}} p2={{plot_2}} p9={{plot_9}} "
        'byTitle={{plot("RSI")}} byTitle2={{plot("EMA 20")}} miss={{plot("Other")}} '
        "unknown={{foo_bar}}"
    )
    rendered = render_template(tpl, ctx)
    assert rendered == (
        "BTC/USDT@OKX 15m t=2026-12-11T08:40:00Z now=2026-12-11T08:40:12Z "
        "O=95100.10 H=95420.25 L=94980.00 C=95321.60 V=1234.5 "
        "cur=USDT base=BTC "
        "p0=71.23 p1=95200.50 p2= p9= "
        "byTitle=71.23 byTitle2=95200.50 miss= "
        "unknown={{foo_bar}}"
    )


def test_mt5_exchange_and_missing_fields_and_price_only_plot_placeholders():
    mt5 = _mt5_instrument()
    assert resolve_exchange(mt5) == "MetaQuotes-Demo"
    assert resolve_exchange({**mt5, "venueName": "mt5:MetaQuotes-Demo"}) == "MetaQuotes-Demo"
    assert resolve_exchange({**mt5, "venueName": "MT5:ICMarkets-Live"}) == "ICMarkets-Live"
    assert resolve_exchange({**mt5, "venueName": "ICMarkets-Live"}) == "ICMarkets-Live"
    assert format_utc_iso(-1000) == "1969-12-31T23:59:59Z"

    equity = {
        "displaySymbol": "AAPL",
        "venueId": "US",
        "currency": "USD",
    }
    ctx = PlaceholderContext(
        instrument=equity,
        interval="1d",
        bar_time=int(datetime(2026, 12, 11, 14, 30, 0, tzinfo=UTC).timestamp() * 1000),
        fired_at=int(datetime(2026, 12, 11, 14, 35, 0, tzinfo=UTC).timestamp() * 1000),
        bar={"open": 225.0, "high": 227.5, "low": 224.0, "close": 226.75, "volume": None},
        price_precision=2,
        plots=(),
    )
    assert render_template(
        "{{exchange}}|{{syminfo.currency}}|{{syminfo.basecurrency}}|{{volume}}|{{plot_0}}|{{plot(\"RSI\")}}|{{keep_me}}",
        ctx,
    ) == "US|USD|||||{{keep_me}}"
    assert format_clean_number(1500000.0) == "1500000"
    assert format_clean_number(0.0000123) == "0.0000123"
    assert format_clean_number(-0.0) == "0"
    assert format_fixed(-0.000001, 2) == "0.00"
    assert format_utc_iso(None) == ""
    assert has_ticker_placeholder("Alert on {{ticker}}") is True
    assert has_ticker_placeholder("Price broke resistance") is False


def test_empty_plot_title_never_matches_untitled_plot_while_plot_index_resolves():
    bar_time = int(datetime(2026, 12, 11, 8, 40, 0, tzinfo=UTC).timestamp() * 1000)
    ctx = PlaceholderContext(
        instrument=_btc_instrument(),
        interval="15m",
        bar_time=bar_time,
        fired_at=bar_time,
        bar={"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
        price_precision=2,
        plots=(
            PlotValue(id="", title="", value=42.5),
            PlotValue(id="sig", title="Signal", value=77.25),
        ),
    )
    rendered = render_template('empty={{plot("")}}|spaces={{plot("   ")}}|p0={{plot_0}}|p1={{plot_1}}|sig={{plot("Signal")}}', ctx)
    assert rendered == "empty=|spaces=|p0=42.5|p1=77.25|sig=77.25"


def test_alert_fire_renders_title_message_watchlist_ticker_and_indicator_plots(tmp_path):
    async def scenario():
        market = FakeMarket()
        (tmp_path / "indicators").mkdir(exist_ok=True)
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        delivered: list[tuple[dict, str, str, str]] = []

        class RecordingNotifier:
            async def deliver(self, channels, title, body, event_id, workspace, navigation=None):
                delivered.append((dict(channels), title, body, event_id))
                return {"toast": "sent", "mobile": "sent"}

        app.alerts.notifier = RecordingNotifier()
        app.store.put_object("seeded", {"id": "w1"}, "w1")
        app.workspace_opened("w1")
        try:
            inst = BTC
            series = series_of(inst, "1h")
            # 1) Price-only alert with placeholders in BOTH title and message + unknown placeholder + plot placeholder
            spec = AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": inst, "series": series},
                "conditions": [
                    {"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 90.0}},
                ],
                "frequency": "once_per_bar",
                "name": "{{ticker}} {{interval}} @ {{exchange}}",
                "message": "Close={{close}} High={{high}} Vol={{volume}} Cur={{syminfo.currency}}/{{syminfo.basecurrency}} Time={{time}} Plot={{plot_0}} Keep={{custom}}",
                "channels": {"toast": True, "sound": False, "mobile": True},
            }}).spec.model_dump(mode="json")
            created = await app.alerts.create("w1", spec)
            for _ in range(100):
                if app.alerts.running.get(created["id"]):
                    break
                await asyncio.sleep(0.01)
            watchings = app.alerts.running[created["id"]]
            assert len(watchings) == 1
            watching = watchings[0]
            feed = watching.watch.feed
            bar_time = int(datetime(2026, 12, 11, 8, 0, 0, tzinfo=UTC).timestamp() * 1000)
            feed.price_format = {"precision": 2, "minMove": 0.01}
            feed.columns["time"] = [bar_time - 3_600_000, bar_time]
            feed.columns["closeTime"] = [bar_time - 1, bar_time + 3_599_999]
            feed.columns["open"] = [80.0, 91.5]
            feed.columns["high"] = [85.0, 99.125]
            feed.columns["low"] = [79.0, 90.0]
            feed.columns["close"] = [84.0, 98.4]
            feed.columns["volume"] = [100.0, 2500.0]
            feed.realtime = True
            watching.observe(bar_time, True)
            await asyncio.gather(*list(app.alerts.sending))

            assert len(delivered) == 1
            _, title, body, _ = delivered[0]
            assert title == "BTC/USDT 1h @ okx"
            assert body == "Close=98.40 High=99.13 Vol=2500 Cur=USDT/BTC Time=2026-12-11T08:00:00Z Plot= Keep={{custom}}"
            fired_items = app.store.fired("w1", created["id"], None, 10)
            assert fired_items[0]["alertName"] == title
            assert fired_items[0]["message"] == body

            # 2) Watchlist alert: without {{ticker}} keeps "{symbol}: " prefix; with {{ticker}} does NOT duplicate prefix.
            wl = market.add_watchlist("w1", "TestWL", [{"id": "s1", "name": "", "members": [{"instrument": inst}]}])
            wl_with_ticker = await app.alerts.create("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "watchlist", "watchlistId": wl["id"], "timeframe": "1h"},
                "conditions": [
                    {"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 90.0}},
                ],
                "frequency": "once_per_bar",
                "name": "WL {{ticker}}",
                "message": "{{ticker}} hit {{close}}",
                "channels": {"toast": True, "sound": False, "mobile": False},
            }}).spec.model_dump(mode="json"))
            wl_without_ticker = await app.alerts.create("w1", AlertCreate.model_validate({"spec": {
                "target": {"kind": "watchlist", "watchlistId": wl["id"], "timeframe": "1h"},
                "conditions": [
                    {"left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 90.0}},
                ],
                "frequency": "once_per_bar",
                "name": None,
                "message": "hit {{close}}",
                "channels": {"toast": True, "sound": False, "mobile": False},
            }}).spec.model_dump(mode="json"))
            for _ in range(100):
                if app.alerts.running.get(wl_with_ticker["id"]) and app.alerts.running.get(wl_without_ticker["id"]):
                    break
                await asyncio.sleep(0.01)
            bar_time2 = bar_time + 3_600_000
            feed.columns["time"].append(bar_time2)
            feed.columns["closeTime"].append(bar_time2 + 3_599_999)
            feed.columns["open"].append(98.4)
            feed.columns["high"].append(101.0)
            feed.columns["low"].append(98.0)
            feed.columns["close"].append(100.5)
            feed.columns["volume"].append(300.0)
            app.alerts.running[wl_with_ticker["id"]][0].observe(bar_time2, True)
            app.alerts.running[wl_without_ticker["id"]][0].observe(bar_time2, True)
            await asyncio.gather(*list(app.alerts.sending))

            by_body = {b: t_ for _, t_, b, _ in delivered[1:]}
            assert "BTC/USDT hit 100.50" in by_body
            assert by_body["BTC/USDT hit 100.50"] == "WL BTC/USDT"
            assert "BTC/USDT: hit 100.50" in by_body

            # 3) Indicator alert with {{plot("...")}} and {{plot_0}} / {{plot_1}}
            ind_spec = AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": inst, "series": series},
                "conditions": [
                    {
                        "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "macd"}, "params": {}, "output": "macd"},
                        "op": "greater",
                        "right": {"kind": "value", "value": 0.0},
                    },
                ],
                "frequency": "once_per_bar",
                "name": "MACD {{plot_0}}",
                "message": 'MACD={{plot("MACD")}} Sig={{plot("Signal")}} Hist={{plot_2}}',
                "channels": {"toast": True, "sound": False, "mobile": False},
            }}).spec.model_dump(mode="json")
            ind_alert = await app.alerts.create("w1", ind_spec)
            for _ in range(100):
                if app.alerts.running.get(ind_alert["id"]):
                    break
                await asyncio.sleep(0.01)
            ind_watching = app.alerts.running[ind_alert["id"]][0]
            tap = next(iter(ind_watching.taps.values()))
            tap({
                "op": "replace",
                "time": [bar_time],
                "meta": [
                    {"id": "macd", "kind": "plot", "title": "MACD", "precision": 2},
                    {"id": "signal", "kind": "plot", "title": "Signal", "precision": 2},
                    {"id": "hist", "kind": "plot", "title": "Histogram", "precision": 3},
                ],
                "values": {"macd": [-1.0], "signal": [-0.5], "hist": [-0.5]},
            })
            tap({
                "op": "append",
                "time": [bar_time2],
                "values": {"macd": [2.345], "signal": [1.1], "hist": [1.245]},
            })
            await asyncio.gather(*list(app.alerts.sending))

            _, ind_title, ind_body, _ = delivered[-1]
            assert ind_title == "MACD 2.35"
            assert ind_body == "MACD=2.35 Sig=1.10 Hist=1.245"
        finally:
            await app.close()

    asyncio.run(scenario())


def test_real_pine_overlay_indicator_plot_placeholder_uses_symbol_price_precision(tmp_path):
    """Real Pine overlay indicators (e.g. EMA) propagate overlay=True from worker -> Tap.plot_values so
    {{plot_0}} formats with the symbol's price precision (e.g. 4 decimals for FX) instead of 2."""
    async def scenario():
        market = FakeMarket()
        (tmp_path / "indicators").mkdir(exist_ok=True)
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        delivered: list[tuple[str, str]] = []

        class RecordingNotifier:
            async def deliver(self, channels, title, body, event_id, workspace, navigation=None):
                delivered.append((title, body))
                return {"toast": "sent"}

        app.alerts.notifier = RecordingNotifier()
        app.store.put_object("seeded", {"id": "w1"}, "w1")
        app.workspace_opened("w1")
        try:
            inst = BTC
            series = series_of(inst, "1m")
            ema_spec = AlertCreate.model_validate({"spec": {
                "target": {"kind": "series", "instrument": inst, "series": series},
                "conditions": [{
                    "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "ema"}, "params": {"period": 3}, "output": "ema"},
                    "op": "greater",
                    "right": {"kind": "value", "value": 1.0},
                }],
                "frequency": "once_per_bar",
                "name": "EMA {{plot_0}}",
                "message": "EMA={{plot_0}}",
                "channels": {"toast": True, "sound": False, "mobile": False},
            }}).spec.model_dump(mode="json")
            created = await app.alerts.create("w1", ema_spec)
            session = await market.session(inst["instrumentId"])
            base_t = 1_700_000_000_000
            hist_rows = [
                {
                    "time": base_t + i * 60_000,
                    "closeTime": base_t + (i + 1) * 60_000,
                    "open": 1.1234,
                    "high": 1.1240,
                    "low": 1.1230,
                    "close": 1.12345,
                    "volume": 100.0,
                }
                for i in range(10)
            ]
            session.replace(hist_rows)
            session.status("live")
            for _ in range(750):
                watchings = app.alerts.running.get(created["id"])
                if watchings and all(tap.ready for tap in watchings[0].taps.values()):
                    break
                await asyncio.sleep(0.02)
            watching = app.alerts.running[created["id"]][0]
            watching.watch.feed.price_format = {"precision": 4, "minMove": 0.0001}
            tap = next(iter(watching.taps.values()))
            assert tap.ready is True
            assert tap.overlay is True

            # Append a new closed bar -> EMA alert fires and formats {{plot_0}} with 4-decimal price precision!
            next_t = base_t + 10 * 60_000
            session.append([{
                "time": next_t,
                "closeTime": next_t + 60_000,
                "open": 1.12345,
                "high": 1.1250,
                "low": 1.1230,
                "close": 1.12345,
                "volume": 100.0,
            }])
            for _ in range(500):
                if delivered:
                    break
                await asyncio.sleep(0.02)
            await asyncio.gather(*list(app.alerts.sending))
            assert len(delivered) == 1
            title, body = delivered[0]
            assert title == "EMA 1.1235"
            assert body == "EMA=1.1235"
        finally:
            await app.close()

    asyncio.run(scenario())
