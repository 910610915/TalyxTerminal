"""Standard 13: a third-party module installs from a zip or a folder, is enabled, disabled and uninstalled, gets its
own environment for extra packages (or says what is missing), and uses the same platform as official modules."""

from __future__ import annotations

import json
import shutil
import sys
import zipfile
from pathlib import Path

import pytest
from talyx_sdk import ContractError

from tests.platform.harness import FIXTURES, prepare, run, running, write_contract

PACKAGE = "talyx_extra_fixture"


def wheel(folder: Path) -> Path:
    """A minimal wheel built by hand, so installing it needs no network."""
    path = folder / f"{PACKAGE}-1.0-py3-none-any.whl"
    info = f"{PACKAGE}-1.0.dist-info"
    files = {f"{PACKAGE}/__init__.py": "VALUE = 41\n",
             f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {PACKAGE}\nVersion: 1.0\n",
             f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    files[f"{info}/RECORD"] = "".join(f"{name},,\n" for name in files) + f"{info}/RECORD,,\n"
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


def third_party(folder: Path, requirement: str | None) -> Path:
    import sys
    module = folder / "thirdparty"
    sys.path.insert(0, str(folder))
    shutil.copytree(FIXTURES / "late", module)
    manifest = json.loads((module / "talyx.module.json").read_text())
    manifest.update(id="thirdparty", name="Third party")
    if requirement:
        manifest["python"] = {"requirements": [requirement]}
    (module / "talyx.module.json").write_text(json.dumps(manifest))
    entry = module / "backend" / "entry.py"
    text = entry.read_text().replace('Module("late")', 'Module("thirdparty")')
    text += '''

@module.action(effects=["read"])
async def extra(input: Empty, call: Call) -> dict:
    """Uses an extra package and the platform's storage, like any module."""
    import os
    directories = await call.process.ctx.platform.storage()
    value = None
    if os.environ.get("THIRDPARTY_EXTRA"):
        import talyx_extra_fixture
        value = talyx_extra_fixture.VALUE
    return {"value": value, "dataDir": directories["dataDir"]}
'''
    entry.write_text(text)
    write_contract(module)
    return module


def user():
    return {"origin": "user", "module": None, "workspaceId": None, "session": None}


@pytest.mark.parametrize("packed", [False, True], ids=["folder", "zip"])
def test_install_enable_disable_uninstall(tmp_path, packed):
    async def scenario():
        source = third_party(tmp_path / "source", None)
        if packed:
            archive = tmp_path / "thirdparty.zip"
            with zipfile.ZipFile(archive, "w") as output:
                for path in source.rglob("*"):
                    if "__pycache__" not in path.parts:
                        output.write(path, Path("thirdparty") / path.relative_to(source))
            source = archive
        async with running(tmp_path, test_modules=("echo",)) as platform:
            caller = {"origin": "ai", "module": None, "workspaceId": await platform.workspace(),
                      "ai": {"client": "test"}}

            async def invoke(action, value):
                return await platform.host.ai.invoke(caller, action, value)

            with pytest.raises(ContractError, match="cannot be uninstalled"):
                await invoke("platform.modules.uninstall", {"id": "echo"})
            assert platform.process("echo").state == "ready"
            state = await invoke("platform.modules.install", {"path": str(source)})
            assert state["source"] == "installed"
            await platform.ready("thirdparty")
            answer = await platform.call("thirdparty.extra")
            assert Path(answer["dataDir"]).parts[-2:] == ("modules", "thirdparty")
            assert (await invoke("platform.modules.disable", {"id": "thirdparty"}))["enabled"] is False
            with pytest.raises(ContractError):
                await platform.call("thirdparty.ping")
            refreshed = await invoke("platform.modules.reload", {"id": "thirdparty"})
            assert not refreshed["enabled"] and refreshed["state"] == "stopped"
            await invoke("platform.modules.enable", {"id": "thirdparty"})
            await platform.ready("thirdparty")
            await invoke("platform.modules.reload", {"id": "thirdparty"})
            await platform.ready("thirdparty")
            await invoke("platform.modules.uninstall", {"id": "thirdparty"})
            assert "thirdparty" not in [m["id"] for m in await platform.call("platform.modules.list")]
            assert not (tmp_path / "user" / "installed-modules" / "thirdparty").exists()
            assert Path(answer["dataDir"]).is_dir()   # uninstalling removes the code, not the module's data

    run(scenario())


def test_a_zip_that_writes_outside_its_folder_is_refused_before_anything_is_written(tmp_path):
    from host.catalog import Catalog

    archive = tmp_path / "escape.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("thirdparty/talyx.module.json", "{}")
        output.writestr("../escaped.txt", "outside")
    installed = tmp_path / "user" / "modules"
    catalog = Catalog(tmp_path / "official", installed, tmp_path / "state.json", tmp_path / "environments")
    with pytest.raises(ContractError) as refused:
        catalog.install(archive)
    assert refused.value.code == "invalid_module" and "../escaped.txt" in refused.value.message
    assert not (installed / "escaped.txt").exists() and not (tmp_path / "user" / "escaped.txt").exists()
    assert list(installed.iterdir()) == []


def test_extra_packages_get_their_own_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("THIRDPARTY_EXTRA", "1")

    async def scenario():
        source = third_party(tmp_path / "source", str(wheel(tmp_path)))
        async with running(tmp_path, test_modules=("echo",)) as platform:
            await platform.call("platform.modules.install", {"path": str(source)})
            await platform.ready("thirdparty", seconds=120)
            assert (await platform.call("thirdparty.extra"))["value"] == 41
            assert "environments" in platform.process("thirdparty").python

    run(scenario())


def test_an_environment_that_cannot_be_built_says_what_is_missing(tmp_path):
    async def scenario():
        source = third_party(tmp_path / "source", "talyx-no-such-package-anywhere==9.9")
        async with running(tmp_path, test_modules=("echo",)) as platform:
            state = await platform.call("platform.modules.install", {"path": str(source)})
            assert state["state"] == "failed"
            assert "talyx-no-such-package-anywhere" in state["problem"]

    run(scenario())


__all__ = ["prepare"]


def test_install_and_reload_validate_authoring_docs_before_switching(tmp_path):
    async def scenario():
        source = third_party(tmp_path / "source", None)
        manifest = source / "talyx.module.json"
        value = json.loads(manifest.read_bytes())
        value["ai"] = {"guide": "guide.md", "docs": [{"topic": "usage", "title": "Usage", "file": "usage.md"}]}
        manifest.write_text(json.dumps(value))
        (source / "guide.md").write_text("---\nname: Example\ndescription: Example module\n---\nGuide")
        async with running(tmp_path, test_modules=()) as platform:
            with pytest.raises(ContractError, match="usage.md"):
                await platform.call("platform.modules.install", {"path": str(source)})
            assert not (platform.host.catalog.installed_root / "thirdparty").exists()
            (source / "usage.md").write_text("Use this module.")
            await platform.call("platform.modules.install", {"path": str(source)})
            await platform.ready("thirdparty")
            original = platform.process("thirdparty")
            (platform.host.catalog.get("thirdparty").directory / "usage.md").unlink()
            with pytest.raises(ContractError, match="usage.md"):
                await platform.call("platform.modules.reload", {"id": "thirdparty"})
            assert platform.process("thirdparty") is original
            await platform.call("thirdparty.ping")
    run(scenario())


def frontend_module(folder: Path) -> Path:
    """An installed module whose frontend entry imports a second file."""
    module = prepare(folder, ("echo",)) / "echo"
    manifest = json.loads((module / "talyx.module.json").read_text())
    manifest["entries"]["frontend"] = "frontend/module.js"
    (module / "talyx.module.json").write_text(json.dumps(manifest))
    (module / "frontend").mkdir()
    (module / "frontend" / "module.js").write_text('import { words } from "./words.js";\nexport function activate() {}\n')
    (module / "frontend" / "words.js").write_text('export const words = "old";\n')
    return module


def test_a_change_to_a_file_the_frontend_imports_gives_the_module_new_file_addresses(tmp_path):
    """The window imports a module's frontend from its assetBase; the files it imports have their addresses under it.
    Each load changes the digest, and with it every address, so after Reload the
    window loads the changed file instead of the one it already holds."""
    from host.catalog import Catalog

    module = frontend_module(tmp_path / "installed-modules")
    catalog = Catalog(tmp_path / "official", module.parent, tmp_path / "state.json", tmp_path / "environments")
    before = catalog.load(module, "installed").digest
    (module / "frontend" / "words.js").write_text('export const words = "new";\n')
    after = catalog.load(module, "installed").digest
    assert before != after
    async def scenario():
        async with running(tmp_path / "app", test_modules=("echo",)) as platform:
            definition = next(item for item in platform.host.definitions() if item["id"] == "echo")
            assert definition["assetBase"] == f"/api/modules/echo/files/{definition['digest']}/"
    run(scenario())


@pytest.mark.skipif(sys.platform != "win32", reason="a file another program holds open cannot be deleted on Windows")
def test_an_uninstall_that_cannot_remove_the_folder_keeps_the_module_to_uninstall_again(tmp_path):
    from host.catalog import Catalog

    module = frontend_module(tmp_path / "installed-modules")
    catalog = Catalog(tmp_path / "official", module.parent, tmp_path / "state.json", tmp_path / "environments")
    catalog.discover()
    with (module / "frontend" / "words.js").open("rb"):
        with pytest.raises(ContractError) as refused:
            catalog.uninstall("echo")
        assert refused.value.code == "unavailable" and "words.js" in refused.value.message
        assert catalog.get("echo").directory == module
    catalog.uninstall("echo")
    assert "echo" not in catalog.modules and not module.exists()


def test_legacy_disabled_official_module_is_auto_enabled_and_disable_is_refused(tmp_path):
    from host.app import Host, HostConfig
    from host.catalog import Catalog
    from host.secrets import MemorySecrets

    official = prepare(tmp_path / "official", ("echo",))
    installed = prepare(tmp_path / "user" / "installed-modules", ("late",))
    state_path = tmp_path / "data" / "platform" / "modules.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        json.dumps({"disabled": ["echo", "late"], "thirdPartyWarningAccepted": True}),
        encoding="utf-8",
    )

    catalog = Catalog(official, installed, state_path, tmp_path / "data" / "platform" / "environments")
    catalog.discover()
    assert catalog.get("echo").enabled is True
    assert catalog.get("late").enabled is False
    assert "echo" not in catalog.disabled
    assert "late" in catalog.disabled
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted == {"disabled": ["late"], "thirdPartyWarningAccepted": True}

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=official,
                secrets_store=MemorySecrets(),
            )
        )
        host.catalog.discover()
        with pytest.raises(ContractError) as denied:
            await host.disable("echo")
        assert denied.value.code == "permission_denied"
        await host.notifications.close()
        await host.signals.close()

    run(scenario())


