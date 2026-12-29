"""Platform foundation tests: Windows atomic writes, IPC/Job races, security boundaries,
network/queue resilience, static web/dist serving, vocabulary schemas, and installer behavior."""

from __future__ import annotations

import asyncio
import gc
import itertools
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient
from talyx_sdk import ContractError, atomic, memory, network, rest_queue, ws_limits
from talyx_sdk.jobs import Job, spawn
from talyx_sdk.process import Activity, ModuleProcess

from host.ai import _is_local_host_header, _is_local_origin_header, summary_paths
from host.app import Host, HostConfig, PlatformEndpoint
from host.catalog import Catalog
from host.notifications import Toasts
from host.platform import declarations as platform_decl
from host.secrets import MemorySecrets
from host.server import create_app
from vocabulary.instruments import (
    AUXILIARY_CAPABILITIES,
    MarketInstrument,
    MarketSeries,
    default_session_scope,
)
from vocabulary.python.types import BarColumns
from vocabulary.trading_day import trading_day_iso

REPO = Path(__file__).resolve().parents[3]


def test_windows_atomic_replace_under_50_concurrent_readers(tmp_path):
    """50 consecutive atomic replacements under concurrent reader handles must never raise PermissionError."""
    target = tmp_path / "state.json"
    atomic.write_json_atomic(target, {"step": -1})
    stop = threading.Event()
    errors: list[BaseException] = []
    reads = 0

    def reader():
        nonlocal reads
        while not stop.is_set():
            try:
                text = atomic.read_text_shared(target)
                data = json.loads(text)
                assert isinstance(data.get("step"), int)
                reads += 1
            except FileNotFoundError:
                pass
            except BaseException as exc:
                errors.append(exc)
                return

    threads = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        for step in range(50):
            atomic.write_json_atomic(target, {"step": step, "payload": "x" * 256})
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    assert not errors, f"Concurrent reader errors: {errors}"
    assert json.loads(atomic.read_text_shared(target))["step"] == 49
    assert reads > 0


def test_windows_atomic_replace_exact_filenames_across_all_alignments(tmp_path):
    """FileRenameInfoEx must NUL-terminate FileName for every path length mod 4."""
    seen_mods: set[int] = set()
    for extra in range(16):
        sub = tmp_path / f"dir_{extra}"
        sub.mkdir()
        name = f"h{'a' * extra}.parquet"
        target = sub / name
        seen_mods.add(len(str(target.resolve())) % 4)
        atomic.write_atomic(target, f"v1-{extra}".encode())
        assert [p.name for p in sub.iterdir()] == [name]
        atomic.write_atomic(target, f"v2-{extra}".encode())
        assert [p.name for p in sub.iterdir()] == [name]
        assert atomic.read_bytes_shared(target) == f"v2-{extra}".encode()
    assert seen_mods == {0, 1, 2, 3}


@pytest.mark.slow
def test_late_activity_progress_and_job_exit_wait():
    """Late activity_progress after finish is a safe no-op, and _done waits for Job children."""

    async def scenario():
        sent: list[dict] = []

        def fake_send(envelope: dict, body=b""):
            sent.append(envelope)

        process = ModuleProcess.__new__(ModuleProcess)
        process.send = fake_send
        process.activities = {}
        process.ids = itertools.count(1)

        activity = Activity(process, "act-1", "ws-1", "test")
        process.activities[activity.id] = activity
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.35)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        job = Job(child)
        activity.add_job(job)

        done_task = asyncio.create_task(asyncio.sleep(0))
        await done_task
        activity._done(done_task)
        await asyncio.sleep(0.05)
        assert not activity.finished, "Activity must wait for Win32 Job child process to exit before finishing"

        deadline = time.monotonic() + 5.0
        while not activity.finished and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert activity.finished
        assert child.poll() is not None
        assert any(msg.get("t") == "activity_end" and msg.get("activity") == activity.id for msg in sent)

        before = len(sent)
        activity.progress("late update")
        assert len(sent) == before

    asyncio.run(scenario())


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes

    handle = ctypes.windll.kernel32.OpenProcess(0x1000 | 0x00100000, False, pid)
    if not handle:
        return False
    try:
        return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x102
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _kill_pid(pid: int) -> None:
    if not _pid_alive(pid):
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, 9)


