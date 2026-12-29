"""Targeted real-logic unit tests for Quant v0.4.1 Signal parity (Wave 2).

Covers:
1. `_collect_signal_extras` scanning `formula`, `code`, `tabular_ml` (`customFormulas` & `labelFormula`),
   and market-rule extras (`funding`, `limits`, `st`) by universe market & toggles.
2. Causal alignment on `SignalPanel` + `_load_freeze_panel` for all 14 derivative sub-columns,
   `funding_rate`, `mark`/`index`/`premium` (with provenance notice), CN `st` + `exclude_st`,
   and CN A-share `margin` (strictly T+1 15:00 CST `knownAt` causality).
3. `SignalCodeData` accessors (`.buy_volume`, `.sell_volume`, `.delta`, `.spread`, `.extra()`,
   `.derived()`, `.funding_rate`, `.mark_close`, `.index_close`, `.premium`, `.open_interest`,
   `.open_interest_value`, `.is_st`, `.margin_*`) with zero `AttributeError`.
4. Portfolio accounting:
   - Bidirectional perpetual funding over `(entry_time, exit_time]`, mark fallback notice, skipping stock borrow fee.
   - Historical date-effective asymmetric stamp duty (CN pre/post 2023-08-28, ETF exempt, HK bilateral) stacked on `cost_bps`.
   - Price limit locks (limit-up blocks buy leaving capital idle; limit-down defers exit until unlocked or delisted).
   - Accounting identity `gross == net + tradingCost + borrowCost + fundingCost + stampDutyCost`.
   - Portfolio mode (`auto` -> `long_only` for CN & crypto spot, `long_short` for US & perp) + Top group / excess / IR.
5. `SignalAdapter` formula syntax validation, `signal_field_specs`, and `evaluate_formula_batch` pass-through.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from modules.quant.backend.adapters.signal import _check_formula_syntax
from modules.quant.backend.adapters.signal_fields import signal_field_specs
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.signal_runs import _collect_signal_extras, _load_freeze_panel
from modules.quant.native.signal_engine.batch_eval import evaluate_formula_batch
from modules.quant.native.signal_engine.evaluator import evaluate_signal
from modules.quant.native.signal_engine.generators import SignalCodeData, execute_signal_code
from modules.quant.native.signal_engine.panel import SignalPanel, attach_panel_extras
from modules.quant.native.signal_engine.portfolios import groups_for, simulate


def _make_inst(
    *,
    iid: str,
    col: str,
    venue: str,
    asset_class: str = "equity",
    market_type: str = "spot",
    calendar_id: str = "XNYS",
    currency: str = "USD",
) -> dict[str, Any]:
    return {
        "instrumentId": iid,
        "symbol": f"{venue}:{col}",
        "displaySymbol": col,
        "column": col,
        "venueId": venue,
        "assetClass": asset_class,
        "marketType": market_type,
        "calendarId": calendar_id,
        "currency": currency,
        "timezone": "UTC",
        "dayStart": "00:00",
        "adjustmentEligible": asset_class == "equity",
    }


def _build_panel(
    instruments: list[dict[str, Any]],
    dates: pd.DatetimeIndex,
    close_mat: np.ndarray,
    *,
    open_mat: np.ndarray | None = None,
    extras: dict[str, Any] | None = None,
    orderflow: bool = False,
) -> SignalPanel:
    t_len, n_cols = close_mat.shape
    labels = dates.as_unit("ms").asi8
    open_times = labels + 1 * 3_600_000
    close_times = labels + 15 * 3_600_000
    cols = [inst["column"] for inst in instruments]
    op = close_mat.copy() if open_mat is None else open_mat.copy()
    hi = np.maximum(op, close_mat) * 1.01
    lo = np.minimum(op, close_mat) * 0.99
    vol = np.full((t_len, n_cols), 10_000.0, dtype=np.float64)
    fields: dict[str, np.ndarray] = {
        "open": op,
        "high": hi,
        "low": lo,
        "close": close_mat.copy(),
        "volume": vol,
        "raw_open": op.copy(),
        "raw_high": hi.copy(),
        "raw_low": lo.copy(),
        "raw_close": close_mat.copy(),
        "raw_volume": vol.copy(),
        "turnover": close_mat * vol,
        "mp": np.ones((t_len, n_cols), dtype=np.float64),
        "mv": np.ones((t_len, n_cols), dtype=np.float64),
    }
    if orderflow:
        fields["buy_volume"] = vol * 0.6
        fields["sell_volume"] = vol * 0.4
        fields["delta"] = fields["buy_volume"] - fields["sell_volume"]
        fields["spread"] = np.full((t_len, n_cols), 0.02, dtype=np.float64)

    cal_ids = sorted({inst["calendarId"] for inst in instruments})
    sessions = {ts.strftime("%Y-%m-%d"): [int(open_times[i]), int(close_times[i])] for i, ts in enumerate(dates)}
    info = {
        "timeframe": "1d",
        "annualization": 365 if "24_7" in cal_ids else 252,
        "dailyAnnualization": 365 if "24_7" in cal_ids else 252,
        "instruments": instruments,
        "calendars": {cid: {"timezone": "UTC", "dayStart": "00:00", "sessions": sessions} for cid in cal_ids},
    }
    panel = SignalPanel(
        labels=labels,
        columns=cols,
        fields=fields,
        member=np.ones((t_len, n_cols), dtype=bool),
        info=info,
        open_times=open_times,
        close_times=close_times,
    )
    if extras:
        attach_panel_extras(panel, extras)
    return panel


# ── 1. _collect_signal_extras (tabular_ml + market rules) ─────────────────────


def test_collect_signal_extras_scans_ml_custom_and_label_formulas_and_market_rules() -> None:
    # tabular_ml customFormulas & labelFormula scanned case-insensitively!
    ml_settings = {
        "mode": "tabular_ml",
        "data": {"symbols": ["binance:BTC/USDT:USDT", "binance:ETH/USDT:USDT"]},
        "params": {
            "algorithm": "ridge",
            "featureSet": "alpha158",
            "customFormulas": {
                "oi_usd": "$OPEN_INTEREST_VALUE / ($close * $volume + 1)",
                "prem": "$PREMIUM - $FUNDING_RATE",
                "taker": "$TAKER_VOLUME - 1.0",
                "ext_macro": "$derived.glassnode.mvrv",
            },
            "labelFormula": "Ref($MARK_CLOSE, -5) / $INDEX_CLOSE - 1",
        },
        "run": {"includeFunding": True},
    }
    extras = set(_collect_signal_extras({}, ml_settings, ml_settings["data"]))
    assert {"open_interest", "premium", "funding", "taker_volume", "mark", "index", "derived_value"} <= extras
    assert "limits" not in extras
    assert "st" not in extras

    # CN A-shares auto-collect limits & st when defaults enabled, and omit when toggled off
    cn_settings_on = {
        "mode": "formula",
        "formula": "CSRank($margin_net_buy)",
        "data": {"symbols": ["600519.SH", "000001.SZ"]},
        "run": {"includeStampDuty": True, "enforcePriceLimits": True, "filters": {"excludeSt": True}},
    }
    cn_extras_on = set(_collect_signal_extras({}, cn_settings_on, cn_settings_on["data"]))
    assert {"margin", "limits", "st"} <= cn_extras_on
    assert "funding" not in cn_extras_on

    cn_settings_off = {
        "mode": "formula",
        "formula": "CSRank($close)",
        "data": {"symbols": ["600519.SH", "000001.SZ"]},
        "run": {"includeStampDuty": False, "enforcePriceLimits": False, "filters": {"excludeSt": False}},
    }
    cn_extras_off = set(_collect_signal_extras({}, cn_settings_off, cn_settings_off["data"]))
    assert "limits" not in cn_extras_off
    assert "st" not in cn_extras_off
    assert "margin" not in cn_extras_off

    # US equities do NOT spuriously fetch funding, limits, or st
    us_settings = {
        "mode": "formula",
        "formula": "CSRank($close / Ref($close, 5) - 1)",
        "data": {"symbols": ["US:AAPL", "US:MSFT"]},
        "run": {},
    }
    us_extras = set(_collect_signal_extras({}, us_settings, us_settings["data"]))
    assert not (us_extras & {"funding", "limits", "st", "margin"})


# ── 2. Causal alignment, SignalCodeData, ST filter & freeze loading ──────────


def test_causal_extra_alignment_st_filter_and_signal_code_data(tmp_path: Path) -> None:
    dates = pd.date_range("2024-01-01", periods=6, freq="D", tz="UTC")
    close_ms = (dates.as_unit("ms").asi8) + 15 * 3_600_000

    perp = _make_inst(
        iid="perp_btc", col="binance:BTC/USDT:USDT", venue="BINANCE",
        asset_class="crypto", market_type="swap", calendar_id="24_7", currency="USDT",
    )
    cn = _make_inst(
        iid="cn_600519", col="600519.SH", venue="XSHG",
        asset_class="equity", market_type="spot", calendar_id="XSHG", currency="CNY",
    )
    us = _make_inst(
        iid="us_aapl", col="US:AAPL", venue="XNAS",
        asset_class="equity", market_type="spot", calendar_id="XNYS", currency="USD",
    )
    close_mat = np.column_stack([
        np.linspace(40000.0, 42500.0, 6),
        np.linspace(1600.0, 1650.0, 6),
        np.linspace(180.0, 185.0, 6),
    ])

    extras: dict[str, Any] = {
        "open_interest": {
            "kind": "open_interest",
            "byInstrument": {
                "perp_btc": [
                    {"time": int(close_ms[0]), "knownAt": int(close_ms[0]), "value": 100.0, "valueQuote": 4_000_000.0},
                    {"time": int(close_ms[2]), "knownAt": int(close_ms[2]), "value": 150.0, "valueQuote": 6_150_000.0},
                ]
            },
        },
        "taker_volume": {
            "kind": "taker_volume",
            "byInstrument": {
                "perp_btc": [{"time": int(close_ms[1]), "knownAt": int(close_ms[1]), "ratio": 1.25, "buyVol": 500.0, "sellVol": 400.0}],
            },
        },
        "long_short_account_ratio": {
            "kind": "long_short_account_ratio",
            "byInstrument": {
                "perp_btc": [{"time": int(close_ms[1]), "knownAt": int(close_ms[1]), "ratio": 1.5, "longAccount": 0.6, "shortAccount": 0.4}],
            },
        },
        "top_trader_account_ratio": {
            "kind": "top_trader_account_ratio",
            "byInstrument": {
                "perp_btc": [{"time": int(close_ms[1]), "knownAt": int(close_ms[1]), "ratio": 1.8, "longAccount": 0.64, "shortAccount": 0.36}],
            },
        },
        "top_trader_position_ratio": {
            "kind": "top_trader_position_ratio",
            "byInstrument": {
                "perp_btc": [{"time": int(close_ms[1]), "knownAt": int(close_ms[1]), "ratio": 2.0, "longPosition": 0.67, "shortPosition": 0.33}],
            },
        },
        # Funding: settlement at close_ms[1] visible at bar 1+; settlement at close_ms[2] + 1ms NOT visible at bar 2!
        "funding": {
            "kind": "funding",
            "byInstrument": {
                "perp_btc": [
                    {"instrumentId": "perp_btc", "time": int(close_ms[1]), "rate": 0.0002, "mark": 40500.0},
                    {"instrumentId": "perp_btc", "time": int(close_ms[2]) + 1, "rate": 0.0009, "mark": 41000.0},
                ]
            },
        },
        "mark": {
            "kind": "mark",
            "byInstrument": {
                "perp_btc": [
                    {"time": int(close_ms[0] - 3_600_000), "closeTime": int(close_ms[0]), "open": 40010.0, "high": 40100.0, "low": 39900.0, "close": 40020.0},
                    {"time": int(close_ms[1] - 3_600_000), "closeTime": int(close_ms[1]) + 1, "open": 40600.0, "high": 40700.0, "low": 40500.0, "close": 40650.0},
                ]
            },
        },
        "index": {
            "kind": "index",
            "byInstrument": {
                "perp_btc": [
                    {"time": int(close_ms[0] - 3_600_000), "closeTime": int(close_ms[0]), "open": 40000.0, "high": 40050.0, "low": 39950.0, "close": 40000.0},
                ]
            },
        },
        "premium": {
            "kind": "premium",
            "byInstrument": {
                "perp_btc": [
                    {"time": int(close_ms[0] - 3_600_000), "closeTime": int(close_ms[0]), "open": 0.00025, "high": 0.001, "low": -0.0005, "close": 0.0005},
                ]
            },
            "provenance": {"perp_btc": "derived_from_mark_index"},
        },
        # CN ST: becomes ST at bar 2, leaves ST at bar 4
        "st": {
            "kind": "st",
            "byInstrument": {
                "cn_600519": [
                    {"date": "2024-01-03", "isST": True, "knownAt": int(close_ms[2])},
                    {"date": "2024-01-05", "isST": False, "knownAt": int(close_ms[4])},
                ]
            },
        },
        # CN Margin: date 2024-01-01 data has knownAt = 2024-01-02 15:00 (bar 1 close) -> MUST be NaN on bar 0!
        "margin": {
            "kind": "margin",
            "byInstrument": {
                "cn_600519": [
                    {
                        "date": "2024-01-01",
                        "knownAt": int(close_ms[1]),
                        "financingBalance": 1_000_000.0,
                        "financingBuy": 200_000.0,
                        "financingNetBuy": 50_000.0,
                        "lendingBalance": 80_000.0,
                        "totalBalance": 1_080_000.0,
                    }
                ]
            },
        },
        "derived_value": {
            "kind": "derived_value",
            "byInstrument": {
                "glassnode.mvrv": {
                    "provider": "glassnode",
                    "key": "mvrv",
                    "scope": "global",
                    "byInstrument": {
                        "__global__": [{"time": int(close_ms[0]), "knownAt": int(close_ms[0]), "value": 1.75}]
                    },
                }
            },
        },
    }

    panel = _build_panel([perp, cn, us], dates, close_mat, extras=extras, orderflow=True)

    # Strict causality checks
    assert np.isnan(panel.fields["funding_rate"][0, 0])
    assert panel.fields["funding_rate"][1, 0] == pytest.approx(0.0002)
    # Bar 2 MUST NOT see settlement at close_ms[2] + 1ms!
    assert panel.fields["funding_rate"][2, 0] == pytest.approx(0.0002)
    assert panel.fields["funding_rate"][3, 0] == pytest.approx(0.0009)

    # Mark close causality: bar 1 closeTime = close_ms[1] + 1 -> NOT visible at bar 1, visible at bar 2!
    assert panel.fields["mark_close"][0, 0] == pytest.approx(40020.0)
    assert panel.fields["mark_close"][1, 0] == pytest.approx(40020.0)
    assert panel.fields["mark_close"][2, 0] == pytest.approx(40650.0)
    assert panel.fields["premium"][0, 0] == pytest.approx(0.0005)
    assert panel.premium_provenance["binance:BTC/USDT:USDT"] == "derived_from_mark_index"

    # Derivative sub-columns
    assert panel.fields["open_interest"][0, 0] == pytest.approx(100.0)
    assert panel.fields["open_interest_value"][0, 0] == pytest.approx(4_000_000.0)
    assert panel.fields["open_interest_value"][2, 0] == pytest.approx(6_150_000.0)
    assert panel.fields["taker_volume"][1, 0] == pytest.approx(1.25)
    assert panel.fields["long_account_ratio"][1, 0] == pytest.approx(0.6)
    assert panel.fields["short_account_ratio"][1, 0] == pytest.approx(0.4)
    assert panel.fields["top_trader_long_account"][1, 0] == pytest.approx(0.64)
    assert panel.fields["top_trader_short_position"][1, 0] == pytest.approx(0.33)

    # CN Margin strict T+1 causality (NaN at bar 0, populated at bar 1+)
    assert np.isnan(panel.fields["margin_balance"][0, 1])
    assert panel.fields["margin_balance"][1, 1] == pytest.approx(1_000_000.0)
    assert panel.fields["margin_buy"][1, 1] == pytest.approx(200_000.0)
    assert panel.fields["margin_net_buy"][1, 1] == pytest.approx(50_000.0)
    assert panel.fields["short_balance"][1, 1] == pytest.approx(80_000.0)
    assert panel.fields["margin_total"][1, 1] == pytest.approx(1_080_000.0)
    assert np.isnan(panel.fields["margin_balance"][1, 2])  # US has NaN

    # CN ST mask & filter_mask(exclude_st=True vs False)
    assert panel.fields["is_st"][1, 1] == 0.0
    assert panel.fields["is_st"][2, 1] == 1.0
    assert panel.fields["is_st"][3, 1] == 1.0
    assert panel.fields["is_st"][4, 1] == 0.0
    assert np.isnan(panel.fields["is_st"][2, 2])  # US is NaN

    elig_excl, reasons = panel.filter_mask(filter_halted=True, exclude_st=True, new_listing_days=0, illiquid_percentile=0.0)
    assert bool(elig_excl[1, 1]) is True
    assert bool(elig_excl[2, 1]) is False and int(reasons[2, 1]) == 5
    assert bool(elig_excl[3, 1]) is False and int(reasons[3, 1]) == 5
    assert bool(elig_excl[4, 1]) is True
    assert bool(elig_excl[2, 2]) is True  # Non-CN unaffected

    elig_incl, _ = panel.filter_mask(filter_halted=True, exclude_st=False, new_listing_days=0, illiquid_percentile=0.0)
    assert bool(elig_incl[2, 1]) is True

    # Formula evaluation over new fields
    val_oi = panel.formula("$open_interest_value")
    assert val_oi[2, 0] == pytest.approx(6_150_000.0)
    val_margin = panel.formula("$margin_net_buy + $derived.glassnode.mvrv")
    assert val_margin[1, 1] == pytest.approx(50_001.75)

    # SignalCodeData accessors & execute_signal_code (zero AttributeError)
    cd = SignalCodeData(panel)
    assert cd.buy_volume.iloc[0, 0] == pytest.approx(6000.0)
    assert cd.sell_volume.iloc[0, 0] == pytest.approx(4000.0)
    assert cd.delta.iloc[0, 0] == pytest.approx(2000.0)
    assert cd.spread.iloc[0, 0] == pytest.approx(0.02)
    assert cd.funding_rate.iloc[1, 0] == pytest.approx(0.0002)
    assert cd.mark_close.iloc[0, 0] == pytest.approx(40020.0)
    assert cd.index_close.iloc[0, 0] == pytest.approx(40000.0)
    assert cd.premium.iloc[0, 0] == pytest.approx(0.0005)
    assert cd.open_interest.iloc[0, 0] == pytest.approx(100.0)
    assert cd.open_interest_value.iloc[2, 0] == pytest.approx(6_150_000.0)
    assert cd.is_st.iloc[2, 1] == 1.0
    assert cd.margin_balance.iloc[1, 1] == pytest.approx(1_000_000.0)
    assert cd.margin_net_buy.iloc[1, 1] == pytest.approx(50_000.0)
    assert cd.short_balance.iloc[1, 1] == pytest.approx(80_000.0)
    assert cd.margin_total.iloc[1, 1] == pytest.approx(1_080_000.0)
    assert cd.derived("glassnode", "mvrv").iloc[0, 0] == pytest.approx(1.75)
    assert cd.extra("open_interest_value").iloc[0, 0] == pytest.approx(4_000_000.0)
    assert isinstance(cd.extra("margin"), dict)  # raw extra dict accessible via .extra("margin")!

    code_src = """
