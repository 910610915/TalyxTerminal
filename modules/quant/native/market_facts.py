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
    """Market sends nanoseconds as decimal text or int64 Parquet columns, freeze bars use integer milliseconds."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, np.integer)):
        iv = int(value)
        return iv // 1_000_000 if abs(iv) >= 10**14 else iv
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


class MarketFactsView:
    """Strictly causal (<= as_of_ms) market & fundamental facts view for 3-arg ``select_universe(as_of, candidates, facts)``.

    Every property and history slice strictly filters ``knownAt <= as_of_ms`` so zero future data
    is ever reachable during universe selection.
    """

    def __init__(
        self,
        *,
        as_of_ms: int,
        visible_ids: tuple[str, ...],
        bar_frames: dict[str, pd.DataFrame],
        shares: dict[str, float],
        is_st: dict[str, bool],
        fx: dict[str, float],
    ) -> None:
        self._as_of_ms = int(as_of_ms)
        self.as_of = pd.Timestamp(self._as_of_ms, unit="ms", tz="UTC")
        self._visible_ids = tuple(visible_ids)
        self._bar_frames = bar_frames
        self._field_cache: dict[str, pd.DataFrame] = {}
        self.shares = pd.Series(
            [shares.get(iid, np.nan) for iid in self._visible_ids],
            index=list(self._visible_ids),
            dtype=np.float64,
        )
        self.is_st = pd.Series(
            [bool(is_st.get(iid, False)) for iid in self._visible_ids],
            index=list(self._visible_ids),
            dtype=bool,
        )
        self.fx = pd.Series(
            [float(fx.get(iid, 1.0)) for iid in self._visible_ids],
            index=list(self._visible_ids),
            dtype=np.float64,
        )
        latest_close = pd.Series(
            [
                float(bar_frames[iid]["close"].iloc[-1])
                if iid in bar_frames and not bar_frames[iid].empty
                else np.nan
                for iid in self._visible_ids
            ],
            index=list(self._visible_ids),
            dtype=np.float64,
        )
        self.market_cap = latest_close * self.shares * self.fx

    def _build_field(self, field: str) -> pd.DataFrame:
        if field in self._field_cache:
            return self._field_cache[field]
        cols: dict[str, pd.Series] = {}
        for iid in self._visible_ids:
            df = self._bar_frames.get(iid)
            if df is None or df.empty or field not in df.columns:
                continue
            time_col = "closeAt" if "closeAt" in df.columns else "time"
            idx = pd.to_datetime(df[time_col].to_numpy(dtype=np.int64), unit="ms", utc=True)
            vals = pd.to_numeric(df[field], errors="coerce").to_numpy(dtype=np.float64)
            s = pd.Series(vals, index=idx)
            if s.index.has_duplicates:
                s = s[~s.index.duplicated(keep="last")]
            cols[iid] = s
        if not cols:
            out = pd.DataFrame(index=pd.DatetimeIndex([], tz="UTC"), columns=list(self._visible_ids), dtype=np.float64)
        else:
            out = pd.DataFrame(cols).sort_index().reindex(columns=list(self._visible_ids))
        self._field_cache[field] = out
        return out

    @property
    def close(self) -> pd.DataFrame:
        return self._build_field("close")

    @property
    def open(self) -> pd.DataFrame:
        return self._build_field("open")

    @property
    def high(self) -> pd.DataFrame:
        return self._build_field("high")

    @property
    def low(self) -> pd.DataFrame:
        return self._build_field("low")

    @property
    def volume(self) -> pd.DataFrame:
        return self._build_field("volume")

    @property
    def turnover(self) -> pd.DataFrame:
        return self._build_field("turnover")

    def history(self, field: str = "close", window: int | None = None) -> pd.DataFrame:
        frame = self._build_field(field)
        return frame.tail(int(window)) if window is not None and window > 0 else frame


_FLOAT_SHARE_KINDS = frozenset({"float", "free_float", "tradable", "circulating"})


def _parse_extra_series(
    extra_payload: dict | None,
    *,
    value_keys: tuple[str, ...],
    exclude_float_share_kinds: bool = False,
) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Build causal (sorted_known_ms, best_idx, values) release tables keyed by instrumentId / symbol."""
    out: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    if not isinstance(extra_payload, dict):
        return out
    by_inst = extra_payload.get("byInstrument") if isinstance(extra_payload.get("byInstrument"), dict) else extra_payload
    if not isinstance(by_inst, dict):
        return out
    for key, item in by_inst.items():
        rows = item.get("rows") if isinstance(item, dict) else (item if isinstance(item, list) else None)
        if not rows:
            continue
        if exclude_float_share_kinds:
            non_float = [
                r for r in rows
                if isinstance(r, dict) and str(r.get("kind") or "").strip().lower() not in _FLOAT_SHARE_KINDS
            ]
            if non_float:
                rows = non_float
        known_list: list[int] = []
        val_list: list[float] = []
        invert = bool(item.get("invert")) if isinstance(item, dict) else False
        for row in rows:
            if not isinstance(row, dict):
                continue
            k_raw = row.get("knownAt") or row.get("effectiveAt") or row.get("closeAt") or row.get("date") or row.get("label")
            k_ms = instant_ms(k_raw)
            if k_ms is None:
                continue
            val = None
            for vk in value_keys:
                if vk in row and row[vk] is not None:
                    val = row[vk]
                    break
            if val is None:
                continue
            try:
                fval = float(val)
            except (TypeError, ValueError):
                continue
            if not np.isfinite(fval):
                continue
            if invert and fval > 0.0:
                fval = 1.0 / fval
            known_list.append(int(k_ms))
            val_list.append(fval)
        if not known_list:
            continue
        sorted_k, best = _release_table(np.asarray(known_list, dtype=np.int64))
        vals_arr = np.asarray(val_list, dtype=np.float64)
        out[str(key)] = (sorted_k, best, vals_arr)
    return out


