"""Single-source-of-truth Strategy Capability Registry backed by Market ``read_coverage.capabilities`` and AST code inspection.

Derives selectable timeframes (including ``1s``–``30s`` and common intraday multiples), event modes
(``bars``/``quotes``/``trades`` intersected with AST-detected Strategy callbacks), dynamic intrabar modes
(``ohlc``/``magnifier``/``tick``), allowed ``positionModes`` per market, cost/exchange field visibility,
admission rules, and derivative data availability.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_divides, timeframe_ms

from ..native import capabilities as CAP
from . import market_inputs, strategy_settings
from .materials import plain

ALL_TIMEFRAMES: tuple[str, ...] = CAP.ALL_STRATEGY_TIMEFRAMES
SUB_MINUTE_TIMEFRAMES: frozenset[str] = CAP.SUB_MINUTE_TIMEFRAMES
STANDARD_BAR_TIMEFRAMES: frozenset[str] = CAP.STANDARD_BAR_TIMEFRAMES
SIGNAL_TIMEFRAMES: tuple[str, ...] = tuple(
    tf for tf in ALL_TIMEFRAMES if tf not in SUB_MINUTE_TIMEFRAMES
)
# Timeframes already probed explicitly by Market's read_coverage summary; never re-enable one Market explicitly excluded.
_MARKET_PROBED_TIMEFRAMES: frozenset[str] = frozenset({
    "1s", "5s", "15s", "30s", "1m", "5m", "15m", "30m", "1h", "4h", "1d",
})
_DERIVED_STANDARD_TIMEFRAMES: frozenset[str] = STANDARD_BAR_TIMEFRAMES - _MARKET_PROBED_TIMEFRAMES
_DERIVED_SUB_MINUTE_TIMEFRAMES: frozenset[str] = SUB_MINUTE_TIMEFRAMES - _MARKET_PROBED_TIMEFRAMES
POSITION_MODES_BY_MARKET: dict[str, tuple[str, ...]] = CAP.POSITION_MODES_BY_MARKET

ORDER_TYPES: tuple[str, ...] = (
    "market", "limit", "stop_market", "take_profit", "stop_limit", "bracket", "trailing_stop",
)

SUPPORTED_MARKET_EXTRAS: tuple[str, ...] = (
    "buyVolume",
    "sellVolume",
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "liquidations",
    "mark",
    "index",
    "premium",
    "derived_value",
)


def allowed_position_modes(markets: list[str] | set[str]) -> list[str]:
    """Intersection of allowed positionModes across all participating markets (always includes 'net')."""
    return CAP.allowed_position_modes_for_markets(markets)


def _safe_tf_ms(tf: str | None) -> int | None:
    if not tf or not isinstance(tf, str):
        return None
    try:
        ms = timeframe_ms(tf.strip(), approximate_calendar=True)
        return int(ms) if ms and ms > 0 else None
    except ValueError:
        return None


def _expand_timeframes(base_tfs: set[str], pool: frozenset[str], *, continuous: bool) -> set[str]:
    """Expand base Market timeframes into all cleanly divisible timeframes within ``pool`` (preserving <1m isolation)."""
    if not base_tfs:
        return set()
    expanded: set[str] = set()
    for target in pool:
        if target in base_tfs:
            expanded.add(target)
            continue
        for base in base_tfs:
            try:
                if timeframe_divides(base, target, continuous=continuous):
                    expanded.add(target)
                    break
            except ValueError:
                continue
    return expanded


def _lookup_summary(
    inst: dict[str, Any],
    coverage_capabilities: dict[str, dict[str, Any]] | None,
) -> dict[str, Any] | None:
    if not isinstance(coverage_capabilities, dict):
        return None
    for key in (inst.get("instrumentId"), inst.get("symbol"), inst.get("displaySymbol")):
        if isinstance(key, str) and key in coverage_capabilities and isinstance(coverage_capabilities[key], dict):
            return coverage_capabilities[key]
    return None


def _intersect_universe_capabilities(
    inst_list: list[dict[str, Any]],
    coverage_capabilities: dict[str, dict[str, Any]] | None,
) -> tuple[bool, bool, bool, set[str], set[str]]:
    """Intersect Market ``InstrumentCoverageSummary`` entries across all participating instruments.

    - Empty universe -> platform defaults (all timeframes + bars/quotes/trades enabled).
    - Non-empty universe -> strict intersection across instruments; any instrument missing a
      Market coverage summary safely falls back to conservative bar-only defaults
      (sub-minute/quotes/trades disabled, standard minute/daily bar timeframes allowed).
    """
    if not inst_list:
        return True, True, True, set(STANDARD_BAR_TIMEFRAMES), set(SUB_MINUTE_TIMEFRAMES)

    sub_min_ok = True
    quotes_ok = True
    trades_ok = True
    bar_tfs: set[str] | None = None
    sub_tfs: set[str] | None = None

    for inst in inst_list:
        summary = _lookup_summary(inst, coverage_capabilities)
        cal_id = str(inst.get("calendarId") or "").upper()
        continuous = cal_id in ("24_7", "CRYPTO", "FX_24_5")
        if summary is None:
            sub_min_ok = False
            quotes_ok = False
            trades_ok = False
            inst_bar_tfs = set(STANDARD_BAR_TIMEFRAMES)
            inst_sub_tfs: set[str] = set()
        else:
            inst_sub_ok = bool(summary.get("supportsSubMinute", False))
            sub_min_ok = sub_min_ok and inst_sub_ok
            quotes_ok = quotes_ok and bool(summary.get("supportsQuotesHistory", False))
            trades_ok = trades_ok and bool(summary.get("supportsTradesHistory", False))
            raw_bar = summary.get("barTimeframes")
            if isinstance(raw_bar, (list, tuple, set)) and raw_bar:
                raw_bar_set = {str(tf) for tf in raw_bar if str(tf) and str(tf) not in SUB_MINUTE_TIMEFRAMES}
                inst_bar_tfs = raw_bar_set | _expand_timeframes(raw_bar_set, _DERIVED_STANDARD_TIMEFRAMES, continuous=continuous)
            else:
                inst_bar_tfs = set(STANDARD_BAR_TIMEFRAMES)
            raw_sub = summary.get("subMinuteTimeframes")
            if isinstance(raw_sub, (list, tuple, set)) and raw_sub:
                raw_sub_set = {str(tf) for tf in raw_sub if str(tf) in SUB_MINUTE_TIMEFRAMES}
                inst_sub_tfs = raw_sub_set | _expand_timeframes(raw_sub_set, _DERIVED_SUB_MINUTE_TIMEFRAMES, continuous=True)
            else:
                inst_sub_tfs = set(SUB_MINUTE_TIMEFRAMES) if inst_sub_ok else set()
        bar_tfs = inst_bar_tfs if bar_tfs is None else (bar_tfs & inst_bar_tfs)
        sub_tfs = inst_sub_tfs if sub_tfs is None else (sub_tfs & inst_sub_tfs)

    eff_sub_tfs = (sub_tfs or set()) if sub_min_ok else set()
    eff_sub_ok = sub_min_ok and bool(eff_sub_tfs)
    return eff_sub_ok, quotes_ok, trades_ok, (bar_tfs if bar_tfs is not None else set(STANDARD_BAR_TIMEFRAMES)), eff_sub_tfs


def _build_timeframe_options(
    sub_min_ok: bool,
    allowed_bar_tfs: set[str],
    allowed_sub_tfs: set[str],
) -> list[dict[str, Any]]:
    tf_items: list[dict[str, Any]] = []
    for tf in ALL_TIMEFRAMES:
        is_sub = tf in SUB_MINUTE_TIMEFRAMES
        if is_sub:
            enabled = sub_min_ok and (tf in allowed_sub_tfs)
            reason = None if enabled else t("Sub-minute bars require a market source that provides native second bars or ticks.")
        else:
            enabled = tf in allowed_bar_tfs
            reason = None if enabled else t("Timeframe '{timeframe}' is not supported by all instruments in this universe.", timeframe=tf)
        tf_items.append({"id": tf, "enabled": enabled, "disabled": not enabled, "subMinute": is_sub, "reason": reason})
    return tf_items


def build_signal_timeframe_options(
    instruments: list[dict[str, Any]] | None = None,
    *,
    coverage_capabilities: dict[str, dict[str, Any]] | None = None,
    is_index: bool = False,
) -> list[dict[str, Any]]:
    """Build structured CapabilityOption entries for Signal's timeframe selector."""
    if is_index:
        index_reason = t("Index constituent universes only support daily bars.")
        return [
            {
                "id": tf,
                "enabled": tf == "1d",
                "disabled": tf != "1d",
                "reason": None if tf == "1d" else index_reason,
            }
            for tf in SIGNAL_TIMEFRAMES
        ]

    inst_list = list(instruments or [])
    if not inst_list or not isinstance(coverage_capabilities, dict):
        allowed_bar_tfs: set[str] = set(STANDARD_BAR_TIMEFRAMES)
    else:
        intersected: set[str] | None = None
        for inst in inst_list:
            summary = _lookup_summary(inst, coverage_capabilities)
            cal_id = str(inst.get("calendarId") or "").upper()
            continuous = cal_id in ("24_7", "CRYPTO", "FX_24_5")
            if summary is None:
                inst_bar_tfs = set(STANDARD_BAR_TIMEFRAMES)
            else:
                raw_bar = summary.get("barTimeframes")
                if isinstance(raw_bar, (list, tuple, set)):
                    raw_bar_set = {
                        str(tf) for tf in raw_bar
                        if str(tf) and str(tf) not in SUB_MINUTE_TIMEFRAMES
                    }
                    inst_bar_tfs = raw_bar_set | _expand_timeframes(
                        raw_bar_set,
                        _DERIVED_STANDARD_TIMEFRAMES,
                        continuous=continuous,
                    )
                else:
                    inst_bar_tfs = set(STANDARD_BAR_TIMEFRAMES)
            intersected = inst_bar_tfs if intersected is None else (intersected & inst_bar_tfs)
        allowed_bar_tfs = set(STANDARD_BAR_TIMEFRAMES) if intersected is None else intersected

    options: list[dict[str, Any]] = []
    for tf in SIGNAL_TIMEFRAMES:
        enabled = tf in allowed_bar_tfs
        reason = (
            None
            if enabled
            else t("Timeframe '{timeframe}' is not supported by all instruments in this universe.", timeframe=tf)
        )
        options.append({
            "id": tf,
            "enabled": enabled,
            "disabled": not enabled,
            "reason": reason,
        })
    return options


