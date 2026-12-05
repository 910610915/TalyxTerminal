"""Safe HTTP body fetching, SSRF/hostname checks, HTML article extraction, and nav/junk guards."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.network import PublicTargetError, check_public_host_literal

from ..common import MarketError
from ..routing import in_worker
from .common import _HTML_TAG_RE, egress_source_id
from .filings import (
    EASTMONEY_NOTICE_DETAIL_URL,
    SEC_HEADERS,
    _extract_eastmoney_art_code,
    resolve_sec_index_document_url,
)

MAX_EVENT_BODY_BYTES = 10 * 1024 * 1024

_SKIP_TAGS = frozenset({
    "head", "title", "script", "style", "noscript", "svg", "canvas", "iframe", "form",
    "nav", "header", "footer", "aside", "menu", "dialog", "button",
    "select", "option", "template",
})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
})
_BLOCK_TAGS = frozenset({
    "p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre", "dd", "dt",
})
_CHROME_ROLE_VALUES = frozenset({
    "navigation", "banner", "contentinfo", "complementary", "search", "menubar", "menu", "toolbar",
})
_CHROME_ATTR_RE = re.compile(
    r"(?:^|[\s_-])(?:nav|navbar|navigation|subnav|topnav|menubar|mega-?menu|header|site-?header|masthead|"
    r"footer|site-?footer|sidebar|breadcrumb|cookie|consent|modal|popup|social|share|related|recommend|"
    r"promo|advert|ad-slot|copyright|disclaimer|subscribe|newsletter|login|signin|signup|skip-?link|toolbar)(?:$|[\s_-])",
    re.IGNORECASE,
)
_MAIN_ATTR_RE = re.compile(
    r"(?:article[-_]?body|article[-_]?content|story[-_]?body|story[-_]?content|post[-_]?content|"
    r"entry[-_]?content|news[-_]?content|detail[-_]?content|rich[-_]?text|main[-_]?content|js-article)",
    re.IGNORECASE,
)
_NAV_HARD_PHRASES = (
    "skip navigation",
    "skip to main content",
    "skip to content",
    "accessibility statement",
    "client login",
    "enable javascript",
    "javascript is required",
    "please enable cookies",
    "just a moment...",
    "attention required",
    "undeclared automated tool",
    "request rate threshold",
    "403 forbidden",
    "404 not found",
    "郑重声明：东方财富网",
    "郑重声明:东方财富网",
    "本网不保证其真实性",
    "沪icp证",
    "沪icp备",
    "增值电信业务经营许可证",
    "东方财富网发布此信息的目的在于传播更多信息",
)
_NAV_SOFT_PHRASES = (
    "investor relations",
    "privacy policy",
    "cookie policy",
    "terms of use",
    "terms of service",
    "all rights reserved",
    "sign in",
    "log in",
    "create account",
    "contact us",
    "about us",
    "subscribe",
    "newsletter",
    "resources",
    "careers",
    "扫码下载",
    "下载华尔街见闻",
    "登录/注册",
    "关于我们",
    "隐私政策",
    "免责声明",
    "意见反馈",
)
_SENTENCE_END_RE = re.compile(r"[。.!?！？]")


def _is_sec_gov_url(url: str) -> bool:
    """True only when ``url`` is HTTP(S) hosted on sec.gov or a subdomain of sec.gov."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").rstrip(".").casefold()
    return host == "sec.gov" or host.endswith(".sec.gov")


def _is_binary_or_pdf(raw: bytes, content_type: str = "", url: str = "") -> bool:
    """Detect PDF or binary payloads so HTML extraction never caches binary garbage."""
    ct = (content_type or "").lower()
    if "application/pdf" in ct or "application/octet-stream" in ct:
        return True
    if raw.lstrip()[:5] == b"%PDF-":
        return True
    if not raw:
        return False
    sample = raw[:4096]
    nulls = sample.count(0)
    if nulls > 0 and (nulls / len(sample) >= 0.01 or nulls >= 8):
        return True
    if url.lower().split("?", 1)[0].endswith(".pdf") and not sample.lstrip().startswith((b"<", b"{", b"[")):
        return True
    return False


