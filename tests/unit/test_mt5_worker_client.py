"""Unit tests for MT5 _WorkerClient IPC safety, /portable detection, and weekend-aware maxbars horizon."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from modules.market.backend.common import NS, MarketError
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.mt5 import (
    Mt5Source,
    _is_weekend_window,
    _maxbars_horizon_ns,
    _WorkerClient,
    server_to_utc_sec,
)
from modules.market.backend.sources.mt5_worker import is_portable_terminal


def _write_fake_worker(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_mt5_worker.py"
    script.write_text(body, encoding="utf-8")
    return script


class _ScriptedWorkerClient(_WorkerClient):
    """Subclass of _WorkerClient that launches a controlled Python script instead of mt5_worker."""

    def __init__(self, script: Path, *, default_timeout: float = 5.0):
        super().__init__(default_timeout=default_timeout)
        self._script = script
        self.spawn_count = 0

    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        await self._reset_proc()
        self._stderr_tail.clear()
        self.spawn_count += 1
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(self._script),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        self._job = None
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc))
        return proc


@pytest.mark.slow
def test_worker_client_cancels_without_frame_desync(tmp_path: Path):
    """Cancelling an in-flight call must never misalign subsequent reply frames."""
    script = _write_fake_worker(tmp_path, """
import json, sys, time
for line in sys.stdin:
    req = json.loads(line)
    if req.get("op") == "shutdown":
        sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"ok": True}}) + "\\n")
        sys.stdout.flush()
        break
    delay = float(req.get("delay", 0.0))
    if delay > 0:
        time.sleep(delay)
    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"echo": req.get("tag"), "id": req["id"]}}) + "\\n")
    sys.stdout.flush()
""")

    async def scenario():
        client = _ScriptedWorkerClient(script, default_timeout=5.0)
        try:
            t1 = asyncio.create_task(client.call("echo", delay=0.25, tag="first"))
            await asyncio.sleep(0.05)
            t1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t1

            res2 = await client.call("echo", delay=0.0, tag="second")
            assert res2["echo"] == "second"
            assert res2["id"] == 2

            res3 = await client.call("echo", delay=0.0, tag="third")
            assert res3["echo"] == "third"
            assert res3["id"] == 3
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.slow
def test_worker_client_timeout_resets_hung_worker(tmp_path: Path):
    """A hung call must time out and restart the worker so subsequent calls succeed."""
    script = _write_fake_worker(tmp_path, """
import json, sys, time
for line in sys.stdin:
    req = json.loads(line)
    if req.get("op") == "shutdown":
        break
    if req.get("hang"):
        time.sleep(30.0)
    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"tag": req.get("tag")}}) + "\\n")
    sys.stdout.flush()
""")

    async def scenario():
        client = _ScriptedWorkerClient(script, default_timeout=0.3)
        try:
            with pytest.raises(MarketError) as exc_info:
                await client.call("slow", hang=True)
            assert exc_info.value.code == "source_unavailable"
            assert client.spawn_count == 1

            res = await client.call("fast", hang=False, tag="recovered")
            assert res == {"tag": "recovered"}
            assert client.spawn_count == 2
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.slow
def test_worker_client_drains_large_stderr_without_pipe_deadlock(tmp_path: Path):
    """Writing > 64KB to stderr must not deadlock on Windows 4KB pipe buffers."""
    script = _write_fake_worker(tmp_path, """
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if req.get("op") == "shutdown":
        break
    if req.get("op") == "spam":
        for i in range(400):
            sys.stderr.write(f"warning line {i:04d}: " + ("x" * 200) + "\\n")
        sys.stderr.flush()
        sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"ok": True}}) + "\\n")
        sys.stdout.flush()
    elif req.get("op") == "crash":
        sys.stderr.write("fatal_sentinel_error\\n")
        sys.stderr.flush()
        sys.exit(2)
