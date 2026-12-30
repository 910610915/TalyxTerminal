"""Exercise the actual queue, subprocess, package environment, and immutable run directories."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from talyx_sdk import ContractError
from talyx_sdk.uv import Environments

from modules.quant.backend import run_flow
from tests.unit.test_quant_b2_strategy_adapter import _make_us_stock_data, _seed_freeze
from tests.unit.test_quant_edit_protection import research


def _wheel(folder):
    name = "local_quant_probe"
    wheel = folder / f"{name}-1.0-py3-none-any.whl"
    metadata = f"{name}-1.0.dist-info"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(name + ".py", "VALUE = 5\n")
        archive.writestr(metadata + "/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
        archive.writestr(metadata + "/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(metadata + "/RECORD", "".join(path + ",,\n" for path in archive.namelist()))
    return name + " @ " + wheel.as_uri()


def _strategy(app, source, *, workspace="A", **settings):
    md, _ = _make_us_stock_data(n_bars=60, n_syms=1)
    fid = _seed_freeze(app.freeze_store, md, asset_class="equity", market="US")
    return app.store.create({"kind": "strategy", "name": "Probe", "code": source,
                             "data": {"freezeId": fid, "timeframe": "1d"}, **settings},
                            workspace_id=workspace)


async def _wait_for(check):
    async with asyncio.timeout(40):
        while not check():
            await asyncio.sleep(0.025)


@pytest.mark.slow
def test_actual_overlay_and_queue_lock_project_common_and_callback_parameters(tmp_path):
    async def scenario():
        with research(tmp_path) as app:
            app.ctx.environments = Environments(tmp_path / "environments")
            assert importlib.util.find_spec("local_quant_probe") is None
            status = await app.packages.install(mode="replace_requirements", requirements=[_wheel(tmp_path)])
            interpreter = status["interpreterPath"]
            assert status["mode"] == "overlay" and interpreter != sys.executable
            log = tmp_path / "seen.txt"
            source = f"""
import sys
from pathlib import Path
import talyx_quant as q
import local_quant_probe, sibling, shared_value
def value():
    return q.param("amount", 0)
TOP = value()
class Strategy:
    def on_start(self, ctx):
        assert value() == TOP and TOP in (7, 9)
        assert sys.executable == {interpreter!r}
        with Path({str(log)!r}).open("a") as stream:
            print(shared_value.VALUE, sibling.VALUE, local_quant_probe.VALUE, TOP, file=stream)
    def on_bars(self, ctx, bars):
        assert value() == TOP
