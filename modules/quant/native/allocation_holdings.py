"""Close-to-close returns on signed holdings, drifting until the next trade."""
from itertools import pairwise

import numpy as np
import pandas as pd


def hold_period(weights, returns):
    """Opening weights per bar, gross returns, and closing weights after the final bar."""
    held = np.asarray(weights, dtype=float).copy()
    rows = np.nan_to_num(np.asarray(returns, dtype=float))
    opening = np.empty_like(rows)
    gross = np.empty(len(rows))
    for i, row in enumerate(rows):
        opening[i] = held
        gross[i] = held @ row
        if 1 + gross[i] != 0:
            held = held * (1 + row) / (1 + gross[i])
    return opening, gross, held


def groups_of(settings):
    """asset -> group from the pool rows."""
    return {row["ticker"]: row.get("group") or "Other" for row in settings.get("pool", [])}


def cost_bps(settings, asset):
    """The bps a trade of `asset` costs: its group's row, else the Other row (the Host writes a row for every group of the pool, so the record says what is charged)."""
    group = groups_of(settings).get(asset, "Other")
    table = {row["group"]: float(row.get("bps", 0)) for row in settings.get("costs", [])}
    return table.get(group, table.get("Other", 0.0)) * float(settings.get("cost_multiple", 1.0))


def trade_cost(target, previous, rates):
    """One-way cost, as a share of equity, at this rebalance close."""
    before = 0.0 if previous is None else previous
    return float(np.abs(np.asarray(target) - before) @ np.asarray(rates))


def book_period(daily, returns, start, end, target, held, costs):
    """Trade at the start close after the old book earned that bar. Hold through the end close, inclusive."""
    span = slice(start + 1, end + 1)
    opening, gross, drifted = hold_period(target, returns.iloc[span])
    cost = trade_cost(target, held, costs)
    daily.iloc[start] -= (1 + daily.iloc[start]) * cost
    daily.iloc[span] = gross
    return opening, gross, drifted, cost


