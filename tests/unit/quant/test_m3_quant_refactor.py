"""Targeted unit tests for Milestone M3-Quant (A3 + S2):
1. Backend Signal timeframe capabilities (`read_object(part="options")` with `disabled` + `reason`).
2. `sweep.py` -> `sweep/` package split compatibility (imports, worker resolution, grid sweep, walk-forward).
3. `strategy_inputs.py` and `report.py` split compatibility.
"""
from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.quant.backend import strategy_capabilities, strategy_inputs
from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.native import strategy_engine
from modules.quant.native.strategy_engine import report, sweep
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.sweep import tick_sweep
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec


class _FakeCtx:
    def __init__(self, caps: dict[str, list[str]]) -> None:
        self._caps = caps
        self.actions = {"market.read_coverage": True}

    async def call(self, action: str, payload: dict):
        assert action == "market.read_coverage"
        symbols = payload.get("symbols") or []
        return {
            "capabilities": {
                sym: {"barTimeframes": self._caps[sym], "subMinuteTimeframes": []}
                for sym in symbols
                if sym in self._caps
            },
            "columns": [],
            "rows": [],
            "nextCursor": None,
        }


def test_signal_backend_timeframe_capabilities_index_daily_only() -> None:
    obj = {
        "mode": "formula",
        "settings": {
            "mode": "formula",
            "data": {"index": {"instrument": {"instrumentId": "IDX:SP500"}}, "timeframe": "1d"},
        },
    }
    opts = asyncio.run(SignalAdapter().read_options(obj, None))
    assert "timeframes" in opts
    tfs = {item["id"]: item for item in opts["timeframes"]}
    assert set(tfs.keys()) == set(strategy_capabilities.SIGNAL_TIMEFRAMES)
    assert tfs["1d"]["enabled"] is True
    assert tfs["1d"]["disabled"] is False
    assert tfs["1d"]["reason"] is None
    for intraday in ("1m", "5m", "15m", "30m", "1h", "4h", "12h"):
        assert tfs[intraday]["enabled"] is False
        assert tfs[intraday]["disabled"] is True
        assert tfs[intraday]["reason"]


def test_signal_backend_timeframe_capabilities_universe_intersection() -> None:
    ctx = _FakeCtx({
        "BINANCE:BTC/USDT": ["1m", "5m", "15m", "1h", "4h", "1d"],
        "US:AAPL": ["1h", "1d"],
    })
    services = SimpleNamespace(ctx=ctx, lists=None, freeze_store=None)
    obj = {
        "mode": "formula",
        "settings": {
            "mode": "formula",
            "data": {
                "symbols": [
                    {"instrument": {"instrumentId": "BINANCE:BTC/USDT"}},
                    {"instrument": {"instrumentId": "US:AAPL"}},
                ],
                "timeframe": "1d",
            },
        },
    }
    opts = asyncio.run(SignalAdapter().read_options(obj, services))
    tfs = {item["id"]: item for item in opts["timeframes"]}
    assert tfs["1h"]["enabled"] is True
    assert tfs["1h"]["disabled"] is False
    assert tfs["1h"]["reason"] is None
    assert tfs["1d"]["enabled"] is True
    assert tfs["1d"]["disabled"] is False
    assert tfs["1m"]["enabled"] is False
    assert tfs["1m"]["disabled"] is True
    assert tfs["1m"]["reason"]
    assert tfs["5m"]["enabled"] is False
    assert tfs["5m"]["disabled"] is True
    assert tfs["5m"]["reason"]


def test_signal_backend_timeframe_capabilities_empty_universe_graceful() -> None:
    opts = asyncio.run(SignalAdapter().read_options({"mode": "formula", "settings": {"data": {}}}, None))
    tfs = opts["timeframes"]
    assert len(tfs) == len(strategy_capabilities.SIGNAL_TIMEFRAMES)
    assert all(item["enabled"] is True and item["disabled"] is False and item["reason"] is None for item in tfs)


