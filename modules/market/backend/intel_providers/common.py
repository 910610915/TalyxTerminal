"""Shared constants, provider metadata, region maps, and text/time helpers for Market Intel."""

from __future__ import annotations

import hashlib
import html
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import language as active_language

from ..common import NS

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_NY = ZoneInfo("America/New_York")

DEDUP_WINDOW_NS = 15 * 60 * NS
DEDUP_SIMILARITY_THRESHOLD = 0.75
UNLINKED_RETENTION_DAYS = 90
DEFAULT_BODY_CACHE_MAX_BYTES = 50 * 1024 * 1024  # 50 MB bounded cache

# High-SNR flash & media providers with default language enablement.
FLASH_PROVIDERS: list[dict[str, Any]] = [
    {"id": "wscn", "name": "WallstreetCN", "lang": "zh-CN", "category": "flash"},
    {"id": "eastmoney_live", "name": "Eastmoney", "lang": "zh-CN", "category": "flash"},
    {"id": "sina_live", "name": "Sina Finance", "lang": "zh-CN", "category": "flash"},
    {"id": "chaincatcher", "name": "ChainCatcher", "lang": "zh-CN", "category": "crypto_rss"},
    {"id": "foresight", "name": "Foresight News", "lang": "zh-CN", "category": "crypto_rss"},
    {"id": "cnbc", "name": "CNBC", "lang": "en", "category": "rss"},
    {"id": "fed", "name": "Federal Reserve", "lang": "en", "category": "rss"},
    {"id": "coindesk", "name": "CoinDesk", "lang": "en", "category": "crypto_rss"},
    {"id": "cointelegraph", "name": "Cointelegraph", "lang": "en", "category": "crypto_rss"},
    {"id": "theblock", "name": "The Block", "lang": "en", "category": "crypto_rss"},
    {"id": "decrypt", "name": "Decrypt", "lang": "en", "category": "crypto_rss"},
]

CRYPTO_RSS_PROVIDERS: frozenset[str] = frozenset(
    p["id"] for p in FLASH_PROVIDERS if p["category"] == "crypto_rss"
)

DEFAULT_RSS_URLS: dict[str, str] = {
    "cnbc": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "fed": "https://www.federalreserve.gov/feeds/press_all.xml",
    "coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "cointelegraph": "https://cointelegraph.com/rss",
    "theblock": "https://www.theblock.co/rss.xml",
    "decrypt": "https://decrypt.co/feed",
    "chaincatcher": "https://www.chaincatcher.com/rss/clist",
    "foresight": "https://foresightnews.pro/rss",
}

PROVIDER_DISPLAY_NAMES: dict[str, tuple[str, str]] = {
    "wscn": ("WallstreetCN", "华尔街见闻"),
    "wscn_calendar": ("WallstreetCN", "华尔街见闻"),
    "eastmoney_live": ("Eastmoney", "东财快讯"),
    "eastmoney_filings": ("Eastmoney", "东财公告"),
    "eastmoney": ("Eastmoney", "东方财富"),
    "sina_live": ("Sina Finance", "新浪财经"),
    "chaincatcher": ("ChainCatcher", "链捕手"),
    "foresight": ("Foresight News", "Foresight News"),
    "cnbc": ("CNBC", "CNBC"),
    "fed": ("Federal Reserve", "美联储"),
    "coindesk": ("CoinDesk", "CoinDesk"),
    "cointelegraph": ("Cointelegraph", "Cointelegraph"),
    "theblock": ("The Block", "The Block"),
    "decrypt": ("Decrypt", "Decrypt"),
    "sec_edgar": ("SEC", "SEC"),
    "hkexnews": ("HKEXnews", "港交所"),
    "forexfactory": ("ForexFactory", "ForexFactory"),
    "nasdaq_earnings": ("Nasdaq", "纳斯达克财报"),
    "binance_announcements": ("Binance", "币安公告"),
    "okx_announcements": ("OKX", "OKX 公告"),
    "bybit_announcements": ("Bybit", "Bybit 公告"),
    "yahoo_news": ("Yahoo Finance", "雅虎财经"),
}

