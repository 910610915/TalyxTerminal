"""Regression tests for Chart indicator catalog resilience and request.security child stability."""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules.chart.backend.pine import engine as pine_engine_mod
from modules.chart.backend.pine import history as pine_history
from modules.chart.backend.pine.engine import Definition, Instance, PineEngine, Worker
from modules.chart.backend.pine.indicators import Catalog
from modules.chart.backend.pine.process import WorkerGone
from modules.chart.backend.pine.symbols import (
    feed_file,
    forming_file,
    iter_project_py_files,
    row_line,
    sec_key,
)


def _purge_pyne_import_hook() -> None:
    sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "PyneImportHook"]


# ── 1. Catalog singleflight, concurrency, non-poisoning transient errors, and dir pruning ──


def test_iter_project_py_files_prunes_venv_and_node_modules(tmp_path: Path) -> None:
    proj = tmp_path / "my_ind"
    (proj / ".venv" / "Lib" / "site-packages").mkdir(parents=True)
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / "__pycache__").mkdir(parents=True)
    (proj / "helpers").mkdir(parents=True)
    (proj / "main.py").write_text('"""@pyne"""\n', encoding="utf-8")
    (proj / "helpers" / "math_util.py").write_text("X = 1\n", encoding="utf-8")
    (proj / ".venv" / "Lib" / "site-packages" / "huge.py").write_text("def broken(:\n", encoding="utf-8")
    (proj / "node_modules" / "pkg" / "ignored.py").write_text("Y = 2\n", encoding="utf-8")
    (proj / "__pycache__" / "cached.py").write_text("Z = 3\n", encoding="utf-8")

    found = [p.relative_to(proj).as_posix() for p in iter_project_py_files(proj)]
    assert found == ["helpers/math_util.py", "main.py"]

    catalog = Catalog(SimpleNamespace(), tmp_path)
    d1 = catalog.definition({"source": "user", "id": "my_ind"})
    (proj / ".venv" / "Lib" / "site-packages" / "extra.py").write_text("NEW = 99\n", encoding="utf-8")
    d2 = catalog.definition({"source": "user", "id": "my_ind"})
    assert d1.digest == d2.digest


def test_catalog_singleflight_dedupes_shields_cancellation_and_never_poisons_transient_errors(tmp_path: Path) -> None:
    async def main() -> None:
        user_dir = tmp_path / "indicators"
        user_dir.mkdir()
        script = user_dir / "vegas.py"
        script.write_text('"""@pyne"""\nDESCRIPTION = "Vegas"\nCATEGORY = "Trend"\n', encoding="utf-8")

        calls = 0
        entered = asyncio.Event()
        gate = asyncio.Event()
        mode = {"reply": "transient"}

        class FakeEngine:
            async def describe(self, _defn: Definition) -> dict:
                nonlocal calls
                calls += 1
                entered.set()
                await gate.wait()
                if mode["reply"] == "transient":
                    return {"error": "The indicator took too long to load", "line": None, "transient": True}
                if mode["reply"] == "script_err":
                    return {"error": "SyntaxError: bad", "line": 3}
                return {"ok": {"title": "Vegas Tunnel", "shortTitle": "Vegas", "overlay": True, "inputs": [{"id": "len", "title": "Length", "type": "int", "default": 144}]}}

        catalog = Catalog(FakeEngine(), user_dir)
        ref = {"source": "user", "id": "vegas.py"}

        # 1. Two concurrent callers share one singleflight task; cancelling caller 1 must not cancel caller 2.
        t1 = asyncio.create_task(catalog.describe(ref))
        t2 = asyncio.create_task(catalog.describe(ref))
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.sleep(0.02)
        assert calls == 1
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        gate.set()
        res_transient = await t2
        assert calls == 1
        assert res_transient["error"] == "The indicator took too long to load"

        # 2. Transient error MUST NOT be cached -> next call retries and succeeds cleanly!
        mode["reply"] = "ok"
        res_ok = await catalog.describe(ref)
        assert calls == 2
        assert res_ok["error"] is None
        assert res_ok["title"] == "Vegas Tunnel"
        assert res_ok["inputs"][0]["id"] == "len"

        # 3. Successful result IS cached for the same digest.
        res_cached = await catalog.describe(ref)
        assert calls == 2
        assert res_cached is res_ok

        # 4. Deterministic script error IS cached until digest changes.
        bad = user_dir / "broken.py"
        bad.write_text("bad = (", encoding="utf-8")
        mode["reply"] = "script_err"
        bad_ref = {"source": "user", "id": "broken.py"}
        err1 = await catalog.describe(bad_ref)
        err2 = await catalog.describe(bad_ref)
        assert calls == 3
        assert err1["error"] == "SyntaxError: bad" and err2 is err1

    asyncio.run(main())


