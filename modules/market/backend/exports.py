"""Exports: selected series and research rows written as long-format files in bounded memory.

One file per content (``ohlcv:<timeframe>:<adjustment>``, ``<capability>:<timeframe>``,
``research:<kind>``; a price basis other than trades and an import are named in it, so two series of one
instrument never share a file); Parquet files get one row group per instrument and are written
instrument by instrument. Bar files carry instrumentId, market, the code in force on
each row's date, time, closeTime and knownAt, then the values as float64. Two clocks, two
meanings: knownAt is when the market knew the bar's values (its close); the publish cutoff
is when the source gives them as final, which only decides when Market fetches the bar. Adjusted prices are computed at export. ``fill=missing``
first downloads what is missing of exactly the selected series through a fetch job; a series whose download failed is left out
and reported, the instrument's other series are still written. Files go to the caller as
artifacts Market holds for 24 hours, or into a folder the user chose.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketSeries

from . import bars, derived
from .common import DAY_NS, MarketError, now_ns, time_range
from .data import SERIES_CAPABILITIES
from .jobs import canonical, instant
from .routing import in_worker

MAX_GAPS = 2000
MAX_FAILURES = 200
EXPORT_CHUNK = 100


def _export_filename(content: str, file_format: str) -> str:
    """Clean export filename skipping 'not_applicable' and empty segments while keeping unique keys."""
    base, sep, suffix = content.partition("@")
    parts = [segment for segment in base.split(":") if segment and segment != "not_applicable"]
    stem = "_".join(parts) if parts else "export"
    if sep:
        stem = f"{stem}@{suffix}"
    return stem + (".parquet" if file_format == "parquet" else ".csv")


def content_of(series: MarketSeries) -> str:
    """The file a series goes to: trade-price bars are ``ohlcv:<timeframe>:<adjustment>``, other price bases add theirs
    (``ohlcv:1m:mark:not_applicable``), ``derived_value`` includes ``<provider>:<key>``, an imported series adds ``@<importId>``."""
    if series.capability == "ohlcv":
        basis = "" if series.priceBasis == "last" else f"{series.priceBasis}:"
        name = f"ohlcv:{series.timeframe}:{basis}{series.adjustment}"
    elif series.capability == "derived_value":
        tf_part = f":{series.timeframe}" if series.timeframe else ""
        name = f"derived_value:{series.provider}:{series.key}{tf_part}"
    else:
        name = f"{series.capability}:{series.timeframe}" if series.timeframe else series.capability
    return f"{name}@{series.importId}" if series.importId else name


def fetch_kind(series: MarketSeries) -> dict | None:
    """The fetch job kind that downloads a series; None for one Market does not download (an import)."""
    if series.importId:
        return None
    if series.capability == "ohlcv":
        return {"kind": "bars", "timeframe": series.timeframe, "priceBasis": series.priceBasis}
    if series.capability == "derived_value":
        kind: dict = {"kind": "derived_value", "provider": series.provider, "key": series.key}
        if series.timeframe:
            kind["timeframe"] = series.timeframe
        return kind
    if series.capability in SERIES_CAPABILITIES:
        return {"kind": series.capability, "timeframe": series.timeframe} if series.timeframe else {"kind": series.capability}
    return None


def code_column(codes: list[dict], times: np.ndarray, fallback: str) -> list[str]:
    """The code in force at each row's time."""
    if not codes:
        return [fallback] * len(times)
    starts = np.asarray([int(c["from"]) if c["from"] is not None else -(2**62) for c in codes], dtype=np.int64)
    index = np.searchsorted(starts, times, side="right") - 1
    names = [c["code"] for c in codes]
    return [names[max(i, 0)] for i in index.tolist()]


def _merge_arrow_type(prev: pa.DataType | None, nxt: pa.DataType) -> pa.DataType:
    if prev is None or prev == nxt:
        return nxt
    if pa.types.is_string(prev) or pa.types.is_string(nxt) or pa.types.is_large_string(prev) or pa.types.is_large_string(nxt):
        return pa.string()
    if pa.types.is_floating(prev) or pa.types.is_floating(nxt):
        return pa.float64()
    if pa.types.is_integer(prev) and pa.types.is_integer(nxt):
        return pa.int64()
    return pa.string()


