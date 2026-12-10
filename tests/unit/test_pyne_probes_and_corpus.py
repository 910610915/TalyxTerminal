"""Executable PyneCore 6.10.7 probe suite, TALYX compatibility regressions, and complex Pine/MQL5 corpus tests.

Every documented pitfall & fix in ``pine.md`` / ``mql5.md`` / ``authoring.md`` is backed here by real
``preflight.check_ast`` and real ``ChartApp`` ``write_indicator`` (``worker.smoke``) execution.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from modules.chart.backend.app import ChartApp
from modules.chart.backend.pine import preflight
from tests.unit.chart.fake_market import FakeMarket
from tests.unit.test_chart_ai_upgrade import _call


def _ast_check(tmp_path: Path, name: str, code: str) -> preflight.PreflightResult:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(code, encoding="utf-8")
    return preflight.check_ast(p, p.parent if "/" in name else None)


# ── 1. Preflight Static Traps (every error/warning must trigger on bad pattern, pass on good fix) ──


@pytest.mark.parametrize(
    ("slug", "bad_code", "expected_substring"),
    [
        (
            "eq_none",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("T")\ndef main():\n    x = close\n    if x == None:\n        pass\n    plot(x, "x")\n',
            "is None",
        ),
        (
            "non_num_order",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("T")\ndef main():\n    a = "abc"\n    _ = a < "def"\n    plot(close, "c")\n',
            "operator.lt",
        ),
        (
            "future_with_security",
            '"""@pyne"""\nfrom __future__ import annotations\n'
            'from pynecore.lib import close, plot, request, script, syminfo\n'
            '@script.indicator("T")\ndef main():\n    plot(request.security(syminfo.tickerid, "D", close), "c")\n',
            "from __future__",
        ),
        (
            "lib_name_shadow",
            '"""@pyne"""\nfrom pynecore.lib import close, line, plot, script\n'
            '@script.indicator("T")\ndef main():\n    for line in [1, 2]:\n        pass\n    plot(close, "c")\n',
            "ImportNormalizer",
        ),
        (
            "lib_collection_subscript",
            '"""@pyne"""\nfrom pynecore.lib import close, line, plot, script\n'
            '@script.indicator("T")\ndef main():\n    _ = line.all[-1]\n    plot(close, "c")\n',
            "local variable first",
        ),
        (
            "syminfo_slice",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script, syminfo\n'
            '@script.indicator("T")\ndef main():\n    _ = syminfo.ticker[:3]\n    plot(close, "c")\n',
            "local variable first",
        ),
        (
            "uninit_series",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nfrom pynecore.types import Series\n'
            '@script.indicator("T")\ndef main():\n    x: Series[float]\n    x = close\n    plot(x, "x")\n',
            "no initializer",
        ),
        (
            "chained_series_assign",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nfrom pynecore.types import Series\n'
            '@script.indicator("T")\ndef main():\n    a: Series[float] = 0.0\n    b: Series[float] = 0.0\n'
            '    a = b = close\n    plot(a[1], "a")\n',
            "Chained assignment",
        ),
        (
            "series_return_ann",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nfrom pynecore.types import Series\n'
            'def helper(x) -> Series[float]:\n    return x\n'
            '@script.indicator("T")\ndef main():\n    plot(helper(close), "x")\n',
            "strips from imports",
        ),
        (
            "module_level_persistent",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nfrom pynecore.types import Persistent\n'
            'count: Persistent[int] = 0\n'
            '@script.indicator("T")\ndef main():\n    plot(close, "c")\n',
            "inside a function",
        ),
        (
            "nonlocal_persistent",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nfrom pynecore.types import Persistent\n'
            '@script.indicator("T")\ndef main():\n    p: Persistent[int] = 0\n'
            '    def bump():\n        nonlocal p\n        p = 1\n    bump()\n    plot(p, "p")\n',
            "nonlocal",
        ),
        (
            "del_persistent",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nfrom pynecore.types import Persistent\n'
            '@script.indicator("T")\ndef main():\n    p: Persistent[int] = 0\n    del p\n    plot(close, "c")\n',
            "state vector",
        ),
        (
            "outer_write_method",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nCACHE = []\n'
            '@script.indicator("T")\ndef main():\n    CACHE.append(close)\n    plot(close, "c")\n',
            "OuterWriteTransformer",
        ),
        (
            "outer_write_subscript",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\nCACHE = {}\n'
            '@script.indicator("T")\ndef main():\n    CACHE["a"] = close\n    plot(close, "c")\n',
            "OuterWriteTransformer",
        ),
        (
            "ta_in_class",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script, ta\n'
            'class Foo:\n    def calc(self, x):\n        return ta.sma(x, 5)\n'
            '@script.indicator("T")\ndef main():\n    plot(Foo().calc(close), "c")\n',
            "class method",
        ),
        (
            "ta_computed_callee",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script, ta\n'
            '@script.indicator("T")\ndef main():\n    plot((ta.ema if close > 0 else ta.sma)(close, 5), "c")\n',
            "computed/ternary/subscript callee",
        ),
        (
            "pyne_math_inf",
            '"""@pyne"""\nfrom pynecore.lib import close, math, plot, script\n'
            '@script.indicator("T")\ndef main():\n    x = math.inf\n    plot(close if close < x else 0.0, "c")\n',
            "math.inf",
        ),
        (
            "int_two_args",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("T")\ndef main():\n    _ = int("ff", 16)\n    plot(close, "c")\n',
            "builtins.int",
        ),
        (
            "color_3digit_hex",
            '"""@pyne"""\nfrom pynecore.lib import close, color, plot, script\n'
            '@script.indicator("T")\ndef main():\n    plot(close, "c", color=color.Color("#F00"))\n',
            "#FF0000",
        ),
        (
            "comp_iter_walrus",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("T")\ndef main():\n    xs = [1, 2]\n    _ = [i for i in (xs if close != 0 else [])]\n    plot(close, "c")\n',
            "comprehension iterable",
        ),
        (
            "main_kwonly_param",
            '"""@pyne"""\nfrom pynecore.lib import close, input, plot, script\n'
            '@script.indicator("T")\ndef main(*, length: int = input.int(14, "L")):\n    plot(close, "c")\n',
            "keyword-only",
        ),
        (
            "non_main_indicator",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("T")\ndef run():\n    plot(close, "c")\n',
            "def main",
        ),
        (
            "security_ltf_heikinashi",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo, ticker\n'
            '@script.indicator("T")\ndef main():\n'
            '    _ = request.security_lower_tf(ticker.heikinashi(syminfo.tickerid), "15", close)\n    plot(close, "c")\n',
            "NotImplementedError",
        ),
        (
            "tick_timeframe",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, request, script, syminfo\n'
            '@script.indicator("T")\ndef main():\n    plot(request.security(syminfo.tickerid, "1T", close), "c")\n',
            "TradingView uppercase timeframe",
        ),
        (
            "hline_in_helper",
            '"""@pyne"""\nfrom pynecore.lib import close, hline, plot, script\n'
            'def draw_lvl():\n    hline(50)\n'
            '@script.indicator("T")\ndef main():\n    draw_lvl()\n    plot(close, "c")\n',
            "directly inside def main()",
        ),
        (
            "forward_capturing_inner",
            '"""@pyne"""\nfrom pynecore.lib import close, plot, script\n'
            '@script.indicator("T")\ndef main():\n    k = 2.0\n'
            '    def a():\n        return b()\n    def b():\n        return close * k\n'
            '    plot(a(), "a")\n',
            "forward-calls",
        ),
    ],
)
def test_preflight_catches_verified_pynecore_traps(tmp_path: Path, slug: str, bad_code: str, expected_substring: str):
    res = _ast_check(tmp_path, f"{slug}.py", bad_code)
    assert res.error is not None, f"Expected preflight error for {slug}"
    assert expected_substring in res.error, f"Expected {expected_substring!r} in {res.error!r}"


def test_preflight_warnings_on_silent_pitfalls(tmp_path: Path):
    code = '''"""@pyne"""
from pynecore.lib import close, display, format, plot, script, session, string, ta


@script.indicator("WarnProbe")
def main():
    vals = [ta.ema(close, p) for p in (10, 20)]
    flag = session.isfirstbar
    txt = string.tostring(close, format.inherit)
    picked = close and vals[0]
    plot(picked if not flag else 0.0, "P", display=display.all - display.status_line, linestyle=plot.linestyle_dashed)
'''
    res = _ast_check(tmp_path, "warn_probe.py", code)
    assert res.error is None
    joined = "\n".join(res.warnings)
    assert "loop/comprehension" in joined
    assert "session.isfirstbar" in joined
    assert "format.inherit" in joined
    assert "a and b" in joined
    assert "display.*" in joined
    assert "linestyle" in joined


def test_all_builtin_indicators_pass_preflight_cleanly():
    builtins_dir = Path("modules/chart/backend/builtin")
    files = sorted(builtins_dir.glob("*.py"))
    assert len(files) >= 35
    for path in files:
        res = preflight.check_ast(path, None)
        assert res.error is None, f"False-positive preflight error on built-in {path.name}: {res.error}"
        assert res.warnings == [], f"Unexpected preflight warnings on built-in {path.name}: {res.warnings}"


# ── 2. TALYX Compatibility Fixes & Runtime Smoke Regressions ──


def test_talyx_compatibility_fixes_and_forming_bar_in_smoke(tmp_path: Path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        try:
            # 2a. Polyline with chart.point.from_index (contains na_int), label with y=na & text=na(str),
            #     hline(na(float)), bare input(color.red), StrEnum bare input, alert() with emoji, and weekly HTF.
            compat_code = '''"""@pyne"""
from enum import StrEnum
from pynecore.lib import (
    alert, bar_index, barmerge, chart, close, color, high, hline, input,
    label, line, na, plot, polyline, request, script, syminfo, ta, yloc,
)
from pynecore.types import Persistent


class Mode(StrEnum):
    FAST = "fast"
    SLOW = "slow"


@script.indicator("CompatAll", overlay=True, max_labels_count=200, max_polylines_count=50)
def main(
    tint=input(color.red, "Tint"),
    mode=input(Mode.FAST, "Mode"),
):
    pts: Persistent[list] = []
    if bar_index % 40 == 0:
        pts.append(chart.point.from_index(bar_index, close))
        if len(pts) >= 2:
            polyline.new(pts, line_color=tint, line_style=polyline.style_dashed)
        label.new(bar_index, na(float), "Sig", yloc=yloc.abovebar, color=tint)
        label.new(bar_index, high, na(str), color=tint)
    if bar_index == 10:
        alert("中文告警 🚀")
    assert polyline.style_dashed == line.style_dashed and polyline.style_dashed != ""
    w_sma = request.security(syminfo.tickerid, "W", ta.sma(close, 10), lookahead=barmerge.lookahead_on)
    hline(na(float), "EmptyLvl", color=tint)
    plot(w_sma if mode == Mode.FAST else close, "Out", color=tint)
'''
            res = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "compat_all.py", "content": compat_code},
            })
            chk = res["check"]
            assert chk["error"] is None, f"Unexpected error: {chk['error']}"
            assert chk["smokeRun"]["status"] == "ok"
            assert chk["smokeRun"]["bars"] == 260
            assert chk["allNaOutputs"] == []
            assert chk["smokeRun"]["drawings"].get("polylines", 0) >= 1
            assert chk["smokeRun"]["drawings"].get("labels", 0) >= 1

            # 2b. Forming-bar-only crash MUST be caught by smoke() (which steps 1 forming tick after LIVE_TRANSITION).
            forming_crash = '''"""@pyne"""
from pynecore.lib import barstate, close, plot, script


@script.indicator("FormingCrash")
def main():
    if barstate.isrealtime and not barstate.isconfirmed:
        raise ValueError("forming-bar-only bug")
    plot(close, "c")
'''
            res_form = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "forming_crash.py", "content": forming_crash},
            })
            assert res_form["check"]["smokeRun"]["status"] == "error"
            assert "forming-bar-only bug" in (res_form["check"]["error"] or "")
            assert res_form["check"]["line"] == 8

            # 2c. Bare int() float-index crash with sequence multiplication emits PyneCore hint.
            mul_crash = '''"""@pyne"""
from pynecore.lib import close, plot, script


@script.indicator("MulCrash")
def main():
    buf = [0.0] * int(4)
    plot(close + buf[0], "c")
'''
            res_mul = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "mul_crash.py", "content": mul_crash},
            })
            assert res_mul["check"]["smokeRun"]["status"] == "error"
            assert "builtins.int" in (res_mul["check"]["error"] or "")
        finally:
            await app.close()

    asyncio.run(main())


# ── 3. Complex Pine & MQL5 Indicator Corpus (end-to-end write_indicator + smoke) ──


def test_complex_pine_and_mql5_indicator_corpus(tmp_path: Path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        try:
            # Corpus 1: Complex Pine SMC-style (200-bar ATR, 50-bar swings, OB boxes, tables, HTF security, alerts).
            pine_smc = '''"""@pyne"""
from builtins import int as py_int
from pynecore.lib import (
    alertcondition, bar_index, barmerge, barstate, box, close, color, high,
    input, label, line, low, na, plot, position, request, script, syminfo,
    ta, table,
)
from pynecore.types import Persistent, Series


@script.indicator("Corpus SMC", overlay=True, max_lines_count=300, max_boxes_count=150, max_labels_count=300)
def main(
    swing_len: int = input.int(50, "Swing length", minval=10),
    bull_col: color.Color = input.color(color.teal, "Bull"),
    bear_col: color.Color = input.color(color.red, "Bear"),
):
    atr200 = ta.atr(200)
    htf_close = request.security(syminfo.tickerid, "D", close[1], lookahead=barmerge.lookahead_on)
    hi_win: Series[float] = ta.highest(high, swing_len)
    lo_win: Series[float] = ta.lowest(low, swing_len)
    bias: Persistent[int] = 0
    blocks: Persistent[list] = []
    signals = [False, False]
    sw_n = py_int(swing_len)
    idx = py_int(bar_index)
    if idx >= sw_n and not na(atr200):
        if close > hi_win[1]:
            bias = 1
            signals[py_int(0)] = True
            b = box.new(idx - 3, high, idx, low, bgcolor=color.new(bull_col, 85), border_color=bull_col)
            blocks.append(b)
            line.new(idx - 5, hi_win[1], idx, hi_win[1], color=bull_col)
            label.new(idx, high, "BOS", color=bull_col, textcolor=color.white)
        elif close < lo_win[1]:
            bias = -1
            signals[py_int(1)] = True
            b = box.new(idx - 3, high, idx, low, bgcolor=color.new(bear_col, 85), border_color=bear_col)
            blocks.append(b)
    if barstate.islast:
        tbl = table.new(position.top_right, 2, 1)
        table.cell(tbl, 0, 0, "Bias", text_color=color.white)
        table.cell(tbl, 1, 0, "Bull" if bias >= 0 else "Bear", text_color=bull_col if bias >= 0 else bear_col)
    plot(bias, "Bias", color=bull_col if bias >= 0 else bear_col)
    plot(htf_close, "HTF Close", color=color.gray)
    alertcondition(signals[0], title="Bull BOS")
    alertcondition(signals[1], title="Bear BOS")
'''
            r1 = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "corpus_pine_smc.py", "content": pine_smc},
            })
            assert r1["check"]["error"] is None, r1["check"]["error"]
            assert r1["check"]["warnings"] == [], r1["check"]["warnings"]
            assert r1["check"]["smokeRun"]["status"] == "ok"
            assert r1["check"]["allNaOutputs"] == []
            assert r1["check"]["outputs"] == ["Bias", "HTF Close"]

            # Corpus 2: Multi-file Pine package with ticker.heikinashi + request.security_lower_tf + polyline.
            pkg_main = '''"""@pyne"""
from pynecore.lib import (
    bar_index, chart, close, color, open, plot, polyline, request, script, syminfo, ticker, volume,
)
from pynecore.types import Persistent
import calc_lib


@script.indicator("Corpus MultiFile", overlay=True, max_polylines_count=50)
def main():
    ha_o, ha_c = request.security(ticker.heikinashi(syminfo.tickerid), "60", (open, close))
    ltf_vols = request.security_lower_tf(syminfo.tickerid, "15", volume)
    score = calc_lib.blend(ha_o, ha_c, ltf_vols)
    pts: Persistent[list] = []
    if bar_index % 50 == 0:
        pts.append(chart.point.from_index(bar_index, close))
        if len(pts) >= 2:
            polyline.new(pts, line_color=color.blue, line_style=polyline.style_dotted)
    plot(score, "Score", color=color.aqua)
'''
            pkg_helper = '''"""@pyne"""
from pynecore.lib import na


def blend(ha_o, ha_c, vols):
    total_v = 0.0
    if vols:
        for v in vols:
            if not na(v):
                total_v += v
    if na(ha_o) or na(ha_c):
        return 0.0
    return (ha_c - ha_o) + (0.0001 * total_v)
'''
            await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "corpus_pkg/main.py", "content": pkg_main},
            })
            r2 = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "corpus_pkg/calc_lib.py", "content": pkg_helper},
            })
            assert r2["check"]["error"] is None, r2["check"]["error"]
            assert r2["check"]["warnings"] == [], r2["check"]["warnings"]
            assert r2["check"]["smokeRun"]["status"] == "ok"
            assert r2["check"]["allNaOutputs"] == []

            # Corpus 3: MQL5-ported multi-buffer + state machine + MQL5 iMACD/iStochastic/iHighest + H4 MTF + OBJ_TREND.
            mql5_port = '''"""@pyne"""
from builtins import int as py_int
from enum import StrEnum
from pynecore.lib import (
    alertcondition, bar_index, barmerge, close, color, fill, high, input,
    line, low, na, nz, plot, request, script, syminfo, ta,
)
from pynecore.types import Persistent, PersistentSeries, Series


class MaMode(StrEnum):
    EMA = "EMA"
    SMA = "SMA"
    SMMA = "SMMA"


def htf_sma(period):
    s: Series[float] = ta.sma(close, period)
    return s[1]


@script.indicator("Corpus MQL5 Port", overlay=False, max_lines_count=100)
def main(
    mode: MaMode = input.enum(MaMode.EMA, "MA Mode"),
    fast: int = input.int(12, "Fast", minval=1),
    slow: int = input.int(26, "Slow", minval=2),
    sig_len: int = input.int(9, "Signal", minval=1),
    stoch_k: int = input.int(14, "Stoch K", minval=2),
    stoch_slowing: int = input.int(3, "Slowing", minval=1),
    stoch_d: int = input.int(3, "Stoch D", minval=1),
):
    # MQL5 iMACD: signal line is SMA of MACD line (not EMA).
    macd_raw, _, _ = ta.macd(close, fast, slow, sig_len)
    macd_sig = ta.sma(macd_raw, sig_len)
    # MQL5 iStochastic(K, D, slowing)
    raw_k = ta.stoch(close, high, low, stoch_k)
    k_line = ta.sma(raw_k, stoch_slowing)
    d_line = ta.sma(k_line, stoch_d)
    # MQL5 iHighest shift equivalent: -ta.highestbars
    hi_shift = -ta.highestbars(high, 20)
    # Recursive IIR buffer (MQL5 buf[i] = alpha * x + (1 - alpha) * buf[i-1])
    iir: PersistentSeries[float] = na(float)
    alpha = 2.0 / (fast + 1.0)
    iir = nz(macd_raw, 0.0) if na(iir[1]) else alpha * nz(macd_raw, 0.0) + (1.0 - alpha) * iir[1]
    # C-style integer division toward zero
    bucket = py_int((close - low) / (high - low) * 10.0) if (high - low) > 0 else 0
    # MQL5 PERIOD_H4 -> "240"
    h4_ma = request.security(syminfo.tickerid, "240", htf_sma(20), lookahead=barmerge.lookahead_on)
    # MQL5 OBJ_TREND kept in Persistent[list]
    trends: Persistent[list] = []
    if bar_index > 30 and bar_index % 60 == 0:
        trends.append(line.new(py_int(bar_index) - 10, nz(iir[10], 0.0), py_int(bar_index), nz(iir, 0.0), color=color.orange))
    dyn_col = color.teal if nz(iir, 0.0) >= nz(macd_sig, 0.0) else color.red
    p_macd = plot(iir if mode == MaMode.EMA else macd_raw, "MACD", color=dyn_col)
    p_sig = plot(macd_sig, "Signal", color=color.orange)
    fill(p_macd, p_sig, color=color.new(dyn_col, 80))
    plot(k_line, "Stoch K", color=color.blue)
    plot(d_line, "Stoch D", color=color.silver)
    plot(hi_shift + bucket + (0.0 if na(h4_ma) else 0.001 * h4_ma), "Composite", color=color.gray)
    alertcondition(ta.crossover(iir, macd_sig), title="MQL5 Bull Cross")
'''
            r3 = await _call(app, "write_indicator", {
                "operation": {"op": "create", "name": "corpus_mql5_port.py", "content": mql5_port},
            })
            assert r3["check"]["error"] is None, r3["check"]["error"]
            assert r3["check"]["warnings"] == [], r3["check"]["warnings"]
            assert r3["check"]["smokeRun"]["status"] == "ok"
            assert r3["check"]["allNaOutputs"] == []
            assert r3["check"]["outputs"] == ["MACD", "Signal", "Stoch K", "Stoch D", "Composite"]
        finally:
            await app.close()

    asyncio.run(main())
