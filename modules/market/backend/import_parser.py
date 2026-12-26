"""Streaming, format-aware parser for Market local data imports.

Handles CSV, TSV, TXT, and Parquet files with millisecond head-sampled preview and
bounded-memory chunked streaming (PyArrow C++ vectorized fast path + per-row Python fallback).
"""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq
from talyx_sdk.i18n import t

from .common import NS
from .import_schema import (  # noqa: F401 - re-exported for callers
    _DELIM_TO_CHAR,
    CHUNK_ROWS,
    MAX_REJECTED_CAPTURE,
    PREVIEW_BYTES,
    PREVIEW_ROWS,
    SAMPLE_CELL_CHARS,
    SAMPLE_COLS_LIMIT,
    SAMPLE_ROWS_LIMIT,
    SUPPORTED_EXTENSIONS,
    ColumnMapping,
    FastTimeParser,
    FileProbe,
    code_of_name,
    common_gap_timeframe,
    detect_delimiter,
    detect_has_header,
    file_name,
    normalize_header,
    parse_flags,
    parse_number,
    parse_trade_side,
    resolve_mapping,
    split_line,
    timeframe_of_name,
)


def _safe_decode_head(raw: bytes, *, truncated: bool) -> str:
    if not truncated:
        return raw.decode("utf-8-sig")
    for trim in range(4):
        try:
            return (raw[:-trim] if trim else raw).decode("utf-8-sig")
        except UnicodeDecodeError:
            if trim == 3:
                raise
    return raw.decode("utf-8-sig")


def _format_sample_rows(rows: list[list[Any]]) -> list[list[str]]:
    return [[str(cell)[:SAMPLE_CELL_CHARS] for cell in row[:SAMPLE_COLS_LIMIT]] for row in rows[:SAMPLE_ROWS_LIMIT]]


def _probe_parquet(path: str, name: str, spec: dict[str, Any], content: bytes | None) -> FileProbe:
    pf = pq.ParquetFile(io.BytesIO(content) if content is not None else path)
    file_bytes = len(content) if content is not None else Path(path).stat().st_size
    total_rows = int(pf.metadata.num_rows) if pf.metadata is not None else 0
    columns = list(pf.schema_arrow.names)
    raw_rows: list[list[Any]] = []
    if total_rows > 0:
        for batch in pf.iter_batches(batch_size=PREVIEW_ROWS):
            cols_py = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
            for r in range(batch.num_rows):
                raw_rows.append([cols_py[c][r] for c in range(batch.num_columns)])
                if len(raw_rows) >= PREVIEW_ROWS:
                    break
            if len(raw_rows) >= PREVIEW_ROWS:
                break
    mapping, problem = resolve_mapping(columns, raw_rows, True, spec)
    return FileProbe(
        path=path, name=name, is_parquet=True, file_bytes=file_bytes, delimiter=None, has_header=True,
        columns=columns, sample_rows=_format_sample_rows(raw_rows), mapping=mapping, problem=problem,
        preview_complete=(total_rows <= PREVIEW_ROWS), estimated_rows=total_rows, header_bytes=0,
        preview_raw_rows=raw_rows,
    )


def _probe_text(path: str, name: str, spec: dict[str, Any], content: bytes | None) -> FileProbe:
    if content is not None:
        file_bytes, truncated, head_bytes = len(content), len(content) > PREVIEW_BYTES, content[:PREVIEW_BYTES]
    else:
        p = Path(path)
        file_bytes = p.stat().st_size
        truncated = file_bytes > PREVIEW_BYTES
        with p.open("rb") as fh:
            head_bytes = fh.read(PREVIEW_BYTES)

    lines = _safe_decode_head(head_bytes, truncated=truncated).splitlines(keepends=True)
    if truncated and lines:
        lines = lines[:-1]
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return FileProbe(path, name, False, file_bytes, "comma", True, [], [], None, t("File is empty"), True, 0, 0)

    delimiter = detect_delimiter(non_empty, spec.get("delimiter"))
    row0 = split_line(non_empty[0], delimiter)
    row1 = split_line(non_empty[1], delimiter) if len(non_empty) > 1 else None
    has_header = detect_has_header(row0, row1, spec.get("hasHeader"))
    columns = [c.strip() for c in row0] if has_header else [str(i) for i in range(len(row0))]
    data_lines = non_empty[1:] if has_header else non_empty
    header_bytes = len(non_empty[0].encode("utf-8")) if has_header else 0

    raw_rows = [split_line(ln, delimiter) for ln in data_lines[:PREVIEW_ROWS]]
    preview_complete = (not truncated) and (len(data_lines) <= PREVIEW_ROWS)
    if preview_complete:
        estimated_rows = len(data_lines)
    else:
        sample_lines = data_lines[:PREVIEW_ROWS]
        avg_bytes = sum(len(ln.encode("utf-8")) for ln in sample_lines) / max(1, len(sample_lines))
        estimated_rows = max(len(sample_lines), int(round(max(0, file_bytes - header_bytes) / avg_bytes))) if avg_bytes > 0 else len(sample_lines)

    mapping, problem = resolve_mapping(columns, raw_rows, has_header, spec)
    return FileProbe(
        path=path, name=name, is_parquet=False, file_bytes=file_bytes, delimiter=delimiter, has_header=has_header,
        columns=columns, sample_rows=_format_sample_rows(raw_rows), mapping=mapping, problem=problem,
        preview_complete=preview_complete, estimated_rows=estimated_rows, header_bytes=header_bytes,
        preview_raw_rows=raw_rows,
    )


