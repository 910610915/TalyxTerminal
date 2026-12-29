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
    if len(selectors) != 1:
        return {"valid": False, "errors": [{"file": ENTRY, "line": 1,
                                           "message": t("Define select_universe(as_of, candidates[, facts]) in universe.py.")}]}
    fn = selectors[0]
    pos_args = len(fn.args.args + fn.args.posonlyargs)
    if pos_args not in (2, 3) and fn.args.vararg is None:
        return {"valid": False, "errors": [{"file": ENTRY, "line": fn.lineno,
                                           "message": t("Define select_universe(as_of, candidates[, facts]) in universe.py.")}]}
    return {"valid": True, "errors": []}


def compute(inputs, run, *, extra_overrides=None):
    """Evaluate in chronological order in a dedicated process. Never import the selector into the engine."""
    import numpy as np

    from ..native.market_facts import CandidateHistory
    from ..native.strategy_engine.loader import _bind_q_params

    path = inputs.source / ENTRY
    code = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    checked = validate(code)
    if not checked["valid"]:
        raise ContractError("invalid_input", checked["errors"][0]["message"], checked)
    from .freeze_store import DataFreezeStore

    bars, info = inputs.freeze_store.read_bars(run["freezeId"])
    extras = {}
    for extra_kind in ("shares", "st", "fx", "corporate_actions"):
        if extra_kind == "shares" and hasattr(inputs.freeze_store, "read_shares_extra"):
            raw_sh = inputs.freeze_store.read_shares_extra(run["freezeId"], info=info)
            payload = DataFreezeStore.shares_extra_to_dict(raw_sh)
        else:
            payload = inputs.freeze_store.read_extra(run["freezeId"], extra_kind)
            if payload is None and extra_kind == "shares" and hasattr(inputs.freeze_store, "read_extra_table"):
                payload = DataFreezeStore.shares_extra_to_dict(
                    inputs.freeze_store.read_extra_table(run["freezeId"], "shares")
                )
        if payload:
            extras[extra_kind] = payload
    if isinstance(extra_overrides, dict):
        for extra_kind, payload in extra_overrides.items():
            if payload:
                extras[extra_kind] = payload
    base_ccy = (
        ((run.get("settings") or {}).get("run") or {}).get("currency")
        or ((run.get("settings") or {}).get("params") or {}).get("currency")
        or "USD"
    )
    history = CandidateHistory(bars, info, extras=extras, base_currency=str(base_ccy))
    names = [item["instrumentId"] for item in info["instruments"]]
    times = np.unique(bars["closeAt"].to_numpy(dtype=np.int64))
    mask = np.zeros((len(times), len(names)), dtype=bool)
    with _bind_q_params(run["settings"].get("params") or {}):
        namespace = {"__name__": "universe", "__file__": str(path)}
        exec(compile(code, str(path), "exec"), namespace)
        select = namespace["select_universe"]
        sig = inspect.signature(select)
        pos_params = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()) or len(pos_params) >= 3:
            sig.bind(None, (), None)
        else:
            sig.bind(None, ())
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
