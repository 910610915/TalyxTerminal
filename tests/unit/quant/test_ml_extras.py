"""Unit tests for Quant on-demand optional ML extras (XGBoost & CatBoost)."""
from __future__ import annotations

import asyncio
import ctypes
import importlib
import json
import os
import pickle
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from talyx_sdk import ContractError

from modules.developer.backend.language.environment import language_spec
from modules.quant.backend import development_support, entry, migration, ml_extras, research_process
from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.backend.kernels import Kernels, KernelSession
from modules.quant.backend.ml_extras import (
    OPTIONAL_ML_PACKAGES,
    SETTINGS_SECTION_ID,
    MlExtrasManager,
    _format_requirements_lock,
    estimated_download_mb,
    load_lock_manifest,
    required_ml_extra_for_settings,
)
from modules.quant.backend.run_store import RunStore
from modules.quant.backend.work_records import WorkRecords
from modules.quant.backend.worker_pool import WorkspaceWorkerPool
from modules.quant.native.ml_runtime import (
    LIBOMP_PATH_ENV,
    ML_EXTRAS_PATHS_ENV,
    apply_ml_extras_runtime,
    preload_macos_libomp,
)

QUANT_ROOT = Path(__file__).resolve().parents[3] / "modules" / "quant"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class _StubCtx:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, dict(payload)))

    def workspace(self) -> str:
        return "ws-test"

    async def call(self, action: str, payload: dict[str, Any], *, workspace: str | None = None) -> dict[str, Any]:
        self.calls.append((action, dict(payload)))
        if action == "market.read_coverage":
            return {"columns": [], "rows": [], "nextCursor": None}
        raise AssertionError(f"Unexpected call {action}")


def _write_fake_pkg(site_dir: Path, import_name: str, body: str = "VERSION = 'test'\n") -> None:
    pkg_dir = site_dir / import_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(body, encoding="utf-8")


def _worker_pool_import_probe(payload: dict[str, Any], _arrays: dict[str, Any]) -> dict[str, Any]:
    """Top-level callable executed inside a spawned WorkspaceWorkerPool worker."""
    mod = importlib.import_module(payload["module"])
    return {
        "value": getattr(mod, "VALUE", None),
        "file": str(Path(mod.__file__).resolve()),
        "pid": os.getpid(),
    }


# ── 1. Lock manifest schema & dual-platform entries ───────────────────────────

def test_ml_extras_lock_schema_and_dual_platform_entries() -> None:
    manifest = load_lock_manifest()
    assert manifest["schemaVersion"] == 1
    assert manifest["pythonVersion"] == "3.13"
    assert manifest["builtInAlternatives"] == ["lightgbm", "linear", "ridge", "lasso"]
    assert set(manifest["packages"].keys()) == set(OPTIONAL_ML_PACKAGES)

    xgb = manifest["packages"]["xgboost"]
    assert xgb["version"] == "3.4.1"
    assert xgb["importName"] == "xgboost"
    assert xgb["verifyImports"] == ["xgboost"]
    expected_xgb_mb = {"win_amd64": 46.7, "macosx_arm64": 2.3}
    for plat in ("win_amd64", "macosx_arm64"):
        entry_p = xgb["platforms"][plat]
        assert "estimatedDownloadMb" not in entry_p
        assert estimated_download_mb(entry_p) == expected_xgb_mb[plat]
        assert len(entry_p["wheels"]) == 1
        w = entry_p["wheels"][0]
        assert w["name"] == "xgboost"
        assert w["version"] == "3.4.1"
        assert w["filename"].endswith(".whl")
        assert w["url"].startswith("https://files.pythonhosted.org/")
        assert w["size"] > 1_000_000
        assert _HEX64_RE.match(w["sha256"])

    cb = manifest["packages"]["catboost"]
    assert cb["version"] == "1.2.10"
    assert cb["importName"] == "catboost"
    assert cb["verifyImports"] == ["catboost", "graphviz"]
    expected_cb_mb = {"win_amd64": 95.6, "macosx_arm64": 27.5}
    for plat in ("win_amd64", "macosx_arm64"):
        entry_p = cb["platforms"][plat]
        assert "estimatedDownloadMb" not in entry_p
        assert estimated_download_mb(entry_p) == expected_cb_mb[plat]
        names = {w["name"]: w for w in entry_p["wheels"]}
        assert set(names.keys()) == {"catboost", "graphviz"}
        assert names["catboost"]["version"] == "1.2.10"
        assert names["graphviz"]["version"] == "0.21"
        for w in entry_p["wheels"]:
            assert w["filename"].endswith(".whl")
            assert w["url"].startswith("https://files.pythonhosted.org/")
            assert w["size"] > 10_000
            assert _HEX64_RE.match(w["sha256"])

    lock_txt = _format_requirements_lock(cb["platforms"]["win_amd64"]["wheels"])
    assert "catboost==1.2.10 --hash=sha256:" in lock_txt
    assert "graphviz==0.21 --hash=sha256:" in lock_txt


# ── 2. Status / install / verify / failure / cancel / conflict / uninstall ────

def test_ml_extras_install_verify_and_uninstall_lifecycle(tmp_path: Path) -> None:
    ctx = _StubCtx()

    async def _fake_install(spec: dict[str, Any], plat: dict[str, Any], staging_site: Path, req_file: Path) -> None:
        assert req_file.is_file()
        assert "--hash=sha256:" in req_file.read_text(encoding="utf-8")
        _write_fake_pkg(staging_site, spec["importName"], "VALUE = 123\n")

    mgr = MlExtrasManager(
        ctx,
        tmp_path,
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
        installer=_fake_install,
        # Uses REAL _default_verify isolated child Python subprocess!
    )

    initial = mgr.status()
    assert initial["platform"] == "win_amd64"
    assert initial["pythonVersion"] == "3.13"
    by_id = {p["id"]: p for p in initial["packages"]}
    assert by_id["xgboost"]["status"] == "not_installed"
    assert by_id["xgboost"]["source"] == "missing"
    assert by_id["xgboost"]["canUninstall"] is False
    assert by_id["catboost"]["status"] == "not_installed"

    progress_updates: list[dict[str, Any]] = []
    call = SimpleNamespace(progress=lambda p: progress_updates.append(dict(p)))
    installed = asyncio.run(mgr.install("xgboost", call=call))
    assert installed["id"] == "xgboost"
    assert installed["status"] == "installed"
    assert installed["source"] == "ml_extras"
    assert installed["canUninstall"] is True
    assert installed["installedBytes"] is not None and installed["installedBytes"] > 0
    assert installed["error"] is None
    assert [p["stage"] for p in progress_updates] == ["downloading", "verifying", "finalizing", "completed"]

    # Independent storage layout: <dataDir>/ml-extras/py3.13-win_amd64/xgboost-3.4.1/{site-packages,manifest.json}
    pkg_dir = tmp_path / "ml-extras" / "py3.13-win_amd64" / "xgboost-3.4.1"
    assert (pkg_dir / "site-packages" / "xgboost" / "__init__.py").is_file()
    assert (pkg_dir / "manifest.json").is_file()
    assert not list((tmp_path / "ml-extras" / "py3.13-win_amd64").glob(".staging-*"))
    assert mgr.installed_site_packages() == [str(pkg_dir / "site-packages")]
    # CatBoost remains completely independent and uninstalled.
    assert mgr.package_status("catboost")["status"] == "not_installed"
    assert mgr.is_available("xgboost") is True
    assert mgr.is_available("catboost") is False

    # Uninstall cleanly removes directory and restores status to not_installed.
    removed = asyncio.run(mgr.uninstall("xgboost"))
    assert removed["status"] == "not_installed"
    assert removed["source"] == "missing"
    assert not pkg_dir.exists()
    assert mgr.installed_site_packages() == []


