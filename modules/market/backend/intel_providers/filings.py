"""SEC EDGAR, Eastmoney CN filings, and HKEXnews providers and parsers."""

from __future__ import annotations

import asyncio
import html
import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from ..common import NS
from ..routing import in_worker
from .common import (
    _HTML_TAG_RE,
    _SHANGHAI,
    _parse_iso_or_rfc_dt,
    _parse_shanghai_dt,
    clean_news_text,
    egress_source_id,
)
from .news import parse_rss_feed

HKEX_STOCK_LIST_URL = "https://www1.hkexnews.hk/ncms/script/eds/activestock_sehk_e.json"
HKEX_SEARCH_URL = "https://www1.hkexnews.hk/search/titleSearchServlet.do"
EASTMONEY_FILINGS_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
EASTMONEY_NOTICE_DETAIL_URL = "https://np-cnotice-stock.eastmoney.com/api/content/ann"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions"
SEC_CURRENT_ATOM_URL = "https://www.sec.gov/cgi-bin/browse-edgar"
SEC_HEADERS = {
    "User-Agent": "TALYX MarketResearch/0.3.0 (support@talyx.local)",
    "Accept": "application/json, application/atom+xml, */*",
}

_SEC_ACCESSION_RE = re.compile(r"\b(\d{10}-\d{2}-\d{6})\b")
SEC_NOISE_FORMS = frozenset({
    "3", "3/A", "4", "4/A", "5", "5/A",
    "144", "144/A",
    "424B2", "424B3", "424B5", "FWP", "SD", "EFFECT",
})


def is_sec_noise_form(form: str | None) -> bool:
    return bool(form and str(form).strip().upper() in SEC_NOISE_FORMS)


def _extract_sec_accession(text: str) -> str | None:
    m = _SEC_ACCESSION_RE.search(text or "")
    return m.group(1) if m else None


def _extract_eastmoney_art_code(ev: dict[str, Any]) -> str | None:
    meta = ev.get("meta") or {}
    art_code = str(meta.get("artCode") or "").strip()
    if art_code:
        return art_code
    url = str(ev.get("url") or "")
    m = re.search(r"/notices/detail/[^/]+/([A-Za-z0-9]+)\.html", url, re.IGNORECASE)
    if m:
        return m.group(1)
    if ev.get("provider") == "eastmoney_filings":
        ext = str(ev.get("externalId") or "").strip()
        if ext.startswith("AN"):
            return ext
    return None