def probe_file(path: str, spec: dict[str, Any], *, content: bytes | None = None) -> FileProbe:
    """Read only metadata + small head sample (<= 256 KB) to inspect schema and estimate total rows."""
    name = file_name(path)
    lower = name.lower()
    if not lower.endswith(SUPPORTED_EXTENSIONS):
        return FileProbe(path, name, False, 0, None, True, [], [], None, t("Only CSV, TSV, TXT and Parquet files are imported"), True, 0, 0)
    if lower.endswith(".parquet"):
        return _probe_parquet(path, name, spec, content)
    return _probe_text(path, name, spec, content)


@dataclass
class ParsedChunk:
    by_code: dict[str, dict[str, np.ndarray]]
    date_only: bool
    rejected: list[dict[str, Any]]
    rejected_total: int


def _extract_code_and_time(
    row: list[Any], mapping: ColumnMapping, file_code: str | None, time_parser: FastTimeParser
) -> tuple[str | None, int | None, bool, str | None]:
    n_row = len(row)
    c_idx = mapping.code_idx
    code = (str(row[c_idx]).strip() if c_idx is not None and c_idx < n_row and row[c_idx] is not None else "") or file_code
    if not code:
        return None, None, False, t("missing instrument code")
    if mapping.date_idx is not None and mapping.time_of_day_idx is not None:
        raw_d = row[mapping.date_idx] if mapping.date_idx < n_row else None
        raw_t = row[mapping.time_of_day_idx] if mapping.time_of_day_idx < n_row else None
        moment, is_date = time_parser.parse_split(raw_d, raw_t)
        raw_label: Any = f"{raw_d} {raw_t}".strip()
    else:
        assert mapping.time_idx is not None
        raw_label = row[mapping.time_idx] if mapping.time_idx < n_row else None
        moment, is_date = time_parser.parse_single(raw_label)
    if moment is None:
        return None, None, False, t("time {time_column} is not a date or time", time_column=repr(raw_label))
    return code.upper(), moment, is_date, None


def _resolve_bar_volume(row: list[Any], v_i: int | None, tv_i: int | None) -> tuple[float | None, str | None]:
    n_row = len(row)
    vol = parse_number(row[v_i] if v_i is not None and v_i < n_row else None)
    tvol = parse_number(row[tv_i] if tv_i is not None and tv_i < n_row else None)
    if (vol is not None and vol < 0) or (tvol is not None and tvol < 0):
        return None, t("volume cannot be negative")
    if vol is None or (vol == 0.0 and tvol is not None and tvol > 0.0):
        return (tvol if tvol is not None else (0.0 if vol == 0.0 else math.nan)), None
    return vol, None


def _parse_bar_row_values(
    row: list[Any], o_i: int, h_i: int, l_i: int, c_i: int, v_i: int | None, tv_i: int | None, sp_i: int | None
) -> tuple[tuple[float, float, float, float, float, float] | None, str | None]:
    n_row = len(row)
    o = parse_number(row[o_i] if o_i < n_row else None)
    h = parse_number(row[h_i] if h_i < n_row else None)
    lo = parse_number(row[l_i] if l_i < n_row else None)
    c = parse_number(row[c_i] if c_i < n_row else None)
    if o is None or h is None or lo is None or c is None:
        missing = [n for n, v in (("open", o), ("high", h), ("low", lo), ("close", c)) if v is None]
        return None, t("{missing} is not a number", missing=", ".join(missing))
    if h < max(o, c, lo) or lo > min(o, c, h):
        return None, t("high is below or low is above the other prices")
    final_vol, vol_err = _resolve_bar_volume(row, v_i, tv_i)
    if vol_err is not None or final_vol is None:
        return None, vol_err or t("volume cannot be negative")
    sp_val = parse_number(row[sp_i] if sp_i is not None and sp_i < n_row else None)
    return (o, h, lo, c, final_vol, math.nan if sp_val is None else sp_val), None


