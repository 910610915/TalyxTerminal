"""Locking unit tests for the decomposed `strategy_report*` and `object_data*` modules."""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

ROOT = Path(__file__).resolve().parents[2]
QUANT_DIR = ROOT / "modules" / "quant"


# --------------------------------------------------------------------------- Dual-layout import & symbol parity
def test_strategy_report_dual_import_layouts_work_in_isolation():
    """`strategy_report` must import cleanly both as `modules.quant.native.strategy_report` (without
    `modules/quant` on sys.path) and as `native.strategy_report` (Nautilus worker layout)."""
    env = {
        **os.environ,
        "TEMP": str(ROOT / "output" / "tmp"),
        "TMP": str(ROOT / "output" / "tmp"),
    }

    # 1. Package layout from repo root (without modules/quant on sys.path)
    code_pkg = (
        "import sys; "
        f"sys.path = [p for p in sys.path if not p.replace('\\\\', '/').endswith('modules/quant')]; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "import modules.quant.native.strategy_report as sr; "
        "assert hasattr(sr, 'Report') and hasattr(sr, 'Missing') and hasattr(sr, 'write'); "
        "assert hasattr(sr, 'label_native') and hasattr(sr, 'native_bdata') and hasattr(sr, 'order_counts'); "
        "assert sr.AT_END == 'Unfilled at end'; "
        "print('PKG_OK')"
    )
    proc_pkg = subprocess.run([sys.executable, "-B", "-c", code_pkg], capture_output=True, text=True, env=env, check=False)
    assert proc_pkg.returncode == 0, f"Package layout failed:\n{proc_pkg.stderr}"
    assert "PKG_OK" in proc_pkg.stdout

    # 2. Worker layout with modules/quant on sys.path
    code_worker = (
        "import sys; "
        f"sys.path.insert(0, {str(QUANT_DIR)!r}); "
        "import native.strategy_report as sr; "
        "from native.strategy_report import Report, Missing, CRISES, write, write_light; "
        "assert sr.Report is Report and sr.Missing is Missing; "
        "assert 'stocks' in CRISES and 'crypto' in CRISES; "
        "print('WORKER_OK')"
    )
    proc_worker = subprocess.run([sys.executable, "-B", "-c", code_worker], capture_output=True, text=True, env=env, check=False)
    assert proc_worker.returncode == 0, f"Worker layout failed:\n{proc_worker.stderr}"
    assert "WORKER_OK" in proc_worker.stdout


def test_facade_reexports_all_expected_symbols():
    """Verify every historical symbol remains importable from `strategy_report` and `object_data`."""
    from modules.quant.backend import object_data
    from modules.quant.native import strategy_report

    expected_report_symbols = {
        "NS", "DAY_NS", "LOG_IN_WORK", "BENCH_NONE", "CRISES", "ORDER_TYPES", "REASONS", "STATUSES",
        "AT_END", "LIQUIDATION_STOP", "ORDER_STATES", "TRADE_COLUMNS", "EXTRA_COLUMNS", "Missing",
        "Report", "order_status", "_is_liquidation_tag", "is_liquidation_stop", "order_counts",
        "day_of_ns", "figures_in", "day", "money", "clock_ns", "ms", "day_ms", "series_points",
        "stat_of", "as_native", "drawdown_of", "scored_stats", "traded_value", "compounded_total",
        "label_native", "plain_templates", "_plain", "native_bdata", "price_text", "quantity_text",
        "whole_bins", "write_light", "write",
    }
    missing_sr = expected_report_symbols - set(dir(strategy_report))
    assert not missing_sr, f"Missing strategy_report exports: {missing_sr}"

    expected_object_data_symbols = {
        "M", "research_inputs", "PERIOD_MS", "CAPITAL", "RAW", "TERMS_BATCH", "FIRST_DAY", "ORDER",
        "PRICES_BATCH", "SESSION_SCHEMA", "_freeze_locks",
        "frozen_lists", "public_summary", "day_ms", "yesterday", "check_range", "bar_coverage",
        "pending_daily_close", "resolve_until", "resolve_through", "frozen_data", "day_label",
        "required_settings", "resolve_text", "resolve_series", "verified_routes", "routes",
        "route_name", "check_routes", "preflight", "shared_instrument", "decimals", "close_times",
        "terms_series_for", "trading_terms", "fees_for", "one_fee", "assumed_fees", "sized",
        "instrument_terms", "stock_commission", "venue_for", "freeze_quote_files",
        "resolve_cfd_fx_pairs", "freeze_cfd_fx_rates", "freeze_m1_bars", "bar_type",
        "composite_bar_type", "daily_annualization", "left_out", "none_left", "without_prices",
        "left_out_text", "stock_like", "engine_bars", "record_missing_bars", "session_table",
        "write_strategy_input", "prepare", "prepare_reusing", "_prepare_reusing", "defaults",
    }
    missing_od = expected_object_data_symbols - set(dir(object_data))
    assert not missing_od, f"Missing object_data exports: {missing_od}"


