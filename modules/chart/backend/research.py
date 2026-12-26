"""Immutable overlays and the exact Market bar window shared by an embed and its saved chart."""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import ValidationError
from talyx_sdk import ContractError
from talyx_sdk.atomic import read_bytes_shared, write_atomic
from talyx_sdk.i18n import t
from talyx_sdk.migration import is_symlink_or_junction

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.python.types import FileRef

from . import bars
from .models import ResearchLayer

LOG = logging.getLogger(__name__)
BAR_LIMIT = 200_000
MARKER_LIMIT = 20_000
DEFAULT_MARKER_SLICE_LIMIT = 2_000
MAX_MARKER_SLICE_LIMIT = 20_000
PAGE_SIZE = 10_000  # Market.read_series maximum
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_MARKER_COLUMNS = ("time", "side", "price", "quantity")
_OPTIONAL_MARKER_COLUMNS = ("positionId", "label")
_NS_THRESHOLD = 10**14


def _sha256_file(path: Path) -> tuple[int, str]:
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            total += len(chunk)
            hasher.update(chunk)
    return total, hasher.hexdigest()


@functools.lru_cache(maxsize=64)
def _validate_marker_file_cached(
    resolved_path: str,
    st_mtime_ns: int,
    st_size: int,
    expected_sha256: str,
) -> Path:
    path = Path(resolved_path)
    try:
        size, digest = _sha256_file(path)
    except OSError as error:
        raise ContractError("not_found", t("The marker file is unavailable")) from error
    if size != st_size or digest != expected_sha256:
        raise ContractError("invalid_input", t("The marker file differs from its file reference"))
    try:
        pf = pq.ParquetFile(path)
        names = set(pf.schema_arrow.names)
    except Exception as error:  # noqa: BLE001 -- invalid or corrupt parquet file
        raise ContractError("invalid_input", t("Invalid marker Parquet file")) from error
    missing = [col for col in _REQUIRED_MARKER_COLUMNS if col not in names]
    if missing:
        raise ContractError("invalid_input", t("Marker file is missing required columns: {cols}", cols=", ".join(missing)))
    return path


def resolve_marker_file(ref: FileRef, module_data: Path | None) -> Path:
    """Validate a markerFile FileRef (existence, module storage containment, byte size, sha256, Parquet schema)."""
    path = Path(ref.path).resolve()
    if module_data is not None and not path.is_relative_to(module_data.resolve()):
        raise ContractError("invalid_input", t("A research snapshot must come from module storage"))
    try:
        st = path.stat()
    except OSError as error:
        raise ContractError("not_found", t("The marker file is unavailable")) from error
    if st.st_size != ref.bytes:
        raise ContractError("invalid_input", t("The marker file differs from its file reference"))
    return _validate_marker_file_cached(str(path), st.st_mtime_ns, st.st_size, ref.sha256)


def _persist_sidecar(src: Path, dst: Path) -> None:
    """Persist an isolated immutable copy of the marker sidecar atomically."""
    if dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        shutil.copy2(src, tmp)
        try:
            os.replace(tmp, dst)
        except (FileExistsError, PermissionError):
            if not dst.exists():
                raise
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def _time_scalar_to_ms(value, arrow_type: pa.DataType) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return int(dt.timestamp() * 1000)
    if pa.types.is_timestamp(arrow_type):
        unit = arrow_type.unit
        iv = int(value)
        if unit == "ns":
            return iv // 1_000_000
        if unit == "us":
            return iv // 1_000
        if unit == "ms":
            return iv
        return iv * 1_000
    iv = int(value)
    return iv // 1_000_000 if abs(iv) > _NS_THRESHOLD else iv