class _ArticleExtractor(HTMLParser):
    """Extract clean article prose while skipping navigation, chrome, and link-heavy boilerplate."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._tag_stack: list[tuple[str, bool]] = []
        self._main_depth = 0
        self._link_depth = 0
        self._block_stack: list[tuple[str, bool, list[str], int, int]] = []
        self._main_blocks: list[str] = []
        self._other_blocks: list[str] = []
        self._div_buf: list[str] = []
        self._div_link_chars = 0
        self._div_in_main = False

    def _flush_div(self) -> None:
        if not self._div_buf:
            return
        text = re.sub(r"\s+", " ", "".join(self._div_buf)).strip()
        link_chars = self._div_link_chars
        in_main = self._div_in_main
        self._div_buf.clear()
        self._div_link_chars = 0
        if len(text) < 20:
            return
        if link_chars / max(len(text), 1) > 0.65 and len(text) < 180:
            return
        if in_main:
            self._main_blocks.append(text)
        else:
            self._other_blocks.append(text)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_stack:
            return
        if tag.lower() == "br":
            if self._block_stack:
                self._block_stack[-1][2].append("\n")
            elif self._div_buf:
                self._div_buf.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t_low = tag.lower()
        if t_low in _VOID_TAGS:
            if not self._skip_stack and t_low == "br":
                if self._block_stack:
                    self._block_stack[-1][2].append("\n")
                elif self._div_buf:
                    self._div_buf.append("\n")
            return
        if self._skip_stack:
            self._skip_stack.append(t_low)
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        role = attr_map.get("role", "").strip().lower()
        cls_id = f"{attr_map.get('class', '')} {attr_map.get('id', '')} {attr_map.get('data-module', '')}".strip()
        is_main_marker = (
            t_low in ("article", "main")
            or role == "main"
            or attr_map.get("itemprop", "").lower() == "articlebody"
            or bool(_MAIN_ATTR_RE.search(cls_id))
        )
        is_chrome = (
            t_low in _SKIP_TAGS
            or role in _CHROME_ROLE_VALUES
            or attr_map.get("aria-hidden", "").lower() == "true"
            or (not is_main_marker and bool(_CHROME_ATTR_RE.search(cls_id)))
        )
        if is_chrome:
            self._flush_div()
            self._skip_stack.append(t_low)
            return
        self._tag_stack.append((t_low, is_main_marker))
        if is_main_marker:
            self._main_depth += 1
        if t_low == "a":
            self._link_depth += 1
        elif t_low in _BLOCK_TAGS:
            self._flush_div()
            self._block_stack.append((t_low, self._main_depth > 0, [], 0, 0))
        elif t_low in ("div", "section", "td", "tr"):
            self._flush_div()
            self._div_in_main = self._main_depth > 0

    def handle_endtag(self, tag: str) -> None:
        t_low = tag.lower()
        if t_low in _VOID_TAGS:
            return
        if self._skip_stack:
            if t_low in self._skip_stack:
                while self._skip_stack:
                    if self._skip_stack.pop() == t_low:
                        break
            return
        if t_low == "a" and self._link_depth > 0:
            self._link_depth -= 1
        if t_low in _BLOCK_TAGS and self._block_stack:
            for idx in range(len(self._block_stack) - 1, -1, -1):
                if self._block_stack[idx][0] == t_low:
                    _, in_main, parts, total_c, link_c = self._block_stack.pop(idx)
                    text = re.sub(r"[ \t]+", " ", "".join(parts))
                    text = re.sub(r"\n{2,}", "\n", text).strip()
                    if text and not (link_c / max(total_c, 1) > 0.65 and total_c < 180):
                        if in_main:
                            self._main_blocks.append(text)
                        else:
                            self._other_blocks.append(text)
                    break
        elif t_low in ("div", "section", "td", "tr"):
            self._flush_div()
        for idx in range(len(self._tag_stack) - 1, -1, -1):
            if self._tag_stack[idx][0] == t_low:
                while len(self._tag_stack) > idx:
                    _, was_main = self._tag_stack.pop()
                    if was_main and self._main_depth > 0:
                        self._main_depth -= 1
                break

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if not data or not data.strip():
            if self._block_stack and data:
                self._block_stack[-1][2].append(" ")
            elif self._div_buf and data:
                self._div_buf.append(" ")
            return
        stripped_len = len(data.strip())
        if self._block_stack:
            tag_name, in_main, parts, total_c, link_c = self._block_stack[-1]
            parts.append(data)
            self._block_stack[-1] = (
                tag_name,
                in_main,
                parts,
                total_c + stripped_len,
                link_c + (stripped_len if self._link_depth > 0 else 0),
            )
        else:
            self._div_buf.append(data)
            if self._link_depth > 0:
                self._div_link_chars += stripped_len

    def result(self) -> str:
        self._flush_div()
        while self._block_stack:
            _, in_main, parts, total_c, link_c = self._block_stack.pop(0)
            text = re.sub(r"[ \t]+", " ", "".join(parts))
            text = re.sub(r"\n{2,}", "\n", text).strip()
            if text and not (link_c / max(total_c, 1) > 0.65 and total_c < 180):
                if in_main:
                    self._main_blocks.append(text)
                else:
                    self._other_blocks.append(text)
        blocks = self._main_blocks if self._main_blocks else self._other_blocks
        deduped: list[str] = []
        for b in blocks:
            if not deduped or deduped[-1] != b:
                deduped.append(b)
        return "\n\n".join(deduped).strip()


def is_nav_or_junk_text(text: str) -> bool:
    """Detect website navigation menus, anti-bot gates, login walls, binary/PDF dumps, and boilerplate."""
    s = (text or "").strip()
    if not s:
        return True
    if s.startswith("%PDF-") or "\x00" in s:
        return True
    low = s.lower()
    if any(phrase in low for phrase in _NAV_HARD_PHRASES):
        return True
    if "document format files" in low and ("filing date" in low or "period of report" in low or "sequence" in low):
        return True
    soft_hits = sum(1 for phrase in _NAV_SOFT_PHRASES if phrase in low)
    if soft_hits >= 3:
        return True
    if soft_hits >= 2 and len(s) < 600:
        return True
    if len(s) >= 180 and not _SENTENCE_END_RE.search(s):
        return True
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(lines) >= 6:
        avg_len = sum(len(ln) for ln in lines) / len(lines)
        if avg_len < 22 and len(_SENTENCE_END_RE.findall(s)) <= 1:
            return True
    return False


def extract_article_text(raw_html: str) -> str | None:
    """Extract readable article text from HTML, returning ``None`` if empty or navigation/junk."""
    if not raw_html or not raw_html.strip():
        return None
    if "<" not in raw_html or ">" not in raw_html:
        plain = re.sub(r"\n{3,}", "\n\n", html.unescape(raw_html).strip())
        return None if is_nav_or_junk_text(plain) else plain
    parser = _ArticleExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
    except (ValueError, AssertionError):
        return None
    extracted = parser.result()
    if not extracted or is_nav_or_junk_text(extracted):
        return None
    return extracted


async def fetch_eastmoney_notice_body(service: Any, art_code: str) -> tuple[str | None, str, str | None]:
    """Fetch real A-share notice text from Eastmoney's notice content JSON API."""
    payload = await service.market.egress.json(
        egress_source_id("eastmoney_filings"),
        service.eastmoney_notice_detail_url,
        params={"art_code": art_code, "client_source": "web", "page_index": "1"},
        timeout=15.0,
    )
    data = (payload or {}).get("data") or {}
    if not isinstance(data, dict):
        return None, "text/plain", None
    attach_url = str(data.get("attach_url") or data.get("attach_url_web") or "").strip() or None
    raw_content = str(data.get("notice_content") or "").strip()
    if raw_content:
        cleaned = html.unescape(_HTML_TAG_RE.sub("\n", raw_content))
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        pdf_only_hint = len(cleaned) < 120 and ("pdf" in cleaned.lower() or "详见附件" in cleaned or "见公告全文" in cleaned)
        if cleaned and not pdf_only_hint and not is_nav_or_junk_text(cleaned):
            return cleaned, "text/plain", attach_url
    if (attach_url and attach_url.lower().split("?", 1)[0].endswith(".pdf")) or str(data.get("attach_type") or "") == "0":
        return None, "application/pdf", attach_url
    return None, "text/plain", attach_url


