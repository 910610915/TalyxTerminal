"""Batch 2 tests: module manifest previews, Catalog validation/digest, static whitelist, and pinnedModules lifecycle."""

from __future__ import annotations

import json
import logging
import os
import shutil
import struct
import sys
from pathlib import Path

import httpx
import pytest
from talyx_sdk import ContractError

from host.catalog import MAX_PREVIEW_BYTES, Catalog, _digest, read_manifest
from tests.platform.harness import FIXTURES, run, running, write_contract

ROOT = Path(__file__).resolve().parents[2]

# Minimal valid bitmap byte payloads (magic headers + valid short headers).
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_BYTES = b"RIFF" + struct.pack("<I", 20) + b"WEBP" + b"VP8 " + b"\x00" * 12
FAKE_SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def _make_module(
    folder: Path,
    module_id: str,
    *,
    name: str | None = None,
    launcher: bool = True,
    frontend_entry: str | None = "frontend/module.js",
    preview: str | None = None,
    preview_light: str | None = None,
    preview_bytes: bytes | None = None,
    preview_light_bytes: bytes | None = None,
) -> Path:
    mod_dir = folder / module_id
    shutil.copytree(FIXTURES / "late", mod_dir)
    manifest = json.loads((mod_dir / "talyx.module.json").read_text(encoding="utf-8"))
    manifest["id"] = module_id
    manifest["name"] = name or module_id.title()
    manifest["entries"] = {"backend": "backend.entry"}
    if frontend_entry is not None:
        manifest["entries"]["frontend"] = frontend_entry
        entry_path = mod_dir / frontend_entry
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text("export function activate() {}\n", encoding="utf-8")
    if launcher:
        manifest["panels"] = {"main": {"title": manifest["name"], "launcher": True}}
    else:
        manifest.pop("panels", None)
    if preview is not None:
        manifest["preview"] = preview
    if preview_light is not None:
        manifest["previewLight"] = preview_light
    (mod_dir / "talyx.module.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    entry = mod_dir / "backend" / "entry.py"
    entry.write_text(entry.read_text(encoding="utf-8").replace('Module("late")', f'Module("{module_id}")'), encoding="utf-8")
    folder_str = str(folder)
    added_path = folder_str not in sys.path
    if added_path:
        sys.path.insert(0, folder_str)
    try:
        write_contract(mod_dir)
    finally:
        if added_path and folder_str in sys.path:
            sys.path.remove(folder_str)
        for loaded in [k for k in sys.modules if k == module_id or k.startswith(module_id + ".")]:
            del sys.modules[loaded]

    if preview and preview_bytes is not None:
        p = mod_dir / preview
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(preview_bytes)
    if preview_light and preview_light_bytes is not None:
        p = mod_dir / preview_light
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(preview_light_bytes)
    return mod_dir


def test_official_modules_ship_valid_dual_theme_previews():
    for module_id in ("chart", "market", "quant", "agent", "developer"):
        mod_dir = ROOT / "modules" / module_id
        manifest = read_manifest(mod_dir)
        assert manifest.get("preview") == "frontend/preview.webp"
        assert manifest.get("previewLight") == "frontend/preview-light.webp"
        for rel in (manifest["preview"], manifest["previewLight"]):
            path = mod_dir / rel
            assert path.is_file(), f"Missing {path}"
            data = path.read_bytes()
            assert len(data) <= 150 * 1024, f"{path} exceeds 150 KB ({len(data)} bytes)"
            assert data[:4] == b"RIFF" and data[8:12] == b"WEBP", f"{path} is not WebP"


def test_manifest_schema_validates_preview_paths(tmp_path):
    mod = _make_module(tmp_path, "validmod", preview="frontend/preview.webp", preview_light="frontend/assets/light.png")
    # read_manifest does schema-only check (missing disk file does not fail read_manifest)
    parsed = read_manifest(mod)
    assert parsed["preview"] == "frontend/preview.webp"

    for bad_path in (
        "frontend/icon.svg",
        "backend/preview.png",
        "frontend/../backend/preview.png",
        "/abs/frontend/preview.png",
        "frontend/sub/../../escape.webp",
    ):
        manifest = json.loads((mod / "talyx.module.json").read_text(encoding="utf-8"))
        manifest["preview"] = bad_path
        (mod / "talyx.module.json").write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(ContractError) as exc:
            read_manifest(mod)
        assert exc.value.code == "invalid_module", bad_path


def test_catalog_load_warns_and_strips_invalid_previews_without_blocking(tmp_path, caplog):
    catalog = Catalog(tmp_path / "official", tmp_path / "installed", tmp_path / "state.json", tmp_path / "envs")

    # 1. Valid PNG + WebP pass and affect _digest
    good = _make_module(
        tmp_path / "official",
        "goodmod",
        preview="frontend/p.png",
        preview_light="frontend/pl.webp",
        preview_bytes=PNG_BYTES,
        preview_light_bytes=WEBP_BYTES,
    )
    loaded_good = catalog.load(good, "official")
    assert loaded_good.manifest["preview"] == "frontend/p.png"
    assert loaded_good.manifest["previewLight"] == "frontend/pl.webp"
    d1 = _digest(good, loaded_good.manifest, loaded_good.contract)
    (good / "frontend/p.png").write_bytes(PNG_BYTES + b"changed")
    d2 = _digest(good, loaded_good.manifest, loaded_good.contract)
    assert d1 != d2
    (good / "frontend/pl.webp").write_bytes(WEBP_BYTES + b"changed")
    d3 = _digest(good, loaded_good.manifest, loaded_good.contract)
    assert d2 != d3

    # 2. Disguised SVG as .png -> warns and strips to None, module still loads
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="talyx.catalog"):
        svg_mod = _make_module(
            tmp_path / "installed",
            "svgmod",
            preview="frontend/fake.png",
            preview_bytes=FAKE_SVG_BYTES,
        )
        loaded_svg = catalog.load(svg_mod, "installed")
    assert loaded_svg.manifest["preview"] is None
    assert any("svgmod" in rec.message for rec in caplog.records)

    # 3. Missing file -> stripped to None, module still loads
    missing_mod = _make_module(tmp_path / "installed", "missingmod", preview="frontend/missing.webp")
    loaded_missing = catalog.load(missing_mod, "installed")
    assert loaded_missing.manifest["preview"] is None

    # 4. Oversized (> 4 MiB) -> stripped to None, module still loads
    big_mod = _make_module(
        tmp_path / "installed",
        "bigmod",
        preview="frontend/big.jpg",
        preview_bytes=JPEG_BYTES + b"\x00" * (MAX_PREVIEW_BYTES + 16),
    )
    loaded_big = catalog.load(big_mod, "installed")
    assert loaded_big.manifest["preview"] is None

    # 5. Symlink or Windows directory junction -> stripped to None, module still loads
    sym_mod = _make_module(tmp_path / "installed", "symmod", preview="frontend/linked/p.png")
    outside_dir = tmp_path / "outside_assets"
    outside_dir.mkdir()
    (outside_dir / "p.png").write_bytes(PNG_BYTES)
    link_dir = sym_mod / "frontend" / "linked"
    link_dir.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import subprocess
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link_dir), str(outside_dir)], check=True, capture_output=True)
    else:
        os.symlink(outside_dir, link_dir, target_is_directory=True)
    try:
        loaded_sym = catalog.load(sym_mod, "installed")
        assert loaded_sym.manifest["preview"] is None
    finally:
        if os.name == "nt" and link_dir.is_junction():
            os.rmdir(link_dir)
        elif link_dir.is_symlink():
            link_dir.unlink()


