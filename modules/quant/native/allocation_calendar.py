"""Allocation calendar planning and decision-time market status."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .i18n import t

PERIOD_CODE = {"daily": "D", "weekly": "W-FRI", "monthly": "M", "quarterly": "Q", "yearly": "Y"}
STALE_DAYS = 20


def primary_dates(observed, calendars, sessions):
    """Include missed scheduled sessions within actual primary coverage, never auxiliary-only dates."""
    if not len(observed) or not sessions:
        return observed
    expected = set()
    for calendar in set(calendars.values()):
        if calendar in sessions:
            expected.update(sessions[calendar]["sessions"])
    days = pd.to_datetime(sorted(expected))
    return observed.union(days[(days >= observed[0]) & (days <= observed[-1])])


def _naive_ts(value: pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo is not None else ts



def close_stamps(index, calendars, sessions, timing=None):
    """Close of the last scheduled primary market. Late releases cannot move it."""
    if sessions:
        closes = {cal: pd.Series({pd.Timestamp(k): span[1] for k, span in sessions[cal]["sessions"].items()})
                  for cal in set(calendars.values())}
    elif timing:
        closes = timing
    else:
        # Untimed notebook tables have no timestamp and cannot admit timed inputs.
        return None
    return pd.DataFrame(closes).reindex(index).max(axis=1)


def calendar_masks(index, columns, calendars, sessions):
    if not sessions:
        return {a: np.ones(len(index), dtype=bool) for a in columns}
    by_cal = {key: index.isin(pd.to_datetime(list(sessions[key]["sessions"]))) for key in set(calendars.values())}
    return {a: by_cal[calendars[a]] for a in columns}


def select_rebalance_schedule(index, traded_mask, frequency, first_pos, *, calendars=None,
                              delisted_dates=None, sessions=None, member=None):
    """Plan using calendar sessions only. Unexpected gaps cannot move a decision backward."""
    if len(index) < 2:
        return []
    periods = index.to_period(PERIOD_CODE[frequency])
    columns = list(traded_mask.columns) if traded_mask is not None else []
    own = calendar_masks(index, columns, calendars, sessions or {})
    common = np.ones(len(index), dtype=bool)
    for a in columns:
        removed = np.zeros(len(index), dtype=bool)
        if a in (delisted_dates or {}):
            removed |= index > _naive_ts(delisted_dates[a])
        if member is not None:
            removed |= ~member[a].to_numpy()
        common &= own[a] | removed
    if columns:
        common &= np.logical_or.reduce(list(own.values()))
    positions = np.flatnonzero(common)
    schedule = []
    last_start = -1
    for key in periods.unique():
        inside = np.flatnonzero(periods == key)
        planned = inside[common[inside]]
        after = positions[positions > inside[-1]]
        if not len(planned) and not len(after):
            continue
        decision = int(planned[-1] if len(planned) else after[0])
        if decision + 1 < first_pos or decision < last_start:
            continue
        later = positions[positions > decision]
        if not len(later):
            continue
        start = int(later[0])
        notice = None
        if not len(planned) or start > decision + 1:
            notice = t("Rebalance deferred to the next common trading session on {date}.",
                       date=str(index[start].date()))
        schedule.append({"decisionPos": decision, "effectivePos": start, "deferralNotice": notice})
        last_start = start
    return schedule


def _detect_stale_at(
    traded_mask: pd.DataFrame | None,
    pos: int,
    *,
    calendars: dict[str, str] | None = None,
    cal_active: dict[str, np.ndarray] | None = None,
    sessions=None,
) -> set[str]:
    """Identify assets with >= STALE_DAYS consecutive missing trading days on their OWN calendarId ending at ``pos``."""
    if traded_mask is None or traded_mask.empty or pos < 0:
        return set()
    active_map = cal_active if cal_active is not None else calendar_masks(traded_mask.index, traded_mask.columns, calendars, sessions)
    stale: set[str] = set()
    for col in traded_mask.columns:
        name = str(col)
        own_cal = active_map[name]
        traded_col = traded_mask[col].to_numpy(dtype=bool)
        missing = 0
        for row_i in range(pos, -1, -1):
            if not own_cal[row_i]:
                continue
            if traded_col[row_i]:
                break
            missing += 1
            if missing >= STALE_DAYS:
                stale.add(name)
                break
    return stale
