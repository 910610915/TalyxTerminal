"""A job run in its own process: a channel folder a failed run left behind does not stop the next one. And a model run says how far its data is while
its check fetches it."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

from modules.quant.backend import model_runs as R
from modules.quant.backend.factor_engine import FactorEngine
from tests.unit.quant_runtime_fakes import adapt


def _platform(started):
    async def start(launch):
        started.append(launch)
        channel = Path(launch["channel"]["directory"])
        assert not channel.exists(), "The code channel directory must not exist; the platform creates it for this run"
        channel.mkdir(parents=True)  # the platform makes it for the run
        (Path(launch["cwd"]) / "answer.json").write_text(json.dumps({"ok": True, "checks": []}), encoding="utf-8")
        return {"id": "lease"}

    async def status(_args):
        return {"running": False}

    async def nothing(_args):
        return {}
    return SimpleNamespace(execution=SimpleNamespace(start=start, status=status, wait=nothing), leases=SimpleNamespace(close=nothing),
                           python_env=SimpleNamespace(acquire=nothing, release=nothing))


def _engine(started):
    async def environment(_publish):
        return {"interpreterPath": "python", "preparationId": "p1"}
    engine = object.__new__(FactorEngine)
    engine.ctx = adapt(SimpleNamespace(platform=_platform(started)))
    engine.packages = SimpleNamespace(research_environment=environment)
    return engine


def test_a_channel_folder_a_failed_run_left_behind_does_not_stop_the_next(tmp_path):
    started = []
    engine = _engine(started)
    output = tmp_path / "output"
    (output / "channel").mkdir(parents=True)
    (output / "channel" / "leftover").write_text("x", encoding="utf-8")
    job = {"output": str(output)}
    for _ in range(2):  # the second run finds the first one's channel as well
        answer = asyncio.run(engine.run_once(job, tmp_path / "engine", context={}))
        assert answer["ok"] is True
    assert len(started) == 2


def test_a_run_says_how_far_its_data_is_while_the_check_fetches_it(tmp_path):
    """Fetching new bars for hundreds of names took minutes under a bare "Checking": the runs show the data step with its count, then the check again."""

    from talyx_sdk import ContractError
    records = {"r1": {"id": "r1", "state": "preparing", "stage": "check", "progress": {}}}
    seen = []
    runs = object.__new__(R.ModelRuns)
    runs.read = lambda identity: records[identity]
    runs.update = lambda identity, **changes: (records[identity].update(changes), seen.append(copy.deepcopy(changes)))
    runs.end_checking = lambda identities, made: asyncio.sleep(0)
    runs.check_failure = lambda identity, failure: failure
    runs.tasks = {}

    async def check(report):
        report([{"result": "fetched"}, {"result": None}], "prices", 120, {"total": 503, "waitingFor": None})
        report(rows=[], stage="facts", done=164, progress={"total": 637, "step": "shares", "providers": ["Baostock"],
                                                            "nextStep": "readShares", "activity": "600519.SH · 2023Q2"})
        report([], "ready")
        raise ContractError("unavailable", "stop here")
    asyncio.run(runs.check_then_queue(check, ["r1"]))
    assert seen[0] == {"stage": "data", "progress": {"stage": "prices", "done": 120, "total": 503, "waitingFor": None}}
    assert seen[1]["progress"] == {"stage": "facts", "step": "shares", "providers": ["Baostock"], "nextStep": "readShares",
                                   "done": 164, "total": 637, "waitingFor": None, "activity": "600519.SH · 2023Q2"}
    assert seen[-1] == {"stage": "check", "progress": {}}


def test_a_check_waiting_behind_another_fetch_of_its_data_hears_how_far_that_one_is(tmp_path, monkeypatch):
    """A model's check behind the page's check (or the library's update) of the same data said only "checking..." until that fetch ended: every
    caller asking for one freeze hears the preparation's progress."""
    from modules.quant.backend.factor_data import FactorData
    data = FactorData(None, tmp_path / "data", None, None, clock=lambda: 100.)
    gate = asyncio.Event()

    async def resolve(settings):
        return settings

    async def prepare(key, settings, report, directory, calendars="one", facts=True):
        report([{"result": None}] * 3, "prices", 1, {"total": 585, "waitingFor": "Yahoo"})
        await gate.wait()
        directory.mkdir()
        return {"key": key, "fingerprint": "r1", "frozenAt": 100000, "how": "full"}
    monkeypatch.setattr(data, "resolve", resolve)
    monkeypatch.setattr(data, "key", lambda settings, calendars, facts=True: "same-selection")
    monkeypatch.setattr(data, "_prepare", prepare)
    monkeypatch.setattr(data, "unchanged", lambda ready: asyncio.sleep(0, True))
    first, second = [], []

    async def both():
        fetching = asyncio.create_task(data.prepare({}, report=lambda *args: first.append(args)))
        await asyncio.sleep(0)
        waiting = asyncio.create_task(data.prepare({}, report=lambda *args: second.append(args)))
        await asyncio.sleep(.01)
        before = list(second)
        gate.set()
        await asyncio.gather(fetching, waiting)
        return before
    heard = asyncio.run(both())
    assert first and heard == first  # the waiting check heard the fetch it waits behind
    assert not data.listening


def test_the_pages_check_says_how_far_its_data_is(monkeypatch):
    """The check the page asks for (no run of its own) tells the page through model_check_progress."""
    from talyx_sdk import ContractError
    published = []
    runs = object.__new__(R.ModelRuns)
    runs.model = lambda object_id: {"id": object_id, "workspaceId": "ws", "settings": {"data": {}}}
    runs.store = None
    runs.ctx = SimpleNamespace(publish=lambda event, payload: published.append((event, payload)))

    async def prepare(data, report=None):
        report([{"result": "fetched"}, {"result": None}], "prices", 120, {"total": 503, "waitingFor": "Yahoo"})
        raise ContractError("unavailable", "stop here")

    async def calendar_items(data):
        return None
    runs.data = SimpleNamespace(prepare=prepare, calendar_items=calendar_items)
    monkeypatch.setattr(R.P, "values_of", lambda store, obj, params: {})
    monkeypatch.setattr(R.P, "data_ready", lambda data: None)
    monkeypatch.setattr(R.P, "expand", lambda params, vary: [{"params": {}, "values": {}}])
    monkeypatch.setattr(R, "resolve_until", lambda ctx, data, instruments=None: asyncio.sleep(0, data))
    try:
        asyncio.run(runs.check("m1"))
    except ContractError:
        pass
    assert published == [("model_check_progress", {"objectId": "m1", "workspaceId": "ws",
                                                   "data": {"stage": "prices", "done": 120, "total": 503, "waitingFor": "Yahoo"}})]


def test_share_fetch_reports_completed_names_and_source_before_local_read(tmp_path, monkeypatch):
    from modules.quant.backend import factor_data

    async def describe(_ctx, _instruments, *, field_sources):
        field_sources["shares"] = {"Baostock"}
        return {"fields": [{"key": "industry", "basis": None}, {"key": "shares", "basis": "available"}]}

    async def fetch(_ctx, _name, _request, *, progress):
        for done in (1, 2):
            progress({"done": done, "total": 2, "providers": ["Baostock"], "activity": "600000.SH"})
        return {"failures": []}

    async def read(_ctx, _request):
        return {"rows": [], "coverage": []}

    monkeypatch.setattr(factor_data.research_inputs, "describe", describe)
    monkeypatch.setattr(factor_data, "run_task", fetch)
    monkeypatch.setattr(factor_data.research_inputs, "read_pages", read)
    data = factor_data.FactorData(None, tmp_path, None, None)
    names = [{"assetClass": "equity", "instrumentId": name} for name in ("A", "B")]
    rows = [{"ticker": name["instrumentId"]} for name in names]
    reports = []
    asyncio.run(data._facts(names, rows, rows, tmp_path, 0, 1000, False, "D",
                            lambda _, stage, done, event: reports.append((event["step"], done, event))))
    downloads = [(done, event) for step, done, event in reports if step == "shares"]
    assert [done for done, _ in downloads] == [0, 1, 2]
    assert all(event["providers"] == ["Baostock"] and event["nextStep"] == "readShares" for _, event in downloads)
    assert reports[-1][:2] == ("readShares", 2)
