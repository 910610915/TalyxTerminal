"""The desktop app on the new platform: it runs the Host with ``--desktop`` and talks to it as a window does.

Quitting lists what would stop (every open workspace with its running work, from public platform actions) and then
closes the Host's standard input, which stops the Host the way Ctrl+C does."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from tests.platform.harness import REPO, free_port, prepare

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the desktop app is Windows only")

HOST = """
import sys
from pathlib import Path
from host.app import Host, HostConfig
from host.secrets import MemorySecrets
from host.server import run
root, data, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
from host.files import write_json
write_json(data / "host" / "instance.json", {"desktopToken": "test-desktop"})
run(Host(HostConfig(data_dir=data, user_dir=data, port=port, ui_url="http://127.0.0.1:1/", official_root=root,
                    secrets_store=MemorySecrets(), desktop_token="test-desktop", desktop=True)), port, stop_on_stdin_close=True)
"""

HOST_PACKAGED = """
import sys
from pathlib import Path
from host.app import Host, HostConfig
from host.files import write_json
from host.secrets import MemorySecrets
from host.server import run
platform_root, official_root, data, port = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])
write_json(data / "host" / "instance.json", {"desktopToken": "test-desktop"})
run(Host(HostConfig(data_dir=data, user_dir=data, port=port, ui_url="http://127.0.0.1:1/",
                    official_root=official_root, platform_root=platform_root,
                    secrets_store=MemorySecrets(), desktop_token="test-desktop", desktop=True)),
    port, stop_on_stdin_close=True)
