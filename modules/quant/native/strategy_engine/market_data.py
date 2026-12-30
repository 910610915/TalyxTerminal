"""Contiguous 2D float64/int64 market data matrix, PIT multipliers, ETF 4-branch corporate actions,
funding gap validation (>1.5x interval), and zero-copy ``shared_memory`` packing.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import date
from itertools import groupby, pairwise
from typing import Any

import numpy as np

from vocabulary.trading_day import trading_day

from .types import CorporateAction, FundingEvent, InstrumentSpec

NS_PER_DAY = 86_400_000_000_000
NS_PER_HOUR = 3_600_000_000_000


def parse_etf_factor_branch(
    *,
    symbol_idx: int,
    symbol: str,
    ex_date: str,
    ex_time_ns: int,
    dividend_factor: float,
    prev_raw_close: float,
) -> CorporateAction:
    """Resolve a Baostock A-share ETF factor-only row via E6's strict 4-branch rule.

    Branches:
    1. ``df <= 0`` or non-finite -> raise ``ValueError`` (hard block, never silent fallback).
    2. ``df > 1.0`` -> reverse split / consolidation (``ratio = 1 / df``, warning).
    3. ``0.7 <= df < 1.0`` -> inferred cash dividend (``amount = prev_raw_close * (1 - df)``, strong warning).
    4. ``0 < df < 0.7`` -> inferred fund split (``ratio = 1 / df``, warning).
    5. ``df == 1.0`` -> no-op.
    """
    if not isinstance(dividend_factor, (int, float)) or not math.isfinite(dividend_factor) or dividend_factor <= 0.0:
        raise ValueError(
            f"{symbol} on {ex_date}: invalid dividendFactor={dividend_factor!r}; must be strictly positive."
        )
    ex_ord = date.fromisoformat(ex_date[:10]).toordinal()
    if dividend_factor == 1.0:
        return CorporateAction(
            symbol_idx=symbol_idx,
            ex_date=ex_date[:10],
            ex_session_id=ex_ord,
            ex_time_ns=ex_time_ns,
            split_ratio=1.0,
            cash_dividend=0.0,
            dividend_factor=1.0,
            source="action",
        )
    if dividend_factor > 1.0:
        ratio = 1.0 / dividend_factor
        return CorporateAction(
            symbol_idx=symbol_idx,
            ex_date=ex_date[:10],
            ex_session_id=ex_ord,
            ex_time_ns=ex_time_ns,
            split_ratio=ratio,
            cash_dividend=0.0,
            dividend_factor=dividend_factor,
            source="etf_reverse_split",
            warning=(
                f"{symbol} on {ex_date[:10]}: factor-only ETF row has dividendFactor={dividend_factor:.6g} > 1.0; "
                f"treated as reverse split ratio={ratio:.6g}."
            ),
            severity="warn",
        )
    if dividend_factor >= 0.7:
        if not (math.isfinite(prev_raw_close) and prev_raw_close > 0.0):
            raise ValueError(
                f"{symbol} on {ex_date[:10]}: cannot infer ETF dividend from dividendFactor={dividend_factor} "
                "without a positive previous raw close."
            )
        amount = prev_raw_close * (1.0 - dividend_factor)
        return CorporateAction(
            symbol_idx=symbol_idx,
            ex_date=ex_date[:10],
            ex_session_id=ex_ord,
            ex_time_ns=ex_time_ns,
            split_ratio=1.0,
            cash_dividend=amount,
            dividend_factor=dividend_factor,
            source="etf_inferred_dividend",
            warning=(
                f"{symbol} on {ex_date[:10]}: factor-only ETF row has dividendFactor={dividend_factor:.6g} in [0.7, 1.0); "
                f"inferred cash dividend={amount:.6g} from previous raw close {prev_raw_close:.6g}."
            ),
            severity="strong",
        )
    # 0 < dividend_factor < 0.7 -> inferred fund split
    ratio = 1.0 / dividend_factor
    return CorporateAction(
        symbol_idx=symbol_idx,
        ex_date=ex_date[:10],
        ex_session_id=ex_ord,
        ex_time_ns=ex_time_ns,
        split_ratio=ratio,
        cash_dividend=0.0,
        dividend_factor=dividend_factor,
        source="etf_inferred_split",
        warning=(
            f"{symbol} on {ex_date[:10]}: factor-only ETF row has dividendFactor={dividend_factor:.6g} < 0.7; "
            f"inferred fund split ratio={ratio:.6g}."
        ),
        severity="warn",
    )


def merged_actions(actions: list[CorporateAction]) -> list[CorporateAction]:
    """Split ratios compose while distributions use pre-action shares."""
    result = []
    for _, rows in groupby(sorted(actions, key=lambda a: a.ex_session_id), lambda a: a.ex_session_id):
        group = list(rows)
        result.append(replace(group[0], split_ratio=math.prod(a.split_ratio for a in group),
                              cash_dividend=math.fsum(a.cash_dividend for a in group),
                              dividend_factor=math.prod(a.dividend_factor for a in group)))
    return result


def _locate_ex_bar(
    n_bars: int,
    valid_idx: np.ndarray,
    *,
    sess_col: np.ndarray | None,
    ex_session_id: int,
    close_times_ns: np.ndarray | None,
    bar_close_col: np.ndarray | None,
    open_times_ns: np.ndarray,
    ex_time_ns: int,
) -> int:
    """Locate the first bar index on/after an ex-date without relying on non-monotonic union ``open_times_ns``."""
    if sess_col is not None:
        if len(sess_col) <= 1 or bool(np.all(sess_col[1:] >= sess_col[:-1])):
            return int(np.searchsorted(sess_col, ex_session_id, side="left"))
        if len(valid_idx) > 0:
            v_sess = sess_col[valid_idx]
            if len(v_sess) <= 1 or bool(np.all(v_sess[1:] >= v_sess[:-1])):
                vpos = int(np.searchsorted(v_sess, ex_session_id, side="left"))
                return int(valid_idx[vpos]) if vpos < len(valid_idx) else n_bars
            hits = valid_idx[v_sess >= ex_session_id]
            return int(hits[0]) if len(hits) > 0 else n_bars
        hits = np.flatnonzero(sess_col >= ex_session_id)
        return int(hits[0]) if len(hits) > 0 else n_bars

    if bar_close_col is not None and len(valid_idx) > 0:
        v_close = bar_close_col[valid_idx]
        if bool(np.all(v_close > 0)) and (len(v_close) <= 1 or bool(np.all(v_close[1:] >= v_close[:-1]))):
            vpos = int(np.searchsorted(v_close, ex_time_ns, side="left"))
            return int(valid_idx[vpos]) if vpos < len(valid_idx) else n_bars
    if close_times_ns is not None and (len(close_times_ns) <= 1 or bool(np.all(close_times_ns[1:] >= close_times_ns[:-1]))):
        return int(np.searchsorted(close_times_ns, ex_time_ns, side="left"))
    if len(open_times_ns) <= 1 or bool(np.all(open_times_ns[1:] >= open_times_ns[:-1])):
        return int(np.searchsorted(open_times_ns, ex_time_ns, side="left"))
    if len(valid_idx) > 0:
        v_open = open_times_ns[valid_idx]
        hits = valid_idx[v_open >= ex_time_ns]
        return int(hits[0]) if len(hits) > 0 else n_bars
    hits = np.flatnonzero(open_times_ns >= ex_time_ns)
    return int(hits[0]) if len(hits) > 0 else n_bars


def compute_exact_multipliers(
    open_times_ns: np.ndarray,
    raw_close: np.ndarray,
    valid: np.ndarray,
    actions_by_symbol: list[list[CorporateAction]],
    *,
    session_ids: np.ndarray | None = None,
    close_times_ns: np.ndarray | None = None,
    bar_close_times_ns: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute exact float64 backward cumulative multipliers ``(mp, mv)`` from corporate actions.

    Invariants (E6):
    - ``P_bwd(s) = raw(s) * mp[s]`` and ``P_pit(s | t) = P_bwd(s) / mp[t]``.
    - ``V_bwd(s) = raw_vol(s) / mv[s]`` and ``V_pit(s | t) = V_bwd(s) * mv[t]``.
    - Cash dividends affect ONLY ``mp``, NEVER ``mv`` (pure-split volume multiplier).
    - Never reads Market's 4-decimal rounded adjusted prices.
    - Matches ex-date against exchange-local ``session_ids[:, s]`` or monotonic ``close_times_ns`` /
      per-symbol valid bars (never assumes union staggered ``open_times_ns`` is monotonic).
    """
    n_bars, n_syms = raw_close.shape
    mp = np.ones((n_bars, n_syms), dtype=np.float64)
    mv = np.ones((n_bars, n_syms), dtype=np.float64)
    for s in range(n_syms):
        actions = merged_actions(actions_by_symbol[s])
        if not actions:
            continue
        sorted_acts = (
            sorted(actions, key=lambda a: a.ex_session_id)
            if session_ids is not None
            else sorted(actions, key=lambda a: a.ex_time_ns)
        )
        sess_col = session_ids[:, s] if session_ids is not None else None
        bar_close_col = bar_close_times_ns[:, s] if bar_close_times_ns is not None else None
        valid_idx = np.flatnonzero(valid[:, s])
        for act in sorted_acts:
            pos = _locate_ex_bar(
                n_bars,
                valid_idx,
                sess_col=sess_col,
                ex_session_id=act.ex_session_id,
                close_times_ns=close_times_ns,
                bar_close_col=bar_close_col,
                open_times_ns=open_times_ns,
                ex_time_ns=act.ex_time_ns,
            )
            if pos <= 0:
                continue
            r = float(act.split_ratio)
            d = float(act.cash_dividend)
            if not (math.isfinite(r) and r > 0.0):
                raise ValueError(f"Invalid split_ratio={r} on {act.ex_date}")
            # Scan back past NaN/invalid bars to find the latest valid raw close strictly before ex-date
            prev_close = float("nan")
            for k in range(pos - 1, -1, -1):
                if valid[k, s] and math.isfinite(raw_close[k, s]) and raw_close[k, s] > 0.0:
                    prev_close = float(raw_close[k, s])
                    break
            if d != 0.0 and math.isfinite(prev_close) and prev_close > 0.0:
                div_factor = (prev_close - d) / prev_close
                if div_factor <= 0.0:
                    raise ValueError(
                        f"Cash dividend {d} >= previous raw close {prev_close} on {act.ex_date}; non-positive ex-price."
                    )
            elif act.dividend_factor > 0.0 and act.dividend_factor != 1.0 and d == 0.0 and act.source == "action":
                div_factor = float(act.dividend_factor)
            else:
                div_factor = 1.0
            mp[:pos, s] *= div_factor / r
            mv[:pos, s] *= 1.0 / r
    return mp, mv


