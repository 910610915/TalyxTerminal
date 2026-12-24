"""Declarative configuration migration hooks for the Agent module."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from talyx_sdk import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    ExportBundleMeta,
    ExportInspect,
    ImportInspect,
    MigrationExtra,
    MissingSecretItem,
    PausedItem,
    PostImportContext,
    PostImportReportPart,
    UnboundPathItem,
    backup_sqlite,
    copy_safe_file,
    copy_safe_tree,
    inspect_import_version,
    is_symlink_or_junction,
    open_sqlite_ro,
    remap_path_prefix,
    safe_tree_size,
    sanitize_exported_sqlite,
    sqlite_estimated_export_bytes,
    sqlite_has_rows,
    sqlite_tables,
)

from .bots.schedules import next_due
from .store import encode

if TYPE_CHECKING:
    from .usage.ledger import UsageLedger

CHAT_HISTORY_EXTRA = "chat_history"

REPLACE_PATHS = (
    "data/models.sqlite",
    "data/search.json",
    "data/conversations.sqlite",
    "data/engine.sqlite",
    "data/experience_state",
    "user/AGENTS.md",
    "user/skills",
)

EXTRA_REPLACE_PATHS: dict[str, tuple[str, ...]] = {
    CHAT_HISTORY_EXTRA: ("data/attachments",),
}

PRESERVE_PATHS = (
    "data/usage.sqlite",
    "data/.agent",
    "data/files",
    "data/result-files",
)

WORKSPACE_LIGHT_PATHS = (
    "AGENTS.md",
    "skills",
    "experience/lessons.md",
    "experience/**/lessons.md",
)

# Tables cleared from the exported copy of conversations.sqlite when chat_history is unselected.
# Preserved tables: runtime_defaults, scoped_defaults, agent_memories, agent_memory_search*,
# knowledge_folders, bot_entries, bot_sections, bot_routines, bot_lines, plus bot/group/routine
# skeleton rows in conversations and conversation_allowances.
_HISTORY_CLEAR_TABLES = (
    "turns",
    "cards",
    "events",
    "conversation_seen",
    "approvals",
    "calls",
    "send_requests",
    "attachments",
    "references_data",
    "child_runs",
    "child_details",
    "context_trim_boundaries",
    "bot_messages",
    "bot_wakes",
    "bot_edits",
    "turn_activities",
    "turn_changes",
    "file_changes",
    "file_images",
    "workspace_files",
    "completion_inbox",
    "graph_branches",
    "compaction_requests",
    "agent_memory_changes",
)

# (table, byte-length SQL expression) for estimating chat history footprint inside conversations.sqlite.
_HISTORY_SIZE_SPECS: tuple[tuple[str, str], ...] = (
    ("turns", "LENGTH(CAST(value AS BLOB))"),
    ("cards", "LENGTH(CAST(value AS BLOB))"),
    ("events", "LENGTH(CAST(value AS BLOB))"),
    ("approvals", "LENGTH(CAST(value AS BLOB))"),
    ("calls", "LENGTH(CAST(value AS BLOB))"),
    ("attachments", "LENGTH(CAST(value AS BLOB))"),
    ("references_data", "LENGTH(CAST(value AS BLOB))"),
    ("child_runs", "LENGTH(CAST(value AS BLOB))"),
    ("child_details", "LENGTH(CAST(value AS BLOB))"),
    ("bot_messages", "LENGTH(CAST(text AS BLOB))"),
    ("bot_wakes", "LENGTH(CAST(cause AS BLOB)) + LENGTH(CAST(instruction AS BLOB))"),
    ("bot_edits", "LENGTH(CAST(before AS BLOB)) + LENGTH(CAST(after AS BLOB))"),
    ("turn_changes", "LENGTH(CAST(item AS BLOB))"),
    ("file_changes", "COALESCE(LENGTH(before), 0) + COALESCE(LENGTH(after), 0)"),
    ("file_images", "LENGTH(content)"),
    ("completion_inbox", "LENGTH(CAST(value AS BLOB))"),
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_EXPERIENCE_SKIP_FILES = frozenset({".lock"})
_existing_tables = sqlite_tables
_remap_path_prefix = remap_path_prefix


LOG = logging.getLogger("talyx.agent.migration")


def migrate_v1_to_v2(data_dir: Path) -> None:
    """Data format v1 -> v2 in-place migration:
    1. Merge ``conversation_runtime`` rows into ``conversations.value`` JSON and drop ``conversation_runtime``.
    2. Idempotently drop unused ``member_id`` column from ``usage.sqlite:request_context``.
    """
    conv_db = data_dir / "conversations.sqlite"
    if conv_db.is_file() and not is_symlink_or_junction(conv_db):
        with contextlib.closing(sqlite3.connect(str(conv_db), timeout=30.0, isolation_level=None)) as conn:
            tables = _existing_tables(conn)
            if "conversation_runtime" in tables:
                conn.execute("BEGIN")
                try:
                    if "conversations" in tables:
                        runtime_rows = conn.execute(
                            "SELECT conversation, value FROM conversation_runtime"
                        ).fetchall()
                        for cid, raw_rt in runtime_rows:
                            if not isinstance(raw_rt, str):
                                LOG.warning("Skipping non-string conversation_runtime row for %s", cid)
                                continue
                            try:
                                rt_val = json.loads(raw_rt)
                            except json.JSONDecodeError:
                                LOG.warning("Skipping corrupt JSON in conversation_runtime for %s", cid)
                                continue
                            if not isinstance(rt_val, dict):
                                continue
                            conv_row = conn.execute(
                                "SELECT value FROM conversations WHERE id=?", (cid,)
                            ).fetchone()
                            if conv_row is None or not isinstance(conv_row[0], str):
                                continue
                            try:
                                conv_val = json.loads(conv_row[0])
                            except json.JSONDecodeError:
                                LOG.warning("Skipping corrupt JSON in conversations for %s", cid)
                                continue
                            if not isinstance(conv_val, dict):
                                continue
                            merged = {
                                **conv_val,
                                **{k: v for k, v in rt_val.items() if k not in {"id", "workspaceId"}},
                            }
                            if merged.get("kind") in {"bot", "group"} or merged.get("botId"):
                                merged["childrenEnabled"] = False
                            conn.execute(
                                "UPDATE conversations SET value=? WHERE id=?",
                                (encode(merged), cid),
                            )
                    conn.execute("DROP TABLE conversation_runtime")
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

    usage_db = data_dir / "usage.sqlite"
    if usage_db.is_file() and not is_symlink_or_junction(usage_db):
        with contextlib.closing(sqlite3.connect(str(usage_db), timeout=30.0, isolation_level=None)) as conn:
            tables = _existing_tables(conn)
            if "request_context" in tables:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(request_context)")}
                if "member_id" in cols:
                    conn.execute("BEGIN")
                    try:
                        conn.execute("ALTER TABLE request_context DROP COLUMN member_id")
                        conn.execute("COMMIT")
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise


def _count_agent_items(data_dir: Path) -> dict[str, int]:
    counts = {"models": 0, "bots": 0, "routines": 0, "memories": 0}
    models_db = data_dir / "models.sqlite"
    if models_db.is_file() and not is_symlink_or_junction(models_db):
        with contextlib.closing(sqlite3.connect(str(models_db), timeout=10.0)) as conn:
            if "models" in _existing_tables(conn):
                counts["models"] = int(conn.execute("SELECT COUNT(*) FROM models").fetchone()[0])
    conv_db = data_dir / "conversations.sqlite"
    if conv_db.is_file() and not is_symlink_or_junction(conv_db):
        with contextlib.closing(sqlite3.connect(str(conv_db), timeout=10.0)) as conn:
            tables = _existing_tables(conn)
            if "bot_entries" in tables:
                counts["bots"] = int(conn.execute("SELECT COUNT(*) FROM bot_entries WHERE kind='bot'").fetchone()[0])
            if "bot_routines" in tables:
                counts["routines"] = int(conn.execute("SELECT COUNT(*) FROM bot_routines").fetchone()[0])
            if "agent_memories" in tables:
                counts["memories"] = int(
                    conn.execute("SELECT COUNT(*) FROM agent_memories WHERE status='active'").fetchone()[0]
                )
    return counts


def _estimate_conversations_split(conv_db: Path) -> tuple[int, int]:
    """Estimate compressed archive ``(base_bytes, history_bytes)`` for ``conversations.sqlite``."""
    total = sqlite_estimated_export_bytes(conv_db)
    if total == 0:
        return 0, 0
    history_payload = 0
    with contextlib.closing(sqlite3.connect(str(conv_db), timeout=10.0)) as conn:
        tables = _existing_tables(conn)
        for table, expr in _HISTORY_SIZE_SPECS:
            if table in tables:
                row = conn.execute(f"SELECT COALESCE(SUM({expr}), 0) FROM {table}").fetchone()
                if row and row[0]:
                    history_payload += int(row[0])
    history_bytes = min(total, int(history_payload * 0.28)) if history_payload > 0 else 0
    return max(0, total - history_bytes), history_bytes


def _summary_text(counts: dict[str, int]) -> str:
    return t(
        "{models} models, {bots} bots, {routines} routines, {memories} memories",
        models=counts["models"],
        bots=counts["bots"],
        routines=counts["routines"],
        memories=counts["memories"],
    )


def _prune_conversations_sqlite(db_path: Path) -> None:
    """Prune chat/run history tables from an exported copy of ``conversations.sqlite`` while keeping
    settings, memories, knowledge folders, bots, groups, sections, routines, lines, and skeleton rows."""

    def _clean(conn: sqlite3.Connection, tables: set[str]) -> None:
        preserved_conversations: set[str] = set()
        if "conversations" in tables:
            for row in conn.execute(
                "SELECT id FROM conversations WHERE COALESCE(json_extract(value, '$.kind'), 'chat') != 'chat'"
            ):
                preserved_conversations.add(row["id"])
        for ref_table in ("bot_lines", "bot_routines"):
            if ref_table in tables:
                for row in conn.execute(f"SELECT conversation FROM {ref_table} WHERE conversation IS NOT NULL"):
                    preserved_conversations.add(row["conversation"])

        if "conversations" in tables:
            if preserved_conversations:
                for row in conn.execute("SELECT id, value FROM conversations").fetchall():
                    cid = row["id"]
                    if cid not in preserved_conversations:
                        conn.execute("DELETE FROM conversations WHERE id=?", (cid,))
                        continue
                    value = json.loads(row["value"])
                    changed = False
                    if value.get("context") is not None:
                        value["context"] = None
                        changed = True
                    if value.get("queued"):
                        value["queued"] = []
                        changed = True
                    if changed:
                        conn.execute("UPDATE conversations SET value=? WHERE id=?", (encode(value), cid))
            else:
                conn.execute("DELETE FROM conversations")

        if "conversation_allowances" in tables:
            if preserved_conversations:
                for (cid,) in conn.execute("SELECT DISTINCT conversation FROM conversation_allowances").fetchall():
                    if cid not in preserved_conversations:
                        conn.execute("DELETE FROM conversation_allowances WHERE conversation=?", (cid,))
            else:
                conn.execute("DELETE FROM conversation_allowances")

        if "bot_entries" in tables:
            for row in conn.execute("SELECT id, kind, value FROM bot_entries").fetchall():
                entry_val = json.loads(row["value"])
                if not isinstance(entry_val, dict):
                    continue
                changed = False
                if entry_val.get("unread"):
                    entry_val["unread"] = False
                    changed = True
                if row["kind"] == "bot" and entry_val.get("failures"):
                    entry_val["failures"] = 0
                    changed = True
                if row["kind"] == "group":
                    if entry_val.get("rounds"):
                        entry_val["rounds"] = 0
                        changed = True
                    if entry_val.get("limitNotified"):
                        entry_val["limitNotified"] = False
                        changed = True
                if changed:
                    conn.execute("UPDATE bot_entries SET value=? WHERE id=?", (encode(entry_val), row["id"]))

    sanitize_exported_sqlite(
        db_path,
        _clean,
        clear_tables=_HISTORY_CLEAR_TABLES,
        sequence_tables=("events", "child_details", "bot_messages"),
        row_factory=sqlite3.Row,
    )


def _experience_hash(path_str: str) -> str:
    return hashlib.sha256(path_str.encode("utf-8")).hexdigest()[:24]


def _candidate_experience_hashes(base_folder: str) -> list[str]:
    """Compute candidate 24-char ExperienceStore hashes for ``<base_folder>/experience`` across OS path styles."""
    raw = base_folder.strip()
    if not raw:
        return []
    stripped = raw.rstrip("/\\")
    candidates: list[str] = []
    with contextlib.suppress(OSError, ValueError):
        candidates.append(str((Path(raw) / "experience").resolve()))
    candidates.extend((f"{stripped}\\experience", f"{stripped}/experience"))
    if _WINDOWS_DRIVE_RE.match(stripped):
        win_norm = stripped.replace("/", "\\")
        candidates.extend((
            f"{win_norm}\\experience",
            f"{win_norm[0].upper()}{win_norm[1:]}\\experience",
            f"{win_norm[0].lower()}{win_norm[1:]}\\experience",
        ))
    return list(dict.fromkeys(_experience_hash(c) for c in candidates))


def _path_display_name(raw_path: str) -> str:
    if _WINDOWS_DRIVE_RE.match(raw_path) or "\\" in raw_path:
        name = PureWindowsPath(raw_path).name
        if name:
            return name
    return Path(raw_path).name or raw_path


def _rehash_experience_state(data_dir: Path, folder_pairs: list[tuple[str, str]]) -> None:
    """Rename ``experience_state/<old_hash>`` directories to match new target folder paths."""
    state_root = data_dir / "experience_state"
    if not state_root.is_dir():
        return
    renames: list[tuple[Path, Path]] = []
    seen_sources: set[Path] = set()
    for old_base, new_base in folder_pairs:
        if not old_base or not new_base:
            continue
        new_digest = _experience_hash(str((Path(new_base) / "experience").resolve()))
        dst_dir = state_root / new_digest
        for old_digest in _candidate_experience_hashes(old_base):
            if old_digest == new_digest:
                break
            src_dir = state_root / old_digest
            if src_dir.is_dir() and src_dir not in seen_sources:
                seen_sources.add(src_dir)
                renames.append((src_dir, dst_dir))
                break

    if not renames:
        return

    # Two-phase rename prevents collisions if two hashes swap.
    staged: list[tuple[Path, Path]] = []
    for idx, (src_dir, dst_dir) in enumerate(renames):
        tmp_dir = state_root / f".rehash-tmp-{idx}-{src_dir.name}"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        src_dir.rename(tmp_dir)
        staged.append((tmp_dir, dst_dir))
    for tmp_dir, dst_dir in staged:
        if dst_dir.exists():
            shutil.rmtree(dst_dir, ignore_errors=True)
        tmp_dir.rename(dst_dir)


def _inspect_export_sync(data_dir: Path, user_dir: Path, format_version: int) -> ExportInspect:
    conv_base, conv_history = _estimate_conversations_split(data_dir / "conversations.sqlite")
    base_bytes = (
        sqlite_estimated_export_bytes(data_dir / "models.sqlite")
        + int(safe_tree_size(data_dir / "search.json") * 0.6)
        + int(safe_tree_size(data_dir / "experience_state") * 0.45)
        + int(safe_tree_size(user_dir / "AGENTS.md") * 0.45)
        + int(safe_tree_size(user_dir / "skills") * 0.45)
        + conv_base
    )
    engine_db = data_dir / "engine.sqlite"
    attachments_bytes = safe_tree_size(data_dir / "attachments")
    has_engine_rows = sqlite_has_rows(engine_db)
    has_history = conv_history > 0 or has_engine_rows or attachments_bytes > 0
    chat_history_bytes = (
        conv_history
        + (sqlite_estimated_export_bytes(engine_db) if has_engine_rows else 0)
        + attachments_bytes
    )
    extras = (
        [
            MigrationExtra(
                id=CHAT_HISTORY_EXTRA,
                title=t("Agent chat history"),
                description=t(
                    "Full conversation turns, bot run messages, attachments, and LangGraph checkpoints. "
                    "Bots, routines, memories, skills, and settings are always included."
                ),
                estimatedBytes=max(1024, chat_history_bytes),
                defaultSelected=False,
            )
        ]
        if has_history
        else []
    )
    return ExportInspect(
        summary=_summary_text(_count_agent_items(data_dir)),
        estimatedBytes=base_bytes,
        extras=extras,
        formatVersion=format_version,
    )


def _read_budget_caps(data_dir: Path) -> dict[str, Any]:
    """Read monthly global & per-bot budget caps from ``usage.sqlite`` without billing history or ``paused_month``."""
    usage_db = data_dir / "usage.sqlite"
    if not usage_db.is_file() or is_symlink_or_junction(usage_db):
        return {}
    from .usage.ledger import UNLIMITED

    result: dict[str, Any] = {}
    with contextlib.suppress(sqlite3.Error):
        with contextlib.closing(open_sqlite_ro(usage_db, timeout=10.0)) as conn:
            tables = _existing_tables(conn)
            if "settings" in tables:
                row = conn.execute("SELECT value FROM settings WHERE id=1").fetchone()
                if row and row[0]:
                    with contextlib.suppress(ValueError):
                        parsed = json.loads(row[0])
                        if isinstance(parsed, dict):
                            result["usageSettings"] = {
                                "timezone": parsed.get("timezone"),
                                "monthlyLimit": parsed.get("monthlyLimit"),
                                "currency": parsed.get("currency"),
                            }
            if "group_budgets" in tables:
                groups = []
                for gid, ws_id, m_limit, currency in conn.execute(
                    "SELECT id, workspace_id, monthly_limit, currency FROM group_budgets ORDER BY id"
                ).fetchall():
                    groups.append(
                        {
                            "id": gid,
                            "workspaceId": ws_id,
                            "monthlyLimit": None if m_limit == UNLIMITED else m_limit,
                            "currency": currency,
                        }
                    )
                result["groupBudgets"] = groups
    return result


def _apply_budget_caps_to_ledger(ledger: UsageLedger, budgets: dict[str, Any]) -> None:
    """Upsert-merge exported global and per-bot budget caps into target's preserved ``usage.sqlite``."""
    from .usage.ledger import CURRENCY_CODE, UNLIMITED

    raw_settings = budgets.get("usageSettings")
    if isinstance(raw_settings, dict):
        current = ledger.settings()
        tz = raw_settings.get("timezone")
        if not isinstance(tz, str):
            tz = current["timezone"]
        else:
            try:
                ZoneInfo(tz)
            except (TypeError, ZoneInfoNotFoundError):
                tz = current["timezone"]
        currency = raw_settings.get("currency")
        if not isinstance(currency, str) or not CURRENCY_CODE.fullmatch(currency.strip().upper()):
            currency = current["currency"]
        else:
            currency = currency.strip().upper()
        monthly_limit = raw_settings.get("monthlyLimit")
        if monthly_limit is not None:
            try:
                dec = Decimal(str(monthly_limit))
                monthly_limit = str(dec) if dec.is_finite() and dec >= 0 else current["monthlyLimit"]
            except (ValueError, TypeError, ArithmeticError):
                monthly_limit = current["monthlyLimit"]
        ledger.configure(timezone_name=tz, monthly_limit=monthly_limit, currency=currency)

    raw_groups = budgets.get("groupBudgets")
    if isinstance(raw_groups, list):
        default_currency = ledger.settings()["currency"]
        with ledger.lock, ledger.db:
            for item in raw_groups:
                if not isinstance(item, dict):
                    continue
                gid = item.get("id")
                ws_id = item.get("workspaceId")
                if not isinstance(gid, str) or not gid or not isinstance(ws_id, str) or not ws_id:
                    continue
                raw_limit = item.get("monthlyLimit")
                if raw_limit is None or raw_limit == UNLIMITED:
                    limit_str = UNLIMITED
                else:
                    try:
                        dec = Decimal(str(raw_limit))
                        if not dec.is_finite() or dec < 0:
                            continue
                        limit_str = str(dec)
                    except (ValueError, TypeError, ArithmeticError):
                        continue
                cur = item.get("currency")
                unit = (
                    cur.strip().upper()
                    if isinstance(cur, str) and CURRENCY_CODE.fullmatch(cur.strip().upper())
                    else default_currency
                )
                existing = ledger.db.execute("SELECT version FROM group_budgets WHERE id=?", (gid,)).fetchone()
                next_ver = (int(existing["version"]) + 1) if existing is not None else 1
                ledger.db.execute(
                    "INSERT OR REPLACE INTO group_budgets VALUES (?,?,?,?,?,NULL,NULL)",
                    (gid, ws_id, limit_str, unit, next_ver),
                )