def _validate_sec_follow_url(primary_url: str, index_url: str, *, public_only: bool) -> None:
    p_parsed = urlsplit(primary_url)
    p_host = p_parsed.hostname or ""
    if p_parsed.scheme not in ("http", "https") or not p_host:
        raise MarketError("invalid_input", t("Refused non-public article URL"))
    if public_only:
        try:
            check_public_host_literal(p_host)
        except PublicTargetError as exc:
            raise MarketError("invalid_input", t("Refused non-public article URL")) from exc
        if not _is_sec_gov_url(primary_url):
            raise MarketError("invalid_input", t("Refused non-public article URL"))
    elif not _is_sec_gov_url(primary_url) and p_parsed.netloc != urlsplit(index_url).netloc:
        raise MarketError("invalid_input", t("Refused non-public article URL"))


async def _fetch_sec_primary_document(
    service: Any, ev: dict[str, Any], decoded: str, index_url: str
) -> tuple[str | None, str, str, bool]:
    primary_url = resolve_sec_index_document_url(decoded, index_url)
    if not primary_url:
        return None, "text/plain", index_url, False
    _validate_sec_follow_url(primary_url, index_url, public_only=service.public_body_only)
    try:
        _s2, raw2, hdr2 = await service.market.egress.request(
            egress_source_id(ev["provider"]),
            primary_url,
            headers=SEC_HEADERS,
            timeout=15.0,
            public_only=service.public_body_only,
            max_bytes=service.max_body_bytes,
        )
        ct2 = str((hdr2 or {}).get("Content-Type") or "")
        if _is_binary_or_pdf(raw2, ct2, primary_url):
            ctype = "application/pdf" if ("pdf" in ct2.lower() or raw2.lstrip()[:5] == b"%PDF-") else "application/octet-stream"
            return None, ctype, index_url, False
        extracted2 = extract_article_text(raw2.decode("utf-8", errors="replace"))
        if extracted2:
            return extracted2, "text/plain", primary_url, True
    except MarketError as exc:
        if exc.code == "invalid_input":
            raise
    except (OSError, TimeoutError):
        pass
    return None, "text/plain", index_url, False


