"""The SDK's uv tool: environments are named by what they are made of, one with a holder is never pruned, and one deleted since is
prepared again."""
import asyncio
import json
import os
import shutil

from talyx_sdk.uv import Environments


def _completed(environments: Environments, lock: str) -> str:
    async def submit():
        environments.uv = None   # no real preparation: it fails at once, then the record is marked completed by hand
        state = environments.submit(python_version="3.13", requirements_lock=lock, verify_imports=["json"])
        await asyncio.gather(*environments.running.values(), return_exceptions=True)
        return state["preparationId"]
    identity = asyncio.run(submit())
    path = environments._record_path(identity)
    record = json.loads(path.read_text())
    record.update(state="completed", updatedAt=0)
    path.write_text(json.dumps(record))
    interpreter = environments.root / identity[4:24] / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()
    return identity


def test_the_same_lock_is_the_same_environment(tmp_path):
    environments = Environments(tmp_path)

    async def twice():
        environments.uv = None
        first = environments.submit(python_version="3.13", requirements_lock="a==1\n", verify_imports=["a"])
        await asyncio.gather(*environments.running.values(), return_exceptions=True)
        second = environments.submit(python_version="3.13", requirements_lock="a==1\n", verify_imports=["a"])
        return first, second
    first, second = asyncio.run(twice())
    assert first["preparationId"] == second["preparationId"] and second["duplicate"]
    assert environments.get(first["preparationId"])["state"] == "failed"   # no uv here: says so instead of hanging


def test_held_environments_survive_pruning(tmp_path):
    environments = Environments(tmp_path)
    kept, dropped = _completed(environments, "a==1\n"), _completed(environments, "b==1\n")
    environments.hold(kept, "quant:library-version:v1")
    assert environments.prune(min_age_days=0) == [dropped]
    assert environments.get(kept)["state"] == "completed"
    environments.release(kept, "quant:library-version:v1")
    assert environments.prune(min_age_days=0) == [kept]


def test_an_environment_deleted_since_it_was_made_is_prepared_again(tmp_path):
    environments = Environments(tmp_path)
    identity = _completed(environments, "a==1\n")
    shutil.rmtree(environments.root / identity[4:24])
    assert environments.get(identity)["state"] == "missing" and environments.get(identity)["interpreterPath"] is None

    async def again():
        environments.uv = None
        state = environments.submit(python_version="3.13", requirements_lock="a==1\n", verify_imports=["json"])
        await asyncio.gather(*environments.running.values(), return_exceptions=True)
        return state
    state = asyncio.run(again())
    assert state["duplicate"] and state["state"] in {"queued", "running"}
    assert environments.get(identity)["attempt"] == 2   # prepared again (no uv here, so this attempt fails at once)
