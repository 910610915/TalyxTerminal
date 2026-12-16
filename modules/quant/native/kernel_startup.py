"""Startup hook executed once in every Python 3.13 notebook kernel.

Provides:
- Variable explorer metadata (``__talyx_vars__``, ``__talyx_table__``)
- Rich DataFrame table MIME bundle (``application/vnd.talyx.table+json`` + ``text/html``)
- Refusal of ``%pip`` / ``!pip`` / ``%conda`` in cells (use Packages page / ``install_packages``)
- Traceback folding to user frames only
- Pre-imported ``q`` (``talyx_quant``) with zero global state, system-TEMP side effects, or ipywidgets.
"""
import json as _json
import sys as _sys
import time as _time
import types as _types

_PIP = ("%pip", "%conda", "!pip", "!uv pip", "!python -m pip", "!conda")
_HIDDEN = {"In", "Out", "exit", "quit", "get_ipython", "q", "open"}
_seen = {}
_STARTED = int(_time.time() * 1000)
_PIP_MESSAGE = "Install packages from the Packages page (⋯ → Packages)"


def _size(value):
    try:
        if hasattr(value, "memory_usage") and hasattr(value, "shape"):
            usage = value.memory_usage(deep=False)
            return int(usage.sum() if hasattr(usage, "sum") else usage)
        if hasattr(value, "nbytes"):
            return int(value.nbytes)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return None
    return None


def _shape(value):
    try:
        shape = getattr(value, "shape", None)
        if shape is not None and not callable(shape):
            return " × ".join(f"{int(n):,}" for n in shape)
        if isinstance(value, (list, tuple, set, dict, str)):
            return f"{len(value):,}"
    except (AttributeError, TypeError, ValueError):
        return None
    return None


def _loaded_summary(namespace):
    """Collect active ResearchData / RunHandle / LibraryValues bindings directly from user_ns (no global state)."""
    items = []
    for name, value in list(namespace.items()):
        if name.startswith("_") or name in _HIDDEN:
            continue
        cls_name = type(value).__name__
        if cls_name == "ResearchData":
            info = getattr(value, "info", {}) or {}
            tf = info.get("timeframe", "")
            count = len(info.get("instruments") or [])
            items.append({"name": name, "kind": "data", "what": f"{count} symbols · {tf}".strip(" ·")})
        elif cls_name == "RunHandle":
            items.append({"name": name, "kind": "run", "what": f"{value.kind} #{value.number} ({value.run_id})"})
        elif cls_name == "LibraryValues":
            meta = value.meta
            ver = meta.get("version")
            label = f"v{ver}" if ver is not None else meta.get("versionId", "")
            items.append({"name": name, "kind": "library", "what": f"{meta.get('kind', 'snapshot')} {label}".strip()})
    return items


def __talyx_vars__():
    namespace = get_ipython().user_ns  # noqa: F821
    found = []
    for name, value in list(namespace.items()):
        if name.startswith("_") or name in _HIDDEN or isinstance(value, (_types.ModuleType, _types.FunctionType, _types.BuiltinFunctionType, type)):
            continue
        if _seen.get(name, (None, None))[0] != id(value):
            _seen[name] = (id(value), get_ipython().execution_count - 1)  # noqa: F821
        found.append({"name": name, "type": type(value).__name__, "shape": _shape(value), "size": _size(value), "fromCell": _seen[name][1]})
    for name in [name for name in _seen if name not in namespace]:
        del _seen[name]
    return _json.dumps({"variables": found, "loaded": _loaded_summary(namespace), "memory": _memory(), "startedAt": _STARTED})


def _memory():
    try:
        import psutil
        return int(psutil.Process().memory_info().rss)
    except (ImportError, OSError, RuntimeError):
        return None


def __talyx_table__(name, offset=0, limit=500):
    """Return one DataFrame/Series variable in table-explorer JSON shape, or None."""
    value = get_ipython().user_ns.get(name)  # noqa: F821
    try:
        import pandas as pd
        if isinstance(value, pd.Series):
            value = value.to_frame()
        if isinstance(value, pd.DataFrame):
            return _json.dumps(_table(value, offset=offset, limit=limit)["application/vnd.talyx.table+json"])
    except (ImportError, TypeError, ValueError, KeyError):
        return _json.dumps(None)
    return _json.dumps(None)


