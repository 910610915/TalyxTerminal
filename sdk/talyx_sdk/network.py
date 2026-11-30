"""System proxy, DNS and HTTP transport primitives, without any API's own policy."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from ipaddress import ip_address, ip_network
from typing import Any, TypeVar
from urllib import parse, request
from weakref import WeakKeyDictionary, WeakSet

import aiohttp
from python_socks import ProxyError
from python_socks.async_.asyncio import Proxy
from yarl import URL

from . import network_changes
from .network_changes import (  # noqa: F401  (route_observation re-exported for kernel.platform)
    route_observation,
    system_route_epoch,
)


class NetworkConfigurationError(ValueError):
    """A configured system route cannot be represented; never fall back to direct."""

    code = "network_proxy_unsupported"


class NetworkRouteChanged(Exception):
    """Retire the old transport before retrying with the current system route."""


def _windows_proxy_settings() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            result = {}
            for name in ("AutoConfigURL", "AutoDetect", "ProxyEnable", "ProxyServer", "ProxyOverride"):
                try:
                    result[name] = winreg.QueryValueEx(key, name)[0]
                except FileNotFoundError:
                    pass
            # Windows commonly stores automatic-proxy enable flags only in this
            # binary connection record; URL values can remain after disabling PAC.
            try:
                with winreg.OpenKey(key, "Connections") as connection:
                    data = winreg.QueryValueEx(connection, "DefaultConnectionSettings")[0]
                    if not isinstance(data, bytes) or len(data) < 12:
                        raise NetworkConfigurationError(
                            "Malformed system proxy connection settings"
                        )
                    flags = int.from_bytes(data[8:12], "little")
                    result["AutoDetect"] = bool(flags & 8)
                    result["ProxyEnable"] = bool(flags & 2)
                    if not flags & 4:
                        result.pop("AutoConfigURL", None)
            except FileNotFoundError:
                pass
            return result
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise NetworkConfigurationError("Cannot read system proxy settings") from exc


class UnsupportedProxyScript(NetworkConfigurationError):
    code = "network_pac_unsupported"


@dataclass(frozen=True)
class ProxyRoute:
    proxy: str | None = None
    pac: bool = False

    @property
    def remote_dns_address(self) -> str | None:
        """requests and uv use the socks5h spelling for remote DNS."""
        return self.proxy.replace("socks5://", "socks5h://", 1) if self.proxy else None


def proxy_fingerprint() -> tuple:
    return (tuple(sorted(request.getproxies_environment().items())), tuple(sorted(_windows_proxy_settings().items())))


def _proxy_url(value: str, scheme: str | None = None) -> str:
    try:
        parsed = parse.urlsplit(value if "://" in value else f"{scheme or 'http'}://{value}")
        scheme = scheme or {"socks": "socks5", "socks5h": "socks5"}.get(parsed.scheme, parsed.scheme)
        if (scheme not in {"http", "socks5"} or not parsed.hostname or parsed.username is not None
                or parsed.port == 0 or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or any(character.isspace() for character in value)):
            raise ValueError
        port = ":1080" if scheme == "socks5" and parsed.port is None else ""
        return f"{scheme}://{parsed.netloc}{port}"
    except ValueError:
        # The rejected string may contain credentials.
        raise NetworkConfigurationError("Invalid or authenticated proxy address") from None


def _manual_proxy(settings, scheme):
    by_protocol = {}
    for field in settings.get("ProxyServer", "").strip("; ").split(";"):
        if "=" in field:
            protocol, value = field.split("=", 1)
            by_protocol[protocol.strip().lower()] = value.strip()
        elif field.strip():
            by_protocol["all"] = field.strip()
    if not by_protocol.keys() & {"http", "https", "socks", "all"}:
        raise NetworkConfigurationError("The configured proxy has no HTTP or SOCKS route")
    if raw := by_protocol.get(scheme) or by_protocol.get("all"):
        return _proxy_url(raw)
    if raw := by_protocol.get("socks"):
        return _proxy_url(raw, "socks5")
    return None


def _environment_bypass(target, proxies):
    # urllib handles domain suffixes, ports and "*" but not CIDR entries commonly used in NO_PROXY.
    if request.proxy_bypass_environment(target.netloc, proxies):
        return True
    for entry in proxies.get("no", "").casefold().split(","):
        value = entry.strip()
        if value.startswith("*.") and fnmatchcase(target.hostname, value):
            return True
        if "/" in value:
            try:
                if ip_address(target.hostname) in ip_network(value, strict=False):
                    return True
            except ValueError:
                continue
    return False


def _windows_bypass(target, override):
    host = (target.hostname or "").casefold()
    netloc = (target.netloc or "").casefold()
    host_ip = None
    try:
        host_ip = ip_address(host)
    except ValueError:
        pass
    for pattern in override.casefold().split(";"):
        pattern = pattern.strip()
        if not pattern:
            continue
        if pattern == "<local>" and (("." not in host and ":" not in host) or (host_ip is not None and host_ip.is_loopback)):
            return True
        stripped = pattern.strip("[]")
        if host_ip is not None:
            if "/" in stripped:
                try:
                    if host_ip in ip_network(stripped, strict=False):
                        return True
                except ValueError:
                    pass
            elif stripped == "127.0.0.1" and host_ip.version == 4 and host_ip.is_loopback:
                return True
            else:
                try:
                    if host_ip == ip_address(stripped):
                        return True
                except ValueError:
                    pass
        if pattern in {netloc, host} or stripped == host or fnmatchcase(host, pattern) or fnmatchcase(netloc, pattern):
            return True
    return False


@lru_cache(maxsize=512)
def _pac_route(pac_url, origin, generation):
    """None when Windows has no usable script. Kept, like a route, until the settings or the IP route change or the
    minute turns: a PAC server that starts after TALYX (Clash at sign-in) is picked up within a minute."""
    from .proxy_windows import resolve
    return resolve(pac_url, origin)


def system_route(url: str) -> ProxyRoute:
    """Resolve one destination using environment settings or Windows Internet Settings."""
    target = parse.urlsplit(url)
    target = target._replace(netloc=target.netloc.rsplit("@", 1)[-1].lower())
    scheme = {"ws": "http", "wss": "https"}.get(target.scheme, target.scheme)
    proxies = request.getproxies_environment()
    if proxies.keys() - {"no"}:  # NO_PROXY alone names no proxy; the system settings still decide
        raw = proxies.get(scheme) or proxies.get("all")
        proxy = _proxy_url(raw) if raw else None
        return ProxyRoute(None if _environment_bypass(target, proxies) else proxy)

    settings = _windows_proxy_settings()
    scripts = ([None] if settings.get("AutoDetect") else []) + ([settings["AutoConfigURL"]] if settings.get("AutoConfigURL") else [])
    if scripts:
        origin = parse.urlunsplit((scheme, target.netloc, "/", "", ""))
        generation = (tuple(sorted(settings.items())), system_route_epoch(), int(time.monotonic() // 60))
        for pac in scripts:
            try:
                resolved = _pac_route(pac, origin, generation)
            except UnsupportedProxyScript:
                network_changes.report_pac_failure(origin)
                raise
            if resolved is not None:
                return resolved
    if settings.get("ProxyEnable"):
        proxy = _manual_proxy(settings, scheme)
        return ProxyRoute(None if _windows_bypass(target, settings.get("ProxyOverride", "")) else proxy)
    return ProxyRoute()


def has_unsupported_pac() -> bool:
    for origin in network_changes.pac_failures.copy():
        try:
            system_route(origin)
        except UnsupportedProxyScript:
            return True
        except NetworkConfigurationError:
            pass  # a different configuration error has replaced the PAC fault
        network_changes.pac_failures.discard(origin)
    return False


_T = TypeVar("_T")


async def _route_io(read: Callable[[], _T]) -> _T:
    pending = asyncio.create_task(asyncio.to_thread(read))
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled = True
    result = pending.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def await_network_route(
    operation: Callable[[], Awaitable[_T]],
    fingerprint: tuple,
    *,
    poll_seconds: float = 0.5,
    route_epoch: int | None = None,
) -> _T:
    """Cancel blocked network work when its route changes, including quiet WS feeds."""

    captured_epoch = await _route_io(system_route_epoch) if route_epoch is None else route_epoch
    def check() -> None:
        if proxy_fingerprint() != fingerprint:
            raise NetworkRouteChanged("System proxy changed; reconnecting")
        if captured_epoch is not None and system_route_epoch() != captured_epoch:
            raise NetworkRouteChanged("System IP route changed; reconnecting transport")

    await _route_io(check)
    pending = asyncio.ensure_future(operation())
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=poll_seconds)
            await _route_io(check)
            if done:
                return pending.result()
    finally:
        if not pending.done():
            pending.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pending


async def network_route_events(
    factory: Callable[[], AsyncIterator[_T]],
    fingerprint: tuple,
) -> AsyncIterator[_T]:
    events = factory()
    try:
        epoch = await _route_io(system_route_epoch)
        while True:
            try:
                event = await await_network_route(lambda: anext(events), fingerprint, route_epoch=epoch)
            except StopAsyncIteration:
                return
            yield event
    finally:
        close = getattr(events, "aclose", None)
        if close is not None:
            await close()


# A live WS can keep receiving from the previous node after Windows changes route.
# Keep weak references only; aiohttp still owns and releases each connection.
_transports = WeakKeyDictionary()
_route_generations: WeakKeyDictionary = WeakKeyDictionary()
_BENCHMARK_NET = ip_network("198.18.0.0/15")


def is_public_ip(address: str) -> bool:
    """True only for globally routable unicast IP addresses (blocks loopback, LAN, link-local, and 198.18.0.0/15)."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return False
    if parsed.version == 6 and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if parsed.version == 4 and parsed in _BENCHMARK_NET:
        return False
    return (
        parsed.is_global
        and not parsed.is_private
        and not parsed.is_loopback
        and not parsed.is_link_local
        and not parsed.is_multicast
        and not parsed.is_reserved
        and not parsed.is_unspecified
    )


