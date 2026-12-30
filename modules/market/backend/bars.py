"""Columnar bar arithmetic: aggregation, adjustment and decimal text.

Columns are numpy arrays: ``time`` and ``close_time`` int64 nanoseconds, prices and
volume float64 (volume NaN where the source has none). There are no per-row Python
loops here; aggregation is a segment reduction, adjustment a cumulative product.
The same aggregation serves stored history and the forming live bar.
"""

from __future__ import annotations

import json
import math
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import orjson
import pyarrow as pa
import pyarrow.compute as pc
from talyx_sdk.columns import TextColumn
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_divides, timeframe_nanoseconds

from . import calendars
from .common import DAY_NS, NS, MarketError

MINUTE_NS = 60 * NS

BAR_COLUMNS = ("time", "close_time", "open", "high", "low", "close", "volume")
OPTIONAL_BAR_COLUMNS = ("turnover", "buyVolume", "sellVolume", "delta", "poc", "spread")
ALL_BAR_COLUMNS = (*BAR_COLUMNS, *OPTIONAL_BAR_COLUMNS)
PRICE_COLUMNS = ("open", "high", "low", "close")
FUNDING_COLUMNS = ("time", "rate", "intervalHours")
OPEN_INTEREST_COLUMNS = ("time", "value", "valueQuote")
DERIVED_VALUE_COLUMNS = ("time", "value")
LIQUIDATION_TICK_COLUMNS = ("time", "price", "size", "notionalUsd", "side", "eventId")
LIQUIDATION_PERIODIC_COLUMNS = ("time", "longUsd", "shortUsd")
LIQUIDATION_SYNTH_COLUMNS = ("time", "longUsd", "shortUsd", "count")
RATIO_KINDS = frozenset({
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
})
RAW_PRICE_DECIMALS = 4
Columns = dict[str, np.ndarray]


def funding_intervals(times: np.ndarray) -> np.ndarray:
    """Settlement intervals in hours for sorted unique nanosecond timestamps."""
    if len(times) == 0:
        return np.empty(0, dtype=np.float64)
    if len(times) == 1:
        return np.asarray([8.0], dtype=np.float64)
    diffs = np.diff(times) / (3600 * 10**9)
    first = float(diffs[0]) if 0 < diffs[0] <= 24 else 8.0
    out = np.empty(len(times), dtype=np.float64)
    out[0] = first
    out[1:] = diffs
    return out


def empty(columns=BAR_COLUMNS) -> Columns:
    return {name: np.empty(0, dtype=np.int64 if name in ("time", "close_time") else np.float64) for name in columns}


def empty_for_kind(kind: str, *, timeframe: str | None = None) -> Columns:
    """Empty columnar structure with exact dtypes for ``kind``."""
    if kind in ("bars", "ohlcv"):
        return empty(BAR_COLUMNS)
    if kind == "derived_value":
        return {"time": np.empty(0, dtype=np.int64), "value": np.empty(0, dtype=np.float64)}
    if kind == "trades":
        return {
            "time": np.empty(0, dtype=np.int64),
            "price": np.empty(0, dtype=np.float64),
            "size": np.empty(0, dtype=np.float64),
            "side": np.empty(0, dtype=np.int8),
        }
    if kind == "quotes":
        return {
            "time": np.empty(0, dtype=np.int64),
            "bid": np.empty(0, dtype=np.float64),
            "ask": np.empty(0, dtype=np.float64),
            "flags": np.empty(0, dtype=np.int32),
        }
    if kind == "liquidations":
        if timeframe is None:
            return {
                "time": np.empty(0, dtype=np.int64),
                "price": np.empty(0, dtype=np.float64),
                "size": np.empty(0, dtype=np.float64),
                "notionalUsd": np.empty(0, dtype=np.float64),
                "side": np.empty(0, dtype=object),
                "eventId": np.empty(0, dtype=object),
            }
        return {
            "time": np.empty(0, dtype=np.int64),
            "longUsd": np.empty(0, dtype=np.float64),
            "shortUsd": np.empty(0, dtype=np.float64),
        }
    if kind == "order_book":
        return {"time": np.empty(0, dtype=np.int64), "levels": np.empty(0, dtype=object)}
    if kind == "funding_rate":
        return empty(FUNDING_COLUMNS)
    if kind == "open_interest":
        return empty(OPEN_INTEREST_COLUMNS)
    if kind in RATIO_KINDS:
        return {"time": np.empty(0, dtype=np.int64), "ratio": np.empty(0, dtype=np.float64)}
    return {"time": np.empty(0, dtype=np.int64)}


