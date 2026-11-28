"""An environment a run or a library version was made in, whose folder has been deleted since, is prepared again when it is used: the
library's updates and checks, a strategy's frozen model and a run of an earlier run get it back instead of "no longer available"."""
import asyncio
import os
import shutil
from types import SimpleNamespace

import pytest
from talyx_sdk.uv import Environments

from modules.quant.backend.library import Library
from modules.quant.backend.model_sessions import Session
from modules.quant.backend.native_environment import frozen_environment

INTERPRETER = "Scripts/python.exe" if os.name == "nt" else "bin/python"


class Prepared(Environments):
    """The SDK's environments with the uv steps replaced by making the interpreter file: every state, record and hold is the SDK's own."""

    async def _prepare(self, preparation_id):
        record = self._record(preparation_id)
        record.update(state="running", pid=os.getpid())
        self._save(record)
        await asyncio.sleep(.3)
        interpreter = self.root / preparation_id[4:24] / INTERPRETER
        interpreter.parent.mkdir(parents=True, exist_ok=True)
        interpreter.touch()
        record = self._record(preparation_id)
        record.update(state="completed", pid=None)
        self._save(record)


def deleted(environments):
    """A completed environment whose folder has since been deleted."""
    async def make():
        state = environments.submit(python_version="3.12", requirements_lock="pandas==2.3.3\n", verify_imports=["pandas"])
        return (await environments.ready(state["preparationId"]))["preparationId"]
    identity = asyncio.run(make())
    shutil.rmtree(environments.root / identity[4:24])
    assert environments.get(identity)["state"] == "missing"
    return identity


def test_a_deleted_environment_is_prepared_again_with_the_progress_of_a_first_preparation(tmp_path):
    environments = Prepared(tmp_path)
    identity = deleted(environments)
    seen = []
    state = asyncio.run(frozen_environment(SimpleNamespace(environments=environments), identity, lambda item: seen.append(item["state"])))
    assert state["state"] == "completed" and os.path.isfile(state["interpreterPath"])
    assert environments.get(identity)["attempt"] == 2
    assert seen[0] == "queued" and "running" in seen and seen[-1] == "completed"


def test_the_library_prepares_a_version_environment_deleted_since(tmp_path):
    environments = Prepared(tmp_path)
    identity = deleted(environments)
    library = SimpleNamespace(ctx=SimpleNamespace(environments=environments))
    state = asyncio.run(Library.environment_state(library, {"preparationId": identity, "interpreterPath": str(tmp_path / identity[4:24] / INTERPRETER)}))
    assert os.path.isfile(state["interpreterPath"])


def test_a_strategy_frozen_model_gets_its_environment_back_and_holds_it(tmp_path):
    environments = Prepared(tmp_path / "environments")
    identity = deleted(environments)

    class Launched(Exception):
        pass

    async def start(launch):
        assert os.path.isfile(launch["argv"][0])   # the model process starts in the environment prepared again
        raise Launched

    ctx = SimpleNamespace(environments=environments, processes=SimpleNamespace(start=start))
    session = Session(ctx, {"environment": {"preparationId": identity}, "versionId": "ver-1", "model": {"source": str(tmp_path)}}, "run-1", 1, tmp_path / "session")
    with pytest.raises(Launched):
        asyncio.run(session.load())
    assert environments.get(identity)["state"] == "completed" and environments.holders(identity) == ["qmodel:run-1:1:ver-1"]
