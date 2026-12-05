"""Vectorized AST formula evaluator for the Market Screener.

Decomposed out of ``screener_formula.py`` into focused node evaluators so every
AST node type, comparison rule, indicator call, and math call stays compact and testable.
"""

from __future__ import annotations

import ast
import math
from typing import TYPE_CHECKING, Any

import numpy as np
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .. import ta_vec

if TYPE_CHECKING:
    from ..screener_formula import _EvalContext

_PRICE_FIELDS = frozenset({"open", "high", "low", "close"})
_SERIES_NON_PRICE = frozenset({"volume", "turnover", "buyVolume", "sellVolume", "delta", "poc"})
_CONST_NAMES: dict[str, Any] = {"True": True, "False": False, "None": None}
_WINDOW_TA_2ARG = {
    "sma": ta_vec.sma,
    "ema": ta_vec.ema,
    "rma": ta_vec.rma,
    "stdev": ta_vec.stdev,
    "highest": ta_vec.highest,
    "lowest": ta_vec.lowest,
    "sum": ta_vec.rolling_sum,
    "ref": ta_vec.shift,
    "shift": ta_vec.shift,
}


def to_bool_mask(arr: Any) -> np.ndarray:
    """Convert any 1D numeric/boolean/object array to a boolean mask where NaN/Inf are False."""
    a = np.asarray(arr)
    if a.dtype == np.bool_:
        return a
    if np.issubdtype(a.dtype, np.floating):
        return np.isfinite(a) & (a != 0)
    if np.issubdtype(a.dtype, np.integer):
        return a != 0
    return np.asarray(
        [
            bool(x) and not (isinstance(x, float) and (math.isnan(x) or math.isinf(x)))
            for x in a.tolist()
        ],
        dtype=bool,
    )


def _eval_name(name: str, ctx: _EvalContext, *, in_indicator: bool) -> Any:
    if name in _CONST_NAMES:
        return _CONST_NAMES[name]
    if name in _PRICE_FIELDS:
        return ctx.adj[name] if in_indicator else ctx.raw[name]
    if name.startswith("raw_") and name[4:] in _PRICE_FIELDS:
        return ctx.raw[name[4:]]
    if name.startswith("adj_") and name[4:] in _PRICE_FIELDS:
        return ctx.adj[name[4:]]
    if name in _SERIES_NON_PRICE:
        if name in ctx.adj and ctx.adj[name].shape[1] > 0:
            return ctx.adj[name] if in_indicator else ctx.raw[name]
        if name in ctx.snapshots:
            return ctx.snapshots[name]
        return ctx.raw.get(name, np.full(ctx.n, np.nan, dtype=np.float64))
    if name == "buy_volume":
        return ctx.adj["buyVolume"] if in_indicator else ctx.raw["buyVolume"]
    if name == "sell_volume":
        return ctx.adj["sellVolume"] if in_indicator else ctx.raw["sellVolume"]
    metric_val = ctx.metric_1d(name)
    if metric_val is not None:
        return metric_val
    if name in ctx.text:
        return ctx.text[name]
    raise ContractError("invalid_input", t("Unknown field {name} in formula", name=name))


def _eval_unary(node: ast.UnaryOp, ctx: _EvalContext, *, in_indicator: bool) -> Any:
    val = _eval_node(node.operand, ctx, in_indicator=in_indicator)
    if isinstance(node.op, ast.USub):
        return -val
    if isinstance(node.op, ast.UAdd):
        return +val
    if isinstance(node.op, ast.Not):
        return ~to_bool_mask(ctx.last_1d(val))
    raise ContractError("invalid_input", t("Unsupported unary operator in formula"))


def _eval_bool_op(node: ast.BoolOp, ctx: _EvalContext) -> np.ndarray:
    vals = [to_bool_mask(ctx.last_1d(_eval_node(v, ctx, in_indicator=False))) for v in node.values]
    acc = vals[0].copy()
    if isinstance(node.op, ast.And):
        for v in vals[1:]:
            acc &= v
    elif isinstance(node.op, ast.Or):
        for v in vals[1:]:
            acc |= v
    return acc