"""
            obj = _strategy(app, source, params={"amount": 7})
            helper = Path(obj["directory"]) / "sibling.py"
            common = app.common.root / "shared_value.py"
            helper.write_text("VALUE = 1\n", encoding="utf-8")
            common.write_text("VALUE = 11\n", encoding="utf-8")
            handler = app.ctx.handlers["start_run"]
            async with app.queue.slot(owner="busy", label="busy", memory=app.queue.budget, interactive=False):
                work = asyncio.create_task(handler({"objectId": obj["id"]}, None))
                await _wait_for(lambda: app.queue.waiting)
                queued, = app.run_store.list_for_object(obj["id"])
                assert queued["state"] == "queued"
                common.write_text("VALUE = 223\n", encoding="utf-8")
                helper.write_text("VALUE = 2\n", encoding="utf-8")
            result = await work
            assert result["state"] == "completed"
            assert log.read_text().splitlines() == ["11 1 5 7"]
            await handler({"mode": "single", "objectId": obj["id"]}, None)
            assert log.read_text().splitlines()[-1] == "223 2 5 7"
            prep = queued["environment"]["preparationId"]
            await app.packages.install(mode="replace_requirements", requirements=[])
            assert app.packages.active_interpreter() == sys.executable
            sweep = await handler({"mode": "sweep", "objectId": obj["id"], "ofRunId": result["runId"],
                                   "axes": [{"name": "amount", "values": [7, 9]}]}, None)
            assert sweep["state"] == "completed"
            assert set(log.read_text().splitlines()[-2:]) == {"11 1 5 7", "11 1 5 9"}
            assert importlib.util.find_spec("local_quant_probe") is None
            assert "quant-run:" + result["runId"] in app.ctx.environments.holders(prep)
            app.run_store.delete(result["runId"], library_store=app.library.store, freeze_store=app.freeze_store)
            assert "quant-run:" + result["runId"] not in app.ctx.environments.holders(prep)

    asyncio.run(scenario())


def test_queue_cancel_preparation_failure_and_restart_release_links(tmp_path):
    async def scenario():
        with research(tmp_path) as app:
            obj = app.store.create({"kind": "strategy", "data": {"freezeId": "frz_absent"}}, workspace_id="A")
            start = app.ctx.handlers["start_run"]
            call = SimpleNamespace(task_id="queue-task", progress=lambda _value: None)
            async with app.queue.slot(owner="busy", label="busy", memory=app.queue.budget, interactive=False):
                task = asyncio.create_task(start({"objectId": obj["id"]}, call))
                await _wait_for(lambda: app.queue.waiting)
                key = app.task_links.run_for_task("queue-task")
                assert key and app.task_links.task_for_run(key) == "queue-task"
                cancelled = await app.ctx.handlers["manage_run"]({"op": "cancel", "runId": key}, None)
                assert cancelled["state"] == "cancelled" and task.cancelled()
                assert not app.queue.waiting
                assert app.task_links.run_for_task("queue-task") is None and app.task_links.task_for_run(key) is None
            with pytest.raises(ContractError) as preparation:
                await start({"objectId": obj["id"]}, call)
            failed = app.run_store.list_for_object(obj["id"])[0]
            assert failed["state"] == "failed" and failed["endedAt"] >= failed["startedAt"]
            assert failed["error"] == preparation.value.to_dict()
            assert failed["error"]["execution"] == "failed"
            assert not app.queue.running and not app.run_store.jobs.active
            stale = app.run_store.jobs._admit(app.registry.get("strategy"), "single", {}, obj, app, None)
            assert stale["state"] == run_flow.QUEUED
        with research(tmp_path) as app:
            assert app.run_store.get(stale["id"])["state"] == run_flow.INTERRUPTED
            assert not app.library.store.owner_refs(stale["id"])

    asyncio.run(scenario())


def test_worker_failure_reports_started_task_and_possible_effects(tmp_path):
    with research(tmp_path) as app:
        marker = tmp_path / "entered"
        obj = _strategy(app, f"""
from pathlib import Path
class Strategy:
    def on_start(self, ctx):
        Path({str(marker)!r}).touch()
        raise TypeError('strategy callback')
""")
        start = app.ctx.handlers["start_run"]
        with pytest.raises(ContractError, match="strategy callback") as result:
            asyncio.run(start({"objectId": obj["id"], "mode": "single"}, None))
        assert marker.is_file()
        failed, = app.run_store.list_for_object(obj["id"])
        assert failed["state"] == "failed"
        assert failed["error"] == result.value.to_dict()
        assert failed["error"]["execution"] == "failed"
        assert failed["error"]["effects"] == "may_have_occurred"
        summary = asyncio.run(app.ctx.handlers["read_run"]({"runId": failed["id"], "part": "summary"}, None))
        assert summary["error"] == failed["error"] and not summary["reportBuilt"]


@pytest.mark.slow
def test_cancel_stops_actual_python_and_its_child_before_reporting_terminal(tmp_path):
    async def scenario():
        with research(tmp_path) as app:
            marker = tmp_path / "marker"
            child = f"from pathlib import Path\nimport time\nwhile True:\n Path({str(marker)!r}).write_text(str(time.time()))\n time.sleep(.05)"
            obj = _strategy(app, f"""
import sys, subprocess, time
class Strategy:
    def on_start(self, ctx):
        proc = subprocess.Popen([sys.executable, '-B', '-c', {child!r}])
        time.sleep(180)