# --------------------------------------------------------------------------- strategy_report_common & Plotly helpers
def test_plotly_label_native_strips_styling_and_decodes_bdata():
    from modules.quant.native.strategy_report_common import figures_in, label_native, native_bdata

    arr_1d = np.array([1.25, np.nan, 3.5], dtype="<f8")
    arr_2d = np.array([[1.0, np.inf], [-2.0, 4.0]], dtype="<f8")
    raw_fig = {
        "data": [
            {
                "type": "scatter",
                "x": ["2024-01-01", "2024-01-02", "2024-01-03"],
                "y": {"bdata": base64.b64encode(arr_1d.tobytes()).decode("ascii"), "dtype": "f8"},
                "line": {"color": "#ff0000", "width": 2},
                "marker": {"color": "#00ff00"},
                "fillcolor": "rgba(0,0,0,0.1)",
            },
            {
                "type": "heatmap",
                "z": {"bdata": base64.b64encode(arr_2d.tobytes()).decode("ascii"), "dtype": "f8", "shape": "2,2"},
                "colorscale": "RdBu",
                "showscale": True,
            },
            {
                "type": "scatter",
                "y": [10.0, float("nan")],
            },
        ],
        "layout": {
            "title": "Should be dropped",
            "template": "plotly_dark",
            "paper_bgcolor": "#000",
            "plot_bgcolor": "#111",
            "font": {"color": "#fff"},
            "yaxis": {"tickformat": ".0%"},
        },
    }

    labeled = native_bdata(label_native(raw_fig, "strategy.test", [("main", "equity"), ("benchmark", "bench")]))
    assert labeled["layout"]["meta"] == {"key": "strategy.test"}
    assert labeled["layout"]["showlegend"] is False
    assert "title" not in labeled["layout"] and "template" not in labeled["layout"]
    assert "paper_bgcolor" not in labeled["layout"] and "font" not in labeled["layout"]
    assert labeled["layout"]["yaxis"] == {"tickformat": ".0%"}

    t0, t1, t2 = labeled["data"]
    assert t0["meta"] == {"role": "main", "key": "equity"}
    assert t0["line"] == {"width": 2} and "marker" not in t0 and "fillcolor" not in t0
    assert t0["y"] == [1.25, None, 3.5]

    assert t1["meta"] == {"role": "benchmark", "key": "bench"}
    assert "colorscale" not in t1 and "showscale" not in t1
    assert t1["z"] == [[1.0, None], [-2.0, 4.0]]

    # Extra trace inherits the last role
    assert t2["meta"] == {"role": "benchmark", "key": "bench"}
    assert t2["y"] == [10.0, None]

    found = list(figures_in({"section": {"figures": {"a": labeled}, "nested": [labeled]}}))
    assert len(found) == 2