def resolve_sec_index_document_url(index_html: str, index_url: str) -> str | None:
    """Resolve the primary filing document URL (.htm/.txt) from an SEC EDGAR ``-index.htm`` page."""
    if not index_html:
        return None
    primary_forms = ("8-K", "10-K", "10-Q", "6-K", "20-F", "40-F", "S-1", "S-3", "SC 13", "DEF 14A", "4", "3")
    candidates: list[tuple[int, str]] = []
    for row_match in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", index_html, re.IGNORECASE | re.DOTALL):
        row_html = row_match.group(1)
        row_text = re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", html.unescape(row_html))).strip().upper()
        for link_match in re.finditer(r'href=["\']([^"\']+)["\']', row_html, re.IGNORECASE):
            href = html.unescape(link_match.group(1)).strip()
            if not href or href.startswith("#"):
                continue
            parsed = urlparse(href)
            if parsed.path.lower().endswith("/ix") or parsed.path.lower() == "/ix":
                doc_param = parse_qs(parsed.query).get("doc")
                if doc_param and doc_param[0]:
                    href = doc_param[0]
            low = href.lower().split("?", 1)[0]
            if low.endswith(("-index.htm", "-index.html", ".xml", ".xsd", ".jpg", ".png", ".gif", ".zip", ".xls", ".xlsx")):
                continue
            if re.search(r"/r\d+\.htm$", low):
                continue
            if not low.endswith((".htm", ".html", ".txt")):
                continue
            resolved = urljoin(index_url, href)
            is_exhibit = bool(re.search(r"\bEX-\d", row_text))
            is_complete_txt = low.endswith(".txt")
            is_primary_form = any(re.search(rf"\b{re.escape(f)}(?:/A)?\b", row_text) for f in primary_forms)
            if not is_complete_txt and is_primary_form and not is_exhibit:
                prio = 0
            elif not is_complete_txt and not is_exhibit:
                prio = 1
            elif not is_complete_txt:
                prio = 2
            else:
                prio = 3
            candidates.append((prio, resolved))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def parse_sec_submissions(payload: dict[str, Any], symbol: str, instrument_id: str | None = None) -> list[dict[str, Any]]:
    """Parse SEC EDGAR ``submissions/CIK*.json`` using ``acceptanceDateTime`` as exact knownAt."""
    recent = (((payload or {}).get("filings") or {}).get("recent") or {})
    forms = recent.get("form") or []
    acc_nums = recent.get("accessionNumber") or []
    acc_dts = recent.get("acceptanceDateTime") or []
    filing_dates = recent.get("filingDate") or []
    primary_docs = recent.get("primaryDocument") or []
    descriptions = recent.get("primaryDocDescription") or []
    cik = str(payload.get("cik") or "").lstrip("0")
    out: list[dict[str, Any]] = []
    for i in range(min(len(forms), len(acc_nums))):
        form = str(forms[i] or "").strip()
        acc = str(acc_nums[i] or "").strip()
        if not form or not acc or is_sec_noise_form(form):
            continue
        raw_dt = str(acc_dts[i]) if i < len(acc_dts) and acc_dts[i] else (str(filing_dates[i]) if i < len(filing_dates) else "")
        ts = _parse_iso_or_rfc_dt(raw_dt)
        if ts is None:
            continue
        desc = clean_news_text(descriptions[i]) if i < len(descriptions) and descriptions[i] else form
        pdoc = str(primary_docs[i]).strip() if i < len(primary_docs) and primary_docs[i] else ""
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{pdoc}" if cik and pdoc else None
        out.append({
            "kind": "filing",
            "provider": "sec_edgar",
            "externalId": acc,
            "title": f"{form} · {desc}" if desc != form else form,
            "summary": f"{symbol} {form}: {desc}",
            "country": "US",
            "currency": "USD",
            "importance": 3 if form in ("10-K", "10-Q", "8-K") else 1,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "symbol": symbol,
            "instrumentId": instrument_id,
            "coin": None,
            "url": url,
            "meta": {"form": form, "accessionNumber": acc, "acceptanceDateTime": raw_dt, "filingType": form},
        })
    return out


