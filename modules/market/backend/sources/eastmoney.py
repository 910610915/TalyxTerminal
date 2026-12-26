"""Eastmoney A-share research data: Dragon Tiger List (LHB), Margin Trading, F10 Financials/Shares, and BSE listings.

Rate-limit & timeout invariants:
- ``datacenter-web.eastmoney.com`` is strictly paced to **1 request/second with zero burst**
  (exceeding triggers a ~20-hour IP ban).
- Margin trading (``RPTA_WEB_RZRQ_GGMX``) scans a ~7M-row table and takes 8–9s per query:
  always uses timeout >= 15s (20s default) and pushes code/date filters to the server.
- Dragon Tiger List (``RPT_DAILYBILLBOARD_DETAILSNEW``) uses composite key
  ``(date, code, explanation, tradeId)`` so multiple listing reasons on one day never collide,
  exact to 0.01 CNY, with ``knownAt = T+1 08:00 CST``.
- Margin rows are exact to 1 CNY / 1 share, with ``knownAt = T+1 15:00 CST``.
- BSE listings come from Eastmoney's exchange-filtered stock screener.
- F10 4-industry full financial statements (``RPT_F10_FINANCE_{G,B,I,S}{INCOME,BALANCE,CASHFLOW}``)
  route by industry classification (caching resolved prefix ``f10IndustryTable`` to avoid repeat
  probing), filter pre-IPO rows (``periodEnd < listedFrom``), clamp ``NOTICE_DATE`` against China
  statutory filing deadlines (``pointInTime=False, filingDateMode="statutory_lag"``), and extract
  par-value-guarded ``SHARE_CAPITAL`` into Eastmoney's isolated ``shares`` document.
- BSE listing fallback follows ``push2.eastmoney.com`` -> ``push2delay.eastmoney.com`` 302 redirects.
"""

from __future__ import annotations

import asyncio
import re
import math
import time
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import t

from .. import calendars
from ..common import NS, MarketError
from ..financials_norm import (
    DerivedPoint,
    ResearchPayload,
    YtdPoint,
    combine_same_period,
    compute_yoy_series,
    derive_ytd_series,
    format_metric_value,
    local_day_end_ns,
    local_day_start_ns,
    overlay_fallback,
    parse_date,
)
from .base import Source, Target, coverage, row
from .fundamentals_common import (
    DeferredSharesWriter,
    compute_standard_ratios,
    derive_safe_direct_eps,
    direct_ytd_fallback_keys,
    listed_date_in_tz,
    local_splits,
    pack_financials_payload,
    parse_float,
    validate_par_value_shares,
)

DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
STOCK_SELECTION_URL = "https://datacenter.eastmoney.com/stock/selection/api/data/get"
SH_TZ = "Asia/Shanghai"
_SHANGHAI = ZoneInfo(SH_TZ)
_CENT = Decimal("0.01")
_ONE = Decimal("1")
_F10_PREFIXES: tuple[str, ...] = ("G", "B", "I", "S")
_QUARTER_BY_MONTH = {3: 1, 6: 2, 9: 3, 12: 4}
_F10_META_COLS = frozenset({
    "SECUCODE",
    "SECURITY_CODE",
    "SECURITY_NAME_ABBR",
    "ORG_CODE",
    "ORG_TYPE",
    "REPORT_DATE",
    "REPORT_TYPE",
    "REPORT_DATE_NAME",
    "SECURITY_TYPE_CODE",
    "NOTICE_DATE",
    "UPDATE_DATE",
    "CURRENCY",
    "OPINION_TYPE",
    "OSOPINION_TYPE",
    "LISTING_STATE",
})
_EM_SHARE_COLS = frozenset({"SHARE_CAPITAL", "TOTAL_SHARES", "FREE_SHARES"})
_EM_PER_SHARE_COLS = frozenset({"BASIC_EPS", "DILUTED_EPS", "EPSJB", "EPSKCJB", "EPSXS", "BPS", "MGJYXJJE"})
_EM_RATIO_COLS = frozenset({
    "ROE",
    "ROA",
    "ROEJQ",
    "ROEKCJQ",
    "ZZCJLL",
    "XSMLL",
    "XSJLL",
    "GROSS_PROFIT_RATIO",
    "NET_PROFIT_RATIO",
    "DEBT_ASSET_RATIO",
    "CURRENT_RATIO",
    "QUICK_RATIO",
})


def _eastmoney_raw_unit(col: str) -> tuple[str, str | None]:
    col_u = col.upper()
    if col_u in _EM_SHARE_COLS or col_u.endswith("_SHARES"):
        return "shares", None
    if col_u in _EM_PER_SHARE_COLS or col_u.endswith(("_EPS", "_BPS", "_PS")):
        return "CNY/shares", None
    if col_u in _EM_RATIO_COLS or col_u.endswith(("_YOY", "_QOQ", "_RATIO", "_RATE", "_PCT", "_MARGIN", "_ROE", "_ROA")):
        return "ratio", None
    if col_u.endswith("_DAYS"):
        return "days", None
    return "CNY", "CNY"