""")

    async def scenario():
        client = _ScriptedWorkerClient(script, default_timeout=5.0)
        try:
            res = await client.call("spam")
            assert res == {"ok": True}
            with pytest.raises(MarketError) as exc_info:
                await client.call("crash")
            assert "fatal_sentinel_error" in str(exc_info.value)
        finally:
            await client.close()

    asyncio.run(scenario())


def test_launch_plan_portable_detection_matches_worker(tmp_path: Path, monkeypatch):
    """Non-C standard install with default Config/ folder must NOT be forced into /portable."""
    class _FakeMarket:
        root = tmp_path / "market-root"
        egress = None

    _FakeMarket.root.mkdir(parents=True, exist_ok=True)
    source = Mt5Source(_FakeMarket())
    monkeypatch.setattr("modules.market.backend.sources.mt5.find_running_terminal_pid", lambda _p: None)

    async def scenario():
        # Standard installation outside C:\Program Files with a default Config/ folder (no accounts.dat).
        std_dir = tmp_path / "D_drive_MT5"
        (std_dir / "Config").mkdir(parents=True)
        std_exe = std_dir / "terminal64.exe"
        std_exe.write_bytes(b"")
        assert not is_portable_terminal(std_exe)
        plan_std = await source.launch_plan("mt5", terminal_path=str(std_exe))
        assert plan_std["argv"] == [str(std_exe)]

        # True portable installation with config/accounts.dat.
        port_dir = tmp_path / "portable_MT5"
        (port_dir / "config").mkdir(parents=True)
        (port_dir / "config" / "accounts.dat").write_bytes(b"acct")
        port_exe = port_dir / "terminal64.exe"
        port_exe.write_bytes(b"")
        assert is_portable_terminal(port_exe)
        plan_port = await source.launch_plan("mt5", terminal_path=str(port_exe))
        assert plan_port["argv"] == [str(port_exe), "/portable"]

        # Explicit portable marker.
        mark_dir = tmp_path / "marked_MT5"
        mark_dir.mkdir(parents=True)
        (mark_dir / ".portable").write_text("", encoding="utf-8")
        mark_exe = mark_dir / "terminal64.exe"
        mark_exe.write_bytes(b"")
        assert is_portable_terminal(mark_exe)
        plan_mark = await source.launch_plan("mt5", terminal_path=str(mark_exe))
        assert plan_mark["argv"] == [str(mark_exe), "/portable"]

    asyncio.run(scenario())


def test_maxbars_horizon_skips_weekends():
    """maxbars counts trading bars, not calendar gaps across Saturday/Sunday."""
    mon_noon_s = int(datetime(2026, 6, 8, 12, 0, tzinfo=UTC).timestamp())
    fri_noon_s = int(datetime(2026, 6, 5, 12, 0, tzinfo=UTC).timestamp())
    step = 60 * NS
    horizon = _maxbars_horizon_ns(mon_noon_s * NS, 1440, step, "utc", skip_weekends=True)
    assert horizon == fri_noon_s * NS

    sun_noon_s = int(datetime(2026, 6, 7, 12, 0, tzinfo=UTC).timestamp())
    assert _maxbars_horizon_ns(mon_noon_s * NS, 1440, step, "utc", skip_weekends=False) == sun_noon_s * NS

    sat_1 = int(datetime(2026, 6, 6, 1, 0, tzinfo=UTC).timestamp()) * NS
    sun_22 = int(datetime(2026, 6, 7, 22, 0, tzinfo=UTC).timestamp()) * NS
    assert _is_weekend_window(sat_1, sun_22, "utc") is True
    mon_0005 = int(datetime(2026, 6, 8, 0, 5, tzinfo=UTC).timestamp()) * NS
    assert _is_weekend_window(sat_1, mon_0005, "utc") is False


def test_mt5_history_weekend_gap_not_marked_unavailable(tmp_path: Path, monkeypatch):
    """An empty weekend request for an FX CFD must return source_has_none, not maxbars unavailable."""
    class _FakeMarket:
        root = tmp_path / "market-root"
        egress = None

    _FakeMarket.root.mkdir(parents=True, exist_ok=True)
    fake_exe = tmp_path / "terminal64.exe"
    fake_exe.write_bytes(b"")

    class _FakeWorker:
        async def call(self, op: str, **params):
            if op == "connect":
                return {
                    "pid": 123,
                    "terminal": {"maxbars": 1440},
                    "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                }
            if op == "rates_range":
                return {"rows": []}
            raise AssertionError(f"unexpected op {op}")

    source = Mt5Source(_FakeMarket(), worker=_FakeWorker())
    source.settings = {"terminalPath": str(fake_exe), "timezoneRule": "utc"}
    mon_noon_ns = int(datetime(2026, 6, 8, 12, 0, tzinfo=UTC).timestamp()) * NS
    monkeypatch.setattr("modules.market.backend.sources.mt5.now_ns", lambda: mon_noon_ns)

    target = Target(
        instrument={"instrumentId": "vi2_fx", "symbol": "EURUSD", "displaySymbol": "EURUSD",
                    "nativeId": "EURUSD", "assetClass": "fx", "venueId": "mt5:Demo"},
        codes=[],
    )

    async def scenario():
        # Request Saturday 02:00 .. Saturday 12:00 (single page inside weekend) -> NOT unavailable.
        sat_2 = int(datetime(2026, 6, 6, 2, 0, tzinfo=UTC).timestamp()) * NS
        sat_12 = int(datetime(2026, 6, 6, 12, 0, tzinfo=UTC).timestamp()) * NS
        hist_wknd = await source.history("mt5", target, "bars", "1m", "last", sat_2, sat_12)
        assert not hist_wknd.unavailable
        assert hist_wknd.empty_reason == "source_has_none"

        # Request an old weekend window even strictly older than maxbars_horizon -> still weekend, NOT unavailable.
        old_sat = int(datetime(2026, 5, 30, 4, 0, tzinfo=UTC).timestamp()) * NS
        old_sun = int(datetime(2026, 5, 30, 18, 0, tzinfo=UTC).timestamp()) * NS
        hist_old_wknd = await source.history("mt5", target, "bars", "1m", "last", old_sat, old_sun)
        assert not hist_old_wknd.unavailable
        assert hist_old_wknd.empty_reason == "source_has_none"

        fri_15 = int(datetime(2026, 6, 5, 15, 0, tzinfo=UTC).timestamp()) * NS
        fri_16 = int(datetime(2026, 6, 5, 16, 0, tzinfo=UTC).timestamp()) * NS
        hist_fri = await source.history("mt5", target, "bars", "1m", "last", fri_15, fri_16)
        assert not hist_fri.unavailable

        thu_10 = int(datetime(2026, 6, 4, 10, 0, tzinfo=UTC).timestamp()) * NS
        thu_11 = int(datetime(2026, 6, 4, 11, 0, tzinfo=UTC).timestamp()) * NS
        hist_thu = await source.history("mt5", target, "bars", "1m", "last", thu_10, thu_11)
        assert len(hist_thu.unavailable) == 1
        assert server_to_utc_sec(thu_10 // NS, "utc") == thu_10 // NS

    asyncio.run(scenario())
