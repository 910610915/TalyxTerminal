"""Thin compatibility launcher and uninstaller hook for installed Windows builds.

Installed shortcuts launch ``{app}\\electron\\TALYX.exe`` directly. This stub remains beside it so:
- pre-Electron (``<= v0.4.0``) in-app update helpers that restart ``pythonw.exe -B -X utf8 "{app}\\launch.py"``
  seamlessly open the new Electron ``TALYX.exe``; and
- Inno Setup's ``[UninstallRun]`` (``launch.py --uninstall``) removes legacy and Electron Windows startup entries
  for this installation plus the per-user AppUserModelID registration.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WINDOWS_RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def electron_executable(install_root: Path = ROOT) -> Path:
    return install_root / "electron" / "TALYX.exe"


def legacy_run_value_name(data_root: Path) -> str:
    normalized = os.path.normcase(str(Path(data_root).resolve()))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"TALYX-{digest}"


def resolve_data_root(argv: Sequence[str], env: Mapping[str, str] | None = None) -> Path:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--data-root", type=Path)
    args, _ = parser.parse_known_args(list(argv))
    active_env = os.environ if env is None else env
    if args.data_root is not None:
        return args.data_root.resolve()
    configured = (active_env.get("TALYX_DATA_DIR") or "").strip()
    if configured:
        return Path(configured).resolve()
    local_app_data = (active_env.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        return (Path(local_app_data) / "TALYX" / "Data").resolve()
    return (Path.home() / "AppData" / "Local" / "TALYX" / "Data").resolve()


def _matches_install_startup_entry(
    name: str,
    value: object,
    *,
    legacy_name: str,
    install_root: Path,
) -> bool:
    if name == legacy_name:
        return True
    if not isinstance(value, str) or not value.strip():
        return False
    lowered = os.path.normcase(value).replace("/", "\\")
    electron_norm = os.path.normcase(str(electron_executable(install_root).resolve())).replace("/", "\\")
    if electron_norm in lowered:
        return True
    if name.startswith("TALYX-"):
        install_norm = os.path.normcase(str(install_root.resolve())).replace("/", "\\")
        if install_norm in lowered:
            return True
    return False


def cleanup_windows_run_entries(
    install_root: Path,
    data_root: Path,
    *,
    subkey: str = WINDOWS_RUN_SUBKEY,
) -> list[str]:
    """Delete legacy ``TALYX-<hash>`` and Electron login entries matching this installation."""
    if sys.platform != "win32":
        return []
    import winreg

    legacy_name = legacy_run_value_name(data_root)
    removed: list[str] = []
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            subkey,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        )
    except FileNotFoundError:
        return []

    with key:
        matches: list[str] = []
        index = 0
        while True:
            try:
                name, value, _ = winreg.EnumValue(key, index)
            except OSError:
                break
            index += 1
            if _matches_install_startup_entry(
                name,
                value,
                legacy_name=legacy_name,
                install_root=install_root,
            ):
                matches.append(name)
        for name in matches:
            try:
                winreg.DeleteValue(key, name)
                removed.append(name)
            except FileNotFoundError:
                continue
    return removed


def uninstall(install_root: Path = ROOT, data_root: Path | None = None) -> list[str]:
    resolved_root = install_root.resolve()
    resolved_data = data_root.resolve() if data_root is not None else resolve_data_root(())
    removed = cleanup_windows_run_entries(resolved_root, resolved_data)
    for path_entry in (str(resolved_root), str(resolved_root / "sdk")):
        if path_entry not in sys.path:
            sys.path.insert(0, path_entry)
    from host.notifications.aumid import unregister_aumid

    unregister_aumid()
    return removed


def _notify_launch_error(message: str) -> None:
    is_pythonw = Path(sys.executable).name.lower() == "pythonw.exe"
    if is_pythonw and sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, message, "TALYX", 16)
    elif sys.stderr is not None:
        print(message, file=sys.stderr, flush=True)


def forward_to_electron(
    argv: Sequence[str],
    *,
    install_root: Path = ROOT,
    env: Mapping[str, str] | None = None,
    popen=subprocess.Popen,
) -> int:
    exe = electron_executable(install_root.resolve())
    if not exe.is_file():
        raise FileNotFoundError(f"TALYX Electron executable not found: {exe}")
    child_env = dict(os.environ if env is None else env)
    # Never let a parent Node-mode flag suppress the Electron GUI shell.
    child_env.pop("ELECTRON_RUN_AS_NODE", None)
    kwargs: dict[str, object] = {
        "cwd": str(install_root.resolve()),
        "env": child_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    popen([str(exe), *argv], **kwargs)
    return 0


def run_launcher(argv: Sequence[str], *, install_root: Path = ROOT) -> int:
    args = list(argv)
    if "--uninstall" in args:
        data_root = resolve_data_root(args)
        uninstall(install_root=install_root, data_root=data_root)
        return 0
    try:
        return forward_to_electron(args, install_root=install_root)
    except OSError as exc:
        _notify_launch_error(f"TALYX could not start: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(run_launcher(sys.argv[1:]))
