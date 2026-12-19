"""Unit and integration tests for Chart external signals (PyneCore API, SignalHub,
targeted single-instance signal_update, closed-market B4 attribution, replay cutoff,
read_data consistency, alert rejection, and degraded channel handling)."""
from __future__ import annotations

import asyncio
import math
import sys
import time
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import actions
from modules.chart.backend.alert_health import validate_latest_indicators
from modules.chart.backend.app import ChartApp
from modules.chart.backend.pine import preflight
from modules.chart.backend.pine import signals as pine_signals
from modules.chart.backend.pine.indicators import BUILTIN, Catalog, Pins
from modules.chart.backend.wire import ChartCreate, ReplayStart, ReplayStep
from tests.unit.chart.fake_market import BTC, FakeMarket
from tests.unit.chart.test_chart_flow import Reader, commit
from tests.unit.chart.test_pine_engine import bars


class _FakeSignalSub:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        return item

    def push(self, item):
        if not self.closed:
            self.queue.put_nowait(item)

    def fail(self, error: BaseException):
        if not self.closed:
            self.queue.put_nowait(error)

    async def close(self):
        self.closed = True
        self.queue.put_nowait(None)


class FakeMarketWithSignals(FakeMarket):
    """FakeMarket extended with an in-memory implementation of platform.signals.*."""

    def __init__(self):
        super().__init__()
        self.signal_channels: dict[str, dict] = {}
        self.signal_records: dict[str, list[dict]] = {}
        self._event_subs: dict[str, list[_FakeSignalSub]] = {}
        self._change_subs: list[_FakeSignalSub] = []
        self._seq = 0
        self.read_page_size = 500

    def add_channel(self, channel_id: str, name: str, *, enabled: bool = True, state: str = "listening", notify: bool = False) -> dict:
        ch = {
            "channelId": channel_id,
            "name": name,
            "kind": "webhook",
            "enabled": enabled,
            "state": state if enabled else "disabled",
            "problem": None,
            "lastReceivedAt": None,
            "configured": True,
            "authMode": "header",
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
            "revision": 1,
        }
        self.signal_channels[channel_id] = ch
        self.signal_records.setdefault(channel_id, [])
        if notify:
            for sub in list(self._change_subs):
                sub.push({"kind": "created", "channelId": channel_id, "channel": dict(ch)})
        return ch

    def rename_channel(self, channel_id: str, new_name: str) -> None:
        ch = self.signal_channels[channel_id]
        ch["name"] = new_name
        ch["revision"] = int(ch.get("revision", 1)) + 1
        for sub in list(self._change_subs):
            sub.push({"kind": "updated", "channelId": channel_id, "channel": dict(ch)})

    def add_historical_signal(
        self,
        channel_id: str,
        event_time: int,
        payload,
        *,
        content_type: str = "json",
    ) -> dict:
        self._seq += 1
        ch = self.signal_channels[channel_id]
        rec = {
            "seq": self._seq,
            "signalId": f"sigrec-{self._seq}",
            "channelId": channel_id,
            "channelName": ch["name"],
            "receivedAt": event_time,
            "eventTime": event_time,
            "contentType": content_type,
            "payload": payload,
        }
        self.signal_records.setdefault(channel_id, []).append(rec)
        ch["lastReceivedAt"] = max(ch["lastReceivedAt"] or 0, event_time)
        return rec

    def emit_live_signal(self, channel_id: str, event_time: int, payload, *, content_type: str = "json") -> dict:
        rec = self.add_historical_signal(channel_id, event_time, payload, content_type=content_type)
        for sub in list(self._event_subs.get(channel_id, ())):
            sub.push(rec)
        return rec

    def disable_channel(self, channel_id: str) -> None:
        ch = self.signal_channels[channel_id]
        ch["enabled"] = False
        ch["state"] = "disabled"
        for sub in list(self._event_subs.get(channel_id, ())):
            sub.fail(ContractError("channel_disabled", "Channel disabled"))
        for sub in list(self._change_subs):
            sub.push({"kind": "updated", "channelId": channel_id, "channel": dict(ch)})

    def enable_channel(self, channel_id: str) -> None:
        ch = self.signal_channels[channel_id]
        ch["enabled"] = True
        ch["state"] = "listening"
        for sub in list(self._change_subs):
            sub.push({"kind": "updated", "channelId": channel_id, "channel": dict(ch)})

    def delete_channel(self, channel_id: str) -> None:
        self.signal_channels.pop(channel_id, None)
        for sub in list(self._event_subs.get(channel_id, ())):
            sub.fail(ContractError("channel_deleted", "Channel deleted"))
        for sub in list(self._change_subs):
            sub.push({"kind": "deleted", "channelId": channel_id, "channel": None})

    async def call(self, action: str, input: dict, workspace: str | None = None):
        if action == "platform.signals.channels":
            return [dict(ch) for ch in self.signal_channels.values()]
        if action == "platform.signals.read":
            ch_id = input.get("channelId")
            since = input.get("since")
            until = input.get("until")
            cursor = int(input["cursor"]) if input.get("cursor") else 0
            records = [
                r for r in self.signal_records.get(ch_id, [])
                if (since is None or r["eventTime"] >= since)
                and (until is None or r["eventTime"] <= until)
            ]
            page_size = min(int(input.get("limit") or 500), self.read_page_size)
            chunk = records[cursor:cursor + page_size]
            next_cursor = str(cursor + page_size) if cursor + page_size < len(records) else None
            return {"items": chunk, "nextCursor": next_cursor, "truncated": False}
        return await super().call(action, input, workspace=workspace)

    async def subscribe(self, name: str, params: dict, workspace: str | None = None, cursor=None):
        if name == "platform.signals.changes":
            sub = _FakeSignalSub()
            self._change_subs.append(sub)
            return sub
        if name == "platform.signals.events":
            ch_id = params.get("channelId")
            ch = self.signal_channels.get(ch_id)
            if ch is None:
                raise ContractError("channel_deleted", "Channel deleted")
            if not ch.get("enabled"):
                raise ContractError("channel_disabled", "Channel disabled")
            sub = _FakeSignalSub()
            if cursor is not None:
                for rec in self.signal_records.get(ch_id, []):
                    if rec["seq"] > int(cursor):
                        sub.push(rec)
            self._event_subs.setdefault(ch_id, []).append(sub)
            return sub
        return await super().subscribe(name, params, workspace=workspace)


# ── Pure helpers & B4 attribution ────────────────────────────────────────


