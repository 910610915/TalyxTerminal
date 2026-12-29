"""Declarative cross-machine configuration migration hooks for Quant (v0.3.6)."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    SKIP_DIR_NAMES,
    ExportBundleMeta,
    ExportInspect,
    ImportInspect,
    MigrationExtra,
    PostImportContext,
    PostImportReportPart,
    backup_sqlite,
    build_path_replacements,
    copy_safe_tree,
    copy_tree_with_sqlite_backup,
    inspect_import_version,
    is_sqlite_sidecar,
    is_symlink_or_junction,
    normalize_path_slash,
    rewrite_path_string,
    rewrite_paths_recursive,
    safe_tree_size,
    sanitize_exported_sqlite,
    sqlite_estimated_export_bytes,
    sqlite_has_rows,
    sqlite_tables,
)

from .packages import host_environment_info, jsonc, normalized, requested_names, requirement_key

LOG = logging.getLogger("talyx.quant.migration")

QUANT_REPLACE_PATHS: tuple[str, ...] = (
    "data/work-records.sqlite3",
    "data/objects",
    "user/common",
)
QUANT_EXTRA_REPLACE_PATHS: dict[str, tuple[str, ...]] = {
    "library_snapshots": ("data/library", "data/data-freeze"),
}
QUANT_PRESERVE_PATHS: tuple[str, ...] = (
    "data/factor-data",
    "data/factor-engine",
    "data/kernels",
    "data/handoff",
    "data/packages",
    "data/ml-extras",
)
_QUANT_SKIP_DIRS = SKIP_DIR_NAMES | {".locks"}
_FREEZE_SKIP_DIRS = _QUANT_SKIP_DIRS | {"blocks"}
HF_FREEZE_SKIP_BYTES = 50 * 1024 * 1024
HF_FREEZE_KINDS = frozenset({"quotes", "trades", "1s"})
_EXPORT_CLEAR_TABLES = (
    "edit_journal",
    "quant_changes",
    "child_changes",
    "quant_trigger_epochs",
    "quant_trigger_facts",
)
_INSTRUMENT_ID_RE = re.compile(r"^vi[12]_[A-Za-z0-9_-]+$")
_FULL_INSTRUMENT_KEYS = frozenset({"instrumentId", "venueId", "displaySymbol"})


def _current_format_version() -> int:
    from . import entry

    return int(entry.module.format_version)


def _is_large_hf_freeze_file(freeze_folder: Path, file_path: Path, info: dict[str, Any] | None) -> bool:
    """Skip single high-frequency (quotes/trades/1s) frozen blocks larger than 50 MiB during migration export."""
    if file_path.name == "info.json":
        return False
    try:
        size = file_path.stat().st_size
    except OSError:
        return False
    if size <= HF_FREEZE_SKIP_BYTES:
        return False
    if not isinstance(info, dict):
        return False
    tf = str(info.get("timeframe") or "")
    if tf in HF_FREEZE_KINDS:
        return True
    streams = info.get("streams") or {}
    if isinstance(streams, dict):
        rel_name = file_path.name
        for stream_kind, parts in streams.items():
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("file") == rel_name and (
                    stream_kind in HF_FREEZE_KINDS
                    or part.get("kind") in HF_FREEZE_KINDS
                    or part.get("timeframe") in HF_FREEZE_KINDS
                ):
                    return True
    return False


def _read_freeze_info(freeze_folder: Path) -> dict[str, Any] | None:
    info_path = freeze_folder / "info.json"
    if not info_path.is_file() or is_symlink_or_junction(info_path):
        return None
    try:
        parsed = json.loads(info_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def _freeze_payload_bytes(freeze_dir: Path) -> int:
    """Regular-file bytes in ``data-freeze/`` excluding ``freeze.sqlite3*``, ``.locks/``, ``blocks/``, and >50 MiB HF blocks."""
    if not freeze_dir.is_dir() or is_symlink_or_junction(freeze_dir):
        return 0
    total = 0
    for child in freeze_dir.iterdir():
        if is_symlink_or_junction(child):
            continue
        if child.is_dir():
            if child.name in _FREEZE_SKIP_DIRS:
                continue
            info = _read_freeze_info(child) if child.name.startswith("frz_") else None
            for sub in child.rglob("*"):
                if is_symlink_or_junction(sub) or not sub.is_file():
                    continue
                if info is not None and _is_large_hf_freeze_file(child, sub, info):
                    continue
                with contextlib.suppress(OSError):
                    total += sub.stat().st_size
        elif child.is_file():
            if child.name == "freeze.sqlite3" or is_sqlite_sidecar(child.name):
                continue
            with contextlib.suppress(OSError):
                total += child.stat().st_size
    return total


def _estimate_quant_sizes(data_dir: Path, user_dir: Path) -> tuple[int, int]:
    base_bytes = (
        sqlite_estimated_export_bytes(data_dir / "work-records.sqlite3")
        + int(safe_tree_size(data_dir / "objects") * 0.45)
        + int(safe_tree_size(user_dir / "common") * 0.45)
    )
    lib_dir = data_dir / "library"
    lib_db = lib_dir / "library.sqlite3"
    lib_values_bytes = safe_tree_size(lib_dir / "values", skip_dirs=_QUANT_SKIP_DIRS)
    freeze_dir = data_dir / "data-freeze"
    freeze_db = freeze_dir / "freeze.sqlite3"
    freeze_payload_bytes = _freeze_payload_bytes(freeze_dir)
    has_snapshots = (
        lib_values_bytes > 0
        or freeze_payload_bytes > 0
        or sqlite_has_rows(lib_db, ("versions", "items"))
        or sqlite_has_rows(freeze_db, ("freezes", "extras"))
    )
    if has_snapshots:
        extra_bytes = (
            sqlite_estimated_export_bytes(lib_db)
            + lib_values_bytes
            + sqlite_estimated_export_bytes(freeze_db)
            + freeze_payload_bytes
        )
    else:
        extra_bytes = 0
    return base_bytes, extra_bytes


def _sanitize_exported_work_records(dst_db: Path, exported_runs_dir: Path | None = None) -> None:
    """Drop local-machine journals, undo history, triggers, Developer bindings, and unexported qrun records."""
    def _clean(conn: sqlite3.Connection, tables: set[str]) -> None:
        if "records" not in tables:
            return
        run_ids = [row[0] for row in conn.execute("SELECT id FROM records WHERE kind = 'qrun'").fetchall()]
        stale_runs = [
            (rid,)
            for rid in run_ids
            if exported_runs_dir is None or not (exported_runs_dir / rid).is_dir()
        ]
        if stale_runs:
            conn.executemany("DELETE FROM records WHERE kind = 'qrun' AND id = ?", stale_runs)
        updates: list[tuple[str, str]] = []
        for obj_id, raw in conn.execute("SELECT id, content FROM records WHERE kind = 'qobject'").fetchall():
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict):
                dirty = False
                if record.get("developer") is not None:
                    record["developer"] = None
                    dirty = True
                if record.get("kind") == "allocation":
                    pool = ((record.get("settings") or {}).get("params") or {}).get("pool")
                    if isinstance(pool, list):
                        for row in pool:
                            if isinstance(row, dict) and row.get("resolvedRunId") and (
                                exported_runs_dir is None or not (exported_runs_dir / str(row["resolvedRunId"])).is_dir()
                            ):
                                row.pop("resolvedRunId", None)
                                dirty = True
                if dirty:
                    updates.append((_encoded_record(record), obj_id))
        if updates:
            conn.executemany("UPDATE records SET content=? WHERE kind='qobject' AND id=?", updates)

    sanitize_exported_sqlite(dst_db, _clean, clear_tables=_EXPORT_CLEAR_TABLES)


def _sanitize_exported_library(dst_db: Path) -> None:
    """Release run-scoped and transient edit refs whose backing state is not exported so migrated snapshots remain deletable."""
    def _clean(conn: sqlite3.Connection, tables: set[str]) -> None:
        if "refs" in tables:
            conn.execute("DELETE FROM refs WHERE owner_kind IN ('run', 'run_pending', 'edit')")

    sanitize_exported_sqlite(dst_db, _clean)


def _sanitize_exported_freeze(dst_db: Path) -> None:
    """Release run-scoped freeze refs whose run directories are not exported."""
    def _clean(conn: sqlite3.Connection, tables: set[str]) -> None:
        if "freeze_refs" in tables:
            conn.execute("DELETE FROM freeze_refs WHERE owner_kind IN ('run', 'run_pending')")

    sanitize_exported_sqlite(dst_db, _clean)


def _copy_freeze_dir_skipping_large_hf(src_root: Path, dst_root: Path) -> list[dict[str, Any]]:
    """Copy ``data-freeze/`` preserving SQLite backup, metadata, and small bar freezes while skipping >50 MiB HF blocks."""
    import shutil

    skipped: list[dict[str, Any]] = []
    if not src_root.is_dir() or is_symlink_or_junction(src_root):
        return skipped
    dst_root.mkdir(parents=True, exist_ok=True)
    backup_sqlite(src_root / "freeze.sqlite3", dst_root / "freeze.sqlite3")
    for child in sorted(src_root.iterdir()):
        if is_symlink_or_junction(child):
            continue
        if child.is_file():
            if child.name == "freeze.sqlite3" or is_sqlite_sidecar(child.name):
                continue
            shutil.copy2(child, dst_root / child.name)
        elif child.is_dir():
            if child.name in _FREEZE_SKIP_DIRS:
                continue
            info = _read_freeze_info(child) if child.name.startswith("frz_") else None
            dst_child = dst_root / child.name
            dst_child.mkdir(parents=True, exist_ok=True)
            omitted_files: list[str] = []
            omitted_bytes = 0
            for item in sorted(child.rglob("*")):
                if is_symlink_or_junction(item):
                    continue
                rel = item.relative_to(child)
                target = dst_child / rel
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if info is not None and _is_large_hf_freeze_file(child, item, info):
                    omitted_files.append(rel.as_posix())
                    with contextlib.suppress(OSError):
                        omitted_bytes += item.stat().st_size
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
            if omitted_files:
                skipped.append({
                    "freezeId": child.name,
                    "timeframe": info.get("timeframe") if info else None,
                    "start": info.get("start") if info else None,
                    "end": info.get("end") if info else None,
                    "omittedFiles": len(omitted_files),
                    "omittedBytes": omitted_bytes,
                })
    return skipped


def _export_quant_files(
    data_dir: Path,
    user_dir: Path,
    dest_dir: Path,
    include_library: bool,
) -> list[dict[str, Any]]:
    dst_db = dest_dir / "data" / "work-records.sqlite3"
    if backup_sqlite(data_dir / "work-records.sqlite3", dst_db):
        _sanitize_exported_work_records(dst_db, dest_dir / "data" / "runs")
    copy_safe_tree(data_dir / "objects", dest_dir / "data" / "objects")
    copy_safe_tree(user_dir / "common", dest_dir / "user" / "common")
    skipped_hf: list[dict[str, Any]] = []
    if include_library:
        copy_tree_with_sqlite_backup(data_dir / "library", dest_dir / "data" / "library", skip_dirs=_QUANT_SKIP_DIRS)
        _sanitize_exported_library(dest_dir / "data" / "library" / "library.sqlite3")
        skipped_hf = _copy_freeze_dir_skipping_large_hf(data_dir / "data-freeze", dest_dir / "data" / "data-freeze")
        _sanitize_exported_freeze(dest_dir / "data" / "data-freeze" / "freeze.sqlite3")
    return skipped_hf


async def inspect_export(ctx) -> ExportInspect:
    dirs = await ctx.platform.storage()
    base_bytes, extra_bytes = await asyncio.to_thread(
        _estimate_quant_sizes, Path(dirs["dataDir"]), Path(dirs["userDir"])
    )
    extras = (
        [
            MigrationExtra(
                id="library_snapshots",
                title=t("Snapshot library and frozen data"),
                description=t("Published signal and strategy snapshots together with their frozen market datasets."),
                estimatedBytes=extra_bytes,
                defaultSelected=False,
            )
        ]
        if extra_bytes > 0
        else []
    )
    return ExportInspect(
        summary=t("Research objects, scripts, notebooks, research lists, and common code"),
        estimatedBytes=base_bytes,
        extras=extras,
        formatVersion=_current_format_version(),
    )


async def export_bundle(ctx, dest_dir: Path, selected_extras: list[str]) -> ExportBundleMeta:
    dirs = await ctx.platform.storage()
    include_library = "library_snapshots" in selected_extras
    skipped_hf = await asyncio.to_thread(
        _export_quant_files, Path(dirs["dataDir"]), Path(dirs["userDir"]), dest_dir, include_library
    )
    meta: dict[str, Any] = {}
    if skipped_hf:
        meta["skippedHighFreqFreezes"] = skipped_hf
    return ExportBundleMeta(
        formatVersion=_current_format_version(),
        summary=t("Research objects, scripts, notebooks, research lists, and common code"),
        includedExtras=["library_snapshots"] if include_library else [],
        metadata=meta,
    )


async def inspect_import(ctx, src_dir: Path, meta: dict[str, Any]) -> ImportInspect:
    return inspect_import_version(
        meta,
        _current_format_version(),
        default_summary=t("Research objects, scripts, notebooks, research lists, and common code"),
    )


# ── Path prefix remapping ────────────────────────────────────────────────────

_build_path_replacements = build_path_replacements
_rewrite_path_string = rewrite_path_string
_rewrite_paths_recursive = rewrite_paths_recursive


def _is_existing_file(raw_path: str) -> bool:
    if not raw_path or not raw_path.strip():
        return False
    try:
        return Path(raw_path).is_file()
    except OSError:
        return False


def _rewrite_vscode_settings(path: Path, replacements: list[tuple[str, Path]]) -> bool:
    if not path.is_file() or is_symlink_or_junction(path):
        return False
    parsed = jsonc(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        return False
    orig_interp = parsed.get("python.defaultInterpreterPath")
    rewritten, changed = rewrite_paths_recursive(parsed, replacements)

    # Repair dead old-machine .venv or un-exported python-environments/ interpreters to host .venv.
    cur_interp = rewritten.get("python.defaultInterpreterPath")
    if isinstance(cur_interp, str) and cur_interp.strip():
        was_prefix_rewritten = cur_interp != orig_interp
        in_unexported_env = "/python-environments/" in normalize_path_slash(cur_interp).casefold()
        if (not was_prefix_rewritten or in_unexported_env) and not _is_existing_file(cur_interp):
            host_interp = host_environment_info()["interpreterPath"]
            if cur_interp != host_interp:
                rewritten = {**rewritten, "python.defaultInterpreterPath": host_interp}
                changed = True

    if changed:
        write_text_atomic(path, json.dumps(rewritten, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


def _rewrite_library_paths(lib_db_path: Path, data_dir: Path, replacements: list[tuple[str, Path]]) -> int:
    if not lib_db_path.is_file():
        return 0
    resolved_data = data_dir.resolve()
    conn = sqlite3.connect(str(lib_db_path), timeout=30.0)
    try:
        if "versions" not in sqlite_tables(conn):
            return 0
        updates: list[tuple[str, str, str]] = []
        for version_id, values_path, meta_raw in conn.execute("SELECT id, values_path, meta FROM versions").fetchall():
            new_vpath = rewrite_path_string(values_path or "", replacements)
            fallback = (resolved_data / "library" / "values" / version_id / "values.parquet").resolve()
            if fallback.is_file():
                use_fallback = not new_vpath
                if not use_fallback:
                    try:
                        cand = Path(new_vpath)
                        use_fallback = not cand.is_file() or not cand.resolve().is_relative_to(resolved_data)
                    except OSError:
                        use_fallback = True
                if use_fallback:
                    new_vpath = str(fallback)
            new_meta_raw = meta_raw
            if meta_raw:
                with contextlib.suppress(ValueError):
                    meta = json.loads(meta_raw)
                    if isinstance(meta, dict):
                        rewritten_meta, meta_changed = rewrite_paths_recursive(meta, replacements)
                        if meta_changed:
                            new_meta_raw = json.dumps(rewritten_meta, ensure_ascii=False, sort_keys=True)
            if new_vpath != values_path or new_meta_raw != meta_raw:
                updates.append((new_vpath, new_meta_raw, version_id))
        if updates:
            with conn:
                conn.executemany("UPDATE versions SET values_path=?, meta=? WHERE id=?", updates)
        return len(updates)
    finally:
        conn.close()


# ── Instrument ID (vi2_*) redirect remapping ─────────────────────────────────

def _collect_instrument_ids(node: Any, out: set[str]) -> None:
    if isinstance(node, str):
        if _INSTRUMENT_ID_RE.match(node):
            out.add(node)
    elif isinstance(node, list):
        for item in node:
            _collect_instrument_ids(item, out)
    elif isinstance(node, dict):
        iid = node.get("instrumentId")
        if isinstance(iid, str) and iid:
            out.add(iid)
        for k, v in node.items():
            if isinstance(k, str) and _INSTRUMENT_ID_RE.match(k):
                out.add(k)
            _collect_instrument_ids(v, out)


def _rewrite_instrument_ids(
    node: Any,
    moved: dict[str, str],
    records: dict[str, dict[str, Any]],
) -> tuple[Any, bool]:
    if isinstance(node, str):
        return (moved[node], True) if node in moved else (node, False)
    if isinstance(node, list):
        changed = False
        out_list = []
        for item in node:
            new_item, item_changed = _rewrite_instrument_ids(item, moved, records)
            out_list.append(new_item)
            changed = changed or item_changed
        return (out_list, True) if changed else (node, False)
    if isinstance(node, dict):
        iid = node.get("instrumentId")
        if isinstance(iid, str) and iid in moved and _FULL_INSTRUMENT_KEYS <= node.keys():
            return dict(records[moved[iid]]), True
        changed = False
        out_dict: dict[str, Any] = {}
        for k, v in node.items():
            new_k = moved[k] if isinstance(k, str) and k in moved else k
            new_v, v_changed = _rewrite_instrument_ids(v, moved, records)
            changed = changed or (new_k != k) or v_changed
            out_dict[new_k] = new_v
        return (out_dict, True) if changed else (node, False)
    return node, False


def _dedupe_member_list(members: list[Any]) -> list[Any]:
    seen: set[str] = set()
    out: list[Any] = []
    for item in members:
        key: str | None = None
        if isinstance(item, str):
            key = item
        elif isinstance(item, dict):
            if isinstance(item.get("instrumentId"), str):
                key = item["instrumentId"]
            elif isinstance(item.get("instrument"), dict) and isinstance(item["instrument"].get("instrumentId"), str):
                key = item["instrument"]["instrumentId"]
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(item)
    return out


async def _fetch_market_redirects(ctx, ids: list[str]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    moved: dict[str, str] = {}
    records: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 500):
        query: dict[str, Any] = {"symbols": ids[start:start + 500], "limit": 500}
        while True:
            page = await ctx.call("market.instruments.get", query)
            for item in page.get("items") or ():
                if item.get("status") != "redirect":
                    continue
                inst = item.get("instrument")
                new_id = inst.get("instrumentId") if isinstance(inst, dict) else None
                prev_id = item.get("previousId") or item.get("symbol")
                if isinstance(prev_id, str) and isinstance(new_id, str) and prev_id and new_id and prev_id != new_id:
                    moved[prev_id] = new_id
                    records[new_id] = inst
            next_cursor = page.get("nextCursor")
            if next_cursor is None:
                break
            query["cursor"] = next_cursor
    return moved, records


def _encoded_record(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _rewrite_work_records_paths(
    conn: sqlite3.Connection,
    data_dir: Path,
    replacements: list[tuple[str, Path]],
) -> set[str]:
    """Rewrite old machine paths in ``work-records.sqlite3`` and return all referenced instrument IDs."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "records" not in tables:
        return set()
    resolved_data_dir = data_dir.resolve()
    updates: list[tuple[str, str, str]] = []
    instrument_ids: set[str] = set()

    for kind, obj_id, raw in conn.execute("SELECT kind, id, content FROM records").fetchall():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        rewritten, changed = _rewrite_paths_recursive(record, replacements)
        if kind == "qobject":
            expected_dir = (resolved_data_dir / "objects" / obj_id).resolve()
            cur_dir = rewritten.get("directory")
            if expected_dir.is_dir():
                needs_fallback = not isinstance(cur_dir, str) or not cur_dir
                if not needs_fallback:
                    try:
                        cur_path = Path(cur_dir)
                        needs_fallback = not cur_path.is_dir() or not cur_path.resolve().is_relative_to(resolved_data_dir)
                    except OSError:
                        needs_fallback = True
                if needs_fallback:
                    rewritten = {**rewritten, "directory": str(expected_dir)}
                    changed = True
            if rewritten.get("developer") is not None:
                rewritten = {**rewritten, "developer": None}
                changed = True
            if isinstance(rewritten.get("settings"), dict):
                _collect_instrument_ids(rewritten["settings"], instrument_ids)
        elif kind == "qlist" and isinstance(rewritten.get("members"), list):
            _collect_instrument_ids(rewritten["members"], instrument_ids)
        if changed:
            updates.append((_encoded_record(rewritten), kind, obj_id))

    if updates:
        with conn:
            conn.executemany("UPDATE records SET content=? WHERE kind=? AND id=?", updates)
    return instrument_ids


