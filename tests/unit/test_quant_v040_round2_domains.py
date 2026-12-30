"""Regression tests for v0.4.0 Round 2 non-strategy Quant domain fixes (Q2-13, Q2-16 #10/#11/#17/#18/#19/#21)."""
from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import allocation_runs as alloc_runs
from modules.quant.backend import notebook_extract
from modules.quant.backend import signal_runs as sig_runs
from modules.quant.backend.adapters import register_default_adapters
from modules.quant.backend.adapters.notebook import NotebookAdapter, empty_notebook_doc, make_cell
from modules.quant.backend.data_freeze import DataFreezeStore
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.library_store import LibraryStore
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.public_inputs import ReadRun
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import allocation_run as alloc_native_run
from modules.quant.native import formula as F
from modules.quant.native.allocation_prices import build_pool_panel
from modules.quant.native.signal_engine import SignalPanel
from modules.quant.quant_api import notebook as nb_api
from modules.quant.quant_api.research import ResearchData
from tests.unit.quant_clocks import clock_from_bars

# ── 1. Q2-13: Crypto currency=None, quote="USDT" FX handling ─────────────────


def _ms(ts) -> int:
    stamp = pd.Timestamp(ts)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    return int(round(stamp.timestamp() * 1000))


def _make_daily_bars(
    dates: pd.DatetimeIndex,
    prices_by_col: dict[str, list[float]],
    inst_ids: dict[str, str],
) -> pd.DataFrame:
    rows = []
    for i, ts in enumerate(dates):
        lbl = _ms(ts)
        open_ms = lbl + 9 * 3600_000
        close_ms = lbl + 16 * 3600_000
        for col, px_list in prices_by_col.items():
            px = px_list[i]
            if px is None or not math.isfinite(px):
                continue
            rows.append({
                "time": open_ms,
                "openAt": open_ms,
                "closeAt": close_ms,
                "knownAt": close_ms,
                "sessionDate": str(ts.date()),
                "label": lbl,
                "column": col,
                "instrumentId": inst_ids[col],
                "open": float(px),
                "high": float(px) * 1.01,
                "low": float(px) * 0.99,
                "close": float(px),
                "volume": 1_000.0,
                "turnover": float(px) * 1_000.0,
                "mp": 1.0,
                "mv": 1.0,
            })
    return pd.DataFrame(rows)