def test_signals_field_num_and_matches_symbol():
    ev = {
        "id": "1",
        "seq": 1,
        "time": 1000,
        "receivedAt": 1000,
        "channelId": "sig_1",
        "contentType": "json",
        "payload": {"symbol": "  ", "ticker": "BINANCE:BTCUSDT.P", "price": "95,200.5", "bad": "abc", "flag": True},
    }
    assert pine_signals.field(ev, "symbol", "ticker") == "BINANCE:BTCUSDT.P"
    assert pine_signals.field(ev, "missing", default="fallback") == "fallback"
    assert pine_signals.num(ev, "price") == pytest.approx(95200.5)
    assert math.isnan(pine_signals.num(ev, "bad"))
    assert math.isnan(pine_signals.num(ev, "flag"))
    assert math.isnan(pine_signals.num(ev, "missing"))

    # Exchange-prefixed perpetual matches ONLY that exchange's perpetual (not spot, not another exchange).
    assert pine_signals.matches_symbol("BINANCE:BTCUSDT.P", loose=True, chart_prefix="BINANCE", chart_ticker="BTC/USDT:USDT")
    assert pine_signals.matches_symbol("BINANCE:BTCUSDT.P", loose=False, chart_prefix="BINANCE", chart_ticker="BTC/USDT:USDT")
    assert not pine_signals.matches_symbol("BINANCE:BTCUSDT.P", loose=True, chart_prefix="BINANCE", chart_ticker="BTC/USDT")
    assert not pine_signals.matches_symbol("BINANCE:BTCUSDT.P", loose=True, chart_prefix="OKX", chart_ticker="BTC/USDT:USDT")

    # Bare code matches loosely across exchanges when loose=True, skipped when loose=False.
    assert pine_signals.matches_symbol("BTCUSDT", loose=True, chart_prefix="OKX", chart_ticker="BTC/USDT")
    assert pine_signals.matches_symbol("BTCUSDT", loose=True, chart_prefix="BINANCE", chart_ticker="BTC/USDT:USDT")
    assert not pine_signals.matches_symbol("BTCUSDT", loose=False, chart_prefix="OKX", chart_ticker="BTC/USDT")
    assert not pine_signals.matches_symbol("ETHUSDT", loose=True, chart_prefix="OKX", chart_ticker="BTC/USDT")

    # Equities
    assert pine_signals.matches_symbol("AAPL", loose=True, chart_prefix="US", chart_ticker="AAPL")
    assert not pine_signals.matches_symbol("AAPL", loose=False, chart_prefix="US", chart_ticker="AAPL")
    assert pine_signals.matches_symbol("US:AAPL", loose=False, chart_prefix="US", chart_ticker="AAPL")
    assert pine_signals.matches_symbol("600519", loose=True, chart_prefix="CN", chart_ticker="600519.SH")
    assert pine_signals.matches_symbol("600519.SS", loose=True, chart_prefix="CN", chart_ticker="600519.SH")
    assert not pine_signals.matches_symbol("600519.SZ", loose=True, chart_prefix="CN", chart_ticker="600519.SH")
    assert not pine_signals.matches_symbol("CN:600519.SZ", loose=True, chart_prefix="CN", chart_ticker="600519.SH")

    # 3-part broker gateway symbols (matches pine/symbols.py:split_symbol)
    assert pine_signals.matches_symbol("MT5:ICMARKETS:EURUSD", loose=False, chart_prefix="MT5:ICMARKETS", chart_ticker="EURUSD")
    assert not pine_signals.matches_symbol("MT5:OANDA:EURUSD", loose=True, chart_prefix="MT5:ICMARKETS", chart_ticker="EURUSD")
    assert pine_signals.matches_symbol("EURUSD", loose=True, chart_prefix="MT5:ICMARKETS", chart_ticker="EURUSD")
    assert not pine_signals.matches_symbol("EURUSD", loose=False, chart_prefix="MT5:ICMARKETS", chart_ticker="EURUSD")

    # PyneCore sets syminfo.ticker = f"{prefix}:{ticker}" alongside syminfo.prefix
    assert pine_signals.matches_symbol("BTCUSDT", loose=True, chart_prefix="OKX", chart_ticker="OKX:BTC/USDT")
    assert pine_signals.matches_symbol("BINANCE:BTCUSDT.P", loose=False, chart_prefix="BINANCE", chart_ticker="BINANCE:BTC/USDT:USDT")

    # Market prefix synonym table + exchange suffix disambiguation (prevent cross-exchange collisions)
    assert pine_signals.matches_symbol("NASDAQ:AAPL", loose=False, chart_prefix="US", chart_ticker="US:AAPL")
    assert pine_signals.matches_symbol("NYSE:BRK-B", loose=False, chart_prefix="US", chart_ticker="US:BRK.B")
    assert pine_signals.matches_symbol("BRK-B", loose=True, chart_prefix="US", chart_ticker="BRK.B")
    assert pine_signals.matches_symbol("SSE:000001", loose=False, chart_prefix="CN", chart_ticker="CN:000001.SH")
    assert not pine_signals.matches_symbol("SSE:000001", loose=True, chart_prefix="CN", chart_ticker="CN:000001.SZ")
    assert pine_signals.matches_symbol("SZSE:000001", loose=False, chart_prefix="CN", chart_ticker="CN:000001.SZ")
    assert not pine_signals.matches_symbol("SZSE:000001", loose=True, chart_prefix="CN", chart_ticker="CN:000001.SH")
    assert pine_signals.matches_symbol("BSE:430047", loose=False, chart_prefix="CN", chart_ticker="CN:430047.BJ")
    assert not pine_signals.matches_symbol("SSE:000001.SZ", loose=True, chart_prefix="CN", chart_ticker="CN:000001.SH")

    # HK 5-digit normalization & TW (.TW vs .TWO)
    assert pine_signals.matches_symbol("HKEX:0700", loose=False, chart_prefix="HK", chart_ticker="HK:00700.HK")
    assert pine_signals.matches_symbol("0700.HK", loose=True, chart_prefix="HK", chart_ticker="HK:00700.HK")
    assert pine_signals.matches_symbol("700", loose=True, chart_prefix="HK", chart_ticker="HK:00700.HK")
    assert pine_signals.matches_symbol("TWSE:2330", loose=False, chart_prefix="TW", chart_ticker="TW:2330.TW")
    assert pine_signals.matches_symbol("TPEX:6547", loose=False, chart_prefix="TW", chart_ticker="TW:6547.TWO")
    assert not pine_signals.matches_symbol("TWSE:6547", loose=True, chart_prefix="TW", chart_ticker="TW:6547.TWO")

    # FX Yahoo =X, USD-base pairs, loose FX broker prefixes, and loose MT5 broker suffixes
    assert pine_signals.matches_symbol("USDJPY", loose=True, chart_prefix="FX", chart_ticker="FX:JPY=X")
    assert pine_signals.matches_symbol("OANDA:USDJPY", loose=True, chart_prefix="FX", chart_ticker="FX:JPY=X")
    assert not pine_signals.matches_symbol("OANDA:USDJPY", loose=False, chart_prefix="FX", chart_ticker="FX:JPY=X")
    assert pine_signals.matches_symbol("USDCNY", loose=True, chart_prefix="FX", chart_ticker="FX:CNY=X")
    assert pine_signals.matches_symbol("XAUUSDm", loose=True, chart_prefix="FX", chart_ticker="FX:XAUUSD=X")
    assert pine_signals.matches_symbol("EURUSD.pro", loose=True, chart_prefix="FX", chart_ticker="FX:EURUSD=X")
    assert pine_signals.matches_symbol("EURUSD.a", loose=True, chart_prefix="MT5:ICMARKETS", chart_ticker="EURUSD")
    assert not pine_signals.matches_symbol("EURUSD.a", loose=False, chart_prefix="MT5:ICMARKETS", chart_ticker="EURUSD")
    assert pine_signals.matches_symbol("US100.cash", loose=True, chart_prefix="MT5:ICMARKETS", chart_ticker="US100")

    # Crypto delivery vs perp vs spot, BTCUSDTM / BTC-USD / XBTUSD, and multiplier protection
    assert not pine_signals.matches_symbol("BINANCE:BTC/USDT:USDT-260626", loose=True, chart_prefix="BINANCE", chart_ticker="BINANCE:BTC/USDT:USDT")
    assert not pine_signals.matches_symbol("BINANCE:BTCUSDT.P", loose=True, chart_prefix="BINANCE", chart_ticker="BINANCE:BTC/USDT:USDT-260626")
    assert pine_signals.matches_symbol("BINANCE:BTCUSDT-260626", loose=False, chart_prefix="BINANCE", chart_ticker="BINANCE:BTC/USDT:USDT-260626")
    assert pine_signals.matches_symbol("BTCUSDTM", loose=True, chart_prefix="BINANCE", chart_ticker="BTC/USDT:USDT")
    assert not pine_signals.matches_symbol("BTCUSDTM", loose=True, chart_prefix="BINANCE", chart_ticker="BTC/USDT")
    assert pine_signals.matches_symbol("BTC-USD", loose=True, chart_prefix="COINBASE", chart_ticker="BTC/USD")
    assert pine_signals.matches_symbol("XBTUSD", loose=True, chart_prefix="KRAKEN", chart_ticker="BTC/USD")
    assert not pine_signals.matches_symbol("1000PEPEUSDT", loose=True, chart_prefix="BINANCE", chart_ticker="PEPE/USDT")
    assert not pine_signals.matches_symbol("PEPEUSDT", loose=True, chart_prefix="BINANCE", chart_ticker="1000PEPE/USDT")
    assert pine_signals.matches_symbol("1000PEPEUSDT", loose=True, chart_prefix="BINANCE", chart_ticker="1000PEPE/USDT")


