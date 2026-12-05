"""Flash news, CN live feeds, and RSS/Atom providers and parsers."""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from typing import Any

from ..common import MarketError, now_ns
from ..routing import in_worker
from .common import (
    CRYPTO_RSS_PROVIDERS,
    _parse_iso_or_rfc_dt,
    _parse_shanghai_dt,
    clean_news_text,
    egress_source_id,
)
from .crypto_macro import extract_mainstream_coin

WSCN_LIVES_URL = "https://api-one-wscn.awtmt.com/apiv1/content/lives"
EASTMONEY_LIVE_URL = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
SINA_LIVE_URL = "https://zhibo.sina.com.cn/api/zhibo/feed"
YAHOO_SYMBOL_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"

_CN_FINANCE_KEEP_RE = re.compile(
    r"(?:央行|美联储|联储|利率|降息|加息|通胀|CPI|PPI|GDP|PMI|非农|失业率|关税|贸易|财政|国债|美债|债券|汇率|人民币|美元|日元|欧元|"
    r"股市|A股|港股|美股|指数|上证|深证|创业板|恒生|纳斯达克|标普|道指|收盘|开盘|涨停|跌停|暴涨|暴跌|收涨|收跌|涨超|跌超|"
    r"原油|油价|黄金|白银|铜价|大宗商品|期货|期权|比特币|以太坊|加密|芯片|半导体|AI芯片|算力|财报|营收|净利润|业绩|市值|股价|"
    r"融资|IPO|上市|并购|收购|回购|分红|停产|供应链|产能|出口|进口|投资|基金|券商|银行|交易所|证监会|金融|经济|市场|行情)",
    re.IGNORECASE,
)
_CN_NOISE_RE = re.compile(
    r"(?:\d(?:\.\d)?级地震|震源深度\d|地震台网|余震|台风[“\"']?[\u4e00-\u9fff]{1,4}[”\"']?登陆|气象台发布.{0,8}预警|山体滑坡|泥石流|火山喷发|"
    r"地方选举|市长选举|州长选举|议会补选|议员补选|组建联合政府|轮流担任总理|选区投票|选民登记|地方议会选举|"
    r"娱乐八卦|明星绯闻|官宣恋情|离婚风波|婚变|选秀节目|综艺节目|热播剧|电视剧收视|红毯造型|歌手演唱会|粉丝见面会|"
    r"男足|女足|英超|西甲|意甲|德甲|欧冠|NBA常规赛|CBA常规赛|世界杯小组赛|奥运会金牌|网球公开赛|乒乓球赛|羽毛球赛|"
    r"免费约会产品|约会应用|交友软件|宠物展|美食节)",
    re.IGNORECASE,
)
_CN_BRACKET_TITLE_RE = re.compile(r"^[【\[]([^】\]]{4,140})[】\]]\s*")


def is_cn_non_financial_noise(title: str, summary: str = "") -> bool:
    """True for pure natural-disaster, local-election, entertainment, or sports noise without financial relevance."""
    combined = f"{title} {summary}".strip()
    if not combined:
        return True
    if _CN_FINANCE_KEEP_RE.search(combined):
        return False
    return bool(_CN_NOISE_RE.search(combined))


def _split_cn_flash(text: str, explicit_title: str = "") -> tuple[str, str]:
    """Split a Chinese live flash cleanly into ``(title, summary)`` without mid-sentence/mid-word truncation."""
    body = clean_news_text(text, preserve_newlines=True)
    exp = clean_news_text(explicit_title)
    if exp:
        if exp == body:
            return exp, ""
        m = _CN_BRACKET_TITLE_RE.match(body)
        if m and m.group(1).strip() == exp:
            rest = body[m.end():].strip()
            return exp, rest
        return exp, body

    m = _CN_BRACKET_TITLE_RE.match(body)
    if m:
        headline = m.group(1).strip()
        rest = body[m.end():].strip()
        return headline, rest

    if len(body) <= 180:
        return body, ""

    for punct in ("。", "！", "？", "\n"):
        idx = body.find(punct, 35, 165)
        if idx != -1:
            return body[: idx + 1].strip(), body
    return body, ""