async def _fetch_http_event_body(
    service: Any, ev: dict[str, Any], url: str, fallback: str
) -> tuple[str, str, str, bool]:
    if not url.startswith(("http://", "https://")):
        if service.public_body_only:
            raise MarketError("invalid_input", t("Refused non-public article URL"))
        return fallback, "text/plain", url, False
    if service.public_body_only:
        host = urlsplit(url).hostname or ""
        try:
            check_public_host_literal(host)
        except PublicTargetError as exc:
            raise MarketError("invalid_input", t("Refused non-public article URL")) from exc
    is_sec = ev["provider"] == "sec_edgar" or _is_sec_gov_url(url)
    headers = SEC_HEADERS if is_sec else None
    try:
        _status, raw, resp_headers = await service.market.egress.request(
            egress_source_id(ev["provider"]),
            url,
            headers=headers,
            timeout=15.0,
            public_only=service.public_body_only,
            max_bytes=service.max_body_bytes,
        )
        resp_ct = str((resp_headers or {}).get("Content-Type") or "")
        if _is_binary_or_pdf(raw, resp_ct, url):
            is_pdf = "pdf" in resp_ct.lower() or raw.lstrip()[:5] == b"%PDF-" or url.lower().split("?", 1)[0].endswith(".pdf")
            return fallback, ("application/pdf" if is_pdf else "application/octet-stream"), url, False
        decoded = raw.decode("utf-8", errors="replace")
        if is_sec and (
            "-index.htm" in url.lower()
            or "tablefile" in decoded.lower()
            or "document format files" in decoded.lower()
        ):
            sec_text, sec_ct, sec_url, sec_cache = await _fetch_sec_primary_document(service, ev, decoded, url)
            return (sec_text or fallback), sec_ct, sec_url, sec_cache
        extracted = extract_article_text(decoded)
        if extracted:
            if ev["provider"] == "wscn" and len(extracted) < len(fallback):
                return fallback, "text/plain", url, False
            return extracted, "text/plain", url, True
    except MarketError as exc:
        if exc.code == "invalid_input":
            raise
    except (OSError, TimeoutError):
        pass
    return fallback, "text/plain", url, False