class CandidateHistory:
    """Materialize only the code, identity, last known bar, and causal MarketFactsView at a worker's decision instant."""

    def __init__(self, bars, info, *, extras: dict | None = None, base_currency: str = "USD"):
        self._series = {}
        self._instruments = {item["instrumentId"]: item for item in info["instruments"]}
        self._base_currency = str(base_currency or "USD").upper()
        self._intervals = {}
        if info.get("members") and not (info.get("requested") or {}).get("index", {}).get("at"):
            for row in info["members"]["rows"]:
                self._intervals.setdefault(row["instrumentId"], []).append(row)
        for iid, frame in bars.groupby("instrumentId", sort=False):
            if iid not in self._instruments:
                continue
            ordered = frame.sort_values(["time", "knownAt"]).reset_index(drop=True)
            self._series[iid] = (*_release_table(ordered["knownAt"]), ordered)
        extras_map = extras or {}
        self._shares = _parse_extra_series(
            extras_map.get("shares"),
            value_keys=("shares", "totalShares", "floatShares", "value"),
            exclude_float_share_kinds=True,
        )
        self._st = _parse_extra_series(
            extras_map.get("st"),
            value_keys=("isSt", "is_st", "st", "value"),
        )
        self._fx = _parse_extra_series(
            extras_map.get("fx"),
            value_keys=("close", "rate", "value"),
        )

    @staticmethod
    def _latest_from_table(table: tuple[np.ndarray, np.ndarray, np.ndarray] | None, as_of_ms: int) -> float | None:
        if table is None:
            return None
        sorted_k, best, vals = table
        pos = int(best[np.searchsorted(sorted_k, as_of_ms, side="right")])
        if pos < 0:
            return None
        return float(vals[pos])

    def _lookup_extra(self, store: dict, iid: str, inst: dict, as_of_ms: int) -> float | None:
        for key in (iid, inst.get("column"), inst.get("displaySymbol"), inst.get("symbol")):
            if key and str(key) in store:
                return self._latest_from_table(store[str(key)], as_of_ms)
        return None

    def _fx_rate_for(self, inst: dict, as_of_ms: int) -> float:
        ccy = str(inst.get("currency") or inst.get("quote") or self._base_currency).upper()
        if ccy in ("USDT", "USDC") and self._base_currency == "USD":
            ccy = "USD"
        if not ccy or ccy == self._base_currency:
            return 1.0
        for cand in (f"FX:{ccy}_{self._base_currency}", f"{ccy}{self._base_currency}", f"{ccy}/{self._base_currency}"):
            val = self._latest_from_table(self._fx.get(cand), as_of_ms)
            if val is not None and val > 0.0:
                return val
        for cand in (f"FX:{self._base_currency}_{ccy}", f"{self._base_currency}{ccy}", f"{self._base_currency}/{ccy}"):
            val = self._latest_from_table(self._fx.get(cand), as_of_ms)
            if val is not None and val > 0.0:
                return 1.0 / val
        return 1.0

    def facts_at(self, as_of_ms: int, visible_ids: tuple[str, ...]) -> MarketFactsView:
        bar_frames: dict[str, pd.DataFrame] = {}
        shares_map: dict[str, float] = {}
        st_map: dict[str, bool] = {}
        fx_map: dict[str, float] = {}
        for iid in visible_ids:
            inst = self._instruments.get(iid) or {}
            if iid in self._series:
                _sorted_k, _best, frame = self._series[iid]
                causal = frame[frame["knownAt"] <= as_of_ms]
                bar_frames[iid] = causal
            sh = self._lookup_extra(self._shares, iid, inst, as_of_ms)
            if sh is not None:
                shares_map[iid] = sh
            st_val = self._lookup_extra(self._st, iid, inst, as_of_ms)
            st_map[iid] = bool(st_val and st_val > 0.5)
            fx_map[iid] = self._fx_rate_for(inst, as_of_ms)
        return MarketFactsView(
            as_of_ms=as_of_ms,
            visible_ids=visible_ids,
            bar_frames=bar_frames,
            shares=shares_map,
            is_st=st_map,
            fx=fx_map,
        )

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
        """Call only in the user-code worker. Supports both 2-arg (as_of, candidates) and 3-arg (as_of, candidates, facts)."""
        import inspect

        records = self.at(as_of_ms)
        allowed = {record["instrumentId"]: None for record in records}
        ts = pd.Timestamp(as_of_ms, unit="ms", tz="UTC")
        sig = inspect.signature(callback)
        params = list(sig.parameters.values())
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_varargs or len(positional) >= 3:
            facts = self.facts_at(as_of_ms, tuple(allowed.keys()))
            chosen = callback(ts, records, facts)
        else:
            chosen = callback(ts, records)
        if not isinstance(chosen, (list, tuple, set)) or any(not isinstance(i, str) or i not in allowed for i in chosen):
            raise ValueError(t("select_universe must return instrument IDs from the visible candidates."))
        if len(set(chosen)) != len(chosen):
            raise ValueError(t("select_universe returned duplicate instrument IDs."))
        selected = set(chosen)
        return tuple(iid for iid in allowed if iid in selected)