_EGRESS_SOURCE_MAP: dict[str, str] = {
    "eastmoney_live": "eastmoney",
    "eastmoney_filings": "eastmoney",
    "sina_live": "sina",
    "binance_announcements": "binance",
    "okx_announcements": "okx",
    "bybit_announcements": "bybit",
    "yahoo_news": "yfinance",
    "sec_edgar": "sec",
    "hkexnews": "hkex",
}


def egress_source_id(provider: str) -> str:
    """Map an Intel sub-channel / provider key to Market's registered source ID for per-source egress routing."""
    pid = (provider or "").strip()
    return _EGRESS_SOURCE_MAP.get(pid, pid)


def provider_display_name(provider: str, ui_language: str | None = None) -> str:
    """Return a clean human-readable source name for ``provider``."""
    pid = (provider or "").strip()
    if not pid:
        return ""
    entry = PROVIDER_DISPLAY_NAMES.get(pid)
    if entry is None:
        return pid
    is_zh = (ui_language or active_language()).lower().startswith("zh")
    return entry[1] if is_zh else entry[0]


_WSCN_COUNTRY_MAP: dict[str, tuple[str, str]] = {
    "CH": ("CN", "CNY"),
    "CN": ("CN", "CNY"),
    "US": ("US", "USD"),
    "TE": ("EU", "EUR"),
    "EU": ("EU", "EUR"),
    "JN": ("JP", "JPY"),
    "JP": ("JP", "JPY"),
    "GE": ("DE", "EUR"),
    "DE": ("DE", "EUR"),
    "GB": ("UK", "GBP"),
    "UK": ("UK", "GBP"),
    "FR": ("FR", "EUR"),
    "IT": ("IT", "EUR"),
    "SZ": ("CH", "CHF"),
    "SK": ("KR", "KRW"),
    "KR": ("KR", "KRW"),
    "AU": ("AU", "AUD"),
    "NZ": ("NZ", "NZD"),
    "CA": ("CA", "CAD"),
    "HK": ("HK", "HKD"),
    "IN": ("IN", "INR"),
    "NE": ("NL", "EUR"),
    "NL": ("NL", "EUR"),
    "SP": ("ES", "EUR"),
    "ES": ("ES", "EUR"),
    "VN": ("VN", "VND"),
    "RU": ("RU", "RUB"),
    "BR": ("BR", "BRL"),
    "SG": ("SG", "SGD"),
    "TW": ("TW", "TWD"),
    "MX": ("MX", "MXN"),
    "ZA": ("ZA", "ZAR"),
}

_CCY_TO_COUNTRY: dict[str, str] = {
    "USD": "US",
    "EUR": "EU",
    "GBP": "UK",
    "JPY": "JP",
    "AUD": "AU",
    "CAD": "CA",
    "CHF": "CH",
    "NZD": "NZ",
    "CNY": "CN",
    "CNH": "CN",
    "HKD": "HK",
    "KRW": "KR",
    "INR": "IN",
    "SGD": "SG",
    "TWD": "TW",
    "BRL": "BR",
    "MXN": "MX",
}

_CN_COUNTRY_NAME_MAP: dict[str, tuple[str, str]] = {
    "中国": ("CN", "CNY"),
    "美国": ("US", "USD"),
    "欧元区": ("EU", "EUR"),
    "日本": ("JP", "JPY"),
    "德国": ("DE", "EUR"),
    "英国": ("UK", "GBP"),
    "法国": ("FR", "EUR"),
    "意大利": ("IT", "EUR"),
    "瑞士": ("CH", "CHF"),
    "韩国": ("KR", "KRW"),
    "澳大利亚": ("AU", "AUD"),
    "新西兰": ("NZ", "NZD"),
    "加拿大": ("CA", "CAD"),
    "中国香港": ("HK", "HKD"),
    "香港": ("HK", "HKD"),
    "台湾": ("TW", "TWD"),
    "中国台湾": ("TW", "TWD"),
    "印度": ("IN", "INR"),
    "荷兰": ("NL", "EUR"),
    "西班牙": ("ES", "EUR"),
    "越南": ("VN", "VND"),
}


