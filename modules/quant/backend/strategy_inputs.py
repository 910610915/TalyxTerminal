"""Assemble strategy prices, trading terms and auxiliary series from a single manifest."""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native.market_facts import column_aliases, instant_ms, released_indices
from ..native.signal_values import align_signal_values
from ..native.strategy_engine.market_data import (
    MarketData,
    build_market_data,
    compute_exact_multipliers,
    compute_session_ids,
    parse_etf_factor_branch,
)
from ..native.strategy_engine.rules import cfd_spec_from_terms, fx_default_spec
from ..native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
    TriggerBasis,
)
from . import strategy_settings
from .allocation_prep import money
from .research_calendar import require_clocks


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


def _spec_from_instrument(
    inst: dict[str, Any],
    run_cfg: dict[str, Any],
    terms_item: dict[str, Any] | None = None,
) -> InstrumentSpec:
    """Build an ``InstrumentSpec`` from frozen instrument info + Market ``terms`` + user run settings."""
    market = strategy_settings.infer_market(inst)
    symbol = inst["column"]
    iid = str(inst.get("instrumentId") or symbol)
    exchange = run_cfg.get("exchange") or {}
    costs = run_cfg.get("costs") or {}

    if market == "MT5_CFD":
        cfd_terms = (terms_item or {}).get("cfd") or {}
        base = cfd_spec_from_terms(
            symbol,
            cfd_terms,
            instrument_id=iid,
            currency=str(inst.get("currency") or inst.get("quote") or run_cfg.get("currency") or "USD").upper(),
            leverage=float(exchange["leverage"]) if exchange.get("leverage") is not None else None,
            maintenance_margin_rate=float(exchange.get("maintenancePct") if exchange.get("maintenancePct") is not None else 1.0) / 100.0,
            commission_per_lot=float(costs.get("commissionPerLot") or 0.0),
            commission_rate=float(costs.get("commissionBps") or 0.0) / 10_000.0,
            half_spread_abs=float(costs["halfSpreadAbs"]) if costs.get("halfSpreadAbs") is not None else None,
            half_spread_bps=float(costs.get("halfSpreadBps") or 0.0),
            slippage_bps=float(costs.get("slippageBps") or 0.0),
            swap_enabled=bool(costs.get("swap", True)),
        )
        base.sector = str(inst.get("sector") or base.sector)
        if inst.get("calendarId"):
            base.calendar_id = str(inst["calendarId"])
        if inst.get("timezone"):
            base.timezone = inst["timezone"]
        if inst.get("dayStart"):
            base.day_start = inst["dayStart"]
        if exchange.get("liquidation") is not None:
            base.liquidation_enabled = bool(exchange["liquidation"])
        if costs.get("impact") is not None:
            base.impact_coeff = float(costs["impact"])
        if costs.get("volumeCapPct") is not None:
            base.volume_cap_pct = float(costs["volumeCapPct"])
        base.limit_through_ticks = int(run_cfg.get("limitThroughTicks") or 0)
        base.delisted_at_ns = _parse_delisted_ns(inst, base.timezone) or _parse_delisted_ns(terms_item or {}, base.timezone)
        return base

    if market == "FX":
        inst_ccy = str(inst.get("currency") or inst.get("quote") or "").strip().upper() or None
        base = fx_default_spec(symbol, currency=inst_ccy)
        base.instrument_id = iid
        base.sector = str(inst.get("sector") or base.sector)
        if inst.get("calendarId"):
            base.calendar_id = str(inst["calendarId"])
        if inst.get("timezone"):
            base.timezone = inst["timezone"]
        if inst.get("dayStart"):
            base.day_start = inst["dayStart"]
        if terms_item:
            if terms_item.get("priceIncrement") is not None:
                base.price_tick = float(terms_item["priceIncrement"])
            if terms_item.get("minQuantity") is not None:
                base.min_qty = float(terms_item["minQuantity"])
            if terms_item.get("quantityIncrement") is not None:
                base.qty_step = float(terms_item["quantityIncrement"])
            if terms_item.get("contractMultiplier") is not None:
                base.contract_multiplier = float(terms_item["contractMultiplier"])
            if terms_item.get("timezone"):
                base.timezone = str(terms_item["timezone"])
            if terms_item.get("dayStart"):
                base.day_start = str(terms_item["dayStart"])
        base.delisted_at_ns = _parse_delisted_ns(inst, base.timezone) or _parse_delisted_ns(terms_item or {}, base.timezone)
        if exchange.get("leverage") is not None:
            base.leverage = float(exchange["leverage"])
        if exchange.get("maintenancePct") is not None:
            base.maintenance_margin_rate = float(exchange["maintenancePct"]) / 100.0
        if exchange.get("liquidation") is not None:
            base.liquidation_enabled = bool(exchange["liquidation"])
        if costs.get("halfSpreadAbs") is not None:
            base.half_spread_abs = float(costs["halfSpreadAbs"])
        if costs.get("halfSpreadBps") is not None:
            base.half_spread_bps = float(costs["halfSpreadBps"])
        if costs.get("slippageBps") is not None:
            base.slippage_bps = float(costs["slippageBps"])
        if costs.get("impact") is not None:
            base.impact_coeff = float(costs["impact"])
        if costs.get("volumeCapPct") is not None:
            base.volume_cap_pct = float(costs["volumeCapPct"])
        if costs.get("commissionBps") is not None:
            base.commission_rate = float(costs["commissionBps"]) / 10_000.0
        base.limit_through_ticks = int(run_cfg.get("limitThroughTicks") or 0)
        return base

    stock_terms = (terms_item or {}).get("stock") or {}
    order_size = stock_terms.get("orderSize") or {}
    comm_terms = stock_terms.get("commission") or {}
    taxes = stock_terms.get("taxes") or []
    inst_ccy_u = str(inst.get("currency") or run_cfg.get("currency") or strategy_settings.MARKET_CURRENCY.get(market, "USD")).upper()
    tax_ccy_u = next(
        (str(row["taxCurrency"]).strip().upper() for row in taxes if row.get("taxCurrency")),
        inst_ccy_u,
    )
    tax_rows = tuple(
        (
            str(r["effectiveFrom"]),
            str(r["effectiveUntil"]) if r.get("effectiveUntil") else None,
            float(r.get("buyRate") or 0.0),
            float(r.get("sellRate") or 0.0),
            float(r["roundUpTo"]) if r.get("roundUpTo") else None,
        )
        for r in taxes
    )
    active_tax_rounding = next(
        (float(r["roundUpTo"]) for r in reversed(taxes) if not r.get("effectiveUntil") and r.get("roundUpTo")),
        float(taxes[-1]["roundUpTo"]) if taxes and taxes[-1].get("roundUpTo") else None,
    )

    tz = str((terms_item or {}).get("timezone") or stock_terms.get("timezone") or inst.get("timezone") or (
        "Asia/Shanghai" if market == "CN" else "Asia/Hong_Kong" if market == "HK" else "America/New_York" if market == "US" else "UTC"
    ))
    day_start = str(inst.get("dayStart") or (terms_item or {}).get("dayStart") or stock_terms.get("dayStart") or "00:00")
    asset_class = str(inst.get("assetClass") or ("crypto" if market.startswith("CRYPTO") else "equity")).lower()

    # Lot size defaults from Market terms (CN mainboard 100/100, STAR 200/1, BSE 100/1, HK board_lot)
    code_u = symbol.split(":")[-1].upper()
    if order_size:
        min_qty = float(order_size["minimum"]) if order_size.get("minimum") is not None else 1.0
        qty_step = float(order_size["increment"]) if order_size.get("increment") is not None else min_qty
        odd_sell_only = bool(order_size.get("oddLotSellOnly", market in ("CN", "HK")))
        odd_sell_all = bool(order_size.get("oddLotSellAll", market in ("CN", "HK")))
    elif market == "CN":
        is_star = code_u.startswith(("688", "689"))
        is_bse = code_u.endswith(".BJ")
        min_qty = 200.0 if is_star else 100.0
        qty_step = 1.0 if (is_star or is_bse) else 100.0
        odd_sell_only = True
        odd_sell_all = True
    elif market == "HK":
        min_qty = float(inst.get("boardLot") or 100.0)
        qty_step = min_qty
        odd_sell_only = True
        odd_sell_all = True
    elif market.startswith("CRYPTO"):
        min_qty = float(terms_item["minQuantity"]) if (terms_item and terms_item.get("minQuantity") is not None) else 0.001
        qty_step = float(terms_item["quantityIncrement"]) if (terms_item and terms_item.get("quantityIncrement") is not None) else min_qty
        odd_sell_only = False
        odd_sell_all = False
    else:
        min_qty = 1.0
        qty_step = 1.0
        odd_sell_only = False
        odd_sell_all = False

    price_tick = float(
        terms_item["priceIncrement"]
        if (terms_item and terms_item.get("priceIncrement") is not None)
        else (0.001 if market == "CN" and asset_class in ("fund", "etf") else 0.01)
    )
    mult = float(terms_item["contractMultiplier"]) if (terms_item and terms_item.get("contractMultiplier") is not None) else float(inst.get("contractSize") or 1.0)

    # Fees / Commissions — strictly distinguish explicit commissionBps == 0.0 from omitted (None)
    fees_obj = (terms_item or {}).get("fees") or {}
    taker_fee = (
        float(costs["feePct"]) / 100.0
        if costs.get("feePct") is not None
        else (
            float(fees_obj["taker"])
            if fees_obj.get("taker") is not None
            else (0.0005 if market == "CRYPTO_PERP" else 0.001 if market == "CRYPTO_SPOT" else 0.0)
        )
    )
    maker_fee = (
        float(costs["makerPct"]) / 100.0
        if costs.get("makerPct") is not None
        else (float(fees_obj["maker"]) if fees_obj.get("maker") is not None else taker_fee)
    )

    default_min_comm = 5.0 if market == "CN" else 18.0 if market == "HK" else strategy_settings.US_COMMISSION["minimum"] if market == "US" else 0.0
    if costs.get("commissionBps") is not None:
        comm_rate = float(costs["commissionBps"]) / 10_000.0
        if comm_rate == 0.0 or market == "US":
            comm_per_share = 0.0
            comm_min = 0.0
            comm_max = None
        else:
            comm_per_share = 0.0
            comm_min = float(comm_terms["minimum"]) if comm_terms.get("minimum") is not None else default_min_comm
            comm_max = float(comm_terms["maximumRate"]) if comm_terms.get("maximumRate") is not None else None
    else:
        comm_rate = float(comm_terms["rate"]) if comm_terms.get("rate") is not None else 0.0
        comm_per_share = (
            float(comm_terms["perShare"])
            if comm_terms.get("perShare") is not None
            else (strategy_settings.US_COMMISSION["perShare"] if market == "US" and comm_rate == 0.0 else 0.0)
        )
        comm_min = float(comm_terms["minimum"]) if comm_terms.get("minimum") is not None else default_min_comm
        comm_max = float(comm_terms["maximumRate"]) if comm_terms.get("maximumRate") is not None else (strategy_settings.US_COMMISSION["maximumRate"] if market == "US" else None)

    delisted_ns = _parse_delisted_ns(inst, tz) or _parse_delisted_ns(terms_item or {}, tz)

    return InstrumentSpec(
        symbol=symbol,
        instrument_id=iid,
        market=market,
        asset_class=asset_class,
        currency=str(inst.get("currency") or run_cfg.get("currency") or strategy_settings.MARKET_CURRENCY.get(market, "USD")).upper(),
        timezone=tz,
        day_start=day_start,
        calendar_id=str(inst.get("calendarId") or "24_7"),
        min_qty=min_qty,
        qty_step=qty_step,
        odd_lot_sell_only=odd_sell_only,
        odd_lot_sell_all=odd_sell_all,
        price_tick=price_tick,
        contract_multiplier=mult,
        spread_table=str(stock_terms.get("spreadTable") or ("05" if market == "HK" and asset_class in ("fund", "etf") else "01")),
        stamp_duty_enabled=bool(tax_rows) if stock_terms else (asset_class not in ("fund", "etf")),
        sector=str(inst.get("sector") or "Unknown"),
        delisted_at_ns=delisted_ns,
        leverage=float(exchange.get("leverage") or 1.0),
        maintenance_margin_rate=float(exchange.get("maintenancePct") if exchange.get("maintenancePct") is not None else (0.5 if market == "CRYPTO_PERP" else 25.0)) / 100.0,
        short_maintenance_rate=float(exchange.get("shortMaintenancePct") if exchange.get("shortMaintenancePct") is not None else 30.0) / 100.0,
        liquidation_enabled=bool(exchange.get("liquidation", market not in ("CN", "CRYPTO_SPOT"))),
        maker_fee=maker_fee,
        taker_fee=taker_fee,
        commission_rate=comm_rate,
        commission_per_share=comm_per_share,
        commission_min=comm_min,
        commission_max_rate=comm_max,
        half_spread_bps=float(costs.get("halfSpreadBps") or 0.0),
        half_spread_abs=float(costs.get("halfSpreadAbs") or 0.0),
        slippage_bps=float(costs.get("slippageBps") or 0.0),
        impact_coeff=float(costs.get("impact") or 0.0),
        volume_cap_pct=float(costs["volumeCapPct"]) if costs.get("volumeCapPct") is not None else None,
        limit_through_ticks=int(run_cfg.get("limitThroughTicks") or 0),
        borrow_rate_annual=float(costs.get("borrowPct") if costs.get("borrowPct") is not None else 0.3) / 100.0,
        margin_interest_rate_annual=float(costs.get("marginInterestPct") if costs.get("marginInterestPct") is not None else 6.0) / 100.0,
        tax_schedule=tax_rows,
        tax_rounding=active_tax_rounding,
        tax_currency=tax_ccy_u,
    )


