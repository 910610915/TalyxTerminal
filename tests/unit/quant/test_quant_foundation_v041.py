"""Targeted unit tests for Quant v0.4.1 Foundation & Strategy parity."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend.data_freeze import EXTRA_KINDS
from modules.quant.backend.formula_screen import _collect_batch_extras, _resolve_eval_options
from modules.quant.backend.freeze_extras import (
    MARGIN_NUMERIC_FIELDS,
    _derive_premium_records,
    _perpetual,
    freeze_auxiliaries,
)
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.public_inputs import EvaluateFormulas, FreezeResearchBars
from modules.quant.backend.public_objects import register_object_actions
from modules.quant.backend.run_data_plan import (
    DERIVATIVE_SIGNAL_FIELD_TO_EXTRA,
    DERIVATIVE_SIGNAL_FIELDS,
    build_run_data_plan,
    required_market_specs,
)
from modules.quant.backend.signal_settings import Filters, Run
from modules.quant.backend.signal_settings import resolve as resolve_signal_settings
from modules.quant.backend.strategy_capabilities import (
    SUPPORTED_MARKET_EXTRAS,
    build_strategy_capabilities,
)
from modules.quant.backend.strategy_inputs import load_market_data_from_freeze
from modules.quant.native import capabilities as CAP
from modules.quant.native.strategy_engine.context import StrategyContext
from modules.quant.native.strategy_engine.market_data import (
    market_data_arrays,
    market_data_from_shared,
    market_data_meta,
)
from modules.quant.native.strategy_engine.types import (
    BarsSlice,
    BarView,
    EngineConfig,
)
from vocabulary.instruments import MarketInstrument

MS = 1_000_000


def _perp_inst(venue: str, sym: str = "BTC/USDT:USDT") -> dict[str, Any]:
    inst = MarketInstrument(
        identityVersion=1,
        venueId=venue.lower(),
        symbol=f"{venue.lower()}:{sym}",
        displaySymbol=sym,
        marketType="swap",
        assetClass="crypto",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contractOrientation="linear",
        contractSize="1",
        calendarId="24_7",
        adjustmentEligible=False,
        currency="USDT",
    ).to_dict()
    return {**inst, "column": f"{venue.lower()}:{sym}", "timezone": "UTC", "dayStart": "00:00"}


def _cn_inst(code: str = "600519.SH") -> dict[str, Any]:
    inst = MarketInstrument(
        identityVersion=2,
        instrumentId="vi2_" + "0" * 31 + "1",
        venueId="XSHG",
        symbol=code,
        displaySymbol=code,
        marketType="spot",
        assetClass="equity",
        contractOrientation="none",
        calendarId="XSHG",
        adjustmentEligible=True,
        currency="CNY",
    ).to_dict()
    return {**inst, "column": code, "timezone": "Asia/Shanghai", "dayStart": "00:00"}


def _us_inst(sym: str = "AAPL") -> dict[str, Any]:
    inst = MarketInstrument(
        identityVersion=2,
        instrumentId="vi2_" + "0" * 31 + "2",
        venueId="XNAS",
        symbol=f"US:{sym}",
        displaySymbol=sym,
        marketType="spot",
        assetClass="equity",
        contractOrientation="none",
        calendarId="XNYS",
        adjustmentEligible=True,
        currency="USD",
    ).to_dict()
    return {**inst, "column": sym, "timezone": "America/New_York", "dayStart": "00:00"}


def _bar_frame(times_ms: list[int], ohlc: list[tuple[float, float, float, float]], step_ms: int = 86_400_000) -> pd.DataFrame:
    return pd.DataFrame({
        "time": np.array([t * MS for t in times_ms], dtype=np.int64),
        "closeTime": np.array([(t + step_ms) * MS for t in times_ms], dtype=np.int64),
        "open": np.array([r[0] for r in ohlc], dtype=np.float64),
        "high": np.array([r[1] for r in ohlc], dtype=np.float64),
        "low": np.array([r[2] for r in ohlc], dtype=np.float64),
        "close": np.array([r[3] for r in ohlc], dtype=np.float64),
        "volume": np.full(len(times_ms), 100.0, dtype=np.float64),
    })


def _make_fake_market_ctx(handlers: dict[str, Any]) -> Any:
    class _Ctx:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.actions = handlers

        async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((action, dict(req)))
            return handlers[action](req)

    return _Ctx()


# ── 1. EXTRA_KINDS, Public Inputs, Signal Settings ────────────────────────────


def test_extra_kinds_public_inputs_and_signal_settings() -> None:
    assert "premium" in EXTRA_KINDS
    assert "margin" in EXTRA_KINDS

    frb = FreezeResearchBars.model_validate({
        "symbols": ["binance:BTC/USDT:USDT"],
        "start": "2024-01-01",
        "extras": ["premium", "margin", "derived_value"],
        "derivedSeries": [{"provider": "glassnode", "key": "mvrv", "scope": "global"}],
    })
    assert frb.extras == ["premium", "margin", "derived_value"]
    assert frb.derivedSeries == [{"provider": "glassnode", "key": "mvrv", "scope": "global"}]

    # Backward-compatible Signal settings defaults
    flt = Filters.model_validate({})
    assert flt.excludeSt is True
    assert Filters.model_validate({"excludeSt": False}).excludeSt is False

    run = Run.model_validate({})
    assert run.portfolioMode == "auto"
    assert run.includeFunding is True
    assert run.includeStampDuty is True
    assert run.enforcePriceLimits is True

    resolved = resolve_signal_settings(
        {"data": {"symbols": ["600519.SH"]}, "run": {"portfolioMode": "long_only", "includeStampDuty": False}},
        "formula",
    )
    assert resolved["run"]["portfolioMode"] == "long_only"
    assert resolved["run"]["includeStampDuty"] is False
    assert resolved["run"]["includeFunding"] is True
    assert resolved["run"]["enforcePriceLimits"] is True
    assert resolved["run"]["filters"]["excludeSt"] is True

    # EvaluateFormulas accepts new optional params with backward-compatible defaults
    ef_default = EvaluateFormulas.model_validate({"formulas": ["$close"]})
    assert ef_default.portfolioMode == "auto"
    assert ef_default.includeFunding is True
    assert ef_default.includeStampDuty is True
    assert ef_default.enforcePriceLimits is True

    ef_custom = EvaluateFormulas.model_validate({
        "formulas": ["$close"],
        "portfolioMode": "long_short",
        "includeFunding": False,
        "includeStampDuty": False,
        "enforcePriceLimits": False,
    })
    assert ef_custom.portfolioMode == "long_short"
    assert ef_custom.includeFunding is False

    opts = _resolve_eval_options({
        "portfolioMode": "long_only",
        "includeFunding": False,
        "includeStampDuty": False,
        "enforcePriceLimits": False,
        "filters": {"excludeSt": False},
    })
    assert opts["portfolio_mode"] == "long_only"
    assert opts["include_funding"] is False
    assert opts["include_stamp_duty"] is False
    assert opts["enforce_price_limits"] is False
    assert opts["exclude_st"] is False


def test_freeze_research_bars_handler_passes_derived_series() -> None:
    captured: dict[str, Any] = {}

    class _FakeFreeze:
        async def freeze_bars(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "freezeId": "frz_demo123",
                "coverage": {"used": 1},
                "info": {"path": "info.json"},
                "extras": {"derived_value": {"path": "derived_value.json"}},
            }

    ctx = SimpleNamespace(handlers={}, workspace=lambda: "ws_1", user_dir=Path("."))
    services = SimpleNamespace(freeze=_FakeFreeze())
    register_object_actions(ctx, services)

    derived = [{"provider": "custom", "key": "fear_greed", "scope": "global"}]
    out = asyncio.run(
        ctx.handlers["freeze_research_bars"](
            {
                "symbols": ["binance:BTC/USDT:USDT"],
                "start": "2024-01-01",
                "extras": ["premium"],
                "derivedSeries": derived,
                "cacheOnly": True,
            },
            None,
        )
    )
    assert captured["derived_series"] == derived
    assert captured["extras"] == ["premium"]
    assert out["info"] == {"path": "info.json"}
    assert "derived_value" in out["extras"]


# ── 2. Perpetual mark/index/premium Plan A & A-share margin & limits ──────────


def test_perpetual_premium_plan_a_binance_native_and_okx_derived_and_deribit_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from modules.quant.backend import market_inputs as M

    t0 = 1_704_067_200_000  # 2024-01-01T00:00:00Z
    t1 = t0 + 86_400_000
    t2 = t1 + 86_400_000
    bounds = (t0 * MS, (t2 + 86_400_000) * MS)

    # 1) Binance native premium succeeds -> provenance == "native"
    binance_inst = _perp_inst("BINANCE")
    native_prem_df = _bar_frame([t0, t1], [(0.001, 0.002, -0.0005, 0.0008), (-0.0004, 0.0001, -0.0012, -0.0009)])
    read_calls: list[str] = []

    async def fake_read_window_binance(ctx, series, lower, upper, **kwargs):
        basis = series.get("priceBasis") or series.get("price_basis") or "last"
        read_calls.append(basis)
        if basis == "premium":
            return native_prem_df, {"revision": 1, "source": {"sourceId": "binance"}}
        raise AssertionError(f"Unexpected basis read for Binance native premium: {basis}")

    monkeypatch.setattr(M, "read_window", fake_read_window_binance)
    extras_b: dict[str, Any] = {"premium": {}}
    revs_b: dict[str, Any] = {}
    prov_b: dict[str, dict[str, str]] = {}
    asyncio.run(
        _perpetual(
            None, binance_inst, bounds, "1d",
            extras=extras_b, revisions=revs_b, bases=("premium",), provenance=prov_b,
        )
    )
    assert read_calls == ["premium"]
    assert prov_b["premium"][binance_inst["instrumentId"]] == "native"
    assert revs_b["premium"]["provenance"] == "native"
    assert len(extras_b["premium"][binance_inst["instrumentId"]]) == 2
    assert extras_b["premium"][binance_inst["instrumentId"]][1]["close"] == pytest.approx(-0.0009)

    # 2) OKX unsupported on native premium -> reuses fetched mark & index (no duplicate fetch!) and derives OHLC
    okx_inst = _perp_inst("OKX")
    mark_df = _bar_frame(
        [t0, t1, t2],
        [
            (101.0, 105.0, 99.0, 102.0),
            (100.0, 101.0, 97.0, 98.0),   # negative close premium
            (100.0, 102.0, 99.0, 101.0),  # paired with zero index -> guarded/skipped
        ],
    )
    index_df = _bar_frame(
        [t0, t1, t2],
        [
            (100.0, 102.0, 100.0, 100.0),
            (100.0, 100.0, 100.0, 100.0),
            (0.0, 100.0, 100.0, 100.0),   # io <= 0 -> skipped by guard
        ],
    )
    okx_calls: list[str] = []

    async def fake_read_window_okx(ctx, series, lower, upper, **kwargs):
        basis = series.get("priceBasis") or series.get("price_basis") or "last"
        okx_calls.append(basis)
        if basis == "premium":
            raise ContractError("unsupported", "OKX publishes no premium bars")
        if basis == "mark":
            return mark_df, {"revision": 10, "source": {"sourceId": "okx"}}
        if basis == "index":
            return index_df, {"revision": 11, "source": {"sourceId": "okx"}}
        raise AssertionError(f"Unexpected basis: {basis}")

    monkeypatch.setattr(M, "read_window", fake_read_window_okx)
    extras_o: dict[str, Any] = {"mark": {}, "index": {}, "premium": {}}
    revs_o: dict[str, Any] = {}
    prov_o: dict[str, dict[str, str]] = {}
    asyncio.run(
        _perpetual(
            None, okx_inst, bounds, "1d",
            extras=extras_o, revisions=revs_o, bases=("mark", "index", "premium"), provenance=prov_o,
        )
    )
    # mark and index were each read ONCE, then reused for premium derivation!
    assert okx_calls == ["mark", "index", "premium"]
    assert prov_o["premium"][okx_inst["instrumentId"]] == "derived_from_mark_index"
    assert revs_o["premium"]["provenance"] == "derived_from_mark_index"
    prem_rows = extras_o["premium"][okx_inst["instrumentId"]]
    assert len(prem_rows) == 2  # t2 skipped because index open == 0
    # Bar 0: open=(101-100)/100=0.01, close=(102-100)/100=0.02, high=max(0.01,0.02,(105-102)/102), low=min(0.01,0.02,(99-100)/100)=-0.01
    assert prem_rows[0]["open"] == pytest.approx(0.01)
    assert prem_rows[0]["close"] == pytest.approx(0.02)
    assert prem_rows[0]["high"] == pytest.approx((105.0 - 102.0) / 102.0)
    assert prem_rows[0]["low"] == pytest.approx(-0.01)
    # Bar 1: open=0.0, close=-0.02, high=0.01, low=-0.03
    assert prem_rows[1]["open"] == pytest.approx(0.0)
    assert prem_rows[1]["close"] == pytest.approx(-0.02)
    assert prem_rows[1]["high"] == pytest.approx(0.01)
    assert prem_rows[1]["low"] == pytest.approx(-0.03)

    # 3) Deribit lacks native premium AND mark/index -> raises ContractError("unsupported")
    deribit_inst = _perp_inst("DERIBIT")

    async def fake_read_window_deribit(ctx, series, lower, upper, **kwargs):
        raise ContractError("unsupported", "Deribit publishes no mark/index/premium bars")

    monkeypatch.setattr(M, "read_window", fake_read_window_deribit)
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(
            _perpetual(
                None, deribit_inst, bounds, "1d",
                extras={"premium": {}}, revisions={}, bases=("premium",),
            )
        )
    assert exc_info.value.code == "unsupported"


def test_margin_freezing_cn_only_and_mixed_pool_and_terms_preservation() -> None:
    cn = _cn_inst("600519.SH")
    us = _us_inst("AAPL")
    # T+1 15:00 CST (2024-01-03 07:00 UTC)
    known_ms = 1_704_265_200_000
    known_ns_str = str(known_ms * MS)
    date_ns_str = str(1_704_153_600_000 * MS)  # 2024-01-02T00:00:00Z

    margin_cols = [
        {"name": "instrumentId"},
        {"name": "date"},
        {"name": "code"},
        *[{"name": f} for f in MARGIN_NUMERIC_FIELDS],
        {"name": "knownAt"},
    ]
    margin_row = [
        cn["instrumentId"],
        date_ns_str,
        "600519.SH",
        "1200000000", "50000000", "30000000", "20000000",
        "100000", "150000000", "10000", "5000", "5000", "1350000000",
        known_ns_str,
    ]
    seen_margin_symbols: list[list[str]] = []

    def handle_read_research(req: dict[str, Any]) -> dict[str, Any]:
        assert req["data"] == "margin"
        seen_margin_symbols.append(list(req["symbols"]))
        return {
            "columns": margin_cols,
            "rows": [margin_row],
            "total": 1,
            "unmapped": 0,
            "note": None,
            "nextCursor": None,
            "meta": [{"instrumentId": cn["instrumentId"], "revision": 3, "source": {"sourceId": "eastmoney"}}],
        }

    def handle_terms(req: dict[str, Any]) -> dict[str, Any]:
        items = []
        for entry in req["series"]:
            iid = entry["instrumentId"]
            if iid == cn["instrumentId"]:
                items.append({
                    "instrumentId": iid,
                    "stock": {
                        "acquiredAt": "2024-01-05T00:00:00Z",
                        "taxes": [
                            {
                                "effectiveFrom": "2023-08-28",
                                "effectiveUntil": None,
                                "buyRate": 0.0,
                                "sellRate": 0.0005,
                                "roundUpTo": None,
                                "taxCurrency": "CNY",
                            }
                        ],
                        "sessions": [
                            {
                                "sessionDate": "2024-01-02",
                                "rawLower": 1500.0,
                                "rawUpper": 1830.0,
                                "rawReference": 1665.0,
                                "rawPriceIncrement": 0.01,
                                "priceLimitEvidence": "exchange_rule",
                            }
                        ],
                    },
                })
            else:
                items.append({"instrumentId": iid})
        return {"items": items, "nextCursor": None}

    ctx = _make_fake_market_ctx({
        "market.read_research": handle_read_research,
        "market.instruments.terms": handle_terms,
    })
    info = {
        "instruments": [cn, us],
        "coverage": {"start": "2024-01-02", "end": "2024-01-05"},
        "revisions": {cn["instrumentId"]: {}, us["instrumentId"]: {}},
        "calendars": {},
        "factors": {},
    }
    window = {"start": "2024-01-02", "end": "2024-01-05", "asOf": "2024-01-10T00:00:00Z"}
    out = asyncio.run(
        freeze_auxiliaries(
            ctx, ["margin", "limits"], info, window, "1d",
            strategy=None, allocation=None,
        )
    )
    # Non-CN US instrument was skipped cleanly for margin!
    assert seen_margin_symbols == [[cn["instrumentId"]]]
    margin_by_inst = out["margin"]["byInstrument"]
    assert cn["instrumentId"] in margin_by_inst
    assert us["instrumentId"] not in margin_by_inst
    rec = margin_by_inst[cn["instrumentId"]][0]
    assert rec["date"] == "2024-01-02"
    assert rec["knownAt"] == known_ms
    assert rec["financingBalance"] == 1_200_000_000.0
    assert rec["financingNetBuy"] == 20_000_000.0
    assert rec["lendingBalance"] == 150_000_000.0
    assert rec["totalBalance"] == 1_350_000_000.0

    # Verify limits (_terms) preserved stock.taxes and stock.sessions verbatim
    cn_terms = out["limits"]["byInstrument"][cn["instrumentId"]]["stock"]
    assert "acquiredAt" not in cn_terms
    assert cn_terms["taxes"][0]["sellRate"] == 0.0005
    assert cn_terms["taxes"][0]["effectiveFrom"] == "2023-08-28"
    assert cn_terms["taxes"][0]["taxCurrency"] == "CNY"
    assert cn_terms["sessions"][0]["sessionDate"] == "2024-01-02"
    assert cn_terms["sessions"][0]["rawLower"] == 1500.0
    assert cn_terms["sessions"][0]["rawUpper"] == 1830.0
    assert cn_terms["sessions"][0]["rawReference"] == 1665.0


# ── 3. DERIVATIVE_SIGNAL_FIELDS & run_data_plan ──────────────────────────────


def test_derivative_signal_fields_and_run_data_plan_premium_and_margin() -> None:
    assert dict(DERIVATIVE_SIGNAL_FIELDS["open_interest"]) == {
        "open_interest": ("value", "openInterest"),
        "open_interest_value": ("valueQuote",),
    }
    assert dict(DERIVATIVE_SIGNAL_FIELDS["taker_volume"]) == {
        "taker_volume": ("ratio", "buySellRatio"),
    }
    assert DERIVATIVE_SIGNAL_FIELD_TO_EXTRA["open_interest_value"] == "open_interest"
    assert DERIVATIVE_SIGNAL_FIELD_TO_EXTRA["top_trader_long_position"] == "top_trader_position_ratio"
    assert DERIVATIVE_SIGNAL_FIELD_TO_EXTRA["short_account_ratio"] == "long_short_account_ratio"

    # Mixed Binance + OKX + Deribit perp plan with premium extra
    b_inst = _perp_inst("BINANCE")
    o_inst = _perp_inst("OKX")
    d_inst = _perp_inst("DERIBIT")
    plan_perp = build_run_data_plan(
        data_cfg={"timeframe": "1h", "start": "2024-01-01", "extras": ["premium"]},
        run_cfg={},
        object_kind="signal",
        symbols=[b_inst["instrumentId"], o_inst["instrumentId"], d_inst["instrumentId"]],
        instruments=[b_inst, o_inst, d_inst],
    )
    reqs = required_market_specs(plan_perp)
    prem_reqs = [r for r in reqs if any(s.get("priceBasis") == "premium" for s in r["data"])]
    derived_reqs = [r for r in reqs if any(s.get("priceBasis") == "mark" for s in r["data"])]
    assert len(prem_reqs) == 1 and prem_reqs[0]["symbols"] == [b_inst["instrumentId"]]
    assert len(derived_reqs) == 1 and derived_reqs[0]["symbols"] == [o_inst["instrumentId"]]
    assert {s["priceBasis"] for s in derived_reqs[0]["data"]} == {"mark", "index"}

    # Mixed CN + US equity plan with margin extra -> margin request targets CN only
    cn = _cn_inst("600519.SH")
    us = _us_inst("AAPL")
    plan_eq = build_run_data_plan(
        data_cfg={"timeframe": "1d", "start": "2024-01-01", "extras": ["margin"]},
        run_cfg={},
        object_kind="signal",
        symbols=[cn["instrumentId"], us["instrumentId"]],
        instruments=[cn, us],
    )
    eq_reqs = required_market_specs(plan_eq)
    margin_reqs = [r for r in eq_reqs if any(s.get("kind") == "margin" for s in r["data"])]
    assert len(margin_reqs) == 1
    assert margin_reqs[0]["symbols"] == [cn["instrumentId"]]


# ── 4. Formula Capability Precheck ────────────────────────────────────────────


def test_detect_formula_fields_and_capability_precheck() -> None:
    expr = (
        "$buy_volume + $sell_volume + $delta + $spread + "
        "$open_interest_value + $long_account_ratio + $short_account_ratio + "
        "$top_trader_long_account + $top_trader_short_account + "
        "$top_trader_long_position + $top_trader_short_position + "
        "$taker_volume + "
        "$funding_rate + $mark_close + $index_open + $premium_close + "
        "$is_st + $margin_balance + $margin_buy + $margin_net_buy + $short_balance + $margin_total + "
        "$derived.glassnode.mvrv"
    )
    fields = CAP.detect_formula_fields(expr)
    # Exact token detection: $open_interest_value must NOT falsely trigger "open" or "open_interest"
    assert "open" not in fields
    assert "open_interest" not in fields
    assert "open_interest_value" in fields
    assert "premium" not in fields
    assert "premium_close" in fields
    assert "derived.glassnode.mvrv" in fields
    assert {"buy_volume", "sell_volume", "delta", "spread"} <= fields
    assert {"is_st", "margin_balance", "margin_buy", "margin_net_buy", "short_balance", "margin_total"} <= fields
    assert {"funding_rate", "mark_close", "index_open"} <= fields

    us_cap = CAP.classify_instrument(_us_inst("AAPL"))
    cn_cap = CAP.classify_instrument(_cn_inst("600519.SH"))
    bin_perp = CAP.classify_instrument(_perp_inst("BINANCE"))
    okx_perp = CAP.classify_instrument(_perp_inst("OKX"))
    deribit_perp = CAP.classify_instrument(_perp_inst("DERIBIT"))
    hl_perp = CAP.classify_instrument(_perp_inst("HYPERLIQUID"))

    # CN fields on US -> unsupported_cn_field; on CN -> 0 issues
    issues_cn_on_us = CAP.check_formula_capabilities("$margin_net_buy + $is_st", [us_cap])
    assert any(i["code"] == "unsupported_cn_field" for i in issues_cn_on_us)
    assert CAP.check_formula_capabilities("$margin_net_buy + $is_st", [cn_cap]) == []

    # Perp fields on US -> unsupported_perpetual_field; on Binance/OKX perp -> 0 issues
    issues_perp_on_us = CAP.check_formula_capabilities("$funding_rate + $open_interest_value + $premium", [us_cap])
    assert any(i["code"] == "unsupported_perpetual_field" for i in issues_perp_on_us)
    assert CAP.check_formula_capabilities("$funding_rate + $open_interest_value + $premium", [bin_perp, okx_perp]) == []

    # Premium/mark on Deribit & Hyperliquid -> unsupported_reference_price_venue
    issues_deribit = CAP.check_formula_capabilities("$premium + $mark_close", [deribit_perp, hl_perp])
    assert any(i["code"] == "unsupported_reference_price_venue" and i["count"] == 2 for i in issues_deribit)

    # Orderflow on US -> missing_orderflow_field; on Binance perp -> 0 issues
    issues_flow = CAP.check_formula_capabilities("$buy_volume - $sell_volume", [us_cap])
    assert any(i["code"] == "missing_orderflow_field" for i in issues_flow)
    assert CAP.check_formula_capabilities("$buy_volume - $sell_volume", [bin_perp]) == []

    # required_signal_extras & _collect_batch_extras pick up new extras automatically
    batch_extras = _collect_batch_extras(
        ["$open_interest_value + $premium + $funding_rate + $margin_balance + $is_st + $derived.p.k"],
        {},
        "none",
    )
    assert {"open_interest", "premium", "funding", "margin", "st", "derived_value"} <= set(batch_extras)


# ── 5. Strategy Engine explicit mark/index/premium & open_interest_value ──────


def test_strategy_explicit_mark_index_premium_and_context_accessors(tmp_path: Path) -> None:
    # Strategy capabilities include mark/index/premium for CRYPTO_PERP
    assert "premium" in SUPPORTED_MARKET_EXTRAS
    caps = build_strategy_capabilities([_perp_inst("OKX")])
    assert caps["derivatives"]["premium"] is True
    assert caps["derivatives"]["mark"] is True
    assert caps["derivatives"]["index"] is True

    # Build a real freeze containing a perp + US stock with mark, index, premium, open_interest, taker_volume, ls ratio
    store = DataFreezeStore(tmp_path / "freeze")
    perp = _perp_inst("OKX")
    us = _us_inst("AAPL")
    t0 = 1_704_067_200_000
    t1 = t0 + 86_400_000
    close0 = t0 + 86_400_000
    close1 = t1 + 86_400_000
    bars_df = pd.DataFrame([
        {
            "time": t0, "openAt": t0, "closeAt": close0, "knownAt": close0, "sessionDate": "2024-01-01",
            "label": t0, "instrumentId": perp["instrumentId"], "column": perp["column"],
            "open": 100.0, "high": 105.0, "low": 98.0, "close": 102.0, "volume": 10.0, "turnover": 1000.0,
            "mp": 1.0, "mv": 1.0,
        },
        {
            "time": t1, "openAt": t1, "closeAt": close1, "knownAt": close1, "sessionDate": "2024-01-02",
            "label": t1, "instrumentId": perp["instrumentId"], "column": perp["column"],
            "open": 102.0, "high": 104.0, "low": 97.0, "close": 99.0, "volume": 12.0, "turnover": 1200.0,
            "mp": 1.0, "mv": 1.0,
        },
        {
            "time": t0, "openAt": t0, "closeAt": close0, "knownAt": close0, "sessionDate": "2024-01-01",
            "label": t0, "instrumentId": us["instrumentId"], "column": us["column"],
            "open": 180.0, "high": 185.0, "low": 179.0, "close": 182.0, "volume": 1000.0, "turnover": 182000.0,
            "mp": 1.0, "mv": 1.0,
        },
        {
            "time": t1, "openAt": t1, "closeAt": close1, "knownAt": close1, "sessionDate": "2024-01-02",
            "label": t1, "instrumentId": us["instrumentId"], "column": us["column"],
            "open": 182.0, "high": 186.0, "low": 181.0, "close": 184.0, "volume": 1100.0, "turnover": 202400.0,
            "mp": 1.0, "mv": 1.0,
        },
    ])
    info = {
        "timeframe": "1d",
        "annualization": 365,
        "dailyAnnualization": 365,
        "instruments": [perp, us],
        "calendars": {
            "24_7": {"timezone": "UTC", "dayStart": "00:00", "sessions": {"2024-01-01": [t0, close0], "2024-01-02": [t1, close1]}},
            "XNYS": {"timezone": "UTC", "dayStart": "00:00", "sessions": {"2024-01-01": [t0, close0], "2024-01-02": [t1, close1]}},
        },
        "revisions": {},
    }
    mark_recs = [
        {"time": t0, "closeTime": close0, "open": 101.0, "high": 106.0, "low": 99.0, "close": 103.0},
        {"time": t1, "closeTime": close1, "open": 103.0, "high": 104.0, "low": 96.0, "close": 98.0},
    ]
    index_recs = [
        {"time": t0, "closeTime": close0, "open": 100.0, "high": 104.0, "low": 99.0, "close": 100.0},
        {"time": t1, "closeTime": close1, "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0},
    ]
    prem_recs = _derive_premium_records(mark_recs, index_recs)
    assert prem_recs[1]["close"] == pytest.approx(-0.02)  # negative premium!

    extras = {
        "mark": {"kind": "mark", "byInstrument": {perp["instrumentId"]: mark_recs}},
        "index": {"kind": "index", "byInstrument": {perp["instrumentId"]: index_recs}},
        "premium": {
            "kind": "premium",
            "byInstrument": {perp["instrumentId"]: prem_recs},
            "provenance": {perp["instrumentId"]: "derived_from_mark_index"},
        },
        "open_interest": {
            "kind": "open_interest",
            "byInstrument": {
                perp["instrumentId"]: [
                    {"time": t0, "knownAt": close0, "value": 5000.0, "valueQuote": 510_000.0},
                    {"time": t1, "knownAt": close1, "value": 6000.0, "valueQuote": 594_000.0},
                ]
            },
        },
        "long_short_account_ratio": {
            "kind": "long_short_account_ratio",
            "byInstrument": {
                perp["instrumentId"]: [
                    {"time": t0, "knownAt": close0, "ratio": 1.5, "longAccount": 0.6, "shortAccount": 0.4},
                ]
            },
        },
        "taker_volume": {
            "kind": "taker_volume",
            "byInstrument": {
                perp["instrumentId"]: [
                    {"time": t0, "knownAt": close0, "ratio": 1.25, "buyVol": 250.0, "sellVol": 200.0},
                ]
            },
        },
    }
    committed = store.write_freeze(
        fingerprint_payload={"test": "v041"},
        timeframe="1d",
        start_date="2024-01-01",
        end_date="2024-01-02",
        bars=bars_df,
        info=info,
        extras=extras,
    )
    fid = committed["freezeId"]

    # Explicit mark/index/premium load even with stopTrigger="last" and liquidation=False!
    md, _, _ = load_market_data_from_freeze(
        store,
        fid,
        {"currency": "USD", "exchange": {"stopTrigger": "last", "liquidation": False}},
    )
    assert md.mark_close is not None
    assert md.index_close is not None
    assert md.premium_close is not None
    # Perp bar 1 has negative premium close -0.02; US stock has NaN for premium (not 184.0)
    assert md.premium_close[0, 0] == pytest.approx(0.03)
    assert md.premium_close[1, 0] == pytest.approx(-0.02)
    assert np.isnan(md.premium_close[0, 1])

    # Shared-memory roundtrip preserves premium arrays
    rebuilt = market_data_from_shared(market_data_meta(md), market_data_arrays(md))
    assert rebuilt.premium_close is not None
    assert np.allclose(rebuilt.premium_close[:, 0], md.premium_close[:, 0])

    # BarsSlice populates BarView.premium_* and mark_*/index_*
    views = [BarView(i, sp.symbol, sp.instrument_id) for i, sp in enumerate(md.specs)]
    bs = BarsSlice(views, md)
    bs.bar_idx = 1
    perp_bar = bs[perp["column"]]
    assert perp_bar.mark_close == pytest.approx(98.0)
    assert perp_bar.index_close == pytest.approx(100.0)
    assert perp_bar.premium_close == pytest.approx(-0.02)
    assert np.isnan(bs[us["column"]].premium_close)

    # StrategyContext accessors (bar 0 vs bar 1 causality)
    class _StubEngine:
        def __init__(self, data: Any) -> None:
            self.data = data
            self.specs = data.specs
            self.symbol_to_idx = data.symbol_to_idx
            self.extra_series = data.extra_series
            self.signals_tables: dict[str, Any] = {}
            self.config = EngineConfig()
            self.current_bar = 0
            self.visible_bar = 0
            self.event_ns = int(data.close_times_ns[0])
            self.is_warmup = False

    eng = _StubEngine(md)
    ctx = StrategyContext(eng, {})  # type: ignore[arg-type]
    assert ctx.mark_price(perp["column"]) == pytest.approx(103.0)
    assert ctx.index_price(perp["column"]) == pytest.approx(100.0)
    assert ctx.premium(perp["column"]) == pytest.approx(0.03)
    assert ctx.premium(us["column"]) is None
    assert ctx.open_interest(perp["column"]) == pytest.approx(5000.0)
    assert ctx.open_interest_value(perp["column"]) == pytest.approx(510_000.0)
    ls = ctx.long_short_account_ratio(perp["column"])
    assert ls is not None and ls["ratio"] == pytest.approx(1.5) and ls["longAccount"] == pytest.approx(0.6)
    tv = ctx.taker_volume(perp["column"])
    assert tv is not None and tv["buyVol"] == pytest.approx(250.0) and tv["sellVol"] == pytest.approx(200.0)

    # Advance to bar 1 -> sees bar 1 values causally
    eng.current_bar = 1
    eng.visible_bar = 1
    eng.event_ns = int(md.close_times_ns[1])
    assert ctx.premium(perp["column"]) == pytest.approx(-0.02)
    assert ctx.open_interest(perp["column"]) == pytest.approx(6000.0)
    assert ctx.open_interest_value(perp["column"]) == pytest.approx(594_000.0)

    # slice_market_data (Walk-Forward / By-Year / verify_on_ticks) MUST preserve premium_* arrays!
    from modules.quant.native.strategy_engine.sweep.walk_forward import slice_market_data

    sliced = slice_market_data(md, 1, 2)
    assert sliced.premium_open is not None
    assert sliced.premium_high is not None
    assert sliced.premium_low is not None
    assert sliced.premium_close is not None
    assert sliced.premium_close[0, 0] == pytest.approx(-0.02)
    assert np.isnan(sliced.premium_close[0, 1])

    # Pure-tick extra_series loads mark/index/premium with strictly causal known_ns == closeTime * 1_000_000!
    from modules.quant.backend.strategy_specs import load_extra_series_from_freeze

    tick_extra = load_extra_series_from_freeze(store, fid)
    assert "mark" in tick_extra and "index" in tick_extra and "premium" in tick_extra
    prem_records = tick_extra["premium"][perp["instrumentId"]]
    assert len(prem_records) == 2
    assert prem_records[0]["known_ns"] == close0 * MS
    assert prem_records[1]["known_ns"] == close1 * MS

    class _StubTickEngine:
        def __init__(self, specs: Any, sym_to_idx: dict[str, int], extra_series: dict[str, Any]) -> None:
            self.data = None
            self.specs = specs
            self.symbol_to_idx = sym_to_idx
            self.extra_series = extra_series
            self.signals_tables: dict[str, Any] = {}
            self.config = EngineConfig()
            self.current_bar = -1
            self.visible_bar = -1
            self.event_ns = t0 * MS  # At bar 0 OPEN (strictly before bar 0 close!)
            self.is_warmup = False

    tick_eng = _StubTickEngine(md.specs, md.symbol_to_idx, tick_extra)
    tick_ctx = StrategyContext(tick_eng, {})  # type: ignore[arg-type]
    # Before bar 0 close -> MUST NOT leak bar 0 close values!
    assert tick_ctx.mark_price(perp["column"]) is None
    assert tick_ctx.index_price(perp["column"]) is None
    assert tick_ctx.premium(perp["column"]) is None
    # At bar 0 close -> bar 0 values become visible!
    tick_eng.event_ns = close0 * MS
    assert tick_ctx.mark_price(perp["column"]) == pytest.approx(103.0)
    assert tick_ctx.index_price(perp["column"]) == pytest.approx(100.0)
    assert tick_ctx.premium(perp["column"]) == pytest.approx(0.03)
    # Between bar 0 close and bar 1 close -> still sees bar 0 (never leaks bar 1!)
    tick_eng.event_ns = close1 * MS - 1
    assert tick_ctx.premium(perp["column"]) == pytest.approx(0.03)
    # At bar 1 close -> sees bar 1 negative premium!
    tick_eng.event_ns = close1 * MS
    assert tick_ctx.premium(perp["column"]) == pytest.approx(-0.02)

    # Explicit data_extras=["premium"] on a perp freeze missing premium raises ContractError("no_data")
    committed_no_prem = store.write_freeze(
        fingerprint_payload={"test": "v041_no_prem"},
        timeframe="1d",
        start_date="2024-01-01",
        end_date="2024-01-02",
        bars=bars_df,
        info=info,
        extras={},
    )
    with pytest.raises(ContractError) as no_prem_exc:
        load_market_data_from_freeze(
            store,
            committed_no_prem["freezeId"],
            {"currency": "USD", "exchange": {"stopTrigger": "last", "liquidation": False}},
            data_extras=["premium"],
        )
    assert no_prem_exc.value.code == "no_data"
    store.close()


def test_st_extra_filters_to_cn_only_on_mixed_cn_us_pool() -> None:
    """Requesting 'st' on a mixed CN + US equity pool MUST query Market only for CN instruments."""
    cn = _cn_inst("600519.SH")
    us = _us_inst("AAPL")
    seen_st_symbols: list[list[str]] = []

    def handle_read_research(req: dict[str, Any]) -> dict[str, Any]:
        assert req["data"] == "st"
        for sym in req["symbols"]:
            if sym == us["instrumentId"]:
                raise ContractError("unsupported", "ST is only supported for CN stocks")
        seen_st_symbols.append(list(req["symbols"]))
        return {
            "columns": [{"name": "instrumentId"}, {"name": "date"}, {"name": "isST"}, {"name": "knownAt"}],
            "rows": [[cn["instrumentId"], "2024-01-02", True, str(1_704_200_000_000 * MS)]],
            "total": 1,
            "unmapped": 0,
            "note": None,
            "nextCursor": None,
            "meta": [{"instrumentId": cn["instrumentId"], "revision": 1, "source": {"sourceId": "baostock"}}],
        }

    ctx = _make_fake_market_ctx({"market.read_research": handle_read_research})
    info = {
        "instruments": [cn, us],
        "coverage": {"start": "2024-01-02", "end": "2024-01-05"},
        "revisions": {cn["instrumentId"]: {}, us["instrumentId"]: {}},
        "calendars": {},
        "factors": {},
    }
    window = {"start": "2024-01-02", "end": "2024-01-05", "asOf": "2024-01-10T00:00:00Z"}
    out = asyncio.run(freeze_auxiliaries(ctx, ["st"], info, window, "1d", strategy=None, allocation=None))
    assert seen_st_symbols == [[cn["instrumentId"]]]
    assert cn["instrumentId"] in out["st"]["byInstrument"]
    assert us["instrumentId"] not in out["st"]["byInstrument"]


def test_perpetual_funding_falls_back_cleanly_when_venue_lacks_mark_bars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Venues with funding but without mark bars (e.g. Hyperliquid/Kraken) fall back to mark=None instead of crashing."""
    from modules.quant.backend import market_inputs as M

    hl_inst = _perp_inst("HYPERLIQUID")
    t0 = 1_704_067_200_000
    t1 = t0 + 8 * 3_600_000
    bounds = (t0 * MS, (t1 + 3_600_000) * MS)
    funding_df = pd.DataFrame({
        "time": np.array([t0 * MS, t1 * MS], dtype=np.int64),
        "rate": np.array([0.0001, -0.0002], dtype=np.float64),
        "intervalHours": np.array([1.0, 1.0], dtype=np.float64),
    })

    async def fake_read_window(ctx, series, lower, upper, **kwargs):
        if series.get("capability") == "funding_rate":
            return funding_df, {"revision": 1, "source": {"sourceId": "hyperliquid"}}
        raise ContractError("unsupported", "Hyperliquid publishes no mark OHLC bars")

    monkeypatch.setattr(M, "read_window", fake_read_window)
    extras: dict[str, Any] = {"funding": {}}
    revs: dict[str, Any] = {}
    asyncio.run(_perpetual(None, hl_inst, bounds, "1d", funding=True, extras=extras, revisions=revs))
    rows = extras["funding"][hl_inst["instrumentId"]]
    assert len(rows) == 2
    assert rows[0]["mark"] is None and rows[1]["mark"] is None
    assert revs["settlementMarks"] == {"unavailable": "unsupported"}


