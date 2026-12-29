"""Strategy run settings validation and market defaults (E1–E3, v0.4.0).

Removed legacy concepts:
- ``heldOutFrom`` (global Holdout removed; use Walk-Forward validation)
- ``halted="close"`` (halted instruments hold their last valid price; never force synthetic fills)
- Legacy multi-venue account blocks
Preserved execution parameters:
- ``limitThroughTicks``, ``costs.volumeCapPct``, ``costs.impact``, ``fill`` (``nextOpen``/``nextClose``),
  ``shorting``, ``exchange`` (``leverage``, ``liquidation``, ``maintenancePct``, ``shortMaintenancePct``,
  ``stopTrigger``), ``benchmark``, ``riskFree``, 7 market plugin defaults, and v0.4.0 event/intrabar/
  position-mode/latency/throttle controls.
"""
from __future__ import annotations

import copy
import math
import os
import re
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from ..native import metrics as M
from ..native.strategy_engine.types import ExecutionMode

CAPITAL = 100_000.0
EXCHANGE = {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct", "stopTrigger"}
COSTS = {
    "feePct",
    "makerPct",
    "commissionBps",
    "commissionPerLot",
    "halfSpreadBps",
    "halfSpreadAbs",
    "slippageBps",
    "impact",
    "volumeCapPct",
    "funding",
    "swap",
    "borrowPct",
    "marginInterestPct",
}
TOP = {
    "capital",
    "currency",
    "maxPosition",
    "exchange",
    "costs",
    "fill",
    "shorting",
    "halted",
    "benchmark",
    "riskFree",
    "limitThroughTicks",
    "eventMode",
    "intrabar",
    "magnifierTimeframe",
    "positionMode",
    "latencyMs",
    "throttleMs",
    "minPriceDelta",
    "minTradeSize",
    "hedgedMarginMode",
    "tickKind",
}
EVENT_MODES = ("bars", "quotes", "trades")
INTRABAR_MODES = ("ohlc", "magnifier", "tick")
POSITION_MODES = ("net", "dual_side", "ticket")
HEDGED_MARGIN_MODES = ("larger_leg", "both_legs")
VALID_TIMEFRAMES = CAP.ALL_STRATEGY_TIMEFRAMES
BENCHMARKS = ("hold", "symbol", "equal", "none")
FILLS = ("nextOpen", "nextClose")
RISK_FREE = ("irx", "zero", "fixed")
MARKETS = ("CN", "US", "HK", "TW", "CRYPTO_SPOT", "CRYPTO_PERP", "FX", "MT5_CFD")

MARKET_BENCHMARK = {"US": "US:SPY", "CN": "CN:000300.SH", "HK": "HK:02800.HK", "TW": "TW:0050.TW"}
RISK_FREE_DEFAULT = {"basis": "zero"}
US_COMMISSION = {"perShare": 0.005, "minimum": 1.0, "maximumRate": 0.01}
MARKET_CURRENCY = {
    "US": "USD",
    "CN": "CNY",
    "HK": "HKD",
    "TW": "TWD",
    "CRYPTO_SPOT": "USDT",
    "CRYPTO_PERP": "USDT",
    "FX": "USD",
    "MT5_CFD": "USD",
}


def preferred_tick_kind(
    capabilities: dict[str, Any] | None,
    explicit: str | None = None,
) -> str:
    """Resolve or validate intrabar ``tickKind`` against Strategy capabilities (quotes vs trades-only)."""
    quote_ok: bool | None = None
    trade_ok: bool | None = None
    if isinstance(capabilities, dict):
        market_em = capabilities.get("marketEventModes")
        if isinstance(market_em, dict) and ("quotes" in market_em or "trades" in market_em):
            if "quotes" in market_em:
                quote_ok = bool(market_em["quotes"])
            if "trades" in market_em:
                trade_ok = bool(market_em["trades"])
        else:
            for item in capabilities.get("eventModes") or ():
                if not isinstance(item, dict):
                    continue
                if item.get("id") == "quotes":
                    quote_ok = bool(item.get("enabled"))
                elif item.get("id") == "trades":
                    trade_ok = bool(item.get("enabled"))

    if explicit in ("quotes", "trades"):
        if explicit == "quotes" and quote_ok is False:
            raise ContractError(
                "unsupported",
                t("Real quote ticks (Bid/Ask) are not available for the current universe's free sources."),
            )
        if explicit == "trades" and trade_ok is False:
            raise ContractError(
                "unsupported",
                t("Real trade ticks are not available for the current universe's free sources."),
            )
        return explicit

    if quote_ok is False and trade_ok is True:
        return "trades"
    if quote_ok is False and trade_ok is False:
        raise ContractError(
            "unsupported",
            t("Real tick intrabar simulation requires real quotes or trades from Market."),
        )
    return "quotes"


def _validate_execution_mode(run: dict[str, Any]) -> ExecutionMode:
    try:
        return ExecutionMode.from_run_settings(run)
    except ValueError as exc:
        raise ContractError("invalid_input", str(exc)) from None


def number(value: Any, label: str, *, low: float = 0.0, high: float | None = None, strict: bool = False) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or (value <= low if strict else value < low)
        or (high is not None and value > high)
    ):
        bound = f"above {low:g}" if strict else f"{low:g} or more"
        msg = (
            t("{label} needs a number {bound} and at most {high}.", label=label, bound=bound, high=f"{high:g}")
            if high is not None
            else t("{label} needs a number {bound}.", label=label, bound=bound)
        )
        raise ContractError("invalid_input", msg, {"field": label})
    return float(value)


