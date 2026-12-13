"""Build member-filtered, completed daily observations for signal styles."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .. import formula as F
from .. import styles


def daily_styles(panel):
    clocks = panel.info.get("calendars", {})
    daily = panel.info.get("timeframe", "1d") == "1d"
    result = {name: np.full(panel.shape, np.nan) for name in styles.STYLE_NAMES}
    columns = np.asarray(panel.calendar_ids)
    active = np.isfinite(panel.fields["raw_close"])
    if not active.any():
        return result
    observed = panel.session_days[active]
    groups, due = {}, {}
    for cal in set(columns):
        if cal in clocks:
            sessions = clocks[cal]["sessions"]
            days = np.array(sorted(sessions), dtype="datetime64[D]").astype("int64")
            closes = [sessions[key][1] for key in sorted(sessions)]
        elif daily:
            days, closes = panel.labels // 86_400_000, panel.close_times
        else:
            continue
        groups[cal] = days
        for day, end in zip(days, closes, strict=True):
            due[day] = max(end, due.get(day, end))
    days = np.array(sorted(due))
    days = days[(days >= observed.min()) & (days <= observed.max())]
    if not len(days):
        return result
    available = np.array([due[d] for d in days])
    shape = (len(days), panel.shape[1])
    close, amount, size = np.full((3, *shape), np.nan)
    member = np.zeros(shape, dtype=bool)
    prices = panel.fields["raw_close"] * panel.fields["mp"] / panel.fields["mp"][:1]
    amounts = panel.derived("amount")
    for j, cal in enumerate(columns):
        valid = np.flatnonzero(active[:, j])
        labels = panel.session_days[valid, j]
        pos = np.searchsorted(days, labels)
        first = np.flatnonzero(np.r_[True, labels[1:] != labels[:-1]])
        if not len(valid):
            continue
        totals = np.add.reduceat(amounts[valid, j], first)
        last = np.r_[first[1:] - 1, len(valid) - 1]
        complete = np.isin(panel.bar_closes[valid[last], j], panel._session_ends(cal))
        rows, index = valid[last[complete]], pos[last[complete]]
        close[index, j] = prices[rows, j]
        member[index, j] = panel.eligible[rows, j]
        amount[index, j] = totals[complete]
        if panel.shares is not None:
            size[index, j] = panel.derived("size")[rows, j]
        np.maximum.at(available, index, panel.close_times[rows])

    # A market-wide daily observation is only visible once all contributing
    # closes have arrived. Each instrument's lookback uses its own sessions.
    available = np.maximum.accumulate(available)
    held = pd.DataFrame(close).ffill().to_numpy()
    returns = np.full_like(held, np.nan)
    returns[1:] = held[1:] / held[:-1] - 1
    for cal, schedule in groups.items():
        own = np.flatnonzero(np.isin(days, schedule))
        if not len(own):
            continue
        cols = columns == cal
        period = panel.truncate(len(own))
        period.fields["close"] = close[own]
        period.member = member[own]
        daily_amount = np.where(period.member, amount[own], np.nan)
        daily_size = size[own] if panel.shares is not None else F.op_mean(daily_amount, 30, min_periods=10)
        period._derived = {"returns": returns[own], "size": daily_size, "amount": daily_amount}
        pos = np.searchsorted(available[own], panel.close_times, side="right") - 1
        for name, values in styles.price_styles(period).items():
            result[name][:, cols] = np.where((pos[:, None] >= 0) & panel.eligible[:, cols], values[:, cols][pos], np.nan)
    return result