def _parse_bars_rows(
    rows: list[list[Any]], line_numbers: list[int] | int, mapping: ColumnMapping,
    file_code: str | None, time_parser: FastTimeParser, max_rejected: int,
) -> ParsedChunk:
    o_i, h_i, l_i, c_i = mapping.fields["open"], mapping.fields["high"], mapping.fields["low"], mapping.fields["close"]
    v_i, tv_i, sp_i = mapping.fields.get("volume"), mapping.fields.get("tick_volume"), mapping.fields.get("spread")
    assert o_i is not None and h_i is not None and l_i is not None and c_i is not None
    has_list = isinstance(line_numbers, list)
    start_line = 0 if has_list else line_numbers
    rejected: list[dict[str, Any]] = []
    rejected_total = 0
    date_only = True
    acc: dict[str, list[list]] = {}

    for offset, row in enumerate(rows):
        line = line_numbers[offset] if has_list else (start_line + offset)
        key, moment, is_date, err = _extract_code_and_time(row, mapping, file_code, time_parser)
        if err is not None or key is None or moment is None:
            rejected_total += 1
            if len(rejected) < max_rejected:
                rejected.append({"line": line, "reason": err or t("missing instrument code")})
            continue
        vals, val_err = _parse_bar_row_values(row, o_i, h_i, l_i, c_i, v_i, tv_i, sp_i)
        if val_err is not None or vals is None:
            rejected_total += 1
            if len(rejected) < max_rejected:
                rejected.append({"line": line, "reason": val_err or t("invalid bar row")})
            continue
        o, h, lo, c, final_vol, sp_val = vals
        date_only = date_only and is_date
        bucket = acc.setdefault(key, [[], [], [], [], [], [], [], []] if sp_i is not None else [[], [], [], [], [], [], []])
        for pos, val in enumerate((moment, o, h, lo, c, final_vol, line)):
            bucket[pos].append(val)
        if sp_i is not None:
            bucket[7].append(sp_val)

    by_code: dict[str, dict[str, np.ndarray]] = {}
    for key, b in acc.items():
        cols: dict[str, np.ndarray] = {
            "time": np.asarray(b[0], dtype=np.int64), "open": np.asarray(b[1], dtype=np.float64),
            "high": np.asarray(b[2], dtype=np.float64), "low": np.asarray(b[3], dtype=np.float64),
            "close": np.asarray(b[4], dtype=np.float64), "volume": np.asarray(b[5], dtype=np.float64),
            "_line": np.asarray(b[6], dtype=np.int64),
        }
        if sp_i is not None:
            cols["spread"] = np.asarray(b[7], dtype=np.float64)
        by_code[key] = cols
    return ParsedChunk(by_code, date_only, rejected, rejected_total)


def _parse_quotes_rows(
    rows: list[list[Any]], line_numbers: list[int] | int, mapping: ColumnMapping,
    file_code: str | None, time_parser: FastTimeParser, max_rejected: int,
) -> ParsedChunk:
    b_i, a_i, f_i = mapping.fields["bid"], mapping.fields["ask"], mapping.fields.get("flags")
    assert b_i is not None and a_i is not None
    has_list = isinstance(line_numbers, list)
    start_line = 0 if has_list else line_numbers
    rejected: list[dict[str, Any]] = []
    rejected_total = 0
    date_only = True
    acc: dict[str, list[list]] = {}

    for offset, row in enumerate(rows):
        line = line_numbers[offset] if has_list else (start_line + offset)
        key, moment, is_date, err = _extract_code_and_time(row, mapping, file_code, time_parser)
        if err is not None or key is None or moment is None:
            rejected_total += 1
            if len(rejected) < max_rejected:
                rejected.append({"line": line, "reason": err or t("missing instrument code")})
            continue
        n_row = len(row)
        bid = parse_number(row[b_i] if b_i < n_row else None)
        ask = parse_number(row[a_i] if a_i < n_row else None)
        if bid is None and ask is None:
            rejected_total += 1
            if len(rejected) < max_rejected:
                rejected.append({"line": line, "reason": t("bid and ask are both missing")})
            continue
        flags = parse_flags(row[f_i] if f_i is not None and f_i < n_row else None)
        date_only = date_only and is_date
        bucket = acc.setdefault(key, [[], [], [], [], []])
        bucket[0].append(moment)
        bucket[1].append(math.nan if bid is None else bid)
        bucket[2].append(math.nan if ask is None else ask)
        bucket[3].append(flags)
        bucket[4].append(line)

    by_code = {
        key: {
            "time": np.asarray(b[0], dtype=np.int64), "bid": np.asarray(b[1], dtype=np.float64),
            "ask": np.asarray(b[2], dtype=np.float64), "flags": np.asarray(b[3], dtype=np.int32),
            "_line": np.asarray(b[4], dtype=np.int64),
        }
        for key, b in acc.items()
    }
    return ParsedChunk(by_code, date_only, rejected, rejected_total)


