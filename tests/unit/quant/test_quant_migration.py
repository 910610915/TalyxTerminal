"""Unit tests for Quant configuration migration hooks (v0.3.6 Batch 2)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from talyx_sdk import ContractError, upgrade
from talyx_sdk.migration import PostImportContext

from modules.quant.backend import entry, migration
from modules.quant.backend.work_records import WorkRecords


def _instrument(inst_id: str, symbol: str = "AAPL", display: str = "US:AAPL") -> dict[str, Any]:
    return {
        "identityVersion": 2,
        "instrumentId": inst_id,
        "venueId": "US",
        "symbol": symbol,
        "displaySymbol": display,
        "marketType": "spot",
        "assetClass": "equity",
        "contractOrientation": "none",
        "calendarId": "XNYS",
        "adjustmentEligible": True,
    }


class _FakePlatform:
    def __init__(self, data_dir: Path, user_dir: Path):
        self._dirs = {
            "dataDir": str(data_dir),
            "userDir": str(user_dir),
            "environmentsDir": str(data_dir / "_envs"),
            "modulesDir": str(user_dir / "_mods"),
        }

    async def storage(self) -> dict[str, str]:
        return dict(self._dirs)


class _FakeCtx:
    def __init__(
        self,
        data_dir: Path,
        user_dir: Path,
        redirects_map: dict[str, dict[str, Any]] | None = None,
        *,
        fail_market: bool = False,
    ):
        self.platform = _FakePlatform(data_dir, user_dir)
        self.redirects_map = redirects_map or {}
        self.fail_market = fail_market
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, payload: dict[str, Any], *, workspace: str | None = None) -> dict[str, Any]:
        self.calls.append((name, dict(payload)))
        if name != "market.instruments.get":
            raise AssertionError(f"Unexpected capability call: {name}")
        if self.fail_market:
            raise ContractError("unavailable", "Market is temporarily unavailable")
        items = []
        for sym in payload.get("symbols") or ():
            if sym in self.redirects_map:
                items.append({
                    "symbol": sym,
                    "status": "redirect",
                    "previousId": sym,
                    "instrument": self.redirects_map[sym],
                })
            else:
                items.append({"symbol": sym, "status": "not_found"})
        return {"items": items, "nextCursor": None}


def _create_library_db(path: Path, values_path: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE items (
                id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, last_version INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE versions (
                id TEXT PRIMARY KEY, item_id TEXT NOT NULL, version INTEGER NOT NULL,
                object_id TEXT, run_id TEXT, workspace_id TEXT, freeze_id TEXT, source_kind TEXT NOT NULL,
                currency TEXT, calendar_id TEXT, net_of_cost INTEGER, meta TEXT NOT NULL,
                values_path TEXT NOT NULL, row_count INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL
            );
            CREATE TABLE refs (
                version_id TEXT NOT NULL, owner_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                owner_kind TEXT NOT NULL, owner_name TEXT NOT NULL, binding_kind TEXT NOT NULL,
                created_at INTEGER NOT NULL, PRIMARY KEY(version_id, owner_id, binding_kind)
            );
            """
        )
        with conn:
            conn.execute("INSERT INTO items VALUES ('si_1','Mom20','signal',1,1,1)")
            conn.execute(
                "INSERT INTO versions VALUES ('sv_1','si_1',1,'sig_1','run_1','ws-1','fr_1','run','USD','XNYS',1,?,?,10,1)",
                (json.dumps({"sourceFile": values_path}), values_path),
            )
    finally:
        conn.close()


def test_quant_migration_declaration_paths():
    spec = entry.module.migration
    assert spec is not None
    assert entry.module.format_version == 7
    assert spec.replace_paths == (
        "data/work-records.sqlite3",
        "data/objects",
        "user/common",
    )
    assert spec.extra_replace_paths == {
        "library_snapshots": ("data/library", "data/data-freeze"),
    }
    assert spec.preserve_paths == (
        "data/factor-data",
        "data/factor-engine",
        "data/kernels",
        "data/handoff",
        "data/packages",
        "data/ml-extras",
    )


