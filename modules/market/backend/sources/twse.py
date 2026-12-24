"""Keyless official Taiwan market data source (TWSE + TPEx catalog, MIS quotes, and reusable parsers).

Uses only fast official JSON endpoints (never ``isin.twse.com.tw`` or ``tpex_mainboard_daily_close_quotes``):
- TWSE OpenAPI ``t187ap03_L`` (listed companies: industry, listing date, exact issued shares)
- TWSE ``MI_INDEX?type=ALLBUT0999&response=json`` (TWSE stocks/ETFs/indices EOD & breadth)
- TPEx OpenAPI ``mopsfin_t187ap03_O`` (OTC companies: industry, listing date, exact issued shares)
- TPEx OpenAPI ``tpex_mainboard_quotes`` (OTC stocks/ETFs EOD; note official typo ``LatesAskPrice``)
- MIS ``getStockInfo.jsp`` (delayed/near-real-time quotes in batches of <=50, internally paced <=20 req/min)
- Official valuations (``BWIBBU_ALL``, ``tpex_mainboard_peratio_analysis``) & 3 institutional investors
  (``BFI82U``, ``tpex_3insti_summary``), exposed as reusable helpers for the TW board/screener layer.

TLS: TWSE and TPEx serve Taiwan TWCA certificate chains that fail Python's bundled OpenSSL store.
``TwseSource`` registers a per-source ``truststore`` SSL context factory on ``Egress`` scoped strictly
to ``twse``, keeping all other sources and ``sdk/talyx_sdk/network.py`` untouched.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import ssl
import sys
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from .. import calendars
from ..common import NS, MarketError
from ..routing import in_worker
from .base import Source, Target, coverage, row
from .quotes import make_quote
from .tw_industries import classify_tw_security, resolve_tw_industry

TWSE_COMPANIES_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TWSE_MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX_COMPANIES_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
TPEX_QUOTES_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"
TWSE_BWIBBU_URL = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TPEX_PERATIO_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"
TWSE_BFI82U_URL = "https://www.twse.com.tw/rwd/zh/fund/BFI82U"
TPEX_3INSTI_URL = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_summary"
MIS_QUOTE_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"

CALENDAR = "XTAI"
MIS_BATCH_SIZE = 50
MIS_MAX_RPM = 20
MIS_COALESCE_WINDOW = 0.06
MIS_CACHE_TTL = 4.5
MIS_HTTP_CONCURRENCY = 4
MIS_CACHE_MAX = 512

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_EMPTY_MARKERS = frozenset({"", "-", "--", "---", "----", "N/A", "NA", "NULL", "NONE", "NAN", "X", "除息", "除權"})


def twse_ssl_context() -> Any:
    """Per-source TLS context factory for ``twse`` (TWCA root/AIA chain).

    Uses ``truststore.SSLContext`` on Windows/macOS when ``SSL_CERT_FILE`` is not set,
    falling back to aiohttp's default TLS verification otherwise.
    """
    if os.environ.get("SSL_CERT_FILE") or sys.platform not in ("win32", "darwin"):
        return True
    import truststore

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def clean_text(raw: Any) -> str:
    if raw is None:
        return ""
    return _HTML_TAG_RE.sub("", str(raw)).strip()


def clean_num(raw: Any) -> float | None:
    text = clean_text(raw).replace(",", "")
    if not text or text.upper() in _EMPTY_MARKERS:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def clean_int(raw: Any) -> int | None:
    val = clean_num(raw)
    if val is None:
        return None
    return int(round(val))


def parse_roc_date(raw: Any) -> str | None:
    """Parse ROC (``1151224``, ``830905``, ``115/12/24``) or Gregorian (``20261224``, ``2026-12-24``) dates."""
    text = clean_text(raw)
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            return None
    parts = re.split(r"[/\-.\s]+", text)
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        if y < 1900:
            y += 1911
        try:
            return date(y, m, d).isoformat()
        except ValueError:
            return None
    digits = re.sub(r"\D", "", text)
    if len(digits) == 8:
        y, m, d = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
        if y < 1900:
            return None
    elif len(digits) == 7:
        y, m, d = int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7])
    elif len(digits) == 6:
        y, m, d = int(digits[:2]) + 1911, int(digits[2:4]), int(digits[4:6])
    else:
        return None
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def listed_from_ns(iso_date: str | None) -> str | None:
    """Convert an ISO listing date to non-negative XTAI local midnight nanoseconds (clamped to epoch 0)."""
    if not iso_date:
        return None
    try:
        parsed = date.fromisoformat(iso_date)
    except ValueError:
        return None
    if parsed.year < 1970:
        return "0"
    if parsed.year >= 1980:
        ns = int(calendars.local_midnight(CALENDAR, np.asarray([np.datetime64(iso_date, "D")]))[0])
    else:
        dt_utc = datetime(parsed.year, parsed.month, parsed.day, 0, 0, tzinfo=UTC) - timedelta(hours=8)
        ns = int(dt_utc.timestamp()) * NS
    return str(max(ns, 0))


def mis_channel_for(symbol: str) -> str | None:
    """Map canonical TW symbol (``2330.TW``, ``6488.TWO``, ``^TWII``, ``^TPEX``) to MIS ``ex_ch`` token."""
    upper = symbol.strip().upper()
    if upper == "^TWII":
        return "tse_t00.tw"
    if upper == "^TPEX":
        return "otc_o00.tw"
    if upper.endswith(".TW"):
        return f"tse_{upper[:-3]}.tw"
    if upper.endswith(".TWO"):
        return f"otc_{upper[:-4]}.tw"
    return None


def canonical_from_mis(item: dict[str, Any]) -> str | None:
    """Map an MIS ``msgArray`` item back to canonical TW symbol."""
    ex = str(item.get("ex") or "").strip().lower()
    code = str(item.get("c") or "").strip().upper()
    if not code:
        return None
    if code == "T00" and ex == "tse":
        return "^TWII"
    if code == "O00" and ex == "otc":
        return "^TPEX"
    if ex == "tse":
        return f"{code}.TW"
    if ex == "otc":
        return f"{code}.TWO"
    return None


def _first_book_price(raw: Any) -> float | None:
    text = clean_text(raw)
    if not text or text == "-":
        return None
    for part in text.split("_"):
        val = clean_num(part)
        if val is not None and val > 0:
            return val
    return None


def parse_mis_row(item: dict[str, Any]) -> dict[str, Any] | None:
    """Parse one MIS ``msgArray`` entry with deterministic ``z == '-'`` handling and lots->shares conversion."""
    symbol = canonical_from_mis(item)
    if symbol is None:
        return None
    is_index = symbol in ("^TWII", "^TPEX")
    trade_date = parse_roc_date(item.get("d"))
    prev_close = clean_num(item.get("y"))
    bid1 = _first_book_price(item.get("b"))
    ask1 = _first_book_price(item.get("a"))

    z_val = clean_num(item.get("z"))
    if z_val is not None and z_val > 0:
        last: float | None = z_val
    elif bid1 is not None and ask1 is None:
        # Limit-up locked: buyers only, ask side empty -> use best bid.
        last = bid1
    elif ask1 is not None and bid1 is None:
        # Limit-down locked: sellers only, bid side empty -> use best ask.
        last = ask1
    else:
        last = None

    open_p = clean_num(item.get("o"))
    high_p = clean_num(item.get("h"))
    low_p = clean_num(item.get("l"))
    vol_raw = clean_num(item.get("v"))
    if vol_raw is None:
        volume_shares: float | None = None
    elif is_index:
        volume_shares = vol_raw
    else:
        volume_shares = vol_raw * 1000.0

    change: Decimal | None = None
    change_pct: Decimal | None = None
    if last is not None and prev_close is not None and prev_close > 0:
        d_last = Decimal(str(last))
        d_prev = Decimal(str(prev_close))
        change = d_last - d_prev
        change_pct = (change / d_prev) * Decimal("100")

    tlong = clean_int(item.get("tlong"))
    as_of_ns = tlong * 1_000_000 if tlong and tlong > 0 else None

    return {
        "symbol": symbol,
        "name": clean_text(item.get("n")) or None,
        "date": trade_date,
        "last": last,
        "prevClose": prev_close,
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "bid": bid1,
        "ask": ask1,
        "volumeLots": vol_raw,
        "volume": volume_shares,
        "change": change,
        "changePercent": change_pct,
        "asOfNs": as_of_ns,
    }


def parse_twse_companies(payload: Any) -> dict[str, dict[str, Any]]:
    """Parse TWSE ``t187ap03_L`` (listed companies) keyed by bare code."""
    if not isinstance(payload, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        code = clean_text(item.get("公司代號")).upper()
        if not code:
            continue
        listed_iso = parse_roc_date(item.get("上市日期"))
        ind_code = clean_text(item.get("產業別"))
        out[code] = {
            "code": code,
            "symbol": f"{code}.TW",
            "name": clean_text(item.get("公司簡稱")) or clean_text(item.get("公司名稱")) or None,
            "industryCode": ind_code or None,
            "industry": resolve_tw_industry(ind_code),
            "listedDate": listed_iso,
            "listedFrom": listed_from_ns(listed_iso),
            "issuedShares": clean_int(item.get("已發行普通股數或TDR原股發行股數")),
        }
    return out


def parse_tpex_companies(payload: Any) -> dict[str, dict[str, Any]]:
    """Parse TPEx ``mopsfin_t187ap03_O`` (OTC companies) keyed by bare code."""
    if not isinstance(payload, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        code = clean_text(item.get("SecuritiesCompanyCode")).upper()
        if not code:
            continue
        listed_iso = parse_roc_date(item.get("DateOfListing"))
        ind_code = clean_text(item.get("SecuritiesIndustryCode"))
        out[code] = {
            "code": code,
            "symbol": f"{code}.TWO",
            "name": clean_text(item.get("CompanyAbbreviation")) or clean_text(item.get("CompanyName")) or None,
            "industryCode": ind_code or None,
            "industry": resolve_tw_industry(ind_code),
            "listedDate": listed_iso,
            "listedFrom": listed_from_ns(listed_iso),
            "issuedShares": clean_int(item.get("IssueShares")),
        }
    return out


def _find_mi_table(tables: list[dict[str, Any]], keywords: tuple[str, ...], fallback_idx: int) -> dict[str, Any] | None:
    for tbl in tables:
        if not isinstance(tbl, dict):
            continue
        title = clean_text(tbl.get("title"))
        if any(kw in title for kw in keywords):
            return tbl
    if 0 <= fallback_idx < len(tables) and isinstance(tables[fallback_idx], dict):
        return tables[fallback_idx]
    return None


def parse_mi_index(payload: Any) -> dict[str, Any]:
    """Parse TWSE ``MI_INDEX?type=ALLBUT0999&response=json`` into normalized EOD rows, indices, and totals."""
    if not isinstance(payload, dict):
        return {"date": None, "rows": [], "indices": {}, "marketTurnover": None}
    trade_date = parse_roc_date(payload.get("date"))
    tables = payload.get("tables")
    if not isinstance(tables, list):
        return {"date": trade_date, "rows": [], "indices": {}, "marketTurnover": None}

    indices: dict[str, dict[str, Any]] = {}
    t0 = _find_mi_table(tables, ("價格指數",), 0)
    if t0 and isinstance(t0.get("data"), list):
        for r in t0["data"]:
            if not isinstance(r, list) or len(r) < 5:
                continue
            label = clean_text(r[0])
            close_v = clean_num(r[1])
            sign = clean_text(r[2])
            diff = clean_num(r[3])
            pct = clean_num(r[4])
            if diff is not None and sign == "-":
                diff = -abs(diff)
            if pct is not None and sign == "-":
                pct = -abs(pct)
            if "發行量加權股價指數" in label:
                indices["^TWII"] = {
                    "symbol": "^TWII",
                    "name": label,
                    "close": close_v,
                    "change": diff,
                    "changePercent": pct,
                    "prevClose": (close_v - diff) if (close_v is not None and diff is not None) else None,
                }

    market_turnover: float | None = None
    t6 = _find_mi_table(tables, ("大盤統計資訊",), 6)
    if t6 and isinstance(t6.get("data"), list):
        for r in t6["data"]:
            if not isinstance(r, list) or len(r) < 2:
                continue
            if "總計" in clean_text(r[0]):
                market_turnover = clean_num(r[1])
                break

    rows: list[dict[str, Any]] = []
    t8 = _find_mi_table(tables, ("每日收盤行情",), 8)
    if t8 and isinstance(t8.get("data"), list):
        for r in t8["data"]:
            if not isinstance(r, list) or len(r) < 11:
                continue
            bare = clean_text(r[0]).upper()
            name = clean_text(r[1]) or None
            classified = classify_tw_security(bare, name)
            if classified is None:
                continue
            asset_class, security_type, currency = classified
            vol = clean_num(r[2])
            turnover = clean_num(r[4])
            open_p = clean_num(r[5])
            high_p = clean_num(r[6])
            low_p = clean_num(r[7])
            close_p = clean_num(r[8])
            sign = clean_text(r[9])
            diff = clean_num(r[10])
            if diff is not None and sign == "-":
                diff = -abs(diff)
            elif diff is not None and sign == "+":
                diff = abs(diff)
            prev_close = (close_p - diff) if (close_p is not None and diff is not None) else None
            pct = ((diff / prev_close) * 100.0) if (diff is not None and prev_close and prev_close > 0) else None
            bid = clean_num(r[11]) if len(r) > 11 else None
            ask = clean_num(r[13]) if len(r) > 13 else None
            pe = clean_num(r[15]) if len(r) > 15 else None
            rows.append({
                "code": bare,
                "symbol": f"{bare}.TW",
                "name": name,
                "assetClass": asset_class,
                "securityType": security_type,
                "currency": currency,
                "mic": "XTAI",
                "close": close_p,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "prevClose": prev_close,
                "change": diff,
                "changePercent": pct,
                "volume": vol,
                "turnover": turnover,
                "bid": bid,
                "ask": ask,
                "pe": pe,
            })

    if market_turnover is None and rows:
        market_turnover = sum(float(item["turnover"]) for item in rows if item["turnover"] is not None)

    return {"date": trade_date, "rows": rows, "indices": indices, "marketTurnover": market_turnover}


def parse_tpex_quotes(payload: Any) -> dict[str, Any]:
    """Parse TPEx ``tpex_mainboard_quotes`` (handling the official ``LatesAskPrice`` typo)."""
    if not isinstance(payload, list):
        return {"date": None, "rows": [], "marketTurnover": None}
    trade_date: str | None = None
    rows: list[dict[str, Any]] = []
    total_turnover = 0.0
    has_turnover = False
    for item in payload:
        if not isinstance(item, dict):
            continue
        if trade_date is None:
            trade_date = parse_roc_date(item.get("Date"))
        bare = clean_text(item.get("SecuritiesCompanyCode")).upper()
        name = clean_text(item.get("CompanyName")) or None
        classified = classify_tw_security(bare, name)
        if classified is None:
            continue
        asset_class, security_type, currency = classified
        close_p = clean_num(item.get("Close"))
        diff = clean_num(item.get("Change"))
        prev_close = (close_p - diff) if (close_p is not None and diff is not None) else None
        pct = ((diff / prev_close) * 100.0) if (diff is not None and prev_close and prev_close > 0) else None
        turnover = clean_num(item.get("TransactionAmount"))
        if turnover is not None:
            total_turnover += turnover
            has_turnover = True
        ask_raw = item.get("LatesAskPrice")
        if ask_raw is None:
            ask_raw = item.get("LatestAskPrice")
        rows.append({
            "code": bare,
            "symbol": f"{bare}.TWO",
            "name": name,
            "assetClass": asset_class,
            "securityType": security_type,
            "currency": currency,
            "mic": "ROCO",
            "close": close_p,
            "open": clean_num(item.get("Open")),
            "high": clean_num(item.get("High")),
            "low": clean_num(item.get("Low")),
            "prevClose": prev_close,
            "change": diff,
            "changePercent": pct,
            "volume": clean_num(item.get("TradingShares")),
            "turnover": turnover,
            "bid": clean_num(item.get("LatestBidPrice")),
            "ask": clean_num(ask_raw),
        })
    return {"date": trade_date, "rows": rows, "marketTurnover": total_turnover if has_turnover else None}


def parse_twse_valuation(payload: Any) -> tuple[str | None, dict[str, dict[str, float | None]]]:
    """Parse TWSE ``BWIBBU_ALL`` into ``(iso_date, {symbol: {pe, pb, dy}})``."""
    if not isinstance(payload, list):
        return None, {}
    as_of: str | None = None
    out: dict[str, dict[str, float | None]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        if as_of is None:
            as_of = parse_roc_date(item.get("Date"))
        code = clean_text(item.get("Code")).upper()
        if not code:
            continue
        out[f"{code}.TW"] = {
            "pe": clean_num(item.get("PEratio")),
            "pb": clean_num(item.get("PBratio")),
            "dy": clean_num(item.get("DividendYield")),
        }
    return as_of, out


def parse_tpex_valuation(payload: Any) -> tuple[str | None, dict[str, dict[str, float | None]]]:
    """Parse TPEx ``tpex_mainboard_peratio_analysis`` into ``(iso_date, {symbol: {pe, pb, dy}})``."""
    if not isinstance(payload, list):
        return None, {}
    as_of: str | None = None
    out: dict[str, dict[str, float | None]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        if as_of is None:
            as_of = parse_roc_date(item.get("Date"))
        code = clean_text(item.get("SecuritiesCompanyCode")).upper()
        if not code:
            continue
        out[f"{code}.TWO"] = {
            "pe": clean_num(item.get("PriceEarningRatio")),
            "pb": clean_num(item.get("PriceBookRatio")),
            "dy": clean_num(item.get("YieldRatio")),
        }
    return as_of, out


def parse_twse_institutional(payload: Any) -> dict[str, Any] | None:
    """Parse TWSE ``BFI82U`` (3 institutional investors daily net buy/sell in exact TWD)."""
    if not isinstance(payload, dict):
        return None
    as_of = parse_roc_date(payload.get("date"))
    rows = payload.get("data")
    if not as_of or not isinstance(rows, list):
        return None
    foreign = 0.0
    trust = 0.0
    dealer = 0.0
    matched = 0
    for r in rows:
        if not isinstance(r, list) or len(r) < 4:
            continue
        label = clean_text(r[0])
        net = clean_num(r[3])
        if net is None:
            continue
        if "外資" in label:
            foreign += net
            matched += 1
        elif "投信" in label:
            trust += net
            matched += 1
        elif "自營商" in label:
            dealer += net
            matched += 1
    if not matched:
        return None
    return {
        "date": as_of,
        "foreign": foreign,
        "trust": trust,
        "dealer": dealer,
        "total": foreign + trust + dealer,
    }


def parse_tpex_institutional(payload: Any) -> dict[str, Any] | None:
    """Parse TPEx ``tpex_3insti_summary`` (8-row per-investor list in exact TWD).

    Uses subtotal rows (``外資及陸資合計``, ``投信``, ``自營商合計``) with fallback to
    summing indented detail rows when a subtotal row is absent, skipping ``三大法人合計*``
    and never double-counting.
    """
    if not isinstance(payload, list) or not payload:
        return None

    as_of: str | None = None
    foreign_subtotal: float | None = None
    foreign_details: list[float] = []
    trust_subtotal: float | None = None
    trust_details: list[float] = []
    dealer_subtotal: float | None = None
    dealer_details: list[float] = []

    for item in payload:
        if not isinstance(item, dict):
            continue
        if as_of is None:
            as_of = parse_roc_date(item.get("Date") or item.get("date"))
        investor = clean_text(item.get("Investor") or item.get("investor"))
        if not investor:
            continue
        if "三大法人" in investor or investor.startswith("合計"):
            continue
        net = clean_num(item.get("Net") if "Net" in item else item.get("net"))
        if net is None:
            continue
        is_subtotal = "合計" in investor
        # Check "外資" before "自營商" because foreign detail rows contain "(不含自營商)" / "外資自營商".
        if "外資" in investor:
            if is_subtotal:
                foreign_subtotal = net
            else:
                foreign_details.append(net)
        elif "投信" in investor:
            if is_subtotal:
                trust_subtotal = net
            else:
                trust_details.append(net)
        elif "自營商" in investor:
            if is_subtotal:
                dealer_subtotal = net
            else:
                dealer_details.append(net)

    has_foreign = foreign_subtotal is not None or bool(foreign_details)
    has_trust = trust_subtotal is not None or bool(trust_details)
    has_dealer = dealer_subtotal is not None or bool(dealer_details)
    if not as_of or not (has_foreign or has_trust or has_dealer):
        return None

    foreign = foreign_subtotal if foreign_subtotal is not None else sum(foreign_details)
    trust = trust_subtotal if trust_subtotal is not None else sum(trust_details)
    dealer = dealer_subtotal if dealer_subtotal is not None else sum(dealer_details)
    return {
        "date": as_of,
        "foreign": foreign,
        "trust": trust,
        "dealer": dealer,
        "total": foreign + trust + dealer,
    }


def build_tw_catalog(
    twse_companies: dict[str, dict[str, Any]],
    mi_index: dict[str, Any],
    tpex_companies: dict[str, dict[str, Any]],
    tpex_quotes: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Merge official TWSE + TPEx company tables and EOD quote tables into Market catalog rows & company metadata."""
    listings: list[dict[str, Any]] = []
    meta_by_symbol: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()

    def _add_board(
        companies: dict[str, dict[str, Any]],
        quote_rows: list[dict[str, Any]],
        suffix: str,
        mic: str,
    ) -> None:
        quote_by_code = {r["code"]: r for r in quote_rows}
        all_codes = sorted(set(companies) | set(quote_by_code))
        for bare in all_codes:
            comp = companies.get(bare) or {}
            qrow = quote_by_code.get(bare) or {}
            name = qrow.get("name") or comp.get("name")
            classified = classify_tw_security(bare, name)
            if classified is None:
                continue
            asset_class, security_type, currency = classified
            symbol = f"{bare}{suffix}"
            if symbol in seen:
                continue
            seen.add(symbol)
            industry = comp.get("industry")
            listed_from = comp.get("listedFrom")
            entry: dict[str, Any] = {
                "type": "listing",
                "market": "TW",
                "code": symbol,
                "name": name,
                "assetClass": asset_class,
                "securityType": security_type,
                "currency": currency,
                "mic": mic,
                "calendarId": CALENDAR,
            }
            if listed_from is not None:
                entry["listedFrom"] = listed_from
            if industry:
                entry["industry"] = industry
            listings.append(entry)
            meta_by_symbol[symbol] = {
                "symbol": symbol,
                "name": name,
                "industry": industry,
                "listedDate": comp.get("listedDate"),
                "listedFrom": listed_from,
                "issuedShares": comp.get("issuedShares"),
                "assetClass": asset_class,
                "securityType": security_type,
                "currency": currency,
                "mic": mic,
            }

    _add_board(twse_companies, mi_index.get("rows") or [], ".TW", "XTAI")
    _add_board(tpex_companies, tpex_quotes.get("rows") or [], ".TWO", "ROCO")

    # Canonical TWSE and TPEx benchmark indices.
    listings.extend([
        {
            "type": "listing",
            "market": "TW",
            "code": "^TWII",
            "name": "TAIEX",
            "assetClass": "index",
            "securityType": "index",
            "currency": "TWD",
            "mic": "XTAI",
            "calendarId": CALENDAR,
        },
        {
            "type": "listing",
            "market": "TW",
            "code": "^TPEX",
            "name": "TPEx Index",
            "assetClass": "index",
            "securityType": "index",
            "currency": "TWD",
            "mic": "ROCO",
            "calendarId": CALENDAR,
        },
    ])
    return listings, meta_by_symbol