def _apply_work_records_redirects(
    conn: sqlite3.Connection,
    moved: dict[str, str],
    records_map: dict[str, dict[str, Any]],
) -> int:
    updates: list[tuple[str, str, str]] = []
    for kind, obj_id, raw in conn.execute(
        "SELECT kind, id, content FROM records WHERE kind IN ('qlist', 'qobject')"
    ).fetchall():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        changed = False
        if kind == "qlist" and isinstance(record.get("members"), list):
            new_members, members_changed = _rewrite_instrument_ids(record["members"], moved, records_map)
            if members_changed:
                record = {**record, "members": _dedupe_member_list(new_members)}
                changed = True
        elif kind == "qobject" and isinstance(record.get("settings"), dict):
            new_settings, settings_changed = _rewrite_instrument_ids(record["settings"], moved, records_map)
            if settings_changed:
                record = {**record, "settings": new_settings}
                changed = True
        if changed:
            updates.append((_encoded_record(record), kind, obj_id))
    if updates:
        with conn:
            conn.executemany("UPDATE records SET content=? WHERE kind=? AND id=?", updates)
    return len(updates)


def _missing_extra_packages(data_dir: Path, user_dir: Path) -> list[str]:
    """Return requirements declared in ``user/common/requirements.txt`` that are not installed on the target machine."""
    req_path = user_dir / "common" / "requirements.txt"
    if not req_path.is_file() or is_symlink_or_junction(req_path):
        return []
    try:
        requested = [spec for spec in requested_names(req_path.read_text(encoding="utf-8", errors="replace")) if not spec.startswith("-")]
    except OSError:
        return []
    if not requested:
        return []

    installed: set[str] = set()
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name")
        if name:
            installed.add(normalized(name))

    state_path = data_dir / "packages" / "state.json"
    if state_path.is_file() and not is_symlink_or_junction(state_path):
        with contextlib.suppress(OSError, ValueError):
            state = json.loads(state_path.read_text(encoding="utf-8"))
            overlay = state.get("overlay") if isinstance(state, dict) else None
            if (
                isinstance(overlay, dict)
                and isinstance(overlay.get("interpreterPath"), str)
                and _is_existing_file(overlay["interpreterPath"])
            ):
                for spec in overlay.get("packages") or ():
                    if isinstance(spec, str) and spec.strip():
                        installed.add(requirement_key(spec))

    return [spec for spec in requested if requirement_key(spec) not in installed]


