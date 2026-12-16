"""Clock and identity rules shared by consumers of frozen Market facts."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .i18n import t


def trading_segments(clock, *, daily=False):
    """Verified [open, close) intervals in milliseconds, excluding intraday breaks."""
    breaks = {} if daily else clock.get("breaks", {})
    for day, (start, end) in sorted(clock["sessions"].items()):
        for pause, resume in breaks.get(day, ()):
            yield day, start, pause
            start = resume
        yield day, start, end


def _release_table(known_at):
    stamps = np.asarray(known_at, dtype=np.int64)
    order = np.argsort(stamps, kind="stable")
    return stamps[order], np.r_[-1, np.maximum.accumulate(order)]


def released_indices(known_at, decisions):
    """Latest observation in chronological rows released by each decision, or -1.

    A late publication of yesterday's close must not supersede today's close.
    """
    sorted_stamps, best = _release_table(known_at)
    return best[np.searchsorted(sorted_stamps, decisions, side="right")]


def instant_ms(value) -> int | None:
    """Market sends nanoseconds as decimal text, freeze columns use integer milliseconds."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value) // 1_000_000
    if not isinstance(value, (str, pd.Timestamp)):
        raise ValueError(t("Invalid frozen timestamp {value}.", value=repr(value)))
    return pd.Timestamp(value).value // 1_000_000


def column_aliases(instruments, columns):
    """Only names with one owner can select a column, even after a venue collision."""
    owners = {str(c): {i} for i, c in enumerate(columns)}
    positions = {str(c): i for i, c in enumerate(columns)}
    for item in instruments:
        column = item.get("column") or item.get("displaySymbol") or item["instrumentId"]
        if column not in positions:
            continue
        idx = positions[column]
        for alias in (item.get("instrumentId"), item.get("displaySymbol"), item.get("symbol"), *item.get("inputs", [])):
            if alias:
                owners.setdefault(alias, set()).add(idx)
        if item.get("venueId"):
            for key in ("symbol", "displaySymbol"):
                if item.get(key):
                    owners.setdefault(f"{item['venueId']}:{item[key]}", set()).add(idx)
    return {alias: next(iter(indices)) for alias, indices in owners.items() if len(indices) == 1}


class CandidateHistory:
    """Materialize only the code, identity and last known bar at a worker's decision instant."""

    def __init__(self, bars, info):
        self._series = {}
        self._instruments = {item["instrumentId"]: item for item in info["instruments"]}
        self._intervals = {}
        if info["members"] and not info["requested"]["index"].get("at"):
            for row in info["members"]["rows"]:
                self._intervals.setdefault(row["instrumentId"], []).append(row)
        for iid, frame in bars.groupby("instrumentId", sort=False):
            if iid not in self._instruments:
                continue
            ordered = frame.sort_values(["time", "knownAt"]).reset_index(drop=True)
            self._series[iid] = (*_release_table(ordered["knownAt"]), ordered)

    def at(self, as_of_ms: int) -> tuple[dict, ...]:
        from vocabulary.trading_day import trading_day_iso

        visible = []
        for iid, inst in self._instruments.items():
            if iid not in self._series:
                continue
            sorted_stamps, best, frame = self._series[iid]
            pos = int(best[np.searchsorted(sorted_stamps, as_of_ms, side="right")])
            if pos < 0:
                continue
            day = trading_day_iso(as_of_ms - 1, inst["timezone"], inst["dayStart"], unit="ms")
            if inst.get("listedFrom") is not None and inst["listedFrom"] > as_of_ms:
                continue
            stop = inst.get("delistedAt") or inst.get("retiredAt")
            if stop is not None and stop <= as_of_ms:
                continue
            row = frame.iloc[pos]
            if self._intervals and not any(
                r["start"] <= day and (not r["end"] or day <= r["end"]) and instant_ms(r["knownAt"]) <= as_of_ms
                for r in self._intervals.get(iid, ())
            ):
                continue
            period = next((c for c in inst["codes"] if (not c["start"] or c["start"] <= day)
                           and (not c["end"] or day <= c["end"])), None)
            if not period and inst["identityVersion"] == 2:
                continue
            visible.append({"instrumentId": iid, "venueId": inst["venueId"],
                            "symbol": period["code"] if period else inst["symbol"],
                            "sessionDate": row["sessionDate"], "knownAt": int(row["knownAt"]),
                            **{name: float(row[name]) for name in ("open", "high", "low", "close", "volume")}})
        return tuple(visible)

    def select(self, as_of_ms: int, callback) -> tuple[str, ...]:
        """Call only in the user-code worker. A callback cannot amend the allowed set."""
        records = self.at(as_of_ms)
        allowed = {record["instrumentId"]: None for record in records}
        chosen = callback(pd.Timestamp(as_of_ms, unit="ms", tz="UTC"), records)
        if not isinstance(chosen, (list, tuple, set)) or any(not isinstance(i, str) or i not in allowed for i in chosen):
            raise ValueError(t("select_universe must return instrument IDs from the visible candidates."))
        if len(set(chosen)) != len(chosen):
            raise ValueError(t("select_universe returned duplicate instrument IDs."))
        selected = set(chosen)
        return tuple(iid for iid in allowed if iid in selected)
