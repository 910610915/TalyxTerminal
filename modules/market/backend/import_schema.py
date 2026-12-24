"""Schema detection, delimiter/header parsing, column mapping, and DST-safe timestamp parsing
for Market local data imports.
"""

from __future__ import annotations

import csv
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from talyx_sdk.i18n import t

from .common import DAY_NS, NS
from .microstructure_calc import normalize_trade_side

SUPPORTED_EXTENSIONS = (".csv", ".tsv", ".txt", ".parquet")
PREVIEW_BYTES = 256 * 1024
PREVIEW_ROWS = 200
SAMPLE_ROWS_LIMIT = 3
SAMPLE_COLS_LIMIT = 16
SAMPLE_CELL_CHARS = 40
CHUNK_ROWS = 200_000
MAX_REJECTED_CAPTURE = 200

_DELIM_TO_CHAR: dict[str, str | None] = {
    "comma": ",",
    "tab": "\t",
    "semicolon": ";",
    "whitespace": None,
}
_DELIM_ALIASES: dict[str, str] = {
    "auto": "auto",
    "": "auto",
    "comma": "comma",
    ",": "comma",
    "tab": "tab",
    "\t": "tab",
    "\\t": "tab",
    "semicolon": "semicolon",
    ";": "semicolon",
    "whitespace": "whitespace",
    "space": "whitespace",
    " ": "whitespace",
}

_DATE_ONLY_COLS = ("date", "trade_date", "day")
_TIME_OF_DAY_COLS = ("time",)
_COMBINED_TIME_COLS = ("datetime", "timestamp", "time", "date", "day", "trade_date", "ts", "time_msc", "time_ms")
_CODE_COLS = ("symbol", "ticker", "code", "instrument")

_BAR_COLS: dict[str, tuple[str, ...]] = {
    "open": ("open", "o"),
    "high": ("high", "h"),
    "low": ("low", "l"),
    "close": ("close", "c"),
    "volume": ("volume", "vol", "v", "real_volume", "realvol"),
    "tick_volume": ("tickvol", "tick_volume", "tick_vol", "ticks"),
    "spread": ("spread",),
}
_QUOTE_COLS: dict[str, tuple[str, ...]] = {
    "bid": ("bid", "bid_price", "bidprice", "b"),
    "ask": ("ask", "ask_price", "askprice", "a"),
    "bid_size": ("bid_size", "bidsize", "bid_vol", "bid_volume", "bsize"),
    "ask_size": ("ask_size", "asksize", "ask_vol", "ask_volume", "asize"),
    "flags": ("flags", "flag", "tick_flags"),
}
_TRADE_COLS: dict[str, tuple[str, ...]] = {
    "price": ("price", "last", "trade_price", "p", "close"),
    "size": ("size", "qty", "quantity", "volume", "vol", "amount", "v"),
    "side": ("side", "direction", "aggressor", "taker_side", "is_buyer_maker", "bs"),
}

_KNOWN_HEADER_TOKENS = frozenset(
    {
        *_DATE_ONLY_COLS,
        *_COMBINED_TIME_COLS,
        *_CODE_COLS,
        *(name for names in _BAR_COLS.values() for name in names),
        *(name for names in _QUOTE_COLS.values() for name in names),
        *(name for names in _TRADE_COLS.values() for name in names),
        "adj_close",
        "adjusted_close",
        "turnover",
        "trade_id",
        "id",
    }
)
_STRONG_HEADER_TOKENS = frozenset(tok for tok in _KNOWN_HEADER_TOKENS if len(tok) >= 3)

_RE_DATE_SEP = re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})$")
_RE_DATE_COMPACT = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_RE_TIME_OF_DAY = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?$")
_RE_TIME_COMPACT = re.compile(r"^(\d{2})(\d{2})(\d{2})(?:\.(\d{1,9}))?$")
_RE_DATETIME_PREFIX = re.compile(
    r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?$"
)
_RE_COMPACT_DATETIME = re.compile(
    r"^(\d{4})(\d{2})(\d{2})[ T](\d{2}):?(\d{2})(?::?(\d{2})(?:\.(\d{1,9}))?)?$"
)
_RE_EPOCH_INT = re.compile(r"^\d{9,19}$")
_RE_EPOCH_FLOAT = re.compile(r"^\d{9,13}\.\d{1,9}$")

