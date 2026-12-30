"""Declarative configuration migration hooks for the Market module.

Exports lightweight user configuration (watchlists, saved screens & screen scripts,
board preferences, non-secret source preferences, and listing identity records)
without exporting API keys or local market data caches. On import, aligns cross-machine
``vi2_*`` instrument IDs via single-transaction ``accept_records_bulk`` + ``merged_into``
aliases so existing local ``series/`` caches stay intact and Chart/Quant lookups
transparently redirect, remaps ``workspace.sqlite`` references, and reports enabled
sources missing credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from talyx_sdk import upgrade
from talyx_sdk.atomic import write_json_atomic
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    ExportBundleMeta,
    ExportInspect,
    ImportInspect,
    MissingSecretItem,
    PostImportContext,
    PostImportReportPart,
    UnboundPathItem,
    backup_sqlite,
    copy_safe_tree,
    inspect_import_version,
    is_symlink_or_junction,
    open_sqlite_ro,
    safe_tree_size,
    sanitize_exported_sqlite,
    sqlite_estimated_export_bytes,
    sqlite_tables,
)

from .display import place_name
from .source_settings import FILE as SOURCE_SETTINGS_FILE

log = logging.getLogger("talyx.market.migration")

WORKSPACE_DB_FILE = "workspace.sqlite"
IDENTITY_DB_FILE = "identity.sqlite"
EXPORTED_IDENTITIES_FILE = "exported-identities.json"
SETTINGS_TARGET_SOURCES = "market.sources"
_MAX_INDIVIDUAL_MISSING_WARNINGS = 10

REPLACE_PATHS: tuple[str, ...] = (
    f"data/{WORKSPACE_DB_FILE}",
    f"data/{SOURCE_SETTINGS_FILE}",
    f"data/{EXPORTED_IDENTITIES_FILE}",
    "user/screens",
)

PRESERVE_PATHS: tuple[str, ...] = (
    f"data/{IDENTITY_DB_FILE}",
    "data/series",
    "data/recordings",
    "data/research",
    "data/merged",
    "data/intel.sqlite",
    "data/mt5-cache",
    "data/imports",
    "data/actions",
    "data/jobs",
)


def _source_descriptors(running=None) -> dict[str, dict[str, Any]]:
    """Map every official and running extension ``sourceId`` to its descriptor."""
    out: dict[str, dict[str, Any]] = {}
    manifest_path = Path(__file__).resolve().parent.parent / "talyx.module.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in (manifest.get("provides") or {}).get("market.data_source") or ():
            descriptor = item.get("descriptor") or {}
            for source_id in descriptor.get("sourceIds") or ():
                out[str(source_id)] = descriptor
    if running is not None:
        for sid, entry in running.registry.entries.items():
            out.setdefault(sid, entry.descriptor)
    return out


def _secret_field_names(descriptor: dict[str, Any], *, required_only: bool = False) -> list[str]:
    return [
        spec["name"]
        for spec in (descriptor.get("settings") or ())
        if spec.get("secret")
        and (not required_only or spec.get("required"))
        and isinstance(spec.get("name"), str)
        and spec["name"]
    ]


def _source_display_name(source_id: str, desc: dict[str, Any], running=None) -> str:
    if len(desc.get("sourceIds") or ()) > 1:
        if running is not None:
            ref = running.source_ref(source_id)
            if ref and ref.get("name"):
                return str(ref["name"])
        return place_name(source_id)
    return str(desc.get("name") or source_id)


def _read_workspace_counts(workspace_db: Path) -> tuple[int, int]:
    if not workspace_db.is_file() or is_symlink_or_junction(workspace_db):
        return 0, 0
    try:
        with closing(open_sqlite_ro(workspace_db)) as conn:
            tables = sqlite_tables(conn)
            watchlists = int(conn.execute("SELECT COUNT(*) FROM watchlists").fetchone()[0]) if "watchlists" in tables else 0
            screens = int(conn.execute("SELECT COUNT(*) FROM screens").fetchone()[0]) if "screens" in tables else 0
            return watchlists, screens
    except sqlite3.Error:
        return 0, 0


def _estimate_exported_identities_bytes(identity_db: Path) -> int:
    if not identity_db.is_file() or is_symlink_or_junction(identity_db):
        return 0
    try:
        with closing(open_sqlite_ro(identity_db)) as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(record AS BLOB))), 0), COUNT(*) "
                "FROM instruments WHERE merged_into IS NULL AND kind = 'listing'"
            ).fetchone()
            if row is None or not int(row[1] or 0):
                return 0
            raw_bytes = int(row[0] or 0) + int(row[1] or 0) * 2 + 64
            # exported-identities.json is highly repetitive JSON that DEFLATE-compresses to ~9% in the .zip archive.
            return max(1024, int(raw_bytes * 0.09))
    except sqlite3.Error:
        return 0


def _collect_workspace_instruments(workspace_db: Path) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Return ``(referenced_ids, embedded_records)`` found in ``workspace.sqlite``."""
    ids: set[str] = set()
    embedded: dict[str, dict[str, Any]] = {}
    if not workspace_db.is_file() or is_symlink_or_junction(workspace_db):
        return ids, embedded

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            iid = node.get("instrumentId")
            if isinstance(iid, str) and iid.startswith(("vi1_", "vi2_")):
                ids.add(iid)
                if "identityVersion" in node and "venueId" in node and "symbol" in node:
                    embedded.setdefault(iid, node)
            for k, v in node.items():
                if isinstance(k, str) and k.startswith(("vi1_", "vi2_")):
                    ids.add(k)
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str) and node.startswith(("vi1_", "vi2_")):
            ids.add(node)

    try:
        with closing(open_sqlite_ro(workspace_db)) as conn:
            tables = sqlite_tables(conn)
            for table, col in (("watchlists", "sections"), ("screens", "record"), ("meta", "value")):
                if table not in tables:
                    continue
                for (raw,) in conn.execute(f"SELECT {col} FROM {table}"):
                    if isinstance(raw, str) and raw.startswith(("{", "[")):
                        with contextlib.suppress(ValueError):
                            walk(json.loads(raw))
    except sqlite3.Error:
        return ids, embedded
    return ids, embedded