def _parse_trades_rows(
    rows: list[list[Any]], line_numbers: list[int] | int, mapping: ColumnMapping,
    file_code: str | None, time_parser: FastTimeParser, max_rejected: int,
) -> ParsedChunk:
    p_i, s_i, d_i = mapping.fields["price"], mapping.fields["size"], mapping.fields.get("side")
    assert p_i is not None and s_i is not None
    has_list = isinstance(line_numbers, list)
    start_line = 0 if has_list else line_numbers
    rejected: list[dict[str, Any]] = []
    rejected_total = 0
    date_only = True
    acc: dict[str, list[list]] = {}

    for offset, row in enumerate(rows):
        line = line_numbers[offset] if has_list else (start_line + offset)
        key, moment, is_date, err = _extract_code_and_time(row, mapping, file_code, time_parser)
        if err is not None or key is None or moment is None:
            rejected_total += 1
            if len(rejected) < max_rejected:
                rejected.append({"line": line, "reason": err or t("missing instrument code")})
            continue
        n_row = len(row)
        price = parse_number(row[p_i] if p_i < n_row else None)
        size = parse_number(row[s_i] if s_i < n_row else None)
        if price is None or size is None:
            missing = [n for n, v in (("price", price), ("size", size)) if v is None]
            rejected_total += 1
            if len(rejected) < max_rejected:
                rejected.append({"line": line, "reason": t("{missing} is not a number", missing=", ".join(missing))})
            continue
        if size < 0:
            rejected_total += 1
            if len(rejected) < max_rejected:
                rejected.append({"line": line, "reason": t("size cannot be negative")})
            continue
        side = parse_trade_side(row[d_i] if d_i is not None and d_i < n_row else None, invert_buyer_maker=mapping.side_invert_buyer_maker)
        date_only = date_only and is_date
        bucket = acc.setdefault(key, [[], [], [], [], []])
        bucket[0].append(moment)
        bucket[1].append(price)
        bucket[2].append(size)
        bucket[3].append(side)
        bucket[4].append(line)

    by_code = {
        key: {
            "time": np.asarray(b[0], dtype=np.int64), "price": np.asarray(b[1], dtype=np.float64),
            "size": np.asarray(b[2], dtype=np.float64), "side": np.asarray(b[3], dtype=np.int8),
            "_line": np.asarray(b[4], dtype=np.int64),
        }
        for key, b in acc.items()
    }
    return ParsedChunk(by_code, date_only, rejected, rejected_total)


def _parse_rows_chunk(
    rows: list[list[Any]], line_numbers: list[int] | int, mapping: ColumnMapping,
    file_code: str | None, time_parser: FastTimeParser, max_rejected: int,
) -> ParsedChunk:
    if mapping.kind == "bars":
        return _parse_bars_rows(rows, line_numbers, mapping, file_code, time_parser, max_rejected)
    if mapping.kind == "quotes":
        return _parse_quotes_rows(rows, line_numbers, mapping, file_code, time_parser, max_rejected)
    return _parse_trades_rows(rows, line_numbers, mapping, file_code, time_parser, max_rejected)


def parse_preview_chunk(
    probe: FileProbe, file_code: str | None, time_parser: FastTimeParser, max_rejected: int = MAX_REJECTED_CAPTURE
) -> ParsedChunk:
    assert probe.mapping is not None
    return _parse_rows_chunk(probe.preview_raw_rows, 2 if probe.has_header else 1, probe.mapping, file_code, time_parser, max_rejected)


def _arrow_timestamp_to_ns(arr: pa.Array) -> tuple[np.ndarray | None, bool]:
    dtype = arr.type
    if pa.types.is_timestamp(dtype):
        if dtype.tz is None:
            return None, False
        ns_arr = arr.cast(pa.timestamp("ns", tz="UTC")).to_numpy(zero_copy_only=False).view("int64")
        return np.asarray(ns_arr, dtype=np.int64), False
    if pa.types.is_integer(dtype):
        vals = arr.to_numpy(zero_copy_only=False)
        if not len(vals):
            return np.empty(0, dtype=np.int64), False
        first = int(vals[0])
        if first >= 10**17:
            return np.asarray(vals, dtype=np.int64), False
        if first >= 10**14:
            return np.asarray(vals, dtype=np.int64) * 1000, False
        if first >= 10**11:
            return np.asarray(vals, dtype=np.int64) * 10**6, False
        if first >= 10**9:
            return np.asarray(vals, dtype=np.int64) * NS, False
    return None, False