def test_common_time_money_order_and_write_helpers(tmp_path):
    from modules.quant.native.strategy_report_common import (
        AT_END,
        LIQUIDATION_STOP,
        TRADE_COLUMNS,
        clock_ns,
        day_of_ns,
        money,
        order_counts,
        order_status,
        scored_stats,
        write,
    )

    # Midnight bar close belongs to the previous UTC day
    midnight = int(pd.Timestamp("2025-11-07T00:00:00Z").value)
    assert day_of_ns([midnight])[0] == pd.Timestamp("2025-11-06T00:00:00Z")

    assert money(["10.5 USD", SimpleNamespace(as_double=lambda: 2.5), None]) == pytest.approx(13.0)
    assert money("[1.25 EUR, -0.25 EUR]") == pytest.approx(1.0)
    assert clock_ns("1700000000000000000") == 1_700_000_000_000_000_000
    assert clock_ns(pd.NaT) is None

    assert order_status("ACCEPTED", False) == AT_END
    assert order_status("REJECTED", True) == AT_END
    assert order_status("REJECTED", False) == "Rejected"
    counts = order_counts([
        {"status": "Filled", "tags": []},
        {"status": "Rejected", "tags": ["entry:sig"]},
        {"status": "Rejected", "tags": ["LIQUIDATION_STOP"]},
        {"status": AT_END, "tags": []},
    ])
    assert counts == {"Filled": 1, "Rejected": 1, AT_END: 1, LIQUIDATION_STOP: 1}

    work = {"stats": {"sharpe": 1.0}, "heldOut": {"heldOut": {"sharpe": 2.0, "beta": 0.5, "from": 1, "to": 2}}}
    assert scored_stats(work) == {"sharpe": 2.0}

    folder = write(tmp_path, {"stats": {"trades": 0}}, {"sections": {}}, [], extra={"orders": []})
    assert list(pd.read_parquet(folder / "trades.parquet").columns) == list(TRADE_COLUMNS)
    assert (folder / "work.json").is_file() and (folder / "results.json").is_file()


# --------------------------------------------------------------------------- strategy_report_trades: open valuation & carry attribution
def test_open_position_valuation_snapshot_currency_and_fallbacks():
    from modules.quant.native.strategy_report_trades import (
        collect_native_open_marks,
        open_position_valuation,
    )

    last_ns = int(pd.Timestamp("2026-11-30T22:00:00Z").value)
    snap_ns = int(pd.Timestamp("2026-11-30T23:59:59Z").value)
    snap_df = pd.DataFrame([
        {
            "positionId": "P-OK",
            "state": "completed",
            "markPriceNumeric": 2500.0,
            "unrealizedPnLNumeric": 150.0,
            "currency": "USD",
            "snapshotAtNs": str(snap_ns),
        },
        {
            "positionId": "P-CCY-MISMATCH",
            "state": "completed",
            "markPriceNumeric": 152.0,
            "unrealizedPnLNumeric": 999.0,  # in USD instead of JPY -> must fall back to mark-entry formula
            "currency": "USD",
            "snapshotAtNs": str(snap_ns),
        },
        {
            "positionId": "P-INCOMPLETE",
            "state": "pending",
            "markPriceNumeric": 100.0,
            "unrealizedPnLNumeric": 1.0,
        },
    ])
    marks = collect_native_open_marks({"Native position unrealized PnL": snap_df}, cut_ns=None)
    assert set(marks.keys()) == {"P-OK", "P-CCY-MISMATCH"}
    # Stopped run skips native open marks
    assert collect_native_open_marks({"Native position unrealized PnL": snap_df}, cut_ns=last_ns) == {}

    prices = SimpleNamespace(close=lambda _n, _t: 2490.0)
    # 1. Exact snapshot match uses snapshot unrealizedPnLNumeric & extends end timestamp
    mark, delta, end_ns = open_position_valuation(
        {"quantity": 2.0}, "XAUUSD.MT5", "P-OK", 2425.0, 2.0, True, "USD", last_ns, marks, prices
    )
    assert mark == pytest.approx(2500.0)
    assert delta == pytest.approx(150.0)
    assert end_ns == snap_ns

    # 2. Snapshot currency mismatch uses markPriceNumeric with (mark - entry) * qty * dir
    mark2, delta2, end_ns2 = open_position_valuation(
        {"quantity": 1000.0}, "USDJPY.MT5", "P-CCY-MISMATCH", 150.0, 1000.0, True, "JPY", last_ns, marks, prices
    )
    assert mark2 == pytest.approx(152.0)
    assert delta2 == pytest.approx(2000.0)
    assert end_ns2 == snap_ns

    # 3. Missing snapshot falls back to prices.close
    mark3, delta3, end_ns3 = open_position_valuation(
        {"quantity": 2.0}, "XAUUSD.MT5", "P-MISSING", 2500.0, 2.0, False, "USD", last_ns, marks, prices
    )
    assert mark3 == pytest.approx(2490.0)
    assert delta3 == pytest.approx(20.0)
    assert end_ns3 == last_ns