def _align_table_to_schema(table: pa.Table, schema: pa.Schema) -> pa.Table:
    """Pad missing optional columns with typed nulls and cast differing column types to match ``schema``."""
    arrays: list[pa.Array | pa.ChunkedArray] = []
    nrows = table.num_rows
    existing = set(table.column_names)
    for field in schema:
        if field.name not in existing:
            arrays.append(pa.nulls(nrows, type=field.type))
            continue
        col = table.column(field.name)
        if col.type == field.type:
            arrays.append(col)
        elif col.null_count == nrows:
            arrays.append(pa.nulls(nrows, type=field.type))
        else:
            arrays.append(pc.cast(col, field.type, safe=False))
    return pa.Table.from_arrays(arrays, schema=schema)


class Writer:
    """One output file, appended to instrument by instrument."""

    def __init__(self, path: Path, file_format: str, schema: pa.Schema | None = None):
        self.path, self.format = path, file_format
        self.schema = schema
        self.writer = None
        self.handle = None
        self.csv = None
        self.rows = 0
        self.instruments = 0
        self.columns: list[str] = []
        self.first: int | None = None
        self.last: int | None = None
        self.sources: dict[str, dict] = {}
        self.series: list[str] = []

    def append(self, table: pa.Table) -> None:
        if table.num_rows == 0:
            return
        if self.schema is None:
            self.schema = table.schema
        elif table.schema != self.schema:
            table = _align_table_to_schema(table, self.schema)
        if self.format == "parquet":
            if self.writer is None:
                self.writer = pq.ParquetWriter(self.path, table.schema)
                self.columns = table.column_names
            self.writer.write_table(table, row_group_size=max(table.num_rows, 1))
        else:
            table = _csv_table(table)
            if self.csv is None:
                self.handle = self.path.open("wb")
                self.columns = table.column_names
                # Column names are plain words; text values (research rows hold commas) are quoted by Arrow.
                self.handle.write((",".join(self.columns) + "\n").encode())
                self.csv = pa_csv.CSVWriter(self.handle, table.schema, write_options=pa_csv.WriteOptions(include_header=False))
            self.csv.write_table(table)
        self.rows += table.num_rows
        self.instruments += 1

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
        if self.csv is not None:
            self.csv.close()
        if self.handle is not None:
            self.handle.close()


def _csv_table(table: pa.Table) -> pa.Table:
    """Times as ISO text in UTC (preserving milliseconds when any row has sub-second precision); written by Arrow."""
    def text(column: pa.ChunkedArray):
        if not pa.types.is_timestamp(column.type):
            return column
        null_mask = pc.is_null(column).to_numpy()
        raw_ns = pc.cast(column, pa.timestamp("ns", tz="UTC"), safe=False).to_numpy().view("int64")
        valid_ns = raw_ns[~null_mask] if len(raw_ns) else raw_ns
        has_subsec = bool(len(valid_ns) and np.any((valid_ns % 1_000_000_000) != 0))
        if has_subsec:
            millis = pc.cast(column, pa.timestamp("ms", tz="UTC"), safe=False).to_numpy().astype("datetime64[ms]")
            return pa.array(np.char.add(np.datetime_as_string(millis, unit="ms"), "Z"), mask=null_mask)
        seconds = pc.cast(column, pa.timestamp("s", tz="UTC"), safe=False).to_numpy().astype("datetime64[s]")
        return pa.array(np.char.add(np.datetime_as_string(seconds, unit="s"), "Z"), mask=null_mask)
    return pa.table({name: text(table.column(name)) for name in table.column_names})


def _arrow_column(values) -> pa.Array:
    """Convert a stored series column to an Arrow array without blindly casting string/JSON/ID columns to float64."""
    arr = np.asarray(values)
    if arr.dtype.kind in ("U", "S"):
        return pa.array([None if v is None else str(v) for v in arr.tolist()], pa.string())
    if arr.dtype == object:
        items = arr.tolist()
        if any(isinstance(v, (str, bytes, dict, list)) for v in items if v is not None):
            return pa.array(
                [None if v is None else (v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)) for v in items],
                pa.string(),
            )
        return pa.array(np.asarray(items, dtype=np.float64), pa.float64(), from_pandas=True)
    if arr.dtype.kind == "b":
        return pa.array(arr, pa.bool_())
    if arr.dtype.kind in ("i", "u"):
        return pa.array(arr)
    return pa.array(np.asarray(arr, dtype=np.float64), pa.float64(), from_pandas=True)


