"""HKEX's list of securities: every Hong Kong listing, updated each trading day.

``ListOfSecurities.xlsx`` has three title rows, then one row per security: stock code
(five digits), name, category, sub-category, board lot, ISIN, ..., trading currency and
the RMB counter's code. Market keeps the categories it serves (Equity, Exchange Traded
Products, Real Estate Investment Trusts); warrants, CBBCs and debt are left out. The list
names only today's listings and no listing dates: a code's period starts when Market
first sees it and moves back to the earliest bar a source returns (codes are reused:
00013 is HUTCHMED since 2021-06-30).
"""

from __future__ import annotations

import io
from datetime import datetime

from talyx_sdk.i18n import t

from ..common import MarketError
from ..routing import in_worker
from .base import Source, coverage, row

URL = "https://www.hkex.com.hk/eng/services/trading/securities/securitieslists/ListOfSecurities.xlsx"
_KEEP = {
    "Equity": ("equity", "common_stock"),
    "Exchange Traded Products": ("fund", "etf"),
    "Real Estate Investment Trusts": ("fund", "reit"),
}
_SUB = {"Depositary Receipts": ("equity", "depositary_receipt"), "Investment Companies": ("fund", "closed_end_fund"),
        "Leveraged and Inverse": ("fund", "leveraged_etf")}
_CURRENCY = {"RMB": "CNY"}
_SPREAD_TABLE = {
    "01": "01", "1": "01", "PART A": "01", "A": "01",
    "03": "03", "3": "03", "PART B": "03", "B": "03",
    "05": "05", "5": "05", "PART D": "05", "D": "05",
}


def _normalize_spread(raw) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip().upper()
    if not text:
        return None
    if text in _SPREAD_TABLE:
        return _SPREAD_TABLE[text]
    if text.isdigit():
        return _SPREAD_TABLE.get(text.zfill(2))
    return None


def parse(body: bytes) -> tuple[list[dict], dict]:
    import openpyxl

    try:
        book = openpyxl.load_workbook(io.BytesIO(body), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - any unreadable workbook is the source's problem
        raise MarketError("source_unavailable", t("HKEX list is unreadable: {exc}", exc=exc), source_id="hkex") from exc
    try:
        sheet = book.active
        sheet.reset_dimensions()  # the file declares a smaller range than it holds
        candidates, lots = [], {}
        rows = sheet.iter_rows(values_only=True)
        next(rows)
        updated = datetime.strptime(next(rows)[0].split()[-1], "%d/%m/%Y").date().isoformat()
        for values in rows:
            code, name, category, sub = (values + (None,) * 4)[:4]
            if not code or not str(code).strip().isdigit() or category not in _KEEP:
                continue
            asset, security = _SUB.get(sub) or _KEEP[category]
            currency = values[16] if len(values) > 16 and values[16] else "HKD"
            spread_table = _normalize_spread(values[15]) if len(values) > 15 else None
            if spread_table is None:
                spread_table = "05" if security in ("etf", "leveraged_etf") else "01"
            candidates.append({
                "type": "listing", "market": "HK", "code": f"{str(code).strip().zfill(5)}.HK",
                "name": str(name).strip() if name else None, "assetClass": asset, "securityType": security,
                "currency": _CURRENCY.get(str(currency).strip(), str(currency).strip()), "mic": "XHKG",
                "calendarId": "XHKG"})
            if values[4]:
                lots[candidates[-1]["code"]] = {"size": int(str(values[4]).replace(",", "")),
                                                "stampDuty": values[7] == "Y",
                                                "spreadTable": spread_table}
        return candidates, {"date": updated, "listings": lots}
    finally:
        book.close()


class HkexListings(Source):
    id = "hkex"
    descriptor = {"name": "HKEX list of securities", "sourceIds": ["hkex"], "kinds": ["listings"],
                  "assetClasses": ["equity", "fund"], "credentials": "none", "paid": False, "supports": ["catalog"]}

    async def describe(self, source_id: str) -> dict:
        return coverage([row({"markets": ["HK"]}, "listings")], concurrency=1, rpm=None)

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None):
        body = await self.egress.bytes(self.id, URL, timeout=90)
        listings, lots = await in_worker(parse, body)
        await in_worker(self.market.terms.board_lots.write, "HK", lots)
        return listings, None
