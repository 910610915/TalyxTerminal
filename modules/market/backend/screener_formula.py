"""Screener formula/condition parser, static analyzer, evaluation context, and compatibility exports.

AST node evaluation lives in ``screener_parts/ast_eval.py`` and official presets live in
``screener_parts/presets.py``; this module re-exports them so all callers remain compatible.
"""

from __future__ import annotations

import ast
from typing import Any

import numpy as np
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .screener_parts.ast_eval import eval_formula_ast as _eval_formula_ast
from .screener_parts.ast_eval import to_bool_mask as _to_bool_mask
from .screener_parts.presets import (
    OFFICIAL_PRESETS as OFFICIAL_PRESETS,
)
from .screener_parts.presets import (
    PRESETS as PRESETS,
)
from .screener_parts.presets import (
    PRESETS_BY_ID as PRESETS_BY_ID,
)

# Canonical financial metric aliases -> source concepts (SEC + Eastmoney + generic)
FINANCIAL_ALIASES: dict[str, tuple[str, ...]] = {
    "roe": ("roe", "ROE", "return_on_equity", "ReturnOnEquity"),
    "revenue": ("revenue", "Revenues", "us-gaap:Revenues", "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax", "TOTAL_OPERATE_INCOME"),
    "net_income": ("net_income", "NetIncomeLoss", "us-gaap:NetIncomeLoss", "PARENT_NETPROFIT"),
    "rev_yoy": ("rev_yoy", "revenue_yoy", "TOTAL_OPERATE_INCOME_YOY"),
    "net_yoy": ("net_yoy", "net_income_yoy", "PARENT_NETPROFIT_YOY"),
    "eps": ("eps", "EarningsPerShareDiluted", "us-gaap:EarningsPerShareDiluted", "BASIC_EPS"),
    "gross_margin": ("gross_margin", "GrossMargin", "XSMLL"),
    "net_margin": ("net_margin", "NetMargin", "XSJLL"),
    "debt_ratio": ("debt_ratio", "DebtToAssets", "ZCFZL"),
    "pe": ("pe", "pe_ttm", "PE"),
    "pe_ttm": ("pe_ttm", "pe", "PE"),
    "pb": ("pb", "pb_mrq", "PB"),
    "pb_mrq": ("pb_mrq", "pb", "PB"),
    "div_yield": ("div_yield", "dividend_yield", "dy"),
    "market_cap": ("market_cap", "cap", "MARKET_CAP"),
}

PRICE_FIELDS = frozenset({"open", "high", "low", "close"})
SERIES_FIELDS = frozenset({
    "open", "high", "low", "close", "volume", "turnover",
    "buyVolume", "sellVolume", "buy_volume", "sell_volume", "delta", "poc",
    "raw_open", "raw_high", "raw_low", "raw_close",
    "adj_open", "adj_high", "adj_low", "adj_close",
})
SNAPSHOT_ONLY_FIELDS = frozenset({
    "last", "price", "pct", "changePct", "change_pct", "change", "prev_close",
    "turnPct", "turn_pct", "volRatio", "vol_ratio", "market_cap", "cap", "float_cap",
    "fdv", "circulating_supply", "total_supply",
    "pe", "pb", "dy", "div_yield", "funding", "funding_8h", "funding_annual", "oi", "open_interest",
    "mark", "index_price", "basis", "limit_up", "limit_down", "is_limit_up", "is_limit_down",
    "is_broken_limit", "was_limit_up", "boards", "yboards", "sealed_amount", "breaks",
    "financing_net_buy", "financing_buy", "financing_balance", "financing_net_5d",
    "st", "halted", "industry", "sector", "symbol", "name", "venue", "market", "assetClass", "asset_class",
})
INDICATOR_FUNCS = frozenset({
    "sma", "ema", "rma", "rsi", "macd", "macd_signal", "macd_hist", "atr",
    "bbands", "bb_mid", "bb_upper", "bb_lower", "stdev", "change", "pct_change", "ret",
    "diff", "highest", "lowest", "sum", "ref", "shift",
})
SCRIPT_SIGNATURE_HINT = (
    'Expected: SCREEN = {"lookback_days": 60, "fields": ["close"], "adjusted": True}; '
    'def screen(m): return [s for s in m.instruments if len(s.close) and s.close[-1] > 10]'
)


# ── condition-to-formula translation ─────────────────────────────────────────