_MT5_TF_TOKENS = {
    "s1": "1s", "s5": "5s", "s10": "10s", "s15": "15s", "s30": "30s",
    "m1": "1m", "m2": "2m", "m3": "3m", "m5": "5m", "m10": "10m", "m15": "15m", "m20": "20m", "m30": "30m",
    "h1": "1h", "h2": "2h", "h4": "4h", "h6": "6h", "h8": "8h", "h12": "12h",
    "d1": "1d", "w1": "1w", "mn1": "1mo", "mn": "1mo",
}
_UNIT_MAP = {
    "s": "s", "sec": "s", "secs": "s", "second": "s", "seconds": "s",
    "m": "m", "min": "m", "mins": "m", "minute": "m", "minutes": "m",
    "h": "h", "hr": "h", "hrs": "h", "hour": "h", "hours": "h",
    "d": "d", "day": "d", "days": "d",
    "w": "w", "week": "w", "weeks": "w",
    "mo": "mo", "month": "mo", "months": "mo",
    "y": "y", "year": "y", "years": "y",
}
_PRESET_DEFAULT_KIND = {
    "mt5_bars": "bars",
    "generic_ohlcv": "bars",
    "mt5_ticks": "quotes",
    "generic_quotes": "quotes",
    "generic_trades": "trades",
}


def file_name(path: str) -> str:
    return Path(path.replace("\\", "/")).name


def normalize_header(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == "<" and s[-1] == ">":
        s = s[1:-1].strip()
    return re.sub(r"[\s\-]+", "_", s.lower())


def timeframe_of_name(stem: str) -> str | None:
    word_map = {"daily": "1d", "day": "1d", "minute": "1m", "min": "1m", "hourly": "1h", "hour": "1h", "second": "1s", "sec": "1s"}
    for token in re.split(r"[_\-\s]+", stem.lower()):
        if not token:
            continue
        if token in _MT5_TF_TOKENS:
            return _MT5_TF_TOKENS[token]
        if token in word_map:
            return word_map[token]
        match = re.fullmatch(
            r"(\d+)(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|week|weeks|mo|month|months|y|year|years)",
            token,
        )
        if match and int(match.group(1)) > 0:
            return f"{int(match.group(1))}{_UNIT_MAP[match.group(2)]}"
    return None


def code_of_name(stem: str, pattern: str | None) -> str | None:
    if pattern:
        match = re.search(pattern, file_name(stem))
        return match.group(1) if match else None
    first = stem.split("_")[0]
    if "_" not in stem and "-" in first:
        parts = first.split("-")
        tail = parts[1].lower() if len(parts) > 1 else ""
        if timeframe_of_name(tail) is not None or re.fullmatch(r"\d{4,8}", tail) or tail in ("ticks", "tick", "quotes", "trades", "bars", "ohlcv"):
            return parts[0] or None
    return first or None


def common_gap_timeframe(times_groups: list[np.ndarray], date_only: bool) -> str:
    if date_only:
        return "1d"
    gaps: Counter[int] = Counter()
    for arr in times_groups:
        if len(arr) >= 2:
            diffs = np.diff(np.sort(arr))
            pos = diffs[diffs > 0]
            if len(pos):
                gaps.update(pos.tolist())
    if not gaps:
        return "1d"
    gap = gaps.most_common(1)[0][0]
    if gap >= DAY_NS:
        return "1d"
    if gap < 60 * NS:
        return f"{max(1, round(gap / NS))}s"
    minutes = max(1, round(gap / (60 * NS)))
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def _is_date_only_token(text: str) -> bool:
    s = text.strip()
    return bool(_RE_DATE_SEP.match(s) or _RE_DATE_COMPACT.match(s))


def _is_time_of_day_token(text: str) -> bool:
    s = text.strip()
    return bool(_RE_TIME_OF_DAY.match(s) or _RE_TIME_COMPACT.match(s))


def _is_timestamp_like(text: str) -> bool:
    s = text.strip()
    if not s:
        return False
    if _RE_DATE_SEP.match(s) or _RE_DATE_COMPACT.match(s) or _RE_DATETIME_PREFIX.match(s) or _RE_COMPACT_DATETIME.match(s):
        return True
    if _RE_EPOCH_INT.match(s) or _RE_EPOCH_FLOAT.match(s):
        return True
    return ("-" in s or "/" in s or "." in s) and (":" in s or "T" in s)


def _try_float(text: str) -> float | None:
    s = text.strip() if text else ""
    if not s:
        return None
    try:
        val = float(s)
    except ValueError:
        if "," not in s:
            return None
        try:
            val = float(s.replace(",", ""))
        except ValueError:
            return None
    return val if math.isfinite(val) else None


def parse_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float, np.integer, np.floating)):
        val = float(value)
        return val if math.isfinite(val) else None
    return _try_float(str(value))