def _reconcile_bot_budgets_in_ledger(store_db: sqlite3.Connection, ledger: Any) -> int:
    """Ensure every imported bot in ``bot_entries`` has a ``group_budgets`` row (legacy archives lack budget metadata)."""
    if "bot_entries" not in _existing_tables(store_db):
        return 0
    rows = store_db.execute("SELECT id, workspace FROM bot_entries WHERE kind='bot'").fetchall()
    return ledger.ensure_group_budgets((row[0], row[1]) for row in rows)


def _merge_budget_caps_on_disk(data_dir: Path, budgets: dict[str, Any] | None) -> None:
    from .usage.ledger import UsageLedger

    ledger = UsageLedger(data_dir / "usage.sqlite")
    try:
        if budgets:
            _apply_budget_caps_to_ledger(ledger, budgets)
        conv_db = data_dir / "conversations.sqlite"
        if conv_db.is_file() and not is_symlink_or_junction(conv_db):
            with contextlib.closing(sqlite3.connect(str(conv_db), timeout=10.0)) as conv_conn:
                _reconcile_bot_budgets_in_ledger(conv_conn, ledger)
    finally:
        ledger.close()


def _clear_local_model_tests(models_db: Path) -> None:
    """Clear stale local-model (e.g. Ollama / LM Studio) test-pass cache in an exported ``models.sqlite``."""
    if not models_db.is_file() or is_symlink_or_junction(models_db):
        return
    with contextlib.closing(sqlite3.connect(str(models_db), timeout=10.0)) as conn:
        tables = _existing_tables(conn)
        if not {"connections", "models", "tests"} <= tables:
            return
        local_conn_ids: set[str] = set()
        for cid, raw in conn.execute("SELECT id, config FROM connections").fetchall():
            with contextlib.suppress(ValueError):
                cfg = json.loads(raw)
                if isinstance(cfg, dict) and (cfg.get("kind") == "local" or not cfg.get("secretRef")):
                    local_conn_ids.add(cid)
        if not local_conn_ids:
            return
        stale_models = [
            (row[0],)
            for row in conn.execute("SELECT id, config FROM models").fetchall()
            if json.loads(row[1]).get("connectionId") in local_conn_ids
        ]
        if stale_models:
            with conn:
                conn.executemany("DELETE FROM tests WHERE model_id=?", stale_models)


