"""Eastmoney A-share research data: Dragon Tiger List (LHB), Margin Trading, and BSE listing fallback.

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
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import t

from .. import calendars
from ..common import NS, MarketError
from .base import Source, Target, coverage, row

DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
STOCK_SELECTION_URL = "https://datacenter.eastmoney.com/stock/selection/api/data/get"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CENT = Decimal("0.01")
_ONE = Decimal("1")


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
    """Eastmoney A-share Dragon Tiger List, Margin Trading, and BSE listings."""

    id = "eastmoney"
    catalog_family = "bse_listings"
    descriptor = {
        "name": "Eastmoney",
        "sourceIds": ["eastmoney"],
        "kinds": ["listings", "dragon_tiger", "margin"],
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

    async def describe(self, source_id: str) -> dict:
        cn_eq = {"markets": ["CN"], "assetClasses": ["equity"]}
        return coverage([
            row(cn_eq, "listings"),
            row(cn_eq, "dragon_tiger", point_in_time=True),
            row(cn_eq, "margin", point_in_time=True),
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

    async def research(self, source_id: str, target: Target, kind: str) -> list[dict]:
        code = target.code_at()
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
        raise MarketError("unsupported", t("Eastmoney does not provide {kind}", kind=kind), source_id=self.id)
