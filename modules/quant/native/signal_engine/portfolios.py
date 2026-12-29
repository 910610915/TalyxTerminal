"""Prediction diagnostics and independently funded, overlapping buy-and-hold portfolios."""
from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np

from .. import metrics as M
from .panel import normalize_return_clock

_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()


def _day_iso(epoch_days: int) -> str:
    return date.fromordinal(_EPOCH_ORDINAL + int(epoch_days)).isoformat()


def _extract_tax_rules(panel) -> list[list[tuple[str | None, str | None, float, float]]]:
    """Parse per-column date-effective asymmetric stamp duty rules from frozen Market terms."""
    cols = panel.shape[1]
    rules: list[list[tuple[str | None, str | None, float, float]]] = [[] for _ in range(cols)]
    terms_by_col = getattr(panel, "terms_by_col", None) or {}
    for j, term in terms_by_col.items():
        if not (0 <= j < cols) or not isinstance(term, dict):
            continue
        stock = term.get("stock")
        if not isinstance(stock, dict):
            continue
        for row in stock.get("taxes") or ():
            if not isinstance(row, dict):
                continue
            eff_from = str(row["effectiveFrom"])[:10] if row.get("effectiveFrom") else None
            eff_until = str(row["effectiveUntil"])[:10] if row.get("effectiveUntil") else None
            buy_rate = float(row.get("buyRate") or 0.0)
            sell_rate = float(row.get("sellRate") or 0.0)
            if (buy_rate > 0.0 or sell_rate > 0.0) and np.isfinite(buy_rate) and np.isfinite(sell_rate):
                rules[j].append((eff_from, eff_until, buy_rate, sell_rate))
    return rules


def _tax_rates_on(
    col_rules: list[tuple[str | None, str | None, float, float]],
    day_str: str,
) -> tuple[float, float]:
    buy_r = 0.0
    sell_r = 0.0
    for eff_from, eff_until, b_rate, s_rate in col_rules:
        if eff_from is not None and day_str < eff_from:
            continue
        if eff_until is not None and day_str > eff_until:
            continue
        buy_r += b_rate
        sell_r += s_rate
    return buy_r, sell_r


def _build_price_limit_masks(panel, *, at_open: bool) -> tuple[np.ndarray, np.ndarray]:
    """Build per-bar ``(can_buy, can_sell)`` masks from frozen ``stock.sessions`` limit bounds."""
    rows, cols = panel.shape
    can_buy = np.ones((rows, cols), dtype=bool)
    can_sell = np.ones((rows, cols), dtype=bool)
    terms_by_col = getattr(panel, "terms_by_col", None) or {}
    if not terms_by_col:
        return can_buy, can_sell
    raw_px = panel.fields["raw_open"] if at_open else panel.fields["raw_close"]
    for j, term in terms_by_col.items():
        if not (0 <= j < cols) or not isinstance(term, dict):
            continue
        stock = term.get("stock")
        if not isinstance(stock, dict):
            continue
        sessions = stock.get("sessions") or ()
        if not sessions:
            continue
        bounds_by_day: dict[str, tuple[float | None, float | None]] = {}
        for sess in sessions:
            if not isinstance(sess, dict) or not sess.get("sessionDate"):
                continue
            d_key = str(sess["sessionDate"])[:10]
            lo = sess.get("rawLower")
            hi = sess.get("rawUpper")
            lo_f: float | None = None
            hi_f: float | None = None
            if lo not in (None, ""):
                try:
                    v = float(lo)
                    if np.isfinite(v) and v > 0.0:
                        lo_f = v
                except (TypeError, ValueError):
                    lo_f = None
            if hi not in (None, ""):
                try:
                    v = float(hi)
                    if np.isfinite(v) and v > 0.0:
                        hi_f = v
                except (TypeError, ValueError):
                    hi_f = None
            if lo_f is not None or hi_f is not None:
                bounds_by_day[d_key] = (lo_f, hi_f)
        if not bounds_by_day:
            continue
        for i in range(rows):
            px_r = raw_px[i, j]
            if not np.isfinite(px_r) or px_r <= 0.0:
                continue
            pair = bounds_by_day.get(_day_iso(int(panel.session_days[i, j])))
            if pair is None:
                continue
            lo_f, hi_f = pair
            tol = max(1e-6, 1e-6 * abs(px_r))
            if hi_f is not None and px_r >= hi_f - tol:
                can_buy[i, j] = False
            if lo_f is not None and px_r <= lo_f + tol:
                can_sell[i, j] = False
    return can_buy, can_sell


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