def _cst_known_at(trade_day: str, hour: int) -> str:
    """Return epoch nanoseconds (string) for ``T+1 <hour>:00:00 Asia/Shanghai``."""
    d = date.fromisoformat(trade_day[:10]) + timedelta(days=1)
    dt = datetime(d.year, d.month, d.day, hour, 0, 0, tzinfo=_SHANGHAI)
    return str(int(dt.astimezone(UTC).timestamp()) * NS)


def _day_ns(trade_day: str) -> str:
    import numpy as np

    return str(int(calendars.local_midnight("XSHG", np.asarray([np.datetime64(trade_day[:10], "D")]))[0]))


def _safe_dec(value: Any, default: Decimal | None = None) -> Decimal | None:
    if value is None:
        return default
    raw = str(value).strip()
    if not raw or raw in ("-", "--", "N/A", "null", "None", "NaN", "nan"):
        return default
    try:
        dec = Decimal(raw)
    except (InvalidOperation, ValueError, TypeError):
        return default
    return dec if dec.is_finite() else default


def _quant(value: Any, step: Decimal) -> str | None:
    dec = _safe_dec(value, None)
    if dec is None:
        return None
    return str(dec.quantize(step, rounding=ROUND_HALF_UP))


def summarize_lhb_seats(market: str, buy_seats: list[dict[str, Any]], sell_seats: list[dict[str, Any]]
                        ) -> dict[str, str]:
    """Summarize LHB top-5 seats exact to 0.01 CNY.

    - Shenzhen (``SZ``): deduplicates seats appearing on both buy-5 and sell-5 (buy5 ∪ sell5)
      by seat name/code so each seat's buy and sell amounts are summed once.
    - Shanghai (``SH``): sums top-5 buy seats and top-5 sell seats independently (single-sided).
    """
    zero = Decimal("0")
    if market.upper() == "SZ":
        seen: dict[str, tuple[Decimal, Decimal]] = {}
        for item in (*buy_seats, *sell_seats):
            key = str(item.get("seatId") or item.get("OPERATEDEPT_CODE") or item.get("OPERATEDEPT_NAME") or item.get("seat") or "")
            buy = _safe_dec(item.get("buy") if item.get("buy") is not None else item.get("BUY"), zero) or zero
            sell = _safe_dec(item.get("sell") if item.get("sell") is not None else item.get("SELL"), zero) or zero
            if key not in seen:
                seen[key] = (buy, sell)
            else:
                prev_b, prev_s = seen[key]
                seen[key] = (max(prev_b, buy), max(prev_s, sell))
        total_buy = sum((b for b, _ in seen.values()), zero)
        total_sell = sum((s for _, s in seen.values()), zero)
    else:
        total_buy = sum(
            (_safe_dec(item.get("buy") if item.get("buy") is not None else item.get("BUY"), zero) or zero
             for item in buy_seats[:5]),
            zero,
        )
        total_sell = sum(
            (_safe_dec(item.get("sell") if item.get("sell") is not None else item.get("SELL"), zero) or zero
             for item in sell_seats[:5]),
            zero,
        )
    net = total_buy - total_sell
    return {
        "buyAmount": str(total_buy.quantize(_CENT, rounding=ROUND_HALF_UP)),
        "sellAmount": str(total_sell.quantize(_CENT, rounding=ROUND_HALF_UP)),
        "netAmount": str(net.quantize(_CENT, rounding=ROUND_HALF_UP)),
    }