def test_environment_marker_validates_python_version_and_bounded_subprocess_kills_tree(tmp_path):
    import os
    import time

    from host.module_lifecycle import (
        ENV_READY_MARKER,
        _environment_ready,
        _shared_site_packages,
        run_bounded_subprocess,
    )

    env_dir = tmp_path / "env"
    python_path = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    python_path.parent.mkdir(parents=True)
    python_path.write_bytes(b"")
    marker = env_dir / ENV_READY_MARKER
    reqs = ["example==1.0"]

    base_marker = {
        "requirements": reqs,
        "basePython": sys.executable,
        "pythonVersion": sys.version,
        "shared": _shared_site_packages(),
    }
    marker.write_text(json.dumps(base_marker), encoding="utf-8")
    assert _environment_ready(env_dir, python_path, reqs) is True

    # Missing or changed pythonVersion must invalidate cached venv
    marker.write_text(json.dumps({**base_marker, "pythonVersion": "3.13.0-old"}), encoding="utf-8")
    assert _environment_ready(env_dir, python_path, reqs) is False

    # Changed shared site-packages path must invalidate cached venv
    marker.write_text(json.dumps({**base_marker, "shared": [str(tmp_path / "old-site")]}), encoding="utf-8")
    assert _environment_ready(env_dir, python_path, reqs) is False

    # Bounded subprocess timeout kills both parent and spawned grandchild process
    child_pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time; "
        "from pathlib import Path; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )

    def _pid_alive(pid: int) -> bool:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = k32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
            finally:
                k32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    async def scenario():
        with pytest.raises(TimeoutError):
            await run_bounded_subprocess([sys.executable, "-c", script], timeout=1.5, cwd=tmp_path)

    run(scenario())
    assert child_pid_file.is_file(), "grandchild did not spawn before timeout"
    grandchild_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _pid_alive(grandchild_pid), f"grandchild PID {grandchild_pid} leaked after timeout"