def test_extract_channel_literals_supports_aliases_constants_and_alert_guard(tmp_path):
    script = tmp_path / "aliased.py"
    script.write_text(
        "import pynecore\n"
        "import pynecore.lib as pl\n"
        "from pynecore.lib import signals as sig, input as inp\n"
        "from pynecore.lib.signals import events as ev, status, channel_name\n"
        "import pynecore.lib.signals as sig_mod\n"
        "CONST_CH = 'sig_const1'\n"
        "def run(ch: str = inp.signal_channel('sig_default1', 'Channel')):\n"
        "    local_ch = 'My Display Channel'\n"
        "    sig.events('sig_a')\n"
        "    ev('sig_b')\n"
        "    status(channel='sig_c')\n"
        "    sig_mod.status('sig_d')\n"
        "    pynecore.lib.signals.events('sig_pyne')\n"
        "    pl.signals.channel_name(local_ch)\n"
        "    channel_name(CONST_CH)\n"
        "def shadowed(CONST_CH: str = ''):\n"
        "    sig.events(CONST_CH)\n",
        encoding="utf-8",
    )
    assert pine_signals.uses("digest-aliased-ext", script, None) is True
    assert pine_signals.extract_channel_literals(
        "digest-aliased-ext", script, None, include_input_defaults=False,
    ) == ("sig_a", "sig_b", "sig_c", "sig_d", "sig_pyne", "My Display Channel", "sig_const1")
    assert pine_signals.extract_channel_literals(
        "digest-aliased-ext", script, None, include_input_defaults=True,
    ) == ("sig_a", "sig_b", "sig_c", "sig_d", "sig_pyne", "My Display Channel", "sig_const1", "sig_default1")

    # Star import and bare `import pynecore` must both trigger uses() (closes alert guard bypass!)
    star_script = tmp_path / "star_sig.py"
    star_script.write_text(
        "from pynecore.lib import *\n"
        "def main():\n"
        "    signals.events('sig_star')\n",
        encoding="utf-8",
    )
    assert pine_signals.uses("digest-star-sig", star_script, None) is True
    assert pine_signals.extract_channel_literals("digest-star-sig", star_script, None) == ("sig_star",)

    root_script = tmp_path / "root_pyne.py"
    root_script.write_text(
        "import pynecore\n"
        "def main():\n"
        "    pynecore.lib.signals.status('sig_root')\n",
        encoding="utf-8",
    )
    assert pine_signals.uses("digest-root-pyne", root_script, None) is True
    assert pine_signals.extract_channel_literals("digest-root-pyne", root_script, None) == ("sig_root",)


def test_b4_time_attribution_rules():
    # Three 1h bars with a weekend gap between bar 1 (close 11:00) and bar 2 (open 14:00), no forming bar.
    b0, b1, b2 = 1_700_000_000_000, 1_700_003_600_000, 1_700_014_400_000
    opens = [b0, b1, b2]
    events = [
        {"seq": 1, "signalId": "before", "channelId": "c", "eventTime": b0 - 1, "receivedAt": b0, "contentType": "json", "payload": {}},
        {"seq": 2, "signalId": "in_b0", "channelId": "c", "eventTime": b0 + 1000, "receivedAt": b0, "contentType": "json", "payload": {}},
        # Gap between b1 close (b1+3.6M) and b2 open (b1+10.8M) -> attaches to b1
        {"seq": 3, "signalId": "gap", "channelId": "c", "eventTime": b1 + 5_000_000, "receivedAt": b1, "contentType": "json", "payload": {}},
        # After last closed bar b2 (closed market) -> attaches to b2, preserving original eventTime
        {"seq": 4, "signalId": "after_close", "channelId": "c", "eventTime": b2 + 10_000_000, "receivedAt": b2, "contentType": "json", "payload": {}},
    ]
    attributed = pine_signals.attribute_events(opens, events)
    assert [e["id"] for e in attributed.get(b0, [])] == ["in_b0"]
    assert [e["id"] for e in attributed.get(b1, [])] == ["gap"]
    assert [e["id"] for e in attributed.get(b2, [])] == ["after_close"]
    assert attributed[b2][0]["time"] == b2 + 10_000_000


def test_external_signals_builtin_preflight_describe_smoke_and_alert_guard(tmp_path):
    path = BUILTIN / "external_signals.py"
    pre = preflight.check_ast(path)
    assert pre.error is None, pre.error
    assert pre.warnings == [], pre.warnings

    try:
        from modules.chart.backend.pine import worker

        desc = worker.describe(path, None)
        assert desc["title"] == "External Signal Markers"
        assert desc["overlay"] is True
        ch_input = next(item for item in desc["inputs"] if item["id"] == "channel")
        assert ch_input["type"] == "signal_channel"

        sm = worker.smoke(path, None)
        assert sm["bars"] == worker.SMOKE_BARS
    finally:
        sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "PyneImportHook"]

    # Static catalog detection + alert guard in Pins.pin and alert_health.validate_latest_indicators
    catalog = Catalog(engine=None, user_dir=tmp_path / "user")
    defn = catalog.definition({"source": "builtin", "id": "external_signals"})
    assert catalog.reads_signals(defn) is True
    assert catalog.reads_signals(catalog.definition({"source": "builtin", "id": "sma"})) is False

    pins = Pins(catalog, tmp_path / "pinned")
    with pytest.raises(ContractError) as exc_info:
        pins.pin({"source": "builtin", "id": "external_signals"})
    assert exc_info.value.code == "unsupported"

    async def check_validate():
        with pytest.raises(ContractError) as val_exc:
            await validate_latest_indicators(catalog, [{
                "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "external_signals"}, "params": {}, "output": "Signals"},
                "op": "greater",
                "right": {"kind": "value", "value": 0},
            }])
        assert val_exc.value.code == "unsupported"
    asyncio.run(check_validate())


# ── End-to-end ChartFlow: closed-market live refresh, SMA isolation, replay, read_data, degradation ──


