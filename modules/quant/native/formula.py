"""Pure-vectorized 47-operator signal formula engine (zero Qlib, zero catastrophic cancellation).

Parsing and static validation require only the standard library (`parse`, `check`, `reach`,
`leaves`, `instruments`, `inputs`, `to_code`). Evaluation operates on 2-D float64 wide tables
(bars x instruments) using three high-performance vectorized buckets:
1. pandas Cython rolling (with per-column centering for shift-invariant moments):
   Mean, Sum, Std, Var, Skew, Kurt, Quantile, Count, plus EMA, Ref, Delta.
2. bottleneck C-level moving windows:
   Max, Min, Med, Rank (mapped `(r + 1) / 2` to `[0, 1]`), IdxMax, IdxMin (0-based offset from
   today, explicitly `NaN` when today is `NaN`).
3. Column-chunked `sliding_window_view` with window-local centering (zero catastrophic
   cancellation even on `1e6`-shifted data):
   WMA (exact weighted average, fixing Qlib double-division), Slope, Rsquare, Resi, Mad,
   plus window-centered Cov and Corr.

A formula is strictly causal by construction: negative shifts are rejected unless `ahead=True`
is explicitly passed for label reach analysis.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .fundamentals import STANDARD_FINANCIAL_METRICS
from .i18n import mark

try:
    import bottleneck as _bn
except ImportError:  # pragma: no cover
    _bn = None


# ---------------------------------------------------------------------------------------------------------------- declarations
@dataclass(frozen=True)
class Operator:
    name: str
    group: str
    kind: str
    args: tuple
    help: str
    optional: int = 0

    @property
    def signature(self):
        names = {"x": "x", "n": "n", "q": "q", "s": '"…"', "f": "$industry"}
        parts, seen = [], {}
        for index, arg in enumerate(self.args):
            label = names[arg]
            if arg == "x":
                seen["x"] = seen.get("x", 0) + 1
                label = "x" if seen["x"] == 1 else "y" if seen["x"] == 2 else "z"
            parts.append(label if index < len(self.args) - self.optional else f"[{label}]")
        return f"{self.name}({', '.join(parts)})"


def _ops():
    ts, elem, cs, other = "Over time", "Math and logic", "Across names", "Other series"
    rolling = [
        ("Mean", "average over the last n bars"),
        ("Sum", "sum over the last n bars"),
        ("Std", "sample standard deviation over the last n bars (ddof=1)"),
        ("Var", "sample variance over the last n bars (ddof=1)"),
        ("Skew", "sample skewness over the last n bars"),
        ("Kurt", "excess kurtosis over the last n bars"),
        ("Max", "highest value over the last n bars"),
        ("Min", "lowest value over the last n bars"),
        ("Med", "median over the last n bars"),
        ("Mad", "mean absolute deviation over the last n bars"),
        ("Slope", "OLS linear regression slope over the last n bars"),
        ("Rsquare", "OLS linear regression R-squared over the last n bars"),
        ("Resi", "OLS linear regression residual of today over the last n bars"),
        ("Rank", "rank of today among the last n bars, mapped to [0, 1]"),
        ("Count", "count of finite observations over the last n bars"),
        ("EMA", "exponential moving average with span n (adjust=False)"),
        ("WMA", "linearly weighted moving average over the last n bars"),
        ("IdxMax", "0-based bars since the highest in the last n bars (0 = today)"),
        ("IdxMin", "0-based bars since the lowest in the last n bars (0 = today)"),
        ("Delta", "x minus x n bars earlier"),
    ]
    items = [Operator("Ref", ts, "ts", ("x", "n"), "x n bars earlier; n must be 1 or more")]
    items += [Operator(name, ts, "ts", ("x", "n"), text) for name, text in rolling]
    items += [
        Operator("Quantile", ts, "ts", ("x", "n", "q"), "the q quantile over the last n bars"),
        Operator("Corr", ts, "ts", ("x", "x", "n"), "Pearson correlation of x and y over the last n bars"),
        Operator("Cov", ts, "ts", ("x", "x", "n"), "sample covariance of x and y over the last n bars"),
    ]
    items += [
        Operator("CSRank", cs, "cs", ("x",), "rank across names each bar, 0 to 1"),
        Operator("CSZScore", cs, "cs", ("x",), "z-score across names each bar"),
        Operator("CSDemean", cs, "cs", ("x",), "minus the mean across names each bar"),
        Operator("IndRank", cs, "cs", ("x",), "rank inside each industry each bar, 0 to 1"),
        Operator("Neutralize", cs, "cs", ("x", "f", "x"), "residual after industry dummies and log size each bar", optional=2),
    ]
    items += [
        Operator("Abs", elem, "elem", ("x",), "absolute value"),
        Operator("Log", elem, "elem", ("x",), "natural log"),
        Operator("Sign", elem, "elem", ("x",), "-1, 0 or 1"),
        Operator("Power", elem, "elem", ("x", "q"), "x to the power q"),
        Operator("If", elem, "elem", ("x", "x", "x"), "y where x holds, else z"),
        Operator("Greater", elem, "elem", ("x", "x"), "the larger of x and y"),
        Operator("Less", elem, "elem", ("x", "x"), "the smaller of x and y"),
        Operator("Gt", elem, "elem", ("x", "x"), "1 where x > y"),
        Operator("Ge", elem, "elem", ("x", "x"), "1 where x >= y"),
        Operator("Lt", elem, "elem", ("x", "x"), "1 where x < y"),
        Operator("Le", elem, "elem", ("x", "x"), "1 where x <= y"),
        Operator("Eq", elem, "elem", ("x", "x"), "1 where x == y"),
        Operator("Ne", elem, "elem", ("x", "x"), "1 where x != y"),
        Operator("And", elem, "elem", ("x", "x"), "both hold"),
        Operator("Or", elem, "elem", ("x", "x"), "either holds"),
        Operator("Not", elem, "elem", ("x",), "does not hold"),
    ]
    items += [
        Operator("ChangeInstrument", other, "series", ("s", "x"), "x computed on another instrument of this data, such as an index or benchmark"),
        Operator("TResample", other, "series", ("x", "s"), "x on a slower calendar (1w, 1m), carried forward once each period has closed"),
    ]
    return {item.name: item for item in items}


OPERATORS = _ops()
OPERATOR_NAMES: tuple[str, ...] = tuple(OPERATORS.keys())
OPERATOR_GROUPS = ("Over time", "Across names", "Math and logic", "Other series")
PRICE_FIELDS = {
    "$open": "Open",
    "$high": "High",
    "$low": "Low",
    "$close": "Close",
    "$volume": mark("Volume"),
    "$turnover": mark("Real trading turnover"),
    "$vwap": mark("Real turnover-based VWAP (NaN when source lacks real turnover)"),
    "$amount": mark("Dollar volume (real turnover when present, else close * volume)"),
    "$buy_volume": mark("Taker buy volume (when provided by Market)"),
    "$sell_volume": mark("Taker sell volume (when provided by Market)"),
    "$delta": mark("Order-flow volume delta (buy_volume - sell_volume)"),
    "$spread": mark("Bid-ask spread on bar (when provided by Market)"),
    "$open_interest": mark("Derivatives open interest (point-in-time)"),
    "$open_interest_value": mark("Derivatives open interest notional value in quote currency (point-in-time)"),
    "$long_short_account_ratio": mark("Long/short account ratio (point-in-time)"),
    "$long_account_ratio": mark("Long account share (point-in-time)"),
    "$short_account_ratio": mark("Short account share (point-in-time)"),
    "$top_trader_account_ratio": mark("Top trader long/short account ratio (point-in-time)"),
    "$top_trader_long_account": mark("Top trader long account share (point-in-time)"),
    "$top_trader_short_account": mark("Top trader short account share (point-in-time)"),
    "$top_trader_position_ratio": mark("Top trader long/short position ratio (point-in-time)"),
    "$top_trader_long_position": mark("Top trader long position share (point-in-time)"),
    "$top_trader_short_position": mark("Top trader short position share (point-in-time)"),
    "$taker_volume": mark("Taker buy/sell volume ratio (point-in-time)"),
    "$liq_long": mark("Long position liquidations in USD (causal bar flow)"),
    "$liq_short": mark("Short position liquidations in USD (causal bar flow)"),
    "$liq_total": mark("Total liquidations in USD (long + short, causal bar flow)"),
    "$liq_net": mark("Net liquidation flow in USD (short - long, causal bar flow)"),
    "$liq_count": mark("Liquidation event count (tick-covered bars only; NaN for periodic aggregators)"),
    "$funding_rate": mark("Latest settled perpetual funding rate (causal)"),
    "$mark_open": mark("Perpetual mark price open (causal)"),
    "$mark_high": mark("Perpetual mark price high (causal)"),
    "$mark_low": mark("Perpetual mark price low (causal)"),
    "$mark_close": mark("Perpetual mark price close (causal)"),
    "$index_open": mark("Perpetual index price open (causal)"),
    "$index_high": mark("Perpetual index price high (causal)"),
    "$index_low": mark("Perpetual index price low (causal)"),
    "$index_close": mark("Perpetual index price close (causal)"),
    "$premium": mark("Perpetual premium index close (causal)"),
    "$premium_open": mark("Perpetual premium index open (causal)"),
    "$premium_high": mark("Perpetual premium index high (causal)"),
    "$premium_low": mark("Perpetual premium index low (causal)"),
    "$premium_close": mark("Perpetual premium index close (causal)"),
    "$is_st": mark("China A-share ST / *ST status flag (1 = ST, 0 = normal, NaN non-CN)"),
    "$margin_balance": mark("China A-share margin financing balance (causal T+1 15:00 CST)"),
    "$margin_buy": mark("China A-share margin financing buy amount (causal T+1 15:00 CST)"),
    "$margin_net_buy": mark("China A-share margin financing net buy amount (causal T+1 15:00 CST)"),
    "$short_balance": mark("China A-share securities lending balance (causal T+1 15:00 CST)"),
    "$margin_total": mark("China A-share total margin & securities lending balance (causal T+1 15:00 CST)"),
}
FUNDAMENTAL_FIELDS: dict[str, str] = {f"${name}": name for name in STANDARD_FINANCIAL_METRICS}
CLASSIFICATION = {"$industry"}


def declared_operators():
    """The 47 operators the formula box offers, as the contract describes them."""
    return [{"name": item.name, "group": item.group, "signature": item.signature, "help": item.help} for item in OPERATORS.values()]


# ---------------------------------------------------------------------------------------------------------------- real $vwap
def compute_real_vwap(
    raw_turnover: np.ndarray,
    raw_volume: np.ndarray,
    raw_close: np.ndarray,
    raw_low: np.ndarray,
    raw_high: np.ndarray,
    adj_close: np.ndarray,
    *,
    source_names: list[str] | None = None,
    venue_ids: list[str] | None = None,
    asset_classes: list[str] | None = None,
) -> np.ndarray:
    """Compute real turnover-based ``$vwap`` in adjusted price coordinates.

    Formula: ``(raw_turnover / raw_volume) * (adj_close / raw_close)``.
    Guards:
    - Requires ``raw_turnover > 0 & raw_volume > 0 & raw_close > 0``.
    - Requires ``raw_vwap`` within ``[raw_low, raw_high]`` (1e-6 relative tolerance).
    - Explicitly returns ``NaN`` when source lacks real turnover, when source/venue is
      Gate spot (degenerate volume), or when the current bar exhibits
      exact ``raw_vwap == raw_close`` degeneracy across ``high > low`` bars.
    - NEVER falls back to ``(H + L + C) / 3``.
    """
    rt = np.asarray(raw_turnover, dtype=np.float64)
    rv = np.asarray(raw_volume, dtype=np.float64)
    rc = np.asarray(raw_close, dtype=np.float64)
    rl = np.asarray(raw_low, dtype=np.float64)
    rh = np.asarray(raw_high, dtype=np.float64)
    ac = np.asarray(adj_close, dtype=np.float64)

    valid = (
        np.isfinite(rt) & np.isfinite(rv) & np.isfinite(rc) & np.isfinite(ac)
        & (rt > 0.0) & (rv > 0.0) & (rc > 0.0)
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        raw_vwap = np.where(valid, rt / rv, np.nan)

    in_range = (
        np.isfinite(raw_vwap)
        & np.isfinite(rl) & np.isfinite(rh)
        & (raw_vwap >= rl * (1.0 - 1e-6))
        & (raw_vwap <= rh * (1.0 + 1e-6))
    )
    raw_vwap = np.where(in_range, raw_vwap, np.nan)

    def _is_gate_spot(src: str, venue: str, acls: str) -> bool:
        src_low = src.lower()
        venue_low = venue.lower()
        acls_low = acls.lower()
        return ("gate" in src_low or "gate" in venue_low) and (
            "perp" not in acls_low and "swap" not in acls_low and "future" not in acls_low
        )

    # A reconstructed close * volume conveys no independent transaction price.
    spread = (rh - rl) > 1e-9 * np.maximum(rc, 1.0)
    raw_vwap[spread & (np.abs(raw_vwap - rc) <= 1e-10 * np.maximum(rc, 1.0))] = np.nan
    columns = raw_vwap.reshape(len(raw_vwap), -1)
    for j in range(columns.shape[1]):
        src, venue, kind = (v if isinstance(v, str) else v[j] if v else ""
                            for v in (source_names, venue_ids, asset_classes))
        if _is_gate_spot(src, venue, kind):
            columns[:, j] = np.nan

    with np.errstate(divide="ignore", invalid="ignore"):
        adj_vwap = np.where(np.isfinite(raw_vwap), raw_vwap * (ac / rc), np.nan)
    adj_vwap[~np.isfinite(adj_vwap)] = np.nan
    return adj_vwap


# ---------------------------------------------------------------------------------------------------------------- parser & validator
class FormulaError(ValueError):
    """A mistake at a place in the formula: `kind` is function, field, brackets, future or syntax; `at` and `length` are character offsets."""

    def __init__(self, kind, at, length, message, fix=None):
        super().__init__(message)
        self.kind, self.at, self.length, self.message, self.fix = kind, at, length, message, fix

    def to_dict(self):
        return {"kind": self.kind, "at": self.at, "length": self.length, "message": self.message, **({"fix": self.fix} if self.fix else {})}


@dataclass
class Node:
    kind: str  # num, str, field, call, neg, bin
    at: int
    length: int
    value: object = None
    args: list = field(default_factory=list)

    def text(self, source):
        return source[self.at:self.at + self.length]


FIELD_PATTERN = r"\$[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_-]+)*"
FIELD_RE = re.compile(FIELD_PATTERN)
TOKEN = re.compile(
    rf"\s*(?:(?P<num>\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)|(?P<field>{FIELD_PATTERN})|(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<str>\"[^\"]*\"|'[^']*')|(?P<op>>=|<=|==|!=|[-+*/()<>,&|]))"
)


def _tokens(source):
    tokens, index = [], 0
    while index < len(source):
        if source[index].isspace():
            index += 1
            continue
        match = TOKEN.match(source, index)
        if match is None or match.end() == index:
            raise FormulaError("syntax", index, 1, f"{source[index]!r} cannot be read here")
        kind = match.lastgroup
        start = match.start(kind)
        tokens.append((kind, match.group(kind), start))
        index = match.end()
    tokens.append(("end", "", len(source)))
    return tokens


def _distance(a, b):
    row = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        previous, row[0] = row[0], i
        for j in range(1, len(b) + 1):
            kept = row[j]
            row[j] = min(row[j] + 1, row[j - 1] + 1, previous + (a[i - 1] != b[j - 1]))
            previous = kept
    return row[-1]


def closest_operator(name):
    lower = name.lower()
    for item in OPERATORS:
        if lower.startswith(item.lower()) or item.lower().startswith(lower):
            return item
    ranked = sorted(OPERATORS, key=lambda item: _distance(lower, item.lower()))
    edits = _distance(lower, ranked[0].lower()) if ranked else None
    return ranked[0] if edits is not None and edits <= 2 and edits < len(lower) / 2 else None


class _Parser:
    def __init__(self, source):
        self.source, self.tokens, self.position = source, _tokens(source), 0

    def peek(self):
        return self.tokens[self.position]

    def take(self):
        token = self.tokens[self.position]
        self.position += 1
        return token

    def expect(self, value):
        kind, text, at = self.take()
        if text != value:
            if value == ")":
                raise FormulaError("brackets", at, 0 if kind == "end" else len(text), "A bracket is not closed" if kind == "end" else f"Expected ) before {text!r}")
            raise FormulaError("syntax", at, len(text) or 1, f"Expected {value!r}" + (f" before {text!r}" if text else " at the end"))

    def parse(self):
        node = self.expression()
        kind, text, at = self.peek()
        if kind != "end":
            if text == ")":
                raise FormulaError("brackets", at, 1, "This ) has no (")
            raise FormulaError("syntax", at, len(text), f"{text!r} cannot follow here; an operator such as + or * is missing")
        return node

    def binary(self, level):
        levels = [("|",), ("&",), (">", "<", ">=", "<=", "==", "!="), ("+", "-"), ("*", "/")]
        if level == len(levels):
            return self.unary()
        left = self.binary(level + 1)
        while self.peek()[0] == "op" and self.peek()[1] in levels[level]:
            _, operator, _at = self.take()
            right = self.binary(level + 1)
            left = Node("bin", left.at, right.at + right.length - left.at, operator, [left, right])
        return left

    def expression(self):
        return self.binary(0)

    def unary(self):
        kind, text, at = self.peek()
        if kind == "op" and text in "+-" and text:
            self.take()
            operand = self.unary()
            return operand if text == "+" else Node("neg", at, operand.at + operand.length - at, None, [operand])
        return self.atom()

    def atom(self):
        kind, text, at = self.take()
        if kind == "num":
            return Node("num", at, len(text), float(text))
        if kind == "str":
            return Node("str", at, len(text), text[1:-1])
        if kind == "field":
            return Node("field", at, len(text), text)
        if kind == "name":
            if self.peek()[1] != "(":
                raise FormulaError("syntax", at, len(text), f"{text} needs ( after it" if text in OPERATORS else f"Unknown name {text}; fields start with $")
            self.take()
            args = []
            if self.peek()[1] != ")":
                args.append(self.expression())
                while self.peek()[1] == ",":
                    self.take()
                    args.append(self.expression())
            closing = self.peek()
            self.expect(")")
            return Node("call", at, closing[2] + 1 - at, text, args)
        if text == "(":
            inner = self.expression()
            closing = self.peek()
            self.expect(")")
            return Node(inner.kind, at, closing[2] + 1 - at, inner.value, inner.args) if inner.kind in {"bin", "neg"} else inner
        if kind == "end":
            raise FormulaError("syntax", at, 0, "The formula ends where a value is needed")
        if text == ")":
            raise FormulaError("brackets", at, 1, "This ) has no (")
        raise FormulaError("syntax", at, len(text), f"{text!r} cannot start a value")


def _scan(source, fields):
    for match in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", source):
        if match.group(1) not in OPERATORS:
            fix = closest_operator(match.group(1))
            raise FormulaError("function", match.start(1), len(match.group(1)), f"Unknown function {match.group(1)}", fix)
    for match in FIELD_RE.finditer(source):
        declared = fields.get(match.group(0)) if fields is not None else {}
        if declared is None:
            known = [name for name, item in fields.items() if not item.get("unavailable")]
            near = min(known, key=lambda name: _distance(match.group(0).lower(), name.lower()), default=None)
            fix = near if near is not None and _distance(match.group(0).lower(), near.lower()) <= 2 else None
            raise FormulaError("field", match.start(), len(match.group(0)), f"Unknown field {match.group(0)}", fix)
        if declared.get("unavailable"):
            raise FormulaError("field", match.start(), len(match.group(0)), f"{match.group(0)} is not available: {declared['unavailable']}")
    depth = 0
    for index, character in enumerate(source):
        depth += character == "("
        if character == ")":
            depth -= 1
            if depth < 0:
                raise FormulaError("brackets", index, 1, "This ) has no (")
    if depth > 0:
        raise FormulaError("brackets", len(source), 0, "A bracket is not closed" if depth == 1 else f"{depth} brackets are not closed")


def _whole(node, source=None):
    if node.kind == "neg" and node.args[0].kind == "num":
        return -node.args[0].value
    return node.value if node.kind == "num" else None


_ROLLING_WINDOW = {
    "Mean", "Sum", "Std", "Var", "Skew", "Kurt", "Max", "Min", "Med", "Mad",
    "Slope", "Rsquare", "Resi", "Rank", "Count", "EMA", "WMA", "IdxMax", "IdxMin",
    "Quantile", "Corr", "Cov",
}
RESAMPLE = {"1w": "W-FRI", "1m": "M"}


def _check_call(node, source, ahead=False):
    operator = OPERATORS[node.value]
    low, high = len(operator.args) - operator.optional, len(operator.args)
    if not low <= len(node.args) <= high:
        count = f"{low}" if low == high else f"{low} to {high}"
        raise FormulaError("function", node.at, len(node.value), f"{node.value} takes {count} argument{'s' if high > 1 else ''}: {operator.signature}")
    for spec, arg in zip(operator.args, node.args, strict=False):
        if spec == "n":
            value = _whole(arg, source)
            if value is None or value != int(value):
                raise FormulaError("function", arg.at, arg.length, f"{node.value} needs a whole number of bars here")
            if value < 0 and ahead and node.value == "Ref":
                continue
            if value < 0 and ahead:
                raise FormulaError("future", node.at, node.length, "Only Ref can look ahead in a label")
            if value < 0:
                raise FormulaError("future", node.at, node.length, f"{node.value} with a negative shift reads later bars")
            if value == 0 and node.value in {"Ref", "Delta"}:
                raise FormulaError("function", arg.at, arg.length, f"{node.value} needs a shift of 1 bar or more")
            if value == 0 and node.value in _ROLLING_WINDOW:
                raise FormulaError("function", arg.at, arg.length, f"{node.value} needs a window of 1 bar or more")
        elif spec == "q" and _whole(arg, source) is None:
            raise FormulaError("function", arg.at, arg.length, f"{node.value} needs a number here")
        elif spec == "s" and arg.kind != "str":
            raise FormulaError(
                "function", arg.at, arg.length,
                f'{node.value} needs text in quotes here, such as "SPY"' if node.value == "ChangeInstrument" else f'{node.value} needs a period in quotes, such as "1w"',
            )
        elif spec == "f" and not (arg.kind == "field" and arg.value in CLASSIFICATION) and not (node.value == "Neutralize" and len(node.args) == 2):
            raise FormulaError("function", arg.at, arg.length, f"{node.value} takes $industry here")
        elif spec == "x" and arg.kind == "str":
            raise FormulaError("function", arg.at, arg.length, f"{node.value} needs a series here, not text")
    if node.value == "TResample" and node.args[1].value not in RESAMPLE:
        raise FormulaError("function", node.args[1].at, node.args[1].length, 'TResample takes "1w" or "1m"')
    if node.value == "Quantile":
        q_val = _whole(node.args[2], source)
        if q_val is None or not (0.0 <= float(q_val) <= 1.0):
            raise FormulaError("function", node.args[2].at, node.args[2].length, "Quantile q must be between 0 and 1")


def _walk(node):
    yield node
    for arg in node.args:
        yield from _walk(arg)


def parse(source, fields=None, *, ahead=False):
    """Parse a formula into an AST or raise FormulaError at the first mistake."""
    if not isinstance(source, str) or not source.strip():
        raise FormulaError("syntax", 0, 0, "Write a formula first")
    if len(source) > 4000:
        raise FormulaError("syntax", 4000, 0, "A formula is at most 4000 characters; longer ones belong in code")
    _scan(source, fields)
    tree = _Parser(source).parse()
    for node in _walk(tree):
        if node.kind == "call":
            _check_call(node, source, ahead)
    if all(node.kind not in {"field", "call"} for node in _walk(tree)):
        raise FormulaError("syntax", 0, len(source), "A formula needs a field such as $close")
    return tree


def _reads(node, source):
    if node.kind == "field":
        return [(node.value, 0, 0)]
    if node.kind in {"num", "str"}:
        return []
    if node.kind != "call":
        return [read for arg in node.args for read in _reads(arg, source)]
    name, operator = node.value, OPERATORS[node.value]
    if name == "ChangeInstrument":
        return _reads(node.args[1], source)
    if name == "TResample":
        return [(fld, float("-inf"), high) for fld, _low, high in _reads(node.args[0], source)]
    series = [read for arg, spec in zip(node.args, operator.args, strict=False) if spec == "x" for read in _reads(arg, source)]
    if name == "Ref":
        shift = _whole(node.args[1], source)
        return [(fld, low - shift, high - shift) for fld, low, high in series]
    if name == "Delta":
        window = _whole(node.args[1], source)
        return [(fld, low - window, high) for fld, low, high in series]
    if name in _ROLLING_WINDOW:
        window = _whole(node.args[-1 if name != "Quantile" else 1], source)
        return [(fld, low - (window - 1), high) for fld, low, high in series]
    return series


def _back(node, source):
    if node.kind in {"field", "num", "str"}:
        return 0
    if node.kind != "call":
        return max([_back(arg, source) for arg in node.args] + [0])
    name, operator = node.value, OPERATORS[node.value]
    if name == "ChangeInstrument":
        return _back(node.args[1], source)
    inner = max([_back(arg, source) for arg, spec in zip(node.args, operator.args, strict=False) if spec == "x"] + [0])
    if name == "Ref":
        shift = _whole(node.args[1], source)
        return max(inner + shift, inner)
    if name == "Delta":
        return inner + _whole(node.args[1], source)
    if name in _ROLLING_WINDOW:
        return inner + _whole(node.args[-1 if name != "Quantile" else 1], source) - 1
    return inner


def reach(tree, source=""):
    reads = _reads(tree, source)
    ahead = int(max([high for _fld, _low, high in reads] + [0]))
    if ahead <= 0:
        raise FormulaError("future", tree.at, tree.length, "A label must read a later bar, such as Ref($open, -6)")
    moments = []
    for read, low, high in reads:
        if high < 0:
            continue
        first = max(int(low) if low != float("-inf") else 0, 0)
        for bar in range(first, int(high) + 1):
            moments.append((bar, 0 if read == "$open" else 1))
    bar, at = min(moments)
    return {"ahead": ahead, "back": int(_back(tree, source)), "start": {"bar": bar, "at": "open" if at == 0 else "close"}}


def check(source, fields=None):
    try:
        parse(source, fields)
    except FormulaError as error:
        return error.to_dict()
    return None


def leaves(tree):
    seen = []
    for node in _walk(tree):
        if node.kind == "field" and node.value not in seen:
            seen.append(node.value)
    return seen


def instruments(tree):
    return sorted({node.args[0].value for node in _walk(tree) if node.kind == "call" and node.value == "ChangeInstrument"})


def _unwrap(text):
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for index, character in enumerate(text):
            depth += (character == "(") - (character == ")")
            if depth == 0 and index < len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def inputs(tree, source, limit=4):
    found = [name for name in leaves(tree) if name not in CLASSIFICATION]

    def bare(node):
        while node.kind == "neg":
            node = node.args[0]
        return node

    node = bare(tree)
    for arg in node.args if node.kind in {"bin", "call"} else []:
        arg = bare(arg)
        if arg.kind in {"num", "str", "field"}:
            continue
        text = _unwrap(arg.text(source).strip())
        if text not in found:
            found.append(text)
    return found[:limit]


# ---------------------------------------------------------------------------------------------------------------- to code
def to_code(source, name="Signal"):
    """One parser, one evaluator, including comparison, membership and warm-up rules."""
    parse(source)
    return (
        f"{name!r}\n\n"
        "def compute(data):\n"
        f"    return data.formula({source!r})\n"
    )


# ---------------------------------------------------------------------------------------------------------------- pure vectorized operator kernels
_CHUNK_COLS = 64


def _as_2d(arr) -> tuple[np.ndarray, bool]:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 1:
        return a[:, None], True
    return a, False


def _col_center(a: np.ndarray) -> np.ndarray:
    """First finite observation as origin so later extreme prices cannot distort a prefix."""
    if not len(a):
        return np.zeros(a.shape[1])
    finite = np.isfinite(a)
    return np.where(finite.any(axis=0), a[finite.argmax(axis=0), np.arange(a.shape[1])], 0.0)


def _shift_2d(a: np.ndarray, n: int) -> np.ndarray:
    out = np.full_like(a, np.nan)
    if n == 0:
        return a.copy()
    if n > 0:
        if n < a.shape[0]:
            out[n:] = a[:-n]
    else:
        k = -n
        if k < a.shape[0]:
            out[:-k] = a[k:]
    return out


def op_ref(a: np.ndarray, n: int) -> np.ndarray:
    """Shift series back by ``n`` bars (or forward when ``n < 0`` for label construction)."""
    return _shift_2d(np.asarray(a, dtype=np.float64), int(n))


def op_delta(a: np.ndarray, n: int) -> np.ndarray:
    """Difference ``x[t] - x[t - n]``."""
    arr = np.asarray(a, dtype=np.float64)
    return arr - _shift_2d(arr, int(n))


# ---- Bucket 1: pandas Cython rolling (with column-centering for shift-invariant stability) ----

def op_mean(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    import pandas as pd

    arr, was_1d = _as_2d(a)
    n = int(n)
    center = _col_center(arr)
    shifted = arr - center[None, :]
    out = pd.DataFrame(shifted).rolling(n, min_periods=min_periods).mean().to_numpy(dtype=np.float64, copy=True) + center[None, :]
    return out[:, 0] if was_1d else out


def op_sum(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    import pandas as pd

    arr, was_1d = _as_2d(a)
    n = int(n)
    center = _col_center(arr)
    shifted = arr - center[None, :]
    df_s = pd.DataFrame(shifted)
    cnt = df_s.rolling(n, min_periods=min_periods).count().to_numpy(dtype=np.float64, copy=True)
    out = df_s.rolling(n, min_periods=min_periods).sum().to_numpy(dtype=np.float64, copy=True) + cnt * center[None, :]
    return out[:, 0] if was_1d else out


def op_count(a: np.ndarray, n: int) -> np.ndarray:
    """Count finite observations (strictly excluding NaN and +/-inf) over the last ``n`` bars."""
    arr, was_1d = _as_2d(a)
    t_len = arr.shape[0]
    n = int(n)
    if t_len == 0 or n < 1:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    finite = np.isfinite(arr).astype(np.float64)
    if _bn is not None:
        out = _bn.move_sum(finite, window=min(n, t_len), min_count=1, axis=0)
    else:
        import pandas as pd

        out = pd.DataFrame(np.where(np.isfinite(arr), 1.0, np.nan)).rolling(n, min_periods=1).count().to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_var(a: np.ndarray, n: int, *, min_periods: int = 2) -> np.ndarray:
    import pandas as pd

    arr, was_1d = _as_2d(a)
    n = int(n)
    if n < 2:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    shifted = arr - _col_center(arr)[None, :]
    out = pd.DataFrame(shifted).rolling(n, min_periods=min_periods).var(ddof=1).to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_std(a: np.ndarray, n: int, *, min_periods: int = 2) -> np.ndarray:
    import pandas as pd

    arr, was_1d = _as_2d(a)
    n = int(n)
    if n < 2:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    shifted = arr - _col_center(arr)[None, :]
    out = pd.DataFrame(shifted).rolling(n, min_periods=min_periods).std(ddof=1).to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_skew(a: np.ndarray, n: int, *, min_periods: int = 3) -> np.ndarray:
    import pandas as pd

    arr, was_1d = _as_2d(a)
    n = int(n)
    if n < 3:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    shifted = arr - _col_center(arr)[None, :]
    out = pd.DataFrame(shifted).rolling(n, min_periods=min_periods).skew().to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_kurt(a: np.ndarray, n: int, *, min_periods: int = 4) -> np.ndarray:
    import pandas as pd

    arr, was_1d = _as_2d(a)
    n = int(n)
    if n < 4:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    shifted = arr - _col_center(arr)[None, :]
    out = pd.DataFrame(shifted).rolling(n, min_periods=min_periods).kurt().to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_quantile(a: np.ndarray, n: int, q: float, *, min_periods: int = 1) -> np.ndarray:
    import pandas as pd

    arr, was_1d = _as_2d(a)
    out = pd.DataFrame(arr).rolling(int(n), min_periods=min_periods).quantile(float(q)).to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_ema(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    """Exponential moving average with ``span=n``, ``adjust=False``, ``min_periods=1``."""
    import pandas as pd

    arr, was_1d = _as_2d(a)
    out = pd.DataFrame(arr).ewm(span=int(n), adjust=False, min_periods=min_periods).mean().to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


# ---- Bucket 2: bottleneck C-level rolling ----

def op_max(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    arr, was_1d = _as_2d(a)
    t_len = arr.shape[0]
    n = int(n)
    if t_len == 0 or n < 1 or min_periods > n or min_periods > t_len:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    win = min(n, t_len)
    if _bn is not None:
        out = _bn.move_max(arr, window=win, min_count=min_periods, axis=0)
    else:
        import pandas as pd
        out = pd.DataFrame(arr).rolling(win, min_periods=min_periods).max().to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_min(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    arr, was_1d = _as_2d(a)
    t_len = arr.shape[0]
    n = int(n)
    if t_len == 0 or n < 1 or min_periods > n or min_periods > t_len:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    win = min(n, t_len)
    if _bn is not None:
        out = _bn.move_min(arr, window=win, min_count=min_periods, axis=0)
    else:
        import pandas as pd
        out = pd.DataFrame(arr).rolling(win, min_periods=min_periods).min().to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_med(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    arr, was_1d = _as_2d(a)
    t_len = arr.shape[0]
    n = int(n)
    if t_len == 0 or n < 1 or min_periods > n or min_periods > t_len:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    win = min(n, t_len)
    if _bn is not None:
        out = _bn.move_median(arr, window=win, min_count=min_periods, axis=0)
    else:
        import pandas as pd
        out = pd.DataFrame(arr).rolling(win, min_periods=min_periods).median().to_numpy(dtype=np.float64, copy=True)
    return out[:, 0] if was_1d else out


def op_rank(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    """Rolling rank of today among the last ``n`` bars, mapped ``(r + 1) / 2`` to ``[0, 1]``."""
    arr, was_1d = _as_2d(a)
    t_len = arr.shape[0]
    n = int(n)
    if t_len == 0 or n < 1 or min_periods > n or min_periods > t_len:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    win = min(n, t_len)
    if _bn is not None:
        r = _bn.move_rank(arr, window=win, min_count=min_periods, axis=0)
        out = (r + 1.0) * 0.5
        out[np.isnan(arr)] = np.nan
    else:
        out = _rank_fallback(arr, win, min_periods=min_periods)
    return out[:, 0] if was_1d else out


def _rank_fallback(arr: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    t_len, n_cols = arr.shape
    out = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    for t in range(t_len):
        w = arr[max(0, t - n + 1):t + 1]
        cur = arr[t]
        valid = ~np.isnan(w)
        cnt = valid.sum(axis=0)
        less = (w < cur[None, :]).sum(axis=0)
        eq = (w == cur[None, :]).sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            val = np.where(cnt == 1, 0.5, (less + 0.5 * (eq - 1.0)) / (cnt - 1.0))
        val[(cnt < min_periods) | np.isnan(cur)] = np.nan
        out[t] = val
    return out


def op_idxmax(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    """0-based offset from today to the maximum in the last ``n`` bars (0 = today); NaN when today is NaN."""
    arr, was_1d = _as_2d(a)
    t_len = arr.shape[0]
    n = int(n)
    if t_len == 0 or n < 1 or min_periods > n or min_periods > t_len:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    win = min(n, t_len)
    if _bn is not None:
        out = _bn.move_argmax(arr, window=win, min_count=min_periods, axis=0)
    else:
        t_len, n_cols = arr.shape
        out = np.full((t_len, n_cols), np.nan, dtype=np.float64)
        for t in range(t_len):
            w = arr[max(0, t - win + 1):t + 1]
            # Reverse so 0 is today and ties pick most recent (matching bottleneck.move_argmax).
            rev = w[::-1]
            has = (~np.isnan(rev)).sum(axis=0) >= min_periods
            filled = np.where(np.isnan(rev), -np.inf, rev)
            idx = np.argmax(filled, axis=0).astype(np.float64)
            out[t] = np.where(has, idx, np.nan)
    out = np.array(out, dtype=np.float64, copy=True)
    out[np.isnan(arr)] = np.nan
    return out[:, 0] if was_1d else out


def op_idxmin(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    """0-based offset from today to the minimum in the last ``n`` bars (0 = today); NaN when today is NaN."""
    arr, was_1d = _as_2d(a)
    t_len = arr.shape[0]
    n = int(n)
    if t_len == 0 or n < 1 or min_periods > n or min_periods > t_len:
        out = np.full_like(arr, np.nan)
        return out[:, 0] if was_1d else out
    win = min(n, t_len)
    if _bn is not None:
        out = _bn.move_argmin(arr, window=win, min_count=min_periods, axis=0)
    else:
        t_len, n_cols = arr.shape
        out = np.full((t_len, n_cols), np.nan, dtype=np.float64)
        for t in range(t_len):
            w = arr[max(0, t - win + 1):t + 1]
            rev = w[::-1]
            has = (~np.isnan(rev)).sum(axis=0) >= min_periods
            filled = np.where(np.isnan(rev), np.inf, rev)
            idx = np.argmin(filled, axis=0).astype(np.float64)
            out[t] = np.where(has, idx, np.nan)
    out = np.array(out, dtype=np.float64, copy=True)
    out[np.isnan(arr)] = np.nan
    return out[:, 0] if was_1d else out


# ---- Bucket 3: column-chunked sliding_window_view with window-local centering ----

def op_wma(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    """Linearly weighted moving average ``sum(k * x_k) / sum(k)`` over finite entries (fixes Qlib double-div bug)."""
    arr, was_1d = _as_2d(a)
    t_len, n_cols = arr.shape
    n = int(n)
    out = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    if t_len == 0 or n < 1:
        return out[:, 0] if was_1d else out
    weights = np.arange(1, n + 1, dtype=np.float64)
    w_sum_full = float(weights.sum())

    # Warmup rows 0 .. min(n-1, t_len) - 1
    warm = min(n - 1, t_len)
    for t in range(warm):
        sub = arr[:t + 1]
        w_sub = weights[n - (t + 1):]
        ok = ~np.isnan(sub)
        cnt = ok.sum(axis=0)
        ws = (ok * w_sub[:, None]).sum(axis=0)
        num = (np.where(ok, sub, 0.0) * w_sub[:, None]).sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            val = num / ws
        val[(cnt < min_periods) | (ws <= 0.0)] = np.nan
        out[t] = val

    if t_len < n:
        return out[:, 0] if was_1d else out

    for c0 in range(0, n_cols, _CHUNK_COLS):
        c1 = min(c0 + _CHUNK_COLS, n_cols)
        chunk = np.ascontiguousarray(arr[:, c0:c1])
        # view shape: (t_len - n + 1, c, n)
        view = np.lib.stride_tricks.sliding_window_view(chunk, n, axis=0)
        if not np.isnan(chunk).any():
            out[n - 1:, c0:c1] = (view @ weights) / w_sum_full
        else:
            ok = ~np.isnan(view)
            cnt = ok.sum(axis=-1)
            ws = ok @ weights
            filled = np.where(ok, view, 0.0)
            num = filled @ weights
            with np.errstate(divide="ignore", invalid="ignore"):
                val = num / ws
            val[(cnt < min_periods) | (ws <= 0.0)] = np.nan
            out[n - 1:, c0:c1] = val
    return out[:, 0] if was_1d else out


def op_mad(a: np.ndarray, n: int, *, min_periods: int = 1) -> np.ndarray:
    """Mean absolute deviation ``mean(|x - mean(x)|)`` centered inside each window (zero cancellation)."""
    arr, was_1d = _as_2d(a)
    t_len, n_cols = arr.shape
    n = int(n)
    out = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    if t_len == 0 or n < 1:
        return out[:, 0] if was_1d else out

    warm = min(n - 1, t_len)
    for t in range(warm):
        sub = arr[:t + 1]
        ok = ~np.isnan(sub)
        cnt = ok.sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            m = np.where(ok, sub, 0.0).sum(axis=0) / np.maximum(cnt, 1)
            dev = np.where(ok, np.abs(sub - m[None, :]), 0.0).sum(axis=0) / np.maximum(cnt, 1)
        dev[cnt < min_periods] = np.nan
        out[t] = dev

    if t_len < n:
        return out[:, 0] if was_1d else out

    for c0 in range(0, n_cols, _CHUNK_COLS):
        c1 = min(c0 + _CHUNK_COLS, n_cols)
        chunk = np.ascontiguousarray(arr[:, c0:c1])
        view = np.lib.stride_tricks.sliding_window_view(chunk, n, axis=0)
        if not np.isnan(chunk).any():
            m = view.mean(axis=-1, keepdims=True)
            out[n - 1:, c0:c1] = np.abs(view - m).mean(axis=-1)
        else:
            ok = ~np.isnan(view)
            cnt = ok.sum(axis=-1)
            filled = np.where(ok, view, 0.0)
            with np.errstate(divide="ignore", invalid="ignore"):
                m = filled.sum(axis=-1, keepdims=True) / np.maximum(cnt[..., None], 1)
                dev = np.where(ok, np.abs(view - m), 0.0).sum(axis=-1) / np.maximum(cnt, 1)
            dev[cnt < min_periods] = np.nan
            out[n - 1:, c0:c1] = dev
    return out[:, 0] if was_1d else out


_CANCEL_RATIO = 1e5
_REPAIR_BLOCK = 8192


def _repair_std_cells(
    arr: np.ndarray,
    win: int,
    r_idx: np.ndarray,
    c_idx: np.ndarray,
    *,
    ddof: int = 1,
    min_count: int = 2,
) -> np.ndarray:
    """Recompute exact window-centered rolling std ONLY at cells where O(T*N) variance suffered cancellation."""
    out = np.full(len(r_idx), np.nan, dtype=np.float64)
    if len(r_idx) == 0:
        return out
    warm_mask = r_idx < win - 1
    if warm_mask.any():
        for k in np.flatnonzero(warm_mask):
            sub = arr[:int(r_idx[k]) + 1, int(c_idx[k])]
            valid = sub[np.isfinite(sub)]
            if len(valid) >= min_count and len(valid) > ddof:
                centered = valid - valid.mean()
                out[k] = float(np.sqrt(np.sum(centered * centered) / float(len(valid) - ddof)))
    full_pos = np.flatnonzero(~warm_mask)
    if len(full_pos) > 0:
        offsets = np.arange(win - 1, -1, -1, dtype=np.int64)[None, :]
        for b0 in range(0, len(full_pos), _REPAIR_BLOCK):
            b_idx = full_pos[b0:b0 + _REPAIR_BLOCK]
            rows = r_idx[b_idx]
            cols = c_idx[b_idx]
            w = arr[rows[:, None] - offsets, cols[:, None]]
            ok = np.isfinite(w)
            cnt = ok.sum(axis=1)
            with np.errstate(divide="ignore", invalid="ignore"):
                mean = np.where(ok, w, 0.0).sum(axis=1, keepdims=True) / np.maximum(cnt[:, None], 1)
                dev = np.where(ok, w - mean, 0.0)
                ss = np.sum(dev * dev, axis=1)
                vals = np.where((cnt >= min_count) & (cnt > ddof), np.sqrt(ss / np.maximum(cnt - ddof, 1)), np.nan)
            out[b_idx] = vals
    return out


def _repair_ols_cells(
    chunk: np.ndarray,
    n: int,
    t_c_full: np.ndarray,
    s_tt_full: float,
    t_c_last_full: float,
    r_idx: np.ndarray,
    c_idx: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Recompute exact window-centered OLS (Slope, Rsquare, Resi) ONLY at cancellation-prone cells."""
    k = len(r_idx)
    b_out = np.full(k, np.nan, dtype=np.float64)
    r2_out = np.full(k, np.nan, dtype=np.float64)
    e_out = np.full(k, np.nan, dtype=np.float64)
    offsets = np.arange(n, dtype=np.int64)[None, :]
    for b0 in range(0, k, _REPAIR_BLOCK):
        b1 = min(b0 + _REPAIR_BLOCK, k)
        rows = r_idx[b0:b1]
        cols = c_idx[b0:b1]
        # `rows` are indices into `chunk[n - 1:]`, so each window spans chunk[row : row + n].
        win = chunk[rows[:, None] + offsets, cols[:, None]]
        yc = win - win.mean(axis=1, keepdims=True)
        s_ty = yc @ t_c_full
        s_yy = np.sum(yc * yc, axis=1)
        b_v = s_ty / s_tt_full
        with np.errstate(divide="ignore", invalid="ignore"):
            r2_v = np.where(s_yy > 0.0, (s_ty * s_ty) / (s_tt_full * s_yy), np.nan)
        r2_v = np.clip(r2_v, 0.0, 1.0)
        e_v = yc[:, -1] - b_v * t_c_last_full
        b_out[b0:b1] = b_v
        r2_out[b0:b1] = r2_v
        e_out[b0:b1] = e_v
    return b_out, r2_out, e_out