def _export_identities_payload(identity_db: Path, workspace_db: Path) -> dict[str, Any]:
    """Export non-merged ``vi2_*`` listings (active & delisted), workspace-referenced records, and ``merged_into`` aliases.

    Deterministic ``vi1_*`` venue contracts are NOT bulk-dumped: every machine hashes them identically,
    avoiding tens of thousands of redundant crypto records in the lightweight archive.
    """
    referenced_ids, embedded_records = _collect_workspace_instruments(workspace_db)
    records_by_id: dict[str, dict[str, Any]] = {}
    aliases: dict[str, str] = {}

    if identity_db.is_file() and not is_symlink_or_junction(identity_db):
        with closing(open_sqlite_ro(identity_db, timeout=30.0)) as conn:
            if "instruments" in sqlite_tables(conn):
                # 1. All non-merged vi2_* listings (active and delisted) so Chart/Quant/Market refs all align.
                for iid, raw in conn.execute(
                    "SELECT id, record FROM instruments WHERE merged_into IS NULL AND kind = 'listing' ORDER BY id"
                ):
                    try:
                        parsed = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("instrumentId"):
                        records_by_id[str(iid)] = parsed

                # 2. All merged_into chains so historical aliases on the source machine redirect.
                merged_map = {
                    str(iid): str(target)
                    for iid, target in conn.execute(
                        "SELECT id, merged_into FROM instruments WHERE merged_into IS NOT NULL ORDER BY id"
                    )
                }
                for old_id in merged_map:
                    cur = old_id
                    seen: set[str] = {cur}
                    while cur in merged_map and merged_map[cur] not in seen:
                        cur = merged_map[cur]
                        seen.add(cur)
                    if cur != old_id:
                        aliases[old_id] = cur

                # 3. Any workspace-referenced or alias-target records not already included (e.g. referenced vi1_*).
                extra_needed = sorted((referenced_ids | set(aliases.values())) - set(records_by_id))
                for start in range(0, len(extra_needed), 500):
                    chunk = extra_needed[start : start + 500]
                    qs = ",".join("?" for _ in chunk)
                    for iid, raw in conn.execute(
                        f"SELECT id, record FROM instruments WHERE merged_into IS NULL AND id IN ({qs})",
                        chunk,
                    ):
                        try:
                            parsed = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(parsed, dict) and parsed.get("instrumentId"):
                            records_by_id[str(iid)] = parsed

    for iid, rec in sorted(embedded_records.items()):
        if iid not in records_by_id and iid not in aliases:
            records_by_id[iid] = rec

    return {
        "version": 1,
        "records": [records_by_id[key] for key in sorted(records_by_id)],
        "aliases": aliases,
    }