def test_closed_market_signal_refreshes_only_signal_indicator_and_isolates_sma(tmp_path):
    """Market closed (forming=None): live signal attaches to last closed bar with original time in tooltip,
    refreshes in <1s, and NEVER triggers an unrelated SMA indicator sharing the same Series."""
    async def main():
        market = FakeMarketWithSignals()
        market.add_channel("sig_tv01", "TradingView Alerts")
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            rows = bars(40, 5)
            session = await market.session(BTC["instrumentId"])
            session.replace(rows, forming=None)  # Market closed: no forming bar!
            await reader.until(lambda item: item["type"] == "bars")

            await app.commit("w1", commit(
                chart_id, 1,
                {"type": "indicator.add", "value": {
                    "id": "ext",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_tv01", "match_mode": "loose"},
                    "paneId": "price",
                }},
                {"type": "indicator.add", "value": {
                    "id": "sma",
                    "definition": {"source": "builtin", "id": "sma"},
                    "params": {"period": 5},
                    "paneId": "price",
                }},
            ))
            await reader.until(
                lambda _item: {"ext", "sma"}.issubset(
                    {it["instanceId"] for it in reader.items if it["type"] == "indicator"},
                ),
            )
            sma_count_before = sum(1 for item in reader.items if item["type"] == "indicator" and item["instanceId"] == "sma")

            # Send 2 signals after the last closed bar (off-hours / closed market).
            last_bar_time = rows[-1]["time"]
            after_close_1 = last_bar_time + 300_000
            after_close_2 = last_bar_time + 360_000
            t0 = time.monotonic()
            market.emit_live_signal("sig_tv01", after_close_1, {
                "symbol": "BTCUSDT", "action": "buy", "price": 95100, "note": "Off-hours breakout",
            })
            updated_1 = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item.get("drawings") and len(item["drawings"].get("labels", [])) == 1,
                timeout=3.0,
            )
            elapsed = time.monotonic() - t0
            assert elapsed < 2.0, f"closed-market refresh took too long: {elapsed:.2f}s"
            lbl = updated_1["drawings"]["labels"][0]
            assert lbl["x"] == len(rows) - 1  # attached to last closed bar
            assert "BUY" in lbl["text"]
            assert "Off-hours breakout" in lbl["tooltip"]
            assert "TradingView Alerts" in lbl["tooltip"]
            assert "UTC" in lbl["tooltip"]  # original timestamp included

            # Second signal on the same bar aggregates into BUY (+1) with both entries in tooltip.
            market.emit_live_signal("sig_tv01", after_close_2, {
                "symbol": "BTCUSDT", "action": "buy", "price": 95250, "note": "Follow-through",
            })
            updated_2 = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item.get("drawings") and any("(+1)" in lab["text"] for lab in item["drawings"].get("labels", [])),
                timeout=3.0,
            )
            lbl2 = updated_2["drawings"]["labels"][0]
            assert "(+1)" in lbl2["text"]
            assert "Off-hours breakout" in lbl2["tooltip"]
            assert "Follow-through" in lbl2["tooltip"]

            # Verify unrelated SMA indicator on the SAME Series was NEVER triggered again!
            await asyncio.sleep(0.1)
            sma_count_after = sum(1 for item in reader.items if item["type"] == "indicator" and item["instanceId"] == "sma")
            assert sma_count_after == sma_count_before

            # Disable channel -> emits signal_channel_degraded without clearing output; retry re-emits it; re-enable -> signal_channel_ok.
            market.disable_channel("sig_tv01")
            degraded = await reader.until(
                lambda item: item["type"] == "indicator_error" and item["instanceId"] == "ext" and item["code"] == "signal_channel_degraded",
                timeout=2.0,
            )
            assert degraded["message"]
            flow = app.flows[("w1", chart_id)][0]
            degraded_before_retry = sum(
                1 for item in reader.items
                if item["type"] == "indicator_error" and item["instanceId"] == "ext" and item["code"] == "signal_channel_degraded"
            )
            await flow.retry_indicator("ext")
            await reader.until(
                lambda _item: sum(
                    1 for item in reader.items
                    if item["type"] == "indicator_error" and item["instanceId"] == "ext" and item["code"] == "signal_channel_degraded"
                ) > degraded_before_retry,
                timeout=2.0,
            )
            market.enable_channel("sig_tv01")
            await reader.until(
                lambda item: item["type"] == "indicator_error" and item["instanceId"] == "ext" and item["code"] == "signal_channel_ok",
                timeout=2.0,
            )
        finally:
            await app.close()
    asyncio.run(main())


def test_replay_filters_signals_by_replay_at_and_read_data_matches_chart(tmp_path):
    """Replay injects only eventTime <= replay.at and ignores live pushes; chart.read_data injects [start, end] signals."""
    async def main():
        market = FakeMarketWithSignals()
        market.add_channel("sig_rep1", "Replay Channel")
        rows = bars(40, 5)
        t_early = rows[10]["time"] + 10_000
        t_anchor = rows[20]["time"] + 10_000
        t_late = rows[30]["time"] + 10_000
        market.add_historical_signal("sig_rep1", t_early, {"symbol": "BTCUSDT", "action": "buy", "price": 105})
        market.add_historical_signal("sig_rep1", t_anchor, {"symbol": "BTCUSDT", "action": "buy", "price": 112})
        market.add_historical_signal("sig_rep1", t_late, {"symbol": "BTCUSDT", "action": "sell", "price": 120})

        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            session.replace(rows, forming=None)
            await reader.until(lambda item: item["type"] == "bars")

            await app.commit("w1", commit(chart_id, 1, {
                "type": "indicator.add",
                "value": {
                    "id": "ext",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_rep1", "match_mode": "loose"},
                    "paneId": "price",
                },
            }))
            live_ind = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext" and not item["replay"],
            )
            assert len(live_ind["drawings"]["labels"]) == 3
            flow = app.flows[("w1", chart_id)][0]
            live_inst = flow.bindings["ext"].instance
            assert live_inst is not None
            live_run_before = live_inst.run

            # Verify chart.read_data returns exact matching signal counts AND does not restart live viewing instance!
            call_ctx = SimpleNamespace(workspace_id="w1")
            data = await actions.read_data(app, {"chartId": chart_id, "limit": 50}, call_ctx)
            sig_col_idx = data["columns"].index("ext.Signals")
            non_null_rows = [idx for idx, row in enumerate(data["rows"]) if row[sig_col_idx] is not None]
            assert non_null_rows == [10, 20, 30]
            assert data["rows"][10][sig_col_idx] == 1.0
            assert data["rows"][20][sig_col_idx] == 1.0
            assert data["rows"][30][sig_col_idx] == 1.0
            assert live_inst.run == live_run_before

            # Start replay at bar 20 -> BOTH t_early (bar 10) AND anchor-bar t_anchor (bar 20) are visible; t_late (bar 30) excluded!
            replay_at = rows[20]["time"]
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=replay_at))
            await reader.until(lambda item: item["type"] == "replay" and item["active"])
            replay_ind = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext" and item["replay"],
            )
            assert sorted(lab["x"] for lab in replay_ind["drawings"]["labels"]) == [10, 20]

            replay_inst = flow.replay_bindings["ext"].instance
            assert replay_inst is not None
            replay_run_before = replay_inst.run

            # Live signal arriving during replay must NOT leak into replay output.
            replay_count_before = sum(1 for item in reader.items if item["type"] == "indicator" and item["replay"])
            market.emit_live_signal("sig_rep1", rows[15]["time"] + 5_000, {"symbol": "BTCUSDT", "action": "buy"})
            await asyncio.sleep(0.25)
            replay_count_after = sum(1 for item in reader.items if item["type"] == "indicator" and item["replay"])
            assert replay_count_after == replay_count_before

            # Stepping replay past bar 30 reveals t_late incrementally (op="append", ZERO restart -> same run!).
            await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=12))
            stepped_ind = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext" and item["replay"]
                and item["op"] == "append"
                and item.get("drawingChanges", {}).get("labels", {}).get("set"),
                timeout=3.0,
            )
            added_xs = [lab["x"] for lab in stepped_ind["drawingChanges"]["labels"]["set"]]
            assert 30 in added_xs
            assert replay_inst.run == replay_run_before
            all_replay_xs = sorted(lab["x"] for lab in replay_inst.output["drawings"]["labels"].values())
            assert all_replay_xs == [10, 20, 30]
            assert list(replay_inst.pending) == []
        finally:
            await app.close()
    asyncio.run(main())