def _build_event_mode_options(
    market_quotes_ok: bool,
    market_trades_ok: bool,
    code_caps: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], str]:
    code_restricts = bool(code_caps and code_caps.get("parsed") and code_caps.get("hasEventHandler"))
    code_modes = set(code_caps["supportedEventModes"]) if code_restricts and code_caps else {"bars", "quotes", "trades"}
    code_reasons = (code_caps.get("eventModeReasons") or {}) if code_restricts and code_caps else {}

    def _entry(mode_id: str, market_ok: bool, market_reason: str) -> dict[str, Any]:
        code_ok = mode_id in code_modes
        enabled = market_ok and code_ok
        reason = None if enabled else (str(code_reasons[mode_id]) if not code_ok and code_reasons.get(mode_id) else market_reason)
        return {"id": mode_id, "enabled": enabled, "reason": reason}

    event_modes = [
        _entry("bars", True, t("Bar mode is not supported by the strategy code.")),
        _entry("quotes", market_quotes_ok, t("Real quote ticks (Bid/Ask) are not available for the current universe's free sources.")),
        _entry("trades", market_trades_ok, t("Real trade ticks are not available for the current universe's free sources.")),
    ]
    rec = code_caps.get("recommendedEventMode") if code_restricts and code_caps else None
    default_mode = str(rec) if rec in ("bars", "quotes", "trades") else "bars"
    return event_modes, default_mode