def test_quant_inspect_and_export_with_and_without_library_snapshots(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "quant"
    user_dir = tmp_path / "user" / "module-files" / "quant"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    records = WorkRecords(data_dir)
    try:
        obj_dir = data_dir / "objects" / "str_1"
        obj_dir.mkdir(parents=True)
        (obj_dir / "strategy.py").write_text("print('ok')\n", encoding="utf-8")
        records.put(
            "qobject",
            {
                "id": "str_1",
                "kind": "strategy",
                "name": "MA Cross",
                "workspaceId": "ws-1",
                "directory": str(obj_dir),
                "settings": {"data": {"timeframe": "1d"}},
                "createdAt": 1,
            },
        )
    finally:
        records.close()

    common_dir = user_dir / "common"
    common_dir.mkdir(parents=True)
    (common_dir / "helpers.py").write_text("VALUE = 42\n", encoding="utf-8")

    # Caches that must stay excluded
    for excluded in ("factor-data", "factor-engine", "kernels", "handoff", "packages", "ml-extras"):
        (data_dir / excluded).mkdir()
        (data_dir / excluded / "cache.bin").write_bytes(b"z" * 2048)

    ctx = _FakeCtx(data_dir, user_dir)
    # Without library/data-freeze, extras should be empty
    inspect_empty = asyncio.run(migration.inspect_export(ctx))
    assert inspect_empty.formatVersion == 7
    assert inspect_empty.estimatedBytes > 0
    assert inspect_empty.extras == []

    # Add library + data-freeze (plus .locks dir that must be skipped)
    values_file = data_dir / "library" / "values" / "sv_1" / "values.parquet"
    values_file.parent.mkdir(parents=True)
    values_file.write_bytes(b"PAR1" + b"0" * 512)
    _create_library_db(data_dir / "library" / "library.sqlite3", str(values_file))

    freeze_dir = data_dir / "data-freeze"
    (freeze_dir / "blocks").mkdir(parents=True)
    (freeze_dir / "blocks" / "blk1").write_bytes(b"f" * 512)
    (freeze_dir / "frz_1").mkdir(parents=True)
    (freeze_dir / "frz_1" / "info.json").write_text('{"freezeId":"frz_1"}\n', encoding="utf-8")
    (freeze_dir / "frz_1" / "part.parquet").write_bytes(b"PAR1" + b"1" * 512)
    (freeze_dir / ".locks").mkdir(parents=True)
    (freeze_dir / ".locks" / "repository.lock").write_text("lock", encoding="utf-8")
    fconn = sqlite3.connect(freeze_dir / "freeze.sqlite3")
    try:
        fconn.execute("CREATE TABLE freezes (freeze_id TEXT PRIMARY KEY)")
        fconn.execute("INSERT INTO freezes VALUES ('fr_1')")
        fconn.commit()
    finally:
        fconn.close()

    inspect_full = asyncio.run(migration.inspect_export(ctx))
    assert len(inspect_full.extras) == 1
    extra = inspect_full.extras[0]
    assert extra.id == "library_snapshots"
    assert extra.defaultSelected is False
    assert extra.estimatedBytes >= 1024

    # Default export (no extras)
    dest_default = tmp_path / "bundle_default"
    meta_default = asyncio.run(migration.export_bundle(ctx, dest_default, []))
    assert meta_default.includedExtras == []
    assert (dest_default / "data" / "work-records.sqlite3").is_file()
    assert (dest_default / "data" / "objects" / "str_1" / "strategy.py").is_file()
    assert (dest_default / "user" / "common" / "helpers.py").is_file()
    assert not (dest_default / "data" / "library").exists()
    assert not (dest_default / "data" / "data-freeze").exists()
    for excluded in ("factor-data", "factor-engine", "kernels", "handoff", "packages"):
        assert not (dest_default / "data" / excluded).exists()

    # Export with library_snapshots selected (skips redundant hardlink blocks/ dir, keeps real freezes)
    dest_extra = tmp_path / "bundle_extra"
    meta_extra = asyncio.run(migration.export_bundle(ctx, dest_extra, ["library_snapshots"]))
    assert meta_extra.includedExtras == ["library_snapshots"]
    assert (dest_extra / "data" / "library" / "library.sqlite3").is_file()
    assert (dest_extra / "data" / "library" / "values" / "sv_1" / "values.parquet").is_file()
    assert (dest_extra / "data" / "data-freeze" / "freeze.sqlite3").is_file()
    assert (dest_extra / "data" / "data-freeze" / "frz_1" / "info.json").is_file()
    assert not (dest_extra / "data" / "data-freeze" / "blocks").exists()
    assert not (dest_extra / "data" / "data-freeze" / ".locks").exists()


def test_quant_inspect_import_and_v4_to_v5_upgrade(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "quant"
    user_dir = tmp_path / "user" / "module-files" / "quant"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)
    ctx = _FakeCtx(data_dir, user_dir)

    v4_preview = asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 4}))
    assert v4_preview.compatible is True
    assert v4_preview.willUpgrade is True
    assert v4_preview.currentFormatVersion == 7

    v6_preview = asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 6}))
    assert v6_preview.compatible is True
    assert v6_preview.willUpgrade is True

    v7_preview = asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 7}))
    assert v7_preview.compatible is True
    assert v7_preview.willUpgrade is False

    with pytest.raises(ContractError) as exc_info:
        asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 8}))
    assert exc_info.value.code == "data_too_new"

    # Simulate a v4 library.sqlite3 (missing last_version column & strategy_returns unit) upgrading to v5
    lib_db = data_dir / "library" / "library.sqlite3"
    lib_db.parent.mkdir(parents=True)
    conn = sqlite3.connect(lib_db)
    try:
        conn.executescript(
            """
            CREATE TABLE items (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
            CREATE TABLE versions (id TEXT PRIMARY KEY, item_id TEXT NOT NULL, version INTEGER NOT NULL,
                meta TEXT NOT NULL, values_path TEXT NOT NULL);
            """
        )
        with conn:
            conn.execute("INSERT INTO items VALUES ('si_s','StratRet','strategy_returns',1,1)")
            conn.execute("INSERT INTO versions VALUES ('sv_s','si_s',2,'{}','/tmp/v.parquet')")
    finally:
        conn.close()
    (data_dir / "format.json").write_text(json.dumps({"version": 4}), encoding="utf-8")

    steps = {ver: (lambda s=step: s(ctx)) for ver, step in entry.module.format_steps.items()}
    reached = asyncio.run(upgrade.bring_up_to_date(data_dir, entry.module.format_version, steps))
    assert reached == [5, 6, 7]

    check = sqlite3.connect(lib_db)
    try:
        assert check.execute("SELECT last_version FROM items WHERE id='si_s'").fetchone()[0] == 2
        meta_json = json.loads(check.execute("SELECT meta FROM versions WHERE id='sv_s'").fetchone()[0])
        assert meta_json["unit"] == "return"
    finally:
        check.close()


