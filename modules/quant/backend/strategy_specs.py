"""Strategy ``InstrumentSpec``, ``EngineConfig``, and frozen extra-series builders (v0.4.0)."""
from __future__ import annotations

import dataclasses
from bisect import bisect_right
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import metrics as M
from ..native.market_facts import instant_ms, released_indices
from ..native.strategy_engine.rules import cfd_spec_from_terms, fx_spec_from_terms
from ..native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    ExecutionMode,
    FundingEvent,
    InstrumentSpec,
    TriggerBasis,
)
from . import market_inputs, strategy_settings
from .allocation_prep import money

DERIVATIVE_SERIES_KINDS: tuple[str, ...] = (
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
)
HK_MIN_COMMISSION_BY_CURRENCY: dict[str, float] = {"HKD": 18.0, "CNY": 15.0, "USD": 2.25}
TW_MIN_COMMISSION_BY_CURRENCY: dict[str, float] = {"TWD": 20.0, "USD": 1.0, "CNY": 5.0}
_CONTRACT_MULTIPLIER_PERP_VENUES: frozenset[str] = frozenset({
    "OKX", "GATE", "GATEIO", "KUCOIN", "BITGET", "DERIBIT", "HTX", "HUOBI", "MEXC", "BITMEX", "CRYPTOCOM",
})


def _is_pos_num(value: Any) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return bool(np.isfinite(v) and v > 0.0)


def _add_footnote(
    footnotes: list[dict[str, Any]] | None,
    *,
    symbol: str,
    iid: str,
    field: str,
    fallback: Any,
    reason: str,
) -> None:
    if footnotes is not None:
        footnotes.append({
            "symbol": symbol,
            "instrumentId": iid,
            "field": field,
            "fallback": fallback,
            "reason": reason,
        })


def _parse_delisted_ns(inst: dict[str, Any], tz_name: str) -> int | None:
    """Parse optional ``delistedAt`` / ``retiredAt`` into UTC epoch nanoseconds (pandas 3.0 safe)."""
    delisted_raw = inst.get("delistedAt") or inst.get("retiredAt")
    if delisted_raw is None:
        return None
    if isinstance(delisted_raw, str) and len(delisted_raw) == 10 and delisted_raw[4:5] == "-":
        d = date.fromisoformat(delisted_raw)
        dt_end = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(tz_name)) + timedelta(days=1)
        return int(dt_end.astimezone(UTC).timestamp()) * 1_000_000_000 - 1
    return instant_ms(delisted_raw) * 1_000_000


def _normalize_cfd_terms(inst: dict[str, Any], terms_item: dict[str, Any] | None) -> dict[str, Any]:
    cfd_terms = dict((terms_item or {}).get("cfd") or {})
    if cfd_terms.get("marginHedged") is None:
        for candidate in (cfd_terms.get("margin_hedged"), (terms_item or {}).get("marginHedged"), inst.get("marginHedged")):
            if candidate is not None:
                cfd_terms["marginHedged"] = candidate
                break
    return cfd_terms


def _validate_cfd_contract_specs(
    cfd_terms: dict[str, Any],
    inst: dict[str, Any],
    t_obj: dict[str, Any],
    unavail: dict[str, Any],
    symbol: str,
    iid: str,
) -> None:
    """D-07: Hard-block MT5_CFD when scale-distorting contractSize or tickValue is unavailable."""
    if not _is_pos_num(cfd_terms.get("contractSize")):
        for cand in (t_obj.get("contractMultiplier"), inst.get("contractSize")):
            if _is_pos_num(cand):
                cfd_terms["contractSize"] = float(cand)
                break
    missing_fields: list[str] = []
    if not _is_pos_num(cfd_terms.get("contractSize")):
        missing_fields.append("contractSize")
    if "tickValue" in unavail and not _is_pos_num(cfd_terms.get("tickValue")):
        missing_fields.append("tickValue")
    if missing_fields:
        raise ContractError(
            "unavailable",
            t(
                "Missing MT5 broker contract specs ({fields}) for {symbol}. "
                "Connect and open MT5 once so Market can cache broker contract specifications, or supply a manual override.",
                fields=", ".join(missing_fields),
                symbol=symbol,
            ),
            details={
                "code": "missing_instrument_spec",
                "market": "MT5_CFD",
                "symbol": symbol,
                "instrumentId": iid,
                "missingFields": missing_fields,
            },
        )


def _record_cfd_footnotes(
    footnotes: list[dict[str, Any]] | None,
    *,
    symbol: str,
    iid: str,
    cfd_terms: dict[str, Any],
    unavail: dict[str, Any],
    terms_item: dict[str, Any] | None,
    swap_enabled: bool,
    price_tick: float,
) -> None:
    if swap_enabled and (
        (cfd_terms.get("swapLong") is None and cfd_terms.get("swapShort") is None)
        or "swap" in unavail
        or "swapRates" in unavail
    ):
        _add_footnote(
            footnotes,
            symbol=symbol,
            iid=iid,
            field="swap",
            fallback="0.0",
            reason=str(unavail.get("swap") or unavail.get("swapRates") or t("Broker overnight swap rates unavailable; defaulted to 0.")),
        )
    if swap_enabled and cfd_terms.get("swapRollover3Days") is None and "swapRollover3Days" in unavail:
        _add_footnote(
            footnotes,
            symbol=symbol,
            iid=iid,
            field="swapRollover3Days",
            fallback="Wednesday (3)",
            reason=str(unavail.get("swapRollover3Days") or t("Triple-swap rollover day unavailable; defaulted to Wednesday.")),
        )
    if cfd_terms.get("point") is None and (terms_item is not None or "point" in unavail or "priceIncrement" in unavail):
        _add_footnote(
            footnotes,
            symbol=symbol,
            iid=iid,
            field="priceTick",
            fallback=price_tick,
            reason=str(unavail.get("priceIncrement") or unavail.get("point") or t("Broker price tick unavailable; defaulted to {value}.", value=price_tick)),
        )


def _build_cfd_spec(
    inst: dict[str, Any],
    symbol: str,
    iid: str,
    run_cfg: dict[str, Any],
    terms_item: dict[str, Any] | None,
    *,
    explicit_costs: set[str] | None = None,
    footnotes: list[dict[str, Any]] | None = None,
) -> InstrumentSpec:
    exchange, costs = run_cfg.get("exchange") or {}, run_cfg.get("costs") or {}
    cfd_terms = _normalize_cfd_terms(inst, terms_item)
    t_obj = terms_item or {}
    unavail = t_obj.get("unavailable") if isinstance(t_obj.get("unavailable"), dict) else {}
    _validate_cfd_contract_specs(cfd_terms, inst, t_obj, unavail, symbol, iid)

    # Q2-15 #13: Preserve None (broker cfd_spread_points fallback) unless caller explicitly set halfSpreadAbs (including 0.0).
    has_spread = costs.get("halfSpreadAbs") is not None and (explicit_costs is None or "halfSpreadAbs" in explicit_costs)
    raw_half_spread = float(costs["halfSpreadAbs"]) if has_spread else None
    swap_enabled = bool(costs.get("swap", True))
    base = cfd_spec_from_terms(
        symbol,
        cfd_terms,
        instrument_id=iid,
        currency=_first_str(inst.get("currency"), inst.get("quote"), run_cfg.get("currency"), default="USD").upper(),
        leverage=float(exchange["leverage"]) if exchange.get("leverage") is not None else None,
        maintenance_margin_rate=_float_opt(exchange, "maintenancePct", 1.0) / 100.0,
        commission_per_lot=_float_opt(costs, "commissionPerLot", 0.0),
        commission_rate=_float_opt(costs, "commissionBps", 0.0) / 10_000.0,
        half_spread_abs=raw_half_spread,
        half_spread_bps=_float_opt(costs, "halfSpreadBps", 0.0),
        slippage_bps=_float_opt(costs, "slippageBps", 0.0),
        swap_enabled=swap_enabled,
    )
    _record_cfd_footnotes(
        footnotes,
        symbol=symbol,
        iid=iid,
        cfd_terms=cfd_terms,
        unavail=unavail,
        terms_item=terms_item,
        swap_enabled=swap_enabled,
        price_tick=base.price_tick,
    )
    base.sector = _first_str(inst.get("sector"), default=base.sector)
    base.calendar_id = _first_str(inst.get("calendarId"), default=base.calendar_id)
    base.timezone = inst.get("timezone") or base.timezone
    base.day_start = inst.get("dayStart") or base.day_start
    if exchange.get("liquidation") is not None:
        base.liquidation_enabled = bool(exchange["liquidation"])
    if costs.get("impact") is not None:
        base.impact_coeff = float(costs["impact"])
    if costs.get("volumeCapPct") is not None:
        base.volume_cap_pct = float(costs["volumeCapPct"])
    base.limit_through_ticks = int(run_cfg.get("limitThroughTicks") or 0)
    base.delisted_at_ns = _parse_delisted_ns(inst, base.timezone) or _parse_delisted_ns(t_obj, base.timezone)
    return base