def _sanitize_exported_source_settings(dst_db: Path) -> None:
    """Ensure exported ``source-settings.sqlite3`` holds zero secrets or stale machine state."""
    declared_secrets = {
        sid: set(_secret_field_names(desc))
        for sid, desc in _source_descriptors().items()
    }

    def _clean(conn: sqlite3.Connection, tables: set[str]) -> None:
        if "sources" not in tables:
            return
        updates: list[tuple[str, str]] = []
        for source_id, raw in conn.execute("SELECT id, settings FROM sources").fetchall():
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            cleaned = dict(data)
            cleaned.pop("rejected", None)
            settings = cleaned.get("settings")
            if isinstance(settings, dict):
                secret_names = declared_secrets.get(str(source_id), set())
                cleaned["settings"] = {k: v for k, v in settings.items() if k not in secret_names}
            network = cleaned.get("network")
            if isinstance(network, dict) and "password" in network:
                cleaned["network"] = {k: v for k, v in network.items() if k != "password"}
            updates.append((json.dumps(cleaned), str(source_id)))
        conn.executemany("UPDATE sources SET settings = ? WHERE id = ?", updates)

    sanitize_exported_sqlite(dst_db, _clean, clear_tables=("changes",), sequence_tables=())


def _sanitize_exported_workspace_db(dst_db: Path) -> None:
    """Drop local-machine AI undo call history from exported ``workspace.sqlite``."""
    sanitize_exported_sqlite(dst_db, clear_tables=("workspace_changes",), sequence_tables=())


def _clear_cross_platform_mt5_terminal_path(data_dir: Path, running=None) -> str | None:
    """Clear an OS-incompatible ``mt5.terminalPath`` in ``source-settings.sqlite3`` after cross-platform import."""
    db_path = data_dir / SOURCE_SETTINGS_FILE
    if not db_path.is_file() or is_symlink_or_junction(db_path):
        return None
    cleared_path: str | None = None
    try:
        with closing(sqlite3.connect(str(db_path), timeout=30.0)) as conn:
            if "sources" not in sqlite_tables(conn):
                return None
            row = conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()
            if row is None:
                return None
            parsed = json.loads(row[0])
            if not isinstance(parsed, dict):
                return None
            settings = parsed.get("settings")
            if not isinstance(settings, dict):
                return None
            raw_path = settings.get("terminalPath")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return None
            cleared_path = raw_path.strip()
            updated_settings = {k: v for k, v in settings.items() if k != "terminalPath"}
            updated_record = {**parsed, "settings": updated_settings}
            with conn:
                conn.execute(
                    "UPDATE sources SET settings = ? WHERE id = 'mt5'",
                    (json.dumps(updated_record),),
                )
    except (sqlite3.Error, ValueError):
        return None

    if cleared_path is not None and running is not None:
        saved = running.registry.preferences.saved.get("mt5")
        if isinstance(saved, dict) and isinstance(saved.get("settings"), dict):
            saved["settings"] = {k: v for k, v in saved["settings"].items() if k != "terminalPath"}
        mt5_entry = running.registry.entries.get("mt5")
        if mt5_entry is not None:
            mt5_entry.source.settings.pop("terminalPath", None)
            state = getattr(mt5_entry.source, "_state", None)
            if isinstance(state, dict) and state.get("terminalPath") == cleared_path:
                state.pop("terminalPath", None)
    return cleared_path