def condition_to_formula(cond: dict[str, Any]) -> str:
    """Translate a structured condition dict into an executable formula snippet."""
    op = str(cond.get("op") or "").strip().lower()
    field = str(cond.get("field") or "").strip()
    if op == "expr":
        return field
    if op == "between":
        lo = cond.get("lo")
        hi = cond.get("hi")
        if lo is None or hi is None:
            raise ContractError("invalid_input", t("Condition {field} between requires lo and hi values", field=field))
        return f"({field}).between({lo!r}, {hi!r})"
    if op in ("in", "not in"):
        rhs = cond.get("rhs")
        if isinstance(rhs, (list, tuple, set)):
            vals = ", ".join(repr(x) for x in rhs)
            return f"({field}) {op} ({vals})"
        return f"({field}) {op} {rhs!r}"
    rhs = cond.get("rhs")
    if op in (">", ">=", "<", "<=") and rhs is None:
        raise ContractError("invalid_input", t("Condition {field} {op} requires a value in rhs", field=field, op=op))
    rhs_str = str(rhs) if isinstance(rhs, str) and not _looks_like_text_field(field) else repr(rhs)
    if op in (">", ">=", "<", "<=", "==", "!="):
        return f"({field}) {op} ({rhs_str})"
    raise ContractError("invalid_input", t("Unsupported condition operator {op}", op=op))


def _looks_like_text_field(field: str) -> bool:
    return field.strip().lower() in ("industry", "sector", "symbol", "name", "venue", "market", "assetclass", "asset_class")


def _sql_quote_path(path: str) -> str:
    """Safely quote a filesystem path for DuckDB SQL string literals."""
    return "'" + path.replace("\\", "/").replace("'", "''") + "'"


def _record_asset_class(rec: dict[str, Any]) -> str:
    """Normalized assetClass string for screening (identifies US/HK warrants reliably)."""
    ac = str(rec.get("assetClass") or "").strip().lower()
    sec = str(rec.get("securityType") or "").strip().lower()
    if ac == "warrant" or sec == "warrant":
        return "warrant"
    sym = str(rec.get("symbol") or "").upper()
    name_upper = str(rec.get("name") or "").upper()
    if str(rec.get("venueId") or "").upper() == "US" and (
        sym.endswith((".W", ".WS", "-WT")) or "WARRANT" in name_upper
    ):
        return "warrant"
    return ac or "equity"


def conditions_to_formula(conditions: list[dict[str, Any]]) -> str:
    parts = [condition_to_formula(c) for c in conditions if c]
    return " and ".join(f"({p})" for p in parts) if parts else "True"


# ── formula static analyzer (lookback, fields, financials, poc) ──────────────


class _FormulaRequirements:
    def __init__(self) -> None:
        self.lookback_bars: int = 0
        self.needs_history: bool = False
        self.needs_orderflow: bool = False
        self.needs_poc: bool = False
        self.financial_metrics: set[str] = set()
        self.referenced_names: set[str] = set()


def _analyze_call(node: ast.Call, req: _FormulaRequirements) -> None:
    if isinstance(node.func, ast.Name):
        fname = node.func.id
        if fname in INDICATOR_FUNCS:
            req.needs_history = True
            int_args = [
                int(a.value)
                for a in node.args
                if isinstance(a, ast.Constant) and isinstance(a.value, int) and not isinstance(a.value, bool)
            ]
            if fname in ("macd", "macd_signal", "macd_hist"):
                slow = int_args[1] if len(int_args) >= 2 else 26
                sig = int_args[2] if len(int_args) >= 3 else 9
                req.lookback_bars = max(req.lookback_bars, max((slow + sig) * 8, 260))
            elif fname in ("ema", "rma", "rsi", "atr"):
                n = int_args[0] if int_args else 14
                req.lookback_bars = max(req.lookback_bars, max(n * 10, 260))
            else:
                n = int_args[0] if int_args else 20
                req.lookback_bars = max(req.lookback_bars, n + 5)
    elif isinstance(node.func, ast.Attribute):
        if node.func.attr != "between":
            raise ContractError("invalid_input", t("Unsupported method .{name} in formula", name=node.func.attr))


def _analyze_name(name: str, req: _FormulaRequirements) -> None:
    req.referenced_names.add(name)
    if name in ("buyVolume", "sellVolume", "buy_volume", "sell_volume", "delta"):
        req.needs_orderflow = True
        req.needs_history = True
        req.lookback_bars = max(req.lookback_bars, 2)
    elif name == "poc":
        req.needs_poc = True
        req.needs_orderflow = True
        req.needs_history = True
        req.lookback_bars = max(req.lookback_bars, 2)
    elif name in SERIES_FIELDS and name not in SNAPSHOT_ONLY_FIELDS:
        if name not in ("open", "high", "low", "close", "volume", "turnover"):
            req.needs_history = True
            req.lookback_bars = max(req.lookback_bars, 2)
    elif name in FINANCIAL_ALIASES or name.startswith("fin_") or ":" in name:
        req.financial_metrics.add(name)