def parse_eastmoney_filings(payload: dict[str, Any], *, code_to_id: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Parse Eastmoney ``np-anotice-stock`` payload (``em_filings_000001.txt``)."""
    items = ((payload or {}).get("data") or {}).get("list") or []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        art_code = str(item.get("art_code") or "").strip()
        title = clean_news_text(item.get("title_ch") or item.get("title") or "")
        if not art_code or not title:
            continue
        codes = item.get("codes") or []
        c0 = codes[0] if codes and isinstance(codes[0], dict) else {}
        stock_code = str(c0.get("stock_code") or "").strip()
        mkt_code = str(c0.get("market_code") or "").strip()
        suffix = "SH" if mkt_code == "1" or stock_code.startswith(("6", "900")) else "BJ" if stock_code.startswith(("8", "4", "92")) else "SZ"
        full_sym = f"{stock_code}.{suffix}" if stock_code else None
        inst_id = (code_to_id or {}).get(full_sym or "") or (code_to_id or {}).get(stock_code)
        cols = item.get("columns") or []
        col_name = str(cols[0].get("column_name") or "") if cols and isinstance(cols[0], dict) else ""
        ts = _parse_shanghai_dt(str(item.get("display_time") or item.get("eiTime") or item.get("notice_date") or ""))
        if ts is None:
            continue
        out.append({
            "kind": "filing",
            "provider": "eastmoney_filings",
            "externalId": art_code,
            "title": title,
            "summary": "",
            "country": "CN",
            "currency": "CNY",
            "importance": 2 if any(k in title for k in ("报告", "分红", "业绩", "收购", "停牌", "减持")) else 1,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "symbol": full_sym,
            "instrumentId": inst_id,
            "coin": None,
            "url": f"https://data.eastmoney.com/notices/detail/{stock_code}/{art_code}.html" if stock_code else None,
            "meta": {"stockName": c0.get("short_name"), "filingType": col_name or "Announcement", "artCode": art_code},
        })
    return out


def parse_hkex_stock_map(payload: list[dict[str, Any]] | Any) -> dict[str, str]:
    """Parse HKEXnews ``activestock_sehk_e.json`` mapping 5-digit stock code (``00700``) -> internal ``stockId``."""
    if not isinstance(payload, list):
        return {}
    mapping: dict[str, str] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        code = str(item.get("c") or "").strip().zfill(5)
        stock_id = str(item.get("i") or "").strip()
        if code and stock_id:
            mapping[code] = stock_id
            mapping[f"{code}.HK"] = stock_id
    return mapping


def parse_hkex_filings(payload: dict[str, Any], *, code_to_id: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Parse HKEXnews ``titleSearchServlet.do`` JSON response."""
    raw_result = (payload or {}).get("result")
    if isinstance(raw_result, str):
        try:
            items = json.loads(raw_result)
        except ValueError:
            items = []
    elif isinstance(raw_result, list):
        items = raw_result
    else:
        items = []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        news_id = str(item.get("NEWS_ID") or "").strip()
        title = clean_news_text(item.get("TITLE") or "")
        if not news_id or not title:
            continue
        raw_code = str(item.get("STOCK_CODE") or "").split("<br/>")[0].strip().zfill(5)
        full_sym = f"{raw_code}.HK" if raw_code.isdigit() else None
        inst_id = (code_to_id or {}).get(full_sym or "") or (code_to_id or {}).get(raw_code)
        rel = str(item.get("DATE_TIME") or item.get("RELEASE_TIME") or "").strip()
        ts: int | None = None
        for fmt in ("%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M"):
            try:
                dt = datetime.strptime(rel, fmt).replace(tzinfo=_SHANGHAI)
                ts = int(dt.astimezone(UTC).timestamp()) * NS
                break
            except ValueError:
                continue
        if ts is None:
            continue
        file_link = str(item.get("FILE_LINK") or "").strip()
        url = f"https://www1.hkexnews.hk{file_link}" if file_link.startswith("/") else (file_link or None)
        out.append({
            "kind": "filing",
            "provider": "hkexnews",
            "externalId": news_id,
            "title": title,
            "summary": "",
            "country": "HK",
            "currency": "HKD",
            "importance": 2,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "symbol": full_sym,
            "instrumentId": inst_id,
            "coin": None,
            "url": url,
            "meta": {"stockName": item.get("STOCK_NAME"), "filingType": item.get("LONG_TEXT") or "Filing"},
        })
    return out


async def fetch_eastmoney_filings(service: Any, stock_code: str | None = None, page_size: int = 25) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "sr": "-1",
        "page_size": str(page_size),
        "page_index": "1",
        "ann_type": "A",
        "client_source": "web",
        "f_node": "0",
        "s_node": "0",
    }
    if stock_code:
        params["stock_list"] = stock_code.split(".", 1)[0]
    payload = await service.market.egress.json(
        egress_source_id("eastmoney_filings"), service.eastmoney_filings_url, params=params, timeout=15.0
    )
    code_map: dict[str, str] = {}
    if stock_code:
        code6 = stock_code.split(".", 1)[0]
        suffix = "SH" if code6.startswith(("6", "900")) else "BJ" if code6.startswith(("8", "4", "92")) else "SZ"
        iid = await in_worker(service.market.identity.find_code, "CN", f"{code6}.{suffix}")
        if iid:
            code_map[f"{code6}.{suffix}"] = iid
            code_map[code6] = iid
    items = parse_eastmoney_filings(payload, code_to_id=code_map)
    missing_syms = [it["symbol"] for it in items if not it.get("instrumentId") and it.get("symbol")]
    if missing_syms:
        resolved = await in_worker(service._resolve_codes_batch, "CN", missing_syms)
        for it in items:
            if not it.get("instrumentId") and it.get("symbol"):
                iid = resolved.get(it["symbol"])
                if iid:
                    it["instrumentId"] = iid
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_sec_filings(service: Any, symbol: str, instrument_id: str | None = None) -> list[dict[str, Any]]:
    sym = symbol.strip().upper().split(":", 1)[-1]
    if not service._sec_cik_map:
        raw = await service.market.egress.json(
            egress_source_id("sec_edgar"), service.sec_tickers_url, headers=SEC_HEADERS, timeout=20.0
        )
        if isinstance(raw, dict):
            for entry in raw.values():
                if isinstance(entry, dict) and entry.get("ticker") and entry.get("cik_str") is not None:
                    tk = str(entry["ticker"]).upper()
                    cik_val = str(entry["cik_str"]).zfill(10)
                    service._sec_cik_map[tk] = cik_val
                    if "-" in tk:
                        service._sec_cik_map.setdefault(tk.replace("-", "."), cik_val)
    # Normalize dot share-class tickers like BRK.B -> BRK-B for SEC EDGAR ticker lookup.
    cik10 = service._sec_cik_map.get(sym) or service._sec_cik_map.get(sym.replace(".", "-"))
    if not cik10:
        return []
    url = f"{service.sec_submissions_url}/CIK{cik10}.json"
    payload = await service.market.egress.json(egress_source_id("sec_edgar"), url, headers=SEC_HEADERS, timeout=20.0)
    iid = instrument_id or await in_worker(service.market.identity.find_code, "US", sym)
    items = parse_sec_submissions(payload, sym, iid)[:25]
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_sec_rolling(service: Any, count: int = 30) -> list[dict[str, Any]]:
    raw = await service.market.egress.bytes(
        egress_source_id("sec_edgar"),
        service.sec_current_atom_url,
        params={"action": "getcurrent", "type": "8-K", "owner": "include", "count": str(count), "output": "atom"},
        headers=SEC_HEADERS,
        timeout=20.0,
    )
    parsed = parse_rss_feed(raw.decode("utf-8", errors="replace"), "sec_edgar")
    deduped: list[dict[str, Any]] = []
    seen_ext: set[str] = set()
    for it in parsed:
        acc = _extract_sec_accession(it.get("externalId") or "") or _extract_sec_accession(it.get("url") or "")
        if acc:
            it["externalId"] = acc
        if it["externalId"] in seen_ext:
            continue
        seen_ext.add(it["externalId"])
        it["kind"] = "filing"
        it["country"] = "US"
        it["currency"] = "USD"
        it["importance"] = 2
        form_match = re.match(r"^(8-K(?:/A)?|10-K(?:/A)?|10-Q(?:/A)?|6-K|20-F|4(?:/A)?|144(?:/A)?|424B\d|S-1|SC 13[DG])\b", it["title"])
        filing_type = form_match.group(1) if form_match else "8-K"
        if is_sec_noise_form(filing_type):
            continue
        it["meta"] = {**(it.get("meta") or {}), "filingType": filing_type, **({"accessionNumber": acc} if acc else {})}
        deduped.append(it)
    await in_worker(service.store.upsert_many, deduped)
    return deduped