def _eval_bin_op(node: ast.BinOp, ctx: _EvalContext, *, in_indicator: bool) -> Any:
    lv = _eval_node(node.left, ctx, in_indicator=in_indicator)
    rv = _eval_node(node.right, ctx, in_indicator=in_indicator)
    if isinstance(lv, np.ndarray) and isinstance(rv, np.ndarray) and lv.ndim != rv.ndim:
        lv, rv = ctx.last_1d(lv), ctx.last_1d(rv)
    with np.errstate(divide="ignore", invalid="ignore"):
        if isinstance(node.op, ast.Add):
            return lv + rv
        if isinstance(node.op, ast.Sub):
            return lv - rv
        if isinstance(node.op, ast.Mult):
            return lv * rv
        if isinstance(node.op, ast.Div):
            return lv / rv
        if isinstance(node.op, ast.Pow):
            return lv ** rv
        if isinstance(node.op, ast.Mod):
            return lv % rv
    raise ContractError("invalid_input", t("Unsupported arithmetic operator in formula"))


def _finite_not_equal(lv: Any, rv: Any, n: int) -> np.ndarray:
    """Evaluate ``lv != rv`` while ensuring NaN/Inf floats evaluate strictly to False."""
    neq = lv != rv
    if isinstance(lv, np.ndarray) and np.issubdtype(lv.dtype, np.floating):
        neq = neq & np.isfinite(lv)
    elif isinstance(lv, (float, np.floating)) and not np.isfinite(lv):
        neq = np.zeros(n, dtype=bool)
    if isinstance(rv, np.ndarray) and np.issubdtype(rv.dtype, np.floating):
        neq = neq & np.isfinite(rv)
    elif isinstance(rv, (float, np.floating)) and not np.isfinite(rv):
        neq = np.zeros(n, dtype=bool)
    return neq


def _eval_compare_pair(op: ast.cmpop, left: Any, right: Any, ctx: _EvalContext) -> np.ndarray:
    lv = ctx.last_1d(left)
    if isinstance(op, (ast.In, ast.NotIn)):
        choices = set(right) if isinstance(right, (tuple, list, set)) else {right}
        mask = np.asarray([item in choices for item in lv.tolist()], dtype=bool)
        return mask if isinstance(op, ast.In) else ~mask
    if isinstance(op, (ast.Gt, ast.GtE, ast.Lt, ast.LtE)) and (left is None or right is None):
        raise ContractError("invalid_input", t("Ordered comparison in formula cannot use null"))
    rv = ctx.last_1d(right)
    with np.errstate(invalid="ignore"):
        try:
            if isinstance(op, ast.Gt):
                return lv > rv
            if isinstance(op, ast.GtE):
                return lv >= rv
            if isinstance(op, ast.Lt):
                return lv < rv
            if isinstance(op, ast.LtE):
                return lv <= rv
            if isinstance(op, ast.Eq):
                return lv == rv
            if isinstance(op, ast.NotEq):
                return _finite_not_equal(lv, rv, ctx.n)
            raise ContractError("invalid_input", t("Unsupported comparison operator in formula"))
        except TypeError as exc:
            raise ContractError("invalid_input", t("Ordered comparison in formula cannot use null")) from exc


def _eval_compare(node: ast.Compare, ctx: _EvalContext, *, in_indicator: bool) -> np.ndarray:
    left = _eval_node(node.left, ctx, in_indicator=in_indicator)
    acc = np.ones(ctx.n, dtype=bool)
    for op, comp in zip(node.ops, node.comparators, strict=True):
        right = _eval_node(comp, ctx, in_indicator=in_indicator)
        acc &= _eval_compare_pair(op, left, right, ctx)
        left = right
    return acc