def detect_funding_gaps(
    events: list[FundingEvent],
    symbol: str,
    start_ns: int,
    end_ns: int,
    *,
    default_interval_ns: int = 8 * NS_PER_HOUR,
) -> list[dict[str, Any]]:
    """Detect missing funding intervals strictly tighter than > 1.5x usual interval (C2 / white-box spec)."""
    if not events:
        if end_ns > start_ns + int(1.5 * default_interval_ns):
            return [{
                "code": "funding_gap",
                "symbol": symbol,
                "fromMs": start_ns // 1_000_000,
                "toMs": end_ns // 1_000_000,
                "reason": f"{symbol}: no funding settlements available for run window",
            }]
        return []

    times = sorted(e.time_ns for e in events)
    diffs = [b - a for a, b in zip(times, times[1:], strict=False) if b > a]
    usual = sorted(diffs)[len(diffs) // 2] if diffs else default_interval_ns
    threshold = 1.5 * usual
    gaps: list[dict[str, Any]] = []
    if times[0] - start_ns > threshold:
        gaps.append({
            "code": "funding_gap",
            "symbol": symbol,
            "fromMs": start_ns // 1_000_000,
            "toMs": times[0] // 1_000_000,
            "reason": f"{symbol}: funding history starts late (gap {(times[0] - start_ns) / NS_PER_HOUR:.1f}h > 1.5x {usual / NS_PER_HOUR:.1f}h)",
        })
    for a, b in zip(times, times[1:], strict=False):
        if (b - a) > threshold:
            gaps.append({
                "code": "funding_gap",
                "symbol": symbol,
                "fromMs": a // 1_000_000,
                "toMs": b // 1_000_000,
                "reason": f"{symbol}: funding gap of {(b - a) / NS_PER_HOUR:.1f}h exceeds 1.5x usual {usual / NS_PER_HOUR:.1f}h interval",
            })
    if end_ns - times[-1] > threshold:
        gaps.append({
            "code": "funding_gap",
            "symbol": symbol,
            "fromMs": times[-1] // 1_000_000,
            "toMs": end_ns // 1_000_000,
            "reason": f"{symbol}: funding history ends early (gap {(end_ns - times[-1]) / NS_PER_HOUR:.1f}h > 1.5x {usual / NS_PER_HOUR:.1f}h)",
        })
    return gaps


@dataclass
class MarketData:
    """Contiguous 2D float64/int64 market matrices shared read-only across sweeps.

    Shape convention: ``(T, S)`` where ``T`` is number of aligned bar steps and ``S``
    is number of instruments.
    """

    specs: list[InstrumentSpec]
    open_times_ns: np.ndarray  # (T,) int64
    close_times_ns: np.ndarray  # (T,) int64
    session_ids: np.ndarray  # (T, S) int32 (date.toordinal() in instrument timezone/dayStart)
    raw_open: np.ndarray  # (T, S) float64
    raw_high: np.ndarray  # (T, S) float64
    raw_low: np.ndarray  # (T, S) float64
    raw_close: np.ndarray  # (T, S) float64
    raw_volume: np.ndarray  # (T, S) float64
    raw_turnover: np.ndarray  # (T, S) float64
    valid: np.ndarray  # (T, S) bool
    mp: np.ndarray  # (T, S) float64
    mv: np.ndarray  # (T, S) float64
    bwd_open: np.ndarray  # (T, S) float64 = raw_open * mp
    bwd_high: np.ndarray  # (T, S) float64 = raw_high * mp
    bwd_low: np.ndarray  # (T, S) float64 = raw_low * mp
    bwd_close: np.ndarray  # (T, S) float64 = raw_close * mp
    bwd_volume: np.ndarray  # (T, S) float64 = raw_volume / mv

    # Optional bar order-flow & spread fields from Market (v0.4.0)
    buy_volume: np.ndarray | None = None
    sell_volume: np.ndarray | None = None
    delta: np.ndarray | None = None
    spread: np.ndarray | None = None

    # Optional bar-aligned liquidation flow fields (M4A; NaN where uncovered)
    liq_long: np.ndarray | None = None
    liq_short: np.ndarray | None = None
    liq_total: np.ndarray | None = None
    liq_net: np.ndarray | None = None
    liq_count: np.ndarray | None = None

    # Optional reference price slots (mark / index / premium OHLC for perp trigger, liquidation & factors)
    mark_open: np.ndarray | None = None
    mark_high: np.ndarray | None = None
    mark_low: np.ndarray | None = None
    mark_close: np.ndarray | None = None
    index_open: np.ndarray | None = None
    index_high: np.ndarray | None = None
    index_low: np.ndarray | None = None
    index_close: np.ndarray | None = None
    premium_open: np.ndarray | None = None
    premium_high: np.ndarray | None = None
    premium_low: np.ndarray | None = None
    premium_close: np.ndarray | None = None

    # Optional per-bar daily price limits (CN stocks from Market terms, NaN where unlimited)
    lower_limit: np.ndarray | None = None  # (T, S) float64
    upper_limit: np.ndarray | None = None  # (T, S) float64

    # Precomputed rolling volatility & daily dollar value for square-root market impact (causal, shifted by 1)
    impact_vol: np.ndarray | None = None  # (T, S) float64
    impact_adv: np.ndarray | None = None  # (T, S) float64

    total_return_close: np.ndarray | None = None
    industry: np.ndarray | None = None
    known_times_ns: np.ndarray | None = None
    bar_open_times_ns: np.ndarray | None = None  # (T, S) int64 per-symbol bar open (for union staggered calendars)
    bar_close_times_ns: np.ndarray | None = None  # (T, S) int64 per-symbol bar close
    bar_known_times_ns: np.ndarray | None = None  # (T, S) int64 per-symbol bar knownAt
    fx_rates: np.ndarray | None = None  # (T, S) float64 causal instrument-currency -> account-currency rate
    tax_fx_rates: np.ndarray | None = None  # (T, S) float64 causal tax-currency -> account-currency rate
    margin_fx_rates: np.ndarray | None = None  # (T, S) float64 causal CFD margin-currency -> account-currency rate
    session_ends: np.ndarray | None = None
    interest_days: dict[int, int] = field(default_factory=dict)  # exchange session ordinal -> days to next session
    membership: np.ndarray | None = None  # (T, S) id mask at decision time
    intelligence: dict | None = None  # frozen evidence, keyed by canonical symbol

    # Event streams sorted by time/session per symbol
    corporate_actions: list[list[CorporateAction]] = field(default_factory=list)
    funding_events: list[list[FundingEvent]] = field(default_factory=list)
    funding_warnings: list[dict[str, Any]] = field(default_factory=list)
    data_warnings: list[dict[str, Any]] = field(default_factory=list)

    # Optional signal snapshot tables keyed by signal name:
    # {signal_name: {"times_ns": int64 array sorted, "values": dict[field, (K, S) float64]}}
    signals: dict[str, dict[str, Any]] = field(default_factory=dict)

    # Optional causal derivative & derived_value series keyed by capability or "derived:<provider>.<key>":
    # {series_name: {symbol_or_id_or_global: [{"time_ns": int, "known_ns": int, ...}, ...]}}
    extra_series: dict[str, dict[str, list[dict[str, Any]]]] = field(default_factory=dict)

    # Optional compact pure-Python PIT fundamentals dataset (loaded only when "financials" extra is frozen)
    fundamentals: Any = None

    # Cached metadata & hot-path fast-check flags
    daily_day_ids: np.ndarray = field(init=False)
    last_valid_bar: np.ndarray = field(init=False)
    symbol_to_idx: dict[str, int] = field(init=False)
    _n_bars: int = field(init=False)
    _n_symbols: int = field(init=False)
    all_valid: bool = field(init=False)
    mp_all_ones: bool = field(init=False)
    mv_all_ones: bool = field(init=False)

    def __post_init__(self) -> None:
        n_bars, n_syms = self.raw_close.shape
        if self.known_times_ns is None:
            self.known_times_ns = self.close_times_ns
        is_multi_cal = (self.bar_open_times_ns is not None) or (
            len({(s.calendar_id, s.timezone, s.day_start) for s in self.specs}) > 1
        )
        self.daily_day_ids = (
            ((self.close_times_ns - 1) // NS_PER_DAY + 719163).astype(np.int32)
            if is_multi_cal and n_bars > 0
            else (self.session_ids[:, 0] if n_bars > 0 else np.empty(0, dtype=np.int32))
        )
        if self.session_ends is None:
            self.session_ends = np.ones(n_bars, dtype=bool)
            if n_bars > 1:
                self.session_ends[:-1] = self.daily_day_ids[1:] != self.daily_day_ids[:-1]
        for table in self.signals.values():
            if "available" not in table:
                table["available"] = {
                    key: np.where(np.isfinite(values), table["times_ns"][:, None], 0)
                    for key, values in table["values"].items()
                }
        self._n_bars = int(n_bars)
        self._n_symbols = int(n_syms)
        self.all_valid = bool(self.valid.all()) if n_bars > 0 and n_syms > 0 else True
        self.mp_all_ones = bool(np.all(self.mp == 1.0)) if n_bars > 0 and n_syms > 0 else True
        self.mv_all_ones = bool(np.all(self.mv == 1.0)) if n_bars > 0 and n_syms > 0 else True
        self.symbol_to_idx = {}
        for i, spec in enumerate(self.specs):
            self.symbol_to_idx[spec.symbol] = i
            if spec.instrument_id:
                self.symbol_to_idx[spec.instrument_id] = i
        if not self.corporate_actions:
            self.corporate_actions = [[] for _ in range(n_syms)]
        if not self.funding_events:
            self.funding_events = [[] for _ in range(n_syms)]
        lvb = np.full(n_syms, -1, dtype=np.int64)
        if self.all_valid and n_bars > 0:
            lvb[:] = n_bars - 1
        else:
            for s in range(n_syms):
                idx = np.flatnonzero(self.valid[:, s])
                if len(idx):
                    lvb[s] = int(idx[-1])
        self.last_valid_bar = lvb

    @property
    def n_bars(self) -> int:
        return self._n_bars

    @property
    def n_symbols(self) -> int:
        return self._n_symbols


def compute_session_ids(
    open_times_ns: np.ndarray,
    specs: list[InstrumentSpec],
) -> np.ndarray:
    """Precompute ``(T, S)`` int32 trading-day ordinals using ``vocabulary.trading_day``.

    Accepts either 1D ``(T,)`` shared open timestamps or 2D ``(T, S)`` per-symbol open timestamps.
    """
    is_2d = open_times_ns.ndim == 2
    n_bars = open_times_ns.shape[0]
    n_syms = len(specs)
    session_ids = np.empty((n_bars, n_syms), dtype=np.int32)
    cache: dict[tuple[str, str], np.ndarray] = {}
    times_list = None if is_2d else open_times_ns.tolist()
    for s, spec in enumerate(specs):
        tz = spec.timezone or "UTC"
        ds = spec.day_start or "00:00"
        if is_2d:
            col = open_times_ns[:, s]
            if tz == "UTC" and ds in ("00:00", "00:00:00", ""):
                session_ids[:, s] = (col // NS_PER_DAY + 719163).astype(np.int32)
            else:
                session_ids[:, s] = np.array(
                    [trading_day(t_ns, timezone=tz, day_start=ds, unit="ns").toordinal() for t_ns in col.tolist()],
                    dtype=np.int32,
                )
            continue
        key = (tz, ds)
        cached = cache.get(key)
        if cached is None:
            if tz == "UTC" and ds in ("00:00", "00:00:00", ""):
                cached = (open_times_ns // NS_PER_DAY + 719163).astype(np.int32)
            else:
                cached = np.array(
                    [trading_day(t_ns, timezone=tz, day_start=ds, unit="ns").toordinal() for t_ns in times_list],
                    dtype=np.int32,
                )
            cache[key] = cached
        session_ids[:, s] = cached
    return session_ids


def _compute_impact_stats(
    bwd_close: np.ndarray,
    raw_close: np.ndarray,
    raw_volume: np.ndarray,
    valid: np.ndarray,
    open_times_ns: np.ndarray,
    *,
    raw_turnover: np.ndarray | None = None,
    specs: list[InstrumentSpec] | None = None,
    session_ids: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Causal 20-day rolling volatility & ADV (shifted by 1 bar) for square-root market impact.

    - Uses actual per-symbol bars-per-trading-day from ``session_ids`` (e.g., CN 1m = 240, US 1m = 390,
      Crypto 1m = 1440, daily = 1) rather than dividing 24h by bar step.
    - Prefers real ``raw_turnover`` when finite and positive; falls back to
      ``raw_close * raw_volume * contract_multiplier``.
    """
    n_bars, n_syms = raw_close.shape
    vol_out = np.zeros((n_bars, n_syms), dtype=np.float64)
    adv_out = np.zeros((n_bars, n_syms), dtype=np.float64)
    if n_bars < 2:
        return vol_out, adv_out
    diffs = np.diff(open_times_ns)
    pos_diffs = diffs[diffs > 0]
    step = int(np.median(pos_diffs)) if len(pos_diffs) > 0 else NS_PER_DAY
    fallback_bpd = max(1.0, NS_PER_DAY / float(step)) if 0 < step < NS_PER_DAY else 1.0

    for s in range(n_syms):
        bars_per_day = fallback_bpd
        if session_ids is not None:
            valid_sess = session_ids[valid[:, s], s]
            if len(valid_sess) > 0:
                _, counts = np.unique(valid_sess, return_counts=True)
                if len(counts) > 0:
                    bars_per_day = max(1.0, float(np.median(counts)))
        win = max(20, int(round(20.0 * bars_per_day)))
        scale = math.sqrt(bars_per_day)

        c = bwd_close[:, s]
        v = raw_volume[:, s]
        rc = raw_close[:, s]
        mult = float(specs[s].contract_multiplier) if specs and s < len(specs) else 1.0
        dv_fallback = np.where(valid[:, s] & np.isfinite(v) & np.isfinite(rc), rc * v * mult, 0.0)
        if raw_turnover is not None:
            rt = raw_turnover[:, s]
            use_rt = valid[:, s] & np.isfinite(rt) & (rt > 0.0)
            dv = np.where(use_rt, rt, dv_fallback)
        else:
            dv = dv_fallback

        log_ret = np.zeros(n_bars, dtype=np.float64)
        prev_valid_c = 0.0
        for t in range(n_bars):
            if valid[t, s] and c[t] > 0.0:
                if prev_valid_c > 0.0:
                    log_ret[t] = math.log(c[t] / prev_valid_c)
                prev_valid_c = float(c[t])

        # Causal rolling std & ADV (shifted by 1 bar so bar t uses [t-win .. t-1] valid bars)
        valid_f = valid[:, s].astype(np.float64)
        csum_dv = np.cumsum(dv)
        csum_cnt = np.cumsum(valid_f)
        for t in range(1, n_bars):
            lo = max(0, t - win)
            v_cnt = csum_cnt[t - 1] - (csum_cnt[lo - 1] if lo > 0 else 0.0)
            if v_cnt > 0.0:
                adv_out[t, s] = ((csum_dv[t - 1] - (csum_dv[lo - 1] if lo > 0 else 0.0)) / v_cnt) * bars_per_day
            seg_mask = valid[lo:t, s]
            seg_cnt = int(seg_mask.sum())
            if seg_cnt >= 2:
                seg = log_ret[lo:t][seg_mask]
                m = float(seg.mean())
                var = float(((seg - m) ** 2).sum()) / (seg_cnt - 1)
                vol_out[t, s] = math.sqrt(max(0.0, var)) * scale
    return vol_out, adv_out


def build_market_data(
    *,
    specs: list[InstrumentSpec],
    open_times_ns: np.ndarray,
    close_times_ns: np.ndarray,
    raw_open: np.ndarray,
    raw_high: np.ndarray,
    raw_low: np.ndarray,
    raw_close: np.ndarray,
    raw_volume: np.ndarray,
    raw_turnover: np.ndarray | None = None,
    mp: np.ndarray | None = None,
    mv: np.ndarray | None = None,
    mark_ohlc: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
    index_ohlc: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
    premium_ohlc: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
    lower_limit: np.ndarray | None = None,
    upper_limit: np.ndarray | None = None,
    corporate_actions: list[list[CorporateAction]] | None = None,
    funding_events: list[list[FundingEvent]] | None = None,
    signals: dict[str, dict[str, Any]] | None = None,
    compute_impact: bool = False,
    session_calendar: list[int] | None = None,
    bar_open_times_ns: np.ndarray | None = None,
    bar_close_times_ns: np.ndarray | None = None,
    bar_known_times_ns: np.ndarray | None = None,
    fx_rates: np.ndarray | None = None,
    tax_fx_rates: np.ndarray | None = None,
    margin_fx_rates: np.ndarray | None = None,
    buy_volume: np.ndarray | None = None,
    sell_volume: np.ndarray | None = None,
    delta: np.ndarray | None = None,
    spread: np.ndarray | None = None,
    liq_long: np.ndarray | None = None,
    liq_short: np.ndarray | None = None,
    liq_total: np.ndarray | None = None,
    liq_net: np.ndarray | None = None,
    liq_count: np.ndarray | None = None,
    extra_series: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    fundamentals: Any = None,
) -> MarketData:
    """Build a contiguous ``MarketData`` object ready for ``ClockEngine`` or ``shared_memory`` sweeps."""
    o_ns = np.ascontiguousarray(open_times_ns, dtype=np.int64)
    c_ns = np.ascontiguousarray(close_times_ns, dtype=np.int64)
    ro = np.ascontiguousarray(raw_open, dtype=np.float64)
    rh = np.ascontiguousarray(raw_high, dtype=np.float64)
    rl = np.ascontiguousarray(raw_low, dtype=np.float64)
    rc = np.ascontiguousarray(raw_close, dtype=np.float64)
    rv = np.ascontiguousarray(raw_volume, dtype=np.float64)
    if ro.ndim == 1:
        ro = ro[:, None]
        rh = rh[:, None]
        rl = rl[:, None]
        rc = rc[:, None]
        rv = rv[:, None]
    n_bars, n_syms = rc.shape
    rt = (
        np.ascontiguousarray(raw_turnover.reshape(n_bars, n_syms), dtype=np.float64)
        if raw_turnover is not None
        else np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    )
    valid = np.ascontiguousarray(np.isfinite(rc) & (rc > 0.0) & np.isfinite(ro) & (ro > 0.0), dtype=np.bool_)
    ca_list = [merged_actions(lst) for lst in (corporate_actions or [[] for _ in range(n_syms)])]
    fe_list = [sorted(lst, key=lambda e: e.time_ns) for lst in (funding_events or [[] for _ in range(n_syms)])]

    data_warnings: list[dict[str, Any]] = []
    for s, acts in enumerate(ca_list):
        for act in acts:
            if act.warning:
                data_warnings.append({
                    "code": act.source,
                    "severity": act.severity,
                    "symbol": specs[s].symbol,
                    "date": act.ex_date,
                    "message": act.warning,
                })

    funding_warnings: list[dict[str, Any]] = []
    if n_bars > 0:
        start_ns, end_ns = int(o_ns.min()), int(c_ns[-1])
        for s, spec in enumerate(specs):
            if spec.market == "CRYPTO_PERP":
                funding_warnings.extend(detect_funding_gaps(fe_list[s], spec.symbol, start_ns, end_ns))

    b_open_2d = (
        np.ascontiguousarray(np.asarray(bar_open_times_ns, dtype=np.int64).reshape(n_bars, n_syms), dtype=np.int64)
        if bar_open_times_ns is not None
        else None
    )
    b_close_2d = (
        np.ascontiguousarray(np.asarray(bar_close_times_ns, dtype=np.int64).reshape(n_bars, n_syms), dtype=np.int64)
        if bar_close_times_ns is not None
        else None
    )
    eff_open_2d = np.where(b_open_2d > 0, b_open_2d, o_ns[:, None]) if b_open_2d is not None else o_ns
    session_ids = compute_session_ids(eff_open_2d, specs)

    if mp is not None and mv is not None:
        mp_arr = np.ascontiguousarray(mp.reshape(n_bars, n_syms), dtype=np.float64)
        mv_arr = np.ascontiguousarray(mv.reshape(n_bars, n_syms), dtype=np.float64)
    else:
        mp_arr, mv_arr = compute_exact_multipliers(
            o_ns,
            rc,
            valid,
            ca_list,
            session_ids=session_ids,
            close_times_ns=c_ns,
            bar_close_times_ns=b_close_2d,
        )

    bwd_open = np.ascontiguousarray(ro * mp_arr, dtype=np.float64)
    bwd_high = np.ascontiguousarray(rh * mp_arr, dtype=np.float64)
    bwd_low = np.ascontiguousarray(rl * mp_arr, dtype=np.float64)
    bwd_close = np.ascontiguousarray(rc * mp_arr, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        bwd_volume = np.ascontiguousarray(np.where(mv_arr > 0.0, rv / mv_arr, rv), dtype=np.float64)

    impact_vol = impact_adv = None
    if compute_impact or any(sp.impact_coeff > 0.0 for sp in specs):
        impact_vol, impact_adv = _compute_impact_stats(
            bwd_close, rc, rv, valid, o_ns,
            raw_turnover=rt, specs=specs, session_ids=session_ids,
        )

    def _opt_2d(arr: np.ndarray | None) -> np.ndarray | None:
        if arr is None:
            return None
        return np.ascontiguousarray(np.asarray(arr, dtype=np.float64).reshape(n_bars, n_syms), dtype=np.float64)

    def _opt_2d_i64(arr: np.ndarray | None) -> np.ndarray | None:
        if arr is None:
            return None
        return np.ascontiguousarray(np.asarray(arr, dtype=np.int64).reshape(n_bars, n_syms), dtype=np.int64)

    mo = mh = ml = mc = None
    if mark_ohlc is not None:
        mo, mh, ml, mc = (_opt_2d(x) for x in mark_ohlc)
    io = ih = il = ic = None
    if index_ohlc is not None:
        io, ih, il, ic = (_opt_2d(x) for x in index_ohlc)
    po = ph = pl = pc = None
    if premium_ohlc is not None:
        po, ph, pl, pc = (_opt_2d(x) for x in premium_ohlc)

    return MarketData(
        specs=list(specs),
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        bar_open_times_ns=_opt_2d_i64(bar_open_times_ns),
        bar_close_times_ns=_opt_2d_i64(bar_close_times_ns),
        bar_known_times_ns=_opt_2d_i64(bar_known_times_ns),
        fx_rates=_opt_2d(fx_rates),
        tax_fx_rates=_opt_2d(tax_fx_rates),
        margin_fx_rates=_opt_2d(margin_fx_rates),
        session_ids=session_ids,
        interest_days={day: following - day for day, following in pairwise(sorted(session_calendar or []))},
        raw_open=ro,
        raw_high=rh,
        raw_low=rl,
        raw_close=rc,
        raw_volume=rv,
        raw_turnover=rt,
        buy_volume=_opt_2d(buy_volume),
        sell_volume=_opt_2d(sell_volume),
        delta=_opt_2d(delta),
        spread=_opt_2d(spread),
        liq_long=_opt_2d(liq_long),
        liq_short=_opt_2d(liq_short),
        liq_total=_opt_2d(liq_total),
        liq_net=_opt_2d(liq_net),
        liq_count=_opt_2d(liq_count),
        valid=valid,
        mp=mp_arr,
        mv=mv_arr,
        bwd_open=bwd_open,
        bwd_high=bwd_high,
        bwd_low=bwd_low,
        bwd_close=bwd_close,
        bwd_volume=bwd_volume,
        mark_open=mo,
        mark_high=mh,
        mark_low=ml,
        mark_close=mc,
        index_open=io,
        index_high=ih,
        index_low=il,
        index_close=ic,
        premium_open=po,
        premium_high=ph,
        premium_low=pl,
        premium_close=pc,
        lower_limit=_opt_2d(lower_limit),
        upper_limit=_opt_2d(upper_limit),
        impact_vol=impact_vol,
        impact_adv=impact_adv,
        corporate_actions=ca_list,
        funding_events=fe_list,
        funding_warnings=funding_warnings,
        data_warnings=data_warnings,
        signals=dict(signals or {}),
        extra_series=dict(extra_series or {}),
        fundamentals=fundamentals,
    )


# ── Shared-memory zero-copy serialization for workspace sweep pools ───────────

_SHM_ARRAY_FIELDS = (
    "open_times_ns",
    "close_times_ns",
    "session_ids",
    "raw_open",
    "raw_high",
    "raw_low",
    "raw_close",
    "raw_volume",
    "raw_turnover",
    "buy_volume",
    "sell_volume",
    "delta",
    "spread",
    "liq_long",
    "liq_short",
    "liq_total",
    "liq_net",
    "liq_count",
    "valid",
    "mp",
    "mv",
    "bwd_open",
    "bwd_high",
    "bwd_low",
    "bwd_close",
    "bwd_volume",
    "mark_open",
    "mark_high",
    "mark_low",
    "mark_close",
    "index_open",
    "index_high",
    "index_low",
    "index_close",
    "premium_open",
    "premium_high",
    "premium_low",
    "premium_close",
    "lower_limit",
    "upper_limit",
    "impact_vol",
    "impact_adv",
    "known_times_ns",
    "bar_open_times_ns",
    "bar_close_times_ns",
    "bar_known_times_ns",
    "fx_rates",
    "tax_fx_rates",
    "margin_fx_rates",
    "session_ends",
    "membership",
)


def market_data_arrays(data: MarketData) -> dict[str, np.ndarray]:
    """Extract all non-None numpy arrays from ``MarketData`` for ``WorkspaceWorkerPool.create_shared_arrays``."""
    out: dict[str, np.ndarray] = {}
    for name in _SHM_ARRAY_FIELDS:
        arr = getattr(data, name)
        if arr is not None:
            out[name] = arr
    for sig_name, sig_obj in data.signals.items():
        out[f"sig_t::{sig_name}"] = np.ascontiguousarray(sig_obj["times_ns"], dtype=np.int64)
        for field_name, mat in sig_obj["values"].items():
            out[f"sig_v::{sig_name}::{field_name}"] = np.ascontiguousarray(mat, dtype=np.float64)
            out[f"sig_a::{sig_name}::{field_name}"] = np.ascontiguousarray(sig_obj["available"][field_name], dtype=np.int64)
    return out


def market_data_meta(data: MarketData) -> dict[str, Any]:
    """Serialize lightweight metadata (specs, events, signal schema) alongside shared arrays."""
    return {
        "specs": data.specs,
        "interest_days": data.interest_days,
        "corporate_actions": data.corporate_actions,
        "funding_events": data.funding_events,
        "funding_warnings": data.funding_warnings,
        "data_warnings": data.data_warnings,
        "signal_schema": {
            sig_name: list(sig_obj["values"].keys())
            for sig_name, sig_obj in data.signals.items()
        },
        "extra_series": data.extra_series,
        "fundamentals": data.fundamentals,
    }


def market_data_from_shared(meta: dict[str, Any], arrays: dict[str, np.ndarray]) -> MarketData:
    """Reconstruct zero-copy ``MarketData`` view inside a spawned sweep worker process."""
    signals: dict[str, dict[str, Any]] = {}
    for sig_name, fields in (meta.get("signal_schema") or {}).items():
        signals[sig_name] = {
            "times_ns": arrays[f"sig_t::{sig_name}"],
            "values": {f: arrays[f"sig_v::{sig_name}::{f}"] for f in fields},
            "available": {f: arrays[f"sig_a::{sig_name}::{f}"] for f in fields},
        }
    return MarketData(
        specs=meta["specs"],
        interest_days=meta["interest_days"],
        **{name: arrays[name] for name in _SHM_ARRAY_FIELDS if name in arrays},
        corporate_actions=meta["corporate_actions"],
        funding_events=meta["funding_events"],
        funding_warnings=meta["funding_warnings"],
        data_warnings=meta["data_warnings"],
        signals=signals,
        extra_series=meta.get("extra_series") or {},
        fundamentals=meta.get("fundamentals"),
    )