def test_module_file_serves_whitelisted_previews_for_nested_or_backend_only_modules(tmp_path):
    async def scenario():
        nested_src = _make_module(
            tmp_path / "src",
            "nestedfe",
            frontend_entry="frontend/dist/module.js",
            preview="frontend/preview.png",
            preview_light="frontend/preview-light.webp",
            preview_bytes=PNG_BYTES,
            preview_light_bytes=WEBP_BYTES,
        )
        backend_only_src = _make_module(
            tmp_path / "src",
            "backonly",
            frontend_entry=None,
            preview="frontend/preview.jpg",
            preview_bytes=JPEG_BYTES,
        )
        # Also drop an undeclared file under frontend/ of backend-only module to confirm it stays 403
        (backend_only_src / "frontend" / "secret.png").write_bytes(PNG_BYTES)
        disguised_src = _make_module(
            tmp_path / "src",
            "badpreview",
            frontend_entry=None,
            preview="frontend/fake.png",
            preview_bytes=FAKE_SVG_BYTES,
        )

        async with running(tmp_path, test_modules=("echo",)) as platform:
            await platform.call("platform.modules.install", {"path": str(nested_src)})
            await platform.call("platform.modules.install", {"path": str(backend_only_src)})
            await platform.call("platform.modules.install", {"path": str(disguised_src)})
            base = f"http://127.0.0.1:{platform.port}"
            async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
                r1 = await client.get(f"{base}/api/modules/nestedfe/files/d1/frontend/preview.png")
                assert r1.status_code == 200 and r1.content == PNG_BYTES
                r2 = await client.get(f"{base}/api/modules/nestedfe/files/d1/frontend/preview-light.webp")
                assert r2.status_code == 200 and r2.content == WEBP_BYTES
                assert r2.headers.get("content-type", "").startswith("image/webp")
                r3 = await client.get(f"{base}/api/modules/backonly/files/d1/frontend/preview.jpg")
                assert r3.status_code == 200 and r3.content == JPEG_BYTES
                r4 = await client.get(f"{base}/api/modules/backonly/files/d1/frontend/secret.png")
                assert r4.status_code == 403
                r5 = await client.get(f"{base}/api/modules/badpreview/files/d1/frontend/fake.png")
                assert r5.status_code == 403

    run(scenario())


