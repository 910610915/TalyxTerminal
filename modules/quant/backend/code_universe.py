"""Project selector and its decision-time membership, evaluated outside the controller."""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

ENTRY = "universe.py"


def validate(code):
    try:
        tree = ast.parse(code, ENTRY)
    except SyntaxError as error:
        return {"valid": False, "errors": [{"file": ENTRY, "line": error.lineno, "message": error.msg}]}
    selectors = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "select_universe"]
    if len(selectors) != 1 or len(selectors[0].args.args + selectors[0].args.posonlyargs) != 2:
        return {"valid": False, "errors": [{"file": ENTRY, "line": 1,
                                           "message": t("Define select_universe(as_of, candidates) in universe.py.")}]}
    return {"valid": True, "errors": []}


def compute(inputs, run):
    """Evaluate in chronological order in a dedicated process. Never import the selector into the engine."""
    import numpy as np

    from ..native.market_facts import CandidateHistory
    from ..native.strategy_engine.loader import _bind_q_params

    path = inputs.source / ENTRY
    code = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    checked = validate(code)
    if not checked["valid"]:
        raise ContractError("invalid_input", checked["errors"][0]["message"], checked)
    bars, info = inputs.freeze_store.read_bars(run["freezeId"])
    history = CandidateHistory(bars, info)
    names = [item["instrumentId"] for item in info["instruments"]]
    times = np.unique(bars["closeAt"].to_numpy(dtype=np.int64))
    mask = np.zeros((len(times), len(names)), dtype=bool)
    with _bind_q_params(run["settings"].get("params") or {}):
        namespace = {"__name__": "universe", "__file__": str(path)}
        exec(compile(code, str(path), "exec"), namespace)
        select = namespace["select_universe"]
        inspect.signature(select).bind(None, ())
        for i, stamp in enumerate(times):
            selected = set(history.select(int(stamp), select))
            mask[i] = [name in selected for name in names]
    if not mask.any():
        raise ContractError("no_data", t("The requested universe has no identifiable members."))
    np.savez(inputs.root / "membership.npz", times=times, ids=np.asarray(names), mask=mask)
    return {"decisions": len(times)}


def membership(root: Path, times, ids):
    """Return (time, instrument) membership for the most recent decision at or before each timestamp in ms."""
    import numpy as np

    with np.load(root / "membership.npz", allow_pickle=False) as data:
        positions = np.searchsorted(data["times"], times, side="right") - 1
        columns = {key: index for index, key in enumerate(data["ids"])}
        mask = data["mask"][np.maximum(positions, 0)][:, [columns[key] for key in ids]]
        mask[positions < 0] = False
        return mask