def _repair_cov_corr_cells(
    ax: np.ndarray,
    ay: np.ndarray,
    win: int,
    r_idx: np.ndarray,
    c_idx: np.ndarray,
    *,
    corr: bool,
    min_periods: int,
) -> np.ndarray:
    """Recompute exact window-centered covariance or correlation ONLY at cancellation-prone cells."""
    out = np.full(len(r_idx), np.nan, dtype=np.float64)
    if len(r_idx) == 0:
        return out
    warm_mask = r_idx < win - 1
    if warm_mask.any():
        for k in np.flatnonzero(warm_mask):
            r = int(r_idx[k])
            c = int(c_idx[k])
            wx = ax[:r + 1, c]
            wy = ay[:r + 1, c]
            ok = np.isfinite(wx) & np.isfinite(wy)
            cnt = int(ok.sum())
            if cnt < min_periods:
                continue
            vx = wx[ok]
            vy = wy[ok]
            dx = vx - vx.mean()
            dy = vy - vy.mean()
            sxy = float(dx @ dy)
            if corr:
                sxx = float(dx @ dx)
                syy = float(dy @ dy)
                if sxx > 0.0 and syy > 0.0:
                    out[k] = float(np.clip(sxy / np.sqrt(sxx * syy), -1.0, 1.0))
            elif cnt > 1:
                out[k] = sxy / float(cnt - 1)
    full_pos = np.flatnonzero(~warm_mask)
    if len(full_pos) > 0:
        offsets = np.arange(win - 1, -1, -1, dtype=np.int64)[None, :]
        for b0 in range(0, len(full_pos), _REPAIR_BLOCK):
            b_idx = full_pos[b0:b0 + _REPAIR_BLOCK]
            rows = r_idx[b_idx]
            cols = c_idx[b_idx]
            t_grid = rows[:, None] - offsets
            wx = ax[t_grid, cols[:, None]]
            wy = ay[t_grid, cols[:, None]]
            ok = np.isfinite(wx) & np.isfinite(wy)
            cnt = ok.sum(axis=1)
            with np.errstate(divide="ignore", invalid="ignore"):
                mx = np.where(ok, wx, 0.0).sum(axis=1, keepdims=True) / np.maximum(cnt[:, None], 1)
                my = np.where(ok, wy, 0.0).sum(axis=1, keepdims=True) / np.maximum(cnt[:, None], 1)
                dx = np.where(ok, wx - mx, 0.0)
                dy = np.where(ok, wy - my, 0.0)
                sxy = np.sum(dx * dy, axis=1)
                if corr:
                    sxx = np.sum(dx * dx, axis=1)
                    syy = np.sum(dy * dy, axis=1)
                    vals = np.where((cnt >= min_periods) & (sxx > 0.0) & (syy > 0.0), sxy / np.sqrt(sxx * syy), np.nan)
                    vals = np.clip(vals, -1.0, 1.0)
                else:
                    vals = np.where((cnt >= min_periods) & (cnt > 1), sxy / np.maximum(cnt - 1.0, 1.0), np.nan)
            out[b_idx] = vals
    return out