def test_quant_post_import_rewrites_paths_and_remaps_vi2_ids(tmp_path: Path):
    target_root = tmp_path / "target"
    target_data_dir = target_root / "data" / "modules" / "quant"
    target_user_dir = target_root / "user" / "module-files" / "quant"
    target_data_dir.mkdir(parents=True)
    target_user_dir.mkdir(parents=True)

    old_data_root = r"C:\OldMachine\Talyx\data"
    old_user_root = r"C:\OldMachine\Talyx\user"
    old_mod_data = r"C:\OldMachine\Talyx\data\modules\quant"
    old_mod_user = r"C:\OldMachine\Talyx\user\module-files\quant"

    old_aapl = "vi2_11111111111111111111111111111111"
    new_aapl = "vi2_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    old_msft = "vi2_22222222222222222222222222222222"
    new_msft = "vi2_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    old_goog = "vi2_33333333333333333333333333333333"
    new_goog = "vi2_cccccccccccccccccccccccccccccccc"

    # Seed target objects directory and VS Code settings with old machine paths
    obj_str_dir = target_data_dir / "objects" / "str_1"
    obj_str_dir.mkdir(parents=True)
    (obj_str_dir / "strategy.py").write_text("# strat\n", encoding="utf-8")
    (obj_str_dir / ".vscode").mkdir()
    (obj_str_dir / ".vscode" / "settings.json").write_text(
        json.dumps({"python.defaultInterpreterPath": old_data_root + r"\envs\python.exe"}),
        encoding="utf-8",
    )

    common_vscode = target_user_dir / "common" / ".vscode"
    common_vscode.mkdir(parents=True)
    (common_vscode / "settings.json").write_text(
        "// VS Code comment\n"
        "{\n"
        f'  "python.analysis.extraPaths": ["{old_mod_user.replace(chr(92), chr(92) * 2)}\\\\common"],\n'
        f'  "python.defaultInterpreterPath": "{old_data_root.replace(chr(92), chr(92) * 2)}\\\\python\\\\python.exe",\n'
        "}\n",
        encoding="utf-8",
    )

    # Seed library.sqlite3 with old values_path
    target_values = target_data_dir / "library" / "values" / "sv_1" / "values.parquet"
    target_values.parent.mkdir(parents=True)
    target_values.write_bytes(b"PAR1")
    old_values_path = old_mod_data + r"\library\values\sv_1\values.parquet"
    _create_library_db(target_data_dir / "library" / "library.sqlite3", old_values_path)

    # Seed work-records.sqlite3 with old paths & old vi2_* references
    records = WorkRecords(target_data_dir)
    try:
        records.put(
            "qobject",
            {
                "id": "str_1",
                "kind": "strategy",
                "name": "Dual MA",
                "workspaceId": "ws-1",
                "directory": old_mod_data + r"\objects\str_1",
                "settings": {
                    "data": {
                        "timeframe": "1d",
                        "symbols": [
                            {"instrument": _instrument(old_aapl, "AAPL", "US:AAPL")},
                            _instrument(old_msft, "MSFT", "US:MSFT"),
                            old_goog,
                        ],
                    },
                    "run": {
                        "benchmark": {
                            "kind": "symbol",
                            "instrument": _instrument(old_aapl, "AAPL", "US:AAPL"),
                        }
                    },
                },
                "createdAt": 1,
            },
        )
        records.put(
            "qobject",
            {
                "id": "all_1",
                "kind": "allocation",
                "name": "Core Alloc",
                "workspaceId": "ws-1",
                "directory": old_mod_data + r"\objects\all_1",
                "settings": {
                    "data": {"timeframe": "1d"},
                    "params": {
                        "pool": [
                            {"instrumentId": old_aapl, "ticker": "US:AAPL", "group": "Tech"},
                            {"instrumentId": old_msft, "ticker": "US:MSFT", "group": "Tech"},
                        ]
                    },
                },
                "createdAt": 2,
            },
        )
        records.put(
            "qrun",
            {
                "id": "run-1",
                "objectId": "str_1",
                "workspaceId": "ws-1",
                "state": "completed",
                "directory": old_mod_data + r"\runs\run-1",
                "createdAt": 3,
            },
        )
        records.put(
            "qlist",
            {
                "id": "list-1",
                "name": "Tech Leaders",
                "members": [
                    _instrument(old_aapl, "AAPL", "US:AAPL"),
                    _instrument(old_msft, "MSFT", "US:MSFT"),
                ],
                "createdAt": 4,
            },
        )
    finally:
        records.close()

    ctx = _FakeCtx(
        target_data_dir,
        target_user_dir,
        redirects_map={
            old_aapl: _instrument(new_aapl, "AAPL", "US:AAPL"),
            old_msft: _instrument(new_msft, "MSFT", "US:MSFT"),
            old_goog: _instrument(new_goog, "GOOG", "US:GOOG"),
        },
    )
    post_ctx = PostImportContext(
        sourceDataDir=old_data_root,
        sourceUserDir=old_user_root,
        sourceModuleDataDir=old_mod_data,
        sourceModuleUserDir=old_mod_user,
        includedExtras=["library_snapshots"],
    )
    report = asyncio.run(migration.post_import(ctx, post_ctx))
    assert report.warnings == []
    assert any(name == "market.instruments.get" for name, _ in ctx.calls)

    # Verify VS Code settings paths rewritten
    common_cfg = json.loads((common_vscode / "settings.json").read_text(encoding="utf-8"))
    assert common_cfg["python.analysis.extraPaths"] == [str((target_user_dir / "common").resolve())]
    assert common_cfg["python.defaultInterpreterPath"] == str((target_root / "data" / "python" / "python.exe").resolve())

    obj_cfg = json.loads((obj_str_dir / ".vscode" / "settings.json").read_text(encoding="utf-8"))
    assert obj_cfg["python.defaultInterpreterPath"] == str((target_root / "data" / "envs" / "python.exe").resolve())

    # Verify library.sqlite3 values_path rewritten
    lib_conn = sqlite3.connect(target_data_dir / "library" / "library.sqlite3")
    try:
        vpath, meta_raw = lib_conn.execute("SELECT values_path, meta FROM versions WHERE id='sv_1'").fetchone()
        assert Path(vpath).resolve() == target_values.resolve()
        assert Path(json.loads(meta_raw)["sourceFile"]).resolve() == target_values.resolve()
    finally:
        lib_conn.close()

    # Verify work-records.sqlite3 paths and vi2_* IDs rewritten
    check = WorkRecords(target_data_dir)
    try:
        strat = check.get("qobject", "str_1")
        assert Path(strat["directory"]).resolve() == obj_str_dir.resolve()
        syms = strat["settings"]["data"]["symbols"]
        assert syms[0]["instrument"]["instrumentId"] == new_aapl
        assert syms[1]["instrumentId"] == new_msft
        assert syms[2] == new_goog
        assert strat["settings"]["run"]["benchmark"]["instrument"]["instrumentId"] == new_aapl

        alloc = check.get("qobject", "all_1")
        assert Path(alloc["directory"]).resolve() == (target_data_dir / "objects" / "all_1").resolve()
        assert [row["instrumentId"] for row in alloc["settings"]["params"]["pool"]] == [new_aapl, new_msft]
        assert alloc["settings"]["params"]["pool"][0]["group"] == "Tech"

        qrun = check.get("qrun", "run-1")
        assert Path(qrun["directory"]).resolve() == (target_data_dir / "runs" / "run-1").resolve()

        qlist = check.get("qlist", "list-1")
        assert [m["instrumentId"] for m in qlist["members"]] == [new_aapl, new_msft]
    finally:
        check.close()