@pytest.mark.slow
def test_spawn_detached_survives_parent_and_host_jobs_without_pipe_hang(tmp_path):
    """spawn_detached breaks out of breakaway-enabled outer Jobs, closes inherited FDs so stdout reads
    never hang, survives outer Job termination, while regular jobs.spawn() children die with their Job."""
    detached_pid_file = tmp_path / "detached.pid"
    worker_pid_file = tmp_path / "worker.pid"

    child_code = f"""
import asyncio, pathlib, sys
from talyx_sdk.jobs import spawn, spawn_detached

async def run():
    det = spawn_detached([sys.executable, "-c", "import time; time.sleep(60)"])
    pathlib.Path({str(detached_pid_file)!r}).write_text(str(det.pid), encoding="utf-8")

    worker_proc, _worker_job = await spawn([sys.executable, "-c", "import time; time.sleep(60)"])
    pathlib.Path({str(worker_pid_file)!r}).write_text(str(worker_proc.pid), encoding="utf-8")

    print("READY", flush=True)
    await asyncio.sleep(60)

asyncio.run(run())
"""

    async def scenario():
        outer_job = None
        sup_job = None
        detached_pid = None
        worker_pid = None
        try:
            outer_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            outer_job = Job(outer_proc, allow_breakaway=True)

            sup_proc, sup_job = await spawn(
                [sys.executable, "-c", child_code],
                allow_breakaway=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            line = (await asyncio.wait_for(sup_proc.stdout.readline(), timeout=15)).decode().strip()
            assert line == "READY"
            detached_pid = int(detached_pid_file.read_text(encoding="utf-8"))
            worker_pid = int(worker_pid_file.read_text(encoding="utf-8"))
            assert _pid_alive(detached_pid)
            assert _pid_alive(worker_pid)

            sup_job.terminate()
            rest = await asyncio.wait_for(sup_proc.stdout.read(), timeout=5.0)
            assert rest == b""
            await asyncio.sleep(0.2)
            assert not _pid_alive(worker_pid), "Regular jobs.spawn() worker must terminate with module Job"
            assert _pid_alive(detached_pid), "Detached process must survive module Job termination"

            outer_job.terminate()
            await asyncio.sleep(0.2)
            assert _pid_alive(detached_pid), "Detached process must survive outer Desktop Job close"
        finally:
            if sup_job is not None:
                sup_job.terminate()
            if outer_job is not None:
                outer_job.terminate()
            if detached_pid is not None:
                _kill_pid(detached_pid)
            if worker_pid is not None:
                _kill_pid(worker_pid)

    asyncio.run(scenario())


@pytest.mark.slow
def test_platform_endpoint_effects_on_output_error_and_cancel(tmp_path):
    """Host PlatformEndpoint._call sets effects='may_have_occurred' after handler ran."""

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=tmp_path / "modules",
                port=8011,
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
        answers: list[dict] = []
        host.router.answer = lambda _ep, env, _body=b"": answers.append(env)
        endpoint = PlatformEndpoint(host)
        started = asyncio.Event()

        async def bad_output_handler(_val, _call):
            return {"n": "not-an-int"}

        async def slow_handler(_val, _call):
            started.set()
            await asyncio.sleep(10)
            return {}

        platform_decl.module.actions["__test_bad_output"] = SimpleNamespace(
            input=dict, output=dict[str, int], handler=bad_output_handler, task=False
        )
        platform_decl.module.actions["__test_cancel_me"] = SimpleNamespace(
            input=dict, output=dict, handler=slow_handler, task=False
        )
        try:
            await endpoint._call(
                {"id": "c1", "cap": "platform.__test_bad_output", "from": {"origin": "user", "module": None}},
                b"{}",
            )
            assert answers[-1]["t"] == "error"
            assert answers[-1]["err"]["code"] == "invalid_output"
            assert answers[-1]["err"]["effects"] == "may_have_occurred"

            task = asyncio.create_task(
                endpoint._call(
                    {"id": "c2", "cap": "platform.__test_cancel_me", "from": {"origin": "user", "module": None}},
                    b"{}",
                )
            )
            await started.wait()
            task.cancel()
            await task
            assert answers[-1]["t"] == "error"
            assert answers[-1]["err"]["code"] == "cancelled"
            assert answers[-1]["err"]["effects"] == "may_have_occurred"
        finally:
            platform_decl.module.actions.pop("__test_bad_output", None)
            platform_decl.module.actions.pop("__test_cancel_me", None)

    asyncio.run(scenario())


def test_toasts_10_concurrent_calls_zero_unique_constraint_errors():
    """10 concurrent Toasts.show calls serialize cleanly and retry transient SQLITE_CONSTRAINT_UNIQUE."""

    class FakeToaster:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.calls = 0
            self.flaky_remaining = 3

        def show_toast(self, toast):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(0.01)
                self.calls += 1
                if self.flaky_remaining > 0:
                    self.flaky_remaining -= 1
                    err = OSError("SQLITE_CONSTRAINT_UNIQUE")
                    err.winerror = -2018572269
                    raise err
            finally:
                self.active -= 1

    class FakeToast:
        def __init__(self):
            self.text_fields = []
            self.on_activated = None

    async def scenario():
        fake = FakeToaster()
        toasts = Toasts()
        toasts.kind = FakeToast
        toasts.toaster = fake
        await asyncio.gather(*(toasts.show(f"Title {i}", f"Body {i}") for i in range(10)))
        assert fake.max_active == 1
        assert fake.calls == 13

    asyncio.run(scenario())


@pytest.mark.slow
def test_mcp_origin_host_guard_and_static_web_dist_and_module_file_restriction(tmp_path):
    """MCP rejects cross-site Origin/Host; module_file blocks .py; Host serves web/dist."""
    web_dist = tmp_path / "web_dist"
    (web_dist / "assets").mkdir(parents=True)
    (web_dist / "entries").mkdir(parents=True)
    (web_dist / "index.html").write_text("<!doctype html><div id='root'>DIST-OK</div>", encoding="utf-8")
    (web_dist / "entries" / "demo.js").write_text("export const ok = 1;\n", encoding="utf-8")

    mod_dir = tmp_path / "modules" / "demo"
    (mod_dir / "backend").mkdir(parents=True)
    (mod_dir / "frontend").mkdir(parents=True)
    (mod_dir / "backend" / "secret.py").write_text("SECRET = 'nope'\n", encoding="utf-8")
    (mod_dir / "frontend" / "app.js").write_text("export function activate() {}\n", encoding="utf-8")
    (mod_dir / "talyx.module.json").write_text(
        json.dumps(
            {
                "manifestVersion": 5,
                "id": "demo",
                "name": "Demo",
                "version": "1.0.0",
                "entries": {"frontend": "frontend/app.js"},
            }
        ),
        encoding="utf-8",
    )
    (mod_dir / "public").mkdir(parents=True)
    (mod_dir / "public" / "contract.json").write_text(
        json.dumps(
            {
                "contractVersion": "1",
                "module": "demo",
                "actions": {},
                "streams": {},
                "events": {},
                "extensionPoints": {},
                "settings": {},
                "$defs": {},
            }
        ),
        encoding="utf-8",
    )

    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            port=8011,
            ui_url="http://127.0.0.1:8011/",
            secrets_store=MemorySecrets(),
            web_dist=web_dist,
            only=set(),
        )
    )
    app = create_app(host)
    with TestClient(app, base_url="http://127.0.0.1:8011") as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200 and "DIST-OK" in root_resp.text
        entry_resp = client.get("/entries/demo.js")
        assert entry_resp.status_code == 200 and "javascript" in entry_resp.headers["content-type"]
        spa_resp = client.get("/design-system")
        assert spa_resp.status_code == 200 and "DIST-OK" in spa_resp.text
        assert client.get("/api/nonexistent").status_code == 404
        mod_resp = client.get("/m/nonexistent/foo")
        assert mod_resp.status_code in (400, 403, 404, 503) and "DIST-OK" not in mod_resp.text

        assert client.get("/api/modules/demo/files/v1/frontend/app.js").status_code == 200
        assert client.get("/api/modules/demo/files/v1/backend/secret.py").status_code in (403, 404)
        assert client.get("/api/modules/demo/files/v1/talyx.module.json").status_code in (403, 404)

        bad_origin = client.post(
            "/mcp/workspaces/ws-1",
            headers={"Origin": "https://evil.example", "Host": "127.0.0.1:8011"},
            json={},
        )
        assert bad_origin.status_code == 403
        bad_host = client.post(
            "/mcp/workspaces/ws-1",
            headers={"Host": "evil.example:8011"},
            json={},
        )
        assert bad_host.status_code == 403
        assert _is_local_origin_header("http://127.0.0.1:8011")
        assert _is_local_origin_header("http://localhost:5174")
        assert not _is_local_origin_header("https://evil.example")
        assert _is_local_host_header("127.0.0.1:8011")
        assert not _is_local_host_header("evil.example:8011")