def analyze_formula(formula: str) -> tuple[ast.Expression, _FormulaRequirements]:
    """Parse and statically analyze a formula for required lookback, fields, and financials."""
    if not formula or not formula.strip():
        raise ContractError("invalid_input", t("Formula cannot be empty"))
    try:
        tree = ast.parse(formula.strip(), mode="eval")
    except SyntaxError as exc:
        raise ContractError("invalid_input", t("Formula syntax error: {msg}", msg=exc.msg or str(exc))) from exc

    req = _FormulaRequirements()

    def walk(node: ast.AST) -> None:
        if isinstance(node, ast.Call):
            _analyze_call(node, req)
            for child in ast.iter_child_nodes(node):
                walk(child)
            return
        if isinstance(node, ast.Name):
            _analyze_name(node.id, req)
            return
        if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Await)):
            raise ContractError("invalid_input", t("Unsupported syntax in formula"))
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(tree)
    return tree, req


# ── Formula Evaluation Context ───────────────────────────────────────────────


class _EvalContext:
    """Holds aligned 2D adjusted + raw bar arrays, financials, and snapshots for N instruments."""

    def __init__(
        self,
        instrument_ids: list[str],
        symbols: list[str],
        names: list[str],
        venues: list[str],
        industries: list[str],
        raw_cols: dict[str, np.ndarray],
        adj_cols: dict[str, np.ndarray],
        lengths: np.ndarray,
        financials: dict[str, np.ndarray],
        snapshots: dict[str, np.ndarray],
        text_cols: dict[str, np.ndarray],
        *,
        is_historical: bool = False,
    ):
        self.instrument_ids = instrument_ids
        self.symbols = symbols
        self.names = names
        self.venues = venues
        self.industries = industries
        self.n = len(instrument_ids)
        self.raw = raw_cols
        self.adj = adj_cols
        self.lengths = lengths
        self.financials = financials
        self.snapshots = snapshots
        self.text = text_cols
        self.is_historical = is_historical
        self._merged_metrics: dict[str, np.ndarray] = {}
        self._cache: dict[str, Any] = {}

    def metric_1d(self, name: str) -> np.ndarray | None:
        """Resolve a 1D metric across financials and snapshots without letting all-NaN financials shadow live snapshots."""
        in_fin = name in self.financials
        in_snap = name in self.snapshots
        if in_fin and in_snap:
            cached = self._merged_metrics.get(name)
            if cached is not None:
                return cached
            snap = self.snapshots[name]
            fin = self.financials[name]
            if snap.dtype.kind in ("f", "i", "u"):
                snap_f = np.asarray(snap, dtype=np.float64)
                fin_f = np.asarray(fin, dtype=np.float64)
                merged = (
                    np.where(np.isfinite(fin_f), fin_f, snap_f)
                    if self.is_historical
                    else np.where(np.isfinite(snap_f), snap_f, fin_f)
                )
                self._merged_metrics[name] = merged
                return merged
            return fin
        if in_fin:
            return self.financials[name]
        if in_snap:
            return self.snapshots[name]
        return None

    def last_1d(self, arr: Any) -> np.ndarray:
        if isinstance(arr, (int, float, bool, np.number, np.bool_)):
            return np.full(self.n, arr)
        if isinstance(arr, str):
            return np.full(self.n, arr, dtype=object)
        a = np.asarray(arr)
        if a.ndim == 2:
            if a.shape[1] == 0:
                return np.full(self.n, np.nan, dtype=np.float64)
            return a[:, -1]
        return a


__all__ = [
    "FINANCIAL_ALIASES",
    "INDICATOR_FUNCS",
    "OFFICIAL_PRESETS",
    "PRESETS",
    "PRESETS_BY_ID",
    "PRICE_FIELDS",
    "SCRIPT_SIGNATURE_HINT",
    "SERIES_FIELDS",
    "SNAPSHOT_ONLY_FIELDS",
    "_EvalContext",
    "_FormulaRequirements",
    "_eval_formula_ast",
    "_looks_like_text_field",
    "_record_asset_class",
    "_sql_quote_path",
    "_to_bool_mask",
    "analyze_formula",
    "condition_to_formula",
    "conditions_to_formula",
]
