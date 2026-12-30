"""Cross-machine (Win <-> Mac) configuration migration tests: sourcePlatform, vault protection, path normalization,
and incompatible-platform third-party module handling."""

from __future__ import annotations

import asyncio
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk.errors import ContractError
from talyx_sdk.migration import (
    PostImportContext,
    build_path_replacements,
    remap_path_prefix,
)

from host.catalog import Catalog, read_manifest
from host.migration.archive import (
    PROFILE_NAME,
    build_archive_zip,
    inspect_and_stage_zip,
    is_secret_vault_relpath,
)
from host.migration.finalize import (
    _incompatible_platforms_for_manifest,
    _join_source_posix,
    _remap_workspace_folders,
    _start_third_party_modules,
)
from host.migration.swap import (
    JOURNAL_NAME,
    PENDING_NAME,
    execute_atomic_swap,
    is_protected_vault_path,
    rollback_from_journal,
)


def test_secret_vault_strictly_excluded_on_export_and_rejected_on_import(tmp_path: Path):
    assert is_secret_vault_relpath("platform/secrets.enc") is True
    assert is_secret_vault_relpath("platform/secrets.enc.tmp") is True
    assert is_secret_vault_relpath("platform/.secrets.enc.deadbeef.tmp") is True
    assert is_secret_vault_relpath("platform/settings.json") is False

    stage = tmp_path / "stage"
    (stage / "platform").mkdir(parents=True)
    (stage / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
    (stage / "platform" / "secrets.enc").write_bytes(b"TXSV\x01encrypted-vault-bytes")
    (stage / "platform" / "secrets.enc.tmp").write_bytes(b"temp-vault-bytes")
    (stage / "platform" / ".secrets.enc.12345678.tmp").write_bytes(b"atomic-temp-vault")

    out_zip = tmp_path / "export.zip"
    build_archive_zip(
        stage,
        {"sourcePlatform": "darwin", "platformFormatVersion": 1, "modules": {}, "includedPlatformExtras": []},
        out_zip,
    )
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        assert "platform/settings.json" in names
        assert not any("secrets.enc" in name for name in names)
        profile = json.loads(zf.read(PROFILE_NAME).decode("utf-8"))
        assert profile["sourcePlatform"] == "darwin"

    # A hand-crafted archive attempting to sneak platform/secrets.enc in is rejected.
    bad_zip = tmp_path / "crafted.zip"
    import hashlib

    vault_bytes = b"evil-vault"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("platform/secrets.enc", vault_bytes)
        zf.writestr(
            PROFILE_NAME,
            json.dumps({
                "schemaVersion": 1,
                "files": {"platform/secrets.enc": hashlib.sha256(vault_bytes).hexdigest()},
            }),
        )
    with pytest.raises(ContractError) as exc:
        inspect_and_stage_zip(bad_zip, tmp_path / "bad_stage")
    assert exc.value.code == "invalid_input"


def test_swap_and_rollback_preserve_target_secrets_enc_and_carry_source_platform(tmp_path: Path):
    data_dir = tmp_path / "target_data"
    user_dir = tmp_path / "target_user"
    platform_dir = data_dir / "platform"
    platform_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    # Target machine already owns an encrypted vault and an in-flight sidecar.
    vault_file = platform_dir / "secrets.enc"
    vault_tmp = platform_dir / ".secrets.enc.abcd1234.tmp"
    vault_file.write_bytes(b"TARGET-LOCAL-ENCRYPTED-VAULT")
    vault_tmp.write_bytes(b"TARGET-LOCAL-TMP")
    (platform_dir / "settings.json").write_text('{"global":{"theme":"dark"},"workspaces":{}}', encoding="utf-8")

    assert is_protected_vault_path(vault_file, data_dir) is True
    assert is_protected_vault_path(vault_tmp, data_dir) is True
    assert is_protected_vault_path(platform_dir / "settings.json", data_dir) is False

    stage_dir = tmp_path / "stage"
    (stage_dir / "platform").mkdir(parents=True)
    (stage_dir / "platform" / "settings.json").write_text('{"global":{"theme":"light"},"workspaces":{}}', encoding="utf-8")

    # 1. Swap preserves secrets.enc and records sourcePlatform in pending-post-import.json.
    pending = execute_atomic_swap(
        data_dir=data_dir,
        user_dir=user_dir,
        stage_dir=stage_dir,
        profile={
            "schemaVersion": 1,
            "sourcePlatform": "darwin",
            "appVersion": "0.5.0",
            "platformFormatVersion": 1,
            "sourcePaths": {},
            "includedPlatformExtras": [],
            "modules": {},
            "thirdPartyModules": [],
        },
        module_specs={},
        backup_path=tmp_path / "backup.zip",
        skipped_modules=[],
    )
    assert pending["profile"]["sourcePlatform"] == "darwin"
    assert vault_file.read_bytes() == b"TARGET-LOCAL-ENCRYPTED-VAULT"
    assert vault_tmp.read_bytes() == b"TARGET-LOCAL-TMP"
    assert json.loads((platform_dir / "settings.json").read_text(encoding="utf-8"))["global"]["theme"] == "light"

    # 2. Even if a corrupted journal mentions secrets.enc, rollback skips it and restores settings.json cleanly.
    journal_path = platform_dir / JOURNAL_NAME
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    journal["entries"].append({
        "target": str(vault_file),
        "rollback": str(tmp_path / "nonexistent-rb"),
        "existed": False,
        "volume": "data",
    })
    journal_path.write_text(json.dumps(journal), encoding="utf-8")

    rollback_from_journal(journal_path)
    assert vault_file.read_bytes() == b"TARGET-LOCAL-ENCRYPTED-VAULT"
    assert vault_tmp.read_bytes() == b"TARGET-LOCAL-TMP"
    assert json.loads((platform_dir / "settings.json").read_text(encoding="utf-8"))["global"]["theme"] == "dark"
    assert not (platform_dir / PENDING_NAME).exists()

    # 3. Legacy archive lacking sourcePlatform defaults to "win32".
    stage_legacy = tmp_path / "stage_legacy"
    (stage_legacy / "platform").mkdir(parents=True)
    (stage_legacy / "platform" / "settings.json").write_text('{"global":{},"workspaces":{}}', encoding="utf-8")
    pending_legacy = execute_atomic_swap(
        data_dir=data_dir,
        user_dir=user_dir,
        stage_dir=stage_legacy,
        profile={"schemaVersion": 1, "platformFormatVersion": 1, "sourcePaths": {}, "modules": {}},
        module_specs={},
        backup_path=tmp_path / "backup2.zip",
        skipped_modules=[],
    )
    assert pending_legacy["profile"]["sourcePlatform"] == "win32"


def test_cross_os_source_path_normalization_and_prefix_remapping(tmp_path: Path):
    # Legacy Windows paths joined cleanly via POSIX slashes (never broken by OS-specific Path joining).
    assert _join_source_posix(r"C:\Users\Alice\AppData\Local\TALYX\Data", "modules", "quant") == (
        "C:/Users/Alice/AppData/Local/TALYX/Data/modules/quant"
    )
    assert _join_source_posix("/Users/alice/Library/Application Support/TALYX/Data/", "modules", "market") == (
        "/Users/alice/Library/Application Support/TALYX/Data/modules/market"
    )
    assert _join_source_posix("", "modules", "quant") == ""

    target_data = tmp_path / "mac_data" / "modules" / "quant"
    target_user = tmp_path / "mac_user" / "module-files" / "quant"
    target_data.mkdir(parents=True)
    target_user.mkdir(parents=True)

    # Windows source -> target remapping
    win_ctx = PostImportContext(
        sourcePlatform="win32",
        sourceDataDir=r"C:\Users\Alice\AppData\Local\TALYX\Data",
        sourceUserDir=r"C:\Users\Alice\AppData\Local\TALYX\Data",
        sourceModuleDataDir=_join_source_posix(r"C:\Users\Alice\AppData\Local\TALYX\Data", "modules", "quant"),
        sourceModuleUserDir=_join_source_posix(r"C:\Users\Alice\AppData\Local\TALYX\Data", "module-files", "quant"),
    )
    assert win_ctx.sourcePlatform == "win32"
    rules_win = build_path_replacements(win_ctx, target_data, target_user)
    remapped = remap_path_prefix(
        r"C:\Users\Alice\AppData\Local\TALYX\Data\module-files\quant\strategies\alpha.py",
        rules_win,
    )
    assert remapped == str((target_user / "strategies" / "alpha.py").resolve())

    # macOS source -> target remapping
    mac_ctx = PostImportContext(
        sourcePlatform="darwin",
        sourceDataDir="/Users/alice/Library/Application Support/TALYX/Data",
        sourceUserDir="/Users/alice/Library/Application Support/TALYX/Data",
        sourceModuleDataDir=_join_source_posix("/Users/alice/Library/Application Support/TALYX/Data", "modules", "quant"),
        sourceModuleUserDir=_join_source_posix("/Users/alice/Library/Application Support/TALYX/Data", "module-files", "quant"),
    )
    assert mac_ctx.sourcePlatform == "darwin"
    rules_mac = build_path_replacements(mac_ctx, target_data, target_user)
    remapped_mac = remap_path_prefix(
        "/Users/alice/Library/Application Support/TALYX/Data/module-files/quant/strategies/beta.py",
        rules_mac,
    )
    assert remapped_mac == str((target_user / "strategies" / "beta.py").resolve())

    # Regression M4: Unicode casefold length changes (ß <-> ss, İ <-> i\u0307) must NEVER truncate tail segments.
    eszett_remapped = remap_path_prefix(
        r"C:\Users\Straße\Data\strategies\alpha.py",
        [(r"C:\Users\STRASSE\Data", target_user)],
    )
    assert eszett_remapped == str((target_user / "strategies" / "alpha.py").resolve())

    dotted_i_remapped = remap_path_prefix(
        "C:/Users/i\u0307stanbul/Data/notes/plan.md",
        [("C:/Users/İstanbul/Data", target_user)],
    )
    assert dotted_i_remapped == str((target_user / "notes" / "plan.md").resolve())

    exact_eszett = remap_path_prefix(
        r"C:\Users\Straße\Data",
        [(r"C:\Users\STRASSE\Data", target_user)],
    )
    assert exact_eszett == str(target_user.resolve())

    # Prefix segment boundary must still be respected (no false match on sibling prefix).
    assert remap_path_prefix(r"C:\Users\Straße2\Data\a.py", [(r"C:\Users\STRASSE\Data", target_user)]) is None


def test_cross_os_external_workspace_paths_become_unbound_paths(tmp_path: Path):
    folders_root = tmp_path / "workspaces"
    folders_root.mkdir()
    persisted = {"called": False}

    class _FakeWorkspaces:
        def __init__(self):
            self.folders_root = folders_root
            self.private_roots = ()
            self.folders = {
                "ws-win-ext": r"C:\External\Research",
                "ws-mac-ext": "/Users/alice/External/Research",
            }

        async def list_saved(self):
            return {"saved": [{"workspaceId": "ws-win-ext", "name": "WinExt"}, {"workspaceId": "ws-mac-ext", "name": "MacExt"}]}

        async def persist(self):
            persisted["called"] = True

    service = SimpleNamespace(host=SimpleNamespace(workspaces=_FakeWorkspaces()))
    unbound: list[dict] = []
    asyncio.run(
        _remap_workspace_folders(
            service,  # type: ignore[arg-type]
            {"ownWorkspaceFolders": {}},
            unbound,
            lambda name: bool(name),
        )
    )
    assert persisted["called"] is True
    assert {item["oldPath"] for item in unbound} == {r"C:\External\Research", "/Users/alice/External/Research"}


def _write_third_party_module(root: Path, mod_id: str, name: str, *, platforms=None) -> Path:
    mod_dir = root / mod_id
    (mod_dir / "public").mkdir(parents=True)
    manifest: dict = {
        "manifestVersion": 5,
        "id": mod_id,
        "name": name,
        "version": "1.0.0",
        "entries": {"backend": "backend.mod"},
    }
    if platforms is not None:
        manifest["platforms"] = platforms
    (mod_dir / "talyx.module.json").write_text(json.dumps(manifest), encoding="utf-8")
    (mod_dir / "public" / "contract.json").write_text(json.dumps({"module": mod_id}), encoding="utf-8")
    return mod_dir


def test_manifest_schema_accepts_valid_platforms_and_rejects_invalid(tmp_path: Path):
    valid_dir = _write_third_party_module(tmp_path, "valid_plat", "Valid", platforms=["win32", "darwin"])
    parsed = read_manifest(valid_dir)
    assert parsed["platforms"] == ["win32", "darwin"]

    omitted_dir = _write_third_party_module(tmp_path, "omitted_plat", "Cross Platform")
    assert "platforms" not in read_manifest(omitted_dir)

    for idx, bad_platforms in enumerate(([], ["win32", "win32"], ["macos"], "win32", [123])):
        bad_dir = _write_third_party_module(tmp_path, f"bad_plat_{idx}", "Bad", platforms=bad_platforms)
        with pytest.raises(ContractError) as exc:
            read_manifest(bad_dir)
        assert exc.value.code == "invalid_module"


def test_incompatible_platform_third_party_module_disables_only_itself_via_real_catalog(tmp_path: Path):
    other_platform = "darwin" if sys.platform == "win32" else "win32"
    assert _incompatible_platforms_for_manifest({"platforms": [other_platform]}) == [other_platform]
    assert _incompatible_platforms_for_manifest({"platforms": [sys.platform]}) is None
    assert _incompatible_platforms_for_manifest({}) is None

    official_root = tmp_path / "official"
    installed_root = tmp_path / "installed"
    state_path = tmp_path / "platform" / "modules.json"
    envs_root = tmp_path / "envs"
    official_root.mkdir()
    installed_root.mkdir()
    state_path.parent.mkdir(parents=True)

    _write_third_party_module(installed_root, "other_os_mod", "Other OS Mod", platforms=[other_platform])
    _write_third_party_module(installed_root, "good_3m", "Good Mod", platforms=[sys.platform])

    catalog = Catalog(official_root, installed_root, state_path, envs_root)
    catalog.discover()
    assert catalog.skipped == {}
    assert set(catalog.modules) == {"other_os_mod", "good_3m"}

    started: list[str] = []

    class _ReadyProc:
        state = "ready"
        problem = None

        def __init__(self):
            self.ready_event = asyncio.Event()
            self.ready_event.set()

    async def start_module(item):
        started.append(item.id)
        return _ReadyProc()

    host = SimpleNamespace(
        catalog=catalog,
        config=SimpleNamespace(only=None),
        supervisor=SimpleNamespace(processes={}),
        start_module=start_module,
    )
    service = SimpleNamespace(host=host)
    warnings: list[str] = []

    asyncio.run(
        _start_third_party_modules(
            service,  # type: ignore[arg-type]
            warnings,
            lambda ids, _cat: sorted(ids),
        )
    )

    assert catalog.modules["other_os_mod"].enabled is False
    assert "other_os_mod" in catalog.disabled
    assert catalog.modules["good_3m"].enabled is True
    assert started == ["good_3m"]
    saved_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "other_os_mod" in saved_state["disabled"]
    assert "good_3m" not in saved_state["disabled"]
    assert any("Other OS Mod" in w and sys.platform in w for w in warnings)