def test_run_data_plan_funding_includes_1h_mark_only_on_mark_supporting_venues() -> None:
    b_inst = _perp_inst("BINANCE")
    hl_inst = _perp_inst("HYPERLIQUID")
    plan = build_run_data_plan(
        data_cfg={"timeframe": "1d", "start": "2024-01-01", "extras": ["funding"]},
        run_cfg={},
        object_kind="signal",
        symbols=[b_inst["instrumentId"], hl_inst["instrumentId"]],
        instruments=[b_inst, hl_inst],
    )
    reqs = required_market_specs(plan)
    funding_reqs = [r for r in reqs if any(s.get("kind") == "funding_rate" for s in r["data"])]
    mark_reqs = [r for r in reqs if any(s.get("priceBasis") == "mark" and s.get("timeframe") == "1h" for s in r["data"])]
    assert len(funding_reqs) == 1 and set(funding_reqs[0]["symbols"]) == {b_inst["instrumentId"], hl_inst["instrumentId"]}
    assert len(mark_reqs) == 1 and mark_reqs[0]["symbols"] == [b_inst["instrumentId"]]


def test_freeze_bars_post_resolution_adds_market_rule_extras_for_opaque_vi2_ids(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When Signal or Allocation uses opaque vi2_... IDs, freeze_bars auto-adds limits/st/funding after resolution."""
    from modules.quant.backend import data_freeze, research_calendar
    from modules.quant.backend import market_inputs as M

    cn = {**_cn_inst("600519.SH"), "identityRevision": 1}
    perp = {**_perp_inst("OKX"), "identityRevision": 1}
    t0 = 1_704_067_200_000
    t1 = t0 + 86_400_000
    bars_raw = _bar_frame([t0, t1], [(100.0, 102.0, 99.0, 101.0), (101.0, 103.0, 100.0, 102.0)])

    async def fake_sessions(ctx, cal, first_day, last_day, **kwargs):
        return {
            "timezone": "UTC",
            "dayStart": "00:00",
            "sessions": {"2024-01-01": [t0, t0 + 86_400_000], "2024-01-02": [t1, t1 + 86_400_000]},
        }

    async def fake_read_window(ctx, series, lower, upper, **kwargs):
        return bars_raw.copy(), {"revision": 1, "source": {"sourceId": "fake"}}

    captured_extras: list[list[str]] = []

    async def fake_freeze_aux(ctx, req_extras, info, window, timeframe, **kwargs):
        captured_extras.append(sorted(req_extras))
        return {}

    async def fake_materialize(self, used, *args, **kwargs):
        return {}

    monkeypatch.setattr(research_calendar, "trading_sessions", fake_sessions)
    monkeypatch.setattr(M, "read_window", fake_read_window)
    monkeypatch.setattr(data_freeze, "freeze_auxiliaries", fake_freeze_aux)
    monkeypatch.setattr(data_freeze.FreezeService, "_materialize_stock_factors", fake_materialize)

    store = DataFreezeStore(tmp_path / "freeze")
    svc = data_freeze.FreezeService(ctx=None, store=store, lists=None)

    # 1) Opaque CN vi2_... ID in Signal with defaults -> auto-adds limits & st (NOT funding)
    async def fake_univ_cn(symbols, list_id, index, window, **kwargs):
        return [dict(cn)], None

    monkeypatch.setattr(svc, "_universe", fake_univ_cn)
    asyncio.run(
        svc.freeze_bars(
            symbols=[cn["instrumentId"]],
            timeframe="1d",
            start="2024-01-01",
            end="2024-01-02",
            signal={"includeFunding": True, "includeStampDuty": True, "enforcePriceLimits": True, "filters": {"excludeSt": True, "newListingDays": 0}},
            extras=[],
            export=False,
        )
    )
    assert captured_extras[-1] == ["limits", "st"]

    # 2) Opaque perp ID in Signal with includeFunding=True -> auto-adds funding (NOT limits/st)
    async def fake_univ_perp(symbols, list_id, index, window, **kwargs):
        return [dict(perp)], None

    monkeypatch.setattr(svc, "_universe", fake_univ_perp)
    asyncio.run(
        svc.freeze_bars(
            symbols=[perp["instrumentId"]],
            timeframe="1d",
            start="2024-01-01",
            end="2024-01-02",
            signal={"includeFunding": True, "includeStampDuty": True, "enforcePriceLimits": True, "filters": {"excludeSt": True, "newListingDays": 0}},
            extras=[],
            export=False,
        )
    )
    assert captured_extras[-1] == ["funding"]

    # 3) Allocation with opaque perp ID + includeFunding=True -> auto-adds funding; False -> omits
    asyncio.run(
        svc.freeze_bars(
            symbols=[perp["instrumentId"]],
            timeframe="1d",
            start="2024-01-01",
            end="2024-01-02",
            allocation={"base": "USD", "currencies": ["USDT"], "benchmark": [], "irx": False, "includeFunding": True},
            extras=[],
            export=False,
        )
    )
    assert captured_extras[-1] == ["funding"]

    asyncio.run(
        svc.freeze_bars(
            symbols=[perp["instrumentId"]],
            timeframe="1d",
            start="2024-01-01",
            end="2024-01-02",
            allocation={"base": "USD", "currencies": ["USDT"], "benchmark": [], "irx": False, "includeFunding": False},
            extras=[],
            export=False,
        )
    )
    assert captured_extras[-1] == []
    store.close()