def test_q2_13_signal_apply_panel_fx_mixed_stock_and_multiquote_crypto():
    dates = pd.bdate_range("2024-03-01", periods=5, tz="UTC")
    bars_mixed = _make_daily_bars(
        dates,
        {"US:AAPL": [100.0] * 5, "BINANCE:BTC/USDT": [60_000.0] * 5},
        {"US:AAPL": "id_aapl", "BINANCE:BTC/USDT": "id_btc_usdt"},
    )
    info_mixed = {
        "timeframe": "1d",
        "annualization": 252,
        "instruments": [
            {"instrumentId": "id_aapl", "column": "US:AAPL", "displaySymbol": "AAPL", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"},
            {"instrumentId": "id_btc_usdt", "column": "BINANCE:BTC/USDT", "displaySymbol": "BTC/USDT", "assetClass": "crypto", "currency": None, "quote": "USDT", "calendarId": "24_7"},
        ],
    }
    panel_mixed = SignalPanel.from_bars(bars_mixed, info_mixed)
    # Mixed USD stock + crypto (currency=None, quote="USDT") must NOT crash on empty currency.
    sig_runs._apply_panel_fx(panel_mixed, info_mixed, fx=None)
    assert np.allclose(panel_mixed.fx, 1.0)

    # Multi-quote crypto universe (USDT + EUR + JPY, all currency=None) MUST convert non-USD quotes to USD.
    bars_crypto = _make_daily_bars(
        dates,
        {"BINANCE:BTC/USDT": [60_000.0] * 5, "BINANCE:BTC/EUR": [50_000.0] * 5, "BINANCE:BTC/JPY": [9_000_000.0] * 5},
        {"BINANCE:BTC/USDT": "id_usdt", "BINANCE:BTC/EUR": "id_eur", "BINANCE:BTC/JPY": "id_jpy"},
    )
    info_crypto = {
        "timeframe": "1d",
        "annualization": 365,
        "instruments": [
            {"instrumentId": "id_usdt", "column": "BINANCE:BTC/USDT", "displaySymbol": "BTC/USDT", "assetClass": "crypto", "currency": None, "quote": "USDT", "calendarId": "24_7"},
            {"instrumentId": "id_eur", "column": "BINANCE:BTC/EUR", "displaySymbol": "BTC/EUR", "assetClass": "crypto", "currency": None, "quote": "EUR", "calendarId": "24_7"},
            {"instrumentId": "id_jpy", "column": "BINANCE:BTC/JPY", "displaySymbol": "BTC/JPY", "assetClass": "crypto", "currency": None, "quote": "JPY", "calendarId": "24_7"},
        ],
    }
    panel_crypto = SignalPanel.from_bars(bars_crypto, info_crypto)
    t0 = _ms(dates[0])
    fx_payload = {
        "byInstrument": {
            "FX:EUR_USD": {"invert": False, "rows": [{"knownAt": t0, "close": 1.20}]},
            "FX:JPY_USD": {"invert": True, "rows": [{"knownAt": t0, "close": 150.0}]},
        }
    }
    sig_runs._apply_panel_fx(panel_crypto, info_crypto, fx_payload)
    assert np.allclose(panel_crypto.fx[:, 0], 1.0)
    assert np.allclose(panel_crypto.fx[:, 1], 1.20)
    assert np.allclose(panel_crypto.fx[:, 2], 1.0 / 150.0)
    amt = panel_crypto.derived("amount")
    assert np.allclose(amt[:, 0], 60_000_000.0)
    assert np.allclose(amt[:, 1], 50_000.0 * 1_000.0 * 1.20)
    assert np.allclose(amt[:, 2], 9_000_000.0 * 1_000.0 / 150.0)


def test_q2_13_allocation_non_usd_with_crypto_benchmark_applies_fx(tmp_path: Path):
    dates = pd.bdate_range("2024-01-02", periods=60, tz="UTC")
    n = len(dates)
    rng = np.random.default_rng(19)
    p_cn1 = (100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.01, n)))).tolist()
    p_cn2 = (50.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, n)))).tolist()
    bars = _make_daily_bars(
        dates,
        {"CN:600519": p_cn1, "CN:000001": p_cn2},
        {"CN:600519": "id_cn1", "CN:000001": "id_cn2"},
    )
    clocks = {"XSHG": clock_from_bars(bars)}
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "instruments": [
            {"instrumentId": "id_cn1", "column": "CN:600519", "symbol": "CN:600519", "displaySymbol": "600519", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG", "timezone": "Asia/Shanghai"},
            {"instrumentId": "id_cn2", "column": "CN:000001", "symbol": "CN:000001", "displaySymbol": "000001", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG", "timezone": "Asia/Shanghai"},
        ],
        "calendars": clocks,
        "coverage": {"start": str(dates[0].date()), "end": str(dates[-1].date())},
    }
    # BTC/USDT benchmark is flat 50,000 USD while USD/CNY climbs linearly from 7.0 -> 7.7 (+10% in CNY terms!).
    usd_cny = np.linspace(7.0, 7.7, n)
    bench_rows = [
        {"label": _ms(ts), "closeAt": _ms(ts) + 16 * 3600_000, "knownAt": _ms(ts), "close": 50_000.0}
        for ts in dates
    ]
    fx_rows = [
        {"label": _ms(ts), "closeAt": _ms(ts) + 16 * 3600_000, "knownAt": _ms(ts), "close": float(usd_cny[i])}
        for i, ts in enumerate(dates)
    ]
    extras = {
        "benchmark": {
            "kind": "benchmark",
            "byInstrument": {
                "BINANCE:BTC/USDT": {
                    "instrument": {"instrumentId": "id_btc", "symbol": "BINANCE:BTC/USDT", "assetClass": "crypto", "currency": None, "quote": "USDT"},
                    "rows": bench_rows,
                }
            },
        },
        "fx": {
            "kind": "fx",
            "byInstrument": {
                "FX:CNY_USD": {"invert": True, "rows": fx_rows},
            },
        },
    }
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        committed = store.write_freeze(
            fingerprint_payload={"test": "q2_13_alloc_crypto_bench"},
            timeframe="1d",
            start_date=str(dates[0].date()),
            end_date=str(dates[-1].date()),
            bars=bars,
            info=info,
            extras=extras,
        )
        mat_bars, mat_info = alloc_runs._read_allocation_material(store, committed["freezeId"])
        assert mat_info["benchmarks"]["BINANCE:BTC/USDT"]["currency"] == "USD"

        pool_rows = [
            {"ticker": "CN:600519", "group": "Stocks", "currency": "CNY"},
            {"ticker": "CN:000001", "group": "Stocks", "currency": "CNY"},
        ]
        params = {
            "objective": "equal_weight",
            "lookback": 20,
            "frequency": "monthly",
            "currency": "CNY",
            "benchmark": "BINANCE:BTC/USDT",
            "pool": pool_rows,
        }
        wired_bars, wired_params = alloc_runs._wire_fx_and_benchmark({}, params, pool_rows, mat_bars, mat_info)
        bench_col = mat_info["benchmarks"]["BINANCE:BTC/USDT"]["column"]
        assert wired_params["fxColumns"][bench_col] == {"column": "FX:CNY_USD", "invert": True}

        out = alloc_native_run.execute_allocation_run(
            bars=wired_bars,
            settings=wired_params,
            output_dir=tmp_path / "alloc_out",
            zones={"CN:600519": "Asia/Shanghai", "CN:000001": "Asia/Shanghai"},
            calendars={"CN:600519": "XSHG", "CN:000001": "XSHG"},
            sessions=clocks,
        )
        daily_tbl = pd.read_parquet(tmp_path / "alloc_out" / "tables" / "daily.parquet")
        # Benchmark equity in CNY MUST increase due to USD/CNY appreciation (not stay flat 1.0!).
        assert float(daily_tbl["benchmark"].iloc[-1]) > 1.03
        assert out["metrics"]["benchmarkLabel"] == "BINANCE:BTC/USDT"
    finally:
        store.close()


# ── 2. Q2-16 #10: Formula _scan regex parity ─────────────────────────────────


def test_q2_16_10_formula_scan_regex_parity_derived_and_lib_fields():
    assert F.FIELD_PATTERN in F.TOKEN.pattern
    fields = {
        "$close": {},
        "$derived.coinglass.oi": {},
        "$lib.my-sig": {},
        "$lib.v1.2": {},
    }
    expr = "Mean($derived.coinglass.oi, 3) + $lib.my-sig - $lib.v1.2"
    assert F.check(expr, fields=fields) is None
    tree = F.parse(expr, fields=fields)
    assert F.leaves(tree) == ["$derived.coinglass.oi", "$lib.my-sig", "$lib.v1.2"]

    # Unknown multi-segment or hyphenated field reports the FULL token, not a truncated prefix.
    with pytest.raises(F.FormulaError) as err:
        F.parse("$derived.coinglass.unknown", fields=fields)
    assert err.value.kind == "field"
    assert "$derived.coinglass.unknown" in err.value.message

    with pytest.raises(F.FormulaError) as err2:
        F.parse("$lib.other-sig", fields=fields)
    assert err2.value.kind == "field"
    assert "$lib.other-sig" in err2.value.message

    # End-to-end SignalPanel formula evaluation for all three field styles.
    dates = pd.bdate_range("2024-01-02", periods=6, tz="UTC")
    bars = _make_daily_bars(dates, {"S1": [10.0] * 6, "S2": [20.0] * 6}, {"S1": "i1", "S2": "i2"})
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "instruments": [
            {"instrumentId": "i1", "column": "S1", "displaySymbol": "S1", "assetClass": "crypto", "calendarId": "24_7"},
            {"instrumentId": "i2", "column": "S2", "displaySymbol": "S2", "assetClass": "crypto", "calendarId": "24_7"},
        ],
    }
    panel = SignalPanel.from_bars(bars, info)
    oi_mat = np.tile(np.arange(1.0, 7.0)[:, None], (1, 2))
    my_sig = np.full((6, 2), 5.0)
    v12 = np.full((6, 2), 1.5)
    panel.fields["derived.coinglass.oi"] = oi_mat
    panel.library["my-sig"] = my_sig
    panel.library["v1.2"] = v12

    out = panel.formula(expr)
    # Row 5: Mean([4, 5, 6]) + 5.0 - 1.5 = 5.0 + 5.0 - 1.5 = 8.5
    assert np.allclose(out[5], 8.5, atol=1e-12)