""")
            start = app.ctx.handlers["start_run"]
            call = SimpleNamespace(task_id="running", progress=lambda _value: None)
            task = asyncio.create_task(start({"objectId": obj["id"]}, call))
            await _wait_for(lambda: marker.is_file() or task.done())
            if task.done():
                await task
            key = app.task_links.run_for_task("running")
            assert app.run_store.get(key)["state"] == run_flow.RUNNING
            await app.run_store.jobs.stop_workspace("B")
            assert not task.done()
            await asyncio.wait_for(app.run_store.jobs.stop_workspace("A"), timeout=5)
            assert task.cancelled() and app.run_store.get(key)["state"] == run_flow.CANCELLED
            value = marker.read_bytes()
            await asyncio.sleep(.25)
            assert value == marker.read_bytes()
            assert not app.task_links.run_for_task("running") and not app.task_links.task_for_run(key)
            assert not app.queue.running and not app.run_store.jobs.active and not list(app.run_store.jobs.scratch.iterdir())
            assert not app.freeze_store.active_ref_ids() and not app.freeze_store.leased_ids()

    asyncio.run(scenario())


def test_expand_cell_is_crash_idempotent_when_tables_already_exist(tmp_path, monkeypatch):
    import json

    import pandas as pd

    from modules.quant.backend import execution as exec_mod

    async def scenario():
        with research(tmp_path) as app:
            obj = _strategy(app, "class Strategy: pass")
            jobs = app.run_store.jobs
            run = jobs._admit(app.registry.get("strategy"), "sweep", {"axes": [{"name": "a", "values": [1]}]}, obj, app, None)
            run = app.run_store.update(run["id"], state=run_flow.COMPLETED)
            cell_dir = app.run_store.cell_dir(run["id"], 0)
            (cell_dir / "tables").mkdir(parents=True)
            # Simulate a crashed prior expand_cell that wrote tables (and a stale file) before report.json,
            # alongside another completed cell analysis (monte_carlo.json).
            pd.DataFrame({"equity": [1.0]}).to_parquet(cell_dir / "tables" / "daily.parquet")
            (cell_dir / "tables" / "stale.parquet").write_bytes(b"stale")
            (cell_dir / "monte_carlo.json").write_text('{"keep": true}', encoding="utf-8")

            attempt = 0

            async def fake_launch(work, executable, call, *_args, **_kwargs):
                nonlocal attempt
                attempt += 1
                built = work / "outputs" / run["id"] / "cells" / "0"
                (built / "tables").mkdir(parents=True)
                pd.DataFrame({"equity": [float(attempt * 10)]}).to_parquet(built / "tables" / "daily.parquet")
                (built / "report.json").write_text(json.dumps({"attempt": attempt}), encoding="utf-8")
                return {"expanded": True, "attempt": attempt}

            monkeypatch.setattr(exec_mod, "_launch", fake_launch)
            # First retry recovers from existing tables without report.json; second re-expansion replaces both cleanly.
            for expected in (1, 2):
                res = await jobs.analyze("expand_cell", {"cell": 0}, run, app, None)
                assert res == {"expanded": True, "attempt": expected}
                assert json.loads((cell_dir / "report.json").read_text(encoding="utf-8")) == {"attempt": expected}
                assert pd.read_parquet(cell_dir / "tables" / "daily.parquet")["equity"].tolist() == [float(expected * 10)]
                assert not (cell_dir / "tables" / "stale.parquet").exists()
                assert json.loads((cell_dir / "monte_carlo.json").read_text(encoding="utf-8")) == {"keep": True}

    asyncio.run(scenario())


def test_actual_quant_parameters_ignore_other_choice_functions_and_preserve_types():
    from modules.quant.backend.object_params import project_parameters

    values, errors = project_parameters(None, "strategy.py", """
import numpy as np
import talyx_quant as q
np.random.choice([1, 2])
q.choice("period", 10, [10, 20])
q.table("cost", [{"venue": "A", "rate": 1.5}])
""")
    assert not errors
    assert values[0]["type"] == "choice" and values[0]["options"][1]["value"] == 20
    assert values[1]["type"] == "table" and values[1]["default"] == [{"venue": "A", "rate": 1.5}]



@pytest.mark.slow
def test_signal_allocation_and_version_rerun_use_saved_overlay_after_workspace_deletion(tmp_path):
    from modules.quant.backend.development_support import SourceLanguage
    from modules.quant.backend.workspace import delete_workspace
    from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

    async def scenario():
        with research(tmp_path) as app:
            app.ctx.environments = Environments(tmp_path / "environments")
            installed = await app.packages.install(mode="replace_requirements", requirements=[_wheel(tmp_path)])
            bars, info = _make_bars_and_info(n_days=120)
            fid = app.freeze_store.write_freeze(fingerprint_payload={"test": "env"}, timeframe="1d",
                start_date=info["coverage"]["start"], end_date=info["coverage"]["end"], bars=bars, info=info)["freezeId"]
            shared = app.common.root / "shared.py"
            shared.write_text("VALUE = 11", encoding="utf-8")
            prefix = """