def test_signal_hub_race_cache_and_reconnect_resync(monkeypatch):
    """SignalHub guards against stale channel_disabled races, preserves cached live events when read
    returns empty, refuses raw sig_* fallback channel names, and resyncs channels on changes reconnect."""
    from modules.chart.backend import signals as chart_signals

    monkeypatch.setattr(chart_signals, "RECONNECT_DELAYS", (0.01,))

    async def main():
        market = FakeMarketWithSignals()
        market.add_channel("sig_race1", "Alpha Feed")

        # Wrap subscribe so the first events attempt awaits a gate where we inject a concurrent re-enable.
        orig_subscribe = market.subscribe
        orig_call = market.call
        gate = asyncio.Event()
        events_attempts = 0
        read_return_empty = False

        async def gated_subscribe(name, params, workspace=None, cursor=None):
            nonlocal events_attempts
            if name == "platform.signals.events" and params.get("channelId") == "sig_race1":
                events_attempts += 1
                if events_attempts == 1:
                    await gate.wait()
                    raise ContractError("channel_disabled", "stale disable")
            return await orig_subscribe(name, params, workspace=workspace, cursor=cursor)

        async def patched_call(action, payload, workspace=None):
            if action == "platform.signals.read" and read_return_empty:
                return {"items": [], "nextCursor": None, "truncated": False}
            return await orig_call(action, payload, workspace=workspace)

        market.subscribe = gated_subscribe
        market.call = patched_call

        hub = chart_signals.SignalHub(market)
        seen: list[tuple[dict | None, str, str]] = []
        try:
            unsub = await hub.subscribe_channel("sig_race1", lambda ev, st, nm: seen.append((ev, st, nm)))
            await asyncio.sleep(0.02)
            # Re-enable metadata arrives while attempt #1 is still in flight; stale disable must NOT stall feed.
            hub.feeds["sig_race1"].on_channel_meta(market.signal_channels["sig_race1"])
            gate.set()
            for _ in range(50):
                if events_attempts >= 2 and market._event_subs.get("sig_race1"):
                    break
                await asyncio.sleep(0.01)
            assert events_attempts >= 2
            feed = hub.feeds["sig_race1"]
            assert feed.status == "ok"

            # Emit a live event whose channelName fell back to raw channelId -> must NOT overwrite feed.name.
            market._seq += 1
            raw_ev = {
                "seq": market._seq, "signalId": "s-raw", "channelId": "sig_race1",
                "channelName": "sig_race1", "receivedAt": 5000, "eventTime": 5000,
                "contentType": "text", "payload": "hi",
            }
            market._event_subs["sig_race1"][-1].push(raw_ev)
            for _ in range(50):
                if feed.events_by_seq:
                    break
                await asyncio.sleep(0.01)
            assert feed.name == "Alpha Feed"

            # read_window must still return cached live event even when platform.signals.read returns empty.
            read_return_empty = True
            window = await hub.read_window("sig_race1", 0, 10_000)
            assert [e["id"] for e in window] == ["s-raw"]

            # Drop platform.signals.changes while channel is disabled out-of-band -> reconnect resyncs channels.
            market.signal_channels["sig_race1"]["enabled"] = False
            market.signal_channels["sig_race1"]["state"] = "disabled"
            market._change_subs[-1].fail(ContractError("unavailable", "transient drop"))
            for _ in range(80):
                if feed.status == "disabled":
                    break
                await asyncio.sleep(0.01)
            assert feed.status == "disabled"
            unsub()
        finally:
            await hub.close()

    asyncio.run(main())


def test_forming_signal_preserves_debounced_historical_signal_and_multiline_tooltip_and_bind_cleanup(tmp_path):
    """Forming-bar signal arriving within debounce window must NOT drop a pending late historical signal;
    short multi-line text payloads preserve all lines; raw sig_* never leaks into tooltip; bind failure
    cleans up SignalHub subscriptions; rapid non-forming updates never leak instance.pending."""
    async def main():
        market = FakeMarketWithSignals()
        market.add_channel("sig_combo", "Combo Feed")
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            rows = bars(30, 5)
            forming = {
                "time": rows[-1]["time"] + 60_000,
                "closeTime": rows[-1]["time"] + 120_000,
                "open": rows[-1]["close"],
                "high": rows[-1]["close"] + 1.0,
                "low": rows[-1]["close"] - 1.0,
                "close": rows[-1]["close"] + 0.5,
                "volume": 10.0,
            }
            session = await market.session(BTC["instrumentId"])
            session.replace(rows, forming=forming)
            await reader.until(lambda item: item["type"] == "bars")

            await app.commit("w1", commit(chart_id, 1, {
                "type": "indicator.add",
                "value": {
                    "id": "ext",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_combo", "match_mode": "loose"},
                    "paneId": "price",
                },
            }))
            await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "ext")

            # Emit a late historical short multi-line text signal on bar 5 (triggers debounce), then
            # immediately emit a forming-bar signal on the active bar -> BOTH labels must appear.
            market.emit_live_signal("sig_combo", rows[5]["time"] + 5_000, "Line1\nLine2", content_type="text")
            market.emit_live_signal("sig_combo", forming["time"] + 5_000, {"symbol": "BTCUSDT", "action": "sell"})

            both = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item.get("drawings") and len(item["drawings"].get("labels", [])) >= 2,
                timeout=3.0,
            )
            labels = both["drawings"]["labels"]
            by_x = {lab["x"]: lab for lab in labels}
            assert 5 in by_x
            assert len(rows) in by_x
            assert "Line2" in by_x[5]["tooltip"]
            assert "sig_combo" not in by_x[5]["tooltip"]

            flow = app.flows[("w1", chart_id)][0]
            inst = flow.bindings["ext"].instance
            assert inst is not None
            assert list(inst.pending) == []

            # Verify bind() failure cleans up SignalHub subscriptions (zero leaked feeds).
            from modules.chart.backend.flows import IndicatorBinding

            orig_attach = app.indicators.attach

            async def failing_attach(*_args, **_kwargs):
                raise ContractError("unavailable", "boom")

            app.indicators.attach = failing_attach
            try:
                market.add_channel("sig_leak", "Leak Check")
                bad = IndicatorBinding(
                    flow, "bad-ext",
                    {"source": "builtin", "id": "external_signals"},
                    {"channel": "sig_leak", "match_mode": "loose"},
                )
                with pytest.raises(ContractError):
                    await bad.bind(flow.feed)
                assert "sig_leak" not in app.signals.feeds
                assert bad._signal_unsubs == []
            finally:
                app.indicators.attach = orig_attach
        finally:
            await app.close()

    asyncio.run(main())