# ── 3. Q2-16 #11: q.show_in_chart(run, symbol=...) ──────────────────────────


def test_q2_16_11_show_in_chart_uses_instrument_id_and_surfaces_errors(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_rpc(op, req, timeout=None):
        calls.append((op, req))
        if op == "quant.read_run":
            # Strictly validate against real Pydantic ReadRun (extra="forbid")!
            validated = ReadRun.model_validate(req)
            return {
                "data": {
                    "layer": {
                        "id": f"layer:{validated.runId}:{validated.instrumentId}",
                        "label": "Persisted",
                        "instrumentId": validated.instrumentId or "vi1_spy",
                        "timeframe": "1d",
                        "adjustment": "split_dividend",
                        "window": {"from": "2024-01-01T00:00:00Z", "to": "2024-02-01T00:00:00Z"},
                        "panes": [],
                        "series": [],
                        "markers": [],
                    }
                }
            }
        return {"chartId": "ch_9", "revision": 1}

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_rpc)

    persisted = nb_api.RunHandle(
        {
            "runId": "run_abc",
            "name": "Saved",
            "state": "completed",
            "cell": 2,
            "symbols": {
                "instruments": [
                    {"instrumentId": "vi1_spy", "symbol": "US:SPY", "displaySymbol": "SPY", "column": "US:SPY"},
                    {"instrumentId": "vi1_qqq", "symbol": "US:QQQ", "displaySymbol": "QQQ", "column": "US:QQQ"},
                ]
            },
        },
        {},
    )
    nb_api.show_in_chart(persisted, symbol="SPY")
    assert calls[0] == ("quant.read_run", {"runId": "run_abc", "part": "chartLayer", "cell": 2, "instrumentId": "vi1_spy"})
    assert "symbol" not in calls[0][1]
    assert calls[1][0] == "chart.write_chart"
    assert calls[1][1]["operation"]["layers"][0]["instrumentId"] == "vi1_spy"

    # Direct instrumentId also passes ReadRun validation cleanly.
    calls.clear()
    nb_api.show_in_chart(persisted, symbol="vi1_qqq")
    assert calls[0][1]["instrumentId"] == "vi1_qqq"

    # Real RPC / ContractError MUST surface honestly instead of silently emitting an empty chart!
    def failing_rpc(op, req, timeout=None):
        calls.append((op, req))
        if op == "quant.read_run":
            raise ContractError("invalid_input", "Choose a unique instrument from this run.")
        raise AssertionError("chart.write_chart must NOT be called when read_run fails")

    calls.clear()
    monkeypatch.setattr(nb_api, "_channel", lambda: failing_rpc)
    with pytest.raises(ContractError, match="Choose a unique instrument"):
        nb_api.show_in_chart(persisted, symbol="UNKNOWN")
    assert len(calls) == 1 and calls[0][0] == "quant.read_run"


# ── 4. Q2-16 #17: Notebook extraction (all Strategy handlers + Allocation pins)