def test_attribute_position_carry_netting_uuid_and_account_to_quote_conversion():
    from modules.quant.native.strategy_report_trades import attribute_position_carry

    t_open1 = 1_714_521_600_000_000_000
    t_rev = t_open1 + 86_400_000_000_000
    t_end = t_rev + 3_600_000_000_000
    # Ledger entry charged in USD account currency ($10.0 -> 1500 JPY at rate 1/150) for Trade 1 (opened at t_open1)
    funding_entries = [
        # (t, native_amount, report_currency_cost, position_id, currency, ts_opened)
        (t_rev, 10.0, 10.0, "USDJPY.MT5-TALYX-001", "USD", t_open1),
    ]
    jpy_to_usd_rate = 1.0 / 150.0

    # Closed Trade 1 carries snapshot UUID suffix & matching ts_opened -> gets swap converted to JPY (1500.0)
    native1, carry1, quote1 = attribute_position_carry(
        funding_entries, "USDJPY.MT5-TALYX-001-snap-uuid", t_open1, t_rev, "JPY", jpy_to_usd_rate
    )
    assert native1 == pytest.approx(10.0)
    assert carry1 == pytest.approx(10.0)
    assert quote1 == pytest.approx(1500.0)

    # Reversed Trade 2 reuses base position_id at t_rev with ts_opened=t_rev -> MUST NOT receive Trade 1's swap!
    native2, carry2, quote2 = attribute_position_carry(
        funding_entries, "USDJPY.MT5-TALYX-001", t_rev, t_end, "JPY", jpy_to_usd_rate
    )
    assert (native2, carry2, quote2) == (0.0, 0.0, 0.0)


def test_report_trade_rows_annotates_native_positions_with_quote_currency_carry():
    from modules.quant.native.strategy_report import Report

    t0 = int(pd.Timestamp("2025-05-01T00:00:00Z").value)
    t1 = int(pd.Timestamp("2025-05-02T00:00:00Z").value)
    pos_df = pd.DataFrame([{
        "position_id": "P-1",
        "instrument_id": "USDJPY.MT5",
        "ts_opened": t0,
        "ts_closed": t1,
        "avg_px_open": 150.0,
        "avg_px_close": 151.5,
        "peak_qty": 10000.0,
        "quantity": 0.0,
        "entry": "BUY",
        "realized_pnl": "15000.0 JPY",
        "opening_order_id": "O-1",
        "closing_order_id": "O-2",
        "events": [],
    }])
    native_positions = pos_df.copy()
    rep = object.__new__(Report)
    rep.engine = SimpleNamespace(
        generate_positions_report=lambda: pos_df,
        generate_fills_report=lambda: pd.DataFrame(),
        cache=SimpleNamespace(orders=lambda: []),
    )
    rep.frame = pd.DataFrame({"ts_event": [t0, t1]})
    rep.prices = SimpleNamespace(by={}, close=lambda *_a: 151.5)
    rep.ledger = SimpleNamespace(
        entries=[{"kind": "swap", "instrument": "USDJPY.MT5", "t": t1, "amount": 10.0, "currency": "USD", "position_id": "P-1", "ts_opened": t0}],
        order_costs=lambda _f: [],
        moments={},
    )
    rep.instruments = {"USDJPY.MT5": {"id": "USDJPY.MT5", "currency": "JPY"}}
    rep.display = {"USDJPY.MT5": "USDJPY"}
    rep.currency = "USD"
    rep.rates = {"JPY": pd.Series([1.0 / 150.0], index=[pd.Timestamp("2025-04-30T00:00:00Z")])}
    rep.cut_ns = None
    rep.reports = {"Positions": native_positions}

    rows = rep.trade_rows()
    assert len(rows) == 1
    # 15000 JPY * (1/150) - 10 USD = 90 USD
    assert rows[0]["pnl"] == pytest.approx(90.0)
    assert rows[0]["funding"] == pytest.approx(10.0)
    # Native Positions table gets quote-currency (JPY) funding=1500 and realized_pnl_after_funding=13500
    assert native_positions["funding"].iloc[0] == pytest.approx(1500.0)
    assert native_positions["realized_pnl_after_funding"].iloc[0] == pytest.approx(13500.0)