import talyx_quant as q
import sibling, shared, local_quant_probe
assert shared.VALUE == 11 and sibling.VALUE == 10 and local_quant_probe.VALUE == 5
TOP = q.choice('period', 3, [3, 5])
assert TOP == 5
"""
            for kind, code, params in (
                ("signal", "def compute(data):\n    return data.close.pct_change(TOP)\n", {}),
                ("allocation", "def weights(r, p, ctx=None):\n    return r.std() / r.std().sum()\n",
                 {"benchmark": "S00 100%", "lookback": 40, "frequency": "monthly",
                  "pool": [{"ticker": c, "group": "Stocks"} for c in ("S00", "S01", "S02")]}),
            ):
                obj = app.store.create({"kind": kind, "mode": "code", "data": {"freezeId": fid},
                    "params": {**params, "period": 5}, "code": prefix + code,
                    "run": {"filters": {"newListingDays": 0, "illiquidPercentile": 0.0}}}, workspace_id="A")
                (Path(obj["directory"]) / "sibling.py").write_text("VALUE = 10", encoding="utf-8")
                language = SourceLanguage(app.ctx, app.records, app.store, app.common, app.packages)
                result = await language.invoke({"capability": "language",
                    "project": {"projectId": kind, "rootPath": obj["directory"]}}, None)
                assert result["environment"]["python"]["interpreterPath"] == installed["interpreterPath"]
                result = await app.ctx.handlers["start_run"]({"objectId": obj["id"]}, None)
                assert result["state"] == "completed"
                assert result["editableObjectId"] == obj["id"] and result["workspaceId"] == "A"
                if kind == "signal":
                    publish = {"source": "from_run", "runId": result["runId"], "requestId": "same", "name": "Published"}
                    first = await app.ctx.handlers["publish_snapshot"](publish, None)
                    assert await app.ctx.handlers["publish_snapshot"](publish, None) == first
                    assert len(app.library.store.list_versions(first["itemId"])) == 1
            await app.packages.install(mode="replace_requirements", requirements=[])
            shared.write_text("VALUE = 223", encoding="utf-8")
            delete_workspace(app.records, app.library, "A", False, freeze_store=app.freeze_store, jobs=app.run_store.jobs)
            app.ctx._ws = "B"
            rerun = await app.ctx.handlers["publish_snapshot"](
                {"source": "rerun", "itemId": first["itemId"], "baseVersionId": first["versionId"]}, None)
            assert rerun["version"] == 2 and rerun["runId"] != first["runId"]
            record = app.run_store.get(rerun["runId"])
            assert record["workspaceId"] == "B" and record["state"] == "completed"
            assert record["environment"]["interpreterPath"] == installed["interpreterPath"]
            assert importlib.util.find_spec("local_quant_probe") is None
            rid = record["id"]
            assert not app.records.list("qobject")
            summary = await app.ctx.handlers["read_run"]({"runId": rid}, None)
            assert summary["workspaceId"] == "B" and summary["editableObjectId"] is None
            assert summary["summary"]["openTarget"]["objectId"] == f"run:{rid}"
            report = await app.ctx.handlers["read_run"]({"runId": rid, "part": "results"}, None)
            assert report["data"]["sections"]["returns"]
            item = await app.library.read_library({"itemId": first["itemId"]})
            assert item["selectedVersion"]["runId"] == rid and item["selectedVersion"]["runAvailable"]
            with pytest.raises(ContractError, match="no editable project"):
                await app.ctx.handlers["manage_run"]({"op": "apply", "runId": rid}, None)
            review = {"kind": "notebook", "fromRun": {"runId": rid}}
            notebook = await app.ctx.handlers["create_object"](review, None)
            saved = app.store.get(notebook["objectId"])
            assert saved["workspaceId"] == "B" and saved["settings"]["fromRun"]["runId"] == rid
            app.ctx._ws = "C"
            item = await app.library.read_library({"itemId": first["itemId"]})
            assert not item["selectedVersion"]["runAvailable"]
            with pytest.raises(ContractError, match="review in the run"):
                await app.ctx.handlers["create_object"](review, None)

    asyncio.run(scenario())


@pytest.mark.slow
def test_code_pool_runs_in_timestamp_order_and_uses_member_ids(tmp_path):
    from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

    async def scenario():
        with research(tmp_path) as app:
            bars, info = _make_bars_and_info(n_days=70)
            import pandas as pd

            bars["sessionDate"] = pd.to_datetime(bars["label"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
            info["members"] = None
            for item in info["instruments"]:
                item.update(dayStart="00:00", venueId="US", codes=[], identityVersion=1)
            fid = app.freeze_store.write_freeze(fingerprint_payload={"byCode": True}, timeframe="1d",
                start_date=info["coverage"]["start"], end_date=info["coverage"]["end"], bars=bars, info=info)["freezeId"]
            code = """