def test_q2_16_17_notebook_extract_all_v040_strategy_handlers(tmp_path: Path):
    lib = LibraryStore(tmp_path / "lib")
    try:
        _, ver = lib.publish_version(
            kind="signal",
            name="TickAlpha",
            values=pd.DataFrame({
                "date": ["2024-06-14"],
                "instrument": ["BINANCE:BTC/USDT"],
                "symbol": ["BTC/USDT"],
                "field": ["value"],
                "value": [1.0],
                "availableAt": ["2024-06-14T20:00:00Z"],
            }),
            source_kind="import",
            meta={},
        )
        handlers = [
            ("on_bar", "def on_bar(self, ctx, bar):\n        return alpha"),
            ("on_bars", "def on_bars(self, ctx, bars):\n        return alpha"),
            ("on_tick", "def on_tick(self, ctx, tick):\n        return alpha"),
            ("on_trade", "def on_trade(self, ctx, trade):\n        return alpha"),
            ("on_aggregated_bar", "def on_aggregated_bar(self, ctx, tf_rank, bar):\n        return alpha"),
            ("on_timer", "def on_timer(self, ctx, timer_id, fire_ns):\n        return alpha"),
        ]
        for h_name, method_src in handlers:
            order = [
                {"id": "c1", "type": "code", "source": "bars = q.data(['BINANCE:BTC/USDT'], '1m', '2024-01-01')\nalpha = q.library.read('TickAlpha')\n"},
                {"id": "c2", "type": "code", "source": f"class Strat_{h_name}:\n    {method_src}\n"},
            ]
            prev = notebook_extract.preview(["c1", "c2"], order, "strategy", library_store=lib)
            assert prev["valid"] is True, f"{h_name} failed: {prev['conflicts']}"
            assert prev["libraryInputs"] == {"alpha": ver["versionId"]}
            assert "ctx.signals.cross_section('alpha')" in prev["code"]
    finally:
        lib.close()


def test_q2_16_17_notebook_extract_allocation_wires_strategy_returns_pool(tmp_path: Path):
    records = WorkRecords(tmp_path / "work")
    lib_store = LibraryStore(tmp_path / "work" / "library")
    registry = register_default_adapters(AdapterRegistry())
    ctx = SimpleNamespace(publish=lambda *_a, **_k: None, workspace=lambda: "ws-1")
    store = ObjectStore(ctx, records, registry, library=SimpleNamespace(store=lib_store))
    try:
        ret_df = pd.DataFrame({
            "date": ["2024-01-02", "2024-01-03", "2024-01-04"],
            "value": [0.01, -0.005, 0.008],
            "availableAt": ["2024-01-02T21:00:00Z", "2024-01-03T21:00:00Z", "2024-01-04T21:00:00Z"],
        })
        _, v_a = lib_store.publish_version(
            kind="strategy_returns", name="StratA", values=ret_df, source_kind="import",
            currency="USD", calendar_id="XNYS", net_of_cost=True, meta={"unit": "return"},
        )
        _, v_b = lib_store.publish_version(
            kind="strategy_returns", name="StratB", values=ret_df, source_kind="import",
            currency="USD", calendar_id="XNYS", net_of_cost=True, meta={"unit": "return"},
        )
        _, v_sig = lib_store.publish_version(
            kind="signal", name="NotAStrat", values=pd.DataFrame({
                "date": ["2024-01-02"], "instrument": ["US:SPY"], "symbol": ["SPY"],
                "field": ["value"], "value": [1.0], "availableAt": ["2024-01-02T21:00:00Z"],
            }), source_kind="import", meta={},
        )

        nb = store.create({"kind": "notebook", "name": "Alloc NB"}, workspace_id="ws-1")
        nb_adapter = registry.get("notebook")
        assert isinstance(nb_adapter, NotebookAdapter)
        nb_path = Path(nb["directory"]) / nb["entry"]
        doc = empty_notebook_doc([
            make_cell("code", "sa = q.library.read('StratA')\nsb = q.library.read('StratB')", cell_id="strats"),
            make_cell("code", "bars = q.data(['US:SPY'], '1d', '2024-01-02')", cell_id="mkt"),
            make_cell(
                "code",
                "def weights(returns_window, prev_weights, ctx=None):\n"
                "    score_a = float(sa.mean())\n"
                "    w = returns_window.iloc[-1] * 0.0 + (1.0 / len(returns_window.columns))\n"
                "    return w if score_a > -1.0 else w\n",
                cell_id="w_fn",
            ),
            make_cell("code", "sig_bad = q.library.read('NotAStrat')", cell_id="sig_cell"),
            make_cell("code", "def weights(returns_window, prev_weights, ctx=None):\n    return prev_weights + sig_bad\n", cell_id="w_bad"),
        ])
        nb_path.write_text(json.dumps(doc), encoding="utf-8")

        # 1) Mixed Market + strategy_returns extraction wires params.pool with ZERO orphan libraryInputs!
        extracted = nb_adapter.extract_for_create(nb, target_kind="allocation", cells=["strats", "mkt", "w_fn"], library_store=lib_store)
        assert extracted["valid"] is True, extracted["conflicts"]
        assert extracted["createPayload"]["libraryInputs"] == {}
        assert extracted["createPayload"]["params"]["pool"] == [
            {"versionId": v_a["versionId"], "group": "Strategies", "name": "StratA"},
            {"versionId": v_b["versionId"], "group": "Strategies", "name": "StratB"},
        ]
        assert f"sa = returns_window[{v_a['versionId']!r}]" in extracted["code"]

        # Create real Allocation object via fromNotebook & verify refs are bound to pool:0 / pool:1!
        baseline = {k: extracted[k] for k in ("expectedVersion", "expectedProjectDigest", "previewDigest")}
        created = store.create({
            "kind": "allocation",
            "name": "Extracted Alloc",
            "fromNotebook": {"objectId": nb["id"], "cells": ["strats", "mkt", "w_fn"], **baseline},
        }, workspace_id="ws-1")
        assert created["settings"]["libraryInputs"] == {}
        assert [r["versionId"] for r in created["settings"]["params"]["pool"]] == [v_a["versionId"], v_b["versionId"]]
        refs = {(r["versionId"], r["bindingKind"]) for r in lib_store.owner_refs(created["id"])}
        assert refs == {(v_a["versionId"], "pool:0"), (v_b["versionId"], "pool:1")}

        # Extracted weights() executes cleanly against a returns_window keyed by versionId!
        ns: dict = {}
        exec(extracted["code"], ns)  # noqa: S102
        ret_win = pd.DataFrame({v_a["versionId"]: [0.01, 0.02], v_b["versionId"]: [0.005, 0.01], "US:SPY": [0.0, 0.01]})
        w_out = ns["weights"](ret_win, pd.Series(0.0, index=ret_win.columns))
        assert math.isclose(float(w_out.sum()), 1.0, abs_tol=1e-12)

        # 2) Pure strategy_returns pool (NO q.data call) also extracts cleanly!
        pure = nb_adapter.extract_for_create(nb, target_kind="allocation", cells=["strats", "w_fn"], library_store=lib_store)
        assert pure["valid"] is True, pure["conflicts"]
        assert len(pure["createPayload"]["params"]["pool"]) == 2

        # 3) Referencing a signal snapshot inside Allocation weights() is cleanly rejected.
        bad = nb_adapter.extract_for_create(nb, target_kind="allocation", cells=["mkt", "sig_cell", "w_bad"], library_store=lib_store)
        assert bad["valid"] is False
        assert any("strategy_returns" in msg for msg in bad["conflicts"])
        assert v_sig["versionId"] not in [r.get("versionId") for r in (bad["createPayload"].get("params") or {}).get("pool", [])]
    finally:
        lib_store.close()
        records.close()