def test_engine_describe_balances_workers_avoids_down_and_retries_once_on_worker_gone(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pine_engine_mod, "POOL", 3)

    async def main() -> None:
        engine = PineEngine(tmp_path / "logs")
        started_ok: asyncio.Future = asyncio.get_running_loop().create_future()
        started_ok.set_result(None)

        def make_worker(idx: int, state: str, behavior):
            w = object.__new__(Worker)
            w.engine = engine
            w.sites = ()
            w.index = idx
            w.key = ((), idx)
            w.instances = {}
            w.inflight_describes = 0
            w.silent_restart = False
            w.started = started_ok
            w.state = lambda s=state: (s, None if s == "ok" else "down")
            w.process = SimpleNamespace(describe=behavior, kill=lambda: None)
            engine.workers[w.key] = w
            return w

        hits: list[int] = []
        w0_gate = asyncio.Event()

        async def w0_desc(_path, _root):
            hits.append(0)
            await w0_gate.wait()
            return {"ok": {"title": "A", "shortTitle": "A", "overlay": False, "inputs": []}}

        async def w1_desc(_path, _root):
            hits.append(1)
            return {"ok": {"title": "B", "shortTitle": "B", "overlay": False, "inputs": []}}

        async def w2_desc(_path, _root):
            hits.append(2)
            return {"ok": {"title": "DOWN", "shortTitle": "DOWN", "overlay": False, "inputs": []}}

        w0 = make_worker(0, "ok", w0_desc)
        w1 = make_worker(1, "ok", w1_desc)
        make_worker(2, "down", w2_desc)

        d1 = Definition("d1", tmp_path / "a.py")
        d2 = Definition("d2", tmp_path / "b.py")
        t1 = asyncio.create_task(engine.describe(d1))
        await asyncio.sleep(0)
        assert w0.inflight_describes == 1
        # Second concurrent describe must spread to w1 (not w0 with inflight=1, and never down w2).
        r2 = await engine.describe(d2)
        assert r2["ok"]["title"] == "B"
        w0_gate.set()
        r1 = await t1
        assert r1["ok"]["title"] == "A"
        assert hits == [0, 1]
        assert w0.inflight_describes == 0 and w1.inflight_describes == 0

        # WorkerGone during describe retries once on another healthy worker.
        async def w0_gone(_path, _root):
            w0.state = lambda: ("restarting", None)
            raise WorkerGone("The Pine worker stopped")

        w0.process = SimpleNamespace(describe=w0_gone, kill=lambda: None)
        recovered = await engine.describe(d1)
        assert recovered["ok"]["title"] == "B"

        # Repeated WorkerGone returns transient=True so Catalog never poisons cache.
        async def always_gone(_path, _root):
            raise WorkerGone("The Pine worker stopped")

        w1.process = SimpleNamespace(describe=always_gone, kill=lambda: None)
        w0.state = lambda: ("ok", None)
        transient = await engine.describe(d1)
        assert transient.get("transient") is True and "error" in transient

    asyncio.run(main())


# ── 2. Watchdog idle pause, one-time transient security child retry, and isolated crash records ──