"""


def test_login_command_uses_the_declared_release_launcher_without_system_node(tmp_path, monkeypatch):
    from host.desktop.settings import LoginStartup
    from installer.launch import launch_arguments

    program = tmp_path / "Program Files" / "TALYX"
    scripts = program / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    pythonw = scripts / "pythonw.exe"
    pythonw.touch()
    launcher = program / "launch.py"
    launcher.touch()
    data = tmp_path / "User Data"
    monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("TALYX_RELEASE_LAUNCHER", str(launcher))
    monkeypatch.setenv("TALYX_FORK_DATA_DIR", str(tmp_path / "other"))

    args = ["--start-in-tray", "--data-root", str(data)]
    assert LoginStartup(data).command() == subprocess.list2cmdline([pythonw, "-B", "-X", "utf8", launcher, *args])
    assert launch_arguments(args) == (data, ["--start-in-tray"])
    assert launch_arguments(["--uninstall"]) == (tmp_path / "other", ["--uninstall"])


def test_source_login_command_keeps_the_development_entry_and_node(tmp_path, monkeypatch):
    from host.desktop.settings import LoginStartup

    monkeypatch.delenv("TALYX_RELEASE_LAUNCHER", raising=False)
    node = tmp_path / "node.exe"
    node.touch()
    monkeypatch.setenv("PATH", str(tmp_path))
    assert LoginStartup(tmp_path).command() == subprocess.list2cmdline([
        Path(sys.executable).with_name("pythonw.exe"), "-B", REPO / "host/desktop/login.py",
        "--start-in-tray", "--data-root", tmp_path, "--node", node,
    ])


def test_host_does_not_announce_the_desktop_url_if_listening_fails(tmp_path):
    root = prepare(tmp_path / "modules", ())
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", HOST, str(root), str(tmp_path / "data"),
                                 str(port)], cwd=REPO, env={**os.environ, "PYTHONPATH": str(REPO / "sdk")},
                                capture_output=True, text=True, encoding="utf8", timeout=60)
    assert result.returncode != 0 and "bind" in result.stderr.lower(), result.stderr
    assert "TALYX UI: " not in result.stdout


def test_windowless_desktop_passes_its_log_to_the_owned_host(tmp_path):
    # A small Host with the production handoff and shutdown protocol. The last write is flushed at interpreter exit.
    (tmp_path / "host.py").write_text(
        "import sys\nprint('TALYX UI: ready', flush=True)\nsys.stdin.read()\nsys.stderr.write('backend stopped')\n",
        encoding="utf8",
    )
    driver = '''
import sys
from pathlib import Path
from installer.launch import _configure_stdio
root = Path(sys.argv[1])
_configure_stdio(root / "desktop.log")
from host.desktop import app
app.ROOT = root
app.Bridge = lambda url, data_root, *, on_reconnect=None: None
desktop = app.Desktop("http://localhost:1/", 1, data_root=app.ROOT)
desktop.stop_interface = lambda: None
desktop.start_backend()
try:
    desktop.confirmed_exit()
    desktop.stdout_thread.join(10)
    sys.exit(desktop.exit_code)
finally:
    desktop.job.close()
'''
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk")])}
    result = subprocess.run([Path(sys.executable).with_name("pythonw.exe"), "-B", "-X", "utf8", "-c", driver,
                             str(tmp_path)], env=env, cwd=REPO, creationflags=subprocess.DETACHED_PROCESS, timeout=45)
    log = (tmp_path / "desktop.log").read_text(encoding="utf8")
    assert result.returncode == 0 and "backend stopped" in log, log


def test_quitting_lists_what_stops_then_stops_the_host(tmp_path):
    from host.desktop.app import Desktop
    from host.desktop.bridge import Bridge

    root = prepare(tmp_path / "modules", ("echo",))
    port = free_port()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk"), str(root)])}
    host = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", HOST, str(root), str(tmp_path / "data"),
                             str(port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env=env, cwd=REPO, text=True, encoding="utf8")
    try:
        for line in host.stdout:
            if line.startswith("TALYX UI: "):
                break
        else:
            raise AssertionError(f"The Host did not start: exit code {host.wait()}")
        bridge = Bridge(f"ws://127.0.0.1:{port}/ws/bridge", tmp_path / "data")
        try:
            deadline = time.monotonic() + 30
            while bridge.call("platform.modules.list")[0]["state"] != "ready":
                assert time.monotonic() < deadline, "echo did not start"
                time.sleep(0.1)
            opened = bridge.call("platform.workspace.open", {"name": "One"})
            desktop = Desktop("http://127.0.0.1:1/", port, attach=True, data_root=tmp_path / "data")
            desktop.bridge = bridge
            preview = desktop.exit_preview()
            assert [item["workspace"]["workspaceId"] for item in preview["workspaces"]] == [opened["workspaceId"]]
            assert preview == {"workspaces": [{"workspace": opened, "activities": []}]}
        finally:
            bridge.close()
        host.stdin.close()
        assert host.wait(timeout=60) == 0
    finally:
        if host.poll() is None:
            host.kill()


def test_cancelling_an_inflight_power_request_still_allows_shutdown():
    import asyncio
    import threading

    from host.desktop.settings import PowerRequest

    async def scenario():
        entered, release = threading.Event(), threading.Event()

        def execute(flags):
            entered.set()
            return release.wait(3)

        power = PowerRequest(execute)
        setting = asyncio.create_task(power.set(True))
        assert await asyncio.to_thread(entered.wait, 3)
        setting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await setting
        release.set()
        await asyncio.wait_for(power.close(), 3)
        assert not power.thread.is_alive()

    asyncio.run(scenario())


DPI_PROCESS_CHECK = """
import ctypes
from ctypes import wintypes
from host.desktop.dpi import DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, enable_per_monitor_dpi

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
user32.AreDpiAwarenessContextsEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.AreDpiAwarenessContextsEqual.restype = wintypes.BOOL
user32.SetProcessDPIAware.restype = wintypes.BOOL

enable_per_monitor_dpi()
enable_per_monitor_dpi()
assert user32.AreDpiAwarenessContextsEqual(
    user32.GetThreadDpiAwarenessContext(),
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
)
user32.SetProcessDPIAware()
assert user32.AreDpiAwarenessContextsEqual(
    user32.GetThreadDpiAwarenessContext(),
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
)
"""


FRAME_DPI_CHECK = """
import ctypes
from ctypes import wintypes
from host.desktop.app import MIN_SIZE
from host.desktop.dpi import DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, enable_per_monitor_dpi
from host.desktop.frame import (
    Frame,
    ICON_BIG,
    ICON_SMALL,
    MINMAXINFO,
    WM_DPICHANGED,
    WM_GETMINMAXINFO,
    user32,
)

enable_per_monitor_dpi()
user32.SetProcessDPIAware()

probe = ctypes.WinDLL("user32", use_last_error=True)
probe.GetWindowDpiAwarenessContext.argtypes = [wintypes.HWND]
probe.GetWindowDpiAwarenessContext.restype = ctypes.c_void_p
probe.AreDpiAwarenessContextsEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
probe.AreDpiAwarenessContextsEqual.restype = wintypes.BOOL
probe.GetIconInfo.argtypes = [wintypes.HICON, ctypes.c_void_p]
probe.GetIconInfo.restype = wintypes.BOOL
gdi32 = ctypes.WinDLL("gdi32")
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