def _refuse_pip(lines):
    for line in lines:
        if line.lstrip().startswith(_PIP):
            return [f"raise RuntimeError({_PIP_MESSAGE!r})\n"]
    return lines


def _table(frame, include=None, exclude=None, *, offset=0, limit=500):
    """Render a DataFrame as table-explorer JSON (first 500 rows + column histograms) alongside HTML."""
    import numpy as np
    import pandas as pd
    original, shape = frame, [int(frame.shape[0]), int(frame.shape[1])]
    if not isinstance(frame.index, pd.RangeIndex) or any(name is not None for name in frame.index.names):
        frame = frame.reset_index(allow_duplicates=True)
    head = frame.iloc[offset:offset + limit] if limit is not None else frame
    columns = []
    for position, name in enumerate(frame.columns):
        column = frame.iloc[:, position]
        kind = (
            "bool"
            if pd.api.types.is_bool_dtype(column)
            else "int"
            if pd.api.types.is_integer_dtype(column)
            else "float"
            if pd.api.types.is_float_dtype(column)
            else "date"
            if pd.api.types.is_datetime64_any_dtype(column)
            else "text"
        )
        entry = {"name": str(name), "type": kind, "missing": int(column.isna().sum())}
        if kind in ("int", "float"):
            values = column.dropna().to_numpy(dtype=float)
            values = values[np.isfinite(values)]
            entry["hist"] = np.histogram(values, bins=12)[0].tolist() if len(values) else []
        columns.append(entry)
    rows = _json.loads(head.to_json(orient="values", date_format="iso", default_handler=str))
    return {
        "application/vnd.talyx.table+json": {"shape": shape, "columns": columns, "rows": rows, "size": _size(original)},
        "text/html": original._repr_html_(),
    }


def _internal(path):
    path = path.replace("\\", "/")
    return "talyx_quant" in path or "talyx_call" in path or "/site-packages/" in path or "/native/" in path or "<frozen" in path


def _folded(shell, etype, evalue, tb, tb_offset=None):
    """Show user frames in tracebacks and fold internal TALYX / site-packages frames into one summary line."""
    frames = []
    while tb is not None:
        frames.append(tb)
        tb = tb.tb_next
    kept, hidden, names = [], 0, []
    for frame in frames:
        path = frame.tb_frame.f_code.co_filename.replace("\\", "/")
        if _internal(path):
            hidden += 1
            name = (
                "talyx_quant"
                if "talyx_quant" in path
                else path.split("/site-packages/")[-1].split("/")[0]
                if "/site-packages/" in path
                else "TALYX"
            )
            if name not in names:
                names.append(name)
        else:
            kept.append(frame)
    if not kept:
        _sys.last_type, _sys.last_value, _sys.last_traceback = etype, evalue, frames[0] if frames else None
        shell.showtraceback(exc_tuple=(etype, evalue, frames[0] if frames else None), tb_offset=tb_offset)
        return
    chain = None
    for frame in reversed(kept):
        chain = _types.TracebackType(chain, frame.tb_frame, frame.tb_lasti, frame.tb_lineno)
    _sys.last_type, _sys.last_value, _sys.last_traceback = etype, evalue, chain
    _sys.last_exc = evalue
    stb = shell.InteractiveTB.structured_traceback(etype, evalue, chain, tb_offset)
    if hidden:
        stb.insert(len(stb) - 1, f"… {hidden} frames inside {', '.join(names)}")
    shell._showtraceback(etype, evalue, stb)


def _install():
    shell = get_ipython()  # noqa: F821
    try:
        import talyx_quant as q
        shell.user_ns["q"] = q
    except ImportError:
        pass
    shell.input_transformers_cleanup.append(_refuse_pip)
    shell.set_custom_exc((Exception,), _folded)
    try:
        import pandas as pd
        shell.display_formatter.mimebundle_formatter.for_type(pd.DataFrame, _table)
    except ImportError:
        pass


_install()