def test_worker_received_handles_idle_and_retries_transient_security_crash_once(tmp_path: Path) -> None:
    engine = PineEngine(tmp_path / "logs")
    engine.feeds["s1"] = {"syminfo": {}, "bars": {"time": [1000]}, "forming": None, "whole": True, "replay": False}
    started_ids: list[str] = []

    worker = object.__new__(Worker)
    worker.engine = engine
    worker.sites = ()
    worker.index = 0
    worker.key = ((), 0)
    worker.series = {"s1"}
    worker.secondaries = set()
    worker.last_tick = time.monotonic()
    worker.process = SimpleNamespace(log=tmp_path / "pine.log", send=lambda _m: None)

    defn = Definition("d1", tmp_path / "smc.py")
    inst = Instance("i1", "s1", defn, {})
    inst.run = 1
    inst.running = True
    inst.since = time.monotonic() - 1.5
    received: list[dict] = []
    inst.listeners.append(received.append)
    worker.instances = {"i1": inst}
    worker.active = inst

    def fake_start(target: Instance) -> None:
        started_ids.append(target.id)
        target.run += 1

    worker.start = fake_start

    # 1. op="idle" pauses Watchdog active instance without raising KeyError on missing id/run.
    worker.received({"op": "idle"})
    assert worker.active is None
    assert inst.running is False
    assert inst.elapsed >= 1.0

    # 2. First transient security child crash silently retries once (listener sees no error).
    worker.received({
        "id": "i1",
        "run": 1,
        "op": "error",
        "code": "script_error",
        "message": "RuntimeError: Security process for 'sec-1' died unexpectedly (exit code: 1)",
        "line": None,
        "securityChildCrash": True,
        "deterministicScriptError": False,
    })
    assert started_ids == ["i1"]
    assert inst.sec_crash_retries == 1
    assert received == []

    # 3. Second consecutive crash surfaces a concise human-readable retry prompt instead of raw subprocess boilerplate.
    worker.received({
        "id": "i1",
        "run": 2,
        "op": "error",
        "code": "script_error",
        "message": "RuntimeError: Security process for 'sec-1' died unexpectedly (exit code: 1)",
        "line": None,
        "securityChildCrash": True,
        "deterministicScriptError": False,
    })
    assert started_ids == ["i1"]
    assert len(received) == 1 and received[0]["op"] == "error"
    assert received[0]["message"] == "Calculation interrupted, please retry"
    assert received[0]["line"] is None
    assert "securityChildCrash" not in received[0] and "securityChildDetail" not in received[0]

    # 4. Successful replace resets retry budget.
    inst.run = 3
    worker.received({
        "id": "i1",
        "run": 3,
        "op": "replace",
        "meta": [],
        "behindChart": True,
        "noScale": False,
        "time": [1000],
        "values": {},
        "colors": {},
    })
    assert inst.sec_crash_retries == 0


def test_security_child_hook_records_isolated_crash_without_spawn_recursion(tmp_path: Path, monkeypatch) -> None:
    try:
        from pynecore.core import security_process

        from modules.chart.backend.pine import feed as feed_mod

        script_file = tmp_path / "smc_user.py"
        script_file.write_text("x = 1\n", encoding="utf-8")
        crash_dir = tmp_path / "_crashes"

        def fake_orig(sec_ids, script_path, data_source, sync_name, *_rest, **_kw):
            if sec_ids == ["sec-user-err"]:
                # Compile an error with filename pointing at script_file so classification sees user code.
                code = compile("1 / 0", str(script_file), "exec")
                exec(code, {})
            raise OSError("transient disk busy")

        monkeypatch.setattr(security_process, "security_process_main", fake_orig)
        monkeypatch.delattr(security_process, "_talyx_orig_security_process_main", raising=False)

        # Calling install twice (simulating Windows spawn re-import) must never recurse!
        feed_mod.install_security_child_hook()
        feed_mod.install_security_child_hook()
        assert security_process.security_process_main is feed_mod.run_security_child

        cfg1 = feed_mod.TalyxFeedConfig(directory=str(tmp_path), crash_dir=str(crash_dir), crash_token="instA-1")
        ds1 = SimpleNamespace(config=cfg1)
        with pytest.raises(ZeroDivisionError):
            security_process.security_process_main(["sec-user-err"], str(script_file), ds1, "sync-1")

        cfg2 = feed_mod.TalyxFeedConfig(directory=str(tmp_path), crash_dir=str(crash_dir), crash_token="instB-1")
        ds2 = SimpleNamespace(config=cfg2)
        with pytest.raises(OSError):
            security_process.security_process_main(["sec-io-err"], str(script_file), ds2, "sync-2")

        # Each instance reads ONLY its own isolated crash file.
        c1 = feed_mod.read_child_crash(crash_dir, "instA-1", "sec-user-err")
        c2 = feed_mod.read_child_crash(crash_dir, "instB-1", "sec-io-err")
        assert c1 is not None and c1["deterministic"] is True and "ZeroDivisionError" in c1["summary"]
        assert c1["line"] == 1
        assert c2 is not None and c2["deterministic"] is False and "OSError" in c2["summary"]
        # Consumed files are removed cleanly.
        assert feed_mod.read_child_crash(crash_dir, "instA-1", "sec-user-err") is None
    finally:
        _purge_pyne_import_hook()


