"""The desktop Host contract: ``python -m host --desktop`` communicates over ``/ws/bridge`` and exits cleanly when
its standard input closes, and the Electron desktop shell assets are present and valid."""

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
from websockets.sync.client import connect

from tests.platform.harness import REPO, free_port, prepare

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


class _BridgeError(RuntimeError):
    def __init__(self, err: dict):
        super().__init__(err.get("message") or err.get("code"))
        self.code = err.get("code")


class _DesktopTestBridge:
    """Minimal authenticated `/ws/bridge` client mimicking the Electron main process for Host integration tests."""

    def __init__(self, url: str, data_root: Path):
        instance = json.loads((data_root / "host" / "instance.json").read_bytes())
        self._cm = connect(
            url,
            additional_headers={"Authorization": f"Bearer {instance['desktopToken']}"},
            proxy=None,
            max_size=None,
            compression=None,
        )
        self.sock = self._cm.__enter__()
        welcome = json.loads(self.sock.recv(timeout=30).partition(b"\n")[0])
        assert welcome.get("t") == "welcome", welcome
        self._send({"t": "desktop_hello", "capabilities": ["toast", "capture", "activate"]})
        self._next_id = 1

    def _send(self, envelope: dict, body=None) -> None:
        raw = json.dumps(envelope).encode("utf-8") + b"\n"
        if body is not None:
            raw += json.dumps(body).encode("utf-8")
        self.sock.send(raw)

    def call(self, capability: str, value: dict | None = None, timeout: float = 60.0):
        req_id = f"t{self._next_id}"
        self._next_id += 1
        self._send({"t": "call", "id": req_id, "cap": capability}, {} if value is None else value)
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.05, deadline - time.monotonic())
            raw = self.sock.recv(timeout=remaining)
            head, _, body = raw.partition(b"\n")
            envelope = json.loads(head)
            if envelope.get("id") != req_id:
                continue
            if envelope.get("t") == "error":
                raise _BridgeError(envelope["err"])
            if envelope.get("t") == "result":
                return json.loads(body) if body else None

    def close(self) -> None:
        self._cm.__exit__(None, None, None)


def test_desktop_assets_and_manifest_exist():
    assets = REPO / "desktop" / "assets"
    assert (assets / "talyx.ico").is_file()
    assert (assets / "talyx.icns").is_file()
    assert (assets / "tray-template.png").is_file()
    assert (assets / "tray-template@2x.png").is_file()
    assert (assets / "talyx.icns").read_bytes()[:4] == b"icns"
    pkg = json.loads((REPO / "desktop" / "package.json").read_text(encoding="utf-8"))
    assert pkg["main"] == "dist/main.cjs"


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


def test_quitting_lists_what_stops_then_stops_the_host(tmp_path):
    root = prepare(tmp_path / "modules", ("echo",))
    port = free_port()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk"), str(root)])}
    host = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", HOST, str(root), str(tmp_path / "data"),
                             str(port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env=env, cwd=REPO, text=True, encoding="utf8")
    try:
        assert host.stdout is not None
        for line in host.stdout:
            if line.startswith("TALYX UI: "):
                break
        else:
            raise AssertionError(f"The Host did not start: exit code {host.wait()}")
        bridge = _DesktopTestBridge(f"ws://127.0.0.1:{port}/ws/bridge", tmp_path / "data")
        try:
            deadline = time.monotonic() + 30
            while bridge.call("platform.modules.list")[0]["state"] != "ready":
                assert time.monotonic() < deadline, "echo did not start"
                time.sleep(0.1)
            opened = bridge.call("platform.workspace.open", {"name": "One"})
            workspaces = bridge.call("platform.workspace.list_open")
            assert [item["workspaceId"] for item in workspaces] == [opened["workspaceId"]]
            activities = bridge.call("platform.activity.list", {"workspaceId": opened["workspaceId"]})
            assert activities["activities"] == []
        finally:
            bridge.close()
        assert host.stdin is not None
        host.stdin.close()
        assert host.wait(timeout=60) == 0
    finally:
        if host.poll() is None:
            host.kill()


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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows stripped PATH packaged lifecycle check")
def test_desktop_packaged_install_lifecycle_without_node_modules_or_global_path(tmp_path):
    """Issue #19 regression gate: under --desktop (stdin=PIPE, stop_on_stdin_close=True), without web/node_modules
    and with global PATH stripped:
    1) official module reload succeeds without hanging or needing web/node_modules;
    2) official module disable returns permission_denied;
    3) generate_contract + install + reload of a no-contract third-party module with a local wheel succeeds;
    4) closing stdin stops the Host with exit code 0."""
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
        "TALYX_PACKAGED_INSTALL": "1",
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

    def _wait_ready(bridge: _DesktopTestBridge, module_id: str, timeout: float = 90.0) -> dict:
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
        bridge = _DesktopTestBridge(f"ws://127.0.0.1:{port}/ws/bridge", data_dir)
        try:
            echo_before = _wait_ready(bridge, "echo", timeout=30.0)
            bridge.call("platform.modules.reload", {"id": "echo"}, timeout=60)
            echo_after = _wait_ready(bridge, "echo", timeout=30.0)
            assert echo_after["pid"] and echo_after["pid"] != echo_before["pid"]

            with pytest.raises(_BridgeError) as denied:
                bridge.call("platform.modules.disable", {"id": "echo"}, timeout=30)
            assert denied.value.code == "permission_denied"
            echo_still = _wait_ready(bridge, "echo", timeout=10.0)
            assert echo_still["enabled"] is True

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