def test_populate_cfd_fx_rates_triangulation_and_early_anchor(tmp_path):
    from modules.quant.native.strategy_report_stats import populate_cfd_fx_rates

    d0 = pd.Timestamp("2024-06-01T00:00:00Z")
    d2 = pd.Timestamp("2024-06-03T00:00:00Z")
    fx_path = tmp_path / "cfd-fx-rates.parquet"
    pq.write_table(pa.table({
        "symbol": pa.array(["EURUSD", "USDJPY", "USDCHF"], type=pa.string()),
        "ts_ns": pa.array([int(d2.value)] * 3, type=pa.int64()),
        "rate": pa.array([1.10, 150.0, 0.90], type=pa.float64()),
    }), fx_path)

    config = {
        "instruments": [{
            "id": "DE40.MT5",
            "currency": "EUR",
            "cfd": {"currencyProfit": "EUR", "tickValueCurrency": "CHF"},
        }],
        "venues": [{"balances": ["10000 JPY"]}],
    }
    rates = {}
    days = pd.DatetimeIndex([d0, pd.Timestamp("2024-06-02T00:00:00Z"), d2])
    populate_cfd_fx_rates(rates, {"path": str(fx_path)}, config, "JPY", days)

    # EUR -> USD -> JPY = 1.10 * 150.0 = 165.0 anchored at d0
    assert rates["EUR"].index[0] == d0
    assert float(rates["EUR"].loc[d0]) == pytest.approx(165.0)
    # CHF -> USD -> JPY = (1 / 0.90) * 150.0 anchored at d0
    assert float(rates["CHF"].loc[d0]) == pytest.approx(150.0 / 0.90)


