"""Economic calendar, Nasdaq earnings, and Eastmoney financial summary providers and parsers."""

from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from talyx_sdk.i18n import language as active_language
from talyx_sdk.i18n import t

from ..common import NS, iso_of_ns, now_ns
from ..routing import in_worker
from .common import (
    _NY,
    _clean_stat,
    _normalize_region,
    _parse_iso_or_rfc_dt,
    clean_news_text,
    normalize_title,
)

NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings"
NASDAQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.nasdaq.com/",
    "Accept": "application/json, text/plain, */*",
}
WSCN_CALENDAR_URL = "https://api-one-wscn.awtmt.com/apiv1/finance/macrodatas"
FOREXFACTORY_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

_CENTRAL_BANK_RE = re.compile(
    r"(央行|美联储|联储|利率决议|货币政策|FOMC|Fed\b|ECB|BOJ|BOE|PBOC|RBA|SNB|RBNZ|BOC\b|Central Bank|Interest Rate|Rate Decision|Powell|Lagarde)",
    re.IGNORECASE,
)
_HOLIDAY_RE = re.compile(
    r"(?:\b(?:bank\s+)?holiday\b|\bmarket\s+closed\b|\bdaylight\s+saving\b|休市|假期|节假日|公众假期|银行假日|纪念日|感恩节|圣诞节|独立日|元旦|春节|清明节|端午节|中秋节|劳动节|国庆节)",
    re.IGNORECASE,
)
_NON_MACRO_EVENT_RE = re.compile(
    r"(?:股东大会|年度大会|新品发布会|发布会|开发者大会|闭门问询|出席.*听证会|交易会|博览会|车展|产品发布|"
    r"shareholder\s+meeting|annual\s+meeting|product\s+launch|developer\s+conference|keynote|investor\s+day|auto\s+show|\bexpo\b)",
    re.IGNORECASE,
)
_MAJOR_MACRO_FE_RE = re.compile(
    r"(?:关税|贸易协议|贸易战|财政预算|债务上限|OPEC|欧佩克|G7|G20|中央经济工作会议|政治局会议|国务院|国常会|国际经济组织|tariff|fiscal|debt\s+ceiling|budget\s+statement)",
    re.IGNORECASE,
)


def is_non_macro_calendar_event(
    title: str,
    *,
    impact: str = "",
    calendar_type: str = "",
    has_figures: bool = False,
) -> bool:
    """True for holidays, single-company meetings/launches, or non-macro calendar noise."""
    if _CENTRAL_BANK_RE.search(title):
        return False
    if impact.strip().lower() == "holiday":
        return True
    if _HOLIDAY_RE.search(title) or _NON_MACRO_EVENT_RE.search(title):
        return True
    if calendar_type.upper() == "FE" and not has_figures and not _MAJOR_MACRO_FE_RE.search(title):
        return True
    return False


def _parse_market_cap_usd(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[$,\s]", "", raw).upper()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMBT])?", cleaned)
    if not m:
        return None
    base = float(m.group(1))
    mult = {"T": 1e12, "B": 1e9, "M": 1e6, "K": 1e3}.get(m.group(2) or "", 1.0)
    return base * mult