async def fetch_hkex_filings(service: Any, stock_code: str | None = None) -> list[dict[str, Any]]:
    stock_id = ""
    code_map: dict[str, str] = {}
    if stock_code:
        code5 = stock_code.split(".", 1)[0].zfill(5)
        if not service._hkex_stock_map:
            raw_list = await service.market.egress.json(
                egress_source_id("hkexnews"), service.hkex_stock_list_url, timeout=20.0
            )
            service._hkex_stock_map = parse_hkex_stock_map(raw_list)
        stock_id = service._hkex_stock_map.get(code5) or ""
        if not stock_id:
            return []
        iid = await in_worker(service.market.identity.find_code, "HK", f"{code5}.HK")
        if iid:
            code_map = {f"{code5}.HK": iid, code5: iid}
    payload = await service.market.egress.json(
        egress_source_id("hkexnews"),
        service.hkex_search_url,
        params={
            "sortDir": "0", "sortByOptions": "DateTime", "category": "0", "market": "SEHK",
            "stockId": stock_id, "documentType": "-1", "fromDate": "", "toDate": "",
            "title": "", "searchType": "0", "t1code": "-2", "t2Gcode": "-2", "t2code": "-2",
            "rowRange": "20", "lang": "E",
        },
        timeout=20.0,
    )
    items = parse_hkex_filings(payload, code_to_id=code_map)
    missing_syms = [it["symbol"] for it in items if not it.get("instrumentId") and it.get("symbol")]
    if missing_syms:
        resolved = await in_worker(service._resolve_codes_batch, "HK", missing_syms)
        for it in items:
            if not it.get("instrumentId") and it.get("symbol"):
                iid = resolved.get(it["symbol"])
                if iid:
                    it["instrumentId"] = iid
    await in_worker(service.store.upsert_many, items)
    return items


