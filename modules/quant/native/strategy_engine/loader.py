"""Safe user strategy module loading and Strategy class discovery (zero stale sys.modules cache)."""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import os
import sys
import threading
import types
from pathlib import Path
from typing import Any
from uuid import uuid4

if __package__ and __package__.count(".") >= 2:
    from ...backend.worker_pool import load_user_module
else:
    from backend.worker_pool import load_user_module

_LOAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _bind_q_params(params: dict[str, Any], *, needed: bool = True):
    """Context manager binding ``q.param``/``q.choice``/``q.pick``/``q.table`` values for one module load."""
    if not needed:
        yield
        return
    # Lazy import keeps spawned sweep workers below the 80 MB RSS budget when strategies don't import pandas/talyx_quant.
    if __package__ and __package__.count(".") >= 2:
        from ... import talyx_quant as _talyx_quant_mod
        from ...quant_api import research as _research_mod
    else:
        import talyx_quant as _talyx_quant_mod
        from quant_api import research as _research_mod

    sys.modules.setdefault("talyx_quant", _talyx_quant_mod)
    token_ov = _research_mod._overrides_var.set(dict(params))
    token_used = _research_mod._used_var.set({})
    try:
        yield
    finally:
        _research_mod._overrides_var.reset(token_ov)
        _research_mod._used_var.reset(token_used)


def _source_uses_q_params(source: str) -> bool:
    return ("talyx_quant" in source) or (".param(" in source) or (".choice(" in source) or (".pick(" in source) or (".table(" in source)


def _discover_strategy_class(namespace: dict[str, Any]) -> type:
    """Locate the user strategy class inside a loaded module namespace."""
    explicit = namespace.get("Strategy")
    if inspect.isclass(explicit) and _is_strategy_protocol(explicit):
        return explicit

    candidates: list[type] = []
    for obj in namespace.values():
        if not inspect.isclass(obj):
            continue
        if obj.__module__ != namespace.get("__name__"):
            continue
        if _is_strategy_protocol(obj):
            candidates.append(obj)

    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        for cls in candidates:
            if "on_bars" in cls.__dict__ or "on_bar" in cls.__dict__:
                return cls
        return candidates[0]
    raise ValueError(
        "No Strategy class found; define a class with on_bars(self, ctx, bars) or on_bar(self, ctx, bar)."
    )


def _is_strategy_protocol(cls: type) -> bool:
    for hook in ("on_bars", "on_bar", "on_start"):
        for base in cls.__mro__:
            if hook in base.__dict__:
                if callable(base.__dict__[hook]):
                    return True
                break
    return False


def instantiate_strategy_from_source(
    source: str,
    params: dict[str, Any] | None = None,
    *,
    filename: str = "<strategy>",
    common_dir: str | Path | None = None,
    code_obj: types.CodeType | None = None,
) -> Any:
    """Compile and instantiate a strategy class from Python source text without polluting global state."""
    with _LOAD_LOCK:
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16] if code_obj is None else "compiled"
        mod_name = f"_talyx_strat_{digest}_{uuid4().hex[:8]}"
        module = types.ModuleType(mod_name)
        module.__file__ = filename
        added_path = False
        common_str = str(Path(common_dir).resolve()) if common_dir and Path(common_dir).is_dir() else None
        if common_str and common_str not in sys.path:
            sys.path.insert(0, common_str)
            added_path = True

        if common_str:
            # Repeated candidates share a process. Helpers can bind q.param at
            # import time, so a new candidate must import project code afresh.
            roots = [common_str]
            if Path(filename).is_absolute():
                roots.append(str(Path(filename).parent))
            prefixes = tuple(os.path.normcase(root) + os.sep for root in roots)
            for name, loaded in list(sys.modules.items()):
                if isinstance(loaded, types.ModuleType):
                    path = vars(loaded).get("__file__")
                    if path and os.path.normcase(str(path)).startswith(prefixes):
                        del sys.modules[name]

        sys.modules[mod_name] = module
        try:
            with _bind_q_params(params or {}, needed=bool(common_str) or _source_uses_q_params(source)):
                compiled = code_obj if code_obj is not None else compile(source, filename, "exec")
                exec(compiled, module.__dict__)
                cls = _discover_strategy_class(module.__dict__)
                return cls()
        finally:
            sys.modules.pop(mod_name, None)
            if added_path and common_str in sys.path:
                sys.path.remove(common_str)


def instantiate_strategy_from_file(
    file_path: str | Path,
    params: dict[str, Any] | None = None,
    *,
    common_dir: str | Path | None = None,
) -> Any:
    """Load and instantiate a strategy class from a ``.py`` file cleanly evicting stale ``sys.modules``."""
    with _LOAD_LOCK:
        added_path = False
        common_str = str(Path(common_dir).resolve()) if common_dir and Path(common_dir).is_dir() else None
        if common_str and common_str not in sys.path:
            sys.path.insert(0, common_str)
            added_path = True
        try:
            with _bind_q_params(params or {}, needed=True):
                module = load_user_module(file_path)
                cls = _discover_strategy_class(module.__dict__)
                return cls()
        finally:
            if added_path and common_str in sys.path:
                sys.path.remove(common_str)
