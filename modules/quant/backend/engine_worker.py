"""One isolated interpreter evaluates immutable inputs and emits a candidate result."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback
from contextlib import ExitStack, closing
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.atomic import write_json_atomic

from ..native.ml_runtime import apply_ml_extras_runtime


class Computation:
    def __init__(self, root, request, resources):
        # Spawned grid workers import this entry module but only the parent
        # opens the frozen stores and writes reports.
        from .freeze_store import DataFreezeStore
        from .library import Library
        from .run_store import RunFiles

        self.run_store = RunFiles(root / "outputs")
        self.freeze_store = resources.enter_context(closing(DataFreezeStore(Path(request["freezeRoot"]))))
        self.library = resources.enter_context(closing(Library(None, None, request["libraryRoot"])))
        self.root = root
        self.source = root / "source"
        self.common = root / "common"

    def progress(self, value):
        write_json_atomic(self.root / "progress.json", value)

    def entry(self, run):
        return (self.source / run["entry"]).read_text(encoding="utf-8-sig")


async def process(root, request):
    from .adapters import register_default_adapters
    from .domain_registry import AdapterRegistry

    run = request["run"]
    adapter = register_default_adapters(AdapterRegistry()).get(run["objectKind"])
    with ExitStack() as resources:
        inputs = Computation(root, request, resources)
        sys.path[:0] = [str(inputs.source), str(inputs.common)]
        os.chdir(inputs.source)
        if request["select"]:
            from .code_universe import compute

            req_args = request.get("args")
            hydrated = req_args.get("hydratedSignalExtras") if isinstance(req_args, dict) else None
            return compute(inputs, run, extra_overrides=hydrated)
        if request["analysis"]:
            return await adapter.analyze(request["analysis"], request["args"], run, inputs)
        return await adapter.compute(run, request["args"], inputs)


def main():
    apply_ml_extras_runtime()
    root = Path(sys.argv[1])
    request = json.loads((root / "request.json").read_bytes())
    try:
        result = asyncio.run(process(root, request))
        write_json_atomic(root / "response.json", {"result": result})
    except ContractError as error:
        write_json_atomic(root / "response.json", {"error": error.to_dict()})
    except Exception as error:
        # User code is an external input. Do not send a pickle back to the controller.
        traceback.print_exc()
        code = "invalid_input" if isinstance(error, (ValueError, SyntaxError)) else "execution_failed"
        detail = f"{type(error).__name__}: {error}"
        failure = ContractError(code, detail, execution="failed", effects="may_have_occurred")
        write_json_atomic(root / "response.json", {"error": failure.to_dict()})


if __name__ == "__main__":
    main()