def test_quant_post_import_tolerates_market_error_after_path_rewrite(tmp_path: Path):
    target_data_dir = tmp_path / "target" / "data" / "modules" / "quant"
    target_user_dir = tmp_path / "target" / "user" / "module-files" / "quant"
    target_data_dir.mkdir(parents=True)
    target_user_dir.mkdir(parents=True)

    obj_dir = target_data_dir / "objects" / "sig_1"
    obj_dir.mkdir(parents=True)
    records = WorkRecords(target_data_dir)
    try:
        records.put(
            "qobject",
            {
                "id": "sig_1",
                "kind": "signal",
                "name": "Sig",
                "workspaceId": "ws-1",
                "directory": r"C:\Old\data\modules\quant\objects\sig_1",
                "settings": {"data": {"symbols": ["vi2_11111111111111111111111111111111"]}},
                "createdAt": 1,
            },
        )
    finally:
        records.close()

    ctx = _FakeCtx(target_data_dir, target_user_dir, fail_market=True)
    report = asyncio.run(
        migration.post_import(
            ctx,
            PostImportContext(sourceModuleDataDir=r"C:\Old\data\modules\quant"),
        )
    )
    assert len(report.warnings) == 1
    check = WorkRecords(target_data_dir)
    try:
        assert Path(check.get("qobject", "sig_1")["directory"]).resolve() == obj_dir.resolve()
    finally:
        check.close()