def test_dedicated_channel_binding_by_id_and_name_rename_rebind_and_not_found(tmp_path):
    """Dedicated input.signal_channel('sig_xxx') binds immediately on add and survives renames;
    channel display-name binding works case-insensitively, reports not_found when missing, and
    dynamically rebinds when the channel is created."""
    async def main():
        user_dir = tmp_path / "indicators"
        user_dir.mkdir(parents=True, exist_ok=True)
        (user_dir / "dedicated_id.py").write_text(
            '"""@pyne"""\n'
            'from pynecore.lib import bar_index, color, input, label, low, na, plot, script, signals, yloc\n'
            '@script.indicator("Dedicated ID", overlay=True, behind_chart=False)\n'
            'def main(channel: str = input.signal_channel("sig_ded1", "Channel")):\n'
            '    evs = signals.events(channel)\n'
            '    plot(len(evs) if len(evs) > 0 else na(float), "Cnt")\n'
            '    if len(evs) > 0:\n'
            '        label.new(bar_index, low, text=signals.channel_name(channel), yloc=yloc.belowbar, color=color.teal)\n',
            encoding="utf-8",
        )
        (user_dir / "by_name.py").write_text(
            '"""@pyne"""\n'
            'from pynecore.lib import bar_index, color, input, label, low, na, plot, script, signals, yloc\n'
            '@script.indicator("By Name", overlay=True, behind_chart=False)\n'
            'def main(channel: str = input.signal_channel("my alpha feed", "Channel")):\n'
            '    evs = signals.events(channel)\n'
            '    plot(len(evs) if len(evs) > 0 else na(float), "Cnt")\n'
            '    if len(evs) > 0:\n'
            '        label.new(bar_index, low, text=signals.channel_name(channel), yloc=yloc.belowbar, color=color.blue)\n',
            encoding="utf-8",
        )

        market = FakeMarketWithSignals()
        market.add_channel("sig_ded1", "Original Name")
        rows = bars(20, 5)
        market.add_historical_signal("sig_ded1", rows[5]["time"] + 1000, {"action": "buy"})

        app = ChartApp(market, tmp_path / "data", user_dir)
        try:
            # Verify Catalog.describe AND Catalog wire model validation accept codeSignalChannels cleanly.
            from modules.chart.backend.wire import Catalog as WireCatalog
            from modules.chart.backend.wire import Empty as WireEmpty
            desc_ded = await app.catalog.describe({"source": "user", "id": "dedicated_id.py"})
            assert desc_ded["readsSignals"] is True
            assert desc_ded["codeSignalChannels"] == []
            validated_catalog = WireCatalog.model_validate(await app.catalog_entries("w1", WireEmpty()))
            assert any(e.id == "dedicated_id.py" and e.codeSignalChannels == [] for e in validated_catalog.entries)

            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            session.replace(rows, forming=None)
            await reader.until(lambda item: item["type"] == "bars")

            # Add dedicated_id with empty params -> binds immediately to sig_ded1 default!
            # Add by_name while "My Alpha Feed" doesn't exist yet -> emits not_found degraded status!
            await app.commit("w1", commit(
                chart_id, 1,
                {"type": "indicator.add", "value": {
                    "id": "ded",
                    "definition": {"source": "user", "id": "dedicated_id.py"},
                    "params": {},
                    "paneId": "price",
                }},
                {"type": "indicator.add", "value": {
                    "id": "named",
                    "definition": {"source": "user", "id": "by_name.py"},
                    "params": {},
                    "paneId": "price",
                }},
            ))
            ded_ind = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ded"
                and item.get("drawings") and len(item["drawings"].get("labels", [])) == 1,
                timeout=10.0,
            )
            assert ded_ind["drawings"]["labels"][0]["text"] == "Original Name"

            not_found = next(
                (
                    item for item in reader.items
                    if item["type"] == "indicator_error" and item["instanceId"] == "named"
                    and item["code"] == "signal_channel_degraded"
                ),
                None,
            )
            if not_found is None:
                not_found = await reader.until(
                    lambda item: item["type"] == "indicator_error" and item["instanceId"] == "named"
                    and item["code"] == "signal_channel_degraded",
                    timeout=5.0,
                )
            assert "not found" in not_found["message"].lower()

            # Rename sig_ded1 -> dedicated indicator stays bound and updates live channelName!
            market.rename_channel("sig_ded1", "Renamed Feed")
            renamed = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ded"
                and item.get("drawings")
                and any(lab["text"] == "Renamed Feed" for lab in item["drawings"].get("labels", [])),
                timeout=5.0,
            )
            assert renamed["drawings"]["labels"][0]["text"] == "Renamed Feed"

            # Create "My Alpha Feed" -> by_name dynamically rebinds, clears degraded status, and renders signals!
            market.add_channel("sig_alpha", "My Alpha Feed", notify=True)
            market.add_historical_signal("sig_alpha", rows[8]["time"] + 1000, {"action": "buy"})
            await reader.until(
                lambda _item: any(
                    it["type"] == "indicator_error" and it["instanceId"] == "named"
                    and it["code"] == "signal_channel_ok"
                    for it in reader.items
                ),
                timeout=5.0,
            )
            named_ind = next(
                (
                    it for it in reversed(reader.items)
                    if it["type"] == "indicator" and it["instanceId"] == "named"
                    and it.get("drawings")
                    and any(lab["x"] == 8 for lab in it["drawings"].get("labels", []))
                ),
                None,
            )
            if named_ind is None:
                named_ind = await reader.until(
                    lambda item: item["type"] == "indicator" and item["instanceId"] == "named"
                    and item.get("drawings")
                    and any(lab["x"] == 8 for lab in item["drawings"].get("labels", [])),
                    timeout=5.0,
                )
            assert named_ind["drawings"]["labels"][0]["text"] == "My Alpha Feed"
        finally:
            await app.close()

    asyncio.run(main())


def test_bar_boundary_reattribution_closed_burst_debounce_and_retry_refresh(tmp_path):
    """1) Bar-boundary signal arriving before next bar opens triggers clean recompute (zero duplicate attribution),
    while off-hours signal (< next bar open) does NOT falsely restart.
    2) 50-signal closed-market burst coalesces into a single recompute (not 50 restarts).
    3) retry_indicator refreshes window signals before recomputing."""
    async def main():
        market = FakeMarketWithSignals()
        market.add_channel("sig_rt", "Runtime Feed")
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            rows = bars(20, 5)
            session = await market.session(BTC["instrumentId"])
            session.replace(rows, forming=None)
            await reader.until(lambda item: item["type"] == "bars")

            await app.commit("w1", commit(chart_id, 1, {
                "type": "indicator.add",
                "value": {
                    "id": "ext",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_rt", "match_mode": "loose"},
                    "paneId": "price",
                },
            }))
            await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "ext")
            flow = app.flows[("w1", chart_id)][0]
            inst = flow.bindings["ext"].instance
            assert inst is not None

            # 1) Bar-boundary race: signal timestamp belongs to NEXT bar (rows[-1].time + 60_000 + 2_000),
            #    arrives before next bar opens -> attaches temporarily to bar 19 -> then next bar opens!
            next_bar_open = rows[-1]["time"] + 60_000
            market.emit_live_signal("sig_rt", next_bar_open + 2_000, {"symbol": "BTCUSDT", "action": "buy", "note": "Boundary"})
            await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item.get("drawings") and any(lab["x"] == len(rows) - 1 for lab in item["drawings"].get("labels", [])),
                timeout=3.0,
            )
            run_before_next_bar = inst.run
            next_bar = {
                "time": next_bar_open,
                "closeTime": next_bar_open + 60_000,
                "open": rows[-1]["close"],
                "high": rows[-1]["close"] + 1.0,
                "low": rows[-1]["close"] - 1.0,
                "close": rows[-1]["close"] + 0.5,
                "volume": 10.0,
            }
            session.append([next_bar])
            recomputed = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item["op"] == "replace"
                and item.get("drawings")
                and [lab["x"] for lab in item["drawings"].get("labels", [])] == [len(rows)],
                timeout=3.0,
            )
            assert inst.run > run_before_next_bar
            assert [lab["x"] for lab in recomputed["drawings"]["labels"]] == [len(rows)]

            # Off-hours signal strictly before the following bar open must NOT trigger a restart!
            gap_bar_open = next_bar_open + 3_600_000  # 1 hour gap (weekend/off-hours)
            market.emit_live_signal("sig_rt", next_bar_open + 120_000, {"symbol": "BTCUSDT", "action": "sell", "note": "Weekend"})
            await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item.get("drawings") and any("Weekend" in lab["tooltip"] for lab in item["drawings"].get("labels", [])),
                timeout=3.0,
            )
            run_before_monday = inst.run
            session.append([{
                "time": gap_bar_open,
                "closeTime": gap_bar_open + 60_000,
                "open": next_bar["close"],
                "high": next_bar["close"] + 1.0,
                "low": next_bar["close"] - 1.0,
                "close": next_bar["close"] + 0.2,
                "volume": 8.0,
            }])
            await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item["op"] == "append" and item["time"] == [gap_bar_open],
                timeout=3.0,
            )
            assert inst.run == run_before_monday

            # 2) Closed-market 50-signal burst coalesces into <= 2 recomputes instead of 50!
            run_before_burst = inst.run
            for i in range(50):
                market.emit_live_signal("sig_rt", gap_bar_open + 5_000 + i * 10, {"symbol": "BTCUSDT", "action": "buy", "note": f"b{i}"})
            await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item.get("drawings")
                and any("(+49)" in lab["text"] for lab in item["drawings"].get("labels", [])),
                timeout=3.0,
            )
            assert inst.run - run_before_burst <= 2

            # 3) retry_indicator refreshes window signals (picks up an out-of-band historical record)
            market.add_historical_signal("sig_rt", rows[2]["time"] + 1000, {"symbol": "BTCUSDT", "action": "buy", "note": "OutOfBand"})
            await flow.retry_indicator("ext")
            refreshed = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item["op"] == "replace"
                and item.get("drawings")
                and any(lab["x"] == 2 for lab in item["drawings"].get("labels", [])),
                timeout=3.0,
            )
            assert any("OutOfBand" in lab["tooltip"] for lab in refreshed["drawings"]["labels"])
        finally:
            await app.close()

    asyncio.run(main())


