"""Static AST pre-check and output/security inspection for PyneCore 6.10.7 indicator scripts.

Pure stdlib (``ast`` / ``re`` / ``pathlib``): never imports ``pynecore`` into the Host process.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

_TV_TIMEFRAME_RE = re.compile(r"^(?:|\d+|\d*[SDWM])$")
_MARKET_TIMEFRAME_RE = re.compile(r"^(\d*)(s|m|h|d|w|mo|y)$", re.IGNORECASE)
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")

_PLOT_MAIN_ONLY = frozenset({
    "plot", "plotshape", "plotchar", "plotarrow", "plotcandle", "plotbar",
    "fill", "hline", "bgcolor", "barcolor",
})
_PLOT_OUTPUT_CALLS = frozenset({
    "plot", "plotshape", "plotchar", "plotarrow", "plotcandle", "plotbar",
})
_COLOR_KEYWORDS = frozenset({
    "color", "textcolor", "colorup", "colordown", "wickcolor", "bordercolor",
    "top_color", "bottom_color", "bgcolor", "border_color", "line_color",
    "fill_color", "text_color",
})
_COLOR_POS0_CALLS = frozenset({"bgcolor", "barcolor", "input.color", "color.new"})
_UNSUPPORTED_TICKER = frozenset({"renko", "kagi", "linebreak", "pointfigure"})
_UNSUPPORTED_REQUEST = frozenset({"dividends", "splits", "earnings", "financial", "economic", "quandl"})
_STUB_REQUEST = frozenset({"seed", "footprint", "currency_rate"})
_DRAWING_LIMITS = {
    "line.new": ("line", "max_lines_count"),
    "label.new": ("label", "max_labels_count"),
    "box.new": ("box", "max_boxes_count"),
    "polyline.new": ("polyline", "max_polylines_count"),
}
_BOOL_FUNCS = frozenset({
    "na", "bool", "isinstance", "issubclass", "hasattr", "any", "all",
    "ta.crossover", "ta.crossunder", "ta.cross", "ta.rising", "ta.falling",
    "timeframe.change", "input.bool", "signals.matches_symbol",
})
_SERIES_TYPES = frozenset({"Series", "PersistentSeries", "IBPersistentSeries"})
_PERSISTENT_TYPES = frozenset({"Persistent", "PersistentSeries", "IBPersistentSeries"})
_PYNE_STRIPPED_TYPES = frozenset({"Series", "Persistent", "PersistentSeries", "IBPersistentSeries"})
_NON_SERIES_LIB_COLLECTIONS = frozenset({
    "line.all", "label.all", "box.all", "table.all", "linefill.all", "polyline.all", "matrix.all",
    "timeframe.period", "timeframe.main_period",
})
_BUILTIN_GLOBAL_SERIES = frozenset({
    "open", "high", "low", "close", "volume", "bid", "ask",
    "hl2", "hlc3", "ohlc4", "hlcc4", "time", "time_close",
})
_PYNE_MATH_FORBIDDEN_ATTRS = frozenset({"inf", "nan", "isnan", "isfinite", "isinf"})
_MUTATING_METHODS = frozenset({
    "append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse",
    "update", "setdefault", "popitem", "add", "discard",
})
_MUTATING_LIB_CALLS = frozenset({
    "array.push", "array.pop", "array.set", "array.clear", "array.concat", "array.fill",
    "array.insert", "array.remove", "array.reverse", "array.shift", "array.sort", "array.unshift",
    "matrix.set", "matrix.fill", "matrix.add_col", "matrix.add_row", "matrix.remove_col",
    "matrix.remove_row", "matrix.swap_columns", "matrix.swap_rows", "matrix.reverse",
    "matrix.sort", "matrix.concat",
    "map.put", "map.put_all", "map.remove", "map.clear",
})
_STRATEGY_STATES = frozenset({
    "equity", "eventrades", "grossloss", "grossprofit", "initial_capital",
    "losstrades", "max_drawdown", "max_runup", "netprofit", "openprofit",
    "position_avg_price", "position_size", "wintrades",
})
_EMPTY_SESSION_FLAGS = frozenset({
    "isfirstbar", "isfirstbar_regular", "islastbar", "islastbar_regular",
    "ispremarket", "ispostmarket",
})


@dataclass
class PreflightResult:
    error: str | None = None
    line: int | None = None
    error_file: str | None = None
    warnings: list[str] = field(default_factory=list)
    uses_security: bool = False
    outputs: list[str] = field(default_factory=list)


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f"{func.value.id}.{func.attr}"
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Attribute)
        and isinstance(func.value.value, ast.Name)
    ):
        return f"{func.value.value.id}.{func.value.attr}.{func.attr}"
    return None


def _attr_chain(node: ast.expr) -> str | None:
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _annotation_head(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return node.value.id
    return None


def _annotation_contains_stripped(node: ast.expr | None) -> str | None:
    if node is None:
        return None
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in _PYNE_STRIPPED_TYPES:
            return sub.id
    return None


def _suggest_tv_timeframe(raw: str) -> str | None:
    match = _MARKET_TIMEFRAME_RE.match(raw.strip())
    if not match:
        return None
    count = int(match.group(1) or "1")
    unit = match.group(2).lower()
    if unit == "s":
        return f"{count}S"
    if unit == "m":
        return str(count)
    if unit == "h":
        return str(count * 60)
    if unit == "d":
        return "D" if count == 1 else f"{count}D"
    if unit == "w":
        return "W" if count == 1 else f"{count}W"
    if unit == "mo":
        return "M" if count == 1 else f"{count}M"
    if unit == "y":
        return f"{count * 12}M"
    return None


def _is_bool_expr(node: ast.expr, bool_names: set[str] | None = None) -> bool:
    if isinstance(node, (ast.Compare, ast.BoolOp)):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return True
    if isinstance(node, ast.Name) and bool_names and node.id in bool_names:
        return True
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name in _BOOL_FUNCS:
            return True
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id in ("barstate", "session", "timeframe") and node.attr.startswith("is"):
            return True
    return False


def _is_non_numeric_expr(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        return True
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "color":
        return True
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name and (name.startswith("color.") or name == "Color"):
            return True
    return False


def _comp_iter_triggers_walrus(iter_expr: ast.expr) -> bool:
    """Detect expressions inside a comprehension's ``iter`` where FloatTolerance/PineTruthiness emits ``:=``."""
    for sub in ast.walk(iter_expr):
        if isinstance(sub, ast.Compare):
            if any(isinstance(op, ast.NotEq) for op in sub.ops):
                return True
            if any(isinstance(op, (ast.Eq, ast.LtE, ast.GtE)) for op in sub.ops):
                if not isinstance(sub.left, (ast.Name, ast.Constant)) or any(
                    not isinstance(c, (ast.Name, ast.Constant)) for c in sub.comparators
                ):
                    return True
        elif isinstance(sub, ast.IfExp) and not isinstance(sub.test, (ast.Name, ast.Constant)) and not _is_bool_expr(sub.test):
            return True
        elif isinstance(sub, ast.BoolOp):
            if any(not isinstance(v, (ast.Name, ast.Constant)) and not _is_bool_expr(v) for v in sub.values):
                return True
    return False