def _read_source_settings_rows(db_path: Path) -> dict[str, dict[str, Any]]:
    if not db_path.is_file() or is_symlink_or_junction(db_path):
        return {}
    try:
        with closing(open_sqlite_ro(db_path)) as conn:
            if "sources" not in sqlite_tables(conn):
                return {}
            out: dict[str, dict[str, Any]] = {}
            for source_id, raw in conn.execute("SELECT id, settings FROM sources"):
                with contextlib.suppress(ValueError):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        out[str(source_id)] = parsed
            return out
    except sqlite3.Error:
        return {}


async def _storage_dirs(ctx) -> tuple[Path, Path]:
    directories = await ctx.platform.storage()
    data_dir = Path(directories["dataDir"])
    raw_user = directories.get("userDir")
    return data_dir, Path(raw_user) if raw_user else (data_dir / "user")


def _live_market(data_dir: Path):
    from . import entry

    running = entry.market
    if running is not None:
        with contextlib.suppress(OSError):
            if Path(running.root).resolve() == data_dir.resolve():
                return running
    return None


def _current_format_version() -> int:
    from . import entry

    return int(entry.module.format_version)


def _read_staged_format_version(src_dir: Path) -> int:
    fmt_path = src_dir / "data" / upgrade.FILE
    if fmt_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(fmt_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("version"), int):
                return int(raw["version"])
    return upgrade.FIRST


def _summary_text(watchlists: int, screens: int) -> str:
    return t(
        "Watchlists ({watchlists}), saved screens ({screens}), and source preferences",
        watchlists=watchlists,
        screens=screens,
    )


async def _source_has_secrets(ctx, source_id: str, fields: list[str], running=None, *, require_all: bool) -> bool:
    entry = running.registry.entries.get(source_id) if running is not None else None
    if entry is not None and getattr(entry.source, "module_id", None):
        return bool(getattr(entry.source, "key_configured", False))
    results = [await ctx.platform.secret_configured(f"source:{source_id}:{field}") for field in fields]
    return all(results) if require_all else any(results)