@pytest.mark.slow
def test_mcp_http_guard_rejects_empty_host_userinfo_and_cross_site_fetch(tmp_path):
    """MCP rejects empty Host, userinfo Host bypasses, and cross-site Sec-Fetch-Site."""
    from host.ai import MCP

    assert _is_local_host_header("") is False
    assert _is_local_host_header("evil@127.0.0.1:8011") is False
    assert _is_local_host_header("127.0.0.1/evil") is False

    host = Host(
        HostConfig(
            official_root=tmp_path / "modules",
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=MemorySecrets(),
            only=set(),
        )
    )
    mcp = MCP(host.ai)

    async def call_asgi(headers: list[tuple[bytes, bytes]]) -> int:
        status_holder: list[int] = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                status_holder.append(int(msg["status"]))

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/mcp/workspaces/missing-ws",
            "path_params": {"workspace_id": "missing-ws"},
            "client": ("127.0.0.1", 55555),
            "headers": headers,
        }
        await mcp(scope, receive, send)
        return status_holder[0]

    async def run():
        assert await call_asgi([]) == 403
        assert await call_asgi([(b"host", b"evil@127.0.0.1:8011")]) == 403
        assert await call_asgi([(b"host", b"127.0.0.1:8011"), (b"sec-fetch-site", b"cross-site")]) == 403
        assert await call_asgi([(b"host", b"127.0.0.1:8011"), (b"sec-fetch-site", b"same-origin")]) == 404

    asyncio.run(run())


