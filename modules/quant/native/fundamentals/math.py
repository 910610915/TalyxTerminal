"""Pure mathematical primitives for PIT fundamentals and dynamic valuations.

Single source of truth for:
- Exchange-local trading-day comparison (exact parity with Market ``financials_math.py``).
- Stale-decay thresholds (195/230d quarterly; 400/510d annual).
- PIT fact selection schedules (shared by cursor, bar view, and vectorized panel alignment).
- Causal split-forward shares & trailing 365-day split-adjusted cash dividends.
- All 8 dynamic valuation formulas (#30-#37).
"""
from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .catalog import (
    _FLOAT_SHARE_KINDS,
    _TOTAL_SHARE_KINDS,
    ANNUAL_STALE_KNOWN_NS,
    ANNUAL_STALE_PERIOD_NS,
    DAY_NS,
    DIVIDEND_LOOKBACK_DAYS,
    DYNAMIC_VALUATION_METRICS,
    NS,
    QUARTERLY_STALE_KNOWN_NS,
    QUARTERLY_STALE_PERIOD_NS,
)

# Each fact row tuple is: (known_at_ns, period_end_ns, revision, value[, period_kind])
FactRow = tuple[int, int, int, float] | tuple[int, int, int, float, str]

ANNUAL_PERIOD_GAP_DAYS = 300.0
QUARTERLY_PERIOD_GAP_MAX_DAYS = 150.0
_QUARTERLY_PERIOD_KINDS = frozenset({"FQ", "MRQ", "Q1", "Q2", "Q3", "Q4"})


class AnnualMetricRows(tuple):
    """Picklable tuple of ``FactRow`` tagged as annual-cadence at the individual metric level."""

    __slots__ = ()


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


@dataclass(frozen=True, slots=True)
class PitFactSchedule:
    """Compiled piecewise-constant PIT schedule for a single metric's sorted fact rows."""

    starts_ns: tuple[int, ...]
    vals: tuple[float, ...]
    stale_ns: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class EffectiveSharesSchedule:
    """Compiled piecewise-constant schedule for causal split-forward PIT shares."""

    starts_ns: tuple[int, ...]
    eff_shares: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class TrailingDivSchedule:
    """Compiled piecewise-constant schedule for same-currency trailing 365d cash dividends."""

    starts_ns: tuple[int, ...]
    div_sums: tuple[float, ...]
    has_actions: tuple[bool, ...]


_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()


@lru_cache(maxsize=64)
def _zoneinfo(tz_name: str) -> ZoneInfo | None:
    if not tz_name or tz_name == "UTC":
        return None
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return None


