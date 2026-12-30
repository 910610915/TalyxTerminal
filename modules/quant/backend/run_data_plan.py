"""Single source of truth for Quant run data planning across precheck, freeze, and execution.

Consolidates:
- Canonical execution mode parsing (``run.eventMode`` is the sole source of truth — never ``data.eventMode``).
- Explicit Market data source pass-through (``data.source`` / ``source_depth_conflict`` resolution).
- Unified symbol resolution (symbols, watchlists, and index constituents).
- Exact ``required_market_specs()`` shared by ``market_precheck``, ``data_freeze``, and ``freeze_extras``
  (primary bars/ticks, magnifier, intrabar tick, perpetual ``mark``/``index``/``funding_rate``/``1h`` mark,
  derivative extras, ``derived_value``, benchmark, and ``^IRX``).
- Strict canonical Market derivative column mappings (no fuzzy fallback guesses).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from talyx_sdk import ContractError

from vocabulary.identity import timeframe_ms

from ..native import capabilities as CAP
from ..native.strategy_engine.types import ExecutionMode
from . import research_inputs
from .data_freeze import normalize_index_spec, normalize_symbol_list, universe_request
from .run_store import resolve_until_intent

DERIVATIVE_CAPABILITIES: tuple[str, ...] = (
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
)

SUPPORTED_RATIO_TIMEFRAMES: tuple[str, ...] = ("5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d")

_NON_EQUITY_ASSET_CLASSES: frozenset[str] = frozenset({
    "crypto", "fx", "forex", "metal", "precious_metal", "cfd", "future", "option", "index", "rate", "rates",
})
_NON_EQUITY_VENUES: frozenset[str] = frozenset({
    "FX", "MT5", "BINANCE", "OKX", "BYBIT", "COINBASE", "KRAKEN",
    "BITGET", "GATE", "HUOBI", "HTX", "KUCOIN", "DERIBIT", "MEXC", "HYPERLIQUID", "BITFINEX", "CRYPTO",
})
_MARK_INDEX_DERIVABLE_VENUES: frozenset[str] = frozenset({
    "OKX", "BYBIT", "BITGET", "GATE", "HTX", "HUOBI", "KUCOIN", "MEXC",
})
_NATIVE_PREMIUM_VENUES: frozenset[str] = frozenset({"BINANCE"})


def _looks_like_non_equity_symbol(sym: str) -> bool:
    upper = str(sym or "").strip().upper()
    if not upper:
        return True
    if ":" in upper:
        prefix = upper.split(":", 1)[0]
        if prefix in _NON_EQUITY_VENUES or prefix.startswith("MT5"):
            return True
    return "/" in upper or upper.endswith("=X") or upper.endswith("=F") or upper.startswith("^")


def _tf_ms_or_zero(tf: str | None) -> int:
    if not tf or not isinstance(tf, str):
        return 0
    try:
        ms = timeframe_ms(tf.strip(), approximate_calendar=True)
        return int(ms) if ms and ms > 0 else 0
    except ValueError:
        return 0


def resolve_mark_index_timeframe(timeframe: str | None, *, is_tick_driven: bool = False) -> str:
    """Resolve the finest exchange-supported timeframe for perpetual mark/index bars (minimum '1m')."""
    tf = str(timeframe or "1d").strip()
    if is_tick_driven or tf in CAP.SUB_MINUTE_TIMEFRAMES or tf in ("quotes", "trades", ""):
        return "1m"
    ms = _tf_ms_or_zero(tf)
    if 0 < ms < 60_000:
        return "1m"
    return tf


def resolve_ratio_timeframe(timeframe: str | None, *, is_tick_driven: bool = False) -> str:
    """Resolve the finest exchange-supported timeframe for derivative ratio series (minimum '5m')."""
    tf = str(timeframe or "1d").strip()
    if is_tick_driven or tf in CAP.SUB_MINUTE_TIMEFRAMES or tf in ("quotes", "trades", ""):
        return "5m"
    if tf in SUPPORTED_RATIO_TIMEFRAMES:
        return tf
    target_ms = _tf_ms_or_zero(tf)
    if target_ms <= 0 or target_ms < 300_000:
        return "5m"
    best = "5m"
    for cand in SUPPORTED_RATIO_TIMEFRAMES:
        cms = _tf_ms_or_zero(cand)
        if 0 < cms <= target_ms:
            best = cand
    return best


def default_magnifier_timeframe(primary_timeframe: str | None) -> str | None:
    """Return a default magnifier timeframe strictly finer than ``primary_timeframe``, or None if none exists."""
    primary_ms = _tf_ms_or_zero(primary_timeframe or "1d")
    if primary_ms <= 1_000:
        return None
    if primary_ms > 60_000:
        return "1m"
    return "1s"

# Canonical numeric columns stored by Market per derivative capability (modules/market/backend/store.py).
DERIVATIVE_CANONICAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "open_interest": ("value", "valueQuote"),
    "long_short_account_ratio": ("ratio", "longAccount", "shortAccount"),
    "top_trader_account_ratio": ("ratio", "longAccount", "shortAccount"),
    "top_trader_position_ratio": ("ratio", "longPosition", "shortPosition"),
    "taker_volume": ("ratio",),
}

# Canonical multi-column signal field mappings per derivative capability.
# Each entry maps capability -> tuple of (signal_field_name, candidate_source_columns).
DERIVATIVE_SIGNAL_FIELDS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "open_interest": (
        ("open_interest", ("value", "openInterest")),
        ("open_interest_value", ("valueQuote",)),
    ),
    "taker_volume": (
        ("taker_volume", ("ratio", "buySellRatio")),
    ),
    "long_short_account_ratio": (
        ("long_short_account_ratio", ("ratio", "longShortRatio")),
        ("long_account_ratio", ("longAccount",)),
        ("short_account_ratio", ("shortAccount",)),
    ),
    "top_trader_account_ratio": (
        ("top_trader_account_ratio", ("ratio", "longShortRatio")),
        ("top_trader_long_account", ("longAccount",)),
        ("top_trader_short_account", ("shortAccount",)),
    ),
    "top_trader_position_ratio": (
        ("top_trader_position_ratio", ("ratio", "longShortRatio")),
        ("top_trader_long_position", ("longPosition",)),
        ("top_trader_short_position", ("shortPosition",)),
    ),
}

LIQUIDATION_SIGNAL_FIELDS: tuple[str, ...] = (
    "liq_long",
    "liq_short",
    "liq_total",
    "liq_net",
    "liq_count",
)

DERIVATIVE_SIGNAL_FIELD_TO_EXTRA: dict[str, str] = {
    **{
        field_name: capability
        for capability, entries in DERIVATIVE_SIGNAL_FIELDS.items()
        for field_name, _ in entries
    },
    **{field_name: "liquidations" for field_name in LIQUIDATION_SIGNAL_FIELDS},
}

# Exact primary value column per derivative capability for SignalPanel alignment
# (Market canonical column first, followed by the single legacy Quant freeze key).
DERIVATIVE_SIGNAL_VALUE_KEYS: dict[str, tuple[str, ...]] = {
    "open_interest": ("value", "openInterest"),
    "long_short_account_ratio": ("ratio", "longShortRatio"),
    "top_trader_account_ratio": ("ratio", "longShortRatio"),
    "top_trader_position_ratio": ("ratio", "longShortRatio"),
    "taker_volume": ("ratio", "buySellRatio"),
}

_PERP_SETTLE_SUFFIXES: tuple[str, ...] = (":USDT", ":USD", ":USDC", ":BUSD", ":BTC", ":ETH")
_PERP_MARKERS: tuple[str, ...] = ("-SWAP", "_SWAP", "-PERP", "_PERP", ".PERP", "_SWAP_")


def _symbol_venue_upper(symbol: str, instrument: dict[str, Any] | None = None) -> str:
    if isinstance(instrument, dict):
        venue = str(instrument.get("venueId") or instrument.get("venue") or instrument.get("exchange") or "").strip().upper()
        if venue:
            return venue
    raw = str(symbol or "").strip().upper()
    if ":" in raw:
        prefix = raw.split(":", 1)[0].strip()
        if prefix:
            return prefix
    return ""


def _is_cn_equity_symbol(symbol: str, instrument: dict[str, Any] | None = None) -> bool:
    if isinstance(instrument, dict):
        return CAP.classify_instrument(instrument).market == "CN"
    upper = str(symbol or "").strip().upper()
    if not upper:
        return False
    if ":" in upper:
        prefix, body = upper.split(":", 1)
        if prefix in CAP.CN_VENUES:
            return True
        upper = body
    return upper.endswith((".SH", ".SS", ".SZ", ".BJ"))


def is_perpetual_symbol(symbol: str, instrument: dict[str, Any] | None = None) -> bool:
    """Return True if a symbol or resolved Market instrument represents a perpetual swap contract."""
    if isinstance(instrument, dict) and instrument.get("marketType") is not None:
        return str(instrument.get("marketType") or "").lower() == "swap"
    upper = str(symbol or "").strip().upper()
    if not upper:
        return False
    if "/" in upper and any(upper.endswith(sfx) for sfx in _PERP_SETTLE_SUFFIXES):
        return True
    if any(marker in upper for marker in _PERP_MARKERS):
        return True
    return upper.endswith(("SWAP", "PERP")) and ("-" in upper or "_" in upper or ":" in upper)


def fx_pair_candidates(code: str) -> tuple[str, ...]:
    """Candidate Market FX symbols for converting ``code`` to USD (matches ``freeze_extras._fx``)."""
    ccy = str(code or "").strip().upper()
    if not ccy or ccy == "USD":
        return ()
    candidates = [
        f"FX:{ccy}USD",
        f"FX:USD{ccy}",
        f"FX:{ccy}=X",
        f"FX:{ccy}USD=X",
        f"FX:USD{ccy}=X",
    ]
    if ccy == "CNH":
        candidates.extend(["FX:CNY=X", "FX:USDCNY=X"])
    return tuple(candidates)


def resolve_execution_mode(
    run_cfg: dict[str, Any] | None,
    *,
    fallback_event_mode: str | None = None,
) -> ExecutionMode:
    """Resolve canonical ``ExecutionMode`` strictly from ``run`` settings (never ``data.eventMode``)."""
    run = dict(run_cfg or {})
    if not run.get("eventMode") and fallback_event_mode:
        run["eventMode"] = fallback_event_mode
    try:
        return ExecutionMode.from_run_settings(run)
    except ValueError as exc:
        raise ContractError("invalid_input", str(exc)) from None


def _clean_source(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


@dataclass(frozen=True, slots=True)
class ResolvedRunDataPlan:
    """Normalized data plan shared across precheck, data freeze, and execution."""

    object_kind: str
    symbols: tuple[str, ...]
    list_id: str | None
    index: dict[str, Any] | None
    by_code: bool
    freeze_id: str | None
    timeframe: str
    start: str | None
    end: str | None
    source: str | None
    replace_source: bool
    execution_mode: ExecutionMode
    extras: tuple[str, ...]
    derived_series: tuple[dict[str, Any], ...]
    stop_trigger: str | None
    liquidation_enabled: bool
    funding_enabled: bool
    benchmark_symbol: str | None
    needs_irx: bool
    auto_fill_ticks: bool
    depth_conflict_resolution: str | None
    instruments: tuple[dict[str, Any], ...] = ()
    account_currency: str | None = None
    fx_symbols: tuple[str, ...] = ()
    cache_only: bool = False
    filing_date_mode: str = "strict"
    raw_financials: tuple[dict[str, Any], ...] = ()

    @property
    def aux_timeframe(self) -> str:
        """Timeframe used for perpetual mark/index bars (minimum '1m' for tick or sub-minute runs)."""
        return resolve_mark_index_timeframe(self.timeframe, is_tick_driven=self.execution_mode.is_tick_driven)

    @property
    def ratio_timeframe(self) -> str:
        """Timeframe used for derivative ratio extras (minimum '5m' for tick or fine bar runs)."""
        return resolve_ratio_timeframe(self.timeframe, is_tick_driven=self.execution_mode.is_tick_driven)

    def _instrument_map(self) -> dict[str, dict[str, Any]]:
        mapping: dict[str, dict[str, Any]] = {}
        for inst in self.instruments:
            if not isinstance(inst, dict):
                continue
            for key in ("instrumentId", "symbol", "displaySymbol", "column"):
                val = inst.get(key)
                if isinstance(val, str) and val:
                    mapping[val] = inst
            for raw_in in inst.get("inputs") or ():
                if isinstance(raw_in, str) and raw_in:
                    mapping[raw_in] = inst
        return mapping

    @property
    def perpetual_symbols(self) -> tuple[str, ...]:
        inst_map = self._instrument_map()
        return tuple(sym for sym in self.symbols if is_perpetual_symbol(sym, inst_map.get(sym)))

    @property
    def equity_symbols(self) -> tuple[str, ...]:
        """Equity symbols eligible for stock research extras (financials, shares, actions)."""
        if not self.instruments:
            return tuple(sym for sym in self.symbols if not _looks_like_non_equity_symbol(sym))
        inst_map = self._instrument_map()
        out: list[str] = []
        for sym in self.symbols:
            inst = inst_map.get(sym)
            if not isinstance(inst, dict):
                if not _looks_like_non_equity_symbol(sym):
                    out.append(sym)
                continue
            ac = str(inst.get("assetClass") or "").lower()
            mt = str(inst.get("marketType") or "").lower()
            venue = str(inst.get("venueId") or "").upper()
            if (
                inst.get("identityVersion") == 1
                or ac in _NON_EQUITY_ASSET_CLASSES
                or mt in ("swap", "cfd", "future", "option")
                or venue in _NON_EQUITY_VENUES
                or venue.startswith("MT5")
            ):
                continue
            if inst.get("adjustmentEligible", True):
                out.append(sym)
        return tuple(out)

    @property
    def financials_symbols(self) -> tuple[str, ...]:
        """Equity-only symbols eligible for corporate financial statements (excludes ETFs/funds)."""
        eq_syms = self.equity_symbols
        if not self.instruments:
            return eq_syms
        from .freeze_extras import _is_financials_equity

        inst_map = self._instrument_map()
        return tuple(sym for sym in eq_syms if _is_financials_equity(inst_map.get(sym)))

    @property
    def cn_equity_symbols(self) -> tuple[str, ...]:
        """CN equity/ETF symbols eligible for A-share margin trading research data."""
        inst_map = self._instrument_map()
        return tuple(sym for sym in self.equity_symbols if _is_cn_equity_symbol(sym, inst_map.get(sym)))

    @property
    def stock_daily_symbols(self) -> tuple[str, ...]:
        """Stock symbols needing daily bars for ``_materialize_stock_factors`` on intraday/tick runs."""
        if not self.instruments:
            return ()
        need_daily = (
            (not self.execution_mode.is_tick_driven and self.timeframe != "1d")
            or (self.execution_mode.is_tick_driven and "corporate_actions" in self.extras)
        )
        if not need_daily:
            return ()
        inst_map = self._instrument_map()
        return tuple(
            sym for sym in self.symbols
            if isinstance(inst_map.get(sym), dict) and bool(inst_map[sym].get("adjustmentEligible"))
        )

    @property
    def mandatory_fx_currencies(self) -> tuple[str, ...]:
        """Non-USD currencies strictly required for trading, settlement, `$size`, or explicit `fx` extra."""
        from .allocation_prep import money

        if not self.instruments:
            return ()
        ccys = {
            money(inst.get("currency") or inst.get("quote"))
            for inst in self.instruments
            if isinstance(inst, dict)
        } - {""}
        acct = money(self.account_currency)
        if acct:
            ccys.add(acct)
        if len(ccys) <= 1 and "fx" not in self.extras:
            return ()
        return tuple(sorted(ccys - {"USD", ""}))

    @property
    def required_fx_currencies(self) -> tuple[str, ...]:
        """Alias for ``mandatory_fx_currencies`` (reporting FX is resolved lazily as optional)."""
        return self.mandatory_fx_currencies

    def selection_kwargs(self) -> dict[str, Any]:
        return {
            "symbols": list(self.symbols) if (self.symbols and not self.list_id and not self.index) else None,
            "list_id": self.list_id,
            "index": self.index,
            "by_code": self.by_code,
        }


def _extract_strategy_run_flags(run: dict[str, Any], object_kind: str) -> dict[str, Any]:
    raw_ex = run.get("exchange")
    exchange: dict[str, Any] = raw_ex if isinstance(raw_ex, dict) else {}
    raw_costs = run.get("costs")
    costs: dict[str, Any] = raw_costs if isinstance(raw_costs, dict) else {}
    raw_bench = run.get("benchmark")
    benchmark: dict[str, Any] = raw_bench if isinstance(raw_bench, dict) else {}
    raw_rf = run.get("riskFree")
    risk_free: dict[str, Any] = raw_rf if isinstance(raw_rf, dict) else {}
    trigger = exchange.get("stopTrigger")
    bench_sym = (
        str(benchmark["symbol"]).strip()
        if object_kind == "strategy" and benchmark.get("kind") == "symbol" and benchmark.get("symbol")
        else None
    )
    return {
        "stop_trigger": trigger if trigger in ("last", "mark", "index") else None,
        "liquidation_enabled": bool(exchange.get("liquidation", True)),
        "funding_enabled": bool(costs.get("funding", True)),
        "benchmark_symbol": bench_sym,
        "needs_irx": object_kind == "strategy" and risk_free.get("basis") == "irx",
    }


def _resolve_selector(data: dict[str, Any]) -> dict[str, Any]:
    if any(data.get(k) for k in ("symbols", "list", "listId", "index", "universe", "candidates")):
        return universe_request(data)
    return {"symbols": None, "list_id": None, "index": None, "by_code": False}


def _resolve_plan_instruments(
    instruments: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    data: dict[str, Any],
) -> tuple[dict[str, Any], ...]:
    inst_tuple = tuple(item for item in (instruments or ()) if isinstance(item, dict))
    if not inst_tuple and isinstance(data.get("symbols"), list):
        return tuple(item for item in data["symbols"] if isinstance(item, dict))
    return inst_tuple


def _resolve_plan_end(end: str | None, data: dict[str, Any]) -> str | None:
    if end is not None:
        return None if str(end).strip().lower() in ("", "latest") else str(end)
    return resolve_until_intent(data)[1]


def _resolve_source_and_cache_flags(
    data: dict[str, Any],
    *,
    resolved_source: str | None,
    auto_fill_ticks: bool | None,
    depth_conflict_resolution: str | None,
    cache_only: bool | None,
) -> dict[str, Any]:
    source = _clean_source(resolved_source) or _clean_source(data.get("source"))
    resolution = depth_conflict_resolution if depth_conflict_resolution is not None else data.get("depthConflictResolution")
    replace_source = bool(data.get("replaceSource")) or (
        source is not None and resolution in ("use_deeper_free_source", "use_deeper_free")
    )
    eff_cache_only = bool(data.get("cacheOnly", False)) if cache_only is None else bool(cache_only)
    eff_auto_fill = False if eff_cache_only else (bool(auto_fill_ticks) or bool(data.get("autoFillTicks", False)))
    return {
        "source": source,
        "replace_source": replace_source,
        "auto_fill_ticks": eff_auto_fill,
        "depth_conflict_resolution": str(resolution) if resolution else None,
        "cache_only": eff_cache_only,
    }


def build_run_data_plan(
    *,
    data_cfg: dict[str, Any] | None,
    run_cfg: dict[str, Any] | None,
    object_kind: str = "strategy",
    symbols: list[str] | tuple[str, ...] | None = None,
    start: str | None = None,
    end: str | None = None,
    resolved_source: str | None = None,
    fallback_event_mode: str | None = None,
    auto_fill_ticks: bool | None = None,
    depth_conflict_resolution: str | None = None,
    instruments: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    fx_symbols: list[str] | tuple[str, ...] | None = None,
    cache_only: bool | None = None,
) -> ResolvedRunDataPlan:
    """Build a deterministic ``ResolvedRunDataPlan`` from normalized settings dicts and optional one-time overrides."""
    data = dict(data_cfg or {})
    run = dict(run_cfg or {})
    selector = _resolve_selector(data)
    eff_start = start if start is not None else (data.get("start") or data.get("since"))
    eff_end = _resolve_plan_end(end, data)
    mode = (
        resolve_execution_mode(run, fallback_event_mode=fallback_event_mode)
        if object_kind == "strategy"
        else ExecutionMode()
    )
    source_flags = _resolve_source_and_cache_flags(
        data,
        resolved_source=resolved_source,
        auto_fill_ticks=auto_fill_ticks,
        depth_conflict_resolution=depth_conflict_resolution,
        cache_only=cache_only,
    )
    flags = _extract_strategy_run_flags(run, object_kind)
    return ResolvedRunDataPlan(
        object_kind=str(object_kind or "strategy"),
        symbols=tuple(normalize_symbol_list(symbols if symbols is not None else selector["symbols"])),
        list_id=selector["list_id"],
        index=normalize_index_spec(selector["index"]),
        by_code=bool(selector["by_code"]),
        freeze_id=str(data["freezeId"]) if data.get("freezeId") else None,
        timeframe=str(data.get("timeframe") or "1d"),
        start=str(eff_start) if eff_start else None,
        end=eff_end,
        execution_mode=mode,
        extras=tuple(str(x) for x in (data.get("extras") or ()) if x),
        derived_series=tuple(item for item in (data.get("derivedSeries") or ()) if isinstance(item, dict)),
        instruments=_resolve_plan_instruments(instruments, data),
        account_currency=str(run.get("currency") or "").strip().upper() or None,
        fx_symbols=tuple(str(s) for s in (fx_symbols or ()) if str(s).strip()),
        filing_date_mode=str(data.get("filingDateMode") or "strict"),
        raw_financials=tuple(item for item in (data.get("rawFinancials") or ()) if isinstance(item, dict)),
        **source_flags,
        **flags,
    )


async def resolve_universe_symbols(
    *,
    ctx: Any,
    lists: Any = None,
    symbols: Any = None,
    list_id: str | None = None,
    index: Any = None,
    start: str | None = None,
    end: str | None = None,
    cache_only: bool = False,
) -> list[str]:
    """Expand a universe selector (``symbols``, ``list``, or ``index``) into deduplicated symbol IDs."""
    if list_id and lists is not None:
        return normalize_symbol_list(lists.read(list_id)["members"])
    if symbols:
        return normalize_symbol_list(symbols)
    index_spec = normalize_index_spec(index)
    if index_spec and ctx is not None and hasattr(ctx, "call"):
        mock_actions = getattr(ctx, "actions", None)
        if not isinstance(mock_actions, dict) or "market.read_research" in mock_actions:
            window = {
                **({"start": start} if start else {}),
                **({"end": end} if end else {}),
                "asOf": datetime.now(UTC).isoformat(),
            }
            members = await research_inputs.read_pages(
                ctx,
                {**window, "data": "members", "index": index_spec},
                cache_only=cache_only,
            )
            return list(dict.fromkeys(r["instrumentId"] for r in members["rows"] if r.get("instrumentId")))
    return []


async def resolve_plan_symbols(
    obj: dict[str, Any],
    services: Any,
    *,
    start: str | None,
    end: str | None,
    cache_only: bool = False,
) -> list[str]:
    """Resolve all symbols for a precheck plan, including watchlists, index constituents, and allocation pools."""
    settings = obj.get("settings") or {}
    data_cfg = settings.get("data") or {}
    if data_cfg.get("freezeId"):
        return []
    selector = universe_request(data_cfg)
    resolved = await resolve_universe_symbols(
        ctx=getattr(services, "ctx", None),
        lists=getattr(services, "lists", None),
        symbols=selector["symbols"],
        list_id=selector["list_id"],
        index=selector["index"],
        start=start,
        end=end,
        cache_only=cache_only,
    )
    if resolved:
        return resolved
    if str(obj.get("kind") or "") == "allocation":
        pool = (settings.get("params") or {}).get("pool") or []
        asset_rows = [
            row for row in pool
            if isinstance(row, dict) and not row.get("versionId") and not row.get("strategyObjectId")
        ]
        if asset_rows:
            return normalize_symbol_list(asset_rows)
    return []


def _append_unique_spec(specs: list[dict[str, Any]], seen: set[tuple[Any, ...]], spec: dict[str, Any]) -> None:
    key = (spec.get("kind"), spec.get("timeframe"), spec.get("priceBasis"), spec.get("provider"), spec.get("key"))
    if key not in seen:
        seen.add(key)
        specs.append(spec)


def _primary_specs(plan: ResolvedRunDataPlan, *, verify_tick_kind: str | None) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    if verify_tick_kind in ("quotes", "trades"):
        _append_unique_spec(specs, seen, {"kind": verify_tick_kind})
        return specs

    mode = plan.execution_mode
    if mode.is_tick_driven:
        _append_unique_spec(specs, seen, {"kind": mode.event_mode})
    else:
        _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": plan.timeframe, "priceBasis": "last"})
        if mode.uses_magnifier:
            mag_tf = mode.magnifier_timeframe or default_magnifier_timeframe(plan.timeframe)
            if mag_tf and mag_tf != plan.timeframe:
                _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": mag_tf, "priceBasis": "last"})
        elif mode.uses_intrabar_tick:
            _append_unique_spec(specs, seen, {"kind": mode.tick_kind or "quotes"})

    for extra_kind in plan.extras:
        if extra_kind in DERIVATIVE_CAPABILITIES:
            spec: dict[str, Any] = {"kind": extra_kind}
            if extra_kind != "open_interest":
                spec["timeframe"] = plan.ratio_timeframe
            _append_unique_spec(specs, seen, spec)

    for d_item in plan.derived_series:
        provider = str(d_item.get("provider") or "").strip()
        key = str(d_item.get("key") or "").strip()
        if provider and key:
            d_spec: dict[str, Any] = {"kind": "derived_value", "provider": provider, "key": key}
            if d_item.get("timeframe"):
                d_spec["timeframe"] = str(d_item["timeframe"])
            _append_unique_spec(specs, seen, d_spec)
    return specs


def _perpetual_specs(plan: ResolvedRunDataPlan) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    wants_funding_extra = any(k in ("funding", "funding_rate") for k in plan.extras)
    if "mark" in plan.extras:
        _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "mark"})
    if "index" in plan.extras:
        _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "index"})
    if plan.object_kind == "strategy":
        if plan.stop_trigger in ("mark", "index"):
            _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": plan.stop_trigger})
        if plan.liquidation_enabled:
            _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "mark"})
        if plan.execution_mode.uses_magnifier:
            mag_tf = plan.execution_mode.magnifier_timeframe or default_magnifier_timeframe(plan.timeframe)
            if mag_tf and mag_tf != plan.timeframe and resolve_mark_index_timeframe(mag_tf) == mag_tf:
                if plan.stop_trigger in ("mark", "index"):
                    _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": mag_tf, "priceBasis": plan.stop_trigger})
                if plan.liquidation_enabled:
                    _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": mag_tf, "priceBasis": "mark"})
        if plan.funding_enabled or wants_funding_extra:
            _append_unique_spec(specs, seen, {"kind": "funding_rate"})
            _append_unique_spec(specs, seen, {"kind": "bars", "timeframe": "1h", "priceBasis": "mark"})
    elif wants_funding_extra:
        _append_unique_spec(specs, seen, {"kind": "funding_rate"})
    return specs


def _premium_perp_spec_groups(
    plan: ResolvedRunDataPlan,
    perp_syms: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Split perpetual symbols into native-premium vs mark/index-derived-premium groups."""
    if "premium" not in plan.extras or not perp_syms:
        return [], []
    inst_map = plan._instrument_map()
    native_syms: list[str] = []
    derived_syms: list[str] = []
    for sym in perp_syms:
        venue = _symbol_venue_upper(sym, inst_map.get(sym))
        if not venue or venue in _NATIVE_PREMIUM_VENUES:
            native_syms.append(sym)
        elif venue in _MARK_INDEX_DERIVABLE_VENUES:
            derived_syms.append(sym)
    return native_syms, derived_syms


