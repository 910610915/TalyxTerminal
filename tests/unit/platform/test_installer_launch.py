"""Unit tests for the Windows Electron launcher stub (installer/launch.py) and Electron staging layout."""

from __future__ import annotations

import hashlib
import json
import sys
import uuid
import zipfile
from pathlib import Path

import pytest

from installer import build, launch


def test_forward_to_electron_passes_flags_strips_run_as_node_and_exits_zero(tmp_path: Path):
    install_root = tmp_path / "app"
    exe = install_root / "electron" / "TALYX-Fork.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")

    captured: dict[str, object] = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        return object()

    argv = [
        "--start-in-tray",
        "--data-root",
        str(tmp_path / "data"),
        "--profile",
        str(tmp_path / "profile"),
        "--workspace-id",
        "ws-1",
        "--remote-debugging-port=19522",
    ]
    code = launch.forward_to_electron(
        argv,
        install_root=install_root,
        env={"PATH": r"C:\Windows\System32", "ELECTRON_RUN_AS_NODE": "1", "TALYX_DATA_DIR": str(tmp_path / "data")},
        popen=fake_popen,
    )
    assert code == 0
    assert captured["cmd"] == [str(exe.resolve()), *argv]
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["cwd"] == str(install_root.resolve())
    assert "ELECTRON_RUN_AS_NODE" not in kwargs["env"]
    assert kwargs["close_fds"] is True


def test_run_launcher_returns_nonzero_when_electron_missing(tmp_path: Path, capsys):
    code = launch.run_launcher(["--start-in-tray"], install_root=tmp_path / "missing-app")
    assert code == 1
    assert "TALYX could not start" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registry Run cleanup test")
def test_cleanup_windows_run_entries_removes_only_matching_install_entries(tmp_path: Path):
    import winreg

    install_root = (tmp_path / "TALYX-Install").resolve()
    other_install = (tmp_path / "Other-TALYX").resolve()
    data_root = (tmp_path / "TALYX-Data").resolve()
    legacy_name = launch.legacy_run_value_name(data_root)
    test_subkey = rf"Software\TALYXTest\RunCleanup-{uuid.uuid4().hex}"

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, test_subkey) as key:
        winreg.SetValueEx(key, legacy_name, 0, winreg.REG_SZ, f'"{install_root}\\.venv\\Scripts\\pythonw.exe" launch.py')
        winreg.SetValueEx(key, "TALYX-deadbeef00001111", 0, winreg.REG_SZ, f'"{install_root}\\launch.py" --start-in-tray')
        winreg.SetValueEx(
            key,
            "electron.app.TALYX",
            0,
            winreg.REG_SZ,
            f'"{install_root}\\electron\\TALYX-Fork.exe" --start-in-tray --data-root "{data_root}"',
        )
        winreg.SetValueEx(
            key,
            "electron.app.OtherTALYX",
            0,
            winreg.REG_SZ,
            f'"{other_install}\\electron\\TALYX-Fork.exe" --start-in-tray',
        )
        winreg.SetValueEx(key, "UnrelatedApp", 0, winreg.REG_SZ, r'"C:\Program Files\Other\app.exe"')

    try:
        removed = launch.cleanup_windows_run_entries(install_root, data_root, subkey=test_subkey)
        assert set(removed) == {legacy_name, "TALYX-deadbeef00001111", "electron.app.TALYX"}

        remaining: dict[str, str] = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_subkey, 0, winreg.KEY_READ) as key:
            idx = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, idx)
                except OSError:
                    break
                idx += 1
                remaining[name] = value
        assert set(remaining) == {"electron.app.OtherTALYX", "UnrelatedApp"}
    finally:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, test_subkey)


def test_run_launcher_uninstall_mode_cleans_run_entries_and_unregisters_aumid(tmp_path: Path, monkeypatch):
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        launch,
        "cleanup_windows_run_entries",
        lambda install_root, data_root: calls.append(("run", (install_root, data_root))) or [],
    )
    import host.notifications.aumid as aumid_mod

    monkeypatch.setattr(aumid_mod, "unregister_aumid", lambda: calls.append(("aumid", True)) or True)
    data_dir = tmp_path / "data"
    code = launch.run_launcher(["--uninstall", "--data-root", str(data_dir)], install_root=tmp_path / "app")
    assert code == 0
    assert calls == [("run", ((tmp_path / "app").resolve(), data_dir.resolve())), ("aumid", True)]


def test_stage_electron_and_program_payload_partition(tmp_path: Path, monkeypatch):
    assert build.DEPENDENCIES == ("python", ".venv", "electron")
    assert "desktop" in build.ARCHIVE_PATHS

    fake_zip = tmp_path / "electron-test.zip"
    with zipfile.ZipFile(fake_zip, "w") as zf:
        zf.writestr("electron.exe", b"MZ-electron-binary")
        zf.writestr("icudtl.dat", b"icu-data")
        zf.writestr("resources/default_app.asar", b"default-asar")
    zip_sha = hashlib.sha256(fake_zip.read_bytes()).hexdigest()
    monkeypatch.setattr(build, "ELECTRON_HASH", zip_sha)

    app = tmp_path / "app"
    app.mkdir()
    build.stage_electron(app, tmp_path / "work", electron_zip=fake_zip)

    assert not (app / "electron" / "electron.exe").exists()
    assert (app / "electron" / "TALYX-Fork.exe").read_bytes() == b"MZ-electron-binary"
    assert not (app / "electron" / "resources" / "default_app.asar").exists()
    pkg = json.loads((app / "electron" / "resources" / "app" / "package.json").read_text(encoding="utf-8"))
    assert pkg["main"] == "index.cjs"
    assert pkg["productName"] == "TALYX-Fork"
    assert (app / "electron" / "resources" / "app" / "index.cjs").read_text(encoding="utf-8") == (
        'require("../../../desktop/dist/main.cjs");\n'
    )

    # Verify update package payload (`program()`) includes desktop/ and excludes electron/.
    (app / "desktop" / "dist").mkdir(parents=True)
    (app / "desktop" / "dist" / "main.cjs").write_text("// main\n", encoding="utf-8")
    (app / "desktop" / "assets").mkdir(parents=True)
    (app / "desktop" / "assets" / "talyx.ico").write_bytes(b"ICO")
    dist_info = app / build.SITE / "talyx-0.4.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "RECORD").write_text("host/app.py,,\ntalyx-0.4.0.dist-info/RECORD,,\n", encoding="utf-8")
    (app / build.SITE / "host").mkdir(parents=True)
    (app / build.SITE / "host" / "app.py").write_text("# pkg\n", encoding="utf-8")
    (app / "dependencies.json").write_text("{}", encoding="utf-8")

    update = tmp_path / "update"
    build.program(app, update)
    rel_files = sorted(p.relative_to(update).as_posix() for p in update.rglob("*") if p.is_file())
    assert "desktop/dist/main.cjs" in rel_files
    assert "desktop/assets/talyx.ico" in rel_files
    assert not any(f.startswith("electron/") for f in rel_files)
    assert "dependencies.json" not in rel_files
