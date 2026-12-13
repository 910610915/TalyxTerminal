"""Recovery boundaries for v0.3 data and the non-destructive v4 step."""
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules.quant.backend import data_formats as migration


@pytest.mark.parametrize("names", [("A/B", "A:B"), ("x" * 100 + "1", "x" * 100 + "2"), ("test", "TEST")])
def test_archive_independent_of_display_name(tmp_path, names):
    data, user = tmp_path / "data", tmp_path / "user"
    lib = data / "library2"
    lib.mkdir(parents=True)
    with closing(sqlite3.connect(lib / "library.sqlite3")) as db, db:
        db.execute("CREATE TABLE items(id TEXT, name TEXT, kind TEXT)")
        db.execute("CREATE TABLE versions(id TEXT, item_id TEXT, version INTEGER, archived_at INTEGER, meta TEXT)")
        for i, name in enumerate(names):
            identity = f"same_prefix_{i}"
            db.execute("INSERT INTO items VALUES (?, ?, 'factor')", (identity, name))
            db.execute("INSERT INTO versions VALUES (?, ?, 1, NULL, '{}')", (identity, identity))
            source = lib / "versions" / identity
            source.mkdir(parents=True)
            (source / "strategy.py").write_text(str(i), encoding="utf-8")
    result = migration.run_v03_archival_upgrade(data, user)["manifest"]
    assert result["skipped"] == []
    assert len(result["libraryVersions"]) == 2
    archive = user / migration.ARCHIVE_DIR_NAME
    for entry in result["libraryVersions"]:
        path, = [s for s in entry["files"] if s.endswith("strategy.py")]
        assert (archive / path).read_text(encoding="utf-8") == entry["versionId"][-1]


def _original(data):
    root = data / "objects" / "example"
    root.mkdir(parents=True)
    source = root / "alpha.py"
    source.write_text("alpha = 1", encoding="utf-8")
    return source


def test_incomplete_copy_never_publishes_or_removes_original(tmp_path, monkeypatch):
    data, user = tmp_path / "data", tmp_path / "user"
    source = _original(data)

    def fail_mid_write(reader, writer):
        writer.write(reader.read(3))
        raise OSError("volume full")

    with monkeypatch.context() as patch:
        patch.setattr(migration.shutil, "copyfileobj", fail_mid_write)
        with pytest.raises(OSError, match="volume full"):
            migration.run_v03_archival_upgrade(data, user)
    assert source.read_text(encoding="utf-8") == "alpha = 1"
    assert not (user / migration.ARCHIVE_DIR_NAME).exists()
    migration.run_v03_archival_upgrade(data, user)
    assert next(user.rglob("alpha.py")).read_text(encoding="utf-8") == "alpha = 1"


@pytest.mark.parametrize("changed", ["source", "copy", "manifest", "database"])
def test_retry_checks_both_copies_and_database_before_cleanup(tmp_path, monkeypatch, changed):
    data, user = tmp_path / "data", tmp_path / "user"
    source = _original(data)
    dbpath = data / "work-records.sqlite3"
    with closing(sqlite3.connect(dbpath)) as db, db:
        db.execute("CREATE TABLE records(kind TEXT,id TEXT,content TEXT)")
        db.execute("INSERT INTO records VALUES ('qobject','example','{}')")

    def crash(*args):
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_cleanup_verified", crash)
        with pytest.raises(InterruptedError):
            migration.run_v03_archival_upgrade(data, user)
    saved = next(user.rglob("alpha.py"))
    if changed == "database":
        with closing(sqlite3.connect(dbpath)) as db, db:
            db.execute("UPDATE records SET content='{\"formula\":\"new\"}'")
    else:
        target = {"source": source, "copy": saved, "manifest": next(user.rglob("manifest.json"))}[changed]
        target.write_text("changed by user", encoding="utf-8")
    with pytest.raises(ValueError):
        migration.run_v03_archival_upgrade(data, user)
    assert source.read_text(encoding="utf-8") == ("changed by user" if changed == "source" else "alpha = 1")
    assert saved.read_text(encoding="utf-8") == ("changed by user" if changed == "copy" else "alpha = 1")
    with closing(sqlite3.connect(dbpath)) as db:
        assert db.execute("SELECT COUNT(*) FROM records").fetchone() == (1,)