def _parse_tick_schedule(
    raw: Any,
) -> tuple[tuple[str | None, str | None, bool, tuple[tuple[float | None, float], ...]], ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    phases: list[tuple[str | None, str | None, bool, tuple[tuple[float | None, float], ...]]] = []
    for phase in raw:
        if isinstance(phase, dict):
            start_s = str(phase["effectiveFrom"]) if phase.get("effectiveFrom") else None
            end_s = str(phase["effectiveUntil"]) if phase.get("effectiveUntil") else None
            inclusive = bool(phase.get("inclusiveUpper", True))
            bands_list: list[tuple[float | None, float]] = []
            for b in phase.get("bands") or ():
                if isinstance(b, dict):
                    up_to = float(b["upTo"]) if b.get("upTo") is not None else None
                    bands_list.append((up_to, float(b["increment"])))
                elif isinstance(b, (list, tuple)) and len(b) >= 2:
                    up_to = float(b[0]) if b[0] is not None else None
                    bands_list.append((up_to, float(b[1])))
            if bands_list:
                phases.append((start_s, end_s, inclusive, tuple(bands_list)))
        elif isinstance(phase, (list, tuple)) and len(phase) >= 4:
            start_s = str(phase[0]) if phase[0] else None
            end_s = str(phase[1]) if phase[1] else None
            inclusive = bool(phase[2])
            bands = tuple(
                (float(b[0]) if b[0] is not None else None, float(b[1]))
                for b in (phase[3] or ())
            )
            if bands:
                phases.append((start_s, end_s, inclusive, bands))
    return tuple(phases)


def _needs_statutory_hydration(market: str, item: dict[str, Any] | None) -> bool:
    if market in ("US", "HK", "TW"):
        stock = item.get("stock") if isinstance(item, dict) else None
        return not (isinstance(stock, dict) and bool(stock.get("tickSchedule")))
    if market == "FX":
        return not (isinstance(item, dict) and isinstance(item.get("fx"), dict))
    if market == "CN":
        if not isinstance(item, dict):
            return True
        stock = item.get("stock")
        return not (isinstance(stock, dict) and bool(stock.get("tickSchedule")))
    return False


def _merge_hydrated_item(frozen_item: dict[str, Any] | None, fresh_item: dict[str, Any]) -> dict[str, Any]:
    """Merge freshly fetched windowless Market terms into an in-memory legacy freeze item without mutating disk."""
    if not isinstance(frozen_item, dict):
        return dict(fresh_item)
    merged = {**fresh_item, **frozen_item}
    for key in ("timezone", "dayStart"):
        if merged.get(key) is None and fresh_item.get(key) is not None:
            merged[key] = fresh_item[key]
    fresh_stock = fresh_item.get("stock")
    frozen_stock = frozen_item.get("stock")
    if isinstance(fresh_stock, dict):
        if isinstance(frozen_stock, dict):
            merged_stock = {**fresh_stock, **frozen_stock}
            if fresh_stock.get("tickSchedule"):
                merged_stock["tickSchedule"] = fresh_stock["tickSchedule"]
            if fresh_stock.get("spreadTable"):
                merged_stock["spreadTable"] = fresh_stock["spreadTable"]
            merged["stock"] = merged_stock
        else:
            merged["stock"] = dict(fresh_stock)
    if isinstance(fresh_item.get("fx"), dict):
        merged["fx"] = dict(fresh_item["fx"])
        for key in ("minQuantity", "quantityIncrement", "quantityUnit", "contractMultiplier", "priceIncrement"):
            if merged.get(key) is None and fresh_item.get(key) is not None:
                merged[key] = fresh_item[key]
        if isinstance(merged.get("unavailable"), dict):
            unavail = dict(merged["unavailable"])
            for key in ("minQuantity", "quantityIncrement", "quantityUnit", "contractMultiplier", "priceIncrement"):
                if merged.get(key) is not None:
                    unavail.pop(key, None)
            merged["unavailable"] = unavail
    return merged


def _raise_legacy_terms_unavailable(symbols: list[str], *, cause: BaseException | None = None) -> None:
    err = ContractError(
        "not_found",
        t(
            "Frozen snapshot is missing statutory trading rules for {symbols}, and Market can no longer resolve them. Re-freeze the dataset to run.",
            symbols=", ".join(symbols),
        ),
        details={"code": "legacy_freeze_terms_unavailable", "symbols": list(symbols)},
    )
    if cause is not None:
        raise err from cause
    raise err


async def _fetch_windowless_terms(ctx: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    fetched: dict[str, dict[str, Any]] = {}
    async for items in market_inputs.term_pages(ctx, {"symbols": ids}):
        for item in items:
            if isinstance(item, dict) and item.get("instrumentId"):
                fetched[str(item["instrumentId"])] = item
    return fetched


async def hydrate_terms_by_id(
    ctx: Any,
    instruments: list[dict[str, Any]],
    terms_by_id: dict[str, dict[str, Any]] | None,
    *,
    prehydrated: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """In-memory hydration for legacy freeze snapshots missing ``stock.tickSchedule`` or ``fx`` (Decision 1A).

    Never mutates frozen files on disk (``info.json`` / ``extras/limits.json`` stay byte-identical and
    ``keyHash`` unchanged). If an instrument can no longer be resolved by Market, raises ``ContractError``
    instructing the user to re-freeze instead of falling back to stale static tables.
    """
    merged: dict[str, dict[str, Any]] = dict(terms_by_id or {})
    if isinstance(prehydrated, dict):
        for iid, item in prehydrated.items():
            if isinstance(item, dict):
                merged[str(iid)] = _merge_hydrated_item(merged.get(str(iid)), item)

    missing: list[tuple[str, str, str]] = []  # (instrumentId, display_label, market)
    for inst in instruments:
        iid = str(inst.get("instrumentId") or "")
        if not iid:
            continue
        market = strategy_settings.infer_market(inst)
        if _needs_statutory_hydration(market, merged.get(iid)):
            label = str(inst.get("displaySymbol") or inst.get("symbol") or inst.get("column") or iid)
            missing.append((iid, label, market))

    if not missing:
        return merged if (terms_by_id is not None or merged) else None

    if ctx is None or not hasattr(ctx, "call"):
        return merged if (terms_by_id is not None or merged) else None
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.instruments.terms" not in mock_actions:
        return merged if (terms_by_id is not None or merged) else None

    missing_ids = [iid for iid, _, _ in missing]
    missing_labels = [label for _, label, _ in missing]
    fetched: dict[str, dict[str, Any]] = {}
    try:
        fetched = await _fetch_windowless_terms(ctx, missing_ids)
    except ContractError as exc:
        if exc.code not in ("not_found", "no_data", "unavailable"):
            raise
        if len(missing) == 1:
            _raise_legacy_terms_unavailable(missing_labels, cause=exc)
        # Probe individually when a multi-symbol batch fails so only truly unresolvable symbols are reported.
        failed_labels: list[str] = []
        for iid, label, market in missing:
            try:
                single = await _fetch_windowless_terms(ctx, [iid])
            except ContractError as single_exc:
                if single_exc.code in ("not_found", "no_data", "unavailable"):
                    failed_labels.append(label)
                    continue
                raise
            fresh_one = single.get(iid)
            if fresh_one is None or _needs_statutory_hydration(market, _merge_hydrated_item(merged.get(iid), fresh_one)):
                failed_labels.append(label)
        _raise_legacy_terms_unavailable(failed_labels or missing_labels, cause=exc)

    still_missing: list[str] = []
    for iid, label, market in missing:
        fresh = fetched.get(iid)
        if fresh is not None:
            merged[iid] = _merge_hydrated_item(merged.get(iid), fresh)
        if _needs_statutory_hydration(market, merged.get(iid)):
            still_missing.append(label)

    if still_missing:
        _raise_legacy_terms_unavailable(still_missing)
    return merged


def _build_fx_spec(
    inst: dict[str, Any],
    symbol: str,
    iid: str,
    run_cfg: dict[str, Any],
    terms_item: dict[str, Any] | None,
    *,
    explicit_costs: set[str] | None = None,
    footnotes: list[dict[str, Any]] | None = None,
) -> InstrumentSpec:
    exchange, costs = run_cfg.get("exchange") or {}, run_cfg.get("costs") or {}
    inst_ccy = str(inst.get("currency") or inst.get("quote") or "").strip().upper() or None
    base = fx_spec_from_terms(symbol, terms_item, instrument_id=iid, currency=inst_ccy)
    base.sector = str(inst.get("sector") or base.sector)
    base.calendar_id = str(inst.get("calendarId") or base.calendar_id)
    if inst.get("timezone"):
        base.timezone = str(inst["timezone"])
    if inst.get("dayStart"):
        base.day_start = str(inst["dayStart"])
    terms = terms_item or {}
    unavail = terms.get("unavailable") if isinstance(terms.get("unavailable"), dict) else {}
    if terms.get("priceIncrement") is None and (terms_item is not None or "priceIncrement" in unavail):
        _add_footnote(
            footnotes,
            symbol=symbol,
            iid=iid,
            field="priceTick",
            fallback=base.price_tick,
            reason=str(unavail.get("priceIncrement") or t("Price tick increment unavailable; defaulted to {value}.", value=base.price_tick)),
        )
    base.delisted_at_ns = _parse_delisted_ns(inst, base.timezone) or _parse_delisted_ns(terms, base.timezone)
    has_explicit_spread = (
        costs.get("halfSpreadAbs") is not None
        and (explicit_costs is None or "halfSpreadAbs" in explicit_costs)
    )
    if has_explicit_spread:
        base.half_spread_abs = float(costs["halfSpreadAbs"])
    for src, key, attr, scale in (
        (exchange, "leverage", "leverage", 1.0), (exchange, "maintenancePct", "maintenance_margin_rate", 0.01),
        (costs, "halfSpreadBps", "half_spread_bps", 1.0),
        (costs, "slippageBps", "slippage_bps", 1.0), (costs, "impact", "impact_coeff", 1.0),
        (costs, "volumeCapPct", "volume_cap_pct", 1.0), (costs, "commissionBps", "commission_rate", 1e-4),
    ):
        if src.get(key) is not None:
            setattr(base, attr, float(src[key]) * scale)
    if exchange.get("liquidation") is not None:
        base.liquidation_enabled = bool(exchange["liquidation"])
    base.limit_through_ticks = int(run_cfg.get("limitThroughTicks") or 0)
    return base


def _resolve_order_size(
    market: str,
    symbol: str,
    iid: str,
    inst: dict[str, Any],
    order_size: dict[str, Any],
    terms_item: dict[str, Any] | None,
    *,
    footnotes: list[dict[str, Any]] | None = None,
) -> tuple[float, float, bool, bool]:
    unavail = (terms_item or {}).get("unavailable") if isinstance((terms_item or {}).get("unavailable"), dict) else {}
    if order_size:
        min_qty = float(order_size["minimum"]) if order_size.get("minimum") is not None else 1.0
        qty_step = float(order_size["increment"]) if order_size.get("increment") is not None else min_qty
        return min_qty, qty_step, bool(order_size.get("oddLotSellOnly", market in ("CN", "HK", "TW"))), bool(order_size.get("oddLotSellAll", market in ("CN", "HK", "TW")))
    if market == "CN":
        code_u = symbol.split(":")[-1].upper()
        is_star, is_bse = code_u.startswith(("688", "689")), code_u.endswith(".BJ")
        return (200.0 if is_star else 100.0), (1.0 if (is_star or is_bse) else 100.0), True, True
    if market == "HK":
        if inst.get("boardLot") is not None:
            lot = float(inst["boardLot"])
        else:
            lot = 100.0
            if terms_item is not None or any(k in unavail for k in ("boardLot", "orderSize", "stock", "minQuantity")):
                _add_footnote(
                    footnotes,
                    symbol=symbol,
                    iid=iid,
                    field="boardLot",
                    fallback=100,
                    reason=str(
                        unavail.get("boardLot")
                        or unavail.get("orderSize")
                        or unavail.get("stock")
                        or unavail.get("minQuantity")
                        or t("HK board lot unavailable; defaulted to 100 shares.")
                    ),
                )
        return lot, lot, True, True
    if market == "TW":
        if terms_item is not None or any(k in unavail for k in ("orderSize", "stock", "minQuantity")):
            _add_footnote(
                footnotes,
                symbol=symbol,
                iid=iid,
                field="orderSize",
                fallback=1000,
                reason=str(
                    unavail.get("orderSize")
                    or unavail.get("stock")
                    or unavail.get("minQuantity")
                    or t("Taiwan board lot unavailable; defaulted to 1,000 shares.")
                ),
            )
        return 1000.0, 1000.0, True, True
    if market.startswith("CRYPTO"):
        t_obj = terms_item or {}
        min_qty = float(t_obj["minQuantity"]) if t_obj.get("minQuantity") is not None else 0.001
        qty_step = float(t_obj["quantityIncrement"]) if t_obj.get("quantityIncrement") is not None else min_qty
        return min_qty, qty_step, False, False
    return 1.0, 1.0, False, False


def _resolve_crypto_fee_rate(
    cost_key: str,
    term_key: str,
    costs: dict[str, Any],
    fees_obj: dict[str, Any],
    explicit_costs: set[str] | None,
    fallback: float,
) -> float:
    """Q2-15 #14: Let real venue terms.fees apply unless the user explicitly overrode feePct / makerPct."""
    if explicit_costs is not None:
        if cost_key in explicit_costs and costs.get(cost_key) is not None:
            return float(costs[cost_key]) / 100.0
        if fees_obj.get(term_key) is not None:
            return float(fees_obj[term_key])
        return float(costs[cost_key]) / 100.0 if costs.get(cost_key) is not None else fallback
    if costs.get(cost_key) is not None:
        return float(costs[cost_key]) / 100.0
    return float(fees_obj[term_key]) if fees_obj.get(term_key) is not None else fallback


def _resolve_commission_and_fees(
    market: str,
    costs: dict[str, Any],
    comm_terms: dict[str, Any],
    terms_item: dict[str, Any] | None,
    *,
    inst_currency: str = "",
    explicit_costs: set[str] | None = None,
) -> tuple[float, float, float, float, float, float | None]:
    fees_obj = (terms_item or {}).get("fees") or {}
    default_taker = 0.0005 if market == "CRYPTO_PERP" else (0.001 if market == "CRYPTO_SPOT" else 0.0)
    taker_fee = _resolve_crypto_fee_rate("feePct", "taker", costs, fees_obj, explicit_costs, default_taker)
    maker_fee = _resolve_crypto_fee_rate("makerPct", "maker", costs, fees_obj, explicit_costs, taker_fee)

    # DES-05: Currency-aware HK/TW min commission fallback only when Market stock.commission is absent.
    hk_min = HK_MIN_COMMISSION_BY_CURRENCY.get(inst_currency.upper(), 18.0)
    tw_min = TW_MIN_COMMISSION_BY_CURRENCY.get(inst_currency.upper(), 0.0)
    default_min = {
        "CN": 5.0,
        "HK": hk_min,
        "TW": tw_min,
        "US": strategy_settings.US_COMMISSION["minimum"],
    }.get(market, 0.0)
    user_overrode_comm = (
        costs.get("commissionBps") is not None
        and (
            (explicit_costs is not None and "commissionBps" in explicit_costs)
            or (
                explicit_costs is None
                and (
                    not comm_terms
                    or (market == "US" and _float_opt(comm_terms, "rate", 0.0) == 0.0)
                )
            )
        )
    )
    if user_overrode_comm:
        comm_rate = float(costs["commissionBps"]) / 10_000.0
        if comm_rate == 0.0 or market == "US":
            return taker_fee, maker_fee, comm_rate, 0.0, 0.0, None
        comm_min = _float_opt(comm_terms, "minimum", default_min)
        comm_max = float(comm_terms["maximumRate"]) if comm_terms.get("maximumRate") is not None else None
        return taker_fee, maker_fee, comm_rate, 0.0, comm_min, comm_max
    if comm_terms:
        comm_rate = _float_opt(comm_terms, "rate", 0.0)
        comm_per_share = _float_opt(comm_terms, "perShare", 0.0)
        comm_min = _float_opt(comm_terms, "minimum", 0.0)
        comm_max = float(comm_terms["maximumRate"]) if comm_terms.get("maximumRate") is not None else None
        return taker_fee, maker_fee, comm_rate, comm_per_share, comm_min, comm_max
    comm_rate = float(costs["commissionBps"]) / 10_000.0 if costs.get("commissionBps") is not None else 0.0
    default_per_share = strategy_settings.US_COMMISSION["perShare"] if (market == "US" and comm_rate == 0.0) else 0.0
    comm_per_share = default_per_share
    comm_min = default_min
    comm_max = strategy_settings.US_COMMISSION["maximumRate"] if market == "US" else None
    return taker_fee, maker_fee, comm_rate, comm_per_share, comm_min, comm_max


def _extract_tax_terms(taxes: list[dict[str, Any]], inst_ccy_u: str) -> tuple[tuple[Any, ...], float | None, str]:
    tax_ccy_u = next((str(row["taxCurrency"]).strip().upper() for row in taxes if row.get("taxCurrency")), inst_ccy_u)
    tax_rows = tuple(
        (str(r["effectiveFrom"]), str(r["effectiveUntil"]) if r.get("effectiveUntil") else None,
         float(r.get("buyRate") or 0.0), float(r.get("sellRate") or 0.0), float(r["roundUpTo"]) if r.get("roundUpTo") else None)
        for r in taxes
    )
    fallback_round = float(taxes[-1]["roundUpTo"]) if taxes and taxes[-1].get("roundUpTo") else None
    active_round = next((float(r["roundUpTo"]) for r in reversed(taxes) if not r.get("effectiveUntil") and r.get("roundUpTo")), fallback_round)
    return tax_rows, active_round, tax_ccy_u


def _float_opt(mapping: dict[str, Any], key: str, default: float) -> float:
    val = mapping.get(key)
    return float(val) if val is not None else default


def _first_str(*values: Any, default: str = "") -> str:
    for v in values:
        if v:
            return str(v)
    return default


def _validate_perp_contract_multiplier(
    market: str,
    symbol: str,
    iid: str,
    inst: dict[str, Any],
    t_obj: dict[str, Any],
    unavail: dict[str, Any],
    terms_item: dict[str, Any] | None,
    terms_checked: bool,
) -> None:
    """D-07: Hard-block CRYPTO_PERP when contractMultiplier is unavailable or missing on non-1:1 contract venues."""
    if market != "CRYPTO_PERP":
        return
    if _is_pos_num(t_obj.get("contractMultiplier")) or _is_pos_num(inst.get("contractSize")):
        return
    venue_u = str(inst.get("venueId") or "").split(":")[0].strip().upper()
    mult_flagged_unavail = any(k in unavail for k in ("contractMultiplier", "contractSize"))
    if mult_flagged_unavail or ((terms_item is not None or terms_checked) and venue_u in _CONTRACT_MULTIPLIER_PERP_VENUES):
        raise ContractError(
            "unavailable",
            t(
                "Missing perpetual contract multiplier (contractMultiplier) for {symbol}. "
                "Refresh Market instrument metadata before running so position sizing and P&L scale accurately.",
                symbol=symbol,
            ),
            details={
                "code": "missing_instrument_spec",
                "market": "CRYPTO_PERP",
                "symbol": symbol,
                "instrumentId": iid,
                "missingFields": ["contractMultiplier"],
            },
        )


def _build_standard_spec(
    market: str,
    symbol: str,
    iid: str,
    inst: dict[str, Any],
    run_cfg: dict[str, Any],
    terms_item: dict[str, Any] | None,
    *,
    explicit_costs: set[str] | None = None,
    footnotes: list[dict[str, Any]] | None = None,
    terms_checked: bool = False,
) -> InstrumentSpec:
    exchange, costs = run_cfg.get("exchange") or {}, run_cfg.get("costs") or {}
    t_obj = terms_item or {}
    unavail = t_obj.get("unavailable") if isinstance(t_obj.get("unavailable"), dict) else {}
    stock_terms = t_obj.get("stock") or {}
    inst_ccy_u = _first_str(inst.get("currency"), inst.get("quote"), run_cfg.get("currency"), strategy_settings.MARKET_CURRENCY.get(market), default="USD").upper()
    tax_rows, active_tax_rounding, tax_ccy_u = _extract_tax_terms(stock_terms.get("taxes") or [], inst_ccy_u)
    default_tz = {"CN": "Asia/Shanghai", "HK": "Asia/Hong_Kong", "TW": "Asia/Taipei", "US": "America/New_York"}.get(market, "UTC")
    tz = _first_str(t_obj.get("timezone"), stock_terms.get("timezone"), inst.get("timezone"), default=default_tz)
    day_start = _first_str(inst.get("dayStart"), t_obj.get("dayStart"), stock_terms.get("dayStart"), default="00:00")
    asset_class = _first_str(inst.get("assetClass"), default="crypto" if market.startswith("CRYPTO") else "equity").lower()

    _validate_perp_contract_multiplier(market, symbol, iid, inst, t_obj, unavail, terms_item, terms_checked)
    min_qty, qty_step, odd_sell_only, odd_sell_all = _resolve_order_size(
        market, symbol, iid, inst, stock_terms.get("orderSize") or {}, terms_item, footnotes=footnotes,
    )
    taker_fee, maker_fee, comm_rate, comm_per_share, comm_min, comm_max = _resolve_commission_and_fees(
        market, costs, stock_terms.get("commission") or {}, terms_item,
        inst_currency=inst_ccy_u, explicit_costs=explicit_costs,
    )
    tick_schedule = _parse_tick_schedule(stock_terms.get("tickSchedule"))
    settlement = stock_terms.get("settlement") or {}
    sell_after_days = (
        int(settlement["sellAfterTradingDays"])
        if settlement.get("sellAfterTradingDays") is not None
        else (1 if market == "CN" else 0)
    )
    is_fund = asset_class in ("fund", "etf")
    default_tick = 0.001 if (market == "CN" and is_fund) else 0.01
    if t_obj.get("priceIncrement") is None and not tick_schedule and (terms_item is not None or "priceIncrement" in unavail):
        _add_footnote(
            footnotes,
            symbol=symbol,
            iid=iid,
            field="priceTick",
            fallback=default_tick,
            reason=str(unavail.get("priceIncrement") or t("Price tick increment unavailable; defaulted to {value}.", value=default_tick)),
        )
    lev = _float_opt(exchange, "leverage", 1.0)
    # DES-01: Default liquidation=True whenever leverage > 1 or shorting == "allowed".
    default_liq = market not in ("CN", "CRYPTO_SPOT") or lev > 1.0 or run_cfg.get("shorting") == "allowed"
    liq_enabled = bool(exchange["liquidation"]) if exchange.get("liquidation") is not None else default_liq
    delisted = _parse_delisted_ns(inst, tz) or _parse_delisted_ns(t_obj, tz)

    return InstrumentSpec(
        symbol=symbol, instrument_id=iid, market=market, asset_class=asset_class, currency=inst_ccy_u,
        timezone=tz, day_start=day_start, calendar_id=_first_str(inst.get("calendarId"), default="24_7"),
        min_qty=min_qty, qty_step=qty_step, odd_lot_sell_only=odd_sell_only, odd_lot_sell_all=odd_sell_all,
        price_tick=_float_opt(t_obj, "priceIncrement", default_tick),
        contract_multiplier=_float_opt(t_obj, "contractMultiplier", _float_opt(inst, "contractSize", 1.0)),
        spread_table=_first_str(stock_terms.get("spreadTable"), default="01"),
        sell_after_trading_days=sell_after_days,
        tick_schedule=tick_schedule,
        stamp_duty_enabled=bool(tax_rows) if stock_terms else (not is_fund),
        sector=_first_str(inst.get("sector"), default="Unknown"),
        delisted_at_ns=delisted,
        leverage=lev,
        maintenance_margin_rate=_float_opt(exchange, "maintenancePct", 0.5 if market == "CRYPTO_PERP" else 25.0) / 100.0,
        short_maintenance_rate=_float_opt(exchange, "shortMaintenancePct", 30.0) / 100.0,
        liquidation_enabled=liq_enabled,
        maker_fee=maker_fee, taker_fee=taker_fee, commission_rate=comm_rate, commission_per_share=comm_per_share,
        commission_min=comm_min, commission_max_rate=comm_max,
        half_spread_bps=_float_opt(costs, "halfSpreadBps", 0.0), half_spread_abs=_float_opt(costs, "halfSpreadAbs", 0.0),
        slippage_bps=_float_opt(costs, "slippageBps", 0.0), impact_coeff=_float_opt(costs, "impact", 0.0),
        volume_cap_pct=float(costs["volumeCapPct"]) if costs.get("volumeCapPct") is not None else None,
        limit_through_ticks=int(_float_opt(run_cfg, "limitThroughTicks", 0.0)),
        borrow_rate_annual=_float_opt(costs, "borrowPct", 0.3) / 100.0,
        margin_interest_rate_annual=_float_opt(costs, "marginInterestPct", 6.0) / 100.0,
        tax_schedule=tax_rows, tax_rounding=active_tax_rounding, tax_currency=tax_ccy_u,
    )


def _spec_from_instrument(
    inst: dict[str, Any],
    run_cfg: dict[str, Any],
    terms_item: dict[str, Any] | None = None,
    *,
    explicit_costs: set[str] | None = None,
    footnotes: list[dict[str, Any]] | None = None,
    terms_checked: bool = False,
) -> InstrumentSpec:
    """Build an ``InstrumentSpec`` from frozen instrument info + Market ``terms`` + user run settings."""
    market = strategy_settings.infer_market(inst)
    symbol = inst["column"]
    iid = str(inst.get("instrumentId") or symbol)
    if market == "MT5_CFD":
        return _build_cfd_spec(inst, symbol, iid, run_cfg, terms_item, explicit_costs=explicit_costs, footnotes=footnotes)
    if market == "FX":
        return _build_fx_spec(inst, symbol, iid, run_cfg, terms_item, explicit_costs=explicit_costs, footnotes=footnotes)
    return _build_standard_spec(
        market, symbol, iid, inst, run_cfg, terms_item,
        explicit_costs=explicit_costs, footnotes=footnotes, terms_checked=terms_checked,
    )


def build_engine_config(
    eff_run: dict[str, Any],
    *,
    annualization: int,
    risk_free_per_day: Any = 0.0,
) -> EngineConfig:
    """Construct ``EngineConfig`` via canonical ``ExecutionMode.from_run_settings``."""
    mode = ExecutionMode.from_run_settings(eff_run)
    return EngineConfig.with_mode(
        mode,
        initial_capital=float(eff_run["capital"]),
        currency=str(eff_run["currency"]),
        fill_mode=str(eff_run["fill"]),
        shorting=str(eff_run["shorting"]),
        max_position=float(eff_run["maxPosition"]),
        funding_enabled=bool((eff_run.get("costs") or {}).get("funding", True)),
        swap_enabled=bool((eff_run.get("costs") or {}).get("swap", True)),
        liquidation_enabled=bool((eff_run.get("exchange") or {}).get("liquidation", True)),
        annualization=int(annualization),
        default_trigger_basis=TriggerBasis.parse((eff_run.get("exchange") or {}).get("stopTrigger")),
        risk_free_per_day=risk_free_per_day,
        latency_ms=float(eff_run.get("latencyMs") or 0.0),
        throttle_ms=float(eff_run.get("throttleMs") or 0.0),
        min_price_delta=float(eff_run.get("minPriceDelta") or 0.0),
        min_trade_size=float(eff_run.get("minTradeSize") or 0.0),
    )


def _parse_causal_rows(rows: Any, *, value_only: bool = False) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    parsed: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict) or r.get("time") is None:
            continue
        if value_only and "value" not in r:
            continue
        t_ns = int(r["time"]) * 1_000_000
        k_ns = int(r.get("knownAt") or r["time"]) * 1_000_000
        rec = {"value": float(r["value"])} if value_only else {k: v for k, v in r.items() if k not in ("time", "knownAt")}
        rec["time_ns"] = t_ns
        rec["known_ns"] = k_ns
        parsed.append(rec)
    parsed.sort(key=lambda item: item["known_ns"])
    return parsed


_REFERENCE_SERIES_KINDS: tuple[str, ...] = ("mark", "index", "premium")


def _parse_reference_causal_rows(rows: Any) -> list[dict[str, Any]]:
    """Parse mark/index/premium OHLC bar records with strictly causal ``known_ns`` (``closeTime``)."""
    if not isinstance(rows, list):
        return []
    parsed: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict) or r.get("time") is None:
            continue
        t_ns = int(r["time"]) * 1_000_000
        raw_known = r.get("knownAt")
        if raw_known is None:
            raw_known = r.get("closeTime")
        if raw_known is None:
            raw_known = r["time"]
        k_ns = int(raw_known) * 1_000_000
        rec = {k: v for k, v in r.items() if k not in ("time", "knownAt", "closeTime")}
        rec["time_ns"] = t_ns
        rec["known_ns"] = k_ns
        parsed.append(rec)
    parsed.sort(key=lambda item: item["known_ns"])
    return parsed


def load_extra_series_from_freeze(freeze_store: Any, freeze_id: str) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Load frozen derivative, reference OHLC & derived_value extras into causal nanosecond-sorted records."""
    if freeze_store is None or not freeze_id:
        return {}
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for kind in DERIVATIVE_SERIES_KINDS:
        payload = freeze_store.read_extra(freeze_id, kind)
        by_inst = (payload or {}).get("byInstrument") if isinstance(payload, dict) else None
        if not isinstance(by_inst, dict):
            continue
        bucket = {str(iid): recs for iid, rows in by_inst.items() if (recs := _parse_causal_rows(rows))}
        if bucket:
            out[kind] = bucket

    for kind in _REFERENCE_SERIES_KINDS:
        payload = freeze_store.read_extra(freeze_id, kind)
        by_inst = (payload or {}).get("byInstrument") if isinstance(payload, dict) else None
        if not isinstance(by_inst, dict):
            continue
        bucket = {str(iid): recs for iid, rows in by_inst.items() if (recs := _parse_reference_causal_rows(rows))}
        if bucket:
            out[kind] = bucket

    derived_payload = freeze_store.read_extra(freeze_id, "derived_value")
    derived_by_alias = (derived_payload or {}).get("byInstrument") if isinstance(derived_payload, dict) else None
    if isinstance(derived_by_alias, dict):
        for alias, spec_obj in derived_by_alias.items():
            if not isinstance(spec_obj, dict):
                continue
            by_inst = spec_obj.get("byInstrument") or {}
            bucket = {str(iid): recs for iid, rows in by_inst.items() if (recs := _parse_causal_rows(rows, value_only=True))}
            if bucket:
                out[f"derived:{alias}"] = bucket
                provider, key = spec_obj.get("provider"), spec_obj.get("key")
                if provider and key and f"{provider}.{key}" != alias:
                    out[f"derived:{provider}.{key}"] = bucket
    return out


def resolve_tick_risk_free(
    freeze_store: Any,
    rf_spec: dict[str, Any] | None,
    annualization: int,
    freeze_id: str | None,
    *,
    daily_close_ms: np.ndarray | None = None,
    fallback_freeze_id: str | None = None,
) -> tuple[float | np.ndarray, dict[str, Any]]:
    """Resolve risk-free rate (``zero``, ``fixed``, or frozen ``^IRX``) for pure-tick runs."""
    spec = rf_spec if isinstance(rf_spec, dict) else {"basis": "zero"}
    basis = str(spec.get("basis") or "zero")
    ann = float(max(1, int(annualization)))
    if basis == "zero":
        return 0.0, {"basis": "zero", "label": t("zero")}
    if basis == "fixed":
        pct = float(spec.get("pct") or 0.0)
        return pct / 100.0 / ann, {"basis": "fixed", "pct": pct, "label": t("{pct}% fixed", pct=f"{pct:g}")}

    material = None
    if freeze_store is not None:
        for fid in (freeze_id, fallback_freeze_id):
            if fid:
                material = freeze_store.read_extra(fid, "riskFree")
                if material is not None:
                    break
    rows = (((material or {}).get("byInstrument") or {}).get("^IRX") or {}).get("rows") or []
    if not rows:
        raise ContractError("no_data", t("The freeze has no Treasury bill rates."))
    rf_info = {"basis": "irx", "label": t("13-week T-bill (^IRX)"), "observations": len(rows)}
    if daily_close_ms is not None and len(daily_close_ms) > 0:
        pos = released_indices([int(r["knownAt"]) for r in rows], np.asarray(daily_close_ms, dtype=np.int64))
        if np.any(pos < 0):
            raise ContractError("no_data", t("No Treasury bill rate was known at the first close."))
        values = np.array([float(r["close"]) for r in rows], dtype=np.float64)[pos] / 100.0 / ann
        return values, rf_info
    closes = np.array([float(r["close"]) for r in rows], dtype=np.float64)
    return float(np.mean(closes)) / 100.0 / ann, rf_info


def _tick_daily_close_ms(res: Any) -> tuple[np.ndarray | None, list[date]]:
    daily_times = getattr(res, "daily_times_ns", None)
    if daily_times is None or len(daily_times) == 0:
        return None, []
    raw_close_ns = getattr(res, "daily_close_times_ns", None)
    use_close = raw_close_ns is not None and len(raw_close_ns) == len(daily_times)
    close_ms = np.asarray(raw_close_ns if use_close else daily_times, dtype=np.int64) // 1_000_000
    sids = getattr(res, "daily_session_ids", None)
    if sids is not None and len(sids) == len(daily_times):
        days = [date.fromordinal(int(o)) for o in sids.tolist()]
    else:
        days = [datetime.fromtimestamp(int(t_ns) / 1_000_000_000.0, tz=UTC).date() for t_ns in daily_times.tolist()]
    return close_ms, days


def resolve_tick_benchmark(
    freeze_store: Any,
    bench_spec: dict[str, Any] | None,
    res: Any,
    freeze_id: str | None,
    *,
    account_currency: str | None = None,
) -> tuple[pd.Series | None, str | None, str]:
    """Align frozen symbol benchmark prices onto a pure-tick run's daily timeline (with prior close & FX)."""
    from .strategy_inputs_market import align_symbol_benchmark_series

    spec = bench_spec if isinstance(bench_spec, dict) else {"kind": "none"}
    mode = str(spec.get("kind") or "none")
    if mode == "none":
        return None, t("No benchmark"), "none"
    if mode != "symbol":
        return None, None, mode
    symbol = str(spec.get("symbol") or "").strip()
    close_ms, days = _tick_daily_close_ms(res)
    if not symbol or freeze_store is None or not freeze_id or close_ms is None:
        return None, symbol or None, "symbol"
    first_open_ms: int | None = None
    bar_opens = getattr(res, "bar_open_times_ns", None)
    if bar_opens is not None and len(bar_opens) > 0:
        first_open_ms = int(bar_opens[0]) // 1_000_000
    eff_acct_ccy = account_currency or getattr(res, "currency", None)
    series = align_symbol_benchmark_series(
        freeze_store,
        freeze_id,
        symbol,
        close_ms,
        days,
        account_currency=eff_acct_ccy,
        first_open_ms=first_open_ms,
    )
    return series, symbol, mode


def prepare_tick_report_context(
    freeze_store: Any,
    freeze_id: str | None,
    eff_run: dict[str, Any],
    res: Any,
    cfg: EngineConfig,
) -> tuple[EngineConfig, dict[str, Any], pd.Series | None, str | None, str]:
    """Resolve daily-aligned ``^IRX`` risk-free rate and symbol benchmark for pure-tick report building."""
    rf_spec = eff_run.get("riskFree") or {"basis": "zero"}
    close_ms, _ = _tick_daily_close_ms(res)
    rf_val, rf_info = resolve_tick_risk_free(
        freeze_store, rf_spec, cfg.annualization, freeze_id, daily_close_ms=close_ms
    )
    report_cfg = dataclasses.replace(cfg, risk_free_per_day=rf_val)
    daily_returns = getattr(res, "daily_returns", ())
    if rf_spec.get("basis") == "irx" and isinstance(rf_val, np.ndarray) and len(daily_returns) == len(rf_val) and len(rf_val) > 1:
        res.stats["sharpe"] = M.sharpe(daily_returns, cfg.annualization, rf_val)
        res.stats["sortino"] = M.sortino(daily_returns, cfg.annualization, rf_val)
    acct_ccy = eff_run.get("currency") or cfg.currency
    bench_prices, bench_label, bench_mode = resolve_tick_benchmark(
        freeze_store, eff_run.get("benchmark"), res, freeze_id, account_currency=acct_ccy
    )
    return report_cfg, rf_info, bench_prices, bench_label, bench_mode


def build_tick_specs_and_config(
    freeze_store: Any,
    freeze_id: str,
    run_cfg: dict[str, Any],
    *,
    terms_by_id: dict[str, dict[str, Any]] | None = None,
    fallback_freeze_id: str | None = None,
) -> tuple[list[InstrumentSpec], EngineConfig, dict[str, Any], dict[str, Any]]:
    """Build specs + ``EngineConfig`` for pure tick/trade v3 freezes without loading bars."""
    row = freeze_store.get(freeze_id)
    if row is None:
        raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
    info = dict(row["meta"])
    instruments = info.get("instruments") or []
    _, eff_run = strategy_settings.resolve(instruments, run_cfg, terms_by_id=terms_by_id)
    explicit_costs = (
        {k for k, v in (run_cfg.get("costs") or {}).items() if v is not None}
        if isinstance(run_cfg, dict)
        else set()
    )
    footnotes: list[dict[str, Any]] = []
    specs = [
        _spec_from_instrument(
            inst,
            eff_run,
            (terms_by_id or {}).get(inst.get("instrumentId") or ""),
            explicit_costs=explicit_costs,
            footnotes=footnotes,
            terms_checked=terms_by_id is not None,
        )
        for inst in instruments
    ]
    info["specFootnotes"] = footnotes
    ann = int(info.get("dailyAnnualization") or info.get("annualization") or 252)
    rf_per_day, _ = resolve_tick_risk_free(
        freeze_store,
        eff_run.get("riskFree") or {"basis": "zero"},
        ann,
        freeze_id,
        fallback_freeze_id=fallback_freeze_id,
    )
    cfg = build_engine_config(eff_run, annualization=ann, risk_free_per_day=rf_per_day)
    return specs, cfg, info, eff_run


def _usd_fx_series(fx_by_pair: dict[str, Any], code_raw: str) -> tuple[list[int], list[float]] | None:
    """Return sorted ``(known_ns_list, usd_per_unit_list)`` for ``code_raw``, or ``None`` if unavailable."""
    code = money(code_raw)
    if not code or code == "USD":
        return [0], [1.0]
    candidates = [code]
    if code == "CNH":
        candidates.append("CNY")
    elif code == "CNY":
        candidates.append("CNH")
    for cand in candidates:
        entry = fx_by_pair.get(f"FX:{cand}_USD")
        rows = entry.get("rows") if isinstance(entry, dict) else None
        if not rows:
            continue
        invert = bool(entry.get("invert"))
        pts: list[tuple[int, float]] = []
        for row in rows:
            close_v = float(row["close"])
            if close_v <= 0.0:
                continue
            rate = (1.0 / close_v) if invert else close_v
            known_ns = int(row.get("knownAt") if row.get("knownAt") is not None else row.get("closeAt", 0)) * 1_000_000
            pts.append((known_ns, rate))
        if pts:
            pts.sort(key=lambda item: item[0])
            return [p[0] for p in pts], [p[1] for p in pts]
    return None


def _lookup_causal_fx(series: tuple[list[int], list[float]] | None, ts_ns: int) -> float | None:
    if series is None:
        return None
    times, vals = series
    if len(times) == 1 and times[0] == 0:
        return vals[0]
    idx = bisect_right(times, ts_ns) - 1
    if idx < 0:
        return None
    return vals[idx]


def _resolve_margin_fx_series(
    fx_by_pair: dict[str, Any],
    sp: InstrumentSpec,
    inst_ccy: str,
    acct_ccy: str,
    margin_ccy: str,
) -> tuple[list[int], list[float]] | None:
    if margin_ccy in (inst_ccy, acct_ccy):
        return None
    margin_ser = _usd_fx_series(fx_by_pair, margin_ccy)
    is_base_margin = bool(
        sp.market == "MT5_CFD"
        and sp.cfd_currency_base
        and margin_ccy == money(sp.cfd_currency_base)
    )
    # Q2-12 #4: Match bar-mode margin FX semantics: fall back to live price * fx in Rust when margin_ccy == cfd_currency_base;
    # fail loudly if an unrelated third margin currency is missing.
    if margin_ser is None and not is_base_margin:
        raise ContractError("no_data", t("No exchange rate is available for {code} and {base}.", code=margin_ccy, base=acct_ccy))
    return margin_ser


def _build_symbol_fx_events(
    fx_by_pair: dict[str, Any],
    sp: InstrumentSpec,
    acct_ccy: str,
    base_series: tuple[list[int], list[float]],
) -> list[dict[str, Any]]:
    inst_ccy = money(sp.currency)
    tax_ccy = money(sp.tax_currency) if sp.tax_currency else inst_ccy
    margin_ccy = money(sp.cfd_currency_margin) if (sp.market == "MT5_CFD" and sp.cfd_currency_margin) else inst_ccy
    if inst_ccy == acct_ccy and tax_ccy == acct_ccy and margin_ccy == acct_ccy:
        return []
    inst_ser = _usd_fx_series(fx_by_pair, inst_ccy)
    if inst_ser is None:
        return []
    tax_ser = _usd_fx_series(fx_by_pair, tax_ccy) if tax_ccy != inst_ccy else None
    margin_ser = _resolve_margin_fx_series(fx_by_pair, sp, inst_ccy, acct_ccy, margin_ccy)
    ts_union = set(inst_ser[0]) | set(base_series[0])
    for opt in (tax_ser, margin_ser):
        if opt is not None:
            ts_union.update(opt[0])
    ts_union.discard(0)
    out: list[dict[str, Any]] = []
    for ts_ns in sorted(ts_union or {0}):
        u_inst = _lookup_causal_fx(inst_ser, ts_ns)
        u_base = _lookup_causal_fx(base_series, ts_ns)
        if u_inst is None or u_base is None or u_base <= 0.0:
            continue
        ev: dict[str, Any] = {"time_ns": ts_ns, "fx_rate": u_inst / u_base}
        if tax_ser is not None and (u_tax := _lookup_causal_fx(tax_ser, ts_ns)) is not None:
            ev["tax_fx_rate"] = u_tax / u_base
        if margin_ser is not None and (u_margin := _lookup_causal_fx(margin_ser, ts_ns)) is not None:
            ev["margin_fx_rate"] = u_margin / u_base
        elif margin_ccy == acct_ccy and inst_ccy != acct_ccy:
            ev["margin_fx_rate"] = 1.0
        # When is_base_margin and margin_ser is None, intentionally omit margin_fx_rate so Rust derives live_price * fx_rate.
        out.append(ev)
    return out


def _build_tick_fx_events(
    fx_by_pair: dict[str, Any],
    specs: list[InstrumentSpec],
    acct_ccy: str,
) -> list[list[dict[str, Any]]] | None:
    if not fx_by_pair:
        return None
    base_series = _usd_fx_series(fx_by_pair, acct_ccy)
    if base_series is None:
        return None
    per_sym = [_build_symbol_fx_events(fx_by_pair, sp, acct_ccy, base_series) for sp in specs]
    return per_sym if any(per_sym) else None


def _build_tick_funding_events(
    funding_by_inst: dict[str, Any],
    specs: list[InstrumentSpec],
) -> list[list[FundingEvent]] | None:
    if not funding_by_inst:
        return None
    per_sym: list[list[FundingEvent]] = [[] for _ in specs]
    for s, sp in enumerate(specs):
        raw_fe = funding_by_inst.get(sp.instrument_id) or funding_by_inst.get(sp.symbol) or []
        for ev in raw_fe:
            if not isinstance(ev, dict) or ev.get("time") is None:
                continue
            t_ns = int(ev["time"]) * 1_000_000
            raw_mark = ev.get("mark")
            mk = float(raw_mark) if raw_mark is not None else float("nan")
            per_sym[s].append(FundingEvent(symbol_idx=s, time_ns=t_ns, rate=float(ev["rate"]), mark_price=mk))
        per_sym[s].sort(key=lambda item: item.time_ns)
    return per_sym if any(per_sym) else None


def _parse_tick_ca_row(
    symbol_idx: int,
    act: dict[str, Any],
    cal_sessions: dict[str, Any],
) -> CorporateAction | None:
    ex_date = str(act.get("exDate") or act.get("date") or "")[:10]
    if not ex_date:
        return None
    ex_ord = date.fromisoformat(ex_date).toordinal()
    bounds = cal_sessions.get(ex_date)
    ex_ns = int(bounds[0]) * 1_000_000 if (isinstance(bounds, (list, tuple)) and bounds and bounds[0] is not None) else (ex_ord - 719_163) * 86_400_000_000_000
    if act.get("knownAt") is not None:
        ex_ns = max(ex_ns, instant_ms(act["knownAt"]) * 1_000_000)
    is_factor_only = bool(act.get("factorOnly")) or (
        act.get("dividendFactor") is not None and act.get("ratio") is None and act.get("cashDividend") is None
    )
    split_ratio = float(
        (act.get("splitFactor") or act.get("ratio") or act.get("splitRatio") or 1.0)
        if is_factor_only
        else (act.get("ratio") or act.get("splitRatio") or act.get("splitFactor") or 1.0)
    )
    cash_div = 0.0 if is_factor_only else float(act.get("cashDividend") or act.get("dividend") or 0.0)
    return CorporateAction(
        symbol_idx=symbol_idx,
        ex_date=ex_date,
        ex_session_id=ex_ord,
        ex_time_ns=ex_ns,
        split_ratio=split_ratio,
        cash_dividend=cash_div,
        dividend_factor=float(act.get("dividendFactor") or 1.0),
    )


def _build_tick_corporate_actions(
    ca_by_inst: dict[str, Any],
    specs: list[InstrumentSpec],
    calendars: dict[str, Any],
) -> list[list[CorporateAction]] | None:
    if not ca_by_inst:
        return None
    per_sym: list[list[CorporateAction]] = [[] for _ in specs]
    for s, sp in enumerate(specs):
        raw_acts = ca_by_inst.get(sp.instrument_id) or ca_by_inst.get(sp.symbol) or []
        cal_sessions = (calendars.get(sp.calendar_id) or {}).get("sessions") or {}
        for act in raw_acts:
            if not isinstance(act, dict):
                continue
            parsed = _parse_tick_ca_row(s, act, cal_sessions)
            if parsed is not None:
                per_sym[s].append(parsed)
        per_sym[s].sort(key=lambda item: (item.ex_time_ns, item.ex_session_id))
    return per_sym if any(per_sym) else None


def _build_tick_session_boundaries(
    specs: list[InstrumentSpec],
    calendars: dict[str, Any],
) -> list[list[dict[str, Any]]] | None:
    if not calendars:
        return None
    per_sym: list[list[dict[str, Any]]] = [[] for _ in specs]
    for s, sp in enumerate(specs):
        cal_obj = calendars.get(sp.calendar_id) or {}
        sessions = cal_obj.get("sessions") or {}
        if not isinstance(sessions, dict) or not sessions:
            continue
        sorted_items = sorted(
            (str(day)[:10], bounds)
            for day, bounds in sessions.items()
            if isinstance(bounds, (list, tuple)) and len(bounds) >= 2
        )
        if not sorted_items:
            continue
        ordinals = [date.fromisoformat(day).toordinal() for day, _ in sorted_items]
        for idx, ((_day, bounds), day_ord) in enumerate(zip(sorted_items, ordinals, strict=True)):
            interest_days = max(1, ordinals[idx + 1] - day_ord) if idx + 1 < len(ordinals) else 1
            open_ns = int(bounds[0]) * 1_000_000
            close_ns = int(bounds[1]) * 1_000_000
            per_sym[s].append({"time_ns": open_ns, "session_id": day_ord, "is_open": True, "interest_days": interest_days})
            per_sym[s].append({"time_ns": close_ns, "session_id": day_ord, "is_open": False, "interest_days": interest_days})
        per_sym[s].sort(key=lambda item: (item["time_ns"], not item["is_open"]))
    return per_sym if any(per_sym) else None


def _build_tick_price_events(
    by_inst: dict[str, Any],
    specs: list[InstrumentSpec],
) -> list[list[dict[str, Any]]] | None:
    """Convert frozen perpetual ``mark`` or ``index`` bar records into causal ``{time_ns, price}`` tick events."""
    if not by_inst:
        return None
    per_sym: list[list[dict[str, Any]]] = [[] for _ in specs]
    for s, sp in enumerate(specs):
        raw_rows = by_inst.get(sp.instrument_id) or by_inst.get(sp.symbol) or []
        by_ts: dict[int, float] = {}
        for row in raw_rows:
            if not isinstance(row, dict) or row.get("time") is None:
                continue
            open_ms = int(row["time"])
            open_ns = open_ms * 1_000_000
            open_px = row.get("open")
            if open_px is not None and _is_pos_num(open_px):
                by_ts.setdefault(open_ns, float(open_px))
            close_px = row.get("close")
            if close_px is not None and _is_pos_num(close_px):
                raw_close = row.get("closeTime")
                close_ns = (int(raw_close) * 1_000_000) if raw_close is not None else (open_ns + 60_000_000_000)
                by_ts[close_ns] = float(close_px)
        per_sym[s] = [{"time_ns": ts, "price": px} for ts, px in sorted(by_ts.items())]
    return per_sym if any(per_sym) else None


def load_tick_aux_data_from_freeze(
    freeze_store: Any,
    freeze_id: str,
    specs: list[InstrumentSpec],
    info: dict[str, Any],
    eff_run: dict[str, Any],
) -> dict[str, Any]:
    """Load all frozen pure-tick auxiliary streams (FX, funding, mark, index, corporate actions, calendars, extras)."""
    if freeze_store is None or not freeze_id:
        return {
            "fx_events": None,
            "funding_events": None,
            "mark_events": None,
            "index_events": None,
            "corporate_actions": None,
            "session_boundaries": None,
            "extra_series": {},
            "fundamentals": None,
        }
    fx_extra = freeze_store.read_extra(freeze_id, "fx")
    funding_extra = freeze_store.read_extra(freeze_id, "funding")
    mark_extra = freeze_store.read_extra(freeze_id, "mark")
    index_extra = freeze_store.read_extra(freeze_id, "index")
    ca_extra = freeze_store.read_extra(freeze_id, "corporate_actions")
    fundamentals_ds = None
    if "financials" in (info.get("extras") or {}):
        from ..native.fundamentals import load_fundamentals_from_freeze

        fundamentals_ds = load_fundamentals_from_freeze(
            freeze_store, freeze_id, info, ca_extra=ca_extra, fx_extra=fx_extra
        )
    fx_by_pair = (fx_extra or {}).get("byInstrument") if isinstance(fx_extra, dict) else {}
    funding_by_inst = (funding_extra or {}).get("byInstrument") if isinstance(funding_extra, dict) else {}
    mark_by_inst = (mark_extra or {}).get("byInstrument") if isinstance(mark_extra, dict) else {}
    index_by_inst = (index_extra or {}).get("byInstrument") if isinstance(index_extra, dict) else {}
    ca_by_inst = (ca_extra or {}).get("byInstrument") if isinstance(ca_extra, dict) else {}
    calendars = info.get("calendars") or {}
    acct_ccy = money(eff_run.get("currency") or "USD")
    return {
        "fx_events": _build_tick_fx_events(fx_by_pair or {}, specs, acct_ccy),
        "funding_events": _build_tick_funding_events(funding_by_inst or {}, specs),
        "mark_events": _build_tick_price_events(mark_by_inst or {}, specs),
        "index_events": _build_tick_price_events(index_by_inst or {}, specs),
        "corporate_actions": _build_tick_corporate_actions(ca_by_inst or {}, specs, calendars),
        "session_boundaries": _build_tick_session_boundaries(specs, calendars),
        "extra_series": load_extra_series_from_freeze(freeze_store, freeze_id),
        "fundamentals": fundamentals_ds,
    }