def _clear_stale_attachments(data_dir: Path) -> None:
    """Remove orphaned target ``data/attachments/*`` files when ``chat_history`` was not imported."""
    att_dir = data_dir / "attachments"
    if not att_dir.is_dir() or is_symlink_or_junction(att_dir):
        return
    for child in list(att_dir.iterdir()):
        if is_symlink_or_junction(child):
            continue
        with contextlib.suppress(OSError):
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)


def _export_bundle_sync(
    data_dir: Path,
    user_dir: Path,
    dest_dir: Path,
    selected_extras: list[str],
    format_version: int,
) -> ExportBundleMeta:
    data_dest, user_dest = dest_dir / "data", dest_dir / "user"
    data_dest.mkdir(parents=True, exist_ok=True)
    include_history = CHAT_HISTORY_EXTRA in selected_extras

    models_dst = data_dest / "models.sqlite"
    if backup_sqlite(data_dir / "models.sqlite", models_dst):
        _clear_local_model_tests(models_dst)
    copy_safe_file(data_dir / "search.json", data_dest / "search.json")
    copy_safe_tree(data_dir / "experience_state", data_dest / "experience_state", skip_files=_EXPERIENCE_SKIP_FILES)
    copy_safe_file(user_dir / "AGENTS.md", user_dest / "AGENTS.md")
    copy_safe_tree(user_dir / "skills", user_dest / "skills")

    conv_dst = data_dest / "conversations.sqlite"
    has_conv = backup_sqlite(data_dir / "conversations.sqlite", conv_dst)

    included_extras: list[str] = []
    if include_history:
        included_extras.append(CHAT_HISTORY_EXTRA)
        backup_sqlite(data_dir / "engine.sqlite", data_dest / "engine.sqlite")
        copy_safe_tree(data_dir / "attachments", data_dest / "attachments")
    elif has_conv:
        _prune_conversations_sqlite(conv_dst)

    budget_caps = _read_budget_caps(data_dir)
    metadata: dict[str, Any] = {"budgets": budget_caps} if budget_caps else {}

    return ExportBundleMeta(
        formatVersion=format_version,
        summary=_summary_text(_count_agent_items(data_dest)),
        includedExtras=included_extras,
        metadata=metadata,
    )