def test_corrupt_documents_and_auxiliary_files_remain_recoverable(tmp_path):
    data, user = tmp_path / "data", tmp_path / "user"
    source = _original(data)
    (source.parent / "notes.ipynb").write_bytes(b"corrupt")
    (source.parent / "settings.csv").write_bytes(b"a,b")
    migration.run_v03_archival_upgrade(data, user)
    archive = user / migration.ARCHIVE_DIR_NAME
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    assert (archive / manifest["skipped"][0]["preserved"]).read_bytes() == b"corrupt"
    assert next(archive.rglob("settings.csv")).read_bytes() == b"a,b"


def test_unreadable_record_and_snapshot_metadata_keep_local_originals_on_retry(tmp_path):
    data, user = tmp_path / "data", tmp_path / "user"
    library = data / "library2" / "library.sqlite3"
    library.parent.mkdir(parents=True)
    with closing(sqlite3.connect(library)) as db, db:
        db.execute("CREATE TABLE items(id TEXT, name TEXT, kind TEXT)")
        db.execute("CREATE TABLE versions(id TEXT, item_id TEXT, version INTEGER, archived_at INTEGER, meta TEXT)")
        db.execute("INSERT INTO versions VALUES ('v1', 'x', 1, NULL, '{bad')")
    work = data / "work-records.sqlite3"
    with closing(sqlite3.connect(work)) as db, db:
        db.execute("CREATE TABLE records(kind TEXT, id TEXT, content TEXT)")
        db.execute("INSERT INTO records VALUES ('qobject','x','{broken')")
    for _ in range(2):
        migration.run_v03_archival_upgrade(data, user)
    with closing(sqlite3.connect(work)) as db:
        assert db.execute("SELECT id, content FROM retained_v03_objects").fetchall() == [("x", "{broken")]
        assert not db.execute("SELECT * FROM records").fetchall()
    with closing(sqlite3.connect(library)) as db:
        assert db.execute("SELECT meta FROM versions").fetchone() == ("{bad",)


def test_v4_migration_does_not_rearchive_existing_research(tmp_path):
    source = _original(tmp_path)
    with closing(sqlite3.connect(tmp_path / "work-records.sqlite3")) as db, db:
        db.execute("CREATE TABLE records(kind TEXT,id TEXT,content TEXT)")
        db.execute("INSERT INTO records VALUES ('qobject','example','{}')")
    ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(tmp_path)})))
    for _ in range(2):
        asyncio.run(migration.upgrade_research_records(ctx))
    with closing(sqlite3.connect(tmp_path / "work-records.sqlite3")) as db:
        assert db.execute("SELECT id FROM records").fetchall() == [("example",)]
        assert db.execute("SELECT COUNT(*) FROM edit_journal").fetchone() == (0,)
    assert source.read_text(encoding="utf-8") == "alpha = 1"


def test_archive_failure_preserves_corrupt_database_and_unverified_originals(tmp_path):
    data, user = tmp_path / "data", tmp_path / "user"
    source = _original(data)
    path = data / "library2" / "library.sqlite3"
    path.parent.mkdir()
    path.write_bytes(b"damaged sqlite")
    with pytest.raises(sqlite3.DatabaseError):
        migration.run_v03_archival_upgrade(data, user)
    assert path.read_bytes() == b"damaged sqlite" and source.exists()
    assert not (user / migration.ARCHIVE_DIR_NAME).exists()