def length(columns: Columns) -> int:
    return len(columns["time"]) if columns and "time" in columns else 0


def take(columns: Columns, index) -> Columns:
    return {name: values[index] for name, values in columns.items()}


def concat(parts: list[Columns]) -> Columns:
    parts = [part for part in parts if length(part)]
    if not parts:
        return {}
    names: list[str] = []
    for part in parts:
        for name in part:
            if name not in names:
                names.append(name)
    result: Columns = {}
    for name in names:
        arrays = [
            part[name] if name in part else np.full(length(part), np.nan, dtype=np.float64)
            for part in parts
        ]
        result[name] = np.concatenate(arrays)
    return result


def merge(old: Columns, new: Columns) -> Columns:
    """Rows of both, ordered by time; overlapping timestamps update base columns while preserving
    non-NaN optional extension columns (turnover, buyVolume, sellVolume, spread, delta, poc) when
    missing or NaN in ``new``."""
    if not old or not length(old):
        return sort_unique(new)
    if not new or not length(new):
        return sort_unique(old)
    old_u = sort_unique(old)
    new_u = sort_unique(new)
    old_times = old_u["time"]
    new_times = new_u["time"]
    idx = np.searchsorted(old_times, new_times)
    in_old = (idx < len(old_times)) & (old_times[np.minimum(idx, len(old_times) - 1)] == new_times)
    new_patched = dict(new_u)
    if in_old.any():
        matched_old_idx = idx[in_old]
        for col in OPTIONAL_BAR_COLUMNS:
            if col not in old_u:
                continue
            old_vals = np.asarray(old_u[col], dtype=np.float64)[matched_old_idx]
            if np.isnan(old_vals).all():
                continue
            if col not in new_patched:
                merged_col = np.full(len(new_times), np.nan, dtype=np.float64)
                merged_col[in_old] = old_vals
                new_patched[col] = merged_col
            else:
                new_vals = np.asarray(new_patched[col], dtype=np.float64).copy()
                cur_matched = new_vals[in_old]
                fill_mask = np.isnan(cur_matched) & ~np.isnan(old_vals)
                if fill_mask.any():
                    cur_matched[fill_mask] = old_vals[fill_mask]
                    new_vals[in_old] = cur_matched
                    new_patched[col] = new_vals
    keep = ~np.isin(old_times, new_times)
    return sort_unique(concat([take(old_u, keep), new_patched]))


def sort_unique(columns: Columns) -> Columns:
    if not columns or not length(columns):
        return columns
    order = np.argsort(columns["time"], kind="stable")
    sorted_columns = take(columns, order)
    times = sorted_columns["time"]
    # Keep the last row per time (later rows win).
    last = np.ones(len(times), dtype=bool)
    last[:-1] = times[1:] != times[:-1]
    return take(sorted_columns, last)


def window(columns: Columns, start: int | None, end: int | None) -> Columns:
    times = columns["time"]
    lo = 0 if start is None else int(np.searchsorted(times, start, "left"))
    hi = len(times) if end is None else int(np.searchsorted(times, end, "left"))
    return {name: values[lo:hi] for name, values in columns.items()}


def inconsistent(columns: Columns) -> np.ndarray:
    """Rows whose high and low do not contain their open and close."""
    return (columns["high"] < np.fmax(columns["open"], columns["close"])) | \
        (columns["low"] > np.fmin(columns["open"], columns["close"]))