def test_quant_export_sanitizes_journals_changes_triggers_and_developer_binding(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "quant"
    user_dir = tmp_path / "user" / "module-files" / "quant"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    records = WorkRecords(data_dir)
    try:
        records.put(
            "qobject",
            {
                "id": "sig_dev",
                "kind": "signal",
                "name": "Dev Bound",
                "workspaceId": "ws-1",
                "directory": str(data_dir / "objects" / "sig_dev"),
                "developer": {"projectId": "old-dev-proj", "contextId": "old-ctx"},
                "settings": {},
                "createdAt": 1,
            },
        )
        with records.db:
            records.db.execute("INSERT INTO edit_journal VALUES ('sig_dev', 'ws-1', '{}')")
            records.db.execute(
                "INSERT INTO quant_changes(call_id, run_id, workspace, kind, object_id, current_id, original, changed) "
                "VALUES ('c1', 'r1', 'ws-1', 'qobject', 'sig_dev', 'sig_dev', '{}', '{}')"
            )
    finally:
        records.close()

    dest = tmp_path / "bundle"
    asyncio.run(migration.export_bundle(_FakeCtx(data_dir, user_dir), dest, []))

    conn = sqlite3.connect(dest / "data" / "work-records.sqlite3")
    try:
        assert conn.execute("SELECT COUNT(*) FROM edit_journal").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM quant_changes").fetchone()[0] == 0
        raw = conn.execute("SELECT content FROM records WHERE kind='qobject' AND id='sig_dev'").fetchone()[0]
        assert json.loads(raw)["developer"] is None
    finally:
        conn.close()


def test_quant_post_import_repairs_dead_interpreters_and_same_machine_library_fallback(tmp_path: Path):
    import sys

    target_root = tmp_path / "target"
    target_data = target_root / "data" / "modules" / "quant"
    target_user = target_root / "user" / "module-files" / "quant"
    target_data.mkdir(parents=True)
    target_user.mkdir(parents=True)

    # 1. Dead old-machine .venv path outside sourceDataDir -> must repair to current sys.executable
    common_vs = target_user / "common" / ".vscode"
    common_vs.mkdir(parents=True)
    (common_vs / "settings.json").write_text(
        json.dumps({"python.defaultInterpreterPath": r"Z:\NonExistentOldMachine\.venv\Scripts\python.exe"}),
        encoding="utf-8",
    )

    # 2. Un-exported python-environments/ interpreter inside sourceDataDir -> must repair to sys.executable
    nb_vs = target_data / "objects" / "nb_1" / ".vscode"
    nb_vs.mkdir(parents=True)
    (nb_vs / "settings.json").write_text(
        json.dumps({"python.defaultInterpreterPath": r"C:\Old\data\python-environments\env123\python.exe"}),
        encoding="utf-8",
    )

    # 3. Same-machine restore where OLD values.parquet STILL EXISTS outside target_data -> must still fall back to target_data
    still_existing_old = tmp_path / "still_existing_old_values.parquet"
    still_existing_old.write_bytes(b"OLD")
    target_values = target_data / "library" / "values" / "sv_1" / "values.parquet"
    target_values.parent.mkdir(parents=True)
    target_values.write_bytes(b"NEW")
    _create_library_db(target_data / "library" / "library.sqlite3", str(still_existing_old))

    report = asyncio.run(
        migration.post_import(
            _FakeCtx(target_data, target_user),
            PostImportContext(
                sourceDataDir=r"C:\Old\data",
                sourceModuleDataDir=r"C:\Old\data\modules\quant",
            ),
        )
    )
    assert report.warnings == []

    expected_py = str(Path(sys.executable).resolve())
    assert json.loads((common_vs / "settings.json").read_text(encoding="utf-8"))["python.defaultInterpreterPath"] == expected_py
    assert json.loads((nb_vs / "settings.json").read_text(encoding="utf-8"))["python.defaultInterpreterPath"] == expected_py

    lib_conn = sqlite3.connect(target_data / "library" / "library.sqlite3")
    try:
        vpath = lib_conn.execute("SELECT values_path FROM versions WHERE id='sv_1'").fetchone()[0]
        assert Path(vpath).resolve() == target_values.resolve()
    finally:
        lib_conn.close()


def test_quant_inspect_export_ignores_fresh_empty_freeze_and_library_dbs(tmp_path: Path):
    """Freshly initialized empty freeze.sqlite3 (~24 KB) and library.sqlite3 must NOT trigger library_snapshots."""
    from modules.quant.backend.freeze_store import DataFreezeStore
    from modules.quant.backend.library_store import LibraryStore

    data_dir = tmp_path / "data" / "modules" / "quant"
    user_dir = tmp_path / "user" / "module-files" / "quant"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    fstore = DataFreezeStore(data_dir / "data-freeze")
    lstore = LibraryStore(data_dir / "library")
    try:
        assert (data_dir / "data-freeze" / "freeze.sqlite3").stat().st_size > 0
        assert (data_dir / "library" / "library.sqlite3").stat().st_size > 0
    finally:
        fstore.close()
        lstore.close()

    inspected = asyncio.run(migration.inspect_export(_FakeCtx(data_dir, user_dir)))
    assert inspected.extras == []


def test_quant_export_prunes_qruns_clears_real_trigger_tables_and_releases_run_snapshot_refs(tmp_path: Path):
    """Export prunes unexported qrun rows, clears quant_trigger_epochs/quant_trigger_facts/child_changes,
    and deletes run/run_pending refs from library.sqlite3 so migrated snapshots stay deletable in DeletionReview."""
    from modules.quant.backend.freeze_store import DataFreezeStore
    from modules.quant.backend.library_store import LibraryStore
    from modules.quant.backend.snapshot_impact import DeletionReview

    data_dir = tmp_path / "src" / "data" / "modules" / "quant"
    user_dir = tmp_path / "src" / "user" / "module-files" / "quant"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    records = WorkRecords(data_dir)
    try:
        records.put("qobject", {
            "id": "str_1", "kind": "strategy", "name": "Strat", "workspaceId": "ws-1",
            "directory": str(data_dir / "objects" / "str_1"), "settings": {}, "createdAt": 1,
        })
        records.put("qrun", {
            "id": "run_1", "objectId": "str_1", "objectKind": "strategy", "runKind": "single",
            "workspaceId": "ws-1", "state": "completed", "executionId": "exec_1",
            "metrics": {"cagr": 0.1}, "directory": str(data_dir / "runs" / "run_1"), "createdAt": 2,
        })
        with records.db:
            records.db.execute("INSERT INTO child_changes VALUES ('p1', 'ws-1', 'c1')")
            records.db.execute(
                "INSERT INTO quant_trigger_facts(source, workspace, account, event_id, value) "
                "VALUES ('research', 'ws-1', '', 'ev_1', '{}')"
            )
            assert records.db.execute("SELECT COUNT(*) FROM quant_trigger_epochs").fetchone()[0] >= 1
    finally:
        records.close()

    # Seed library.sqlite3 with run, run_pending, and strategy refs on sv_1
    values_file = data_dir / "library" / "values" / "sv_1" / "values.parquet"
    values_file.parent.mkdir(parents=True)
    values_file.write_bytes(b"PAR1")
    _create_library_db(data_dir / "library" / "library.sqlite3", str(values_file))
    lconn = sqlite3.connect(data_dir / "library" / "library.sqlite3")
    try:
        with lconn:
            lconn.execute("INSERT INTO refs VALUES ('sv_1', 'run_1', 'ws-1', 'run', 'Run #1', 'signal', 1)")
            lconn.execute("INSERT INTO refs VALUES ('sv_1', 'run_2', 'ws-1', 'run_pending', 'Run #2', 'signal', 1)")
            lconn.execute("INSERT INTO refs VALUES ('sv_1', 'edit_1', 'ws-1', 'edit', 'Edit #1', 'signal', 1)")
            lconn.execute("INSERT INTO refs VALUES ('sv_1', 'str_1', 'ws-1', 'strategy', 'Strat', 'signal', 1)")
    finally:
        lconn.close()

    # Seed freeze.sqlite3 with run and snapshot refs
    fstore = DataFreezeStore(data_dir / "data-freeze")
    try:
        with fstore._conn:
            fstore._conn.execute(
                "INSERT INTO freezes VALUES ('frz_1', 'kh', '1d', '2024-01-01', '2024-12-31', '{}', 1, 1)"
            )
            fstore._conn.execute("INSERT INTO freeze_refs VALUES ('frz_1', 'run', 'run_1', 'ws-1', 1)")
            fstore._conn.execute("INSERT INTO freeze_refs VALUES ('frz_1', 'snapshot', 'sv_1', NULL, 1)")
    finally:
        fstore.close()

    dest = tmp_path / "bundle"
    asyncio.run(migration.export_bundle(_FakeCtx(data_dir, user_dir), dest, ["library_snapshots"]))

    # 1. work-records.sqlite3: qrun pruned, qobject kept, trigger & child_changes tables emptied
    wconn = sqlite3.connect(dest / "data" / "work-records.sqlite3")
    try:
        assert wconn.execute("SELECT COUNT(*) FROM records WHERE kind='qrun'").fetchone()[0] == 0
        assert wconn.execute("SELECT COUNT(*) FROM records WHERE kind='qobject'").fetchone()[0] == 1
        for tbl in ("edit_journal", "quant_changes", "child_changes", "quant_trigger_epochs", "quant_trigger_facts"):
            assert wconn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0
    finally:
        wconn.close()

    # 2. library.sqlite3: run & run_pending refs removed, strategy ref kept
    lcheck = sqlite3.connect(dest / "data" / "library" / "library.sqlite3")
    try:
        owner_kinds = [r[0] for r in lcheck.execute("SELECT owner_kind FROM refs").fetchall()]
        assert owner_kinds == ["strategy"]
    finally:
        lcheck.close()

    # 3. freeze.sqlite3: run ref removed, snapshot ref kept
    fcheck = sqlite3.connect(dest / "data" / "data-freeze" / "freeze.sqlite3")
    try:
        f_kinds = [r[0] for r in fcheck.execute("SELECT owner_kind FROM freeze_refs").fetchall()]
        assert f_kinds == ["snapshot"]
    finally:
        fcheck.close()

    # 4. If only run refs existed, migrated snapshot is NOT blocked in DeletionReview
    lconn2 = sqlite3.connect(dest / "data" / "library" / "library.sqlite3")
    try:
        with lconn2:
            lconn2.execute("DELETE FROM refs WHERE owner_kind='strategy'")
    finally:
        lconn2.close()
    migrated_records = WorkRecords(dest / "data")
    migrated_lib = LibraryStore(dest / "data" / "library")
    try:
        refs, impact = DeletionReview(migrated_records, migrated_lib).preview("sv_1", "ws-1", None)
        assert refs == []
        assert impact["blocked"] is False
    finally:
        migrated_records.close()
        migrated_lib.close()


def test_quant_post_import_warns_about_uninstalled_extra_packages_in_requirements_txt(tmp_path: Path):
    target_data = tmp_path / "target" / "data" / "modules" / "quant"
    target_user = tmp_path / "target" / "user" / "module-files" / "quant"
    (target_user / "common").mkdir(parents=True)
    target_data.mkdir(parents=True)

    # 1. Missing extra package -> emits warning even without work-records.sqlite3
    (target_user / "common" / "requirements.txt").write_text(
        "# Comment line\nnonexistent-talyx-test-pkg-xyz>=1.0\npydantic>=2.0\n",
        encoding="utf-8",
    )
    report = asyncio.run(migration.post_import(_FakeCtx(target_data, target_user), PostImportContext()))
    assert len(report.warnings) == 1
    assert "nonexistent-talyx-test-pkg-xyz>=1.0" in report.warnings[0]
    assert "pydantic" not in report.warnings[0]

    # 2. If target has an active overlay declaring that package (with existing interpreter), no warning
    fake_interp = target_data / "fake_python.exe"
    fake_interp.write_bytes(b"")
    (target_data / "packages").mkdir(parents=True)
    (target_data / "packages" / "state.json").write_text(
        json.dumps({"overlay": {"interpreterPath": str(fake_interp), "packages": ["nonexistent-talyx-test-pkg-xyz>=1.0"]}}),
        encoding="utf-8",
    )
    report_installed = asyncio.run(migration.post_import(_FakeCtx(target_data, target_user), PostImportContext()))
    assert report_installed.warnings == []

    # 3. Empty/comment-only requirements.txt -> no warning
    (target_user / "common" / "requirements.txt").write_text("# only comments\n\n", encoding="utf-8")
    report_empty = asyncio.run(migration.post_import(_FakeCtx(target_data, target_user), PostImportContext()))
    assert report_empty.warnings == []
