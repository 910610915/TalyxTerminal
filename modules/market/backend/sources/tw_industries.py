"""Official TWSE / TPEx 35-industry taxonomy and strict vocabulary security classification."""

from __future__ import annotations

import re

from talyx_sdk.i18n import mark

# Official TWSE / TPEx two-digit industry codes: 35 active classifications plus 4 defensive legacy codes
# (07, 13, 19, 34) that may still appear in historical metadata.
TW_INDUSTRY_CODES: dict[str, str] = {
    "01": mark("Cement"),
    "02": mark("Food"),
    "03": mark("Plastics"),
    "04": mark("Textiles"),
    "05": mark("Electric Machinery"),
    "06": mark("Electrical & Cable"),
    "07": mark("Chemicals & Biotech"),
    "08": mark("Glass & Ceramics"),
    "09": mark("Paper & Pulp"),
    "10": mark("Iron & Steel"),
    "11": mark("Rubber"),
    "12": mark("Automobile"),
    "13": mark("Electronics"),
    "14": mark("Building Material & Construction"),
    "15": mark("Shipping & Transportation"),
    "16": mark("Tourism & Hospitality"),
    "17": mark("Financial & Insurance"),
    "18": mark("Trading & Consumers' Goods"),
    "19": mark("Conglomerates"),
    "20": mark("Other"),
    "21": mark("Chemicals"),
    "22": mark("Biotechnology & Medical Care"),
    "23": mark("Oil, Gas & Electricity"),
    "24": mark("Semiconductors"),
    "25": mark("Computer & Peripheral Equipment"),
    "26": mark("Optoelectronics"),
    "27": mark("Communications & Internet"),
    "28": mark("Electronic Parts & Components"),
    "29": mark("Electronic Products Distribution"),
    "30": mark("Information Service"),
    "31": mark("Other Electronic"),
    "32": mark("Cultural & Creative"),
    "33": mark("Agricultural Technology"),
    "34": mark("E-Commerce"),
    "35": mark("Green Energy & Environmental Services"),
    "36": mark("Digital & Cloud Services"),
    "37": mark("Sports & Leisure"),
    "38": mark("Household Goods"),
    "91": mark("Taiwan Depositary Receipts"),
}

_ACTIVE_INDUSTRY_CODES: frozenset[str] = frozenset(TW_INDUSTRY_CODES) - {"07", "13", "19", "34"}

# TWSE warrants: 03xxxx–08xxxx (and 5-digit + P/C/B/Q/F/X); TPEx warrants: 70xxxx–73xxxx (and 5-digit + suffix).
_WARRANT_RE = re.compile(r"^(?:0[3-8]\d{3,4}|7[0-3]\d{3,4})[PCBQFX]?$")
_TDR_RE = re.compile(r"^91\d{2,4}$")
_FX_ETF_RE = re.compile(r"^00\d+[KC]$")
_LEV_ETF_RE = re.compile(r"^00\d+[LR]$")
_BOND_ETF_RE = re.compile(r"^00\d+B$")
_STD_ETF_RE = re.compile(r"^00\d+[A-Z]?$")
_REIT_RE = re.compile(r"^01\d{3}T$")
_ETN_RE = re.compile(r"^02\d{3,4}[A-Z]?$")
_PREF_STOCK_RE = re.compile(r"^\d{4}[A-Z]\d?$")
_COMMON_STOCK_RE = re.compile(r"^\d{4}$")


def resolve_tw_industry(code: str | None) -> str | None:
    """Resolve an official two-digit TWSE/TPEx industry code to its canonical English name."""
    if not code:
        return None
    cleaned = str(code).strip()
    if not cleaned:
        return None
    if cleaned.isdigit() and len(cleaned) == 1:
        cleaned = cleaned.zfill(2)
    return TW_INDUSTRY_CODES.get(cleaned)


def is_tw_warrant(code: str) -> bool:
    """True when ``code`` (with or without ``.TW``/``.TWO``) is a Taiwan warrant or CBBC."""
    bare = code.strip().upper().split(".", 1)[0]
    return bool(_WARRANT_RE.fullmatch(bare))


def _detect_fx_etf_currency(bare: str, name: str | None) -> str:
    """Detect trading currency for foreign-currency ETF counters (``00xxxK`` / ``00xxxC``)."""
    text = (name or "").upper()
    if "+U" in text or "+櫃U" in text or "美元" in text or "USD" in text:
        return "USD"
    if "+R" in text or "+櫃R" in text or "人民幣" in text or "人民币" in text or "CNY" in text or "RMB" in text:
        return "CNY"
    return "USD"


def classify_tw_security(code: str, name: str | None = None) -> tuple[str, str, str] | None:
    """Classify a Taiwan listing code into ``(assetClass, securityType, currency)``.

    Returns ``None`` for warrants, CBBCs, and unrecognized codes. Every returned ``securityType``
    strictly belongs to ``vocabulary.instruments.SecurityType``.
    """
    bare = code.strip().upper().split(".", 1)[0]
    if not bare or _WARRANT_RE.fullmatch(bare):
        return None
    if _TDR_RE.fullmatch(bare):
        return "equity", "depositary_receipt", "TWD"
    if _FX_ETF_RE.fullmatch(bare):
        return "fund", "etf", _detect_fx_etf_currency(bare, name)
    if _LEV_ETF_RE.fullmatch(bare):
        return "fund", "leveraged_etf", "TWD"
    if _BOND_ETF_RE.fullmatch(bare):
        return "fund", "etf", "TWD"
    if _STD_ETF_RE.fullmatch(bare):
        return "fund", "etf", "TWD"
    if _REIT_RE.fullmatch(bare):
        return "fund", "reit", "TWD"
    if _ETN_RE.fullmatch(bare):
        if bare.endswith(("L", "R")):
            return "fund", "leveraged_etf", "TWD"
        return "fund", "etf", "TWD"
    if _PREF_STOCK_RE.fullmatch(bare):
        return "equity", "preferred_stock", "TWD"
    if _COMMON_STOCK_RE.fullmatch(bare) and not bare.startswith(("00", "01", "02", "91")):
        return "equity", "common_stock", "TWD"
    return None