def contain(columns: Columns) -> Columns:
    """Open and close as given; high and low widened just enough to contain them."""
    return {**columns, "high": np.fmax(columns["high"], np.fmax(columns["open"], columns["close"])),
            "low": np.fmin(columns["low"], np.fmin(columns["open"], columns["close"]))}


def is_intraday(timeframe: str) -> bool:
    step = timeframe_nanoseconds(timeframe)
    return step is not None and step < DAY_NS


def divides(base: str, target: str, calendar_id: str) -> bool:
    """True when bars of ``target`` are whole groups of ``base`` bars.

    Delegates divisibility and sub-minute (< 1m) isolation to ``vocabulary.identity.timeframe_divides``.
    """
    return timeframe_divides(base, target, continuous=(calendars.canonical(calendar_id) == calendars.CONTINUOUS))


def aggregate(columns: Columns, base: str, target: str, calendar_id: str, scope: str = "regular") -> Columns:
    """Bars of ``target`` built from ``base`` bars, with the OHLCV reduction.

    Daily and longer periods come from daily bars (on 24/7 markets also from intraday bars,
    by UTC day); intraday buckets follow the calendar's sessions (aligned to the open) or UTC
    for 24/7 markets.
    """
    base, target = normalize_timeframe(base), normalize_timeframe(target)
    if base == target or not length(columns):
        return columns
    times = columns["time"]
    if is_intraday(target):
        step = timeframe_nanoseconds(target)
        if calendars.canonical(calendar_id) == calendars.CONTINUOUS:
            keys = times - times % step
            closes = keys + step
        else:
            valid, keys, closes = calendars.bar_slots(calendar_id, target, times, scope)
            if not len(keys):
                return take(columns, slice(0, 0))
            columns = take(columns, valid)
    else:
        keys = calendars.period_starts(calendar_id, target, times)
        # A day or longer closes when its period ends, not at its last base row: one still going on is not closed.
        firsts = np.unique(keys)
        ends = calendars.period_ends(calendar_id, target, firsts)
        closes = ends[np.searchsorted(firsts, keys)]
    return group(columns, keys, closes)


def group(columns: Columns, keys: np.ndarray, closes: np.ndarray) -> Columns:
    """One bar per run of equal ``keys`` (its open time) closing at ``closes``, with the OHLCV reduction."""
    if not length(columns):
        return columns
    times = columns["time"]
    starts = np.flatnonzero(np.concatenate(([True], keys[1:] != keys[:-1])))
    result = {"time": keys[starts], "close_time": closes[starts]}
    ends = np.append(starts[1:], len(times)) - 1
    for name, values in columns.items():
        if name in ("time", "close_time"):
            continue
        if name == "open":
            result[name] = values[starts]
        elif name == "high":
            result[name] = np.fmax.reduceat(values, starts)
        elif name == "low":
            result[name] = np.fmin.reduceat(values, starts)
        elif name in ("turnover", "buyVolume", "sellVolume", "delta"):
            missing = np.isnan(values)
            if "volume" in columns:
                vol = columns["volume"]
                incomplete = np.add.reduceat((missing & (~(vol == 0))).astype(np.int64), starts) > 0
            else:
                incomplete = np.add.reduceat(missing.astype(np.int64), starts) > 0
            present = np.add.reduceat((~missing).astype(np.int64), starts) > 0
            total = np.add.reduceat(np.nan_to_num(values), starts)
            result[name] = np.where(present & ~incomplete, clean_sum(total), np.nan)
        elif name == "poc":
            # Point of control (modal price level) is not additive across lower timeframes.
            result[name] = np.full(len(starts), np.nan, dtype=np.float64)
        elif name == "spread":
            valid = ~np.isnan(values)
            counts = np.add.reduceat(valid.astype(np.int64), starts)
            totals = np.add.reduceat(np.where(valid, values, 0.0), starts)
            with np.errstate(divide="ignore", invalid="ignore"):
                result[name] = np.where(counts > 0, totals / counts, np.nan)
        elif name in ("volume", "count") or name.endswith("volume"):
            present = np.add.reduceat((~np.isnan(values)).astype(np.int64), starts) > 0
            total = np.add.reduceat(np.nan_to_num(values), starts)
            result[name] = np.where(present, clean_sum(total), np.nan)
        else:
            result[name] = values[ends]
    return result


