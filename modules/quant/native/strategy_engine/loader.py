"""Safe user strategy module loading and Strategy class discovery (zero stale sys.modules cache)."""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import inspect
import os
import sys
import threading
import types
from pathlib import Path
from typing import Any
from uuid import uuid4

_LOAD_LOCK = threading.Lock()
_LOADED_USER_COMMON_MODULES: set[str] = set()
_STDLIB_NAMES: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset())
_PROTECTED_ROOTS: tuple[str, ...] = tuple(
    os.path.normcase(str(Path(p).resolve())) + os.sep
    for p in (sys.prefix, sys.base_prefix, Path(__file__).resolve().parents[2])
    if p
)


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


def _common_dir_uses_q_params(common_str: str | None) -> bool:
    if not common_str:
        return False
    for py_file in Path(common_str).rglob("*.py"):
        try:
            text = py_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _source_uses_q_params(text):
            return True
    return False


def _collect_common_module_names(common_str: str) -> set[str]:
    names: set[str] = set()
    try:
        for entry in Path(common_str).iterdir():
            if entry.is_file() and entry.suffix == ".py" and entry.stem.isidentifier():
                names.add(entry.stem)
            elif entry.is_dir() and entry.name.isidentifier() and entry.name != "__pycache__":
                names.add(entry.name)
    except OSError:
        return names
    return names


def _is_protected_module(name: str, path_str: str) -> bool:
    top = name.split(".", 1)[0]
    if top in _STDLIB_NAMES:
        return True
    norm = os.path.normcase(path_str)
    return norm.startswith(_PROTECTED_ROOTS) or f"{os.sep}site-packages{os.sep}" in norm


def _evict_user_common_modules(common_str: str | None, filename: str | Path | None) -> tuple[str, ...]:
    if not common_str:
        return ()
    roots = [common_str]
    if filename is not None and Path(filename).is_absolute():
        roots.append(str(Path(filename).parent))
    prefixes = tuple(os.path.normcase(root) + os.sep for root in roots)
    local_top = _collect_common_module_names(common_str)
    importlib.invalidate_caches()
    for name, loaded in list(sys.modules.items()):
        if not isinstance(loaded, types.ModuleType):
            continue
        top = name.split(".", 1)[0]
        path = vars(loaded).get("__file__")
        path_str = str(path) if path else ""
        if (
            top in _LOADED_USER_COMMON_MODULES
            or (path_str and os.path.normcase(path_str).startswith(prefixes))
            or (top in local_top and path_str and not _is_protected_module(name, path_str))
        ):
            sys.modules.pop(name, None)
    return prefixes


def _record_user_common_modules(prefixes: tuple[str, ...]) -> None:
    if not prefixes:
        return
    for name, loaded in list(sys.modules.items()):
        if not isinstance(loaded, types.ModuleType):
            continue
        path = vars(loaded).get("__file__")
        if path and os.path.normcase(str(path)).startswith(prefixes):
            _LOADED_USER_COMMON_MODULES.add(name)
            _LOADED_USER_COMMON_MODULES.add(name.split(".", 1)[0])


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
            if any(h in cls.__dict__ for h in ("on_bars", "on_bar", "on_tick", "on_trade", "on_aggregated_bar", "on_timer")):
                return cls
        return candidates[0]
    raise ValueError(
        "No Strategy class found; define a class with on_bars(self, ctx, bars), "
        "on_bar(self, ctx, bar), on_tick(self, ctx, tick), on_trade(self, ctx, trade), "
        "on_aggregated_bar(self, ctx, timeframe_rank, bar), or on_timer(self, ctx, timer_id, fire_ns)."
    )


def _is_strategy_protocol(cls: type) -> bool:
    for base in cls.__mro__:
        if "on_quote" in base.__dict__ and callable(base.__dict__["on_quote"]):
            raise ValueError(
                f"Strategy class {cls.__name__!r} defines legacy 'on_quote'; rename it to 'on_tick(self, ctx, tick)'."
            )
    for hook in ("on_bars", "on_bar", "on_tick", "on_trade", "on_aggregated_bar", "on_timer", "on_start"):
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

        # Repeated candidates (and distinct projects in one process) can share helper module names
        # or bind q.param at import time, so evict stale project helpers before exec.
        prefixes = _evict_user_common_modules(common_str, filename)

        sys.modules[mod_name] = module
        try:
            with _bind_q_params(
                params or {},
                needed=_source_uses_q_params(source) or _common_dir_uses_q_params(common_str),
            ):
                compiled = code_obj if code_obj is not None else compile(source, filename, "exec")
                exec(compiled, module.__dict__)
                cls = _discover_strategy_class(module.__dict__)
                return cls()
        finally:
            _record_user_common_modules(prefixes)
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
    # Lazy import keeps loader.py free of numpy/worker_pool at import time (G2 tick worker RSS budget).
    if __package__ and __package__.count(".") >= 2:
        from ...backend.worker_pool import load_user_module
    else:
        from backend.worker_pool import load_user_module

    with _LOAD_LOCK:
        added_path = False
        common_str = str(Path(common_dir).resolve()) if common_dir and Path(common_dir).is_dir() else None
        if common_str and common_str not in sys.path:
            sys.path.insert(0, common_str)
            added_path = True
        prefixes = _evict_user_common_modules(common_str, file_path)
        try:
            with _bind_q_params(params or {}, needed=True):
                module = load_user_module(file_path)
                cls = _discover_strategy_class(module.__dict__)
                return cls()
        finally:
            _record_user_common_modules(prefixes)
            if added_path and common_str in sys.path:
                sys.path.remove(common_str)