def _detect_skipped_hf_freezes(data_dir: Path, context: PostImportContext) -> list[dict[str, Any]]:
    mod_meta = getattr(context, "moduleMetadata", None) or {}
    skipped_hf = list(mod_meta.get("skippedHighFreqFreezes") or [])
    if skipped_hf:
        return skipped_hf
    freeze_root = data_dir / "data-freeze"
    if not freeze_root.is_dir():
        return []
    for child in sorted(freeze_root.iterdir()):
        if not child.is_dir() or not child.name.startswith("frz_"):
            continue
        info = _read_freeze_info(child)
        if not info or info.get("schemaVersion") != 3:
            continue
        missing_hf = sum(
            1
            for stream_kind, parts in (info.get("streams") or {}).items()
            if isinstance(parts, list)
            for part in parts
            if isinstance(part, dict)
            and (stream_kind in HF_FREEZE_KINDS or part.get("timeframe") in HF_FREEZE_KINDS)
            and part.get("file")
            and not (child / part["file"]).is_file()
        )
        if missing_hf:
            skipped_hf.append({"freezeId": child.name, "omittedFiles": missing_hf})
    return skipped_hf


async def _rewrite_all_vscode_settings(
    data_dir: Path, user_dir: Path, replacements: list[tuple[str, str]], warnings: list[str]
) -> None:
    targets = [user_dir / "common" / ".vscode" / "settings.json"]
    objects_dir = data_dir / "objects"
    if objects_dir.is_dir():
        for child in sorted(objects_dir.iterdir()):
            if child.is_dir() and not is_symlink_or_junction(child):
                candidate = child / ".vscode" / "settings.json"
                if candidate.is_file():
                    targets.append(candidate)
    for settings_path in targets:
        try:
            await asyncio.to_thread(_rewrite_vscode_settings, settings_path, replacements)
        except (OSError, ValueError) as exc:
            LOG.warning("Could not rewrite VS Code settings at %s: %s", settings_path, exc)
            warnings.append(
                t("Could not update path references in {path}: {reason}", path=str(settings_path), reason=str(exc))
            )


