"""Anonymous bounded HTTP(S) reading, with public DNS targets pinned before each hop."""

from __future__ import annotations

import asyncio
import socket
from urllib.parse import urljoin, urlsplit

import aiohttp
import trafilatura
from talyx_sdk import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.network import (
    NetworkConfigurationError,
    PublicTargetError,
    await_network_route,
    check_public_host_literal,
    classify_proxy_error,
    is_public_ip,
    proxy_fingerprint,
    system_client_session,
    system_route,
)
from yarl import URL

MAX_BYTES = 2 * 1024 * 1024


def _validate_url_parts(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.port not in {None, 80, 443}):
        raise ValueError("Only public HTTP(S) pages on standard ports can be read")
    return parsed


def _public_proxy_target(url):
    """Validate URL syntax and literal host without local DNS so proxies can resolve domains remotely."""
    try:
        parsed = _validate_url_parts(url)
        check_public_host_literal(parsed.hostname)
        return url, parsed.hostname, parsed.netloc
    except ValueError as error:
        raise ContractError("invalid_input", t("The page must resolve to a public HTTP(S) target"), {"field": "url"}) from error


def _has_public_target_error(error: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = error
    while cur is not None and id(cur) not in seen and len(seen) < 8:
        seen.add(id(cur))
        if isinstance(cur, PublicTargetError):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def public_target(url):
    try:
        parsed = _validate_url_parts(url)
        check_public_host_literal(parsed.hostname)
        addresses = await asyncio.get_running_loop().getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        ips = [item[4][0] for item in addresses]
        if not ips or any(not is_public_ip(address) for address in ips):
            raise ValueError("Web reading cannot access local, private or reserved services")
        return str(URL(url).with_host(ips[0])), parsed.hostname, parsed.netloc
    except (ValueError, OSError) as error:
        raise ContractError("invalid_input", t("The page must resolve to a public HTTP(S) target"), {"field": "url"}) from error


class WebReader:
    async def read(self, url):
        fingerprint = proxy_fingerprint()
        async def fetch():
            current = url
            async with system_client_session(timeout=aiohttp.ClientTimeout(total=30),
                    cookie_jar=aiohttp.DummyCookieJar(), public_only=True, proxy_remote_dns=True) as client:
                for hop in range(6):
                    route = await asyncio.to_thread(system_route, current)
                    if route.proxy:
                        # Let the configured proxy perform remote DNS (supports Clash TUN Fake-IP and SOCKS5 rdns).
                        target_url, hostname, host = _public_proxy_target(current)
                    else:
                        target_url, hostname, host = await public_target(current)
                    async with client.get(target_url, headers={"Host": host, "User-Agent": "TALYX-WebReader/1.0"},
                            server_hostname=hostname,
                            allow_redirects=False) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            if hop == 5 or "Location" not in response.headers:
                                raise ContractError("unavailable", t("Page exceeded the redirect limit or omitted its redirect target"),
                                                    execution="failed", effects="may_have_occurred")
                            current = urljoin(current, response.headers["Location"])
                            continue
                        if response.status == 407 and route.proxy:
                            raise ContractError(
                                "network_proxy_error",
                                t("Could not connect through the configured network proxy; check Network settings"),
                                execution="failed",
                                effects="none",
                            )
                        if response.status >= 400:
                            raise ContractError("unavailable", t("The page could not be fetched"), {"status": response.status},
                                                execution="failed", effects="may_have_occurred")
                        content_type = response.content_type
                        if content_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
                            raise ContractError("unsupported", t("Web reading requires an HTML or text response"), {"contentType": content_type},
                                                execution="failed", effects="may_have_occurred")
                        body = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            body.extend(chunk)
                            if len(body) > MAX_BYTES:
                                raise ContractError("invalid_output", t("Page exceeds the web-reading size limit"),
                                                    execution="failed", effects="may_have_occurred")
                        if content_type == "text/plain":
                            text = body.decode(response.charset or "utf-8")
                            title = hostname
                        else:
                            extracted = await asyncio.to_thread(trafilatura.bare_extraction, bytes(body), url=current,
                                include_comments=False, include_tables=True, favor_precision=True, with_metadata=True)
                            if extracted is None or not extracted.text:
                                raise ContractError("unavailable", t("No readable page body; the page may require login or JavaScript"),
                                                    execution="failed", effects="may_have_occurred")
                            text, title = extracted.text, extracted.title or hostname
                        return {"url": current, "title": title, "text": text,
                                "summary": text[:1600], "characters": len(text)}
            raise ContractError("unavailable", t("The page did not produce a readable response"),
                                execution="failed", effects="may_have_occurred")
        try:
            return await await_network_route(fetch, fingerprint)
        except PublicTargetError as error:
            raise ContractError("invalid_input", t("The page must resolve to a public HTTP(S) target"), {"field": "url"}) from error
        except NetworkConfigurationError as error:
            raise ContractError("network_proxy_unsupported", t("The system proxy configuration is unsupported")) from error
        except (aiohttp.ClientError, OSError, TimeoutError, UnicodeError) as error:
            kind = classify_proxy_error(error)
            if kind == "config_error":
                if _has_public_target_error(error):
                    raise ContractError("invalid_input", t("The page must resolve to a public HTTP(S) target"), {"field": "url"}) from error
                raise ContractError("network_proxy_unsupported", t("The system proxy configuration is unsupported")) from error
            if kind in {"proxy_auth_failed", "proxy_unreachable"}:
                raise ContractError("network_proxy_error", t("Could not connect through the configured network proxy; check Network settings"),
                                    execution="failed", effects="none") from error
            raise ContractError("network_error", t("Page reading failed; check the page and network"),
                                execution="unknown", effects="may_have_occurred") from error