def _vectorize_tod_ns(tod_col: pa.Array) -> np.ndarray | None:
    n = len(tod_col)
    if n == 0:
        return np.empty(0, dtype=np.int64)
    if tod_col.null_count > 0 or tod_col.offset != 0:
        return None
    mm = pc.min_max(pc.utf8_length(tod_col)).as_py()
    if mm is None or mm["min"] != mm["max"] or int(mm["min"]) not in (8, 12):
        return None
    width = int(mm["min"])
    buf = tod_col.buffers()[2]
    if buf is None or len(buf) < n * width:
        return None
    raw = np.frombuffer(buf, dtype=np.uint8, count=n * width).reshape(n, width)
    if not (bool(np.all(raw[:, 2] == 58)) and bool(np.all(raw[:, 5] == 58))):
        return None
    digit_cols = [0, 1, 3, 4, 6, 7]
    if width == 12:
        if not bool(np.all(raw[:, 8] == 46)):
            return None
        digit_cols.extend((9, 10, 11))
    digits = raw[:, digit_cols]
    if bool(np.any((digits < 48) | (digits > 57))):
        return None
    d = (digits - 48).astype(np.int64, copy=False)
    hh, mi, ss = d[:, 0] * 10 + d[:, 1], d[:, 2] * 10 + d[:, 3], d[:, 4] * 10 + d[:, 5]
    if bool(np.any((hh > 23) | (mi > 59) | (ss > 59))):
        return None
    tod_ns = (hh * 3600 + mi * 60 + ss) * NS
    return tod_ns + (d[:, 6] * 100 + d[:, 7] * 10 + d[:, 8]) * 1_000_000 if width == 12 else tod_ns


def _vectorize_split_dt(date_col: pa.Array, tod_col: pa.Array, time_parser: FastTimeParser) -> np.ndarray | None:
    if len(date_col) == 0:
        return np.empty(0, dtype=np.int64)
    if date_col.null_count > 0 or tod_col.null_count > 0:
        return None
    tod_ns = _vectorize_tod_ns(tod_col)
    if tod_ns is None:
        return None
    encoded = pc.dictionary_encode(date_col)
    unique_dates = encoded.dictionary.to_pylist()
    day_midnights = np.empty(len(unique_dates), dtype=np.int64)
    for i, d_str in enumerate(unique_dates):
        info = time_parser._day_info_str(d_str.strip()) if d_str else None
        if info is None or info[1]:
            return None
        day_midnights[i] = info[0]
    return day_midnights[encoded.indices.to_numpy(zero_copy_only=False)] + tod_ns


def _vectorize_single_dt(time_col: pa.Array, time_parser: FastTimeParser) -> tuple[np.ndarray | None, bool]:
    if len(time_col) == 0:
        return np.empty(0, dtype=np.int64), True
    if time_col.null_count > 0:
        return None, False
    mm = pc.min_max(pc.utf8_length(time_col)).as_py()
    if mm is None or mm["min"] != mm["max"]:
        return None, False
    width = int(mm["min"])
    if width in (8, 10):
        encoded = pc.dictionary_encode(time_col)
        unique_dates = encoded.dictionary.to_pylist()
        ex_midnights = np.empty(len(unique_dates), dtype=np.int64)
        for i, d_str in enumerate(unique_dates):
            info = time_parser._day_info_str(d_str.strip()) if d_str else None
            if info is None:
                return None, False
            ex_midnights[i] = info[2]
        return ex_midnights[encoded.indices.to_numpy(zero_copy_only=False)], True
    if width in (19, 23):
        vec = _vectorize_split_dt(pc.utf8_slice_codeunits(time_col, 0, 10), pc.utf8_slice_codeunits(time_col, 11, width), time_parser)
        return vec, False
    return None, False


def _cast_float64_col(col: pa.Array, *, allow_null: bool) -> np.ndarray | None:
    if not allow_null and col.null_count > 0:
        return None
    try:
        casted = pc.cast(col, pa.float64())
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        return None
    if allow_null and casted.null_count > 0:
        casted = pc.fill_null(casted, math.nan)
    arr = np.asarray(casted.to_numpy(zero_copy_only=False), dtype=np.float64)
    if (not allow_null and not bool(np.all(np.isfinite(arr)))) or (allow_null and bool(np.any(np.isinf(arr)))):
        return None
    return arr