# --------------------------------------------------------------------------- object_data decomposed helpers
def test_object_data_cfd_3tier_preparation_and_fx_triangulation(tmp_path, monkeypatch):
    from modules.quant.backend import object_data_cfd as cfd_mod
    from vocabulary.instruments import MarketInstrument

    since_ms = int(dt.datetime(2024, 5, 1, tzinfo=dt.UTC).timestamp() * 1000)
    until_ms = int(dt.datetime(2024, 5, 5, tzinfo=dt.UTC).timestamp() * 1000)

    inst = MarketInstrument(
        venueId="mt5:demo", symbol="DE40", displaySymbol="DE40",
        base="DE40", quote="EUR", assetClass="index", marketType="cfd",
    ).to_dict()
    source = {
        "instrument": inst,
        "nativeInstrument": "DE40.MT5_DEMO",
        "cfd": {"currencyProfit": "EUR", "currencyMargin": "EUR", "tickValueCurrency": "CHF"},
    }

    catalog = {
        "EURUSD": {"instrumentId": "mt5:demo:EURUSD", "venueId": "mt5:demo", "symbol": "EURUSD", "displaySymbol": "EURUSD", "base": "EUR", "quote": "USD"},
        "USDJPY": {"instrumentId": "mt5:demo:USDJPY", "venueId": "mt5:demo", "symbol": "USDJPY", "displaySymbol": "USDJPY", "base": "USD", "quote": "JPY"},
        "USDCHF": {"instrumentId": "mt5:demo:USDCHF", "venueId": "mt5:demo", "symbol": "USDCHF", "displaySymbol": "USDCHF", "base": "USD", "quote": "CHF"},
    }

    class SearchCtx:
        async def call(self, action, payload):
            if action == "market.instruments.search":
                q = payload["query"].split(":")[-1].upper()
                hits = [item for sym, item in catalog.items() if sym == q]
                return {"results": [{"instrument": item} for item in hits]}
            if action == "market.export":
                raise ContractError("no_data", "empty quotes")
            raise AssertionError(f"Unexpected action {action}")

        def let_go(self, *_a, **_kw):
            return None

    # 1. Triangular USD FX resolution + tickValueCurrency
    fx_pairs = asyncio.run(cfd_mod.resolve_cfd_fx_pairs(SearchCtx(), [source], "JPY"))
    assert {info["symbol"] for info in fx_pairs.values()} == {"EURUSD", "USDJPY", "USDCHF"}

    # 2. Missing quotes raises strict ContractError("no_data") with symbol & date range (zero silent fallback)
    with pytest.raises(ContractError) as exc_q:
        asyncio.run(cfd_mod.freeze_quote_files(SearchCtx(), [source], since_ms, until_ms, tmp_path / "q"))
    assert exc_q.value.code == "no_data"
    assert "DE40" in exc_q.value.message and "2024-05-01" in exc_q.value.message

    # 3. Missing cross pair raises ContractError("not_found")
    class EmptySearchCtx:
        async def call(self, action, _payload):
            assert action == "market.instruments.search"
            return {"results": []}

    with pytest.raises(ContractError) as exc_nf:
        asyncio.run(cfd_mod.resolve_cfd_fx_pairs(EmptySearchCtx(), [source], "JPY"))
    assert exc_nf.value.code == "not_found"

    # 4. prepare_cfd_artifacts dispatches strictly by mode ("bars" skips quotes & m1; "m1" calls freeze_m1_bars)
    calls = []

    async def fake_resolve(_ctx, _srcs, _ccy):
        calls.append("fx_resolve")
        return {}

    async def fake_fx_rates(*_a, **_kw):
        calls.append("fx_rates")
        return None

    async def fake_quotes(*_a, **_kw):
        calls.append("quotes")
        return {"DE40.MT5_DEMO": ["q.parquet"]}

    async def fake_m1(*_a, selections_out=None, revisions_out=None, **_kw):
        calls.append("m1")
        if selections_out is not None:
            selections_out.append({"series": {"seriesId": "m1-s"}})
        if revisions_out is not None:
            revisions_out["m1-s"] = "v-m1"
        return str(tmp_path / "m1-bars.parquet")

    async def fake_revs(_ctx, sels, _until):
        return {s["series"]["seriesId"]: {"revision": "v-q"} for s in sels}

    monkeypatch.setattr(cfd_mod, "resolve_cfd_fx_pairs", fake_resolve)
    monkeypatch.setattr(cfd_mod, "freeze_cfd_fx_rates", fake_fx_rates)
    monkeypatch.setattr(cfd_mod, "freeze_quote_files", fake_quotes)
    monkeypatch.setattr(cfd_mod, "freeze_m1_bars", fake_m1)
    monkeypatch.setattr(cfd_mod.M, "revisions", fake_revs)

    # Mode "bars": never touches quotes or m1
    f_sel, f_rev = {}, {}
    q_f, m1_p, _fx, ccy = asyncio.run(
        cfd_mod.prepare_cfd_artifacts(None, [source], {"run": {"currency": "JPY"}}, {}, "1h", "bars", since_ms, until_ms, tmp_path, "r1", f_sel, f_rev)
    )
    assert calls == ["fx_resolve", "fx_rates"] and q_f is None and m1_p is None and ccy == "JPY"

    # Mode "m1" on 1h timeframe: invokes freeze_m1_bars and records m1 revision
    calls.clear()
    f_sel, f_rev = {}, {}
    q_f, m1_p, _fx, _ccy = asyncio.run(
        cfd_mod.prepare_cfd_artifacts(None, [source], {}, {"currency": "USD"}, "1h", "m1", since_ms, until_ms, tmp_path, "r2", f_sel, f_rev)
    )
    assert calls == ["fx_resolve", "fx_rates", "m1"] and q_f is None and m1_p.endswith("m1-bars.parquet")
    assert f_rev["m1-s"] == "v-m1"

    # Mode "ticks": invokes freeze_quote_files and records quotes revision
    calls.clear()
    f_sel, f_rev = {}, {}
    q_f, m1_p, _fx, _ccy = asyncio.run(
        cfd_mod.prepare_cfd_artifacts(None, [source], {}, {"currency": "USD"}, "1h", "ticks", since_ms, until_ms, tmp_path, "r3", f_sel, f_rev)
    )
    assert calls == ["fx_resolve", "fx_rates", "quotes"] and q_f == {"DE40.MT5_DEMO": ["q.parquet"]} and m1_p is None
    assert len(f_rev) == 1 and next(iter(f_rev.values())) == "v-q"


