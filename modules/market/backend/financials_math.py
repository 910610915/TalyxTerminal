"""Pure mathematical primitives for the 8 dynamic valuation metrics (#30-#37).

Isolated from DuckDB, Screener caching, and Market storage so both Market's Screener evaluator
and parity tests share one side-effect-free valuation core:
- Exchange-local trading-day comparison between ``shares.date`` / ``dividend.exDate`` and
  ``split.exDate`` (preventing same-day UTC-midnight vs NY-midnight split double-multiplication).
- Exact PIT causality via nanosecond ``knownAt <= cutoff_ns`` filtering.
- Stale-decay thresholds (195/230d quarterly; 400/510d annual).
- SEC 20-F ADR guard preserving actions-based ``dividend_yield`` while blanking #30-#36.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import timedelta

from talyx_sdk.i18n import t

from .common import DAY_NS
from .financials_norm import DYNAMIC_VALUATION_METRICS, exchange_date_of_ns

QUARTERLY_STALE_KNOWN_NS = 195 * DAY_NS
QUARTERLY_STALE_PERIOD_NS = 230 * DAY_NS
ANNUAL_STALE_KNOWN_NS = 400 * DAY_NS
ANNUAL_STALE_PERIOD_NS = 510 * DAY_NS
DIVIDEND_LOOKBACK_NS = 365 * DAY_NS
DIVIDEND_LOOKBACK_DAYS = 365

LIVE_QUOTE_ONLY_FIELDS: frozenset[str] = frozenset({"pe", "pb", "dy", "div_yield"})

ADR_VALUATION_BLANKED_METRICS: tuple[str, ...] = (
    "market_cap",
    "pe_ttm",
    "pb_mrq",
    "ps_ttm",
    "pcf_ttm",
    "ev_ebitda",
    "fcf_yield",
)

# Which stored metrics are required to compute each dynamic valuation metric.
DYNAMIC_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "market_cap": (),
    "pe_ttm": ("net_income_ttm",),
    "pb_mrq": ("book_value_mrq",),
    "ps_ttm": ("revenue_ttm",),
    "pcf_ttm": ("ocf_ttm",),
    "ev_ebitda": ("net_debt_mrq", "ebitda_ttm"),
    "fcf_yield": ("fcf_ttm",),
    "dividend_yield": ("dividends_paid_ttm",),
}

_TOTAL_SHARE_KINDS = frozenset({"total", "basic", "common", "shares_outstanding", "outstanding"})
_FLOAT_SHARE_KINDS = frozenset({"float", "free_float", "tradable", "circulating"})


@dataclass(frozen=True, slots=True)
class ShareObservation:
    """One PIT share-count row."""

    date_ns: int
    shares: float
    kind: str
    known_at_ns: int


@dataclass(frozen=True, slots=True)
class SplitEvent:
    """One PIT split / stock-dividend ratio event."""

    ex_date_ns: int
    ratio: float
    known_at_ns: int


@dataclass(frozen=True, slots=True)
class CashDividendEvent:
    """One PIT cash-dividend corporate action row."""

    ex_date_ns: int
    amount: float
    currency: str | None
    known_at_ns: int


@dataclass(slots=True)
class ValuationResult:
    """Computed 8 dynamic valuation metrics + optional diagnostic note."""

    values: dict[str, float]
    notes: list[str] = field(default_factory=list)


def is_stale(
    cutoff_ns: int,
    known_at_ns: int,
    period_end_ns: int,
    reporting_cadence: str = "quarterly",
) -> bool:
    """Return True when a financial fact has expired relative to ``cutoff_ns``.

    - Quarterly issuers: ``cutoff - knownAt > 195d`` or ``cutoff - periodEnd > 230d``.
    - Annual-only issuers (e.g. 20-F): ``cutoff - knownAt > 400d`` or ``cutoff - periodEnd > 510d``.
    """
    if reporting_cadence == "annual":
        return (cutoff_ns - known_at_ns) > ANNUAL_STALE_KNOWN_NS or (
            cutoff_ns - period_end_ns
        ) > ANNUAL_STALE_PERIOD_NS
    return (cutoff_ns - known_at_ns) > QUARTERLY_STALE_KNOWN_NS or (
        cutoff_ns - period_end_ns
    ) > QUARTERLY_STALE_PERIOD_NS


def effective_pit_shares(
    cutoff_ns: int,
    shares_rows: list[ShareObservation],
    split_events: list[SplitEvent],
    *,
    tz_name: str = "UTC",
    reporting_cadence: str | None = "quarterly",
) -> float:
    """Compute causal split-forward PIT total shares at ``cutoff_ns``.

    Compares ``shares.date`` and ``split.exDate`` by exchange-local trading day (``tz_name``) so
    UTC-midnight share dates (e.g. Yahoo Finance) and local-midnight split ex-dates on the same
    trading day never double-multiply shares. ``knownAt <= cutoff_ns`` remains an exact nanosecond
    point-in-time causality guard.
    """
    if not shares_rows:
        return math.nan

    cutoff_day = exchange_date_of_ns(cutoff_ns, tz_name, treat_utc_midnight_as_date=False)

    def _kind_rank(kind: str) -> int:
        k = (kind or "").strip().lower()
        if k in _TOTAL_SHARE_KINDS:
            return 2
        if k in _FLOAT_SHARE_KINDS:
            return 0
        return 1

    best: ShareObservation | None = None
    best_day = None
    best_rank = -1
    for obs in shares_rows:
        if obs.known_at_ns > cutoff_ns:
            continue
        obs_day = exchange_date_of_ns(obs.date_ns, tz_name)
        if obs_day > cutoff_day:
            continue
        if not math.isfinite(obs.shares) or obs.shares <= 0.0:
            continue
        k_rank = _kind_rank(obs.kind)
        if best is None:
            best, best_day, best_rank = obs, obs_day, k_rank
            continue
        # Never let a float-only row displace a total/basic share count.
        if k_rank > best_rank and best_rank == 0:
            best, best_day, best_rank = obs, obs_day, k_rank
        elif best_rank > 0 and k_rank == 0:
            continue
        elif (obs_day, obs.known_at_ns, k_rank) > (best_day, best.known_at_ns, best_rank):
            best, best_day, best_rank = obs, obs_day, k_rank

    if best is None or best_day is None or best_rank == 0:
        return math.nan
    if reporting_cadence is not None and is_stale(cutoff_ns, best.known_at_ns, best.date_ns, reporting_cadence):
        return math.nan

    factor = 1.0
    for sp in split_events:
        if sp.known_at_ns > cutoff_ns:
            continue
        ex_day = exchange_date_of_ns(sp.ex_date_ns, tz_name)
        if best_day < ex_day <= cutoff_day and math.isfinite(sp.ratio) and sp.ratio > 0.0:
            factor *= sp.ratio
    return best.shares * factor


def trailing_split_adjusted_dividends(
    cutoff_ns: int,
    cash_dividends: list[CashDividendEvent],
    split_events: list[SplitEvent],
    *,
    trade_currency: str | None = None,
    fx_lookup=None,
    tz_name: str = "UTC",
) -> tuple[float, bool]:
    """Sum split-adjusted cash dividends with ``exDate`` in ``(cutoff - 365d, cutoff]`` and ``knownAt <= cutoff``.

    Returns ``(total_div_per_share, has_actions_history)`` where ``has_actions_history`` is True if
    the instrument has any known cash-dividend history at ``<= cutoff_ns`` (so a recent zero-dividend
    year yields ``0.0`` rather than falling back to stale cashflow dividends).
    """
    if not cash_dividends:
        return math.nan, False

    cutoff_day = exchange_date_of_ns(cutoff_ns, tz_name, treat_utc_midnight_as_date=False)
    window_start_day = cutoff_day - timedelta(days=DIVIDEND_LOOKBACK_DAYS)
    has_any_known = False
    total = 0.0
    for div in cash_dividends:
        if div.known_at_ns > cutoff_ns:
            continue
        has_any_known = True
        div_day = exchange_date_of_ns(div.ex_date_ns, tz_name)
        if not (window_start_day < div_day <= cutoff_day):
            continue
        if not math.isfinite(div.amount) or div.amount <= 0.0:
            continue
        split_factor = 1.0
        for sp in split_events:
            if sp.known_at_ns > cutoff_ns:
                continue
            sp_day = exchange_date_of_ns(sp.ex_date_ns, tz_name)
            if div_day < sp_day <= cutoff_day and math.isfinite(sp.ratio) and sp.ratio > 0.0:
                split_factor *= sp.ratio
        if split_factor <= 0.0:
            continue
        fx = 1.0
        div_ccy = (div.currency or "").upper()
        trd_ccy = (trade_currency or "").upper()
        if div_ccy and trd_ccy and div_ccy != trd_ccy:
            if fx_lookup is None:
                return math.nan, True
            fx = fx_lookup(div_ccy, trd_ccy, cutoff_ns)
            if not math.isfinite(fx) or fx <= 0.0:
                return math.nan, True
        total += (div.amount * fx) / split_factor

    if not has_any_known:
        return math.nan, False
    return total, True


def compute_dynamic_valuations(
    *,
    cutoff_ns: int,
    raw_close: float,
    shares_rows: list[ShareObservation],
    split_events: list[SplitEvent],
    cash_dividends: list[CashDividendEvent],
    stored_metrics: dict[str, float],
    fx_rep_to_trade: float = 1.0,
    trade_currency: str | None = None,
    fx_lookup=None,
    adr_guard: bool = False,
    tz_name: str = "UTC",
    reporting_cadence: str | None = "quarterly",
) -> ValuationResult:
    """Compute all 8 price-dependent valuation metrics (#30-#37) using exact D1 formulas."""
    notes: list[str] = []
    out: dict[str, float] = {m: math.nan for m in DYNAMIC_VALUATION_METRICS}

    valid_close = math.isfinite(raw_close) and raw_close > 0.0
    valid_fx = math.isfinite(fx_rep_to_trade) and fx_rep_to_trade > 0.0

    # #37 dividend_yield from corporate actions cash dividends is per-traded-share (valid even on ADR).
    div_sum, has_actions = trailing_split_adjusted_dividends(
        cutoff_ns,
        cash_dividends,
        split_events,
        trade_currency=trade_currency,
        fx_lookup=fx_lookup,
        tz_name=tz_name,
    )

    if adr_guard:
        notes.append(
            t(
                "Valuation multiples are omitted for SEC 20-F ADR filings because ordinary-to-ADS share ratios are unavailable in free EDGAR facts."
            )
        )
        if has_actions and valid_close and math.isfinite(div_sum):
            out["dividend_yield"] = div_sum / raw_close
        return ValuationResult(values=out, notes=notes)

    eff_shares = effective_pit_shares(
        cutoff_ns,
        shares_rows,
        split_events,
        tz_name=tz_name,
        reporting_cadence=reporting_cadence,
    )
    mcap = raw_close * eff_shares if (valid_close and math.isfinite(eff_shares) and eff_shares > 0.0) else math.nan
    out["market_cap"] = mcap

    if math.isfinite(mcap) and mcap > 0.0 and valid_fx:
        ni = stored_metrics.get("net_income_ttm", math.nan)
        if math.isfinite(ni) and (ni * fx_rep_to_trade) > 0.0:
            out["pe_ttm"] = mcap / (ni * fx_rep_to_trade)

        bv = stored_metrics.get("book_value_mrq", math.nan)
        if math.isfinite(bv) and (bv * fx_rep_to_trade) > 0.0:
            out["pb_mrq"] = mcap / (bv * fx_rep_to_trade)

        rev = stored_metrics.get("revenue_ttm", math.nan)
        if math.isfinite(rev) and (rev * fx_rep_to_trade) > 0.0:
            out["ps_ttm"] = mcap / (rev * fx_rep_to_trade)

        ocf = stored_metrics.get("ocf_ttm", math.nan)
        if math.isfinite(ocf) and (ocf * fx_rep_to_trade) > 0.0:
            out["pcf_ttm"] = mcap / (ocf * fx_rep_to_trade)

        nd = stored_metrics.get("net_debt_mrq", math.nan)
        ebitda = stored_metrics.get("ebitda_ttm", math.nan)
        if math.isfinite(nd) and math.isfinite(ebitda) and (ebitda * fx_rep_to_trade) > 0.0:
            out["ev_ebitda"] = (mcap + nd * fx_rep_to_trade) / (ebitda * fx_rep_to_trade)

        fcf = stored_metrics.get("fcf_ttm", math.nan)
        if math.isfinite(fcf):
            out["fcf_yield"] = (fcf * fx_rep_to_trade) / mcap

    if has_actions:
        if valid_close and math.isfinite(div_sum):
            out["dividend_yield"] = div_sum / raw_close
    else:
        div_paid = stored_metrics.get("dividends_paid_ttm", math.nan)
        if math.isfinite(mcap) and mcap > 0.0 and valid_fx and math.isfinite(div_paid) and div_paid >= 0.0:
            out["dividend_yield"] = (div_paid * fx_rep_to_trade) / mcap

    return ValuationResult(values=out, notes=notes)


__all__ = [
    "ADR_VALUATION_BLANKED_METRICS",
    "ANNUAL_STALE_KNOWN_NS",
    "ANNUAL_STALE_PERIOD_NS",
    "CashDividendEvent",
    "DIVIDEND_LOOKBACK_DAYS",
    "DIVIDEND_LOOKBACK_NS",
    "DYNAMIC_DEPENDENCIES",
    "LIVE_QUOTE_ONLY_FIELDS",
    "QUARTERLY_STALE_KNOWN_NS",
    "QUARTERLY_STALE_PERIOD_NS",
    "ShareObservation",
    "SplitEvent",
    "ValuationResult",
    "_FLOAT_SHARE_KINDS",
    "_TOTAL_SHARE_KINDS",
    "compute_dynamic_valuations",
    "effective_pit_shares",
    "is_stale",
    "trailing_split_adjusted_dividends",
]
