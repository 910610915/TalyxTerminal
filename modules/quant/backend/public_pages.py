"""Common pagination and Parquet/JSON table encoding for Quant public reads (including A12 normalization)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import ai_views


def sanitize_wire_value(value):
    """Convert pandas 3.0 NaN/NaT/pd.NA/Timestamp/numpy scalars into finite JSON-safe Python values."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, str):
        return value
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        ts = value.tz_convert("UTC") if value.tzinfo is not None else value.tz_localize("UTC")
        return ts.isoformat().replace("+00:00", "Z")
    if isinstance(value, dict):
        return {str(k): sanitize_wire_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_wire_value(v) for v in value]
    if isinstance(value, np.ndarray):
        return [sanitize_wire_value(v) for v in value.tolist()]
    return value


def dataframe_records(df: pd.DataFrame) -> list[dict]:
    """Convert a DataFrame to wire-safe dicts (eliminates pandas 3.0 float('nan'), pd.NA, NaT, Timestamp)."""
    if df is None or df.empty:
        return []
    cols = list(df.columns)
    return [
        {col: sanitize_wire_value(val) for col, val in zip(cols, row, strict=True)}
        for row in df.itertuples(index=False, name=None)
    ]


def offset(args):
    value = args.get("cursor")
    if value is None:
        return 0
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ContractError(
            "invalid_input", t("cursor must be a continuation position returned by the previous page.")
        )
    return int(value)


def page(items, args, **extra):
    return ai_views.page(
        items,
        offset(args),
        lambda rows, more, total: {
            **extra,
            "items": rows,
            "nextCursor": str(more) if more is not None else None,
            "total": total,
        },
        limit=args.get("limit", 25),
    )


def normalize_parquet_columns(records: list[dict], names: list[str]):
    """Build a PyArrow table safe for Parquet export (A12).

    PyArrow cannot write ``struct<>`` (empty dicts like ``bound={}``) or dynamically shaped
    dict/list columns directly to Parquet. Such columns (and heterogeneous scalar columns)
    are deterministically encoded as JSON strings before ``pq.write_table``.
    """
    import pyarrow as pa

    if not records:
        return pa.table({n: pa.array([], type=pa.string()) for n in names})

    arrays = {}
    for name in names:
        values = [row.get(name) for row in records]
        non_null = [v for v in values if v is not None]
        if not non_null:
            arrays[name] = pa.array(values, type=pa.string())
            continue
        has_complex = any(isinstance(v, (dict, list, tuple, set)) for v in non_null)
        if has_complex:
            encoded = [
                None
                if v is None
                else (json.dumps(v, sort_keys=True, ensure_ascii=False, default=str) if isinstance(v, (dict, list, tuple, set)) else str(v))
                for v in values
            ]
            arrays[name] = pa.array(encoded, type=pa.string())
            continue
        kinds = {bool if isinstance(v, bool) else (float if isinstance(v, (int, float)) else type(v)) for v in non_null}
        if len(kinds) > 1:
            encoded = [None if v is None else str(v) for v in values]
            arrays[name] = pa.array(encoded, type=pa.string())
            continue
        arrays[name] = pa.array(values)
    return pa.table(arrays)


async def table(ctx, records, args, *, columns=None, units=None):
    names = (
        columns if columns is not None else list(dict.fromkeys(k for row in records for k in row))
    )
    layout = [{"name": n, "unit": (units or {}).get(n)} for n in names]
    if args.get("format") == "file":
        import pyarrow.parquet as pq

        path = Path(ctx.handoff) / f"{uuid4().hex}.parquet"

        def write():
            path.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(normalize_parquet_columns(records, names), path)

        try:
            await asyncio.to_thread(write)
            file = await ctx.hand_over(path, "values.parquet", move=True)
        finally:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        return {"columns": layout, "file": file, "total": len(records)}
    result = ai_views.page(
        records,
        offset(args),
        lambda kept, more, total: {
            "columns": layout,
            "rows": [[r.get(n) for n in names] for r in kept],
            "total": total,
            "nextCursor": str(more) if more is not None else None,
        },
        limit=args.get("limit", 50),
        budget=ai_views.BUDGET - 1024,
    )
    if ai_views.size(result) > ai_views.BUDGET - 1024:
        return await table(ctx, records, {"format": "file"}, columns=columns, units=units)
    return result