def test_pinned_modules_validation_lifecycle_and_stale_filtering(tmp_path):
    async def scenario():
        # Create staged 3m with launcher, in-place 3m with launcher, and 3m without launcher
        staged_mod = _make_module(tmp_path / "src", "ext_staged", name="Staged Ext", launcher=True)
        no_panel_mod = _make_module(tmp_path / "src", "ext_nopanel", name="No Panel Ext", launcher=False)

        async with running(tmp_path, test_modules=("echo",)) as platform:
            # Make echo declare a launcher panel in memory? Wait: fixture echo may or may not have launcher panel.
            # Install staged_mod first and verify default None stays None.
            initial = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert initial["values"]["pinnedModules"]["value"] is None
            assert initial["values"]["pinnedModules"]["globalOnly"] is True

            # Workspace-level write and AI global write are rejected
            ws_id = await platform.workspace("open")
            with pytest.raises(ContractError) as exc_ws:
                await platform.call("platform.settings.write", {
                    "module": "platform", "workspaceId": ws_id, "values": {"pinnedModules": []},
                })
            assert exc_ws.value.code == "permission_denied"
            with pytest.raises(ContractError) as exc_ai:
                await platform.call(
                    "platform.settings.write",
                    {"module": "platform", "workspaceId": "global", "values": {"pinnedModules": []}},
                    caller={"origin": "ai", "module": None, "workspaceId": ws_id, "ai": {"client": "test"}},
                )
            assert exc_ai.value.code == "permission_denied"

            # Empty list [] is allowed
            empty_res = await platform.call("platform.settings.write", {
                "module": "platform", "workspaceId": "global", "values": {"pinnedModules": []},
            })
            assert empty_res["values"]["pinnedModules"]["value"] == []

            # Install staged_mod (staged install branch) -> auto-appended since pinnedModules is a concrete list < 10
            await platform.call("platform.modules.install", {"path": str(staged_mod)})
            await platform.ready("ext_staged")
            after_staged = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert after_staged["values"]["pinnedModules"]["value"] == ["ext_staged"]

            # Install no_panel_mod (no launcher panel) -> NOT auto-appended, and explicit write rejected
            await platform.call("platform.modules.install", {"path": str(no_panel_mod)})
            await platform.ready("ext_nopanel")
            after_nopanel = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert after_nopanel["values"]["pinnedModules"]["value"] == ["ext_staged"]
            with pytest.raises(ContractError) as exc_nopanel:
                await platform.call("platform.settings.write", {
                    "module": "platform", "workspaceId": "global", "values": {"pinnedModules": ["ext_nopanel"]},
                })
            assert exc_nopanel.value.code == "invalid_input"

            # Unknown ID rejected; duplicates deduplicated
            with pytest.raises(ContractError) as exc_unknown:
                await platform.call("platform.settings.write", {
                    "module": "platform", "workspaceId": "global", "values": {"pinnedModules": ["ghost"]},
                })
            assert exc_unknown.value.code == "invalid_input"

            # Duplicates deduplicated even when raw payload exceeds 10 entries
            dedup_res = await platform.call("platform.settings.write", {
                "module": "platform", "workspaceId": "global", "values": {"pinnedModules": ["ext_staged"] * 11},
            })
            assert dedup_res["values"]["pinnedModules"]["value"] == ["ext_staged"]

            # In-place install branch (folder already in installed-modules/) -> auto-appended!
            inplace_dir = _make_module(platform.host.catalog.installed_root, "ext_inplace", name="Inplace Ext", launcher=True)
            await platform.call("platform.modules.install", {"path": str(inplace_dir)})
            await platform.ready("ext_inplace")
            after_inplace = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert after_inplace["values"]["pinnedModules"]["value"] == ["ext_staged", "ext_inplace"]

            # Stale ID injected (simulating cross-machine import where a 3m wasn't bundled) is filtered on read
            platform.host.settings.values["global"]["platform"]["pinnedModules"] = ["ext_staged", "missing_from_other_pc", "ext_inplace"]
            sanitized = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert sanitized["values"]["pinnedModules"]["value"] == ["ext_staged", "ext_inplace"]

            # Over 10 unique items rejected with clean localized message
            with pytest.raises(ContractError) as exc_max:
                await platform.call("platform.settings.write", {
                    "module": "platform", "workspaceId": "global", "values": {"pinnedModules": [f"m{i}" for i in range(11)]},
                })
            assert exc_max.value.code == "invalid_input"
            assert "10" in exc_max.value.message
            assert "is too long" not in exc_max.value.message

            # Disable removes from pinnedModules; disabled module cannot be pinned
            await platform.call("platform.modules.disable", {"id": "ext_staged"})
            after_disable = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert after_disable["values"]["pinnedModules"]["value"] == ["ext_inplace"]
            with pytest.raises(ContractError) as exc_dis:
                await platform.call("platform.settings.write", {
                    "module": "platform", "workspaceId": "global", "values": {"pinnedModules": ["ext_staged"]},
                })
            assert exc_dis.value.code == "invalid_input"

            # Uninstall removes from pinnedModules
            await platform.call("platform.modules.uninstall", {"id": "ext_inplace"})
            after_uninstall = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert after_uninstall["values"]["pinnedModules"]["value"] == []

            # Uninstalling an unreadable/skipped third-party module also strips its raw ID from settings.json
            from host.catalog import UnreadableModule

            broken_dir = platform.host.catalog.installed_root / "ext_broken"
            broken_dir.mkdir(parents=True, exist_ok=True)
            (broken_dir / "talyx.module.json").write_text("{not-json", encoding="utf-8")
            skipped = UnreadableModule(broken_dir, "installed", "Broken", "corrupt manifest")
            platform.host.catalog.skipped[skipped.key] = skipped
            platform.host.settings.values["global"]["platform"]["pinnedModules"] = ["ext_broken"]
            await platform.call("platform.modules.uninstall", {"id": skipped.key})
            assert platform.host.settings.values["global"]["platform"]["pinnedModules"] == []

    run(scenario())