# ── 5. Q2-16 #18: ResearchData multi-venue displaySymbol collisions ──────────


def test_q2_16_18_research_data_multivenue_display_symbol_collision_vwap_and_fx():
    dates = pd.bdate_range("2024-04-01", periods=15, tz="UTC")
    rows = []
    for ts in dates:
        lbl = _ms(ts)
        for col, iid in (("BTC/EUR@BINANCE", "id_bn"), ("BTC/EUR@GATE", "id_gt")):
            rows.append({
                "label": lbl,
                "openAt": lbl,
                "closeAt": lbl + 86_400_000,
                "knownAt": lbl + 86_400_000,
                "column": col,
                "instrumentId": iid,
                "open": 50_000.0,
                "high": 51_000.0,
                "low": 49_000.0,
                "close": 50_000.0,
                "volume": 10.0,
                # Independent real turnover giving raw_vwap = 50,500 inside [49,000, 51,000] and != close.
                "turnover": 505_000.0,
                "mp": 1.0,
                "mv": 1.0,
            })
    info = {
        "timeframe": "1d",
        "annualization": 365,
        "instruments": [
            {"column": "BTC/EUR@BINANCE", "instrumentId": "id_bn", "displaySymbol": "BTC/EUR", "venueId": "BINANCE", "source": "binance", "assetClass": "crypto", "currency": None, "quote": "EUR"},
            {"column": "BTC/EUR@GATE", "instrumentId": "id_gt", "displaySymbol": "BTC/EUR", "venueId": "GATE", "source": "gate", "assetClass": "crypto", "currency": None, "quote": "EUR"},
        ],
    }
    fx_extra = {
        "byInstrument": {
            "FX:EUR_USD": {"invert": False, "rows": [{"knownAt": _ms(dates[0]), "close": 1.25}]},
        }
    }
    rd = ResearchData(pd.DataFrame(rows), info, extras={"fx": fx_extra})
    rd.readable = True

    assert list(rd.close.columns) == ["BTC/EUR@BINANCE", "BTC/EUR@GATE"]

    # Gate spot MUST be blocked in vwap while Binance keeps real turnover-based VWAP!
    vwap_df = rd.vwap
    assert np.allclose(vwap_df["BTC/EUR@BINANCE"].to_numpy(), 50_500.0, atol=1e-9)
    assert vwap_df["BTC/EUR@GATE"].isna().all()

    # Single-currency EUR pool keeps local currency (1.0) to match SignalPanel parity.
    fx_sc = rd._fx_frame()
    assert np.allclose(fx_sc["BTC/EUR@BINANCE"].to_numpy(), 1.0)
    assert np.allclose(fx_sc["BTC/EUR@GATE"].to_numpy(), 1.0)

    # Multi-currency pool (EUR + USDT) with colliding displaySymbol "BTC/EUR" across Binance & Gate:
    # _fx_frame & data.size MUST resolve BOTH colliding columns to EUR (1.25), while USDT stays 1.0!
    rows_mc = list(rows)
    for ts in dates:
        lbl = _ms(ts)
        rows_mc.append({
            "label": lbl,
            "openAt": lbl,
            "closeAt": lbl + 86_400_000,
            "knownAt": lbl + 86_400_000,
            "column": "ETH/USDT@BINANCE",
            "instrumentId": "id_eth",
            "open": 3_000.0,
            "high": 3_100.0,
            "low": 2_900.0,
            "close": 3_000.0,
            "volume": 100.0,
            "turnover": 300_000.0,
            "mp": 1.0,
            "mv": 1.0,
        })
    info_mc = {
        **info,
        "instruments": [
            *info["instruments"],
            {"column": "ETH/USDT@BINANCE", "instrumentId": "id_eth", "displaySymbol": "ETH/USDT", "venueId": "BINANCE", "source": "binance", "assetClass": "crypto", "currency": None, "quote": "USDT"},
        ],
    }
    rd_mc = ResearchData(pd.DataFrame(rows_mc), info_mc, extras={"fx": fx_extra})
    rd_mc.readable = True
    fx_df = rd_mc._fx_frame()
    assert np.allclose(fx_df["BTC/EUR@BINANCE"].to_numpy(), 1.25)
    assert np.allclose(fx_df["BTC/EUR@GATE"].to_numpy(), 1.25)
    assert np.allclose(fx_df["ETH/USDT"].to_numpy(), 1.0)
    size_df = rd_mc.size
    assert np.allclose(size_df["BTC/EUR@BINANCE"].iloc[-1], 505_000.0 * 1.25, rtol=1e-9)
    assert np.allclose(size_df["BTC/EUR@GATE"].iloc[-1], 505_000.0 * 1.25, rtol=1e-9)
    assert np.allclose(size_df["ETH/USDT"].iloc[-1], 300_000.0, rtol=1e-9)