def compute(data):
    return (
        data.delta.fillna(0.0) * 0.0
        + data.funding_rate.fillna(0.0)
        + data.premium.fillna(0.0)
        + data.derived("glassnode", "mvrv").fillna(0.0)
        + data.margin_net_buy.fillna(0.0) * 1e-6
    )
"""
    code_out = execute_signal_code(code_src, panel)
    assert code_out[1, 0] == pytest.approx(0.0002 + 0.0005 + 1.75)
    assert code_out[1, 1] == pytest.approx(1.75 + 0.05)

    # Panel with NO extras loaded: SignalCodeData still returns NaN DataFrames (never AttributeError!)
    bare_panel = _build_panel([us], dates, close_mat[:, 2:3])
    bare_cd = SignalCodeData(bare_panel)
    for attr in ("buy_volume", "sell_volume", "delta", "spread", "funding_rate", "premium", "open_interest_value", "is_st", "margin_balance"):
        df = getattr(bare_cd, attr)
        assert isinstance(df, pd.DataFrame) and df.shape == bare_panel.shape and df.isna().all().all()
    assert bare_cd.derived("missing", "key").isna().all().all()


# ── 3. Perpetual funding settlement & borrow skip ─────────────────────────────


def test_perpetual_bidirectional_funding_and_skip_stock_borrow_and_mark_fallback() -> None:
    dates = pd.date_range("2024-01-01", periods=10, freq="D", tz="UTC")
    close_ms = (dates.as_unit("ms").asi8) + 15 * 3_600_000
    perps = [
        _make_inst(iid=f"perp_{k}", col=f"binance:P{k}/USDT:USDT", venue="BINANCE",
                   asset_class="crypto", market_type="swap", calendar_id="24_7", currency="USDT")
        for k in range(4)
    ]
    # Flat prices = 100.0 so ALL return comes purely from funding!
    close_mat = np.full((10, 4), 100.0, dtype=np.float64)
    # Signal puts P0,P1 in G0 (short) and P2,P3 in G1 (long) on bar 0 ONLY -> enters bar 1 close, exits bar 3 close (holding=2, delay=1).
    sig = np.full((10, 4), np.nan, dtype=np.float64)
    sig[0] = [1.0, 2.0, 3.0, 4.0]
    groups = groups_for(sig, 2)

    # Events:
    # - At entry bar 1 close_ms[1]: MUST NOT settle (strictly (entry_time, exit_time])!
    # - Between bar 1 and bar 2 (close_ms[1] + 1000): positive rate +0.01 on P2, P3 (longs pay), negative rate -0.02 on P0, P1 (shorts pay!)
    # - At exit bar 3 close_ms[3]: positive rate +0.005 on P2, P3 with mark=None (triggers fallback notice!)
    funding_extra = {
        "kind": "funding",
        "byInstrument": {
            "perp_0": [
                {"instrumentId": "perp_0", "time": int(close_ms[1]), "rate": 0.5, "mark": 100.0},  # at entry -> excluded!
                {"instrumentId": "perp_0", "time": int(close_ms[1]) + 1000, "rate": -0.02, "mark": 100.0},  # short pays!
            ],
            "perp_1": [
                {"instrumentId": "perp_1", "time": int(close_ms[1]) + 1000, "rate": -0.02, "mark": 100.0},  # short pays!
            ],
            "perp_2": [
                {"instrumentId": "perp_2", "time": int(close_ms[1]), "rate": 0.5, "mark": 100.0},  # at entry -> excluded!
                {"instrumentId": "perp_2", "time": int(close_ms[1]) + 1000, "rate": 0.01, "mark": 100.0},  # long pays!
                {"instrumentId": "perp_2", "time": int(close_ms[3]), "rate": 0.005, "mark": None},  # at exit, mark fallback!
            ],
            "perp_3": [
                {"instrumentId": "perp_3", "time": int(close_ms[1]) + 1000, "rate": 0.01, "mark": 100.0},
                {"instrumentId": "perp_3", "time": int(close_ms[3]), "rate": 0.005, "mark": None},
            ],
        },
    }
    panel = _build_panel(perps, dates, close_mat, extras={"funding": funding_extra})
    res = simulate(
        panel, groups, count=2, holding=2, delay=1, return_clock="close_to_close",
        cost_bps=0.0, borrow_pct=10.0, include_funding=True,
    )

    # Stock borrow fee MUST be 0 on perpetuals even when borrow_pct=10%!
    valid_ls = np.isfinite(res["longShortNet"])
    assert valid_ls.any()
    assert np.allclose(res["borrowCost"][valid_ls], 0.0, atol=1e-12)
    assert res["fundingMarkFallback"] is True

    # Verify entry-bar funding event at close_ms[1] was NOT charged!
    assert res["fundingCost"][1] == pytest.approx(0.0, abs=1e-12)
    # Bar 2: L/S has 0.5/holding = 0.25 notional long on P2+P3 (pays 1%) and 0.25 notional short on P0+P1 (negative rate -2%, so short pays 2%!)
    # Total paid on L/S at bar 2 = 0.25 * 0.01 + 0.25 * 0.02 = 0.0075
    assert res["fundingCost"][2] == pytest.approx(0.0075, abs=1e-10)
    # Bar 3 (exit): L/S longs pay 0.5% on 0.25 notional = 0.00125 / nav_prev
    assert res["fundingCost"][3] > 0.0
    # Top group (G2, long P2+P3 with 0.5 notional): paid 0.5 * 0.01 = 0.005 on bar 2
    assert res["topGroupFundingCost"][2] == pytest.approx(0.005, abs=1e-10)

    # Exact accounting identity on every active bar: gross == net + trading + borrow + funding + stamp
    ls_recon = res["longShortNet"][valid_ls] + res["tradingCost"][valid_ls] + res["borrowCost"][valid_ls] + res["fundingCost"][valid_ls] + res["stampDutyCost"][valid_ls]
    assert np.allclose(res["longShortGross"][valid_ls], ls_recon, atol=1e-12)
    valid_top = np.isfinite(res["topGroupNet"])
    top_recon = res["topGroupNet"][valid_top] + res["topGroupTradingCost"][valid_top] + res["topGroupFundingCost"][valid_top] + res["topGroupStampDutyCost"][valid_top]
    assert np.allclose(res["topGroupGross"][valid_top], top_recon, atol=1e-12)

    # Verify toggling include_funding=False removes funding completely
    res_off = simulate(
        panel, groups, count=2, holding=2, delay=1, return_clock="close_to_close",
        cost_bps=0.0, borrow_pct=10.0, include_funding=False,
    )
    assert np.allclose(res_off["fundingCost"][valid_ls], 0.0, atol=1e-12)
    assert np.allclose(res_off["longShortNet"][valid_ls], 0.0, atol=1e-12)


# ── 4. Historical date-effective asymmetric stamp duty ───────────────────────


def test_date_effective_asymmetric_stamp_duty_and_accounting_identity() -> None:
    # Span across CN stamp duty cut date 2023-08-28!
    dates = pd.DatetimeIndex([
        "2023-08-23", "2023-08-24", "2023-08-25",  # before cut -> sell 10 bps
        "2023-08-28", "2023-08-29", "2023-08-30",  # on/after cut -> sell 5 bps
    ], tz="UTC")
    cn_stocks = [
        _make_inst(iid=f"cn_{k}", col=f"60000{k}.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
        for k in range(4)
    ]
    close_mat = np.full((6, 4), 10.0, dtype=np.float64)
    # Two separate trades:
    # Trade 1: signal at bar 0 -> buys bar 1 (2023-08-24, buyRate=0), sells bar 2 (2023-08-25, sellRate=0.0010)!
    # Trade 2: signal at bar 2 -> buys bar 3 (2023-08-28, buyRate=0), sells bar 4 (2023-08-29, sellRate=0.0005)!
    sig = np.full((6, 4), np.nan, dtype=np.float64)
    sig[0] = [1.0, 2.0, 3.0, 4.0]
    sig[2] = [1.0, 2.0, 3.0, 4.0]
    groups = groups_for(sig, 2)

    taxes_schedule = [
        {"effectiveFrom": None, "effectiveUntil": "2023-08-27", "buyRate": 0.0, "sellRate": 0.0010, "taxCurrency": "CNY"},
        {"effectiveFrom": "2023-08-28", "effectiveUntil": None, "buyRate": 0.0, "sellRate": 0.0005, "taxCurrency": "CNY"},
    ]
    limits_extra = {
        "kind": "limits",
        "byInstrument": {inst["instrumentId"]: {"instrumentId": inst["instrumentId"], "stock": {"taxes": taxes_schedule, "sessions": []}} for inst in cn_stocks},
    }
    panel = _build_panel(cn_stocks, dates, close_mat, extras={"limits": limits_extra})

    res = simulate(
        panel, groups, count=2, holding=1, delay=1, return_clock="close_to_close",
        cost_bps=5.0, borrow_pct=0.0, include_stamp_duty=True, enforce_price_limits=False,
    )
    # Bar 1 (2023-08-24): Top group BUYS (notional = 1.0) -> buyRate=0 -> stampDuty = 0! tradingCost = 5 bps!
    assert res["topGroupStampDutyCost"][1] == pytest.approx(0.0, abs=1e-12)
    assert res["topGroupTradingCost"][1] == pytest.approx(0.0005, abs=1e-12)
    # Bar 2 (2023-08-25): Top group SELLS (notional = 1.0) -> sellRate=10 bps on top of 5 bps trading cost!
    assert res["topGroupStampDutyCost"][2] == pytest.approx(0.0010, rel=1e-3)
    # Bar 3 (2023-08-28): Top group BUYS -> buyRate=0 -> stampDuty = 0!
    assert res["topGroupStampDutyCost"][3] == pytest.approx(0.0, abs=1e-12)
    # Bar 4 (2023-08-29): Top group SELLS -> sellRate=5 bps (half of bar 2)!
    assert res["topGroupStampDutyCost"][4] == pytest.approx(0.0005, rel=1e-3)
    assert res["topGroupStampDutyCost"][2] / res["topGroupStampDutyCost"][4] == pytest.approx(2.0, rel=1e-3)

    # Exact accounting identity
    valid_top = np.isfinite(res["topGroupNet"])
    top_recon = res["topGroupNet"][valid_top] + res["topGroupTradingCost"][valid_top] + res["topGroupFundingCost"][valid_top] + res["topGroupStampDutyCost"][valid_top]
    assert np.allclose(res["topGroupGross"][valid_top], top_recon, atol=1e-12)

    # Toggle off removes stamp duty cleanly
    res_off = simulate(
        panel, groups, count=2, holding=1, delay=1, return_clock="close_to_close",
        cost_bps=5.0, borrow_pct=0.0, include_stamp_duty=False, enforce_price_limits=False,
    )
    assert np.allclose(res_off["topGroupStampDutyCost"][valid_top], 0.0, atol=1e-12)


# ── 5. Price limit lock execution constraints ────────────────────────────────


def test_price_limit_locks_block_limit_up_buy_and_defer_limit_down_sell() -> None:
    dates = pd.bdate_range("2024-03-04", periods=7, tz="UTC")
    cn_stocks = [
        _make_inst(iid=f"cn_{k}", col=f"60001{k}.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
        for k in range(4)
    ]
    # Stock 2 (in top group) is normal on bar 1, then locks limit-down on bar 2 (scheduled exit!), opens on bar 3!
    # Stock 3 (in top group) is locked limit-up on bar 1 (scheduled buy!) -> cannot buy, capital stays idle!
    close_mat = np.array([
        [10.0, 10.0, 10.0, 10.0],
        [10.0, 10.0, 10.0, 11.0],  # bar 1: stock 3 at upper limit 11.0 (blocked buy); stock 2 bought at 10.0
        [10.0, 10.0,  9.0, 11.0],  # bar 2: stock 2 at lower limit 9.0 (blocked exit! stays invested!)
        [10.0, 10.0,  9.5, 11.0],  # bar 3: stock 2 opens above lower limit 8.1 -> exits at 9.5!
        [10.0, 10.0, 10.0, 11.0],
        [10.0, 10.0, 10.0, 11.0],
        [10.0, 10.0, 10.0, 11.0],
    ], dtype=np.float64)
    sig = np.full((7, 4), np.nan, dtype=np.float64)
    sig[0] = [1.0, 2.0, 3.0, 4.0]  # G0 = [0, 1], G1 (top) = [2, 3]
    groups = groups_for(sig, 2)

    limits_extra = {
        "kind": "limits",
        "byInstrument": {
            "cn_2": {
                "instrumentId": "cn_2",
                "stock": {
                    "taxes": [],
                    "sessions": [
                        {"sessionDate": dates[1].strftime("%Y-%m-%d"), "rawLower": 9.0, "rawUpper": 11.0, "rawReference": 10.0},
                        {"sessionDate": dates[2].strftime("%Y-%m-%d"), "rawLower": 9.0, "rawUpper": 11.0, "rawReference": 10.0},
                        {"sessionDate": dates[3].strftime("%Y-%m-%d"), "rawLower": 8.1, "rawUpper": 9.9, "rawReference": 9.0},
                    ],
                },
            },
            "cn_3": {
                "instrumentId": "cn_3",
                "stock": {
                    "taxes": [],
                    "sessions": [
                        {"sessionDate": dates[1].strftime("%Y-%m-%d"), "rawLower": 9.0, "rawUpper": 11.0, "rawReference": 10.0},
                    ],
                },
            },
        },
    }
    panel = _build_panel(cn_stocks, dates, close_mat, extras={"limits": limits_extra})
    res = simulate(
        panel, groups, count=2, holding=1, delay=1, return_clock="close_to_close",
        cost_bps=0.0, borrow_pct=0.0, include_stamp_duty=False, enforce_price_limits=True,
    )
    # Bar 1: Top group only bought cn_2 with weight = 0.5 (cn_3 blocked at limit-up -> 0.5 stayed idle cash!)
    assert res["topGroupTurnover"][1] == pytest.approx(0.5, abs=1e-12)
    assert res["limitBlockedBuys"] >= 1
    # Bar 2: cn_2 fell 10% (from 10 to 9) on 0.5 weight -> -5% portfolio return; exit was BLOCKED by limit-down -> turnover == 0!
    assert res["topGroupNet"][2] == pytest.approx(-0.05, abs=1e-12)
    assert res["topGroupTurnover"][2] == pytest.approx(0.0, abs=1e-12)
    assert res["limitBlockedSells"] >= 1
    # Bar 3: cn_2 recovered from 9.0 to 9.5 (+0.25 / 0.95) and EXITED cleanly!
    assert res["topGroupNet"][3] == pytest.approx(0.025 / 0.95, abs=1e-10)
    assert res["topGroupTurnover"][3] > 0.0
    # Bar 4: flat (0 position held after deferred exit succeeded on bar 3)
    assert res["topGroupNet"][4] == pytest.approx(0.0, abs=1e-12)


# ── 6. Portfolio mode auto resolution, Top group / Excess / IR & Adapter ─────


def test_portfolio_mode_auto_resolution_and_long_only_metrics() -> None:
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2024-01-02", periods=30, tz="UTC")
    cn_insts = [
        _make_inst(iid=f"cn_{k}", col=f"60010{k}.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
        for k in range(6)
    ]
    spot_insts = [
        _make_inst(iid=f"spot_{k}", col=f"binance:C{k}/USDT", venue="BINANCE",
                   asset_class="crypto", market_type="spot", calendar_id="24_7", currency="USDT")
        for k in range(6)
    ]
    us_insts = [
        _make_inst(iid=f"us_{k}", col=f"US:S{k}", venue="XNAS", calendar_id="XNYS", currency="USD")
        for k in range(6)
    ]

    # Monotonic drifts so higher-ranked stocks outperform equal-weight benchmark
    drifts = np.linspace(-0.002, 0.004, 6)[None, :]
    rets = drifts + rng.normal(0.0, 0.005, (30, 6))
    close_mat = 100.0 * np.exp(np.cumsum(rets, axis=0))
    sig = np.broadcast_to(np.arange(6, dtype=np.float64)[None, :], (30, 6)).copy()

    # CN A-shares: auto -> long_only, shortRestrictedMarket=True
    cn_panel = _build_panel(cn_insts, dates, close_mat)
    fwd, _, _ = cn_panel.forward_returns(holding=3, delay=1)
    ev_cn = evaluate_signal(cn_panel, sig, fwd, holding=3, delay=1, n_groups=3, portfolio_mode="auto")
    assert ev_cn["metrics"]["effectivePortfolioMode"] == "long_only"
    assert ev_cn["metrics"]["shortRestrictedMarket"] is True
    assert ev_cn["metrics"]["topGroupNet"] is not None
    assert ev_cn["metrics"]["excessReturn"] is not None and ev_cn["metrics"]["excessReturn"] > 0.0
    assert ev_cn["metrics"]["informationRatio"] is not None and ev_cn["metrics"]["informationRatio"] > 0.0
    assert ev_cn["metrics"]["borrowCost"] == pytest.approx(0.0, abs=1e-12)
    # Backward compatibility: longShortNet is still computed & exposed
    assert ev_cn["metrics"]["longShortNet"] is not None
    assert ev_cn["tabs"]["returns"]["effectivePortfolioMode"] == "long_only"
    assert len(ev_cn["tabs"]["returns"]["equalWeightCurve"]) == 30
    assert len(ev_cn["tabs"]["returns"]["excessCurve"]) == 30

    # Crypto spot: auto -> long_only
    spot_panel = _build_panel(spot_insts, dates, close_mat)
    ev_spot = evaluate_signal(spot_panel, sig, fwd, holding=3, delay=1, n_groups=3, portfolio_mode="auto")
    assert ev_spot["metrics"]["effectivePortfolioMode"] == "long_only"
    assert ev_spot["metrics"]["shortRestrictedMarket"] is True

    # US equities: auto -> long_short; manual override -> long_only
    us_panel = _build_panel(us_insts, dates, close_mat)
    ev_us = evaluate_signal(us_panel, sig, fwd, holding=3, delay=1, n_groups=3, portfolio_mode="auto")
    assert ev_us["metrics"]["effectivePortfolioMode"] == "long_short"
    assert ev_us["metrics"]["shortRestrictedMarket"] is False

    ev_us_lo = evaluate_signal(us_panel, sig, fwd, holding=3, delay=1, n_groups=3, portfolio_mode="long_only")
    assert ev_us_lo["metrics"]["effectivePortfolioMode"] == "long_only"
    assert ev_us_lo["metrics"]["requestedPortfolioMode"] == "long_only"

    # Batch formula evaluator accepts & forwards new options cleanly
    batch = evaluate_formula_batch(
        cn_panel,
        ["CSRank($close / Ref($close, 3) - 1)"],
        holding=3,
        delay=1,
        n_groups=3,
        portfolio_mode="long_only",
        include_funding=False,
        include_stamp_duty=False,
        enforce_price_limits=False,
        exclude_st=True,
        new_listing_days=0,
        illiquid_percentile=0.0,
    )
    assert batch["succeeded"] == 1


def test_signal_adapter_formula_syntax_and_field_specs_and_freeze_roundtrip(tmp_path: Path) -> None:
    check = _check_formula_syntax(
        "$open_interest_value + $taker_volume + $long_account_ratio + $funding_rate + $mark_close + $index_close + $premium + $is_st + $margin_net_buy + $derived.glassnode.mvrv"
    )
    assert check["valid"] is True, check["errors"]

    specs = signal_field_specs(
        derived_series=[{"provider": "glassnode", "key": "mvrv", "timeframe": "1d"}],
    )
    names = {s["name"] for s in specs}
    for req in (
        "$open_interest_value", "$taker_volume",
        "$long_account_ratio", "$short_account_ratio",
        "$funding_rate", "$mark_close", "$index_close", "$premium",
        "$is_st", "$margin_balance", "$margin_buy", "$margin_net_buy", "$short_balance", "$margin_total",
        "$derived.glassnode.mvrv",
    ):
        assert req in names

    # Full DataFreezeStore -> _load_freeze_panel roundtrip loads premium, margin, funding, st, limits
    store = DataFreezeStore(tmp_path / "freeze")
    t0 = 1_704_067_200_000
    t1 = t0 + 86_400_000
    c0 = t0 + 15 * 3_600_000
    c1 = t1 + 15 * 3_600_000
    cn = _make_inst(iid="cn_1", col="600519.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
    bars = pd.DataFrame([
        {"time": t0, "openAt": t0, "closeAt": c0, "knownAt": c0, "sessionDate": "2024-01-01", "label": t0,
         "instrumentId": "cn_1", "column": "600519.SH", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
         "volume": 1000.0, "turnover": 101000.0, "mp": 1.0, "mv": 1.0},
        {"time": t1, "openAt": t1, "closeAt": c1, "knownAt": c1, "sessionDate": "2024-01-02", "label": t1,
         "instrumentId": "cn_1", "column": "600519.SH", "open": 101.0, "high": 103.0, "low": 100.0, "close": 102.0,
         "volume": 1200.0, "turnover": 122400.0, "mp": 1.0, "mv": 1.0},
    ])
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "dailyAnnualization": 252,
        "instruments": [cn],
        "calendars": {"XSHG": {"timezone": "UTC", "dayStart": "00:00", "sessions": {"2024-01-01": [t0, c0], "2024-01-02": [t1, c1]}}},
    }
    committed = store.write_freeze(
        fingerprint_payload={"test": "signal_roundtrip"},
        timeframe="1d",
        start_date="2024-01-01",
        end_date="2024-01-02",
        bars=bars,
        info=info,
        extras={
            "margin": {"kind": "margin", "byInstrument": {"cn_1": [{"date": "2024-01-01", "knownAt": c1, "financingBalance": 999.0, "totalBalance": 1111.0}]}},
            "st": {"kind": "st", "byInstrument": {"cn_1": [{"date": "2024-01-02", "isST": True, "knownAt": c1}]}},
            "limits": {"kind": "limits", "byInstrument": {"cn_1": {"instrumentId": "cn_1", "stock": {"taxes": [{"buyRate": 0.0, "sellRate": 0.0005}], "sessions": []}}}},
        },
        export=False,
    )
    services = SimpleNamespace(freeze_store=store, root=tmp_path)
    loaded = _load_freeze_panel(services, committed["freezeId"])
    assert np.isnan(loaded.fields["margin_balance"][0, 0])
    assert loaded.fields["margin_balance"][1, 0] == pytest.approx(999.0)
    assert loaded.fields["margin_total"][1, 0] == pytest.approx(1111.0)
    assert loaded.fields["is_st"][1, 0] == 1.0
    assert loaded.st_mask is not None and bool(loaded.st_mask[1, 0]) is True
    assert 0 in loaded.terms_by_col
    store.close()


def test_price_limit_same_bar_rollover_and_empty_limit_string_guard() -> None:
    """Same-bar cohort rollover on limit-down/limit-up avoids double-buying, phantom dumps, and leverage breaches."""
    dates = pd.bdate_range("2024-03-04", periods=6, tz="UTC")
    cn_stocks = [
        _make_inst(iid=f"cn_{k}", col=f"60002{k}.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
        for k in range(4)
    ]

    # Case 1: Continuous signal selects [cn_2, cn_3] in top group on bar 0 AND bar 1 (holding=1, delay=1).
    # Bar 1: enters 50% cn_2 (10.0) + 50% cn_3 (10.0).
    # Bar 2: cn_2 hits limit-down (9.0, can_sell=False, can_buy=True), cn_3 stays 10.0.
    #        Both cn_2 and cn_3 remain in top group -> cn_2 rolls its 50 existing shares (450/950)
    #        and ONLY buys the 25/9 net rebalance top-up (NOT double-buying on top of deferred due!).
    # Bar 3: cn_2 rises to 10.0 (unlocked), cn_3 stays 10.0, no new signal -> full exit!
    close_mat = np.array([
        [10.0, 10.0, 10.0, 10.0],
        [10.0, 10.0, 10.0, 10.0],
        [10.0, 10.0,  9.0, 10.0],
        [10.0, 10.0, 10.0, 10.0],
        [10.0, 10.0, 10.0, 10.0],
        [10.0, 10.0, 10.0, 10.0],
    ], dtype=np.float64)
    sig = np.full((6, 4), np.nan, dtype=np.float64)
    sig[0] = [1.0, 2.0, 3.0, 4.0]
    sig[1] = [1.0, 2.0, 3.0, 4.0]
    groups = groups_for(sig, 2)

    limits_extra = {
        "kind": "limits",
        "byInstrument": {
            "cn_2": {
                "instrumentId": "cn_2",
                "stock": {
                    "taxes": [{"buyRate": 0.0, "sellRate": 0.0010}],
                    "sessions": [
                        # Include empty string guard test on bar 1
                        {"sessionDate": dates[1].strftime("%Y-%m-%d"), "rawLower": "", "rawUpper": ""},
                        {"sessionDate": dates[2].strftime("%Y-%m-%d"), "rawLower": 9.0, "rawUpper": 11.0},
                        {"sessionDate": dates[3].strftime("%Y-%m-%d"), "rawLower": 8.1, "rawUpper": 9.9},
                    ],
                },
            },
            "cn_3": {
                "instrumentId": "cn_3",
                "stock": {"taxes": [{"buyRate": 0.0, "sellRate": 0.0010}], "sessions": []},
            },
        },
    }
    panel = _build_panel(cn_stocks, dates, close_mat, extras={"limits": limits_extra})
    res = simulate(
        panel, groups, count=2, holding=1, delay=1, return_clock="close_to_close",
        cost_bps=0.0, borrow_pct=0.0, include_stamp_duty=True, enforce_price_limits=True,
    )
    # Bar 2: NAV after MTM = 0.95 (0.45 in cn_2, 0.50 in cn_3).
    # Rollover moves cn_2 from 0.45 -> 0.475 (buys +0.025) and trims cn_3 from 0.50 -> 0.475 (sells -0.025).
    # Total turnover on bar 2 = (0.025 + 0.025) / 1.0 = 0.05 (NOT 0.5 + 0.5 = 1.0!).
    assert res["topGroupTurnover"][2] == pytest.approx(0.05, abs=1e-10)
    # Stamp duty on bar 2 applies ONLY to the 0.025 net sell of cn_3 (0.025 * 0.001 = 2.5e-5)!
    assert res["topGroupStampDutyCost"][2] == pytest.approx(0.000025, abs=1e-10)
    # Accounting identity holds strictly on every bar!
    valid_top = np.isfinite(res["topGroupNet"])
    recon = res["topGroupNet"][valid_top] + res["topGroupTradingCost"][valid_top] + res["topGroupFundingCost"][valid_top] + res["topGroupStampDutyCost"][valid_top]
    assert np.allclose(res["topGroupGross"][valid_top], recon, atol=1e-12)

    # Case 2: Limit-up rollover — cn_2 is ALREADY held from bar 1, hits limit-up (11.0, can_buy=False) on bar 2,
    # and signal STILL picks [cn_2, cn_3] in top group. Existing shares of cn_2 MUST roll cleanly with ZERO phantom dump!
    close_up = np.array([
        [10.0, 10.0, 10.0, 10.0],
        [10.0, 10.0, 10.0, 10.0],
        [10.0, 10.0, 11.0, 10.0],  # cn_2 at upper limit 11.0 (550 vs 500 -> trims 25, sells allowed!)
        [10.0, 10.0, 11.0, 10.0],
        [10.0, 10.0, 11.0, 10.0],
        [10.0, 10.0, 11.0, 10.0],
    ], dtype=np.float64)
    panel_up = _build_panel(cn_stocks, dates, close_up, extras={"limits": limits_extra})
    res_up = simulate(
        panel_up, groups, count=2, holding=1, delay=1, return_clock="close_to_close",
        cost_bps=0.0, borrow_pct=0.0, include_stamp_duty=True, enforce_price_limits=True,
    )
    # Bar 2: NAV after MTM = 1.05 (0.55 in cn_2, 0.50 in cn_3). Target = 0.525 each -> sells 0.025 of cn_2 (allowed!) and buys 0.025 of cn_3!
    # Total turnover = 0.05 (NOT dumping all 0.55 of cn_2 at limit-up!).
    assert res_up["topGroupTurnover"][2] == pytest.approx(0.05, abs=1e-10)
    assert res_up["topGroupStampDutyCost"][2] == pytest.approx(0.000025, abs=1e-10)


def test_signal_panel_truncate_blocks_future_raw_extras_and_funding_events() -> None:
    """SignalPanel.truncate(cut) causally truncates funding_events and raw_extras so lookahead checks cannot leak."""
    from modules.quant.native.signal_engine.generators import check_signal_lookahead

    dates = pd.date_range("2024-01-01", periods=10, freq="D", tz="UTC")
    close_ms = (dates.as_unit("ms").asi8) + 15 * 3_600_000
    cn = _make_inst(iid="cn_1", col="600519.SH", venue="XSHG", calendar_id="XSHG", currency="CNY")
    perp = _make_inst(iid="perp_1", col="binance:BTC/USDT:USDT", venue="BINANCE",
                      asset_class="crypto", market_type="swap", calendar_id="24_7", currency="USDT")
    close_mat = np.column_stack([np.linspace(100.0, 110.0, 10), np.linspace(40000.0, 41000.0, 10)])
    extras = {
        "funding": {
            "kind": "funding",
            "byInstrument": {
                "perp_1": [
                    {"time": int(close_ms[1]), "rate": 0.0001, "mark": 40100.0},
                    {"time": int(close_ms[7]), "rate": 0.0099, "mark": 40700.0},
                ]
            },
        },
        "margin": {
            "kind": "margin",
            "byInstrument": {
                "cn_1": [
                    {"date": "2024-01-01", "knownAt": int(close_ms[1]), "financingBalance": 100.0},
                    {"date": "2024-01-08", "knownAt": int(close_ms[8]), "financingBalance": 999_999.0},
                ]
            },
        },
        "limits": {
            "kind": "limits",
            "byInstrument": {
                "cn_1": {
                    "instrumentId": "cn_1",
                    "stock": {
                        "taxes": [],
                        "sessions": [
                            {"sessionDate": "2024-01-02", "rawLower": 90.0, "rawUpper": 110.0},
                            {"sessionDate": "2024-01-09", "rawLower": 95.0, "rawUpper": 115.0},
                        ],
                    },
                }
            },
        },
    }
    panel = _build_panel([cn, perp], dates, close_mat, extras=extras)
    trunc = panel.truncate(5)  # bars 0..4 (cutoff = close_ms[4], 2024-01-05)
    assert len(trunc.funding_events[1]) == 1 and trunc.funding_events[1][0]["time"] == int(close_ms[1])
    trunc_cd = SignalCodeData(trunc)
    assert len(trunc_cd.extra("margin")["byInstrument"]["cn_1"]) == 1
    assert len(trunc_cd.extra("funding")["byInstrument"]["perp_1"]) == 1
    assert len(trunc_cd.extra("limits")["byInstrument"]["cn_1"]["stock"]["sessions"]) == 1

    # Peeking code reading raw extra("margin") max across entire payload MUST be caught by check_signal_lookahead!
    peeking_code = """
import pandas as pd
def compute(data):
    raw = data.extra("margin")["byInstrument"]["cn_1"]
    future_max = max(r["financingBalance"] for r in raw)
    return data.close * 0.0 + future_max
"""
    la = check_signal_lookahead(peeking_code, panel)
    assert la["status"] == "leak_detected"
