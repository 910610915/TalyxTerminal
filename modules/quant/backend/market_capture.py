"""Freeze Market exports directly into DataFreezeStore v3 blocks without a second mutable store."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import market_inputs as M
from .materials import acquire, release, run_task


def failure(problem, instrument):
    """Keep Market's code and original text, and identify the affected instrument."""
    return ContractError(
        problem["code"],
        problem["message"],
        {"instrumentId": instrument["instrumentId"], "displaySymbol": instrument["displaySymbol"], "problem": problem},
        execution="failed",
    )


async def fetch(ctx, selections, since, until, progress, *, source: str | None = None, replace_source: bool = False):
    """Twenty targets per job retain every original failure (the public result caps at twenty)."""
    groups = defaultdict(dict)
    for item in selections:
        series = item["series"]
        kind = ("bars" if series["capability"] == "ohlcv" else series["capability"],
                series["timeframe"], series["priceBasis"])
        groups[kind][item["instrument"]["instrumentId"]] = item["instrument"]
    failures = []
    total = sum(len(items) for items in groups.values())
    done = 0
    for (kind, timeframe, basis), instruments in groups.items():
        items = list(instruments.values())
        for start in range(0, len(items), 20):
            batch = items[start:start + 20]
            spec = {"kind": kind, **({"timeframe": timeframe} if timeframe else {})}
            if kind == "bars":
                spec["priceBasis"] = basis
            def report(value, before=done):
                if progress is not None:
                    progress({**value, "done": before + value["done"], "total": total, "step": "prices"})
            payload: dict[str, Any] = {
                "symbols": [item["instrumentId"] for item in batch],
                "data": [spec],
                "start": M.timestamp(since),
                "end": M.timestamp(until),
            }
            if source:
                payload["source"] = source
                if replace_source:
                    payload["replaceSource"] = True
            result = await run_task(ctx, "market.fetch", payload, report)
            failures.extend(result["failures"])
            if result.get("state") == "interrupted":
                raise ContractError("interrupted", t("Market fetch was interrupted."), {"jobId": result["jobId"]}, execution="failed")
            done += len(batch)
    return failures


def _timestamp_to_ns(value: Any, *, time_unit: str | None = None) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = int(value)
        if time_unit == "ns":
            return v
        if time_unit == "ms":
            return v * M.MS
        return v * M.MS if abs(v) < 10**14 else v
    if isinstance(value, datetime):
        return int(value.timestamp() * 1_000_000_000)
    text = str(value).strip()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        return _timestamp_to_ns(int(text), time_unit=time_unit)
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return int(dt.timestamp() * 1_000_000_000)


def _parquet_time_stats_ns(path: str | Path, *, time_unit: str | None = None) -> tuple[int, int | None, int | None, bool]:
    """Read Parquet footer/row-group statistics only (O(row_groups), zero full-table scan or OOM)."""
    import pyarrow.parquet as pq

    meta = pq.read_metadata(path)
    num_rows = int(meta.num_rows)
    col_names = list(meta.schema.names)
    has_inst = "instrumentId" in col_names
    time_idx = col_names.index("time") if "time" in col_names else -1
    min_ns: int | None = None
    max_ns: int | None = None
    if time_idx >= 0 and num_rows > 0:
        for rg_i in range(meta.num_row_groups):
            col_meta = meta.row_group(rg_i).column(time_idx)
            stats = col_meta.statistics
            if stats is not None and stats.has_min_max:
                lo = _timestamp_to_ns(stats.min, time_unit=time_unit)
                hi = _timestamp_to_ns(stats.max, time_unit=time_unit)
                if lo is not None:
                    min_ns = lo if min_ns is None else min(min_ns, lo)
                if hi is not None:
                    max_ns = hi if max_ns is None else max(max_ns, hi)
        if min_ns is None or max_ns is None:
            pf = pq.ParquetFile(path)
            first_tbl = pf.read_row_group(0, columns=["time"])
            last_tbl = pf.read_row_group(meta.num_row_groups - 1, columns=["time"])
            if len(first_tbl) > 0:
                min_ns = _timestamp_to_ns(first_tbl.column(0)[0].as_py(), time_unit=time_unit)
            if len(last_tbl) > 0:
                max_ns = _timestamp_to_ns(last_tbl.column(0)[-1].as_py(), time_unit=time_unit)
    return num_rows, min_ns, max_ns, has_inst