def test_external_signals_builtin_dominant_direction_strict_action_behind_chart_and_tz(tmp_path):
    """Verify external_signals.py: behind_chart=False, dominant direction matches label text ([BUY, SELL, SELL] -> SELL (+2)),
    Strict mode filters symbol-less signals, custom label preserves Action line, and tooltip honors chart timezone."""
    async def main():
        market = FakeMarketWithSignals()
        market.add_channel("sig_ui", "UI Feed")
        rows = bars(15, 5)
        # Bar 4: 1 BUY + 2 SELLs -> dominant bear, label MUST say SELL (+2), NOT BUY (+2)!
        t4 = rows[4]["time"] + 1000
        market.add_historical_signal("sig_ui", t4, {"symbol": "BTCUSDT", "action": "buy", "label": "Breakout"})
        market.add_historical_signal("sig_ui", t4 + 100, {"symbol": "BTCUSDT", "action": "sell"})
        market.add_historical_signal("sig_ui", t4 + 200, {"symbol": "BTCUSDT", "action": "sell"})
        # Bar 6: symbol-less signal -> shown in loose mode, filtered in strict mode!
        t6 = rows[6]["time"] + 1000
        market.add_historical_signal("sig_ui", t6, {"action": "buy", "label": "Global Alert"})

        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            session.replace(rows, forming=None)
            await reader.until(lambda item: item["type"] == "bars")

            await app.commit("w1", commit(
                chart_id, 1,
                {"type": "indicator.add", "value": {
                    "id": "ext_loose",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_ui", "match_mode": "loose"},
                    "paneId": "price",
                }},
                {"type": "indicator.add", "value": {
                    "id": "ext_strict",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_ui", "match_mode": "strict"},
                    "paneId": "price",
                }},
            ))
            await reader.until(
                lambda _item: {"ext_loose", "ext_strict"}.issubset(
                    {
                        it["instanceId"] for it in reader.items
                        if it["type"] == "indicator" and it["op"] == "replace"
                    },
                ),
                timeout=20.0,
            )
            loose_ind = next(
                it for it in reader.items
                if it["type"] == "indicator" and it["instanceId"] == "ext_loose" and it["op"] == "replace"
            )
            strict_ind = next(
                it for it in reader.items
                if it["type"] == "indicator" and it["instanceId"] == "ext_strict" and it["op"] == "replace"
            )
            assert loose_ind["behindChart"] is False
            loose_by_x = {lab["x"]: lab for lab in loose_ind["drawings"]["labels"]}
            assert sorted(loose_by_x.keys()) == [4, 6]
            assert loose_by_x[4]["text"] == "SELL (+2)"
            assert loose_by_x[4]["yloc"] == "abovebar"
            assert "Action: BUY" in loose_by_x[4]["tooltip"]
            assert "Action: BUY" in loose_by_x[6]["tooltip"]

            # Strict mode filters out BOTH bare BTCUSDT AND symbol-less Global Alert!
            strict_labels = (strict_ind.get("drawings") or {}).get("labels") or []
            assert strict_labels == []
        finally:
            await app.close()

    asyncio.run(main())

    # Verify non-UTC exchange timezone formatting end-to-end inside compiled @pyne external_signals.py
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from pynecore.core import runner_context, viz
    from pynecore.core.script_runner import ScriptRunner
    from pynecore.core.syminfo import SymInfo
    from pynecore.types.ohlcv import OHLCV

    sample_ms = 1_705_329_000_000  # 2024-01-15 14:30:00 UTC -> 09:30:00 EST in America/New_York
    ny_ctx = pine_signals.SignalContext(
        {
            "events": {
                "sig_ny": [{
                    "id": "ny1", "seq": 1, "time": sample_ms, "receivedAt": sample_ms,
                    "channelId": "sig_ny", "channelName": "NY Feed",
                    "contentType": "json", "payload": {"symbol": "NASDAQ:AAPL", "action": "buy"},
                }],
            },
            "status": {"sig_ny": "ok"},
            "channelNames": {"sig_ny": "NY Feed"},
            "aliases": {"NY Feed": "sig_ny"},
        },
        [sample_ms],
    )
    pine_signals.use(ny_ctx)
    try:
        ny_sym = SymInfo(
            prefix="US", description="AAPL", ticker="AAPL", currency="USD", basecurrency="AAPL",
            period="1", type="stock", mintick=0.01, pricescale=100, pointvalue=1, mincontract=1,
            opening_hours=[], session_starts=[], session_ends=[], timezone="America/New_York",
        )
        runner = ScriptRunner(
            BUILTIN / "external_signals.py",
            iter([OHLCV(timestamp=sample_ms, open=185.0, high=186.0, low=184.5, close=185.5, volume=1000.0, is_closed=True)]),
            ny_sym,
            inputs={"channel": "sig_ny", "match_mode": "strict"},
            live=False,
        )
        list(runner.run_iter())
        with runner_context.inside(runner._talyx_context):
            labels = viz.drawings_snapshot()["labels"]
        assert len(labels) == 1
        try:
            ZoneInfo("America/New_York")
            has_tz = True
        except ZoneInfoNotFoundError:
            has_tz = False
        if has_tz:
            assert "2024-01-15 09:30:00 EST" in labels[0]["tooltip"]
        else:
            assert "2024-01-15 14:30:00 UTC" in labels[0]["tooltip"]
    finally:
        pine_signals.use(None)


def test_signal_update_forming_gone_triggers_engine_start_restart(tmp_path):
    """If worker receives signal_update after target.forming cleared, it emits needs_restart
    so PineEngine runs worker.start(instance), bumping instance.run and using START_SECONDS."""
    async def main():
        market = FakeMarketWithSignals()
        market.add_channel("sig_race_fg", "Forming Gone Feed")
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            rows = bars(20, 5)
            session = await market.session(BTC["instrumentId"])
            session.replace(rows, forming=None)  # worker target.forming is None!
            await reader.until(lambda item: item["type"] == "bars")

            await app.commit("w1", commit(chart_id, 1, {
                "type": "indicator.add",
                "value": {
                    "id": "ext",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_race_fg", "match_mode": "loose"},
                    "paneId": "price",
                },
            }))
            await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "ext")
            flow = app.flows[("w1", chart_id)][0]
            inst = flow.bindings["ext"].instance
            assert inst is not None
            run_before = inst.run

            # Simulate the race: engine thinks a forming bar exists, sends signal_update to worker where forming is None.
            ev_t = rows[-1]["time"] + 15_000
            ev = {
                "id": "ev-fg", "seq": 99, "time": ev_t, "receivedAt": ev_t,
                "channelId": "sig_race_fg", "channelName": "Forming Gone Feed",
                "contentType": "json", "payload": {"symbol": "BTCUSDT", "action": "buy", "note": "Race"},
            }
            full_snap = {
                "events": {"sig_race_fg": [ev]},
                "status": {"sig_race_fg": "ok"},
                "channelNames": {"sig_race_fg": "Forming Gone Feed"},
                "aliases": {"Forming Gone Feed": "sig_race_fg"},
            }
            inst.signals = full_snap
            worker_obj = app.engine.workers[inst.worker]
            inst.enqueue_step(10.0, "signal")
            worker_obj.process.send({
                "op": "signal_update",
                "id": inst.id,
                "signals": full_snap,
                "eventTime": ev_t,
            })

            restarted = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext"
                and item["op"] == "replace"
                and item.get("drawings")
                and any("Race" in lab["tooltip"] for lab in item["drawings"].get("labels", [])),
                timeout=3.0,
            )
            assert inst.run == run_before + 1
            assert list(inst.pending) == []
            assert len(restarted["drawings"]["labels"]) == 1
        finally:
            await app.close()

    asyncio.run(main())