def parse_dragon_tiger(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney ``RPT_DAILYBILLBOARD_DETAILSNEW`` JSON payload with composite deduplication."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = (result or {}).get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    seen: set[tuple[str, str, str, str]] = set()
    rows: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_date = str(item.get("TRADE_DATE") or "")[:10]
        secucode = str(item.get("SECUCODE") or "").strip().upper()
        if not secucode and item.get("SECURITY_CODE"):
            mkt = str(item.get("MARKET") or "").strip().upper()
            secucode = f"{item['SECURITY_CODE']}.{mkt}" if mkt else str(item["SECURITY_CODE"])
        explanation = str(item.get("EXPLANATION") or "").strip()
        trade_id = str(item.get("TRADE_ID") or "").strip()
        if len(raw_date) != 10 or not secucode:
            continue
        key = (raw_date, secucode, explanation, trade_id)
        if key in seen:
            continue
        seen.add(key)
        buy_amt = item.get("BILLBOARD_BUY_AMT") if item.get("BILLBOARD_BUY_AMT") is not None else item.get("SUM_BUY_AMT")
        sell_amt = item.get("BILLBOARD_SELL_AMT") if item.get("BILLBOARD_SELL_AMT") is not None else item.get("SUM_SELL_AMT")
        net_amt = item.get("BILLBOARD_NET_AMT") if item.get("BILLBOARD_NET_AMT") is not None else item.get("NET_BS_AMT")
        deal_amt = item.get("BILLBOARD_DEAL_AMT")
        rows.append({
            "date": _day_ns(raw_date),
            "code": secucode,
            "tradeId": trade_id or None,
            "reason": explanation,
            "buyAmount": _quant(buy_amt, _CENT),
            "sellAmount": _quant(sell_amt, _CENT),
            "netAmount": _quant(net_amt, _CENT),
            "dealAmount": _quant(deal_amt, _CENT),
            "close": _quant(item.get("CLOSE_PRICE"), _CENT),
            "changePct": _quant(item.get("CHANGE_RATE"), _CENT),
            "turnoverRate": _quant(item.get("TURNOVERRATE"), _CENT),
            "knownAt": _cst_known_at(raw_date, 8),
        })
    return rows


def parse_margin(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney ``RPTA_WEB_RZRQ_GGMX`` JSON payload exact to 1 CNY / 1 share."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = (result or {}).get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    seen: set[tuple[str, str]] = set()
    rows: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_date = str(item.get("DATE") or "")[:10]
        secucode = str(item.get("SECUCODE") or "").strip().upper()
        if not secucode and item.get("SCODE"):
            secucode = str(item["SCODE"]).strip()
        if len(raw_date) != 10 or not secucode:
            continue
        key = (raw_date, secucode)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "date": _day_ns(raw_date),
            "code": secucode,
            "financingBalance": _quant(item.get("RZYE"), _ONE),
            "financingBuy": _quant(item.get("RZMRE"), _ONE),
            "financingRepay": _quant(item.get("RZCHE"), _ONE),
            "financingNetBuy": _quant(item.get("RZJME"), _ONE),
            "lendingVolume": _quant(item.get("RQYL"), _ONE),
            "lendingBalance": _quant(item.get("RQYE"), _ONE),
            "lendingSell": _quant(item.get("RQMCL"), _ONE),
            "lendingRepay": _quant(item.get("RQCHL"), _ONE),
            "lendingNetSell": _quant(item.get("RQJMG"), _ONE),
            "totalBalance": _quant(item.get("RZRQYE"), _ONE),
            "knownAt": _cst_known_at(raw_date, 15),
        })
    return rows


def parse_bse_listings(payload: Any, page: int) -> tuple[list[dict[str, Any]], bool]:
    error = MarketError("source_unavailable", t("{Source} sent data TALYX can't read", Source="Eastmoney"),
                        source_id="eastmoney")
    result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
    if not isinstance(result, dict) or result.get("currentpage") != page or not isinstance(result.get("nextpage"), bool):
        raise error
    items = result.get("data")
    if not isinstance(items, list) or not items:
        raise error
    out = []
    for item in items:
        code = item.get("SECUCODE") if isinstance(item, dict) else None
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.BJ", code):
            raise error
        name = item.get("SECURITY_NAME_ABBR")
        if not isinstance(name, str) or not name.strip():
            raise error
        out.append({
            "type": "listing",
            "market": "CN",
            "code": code,
            "name": name.strip(),
            "assetClass": "equity",
            "securityType": "common_stock",
            "currency": "CNY",
            "mic": "XBSE",
            "calendarId": "XSHG",
        })
    return out, result["nextpage"]