def load_market_data_from_freeze(
    freeze_store: Any,
    freeze_id: str,
    run_cfg: dict[str, Any],
    *,
    terms_by_id: dict[str, dict[str, Any]] | None = None,
    corporate_actions_payload: dict[str, list[dict[str, Any]]] | None = None,
    funding_payload: dict[str, list[dict[str, Any]]] | None = None,
    signals_frames: dict[str, pd.DataFrame] | None = None,
    adjustment: str = "split_dividend",
) -> tuple[MarketData, EngineConfig, dict[str, Any]]:
    """Build contiguous 2D ``MarketData`` + ``EngineConfig`` from a global ``DataFreezeStore`` entry."""
    df, info = freeze_store.read_bars(freeze_id)
    if df.empty:
        raise ContractError("no_data", t("Frozen bars dataset {freeze_id} is empty.", freeze_id=freeze_id))

    instruments = info["instruments"]
    first_market, eff_run = strategy_settings.resolve(instruments, run_cfg)
    specs = [
        _spec_from_instrument(inst, eff_run, (terms_by_id or {}).get(inst.get("instrumentId") or ""))
        for inst in instruments
    ]
    sym_to_idx = {inst["column"]: i for i, inst in enumerate(instruments)}

    # Pivot aligned 2D (T, S) matrices — event-driven union clock for staggered calendars,
    # preserving fast openAt alignment on single-calendar universes.
    clocks = require_clocks(info, df)
    n_syms = len(specs)
    unique_cals = list(dict.fromkeys(sp.calendar_id for sp in specs))
    is_multi_cal = len(unique_cals) > 1

    bar_open_2d: np.ndarray | None = None
    bar_close_2d: np.ndarray | None = None
    bar_known_2d: np.ndarray | None = None

    if not is_multi_cal:
        df = df.sort_values(["openAt", "column"])
        timeline = df.groupby("openAt")[["closeAt", "knownAt"]].max()
        calendar_sessions = clocks[specs[0].calendar_id]["sessions"]
        observed = set(df["sessionDate"]) if info["timeframe"] != "1d" else set()
        bounds = {
            a: b for day, (a, b) in calendar_sessions.items()
            if day not in observed and timeline.index[0] <= a <= timeline.index[-1]
        }
        if bounds:
            timeline = timeline.reindex(timeline.index.union(sorted(bounds)))
            timeline["closeAt"] = timeline["closeAt"].fillna(pd.Series(bounds))
            timeline["knownAt"] = timeline["knownAt"].fillna(timeline["closeAt"])
        unique_times_ms = timeline.index.to_numpy(dtype=np.int64)
        n_bars = len(unique_times_ms)
        time_to_row = {int(t_ms): i for i, t_ms in enumerate(unique_times_ms.tolist())}
        open_ns = unique_times_ms * 1_000_000
        close_ns = timeline["closeAt"].to_numpy(dtype=np.int64) * 1_000_000
        known_ns = np.maximum(close_ns, timeline["knownAt"].to_numpy(dtype=np.int64) * 1_000_000)
        if np.any(close_ns <= open_ns):
            raise ContractError("conflict", t("A frozen bar has invalid trading times."))
        if np.any(known_ns[:-1] > open_ns[1:]):
            # Overlapping bars even within one calendar: fall back to event-driven closeAt clock
            is_multi_cal = True

    if is_multi_cal:
        df = df.sort_values(["closeAt", "openAt", "column"])
        if (df["closeAt"] <= df["openAt"]).any():
            raise ContractError("conflict", t("A frozen bar has invalid trading times."))
        timeline = df.groupby("closeAt", sort=True).agg(
            openAt=("openAt", "min"),
            knownAt=("knownAt", "max"),
        )
        unique_close_ms = timeline.index.to_numpy(dtype=np.int64)
        n_bars = len(unique_close_ms)
        close_to_row = {int(t_ms): i for i, t_ms in enumerate(unique_close_ms.tolist())}
        open_ns = timeline["openAt"].to_numpy(dtype=np.int64) * 1_000_000
        close_ns = unique_close_ms * 1_000_000
        known_ns = np.maximum(close_ns, timeline["knownAt"].to_numpy(dtype=np.int64) * 1_000_000)
        unique_times_ms = timeline["openAt"].to_numpy(dtype=np.int64)
        bar_open_2d = np.repeat(open_ns[:, None], n_syms, axis=1)
        bar_close_2d = np.repeat(close_ns[:, None], n_syms, axis=1)
        bar_known_2d = np.repeat(known_ns[:, None], n_syms, axis=1)
        # Union session calendar from all calendars in freeze
        calendar_sessions = {}
        for cal_id in unique_cals:
            if cal_id in clocks:
                calendar_sessions.update(clocks[cal_id].get("sessions") or {})
        time_to_row = close_to_row

    ro = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rh = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rl = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rc = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rv = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rt = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    mp = np.ones((n_bars, n_syms), dtype=np.float64)
    mv = np.ones((n_bars, n_syms), dtype=np.float64)
    has_turnover = "turnover" in df.columns

    for row in df.itertuples(index=False):
        s = sym_to_idx[row.column]
        r = time_to_row[int(row.closeAt)] if is_multi_cal else time_to_row[int(row.openAt)]
        ro[r, s] = float(row.open)
        rh[r, s] = float(row.high)
        rl[r, s] = float(row.low)
        rc[r, s] = float(row.close)
        rv[r, s] = float(row.volume)
        if has_turnover and pd.notna(row.turnover):
            rt[r, s] = float(row.turnover)
        mp[r, s] = float(row.mp) if pd.notna(row.mp) and float(row.mp) > 0 else 1.0
        mv[r, s] = float(row.mv) if pd.notna(row.mv) and float(row.mv) > 0 else 1.0
        if bar_open_2d is not None:
            bar_open_2d[r, s] = int(row.openAt) * 1_000_000
            bar_close_2d[r, s] = int(row.closeAt) * 1_000_000
            bar_known_2d[r, s] = max(int(row.closeAt), int(row.knownAt)) * 1_000_000

    def reference(basis):
        has_perp = any(sp.market == "CRYPTO_PERP" for sp in specs)
        if eff_run["exchange"]["stopTrigger"] != basis and not (
            has_perp and basis == "mark" and eff_run["exchange"]["liquidation"]
        ):
            return None
        payload = freeze_store.read_extra(freeze_id, basis)
        if payload is None:
            raise ContractError("no_data", t("The freeze lacks {basis} prices.", basis=basis))
        arrays = tuple(np.full_like(rc, np.nan) for _ in range(4))
        for spec in specs:
            s = sym_to_idx[spec.symbol]
            if spec.market != "CRYPTO_PERP":
                for array, src in zip(arrays, (ro, rh, rl, rc), strict=True):
                    array[:, s] = src[:, s]
                continue
            tmp = df[df["column"] == spec.symbol]
            key_col = "closeAt" if is_multi_cal else "openAt"
            matches = dict(zip(tmp["time"], tmp[key_col], strict=True))
            for item in payload["byInstrument"].get(spec.instrument_id, ()):
                if item["time"] in matches:
                    r = time_to_row[matches[item["time"]]]
                    for array, field in zip(arrays, ("open", "high", "low", "close"), strict=True):
                        array[r, s] = float(item[field])
        for s, spec in enumerate(specs):
            if spec.market != "CRYPTO_PERP":
                continue
            valid_s = np.isfinite(rc[:, s])
            if any((~np.isfinite(x[valid_s, s]) | (x[valid_s, s] <= 0)).any() for x in arrays):
                raise ContractError("no_data", t("The {basis} prices do not cover all trading bars.", basis=basis))
        return arrays

    # Build causal FX matrices converting each instrument's currency (tax_currency & CFD margin currency) -> account base currency
    acct_ccy = money(eff_run["currency"])
    need_fx = any(money(sp.currency) != acct_ccy for sp in specs)
    need_tax_fx = any(sp.tax_currency and money(sp.tax_currency) != money(sp.currency) for sp in specs)
    need_margin_fx = any(
        sp.market == "MT5_CFD"
        and sp.cfd_currency_margin
        and money(sp.cfd_currency_margin) != money(sp.currency)
        for sp in specs
    )
    fx_rates_arr: np.ndarray | None = None
    tax_fx_rates_arr: np.ndarray | None = None
    margin_fx_rates_arr: np.ndarray | None = None

    if need_fx or need_tax_fx or need_margin_fx:
        fx_extra = freeze_store.read_extra(freeze_id, "fx")
        fx_by_pair = (fx_extra or {}).get("byInstrument") or {}
        open_ms_vec = open_ns // 1_000_000

        def _usd_per_unit(code_raw: str, *, required_mask: np.ndarray | None = None) -> np.ndarray:
            code = money(code_raw)
            if not code or code == "USD":
                return np.ones(n_bars, dtype=np.float64)
            codes_to_try = [code]
            if code == "CNH":
                codes_to_try.append("CNY")
            elif code == "CNY":
                codes_to_try.append("CNH")
            for cand in codes_to_try:
                entry = fx_by_pair.get(f"FX:{cand}_USD")
                if entry and entry.get("rows"):
                    rows = entry["rows"]
                    known_arr = np.array([int(r["knownAt"]) for r in rows], dtype=np.int64)
                    closes_arr = np.array([float(r["close"]) for r in rows], dtype=np.float64)
                    # Strictly causal at bar opening (no same-bar close peeking and no future closes_arr[0] backfill)
                    pos = released_indices(known_arr, open_ms_vec)
                    if required_mask is not None and ((pos < 0) & required_mask).any():
                        raise ContractError(
                            "no_data",
                            t("No exchange rate is available before the first trading bar for {code} and {base}.", code=code, base=acct_ccy),
                        )
                    raw_rate = np.where(pos >= 0, closes_arr[np.maximum(pos, 0)], np.nan)
                    return (1.0 / raw_rate) if entry.get("invert") else raw_rate
            # Derive causally from an FX pair already inside this universe (opening price at bar open or prior bar close, never .bfill())
            for cand in codes_to_try:
                for idx_s, sp_s in enumerate(specs):
                    if sp_s.market == "FX":
                        pair_s = sp_s.symbol.split(":")[-1].replace("/", "").replace("_", "").replace("-", "").upper()
                        if pair_s not in (f"{cand}USD", f"USD{cand}"):
                            continue
                        prev_close = pd.Series(rc[:, idx_s]).shift(1).ffill().to_numpy(dtype=np.float64)
                        open_ok = np.isfinite(ro[:, idx_s]) & (ro[:, idx_s] > 0)
                        if bar_open_2d is not None:
                            open_ok &= (bar_open_2d[:, idx_s] > 0) & (bar_open_2d[:, idx_s] <= open_ns)
                        series = np.where(open_ok, ro[:, idx_s], prev_close)
                        need = required_mask if required_mask is not None else np.ones(n_bars, dtype=np.bool_)
                        if np.all(np.isfinite(series[need]) & (series[need] > 0)):
                            return series if pair_s == f"{cand}USD" else (1.0 / series)
            raise ContractError("no_data", t("No exchange rate is available for {code} and {base}.", code=code, base=acct_ccy))

        valid_any = np.any(np.isfinite(rc) & (rc > 0), axis=1) if n_syms > 0 else np.zeros(n_bars, dtype=np.bool_)
        usd_per_base = _usd_per_unit(acct_ccy, required_mask=valid_any if acct_ccy != "USD" else None)
        fx_rates_arr = np.ones((n_bars, n_syms), dtype=np.float64)
        for s, sp in enumerate(specs):
            if money(sp.currency) != acct_ccy:
                sym_valid = np.isfinite(rc[:, s]) & (rc[:, s] > 0)
                fx_rates_arr[:, s] = _usd_per_unit(sp.currency, required_mask=sym_valid) / usd_per_base
        if need_tax_fx:
            tax_fx_rates_arr = fx_rates_arr.copy()
            for s, sp in enumerate(specs):
                if sp.tax_currency and money(sp.tax_currency) != money(sp.currency):
                    sym_valid = np.isfinite(rc[:, s]) & (rc[:, s] > 0)
                    tax_fx_rates_arr[:, s] = _usd_per_unit(sp.tax_currency, required_mask=sym_valid) / usd_per_base
        if need_margin_fx:
            margin_fx_rates_arr = fx_rates_arr.copy()
            for s, sp in enumerate(specs):
                if sp.market != "MT5_CFD" or not sp.cfd_currency_margin:
                    continue
                m_ccy = money(sp.cfd_currency_margin)
                if m_ccy == acct_ccy:
                    margin_fx_rates_arr[:, s] = 1.0
                elif m_ccy != money(sp.currency):
                    sym_valid = np.isfinite(rc[:, s]) & (rc[:, s] > 0)
                    try:
                        margin_fx_rates_arr[:, s] = _usd_per_unit(m_ccy, required_mask=sym_valid) / usd_per_base
                    except ContractError:
                        if sp.cfd_currency_base and m_ccy == money(sp.cfd_currency_base):
                            prev_c = pd.Series(rc[:, s]).shift(1).ffill().to_numpy(dtype=np.float64)
                            open_ok = np.isfinite(ro[:, s]) & (ro[:, s] > 0)
                            px_causal = np.where(open_ok, ro[:, s], prev_c)
                            margin_fx_rates_arr[:, s] = px_causal * fx_rates_arr[:, s]
                        else:
                            raise

    # Exchange-local session IDs for exact CA ex-date matching, limits lookup, and date-only signal alignment
    session_ids = compute_session_ids(bar_open_2d if is_multi_cal and bar_open_2d is not None else open_ns, specs)

    # Parse corporate actions (incl. Baostock ETF 4-branch for factor-only rows)
    ca_by_sym: list[list[CorporateAction]] = [[] for _ in range(n_syms)]
    for s, spec in enumerate(specs):
        raw_acts = (corporate_actions_payload or {}).get(spec.instrument_id) or (corporate_actions_payload or {}).get(spec.symbol) or []
        sess_col = session_ids[:, s]
        for act in raw_acts:
            ex_date = str(act.get("exDate") or act.get("date") or "")[:10]
            if not ex_date:
                continue
            ex_ord = date.fromisoformat(ex_date).toordinal()
            pos = int(np.searchsorted(sess_col, ex_ord, side="left"))
            if act.get("knownAt") is not None:
                pos = max(pos, int(np.searchsorted(open_ns, instant_ms(act["knownAt"]) * 1_000_000)))
            if pos >= n_bars:
                continue
            ex_ns = int(open_ns[pos])
            # Keep the original ex-date in the ledger. A later disclosure may
            # affect the account only at the first session opening after it.
            ex_ord = int(sess_col[pos])
            if act.get("factorOnly") or (act.get("dividendFactor") is not None and act.get("ratio") is None and act.get("cashDividend") is None):
                prev_c = 0.0
                for k in range(pos - 1, -1, -1):
                    cand = float(rc[k, s])
                    if math.isfinite(cand) and cand > 0.0:
                        prev_c = cand
                        break
                ca_by_sym[s].append(
                    parse_etf_factor_branch(
                        symbol_idx=s,
                        symbol=spec.symbol,
                        ex_date=ex_date,
                        ex_time_ns=ex_ns,
                        dividend_factor=float(act["dividendFactor"]),
                        prev_raw_close=prev_c,
                    )
                )
                ca_by_sym[s][-1].ex_session_id = ex_ord
            else:
                ca_by_sym[s].append(
                    CorporateAction(
                        symbol_idx=s,
                        ex_date=ex_date,
                        ex_session_id=ex_ord,
                        ex_time_ns=ex_ns,
                        split_ratio=float(act.get("ratio") or act.get("splitRatio") or 1.0),
                        cash_dividend=float(act.get("cashDividend") or act.get("dividend") or 0.0),
                        dividend_factor=float(act.get("dividendFactor") or 1.0),
                    )
                )

    # Parse funding events
    fe_by_sym: list[list[FundingEvent]] = [[] for _ in range(n_syms)]
    for s, spec in enumerate(specs):
        raw_fe = (funding_payload or {}).get(spec.instrument_id) or (funding_payload or {}).get(spec.symbol) or []
        for ev in raw_fe:
            t_raw = int(ev["time"])
            t_ns = t_raw * 1_000_000
            mk = float(ev["mark"]) if ev.get("mark") is not None and pd.notna(ev["mark"]) else float("nan")
            fe_by_sym[s].append(FundingEvent(symbol_idx=s, time_ns=t_ns, rate=float(ev["rate"]), mark_price=mk))

    # Optional per-session price limits (CN stocks from Market terms)
    lower_lim = upper_lim = None
    if terms_by_id:
        for s, spec in enumerate(specs):
            limit_rows = ((terms_by_id.get(spec.instrument_id) or {}).get("stock") or {}).get("sessions") or []
            if not limit_rows:
                continue
            if lower_lim is None:
                lower_lim = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
                upper_lim = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
            by_ord = {
                date.fromisoformat(str(row["sessionDate"])[:10]).toordinal(): row
                for row in limit_rows
                if row.get("sessionDate")
            }
            for r in range(n_bars):
                sr = by_ord.get(int(session_ids[r, s]))
                if sr:
                    if sr.get("rawLower") is not None:
                        lower_lim[r, s] = float(sr["rawLower"])
                    if sr.get("rawUpper") is not None:
                        upper_lim[r, s] = float(sr["rawUpper"])

    # Convert bound snapshot signal DataFrames into aligned (K, S) signal tables (strict availableAt ns!)
    signals_dict: dict[str, dict[str, Any]] = {}
    for sig_name, sig_df in (signals_frames or {}).items():
        if sig_df is None or sig_df.empty:
            continue
        if "availableAt" not in sig_df.columns:
            raise ContractError("invalid_input", t("Signal snapshot '{name}' is missing required availableAt column.", name=sig_name))
        aliases = column_aliases(instruments, [sp.symbol for sp in specs])
        fields = sig_df.groupby("field") if "field" in sig_df.columns else [("value", sig_df)]
        values, available = {}, {}
        for field, frame in fields:
            times = np.zeros((len(known_ns), n_syms), dtype=np.int64)
            values[str(field)] = align_signal_values(
                frame, known_ns, aliases, n_syms, first_open_ns=int(open_ns[0]), available_ns=times)
            available[str(field)] = times
        signals_dict[sig_name] = {"times_ns": known_ns, "values": values, "available": available}

    # If corporate actions are present and freeze mp/mv are trivial (all 1.0), compute exact mp/mv from ca_by_sym (E3)
    mp_arg: np.ndarray | None = mp
    mv_arg: np.ndarray | None = mv
    if any(ca_by_sym):
        if bool(np.all(mp == 1.0)) and bool(np.all(mv == 1.0)):
            mp_arg = None
            mv_arg = None
        else:
            valid_mask = np.isfinite(rc) & (rc > 0.0) & np.isfinite(ro) & (ro > 0.0)
            calc_mp, calc_mv = compute_exact_multipliers(open_ns, rc, valid_mask, ca_by_sym, session_ids=session_ids)
            for s in range(n_syms):
                if ca_by_sym[s] and bool(np.all(mp[:, s] == 1.0)) and bool(np.all(mv[:, s] == 1.0)):
                    mp[:, s] = calc_mp[:, s]
                    mv[:, s] = calc_mv[:, s]

    md = build_market_data(
        specs=specs,
        session_calendar=[date.fromisoformat(day).toordinal() for day in calendar_sessions],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=ro,
        raw_high=rh,
        raw_low=rl,
        raw_close=rc,
        raw_volume=rv,
        raw_turnover=rt,
        mp=mp_arg,
        mv=mv_arg,
        mark_ohlc=reference("mark"),
        index_ohlc=reference("index"),
        lower_limit=lower_lim,
        upper_limit=upper_lim,
        corporate_actions=ca_by_sym,
        funding_events=fe_by_sym,
        signals=signals_dict,
        bar_open_times_ns=bar_open_2d,
        bar_close_times_ns=bar_close_2d,
        bar_known_times_ns=bar_known_2d,
        fx_rates=fx_rates_arr,
        tax_fx_rates=tax_fx_rates_arr,
        margin_fx_rates=margin_fx_rates_arr,
    )

    md.known_times_ns = known_ns
    if "intelligence" in info.get("extras", {}):
        md.intelligence = freeze_store.read_extra(freeze_id, "intelligence")["records"]
    if adjustment in ("raw", "split"):
        # The broker and total-return benchmark retain their original series.
        md.total_return_close = md.bwd_close
        md.mp = np.ones_like(md.mp) if adjustment == "raw" else md.mv
        if adjustment == "raw":
            md.mv = np.ones_like(md.mv)
        md.mp_all_ones = bool(np.all(md.mp == 1))
        md.mv_all_ones = bool(np.all(md.mv == 1))
        md.bwd_open = md.raw_open * md.mp
        md.bwd_high = md.raw_high * md.mp
        md.bwd_low = md.raw_low * md.mp
        md.bwd_close = md.raw_close * md.mp
        md.bwd_volume = md.raw_volume / md.mv
    if "isMember" in df:
        idx_col = "closeAt" if is_multi_cal else "openAt"
        idx_vals = (close_ns // 1_000_000) if is_multi_cal else unique_times_ms
        md.membership = df.pivot(index=idx_col, columns="column", values="isMember").reindex(
            index=idx_vals, columns=[sp.symbol for sp in specs]
        ).eq(True).to_numpy(dtype=bool)

    # Compute annualization from actual active trading-day density for multi-calendar unions;
    # keep exact calendar dailyAnnualization for single-calendar runs.
    if is_multi_cal and n_bars >= 2:
        union_days = np.unique((close_ns - 1) // 86_400_000_000_000 + 719163)
        span_days = max(1, int(union_days[-1] - union_days[0]) + 1)
        if len(union_days) >= 30 and span_days >= 45:
            density = round(len(union_days) * 365.25 / span_days)
            daily_ann = int(max(250, min(365, density)))
        else:
            daily_ann = 365 if any(sp.calendar_id in ("24_7", "CRYPTO", "UTC") for sp in specs) else 252
    else:
        daily_ann = int(info["dailyAnnualization"] if "dailyAnnualization" in info else info["annualization"])

    rf_spec = eff_run.get("riskFree") or {"basis": "zero"}
    rf_per_day = (
        float(rf_spec.get("pct") or 0.0) / 100.0 / float(daily_ann)
        if rf_spec.get("basis") == "fixed"
        else 0.0
    )

    cfg = EngineConfig(
        initial_capital=float(eff_run["capital"]),
        currency=str(eff_run["currency"]),
        fill_mode=str(eff_run["fill"]),
        shorting=str(eff_run["shorting"]),
        max_position=float(eff_run["maxPosition"]),
        funding_enabled=bool((eff_run.get("costs") or {}).get("funding", True)),
        swap_enabled=bool((eff_run.get("costs") or {}).get("swap", True)),
        liquidation_enabled=bool((eff_run.get("exchange") or {}).get("liquidation", True)),
        annualization=daily_ann,
        default_trigger_basis=TriggerBasis.parse((eff_run.get("exchange") or {}).get("stopTrigger")),
        risk_free_per_day=rf_per_day,
    )
    return md, cfg, info


def session_time_bounds_from_freeze(freeze_store: Any, freeze_id: str) -> dict[str, tuple[int, int]]:
    """Build ``{exchange_day_iso: (session_open_ns, session_close_ns)}`` from a frozen bars dataset."""
    df, info = freeze_store.read_bars(freeze_id)
    inst = info["instruments"][0]
    spec = InstrumentSpec(symbol="REF", timezone=inst["timezone"], day_start=inst.get("dayStart") or "00:00")
    frame = df.groupby("openAt", sort=True)["closeAt"].max()
    open_ns = frame.index.to_numpy(dtype=np.int64) * 1_000_000
    close_ns = frame.to_numpy(dtype=np.int64) * 1_000_000
    sess = compute_session_ids(open_ns, [spec])[:, 0]
    bounds: dict[str, tuple[int, int]] = {}
    for i, ord_val in enumerate(sess.tolist()):
        day_iso = date.fromordinal(int(ord_val)).isoformat()
        o_i = int(open_ns[i])
        c_i = int(close_ns[i])
        prev = bounds.get(day_iso)
        if prev is None:
            bounds[day_iso] = (o_i, c_i)
        else:
            bounds[day_iso] = (min(prev[0], o_i), max(prev[1], c_i))
    return bounds


def load_temp_signal_frame(
    temp_sig: dict[str, Any],
    *,
    allowed_roots: list[Path] | None = None,
    session_times: dict[str, tuple[int, int]] | None = None,
) -> pd.DataFrame:
    """Read a notebook ``tempSignal`` CSV/Parquet file inside ``allowed_roots`` and normalize ``availableAt``."""
    if not allowed_roots:
        raise ContractError("permission_denied", t("Temporary signal path requires an allowed workspace or staging directory."))
    raw_path_str = temp_sig.get("path")
    if not isinstance(raw_path_str, str) or not raw_path_str.strip():
        raise ContractError("invalid_input", t("Temporary signal path must be a non-empty file path."))

    resolved_roots = [Path(r).resolve() for r in allowed_roots if r is not None]
    if not resolved_roots:
        raise ContractError("permission_denied", t("Temporary signal path requires an allowed workspace or staging directory."))

    raw_path = Path(raw_path_str)
    # Check resolved boundary BEFORE existence/file checks so arbitrary host paths cannot be probed!
    candidate = raw_path.resolve(strict=False)
    if not any(candidate.is_relative_to(root) and candidate != root for root in resolved_roots):
        raise ContractError("permission_denied", t("Temporary signal file must reside inside the workspace or staging directory."))

    try:
        target = raw_path.resolve(strict=True)
    except OSError as exc:
        raise ContractError("not_found", t("Temporary signal file was not found.")) from exc

    if not any(target.is_relative_to(root) and target != root for root in resolved_roots):
        raise ContractError("permission_denied", t("Temporary signal file must reside inside the workspace or staging directory."))
    if not target.is_file():
        raise ContractError("invalid_input", t("Temporary signal path must be a regular file."))
    if target.suffix.lower() not in (".csv", ".parquet"):
        raise ContractError("invalid_input", t("Only .csv and .parquet files are supported for tempSignal."))

    df = pd.read_parquet(target) if target.suffix.lower() == ".parquet" else pd.read_csv(target)
    avail_col = temp_sig.get("availableAtCol") or "availableAt"
    if avail_col in df.columns:
        if avail_col != "availableAt":
            df = df.rename(columns={avail_col: "availableAt"})
    elif "date" in df.columns:
        timing = temp_sig.get("timingRule")
        if timing not in ("openAt", "closeAt"):
            raise ContractError("invalid_input", t("timingRule must be 'closeAt' or 'openAt'."))
        df = df.copy()
        date_strs = df["date"].astype("string").str.slice(0, 10)
        if not session_times or not date_strs.isin(session_times).all():
            raise ContractError("invalid_input", t("Temporary signal dates require matching trading sessions."))
        side = 1 if timing == "closeAt" else 0
        df["availableAt"] = pd.to_datetime([session_times[d][side] for d in date_strs], unit="ns", utc=True)
    else:
        raise ContractError("invalid_input", t("tempSignal file requires an availableAt or date column."))
    return df


async def resolve_risk_free_for_run(store, rf_spec, md, annualization, freeze_id):
    """Align only rate observations known by the actual session close."""
    basis = rf_spec["basis"]
    if basis == "zero":
        return 0.0, {"basis": "zero", "label": t("zero")}
    if basis == "fixed":
        pct = float(rf_spec["pct"])
        return pct / 100.0 / annualization, {"basis": "fixed", "pct": pct, "label": t("{pct}% fixed", pct=f"{pct:g}")}
    material = await asyncio.to_thread(store.read_extra, freeze_id, "riskFree")
    if material is None:
        raise ContractError("no_data", t("The freeze has no Treasury bill rates."))
    rows = material["byInstrument"]["^IRX"]["rows"]
    ends = md.session_ends
    pos = released_indices([r["knownAt"] for r in rows], md.close_times_ns[ends] // 1_000_000)
    if np.any(pos < 0):
        raise ContractError("no_data", t("No Treasury bill rate was known at the first close."))
    values = np.array([r["close"] for r in rows])[pos] / 100.0 / annualization
    return values, {"basis": "irx", "label": t("13-week T-bill (^IRX)"), "observations": len(rows)}


async def resolve_benchmark_for_run(store, bench_spec, md, freeze_id):
    """No Market reads during replay. Absence only suppresses the selected comparison."""
    mode = bench_spec["kind"]
    if mode == "none":
        return None, t("No benchmark"), "none"
    if mode != "symbol":
        return None, None, mode
    symbol = bench_spec["symbol"]
    material = await asyncio.to_thread(store.read_extra, freeze_id, "benchmark")
    data = material["byInstrument"].get(symbol) if material else None
    if not data or not data["rows"]:
        return None, symbol, "symbol"
    rows = data["rows"]
    sessions = md.daily_day_ids
    ends = md.session_ends
    pos = released_indices([r["knownAt"] for r in rows], md.close_times_ns[ends] // 1_000_000)
    if np.any(pos < 0):
        return None, symbol, mode
    prices = np.array([r["close"] for r in rows], dtype=float)[pos]
    days = [date.fromordinal(int(o)) for o in sessions[ends]]
    return pd.Series(prices, index=pd.to_datetime(days, utc=True)), symbol, mode