def group_by_count(columns: Columns, size: int) -> Columns:
    """Full groups of size candles aligned to the newest candle. Use each group's actual first open and last close."""
    kept = take(columns, slice(length(columns) % size, None))
    if not length(kept):
        return kept
    keys = np.repeat(kept["time"][::size], size)
    closes = np.repeat(kept["close_time"][size - 1::size], size)
    result = group(kept, keys, closes)
    # An unknown component leaves the group's full volume unknown, including on price-only series.
    result["volume"][np.isnan(kept["volume"]).reshape(-1, size).any(axis=1)] = np.nan
    return result


def clean_sum(total: np.ndarray) -> np.ndarray:
    """Sums rounded to 12 significant digits (at most 8 decimals): 106259.58799999999 → 106259.588."""
    with np.errstate(divide="ignore", invalid="ignore"):
        magnitude = np.floor(np.log10(np.abs(total)))
    digits = np.clip(11 - np.nan_to_num(magnitude, nan=0.0, posinf=0.0, neginf=0.0), 0, 8).astype(np.int64)
    out = total.copy()
    for count in np.unique(digits):
        mask = digits == count
        out[mask] = np.round(total[mask], int(count))
    return out


# ── adjustment ──────────────────────────────────────────────────────────────

def multipliers(times: np.ndarray, events_time: np.ndarray, split_ratio: np.ndarray, dividend_factor: np.ndarray,
                adjustment: str, anchor: str | None) -> tuple[np.ndarray, np.ndarray]:
    """(price, volume) multipliers that turn raw bars at ``times`` into adjusted ones.

    ``split_ratio`` is new shares per old share at each ex-date (4 for 4:1, 1 when
    none); ``dividend_factor`` is 1 - dividend / previous raw close (1 when none).
    latest (default) keeps the newest price, earliest keeps the first.
    """
    ones = np.ones(len(times))
    if adjustment not in ("split", "split_dividend") or not len(events_time):
        return ones, ones
    order = np.argsort(events_time, kind="stable")
    events_time, split_ratio, dividend_factor = events_time[order], split_ratio[order], dividend_factor[order]
    price_step = 1.0 / split_ratio
    if adjustment == "split_dividend":
        price_step = price_step * dividend_factor
    # Number of events strictly after each bar (ex-date on or before the bar: not after).
    after = len(events_time) - np.searchsorted(events_time, times, "right")
    if anchor == "earliest":
        before = len(events_time) - after
        price_cum = np.concatenate(([1.0], np.cumprod(1.0 / price_step)))
        volume_cum = np.concatenate(([1.0], np.cumprod(1.0 / split_ratio)))
        return price_cum[before], volume_cum[before]
    price_cum = np.concatenate((np.cumprod(price_step[::-1])[::-1], [1.0]))
    volume_cum = np.concatenate((np.cumprod(split_ratio[::-1])[::-1], [1.0]))
    index = len(events_time) - after
    return price_cum[index], volume_cum[index]


def adjust(columns: Columns, events_time: np.ndarray, split_ratio: np.ndarray, dividend_factor: np.ndarray,
           adjustment: str, anchor: str | None) -> Columns:
    """Adjusted copy of raw bars (see ``multipliers``)."""
    if adjustment not in ("split", "split_dividend") or not length(columns) or not len(events_time):
        return columns
    price_mult, volume_mult = multipliers(columns["time"], events_time, split_ratio, dividend_factor, adjustment,
                                          anchor)
    result = dict(columns)
    for name in (*PRICE_COLUMNS, "poc", "spread"):
        if name in result:
            result[name] = round_adjusted(result[name] * price_mult)
    for name in ("volume", "buyVolume", "sellVolume", "delta"):
        if name in result:
            result[name] = np.round(result[name] * volume_mult, 4)
    return result