async def complete_json(ctx, value, name, *, budget=ai_views.BUDGET):
    """Return the full structured result inline or as a JSON file when it exceeds the AI response budget."""
    import orjson

    content = await asyncio.to_thread(orjson.dumps, value)
    if len(content) <= budget:
        return value
    path = Path(ctx.handoff) / f"{uuid4().hex}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, content)
        return {"file": await ctx.hand_over(path, name, move=True)}
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _filter_frame(frame, args):
    for name, value in (args.get("filter") or {}).items():
        if name == "losing" and "pnl" in frame:
            frame = frame[(frame["pnl"] < 0) == value]
        elif name in frame:
            if isinstance(value, (list, tuple)):
                non_null = [v for v in value if v is not None]
                has_null = any(v is None for v in value)
                mask = frame[name].isin(non_null) if non_null else pd.Series(False, index=frame.index)
                if has_null:
                    mask = mask | frame[name].isna()
                frame = frame[mask]
            else:
                frame = frame[frame[name].isna() if value is None else frame[name] == value]
        else:
            raise ContractError("invalid_input", t("Unknown table filter {name}.", name=name))
    for field, compare in (("date", "eq"), ("start", "ge"), ("end", "le")):
        raw = args.get(field)
        if not raw:
            continue
        day = len(str(raw)) == 10
        names = ["date", "heldFrom", "entry", "time", "barOpenTime", "t", "at"]
        if not day:
            names = ["barOpenAt", "entry", "time", "barOpenTime", "t", "at", "date"]
        column = next((name for name in names if name in frame), None)
        if column is None:
            raise ContractError("invalid_input", t("This table has no observation time."))
        source = frame[column]
        try:
            observed = (pd.to_datetime(source, unit="ms", utc=True) if pd.api.types.is_numeric_dtype(source)
                        else pd.to_datetime(source, format="ISO8601", utc=True))
            bound = pd.to_datetime(raw, format="ISO8601", utc=True)
        except (ValueError, TypeError) as error:
            raise ContractError("invalid_input", t("Unparseable timestamp: {value}", value=str(raw))) from error
        if day:
            observed = observed.dt.normalize()
        frame = frame[{"eq": observed.eq, "ge": observed.ge, "le": observed.le}[compare](bound)]
    return frame


def _parquet_filter_predicate(ds, schema_names, filters: dict):
    where = ds.scalar(True)
    for name, value in filters.items():
        if name not in schema_names:
            raise ContractError("invalid_input", t("Unknown table filter {name}.", name=name))
        if isinstance(value, (list, tuple)):
            non_null = [v for v in value if v is not None]
            has_null = any(v is None for v in value)
            if non_null and has_null:
                where &= ds.field(name).isin(non_null) | ds.field(name).is_null()
            elif non_null:
                where &= ds.field(name).isin(non_null)
            elif has_null:
                where &= ds.field(name).is_null()
            else:
                where &= ds.scalar(False)
        else:
            where &= ds.field(name).is_null() if value is None else ds.field(name) == value
    return where


def _parquet_page(path, args):
    """Push exact identifiers and UTC observation bounds down to Parquet.

    Unknown column types and nonstandard filters keep the table-specific
    semantics in _filter_frame. Read an entire projection only for file export.
    """
    import pyarrow as pa
    import pyarrow.dataset as ds

    data = ds.dataset(str(path), format="parquet")
    start = offset(args)
    limit = args.get("limit", 50)
    whole = args.get("format") == "file"
    if "barOpenAt" not in data.schema.names or not pa.types.is_timestamp(data.schema.field("barOpenAt").type):
        frame = _filter_frame(pd.read_parquet(path), args)
        return len(frame), frame if whole else frame.iloc[start:start+limit]
    where = _parquet_filter_predicate(ds, data.schema.names, args.get("filter") or {})
    for key in ("date", "start", "end"):
        raw = args.get(key)
        if not raw:
            continue
        day = len(raw) == 10
        try:
            bound = pd.to_datetime(raw, format="ISO8601", utc=True)
        except (ValueError, TypeError) as error:
            raise ContractError("invalid_input", t("Unparseable timestamp: {value}", value=raw)) from error
        field = ds.field("date" if day else "barOpenAt")
        value = raw if day else bound
        if key != "end":
            where &= field >= value
        if key != "start":
            where &= field < (bound + pd.Timedelta(days=1)).date().isoformat() if day else field <= value
    count = data.count_rows(filter=where)
    if whole:
        return count, data.to_table(filter=where).to_pandas()
    batches = []
    for batch in data.to_batches(filter=where, batch_size=8192, batch_readahead=1):
        if start >= len(batch):
            start -= len(batch)
            continue
        batches.append(batch.slice(start, limit))
        limit -= len(batches[-1])
        if not limit:
            break
        start = 0
    return count, pa.Table.from_batches(batches, schema=data.schema).to_pandas()


async def run_table(services, run, table_name, args):
    from .run_restore import cell_params

    folder = services.run_store.run_dir(run["id"])
    cell = args.get("cell")
    if cell is not None:
        await asyncio.to_thread(cell_params, folder, run, cell, services.registry.get(run["objectKind"]))
        folder = services.run_store.cell_dir(run["id"], cell)
    path = folder / "tables" / f"{table_name}.parquet"
    if not path.is_file():
        raise ContractError("not_found", t("Table '{table}' was not found for this run.", table=table_name))
    count, frame = await asyncio.to_thread(_parquet_page, path, args)
    start = offset(args)
    result = await table(services.ctx, await asyncio.to_thread(dataframe_records, frame),
                         {**args, "cursor": None}, columns=list(frame))
    if "file" in result:
        if args.get("format") == "file":
            return result
        return await run_table(services, run, table_name, {**args, "format": "file"})
    end = start + len(result["rows"])
    return {**result, "total": count, "nextCursor": str(end) if end < count else None}