class EastmoneySource(Source):
    """Eastmoney A-share Dragon Tiger List, Margin Trading, F10 Financials/Shares, and BSE listings."""

    id = "eastmoney"
    catalog_family = "bse_listings"
    research_requests_per_instrument: dict[str, int] = {"financials": 3, "shares": 2}
    research_seconds_per_instrument: dict[str, float] = {"financials": 3.0, "shares": 2.0}
    research_pit_flags: dict[str, tuple[bool, bool]] = {"financials": (False, True), "shares": (False, True)}
    descriptor = {
        "name": "Eastmoney",
        "sourceIds": ["eastmoney"],
        "kinds": ["listings", "dragon_tiger", "margin", "financials", "shares"],
        "assetClasses": ["equity"],
        "credentials": "none",
        "paid": False,
        "supports": ["catalog", "research"],
    }

    datacenter_url = DATACENTER_URL
    bse_list_url = STOCK_SELECTION_URL
    datacenter_interval_seconds = 1.0  # strict 1 req/s, zero burst
    margin_timeout_seconds = 20.0      # >= 15s for 7M-row RPTA_WEB_RZRQ_GGMX

    def __init__(self, market):
        super().__init__(market)
        self._dc_lock = asyncio.Lock()
        self._last_dc_at = 0.0
        self._shares_writer = DeferredSharesWriter(market, "eastmoney")

    async def describe(self, source_id: str) -> dict:
        cn_eq = {"markets": ["CN"], "assetClasses": ["equity"]}
        fin_pit, fin_stat = self.research_pit_flags["financials"]
        sh_pit, sh_stat = self.research_pit_flags["shares"]
        return coverage([
            row(cn_eq, "listings"),
            row(cn_eq, "dragon_tiger", point_in_time=True),
            row(cn_eq, "margin", point_in_time=True),
            row(cn_eq, "financials", point_in_time=fin_pit, statutory_lag=fin_stat, completeness="full"),
            row(cn_eq, "shares", point_in_time=sh_pit, statutory_lag=sh_stat, completeness="full"),
        ], concurrency=1, rpm=60)

    async def _dc_json(self, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """Strictly serialized 1 req/s no-burst request to ``datacenter-web.eastmoney.com``."""
        async with self._dc_lock:
            now_mono = time.monotonic()
            wait = self.datacenter_interval_seconds - (now_mono - self._last_dc_at)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_dc_at = time.monotonic()
            return await self.egress.json(self.id, self.datacenter_url, params=params, timeout=timeout)

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None
                      ) -> tuple[list[dict], str | None]:
        page = 1
        listings = []
        seen: set[str] = set()
        while True:
            params = {
                "type": "RPTA_APP_STOCKSELECT", "sty": "SECUCODE,SECURITY_NAME_ABBR",
                "source": "SELECT_SECURITIES", "client": "WEB", "filter": '(MARKET="北京证券交易所")',
                "st": "SECURITY_CODE", "sr": "1", "p": str(page), "ps": "500",
            }
            payload = await self.egress.json(self.id, self.bse_list_url, params=params, timeout=20)
            rows, more = parse_bse_listings(payload, page)
            for item in rows:
                if item["code"] in seen:
                    raise MarketError("source_unavailable", t("{Source} sent data TALYX can't read", Source="Eastmoney"),
                                      source_id=self.id)
                seen.add(item["code"])
            listings.extend(rows)
            if not more:
                return listings, None
            page += 1

    async def _dc_pages(self, base_params: dict[str, Any], *, timeout: float, max_pages: int = 100) -> list[dict[str, Any]]:
        """Fetch every page of a datacenter-web report using ``result.pages``."""
        all_items: list[dict[str, Any]] = []
        page = 1
        while page <= max_pages:
            payload = await self._dc_json({**base_params, "pageNumber": str(page)}, timeout=timeout)
            result = payload.get("result") if isinstance(payload, dict) else None
            data = (result or {}).get("data") if isinstance(result, dict) else None
            if not isinstance(data, list) or not data:
                break
            all_items.extend(data)
            total_pages = int((result or {}).get("pages") or 1)
            if page >= total_pages:
                break
            page += 1
        return all_items

    def _cached_f10_prefix(self, instrument_id: str) -> str | None:
        for r_kind in ("financials", "shares"):
            doc = self.market.research.stored(instrument_id, r_kind, source="eastmoney")
            cached = (doc or {}).get("f10IndustryTable")
            if cached in _F10_PREFIXES:
                return str(cached)
        return None

    def _guess_f10_prefix(self, target: Target) -> str:
        instrument_id = target.instrument["instrumentId"]
        cls_doc = self.market.research.stored(instrument_id, "classification")
        for item in reversed((cls_doc or {}).get("rows") or ()):
            prefix = route_f10_prefix(item.get("name"), item.get("code"))
            if prefix != "G":
                return prefix
        return route_f10_prefix(target.instrument.get("name"), None)

    async def _fetch_f10_table(self, secucode: str, prefix: str, table: str) -> list[dict[str, Any]]:
        return await self._dc_pages(
            {
                "reportName": f"RPT_F10_FINANCE_{prefix}{table}",
                "columns": "ALL",
                "pageSize": "500",
                "sortColumns": "REPORT_DATE",
                "sortTypes": "-1",
                "filter": f'(SECUCODE="{secucode}")',
            },
            timeout=15.0,
        )

    async def _resolve_f10_first_table(
        self,
        target: Target,
        secucode: str,
        first_table: str,
    ) -> tuple[str, list[dict[str, Any]]]:
        instrument_id = target.instrument["instrumentId"]
        cached = self._cached_f10_prefix(instrument_id)
        initial = cached if cached is not None else self._guess_f10_prefix(target)
        tried = {initial}
        items = await self._fetch_f10_table(secucode, initial, first_table)
        if items:
            org_prefix = prefix_from_org_type(items)
            if org_prefix is not None and org_prefix not in tried:
                tried.add(org_prefix)
                refetched = await self._fetch_f10_table(secucode, org_prefix, first_table)
                if refetched:
                    return org_prefix, refetched
            return initial, items
        for cand in _F10_PREFIXES:
            if cand in tried:
                continue
            tried.add(cand)
            probed = await self._fetch_f10_table(secucode, cand, first_table)
            if probed:
                org_prefix = prefix_from_org_type(probed)
                if org_prefix is not None and org_prefix not in tried:
                    tried.add(org_prefix)
                    refetched = await self._fetch_f10_table(secucode, org_prefix, first_table)
                    if refetched:
                        return org_prefix, refetched
                return cand, probed
        return initial, []

    async def research(self, source_id: str, target: Target, kind: str) -> list[dict] | ResearchPayload:
        code = target.code_at().upper()
        number = code.split(".", 1)[0]
        if kind == "dragon_tiger":
            items = await self._dc_pages(
                {
                    "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
                    "columns": "ALL",
                    "pageSize": "500",
                    "sortColumns": "TRADE_DATE",
                    "sortTypes": "-1",
                    "filter": f'(SECURITY_CODE="{number}")',
                },
                timeout=15.0,
            )
            return parse_dragon_tiger({"result": {"data": items}})
        if kind == "margin":
            items = await self._dc_pages(
                {
                    "reportName": "RPTA_WEB_RZRQ_GGMX",
                    "columns": "ALL",
                    "pageSize": "500",
                    "sortColumns": "DATE",
                    "sortTypes": "-1",
                    "filter": f'(SCODE="{number}")',
                },
                timeout=self.margin_timeout_seconds,
            )
            return parse_margin({"result": {"data": items}})
        if kind == "financials":
            prefix, income_items = await self._resolve_f10_first_table(target, code, "INCOME")
            balance_items = await self._fetch_f10_table(code, prefix, "BALANCE")
            cashflow_items = await self._fetch_f10_table(code, prefix, "CASHFLOW")
            listed_from = listed_date_in_tz(target, SH_TZ)
            instrument_id = target.instrument["instrumentId"]
            splits = local_splits(self.market, instrument_id, SH_TZ)
            payload, share_rows = parse_eastmoney_f10(
                prefix,
                income_items,
                balance_items,
                cashflow_items,
                listed_from=listed_from,
                splits=splits,
            )
            if share_rows:
                await self._shares_writer.commit(
                    instrument_id,
                    share_rows,
                    meta={
                        "pointInTime": False,
                        "statutoryLag": True,
                        "filingDateMode": "statutory_lag",
                        "f10IndustryTable": prefix,
                    },
                )
            return payload
        if kind == "shares":
            prefix, balance_items = await self._resolve_f10_first_table(target, code, "BALANCE")
            income_items = await self._fetch_f10_table(code, prefix, "INCOME") if balance_items else []
            listed_from = listed_date_in_tz(target, SH_TZ)
            share_rows = extract_eastmoney_shares(balance_items, income_items, listed_from=listed_from)
            meta: dict[str, Any] = {
                "pointInTime": False,
                "statutoryLag": True,
                "filingDateMode": "statutory_lag",
            }
            if balance_items or income_items:
                meta["f10IndustryTable"] = prefix
            return ResearchPayload(rows=share_rows, meta=meta)
        raise MarketError("unsupported", t("Eastmoney does not provide {kind}", kind=kind), source_id=self.id)