def parse_flags(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, np.integer)):
        return int(value)
    s = str(value).strip()
    if not s:
        return 0
    try:
        return int(float(s))
    except ValueError:
        return 0


def parse_trade_side(value: Any, *, invert_buyer_maker: bool = False) -> int:
    if value is None or value == "":
        return 0
    if invert_buyer_maker:
        s = str(value).strip().lower()
        return -1 if s in ("true", "1", "t", "yes", "y") else (1 if s in ("false", "0", "f", "no", "n") else 0)
    if isinstance(value, (int, np.integer)):
        v = int(value)
        return 1 if v > 0 else (-1 if v < 0 else 0)
    s = str(value).strip().lower()
    if s in ("buy", "b", "bid", "long", "1", "+1"):
        return 1
    if s in ("sell", "s", "ask", "short", "-1"):
        return -1
    if s in ("0", "unknown", "none", "m", "neutral"):
        return 0
    return normalize_trade_side("generic", s, normalized_taker=True)[0]


def split_line(line: str, delimiter: str) -> list[str]:
    stripped = line.rstrip("\r\n")
    if delimiter == "whitespace":
        return stripped.split()
    char = _DELIM_TO_CHAR[delimiter]
    assert char is not None
    if '"' not in stripped:
        return stripped.split(char)
    return next(csv.reader([stripped], delimiter=char))


def detect_delimiter(sample_lines: list[str], requested: str | None = None) -> str:
    if requested:
        key = _DELIM_ALIASES.get(requested.strip().lower(), "auto")
        if key != "auto":
            return key
    lines = [ln.rstrip("\r\n") for ln in sample_lines if ln.strip()][:50]
    if not lines:
        return "comma"
    candidates: list[tuple[float, int, int, str]] = []
    for priority, name in ((3, "tab"), (2, "comma"), (1, "semicolon")):
        counts = [len(split_line(ln, name)) for ln in lines]
        mode_cols, mode_freq = Counter(counts).most_common(1)[0]
        consistency = mode_freq / len(counts)
        if mode_cols >= 2 and consistency >= 0.8:
            candidates.append((consistency, mode_cols, priority, name))
    if candidates:
        candidates.sort(key=lambda item: (item[0] >= 0.95, round(item[0], 2), min(item[1], 12), item[2]), reverse=True)
        return candidates[0][3]
    ws_counts = [len(ln.split()) for ln in lines]
    ws_mode, ws_freq = Counter(ws_counts).most_common(1)[0]
    return "whitespace" if ws_mode >= 2 and (ws_freq / len(ws_counts)) >= 0.8 else "comma"


