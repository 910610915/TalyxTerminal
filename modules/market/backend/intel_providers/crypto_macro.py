"""Crypto coin extraction, exchange announcements, and macro country matching."""

from __future__ import annotations

import json
import re
from typing import Any

from talyx_sdk.i18n import t

from ..common import MarketError
from ..routing import in_worker
from .common import (
    _CCY_TO_COUNTRY,
    _normalize_region,
    _parse_iso_or_rfc_dt,
    clean_news_text,
    egress_source_id,
)

BINANCE_ANN_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
OKX_ANN_URL = "https://www.okx.com/api/v5/support/announcements"
BYBIT_ANN_URL = "https://api.bybit.com/v5/announcements/index"

_CRYPTO_TOKEN_RE = re.compile(r"\b([A-Z0-9]{2,15}(?:USDT|USDC|USD|BUSD|PERP|-USDT|-USD)?)\b")

_HEADLINE_COIN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("BCH", re.compile(r"(?<![A-Za-z0-9])(?:bitcoin\s+cash|bch)(?![A-Za-z0-9])|比特币现金", re.IGNORECASE)),
    ("BTC", re.compile(r"(?<![A-Za-z0-9])(?:bitcoin|btc)(?![A-Za-z0-9])|比特币", re.IGNORECASE)),
    ("ETH", re.compile(r"(?<![A-Za-z0-9])(?:ethereum|eth)(?![A-Za-z0-9])|以太坊", re.IGNORECASE)),
    ("SOL", re.compile(r"(?<![A-Za-z0-9])(?:solana|sol)(?![A-Za-z0-9])|索拉纳", re.IGNORECASE)),
    ("BNB", re.compile(r"(?<![A-Za-z0-9])(?:binance\s+coin|bnb)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("XRP", re.compile(r"(?<![A-Za-z0-9])(?:ripple|xrp)(?![A-Za-z0-9])|瑞波币?", re.IGNORECASE)),
    ("DOGE", re.compile(r"(?<![A-Za-z0-9])(?:dogecoin|doge)(?![A-Za-z0-9])|狗狗币", re.IGNORECASE)),
    ("ADA", re.compile(r"(?<![A-Za-z0-9])cardano(?![A-Za-z0-9])", re.IGNORECASE)),
    ("AVAX", re.compile(r"(?<![A-Za-z0-9])(?:avalanche|avax)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("DOT", re.compile(r"(?<![A-Za-z0-9])polkadot(?![A-Za-z0-9])|波卡", re.IGNORECASE)),
    ("TON", re.compile(r"(?<![A-Za-z0-9])toncoin(?![A-Za-z0-9])", re.IGNORECASE)),
    ("TRX", re.compile(r"(?<![A-Za-z0-9])(?:tron|trx)(?![A-Za-z0-9])|波场", re.IGNORECASE)),
    ("SUI", re.compile(r"(?<![A-Za-z0-9])sui(?![A-Za-z0-9])", re.IGNORECASE)),
    ("LTC", re.compile(r"(?<![A-Za-z0-9])(?:litecoin|ltc)(?![A-Za-z0-9])|莱特币", re.IGNORECASE)),
    ("LINK", re.compile(r"(?<![A-Za-z0-9])chainlink(?![A-Za-z0-9])", re.IGNORECASE)),
    ("UNI", re.compile(r"(?<![A-Za-z0-9])uniswap(?![A-Za-z0-9])", re.IGNORECASE)),
    ("NEAR", re.compile(r"(?<![A-Za-z0-9])near\s+protocol(?![A-Za-z0-9])", re.IGNORECASE)),
    ("APT", re.compile(r"(?<![A-Za-z0-9])aptos(?![A-Za-z0-9])", re.IGNORECASE)),
    ("OP", re.compile(r"(?<![A-Za-z0-9])optimism(?![A-Za-z0-9])", re.IGNORECASE)),
    ("ARB", re.compile(r"(?<![A-Za-z0-9])arbitrum(?![A-Za-z0-9])", re.IGNORECASE)),
)

_CATEGORY_COIN_EXACT: dict[str, str] = {
    "btc": "BTC", "bitcoin": "BTC", "比特币": "BTC",
    "eth": "ETH", "ethereum": "ETH", "以太坊": "ETH",
    "sol": "SOL", "solana": "SOL", "索拉纳": "SOL",
    "bnb": "BNB", "binance coin": "BNB",
    "xrp": "XRP", "ripple": "XRP", "瑞波": "XRP", "瑞波币": "XRP",
    "doge": "DOGE", "dogecoin": "DOGE", "狗狗币": "DOGE",
    "ada": "ADA", "cardano": "ADA",
    "avax": "AVAX", "avalanche": "AVAX",
    "dot": "DOT", "polkadot": "DOT", "波卡": "DOT",
    "ton": "TON", "toncoin": "TON",
    "trx": "TRX", "tron": "TRX", "波场": "TRX",
    "sui": "SUI",
    "ltc": "LTC", "litecoin": "LTC", "莱特币": "LTC",
    "bch": "BCH", "bitcoin cash": "BCH", "比特币现金": "BCH",
    "link": "LINK", "chainlink": "LINK",
    "uni": "UNI", "uniswap": "UNI",
    "near": "NEAR", "near protocol": "NEAR",
    "apt": "APT", "aptos": "APT",
    "op": "OP", "optimism": "OP",
    "arb": "ARB", "arbitrum": "ARB",
}


def extract_mainstream_coin(title: str, categories: list[str] | None = None) -> str | None:
    """Extract a high-SNR primary mainstream coin symbol from RSS categories or headline text."""
    for raw_cat in categories or ():
        norm = re.sub(r"\s+", " ", raw_cat.strip()).lower()
        if not norm:
            continue
        exact = _CATEGORY_COIN_EXACT.get(norm)
        if exact:
            return exact
    text = (title or "").strip()
    if not text:
        return None
    best: tuple[int, int, str] | None = None
    for coin, pattern in _HEADLINE_COIN_RULES:
        m = pattern.search(text)
        if m is None:
            continue
        cand = (m.start(), -(m.end() - m.start()), coin)
        if best is None or cand < best:
            best = cand
    return best[2] if best is not None else None


def match_exchange_announcement_coin(
    venue: str, title: str, catalog_tokens: dict[str, tuple[str, str]]
) -> tuple[str | None, str | None, str | None]:
    """Match an exchange announcement title ONLY against exact tokens in that venue's catalog."""
    upper = (title or "").upper()
    for m in re.finditer(r"\b([A-Z0-9]{2,15}[/-][A-Z0-9]{2,10}(?:[-:][A-Z0-9]{2,10})?)\b", upper):
        tok = m.group(1)
        if tok in catalog_tokens:
            coin, iid = catalog_tokens[tok]
            return coin, iid, tok
    for m in _CRYPTO_TOKEN_RE.finditer(upper):
        tok = m.group(1)
        if tok in catalog_tokens:
            coin, iid = catalog_tokens[tok]
            return coin, iid, tok
    return None, None, None


def parse_crypto_exchange_announcements(
    venue: str, payload: dict[str, Any], catalog_tokens: dict[str, tuple[str, str]]
) -> list[dict[str, Any]]:
    """Parse Binance / OKX / Bybit exchange announcements with exact venue catalog matching."""
    v = venue.lower()
    raw_items: list[dict[str, Any]] = []
    if v == "binance":
        catalogs = ((payload or {}).get("data") or {}).get("catalogs") or []
        for cat in catalogs:
            for art in (cat.get("articles") or []):
                raw_items.append({
                    "id": str(art.get("id") or art.get("code") or ""),
                    "title": clean_news_text(art.get("title") or ""),
                    "ts": art.get("releaseDate"),
                    "url": f"https://www.binance.com/en/support/announcement/{art.get('code')}" if art.get("code") else None,
                    "type": cat.get("catalogName") or "Announcement",
                })
    elif v == "okx":
        data = (payload or {}).get("data") or []
        for group in data:
            for art in (group.get("details") or []):
                raw_items.append({
                    "id": str(art.get("url") or art.get("title") or ""),
                    "title": clean_news_text(art.get("title") or ""),
                    "ts": art.get("pTime"),
                    "url": art.get("url"),
                    "type": art.get("annType") or "Announcement",
                })
    elif v == "bybit":
        items = ((payload or {}).get("result") or {}).get("list") or []
        for art in items:
            raw_items.append({
                "id": str(art.get("url") or art.get("title") or ""),
                "title": clean_news_text(art.get("title") or ""),
                "ts": art.get("dateTimestamp") or art.get("publishTime"),
                "url": art.get("url"),
                "type": (art.get("type") or {}).get("title") if isinstance(art.get("type"), dict) else "Announcement",
            })

    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not item["id"] or not item["title"]:
            continue
        coin, inst_id, tok = match_exchange_announcement_coin(v, item["title"], catalog_tokens)
        ts = _parse_iso_or_rfc_dt(str(item["ts"])) if item["ts"] not in (None, "") else None
        if ts is None:
            continue
        out.append({
            "kind": "filing",
            "provider": f"{v}_announcements",
            "externalId": item["id"][:200],
            "title": item["title"],
            "summary": "",
            "country": "CRYPTO",
            "currency": "USD",
            "importance": 2 if coin else 1,
            "eventTimeNs": ts,
            "publishedAtNs": ts,
            "instrumentId": inst_id,
            "symbol": tok,
            "coin": coin,
            "url": item["url"],
            "meta": {"venue": v, "filingType": item["type"]},
        })
    return out


def venue_catalog_tokens(market: Any, venue: str) -> dict[str, tuple[str, str]]:
    """Build exact token -> (coin_base, instrument_id) lookup from Market's venue catalog."""
    db = market.identity.db()
    rows = db.execute(
        "SELECT id, code, record FROM instruments WHERE market = ? AND merged_into IS NULL AND active = 1",
        (venue.lower(),),
    ).fetchall()
    tokens: dict[str, tuple[str, str]] = {}
    for iid, code, raw_rec in rows:
        try:
            rec = json.loads(raw_rec) if isinstance(raw_rec, str) else {}
        except json.JSONDecodeError:
            rec = {}
        base = rec.get("baseAsset") or rec.get("base")
        symbol = rec.get("symbol") or code
        if not base or not symbol:
            continue
        coin = str(base).upper()
        sym = str(symbol).upper()
        tokens[sym] = (coin, iid)
        pair = sym.split(":", 1)[0]
        tokens[pair] = (coin, iid)
        disp = str(rec.get("displaySymbol") or "").upper()
        if disp:
            tokens[disp] = (coin, iid)
        for candidate in (pair, disp):
            if "/" in candidate:
                b, q = candidate.split("/", 1)
                tokens[f"{b}{q}"] = (coin, iid)
                tokens[f"{b}-{q}"] = (coin, iid)
                tokens[f"{b}-{q}-SWAP"] = (coin, iid)
    return tokens


async def fetch_crypto_announcements(service: Any, venues: list[str] | None = None) -> list[dict[str, Any]]:
    target_venues = list(venues or ("binance", "okx", "bybit"))
    all_items: list[dict[str, Any]] = []
    attempted = 0
    succeeded = 0
    last_exc: BaseException | None = None
    for venue in target_venues:
        try:
            if venue == "binance" and service._can_refresh(service.binance_ann_url):
                attempted += 1
                payload = await service.market.egress.json(
                    egress_source_id("binance_announcements"),
                    service.binance_ann_url,
                    params={"type": "1", "pageNo": "1", "pageSize": "15"},
                    timeout=15.0,
                )
            elif venue == "okx" and service._can_refresh(service.okx_ann_url):
                attempted += 1
                payload = await service.market.egress.json(
                    egress_source_id("okx_announcements"),
                    service.okx_ann_url,
                    params={"page": "1"},
                    timeout=15.0,
                )
            elif venue == "bybit" and service._can_refresh(service.bybit_ann_url):
                attempted += 1
                payload = await service.market.egress.json(
                    egress_source_id("bybit_announcements"),
                    service.bybit_ann_url,
                    params={"locale": "en-US", "limit": "15"},
                    timeout=15.0,
                )
            else:
                continue
            tokens = await in_worker(service.venue_catalog_tokens, venue)
            items = parse_crypto_exchange_announcements(venue, payload, tokens)
            all_items.extend(items)
            succeeded += 1
        except (MarketError, OSError, TimeoutError, ValueError) as exc:
            last_exc = exc
            continue
    if attempted > 0 and succeeded == 0:
        if isinstance(last_exc, MarketError):
            raise last_exc
        raise MarketError(
            "source_unavailable",
            t("All crypto announcement sources failed"),
        ) from last_exc
    if all_items:
        await in_worker(service.store.upsert_many, all_items)
    return all_items


def macro_countries_for_records(records: list[dict[str, Any]]) -> set[str] | None:
    """Map target instrument records to relevant macro economies."""
    if not records:
        return None
    allowed: set[str] = set()
    for rec in records:
        venue = str(rec.get("venueId") or "").upper()
        asset = str(rec.get("assetClass") or "").lower()
        cc = str(rec.get("countryCode") or "").upper()
        ccy = str(rec.get("currency") or "").upper()
        sym = str(rec.get("symbol") or "").upper()
        base = str(rec.get("base") or "").upper()
        quote = str(rec.get("quote") or "").upper()

        if venue == "CN" or cc == "CN" or ccy == "CNY" or sym.endswith((".SH", ".SZ", ".BJ")):
            allowed.update(("CN", "US"))
        elif venue == "HK" or cc == "HK" or ccy == "HKD" or sym.endswith(".HK"):
            allowed.update(("CN", "HK", "US"))
        elif venue == "TW" or cc == "TW" or ccy == "TWD" or sym.endswith((".TW", ".TWO")):
            allowed.update(("TW", "US"))
        elif (
            asset in ("crypto", "precious_metal")
            or rec.get("identityVersion") == 1
            or base in ("XAU", "XAG")
            or any(tok in sym for tok in ("XAU", "XAG", "BTC", "ETH"))
        ):
            allowed.add("US")
        elif asset == "fx" or venue == "FX" or sym.endswith("=X"):
            pair = sym.split(":", 1)[-1].replace("=X", "").replace("/", "").replace("-", "")
            c1 = base or (pair[:3] if len(pair) == 6 else "")
            c2 = quote or (pair[3:6] if len(pair) == 6 else "")
            if c1 in ("XAU", "XAG"):
                allowed.add("US")
            else:
                for leg in (c1, c2):
                    if leg in _CCY_TO_COUNTRY:
                        allowed.add(_CCY_TO_COUNTRY[leg])
                if not allowed:
                    allowed.add("US")
        else:
            allowed.add("US")
    return allowed or {"US"}


def event_matches_countries(ev: dict[str, Any], allowed_countries: set[str] | None) -> bool:
    if allowed_countries is None:
        return True
    meta = ev.get("meta") or {}
    country, currency = _normalize_region(
        ev.get("country"),
        ev.get("currency"),
        country_name=meta.get("countryName"),
        source="wscn" if ev.get("provider") == "wscn_calendar" else "",
    )
    if country and country in allowed_countries:
        return True
    if currency and _CCY_TO_COUNTRY.get(currency) in allowed_countries:
        return True
    if not country and not currency:
        title = str(ev.get("title") or "")
        if "US" in allowed_countries and re.search(r"\b(?:US|U\.S\.|FOMC|Fed|Non-?Farm|ISM)\b|美国|美联储", title, re.IGNORECASE):
            return True
        if "CN" in allowed_countries and re.search(r"\b(?:CN|China|PBOC)\b|中国|央行", title, re.IGNORECASE):
            return True
        if "HK" in allowed_countries and re.search(r"\b(?:HK|Hong\s+Kong)\b|香港", title, re.IGNORECASE):
            return True
        if "TW" in allowed_countries and re.search(r"\b(?:TW|Taiwan|CBC)\b|台湾|台灣", title, re.IGNORECASE):
            return True
    return False
