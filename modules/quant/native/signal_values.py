"""Decision-time reads of immutable signal versions. History has no expiry filter."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .i18n import t
from .market_facts import trading_segments


def align_signal_values(frame: pd.DataFrame, decision_ns: np.ndarray,
                        aliases: dict[str, int], n_columns: int, *, available_ns: np.ndarray | None = None,
                        first_open_ns: int | None = None) -> np.ndarray:
    """Align one field to UTC nanoseconds. validUntil is exclusive.

    An observation without a declared lifetime is usable at its first decision
    only. Do not resurrect observations that predate the consumer's first day.
    A published missing observation supersedes older scores just like a number.
    """
    at = np.asarray(decision_ns, dtype=np.int64)
    result = np.full((len(at), n_columns), np.nan)
    if available_ns is not None:
        available_ns.fill(0)
    if not len(at) or frame.empty:
        return result
    if "availableAt" not in frame or "value" not in frame:
        raise ValueError(t("Signal values must include availability times and scores."))
    key = next((k for k in ("instrument", "symbol") if k in frame), None)
    data = frame.reset_index(drop=True)
    start = pd.to_datetime(data["availableAt"], utc=True, format="ISO8601").dt.as_unit("ns").array.asi8
    if (start == pd.NaT.value).any():
        raise ValueError(t("Signal availability times cannot be empty."))
    end = None
    if "validUntil" in data:
        end = pd.to_datetime(data["validUntil"], utc=True, format="ISO8601").dt.as_unit("ns").array.asi8
    values = data["value"].to_numpy(dtype=float)
    groups = data.groupby(key, sort=False).indices.items() if key else [(None, np.arange(len(data)))]
    day = 86_400_000_000_000
    first = at[0] // day * day if first_open_ns is None else first_open_ns
    for name, indices in groups:
        if key and name not in aliases:
            continue
        order = indices[np.argsort(start[indices], kind="stable")]
        pos = np.searchsorted(start[order], at, side="right") - 1
        chosen = order[np.maximum(pos, 0)]
        once = np.r_[start[chosen[0]] >= first, pos[1:] != pos[:-1]]
        valid = once if end is None else np.where(end[chosen] == pd.NaT.value, once, at < end[chosen])
        visible = np.where((pos >= 0) & valid, values[chosen], np.nan)
        target = aliases[name] if key else slice(None)
        result[:, target] = visible if key else visible[:, None]
        if available_ns is not None:
            known = np.where(np.isfinite(visible), start[chosen], 0)
            available_ns[:, target] = known if key else known[:, None]
    return result


def expiry_ms(panel, j: int) -> np.ndarray:
    """Next scheduled source close after the first usable decision at or after availableAt."""
    cal = panel.calendar_ids[j]
    daily = panel.info.get("timeframe", "1d") == "1d"
    step = int(pd.Timedelta(panel.info.get("timeframe", "1d").replace("d", "D")).value // 1_000_000)
    anchor = np.maximum(panel.bar_closes[:, j], panel.close_times)
    until = anchor + step
    if cal in panel.info.get("calendars", {}):
        sessions = [(a, b) for _, a, b in trading_segments(panel.info["calendars"][cal], daily=daily)]
        if sessions:
            opens, closes = np.array(sessions, dtype=np.int64).T
            seg = np.searchsorted(closes, anchor, side="left")
            in_cal = seg < len(closes)
            s_idx = np.minimum(seg, len(closes) - 1)
            if daily:
                usable = np.where(in_cal, closes[s_idx], anchor)
            else:
                steps = np.maximum(1, (anchor - opens[s_idx] + step - 1) // step)
                bar_close = np.minimum(opens[s_idx] + steps * step, closes[s_idx])
                usable = np.where(in_cal, bar_close, anchor)
            after = np.searchsorted(closes, usable, side="right")
            valid = after < len(closes)
            k = np.minimum(after, len(closes) - 1)
            due = closes[k] if daily else np.minimum(np.maximum(usable, opens[k]) + step, closes[k])
            until = np.where(valid, due, usable + step)
    return until
