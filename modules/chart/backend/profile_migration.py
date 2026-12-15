"""Declarative cross-machine configuration migration hooks for Chart (v0.3.6)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    ExportBundleMeta,
    ExportInspect,
    ImportInspect,
    MigrationExtra,
    PausedItem,
    PostImportContext,
    PostImportReportPart,
    backup_sqlite,
    copy_safe_tree,
    inspect_import_version,
    is_symlink_or_junction,
    safe_tree_size,
    sanitize_exported_sqlite,
    sqlite_estimated_export_bytes,
)

from . import redirects
from .store import Store

LOG = logging.getLogger("talyx.chart.profile_migration")

RESEARCH_LAYERS_EXTRA = "research_layers"

CHART_REPLACE_PATHS: tuple[str, ...] = (
    "data/chart.db",
    "data/pinned_code",
    "user/indicators",
    "user/sounds",
    "user/module-files/chart/sounds",
)
CHART_EXTRA_REPLACE_PATHS: dict[str, tuple[str, ...]] = {
    RESEARCH_LAYERS_EXTRA: ("data/research_layers",),
}
CHART_PRESERVE_PATHS: tuple[str, ...] = (
    "data/feeds",
    "data/logs",
    "data/pycache",
)


def _current_format_version() -> int:
    from . import entry

    return int(entry.module.format_version)


def _estimate_chart_bytes(data_dir: Path, user_dir: Path) -> int:
    return (
        sqlite_estimated_export_bytes(data_dir / "chart.db")
        + int(safe_tree_size(data_dir / "pinned_code") * 0.45)
        + int(safe_tree_size(user_dir / "indicators") * 0.45)
        + safe_tree_size(user_dir / "sounds")
        + safe_tree_size(user_dir / "module-files" / "chart" / "sounds")
    )


def _inspect_chart_export(data_dir: Path, user_dir: Path) -> tuple[int, list[MigrationExtra]]:
    estimated = _estimate_chart_bytes(data_dir, user_dir)
    extras: list[MigrationExtra] = []
    layers_bytes = safe_tree_size(data_dir / "research_layers")
    if layers_bytes > 0:
        extras.append(
            MigrationExtra(
                id=RESEARCH_LAYERS_EXTRA,
                title=t("Chart research layers"),
                description=t("Saved backtest and analysis overlays attached to charts"),
                estimatedBytes=max(min(layers_bytes, 2048), int(layers_bytes * 0.35)),
                defaultSelected=False,
            )
        )
    return estimated, extras


def _strip_doc_layers(raw: str | None) -> tuple[str | None, bool]:
    if not raw:
        return raw, False
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw, False
    if not isinstance(doc, dict) or not doc.get("layers"):
        return raw, False
    updated = {**doc, "layers": []}
    return json.dumps(updated, separators=(",", ":"), allow_nan=False), True


def _strip_research_layers(conn: sqlite3.Connection, tables: set[str]) -> None:
    if "charts" not in tables:
        return
    rows = conn.execute("SELECT id, document, saved_document FROM charts").fetchall()
    for chart_id, raw_doc, raw_saved in rows:
        next_doc, changed_doc = _strip_doc_layers(raw_doc)
        next_saved, changed_saved = _strip_doc_layers(raw_saved)
        if changed_doc or changed_saved:
            conn.execute(
                "UPDATE charts SET document = ?, saved_document = ? WHERE id = ?",
                (next_doc, next_saved, chart_id),
            )


def _export_chart_files(data_dir: Path, user_dir: Path, dest_dir: Path, *, include_layers: bool = False) -> None:
    dst_db = dest_dir / "data" / "chart.db"
    if backup_sqlite(data_dir / "chart.db", dst_db):
        sanitize_exported_sqlite(
            dst_db,
            mutate=None if include_layers else _strip_research_layers,
            clear_tables=("fired", "changes"),
            sequence_tables=("fired",),
        )
    copy_safe_tree(data_dir / "pinned_code", dest_dir / "data" / "pinned_code")
    copy_safe_tree(user_dir / "indicators", dest_dir / "user" / "indicators")
    copy_safe_tree(user_dir / "sounds", dest_dir / "user" / "sounds")
    copy_safe_tree(
        user_dir / "module-files" / "chart" / "sounds",
        dest_dir / "user" / "module-files" / "chart" / "sounds",
    )
    if include_layers:
        copy_safe_tree(data_dir / "research_layers", dest_dir / "data" / "research_layers")


async def inspect_export(ctx) -> ExportInspect:
    dirs = await ctx.platform.storage()
    estimated, extras = await asyncio.to_thread(_inspect_chart_export, Path(dirs["dataDir"]), Path(dirs["userDir"]))
    return ExportInspect(
        summary=t("Charts, templates, custom indicators, alert rules, and custom sounds"),
        estimatedBytes=estimated,
        extras=extras,
        formatVersion=_current_format_version(),
    )


async def export_bundle(ctx, dest_dir: Path, selected_extras: list[str]) -> ExportBundleMeta:
    dirs = await ctx.platform.storage()
    include_layers = RESEARCH_LAYERS_EXTRA in selected_extras
    await asyncio.to_thread(
        _export_chart_files,
        Path(dirs["dataDir"]),
        Path(dirs["userDir"]),
        dest_dir,
        include_layers=include_layers,
    )
    return ExportBundleMeta(
        formatVersion=_current_format_version(),
        summary=t("Charts, templates, custom indicators, alert rules, and custom sounds"),
        includedExtras=[RESEARCH_LAYERS_EXTRA] if include_layers else [],
        metadata={},
    )


async def inspect_import(ctx, src_dir: Path, meta: dict[str, Any]) -> ImportInspect:
    return inspect_import_version(
        meta,
        _current_format_version(),
        default_summary=t("Charts, templates, custom indicators, alert rules, and custom sounds"),
    )


async def _fetch_market_matches(ctx, symbols: list[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for start in range(0, len(symbols), 500):
        query: dict[str, Any] = {"symbols": symbols[start:start + 500], "limit": 500}
        while True:
            page = await ctx.call("market.instruments.get", query)
            items.extend(page.get("items") or ())
            next_cursor = page.get("nextCursor")
            if next_cursor is None:
                break
            query["cursor"] = next_cursor
    return items


def _pause_active_alerts(store: Store, *, alerts=None) -> int:
    rows = store.db.execute("SELECT id, workspace, record FROM objects WHERE kind = 'alert'").fetchall()
    paused = 0
    now = int(time.time() * 1000)
    reason = {
        "code": "migration_paused",
        "message": t("Paused automatically after configuration import"),
    }
    for alert_id, workspace, raw_record in rows:
        wrapper = json.loads(raw_record)
        alert = wrapper.get("value") if isinstance(wrapper, dict) else None
        if not isinstance(alert, dict) or alert.get("state") != "active":
            continue
        if alerts is not None:
            alerts.stop(alert_id)
        updated = {
            **alert,
            "state": "paused",
            "revision": int(alert.get("revision", 1)) + 1,
            "reason": reason,
            "source": None,
            "updatedAt": now,
        }
        if alerts is not None and workspace is not None and (
            workspace in alerts.loaded or alert_id in alerts.records
        ):
            alerts.put(workspace, updated)
        else:
            store.put_object("alert", {"id": alert_id, "value": updated}, workspace)
        paused += 1
    return paused


def _collect_referenced_layer_digests(store: Store) -> set[str]:
    """Return every research-layer sidecar digest still referenced by any chart's document or saved_document."""
    digests: set[str] = set()
    tables = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "charts" not in tables:
        return digests
    for raw_doc, raw_saved in store.db.execute("SELECT document, saved_document FROM charts").fetchall():
        for raw in (raw_doc, raw_saved):
            if not raw:
                continue
            with contextlib.suppress(ValueError):
                doc = json.loads(raw)
                if isinstance(doc, dict) and isinstance(doc.get("layers"), list):
                    for layer in doc["layers"]:
                        if isinstance(layer, dict):
                            digest = layer.get("digest")
                            if isinstance(digest, str) and digest:
                                digests.add(digest)
    return digests