@pytest.mark.slow
def test_settings_write_authorization_and_dependency_cycle_check(tmp_path):
    """Settings write guard and module dependency/cycle validation."""
    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            port=8011,
            secrets_store=MemorySecrets(),
            only=set(),
        )
    )
    host.authorize_settings_write({"origin": "user", "module": None, "workspaceId": None}, "platform", "global")
    with pytest.raises(ContractError) as exc_ai:
        host.authorize_settings_write({"origin": "ai", "module": None, "workspaceId": "ws-1"}, "platform", "global")
    assert exc_ai.value.code == "permission_denied"
    with pytest.raises(ContractError) as exc_mod:
        host.authorize_settings_write({"origin": "module", "module": "chart", "workspaceId": "ws-1"}, "platform", "global")
    assert exc_mod.value.code == "permission_denied"
    with pytest.raises(ContractError) as exc_ws:
        host.authorize_settings_write({"origin": "ai", "module": None, "workspaceId": "ws-1"}, "chart", "ws-2")
    assert exc_ws.value.code == "permission_denied"
    host.authorize_settings_write({"origin": "ai", "module": None, "workspaceId": "ws-1"}, "chart", "ws-1")

    catalog = Catalog(tmp_path / "modules", tmp_path / "installed", tmp_path / "state.json", tmp_path / "envs")
    for mod_id, req in (("alpha", {"beta": {}}), ("beta", {"alpha": {}})):
        d = tmp_path / "modules" / mod_id
        (d / "public").mkdir(parents=True)
        (d / "talyx.module.json").write_text(
            json.dumps({"manifestVersion": 5, "id": mod_id, "name": mod_id, "version": "1.0.0", "entries": {}, "requires": req}),
            encoding="utf-8",
        )
        (d / "public" / "contract.json").write_text(
            json.dumps(
                {
                    "contractVersion": "1",
                    "module": mod_id,
                    "actions": {},
                    "streams": {},
                    "events": {},
                    "extensionPoints": {},
                    "settings": {},
                    "$defs": {},
                }
            ),
            encoding="utf-8",
        )
    for mod_id in ("alpha", "beta"):
        catalog.modules[mod_id] = catalog.load(tmp_path / "modules" / mod_id, "official")
    with pytest.raises(ContractError) as cycle_exc:
        catalog.check_dependencies("alpha", {"beta": {}})
    assert cycle_exc.value.code == "conflict" and "circular" in str(cycle_exc.value).lower()