def _inspect_import_sync(src_dir: Path, meta: dict[str, Any], current_version: int) -> ImportInspect:
    inspect_import_version(meta, current_version)
    data_src = src_dir / "data"
    summary = _summary_text(_count_agent_items(data_src)) if data_src.is_dir() else str(meta.get("summary") or "")
    return inspect_import_version(meta, current_version, summary_override=summary)


def _pause_routines_and_fix_folders_in_db(
    db: sqlite3.Connection,
    context: PostImportContext,
) -> tuple[list[tuple[str, str, str]], list[UnboundPathItem], list[tuple[str, str]]]:
    """Pause active routines, clear stale source-machine cursors/overdue ticks, settle wakes, and fix knowledge_folders."""
    tables = _existing_tables(db)
    paused_routines: list[tuple[str, str, str]] = []
    unbound_paths: list[UnboundPathItem] = []
    remapped_kf_pairs: list[tuple[str, str]] = []
    now = time.time()

    if "bot_routines" in tables:
        for routine_id, ws, raw_value in db.execute("SELECT id, workspace, value FROM bot_routines").fetchall():
            routine = json.loads(raw_value)
            changed = False
            if routine.get("active"):
                routine["active"] = False
                paused_routines.append((ws, routine_id, str(routine.get("kind") or "schedule")))
                changed = True
            if routine.get("kind") == "event":
                if routine.get("cursor") is not None:
                    routine["cursor"] = None
                    changed = True
                for err_key in ("subscriptionError", "subscriptionErrorCode"):
                    if err_key in routine:
                        routine.pop(err_key, None)
                        changed = True
            elif routine.get("kind") == "schedule":
                due = routine.get("nextDue")
                if due is not None and due <= now and routine.get("rrule") and routine.get("zone"):
                    with contextlib.suppress(ContractError):
                        routine["nextDue"] = next_due(
                            routine["rrule"], routine["zone"], routine.get("start", now), now
                        )
                        changed = True
            if changed:
                db.execute("UPDATE bot_routines SET value=? WHERE id=?", (encode(routine), routine_id))

    if "bot_wakes" in tables:
        db.execute("UPDATE bot_wakes SET result='stopped' WHERE turn_id IS NULL AND result IS NULL")

    if "knowledge_folders" in tables:
        ws_mappings = [
            (old_ws, context.targetWorkspaceFolders[ws_id])
            for ws_id, old_ws in context.sourceWorkspaceFolders.items()
            if ws_id in context.targetWorkspaceFolders
        ]
        for kf_id, kf_ws, old_path in db.execute("SELECT id, workspace, path FROM knowledge_folders").fetchall():
            prioritized: list[tuple[str, str]] = []
            if kf_ws and kf_ws in context.sourceWorkspaceFolders and kf_ws in context.targetWorkspaceFolders:
                prioritized.append((context.sourceWorkspaceFolders[kf_ws], context.targetWorkspaceFolders[kf_ws]))
            prioritized.extend(ws_mappings)

            remapped = _remap_path_prefix(old_path, prioritized)
            candidate = (remapped or old_path).strip()
            valid_dir = False
            if candidate:
                with contextlib.suppress(OSError):
                    cand_path = Path(candidate)
                    valid_dir = cand_path.is_absolute() and cand_path.is_dir()
            if valid_dir:
                resolved = str(Path(candidate).resolve())
                if resolved != old_path:
                    db.execute("UPDATE knowledge_folders SET path=? WHERE id=?", (resolved, kf_id))
                if remapped is not None:
                    remapped_kf_pairs.append((old_path, resolved))
            else:
                db.execute("DELETE FROM knowledge_folders WHERE id=?", (kf_id,))
                unbound_paths.append(
                    UnboundPathItem(
                        owner="agent",
                        label=t("Knowledge folder ({name})", name=_path_display_name(old_path)),
                        oldPath=old_path,
                    )
                )

    return paused_routines, unbound_paths, remapped_kf_pairs