# ── Pure Eastmoney F10 4-Industry Parser, Statutory Clamping & Par Guard ─────


def route_f10_prefix(industry_name: str | None = None, industry_code: str | None = None) -> str:
    """Route CN industry name / CSRC code to Eastmoney F10 table prefix ``G`` / ``B`` / ``I`` / ``S``."""
    name = str(industry_name or "").strip()
    code = str(industry_code or "").strip().upper()
    if "银行" in name or code.startswith("J66"):
        return "B"
    if "保险" in name or code.startswith("J68"):
        return "I"
    if any(tok in name for tok in ("证券", "券商", "多元金融", "资本市场")) or code.startswith(("J67", "J69")):
        return "S"
    return "G"


def prefix_from_org_type(items: list[dict[str, Any]]) -> str | None:
    """Read Eastmoney's authoritative ``ORG_TYPE`` column (通用/银行/保险/证券) into F10 prefix."""
    for item in items:
        if not isinstance(item, dict):
            continue
        org = str(item.get("ORG_TYPE") or "").strip()
        if not org:
            continue
        if "银行" in org:
            return "B"
        if "保险" in org:
            return "I"
        if "证券" in org or "券商" in org:
            return "S"
        if "通用" in org or "一般" in org:
            return "G"
    return None


def statutory_deadline_day(period_end: date) -> date | None:
    """Return China A-share statutory disclosure deadline day (00:00 CST = prior day after-hours)."""
    if period_end.month == 3:
        return date(period_end.year, 5, 1)
    if period_end.month == 6:
        return date(period_end.year, 9, 1)
    if period_end.month == 9:
        return date(period_end.year, 11, 1)
    if period_end.month == 12:
        return date(period_end.year + 1, 5, 1)
    return None


def clamp_eastmoney_known_at(period_end: date, raw_notice_date: Any) -> int | None:
    """Compute effective ``knownAt`` (UTC ns) for an Eastmoney F10 row with statutory deadline clamping.

    - If ``NOTICE_DATE`` is present and ``period_end < NOTICE_DATE <= statutory_deadline``, returns
      ``NOTICE_DATE`` at ``23:59:59.999999999 Asia/Shanghai``.
    - Otherwise (missing, overwritten by later comparative columns, or invalid), clamps to the
      statutory deadline at ``00:00:00 Asia/Shanghai`` (prior day after-hours).
    """
    deadline_day = statutory_deadline_day(period_end)
    if deadline_day is None:
        return None
    deadline_ns = local_day_start_ns(deadline_day, SH_TZ)
    notice_day = parse_date(raw_notice_date)
    if notice_day is not None and notice_day > period_end:
        notice_ns = local_day_end_ns(notice_day, SH_TZ)
        if notice_ns <= deadline_ns:
            return notice_ns
    return deadline_ns