def _build_intrabar_mode_options(
    enabled_tfs: list[str],
    timeframe: str | None,
    tick_intrabar_ok: bool,
) -> list[dict[str, Any]]:
    primary_ms = _safe_tf_ms(timeframe)
    if timeframe and primary_ms is not None:
        finer_tfs = [tf for tf in enabled_tfs if (ms := _safe_tf_ms(tf)) is not None and ms < primary_ms]
        magnifier_ok = len(finer_tfs) > 0
        magnifier_reason = None if magnifier_ok else t("No finer bar timeframe is available below '{timeframe}' for this universe.", timeframe=timeframe)
    else:
        magnifier_ok = len(enabled_tfs) >= 2
        magnifier_reason = None if magnifier_ok else t("Only a single bar timeframe is available for this universe.")
    return [
        {"id": "ohlc", "enabled": True, "reason": None},
        {"id": "magnifier", "enabled": magnifier_ok, "reason": magnifier_reason},
        {
            "id": "tick",
            "enabled": tick_intrabar_ok,
            "reason": None if tick_intrabar_ok else t("Real tick intrabar simulation requires real quotes or trades from Market."),
        },
    ]


def _is_heterogeneous_fx_pool(
    inst_list: list[dict[str, Any]],
    inst_caps: list[CAP.AssetCapability],
    terms_by_id: dict[str, dict[str, Any]] | None = None,
) -> bool:
    fx_or_cfd = [inst for inst, cap in zip(inst_list, inst_caps, strict=True) if cap.market in ("FX", "MT5_CFD")]
    if len(fx_or_cfd) <= 1:
        return False
    if len({c.market for c in inst_caps}) > 1:
        return True
    if isinstance(terms_by_id, dict) and terms_by_id:
        ticks: set[float] = set()
        spreads: set[float] = set()
        resolved_all = True
        for inst in fx_or_cfd:
            iid = str(inst.get("instrumentId") or inst.get("column") or inst.get("symbol") or "")
            item = terms_by_id.get(iid)
            if not isinstance(item, dict):
                resolved_all = False
                break
            if item.get("priceIncrement") is not None:
                ticks.add(round(float(item["priceIncrement"]), 8))
            fx = item.get("fx") if isinstance(item.get("fx"), dict) else None
            cfd = item.get("cfd") if isinstance(item.get("cfd"), dict) else None
            if fx and fx.get("defaultHalfSpreadAbs") is not None:
                spreads.add(round(float(fx["defaultHalfSpreadAbs"]), 8))
            elif cfd and cfd.get("spread") is not None:
                pt = float(cfd.get("point") or cfd.get("tickSize") or item.get("priceIncrement") or 0.0)
                spreads.add(round(0.5 * float(cfd["spread"]) * pt, 8))
        if resolved_all:
            return len(ticks) > 1 or len(spreads) > 1
    symbols = {
        str(inst.get("column") or inst.get("displaySymbol") or inst.get("symbol") or inst.get("instrumentId") or "").upper()
        for inst in fx_or_cfd
    }
    return len(symbols) > 1