def _read_connections_from_disk(data_dir: Path) -> list[dict[str, Any]]:
    models_db = data_dir / "models.sqlite"
    if not models_db.is_file() or is_symlink_or_junction(models_db):
        return []
    with contextlib.closing(sqlite3.connect(str(models_db), timeout=10.0)) as conn:
        if "connections" not in _existing_tables(conn):
            return []
        return [json.loads(row[0]) for row in conn.execute("SELECT config FROM connections ORDER BY id").fetchall()]


def _clear_connection_tests_on_disk(data_dir: Path, connection_ids: set[str]) -> None:
    models_db = data_dir / "models.sqlite"
    if not connection_ids or not models_db.is_file() or is_symlink_or_junction(models_db):
        return
    with contextlib.closing(sqlite3.connect(str(models_db), timeout=10.0)) as conn:
        tables = _existing_tables(conn)
        if not {"models", "tests"} <= tables:
            return
        stale_models = [
            (row[0],)
            for row in conn.execute("SELECT id, config FROM models").fetchall()
            if json.loads(row[1]).get("connectionId") in connection_ids
        ]
        if stale_models:
            with conn:
                conn.executemany("DELETE FROM tests WHERE model_id=?", stale_models)


def _read_search_settings_from_disk(data_dir: Path) -> dict[str, Any] | None:
    search_file = data_dir / "search.json"
    if not search_file.is_file() or is_symlink_or_junction(search_file):
        return None
    with contextlib.suppress(OSError, ValueError):
        parsed = json.loads(search_file.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            return parsed
    return None


def make_migration_handlers(
    *,
    format_version: int,
    get_service: Callable[[], Any],
) -> dict[str, Callable]:
    """Create Agent's four async migration lifecycle handlers bound to ``format_version`` and ``get_service``."""

    async def inspect_export(ctx) -> ExportInspect:
        dirs = await ctx.platform.storage()
        return await asyncio.to_thread(_inspect_export_sync, Path(dirs["dataDir"]), Path(dirs["userDir"]), format_version)

    async def export_bundle(ctx, dest_dir: Path, selected_extras: list[str]) -> ExportBundleMeta:
        dirs = await ctx.platform.storage()
        return await asyncio.to_thread(
            _export_bundle_sync, Path(dirs["dataDir"]), Path(dirs["userDir"]), dest_dir, selected_extras, format_version
        )

    async def inspect_import(ctx, src_dir: Path, meta: dict[str, Any]) -> ImportInspect:
        return await asyncio.to_thread(_inspect_import_sync, src_dir, meta, format_version)

    async def post_import(ctx, context: PostImportContext) -> PostImportReportPart:
        dirs = await ctx.platform.storage()
        data_dir = Path(dirs["dataDir"])
        service = get_service()

        paused_routines: list[tuple[str, str, str]] = []
        unbound_paths: list[UnboundPathItem] = []
        remapped_kf_pairs: list[tuple[str, str]] = []

        affected_ws: set[str] = set()
        if service is not None:
            with service.store.transaction():
                paused_routines, unbound_paths, remapped_kf_pairs = _pause_routines_and_fix_folders_in_db(
                    service.store.db, context
                )
            cancelled_tasks: list[asyncio.Task] = []
            for ws, routine_id, kind in paused_routines:
                affected_ws.add(ws)
                if kind == "event":
                    service.bots.worker.sub_retry.pop((ws, routine_id), None)
                    service.bots.worker._clear_event_coalesce(ws, routine_id)
                    entry = service.bots.worker.subs.pop((ws, routine_id), None)
                    if entry is not None:
                        _, task = entry
                        task.cancel()
                        cancelled_tasks.append(task)
            if cancelled_tasks:
                await asyncio.gather(*cancelled_tasks, return_exceptions=True)
        else:
            if context.archiveFormatVersion < context.currentFormatVersion:
                await asyncio.to_thread(migrate_v1_to_v2, data_dir)
            conv_db = data_dir / "conversations.sqlite"
            if conv_db.is_file() and not is_symlink_or_junction(conv_db):
                def _apply_offline():
                    with contextlib.closing(sqlite3.connect(str(conv_db), timeout=30.0)) as conn:
                        with conn:
                            return _pause_routines_and_fix_folders_in_db(conn, context)

                paused_routines, unbound_paths, remapped_kf_pairs = await asyncio.to_thread(_apply_offline)

        folder_pairs = [
            (old_ws, context.targetWorkspaceFolders[ws_id])
            for ws_id, old_ws in context.sourceWorkspaceFolders.items()
            if ws_id in context.targetWorkspaceFolders
        ]
        folder_pairs.extend(remapped_kf_pairs)
        if folder_pairs:
            await asyncio.to_thread(_rehash_experience_state, data_dir, folder_pairs)

        # Clean orphaned target attachments when chat_history was not imported.
        if CHAT_HISTORY_EXTRA not in (context.includedExtras or ()):
            await asyncio.to_thread(_clear_stale_attachments, data_dir)

        # Upsert-merge exported global & per-bot budget caps into target's preserved usage.sqlite,
        # and ensure every imported bot has a budget row (covers legacy archives without moduleMetadata.budgets).
        raw_budgets = (context.moduleMetadata or {}).get("budgets")
        exported_budgets = raw_budgets if isinstance(raw_budgets, dict) and raw_budgets else None
        if service is not None:
            if exported_budgets:
                _apply_budget_caps_to_ledger(service.usage, exported_budgets)
            _reconcile_bot_budgets_in_ledger(service.store.db, service.usage)
            for ws in affected_ws | set(service.bots.worker.open):
                service.bots.worker.signal(ws)
                service.bots.worker.ensure(ws)
                service.bots.changed(ws)
        else:
            await asyncio.to_thread(_merge_budget_caps_on_disk, data_dir, exported_budgets)

        missing_secrets: list[MissingSecretItem] = []
        clear_test_conn_ids: set[str] = set()
        connections = (
            service.catalogue.list_connections()
            if service is not None
            else await asyncio.to_thread(_read_connections_from_disk, data_dir)
        )
        for conn_cfg in connections:
            conn_id = conn_cfg.get("id")
            secret_ref = conn_cfg.get("secretRef")
            if conn_cfg.get("kind") == "local" or not secret_ref:
                # Always invalidate stale source-machine test-pass cache for local model connections.
                if isinstance(conn_id, str) and conn_id:
                    clear_test_conn_ids.add(conn_id)
                    if service is not None:
                        with contextlib.suppress(ContractError):
                            service.catalogue.credentials_changed(conn_id)
                continue
            if await ctx.platform.secret_configured(secret_ref):
                continue
            if isinstance(conn_id, str) and conn_id:
                clear_test_conn_ids.add(conn_id)
                if service is not None:
                    with contextlib.suppress(ContractError):
                        service.catalogue.credentials_changed(conn_id)
            missing_secrets.append(
                MissingSecretItem(
                    owner="agent",
                    title=str(conn_cfg.get("name") or conn_id or secret_ref),
                    detail=t("Model connection API key needs to be re-entered."),
                    settingsTarget="agent.models",
                )
            )
        if service is None and clear_test_conn_ids:
            await asyncio.to_thread(_clear_connection_tests_on_disk, data_dir, clear_test_conn_ids)

        search_cfg = (
            service.search.settings()
            if service is not None
            else await asyncio.to_thread(_read_search_settings_from_disk, data_dir)
        )
        if isinstance(search_cfg, dict):
            search_secret_ref = search_cfg.get("secretRef")
            if isinstance(search_secret_ref, str) and search_secret_ref:
                if not await ctx.platform.secret_configured(search_secret_ref):
                    provider = str(search_cfg.get("provider") or "search")
                    provider_label = "Tavily" if provider == "tavily" else provider
                    missing_secrets.append(
                        MissingSecretItem(
                            owner="agent",
                            title=t("Web search ({provider})", provider=provider_label),
                            detail=t("Search provider API key needs to be re-entered."),
                            settingsTarget="agent.search",
                        )
                    )

        paused_items = (
            [
                PausedItem(
                    owner="agent",
                    count=len(paused_routines),
                    label=t("1 Bot routine") if len(paused_routines) == 1 else t("{count} Bot routines", count=len(paused_routines)),
                )
            ]
            if paused_routines
            else []
        )

        return PostImportReportPart(
            missingSecrets=missing_secrets,
            unboundPaths=unbound_paths,
            pausedItems=paused_items,
        )

    return {
        "inspect_export": inspect_export,
        "export_bundle": export_bundle,
        "inspect_import": inspect_import,
        "post_import": post_import,
    }