def _prune_unreferenced_research_layers(data_dir: Path, referenced_digests: set[str]) -> int:
    """Remove orphaned target ``data/research_layers`` files not referenced by any imported chart."""
    layers_dir = data_dir / "research_layers"
    if not layers_dir.is_dir() or is_symlink_or_junction(layers_dir):
        return 0
    removed = 0
    for child in list(layers_dir.iterdir()):
        if is_symlink_or_junction(child):
            continue
        if child.is_file() and child.suffix == ".json" and child.stem in referenced_digests:
            continue
        with contextlib.suppress(OSError):
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
    return removed


async def post_import(ctx, context: PostImportContext, *, app=None) -> PostImportReportPart:
    dirs = await ctx.platform.storage()
    data_dir = Path(dirs["dataDir"])
    db_path = data_dir / "chart.db"
    layers_included = RESEARCH_LAYERS_EXTRA in (context.includedExtras or ())
    live_app = app
    if live_app is None:
        from . import entry

        if entry.app is not None and entry.app.store.path.resolve() == db_path.resolve():
            live_app = entry.app

    if live_app is not None:
        store = live_app.store
        alerts = live_app.alerts
        charts = live_app.charts
        owns_store = False
    else:
        if not db_path.is_file():
            if not layers_included:
                await asyncio.to_thread(_prune_unreferenced_research_layers, data_dir, set())
            return PostImportReportPart()
        store = Store(db_path)
        alerts = None
        charts = None
        owns_store = True

    warnings: list[str] = []
    referenced_digests: set[str] | None = None
    try:
        try:
            await redirects.apply_all(
                store,
                lambda syms: _fetch_market_matches(ctx, syms),
                alerts=alerts,
                charts=charts,
            )
        except ContractError as exc:
            LOG.warning("Chart post_import could not resolve redirected instruments: %s", exc.message)
            warnings.append(
                t("Could not refresh instrument IDs from Market during import: {reason}", reason=exc.message)
            )
        paused_count = _pause_active_alerts(store, alerts=alerts)
        if not layers_included:
            referenced_digests = _collect_referenced_layer_digests(store)
    finally:
        if owns_store:
            store.close()

    if referenced_digests is not None:
        await asyncio.to_thread(_prune_unreferenced_research_layers, data_dir, referenced_digests)

    paused_items = (
        [PausedItem(owner="chart", count=paused_count, label=t("Chart alerts"))]
        if paused_count > 0
        else []
    )
    return PostImportReportPart(pausedItems=paused_items, warnings=warnings)
