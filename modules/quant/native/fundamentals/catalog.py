"""37-metric PIT fundamentals catalog, constants, raw-field validation, and source display names."""
from __future__ import annotations

import re
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

NS = 1_000_000_000
MS_TO_NS = 1_000_000
DAY_NS = 86_400 * NS

QUARTERLY_STALE_KNOWN_NS = 195 * DAY_NS
QUARTERLY_STALE_PERIOD_NS = 230 * DAY_NS
ANNUAL_STALE_KNOWN_NS = 400 * DAY_NS
ANNUAL_STALE_PERIOD_NS = 510 * DAY_NS
DIVIDEND_LOOKBACK_DAYS = 365
DIVIDEND_LOOKBACK_NS = DIVIDEND_LOOKBACK_DAYS * DAY_NS

MAX_RAW_FINANCIALS = 20
RAW_FIN_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
RAW_FIN_FIELD_PREFIX = "$raw_fin."
RAW_FIN_NAME_PREFIX = "raw_fin."

FILING_DATE_MODES = ("strict", "statutory_lag")
PERIOD_KINDS = ("TTM", "FQ", "FY", "MRQ", "YTD")

# ── 37-Metric Canonical Dictionary (29 stored + 8 dynamic) ───────────────────

METRIC_CATALOG: tuple[dict[str, str], ...] = (
    # Income statement & cash flow (TTM / FQ)
    {"name": "revenue_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored", "cadence": "TTM"},
    {"name": "revenue_q", "periodKind": "FQ", "unit": "currency", "category": "income", "storage": "stored", "cadence": "FQ"},
    {"name": "gross_profit_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored", "cadence": "TTM"},
    {"name": "operating_income_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored", "cadence": "TTM"},
    {"name": "ebitda_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored", "cadence": "TTM"},
    {"name": "net_income_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored", "cadence": "TTM"},
    {"name": "net_income_q", "periodKind": "FQ", "unit": "currency", "category": "income", "storage": "stored", "cadence": "FQ"},
    {"name": "eps_ttm", "periodKind": "TTM", "unit": "currency/share", "category": "income", "storage": "stored", "cadence": "TTM"},
    {"name": "ocf_ttm", "periodKind": "TTM", "unit": "currency", "category": "cashflow", "storage": "stored", "cadence": "TTM"},
    {"name": "fcf_ttm", "periodKind": "TTM", "unit": "currency", "category": "cashflow", "storage": "stored", "cadence": "TTM"},
    {"name": "rd_expense_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored", "cadence": "TTM"},
    {"name": "dividends_paid_ttm", "periodKind": "TTM", "unit": "currency", "category": "cashflow", "storage": "stored", "cadence": "TTM"},
    # Growth (YoY decimals)
    {"name": "revenue_yoy", "periodKind": "FQ", "unit": "ratio", "category": "growth", "storage": "stored", "cadence": "FQ"},
    {"name": "net_income_yoy", "periodKind": "FQ", "unit": "ratio", "category": "growth", "storage": "stored", "cadence": "FQ"},
    {"name": "eps_yoy", "periodKind": "FQ", "unit": "ratio", "category": "growth", "storage": "stored", "cadence": "FQ"},
    # Balance sheet (MRQ)
    {"name": "total_assets_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored", "cadence": "MRQ"},
    {"name": "total_liabilities_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored", "cadence": "MRQ"},
    {"name": "book_value_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored", "cadence": "MRQ"},
    {"name": "cash_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored", "cadence": "MRQ"},
    {"name": "net_debt_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored", "cadence": "MRQ"},
    # Profitability & solvency ratios (decimals)
    {"name": "roe_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored", "cadence": "TTM"},
    {"name": "roa_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored", "cadence": "TTM"},
    {"name": "gross_margin_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored", "cadence": "TTM"},
    {"name": "net_margin_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored", "cadence": "TTM"},
    {"name": "operating_margin_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored", "cadence": "TTM"},
    {"name": "rd_to_revenue_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored", "cadence": "TTM"},
    {"name": "debt_to_assets", "periodKind": "MRQ", "unit": "ratio", "category": "solvency", "storage": "stored", "cadence": "MRQ"},
    {"name": "debt_to_equity", "periodKind": "MRQ", "unit": "ratio", "category": "solvency", "storage": "stored", "cadence": "MRQ"},
    {"name": "current_ratio", "periodKind": "MRQ", "unit": "ratio", "category": "solvency", "storage": "stored", "cadence": "MRQ"},
    # Dynamic price-dependent valuation metrics (#30-#37)
    {"name": "market_cap", "periodKind": "PIT", "unit": "currency", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
    {"name": "pe_ttm", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
    {"name": "pb_mrq", "periodKind": "MRQ", "unit": "multiple", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
    {"name": "ps_ttm", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
    {"name": "pcf_ttm", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
    {"name": "ev_ebitda", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
    {"name": "fcf_yield", "periodKind": "TTM", "unit": "ratio", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
    {"name": "dividend_yield", "periodKind": "TTM", "unit": "ratio", "category": "valuation", "storage": "dynamic", "cadence": "Daily"},
)

STANDARD_STORED_METRICS: tuple[str, ...] = tuple(
    item["name"] for item in METRIC_CATALOG if item["storage"] == "stored"
)
DYNAMIC_VALUATION_METRICS: tuple[str, ...] = tuple(
    item["name"] for item in METRIC_CATALOG if item["storage"] == "dynamic"
)
STANDARD_FINANCIAL_METRICS: tuple[str, ...] = STANDARD_STORED_METRICS + DYNAMIC_VALUATION_METRICS
STANDARD_STORED_SET: frozenset[str] = frozenset(STANDARD_STORED_METRICS)
DYNAMIC_VALUATION_SET: frozenset[str] = frozenset(DYNAMIC_VALUATION_METRICS)
STANDARD_FINANCIAL_SET: frozenset[str] = frozenset(STANDARD_FINANCIAL_METRICS)
STANDARD_FINANCIAL_FIELDS: frozenset[str] = frozenset(f"${m}" for m in STANDARD_FINANCIAL_METRICS)
DYNAMIC_VALUATION_FIELDS: frozenset[str] = frozenset(f"${m}" for m in DYNAMIC_VALUATION_METRICS)
METRIC_SPECS: dict[str, dict[str, str]] = {item["name"]: dict(item) for item in METRIC_CATALOG}

ADR_VALUATION_BLANKED_METRICS: tuple[str, ...] = (
    "market_cap",
    "pe_ttm",
    "pb_mrq",
    "ps_ttm",
    "pcf_ttm",
    "ev_ebitda",
    "fcf_yield",
)

DYNAMIC_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "market_cap": (),
    "pe_ttm": ("net_income_ttm",),
    "pb_mrq": ("book_value_mrq",),
    "ps_ttm": ("revenue_ttm",),
    "pcf_ttm": ("ocf_ttm",),
    "ev_ebitda": ("net_debt_mrq", "ebitda_ttm"),
    "fcf_yield": ("fcf_ttm",),
    "dividend_yield": ("dividends_paid_ttm",),
}

_TOTAL_SHARE_KINDS = frozenset({"total", "basic", "common", "shares_outstanding", "outstanding"})
_FLOAT_SHARE_KINDS = frozenset({"float", "free_float", "tradable", "circulating"})
_MARKET_DEFAULT_CURRENCY = {"CN": "CNY", "US": "USD", "HK": "HKD", "TW": "TWD"}
_MARKET_TIMEZONES = {
    "CN": "Asia/Shanghai",
    "US": "America/New_York",
    "HK": "Asia/Hong_Kong",
    "TW": "Asia/Taipei",
    "JP": "Asia/Tokyo",
}

def format_source_display_name(source_id: str) -> str:
    """Return a user-facing source label (prefers Market ``source.name``, falls back to ``sourceId``)."""
    raw = str(source_id or "").strip()
    if not raw:
        return ""
    if raw.lower() == "statutory_lag":
        return t("Statutory deadline")
    return raw


def validate_raw_financials(raw_specs: Any) -> list[dict[str, Any]]:
    """Validate and normalize ``rawFinancials`` declarations (max 20, unique regex aliases)."""
    if raw_specs is None:
        return []
    if not isinstance(raw_specs, list):
        raise ContractError("invalid_input", t("rawFinancials must be a list of field declarations."))
    if len(raw_specs) > MAX_RAW_FINANCIALS:
        raise ContractError(
            "invalid_input",
            t("At most {limit} raw financial fields can be declared.", limit=MAX_RAW_FINANCIALS),
        )
    out: list[dict[str, Any]] = []
    seen_aliases: set[str] = set()
    for item in raw_specs:
        if not isinstance(item, dict):
            raise ContractError("invalid_input", t("Each raw financial field must be an object with alias and metric."))
        alias = str(item.get("alias") or "").strip()
        metric = str(item.get("metric") or "").strip()
        if not alias or not RAW_FIN_ALIAS_RE.fullmatch(alias):
            raise ContractError(
                "invalid_input",
                t("Raw financial alias '{alias}' must start with a letter or underscore and use letters, digits, or underscores (max 64 chars).", alias=alias),
            )
        if alias in seen_aliases:
            raise ContractError(
                "invalid_input",
                t("Duplicate raw financial alias: {alias}", alias=alias),
            )
        if not metric:
            raise ContractError(
                "invalid_input",
                t("Raw financial field '{alias}' requires a Market metric name.", alias=alias),
            )
        seen_aliases.add(alias)
        entry: dict[str, Any] = {"alias": alias, "metric": metric}
        source = item.get("source")
        if source is not None and str(source).strip():
            entry["source"] = str(source).strip()
        period_kind = item.get("periodKind")
        if period_kind is not None and str(period_kind).strip():
            pk = str(period_kind).strip().upper()
            if pk not in PERIOD_KINDS:
                raise ContractError(
                    "invalid_input",
                    t("Unsupported periodKind '{kind}' for raw financial field '{alias}'.", kind=pk, alias=alias),
                )
            entry["periodKind"] = pk
        out.append(entry)
    return out


def raw_financial_aliases(raw_specs: Any) -> set[str]:
    """Return the set of declared alias strings from a ``rawFinancials`` list (best-effort)."""
    if not isinstance(raw_specs, list):
        return set()
    out: set[str] = set()
    for item in raw_specs:
        if isinstance(item, dict):
            alias = str(item.get("alias") or "").strip()
            if alias and RAW_FIN_ALIAS_RE.fullmatch(alias):
                out.add(alias)
    return out