def _dedupe_f10_rows(
    items: list[dict[str, Any]],
    *,
    listed_from: date | None,
) -> list[tuple[date, int, int, dict[str, Any]]]:
    """Filter pre-IPO / non-quarter-end rows and deduplicate by ``REPORT_DATE``."""
    by_end: dict[date, tuple[int, int, dict[str, Any]]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        p_end = parse_date(item.get("REPORT_DATE"))
        if p_end is None or p_end.month not in _QUARTER_BY_MONTH:
            continue
        if listed_from is not None and p_end < listed_from:
            continue
        known_at = clamp_eastmoney_known_at(p_end, item.get("NOTICE_DATE"))
        if known_at is None:
            continue
        if p_end not in by_end:
            by_end[p_end] = (_QUARTER_BY_MONTH[p_end.month], known_at, item)
    return [(p_end, *by_end[p_end]) for p_end in sorted(by_end)]


def extract_eastmoney_shares(
    balance_items: list[dict[str, Any]],
    income_items: list[dict[str, Any]],
    *,
    listed_from: date | None = None,
) -> list[dict[str, Any]]:
    """Extract ``SHARE_CAPITAL`` rows into Eastmoney ``shares`` format, rejecting non-1-RMB par stocks."""
    bs_rows = _dedupe_f10_rows(balance_items, listed_from=listed_from)
    inc_rows = _dedupe_f10_rows(income_items, listed_from=listed_from)
    inc_by_end = {p_end: item for p_end, _q, _k, item in inc_rows}

    if not validate_par_value_shares(
        (
            parse_float(bs.get("SHARE_CAPITAL")),
            parse_float((inc_by_end.get(p_end) or {}).get("PARENT_NETPROFIT")),
            parse_float((inc_by_end.get(p_end) or {}).get("BASIC_EPS")),
        )
        for p_end, _q, _k, bs in bs_rows
    ):
        return []

    out: list[dict[str, Any]] = []
    for p_end, _q, known_at, bs in bs_rows:
        sc = parse_float(bs.get("SHARE_CAPITAL"))
        if sc is None or sc <= 0.0:
            continue
        out.append({
            "date": str(local_day_start_ns(p_end, SH_TZ)),
            "shares": str(int(round(sc))),
            "kind": "outstanding",
            "knownAt": str(known_at),
        })
    return out


def parse_eastmoney_f10(
    prefix: str,
    income_items: list[dict[str, Any]],
    balance_items: list[dict[str, Any]],
    cashflow_items: list[dict[str, Any]],
    *,
    listed_from: date | None = None,
    splits: list[tuple[date, float, int]] | None = None,
) -> tuple[ResearchPayload, list[dict[str, Any]]]:
    """Parse Eastmoney F10 ``INCOME`` / ``BALANCE`` / ``CASHFLOW`` tables into canonical rows + shares rows."""
    p = prefix.upper()
    if p not in _F10_PREFIXES:
        p = "G"
    inc_rows = _dedupe_f10_rows(income_items, listed_from=listed_from)
    bs_rows = _dedupe_f10_rows(balance_items, listed_from=listed_from)
    cf_rows = _dedupe_f10_rows(cashflow_items, listed_from=listed_from)
    share_rows = extract_eastmoney_shares(balance_items, income_items, listed_from=listed_from)

    def _ytd(rows: list[tuple[date, int, int, dict[str, Any]]], extractor, *, unit: str = "CNY") -> list[YtdPoint]:
        pts: list[YtdPoint] = []
        for p_end, quarter, known_at, item in rows:
            val = extractor(item)
            if val is not None and math.isfinite(val):
                pts.append(YtdPoint(p_end, quarter, val, known_at, "CNY", unit, 0))
        return pts

    def _mrq(rows: list[tuple[date, int, int, dict[str, Any]]], extractor, *, unit: str = "CNY", currency: str | None = "CNY") -> list[DerivedPoint]:
        pts: list[DerivedPoint] = []
        for p_end, _q, known_at, item in rows:
            val = extractor(item)
            if val is not None and math.isfinite(val):
                pts.append(DerivedPoint(p_end, "MRQ", val, known_at, currency, unit, 0))
        return pts

    # ── 1. Flow metrics (YTD -> FQ / TTM) ────────────────────────────────────
    if p == "G":
        rev_pts = _ytd(
            inc_rows,
            lambda it: (
                parse_float(it.get("TOTAL_OPERATE_INCOME"))
                if parse_float(it.get("TOTAL_OPERATE_INCOME")) is not None
                else parse_float(it.get("OPERATE_INCOME"))
            ),
        )
    else:
        rev_pts = _ytd(
            inc_rows,
            lambda it: (
                parse_float(it.get("OPERATE_INCOME"))
                if parse_float(it.get("OPERATE_INCOME")) is not None
                else parse_float(it.get("TOTAL_OPERATE_INCOME"))
            ),
        )
    revenue_fq, revenue_ttm = derive_ytd_series(rev_pts, include_fq=True, include_ttm=True)

    if p == "G":
        def _gp_extract(it: dict[str, Any]) -> float | None:
            rev = parse_float(it.get("OPERATE_INCOME"))
            if rev is None:
                rev = parse_float(it.get("TOTAL_OPERATE_INCOME"))
            cost = parse_float(it.get("OPERATE_COST"))
            if rev is None or cost is None:
                return None
            return rev - cost

        _, gross_profit_ttm = derive_ytd_series(_ytd(inc_rows, _gp_extract), include_fq=False, include_ttm=True)
    else:
        gross_profit_ttm = []

    _, operating_income_ttm = derive_ytd_series(
        _ytd(inc_rows, lambda it: parse_float(it.get("OPERATE_PROFIT"))),
        include_fq=False,
        include_ttm=True,
    )

    def _da_extract(it: dict[str, Any]) -> float | None:
        vals = [
            parse_float(it.get(col))
            for col in ("FA_IR_DEPR", "IA_AMORTIZE", "LPE_AMORTIZE", "USERIGHT_ASSET_AMORTIZE")
        ]
        present = [v for v in vals if v is not None]
        return sum(abs(v) for v in present) if present else None

    _, da_ttm = derive_ytd_series(_ytd(cf_rows, _da_extract), include_fq=False, include_ttm=True)
    ebitda_ttm = combine_same_period(
        operating_income_ttm, da_ttm, lambda op, da: op + abs(da), period_kind="TTM"
    )

    ni_pts = _ytd(inc_rows, lambda it: parse_float(it.get("PARENT_NETPROFIT")))
    net_income_fq, net_income_ttm = derive_ytd_series(ni_pts, include_fq=True, include_ttm=True)

    _, ocf_ttm = derive_ytd_series(
        _ytd(cf_rows, lambda it: parse_float(it.get("NETCASH_OPERATE"))),
        include_fq=False,
        include_ttm=True,
    )
    _, capex_ttm = derive_ytd_series(
        _ytd(cf_rows, lambda it: parse_float(it.get("CONSTRUCT_LONG_ASSET"))),
        include_fq=False,
        include_ttm=True,
    )
    fcf_ttm = combine_same_period(
        ocf_ttm, capex_ttm, lambda ocf, cx: ocf - abs(cx), period_kind="TTM"
    )

    if p == "G":
        _, rd_expense_ttm = derive_ytd_series(
            _ytd(
                inc_rows,
                lambda it: (abs(v) if (v := parse_float(it.get("RESEARCH_EXPENSE"))) is not None else None),
            ),
            include_fq=False,
            include_ttm=True,
        )
    else:
        rd_expense_ttm = []

    # A-share dividend yield uses Market actions; dividends_paid_ttm is omitted/NaN.
    dividends_paid_ttm: list[DerivedPoint] = []

    # ── 2. Split-aligned EPS & YoY growth ────────────────────────────────────
    validated_share_pts: list[DerivedPoint] = []
    if share_rows:
        for sr in share_rows:
            d_day = datetime.fromtimestamp(int(sr["date"]) / NS, tz=UTC).astimezone(_SHANGHAI).date()
            validated_share_pts.append(
                DerivedPoint(d_day, "MRQ", float(sr["shares"]), int(sr["knownAt"]), None, "shares", 0)
            )
    direct_eps_pts = _ytd(
        inc_rows,
        lambda it: (
            parse_float(it.get("DILUTED_EPS"))
            if parse_float(it.get("DILUTED_EPS")) is not None
            else parse_float(it.get("BASIC_EPS"))
        ),
        unit="CNY/shares",
    )
    direct_eps_fq, direct_eps_ttm = derive_safe_direct_eps(direct_eps_pts, splits)
    derived_eps_ttm = combine_same_period(
        net_income_ttm,
        validated_share_pts,
        lambda ni, sh: (ni / sh) if sh > 0.0 else None,
        period_kind="TTM",
        unit_override="CNY/shares",
        require_same_currency=False,
    )
    eps_ttm = overlay_fallback(derived_eps_ttm, direct_eps_ttm)

    derived_eps_fq = combine_same_period(
        net_income_fq,
        validated_share_pts,
        lambda ni, sh: (ni / sh) if sh > 0.0 else None,
        period_kind="FQ",
        unit_override="CNY/shares",
        require_same_currency=False,
    )
    eps_fq = overlay_fallback(derived_eps_fq, direct_eps_fq)

    revenue_yoy = compute_yoy_series(revenue_fq, period_kind="FQ", require_positive_prior=True)
    net_income_yoy = compute_yoy_series(net_income_fq, period_kind="FQ", require_positive_prior=True)
    eps_yoy = compute_yoy_series(eps_fq, period_kind="FQ", require_positive_prior=True, splits=splits, tz_name=SH_TZ)

    # ── 3. Balance sheet (MRQ) ───────────────────────────────────────────────
    total_assets_mrq = _mrq(bs_rows, lambda it: parse_float(it.get("TOTAL_ASSETS")))
    total_liabilities_mrq = _mrq(bs_rows, lambda it: parse_float(it.get("TOTAL_LIABILITIES")))
    book_value_mrq = _mrq(
        bs_rows,
        lambda it: (
            parse_float(it.get("TOTAL_PARENT_EQUITY"))
            if parse_float(it.get("TOTAL_PARENT_EQUITY")) is not None
            else parse_float(it.get("TOTAL_EQUITY"))
        ),
    )
    if p == "B":
        cash_mrq = _mrq(bs_rows, lambda it: parse_float(it.get("CASH_DEPOSIT_PBC")))
        net_debt_mrq: list[DerivedPoint] = []
    elif p in ("I", "S"):
        cash_mrq = _mrq(bs_rows, lambda it: parse_float(it.get("MONETARYFUNDS")))
        net_debt_mrq = []
    else:
        cash_mrq = _mrq(bs_rows, lambda it: parse_float(it.get("MONETARYFUNDS")))

        def _net_debt_extract(it: dict[str, Any]) -> float | None:
            cash = parse_float(it.get("MONETARYFUNDS"))
            if cash is None:
                return None
            debt_vals = [
                parse_float(it.get(col))
                for col in ("SHORT_LOAN", "LONG_LOAN", "BOND_PAYABLE", "NONCURRENT_LIAB_1YEAR")
            ]
            present_debt = [v for v in debt_vals if v is not None]
            if not present_debt:
                if parse_float(it.get("TOTAL_LIABILITIES")) is None:
                    return None
                return -cash
            return sum(present_debt) - cash

        net_debt_mrq = _mrq(bs_rows, _net_debt_extract)

    if p == "G":
        cur_assets_mrq = _mrq(bs_rows, lambda it: parse_float(it.get("TOTAL_CURRENT_ASSETS")))
        cur_liab_mrq = _mrq(bs_rows, lambda it: parse_float(it.get("TOTAL_CURRENT_LIAB")))
    else:
        cur_assets_mrq = []
        cur_liab_mrq = []

    # ── 4. Pure accounting ratios ────────────────────────────────────────────
    ratios = compute_standard_ratios(
        revenue_ttm=revenue_ttm,
        gross_profit_ttm=gross_profit_ttm,
        operating_income_ttm=operating_income_ttm,
        net_income_ttm=net_income_ttm,
        rd_expense_ttm=rd_expense_ttm,
        total_assets_mrq=total_assets_mrq,
        total_liabilities_mrq=total_liabilities_mrq,
        book_value_mrq=book_value_mrq,
        current_assets_mrq=cur_assets_mrq,
        current_liabilities_mrq=cur_liab_mrq,
    )

    standard_series: dict[str, list[DerivedPoint]] = {
        "revenue_ttm": revenue_ttm,
        "revenue_q": revenue_fq,
        "gross_profit_ttm": gross_profit_ttm,
        "operating_income_ttm": operating_income_ttm,
        "ebitda_ttm": ebitda_ttm,
        "net_income_ttm": net_income_ttm,
        "net_income_q": net_income_fq,
        "eps_ttm": eps_ttm,
        "ocf_ttm": ocf_ttm,
        "fcf_ttm": fcf_ttm,
        "rd_expense_ttm": rd_expense_ttm,
        "dividends_paid_ttm": dividends_paid_ttm,
        "revenue_yoy": revenue_yoy,
        "net_income_yoy": net_income_yoy,
        "eps_yoy": eps_yoy,
        "total_assets_mrq": total_assets_mrq,
        "total_liabilities_mrq": total_liabilities_mrq,
        "book_value_mrq": book_value_mrq,
        "cash_mrq": cash_mrq,
        "net_debt_mrq": net_debt_mrq,
        **ratios,
    }

    # ── 5. Numeric raw rows (raw:eastmoney:<COL>) ────────────────────────────
    raw_rows: list[dict[str, Any]] = []
    seen_raw: set[tuple[str, str, str]] = set()
    for is_balance, t_rows in ((False, inc_rows), (True, bs_rows), (False, cf_rows)):
        for p_end, quarter, known_at, item in t_rows:
            p_end_ns = str(local_day_start_ns(p_end, SH_TZ))
            p_kind = "MRQ" if is_balance else ("FY" if quarter == 4 else ("FQ" if quarter == 1 else "YTD"))
            known_str = str(known_at)
            for col in sorted(item):
                if col in _F10_META_COLS:
                    continue
                val = parse_float(item.get(col))
                if val is None:
                    continue
                rkey = (col, p_end_ns, p_kind)
                if rkey in seen_raw:
                    continue
                seen_raw.add(rkey)
                raw_unit, raw_ccy = _eastmoney_raw_unit(col)
                raw_rows.append({
                    "metric": f"raw:eastmoney:{col}",
                    "periodEnd": p_end_ns,
                    "periodKind": p_kind,
                    "value": format_metric_value(val),
                    "unit": raw_unit,
                    "currency": raw_ccy,
                    "knownAt": known_str,
                    "revision": 0,
                    "scope": "raw",
                })

    meta: dict[str, Any] = {
        "pointInTime": False,
        "statutoryLag": True,
        "filingDateMode": "statutory_lag",
        "reportingCadence": "quarterly",
        "functionalCurrency": "CNY",
        "adrGuard": False,
    }
    if income_items or balance_items or cashflow_items:
        meta["f10IndustryTable"] = p
    payload = pack_financials_payload(
        standard_series,
        raw_rows,
        SH_TZ,
        meta=meta,
        eps_quarter_base=eps_fq,
        direct_ytd_keys=direct_ytd_fallback_keys(derived_eps_fq, direct_eps_fq),
    )
    return payload, share_rows
