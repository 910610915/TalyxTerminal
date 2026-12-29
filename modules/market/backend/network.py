"""Market's only network egress.

Every outbound connection Market makes starts here: aiohttp requests and
WebSockets, ``requests`` sessions handed to libraries, CCXT clients and raw TCP
(Baostock). Each connection reads the user's system proxy at connect time
(``system_route(url)``: the Windows switch decides, a stale ProxyServer with
ProxyEnable=0 is ignored); TUN mode needs nothing. Source failures are mapped to
Market's codes here, so no library exception escapes as ``handler_error``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import requests
import socks
from talyx_sdk import i18n as sdk_i18n
from talyx_sdk.i18n import mark, t
from talyx_sdk.network import (
    NetworkConfigurationError,
    ProxyPolicy,
    ProxyRoute,
    PublicTargetError,
    classify_proxy_error,
    resolve_proxy_policy,
    system_client_session,
    system_route,
    validate_proxy_policy,
)

from .common import NS, MarketError, now_ns

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0 Safari/537.36",
    "Accept": "*/*",
}
DEFAULT_TIMEOUT = 20.0
TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    aiohttp.ClientError,
    OSError,
    TimeoutError,
    NetworkConfigurationError,
)
_TRANSIENT_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    aiohttp.ClientConnectorError,
    aiohttp.ServerDisconnectedError,
    aiohttp.ClientPayloadError,
    ConnectionResetError,
    TimeoutError,
    ssl.SSLError,
)
_RETRYABLE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
_DEFAULT_RETRY_DELAYS: tuple[float, ...] = (0.35, 0.85)


def retry_at_of(headers, default_seconds: float = 60.0) -> int:
    value = headers.get("Retry-After") if headers else None
    if value:
        value = value.strip()
        if value.isdigit():
            return now_ns() + int(value) * NS
        try:
            return int(parsedate_to_datetime(value).timestamp()) * NS
        except (TypeError, ValueError):
            pass
    return now_ns() + int(default_seconds * NS)


# What a refusal means, in words; the request's address and the source's own response stay out of the message.
REFUSED = (402, 403, 451)


UI_LANGUAGE: contextvars.ContextVar[str | None] = contextvars.ContextVar("market_ui_language", default=None)
_LANG_LOCK = threading.Lock()
_LANG_DICTS: dict[tuple[str, str], dict[str, str]] = {}


def active_ui_language(ui_language: str | None = None) -> str:
    if isinstance(ui_language, str) and ui_language in sdk_i18n.LANGUAGES:
        return ui_language
    ctx_lang = UI_LANGUAGE.get()
    if isinstance(ctx_lang, str) and ctx_lang in sdk_i18n.LANGUAGES:
        return ctx_lang
    return sdk_i18n.language()


def _messages_for_lang(lang: str) -> dict[str, str]:
    if lang == sdk_i18n.SOURCE:
        return {}
    path = sdk_i18n._files.get(lang)
    if path is None:
        return {}
    key = (lang, str(Path(path)))
    with _LANG_LOCK:
        cached = _LANG_DICTS.get(key)
        if cached is not None:
            return cached
    messages, _contexts = sdk_i18n.read_dictionary(Path(path))
    with _LANG_LOCK:
        _LANG_DICTS[key] = messages
    return messages


def translate_in(lang: str | None, text: str, /, **params) -> str:
    """Translate ``text`` in ``lang`` (or active context/global language) without mutating global sdk_i18n state."""
    target = active_ui_language(lang)
    if target == sdk_i18n.language() and lang is None and UI_LANGUAGE.get() is None:
        return t(text, **params)
    if target == sdk_i18n.SOURCE:
        return sdk_i18n._fill(text, params)
    messages = _messages_for_lang(target)
    return sdk_i18n._fill(messages.get(text, text), params)


_SOURCE_NAMES: dict[str, str] = {
    "eastmoney": mark("Eastmoney"),
    "eastmoney_live": mark("Eastmoney"),
    "eastmoney_filings": mark("Eastmoney"),
    "tencent": mark("Tencent"),
    "sina": mark("Sina Finance"),
    "sina_live": mark("Sina Finance"),
    "wscn": mark("WallstreetCN"),
    "wscn_calendar": mark("WallstreetCN"),
    "wscn_lives": mark("WallstreetCN"),
    "forexfactory": "ForexFactory",
    "nasdaq_earnings": mark("Nasdaq"),
    "nasdaq_screener": mark("Nasdaq"),
    "yfinance": mark("Yahoo Finance"),
    "yahoo_news": mark("Yahoo Finance"),
    "coingecko": mark("CoinGecko"),
    "coinalyze": "Coinalyze",
    "coinglass": "CoinGlass",
    "dukascopy": "Dukascopy",
    "ib": "IB Gateway",
    "futu": "OpenD",
    "futu_openapi": "Futu OpenAPI",
    "mt5": "MT5",
    "baostock": mark("Baostock"),
    "alpaca": mark("Alpaca"),
    "databento": mark("Databento"),
    "tushare": mark("Tushare Pro"),
    "fugle": mark("Fugle"),
    "twse": mark("TWSE / TPEx"),
    "hkex": mark("HKEX"),
    "hkexnews": mark("HKEX"),
    "sec": "SEC EDGAR",
    "sec_edgar": "SEC EDGAR",
    "sharadar": "Sharadar",
    "nasdaqtrader": "Nasdaq Trader",
    "tardis": "Tardis.dev",
    "sp500_history": mark("S&P 500 member history"),
    "chaincatcher": mark("ChainCatcher"),
    "foresight": "Foresight News",
    "cnbc": "CNBC",
    "fed": mark("Federal Reserve"),
    "coindesk": "CoinDesk",
    "cointelegraph": "Cointelegraph",
    "theblock": "The Block",
    "decrypt": "Decrypt",
}


def source_name(source_id: str, *, ui_language: str | None = None) -> str:
    from .display import place_name
    sid = (source_id or "").strip().lower()
    if sid in _SOURCE_NAMES:
        return translate_in(ui_language, _SOURCE_NAMES[sid])
    return place_name(source_id)


def localize_error(exc: BaseException, *, ui_language: str | None = None) -> str:
    """Format a Market/transport exception dynamically in the active (or requested) UI language."""
    lang = active_ui_language(ui_language)

    def tr(text: str, **params) -> str:
        return translate_in(lang, text, **params)

    if isinstance(exc, MarketError):
        if exc.source_id:
            source = source_name(exc.source_id, ui_language=lang)
            det = exc.details or {}
            reason = det.get("reason")
            if exc.code == "rate_limited":
                return tr(mark("Rate limited"))
            if exc.code == "network_unreachable":
                return tr(mark("No network"))
            if exc.code == "unauthorized":
                return tr(mark("{Source} rejected the key"), Source=source)
            if exc.code == "local_program_off":
                raw_code = det.get("rawCode")
                if raw_code == "mt5_not_found" or exc.message == "mt5_not_found":
                    return tr(mark("MetaTrader 5 installation was not found"))
                if exc.source_id == "mt5" or exc.message == "mt5_not_running":
                    return tr(mark("MetaTrader 5 isn't running. Open it in Sources to load broker symbols."))
            if exc.code == "payment_required":
                return tr(mark("{Source} needs a paid plan"), Source=source)
            if exc.code == "forbidden":
                if reason == "unsubscribed" or exc.status == 402:
                    return tr(mark("{Source} needs a paid plan"), Source=source)
                return tr(mark("{Source} isn't available in your region. Change your proxy, then retry."), Source=source)
            if exc.code == "not_found" and exc.status == 404:
                return tr(mark("{Source} has no data for this symbol"), Source=source)
            if exc.code == "source_unavailable":
                if reason == "proxy_auth_failed":
                    return tr(mark("Proxy authentication failed for {Source}. Check your proxy credentials in Settings → Network."), Source=source)
                if reason == "proxy_unreachable":
                    proxy_lbl = str(det.get("proxy") or "")
                    return (
                        tr(mark("Proxy connection failed for {Source} ({proxy}). Check your local proxy in Settings → Network."), Source=source, proxy=proxy_lbl)
                        if proxy_lbl
                        else tr(mark("Proxy connection failed for {Source}. Check your local proxy in Settings → Network."), Source=source)
                    )
                if det.get("kind") == "config_error":
                    return tr(mark("Invalid proxy configuration for {Source}. Check Settings → Network."), Source=source)
                if reason == "unreadable_json":
                    return tr(mark("{Source} sent data TALYX can't read"), Source=source)
                if exc.status is not None or reason is not None:
                    return tr(mark("Can't reach {Source}. Check your network or proxy."), Source=source)
        else:
            if exc.message == "Empty Swissquote BBO payload":
                return tr(mark("Empty Swissquote BBO payload"))
            if exc.message == "Missing Swissquote prices":
                return tr(mark("Missing Swissquote prices"))
            if exc.message == "Invalid Swissquote bid/ask":
                return tr(mark("Invalid Swissquote bid/ask"))
    msg = str(getattr(exc, "message", exc) or "")
    return msg or tr(mark("Failed to refresh market data"))


def _msg_matches(msg: str, key: str) -> bool:
    """Check whether ``msg`` was formatted from ``key`` in English or any cached locale."""
    if not msg:
        return False
    en_parts = [p.strip() for p in re.split(r"\{[^}]+\}", key) if p.strip()]
    if en_parts and all(part in msg for part in en_parts):
        return True
    for lang in ("zh-CN",):
        loc = _messages_for_lang(lang).get(key)
        if not loc:
            continue
        loc_parts = [p.strip() for p in re.split(r"\{[^}]+\}", loc) if p.strip()]
        if loc_parts and all(part in msg for part in loc_parts):
            return True
    return False


def localize_problem(problem: dict[str, Any], *, ui_language: str | None = None) -> str:
    """Format a persisted or in-flight Problem dict dynamically in the active (or requested) UI language."""
    code = str(problem.get("code") or "")
    source_id = problem.get("sourceId")
    status = problem.get("status")
    msg = str(problem.get("message") or "")
    details: dict[str, Any] = {}
    if code == "local_program_off" and (source_id == "mt5" or msg in ("mt5_not_running", "mt5_not_found")):
        if msg == "mt5_not_found" or _msg_matches(msg, "MetaTrader 5 installation was not found"):
            details["rawCode"] = "mt5_not_found"
        else:
            details["rawCode"] = "mt5_not_running"
    elif _msg_matches(msg, "Proxy authentication failed for {Source}. Check your proxy credentials in Settings → Network."):
        details["reason"] = "proxy_auth_failed"
    elif _msg_matches(msg, "Proxy connection failed for {Source}. Check your local proxy in Settings → Network.") or _msg_matches(
        msg, "Proxy connection failed for {Source} ({proxy}). Check your local proxy in Settings → Network."
    ):
        details["reason"] = "proxy_unreachable"
    elif _msg_matches(msg, "Invalid proxy configuration for {Source}. Check Settings → Network."):
        details["kind"] = "config_error"
    elif _msg_matches(msg, "{Source} sent data TALYX can't read"):
        details["reason"] = "unreadable_json"
    elif _msg_matches(msg, "{Source} needs a paid plan"):
        details["reason"] = "unsubscribed"
    elif _msg_matches(msg, "Can't reach {Source}. Check your network or proxy.") or (
        code == "source_unavailable" and source_id and not msg
    ):
        details["reason"] = "unreachable"
    elif code == "source_unavailable" and msg:
        return msg
    exc = MarketError(
        code or "source_unavailable",
        msg,
        source_id=source_id,
        status=status,
        details=details or None,
    )
    return localize_error(exc, ui_language=ui_language)


_AUTH_400_SOURCES = frozenset({"databento", "alpaca", "sharadar", "tushare"})
_AUTH_400_HINTS = ("auth", "api key", "apikey", "invalid key", "unauthorized", "token", "credential")


def status_error(source_id: str, status: int, body: str, headers=None, url: str | None = None) -> MarketError:
    source = source_name(source_id)
    lower = (body or "").lower()
    details: dict[str, Any] | None = None
    if status in (418, 429):
        return MarketError("rate_limited", t("Rate limited"), source_id=source_id, status=status, retry_at=retry_at_of(headers))
    if status == 401 or (
        status == 400
        and (source_id in _AUTH_400_SOURCES or any(hint in lower for hint in _AUTH_400_HINTS))
    ) or (
        status == 403
        and source_id == "alpaca"
        and "forbidden" in lower
        and "subscription" not in lower
        and "sip" not in lower
    ):
        code, message = "unauthorized", t("{Source} rejected the key", Source=source)
    elif status == 402 or (status == 403 and source_id in _AUTH_400_SOURCES):
        code, message = "forbidden", t("{Source} needs a paid plan", Source=source)
        details = {"reason": "unsubscribed"}
    elif status in (403, 451):
        code, message = "forbidden", t("{Source} isn't available in your region. Change your proxy, then retry.", Source=source)
    elif status == 404:
        code, message = "not_found", t("{Source} has no data for this symbol", Source=source)
    else:
        code, message = "source_unavailable", t("Can't reach {Source}. Check your network or proxy.", Source=source)
    return MarketError(code, message, source_id=source_id, status=status, details=details)


def handshake_status(error) -> int | None:
    """The HTTP status a refused WebSocket handshake answered, if ``error`` is one."""
    return error.status if isinstance(error, aiohttp.WSServerHandshakeError) else None


class Reachability:
    """Tells one source being down from the whole network being down.

    When a source cannot be reached, Market asks whether any other host answers;
    if none does, the failure is the user's network (network_unreachable).
    """

    def __init__(self, probes: Iterable[str] = ("https://www.okx.com/api/v5/public/time",
                                                "https://data-api.binance.vision/api/v3/ping",
                                                "https://query1.finance.yahoo.com/")):
        self.probes = list(probes)
        self._recent_ok: dict[str, float] = {}
        self._verdict: tuple[float, bool] | None = None
        self._lock = asyncio.Lock()

    def succeeded(self, url: str) -> None:
        self._recent_ok[urlsplit(url).netloc] = time.monotonic()

    async def network_up(self, egress: Egress, failed_url: str) -> bool:
        failed = urlsplit(failed_url).netloc
        if any(host != failed and time.monotonic() - at < 5 for host, at in self._recent_ok.items()):
            return True
        async with self._lock:
            if self._verdict and time.monotonic() - self._verdict[0] < 5:
                return self._verdict[1]
            targets = [url for url in self.probes if urlsplit(url).netloc != failed]
            if not targets:
                self._verdict = (time.monotonic(), False)
                return False
            tasks = [asyncio.create_task(egress.probe(url)) for url in targets]
            up = False
            try:
                for fut in asyncio.as_completed(tasks):
                    if await fut:
                        up = True
                        break
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            self._verdict = (time.monotonic(), up)
            return up


class Egress:
    def __init__(self, reachability: Reachability | None = None):
        self._session: aiohttp.ClientSession | None = None
        self._public_session: aiohttp.ClientSession | None = None
        self._source_sessions: dict[str, aiohttp.ClientSession] = {}
        self._public_source_sessions: dict[str, aiohttp.ClientSession] = {}
        self._source_policies: dict[str, ProxyPolicy] = {}
        self._source_ssl: dict[str, Callable[[], Any]] = {}
        self.reachability = reachability or Reachability()
        self._retry_delays: tuple[float, ...] = _DEFAULT_RETRY_DELAYS

    def set_source_policy(self, source_id: str, policy: ProxyPolicy | None) -> None:
        if policy is None or policy.mode == "global":
            self._source_policies.pop(source_id, None)
            return
        validated = validate_proxy_policy(policy)
        self._source_policies[source_id] = validated

    def source_policy(self, source_id: str) -> ProxyPolicy | None:
        return self._source_policies.get(source_id)

    def set_source_ssl(self, source_id: str, ssl_factory: Callable[[], Any] | None) -> None:
        if ssl_factory is None:
            self._source_ssl.pop(source_id, None)
            return
        self._source_ssl[source_id] = ssl_factory

    def source_ssl(self, source_id: str) -> Callable[[], Any] | None:
        return self._source_ssl.get(source_id)

    def _ssl_for(self, source_id: str | None) -> Any:
        factory = self._source_ssl.get(source_id) if source_id else None
        return factory() if factory is not None else True

    def resolve_route(self, source_id: str | None, url: str) -> ProxyRoute:
        policy = self._source_policies.get(source_id) if source_id else None
        if policy is not None:
            return resolve_proxy_policy(policy, url)
        return system_route(url)

    def resolver_for(self, source_id: str) -> Callable[[str], ProxyRoute]:
        return lambda url: self.resolve_route(source_id, url)

    def session(self, source_id: str | None = None, *, public_only: bool = False) -> aiohttp.ClientSession:
        needs_source_session = bool(
            source_id and (source_id in self._source_policies or source_id in self._source_ssl)
        )
        if public_only:
            if needs_source_session and source_id is not None:
                existing = self._public_source_sessions.get(source_id)
                if existing is None or existing.closed:
                    existing = system_client_session(
                        ssl=self._ssl_for(source_id),
                        timeout=aiohttp.ClientTimeout(total=None),
                        public_only=True,
                        route_resolver=self.resolver_for(source_id),
                    )
                    self._public_source_sessions[source_id] = existing
                return existing
            if self._public_session is None or self._public_session.closed:
                self._public_session = system_client_session(
                    timeout=aiohttp.ClientTimeout(total=None),
                    public_only=True,
                )
            return self._public_session
        if needs_source_session and source_id is not None:
            existing = self._source_sessions.get(source_id)
            if existing is None or existing.closed:
                existing = system_client_session(
                    ssl=self._ssl_for(source_id),
                    timeout=aiohttp.ClientTimeout(total=None),
                    route_resolver=self.resolver_for(source_id),
                )
                self._source_sessions[source_id] = existing
            return existing
        if self._session is None or self._session.closed:
            self._session = system_client_session(timeout=aiohttp.ClientTimeout(total=None))
        return self._session

    async def reset_global(self) -> None:
        for attr in ("_session", "_public_session"):
            existing = getattr(self, attr)
            setattr(self, attr, None)
            if existing is not None and not existing.closed:
                await existing.close()
        for mapping in (self._source_sessions, self._public_source_sessions):
            for sid in [k for k in list(mapping) if k not in self._source_policies]:
                existing = mapping.pop(sid, None)
                if existing is not None and not existing.closed:
                    await existing.close()

    async def reset_source(self, source_id: str) -> None:
        for mapping in (self._source_sessions, self._public_source_sessions):
            existing = mapping.pop(source_id, None)
            if existing is not None and not existing.closed:
                await existing.close()

    async def close(self) -> None:
        await self.reset_global()
        for mapping in (self._source_sessions, self._public_source_sessions):
            for existing in list(mapping.values()):
                if not existing.closed:
                    await existing.close()
            mapping.clear()

    async def probe(self, url: str, source_id: str | None = None) -> bool:
        """Whether ``url`` answers at all (any HTTP status counts)."""
        try:
            async with self.session(source_id).get(url, timeout=aiohttp.ClientTimeout(total=4),
                                                   allow_redirects=False) as response:
                await response.read()
                return True
        except (aiohttp.ClientError, OSError, TimeoutError, NetworkConfigurationError):
            return False

    async def transport_failure(self, source_id: str, url: str, exc: BaseException) -> MarketError:
        proxy_kind = classify_proxy_error(exc)
        if proxy_kind == "proxy_auth_failed":
            return MarketError(
                "source_unavailable",
                t("Proxy authentication failed for {Source}. Check your proxy credentials in Settings → Network.", Source=source_name(source_id)),
                source_id=source_id,
                details={"reason": "proxy_auth_failed"},
            )
        if proxy_kind == "proxy_unreachable":
            proxy_label = ""
            try:
                proxy_label = self.resolve_route(source_id, url).proxy or ""
            except NetworkConfigurationError:
                proxy_label = ""
            msg = (
                t("Proxy connection failed for {Source} ({proxy}). Check your local proxy in Settings → Network.", Source=source_name(source_id), proxy=proxy_label)
                if proxy_label
                else t("Proxy connection failed for {Source}. Check your local proxy in Settings → Network.", Source=source_name(source_id))
            )
            return MarketError(
                "source_unavailable",
                msg,
                source_id=source_id,
                details={"reason": "proxy_unreachable", **({"proxy": proxy_label} if proxy_label else {})},
            )
        if proxy_kind == "config_error":
            return MarketError(
                "source_unavailable",
                t("Invalid proxy configuration for {Source}. Check Settings → Network.", Source=source_name(source_id)),
                source_id=source_id,
                details={"reason": str(exc)[:280], "kind": "config_error"},
            )
        words = f"{type(exc).__name__}: {exc}".strip()[:280]
        if await self.reachability.network_up(self, url):
            return MarketError("source_unavailable", t("Can't reach {Source}. Check your network or proxy.", Source=source_name(source_id)), source_id=source_id, details={"reason": words})
        return MarketError("network_unreachable", t("No network"), source_id=source_id, details={"reason": words})

    async def request(self, source_id: str, url: str, *, method: str = "GET", params=None, headers=None,
                      data=None, json_body=None, timeout: float = DEFAULT_TIMEOUT, cookies=None,
                      accept_status: Iterable[int] = (), public_only: bool = False,
                      allow_redirects: bool = True, max_bytes: int | None = None) -> tuple[int, bytes, Any]:
        """One HTTP exchange; non-2xx statuses become Market errors unless accepted."""
        if public_only:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise MarketError(
                    "invalid_input",
                    t("Refused non-public article URL"),
                    source_id=source_id,
                    details={"reason": "non_public_target"},
                )
        can_retry = method.upper() in _RETRYABLE_HTTP_METHODS
        retry_delays = self._retry_delays if can_retry else ()
        attempt = 0
        while True:
            try:
                async with self.session(source_id, public_only=public_only).request(
                    method, url, params=params, headers={**BROWSER_HEADERS, **(headers or {})}, data=data,
                    json=json_body, cookies=cookies, timeout=aiohttp.ClientTimeout(total=timeout),
                    allow_redirects=allow_redirects,
                ) as response:
                    if max_bytes is None:
                        body = await response.read()
                    else:
                        buf = bytearray()
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            if not chunk:
                                continue
                            rem = max_bytes - len(buf)
                            if rem <= 0:
                                break
                            if len(chunk) >= rem:
                                buf.extend(chunk[:rem])
                                break
                            buf.extend(chunk)
                        body = bytes(buf)
                    status, response_headers = response.status, response.headers
                break
            except PublicTargetError as exc:
                raise MarketError(
                    "invalid_input",
                    t("Refused non-public article URL"),
                    source_id=source_id,
                    details={"reason": "non_public_target"},
                ) from exc
            except NetworkConfigurationError as exc:
                raise MarketError(
                    "source_unavailable",
                    t("Invalid proxy configuration for {Source}. Check Settings → Network.", Source=source_name(source_id)),
                    source_id=source_id,
                    details={"reason": str(exc)[:280], "kind": "config_error"},
                ) from exc
            except (aiohttp.ClientError, OSError, TimeoutError, ssl.SSLError) as exc:
                if (
                    attempt < len(retry_delays)
                    and isinstance(exc, _TRANSIENT_TRANSPORT_ERRORS)
                    and not isinstance(exc, ssl.SSLCertVerificationError)
                    and classify_proxy_error(exc) is None
                ):
                    await asyncio.sleep(retry_delays[attempt])
                    attempt += 1
                    continue
                raise await self.transport_failure(source_id, url, exc) from exc
        self.reachability.succeeded(url)
        if status >= 400 and status not in set(accept_status):
            raise status_error(source_id, status, body.decode("utf-8", "replace"), response_headers, url)
        return status, body, response_headers

    @contextlib.asynccontextmanager
    async def stream(self, source_id: str, url: str, *, method: str = "GET", params=None, headers=None,
                     timeout: float = 180.0, accept_status: Iterable[int] = (), chunk_size: int = 256 * 1024):
        """Stream one HTTP response in chunks; non-2xx statuses become Market errors unless accepted."""
        try:
            async with self.session(source_id).request(
                method, url, params=params, headers={**BROWSER_HEADERS, **(headers or {})},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                status, response_headers = response.status, response.headers
                self.reachability.succeeded(url)
                if status >= 400 and status not in set(accept_status):
                    body = await response.read()
                    raise status_error(source_id, status, body.decode("utf-8", "replace"), response_headers, url)

                async def chunks():
                    try:
                        async for chunk in response.content.iter_chunked(chunk_size):
                            if chunk:
                                yield chunk
                    except (aiohttp.ClientError, OSError, TimeoutError, ssl.SSLError) as exc:
                        raise await self.transport_failure(source_id, url, exc) from exc

                yield status, response_headers, chunks()
        except MarketError:
            raise
        except NetworkConfigurationError as exc:
            raise MarketError(
                "source_unavailable",
                t("Invalid proxy configuration for {Source}. Check Settings → Network.", Source=source_name(source_id)),
                source_id=source_id,
                details={"reason": str(exc)[:280], "kind": "config_error"},
            ) from exc
        except (aiohttp.ClientError, OSError, TimeoutError, ssl.SSLError) as exc:
            raise await self.transport_failure(source_id, url, exc) from exc

    async def json(self, source_id: str, url: str, **options) -> Any:
        _status, body, _headers = await self.request(source_id, url, **options)
        try:
            return json.loads(body)
        except ValueError as exc:
            raise MarketError("source_unavailable", t("{Source} sent data TALYX can't read", Source=source_name(source_id)),
                              source_id=source_id, details={"reason": "unreadable_json"}) from exc

    async def bytes(self, source_id: str, url: str, **options) -> bytes:
        return (await self.request(source_id, url, **options))[1]

    async def text(self, source_id: str, url: str, *, encoding: str = "utf-8", **options) -> str:
        return (await self.bytes(source_id, url, **options)).decode(encoding, errors="replace")

    async def websocket(self, source_id: str, url: str, *, heartbeat: float | None = None,
                        headers=None) -> aiohttp.ClientWebSocketResponse:
        try:
            return await self.session(source_id).ws_connect(url, heartbeat=heartbeat,
                                                            headers={**BROWSER_HEADERS, **(headers or {})},
                                                            timeout=aiohttp.ClientWSTimeout(ws_close=5),
                                                            max_msg_size=64 * 1024 * 1024)
        except aiohttp.WSServerHandshakeError as exc:
            raise status_error(source_id, exc.status, exc.message, exc.headers, url) from exc
        except NetworkConfigurationError as exc:
            raise MarketError(
                "source_unavailable",
                t("Invalid proxy configuration for {Source}. Check Settings → Network.", Source=source_name(source_id)),
                source_id=source_id,
                details={"reason": str(exc)[:280], "kind": "config_error"},
            ) from exc
        except (aiohttp.ClientError, OSError, TimeoutError) as exc:
            raise await self.transport_failure(source_id, url, exc) from exc


class _CcxtSession(requests.Session):
    """Choose the synchronous REST route on send, including a redirect to a different host."""

    def __init__(self, route_resolver: Callable[[str], ProxyRoute] | None = None):
        super().__init__()
        self._route_resolver = route_resolver

    def send(self, request, **options):
        route = (self._route_resolver or system_route)(request.url)
        options["proxies"] = {"all": route.remote_dns_address} if route.proxy else {}
        return super().send(request, **options)


BINANCE_SPOT_DATA_API = "https://data-api.binance.vision/api/v3"
# Futures exchangeInfo (with onboardDate) from the main site; fapi/dapi answer 451 in some regions.
BINANCE_FUTURES_CATALOG = {"fapiPublic": "https://www.binance.com/fapi/v1", "dapiPublic": "https://www.binance.com/dapi/v1"}


def ccxt_client(
    exchange_id: str,
    *,
    environment: str = "production",
    pro: bool = False,
    sync: bool = False,
    route_resolver: Callable[[str], ProxyRoute] | None = None,
):
    """A CCXT async (or CCXT Pro) client whose REST goes through the platform exchange queue. ``sync``: a synchronous
    one, for work that runs in a worker thread (loading a venue's market list), through the same queue, fuse and
    proxy (CCXT's synchronous client ignores the system's proxy variables, as ``aiohttp_trust_env`` does here)."""
    from talyx_sdk import rest_fuse

    if sync:
        import ccxt as module
    elif pro:
        import ccxt.pro as module
    else:
        import ccxt.async_support as module
    exchange = getattr(module, exchange_id)
    if pro and exchange_id in ("gate", "bitfinex", "mexc"):
        from .sources.ccxt_live import PRO_EXCHANGES
        exchange = PRO_EXCHANGES[exchange_id]
    options = {"timeout": 20000, "enableRateLimit": False}
    if sync:
        session = _CcxtSession(route_resolver=route_resolver)
        session.trust_env = False
        options["session"] = session
    client = rest_fuse.fused(exchange)(options)
    client._talyx_route_resolver = route_resolver
    if exchange_id == "binance":
        # The spot market-data domains answer where api.binance.com and stream.binance.com are region-blocked.
        client.urls["api"]["public"] = BINANCE_SPOT_DATA_API
        if pro and isinstance(client.urls["api"].get("ws"), dict) and "spot" in client.urls["api"]["ws"]:
            client.urls["api"]["ws"]["spot"] = "wss://data-stream.binance.vision/ws"
            original_is_spot = client.is_spot_url
            client.is_spot_url = lambda ws: urlsplit(ws.url).hostname == "data-stream.binance.vision" or original_is_spot(ws)
    if exchange_id == "okx" and "ws" in client.urls["api"]:
        client.urls["api"]["ws"] = client.urls["api"]["ws"].replace(":8443/", "/")
    if environment != "production":
        if (exchange_id, environment) == ("binance", "demo"):
            client.enable_demo_trading(True)
        elif (exchange_id, environment) == ("gate", "testnet"):
            client.set_sandbox_mode(True)
        else:
            raise MarketError("unsupported", t("{exchange_id} has no {environment} market data", exchange_id=exchange_id, environment=environment), source_id=exchange_id)
        client.options["fetchCurrencies"] = False
    if not sync:
        # Open before Market copies the REST market list: KuCoin needs a running loop even with markets loaded.
        # CCXT owns and closes the routed session built with its TLS context.
        client.own_session = False
        client.open()
        client.session = system_client_session(ssl=client.ssl_context, route_resolver=route_resolver)
        client.own_session = True
    return client


def tcp_reachable(host: str, port: int, timeout: float = 1.5) -> None:
    """Open and immediately close a direct TCP connection to verify a local gateway port is listening."""
    with socket.create_connection((host, port), timeout=timeout):
        pass


_baostock_route_resolver: Callable[[str], ProxyRoute] | None = None


def set_baostock_route_resolver(route_resolver: Callable[[str], ProxyRoute] | None) -> None:
    global _baostock_route_resolver
    _baostock_route_resolver = route_resolver


def open_tcp(
    host: str,
    port: int,
    timeout: float = 15.0,
    *,
    route_resolver: Callable[[str], ProxyRoute] | None = None,
) -> socket.socket:
    """A connected TCP socket to host:port, tunnelled through the configured proxy when one is set.

    Used for libraries speaking raw TCP (Baostock's port 10030): with an HTTP proxy
    the socket is an HTTP CONNECT tunnel; without one it is a direct connection.
    """
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    try:
        route = (route_resolver or _baostock_route_resolver or system_route)(f"https://{authority}")
    except NetworkConfigurationError as exc:
        raise OSError(str(exc)) from exc
    if route.proxy is None:
        return socket.create_connection((host, port), timeout=timeout)
    parts = urlsplit(route.proxy)
    if parts.scheme == "socks5":
        kwargs: dict[str, Any] = {
            "proxy_type": socks.SOCKS5,
            "proxy_addr": parts.hostname,
            "proxy_port": parts.port or 1080,
            "proxy_rdns": True,
        }
        if route.username is not None or route.password is not None:
            kwargs["username"] = route.username or ""
            kwargs["password"] = route.password or ""
        return socks.create_connection((host, port), timeout, **kwargs)
    tunnel = socket.create_connection((parts.hostname, parts.port or 80), timeout)
    try:
        headers = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
        if route.username is not None or route.password is not None:
            token = base64.b64encode(f"{route.username or ''}:{route.password or ''}".encode()).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {token}")
        tunnel.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
        reply = bytearray()
        while not reply.endswith(b"\r\n\r\n"):
            chunk = tunnel.recv(1)
            if not chunk:
                raise OSError(t("Proxy closed the CONNECT tunnel"))
            reply.extend(chunk)
            if len(reply) > 65536:
                raise OSError(t("Proxy refused CONNECT {host}:{port}: {line}", host=host, port=port, line="response headers too large"))
        head = bytes(reply)
        status = head.split(b"\r\n", 1)[0].split()
        if len(status) >= 2 and status[1] == b"407":
            raise OSError(t("Proxy authentication failed"))
        if len(status) < 2 or status[1] != b"200":
            line = head.split(b"\r\n", 1)[0].decode(errors="replace")
            raise OSError(t("Proxy refused CONNECT {host}:{port}: {line}", host=host, port=port, line=line))
        return tunnel
    except BaseException:
        tunnel.close()
        raise


def patch_baostock(route_resolver: Callable[[str], ProxyRoute] | None = None) -> None:
    """Route the Baostock library's one TCP connection through ``open_tcp`` (the proxy tunnel).

    The library opens its socket in ``SocketUtil.connect`` and keeps it in a module
    global; this replaces that method once per process.
    """
    import baostock.common.contants as constants
    import baostock.common.context as context
    import baostock.util.socketutil as socketutil

    if route_resolver is not None:
        set_baostock_route_resolver(route_resolver)
    if getattr(socketutil.SocketUtil.connect, "talyx", False):
        return

    def connect(self, api_key):
        host = constants.BAOSTOCK_VIP_SERVER_IP if str(api_key).startswith("bs-") else constants.BAOSTOCK_SERVER_IP
        connection = open_tcp(host, constants.BAOSTOCK_SERVER_PORT)
        connection.settimeout(120)
        old = getattr(context, "default_socket", None)
        if old is not None:
            with contextlib.suppress(OSError, AttributeError):
                old.close()
        context.default_socket = connection

    connect.talyx = True
    socketutil.SocketUtil.connect = connect
