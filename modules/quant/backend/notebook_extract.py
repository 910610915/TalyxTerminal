"""Extract notebook cells into a formal research object (`signal`, `allocation`, or `strategy`).

Design invariants:
- Pure static AST inspection — NEVER executes cells or downloads market data.
- Supports all 3 formal research object kinds: ``signal``, ``allocation``, ``strategy``.
- Zero deprecated ``heldOutFrom`` / ``heldOutStudied`` fields.
- Produces ``libraryInputs: dict[str, str]`` (key -> resolved snapshot ``versionId``) that strictly
  matches ``create_object`` and ``update_object`` schemas and ``refs`` tracking (fixing the legacy
  list-of-dicts bug that broke subsequent ``update_object`` calls).
- Reports unticked upstream cells defining needed variables and any unresolved snapshot reads in
  ``notTaken``.
"""
from __future__ import annotations

import ast
import builtins
import re
import symtable
from typing import Any

from talyx_sdk.i18n import t

from .object_params import read_parameters

KINDS: tuple[str, ...] = ("signal", "allocation", "strategy")
STRATEGY_HANDLERS: frozenset[str] = frozenset({
    "on_bar", "on_bars", "on_tick", "on_trade", "on_aggregated_bar", "on_timer",
})
BUILTINS: frozenset[str] = frozenset(dir(builtins)) | frozenset({"q", "display", "get_ipython"})
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_]+")


def _slugify_key(name: str, used: set[str]) -> str:
    base = _SLUG_RE.sub("_", name.strip().lower()).strip("_") or "input"
    if base[0].isdigit():
        base = f"in_{base}"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def label(cell: dict[str, Any], index: int) -> int:
    count = cell.get("executionCount")
    return count if isinstance(count, int) else index + 1


def code_as_written(cells: list[dict[str, Any]], order: list[dict[str, Any]]) -> str:
    """Return chosen code cells in notebook order, each headed by ``# cell [n]``."""
    chosen_sources = {item["id"]: item["source"] for item in cells}
    chosen = [
        (label(cell, index), chosen_sources[cell["id"]].rstrip("\n"))
        for index, cell in enumerate(order)
        if cell["id"] in chosen_sources and cell["type"] == "code"
    ]
    return "\n\n".join(f"# cell [{number}]\n{source}" for number, source in chosen) + ("\n" if chosen else "")


def literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError):
        return None


_UNRESOLVED = object()


def _resolve_expr(node: ast.AST, env: dict[str, Any]) -> Any:
    """Safely evaluate literal expressions and simple references to constant variables bound in ``env``."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id, _UNRESOLVED)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        val = _resolve_expr(node.operand, env)
        if val is _UNRESOLVED or not isinstance(val, (int, float)) or isinstance(val, bool):
            return _UNRESOLVED
        return +val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, (ast.List, ast.Tuple)):
        items = [_resolve_expr(elt, env) for elt in node.elts]
        if any(item is _UNRESOLVED for item in items):
            return _UNRESOLVED
        return list(items) if isinstance(node, ast.List) else tuple(items)
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values, strict=True):
            if k_node is None:
                return _UNRESOLVED
            kv = _resolve_expr(k_node, env)
            vv = _resolve_expr(v_node, env)
            if kv is _UNRESOLVED or vv is _UNRESOLVED:
                return _UNRESOLVED
            out[kv] = vv
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        lv = _resolve_expr(node.left, env)
        rv = _resolve_expr(node.right, env)
        if lv is _UNRESOLVED or rv is _UNRESOLVED:
            return _UNRESOLVED
        if isinstance(lv, str) and isinstance(rv, str):
            return lv + rv
        if isinstance(lv, list) and isinstance(rv, list):
            return lv + rv
        if isinstance(lv, (int, float)) and isinstance(rv, (int, float)) and not isinstance(lv, bool) and not isinstance(rv, bool):
            return lv + rv
    return _UNRESOLVED


def _collect_cell_env(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """Collect simple constant/literal variable bindings across chosen code cells in order."""
    env: dict[str, Any] = {}
    for cell in cells:
        if cell.get("type") != "code":
            continue
        try:
            tree = ast.parse(cell["source"])
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                val = _resolve_expr(node.value, env)
                if val is not _UNRESOLVED:
                    env[node.targets[0].id] = val
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                val = _resolve_expr(node.value, env)
                if val is not _UNRESOLVED:
                    env[node.target.id] = val
    return env


def q_call(node: ast.AST) -> str | None:
    """Classify a ``q.*`` AST call as ``'run'``, ``'data'``, ``'backtest'``, or ``'library.read'``."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    func = node.func
    if isinstance(func.value, ast.Name) and func.value.id == "q" and func.attr in {"run", "data", "backtest"}:
        return func.attr
    if (
        isinstance(func.value, ast.Attribute)
        and func.value.attr == "library"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "q"
        and func.attr == "read"
    ):
        return "library.read"
    return None