def _collect_import_info(tree: ast.Module) -> dict:
    direct_sec_fns: set[str] = set()
    req_mod_aliases: set[str] = set()
    lib_names: set[str] = set()
    imports_pyne_input = False
    imports_pyne_math = False
    imports_pyne_lib = False
    future_lines: list[int] = []
    bad_aliases: list[tuple[int, str]] = []
    range_shadow_lines: list[int] = []
    float_shadow_lines: list[int] = []

    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "__future__":
                future_lines.append(node.lineno)
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                if local == "range":
                    range_shadow_lines.append(node.lineno)
                if local == "float":
                    float_shadow_lines.append(node.lineno)
            if node.module == "pynecore":
                for alias in node.names:
                    if alias.name == "lib":
                        imports_pyne_lib = True
                        if alias.asname and alias.asname != "lib":
                            bad_aliases.append((
                                node.lineno,
                                f"'from pynecore import lib as {alias.asname}' is rejected by PyneCore; "
                                "use 'from pynecore import lib' without aliasing.",
                            ))
                    if alias.name in _PYNE_STRIPPED_TYPES and alias.asname and alias.asname != alias.name:
                        bad_aliases.append((
                            node.lineno,
                            f"Aliasing '{alias.name}' as '{alias.asname}' breaks PyneCore's AST transformer; "
                            f"import '{alias.name}' without 'as'.",
                        ))
            elif node.module == "pynecore.types":
                for alias in node.names:
                    if alias.name in _PYNE_STRIPPED_TYPES and alias.asname and alias.asname != alias.name:
                        bad_aliases.append((
                            node.lineno,
                            f"Aliasing '{alias.name}' as '{alias.asname}' breaks PyneCore's AST transformer; "
                            f"import '{alias.name}' without 'as'.",
                        ))
            elif node.module == "pynecore.lib":
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local = alias.asname or alias.name
                    lib_names.add(local)
                    if alias.name == "input" or alias.asname == "input":
                        imports_pyne_input = True
                    if local == "math" and alias.name == "math":
                        imports_pyne_math = True
                    if alias.name == "request" and alias.asname:
                        req_mod_aliases.add(alias.asname)
            elif node.module == "pynecore.lib.request":
                for alias in node.names:
                    if alias.name in ("security", "security_lower_tf"):
                        direct_sec_fns.add(alias.asname or alias.name)
            elif node.module.startswith("pynecore.lib."):
                for alias in node.names:
                    if alias.name == "input" or alias.asname == "input":
                        imports_pyne_input = True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                if local == "range":
                    range_shadow_lines.append(node.lineno)
                if local == "float":
                    float_shadow_lines.append(node.lineno)
                if alias.name == "pynecore.lib.request" and alias.asname:
                    req_mod_aliases.add(alias.asname)

    return {
        "direct_sec_fns": direct_sec_fns,
        "req_mod_aliases": req_mod_aliases,
        "lib_names": lib_names,
        "imports_pyne_input": imports_pyne_input,
        "imports_pyne_math": imports_pyne_math,
        "imports_pyne_lib": imports_pyne_lib,
        "future_lines": future_lines,
        "bad_aliases": bad_aliases,
        "range_shadow_lines": range_shadow_lines,
        "float_shadow_lines": float_shadow_lines,
    }


def _collect_enum_defs(trees: list[tuple[str | None, ast.Module]]) -> dict[str, list[tuple[str, bool]]]:
    """Map Enum subclass names to ``[(member_name, is_str_value), ...]``."""
    enums: dict[str, list[tuple[str, bool]]] = {}
    for _, tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            base_names = []
            for base in node.bases:
                if isinstance(base, ast.Name):
                    base_names.append(base.id)
                elif isinstance(base, ast.Attribute):
                    base_names.append(base.attr)
            if not any(name in ("Enum", "IntEnum", "StrEnum", "Flag", "IntFlag") for name in base_names):
                continue
            members: list[tuple[str, bool]] = []
            is_int_enum = any(name in ("IntEnum", "IntFlag") for name in base_names)
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    target = stmt.targets[0].id
                    if target.startswith("_"):
                        continue
                    val = stmt.value
                    is_str = (not is_int_enum) and isinstance(val, ast.Constant) and isinstance(val.value, str)
                    members.append((target, is_str))
            enums[node.name] = members
    return enums


def _collect_files(path: Path, root: Path | None) -> list[tuple[str | None, Path]]:
    resolved_path = path.resolve()
    if root is None:
        return [(None, resolved_path)]
    resolved_root = root.resolve()
    files: list[tuple[str | None, Path]] = []
    seen: set[Path] = set()
    if resolved_path.is_file():
        rel = resolved_path.relative_to(resolved_root).as_posix() if resolved_path.is_relative_to(resolved_root) else resolved_path.name
        files.append((rel, resolved_path))
        seen.add(resolved_path)
    for item in sorted(resolved_root.rglob("*.py")):
        if "__pycache__" in item.parts:
            continue
        res = item.resolve()
        if res not in seen:
            files.append((res.relative_to(resolved_root).as_posix(), res))
            seen.add(res)
    return files


def _indicator_decorator(func: ast.FunctionDef) -> tuple[ast.Call, bool] | None:
    """Return ``(decorator_call, is_strategy)`` if ``func`` carries a PyneCore script decorator."""
    for dec in func.decorator_list:
        if isinstance(dec, ast.Call):
            name = _call_name(dec)
            if name in ("script.indicator", "indicator", "lib.script.indicator"):
                return dec, False
            if name in ("script.strategy", "strategy", "lib.script.strategy"):
                return dec, True
    return None