def test_ml_extras_staging_verification_failure_cleans_up(tmp_path: Path) -> None:
    ctx = _StubCtx()

    async def _broken_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
        # Missing package files in staging must fail real _default_verify.
        (staging_site / "unrelated.txt").write_text("oops", encoding="utf-8")

    mgr = MlExtrasManager(
        ctx,
        tmp_path,
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
        installer=_broken_install,
    )

    with pytest.raises(ContractError) as exc_info:
        asyncio.run(mgr.install("xgboost"))
    assert exc_info.value.code == "unavailable"
    assert not mgr.package_dir("xgboost").exists()
    assert not list(mgr.platform_dir.glob(".staging-*"))
    st = mgr.package_status("xgboost")
    assert st["status"] == "not_installed"
    assert st["error"] is not None
    # Published terminal event must not stay stuck in "installing".
    assert ctx.events[-1][1]["status"] == "not_installed"


def test_ml_extras_broken_import_in_staging_fails_verification(tmp_path: Path) -> None:
    """Verify production _default_verify catches corrupt staging wheels even if host .venv has a package."""
    ctx = _StubCtx()

    async def _bad_import_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
        _write_fake_pkg(staging_site, "catboost", "raise RuntimeError('corrupt wheel')\n")
        _write_fake_pkg(staging_site, "graphviz", "OK = True\n")

    mgr = MlExtrasManager(
        ctx,
        tmp_path,
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
        installer=_bad_import_install,
        # Uses PRODUCTION _default_verify (no custom verifier override!).
    )

    with pytest.raises(ContractError) as exc_info:
        asyncio.run(mgr.install("catboost"))
    assert exc_info.value.code == "unavailable"
    assert "corrupt wheel" in exc_info.value.message
    assert not mgr.package_dir("catboost").exists()
    assert not list(mgr.platform_dir.glob(".staging-*"))