def _can_use_arrow_csv(probe: FileProbe, file_code: str | None) -> str | None:
    if probe.is_parquet or probe.mapping is None or probe.mapping.code_idx is not None or not file_code:
        return None
    if probe.has_header and len(set(probe.columns)) != len(probe.columns):
        return None
    delim = probe.delimiter or "comma"
    if delim in ("comma", "tab", "semicolon"):
        return _DELIM_TO_CHAR[delim]
    if delim == "whitespace" and probe.file_bytes >= PREVIEW_BYTES:
        try:
            with open(probe.path, "rb") as fh:
                head = fh.read(16 * 1024)
            lines = [ln for ln in _safe_decode_head(head, truncated=True).splitlines()[:-1] if ln.strip()][:30]
        except (OSError, UnicodeDecodeError):
            return None
        expected = len(probe.columns)
        if lines and all("\t" not in ln and "  " not in ln and ln == ln.strip() and len(ln.split(" ")) == expected for ln in lines):
            return " "
    return None


def _vec_bars_batch(batch: pa.RecordBatch, m: ColumnMapping, times: np.ndarray, lines: np.ndarray) -> dict[str, np.ndarray] | None:
    o = _cast_float64_col(batch.column(m.fields["open"]), allow_null=False)
    h = _cast_float64_col(batch.column(m.fields["high"]), allow_null=False)
    lo = _cast_float64_col(batch.column(m.fields["low"]), allow_null=False)
    c = _cast_float64_col(batch.column(m.fields["close"]), allow_null=False)
    if o is None or h is None or lo is None or c is None:
        return None
    if bool(np.any(h < np.maximum(np.maximum(o, c), lo))) or bool(np.any(lo > np.minimum(np.minimum(o, c), h))):
        return None
    v_i, tv_i, sp_i = m.fields.get("volume"), m.fields.get("tick_volume"), m.fields.get("spread")
    v = _cast_float64_col(batch.column(v_i), allow_null=True) if v_i is not None else np.full(batch.num_rows, np.nan, dtype=np.float64)
    tv = _cast_float64_col(batch.column(tv_i), allow_null=True) if tv_i is not None else None
    if v is None or (tv_i is not None and tv is None) or bool(np.any(v < 0)) or (tv is not None and bool(np.any(tv < 0))):
        return None
    if tv is not None:
        v = np.where(np.isnan(v) | ((v == 0.0) & (tv > 0.0)), tv, v)
    cols: dict[str, np.ndarray] = {"time": times, "open": o, "high": h, "low": lo, "close": c, "volume": v, "_line": lines}
    if sp_i is not None:
        sp = _cast_float64_col(batch.column(sp_i), allow_null=True)
        if sp is None:
            return None
        cols["spread"] = sp
    return cols


def _vec_quotes_batch(batch: pa.RecordBatch, m: ColumnMapping, times: np.ndarray, lines: np.ndarray) -> dict[str, np.ndarray] | None:
    bid = _cast_float64_col(batch.column(m.fields["bid"]), allow_null=True)
    ask = _cast_float64_col(batch.column(m.fields["ask"]), allow_null=True)
    if bid is None or ask is None or bool(np.any(np.isnan(bid) & np.isnan(ask))):
        return None
    f_i = m.fields.get("flags")
    if f_i is not None:
        f_arr = _cast_float64_col(batch.column(f_i), allow_null=True)
        if f_arr is None:
            return None
        flags = np.where(np.isnan(f_arr), 0.0, f_arr).astype(np.int32)
    else:
        flags = np.zeros(batch.num_rows, dtype=np.int32)
    return {"time": times, "bid": bid, "ask": ask, "flags": flags, "_line": lines}


def _vec_trades_batch(batch: pa.RecordBatch, m: ColumnMapping, times: np.ndarray, lines: np.ndarray) -> dict[str, np.ndarray] | None:
    price = _cast_float64_col(batch.column(m.fields["price"]), allow_null=False)
    size = _cast_float64_col(batch.column(m.fields["size"]), allow_null=False)
    if price is None or size is None or bool(np.any(size < 0)):
        return None
    d_i = m.fields.get("side")
    if d_i is not None:
        enc = pc.dictionary_encode(batch.column(d_i))
        mapped = np.asarray([parse_trade_side(v, invert_buyer_maker=m.side_invert_buyer_maker) for v in enc.dictionary.to_pylist()], dtype=np.int8)
        side = np.where(enc.is_null().to_numpy(zero_copy_only=False), np.int8(0), mapped[pc.fill_null(enc.indices, 0).to_numpy(zero_copy_only=False)]).astype(np.int8)
    else:
        side = np.zeros(batch.num_rows, dtype=np.int8)
    return {"time": times, "price": price, "size": size, "side": side, "_line": lines}