def parse_wscn_calendar(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse WallstreetCN ``/apiv1/finance/macrodatas`` macro calendar."""
    items = ((payload or {}).get("data") or {}).get("items") or []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ext_id = str(item.get("id") or item.get("calendar_key") or "").strip()
        title = clean_news_text(item.get("title") or item.get("event") or "")
        if not ext_id or not title:
            continue
        raw_pub = item.get("public_date")
        ts = _parse_iso_or_rfc_dt(str(raw_pub)) if raw_pub not in (None, "", 0) else None
        if ts is None or ts <= 0:
            continue
        cal_type = str(item.get("calendar_type") or "").strip().upper()
        unit = str(item.get("unit") or "").strip()

        def fmt_v(val: Any) -> str | None:
            cleaned = _clean_stat(val)
            if cleaned is None:
                return None
            return f"{cleaned}{unit}" if unit and not cleaned.endswith(unit) else cleaned

        actual = fmt_v(item.get("actual"))
        forecast = fmt_v(item.get("forecast"))
        previous = fmt_v(item.get("previous"))
        has_figures = any(v is not None for v in (actual, forecast, previous))

        raw_imp = max(1, min(3, int(item.get("importance") or 1)))
        kind = "central_bank" if _CENTRAL_BANK_RE.search(title) else "macro"
        non_macro = is_non_macro_calendar_event(title, calendar_type=cal_type, has_figures=has_figures)
        imp = 1 if non_macro else raw_imp

        country_name = str(item.get("country") or "").strip() or None
        country, currency = _normalize_region(
            str(item.get("country_id") or ""),
            None,
            country_name=country_name,
            source="wscn",
        )
        out.append({
            "kind": kind,
            "provider": "wscn_calendar",
            "externalId": ext_id,
            "title": title,
            "summary": "",
            "country": country,
            "currency": currency,
            "importance": imp,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "actual": actual,
            "forecast": forecast,
            "previous": previous,
            "period": str(item.get("period") or "").strip() or None,
            "url": item.get("uri") or None,
            "instrumentId": None,
            "symbol": None,
            "coin": None,
            "meta": {
                "countryName": country_name,
                "ticker": item.get("wscn_ticker"),
                "calendarType": cal_type or None,
                "nonMacro": non_macro,
            },
        })
    return out


def parse_forexfactory_calendar(payload: list[dict[str, Any]] | Any) -> list[dict[str, Any]]:
    """Parse ForexFactory weekly JSON macro calendar with stable content-fingerprint IDs."""
    if not isinstance(payload, list):
        return []
    impact_map = {"high": 3, "medium": 2, "low": 1, "holiday": 1}
    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        title = clean_news_text(item.get("title") or "")
        raw_date = str(item.get("date") or "").strip()
        if not title or not raw_date:
            continue
        ts = _parse_iso_or_rfc_dt(raw_date)
        if ts is None:
            continue
        raw_ccy = str(item.get("country") or "").strip().upper()
        country, currency = _normalize_region(raw_ccy, raw_ccy)
        raw_impact = str(item.get("impact") or "").strip()
        actual = _clean_stat(item.get("actual"))
        forecast = _clean_stat(item.get("forecast"))
        previous = _clean_stat(item.get("previous"))
        has_figures = any(v is not None for v in (actual, forecast, previous))

        non_macro = is_non_macro_calendar_event(title, impact=raw_impact, has_figures=has_figures)
        imp = 1 if non_macro else impact_map.get(raw_impact.lower(), 1)
        kind = "central_bank" if _CENTRAL_BANK_RE.search(title) else "macro"

        norm_title = normalize_title(title)
        fp = hashlib.sha256(f"{country or raw_ccy}|{currency or raw_ccy}|{ts // NS}|{norm_title}".encode()).hexdigest()[:20]
        ext_id = f"ff:{country or raw_ccy}:{iso_of_ns(ts)[:16]}:{fp}"
        if ext_id in seen_ids:
            continue
        seen_ids.add(ext_id)
        out.append({
            "kind": kind,
            "provider": "forexfactory",
            "externalId": ext_id,
            "title": title,
            "summary": "",
            "country": country,
            "currency": currency,
            "importance": imp,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "actual": actual,
            "forecast": forecast,
            "previous": previous,
            "period": None,
            "url": None,
            "instrumentId": None,
            "symbol": None,
            "coin": None,
            "meta": {"impact": raw_impact, "nonMacro": non_macro},
        })
    return out


def parse_nasdaq_earnings(payload: dict[str, Any], report_date: str) -> list[dict[str, Any]]:
    """Parse Nasdaq ``/api/calendar/earnings?date=YYYY-MM-DD`` payload."""
    rows = ((payload or {}).get("data") or {}).get("rows") or []
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol") or "").strip().upper()
        if not sym:
            continue
        time_slot = str(item.get("time") or "").lower()
        hour, minute = (7, 0) if "pre" in time_slot else (16, 30) if "after" in time_slot else (16, 0)
        try:
            d = datetime.strptime(report_date[:10], "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=_NY)
            ts = int(d.astimezone(UTC).timestamp()) * NS
        except ValueError:
            continue
        name = clean_news_text(item.get("name") or sym) or sym
        fq = str(item.get("fiscalQuarterEnding") or "").strip()
        eps_est = _clean_stat(item.get("epsForecast"))
        eps_act = _clean_stat(item.get("eps"))
        last_eps = _clean_stat(item.get("lastYearEPS"))
        cap_usd = _parse_market_cap_usd(item.get("marketCap"))
        earnings_imp = 3 if (cap_usd is not None and cap_usd >= 50_000_000_000) else (
            2 if (cap_usd is not None and cap_usd >= 10_000_000_000) else 1
        )
        out.append({
            "kind": "earnings",
            "provider": "nasdaq_earnings",
            "externalId": f"{sym}:{report_date[:10]}",
            "title": t("{name} ({symbol}) {quarter} Earnings", name=name, symbol=sym, quarter=fq),
            "summary": t("{name} · {quarter} · EPS est {eps}", name=name, quarter=fq, eps=eps_est or "—"),
            "country": "US",
            "currency": "USD",
            "importance": earnings_imp,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "actual": eps_act,
            "forecast": eps_est,
            "previous": last_eps,
            "period": fq or None,
            "symbol": sym,
            "instrumentId": None,
            "coin": None,
            "url": f"https://www.nasdaq.com/market-activity/stocks/{sym.lower()}/earnings",
            "meta": {
                "companyName": name,
                "timeSlot": time_slot,
                "marketCap": item.get("marketCap"),
                "noOfEsts": item.get("noOfEsts"),
                "surprise": item.get("surprise"),
            },
        })
    return out


def parse_eastmoney_financial_summary(
    payload: dict[str, Any], *, market: str = "CN", period_scope: str = "single_quarter"
) -> list[dict[str, Any]]:
    """Parse Eastmoney CN / HK financial summary rows specifying ``single_quarter`` vs ``cumulative``."""
    data = ((payload or {}).get("result") or {}).get("data") or (payload or {}).get("data") or []
    if not isinstance(data, list):
        return []
    scope = "single_quarter" if period_scope == "single_quarter" else "cumulative"
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        report_date = str(item.get("REPORT_DATE") or item.get("REPORTDATE") or "")[:10]
        if len(report_date) != 10:
            continue
        rname = str(item.get("REPORT_DATE_NAME") or item.get("REPORT_TYPE") or "")
        row_scope = scope
        if "单季" in rname:
            row_scope = "single_quarter"
        elif any(k in rname for k in ("中报", "三季报", "年报", "一季报", "累计", "Interim", "Annual")):
            row_scope = "cumulative" if period_scope == "auto" else scope
        rev = item.get("TOTAL_OPERATE_INCOME") if item.get("TOTAL_OPERATE_INCOME") is not None else item.get("OPERATE_INCOME")
        rev_yoy = item.get("TOTAL_OPERATE_INCOME_YOY") if item.get("TOTAL_OPERATE_INCOME_YOY") is not None else item.get("OPERATE_INCOME_YOY")
        net = item.get("PARENT_NETPROFIT") if item.get("PARENT_NETPROFIT") is not None else item.get("HOLDER_PROFIT")
        net_yoy = item.get("PARENT_NETPROFIT_YOY") if item.get("PARENT_NETPROFIT_YOY") is not None else item.get("HOLDER_PROFIT_YOY")
        roe = item.get("ROEJQ") if item.get("ROEJQ") is not None else item.get("ROE_AVG")
        eps = item.get("BASIC_EPS") if item.get("BASIC_EPS") is not None else item.get("EPSJB")
        notice_date = str(item.get("NOTICE_DATE") or item.get("UPDATE_DATE") or report_date)[:10]

        def _f(v: Any) -> float | None:
            if v is None:
                return None
            if isinstance(v, str) and v.strip() in ("", "-", "--", "N/A", "null"):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        out.append({
            "periodEnd": report_date,
            "periodLabel": rname or report_date,
            "periodScope": row_scope,
            "reportedDate": notice_date,
            "currency": "HKD" if market.upper() == "HK" else "CNY",
            "revenue": _f(rev),
            "revenueYoY": _f(rev_yoy),
            "netIncome": _f(net),
            "netIncomeYoY": _f(net_yoy),
            "roe": _f(roe),
            "eps": _f(eps),
        })
    return out


def calendar_providers(ui_language: str | None = None, *, include_earnings: bool = True) -> list[str]:
    """Single primary macro calendar provider for ``ui_language``, plus earnings when requested."""
    is_zh = (ui_language or active_language()).lower().startswith("zh")
    provs = ["wscn_calendar"] if is_zh else ["forexfactory"]
    if include_earnings:
        provs.append("nasdaq_earnings")
    return provs


def excluded_calendar_providers(ui_language: str | None = None) -> list[str]:
    """Opposite-language macro calendar provider excluded so bilingual duplicates never mix."""
    is_zh = (ui_language or active_language()).lower().startswith("zh")
    return ["forexfactory"] if is_zh else ["wscn_calendar"]


async def fetch_nasdaq_earnings(service: Any, report_date: str) -> list[dict[str, Any]]:
    payload = await service.market.egress.json(
        "nasdaq_earnings",
        service.nasdaq_earnings_url,
        params={"date": report_date[:10]},
        headers=NASDAQ_HEADERS,
        timeout=15.0,
    )
    items = parse_nasdaq_earnings(payload, report_date)
    syms = [it["symbol"] for it in items if it.get("symbol")]
    if syms:
        code_map = await in_worker(service._resolve_codes_batch, "US", syms)
        for it in items:
            iid = code_map.get(it.get("symbol") or "")
            if iid:
                it["instrumentId"] = iid
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_forexfactory(service: Any) -> list[dict[str, Any]]:
    payload = await service.market.egress.json("forexfactory", service.forexfactory_url, timeout=15.0)
    items = parse_forexfactory_calendar(payload)
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_wscn_calendar(service: Any, start_ts: int | None = None, end_ts: int | None = None) -> list[dict[str, Any]]:
    params: dict[str, Any] = {}
    if start_ts is not None:
        params["start"] = str(start_ts)
    if end_ts is not None:
        params["end"] = str(end_ts)
    payload = await service.market.egress.json("wscn", service.wscn_calendar_url, params=params, timeout=15.0)
    items = parse_wscn_calendar(payload)
    await in_worker(service.store.upsert_many, items)
    return items


async def refresh_calendar_if_stale(
    service: Any,
    *,
    ui_language: str | None = None,
    ttl_seconds: float = 900.0,
    wait: bool = False,
    force: bool = False,
) -> bool:
    """Refresh earnings (-1d..+5d weekdays) and ONLY the single primary macro calendar for ``ui_language``."""
    lang = ui_language or active_language()
    is_zh = lang.lower().startswith("zh")
    inactive_cal = "forexfactory" if is_zh else "wscn_calendar"
    service._last_errors.pop(inactive_cal, None)
    service._last_error_objs.pop(inactive_cal, None)
    tasks = []
    ny_today = datetime.now(_NY).date()
    if service._can_refresh(service.nasdaq_earnings_url):
        for offset_d in range(-1, 6):
            cand_d = ny_today + timedelta(days=offset_d)
            if cand_d.weekday() >= 5:
                continue
            day_iso = cand_d.isoformat()
            tasks.append(
                service._run_refresh(
                    f"nasdaq_earnings:{day_iso}",
                    ttl_seconds,
                    lambda d=day_iso: service.fetch_nasdaq_earnings(d),
                    wait=wait,
                    force=force,
                )
            )
    if is_zh:
        if service._can_refresh(service.wscn_calendar_url):
            now_s = int(now_ns() // NS)
            tasks.append(
                service._run_refresh(
                    "wscn_calendar",
                    ttl_seconds,
                    lambda s=now_s - 2 * 86400, e=now_s + 6 * 86400: service.fetch_wscn_calendar(s, e),
                    wait=wait,
                    force=force,
                )
            )
    else:
        if service._can_refresh(service.forexfactory_url):
            tasks.append(
                service._run_refresh(
                    "forexfactory",
                    ttl_seconds,
                    service.fetch_forexfactory,
                    wait=wait,
                    force=force,
                )
            )
    if not tasks:
        return False
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return any(r is True for r in results)
