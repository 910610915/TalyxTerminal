"""Wave 1C backend regression tests: Pine request.security hardening, read_indicator pagination, and write_chart layout sync."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError
from talyx_sdk.process import Caller

from modules.chart.backend import actions
from modules.chart.backend.app import ChartApp
from modules.chart.backend.pine.engine import Definition, PineEngine, Worker
from modules.chart.backend.pine.engine import Instance as EngineInstance
from modules.chart.backend.pine.process import extract_log_error_summary
from modules.chart.backend.pine.symbols import feed_file, forming_file, row_line
from modules.chart.backend.wire import ChartCreate
from tests.unit.chart.fake_market import BTC, FakeMarket

AI = SimpleNamespace(caller=Caller("platform", "w1", "ai", {"client": "test"}), workspace_id="w1")


def _purge_pyne_import_hook() -> None:
    sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "PyneImportHook"]


def _call(app, name, value, caller=AI):
    return actions.handlers(app)[name](value, caller)


# ── 1. Pine symbols collision-free cache filenames ──


def test_secondary_cache_filenames_avoid_punctuation_and_case_collisions(tmp_path: Path) -> None:
    pairs = [
        ("XAUUSD.cn", "60"),
        ("XAUUSD_cn", "60"),
        ("BTC/USDT", "1D"),
        ("BTC-USDT", "1D"),
        ("BINANCE:BTC/USDT", "15"),
        ("BINANCE_BTC_USDT", "15"),
        ("foo", "60"),
        ("FOO", "60"),
    ]
    feed_names = {feed_file(tmp_path, sym, tf).name.lower() for sym, tf in pairs}
    forming_names = {forming_file(tmp_path, sym, tf).name.lower() for sym, tf in pairs}
    assert len(feed_names) == len(pairs)
    assert len(forming_names) == len(pairs)
    # Deterministic across calls.
    assert feed_file(tmp_path, "XAUUSD.cn", "60") == feed_file(tmp_path, "XAUUSD.cn", "60")
    assert forming_file(tmp_path, "XAUUSD.cn", "60") == forming_file(tmp_path, "XAUUSD.cn", "60")


# ── 2. Pine TalyxFeed HTF warmup retention & Windows PermissionError retries ──


def test_talyx_feed_retains_htf_warmup_bars_before_ltf_window_start(tmp_path: Path) -> None:
    try:
        from modules.chart.backend.pine.feed import TalyxFeed, TalyxFeedConfig

        hour_ms = 3_600_000
        base_ms = 1_700_000_000_000
        # 60 closed 1h bars: 55 before the 1m chart window start, 5 inside it.
        bars = [
            {
                "time": base_ms + i * hour_ms,
                "closeTime": base_ms + (i + 1) * hour_ms,
                "open": 100.0 + i,
                "high": 105.0 + i,
                "low": 95.0 + i,
                "close": 102.0 + i,
                "volume": 1000.0,
            }
            for i in range(60)
        ]
        target = feed_file(tmp_path, "OKX:BTC/USDT", "60")
        target.write_text("".join(json.dumps(row_line("c", bar)) + "\n" for bar in bars), encoding="utf-8")

        feed = TalyxFeed(
            symbol="OKX:BTC/USDT",
            timeframe="60",
            config=TalyxFeedConfig(directory=str(tmp_path), history_through=bars[-1]["closeTime"]),
        )
        saved: list = []
        feed.save_ohlcv_data = lambda rows: saved.extend(rows)

        # Short 1m chart starts at bar 55; HTF warmup MUST retain the 55 bars before bar 55 instead of truncating to 5!
        t_from = datetime.fromtimestamp(bars[55]["time"] / 1000, UTC).replace(tzinfo=None)
        t_to = datetime.fromtimestamp(bars[59]["closeTime"] / 1000, UTC).replace(tzinfo=None)
        feed.download_ohlcv(t_from, t_to)
        assert len(saved) == 60
        assert saved[0].timestamp == bars[0]["time"]
        assert saved[-1].timestamp == bars[59]["time"]
    finally:
        _purge_pyne_import_hook()


def test_talyx_feed_retries_transient_permission_error_on_jsonl_and_forming(tmp_path: Path, monkeypatch) -> None:
    try:
        from modules.chart.backend.pine import feed as feed_mod
        from modules.chart.backend.pine.feed import TalyxFeed, TalyxFeedConfig

        bar = {
            "time": 1_700_000_000_000,
            "closeTime": 1_700_000_060_000,
            "open": 100.0, "high": 105.0, "low": 99.0, "close": 103.0, "volume": 50.0,
        }
        forming = {
            "time": 1_700_000_060_000,
            "closeTime": 1_700_000_120_000,
            "open": 103.0, "high": 106.0, "low": 102.0, "close": 104.0, "volume": 10.0,
        }
        path = feed_file(tmp_path, "OKX:BTC/USDT", "1")
        fpath = forming_file(tmp_path, "OKX:BTC/USDT", "1")
        path.write_text(json.dumps(row_line("c", bar)) + "\n", encoding="utf-8")
        fpath.write_text(json.dumps(row_line("f", forming)) + "\n", encoding="utf-8")

        real_open = feed_mod.open_shared_read
        counts = {"jsonl": 0, "forming": 0}

        def flaky_open(p, mode="rb"):
            key = "forming" if str(p).endswith(".forming.json") else "jsonl"
            counts[key] += 1
            if counts[key] <= 2:
                raise PermissionError(13, "STATUS_DELETE_PENDING", str(p))
            return real_open(p, mode)

        monkeypatch.setattr(feed_mod, "open_shared_read", flaky_open)
        monkeypatch.setattr(feed_mod.time, "sleep", lambda _s: None)

        tf = TalyxFeed(
            symbol="OKX:BTC/USDT",
            timeframe="1",
            config=TalyxFeedConfig(directory=str(tmp_path), history_through=bar["closeTime"]),
        )
        tf.read()
        assert len(tf.closed) == 1
        assert tf.forming is not None and tf.forming[1] == forming["time"]
        assert counts == {"jsonl": 3, "forming": 3}

        # Persistent PermissionError on .forming.json must degrade gracefully (not crash the child).
        def always_locked_forming(p, mode="rb"):
            if str(p).endswith(".forming.json"):
                raise PermissionError(13, "STATUS_DELETE_PENDING", str(p))
            return real_open(p, mode)

        monkeypatch.setattr(feed_mod, "open_shared_read", always_locked_forming)
        tf.read()
        assert len(tf.closed) == 1
    finally:
        _purge_pyne_import_hook()


# ── 3. PineEngine READY withdrawal, stop-before-replace order, and child crash log surfacing ──


def test_engine_withdraws_ready_on_expansion_and_stops_old_instances_before_replace(tmp_path: Path) -> None:
    async def main() -> None:
        engine = PineEngine(tmp_path / "logs")
        sent: list[dict] = []

        fake_process = SimpleNamespace(
            log=tmp_path / "logs" / "pine-default.log",
            send=lambda msg: sent.append(dict(msg)),
            log_tail=lambda limit=2400: "",
        )
        worker = object.__new__(Worker)
        worker.engine = engine
        worker.sites = ()
        worker.index = 0
        worker.key = ((), 0)
        worker.process = fake_process
        worker.series = {"s1", "s2"}
        worker.secondaries = {("OKX:BTC/USDT", "60")}
        worker.active = None
        worker.last_tick = 0.0
        worker.state = lambda: ("ok", None)

        defn = Definition(digest="d1", path=tmp_path / "ind.py")
        inst = EngineInstance("i1", "s1", defn, {})
        inst.needs.add(("OKX:BTC/USDT", "60"))
        inst.run = 1
        worker.instances = {"i1": inst}
        engine.workers[worker.key] = worker
        engine.feeds["s1"] = {"syminfo": {}, "bars": {"time": [2000, 3000]}, "forming": None, "whole": True, "replay": False}
        engine.feeds["s2"] = {"syminfo": {}, "bars": {"time": [1000, 2000, 3000]}, "forming": None, "whole": True, "replay": False}

        stopped_old = []
        started_starts = []

        def fake_supply(sym, tf, start):
            started_starts.append(start)
            return lambda: stopped_old.append(start)

        engine.supply = fake_supply
        engine.supplies[("OKX:BTC/USDT", "60")] = (lambda: stopped_old.append(2000), 2000)

        # Second pane asks for earlier start=1000 -> must withdraw READY via feed_drop before fetching.
        inst2 = EngineInstance("i2", "s2", defn, {})
        engine.need(worker, ("OKX:BTC/USDT", "60"), inst2)
        assert stopped_old == [2000]
        assert started_starts == [1000]
        assert any(m.get("op") == "feed_drop" and m.get("symbol") == "OKX:BTC/USDT" for m in sent)

        # Publish expanded history -> must send op="stop" BEFORE op="feed" (replace), then op="start"!
        sent.clear()
        cols = {
            "time": [1000, 2000],
            "closeTime": [2000, 3000],
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [10.0, 12.0],
        }
        data = engine.secondaries[("OKX:BTC/USDT", "60")] = {
            "columns": cols, "forming": None, "file": None, "file_count": 0,
            "count": 0, "generation": 1, "pending_restart": True,
        }
        await engine.publish(("OKX:BTC/USDT", "60"), data, 1)
        ops = [m["op"] for m in sent]
        assert ops.index("stop") < ops.index("feed") < ops.index("start"), f"Bad ordering: {ops}"

    asyncio.run(main())


def test_child_crash_surfaces_isolated_error_without_scraping_noise(tmp_path: Path, caplog) -> None:
    log_file = tmp_path / "pine-default-1.log"
    sample_script = (tmp_path / "indicators" / "smc.py").as_posix()
    log_file.write_text(
        "some previous noise\n"
        "Traceback (most recent call last):\n"
        f'  File "{sample_script}", line 345, in main\n'
        "    x = arr[int(idx)]\n"
        "TypeError: list indices must be integers or slices, not float\n",
        encoding="utf-8",
    )
    summary = extract_log_error_summary(log_file.read_text(encoding="utf-8"))
    assert "TypeError: list indices must be integers or slices, not float" in summary
    assert "line 345" in summary
    # Non-traceback log tail (e.g. a stray print("0")) must never produce a garbage "— 0" suffix.
    assert extract_log_error_summary("print noise\n0\n") == ""

    engine = PineEngine(tmp_path / "logs")
    worker = object.__new__(Worker)
    worker.engine = engine
    worker.sites = ()
    worker.index = 0
    worker.key = ((), 0)
    worker.active = None
    worker.last_tick = 0.0
    worker.process = SimpleNamespace(
        log=log_file,
        log_tail=lambda limit=2400: log_file.read_text(encoding="utf-8")[-limit:],
    )
    defn = Definition(digest="d1", path=tmp_path / "smc.py")
    inst = EngineInstance("i-crash", "s1", defn, {})
    inst.run = 1
    received: list[dict] = []
    inst.listeners.append(received.append)
    worker.instances = {"i-crash": inst}

    with caplog.at_level("WARNING"):
        worker.received({
            "id": "i-crash",
            "run": 1,
            "op": "error",
            "code": "script_error",
            "message": (
                "RuntimeError: Security process for 'sec_1' died unexpectedly (exit code: 1) — "
                f'TypeError: list indices must be integers or slices, not float (File "{sample_script}", line 345)'
            ),
            "line": 345,
            "securityChildCrash": True,
            "deterministicScriptError": True,
        })

    assert len(received) == 1
    assert "TypeError: list indices must be integers or slices, not float" in received[0]["message"]
    assert "line 345" in received[0]["message"]
    assert "securityChildCrash" not in received[0]
    assert "deterministicScriptError" not in received[0]
    assert any("TypeError: list indices must be integers or slices, not float" in rec.message for rec in caplog.records)


def test_worker_instance_stop_sets_security_stop_events_and_isolated_clears_registered_libraries(tmp_path: Path) -> None:
    try:
        from pynecore.core import script

        from modules.chart.backend.pine import worker as pine_worker

        # 1. Instance.stop() signals stop_event and advance_event immediately.
        series = pine_worker.Series(
            syminfo={"prefix": "OKX", "description": "BTC", "ticker": "BTC/USDT", "currency": "USDT",
                     "basecurrency": "BTC", "period": "1", "type": "crypto", "mintick": 0.01, "pricescale": 100,
                     "timezone": "UTC"},
            bars={"time": [], "closeTime": [], "open": [], "high": [], "low": [], "close": [], "volume": []},
        )
        inst = pine_worker.Instance("inst-stop", 1, series, tmp_path / "x.py", None, {})
        stop_ev = threading.Event()
        adv_ev = threading.Event()
        inst.register_sec_states({"sec1": SimpleNamespace(stop_event=stop_ev, advance_event=adv_ev)})
        assert not stop_ev.is_set() and not adv_ev.is_set()
        inst.stop()
        assert stop_ev.is_set() and adv_ev.is_set()

        # 2. isolated() cleans up script._registered_libraries added during import.
        before_len = len(script._registered_libraries)
        with pine_worker.isolated(tmp_path):
            script._registered_libraries.append(("leaked_lib", lambda: None))
            assert len(script._registered_libraries) == before_len + 1
        assert len(script._registered_libraries) == before_len
    finally:
        _purge_pyne_import_hook()


# ── 4. chart.read_indicator character pagination (>30,000 chars) & fitted limit=0 fix ──


def test_read_indicator_paginates_large_source_within_20k_chars_and_reconstructs_exact_text(tmp_path: Path) -> None:
    async def main() -> None:
        market = FakeMarket()
        ind_dir = tmp_path / "indicators"
        ind_dir.mkdir(exist_ok=True)
        header = '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n\n@script.indicator("Huge", overlay=True)\ndef main():\n    plot(close, "c")\n'
        # Build a >35,000-character indicator file with comments + unicode characters.
        body_lines = [f"# line {i:04d}: 测试注释 payload {'x' * 70}\n" for i in range(420)]
        full_text = header + "".join(body_lines)
        assert len(full_text) > 35_000
        (ind_dir / "huge.py").write_text(full_text, encoding="utf-8")

        app = ChartApp(market, tmp_path / "data", ind_dir)
        # Stub describe so this stays a fast unit test without spinning up a Pine worker subprocess.
        async def fake_describe(ref):
            return {
                "id": "huge.py", "source": "user", "title": "Huge", "shortTitle": "Huge",
                "description": "", "category": "User", "overlay": True, "visibleRange": False,
                "readsSignals": False, "inputs": [], "alertConditions": [], "digest": "abc",
                "error": None, "line": None,
            }
        app.catalog.describe = fake_describe

        try:
            chunks: list[str] = []
            start_char: int | None = None
            pages = 0
            while True:
                req: dict = {"view": "one", "name": "huge.py", "includeSource": True}
                if start_char is not None:
                    req["startChar"] = start_char
                page = await _call(app, "read_indicator", req)
                pages += 1
                assert len(json.dumps(page, ensure_ascii=False)) <= actions.READ_LIMIT
                assert page["totalChars"] == len(full_text)
                assert page["startChar"] == (start_char or 0)
                chunks.append(page["sourceCode"])
                if page["nextChar"] is None:
                    break
                start_char = page["nextChar"]
                assert pages < 20
            assert pages >= 2
            assert "".join(chunks) == full_text

            # Cursor-based paging also works identically.
            p1 = await _call(app, "read_indicator", {"view": "one", "name": "huge.py", "includeSource": True, "maxChars": 5000})
            assert len(p1["sourceCode"]) == 5000 and p1["nextChar"] == 5000 and p1["nextCursor"]
            p2 = await _call(app, "read_indicator", {"view": "one", "name": "huge.py", "includeSource": True, "cursor": p1["nextCursor"], "maxChars": 5000})
            assert p2["startChar"] == 5000 and p2["sourceCode"] == full_text[5000:10000]
        finally:
            await app.close()

    asyncio.run(main())


def test_fitted_zero_fit_error_does_not_suggest_invalid_limit_zero() -> None:
    with pytest.raises(ContractError) as exc:
        actions.fitted(lambda _n: {"blob": "x" * 25_000}, 1, limit=20_000)
    assert exc.value.code == "too_large"
    assert "limit=0" not in exc.value.message


# ── 5. chart.write_chart automatic layout sync_chart_ids mirroring ──


def test_write_chart_automatically_mirrors_layout_synced_drawings_to_panel_peers(tmp_path: Path) -> None:
    class LayoutMarket(FakeMarket):
        def __init__(self) -> None:
            super().__init__()
            self.panel_charts: list[str] = []

        async def call(self, name, value, *, workspace=None):
            if name == "platform.panels.list":
                return {
                    "panels": [
                        {
                            "panelId": "panel-1",
                            "type": "chart.main",
                            "view": {"refs": {"charts": list(self.panel_charts)}},
                        }
                    ]
                }
            return await super().call(name, value, workspace=workspace)

    async def main() -> None:
        market = LayoutMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]
            c2 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            c3 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            # c1 and c2 share one panel layout; c3 is outside that layout.
            market.panel_charts = [c1, c2]

            # Add one layout-synced drawing and one local drawing via public chart.write_chart (no extra param).
            res = await _call(app, "write_chart", {
                "operation": {
                    "op": "edit",
                    "chartId": c1,
                    "baseRevision": 1,
                    "changes": [
                        {
                            "kind": "drawing",
                            "id": "d-sync",
                            "tool": "hline",
                            "points": [{"time": "2026-03-06T12:00:00Z", "price": 70000.0}],
                            "sync": "layout",
                        },
                        {
                            "kind": "drawing",
                            "id": "d-local",
                            "tool": "hline",
                            "points": [{"time": "2026-03-06T12:00:00Z", "price": 68000.0}],
                        },
                    ],
                }
            })
            assert res["revision"] == 2
            group = f"{BTC['instrumentId']}:last"
            assert [d.id for d in app.charts.entry("w1", c1).document.drawings[group]] == ["d-sync", "d-local"]
            assert [d.id for d in app.charts.entry("w1", c2).document.drawings[group]] == ["d-sync"]
            assert app.charts.entry("w1", c3).document.drawings.get(group, []) == []

            # Update via chart.write_chart mirrors price change to c2.
            await _call(app, "write_chart", {
                "operation": {
                    "op": "edit",
                    "chartId": c1,
                    "baseRevision": 2,
                    "changes": [
                        {
                            "kind": "drawing",
                            "id": "d-sync",
                            "points": [{"time": "2026-03-06T12:00:00Z", "price": 72500.0}],
                        }
                    ],
                }
            })
            assert app.charts.entry("w1", c2).document.drawings[group][0].points[0].price == 72500.0

            # Undo via chart.write_chart reverts both c1 and c2.
            await _call(app, "write_chart", {"operation": {"op": "undo", "chartId": c1}})
            assert app.charts.entry("w1", c2).document.drawings[group][0].points[0].price == 70000.0

            # Remove via chart.write_chart deletes d-sync from both c1 and c2.
            c1_rev = app.charts.entry("w1", c1).revision
            await _call(app, "write_chart", {
                "operation": {"op": "remove", "chartId": c1, "baseRevision": c1_rev, "drawings": ["d-sync"]},
            })
            assert app.charts.entry("w1", c2).document.drawings.get(group, []) == []
        finally:
            await app.close()

    asyncio.run(main())