def _explicit_instrument_id(ref: dict[str, Any], series_to_instrument: dict[str, str] | None = None) -> str | None:
    """Resolve the single instrument ID strictly from explicit ``ExportFile`` metadata or 1-series mapping."""
    if ref.get("instrumentId"):
        return str(ref["instrumentId"])
    series_list = ref.get("series") or []
    if series_to_instrument and len(series_list) == 1:
        iid = series_to_instrument.get(series_list[0])
        if iid:
            return iid
    return None


def _record_inventory_entry(
    found: dict[tuple[str, str], dict[str, Any]],
    key: tuple[str, str],
    part_entry: dict[str, Any],
    rows: int,
    start_ns: int,
    end_ns: int,
) -> None:
    before = found.get(key)
    if before is None:
        found[key] = {
            "files": [part_entry],
            "rows": rows,
            "start": start_ns // M.MS,
            "end": end_ns // M.MS,
            "startNs": start_ns,
            "endNs": end_ns,
        }
    else:
        before["files"].append(part_entry)
        before["rows"] += rows
        before["startNs"] = min(before["startNs"], start_ns)
        before["endNs"] = max(before["endNs"], end_ns)
        before["start"], before["end"] = before["startNs"] // M.MS, before["endNs"] // M.MS


def file_inventory(
    files: list[dict[str, Any]],
    *,
    series_to_instrument: dict[str, str] | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Inspect exported Parquet files consuming explicit Market ``ExportFile`` layout/metadata."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for ref in files:
        time_unit = ref.get("timeUnit")
        rows, min_ns, max_ns, has_inst = _parquet_time_stats_ns(ref["path"], time_unit=time_unit)
        if rows == 0:
            continue
        layout = ref.get("layout")
        iid = _explicit_instrument_id(ref, series_to_instrument)
        use_footer_fast_path = (
            layout == "raw_partition"
            or (layout == "canonical_long" and ref.get("instrumentId") is not None)
            or (layout is None and (ref.get("instrumentId") is not None or not has_inst))
        )
        if use_footer_fast_path:
            if iid is None:
                raise ContractError(
                    "conflict",
                    t("Exported file {name} has no instrumentId column or series mapping.", name=Path(ref["path"]).name),
                )
            start_ns = min_ns if min_ns is not None else _timestamp_to_ns((ref.get("range") or {}).get("start"), time_unit=time_unit) or 0
            end_ns = max_ns if max_ns is not None else _timestamp_to_ns((ref.get("range") or {}).get("end"), time_unit=time_unit) or start_ns
            key = (str(ref.get("content") or ""), iid)
            part_entry = {**ref, "instrumentId": iid, "rows": rows, "startNs": start_ns, "endNs": end_ns}
            _record_inventory_entry(found, key, part_entry, rows, start_ns, end_ns)
            continue

        # Multi-instrument canonical_long file: group by instrumentId using narrow 2-column read.
        table = pq.read_table(ref["path"], columns=["instrumentId", "time"])
        summary = table.group_by("instrumentId").aggregate([("time", "min"), ("time", "max"), ("time", "count")])
        firsts = summary["time_min"].cast(pa.int64()).to_pylist()
        lasts = summary["time_max"].cast(pa.int64()).to_pylist()
        for row, first_raw, last_raw in zip(summary.to_pylist(), firsts, lasts, strict=True):
            first_ns = _timestamp_to_ns(first_raw, time_unit=time_unit) or 0
            last_ns = _timestamp_to_ns(last_raw, time_unit=time_unit) or first_ns
            key = (str(ref.get("content") or ""), row["instrumentId"])
            part_entry = {**ref, "instrumentId": row["instrumentId"], "rows": int(row["time_count"]), "startNs": first_ns, "endNs": last_ns}
            _record_inventory_entry(found, key, part_entry, int(row["time_count"]), first_ns, last_ns)
    return found


def _ingest_artifact_into_freeze_blocks(artifact: dict[str, Any], freeze_store: Any | None) -> dict[str, Any]:
    """Ingest a Market handoff artifact directly into ``DataFreezeStore.blocks`` under ``freeze_store._guard``."""
    src = Path(artifact["path"])
    expected_sha = artifact.get("sha256")
    size = int(artifact.get("bytes") or src.stat().st_size)
    if freeze_store is None:
        return {
            "path": str(src),
            "bytes": size,
            "sha256": expected_sha,
        }
    return freeze_store.ingest_block(src, expected_sha256=expected_sha, expected_bytes=size)


async def capture_window(ctx, request, owner, *, freeze_store: Any | None = None):
    selections = request["selections"]
    since, until = request["since"], request["until"]
    progress = request.get("progress")
    allow_empty = request.get("allowEmpty", False)
    source = request.get("source")
    replace_source = bool(request.get("replaceSource", False))
    fetch_kw = {"source": source, "replace_source": replace_source} if (source is not None or replace_source) else {}
    rev_kw = {"source": source} if source is not None else {}
    eff_fill = "none" if request.get("cacheOnly") else request.get("fill", "missing")
    failures = (
        await fetch(ctx, selections, since, until, progress, **fetch_kw)
        if eff_fill == "missing"
        else []
    )
    instruments = {item["instrument"]["instrumentId"]: item["instrument"] for item in selections}
    series_to_instrument = {item["series"]["seriesId"]: item["instrument"]["instrumentId"] for item in selections}
    if failures and not allow_empty:
        first = failures[0]
        raise failure(first["problem"], instruments[first["instrumentId"]])
    failed = {item["instrumentId"]: item["problem"] for item in failures}
    pending = [item for item in selections if item["instrument"]["instrumentId"] not in failed]
    before = await M.revisions(ctx, pending, until, **rev_kw)
    selected, gaps, references = {}, [], []
    groups = defaultdict(list)
    for item in pending:
        series = item["series"]
        groups[(series["capability"], series.get("timeframe"), series["priceBasis"], series.get("importId"))].append(item)

    try:
        for items in groups.values():
            todo = items
            for attempt in range(3):
                result = await run_task(
                    ctx,
                    "market.export",
                    {
                        "series": [{"instrumentId": item["instrument"]["instrumentId"], "series": item["series"]} for item in todo],
                        "start": M.timestamp(since),
                        "end": M.timestamp(until),
                        "fill": "none",
                        "allowEmpty": allow_empty,
                        "format": "parquet",
                    },
                    progress and (lambda value: progress({**value, "step": "export"})),
                )
                own: list[dict[str, Any]] = []
                files: list[dict[str, Any]] = []
                written_contents: dict[str, list[str]] = defaultdict(list)
                try:
                    for item in result["files"]:
                        if freeze_store is not None:
                            ingested = await asyncio.to_thread(_ingest_artifact_into_freeze_blocks, item["artifact"], freeze_store)
                        else:
                            ingested = await acquire(ctx, item["artifact"], owner, own)
                        file_ref: dict[str, Any] = {
                            **ingested,
                            "content": item["content"],
                            "series": list(item.get("series") or []),
                            "range": item.get("range"),
                            "rows": item.get("rows"),
                        }
                        for meta_key in ("layout", "instrumentId", "timeframe", "timeUnit"):
                            if item.get(meta_key) is not None:
                                file_ref[meta_key] = item[meta_key]
                        files.append(file_ref)
                        for sid in item.get("series") or []:
                            written_contents[sid].append(item["content"])
                    after = await M.revisions(ctx, todo, until, **rev_kw)
                    changed = [item for item in todo if before[item["series"]["seriesId"]] != after[item["series"]["seriesId"]]]
                    if changed:
                        if own:
                            await release(ctx, own, owner)
                            own = []
                        if attempt == 2:
                            raise ContractError(
                                "conflict",
                                t("Market data changed repeatedly while freezing the run."),
                                {"instruments": [item["instrument"]["instrumentId"] for item in changed]},
                            )
                        before.update(after)
                        continue
                    inventory = await asyncio.to_thread(
                        file_inventory,
                        files,
                        series_to_instrument=series_to_instrument,
                    )
                    for item in result["failures"]:
                        failed[item["instrumentId"]] = item["problem"]
                    gaps.extend(result["gaps"])
                    if result["failures"] and not allow_empty:
                        first = result["failures"][0]
                        raise failure(first["problem"], instruments[first["instrumentId"]])
                    for item in todo:
                        series, instrument = item["series"], item["instrument"]
                        sid = series["seriesId"]
                        iid = instrument["instrumentId"]
                        part_files: list[dict[str, Any]] = []
                        total_rows = 0
                        min_ns: int | None = None
                        max_ns: int | None = None
                        if iid not in failed and sid in written_contents:
                            seen_contents: set[str] = set()
                            for content_key in written_contents[sid]:
                                if content_key in seen_contents:
                                    continue
                                seen_contents.add(content_key)
                                detail = inventory.get((content_key, iid))
                                if detail is None:
                                    continue
                                part_files.extend(detail["files"])
                                total_rows += int(detail["rows"])
                                min_ns = detail["startNs"] if min_ns is None else min(min_ns, detail["startNs"])
                                max_ns = detail["endNs"] if max_ns is None else max(max_ns, detail["endNs"])
                        part_files.sort(key=lambda f: (f.get("startNs") or 0, str(f.get("content") or "")))
                        revision = after[sid]
                        selected[sid] = {
                            **item,
                            "files": part_files,
                            "version": revision["revision"],
                            "source": revision["source"],
                            "coverage": {
                                "exportedRows": total_rows,
                                "exportedRange": (
                                    {"start": min_ns // M.MS, "end": max_ns // M.MS, "startNs": min_ns, "endNs": max_ns}
                                    if min_ns is not None and max_ns is not None
                                    else None
                                ),
                                "gaps": [row["gap"] for row in result["gaps"] if row["instrumentId"] == iid],
                            },
                        }
                    references.extend(own)
                    own = []
                    break
                finally:
                    if own:
                        await release(ctx, own, owner)

        for item in selections:
            series, instrument = item["series"], item["instrument"]
            if series["seriesId"] not in selected:
                selected[series["seriesId"]] = {
                    **item,
                    "files": [],
                    "version": 0,
                    "source": None,
                    "coverage": {"exportedRows": 0, "exportedRange": None, "gaps": []},
                }
            if instrument["instrumentId"] in failed:
                selected[series["seriesId"]]["problem"] = failed[instrument["instrumentId"]]
        return {
            "kind": "market",
            "references": references,
            "manifest": {
                "selections": [selected[item["series"]["seriesId"]] for item in selections],
                "requestedRange": {"since": since, "until": until},
                "gaps": gaps,
                "failures": [{"instrumentId": key, "problem": problem} for key, problem in failed.items()],
            },
        }
    except BaseException:
        if references:
            await release(ctx, references, owner)
        raise


async def capture(ctx, request, owner, *, freeze_store: Any | None = None):
    """A date selection may span calendars; each export and its revision check uses that calendar's actual instants."""
    extra_kw = {"freeze_store": freeze_store} if freeze_store is not None else {}
    windows = request.get("windows")
    if windows is None:
        return await capture_window(ctx, request, owner, **extra_kw)
    groups = defaultdict(list)
    for selection in request["selections"]:
        groups[tuple(windows[selection["instrument"]["instrumentId"]])].append(selection)
    references, selected, gaps, failures = [], {}, [], []
    try:
        for (since, until), selections in groups.items():
            captured = await capture_window(
                ctx,
                {**request, "selections": selections, "since": since, "until": until},
                owner,
                **extra_kw,
            )
            references.extend(captured["references"])
            manifest = captured["manifest"]
            selected.update((item["series"]["seriesId"], item) for item in manifest["selections"])
            gaps.extend(manifest["gaps"])
            failures.extend(manifest["failures"])
        return {
            "kind": "market",
            "references": references,
            "manifest": {
                "selections": [selected[item["series"]["seriesId"]] for item in request["selections"]],
                "requestedRange": {"since": request["since"], "until": request["until"]},
                "gaps": gaps,
                "failures": failures,
            },
        }
    except BaseException:
        if references:
            await release(ctx, references, owner)
        raise