def new_period(label, previous, every):
    """Whether the bar `label` starts a new rebalance period against the bar `previous` (the first bar of a new month, week or year)."""
    if previous is None:
        return True
    then, now = pd.Timestamp(previous, unit="ms"), pd.Timestamp(label, unit="ms")
    if every == "week":
        return now.isocalendar()[:2] != then.isocalendar()[:2]
    if every == "year":
        return now.year != then.year
    if every == "quarter":
        return (now.year, (now.month - 1) // 3) != (then.year, (then.month - 1) // 3)
    if every == "month":
        return (now.year, now.month) != (then.year, then.month)
    return now != then


def trade_spans(returns, closes):
    """Each effective close through the next effective close (or the final observed bar)."""
    return pairwise([*returns.index.get_indexer(closes), len(returns) - 1])


def benchmark_returns(returns, closes, settings, weights=None):
    """A fixed mix, or equal weights among assets with data in the fit window, traded on the allocation's dates."""
    costs = [cost_bps(settings, name) / 1e4 for name in returns.columns]
    daily = pd.Series(0.0, index=returns.index)
    held = None
    for start, end in trade_spans(returns, closes):
        if weights is None:
            lookback = int(settings.get("lookback", 252))
            eligible = returns.iloc[max(0, start - lookback):start].notna().all()
            if not eligible.any():
                raise ValueError("No asset in the pool has a price in the lookback window")
            target = eligible / eligible.sum()
        else:
            target = pd.Series(weights).reindex(returns.columns, fill_value=0.0)
        _, _, held, _ = book_period(daily, returns, start, end, target, held, costs)
    return daily


def _as_timestamps(index):
    """Turn a DatetimeIndex or int64 ms index into UTC Timestamps for calendar month-end detection."""
    if isinstance(index, pd.DatetimeIndex):
        return index
    return pd.to_datetime(index, unit="ms", utc=True)


def composite_benchmark_from_closes(closes, weights):
    """Unified composite benchmark on aligned close levels: calendar month-end close weight reset, intra-month natural drift, zero transaction cost.

    `closes`: DataFrame indexed by observation dates (DatetimeIndex or int64 ms), columns include all keys in `weights`.
    `weights`: {column: weight} (percent or fraction; normalized to sum to 1).
    Returns `(daily, opening)` indexed by `closes.index[1:]`:
    - `daily`: Series of benchmark returns (NaN before all constituents have a valid close).
    - `opening`: DataFrame of opening drifted weights for each day (columns = constituents, NaN before start).
    """
    if not weights or closes is None or len(closes) < 2:
        return None, None
    cols = list(weights)
    out_index = closes.index[1:]
    empty_daily = pd.Series(np.nan, index=out_index, dtype=float)
    empty_opening = pd.DataFrame(np.nan, index=out_index, columns=cols, dtype=float)
    if any(col not in closes.columns for col in cols):
        return empty_daily, empty_opening
    raw_w = np.array([float(weights[col]) for col in cols], dtype=float)
    total_w = float(raw_w.sum())
    if not np.isfinite(total_w) or abs(total_w) <= 1e-12:
        return empty_daily, empty_opening
    target = raw_w / total_w
    levels = closes[cols].astype(float)
    valid = levels.notna().all(axis=1).to_numpy()
    if not valid.any():
        return empty_daily, empty_opening
    start_pos = int(np.argmax(valid))
    if start_pos >= len(levels) - 1:
        return empty_daily, empty_opening
    prices = levels.iloc[start_pos:].ffill().to_numpy(dtype=float)
    ts = _as_timestamps(closes.index)
    n_days = len(closes)
    daily_vals = np.full(n_days - 1, np.nan, dtype=float)
    opening_vals = np.full((n_days - 1, len(cols)), np.nan, dtype=float)
    held = target.copy()
    for step in range(1, len(prices)):
        pos = start_pos + step
        prev_p = prices[step - 1]
        curr_p = prices[step]
        r = np.where(prev_p > 0.0, curr_p / prev_p - 1.0, 0.0)
        r = np.where(np.isfinite(r), r, 0.0)
        opening_vals[pos - 1] = held
        port_r = float(held @ r)
        daily_vals[pos - 1] = port_r
        if 1.0 + port_r != 0.0:
            held = held * (1.0 + r) / (1.0 + port_r)
        # Calendar month-end close reset (zero transaction cost): if the next observation is in a new calendar month, reset at this close.
        if pos == n_days - 1 or (ts[pos + 1].year, ts[pos + 1].month) != (ts[pos].year, ts[pos].month):
            held = target.copy()
    return pd.Series(daily_vals, index=out_index, dtype=float), pd.DataFrame(opening_vals, index=out_index, columns=cols, dtype=float)


def composite_benchmark(bars, weights, days, zones=None, fx_columns=None):
    """Unified composite benchmark from long-format frozen bars on the pool's `days` (close dates):
    converts non-base benchmark constituents using `fx_columns`, forward-fills closes across holidays, then runs
    `composite_benchmark_from_closes` (calendar month-end close reset, intra-month drift, zero cost).
    Does not fail when a constituent starts after `days[0]`; returns `(daily, opening)` with NaN before the common start.
    """
    if not weights:
        return None, None
    cols = list(weights)
    fx_needed = {rate["column"] for name, rate in (fx_columns or {}).items() if name in weights and rate and rate.get("column")}
    wanted = set(cols) | fx_needed
    ordered = bars[bars["column"].isin(list(wanted))].sort_values("label")
    if ordered.empty:
        out_index = days[1:]
        return pd.Series(np.nan, index=out_index, dtype=float), pd.DataFrame(np.nan, index=out_index, columns=cols, dtype=float)
    dates = pd.to_datetime(ordered["label"], unit="ms", utc=True)
    session = dates.dt.tz_localize(None).dt.normalize()
    for name, zone in (zones or {}).items():
        if name in wanted:
            selected = ordered["column"] == name
            if selected.any():
                session.loc[selected] = dates.loc[selected].dt.tz_convert(zone).dt.tz_localize(None).dt.normalize()
    closes = ordered.groupby([session, "column"])["close"].last().unstack("column")
    levels = closes.reindex(closes.index.union(days)).ffill().reindex(days)
    for name in cols:
        rate = (fx_columns or {}).get(name)
        if rate and name in levels.columns and rate.get("column") in levels.columns:
            factor = levels[rate["column"]]
            levels[name] = levels[name] * (1.0 / factor if rate.get("invert") else factor)
    return composite_benchmark_from_closes(levels, weights)