async def refresh_announcements_if_stale(
    service: Any,
    records: list[dict[str, Any]] | None = None,
    *,
    watchlist_only: bool = False,
    ui_language: str | None = None,
    ttl_seconds: float = 120.0,
    wait: bool = False,
    force: bool = False,
) -> bool:
    """Refresh exchange announcements (either watchlist-targeted or market-wide rolling disclosures)."""
    from talyx_sdk.i18n import language as active_language

    from ..network import UI_LANGUAGE

    tasks = []
    effective_lang = ui_language or UI_LANGUAGE.get() or active_language() or "en"
    is_zh = str(effective_lang).lower().startswith("zh")
    if watchlist_only and records:
        for rec in records[:25]:
            venue = str(rec.get("venueId") or "")
            sym = str(rec.get("symbol") or "")
            if venue == "CN" and service._can_refresh(service.eastmoney_filings_url):
                code6 = sym.split(".", 1)[0]
                tasks.append(service._run_refresh(
                    f"em_filing:{code6}", ttl_seconds,
                    lambda c=code6: service.fetch_eastmoney_filings(c), wait=wait, force=force,
                ))
            elif venue == "HK" and service._can_refresh(service.hkex_search_url):
                tasks.append(service._run_refresh(
                    f"hkex:{sym}", ttl_seconds,
                    lambda s=sym: service.fetch_hkex_filings(s), wait=wait, force=force,
                ))
            elif venue == "US" and service._can_refresh(service.sec_submissions_url):
                iid = rec.get("instrumentId")
                tasks.append(service._run_refresh(
                    f"sec:{sym}", max(ttl_seconds, 300.0),
                    lambda s=sym, i=iid: service.fetch_sec_filings(s, i), wait=wait, force=force,
                ))
        if any(rec.get("identityVersion") == 1 for rec in records):
            tasks.append(service._run_refresh(
                "crypto_ann:all", max(ttl_seconds, 300.0),
                service.fetch_crypto_announcements, wait=wait, force=force,
            ))
    else:
        if is_zh and service._can_refresh(service.eastmoney_filings_url):
            tasks.append(service._run_refresh(
                "em_filing:rolling", ttl_seconds,
                lambda: service.fetch_eastmoney_filings(None), wait=wait, force=force,
            ))
        if is_zh and service._can_refresh(service.hkex_search_url):
            tasks.append(service._run_refresh(
                "hkex:rolling", ttl_seconds,
                lambda: service.fetch_hkex_filings(None), wait=wait, force=force,
            ))
        if service._can_refresh(service.sec_current_atom_url):
            tasks.append(service._run_refresh(
                "sec:rolling", max(ttl_seconds, 180.0),
                service.fetch_sec_rolling, wait=wait, force=force,
            ))
        if service._can_refresh(service.binance_ann_url) or service._can_refresh(service.okx_ann_url):
            tasks.append(service._run_refresh(
                "crypto_ann:all", max(ttl_seconds, 300.0),
                service.fetch_crypto_announcements, wait=wait, force=force,
            ))
    if not tasks:
        return False
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return any(r is True for r in results)


async def refresh_instrument_filings_if_stale(
    service: Any, record: dict[str, Any], *, ttl_seconds: float = 900.0, wait: bool = False, force: bool = False
) -> bool:
    """Refresh filings for a single instrument (CN Eastmoney, HK HKEXnews, US SEC EDGAR, Crypto venues)."""
    venue = str(record.get("venueId") or "")
    sym = str(record.get("symbol") or "")
    if not sym:
        return False
    if venue == "CN" and service._can_refresh(service.eastmoney_filings_url):
        code6 = sym.split(".", 1)[0]
        return await service._run_refresh(
            f"em_filing:{code6}", ttl_seconds, lambda c=code6: service.fetch_eastmoney_filings(c),
            wait=wait, force=force,
        )
    if venue == "HK" and service._can_refresh(service.hkex_search_url):
        return await service._run_refresh(
            f"hkex:{sym}", ttl_seconds, lambda s=sym: service.fetch_hkex_filings(s),
            wait=wait, force=force,
        )
    if venue == "US" and service._can_refresh(service.sec_submissions_url):
        iid = record.get("instrumentId")
        return await service._run_refresh(
            f"sec:{sym}", ttl_seconds, lambda s=sym, i=iid: service.fetch_sec_filings(s, i),
            wait=wait, force=force,
        )
    if record.get("identityVersion") == 1 and (service._can_refresh(service.binance_ann_url) or service._can_refresh(service.okx_ann_url)):
        return await service._run_refresh(
            "crypto_ann:all", ttl_seconds, service.fetch_crypto_announcements, wait=wait, force=force,
        )
    return False