def detect_has_header(row0: list[str], row1: list[str] | None, requested: bool | None = None) -> bool:
    if requested is not None:
        return bool(requested)
    if not row0:
        return True
    normed = [normalize_header(cell) for cell in row0]
    if sum(1 for tok in normed if tok in _KNOWN_HEADER_TOKENS) >= 2 or any(tok in _STRONG_HEADER_TOKENS for tok in normed):
        return True
    data_like = sum(1 for cell in row0 if _try_float(cell) is not None or _is_timestamp_like(cell) or _is_time_of_day_token(cell))
    if data_like >= max(1, len(row0) // 2):
        return False
    if row1 is not None and sum(1 for c in row0 if _try_float(c) is not None) == 0 and sum(1 for c in row1 if _try_float(c) is not None) >= 2:
        return True
    return True


def _validate_hms(hh: int, mm: int, ss: int, frac_s: str | None) -> tuple[int, int, int, int] | None:
    if hh > 23 or mm > 59 or ss > 59:
        return None
    if not frac_s:
        return hh, mm, ss, 0
    if len(frac_s) > 9 or not frac_s.isdigit():
        return None
    return hh, mm, ss, int(frac_s.ljust(9, "0"))


def _parse_tod_fast(text: str) -> tuple[int, int, int, int] | None:
    n = len(text)
    if n >= 8 and text[2] == ":" and text[5] == ":":
        try:
            hh, mm, ss = int(text[0:2]), int(text[3:5]), int(text[6:8])
        except ValueError:
            return None
        if n == 8:
            return _validate_hms(hh, mm, ss, None)
        return _validate_hms(hh, mm, ss, text[9:]) if text[8] == "." and len(text) > 9 else None
    if n == 5 and text[2] == ":":
        try:
            return _validate_hms(int(text[0:2]), int(text[3:5]), 0, None)
        except ValueError:
            return None
    return None


def _parse_tod_regex(text: str) -> tuple[int, int, int, int] | None:
    m = _RE_TIME_OF_DAY.match(text)
    if m:
        return _validate_hms(int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else 0, m.group(4))
    mc = _RE_TIME_COMPACT.match(text)
    if mc:
        return _validate_hms(int(mc.group(1)), int(mc.group(2)), int(mc.group(3)), mc.group(4))
    return None


class FastTimeParser:
    """High-throughput timestamp parser with per-day UTC-offset caching (DST-safe)."""

    def __init__(self, zone: ZoneInfo, exchange_zone: ZoneInfo):
        self.zone = zone
        self.exchange_zone = exchange_zone
        self._day_cache: dict[tuple[int, int, int], tuple[int, bool, int] | None] = {}
        self._str_day_cache: dict[str, tuple[int, bool, int] | None] = {}

    def _day_info(self, y: int, m: int, d: int) -> tuple[int, bool, int] | None:
        key = (y, m, d)
        if key in self._day_cache:
            return self._day_cache[key]
        try:
            dt_start = datetime(y, m, d, 0, 0, 0, tzinfo=self.zone)
            dt_end = datetime(y, m, d, 23, 59, 59, tzinfo=self.zone)
            dt_ex = datetime(y, m, d, 0, 0, 0, tzinfo=self.exchange_zone)
        except ValueError:
            self._day_cache[key] = None
            return None
        info = (int(dt_start.timestamp()) * NS, dt_start.utcoffset() != dt_end.utcoffset(), int(dt_ex.timestamp()) * NS)
        self._day_cache[key] = info
        return info

    def _day_info_str(self, text: str) -> tuple[int, bool, int] | None:
        if text in self._str_day_cache:
            return self._str_day_cache[text]
        n = len(text)
        info: tuple[int, bool, int] | None = None
        if n == 10 and text[4] in "-./" and text[7] == text[4]:
            try:
                info = self._day_info(int(text[0:4]), int(text[5:7]), int(text[8:10]))
            except ValueError:
                info = None
        elif n == 8 and text.isdigit():
            info = self._day_info(int(text[0:4]), int(text[4:6]), int(text[6:8]))
        else:
            match = _RE_DATE_SEP.match(text)
            if match:
                info = self._day_info(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        self._str_day_cache[text] = info
        return info

    @staticmethod
    def _parse_tod_ns(text: str) -> tuple[int, int, int, int] | None:
        return _parse_tod_fast(text) or _parse_tod_regex(text)

    def _combine_date_tod(self, date_str: str, tod: tuple[int, int, int, int]) -> int | None:
        info = self._day_info_str(date_str)
        if info is None:
            return None
        midnight_ns, is_dst_day, _ = info
        hh, mm, ss, frac_ns = tod
        if not is_dst_day:
            return midnight_ns + (hh * 3600 + mm * 60 + ss) * NS + frac_ns
        if len(date_str) == 8 and date_str.isdigit():
            y, mo, d = int(date_str[0:4]), int(date_str[4:6]), int(date_str[6:8])
        else:
            parts = re.split(r"[-./]", date_str)
            y, mo, d = int(parts[0]), int(parts[1]), int(parts[2])
        return int(datetime(y, mo, d, hh, mm, ss, tzinfo=self.zone).timestamp()) * NS + frac_ns

    def parse_split(self, date_val: Any, time_val: Any) -> tuple[int | None, bool]:
        if date_val is None or date_val == "":
            return None, False
        d_str = date_val.strip() if isinstance(date_val, str) else str(date_val).strip()
        if not d_str:
            return None, False
        t_str = "" if time_val is None else (time_val.strip() if isinstance(time_val, str) else str(time_val).strip())
        if not t_str:
            return self.parse_single(d_str)
        tod = self._parse_tod_ns(t_str)
        if tod is None:
            return self.parse_single(f"{d_str} {t_str}")
        return self._combine_date_tod(d_str, tod), False

    def _parse_typed_scalar(self, value: Any) -> tuple[int | None, bool] | None:
        if isinstance(value, datetime):
            moment = value if value.tzinfo else value.replace(tzinfo=self.zone)
            return int(moment.timestamp() * 1_000_000) * 1000, False
        if isinstance(value, date):
            info = self._day_info(value.year, value.month, value.day)
            return (info[2], True) if info is not None else (None, False)
        if isinstance(value, (int, np.integer)):
            num = int(value)
            return self._parse_text(str(num)) if 10**7 <= num < 10**8 else (self._scale_epoch(num), False)
        if isinstance(value, (float, np.floating)):
            return (self._scale_epoch_float(float(value)), False) if math.isfinite(float(value)) else (None, False)
        return None

    def _parse_iso_fallback(self, text: str) -> tuple[int | None, bool]:
        normalized = text.replace("Z", "+00:00").replace("/", "-")
        if len(normalized) >= 10 and normalized[4] == "." and normalized[7] == ".":
            normalized = normalized[:4] + "-" + normalized[5:7] + "-" + normalized[8:]
        try:
            moment = datetime.fromisoformat(normalized)
        except ValueError:
            return None, False
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=self.zone)
        return int(moment.timestamp() * 1_000_000) * 1000, False

    def _parse_text(self, text: str) -> tuple[int | None, bool]:
        n = len(text)
        if n >= 16 and text[4] in "-./" and text[7] == text[4] and text[10] in " T" and not any(c in text[11:] for c in "+-Z"):
            tod = self._parse_tod_ns(text[11:])
            if tod is not None:
                return self._combine_date_tod(text[:10], tod), False
        if n in (8, 9, 10) and not any(c in text for c in ": T"):
            info = self._day_info_str(text)
            if info is not None:
                return info[2], True
            if n == 8 and text.isdigit():
                return None, False
        if n >= 13 and text[8] in " T" and text[:8].isdigit():
            tod = self._parse_tod_ns(text[9:])
            if tod is not None:
                return self._combine_date_tod(text[:8], tod), False
        if text[0].isdigit():
            if _RE_EPOCH_INT.match(text):
                return self._scale_epoch(int(text)), False
            if _RE_EPOCH_FLOAT.match(text):
                return self._scale_epoch_float(float(text)), False
        return self._parse_iso_fallback(text)

    def parse_single(self, value: Any) -> tuple[int | None, bool]:
        if value is None or value == "":
            return None, False
        typed = self._parse_typed_scalar(value)
        if typed is not None:
            return typed
        text = value.strip() if isinstance(value, str) else str(value).strip()
        return self._parse_text(text) if text else (None, False)

    @staticmethod
    def _scale_epoch(number: int) -> int:
        if number < 10**11:
            return number * NS
        if number < 10**14:
            return number * 10**6
        return number * 1000 if number < 10**17 else number

    @staticmethod
    def _scale_epoch_float(number: float) -> int:
        return int(round(number * NS)) if number < 10**11 else int(round(number * 10**6))


@dataclass
class ColumnMapping:
    kind: str
    preset: str
    date_idx: int | None = None
    time_of_day_idx: int | None = None
    time_idx: int | None = None
    code_idx: int | None = None
    fields: dict[str, int | None] = field(default_factory=dict)
    side_invert_buyer_maker: bool = False

    def detected_dict(self, columns: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}

        def label(idx: int | None) -> str:
            return columns[idx] if idx is not None and 0 <= idx < len(columns) else str(idx)

        if self.date_idx is not None and self.time_of_day_idx is not None:
            out["date"] = label(self.date_idx)
            out["timeOfDay"] = label(self.time_of_day_idx)
        elif self.time_idx is not None:
            out["time"] = label(self.time_idx)
        if self.code_idx is not None:
            out["code"] = label(self.code_idx)
        for name, idx in self.fields.items():
            if idx is not None:
                out[name] = label(idx)
        return out


@dataclass
class FileProbe:
    path: str
    name: str
    is_parquet: bool
    file_bytes: int
    delimiter: str | None
    has_header: bool
    columns: list[str]
    sample_rows: list[list[str]]
    mapping: ColumnMapping | None
    problem: str | None
    preview_complete: bool
    estimated_rows: int
    header_bytes: int
    preview_raw_rows: list[list[Any]] = field(default_factory=list)


def _lookup_col_spec(ref: Any, columns: list[str], norm_map: dict[str, int]) -> int | None:
    if ref is None or ref == "":
        return None
    if isinstance(ref, int):
        return ref if 0 <= ref < len(columns) else None
    text = str(ref).strip()
    if not text:
        return None
    if text.isdigit():
        idx = int(text)
        return idx if 0 <= idx < len(columns) else None
    if text.lower().startswith("col_") and text[4:].isdigit():
        idx = int(text[4:])
        return idx if 0 <= idx < len(columns) else None
    for idx, col in enumerate(columns):
        if col == text or col.strip().lower() == text.lower():
            return idx
    return norm_map.get(normalize_header(text))


def _first_match(norm_map: dict[str, int], aliases: tuple[str, ...]) -> int | None:
    return next((norm_map[name] for name in aliases if name in norm_map), None)


def _rows_have_split_dt(sample_rows: list[list[Any]], date_idx: int, tod_idx: int) -> bool:
    checked = 0
    hits = 0
    for row in sample_rows[:20]:
        if date_idx >= len(row) or tod_idx >= len(row):
            continue
        d_val, t_val = str(row[date_idx]).strip(), str(row[tod_idx]).strip()
        if d_val and t_val:
            checked += 1
            if _is_date_only_token(d_val) and _is_time_of_day_token(t_val):
                hits += 1
    return checked > 0 and hits >= max(1, (checked * 3) // 4)


def _sample_looks_ohlc(sample_rows: list[list[Any]], offset: int) -> bool:
    ok = checked = 0
    for row in sample_rows[:20]:
        if offset + 3 >= len(row):
            continue
        vals = [_try_float(str(row[offset + k])) for k in range(4)]
        if any(v is None for v in vals):
            continue
        o, h, lo, c = vals[0], vals[1], vals[2], vals[3]
        assert o is not None and h is not None and lo is not None and c is not None
        checked += 1
        if h >= max(o, c, lo) and lo <= min(o, c, h) and (o <= 0 or (lo >= 0.25 * o and h <= 4.0 * o)):
            ok += 1
    return checked > 0 and (ok / checked) >= 0.85


def _sample_looks_quotes(sample_rows: list[list[Any]], offset: int) -> bool:
    q_ok = q_checked = 0
    for row in sample_rows[:20]:
        if offset + 1 >= len(row):
            continue
        b, a = _try_float(str(row[offset])), _try_float(str(row[offset + 1]))
        if b is not None and a is not None:
            q_checked += 1
            if b > 0 and a > 0 and b <= a <= b * 1.15:
                q_ok += 1
    return q_checked > 0 and (q_ok / q_checked) >= 0.8


def _guess_headerless_kind(sample_rows: list[list[Any]], offset: int, rem: int, split_dt: bool) -> tuple[str, str]:
    if rem >= 4 and _sample_looks_ohlc(sample_rows, offset):
        return "bars", ("mt5_bars" if split_dt and rem >= 7 else "generic_ohlcv")
    if rem >= 2:
        if _sample_looks_quotes(sample_rows, offset):
            return "quotes", ("mt5_ticks" if split_dt and rem >= 5 else "generic_quotes")
        return "trades", "generic_trades"
    return "bars", "generic_ohlcv"


def _build_headerless_fields(
    kind: str, preset: str, offset: int, ncols: int, sample_rows: list[list[Any]]
) -> dict[str, int | None]:
    rem = ncols - offset
    if kind == "bars":
        fields: dict[str, int | None] = {
            "open": offset if offset < ncols else None,
            "high": offset + 1 if offset + 1 < ncols else None,
            "low": offset + 2 if offset + 2 < ncols else None,
            "close": offset + 3 if offset + 3 < ncols else None,
        }
        if preset == "mt5_bars" and rem >= 7:
            fields.update({"tick_volume": offset + 4, "volume": offset + 5, "spread": offset + 6})
        elif rem >= 5:
            fields["volume"] = offset + 4
        return fields
    if kind == "quotes":
        fields = {"bid": offset if offset < ncols else None, "ask": offset + 1 if offset + 1 < ncols else None}
        if preset == "mt5_ticks" and rem >= 5:
            fields["flags"] = offset + 4
        elif rem == 3 and offset + 2 < ncols:
            flag_like = all(
                (v := _try_float(str(r[offset + 2]))) is not None and v == int(v) and 0 <= v <= 1024
                for r in sample_rows[:10]
                if offset + 2 < len(r)
            )
            if flag_like:
                fields["flags"] = offset + 2
        return fields
    fields = {"price": offset if offset < ncols else None, "size": offset + 1 if offset + 1 < ncols else None}
    if rem >= 3:
        fields["side"] = offset + 2
    return fields


def _infer_headerless(ncols: int, sample_rows: list[list[Any]], want_kind: str | None, want_preset: str | None) -> ColumnMapping:
    split_dt = ncols >= 2 and _rows_have_split_dt(sample_rows, 0, 1)
    offset = 2 if split_dt else 1
    rem = ncols - offset
    eff_preset = want_preset if want_preset and want_preset != "auto" else None
    eff_kind = want_kind or (_PRESET_DEFAULT_KIND.get(eff_preset) if eff_preset else None)
    if eff_kind is None:
        eff_kind, auto_preset = _guess_headerless_kind(sample_rows, offset, rem, split_dt)
        eff_preset = eff_preset or auto_preset
    default_presets = {
        "bars": "mt5_bars" if split_dt and rem >= 7 else "generic_ohlcv",
        "quotes": "mt5_ticks" if split_dt and rem >= 5 else "generic_quotes",
        "trades": "generic_trades",
    }
    preset = eff_preset or default_presets[eff_kind]
    return ColumnMapping(
        kind=eff_kind,
        preset=preset,
        date_idx=0 if split_dt else None,
        time_of_day_idx=1 if split_dt else None,
        time_idx=None if split_dt else (0 if ncols >= 1 else None),
        fields=_build_headerless_fields(eff_kind, preset, offset, ncols, sample_rows),
    )


def _detect_headered_kind(
    bar_hits: dict[str, int | None], quote_hits: dict[str, int | None], trade_hits: dict[str, int | None],
    want_kind: str | None, want_preset: str | None,
) -> str:
    explicit = want_kind or (_PRESET_DEFAULT_KIND.get(want_preset) if want_preset else None)
    if explicit is not None:
        return explicit
    if all(bar_hits[k] is not None for k in ("open", "high", "low", "close")):
        return "bars"
    if quote_hits["bid"] is not None and quote_hits["ask"] is not None:
        return "quotes"
    if trade_hits["price"] is not None and trade_hits["size"] is not None:
        return "trades"
    return "bars"


def _detect_headered_time(norm_map: dict[str, int], sample_rows: list[list[Any]]) -> tuple[int | None, int | None, int | None]:
    date_idx = _first_match(norm_map, _DATE_ONLY_COLS)
    tod_idx = _first_match(norm_map, _TIME_OF_DAY_COLS)
    if date_idx is not None and tod_idx is not None and date_idx != tod_idx and _rows_have_split_dt(sample_rows, date_idx, tod_idx):
        return date_idx, tod_idx, None
    return None, None, _first_match(norm_map, _COMBINED_TIME_COLS)


def _infer_headered(
    columns: list[str],
    norm_list: list[str],
    norm_map: dict[str, int],
    sample_rows: list[list[Any]],
    want_kind: str | None,
    want_preset: str | None,
) -> ColumnMapping:
    has_angle = any(c.strip().startswith("<") and c.strip().endswith(">") for c in columns)
    bar_hits = {f: _first_match(norm_map, aliases) for f, aliases in _BAR_COLS.items()}
    if bar_hits["close"] is None and "price" in norm_map and all(bar_hits[k] is not None for k in ("open", "high", "low")):
        bar_hits["close"] = norm_map["price"]
    quote_hits = {f: _first_match(norm_map, aliases) for f, aliases in _QUOTE_COLS.items()}
    trade_hits = {f: _first_match(norm_map, aliases) for f, aliases in _TRADE_COLS.items()}

    eff_kind = _detect_headered_kind(bar_hits, quote_hits, trade_hits, want_kind, want_preset)
    date_idx, tod_idx, time_idx = _detect_headered_time(norm_map, sample_rows)
    code_idx = _first_match(norm_map, _CODE_COLS)
    if eff_kind == "bars":
        preset = want_preset or ("mt5_bars" if (has_angle or bar_hits["tick_volume"] is not None) else "generic_ohlcv")
        return ColumnMapping("bars", preset, date_idx, tod_idx, time_idx, code_idx, bar_hits)
    if eff_kind == "quotes":
        preset = want_preset or ("mt5_ticks" if (has_angle or quote_hits["flags"] is not None) else "generic_quotes")
        return ColumnMapping("quotes", preset, date_idx, tod_idx, time_idx, code_idx, quote_hits)
    side_idx = trade_hits["side"]
    invert_bm = side_idx is not None and norm_list[side_idx] == "is_buyer_maker"
    return ColumnMapping("trades", want_preset or "generic_trades", date_idx, tod_idx, time_idx, code_idx, trade_hits, invert_bm)


def _apply_column_overrides(
    mapping: ColumnMapping, spec: dict[str, Any], columns: list[str], norm_list: list[str], norm_map: dict[str, int]
) -> None:
    given = spec.get("columns") or {}
    if spec.get("codeColumn") is not None:
        mapping.code_idx = _lookup_col_spec(spec["codeColumn"], columns, norm_map)
    if "code" in given:
        mapping.code_idx = _lookup_col_spec(given["code"], columns, norm_map)

    if "date" in given or "timeOfDay" in given:
        d_ov = _lookup_col_spec(given.get("date"), columns, norm_map)
        t_ov = _lookup_col_spec(given.get("timeOfDay"), columns, norm_map)
        if d_ov is not None and t_ov is not None:
            mapping.date_idx, mapping.time_of_day_idx, mapping.time_idx = d_ov, t_ov, None
        elif d_ov is not None:
            mapping.date_idx, mapping.time_of_day_idx, mapping.time_idx = None, None, d_ov
    if given.get("time") not in (None, ""):
        t_col = _lookup_col_spec(given["time"], columns, norm_map)
        if given.get("date") not in (None, ""):
            mapping.date_idx, mapping.time_of_day_idx, mapping.time_idx = _lookup_col_spec(given["date"], columns, norm_map), t_col, None
        else:
            mapping.date_idx, mapping.time_of_day_idx, mapping.time_idx = None, None, t_col

    aliases = {"tickVolume": "tick_volume", "bidSize": "bid_size", "askSize": "ask_size"}
    for raw_field, col_ref in given.items():
        if raw_field in ("time", "date", "timeOfDay", "code"):
            continue
        field_name = aliases.get(raw_field, raw_field)
        idx = None if col_ref in (None, "") else _lookup_col_spec(col_ref, columns, norm_map)
        mapping.fields[field_name] = idx
        if field_name == "side" and idx is not None and idx < len(norm_list):
            mapping.side_invert_buyer_maker = norm_list[idx] == "is_buyer_maker"


def _validate_mapping(mapping: ColumnMapping) -> str | None:
    has_time = (mapping.time_idx is not None) or (mapping.date_idx is not None and mapping.time_of_day_idx is not None)
    if mapping.kind == "bars":
        if not has_time or not all(mapping.fields.get(f) is not None for f in ("open", "high", "low", "close")):
            return t("Needs a time or date column and open, high, low and close")
    elif mapping.kind == "quotes":
        if not has_time or mapping.fields.get("bid") is None or mapping.fields.get("ask") is None:
            return t("Needs a time or date column and bid and ask")
    elif mapping.kind == "trades":
        if not has_time or mapping.fields.get("price") is None or mapping.fields.get("size") is None:
            return t("Needs a time or date column and price and size")
    return None


def resolve_mapping(
    columns: list[str], sample_rows: list[list[Any]], has_header: bool, spec: dict[str, Any]
) -> tuple[ColumnMapping | None, str | None]:
    want_kind = (spec.get("kind") or "").strip().lower() or None
    if want_kind == "auto":
        want_kind = None
    if want_kind == "ohlcv":
        want_kind = "bars"
    if want_kind is not None and want_kind not in ("bars", "quotes", "trades"):
        return None, t("Imports of {kind} are not supported; choose bars, quotes, or trades", kind=want_kind)
    want_preset = (spec.get("preset") or "").strip().lower() or None
    if want_preset == "auto":
        want_preset = None

    norm_list = [normalize_header(c) for c in columns]
    norm_map = {norm: idx for idx, norm in reversed(list(enumerate(norm_list))) if norm}

    mapping = (
        _infer_headered(columns, norm_list, norm_map, sample_rows, want_kind, want_preset)
        if has_header
        else _infer_headerless(len(columns), sample_rows, want_kind, want_preset)
    )
    _apply_column_overrides(mapping, spec, columns, norm_list, norm_map)
    return mapping, _validate_mapping(mapping)
