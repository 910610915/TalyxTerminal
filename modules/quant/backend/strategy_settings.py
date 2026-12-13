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

from ..native import metrics as M

CAPITAL = 100_000.0
EXCHANGE = {"leverage", "liquidation", "maintenancePct", "shortMaintenancePct", "stopTrigger"}
COSTS = {
    "feePct",
    "makerPct",
    "commissionBps",
    "halfSpreadBps",
    "halfSpreadAbs",
    "slippageBps",
    "impact",
    "volumeCapPct",
    "funding",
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
MARKETS = ("CN", "US", "HK", "CRYPTO_SPOT", "CRYPTO_PERP", "FX")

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
                if name == "funding":
                    if type(item) is not bool:
                        raise ContractError("invalid_input", t("funding is true or false."))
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


def validate_instrument(instrument):
    venue = instrument["venueId"].upper()
    asset_class = instrument["assetClass"]
    market_type = instrument["marketType"]
    symbol = instrument["symbol"]
    if ((asset_class == "crypto" and market_type not in {"spot", "swap"}) or market_type in {"future", "option", "cfd"} or venue.startswith("MT5:")
            or (market_type == "swap" and (asset_class != "crypto"
                or instrument.get("contractOrientation") != "linear"
                or not instrument.get("settle") or instrument["settle"] != instrument.get("quote")
                or not instrument.get("contractSize") or not float(instrument["contractSize"]) > 0
                or instrument.get("expiry") is not None))):
        raise ContractError("unsupported", t("Unsupported research instrument {symbol}.", symbol=symbol))


def infer_market(instrument: dict[str, Any]) -> str:
    """Map Market instrument metadata to one of the 6 strategy market plugin names."""
    venue = str(instrument.get("venueId") or instrument.get("market") or "").upper()
    asset_class = str(instrument.get("assetClass") or "").lower()
    market_type = str(instrument.get("marketType") or "").lower()
    symbol = str(instrument.get("displaySymbol") or instrument.get("symbol") or "").upper()

    if instrument.get("marketType") and instrument.get("venueId"):
        validate_instrument(instrument)
    if symbol.endswith("-SWAP") and not market_type:
        raise ContractError("unsupported", t("Unsupported research instrument {symbol}.", symbol=symbol))
    if venue == "CN" or symbol.startswith("CN:") or symbol.endswith((".SH", ".SZ", ".BJ")):
        return "CN"
    if venue == "HK" or symbol.startswith("HK:") or symbol.endswith(".HK"):
        return "HK"
    if venue == "US" or symbol.startswith("US:"):
        return "US"
    if venue == "FX" or symbol.startswith("FX:") or asset_class in ("fx", "metal", "forex", "precious_metal"):
        return "FX"
    if market_type == "swap":
        return "CRYPTO_PERP"
    if asset_class in ("equity", "fund", "etf", "stock"):
        return "US"
    if asset_class == "crypto" and (market_type == "spot" or venue == "CRYPTO_SPOT"):
        return "CRYPTO_SPOT"
    raise ContractError("unsupported", t("Unsupported research instrument {symbol}.", symbol=symbol))


def defaults_for_market(market: str) -> dict[str, Any]:
    """Return neutral default run settings for one of the 6 strategy markets."""
    m = (market or "US").upper()
    ccy = MARKET_CURRENCY.get(m, "USD")
    base = {
        "capital": 100_000.0 if m in ("CN", "US", "HK") else 10_000.0,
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
            "exchange": {"leverage": 1.0, "liquidation": False, "maintenancePct": 100.0, "stopTrigger": "last"},
            "costs": {"commissionBps": 3.0, "halfSpreadBps": 0.0, "slippageBps": 0.0, "impact": 0.0, "volumeCapPct": None},
        }
    if m in ("US", "HK"):
        return {
            **base,
            "shorting": "allowed",
            "exchange": {"leverage": 2.0, "liquidation": True, "maintenancePct": 25.0, "shortMaintenancePct": 30.0, "stopTrigger": "last"},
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
            "shorting": "allowed",
            "exchange": {"leverage": 20.0, "liquidation": True, "maintenancePct": 1.0, "stopTrigger": "last"},
            "costs": {"commissionBps": 0.0, "halfSpreadBps": 0.0, "slippageBps": 0.0, "impact": 0.0, "volumeCapPct": None},
        }
    # CRYPTO_SPOT
    return {
        **base,
        "shorting": "off",
        "exchange": {"leverage": 1.0, "liquidation": False, "maintenancePct": 100.0, "stopTrigger": "last"},
        "costs": {"feePct": 0.10, "makerPct": 0.10, "halfSpreadBps": 1.0, "slippageBps": 0.0, "impact": M.IMPACT_COEFFICIENT, "volumeCapPct": None},
    }


def effective(market: str, stored: dict[str, Any] | None) -> dict[str, Any]:
    """Merge user-stored ``settings.run`` overrides onto market defaults."""
    out = defaults_for_market(market)
    for key, val in (stored or {}).items():
        if val is None:
            continue
        if key in ("exchange", "costs") and isinstance(val, dict):
            allowed = set(out[key])
            if key == "costs" and market == "FX":
                allowed.add("halfSpreadAbs")
            if set(val) - allowed:
                raise ContractError("invalid_input", t("Unsupported settings for {market}: {fields}.",
                                                       market=market, fields=", ".join(sorted(set(val) - allowed))))
            out[key] = {**out[key], **val}
        else:
            out[key] = copy.deepcopy(val)
    if market != "CRYPTO_PERP" and out["exchange"]["stopTrigger"] != "last":
        raise ContractError("unsupported", t("Mark and index triggers require linear perpetual contracts."))
    if market in ("CN", "CRYPTO_SPOT"):
        if out["shorting"] != "off" or out["exchange"]["leverage"] != 1 or out["exchange"]["liquidation"]:
            raise ContractError("invalid_input", t("This market accepts only unleveraged long positions."))
        out["shorting"] = "off"
        out["exchange"]["leverage"] = 1.0
        out["exchange"]["liquidation"] = False
    out["halted"] = "hold"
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
    markets = {infer_market(inst) for inst in instruments}
    currencies = {inst.get("currency") or inst.get("quote") for inst in instruments}
    calendars = {inst["calendarId"] for inst in instruments}
    if (len(markets) != 1 or len(calendars) != 1 or len(currencies) != 1 or None in currencies
            or (stored.get("currency") and stored["currency"] not in currencies)):
        raise ContractError("unsupported", t("A strategy requires one market, trading calendar and settlement currency."))
    market = next(iter(markets))
    run = effective(market, stored)
    run["currency"] = next(iter(currencies))
    if market == "FX" and len(instruments) == 1 and run["costs"].get("halfSpreadAbs") is None:
        from ..native.strategy_engine.rules import fx_default_spec

        instrument = instruments[0]
        run["costs"]["halfSpreadAbs"] = fx_default_spec(
            instrument.get("column") or instrument["symbol"], currency=run["currency"]).half_spread_abs
    return market, run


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
    margin = market in ("US", "HK", "FX", "CRYPTO_PERP")
    exchange = ["leverage", "liquidation", "maintenancePct"] if margin else []
    if market in ("US", "HK"):
        exchange.append("shortMaintenancePct")
    if market == "CRYPTO_PERP":
        exchange.append("stopTrigger")
    first = instruments[0]
    return {
        "market": market,
        "kind": {"CRYPTO_SPOT": "spot", "CRYPTO_PERP": "perpetual", "FX": "fx"}.get(market, "stock"),
        "currency": defaults["currency"], "run": defaults,
        "timezone": first.get("timezone"), "dayStart": first.get("dayStart"),
        "commission": US_COMMISSION if market == "US" else None,
        "applicable": {"exchange": exchange, "shorting": margin,
                       "benchmark": ["equal" if len(instruments) > 1 else "hold", "symbol", "none"]},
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