def icon_is_live(handle):
    info = ICONINFO()
    ok = bool(probe.GetIconInfo(handle, ctypes.byref(info)))
    if info.hbmMask:
        gdi32.DeleteObject(info.hbmMask)
    if info.hbmColor:
        gdi32.DeleteObject(info.hbmColor)
    return ok


import clr
clr.AddReference("System.Windows.Forms")
clr.AddReference("System.Drawing")
import System.Windows.Forms as WinForms
from System.Drawing import Size


def make_hidden_form(size, locked_min_size, frame_min_size):
    form = WinForms.Form()
    form.Size = Size(*size)
    form.MinimumSize = Size(*locked_min_size)
    form.ShowInTaskbar = False
    form.Opacity = 0.0
    hwnd = form.Handle.ToInt64()
    assert probe.AreDpiAwarenessContextsEqual(
        probe.GetWindowDpiAwarenessContext(hwnd),
        DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    )
    form.MinimumSize = Size(0, 0)
    return form, hwnd, Frame(hwnd, frame_min_size)


def send_dpi_changed(hwnd, dpi, left, top, width, height):
    rect = wintypes.RECT(left, top, left + width, top + height)
    wparam = (dpi << 16) | dpi
    return user32.SendMessageW(hwnd, WM_DPICHANGED, wparam, ctypes.addressof(rect))


def min_track_size(hwnd):
    info = MINMAXINFO()
    user32.SendMessageW(hwnd, WM_GETMINMAXINFO, 0, ctypes.addressof(info))
    return (info.ptMinTrackSize.x, info.ptMinTrackSize.y)


# 1) Scale up 96 -> 192, scale down 192 -> 96 (unclamped by MinimumSize), WM_GETMINMAXINFO scaling, icon cleanup
form, hwnd, frame = make_hidden_form((1000, 650), (MIN_SIZE[0] * 2, MIN_SIZE[1] * 2), MIN_SIZE)
try:
    assert send_dpi_changed(hwnd, 96, 20, 20, 1000, 650) == 0
    assert min_track_size(hwnd) == (960, 600)
    icons_96 = dict(frame._icons)
    assert icons_96[ICON_BIG] and icons_96[ICON_SMALL]
    assert icon_is_live(icons_96[ICON_BIG]) and icon_is_live(icons_96[ICON_SMALL])

    assert send_dpi_changed(hwnd, 144, 20, 20, 1500, 950) == 0
    assert min_track_size(hwnd) == (1440, 900)
    assert not icon_is_live(icons_96[ICON_BIG])
    assert not icon_is_live(icons_96[ICON_SMALL])
    icons_144 = dict(frame._icons)

    assert send_dpi_changed(hwnd, 192, 0, 0, 1920, 1200) == 0
    assert frame._window_size() == (1920, 1200)
    assert min_track_size(hwnd) == (1920, 1200)
    assert not icon_is_live(icons_144[ICON_BIG])
    assert not icon_is_live(icons_144[ICON_SMALL])

    assert send_dpi_changed(hwnd, 96, 20, 20, 1000, 650) == 0
    assert frame._window_size() == (1000, 650)
    assert min_track_size(hwnd) == (960, 600)

    icons_before_destroy = dict(frame._icons)
finally:
    form.Close()
    form.Dispose()
    WinForms.Application.DoEvents()

assert frame._icons == {}
assert not icon_is_live(icons_before_destroy[ICON_BIG])
assert not icon_is_live(icons_before_destroy[ICON_SMALL])

# 2) Maximize at 192 DPI -> WM_DPICHANGED to 96 DPI stays maximized -> Restore scales proportionally
form2, hwnd2, frame2 = make_hidden_form((600, 350), (960, 600), (480, 300))
try:
    assert send_dpi_changed(hwnd2, 192, 40, 40, 1200, 700) == 0
    assert frame2._window_size() == (1200, 700)
    form2.Show()
    WinForms.Application.DoEvents()
    form2.WindowState = WinForms.FormWindowState.Maximized
    WinForms.Application.DoEvents()
    assert frame2.maximized()

    assert send_dpi_changed(hwnd2, 96, 0, 0, 1920, 1080) == 0
    WinForms.Application.DoEvents()
    assert frame2.maximized()
    assert frame2._dpi == 96

    form2.WindowState = WinForms.FormWindowState.Normal
    WinForms.Application.DoEvents()
    assert not frame2.maximized()
    assert frame2._window_size() == (600, 350)

    # Same-DPI maximize -> restore preserves height without WinForms caption growth
    form2.WindowState = WinForms.FormWindowState.Maximized
    WinForms.Application.DoEvents()
    assert frame2.maximized()
    form2.WindowState = WinForms.FormWindowState.Normal
    WinForms.Application.DoEvents()
    assert not frame2.maximized()
    assert frame2._window_size() == (600, 350)