async def read_event_body(service: Any, event_id: str) -> dict[str, Any]:
    """Fetch full text of an event/filing on demand with SSRF checks, HTML extraction, and bounded LRU cache."""
    ev = await in_worker(service.store.get, event_id)
    if ev is None:
        raise ContractError("not_found", t("No event {event_id}", event_id=event_id))
    cached = await in_worker(service.store.get_cached_body, event_id)
    if cached is not None:
        cached_text = (cached.get("text") or "").strip()
        if cached_text and not is_nav_or_junk_text(cached_text):
            return {
                "eventId": event_id,
                "title": ev["title"],
                "url": ev.get("url"),
                "contentType": cached["contentType"],
                "body": cached_text[:18_000],
                "truncated": len(cached_text) > 18_000,
                "cached": True,
            }
        await in_worker(service.store.delete_cached_body, event_id)

    fallback = (ev.get("summary") or "").strip() or (ev.get("title") or "").strip()
    text = fallback
    ctype = "text/plain"
    url = ev.get("url")
    cacheable = False

    # 1. Eastmoney A-share filings: prefer Eastmoney's notice content JSON API over JS-only HTML pages.
    art_code = _extract_eastmoney_art_code(ev) if ev["provider"] == "eastmoney_filings" else None
    use_em_api = bool(
        art_code
        and service._can_refresh(service.eastmoney_notice_detail_url)
        and (
            not url
            or "eastmoney.com" in url.lower()
            or service.eastmoney_notice_detail_url != EASTMONEY_NOTICE_DETAIL_URL
        )
    )
    if use_em_api and art_code:
        try:
            em_text, em_ct, attach_url = await service._fetch_eastmoney_notice_body(art_code)
            if attach_url and not url:
                url = attach_url
            if em_text:
                text, ctype, cacheable = em_text, em_ct, True
            elif em_ct == "application/pdf":
                ctype, cacheable = "application/pdf", False
                if attach_url:
                    url = attach_url
        except (MarketError, OSError, TimeoutError, ValueError):
            cacheable = False

    # 2. General HTTP fetch with strict public_only SSRF validation (initial URL, redirects, and SEC follow).
    if not cacheable and ctype != "application/pdf" and url:
        text, ctype, url, cacheable = await _fetch_http_event_body(service, ev, url, fallback)
    elif not url and fallback:
        cacheable = True

    if cacheable and text and not is_nav_or_junk_text(text):
        await in_worker(service.store.put_cached_body, event_id, text, ctype)
    return {
        "eventId": event_id,
        "title": ev["title"],
        "url": url,
        "contentType": ctype,
        "body": text[:18_000],
        "truncated": len(text) > 18_000,
        "cached": False,
    }