# ── 3. Immutable generation secondary feeds & synchronous stale-instance restart ──


def test_immutable_generation_feed_replace_restarts_stale_without_affecting_cold_waiters(tmp_path: Path, monkeypatch) -> None:
    try:
        from modules.chart.backend.pine import feed as feed_mod
        from modules.chart.backend.pine import worker as worker_mod

        monkeypatch.setattr(worker_mod, "FEEDS", tmp_path)
        worker_mod.READY.clear()
        worker_mod.FEED_GEN.clear()
        worker_mod.FAILED.clear()
        worker_mod.RETIRED_FILES.clear()

        emitted: list[tuple[dict, bool]] = []

        def capture_emit(msg: dict, inst=None) -> None:
            emitted.append((dict(msg), bool(inst.stopped) if inst is not None else False))

        monkeypatch.setattr(worker_mod, "emit", capture_emit)

        key = sec_key("", "OKX:BTC/USDT", "60")
        hist1 = tmp_path / "h1.bin"
        hist2 = tmp_path / "h2.bin"
        asyncio.run(
            pine_history.write(
                hist1,
                {"time": [1000], "closeTime": [2000], "open": [10.0], "high": [11.0], "low": [9.0], "close": [10.5], "volume": [5.0]},
                1,
            )
        )
        asyncio.run(
            pine_history.write(
                hist2,
                {"time": [1000, 2000], "closeTime": [2000, 3000], "open": [10.0, 10.5], "high": [11.0, 12.0], "low": [9.0, 10.0], "close": [10.5, 11.5], "volume": [5.0, 8.0]},
                2,
            )
        )

        # Fake active instances: cold_inst is still waiting (no need_gens yet); stale_inst already read gen=1.
        series = SimpleNamespace(replay=False, instances={})
        cold_inst = SimpleNamespace(
            instance_id="cold", generation=1, series=series, needs={key}, need_gens={}, stopped=False,
        )
        cold_inst.stop = lambda: setattr(cold_inst, "stopped", True)
        stale_inst = SimpleNamespace(
            instance_id="stale", generation=1, series=series, needs={key}, need_gens={}, stopped=False,
        )
        stale_inst.stop = lambda: setattr(stale_inst, "stopped", True)
        series.instances = {"cold": cold_inst, "stale": stale_inst}
        instances = {"cold": cold_inst, "stale": stale_inst}

        # Generation 1 arrives: neither cold nor stale had an older need_gen -> ZERO restarts!
        worker_mod._replace_secondary_feed(
            {"symbol": "OKX:BTC/USDT", "timeframe": "60", "file": str(hist1), "count": 1, "tail": [], "forming": None},
            instances,
        )
        assert worker_mod.FEED_GEN[key] == 1
        assert feed_file(tmp_path, "OKX:BTC/USDT", "60", gen=1).is_file()
        assert emitted == [] and not cold_inst.stopped and not stale_inst.stopped

        # Simulate stale_inst having observed gen=1 (and pinning a TalyxFeed to gen=1).
        stale_inst.need_gens[key] = 1
        pinned_g1 = feed_mod.TalyxFeed(
            symbol="OKX:BTC/USDT",
            timeframe="60",
            config=feed_mod.TalyxFeedConfig(directory=str(tmp_path), history_through=2000, generations={key: 1}),
        )
        pinned_g1.read()
        assert len(pinned_g1.closed) == 1

        # Generation 2 arrives: writes brand-new .g2.jsonl (leaving .g1.jsonl intact!),
        # emits needs_restart for stale_inst BEFORE stopping it, and leaves cold_inst untouched.
        worker_mod._replace_secondary_feed(
            {"symbol": "OKX:BTC/USDT", "timeframe": "60", "file": str(hist2), "count": 2, "tail": [], "forming": None},
            instances,
        )
        assert worker_mod.FEED_GEN[key] == 2
        assert feed_file(tmp_path, "OKX:BTC/USDT", "60", gen=1).is_file()
        assert feed_file(tmp_path, "OKX:BTC/USDT", "60", gen=2).is_file()
        assert len(emitted) == 1
        msg, was_stopped = emitted[0]
        assert msg["id"] == "stale" and msg["op"] == "needs_restart" and was_stopped is False
        assert stale_inst.stopped is True and "stale" not in instances
        assert cold_inst.stopped is False and "cold" in instances

        # Pinned gen=1 reader still reads gen=1 without conflict; gen=2 reader sees 2 bars.
        pinned_g1.read()
        assert len(pinned_g1.closed) == 1
        pinned_g2 = feed_mod.TalyxFeed(
            symbol="OKX:BTC/USDT",
            timeframe="60",
            config=feed_mod.TalyxFeedConfig(directory=str(tmp_path), history_through=3000, generations={key: 2}),
        )
        pinned_g2.read()
        assert len(pinned_g2.closed) == 2
    finally:
        _purge_pyne_import_hook()