def _times_array_to_ms(col: pa.ChunkedArray | pa.Array) -> np.ndarray:
    arrow_type = col.type
    try:
        if pa.types.is_timestamp(arrow_type):
            arr = col.cast(pa.timestamp("ms", tz=arrow_type.tz)).cast(pa.int64()).to_numpy(zero_copy_only=False)
            return arr.astype(np.int64, copy=False)
        arr = col.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError, ValueError) as error:
        raise ContractError("invalid_input", t("Invalid marker Parquet file")) from error
    if arr.size == 0:
        return arr
    # Normalize ns -> ms if timestamps exceed 10^14 (year ~5138 in ms, ~1970-01-02 in ns).
    if int(np.max(np.abs(arr))) > _NS_THRESHOLD:
        return arr // 1_000_000
    return arr


def _numeric_array_to_float64(col: pa.ChunkedArray | pa.Array) -> np.ndarray:
    """Safely convert a Parquet numeric/string column to float64, mapping null or non-numeric entries to NaN."""
    arrow_type = col.type
    if pa.types.is_floating(arrow_type) or pa.types.is_integer(arrow_type) or pa.types.is_decimal(arrow_type):
        try:
            arr = col.cast(pa.float64(), safe=False).to_numpy(zero_copy_only=False)
            return np.asarray(arr, dtype=np.float64)
        except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError, ValueError):
            pass
    out = np.empty(len(col), dtype=np.float64)
    for idx, raw in enumerate(col.to_pylist()):
        if raw is None or isinstance(raw, bool):
            out[idx] = np.nan
            continue
        try:
            out[idx] = float(raw)
        except (TypeError, ValueError):
            out[idx] = np.nan
    return out


def _normalize_side(raw_side) -> str | None:
    if raw_side is None:
        return None
    normalized = str(raw_side).strip().lower()
    if normalized in ("buy", "sell"):
        return normalized
    return None


def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")