# ── 6. Q2-16 #19: Multi-timezone openAt lookahead & in-process q.backtest ────


def test_q2_16_19_attach_available_at_multitz_cn_us_zero_lookahead():
    days = ["2024-03-01", "2024-03-04", "2024-03-05", "2024-03-06"]
    rows = []
    for d in days:
        lbl = _ms(pd.Timestamp(d, tz="UTC"))
        cn_open = _ms(f"{d}T01:30:00Z")
        cn_close = _ms(f"{d}T07:00:00Z")
        us_open = _ms(f"{d}T14:30:00Z")
        us_close = _ms(f"{d}T21:00:00Z")
        rows.append({
            "time": cn_open, "openAt": cn_open, "closeAt": cn_close, "knownAt": cn_close,
            "sessionDate": d, "label": lbl, "column": "CN:600519", "instrumentId": "id_cn",
            "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10_000.0, "mp": 1.0, "mv": 1.0,
        })
        rows.append({
            "time": us_open, "openAt": us_open, "closeAt": us_close, "knownAt": us_close,
            "sessionDate": d, "label": lbl, "column": "US:SPY", "instrumentId": "id_us",
            "open": 500.0, "high": 505.0, "low": 495.0, "close": 500.0, "volume": 100_000.0, "mp": 1.0, "mv": 1.0,
        })
    bars_df = pd.DataFrame(rows)
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "dailyAnnualization": 252,
        "instruments": [
            {"instrumentId": "id_cn", "column": "CN:600519", "symbol": "CN:600519", "displaySymbol": "600519", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG", "timezone": "Asia/Shanghai"},
            {"instrumentId": "id_us", "column": "US:SPY", "symbol": "US:SPY", "displaySymbol": "SPY", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS", "timezone": "America/New_York"},
        ],
    }

    # Direct unit verification of _attach_available_at for both openAt and closeAt (including readable displaySymbol!).
    sig_tidy = pd.DataFrame({
        "date": ["2024-03-01", "2024-03-01", "2024-03-04", "2024-03-04"],
        "symbol": ["600519", "SPY", "CN:600519", "US:SPY"],
        "value": [1.0, 2.0, 3.0, 4.0],
    })
    open_out = nb_api._attach_available_at(sig_tidy, bars_df, info, t_rule="openAt", avail_col=None)
    assert open_out["availableAt"].iloc[0] == pd.Timestamp("2024-03-01T01:30:00Z")
    assert open_out["availableAt"].iloc[1] == pd.Timestamp("2024-03-01T14:30:00Z")  # US open, NOT CN 01:30Z!
    assert open_out["availableAt"].iloc[2] == pd.Timestamp("2024-03-04T01:30:00Z")
    assert open_out["availableAt"].iloc[3] == pd.Timestamp("2024-03-04T14:30:00Z")

    close_out = nb_api._attach_available_at(sig_tidy, bars_df, info, t_rule="closeAt", avail_col=None)
    assert close_out["availableAt"].iloc[0] == pd.Timestamp("2024-03-01T07:00:00Z")  # CN close, NOT US 21:00Z!
    assert close_out["availableAt"].iloc[1] == pd.Timestamp("2024-03-01T21:00:00Z")

    # End-to-end in-process q.backtest with CN + US + openAt: at CN close (07:00Z), US same-day signal MUST NOT leak!
    fx_extra = {"byInstrument": {"FX:CNY_USD": {"invert": True, "rows": [{"knownAt": _ms("2024-02-28T00:00:00Z"), "close": 7.2}]}}}
    rd = ResearchData(bars_df, info, extras={"corporate_actions": {"byInstrument": {}}, "fx": fx_extra})
    rd.readable = True

    sig_wide = pd.DataFrame(
        {"600519": [10.0, 20.0, 30.0, 40.0], "SPY": [100.0, 200.0, 300.0, 400.0]},
        index=pd.DatetimeIndex(days, tz="UTC", name="date"),
    )
    observed: list[tuple[pd.Timestamp, float | None, float | None]] = []

    class ProbeStrat:
        def on_bars(self, ctx, bars):
            ts = pd.Timestamp(ctx.now_ns, unit="ns", tz="UTC")
            cn_val = ctx.signals.get("signal", "CN:600519")
            us_val = ctx.signals.get("signal", "US:SPY")
            observed.append((ts, None if cn_val is None or not math.isfinite(cn_val) else float(cn_val),
                             None if us_val is None or not math.isfinite(us_val) else float(us_val)))

    handle = nb_api.backtest(ProbeStrat, data=rd, temp_signal=sig_wide, timing_rule="openAt", run_settings={"currency": "USD"})
    assert handle.state == "completed"
    # First bar is 2024-03-01T07:00:00Z (CN close): CN signal 10.0 is visible; US signal 100.0 (14:30Z) MUST be None!
    day1_cn = next(row for row in observed if row[0] == pd.Timestamp("2024-03-01T07:00:00Z"))
    assert day1_cn[1] == 10.0
    assert day1_cn[2] is None
    # Next bar is 2024-03-01T21:00:00Z (US close): US signal 100.0 is now visible!
    day1_us = next(row for row in observed if row[0] == pd.Timestamp("2024-03-01T21:00:00Z"))
    assert day1_us[2] == 100.0


def test_q2_16_19_backtest_auto_fetch_perp_includes_mark_index_and_warns_missing_ca(tmp_path: Path, monkeypatch):
    # 1) Auto-fetch for CRYPTO_PERP includes "mark" and "index" extras and feeds ClockEngine cleanly.
    dates = pd.date_range("2024-05-01", periods=6, freq="D", tz="UTC")
    perp_rows = []
    mark_rows = []
    for i, ts in enumerate(dates):
        ms = _ms(ts)
        px = 60_000.0 + i * 200.0
        perp_rows.append({
            "time": ms, "openAt": ms, "closeAt": ms + 86_400_000, "knownAt": ms + 86_400_000,
            "sessionDate": str(ts.date()), "label": ms, "column": "BINANCE:BTC/USDT:USDT",
            "instrumentId": "id_btc_perp", "open": px, "high": px * 1.01, "low": px * 0.99,
            "close": px, "volume": 500.0, "mp": 1.0, "mv": 1.0,
        })
        mark_rows.append({"time": ms, "open": px, "high": px * 1.005, "low": px * 0.995, "close": px})

    bars_path = tmp_path / "perp_bars.parquet"
    info_path = tmp_path / "perp_info.json"
    mark_path = tmp_path / "perp_mark.json"
    index_path = tmp_path / "perp_index.json"
    pd.DataFrame(perp_rows).to_parquet(bars_path, index=False)
    perp_info = {
        "timeframe": "1d",
        "annualization": 365,
        "dailyAnnualization": 365,
        "instruments": [{
            "instrumentId": "id_btc_perp",
            "column": "BINANCE:BTC/USDT:USDT",
            "symbol": "BINANCE:BTC/USDT:USDT",
            "displaySymbol": "BTC/USDT:USDT",
            "venueId": "BINANCE",
            "assetClass": "crypto",
            "marketType": "swap",
            "currency": None,
            "quote": "USDT",
            "settle": "USDT",
            "contractMultiplier": 1.0,
            "adjustmentEligible": False,
            "calendarId": "24_7",
            "timezone": "UTC",
        }],
    }
    info_path.write_text(json.dumps(perp_info), encoding="utf-8")
    mark_path.write_text(json.dumps({"kind": "mark", "byInstrument": {"id_btc_perp": mark_rows}}), encoding="utf-8")
    index_path.write_text(json.dumps({"kind": "index", "byInstrument": {"id_btc_perp": mark_rows}}), encoding="utf-8")

    seen_freeze_reqs: list[dict] = []

    def fake_freeze_rpc(op, req, timeout=None):
        assert op == "quant.freeze_research_bars"
        seen_freeze_reqs.append(req)
        return {
            "freezeId": "frz_perp_1",
            "bars": {"path": str(bars_path)},
            "info": {"path": str(info_path)},
            "extras": {
                "mark": {"path": str(mark_path)},
                "index": {"path": str(index_path)},
            },
        }

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_freeze_rpc)

    class HoldPerp:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("BINANCE:BTC/USDT:USDT", 0.05)

    perp_handle = nb_api.backtest(
        HoldPerp,
        symbols=["BINANCE:BTC/USDT:USDT"],
        timeframe="1d",
        start="2024-05-01",
        end="2024-05-06",
        poll_interval=0,
    )
    assert perp_handle.state == "completed"
    assert len(seen_freeze_reqs) == 1
    assert "mark" in seen_freeze_reqs[0]["extras"]
    assert "index" in seen_freeze_reqs[0]["extras"]
    assert not any(w.get("code") == "missing_corporate_actions" for w in perp_handle.warnings)

    # 2) Caller-supplied equity ResearchData without corporate_actions emits explicit UserWarning + result warning!
    eq_dates = pd.bdate_range("2024-06-03", periods=8, tz="UTC")
    eq_rows = []
    for i, ts in enumerate(eq_dates):
        ms = _ms(ts)
        # 2:1 split at bar 4 -> mp jumps from 0.5 to 1.0
        px = 200.0 if i < 4 else 100.0
        mp = 0.5 if i < 4 else 1.0
        eq_rows.append({
            "time": ms, "openAt": ms, "closeAt": ms + 6 * 3600_000, "knownAt": ms + 6 * 3600_000,
            "sessionDate": str(ts.date()), "label": ms, "column": "US:AAPL", "instrumentId": "id_aapl",
            "open": px, "high": px * 1.01, "low": px * 0.99, "close": px, "volume": 100_000.0, "mp": mp, "mv": mp,
        })
    eq_info = {
        "timeframe": "1d",
        "annualization": 252,
        "dailyAnnualization": 252,
        "instruments": [{
            "instrumentId": "id_aapl", "column": "US:AAPL", "symbol": "US:AAPL", "displaySymbol": "AAPL",
            "assetClass": "equity", "adjustmentEligible": True, "currency": "USD", "calendarId": "XNYS", "timezone": "America/New_York",
        }],
    }
    rd_no_ca = ResearchData(pd.DataFrame(eq_rows), eq_info, extras=None)

    class HoldEq:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("US:AAPL", 10.0)

    with pytest.warns(UserWarning, match="corporate_actions"):
        eq_handle = nb_api.backtest(HoldEq, data=rd_no_ca)
    ca_warns = [w for w in eq_handle.warnings if w.get("code") == "missing_corporate_actions"]
    assert len(ca_warns) == 1
    assert ca_warns[0]["factorChangesDetected"] is True

    # Supplying corporate_actions extra suppresses the warning completely.
    rd_with_ca = ResearchData(pd.DataFrame(eq_rows), eq_info, extras={"corporate_actions": {"byInstrument": {}}})
    eq_clean = nb_api.backtest(HoldEq, data=rd_with_ca)
    assert not any(w.get("code") == "missing_corporate_actions" for w in eq_clean.warnings)