def test_signal_and_strategy_resolve_research_list_dict_members_without_string_coercion() -> None:
    """ResearchLists.read() returns full Market instrument dicts; capabilities must resolve them directly."""

    class _StrictCtx:
        def __init__(self) -> None:
            self.actions = {"market.read_coverage": True, "market.instruments.get": True}
            self.coverage_calls: list[list[str]] = []

        async def call(self, action: str, payload: dict):
            if action == "market.instruments.get":
                # Must never receive dict entries in symbols: list[str]
                assert all(isinstance(sym, str) for sym in payload.get("symbols") or [])
                return {"items": [], "nextCursor": None}
            assert action == "market.read_coverage"
            syms = list(payload.get("symbols") or [])
            assert all(isinstance(s, str) and not s.startswith("{") for s in syms)
            self.coverage_calls.append(syms)
            caps = {
                "US:AAPL": {"barTimeframes": ["1d"], "subMinuteTimeframes": [], "supportsSubMinute": False, "supportsQuotesHistory": False, "supportsTradesHistory": False},
                "BINANCE:BTC/USDT": {"barTimeframes": ["1m", "5m", "1h", "1d"], "subMinuteTimeframes": [], "supportsSubMinute": False, "supportsQuotesHistory": False, "supportsTradesHistory": True},
            }
            return {
                "capabilities": {sym: caps[sym] for sym in syms if sym in caps},
                "columns": [],
                "rows": [],
                "nextCursor": None,
            }

    class _FakeLists:
        def read(self, list_id: str) -> dict:
            assert list_id == "list_mixed"
            return {
                "id": list_id,
                "name": "Mixed",
                "members": [
                    {"instrumentId": "US:AAPL", "symbol": "AAPL", "venueId": "US", "assetClass": "equity", "marketType": "spot"},
                    {"instrumentId": "BINANCE:BTC/USDT", "symbol": "BTC/USDT", "venueId": "BINANCE", "assetClass": "crypto", "marketType": "spot"},
                ],
            }

    ctx = _StrictCtx()
    services = SimpleNamespace(ctx=ctx, lists=_FakeLists(), freeze_store=None)

    sig_obj = {"mode": "formula", "settings": {"mode": "formula", "data": {"list": "list_mixed", "timeframe": "1d"}}}
    sig_opts = asyncio.run(SignalAdapter().read_options(sig_obj, services))
    sig_tfs = {item["id"]: item for item in sig_opts["timeframes"]}
    assert ctx.coverage_calls[-1] == ["US:AAPL", "BINANCE:BTC/USDT"]
    assert sig_tfs["1d"]["enabled"] is True
    assert sig_tfs["1h"]["enabled"] is False
    assert sig_tfs["1m"]["enabled"] is False

    # Code universe with candidates.list also resolves dict members cleanly
    code_sig_obj = {
        "mode": "code",
        "settings": {
            "mode": "code",
            "data": {"universe": "code", "candidates": {"list": "list_mixed"}, "timeframe": "1d"},
        },
    }
    code_opts = asyncio.run(SignalAdapter().read_options(code_sig_obj, services))
    assert {item["id"]: item["enabled"] for item in code_opts["timeframes"]}["1h"] is False

    # StrategyAdapter._resolve_object_instruments shares the same research-list fix
    strat_obj = {"kind": "strategy", "settings": {"data": {"list": "list_mixed", "timeframe": "1d"}}}
    resolved_insts = asyncio.run(StrategyAdapter()._resolve_object_instruments(strat_obj, services))
    assert [inst["instrumentId"] for inst in resolved_insts] == ["US:AAPL", "BINANCE:BTC/USDT"]


def test_signal_timeframe_capabilities_edge_cases_and_zh_cn_tooltips() -> None:
    # 1. Explicit empty barTimeframes disables all bar intervals
    empty_bars = strategy_capabilities.build_signal_timeframe_options(
        [{"instrumentId": "US:NO_BARS"}],
        coverage_capabilities={"US:NO_BARS": {"barTimeframes": []}},
    )
    assert all(item["enabled"] is False and item["disabled"] is True and item["reason"] for item in empty_bars)

    # 2. Partial coverage (one instrument missing summary) still constrains by the covered instrument
    partial = strategy_capabilities.build_signal_timeframe_options(
        [{"instrumentId": "US:DAILY_ONLY"}, {"instrumentId": "US:UNKNOWN"}],
        coverage_capabilities={"US:DAILY_ONLY": {"barTimeframes": ["1d"]}},
    )
    partial_map = {item["id"]: item for item in partial}
    assert partial_map["1d"]["enabled"] is True
    assert partial_map["1h"]["enabled"] is False

    # 3. zh-CN tooltips for index-only and unsupported timeframes are accurate Chinese text
    prev_lang = sdk_i18n.language()
    zh_path = Path(__file__).resolve().parents[3] / "modules" / "quant" / "locales" / "zh-CN.json"
    sdk_i18n.configure({"zh-CN": zh_path}, "zh-CN")
    try:
        idx_opts = strategy_capabilities.build_signal_timeframe_options(is_index=True)
        idx_map = {item["id"]: item for item in idx_opts}
        assert idx_map["1h"]["reason"] == "指数成分标的仅支持日线周期。"
        assert "应用后将切换" not in idx_map["1h"]["reason"]

        unsupported_opts = strategy_capabilities.build_signal_timeframe_options(
            [{"instrumentId": "US:AAPL"}],
            coverage_capabilities={"US:AAPL": {"barTimeframes": ["1d"]}},
        )
        unsupported_map = {item["id"]: item for item in unsupported_opts}
        assert "1h" in unsupported_map["1h"]["reason"]
        assert "不支持" in unsupported_map["1h"]["reason"] or "并非所有标的" in unsupported_map["1h"]["reason"]
    finally:
        sdk_i18n.configure({}, prev_lang)


