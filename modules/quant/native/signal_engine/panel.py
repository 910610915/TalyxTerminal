"""Stage 1 (Inputs) of the unified Signal Research 3-stage engine.

Implements:
- Loading from unified global read-only freeze (`bars.parquet` + `info.json` + optional extras)
- Exact float64 `mp`/`mv` adjustment coordinates and real `$vwap` (never `(H+L+C)/3`)
- Unique filtering rules:
  - Delisting (`delistedAt`/`retiredAt`): forward return settles at last valid close <= delistedAt,
    immediately removed from `member` afterward (zero `ffill` continuation).
  - Per-symbol `calendarId` suspension (never across peers' union).
  - Long stale (`>= 20` trading days on own calendar without data): removed from `member`.
  - Configurable IPO / new-listing filter (default 60 trading days).
  - Cross-sectional low-liquidity filter (default bottom 20% by 20-bar dollar volume).
- Explicit return clock switch: `close_to_close` (default) vs `next_open_to_next_open`.
"""
from __future__ import annotations

import warnings
from copy import copy
from typing import Any

import numpy as np
import pandas as pd

from .. import formula as F
from ..market_facts import column_aliases, trading_segments
from ..market_facts import instant_ms as _parse_optional_ms

STALE_TRADING_DAYS = 20
DEFAULT_NEW_LISTING_DAYS = 60
DEFAULT_LIQUIDITY_WINDOW = 20
DEFAULT_ILLIQUID_PERCENTILE = 0.20
RETURN_CLOCKS = ("close_to_close", "next_open_to_next_open")


def normalize_return_clock(clock: str | None) -> str:
    """Normalize return clock identifier (`open_to_open` accepted as alias for `next_open_to_next_open`)."""
    raw = (clock or "close_to_close").strip().lower()
    if raw == "close_to_close":
        return "close_to_close"
    if raw in ("next_open_to_next_open", "open_to_open"):
        return "next_open_to_next_open"
    raise ValueError(f"Unsupported returnClock: {clock!r}; expected 'close_to_close' or 'next_open_to_next_open'.")


