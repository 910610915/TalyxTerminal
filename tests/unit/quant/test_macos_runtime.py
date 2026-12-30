"""macOS runtime adaptation tests for Quant: psutil memory, POSIX SIGINT interrupts, libomp & env allowlist."""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from modules.quant.backend import engine_worker, kernels, research_process, run_queue, worker_pool
from modules.quant.backend.notebook_kernel_protocol import InterruptEvent
from modules.quant.native import kernel_launch, ml_runtime
from modules.quant.native.strategy_engine import _tick_sweep_worker
from modules.quant.native.strategy_engine.sweep import grid


def test_run_queue_memory_helpers_use_psutil_without_sysconf() -> None:
    vm = psutil.virtual_memory()
    total = run_queue.physical_memory()
    avail = run_queue.available_memory()
    assert isinstance(total, int) and total == int(vm.total) and total > 0
    assert isinstance(avail, int) and 0 < avail <= total

    q = run_queue.RunQueue(memory=total, cpus=2)
    assert q.budget == run_queue.budget_of(total)
    assert 0 <= q.free() <= q.budget


def test_sweep_and_tick_worker_rss_helpers_use_psutil_and_stay_numpy_free() -> None:
    peak = grid._peak_rss_bytes()
    priv = _tick_sweep_worker._private_rss_bytes()
    assert isinstance(peak, int) and peak > 0
    assert isinstance(priv, int) and priv > 0

    # Cold subprocess importing _tick_sweep_worker and querying _private_rss_bytes loads zero heavy deps.
    code = (
        "import json, sys\n"
        "from modules.quant.native.strategy_engine import _tick_sweep_worker\n"
        "rss = _tick_sweep_worker._private_rss_bytes()\n"
        "heavy = [m for m in ('numpy', 'pandas', 'pyarrow') if m in sys.modules]\n"
        "print(json.dumps({'rss': rss, 'heavy': heavy}))\n"
    )
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["heavy"] == []
    assert 0 < out["rss"] < 100 * 1024 * 1024


def test_peak_rss_bytes_uses_real_peak_on_posix_and_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Windows uses peak_wset when available, falling back to rss when absent.
    monkeypatch.setattr(grid.sys, "platform", "win32")
    monkeypatch.setattr(
        grid.psutil,
        "Process",
        lambda: SimpleNamespace(memory_info=lambda: SimpleNamespace(peak_wset=98_765_432, rss=12_345_678)),
    )
    assert grid._peak_rss_bytes() == 98_765_432

    monkeypatch.setattr(
        grid.psutil,
        "Process",
        lambda: SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=12_345_678)),
    )
    assert grid._peak_rss_bytes() == 12_345_678

    # 2. macOS (darwin) uses resource.getrusage(RUSAGE_SELF).ru_maxrss directly in bytes.
    fake_resource = SimpleNamespace(
        RUSAGE_SELF=0,
        getrusage=lambda who: SimpleNamespace(ru_maxrss=64_000_000 if who == 0 else 0),
    )
    monkeypatch.setitem(sys.modules, "resource", fake_resource)
    monkeypatch.setattr(grid.sys, "platform", "darwin")
    assert grid._peak_rss_bytes() == 64_000_000

    # 3. Linux converts ru_maxrss from KiB to bytes.
    monkeypatch.setattr(grid.sys, "platform", "linux")
    assert grid._peak_rss_bytes() == 64_000_000 * 1024


def test_posix_interrupt_event_sends_sigint_and_handles_gone_process() -> None:
    sent: list[tuple[int, int]] = []

    ev = InterruptEvent(platform="darwin", killer=lambda pid, sig: sent.append((pid, sig)))
    assert ev.name is None
    assert ev.handle is None

    with pytest.raises(RuntimeError, match="PID is not attached"):
        ev.set()

    ev.attach_pid(42424)
    ev.set()
    assert sent == [(42424, signal.SIGINT)]

    # ProcessLookupError (child exited concurrently) is absorbed cleanly.
    def _gone(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    gone_ev = InterruptEvent(pid=99999, platform="darwin", killer=_gone)
    gone_ev.set()
    gone_ev.close()
    assert gone_ev.pid is None


def test_kernel_launch_posix_interrupt_handling_skips_win32_and_restores_sigint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JPY_INTERRUPT_EVENT", "12345")
    win32_called = False

    def _boom():
        nonlocal win32_called
        win32_called = True
        raise AssertionError("Win32 OpenEventW must not be called on darwin")

    monkeypatch.setattr(kernel_launch, "_bind_win32_event_api", _boom)

    original = signal.getsignal(signal.SIGINT)
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        watcher = kernel_launch.configure_interrupt_handling(None, platform="darwin")
        assert watcher is None
        assert win32_called is False
        assert "JPY_INTERRUPT_EVENT" not in os.environ
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, original)

    with pytest.raises(ValueError, match="--interrupt-event is required on Windows"):
        kernel_launch.configure_interrupt_handling(None, platform="win32")