def test_partial_manifest_and_cleanup_interruption_protect_bad_files(tmp_path, monkeypatch):
    data, user = tmp_path / "data", tmp_path / "user"
    source = _original(data)
    invalid = source.with_name("notes.ipynb")
    invalid.write_bytes(b"malformed")
    unknown = data / "qruns" / "experiment" / "unknown.dat"
    unknown.parent.mkdir(parents=True)
    unknown.write_bytes(b"unindexed")
    frozen = unknown.with_name("strategy.py")
    frozen.write_bytes(b"my frozen script")
    original = type(source).unlink

    def interrupt(path, *args, **kwargs):
        if path == source:
            raise InterruptedError
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(source), "unlink", interrupt)
        with pytest.raises(InterruptedError):
            migration.run_v03_archival_upgrade(data, user)
    assert source.exists() and invalid.exists()
    manifest = user / migration.ARCHIVE_DIR_NAME / "manifest.json"
    content = manifest.read_bytes()
    manifest.write_bytes(b'{"formatVersion":3}')
    with pytest.raises(ValueError, match="Incomplete"):
        migration.run_v03_archival_upgrade(data, user)
    assert source.exists()
    manifest.write_bytes(content)
    migration.run_v03_archival_upgrade(data, user)
    assert invalid.read_bytes() == b"malformed"
    assert next((data / "retained-v0.3").rglob("unknown.dat")).read_bytes() == b"unindexed"
    assert next(user.rglob("strategy.py")).read_bytes() == b"my frozen script"


def _make_junction(link: Path, target: Path) -> None:
    import os
    import subprocess

    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


def test_archival_succeeds_under_ancestor_junction_and_blocks_inside_tree_junction(tmp_path):
    real_root = tmp_path / "real_root"
    data = real_root / "data"
    user = real_root / "user"
    _original(data)
    ancestor = tmp_path / "ancestor_link"
    _make_junction(ancestor, real_root)
    try:
        res = migration.run_v03_archival_upgrade(ancestor / "data", ancestor / "user")
        assert res["manifest"]["skipped"] == []
        assert next((user / migration.ARCHIVE_DIR_NAME).rglob("alpha.py")).read_text(encoding="utf-8") == "alpha = 1"

        # Inside-tree junction pointing outside data MUST still be rejected.
        data2 = tmp_path / "data2"
        user2 = tmp_path / "user2"
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.py").write_text("secret = 1", encoding="utf-8")
        (data2 / "objects").mkdir(parents=True)
        inside_link = data2 / "objects" / "linked_obj"
        _make_junction(inside_link, outside)
        try:
            with pytest.raises(ValueError, match="Linked archive"):
                migration.run_v03_archival_upgrade(data2, user2)
        finally:
            if inside_link.exists() or inside_link.is_symlink():
                inside_link.rmdir() if inside_link.is_dir() else inside_link.unlink()
    finally:
        if ancestor.exists() or ancestor.is_symlink():
            ancestor.rmdir() if ancestor.is_dir() else ancestor.unlink()


def test_snapshot_sequences_skips_null_version_in_trigger_facts(tmp_path):
    lib_dir = tmp_path / "library"
    lib_dir.mkdir(parents=True)
    lib_db = lib_dir / "library.sqlite3"
    with closing(sqlite3.connect(lib_db)) as db, db:
        db.execute("CREATE TABLE items(id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)")
        db.execute("CREATE TABLE versions(id TEXT PRIMARY KEY, item_id TEXT NOT NULL, version INTEGER NOT NULL, meta TEXT NOT NULL)")
        db.execute("INSERT INTO items VALUES ('si_1', 'Sig', 'signal', 1, 1)")
        db.execute("INSERT INTO versions VALUES ('sv_1', 'si_1', 1, '{}')")
    work_db = tmp_path / "work-records.sqlite3"
    with closing(sqlite3.connect(work_db)) as db, db:
        db.execute("CREATE TABLE quant_trigger_facts(event_id TEXT, value TEXT)")
        db.execute(
            "INSERT INTO quant_trigger_facts VALUES ('snapshot:bad:published', ?)",
            (json.dumps({"payload": {"itemId": "si_1", "version": None}}),),
        )
        db.execute(
            "INSERT INTO quant_trigger_facts VALUES ('snapshot:ok:published', ?)",
            (json.dumps({"payload": {"itemId": "si_1", "version": 5}}),),
        )
    ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(tmp_path)})))
    asyncio.run(migration.snapshot_sequences(ctx))
    with closing(sqlite3.connect(lib_db)) as db:
        assert db.execute("SELECT last_version FROM items WHERE id='si_1'").fetchone() == (5,)