async def _write_worker(func, *args):
    # A cancelled export must wait for its writer before closing or removing the staged file.
    task = asyncio.create_task(in_worker(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class Exports:
    def __init__(self, market):
        self.market = market
        self.staging = market.root / "exports"

    async def export(self, value: dict, *, workspace_id: str | None = None, progress=None) -> dict:
        destination = value.get("destination")
        parent = await self.market.folder(destination["folder"], workspace_id) if destination else self.staging
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".market-export-", dir=parent) as staging:
            result = await self._write(value, Path(staging), workspace_id, progress)
            if destination:
                for file in result["files"]:
                    staged = Path(file["path"])
                    file["path"] = str(staged.replace(parent / staged.name))
            return result

    async def _write(self, value, folder, workspace_id, progress):
        destination = value.get("destination")
        file_format = value.get("format", "parquet")
        start = instant(value.get("start"))
        end = instant(value.get("end"), end=True)
        if start is not None and end is not None and start >= end:
            raise MarketError("invalid_input", t("Start date must be on or before end date"))
        environment = value.get("environment", "production")
        override = value.get("adjustment")
        series_items, research_items = [], []
        for selection in value["selections"]:
            if "instrument" in selection:
                series = MarketSeries.from_wire(selection["series"])
                raw_inst = selection["instrument"]
                if series.capability == "derived_value" and derived.is_derived_storage_id(
                    raw_inst.get("instrumentId", "")
                ):
                    instrument = raw_inst
                else:
                    instrument = self.market.data._resolve_instrument(raw_inst, series)
                if series.capability == "ohlcv" and override and series.adjustment != override \
                        and instrument.get("adjustmentEligible", False):
                    series = MarketSeries.from_wire(_with_adjustment(series, override))
                sel_start = instant(selection.get("start")) if selection.get("start") is not None else start
                sel_end = instant(selection.get("end"), end=True) if selection.get("end") is not None else end
                series_items.append((instrument, series, sel_start, sel_end))
            elif "research" in selection:
                research_items.append(selection)
        failures: list[dict] = []
        if value.get("fill", "missing") == "missing" and series_items:
            windows = defaultdict(list)
            for instrument, series, lo, hi in series_items:
                windows[lo, hi].append((instrument, series))
            for (lo, hi), group in windows.items():
                failures.extend(await self.fill(group, lo, hi, environment, workspace_id, progress))
        failed = {f["seriesId"] for f in failures}
        if value.get("fill", "missing") == "missing":
            for instrument, series, lo, hi in series_items:
                if series.adjustment == "split_dividend" and series.seriesId not in failed:
                    try:
                        plan = await in_worker(self.market.data.plan, instrument, series, lo, environment=environment)
                        await self.market.data.fill_reference_closes(plan, None, lo, hi)
                    except MarketError as exc:
                        failures.append({"instrumentId": instrument["instrumentId"], "seriesId": series.seriesId,
                                         "problem": exc.problem()})
                        failed.add(series.seriesId)
        writers: dict[str, Writer] = {}
        gaps: list[dict] = []
        quote_files: list[dict] = []
        try:
            # Series go to a worker thread a chunk at a time: one hop per series made each wait for the Host's busy event
            # loop (595 daily series took 12 s in the Host against 4 s alone); between chunks a cancel still lands.
            todo = [item for item in series_items if item[1].seriesId not in failed]
            quote_todo = [item for item in todo if item[1].capability == "quotes"]
            other_todo = [item for item in todo if item[1].capability != "quotes"]
            content_schemas = await _write_worker(self._collect_content_schemas, other_todo, environment) if other_todo else {}
            for chunk_start in range(0, len(other_todo), EXPORT_CHUNK):
                chunk = other_todo[chunk_start:chunk_start + EXPORT_CHUNK]
                await _write_worker(self.write_series, chunk, writers, folder, file_format,
                                value.get("allowEmpty", False), failures, gaps, environment, content_schemas)
                if progress:
                    progress({"done": chunk_start + len(chunk), "total": len(todo), "waitingFor": None,
                              "waitingUntil": None, "message": t("exporting")})
            if quote_todo:
                quote_files = await _write_worker(
                    self._prepare_quote_files, quote_todo, folder, file_format,
                    value.get("allowEmpty", False), failures, gaps, environment,
                )
            for selection in research_items:
                await self.research_file(selection, folder, file_format, writers, value)
        finally:
            for writer in writers.values():
                writer.close()
        files = []
        for qf in quote_files:
            staged_path = Path(qf.pop("_path"))
            artifact = None
            path = str(staged_path) if destination else None
            if not destination:
                artifact = await self.market.handoff.publish(staged_path, "market-data", staged_path.name)
            files.append({**qf, "artifact": artifact, "path": path})
        for content, writer in writers.items():
            if writer.rows == 0:
                continue
            artifact = None
            path = str(writer.path) if destination else None
            if not destination:
                artifact = await self.market.handoff.publish(writer.path, "market-data", writer.path.name)
            files.append({"content": content, "series": writer.series, "artifact": artifact, "rows": writer.rows,
                          "instruments": writer.instruments, "columns": writer.columns,
                          "range": time_range(writer.first, writer.last + 1) if writer.first is not None else None,
                          "sources": list(writer.sources.values()), "path": path})
        if not files and not value.get("allowEmpty"):
            raise MarketError("no_data", t("Nothing to export: no selected series has stored rows"),
                              details={"failures": failures[:20]})
        return {"files": files, "gaps": gaps[:MAX_GAPS], "failures": failures[:MAX_FAILURES]}

    def _prepare_quote_files(
        self,
        items: list,
        folder: Path,
        file_format: str,
        allow_empty: bool,
        failures: list[dict],
        gaps: list[dict],
        environment: str,
    ) -> list[dict]:
        """Emit one immutable monthly Parquet/CSV file per (instrument, YYYY-MM) with fixed columns
        ``time`` (int64 ns), ``bid`` (float64), ``ask`` (float64), ``flags`` (int32)."""
        import shutil

        from .store import partition_bounds, partition_unit

        out: list[dict] = []
        for instrument, series, start, end in items:
            inst_id = instrument["instrumentId"]
            plan = self.market.data.plan(instrument, series, start, local_only=True, environment=environment)
            parts = self.market.store.part_paths(plan.key, start, end)
            unit = partition_unit(plan.base, plan.key.capability)
            pointer = self.market.store.pointer(plan.key)
            source_id = (pointer or {}).get("source") or plan.source_id
            source_ref = self.market.source_ref(source_id)
            sources = [source_ref] if source_ref else []
            emitted = 0
            for label, part_path in parts:
                part_unit = "day" if len(label) == 10 else "month" if len(label) == 7 else "year" if len(label) == 4 else unit
                lo, hi = partition_bounds(part_unit, label)
                full_part = (start is None or start <= lo) and (end is None or end >= hi)
                safe_inst = inst_id.replace(":", "_")
                ext = ".parquet" if file_format == "parquet" else ".csv"
                target_path = folder / f"quotes_{safe_inst}_{label}{ext}"
                if file_format == "parquet" and full_part:
                    shutil.copy2(part_path, target_path)
                    meta = pq.read_metadata(target_path)
                    nrows = meta.num_rows
                    if nrows == 0:
                        target_path.unlink(missing_ok=True)
                        continue
                    stats0 = meta.row_group(0).column(0).statistics
                    stats_last = meta.row_group(meta.num_row_groups - 1).column(0).statistics
                    first_ns = int(stats0.min) if stats0 and stats0.has_min_max else lo
                    last_ns = int(stats_last.max) if stats_last and stats_last.has_min_max else hi - 1
                else:
                    tbl = pq.read_table(part_path)
                    times = tbl.column("time").to_numpy()
                    i0 = 0 if start is None else int(times.searchsorted(start))
                    i1 = len(times) if end is None else int(times.searchsorted(end))
                    tbl = tbl.slice(i0, max(0, i1 - i0))
                    if tbl.num_rows == 0:
                        continue
                    # Enforce exact agreed schema: time int64, bid float64, ask float64, flags int32.
                    tbl = pa.table({
                        "time": pc.cast(tbl.column("time"), pa.int64()),
                        "bid": pc.cast(tbl.column("bid"), pa.float64()),
                        "ask": pc.cast(tbl.column("ask"), pa.float64()),
                        "flags": pc.cast(tbl.column("flags"), pa.int32()),
                    })
                    if file_format == "parquet":
                        pq.write_table(tbl, target_path, compression="zstd", compression_level=6)
                    else:
                        with target_path.open("wb") as fh:
                            fh.write(b"time,bid,ask,flags\n")
                            writer = pa_csv.CSVWriter(fh, tbl.schema, write_options=pa_csv.WriteOptions(include_header=False))
                            writer.write_table(tbl)
                            writer.close()
                    nrows = tbl.num_rows
                    first_ns = int(tbl.column("time")[0].as_py())
                    last_ns = int(tbl.column("time")[-1].as_py())
                emitted += 1
                out.append({
                    "_path": str(target_path),
                    "content": f"quotes:{inst_id}:{label}",
                    "series": [series.seriesId],
                    "rows": nrows,
                    "instruments": 1,
                    "columns": ["time", "bid", "ask", "flags"],
                    "range": time_range(first_ns, last_ns + 1),
                    "sources": sources,
                })
            if not emitted and not allow_empty:
                failures.append({
                    "instrumentId": inst_id,
                    "seriesId": series.seriesId,
                    "problem": {
                        "code": "no_data",
                        "message": t("No stored rows for {symbol}", symbol=instrument["symbol"]),
                        "sourceId": source_id,
                        "status": None,
                        "retryAt": None,
                    },
                })
        return out

    def _collect_content_schemas(self, items: list, environment: str) -> dict[str, pa.Schema]:
        """Unify Arrow schemas per output file from Parquet part footers so heterogeneous columns never fail."""
        fixed = [
            pa.field("instrumentId", pa.string()),
            pa.field("market", pa.string()),
            pa.field("code", pa.string()),
            pa.field("time", pa.timestamp("ns", tz="UTC")),
            pa.field("closeTime", pa.timestamp("ns", tz="UTC")),
            pa.field("knownAt", pa.timestamp("ns", tz="UTC")),
        ]
        extra_types: dict[str, dict[str, pa.DataType]] = {}
        for instrument, series, start, end in items:
            content = content_of(series)
            plan = self.market.data.plan(instrument, series, start, local_only=True, environment=environment)
            pointer = self.market.store.pointer(plan.key)
            if pointer is None or pointer.get("first") is None:
                continue
            lo = start if start is not None else int(pointer["first"])
            hi = end if end is not None else now_ns() + DAY_NS
            parts = self.market.store.part_paths(plan.key, lo, hi)
            col_map = extra_types.setdefault(content, {})
            for _label, part_path in parts:
                try:
                    part_schema = pq.read_schema(part_path)
                except (OSError, pa.ArrowInvalid):
                    continue
                for field in part_schema:
                    if field.name in ("time", "close_time"):
                        continue
                    col_map[field.name] = _merge_arrow_type(col_map.get(field.name), field.type)
        return {
            content: pa.schema([*fixed, *(pa.field(name, dtype) for name, dtype in cols.items())])
            for content, cols in extra_types.items()
            if cols
        }

    def write_series(self, chunk, writers: dict, folder: Path, file_format: str, allow_empty: bool,
                     failures: list[dict], gaps: list[dict], environment: str,
                     content_schemas: dict[str, pa.Schema] | None = None) -> None:
        """Some series into their content's file (one file per content), in a worker thread."""
        for instrument, series, start, end in chunk:
            content = content_of(series)
            writer = writers.get(content)
            if writer is None:
                name = _export_filename(content, file_format)
                schema = content_schemas.get(content) if content_schemas else None
                writer = writers[content] = Writer(folder / name, file_format, schema=schema)
            try:
                table, source, series_gaps = self.table(instrument, series, start, end, environment)
            except MarketError as exc:
                failures.append({"instrumentId": instrument["instrumentId"], "seriesId": series.seriesId,
                                 "problem": exc.problem()})
                continue
            gaps.extend(series_gaps)
            if table is None:
                if not allow_empty:
                    failures.append({"instrumentId": instrument["instrumentId"], "seriesId": series.seriesId, "problem": {
                        "code": "no_data", "message": t("No stored rows for {symbol}", symbol=instrument['symbol']),
                        "sourceId": source, "status": None, "retryAt": None}})
                continue
            writer.append(table)
            writer.series.append(series.seriesId)
            times = table.column("time")
            first, last = int(times[0].value), int(times[-1].value)
            writer.first = first if writer.first is None else min(writer.first, first)
            writer.last = last if writer.last is None else max(writer.last, last)
            if source:
                writer.sources[source] = self.market.source_ref(source)

    async def fill(self, items, start, end, environment, workspace_id, progress) -> list[dict]:
        """Download what is missing of exactly these series (one fetch job, each instrument with only its own kinds);
        the series whose download failed are reported."""
        targets: dict[str, dict] = {}
        for instrument, series in items:
            kind = fetch_kind(series)
            if kind is None:
                continue
            target = targets.setdefault(instrument["instrumentId"], {"instrument": instrument, "kinds": []})
            if kind not in target["kinds"]:
                target["kinds"].append(kind)
        if not targets:
            return []
        request = {"targets": list(targets.values()), "kinds": [], "start": str(start) if start else None,
                   "end": str(end) if end else None, "environment": environment}
        job_result = await self.market.jobs.fetch(request, workspace_id=workspace_id, progress=progress)
        job = self.market.jobs.get(job_result["jobId"])
        problems = {(item["instrument"]["instrumentId"], canonical(item["kind"])): item["problem"]
                    for item in job.record["items"] if item["state"] == "failed"}
        failures = []
        for instrument, series in items:
            kind = fetch_kind(series)
            problem = problems.get((instrument["instrumentId"], canonical(kind))) if kind else None
            if problem is not None:
                failures.append({"instrumentId": instrument["instrumentId"], "seriesId": series.seriesId, "problem": problem})
        return failures

    def table(self, instrument: dict, series: MarketSeries, start, end, environment="production") -> tuple[pa.Table | None, str | None, list]:
        data = self.market.data
        plan = data.plan(instrument, series, start, local_only=True, environment=environment)
        pointer = data.store.pointer(plan.key)
        source = pointer.get("source") if pointer else None
        if pointer is None or pointer.get("first") is None:
            return None, source, []
        lo = start if start is not None else int(pointer["first"])
        hi = end if end is not None else now_ns() + DAY_NS
        columns = data.local_rows(plan, lo, hi)
        gaps = [{"instrumentId": instrument["instrumentId"], "seriesId": series.seriesId, "gap": gap}
                for gap in data.gaps(plan, lo, min(hi, now_ns()))]
        if not columns or not bars.length(columns):
            return None, source, gaps
        times = columns["time"]
        count = len(times)
        close_times = columns.get("close_time", times)
        codes = (
            self.market.identity.codes(instrument["instrumentId"])
            if instrument["identityVersion"] == 2
            and not derived.is_derived_storage_id(instrument["instrumentId"])
            and not derived.is_any_global_instrument(instrument)
            else []
        )
        arrays = {
            "instrumentId": pa.array([instrument["instrumentId"]] * count, pa.string()),
            "market": pa.array([instrument["venueId"]] * count, pa.string()),
            "code": pa.array(code_column(codes, times, instrument["symbol"]), pa.string()),
            "time": pa.array(times.astype("datetime64[ns]"), pa.timestamp("ns", tz="UTC")),
            "closeTime": pa.array(close_times.astype("datetime64[ns]"), pa.timestamp("ns", tz="UTC")),
            "knownAt": pa.array(close_times.astype("datetime64[ns]"), pa.timestamp("ns", tz="UTC")),
        }
        for name, values in columns.items():
            if name not in ("time", "close_time"):
                arrays[name] = _arrow_column(values)
        return pa.table(arrays), source, gaps

    async def research_file(self, selection: dict, folder: Path, file_format: str, writers: dict, value: dict):
        kind = selection["research"]
        content = f"research:{kind}"
        name = content.replace(":", "_") + (".parquet" if file_format == "parquet" else ".csv")
        writer = writers.setdefault(content, Writer(folder / name, file_format))
        request = {"kind": kind, "limit": 5000, "fill": "await" if value.get("fill", "missing") == "missing" else "none"}
        if selection.get("index"):
            request["index"] = selection["index"]
        if selection.get("instruments"):
            request["instruments"] = selection["instruments"]
        for name_ in ("start", "end"):
            if value.get(name_):
                request[name_] = value[name_]
        cursor = None
        while True:
            page = await self.market.research.read({**request, "cursor": cursor})
            columns = page["columns"]
            if columns and len(next(iter(columns.values()))):
                table = pa.table({key: pa.array([None if v is None else str(v) for v in values], pa.string())
                                  for key, values in columns.items()})
                await _write_worker(writer.append, table)
            cursor = page["nextCursor"]
            if cursor is None:
                break


def _with_adjustment(series: MarketSeries, adjustment: str) -> dict:
    from vocabulary.instruments import MarketSeries as Series
    value = series.to_dict()
    value.pop("seriesId", None)
    value["adjustment"] = adjustment
    if adjustment == "raw":
        value["adjustmentAnchor"] = None
    fields = {k: v for k, v in value.items() if k != "identityVersion"}
    return Series(**fields).to_dict()