@lru_cache(maxsize=8192)
def _exchange_date_tz(ts_sec: int, tz_name: str) -> date:
    tz = _zoneinfo(tz_name)
    if tz is None:
        return date.fromordinal(ts_sec // 86_400 + _EPOCH_ORDINAL)
    return datetime.fromtimestamp(ts_sec, tz=tz).date()


def exchange_date_of_ns(
    ts_ns: int,
    tz_name: str = "UTC",
    *,
    treat_utc_midnight_as_date: bool = True,
) -> date:
    """Resolve an epoch-nanosecond timestamp to its exchange-local trading date.

    Matches Market's ``exchange_date_of_ns`` exactly:
    - Date-only fields stored at UTC midnight (e.g. Yahoo Finance shares/splits) keep their
      UTC calendar date when ``treat_utc_midnight_as_date=True`` so NY timezone conversion never
      shifts them back by 1 day.
    - Exact bar/cutoff timestamps (``treat_utc_midnight_as_date=False``) convert into ``tz_name``.
    """
    if (treat_utc_midnight_as_date and ts_ns % DAY_NS == 0) or not tz_name or tz_name == "UTC":
        return date.fromordinal(ts_ns // DAY_NS + _EPOCH_ORDINAL)
    return _exchange_date_tz(ts_ns // NS, tz_name)


@lru_cache(maxsize=8192)
def day_start_ns(day: date, tz_name: str = "UTC") -> int:
    """Return the earliest epoch-ns timestamp whose exchange-local date in ``tz_name`` is ``day``."""
    if not tz_name or tz_name == "UTC":
        return (day.toordinal() - _EPOCH_ORDINAL) * DAY_NS
    tz = _zoneinfo(tz_name)
    if tz is None:
        return (day.toordinal() - _EPOCH_ORDINAL) * DAY_NS
    dt = datetime(day.year, day.month, day.day, tzinfo=tz)
    return int(dt.timestamp()) * NS


def stale_cutoff_ns(
    known_at_ns: int,
    period_end_ns: int,
    reporting_cadence: str = "quarterly",
) -> int:
    """Inclusive expiry timestamp (ns) beyond which a financial fact decays to ``NaN``."""
    if reporting_cadence == "annual":
        return min(known_at_ns + ANNUAL_STALE_KNOWN_NS, period_end_ns + ANNUAL_STALE_PERIOD_NS)
    return min(known_at_ns + QUARTERLY_STALE_KNOWN_NS, period_end_ns + QUARTERLY_STALE_PERIOD_NS)


def is_stale(
    cutoff_ns: int,
    known_at_ns: int,
    period_end_ns: int,
    reporting_cadence: str = "quarterly",
) -> bool:
    """Return True when a financial fact has expired relative to ``cutoff_ns``."""
    return cutoff_ns > stale_cutoff_ns(known_at_ns, period_end_ns, reporting_cadence)


def _row_period_kind(row: FactRow) -> str:
    if len(row) >= 5 and row[4]:
        return str(row[4]).strip().upper()
    return ""


def _period_gap_stats_days(rows: Iterable[FactRow]) -> tuple[float, float] | None:
    """Return ``(median_gap_days, min_gap_days)`` across consecutive distinct ``periodEnd`` timestamps."""
    distinct_ends = sorted({int(row[1]) for row in rows})
    if len(distinct_ends) < 2:
        return None
    gaps = sorted((distinct_ends[i] - distinct_ends[i - 1]) / float(DAY_NS) for i in range(1, len(distinct_ends)))
    mid = len(gaps) // 2
    median_gap = gaps[mid] if len(gaps) % 2 == 1 else 0.5 * (gaps[mid - 1] + gaps[mid])
    return median_gap, gaps[0]


def _median_period_gap_days(rows: Iterable[FactRow]) -> float | None:
    stats = _period_gap_stats_days(rows)
    return stats[0] if stats is not None else None


def symbol_has_quarterly_disclosures(
    facts_by_metric: Mapping[str, Iterable[FactRow]],
    *,
    exclude_metric: str | None = None,
) -> bool:
    """Return True when another stored metric on the same symbol exhibits quarterly disclosure cadence."""
    for metric, rows in facts_by_metric.items():
        if exclude_metric is not None and metric == exclude_metric:
            continue
        row_tuple = rows if isinstance(rows, tuple) else tuple(rows)
        if not row_tuple:
            continue
        if any(_row_period_kind(r) in _QUARTERLY_PERIOD_KINDS for r in row_tuple):
            return True
        gap = _median_period_gap_days(row_tuple)
        if gap is not None and gap < QUARTERLY_PERIOD_GAP_MAX_DAYS:
            return True
    return False


def resolve_metric_cadence(
    rows: Iterable[FactRow],
    *,
    reporting_cadence: str = "quarterly",
    has_quarterly_peers: bool = False,
) -> str:
    """Determine metric-level stale-decay cadence ('annual' vs 'quarterly').

    Uses the annual window (400/510d) when:
    (a) instrument ``reporting_cadence == "annual"``, OR
    (b) every record for this metric carries ``periodKind == "FY"`` (or pre-tagged ``AnnualMetricRows``), OR
    (c) no record carries an explicit quarterly ``periodKind``, no consecutive ``periodEnd`` step is
        quarterly (< 150d), consecutive distinct ``periodEnd`` median gap >= 300 days, AND other stored
        metrics on the same symbol have quarterly disclosures (proving the issuer is actively filing
        quarterly and only this metric is reported annually, rather than being genuinely overdue).
    """
    if reporting_cadence == "annual":
        return "annual"
    if isinstance(rows, AnnualMetricRows):
        return "annual"
    row_tuple = rows if isinstance(rows, tuple) else tuple(rows)
    if not row_tuple:
        return "quarterly"
    kinds = [_row_period_kind(r) for r in row_tuple]
    if kinds and all(k == "FY" for k in kinds):
        return "annual"
    if any(k in _QUARTERLY_PERIOD_KINDS for k in kinds):
        return "quarterly"
    if has_quarterly_peers:
        gap_stats = _period_gap_stats_days(row_tuple)
        if gap_stats is not None:
            median_gap, min_gap = gap_stats
            if median_gap >= ANNUAL_PERIOD_GAP_DAYS and min_gap >= QUARTERLY_PERIOD_GAP_MAX_DAYS:
                return "annual"
    return "quarterly"


def compile_pit_fact_schedule(
    rows: Iterable[FactRow],
    reporting_cadence: str = "quarterly",
    *,
    presorted: bool = False,
    has_quarterly_peers: bool = False,
) -> PitFactSchedule:
    """Compile sorted ``FactRow`` tuples into a minimal piecewise-constant PIT schedule.

    Single source of truth for PIT fact selection (``knownAt <= cutoff_ns``, maximizing
    ``(periodEnd, knownAt, revision)``) and stale-decay boundaries across cursor, bar view,
    and vectorized panel alignment.
    """
    is_annual_tagged = isinstance(rows, AnnualMetricRows)
    ordered = rows if isinstance(rows, tuple) else tuple(rows)
    n = len(ordered)
    if n == 0:
        return PitFactSchedule((), (), ())

    # Ensure rows are sorted by knownAt ascending (preserving already-sorted fast path).
    if not presorted and n > 1:
        prev_k = ordered[0][0]
        needs_sort = False
        for i in range(1, n):
            cur_k_chk = ordered[i][0]
            if cur_k_chk < prev_k:
                needs_sort = True
                break
            prev_k = cur_k_chk
        if needs_sort:
            sorted_rows = tuple(sorted(ordered, key=lambda r: (r[0], r[1], r[2])))
            ordered = AnnualMetricRows(sorted_rows) if is_annual_tagged else sorted_rows

    eff_cadence = resolve_metric_cadence(
        ordered,
        reporting_cadence=reporting_cadence,
        has_quarterly_peers=has_quarterly_peers,
    )
    known_lim = ANNUAL_STALE_KNOWN_NS if eff_cadence == "annual" else QUARTERLY_STALE_KNOWN_NS
    period_lim = ANNUAL_STALE_PERIOD_NS if eff_cadence == "annual" else QUARTERLY_STALE_PERIOD_NS
    isfinite = math.isfinite

    starts: list[int] = []
    vals: list[float] = []
    stales: list[int] = []

    best_p_end = -1
    best_k_at = -1
    best_rev = -1
    best_val = math.nan
    has_best = False

    idx = 0
    while idx < n:
        cur_k = ordered[idx][0]
        changed = False
        while idx < n and ordered[idx][0] == cur_k:
            row = ordered[idx]
            k_at, p_end, rev, val = row[0], row[1], row[2], row[3]
            if not has_best or (
                p_end > best_p_end
                or (p_end == best_p_end and (k_at > best_k_at or (k_at == best_k_at and rev > best_rev)))
            ):
                best_p_end = p_end
                best_k_at = k_at
                best_rev = rev
                best_val = val
                has_best = True
                changed = True
            idx += 1
        if changed and has_best:
            if isfinite(best_val):
                k_exp = best_k_at + known_lim
                p_exp = best_p_end + period_lim
                sc = k_exp if k_exp < p_exp else p_exp
                starts.append(cur_k)
                vals.append(best_val)
                stales.append(sc)
            else:
                starts.append(cur_k)
                vals.append(math.nan)
                stales.append(-1)

    return PitFactSchedule(tuple(starts), tuple(vals), tuple(stales))


def lookup_pit_fact(schedule: PitFactSchedule, cutoff_ns: int) -> tuple[float, bool]:
    """Query a compiled ``PitFactSchedule`` at ``cutoff_ns``.

    Returns ``(value, is_stale_hit)`` where ``is_stale_hit`` is True iff a fact was known
    at ``<= cutoff_ns`` but had expired past its stale-decay threshold.
    """
    if not schedule.starts_ns:
        return math.nan, False
    pos = bisect_right(schedule.starts_ns, cutoff_ns) - 1
    if pos < 0:
        return math.nan, False
    if cutoff_ns > schedule.stale_ns[pos]:
        return math.nan, True
    return schedule.vals[pos], False


def effective_pit_shares(
    cutoff_ns: int,
    shares_rows: Iterable[ShareObservation],
    split_events: Iterable[SplitEvent],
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
    cutoff_day = exchange_date_of_ns(cutoff_ns, tz_name, treat_utc_midnight_as_date=False)
    best: ShareObservation | None = None
    best_day: date | None = None
    best_rank = -1
    for obs in shares_rows:
        if obs.known_at_ns > cutoff_ns:
            continue
        obs_day = exchange_date_of_ns(obs.date_ns, tz_name)
        if obs_day > cutoff_day:
            continue
        if not math.isfinite(obs.shares) or obs.shares <= 0.0:
            continue
        k = (obs.kind or "").strip().lower()
        k_rank = 2 if k in _TOTAL_SHARE_KINDS else (0 if k in _FLOAT_SHARE_KINDS else 1)
        if best is None:
            best, best_day, best_rank = obs, obs_day, k_rank
            continue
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


def compile_effective_shares_schedule(
    shares_rows: Iterable[ShareObservation],
    split_events: Iterable[SplitEvent],
    *,
    tz_name: str = "UTC",
    reporting_cadence: str | None = "quarterly",
) -> EffectiveSharesSchedule:
    """Compile ``effective_pit_shares`` into an exact O(N log N) piecewise-constant schedule over time."""
    sh_events: list[tuple[int, date, int, int, float, int]] = []
    for obs in shares_rows:
        k = (obs.kind or "").strip().lower()
        if k in _FLOAT_SHARE_KINDS or not math.isfinite(obs.shares) or obs.shares <= 0.0:
            continue
        k_rank = 2 if k in _TOTAL_SHARE_KINDS else 1
        obs_day = exchange_date_of_ns(obs.date_ns, tz_name)
        t_eff = max(obs.known_at_ns, day_start_ns(obs_day, tz_name))
        sh_events.append((t_eff, obs_day, obs.known_at_ns, k_rank, obs.shares, obs.date_ns))
    if not sh_events:
        return EffectiveSharesSchedule((), ())
    sh_events.sort(key=lambda item: item[0])

    sp_events: list[tuple[int, date, float]] = []
    for sp in split_events:
        if not math.isfinite(sp.ratio) or sp.ratio <= 0.0:
            continue
        ex_day = exchange_date_of_ns(sp.ex_date_ns, tz_name)
        t_eff = max(sp.known_at_ns, day_start_ns(ex_day, tz_name))
        sp_events.append((t_eff, ex_day, sp.ratio))
    sp_events.sort(key=lambda item: item[0])

    starts: list[int] = []
    values: list[float] = []

    sh_ptr = 0
    sp_ptr = 0
    n_sh = len(sh_events)
    n_sp = len(sp_events)
    best_day: date | None = None
    best_known = -1
    best_date_ns = -1
    best_rank = -1
    best_shares = math.nan
    active_splits: list[tuple[date, float]] = []
    cur_expire_ts: int | None = None

    while sh_ptr < n_sh or sp_ptr < n_sp or cur_expire_ts is not None:
        ts: int | None = None
        if sh_ptr < n_sh:
            ts = sh_events[sh_ptr][0]
        if sp_ptr < n_sp:
            sp_ts = sp_events[sp_ptr][0]
            if ts is None or sp_ts < ts:
                ts = sp_ts
        if cur_expire_ts is not None and (ts is None or cur_expire_ts < ts):
            ts = cur_expire_ts
        assert ts is not None

        while sh_ptr < n_sh and sh_events[sh_ptr][0] <= ts:
            _, obs_day, k_ns, k_rank, sh_val, d_ns = sh_events[sh_ptr]
            if best_day is None or (obs_day, k_ns, k_rank) > (best_day, best_known, best_rank):
                best_day = obs_day
                best_known = k_ns
                best_date_ns = d_ns
                best_rank = k_rank
                best_shares = sh_val
            sh_ptr += 1
        while sp_ptr < n_sp and sp_events[sp_ptr][0] <= ts:
            _, ex_day, ratio = sp_events[sp_ptr]
            active_splits.append((ex_day, ratio))
            sp_ptr += 1

        if best_day is None:
            val = math.nan
            cur_expire_ts = None
        elif reporting_cadence is not None:
            exp_ts = stale_cutoff_ns(best_known, best_date_ns, reporting_cadence) + 1
            if ts >= exp_ts:
                val = math.nan
                cur_expire_ts = None
            else:
                factor = 1.0
                for ex_day, ratio in active_splits:
                    if ex_day > best_day:
                        factor *= ratio
                val = best_shares * factor
                cur_expire_ts = exp_ts
        else:
            factor = 1.0
            for ex_day, ratio in active_splits:
                if ex_day > best_day:
                    factor *= ratio
            val = best_shares * factor
            cur_expire_ts = None

        if values and ((math.isnan(val) and math.isnan(values[-1])) or val == values[-1]):
            continue
        starts.append(ts)
        values.append(val)
    return EffectiveSharesSchedule(tuple(starts), tuple(values))


def trailing_split_adjusted_dividends(
    cutoff_ns: int,
    cash_dividends: Iterable[CashDividendEvent],
    split_events: Iterable[SplitEvent],
    *,
    trade_currency: str | None = None,
    fx_lookup: Callable[[str, str, int], float] | None = None,
    tz_name: str = "UTC",
) -> tuple[float, bool]:
    """Sum split-adjusted cash dividends with ``exDate`` in ``(cutoff - 365d, cutoff]`` and ``knownAt <= cutoff``."""
    cutoff_day = exchange_date_of_ns(cutoff_ns, tz_name, treat_utc_midnight_as_date=False)
    window_start_day = cutoff_day - timedelta(days=DIVIDEND_LOOKBACK_DAYS)
    has_any_known = False
    total = 0.0
    trd_ccy = (trade_currency or "").upper()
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


def compile_trailing_div_schedule(
    cash_dividends: Iterable[CashDividendEvent],
    split_events: Iterable[SplitEvent],
    *,
    trade_currency: str | None = None,
    tz_name: str = "UTC",
) -> TrailingDivSchedule | None:
    """Compile trailing 365d split-adjusted dividends into an exact O(N log N) step schedule.

    Returns ``None`` when any dividend has a currency different from ``trade_currency`` (caller
    evaluates via ``trailing_split_adjusted_dividends`` with live causal FX).
    """
    div_list = tuple(cash_dividends)
    if not div_list:
        return TrailingDivSchedule((), (), ())
    trd_ccy = (trade_currency or "").upper()
    for div in div_list:
        div_ccy = (div.currency or "").upper()
        if div_ccy and trd_ccy and div_ccy != trd_ccy:
            return None

    # Precompute all exchange dates & transition timestamps ONCE (zero tz lookups in sweep).
    first_known = min(div.known_at_ns for div in div_list)
    change_set: set[int] = {first_known}
    # (enter_t, exit_t, div_day, amount)
    div_windows: list[tuple[int, int, date, float]] = []
    for div in div_list:
        if not math.isfinite(div.amount) or div.amount <= 0.0:
            continue
        div_day = exchange_date_of_ns(div.ex_date_ns, tz_name)
        enter_t = max(div.known_at_ns, day_start_ns(div_day, tz_name))
        exit_t = day_start_ns(div_day + timedelta(days=DIVIDEND_LOOKBACK_DAYS), tz_name)
        if enter_t < exit_t:
            div_windows.append((enter_t, exit_t, div_day, div.amount))
            change_set.add(enter_t)
            change_set.add(exit_t)
    div_windows.sort(key=lambda item: item[0])

    sp_events: list[tuple[int, date, float]] = []
    for sp in split_events:
        if not math.isfinite(sp.ratio) or sp.ratio <= 0.0:
            continue
        ex_day = exchange_date_of_ns(sp.ex_date_ns, tz_name)
        t_eff = max(sp.known_at_ns, day_start_ns(ex_day, tz_name))
        sp_events.append((t_eff, ex_day, sp.ratio))
        change_set.add(t_eff)
    sp_events.sort(key=lambda item: item[0])

    starts: list[int] = []
    sums: list[float] = []
    flags: list[bool] = []
    div_ptr = 0
    sp_ptr = 0
    n_div = len(div_windows)
    n_sp = len(sp_events)

    if n_sp == 0:
        # Fast O(N log N) sweep when no split events exist (common case): track only active 365d window (~4 items).
        active_no_sp: list[tuple[int, float]] = []
        for ts in sorted(change_set):
            if active_no_sp:
                active_no_sp = [item for item in active_no_sp if item[0] > ts]
            while div_ptr < n_div and div_windows[div_ptr][0] <= ts:
                _, exit_t, _, amt = div_windows[div_ptr]
                if exit_t > ts:
                    active_no_sp.append((exit_t, amt))
                div_ptr += 1

            has_act = ts >= first_known
            if not has_act:
                dsum = math.nan
            elif not active_no_sp:
                dsum = 0.0
            else:
                total = 0.0
                for _, amt in active_no_sp:
                    total += amt
                dsum = total

            if starts and flags[-1] == has_act and ((math.isnan(dsum) and math.isnan(sums[-1])) or dsum == sums[-1]):
                continue
            starts.append(ts)
            sums.append(dsum)
            flags.append(has_act)
        return TrailingDivSchedule(tuple(starts), tuple(sums), tuple(flags))

    active_divs: list[tuple[int, date, float]] = []  # (exit_t, div_day, amount)
    active_splits: list[tuple[date, float]] = []  # (ex_day, ratio)

    for ts in sorted(change_set):
        while div_ptr < n_div and div_windows[div_ptr][0] <= ts:
            _, exit_t, d_day, amt = div_windows[div_ptr]
            if exit_t > ts:
                active_divs.append((exit_t, d_day, amt))
            div_ptr += 1
        if active_divs:
            active_divs = [item for item in active_divs if item[0] > ts]
        while sp_ptr < n_sp and sp_events[sp_ptr][0] <= ts:
            _, ex_day, ratio = sp_events[sp_ptr]
            active_splits.append((ex_day, ratio))
            sp_ptr += 1

        has_act = ts >= first_known
        if not has_act:
            dsum = math.nan
        elif not active_divs:
            dsum = 0.0
        else:
            total = 0.0
            for _, d_day, amt in active_divs:
                sf = 1.0
                for ex_day, ratio in active_splits:
                    if ex_day > d_day:
                        sf *= ratio
                if sf > 0.0:
                    total += amt / sf
            dsum = total

        if starts and flags[-1] == has_act and ((math.isnan(dsum) and math.isnan(sums[-1])) or dsum == sums[-1]):
            continue
        starts.append(ts)
        sums.append(dsum)
        flags.append(has_act)
    return TrailingDivSchedule(tuple(starts), tuple(sums), tuple(flags))


def eval_dynamic_metric(
    metric: str,
    *,
    raw_close: float,
    eff_shares: float,
    fx_rep_to_trade: float,
    dep_values: dict[str, float] | None = None,
    div_sum: float = math.nan,
    has_actions: bool = False,
    adr_guard: bool = False,
) -> float:
    """Single source of truth for computing one dynamic valuation metric (#30-#37)."""
    valid_close = math.isfinite(raw_close) and raw_close > 0.0
    valid_fx = math.isfinite(fx_rep_to_trade) and fx_rep_to_trade > 0.0
    deps = dep_values or {}

    if metric == "dividend_yield":
        if has_actions:
            return (div_sum / raw_close) if (valid_close and math.isfinite(div_sum)) else math.nan
        if adr_guard:
            return math.nan
        mcap = raw_close * eff_shares if (valid_close and math.isfinite(eff_shares) and eff_shares > 0.0) else math.nan
        div_paid = deps.get("dividends_paid_ttm", math.nan)
        if math.isfinite(mcap) and mcap > 0.0 and valid_fx and math.isfinite(div_paid) and div_paid >= 0.0:
            return (div_paid * fx_rep_to_trade) / mcap
        return math.nan

    if adr_guard:
        return math.nan

    mcap = raw_close * eff_shares if (valid_close and math.isfinite(eff_shares) and eff_shares > 0.0) else math.nan
    if metric == "market_cap":
        return mcap

    if not (math.isfinite(mcap) and mcap > 0.0 and valid_fx):
        return math.nan

    if metric == "pe_ttm":
        ni = deps.get("net_income_ttm", math.nan)
        denom = ni * fx_rep_to_trade
        return (mcap / denom) if (math.isfinite(denom) and denom > 0.0) else math.nan
    if metric == "pb_mrq":
        bv = deps.get("book_value_mrq", math.nan)
        denom = bv * fx_rep_to_trade
        return (mcap / denom) if (math.isfinite(denom) and denom > 0.0) else math.nan
    if metric == "ps_ttm":
        rev = deps.get("revenue_ttm", math.nan)
        denom = rev * fx_rep_to_trade
        return (mcap / denom) if (math.isfinite(denom) and denom > 0.0) else math.nan
    if metric == "pcf_ttm":
        ocf = deps.get("ocf_ttm", math.nan)
        denom = ocf * fx_rep_to_trade
        return (mcap / denom) if (math.isfinite(denom) and denom > 0.0) else math.nan
    if metric == "ev_ebitda":
        nd = deps.get("net_debt_mrq", math.nan)
        ebitda = deps.get("ebitda_ttm", math.nan)
        denom = ebitda * fx_rep_to_trade
        if math.isfinite(nd) and math.isfinite(denom) and denom > 0.0:
            return (mcap + nd * fx_rep_to_trade) / denom
        return math.nan
    if metric == "fcf_yield":
        fcf = deps.get("fcf_ttm", math.nan)
        return ((fcf * fx_rep_to_trade) / mcap) if math.isfinite(fcf) else math.nan
    return math.nan


def compute_dynamic_valuations(
    *,
    cutoff_ns: int,
    raw_close: float,
    shares_rows: Iterable[ShareObservation],
    split_events: Iterable[SplitEvent],
    cash_dividends: Iterable[CashDividendEvent],
    stored_metrics: dict[str, float],
    fx_rep_to_trade: float = 1.0,
    trade_currency: str | None = None,
    fx_lookup: Callable[[str, str, int], float] | None = None,
    adr_guard: bool = False,
    tz_name: str = "UTC",
    reporting_cadence: str | None = "quarterly",
) -> dict[str, float]:
    """Compute all 8 dynamic valuation metrics (#30-#37) with exact D1 parity."""
    div_sum, has_actions = trailing_split_adjusted_dividends(
        cutoff_ns,
        cash_dividends,
        split_events,
        trade_currency=trade_currency,
        fx_lookup=fx_lookup,
        tz_name=tz_name,
    )
    eff_shares = (
        math.nan
        if adr_guard
        else effective_pit_shares(
            cutoff_ns,
            shares_rows,
            split_events,
            tz_name=tz_name,
            reporting_cadence=reporting_cadence,
        )
    )
    return {
        m: eval_dynamic_metric(
            m,
            raw_close=raw_close,
            eff_shares=eff_shares,
            fx_rep_to_trade=fx_rep_to_trade,
            dep_values=stored_metrics,
            div_sum=div_sum,
            has_actions=has_actions,
            adr_guard=adr_guard,
        )
        for m in DYNAMIC_VALUATION_METRICS
    }
