"""Strategy run settings validation and market defaults (E1–E3).

Removed legacy concepts:
- ``heldOutFrom`` (global Holdout removed; use Walk-Forward validation)
- ``halted="close"`` (halted instruments hold their last valid price; never force synthetic fills)
- MT5 CFD ``executionMode`` / ``commissionPerLot`` / multi-venue Nautilus ``accounts``
Preserved execution parameters:
- ``limitThroughTicks``, ``costs.volumeCapPct``, ``costs.impact``, ``fill`` (``nextOpen``/``nextClose``),
  ``shorting``, ``exchange`` (``leverage``, ``liquidation``, ``maintenancePct``, ``shortMaintenancePct``,
  ``stopTrigger``), ``benchmark``, ``riskFree``, and 6 market plugin defaults.
"""
from __future__ import annotations

import copy
import math
import re
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from ..native import metrics as M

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
}
BENCHMARKS = ("hold", "symbol", "equal", "none")
FILLS = ("nextOpen", "nextClose")
RISK_FREE = ("irx", "zero", "fixed")
MARKETS = ("CN", "US", "HK", "CRYPTO_SPOT", "CRYPTO_PERP", "FX", "MT5_CFD")

MARKET_BENCHMARK = {"US": "US:SPY", "CN": "CN:000300.SH", "HK": "HK:02800.HK"}
RISK_FREE_DEFAULT = {"basis": "zero"}
US_COMMISSION = {"perShare": 0.005, "minimum": 1.0, "maximumRate": 0.01}
MARKET_CURRENCY = {
    "US": "USD",
    "CN": "CNY",
    "HK": "HKD",
    "CRYPTO_SPOT": "USDT",
    "CRYPTO_PERP": "USDT",
    "FX": "USD",
    "MT5_CFD": "USD",
}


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
    return out


def validate_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Validate a complete strategy object settings dict (rejecting removed ``heldOutFrom`` and ``halted='close'``)."""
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
    out["data"] = data_cfg
    out["run"] = check(out.get("run") or {})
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
    """Map Market instrument metadata to one of the 7 Strategy market plugin names."""
    # Support legacy shorthand dicts in unit tests that pass only {"market": "US"} or {"symbol": "US:SPY"}
    if not instrument.get("venueId") and not instrument.get("assetClass") and not instrument.get("marketType"):
        explicit = str(instrument.get("market") or "").strip().upper()
        if explicit in MARKETS:
            return explicit
        sym = str(instrument.get("displaySymbol") or instrument.get("symbol") or "").strip().upper()
        if sym.startswith("CN:") or sym.endswith((".SH", ".SZ", ".BJ")):
            return "CN"
        if sym.startswith("HK:") or sym.endswith(".HK"):
            return "HK"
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
    """Return neutral default run settings for one of the 7 Strategy markets."""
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
                "halfSpreadBps": 0.0,
                "slippageBps": 0.0,
                "impact": 0.0,
                "volumeCapPct": None,
                "borrowPct": M.DEFAULT_BORROW_PCT,
                "marginInterestPct": 8.0,
            },
        }
    if m in ("US", "HK"):
        return {
            **base,
            "shorting": "allowed",
            "exchange": {"leverage": 1.0, "liquidation": True, "maintenancePct": 25.0, "shortMaintenancePct": 30.0, "stopTrigger": "last"},
            "costs": {
                "commissionBps": 8.0 if m == "HK" else None,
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


def effective(
    market: str,
    stored: dict[str, Any] | None,
    *,
    markets: list[str] | set[str] | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    """Merge user-stored ``settings.run`` overrides onto market defaults (supports multi-market pools)."""
    all_markets = list(dict.fromkeys([market, *(markets or [])]))
    out = defaults_for_market(market, currency=currency)
    # Build union of allowed exchange/cost keys across all participating markets
    allowed_keys = CAP.allowed_run_keys_for_markets(all_markets)
    # Ensure defaults include any extra market's default keys for multi-market pools
    for other_m in all_markets[1:]:
        other_def = defaults_for_market(other_m, currency=currency)
        for sec in ("exchange", "costs"):
            for k, v in other_def[sec].items():
                out[sec].setdefault(k, v)

    stored_dict = dict(stored or {})
    explicit_max_pos = "maxPosition" in stored_dict and stored_dict["maxPosition"] is not None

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

    if "CRYPTO_PERP" not in all_markets and out["exchange"]["stopTrigger"] != "last":
        raise ContractError("unsupported", t("Mark and index triggers require linear perpetual contracts."))

    # CN & CRYPTO_SPOT default to 1x long-only, and allow opt-in leverage/shorting:
    # if user enables leverage > 1 or shorting == "allowed" without setting liquidation, keep liquidation True.
    lev = float(out["exchange"]["leverage"])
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


def resolve(instruments, stored):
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

    run = effective(primary_market, stored, markets=unique_markets, currency=base_currency)
    run["currency"] = base_currency
    if len(unique_markets) > 1 and not (stored or {}).get("benchmark"):
        run["benchmark"] = {"kind": "equal"}
    if primary_market == "FX" and len(instruments) == 1 and run["costs"].get("halfSpreadAbs") is None:
        from ..native.strategy_engine.rules import fx_default_spec

        instrument = instruments[0]
        run["costs"]["halfSpreadAbs"] = fx_default_spec(
            instrument.get("column") or instrument["symbol"],
            currency=inst_currencies[0],
        ).half_spread_abs
    return primary_market, run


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

    market, defaults = resolve(instruments, {})
    inst_caps = [CAP.classify_instrument(inst) for inst in instruments]
    all_markets = list(dict.fromkeys(c.market for c in inst_caps))
    all_currencies = list(dict.fromkeys(c.currency for c in inst_caps))
    mkt_set = set(all_markets)

    exchange = ["leverage", "liquidation", "maintenancePct"]
    if mkt_set & {"US", "HK", "CN"}:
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
        "commission": US_COMMISSION if market == "US" and len(all_markets) == 1 else None,
        "capabilities": [c.to_dict() for c in inst_caps],
        "reportProjection": projection,
        "notes": notes,
        "applicable": {
            "exchange": exchange,
            "shorting": True,
            "benchmark": ["equal" if len(instruments) > 1 else "hold", "symbol", "none"],
            "costs": sorted(CAP.allowed_run_keys_for_markets(all_markets)["costs"]),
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


def memory_bytes(settings, symbols, panel_rows):
    axes = settings.get("axes")
    count = combinations(axes) if axes else 0
    # Rectangular OHLC, indicators and shared copies. Simultaneous float32
    # returns, excess returns, aligned float64 matrices and the smaller Gram.
    return (256 * 1024**2 + symbols * panel_rows * 512 + min(2, count) * 80 * 1024**2
            + count * (4096 + 96 * panel_rows) + min(count, panel_rows) ** 2 * 16)