def round_adjusted(values: np.ndarray) -> np.ndarray:
    """Adjusted prices keep 4 decimals, more below 1 so small prices keep 6 significant digits."""
    with np.errstate(divide="ignore", invalid="ignore"):
        magnitude = np.floor(np.log10(np.abs(np.where((values == 0) | ~np.isfinite(values), 1.0, values))))
    decimals = np.clip(5 - magnitude, 4, 12).astype(np.int64)
    result = values.copy()
    for digits in np.unique(decimals):
        mask = decimals == digits
        result[mask] = np.round(values[mask], int(digits))
    return result


def round_raw_prices(columns: Columns, decimals: int = RAW_PRICE_DECIMALS) -> Columns:
    return {
        **columns,
        **{name: round_raw(columns[name], decimals) for name in (*PRICE_COLUMNS, "poc", "spread") if name in columns},
    }


def unadjust_splits(columns: Columns, events_time: np.ndarray, split_ratio: np.ndarray,
                    decimals: int = RAW_PRICE_DECIMALS) -> Columns:
    """Undo a source's split adjustment (Yahoo): prices times, volume divided by the
    cumulative ratio of the splits after each bar."""
    if not length(columns):
        return columns
    if not len(events_time):
        # Still drop the source's float32 noise (416.8599853515625 is 416.86).
        return round_raw_prices(columns, decimals)
    order = np.argsort(events_time)
    events_time, split_ratio = events_time[order], split_ratio[order]
    cum = np.concatenate((np.cumprod(split_ratio[::-1])[::-1], [1.0]))
    factor = cum[np.searchsorted(events_time, columns["time"], "right")]
    result = dict(columns)
    for name in (*PRICE_COLUMNS, "poc", "spread"):
        if name in result:
            result[name] = round_raw(result[name] * factor, decimals)
    if "volume" in result:
        result["volume"] = np.round(result["volume"] / factor)
    for name in ("buyVolume", "sellVolume", "delta"):
        if name in result:
            result[name] = np.round(result[name] / factor, 4)
    return result


def round_raw(values: np.ndarray, decimals: int) -> np.ndarray:
    """``decimals`` places, more below 1 so small prices keep 6 significant digits."""
    with np.errstate(divide="ignore", invalid="ignore"):
        magnitude = np.floor(np.log10(np.abs(np.where((values == 0) | ~np.isfinite(values), 1.0, values))))
    places = np.clip(5 - magnitude, decimals, 12).astype(np.int64)
    result = values.copy()
    for digits in np.unique(places):
        mask = places == digits
        result[mask] = np.round(values[mask], int(digits))
    return result


# ── decimal text ────────────────────────────────────────────────────────────

def decimal_text(values: np.ndarray, text: pa.Array | None = None) -> list[str | None]:
    """Shortest exact decimal text of each float (no exponent); NaN becomes null. ``text`` is the values already cast
    to strings."""
    if not len(values):
        return []
    if values.dtype.kind not in ("f",):
        if text is not None:
            return text.to_pylist()
        return [None if v is None else str(v) for v in values.tolist()]
    if text is None:
        text = _cast_text(values)
    result = text.to_pylist()
    exponent = pc.match_substring(text, "e")
    if pc.any(exponent).as_py():
        for i, flag in enumerate(exponent.to_pylist()):
            if flag:
                result[i] = np.format_float_positional(values[i], trim="-")
    return result


def ns_text(values: np.ndarray) -> list[str]:
    return pc.cast(pa.array(values, type=pa.int64()), pa.string()).to_pylist()


def parse_decimal(values) -> np.ndarray:
    """Decimal strings (or None) to float64."""
    return np.array([math.nan if value is None else float(value) for value in values], dtype=np.float64)


def _cast_text(values: np.ndarray) -> pa.Array:
    if values.dtype == np.int64:
        return pc.cast(pa.array(values, type=pa.int64()), pa.string())
    if values.dtype.kind not in ("i", "u", "f"):
        return pa.array([None if v is None else str(v) for v in values.tolist()], type=pa.string())
    return pc.cast(pa.array(values, from_pandas=True), pa.string())