def rolling_ols_all(a: np.ndarray, n: int, *, min_periods: int = 2) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute ``(Slope, Rsquare, Resi)`` with per-window cancellation detection & exact window-centered repair.

    Runs an O(T*N) pre-centered fast pass (`bottleneck.move_mean`/`move_var` + zero-copy `view @ t_c`)
    and adaptively repairs every cell where local `n * y_mean^2 > 1e5 * s_yy` with exact window-local
    centering. Guarantees `< 1e-11` accuracy even across extreme regime shifts (e.g. `0 -> 1e6 + 0.01*sin`).
    """
    arr, was_1d = _as_2d(a)
    t_len, n_cols = arr.shape
    n = int(n)
    slope = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    rsqr = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    resi = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    if t_len == 0 or n < 2:
        if was_1d:
            return slope[:, 0], rsqr[:, 0], resi[:, 0]
        return slope, rsqr, resi

    t_vec = np.arange(n, dtype=np.float64)
    t_mean_full = 0.5 * (n - 1)
    t_c_full = t_vec - t_mean_full
    s_tt_full = float(t_c_full @ t_c_full)
    t_c_last_full = float(t_c_full[-1])

    # Warmup rows 0 .. min(n-1, t_len) - 1
    warm = min(n - 1, t_len)
    for t in range(warm):
        if t + 1 < min_periods:
            continue
        sub = arr[:t + 1]
        ts = np.arange(t + 1, dtype=np.float64)
        ok = ~np.isnan(sub)
        cnt = ok.sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            y_mean = np.where(ok, sub, 0.0).sum(axis=0) / np.maximum(cnt, 1)
            t_mean = (ok * ts[:, None]).sum(axis=0) / np.maximum(cnt, 1)
            yc = np.where(ok, sub - y_mean[None, :], 0.0)
            tc = np.where(ok, ts[:, None] - t_mean[None, :], 0.0)
            s_tt = (tc * tc).sum(axis=0)
            s_ty = (tc * yc).sum(axis=0)
            s_yy = (yc * yc).sum(axis=0)
            b = s_ty / s_tt
            r2 = (s_ty * s_ty) / (s_tt * s_yy)
            e = (sub[-1] - y_mean) - b * (ts[-1] - t_mean)
        bad = (cnt < min_periods) | (s_tt <= 0.0)
        b[bad] = np.nan
        r2[bad | (s_yy <= 0.0)] = np.nan
        r2 = np.clip(r2, 0.0, 1.0)
        e[bad | np.isnan(sub[-1])] = np.nan
        slope[t] = b
        rsqr[t] = r2
        resi[t] = e

    if t_len < n:
        if was_1d:
            return slope[:, 0], rsqr[:, 0], resi[:, 0]
        return slope, rsqr, resi

    for c0 in range(0, n_cols, _CHUNK_COLS):
        c1 = min(c0 + _CHUNK_COLS, n_cols)
        chunk = np.ascontiguousarray(arr[:, c0:c1])
        has_nan = bool(np.isnan(chunk).any())
        if not has_nan:
            if _bn is not None:
                center = _col_center(chunk)
                ac = np.ascontiguousarray(chunk - center[None, :])
                y_mean = _bn.move_mean(ac, window=n, min_count=n, axis=0)[n - 1:]
                s_yy = _bn.move_var(ac, window=n, min_count=n, ddof=0, axis=0)[n - 1:] * float(n)
                view = np.lib.stride_tricks.sliding_window_view(ac, n, axis=0)
                s_ty = view @ t_c_full
                b = s_ty / s_tt_full
                with np.errstate(divide="ignore", invalid="ignore"):
                    r2 = np.where(s_yy > 0.0, (s_ty * s_ty) / (s_tt_full * s_yy), np.nan)
                r2 = np.clip(r2, 0.0, 1.0)
                e = (ac[n - 1:] - y_mean) - b * t_c_last_full
                # Exact cell-level cancellation repair whenever local mean^2 overwhelms local variance.
                bad_cells = (float(n) * y_mean * y_mean) > _CANCEL_RATIO * np.maximum(s_yy, 0.0)
                if bad_cells.any():
                    r_bad, c_bad = np.nonzero(bad_cells)
                    b_ex, r2_ex, e_ex = _repair_ols_cells(chunk, n, t_c_full, s_tt_full, t_c_last_full, r_bad, c_bad)
                    b[r_bad, c_bad] = b_ex
                    r2[r_bad, c_bad] = r2_ex
                    e[r_bad, c_bad] = e_ex
                slope[n - 1:, c0:c1] = b
                rsqr[n - 1:, c0:c1] = r2
                resi[n - 1:, c0:c1] = e
                continue
            view = np.lib.stride_tricks.sliding_window_view(chunk, n, axis=0)
            y_mean = view.mean(axis=-1, keepdims=True)
            yc = view - y_mean
            s_ty = yc @ t_c_full
            s_yy = np.einsum("ijk,ijk->ij", yc, yc)
            b = s_ty / s_tt_full
            with np.errstate(divide="ignore", invalid="ignore"):
                r2 = np.where(s_yy > 0.0, (s_ty * s_ty) / (s_tt_full * s_yy), np.nan)
            r2 = np.clip(r2, 0.0, 1.0)
            e = yc[:, :, -1] - b * t_c_last_full
            slope[n - 1:, c0:c1] = b
            rsqr[n - 1:, c0:c1] = r2
            resi[n - 1:, c0:c1] = e
        else:
            view = np.lib.stride_tricks.sliding_window_view(chunk, n, axis=0)
            ok = ~np.isnan(view)
            cnt = ok.sum(axis=-1)
            filled = np.where(ok, view, 0.0)
            with np.errstate(divide="ignore", invalid="ignore"):
                y_mean = filled.sum(axis=-1, keepdims=True) / np.maximum(cnt[..., None], 1)
                t_mean = (ok @ t_vec)[..., None] / np.maximum(cnt[..., None], 1)
                yc = np.where(ok, view - y_mean, 0.0)
                tc = np.where(ok, t_vec[None, None, :] - t_mean, 0.0)
                s_tt = np.einsum("ijk,ijk->ij", tc, tc)
                s_ty = np.einsum("ijk,ijk->ij", tc, yc)
                s_yy = np.einsum("ijk,ijk->ij", yc, yc)
                b = s_ty / s_tt
                r2 = (s_ty * s_ty) / (s_tt * s_yy)
                e = (view[:, :, -1] - y_mean[:, :, 0]) - b * (t_vec[-1] - t_mean[:, :, 0])
            bad = (cnt < min_periods) | (s_tt <= 0.0)
            b[bad] = np.nan
            r2[bad | (s_yy <= 0.0)] = np.nan
            r2 = np.clip(r2, 0.0, 1.0)
            e[bad | np.isnan(view[:, :, -1])] = np.nan
            slope[n - 1:, c0:c1] = b
            rsqr[n - 1:, c0:c1] = r2
            resi[n - 1:, c0:c1] = e

    if was_1d:
        return slope[:, 0], rsqr[:, 0], resi[:, 0]
    return slope, rsqr, resi


def op_slope(a: np.ndarray, n: int, *, min_periods: int = 2) -> np.ndarray:
    return rolling_ols_all(a, n, min_periods=min_periods)[0]


def op_rsquare(a: np.ndarray, n: int, *, min_periods: int = 2) -> np.ndarray:
    return rolling_ols_all(a, n, min_periods=min_periods)[1]


def op_resi(a: np.ndarray, n: int, *, min_periods: int = 2) -> np.ndarray:
    return rolling_ols_all(a, n, min_periods=min_periods)[2]


def _rolling_cov_corr(x: np.ndarray, y: np.ndarray, n: int, *, corr: bool, min_periods: int = 2) -> np.ndarray:
    """Zero-cancellation rolling covariance or Pearson correlation with per-window adaptive repair."""
    ax, was_1d = _as_2d(x)
    ay, _ = _as_2d(y)
    t_len, n_cols = ax.shape
    n = int(n)
    out = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    if t_len == 0 or n < 2 or min_periods > n or min_periods > t_len:
        return out[:, 0] if was_1d else out

    win = min(n, t_len)
    if _bn is not None:
        ok = np.isfinite(ax) & np.isfinite(ay)
        cx = _col_center(np.where(ok, ax, np.nan))
        cy = _col_center(np.where(ok, ay, np.nan))
        xs = np.where(ok, ax - cx[None, :], 0.0)
        ys = np.where(ok, ay - cy[None, :], 0.0)
        cnt = _bn.move_sum(ok.astype(np.float64), window=win, min_count=1, axis=0)
        sx = _bn.move_sum(xs, window=win, min_count=1, axis=0)
        sy = _bn.move_sum(ys, window=win, min_count=1, axis=0)
        sxx = _bn.move_sum(xs * xs, window=win, min_count=1, axis=0)
        syy = _bn.move_sum(ys * ys, window=win, min_count=1, axis=0)
        sxy = _bn.move_sum(xs * ys, window=win, min_count=1, axis=0)
        denom_cnt = np.maximum(cnt, 1.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            mx2 = (sx * sx) / denom_cnt
            my2 = (sy * sy) / denom_cnt
            vx = sxx - mx2
            vy = syy - my2
            cov_num = sxy - (sx * sy) / denom_cnt
            if corr:
                val = np.where((cnt >= min_periods) & (vx > 0.0) & (vy > 0.0), cov_num / np.sqrt(vx * vy), np.nan)
                val = np.clip(val, -1.0, 1.0)
            else:
                val = np.where((cnt >= min_periods) & (cnt > 1.0), cov_num / np.maximum(cnt - 1.0, 1.0), np.nan)
        bad_cells = (cnt >= min_periods) & (
            (mx2 > _CANCEL_RATIO * np.maximum(vx, 0.0)) | (my2 > _CANCEL_RATIO * np.maximum(vy, 0.0))
        )
        if bad_cells.any():
            r_bad, c_bad = np.nonzero(bad_cells)
            val[r_bad, c_bad] = _repair_cov_corr_cells(
                ax, ay, win, r_bad, c_bad, corr=corr, min_periods=min_periods
            )
        return val[:, 0] if was_1d else val

    warm = min(n - 1, t_len)
    for t in range(warm):
        if t + 1 < min_periods:
            continue
        sx, sy = ax[:t + 1], ay[:t + 1]
        ok = ~np.isnan(sx) & ~np.isnan(sy)
        cnt = ok.sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            mx = np.where(ok, sx, 0.0).sum(axis=0) / np.maximum(cnt, 1)
            my = np.where(ok, sy, 0.0).sum(axis=0) / np.maximum(cnt, 1)
            dx = np.where(ok, sx - mx[None, :], 0.0)
            dy = np.where(ok, sy - my[None, :], 0.0)
            sxy = (dx * dy).sum(axis=0)
            if corr:
                sxx = (dx * dx).sum(axis=0)
                syy = (dy * dy).sum(axis=0)
                val = sxy / np.sqrt(sxx * syy)
                val[(cnt < min_periods) | (sxx <= 0.0) | (syy <= 0.0)] = np.nan
            else:
                val = sxy / (cnt - 1.0)
                val[cnt < min_periods] = np.nan
        out[t] = val

    if t_len < n:
        return out[:, 0] if was_1d else out

    for c0 in range(0, n_cols, _CHUNK_COLS):
        c1 = min(c0 + _CHUNK_COLS, n_cols)
        cx = np.ascontiguousarray(ax[:, c0:c1])
        cy = np.ascontiguousarray(ay[:, c0:c1])
        vx = np.lib.stride_tricks.sliding_window_view(cx, n, axis=0)
        vy = np.lib.stride_tricks.sliding_window_view(cy, n, axis=0)
        if not (np.isnan(cx).any() or np.isnan(cy).any()):
            dx = vx - vx.mean(axis=-1, keepdims=True)
            dy = vy - vy.mean(axis=-1, keepdims=True)
            sxy = np.einsum("ijk,ijk->ij", dx, dy)
            if corr:
                sxx = np.einsum("ijk,ijk->ij", dx, dx)
                syy = np.einsum("ijk,ijk->ij", dy, dy)
                with np.errstate(divide="ignore", invalid="ignore"):
                    val = np.where((sxx > 0.0) & (syy > 0.0), sxy / np.sqrt(sxx * syy), np.nan)
                out[n - 1:, c0:c1] = np.clip(val, -1.0, 1.0)
            else:
                out[n - 1:, c0:c1] = sxy / float(n - 1)
        else:
            ok = ~np.isnan(vx) & ~np.isnan(vy)
            cnt = ok.sum(axis=-1)
            with np.errstate(divide="ignore", invalid="ignore"):
                mx = np.where(ok, vx, 0.0).sum(axis=-1, keepdims=True) / np.maximum(cnt[..., None], 1)
                my = np.where(ok, vy, 0.0).sum(axis=-1, keepdims=True) / np.maximum(cnt[..., None], 1)
                dx = np.where(ok, vx - mx, 0.0)
                dy = np.where(ok, vy - my, 0.0)
                sxy = np.einsum("ijk,ijk->ij", dx, dy)
                if corr:
                    sxx = np.einsum("ijk,ijk->ij", dx, dx)
                    syy = np.einsum("ijk,ijk->ij", dy, dy)
                    val = np.where((cnt >= min_periods) & (sxx > 0.0) & (syy > 0.0), sxy / np.sqrt(sxx * syy), np.nan)
                    out[n - 1:, c0:c1] = np.clip(val, -1.0, 1.0)
                else:
                    val = np.where(cnt >= min_periods, sxy / np.maximum(cnt - 1.0, 1.0), np.nan)
                    out[n - 1:, c0:c1] = val
    return out[:, 0] if was_1d else out


def op_cov(x: np.ndarray, y: np.ndarray, n: int, *, min_periods: int = 2) -> np.ndarray:
    return _rolling_cov_corr(x, y, n, corr=False, min_periods=min_periods)


def op_corr(x: np.ndarray, y: np.ndarray, n: int, *, min_periods: int = 2) -> np.ndarray:
    return _rolling_cov_corr(x, y, n, corr=True, min_periods=min_periods)


# ---------------------------------------------------------------------------------------------------------------- cross-sectional & context
class Context:
    """Wide tables (bar labels x instruments) by field name, plus optional industry labels."""

    def __init__(self, tables, industry=None, extra=None, *, eligible=None):
        self.eligible = eligible
        self.tables, self.industry, self.extra = tables, industry, extra or {}
        first = next(iter(tables.values()))
        self.index, self.columns = first.index, list(first.columns)
        self.shape = (len(self.index), len(self.columns))

    def frame(self, values):
        import pandas as pd

        arr = np.asarray(values, dtype=np.float64)
        if arr.ndim == 0:
            arr = np.full(self.shape, float(arr), dtype=np.float64)
        return pd.DataFrame(arr, index=self.index, columns=self.columns)

    def table(self, name):
        if name not in self.tables:
            raise FormulaError("field", 0, 0, f"{name} is not in this run's data")
        return self.tables[name]


def is_labels(value):
    import pandas as pd

    if isinstance(value, pd.Series):
        return True
    return isinstance(value, pd.DataFrame) and len(value.columns) > 0 and not any(pd.api.types.is_numeric_dtype(kind) for kind in value.dtypes)


def industry_codes(industry, values):
    import pandas as pd

    if isinstance(industry, np.ndarray) and np.issubdtype(industry.dtype, np.integer):
        return np.broadcast_to(industry, values.shape)
    if isinstance(industry, pd.Series):
        raw = industry.reindex(values.columns).tolist()
        cells = np.broadcast_to(np.asarray(raw, dtype=object), values.shape)
    else:
        cells = industry.reindex(index=values.index, columns=values.columns).to_numpy(dtype=object)
    codes, _ = pd.factorize(np.asarray(cells, dtype=object).ravel())
    return codes.reshape(values.shape)


def _finite_array(arr) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if not np.isfinite(a).all():
        a = np.where(np.isfinite(a), a, np.nan)
    return a


def _finite_frame(value: Any) -> Any:
    import pandas as pd

    if isinstance(value, pd.DataFrame):
        arr = value.to_numpy(dtype=np.float64)
        if not np.isfinite(arr).all():
            return pd.DataFrame(np.where(np.isfinite(arr), arr, np.nan), index=value.index, columns=value.columns)
        return value
    if isinstance(value, pd.Series):
        arr = value.to_numpy(dtype=np.float64)
        if not np.isfinite(arr).all():
            return pd.Series(np.where(np.isfinite(arr), arr, np.nan), index=value.index, name=value.name)
        return value
    return _finite_array(value)


def neutralize(values, industry=None, size=None):
    """Cross-sectional residual of ``values`` on industry dummies and log size (exact Frisch-Waugh)."""
    import pandas as pd

    y = values.to_numpy(dtype=np.float64)
    ok = np.isfinite(y)
    x = None
    if size is not None:
        x = size.reindex_like(values).to_numpy(dtype=np.float64)
        ok &= np.isfinite(x)
    if industry is not None:
        codes = industry_codes(industry, values)
        ok &= codes >= 0
        width = int(codes.max()) + 1 if (codes >= 0).any() else 1
        cell = np.where(ok, codes + np.arange(len(values.index))[:, None] * width, 0).ravel()
        cells = len(values.index) * width
        count = np.bincount(cell, weights=ok.ravel().astype(np.float64), minlength=cells)

        def demean(array):
            filled = np.where(ok, array, 0.0)
            means = np.bincount(cell, weights=filled.ravel(), minlength=cells) / np.maximum(count, 1.0)
            return np.where(ok, array - means[cell].reshape(array.shape), 0.0)
    else:
        def demean(array):
            filled = np.where(ok, array, 0.0)
            means = filled.sum(axis=1) / np.maximum(ok.sum(axis=1), 1.0)
            return np.where(ok, array - means[:, None], 0.0)

    out = demean(y)
    if x is not None:
        xd = demean(x)
        with np.errstate(invalid="ignore", divide="ignore"):
            beta = (xd * out).sum(axis=1) / (xd * xd).sum(axis=1)
        out = out - np.nan_to_num(beta)[:, None] * xd
    out[~ok | ~np.isfinite(out)] = np.nan
    return pd.DataFrame(out, index=values.index, columns=values.columns)


def _log_size(frame):
    clean = _finite_frame(frame)
    with np.errstate(divide="ignore", invalid="ignore"):
        return _finite_frame(np.log(clean.where(clean > 0)))


def _cross(name, args, context):
    import pandas as pd

    x = _finite_frame(args[0])
    if name == "CSRank":
        return x.rank(axis=1, pct=True)
    if name == "CSZScore":
        with np.errstate(divide="ignore", invalid="ignore"):
            return _finite_frame(x.sub(x.mean(axis=1), axis=0).div(x.std(axis=1, ddof=1), axis=0))
    if name == "CSDemean":
        return _finite_frame(x.sub(x.mean(axis=1), axis=0))
    industry = next((arg for arg in args[1:] if is_labels(arg)), context.industry)
    codes = None if industry is None else industry_codes(industry, x)
    if codes is None or (codes < 0).all():
        raise FormulaError("field", 0, 0, "$industry is not in this run's data")
    if name == "IndRank":
        rows = x.shape[0]
        key = (codes + np.arange(rows)[:, None] * (int(codes.max()) + 1)).ravel()
        arr = x.to_numpy(dtype=np.float64)
        flat = pd.Series(np.where((codes >= 0) & np.isfinite(arr), arr, np.nan).ravel())
        return pd.DataFrame(flat.groupby(key).rank(pct=True).to_numpy().reshape(x.shape), index=x.index, columns=x.columns)
    groups = industry if (len(args) == 1 or any(is_labels(arg) for arg in args[1:])) else None
    size = next((arg for arg in args[1:] if isinstance(arg, pd.DataFrame) and not is_labels(arg)), None)
    return neutralize(x, groups, None if size is None else _log_size(size))


def _resample(frame, period):
    """Strictly causal calendar period resample: carries forward completed period's last bar on next period start."""
    import pandas as pd

    idx = pd.DatetimeIndex(frame.index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    keys = idx.to_period(RESAMPLE[period])
    filled = frame.groupby(keys).ffill()
    order = pd.Series(keys)
    started = (order != order.shift(1)).to_numpy(copy=True)
    if len(started):
        started[0] = False
    return filled.shift(1).where(np.broadcast_to(started[:, None], frame.shape)).ffill()


def _arr_of(val, shape) -> np.ndarray:
    if isinstance(val, (int, float)):
        return np.full(shape, float(val), dtype=np.float64)
    return np.asarray(val, dtype=np.float64)


def _eval_binary(op: str, left, right, shape) -> np.ndarray:
    a, b = _arr_of(left, shape), _arr_of(right, shape)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        if op == "+":
            return _finite_array(a + b)
        if op == "-":
            return _finite_array(a - b)
        if op == "*":
            return _finite_array(a * b)
        if op == "/":
            return _finite_array(a / b)
        bad = ~np.isfinite(a) | ~np.isfinite(b)
        if op == ">":
            return np.where(bad, np.nan, (a > b).astype(np.float64))
        if op == "<":
            return np.where(bad, np.nan, (a < b).astype(np.float64))
        if op == ">=":
            return np.where(bad, np.nan, (a >= b).astype(np.float64))
        if op == "<=":
            return np.where(bad, np.nan, (a <= b).astype(np.float64))
        if op == "==":
            return np.where(bad, np.nan, (a == b).astype(np.float64))
        if op == "!=":
            return np.where(bad, np.nan, (a != b).astype(np.float64))
        if op == "&":
            return np.where(bad, np.nan, ((a != 0.0) & (b != 0.0)).astype(np.float64))
        if op == "|":
            return np.where(bad, np.nan, ((a != 0.0) | (b != 0.0)).astype(np.float64))
    raise FormulaError("syntax", 0, 0, f"Unsupported binary operator: {op}")


_UNARY_TS = {
    "Ref": op_ref,
    "Delta": op_delta,
    "Mean": op_mean,
    "Sum": op_sum,
    "Std": op_std,
    "Var": op_var,
    "Skew": op_skew,
    "Kurt": op_kurt,
    "Max": op_max,
    "Min": op_min,
    "Med": op_med,
    "Mad": op_mad,
    "Slope": op_slope,
    "Rsquare": op_rsquare,
    "Resi": op_resi,
    "Rank": op_rank,
    "Count": op_count,
    "EMA": op_ema,
    "WMA": op_wma,
    "IdxMax": op_idxmax,
    "IdxMin": op_idxmin,
}


class _Evaluator:
    """Direct vectorized AST evaluator on 2-D float64 numpy arrays (zero Qlib)."""

    def __init__(self, context: Context, source: str | None = None, known: dict | None = None):
        self.context = context
        self.source = source
        self.known = known or {}
        self.shape = context.shape

    def eval_array(self, node: Node) -> np.ndarray:
        val = self._eval(node)
        return _arr_of(val, self.shape)

    def eval_frame(self, node: Node):
        return self.context.frame(self.eval_array(node))

    def _eval(self, node: Node):
        if node.kind == "num":
            return float(node.value)
        if self.known and self.source is not None and node.kind not in {"field", "str"}:
            key = _unwrap(node.text(self.source).strip())
            if key in self.known:
                return _finite_array(self.known[key].to_numpy(dtype=np.float64))
        if node.kind == "field":
            if node.value in CLASSIFICATION:
                raise FormulaError("function", node.at, node.length, f"{node.value} names a group; use it in Neutralize or IndRank")
            return _finite_array(self.context.table(node.value).to_numpy(dtype=np.float64))
        if node.kind == "neg":
            inner = self._eval(node.args[0])
            return -inner if isinstance(inner, (int, float)) else _finite_array(-inner)
        if node.kind == "bin":
            left = self._eval(node.args[0])
            right = self._eval(node.args[1])
            return _eval_binary(node.value, left, right, self.shape)

        name = node.value
        operator = OPERATORS[name]

        if operator.kind == "cs":
            import pandas as pd

            args = []
            for arg in node.args[:len(operator.args)]:
                if arg.kind == "field" and arg.value in CLASSIFICATION:
                    if self.context.industry is None:
                        raise FormulaError("field", arg.at, arg.length, "$industry is not in this run's data")
                    args.append(self.context.industry)
                else:
                    args.append(self.eval_frame(arg))
            if self.context.eligible is not None:
                args[0] = args[0].where(self.context.eligible)
            if name == "Neutralize" and len(args) == 2 and isinstance(args[1], pd.DataFrame) and not is_labels(args[1]):
                return neutralize(args[0], None, _log_size(args[1])).to_numpy(dtype=np.float64)
            return _cross(name, [a for a in args if a is not None], self.context).to_numpy(dtype=np.float64)

        if operator.kind == "series":
            if name == "TResample":
                return _finite_array(_resample(self.eval_frame(node.args[0]), node.args[1].value).to_numpy(dtype=np.float64))
            target = node.args[0].value
            table = self.eval_frame(node.args[1])
            if target not in table.columns:
                raise FormulaError("field", node.args[0].at, node.args[0].length, f"{target} is not in this run's data; add it to the symbols")
            return _finite_array(np.broadcast_to(table[target].to_numpy(dtype=np.float64)[:, None], self.shape).copy())

        if operator.kind == "ts":
            if name in _UNARY_TS:
                arr = _finite_array(self.eval_array(node.args[0]))
                n = int(_whole(node.args[1]))
                return _finite_array(_UNARY_TS[name](arr, n))
            if name == "Quantile":
                arr = _finite_array(self.eval_array(node.args[0]))
                n = int(_whole(node.args[1]))
                q = float(_whole(node.args[2]))
                return _finite_array(op_quantile(arr, n, q))
            if name == "Cov":
                return _finite_array(op_cov(_finite_array(self.eval_array(node.args[0])), _finite_array(self.eval_array(node.args[1])), int(_whole(node.args[2]))))
            if name == "Corr":
                return _finite_array(op_corr(_finite_array(self.eval_array(node.args[0])), _finite_array(self.eval_array(node.args[1])), int(_whole(node.args[2]))))

        # Element-wise operators (16)
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            if name == "Abs":
                return _finite_array(np.abs(self.eval_array(node.args[0])))
            if name == "Log":
                a = self.eval_array(node.args[0])
                ok = np.isfinite(a) & (a > 0.0)
                return _finite_array(np.where(ok, np.log(np.where(ok, a, 1.0)), np.nan))
            if name == "Sign":
                return _finite_array(np.sign(_finite_array(self.eval_array(node.args[0]))))
            if name == "Power":
                a = _finite_array(self.eval_array(node.args[0]))
                q = float(_whole(node.args[1]))
                return _finite_array(np.power(a, q))
            if name == "If":
                c = self.eval_array(node.args[0])
                y = _finite_array(self.eval_array(node.args[1]))
                z = _finite_array(self.eval_array(node.args[2]))
                return np.where(~np.isfinite(c), np.nan, np.where(c != 0.0, y, z))
            if name == "Greater":
                return _finite_array(np.maximum(_finite_array(self.eval_array(node.args[0])), _finite_array(self.eval_array(node.args[1]))))
            if name == "Less":
                return _finite_array(np.minimum(_finite_array(self.eval_array(node.args[0])), _finite_array(self.eval_array(node.args[1]))))
            if name in ("Gt", "Ge", "Lt", "Le", "Eq", "Ne", "And", "Or"):
                sym = {"Gt": ">", "Ge": ">=", "Lt": "<", "Le": "<=", "Eq": "==", "Ne": "!=", "And": "&", "Or": "|"}[name]
                return _eval_binary(sym, self.eval_array(node.args[0]), self.eval_array(node.args[1]), self.shape)
            if name == "Not":
                a = self.eval_array(node.args[0])
                return np.where(~np.isfinite(a), np.nan, (a == 0.0).astype(np.float64))

        raise FormulaError("function", node.at, len(name), f"Unsupported operator: {name}")


def warmed(values, tree, source, context):
    """Mask each instrument's initial warm-up bars required by the formula's lookback."""
    back = int(_back(tree, source))
    fields = [fld for fld in leaves(tree) if fld in context.tables]
    if back <= 0 or not fields:
        return values
    present = np.logical_and.reduce([np.isfinite(context.tables[fld].to_numpy(dtype=np.float64)) for fld in fields])
    rows = len(present)
    first = np.where(present.any(axis=0), present.argmax(axis=0), rows)
    early = np.arange(rows)[:, None] < (first + back)[None, :]
    return values.mask(early)


def evaluate(source, context, parts=(), *, ahead=False):
    """Evaluate a formula to a wide DataFrame (bars x instruments); infinities become NaN."""
    tree = parse(source, ahead=ahead)
    found, known = {}, {}
    for part in parts:
        table = context.tables.get(part)
        if table is None:
            inner = _Evaluator(context, part, dict(known))
            table = known[part] = inner.eval_frame(parse(part))
        found[part] = table.replace([np.inf, -np.inf], np.nan)
        if not ahead:
            found[part] = warmed(found[part], parse(part), part, context)
    ev = _Evaluator(context, source, known)
    result = ev.eval_frame(tree).replace([np.inf, -np.inf], np.nan)
    if not ahead:
        result = warmed(result, tree, source, context)
    return (result, found) if parts else result


# ---------------------------------------------------------------------------------------------------------------- Python `ops` facade
class _OpsNamespace:
    """DataFrame-friendly facade for all 47 operators, exposed as ``talyx_quant.ops``."""

    @staticmethod
    def _wrap(arg, fn, *rest):
        import pandas as pd

        if isinstance(arg, pd.DataFrame):
            arr = _finite_array(fn(_finite_array(arg.to_numpy(dtype=np.float64)), *rest))
            return pd.DataFrame(arr, index=arg.index, columns=arg.columns)
        if isinstance(arg, pd.Series):
            arr = _finite_array(fn(_finite_array(arg.to_numpy(dtype=np.float64)), *rest))
            return pd.Series(arr, index=arg.index, name=arg.name)
        return _finite_array(fn(_finite_array(arg), *rest))

    @staticmethod
    def _wrap2(left, right, fn, *rest):
        import pandas as pd

        if isinstance(left, pd.DataFrame):
            r_arr = _finite_array(
                right.reindex_like(left).to_numpy(dtype=np.float64)
                if isinstance(right, pd.DataFrame)
                else np.broadcast_to(np.asarray(right, dtype=np.float64), left.shape)
            )
            arr = _finite_array(fn(_finite_array(left.to_numpy(dtype=np.float64)), r_arr, *rest))
            return pd.DataFrame(arr, index=left.index, columns=left.columns)
        if isinstance(left, pd.Series):
            r_arr = _finite_array(
                right.reindex_like(left).to_numpy(dtype=np.float64)
                if isinstance(right, pd.Series)
                else np.broadcast_to(np.asarray(right, dtype=np.float64), left.shape)
            )
            arr = _finite_array(fn(_finite_array(left.to_numpy(dtype=np.float64)), r_arr, *rest))
            return pd.Series(arr, index=left.index, name=left.name)
        return _finite_array(fn(_finite_array(left), _finite_array(right), *rest))

    def Ref(self, x, n): return self._wrap(x, op_ref, int(n))
    def Delta(self, x, n): return self._wrap(x, op_delta, int(n))
    def Mean(self, x, n): return self._wrap(x, op_mean, int(n))
    def Sum(self, x, n): return self._wrap(x, op_sum, int(n))
    def Std(self, x, n): return self._wrap(x, op_std, int(n))
    def Var(self, x, n): return self._wrap(x, op_var, int(n))
    def Skew(self, x, n): return self._wrap(x, op_skew, int(n))
    def Kurt(self, x, n): return self._wrap(x, op_kurt, int(n))
    def Max(self, x, n): return self._wrap(x, op_max, int(n))
    def Min(self, x, n): return self._wrap(x, op_min, int(n))
    def Med(self, x, n): return self._wrap(x, op_med, int(n))
    def Mad(self, x, n): return self._wrap(x, op_mad, int(n))
    def Slope(self, x, n): return self._wrap(x, op_slope, int(n))
    def Rsquare(self, x, n): return self._wrap(x, op_rsquare, int(n))
    def Resi(self, x, n): return self._wrap(x, op_resi, int(n))
    def Rank(self, x, n): return self._wrap(x, op_rank, int(n))
    def Count(self, x, n): return self._wrap(x, op_count, int(n))
    def EMA(self, x, n): return self._wrap(x, op_ema, int(n))
    def WMA(self, x, n): return self._wrap(x, op_wma, int(n))
    def IdxMax(self, x, n): return self._wrap(x, op_idxmax, int(n))
    def IdxMin(self, x, n): return self._wrap(x, op_idxmin, int(n))
    def Quantile(self, x, n, q): return self._wrap(x, op_quantile, int(n), float(q))
    def Cov(self, x, y, n): return self._wrap2(x, y, op_cov, int(n))
    def Corr(self, x, y, n): return self._wrap2(x, y, op_corr, int(n))

    def CSRank(self, x):
        clean = _finite_frame(x)
        return clean.rank(axis=1, pct=True)

    def CSZScore(self, x):
        clean = _finite_frame(x)
        with np.errstate(divide="ignore", invalid="ignore"):
            return _finite_frame(clean.sub(clean.mean(axis=1), axis=0).div(clean.std(axis=1, ddof=1), axis=0))

    def CSDemean(self, x):
        clean = _finite_frame(x)
        return _finite_frame(clean.sub(clean.mean(axis=1), axis=0))

    def IndRank(self, x, industry):
        clean = _finite_frame(x)
        ctx = Context({"$x": clean}, industry=industry)
        return _cross("IndRank", [clean, industry], ctx)

    def Neutralize(self, x, industry=None, size=None):
        if size is None and industry is not None and not is_labels(industry):
            size, industry = industry, None
        return neutralize(_finite_frame(x), industry, None if size is None else _log_size(size))

    def Abs(self, x): return _finite_frame(np.abs(_finite_frame(x)))

    def Log(self, x):
        clean = _finite_frame(x)
        with np.errstate(divide="ignore", invalid="ignore"):
            if hasattr(clean, "where"):
                return _finite_frame(np.log(clean.where(clean > 0)))
            ok = np.isfinite(clean) & (clean > 0)
            return _finite_array(np.where(ok, np.log(np.where(ok, clean, 1.0)), np.nan))

    def Sign(self, x): return _finite_frame(np.sign(_finite_frame(x)))

    def Power(self, x, q):
        clean = _finite_frame(x)
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            return _finite_frame(np.power(clean, float(q)))

    def Greater(self, x, y): return _finite_frame(np.maximum(_finite_frame(x), _finite_frame(y)))
    def Less(self, x, y): return _finite_frame(np.minimum(_finite_frame(x), _finite_frame(y)))

    def If(self, cond, y, z):
        import pandas as pd

        if isinstance(cond, pd.DataFrame):
            c = cond.to_numpy(dtype=np.float64)
            ya = _finite_array(y.reindex_like(cond).to_numpy(dtype=np.float64) if isinstance(y, pd.DataFrame) else np.broadcast_to(np.asarray(y, dtype=np.float64), c.shape))
            za = _finite_array(z.reindex_like(cond).to_numpy(dtype=np.float64) if isinstance(z, pd.DataFrame) else np.broadcast_to(np.asarray(z, dtype=np.float64), c.shape))
            return pd.DataFrame(np.where(~np.isfinite(c), np.nan, np.where(c != 0.0, ya, za)), index=cond.index, columns=cond.columns)
        c = np.asarray(cond, dtype=np.float64)
        return np.where(~np.isfinite(c), np.nan, np.where(c != 0.0, _finite_array(y), _finite_array(z)))

    def Gt(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary(">", a, b, a.shape))
    def Ge(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary(">=", a, b, a.shape))
    def Lt(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary("<", a, b, a.shape))
    def Le(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary("<=", a, b, a.shape))
    def Eq(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary("==", a, b, a.shape))
    def Ne(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary("!=", a, b, a.shape))
    def And(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary("&", a, b, a.shape))
    def Or(self, x, y): return self._wrap2(x, y, lambda a, b: _eval_binary("|", a, b, a.shape))
    def Not(self, x): return self._wrap(x, lambda a: np.where(~np.isfinite(a), np.nan, (a == 0.0).astype(np.float64)))
    def TResample(self, x, period): return _finite_frame(_resample(_finite_frame(x), period))

    def ChangeInstrument(self, symbol, x):
        import pandas as pd

        clean = _finite_frame(x)
        if symbol not in clean.columns:
            raise KeyError(f"{symbol} is not in columns")
        return pd.DataFrame(np.broadcast_to(clean[symbol].to_numpy(dtype=np.float64)[:, None], clean.shape).copy(), index=clean.index, columns=clean.columns)


ops = _OpsNamespace()