def _build_control_capabilities(
    inst_list: list[dict[str, Any]],
    inst_caps: list[CAP.AssetCapability],
    run_cfg: dict[str, Any] | None,
    terms_by_id: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build DES-02 (latencyMs) and DES-03 (spread) capability descriptors."""
    run = run_cfg if isinstance(run_cfg, dict) else {}
    ev_mode = str(run.get("eventMode") or "bars")
    intrabar = str(run.get("intrabar") or "ohlc")
    tick_kind = str(run.get("tickKind") or "quotes")

    has_sub_bar = ev_mode in ("quotes", "trades") or intrabar in ("tick", "magnifier")
    ohlc_reason = t(
        "Order latency requires sub-bar timestamps (magnifier or tick execution) and is disabled in pure OHLC bar mode."
    )
    latency_control = {
        "enabled": has_sub_bar,
        "reason": None if has_sub_bar else ohlc_reason,
        "enabledInModes": ["quotes", "trades", "bars:magnifier", "bars:tick"],
        "disabledInModes": ["bars:ohlc"],
        "ohlcDisabledReason": ohlc_reason,
    }

    uses_real_quotes = ev_mode == "quotes" or (ev_mode == "bars" and intrabar == "tick" and tick_kind != "trades")
    fixed_spread_editable = not uses_real_quotes
    fixed_spread_reason = (
        t("Real Bid/Ask quote ticks drive execution directly; fixed spread overrides are disabled in quote-tick mode.")
        if uses_real_quotes
        else None
    )
    heterogeneous_fx = _is_heterogeneous_fx_pool(inst_list, inst_caps, terms_by_id=terms_by_id)
    heterogeneous_reason = (
        t("Single scalar halfSpreadAbs is disabled for heterogeneous multi-symbol FX/CFD pools; per-instrument defaults apply automatically or use halfSpreadBps.")
        if heterogeneous_fx
        else None
    )
    spread_control = {
        "spreadMode": "real_bid_ask" if uses_real_quotes else "synthetic_fixed",
        "fixedSpreadEditable": fixed_spread_editable,
        "fixedSpreadReason": fixed_spread_reason,
        "halfSpreadAbsEnabled": fixed_spread_editable and not heterogeneous_fx,
        "halfSpreadAbsReason": fixed_spread_reason if not fixed_spread_editable else heterogeneous_reason,
        "isHeterogeneousFxPool": heterogeneous_fx,
    }
    return latency_control, spread_control


def build_strategy_capabilities(
    instruments: list[dict[str, Any]] | None = None,
    *,
    coverage_capabilities: dict[str, dict[str, Any]] | None = None,
    market_capabilities: dict[str, Any] | None = None,
    timeframe: str | None = None,
    source: str | None = None,
    run_cfg: dict[str, Any] | None = None,
    terms_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the unified Strategy capability registry for a universe, timeframe, and optional strategy source."""
    inst_list = list(instruments or [])
    inst_caps = [CAP.classify_instrument(inst) for inst in inst_list]
    markets = list(dict.fromkeys(c.market for c in inst_caps)) if inst_caps else []
    mkt_set = set(markets)

    sub_min_ok, market_quotes_ok, market_trades_ok, allowed_bar_tfs, allowed_sub_tfs = _intersect_universe_capabilities(
        inst_list, coverage_capabilities
    )
    if isinstance(market_capabilities, dict):
        avail_caps = set(market_capabilities.get("capabilities") or ())
        if avail_caps:
            market_quotes_ok = market_quotes_ok and ("quotes" in avail_caps)
            market_trades_ok = market_trades_ok and ("trades" in avail_caps)

    tf_items = _build_timeframe_options(sub_min_ok, allowed_bar_tfs, allowed_sub_tfs)
    code_caps = CAP.inspect_strategy_callbacks(source) if source is not None else None
    event_modes, default_event_mode = _build_event_mode_options(market_quotes_ok, market_trades_ok, code_caps)
    enabled_tfs = [item["id"] for item in tf_items if item["enabled"]]
    intrabar_modes = _build_intrabar_mode_options(enabled_tfs, timeframe, market_quotes_ok or market_trades_ok)

    pos_modes_allowed = allowed_position_modes(markets)
    position_modes = [
        {
            "id": mode,
            "enabled": mode in pos_modes_allowed,
            "reason": None if mode in pos_modes_allowed else t("Position mode '{mode}' is not supported by all markets in this universe.", mode=mode),
        }
        for mode in ("net", "dual_side", "ticket")
    ]

    allowed_run = CAP.allowed_run_keys_for_markets(markets or ["US"])
    market_rules = {
        mkt: {
            "market": mkt,
            "currency": strategy_settings.MARKET_CURRENCY.get(mkt, "USD"),
            "positionModes": list(POSITION_MODES_BY_MARKET.get(mkt, ("net",))),
            "allowedCosts": sorted(CAP.allowed_run_keys_for_markets([mkt])["costs"]),
            "allowedExchange": sorted(CAP.allowed_run_keys_for_markets([mkt])["exchange"]),
        }
        for mkt in strategy_settings.MARKETS
    }
    has_crypto_perp = "CRYPTO_PERP" in mkt_set
    derivatives = {
        "barOrderFlow": bool(not mkt_set or mkt_set & {"CRYPTO_SPOT", "CRYPTO_PERP"}),
        "openInterest": has_crypto_perp,
        "longShortRatios": has_crypto_perp,
        "takerVolume": has_crypto_perp,
        "liquidations": has_crypto_perp,
        "mark": has_crypto_perp,
        "index": has_crypto_perp,
        "premium": has_crypto_perp,
        "derivedValue": True,
        "fields": list(SUPPORTED_MARKET_EXTRAS),
    }
    latency_control, spread_control = _build_control_capabilities(inst_list, inst_caps, run_cfg, terms_by_id=terms_by_id)
    return {
        "schemaVersion": 1,
        "markets": markets or list(strategy_settings.MARKETS),
        "marketRules": market_rules,
        "admissionRules": CAP.strategy_admission_rules(),
        "codeCapabilities": code_caps,
        "timeframes": tf_items,
        "eventModes": event_modes,
        "marketEventModes": {"quotes": market_quotes_ok, "trades": market_trades_ok},
        "intrabarModes": intrabar_modes,
        "positionModes": position_modes,
        "allowedPositionModes": pos_modes_allowed,
        "orderTypes": list(ORDER_TYPES),
        "applicableCosts": sorted(allowed_run["costs"]),
        "applicableExchange": sorted(allowed_run["exchange"]),
        "derivatives": derivatives,
        "latencyControl": latency_control,
        "spreadControl": spread_control,
        "defaults": {
            "eventMode": default_event_mode,
            "intrabar": "ohlc",
            "positionMode": "net",
            "latencyMs": 0,
            "throttleMs": 0,
            "recommendedTickSweepThrottleMs": 500,
        },
        "walkForwardUnits": ["hour", "day", "week", "month"],
    }


def read_strategy_source(obj: dict[str, Any] | None) -> str | None:
    """Read a strategy object's entry Python file cleanly from disk, returning None if absent."""
    if not isinstance(obj, dict) or not obj.get("directory"):
        return None
    entry = obj.get("entry") or "strategy.py"
    path = Path(obj["directory"]) / entry
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def resolve_strategy_source(
    object_id: str | None,
    source: str | None,
    services: Any,
) -> str | None:
    """Prefer explicit ``source`` text; otherwise read the entry file of ``object_id`` if available."""
    if isinstance(source, str):
        return source
    if object_id and services is not None and getattr(services, "store", None) is not None:
        try:
            obj = services.store.get(object_id)
        except ContractError:
            return None
        return read_strategy_source(obj)
    return None


async def _fetch_coverage_capabilities(ctx: Any, instruments: list[dict[str, Any]]) -> dict[str, dict[str, Any]] | None:
    """Query Market ``read_coverage`` in small symbol batches for per-instrument ``capabilities`` summaries."""
    if not instruments or ctx is None or not hasattr(ctx, "call"):
        return None
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.read_coverage" not in mock_actions:
        return None
    sym_ids = [
        str(inst.get("instrumentId") or inst.get("symbol") or inst.get("displaySymbol"))
        for inst in instruments
        if inst.get("instrumentId") or inst.get("symbol") or inst.get("displaySymbol")
    ]
    if not sym_ids:
        return None
    merged: dict[str, dict[str, Any]] = {}
    saw_caps = False
    batch_size = market_inputs.COVERAGE_BATCH_SIZE
    for start in range(0, len(sym_ids), batch_size):
        batch = sym_ids[start:start + batch_size]
        resp = plain(await ctx.call("market.read_coverage", {"symbols": batch, "limit": 1}))
        caps = resp.get("capabilities")
        if isinstance(caps, dict):
            saw_caps = True
            merged.update(caps)
    return merged if saw_caps else None


async def resolve_intrabar_tick_kind(
    ctx: Any,
    symbols_or_instruments: list[Any],
    run_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Resolve omitted ``tickKind`` for ``intrabar='tick'`` against Market coverage (supports trades-only assets)."""
    if (
        (run_cfg.get("eventMode") or "bars") != "bars"
        or run_cfg.get("intrabar") != "tick"
        or run_cfg.get("tickKind")
        or not symbols_or_instruments
    ):
        return run_cfg
    insts = [
        item if isinstance(item, dict) else {"instrumentId": str(item)}
        for item in symbols_or_instruments
        if item
    ]
    cov_caps = await _fetch_coverage_capabilities(ctx, insts)
    if not cov_caps:
        return run_cfg
    summaries = [val for val in cov_caps.values() if isinstance(val, dict)]
    if not summaries:
        return run_cfg
    quotes_ok = all(bool(s.get("supportsQuotesHistory", False)) for s in summaries)
    trades_ok = all(bool(s.get("supportsTradesHistory", False)) for s in summaries)
    resolved_tk = strategy_settings.preferred_tick_kind(
        {"marketEventModes": {"quotes": quotes_ok, "trades": trades_ok}},
        None,
    )
    return {**run_cfg, "tickKind": resolved_tk}


async def resolve_verify_tick_kind(
    ctx: Any,
    run: dict[str, Any],
    instruments: list[dict[str, Any]],
    explicit_tick_kind: str | None = None,
) -> str:
    """Resolve ``tickKind`` for ``verify_on_ticks`` from explicit arg, historical run settings, or Market coverage."""
    if explicit_tick_kind in ("quotes", "trades"):
        return explicit_tick_kind
    run_cfg = (run.get("effectiveSettings") or run.get("settings") or {}).get("run") or {}
    hist_tk = run_cfg.get("tickKind")
    if hist_tk in ("quotes", "trades"):
        return str(hist_tk)
    hist_em = run_cfg.get("eventMode")
    if hist_em in ("quotes", "trades"):
        return str(hist_em)
    if instruments:
        cov_caps = await _fetch_coverage_capabilities(ctx, instruments)
        if cov_caps:
            summaries = [val for val in cov_caps.values() if isinstance(val, dict)]
            if summaries:
                quotes_ok = all(bool(s.get("supportsQuotesHistory", False)) for s in summaries)
                trades_ok = all(bool(s.get("supportsTradesHistory", False)) for s in summaries)
                if not quotes_ok and trades_ok:
                    return "trades"
                if quotes_ok:
                    return "quotes"
    return "quotes"


async def _fetch_fx_cfd_terms(
    ctx: Any,
    instruments: list[dict[str, Any]],
) -> dict[str, dict[str, Any]] | None:
    """Fetch windowless Market terms for multi-instrument FX/CFD pools to evaluate spread/tick homogeneity."""
    if ctx is None or not hasattr(ctx, "call"):
        return None
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.instruments.terms" not in mock_actions:
        return None
    fx_cfd_ids = [
        str(inst["instrumentId"])
        for inst in instruments
        if inst.get("instrumentId") and CAP.classify_instrument(inst).market in ("FX", "MT5_CFD")
    ]
    if len(fx_cfd_ids) <= 1:
        return None
    by_id: dict[str, dict[str, Any]] = {}
    try:
        async for items in market_inputs.term_pages(ctx, {"symbols": fx_cfd_ids}):
            for item in items:
                if isinstance(item, dict) and item.get("instrumentId"):
                    by_id[str(item["instrumentId"])] = item
    except ContractError as exc:
        if exc.code in ("unavailable", "not_found", "unknown_action"):
            return None
        raise
    return by_id or None


async def capabilities_for_instruments(
    instruments: list[dict[str, Any]],
    services: Any,
    *,
    timeframe: str | None = None,
    source: str | None = None,
    run_cfg: dict[str, Any] | None = None,
    terms_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build Strategy capabilities for already-resolved instruments using Market's real ``read_coverage.capabilities``."""
    ctx = getattr(services, "ctx", None) if services is not None else None
    cov_caps = await _fetch_coverage_capabilities(ctx, instruments) if instruments else None
    resolved_terms = terms_by_id
    if resolved_terms is None and len(instruments) > 1:
        resolved_terms = await _fetch_fx_cfd_terms(ctx, instruments)
    return build_strategy_capabilities(
        instruments,
        coverage_capabilities=cov_caps,
        timeframe=timeframe,
        source=source,
        run_cfg=run_cfg,
        terms_by_id=resolved_terms,
    )


async def _lookup_universe_instrument_dicts(
    raw_entries: list[Any],
    data: dict[str, Any],
    services: Any,
) -> list[dict[str, Any]]:
    from .data_freeze import normalize_symbol_list

    # Prefer full embedded instrument objects from data.symbols or research-list members directly.
    source_entries: list[Any] = raw_entries
    raw_symbols = data.get("symbols")
    if (
        isinstance(raw_symbols, list)
        and raw_symbols
        and not any(isinstance(item, dict) for item in raw_entries)
        and any(isinstance(item, dict) for item in raw_symbols)
    ):
        source_entries = raw_symbols

    resolved_slots: list[dict[str, Any] | None] = []
    pending: list[tuple[int, str]] = []
    for item in source_entries:
        if isinstance(item, dict):
            inst = item.get("instrument")
            cand = inst if isinstance(inst, dict) else item
            if cand.get("instrumentId"):
                resolved_slots.append(cand)
                continue
            names = normalize_symbol_list([item])
            if names:
                pending.append((len(resolved_slots), names[0]))
                resolved_slots.append(None)
            elif cand:
                resolved_slots.append(cand)
        elif isinstance(item, str) and item.strip():
            pending.append((len(resolved_slots), item.strip()))
            resolved_slots.append(None)

    if pending:
        pending_names = [name for _, name in pending]
        ctx = getattr(services, "ctx", None) if services is not None else None
        mock_actions = getattr(ctx, "actions", None)
        can_lookup = ctx is not None and hasattr(ctx, "call") and (
            not isinstance(mock_actions, dict) or "market.instruments.get" in mock_actions
        )
        looked_up: list[dict[str, Any]] | None = None
        if can_lookup:
            try:
                items = await market_inputs.symbol_items(ctx, pending_names)
                looked_up = [
                    item["instrument"] if isinstance(item, dict) and isinstance(item.get("instrument"), dict) else {"symbol": name}
                    for item, name in zip(items, pending_names, strict=True)
                ]
            except ContractError:
                looked_up = None
        for idx, (slot, name) in enumerate(pending):
            resolved_slots[slot] = looked_up[idx] if looked_up is not None else {"symbol": name}

    return [item for item in resolved_slots if item is not None]


def resolve_index_market_instrument(
    index_spec: Any,
    *,
    default_us: bool = True,
) -> dict[str, Any] | None:
    """Map an index universe selector into a synthetic market-classified constituent equity instrument."""
    if not index_spec:
        return None
    if isinstance(index_spec, dict) and isinstance(index_spec.get("instrument"), dict):
        idx_inst = index_spec["instrument"]
    elif isinstance(index_spec, dict):
        idx_inst = index_spec
    else:
        idx_inst = {"symbol": str(index_spec)}
    idx_sym = str(idx_inst.get("symbol") or idx_inst.get("displaySymbol") or "").strip().upper()
    idx_venue = str(idx_inst.get("venueId") or "").strip().upper()
    # Strip leading "^" so CAP.classify_instrument classifies the constituent equity market (not INDEX).
    safe_sym = idx_sym.lstrip("^")
    if (
        idx_venue in CAP.CN_VENUES
        or idx_sym.endswith((".SH", ".SS", ".SZ", ".BJ"))
        or idx_sym.startswith(("XSHG:", "XSHE:", "CN:"))
        or idx_sym in ("000300.SH", "000905.SH", "000852.SH")
    ):
        return {"symbol": safe_sym or "CN_INDEX", "venueId": "CN", "assetClass": "equity", "marketType": "spot"}
    if idx_venue in CAP.HK_VENUES or idx_sym.endswith(".HK") or idx_sym in ("^HSI", "^HSCE", "^HSTECH"):
        return {"symbol": safe_sym or "HK_INDEX", "venueId": "HK", "assetClass": "equity", "marketType": "spot"}
    if idx_venue in CAP.TW_VENUES or idx_sym.endswith((".TW", ".TWO")) or idx_sym == "^TWII":
        return {"symbol": safe_sym or "TW_INDEX", "venueId": "TW", "assetClass": "equity", "marketType": "spot"}
    if idx_venue in CAP.US_VENUES or idx_sym in ("^GSPC", "^NDX", "^IXIC", "^DJI", "^RUT"):
        return {"symbol": safe_sym or "US_INDEX", "venueId": "US", "assetClass": "equity", "marketType": "spot"}
    if default_us and safe_sym:
        return {"symbol": safe_sym, "venueId": idx_venue or "US", "assetClass": "equity", "marketType": "spot"}
    return None


async def resolve_object_instruments(
    obj: dict[str, Any] | None,
    services: Any,
    *,
    include_index_fallback: bool = False,
) -> list[dict[str, Any]]:
    """Resolve an object's universe instruments from freeze metadata, explicit symbols, research lists, or index."""
    from .data_freeze import universe_request

    if not isinstance(obj, dict):
        return []
    data = (obj.get("settings") or {}).get("data") or {}
    if not isinstance(data, dict):
        return []
    freeze_store = getattr(services, "freeze_store", None) if services is not None else None
    if data.get("freezeId") and freeze_store is not None:
        row = freeze_store.get(data["freezeId"])
        if row and isinstance((row.get("meta") or {}).get("instruments"), list):
            return list(row["meta"]["instruments"])

    eff_data = (
        data["candidates"]
        if data.get("universe") == "code" and isinstance(data.get("candidates"), dict)
        else data
    )
    try:
        selector = universe_request(eff_data)
    except ContractError:
        return []
    raw_entries: list[Any] = list(selector.get("symbols") or [])
    lists_svc = getattr(services, "lists", None) if services is not None else None
    if not raw_entries and selector.get("list_id") and lists_svc is not None:
        try:
            raw_entries = list(lists_svc.read(selector["list_id"]).get("members") or [])
        except ContractError:
            raw_entries = []
    if raw_entries:
        return await _lookup_universe_instrument_dicts(raw_entries, eff_data, services)
    if include_index_fallback and isinstance(eff_data, dict) and eff_data.get("index"):
        idx_inst = resolve_index_market_instrument(eff_data["index"])
        if idx_inst is not None:
            return [idx_inst]
    return []


async def signal_timeframe_capabilities(obj: dict[str, Any], services: Any) -> list[dict[str, Any]]:
    """Compute backend-authoritative Signal timeframe capability options for ``read_object(part='options')``."""
    data = (obj.get("settings") or {}).get("data") or {}
    candidates = data.get("candidates") if isinstance(data, dict) else None
    is_index = bool(
        isinstance(data, dict)
        and (data.get("index") or (isinstance(candidates, dict) and candidates.get("index")))
    )
    if is_index:
        return build_signal_timeframe_options(is_index=True)

    instruments = await resolve_object_instruments(obj, services)
    ctx = getattr(services, "ctx", None) if services is not None else None
    cov_caps: dict[str, dict[str, Any]] | None = None
    if instruments and ctx is not None:
        try:
            cov_caps = await _fetch_coverage_capabilities(ctx, instruments)
        except ContractError as exc:
            if exc.code not in ("unavailable", "not_found", "unknown_action"):
                raise
    return build_signal_timeframe_options(instruments, coverage_capabilities=cov_caps)


async def capabilities_for_symbols(
    symbols: list[str] | None,
    services: Any,
    *,
    list_id: str | None = None,
    object_id: str | None = None,
    source: str | None = None,
    timeframe: str | None = None,
    run_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve instruments for ``symbols`` or ``list_id`` and return the unified capability registry."""
    from .data_freeze import normalize_symbol_list

    instruments: list[dict[str, Any]] = []
    raw_names: list[str] = []
    if symbols:
        raw_names = normalize_symbol_list(symbols)
    elif list_id and services is not None and getattr(services, "lists", None) is not None:
        raw_names = normalize_symbol_list(services.lists.read(list_id)["members"])
    if raw_names and services is not None:
        items = await market_inputs.symbol_items(services.ctx, raw_names)
        instruments = [item["instrument"] for item in items]

    resolved_source = resolve_strategy_source(object_id, source, services)
    eff_tf = timeframe
    eff_run = run_cfg
    if object_id and services is not None and getattr(services, "store", None) is not None:
        try:
            obj = services.store.get(object_id)
            if not eff_tf:
                eff_tf = ((obj.get("settings") or {}).get("data") or {}).get("timeframe")
            if eff_run is None:
                eff_run = (obj.get("settings") or {}).get("run")
        except ContractError:
            eff_tf = timeframe
    return await capabilities_for_instruments(
        instruments,
        services,
        timeframe=eff_tf,
        source=resolved_source,
        run_cfg=eff_run,
    )