def simulate(
    panel,
    groups,
    *,
    count,
    holding,
    delay,
    return_clock,
    cost_bps,
    borrow_pct,
    include_funding: bool = True,
    include_stamp_duty: bool = True,
    enforce_price_limits: bool = True,
    portfolio_mode: str = "auto",
) -> dict[str, Any]:
    """Mark actual quantities and cash flows at each trading event, then net all fills by name.

    Each group is funded independently. The final account funds the top and bottom
    sleeves equally. Unfilled orders (including limit-up locked buys) leave their
    capital idle. An untradeable exit (suspended or limit-down locked) stays invested
    until a physical trade or a known delisting settlement.
    """
    del portfolio_mode  # All sleeves (G1..Gn and L/S) are simulated jointly; headline selection is in evaluator.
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

    is_perp = panel.is_perpetual_mask()
    funding_events = (getattr(panel, "funding_events", None) or {}) if include_funding else {}
    funding_times: dict[int, np.ndarray] = {
        j: np.asarray([ev["time"] for ev in evs], dtype=np.int64)
        for j, evs in funding_events.items()
    }
    tax_rules = _extract_tax_rules(panel) if include_stamp_duty else [[] for _ in range(cols)]
    has_any_tax = any(bool(r) for r in tax_rules)
    can_buy, can_sell = _build_price_limit_masks(panel, at_open=at_open) if enforce_price_limits else (
        np.ones((rows, cols), dtype=bool), np.ones((rows, cols), dtype=bool),
    )

    # Order the arrivals once. A holiday in another time zone never shortens a batch.
    signal_rows, symbols = np.nonzero((groups >= 0) & (start < rows))
    by_time = np.argsort(start[signal_rows, symbols], kind="stable")
    signal_rows, symbols = signal_rows[by_time], symbols[by_time]
    bounds = np.searchsorted(start[signal_rows, symbols], np.arange(rows + 1))
    members = np.column_stack([(groups == g).sum(axis=1) for g in range(count)])
    both = (members[:, 0] > 0) & (members[:, -1] > 0)

    top_idx = count - 1
    qty = np.zeros((count + 1, cols))
    due = np.zeros_like(qty)
    releases: dict[int, np.ndarray] = {}
    nav = np.ones(count + 1)
    active = np.zeros_like(nav, dtype=bool)
    mark = np.zeros(cols)
    income = np.zeros(cols)
    borrow_at = np.zeros(cols, dtype=np.int64)
    funding_at = np.full(cols, -1, dtype=np.int64)

    net = np.full((rows, count + 1), np.nan)
    ls_gross, ls_turnover, ls_broker, ls_borrow, ls_funding, ls_stamp = np.full((6, rows), np.nan)
    top_gross, top_turnover, top_broker, top_funding, top_stamp = np.full((5, rows), np.nan)
    funding_mark_fallback = False
    limit_blocked_buys = 0
    limit_blocked_sells = 0

    for i in range(rows):
        prior = nav.copy()
        charges_all = np.zeros(count + 1)
        stamp_all = np.zeros(count + 1)
        funding_all = np.zeros(count + 1)
        traded_all = np.zeros(count + 1)
        interest = 0.0
        if i in releases:
            due += releases.pop(i)
        section = slice(bounds[i], bounds[i + 1])
        source, sym = signal_rows[section], symbols[section]
        live = available[i] | settlement[i]
        for at in np.unique(times[i, live]):
            at_i = int(at)
            mask = live & (times[i] == at_i)
            ids = np.flatnonzero(mask)
            px = price[i, ids]

            # 1. Stock borrow fee (ONLY on non-perpetual short positions on sleeve -1).
            elapsed = (at_i - borrow_at[ids]) / 86_400_000
            non_perp = ~is_perp[ids]
            fee = float(np.sum(np.maximum(-qty[-1, ids], 0.0) * non_perp * mark[ids] * elapsed) * borrow_pct / 36500.0)
            borrow_at[ids] = at_i
            interest += fee
            nav[-1] -= fee

            # 2. Perpetual bidirectional funding settlement over strictly (funding_at[j], at_i].
            if funding_events:
                for pos_k, j_col in enumerate(ids):
                    j = int(j_col)
                    prev_t = int(funding_at[j])
                    evs = funding_events.get(j)
                    if evs and prev_t >= 0 and at_i > prev_t and np.any(qty[:, j] != 0.0):
                        ft_arr = funding_times[j]
                        lo_ev = int(np.searchsorted(ft_arr, prev_t, side="right"))
                        hi_ev = int(np.searchsorted(ft_arr, at_i, side="right"))
                        if hi_ev > lo_ev:
                            fx_ij = float(panel.fx[i, j])
                            fallback_px = float(px[pos_k])
                            for ev_idx in range(lo_ev, hi_ev):
                                ev = evs[ev_idx]
                                ev_mark = ev["mark"]
                                if ev_mark is not None and np.isfinite(fx_ij) and fx_ij > 0.0:
                                    notional_px = float(ev_mark) * fx_ij
                                else:
                                    notional_px = fallback_px
                                    funding_mark_fallback = True
                                # Positive rate: long (qty > 0) pays, short (qty < 0) receives.
                                paid = qty[:, j] * notional_px * float(ev["rate"])
                                nav -= paid
                                funding_all += paid
                    funding_at[j] = at_i

            # 3. Mark-to-market & cash distributions.
            nav += qty[:, ids] @ (px - mark[ids] + cash[i, ids] - income[ids])
            mark[ids], income[ids] = px, cash[i, ids]

            # 4. Delisting settlements (override price-limit locks and clear due/qty).
            delta = np.zeros_like(qty)
            live_non_settle: list[int] = []
            for j_col in ids:
                j = int(j_col)
                if settlement[i, j]:
                    settled_qty = qty[:, j].copy()
                    qty[:, j] = 0.0
                    due[:, j] = 0.0
                    delta[:, j] = -settled_qty
                else:
                    live_non_settle.append(j)

            # 5. Entries & same-bar cohort rollover (unified with price-limit locks).
            # Expiring `due` and incoming cohort shares in the same direction roll over
            # internally (`delta = 0`) without phantom market trades; only residual market
            # buys require `can_buy` and residual market sells require `can_sell`.
            enter = mask[sym] & available[i, sym] & panel.member[i, sym]
            s, c = source[enter], sym[enter]
            want_by_target: dict[int, np.ndarray] = {}
            want_total = np.zeros_like(qty)
            if len(c):
                g = groups[s, c]
                weight = 1.0 / members[s, g]
                legs = np.where(g == top_idx, 0.5, np.where(g == 0, -0.5, 0.0)) * both[s]
                c_can_buy = can_buy[i, c]
                c_can_sell = can_sell[i, c]
                grp_has_due = due[g, c] > 0.0
                grp_ok = c_can_buy | grp_has_due
                ls_has_due = np.where(legs > 0.0, due[-1, c] > 0.0, np.where(legs < 0.0, due[-1, c] < 0.0, False))
                ls_ok = np.where(
                    legs > 0.0,
                    c_can_buy | ls_has_due,
                    np.where(legs < 0.0, c_can_sell | ls_has_due, False),
                )
                if not np.all(grp_ok):
                    limit_blocked_buys += int(np.sum(~grp_ok))
                if np.any((legs < 0.0) & ~ls_ok):
                    limit_blocked_sells += int(np.sum((legs < 0.0) & ~ls_ok))
                grp_weight = np.where(grp_ok, weight, 0.0)
                ls_weight = np.where(ls_ok, weight * legs, 0.0)

                slice_demand = np.zeros(count + 1)
                np.add.at(slice_demand, g, grp_weight)
                slice_demand[-1] = float(np.sum(np.abs(ls_weight)))
                non_due_qty = qty.copy()
                if live_non_settle:
                    non_due_qty[:, live_non_settle] -= due[:, live_non_settle]
                gross_non_due = np.abs(non_due_qty) @ mark
                pre_room = np.maximum(0.0, nav - gross_non_due)
                pre_cap = np.divide(pre_room, slice_demand, out=np.zeros_like(pre_room), where=slice_demand > 0.0)
                base_budget = np.maximum(0.0, np.minimum(nav / holding, pre_cap))

                for target in np.unique(end[s, c]):
                    t_int = int(target)
                    chosen = end[s, c] == target
                    js = c[chosen]
                    w_arr = np.zeros_like(qty)
                    np.add.at(w_arr, (g[chosen], js), grp_weight[chosen])
                    np.add.at(w_arr[-1], js, ls_weight[chosen])
                    w_arr[:, js] *= base_budget[:, None] / mark[js]
                    want_by_target[t_int] = w_arr
                    want_total += w_arr

            # 5a. Roll same-sign overlap between `due` and `want_total`, then execute permitted residual exits.
            roll = np.zeros_like(qty)
            for j in live_non_settle:
                d_col = due[:, j]
                w_col = want_total[:, j]
                same_sign = (d_col * w_col) > 0.0
                r_col = np.where(same_sign, np.sign(d_col) * np.minimum(np.abs(d_col), np.abs(w_col)), 0.0)
                roll[:, j] = r_col
                rem_d = d_col - r_col
                sell_ok = bool(can_sell[i, j])
                buy_ok = bool(can_buy[i, j])
                if not sell_ok and np.any(rem_d > 0.0):
                    limit_blocked_sells += 1
                if not buy_ok and np.any(rem_d < 0.0):
                    limit_blocked_buys += 1
                exec_mask = ((rem_d > 0.0) & sell_ok) | ((rem_d < 0.0) & buy_ok)
                exec_d = np.where(exec_mask, rem_d, 0.0)
                due[:, j] = np.where(exec_mask, 0.0, rem_d)
                qty[:, j] -= exec_d
                delta[:, j] -= exec_d

            # 5b. Execute permitted residual entries `rem_w = want_total - roll`, capped to post-exit room.
            if len(c):
                rem_w = want_total - roll
                for j_col in np.unique(c):
                    j = int(j_col)
                    rw_col = rem_w[:, j]
                    if not bool(can_buy[i, j]):
                        blocked_long = rw_col > 0.0
                        if np.any(blocked_long):
                            limit_blocked_buys += int(np.sum(blocked_long))
                            rem_w[:, j] = np.where(blocked_long, 0.0, rw_col)
                            rw_col = rem_w[:, j]
                    if not bool(can_sell[i, j]):
                        blocked_short = rw_col < 0.0
                        if np.any(blocked_short):
                            limit_blocked_sells += int(np.sum(blocked_short))
                            rem_w[:, j] = np.where(blocked_short, 0.0, rw_col)

                gross_held = np.abs(qty) @ mark
                room = np.maximum(0.0, nav - gross_held)
                inc_demand = np.abs(rem_w) @ mark
                scale = np.where(
                    inc_demand > room,
                    np.divide(room, inc_demand, out=np.zeros_like(room), where=inc_demand > 0.0),
                    1.0,
                )
                exec_w = rem_w * scale[:, None]
                actual_w = roll + exec_w
                delta += exec_w
                qty += exec_w

                if len(want_by_target) == 1:
                    t_only = next(iter(want_by_target))
                    if t_only < rows:
                        if t_only not in releases:
                            releases[t_only] = np.zeros_like(qty)
                        releases[t_only] += actual_w
                else:
                    ratio = np.divide(actual_w, want_total, out=np.zeros_like(actual_w), where=np.abs(want_total) > 0.0)
                    for t_int, w_arr in want_by_target.items():
                        if t_int < rows:
                            if t_int not in releases:
                                releases[t_int] = np.zeros_like(qty)
                            releases[t_int] += w_arr * ratio

            # 6. Trading cost + historical date-effective asymmetric stamp duty across ALL sleeves.
            volume = np.abs(delta) @ mark
            active |= volume > 0.0
            traded_all += volume
            costs = volume * cost_bps / 1e4
            charges_all += costs

            stamp_evt = np.zeros(count + 1)
            if has_any_tax:
                buy_rates = np.zeros(len(ids), dtype=np.float64)
                sell_rates = np.zeros(len(ids), dtype=np.float64)
                for pos_k, j_col in enumerate(ids):
                    j = int(j_col)
                    if tax_rules[j]:
                        b_r, s_r = _tax_rates_on(tax_rules[j], _day_iso(int(panel.session_days[i, j])))
                        buy_rates[pos_k] = b_r
                        sell_rates[pos_k] = s_r
                if np.any(buy_rates > 0.0) or np.any(sell_rates > 0.0):
                    d_ids = delta[:, ids]
                    m_ids = mark[ids]
                    stamp_evt = (
                        (np.maximum(d_ids, 0.0) * m_ids) @ buy_rates
                        + (np.maximum(-d_ids, 0.0) * m_ids) @ sell_rates
                    )
                    stamp_all += stamp_evt

            nav -= costs + stamp_evt
            nav = np.maximum(0.0, nav)

        valid = active & (prior > 0.0)
        net[i, valid] = nav[valid] / prior[valid] - 1.0
        if valid[-1]:
            ls_turnover[i] = traded_all[-1] / prior[-1]
            ls_broker[i] = charges_all[-1] / prior[-1]
            ls_borrow[i] = interest / prior[-1]
            ls_funding[i] = funding_all[-1] / prior[-1]
            ls_stamp[i] = stamp_all[-1] / prior[-1]
            ls_gross[i] = net[i, -1] + ls_broker[i] + ls_borrow[i] + ls_funding[i] + ls_stamp[i]
        if valid[top_idx]:
            top_turnover[i] = traded_all[top_idx] / prior[top_idx]
            top_broker[i] = charges_all[top_idx] / prior[top_idx]
            top_funding[i] = funding_all[top_idx] / prior[top_idx]
            top_stamp[i] = stamp_all[top_idx] / prior[top_idx]
            top_gross[i] = net[i, top_idx] + top_broker[i] + top_funding[i] + top_stamp[i]

    return {
        "groupReturns": net[:, :-1],
        "longShortGross": ls_gross,
        "longShortNet": net[:, -1],
        "dailyTurnover": ls_turnover,
        "tradingCost": ls_broker,
        "borrowCost": ls_borrow,
        "fundingCost": ls_funding,
        "stampDutyCost": ls_stamp,
        "topGroupGross": top_gross,
        "topGroupNet": net[:, top_idx],
        "topGroupTurnover": top_turnover,
        "topGroupTradingCost": top_broker,
        "topGroupFundingCost": top_funding,
        "topGroupStampDutyCost": top_stamp,
        "fundingMarkFallback": funding_mark_fallback,
        "limitBlockedBuys": limit_blocked_buys,
        "limitBlockedSells": limit_blocked_sells,
    }