def _extract_plot_outputs(tree: ast.Module) -> list[str]:
    """Static best-effort extraction of plot output column ids from ``main()``."""
    main_fn = next((node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"), None)
    if main_fn is None:
        return []
    outputs: list[str] = []
    seen: set[str] = set()
    for node in ast.walk(main_fn):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name not in _PLOT_OUTPUT_CALLS and (name is None or not name.startswith("lib.") or name[4:] not in _PLOT_OUTPUT_CALLS):
            continue
        short = name[4:] if name.startswith("lib.") else name
        title_node = next((kw.value for kw in node.keywords if kw.arg == "title"), None)
        if title_node is None:
            pos_idx = 1 if short in ("plot", "plotshape", "plotchar", "plotarrow") else 4
            if len(node.args) > pos_idx:
                title_node = node.args[pos_idx]
        if isinstance(title_node, ast.Constant) and isinstance(title_node.value, str):
            base_title = title_node.value
        elif short == "plot":
            base_title = "Plot"
        else:
            continue
        title = base_title
        idx = 0
        while title in seen:
            title = f"{base_title} {idx}"
            idx += 1
        seen.add(title)
        outputs.append(title)
    return outputs


def _format_loc(rel_file: str | None, line: int) -> str:
    return f"{rel_file}:{line}" if rel_file else f"Line {line}"


def _collect_module_globals(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                for sub in ast.walk(tgt):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        names.add(sub.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def _scan_function_locals(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, set[str]]:
    """Collect direct local bindings, Series vars, Persistent vars, and tuple-unpacked targets inside ``fn``."""
    params: set[str] = set()
    for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
        params.add(arg.arg)
    if fn.args.vararg:
        params.add(fn.args.vararg.arg)
    if fn.args.kwarg:
        params.add(fn.args.kwarg.arg)

    assigned: set[str] = set()
    series_vars: set[str] = set()
    persistent_vars: set[str] = set()
    tuple_unpacked: set[str] = set()
    nonlocals: set[str] = set()

    def walk_body(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                assigned.add(stmt.name)
                continue
            if isinstance(stmt, ast.Nonlocal):
                nonlocals.update(stmt.names)
            elif isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    if isinstance(tgt, (ast.Tuple, ast.List)):
                        for sub in ast.walk(tgt):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                                tuple_unpacked.add(sub.id)
                                assigned.add(sub.id)
                    else:
                        for sub in ast.walk(tgt):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                                assigned.add(sub.id)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                name = stmt.target.id
                assigned.add(name)
                head = _annotation_head(stmt.annotation)
                if head in _SERIES_TYPES:
                    series_vars.add(name)
                if head in _PERSISTENT_TYPES:
                    persistent_vars.add(name)
            elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
                assigned.add(stmt.target.id)
            elif isinstance(stmt, ast.For):
                for sub in ast.walk(stmt.target):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        assigned.add(sub.id)
                walk_body(stmt.body)
                walk_body(stmt.orelse)
            elif isinstance(stmt, (ast.If, ast.While)):
                walk_body(stmt.body)
                walk_body(stmt.orelse)
            elif isinstance(stmt, ast.With):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        for sub in ast.walk(item.optional_vars):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                                assigned.add(sub.id)
                walk_body(stmt.body)
            elif isinstance(stmt, ast.Try):
                walk_body(stmt.body)
                for h in stmt.handlers:
                    if h.name:
                        assigned.add(h.name)
                    walk_body(h.body)
                walk_body(stmt.orelse)
                walk_body(stmt.finalbody)
            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    walk_body(case.body)

    walk_body(fn.body)
    return {
        "params": params,
        "assigned": assigned,
        "series": series_vars,
        "persistent": persistent_vars,
        "tuple_unpacked": tuple_unpacked,
        "nonlocals": nonlocals,
    }


def _expr_contains_ta_call(node: ast.expr) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id == "ta":
            return True
        if (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Attribute)
            and isinstance(sub.value.value, ast.Name)
            and sub.value.value.id == "lib"
            and sub.value.attr == "ta"
        ):
            return True
    return False


def _expr_contains_display_attr(node: ast.expr) -> bool:
    for sub in ast.walk(node):
        chain = _attr_chain(sub) if isinstance(sub, ast.Attribute) else None
        if chain and (chain.startswith("display.") or chain.startswith("lib.display.")):
            return True
    return False


def _has_pyne_docstring(tree: ast.Module) -> bool:
    doc = ast.get_docstring(tree)
    return bool(doc and doc.lstrip().startswith("@pyne"))


def check_ast(path: Path, root: Path | None = None) -> PreflightResult:
    """Run Layer-1 static AST pre-check on an indicator file (and all helpers in ``root``)."""
    result = PreflightResult()
    files = _collect_files(path, root)
    parsed: list[tuple[str | None, Path, ast.Module]] = []
    for rel, file_path in files:
        if not file_path.is_file():
            continue
        try:
            tree = ast.parse(file_path.read_bytes(), filename=str(file_path))
        except (SyntaxError, UnicodeDecodeError, ValueError):
            # Syntax errors are reported by PineEngine.describe() with exact PyneCore context.
            continue
        parsed.append((rel, file_path, tree))

    if not parsed:
        return result

    resolved_main = path.resolve()
    enums = _collect_enum_defs([(rel, tree) for rel, _, tree in parsed])

    # Check indicator decorator kwargs on main.py (used for max_*_count & precision warnings).
    indicator_kwargs: set[str] = set()
    for _, file_path, tree in parsed:
        if file_path == resolved_main:
            result.outputs = _extract_plot_outputs(tree)
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and (dec_info := _indicator_decorator(node)) is not None:
                    dec, _is_strat = dec_info
                    indicator_kwargs.update(kw.arg for kw in dec.keywords if kw.arg)

    errors: list[tuple[str | None, int, str]] = []
    warnings: list[str] = []
    warned_drawing_limits: set[str] = set()

    def add_error(rel: str | None, line: int, msg: str) -> None:
        errors.append((rel, line, msg))

    def add_warning(rel: str | None, line: int, msg: str) -> None:
        warnings.append(f"{_format_loc(rel, line)}: {msg}")

    for rel, file_path, tree in parsed:
        is_main_file = file_path == resolved_main
        is_pyne_file = is_main_file or _has_pyne_docstring(tree)
        imp = _collect_import_info(tree)
        has_pyne_input: bool = imp["imports_pyne_input"]
        imports_pyne_math: bool = imp["imports_pyne_math"]
        imports_pyne_lib: bool = imp["imports_pyne_lib"]
        direct_sec_fns: set[str] = imp["direct_sec_fns"]
        req_mod_aliases: set[str] = imp["req_mod_aliases"]
        lib_names: set[str] = imp["lib_names"]
        module_globals = _collect_module_globals(tree)

        for line_no, msg in imp["bad_aliases"]:
            add_error(rel, line_no, msg)
        for line_no in imp["range_shadow_lines"]:
            add_warning(
                rel, line_no,
                "Import named 'range' shadows Python's built-in range() and disables PyneCore's "
                "automatic float-to-int conversion in range(length); rename it.",
            )
        for line_no in imp["float_shadow_lines"]:
            add_warning(
                rel, line_no,
                "Import named 'float' shadows Python's built-in float and breaks PyneCore's float tolerance guards.",
            )

        file_uses_security = False
        file_uses_strategy = False

        # Collect input.* Call nodes that legally live in def main(...) parameter defaults,
        # and verify top-level script decorators & module-level Series/Persistent declarations.
        allowed_input_calls: set[int] = set()
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                head = _annotation_head(node.annotation)
                if head in _SERIES_TYPES:
                    add_error(
                        rel, node.lineno,
                        f"Series variable '{node.target.id}' must be declared inside a function (e.g. def main()), "
                        "not at module top level.",
                    )
                elif head in _PERSISTENT_TYPES:
                    add_error(
                        rel, node.lineno,
                        f"Persistent variable '{node.target.id}' must be declared inside a function (e.g. def main()), "
                        "not at module top level.",
                    )
            elif isinstance(node, ast.FunctionDef):
                dec_info = _indicator_decorator(node)
                if dec_info is not None:
                    dec, is_strat = dec_info
                    if is_strat:
                        file_uses_strategy = True
                    if node.name != "main":
                        add_error(
                            rel, node.lineno,
                            f"@script.{'strategy' if is_strat else 'indicator'} must decorate 'def main(...)', "
                            f"not 'def {node.name}(...)' (PyneCore rejects non-main entry points).",
                        )
                    for kw in dec.keywords:
                        if kw.arg in ("timeframe", "timeframe_gaps") and not (
                            isinstance(kw.value, ast.Constant) and kw.value.value is None
                        ):
                            add_error(
                                rel, kw.lineno,
                                f"indicator({kw.arg}=...) is not supported in PyneCore; remove {kw.arg}=... and use "
                                'request.security(syminfo.tickerid, "<TV_TF>", ...) instead.',
                            )
                if node.name == "main" or dec_info is not None:
                    if node.args.kwonlyargs:
                        add_error(
                            rel, node.lineno,
                            "def main(...) cannot use keyword-only ('*') parameters; PyneCore's InputTransformer "
                            "skips them and leaves input.source() as a raw string. Declare all inputs as normal parameters.",
                        )
                    if node.args.posonlyargs:
                        add_error(
                            rel, node.lineno,
                            "def main(...) cannot use positional-only ('/') parameters; declare inputs as normal parameters.",
                        )
                    for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                        for sub in ast.walk(default):
                            if isinstance(sub, ast.Call):
                                allowed_input_calls.add(id(sub))

        class _Visitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.fn_stack: list[str] = []
                self.class_depth = 0
                self.loop_depth = 0
                self.bool_scopes: list[set[str]] = [set()]
                self.fn_info_stack: list[dict[str, set[str]]] = []
                self.in_main_direct_inner_order: list[str] = []
                self.in_main_inner_capturing: set[str] = set()

            @property
            def _bool_names(self) -> set[str]:
                return self.bool_scopes[-1]

            @property
            def _cur_params(self) -> set[str]:
                return self.fn_info_stack[-1]["params"] if self.fn_info_stack else set()

            @property
            def _cur_locals(self) -> set[str]:
                if not self.fn_info_stack:
                    return set()
                info = self.fn_info_stack[-1]
                return info["params"] | info["assigned"]

            @property
            def _enclosing_persistent(self) -> set[str]:
                out: set[str] = set()
                for info in self.fn_info_stack[:-1]:
                    out |= info["persistent"]
                return out

            def _warn_shadow_builtin(self, name: str, lineno: int, kind: str = "Variable") -> None:
                if name == "range":
                    add_warning(
                        rel, lineno,
                        f"{kind} named 'range' shadows Python's built-in range() and disables PyneCore's "
                        "automatic float-to-int conversion in range(length); rename it (e.g. 'bar_range').",
                    )
                elif name == "float":
                    add_warning(
                        rel, lineno,
                        f"{kind} named 'float' shadows Python's built-in float and breaks PyneCore's float tolerance guards.",
                    )

            def _check_lib_name_shadow(self, name: str, lineno: int) -> None:
                if not is_pyne_file or name not in lib_names:
                    return
                # ImportNormalizer skips def parameters, but rewrites all other local/loop/comp/lambda bindings to lib.<name>!
                if name in self._cur_params:
                    return
                add_error(
                    rel, lineno,
                    f"Binding local/loop variable '{name}' shadows '{name}' imported from pynecore.lib; "
                    f"PyneCore's ImportNormalizer silently rewrites reads of '{name}' to 'lib.{name}'. "
                    f"Rename the local variable (e.g. '{name}_val') or use 'from pynecore import lib'.",
                )

            def _check_binding_target(self, target: ast.expr, *, check_lib_shadow: bool = True) -> None:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        self._warn_shadow_builtin(sub.id, sub.lineno)
                        if check_lib_shadow:
                            self._check_lib_name_shadow(sub.id, sub.lineno)

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self._warn_shadow_builtin(node.name, node.lineno, kind="Class")
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign):
                        bad = _annotation_contains_stripped(stmt.annotation)
                        if bad and is_pyne_file:
                            add_error(
                                rel, stmt.lineno,
                                f"Class field annotation uses '{bad}', which PyneCore strips from imports "
                                "(causing NameError at import time); use plain Python types on class/UDT fields.",
                            )
                self.class_depth += 1
                self.generic_visit(node)
                self.class_depth -= 1

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._warn_shadow_builtin(node.name, node.lineno, kind="Function")
                if node.args.posonlyargs and node.name != "main":
                    add_error(
                        rel, node.lineno,
                        f"Function '{node.name}' uses positional-only ('/') parameters, which collide with "
                        "PyneCore's injected state/closure arguments; remove '/'.",
                    )
                if is_pyne_file:
                    bad_ret = _annotation_contains_stripped(node.returns)
                    if bad_ret:
                        add_error(
                            rel, node.lineno,
                            f"Return annotation of '{node.name}' uses '{bad_ret}', which PyneCore strips from imports "
                            "(causing NameError at import time); annotate return type with plain float/int/bool.",
                        )
                    for arg in (*node.args.posonlyargs, *node.args.kwonlyargs):
                        bad_arg = _annotation_contains_stripped(arg.annotation)
                        if bad_arg:
                            add_error(
                                rel, arg.lineno,
                                f"Parameter '{arg.arg}' uses '{bad_arg}' in a posonly/kwonly position "
                                "(PyneCore strips the import -> NameError); use normal parameters or plain types.",
                            )
                    for arg in node.args.args:
                        bad_arg = _annotation_contains_stripped(arg.annotation)
                        if bad_arg and bad_arg == "Persistent":
                            add_error(
                                rel, arg.lineno,
                                f"Parameter '{arg.arg}' cannot be annotated with 'Persistent' "
                                "(PyneCore strips the import -> NameError); declare Persistent inside the function body.",
                            )

                fn_info = _scan_function_locals(node)
                fn_bools: set[str] = set()
                pos_args = [*node.args.posonlyargs, *node.args.args]
                defaults_offset = len(pos_args) - len(node.args.defaults)
                for idx, arg in enumerate(pos_args):
                    self._warn_shadow_builtin(arg.arg, arg.lineno, kind="Parameter")
                    default = node.args.defaults[idx - defaults_offset] if idx >= defaults_offset else None
                    if (
                        (isinstance(arg.annotation, ast.Name) and arg.annotation.id == "bool")
                        or (default is not None and _is_bool_expr(default))
                    ):
                        fn_bools.add(arg.arg)
                for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                    self._warn_shadow_builtin(arg.arg, arg.lineno, kind="Parameter")
                    if (
                        (isinstance(arg.annotation, ast.Name) and arg.annotation.id == "bool")
                        or (default is not None and _is_bool_expr(default))
                    ):
                        fn_bools.add(arg.arg)

                # Inside main(), detect direct nested sibling defs that capture main locals (for forward-call check).
                saved_order = self.in_main_direct_inner_order
                saved_capturing = self.in_main_inner_capturing
                if self.fn_stack == [] and node.name == "main":
                    main_locals = fn_info["params"] | fn_info["assigned"]
                    direct_defs = [s for s in node.body if isinstance(s, ast.FunctionDef)]
                    direct_names = {d.name for d in direct_defs}
                    capturing: set[str] = set()
                    for inner in direct_defs:
                        inner_info = _scan_function_locals(inner)
                        inner_bound = inner_info["params"] | inner_info["assigned"]
                        for sub in ast.walk(inner):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                                if sub.id in main_locals and sub.id not in inner_bound and sub.id not in direct_names:
                                    capturing.add(inner.name)
                                    break
                    self.in_main_direct_inner_order = [d.name for d in direct_defs]
                    self.in_main_inner_capturing = capturing

                self.fn_stack.append(node.name)
                self.fn_info_stack.append(fn_info)
                self.bool_scopes.append(fn_bools)
                self.generic_visit(node)
                self.bool_scopes.pop()
                self.fn_info_stack.pop()
                self.fn_stack.pop()
                self.in_main_direct_inner_order = saved_order
                self.in_main_inner_capturing = saved_capturing

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Lambda(self, node: ast.Lambda) -> None:
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    self._warn_shadow_builtin(arg.arg, arg.lineno, kind="Lambda parameter")
                    self._check_lib_name_shadow(arg.arg, arg.lineno)
                self.generic_visit(node)

            def visit_Global(self, node: ast.Global) -> None:
                add_error(
                    rel, node.lineno,
                    "The 'global' statement is rejected by PyneCore's AST transformer; use Persistent[T] inside main() "
                    "or pass state as function arguments instead.",
                )

            def visit_Delete(self, node: ast.Delete) -> None:
                cur_persistent = self.fn_info_stack[-1]["persistent"] if self.fn_info_stack else set()
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id in cur_persistent:
                        add_error(
                            rel, node.lineno,
                            f"'del {tgt.id}' on a Persistent variable corrupts PyneCore's state vector; "
                            f"assign '{tgt.id} = None' or '{tgt.id} = na(float)' instead.",
                        )
                    elif self.fn_stack and isinstance(tgt, (ast.Subscript, ast.Attribute)):
                        root_name = self._root_name(tgt)
                        if root_name and root_name in module_globals and root_name not in self._cur_locals:
                            add_error(
                                rel, node.lineno,
                                f"Deleting from module-level '{root_name}' inside a function is rejected by "
                                "PyneCore's OuterWriteTransformer; keep mutable state in Persistent[...] inside main().",
                            )
                self.generic_visit(node)

            @staticmethod
            def _root_name(node: ast.expr) -> str | None:
                cur = node
                while isinstance(cur, (ast.Subscript, ast.Attribute)):
                    cur = cur.value
                return cur.id if isinstance(cur, ast.Name) else None

            def _check_outer_mutation_target(self, tgt: ast.expr, lineno: int) -> None:
                if not self.fn_stack or not is_pyne_file:
                    return
                if isinstance(tgt, (ast.Subscript, ast.Attribute)):
                    root_name = self._root_name(tgt)
                    if root_name and root_name in module_globals and root_name not in self._cur_locals:
                        add_error(
                            rel, lineno,
                            f"Mutating module-level '{root_name}' inside a function is rejected by PyneCore's "
                            "OuterWriteTransformer; declare mutable state with Persistent[...] inside main().",
                        )

            def _check_bool_op_fallback(self, value: ast.expr, lineno: int) -> None:
                if isinstance(value, ast.BoolOp) and isinstance(value.op, (ast.Or, ast.And)):
                    if any(not _is_bool_expr(item, self._bool_names) for item in value.values):
                        op_str = "or" if isinstance(value.op, ast.Or) else "and"
                        add_warning(
                            rel, lineno,
                            f"'a {op_str} b' is coerced to bool by PyneCore's PineTruthinessTransformer (returns True/False "
                            "instead of the operand); to pick a fallback value, write 'a if a else b' or 'nz(a, b)'.",
                        )

            def _track_bool_assign(self, target: ast.expr, value: ast.expr | None, annotation: ast.expr | None = None) -> None:
                if not isinstance(target, ast.Name):
                    return
                ann_is_bool = (
                    (isinstance(annotation, ast.Name) and annotation.id == "bool")
                    or (
                        isinstance(annotation, ast.Subscript)
                        and isinstance(annotation.slice, ast.Name)
                        and annotation.slice.id == "bool"
                    )
                )
                if ann_is_bool or (value is not None and _is_bool_expr(value, self._bool_names)):
                    self._bool_names.add(target.id)
                else:
                    self._bool_names.discard(target.id)

            def visit_Assign(self, node: ast.Assign) -> None:
                enclosing_pers = self._enclosing_persistent
                cur_nonlocals = self.fn_info_stack[-1]["nonlocals"] if self.fn_info_stack else set()
                cur_series = self.fn_info_stack[-1]["series"] if self.fn_info_stack else set()
                for tgt in node.targets:
                    self._check_binding_target(tgt)
                    self._check_outer_mutation_target(tgt, node.lineno)
                    if isinstance(tgt, ast.Name) and tgt.id in enclosing_pers and tgt.id in cur_nonlocals:
                        add_error(
                            rel, node.lineno,
                            f"Reassigning enclosing Persistent variable '{tgt.id}' via 'nonlocal' inside a nested "
                            "function silently fails or raises UnboundLocalError in PyneCore; return the new value to "
                            "main() or mutate a Persistent dict/list/@udt instead.",
                        )
                if len(node.targets) > 1 and cur_series:
                    hit = next(
                        (tgt.id for tgt in node.targets if isinstance(tgt, ast.Name) and tgt.id in cur_series),
                        None,
                    )
                    if hit is not None:
                        add_error(
                            rel, node.lineno,
                            f"Chained assignment ('a = b = ...') does not update Series buffer '{hit}' in PyneCore; "
                            "assign each Series variable in its own statement.",
                        )
                self._check_bool_op_fallback(node.value, node.lineno)
                for tgt in node.targets:
                    self._track_bool_assign(tgt, node.value)
                self.generic_visit(node)

            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                self._check_binding_target(node.target)
                self._check_outer_mutation_target(node.target, node.lineno)
                head = _annotation_head(node.annotation)
                if is_pyne_file and self.class_depth > 0 and self.fn_stack and head in (_SERIES_TYPES | _PERSISTENT_TYPES):
                    add_error(
                        rel, node.lineno,
                        f"{head} cannot be declared inside a class method; use @udt data classes with standalone functions.",
                    )
                if is_pyne_file and self.fn_stack and head in _SERIES_TYPES and node.value is None:
                    if isinstance(node.target, ast.Name):
                        unpacked = self.fn_info_stack[-1]["tuple_unpacked"]
                        if node.target.id not in unpacked:
                            add_error(
                                rel, node.lineno,
                                f"Series variable '{node.target.id}: {head}[...]' has no initializer and will stay "
                                f"NA permanently in PyneCore; initialize it at declaration (e.g. '{node.target.id}: "
                                "Series[float] = na(float)').",
                            )
                if is_pyne_file and self.fn_stack:
                    # Compound annotation like `x: Series[float] | None = ...` leaves stripped `Series` -> NameError.
                    if head not in _PYNE_STRIPPED_TYPES:
                        bad = _annotation_contains_stripped(node.annotation)
                        if bad:
                            add_error(
                                rel, node.lineno,
                                f"Compound annotation containing '{bad}' causes NameError at import time; "
                                f"use direct '{bad}[T]' or plain Python type.",
                            )
                if node.value is not None:
                    self._check_bool_op_fallback(node.value, node.lineno)
                self._track_bool_assign(node.target, node.value, node.annotation)
                self.generic_visit(node)

            def visit_AugAssign(self, node: ast.AugAssign) -> None:
                self._check_binding_target(node.target)
                self._check_outer_mutation_target(node.target, node.lineno)
                self.generic_visit(node)

            def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
                self._check_binding_target(node.target)
                self.generic_visit(node)

            def visit_Return(self, node: ast.Return) -> None:
                if node.value is not None:
                    self._check_bool_op_fallback(node.value, node.lineno)
                self.generic_visit(node)

            def visit_For(self, node: ast.For) -> None:
                self._check_binding_target(node.target)
                self.loop_depth += 1
                self.generic_visit(node)
                self.loop_depth -= 1

            def visit_While(self, node: ast.While) -> None:
                self.loop_depth += 1
                self.generic_visit(node)
                self.loop_depth -= 1

            def visit_With(self, node: ast.With) -> None:
                for item in node.items:
                    if item.optional_vars is not None:
                        self._check_binding_target(item.optional_vars)
                self.generic_visit(node)

            def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
                if node.name:
                    self._warn_shadow_builtin(node.name, node.lineno, kind="Exception variable")
                    self._check_lib_name_shadow(node.name, node.lineno)
                self.generic_visit(node)

            def _visit_comprehension(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
                for gen in node.generators:
                    self._check_binding_target(gen.target)
                    if is_pyne_file and _comp_iter_triggers_walrus(gen.iter):
                        add_error(
                            rel, gen.iter.lineno,
                            "Comparison/conditional expression inside a comprehension iterable triggers a PyneCore "
                            "walrus rewrite ('SyntaxError: assignment expression cannot be used in a comprehension "
                            "iterable expression'); assign the iterable to a local variable before the comprehension.",
                        )
                self.loop_depth += 1
                self.generic_visit(node)
                self.loop_depth -= 1

            visit_ListComp = _visit_comprehension
            visit_SetComp = _visit_comprehension
            visit_DictComp = _visit_comprehension
            visit_GeneratorExp = _visit_comprehension

            def visit_BinOp(self, node: ast.BinOp) -> None:
                if _expr_contains_display_attr(node.left) or _expr_contains_display_attr(node.right):
                    add_warning(
                        rel, node.lineno,
                        "Arithmetic/bitmask ops on display.* (e.g. 'display.all - display.status_line' or "
                        "'display.pane + display.data_window') silently hide plots in PyneCore because display.* "
                        "values are sequential IntEnum 0..5, not bitflags; pass a single display.* constant instead.",
                    )
                self.generic_visit(node)

            def visit_Compare(self, node: ast.Compare) -> None:
                if (
                    len(node.ops) == 1
                    and isinstance(node.ops[0], ast.NotEq)
                    and len(node.comparators) == 1
                    and ast.dump(node.left) == ast.dump(node.comparators[0])
                ):
                    add_warning(
                        rel, node.lineno,
                        "'x != x' is always False in PyneCore due to float comparison tolerance; use na(x) to test for missing values.",
                    )
                if is_pyne_file:
                    operands = [node.left, *node.comparators]
                    for left_op, op, right_op in zip(operands, node.ops, operands[1:]):
                        if isinstance(op, (ast.Eq, ast.NotEq)):
                            if (isinstance(left_op, ast.Constant) and left_op.value is None) or (
                                isinstance(right_op, ast.Constant) and right_op.value is None
                            ):
                                add_error(
                                    rel, node.lineno,
                                    "Use 'is None' / 'is not None' instead of '== None' / '!= None' "
                                    "(PyneCore's float tolerance rewrites '== None' to 'x - None' and crashes on floats/Pine ints).",
                                )
                        elif isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                            if _is_non_numeric_expr(left_op) or _is_non_numeric_expr(right_op):
                                add_error(
                                    rel, node.lineno,
                                    "PyneCore's float tolerance rewrites '<'/'<=' /'>'/'>=' to subtraction (a - b), "
                                    "which crashes on strings, tuples, lists, and Colors; use operator.lt/le/gt/ge or compare numbers.",
                                )
                self.generic_visit(node)

            def visit_Subscript(self, node: ast.Subscript) -> None:
                if isinstance(node.value, ast.Call):
                    callee = _call_name(node.value)
                    if callee and (callee.startswith("ta.") or callee.startswith("lib.ta.")):
                        fn_part = callee.removeprefix("lib.")
                        add_error(
                            rel, node.lineno,
                            f"Direct subscript on {fn_part}(...)[...] fails at runtime ('float' object is not subscriptable); "
                            f"assign it to a typed Series variable first (e.g. val: Series[float] = {fn_part}(...), then val[1]).",
                        )
                elif is_pyne_file and isinstance(node.value, ast.Attribute):
                    chain = _attr_chain(node.value)
                    short_chain = chain.removeprefix("lib.") if chain else None
                    if short_chain and (
                        short_chain in _NON_SERIES_LIB_COLLECTIONS or short_chain.startswith("syminfo.")
                    ):
                        add_error(
                            rel, node.lineno,
                            f"Direct subscripting on '{short_chain}[...]' is mis-rewritten by PyneCore as a bar-history "
                            f"Series buffer (returns NA on [-1] or crashes on slices); assign to a local variable first "
                            f"(e.g. 'items = {short_chain}; items[...]').",
                        )
                elif is_pyne_file and isinstance(node.value, ast.Name):
                    # Warn when a module-level non-main helper subscripts builtin price/time series.
                    if (
                        len(self.fn_stack) == 1
                        and self.fn_stack[0] != "main"
                        and node.value.id in _BUILTIN_GLOBAL_SERIES
                        and node.value.id in lib_names
                        and node.value.id not in self._cur_locals
                    ):
                        add_warning(
                            rel, node.lineno,
                            f"Subscripting builtin series '{node.value.id}[...]' inside top-level helper "
                            f"'{self.fn_stack[0]}' tracks the helper's call count rather than chart bars when called "
                            f"conditionally; pass '{node.value.id}[...]' from main() or call the helper unconditionally.",
                        )
                self.generic_visit(node)

            def visit_Attribute(self, node: ast.Attribute) -> None:
                # Detect bare `ta.vwap` property usage (not part of a Call's func).
                if isinstance(node.value, ast.Name) and node.value.id == "ta" and node.attr == "vwap":
                    if id(node) not in vwap_call_funcs:
                        add_warning(
                            rel, node.lineno,
                            "Bare ta.vwap without an explicit anchor returns na in TALYX because exchange session "
                            'hours are empty; call ta.vwap(hlc3, timeframe.change("D")) instead.',
                        )
                if is_pyne_file and imports_pyne_math and isinstance(node.value, ast.Name) and node.value.id == "math":
                    if node.attr in _PYNE_MATH_FORBIDDEN_ATTRS and "math" not in self._cur_locals:
                        add_error(
                            rel, node.lineno,
                            f"'math.{node.attr}' does not exist on pynecore.lib.math (raises SyntaxError); "
                            "use float('inf'), na(float), na(x), or 'import math as py_math'.",
                        )
                if isinstance(node.value, ast.Name) and node.value.id == "session" and node.attr in _EMPTY_SESSION_FLAGS:
                    add_warning(
                        rel, node.lineno,
                        f"session.{node.attr} is always False in TALYX because exchange session hours are empty; "
                        'use timeframe.change("D") or time(timeframe.period, "HHMM-HHMM", "tz") instead.',
                    )
                if (
                    is_pyne_file
                    and not imports_pyne_lib
                    and isinstance(node.value, ast.Attribute)
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id == "lib"
                ):
                    add_error(
                        rel, node.lineno,
                        f"Variable named 'lib' with chained attribute 'lib.{node.value.attr}.{node.attr}' causes "
                        "PyneCore's ImportNormalizer to inject 'import pynecore.lib." + node.value.attr + "' "
                        "(ModuleNotFoundError); rename the variable.",
                    )
                self.generic_visit(node)

            def visit_Call(self, node: ast.Call) -> None:
                nonlocal file_uses_security
                name = _call_name(node)
                short = name.removeprefix("lib.") if name else None

                # Computed callee with ta.* (e.g. (ta.ema if c else ta.sma)(...) or fns[k](...)).
                if is_pyne_file and not isinstance(node.func, (ast.Name, ast.Attribute)) and _expr_contains_ta_call(node.func):
                    add_error(
                        rel, node.lineno,
                        "Calling ta.* via a computed/ternary/subscript callee skips PyneCore state isolation "
                        "and crashes with TypeError; use explicit if/elif branches or bind to a plain variable.",
                    )

                # Forward call between direct inner defs of main() when target captures main locals.
                if (
                    len(self.fn_stack) == 2
                    and self.fn_stack[0] == "main"
                    and isinstance(node.func, ast.Name)
                    and node.func.id in self.in_main_inner_capturing
                    and self.fn_stack[1] in self.in_main_direct_inner_order
                ):
                    caller_idx = self.in_main_direct_inner_order.index(self.fn_stack[1])
                    callee_idx = self.in_main_direct_inner_order.index(node.func.id)
                    if callee_idx > caller_idx:
                        add_error(
                            rel, node.lineno,
                            f"Inner function '{self.fn_stack[1]}' forward-calls later inner function '{node.func.id}' "
                            "which captures main() locals (breaks PyneCore's ClosureArgumentsTransformer); "
                            f"define '{node.func.id}' before '{self.fn_stack[1]}' or pass values explicitly.",
                        )

                # 1. Track security usage + validate security calls.
                is_security_call = short in ("request.security", "request.security_lower_tf") or (
                    short is not None and (
                        short in direct_sec_fns
                        or any(short in (f"{alias}.security", f"{alias}.security_lower_tf") for alias in req_mod_aliases)
                    )
                )
                if is_security_call:
                    result.uses_security = True
                    file_uses_security = True
                    if self.loop_depth > 0:
                        add_warning(
                            rel, node.lineno,
                            f"{short}() inside a loop shares one security context (bound to the first iteration's "
                            "symbol/timeframe); unroll into separate call sites.",
                        )
                    sym_node = next((kw.value for kw in node.keywords if kw.arg == "symbol"),
                                    node.args[0] if node.args else None)
                    if (
                        short == "request.security_lower_tf"
                        and isinstance(sym_node, ast.Call)
                        and (_call_name(sym_node) or "").removeprefix("lib.") == "ticker.heikinashi"
                    ):
                        add_error(
                            rel, node.lineno,
                            "request.security_lower_tf(ticker.heikinashi(...), ...) raises NotImplementedError in "
                            "PyneCore 6.10.7; request raw intrabars and compute Heikin Ashi manually.",
                        )
                    expr_node = next((kw.value for kw in node.keywords if kw.arg == "expression"),
                                     node.args[2] if len(node.args) > 2 else None)
                    if expr_node is not None:
                        for sub in ast.walk(expr_node):
                            if (
                                isinstance(sub, ast.Attribute)
                                and isinstance(sub.value, ast.Name)
                                and sub.value.id == "strategy"
                                and sub.attr in _STRATEGY_STATES
                            ):
                                add_error(
                                    rel, sub.lineno,
                                    f"'strategy.{sub.attr}' cannot be used inside request.security() expression "
                                    "(raises SyntaxError); read it outside request.security().",
                                )

                # 2. ta.* placement rules (module top-level, class methods, loops).
                if short and short.startswith("ta."):
                    if not self.fn_stack:
                        add_error(
                            rel, node.lineno,
                            f"Stateful call '{short}()' at module top level raises SyntaxError in PyneCore; "
                            "move it inside def main().",
                        )
                    elif self.class_depth > 0:
                        add_error(
                            rel, node.lineno,
                            f"Stateful call '{short}()' inside a class method skips PyneCore state isolation "
                            "and crashes with TypeError; move it to a standalone function or main().",
                        )
                    elif self.loop_depth > 0:
                        add_warning(
                            rel, node.lineno,
                            f"Calling '{short}()' inside a loop/comprehension shares one rolled-back state slot "
                            "across all iterations (silently wrong values); unroll call sites or track state in Persistent[list].",
                        )

                # 3. Bare int() / float() arity check (rewritten to 1-arg safe_int / safe_float).
                if is_pyne_file and isinstance(node.func, ast.Name) and node.func.id in ("int", "float"):
                    if node.func.id not in self._cur_locals:
                        if len(node.args) != 1 or node.keywords:
                            fn_name = node.func.id
                            add_error(
                                rel, node.lineno,
                                f"Bare '{fn_name}()' with {len(node.args)} arg(s) fails because PyneCore rewrites it "
                                f"to 1-arg safe_{fn_name}(x); use 'builtins.{fn_name}(...)' (or 0 / 0.0 for zero-arg).",
                            )

                # 4. OuterWriteTransformer mutating method / array/matrix/map calls on module-level globals.
                if self.fn_stack and is_pyne_file:
                    if isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATING_METHODS:
                        root_name = self._root_name(node.func.value)
                        if root_name and root_name in module_globals and root_name not in self._cur_locals:
                            add_error(
                                rel, node.lineno,
                                f"Calling mutating method '.{node.func.attr}()' on module-level '{root_name}' inside "
                                "a function raises SyntaxError in PyneCore's OuterWriteTransformer; move state to "
                                "Persistent[...] inside main().",
                            )
                    if short in _MUTATING_LIB_CALLS and node.args:
                        root_name = self._root_name(node.args[0])
                        if root_name and root_name in module_globals and root_name not in self._cur_locals:
                            add_error(
                                rel, node.lineno,
                                f"Mutating module-level '{root_name}' via '{short}()' inside a function raises "
                                "SyntaxError in PyneCore's OuterWriteTransformer; move state to Persistent[...] inside main().",
                            )

                # 5. input.* outside def main(...) parameter defaults.
                if short and (short.startswith("input.") or (short == "input" and has_pyne_input)):
                    if id(node) not in allowed_input_calls:
                        add_error(
                            rel, node.lineno,
                            f"{short}() must be declared as a default value of a def main(...) parameter "
                            '(e.g. def main(length: int = input.int(14, "Length")):), not in a function body or at module top-level.',
                        )
                    if short == "input.enum":
                        self._check_input_enum(node)
                    elif short == "input.signal_channel":
                        self._check_input_signal_channel(node)

                # 6. plot*/hline/fill/bgcolor/barcolor inside a helper function (not directly in main()).
                if short in _PLOT_MAIN_ONLY:
                    if self.fn_stack and self.fn_stack != ["main"]:
                        helper = self.fn_stack[-1]
                        add_error(
                            rel, node.lineno,
                            f"{short}() can only be called directly inside def main(), not in helper function '{helper}'; "
                            f"return values from '{helper}' and call {short}() in main().",
                        )

                # 7. plot(..., linestyle=...) silently ignored.
                if short == "plot" and any(kw.arg == "linestyle" for kw in node.keywords):
                    add_warning(
                        rel, node.lineno,
                        "plot(..., linestyle=...) is ignored in PyneCore 6.10.7; linestyle only applies to hline() and line.new().",
                    )

                # 8. request.security / timeframe.* non-TV timeframe strings.
                if is_security_call:
                    tf_node = next((kw.value for kw in node.keywords if kw.arg == "timeframe"),
                                   node.args[1] if len(node.args) > 1 else None)
                    self._check_timeframe_arg(tf_node, short or "request.security")
                elif short in ("timeframe.change", "timeframe.in_seconds"):
                    tf_node = next((kw.value for kw in node.keywords if kw.arg == "timeframe"),
                                   node.args[0] if node.args else None)
                    self._check_timeframe_arg(tf_node, short)

                # 9. Color arguments given hex strings, OR Color("#F00") 3/4-digit shorthand bug.
                if short in ("Color", "color.Color"):
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        raw = node.args[0].value
                        digits = raw.removeprefix("#")
                        if raw.startswith("#") and len(digits) in (3, 4) and all(c in "0123456789abcdefABCDEF" for c in digits):
                            expanded = "".join(c * 2 for c in digits).upper()
                            add_error(
                                rel, node.args[0].lineno,
                                f'color.Color("{raw}") misparses 3/4-digit hex shorthand as dark/wrong color; '
                                f'use full 6/8-digit hex "#{expanded}".',
                            )
                else:
                    for kw in node.keywords:
                        if kw.arg in _COLOR_KEYWORDS:
                            self._check_color_arg(kw.value, kw.arg)
                    if short in _COLOR_POS0_CALLS and node.args:
                        self._check_color_arg(node.args[0], short)

                # 10. Unsupported / stubbed ticker.* and request.* APIs.
                if short and short.startswith("ticker.") and short.split(".", 1)[1] in _UNSUPPORTED_TICKER:
                    add_error(
                        rel, node.lineno,
                        f"{short}() is not implemented in PyneCore 6.10.7 and raises NotImplementedError at runtime.",
                    )
                if short and short.startswith("request."):
                    req_fn = short.split(".", 1)[1]
                    if req_fn in _UNSUPPORTED_REQUEST:
                        add_error(
                            rel, node.lineno,
                            f"{short}() is not implemented in PyneCore 6.10.7 and raises NotImplementedError at runtime.",
                        )
                    elif req_fn in _STUB_REQUEST:
                        add_warning(
                            rel, node.lineno,
                            f"{short}() is a stub in PyneCore 6.10.7 / TALYX and always returns na/nan.",
                        )

                # 11. Bare ta.vwap(src) without anchor.
                if short == "ta.vwap":
                    has_anchor = len(node.args) >= 2 or any(kw.arg == "anchor" for kw in node.keywords)
                    if not has_anchor:
                        add_warning(
                            rel, node.lineno,
                            "ta.vwap() without an explicit anchor returns na in TALYX because exchange session "
                            'hours are empty; pass anchor=timeframe.change("D") (e.g. ta.vwap(hlc3, timeframe.change("D"))).',
                        )

                # 12. string.tostring(..., format.inherit) without indicator precision=.
                if short in ("string.tostring", "str.tostring") and "precision" not in indicator_kwargs:
                    fmt_node = next((kw.value for kw in node.keywords if kw.arg == "format"),
                                    node.args[1] if len(node.args) > 1 else None)
                    if fmt_node is not None and _attr_chain(fmt_node) in ("format.inherit", "lib.format.inherit"):
                        add_warning(
                            rel, node.lineno,
                            "string.tostring(..., format.inherit) raises AssertionError when @script.indicator(...) "
                            'has no precision=; pass an explicit format (e.g. "#.##" or format.mintick) or set precision=.',
                        )

                # 13. Drawing max_*_count default 50 warning.
                if short in _DRAWING_LIMITS:
                    kind, kw_name = _DRAWING_LIMITS[short]
                    if kw_name not in indicator_kwargs and kw_name not in warned_drawing_limits:
                        warned_drawing_limits.add(kw_name)
                        add_warning(
                            rel, node.lineno,
                            f"Script calls {short}() without setting {kw_name} in @script.indicator(...) "
                            f"(default is 50); raise {kw_name} if more {kind}s are needed.",
                        )

                # 14. alertcondition non-literal title or in helper file.
                if short == "alertcondition":
                    title_node = next(
                        (kw.value for kw in node.keywords if kw.arg == "title"),
                        node.args[1] if len(node.args) > 1 else None,
                    )
                    if not is_main_file:
                        add_warning(
                            rel, node.lineno,
                            "alertcondition() in a helper module is not discovered by Chart's alert picker; "
                            "call alertcondition() directly in main.py.",
                        )
                    elif title_node is not None and not (
                        isinstance(title_node, ast.Constant) and isinstance(title_node.value, str)
                    ):
                        add_warning(
                            rel, node.lineno,
                            "alertcondition() title should be a string literal so Chart's alert picker can list it statically.",
                        )

                self.generic_visit(node)

            def _check_input_signal_channel(self, node: ast.Call) -> None:
                defval = next((kw.value for kw in node.keywords if kw.arg == "defval"),
                              node.args[0] if node.args else None)
                if defval is None:
                    return
                if isinstance(defval, ast.Constant) and not isinstance(defval.value, str):
                    add_error(
                        rel, node.lineno,
                        'input.signal_channel() default value must be a string channel id (typically "").',
                    )

            def _check_input_enum(self, node: ast.Call) -> None:
                defval = next((kw.value for kw in node.keywords if kw.arg == "defval"),
                              node.args[0] if node.args else None)
                if defval is None:
                    return
                if isinstance(defval, ast.Constant):
                    add_error(
                        rel, node.lineno,
                        "input.enum() requires an Enum member (e.g. MyMode.FAST with string values), not a bare literal.",
                    )
                    return
                if isinstance(defval, ast.Attribute) and isinstance(defval.value, ast.Name):
                    enum_cls = defval.value.id
                    members = enums.get(enum_cls)
                    if members and any(not is_str for _, is_str in members):
                        add_error(
                            rel, node.lineno,
                            f"input.enum() enum class '{enum_cls}' has non-string member values; "
                            "use StrEnum or string member values so Chart's settings UI can persist changes.",
                        )

            def _check_timeframe_arg(self, arg: ast.expr | None, api: str) -> None:
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    return
                tf = arg.value
                if _TV_TIMEFRAME_RE.match(tf):
                    return
                suggestion = _suggest_tv_timeframe(tf)
                hint = f' (use "{suggestion}" instead)' if suggestion else ""
                add_error(
                    rel, arg.lineno,
                    f"{api}() requires TradingView uppercase timeframe strings "
                    f'(e.g. "1", "15", "60", "240", "D", "W", "M"), got "{tf}"{hint}.',
                )

            def _check_color_arg(self, arg: ast.expr | None, label: str) -> None:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _HEX_COLOR_RE.match(arg.value):
                    add_error(
                        rel, arg.lineno,
                        f"Color argument '{label}' received hex string \"{arg.value}\"; PyneCore requires a Color object "
                        f'— use color.rgb(r, g, b), color.new(...), color.Color("{arg.value}"), or color.* constants.',
                    )

        vwap_call_funcs: set[int] = set()
        for sub in ast.walk(tree):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                if isinstance(sub.func.value, ast.Name) and sub.func.value.id == "ta" and sub.func.attr == "vwap":
                    vwap_call_funcs.add(id(sub.func))

        _Visitor().visit(tree)

        if is_pyne_file and imp["future_lines"] and (file_uses_security or file_uses_strategy):
            add_error(
                rel, imp["future_lines"][0],
                "Remove 'from __future__ import ...' when using request.security* or @script.strategy "
                "(PyneCore inserts generated imports at line 1, causing SyntaxError); Python 3.13 supports 'X | Y' natively.",
            )

    if errors:
        first_rel, first_line, first_msg = errors[0]
        result.error = f"{first_rel}: {first_msg}" if first_rel and first_rel != path.name else first_msg
        result.line = first_line
        result.error_file = first_rel
    result.warnings = warnings
    return result


def uses_security(path: Path, root: Path | None = None) -> bool:
    return check_ast(path, root).uses_security


def extract_outputs(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except (SyntaxError, UnicodeDecodeError, ValueError):
        return []
    return _extract_plot_outputs(tree)