def test_network_ssrf_and_windows_bypass_and_ws_limits_remote_close(monkeypatch):
    """Block 198.18.0.0/15, fix [::1] bypass, and release WS slot on remote close."""
    assert not network.is_public_ip("198.18.0.1")
    assert not network.is_public_ip("198.19.255.254")
    assert not network.is_public_ip("127.0.0.1")
    assert not network.is_public_ip("10.0.0.5")
    assert not network.is_public_ip("169.254.169.254")
    assert not network.is_public_ip("::1")
    assert network.is_public_ip("8.8.8.8")
    assert network.is_public_ip("2606:4700:4700::1111")

    assert network._windows_bypass(urlsplit("http://[::1]:8000/"), "<local>")
    assert network._windows_bypass(urlsplit("http://127.0.0.2:8000/"), "127.0.0.1")
    assert network._windows_bypass(urlsplit("http://10.2.3.4/"), "10.0.0.0/8")

    async def ws_scenario():
        finished_tickets: list[object] = []
        fake_ticket = object()

        async def fake_acquire(_profile):
            return fake_ticket

        monkeypatch.setattr(ws_limits, "_profiles", lambda api, url, connection=None: [SimpleNamespace(scope="ws")])
        monkeypatch.setattr(rest_queue, "acquire", fake_acquire)
        monkeypatch.setattr(rest_queue, "owner", lambda: SimpleNamespace(finished=lambda t: finished_tickets.append(t)))

        released = False

        class FakeClient:
            url = "wss://example.com/ws"

            async def connect(self, _session, _delay=0):
                return self

            async def close(self):
                pass

            async def send(self, _msg):
                pass

            def on_close(self):
                nonlocal released
                released = True

        client = FakeClient()
        ws_limits.guard_client(client, "example")
        await client.connect(None)
        assert finished_tickets == []
        client.on_close()
        assert released
        assert finished_tickets == [fake_ticket]

    asyncio.run(ws_scenario())