finally:
    form2.Close()
    form2.Dispose()
    WinForms.Application.DoEvents()
"""


def test_enable_per_monitor_dpi_persists_past_legacy_set_process_dpi_aware():
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk")])}
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", DPI_PROCESS_CHECK],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_frame_handles_per_monitor_dpi_changes_without_leaking_icons():
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk")])}
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", FRAME_DPI_CHECK],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def _build_local_wheel(folder: Path, package: str, value: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{package}-1.0-py3-none-any.whl"
    info = f"{package}-1.0.dist-info"
    entries = {
        f"{package}/__init__.py": f"VALUE = {value}\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {package}\nVersion: 1.0\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    entries[f"{info}/RECORD"] = "".join(f"{name},,\n" for name in entries) + f"{info}/RECORD,,\n"
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in entries.items():
            archive.writestr(name, text)
    return path


def _stripped_windows_path(tmp_path: Path) -> str:
    sys_root = Path(os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows")
    entries = [
        str(sys_root / "System32"),
        str(sys_root),
        str(sys_root / "System32" / "Wbem"),
        str(sys_root / "System32" / "WindowsPowerShell" / "v1.0"),
    ]
    bundled_uv = Path(sys.executable).with_name("uv.exe")
    if not bundled_uv.is_file():
        found_uv = shutil.which("uv")
        assert found_uv, "uv executable is required to test wheel environment creation"
        uv_only_dir = tmp_path / "uv-only-bin"
        uv_only_dir.mkdir(exist_ok=True)
        shutil.copy2(found_uv, uv_only_dir / "uv.exe")
        entries.insert(0, str(uv_only_dir))
    return os.pathsep.join(entries)


def test_desktop_packaged_install_lifecycle_without_node_modules_or_global_path(tmp_path):
    """Issue #19 regression gate: under --desktop (stdin=PIPE, stop_on_stdin_close=True), without web/node_modules
    and with global PATH stripped:
    1) official module reload succeeds without hanging or needing web/node_modules;
    2) official module disable returns permission_denied;
    3) generate_contract + install + reload of a no-contract third-party module with a local wheel succeeds;
    4) closing stdin stops the Host with exit code 0."""
    from host.desktop.bridge import Bridge, BridgeError

    platform_root = tmp_path / "packaged_app"
    gen_dst = platform_root / "scripts" / "contracts" / "generate.py"
    gen_dst.parent.mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "contracts" / "generate.py", gen_dst)
    assert not (platform_root / "web" / "node_modules").exists()

    official_root = prepare(platform_root / "modules", ("echo",))
    data_dir = tmp_path / "data"
    port = free_port()

    clean_path = _stripped_windows_path(tmp_path)
    assert shutil.which("node", path=clean_path) is None

    whl = _build_local_wheel(tmp_path / "wheels", "talyx_desktop_whl", 77)

    def _make_no_contract_module(target: Path, mod_id: str) -> Path:
        (target / "backend").mkdir(parents=True)
        (target / "talyx.module.json").write_text(
            json.dumps(
                {
                    "manifestVersion": 5,
                    "id": mod_id,
                    "name": f"Desktop {mod_id}",
                    "version": "0.1.0",
                    "description": "Offline desktop lifecycle test module",
                    "entries": {"backend": "backend.entry"},
                    "python": {"requirements": [str(whl)]},
                }
            ),
            encoding="utf-8",
        )
        (target / "__init__.py").write_text("", encoding="utf-8")
        (target / "backend" / "__init__.py").write_text("", encoding="utf-8")
        (target / "backend" / "entry.py").write_text(
            "import os\n"
            "import talyx_desktop_whl\n"
            "from talyx_sdk.declare import Model, Module\n"
            f"module = Module({mod_id!r})\n"
            "class Empty(Model):\n"
            "    pass\n"
            '@module.action(effects=["read"], examples=[{}])\n'
            "async def info(input: Empty, call) -> dict:\n"
            '    """Return wheel value and PID."""\n'
            '    return {"value": talyx_desktop_whl.VALUE, "pid": os.getpid()}\n',
            encoding="utf-8",
        )
        assert not (target / "public" / "contract.json").exists()
        return target

    gen_dir = _make_no_contract_module(tmp_path / "repo-gen-src", "desk_gen")
    ext_dir = _make_no_contract_module(tmp_path / "ext_src" / "desk_ext", "desk_ext")

    env = {
        **os.environ,
        "PATH": clean_path,
        "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk"), str(official_root)]),
    }
    env.pop("TALYX_RELEASE_LAUNCHER", None)
    host = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-c",
            HOST_PACKAGED,
            str(platform_root),
            str(official_root),
            str(data_dir),
            str(port),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        cwd=platform_root,
        text=True,
        encoding="utf8",
    )

    def _wait_ready(bridge: Bridge, module_id: str, timeout: float = 90.0) -> dict:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            listed = bridge.call("platform.modules.list")
            entry = next((m for m in listed if m["id"] == module_id), None)
            last = entry
            if entry is not None:
                if entry["state"] == "ready":
                    return entry
                assert entry["state"] != "failed", f"{module_id} failed: {entry.get('problem')}"
            time.sleep(0.1)
        raise AssertionError(f"{module_id} did not become ready: {last}")

    ready_event = threading.Event()
    output_lines: list[str] = []

    def _drain_stdout() -> None:
        assert host.stdout is not None
        try:
            for line in host.stdout:
                output_lines.append(line)
                if line.startswith("TALYX UI: "):
                    ready_event.set()
        finally:
            ready_event.set()

    drain_thread = threading.Thread(target=_drain_stdout, name="test-desktop-stdout", daemon=True)
    drain_thread.start()

    try:
        assert ready_event.wait(timeout=60), f"The Host did not start in time:\n{''.join(output_lines[-40:])}"
        if not any(line.startswith("TALYX UI: ") for line in output_lines):
            raise AssertionError(f"The Host did not start (exit {host.wait(timeout=10)}):\n{''.join(output_lines[-40:])}")
        bridge = Bridge(f"ws://127.0.0.1:{port}/ws/bridge", data_dir)
        try:
            # 1. Official module reload succeeds without web/node_modules and without stdin deadlock
            echo_before = _wait_ready(bridge, "echo", timeout=30.0)
            bridge.call("platform.modules.reload", {"id": "echo"}, timeout=60)
            echo_after = _wait_ready(bridge, "echo", timeout=30.0)
            assert echo_after["pid"] and echo_after["pid"] != echo_before["pid"]

            # 2. Official module disable returns permission_denied
            with pytest.raises(BridgeError) as denied:
                bridge.call("platform.modules.disable", {"id": "echo"}, timeout=30)
            assert denied.value.code == "permission_denied"
            echo_still = _wait_ready(bridge, "echo", timeout=10.0)
            assert echo_still["enabled"] is True

            # 3. generate_contract + install + reload of no-contract third-party module with local wheel
            generated = bridge.call("platform.modules.generate_contract", {"path": str(gen_dir)}, timeout=120)
            assert generated["moduleId"] == "desk_gen" and generated["actions"] == 1
            assert (gen_dir / "public" / "contract.json").is_file()

            bridge.call("platform.modules.install", {"path": str(ext_dir), "sourceKind": "local"}, timeout=120)
            ext_before = _wait_ready(bridge, "desk_ext", timeout=90.0)
            info_1 = bridge.call("desk_ext.info", {}, timeout=30)
            assert info_1["value"] == 77 and info_1["pid"] == ext_before["pid"]

            bridge.call("platform.modules.reload", {"id": "desk_ext"}, timeout=120)
            ext_after = _wait_ready(bridge, "desk_ext", timeout=90.0)
            assert ext_after["pid"] and ext_after["pid"] != ext_before["pid"]
            info_2 = bridge.call("desk_ext.info", {}, timeout=30)
            assert info_2["value"] == 77 and info_2["pid"] == ext_after["pid"]
        finally:
            bridge.close()
        # 4. Closing stdin exits cleanly with code 0
        assert host.stdin is not None
        host.stdin.close()
        assert host.wait(timeout=60) == 0
    finally:
        if host.poll() is None:
            host.kill()
            host.wait(timeout=10)
        drain_thread.join(timeout=5)
        if host.stdout is not None:
            host.stdout.close()
