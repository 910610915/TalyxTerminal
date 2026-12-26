"""Quant's data format steps (`Module.data_format`): each turns the prior version's data into the next.

Step 2 (`benchmarks_chosen`, kept intact for continuous version upgrade):
- Drops legacy beta benchmark and fills legacy 60/40 allocation benchmark metadata.

Step 3 archives legacy content before retiring verified originals.
Step 4 retains research and installs the project edit journal.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from talyx_sdk.atomic import write_text_atomic

SIXTY_FORTY = "SPY 60%, IEF 40%"
ARCHIVE_DIR_NAME = "archive-v0.3"

# Locations previously shared between research, execution and disposable caches.
LEGACY_DATA_DIRS = (
    "qruns",
    "qmodels",
    "qallocations",
    "qmodel-checks",
    "factor-data",
    "factor-engine",
    "research-bars",
    "strategy-data",
    "library",
    "library2",
    "objects",
    "capture",
    "language-materials",
)
# Additional ephemeral v0.3 directories reset alongside the 13 legacy directories.
LEGACY_EXTRA_CLEANUP_DIRS = ("packages", "kernels", "change-sources")
ARCHIVE_SOURCE_DIRS = ("objects", "library", "library2", "change-sources")
LEGACY_RUN_DIRS = ("qruns", "qmodels", "qallocations", "qmodel-checks")
LEGACY_RECORD_KINDS = ("qobject", "qrun", "qmbatch", "qfolder", "qnotice", "qlibevent")


# ── Step 2 (kept intact) ───────────────────────────────────────────────────────

async def benchmarks_chosen(ctx) -> None:
    folder = Path(os.environ["TALYX_MODULE_DATA"])
    drop_beta(folder)
    allocation_benchmark(folder)


def drop_beta(folder: Path) -> None:
    path = folder / "work-records.sqlite3"
    if not path.exists():
        return
    db = sqlite3.connect(path)
    try:
        rows = db.execute(
            "SELECT kind, id, content FROM records WHERE kind IN ('qobject', 'qrun') "
            "AND json_extract(content, '$.settings.run.benchmark.kind') = 'beta'"
        ).fetchall()
        with db:
            for kind, identity, content in rows:
                record = json.loads(content)
                del record["settings"]["run"]["benchmark"]
                db.execute(
                    "UPDATE records SET content=? WHERE kind=? AND id=?",
                    (json.dumps(record, sort_keys=True, ensure_ascii=False), kind, identity),
                )
    finally:
        db.close()
    for invocation in (folder / "qruns").glob("*/invocation.json"):
        text = invocation.read_text(encoding="utf-8")
        if '"beta"' not in text:
            continue
        frozen = json.loads(text)
        if "benchmark" in frozen and frozen["benchmark"]["kind"] == "beta":
            frozen["benchmark"] = {
                "kind": "series",
                "label": "SPY",
                "symbol": "US:SPY",
                "rows": frozen["benchmark"]["rows"],
            }
            invocation.write_text(json.dumps(frozen, ensure_ascii=False), encoding="utf-8")


def allocation_benchmark(folder: Path) -> None:
    path = folder / "work-records.sqlite3"
    if path.exists():
        db = sqlite3.connect(path)
        try:
            rows = db.execute(
                "SELECT id, content FROM records WHERE kind='qrun' AND json_extract(content, '$.allocation') "
                "AND json_extract(content, '$.settings.params.benchmark') IS NULL"
            ).fetchall()
            with db:
                for identity, content in rows:
                    record = json.loads(content)
                    record["settings"]["params"]["benchmark"] = SIXTY_FORTY
                    db.execute(
                        "UPDATE records SET content=? WHERE kind='qrun' AND id=?",
                        (json.dumps(record, sort_keys=True, ensure_ascii=False), identity),
                    )
        finally:
            db.close()
    for invocation in (folder / "qallocations").glob("*/engine/invocation.json"):
        frozen = json.loads(invocation.read_text(encoding="utf-8"))
        settings = frozen["job"]["settings"]
        if "benchmarkColumns" in settings:
            continue
        tickers = {row["ticker"] for row in settings["pool"]}
        settings["benchmark"] = SIXTY_FORTY
        settings["benchmarkColumns"] = {"SPY": 60.0, "IEF": 40.0} if {"SPY", "IEF"} <= tickers else {}
        invocation.write_text(json.dumps(frozen), encoding="utf-8")
    library = folder / "library2" / "library.sqlite3"
    if library.exists():
        db = sqlite3.connect(library)
        try:
            rows = db.execute(
                "SELECT id, meta FROM versions WHERE json_extract(meta, '$.allocation.settings') IS NOT NULL "
                "AND json_extract(meta, '$.allocation.settings.benchmark') IS NULL"
            ).fetchall()
            with db:
                for identity, content in rows:
                    meta = json.loads(content)
                    meta["allocation"]["settings"]["benchmark"] = SIXTY_FORTY
                    db.execute("UPDATE versions SET meta=? WHERE id=?", (json.dumps(meta), identity))
        finally:
            db.close()


# ── Step 3 (archive v0.3.x to <userDir>/archive-v0.3/ then clean 13 legacy dirs) ──

def legacy_archive_info(user_dir: Path | str | None) -> dict:
    """Expose archive presence for QuantShell / object-not-found fallback notice."""
    if not user_dir:
        return {"hasLegacyArchive": False, "archivePath": None, "manifestPath": None}
    archive_dir = Path(user_dir) / ARCHIVE_DIR_NAME
    manifest_path = archive_dir / "manifest.json"
    if manifest_path.is_file():
        return {
            "hasLegacyArchive": True,
            "archivePath": str(archive_dir),
            "manifestPath": str(manifest_path),
        }
    return {"hasLegacyArchive": False, "archivePath": None, "manifestPath": None}


def _has_legacy_data(data_dir: Path) -> bool:
    for name in (*LEGACY_DATA_DIRS, *LEGACY_EXTRA_CLEANUP_DIRS):
        if (data_dir / name).exists():
            return True
    db_path = data_dir / "work-records.sqlite3"
    if db_path.is_file():
        try:
            conn = sqlite3.connect(db_path)
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "records" in tables:
                    placeholders = ",".join("?" for _ in LEGACY_RECORD_KINDS)
                    cnt = conn.execute(
                        f"SELECT COUNT(*) FROM records WHERE kind IN ({placeholders})", LEGACY_RECORD_KINDS
                    ).fetchone()[0]
                    if int(cnt) > 0:
                        return True
            finally:
                conn.close()
        except sqlite3.DatabaseError:
            return True
    return False


def _validate_archive_file(src_file: Path) -> str | None:
    """Verify readability and basic structural validity (.ipynb JSON, .parquet footer) before archiving."""
    try:
        suffix = src_file.suffix.lower()
        if suffix == ".ipynb":
            parsed = json.loads(src_file.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict) or not isinstance(parsed.get("cells"), list):
                return "invalid_ipynb: missing cells list"
        elif suffix == ".parquet":
            import pyarrow.parquet as pq

            pq.ParquetFile(src_file)
        else:
            with src_file.open("rb") as fh:
                fh.read(64)
    except (OSError, ValueError) as error:
        return f"corrupt_file: {error}"
    return None


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _name(label: str, identity: str) -> str:
    # Names may differ only in case, reserved punctuation or beyond the display prefix.
    slug = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", label).strip(". ")[:64]
    return f"{slug or 'item'}-{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


def _as_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _checked_under(base: Path, target: Path, label: str) -> Path:
    """Verify ``target`` stays beneath already-resolved ``base`` without crossing any inside-tree link."""
    try:
        rel = target.relative_to(base)
    except ValueError as error:
        raise ValueError(f"{label}: {target}") from error
    if ".." in rel.parts:
        raise ValueError(f"{label}: {target}")
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink() or cur.is_junction():
            raise ValueError(f"{label}: {target}")
    resolved = target.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"{label}: {target}")
    return resolved


def _export_v03(data: Path, stage: Path) -> dict:
    """Make an independent copy. A failed write aborts before touching any original."""
    data = Path(data).resolve()
    stage = Path(stage).resolve()
    objects, formulas, versions, skipped = [], [], [], []
    copies: dict[str, str] = {}
    sources: dict[str, str] = {}

    def copy(src: Path, dest: Path) -> str:
        _checked_under(data, src, "Linked archive source")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as reader, dest.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
        key = dest.relative_to(stage).as_posix()
        if _sha256(dest) != _sha256(src):
            raise OSError(f"Archive copy does not match {src}")
        if src.is_relative_to(data):
            sources[src.relative_to(data).as_posix()] = key
        return key

    def project(root: Path, target: Path) -> list[str]:
        if not root.is_dir():
            return []
        exported = []
        for folder, _dirs, files in root.walk(on_error=_raise_io):
            if folder.is_symlink() or folder.is_junction():
                raise ValueError(f"Linked archive directory: {folder}")
            for name in sorted(files):
                src = folder / name
                rel = src.relative_to(root)
                problem = _validate_archive_file(src)
                if problem:
                    # Retain even malformed documents byte-for-byte outside the usable exports.
                    key = copy(src, stage / "unreadable" / target.relative_to(stage) / rel)
                    skipped.append({"source": str(src), "reason": problem, "preserved": key})
                else:
                    exported.append(copy(src, target / rel))
        return exported

    def backup(path: Path, query: str) -> list[sqlite3.Row]:
        if not path.is_file():
            return []
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            with contextlib.closing(sqlite3.connect(stage / path.name)) as saved:
                db.backup(saved)
            return db.execute(query).fetchall()

    # Preserve the original rows as well as the convenient, readable exports.
    records = backup(data / "work-records.sqlite3", "SELECT id, content FROM records WHERE kind='qobject'")
    seen = set()
    for row in records:
        oid = str(row["id"])
        try:
            obj = json.loads(row["content"])
        except (json.JSONDecodeError, UnicodeError, TypeError) as error:
            skipped.append({"source": f"qobject:{oid}", "reason": f"invalid_json: {error}", "preserved": "work-records.sqlite3"})
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("settings") or {}, dict):
            skipped.append({"source": f"qobject:{oid}", "reason": "invalid_object", "preserved": "work-records.sqlite3"})
            continue
        if obj.get("deleted"):
            continue
        name, kind = str(obj.get("name") or oid), str(obj.get("kind") or "object")
        info = {"objectId": oid, "name": name, "kind": kind, "workspaceId": obj.get("workspaceId")}
        formula = obj.get("formula") or (obj.get("settings") or {}).get("formula")
        if isinstance(formula, str) and formula.strip():
            formulas.append({**info, "formula": formula, "settings": obj.get("settings")})
        root = data / "objects" / oid
        if not root.is_dir() and obj.get("directory"):
            raw_root = Path(obj["directory"])
            if raw_root.is_symlink() or raw_root.is_junction():
                raise ValueError(f"Linked archive directory: {raw_root}")
            root = raw_root.resolve()
        if not root.resolve().is_relative_to(data):
            skipped.append({"source": str(root), "reason": "external_directory", "preserved": str(root)})
            continue
        if not root.is_dir():
            continue
        _checked_under(data, root, "Linked archive directory")
        seen.add(root.resolve())
        files = project(root, stage / "objects" / _name(f"{kind}-{name}", oid))
        if files:
            objects.append({**info, "files": files})

    root = data / "objects"
    if root.is_dir():
        for child in root.iterdir():
            if child.is_dir() and child.resolve() not in seen:
                files = project(child, stage / "objects" / _name(f"orphan-{child.name}", child.name))
                objects.append({"objectId": child.name, "name": child.name, "kind": "orphan", "files": files})

    lib = data / "library2"
    db_file = lib / "library.sqlite3"
    for row in backup(db_file, "SELECT v.*, i.name, i.kind FROM versions v LEFT JOIN items i ON i.id=v.item_id WHERE v.archived_at IS NULL"):
        vid, number = str(row["id"]), row["version"]
        label = row["name"] or row["item_id"]
        target = stage / "library" / _name(f"{label}-v{number}", vid)
        target.mkdir(parents=True)
        files = project(lib / "values" / vid, target / "values")
        files += project(lib / "versions" / vid, target / "frozen")
        info = {"versionId": vid, "itemName": label, "itemKind": row["kind"], "version": number}
        try:
            meta = json.loads(row["meta"] or "{}")
        except (json.JSONDecodeError, UnicodeError, TypeError) as error:
            skipped.append({"source": f"library2:version:{vid}:meta", "reason": str(error), "preserved": "library.sqlite3"})
            meta = None
        (target / "meta.json").write_text(_as_json({**info, "meta": meta}), encoding="utf-8")
        files.append((target / "meta.json").relative_to(stage).as_posix())
        versions.append({**info, "files": files})

    if formulas:
        (stage / "formulas.json").write_text(_as_json(formulas), encoding="utf-8")
    # Keep unindexed shards, sidecar files and change backups, even if their
    # catalog entry disappeared in an interrupted v0.3 operation.
    for directory in (*ARCHIVE_SOURCE_DIRS, *LEGACY_RUN_DIRS):
        root = data / directory
        if not root.exists():
            continue
        for folder, _dirs, files in root.walk(on_error=_raise_io):
            if folder.is_symlink() or folder.is_junction():
                raise ValueError(f"Linked archive directory: {folder}")
            for name in files:
                src = folder / name
                key = src.relative_to(data).as_posix()
                if directory in LEGACY_RUN_DIRS and src.suffix.lower() not in {".py", ".ipynb", ".json", ".toml", ".yaml", ".yml"}:
                    # Preserve frozen numeric results for read-only access by original run ID.
                    if not (directory == "qruns" and "output" in src.relative_to(root).parts
                            and src.suffix.lower() in {".parquet", ".npy", ".npz"}):
                        continue
                if key not in sources:
                    copy(src, stage / "originals" / key)

    for path in stage.rglob("*"):
        if path.is_file():
            copies[path.relative_to(stage).as_posix()] = _sha256(path)
    return {"formatVersion": 3, "archivedAt": int(time.time() * 1000), "source": str(data.resolve()),
            "objects": objects, "formulasCount": len(formulas), "formulasFile": "formulas.json" if formulas else None,
            "libraryVersions": versions, "skipped": skipped, "copies": copies, "sources": sources}


def _raise_io(error: OSError) -> None:
    raise error


def _cleanup_verified(data: Path, archive: Path, manifest: dict) -> list[str]:
    """Only retire the verified revision. A retry never treats a stray manifest as approval."""
    data = Path(data).resolve()
    archive_path = Path(archive)
    if archive_path.is_symlink() or archive_path.is_junction():
        raise ValueError(f"Linked archive destination: {archive_path}")
    archive = archive_path.resolve()
    if not isinstance(manifest, dict) or not {"formatVersion", "source", "copies", "sources", "skipped"} <= manifest.keys():
        raise ValueError("Incomplete legacy archive manifest")
    if manifest["formatVersion"] != 3 or manifest["source"] != str(data):
        raise ValueError("Legacy archive is for another data directory or format")
    copies = manifest["copies"]
    for key, digest in copies.items():
        if ":" in key or Path(key).is_absolute() or ".." in Path(key).parts:
            raise ValueError(f"Unexpected archived path: {key}")
        saved = archive / key
        _checked_under(archive, saved, "Unexpected archived path")
        if _sha256(saved) != digest:
            raise ValueError(f"Archived file has changed: {key}")
    for key, dest in manifest["sources"].items():
        if ":" in key or Path(key).is_absolute() or ".." in Path(key).parts or dest not in copies:
            raise ValueError(f"Unexpected legacy path: {key}")
        path = data / key
        _checked_under(data, path, "Unexpected legacy path")
        if path.exists() and _sha256(path) != copies[dest]:
            raise ValueError(f"Legacy source changed during archival: {key}")

    damaged = {item["source"] for item in manifest["skipped"]}
    path = data / "work-records.sqlite3"
    if path.is_file():
        if "work-records.sqlite3" not in copies:
            raise ValueError("Legacy work records were not archived")
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("ATTACH DATABASE ? AS saved", (str(archive / path.name),))
            db.execute("BEGIN IMMEDIATE")
            # Unparseable rows cannot stay in the live JSON index. Keep their
            # exact bytes in this same database, outside the new index.
            damaged_objects = [key.removeprefix("qobject:") for key in damaged if key.startswith("qobject:")]
            if damaged_objects:
                db.execute("CREATE TABLE IF NOT EXISTS retained_v03_objects AS SELECT * FROM records WHERE 0")
                db.executemany("INSERT INTO retained_v03_objects SELECT * FROM records WHERE kind='qobject' AND id=?",
                               [(oid,) for oid in damaged_objects])
            for table in ("records", "workspace_copies", "quant_changes", "child_changes", "quant_trigger_facts"):
                if not db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    continue
                kinds = LEGACY_RECORD_KINDS if table == "records" else ()
                where = " WHERE kind IN (" + ",".join("?" for _ in kinds) + ")" if kinds else ""
                if db.execute(f"SELECT * FROM main.{table}{where} EXCEPT SELECT * FROM saved.{table} LIMIT 1", kinds).fetchone():
                    raise ValueError(f"Unarchived records in {table}")
                db.execute(f"DELETE FROM main.{table}{where}", kinds)

    cleaned = []
    for name in (*LEGACY_DATA_DIRS, *LEGACY_EXTRA_CLEANUP_DIRS):
        if name == "library2" and any(key.startswith("library2:version:") for key in damaged):
            continue
        root = data / name
        if not root.exists():
            continue
        if root.is_symlink() or root.is_junction():
            raise ValueError(f"Linked legacy directory: {root}")
        for folder, _dirs, files in root.walk(top_down=False, on_error=_raise_io):
            for filename in files:
                original = folder / filename
                dest = manifest["sources"].get(original.relative_to(data).as_posix())
                if dest and str(original) not in damaged:
                    _checked_under(data, original, "Legacy file changed during cleanup")
                    if _sha256(original) != copies[dest]:
                        raise ValueError(f"Legacy file changed during cleanup: {original}")
                    original.unlink()
            if not any(folder.iterdir()):
                folder.rmdir()
        if root.exists() and name not in ARCHIVE_SOURCE_DIRS:
            # Never assume an unindexed tree is safe to destroy. Move it intact,
            # within the same volume, outside active data and its cache sweeps.
            retained = data / "retained-v0.3"
            retained.mkdir(exist_ok=True)
            root.rename(retained / f"{name}-{time.time_ns()}")
        if not root.exists():
            cleaned.append(name)
    return cleaned


def run_v03_archival_upgrade(data_dir: Path, user_dir: Path) -> dict:
    data = Path(data_dir).resolve()
    archive = Path(user_dir).resolve() / ARCHIVE_DIR_NAME
    if archive.is_symlink() or archive.is_junction():
        raise ValueError(f"Linked archive destination: {archive}")
    ready = archive / "manifest.json"
    existing = ready.is_file()
    if not existing:
        if not _has_legacy_data(data):
            return {"alreadyArchived": False, "nothingToArchive": True, "cleanedDirs": []}
        if archive.exists():
            raise FileExistsError(f"Archive destination already occupied: {archive}")
        archive.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".quant-archive-") as staging:
            stage = Path(staging)
            manifest = _export_v03(data, stage)
            write_text_atomic(stage / "manifest.json", _as_json(manifest))
            # On Windows, a scanner may temporarily hold a child of the new tree.
            # Never replace a destination that appeared during the export.
            for attempt in range(6):
                try:
                    stage.rename(archive)
                    break
                except PermissionError:
                    if attempt == 5 or archive.exists():
                        raise
                    time.sleep(0.02 * 2**attempt)
    manifest = json.loads(ready.read_text(encoding="utf-8"))
    cleaned = _cleanup_verified(data, archive, manifest)
    return {"alreadyArchived": existing, "manifest": manifest, "cleanedDirs": cleaned}


async def archive_v03_and_reset(ctx) -> dict:
    dirs = await ctx.platform.storage()
    return run_v03_archival_upgrade(Path(dirs["dataDir"]), Path(dirs["userDir"]))


async def upgrade_research_records(ctx) -> None:
    """v4 preserves v3 objects, results and frozen files in place."""
    from . import edit_files

    data = Path((await ctx.platform.storage())["dataDir"])
    path = data / "work-records.sqlite3"
    if path.is_file():
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            edit_files.install(db)
    edit_files.migrate_notebook_refs(data)


async def snapshot_sequences(ctx) -> None:
    """v5 preserves old snapshot units and starts each sequence after the greatest recorded version."""
    path = Path((await ctx.platform.storage())["dataDir"]) / "library" / "library.sqlite3"
    if path.is_file():
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if "last_version" not in {row[1] for row in db.execute("PRAGMA table_info(items)")}:
                db.execute("ALTER TABLE items ADD COLUMN last_version INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE items SET last_version = max(last_version, coalesce("
                       "(SELECT max(version) FROM versions WHERE item_id=items.id), 0))")
            db.execute("""
                UPDATE versions SET meta=json_insert(meta, '$.unit', 'return')
                WHERE item_id IN (SELECT id FROM items WHERE kind='strategy_returns')
                    AND json_type(meta, '$.unit') IS NULL
            """)
            records = path.parents[1] / "work-records.sqlite3"
            if records.is_file():
                with contextlib.closing(sqlite3.connect(records)) as previous:
                    if previous.execute("SELECT 1 FROM sqlite_master WHERE name='quant_trigger_facts'").fetchone():
                        for item_id, number in previous.execute(
                            "SELECT json_extract(value,'$.payload.itemId'), max(json_extract(value,'$.payload.version')) "
                            "FROM quant_trigger_facts WHERE event_id LIKE 'snapshot:%:published' "
                            "AND json_extract(value,'$.payload.itemId') IS NOT NULL "
                            "AND json_extract(value,'$.payload.version') IS NOT NULL GROUP BY 1"
                        ):
                            db.execute("UPDATE items SET last_version=max(last_version, coalesce(?, 0)) WHERE id=?", (number, item_id))


# ── Step 6 (v0.3.90 non-destructive in-place compatibility normalization) ──────

def _infer_strategy_markets_from_symbols(symbols: list) -> list[str]:
    from ..native import capabilities as CAP

    markets: list[str] = []
    for item in symbols:
        if isinstance(item, dict) and isinstance(item.get("instrument"), dict):
            rec = item["instrument"]
        elif isinstance(item, dict):
            rec = item
        else:
            rec = {"symbol": str(item)}
        try:
            cap = CAP.classify_instrument(rec)
            if cap.market and cap.market != "OTHER":
                markets.append(cap.market)
        except (KeyError, TypeError, ValueError):
            continue
    return markets


def _normalize_v039_settings(kind: str, settings: dict) -> bool:
    """Normalize deprecated v0.3.81 fields in-place; return True if modified."""
    from ..native import capabilities as CAP

    changed = False
    if not isinstance(settings, dict):
        return False
    if kind == "allocation":
        data = settings.get("data")
        if isinstance(data, dict) and "adjustment" in data:
            del data["adjustment"]
            changed = True
    elif kind == "strategy":
        data = settings.get("data")
        run_cfg = settings.get("run")
        if isinstance(data, dict) and isinstance(run_cfg, dict):
            syms = data.get("symbols") or []
            if isinstance(syms, list) and syms:
                markets = _infer_strategy_markets_from_symbols(syms)
                if markets:
                    pruned, removed = CAP.prune_run_settings_for_markets(run_cfg, markets)
                    if removed:
                        settings["run"] = pruned
                        changed = True
    return changed


def run_v039_compat_upgrade(data_dir: Path) -> dict:
    """v6 non-destructive in-place compatibility upgrade from v0.3.81 (format_version=5).

    HARD RED LINE: NEVER opens or writes ``data-freeze/freeze.sqlite3`` or any frozen ``info.json``
    so every existing freeze SHA-256 ``keyHash`` remains bit-for-bit intact.
    """
    data = Path(data_dir).resolve()
    normalized_objects = 0
    normalized_runs = 0
    normalized_versions = 0

    records_path = data / "work-records.sqlite3"
    if records_path.is_file():
        with contextlib.closing(sqlite3.connect(records_path)) as db, db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "records" in tables:
                updates: list[tuple[str, str, str]] = []
                for rec_kind, rec_id, raw in db.execute(
                    "SELECT kind, id, content FROM records WHERE kind IN ('qobject', 'qrun')"
                ).fetchall():
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    obj_kind = str(record.get("kind") or record.get("objectKind") or "")
                    dirty = False
                    if isinstance(record.get("settings"), dict):
                        dirty |= _normalize_v039_settings(obj_kind, record["settings"])
                    if isinstance(record.get("effectiveSettings"), dict):
                        dirty |= _normalize_v039_settings(obj_kind, record["effectiveSettings"])
                    if rec_kind == "qrun" and obj_kind == "allocation":
                        dr = record.get("dataRequest")
                        if isinstance(dr, dict) and "adjustment" in dr:
                            del dr["adjustment"]
                            dirty = True
                    if dirty:
                        updates.append((json.dumps(record, sort_keys=True, ensure_ascii=False), rec_kind, rec_id))
                        if rec_kind == "qobject":
                            normalized_objects += 1
                        else:
                            normalized_runs += 1
                if updates:
                    db.executemany("UPDATE records SET content=? WHERE kind=? AND id=?", updates)

    lib_path = data / "library" / "library.sqlite3"
    if lib_path.is_file():
        with contextlib.closing(sqlite3.connect(lib_path)) as db, db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if {"items", "versions"} <= tables:
                ver_updates: list[tuple[str, str]] = []
                for ver_id, item_kind, meta_raw in db.execute(
                    "SELECT v.id, i.kind, v.meta FROM versions v JOIN items i ON i.id = v.item_id"
                ).fetchall():
                    if not meta_raw:
                        continue
                    try:
                        meta = json.loads(meta_raw)
                    except ValueError:
                        continue
                    if not isinstance(meta, dict):
                        continue
                    dirty = False
                    if item_kind == "allocation":
                        if isinstance(meta.get("settings"), dict):
                            dirty |= _normalize_v039_settings("allocation", meta["settings"])
                        exec_meta = meta.get("execution")
                        if isinstance(exec_meta, dict) and isinstance(exec_meta.get("dataRequest"), dict):
                            if "adjustment" in exec_meta["dataRequest"]:
                                del exec_meta["dataRequest"]["adjustment"]
                                dirty = True
                    elif item_kind == "strategy_returns":
                        if isinstance(meta.get("settings"), dict):
                            dirty |= _normalize_v039_settings("strategy", meta["settings"])
                    if dirty:
                        ver_updates.append((json.dumps(meta, sort_keys=True, ensure_ascii=False), ver_id))
                        normalized_versions += 1
                if ver_updates:
                    db.executemany("UPDATE versions SET meta=? WHERE id=?", ver_updates)

    return {
        "formatVersion": 6,
        "normalizedObjects": normalized_objects,
        "normalizedRuns": normalized_runs,
        "normalizedVersions": normalized_versions,
    }


async def upgrade_v039_compat(ctx) -> dict:
    """v6 non-destructive upgrade hook registered on ``Module.data_format(6)``."""
    dirs = await ctx.platform.storage()
    return run_v039_compat_upgrade(Path(dirs["dataDir"]))


# ── Step 7 (v0.4.0 Strategy execution defaults; preserves all freezes/reports/snapshots) ──

_V040_STRATEGY_RUN_DEFAULTS: dict[str, object] = {
    "eventMode": "bars",
    "intrabar": "ohlc",
    "positionMode": "net",
    "latencyMs": 0,
}


def run_v040_compat_upgrade(data_dir: Path) -> dict:
    """v7 non-destructive in-place compatibility upgrade from format_version=6 to v0.4.0.

    - Fills explicit default execution fields (``eventMode='bars'``, ``intrabar='ohlc'``,
      ``positionMode='net'``, ``latencyMs=0``) on existing strategy ``qobject`` records when absent.
    - HARD RED LINE: NEVER opens or writes ``data-freeze/freeze.sqlite3``, any frozen ``info.json``,
      or any completed run report/snapshot, keeping v1/v2 freeze hashes and historical runs intact.
    """
    data = Path(data_dir).resolve()
    updated_objects = 0
    records_path = data / "work-records.sqlite3"
    if records_path.is_file():
        with contextlib.closing(sqlite3.connect(records_path)) as db, db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "records" in tables:
                updates: list[tuple[str, str]] = []
                for rec_id, raw in db.execute(
                    "SELECT id, content FROM records WHERE kind = 'qobject'"
                ).fetchall():
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or record.get("kind") != "strategy":
                        continue
                    settings = record.get("settings")
                    if not isinstance(settings, dict):
                        continue
                    run_cfg = settings.get("run")
                    if not isinstance(run_cfg, dict):
                        run_cfg = {}
                        settings["run"] = run_cfg
                    dirty = False
                    for key, default_val in _V040_STRATEGY_RUN_DEFAULTS.items():
                        if key not in run_cfg:
                            run_cfg[key] = default_val
                            dirty = True
                    if dirty:
                        updates.append((json.dumps(record, sort_keys=True, ensure_ascii=False), rec_id))
                        updated_objects += 1
                if updates:
                    db.executemany("UPDATE records SET content=? WHERE kind='qobject' AND id=?", updates)
    return {
        "formatVersion": 7,
        "updatedStrategyObjects": updated_objects,
    }


async def upgrade_v040_compat(ctx) -> dict:
    """v7 non-destructive upgrade hook registered on ``Module.data_format(7)``."""
    dirs = await ctx.platform.storage()
    return run_v040_compat_upgrade(Path(dirs["dataDir"]))
