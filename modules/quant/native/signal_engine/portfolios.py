"""Prediction diagnostics and independently funded, overlapping buy-and-hold portfolios."""
from __future__ import annotations

import numpy as np

from .. import metrics as M
from .panel import normalize_return_clock


def groups_for(signal, count):
    """Midranks preserve ties. Missing scores and undersized sections never enter a group."""
    ranks = M.rank_rows(signal)
    n = np.isfinite(signal).sum(axis=1, keepdims=True)
    bins = np.floor((ranks - 0.5) * count / np.maximum(n, 1))
    differentiated = np.ptp(np.where(np.isfinite(ranks), ranks, (n + 1) / 2), axis=1, keepdims=True) > 0
    return np.where((n >= count) & differentiated & np.isfinite(bins), bins, -1).astype(np.int16)


def _means(values, groups, count):
    good = (groups >= 0) & np.isfinite(values)
    rows = np.arange(len(values))[:, None]
    ids = (rows * count + groups)[good]
    n = np.bincount(ids, minlength=len(values) * count)
    sums = np.bincount(ids, weights=values[good], minlength=len(n))
    return np.divide(sums, n, where=n > 0, out=np.full_like(sums, np.nan, dtype=float)).reshape(-1, count)


def diagnostics(panel, groups, forward, count):
    labels = _means(forward, groups, count)
    spread = labels[:, -1] - labels[:, 0]
    close, _, cash, _ = panel.economic_prices()
    # Rebase each observation to its event price. Earlier prices discount subsequent distributions.
    path = []
    for offset in range(-5, 21):
        a = slice(max(0, -offset), max(0, len(close) - max(0, offset)))
        b = slice(max(0, offset), max(0, len(close) + min(0, offset)))
        with np.errstate(divide="ignore", invalid="ignore"):
            event = (close[b] + cash[b] - cash[a]) / close[a] - 1
        means = _means(event, groups[a], count)
        path.append({"offset": offset, **{f"G{g + 1}": M.mean(means[:, g]) for g in range(count)}})
    return {"eventPath": path, "spread": M.mean(spread), "pairedSpreads": int(np.isfinite(spread).sum()),
            "forward": [{"group": f"G{g + 1}", "mean": M.mean(labels[:, g]),
                         "observations": int(np.isfinite(labels[:, g]).sum())} for g in range(count)]}