def _encoded_text(values: np.ndarray) -> TextColumn | None:
    """The column as one JSON array of decimal strings, straight from orjson's shortest round-trip numbers (the same
    digits Arrow and Python write); None when that is not possible (an exponent, an infinity)."""
    if values.dtype.kind not in ("i", "u", "f"):
        return None
    integer = values.dtype == np.int64
    missing = 0 if integer else int(np.isnan(values).sum())
    if not integer and missing < len(values) and np.isinf(values).any():
        return None
    raw = orjson.dumps(np.ascontiguousarray(values), option=orjson.OPT_SERIALIZE_NUMPY)
    if not integer and b"e" in raw:
        return None
    text = b'["' + raw[1:-1].replace(b",", b'","') + b'"]'
    if not integer:
        text = text.replace(b'.0"', b'"')  # 60000.0 is written 60000, as a decimal
        if missing:
            text = text.replace(b'"null"', b"null")
    return TextColumn(text.decode("ascii"))


def _column_text(values: np.ndarray, encoded: bool) -> list | TextColumn:
    """One column as text: the shortest decimal, written out digit by digit where Arrow used an exponent."""
    if values.dtype.kind not in ("i", "u", "f"):
        raw_list = [None if v is None else str(v) for v in values.tolist()]
        return TextColumn.from_arrow(pa.array(raw_list, pa.string())) if encoded else raw_list
    if encoded and len(values) and (column := _encoded_text(values)) is not None:
        return column
    text = _cast_text(values)
    if values.dtype.kind == "f" and pc.any(pc.match_substring(text, "e")).as_py():
        listed = decimal_text(values, text)
        return TextColumn.from_arrow(pa.array(listed, pa.string())) if encoded else listed
    return TextColumn.from_arrow(text) if encoded else text.to_pylist()


def _short_text(values: np.ndarray) -> list:
    """A few values (a live row) as the same text, without Arrow: each Arrow call lets go of the GIL and, on the
    event loop while workers parse and write, waits up to a switch interval (5 ms) to get it back."""
    if values.dtype == np.int64:
        return [str(value) for value in values.tolist()]
    if values.dtype.kind not in ("i", "u", "f"):
        return [None if value is None else str(value) for value in values.tolist()]
    return [None if math.isnan(value) else np.format_float_positional(value, trim="-") for value in values.tolist()]


SHORT = 16
_texts = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bars-text")


def to_wire(columns: Columns, *, encoded: bool = False) -> dict[str, list | TextColumn]:
    """Columns as vocabulary text: times as ns strings, numbers as decimals. ``encoded``: bar columns each as one
    ``TextColumn`` (what a public answer sends: orjson writes them, a third of a millisecond a column), else lists
    (Arrow formats long columns side by side, letting go of the GIL)."""
    filtered = {
        name: values
        for name, values in columns.items()
        if name not in OPTIONAL_BAR_COLUMNS or (len(values) > 0 and not (values.dtype == np.float64 and np.isnan(values).all()))
    }
    names = list(filtered)
    encoded = encoded and set(BAR_COLUMNS) <= set(names) <= set(ALL_BAR_COLUMNS)  # only bars are declared as encoded columns
    keys = ["closeTime" if name == "close_time" else name for name in names]
    if not encoded and all(len(values) <= SHORT and values.dtype in (np.int64, np.float64)
                           for values in filtered.values()):
        texts = [_short_text(values) for values in filtered.values()]
    elif not encoded and sum(len(values) for values in filtered.values()) >= 20_000:
        texts = list(_texts.map(_column_text, filtered.values(), [encoded] * len(names)))
    else:
        texts = [_column_text(values, encoded) for values in filtered.values()]
    return dict(zip(keys, texts, strict=True))


def _parse_int64_times(values: list, *, source_id: str | None = None) -> np.ndarray:
    parsed: list[int] = []
    for raw in values:
        if isinstance(raw, bool) or raw is None:
            raise MarketError("source_unavailable", t("Invalid timestamp value in source history"), source_id=source_id)
        try:
            ts = int(raw) if isinstance(raw, int) else int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise MarketError("source_unavailable", t("Invalid timestamp value in source history"), source_id=source_id) from exc
        parsed.append(ts)
    return np.asarray(parsed, dtype=np.int64)