# ── 7. Q2-16 #21: Allocation delisted foreign asset phantom FX returns ───────


def test_q2_16_21_allocation_delisted_foreign_asset_zero_phantom_fx_returns():
    dates = pd.bdate_range("2024-05-01", periods=10)
    labels = dates.as_unit("ms").asi8
    # EU_DELIST (EUR): trades day 0, local holiday day 1, trades days 2..4, then DELISTED on days 5..9 (None).
    # US_DELIST (USD): same lifecycle in base currency for direct parity comparison.
    # US_ALIVE (USD): trades all 10 days.
    # FX:EUR_USD: moves 1.0 -> 1.1 on holiday day 1 (live revaluation!), stays 1.1 on days 2..4,
    # then surges 1.2 -> 1.6 on days 5..9 AFTER EU_DELIST delisted!
    series_map = {
        "EU_DELIST": [100.0, None, 100.0, 100.0, 100.0, None, None, None, None, None],
        "US_DELIST": [100.0, None, 100.0, 100.0, 100.0, None, None, None, None, None],
        "US_ALIVE": [50.0] * 10,
        "FX:EUR_USD": [1.0, 1.1, 1.1, 1.1, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6],
    }
    bars = pd.DataFrame([
        {"label": int(lbl), "column": col, "close": float(px)}
        for col, vals in series_map.items()
        for lbl, px in zip(labels, vals, strict=True)
        if px is not None
    ])
    settings = {
        "currency": "USD",
        "pool": [
            {"ticker": "EU_DELIST", "currency": "EUR", "group": "Stocks"},
            {"ticker": "US_DELIST", "currency": "USD", "group": "Stocks"},
            {"ticker": "US_ALIVE", "currency": "USD", "group": "Stocks"},
        ],
    }
    panel = build_pool_panel(bars, ["EU_DELIST", "US_DELIST", "US_ALIVE"], settings=settings)

    # 1) Active local holiday (day 1, before last valid day 4): EUR move revalues live position by +10%!
    assert panel["unionReturns"]["EU_DELIST"].loc[dates[1]] == pytest.approx(0.10, abs=1e-12)
    assert not bool(panel["tradedMask"]["EU_DELIST"].loc[dates[1]])

    # 2) `last` valid date comes from un-filled price series (day 4, NOT day 9!).
    assert panel["last"]["EU_DELIST"] == dates[4]
    assert panel["last"]["US_DELIST"] == dates[4]
    assert panel["last"]["US_ALIVE"] == dates[9]

    # 3) After delisting (days 5..9), EU_DELIST holds flat base-currency close (110.0) and strictly 0.0% return,
    #    matching base-currency US_DELIST with ZERO phantom FX returns!
    assert np.allclose(panel["unionCloses"]["EU_DELIST"].loc[dates[4]:].to_numpy(), 110.0, atol=1e-12)
    assert np.allclose(panel["unionReturns"]["EU_DELIST"].loc[dates[5]:].to_numpy(), 0.0, atol=1e-12)
    assert np.allclose(panel["unionReturns"]["US_DELIST"].loc[dates[5]:].to_numpy(), 0.0, atol=1e-12)