def _eval_between(node: ast.Call, ctx: _EvalContext, *, in_indicator: bool) -> np.ndarray:
    if len(node.args) != 2:
        raise ContractError("invalid_input", t("between(lo, hi) takes 2 arguments"))
    assert isinstance(node.func, ast.Attribute)
    target_raw = _eval_node(node.func.value, ctx, in_indicator=in_indicator)
    lo_raw = _eval_node(node.args[0], ctx, in_indicator=in_indicator)
    hi_raw = _eval_node(node.args[1], ctx, in_indicator=in_indicator)
    if target_raw is None or lo_raw is None or hi_raw is None:
        raise ContractError("invalid_input", t("Ordered comparison in formula cannot use null"))
    target = ctx.last_1d(target_raw)
    lo = ctx.last_1d(lo_raw)
    hi = ctx.last_1d(hi_raw)
    try:
        with np.errstate(invalid="ignore"):
            return (target >= lo) & (target <= hi)
    except TypeError as exc:
        raise ContractError("invalid_input", t("Ordered comparison in formula cannot use null")) from exc


def _eval_macd(fn: str, args: list[ast.expr], ctx: _EvalContext) -> np.ndarray:
    if len(args) == 0:
        src, fast, slow, sig = ctx.adj["close"], 12, 26, 9
    elif len(args) == 3 and isinstance(args[0], ast.Constant):
        src = ctx.adj["close"]
        fast, slow, sig = (int(_eval_node(a, ctx, in_indicator=False)) for a in args)
    else:
        src = _eval_node(args[0], ctx, in_indicator=True)
        fast = int(_eval_node(args[1], ctx, in_indicator=False)) if len(args) > 1 else 12
        slow = int(_eval_node(args[2], ctx, in_indicator=False)) if len(args) > 2 else 26
        sig = int(_eval_node(args[3], ctx, in_indicator=False)) if len(args) > 3 else 9
    line, signal_line, hist = ta_vec.macd(src, fast, slow, sig)
    return line if fn == "macd" else signal_line if fn == "macd_signal" else hist


def _eval_bbands(fn: str, args: list[ast.expr], ctx: _EvalContext) -> np.ndarray:
    if len(args) == 0:
        src, n, mult = ctx.adj["close"], 20, 2.0
    else:
        src = _eval_node(args[0], ctx, in_indicator=True)
        n = int(_eval_node(args[1], ctx, in_indicator=False)) if len(args) > 1 else 20
        mult = float(_eval_node(args[2], ctx, in_indicator=False)) if len(args) > 2 else 2.0
    mid, upper, lower = ta_vec.bbands(src, n, mult)
    return upper if fn == "bb_upper" else lower if fn == "bb_lower" else mid


def _eval_indicator_call(fn: str, args: list[ast.expr], ctx: _EvalContext) -> Any:
    if fn in _WINDOW_TA_2ARG:
        src = _eval_node(args[0], ctx, in_indicator=True)
        n = int(_eval_node(args[1], ctx, in_indicator=False))
        return _WINDOW_TA_2ARG[fn](src, n)
    if fn == "rsi":
        if len(args) == 1:
            src, n = ctx.adj["close"], int(_eval_node(args[0], ctx, in_indicator=False))
        else:
            src = _eval_node(args[0], ctx, in_indicator=True)
            n = int(_eval_node(args[1], ctx, in_indicator=False))
        return ta_vec.rsi(src, n)
    if fn in ("macd", "macd_signal", "macd_hist"):
        return _eval_macd(fn, args, ctx)
    if fn == "atr":
        n = int(_eval_node(args[0], ctx, in_indicator=False)) if args else 14
        return ta_vec.atr(ctx.adj["high"], ctx.adj["low"], ctx.adj["close"], n)
    if fn in ("bbands", "bb_mid", "bb_upper", "bb_lower"):
        return _eval_bbands(fn, args, ctx)
    if fn in ("change", "pct_change", "ret"):
        src = _eval_node(args[0], ctx, in_indicator=True)
        n = int(_eval_node(args[1], ctx, in_indicator=False)) if len(args) > 1 else 1
        return ta_vec.pct_change(src, n)
    if fn == "diff":
        src = _eval_node(args[0], ctx, in_indicator=True)
        n = int(_eval_node(args[1], ctx, in_indicator=False)) if len(args) > 1 else 1
        return ta_vec.diff(src, n)
    if fn == "rank":
        return ta_vec.rank_pct(_eval_node(args[0], ctx, in_indicator=True))
    return _eval_math_call(fn, args, ctx)


