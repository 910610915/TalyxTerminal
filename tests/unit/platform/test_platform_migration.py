"""Unit and integration tests for SDK migration hooks and Host configuration migration engine."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import sqlite3
import stat
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest
from talyx_sdk.contract import build
from talyx_sdk.declare import Module
from talyx_sdk.errors import ContractError
from talyx_sdk.migration import backup_sqlite

from host.app import PLATFORM_FORMAT, Host, HostConfig
from host.migration import JOURNAL_NAME, PENDING_NAME, PROFILE_NAME, recover_interrupted_swap
from host.migration.archive import build_archive_zip, inspect_and_stage_zip, parse_format_version
from host.migration.swap import (
    BACKUPS_DIR_NAME,
    _move_into_place,
    check_disk_space_for_roots,
    cleanup_rollback_artifacts,
    execute_atomic_swap,
    prune_old_backups,
    rollback_from_journal,
)
from host.module_packages import rename_with_retry
from host.secrets import MemorySecrets


def _write_test_module(
    root: Path,
    mod_id: str,
    *,
    name: str | None = None,
    requires: dict | None = None,
    backend_code: str,
) -> Path:
    mod_dir = root / mod_id
    (mod_dir / "backend").mkdir(parents=True, exist_ok=True)
    (mod_dir / "public").mkdir(parents=True, exist_ok=True)
    (mod_dir / "__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "backend" / "__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "backend" / "entry.py").write_text(backend_code, encoding="utf-8")
    manifest = {
        "manifestVersion": 5,
        "id": mod_id,
        "name": name or mod_id.title(),
        "version": "1.0.0",
        "description": f"Test module {mod_id}",
        "entries": {"backend": "backend.entry"},
        **({"requires": requires} if requires else {}),
    }
    (mod_dir / "talyx.module.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Build contract.json directly from the written module entry
    import importlib.util

    sys_path_added = False
    parent = str(root.resolve())
    if parent not in sys.path:
        sys.path.insert(0, parent)
        sys_path_added = True
    try:
        spec = importlib.util.spec_from_file_location(f"_migtest_{mod_id}_{id(mod_dir)}", mod_dir / "backend" / "entry.py")
        assert spec and spec.loader
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)
        contract = build(loaded.module)
    finally:
        if sys_path_added:
            sys.path.remove(parent)
    (mod_dir / "public" / "contract.json").write_text(json.dumps(contract, indent=1), encoding="utf-8")
    return mod_dir


async def _wait_ready(host: Host, module_id: str, timeout: float = 20.0) -> None:
    proc = host.supervisor.processes[module_id]
    await asyncio.wait_for(proc.ready_event.wait(), timeout)
    assert proc.state == "ready", proc.problem


async def _wait_task(host: Host, task_id: str, timeout: float = 30.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        task = host.tasks.get(task_id)
        if task["state"] != "running":
            return task
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError(f"Task {task_id} did not finish in {timeout}s")
        await asyncio.sleep(0.05)


def test_sdk_on_migration_validation_and_contract():
    mod = Module("demo")
    with pytest.raises(TypeError, match="async"):
        mod.on_migration(inspect_export=lambda ctx: {})  # type: ignore[arg-type]

    async def noop(*_args):
        return {}

    with pytest.raises(ValueError, match="data/' or 'user/"):
        mod.on_migration(inspect_export=noop, replace_paths=["bad/path"])

    with pytest.raises(ValueError, match="overlaps"):
        mod.on_migration(
            inspect_export=noop,
            replace_paths=["data/db.sqlite"],
            preserve_paths=["data/db.sqlite"],
        )

    with pytest.raises(ValueError, match="overlaps"):
        mod.on_migration(
            inspect_export=noop,
            extra_replace_paths={"heavy": ["data/cache/items"]},
            preserve_paths=["data/cache"],
        )

    with pytest.raises(ValueError, match="overlap"):
        mod.on_migration(
            inspect_export=noop,
            replace_paths=["data/dir", "data/dir/sub"],
        )

    with pytest.raises(ValueError, match="overlap"):
        mod.on_migration(
            inspect_export=noop,
            replace_paths=["data/dir"],
            extra_replace_paths={"heavy": ["data/dir/sub"]},
        )

    mod.on_migration(
        inspect_export=noop,
        export_bundle=noop,
        inspect_import=noop,
        post_import=noop,
        replace_paths=["data/state.sqlite", "user/rules"],
        preserve_paths=["data/cache"],
        extra_replace_paths={"archive": ["data/history.sqlite"]},
        workspace_light_paths=["RULES.md", "skills"],
    )
    contract = build(mod)
    assert contract["migration"] == {
        "formatVersion": 1,
        "replacePaths": ["data/state.sqlite", "user/rules"],
        "preservePaths": ["data/cache"],
        "extraReplacePaths": {"archive": ["data/history.sqlite"]},
        "workspaceLightPaths": ["RULES.md", "skills"],
    }


def test_archive_safety_rejects_traversal_symlink_reserved_collision_and_tamper(tmp_path: Path):
    base = tmp_path / "good"
    (base / "platform").mkdir(parents=True)
    (base / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
    good_zip = tmp_path / "good.zip"
    build_archive_zip(base, {"platformFormatVersion": 2, "modules": {}, "includedPlatformExtras": []}, good_zip)

    # Valid archive unpacks cleanly
    profile, unpacked = inspect_and_stage_zip(good_zip, tmp_path / "stage_ok")
    assert profile["schemaVersion"] == 1
    assert unpacked > 0

    # 1. Tampered SHA-256
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(good_zip, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info)
            if info.filename == "platform/settings.json":
                data = b'{"global":{"tampered":true}}'
            zout.writestr(info, data)
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(tampered, tmp_path / "stage_tampered")
    assert exc.value.code == "invalid_input"

    # 2. Path traversal
    trav = tmp_path / "trav.zip"
    with zipfile.ZipFile(trav, "w") as zout:
        zout.writestr("../escape.txt", b"boom")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(trav, tmp_path / "stage_trav")
    assert exc.value.code == "invalid_input"

    # 3. Symbolic link
    sym = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym, "w") as zout:
        info = zipfile.ZipInfo("platform/link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zout.writestr(info, b"/etc/passwd")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(sym, tmp_path / "stage_sym")
    assert exc.value.code == "invalid_input"

    # 4. Windows reserved name
    res = tmp_path / "reserved.zip"
    with zipfile.ZipFile(res, "w") as zout:
        zout.writestr("platform/CON.txt", b"x")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(res, tmp_path / "stage_res")
    assert exc.value.code == "invalid_input"

    # 5. Case collision
    col = tmp_path / "collision.zip"
    h = hashlib.sha256(b"a").hexdigest()
    with zipfile.ZipFile(col, "w") as zout:
        zout.writestr("platform/Note.txt", b"a")
        zout.writestr("platform/note.txt", b"a")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {"platform/Note.txt": h, "platform/note.txt": h}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(col, tmp_path / "stage_col")
    assert exc.value.code == "invalid_input"

    # 6. Newer schemaVersion -> data_too_new
    newer = tmp_path / "newer.zip"
    with zipfile.ZipFile(newer, "w") as zout:
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 99, "files": {}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(newer, tmp_path / "stage_newer")
    assert exc.value.code == "data_too_new"


def test_prune_old_backups_keeps_five(tmp_path: Path):
    for i in range(8):
        (tmp_path / f"pre-import-2026010{i}-000000.zip").write_bytes(b"zip")
    prune_old_backups(tmp_path, keep=5)
    remaining = sorted(p.name for p in tmp_path.glob("pre-import-*.zip"))
    assert len(remaining) == 5
    assert remaining[0] == "pre-import-20260103-000000.zip"
    assert remaining[-1] == "pre-import-20260107-000000.zip"


_BASE_MOD_CODE = '''
from __future__ import annotations
import json
import sqlite3
from pathlib import Path
from talyx_sdk.declare import Model, Module
from talyx_sdk.migration import (
    ExportBundleMeta, ExportInspect, ImportInspect, MigrationExtra,
    MissingSecretItem, PostImportContext, PostImportReportPart, backup_sqlite, copy_safe_file,
)

module = Module("base_mod")
_DIRS: dict[str, str] = {}

async def _upgrade_v2(ctx) -> None:
    dirs = await ctx.platform.storage()
    data = Path(dirs["dataDir"])
    marker = data / "upgraded_from_v1.txt"
    marker.write_text("upgraded", encoding="utf-8")

module.data_format(2, {2: _upgrade_v2})

@module.on_start
async def _start(ctx):
    _DIRS.update(await ctx.platform.storage())
    data = Path(_DIRS["dataDir"])
    if (data / "fail_start.flag").exists():
        raise RuntimeError("Simulated core startup failure")
    conn = sqlite3.connect(str(data / "state.sqlite"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS items (k TEXT PRIMARY KEY, v TEXT)")
    conn.commit()
    conn.close()

async def _inspect_export(ctx) -> ExportInspect:
    data = Path(_DIRS["dataDir"])
    heavy = data / "heavy.bin"
    extras = []
    if heavy.is_file():
        extras.append(MigrationExtra(id="heavy_blob", title="Heavy blob", estimatedBytes=heavy.stat().st_size))
    return ExportInspect(summary="Base state", estimatedBytes=1024, extras=extras)

async def _export_bundle(ctx, dest_dir: Path, selected_extras: list[str]) -> ExportBundleMeta:
    data = Path(_DIRS["dataDir"])
    backup_sqlite(data / "state.sqlite", dest_dir / "data" / "state.sqlite")
    included = []
    if "heavy_blob" in selected_extras and (data / "heavy.bin").is_file():
        copy_safe_file(data / "heavy.bin", dest_dir / "data" / "heavy.bin")
        included.append("heavy_blob")
    return ExportBundleMeta(summary="Base state", includedExtras=included, metadata={"tag": "from-source"})

async def _inspect_import(ctx, src_dir: Path, meta: dict) -> ImportInspect:
    fv = int(meta.get("formatVersion", 1))
    return ImportInspect(compatible=True, summary="Base import", formatVersion=fv, currentFormatVersion=2, willUpgrade=fv < 2)

async def _post_import(ctx, context: PostImportContext) -> PostImportReportPart:
    data = Path(_DIRS["dataDir"])
    order_log = data.parent / "post_import_order.log"
    with order_log.open("a", encoding="utf-8") as fh:
        fh.write("base_mod\\n")
    (data / "post_ctx.json").write_text(json.dumps(context.model_dump(mode="json")), encoding="utf-8")
    return PostImportReportPart(
        missingSecrets=[MissingSecretItem(title="Base API Key", detail="Re-enter key", settingsTarget="base_mod.keys")],
    )

module.on_migration(
    inspect_export=_inspect_export,
    export_bundle=_export_bundle,
    inspect_import=_inspect_import,
    post_import=_post_import,
    replace_paths=["data/state.sqlite"],
    preserve_paths=["data/local_cache.bin"],
    extra_replace_paths={"heavy_blob": ["data/heavy.bin"]},
    workspace_light_paths=["NOTES.md", "rules"],
)
'''

_DEP_MOD_CODE = '''
from __future__ import annotations
from pathlib import Path
from talyx_sdk.declare import Module
from talyx_sdk.migration import (
    ExportBundleMeta, ExportInspect, PausedItem, PostImportContext, PostImportReportPart, copy_safe_file,
)

module = Module("dep_mod")
_DIRS: dict[str, str] = {}

@module.on_start
async def _start(ctx):
    _DIRS.update(await ctx.platform.storage())

async def _inspect_export(ctx) -> ExportInspect:
    return ExportInspect(summary="Dep config", estimatedBytes=256)

async def _export_bundle(ctx, dest_dir: Path, selected_extras: list[str]) -> ExportBundleMeta:
    user = Path(_DIRS["userDir"])
    if (user / "prefs.json").is_file():
        copy_safe_file(user / "prefs.json", dest_dir / "user" / "prefs.json")
    return ExportBundleMeta(summary="Dep config")

async def _post_import(ctx, context: PostImportContext) -> PostImportReportPart:
    data = Path(_DIRS["dataDir"])
    order_log = data.parent / "post_import_order.log"
    with order_log.open("a", encoding="utf-8") as fh:
        fh.write("dep_mod\\n")
    return PostImportReportPart(
        pausedItems=[PausedItem(count=2, label="2 background rules paused")],
    )

module.on_migration(
    inspect_export=_inspect_export,
    export_bundle=_export_bundle,
    post_import=_post_import,
    replace_paths=["user/prefs.json"],
)
'''

_THIRD_PARTY_MOD_CODE = '''
from __future__ import annotations
from pathlib import Path
from talyx_sdk.declare import Module

module = Module("ext_plugin")

@module.on_start
async def _start(ctx):
    dirs = await ctx.platform.storage()
    if (Path(dirs["dataDir"]) / "crash_3m.flag").exists():
        raise RuntimeError("Simulated third-party startup failure")
'''


def test_full_export_import_topological_post_import_zero_secrets_and_cache_preservation(tmp_path: Path):
    asyncio.run(_test_full_export_import_topological_post_import_zero_secrets_and_cache_preservation(tmp_path))


async def _test_full_export_import_topological_post_import_zero_secrets_and_cache_preservation(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)
    _write_test_module(official_root, "dep_mod", requires={"base_mod": {}}, backend_code=_DEP_MOD_CODE)

    # ── Source machine ───────────────────────────────────────────────────
    src_data = tmp_path / "src_data"
    src_user = tmp_path / "src_user"
    src_secrets = MemorySecrets()
    src_host = Host(HostConfig(data_dir=src_data, user_dir=src_user, official_root=official_root, secrets_store=src_secrets, signal_port=0))
    await src_host.start()
    try:
        await _wait_ready(src_host, "base_mod")
        await _wait_ready(src_host, "dep_mod")

        # Populate secrets (MUST NEVER appear in exported ZIP)
        notif_secret = "https://discord.com/api/webhooks/123456/SUPER_SECRET_DISCORD_TOKEN_999"
        await src_host.notifications.configure({
            "operation": "save",
            "channelId": None,
            "expectedRevision": None,
            "kind": "discord",
            "name": "Ops Discord",
            "enabled": True,
            "settings": {},
            "credentials": {"webhook": notif_secret},
        })
        created_sig = await src_host.signals.configure({
            "operation": "create",
            "name": "TV Hook",
            "kind": "webhook",
            "enabled": True,
            "authMode": "header",
        })
        sig_secret = created_sig["secret"]
        assert sig_secret and len(sig_secret) > 12

        # Populate source workspace with mandatory light files, big personal file, and excluded cache dirs
        ws = await src_host.workspaces.open({"name": "Alpha Desk"})
        ws_id = ws["workspaceId"]
        ws_folder = Path((await src_host.workspaces.folder(ws_id))["path"])
        (ws_folder / "NOTES.md").write_text("# My trading notes", encoding="utf-8")
        (ws_folder / "rules").mkdir()
        (ws_folder / "rules" / "risk.md").write_text("Keep risk low", encoding="utf-8")
        (ws_folder / "big_report.pdf").write_bytes(b"P" * 4096)
        (ws_folder / "__pycache__").mkdir()
        (ws_folder / "__pycache__" / "junk.pyc").write_bytes(b"junk")
        await src_host.workspaces.save(
            {
                "name": "Alpha Desk",
                "workspace": {
                    "version": 6,
                    "panels": [],
                    "activePanelId": None,
                    "layout": {"grid": {}, "panels": {}},
                },
            },
            ws_id,
        )

        # Populate another workspace bound to an external folder that will not exist on target
        ext_ws = await src_host.workspaces.open({"name": "External Desk"})
        ext_ws_id = ext_ws["workspaceId"]
        missing_ext_dir = tmp_path / "external_bound_only_on_source"
        missing_ext_dir.mkdir()
        await src_host.workspaces.set_folder(ext_ws_id, str(missing_ext_dir))
        await src_host.workspaces.save(
            {
                "name": "External Desk",
                "workspace": {
                    "version": 6,
                    "panels": [],
                    "activePanelId": None,
                    "layout": {"grid": {}, "panels": {}},
                },
            },
            ext_ws_id,
        )

        # Populate module DB, preserved local cache, optional heavy file, and dep_mod user prefs
        src_mod_db = src_data / "modules" / "base_mod" / "state.sqlite"
        conn = sqlite3.connect(str(src_mod_db))
        conn.execute("INSERT OR REPLACE INTO items VALUES ('key', 'from_source')")
        conn.commit()
        conn.close()
        (src_data / "modules" / "base_mod" / "local_cache.bin").write_bytes(b"SRC_CACHE_DO_NOT_EXPORT")
        (src_data / "modules" / "base_mod" / "heavy.bin").write_bytes(b"H" * 2048)
        (src_user / "module-files" / "dep_mod" / "prefs.json").write_text('{"theme":"amber"}', encoding="utf-8")

        # 1. Inspect export
        inspect = await src_host.migration.inspect_export()
        assert inspect["workspaceCount"] == 2
        assert inspect["notificationChannelCount"] == 1
        assert inspect["signalChannelCount"] == 1
        extra_keys = {(e["owner"], e["id"]) for e in inspect["extras"]}
        assert ("platform", "workspace_files") in extra_keys
        assert ("base_mod", "heavy_blob") in extra_keys

        # 2. Export WITHOUT optional extras
        export_zip = tmp_path / "export-light.zip"
        caller = {"origin": "user", "module": None, "workspaceId": None}
        task_info = await src_host.internal.call(
            caller, "platform.migration.export", {"outputPath": str(export_zip), "selectedExtras": {}}
        )
        done = await _wait_task(src_host, task_info["taskId"])
        assert done["state"] == "completed", done
        assert export_zip.is_file()

        # Verify ZERO secrets anywhere inside the exported archive & verify cache/heavy excluded
        with zipfile.ZipFile(export_zip, "r") as zf:
            names = set(zf.namelist())
            assert PROFILE_NAME in names
            assert "modules/base_mod/data/state.sqlite" in names
            assert "modules/dep_mod/user/prefs.json" in names
            assert "modules/base_mod/data/local_cache.bin" not in names
            assert "modules/base_mod/data/heavy.bin" not in names
            assert any(n.endswith("/NOTES.md") for n in names)
            assert any(n.endswith("/rules/risk.md") for n in names)
            assert not any("big_report.pdf" in n for n in names)
            assert not any("__pycache__" in n for n in names)
            for member in zf.namelist():
                raw = zf.read(member)
                assert notif_secret.encode("utf-8") not in raw
                assert sig_secret.encode("utf-8") not in raw
    finally:
        await src_host.close()

    # Remove external bound dir so target machine sees it as missing
    missing_ext_dir.rmdir()

    # ── Target machine (pre-populated with local cache & existing config) ─
    dst_data = tmp_path / "dst_data"
    dst_user = tmp_path / "dst_user"
    dst_secrets = MemorySecrets()
    dst_host = Host(HostConfig(data_dir=dst_data, user_dir=dst_user, official_root=official_root, secrets_store=dst_secrets, signal_port=0))
    await dst_host.start()
    try:
        await _wait_ready(dst_host, "base_mod")
        await _wait_ready(dst_host, "dep_mod")

        # Seed target machine's preserved local cache (MUST survive import intact!)
        dst_cache = dst_data / "modules" / "base_mod" / "local_cache.bin"
        dst_cache.write_bytes(b"TARGET_LOCAL_CACHE_KEEP_ME")
        # Also create stale WAL file on target to ensure swap clears sidecars
        (dst_data / "modules" / "base_mod" / "state.sqlite-wal").write_bytes(b"stale-wal-bytes")

        # 3. Inspect import on target
        preview = await dst_host.migration.inspect_import(str(export_zip))
        assert preview["compatible"] is True
        assert preview["sufficientSpace"] is True
        token = preview["stagingToken"]

        # 4. Apply import (runs auto-backup + atomic swap + pending marker)
        caller = {"origin": "user", "module": None, "workspaceId": None}
        apply_task = await dst_host.internal.call(
            caller, "platform.migration.apply_import", {"stagingToken": token}
        )
        apply_done = await _wait_task(dst_host, apply_task["taskId"])
        assert apply_done["state"] == "completed", apply_done
        backup_path = Path(apply_done["result"]["backupPath"])
        assert backup_path.is_file()
        assert backup_path.parent == dst_data / "platform" / BACKUPS_DIR_NAME
    finally:
        await dst_host.close()

    # ── Reboot target Host -> runs post_import in topological order ──────
    rebooted = Host(HostConfig(data_dir=dst_data, user_dir=dst_user, official_root=official_root, secrets_store=dst_secrets, signal_port=0))
    await rebooted.start()
    try:
        # Verify topological order: base_mod MUST run before dep_mod
        order_lines = (dst_data / "modules" / "post_import_order.log").read_text(encoding="utf-8").splitlines()
        assert order_lines == ["base_mod", "dep_mod"]

        # Verify preserved target cache survived intact
        assert (dst_data / "modules" / "base_mod" / "local_cache.bin").read_bytes() == b"TARGET_LOCAL_CACHE_KEEP_ME"

        # Verify replaced DB has source machine's data
        conn = sqlite3.connect(str(dst_data / "modules" / "base_mod" / "state.sqlite"))
        row = conn.execute("SELECT v FROM items WHERE k = 'key'").fetchone()
        conn.close()
        assert row == ("from_source",)

        # Verify dep_mod user prefs migrated
        assert json.loads((dst_user / "module-files" / "dep_mod" / "prefs.json").read_text(encoding="utf-8")) == {"theme": "amber"}

        # Verify own workspace folder remapped to target userDir and light files exist
        remapped_ws_folder = Path(rebooted.workspaces.folders[ws_id])
        assert remapped_ws_folder.parent.resolve() == (dst_user / "workspaces").resolve()
        assert (remapped_ws_folder / "NOTES.md").read_text(encoding="utf-8") == "# My trading notes"
        assert (remapped_ws_folder / "rules" / "risk.md").read_text(encoding="utf-8") == "Keep risk low"
        assert not (remapped_ws_folder / "big_report.pdf").exists()

        # Verify PostImportContext received source/target paths
        post_ctx = json.loads((dst_data / "modules" / "base_mod" / "post_ctx.json").read_text(encoding="utf-8"))
        assert post_ctx["sourceDataDir"] == str(src_data.resolve())
        assert post_ctx["targetWorkspaceFolders"][ws_id] == str(remapped_ws_folder)

        # Verify PostImportReport checklist completeness & acknowledge
        report = rebooted.migration.read_last_report()
        assert report is not None
        assert report["status"] == "completed"
        assert report["acknowledged"] is False
        assert report["backupPath"] == str(backup_path)
        secret_titles = {item["title"] for item in report["missingSecrets"]}
        assert {"Base API Key", "Ops Discord", "TV Hook"} <= secret_titles
        assert any(item["oldPath"] == str(missing_ext_dir) for item in report["unboundPaths"])
        assert ext_ws_id not in rebooted.workspaces.folders
        assert any(item["count"] == 2 for item in report["pausedItems"])

        acked = rebooted.migration.acknowledge_last_report()
        assert acked is not None and acked["acknowledged"] is True
    finally:
        await rebooted.close()


def test_cross_version_older_upgrades_and_newer_rejected(tmp_path: Path):
    asyncio.run(_test_cross_version_older_upgrades_and_newer_rejected(tmp_path))


async def _test_cross_version_older_upgrades_and_newer_rejected(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)

    dst_data = tmp_path / "dst_data"
    dst_user = tmp_path / "dst_user"
    host = Host(HostConfig(data_dir=dst_data, user_dir=dst_user, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await host.start()
    try:
        await _wait_ready(host, "base_mod")

        # 1. Construct archive with newer module formatVersion (99 > 2) -> rejected with data_too_new
        too_new_stage = tmp_path / "too_new_stage"
        (too_new_stage / "platform").mkdir(parents=True)
        (too_new_stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
        too_new_zip = tmp_path / "too_new.zip"
        build_archive_zip(
            too_new_stage,
            {
                "platformFormatVersion": PLATFORM_FORMAT,
                "includedPlatformExtras": [],
                "modules": {"base_mod": {"name": "Base", "formatVersion": 99, "includedExtras": []}},
            },
            too_new_zip,
        )
        with pytest.raises(ContractError) as exc:
            await host.migration.inspect_import(str(too_new_zip))
        assert exc.value.code == "data_too_new"

        # 2. Construct archive with older module formatVersion (1 < 2) + uninstalled module -> upgrades cleanly
        old_stage = tmp_path / "old_stage"
        (old_stage / "platform").mkdir(parents=True)
        (old_stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
        (old_stage / "platform" / "workspaces.json").write_text('{"opened":{},"folders":{}}', encoding="utf-8")
        (old_stage / "modules" / "base_mod" / "data").mkdir(parents=True)
        conn = sqlite3.connect(str(old_stage / "modules" / "base_mod" / "data" / "state.sqlite"))
        conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO items VALUES ('v', 'old_v1')")
        conn.commit()
        conn.close()
        old_zip = tmp_path / "old_v1.zip"
        build_archive_zip(
            old_stage,
            {
                "platformFormatVersion": 1,
                "includedPlatformExtras": [],
                "modules": {
                    "base_mod": {"name": "Base", "formatVersion": 1, "includedExtras": []},
                    "ghost_mod": {"name": "Ghost Module", "formatVersion": 1, "includedExtras": []},
                },
            },
            old_zip,
        )
        preview = await host.migration.inspect_import(str(old_zip))
        assert preview["compatible"] is True
        assert preview["willUpgradePlatform"] is True
        base_preview = next(m for m in preview["modules"] if m["id"] == "base_mod")
        assert base_preview["willUpgrade"] is True
        assert base_preview["status"] == "upgrade"
        assert any(s["id"] == "ghost_mod" for s in preview["skippedModules"])

        task_info = await host.internal.call(
            {"origin": "user", "module": None, "workspaceId": None},
            "platform.migration.apply_import",
            {"stagingToken": preview["stagingToken"]},
        )
        done = await _wait_task(host, task_info["taskId"])
        assert done["state"] == "completed", done
    finally:
        await host.close()

    # Reboot and verify format upgrade ran (v1 -> v2) and data is readable
    rebooted = Host(HostConfig(data_dir=dst_data, user_dir=dst_user, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await rebooted.start()
    try:
        assert (dst_data / "modules" / "base_mod" / "upgraded_from_v1.txt").read_text(encoding="utf-8") == "upgraded"
        fmt = json.loads((dst_data / "modules" / "base_mod" / "format.json").read_text(encoding="utf-8"))
        assert fmt["version"] == 2
        conn = sqlite3.connect(str(dst_data / "modules" / "base_mod" / "state.sqlite"))
        assert conn.execute("SELECT v FROM items WHERE k = 'v'").fetchone() == ("old_v1",)
        conn.close()
    finally:
        await rebooted.close()


def test_core_startup_failure_rolls_back_both_data_and_user_dirs(tmp_path: Path):
    asyncio.run(_test_core_startup_failure_rolls_back_both_data_and_user_dirs(tmp_path))


async def _test_core_startup_failure_rolls_back_both_data_and_user_dirs(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)
    _write_test_module(official_root, "dep_mod", requires={"base_mod": {}}, backend_code=_DEP_MOD_CODE)

    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    secrets = MemorySecrets()

    # Initial working state on target machine
    host = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=secrets, signal_port=0))
    await host.start()
    try:
        await _wait_ready(host, "base_mod")
        await _wait_ready(host, "dep_mod")
        conn = sqlite3.connect(str(data_dir / "modules" / "base_mod" / "state.sqlite"))
        conn.execute("INSERT OR REPLACE INTO items VALUES ('origin', 'original_data')")
        conn.commit()
        conn.close()
        (user_dir / "module-files" / "dep_mod" / "prefs.json").write_text('{"origin":"original_user"}', encoding="utf-8")

        # Craft an archive that replaces data & user AND triggers a core module startup crash
        bad_stage = tmp_path / "bad_stage"
        (bad_stage / "platform").mkdir(parents=True)
        (bad_stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
        (bad_stage / "platform" / "workspaces.json").write_text('{"opened":{},"folders":{}}', encoding="utf-8")
        (bad_stage / "modules" / "base_mod" / "data").mkdir(parents=True)
        conn2 = sqlite3.connect(str(bad_stage / "modules" / "base_mod" / "data" / "state.sqlite"))
        conn2.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
        conn2.execute("INSERT INTO items VALUES ('origin', 'broken_import')")
        conn2.commit()
        conn2.close()
        (bad_stage / "modules" / "dep_mod" / "user").mkdir(parents=True)
        (bad_stage / "modules" / "dep_mod" / "user" / "prefs.json").write_text('{"origin":"broken_user"}', encoding="utf-8")

        bad_zip = tmp_path / "bad.zip"
        build_archive_zip(
            bad_stage,
            {
                "platformFormatVersion": PLATFORM_FORMAT,
                "includedPlatformExtras": [],
                "modules": {
                    "base_mod": {"name": "Base", "formatVersion": 2, "includedExtras": []},
                    "dep_mod": {"name": "Dep", "formatVersion": 1, "includedExtras": []},
                },
            },
            bad_zip,
        )
        preview = await host.migration.inspect_import(str(bad_zip))
        task_info = await host.internal.call(
            {"origin": "user", "module": None, "workspaceId": None},
            "platform.migration.apply_import",
            {"stagingToken": preview["stagingToken"]},
        )
        done = await _wait_task(host, task_info["taskId"])
        assert done["state"] == "completed", done
    finally:
        await host.close()

    # Place crash flag right before reboot to simulate core module startup failure on the swapped data
    (data_dir / "modules" / "base_mod" / "fail_start.flag").write_text("crash", encoding="utf-8")

    # Reboot -> core failure triggers full rollback of BOTH dataDir and userDir AND restarts original modules
    rebooted = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=secrets, signal_port=0))
    await rebooted.start()
    try:
        # Remove crash flag only after observing rollback already restored clean data & restarted modules
        report = rebooted.migration.read_last_report()
        assert report is not None
        assert report["status"] == "rolled_back"
        assert report["error"]

        # Original dataDir and userDir were BOTH restored!
        conn = sqlite3.connect(str(data_dir / "modules" / "base_mod" / "state.sqlite"))
        assert conn.execute("SELECT v FROM items WHERE k = 'origin'").fetchone() == ("original_data",)
        conn.close()
        assert json.loads((user_dir / "module-files" / "dep_mod" / "prefs.json").read_text(encoding="utf-8")) == {"origin": "original_user"}

        # Rollback directories were cleaned up
        assert not list(data_dir.glob(".migration-rollback-*"))
        assert not list(user_dir.glob(".migration-rollback-*"))
    finally:
        (data_dir / "modules" / "base_mod" / "fail_start.flag").unlink(missing_ok=True)
        await rebooted.close()


def test_third_party_module_failure_disables_only_3m_without_rollback(tmp_path: Path):
    asyncio.run(_test_third_party_module_failure_disables_only_3m_without_rollback(tmp_path))


async def _test_third_party_module_failure_disables_only_3m_without_rollback(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)

    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    secrets = MemorySecrets()

    # Build a third-party module staged inside an archive with third_party_modules extra
    stage = tmp_path / "with_3m_stage"
    (stage / "platform" / "installed-modules").mkdir(parents=True)
    _write_test_module(stage / "platform" / "installed-modules", "ext_plugin", name="Ext Plugin", backend_code=_THIRD_PARTY_MOD_CODE)
    (stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
    (stage / "platform" / "workspaces.json").write_text('{"opened":{},"folders":{}}', encoding="utf-8")
    (stage / "modules" / "base_mod" / "data").mkdir(parents=True)
    conn = sqlite3.connect(str(stage / "modules" / "base_mod" / "data" / "state.sqlite"))
    conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO items VALUES ('ok', 'official_persisted')")
    conn.commit()
    conn.close()

    zip_3m = tmp_path / "with_3m.zip"
    build_archive_zip(
        stage,
        {
            "platformFormatVersion": PLATFORM_FORMAT,
            "includedPlatformExtras": ["third_party_modules"],
            "modules": {"base_mod": {"name": "Base", "formatVersion": 2, "includedExtras": []}},
            "thirdPartyModules": [{"id": "ext_plugin", "name": "Ext Plugin", "version": "1.0.0", "includedSource": True}],
        },
        zip_3m,
    )

    host = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=secrets, signal_port=0))
    await host.start()
    try:
        await _wait_ready(host, "base_mod")
        preview = await host.migration.inspect_import(str(zip_3m))
        assert preview["containsThirdPartySource"] is True

        # Must reject when acceptThirdPartyWarning is False
        caller = {"origin": "user", "module": None, "workspaceId": None}
        task_refused = await host.internal.call(
            caller, "platform.migration.apply_import", {"stagingToken": preview["stagingToken"], "acceptThirdPartyWarning": False}
        )
        res_refused = await _wait_task(host, task_refused["taskId"])
        assert res_refused["state"] == "failed"
        assert res_refused["error"]["code"] == "invalid_input"

        # Succeeds when acceptThirdPartyWarning is True
        task_ok = await host.internal.call(
            caller, "platform.migration.apply_import", {"stagingToken": preview["stagingToken"], "acceptThirdPartyWarning": True}
        )
        res_ok = await _wait_task(host, task_ok["taskId"])
        assert res_ok["state"] == "completed", res_ok
    finally:
        await host.close()

    # Force third-party module to fail on boot
    (data_dir / "modules" / "ext_plugin").mkdir(parents=True, exist_ok=True)
    (data_dir / "modules" / "ext_plugin" / "crash_3m.flag").write_text("boom", encoding="utf-8")

    rebooted = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=secrets, signal_port=0))
    await rebooted.start()
    try:
        report = rebooted.migration.read_last_report()
        assert report is not None
        assert report["status"] == "completed"  # NO rollback!
        assert any("Ext Plugin" in w for w in report["warnings"])
        assert rebooted.catalog.modules["ext_plugin"].enabled is False
        assert "ext_plugin" in rebooted.catalog.disabled
        # Official config took full effect
        conn = sqlite3.connect(str(data_dir / "modules" / "base_mod" / "state.sqlite"))
        assert conn.execute("SELECT v FROM items WHERE k = 'ok'").fetchone() == ("official_persisted",)
        conn.close()
    finally:
        await rebooted.close()


def test_backup_sqlite_clears_preexisting_target_wal(tmp_path: Path):
    src = tmp_path / "src.sqlite"
    conn = sqlite3.connect(str(src))
    conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO items VALUES ('a', 'fresh')")
    conn.commit()
    conn.close()

    dst = tmp_path / "dst.sqlite"
    dst_conn = sqlite3.connect(str(dst))
    dst_conn.execute("PRAGMA journal_mode=WAL")
    dst_conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
    dst_conn.execute("INSERT INTO items VALUES ('a', 'stale')")
    dst_conn.commit()
    dst_conn.close()
    Path(str(dst) + "-wal").write_bytes(b"corrupt-stale-wal-header")
    Path(str(dst) + "-shm").write_bytes(b"corrupt-stale-shm-header")

    backup_sqlite(src, dst)
    assert not Path(str(dst) + "-wal").exists()
    assert not Path(str(dst) + "-shm").exists()
    verify = sqlite3.connect(str(dst))
    assert verify.execute("SELECT v FROM items WHERE k = 'a'").fetchone() == ("fresh",)
    verify.close()


def test_archive_hardening_duplicates_ads_trailing_dots_corrupt_and_format_version(tmp_path: Path):
    # 1. Duplicate exact member path
    dup_zip = tmp_path / "dup.zip"
    h = hashlib.sha256(b"x").hexdigest()
    with zipfile.ZipFile(dup_zip, "w") as zout:
        zout.writestr("platform/settings.json", b"x")
        zout.writestr("platform/settings.json", b"x")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {"platform/settings.json": h}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(dup_zip, tmp_path / "stage_dup")
    assert exc.value.code == "invalid_input"

    # 2. NTFS alternate data stream ':'
    ads_zip = tmp_path / "ads.zip"
    with zipfile.ZipFile(ads_zip, "w") as zout:
        zout.writestr("platform/file.txt:hidden", b"x")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(ads_zip, tmp_path / "stage_ads")
    assert exc.value.code == "invalid_input"

    # 3. Trailing dot/space segment
    trail_zip = tmp_path / "trail.zip"
    with zipfile.ZipFile(trail_zip, "w") as zout:
        zout.writestr("platform/bad. ", b"x")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(trail_zip, tmp_path / "stage_trail")
    assert exc.value.code == "invalid_input"

    # 4. Encrypted entry (raises RuntimeError in zipfile) -> clean ContractError("invalid_input")
    enc_zip = tmp_path / "enc.zip"
    with zipfile.ZipFile(enc_zip, "w") as zout:
        info = zipfile.ZipInfo("platform/settings.json")
        info.flag_bits |= 0x1  # encrypted flag
        zout.writestr(info, b"secret")
        zout.writestr(PROFILE_NAME, json.dumps({"schemaVersion": 1, "files": {"platform/settings.json": h}}))
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(enc_zip, tmp_path / "stage_enc")
    assert exc.value.code == "invalid_input"

    # 5. parse_format_version rejects bool, string, 0, negative
    assert parse_format_version(2, "platform") == 2
    for bad in (True, False, "2", 0, -1, 1.5, None):
        with pytest.raises(ContractError) as exc:
            parse_format_version(bad, "platform")
        assert exc.value.code == "invalid_input"


def test_swap_edge_cases_cross_volume_empty_dir_rollback_preservation_and_journal_order(tmp_path: Path):
    # 1. Cross-volume _move_into_place handles empty directories cleanly and rename_with_retry fails fast on EXDEV
    empty_src = tmp_path / "empty_src"
    empty_src.mkdir()
    dst_dir = tmp_path / "empty_dst"
    with mock.patch("host.migration.swap.rename_with_retry", side_effect=[OSError(errno.EXDEV, "cross-device"), None]) as mocked:
        _move_into_place(empty_src, dst_dir)
        assert mocked.call_count == 2
    assert not empty_src.exists()
    with mock.patch("host.module_packages.time.sleep") as sleep_mock:
        with pytest.raises(OSError):
            rename_with_retry(tmp_path / "does_not_exist_src", tmp_path / "unused_dst")
        assert sleep_mock.call_count == 0

    # 2. rollback_from_journal preserves journal & rollback dir when one restore step fails
    data_dir = tmp_path / "rb_data"
    (data_dir / "platform").mkdir(parents=True)
    rb_dir = data_dir / ".migration-rollback-abc"
    rb_file = rb_dir / "data" / "00000_settings.json"
    rb_file.parent.mkdir(parents=True)
    rb_file.write_text("original", encoding="utf-8")
    journal_path = data_dir / "platform" / JOURNAL_NAME
    journal_path.write_text(
        json.dumps({
            "token": "abc",
            "backupPath": str(tmp_path / "bak.zip"),
            "dataRollbackDir": str(rb_dir),
            "userRollbackDir": str(rb_dir),
            "entries": [{
                "target": str(data_dir / "platform" / "settings.json"),
                "rollback": str(rb_file),
                "existed": True,
                "volume": "data",
            }],
        }),
        encoding="utf-8",
    )
    with mock.patch("host.migration.swap.rename_with_retry", side_effect=PermissionError("locked")):
        rollback_from_journal(journal_path)
    assert journal_path.is_file()
    assert rb_file.is_file()

    # 3. cleanup_rollback_artifacts removes JOURNAL_NAME before PENDING_NAME
    clean_data = tmp_path / "clean_data"
    (clean_data / "platform").mkdir(parents=True)
    j = clean_data / "platform" / JOURNAL_NAME
    p = clean_data / "platform" / PENDING_NAME
    j.write_text("{}", encoding="utf-8")
    p.write_text("{}", encoding="utf-8")
    unlinked: list[str] = []
    real_unlink = Path.unlink

    def track_unlink(self: Path, missing_ok: bool = False) -> None:
        unlinked.append(self.name)
        real_unlink(self, missing_ok=missing_ok)

    with mock.patch.object(Path, "unlink", track_unlink):
        cleanup_rollback_artifacts({"journalPath": str(j), "dataRollbackDir": "", "userRollbackDir": ""}, clean_data)
    assert unlinked.index(JOURNAL_NAME) < unlinked.index(PENDING_NAME)

    # 4. recover_interrupted_swap produces report with completedAt
    rec_data = tmp_path / "rec_data"
    (rec_data / "platform").mkdir(parents=True)
    rec_j = rec_data / "platform" / JOURNAL_NAME
    rec_j.write_text(json.dumps({"token": "t", "backupPath": "bak.zip", "dataRollbackDir": "", "userRollbackDir": "", "entries": []}), encoding="utf-8")
    report = recover_interrupted_swap(rec_data)
    assert report is not None
    assert report["status"] == "rolled_back"
    assert isinstance(report["completedAt"], str) and report["completedAt"]

    # 5. check_disk_space_for_roots checks both roots when on distinct devices
    r1 = tmp_path / "vol1"
    r2 = tmp_path / "vol2"
    r1.mkdir()
    r2.mkdir()
    fake_stats = {r1: mock.Mock(st_dev=1), r2: mock.Mock(st_dev=2)}
    with (
        mock.patch("host.migration.swap.os.stat", side_effect=lambda p, **_kw: fake_stats[p]),
        mock.patch("host.migration.swap.check_disk_space", side_effect=[(10_000, True), (100, False)]),
    ):
        free, ok = check_disk_space_for_roots((r1, r2), 500)
        assert free == 100
        assert ok is False

    # 6. Light workspace swap removes stale deleted light files while preserving user's personal files
    ws_data = tmp_path / "ws_data"
    ws_user = tmp_path / "ws_user"
    ws_stage = tmp_path / "ws_stage"
    (ws_data / "platform").mkdir(parents=True)
    target_ws = ws_user / "workspaces" / "Desk-1"
    (target_ws / "rules").mkdir(parents=True)
    (target_ws / "NOTES.md").write_text("old notes", encoding="utf-8")
    (target_ws / "rules" / "deleted_rule.md").write_text("stale", encoding="utf-8")
    (target_ws / "my_personal.pdf").write_bytes(b"keep-me")
    (ws_stage / "platform" / "workspaces-light" / "Desk-1").mkdir(parents=True)
    (ws_stage / "platform" / "workspaces-light" / "Desk-1" / "NOTES.md").write_text("new notes", encoding="utf-8")
    execute_atomic_swap(
        data_dir=ws_data,
        user_dir=ws_user,
        stage_dir=ws_stage,
        profile={
            "platformFormatVersion": PLATFORM_FORMAT,
            "includedPlatformExtras": [],
            "sourcePaths": {"ownWorkspaceFolders": {"ws1": "Desk-1"}},
            "modules": {},
        },
        module_specs={},
        backup_path=tmp_path / "bak.zip",
        skipped_modules=[],
        light_patterns=("NOTES.md", "rules"),
    )
    assert (target_ws / "NOTES.md").read_text(encoding="utf-8") == "new notes"
    assert not (target_ws / "rules" / "deleted_rule.md").exists()
    assert (target_ws / "my_personal.pdf").read_bytes() == b"keep-me"


_INCOMPATIBLE_MOD_CODE = '''
from __future__ import annotations
from pathlib import Path
from talyx_sdk.declare import Module
from talyx_sdk.migration import ExportBundleMeta, ExportInspect, ImportInspect

module = Module("incompat_mod")

async def _inspect_export(ctx) -> ExportInspect:
    return ExportInspect(summary="Ok", estimatedBytes=64)

async def _export_bundle(ctx, dest_dir: Path, selected_extras: list[str]) -> ExportBundleMeta:
    return ExportBundleMeta(summary="Ok")

async def _inspect_import(ctx, src_dir: Path, meta: dict) -> ImportInspect:
    return ImportInspect(compatible=False, summary="Incompatible", warnings=["Cannot import"])

module.on_migration(
    inspect_export=_inspect_export,
    export_bundle=_export_bundle,
    inspect_import=_inspect_import,
    replace_paths=["data/state.json"],
)
'''


def test_security_gates_compatibility_bundled_3m_validation_and_strict_export(tmp_path: Path):
    asyncio.run(_test_security_gates_compatibility_bundled_3m_validation_and_strict_export(tmp_path))


async def _test_security_gates_compatibility_bundled_3m_validation_and_strict_export(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)
    _write_test_module(official_root, "incompat_mod", backend_code=_INCOMPATIBLE_MOD_CODE)

    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    host = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await host.start()
    try:
        await _wait_ready(host, "base_mod")
        await _wait_ready(host, "incompat_mod")

        # 1. apply_import rejects staged archive flagged compatible=False by a module's inspect_import
        stage_inc = tmp_path / "stage_inc"
        (stage_inc / "platform").mkdir(parents=True)
        (stage_inc / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
        zip_inc = tmp_path / "inc.zip"
        build_archive_zip(
            stage_inc,
            {
                "platformFormatVersion": PLATFORM_FORMAT,
                "includedPlatformExtras": [],
                "modules": {"incompat_mod": {"name": "Incompat", "formatVersion": 1, "includedExtras": []}},
            },
            zip_inc,
        )
        preview = await host.migration.inspect_import(str(zip_inc))
        assert preview["compatible"] is False
        with pytest.raises(ContractError) as exc:
            await host.migration.apply_import(preview["stagingToken"])
        assert exc.value.code == "invalid_input"

        # 2. Smuggled installed-modules without declaring third_party_modules extra is rejected
        stage_smuggle = tmp_path / "stage_smuggle"
        (stage_smuggle / "platform" / "installed-modules" / "sneaky").mkdir(parents=True)
        (stage_smuggle / "platform" / "installed-modules" / "sneaky" / "x.py").write_text("1", encoding="utf-8")
        zip_smuggle = tmp_path / "smuggle.zip"
        build_archive_zip(stage_smuggle, {"platformFormatVersion": PLATFORM_FORMAT, "includedPlatformExtras": [], "modules": {}}, zip_smuggle)
        with pytest.raises(ContractError) as exc:
            await host.migration.inspect_import(str(zip_smuggle))
        assert exc.value.code == "invalid_input"

        # 3. Third-party module colliding with official module ID is rejected
        stage_col = tmp_path / "stage_col"
        (stage_col / "platform" / "installed-modules" / "base_mod").mkdir(parents=True)
        (stage_col / "platform" / "installed-modules" / "base_mod" / "a.txt").write_text("x", encoding="utf-8")
        zip_col = tmp_path / "col.zip"
        build_archive_zip(
            stage_col,
            {"platformFormatVersion": PLATFORM_FORMAT, "includedPlatformExtras": ["third_party_modules"], "modules": {}},
            zip_col,
        )
        with pytest.raises(ContractError) as exc:
            await host.migration.inspect_import(str(zip_col))
        assert exc.value.code == "invalid_input"

        # 4. Loose file inside installed-modules is rejected
        stage_loose = tmp_path / "stage_loose"
        (stage_loose / "platform" / "installed-modules").mkdir(parents=True)
        (stage_loose / "platform" / "installed-modules" / "loose.txt").write_text("x", encoding="utf-8")
        zip_loose = tmp_path / "loose.zip"
        build_archive_zip(
            stage_loose,
            {"platformFormatVersion": PLATFORM_FORMAT, "includedPlatformExtras": ["third_party_modules"], "modules": {}},
            zip_loose,
        )
        with pytest.raises(ContractError) as exc:
            await host.migration.inspect_import(str(zip_loose))
        assert exc.value.code == "invalid_input"

        # 5. Bundled 3m with dangerous replacePaths ("data/") is rejected
        stage_bad_spec = tmp_path / "stage_bad_spec"
        (stage_bad_spec / "platform" / "installed-modules" / "ext_evil").mkdir(parents=True)
        (stage_bad_spec / "platform" / "installed-modules" / "ext_evil" / "x.txt").write_text("1", encoding="utf-8")
        zip_bad_spec = tmp_path / "bad_spec.zip"
        build_archive_zip(
            stage_bad_spec,
            {
                "platformFormatVersion": PLATFORM_FORMAT,
                "includedPlatformExtras": ["third_party_modules"],
                "modules": {
                    "ext_evil": {
                        "name": "Evil",
                        "formatVersion": 1,
                        "replacePaths": ["data/"],
                        "preservePaths": [],
                        "extraReplacePaths": {},
                    }
                },
            },
            zip_bad_spec,
        )
        with pytest.raises(ContractError) as exc:
            await host.migration.inspect_import(str(zip_bad_spec))
        assert exc.value.code == "invalid_input"

        # 6. Strict export fails clearly when an enabled migration module is not running
        host.supervisor.processes["base_mod"].state = "failed"
        with pytest.raises(ContractError) as exc:
            await host.migration.export_config(str(tmp_path / "fail_export.zip"), {}, call=None)
        assert exc.value.code == "unavailable"
    finally:
        await host.close()


def test_post_import_hardening_workspace_traversal_skipped_module_and_3m_trust_flag(tmp_path: Path):
    asyncio.run(_test_post_import_hardening_workspace_traversal_skipped_module_and_3m_trust_flag(tmp_path))


async def _test_post_import_hardening_workspace_traversal_skipped_module_and_3m_trust_flag(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)
    _write_test_module(official_root, "dep_mod", requires={"base_mod": {}}, backend_code=_DEP_MOD_CODE)

    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    host = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await host.start()
    try:
        await _wait_ready(host, "base_mod")
        await _wait_ready(host, "dep_mod")

        # Disable dep_mod on target before inspecting archive; archive's modules.json re-enables dep_mod
        # AND tries to silently set thirdPartyWarningAccepted=True + traverse ownWorkspaceFolders & private_roots.
        host.catalog.modules["dep_mod"].enabled = False
        host.catalog.disabled.add("dep_mod")
        host.catalog.third_party_warning_accepted = False
        host.catalog.save_state()

        stage = tmp_path / "hard_stage"
        (stage / "platform").mkdir(parents=True)
        (stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
        (stage / "platform" / "modules.json").write_text(
            json.dumps({"disabled": [], "thirdPartyWarningAccepted": True}),
            encoding="utf-8",
        )
        (stage / "platform" / "workspaces.json").write_text(
            json.dumps({
                "opened": {},
                "folders": {
                    "ws_trav": str(user_dir / "workspaces" / "old"),
                    "ws_priv": str((data_dir / "platform").resolve()),
                },
            }),
            encoding="utf-8",
        )
        (stage / "modules" / "base_mod" / "data").mkdir(parents=True)
        conn = sqlite3.connect(str(stage / "modules" / "base_mod" / "data" / "state.sqlite"))
        conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO items VALUES ('ok', '1')")
        conn.commit()
        conn.close()
        (stage / "modules" / "dep_mod" / "user").mkdir(parents=True)
        (stage / "modules" / "dep_mod" / "user" / "prefs.json").write_text('{"from":"archive"}', encoding="utf-8")

        zip_path = tmp_path / "hard.zip"
        build_archive_zip(
            stage,
            {
                "platformFormatVersion": PLATFORM_FORMAT,
                "includedPlatformExtras": [],
                "sourcePaths": {
                    "dataDir": str(data_dir.resolve()),
                    "userDir": str(user_dir.resolve()),
                    "workspaceFolders": {},
                    "ownWorkspaceFolders": {"ws_trav": "../../escaped_folder"},
                },
                "modules": {
                    "base_mod": {"name": "Base", "formatVersion": 2, "includedExtras": []},
                    "dep_mod": {"name": "Dep", "formatVersion": 1, "includedExtras": []},
                },
            },
            zip_path,
        )
        preview = await host.migration.inspect_import(str(zip_path))
        # Official module dep_mod is enabled in archive modules.json -> migrated cleanly even though temporarily disabled on target
        assert not any(s["id"] == "dep_mod" for s in preview["skippedModules"])
        assert any(m["id"] == "dep_mod" and m["status"] == "ready" for m in preview["modules"])

        caller = {"origin": "user", "module": None, "workspaceId": None}
        task_info = await host.internal.call(caller, "platform.migration.apply_import", {"stagingToken": preview["stagingToken"]})
        done = await _wait_task(host, task_info["taskId"])
        assert done["state"] == "completed", done
    finally:
        await host.close()

    rebooted = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await rebooted.start()
    try:
        # 1. Traversal ownWorkspaceFolders was NOT created outside folders_root and was unbound
        assert not (user_dir.parent / "escaped_folder").exists()
        assert "ws_trav" not in rebooted.workspaces.folders
        # 2. External workspace folder inside private_roots (data_dir/platform) was unbound
        assert "ws_priv" not in rebooted.workspaces.folders
        report = rebooted.migration.read_last_report()
        assert report is not None
        unbound_labels = {item["label"] for item in report["unboundPaths"]}
        assert {"ws_trav", "ws_priv"} <= unbound_labels
        # 3. Official dep_mod enabled in archive migrated its user prefs and ran post_import in topological order
        assert json.loads((user_dir / "module-files" / "dep_mod" / "prefs.json").read_text(encoding="utf-8")) == {"from": "archive"}
        order_lines = (data_dir / "modules" / "post_import_order.log").read_text(encoding="utf-8").splitlines()
        assert order_lines == ["base_mod", "dep_mod"]
        # 4. thirdPartyWarningAccepted was NOT silently flipped to True without target consent
        assert rebooted.catalog.third_party_warning_accepted is False
    finally:
        await rebooted.close()


def test_late_cancel_during_commit_swap_completes_and_rollback_rebinds_runs_log(tmp_path: Path):
    asyncio.run(_test_late_cancel_during_commit_swap_completes_and_rollback_rebinds_runs_log(tmp_path))


async def _test_late_cancel_during_commit_swap_completes_and_rollback_rebinds_runs_log(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)

    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    host = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await host.start()
    try:
        await _wait_ready(host, "base_mod")
        stage = tmp_path / "cancel_stage"
        (stage / "platform").mkdir(parents=True)
        (stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
        (stage / "platform" / "workspaces.json").write_text('{"opened":{},"folders":{}}', encoding="utf-8")
        (stage / "modules" / "base_mod" / "data").mkdir(parents=True)
        conn = sqlite3.connect(str(stage / "modules" / "base_mod" / "data" / "state.sqlite"))
        conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO items VALUES ('k', 'v')")
        conn.commit()
        conn.close()
        zip_path = tmp_path / "cancel.zip"
        build_archive_zip(
            stage,
            {
                "platformFormatVersion": PLATFORM_FORMAT,
                "includedPlatformExtras": [],
                "modules": {"base_mod": {"name": "Base", "formatVersion": 2, "includedExtras": []}},
            },
            zip_path,
        )
        preview = await host.migration.inspect_import(str(zip_path))

        # Cancel the apply_import task right as stop_runtime_services starts (past point of no return)
        orig_stop = host.stop_runtime_services
        apply_task_id: list[str] = []

        async def stop_and_cancel() -> None:
            if apply_task_id:
                host.cancel_task("platform", apply_task_id[0])
            await orig_stop()

        with mock.patch.object(host, "stop_runtime_services", side_effect=stop_and_cancel):
            caller = {"origin": "user", "module": None, "workspaceId": None}
            started = await host.internal.call(caller, "platform.migration.apply_import", {"stagingToken": preview["stagingToken"]})
            apply_task_id.append(started["taskId"])
            done = await _wait_task(host, started["taskId"])
        assert done["state"] == "completed", done

        # Also verify reload_platform_state_after_rollback rebinds host.runs.log to new host.calls
        (data_dir / "modules" / "base_mod" / "fail_start.flag").write_text("boom", encoding="utf-8")
    finally:
        await host.close()

    rebooted = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await rebooted.start()
    try:
        assert rebooted.runs.log is rebooted.calls
        report = rebooted.migration.read_last_report()
        assert report is not None and report["status"] == "rolled_back"
    finally:
        (data_dir / "modules" / "base_mod" / "fail_start.flag").unlink(missing_ok=True)
        await rebooted.close()


def test_open_sqlite_ro_special_chars_and_disk_preflight_formula(tmp_path: Path):
    from talyx_sdk.migration import open_sqlite_ro

    special_dir = tmp_path / "dir#1%20test"
    special_dir.mkdir(parents=True)
    db_path = special_dir / "state#v1.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO kv VALUES ('a', 'ok')")
    conn.commit()
    conn.close()

    ro = open_sqlite_ro(db_path)
    try:
        assert ro.execute("SELECT v FROM kv WHERE k = 'a'").fetchone() == ("ok",)
    finally:
        ro.close()

    # Disk preflight: 2 GiB uncompressed extras + 5 MiB compressed base + 100 MiB archive must NOT require 16-20 GiB
    from host.migration.service import MigrationService

    req = MigrationService._required_disk_bytes(5 * 1024**2, 2 * 1024**3, 100 * 1024**2)
    assert req * 2 < 5 * 1024**3


def test_swap_failure_reloads_host_and_allows_safe_retry_and_preserves_local_3m(tmp_path: Path):
    asyncio.run(_test_swap_failure_reloads_host_and_allows_safe_retry_and_preserves_local_3m(tmp_path))


async def _test_swap_failure_reloads_host_and_allows_safe_retry_and_preserves_local_3m(tmp_path: Path):
    from host.module_packages import SourceRecord

    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)

    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    # Pre-install a local third-party module on target that is disabled with GitHub metadata
    _write_test_module(user_dir / "installed-modules", "ext_plugin", name="Ext Plugin", backend_code=_THIRD_PARTY_MOD_CODE)

    host = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    host.catalog.disabled.add("ext_plugin")
    host.catalog.save_state()
    host.module_sources.set("ext_plugin", SourceRecord(sourceType="github", repo="acme/ext-plugin", installedRef="v1.0.0"))
    await host.start()
    try:
        await _wait_ready(host, "base_mod")
        assert host.catalog.modules["ext_plugin"].enabled is False

        # Build valid archive WITHOUT third_party_modules
        stage = tmp_path / "retry_stage"
        (stage / "platform").mkdir(parents=True)
        (stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
        (stage / "platform" / "workspaces.json").write_text('{"opened":{},"folders":{}}', encoding="utf-8")
        (stage / "platform" / "modules.json").write_text('{"disabled":[]}', encoding="utf-8")
        (stage / "platform" / "module-sources.json").write_text("{}", encoding="utf-8")
        (stage / "modules" / "base_mod" / "data").mkdir(parents=True)
        conn = sqlite3.connect(str(stage / "modules" / "base_mod" / "data" / "state.sqlite"))
        conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO items VALUES ('retry_key', 'from_archive')")
        conn.commit()
        conn.close()
        zip_path = tmp_path / "retry.zip"
        build_archive_zip(
            stage,
            {
                "platformFormatVersion": PLATFORM_FORMAT,
                "includedPlatformExtras": [],
                "modules": {"base_mod": {"name": "Base", "formatVersion": 2, "includedExtras": []}},
            },
            zip_path,
        )

        preview = await host.migration.inspect_import(str(zip_path))
        token = preview["stagingToken"]
        readiness = await host.internal.call({"origin": "user", "module": None, "workspaceId": None}, "platform.migration.import_readiness", {})
        assert readiness["activeMcpWriteCalls"] == 0

        # Simulate transient lock error during execute_atomic_swap (after stop_runtime_services!)
        from host.migration import service as mig_service_mod

        real_swap = mig_service_mod.execute_atomic_swap
        fail_once = {"armed": True}

        def flaky_swap(*args, **kwargs):
            if fail_once["armed"]:
                fail_once["armed"] = False
                raise ContractError("unavailable", "Simulated transient Windows file lock")
            return real_swap(*args, **kwargs)

        caller = {"origin": "user", "module": None, "workspaceId": None}
        # Subscribe to settings.changes and workspace.changes BEFORE rollback to verify listeners survive reload
        settings_stream = host.settings.changes()
        ws_stream = host.workspaces.changes()
        settings_task = asyncio.create_task(settings_stream.__anext__())
        ws_task = asyncio.create_task(ws_stream.__anext__())
        await asyncio.sleep(0.02)

        with mock.patch.object(mig_service_mod, "execute_atomic_swap", side_effect=flaky_swap):
            t1 = await host.internal.call(caller, "platform.migration.apply_import", {"stagingToken": token})
            res1 = await _wait_task(host, t1["taskId"])
        assert res1["state"] == "failed"

        # Host MUST have reloaded all runtime services cleanly after rollback!
        await _wait_ready(host, "base_mod")
        assert host.signal_server.state == "listening"

        # Verify pre-rollback settings & workspace subscriptions are still alive on the rebound stores
        await host.settings.write("platform", "global", {"upColor": "red-up"})
        settings_ev = await asyncio.wait_for(settings_task, timeout=2.0)
        assert settings_ev["module"] == "platform" and "upColor" in settings_ev["keys"]
        opened = await host.workspaces.open({"name": "Post-Rollback WS"})
        ws_ev = await asyncio.wait_for(ws_task, timeout=2.0)
        assert ws_ev["kind"] == "opened" and ws_ev["workspaceId"] == opened["workspaceId"]
        await host.close_workspace(opened["workspaceId"])
        await settings_stream.aclose()
        await ws_stream.aclose()

        # Tampering talyx-profile.json metadata while keeping `files` unchanged MUST be rejected on retry
        import zipfile

        from host.migration.archive import PROFILE_NAME

        tampered_zip = tmp_path / "tampered.zip"
        with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tampered_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                raw = zin.read(item.filename)
                if item.filename == PROFILE_NAME:
                    meta = json.loads(raw.decode("utf-8"))
                    meta["appVersion"] = "99.99.99-tampered"
                    raw = json.dumps(meta, indent=2).encode("utf-8")
                zout.writestr(item, raw)
        orig_bytes = zip_path.read_bytes()
        zip_path.write_bytes(tampered_zip.read_bytes())
        try:
            t_bad = await host.internal.call(caller, "platform.migration.apply_import", {"stagingToken": token})
            res_bad = await _wait_task(host, t_bad["taskId"])
            assert res_bad["state"] == "failed"
            assert res_bad["error"]["code"] == "conflict"
        finally:
            zip_path.write_bytes(orig_bytes)

        # Retry with the SAME stagingToken re-extracts from staged.archive_path and succeeds!
        t2 = await host.internal.call(caller, "platform.migration.apply_import", {"stagingToken": token})
        res2 = await _wait_task(host, t2["taskId"])
        assert res2["state"] == "completed", res2
    finally:
        await host.close()

    # Verify rebooted host has archive's base_mod data AND preserved target local 3m disabled state & GitHub metadata
    rebooted = Host(HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0))
    await rebooted.start()
    try:
        conn = sqlite3.connect(str(data_dir / "modules" / "base_mod" / "state.sqlite"))
        assert conn.execute("SELECT v FROM items WHERE k = 'retry_key'").fetchone() == ("from_archive",)
        conn.close()
        assert rebooted.catalog.modules["ext_plugin"].enabled is False
        src_rec = rebooted.module_sources.get("ext_plugin")
        assert src_rec is not None and src_rec.repo == "acme/ext-plugin"
    finally:
        await rebooted.close()


def test_inspect_import_does_not_skip_disabled_or_failed_module_validation(tmp_path: Path):
    """inspect_import must not silently mark compatible when a module to be imported is disabled/stopped or failed."""
    asyncio.run(_test_inspect_import_does_not_skip_disabled_or_failed_module_validation(tmp_path))


async def _test_inspect_import_does_not_skip_disabled_or_failed_module_validation(tmp_path: Path):
    official_root = tmp_path / "official_modules"
    _write_test_module(official_root, "base_mod", backend_code=_BASE_MOD_CODE)
    _write_test_module(official_root, "dep_mod", requires={"base_mod": {}}, backend_code=_DEP_MOD_CODE)

    stage = tmp_path / "pkg_stage"
    (stage / "platform").mkdir(parents=True)
    (stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
    (stage / "platform" / "workspaces.json").write_text('{"opened":{},"folders":{}}', encoding="utf-8")
    (stage / "platform" / "modules.json").write_text('{"disabled":[]}', encoding="utf-8")
    (stage / "modules" / "base_mod" / "data").mkdir(parents=True)
    conn = sqlite3.connect(str(stage / "modules" / "base_mod" / "data" / "state.sqlite"))
    conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO items VALUES ('a', '1')")
    conn.commit()
    conn.close()
    (stage / "modules" / "dep_mod" / "user").mkdir(parents=True)
    (stage / "modules" / "dep_mod" / "user" / "prefs.json").write_text('{"ok":true}', encoding="utf-8")
    zip_path = tmp_path / "pkg.zip"
    build_archive_zip(
        stage,
        {
            "platformFormatVersion": PLATFORM_FORMAT,
            "includedPlatformExtras": [],
            "modules": {
                "base_mod": {"name": "Base", "formatVersion": 2, "includedExtras": []},
                "dep_mod": {"name": "Dep", "formatVersion": 1, "includedExtras": []},
            },
        },
        zip_path,
    )

    # Case 1: Official module disabled at startup (no running process) while enabled in archive -> compatible=False
    data_dir = tmp_path / "data_disabled"
    user_dir = tmp_path / "user_disabled"
    host_disabled = Host(
        HostConfig(data_dir=data_dir, user_dir=user_dir, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0)
    )
    host_disabled.catalog.disabled.add("dep_mod")
    host_disabled.catalog.save_state()
    await host_disabled.start()
    try:
        await _wait_ready(host_disabled, "base_mod")
        assert host_disabled.catalog.modules["dep_mod"].enabled is False
        assert "dep_mod" not in host_disabled.supervisor.processes

        preview = await host_disabled.migration.inspect_import(str(zip_path))
        assert preview["compatible"] is False
        dep_preview = next(m for m in preview["modules"] if m["id"] == "dep_mod")
        assert dep_preview["warnings"]
        assert any("disabled" in w.lower() for w in dep_preview["warnings"])
        with pytest.raises(ContractError) as exc:
            await host_disabled.migration.apply_import(preview["stagingToken"])
        assert exc.value.code == "invalid_input"
    finally:
        await host_disabled.close()

    # Case 2: Enabled module whose process failed to start -> compatible=False
    data_failed = tmp_path / "data_failed"
    user_failed = tmp_path / "user_failed"
    (data_failed / "modules" / "base_mod").mkdir(parents=True, exist_ok=True)
    (data_failed / "modules" / "base_mod" / "fail_start.flag").write_text("boom", encoding="utf-8")
    host_failed = Host(
        HostConfig(data_dir=data_failed, user_dir=user_failed, official_root=official_root, secrets_store=MemorySecrets(), signal_port=0)
    )
    await host_failed.start()
    try:
        from host.supervisor import wait_process_ready

        proc = host_failed.supervisor.processes["base_mod"]
        ok, _problem = await wait_process_ready(proc, 20.0)
        assert ok is False
        assert proc.state == "failed"

        preview = await host_failed.migration.inspect_import(str(zip_path))
        assert preview["compatible"] is False
        base_preview = next(m for m in preview["modules"] if m["id"] == "base_mod")
        assert base_preview["warnings"]
        assert any("not running" in w.lower() for w in base_preview["warnings"])
        with pytest.raises(ContractError) as exc:
            await host_failed.migration.apply_import(preview["stagingToken"])
        assert exc.value.code == "invalid_input"
    finally:
        await host_failed.close()