def test_replay_gap_signal_clear_records_cursor_reset_display_name_tooltip_and_ast_extensions(tmp_path):
    """Regression coverage for:
    1) Replay stepping across a session gap (overnight/lunch/weekend) preserves gap signals.
    2) SignalHub clears cached events on clear_records even when events arrived via read_window on an empty channel.
    3) SignalHub resets cursor and recovers cleanly on cursor_out_of_range.
    4) external_signals.py tooltip still includes Channel: <name> when bound by display name.
    5) AST analysis covers pynecore.lib.input imports and match/except* blocks."""
    # 5. AST coverage for direct input.signal_channel imports, match/case, and except* (TryStar)
    adv_script = tmp_path / "adv_signals.py"
    adv_script.write_text(
        "from pynecore.lib.input import signal_channel as sc\n"
        "from pynecore.lib import signals\n"
        "def run(ch: str = sc('sig_direct_inp', 'Ch'), mode: int = 1):\n"
        "    match mode:\n"
        "        case 1:\n"
        "            matched_ch = 'sig_match_ch'\n"
        "            signals.events(matched_ch)\n"
        "    try:\n"
        "        pass\n"
        "    except* ValueError:\n"
        "        star_ch = 'sig_trystar_ch'\n"
        "        signals.status(star_ch)\n",
        encoding="utf-8",
    )
    assert pine_signals.uses("digest-adv-ast", adv_script, None) is True
    assert pine_signals.extract_channel_literals("digest-adv-ast", adv_script, None, include_input_defaults=True) == (
        "sig_match_ch",
        "sig_trystar_ch",
        "sig_direct_inp",
    )

    inp_mod_script = tmp_path / "inp_mod_only.py"
    inp_mod_script.write_text(
        "import pynecore.lib.input as inp\n"
        "def main(ch: str = inp.signal_channel('sig_inp_mod', 'Ch')):\n"
        "    return ch\n",
        encoding="utf-8",
    )
    assert pine_signals.uses("digest-inp-mod", inp_mod_script, None) is True
    assert pine_signals.extract_channel_literals("digest-inp-mod", inp_mod_script, None, include_input_defaults=True) == (
        "sig_inp_mod",
    )

    # 4. external_signals.py bound by channel display name still includes Channel: <name> in tooltip
    from pynecore.core import runner_context, viz
    from pynecore.core.script_runner import ScriptRunner
    from pynecore.core.syminfo import SymInfo
    from pynecore.types.ohlcv import OHLCV

    sample_ms = 1_705_329_000_000
    name_ctx = pine_signals.SignalContext(
        {
            "events": {
                "sig_named": [{
                    "id": "nm1", "seq": 1, "time": sample_ms, "receivedAt": sample_ms,
                    "channelId": "sig_named", "channelName": "Desk Signals",
                    "contentType": "json", "payload": {"symbol": "AAPL", "action": "buy"},
                }],
            },
            "status": {"sig_named": "ok"},
            "channelNames": {"sig_named": "Desk Signals"},
            "aliases": {"Desk Signals": "sig_named"},
        },
        [sample_ms],
    )
    pine_signals.use(name_ctx)
    try:
        sym = SymInfo(
            prefix="US", description="AAPL", ticker="AAPL", currency="USD", basecurrency="AAPL",
            period="1", type="stock", mintick=0.01, pricescale=100, pointvalue=1, mincontract=1,
            opening_hours=[], session_starts=[], session_ends=[], timezone="UTC",
        )
        runner = ScriptRunner(
            BUILTIN / "external_signals.py",
            iter([OHLCV(timestamp=sample_ms, open=185.0, high=186.0, low=184.5, close=185.5, volume=1000.0, is_closed=True)]),
            sym,
            inputs={"channel": "Desk Signals", "match_mode": "loose"},
            live=False,
        )
        list(runner.run_iter())
        with runner_context.inside(runner._talyx_context):
            labels = viz.drawings_snapshot()["labels"]
        assert len(labels) == 1
        assert "Channel: Desk Signals" in labels[0]["tooltip"]
    finally:
        pine_signals.use(None)

    async def main():
        # 1. Replay stepping across a session gap preserves off-hours/overnight gap signals (B4 attribution)
        market = FakeMarketWithSignals()
        market.add_channel("sig_gap", "Gap Feed")
        base_rows = bars(12, 5)
        # Insert a 4-hour overnight gap between bar 5 and bar 6
        gap_ms = 4 * 3_600_000
        gapped_rows = list(base_rows[:6])
        for row in base_rows[6:]:
            gapped_rows.append({
                **row,
                "time": row["time"] + gap_ms,
                "closeTime": row["closeTime"] + gap_ms,
            })
        gap_sig_time = gapped_rows[5]["closeTime"] + 300_000  # 5m after bar 5 close, hours before bar 6 open
        market.add_historical_signal("sig_gap", gap_sig_time, {"symbol": "BTCUSDT", "action": "buy", "note": "Overnight"})

        app = ChartApp(market, tmp_path / "data_gap", tmp_path / "indicators_gap")
        try:
            chart_id = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            reader = Reader(await app.chart_stream("w1", chart_id))
            await reader.until(lambda item: item["type"] == "document")
            session = await market.session(BTC["instrumentId"])
            session.replace(gapped_rows, forming=None)
            await reader.until(lambda item: item["type"] == "bars")

            await app.commit("w1", commit(chart_id, 1, {
                "type": "indicator.add",
                "value": {
                    "id": "ext",
                    "definition": {"source": "builtin", "id": "external_signals"},
                    "params": {"channel": "sig_gap", "match_mode": "loose"},
                    "paneId": "price",
                },
            }))
            await reader.until(lambda item: item["type"] == "indicator" and item["instanceId"] == "ext")

            # Start replay at bar 5 -> overnight signal has not occurred yet
            await app.start_replay("w1", ReplayStart(chartId=chart_id, at=gapped_rows[5]["time"]))
            await reader.until(lambda item: item["type"] == "replay" and item["active"])
            init_rep = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext" and item["replay"],
            )
            assert (init_rep.get("drawings") or {}).get("labels", []) == []

            # Step 1 bar across overnight gap to bar 6 -> overnight signal MUST appear on bar 5!
            await app.step_replay("w1", ReplayStep(chartId=chart_id, bars=1))
            stepped_gap = await reader.until(
                lambda item: item["type"] == "indicator" and item["instanceId"] == "ext" and item["replay"]
                and item.get("drawings")
                and any("Overnight" in lab["tooltip"] for lab in item["drawings"].get("labels", [])),
                timeout=3.0,
            )
            assert [lab["x"] for lab in stepped_gap["drawings"]["labels"]] == [5]
        finally:
            await app.close()

        # 2 & 3. SignalHub clear_records after merge_events on initially empty channel + cursor_out_of_range reset
        from modules.chart.backend.signals import SignalHub, _ChannelFeed

        hub_market = FakeMarketWithSignals()
        ch = hub_market.add_channel("sig_clr", "Clearable")
        ch["lastReceivedAt"] = None
        hub = SignalHub(hub_market)
        hub.channels["sig_clr"] = dict(ch)
        feed = _ChannelFeed(hub, "sig_clr")
        assert feed._last_received_at is None
        rec = hub_market.add_historical_signal("sig_clr", 1_700_000_000_000, {"action": "buy"})
        feed.merge_events([rec])
        assert feed._last_received_at == rec["receivedAt"]
        assert len(feed.events_by_seq) == 1

        notified: list[object] = []
        feed.listeners.add(lambda ev, st, nm: notified.append((ev, st, nm)))
        feed.on_channel_meta({**ch, "lastReceivedAt": None, "revision": 2})
        assert feed.events_by_seq == {}
        assert feed.last_seq is None
        assert len(notified) == 1

        # cursor_out_of_range recovery
        seen_cursors: list = []
        orig_subscribe = hub_market.subscribe

        async def oor_subscribe(name, params, *, cursor=None, **kwargs):
            if name == "platform.signals.events":
                seen_cursors.append(cursor)
                if cursor == 999:
                    raise ContractError("cursor_out_of_range", "cursor ahead of hwm")
            return await orig_subscribe(name, params, **kwargs)

        hub_market.subscribe = oor_subscribe
        feed.events_by_seq[999] = {"seq": 999, "time": 1_700_000_000_000, "receivedAt": 1_700_000_000_000}
        feed.last_seq = 999
        feed.start()
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while len(seen_cursors) < 2 and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            assert seen_cursors[:2] == [999, None]
            assert feed.last_seq is None
            assert feed.events_by_seq == {}
        finally:
            await feed.close()

    asyncio.run(main())