def _eval_math_call(fn: str, args: list[ast.expr], ctx: _EvalContext) -> Any:
    if fn == "abs":
        return np.abs(_eval_node(args[0], ctx, in_indicator=False))
    if fn == "sqrt":
        with np.errstate(invalid="ignore"):
            return np.sqrt(_eval_node(args[0], ctx, in_indicator=False))
    if fn == "log":
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.log(_eval_node(args[0], ctx, in_indicator=False))
    if fn == "min":
        a = ctx.last_1d(_eval_node(args[0], ctx, in_indicator=False))
        b = ctx.last_1d(_eval_node(args[1], ctx, in_indicator=False))
        return np.fmin(a, b)
    if fn == "max":
        a = ctx.last_1d(_eval_node(args[0], ctx, in_indicator=False))
        b = ctx.last_1d(_eval_node(args[1], ctx, in_indicator=False))
        return np.fmax(a, b)
    raise ContractError("invalid_input", t("Unknown function {fn} in formula", fn=fn))


def _eval_call(node: ast.Call, ctx: _EvalContext, *, in_indicator: bool) -> Any:
    if isinstance(node.func, ast.Attribute) and node.func.attr == "between":
        return _eval_between(node, ctx, in_indicator=in_indicator)
    if not isinstance(node.func, ast.Name):
        raise ContractError("invalid_input", t("Unsupported call in formula"))
    return _eval_indicator_call(node.func.id, node.args, ctx)


def _eval_node(node: ast.AST, ctx: _EvalContext, *, in_indicator: bool = False) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return tuple(_eval_node(elt, ctx, in_indicator=in_indicator) for elt in node.elts)
    if isinstance(node, ast.Name):
        return _eval_name(node.id, ctx, in_indicator=in_indicator)
    if isinstance(node, ast.UnaryOp):
        return _eval_unary(node, ctx, in_indicator=in_indicator)
    if isinstance(node, ast.BoolOp):
        return _eval_bool_op(node, ctx)
    if isinstance(node, ast.BinOp):
        return _eval_bin_op(node, ctx, in_indicator=in_indicator)
    if isinstance(node, ast.Compare):
        return _eval_compare(node, ctx, in_indicator=in_indicator)
    if isinstance(node, ast.Call):
        return _eval_call(node, ctx, in_indicator=in_indicator)
    raise ContractError("invalid_input", t("Unsupported expression {kind} in formula", kind=type(node).__name__))


def eval_formula_ast(tree: ast.Expression, ctx: _EvalContext) -> np.ndarray:
    """Evaluate a parsed formula AST against ``ctx``, returning a 1D array of length N.

    - Inside any indicator/window call (``in_indicator=True``), ``open/high/low/close`` resolve
      to **adjusted** 2D arrays (``ctx.adj``).
    - Outside indicator calls (price-level expressions like ``close > 10``), ``open/high/low/close``
      resolve to **raw** 2D arrays (``ctx.raw``).
    - Booleanization treats ``NaN`` and ``Inf`` strictly as ``False`` (never NumPy's ``bool(nan) == True``).
    """
    return ctx.last_1d(_eval_node(tree.body, ctx, in_indicator=False))