def _downsample_single_side(times: np.ndarray, prices: np.ndarray, limit: int) -> np.ndarray:
    """Downsample one side's matched markers to <= limit while preserving first/last and per-bucket price extremes."""
    total = int(times.size)
    if total <= limit:
        return np.arange(total, dtype=np.int64)
    if limit <= 2:
        return np.array([0, total - 1][:limit], dtype=np.int64)
    buckets = max(1, limit // 2)
    edges = np.linspace(0, total, buckets + 1, dtype=np.int64)
    picked: list[int] = [0, total - 1]
    for b in range(buckets):
        lo, hi = int(edges[b]), int(edges[b + 1])
        if hi <= lo:
            continue
        seg_prices = prices[lo:hi]
        finite_mask = np.isfinite(seg_prices)
        if np.any(finite_mask):
            min_idx = lo + int(np.nanargmin(seg_prices))
            max_idx = lo + int(np.nanargmax(seg_prices))
            picked.append(min_idx)
            if max_idx != min_idx:
                picked.append(max_idx)
        else:
            picked.append(lo)
    unique_sorted = np.unique(np.asarray(picked, dtype=np.int64))
    if unique_sorted.size > limit:
        sel = np.linspace(0, unique_sorted.size - 1, limit, dtype=np.int64)
        unique_sorted = unique_sorted[sel]
    return unique_sorted


def _downsample_indices(
    times: np.ndarray,
    prices: np.ndarray,
    limit: int,
    sides: list[str] | np.ndarray | None = None,
) -> np.ndarray:
    """Downsample matched markers to <= limit. When ``sides`` is given, downsample buys and sells
    separately so neither entries nor exits can vanish under dense viewports, then merge sorted."""
    total = int(times.size)
    if total <= limit:
        return np.arange(total, dtype=np.int64)
    if sides is None or limit <= 1:
        return _downsample_single_side(times, prices, limit)
    side_arr = np.asarray(sides)
    buy_idx = np.flatnonzero(side_arr == "buy")
    sell_idx = np.flatnonzero(side_arr == "sell")
    if buy_idx.size == 0 or sell_idx.size == 0:
        return _downsample_single_side(times, prices, limit)
    buy_budget = min(int(buy_idx.size), max(1, limit // 2))
    sell_budget = min(int(sell_idx.size), max(1, limit - buy_budget))
    if buy_budget + sell_budget > limit:
        buy_budget = max(1, limit - sell_budget)
    rem = limit - buy_budget - sell_budget
    if rem > 0 and buy_idx.size > buy_budget:
        add = min(rem, int(buy_idx.size) - buy_budget)
        buy_budget += add
        rem -= add
    if rem > 0 and sell_idx.size > sell_budget:
        sell_budget += min(rem, int(sell_idx.size) - sell_budget)
    picked_buy = buy_idx[_downsample_single_side(times[buy_idx], prices[buy_idx], buy_budget)]
    picked_sell = sell_idx[_downsample_single_side(times[sell_idx], prices[sell_idx], sell_budget)]
    return np.sort(np.concatenate((picked_buy, picked_sell)))


def _matching_row_groups(
    pf: pq.ParquetFile,
    time_field_idx: int,
    time_type: pa.DataType,
    start_ms: int | None,
    end_ms: int | None,
) -> list[int]:
    meta = pf.metadata
    if start_ms is None and end_ms is None:
        return list(range(meta.num_row_groups))
    matching: list[int] = []
    for rg in range(meta.num_row_groups):
        stats = meta.row_group(rg).column(time_field_idx).statistics
        if stats is not None and stats.has_min_max:
            rg_min = _time_scalar_to_ms(stats.min, time_type)
            rg_max = _time_scalar_to_ms(stats.max, time_type)
            if (end_ms is not None and rg_min is not None and rg_min > end_ms) or (
                start_ms is not None and rg_max is not None and rg_max < start_ms
            ):
                continue
        matching.append(rg)
    return matching


def _format_marker_rows(sel_table: pa.Table, sel_times: np.ndarray, names: set[str]) -> list[dict]:
    sides = sel_table.column("side").to_pylist()
    prices = sel_table.column("price").to_pylist()
    quantities = sel_table.column("quantity").to_pylist()
    pos_ids = sel_table.column("positionId").to_pylist() if "positionId" in names else None
    labels = sel_table.column("label").to_pylist() if "label" in names else None
    out: list[dict] = []
    for i, raw_side in enumerate(sides):
        side = _normalize_side(raw_side)
        raw_price, raw_qty = prices[i], quantities[i]
        if side is None or raw_price is None or raw_qty is None or isinstance(raw_price, bool) or isinstance(raw_qty, bool):
            continue
        try:
            price, qty = float(raw_price), float(raw_qty)
        except (TypeError, ValueError):
            continue
        if not (np.isfinite(price) and np.isfinite(qty)):
            continue
        ms = int(sel_times[i])
        item: dict = {
            "time": _iso_utc(ms),
            "timeMs": ms,
            "side": side,
            "price": price,
            "quantity": qty,
        }
        if pos_ids is not None and pos_ids[i] is not None:
            item["positionId"] = str(pos_ids[i])
        if labels is not None and labels[i] is not None:
            item["label"] = str(labels[i])
        out.append(item)
    return out


def slice_marker_parquet(
    path: Path,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    limit: int = DEFAULT_MARKER_SLICE_LIMIT,
) -> dict:
    """Viewport-slice a large trade-marker Parquet sidecar using row-group statistics pruning."""
    capped_limit = max(1, min(int(limit), MAX_MARKER_SLICE_LIMIT))
    try:
        pf = pq.ParquetFile(path)
    except Exception as error:  # noqa: BLE001
        raise ContractError("not_found", t("The marker file is unavailable")) from error

    schema = pf.schema_arrow
    names = set(schema.names)
    missing = [col for col in _REQUIRED_MARKER_COLUMNS if col not in names]
    if missing:
        raise ContractError("invalid_input", t("Marker file is missing required columns: {cols}", cols=", ".join(missing)))

    time_field_idx = schema.get_field_index("time")
    read_cols = list(_REQUIRED_MARKER_COLUMNS) + [col for col in _OPTIONAL_MARKER_COLUMNS if col in names]
    matching_rgs = _matching_row_groups(pf, time_field_idx, schema.field(time_field_idx).type, start_ms, end_ms)
    if not matching_rgs:
        return {"markers": [], "total": 0, "sampled": False}

    table = pf.read_row_groups(matching_rgs, columns=read_cols)
    if table.num_rows == 0:
        return {"markers": [], "total": 0, "sampled": False}

    times_ms = _times_array_to_ms(table.column("time"))
    all_prices = _numeric_array_to_float64(table.column("price"))
    all_qtys = _numeric_array_to_float64(table.column("quantity"))
    norm_sides = [_normalize_side(raw) for raw in table.column("side").to_pylist()]
    valid_sides = np.fromiter((s is not None for s in norm_sides), dtype=bool, count=len(norm_sides))
    mask = np.isfinite(all_prices) & np.isfinite(all_qtys) & valid_sides
    if start_ms is not None:
        mask &= times_ms >= start_ms
    if end_ms is not None:
        mask &= times_ms <= end_ms

    matched_idx = np.flatnonzero(mask)
    total = int(matched_idx.size)
    if total == 0:
        return {"markers": [], "total": 0, "sampled": False}

    matched_times = times_ms[matched_idx]
    if matched_times.size > 1 and np.any(matched_times[1:] < matched_times[:-1]):
        order = np.argsort(matched_times, kind="stable")
        matched_idx = matched_idx[order]
        matched_times = matched_times[order]

    sampled = total > capped_limit
    if sampled:
        matched_sides = [norm_sides[int(i)] for i in matched_idx]
        sel = _downsample_indices(matched_times, all_prices[matched_idx], capped_limit, sides=matched_sides)
        final_idx = matched_idx[sel]
    else:
        final_idx = matched_idx
    sel_times = times_ms[final_idx]
    sel_table = table.take(pa.array(final_idx, type=pa.int64()))
    return {"markers": _format_marker_rows(sel_table, sel_times, names), "total": total, "sampled": sampled}


class LayerStore:
    """Content-addressed read-only sidecar storage for immutable ResearchLayer payloads."""

    def __init__(self, directory: Path):
        self.directory = directory

    def path_for(self, digest: str) -> Path:
        if not _DIGEST_RE.match(digest):
            raise ContractError("invalid_input", t("Invalid research layer digest"))
        return self.directory / f"{digest}.json"

    def markers_path_for(self, digest: str) -> Path:
        if not _DIGEST_RE.match(digest):
            raise ContractError("invalid_input", t("Invalid research layer digest"))
        return self.directory / f"{digest}.markers.parquet"

    def write(self, layer: ResearchLayer, *, module_data: Path | None = None) -> str:
        src_marker_path: Path | None = None
        marker_sha256: str | None = None
        if layer.markerFile is not None:
            src_marker_path = resolve_marker_file(layer.markerFile, module_data)
            marker_sha256 = layer.markerFile.sha256
            if layer.markerCount is None:
                row_count = int(pq.ParquetFile(src_marker_path).metadata.num_rows)
                layer = layer.model_copy(update={"markerCount": row_count})
        dumped = layer.model_dump(mode="json", by_alias=True)
        # Never persist external temporary markerFile paths or hash them into the content digest.
        dumped.pop("markerFile", None)
        if dumped.get("markerCount") is None:
            dumped.pop("markerCount", None)
        for m in dumped.get("markers") or ():
            if m.get("positionId") is None:
                m.pop("positionId", None)
            if m.get("label") is None:
                m.pop("label", None)
        if src_marker_path is not None:
            dumped["hasMarkerFile"] = True
        digest_material = {**dumped, "markerFileSha256": marker_sha256} if marker_sha256 is not None else dumped
        digest_bytes = json.dumps(digest_material, separators=(",", ":"), allow_nan=False).encode("utf-8")
        digest = hashlib.sha256(digest_bytes).hexdigest()
        payload = json.dumps(dumped, separators=(",", ":"), allow_nan=False).encode("utf-8")
        target = self.directory / f"{digest}.json"
        if src_marker_path is not None:
            _persist_sidecar(src_marker_path, self.directory / f"{digest}.markers.parquet")
        if not target.exists():
            self.directory.mkdir(parents=True, exist_ok=True)
            write_atomic(target, payload)
        return digest

    def read(self, digest: str) -> dict:
        target = self.path_for(digest)
        try:
            data = read_bytes_shared(target)
        except OSError as error:
            raise ContractError("not_found", t("The stored research layer file is unavailable")) from error
        return json.loads(data)

    def slice_markers(
        self,
        digest: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = DEFAULT_MARKER_SLICE_LIMIT,
    ) -> dict:
        sidecar = self.markers_path_for(digest)
        if sidecar.is_file():
            return slice_marker_parquet(sidecar, start_ms=start_ms, end_ms=end_ms, limit=limit)
        stored = self.read(digest)
        inline = stored.get("markers") or []
        capped_limit = max(1, min(int(limit), MAX_MARKER_SLICE_LIMIT))
        matched: list[tuple[int, dict]] = []
        for item in inline:
            side = _normalize_side(item.get("side"))
            if side is None:
                continue
            try:
                price_val = float(item["price"])
                qty_val = float(item["quantity"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (np.isfinite(price_val) and np.isfinite(qty_val)):
                continue
            ms = milliseconds(item["time"])
            if start_ms is not None and ms < start_ms:
                continue
            if end_ms is not None and ms > end_ms:
                continue
            matched.append((ms, {**item, "side": side, "price": price_val, "quantity": qty_val, "timeMs": ms}))
        matched.sort(key=lambda pair: pair[0])
        total = len(matched)
        sampled = total > capped_limit
        if sampled:
            t_arr = np.asarray([m[0] for m in matched], dtype=np.int64)
            p_arr = np.asarray([m[1]["price"] for m in matched], dtype=np.float64)
            s_arr = [m[1]["side"] for m in matched]
            idx = _downsample_indices(t_arr, p_arr, capped_limit, sides=s_arr)
            result = [matched[int(i)][1] for i in idx]
        else:
            result = [m[1] for m in matched]
        return {"markers": result, "total": total, "sampled": sampled}


def _extract_layer_digests(raw: str | None, digests: set[str]) -> None:
    if not raw:
        return
    with contextlib.suppress(ValueError, TypeError):
        doc = json.loads(raw)
        if isinstance(doc, dict) and isinstance(doc.get("layers"), list):
            for layer in doc["layers"]:
                if isinstance(layer, dict):
                    digest = layer.get("digest")
                    if isinstance(digest, str) and digest:
                        digests.add(digest)


def collect_referenced_layer_digests(store) -> set[str]:
    """Return every research-layer sidecar digest still referenced by charts or rollbackable chart history."""
    digests: set[str] = set()
    tables = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "charts" in tables:
        for raw_doc, raw_saved in store.db.execute("SELECT document, saved_document FROM charts").fetchall():
            _extract_layer_digests(raw_doc, digests)
            _extract_layer_digests(raw_saved, digests)
    if "changes" in tables:
        for raw_orig, raw_chg in store.db.execute(
            "SELECT original, changed FROM changes WHERE kind = 'chart'"
        ).fetchall():
            _extract_layer_digests(raw_orig, digests)
            _extract_layer_digests(raw_chg, digests)
    return digests


def prune_unreferenced_research_layers(data_dir: Path, referenced_digests: set[str]) -> int:
    """Remove orphaned ``data/research_layers`` sidecar files not referenced by any surviving chart."""
    layers_dir = data_dir / "research_layers"
    if not layers_dir.is_dir() or is_symlink_or_junction(layers_dir):
        return 0
    removed = 0
    for child in list(layers_dir.iterdir()):
        if is_symlink_or_junction(child):
            continue
        if child.is_file() and child.suffix == ".json" and child.stem in referenced_digests:
            continue
        if (
            child.is_file()
            and child.name.endswith(".markers.parquet")
            and child.name[: -len(".markers.parquet")] in referenced_digests
        ):
            continue
        with contextlib.suppress(OSError):
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
    return removed


def _externalize_layers_in_doc(
    raw: str | None,
    layer_store: LayerStore,
    *,
    tolerate_invalid: bool = False,
    context: str = "",
) -> tuple[str | None, bool]:
    """Convert v1 inline ResearchLayer entries in a serialized ChartDocument JSON into v2 sidecar references."""
    if not raw:
        return raw, False
    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        if tolerate_invalid:
            LOG.warning("Skipping corrupt chart history JSON during v1->v2 migration (%s): %s", context, exc)
            return raw, False
        raise
    if not isinstance(doc, dict):
        return raw, False
    layers = doc.get("layers")
    if not isinstance(layers, list) or not layers:
        return raw, False
    changed = False
    upgraded = []
    for index, item in enumerate(layers):
        if not isinstance(item, dict):
            upgraded.append(item)
            continue
        if "digest" in item and "series" not in item and "markers" not in item:
            upgraded.append(item)
            continue
        full_fields = {
            key: item[key]
            for key in ("id", "label", "instrumentId", "timeframe", "adjustment", "window", "panes", "series", "markers")
            if key in item
        }
        full_fields.setdefault("panes", [])
        full_fields.setdefault("series", [])
        full_fields.setdefault("markers", [])
        try:
            validated = ResearchLayer.model_validate(full_fields)
        except (ValidationError, TypeError, ValueError) as exc:
            if tolerate_invalid:
                LOG.warning(
                    "Skipping invalid inline research layer during v1->v2 migration (%s layer#%d): %s",
                    context,
                    index,
                    exc,
                )
                upgraded.append(item)
                continue
            raise
        digest = layer_store.write(validated)
        upgraded.append({
            "id": validated.id,
            "label": validated.label,
            "instrumentId": validated.instrumentId,
            "timeframe": validated.timeframe,
            "adjustment": validated.adjustment,
            "window": validated.window.model_dump(mode="json", by_alias=True),
            "panes": [pane.model_dump(mode="json", by_alias=True) for pane in validated.panes],
            "visible": bool(item.get("visible", True)),
            "version": str(item.get("version") or uuid.uuid4().hex),
            "symbol": str(item.get("symbol") or ""),
            "digest": digest,
        })
        changed = True
    if not changed:
        return raw, False
    doc["layers"] = upgraded
    return json.dumps(doc, separators=(",", ":"), allow_nan=False), True


def migrate_v1_to_v2(data_dir: Path) -> None:
    """Data format v1 -> v2 migration: externalize inline research layers from chart.db into sidecar files."""
    db_path = data_dir / "chart.db"
    if not db_path.exists():
        return
    layer_store = LayerStore(data_dir / "research_layers")
    db = sqlite3.connect(db_path, isolation_level=None)
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        db.execute("BEGIN")
        if "charts" in tables:
            rows = db.execute("SELECT id, document, saved_document FROM charts").fetchall()
            for chart_id, doc_raw, saved_raw in rows:
                try:
                    new_doc, doc_changed = _externalize_layers_in_doc(
                        doc_raw, layer_store, tolerate_invalid=True, context=f"chart:{chart_id}:document",
                    )
                    new_saved, saved_changed = _externalize_layers_in_doc(
                        saved_raw, layer_store, tolerate_invalid=True, context=f"chart:{chart_id}:saved",
                    )
                except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
                    LOG.warning("Skipping corrupt chart row %s during v1->v2 migration: %s", chart_id, exc)
                    continue
                if doc_changed or saved_changed:
                    db.execute("UPDATE charts SET document = ?, saved_document = ? WHERE id = ?",
                               (new_doc, new_saved, chart_id))
        if "changes" in tables:
            rows = db.execute("SELECT rowid, original, changed FROM changes WHERE kind = 'chart'").fetchall()
            for rowid, orig_raw, chg_raw in rows:
                try:
                    new_orig, orig_changed = _externalize_layers_in_doc(
                        orig_raw, layer_store, tolerate_invalid=True, context=f"changes:{rowid}:original",
                    )
                    new_chg, chg_changed = _externalize_layers_in_doc(
                        chg_raw, layer_store, tolerate_invalid=True, context=f"changes:{rowid}:changed",
                    )
                except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
                    LOG.warning("Skipping corrupt chart change history row %s during v1->v2 migration: %s", rowid, exc)
                    continue
                if orig_changed or chg_changed:
                    db.execute("UPDATE changes SET original = ?, changed = ? WHERE rowid = ?",
                               (new_orig, new_chg, rowid))
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def milliseconds(text: str) -> int:
    try:
        instant = datetime.fromisoformat(text)
        return int((instant if instant.tzinfo else instant.replace(tzinfo=UTC)).timestamp() * 1000)
    except (ValueError, OverflowError) as error:
        raise ContractError("invalid_input", t("Invalid ISO-8601 time: {text}", text=text)) from error


def limit(item: str, count: int, maximum: int) -> None:
    if count > maximum:
        raise ContractError("too_large", t("{item} contains {count} entries, {value} over the {maximum} limit", item=item, count=f'{count:,}', value=f'{count - maximum:,}', maximum=f'{maximum:,}'))


def load_reference(ref: FileRef, module_data: Path) -> ResearchLayer:
    path = Path(ref.path).resolve()
    if not path.is_relative_to(module_data):
        raise ContractError("invalid_input", t("A research snapshot must come from module storage"))
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ContractError("not_found", t("The research snapshot file is unavailable")) from error
    if len(data) != ref.bytes or hashlib.sha256(data).hexdigest() != ref.sha256:
        raise ContractError("invalid_input", t("The research snapshot differs from its file reference"))
    try:
        return ResearchLayer.model_validate_json(data)
    except ValidationError as error:
        raise ContractError("invalid_input", "Invalid ResearchLayer file: " + str(error.errors(include_input=False)[:1])) from error


def check_layer(layer: ResearchLayer) -> tuple[int, int, bool]:
    start, end = milliseconds(layer.window.start), milliseconds(layer.window.to)
    if end < start:
        raise ContractError("invalid_input", t("Research window ends before it starts"))
    try:
        step = timeframe_nanoseconds(layer.timeframe)
    except ValueError as error:
        raise ContractError("invalid_input", str(error)) from error
    panes = [pane.key for pane in layer.panes]
    if "price" in panes or len(panes) != len(set(panes)):
        raise ContractError("invalid_input", t("Research panes need unique keys distinct from price"))
    for series in layer.series:
        limit(series.name, len(series.points), BAR_LIMIT)
        if series.pane != "price" and series.pane not in panes:
            raise ContractError("invalid_input", t("{name} refers to unknown pane {pane}", name=series.name, pane=series.pane))
        for point in series.points:
            milliseconds(point.time)
    limit("Trade markers", len(layer.markers), MARKER_LIMIT)
    for marker in layer.markers:
        milliseconds(marker.time)
    # Calendar months/years and exchange closures only reduce the possible count. Exchange daily opens
    # shift with DST, so only sub-day steps use this fast upper bound.
    safe_step = min(step or 86_400_000_000_000, 23 * 3_600_000_000_000)
    return start, end, (end - start) * 1_000_000 // safe_step >= BAR_LIMIT


async def history(market, instrument, series, start: int, end: int) -> dict:
    """Market reads the oldest page when start and end are supplied. Both bounds are inclusive."""
    columns = {key: [] for key in bars.FIELDS}
    count = 0
    cursor = start * 1_000_000
    while cursor <= end * 1_000_000:
        page = await market.client.read_series({"instrumentId": instrument["instrumentId"], "series": series,
                    "start": str(cursor), "end": str(end * 1_000_000), "limit": PAGE_SIZE, "fill": "await"})
        rows = page["columns"]
        count += len(rows["time"])
        if count <= BAR_LIMIT:
            for key, values in bars.columns(rows).items():
                if key in columns:
                    columns[key].extend(values)
        if len(rows["time"]) < PAGE_SIZE:
            break
        cursor = int(rows["time"][-1]) + 1
    limit("Window bars", count, BAR_LIMIT)
    return columns