def _parse_float64(values: list, *, field: str, source_id: str | None = None, allow_null: bool = True) -> np.ndarray:
    parsed: list[float] = []
    for raw in values:
        if raw is None or raw == "":
            if not allow_null:
                raise MarketError("source_unavailable", t("Illegal null value in column {name}", name=field), source_id=source_id)
            parsed.append(math.nan)
            continue
        if isinstance(raw, bool):
            raise MarketError("source_unavailable", t("Illegal non-numeric value in column {name}", name=field), source_id=source_id)
        try:
            num = float(raw)
        except (TypeError, ValueError) as exc:
            raise MarketError("source_unavailable", t("Illegal non-numeric value in column {name}", name=field), source_id=source_id) from exc
        if not allow_null and not math.isfinite(num):
            raise MarketError("source_unavailable", t("Illegal non-finite value in column {name}", name=field), source_id=source_id)
        parsed.append(num)
    return np.asarray(parsed, dtype=np.float64)


def from_wire(columns: dict[str, list]) -> Columns:
    out = {}
    for key, values in columns.items():
        name = "close_time" if key == "closeTime" else key
        if name in ("time", "close_time") or name.endswith("Time") or name.endswith("_time"):
            out[name] = np.array([int(v) for v in values], dtype=np.int64)
        else:
            out[name] = parse_decimal(values)
    return out


