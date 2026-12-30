"""Targeted real-logic unit tests for Quant v0.4.1 Notebook & ResearchData parity (Wave 2).

Covers:
1. `q.data(..., derived_series=..., extras=["premium", "margin"])` forwarding to `quant.freeze_research_bars`.
2. `ResearchData.amount` causal FX conversion on multi-currency pools (matching `SignalPanel`) vs local currency on single-currency pools.
3. `ResearchData` aligned causal DataFrame accessors (`.buy_volume`, `.sell_volume`, `.delta`, `.spread`,
   `.derived(provider, key)`, `.funding_rate`, `.mark_close`, `.index_close`, `.premium`, `.open_interest`,
   `.open_interest_value`, `.is_st`, `.margin_*`).
4. `q.evaluate_signal(...)` exact parity with workbench `evaluate_signal` (default `borrow_pct`, all frozen extras,
   funding settlement, asymmetric stamp duty, price limits, CN ST filter, `portfolio_mode`).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from modules.quant.native import metrics as M
from modules.quant.native.signal_engine.evaluator import evaluate_signal as wb_evaluate_signal
from modules.quant.native.signal_engine.panel import SignalPanel, attach_panel_extras
from modules.quant.quant_api import notebook as nb
from modules.quant.quant_api.research import ResearchData


def _make_bars_and_info(
    instruments: list[dict[str, Any]],
    dates: pd.DatetimeIndex,
    close_mat: np.ndarray,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    t_len, n_cols = close_mat.shape
    labels = dates.as_unit("ms").asi8
    open_times = labels + 1 * 3_600_000
    close_times = labels + 15 * 3_600_000
    rows: list[dict[str, Any]] = []
    for i in range(t_len):
        day_s = dates[i].strftime("%Y-%m-%d")
        for j, inst in enumerate(instruments):
            px = float(close_mat[i, j])
            vol = 1000.0
            rows.append({
                "time": int(open_times[i]),
                "openAt": int(open_times[i]),
                "closeAt": int(close_times[i]),
                "knownAt": int(close_times[i]),
                "sessionDate": day_s,
                "label": int(labels[i]),
                "instrumentId": inst["instrumentId"],
                "column": inst["column"],
                "open": px,
                "high": px * 1.01,
                "low": px * 0.99,
                "close": px,
                "volume": vol,
                "turnover": px * vol,
                "buyVolume": vol * 0.55,
                "sellVolume": vol * 0.45,
                "delta": vol * 0.10,
                "spread": 0.01,
                "mp": 1.0,
                "mv": 1.0,
                "isMember": True,
            })
    cal_ids = sorted({inst["calendarId"] for inst in instruments})
    sessions = {dates[i].strftime("%Y-%m-%d"): [int(open_times[i]), int(close_times[i])] for i in range(t_len)}
    info = {
        "timeframe": "1d",
        "annualization": 365 if "24_7" in cal_ids else 252,
        "dailyAnnualization": 365 if "24_7" in cal_ids else 252,
        "instruments": instruments,
        "calendars": {cid: {"timezone": "UTC", "dayStart": "00:00", "sessions": sessions} for cid in cal_ids},
    }
    return pd.DataFrame(rows), info


def test_q_data_forwards_derived_series_and_premium_margin_extras(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dates = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
    inst = {
        "instrumentId": "perp_btc",
        "symbol": "binance:BTC/USDT:USDT",
        "displaySymbol": "BTC/USDT:USDT",
        "column": "binance:BTC/USDT:USDT",
        "venueId": "BINANCE",
        "assetClass": "crypto",
        "marketType": "swap",
        "calendarId": "24_7",
        "currency": "USDT",
    }
    bars_df, info = _make_bars_and_info([inst], dates, np.array([[40000.0], [41000.0], [42000.0]]))
    bars_path = tmp_path / "bars.parquet"
    info_path = tmp_path / "info.json"
    derived_path = tmp_path / "derived_value.json"
    bars_df.to_parquet(bars_path, index=False)
    info_path.write_text(json.dumps(info), encoding="utf-8")
    close_ms = (dates.as_unit("ms").asi8) + 15 * 3_600_000
    derived_path.write_text(json.dumps({
        "kind": "derived_value",
        "byInstrument": {
            "glassnode.mvrv": {
                "provider": "glassnode",
                "key": "mvrv",
                "scope": "global",
                "byInstrument": {"__global__": [{"time": int(close_ms[0]), "knownAt": int(close_ms[0]), "value": 2.1}]},
            }
        },
    }), encoding="utf-8")

    captured_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(action: str, payload: dict[str, Any], timeout=None) -> dict[str, Any]:
        captured_calls.append((action, dict(payload)))
        return {
            "freezeId": "frz_nb1",
            "bars": {"path": str(bars_path)},
            "info": {"path": str(info_path)},
            "extras": {"derived_value": {"path": str(derived_path)}},
        }

    monkeypatch.setattr(nb, "_channel", lambda: fake_call)
    ds_spec = [{"provider": "glassnode", "key": "mvrv", "scope": "global"}]
    rd = nb.data(
        symbols=["binance:BTC/USDT:USDT"],
        start="2024-01-01",
        end="2024-01-03",
        extras=["premium", "margin"],
        derived_series=ds_spec,
    )
    assert len(captured_calls) == 1
    action, payload = captured_calls[0]
    assert action == "quant.freeze_research_bars"
    assert payload["derivedSeries"] == ds_spec
    assert {"premium", "margin", "derived_value"} <= set(payload["extras"])
    assert rd.derived("glassnode", "mvrv").iloc[0, 0] == pytest.approx(2.1)


def test_research_data_amount_fx_conversion_and_causal_extra_accessors() -> None:
    dates = pd.date_range("2024-01-01", periods=4, freq="D", tz="UTC")
    close_ms = (dates.as_unit("ms").asi8) + 15 * 3_600_000
    cn = {
        "instrumentId": "cn_1", "symbol": "XSHG:600519.SH", "displaySymbol": "600519.SH",
        "column": "600519.SH", "venueId": "XSHG", "assetClass": "equity", "marketType": "spot",
        "calendarId": "XSHG", "currency": "CNY",
    }
    us = {
        "instrumentId": "us_1", "symbol": "XNAS:AAPL", "displaySymbol": "AAPL",
        "column": "AAPL", "venueId": "XNAS", "assetClass": "equity", "marketType": "spot",
        "calendarId": "XNYS", "currency": "USD",
    }
    # 1) Multi-currency pool: CNY + USD with FX USD/CNY = 7.0 (invert=True -> 1 CNY = 1/7 USD)
    close_mat = np.array([[70.0, 100.0], [70.0, 100.0], [70.0, 100.0], [70.0, 100.0]])
    bars_mc, info_mc = _make_bars_and_info([cn, us], dates, close_mat)
    fx_extra = {
        "kind": "fx",
        "byInstrument": {
            "FX:CNY_USD": {
                "invert": True,
                "rows": [{"knownAt": int(close_ms[0]), "close": 7.0}],
            }
        },
    }
    extras_mc = {
        "fx": fx_extra,
        "st": {"kind": "st", "byInstrument": {"cn_1": [{"date": "2024-01-02", "isST": True, "knownAt": int(close_ms[1])}]}},
        "margin": {
            "kind": "margin",
            "byInstrument": {
                "cn_1": [{
                    "date": "2024-01-01",
                    "knownAt": int(close_ms[1]),
                    "financingBalance": 500_000.0,
                    "financingBuy": 100_000.0,
                    "financingNetBuy": 25_000.0,
                    "lendingBalance": 40_000.0,
                    "totalBalance": 540_000.0,
                }]
            },
        },
        "funding": {"kind": "funding", "byInstrument": {}},
        "premium": {"kind": "premium", "byInstrument": {}},
    }
    rd_mc = ResearchData(bars_mc, info_mc, extras=extras_mc)
    rd_mc.readable = True

    # Local turnover for CN = 70 * 1000 = 70,000 CNY -> converted to USD = 10,000 USD!
    # Local turnover for US = 100 * 1000 = 100,000 USD -> stays 100,000 USD!
    assert rd_mc.amount.loc[dates[0], "600519.SH"] == pytest.approx(10_000.0)
    assert rd_mc.amount.loc[dates[0], "AAPL"] == pytest.approx(100_000.0)
    assert rd_mc.buy_volume.loc[dates[0], "AAPL"] == pytest.approx(550.0)
    assert rd_mc.delta.loc[dates[0], "AAPL"] == pytest.approx(100.0)
    assert rd_mc.spread.loc[dates[0], "AAPL"] == pytest.approx(0.01)
    assert rd_mc.is_st.loc[dates[0], "600519.SH"] == 0.0
    assert rd_mc.is_st.loc[dates[1], "600519.SH"] == 1.0
    assert np.isnan(rd_mc.is_st.loc[dates[1], "AAPL"])
    assert np.isnan(rd_mc.margin_balance.loc[dates[0], "600519.SH"])  # strictly causal T+1
    assert rd_mc.margin_balance.loc[dates[1], "600519.SH"] == pytest.approx(500_000.0)
    assert rd_mc.margin_net_buy.loc[dates[1], "600519.SH"] == pytest.approx(25_000.0)
    assert rd_mc.short_balance.loc[dates[1], "600519.SH"] == pytest.approx(40_000.0)
    assert rd_mc.margin_total.loc[dates[1], "600519.SH"] == pytest.approx(540_000.0)

    # 2) Single-currency CN pool: amount MUST remain in local CNY (NOT divided by 7)!
    bars_sc, info_sc = _make_bars_and_info([cn], dates, close_mat[:, :1])
    rd_sc = ResearchData(bars_sc, info_sc, extras={"fx": fx_extra})
    assert rd_sc.amount.iloc[0, 0] == pytest.approx(70_000.0)


def test_notebook_evaluate_signal_exact_parity_with_workbench() -> None:
    dates = pd.bdate_range("2023-08-21", periods=15, tz="UTC")
    close_ms = (dates.as_unit("ms").asi8) + 15 * 3_600_000
    cn_insts = [
        {
            "instrumentId": f"cn_{k}",
            "symbol": f"XSHG:60020{k}.SH",
            "displaySymbol": f"60020{k}.SH",
            "column": f"60020{k}.SH",
            "venueId": "XSHG",
            "assetClass": "equity",
            "marketType": "spot",
            "calendarId": "XSHG",
            "currency": "CNY",
            "adjustmentEligible": True,
        }
        for k in range(6)
    ]
    rng = np.random.default_rng(19)
    drifts = np.linspace(-0.002, 0.004, 6)[None, :]
    close_mat = 20.0 * np.exp(np.cumsum(drifts + rng.normal(0.0, 0.006, (15, 6)), axis=0))
    bars_df, info = _make_bars_and_info(cn_insts, dates, close_mat)

    taxes = [
        {"effectiveFrom": None, "effectiveUntil": "2023-08-27", "buyRate": 0.0, "sellRate": 0.0010, "taxCurrency": "CNY"},
        {"effectiveFrom": "2023-08-28", "effectiveUntil": None, "buyRate": 0.0, "sellRate": 0.0005, "taxCurrency": "CNY"},
    ]
    extras = {
        "limits": {
            "kind": "limits",
            "byInstrument": {
                inst["instrumentId"]: {"instrumentId": inst["instrumentId"], "stock": {"taxes": taxes, "sessions": []}}
                for inst in cn_insts
            },
        },
        "st": {
            "kind": "st",
            "byInstrument": {
                "cn_0": [{"date": dates[2].strftime("%Y-%m-%d"), "isST": True, "knownAt": int(close_ms[2])}],
            },
        },
    }
    rd = ResearchData(bars_df, info, extras=extras, adjustment="split_dividend")
    rd.readable = True

    # Build a signal DataFrame using ResearchData.close (with readable columns!)
    sig_df = rd.close.pct_change(2)

    # Notebook evaluate_signal (using workbench-aligned defaults!)
    nb_res = nb.evaluate_signal(sig_df, rd, holding=2, delay=1, groups=3)

    # Workbench canonical SignalPanel + evaluate_signal
    panel = SignalPanel.from_bars(bars_df, info, adjustment="split_dividend")
    attach_panel_extras(panel, extras)
    elig, _ = panel.filter_mask(filter_halted=True, exclude_st=True, new_listing_days=0, illiquid_percentile=0.0, min_keep=3)
    panel.eligible = elig
    sig_arr = np.where(elig, sig_df.reindex(index=panel.dates, columns=panel.columns).to_numpy(dtype=np.float64), np.nan)
    fwd, _, _ = panel.forward_returns(holding=2, delay=1, return_clock="close_to_close")
    wb_res = wb_evaluate_signal(
        panel,
        sig_arr,
        fwd,
        holding=2,
        delay=1,
        return_clock="close_to_close",
        n_groups=3,
        cost_bps=M.DEFAULT_TRADE_BPS,
        borrow_pct=M.DEFAULT_BORROW_PCT,
        portfolio_mode="auto",
        include_funding=True,
        include_stamp_duty=True,
        enforce_price_limits=True,
    )

    assert nb_res["metrics"]["effectivePortfolioMode"] == "long_only"
    assert wb_res["metrics"]["effectivePortfolioMode"] == "long_only"
    for key in ("rankIc", "icir", "topGroupNet", "excessReturn", "informationRatio", "longShortNet", "stampDutyCost", "tradingCost", "borrowCost"):
        assert nb_res["metrics"][key] == pytest.approx(wb_res["metrics"][key], abs=1e-12)
    assert nb_res["metrics"]["stampDutyCost"] > 0.0


def test_capabilities_perp_classification_derived_alias_and_code_extra_boundaries() -> None:
    from modules.quant.native import capabilities as CAP

    # 1. assetClass='crypto_perp' and string-only perpetual symbols classify as CRYPTO_PERP; US:PERP / US:SWAP stay US equities
    assert CAP.classify_instrument({"symbol": "BTC", "assetClass": "crypto_perp"}).market == "CRYPTO_PERP"
    assert CAP.classify_instrument({"symbol": "binance:BTC/USDT:USDT"}).market == "CRYPTO_PERP"
    assert CAP.classify_instrument({"symbol": "BTC/USDT:USDT"}).market == "CRYPTO_PERP"
    assert CAP.classify_instrument({"symbol": "okx:ETH-USDT-SWAP"}).market == "CRYPTO_PERP"
    assert CAP.classify_instrument({"symbol": "binance:BTC/USDT", "marketType": "spot"}).market == "CRYPTO_SPOT"
    assert CAP.classify_instrument({"symbol": "US:PERP"}).market == "US"
    assert CAP.classify_instrument({"symbol": "US:SWAP"}).market == "US"

    # 2. detect_formula_fields supports both 2-part $derived.provider.key and single-segment custom alias $derived.my_alpha
    assert "derived.glassnode.mvrv" in CAP.detect_formula_fields("CSRank($derived.glassnode.mvrv)")
    assert "derived.my_alpha" in CAP.detect_formula_fields("CSRank($derived.my_alpha)")
    assert "derived_value" in CAP.required_signal_extras({"mode": "formula", "formula": "CSRank($derived.my_alpha)"})

    # 3. Code-mode extra detection catches data.extra(...) calls without substring collisions
    code_extras = CAP.required_signal_extras(
        {"mode": "code"},
        code_text=(
            "def compute(data):\n"
            "    a = data.extra('funding')\n"
            "    b = data.extra('mark')\n"
            "    c = data.extra('index')\n"
            "    d = data.extra('premium')\n"
            "    e = data.extra('st')\n"
            "    f = data.extra('margin')\n"
            "    g = data.extra('derived_value')\n"
            "    return data.close\n"
        ),
    )
    assert {"funding", "mark", "index", "premium", "st", "margin", "derived_value"} <= set(code_extras)

    no_collision = CAP.required_signal_extras(
        {"mode": "code"},
        code_text=(
            "def compute(data):\n"
            "    ok = data.is_stable\n"
            "    n = data.size_mb\n"
            "    x = data.extra('open_interest_custom')\n"
            "    return data.close\n"
        ),
    )
    assert "st" not in no_collision
    assert "shares" not in no_collision
    assert "fx" not in no_collision
    assert "open_interest" not in no_collision


def test_signal_validate_formula_checks_string_symbols_lists_and_indices() -> None:
    import asyncio
    from types import SimpleNamespace

    from modules.quant.backend.adapters.signal import SignalAdapter

    adapter = SignalAdapter()

    # String symbols (previously skipped because only dict{'instrument': ...} was checked)
    us_obj = {"settings": {"data": {"symbols": ["US:AAPL", "US:MSFT"]}}}
    us_res = asyncio.run(
        adapter.validate_object("formula", {"formula": "CSRank($funding_rate + $is_st)"}, us_obj, SimpleNamespace())
    )
    assert us_res["valid"] is True
    codes = {w["code"] for w in us_res.get("warnings") or []}
    assert {"unsupported_perpetual_field", "unsupported_cn_field"} <= codes

    # String perpetual symbol: $funding_rate produces NO unsupported_perpetual_field warning
    perp_obj = {"settings": {"data": {"symbols": ["binance:BTC/USDT:USDT", "binance:ETH/USDT:USDT"]}}}
    perp_res = asyncio.run(
        adapter.validate_object("formula", {"formula": "CSRank($funding_rate)"}, perp_obj, SimpleNamespace())
    )
    assert perp_res["valid"] is True
    assert not any(w["code"] == "unsupported_perpetual_field" for w in perp_res.get("warnings") or [])

    # Research list universe
    fake_lists = SimpleNamespace(read=lambda lid: {"members": ["US:SPY", "US:QQQ"]})
    list_obj = {"settings": {"data": {"list": "list_us"}}}
    list_res = asyncio.run(
        adapter.validate_object("formula", {"formula": "CSRank($is_st)"}, list_obj, SimpleNamespace(lists=fake_lists))
    )
    assert any(w["code"] == "unsupported_cn_field" for w in list_res.get("warnings") or [])

    # Index universe: ^GSPC warns on CN-only $is_st; 000300.SH allows $is_st
    spx_obj = {"settings": {"data": {"index": {"instrument": {"symbol": "^GSPC", "venueId": "US"}}}}}
    spx_res = asyncio.run(
        adapter.validate_object("formula", {"formula": "CSRank($is_st)"}, spx_obj, SimpleNamespace())
    )
    assert any(w["code"] == "unsupported_cn_field" for w in spx_res.get("warnings") or [])

    csi_obj = {"settings": {"data": {"index": {"instrument": {"symbol": "000300.SH", "venueId": "CN"}}}}}
    csi_res = asyncio.run(
        adapter.validate_object("formula", {"formula": "CSRank($is_st)"}, csi_obj, SimpleNamespace())
    )
    assert not any(w["code"] == "unsupported_cn_field" for w in csi_res.get("warnings") or [])


def test_research_data_pre_fx_nan_preserved_and_readable_industry_shares() -> None:
    dates = pd.date_range("2024-01-01", periods=4, freq="D", tz="UTC")
    close_ms = (dates.as_unit("ms").asi8) + 15 * 3_600_000
    cn = {
        "instrumentId": "cn_1", "symbol": "XSHG:600519.SH", "displaySymbol": "MOUTAI",
        "column": "XSHG:600519.SH", "venueId": "XSHG", "assetClass": "equity", "marketType": "spot",
        "calendarId": "XSHG", "currency": "CNY",
    }
    us = {
        "instrumentId": "us_1", "symbol": "XNAS:AAPL", "displaySymbol": "AAPL",
        "column": "XNAS:AAPL", "venueId": "XNAS", "assetClass": "equity", "marketType": "spot",
        "calendarId": "XNYS", "currency": "USD",
    }
    close_mat = np.array([[70.0, 100.0], [70.0, 100.0], [70.0, 100.0], [70.0, 100.0]])
    bars, info = _make_bars_and_info([cn, us], dates, close_mat)
    # First FX observation only becomes known on bar 2 (dates[0] and dates[1] have no causal FX yet!)
    extras = {
        "fx": {
            "kind": "fx",
            "byInstrument": {
                "FX:CNY_USD": {"invert": True, "rows": [{"knownAt": int(close_ms[2]), "close": 7.0}]},
            },
        },
        "industry": {"byInstrument": {"cn_1": "Consumer", "us_1": "Tech"}},
        "shares": {"byInstrument": {"cn_1": [{"date": "2024-01-01", "knownAt": int(close_ms[0]), "shares": 1_000_000.0}]}},
    }
    rd = ResearchData(bars, info, extras=extras)
    rd.readable = True

    # Pre-FX bars stay NaN (never silently multiplied by 1.0); post-FX bars convert cleanly
    assert np.isnan(rd.amount.loc[dates[0], "MOUTAI"])
    assert np.isnan(rd.amount.loc[dates[1], "MOUTAI"])
    assert rd.amount.loc[dates[2], "MOUTAI"] == pytest.approx(10_000.0)
    assert rd.amount.loc[dates[0], "AAPL"] == pytest.approx(100_000.0)

    # Readable columns where displaySymbol != column still resolve industry & shares
    assert rd.industry.loc[dates[0], "MOUTAI"] == "Consumer"
    assert rd.industry.loc[dates[0], "AAPL"] == "Tech"
    assert rd.shares.loc[dates[0], "MOUTAI"] == pytest.approx(1_000_000.0)

    # Multi-currency pool with missing FX leg for a non-USD currency stays NaN instead of 1.0
    rd_missing_leg = ResearchData(bars, info, extras={"fx": {"kind": "fx", "byInstrument": {}}})
    assert np.isnan(rd_missing_leg._fx_frame().loc[dates[0], "XSHG:600519.SH"])
    assert rd_missing_leg._fx_frame().loc[dates[0], "XNAS:AAPL"] == pytest.approx(1.0)

    # evaluate_signal does NOT fill pre-FX NaNs with 1.0 when building panel.fx
    captured_fx: list[np.ndarray] = []
    from modules.quant.native.signal_engine import evaluator as ev_mod

    orig_eval = ev_mod.evaluate_signal

    def spy_eval(panel, *args, **kwargs):
        captured_fx.append(panel.fx.copy())
        return orig_eval(panel, *args, **kwargs)

    # Patch temporarily via try/finally to avoid affecting other tests
    ev_mod.evaluate_signal = spy_eval
    try:
        nb.evaluate_signal(rd.close.pct_change(1), rd, holding=1, delay=1, groups=2)
    finally:
        ev_mod.evaluate_signal = orig_eval
    assert len(captured_fx) == 1
    cn_idx = 0 if rd.bars["column"].unique()[0] == "XSHG:600519.SH" else 1
    assert np.isnan(captured_fx[0][0, cn_idx])
    assert np.isnan(captured_fx[0][1, cn_idx])
    assert captured_fx[0][2, cn_idx] == pytest.approx(1.0 / 7.0)