def parse_industry_extra(
    extra: Any,
    dates: pd.DatetimeIndex,
    columns: list[str],
    info: dict[str, Any] | None = None,
    *,
    close_times: np.ndarray | None = None,
) -> pd.DataFrame | None:
    """Convert frozen ``industry`` extra (DataFrame/Series/dict or ``DataFreezeStore.read_extra`` JSON) to wide DataFrame."""
    if extra is None:
        return None
    if isinstance(extra, (pd.DataFrame, pd.Series)):
        return _industry_frame(extra, dates, columns)
    if isinstance(extra, dict) and "byInstrument" not in extra and "items" not in extra:
        return _industry_frame(extra, dates, columns)
    if not isinstance(extra, dict):
        return _industry_frame(extra, dates, columns)

    t_len, n_cols = len(dates), len(columns)
    if t_len == 0 or n_cols == 0:
        return None
    col_map = column_aliases((info or {}).get("instruments", []), columns)
    bar_ms = (
        np.asarray(close_times, dtype=np.int64)
        if close_times is not None
        else (dates.as_unit("ns").asi8 // 1_000_000)
    )
    rows_by_col: dict[int, list[dict[str, Any]]] = {}
    by_inst = extra.get("byInstrument")
    if isinstance(by_inst, dict) and by_inst:
        for key, items in by_inst.items():
            c_idx = col_map.get(str(key))
            if isinstance(items, str):
                if c_idx is not None:
                    rows_by_col.setdefault(c_idx, []).append({"name": items})
                continue
            for row in items or []:
                if not isinstance(row, dict):
                    continue
                target = c_idx if c_idx is not None else col_map.get(str(row.get("instrumentId") or row.get("symbol") or ""))
                if target is not None:
                    rows_by_col.setdefault(target, []).append(row)
    elif isinstance(extra.get("items"), list):
        for row in extra["items"]:
            if not isinstance(row, dict):
                continue
            target = col_map.get(str(row.get("instrumentId") or row.get("symbol") or row.get("column") or ""))
            if target is not None:
                rows_by_col.setdefault(target, []).append(row)

    grid = np.full((t_len, n_cols), None, dtype=object)
    any_filled = False
    for c_idx, items in rows_by_col.items():
        level_at = np.full(t_len, np.inf)

        def _sort_key(r: dict[str, Any]) -> int:
            ms = _parse_optional_ms(r.get("knownAt") or r.get("from") or r.get("date"))
            return -1 if ms is None else ms

        for row in sorted(items, key=_sort_key):
            label = row.get("name") or row.get("industry") or row.get("sector") or row.get("code")
            if label is None or str(label).strip() == "":
                continue
            label_s = str(label).strip()
            mask = np.ones(len(bar_ms), dtype=bool)
            known = _parse_optional_ms(row.get("knownAt"))
            if known is not None:
                mask &= bar_ms >= known
            start = _parse_optional_ms(row.get("start") or row.get("from") or row.get("date"))
            end = _parse_optional_ms(row.get("end") or row.get("until"))
            labels = dates.as_unit("ms").asi8
            if start is not None:
                mask &= labels >= start
            if end is not None:
                mask &= labels <= (end + 86_399_999 if row.get("end") else end)
            level = int(row["level"]) if isinstance(row.get("level"), (int, np.integer)) else 0
            mask &= level <= level_at
            if mask.any():
                level_at[mask] = level
                grid[mask, c_idx] = label_s
                any_filled = True

    if not any_filled:
        return None
    return pd.DataFrame(grid, index=dates, columns=columns)


def parse_shares_extra(
    extra: Any,
    dates: pd.DatetimeIndex,
    columns: list[str],
    info: dict[str, Any] | None = None,
    *,
    close_times: np.ndarray | None = None,
    ca_extra: dict[str, Any] | None = None,
) -> np.ndarray | None:
    """Convert frozen ``shares`` extra (Arrow Table, DataFrame, ndarray, or legacy JSON) to causal ``(T, N)`` float64 array.

    Accepts all total share kinds (``total``, ``basic``, ``common``, ``shares_outstanding``, ``outstanding``),
    excludes float-only rows, and applies causal split-forward adjustment via ``info['factors']`` / ``ca_extra``
    using exchange-local date comparison (matching ``fundamentals.effective_pit_shares``).
    """
    from ..fundamentals import (
        _FLOAT_SHARE_KINDS,
        MS_TO_NS,
        ShareObservation,
        _extract_actions_maps,
        _inst_timezone,
        _parse_ts_ns,
        compile_effective_shares_schedule,
    )

    if extra is None:
        return None
    if isinstance(extra, pd.DataFrame):
        if "instrumentId" in extra.columns and "shares" in extra.columns:
            by_inst_df: dict[str, list[dict[str, Any]]] = {}
            iids = extra["instrumentId"].tolist()
            dates_col = extra["date"].tolist() if "date" in extra.columns else [None] * len(iids)
            shares_col = extra["shares"].tolist()
            kinds_col = extra["kind"].tolist() if "kind" in extra.columns else ["total"] * len(iids)
            known_col = extra["knownAt"].tolist() if "knownAt" in extra.columns else dates_col
            for iid, dt_v, sh_v, k_v, kn_v in zip(iids, dates_col, shares_col, kinds_col, known_col, strict=True):
                if iid is None or sh_v is None:
                    continue
                by_inst_df.setdefault(str(iid), []).append({
                    "instrumentId": str(iid),
                    "date": dt_v,
                    "shares": sh_v,
                    "kind": k_v,
                    "knownAt": kn_v,
                })
            extra = {"kind": "shares", "byInstrument": by_inst_df}
        else:
            return extra.reindex(index=dates, columns=columns).to_numpy(dtype=np.float64)
    if isinstance(extra, np.ndarray):
        return np.asarray(extra, dtype=np.float64)
    if hasattr(extra, "column_names") and hasattr(extra, "to_pydict"):
        cols = extra.to_pydict()
        by_inst_tbl: dict[str, list[dict[str, Any]]] = {}
        iids = cols.get("instrumentId") or []
        dates_col = cols.get("date") or []
        shares_col = cols.get("shares") or []
        kinds_col = cols.get("kind") or ["total"] * len(iids)
        known_col = cols.get("knownAt") or dates_col
        for iid, dt_v, sh_v, k_v, kn_v in zip(iids, dates_col, shares_col, kinds_col, known_col, strict=True):
            if iid is None or sh_v is None:
                continue
            by_inst_tbl.setdefault(str(iid), []).append({
                "instrumentId": str(iid),
                "date": dt_v,
                "shares": sh_v,
                "kind": k_v,
                "knownAt": kn_v,
            })
        extra = {"kind": "shares", "byInstrument": by_inst_tbl}
    if not isinstance(extra, dict):
        return None

    t_len, n_cols = len(dates), len(columns)
    if t_len == 0 or n_cols == 0:
        return None
    instruments = (info or {}).get("instruments") or []
    calendars = (info or {}).get("calendars") or {}
    col_map = column_aliases(instruments, columns)
    col_iid: dict[int, str] = {}
    inst_tz_by_id: dict[str, str] = {}
    for inst in instruments:
        if not isinstance(inst, dict) or not inst.get("instrumentId"):
            continue
        iid = str(inst["instrumentId"])
        inst_tz_by_id[iid] = _inst_timezone(inst, calendars)
        c_idx = col_map.get(iid)
        if c_idx is None:
            c_idx = col_map.get(str(inst.get("column") or ""))
        if c_idx is not None:
            col_iid[c_idx] = iid
    splits_map, _ = _extract_actions_maps(ca_extra, (info or {}).get("factors"), inst_tz_by_id)

    bar_ms = (
        np.asarray(close_times, dtype=np.int64)
        if close_times is not None
        else (dates.as_unit("ns").asi8 // 1_000_000)
    )
    bar_ns = bar_ms * MS_TO_NS
    rows_by_col: dict[int, list[dict[str, Any]]] = {}
    by_inst = extra.get("byInstrument")
    if isinstance(by_inst, dict) and by_inst:
        for key, items in by_inst.items():
            c_idx = col_map.get(str(key))
            if isinstance(items, (int, float, np.integer, np.floating)) and not isinstance(items, bool):
                if c_idx is not None:
                    rows_by_col.setdefault(c_idx, []).append({"shares": float(items)})
                continue
            for row in items or []:
                if not isinstance(row, dict):
                    continue
                target = c_idx if c_idx is not None else col_map.get(str(row.get("instrumentId") or row.get("symbol") or ""))
                if target is not None:
                    rows_by_col.setdefault(target, []).append(row)
    elif isinstance(extra.get("items"), list):
        for row in extra["items"]:
            if not isinstance(row, dict):
                continue
            target = col_map.get(str(row.get("instrumentId") or row.get("symbol") or row.get("column") or ""))
            if target is not None:
                rows_by_col.setdefault(target, []).append(row)
    else:
        for key, val in extra.items():
            c_idx = col_map.get(str(key))
            if c_idx is not None and isinstance(val, (int, float, np.integer, np.floating)) and not isinstance(val, bool):
                rows_by_col.setdefault(c_idx, []).append({"shares": float(val)})

    grid = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    for c_idx, items in rows_by_col.items():
        use_items = [
            r for r in items
            if str(r.get("kind") or "").strip().lower() not in _FLOAT_SHARE_KINDS
        ]
        iid = col_iid.get(c_idx, "")
        tz_name = inst_tz_by_id.get(iid, "UTC")
        col_splits = splits_map.get(iid, ())
        obs_list: list[ShareObservation] = []
        static_val: float | None = None
        for row in use_items:
            raw_v = row.get("shares") if row.get("shares") is not None else row.get("value")
            if raw_v is None or isinstance(raw_v, bool):
                continue
            try:
                val = float(raw_v)
            except (TypeError, ValueError):
                continue
            if not (np.isfinite(val) and val > 0.0):
                continue
            dt_ns = _parse_ts_ns(row.get("date") or row.get("knownAt"), tz_name=tz_name)
            k_ns = _parse_ts_ns(row.get("knownAt") or row.get("date"), tz_name=tz_name)
            if dt_ns is None or k_ns is None:
                static_val = val
            else:
                obs_list.append(
                    ShareObservation(
                        date_ns=dt_ns,
                        shares=val,
                        kind=str(row.get("kind") or "total"),
                        known_at_ns=k_ns,
                    )
                )
        if static_val is not None:
            grid[:, c_idx] = static_val
        if obs_list:
            sched = compile_effective_shares_schedule(
                obs_list, col_splits, tz_name=tz_name, reporting_cadence=None
            )
            if sched.starts_ns:
                starts_arr = np.asarray(sched.starts_ns, dtype=np.int64)
                vals_arr = np.asarray(sched.eff_shares, dtype=np.float64)
                pos = np.searchsorted(starts_arr, bar_ns, side="right") - 1
                valid_pos = pos >= 0
                if valid_pos.any():
                    grid[valid_pos, c_idx] = vals_arr[pos[valid_pos]]

    return grid if np.isfinite(grid).any() else None


def _industry_frame(industry, dates: pd.DatetimeIndex, columns: list[str]) -> pd.DataFrame | None:
    if industry is None:
        return None
    if isinstance(industry, pd.DataFrame):
        return industry.reindex(index=dates, columns=columns)
    if isinstance(industry, pd.Series):
        vals = industry.reindex(columns).tolist()
        return pd.DataFrame([vals] * len(dates), index=dates, columns=columns)
    if isinstance(industry, dict):
        vals = [industry.get(col) for col in columns]
        return pd.DataFrame([vals] * len(dates), index=dates, columns=columns)
    arr = np.asarray(industry, dtype=object)
    if arr.ndim == 1:
        arr = np.broadcast_to(arr, (len(dates), len(columns)))
    return pd.DataFrame(np.array(arr, dtype=object), index=dates, columns=columns)


class SignalPanel:
    """Unified wide `(T, N)` bar panel with member/delisting/calendar/filter masks."""

    def __init__(
        self,
        labels: np.ndarray,
        columns: list[str],
        fields: dict[str, np.ndarray],
        member: np.ndarray,
        info: dict[str, Any],
        *,
        industry=None,
        shares: np.ndarray | None = None,
        library: dict[str, np.ndarray] | None = None,
        open_times: np.ndarray | None = None,
        close_times: np.ndarray | None = None,
        calendar_ids: list[str] | None = None,
        bar_opens: np.ndarray | None = None,
        bar_closes: np.ndarray | None = None,
        session_days: np.ndarray | None = None,
        adjustment: str = "raw",
        delisted_ms: list[int | None] | None = None,
        listed_ms: list[int | None] | None = None,
        source_names: list[str] | None = None,
        venue_ids: list[str] | None = None,
        asset_classes: list[str] | None = None,
    ):
        self.labels = np.asarray(labels, dtype=np.int64)
        self.columns = list(columns)
        self.fields = {k: np.asarray(v, dtype=np.float64) for k, v in fields.items()}
        self.raw_member = np.asarray(member, dtype=bool).copy()
        self.info = dict(info)
        self.dates = pd.to_datetime(self.labels, unit="ms", utc=True)
        self.industry = _industry_frame(industry, self.dates, self.columns)
        self.shares = None if shares is None else np.asarray(shares, dtype=np.float64)
        self.library = {k: np.asarray(v, dtype=np.float64) for k, v in (library or {}).items()}
        self.open_times = self.labels.copy() if open_times is None else np.asarray(open_times, dtype=np.int64)
        self.close_times = self.labels.copy() if close_times is None else np.asarray(close_times, dtype=np.int64)

        self.bar_opens = np.broadcast_to(self.open_times[:, None], self.shape) if bar_opens is None else bar_opens
        self.bar_closes = np.broadcast_to(self.close_times[:, None], self.shape) if bar_closes is None else bar_closes
        self.session_days = (np.broadcast_to(self.labels[:, None] // 86_400_000, self.shape)
                             if session_days is None else session_days)
        self.adjustment = adjustment
        self.fx = np.ones(self.shape)
        instruments = info.get("instruments") or []
        by_col = {item.get("column") or item.get("displaySymbol") or item.get("instrumentId"): item for item in instruments}
        self.calendar_ids = calendar_ids or [str((by_col.get(c) or {}).get("calendarId") or "24_7") for c in self.columns]
        self.delisted_ms = delisted_ms if delisted_ms is not None else [
            _parse_optional_ms((by_col.get(c) or {}).get("delistedAt") or (by_col.get(c) or {}).get("retiredAt"))
            for c in self.columns
        ]
        self.listed_ms = listed_ms if listed_ms is not None else [
            _parse_optional_ms((by_col.get(c) or {}).get("listedAt") or (by_col.get(c) or {}).get("listedFrom"))
            for c in self.columns
        ]
        self.source_names = source_names or [str((by_col.get(c) or {}).get("source") or "") for c in self.columns]
        self.venue_ids = venue_ids or [str((by_col.get(c) or {}).get("venueId") or "") for c in self.columns]
        self.asset_classes = asset_classes or [str((by_col.get(c) or {}).get("assetClass") or "") for c in self.columns]

        self._derived: dict[str, np.ndarray] = {}
        self._cache: dict[Any, Any] = {}
        self.stale_removed: dict[str, int] = {}
        self.delisted_last_bar: dict[str, int] = {}
        self.fundamentals_meta: dict[str, Any] | None = None
        self.member = self._build_effective_member()
        self.eligible = self.member

    @property
    def shape(self) -> tuple[int, int]:
        return self.fields["close"].shape

    @property
    def annualization(self) -> int:
        return int(self.info.get("annualization") or 252)

    @property
    def trading_days(self):
        """The cross-section follows its last contributing physical close."""
        def compute():
            physical = np.where(np.isfinite(self.fields["raw_close"]), self.bar_closes, -1)
            return self.session_days[np.arange(len(self.labels)), physical.argmax(axis=1)]
        return self.cached("trading_days", compute)

    @property
    def size_is_proxy(self) -> bool:
        return self.shares is None

    def cached(self, key, compute):
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    def _calendar_active_rows(self) -> dict[str, np.ndarray]:
        """Scheduled bars in the common panel, respecting each market's breaks."""
        def compute():
            active = {}
            for cal in set(self.calendar_ids):
                clock = self.info.get("calendars", {}).get(cal)
                if clock is None:
                    # In-memory tables can attest only to observed trading rows.
                    cols = np.asarray(self.calendar_ids) == cal
                    active[cal] = np.isfinite(self.fields["close"][:, cols]).any(axis=1)
                elif self.info.get("timeframe", "1d") == "1d":
                    active[cal] = np.isin(self.dates.strftime("%Y-%m-%d"), list(clock["sessions"]))
                else:
                    spans = [(a, b) for _, a, b in trading_segments(clock)]
                    opens, closes = np.asarray(spans).T
                    inside = np.searchsorted(opens, self.labels, side="right")
                    ended = np.searchsorted(closes, self.labels, side="right")
                    step = pd.Timedelta(self.info["timeframe"]).value // 1_000_000
                    active[cal] = (inside > ended) & ((self.labels - opens[inside - 1]) % step == 0)
            return active
        return self.cached("active_sessions", compute)

    def _session_ends(self, cal):
        def compute():
            clock = self.info.get("calendars", {}).get(cal)
            if clock:
                return np.sort([b for a, b in clock["sessions"].values()])
            days = self.labels // 86_400_000
            return self.close_times[self._calendar_active_rows()[cal] & np.r_[days[:-1] != days[1:], True]]
        return self.cached(("session_ends", cal), compute)

    def _build_effective_member(self) -> np.ndarray:
        """Apply delisting cutoff and TRAILING >= 20 trading-day own-calendar stale removal to `raw_member`."""
        t_len = len(self.labels)
        member = self.raw_member.copy()
        finite_close = np.isfinite(self.fields["close"])

        for j, col in enumerate(self.columns):
            # 1. True delisting (delistedAt / retiredAt): immediately out of member after delistedAt.
            delist_ts = self.delisted_ms[j]
            if delist_ts is not None and len(self.close_times) and delist_ts <= self.close_times[-1]:
                after = self.close_times > delist_ts
                member[after, j] = False
                valid_before = np.flatnonzero(finite_close[:, j] & ~after)
                if len(valid_before):
                    self.delisted_last_bar[col] = int(valid_before[-1])

            # Count completed sessions, including wholly missing days and excluding intraday gaps.
            ends = self._session_ends(self.calendar_ids[j])
            count = np.searchsorted(ends, self.close_times, side="right")
            traded = np.searchsorted(ends, self.bar_closes[:, j]) + 1
            latest = np.maximum.accumulate(np.where(finite_close[:, j], traded, 0))
            stale = (latest > 0) & (count - latest >= STALE_TRADING_DAYS)
            member[:, j] &= (latest > 0) & ~stale
            if t_len and stale[-1]:
                self.stale_removed[col] = t_len - int(np.argmax(~stale[::-1])) if not stale.all() else 0
        return member

    @classmethod
    def from_bars(
        cls,
        bars: pd.DataFrame,
        info: dict[str, Any],
        *,
        industry=None,
        shares: np.ndarray | None = None,
        library: dict[str, np.ndarray] | None = None,
        adjustment: str = "split_dividend",
    ) -> SignalPanel:
        """Build a unified ``SignalPanel`` from frozen ``bars.parquet`` + ``info.json``."""
        instruments = info.get("instruments") or []
        columns = [item.get("column") or item.get("displaySymbol") or item["instrumentId"] for item in instruments]
        if not columns and "column" in bars.columns:
            columns = sorted(bars["column"].astype(str).unique().tolist())

        if bars.duplicated(["label", "column"]).any() or len(columns) != len(set(columns)):
            raise ValueError("Duplicate freeze columns or bars.")
        labels = np.unique(bars["label"].to_numpy(dtype=np.int64))
        rows = np.searchsorted(labels, bars["label"].to_numpy(dtype=np.int64))
        where = {name: idx for idx, name in enumerate(columns)}
        cols = bars["column"].astype(str).map(where).to_numpy()
        keep = ~pd.isna(cols)
        rows, cols = rows[keep], cols[keep].astype(int)
        shape = (len(labels), len(columns))

        def _grid(col_name: str, default: float = np.nan) -> np.ndarray:
            arr = np.full(shape, default, dtype=np.float64)
            if col_name in bars.columns:
                arr[rows, cols] = pd.to_numeric(bars[col_name], errors="coerce").to_numpy(dtype=np.float64)[keep]
            return arr

        raw_open = _grid("open")
        raw_high = _grid("high")
        raw_low = _grid("low")
        raw_close = _grid("close")
        raw_volume = _grid("volume")
        raw_turnover = _grid("turnover")
        # Default missing mp/mv to NaN before ffill so delisted/holiday trailing cells inherit last real multiplier!
        mp_raw = _grid("mp", default=np.nan)
        mv_raw = _grid("mv", default=np.nan)
        mp_ff = pd.DataFrame(mp_raw).ffill().fillna(1.0).to_numpy(dtype=np.float64)
        mv_ff = pd.DataFrame(mv_raw).ffill().fillna(1.0).to_numpy(dtype=np.float64)

        if adjustment not in {"raw", "split", "split_dividend"}:
            raise ValueError(f"Unsupported price adjustment: {adjustment}")
        if (mp_ff <= 0).any() or (mv_ff <= 0).any():
            raise ValueError("Adjustment multipliers must be positive.")

        fields = {
            "open": raw_open,
            "high": raw_high,
            "low": raw_low,
            "close": raw_close,
            "volume": raw_volume,
            "raw_open": raw_open,
            "raw_high": raw_high,
            "raw_low": raw_low,
            "raw_close": raw_close,
            "raw_volume": raw_volume,
            "turnover": raw_turnover,
            "mp": mp_ff,
            "mv": mv_ff,
        }
        for bar_col, field_key in (
            ("buyVolume", "buy_volume"),
            ("sellVolume", "sell_volume"),
            ("delta", "delta"),
            ("spread", "spread"),
        ):
            if bar_col in bars.columns:
                fields[field_key] = _grid(bar_col)
        if "buy_volume" in fields and "sell_volume" in fields and "delta" not in fields:
            fields["delta"] = fields["buy_volume"] - fields["sell_volume"]

        if "isMember" in bars.columns:
            member = np.zeros(shape, dtype=bool)
            member[rows, cols] = bars["isMember"].to_numpy(dtype=bool)[keep]
        else:
            have = np.isfinite(raw_close)
            first = np.where(have.any(axis=0), have.argmax(axis=0), shape[0])
            member = np.arange(shape[0])[:, None] >= first[None, :]

        def times(name, other):
            values = _grid(name) if name in bars else _grid(other)
            return np.where(np.isfinite(values), values, labels[:, None]).astype(np.int64)

        opened = times("openAt", "time")
        closed = times("closeAt", "knownAt")
        known = np.maximum(closed, times("knownAt", "closeAt"))
        # A cross-section is emitted once, after all its contributing bars are available.
        # Each security retains its own physical trading clock and local session.
        have = np.isfinite(raw_close)
        close_times = np.maximum.accumulate(np.where(have, known, -1).max(axis=1))
        open_times = np.where(have, opened, np.iinfo(np.int64).max).min(axis=1)
        session_days = np.broadcast_to(labels[:, None] // 86_400_000, shape).copy()
        if "sessionDate" in bars:
            session_days[rows, cols] = np.asarray(bars["sessionDate"], dtype="datetime64[D]").astype("int64")[keep]

        return cls(
            labels=labels,
            columns=columns,
            fields=fields,
            member=member,
            info=info,
            industry=industry,
            shares=shares,
            library=library,
            open_times=open_times,
            close_times=close_times,
            bar_opens=opened, bar_closes=closed,
            session_days=session_days, adjustment=adjustment,
        )

    def price_blocks(self):
        """Evaluate each action regime once. Historical inputs are expressed in that regime's units."""
        if self.adjustment == "raw":
            yield 0, self
            return
        price = self.fields["mp" if self.adjustment == "split_dividend" else "mv"]
        split = self.fields["mv"]
        changes = np.flatnonzero(np.any((np.diff(price, axis=0) != 0) | (np.diff(split, axis=0) != 0), axis=1)) + 1
        if not len(changes):
            yield 0, self
            return
        start = 0
        for end in [*changes, len(price)]:
            block = self.truncate(end)
            p_scale = price[:end] / price[start]
            for field in ("open", "high", "low", "close"):
                block.fields[field] = self.fields[field][:end] * p_scale
            block.fields["volume"] = self.fields["volume"][:end] * (split[start] / split[:end])
            block.adjustment = "raw"
            yield start, block
            start = end

    def on_prices(self, evaluate):
        out = np.full(self.shape, np.nan)
        for start, block in self.price_blocks():
            out[start:len(block.labels)] = evaluate(block)[start:]
        return out

    def _formula_tables(
        self,
        needed: set[str],
        *,
        row_start: int = 0,
        row_end: int | None = None,
        col_indices: np.ndarray | None = None,
        price_scale: np.ndarray | None = None,
        split_scale: np.ndarray | None = None,
    ) -> dict[str, pd.DataFrame]:
        t_len, _ = self.shape
        r0 = row_start
        r1 = t_len if row_end is None else row_end
        dates = self.dates[r0:r1]
        cols = self.columns if col_indices is None else [self.columns[int(j)] for j in col_indices]

        def _slice(arr: np.ndarray) -> np.ndarray:
            sub = arr[r0:r1]
            return sub if col_indices is None else sub[:, col_indices]

        fields_to_build = [fld for fld in needed if fld not in F.CLASSIFICATION]
        if not fields_to_build:
            fields_to_build = ["$close"]

        out: dict[str, pd.DataFrame] = {}
        lib_map: dict[str, np.ndarray] | None = None
        for fld in fields_to_build:
            if fld in ("$open", "$high", "$low", "$close"):
                arr = _slice(self.fields[fld[1:]])
                if price_scale is not None:
                    arr = arr * price_scale
            elif fld == "$volume":
                arr = _slice(self.fields["volume"])
                if split_scale is not None:
                    arr = arr * split_scale
            elif fld == "$turnover":
                arr = _slice(self.fields.get("turnover", np.full(self.shape, np.nan)))
            elif fld in (
                "$buy_volume",
                "$sell_volume",
                "$delta",
                "$spread",
                "$open_interest",
                "$long_short_account_ratio",
                "$top_trader_account_ratio",
                "$top_trader_position_ratio",
                "$taker_volume",
            ):
                key = fld[1:]
                arr = _slice(self.fields.get(key, np.full(self.shape, np.nan)))
            elif fld.startswith("$derived."):
                arr = _slice(self.fields.get(fld[1:], np.full(self.shape, np.nan)))
            elif fld in F.FUNDAMENTAL_FIELDS or fld.startswith("$raw_fin."):
                arr = _slice(self.fields.get(fld[1:], np.full(self.shape, np.nan)))
            elif fld == "$vwap":
                arr = _slice(self.derived("vwap"))
                if price_scale is not None:
                    arr = arr * price_scale
            elif fld in ("$amount", "$size"):
                arr = _slice(self.derived(fld[1:]))
            elif fld == "$shares":
                if self.shares is None:
                    continue
                arr = _slice(self.shares)
            elif fld.startswith("$lib."):
                if lib_map is None:
                    lib_map = {}
                    for name, val in self.library.items():
                        lib_map[f"$lib.{name}"] = val
                        safe = name.replace(" ", "_")
                        if safe != name:
                            lib_map[f"$lib.{safe}"] = val
                if fld not in lib_map:
                    continue
                arr = _slice(lib_map[fld])
            else:
                continue
            out[fld] = pd.DataFrame(arr, index=dates, columns=cols)
        if not out:
            out["$close"] = pd.DataFrame(_slice(self.fields["close"]), index=dates, columns=cols)
        return out

    def formula(self, expression: str) -> np.ndarray:
        tree = F.parse(expression)
        nodes = list(F._walk(tree))
        calls = [node.value for node in nodes if node.kind == "call"]
        needed = set(F.leaves(tree))

        def _eval_full() -> np.ndarray:
            context = F.Context(self._formula_tables(needed), industry=self.industry, eligible=self.eligible)
            return F.evaluate(expression, context).to_numpy(dtype=float)

        if (
            self.adjustment == "raw"
            or not any(F.OPERATORS[name].kind in ("ts", "series") for name in calls)
            or not (needed & {"$open", "$high", "$low", "$close", "$volume", "$vwap"})
        ):
            return _eval_full()

        price = self.fields["mp" if self.adjustment == "split_dividend" else "mv"]
        split = self.fields["mv"]
        needs_price = bool(needed & {"$open", "$high", "$low", "$close", "$vwap"})
        needs_split = "$volume" in needed
        changed_mask = np.zeros((max(len(price) - 1, 0), price.shape[1]), dtype=bool)
        if len(price) > 1:
            if needs_price:
                changed_mask |= np.diff(price, axis=0) != 0
            if needs_split:
                changed_mask |= np.diff(split, axis=0) != 0
        if not changed_mask.any():
            return _eval_full()

        has_cross = any(F.OPERATORS[name].kind == "cs" or name == "ChangeInstrument" for name in calls)
        has_unbounded = any(name in ("EMA", "TResample") for name in calls)
        back = None if has_unbounded else int(F._back(tree, expression))
        out = np.full(self.shape, np.nan, dtype=np.float64)

        def _eval_window(start: int, end: int, col_indices: np.ndarray | None) -> np.ndarray:
            win_start = 0 if back is None else max(0, start - back)
            p_scale = None
            if needs_price:
                p_slice = price[win_start:end] if col_indices is None else price[win_start:end, col_indices]
                p_ref = price[start] if col_indices is None else price[start, col_indices]
                p_scale = p_slice / p_ref
            s_scale = None
            if needs_split:
                s_slice = split[win_start:end] if col_indices is None else split[win_start:end, col_indices]
                s_ref = split[start] if col_indices is None else split[start, col_indices]
                s_scale = s_ref / s_slice
            tables = self._formula_tables(
                needed,
                row_start=win_start,
                row_end=end,
                col_indices=col_indices,
                price_scale=p_scale,
                split_scale=s_scale,
            )
            ind = None
            if self.industry is not None:
                ind = self.industry.iloc[win_start:end] if col_indices is None else self.industry.iloc[win_start:end, col_indices]
            elig = None
            if self.eligible is not None:
                elig = self.eligible[win_start:end] if col_indices is None else self.eligible[win_start:end, col_indices]
            context = F.Context(tables, industry=ind, eligible=elig)
            vals = F._Evaluator(context, expression).eval_frame(tree).replace([np.inf, -np.inf], np.nan).to_numpy(dtype=float)
            return vals[start - win_start:]

        if not has_cross:
            groups: dict[tuple[int, ...], list[int]] = {}
            for j in range(self.shape[1]):
                key = tuple((np.flatnonzero(changed_mask[:, j]) + 1).tolist())
                groups.setdefault(key, []).append(j)
            for change_rows, cols_list in groups.items():
                col_idx = np.asarray(cols_list, dtype=np.intp)
                if not change_rows:
                    tables = self._formula_tables(needed, col_indices=col_idx)
                    context = F.Context(tables)
                    vals = F._Evaluator(context, expression).eval_frame(tree).replace([np.inf, -np.inf], np.nan).to_numpy(dtype=float)
                    out[:, col_idx] = vals
                else:
                    start = 0
                    for end in (*change_rows, len(price)):
                        out[start:end, col_idx] = _eval_window(start, end, col_idx)
                        start = end
        else:
            changes = np.flatnonzero(changed_mask.any(axis=1)) + 1
            start = 0
            for end in [*changes, len(price)]:
                out[start:end] = _eval_window(start, end, None)
                start = end

        full_context = F.Context(self._formula_tables(needed), industry=self.industry, eligible=self.eligible)
        return F.warmed(self.frame(out), tree, expression, full_context).to_numpy(dtype=float)

    def training_labels(self, expression):
        """Only the training target permits Ref to read a future bar."""
        ahead = F.reach(F.parse(expression, ahead=True), expression)["ahead"]
        labels = np.full(self.shape, np.nan)
        settlement = np.full(len(self.labels), np.iinfo(np.int64).max, dtype=np.int64)
        for start, block in self.price_blocks():
            if len(block.labels) <= ahead:
                continue
            region = slice(max(0, start - ahead), len(block.labels) - ahead)
            context = F.Context(block.tables(), industry=block.industry, eligible=block.eligible)
            values = F.evaluate(expression, context, ahead=True).to_numpy(dtype=float)
            labels[region] = values[region]
        settlement[:-ahead] = self.close_times[ahead:]
        return labels, settlement

    def styles(self):
        from .daily import daily_styles

        return self.cached("daily_styles", lambda: daily_styles(self))

    def derived(self, name: str) -> np.ndarray:
        if name in self._derived:
            return self._derived[name]
        f = self.fields
        if name == "vwap":
            value = F.compute_real_vwap(
                f.get("turnover", np.full(self.shape, np.nan)),
                f.get("raw_volume", f["volume"]),
                f.get("raw_close", f["close"]),
                f.get("raw_low", f["low"]),
                f.get("raw_high", f["high"]),
                f["close"],
                source_names=self.source_names,
                venue_ids=self.venue_ids,
                asset_classes=self.asset_classes,
            )
        elif name == "amount":
            turn = f.get("turnover")
            fallback = f.get("raw_close", f["close"]) * f.get("raw_volume", f["volume"])
            if turn is not None:
                value = np.where(np.isfinite(turn) & (turn > 0.0), turn, fallback)
            else:
                value = fallback
            value = value * self.fx
        elif name == "size":
            if self.shares is not None:
                value = f.get("raw_close", f["close"]) * self.shares * self.fx
            else:
                value = F.op_mean(self.derived("amount"), 30, min_periods=10)
        elif name == "shares":
            value = self.shares if self.shares is not None else np.full(self.shape, np.nan)
        elif name == "returns":
            # Strictly causal forward-fill bounded by active member (zero bfill() lookahead!).
            close = f["raw_close"] * (f["mp"] / f["mp"][:1])
            close[~self.member] = np.nan
            held = pd.DataFrame(close).ffill().where(self.member).to_numpy(dtype=np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                value = np.vstack([np.full((1, held.shape[1]), np.nan), held[1:] / held[:-1] - 1.0])
            value[~np.isfinite(value)] = np.nan
        else:
            raise KeyError(name)
        self._derived[name] = value
        return value

    def frame(self, array: np.ndarray) -> pd.DataFrame:
        return pd.DataFrame(array, index=self.dates, columns=self.columns)

    def tables(self) -> dict[str, pd.DataFrame]:
        """Wide DataFrames keyed by formula `$field` names."""
        out: dict[str, pd.DataFrame] = {
            f"${name}": self.frame(self.fields[name])
            for name in ("open", "high", "low", "close", "volume")
        }
        out["$turnover"] = self.frame(self.fields.get("turnover", np.full(self.shape, np.nan)))
        for name in ("vwap", "amount", "size"):
            out[f"${name}"] = self.frame(self.derived(name))
        if self.shares is not None:
            out["$shares"] = self.frame(self.shares)
        for key in (
            "buy_volume", "sell_volume", "delta", "spread",
            "open_interest", "long_short_account_ratio", "top_trader_account_ratio",
            "top_trader_position_ratio", "taker_volume",
        ):
            if key in self.fields:
                out[f"${key}"] = self.frame(self.fields[key])
        for key, arr in self.fields.items():
            if key in F.FUNDAMENTAL_FIELDS or f"${key}" in F.FUNDAMENTAL_FIELDS or key.startswith(("raw_fin.", "derived.")):
                out[f"${key}" if not key.startswith("$") else key] = self.frame(arr)
        for name, arr in self.library.items():
            tbl = self.frame(arr)
            out[f"$lib.{name}"] = tbl
            safe = name.replace(" ", "_")
            if safe != name:
                out[f"$lib.{safe}"] = tbl
        return out

    def volume_bearing_mask(self) -> np.ndarray:
        """Per-column bool mask: False for FX/precious_metal/index/rate/CFD assets that may report 0 volume."""
        from .. import capabilities as CAP

        n_cols = self.shape[1]
        instruments = self.info.get("instruments") or []
        by_col = {str(item.get("column") or item.get("displaySymbol") or ""): item for item in instruments}
        mask = np.ones(n_cols, dtype=bool)
        for j, col in enumerate(self.columns):
            inst = by_col.get(str(col))
            if inst is not None:
                cap = CAP.classify_instrument(inst)
                mask[j] = cap.has_real_volume
            else:
                ac = str(self.asset_classes[j] if j < len(self.asset_classes) else "").lower()
                if ac in ("fx", "forex", "precious_metal", "metal", "index", "rate", "rates", "cfd"):
                    mask[j] = False
        return mask

    def filter_mask(
        self,
        *,
        filter_halted: bool = True,
        new_listing_days: int = DEFAULT_NEW_LISTING_DAYS,
        illiquid_percentile: float = DEFAULT_ILLIQUID_PERCENTILE,
        liquidity_window: int = DEFAULT_LIQUIDITY_WINDOW,
        min_keep: int = 3,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Compute unified investable cross-section mask and per-cell exclusion reason codes.

        Reason codes:
        0 = eligible
        1 = not a member (or delisted / >= 20d stale)
        2 = suspended on own calendarId (missing close or zero volume on active volume-bearing calendar bar)
        3 = newly listed (< `new_listing_days` trading days)
        4 = bottom `illiquid_percentile` cross-sectional liquidity
        """
        t_len, n_cols = self.shape
        reasons = np.zeros((t_len, n_cols), dtype=np.int8)
        eligible = self.member.copy()
        reasons[~eligible] = 1

        close = self.fields["close"]
        vol = self.fields["volume"]
        finite_close = np.isfinite(close)
        vol_bearing = self.volume_bearing_mask()

        # 1. Per-symbol calendarId suspension filter (zero-volume FX/indices are never marked halted).
        if filter_halted:
            cal_active = self._calendar_active_rows()
            suspended = np.zeros((t_len, n_cols), dtype=bool)
            for j, cal in enumerate(self.calendar_ids):
                own_active = cal_active[cal]
                if vol_bearing[j]:
                    zero_vol = np.isfinite(vol[:, j]) & (vol[:, j] <= 0.0)
                    suspended[:, j] = own_active & (~finite_close[:, j] | zero_vol)
                else:
                    suspended[:, j] = own_active & ~finite_close[:, j]
            hit = eligible & suspended
            reasons[hit] = 2
            eligible &= ~hit
        else:
            hit = eligible & ~finite_close
            reasons[hit] = 2
            eligible &= ~hit

        # 2. Configurable IPO / new-listing filter (trading days since listing).
        if new_listing_days and int(new_listing_days) > 0 and t_len > 0:
            min_days = int(new_listing_days)
            young = np.zeros((t_len, n_cols), dtype=bool)
            for j, listed_ts in enumerate(self.listed_ms):
                ends = self._session_ends(self.calendar_ids[j])
                if listed_ts is None:
                    valid = np.flatnonzero(finite_close[:, j])
                    if not len(valid) or not self._calendar_active_rows()[self.calendar_ids[j]][:valid[0]].any():
                        continue
                    listed_ts = self.bar_opens[valid[0], j]
                completed = np.searchsorted(ends, self.bar_closes[:, j])
                young[:, j] = completed - np.searchsorted(ends, listed_ts) < min_days
            hit = eligible & young
            reasons[hit] = 3
            eligible &= ~hit

        # 3. Cross-sectional liquidity bottom percentile (skip dropping if pool is too small to retain min_keep names).
        if illiquid_percentile and float(illiquid_percentile) > 0.0:
            pct = float(illiquid_percentile)
            amt = self.derived("amount").copy()
            amt[~self.member] = np.nan
            liq = F.op_mean(amt, int(liquidity_window), min_periods=max(1, int(liquidity_window) // 4))
            liq_masked = np.where(eligible & np.isfinite(liq) & (liq > 0.0), liq, np.nan)
            illiquid = np.zeros((t_len, n_cols), dtype=bool)
            keep_floor = max(int(min_keep), 5)
            for t in range(t_len):
                row = liq_masked[t]
                valid = np.isfinite(row)
                n_val = int(valid.sum())
                if n_val > keep_floor:
                    cutoff = float(np.quantile(row[valid], pct))
                    cand = valid & (row < cutoff)
                    if n_val - int(cand.sum()) >= keep_floor:
                        illiquid[t] = cand
            hit = eligible & illiquid
            reasons[hit] = 4
            eligible &= ~hit

        eligible &= finite_close
        return eligible, reasons

    def economic_prices(self):
        """One original share, split-adjusted quantity and accumulated *cash* distributions in base currency."""
        def calculate():
            mp, mv = self.fields["mp"], self.fields["mv"]
            fx = self.fx
            units = mv / mv[:1]
            close_local = self.fields["raw_close"] * units
            open_local = self.fields["raw_open"] * units
            held_local = pd.DataFrame(close_local).ffill().to_numpy()
            dividends_local = np.zeros_like(close_local)
            dividends_local[1:] = np.nan_to_num(held_local[:-1]) * (1 - (mp[:-1] / mp[1:]) * (mv[1:] / mv[:-1]))
            close_base = close_local * fx
            open_base = open_local * fx
            dividends_base = dividends_local * fx
            held_base = held_local * fx
            return close_base, open_base, np.cumsum(dividends_base, axis=0), held_base
        return self.cached("economic_prices", calculate)

    def trade_schedule(self, return_clock: str, delay: int, holding: int):
        """Per-name bar indices. A decision cannot participate in a close already past."""
        clock = normalize_return_clock(return_clock)
        next_open = clock == "next_open_to_next_open"
        lag = max(int(next_open), delay)
        physical = self.bar_opens if next_open else self.bar_closes
        length = len(self.labels)
        entry = np.full(self.shape, length, dtype=np.int64)
        exit_ = entry.copy()
        cal_active = self._calendar_active_rows()
        for j, cal in enumerate(self.calendar_ids):
            active = np.flatnonzero(cal_active[cal])
            times = physical[active, j]
            # Missing bars are not fills. This timeline only locates scheduled periods.
            earliest = np.searchsorted(np.maximum.accumulate(times), self.close_times)
            first = np.maximum(np.searchsorted(active, np.arange(length)) + lag, earliest)
            dates = np.r_[active, length]
            entry[:, j] = dates[np.minimum(first, len(active))]
            exit_[:, j] = dates[np.minimum(first + holding, len(active))]
        return entry, exit_

    def forward_returns(
        self, *, holding: int = 5, delay: int = 1, return_clock: str = "close_to_close",
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return economic labels and the latest actual realization time for each cross-section."""
        close, opened, cash, held = self.economic_prices()
        next_open = normalize_return_clock(return_clock) == "next_open_to_next_open"
        prices = opened if next_open else close
        vol_bearing = self.volume_bearing_mask()
        raw_vol = self.fields["raw_volume"]
        vol_ok = (~vol_bearing[None, :]) | (np.isfinite(raw_vol) & (raw_vol > 0.0))
        first, last = self.trade_schedule(return_clock, delay, holding)
        length, n = self.shape
        out = np.full(self.shape, np.nan)
        stamps = np.full(self.shape, -1, dtype=np.int64)
        for j in range(n):
            start, stop = first[:, j], last[:, j]
            a, b = np.minimum(start, length - 1), np.minimum(stop, length - 1)
            end_price = prices[b, j].copy()
            realized = self.bar_opens[b, j].copy() if next_open else self.close_times[b].copy()
            if not next_open:
                end_price = held[b, j].copy()
            mature = stop < length
            delisted = self.delisted_ms[j]
            early = np.zeros(length, dtype=bool)
            if self.columns[j] in self.delisted_last_bar:
                at = self.delisted_last_bar[self.columns[j]]
                early = ((self.bar_opens if next_open else self.bar_closes)[a, j] < delisted) & (
                    ~mature | (delisted <= realized))
                end_price[early] = close[at, j]
                realized[early] = delisted
                b[early] = at
                mature |= early
                mature &= (self.bar_opens if next_open else self.bar_closes)[a, j] < delisted
            tradable_ok = (vol_ok[a, j] & (vol_ok[b, j] | early)) if next_open else True
            valid = (
                self.member[:, j]
                & (start < length)
                & mature
                & tradable_ok
                & (prices[a, j] > 0)
                & np.isfinite(end_price)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                ret = (end_price + cash[b, j] - cash[a, j]) / prices[a, j] - 1
            out[valid, j] = ret[valid]
            stamps[valid, j] = realized[valid]
        settlement = stamps.max(axis=1)
        settlement[settlement < 0] = np.iinfo(np.int64).max
        return out, self.close_times.copy(), settlement

    def truncate(self, cut_len: int) -> SignalPanel:
        """Return a strictly prefix-truncated panel `[:cut_len]` for code lookahead verification."""
        cut = max(1, min(int(cut_len), len(self.labels)))
        panel = copy(self)
        for name in ("labels", "dates", "raw_member", "member", "eligible", "open_times", "close_times",
                     "bar_opens", "bar_closes", "session_days", "fx"):
            setattr(panel, name, getattr(self, name)[:cut])
        panel.fields = {k: v[:cut] for k, v in self.fields.items()}
        panel.library = {k: v[:cut] for k, v in self.library.items()}
        panel.industry = None if self.industry is None else self.industry.iloc[:cut]
        panel.shares = None if self.shares is None else self.shares[:cut]
        panel._derived = {}
        panel._cache = {}
        return panel


def suppress_nan_warning(fn, *args, **kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return fn(*args, **kwargs)