def test_rest_queue_sqlite_error_resilience_dead_pid_and_zero_window(tmp_path, monkeypatch):
    """RequestQueue survives transient sqlite3.Error, prunes dead PIDs, and avoids window==0 spin."""
    db_file = tmp_path / "request-domains.sqlite"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS users (domain TEXT NOT NULL, process TEXT NOT NULL, seen REAL NOT NULL, PRIMARY KEY(domain, process))"
        )
        conn.execute("INSERT OR REPLACE INTO users VALUES (?, ?, ?)", ("demo", "99999999", time.time()))
        conn.commit()
    share = rest_queue.process_share(tmp_path, "demo", "live-worker")
    assert share == 1.0

    profile = SimpleNamespace(api="demo", scope="demo", url="https://example.com", capacity=1.0, window=0.0, cost=1.0)
    domain = rest_queue.Domain(capacity=1.0, window=0.0, share=0.25)
    assert domain.delay(profile, priority=0, now=10.0) == 0.0

    monkeypatch.setenv("TALYX_SHARED_DIR", str(tmp_path))
    flaky = {"left": 1}
    orig_share = rest_queue.process_share

    def sometimes_locked(folder, dom, proc):
        if flaky["left"] > 0:
            flaky["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return orig_share(folder, dom, proc)

    monkeypatch.setattr(rest_queue, "process_share", sometimes_locked)
    queue = rest_queue.RequestQueue()
    try:
        req_profile = SimpleNamespace(
            api="demo", scope="demo", url="https://example.com", capacity=10.0, window=1.0, cost=1.0, feedback=False
        )
        ticket = queue.submit(req_profile, priority=0).result(timeout=5)
        assert ticket.profile is req_profile
        assert queue.thread.is_alive()
    finally:
        queue.close()


def test_memory_settle_does_not_freeze_or_disable_gc():
    """memory.settle must not freeze GC or raise thresholds."""
    before = gc.get_threshold()
    task = memory.settle(lambda: False)
    assert task is None
    assert gc.get_threshold() == before
    assert gc.get_freeze_count() == 0


def test_ai_summary_paths_handles_additional_properties_and_non_dict():
    """summary_paths traverses additionalProperties and prefixItems safely."""
    summary_leaf = {"type": "object", "x-talyx-vocabulary": "https://talyx.local/vocab/v2#/$defs/Summary"}
    schema = {
        "type": "object",
        "properties": {
            "direct": summary_leaf,
            "bad": True,
            "mapping": {"type": "object", "additionalProperties": summary_leaf},
            "tuple": {"type": "array", "prefixItems": [summary_leaf]},
        },
    }
    paths = list(summary_paths(schema, {}))
    assert ("direct",) in paths
    assert ("mapping", "*") in paths
    assert ("tuple", "*") in paths


def test_fork_ports_leave_both_upstream_listeners_free():
    import installer.launch as launcher

    contract = Path(launcher.__file__).resolve().parents[1] / "host/public/contract.json"
    webhook = json.loads(contract.read_text(encoding="utf8"))["settings"]["signalWebhookPort"]["default"]
    assert (launcher.DEFAULT_BACKEND_PORT, webhook) == (8753, 8754)
    assert len({8751, 8752, launcher.DEFAULT_BACKEND_PORT, webhook}) == 4


def test_installer_dependencies_dynamic_port_and_upgrade_wait(tmp_path):
    """Installer excludes web/node_modules, picks a free backend port, and waits for install_dir processes."""
    import installer.build as inst_build
    import installer.launch as inst_launch
    from host.desktop import install as desktop_install

    assert "web/node_modules" not in inst_build.DEPENDENCIES

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = occupied.getsockname()[1]
        picked = inst_launch.pick_backend_port(preferred=busy_port)
        assert picked != busy_port and picked > 0

    ps = desktop_install.script(
        12345,
        tmp_path / "TALYX-Setup-x64.exe",
        "0.2.26",
        tmp_path / "install.json",
        [str(tmp_path / "app/.venv/Scripts/pythonw.exe"), "-B", str(tmp_path / "app/launch.py")],
        str(tmp_path / "app"),
        install_dir=tmp_path / "app",
    )
    assert "Get-CimInstance Win32_Process" in ps
    assert "$installPrefix" in ps


def test_public_proxy_ssrf_pins_validated_ip_for_socks5_and_http(monkeypatch):
    """SystemConnector(public_only=True) pins resolved public IP across SOCKS5 and HTTP proxies."""
    import aiohttp
    from yarl import URL

    async def run():
        connector = network.SystemConnector(public_only=True)
        try:

            async def fake_resolve(host, port, family=0):
                if host == "private.example":
                    return [{"host": "10.0.0.5", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]
                return [{"host": "93.184.216.34", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

            monkeypatch.setattr(connector._resolver, "resolve", fake_resolve)

            socks_calls: list[tuple] = []
            wrap_calls: list[tuple] = []

            class FakeProxy:
                def __init__(self, rdns: bool):
                    self.rdns = rdns

                async def connect(self, dest_host, dest_port, timeout=None):
                    socks_calls.append((dest_host, dest_port, self.rdns))
                    return object()

            import python_socks.async_.asyncio as psa

            monkeypatch.setattr(psa.Proxy, "from_url", staticmethod(lambda _url, rdns=True: FakeProxy(rdns)))

            async def fake_wrap(_factory, *, req, timeout, sock, ssl, server_hostname=None):
                wrap_calls.append((server_hostname, req.host))
                return "wrapped-transport", "wrapped-proto"

            monkeypatch.setattr(connector, "_wrap_existing_connection", fake_wrap)
            req = SimpleNamespace(
                proxy=URL("socks5://127.0.0.1:1080"),
                url=URL("https://example.com/data"),
                host="example.com",
                port=443,
                server_hostname=None,
                headers={},
                ssl=True,
                is_ssl=lambda: True,
            )
            res = await connector._create_proxy_connection(req, [], SimpleNamespace(sock_connect=5.0))
            assert res == ("wrapped-transport", "wrapped-proto")
            assert socks_calls == [("93.184.216.34", 443, False)]
            assert wrap_calls == [("example.com", "example.com")]

            seen_http: list[tuple] = []

            async def fake_super_proxy(self, request, traces, timeout):
                seen_http.append((request.url.host, request.headers.get("Host"), request.server_hostname))
                return "http-transport", "http-proto"

            monkeypatch.setattr(aiohttp.TCPConnector, "_create_proxy_connection", fake_super_proxy)
            http_req = SimpleNamespace(
                proxy=URL("http://127.0.0.1:8080"),
                url=URL("https://example.com/api"),
                host="example.com",
                port=443,
                server_hostname=None,
                headers={},
                ssl=True,
                is_ssl=lambda: True,
            )
            await connector._create_proxy_connection(http_req, [], SimpleNamespace(sock_connect=5.0))
            assert seen_http == [("93.184.216.34", "example.com", "example.com")]
            assert http_req.url.host == "example.com"

            bad_req = SimpleNamespace(
                proxy=URL("http://127.0.0.1:8080"),
                url=URL("https://private.example/secret"),
                host="private.example",
                port=443,
                server_hostname=None,
                headers={},
                ssl=True,
                is_ssl=lambda: True,
            )
            with pytest.raises(network.NetworkConfigurationError):
                await connector._create_proxy_connection(bad_req, [], SimpleNamespace(sock_connect=5.0))
        finally:
            await connector.close()

    asyncio.run(run())


def test_activity_stop_waits_for_job_ended_and_same_tick_task_cancel_no_leak():
    """Activity.stop never finishes/closes before job.ended(); same-tick task cancel sends task_end."""

    async def run():
        fake_job_obj = Job.__new__(Job)
        fake_job_obj.process = SimpleNamespace(pid=0, returncode=0, poll=lambda: 0)
        fake_job_obj.handle = None
        fake_job_obj._still_ending = lambda: True  # type: ignore[method-assign]
        assert fake_job_obj.alive() is True

        job_gate = asyncio.Event()
        events: list[str] = []

        class SlowJob:
            def __init__(self):
                self.closed = False

            def alive(self):
                return not job_gate.is_set()

            async def ended(self):
                await job_gate.wait()
                events.append("job_ended")

            def terminate(self):
                events.append("job_terminate")

            def close(self):
                self.closed = True
                events.append("job_close")

        fake_proc = SimpleNamespace(
            activities={},
            next_id=lambda: "act-1",
            send=lambda env, _body=b"": events.append(str(env.get("t"))),
        )
        act = Activity(fake_proc, "ws-1", "test", "user", None)
        fake_proc.activities[act.id] = act
        slow_job = SlowJob()
        act.add_job(slow_job)  # type: ignore[arg-type]

        async def sleeper():
            await asyncio.sleep(60)

        act.add_task(asyncio.create_task(sleeper()))
        stop_task = asyncio.create_task(act.stop())
        for _ in range(5):
            await asyncio.sleep(0)
        assert "activity_end" not in events
        assert slow_job.closed is False

        job_gate.set()
        await stop_task
        assert slow_job.closed is True
        assert events.count("activity_end") == 1
        assert events.index("job_ended") < events.index("job_close")
        assert events.index("job_ended") < events.index("activity_end")

        proc = ModuleProcess.__new__(ModuleProcess)
        proc.running = {}
        proc.activities = {}
        proc.module = SimpleNamespace(
            id="demo",
            actions={
                "long_op": SimpleNamespace(
                    name="long_op",
                    title="Long Op",
                    task=True,
                    input=None,
                    output=None,
                    effects=("write",),
                    handler=lambda _val, _call: asyncio.sleep(60),
                )
            },
            implementations={},
        )
        proc.ctx = SimpleNamespace(activity=lambda *_a, **_k: None)
        sent: list[dict] = []

        async def fake_request(_env, _body):
            return {"taskId": "task-1"}

        proc.request = fake_request  # type: ignore[method-assign]
        proc.send = lambda env, _body=b"": sent.append(env)  # type: ignore[method-assign]

        await proc._call(
            {"id": "call-1", "cap": "demo.long_op", "from": {"origin": "user", "workspaceId": "ws-1"}},
            b"{}",
        )
        assert "task-1" in proc.running
        task = proc.running["task-1"]
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert "task-1" not in proc.running
        task_ends = [m for m in sent if m.get("t") == "task_end" and m.get("task") == "task-1"]
        assert len(task_ends) == 1
        assert task_ends[0]["err"]["code"] == "cancelled"
        assert task_ends[0]["err"]["execution"] == "not_started"

    asyncio.run(run())


@pytest.mark.slow
def test_host_reload_marks_failed_when_requirements_prepare_fails(tmp_path, monkeypatch):
    """Host.reload records a failed ModuleProcess with problem when prepare_environment fails."""
    host = Host(
        HostConfig(
            official_root=tmp_path / "modules",
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=MemorySecrets(),
            only=set(),
        )
    )
    mod_dir = host.catalog.installed_root / "broken_req"
    (mod_dir / "backend").mkdir(parents=True)
    (mod_dir / "backend" / "main.py").write_text("# stub\n", encoding="utf-8")
    (mod_dir / "talyx.module.json").write_text(
        json.dumps(
            {
                "manifestVersion": 5,
                "id": "broken_req",
                "name": "Broken Req",
                "version": "1.0.0",
                "entries": {"backend": "backend.main"},
                "python": {"requirements": ["nonexistent-pkg==0.0.0"]},
            }
        ),
        encoding="utf-8",
    )
    (mod_dir / "public").mkdir(parents=True)
    (mod_dir / "public" / "contract.json").write_text(
        json.dumps(
            {
                "contractVersion": "1",
                "module": "broken_req",
                "actions": {},
                "streams": {},
                "events": {},
                "extensionPoints": {},
                "settings": {},
                "$defs": {},
            }
        ),
        encoding="utf-8",
    )
    host.catalog.discover()
    item = host.catalog.get("broken_req")
    assert item is not None

    async def fail_prepare(mod_item):
        if mod_item.id == "broken_req":
            mod_item.environment_problem = "uv install failed for nonexistent-pkg"

    monkeypatch.setattr(host, "prepare_environment", fail_prepare)

    async def run():
        with pytest.raises(ContractError, match="uv install failed"):
            await host.reload("broken_req")
        state = host.module_state(item)
        assert state["state"] == "failed"
        assert "uv install failed" in (state["problem"] or "")

    asyncio.run(run())


def test_vocabulary_bar_columns_includes_spread():
    """vocabulary schema and pydantic BarColumns must accept spread in sync with market/models.py."""
    schema = json.loads((REPO / "vocabulary" / "schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator({"$ref": "#/$defs/BarColumns", "$defs": schema["$defs"]})
    sample = {
        "time": ["1704153600000000000"],
        "closeTime": ["1704240000000000000"],
        "open": ["1.1000"],
        "high": ["1.1050"],
        "low": ["1.0950"],
        "close": ["1.1020"],
        "volume": ["100"],
        "spread": ["12"],
    }
    validator.validate(sample)
    parsed = BarColumns.model_validate(sample)
    assert parsed.spread is not None and len(parsed.spread) == 1
    assert parsed.spread[0].root == "12"

    sample_no_spread = {k: v for k, v in sample.items() if k != "spread"}
    validator.validate(sample_no_spread)
    assert BarColumns.model_validate(sample_no_spread).spread is None


def test_vocabulary_new_enums_and_fx_24_5_session_scope():
    cfd = MarketInstrument(
        identityVersion=1,
        venueId="mt5:MetaQuotes-Demo",
        symbol="EURUSD",
        displaySymbol="EURUSD",
        marketType="cfd",
        assetClass="fx",
        calendarId="FX_24_5",
        base="EUR",
        quote="USD",
        contractOrientation="none",
        adjustmentEligible=False,
    )
    assert cfd.marketType == "cfd"
    assert default_session_scope(cfd) == "continuous"
    crypto_24_7 = MarketInstrument(
        identityVersion=1,
        venueId="okx",
        symbol="BTC/USDT",
        displaySymbol="BTC/USDT",
        marketType="spot",
        assetClass="crypto",
        calendarId="24_7",
        base="BTC",
        quote="USDT",
        contractOrientation="none",
        adjustmentEligible=False,
    )
    assert default_session_scope(crypto_24_7) == "continuous"

    assert "quotes" in AUXILIARY_CAPABILITIES
    q_series = MarketSeries(
        instrumentId=cfd.instrumentId,
        capability="quotes",
        timeframe=None,
        priceBasis="last",
        sessionScope="continuous",
        adjustment="not_applicable",
    )
    assert q_series.capability == "quotes"

    for sec_type in ("reit", "closed_end_fund", "leveraged_etf"):
        hk = MarketInstrument(
            identityVersion=2,
            instrumentId="vi2_" + "0" * 32,
            venueId="HK",
            symbol="00823.HK",
            displaySymbol="00823.HK",
            marketType="spot",
            assetClass="fund",
            securityType=sec_type,
            calendarId="XHKG",
            currency="HKD",
            adjustmentEligible=True,
        )
        assert hk.securityType == sec_type
        assert hk.adjustmentEligible is True


def test_trading_day_conversion_ny_17_00_and_night_session():
    sun_18_edt_ns = int(datetime(2026, 3, 8, 22, 0, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(sun_18_edt_ns, "America/New_York", "17:00") == "2026-03-09"

    sun_1659_edt_ns = int(datetime(2026, 3, 8, 20, 59, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(sun_1659_edt_ns, "America/New_York", "17:00") == "2026-03-08"

    fri_17_est_ns = int(datetime(2026, 1, 16, 22, 0, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(fri_17_est_ns, "America/New_York", "17:00") == "2026-01-17"

    cn_night_ns = int(datetime(2026, 5, 5, 13, 0, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(cn_night_ns, "Asia/Shanghai", "21:00") == "2026-05-06"

    athens_ns = int(datetime(2026, 7, 1, 21, 30, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(athens_ns, "Europe/Athens", "00:00") == "2026-07-02"
    assert trading_day_iso(athens_ns, "Etc/GMT-2", "00:00") == "2026-07-01"