def simulate(panel, groups, *, count, holding, delay, return_clock, cost_bps, borrow_pct):
    """Mark actual quantities and cash flows at each trading event, then net all fills by name.

    Each group is funded independently. The final account funds the top and bottom
    sleeves equally. Unfilled orders leave their capital idle. An untradeable exit
    stays invested until a physical trade or a known delisting settlement.
    """
    rows, cols = panel.shape
    start, end = panel.trade_schedule(return_clock, delay, holding)
    close, opened, cash, held = panel.economic_prices()
    at_open = normalize_return_clock(return_clock) == "next_open_to_next_open"
    times = panel.bar_opens if at_open else panel.bar_closes
    price = opened if at_open else close
    vol_bearing = panel.volume_bearing_mask()
    vol_ok = np.where(vol_bearing[None, :], np.isfinite(panel.fields["volume"]) & (panel.fields["volume"] > 0), True)
    available = (price > 0) & vol_ok
    settlement = np.zeros_like(available)
    times, price = times.copy(), price.copy()
    for j, name in enumerate(panel.columns):
        if name in panel.delisted_last_bar:
            event = panel.delisted_ms[j]
            k = int(np.searchsorted(panel.close_times, event))
            settlement[k, j] = True
            times[k, j], price[k, j] = event, held[panel.delisted_last_bar[name], j]
            available[k:, j] = False
    # Order the arrivals once. A holiday in another time zone never shortens a batch.
    signal_rows, symbols = np.nonzero((groups >= 0) & (start < rows))
    by_time = np.argsort(start[signal_rows, symbols], kind="stable")
    signal_rows, symbols = signal_rows[by_time], symbols[by_time]
    bounds = np.searchsorted(start[signal_rows, symbols], np.arange(rows + 1))
    members = np.column_stack([(groups == g).sum(axis=1) for g in range(count)])
    both = (members[:, 0] > 0) & (members[:, -1] > 0)
    qty = np.zeros((count + 1, cols))
    due = np.zeros_like(qty)
    releases = {}
    nav = np.ones(count + 1)
    active = np.zeros_like(nav, dtype=bool)
    mark = np.zeros(cols)
    income = np.zeros(cols)
    borrow_at = np.zeros(cols, dtype=np.int64)
    net = np.full((rows, count + 1), np.nan)
    gross, turnover, broker, borrow = np.full((4, rows), np.nan)
    for i in range(rows):
        prior = nav.copy()
        charges = traded = interest = 0.0
        if i in releases:
            due += releases.pop(i)
        section = slice(bounds[i], bounds[i + 1])
        source, sym = signal_rows[section], symbols[section]
        live = available[i] | settlement[i]
        for at in np.unique(times[i, live]):
            mask = live & (times[i] == at)
            ids = np.flatnonzero(mask)
            px = price[i, ids]
            elapsed = (at - borrow_at[ids]) / 86_400_000
            fee = np.sum(np.maximum(-qty[-1, ids], 0) * mark[ids] * elapsed) * borrow_pct / 36500
            borrow_at[ids] = at
            interest += fee
            nav[-1] -= fee
            nav += qty[:, ids] @ (px - mark[ids] + cash[i, ids] - income[ids])
            mark[ids], income[ids] = px, cash[i, ids]
            expired = np.where(settlement[i, ids], qty[:, ids], due[:, ids])
            qty[:, ids] -= expired
            due[:, ids] = 0
            delta = np.zeros_like(qty)
            delta[:, ids] = -expired
            enter = mask[sym] & available[i, sym] & panel.member[i, sym]
            s, c = source[enter], sym[enter]
            if len(c):
                g = groups[s, c]
                # Budget only the new cohort. Existing quantities are never rebalanced.
                weight = 1.0 / members[s, g]
                legs = np.where(g == count - 1, 0.5, np.where(g == 0, -0.5, 0.0)) * both[s]
                slice_demand = np.zeros(count + 1)
                np.add.at(slice_demand, g, weight)
                slice_demand[-1] = float(np.sum(np.abs(weight * legs)))
                gross_held = np.abs(qty) @ mark
                room = np.maximum(0.0, nav - gross_held)
                cap = np.divide(room, slice_demand, out=np.zeros_like(room), where=slice_demand > 0.0)
                budget = np.maximum(0.0, np.minimum(nav / holding, cap))
                for target in np.unique(end[s, c]):
                    chosen = end[s, c] == target
                    js = c[chosen]
                    amounts = np.zeros_like(qty)
                    np.add.at(amounts, (g[chosen], js), weight[chosen])
                    np.add.at(amounts[-1], js, (weight * legs)[chosen])
                    amounts[:, js] *= budget[:, None] / mark[js]
                    delta += amounts
                    qty += amounts
                    if target < rows:
                        if target not in releases:
                            releases[target] = np.zeros_like(qty)
                        releases[target] += amounts
            volume = np.abs(delta) @ mark
            active |= volume > 0
            traded += volume[-1]
            costs = volume * cost_bps / 1e4
            charges += costs[-1]
            nav -= costs
            nav = np.maximum(0, nav)
        valid = active & (prior > 0)
        net[i, valid] = nav[valid] / prior[valid] - 1
        if valid[-1]:
            turnover[i] = traded / prior[-1]
            broker[i] = charges / prior[-1]
            borrow[i] = interest / prior[-1]
            gross[i] = net[i, -1] + broker[i] + borrow[i]
    return {"groupReturns": net[:, :-1], "longShortGross": gross, "longShortNet": net[:, -1],
            "dailyTurnover": turnover, "tradingCost": broker, "borrowCost": borrow}