def check(run: dict[str, Any], limits: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate user-supplied ``settings.run`` dictionary (strictly rejects removed legacy keys)."""
    if not isinstance(run, dict):
        raise ContractError("invalid_input", t("Run settings must be an object."))
    if "heldOutFrom" in run:
        raise ContractError(
            "invalid_input",
            t("Global heldOutFrom has been removed; use Walk-Forward validation instead."),
        )
    if run.get("halted") == "close":
        raise ContractError(
            "invalid_input",
            t("halted='close' has been removed; halted instruments hold their last price rather than forcing synthetic fills."),
        )
    unknown = set(run) - TOP
    if unknown:
        raise ContractError("invalid_input", t("Run settings hold {settings}.", settings=", ".join(sorted(TOP))))

    out: dict[str, Any] = {}
    for key, value in run.items():
        if value is None:
            continue
        if key == "capital":
            out[key] = number(value, "capital", strict=True)
        elif key == "currency":
            code = str(value).strip().upper()
            if not re.fullmatch(r"[A-Z]{3,5}", code):
                raise ContractError("invalid_input", t("Account currency must be a currency code such as USD, CNY, HKD, or USDT."))
            out[key] = code
        elif key == "maxPosition":
            out[key] = number(value, "maxPosition", strict=True, high=100)
        elif key == "limitThroughTicks":
            if type(value) is not int or value < 0 or value > 100:
                raise ContractError("invalid_input", t("limitThroughTicks is a whole number of price steps, 0 (fill on touch) to 100."))
            out[key] = value
        elif key == "exchange":
            if not isinstance(value, dict) or set(value) - EXCHANGE:
                raise ContractError("invalid_input", t("Exchange conditions hold {settings}.", settings=", ".join(sorted(EXCHANGE))))
            exchange: dict[str, Any] = {}
            for name, item in value.items():
                if item is None:
                    continue
                if name == "leverage":
                    lev = number(item, "leverage", strict=True, high=200)
                    if limits and limits.get("maxLeverage") and lev > limits["maxLeverage"]:
                        raise ContractError(
                            "invalid_input",
                            t("Max {maxLeverage}× for {label} (Market)", maxLeverage=f"{limits['maxLeverage']:g}", label=limits.get("label", "this instrument")),
                            {"field": "leverage", **limits},
                        )
                    exchange[name] = lev
                elif name in ("maintenancePct", "shortMaintenancePct"):
                    exchange[name] = number(item, name, strict=True, high=100)
                elif name == "liquidation":
                    if type(item) is not bool:
                        raise ContractError("invalid_input", t("liquidation is true or false."))
                    exchange[name] = item
                elif name == "stopTrigger":
                    if item not in ("last", "mark", "index"):
                        raise ContractError("invalid_input", t("stopTrigger is one of: last, mark, index."))
                    exchange[name] = item
            out[key] = exchange
        elif key == "costs":
            if not isinstance(value, dict) or set(value) - COSTS:
                raise ContractError("invalid_input", t("Costs hold {settings}.", settings=", ".join(sorted(COSTS))))
            costs: dict[str, Any] = {}
            highs = {
                "volumeCapPct": 100.0,
                "feePct": 5.0,
                "makerPct": 5.0,
                "commissionBps": 500.0,
                "commissionPerLot": 10_000.0,
                "halfSpreadBps": 1000.0,
                "halfSpreadAbs": 1000.0,
                "slippageBps": 1000.0,
                "impact": 10.0,
                "borrowPct": 100.0,
                "marginInterestPct": 100.0,
            }
            for name, item in value.items():
                if item is None:
                    continue
                if name in ("funding", "swap"):
                    if type(item) is not bool:
                        raise ContractError("invalid_input", t("{name} is true or false.", name=name))
                    costs[name] = item
                else:
                    costs[name] = number(item, name, high=highs[name], strict=(name == "volumeCapPct"))
            out[key] = costs
        elif key == "fill":
            if value not in FILLS:
                raise ContractError("invalid_input", t("fill is nextOpen or nextClose."))
            out[key] = value
        elif key == "shorting":
            if value not in ("allowed", "off"):
                raise ContractError("invalid_input", t("shorting is allowed or off."))
            out[key] = value
        elif key == "halted":
            if value not in ("hold", "keep"):
                raise ContractError("invalid_input", t("halted must be hold (halted positions hold their last valid price)."))
            out[key] = "hold"
        elif key == "riskFree":
            if not isinstance(value, dict) or value.get("basis") not in RISK_FREE or set(value) - {"basis", "pct"}:
                raise ContractError("invalid_input", t("riskFree is {basis: irx, zero or fixed, pct}."))
            if value["basis"] == "fixed":
                out[key] = {"basis": "fixed", "pct": number(value.get("pct"), "riskFree.pct", low=-5, high=50)}
            else:
                out[key] = {"basis": value["basis"]}
        elif key == "benchmark":
            if not isinstance(value, dict) or value.get("kind") not in BENCHMARKS or set(value) - {"kind", "symbol"}:
                raise ContractError("invalid_input", t("benchmark is {kind: {kinds}, symbol}.", kinds=", ".join(BENCHMARKS)))
            if value["kind"] == "symbol":
                sym = value.get("symbol")
                if not isinstance(sym, str) or ":" not in sym or len(sym) > 120:
                    raise ContractError("invalid_input", t("A symbol benchmark names a Market symbol, e.g. US:SPY or CN:000300.SH."))
                out[key] = {"kind": "symbol", "symbol": sym.strip()}
            else:
                out[key] = {"kind": value["kind"]}
        elif key == "eventMode":
            if value not in EVENT_MODES:
                raise ContractError("invalid_input", t("eventMode must be one of: {modes}.", modes=", ".join(EVENT_MODES)))
            out[key] = value
        elif key == "intrabar":
            if value not in INTRABAR_MODES:
                raise ContractError("invalid_input", t("intrabar must be one of: {modes}.", modes=", ".join(INTRABAR_MODES)))
            out[key] = value
        elif key == "magnifierTimeframe":
            if value not in VALID_TIMEFRAMES:
                raise ContractError("invalid_input", t("magnifierTimeframe must be a supported timeframe."))
            out[key] = value
        elif key == "positionMode":
            if value not in POSITION_MODES:
                raise ContractError("invalid_input", t("positionMode must be one of: {modes}.", modes=", ".join(POSITION_MODES)))
            out[key] = value
        elif key == "latencyMs":
            out[key] = int(number(value, "latencyMs", low=0.0, high=60_000.0))
        elif key == "throttleMs":
            out[key] = int(number(value, "throttleMs", low=0.0, high=3_600_000.0))
        elif key == "minPriceDelta":
            out[key] = number(value, "minPriceDelta", low=0.0)
        elif key == "minTradeSize":
            out[key] = number(value, "minTradeSize", low=0.0)
        elif key == "hedgedMarginMode":
            if value not in HEDGED_MARGIN_MODES:
                raise ContractError("invalid_input", t("hedgedMarginMode must be larger_leg or both_legs."))
            out[key] = value
        elif key == "tickKind":
            if value not in ("quotes", "trades"):
                raise ContractError("invalid_input", t("tickKind must be quotes or trades."))
            out[key] = value
    _validate_execution_mode(out)
    return out


def validate_event_mode_against_code(source: str | None, event_mode: str | None) -> None:
    """Reject launching a strategy in an eventMode its Strategy class callbacks do not implement."""
    mode = str(event_mode or "bars").strip().lower()
    if mode not in EVENT_MODES:
        raise ContractError("invalid_input", t("eventMode must be one of: {modes}.", modes=", ".join(EVENT_MODES)))
    code_caps = CAP.inspect_strategy_callbacks(source)
    if not code_caps["parsed"] or not code_caps["hasEventHandler"]:
        return
    if mode not in code_caps["supportedEventModes"]:
        reason = (code_caps.get("eventModeReasons") or {}).get(mode) or t(
            "Event mode '{mode}' is not implemented by this strategy's callbacks.",
            mode=mode,
        )
        raise ContractError(
            "invalid_input",
            reason,
            details={
                "code": "event_mode_callback_mismatch",
                "eventMode": mode,
                "callbacks": code_caps["callbacks"],
                "supportedEventModes": code_caps["supportedEventModes"],
                "recommendedEventMode": code_caps["recommendedEventMode"],
            },
            execution="not_started",
            effects="none",
        )


def validate_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Validate a complete strategy object settings dict (rejecting removed ``heldOutFrom``, ``halted='close'``, and invalid magnifier timeframes)."""
    from vocabulary.identity import timeframe_ms

    out = dict(settings or {})
    if "heldOutFrom" in out:
        raise ContractError(
            "invalid_input",
            t("Global heldOutFrom has been removed; use Walk-Forward validation instead."),
        )
    data_cfg = dict(out.get("data") or {})
    if "heldOutFrom" in data_cfg:
        raise ContractError(
            "invalid_input",
            t("Global heldOutFrom has been removed; use Walk-Forward validation instead."),
        )
    if data_cfg.get("filingDateMode") is not None:
        from ..native.fundamentals import FILING_DATE_MODES

        if data_cfg["filingDateMode"] not in FILING_DATE_MODES:
            raise ContractError(
                "invalid_input",
                t("Unsupported filingDateMode: {mode}", mode=data_cfg["filingDateMode"]),
            )
    if data_cfg.get("rawFinancials") is not None:
        from ..native.fundamentals import validate_raw_financials

        data_cfg["rawFinancials"] = validate_raw_financials(data_cfg["rawFinancials"])
    out["data"] = data_cfg
    out["run"] = check(out.get("run") or {})
    run_cfg = out["run"]
    if data_cfg.get("universe") == "code" and run_cfg.get("eventMode") in ("quotes", "trades"):
        raise ContractError(
            "unsupported",
            t(
                "Code-selected universes (universe='code') are not supported in pure-tick eventMode ({mode}); select explicit symbols, a list, or switch eventMode to 'bars'.",
                mode=run_cfg["eventMode"],
            ),
            details={"code": "code_universe_unsupported_in_tick_mode", "eventMode": run_cfg["eventMode"]},
        )
    if (run_cfg.get("eventMode") or "bars") == "bars" and run_cfg.get("intrabar") == "magnifier":
        primary_tf = str(data_cfg.get("timeframe") or "1d").strip()
        try:
            primary_ms = int(timeframe_ms(primary_tf, approximate_calendar=True) or 0)
        except ValueError:
            primary_ms = 0
        mag_tf = run_cfg.get("magnifierTimeframe")
        if mag_tf:
            try:
                mag_ms = int(timeframe_ms(str(mag_tf), approximate_calendar=True) or 0)
            except ValueError:
                mag_ms = 0
            if primary_ms > 0 and (mag_ms <= 0 or mag_ms >= primary_ms):
                raise ContractError(
                    "invalid_input",
                    t(
                        "Magnifier timeframe '{mag}' must be strictly finer than the strategy timeframe '{primary}'.",
                        mag=mag_tf,
                        primary=primary_tf,
                    ),
                )
        elif primary_ms > 0 and primary_ms <= 1_000:
            raise ContractError(
                "invalid_input",
                t(
                    "Magnifier mode is not available for '{primary}' bars because no finer bar timeframe exists.",
                    primary=primary_tf,
                ),
            )
    return out


def validate_instrument(instrument: dict[str, Any], *, workbench: str = "strategy") -> CAP.AssetCapability:
    """Validate instrument admission via the stratified capability registry."""
    decision = CAP.workbench_admission(instrument, workbench)
    if not decision.allowed:
        raise ContractError(
            "unsupported",
            decision.reason or t("Unsupported research instrument {symbol}.", symbol=instrument.get("symbol", "")),
        )
    return decision.capability


def infer_market(instrument: dict[str, Any]) -> str:
    """Map Market instrument metadata to one of the 8 Strategy market plugin names."""
    # Support legacy shorthand dicts in unit tests that pass only {"market": "US"} or {"symbol": "US:SPY"}
    if not instrument.get("venueId") and not instrument.get("assetClass") and not instrument.get("marketType"):
        explicit = str(instrument.get("market") or "").strip().upper()
        if explicit in MARKETS:
            return explicit
        sym = str(instrument.get("displaySymbol") or instrument.get("symbol") or "").strip().upper()
        tail = sym.split(":", 1)[1] if ":" in sym else sym
        if not tail.startswith("^"):
            if sym.startswith("CN:") or sym.endswith((".SH", ".SZ", ".BJ")):
                return "CN"
            if sym.startswith("HK:") or sym.endswith(".HK"):
                return "HK"
            if sym.startswith("TW:") or sym.endswith((".TW", ".TWO")):
                return "TW"
            if sym.startswith("US:"):
                return "US"
        if sym.startswith("MT5:"):
            return "MT5_CFD"
        if sym.startswith("FX:"):
            decision = CAP.workbench_admission({"venueId": "FX", "symbol": sym, "assetClass": "fx"}, "strategy")
            if not decision.allowed:
                raise ContractError("unsupported", decision.reason or t("Unsupported research instrument {symbol}.", symbol=sym))
            return "FX"
    cap = validate_instrument(instrument, workbench="strategy")
    return cap.market


def defaults_for_market(market: str, *, currency: str | None = None) -> dict[str, Any]:
    """Return neutral default run settings for one of the 8 Strategy markets."""
    m = (market or "US").upper()
    ccy = (currency or MARKET_CURRENCY.get(m, "USD")).upper()
    default_cap = CAP.default_capital_for(m, ccy)
    base = {
        "capital": default_cap,
        "currency": ccy,
        "maxPosition": 1.0,
        "fill": "nextOpen",
        "halted": "hold",
        "limitThroughTicks": 0,
        "eventMode": "bars",
        "intrabar": "ohlc",
        "positionMode": "net",
        "latencyMs": 0,
        "throttleMs": 0,
        "minPriceDelta": 0.0,
        "minTradeSize": 0.0,
        "hedgedMarginMode": "larger_leg",
        "benchmark": {"kind": "symbol", "symbol": MARKET_BENCHMARK[m]} if m in MARKET_BENCHMARK else {"kind": "hold"},
        "riskFree": dict(RISK_FREE_DEFAULT),
    }
    if m == "CN":
        return {
            **base,
            "shorting": "off",
            "exchange": {"leverage": 1.0, "liquidation": False, "maintenancePct": 25.0, "shortMaintenancePct": 30.0, "stopTrigger": "last"},
            "costs": {
                "commissionBps": 3.0,
                "halfSpreadBps": 2.0,
                "slippageBps": 0.0,
                "impact": M.IMPACT_COEFFICIENT,
                "volumeCapPct": None,
                "borrowPct": M.DEFAULT_BORROW_PCT,
                "marginInterestPct": 8.0,
            },
        }
    if m in ("US", "HK", "TW"):
        return {
            **base,
            "shorting": "allowed",
            "exchange": {"leverage": 1.0, "liquidation": True, "maintenancePct": 25.0, "shortMaintenancePct": 30.0, "stopTrigger": "last"},
            "costs": {
                "commissionBps": 14.25 if m == "TW" else (8.0 if m == "HK" else None),
                "halfSpreadBps": 2.0,
                "slippageBps": 0.0,
                "impact": M.IMPACT_COEFFICIENT,
                "volumeCapPct": None,
                "borrowPct": M.DEFAULT_BORROW_PCT,
                "marginInterestPct": 6.0,
            },
        }
    if m == "CRYPTO_PERP":
        return {
            **base,
            "shorting": "allowed",
            "exchange": {"leverage": 1.0, "liquidation": True, "maintenancePct": 0.5, "stopTrigger": "last"},
            "costs": {
                "feePct": 0.05,
                "makerPct": 0.02,
                "halfSpreadBps": 1.0,
                "slippageBps": 0.0,
                "impact": M.IMPACT_COEFFICIENT,
                "volumeCapPct": None,
                "funding": True,
            },
        }
    if m == "FX":
        return {
            **base,
            "maxPosition": 20.0,
            "shorting": "allowed",
            "exchange": {"leverage": 20.0, "liquidation": True, "maintenancePct": 1.0, "stopTrigger": "last"},
            "costs": {"commissionBps": 0.0, "halfSpreadBps": 0.0, "slippageBps": 0.0, "impact": 0.0, "volumeCapPct": None},
        }
    if m == "MT5_CFD":
        return {
            **base,
            "maxPosition": 20.0,
            "shorting": "allowed",
            "exchange": {"leverage": 20.0, "liquidation": True, "maintenancePct": 1.0, "stopTrigger": "last"},
            "costs": {
                "commissionPerLot": 0.0,
                "commissionBps": 0.0,
                "halfSpreadBps": 0.0,
                "slippageBps": 0.0,
                "impact": 0.0,
                "volumeCapPct": None,
                "swap": True,
            },
        }
    # CRYPTO_SPOT
    return {
        **base,
        "shorting": "off",
        "exchange": {"leverage": 1.0, "liquidation": False, "maintenancePct": 25.0, "stopTrigger": "last"},
        "costs": {
            "feePct": 0.10,
            "makerPct": 0.10,
            "halfSpreadBps": 1.0,
            "slippageBps": 0.0,
            "impact": M.IMPACT_COEFFICIENT,
            "volumeCapPct": None,
            "marginInterestPct": 6.0,
        },
    }


def _merge_run_overrides(
    out: dict[str, Any],
    stored_dict: dict[str, Any],
    all_markets: list[str],
    allowed_keys: dict[str, set[str]],
) -> None:
    for key, val in stored_dict.items():
        if val is None:
            continue
        if key in ("exchange", "costs") and isinstance(val, dict):
            allowed = set(out[key]) | set(allowed_keys.get(key, set()))
            if key == "costs" and ("FX" in all_markets or "MT5_CFD" in all_markets):
                allowed.add("halfSpreadAbs")
            unknown = set(val) - allowed
            if unknown:
                raise ContractError(
                    "invalid_input",
                    t(
                        "Unsupported settings for {market}: {fields}.",
                        market=", ".join(all_markets),
                        fields=", ".join(sorted(unknown)),
                    ),
                )
            out[key] = {**out[key], **val}
        else:
            out[key] = copy.deepcopy(val)


def _apply_effective_mode_fields(
    out: dict[str, Any],
    stored_dict: dict[str, Any],
    capabilities: dict[str, Any] | None,
) -> None:
    mode = _validate_execution_mode(out)
    out["eventMode"] = mode.event_mode
    out["intrabar"] = mode.intrabar
    # DES-02: Order latency has no well-defined sub-bar timing in pure OHLC bar mode; zero it effectively.
    if mode.event_mode == "bars" and mode.intrabar == "ohlc":
        out["latencyMs"] = 0
    if mode.magnifier_timeframe is not None:
        out["magnifierTimeframe"] = mode.magnifier_timeframe
    else:
        out.pop("magnifierTimeframe", None)
    if mode.uses_intrabar_tick:
        explicit_tk = stored_dict.get("tickKind")
        out["tickKind"] = preferred_tick_kind(capabilities, explicit_tk if isinstance(explicit_tk, str) else None)
    elif mode.tick_kind is not None:
        out["tickKind"] = mode.tick_kind
    else:
        out.pop("tickKind", None)


def effective(
    market: str,
    stored: dict[str, Any] | None,
    *,
    markets: list[str] | set[str] | None = None,
    currency: str | None = None,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge user-stored ``settings.run`` overrides onto market defaults (supports multi-market pools)."""
    all_markets = list(dict.fromkeys([market, *(markets or [])]))
    out = defaults_for_market(market, currency=currency)
    allowed_keys = CAP.allowed_run_keys_for_markets(all_markets)
    for other_m in all_markets[1:]:
        other_def = defaults_for_market(other_m, currency=currency)
        for sec in ("exchange", "costs"):
            for k, v in other_def[sec].items():
                out[sec].setdefault(k, v)

    stored_dict = dict(stored or {})
    explicit_max_pos = "maxPosition" in stored_dict and stored_dict["maxPosition"] is not None
    _merge_run_overrides(out, stored_dict, all_markets, allowed_keys)

    if "CRYPTO_PERP" not in all_markets and out["exchange"]["stopTrigger"] != "last":
        raise ContractError("unsupported", t("Mark and index triggers require linear perpetual contracts."))

    from .strategy_capabilities import allowed_position_modes

    allowed_pm = allowed_position_modes(all_markets)
    if out.get("positionMode", "net") not in allowed_pm:
        raise ContractError(
            "unsupported",
            t(
                "Position mode '{mode}' is not supported for {markets}; allowed: {allowed}.",
                mode=out["positionMode"],
                markets=", ".join(all_markets),
                allowed=", ".join(allowed_pm),
            ),
        )

    # DES-01: CN & CRYPTO_SPOT default to 1x long-only with liquidation=False, but enabling
    # leverage > 1 or shorting == "allowed" must auto-enable liquidation unless caller explicitly set False.
    stored_exchange = stored_dict.get("exchange") if isinstance(stored_dict.get("exchange"), dict) else {}
    explicit_liquidation = "liquidation" in stored_exchange and stored_exchange["liquidation"] is not None
    lev = float(out["exchange"]["leverage"])
    if not explicit_liquidation and (lev > 1.0 or out.get("shorting") == "allowed"):
        out["exchange"]["liquidation"] = True

    _apply_effective_mode_fields(out, stored_dict, capabilities)
    if not explicit_max_pos:
        out["maxPosition"] = lev
    out["halted"] = "hold"
    return out


def sync_max_position_with_leverage(
    prev_run: dict[str, Any] | None,
    next_run: dict[str, Any] | None,
    *,
    default_leverage: float = 1.0,
) -> dict[str, Any]:
    """When user raises leverage without explicitly pinning maxPosition, widen maxPosition to match."""
    if not isinstance(next_run, dict):
        return dict(next_run or {})
    out = copy.deepcopy(next_run)
    prev = prev_run if isinstance(prev_run, dict) else {}
    prev_lev = float((prev.get("exchange") or {}).get("leverage") or default_leverage)
    next_lev_raw = (out.get("exchange") or {}).get("leverage")
    if next_lev_raw is None:
        return out
    next_lev = float(next_lev_raw)
    if next_lev <= prev_lev:
        return out
    prev_max = prev.get("maxPosition")
    next_max = out.get("maxPosition")
    # If maxPosition was unset or still equal to the previous leverage (i.e. following default), track new leverage
    if next_max is None or (prev_max is not None and abs(float(next_max) - float(prev_max)) < 1e-9 and abs(float(prev_max) - prev_lev) < 1e-9):
        out["maxPosition"] = next_lev
    return out


def changes(current: dict[str, Any] | None, previous: dict[str, Any] | None) -> list[dict[str, Any]]:
    def _flat(value: Any, prefix: str = "") -> dict[str, Any]:
        if isinstance(value, dict):
            res: dict[str, Any] = {}
            for k, v in value.items():
                res.update(_flat(v, f"{prefix}.{k}" if prefix else k))
            return res
        return {prefix: value}

    a, b = _flat(current or {}), _flat(previous or {})
    return [{"what": k, "from": b.get(k), "to": a.get(k)} for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k)]


def _apply_terms_defaults(
    instruments: list[dict[str, Any]],
    inst_markets: list[str],
    run: dict[str, Any],
    stored: dict[str, Any] | None,
    terms_by_id: dict[str, dict[str, Any]] | None,
) -> None:
    """Populate Market ``instruments.terms`` defaults into ``run`` without overwriting user overrides."""
    if not isinstance(terms_by_id, dict) or not terms_by_id:
        return
    stored_dict = stored if isinstance(stored, dict) else {}
    stored_costs = stored_dict.get("costs") if isinstance(stored_dict.get("costs"), dict) else {}
    stored_exchange = stored_dict.get("exchange") if isinstance(stored_dict.get("exchange"), dict) else {}
    explicit_max_pos = "maxPosition" in stored_dict and stored_dict["maxPosition"] is not None

    taker_vals: set[float] = set()
    maker_vals: set[float] = set()
    stock_comm_bps: set[float | None] = set()
    fx_spreads: set[float] = set()
    fx_leverages: set[float] = set()
    fx_mmrs: set[float] = set()
    for inst, mkt in zip(instruments, inst_markets, strict=True):
        iid = str(inst.get("instrumentId") or inst.get("column") or inst.get("symbol") or "")
        item = terms_by_id.get(iid) or {}
        if not isinstance(item, dict):
            continue
        if mkt.startswith("CRYPTO"):
            fees = item.get("fees")
            if isinstance(fees, dict):
                if fees.get("taker") is not None:
                    taker_vals.add(round(float(fees["taker"]) * 100.0, 6))
                if fees.get("maker") is not None:
                    maker_vals.add(round(float(fees["maker"]) * 100.0, 6))
        elif mkt in ("CN", "HK", "US", "TW"):
            stock = item.get("stock")
            comm = stock.get("commission") if isinstance(stock, dict) else None
            if isinstance(comm, dict):
                rate = float(comm.get("rate") or 0.0)
                per_share = float(comm.get("perShare") or 0.0)
                if rate > 0.0:
                    stock_comm_bps.add(round(rate * 10_000.0, 6))
                elif per_share > 0.0:
                    stock_comm_bps.add(None)
                else:
                    stock_comm_bps.add(0.0)
        elif mkt == "FX":
            fx = item.get("fx")
            if isinstance(fx, dict):
                if fx.get("defaultHalfSpreadAbs") is not None:
                    fx_spreads.add(float(fx["defaultHalfSpreadAbs"]))
                if fx.get("defaultLeverage") is not None:
                    fx_leverages.add(float(fx["defaultLeverage"]))
                if fx.get("defaultMaintenanceMarginRate") is not None:
                    fx_mmrs.add(round(float(fx["defaultMaintenanceMarginRate"]) * 100.0, 6))

    if "feePct" not in stored_costs or stored_costs.get("feePct") is None:
        if len(taker_vals) == 1:
            run["costs"]["feePct"] = next(iter(taker_vals))
    if "makerPct" not in stored_costs or stored_costs.get("makerPct") is None:
        if len(maker_vals) == 1:
            run["costs"]["makerPct"] = next(iter(maker_vals))
    if "commissionBps" not in stored_costs or stored_costs.get("commissionBps") is None:
        if len(stock_comm_bps) == 1:
            run["costs"]["commissionBps"] = next(iter(stock_comm_bps))
        elif len(stock_comm_bps) > 1:
            run["costs"]["commissionBps"] = None
    if "halfSpreadAbs" not in stored_costs or stored_costs.get("halfSpreadAbs") is None:
        if len(fx_spreads) == 1 and len(instruments) == 1:
            run["costs"]["halfSpreadAbs"] = next(iter(fx_spreads))
    if "leverage" not in stored_exchange or stored_exchange.get("leverage") is None:
        if len(fx_leverages) == 1 and set(inst_markets) == {"FX"}:
            lev = next(iter(fx_leverages))
            run["exchange"]["leverage"] = lev
            if not explicit_max_pos:
                run["maxPosition"] = lev
    if "maintenancePct" not in stored_exchange or stored_exchange.get("maintenancePct") is None:
        if len(fx_mmrs) == 1 and set(inst_markets) == {"FX"}:
            run["exchange"]["maintenancePct"] = next(iter(fx_mmrs))


def resolve(
    instruments,
    stored,
    *,
    capabilities: dict[str, Any] | None = None,
    terms_by_id: dict[str, dict[str, Any]] | None = None,
):
    if not instruments:
        raise ContractError("no_data", t("Choose at least one instrument."))
    inst_markets = [infer_market(inst) for inst in instruments]
    unique_markets = list(dict.fromkeys(inst_markets))
    primary_market = unique_markets[0]

    inst_currencies = [
        str(inst.get("settle") or inst.get("currency") or inst.get("quote") or MARKET_CURRENCY.get(mkt, "USD")).upper()
        for inst, mkt in zip(instruments, inst_markets, strict=True)
    ]
    stored_ccy = str((stored or {}).get("currency") or "").strip().upper() or None
    if stored_ccy:
        base_currency = stored_ccy
    elif len(set(inst_currencies)) == 1:
        base_currency = inst_currencies[0]
    elif "USD" in inst_currencies:
        base_currency = "USD"
    else:
        base_currency = inst_currencies[0]

    run = effective(primary_market, stored, markets=unique_markets, currency=base_currency, capabilities=capabilities)
    run["currency"] = base_currency
    _apply_terms_defaults(instruments, inst_markets, run, stored, terms_by_id)
    if len(unique_markets) > 1 and not (stored or {}).get("benchmark"):
        run["benchmark"] = {"kind": "equal"}
    return primary_market, run


async def _load_terms_for_defaults(
    instruments: list[dict[str, Any]],
    data: dict[str, Any],
    services: Any,
) -> dict[str, dict[str, Any]] | None:
    if not instruments:
        return None
    ctx = getattr(services, "ctx", None)
    if data.get("freezeId") and getattr(services, "freeze_store", None) is not None:
        extra = services.freeze_store.read_extra(data["freezeId"], "limits")
        by_inst = (extra or {}).get("byInstrument") if isinstance(extra, dict) else None
        raw_terms = by_inst if isinstance(by_inst, dict) else None
        from . import strategy_specs

        return await strategy_specs.hydrate_terms_by_id(ctx, instruments, raw_terms)
    if ctx is None or not hasattr(ctx, "call"):
        return None
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.instruments.terms" not in mock_actions:
        return None
    from . import market_inputs

    ids = [str(inst["instrumentId"]) for inst in instruments if inst.get("instrumentId")]
    if not ids:
        return None
    by_id: dict[str, dict[str, Any]] = {}
    try:
        async for items in market_inputs.term_pages(ctx, {"symbols": ids}):
            for item in items:
                if isinstance(item, dict) and item.get("instrumentId"):
                    by_id[str(item["instrumentId"])] = item
    except ContractError as exc:
        if exc.code in ("unavailable", "not_found", "unknown_action"):
            return None
        raise
    return by_id or None


async def data_defaults(obj, services):
    from datetime import UTC, datetime

    from . import market_inputs
    from .data_freeze import normalize_symbol_list, universe_request
    from .run_store import resolve_until_intent

    data = obj["settings"]["data"]
    if data.get("freezeId"):
        instruments = services.freeze_store.get(data["freezeId"])["meta"]["instruments"]
    else:
        selector = universe_request(data)
        if selector["index"]:
            _, end = resolve_until_intent(data)
            instruments, _ = await services.freeze._universe(
                None, None, selector["index"], {"start": data.get("start") or data["since"],
                                               "asOf": datetime.now(UTC).isoformat(),
                                               **({"end": end} if end else {})})
        else:
            names = (services.lists.read(selector["list_id"])["members"]
                     if selector["list_id"] else selector["symbols"])
            items = await market_inputs.symbol_items(services.ctx, normalize_symbol_list(names))
            instruments = [item["instrument"] for item in items]

    terms_by_id = await _load_terms_for_defaults(instruments, data, services)
    market, defaults = resolve(instruments, {}, terms_by_id=terms_by_id)
    inst_caps = [
        CAP.classify_instrument(inst, terms=(terms_by_id or {}).get(str(inst.get("instrumentId") or "")))
        for inst in instruments
    ]
    all_markets = list(dict.fromkeys(c.market for c in inst_caps))
    all_currencies = list(dict.fromkeys(c.currency for c in inst_caps))
    mkt_set = set(all_markets)

    exchange = ["leverage", "liquidation", "maintenancePct"]
    if mkt_set & {"US", "HK", "CN", "TW"}:
        exchange.append("shortMaintenancePct")
    if "CRYPTO_PERP" in mkt_set:
        exchange.append("stopTrigger")
    first = instruments[0]
    projection = CAP.report_projection_for_markets(
        all_markets,
        currencies=all_currencies,
        has_contract_multiplier=any(c.has_contract_multiplier for c in inst_caps),
        has_shorting=defaults.get("shorting") == "allowed",
        has_margin=float(defaults["exchange"]["leverage"]) > 1.0 or defaults.get("shorting") == "allowed",
    )
    notes: list[str] = []
    if "FX" in mkt_set:
        notes.append(t("Dukascopy FX/precious-metal backtests simulate spread only and do not include overnight swap interest; use MT5 CFD for full swap simulation."))
    from .strategy_capabilities import capabilities_for_instruments, read_strategy_source

    cap_registry = await capabilities_for_instruments(
        instruments,
        services,
        timeframe=data.get("timeframe"),
        source=read_strategy_source(obj),
        run_cfg=(obj.get("settings") or {}).get("run"),
        terms_by_id=terms_by_id,
    )
    us_comm_info = None
    if market == "US" and len(all_markets) == 1:
        first_terms = (terms_by_id or {}).get(str(first.get("instrumentId") or "")) or {}
        first_comm = (first_terms.get("stock") or {}).get("commission") if isinstance(first_terms, dict) else None
        if isinstance(first_comm, dict):
            us_comm_info = {
                "perShare": float(first_comm.get("perShare") or 0.0),
                "minimum": float(first_comm.get("minimum") or 0.0),
                "maximumRate": float(first_comm["maximumRate"]) if first_comm.get("maximumRate") is not None else None,
            }
        else:
            us_comm_info = US_COMMISSION
    return {
        "market": market,
        "markets": all_markets,
        "currencies": all_currencies,
        "isMultiMarket": len(all_markets) > 1,
        "isMultiCurrency": len(all_currencies) > 1,
        "kind": {"CRYPTO_SPOT": "spot", "CRYPTO_PERP": "perpetual", "FX": "fx", "MT5_CFD": "cfd"}.get(market, "stock"),
        "currency": defaults["currency"],
        "run": defaults,
        "timezone": first.get("timezone"),
        "dayStart": first.get("dayStart"),
        "commission": us_comm_info,
        "capabilities": [c.to_dict() for c in inst_caps],
        "strategyCapabilities": cap_registry,
        "reportProjection": projection,
        "notes": notes,
        "applicable": {
            "exchange": exchange,
            "shorting": True,
            "benchmark": ["equal" if len(instruments) > 1 else "hold", "symbol", "none"],
            "costs": sorted(CAP.allowed_run_keys_for_markets(all_markets)["costs"]),
            "positionModes": cap_registry["allowedPositionModes"],
        },
    }


def combinations(axes):
    total = 1
    seen = set()
    for axis in axes:
        name = axis["name"].strip()
        if not name or name in seen:
            raise ContractError("invalid_input", t("Sweep axes must have distinct non-empty names."))
        seen.add(name)
        if axis.get("values"):
            count = len(axis["values"])
        elif all(axis.get(k) is not None for k in ("start", "stop", "step")) and axis["step"] > 0:
            count = math.floor((axis["stop"] - axis["start"]) / axis["step"] + 1e-12) + 1
        else:
            raise ContractError("invalid_input", t("Sweep axis '{name}' needs values or start/stop/step.", name=name))
        if count < 1:
            raise ContractError("invalid_input", t("Sweep axis '{name}' needs values or start/stop/step.", name=name))
        total *= count
    return total


def default_worker_count() -> int:
    """Adaptive multiprocessing worker count (replaces hardcoded max_workers=2)."""
    cpu = os.cpu_count() or 4
    return max(2, min(8, cpu))


def memory_bytes(
    settings: dict[str, Any],
    symbols: int,
    panel_rows: int,
    *,
    manifest: dict[str, Any] | None = None,
) -> int:
    """Estimate peak RSS bytes accurately for streaming tick runs, shared-page mmap sweeps, and bar runs.

    - Streaming single-run ticks (30M+ rows): O(1) streaming chunk buffer (~320 MiB), NOT 512 B * 30M = 15 GB.
    - Shared read-only mmap tick sweep/WF: OS shares mmap physical pages across workers; each worker holds
      only compact Python + Rust state (~96 MiB/worker) + summary metrics per combo.
    - Standard bar runs/sweeps: dense OHLCV + indicator buffers + DSR return matrix.
    """
    axes = settings.get("axes")
    count = combinations(axes) if axes else 0
    run_cfg = settings.get("run") or {}
    data_cfg = settings.get("data") or {}
    event_mode = str(
        run_cfg.get("eventMode")
        or (manifest or {}).get("eventMode")
        or "bars"
    )
    intrabar = str(run_cfg.get("intrabar") or "ohlc")
    streams = (manifest or {}).get("streams") or {}
    is_tick_or_stream = (
        event_mode in ("quotes", "trades")
        or intrabar == "tick"
        or bool(streams.get("quotes") or streams.get("trades"))
        or str(data_cfg.get("timeframe") or "") in CAP.SUB_MINUTE_TIMEFRAMES
    )

    if is_tick_or_stream:
        base_streaming = 256 * 1024**2 + 64 * 1024**2
        if count <= 0:
            # Single-run streaming Rust engine processes ticks chunk-by-chunk with constant memory.
            return base_streaming + max(0, int(symbols)) * 4 * 1024**2
        workers = min(default_worker_count(), count)
        # Shared-page read-only mmap workspace: physical tick pages are shared across workers.
        return base_streaming + workers * 96 * 1024**2 + count * 16_384

    workers = min(default_worker_count(), count) if count > 0 else 0
    # Dense bar matrix (OHLCV + adjusted + indicators) + sweep DSR summaries.
    bar_matrix = max(0, int(symbols)) * max(0, int(panel_rows)) * 128
    # Cap DSR daily return matrix at daily resolution (<= 10_000 days) rather than raw intraday bars.
    dsr_rows = min(max(0, int(panel_rows)), 10_000)
    return (
        256 * 1024**2
        + bar_matrix
        + workers * 80 * 1024**2
        + count * (4096 + 32 * dsr_rows)
        + min(count, dsr_rows) ** 2 * 16
    )