def test_history_read_retries_transient_permission_error(tmp_path: Path, monkeypatch) -> None:
    bin_path = tmp_path / "sec.bin"
    asyncio.run(
        pine_history.write(
            bin_path,
            {"time": [1000], "closeTime": [2000], "open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5], "volume": [10.0]},
            1,
        )
    )
    pine_history.read.cache_clear()
    real_open = pine_history.open_shared_read
    attempts = {"n": 0}

    def flaky_open(path, mode="rb"):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError(13, "sharing violation", str(path))
        return real_open(path, mode)

    monkeypatch.setattr(pine_history, "open_shared_read", flaky_open)
    monkeypatch.setattr(pine_history.time, "sleep", lambda _s: None)
    rows = pine_history.read(bin_path, 1)
    assert attempts["n"] == 3
    assert len(rows) == 1 and rows[0][1] == 1000 and rows[0][6] == 1.5
    assert row_line("c", {"time": 1, "closeTime": 2, "open": 1, "high": 2, "low": 1, "close": 1, "volume": None})[-1] is None
    assert forming_file(tmp_path, "A", "1", gen=2).name.endswith(".g2.forming.json")


def test_step2_edge_cases_catalog_vanished_file_dead_process_crash_classification_and_pin_safe_reaping(tmp_path: Path) -> None:
    from modules.chart.backend.pine.process import PineProcess

    # 1. Case-insensitive pruning (.VENV) in iter_project_py_files.
    proj = tmp_path / "case_proj"
    (proj / ".VENV" / "site").mkdir(parents=True)
    (proj / "main.py").write_text('"""@pyne"""\n', encoding="utf-8")
    (proj / ".VENV" / "site" / "ignored.py").write_text("X = 1\n", encoding="utf-8")
    assert [p.relative_to(proj).as_posix() for p in iter_project_py_files(proj)] == ["main.py"]

    # 2. Catalog.entries() skips a user indicator deleted between refs() and describe().
    async def check_entries_and_dead_process() -> None:
        user_dir = tmp_path / "ind_dir"
        user_dir.mkdir()
        keep = user_dir / "keep.py"
        vanish = user_dir / "vanish.py"
        keep.write_text('"""@pyne"""\n', encoding="utf-8")
        vanish.write_text('"""@pyne"""\n', encoding="utf-8")

        class StubEngine:
            async def describe(self, _defn: Definition) -> dict:
                return {"ok": {"title": "Keep", "shortTitle": "Keep", "overlay": True, "inputs": []}}

        catalog = Catalog(StubEngine(), user_dir)
        orig_refs = catalog.refs

        def refs_then_delete() -> list[dict]:
            items = orig_refs()
            vanish.unlink(missing_ok=True)
            return items

        catalog.refs = refs_then_delete
        entries = await catalog.entries()
        user_ids = [e["id"] for e in entries if e["source"] == "user"]
        assert user_ids == ["keep.py"]

        # 3. PineProcess.describe / smoke fail fast with WorkerGone when closing/dead instead of hanging.
        proc = PineProcess((), tmp_path / "p.log", tmp_path / "feeds", tmp_path / "pyc", lambda _m: None, lambda: None)
        proc.closing = True
        with pytest.raises(WorkerGone):
            await proc.describe(keep, None)
        with pytest.raises(WorkerGone):
            await proc.smoke(keep, None)

    asyncio.run(check_entries_and_dead_process())

    # 4. AcceptedObservationStream real error messages, double-underscore crash tokens, narrow crash detection, and pin-safe reaping.
    try:
        from modules.chart.backend.pine import feed as feed_mod
        from modules.chart.backend.pine import worker as worker_mod

        det1, _ln1, _sum1 = feed_mod._classify_child_crash(
            RuntimeError("Accepted closed secondary history changed; native replay required"),
            tmp_path / "smc.py",
        )
        det2, _ln2, _sum2 = feed_mod._classify_child_crash(
            RuntimeError("Accepted secondary history inserted behind the native cursor"),
            tmp_path / "smc.py",
        )
        assert det1 is False and det2 is False

        # Double-underscore tokens round-trip through read_child_crash and cleanup_child_crashes cleanly.
        cdir = tmp_path / "crashes_dunder"
        from talyx_sdk.atomic import write_text_atomic

        write_text_atomic(feed_mod.crash_file(cdir, "tok__part__1", "sec_a"), '{"summary":"errA","deterministic":false,"line":null}')
        write_text_atomic(feed_mod.crash_file(cdir, "tok__part__1", "sec_b"), '{"summary":"errB","deterministic":false,"line":null}')
        write_text_atomic(feed_mod.crash_file(cdir, "tok__other", "sec_c"), '{"summary":"errC","deterministic":false,"line":null}')
        got = feed_mod.read_child_crash(cdir, "tok__part__1", None)
        assert got is not None and got["summary"] == "errA"
        feed_mod.cleanup_child_crashes(cdir, "tok__part__1")
        # Sibling token must remain untouched.
        assert feed_mod.crash_file(cdir, "tok__other", "sec_c").is_file()
        assert not feed_mod.crash_file(cdir, "tok__part__1", "sec_b").is_file()

        # Ordinary script error mentioning "exit code" must NOT be misclassified as a security child crash.
        msg_out, line_out, extra_out = worker_mod._enrich_security_crash(
            "ValueError: subprocess returned exit code 2", 12, cdir, "tok__other"
        )
        assert extra_out == {} and msg_out == "ValueError: subprocess returned exit code 2" and line_out == 12

        # _reap_retired_files defers unlinking while an active instance still pins that generation.
        worker_mod.RETIRED_FILES.clear()
        worker_mod.READY.clear()
        worker_mod.FEED_GEN.clear()
        old_file = tmp_path / "old.g1.jsonl"
        old_file.write_text("[]\n", encoding="utf-8")
        key = sec_key("", "OKX:BTC/USDT", "60")
        worker_mod.RETIRED_FILES.append((10.0, key, 1, old_file))
        pinned_inst = SimpleNamespace(need_gens={key: 1})
        worker_mod._reap_retired_files(100.0, {"p1": pinned_inst})
        assert old_file.is_file()
        worker_mod._reap_retired_files(200.0, {})
        assert not old_file.is_file()
    finally:
        _purge_pyne_import_hook()


@pytest.mark.slow
def test_real_worker_subprocess_security_child_crash_isolation_and_live_generation_replace(tmp_path: Path) -> None:
    """Real end-to-end subprocess check: Windows-spawned crashing security child records its isolated crash
    file without log scraping, suppresses retries for deterministic script bugs, enriches smoke(), and
    multi-generation secondary feed replacement + live ticks + intrabars succeed without conflicts."""
    import textwrap

    from tests.unit.chart.test_pine_engine import SYMINFO, Collector, columns, project, run
    from tests.unit.chart.test_pine_requests import OWN, Supplier, grouped, history_of, market

    crash_script = textwrap.dedent(
        '''
        """@pyne"""
        from pynecore.lib import close, plot, request, script

        def _boom(idx):
            print("0")
            items = [10.0, 20.0, 30.0]
            return items[idx]

        @script.indicator("CrashSec")
        def main():
            val = request.security("OKX:ETHUSDT", "15", _boom(1.5))
            plot(val, "val")
            plot(close, "own")
        '''
    )

    live_script = textwrap.dedent(
        '''
        """@pyne"""
        from pynecore.lib import array, close, na, plot, request, script, syminfo, volume

        @script.indicator("LiveGen")
        def main():
            other = request.security("OKX:ETHUSDT", "15", close)
            vols = request.security_lower_tf(syminfo.tickerid, "1", volume)
            plot(other, "other")
            plot(array.sum(vols) if array.size(vols) > 0 else na, "ivol")
            plot(close, "own")
        '''
    )

    async def main() -> None:
        minutes = market()
        chart = grouped(minutes[OWN], 5)
        history_len = 60
        engine = PineEngine(tmp_path / "logs")
        try:
            Supplier(engine, minutes, history_len * 5)
            engine.set_series("s", {**SYMINFO, "period": "5"}, columns(chart[:history_len]), None)

            # Part A: Real crashing security child writes & consumes isolated crash file, never retries deterministic bug.
            crash_def = project(tmp_path / "crash_sec", {"main.py": crash_script})
            crash_col = Collector()
            crash_inst = await engine.attach("s", crash_def, {}, crash_col)
            await crash_col.wait(1)
            err = crash_col.items[0]
            assert err["op"] == "error" and err["code"] == "script_error", err
            assert "TypeError: list indices must be integers or slices, not float" in err["message"], err
            assert "(main.py:" in err["message"], err
            assert "Security process" not in err["message"] and "— 0" not in err["message"], err
            assert isinstance(err["line"], int) and err["line"] > 0, err
            assert crash_inst.sec_crash_retries == 0
            assert crash_inst.run == 1
            engine.detach(crash_inst, crash_col)

            # smoke() on the same crashing script also enriches the real security child traceback without leaking files.
            smoke_res = await engine.smoke(crash_def, timeout=30.0)
            assert "error" in smoke_res, smoke_res
            assert "TypeError: list indices must be integers or slices, not float" in smoke_res["error"], smoke_res
            assert "Security process" not in smoke_res["error"], smoke_res
            assert isinstance(smoke_res.get("line"), int) and smoke_res["line"] > 0, smoke_res
            leaked_crashes = list((tmp_path / "feeds").rglob("_crashes/*.json"))
            assert leaked_crashes == []

            # Part B: Live ticks + real immutable generation replacement (gen 1 -> gen 2) with security child + intrabars.
            live_def = project(tmp_path / "live_gen", {"main.py": live_script})
            live_col = Collector()
            await engine.attach("s", live_def, {}, live_col)
            await live_col.wait(1)
            assert live_col.items[0]["op"] == "replace", live_col.items[0]

            # Step one live closed bar + secondary forming/closed ticks on gen 1.
            for m in range(history_len * 5, (history_len + 1) * 5):
                engine.secondary_bar((OWN, "1"), minutes[OWN][m], True)
            end_m = (history_len + 1) * 5
            engine.secondary_bar(("OKX:ETHUSDT", "15"), grouped(minutes["OKX:ETHUSDT"], 15, end_m)[-1], False)
            engine.bar("s", chart[history_len], True)
            await live_col.wait(2)
            assert live_col.items[1]["op"] == "append", live_col.items[1]

            # Replace secondary feed (gen 1 -> gen 2) while child is live -> clean replace, zero errors, .g2.jsonl written.
            before_count = len(live_col.items)
            engine.set_secondary(
                ("OKX:ETHUSDT", "15"),
                columns(history_of(minutes, "OKX:ETHUSDT", "15", (history_len + 3) * 5)),
                None,
            )
            await engine.secondaries[("OKX:ETHUSDT", "15")]["writing"]
            while not any(item["op"] == "replace" for item in live_col.items[before_count:]):
                assert not any(item["op"] == "error" for item in live_col.items), live_col.items
                live_col.event.clear()
                await asyncio.wait_for(live_col.event.wait(), 60)
            assert not any(item["op"] == "error" for item in live_col.items), live_col.items
            gen2_files = list((tmp_path / "feeds").rglob("*.g2.jsonl"))
            assert len(gen2_files) >= 1
        finally:
            await engine.close()

    run(main())