class TwseSource(Source):
    """Keyless official TWSE / TPEx listing directory and MIS quote source."""

    id = "twse"
    descriptor = {
        "name": "TWSE / TPEx",
        "sourceIds": ["twse"],
        "kinds": ["listings", "quotes"],
        "assetClasses": ["equity", "fund", "index"],
        "credentials": "none",
        "paid": False,
        "supports": ["catalog", "quotes"],
    }

    def __init__(self, market):
        super().__init__(market)
        self.egress.set_source_ssl(self.id, twse_ssl_context)
        self._mis_lock = asyncio.Lock()
        self._mis_http_sem = asyncio.Semaphore(MIS_HTTP_CONCURRENCY)
        self._mis_sent: list[float] = []
        self._mis_inflight: dict[tuple[str, ...], asyncio.Task[dict[str, dict[str, Any]]]] = {}
        self._mis_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._mis_coalesce_window: float = MIS_COALESCE_WINDOW
        self._mis_cache_ttl: float = MIS_CACHE_TTL
        self._coalesce_channels: list[str] = []
        self._coalesce_future: asyncio.Future[dict[str, dict[str, Any]]] | None = None
        self._coalesce_timer: asyncio.TimerHandle | None = None
        self._mis_bg_tasks: set[asyncio.Task[Any]] = set()
        self._company_meta: dict[str, dict[str, Any]] = {}

    async def describe(self, source_id: str) -> dict:
        return coverage([
            row({"markets": ["TW"]}, "listings"),
            row({"markets": ["TW"], "assetClasses": ["equity", "fund", "index"]}, "quotes", live="delayed"),
        ], concurrency=MIS_BATCH_SIZE, rpm=None)

    async def close(self) -> None:
        timer = self._coalesce_timer
        self._coalesce_timer = None
        if timer is not None:
            timer.cancel()
        fut = self._coalesce_future
        self._coalesce_future = None
        self._coalesce_channels = []
        if fut is not None and not fut.done():
            fut.cancel()
        tasks = list(self._mis_bg_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._mis_inflight.clear()
        self._mis_cache.clear()
        await super().close()

    def company_meta(self) -> dict[str, dict[str, Any]]:
        """Cached per-symbol metadata (``issuedShares``, ``industry``, ``listedDate``) from last catalog/company fetch."""
        return dict(self._company_meta)

    # ── reusable official fetchers (shared with board/screener in Wave 2A) ──

    async def fetch_twse_companies(self) -> dict[str, dict[str, Any]]:
        payload = await self.egress.json(self.id, TWSE_COMPANIES_URL, timeout=30)
        return await in_worker(parse_twse_companies, payload)

    async def fetch_tpex_companies(self) -> dict[str, dict[str, Any]]:
        payload = await self.egress.json(self.id, TPEX_COMPANIES_URL, timeout=30)
        return await in_worker(parse_tpex_companies, payload)

    async def fetch_mi_index(self) -> dict[str, Any]:
        payload = await self.egress.json(
            self.id,
            TWSE_MI_INDEX_URL,
            params={"type": "ALLBUT0999", "response": "json"},
            timeout=30,
        )
        return await in_worker(parse_mi_index, payload)

    async def fetch_tpex_quotes(self) -> dict[str, Any]:
        payload = await self.egress.json(self.id, TPEX_QUOTES_URL, timeout=30)
        return await in_worker(parse_tpex_quotes, payload)

    async def fetch_twse_valuation(self) -> tuple[str | None, dict[str, dict[str, float | None]]]:
        payload = await self.egress.json(self.id, TWSE_BWIBBU_URL, timeout=30)
        return await in_worker(parse_twse_valuation, payload)

    async def fetch_tpex_valuation(self) -> tuple[str | None, dict[str, dict[str, float | None]]]:
        payload = await self.egress.json(self.id, TPEX_PERATIO_URL, timeout=30)
        return await in_worker(parse_tpex_valuation, payload)

    async def fetch_twse_institutional(self) -> dict[str, Any] | None:
        payload = await self.egress.json(
            self.id,
            TWSE_BFI82U_URL,
            params={"response": "json"},
            timeout=20,
        )
        return await in_worker(parse_twse_institutional, payload)

    async def fetch_tpex_institutional(self) -> dict[str, Any] | None:
        payload = await self.egress.json(self.id, TPEX_3INSTI_URL, timeout=20)
        return await in_worker(parse_tpex_institutional, payload)

    # ── polite MIS pacing (<= 20 req/min) & 50-symbol batching ──────────────

    async def _pace_mis(self) -> None:
        while True:
            async with self._mis_lock:
                now = time.monotonic()
                self._mis_sent = [ts for ts in self._mis_sent if now - ts < 60.0]
                if len(self._mis_sent) < MIS_MAX_RPM:
                    self._mis_sent.append(now)
                    return
                wait = max(0.05, 60.0 - (now - self._mis_sent[0]))
            await asyncio.sleep(wait)

    async def _fetch_mis_batch_raw(self, channels: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        async with self._mis_http_sem:
            await self._pace_mis()
            payload = await self.egress.json(
                self.id,
                MIS_QUOTE_URL,
                params={"ex_ch": "|".join(channels), "json": "1", "delay": "0"},
                timeout=15,
            )
        if not isinstance(payload, dict):
            raise MarketError(
                "source_unavailable",
                t("{Source} sent data TALYX can't read", Source="TWSE / TPEx"),
                source_id=self.id,
                details={"reason": "unreadable_json"},
            )
        out: dict[str, dict[str, Any]] = {}
        now = time.monotonic()
        for item in payload.get("msgArray") or ():
            if not isinstance(item, dict):
                continue
            parsed = parse_mis_row(item)
            if parsed is not None:
                out[parsed["symbol"]] = parsed
                self._mis_cache[parsed["symbol"]] = (now, parsed)
        if len(self._mis_cache) > MIS_CACHE_MAX:
            cutoff = now - self._mis_cache_ttl
            expired = [sym for sym, (ts, _row) in self._mis_cache.items() if ts < cutoff]
            for sym in expired:
                self._mis_cache.pop(sym, None)
        return out

    async def _fetch_mis_batch(self, channels: list[str]) -> dict[str, dict[str, Any]]:
        key = tuple(dict.fromkeys(channels))
        task = self._mis_inflight.get(key)
        if task is None or task.done():
            task = asyncio.create_task(self._fetch_mis_batch_raw(key))
            self._mis_inflight[key] = task
            self._mis_bg_tasks.add(task)

            def _cleanup(done_task: asyncio.Task[dict[str, dict[str, Any]]], k: tuple[str, ...] = key) -> None:
                self._mis_bg_tasks.discard(done_task)
                if self._mis_inflight.get(k) is done_task:
                    self._mis_inflight.pop(k, None)
                if not done_task.cancelled():
                    done_task.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    def _flush_coalesced(self) -> None:
        timer = self._coalesce_timer
        self._coalesce_timer = None
        if timer is not None:
            timer.cancel()
        fut = self._coalesce_future
        channels = self._coalesce_channels
        self._coalesce_future = None
        self._coalesce_channels = []
        if fut is None or fut.done():
            return
        if not channels:
            fut.set_result({})
            return
        task = asyncio.create_task(self._run_coalesced_batch(channels, fut))
        self._mis_bg_tasks.add(task)
        task.add_done_callback(self._mis_bg_tasks.discard)

    async def _run_coalesced_batch(
        self,
        channels: list[str],
        fut: asyncio.Future[dict[str, dict[str, Any]]],
    ) -> None:
        try:
            res = await self._fetch_mis_batch(channels)
        except asyncio.CancelledError:
            if not fut.done():
                fut.cancel()
            raise
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
            if not fut.done():
                fut.set_exception(exc)
        else:
            if not fut.done():
                fut.set_result(res)

    async def _coalesce_mis_channels(self, channels: list[str]) -> dict[str, dict[str, Any]]:
        """Pack concurrent small MIS channel requests into <=50-channel upstream calls over a short window."""
        loop = asyncio.get_running_loop()
        futs: list[asyncio.Future[dict[str, dict[str, Any]]]] = []
        remaining = list(dict.fromkeys(channels))
        while remaining:
            if self._coalesce_future is None or self._coalesce_future.done():
                fut: asyncio.Future[dict[str, dict[str, Any]]] = loop.create_future()
                fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                self._coalesce_future = fut
                self._coalesce_channels = []
                self._coalesce_timer = loop.call_later(self._mis_coalesce_window, self._flush_coalesced)
            existing_set = set(self._coalesce_channels)
            already = [ch for ch in remaining if ch in existing_set]
            needed = [ch for ch in remaining if ch not in existing_set]
            space = MIS_BATCH_SIZE - len(self._coalesce_channels)
            if already or space > 0:
                take = needed[:space]
                self._coalesce_channels.extend(take)
                futs.append(self._coalesce_future)
                remaining = needed[space:]
                if len(self._coalesce_channels) >= MIS_BATCH_SIZE:
                    self._flush_coalesced()
            else:
                self._flush_coalesced()
        parts = await asyncio.gather(*(asyncio.shield(f) for f in futs))
        merged: dict[str, dict[str, Any]] = {}
        for part in parts:
            merged.update(part)
        return merged

    async def fetch_mis_quotes(self, symbols: list[str], *, use_cache: bool = True) -> dict[str, dict[str, Any]]:
        """Fetch MIS quotes for up to N canonical TW symbols using a short-TTL cache and coalescing micro-batcher."""
        requested_syms: set[str] = set()
        merged: dict[str, dict[str, Any]] = {}
        missing_channels: list[str] = []
        seen_channels: set[str] = set()
        now = time.monotonic()

        for raw_sym in symbols:
            sym = raw_sym.strip().upper()
            ch = mis_channel_for(sym)
            if not ch:
                continue
            requested_syms.add(sym)
            if use_cache:
                cached = self._mis_cache.get(sym)
                if cached is not None and (now - cached[0]) < self._mis_cache_ttl:
                    merged[sym] = cached[1]
                    continue
            if ch not in seen_channels:
                seen_channels.add(ch)
                missing_channels.append(ch)

        if not missing_channels:
            return merged

        coros: list[Any] = []
        if not use_cache:
            for i in range(0, len(missing_channels), MIS_BATCH_SIZE):
                coros.append(self._fetch_mis_batch(missing_channels[i:i + MIS_BATCH_SIZE]))
        else:
            full_end = (len(missing_channels) // MIS_BATCH_SIZE) * MIS_BATCH_SIZE
            for i in range(0, full_end, MIS_BATCH_SIZE):
                coros.append(self._fetch_mis_batch(missing_channels[i:i + MIS_BATCH_SIZE]))
            tail = missing_channels[full_end:]
            if tail:
                coros.append(self._coalesce_mis_channels(tail))

        results = await asyncio.gather(*coros)
        for part in results:
            for sym, row_data in part.items():
                if sym in requested_syms:
                    merged[sym] = row_data
        return merged

    # ── Source interface ────────────────────────────────────────────────────

    async def probe(self, source_id: str) -> dict[str, Any]:
        """Sub-second reachability check via a single MIS quote for 2330.TW."""
        rows = await self.fetch_mis_quotes(["2330.TW"], use_cache=False)
        if "2330.TW" not in rows:
            raise MarketError(
                "source_unavailable",
                t("TWSE / TPEx MIS returned no quote for 2330.TW"),
                source_id=self.id,
            )
        return rows["2330.TW"]

    async def catalog(
        self,
        source_id: str,
        scope: dict,
        environment: str,
        cursor: str | None,
    ) -> tuple[list[dict], str | None]:
        twse_comp, mi_idx, tpex_comp, tpex_q = await asyncio.gather(
            self.fetch_twse_companies(),
            self.fetch_mi_index(),
            self.fetch_tpex_companies(),
            self.fetch_tpex_quotes(),
        )
        listings, meta = await in_worker(build_tw_catalog, twse_comp, mi_idx, tpex_comp, tpex_q)
        self._company_meta = meta
        return listings, None

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        sym_by_id: dict[str, str] = {}
        symbols: list[str] = []
        for target in targets:
            iid = target.instrument["instrumentId"]
            sym = target.code_at().upper()
            sym_by_id[iid] = sym
            symbols.append(sym)
        rows = await self.fetch_mis_quotes(symbols)
        out: dict[str, dict] = {}
        for target in targets:
            iid = target.instrument["instrumentId"]
            sym = sym_by_id[iid]
            parsed = rows.get(sym)
            if parsed is None:
                out[iid] = {
                    "problem": MarketError(
                        "not_found",
                        t("TWSE / TPEx has no quote for {symbol}", symbol=sym),
                        source_id=self.id,
                    ).problem()
                }
                continue
            out[iid] = {
                "quote": make_quote(
                    price=parsed["last"],
                    last=parsed["last"],
                    bid=parsed["bid"],
                    ask=parsed["ask"],
                    change=parsed["change"],
                    change_percent=parsed["changePercent"],
                    basis="previous_session_close" if parsed["change"] is not None else None,
                    as_of=parsed["asOfNs"],
                    delayed=True,
                )
            }
        return out