def test_kernel_session_launch_omits_win32_event_and_attaches_pid_on_darwin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    started_launches: list[dict] = []
    fake_proc = SimpleNamespace(pid=77889, returncode=None)
    fake_entry = SimpleNamespace(process=fake_proc, run={"runId": "run-darwin-1"}, done=None)

    class _FakeProcesses:
        def __init__(self) -> None:
            self.running: dict[str, object] = {}

        async def start(self, launch: dict) -> str:
            started_launches.append(launch)
            self.running["lease-1"] = fake_entry
            return "lease-1"

        async def cancel(self, _lease: str) -> None:
            self.running.pop("lease-1", None)

    class _FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        def load_connection_file(self) -> None:
            pass

        def start_channels(self, **_kwargs) -> None:
            pass

        def stop_channels(self) -> None:
            pass

    monkeypatch.setattr(kernels, "AsyncKernelClient", _FakeClient)

    async def scenario() -> None:
        fake_entry.done = asyncio.get_running_loop().create_future()
        ctx = SimpleNamespace(
            data_dir=tmp_path / "data",
            processes=_FakeProcesses(),
            environments=SimpleNamespace(hold=lambda *_a: None, release=lambda *_a: None),
        )
        manager = SimpleNamespace(
            ctx=ctx,
            root=tmp_path / "kernels",
            common=SimpleNamespace(root=tmp_path / "common"),
            packages=SimpleNamespace(
                active_environment=lambda: {
                    "mode": "host",
                    "preparationId": None,
                    "lockDigest": None,
                    "pythonVersion": "3.13",
                    "interpreterPath": sys.executable,
                    "environmentPath": None,
                }
            ),
            ml_extras=None,
        )
        nb_dir = tmp_path / "nb"
        nb_dir.mkdir()
        session = kernels.KernelSession(manager, "ws-1", {"id": "nb-1", "name": "NB", "directory": str(nb_dir)})
        monkeypatch.setattr(session, "wait_ready", lambda: asyncio.sleep(0))

        await session.launch()
        assert len(started_launches) == 1
        argv = started_launches[0]["argv"]
        assert "--interrupt-event" not in argv
        assert session.event is not None
        assert session.event.name is None
        assert session.event.pid == 77889
        await session.close_process()

    asyncio.run(scenario())


def test_quant_research_env_allowlist_and_libomp_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_vars = {
        "HOME": "/Users/quant",
        "USER": "quant",
        "LOGNAME": "quant",
        "TMPDIR": "/tmp/quant",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "SSL_CERT_DIR": "/etc/ssl/certs",
        "DYLD_FALLBACK_LIBRARY_PATH": "/Applications/TALYX.app/Contents/Resources/lib",
        "TALYX_LIBOMP_PATH": "/Applications/TALYX.app/Contents/Resources/lib/libomp.dylib",
        "TALYX_NODE_EXECUTABLE": "/Applications/TALYX.app/Contents/MacOS/TALYX",
        "TALYX_NODE_RUN_AS_NODE": "1",
    }
    for key, val in expected_vars.items():
        monkeypatch.setenv(key, val)

    env = research_process.environment()
    for key, val in expected_vars.items():
        assert env[key] == val, f"Missing or mismatched {key} in research_process.environment()"

    # Verify RTLD_GLOBAL preload helper on darwin and wiring across all Quant subprocess entrypoints.
    fake_dylib = tmp_path / "libomp.dylib"
    fake_dylib.write_bytes(b"stub")
    loaded: list[tuple[str, int]] = []
    assert (
        ml_runtime.preload_macos_libomp(
            str(fake_dylib),
            platform_name="darwin",
            loader=lambda p, *, mode: loaded.append((p, mode)),
        )
        == str(fake_dylib)
    )
    assert loaded == [(str(fake_dylib), ctypes.RTLD_GLOBAL)]

    assert engine_worker.apply_ml_extras_runtime is ml_runtime.apply_ml_extras_runtime
    assert research_process.apply_ml_extras_runtime is ml_runtime.apply_ml_extras_runtime
    assert kernel_launch.apply_ml_extras_runtime is ml_runtime.apply_ml_extras_runtime
    assert worker_pool.apply_ml_extras_runtime is ml_runtime.apply_ml_extras_runtime
    assert _tick_sweep_worker.apply_ml_extras_runtime is ml_runtime.apply_ml_extras_runtime
