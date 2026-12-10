"""Unit tests for Block 2: Chart AI actions, indicator AST pre-check/smoke run, and Pine runtime fixes."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError
from talyx_sdk.process import Caller

from modules.chart.backend import actions, changes, entry, models
from modules.chart.backend.app import ChartApp
from modules.chart.backend.pine import preflight
from modules.chart.backend.pine.engine import Instance
from modules.chart.backend.pine.worker import script_line
from modules.chart.backend.wire import PanelCommandAck
from tests.unit.chart.fake_market import BTC, FakeMarket
from tests.unit.chart.test_chart_flow import Reader
from tests.unit.chart.test_pine_engine import bars


def _caller(call_id: str = "c1", workspace: str = "w1"):
    return SimpleNamespace(
        call_id=call_id,
        caller=Caller("platform", workspace, "ai", {"client": "test"}),
        workspace_id=workspace,
    )


def _call(app: ChartApp, name: str, value: dict, caller=None):
    return actions.handlers(app)[name](value, caller or _caller())


VALID_SMA = '''"""@pyne"""
from pynecore.lib import close, input, plot, script, ta


@script.indicator("Valid SMA", overlay=True)
def main(period: int = input.int(10, "Period", minval=1)):
    plot(ta.sma(close, period), "sma")
'''


# ── Layer 1: Static AST Pre-Check ──


@pytest.mark.parametrize(
    ("code", "expected_fragment"),
    [
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("Bad TF", timeframe="D")\ndef main():\n    plot(close, "c")\n',
            "indicator(timeframe=...)",
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, input, plot, script\n'
            'n = input.int(14, "Len")\n@script.indicator("Top Input")\ndef main():\n    plot(close, "c")\n',
            "def main(...)",
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, input, plot, script\n'
            '@script.indicator("Body Input")\ndef main():\n    n = input.int(14, "Len")\n    plot(close, "c")\n',
            "def main(...)",
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            'def helper(x):\n    plot(x, "h")\n@script.indicator("Helper Plot")\ndef main():\n    helper(close)\n',
            "helper function 'helper'",
        ),
        (
            '"""@pyne"""\nfrom enum import Enum\nfrom pynecore.lib import close, input, plot, script\n'
            'class Mode(Enum):\n    FAST = 1\n    SLOW = 2\n'
            '@script.indicator("Bad Enum")\ndef main(m: Mode = input.enum(Mode.FAST, "M")):\n    plot(close, "c")\n',
            "non-string member values",
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo\n'
            '@script.indicator("Bad TF Arg")\ndef main():\n'
            '    x = request.security(syminfo.tickerid, "1h", close)\n    plot(x, "x")\n',
            'use "60" instead',
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script, timeframe\n'
            '@script.indicator("Bad TF Change")\ndef main():\n'
            '    _ = timeframe.change("1d")\n    plot(close, "c")\n',
            'use "D" instead',
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("Hex Color")\ndef main():\n    plot(close, "c", color="#FF0000")\n',
            'hex string "#FF0000"',
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script, ta\n'
            '@script.indicator("Subscript TA")\ndef main():\n    x = ta.sma(close, 10)[1]\n    plot(x, "x")\n',
            "ta.sma(...)[...]",
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo, ticker\n'
            '@script.indicator("Renko")\ndef main():\n'
            '    x = request.security(ticker.renko(syminfo.tickerid, "ATR", 14), "D", close)\n    plot(x, "x")\n',
            "ticker.renko()",
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo\n'
            '@script.indicator("Divs")\ndef main():\n'
            '    x = request.dividends(syminfo.tickerid, "gross")\n    plot(x, "x")\n',
            "request.dividends()",
        ),
        (
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            'state = 0\n@script.indicator("Global")\ndef main():\n    global state\n    state += 1\n    plot(close, "c")\n',
            "'global' statement",
        ),
    ],
)
def test_ast_preflight_blocks_fatal_pynecore_traps(tmp_path: Path, code: str, expected_fragment: str):
    script_path = tmp_path / "bad.py"
    script_path.write_text(code, encoding="utf-8")
    report = preflight.check_ast(script_path)
    assert report.error is not None
    assert expected_fragment in report.error
    assert report.line is not None and report.line >= 1


def test_ast_preflight_allows_valid_patterns_and_emits_targeted_warnings(tmp_path: Path):
    clean = tmp_path / "clean.py"
    clean.write_text(
        '"""@pyne"""\n'
        'from enum import StrEnum\n'
        'from pynecore.lib import close, color, hlc3, input, na, plot, request, script, syminfo, ta, ticker, timeframe\n'
        'from pynecore.types import Series\n'
        'class Mode(StrEnum):\n'
        '    FAST = "fast"\n'
        '    SLOW = "slow"\n'
        '@script.indicator("Clean", max_lines_count=200)\n'
        'def main(m: Mode = input.enum(Mode.FAST, "Mode")):\n'
        '    prev_tr = ta.tr[1]\n'
        '    s: Series[float] = ta.sma(close, 10)\n'
        '    v = ta.vwap(hlc3, timeframe.change("D"))\n'
        '    ha = request.security(ticker.heikinashi(syminfo.tickerid), "60", close)\n'
        '    is_high = prev_tr > 0\n'
        '    is_missing = na(s[1])\n'
        '    cond = is_missing or is_high\n'
        '    plot(v if cond else ha, "Main", color=color.Color("#2962FF"))\n',
        encoding="utf-8",
    )
    ok = preflight.check_ast(clean)
    assert ok.error is None
    assert ok.warnings == []
    assert ok.uses_security is True
    assert ok.outputs == ["Main"]

    warn_script = tmp_path / "warn.py"
    warn_script.write_text(
        '"""@pyne"""\n'
        'from pynecore.lib import alertcondition, bar_index, close, high, hlc3, line, low, plot, script, ta\n'
        '@script.indicator("WarnMe")\n'
        'def main():\n'
        '    range = high - low\n'
        '    v1 = ta.vwap\n'
        '    v2 = ta.vwap(hlc3)\n'
        '    picked = range or 1.0\n'
        '    is_nan = close != close\n'
        '    line.new(bar_index, high, bar_index, low)\n'
        '    lbl = "Dyn"\n'
        '    alertcondition(is_nan, title=lbl)\n'
        '    plot(picked + v1 + v2, "Out")\n',
        encoding="utf-8",
    )
    warned = preflight.check_ast(warn_script)
    assert warned.error is None
    joined = "\n".join(warned.warnings)
    assert "shadows Python's built-in range()" in joined
    assert "Bare ta.vwap" in joined
    assert "ta.vwap() without an explicit anchor" in joined
    assert "PineTruthinessTransformer" in joined
    assert "'x != x' is always False" in joined
    assert "max_lines_count" in joined
    assert "string literal" in joined

    direct_sec = tmp_path / "direct_sec.py"
    direct_sec.write_text(
        '"""@pyne"""\n'
        'from pynecore.lib import close, plot, script, syminfo\n'
        'from pynecore.lib.request import security\n'
        '@script.indicator("DirectSec")\n'
        'def main():\n'
        '    x = security(syminfo.tickerid, "1h", close)\n'
        '    plot(x, "x")\n',
        encoding="utf-8",
    )
    direct_res = preflight.check_ast(direct_sec)
    assert direct_res.uses_security is True
    assert direct_res.error is not None and 'use "60" instead' in direct_res.error


# ── Worker script_line & Heikin Ashi secondary lookup ──


def test_script_line_matches_multi_file_helpers(tmp_path: Path):
    pkg = tmp_path / "my_pkg"
    sub = pkg / "sub"
    sub.mkdir(parents=True)
    main_py = pkg / "main.py"
    helper_py = sub / "helpers.py"
    main_py.write_text("import sub.helpers\n", encoding="utf-8")
    helper_py.write_text("def boom():\n    return 1 / 0\n", encoding="utf-8")

    code = compile(helper_py.read_text(encoding="utf-8"), str(helper_py), "exec")
    ns: dict = {}
    exec(code, ns)
    try:
        ns["boom"]()
    except ZeroDivisionError as exc:
        rel, line_no = script_line(exc, main_py, pkg)
        assert rel == "sub/helpers.py"
        assert line_no == 2


def test_follow_secondary_strips_heikinashi_marker(tmp_path: Path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        seen_lookups: list[list[str]] = []
        orig_records = app.hub.market.records

        async def capture_records(symbols):
            seen_lookups.append(list(symbols))
            return await orig_records(symbols)

        app.hub.market.records = capture_records
        recorded_secondary: list[tuple[str, str]] = []
        app.engine.set_secondary = lambda need, cols, forming: recorded_secondary.append(need)

        ha_symbol = "OKX:BTC/USDT\x1fheikinashi"
        task = asyncio.create_task(app.indicators.follow_secondary(ha_symbol, "60", None))
        session = await market.session(BTC["instrumentId"])
        session.replace(bars(10, 3))
        for _ in range(100):
            if recorded_secondary:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert seen_lookups == [["okx:BTC/USDT"]]
        assert recorded_secondary and set(recorded_secondary) == {(ha_symbol, "60")}
        await app.close()

    asyncio.run(main())


# ── P0-C2: read_indicator(includeSource/file/outputs) & write_indicator (no-Dev, reload, AST, smoke run) ──


def test_read_indicator_source_and_outputs(tmp_path: Path):
    async def main():
        market = FakeMarket()
        ind_dir = tmp_path / "indicators"
        pkg = ind_dir / "chan"
        pkg.mkdir(parents=True)
        (pkg / "main.py").write_text(
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nimport helpers\n'
            '@script.indicator("Chan", overlay=True)\ndef main():\n    plot(helpers.mid(close), "Mid")\n',
            encoding="utf-8",
        )
        (pkg / "helpers.py").write_text("def mid(x):\n    return x\n", encoding="utf-8")
        app = ChartApp(market, tmp_path / "data", ind_dir)
        try:
            rsi = await _call(app, "read_indicator", {"view": "one", "name": "rsi", "includeSource": True})
            assert rsi["source"] == "builtin"
            assert rsi["visibleRange"] is False
            assert rsi["outputs"] == ["rsi"]
            assert rsi["file"] == "rsi.py"
            assert rsi["files"] == ["rsi.py"]
            assert "ta.rsi(close, period)" in rsi["sourceCode"]

            cvd = await _call(app, "read_indicator", {"view": "one", "name": "cvd", "includeSource": True})
            assert cvd["outputs"] == ["cvd"]
            assert "native order-flow indicator" in cvd["sourceCode"]

            user_main = await _call(app, "read_indicator", {"view": "one", "name": "chan", "includeSource": True})
            assert user_main["file"] == "main.py"
            assert user_main["files"] == ["helpers.py", "main.py"]
            assert "helpers.mid" in user_main["sourceCode"]
            assert user_main["outputs"] == ["Mid"]

            user_helper = await _call(app, "read_indicator", {"view": "one", "name": "chan", "file": "helpers.py"})
            assert user_helper["file"] == "helpers.py"
            assert "def mid(x):" in user_helper["sourceCode"]

            with pytest.raises(ContractError) as err:
                await _call(app, "read_indicator", {"view": "one", "name": "chan", "file": "../escape.py"})
            assert err.value.code == "invalid_input"
        finally:
            await app.close()

    asyncio.run(main())


def test_write_indicator_without_developer_and_reload_and_smoke_run(tmp_path: Path):
    async def main():
        # FakeMarket has no developer.* handlers -> exercises the no-Developer atomic fallback!
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            # 1. Clean indicator -> passes AST + load + 260-bar smoke run.
            created = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "my_sma.py", "content": VALID_SMA},
            })
            assert created["name"] == "my_sma.py"
            assert (tmp_path / "indicators" / "my_sma.py").is_file()
            chk = created["check"]
            assert chk["error"] is None
            assert chk["outputs"] == ["sma"]
            assert chk["allNaOutputs"] == []
            assert chk["smokeRun"]["status"] == "ok"
            assert chk["smokeRun"]["bars"] == 260

            # Creating same file again fails with conflict even without Developer.
            with pytest.raises(ContractError) as conflict:
                await _call(app, "write_indicator", {
                    "operation": {"op": "create", "name": "my_sma.py", "content": VALID_SMA},
                })
            assert conflict.value.code == "conflict"

            # 2. All-na output detected by smoke run.
            all_na_code = (
                '"""@pyne"""\nfrom pynecore.lib import na, plot, script\n'
                '@script.indicator("DeadPlot")\ndef main():\n    plot(na(float), "Dead")\n'
            )
            dead = await _call(app, "write_indicator", {
                "operation": {"op": "update", "name": "my_sma.py", "content": all_na_code},
            })
            assert dead["check"]["error"] is None
            assert dead["check"]["allNaOutputs"] == ["Dead"]
            assert dead["check"]["smokeRun"]["status"] == "ok"

            # 3. Runtime crash during smoke run caught immediately with exact line number.
            crash_code = (
                '"""@pyne"""\nfrom pynecore.lib import bar_index, close, plot, script\n'
                'def bad_slice(items, n):\n    return items[0:n]\n'
                '@script.indicator("Crash")\ndef main():\n    _ = bad_slice([1, 2, 3], bar_index + 1.5)\n    plot(close, "c")\n'
            )
            crashed = await _call(app, "write_indicator", {
                "operation": {"op": "update", "name": "my_sma.py", "content": crash_code},
            })
            assert crashed["check"]["error"] is not None
            assert "TypeError" in crashed["check"]["error"]
            assert "builtins.int" in crashed["check"]["error"]
            assert crashed["check"]["line"] == 4
            assert crashed["check"]["smokeRun"]["status"] == "error"

            # 4. AST hard error caught before smoke run.
            bad_tf_code = (
                '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo\n'
                '@script.indicator("BadTF")\ndef main():\n'
                '    htf = request.security(syminfo.tickerid, "1h", close)\n'
                '    plot(htf, "HTF")\n'
            )
            ast_blocked = await _call(app, "write_indicator", {
                "operation": {"op": "update", "name": "my_sma.py", "content": bad_tf_code},
            })
            assert ast_blocked["check"]["error"] is not None
            assert 'use "60" instead' in ast_blocked["check"]["error"]
            assert ast_blocked["check"]["line"] == 5
            assert ast_blocked["check"]["smokeRun"]["status"] == "skipped"

            # 5. Valid request.security + long-lookback script executes synthetic smoke run offline.
            sec_code = (
                '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo, ta\n'
                '@script.indicator("ValidHTF")\ndef main():\n'
                '    htf = request.security(syminfo.tickerid, "D", close)\n'
                '    atr200 = ta.atr(200)\n'
                '    plot(htf, "HTF")\n'
                '    plot(atr200, "ATR200")\n'
            )
            sec_ok = await _call(app, "write_indicator", {
                "operation": {"op": "update", "name": "my_sma.py", "content": sec_code},
            })
            assert sec_ok["check"]["error"] is None
            assert sec_ok["check"]["outputs"] == ["HTF", "ATR200"]
            assert sec_ok["check"]["allNaOutputs"] == []
            assert sec_ok["check"]["smokeRun"]["status"] == "ok"
            assert sec_ok["check"]["smokeRun"]["bars"] == 260

            # 5b. Float-index bug behind request.security + 200-bar lookback (even via bare int()) is caught in smoke run.
            sec_float_idx_code = (
                '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo, ta\n'
                'def pick_slot(a, b):\n    return int(a) + int(b)\n'
                '@script.indicator("SecFloatIdx")\ndef main():\n'
                '    htf = request.security(syminfo.tickerid, "D", close)\n'
                '    atr200 = ta.atr(200)\n'
                '    slots = [0.0, 0.0, 0.0, 0.0]\n'
                '    if atr200 is not None and atr200 > 0:\n'
                '        slots[pick_slot(1, 1)] = float(htf or close)\n'
                '    plot(slots[2], "Out")\n'
            )
            sec_crashed = await _call(app, "write_indicator", {
                "operation": {"op": "update", "name": "my_sma.py", "content": sec_float_idx_code},
            })
            assert sec_crashed["check"]["error"] is not None
            assert "TypeError" in sec_crashed["check"]["error"]
            assert "builtins.int" in sec_crashed["check"]["error"]
            assert sec_crashed["check"]["line"] == 11
            assert sec_crashed["check"]["smokeRun"]["status"] == "error"

            # 6. Multi-file helper runtime error caught by smoke run with helper path and line.
            pkg_main = (
                '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nimport helpers\n'
                '@script.indicator("PkgCrash")\ndef main():\n    plot(helpers.calc(close), "c")\n'
            )
            pkg_helper = "def calc(x):\n    return x / 0\n"
            await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "pkg_crash/main.py", "content": pkg_main},
            })
            helper_res = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "pkg_crash/helpers.py", "content": pkg_helper},
            })
            assert helper_res["check"]["error"] is not None
            assert "helpers.py:" in helper_res["check"]["error"]
            assert helper_res["check"]["line"] == 2
            assert helper_res["check"]["smokeRun"]["status"] == "error"

            # 7. op="reload" broadcasts catalog event.
            ws_stream = Reader(app.workspace_stream("w1"))
            try:
                await ws_stream.until(lambda item: item["type"] == "snapshot")
                reloaded = await _call(app, "write_indicator", {"operation": {"op": "reload"}})
                assert reloaded["reloaded"] is True
                assert (await ws_stream.until(lambda item: item["type"] == "catalog"))["type"] == "catalog"
            finally:
                await ws_stream.stream.aclose()
        finally:
            await app.close()

    asyncio.run(main())


# ── P0-C1: chart.manage_panel & P0-C3: chart.navigate_chart ──


def test_manage_panel_and_navigate_chart_roundtrip_and_errors(tmp_path: Path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            ws_reader = None
            chart_reader = None
            created = await _call(app, "write_chart", {
                "operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1h"},
            })
            chart_id = created["chartId"]

            # Without a mounted panel, manage_panel fails immediately with ui_required.
            with pytest.raises(ContractError) as no_ui:
                await _call(app, "manage_panel", {"arrangement": "2h"})
            assert no_ui.value.code == "ui_required"

            # Without an open chart flow, navigate_chart fails immediately with ui_required.
            with pytest.raises(ContractError) as no_flow:
                await _call(app, "navigate_chart", {"chartId": chart_id, "op": "reset_view"})
            assert no_flow.value.code == "ui_required"

            # Connect a workspace stream subscriber that acts as the mounted ChartPanel.
            ws_reader = Reader(app.workspace_stream("w1"))
            await ws_reader.until(lambda item: item["type"] == "snapshot")

            # Unknown chartId in charts[] rejected before sending to UI.
            with pytest.raises(ContractError) as bad_cid:
                await _call(app, "manage_panel", {"charts": ["chart-does-not-exist"]})
            assert bad_cid.value.code == "not_found"

            async def answer_panel():
                msg = await ws_reader.until(lambda item: item["type"] == "panel_command")
                assert msg["command"]["arrangement"] == "2h"
                assert msg["command"]["sync"] == {"symbol": True}
                await app.ack_ui_command(
                    "w1",
                    PanelCommandAck(
                        requestId=msg["requestId"],
                        ok=True,
                        result={
                            "panelId": "panel-1",
                            "arrangement": "2h",
                            "charts": [chart_id, "chart-copy"],
                            "activeChartId": chart_id,
                            "sync": {"symbol": True, "interval": False, "crosshair": True, "time": False, "dateRange": False},
                            "lockedCharts": {chart_id: True},
                            "dom": False,
                            "rightPanel": "alerts",
                        },
                    ),
                )

            responder = asyncio.create_task(answer_panel())
            panel_state = await _call(app, "manage_panel", {
                "arrangement": "2h",
                "sync": {"symbol": True},
                "lockedCharts": {chart_id: True},
                "rightPanel": "alerts",
            })
            await responder
            assert panel_state["panelId"] == "panel-1"
            assert panel_state["arrangement"] == "2h"
            assert panel_state["lockedCharts"] == {chart_id: True}
            assert panel_state["rightPanel"] == "alerts"

            # Open chart stream to test navigate_chart round-trip.
            chart_reader = Reader(await app.chart_stream("w1", chart_id))
            await chart_reader.until(lambda item: item["type"] == "document")

            async def answer_nav():
                msg = await chart_reader.until(lambda item: item["type"] == "navigate")
                assert msg["op"] == "goto_range"
                assert msg["from"] == 1_767_225_600_000
                assert msg["to"] == 1_767_312_000_000
                await app.ack_ui_command(
                    "w1",
                    PanelCommandAck(
                        requestId=msg["requestId"],
                        ok=True,
                        result={
                            "chartId": chart_id,
                            "op": "goto_range",
                            "from": 1_767_225_600_000,
                            "to": 1_767_312_000_000,
                            "autoScale": True,
                            "backfilling": False,
                        },
                    ),
                )

            nav_responder = asyncio.create_task(answer_nav())
            nav_res = await _call(app, "navigate_chart", {
                "chartId": chart_id,
                "op": "goto_range",
                "from": "2026-01-01T00:00:00Z",
                "to": "2026-01-02T00:00:00Z",
            })
            await nav_responder
            assert nav_res == {
                "chartId": chart_id,
                "op": "goto_range",
                "from": "2026-01-01T00:00:00.000Z",
                "to": "2026-01-02T00:00:00.000Z",
                "autoScale": True,
                "backfilling": False,
            }

            # Validation errors: reversed range, missing autoScale.
            with pytest.raises(ContractError) as rev_err:
                await _call(app, "navigate_chart", {
                    "chartId": chart_id, "op": "goto_range",
                    "from": "2026-01-05T00:00:00Z", "to": "2026-01-01T00:00:00Z",
                })
            assert rev_err.value.code == "invalid_input"

            with pytest.raises(ContractError) as timeout_err:
                await app.send_chart_navigation("w1", chart_id, {"op": "reset_view"}, timeout=0.05)
            assert timeout_err.value.code == "unavailable"

            # Cross-workspace ack is ignored; closing the flow fails pending navigation immediately with ui_required.
            nav_task = asyncio.create_task(app.send_chart_navigation("w1", chart_id, {"op": "reset_view"}, timeout=5.0))
            nav_msg = await chart_reader.until(lambda item: item["type"] == "navigate")
            await app.ack_ui_command(
                "other-workspace",
                PanelCommandAck(requestId=nav_msg["requestId"], ok=True, result={"chartId": chart_id}),
            )
            assert not nav_task.done()
            await chart_reader.stream.aclose()
            chart_reader = None
            with pytest.raises(ContractError) as closed_err:
                await asyncio.wait_for(nav_task, 1.0)
            assert closed_err.value.code == "ui_required"
        finally:
            if chart_reader is not None:
                await chart_reader.stream.aclose()
            if ws_reader is not None:
                await ws_reader.stream.aclose()
            await app.close()

    asyncio.run(main())


# ── P1: write_chart (create options, delete, undo/redo), read_chart runtime, retry_indicator, write_alert(update_latest) ──


def test_p1_write_chart_create_delete_undo_redo_and_read_chart_runtime(tmp_path: Path):
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        entry.app = app
        chart_reader = None
        ws_reader = None
        try:
            created = await entry.write_chart(
                models.WriteChartInput(operation={
                    "op": "create",
                    "symbol": "okx:BTC/USDT",
                    "timeframe": "1h",
                    "chartType": "heikin_ashi",
                    "priceBasis": "mark",  # spot normalizes to "last"
                    "adjustment": "raw",
                    "indicators": [{"name": "rsi"}],
                }),
                _caller("create-1"),
            )
            chart_id = created["chartId"]
            doc = app.charts.entry("w1", chart_id).document
            assert doc.chartType == "heikin_ashi"
            assert doc.series["priceBasis"] == "last"

            # Edit -> undo -> redo via write_chart.
            edited = await entry.write_chart(
                models.WriteChartInput(operation={
                    "op": "edit", "chartId": chart_id, "baseRevision": 1,
                    "changes": [{"kind": "chart_type", "chartType": "candles"}],
                }),
                _caller("edit-1"),
            )
            assert edited["revision"] == 2
            one = await _call(app, "read_chart", {"view": "one", "chartId": chart_id})
            assert one["canUndo"] is True and one["canRedo"] is False
            assert one["replay"] == {"active": False, "at": None, "end": False}

            undone = await entry.write_chart(
                models.WriteChartInput(operation={"op": "undo", "chartId": chart_id}),
                _caller("undo-1"),
            )
            assert undone["revision"] == 3 and undone["canUndo"] is False and undone["canRedo"] is True
            assert app.charts.entry("w1", chart_id).document.chartType == "heikin_ashi"

            redone = await entry.write_chart(
                models.WriteChartInput(operation={"op": "redo", "chartId": chart_id}),
                _caller("redo-1"),
            )
            assert redone["revision"] == 4 and redone["canUndo"] is True and redone["canRedo"] is False
            assert app.charts.entry("w1", chart_id).document.chartType == "candles"

            # Open chart stream + attach synthetic runtime state to verify read_chart(view="one") + retry_indicator.
            chart_reader = Reader(await app.chart_stream("w1", chart_id))
            await chart_reader.until(lambda item: item["type"] == "document")
            flow = app.flow("w1", chart_id)
            ind_id = app.charts.entry("w1", chart_id).document.indicators[0].id
            fake_inst = Instance("inst-1", "k", app.catalog.definition({"source": "builtin", "id": "rsi"}), {})
            fake_inst.output = {"values": {"rsi": [55.0], "alertcondition:Overbought": [0]}}
            fake_inst.error = {"code": "script_error", "message": "boom", "line": 9}
            flow.bindings[ind_id] = SimpleNamespace(instance=fake_inst, unbind=lambda: None)

            one_live = await _call(app, "read_chart", {"view": "one", "chartId": chart_id})
            ind_live = one_live["indicators"][0]
            assert ind_live["outputs"] == ["rsi"]
            assert ind_live["error"] == {"code": "script_error", "message": "boom", "line": 9}

            retried_args: list[str | None] = []

            async def fake_retry(instance_id=None):
                retried_args.append(instance_id)

            flow.retry_indicator = fake_retry
            retry_res = await _call(app, "retry_indicator", {"chartId": chart_id, "instanceId": ind_id})
            assert retry_res == {"chartId": chart_id, "instanceId": ind_id}
            assert retried_args == [ind_id]

            # Delete chart -> emits chart_removed, deletes DB, and platform changes.revert restores it!
            ws_reader = Reader(app.workspace_stream("w1"))
            await ws_reader.until(lambda item: item["type"] == "snapshot")
            deleted = await entry.write_chart(
                models.WriteChartInput(operation={"op": "delete", "chartId": chart_id}),
                _caller("delete-1"),
            )
            assert deleted["deleted"] is True
            assert app.store.chart(chart_id) is None
            assert (await ws_reader.until(lambda item: item["type"] == "chart_removed"))["chartId"] == chart_id

            changes.revert(app, "delete-1", "undo")
            assert app.store.chart(chart_id) is not None
        finally:
            if chart_reader is not None:
                await chart_reader.stream.aclose()
            if ws_reader is not None:
                await ws_reader.stream.aclose()
            await app.close()

    asyncio.run(main())


def test_p1_write_alert_update_latest(tmp_path: Path):
    async def main():
        market = FakeMarket()
        ind_dir = tmp_path / "indicators"
        ind_dir.mkdir(exist_ok=True)
        (ind_dir / "my_sma.py").write_text(VALID_SMA, encoding="utf-8")
        app = ChartApp(market, tmp_path / "data", ind_dir)
        try:
            created = (await _call(app, "write_alert", {
                "operation": {
                    "op": "create",
                    "target": {"symbol": "okx:BTC/USDT", "timeframe": "1m"},
                    "conditions": [{
                        "left": {"kind": "indicator", "name": "my_sma.py", "output": "sma"},
                        "op": "greater",
                        "right": {"kind": "value", "value": 10},
                    }],
                },
            }))["alert"]

            # Modify indicator on disk so alert becomes outdated.
            (ind_dir / "my_sma.py").write_text(VALID_SMA.replace("Valid SMA", "Valid SMA v2"), encoding="utf-8")
            await app.alerts.check_health_async("w1")
            before = (await _call(app, "read_alert", {"view": "one", "alertId": created["id"]}))["alert"]
            assert before["outdated"] is True

            upgraded = (await _call(app, "write_alert", {
                "operation": {"op": "update_latest", "alertId": created["id"], "revision": before["revision"]},
            }))["alert"]
            assert upgraded["outdated"] is False
            assert upgraded["revision"] == before["revision"] + 1
        finally:
            await app.close()

    asyncio.run(main())
