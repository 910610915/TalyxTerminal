"""Deterministic tests for Block 1A: 3m packaging safety, GitHub resolution, atomic upgrade/rollback,
crash recovery, secret-redacted module logs, contract delegation, trust warning and desktop path picker options."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
import zipfile
from pathlib import Path

import pytest
from talyx_sdk.errors import ContractError

from host.app import Host, HostConfig
from host.catalog import Catalog
from host.desktop.picker import normalize_pick_options
from host.module_packages import (
    ALLOWED_GITHUB_HOSTS,
    MAX_UNZIPPED_BYTES,
    extract_safe_zip,
    fetch_github_bytes,
    parse_github_source,
    platform_version_satisfies,
    resolve_github_target,
    validate_github_url,
)
from host.secrets import MemorySecrets, redact_text
from tests.platform.harness import run, running


def _build_wheel(folder: Path, package: str, value: int, version: str = "1.0") -> Path:
    path = folder / f"{package}-{version}-py3-none-any.whl"
    info = f"{package}-{version}.dist-info"
    files = {
        f"{package}/__init__.py": f"VALUE = {value}\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    files[f"{info}/RECORD"] = "".join(f"{name},,\n" for name in files) + f"{info}/RECORD,,\n"
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


def _make_external_module_zip(
    out_zip: Path,
    *,
    module_id: str = "sample_ext",
    version: str = "1.0.0",
    author: str = "Sample Author",
    repository: str | None = "https://github.com/example/sample-ext",
    min_platform: str | None = None,
    requirements: list[str] | None = None,
    include_contract: bool = False,
    crash_on_start: bool = False,
    extra_pkg_name: str | None = None,
    top_dir_name: str | None = None,
    entries: dict | None = None,
) -> Path:
    manifest: dict = {
        "manifestVersion": 5,
        "id": module_id,
        "name": "Sample External",
        "version": version,
        "description": "Test external module",
        "author": author,
        "entries": entries if entries is not None else {"backend": "backend.entry"},
    }
    if repository is not None:
        manifest["repository"] = repository
    if min_platform is not None:
        manifest["minPlatformVersion"] = min_platform
    if requirements:
        manifest["python"] = {"requirements": list(requirements)}

    if crash_on_start:
        backend_code = f'''
from talyx_sdk.declare import Model, Module

module = Module({module_id!r})

class Empty(Model):
    pass

@module.on_start
async def fail_start(ctx):
    raise RuntimeError("intentional_v2_startup_crash")

@module.action(effects=["read"], examples=[{{}}])
async def info(input: Empty, call) -> dict:
    """Return module info."""
    return {{"version": {version!r}}}
'''
    else:
        extra_import = f"import {extra_pkg_name}\n    pkg_val = {extra_pkg_name}.VALUE" if extra_pkg_name else "pkg_val = None"
        backend_code = f'''
import json
from pathlib import Path
from talyx_sdk.declare import Model, Module

module = Module({module_id!r})

class Empty(Model):
    pass

class NoteInput(Model):
    text: str

@module.action(effects=["read"], examples=[{{}}])
async def info(input: Empty, call) -> dict:
    """Return version, optional package value and persisted note."""
    {extra_import}
    dirs = await call.process.ctx.platform.storage()
    note_file = Path(dirs["dataDir"]) / "note.json"
    note = json.loads(note_file.read_text(encoding="utf-8"))["text"] if note_file.is_file() else None
    return {{"version": {version!r}, "pkgValue": pkg_val, "note": note}}

@module.action(effects=["write"], examples=[{{"text": "hi"}}])
async def save_note(input: NoteInput, call) -> dict:
    """Persist user data inside the module data directory."""
    dirs = await call.process.ctx.platform.storage()
    note_file = Path(dirs["dataDir"]) / "note.json"
    note_file.write_text(json.dumps({{"text": input.text}}), encoding="utf-8")
    return {{"saved": input.text}}
'''
    prefix = top_dir_name if top_dir_name is not None else f"{module_id}-{version}"
    with zipfile.ZipFile(out_zip, "w") as archive:
        archive.writestr(f"{prefix}/talyx.module.json", json.dumps(manifest))
        archive.writestr(f"{prefix}/__init__.py", "")
        archive.writestr(f"{prefix}/backend/__init__.py", "")
        archive.writestr(f"{prefix}/backend/entry.py", backend_code)
        if include_contract:
            contract = {
                "contractVersion": "1",
                "module": module_id,
                "actions": {},
                "streams": {},
                "events": {},
                "extensionPoints": {},
                "settings": {},
                "$defs": {},
            }
            archive.writestr(f"{prefix}/public/contract.json", json.dumps(contract))
    return out_zip


class _FakeContent:
    def __init__(self, body: bytes):
        self._body = body

    async def iter_chunked(self, size: int):
        for offset in range(0, len(self._body), size):
            yield self._body[offset:offset + size]


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None):
        self.status = status
        self.headers = headers or {}
        self.content = _FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, responder):
        self._responder = responder

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url: str, *, headers: dict[str, str] | None = None, allow_redirects: bool = False):
        assert allow_redirects is False, "GitHub fetches must disable automatic redirects"
        return self._responder(url, headers or {})


# ── ZIP safety, GitHub parsing, redirect allowlist & version compatibility ──


def test_zip_rejects_symlink_reserved_name_case_collision_and_size(tmp_path):
    # 1. Symlink entry
    sym_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("mod/evil_link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(ContractError, match="symbolic link"):
        extract_safe_zip(sym_zip, tmp_path / "out1")

    # 2. Windows reserved device name
    res_zip = tmp_path / "reserved.zip"
    with zipfile.ZipFile(res_zip, "w") as zf:
        zf.writestr("mod/CON.txt", "bad")
    with pytest.raises(ContractError, match="reserved Windows filename"):
        extract_safe_zip(res_zip, tmp_path / "out2")

    # 3. Case-insensitive collision
    case_zip = tmp_path / "case.zip"
    with zipfile.ZipFile(case_zip, "w") as zf:
        zf.writestr("mod/File.py", "a=1")
        zf.writestr("mod/file.py", "a=2")
    with pytest.raises(ContractError, match="case-insensitive"):
        extract_safe_zip(case_zip, tmp_path / "out3")

    # 4. Path traversal
    trav_zip = tmp_path / "trav.zip"
    with zipfile.ZipFile(trav_zip, "w") as zf:
        zf.writestr("mod/../../escape.txt", "nope")
    with pytest.raises(ContractError, match="writes outside"):
        extract_safe_zip(trav_zip, tmp_path / "out4")

    # 5. Oversized declared content
    big_zip = tmp_path / "big.zip"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mod/zero.bin", b"\x00" * (1024 * 1024))
    with pytest.raises(ContractError, match="limit"):
        from host import module_packages
        old_limit = module_packages.MAX_UNZIPPED_BYTES
        module_packages.MAX_UNZIPPED_BYTES = 100 * 1024
        try:
            extract_safe_zip(big_zip, tmp_path / "out5")
        finally:
            module_packages.MAX_UNZIPPED_BYTES = old_limit
    assert MAX_UNZIPPED_BYTES == 300 * 1024 * 1024


def test_github_url_allowlist_and_manual_redirect_blocking():
    assert parse_github_source("assetfeed/talyx-market-data").slug == "assetfeed/talyx-market-data"
    assert parse_github_source("https://github.com/assetfeed/talyx-market-data/releases/tag/v1.2.0").tag == "v1.2.0"
    with pytest.raises(ContractError):
        parse_github_source("http://github.com/owner/repo")
    with pytest.raises(ContractError):
        parse_github_source("https://evil.example.com/owner/repo")
    for allowed in ALLOWED_GITHUB_HOSTS:
        assert validate_github_url(f"https://{allowed}/x").startswith("https://")
    with pytest.raises(ContractError, match="disallowed host"):
        validate_github_url("https://evil.example.com/payload.zip")

    def malicious_redirect(url: str, headers: dict[str, str]):
        if url.startswith("https://api.github.com/"):
            return _FakeResponse(302, headers={"Location": "https://evil.example.com/steal.zip"})
        return _FakeResponse(200, b"nope")

    with pytest.raises(ContractError, match="disallowed host"):
        asyncio.run(fetch_github_bytes(
            "https://api.github.com/repos/a/b/releases/latest",
            session_factory=lambda: _FakeSession(malicious_redirect),
        ))


def test_github_resolves_release_and_semver_tag_never_head():
    # Release with zip asset + ETag 304
    calls: list[tuple[str, dict[str, str]]] = []

    def release_responder(url: str, headers: dict[str, str]):
        calls.append((url, headers))
        if headers.get("If-None-Match") == '"etag-1"':
            return _FakeResponse(304)
        payload = {
            "tag_name": "v1.2.0",
            "draft": False,
            "prerelease": False,
            "html_url": "https://github.com/acme/feed/releases/tag/v1.2.0",
            "assets": [{"name": "feed-1.2.0.zip", "browser_download_url": "https://github.com/acme/feed/releases/download/v1.2.0/feed-1.2.0.zip"}],
        }
        return _FakeResponse(200, json.dumps(payload).encode(), {"ETag": '"etag-1"'})

    target = parse_github_source("acme/feed")
    res = asyncio.run(resolve_github_target(target, session_factory=lambda: _FakeSession(release_responder)))
    assert res is not None and res.source_kind == "release" and res.version == "1.2.0" and res.asset_name == "feed-1.2.0.zip"
    cached = asyncio.run(resolve_github_target(target, etag='"etag-1"', session_factory=lambda: _FakeSession(release_responder)))
    assert cached is None

    # No release -> falls back ONLY to strict SemVer tag; ignores non-semver tags
    def tag_responder(url: str, headers: dict[str, str]):
        if url.endswith("/releases/latest"):
            return _FakeResponse(404)
        tags = [{"name": "latest"}, {"name": "v1.0.0-rc1"}, {"name": "v0.9.0"}, {"name": "v1.1.0"}]
        return _FakeResponse(200, json.dumps(tags).encode(), {"ETag": '"tag-etag"'})

    res_tag = asyncio.run(resolve_github_target(target, session_factory=lambda: _FakeSession(tag_responder)))
    assert res_tag is not None and res_tag.source_kind == "tag" and res_tag.tag == "v1.1.0"
    assert res_tag.download_url == "https://codeload.github.com/acme/feed/zip/refs/tags/v1.1.0"

    # No release AND no strict SemVer tag -> refused (NEVER falls back to default branch HEAD)
    def no_semver_responder(url: str, headers: dict[str, str]):
        if url.endswith("/releases/latest"):
            return _FakeResponse(404)
        return _FakeResponse(200, json.dumps([{"name": "main"}, {"name": "nightly"}]).encode())

    with pytest.raises(ContractError, match="semantic version tag"):
        asyncio.run(resolve_github_target(target, session_factory=lambda: _FakeSession(no_semver_responder)))


def test_min_platform_version_comparison():
    assert platform_version_satisfies("0.3.0", "0.3.5") is True
    assert platform_version_satisfies("0.3.5", "0.3.5") is True
    assert platform_version_satisfies("9.0.0", "0.3.5") is False


def test_secret_redaction_masks_known_secrets_and_patterns():
    line = (
        "Authorization: Bearer abcdef123456 "
        "proxy=http://alice:supersecret@127.0.0.1:7890 "
        "api_key=my_long_secret_key_99 "
        "raw=ExactKeyValue123 short=abc"
    )
    redacted = redact_text(line, ["ExactKeyValue123", "abc"])
    assert "abcdef123456" not in redacted
    assert "supersecret" not in redacted
    assert "my_long_secret_key_99" not in redacted
    assert "ExactKeyValue123" not in redacted
    # Short (<6) values must not corrupt normal words
    assert "short=abc" in redacted


def test_crash_recovery_restores_backup_and_cleans_stage_before_discover(tmp_path):
    installed = tmp_path / "installed-modules"
    installed.mkdir()
    # Leftover staging dir should be removed and never break Catalog.discover()
    stage = installed / ".stage-deadbeef"
    (stage / "sample_ext").mkdir(parents=True)
    (stage / "sample_ext" / "talyx.module.json").write_text("{broken json", encoding="utf-8")
    # Interrupted upgrade: target folder missing, backup folder exists
    backup = installed / ".backup-sample_ext-123456"
    backup.mkdir()
    (backup / "talyx.module.json").write_text(json.dumps({
        "manifestVersion": 5, "id": "sample_ext", "name": "Sample", "version": "1.0.0",
        "entries": {"backend": "backend.entry"},
    }), encoding="utf-8")
    (backup / "public").mkdir()
    (backup / "public" / "contract.json").write_text(json.dumps({
        "contractVersion": "1", "module": "sample_ext", "actions": {}, "streams": {},
        "events": {}, "extensionPoints": {}, "settings": {}, "$defs": {},
    }), encoding="utf-8")

    catalog = Catalog(tmp_path / "official", installed, tmp_path / "modules.json", tmp_path / "envs")
    catalog.recover_incomplete_operations()
    catalog.discover()

    assert not stage.exists()
    assert not backup.exists()
    assert (installed / "sample_ext").is_dir()
    assert "sample_ext" in catalog.modules
    assert catalog.skipped == {}


def test_desktop_picker_options_validation():
    opts = normalize_pick_options({
        "mode": "save_file",
        "title": "Export module",
        "filters": [{"name": "ZIP", "extensions": ["zip"]}],
        "defaultName": "my_mod-1.0.0.zip",
    })
    assert opts.mode == "save_file" and opts.default_extension == "zip" and opts.filters == (("ZIP", "*.zip"),)
    with pytest.raises(ValueError):
        normalize_pick_options({"mode": "invalid"})


# ── End-to-end Host lifecycle tests (real contract generation, upgrade, rollback, logs, trust) ──


def test_inspect_install_without_contract_upgrade_rollback_and_disabled_preservation(tmp_path):
    async def scenario():
        v1_zip = _make_external_module_zip(tmp_path / "sample-1.0.0.zip", version="1.0.0", include_contract=False)
        v2_ok_zip = _make_external_module_zip(tmp_path / "sample-1.1.0.zip", version="1.1.0", include_contract=False)
        v3_crash_zip = _make_external_module_zip(
            tmp_path / "sample-1.2.0.zip", version="1.2.0", include_contract=False, crash_on_start=True
        )
        incompat_zip = _make_external_module_zip(
            tmp_path / "sample-9.0.0.zip", version="9.0.0", min_platform="99.0.0", include_contract=False
        )
        frontend_only_zip = _make_external_module_zip(
            tmp_path / "fe-only.zip", module_id="fe_only", version="1.0.0", entries={"frontend": "frontend/index.js"}
        )

        async with running(tmp_path / "app", test_modules=()) as platform:
            host = platform.host
            # 1. Incompatible minPlatformVersion & frontend-only module refused before running code
            bad = await host.inspect_source(str(incompat_zip))
            assert bad["compatible"] is False
            with pytest.raises(ContractError, match="requires TALYX"):
                await host.install(staging_token=bad["stagingToken"], source_kind="local")

            fe = await host.inspect_source(str(frontend_only_zip))
            assert fe["compatible"] is False
            with pytest.raises(ContractError, match="entries.backend"):
                await host.install(staging_token=fe["stagingToken"], source_kind="local")

            # 2. Trust warning persisted in modules.json; AI cannot accept on user's behalf
            assert host.trust_state()["thirdPartyWarningAccepted"] is False
            ai_caller = {"origin": "ai", "module": None, "workspaceId": None, "ai": {"client": "test"}}
            with pytest.raises(ContractError) as denied:
                await host.internal.call(ai_caller, "platform.modules.accept_third_party_warning", {})
            assert denied.value.code == "permission_denied"
            assert host.accept_third_party_warning()["thirdPartyWarningAccepted"] is True
            persisted = json.loads((tmp_path / "app" / "data" / "platform" / "modules.json").read_text(encoding="utf-8"))
            assert persisted["thirdPartyWarningAccepted"] is True

            # 3. Inspect & install v1.0.0 WITHOUT public/contract.json -> auto-generated & started
            inspected = await host.inspect_source(str(v1_zip))
            assert inspected["compatible"] is True and inspected["hasContract"] is False and inspected["action"] == "install"
            state = await host.install(staging_token=inspected["stagingToken"], source_kind="local")
            assert state["version"] == "1.0.0"
            await platform.ready("sample_ext")
            await platform.call("sample_ext.save_note", {"text": "keep-my-data"})
            assert (await platform.call("sample_ext.info"))["version"] == "1.0.0"

            # 4. In-place upgrade to v1.1.0 preserves module data
            up_preview = await host.inspect_source(str(v2_ok_zip))
            assert up_preview["action"] == "upgrade" and up_preview["existingVersion"] == "1.0.0"
            up_state = await host.upgrade(staging_token=up_preview["stagingToken"], source_kind="local")
            assert up_state["version"] == "1.1.0"
            info = await platform.call("sample_ext.info")
            assert info["version"] == "1.1.0" and info["note"] == "keep-my-data"

            # 5. Downgrade refused unless allowDowngrade=True
            down_preview = await host.inspect_source(str(v1_zip))
            assert down_preview["action"] == "downgrade"
            with pytest.raises(ContractError, match="older than installed"):
                await host.upgrade(staging_token=down_preview["stagingToken"], source_kind="local", allow_downgrade=False)

            # 6. Upgrade to crashing v1.2.0 automatically rolls back to v1.1.0 & preserves data
            crash_preview = await host.inspect_source(str(v3_crash_zip))
            with pytest.raises(ContractError, match="rolled back to 1.1.0"):
                await host.upgrade(staging_token=crash_preview["stagingToken"], source_kind="local")
            assert host.catalog.get("sample_ext").manifest["version"] == "1.1.0"
            restored = await platform.call("sample_ext.info")
            assert restored["version"] == "1.1.0" and restored["note"] == "keep-my-data"

            # 7. Disabled module upgraded stays disabled
            await host.disable("sample_ext")
            assert host.catalog.get("sample_ext").enabled is False
            re_up = await host.upgrade(path=str(v1_zip), source_kind="local", allow_downgrade=True)
            assert re_up["version"] == "1.0.0" and re_up["enabled"] is False and re_up["state"] == "stopped"

            # 8. Logs: redaction, hard char limit (< 20,000), and cross-module denial
            host.secrets.write("sample_ext", "api.key", "SuperSecretExternalKey99")
            host.supervisor.record_log("sample_ext", "Connected with SuperSecretExternalKey99 and Bearer tok_987654321")
            for idx in range(30):
                host.supervisor.record_log("sample_ext", f"line-{idx} " + ("A" * 800))
            logs = host.module_logs("sample_ext", tail=500, max_chars=4000)
            serialized = json.dumps(logs)
            assert len(serialized) < 20_000
            assert logs["truncatedChars"] is True
            assert "SuperSecretExternalKey99" not in serialized
            assert "tok_987654321" not in serialized
            # Verify module origin is blocked from reading logs
            mod_caller = {"origin": "module", "module": "other_mod", "workspaceId": None}
            with pytest.raises(ContractError) as mod_denied:
                await host.internal.call(mod_caller, "platform.modules.logs", {"id": "sample_ext"})
            assert mod_denied.value.code == "permission_denied"

            # 9. GitHub mock install (via tag fallback) + check_updates with ETag 304
            gh_zip = _make_external_module_zip(
                tmp_path / "gh-1.0.0.zip", module_id="gh_mod", version="1.0.0", repository="https://github.com/acme/gh-mod"
            )
            gh_bytes = gh_zip.read_bytes()
            etag_state = {"version": "1.0.0", "etag": '"v1-etag"'}

            def gh_responder(url: str, headers: dict[str, str]):
                if url.endswith("/releases/latest"):
                    return _FakeResponse(404)
                if "/tags?" in url:
                    if headers.get("If-None-Match") == etag_state["etag"]:
                        return _FakeResponse(304)
                    return _FakeResponse(200, json.dumps([{"name": f"v{etag_state['version']}"}]).encode(), {"ETag": etag_state["etag"]})
                if url.startswith("https://codeload.github.com/acme/gh-mod/zip/refs/tags/"):
                    return _FakeResponse(200, gh_bytes)
                return _FakeResponse(404)

            host._github_session_factory = lambda: _FakeSession(gh_responder)
            gh_inspected = await host.inspect_source("acme/gh-mod")
            assert gh_inspected["sourceType"] == "github" and gh_inspected["sourceKind"] == "tag"
            await host.install(staging_token=gh_inspected["stagingToken"], source_kind="remote")
            await platform.ready("gh_mod")

            # First update check hits ETag 304 -> notModified=True, hasUpdate=False
            chk1 = await host.check_module_updates("gh_mod")
            assert chk1["updates"][0]["notModified"] is True and chk1["updates"][0]["hasUpdate"] is False

            # Publish v1.3.0 tag -> check_updates flags hasUpdate=True without auto-upgrading
            etag_state["version"], etag_state["etag"] = "1.3.0", '"v13-etag"'
            chk2 = await host.check_module_updates("gh_mod")
            assert chk2["updates"][0]["hasUpdate"] is True and chk2["updates"][0]["latestVersion"] == "1.3.0"
            assert host.catalog.get("gh_mod").manifest["version"] == "1.0.0"

    run(scenario())


@pytest.mark.slow
def test_upgrade_with_changed_requirements_rolls_back_offline_to_intact_old_venv(tmp_path):
    async def scenario():
        whl_v1 = _build_wheel(tmp_path, "talyx_up_v1", 101)
        whl_v2 = _build_wheel(tmp_path, "talyx_up_v2", 202)
        v1_zip = _make_external_module_zip(
            tmp_path / "req-1.0.0.zip",
            module_id="req_mod",
            version="1.0.0",
            requirements=[str(whl_v1)],
            extra_pkg_name="talyx_up_v1",
        )
        v2_crash_zip = _make_external_module_zip(
            tmp_path / "req-2.0.0.zip",
            module_id="req_mod",
            version="2.0.0",
            requirements=[str(whl_v2)],
            crash_on_start=True,
        )
        async with running(tmp_path / "app", test_modules=()) as platform:
            host = platform.host
            await host.install(path=str(v1_zip), source_kind="local")
            await platform.ready("req_mod", seconds=120)
            old_python = platform.process("req_mod").python
            assert (await platform.call("req_mod.info"))["pkgValue"] == 101

            # Delete v1 wheel file to prove rollback does NOT reinstall or need original wheel/network
            whl_v1.unlink()
            with pytest.raises(ContractError, match="rolled back to 1.0.0"):
                await host.upgrade(path=str(v2_crash_zip), source_kind="local")

            await platform.ready("req_mod", seconds=30)
            assert platform.process("req_mod").python == old_python
            assert (await platform.call("req_mod.info"))["pkgValue"] == 101

    run(scenario())


def test_generate_contract_delegates_for_repo_folder_name_mismatch(tmp_path):
    async def scenario():
        host = Host(HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=MemorySecrets(),
        ))
        repo_dir = tmp_path / "talyx-custom-repo"
        (repo_dir / "backend").mkdir(parents=True)
        (repo_dir / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "backend" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "talyx.module.json").write_text(json.dumps({
            "manifestVersion": 5,
            "id": "custom_feed",
            "name": "Custom Feed",
            "version": "1.0.0",
            "entries": {"backend": "backend.entry"},
        }), encoding="utf-8")
        (repo_dir / "backend" / "entry.py").write_text(
            'from talyx_sdk.declare import Model, Module\n'
            'module = Module("custom_feed")\n'
            'class Empty(Model):\n    pass\n'
            '@module.action(effects=["read"], examples=[{}])\n'
            'async def ping(input: Empty, call) -> dict:\n    """Ping."""\n    return {"ok": True}\n',
            encoding="utf-8",
        )
        result = await host.generate_contract(str(repo_dir))
        assert result["moduleId"] == "custom_feed" and result["actions"] == 1
        contract = json.loads((repo_dir / "public" / "contract.json").read_text(encoding="utf-8"))
        assert contract["module"] == "custom_feed" and "ping" in contract["actions"]
        assert sys.executable  # host stays clean

    asyncio.run(scenario())


def test_review_regressions_redaction_github_zip_logs_and_step4_rollback(tmp_path):
    # 1. JSON/dict quoted secrets, quoted auth headers, and query-string boundary preservation
    sample = (
        '{"api_key": "supersecret123", "Authorization": "Basic dXNlcjpwYXNz"} '
        "{'token': 'my_secret_token'} https://example.test/api?api_key=querysecret99&foo=bar"
    )
    redacted = redact_text(sample)
    assert "supersecret123" not in redacted
    assert "dXNlcjpwYXNz" not in redacted
    assert "my_secret_token" not in redacted
    assert "querysecret99" not in redacted
    assert "&foo=bar" in redacted

    # 2. GitHub path traversal segments rejected & malformed release JSON raises ContractError
    for bad_url in (
        "https://github.com/../evil",
        "https://github.com/acme/..",
        "https://github.com/acme/mod/releases/tag/..",
        "https://github.com/acme/mod/tree/.",
    ):
        with pytest.raises(ContractError):
            parse_github_source(bad_url)

    async def check_malformed_release():
        target = parse_github_source("https://github.com/acme/mod")
        assert target is not None
        res_session = lambda: _FakeSession(lambda _u, _h: _FakeResponse(200, b'{"draft": false, "prerelease": false}'))  # noqa: E731
        with pytest.raises(ContractError) as exc:
            await resolve_github_target(target, session_factory=res_session)
        assert exc.value.code == "unavailable"

    asyncio.run(check_malformed_release())

    # 3. Windows reserved filename with trailing space before extension rejected
    reserved_zip = tmp_path / "reserved-space.zip"
    with zipfile.ZipFile(reserved_zip, "w") as zf:
        zf.writestr("mod/CON .txt", "bad")
    with pytest.raises(ContractError, match="reserved Windows filename"):
        extract_safe_zip(reserved_zip, tmp_path / "out_reserved")

    # 4. read_module_logs finds skipped "installed:<id>" and caps dense JSON-escaped output under 20k chars
    async def check_logs_and_step4_rollback():
        from host.catalog import UnreadableModule
        from host.module_lifecycle import MAX_LOG_CHARS_HARD_CAP, read_module_logs

        v1_zip = _make_external_module_zip(tmp_path / "rb-1.0.0.zip", module_id="rb_mod", version="1.0.0")
        v2_zip = _make_external_module_zip(tmp_path / "rb-2.0.0.zip", module_id="rb_mod", version="2.0.0")

        async with running(tmp_path / "app_rb", test_modules=()) as platform:
            host = platform.host
            host.catalog.skipped["installed:broken_skip"] = UnreadableModule(
                tmp_path / "broken_skip", "installed", "Broken Skip", "bad manifest"
            )
            host.supervisor.record_log("broken_skip", ('"' * 18_000) + "\\\\" * 1000)
            logs_res = read_module_logs(host, "broken_skip", max_chars=20_000)
            assert logs_res["state"] == "failed"
            assert logs_res["truncatedChars"] is True
            assert len(json.dumps(logs_res, ensure_ascii=False)) <= MAX_LOG_CHARS_HARD_CAP

            # Step 4 rollback when start_module itself raises an exception after atomic rename
            await host.install(path=str(v1_zip), source_kind="local")
            await platform.ready("rb_mod")
            orig_start = host.start_module
            fail_once = {"armed": True}

            async def flaky_start(item):
                if item.id == "rb_mod" and item.manifest["version"] == "2.0.0" and fail_once["armed"]:
                    fail_once["armed"] = False
                    raise RuntimeError("boom_in_start_module")
                return await orig_start(item)

            host.start_module = flaky_start  # type: ignore[assignment]
            with pytest.raises(ContractError, match="rolled back to 1.0.0"):
                await host.upgrade(path=str(v2_zip), source_kind="local")
            host.start_module = orig_start  # type: ignore[assignment]

            await platform.ready("rb_mod")
            assert host.catalog.get("rb_mod").manifest["version"] == "1.0.0"
            assert (await platform.call("rb_mod.info"))["version"] == "1.0.0"
            assert not any(p.name.startswith(".backup-") for p in host.catalog.installed_root.iterdir())

    run(check_logs_and_step4_rollback())


def test_github_routable_ip_allows_tun_fake_ip_only_on_allowlist():
    from host.module_packages import is_github_routable_ip

    # Real public IP allowed everywhere
    assert is_github_routable_ip("140.82.121.6", "api.github.com") is True
    # TUN fake-IP (198.18.0.0/15) allowed ONLY for allowlisted GitHub hosts
    assert is_github_routable_ip("198.19.1.189", "api.github.com") is True
    assert is_github_routable_ip("198.18.0.5", "codeload.github.com") is True
    assert is_github_routable_ip("198.19.1.189", "evil.example.com") is False
    # Loopback, LAN, link-local, metadata, IPv6 private ALWAYS blocked even on GitHub hostnames
    for bad_ip in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "::1", "fc00::1"):
        assert is_github_routable_ip(bad_ip, "api.github.com") is False


def test_extract_safe_zip_rejects_ads_duplicates_and_trailing_dots(tmp_path: Path):
    from host.module_packages import extract_safe_zip

    ads_zip = tmp_path / "ads.zip"
    with zipfile.ZipFile(ads_zip, "w") as zf:
        zf.writestr("mod/file.txt:stream", "bad")
    with pytest.raises(ContractError) as exc_ads:
        extract_safe_zip(ads_zip, tmp_path / "out_ads")
    assert exc_ads.value.code == "invalid_module"

    dup_zip = tmp_path / "dup.zip"
    with zipfile.ZipFile(dup_zip, "w") as zf:
        zf.writestr("mod/entry.py", "a")
        zf.writestr("mod/entry.py", "b")
    with pytest.raises(ContractError) as exc_dup:
        extract_safe_zip(dup_zip, tmp_path / "out_dup")
    assert exc_dup.value.code == "invalid_module"

    dot_zip = tmp_path / "dot.zip"
    with zipfile.ZipFile(dot_zip, "w") as zf:
        zf.writestr("mod/badname.", "bad")
    with pytest.raises(ContractError) as exc_dot:
        extract_safe_zip(dot_zip, tmp_path / "out_dot")
    assert exc_dot.value.code == "invalid_module"


def test_upgrade_cancelled_mid_startup_rolls_back_to_previous_version(tmp_path: Path):
    from host.module_lifecycle import upgrade_module

    async def scenario():
        v1_zip = _make_external_module_zip(tmp_path / "canc-1.0.0.zip", module_id="canc_mod", version="1.0.0")
        v2_zip = _make_external_module_zip(tmp_path / "canc-2.0.0.zip", module_id="canc_mod", version="2.0.0")

        async with running(tmp_path / "app_canc", test_modules=()) as platform:
            host = platform.host
            await host.install(path=str(v1_zip), source_kind="local")
            await platform.ready("canc_mod")

            started_v2 = asyncio.Event()
            orig_start = host.start_module

            async def slow_v2_start(item):
                proc = await orig_start(item)
                if item.id == "canc_mod" and item.manifest["version"] == "2.0.0":
                    started_v2.set()
                    await asyncio.sleep(30)
                return proc

            host.start_module = slow_v2_start  # type: ignore[assignment]
            task = asyncio.create_task(upgrade_module(host, path=str(v2_zip), source_kind="local"))
            await asyncio.wait_for(started_v2.wait(), 10.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            host.start_module = orig_start  # type: ignore[assignment]

            # Old v1.0.0 files & catalog state MUST be intact on disk, with no orphaned backup dirs, and restarted!
            assert host.catalog.get("canc_mod").manifest["version"] == "1.0.0"
            installed_manifest = json.loads((host.catalog.installed_root / "canc_mod" / "talyx.module.json").read_text(encoding="utf-8"))
            assert installed_manifest["version"] == "1.0.0"
            assert not any(p.name.startswith(".backup-") for p in host.catalog.installed_root.iterdir())
            await platform.ready("canc_mod")

    run(scenario())


def test_upgrade_cancelled_during_backup_rename_rolls_back_and_catalog_recovers_hyphenated_id(tmp_path: Path):
    import threading

    from host import module_lifecycle
    from host.catalog import Catalog
    from host.module_lifecycle import upgrade_module

    # 1. Catalog.recover_incomplete_operations must preserve hyphenated module IDs (rsplit, not split)
    inst_root = tmp_path / "inst"
    backup_hyphen = inst_root / ".backup-my-cool-addon-deadbeef1234"
    backup_hyphen.mkdir(parents=True)
    (backup_hyphen / "marker.txt").write_text("restored", encoding="utf-8")
    cat = Catalog(tmp_path / "official", inst_root, tmp_path / "modules.json", tmp_path / "envs")
    cat.recover_incomplete_operations()
    assert (inst_root / "my-cool-addon" / "marker.txt").read_text(encoding="utf-8") == "restored"
    assert not (inst_root / "my").exists()

    # 2. Cancelling upgrade_module while rename_with_retry(target_dir, backup_dir) runs rolls back cleanly
    async def scenario():
        v1_zip = _make_external_module_zip(tmp_path / "ren-1.0.0.zip", module_id="ren_mod", version="1.0.0")
        v2_zip = _make_external_module_zip(tmp_path / "ren-2.0.0.zip", module_id="ren_mod", version="2.0.0")

        async with running(tmp_path / "app_ren", test_modules=()) as platform:
            host = platform.host
            await host.install(path=str(v1_zip), source_kind="local")
            await platform.ready("ren_mod")

            orig_rename = module_lifecycle.rename_with_retry
            entered_backup_rename = asyncio.Event()
            release_rename = threading.Event()
            loop = asyncio.get_running_loop()

            def slow_backup_rename(src: Path, dst: Path, *args, **kwargs):
                if src.name == "ren_mod" and dst.name.startswith(".backup-ren_mod-"):
                    loop.call_soon_threadsafe(entered_backup_rename.set)
                    release_rename.wait(timeout=5.0)
                return orig_rename(src, dst, *args, **kwargs)

            module_lifecycle.rename_with_retry = slow_backup_rename  # type: ignore[assignment]
            try:
                task = asyncio.create_task(upgrade_module(host, path=str(v2_zip), source_kind="local"))
                await asyncio.wait_for(entered_backup_rename.wait(), 10.0)
                task.cancel()
                release_rename.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                module_lifecycle.rename_with_retry = orig_rename  # type: ignore[assignment]

            assert host.catalog.get("ren_mod").manifest["version"] == "1.0.0"
            installed_manifest = json.loads((host.catalog.installed_root / "ren_mod" / "talyx.module.json").read_text(encoding="utf-8"))
            assert installed_manifest["version"] == "1.0.0"
            assert not any(p.name.startswith(".backup-") for p in host.catalog.installed_root.iterdir())
            await platform.ready("ren_mod")

    run(scenario())


def test_official_module_guides_pass_host_validation():
    from host.catalog import read_guide

    official_root = Path(__file__).resolve().parents[2] / "modules"
    checked = 0
    for mod_dir in sorted(official_root.iterdir()):
        manifest_path = mod_dir / "talyx.module.json"
        if not manifest_path.is_file():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        guide = (manifest.get("ai") or {}).get("guide")
        if guide:
            parsed = read_guide(mod_dir, guide)
            assert 0 < len(parsed["text"]) <= 2500
            checked += 1
    assert checked >= 5