def test_pinned_modules_does_not_evict_when_already_at_ten_and_ignores_stale_slots(tmp_path):
    async def scenario():
        async with running(tmp_path, test_modules=("echo",)) as platform:
            # Register 10 lightweight mock pinnable entries in catalog directly to verify the cap of 10 cleanly
            from host.catalog import Installed

            for i in range(10):
                mid = f"cap_{i}"
                platform.host.catalog.modules[mid] = Installed(
                    id=mid,
                    directory=tmp_path,
                    manifest={"manifestVersion": 5, "id": mid, "name": mid, "version": "1.0.0", "entries": {},
                              "panels": {"main": {"title": mid, "launcher": True}}},
                    contract={"module": mid, "actions": {}, "streams": {}, "events": {}, "extensionPoints": {}, "settings": {}, "$defs": {}},
                    source="installed",
                    digest=mid,
                    enabled=True,
                )
            ten = [f"cap_{i}" for i in range(10)]
            await platform.call("platform.settings.write", {
                "module": "platform", "workspaceId": "global", "values": {"pinnedModules": ten},
            })
            extra_mod = _make_module(tmp_path / "src", "ext_eleventh", name="Eleventh", launcher=True)
            await platform.call("platform.modules.install", {"path": str(extra_mod)})
            await platform.ready("ext_eleventh")
            res = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert res["values"]["pinnedModules"]["value"] == ten

            # Stale IDs from cross-machine migration must NOT consume the 10-slot cap on new install
            platform.host.settings.values["global"]["platform"]["pinnedModules"] = [
                *[f"cap_{i}" for i in range(8)], "stale_a", "stale_b",
            ]
            twelfth_mod = _make_module(tmp_path / "src", "ext_twelfth", name="Twelfth", launcher=True)
            await platform.call("platform.modules.install", {"path": str(twelfth_mod)})
            await platform.ready("ext_twelfth")
            res2 = await platform.call("platform.settings.read", {
                "module": "platform", "workspaceId": "global", "keys": ["pinnedModules"],
            })
            assert res2["values"]["pinnedModules"]["value"] == [*[f"cap_{i}" for i in range(8)], "ext_twelfth"]

    run(scenario())