last = None
def select_universe(as_of, candidates):
    global last
    assert last is None or as_of > last
    last = as_of
    assert all(item["knownAt"] <= int(as_of.timestamp() * 1000) for item in candidates)
    return [item["instrumentId"] for item in candidates if item["symbol"] != "S01"]
"""
            actions = app.ctx.handlers
            obj = await actions["create_object"]({"kind": "signal", "formula": "$close", "universeCode": code,
                "run": {"filters": {"newListingDays": 0, "illiquidPercentile": 0.0}},
                "data": {"universe": "code", "freezeId": fid, "candidates": {"symbols": ["US:S00"]}}}, None)
            checked = await actions["validate_object"]({"mode": "universe", "objectId": obj["objectId"]}, None)
            assert checked["valid"]
            result = await actions["start_run"]({"objectId": obj["objectId"]}, None)
            folder = app.run_store.run_dir(result["runId"])
            assert (folder / "membership.npz").is_file()
            from modules.quant.backend.code_universe import membership

            mask = membership(folder, [int(bars["closeAt"].min())], ["US:S00", "US:S01"])
            assert mask.tolist() == [[True, False]]
            assert result["state"] == "completed"

    asyncio.run(scenario())



def test_publication_recovers_commit_after_lost_receipt_without_repeating_event(tmp_path, monkeypatch):
    import pandas as pd

    with research(tmp_path) as app:
        obj = app.store.create({"kind": "signal"}, workspace_id="A")
        run = app.run_store.create_record(object_record=obj, run_kind="single", settings=obj["settings"])
        app.run_store.update(run["id"], state="completed")
        folder = app.run_store.run_dir(run["id"]) / "tables"
        folder.mkdir()
        pd.DataFrame({"date": ["2022-01-01"], "instrument": ["US:AAA"], "value": [1.0],
                      "availableAt": ["2022-01-01T12:00:00Z"]}).to_parquet(folder / "values.parquet")
        args = {"source": "from_run", "runId": run["id"], "requestId": "lost", "name": "test"}
        emit = app.library._emit_changed

        def disconnect(*values, **options):
            emit(*values, **options)
            raise ConnectionError("lost")

        with monkeypatch.context() as patch:
            patch.setattr(app.library, "_emit_changed", disconnect)
            with pytest.raises(ConnectionError, match="lost"):
                asyncio.run(app.ctx.handlers["publish_snapshot"](args, None))
    with research(tmp_path) as app:
        result = asyncio.run(app.ctx.handlers["publish_snapshot"](args, None))
        assert result["version"] == 1 and result["runId"] == run["id"]
        assert len(app.library.store.list_versions(result["itemId"])) == 1
        assert app.records.db.execute("SELECT count(*) FROM quant_trigger_facts WHERE event_id LIKE 'snapshot:%'").fetchone()[0] == 1
        with pytest.raises(ContractError):
            asyncio.run(app.ctx.handlers["publish_snapshot"]({**args, "name": "different"}, None))


def test_queued_analysis_protects_input_until_cancelled(tmp_path):
    import pandas as pd

    async def scenario():
        with research(tmp_path) as app:
            obj = _strategy(app, "class Strategy: pass")
            version = app.library.publish_from_frame(
                kind="signal", name="probe", source_kind="run", workspace_id="A",
                values=pd.DataFrame({"date": ["2024-01-01"], "instrument": ["US:AAA"], "value": [1.0],
                                     "availableAt": ["2024-01-01T22:00:00Z"]}),
            )["versionId"]
            jobs = app.run_store.jobs
            run = jobs._admit(app.registry.get("strategy"), "single", {}, obj, app, None)
            run = app.run_store.update(run["id"], state="completed", bindings=[(version, "signal")])
            async with app.queue.slot(owner="busy", label="busy", memory=app.queue.budget, interactive=False):
                task = asyncio.create_task(jobs.analyze("lookahead", {}, run, app, None))
                await _wait_for(lambda: app.queue.waiting or task.done())
                if task.done():
                    await task
                refs, impact = app.library.deletions.preview(version, "A", None)
                assert impact["blocked"] and refs[0]["ownerKind"] == "run_pending"
                with pytest.raises(ContractError, match="references"):
                    app.library.delete_version(version)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert not app.library.store.version_refs(version)

    asyncio.run(scenario())


def test_publication_rolls_back_values_and_freeze_on_failure(tmp_path, monkeypatch):
    import pandas as pd

    with research(tmp_path) as app:
        obj = _strategy(app, "class Strategy: pass")
        jobs = app.run_store.jobs
        run = jobs._admit(app.registry.get("strategy"), "single", {}, obj, app, None)
        fid = obj["settings"]["data"]["freezeId"]
        app.run_store.update(run["id"], state="completed", freezeId=fid)
        source = app.run_store.run_dir(run["id"]) / "source"
        values = pd.DataFrame({"date": ["2024-01-01"], "value": [.03], "availableAt": ["2024-01-01T22:00:00Z"]})

        def fail(*args, **kwargs):
            assert fid in app.freeze_store.active_ref_ids()
            raise OSError("disk full")

        monkeypatch.setattr(app.records.triggers, "record_snapshot_published", fail)
        with pytest.raises(OSError, match="disk full"):
            app.library.publish_from_frame(kind="strategy_returns", name="probe", values=values, source_kind="strategy_run",
                workspace_id="A", object_id=obj["id"], run_id=run["id"], freeze_id=fid, source_dir=source,
                currency="USD", calendar_id="XNYS", net_of_cost=True)
        assert not app.library.store.list_items()
        assert not app.freeze_store.active_ref_ids()
        assert not list(app.library.store.values_root.iterdir())


@pytest.mark.slow
def test_every_sweep_cell_failed_and_commit_wins_late_cancellation(tmp_path, monkeypatch):
    async def scenario():
        with research(tmp_path) as app:
            bad = _strategy(app, "import talyx_quant as q\nx = q.param('x', 1)\n"
                            "class Strategy:\n    def on_start(self, ctx):\n        raise ValueError('bad')\n")
            start = app.ctx.handlers["start_run"]
            with pytest.raises(ContractError):
                await start({"objectId": bad["id"], "mode": "sweep",
                             "axes": [{"name": "x", "values": [1, 2]}]}, None)
            failed, = app.run_store.list_for_object(bad["id"])
            assert failed["state"] == "failed" and not app.freeze_store.active_ref_ids()
            assert not app.queue.running and not app.run_store.jobs.active
            good = _strategy(app, "class Strategy:\n    def on_bars(self, ctx, bars): pass\n")
            notifying = asyncio.Event()

            async def notify(*args):
                notifying.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(app.notifications, "long_run", notify)
            task = asyncio.create_task(start({"objectId": good["id"]}, None))
            await _wait_for(lambda: notifying.is_set() or task.done())
            task.cancel()
            result = await task
            assert result["state"] == "completed"
            assert app.run_store.get(result["runId"])["state"] == "completed"
            assert (app.run_store.run_dir(result["runId"]) / "report.json").is_file()

    asyncio.run(scenario())