def _try_vectorize_arrow_batch(
    batch: pa.RecordBatch, m: ColumnMapping, file_code: str, time_parser: FastTimeParser, line_cursor: int
) -> ParsedChunk | None:
    if batch.num_rows == 0:
        return ParsedChunk({}, True, [], 0)
    if m.date_idx is not None and m.time_of_day_idx is not None:
        times, date_only = _vectorize_split_dt(batch.column(m.date_idx), batch.column(m.time_of_day_idx), time_parser), False
    elif m.time_idx is not None:
        times, date_only = _vectorize_single_dt(batch.column(m.time_idx), time_parser)
    else:
        return None
    if times is None:
        return None
    lines = np.arange(line_cursor, line_cursor + batch.num_rows, dtype=np.int64)
    if m.kind == "bars":
        cols = _vec_bars_batch(batch, m, times, lines)
    elif m.kind == "quotes":
        cols = _vec_quotes_batch(batch, m, times, lines)
    else:
        cols = _vec_trades_batch(batch, m, times, lines)
    return ParsedChunk({file_code.upper(): cols}, date_only, [], 0) if cols is not None else None


def _remap_mapping(mapping: ColumnMapping, include_code: bool) -> tuple[list[int], ColumnMapping]:
    indices = sorted(
        {
            idx
            for idx in (
                mapping.date_idx,
                mapping.time_of_day_idx,
                mapping.time_idx,
                mapping.code_idx if include_code else None,
                *mapping.fields.values(),
            )
            if idx is not None
        }
    )
    remap = {orig: local for local, orig in enumerate(indices)}
    local_m = ColumnMapping(
        kind=mapping.kind,
        preset=mapping.preset,
        date_idx=remap[mapping.date_idx] if mapping.date_idx is not None else None,
        time_of_day_idx=remap[mapping.time_of_day_idx] if mapping.time_of_day_idx is not None else None,
        time_idx=remap[mapping.time_idx] if mapping.time_idx is not None else None,
        code_idx=remap[mapping.code_idx] if include_code and mapping.code_idx is not None else None,
        fields={k: (remap[v] if v is not None else None) for k, v in mapping.fields.items()},
        side_invert_buyer_maker=mapping.side_invert_buyer_maker,
    )
    return indices, local_m


def _try_vectorize_parquet_bars(batch: pa.RecordBatch, m: ColumnMapping, file_code: str, line_cursor: int) -> ParsedChunk | None:
    if m.kind != "bars" or m.code_idx is not None or m.time_idx is None or m.date_idx is not None or batch.num_rows == 0:
        return None
    if any(batch.column(i).null_count > 0 for i in range(batch.num_columns)):
        return None
    vec_times, vec_date_only = _arrow_timestamp_to_ns(batch.column(m.time_idx))
    if vec_times is None:
        return None
    lines = np.arange(line_cursor, line_cursor + batch.num_rows, dtype=np.int64)
    cols = _vec_bars_batch(batch, m, vec_times, lines)
    return ParsedChunk({file_code.upper(): cols}, vec_date_only, [], 0) if cols is not None else None


def _iter_parquet_chunks(
    probe: FileProbe, file_code: str | None, time_parser: FastTimeParser,
    content: bytes | None, chunk_rows: int, max_rejected: int,
) -> Iterator[ParsedChunk]:
    assert probe.mapping is not None
    pf = pq.ParquetFile(io.BytesIO(content) if content is not None else probe.path)
    indices, local_m = _remap_mapping(probe.mapping, include_code=True)
    col_names = [probe.columns[i] for i in indices]
    line_cursor = 2
    rem_rej = max_rejected
    for batch in pf.iter_batches(batch_size=chunk_rows, columns=col_names):
        if file_code:
            fast = _try_vectorize_parquet_bars(batch, local_m, file_code, line_cursor)
            if fast is not None:
                yield fast
                line_cursor += batch.num_rows
                continue
        cols_py = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
        rows_batch = [[cols_py[c][r] for c in range(batch.num_columns)] for r in range(batch.num_rows)]
        chunk = _parse_rows_chunk(rows_batch, line_cursor, local_m, file_code, time_parser, rem_rej)
        rem_rej = max(0, rem_rej - len(chunk.rejected))
        yield chunk
        line_cursor += batch.num_rows


