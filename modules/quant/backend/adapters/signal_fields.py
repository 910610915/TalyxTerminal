"""Signal UI field catalog with localized labels and help text (kept in backend adapters, out of native/)."""
from __future__ import annotations

from typing import Any

from talyx_sdk.i18n import t

from ...native.fundamentals.catalog import METRIC_CATALOG, RAW_FIN_ALIAS_RE, RAW_FIN_FIELD_PREFIX


def signal_field_specs(raw_specs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Structured field catalog for Signal UI ``Fields`` popover (Market & derivatives vs Fundamentals PIT)."""
    market_specs: list[dict[str, Any]] = [
        {"name": "$open", "group": "market", "label": t("Open"), "cadence": "Bar", "help": t("Opening price (adjusted by run setting)")},
        {"name": "$high", "group": "market", "label": t("High"), "cadence": "Bar", "help": t("High price (adjusted by run setting)")},
        {"name": "$low", "group": "market", "label": t("Low"), "cadence": "Bar", "help": t("Low price (adjusted by run setting)")},
        {"name": "$close", "group": "market", "label": t("Close"), "cadence": "Bar", "help": t("Closing price (adjusted by run setting)")},
        {"name": "$volume", "group": "market", "label": t("Volume"), "cadence": "Bar", "help": t("Bar trading volume")},
        {"name": "$turnover", "group": "market", "label": t("Turnover"), "cadence": "Bar", "help": t("Reported bar trading turnover (when provided by Market)")},
        {"name": "$vwap", "group": "market", "label": t("VWAP"), "cadence": "Bar", "help": t("Volume-weighted average price from real turnover / volume")},
        {"name": "$amount", "group": "market", "label": t("Dollar volume"), "cadence": "Bar", "help": t("Dollar volume (real turnover when present, else close × volume)")},
        {"name": "$size", "group": "market", "label": t("Size (USD)"), "cadence": "Daily", "help": t("USD-converted market cap for cross-market neutralization (unlike trading-currency PIT $market_cap)")},
        {"name": "$shares", "group": "market", "label": t("Shares"), "cadence": "PIT", "help": t("Point-in-time total shares outstanding")},
        {"name": "$industry", "group": "market", "label": t("Industry"), "cadence": "PIT", "help": t("Point-in-time industry classification for group operators")},
        {"name": "$buy_volume", "group": "market", "label": t("Buy volume"), "cadence": "Bar", "help": t("Taker buy volume (when provided by Market)")},
        {"name": "$sell_volume", "group": "market", "label": t("Sell volume"), "cadence": "Bar", "help": t("Taker sell volume (when provided by Market)")},
        {"name": "$delta", "group": "market", "label": t("Volume delta"), "cadence": "Bar", "help": t("Buy minus sell volume (when provided by Market)")},
        {"name": "$spread", "group": "market", "label": t("Spread"), "cadence": "Bar", "help": t("Bid-ask spread on bar (when provided by Market)")},
        {"name": "$open_interest", "group": "market", "label": t("Open interest"), "cadence": "Bar", "help": t("Derivatives open interest (point-in-time)")},
        {"name": "$long_short_account_ratio", "group": "market", "label": t("Long/short account ratio"), "cadence": "Bar", "help": t("Global long/short account ratio (point-in-time)")},
        {"name": "$top_trader_account_ratio", "group": "market", "label": t("Top trader account ratio"), "cadence": "Bar", "help": t("Top-trader long/short account ratio (point-in-time)")},
        {"name": "$top_trader_position_ratio", "group": "market", "label": t("Top trader position ratio"), "cadence": "Bar", "help": t("Top-trader long/short position ratio (point-in-time)")},
        {"name": "$taker_volume", "group": "market", "label": t("Taker buy/sell ratio"), "cadence": "Bar", "help": t("Taker buy/sell volume ratio (point-in-time)")},
    ]

    fin_labels_help: dict[str, tuple[str, str]] = {
        "revenue_ttm": (t("Revenue (TTM)"), t("Trailing 12-month operating revenue (PIT)")),
        "revenue_q": (t("Revenue (Q)"), t("Single-quarter operating revenue (PIT)")),
        "gross_profit_ttm": (t("Gross profit (TTM)"), t("Trailing 12-month gross profit (PIT)")),
        "operating_income_ttm": (t("Operating income (TTM)"), t("Trailing 12-month operating income (PIT)")),
        "ebitda_ttm": (t("EBITDA (TTM)"), t("Trailing 12-month EBITDA (PIT)")),
        "net_income_ttm": (t("Net income (TTM)"), t("Trailing 12-month net income attributable to common (PIT)")),
        "net_income_q": (t("Net income (Q)"), t("Single-quarter net income attributable to common (PIT)")),
        "eps_ttm": (t("EPS (TTM)"), t("Trailing 12-month diluted earnings per share (PIT)")),
        "ocf_ttm": (t("Operating cash flow (TTM)"), t("Trailing 12-month operating cash flow (PIT)")),
        "fcf_ttm": (t("Free cash flow (TTM)"), t("Trailing 12-month free cash flow (OCF minus CapEx, PIT)")),
        "rd_expense_ttm": (t("R&D expense (TTM)"), t("Trailing 12-month research & development expense (PIT)")),
        "dividends_paid_ttm": (t("Dividends paid (TTM)"), t("Trailing 12-month cash dividends paid (US filings; A-share $dividend_yield uses corporate actions)")),
        "revenue_yoy": (t("Revenue YoY"), t("Single-quarter revenue year-over-year growth rate (decimal, PIT)")),
        "net_income_yoy": (t("Net income YoY"), t("Single-quarter net income year-over-year growth rate (decimal, PIT)")),
        "eps_yoy": (t("EPS YoY"), t("Single-quarter EPS year-over-year growth rate (decimal, PIT)")),
        "total_assets_mrq": (t("Total assets (MRQ)"), t("Most recent quarter total assets (PIT)")),
        "total_liabilities_mrq": (t("Total liabilities (MRQ)"), t("Most recent quarter total liabilities (PIT)")),
        "book_value_mrq": (t("Book value (MRQ)"), t("Most recent quarter common shareholders' equity (PIT)")),
        "cash_mrq": (t("Cash & equivalents (MRQ)"), t("Most recent quarter cash and short-term investments (PIT)")),
        "net_debt_mrq": (t("Net debt (MRQ)"), t("Most recent quarter total debt minus cash (PIT)")),
        "roe_ttm": (t("ROE (TTM)"), t("Return on equity: net_income_ttm / MRQ book value (decimal, PIT)")),
        "roa_ttm": (t("ROA (TTM)"), t("Return on assets: net_income_ttm / MRQ total assets (decimal, PIT)")),
        "gross_margin_ttm": (t("Gross margin (TTM)"), t("Gross profit / revenue over trailing 12 months (decimal, PIT)")),
        "net_margin_ttm": (t("Net margin (TTM)"), t("Net income / revenue over trailing 12 months (decimal, PIT)")),
        "operating_margin_ttm": (t("Operating margin (TTM)"), t("Operating income / revenue over trailing 12 months (decimal, PIT)")),
        "rd_to_revenue_ttm": (t("R&D / revenue (TTM)"), t("R&D expense / revenue over trailing 12 months (decimal, PIT)")),
        "debt_to_assets": (t("Debt / assets"), t("Total liabilities / total assets (MRQ decimal, PIT)")),
        "debt_to_equity": (t("Debt / equity"), t("Total liabilities / common book value (MRQ decimal, PIT)")),
        "current_ratio": (t("Current ratio"), t("Current assets / current liabilities (MRQ, PIT)")),
        "market_cap": (t("Market cap"), t("Point-in-time market cap in trading currency using split-forward shares (unlike USD $size)")),
        "pe_ttm": (t("P/E (TTM)"), t("Price-to-earnings ratio: market cap / TTM net income (NaN if earnings <= 0)")),
        "pb_mrq": (t("P/B (MRQ)"), t("Price-to-book ratio: market cap / MRQ book value (NaN if book value <= 0)")),
        "ps_ttm": (t("P/S (TTM)"), t("Price-to-sales ratio: market cap / TTM revenue (NaN if revenue <= 0)")),
        "pcf_ttm": (t("P/CF (TTM)"), t("Price-to-cash-flow ratio: market cap / TTM operating cash flow (NaN if OCF <= 0)")),
        "ev_ebitda": (t("EV / EBITDA"), t("(Market cap + MRQ net debt) / TTM EBITDA (NaN if EBITDA <= 0)")),
        "fcf_yield": (t("FCF yield"), t("TTM free cash flow / market cap (decimal, negative allowed)")),
        "dividend_yield": (t("Dividend yield"), t("Trailing 365-day split-adjusted cash dividends / raw close (US fallback: dividends_paid_ttm / market_cap)")),
    }

    fin_specs: list[dict[str, Any]] = []
    for item in METRIC_CATALOG:
        name = item["name"]
        label, help_text = fin_labels_help[name]
        fin_specs.append({
            "name": f"${name}",
            "group": "fundamentals",
            "label": label,
            "cadence": item["cadence"],
            "help": help_text,
        })

    for spec in raw_specs or ():
        if isinstance(spec, dict) and spec.get("alias"):
            alias = str(spec["alias"]).strip()
            metric = str(spec.get("metric") or "").strip()
            if alias and RAW_FIN_ALIAS_RE.fullmatch(alias):
                fin_specs.append({
                    "name": f"{RAW_FIN_FIELD_PREFIX}{alias}",
                    "group": "fundamentals",
                    "label": alias,
                    "cadence": str(spec.get("periodKind") or "Raw"),
                    "help": t("Raw financial field mapped to {metric}", metric=metric or alias),
                })

    return [*market_specs, *fin_specs]