def test_object_data_freeze_cache_roundtrip_and_missing_file_invalidation(tmp_path):
    from modules.quant.backend.object_data_freeze import restore_cached_freeze, store_cached_freeze

    run_dir = tmp_path / "run1"
    run_dir.mkdir()
    (run_dir / "bars.parquet").write_bytes(b"bars-data")
    (run_dir / "prices.parquet").write_bytes(b"prices-data")
    (run_dir / "m1-bars.parquet").write_bytes(b"m1-data")
    (run_dir / "cfd-fx-rates.parquet").write_bytes(b"fx-data")
    q_src = run_dir / "quotes" / "EURUSD.MT5" / "2024-05.parquet"
    q_src.parent.mkdir(parents=True)
    q_src.write_bytes(b"quote-ticks")

    prepared = {
        "stockSessions": None,
        "quoteFiles": {"EURUSD.MT5": [str(q_src)]},
        "m1BarsPath": str(run_dir / "m1-bars.parquet"),
        "fxRates": {"path": str(run_dir / "cfd-fx-rates.parquet"), "first": {"EURUSD": 1.1}},
    }
    kept = tmp_path / "kept"
    store_cached_freeze(prepared, run_dir, kept, "prepared-v7.pickle")
    assert (kept / "prepared-v7.pickle").is_file()
    assert (kept / "quotes" / "EURUSD.MT5" / "2024-05.parquet").is_file()

    run2 = tmp_path / "run2"
    restored = restore_cached_freeze(prepared, kept, run2)
    assert restored is not None and restored["reused"] is True
    assert Path(restored["barsPath"]) == run2 / "bars.parquet"
    assert Path(restored["m1BarsPath"]) == run2 / "m1-bars.parquet"
    assert Path(restored["fxRates"]["path"]) == run2 / "cfd-fx-rates.parquet"
    assert Path(restored["quoteFiles"]["EURUSD.MT5"][0]).read_bytes() == b"quote-ticks"

    # Missing quote file in cache forces clean fallback (returns None -> re-prepare)
    (kept / "quotes" / "EURUSD.MT5" / "2024-05.parquet").unlink()
    assert restore_cached_freeze(prepared, kept, tmp_path / "run3") is None


def test_object_data_bars_and_terms_helpers():
    from modules.quant.backend.object_data_bars import bar_type, composite_bar_type, routes
    from modules.quant.backend.object_data_terms import sized, venue_for

    assert routes([{"available": {"periods": ["1m", "1d"]}}]) == ["1m", "5m", "15m", "30m", "1h", "4h", "1d"]
    assert routes([{"available": {"periods": ["15m"]}}]) == ["15m", "30m", "1h", "4h"]
    assert bar_type("EURUSD.MT5", "1h") == "EURUSD.MT5-1-HOUR-LAST-EXTERNAL"
    assert composite_bar_type("BTCUSDT-PERP.OKX-1-HOUR-LAST-EXTERNAL", "5m") == "BTCUSDT-PERP.OKX-1-HOUR-LAST-INTERNAL@5-MINUTE-EXTERNAL"
    assert sized(6, None, 2) == (6, "0.000001")
    assert sized(6, "0.05", 1) == (2, "0.05")

    terms_by_venue = {"MT5": [({"type": "cfd", "id": "EURUSD.MT5", "currency": "USD", "cfd": {"calcMode": 0, "marginRate": 1.0}}, {}, "EURUSD")]}
    venue = venue_for(terms_by_venue, {"currency": "USD", "leverage": 100, "positionMode": "net"}, execution_mode="m1")[0]
    assert venue["omsType"] == "NETTING" and venue["barExecution"] is False and venue["leverage"] == 100.0