def parse_wscn_lives(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse WallstreetCN ``/apiv1/content/lives`` response."""
    items = ((payload or {}).get("data") or {}).get("items") or []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ext_id = str(item.get("id") or "").strip()
        text = clean_news_text(item.get("content_text") or "", preserve_newlines=True)
        if not text:
            text = clean_news_text(item.get("content") or "", preserve_newlines=True)
        more = clean_news_text(item.get("content_more") or "", preserve_newlines=True)
        if more and more not in text:
            text = f"{text}\n\n{more}" if text else more
        if not ext_id or not text:
            continue
        raw_title = clean_news_text(item.get("title") or "")
        title, summary = _split_cn_flash(text, explicit_title=raw_title)
        if is_cn_non_financial_noise(title, summary):
            continue
        raw_ts = item.get("display_time")
        ts = _parse_iso_or_rfc_dt(str(raw_ts)) if raw_ts not in (None, "", 0) else None
        if ts is None or ts <= 0:
            continue
        score = int(item.get("score") or 1)
        importance = 3 if score >= 3 else 2 if score == 2 else 1
        out.append({
            "kind": "news",
            "provider": "wscn",
            "externalId": ext_id,
            "title": title,
            "summary": summary,
            "importance": importance,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "url": item.get("uri") or (item.get("article") or {}).get("uri"),
            "instrumentId": None,
            "symbol": None,
            "coin": extract_mainstream_coin(title),
            "meta": {"channels": item.get("channels") or [], "score": score},
        })
    return out


def parse_eastmoney_live_news(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney ``getFastNewsList`` response (``em_live_news.txt``)."""
    items = ((payload or {}).get("data") or {}).get("fastNewsList") or []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        raw_title = clean_news_text(item.get("title") or "")
        raw_summary = clean_news_text(item.get("summary") or "", preserve_newlines=True)
        if not code or not (raw_title or raw_summary):
            continue
        title, summary = _split_cn_flash(raw_summary or raw_title, explicit_title=raw_title)
        if is_cn_non_financial_noise(title, summary):
            continue
        ts = _parse_shanghai_dt(str(item.get("showTime") or ""))
        if ts is None:
            continue
        importance = 3 if int(item.get("titleColor") or 0) > 0 else 1
        out.append({
            "kind": "news",
            "provider": "eastmoney_live",
            "externalId": code,
            "title": title,
            "summary": summary,
            "importance": importance,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "url": item.get("url") or None,
            "instrumentId": None,
            "symbol": None,
            "coin": extract_mainstream_coin(title),
            "meta": {"stockList": item.get("stockList") or []},
        })
    return out


def parse_sina_live_news(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Sina ``zhibo`` live feed response (``sina_live_news.txt``) without mid-sentence truncation."""
    items = ((((payload or {}).get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ext_id = str(item.get("id") or "").strip()
        text = clean_news_text(item.get("rich_text") or "", preserve_newlines=True)
        if not ext_id or not text:
            continue
        title, summary = _split_cn_flash(text)
        if is_cn_non_financial_noise(title, summary):
            continue
        ts = _parse_shanghai_dt(str(item.get("create_time") or ""))
        if ts is None:
            continue
        tags = [str(tg.get("name") or "") for tg in (item.get("tag") or []) if isinstance(tg, dict)]
        importance = 3 if any(k in tags for k in ("焦点", "重要", "央行")) else 1
        out.append({
            "kind": "news",
            "provider": "sina_live",
            "externalId": ext_id,
            "title": title,
            "summary": summary,
            "importance": importance,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "url": item.get("docurl") or None,
            "instrumentId": None,
            "symbol": None,
            "coin": extract_mainstream_coin(title),
            "meta": {"tags": tags},
        })
    return out


def parse_rss_feed(xml_text: str, provider: str) -> list[dict[str, Any]]:
    """Parse standard RSS/Atom XML (ChainCatcher, Foresight, CoinDesk, Cointelegraph, The Block, Decrypt, CNBC, Fed)."""
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    except ET.ParseError:
        return []
    out: list[dict[str, Any]] = []
    dc_subject_tag = "{http://purl.org/dc/elements/1.1/}subject"
    entries = root.findall(".//item")
    is_atom = False
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        is_atom = True
    is_crypto_rss = provider in CRYPTO_RSS_PROVIDERS
    for idx, elem in enumerate(entries):
        categories: list[str] = []
        if is_atom:
            ns = "{http://www.w3.org/2005/Atom}"
            raw_title = elem.findtext(f"{ns}title") or ""
            link_el = elem.find(f"{ns}link")
            link = (link_el.attrib.get("href") if link_el is not None else "") or ""
            guid = (elem.findtext(f"{ns}id") or link or f"{idx}").strip()
            pub = (elem.findtext(f"{ns}updated") or elem.findtext(f"{ns}published") or "").strip()
            raw_desc = elem.findtext(f"{ns}summary") or elem.findtext(f"{ns}content") or ""
            for cat_el in elem.findall(f"{ns}category"):
                val = (cat_el.attrib.get("term") or cat_el.attrib.get("label") or cat_el.text or "").strip()
                if val:
                    categories.append(clean_news_text(val))
        else:
            raw_title = elem.findtext("title") or ""
            link = (elem.findtext("link") or "").strip()
            guid = (elem.findtext("guid") or link or f"{idx}").strip()
            pub = (elem.findtext("pubDate") or elem.findtext("{http://purl.org/dc/elements/1.1/}date") or "").strip()
            raw_desc = elem.findtext("description") or ""
            for cat_el in elem.findall("category"):
                val = (cat_el.text or cat_el.attrib.get("term") or "").strip()
                if val:
                    categories.append(clean_news_text(val))
        for subj_el in elem.findall(dc_subject_tag):
            val = (subj_el.text or "").strip()
            if val:
                categories.append(clean_news_text(val))
        clean_title = clean_news_text(raw_title)
        if not clean_title:
            continue
        clean_desc = clean_news_text(raw_desc)[:600]
        if clean_desc == clean_title:
            clean_desc = ""
        if pub:
            ts = _parse_iso_or_rfc_dt(pub)
            if ts is None:
                continue
        else:
            ts = now_ns()
        coin = extract_mainstream_coin(clean_title, categories) if is_crypto_rss else None
        meta: dict[str, Any] = {"rss": True}
        if categories:
            meta["categories"] = categories
        out.append({
            "kind": "news",
            "provider": provider,
            "externalId": guid[:200],
            "title": clean_title,
            "summary": clean_desc,
            "importance": 2 if provider == "fed" else 1,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "url": link or None,
            "instrumentId": None,
            "symbol": None,
            "coin": coin,
            "meta": meta,
        })
    return out


async def fetch_wscn_lives(service: Any, limit: int = 40) -> list[dict[str, Any]]:
    payload = await service.market.egress.json(
        "wscn", service.wscn_lives_url, params={"channel": "global-channel", "limit": str(limit)}, timeout=15.0
    )
    items = parse_wscn_lives(payload)
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_eastmoney_live(service: Any, limit: int = 40) -> list[dict[str, Any]]:
    payload = await service.market.egress.json(
        egress_source_id("eastmoney_live"),
        service.eastmoney_live_url,
        params={"client": "web", "biz": "web_724", "fastColumn": "102", "sortEnd": "", "pageSize": str(limit)},
        timeout=15.0,
    )
    items = parse_eastmoney_live_news(payload)
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_sina_live(service: Any, limit: int = 40) -> list[dict[str, Any]]:
    payload = await service.market.egress.json(
        egress_source_id("sina_live"),
        service.sina_live_url,
        params={"page": "1", "page_size": str(limit), "zhibo_id": "152", "tag_id": "0", "dire": "f", "dpc": "1"},
        timeout=15.0,
    )
    items = parse_sina_live_news(payload)
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_rss(service: Any, url: str, provider: str) -> list[dict[str, Any]]:
    raw = await service.market.egress.bytes(egress_source_id(provider), url, timeout=15.0)
    items = parse_rss_feed(raw.decode("utf-8", errors="replace"), provider)
    await in_worker(service.store.upsert_many, items)
    return items


async def fetch_yahoo_symbol_news(
    service: Any, symbol: str, instrument_id: str | None = None, *, coin: str | None = None
) -> list[dict[str, Any]]:
    """On-demand symbol-specific Yahoo Finance RSS; NEVER called on global refresh or written to global errors."""
    sym = symbol.strip().upper().split(":", 1)[-1]
    if not sym:
        return []
    try:
        raw = await service.market.egress.bytes(
            egress_source_id("yahoo_news"),
            service.yahoo_symbol_rss_url,
            params={"s": sym, "region": "US", "lang": "en-US"},
            timeout=15.0,
        )
    except (MarketError, OSError, TimeoutError, ValueError):
        return []
    items = parse_rss_feed(raw.decode("utf-8", errors="replace"), "yahoo_news")
    coin_tag = coin.strip().upper() if coin and coin.strip() else None
    iid = instrument_id if (instrument_id is not None or coin_tag is not None) else (
        await in_worker(service.market.identity.find_code, "US", sym)
    )
    for it in items:
        it["symbol"] = sym
        it["instrumentId"] = iid
        if coin_tag is not None:
            it["coin"] = coin_tag
    if items:
        await in_worker(service.store.upsert_many, items)
    return items


async def refresh_flashes_if_stale(
    service: Any, ui_language: str = "en", *, ttl_seconds: float = 45.0, wait: bool = False, force: bool = False
) -> bool:
    """Refresh enabled flash news & RSS providers (never global yahoo_news or prnewswire)."""
    switches = await in_worker(service.store.provider_switches, ui_language)
    enabled = [s["id"] for s in switches if s["enabled"]]
    enabled_set = set(enabled)
    for s in switches:
        if not s["enabled"]:
            service._clear_provider_errors(s["id"])
    service._clear_provider_errors("yahoo_news")
    service._clear_provider_errors("prnewswire")

    triggered = False
    tasks = []
    for pid in enabled:
        if pid in ("yahoo_news", "prnewswire"):
            continue
        if pid == "wscn" and service._can_refresh(service.wscn_lives_url):
            tasks.append(service._run_refresh("wscn_lives", ttl_seconds, service.fetch_wscn_lives, wait=wait, force=force))
        elif pid == "eastmoney_live" and service._can_refresh(service.eastmoney_live_url):
            tasks.append(service._run_refresh("eastmoney_live", ttl_seconds, service.fetch_eastmoney_live, wait=wait, force=force))
        elif pid == "sina_live" and service._can_refresh(service.sina_live_url):
            tasks.append(service._run_refresh("sina_live", ttl_seconds, service.fetch_sina_live, wait=wait, force=force))
        elif pid in service.rss_urls and pid in enabled_set and service._can_refresh(service.rss_urls[pid]):
            url = service.rss_urls[pid]
            tasks.append(
                service._run_refresh(
                    f"rss:{pid}",
                    max(ttl_seconds, 120.0),
                    lambda u=url, p=pid: service.fetch_rss(u, p),
                    wait=wait,
                    force=force,
                )
            )
    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        triggered = any(r is True for r in results)
    return triggered