def _normalize_region(
    raw_country: str | None,
    raw_currency: str | None = None,
    *,
    country_name: str | None = None,
    source: str = "",
) -> tuple[str | None, str | None]:
    """Normalize country and currency codes (e.g. WSCN ``CH``->``CN``, ``TE``->``EU``; FF ``USD``->``US``)."""
    cname = (country_name or "").strip()
    if cname in _CN_COUNTRY_NAME_MAP:
        return _CN_COUNTRY_NAME_MAP[cname]
    code = (raw_country or "").strip().upper()
    ccy = (raw_currency or "").strip().upper()
    if source == "wscn" and code in _WSCN_COUNTRY_MAP:
        return _WSCN_COUNTRY_MAP[code]
    if code in _CCY_TO_COUNTRY:
        return _CCY_TO_COUNTRY[code], code
    if code in _WSCN_COUNTRY_MAP:
        if code == "CH" and ccy == "CHF":
            return "CH", "CHF"
        if code == "CH" and source != "wscn":
            return "CH", ccy or "CHF"
        return _WSCN_COUNTRY_MAP[code]
    if ccy in _CCY_TO_COUNTRY:
        return _CCY_TO_COUNTRY[ccy], ccy
    return (code[:8] or None), (ccy[:8] or None)


_STRIP_TITLE_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_BLOCK_BREAK_RE = re.compile(r"</?(?:p|div|br|li|h[1-6]|tr)\b[^>]*>", re.IGNORECASE)
_EMPTY_STAT_VALUES = frozenset({"", "--", "-", "—", "n/a", "na", "null", "none"})


def clean_news_text(raw: Any, *, preserve_newlines: bool = False) -> str:
    """Strip HTML tags (including entity-encoded ``&lt;p&gt;``) and decode HTML entities (e.g. ``&#x2f;``)."""
    if raw is None:
        return ""
    text = html.unescape(str(raw))
    if preserve_newlines:
        text = _HTML_BLOCK_BREAK_RE.sub("\n", text)
        text = _HTML_TAG_RE.sub("", text)
        text = html.unescape(text)
        text = _HTML_TAG_RE.sub("", text)
        text = re.sub(r"[ \t\r]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
    else:
        text = _HTML_TAG_RE.sub(" ", text)
        text = html.unescape(text)
        text = _HTML_TAG_RE.sub(" ", text)
        text = re.sub(r"\s+", " ", text)
    return text.strip()


def _clean_stat(val: Any) -> str | None:
    """Normalize actual/forecast/previous strings; empty or ``$N/A`` placeholders become ``None``."""
    if val is None:
        return None
    s = str(val).strip()
    if s.lower() in _EMPTY_STAT_VALUES or s.lstrip("$").strip().lower() in _EMPTY_STAT_VALUES:
        return None
    return s


def normalize_title(text: str) -> str:
    """Normalize headline for 3-gram similarity comparison."""
    cleaned = clean_news_text(text)
    cleaned = re.sub(r"^[【\[]+[^】\]]+[】\]]+\s*", "", cleaned.strip())
    cleaned = re.sub(r"[（(][^）)]{1,20}[）)]\s*$", "", cleaned)
    return _STRIP_TITLE_RE.sub("", cleaned.lower())


def title_trigrams(text: str) -> set[str]:
    norm = normalize_title(text)
    if not norm:
        return set()
    if len(norm) < 3:
        return {norm}
    return {norm[i:i + 3] for i in range(len(norm) - 2)}


def title_similarity(a: str, b: str) -> float:
    """Jaccard similarity of normalized character 3-grams in ``[0.0, 1.0]``."""
    ta = title_trigrams(a)
    tb = title_trigrams(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def _stable_id(provider: str, external_id: str) -> str:
    digest = hashlib.sha256(f"{provider}\0{external_id}".encode()).hexdigest()[:16]
    return f"ev_{digest}"


def _parse_shanghai_dt(text: str) -> int | None:
    s = (text or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S:%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:23] if fmt.endswith("%f") else s[:19], fmt).replace(tzinfo=_SHANGHAI)
            return int(dt.astimezone(UTC).timestamp()) * NS
        except ValueError:
            continue
    return None


def _parse_iso_or_rfc_dt(text: str) -> int | None:
    s = (text or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        if val <= 0:
            return None
        if val < 10**11:
            return val * NS
        if val < 10**14:
            return val * 1_000_000
        if val < 10**17:
            return val * 1_000
        return val
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.astimezone(UTC).timestamp()) * NS
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.astimezone(UTC).timestamp()) * NS
    except (ValueError, TypeError):
        return _parse_shanghai_dt(s)