def _iter_arrow_csv_chunks(
    probe: FileProbe, arrow_delim: str, file_code: str, time_parser: FastTimeParser, chunk_rows: int, max_rejected: int
) -> Iterator[ParsedChunk] | None:
    assert probe.mapping is not None
    indices, local_m = _remap_mapping(probe.mapping, include_code=False)
    arrow_cols = [(probe.columns[i] if probe.has_header else f"f{i}") for i in indices]

    def _gen() -> Iterator[ParsedChunk]:
        rem_rej = max_rejected
        yielded_rows = 0
        fallback_needed = False
        fh = open(probe.path, "rb")
        reader = None
        try:
            if fh.read(3) != b"\xef\xbb\xbf":
                fh.seek(0)
            reader = pa_csv.open_csv(
                fh,
                read_options=pa_csv.ReadOptions(block_size=16 * 1024 * 1024, autogenerate_column_names=not probe.has_header),
                parse_options=pa_csv.ParseOptions(delimiter=arrow_delim),
                convert_options=pa_csv.ConvertOptions(
                    include_columns=arrow_cols,
                    column_types={c: pa.string() for c in arrow_cols},
                    null_values=[""],
                    strings_can_be_null=True,
                ),
            )
            line_cursor = 2 if probe.has_header else 1
            for batch in reader:
                vec = _try_vectorize_arrow_batch(batch, local_m, file_code, time_parser, line_cursor)
                if vec is not None:
                    yielded_rows += batch.num_rows
                    yield vec
                else:
                    cols_py = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
                    rows_batch = [[cols_py[c][r] for c in range(batch.num_columns)] for r in range(batch.num_rows)]
                    chunk = _parse_rows_chunk(rows_batch, line_cursor, local_m, file_code, time_parser, rem_rej)
                    rem_rej = max(0, rem_rej - len(chunk.rejected))
                    yielded_rows += batch.num_rows
                    yield chunk
                line_cursor += batch.num_rows
        except pa.ArrowInvalid:
            fallback_needed = yielded_rows > 0
        finally:
            if reader is not None:
                reader.close()
                del reader
            fh.close()
        if fallback_needed:
            yield from _iter_text_chunks(
                probe, file_code, time_parser, None, chunk_rows, rem_rej, skip_data_rows=yielded_rows
            )

    return _gen()


def _iter_text_chunks(
    probe: FileProbe, file_code: str | None, time_parser: FastTimeParser,
    content: bytes | None, chunk_rows: int, max_rejected: int, *, skip_data_rows: int = 0,
) -> Iterator[ParsedChunk]:
    assert probe.mapping is not None
    delimiter = probe.delimiter or "comma"
    char = _DELIM_TO_CHAR[delimiter]
    is_ws = delimiter == "whitespace"
    rem_rej = max_rejected
    stream = io.TextIOWrapper(io.BytesIO(content), encoding="utf-8-sig", newline="") if content is not None else open(probe.path, encoding="utf-8-sig", newline="")
    try:
        line_no = 0
        data_seen = 0
        skipped_header = not probe.has_header
        buf: list[list[Any]] = []
        buf_lines: list[int] = []
        for raw_line in stream:
            line_no += 1
            if not raw_line.strip():
                continue
            if not skipped_header:
                skipped_header = True
                continue
            data_seen += 1
            if data_seen <= skip_data_rows:
                continue
            buf_lines.append(line_no)
            if is_ws:
                buf.append(raw_line.split())
            else:
                stripped = raw_line.rstrip("\r\n")
                assert char is not None
                buf.append(stripped.split(char) if '"' not in stripped else next(csv.reader([stripped], delimiter=char)))
            if len(buf) >= chunk_rows:
                chunk = _parse_rows_chunk(buf, buf_lines, probe.mapping, file_code, time_parser, rem_rej)
                rem_rej = max(0, rem_rej - len(chunk.rejected))
                yield chunk
                buf, buf_lines = [], []
        if buf:
            yield _parse_rows_chunk(buf, buf_lines, probe.mapping, file_code, time_parser, rem_rej)
    finally:
        stream.close()


def iter_file_chunks(
    probe: FileProbe, file_code: str | None, time_parser: FastTimeParser, *,
    content: bytes | None = None, chunk_rows: int = CHUNK_ROWS, max_rejected: int = MAX_REJECTED_CAPTURE,
) -> Iterator[ParsedChunk]:
    """Stream chunks of parsed NumPy arrays from disk or in-memory bytes with bounded RAM."""
    if probe.is_parquet:
        yield from _iter_parquet_chunks(probe, file_code, time_parser, content, chunk_rows, max_rejected)
        return
    arrow_delim = _can_use_arrow_csv(probe, file_code) if content is None else None
    if arrow_delim is not None and probe.file_bytes >= PREVIEW_BYTES and file_code is not None:
        gen = _iter_arrow_csv_chunks(probe, arrow_delim, file_code, time_parser, chunk_rows, max_rejected)
        if gen is not None:
            got_any = False
            for chunk in gen:
                got_any = True
                yield chunk
            if got_any:
                return
    yield from _iter_text_chunks(probe, file_code, time_parser, content, chunk_rows, max_rejected)