def _sample_market_data(n_bars: int = 160):
    day_ns = 86_400_000_000_000
    t0 = 1_704_153_600_000_000_000  # 2024-01-02 UTC
    open_ns = np.arange(n_bars, dtype=np.int64) * day_ns + t0
    close_ns = open_ns + 23_400_000_000_000
    base = 100.0 + np.cumsum(np.sin(np.arange(n_bars) / 6.0) * 0.8 + 0.1)
    ohlc = base[:, None]
    spec = InstrumentSpec(symbol="TEST", market="US", currency="USD", timezone="UTC")
    return build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=ohlc.copy(),
        raw_high=ohlc * 1.01,
        raw_low=ohlc * 0.99,
        raw_close=ohlc.copy(),
        raw_volume=np.full((n_bars, 1), 100_000.0),
    )


_DUMMY_SMA_SOURCE = """
class Strategy:
    def on_start(self, ctx):
        self.fast = int(ctx.params["fast"])
        self.slow = int(ctx.params["slow"])
        self.sym = ctx.instruments[0]
        ctx.indicators.sma("f", self.fast)
        ctx.indicators.sma("s", self.slow)

    def on_bars(self, ctx, bars):
        if ctx.bar_index < self.slow:
            return
        fv, sv = ctx.indicator("f", self.sym), ctx.indicator("s", self.sym)
        if fv > sv and ctx.portfolio.position_qty(self.sym) <= 0:
            ctx.broker.target_weight(self.sym, 0.5)
        elif fv < sv and ctx.portfolio.position_qty(self.sym) > 0:
            ctx.broker.close(self.sym)
"""


def test_sweep_package_split_compatibility_and_execution() -> None:
    pkg_dir = Path(sweep.__file__).resolve().parent
    assert pkg_dir.name == "sweep"
    assert not (pkg_dir.parent / "sweep.py").exists()

    expected_exports = (
        "expand_axes",
        "sweep_neighbours",
        "sweep_edges",
        "parse_duration_ns",
        "estimate_tick_callbacks",
        "run_sweep",
        "slice_market_data",
        "window_rates",
        "run_walk_forward",
        "run_tick_mmap_sweep",
        "run_tick_walk_forward",
        "build_tick_mmap_workspace",
        "cleanup_orphan_mmap_dirs",
        "_compute_walk_windows",
        "_compute_time_walk_windows_ns",
        "_derive_warmup_bars",
        "_stitch_tick_wf_results",
        "_peak_rss_bytes",
    )
    for name in expected_exports:
        assert hasattr(sweep, name), f"Missing sweep.{name}"
    for name in ("expand_axes", "run_sweep", "run_walk_forward", "sweep_edges", "sweep_neighbours"):
        assert hasattr(strategy_engine, name), f"Missing strategy_engine.{name}"

    # Verify tick sweep worker module path resolves under strategy_engine (not sweep)
    parent_pkg = tick_sweep.__package__.rsplit(".", 1)[0]
    worker_mod = f"{parent_pkg}._tick_sweep_worker"
    assert worker_mod.endswith("strategy_engine._tick_sweep_worker")
    assert importlib.import_module(worker_mod) is not None

    # Execute grid sweep + walk-forward cleanly after split
    data = _sample_market_data(220)
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", lightweight=True)
    axes = [
        {"name": "fast", "values": [3, 5]},
        {"name": "slow", "values": [10, 15]},
    ]
    _norm_axes, combos = sweep.expand_axes(axes)
    assert len(combos) == 4

    sw_res = asyncio.run(
        sweep.run_sweep(
            data,
            axes,
            cfg,
            source=_DUMMY_SMA_SOURCE,
            max_workers=1,
        )
    )
    assert sw_res["total"] == 4
    assert sw_res["completed"] == 4
    assert sw_res["failed"] == 0
    assert len(sw_res["cells"]) == 4

    wf_res = sweep.run_walk_forward(
        data,
        axes,
        cfg,
        source=_DUMMY_SMA_SOURCE,
        window_type="rolling",
        unit="month",
        train_length=3,
        test_length=1,
        pick_by="sharpe",
        max_workers=1,
        include_run_result=True,
    )
    assert len(wf_res["windows"]) >= 2
    assert wf_res["runResult"] is not None
    assert len(wf_res["stitched"]) > 0


def test_strategy_inputs_and_report_split_exports() -> None:
    for name in (
        "SessionTimeBounds",
        "session_time_bounds_from_freeze",
        "load_market_data_from_freeze",
        "build_tick_signals",
        "load_temp_signal_frame",
        "resolve_risk_free_for_run",
        "resolve_benchmark_for_run",
    ):
        assert hasattr(strategy_inputs, name), f"Missing strategy_inputs.{name}"

    for name in (
        "SECTIONS_TOC",
        "build_strategy_report",
        "build_report",
        "build_trade_rows",
        "build_order_and_fill_rows",
        "build_ledger_rows",
    ):
        assert hasattr(report, name), f"Missing report.{name}"


@pytest.mark.parametrize(
    ("axes", "expected"),
    [
        ([{"name": "a", "values": [1, 2]}], [{"a": 1}, {"a": 2}]),
        ([], [{}]),
    ],
)
def test_expand_axes_edge_cases(axes, expected) -> None:
    _, combos = sweep.expand_axes(axes)
    assert combos == expected