class _PublicOnlyResolver(aiohttp.ThreadedResolver):
    """DNS resolver that refuses any non-public IP address (including 198.18.0.0/15 fake-IP ranges)."""

    async def resolve(self, host: str, port: int = 0, family: int = 0):
        records = await super().resolve(host, port, family)
        if not records:
            raise OSError(f"Host {host!r} resolved to no public address")
        for record in records:
            if not is_public_ip(record["host"]):
                raise NetworkConfigurationError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
        return records


def retire_network_connections() -> None:
    loop = asyncio.get_running_loop()
    _route_generations[loop] = _route_generations.get(loop, 0) + 1
    for transport in _transports.pop(loop, ()):
        transport.close()


class SystemConnector(aiohttp.TCPConnector):
    """Choose a route per request, including redirects. Route and TLS name are part of the pool key."""

    def __init__(self, *args, public_only: bool = False, **kwargs):
        self.public_only = public_only
        if public_only and "resolver" not in kwargs:
            kwargs["resolver"] = _PublicOnlyResolver()
        super().__init__(*args, **kwargs)

    async def _check_public_target(self, host: str, port: int) -> str:
        try:
            ip_address(host)
        except ValueError:
            records = await self._resolver.resolve(host, port)
            if not records:
                raise NetworkConfigurationError("Public HTTP(S) destination did not resolve") from None
            for record in records:
                if not is_public_ip(str(record["host"])):
                    raise NetworkConfigurationError(
                        "Public HTTP(S) connections cannot target local, private, or reserved addresses"
                    ) from None
            return str(records[0]["host"])
        if not is_public_ip(host):
            raise NetworkConfigurationError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
        return host

    async def connect(self, req, traces, timeout):
        loop = asyncio.get_running_loop()
        generation = _route_generations.get(loop, 0)
        if self.public_only:
            await self._check_public_target(req.host, req.port or (443 if req.is_ssl() else 80))
        # WebReader pins the resolved IP and keeps the original host for routing and TLS.
        target = req.url.with_host(req.server_hostname) if req.server_hostname else req.url
        route = await asyncio.to_thread(system_route, str(target))
        req.proxy = URL(route.proxy) if route.proxy else None
        connection = await super().connect(req, traces, timeout)
        if _route_generations.get(loop, 0) != generation:
            if connection.transport is not None:
                connection.transport.close()
            raise NetworkRouteChanged("System network route changed during connect")
        _transports.setdefault(loop, WeakSet()).add(connection.transport)
        if req.proxy and req.proxy.scheme == "socks5":
            # SOCKS tunnels carry an origin-form HTTP request, unlike HTTP forward proxies.
            req.proxy = None
        return connection

    async def _create_proxy_connection(self, req, traces, timeout):
        checked_ip = None
        if self.public_only:
            checked_ip = await self._check_public_target(req.host, req.port or (443 if req.is_ssl() else 80))
        if req.proxy.scheme != "socks5":
            if self.public_only and checked_ip and checked_ip != req.host:
                orig_url = req.url
                orig_host = req.host
                host_header = orig_host if orig_url.port in (None, 80, 443) else f"{orig_host}:{orig_url.port}"
                req.headers.setdefault("Host", host_header)
                if not req.server_hostname:
                    req.server_hostname = orig_host
                # Pin the validated public IP so the HTTP proxy cannot perform a second unvalidated DNS lookup.
                req.url = orig_url.with_host(checked_ip)
                try:
                    return await super()._create_proxy_connection(req, traces, timeout)
                finally:
                    if req.is_ssl():
                        req.url = orig_url
            return await super()._create_proxy_connection(req, traces, timeout)
        is_literal_ip = False
        try:
            ip_address(req.host)
            is_literal_ip = True
        except ValueError:
            pass
        dial_host = checked_ip if (self.public_only and checked_ip) else req.host
        proxy = Proxy.from_url(str(req.proxy), rdns=not (self.public_only or is_literal_ip))
        try:
            sock = await proxy.connect(dial_host, req.port, timeout=timeout.sock_connect)
        except (ProxyError, OSError) as error:
            raise aiohttp.ClientProxyConnectionError(req.connection_key, OSError(str(error))) from error
        tls = self._get_ssl_context(req)
        try:
            return await self._wrap_existing_connection(
                self._factory, req=req, timeout=timeout, sock=sock, ssl=tls,
                server_hostname=(req.server_hostname or req.host) if tls else None,
            )
        except BaseException:
            sock.close()
            raise


def system_client_session(*, ssl: Any = True, public_only: bool = False, **kwargs) -> aiohttp.ClientSession:
    resolver = _PublicOnlyResolver() if public_only else aiohttp.ThreadedResolver()
    return aiohttp.ClientSession(
        connector=SystemConnector(resolver=resolver, ssl=ssl, use_dns_cache=False, public_only=public_only),
        trust_env=False,
        **kwargs,
    )


def is_aiohttp_transport_error(exc: BaseException) -> bool:
    """True only for failures where reconnecting the public route can help.

    An HTTP/WebSocket 4xx response is an explicit provider decision, not a broken
    transport.  Retrying or rotating it would blur policy rejection into route
    recovery.  Server-side 5xx responses and connection-level aiohttp failures remain
    transient transport errors.
    """

    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status >= 500
    return isinstance(exc, (aiohttp.ClientError, TimeoutError, OSError))