def from_wire_for_kind(
    kind: str,
    columns: dict[str, list] | None,
    *,
    source_id: str = "",
    timeframe: str | None = None,
) -> Columns:
    """Deserialize wire history columns according to ``kind`` without corrupting non-float columns."""
    if not columns:
        return empty_for_kind(kind, timeframe=timeframe)
    if not isinstance(columns, dict):
        raise MarketError("source_unavailable", t("History columns must be an object"), source_id=source_id or None)
    if "time" not in columns:
        if not any(columns.values()):
            return empty_for_kind(kind, timeframe=timeframe)
        raise MarketError("source_unavailable", t("Missing columns for {capability}: {missing}", capability=kind, missing="time"), source_id=source_id or None)
    n = len(columns["time"])
    if n == 0:
        return empty_for_kind(kind, timeframe=timeframe)
    for col_name, col_vals in columns.items():
        if not isinstance(col_vals, list) or len(col_vals) != n:
            raise MarketError(
                "source_unavailable",
                t("Column {name} length does not match time column", name=col_name),
                source_id=source_id or None,
            )

    sid = source_id or None
    if kind == "derived_value":
        if "value" not in columns:
            raise MarketError(
                "source_unavailable",
                t("Missing columns for {capability}: {missing}", capability="derived_value", missing="value"),
                source_id=sid,
            )
        return {
            "time": _parse_int64_times(columns["time"], source_id=sid),
            "value": _parse_float64(columns["value"], field="value", source_id=sid, allow_null=False),
        }

    if kind == "trades":
        from .microstructure_calc import normalize_trade_side

        size_key = "size" if "size" in columns else ("amount" if "amount" in columns else None)
        missing = [c for c in ("price",) if c not in columns]
        if size_key is None:
            missing.append("size")
        if missing:
            raise MarketError(
                "source_unavailable",
                t("Missing columns for {capability}: {missing}", capability="trades", missing=", ".join(missing)),
                source_id=sid,
            )
        raw_sides = columns.get("side")
        if raw_sides is not None:
            sides = np.asarray(
                [normalize_trade_side(source_id, v, normalized_taker=True)[0] for v in raw_sides],
                dtype=np.int8,
            )
        else:
            sides = np.zeros(n, dtype=np.int8)
        out = {
            "time": _parse_int64_times(columns["time"], source_id=sid),
            "price": _parse_float64(columns["price"], field="price", source_id=sid, allow_null=False),
            "size": _parse_float64(columns[size_key], field="size", source_id=sid, allow_null=False),
            "side": sides,
        }
        for id_col in ("trade_id", "id"):
            if id_col in columns:
                out[id_col] = np.asarray(["" if v is None else str(v) for v in columns[id_col]], dtype=object)
        return out

    if kind == "quotes":
        missing = [c for c in ("bid", "ask") if c not in columns]
        if missing:
            raise MarketError(
                "source_unavailable",
                t("Missing columns for {capability}: {missing}", capability="quotes", missing=", ".join(missing)),
                source_id=sid,
            )
        raw_flags = columns.get("flags")
        if raw_flags is not None:
            try:
                flags = np.asarray([0 if v is None else int(v) for v in raw_flags], dtype=np.int32)
            except (TypeError, ValueError) as exc:
                raise MarketError("source_unavailable", t("Illegal non-numeric value in column {name}", name="flags"), source_id=sid) from exc
        else:
            flags = np.zeros(n, dtype=np.int32)
        return {
            "time": _parse_int64_times(columns["time"], source_id=sid),
            "bid": _parse_float64(columns["bid"], field="bid", source_id=sid, allow_null=True),
            "ask": _parse_float64(columns["ask"], field="ask", source_id=sid, allow_null=True),
            "flags": flags,
        }

    if kind == "liquidations":
        is_periodic = timeframe is not None or ("longUsd" in columns or "shortUsd" in columns)
        if is_periodic:
            missing = [c for c in ("longUsd", "shortUsd") if c not in columns]
            if missing:
                raise MarketError(
                    "source_unavailable",
                    t("Missing columns for {capability}: {missing}", capability="liquidations", missing=", ".join(missing)),
                    source_id=sid,
                )
            return {
                "time": _parse_int64_times(columns["time"], source_id=sid),
                "longUsd": _parse_float64(columns["longUsd"], field="longUsd", source_id=sid, allow_null=False),
                "shortUsd": _parse_float64(columns["shortUsd"], field="shortUsd", source_id=sid, allow_null=False),
            }
        missing = [c for c in ("price", "size", "notionalUsd", "side") if c not in columns]
        if missing:
            raise MarketError(
                "source_unavailable",
                t("Missing columns for {capability}: {missing}", capability="liquidations", missing=", ".join(missing)),
                source_id=sid,
            )
        sides_out: list[str] = []
        for raw_side in columns["side"]:
            s_val = str(raw_side).strip().lower()
            if s_val not in ("long", "short"):
                raise MarketError(
                    "source_unavailable",
                    t("Illegal liquidation side value: {side}", side=str(raw_side)),
                    source_id=sid,
                )
            sides_out.append(s_val)
        raw_eids = columns.get("eventId")
        eids = ["" if v is None else str(v) for v in raw_eids] if raw_eids is not None else [""] * n
        return {
            "time": _parse_int64_times(columns["time"], source_id=sid),
            "price": _parse_float64(columns["price"], field="price", source_id=sid, allow_null=False),
            "size": _parse_float64(columns["size"], field="size", source_id=sid, allow_null=False),
            "notionalUsd": _parse_float64(columns["notionalUsd"], field="notionalUsd", source_id=sid, allow_null=False),
            "side": np.asarray(sides_out, dtype=object),
            "eventId": np.asarray(eids, dtype=object),
        }

    if kind == "order_book":
        if "levels" not in columns:
            raise MarketError(
                "source_unavailable",
                t("Missing columns for {capability}: {missing}", capability="order_book", missing="levels"),
                source_id=sid,
            )
        levels = np.asarray(
            [v if isinstance(v, str) else json.dumps(v, separators=(",", ":")) for v in columns["levels"]],
            dtype=object,
        )
        return {"time": _parse_int64_times(columns["time"], source_id=sid), "levels": levels}

    out = {}
    for key, values in columns.items():
        name = "close_time" if key == "closeTime" else key
        if name in ("time", "close_time") or name.endswith("Time") or name.endswith("_time"):
            out[name] = _parse_int64_times(values, source_id=sid)
        else:
            out[name] = _parse_float64(values, field=name, source_id=sid, allow_null=True)
    return out