async def _collect_configured_secret_sources(
    ctx, data_dir: Path, saved_sources: dict[str, dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """Record IDs of enabled sources with secrets configured on the source machine (IDs only, never secrets)."""
    running = _live_market(data_dir)
    descriptors = _source_descriptors(running)
    configured_api: list[str] = []
    configured_proxy: list[str] = []
    for source_id in sorted(descriptors):
        saved = saved_sources.get(source_id, {})
        if saved.get("role") == "disabled" or (saved.get("role") is None and saved.get("enabled") is False):
            continue
        secret_fields = _secret_field_names(descriptors[source_id])
        if secret_fields and await _source_has_secrets(ctx, source_id, secret_fields, running, require_all=False):
            configured_api.append(source_id)
        network = saved.get("network")
        if isinstance(network, dict) and network.get("mode") == "custom":
            if await ctx.platform.secret_configured(f"source:{source_id}:proxyPassword"):
                configured_proxy.append(source_id)
    return configured_api, configured_proxy


def _align_identities_sync(
    exported_path: Path,
    instruments: Any,
) -> tuple[dict[str, str], list[str]]:
    """Align ``exported-identities.json`` against ``identity.sqlite`` in one bulk transaction."""
    if not exported_path.is_file():
        return {}, []
    unreadable_msg = t("Exported instrument identity snapshot could not be read; local instrument references may need review.")
    try:
        raw_payload = json.loads(exported_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, [unreadable_msg]

    records = raw_payload.get("records") if isinstance(raw_payload, dict) else raw_payload
    aliases = raw_payload.get("aliases") if isinstance(raw_payload, dict) else {}
    if not isinstance(records, list):
        return {}, [unreadable_msg]

    id_map, missing_items, invalid_ids = instruments.accept_records_bulk(
        records, aliases if isinstance(aliases, dict) else None
    )
    warnings: list[str] = [
        t("Skipped invalid imported instrument record {instrument_id}.", instrument_id=bad_id)
        for bad_id in invalid_ids
    ]
    for symbol, market_code in missing_items[:_MAX_INDIVIDUAL_MISSING_WARNINGS]:
        warnings.append(
            t(
                "Could not match imported instrument {symbol} ({market}) uniquely on this computer; kept its original reference.",
                symbol=symbol,
                market=market_code,
            )
        )
    if len(missing_items) > _MAX_INDIVIDUAL_MISSING_WARNINGS:
        warnings.append(
            t(
                "{count} additional imported instruments could not be matched uniquely and kept their original references.",
                count=len(missing_items) - _MAX_INDIVIDUAL_MISSING_WARNINGS,
            )
        )
    return id_map, warnings


def _resolve_target_id(old_id: str, id_map: dict[str, str], identity: Any) -> str | None:
    mapped = id_map.get(old_id)
    if mapped:
        return identity.survivor(mapped) or mapped
    if old_id.startswith("vi2_"):
        survivor = identity.survivor(old_id)
        if survivor and survivor != old_id:
            return survivor
    return None


def _remap_json_tree(node: Any, id_map: dict[str, str], identity: Any) -> tuple[Any, bool]:
    """Recursively remap ``vi2_*`` instrument references inside arbitrary JSON structures."""
    if isinstance(node, str):
        if node.startswith("vi2_"):
            target = _resolve_target_id(node, id_map, identity)
            if target and target != node:
                return target, True
        return node, False

    if isinstance(node, list):
        changed = False
        out_list = []
        for item in node:
            new_item, item_changed = _remap_json_tree(item, id_map, identity)
            out_list.append(new_item)
            changed = changed or item_changed
        return (out_list, True) if changed else (node, False)

    if isinstance(node, dict):
        iid = node.get("instrumentId")
        if (
            isinstance(iid, str)
            and iid.startswith("vi2_")
            and "identityVersion" in node
            and "venueId" in node
            and "symbol" in node
        ):
            target = _resolve_target_id(iid, id_map, identity)
            if target and target != iid:
                canonical = identity.record(target)
                return (canonical if canonical is not None else {**node, "instrumentId": target}), True
            return node, False

        changed = False
        out_dict: dict[str, Any] = {}
        for key, value in node.items():
            new_key = key
            if isinstance(key, str) and key.startswith("vi2_"):
                target_key = _resolve_target_id(key, id_map, identity)
                if target_key and target_key != key:
                    new_key = target_key
                    changed = True
            new_val, val_changed = _remap_json_tree(value, id_map, identity)
            changed = changed or val_changed
            out_dict[new_key] = new_val
        return (out_dict, True) if changed else (node, False)

    return node, False


def _dedupe_by_instrument_id(items: list[Any], *, nested: bool = False) -> tuple[list[Any], bool]:
    seen: set[str] = set()
    out: list[Any] = []
    dropped = False
    for item in items:
        inst = item.get("instrument") if (nested and isinstance(item, dict)) else item
        iid = inst.get("instrumentId") if isinstance(inst, dict) else None
        if isinstance(iid, str) and iid:
            if iid in seen:
                dropped = True
                continue
            seen.add(iid)
        out.append(item)
    return out, dropped


def _remap_workspace_store_sync(workspace_store: Any, id_map: dict[str, str], identity: Any) -> int:
    """Remap ``vi2_*`` references across watchlists, saved screens, and board metadata in ``workspace.sqlite``."""
    updated_rows = 0
    with workspace_store.transaction():
        db = workspace_store.db
        for wl_id, raw_sections in db.execute("SELECT id, sections FROM watchlists").fetchall():
            try:
                sections = json.loads(raw_sections)
            except ValueError:
                continue
            if not isinstance(sections, list):
                continue
            remapped, changed = _remap_json_tree(sections, id_map, identity)
            seen_wl: set[str] = set()
            deduped_sections: list[Any] = []
            for section in remapped:
                if isinstance(section, dict) and isinstance(section.get("members"), list):
                    members: list[Any] = []
                    for member in section["members"]:
                        inst = member.get("instrument") if isinstance(member, dict) else None
                        iid = inst.get("instrumentId") if isinstance(inst, dict) else None
                        if isinstance(iid, str) and iid:
                            if iid in seen_wl:
                                changed = True
                                continue
                            seen_wl.add(iid)
                        members.append(member)
                    deduped_sections.append({**section, "members": members})
                else:
                    deduped_sections.append(section)
            if changed:
                db.execute(
                    "UPDATE watchlists SET sections = ? WHERE id = ?",
                    (json.dumps(deduped_sections, separators=(",", ":")), wl_id),
                )
                updated_rows += 1

        for screen_id, raw_record in db.execute("SELECT id, record FROM screens").fetchall():
            try:
                record = json.loads(raw_record)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            remapped, changed = _remap_json_tree(record, id_map, identity)
            scope = remapped.get("scope") if isinstance(remapped, dict) else None
            if isinstance(scope, dict) and scope.get("kind") == "instruments" and isinstance(scope.get("instruments"), list):
                deduped, dropped = _dedupe_by_instrument_id(scope["instruments"])
                if dropped:
                    remapped = {**remapped, "scope": {**scope, "instruments": deduped}}
                    changed = True
            if changed:
                db.execute(
                    "UPDATE screens SET record = ? WHERE id = ?",
                    (json.dumps(remapped, separators=(",", ":")), screen_id),
                )
                updated_rows += 1

        for meta_key, raw_value in db.execute("SELECT key, value FROM meta").fetchall():
            if not isinstance(raw_value, str) or not raw_value.startswith(("{", "[")):
                continue
            try:
                parsed = json.loads(raw_value)
            except ValueError:
                continue
            new_parsed, changed = _remap_json_tree(parsed, id_map, identity)
            if changed:
                db.execute(
                    "UPDATE meta SET value = ? WHERE key = ?",
                    (json.dumps(new_parsed, separators=(",", ":"), ensure_ascii=False), meta_key),
                )
                updated_rows += 1

    return updated_rows


# ── Module migration lifecycle hooks ─────────────────────────────────────────


async def inspect_export(ctx) -> ExportInspect:
    """Report Market's lightweight base configuration size and summary (no optional heavy extras)."""
    data_dir, user_dir = await _storage_dirs(ctx)

    def _inspect() -> tuple[int, int, int]:
        workspace_db = data_dir / WORKSPACE_DB_FILE
        estimated = (
            sqlite_estimated_export_bytes(workspace_db)
            + sqlite_estimated_export_bytes(data_dir / SOURCE_SETTINGS_FILE)
            + int(safe_tree_size(user_dir / "screens") * 0.45)
            + _estimate_exported_identities_bytes(data_dir / IDENTITY_DB_FILE)
        )
        wl_count, screen_count = _read_workspace_counts(workspace_db)
        return estimated, wl_count, screen_count

    estimated_bytes, wl_count, screen_count = await asyncio.to_thread(_inspect)
    return ExportInspect(
        summary=_summary_text(wl_count, screen_count),
        estimatedBytes=estimated_bytes,
        extras=[],
        formatVersion=_current_format_version(),
    )


async def export_bundle(ctx, dest_dir: Path, selected_extras: list[str]) -> ExportBundleMeta:
    """Snapshot Market's SQLite config stores, user screen scripts, and listing identities."""
    _ = selected_extras
    data_dir, user_dir = await _storage_dirs(ctx)
    dest_data, dest_user = dest_dir / "data", dest_dir / "user"

    def _export_files() -> tuple[int, int, int, dict[str, dict[str, Any]]]:
        dest_data.mkdir(parents=True, exist_ok=True)
        src_workspace = data_dir / WORKSPACE_DB_FILE
        dst_workspace = dest_data / WORKSPACE_DB_FILE
        if backup_sqlite(src_workspace, dst_workspace):
            _sanitize_exported_workspace_db(dst_workspace)

        src_settings = data_dir / SOURCE_SETTINGS_FILE
        dst_settings = dest_data / SOURCE_SETTINGS_FILE
        if backup_sqlite(src_settings, dst_settings):
            _sanitize_exported_source_settings(dst_settings)

        src_screens = user_dir / "screens"
        if src_screens.is_dir():
            copy_safe_tree(src_screens, dest_user / "screens")

        identities_payload = _export_identities_payload(data_dir / IDENTITY_DB_FILE, src_workspace)
        write_json_atomic(dest_data / EXPORTED_IDENTITIES_FILE, identities_payload)

        wl_count, screen_count = _read_workspace_counts(dst_workspace if dst_workspace.is_file() else src_workspace)
        return wl_count, screen_count, len(identities_payload["records"]), _read_source_settings_rows(src_settings)

    wl_count, screen_count, identity_count, saved_sources = await asyncio.to_thread(_export_files)
    configured_api, configured_proxy = await _collect_configured_secret_sources(ctx, data_dir, saved_sources)
    return ExportBundleMeta(
        formatVersion=_current_format_version(),
        summary=_summary_text(wl_count, screen_count),
        includedExtras=[],
        metadata={
            "watchlists": wl_count,
            "screens": screen_count,
            "identities": identity_count,
            "configuredSecretSources": configured_api,
            "configuredProxyPasswordSources": configured_proxy,
        },
    )


async def inspect_import(ctx, src_dir: Path, meta: dict[str, Any]) -> ImportInspect:
    """Validate archive format version compatibility and summarize staged Market configuration."""
    _ = ctx
    fallback_ver = _read_staged_format_version(src_dir)
    current_ver = _current_format_version()
    inspect_import_version(meta, current_ver, fallback_version=fallback_ver)

    def _inspect_staged() -> tuple[int, int, list[str]]:
        staged_warnings: list[str] = []
        wl_count, screen_count = _read_workspace_counts(src_dir / "data" / WORKSPACE_DB_FILE)
        identities_file = src_dir / "data" / EXPORTED_IDENTITIES_FILE
        if identities_file.is_file():
            try:
                parsed = json.loads(identities_file.read_text(encoding="utf-8"))
                if not isinstance(parsed, (dict, list)):
                    raise ValueError
            except (OSError, ValueError):
                staged_warnings.append(
                    t("Exported instrument identity snapshot could not be read; local instrument references may need review.")
                )
        return wl_count, screen_count, staged_warnings

    wl_count, screen_count, warnings = await asyncio.to_thread(_inspect_staged)
    summary = (
        _summary_text(wl_count, screen_count)
        if (src_dir / "data" / WORKSPACE_DB_FILE).is_file()
        else str(meta.get("summary") or _summary_text(0, 0))
    )
    return inspect_import_version(
        meta,
        current_ver,
        summary_override=summary,
        fallback_version=fallback_ver,
        warnings=warnings,
    )


async def post_import(ctx, context: PostImportContext) -> PostImportReportPart:
    """Align imported instrument IDs against local ``identity.sqlite``, remap workspace refs, and report missing keys."""
    data_dir, _user_dir = await _storage_dirs(ctx)
    running = _live_market(data_dir)
    exported_path = data_dir / EXPORTED_IDENTITIES_FILE
    workspace_path = data_dir / WORKSPACE_DB_FILE

    def _align_and_remap() -> list[str]:
        from types import SimpleNamespace

        from .identity import IdentityStore
        from .instruments import Instruments
        from .workspace_store import WorkspaceStore

        created_identity: IdentityStore | None = None
        created_workspace: WorkspaceStore | None = None
        try:
            if running is not None:
                identity, instruments = running.identity, running.instruments
            else:
                created_identity = IdentityStore(data_dir / IDENTITY_DB_FILE)
                identity = created_identity
                instruments = Instruments(SimpleNamespace(identity=created_identity))

            id_map, align_warnings = _align_identities_sync(exported_path, instruments)
            if workspace_path.is_file():
                from .watchlists import merge_stored_watchlists_to_global

                if running is not None:
                    ws_store = running.workspace_store
                else:
                    created_workspace = WorkspaceStore(workspace_path)
                    ws_store = created_workspace
                _remap_workspace_store_sync(ws_store, id_map, identity)
                # Idempotently promote legacy v6 per-workspace watchlists to global (no-op for v7 backups).
                merge_stored_watchlists_to_global(ws_store)
            from .source_settings import migrate_enabled_to_role

            usage_billed_ids = frozenset(
                sid for sid, desc in _source_descriptors(running).items() if desc.get("usageBilled")
            )
            migrate_enabled_to_role(data_dir, usage_billed_ids=usage_billed_ids)
            series_dir = data_dir / "series"
            if series_dir.is_dir():
                from .microstructure_parts.daily_store import migrate_monthly_to_daily
                from .store import SeriesStore

                series_store = running.store if running is not None else SeriesStore(data_dir)
                migrate_monthly_to_daily(series_store)
            from .entry import (
                upgrade_v9_canonical_financials_sync,
                upgrade_v10_recording_scope_sync,
            )

            upgrade_v9_canonical_financials_sync(data_dir, running=running)
            upgrade_v10_recording_scope_sync(data_dir)
            if exported_path.is_file():
                with contextlib.suppress(OSError):
                    exported_path.unlink(missing_ok=True)
            return align_warnings
        finally:
            if created_workspace is not None:
                created_workspace.close()
            if created_identity is not None:
                created_identity.close()

    warnings = await asyncio.to_thread(_align_and_remap)

    source_platform = getattr(context, "sourcePlatform", None) or "win32"
    unbound_paths: list[UnboundPathItem] = []
    if source_platform != sys.platform:
        cleared_mt5_path = await asyncio.to_thread(_clear_cross_platform_mt5_terminal_path, data_dir, running)
        if cleared_mt5_path:
            unbound_paths.append(
                UnboundPathItem(
                    owner="market",
                    label=t("MetaTrader 5 terminal"),
                    oldPath=cleared_mt5_path,
                )
            )
            warnings.append(
                t(
                    "Cleared MetaTrader 5 terminal path ({path}) because it came from another operating system. Re-select your local MetaTrader 5 terminal in Market › Data › Sources.",
                    path=cleared_mt5_path,
                )
            )

    saved_sources = await asyncio.to_thread(_read_source_settings_rows, data_dir / SOURCE_SETTINGS_FILE)
    descriptors = _source_descriptors(running)
    meta = context.moduleMetadata or {}
    configured_on_source = {str(sid) for sid in (meta.get("configuredSecretSources") or ()) if isinstance(sid, str)}
    configured_proxy_on_source = {
        str(sid) for sid in (meta.get("configuredProxyPasswordSources") or ()) if isinstance(sid, str)
    }

    missing_secrets: list[MissingSecretItem] = []
    for source_id in sorted(set(saved_sources) | configured_on_source | configured_proxy_on_source):
        saved = saved_sources.get(source_id, {})
        if saved.get("role") == "disabled" or (saved.get("role") is None and saved.get("enabled") is False):
            continue
        desc = descriptors.get(source_id)
        if desc is None:
            continue
        source_name = _source_display_name(source_id, desc, running)

        required_fields = _secret_field_names(desc, required_only=True)
        all_secret_fields = _secret_field_names(desc, required_only=False)
        fields_to_check: list[str] = []
        if desc.get("credentials", "none") == "required" and (source_id in saved_sources or source_id in configured_on_source):
            fields_to_check = required_fields or all_secret_fields
        elif source_id in configured_on_source and all_secret_fields:
            fields_to_check = all_secret_fields

        if fields_to_check and not await _source_has_secrets(ctx, source_id, fields_to_check, running, require_all=True):
            missing_secrets.append(
                MissingSecretItem(
                    owner="market",
                    title=source_name,
                    detail=t("Data source API key needs to be re-entered."),
                    settingsTarget=SETTINGS_TARGET_SOURCES,
                )
            )

        network = saved.get("network")
        if (
            isinstance(network, dict)
            and network.get("mode") == "custom"
            and (network.get("username") or source_id in configured_proxy_on_source)
            and not await ctx.platform.secret_configured(f"source:{source_id}:proxyPassword")
        ):
            missing_secrets.append(
                MissingSecretItem(
                    owner="market",
                    title=t("{source} proxy", source=source_name),
                    detail=t("Data source proxy password needs to be re-entered."),
                    settingsTarget=SETTINGS_TARGET_SOURCES,
                )
            )

    return PostImportReportPart(missingSecrets=missing_secrets, unboundPaths=unbound_paths, warnings=warnings)