async def _rewrite_work_records_on_import(
    ctx, data_dir: Path, replacements: list[tuple[str, str]], warnings: list[str]
) -> None:
    records_db = data_dir / "work-records.sqlite3"
    if not records_db.is_file():
        return
    live_records = None
    with contextlib.suppress(ImportError):
        from . import entry

        candidate = entry.state.get("records")
        if candidate is not None and (candidate.root / "work-records.sqlite3").resolve() == records_db.resolve():
            live_records = candidate
    conn = live_records.db if live_records is not None else sqlite3.connect(str(records_db), timeout=30.0)
    try:
        instrument_ids = _rewrite_work_records_paths(conn, data_dir, replacements)
        if instrument_ids:
            try:
                moved, records_map = await _fetch_market_redirects(ctx, sorted(instrument_ids))
            except ContractError as exc:
                LOG.warning("Quant post_import could not resolve redirected instruments: %s", exc.message)
                warnings.append(
                    t("Could not refresh instrument IDs from Market during import: {reason}", reason=exc.message)
                )
            else:
                if moved:
                    _apply_work_records_redirects(conn, moved, records_map)
    finally:
        if live_records is None:
            conn.close()


async def post_import(ctx, context: PostImportContext) -> PostImportReportPart:
    dirs = await ctx.platform.storage()
    data_dir, user_dir = Path(dirs["dataDir"]), Path(dirs["userDir"])
    replacements = _build_path_replacements(context, data_dir, user_dir)
    warnings: list[str] = []

    missing_packages = await asyncio.to_thread(_missing_extra_packages, data_dir, user_dir)
    if missing_packages:
        preview = ", ".join(missing_packages[:8])
        if len(missing_packages) > 8:
            preview = f"{preview} (+{len(missing_packages) - 8})"
        warnings.append(
            t(
                "Extra Python packages in requirements.txt are not installed on this computer ({packages}). "
                "Reinstall them in Quant › Extra packages before running code that depends on them.",
                packages=preview,
            )
        )

    skipped_hf = _detect_skipped_hf_freezes(data_dir, context)
    if skipped_hf:
        warnings.append(
            t(
                "{count} high-frequency frozen dataset(s) (quotes/trades/1s over 50 MiB) were skipped during migration export. "
                "Strategy settings and metadata were preserved; re-fetch market data with one click before re-running.",
                count=len(skipped_hf),
            )
        )

    await _rewrite_all_vscode_settings(data_dir, user_dir, replacements, warnings)
    lib_db = data_dir / "library" / "library.sqlite3"
    if lib_db.is_file():
        await asyncio.to_thread(_rewrite_library_paths, lib_db, data_dir, replacements)
    await _rewrite_work_records_on_import(ctx, data_dir, replacements, warnings)
    return PostImportReportPart(warnings=warnings)