def test_ml_extras_catboost_verify_checks_graphviz_and_catches_host_shadowing(tmp_path: Path) -> None:
    """Verify production _default_verify verifies graphviz for catboost and rejects host .venv shadowing."""
    ctx = _StubCtx()

    # 1. Missing graphviz fails catboost verification.
    async def _missing_graphviz(_spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
        _write_fake_pkg(staging_site, "catboost", "OK = True\n")

    mgr_missing = MlExtrasManager(
        ctx,
        tmp_path / "missing-gv",
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
        installer=_missing_graphviz,
    )
    with pytest.raises(ContractError) as miss_err:
        asyncio.run(mgr_missing.install("catboost"))
    assert miss_err.value.code == "unavailable"
    assert not mgr_missing.package_dir("catboost").exists()

    # 2. Broken graphviz fails catboost verification even when catboost itself imports cleanly.
    async def _broken_graphviz(_spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
        _write_fake_pkg(staging_site, "catboost", "OK = True\n")
        _write_fake_pkg(staging_site, "graphviz", "raise RuntimeError('broken graphviz')\n")

    mgr_broken = MlExtrasManager(
        ctx,
        tmp_path / "broken-gv",
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
        installer=_broken_graphviz,
    )
    with pytest.raises(ContractError) as gv_err:
        asyncio.run(mgr_broken.install("catboost"))
    assert gv_err.value.code == "unavailable"
    assert "broken graphviz" in gv_err.value.message

    # 3. Host-shadowing check: empty namespace dir for a package present in host .venv (pydantic)
    #    falls through to host .venv's regular package, which _VERIFY_SCRIPT must reject as outside staging!
    staging_site = tmp_path / "shadow-check" / "site-packages"
    (staging_site / "pydantic").mkdir(parents=True, exist_ok=True)
    with pytest.raises(ContractError) as shadow_err:
        asyncio.run(
            mgr_broken._default_verify(
                {"displayName": "PydanticShadow", "importName": "pydantic", "verifyImports": ["pydantic"]},
                staging_site,
            )
        )
    assert shadow_err.value.code == "unavailable"
    assert "resolved outside staging directory" in shadow_err.value.message


def test_ml_extras_default_install_cli_flags_proxy_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise production _default_install CLI flags, proxy forwarding, timeout, OSError, and non-zero exit."""
    fake_uv = tmp_path / ("uv.exe" if sys.platform == "win32" else "uv")
    fake_uv.write_bytes(b"stub")
    ctx = SimpleNamespace(
        publish=lambda _e, _p: None,
        environments=SimpleNamespace(uv=str(fake_uv)),
    )
    proxy_env = {
        "PATH": os.environ.get("PATH", ""),
        "HTTP_PROXY": "http://127.0.0.1:7890",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    monkeypatch.setattr(ml_extras, "uv_environment", lambda: dict(proxy_env))

    captured: list[dict[str, Any]] = []

    async def _fake_run(cmd: list[str], *, env: dict[str, str], cwd: Path, timeout: float) -> tuple[int, str]:
        captured.append({"cmd": list(cmd), "env": dict(env), "cwd": cwd, "timeout": timeout})
        return 0, ""

    monkeypatch.setattr(ml_extras, "_run_subprocess_in_job", _fake_run)
    mgr = MlExtrasManager(
        ctx,
        tmp_path / "data",
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
    )
    monkeypatch.setattr(mgr, "_uv_binary", lambda: str(fake_uv))

    spec = mgr._spec("catboost")
    plat = spec["platforms"]["win_amd64"]
    staging_dir = tmp_path / "staging"
    staging_site = staging_dir / "site-packages"
    staging_site.mkdir(parents=True)
    req_file = staging_dir / "requirements.txt"
    req_file.write_text(_format_requirements_lock(plat["wheels"]), encoding="utf-8")

    asyncio.run(mgr._default_install(spec, plat, staging_site, req_file))
    assert len(captured) == 1
    assert captured[0]["cmd"] == [
        str(fake_uv),
        "pip",
        "install",
        "--no-config",
        "--no-deps",
        "--require-hashes",
        "--only-binary",
        ":all:",
        "--link-mode",
        "copy",
        "--python",
        sys.executable,
        "--target",
        str(staging_site),
        "-r",
        str(req_file),
    ]
    assert captured[0]["env"] == proxy_env
    assert captured[0]["cwd"] == staging_dir
    assert captured[0]["timeout"] == ml_extras.INSTALL_TIMEOUT

    # Non-zero exit
    async def _nonzero(*_args: Any, **_kwargs: Any) -> tuple[int, str]:
        return 2, "hash verification failed"

    monkeypatch.setattr(ml_extras, "_run_subprocess_in_job", _nonzero)
    with pytest.raises(ContractError) as rc_err:
        asyncio.run(mgr._default_install(spec, plat, staging_site, req_file))
    assert rc_err.value.code == "unavailable"
    assert "hash verification failed" in rc_err.value.message

    # Timeout
    async def _timeout(*_args: Any, **_kwargs: Any) -> tuple[int, str]:
        raise TimeoutError("timed out")

    monkeypatch.setattr(ml_extras, "_run_subprocess_in_job", _timeout)
    with pytest.raises(ContractError) as to_err:
        asyncio.run(mgr._default_install(spec, plat, staging_site, req_file))
    assert to_err.value.code == "unavailable"
    assert "timed out" in to_err.value.message.lower()

    # OSError
    async def _oserr(*_args: Any, **_kwargs: Any) -> tuple[int, str]:
        raise OSError("spawn failed")

    monkeypatch.setattr(ml_extras, "_run_subprocess_in_job", _oserr)
    with pytest.raises(ContractError) as os_err:
        asyncio.run(mgr._default_install(spec, plat, staging_site, req_file))
    assert os_err.value.code == "unavailable"
    assert "spawn failed" in os_err.value.message


def test_ml_extras_publish_changed_surfaces_contract_error(tmp_path: Path) -> None:
    """_publish_changed must not swallow ContractError from ctx.publish."""
    class _BrokenPublishCtx:
        def publish(self, _event: str, _payload: dict[str, Any]) -> None:
            raise ContractError("invalid_input", "schema mismatch")

    mgr = MlExtrasManager(
        _BrokenPublishCtx(),
        tmp_path,
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
    )
    with pytest.raises(ContractError) as exc_info:
        mgr._publish_changed("xgboost")
    assert exc_info.value.code == "invalid_input"
    assert "schema mismatch" in exc_info.value.message


def test_ml_extras_cancel_and_concurrent_install_conflict(tmp_path: Path) -> None:
    async def scenario() -> None:
        ctx = _StubCtx()
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
            _write_fake_pkg(staging_site, spec["importName"])
            started.set()
            await release.wait()

        mgr = MlExtrasManager(
            ctx,
            tmp_path,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
            installer=_slow_install,
            verifier=lambda _s, _p: asyncio.sleep(0),
        )

        first = asyncio.create_task(mgr.install("xgboost", call=SimpleNamespace(task_id="task-xgb-42", progress=lambda _p: None)))
        await started.wait()

        # Active status exposes taskId so re-entered Settings / SignalPage can cancel or attach.
        in_flight = mgr.package_status("xgboost")
        assert in_flight["status"] == "installing"
        assert in_flight["taskId"] == "task-xgb-42"

        # Concurrent install of the same package raises ContractError("conflict").
        with pytest.raises(ContractError) as conflict_err:
            await mgr.install("xgboost")
        assert conflict_err.value.code == "conflict"

        # Uninstall during active install also raises ContractError("conflict").
        with pytest.raises(ContractError) as uninstall_err:
            await mgr.uninstall("xgboost")
        assert uninstall_err.value.code == "conflict"

        # Cancel cleans up staging directory and resets state cleanly.
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert not mgr.package_dir("xgboost").exists()
        assert not list(mgr.platform_dir.glob(".staging-*"))
        final_status = mgr.package_status("xgboost")
        assert final_status["status"] == "not_installed"
        assert final_status["taskId"] is None
        assert ctx.events[-1][1]["status"] == "not_installed"

    asyncio.run(scenario())


def test_ml_extras_uninstall_holds_lock_against_concurrent_uninstall_and_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify uninstall acquires _install_locks[pkg_id] and hides package while removing."""
    async def scenario() -> None:
        async def _fake_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
            _write_fake_pkg(staging_site, spec["importName"])

        mgr = MlExtrasManager(
            _StubCtx(),
            tmp_path,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
            installer=_fake_install,
            verifier=lambda _s, _p: asyncio.sleep(0),
        )
        await mgr.install("xgboost")

        entered_rmtree = asyncio.Event()
        release_rmtree = asyncio.Event()
        orig_to_thread = asyncio.to_thread

        async def _gated_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
            if func is ml_extras.shutil.rmtree:
                entered_rmtree.set()
                await release_rmtree.wait()
            return await orig_to_thread(func, *args, **kwargs)

        monkeypatch.setattr(ml_extras.asyncio, "to_thread", _gated_to_thread)

        removing = asyncio.create_task(mgr.uninstall("xgboost"))
        await entered_rmtree.wait()

        # Package is hidden immediately during uninstall so new runs/kernels cannot observe doomed paths.
        assert mgr.installed_package_ids() == []
        assert mgr.installed_site_packages() == []

        # Concurrent uninstall & install both fail fast with ContractError("conflict").
        with pytest.raises(ContractError) as dup_un:
            await mgr.uninstall("xgboost")
        assert dup_un.value.code == "conflict"

        with pytest.raises(ContractError) as dup_in:
            await mgr.install("xgboost")
        assert dup_in.value.code == "conflict"

        release_rmtree.set()
        res = await removing
        assert res["status"] == "not_installed"

    asyncio.run(scenario())


def test_ml_extras_uninstall_conflicts_with_active_run_and_kernel(tmp_path: Path) -> None:
    records = WorkRecords(tmp_path)
    try:
        run_record = {
            "id": "run-active-xgb",
            "objectId": "sig_1",
            "objectKind": "signal",
            "name": "XGB Signal",
            "workspaceId": "ws-1",
            "state": "running",
            "settings": {"mode": "tabular_ml", "params": {"algorithm": "xgboost"}},
        }
        records.put("qrun", run_record)

        fake_controller = SimpleNamespace(
            active={"run-active-xgb": ("ws-1", None)},
            active_runs={"run-active-xgb": "run-active-xgb"},
            analyses=set(),
            active_ml_extras={"run-active-xgb": {"xgboost"}},
        )
        fake_session = SimpleNamespace(
            name="Research NB",
            object_id="not_1",
            state="idle",
            ml_extras_packages={"xgboost"},
            environment={"mlExtrasPackages": ["xgboost"]},
        )
        fake_kernels = SimpleNamespace(sessions={("ws-1", "not_1"): fake_session})

        async def _fake_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
            _write_fake_pkg(staging_site, spec["importName"])

        mgr = MlExtrasManager(
            _StubCtx(),
            tmp_path,
            records=records,
            run_controller=fake_controller,
            kernels=fake_kernels,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
            installer=_fake_install,
            verifier=lambda _s, _p: asyncio.sleep(0),
        )
        asyncio.run(mgr.install("xgboost"))

        # Blocked while active Quant run references xgboost.
        with pytest.raises(ContractError) as run_err:
            asyncio.run(mgr.uninstall("xgboost"))
        assert run_err.value.code == "conflict"

        # Clear active run; still blocked while notebook kernel is live with xgboost injected.
        fake_controller.active.clear()
        fake_controller.active_runs.clear()
        fake_controller.active_ml_extras.clear()
        with pytest.raises(ContractError) as kernel_err:
            asyncio.run(mgr.uninstall("xgboost"))
        assert kernel_err.value.code == "conflict"

        # Starting/preparing kernel also blocks even if ml_extras_packages was not yet populated.
        fake_session.ml_extras_packages = set()
        fake_session.environment = {}
        fake_session.state = "preparing"
        with pytest.raises(ContractError) as prep_kernel_err:
            asyncio.run(mgr.uninstall("xgboost"))
        assert prep_kernel_err.value.code == "conflict"

        # Stop kernel -> uninstall succeeds cleanly.
        fake_session.state = "stopped"
        res = asyncio.run(mgr.uninstall("xgboost"))
        assert res["status"] == "not_installed"
    finally:
        records.close()


def test_ml_extras_run_and_analysis_conflict_accuracy_and_kernel_start_sync(tmp_path: Path) -> None:
    """Verify analysis key->parent mapping, code-universe conflicts, pre-prepare reservation, and KernelSession.start()."""
    records = WorkRecords(tmp_path)
    try:
        records.put("qrun", {
            "id": "run-formula",
            "objectId": "sig_f",
            "objectKind": "signal",
            "name": "Formula",
            "workspaceId": "ws-1",
            "state": "completed",
            "settings": {"mode": "formula", "formula": "$close"},
            "dataRequest": {"symbols": ["US:AAPL"]},
        })
        records.put("qrun", {
            "id": "run-lgb",
            "objectId": "sig_lgb",
            "objectKind": "signal",
            "name": "LightGBM",
            "workspaceId": "ws-1",
            "state": "completed",
            "settings": {"mode": "tabular_ml", "params": {"algorithm": "lightgbm"}},
            "dataRequest": {"symbols": ["US:AAPL"]},
        })
        records.put("qrun", {
            "id": "run-code-uni",
            "objectId": "sig_uni",
            "objectKind": "signal",
            "name": "Code Universe",
            "workspaceId": "ws-1",
            "state": "preparing",
            "settings": {"mode": "formula", "formula": "$close"},
            "dataRequest": {"universe": "code"},
        })
        records.put("qrun", {
            "id": "run-strat",
            "objectId": "str_1",
            "objectKind": "strategy",
            "name": "Strategy",
            "workspaceId": "ws-1",
            "state": "completed",
            "settings": {"mode": "single"},
            "dataRequest": {"symbols": ["US:AAPL"]},
        })

        async def _fake_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
            _write_fake_pkg(staging_site, spec["importName"])

        controller = RunStore(records).jobs
        mgr = MlExtrasManager(
            _StubCtx(),
            tmp_path,
            records=records,
            run_controller=controller,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
            installer=_fake_install,
            verifier=lambda _s, _p: asyncio.sleep(0),
        )
        controller.ml_extras = mgr
        asyncio.run(mgr.install("xgboost"))

        # 1. Unrelated formula & LightGBM analyses MUST NOT falsely block xgboost uninstall.
        controller.active["analysis-formula"] = ("ws-1", None)
        controller.active_runs["analysis-formula"] = "run-formula"
        controller.active_ml_extras["analysis-formula"] = {"xgboost", "catboost"}
        controller.analyses.add("run-formula")

        controller.active["analysis-lgb"] = ("ws-1", None)
        controller.active_runs["analysis-lgb"] = "run-lgb"
        controller.active_ml_extras["analysis-lgb"] = {"xgboost", "catboost"}
        controller.analyses.add("run-lgb")

        assert mgr._active_run_conflicts("xgboost") == []
        assert mgr._active_run_conflicts("catboost") == []

        # 2. Code-universe preparing run reserved via _track() BEFORE prepare/queue MUST block uninstall.
        # 3. Strategy analysis MUST block uninstall.
        async def _check_track_and_kernel() -> None:
            fake_services = SimpleNamespace(
                ml_extras=mgr,
                task_links=SimpleNamespace(bind_run=lambda **_kw: None, unbind_run=lambda **_kw: None),
            )
            code_uni_run = records.find("qrun", "run-code-uni")
            with controller._track(fake_services, code_uni_run, None, "run-code-uni"):
                assert "xgboost" in controller.active_ml_extras["run-code-uni"]
                assert mgr._active_run_conflicts("xgboost") == ["run-code-uni"]
                with pytest.raises(ContractError) as uni_err:
                    await mgr.uninstall("xgboost")
                assert uni_err.value.code == "conflict"
            assert "run-code-uni" not in controller.active_ml_extras
            assert "run-code-uni" not in controller.active_runs

            strat_run = records.find("qrun", "run-strat")
            with controller._track(fake_services, strat_run, None, "analysis-strat-1"):
                assert mgr._active_run_conflicts("xgboost") == ["analysis-strat-1"]
            assert mgr._active_run_conflicts("xgboost") == []

            # 4. KernelSession.start() synchronously populates ml_extras_packages before launch() runs.
            started_coros: list[Any] = []

            def _capture_start(coro: Any, **_kwargs: Any) -> Any:
                started_coros.append(coro)
                return SimpleNamespace(done=lambda: False)

            fake_ctx = SimpleNamespace(start=_capture_start, workspace=lambda: "ws-1")
            kernels = Kernels(fake_ctx, records, SimpleNamespace(root=tmp_path), None, ml_extras=mgr)
            nb_dir = tmp_path / "nb"
            nb_dir.mkdir()
            session = KernelSession(kernels, "ws-1", {"id": "not_sync", "name": "Sync NB", "directory": str(nb_dir)})
            kernels.sessions[("ws-1", "not_sync")] = session
            session.start()
            try:
                assert session.state == "preparing"
                assert session.ml_extras_packages == {"xgboost"}
                mgr.kernels = kernels
                assert mgr._active_kernel_conflicts("xgboost") == ["Sync NB"]
            finally:
                for coro in started_coros:
                    coro.close()

        asyncio.run(_check_track_and_kernel())
    finally:
        records.close()


def test_run_controller_start_and_analyze_reserve_ml_extras_before_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise real RunController.start() and analyze() to prove pre-prepare reservation and analysis isolation."""
    records = WorkRecords(tmp_path)
    try:
        async def _fake_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
            _write_fake_pkg(staging_site, spec["importName"])

        run_store = RunStore(records)
        mgr = MlExtrasManager(
            _StubCtx(),
            tmp_path,
            records=records,
            run_store=run_store,
            run_controller=run_store.jobs,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
            installer=_fake_install,
            verifier=lambda _s, _p: asyncio.sleep(0),
        )
        run_store.jobs.ml_extras = mgr
        asyncio.run(mgr.install("xgboost"))

        from modules.quant.backend import market_precheck

        async def _noop_precheck(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {}

        monkeypatch.setattr(market_precheck, "precheck_object_run", _noop_precheck)

        async def _scenario() -> None:
            in_prepare = asyncio.Event()
            release_prepare = asyncio.Event()

            class _StubAdapter:
                default_entry = "strategy.py"

                def extract_refs(self, _settings: dict[str, Any]) -> list[Any]:
                    return []

                async def prepare(self, _run: Any, _args: Any, _services: Any, _call: Any) -> None:
                    in_prepare.set()
                    await release_prepare.wait()
                    raise ContractError("cancelled", "stop after prepare check")

                async def prepare_analysis(self, _kind: str, args: dict[str, Any], _run: Any, _services: Any, _call: Any) -> dict[str, Any]:
                    in_prepare.set()
                    await release_prepare.wait()
                    raise ContractError("cancelled", "stop after prepare_analysis check")

            from modules.quant.backend.data_freeze import DataFreezeStore
            from modules.quant.backend.library import Library

            stub_adapter = _StubAdapter()
            freeze_store = DataFreezeStore(tmp_path / "data-freeze")
            library = Library(_StubCtx(), records, tmp_path, freeze_store=freeze_store)
            services = SimpleNamespace(
                ml_extras=mgr,
                library=library,
                freeze_store=freeze_store,
                task_links=SimpleNamespace(bind_run=lambda **_kw: None, unbind_run=lambda **_kw: None),
                registry=SimpleNamespace(get=lambda _kind: stub_adapter),
            )
            try:
                await _run_checks(stub_adapter, services, in_prepare, release_prepare)
            finally:
                library.close()
                freeze_store.close()

        async def _run_checks(
            stub_adapter: Any,
            services: Any,
            in_prepare: asyncio.Event,
            release_prepare: asyncio.Event,
        ) -> None:
            # 1. RunController.start() on a strategy reserves ml_extras BEFORE adapter.prepare().
            strat_dir = tmp_path / "objects" / "str_prep"
            strat_dir.mkdir(parents=True)
            (strat_dir / "strategy.py").write_text("x = 1\n", encoding="utf-8")
            obj = {
                "id": "str_prep",
                "kind": "strategy",
                "name": "Prep Strategy",
                "workspaceId": "ws-1",
                "version": 1,
                "directory": str(strat_dir),
                "entry": "strategy.py",
                "settings": {"data": {"symbols": ["US:AAPL"], "timeframe": "1d"}, "params": {}, "run": {}},
            }
            records.put("qobject", {**obj, "deleted": False})

            async def _wait_or_fail(ev: asyncio.Event, task: asyncio.Task[Any]) -> None:
                waiter = asyncio.create_task(ev.wait())
                try:
                    done, _ = await asyncio.wait({waiter, task}, return_when=asyncio.FIRST_COMPLETED, timeout=5.0)
                    if task in done:
                        task.result()
                        raise AssertionError("Task completed before reaching prepare hook")
                    if waiter not in done:
                        raise TimeoutError("Timed out waiting for prepare hook")
                finally:
                    if not waiter.done():
                        waiter.cancel()
                        await asyncio.gather(waiter, return_exceptions=True)

            start_task = asyncio.create_task(
                run_store.jobs.start(stub_adapter, "single", {}, obj, services, None)
            )
            await _wait_or_fail(in_prepare, start_task)
            with pytest.raises(ContractError) as start_conflict:
                await mgr.uninstall("xgboost")
            assert start_conflict.value.code == "conflict"
            release_prepare.set()
            with pytest.raises(ContractError):
                await start_task

            # 2. RunController.analyze() on a formula signal does NOT block uninstall even during prepare_analysis.
            from modules.quant.backend.packages import host_environment_info

            base_env = host_environment_info()
            formula_run = {
                "id": "run-formula-an",
                "executionId": "run-formula-an",
                "objectId": "sig_formula",
                "objectKind": "signal",
                "runKind": "single",
                "name": "Formula",
                "workspaceId": "ws-1",
                "state": "completed",
                "environment": base_env,
                "settings": {"mode": "formula", "formula": "$close"},
                "dataRequest": {"symbols": ["US:AAPL"]},
                "bindings": [],
            }
            records.put("qrun", formula_run)
            in_prepare.clear()
            release_prepare.clear()

            an_task = asyncio.create_task(
                run_store.jobs.analyze("lookahead", {}, formula_run, services, None)
            )
            await _wait_or_fail(in_prepare, an_task)
            # Unrelated formula analysis MUST allow uninstalling xgboost.
            assert mgr._active_run_conflicts("xgboost") == []
            release_prepare.set()
            with pytest.raises(ContractError):
                await an_task

            # 3. RunController.analyze() on a code-universe signal DOES block uninstall during prepare_analysis.
            code_uni_run = {
                **formula_run,
                "id": "run-code-uni-an",
                "executionId": "run-code-uni-an",
                "dataRequest": {"universe": "code"},
            }
            records.put("qrun", code_uni_run)
            in_prepare.clear()
            release_prepare.clear()

            uni_task = asyncio.create_task(
                run_store.jobs.analyze("lookahead", {}, code_uni_run, services, None)
            )
            await _wait_or_fail(in_prepare, uni_task)
            with pytest.raises(ContractError) as uni_conflict:
                await mgr.uninstall("xgboost")
            assert uni_conflict.value.code == "conflict"
            release_prepare.set()
            with pytest.raises(ContractError):
                await uni_task

        asyncio.run(_scenario())
    finally:
        records.close()


def test_ml_extras_user_overlay_reclaimable_when_extras_copy_exists(tmp_path: Path) -> None:
    """When a package exists in BOTH user_overlay and ml-extras, Settings can reclaim the ml-extras copy."""
    overlay_dir = tmp_path / "overlay-venv"
    interp = overlay_dir / ("Scripts" if sys.platform == "win32" else "bin") / ("python.exe" if sys.platform == "win32" else "python")
    interp.parent.mkdir(parents=True, exist_ok=True)
    interp.write_bytes(b"stub")

    fake_packages = SimpleNamespace(
        state={
            "overlay": {
                "interpreterPath": str(interp),
                "environmentPath": str(overlay_dir),
                "packages": ["xgboost>=3.0"],
            }
        }
    )

    async def _fake_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
        _write_fake_pkg(staging_site, spec["importName"], "X = 'redundant'\n")

    mgr = MlExtrasManager(
        _StubCtx(),
        tmp_path,
        packages=fake_packages,
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
        installer=_fake_install,
        verifier=lambda _s, _p: asyncio.sleep(0),
    )
    asyncio.run(mgr.install("xgboost"))

    both = mgr.package_status("xgboost")
    assert both["status"] == "user_overlay"
    assert both["source"] == "user_overlay"
    assert both["canUninstall"] is True
    assert both["installedBytes"] is not None and both["installedBytes"] > 0

    after = asyncio.run(mgr.uninstall("xgboost"))
    assert not mgr.package_dir("xgboost").exists()
    assert after["status"] == "user_overlay"
    assert after["source"] == "user_overlay"
    assert after["canUninstall"] is False
    assert after["installedBytes"] is None


def test_ml_extras_user_overlay_and_environment_detection(tmp_path: Path) -> None:
    overlay_dir = tmp_path / "overlay-venv"
    interp = overlay_dir / ("Scripts" if sys.platform == "win32" else "bin") / ("python.exe" if sys.platform == "win32" else "python")
    interp.parent.mkdir(parents=True, exist_ok=True)
    interp.write_bytes(b"stub")

    fake_packages = SimpleNamespace(
        state={
            "overlay": {
                "interpreterPath": str(interp),
                "environmentPath": str(overlay_dir),
                "packages": ["xgboost>=3.0"],
            }
        }
    )
    mgr = MlExtrasManager(
        _StubCtx(),
        tmp_path,
        packages=fake_packages,
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda name: name == "catboost",
    )

    xgb = mgr.package_status("xgboost")
    assert xgb["status"] == "user_overlay"
    assert xgb["source"] == "user_overlay"
    assert xgb["canUninstall"] is False
    assert mgr.is_available("xgboost") is True
    with pytest.raises(ContractError) as overlay_err:
        asyncio.run(mgr.uninstall("xgboost"))
    assert overlay_err.value.code == "conflict"

    cb = mgr.package_status("catboost")
    assert cb["status"] == "installed"
    assert cb["source"] == "environment"
    assert cb["canUninstall"] is False
    assert mgr.is_available("catboost") is True
    with pytest.raises(ContractError) as env_err:
        asyncio.run(mgr.uninstall("catboost"))
    assert env_err.value.code == "conflict"


# ── 3. TALYX_QUANT_ML_EXTRAS_PATHS sys.path.append priority & macOS libomp ────

def test_ml_extras_sys_path_priority_strictly_below_user_overlay_and_not_in_pythonpath(tmp_path: Path) -> None:
    overlay_site = tmp_path / "user-overlay-site"
    ml_extras_site = tmp_path / "ml-extras-site"
    _write_fake_pkg(overlay_site, "talyx_priority_probe", "SOURCE = 'user_overlay'\n")
    _write_fake_pkg(ml_extras_site, "talyx_priority_probe", "SOURCE = 'ml_extras'\n")
    _write_fake_pkg(ml_extras_site, "talyx_only_ml_extra", "SOURCE = 'ml_extras_only'\n")

    # research_process.environment() NEVER puts ml-extras paths into PYTHONPATH.
    env = research_process.environment(ml_extras_paths=[str(ml_extras_site)])
    assert str(ml_extras_site) not in env.get("PYTHONPATH", "")
    assert env[ML_EXTRAS_PATHS_ENV] == str(ml_extras_site)

    # Real subprocess: site/overlay path precedes sys.path.append(ml_extras_site).
    script = (
        "import json, os, sys; "
        f"sys.path.insert(1, {str(overlay_site)!r}); "
        "from modules.quant.native.ml_runtime import apply_ml_extras_runtime; "
        "appended = apply_ml_extras_runtime(); "
        "import talyx_priority_probe, talyx_only_ml_extra; "
        "print(json.dumps({"
        "'appended': appended, "
        "'priority': talyx_priority_probe.SOURCE, "
        "'only': talyx_only_ml_extra.SOURCE, "
        "'overlay_idx': sys.path.index(" + repr(str(overlay_site)) + "), "
        "'extras_idx': sys.path.index(" + repr(str(ml_extras_site)) + "), "
        "'in_pythonpath': " + repr(str(ml_extras_site)) + " in os.environ.get('PYTHONPATH', '')"
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-s", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["appended"] == [str(ml_extras_site)]
    assert payload["priority"] == "user_overlay"
    assert payload["only"] == "ml_extras_only"
    assert payload["overlay_idx"] < payload["extras_idx"]
    assert payload["in_pythonpath"] is False


def test_worker_pool_spawned_worker_resolves_ml_extras_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spawned WorkspaceWorkerPool workers call apply_ml_extras_runtime() at startup."""
    extras_site = tmp_path / "pool-ml-extras"
    _write_fake_pkg(extras_site, "talyx_pool_ml_probe", "VALUE = 'from_worker_pool'\n")
    monkeypatch.setenv(ML_EXTRAS_PATHS_ENV, str(extras_site))

    pool = WorkspaceWorkerPool("ws-ml-probe", max_workers=1)
    try:
        result = asyncio.run(
            pool.submit(
                __name__,
                "_worker_pool_import_probe",
                {"module": "talyx_pool_ml_probe"},
            )
        )
    finally:
        pool.shutdown(timeout_s=3.0)

    assert result["value"] == "from_worker_pool"
    assert result["pid"] != os.getpid()
    assert Path(result["file"]).is_relative_to(extras_site.resolve())


def test_tick_sweep_worker_child_resolves_ml_extras_paths_without_numpy(tmp_path: Path) -> None:
    """Spawned _tick_sweep_worker resolves packages from TALYX_QUANT_ML_EXTRAS_PATHS while staying numpy-free."""
    extras_site = tmp_path / "tick-ml-extras"
    proof_file = tmp_path / "tick_probe_proof.json"
    _write_fake_pkg(
        extras_site,
        "talyx_tick_ml_probe",
        (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path(os.environ['TALYX_TICK_PROBE_PROOF']).write_text(\n"
            "    json.dumps({'pid': os.getpid(), 'file': str(Path(__file__).resolve()), 'has_numpy': 'numpy' in sys.modules}),\n"
            "    encoding='utf-8',\n"
            ")\n"
            "def factory(_params):\n"
            "    return None\n"
        ),
    )

    req_path = tmp_path / "req.pkl"
    res_path = tmp_path / "res.pkl"
    with open(req_path, "wb") as fh:
        pickle.dump(
            {
                "specs": [],
                "chunk": [],
                "factory_module": "talyx_tick_ml_probe",
                "factory_name": "factory",
            },
            fh,
            protocol=pickle.HIGHEST_PROTOCOL,
        )

    env = research_process.environment(ml_extras_paths=[str(extras_site)])
    env["TALYX_TICK_PROBE_PROOF"] = str(proof_file)
    assert str(extras_site) not in env.get("PYTHONPATH", "")

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "modules.quant.native.strategy_engine._tick_sweep_worker",
            str(req_path),
            str(res_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    proof = json.loads(proof_file.read_text(encoding="utf-8"))
    assert proof["pid"] != os.getpid()
    assert Path(proof["file"]).is_relative_to(extras_site.resolve())
    assert proof["has_numpy"] is False
    with open(res_path, "rb") as fh:
        worker_out = pickle.load(fh)
    assert worker_out["pid"] == proof["pid"]
    assert worker_out["cells"] == []


def test_preload_macos_libomp_behavior(tmp_path: Path) -> None:
    fake_dylib = tmp_path / "libomp.dylib"
    fake_dylib.write_bytes(b"fake")
    calls: list[tuple[str, int]] = []

    def _loader(path: str, *, mode: int) -> object:
        calls.append((path, mode))
        return object()

    assert preload_macos_libomp(str(fake_dylib), platform_name="win32", loader=_loader) is None
    assert calls == []
    assert preload_macos_libomp(str(tmp_path / "missing.dylib"), platform_name="darwin", loader=_loader) is None
    assert calls == []
    loaded = preload_macos_libomp(str(fake_dylib), platform_name="darwin", loader=_loader)
    assert loaded == str(fake_dylib)
    assert calls == [(str(fake_dylib), ctypes.RTLD_GLOBAL)]
    assert LIBOMP_PATH_ENV == "TALYX_LIBOMP_PATH"
    assert callable(apply_ml_extras_runtime)


# ── 4. RunController pre-_admit() guard (zero persisted qrun) ─────────────────

@pytest.mark.parametrize("algorithm", ["xgboost", "catboost"])
def test_run_controller_pre_admit_raises_optional_package_missing_with_zero_qrun(
    tmp_path: Path, algorithm: str
) -> None:
    records = WorkRecords(tmp_path)
    try:
        mgr = MlExtrasManager(
            _StubCtx(),
            tmp_path,
            records=records,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
        )
        run_store = RunStore(records, ml_extras=mgr)
        services = SimpleNamespace(ml_extras=mgr)
        obj = {
            "id": "sig_ml_1",
            "kind": "signal",
            "mode": "tabular_ml",
            "name": f"Test {algorithm}",
            "workspaceId": "ws-1",
            "version": 1,
            "directory": str(tmp_path / "objects" / "sig_ml_1"),
            "settings": {
                "mode": "tabular_ml",
                "data": {"symbols": ["US:AAPL", "US:MSFT", "US:GOOGL"], "timeframe": "1d", "start": "2024-01-01"},
                "params": {"algorithm": algorithm, "featureSet": "alpha158"},
                "run": {},
            },
        }

        with pytest.raises(ContractError) as exc_info:
            asyncio.run(run_store.jobs.start(SignalAdapter(), "single", {}, obj, services, None))

        err = exc_info.value
        assert err.code == "optional_package_missing"
        assert err.execution == "not_started"
        assert err.effects == "none"
        assert err.details["package"] == algorithm
        assert err.details["displayName"] == ("XGBoost" if algorithm == "xgboost" else "CatBoost")
        assert err.details["estimatedDownloadMb"] > 0
        assert err.details["builtInAlternatives"] == ["lightgbm", "linear", "ridge", "lasso"]
        assert err.details["settingsSection"] == SETTINGS_SECTION_ID

        # Critical invariant: ZERO failed qrun records persisted and zero run directories created!
        assert records.list("qrun") == []
        assert list(run_store.root.iterdir()) == []
    finally:
        records.close()


def test_required_ml_extra_allows_builtin_algorithms() -> None:
    for algo in ("lightgbm", "linear", "ridge", "lasso"):
        assert required_ml_extra_for_settings({"mode": "tabular_ml", "params": {"algorithm": algo}}, kind="signal") is None
    assert required_ml_extra_for_settings({"mode": "formula", "formula": "$close"}, kind="signal") is None
    assert required_ml_extra_for_settings({"mode": "tabular_ml", "params": {"algorithm": "xgboost"}}, kind="signal") == "xgboost"
    assert required_ml_extra_for_settings({"mode": "tabular_ml", "params": {"algorithm": "catboost"}}, kind="signal") == "catboost"


# ── 5. validate_object structured issue alongside other issues ────────────────

def test_validate_object_signal_inputs_emits_optional_package_missing_without_short_circuiting(tmp_path: Path) -> None:
    ctx = _StubCtx()
    mgr = MlExtrasManager(
        ctx,
        tmp_path,
        platform_tag="win_amd64",
        python_version="3.13",
        env_checker=lambda _name: False,
    )
    services = SimpleNamespace(
        ctx=ctx,
        ml_extras=mgr,
        freeze_store=SimpleNamespace(get=lambda _fid: None),
        queue=SimpleNamespace(budget=1024 * 1024 * 1024),
    )
    obj = {
        "id": "sig_xgb_val",
        "kind": "signal",
        "mode": "tabular_ml",
        "settings": {
            "mode": "tabular_ml",
            "data": {"symbols": ["US:AAPL", "US:MSFT", "US:GOOGL"], "timeframe": "1d", "start": "2024-01-01"},
            "params": {"algorithm": "xgboost", "featureSet": "alpha158"},
            "run": {},
        },
    }

    res = asyncio.run(SignalAdapter().validate_object("signal_inputs", {"mode": "signal_inputs"}, obj, services))
    assert res["valid"] is False
    issues = res["issues"]
    opt_issues = [item for item in issues if item.get("code") == "optional_package_missing"]
    other_issues = [item for item in issues if item.get("code") != "optional_package_missing"]
    assert len(opt_issues) == 1
    assert opt_issues[0]["severity"] == "error"
    assert opt_issues[0]["field"] == "algorithm"
    assert opt_issues[0]["package"] == "xgboost"
    assert opt_issues[0]["displayName"] == "XGBoost"
    assert opt_issues[0]["estimatedDownloadMb"] == 46.7
    assert opt_issues[0]["builtInAlternatives"] == ["lightgbm", "linear", "ridge", "lasso"]
    assert opt_issues[0]["settingsSection"] == SETTINGS_SECTION_ID
    assert opt_issues[0]["message"]
    # Must NOT short-circuit other validations (empty Market coverage emits the "data" issue alongside!).
    assert any(item.get("field") == "data" for item in other_issues)


# ── 6. Snapshot rerun guard ───────────────────────────────────────────────────

def test_snapshot_rerun_raises_optional_package_missing_before_binding_or_running(tmp_path: Path) -> None:
    records = WorkRecords(tmp_path)
    try:
        mgr = MlExtrasManager(
            _StubCtx(),
            tmp_path,
            records=records,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
        )
        run_store = RunStore(records, ml_extras=mgr)
        bound_calls: list[Any] = []

        class _LibraryStore:
            values_root = tmp_path / "library" / "values"

            def sync_owner_refs(self, **kwargs: Any) -> None:
                bound_calls.append(kwargs)

            def delete_owner_refs(self, owner_id: str) -> None:
                bound_calls.append(("delete", owner_id))

        services = SimpleNamespace(
            ml_extras=mgr,
            library=SimpleNamespace(ctx=_StubCtx(), store=_LibraryStore()),
        )
        item = {"itemId": "si_cat_1", "name": "CatBoost Alpha", "kind": "signal"}
        version = {
            "itemId": "si_cat_1",
            "versionId": "sv_cat_1",
            "objectId": "sig_cat_1",
            "freezeId": None,
            "meta": {
                "entry": "signal.py",
                "settings": {
                    "mode": "tabular_ml",
                    "data": {"symbols": ["US:AAPL", "US:MSFT", "US:GOOGL"], "timeframe": "1d"},
                    "params": {"algorithm": "catboost", "featureSet": "alpha158"},
                    "run": {},
                },
                "execution": {
                    "runKind": "single",
                    "objectVersion": 1,
                    "dataRequest": {},
                    "invocation": {},
                    "environment": {"preparationId": None, "baseDigest": "stub"},
                    "sourceIdentity": {},
                    "commonCodeSnapshot": {"files": []},
                },
            },
        }

        with pytest.raises(ContractError) as exc_info:
            asyncio.run(run_store.jobs.rerun(SignalAdapter(), item, version, {}, services, None))

        err = exc_info.value
        assert err.code == "optional_package_missing"
        assert err.execution == "not_started"
        assert err.effects == "none"
        assert err.details["package"] == "catboost"
        assert err.details["settingsSection"] == SETTINGS_SECTION_ID
        assert records.list("qrun") == []
        assert bound_calls == []
    finally:
        records.close()


# ── 7. Migration preservation & Developer source_language extraPaths ──────────

def test_quant_preserve_paths_includes_ml_extras() -> None:
    assert "data/ml-extras" in migration.QUANT_PRESERVE_PATHS
    assert entry.module.migration is not None
    assert "data/ml-extras" in entry.module.migration.preserve_paths


def test_source_language_appends_installed_ml_extras_to_developer_extra_paths(tmp_path: Path) -> None:
    records = WorkRecords(tmp_path)
    try:
        common_root = tmp_path / "common"
        common_root.mkdir(parents=True)
        proj_dir = tmp_path / "objects" / "sig_code_1"
        proj_dir.mkdir(parents=True)
        records.put(
            "qobject",
            {"id": "sig_code_1", "kind": "signal", "directory": str(proj_dir), "deleted": False},
        )

        async def _fake_install(spec: dict[str, Any], _plat: dict[str, Any], staging_site: Path, _req: Path) -> None:
            _write_fake_pkg(staging_site, spec["importName"])

        mgr = MlExtrasManager(
            _StubCtx(),
            tmp_path,
            records=records,
            platform_tag="win_amd64",
            python_version="3.13",
            env_checker=lambda _name: False,
            installer=_fake_install,
            verifier=lambda _s, _p: asyncio.sleep(0),
        )
        fake_packages = SimpleNamespace(
            active_environment=lambda: {
                "interpreterPath": sys.executable,
                "environmentPath": str(Path(sys.executable).parent.parent),
                "pythonVersion": "3.13",
            }
        )
        lang = development_support.install(
            _StubCtx(),
            records,
            None,
            SimpleNamespace(root=common_root),
            fake_packages,
            ml_extras=mgr,
        )
        req = {
            "capability": "language",
            "project": {"projectId": "p1", "root": str(proj_dir)},
            "document": {},
        }

        before = asyncio.run(lang.invoke(req, None))
        before_spec = language_spec(before)
        assert before_spec is not None
        assert str(mgr.site_packages_dir("xgboost")) not in before_spec["paths"]

        asyncio.run(mgr.install("xgboost"))
        after = asyncio.run(lang.invoke(req, None))
        after_spec = language_spec(after)
        assert after_spec is not None
        assert str(mgr.site_packages_dir("xgboost")) in after_spec["paths"]
        # Appended AFTER project/module/common paths.
        assert after_spec["paths"][-1] == str(mgr.site_packages_dir("xgboost"))
    finally:
        records.close()


# ── 8. Manifest, contract actions & parity.json declarations ──────────────────

def test_manifest_actions_and_parity_declarations() -> None:
    manifest = json.loads((QUANT_ROOT / "talyx.module.json").read_text(encoding="utf-8"))
    assert "optional_packages_settings" in manifest["views"]
    sections = manifest["provides"]["platform.settings_section"]
    assert sections == [
        {
            "id": "optional_packages",
            "descriptor": {
                "title": "Optional packages",
                "view": "optional_packages_settings",
            },
        }
    ]

    status_spec = entry.module.actions["optional_packages.status"]
    assert status_spec.effects == ("read",)
    assert status_spec.callers is None
    assert status_spec.task is False

    install_spec = entry.module.actions["optional_packages.install"]
    assert set(install_spec.effects) == {"external", "write"}
    assert install_spec.callers == ("user",)
    assert install_spec.task is True

    uninstall_spec = entry.module.actions["optional_packages.uninstall"]
    assert uninstall_spec.effects == ("delete",)
    assert uninstall_spec.callers == ("user",)
    assert uninstall_spec.task is False

    parity = json.loads((QUANT_ROOT / "parity.json").read_text(encoding="utf-8"))
    assert "userOnly" in parity["quant.optional_packages.install"]
    assert "userOnly" in parity["quant.optional_packages.uninstall"]
    assert "quant.optional_packages.status" not in parity
    assert ml_extras.OPTIONAL_ML_PACKAGES == ("xgboost", "catboost")