RESEARCH_LOOKBACK_DAYS = 520


def _prior_days_start(start: str, days: int) -> str:
    try:
        return (date.fromisoformat(str(start)[:10]) - timedelta(days=days)).isoformat()
    except ValueError:
        return str(start)


def research_lookback_window(
    start: str | None,
    end: str | None = None,
    *,
    lookback_days: int = RESEARCH_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """Unified pre-window lookback (default 520d) for financials, shares, and corporate actions."""
    out: dict[str, Any] = {}
    if start:
        out["start"] = _prior_days_start(str(start), lookback_days)
    if end:
        out["end"] = str(end)
    return out


def _prior_30d_start(start: str) -> str:
    return _prior_days_start(start, 30)


def build_liquidations_estimate_request(
    symbols: list[str] | tuple[str, ...],
    *,
    timeframe: str,
    start: str,
    end: str | None = None,
) -> dict[str, Any]:
    """Build a canonical ``market.estimate_fetch`` request for remote periodic liquidations."""
    return {
        "symbols": list(dict.fromkeys(str(s) for s in symbols if str(s).strip())),
        "data": [{"kind": "liquidations", "timeframe": str(timeframe or "1d")}],
        "start": start,
        **({"end": end} if end else {}),
    }


def required_market_specs(
    plan: ResolvedRunDataPlan,
    *,
    verify_tick_kind: str | None = None,
    liquidation_remote_symbols: list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Build merged batch request(s) for ``market.estimate_fetch`` matching freeze semantics 1:1."""
    use_index_fallback = not plan.symbols and plan.index is not None and not plan.cache_only
    if (not plan.symbols and not use_index_fallback) or not plan.start:
        return []

    primary_specs = _primary_specs(plan, verify_tick_kind=verify_tick_kind)
    source_fields: dict[str, Any] = {}
    if plan.source:
        source_fields["source"] = plan.source
        if plan.replace_source:
            source_fields["replaceSource"] = True
    window_fields = {"start": plan.start, **({"end": plan.end} if plan.end else {})}

    perp_syms = () if (verify_tick_kind is not None or use_index_fallback) else plan.perpetual_symbols
    perp_specs = _perpetual_specs(plan) if perp_syms else []
    wants_funding_mark = (
        plan.object_kind != "strategy"
        and bool(perp_syms)
        and any(k in ("funding", "funding_rate") for k in plan.extras)
    )
    funding_mark_syms: list[str] = []
    if wants_funding_mark:
        inst_map_f = plan._instrument_map()
        mark_venues = _NATIVE_PREMIUM_VENUES | _MARK_INDEX_DERIVABLE_VENUES
        for sym in perp_syms:
            venue = _symbol_venue_upper(sym, inst_map_f.get(sym))
            if not venue or venue in mark_venues:
                funding_mark_syms.append(sym)
    funding_mark_all = wants_funding_mark and len(funding_mark_syms) == len(perp_syms)
    if funding_mark_all:
        seen_fm = {(s.get("kind"), s.get("timeframe"), s.get("priceBasis"), s.get("provider"), s.get("key")) for s in perp_specs}
        _append_unique_spec(perp_specs, seen_fm, {"kind": "bars", "timeframe": "1h", "priceBasis": "mark"})
    prem_native_syms, prem_derived_syms = _premium_perp_spec_groups(plan, perp_syms)
    prem_all_native = bool(prem_native_syms) and len(prem_native_syms) == len(perp_syms) and not prem_derived_syms
    prem_all_derived = bool(prem_derived_syms) and len(prem_derived_syms) == len(perp_syms) and not prem_native_syms
    if prem_all_native:
        seen_p = {(s.get("kind"), s.get("timeframe"), s.get("priceBasis"), s.get("provider"), s.get("key")) for s in perp_specs}
        _append_unique_spec(perp_specs, seen_p, {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "premium"})
    elif prem_all_derived:
        seen_p = {(s.get("kind"), s.get("timeframe"), s.get("priceBasis"), s.get("provider"), s.get("key")) for s in perp_specs}
        _append_unique_spec(perp_specs, seen_p, {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "mark"})
        _append_unique_spec(perp_specs, seen_p, {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "index"})

    requests: list[dict[str, Any]] = []
    if use_index_fallback:
        requests.append({"index": plan.index, "data": primary_specs, **window_fields, **source_fields})
    elif perp_syms and len(perp_syms) == len(plan.symbols):
        merged = list(primary_specs)
        seen = {(s.get("kind"), s.get("timeframe"), s.get("priceBasis"), s.get("provider"), s.get("key")) for s in merged}
        for spec in perp_specs:
            _append_unique_spec(merged, seen, spec)
        requests.append({"symbols": list(plan.symbols), "data": merged, **window_fields, **source_fields})
    else:
        requests.append({"symbols": list(plan.symbols), "data": primary_specs, **window_fields, **source_fields})
        if perp_syms and perp_specs:
            requests.append({"symbols": list(perp_syms), "data": perp_specs, **window_fields, **source_fields})

    if wants_funding_mark and not funding_mark_all and funding_mark_syms:
        requests.append({
            "symbols": funding_mark_syms,
            "data": [{"kind": "bars", "timeframe": "1h", "priceBasis": "mark"}],
            **window_fields,
            **source_fields,
        })

    if not prem_all_native and not prem_all_derived:
        if prem_native_syms:
            requests.append({
                "symbols": prem_native_syms,
                "data": [{"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "premium"}],
                **window_fields,
                **source_fields,
            })
        if prem_derived_syms:
            requests.append({
                "symbols": prem_derived_syms,
                "data": [
                    {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "mark"},
                    {"kind": "bars", "timeframe": plan.aux_timeframe, "priceBasis": "index"},
                ],
                **window_fields,
                **source_fields,
            })

    if verify_tick_kind is None:
        stock_daily_syms = plan.stock_daily_symbols
        if stock_daily_syms:
            requests.append({
                "symbols": list(stock_daily_syms),
                "data": [{"kind": "bars", "timeframe": "1d", "priceBasis": "last"}],
                **window_fields,
                **source_fields,
            })

        aux_symbols: list[str] = []
        if plan.object_kind == "strategy":
            if plan.benchmark_symbol:
                aux_symbols.append(plan.benchmark_symbol)
            if plan.needs_irx:
                aux_symbols.append("^IRX")
        if plan.fx_symbols:
            aux_symbols.extend(plan.fx_symbols)
        elif plan.required_fx_currencies:
            for ccy in plan.required_fx_currencies:
                aux_symbols.append("FX:CNY=X" if ccy == "CNH" else f"FX:{ccy}=X")
        aux_symbols = list(dict.fromkeys(aux_symbols))
        if aux_symbols:
            aux_window = {"start": _prior_30d_start(plan.start), **({"end": plan.end} if plan.end else {})}
            requests.append({
                "symbols": aux_symbols,
                "data": [{"kind": "bars", "timeframe": "1d", "priceBasis": "last"}],
                **aux_window,
            })

    eq_syms = list(plan.equity_symbols)
    fin_syms = list(plan.financials_symbols)
    wants_financials = ("financials" in plan.extras) or bool(plan.raw_financials)
    wants_shares = "shares" in plan.extras
    wants_actions = "corporate_actions" in plan.extras
    include_research = (verify_tick_kind is None) or wants_financials
    use_index_for_research = use_index_fallback
    if (eq_syms or use_index_for_research) and include_research:
        target_field: dict[str, Any] = {"index": plan.index} if use_index_for_research else {"symbols": eq_syms}
        research_win = research_lookback_window(plan.start, plan.end)
        if wants_financials:
            if use_index_for_research or fin_syms:
                fin_target: dict[str, Any] = {"index": plan.index} if use_index_for_research else {"symbols": fin_syms}
                fin_data = [{"kind": "financials"}]
                if wants_shares:
                    fin_data.append({"kind": "shares"})
                requests.append({
                    **fin_target,
                    "data": fin_data,
                    "pitMode": plan.filing_date_mode,
                    **research_win,
                })
        elif wants_shares:
            # Non-financials shares path (HK, legacy $size/$shares, code_universe): omit pitMode.
            requests.append({
                **target_field,
                "data": [{"kind": "shares"}],
                **research_win,
            })
        if wants_actions:
            requests.append({
                **target_field,
                "data": [{"kind": "actions"}],
                **research_win,
            })
        if "margin" in plan.extras and verify_tick_kind is None:
            cn_syms = list(plan.cn_equity_symbols)
            if use_index_for_research or cn_syms:
                margin_target: dict[str, Any] = {"index": plan.index} if use_index_for_research else {"symbols": cn_syms}
                requests.append({
                    **margin_target,
                    "data": [{"kind": "margin"}],
                    **window_fields,
                })
    if (
        liquidation_remote_symbols
        and verify_tick_kind is None
        and not plan.cache_only
        and "liquidations" in plan.extras
    ):
        liq_req = build_liquidations_estimate_request(
            liquidation_remote_symbols,
            timeframe=plan.timeframe,
            start=plan.start,
            end=plan.end,
        )
        if liq_req["symbols"]:
            requests.append(liq_req)
    return requests