def argument(call: ast.Call, position: int, name: str, env: dict[str, Any] | None = None) -> Any:
    target = None
    if len(call.args) > position:
        target = call.args[position]
    else:
        for keyword in call.keywords:
            if keyword.arg == name:
                target = keyword.value
                break
    if target is None:
        return None
    if env:
        val = _resolve_expr(target, env)
        if val is not _UNRESOLVED:
            return val
    return literal(target)


def _assigned_targets(tree: ast.AST) -> dict[int, str]:
    """Map ``id(call_node) -> variable_name`` for simple assignments like ``rev = q.library.read(...)``."""
    targets: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            targets[id(node.value)] = node.targets[0].id
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            targets[id(node.value)] = node.target.id
    return targets


def calls_in(source: str) -> list[tuple[str, ast.Call, str | None]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    assigned = _assigned_targets(tree)
    found: list[tuple[str, ast.Call, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            kind = q_call(node)
            if kind is not None:
                found.append((kind, node, assigned.get(id(node))))
    return sorted(found, key=lambda item: (item[1].lineno, item[1].col_offset))


def _resolve_library_entry(
    *,
    name: str | None,
    version: int | None,
    version_id: str | None,
    library_store: Any | None,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    if version_id:
        if library_store is None:
            return version_id, None, None
        ver = library_store.get_version(version_id)
        if ver is None:
            return None, None, None
        item = (
            library_store.get_item(item_id=ver["itemId"])
            if isinstance(ver, dict) and ver.get("itemId") and hasattr(library_store, "get_item")
            else None
        )
        return version_id, item if isinstance(item, dict) else None, ver if isinstance(ver, dict) else None
    if name and library_store is not None:
        matches = [item for item in library_store.list_items(query=name) if item["name"] == name]
        if len(matches) != 1:
            return None, None, None
        item = matches[0]
        ver = library_store.get_version_by_item(item["itemId"], version=version)
        if ver is None:
            return None, item if isinstance(item, dict) else None, None
        return ver["versionId"], item if isinstance(item, dict) else None, ver if isinstance(ver, dict) else None
    return None, None, None


def _build_library_read_entry(
    call: ast.Call,
    assigned_var: str | None,
    env: dict[str, Any],
    used_keys: set[str],
    library_store: Any | None,
) -> tuple[dict[str, Any], str | None]:
    name = argument(call, 0, "name", env)
    version = argument(call, 99, "version", env)
    version_id = argument(call, 99, "version_id", env) or argument(call, 99, "versionId", env)
    ver_int = version if isinstance(version, int) and not isinstance(version, bool) else None
    ver_id_str = version_id if isinstance(version_id, str) and version_id.strip() else None
    name_str = name if isinstance(name, str) and name.strip() else None
    input_key = _slugify_key(assigned_var or name_str or ver_id_str or "signal", used_keys)
    resolved_id, item_rec, ver_rec = _resolve_library_entry(
        name=name_str, version=ver_int, version_id=ver_id_str, library_store=library_store,
    )
    snap_kind = (item_rec.get("kind") if item_rec else None) or (ver_rec.get("kind") if ver_rec else None)
    resolved_ver = ver_rec["version"] if ver_rec and ver_rec.get("version") is not None else ver_int
    entry = {
        "key": input_key,
        "varName": assigned_var,
        "name": name_str or (item_rec.get("name") if item_rec else None),
        "kind": snap_kind,
        "version": resolved_ver,
        "versionId": resolved_id or ver_id_str,
        "resolved": resolved_id is not None,
    }
    if resolved_id is not None:
        return entry, None
    desc = name_str or ver_id_str or "dynamic expression"
    ver_suffix = f" v{ver_int}" if ver_int is not None else ""
    return entry, f"q.library.read({desc!r}{ver_suffix}) could not be pinned to a snapshot versionId"


def data_settings(cells: list[dict[str, Any]], *, library_store: Any | None = None) -> dict[str, Any]:
    """Extract literal ``data``, ``runs``, and valid ``libraryInputs`` (``dict[str, str]``) from chosen cells."""
    runs: list[dict[str, Any]] = []
    library_reads: list[dict[str, Any]] = []
    library_inputs: dict[str, str] = {}
    unresolved_library_inputs: list[str] = []
    conflicts: list[str] = []
    got: dict[str, Any] = {}
    used_keys: set[str] = set()
    env = _collect_cell_env(cells)

    for cell in cells:
        if cell["type"] != "code":
            continue
        for kind, call, assigned_var in calls_in(cell["source"]):
            if kind == "backtest":
                strategy = argument(call, 0, "strategy", env)
                if isinstance(strategy, str):
                    runs.append({"strategy": strategy})
            elif kind == "run":
                run_id = argument(call, 0, "run_id", env)
                if isinstance(run_id, str):
                    runs.append({"runId": run_id})
            elif kind == "library.read":
                entry, unresolved_msg = _build_library_read_entry(call, assigned_var, env, used_keys, library_store)
                library_reads.append(entry)
                if entry["resolved"] and entry["versionId"]:
                    library_inputs[entry["key"]] = entry["versionId"]
                elif unresolved_msg:
                    unresolved_library_inputs.append(unresolved_msg)
            else:
                raw_symbols = argument(call, 0, "symbols", env)
                if isinstance(raw_symbols, str):
                    raw_symbols = [raw_symbols]
                elif isinstance(raw_symbols, (list, tuple)):
                    raw_symbols = list(raw_symbols)
                else:
                    raw_symbols = None
                values = {
                    "symbols": raw_symbols,
                    "list": argument(call, 99, "list", env),
                    "index": argument(call, 99, "index", env),
                    "timeframe": argument(call, 1, "timeframe", env),
                    "start": argument(call, 2, "start", env),
                    "end": argument(call, 3, "end", env),
                    "adjustment": argument(call, 99, "adjustment", env),
                    "extras": argument(call, 99, "extras", env),
                }
                for key, value in values.items():
                    if value is None:
                        continue
                    if key not in got:
                        got[key] = value
                    elif got[key] != value:
                        conflicts.append(f"{key}: {value} (kept {got[key]})")

    data_cfg: dict[str, Any] = {}
    for key in ("symbols", "list", "index", "timeframe", "start", "end", "adjustment", "extras"):
        if key in got:
            data_cfg[key] = got[key]
    if "timeframe" not in data_cfg and data_cfg:
        data_cfg["timeframe"] = "1d"

    return {
        "runs": runs,
        "data": data_cfg,
        "libraryInputs": library_inputs,
        "libraryReads": library_reads,
        "unresolvedLibraryInputs": unresolved_library_inputs,
        "conflicts": conflicts,
        "found": bool(runs or library_reads or data_cfg),
    }


def names_bound(tree: ast.AST) -> set[str]:
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            bound.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
    return bound


def names_used(tree: ast.AST) -> set[str]:
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}


def _join_words(items: list[str]) -> str:
    if len(items) > 1:
        return f"{', '.join(items[:-1])} and {items[-1]}"
    return items[0]


def not_taken(
    chosen: list[dict[str, Any]],
    order: list[dict[str, Any]],
    *,
    unresolved_library_inputs: list[str] | None = None,
) -> list[str]:
    """Report unticked code cells defining variables used by chosen cells, plus unresolved snapshot pins."""
    ids = {cell["id"] for cell in chosen}
    own: set[str] = set()
    needed: set[str] = set()

    for cell in order:
        if cell["id"] in ids and cell["type"] == "code":
            try:
                tree = ast.parse(cell["source"])
            except SyntaxError:
                continue
            bound = names_bound(tree)
            needed |= names_used(tree) - own - bound - BUILTINS
            own |= bound

    definers: dict[int, list[str]] = {}
    for index, cell in enumerate(order):
        if cell["id"] in ids or cell["type"] != "code":
            continue
        try:
            tree = ast.parse(cell["source"])
        except SyntaxError:
            continue
        for name in sorted(names_bound(tree) & needed):
            definers.setdefault(label(cell, index), []).append(name)

    lines: list[str] = []
    if definers:
        numbers = sorted(definers)
        names = list(dict.fromkeys(name for number in numbers for name in definers[number]))
        cells_text = _join_words([f"[{number}]" for number in numbers])
        lines.append(
            f"Cell{'s' if len(numbers) > 1 else ''} {cells_text} define{'' if len(numbers) > 1 else 's'} "
            f"{_join_words(names)} that these cells use"
        )
    if unresolved_library_inputs:
        lines.extend(unresolved_library_inputs)
    return lines


def _dependencies(code):
    """Use Python's scoping rules so arguments in one function cannot mask a missing global elsewhere."""
    root = symtable.symtable(code, "<notebook>", "exec")
    defined = {s.get_name() for s in root.get_symbols() if s.is_assigned() or s.is_imported()}
    required = set()
    pending = [root]
    while pending:
        scope = pending.pop()
        required.update(s.get_name() for s in scope.get_symbols() if s.is_global() and s.is_referenced())
        pending.extend(scope.get_children())
    return required - defined - set(dir(builtins)) - {"__name__", "__file__"}


def _bind_entry_function(
    node: ast.FunctionDef,
    kind: str,
    number: int,
    lib_var_to_entry: dict[str, dict[str, Any]],
    data_names: set[str],
    issues: list[str],
) -> None:
    args = [*node.args.posonlyargs, *node.args.args]
    required = 1 if kind == "signal" else 2
    if len(args) < required or len(args) - len(node.args.defaults) > (1 if kind == "signal" else 3):
        issues.append(t("Cell {number}: check the arguments of {name}.", number=number, name=node.name))
        return
    unbound = names_used(node) - names_bound(node)
    if kind == "signal":
        for lib_var in sorted(set(lib_var_to_entry) & unbound):
            key = str(lib_var_to_entry[lib_var]["key"])
            node.body.insert(0, ast.parse(f"{lib_var} = {args[0].arg}.library({key!r})").body[0])
        for data_name in sorted(data_names & unbound):
            node.body.insert(0, ast.parse(f"{data_name} = {args[0].arg}").body[0])
        return
    for lib_var in reversed(sorted(set(lib_var_to_entry) & unbound)):
        entry = lib_var_to_entry[lib_var]
        snap_kind = entry.get("kind")
        if snap_kind not in (None, "strategy_returns"):
            issues.append(t(
                "Cell {number}: Allocation weights can only reference strategy_returns snapshots ({name} is {snap_kind}).",
                number=number, name=entry.get("name") or lib_var, snap_kind=snap_kind,
            ))
            continue
        vid = entry.get("versionId")
        if vid:
            node.body.insert(0, ast.parse(f"{lib_var} = {args[0].arg}[{vid!r}]").body[0])


def _extract_allocation_pool(
    kind: str,
    library_reads: list[dict[str, Any]],
    library_inputs: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if kind != "allocation":
        return [], dict(library_inputs)
    pool_entries: list[dict[str, Any]] = []
    pool_lib_keys: set[str] = set()
    seen_vids: set[str] = set()
    for entry in library_reads:
        vid = entry.get("versionId")
        if not entry.get("resolved") or not vid or entry.get("kind") not in (None, "strategy_returns"):
            continue
        pool_lib_keys.add(str(entry["key"]))
        vid_str = str(vid)
        if vid_str not in seen_vids:
            seen_vids.add(vid_str)
            row: dict[str, Any] = {"versionId": vid_str, "group": "Strategies"}
            if entry.get("name"):
                row["name"] = str(entry["name"])
            pool_entries.append(row)
    remaining = {k: v for k, v in library_inputs.items() if k not in pool_lib_keys}
    return pool_entries, remaining


def _formal_code(chosen, order, kind, issues, *, library_reads: list[dict[str, Any]] | None = None):
    """Only standalone notebook reads can become settings. Preserve formal callback bodies."""
    positions = {cell["id"]: label(cell, index) for index, cell in enumerate(order)}
    env = _collect_cell_env(chosen)
    lib_var_to_entry: dict[str, dict[str, Any]] = {
        str(entry["varName"]): entry
        for entry in (library_reads or [])
        if entry.get("varName") and entry.get("key")
    }
    lib_var_to_key: dict[str, str] = {var: str(entry["key"]) for var, entry in lib_var_to_entry.items()}
    blocks, entries, data_names = [], [], set()
    for cell in chosen:
        number = positions[cell["id"]]
        try:
            tree = ast.parse(cell["source"])
        except SyntaxError as error:
            issues.append(t("Cell {number}, line {line}: {message}", number=number, line=error.lineno, message=error.msg))
            continue
        keep = []
        for node in tree.body:
            if isinstance(node, (ast.Expr, ast.Assign, ast.AnnAssign)):
                call = node.value
                if isinstance(call, ast.Call) and q_call(call) in {"data", "library.read"}:
                    if q_call(call) == "data":
                        if (len(call.args) > 4 or any(k.arg not in {"symbols", "list", "index", "timeframe",
                                "start", "end", "adjustment", "extras", "poll_interval"} for k in call.keywords)
                                or any(_resolve_expr(v, env) is _UNRESOLVED and not isinstance(v, ast.Constant)
                                       for v in [*call.args, *(k.value for k in call.keywords)])):
                            issues.append(t("Cell {number}: q.data needs literal research inputs.", number=number))
                        data_names.update(_assigned_targets(node).values())
                    else:
                        bad_pos = bool(call.args and _resolve_expr(call.args[0], env) is _UNRESOLVED)
                        bad_kw = any(
                            k.arg in {"name", "version_id", "versionId", "version"}
                            and _resolve_expr(k.value, env) is _UNRESOLVED
                            for k in call.keywords
                        )
                        if bad_pos or bad_kw:
                            issues.append(t("Cell {number}: move the notebook call out of the formal code.", number=number))
                    continue
                if isinstance(node, ast.Expr) and (
                    isinstance(call, (ast.Name, ast.Attribute))
                    or isinstance(call, ast.Call) and (
                        isinstance(call.func, ast.Name) and call.func.id in {"display", "print"}
                        or isinstance(call.func, ast.Attribute) and call.func.attr in {"plot", "show", "hist", "scatter"}
                    )
                ):
                    continue
            if kind == "strategy" and isinstance(node, ast.ClassDef):
                if any(isinstance(fn, ast.FunctionDef) and fn.name in STRATEGY_HANDLERS for fn in node.body):
                    entries.append(node.name)
                    for fn in node.body:
                        if isinstance(fn, ast.FunctionDef) and fn.name in STRATEGY_HANDLERS:
                            fn_args = [*fn.args.posonlyargs, *fn.args.args]
                            ctx_arg = fn_args[1].arg if len(fn_args) >= 2 else "ctx"
                            used_libs = sorted(set(lib_var_to_key) & (names_used(fn) - names_bound(fn)))
                            for lib_var in reversed(used_libs):
                                fn.body.insert(
                                    0,
                                    ast.parse(f"{lib_var} = {ctx_arg}.signals.cross_section({lib_var_to_key[lib_var]!r})").body[0],
                                )
            if isinstance(node, ast.FunctionDef) and node.name == {"signal": "compute", "allocation": "weights"}.get(kind):
                entries.append(node.name)
                _bind_entry_function(node, kind, number, lib_var_to_entry, data_names, issues)
            for sub in ast.walk(node):
                if (q_call(sub) or isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                        and ast.unparse(sub.func) in {"q.allocate", "q.library.list", "q.library.publish", "q.evaluate_signal", "q.show_in_chart"}):
                    issues.append(t("Cell {number}: move the notebook call out of the formal code.", number=number))
            keep.append(node)
        blocks.append({**cell, "source": "\n\n".join(ast.unparse(node) for node in keep)})
    code = code_as_written(blocks, order)
    if len(entries) != 1:
        name = {
            "strategy": "Strategy (on_bar / on_bars / on_tick / on_trade / on_aggregated_bar / on_timer)",
            "signal": "compute",
            "allocation": "weights",
        }[kind]
        issues.append(t("Select one entry point for {name}.", name=name))
    try:
        missing = _dependencies(code)
        if "q" in missing:
            code = "import talyx_quant as q\n\n" + code
            missing.remove("q")
        if missing:
            issues.append(t("Missing inputs or definitions: {names}", names=", ".join(sorted(missing))))
    except SyntaxError as error:
        issues.append(str(error))
    return code


def preview(
    cell_ids: list[str] | None,
    order: list[dict[str, Any]],
    kind: str,
    *,
    library_store: Any | None = None,
) -> dict[str, Any]:
    """Build a read-only extraction preview and valid ``create_object`` payload."""
    if kind not in KINDS:
        raise ValueError(f"Unsupported extract kind {kind!r}; expected one of {', '.join(KINDS)}.")

    chosen = (
        [cell for cell in order if cell["type"] == "code"]
        if cell_ids is None
        else [cell for cell in order if cell["id"] in set(cell_ids) and cell["type"] == "code"]
    )
    extracted = data_settings(chosen, library_store=library_store)
    missing = not_taken(chosen, order, unresolved_library_inputs=extracted["unresolvedLibraryInputs"])

    issues = extracted["conflicts"]
    if cell_ids is not None and len(chosen) != len(cell_ids):
        issues.append(t("Select existing code cells only, once each."))
    issues.extend(extracted["unresolvedLibraryInputs"])

    pool_entries, effective_library_inputs = _extract_allocation_pool(
        kind, extracted["libraryReads"], extracted["libraryInputs"],
    )
    data = extracted["data"]
    if not (kind == "allocation" and pool_entries and not data):
        if not data or (sum(bool(data.get(k)) for k in ("symbols", "index", "list")) != 1
                        or not data.get("start") or data.get("adjustment", "split_dividend") not in ("raw", "split", "split_dividend")):
            issues.append(t("Specify one universe, a start date and a valid adjustment."))
        elif kind == "allocation" and data.get("timeframe", "1d") != "1d":
            issues.append(t("Allocation requires daily observations."))

    code = _formal_code(chosen, order, kind, issues, library_reads=extracted["libraryReads"])
    declarations = read_parameters(code)
    issues.extend(err["message"] for err in declarations["errors"])
    create_payload: dict[str, Any] = {
        "kind": kind,
        "code": code,
        "libraryInputs": dict(effective_library_inputs),
        **({"mode": "code"} if kind in ("signal", "allocation") else {}),
        **({"params": {"pool": pool_entries}} if pool_entries else {}),
        **({"data": dict(data)} if data else {}),
    }

    return {
        "kind": kind,
        "cellCount": len(chosen),
        "valid": bool(chosen) and not issues,
        "parameters": declarations["parameters"],
        "code": code,
        "data": data,
        "libraryInputs": effective_library_inputs,
        **({"params": {"pool": pool_entries}} if pool_entries else {}),
        "libraryReads": extracted["libraryReads"],
        "unresolvedLibraryInputs": extracted["unresolvedLibraryInputs"],
        "runs": extracted["runs"],
        "conflicts": extracted["conflicts"],
        "found": extracted["found"],
        "notTaken": missing,
        "createPayload": create_payload,
    }
