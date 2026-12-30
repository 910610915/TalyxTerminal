"""System proxy, DNS and HTTP transport primitives, without any API's own policy."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import re
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import lru_cache
from ipaddress import IPv4Address, ip_address, ip_network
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


class PublicTargetError(NetworkConfigurationError):
    """A public-only HTTP(S) destination resolved to or named a non-public host."""

    code = "invalid_input"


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
class ProxyPolicy:
    """Platform or per-source outbound proxy policy. Password is never included in repr."""

    mode: str = "system"  # "system" | "custom" | "direct"
    protocol: str = "http"  # "http" | "socks5"
    host: str = ""
    port: int | None = None
    username: str = ""
    password: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ProxyRoute:
    proxy: str | None = None
    pac: bool = False
    username: str | None = None
    password: str | None = field(default=None, repr=False)

    @property
    def remote_dns_address(self) -> str | None:
        """requests and uv use the socks5h spelling for remote DNS."""
        if not self.proxy:
            return None
        base = self.proxy.replace("socks5://", "socks5h://", 1)
        if self.username is not None or self.password is not None:
            parts = parse.urlsplit(base)
            user = parse.quote(self.username or "", safe="")
            pwd = parse.quote(self.password or "", safe="")
            return f"{parts.scheme}://{user}:{pwd}@{parts.netloc}"
        return base

    @property
    def auth_url(self) -> str | None:
        """Proxy URL with optional embedded credentials (for httpx/curl), never logged."""
        if not self.proxy:
            return None
        if self.username is not None or self.password is not None:
            parts = parse.urlsplit(self.proxy)
            user = parse.quote(self.username or "", safe="")
            pwd = parse.quote(self.password or "", safe="")
            return f"{parts.scheme}://{user}:{pwd}@{parts.netloc}"
        return self.proxy


_policy_lock = threading.Lock()
_global_policy: ProxyPolicy = ProxyPolicy()
_global_policy_error: str | None = None
_policy_version: int = 0


def normalize_proxy_policy(policy: ProxyPolicy | dict[str, Any] | None) -> ProxyPolicy:
    if policy is None:
        return ProxyPolicy()
    if isinstance(policy, ProxyPolicy):
        return policy
    mode = str(policy.get("mode") or "system").strip().lower()
    protocol = str(policy.get("protocol") or "http").strip().lower()
    if protocol in ("socks", "socks5h"):
        protocol = "socks5"
    host = str(policy.get("host") or "").strip()
    raw_port = policy.get("port")
    port: int | None
    if raw_port is None or raw_port == "":
        port = None
    elif isinstance(raw_port, bool):
        raise NetworkConfigurationError("Invalid custom proxy port")
    else:
        try:
            port = int(raw_port)
        except (TypeError, ValueError) as exc:
            raise NetworkConfigurationError("Invalid custom proxy port") from exc
    username = str(policy.get("username") or "").strip()
    raw_password = policy.get("password")
    password = str(raw_password) if raw_password not in (None, "") else None
    return ProxyPolicy(
        mode=mode,
        protocol=protocol,
        host=host,
        port=port,
        username=username,
        password=password,
    )


def validate_proxy_policy(policy: ProxyPolicy) -> ProxyPolicy:
    if policy.mode not in ("system", "custom", "direct"):
        raise NetworkConfigurationError(f"Unsupported proxy mode: {policy.mode}")
    if policy.mode != "custom":
        return policy
    if policy.protocol not in ("http", "socks5"):
        raise NetworkConfigurationError("Proxy protocol must be http or socks5")
    host = policy.host.strip()
    if (
        not host
        or any(ch.isspace() for ch in host)
        or any(ch in host for ch in ("/", "?", "#", "@", "\\"))
        or "://" in host
    ):
        raise NetworkConfigurationError("Invalid custom proxy host")
    # Validate host syntax (either IP literal or hostname without port suffix unless bracketed IPv6).
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    is_ip = False
    try:
        ip_address(bare)
        is_ip = True
    except ValueError:
        if ":" in host:
            raise NetworkConfigurationError("Custom proxy host must not include a port") from None
    if policy.port is None or isinstance(policy.port, bool) or not (1 <= policy.port <= 65535):
        raise NetworkConfigurationError("Custom proxy port must be between 1 and 65535")
    formatted_host = f"[{bare}]" if (is_ip and ":" in bare) else bare
    return ProxyPolicy(
        mode="custom",
        protocol=policy.protocol,
        host=formatted_host,
        port=policy.port,
        username=policy.username.strip(),
        password=policy.password,
    )


def get_global_proxy_policy() -> ProxyPolicy:
    with _policy_lock:
        return _global_policy


def set_global_proxy_policy(policy: ProxyPolicy | dict[str, Any] | None) -> ProxyPolicy:
    global _global_policy, _global_policy_error, _policy_version
    normalized = normalize_proxy_policy(policy)
    if normalized.mode == "custom":
        normalized = validate_proxy_policy(normalized)
    elif normalized.mode not in ("system", "direct"):
        raise NetworkConfigurationError(f"Unsupported proxy mode: {normalized.mode}")
    with _policy_lock:
        _global_policy = normalized
        _global_policy_error = None
        _policy_version += 1
        return _global_policy


def set_global_proxy_policy_error(message: str) -> None:
    """Enter fail-closed error state when a broadcast or stored proxy policy is invalid."""
    global _global_policy_error, _policy_version
    with _policy_lock:
        _global_policy_error = message or "Invalid global proxy configuration"
        _policy_version += 1


def proxy_policy_version() -> int:
    with _policy_lock:
        return _policy_version


def _macos_proxy_settings() -> dict[str, Any]:
    if sys.platform != "darwin":
        return {}
    from .proxy_macos import read_proxy_settings

    return read_proxy_settings()


def _freeze_proxy_settings(settings: dict[str, Any]) -> tuple:
    frozen = []
    for key, value in sorted(settings.items()):
        if isinstance(value, list):
            frozen.append((key, tuple(value)))
        elif isinstance(value, dict):
            frozen.append((key, _freeze_proxy_settings(value)))
        else:
            frozen.append((key, value))
    return tuple(frozen)


def proxy_fingerprint() -> tuple:
    with _policy_lock:
        policy = _global_policy
        policy_error = _global_policy_error
        version = _policy_version
    if policy_error is not None:
        return ("error", version, policy_error)
    if policy.mode == "direct":
        return ("direct", version)
    if policy.mode == "custom":
        return ("custom", version, policy.protocol, policy.host, policy.port, policy.username, bool(policy.password))
    return (
        "system",
        version,
        tuple(sorted(request.getproxies_environment().items())),
        _freeze_proxy_settings(_windows_proxy_settings()),
        _freeze_proxy_settings(_macos_proxy_settings()),
    )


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
    for entry in settings.get("ProxyServer", "").strip("; ").split(";"):
        if "=" in entry:
            protocol, value = entry.split("=", 1)
            by_protocol[protocol.strip().lower()] = value.strip()
        elif entry.strip():
            by_protocol["all"] = entry.strip()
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


@lru_cache(maxsize=512)
def _macos_pac_route(pac_url, pac_script, auto_discover, origin, generation):
    """Evaluate a macOS PAC URL, inline PAC script, or CFNetwork WPAD route for one origin."""
    from . import proxy_macos

    attempted_urls: list[str] = []
    if pac_url or pac_script:
        if pac_url and not pac_script:
            attempted_urls.append(pac_url)
        resolved = proxy_macos.resolve_pac(pac_url, pac_script, origin)
        if resolved is not None:
            return resolved
    if auto_discover:
        return proxy_macos.resolve_cfnetwork_url(origin, skip_pac_urls=tuple(attempted_urls))
    return None


def _os_system_route(url: str) -> ProxyRoute:
    """Resolve one destination using environment settings, Windows Internet Settings, or macOS SystemConfiguration."""
    target = parse.urlsplit(url)
    target = target._replace(netloc=target.netloc.rsplit("@", 1)[-1].lower())
    scheme = {"ws": "http", "wss": "https"}.get(target.scheme, target.scheme)
    proxies = request.getproxies_environment()
    if proxies.keys() - {"no"}:  # NO_PROXY alone names no proxy; the system settings still decide
        raw = proxies.get(scheme) or proxies.get("all")
        proxy = _proxy_url(raw) if raw else None
        return ProxyRoute(None if _environment_bypass(target, proxies) else proxy)

    settings = _windows_proxy_settings()
    if settings:
        scripts = ([None] if settings.get("AutoDetect") else []) + ([settings["AutoConfigURL"]] if settings.get("AutoConfigURL") else [])
        if scripts:
            origin = parse.urlunsplit((scheme, target.netloc, "/", "", ""))
            generation = (_freeze_proxy_settings(settings), system_route_epoch(), int(time.monotonic() // 60))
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

    mac_settings = _macos_proxy_settings()
    if mac_settings:
        from . import proxy_macos

        pac_enabled = bool(mac_settings.get("ProxyAutoConfigEnable"))
        pac_url = str(mac_settings.get("ProxyAutoConfigURLString") or "") if pac_enabled else ""
        pac_script = str(mac_settings.get("ProxyAutoConfigJavaScript") or "") if pac_enabled else ""
        auto_discover = bool(mac_settings.get("ProxyAutoDiscoveryEnable"))
        if pac_url or pac_script or auto_discover:
            origin = parse.urlunsplit((scheme, target.netloc, "/", "", ""))
            generation = (_freeze_proxy_settings(mac_settings), system_route_epoch(), int(time.monotonic() // 60))
            try:
                resolved = _macos_pac_route(pac_url or None, pac_script or None, auto_discover, origin, generation)
            except UnsupportedProxyScript:
                network_changes.report_pac_failure(origin)
                raise
            if resolved is not None:
                return resolved
        return proxy_macos.resolve_manual_route(target, scheme, mac_settings)
    return ProxyRoute()


def resolve_proxy_policy(policy: ProxyPolicy, url: str) -> ProxyRoute:
    """Resolve one destination according to an explicit proxy policy. Never falls back to direct on invalid custom config."""
    if policy.mode == "direct":
        return ProxyRoute()
    if policy.mode == "system":
        return _os_system_route(url)
    if policy.mode == "custom":
        validated = validate_proxy_policy(policy)
        proxy_url = f"{validated.protocol}://{validated.host}:{validated.port}"
        has_auth = bool(validated.username) or (validated.password is not None and validated.password != "")
        return ProxyRoute(
            proxy=proxy_url,
            username=validated.username if has_auth else None,
            password=(validated.password or "") if has_auth else None,
        )
    raise NetworkConfigurationError(f"Unsupported proxy mode: {policy.mode}")


def system_route(url: str) -> ProxyRoute:
    """Resolve one destination using the platform's active global proxy policy (defaults to OS/system proxy)."""
    with _policy_lock:
        policy = _global_policy
        policy_error = _global_policy_error
    if policy_error is not None:
        raise NetworkConfigurationError(policy_error)
    return resolve_proxy_policy(policy, url)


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
_RESOLVING_PROXY: contextvars.ContextVar[bool] = contextvars.ContextVar("_talyx_resolving_proxy", default=False)
_BENCHMARK_NET = ip_network("198.18.0.0/15")
_NAT64_NET = ip_network("64:ff9b::/96")
_RESERVED_LOCAL_HOSTS = frozenset({"localhost", "local", "lan", "internal", "home.arpa"})
_RESERVED_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")


def is_public_ip(address: str) -> bool:
    """True only for globally routable unicast IP addresses (blocks loopback, LAN, link-local, NAT64-private, and 198.18.0.0/15)."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return False
    if parsed.version == 6:
        if parsed.scope_id is not None:
            return False
        if parsed.ipv4_mapped is not None:
            parsed = parsed.ipv4_mapped
        elif parsed in _NAT64_NET:
            parsed = IPv4Address(int(parsed) & 0xFFFFFFFF)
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


def check_public_host_literal(host: str) -> bool:
    """Validate literal host without local DNS. Returns True if host is a canonical public IP, False if public domain."""
    raw = (host or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
    normalized = (raw[:-1] if raw.endswith(".") else raw).casefold()
    if not normalized:
        raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
    bracketed = normalized.startswith("[") and normalized.endswith("]")
    bare = normalized[1:-1] if bracketed else normalized
    if not bare or "%" in bare:
        raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
    try:
        parsed = ip_address(bare)
    except ValueError:
        if bracketed:
            raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses") from None
    else:
        if bracketed and parsed.version != 6:
            raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
        if not is_public_ip(bare):
            raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
        return True
    # Reject non-canonical IPv4 literals accepted by inet_aton (shorthand, integer, hex, octal).
    try:
        socket.inet_aton(bare)
    except OSError:
        pass
    else:
        raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
    labels = bare.split(".")
    # Reject single-label hostnames, empty labels, reserved local suffixes, and numeric/hex/octal IP-like forms.
    if (
        len(labels) < 2
        or any(not label for label in labels)
        or bare in _RESERVED_LOCAL_HOSTS
        or any(bare.endswith(suffix) for suffix in _RESERVED_LOCAL_SUFFIXES)
        or _NUMERIC_LABEL_RE.match(labels[-1]) is not None
        or all(_NUMERIC_LABEL_RE.match(label) is not None for label in labels)
    ):
        raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
    return False


_check_public_host_literal = check_public_host_literal


class _PublicOnlyResolver(aiohttp.ThreadedResolver):
    """DNS resolver that refuses any non-public IP address (including 198.18.0.0/15 fake-IP ranges)."""

    async def resolve(self, host: str, port: int = 0, family: int = 0):
        records = await super().resolve(host, port, family)
        if not records:
            raise OSError(f"Host {host!r} resolved to no public address")
        for record in records:
            if not is_public_ip(record["host"]):
                raise PublicTargetError("Public HTTP(S) connections cannot target local, private, or reserved addresses")
        return records


def retire_network_connections() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _route_generations[loop] = _route_generations.get(loop, 0) + 1
    for transport in _transports.pop(loop, ()):
        transport.close()


class SystemConnector(aiohttp.TCPConnector):
    """Choose a route per request, including redirects. Route and TLS name are part of the pool key."""

    def __init__(
        self,
        *args,
        public_only: bool = False,
        proxy_remote_dns: bool = False,
        route_resolver: Callable[[str], ProxyRoute] | None = None,
        **kwargs,
    ):
        self.public_only = public_only
        self.proxy_remote_dns = proxy_remote_dns
        self._route_resolver = route_resolver
        self._checked_targets: dict[int, tuple[str, int, str]] = {}
        self._proxy_resolver = aiohttp.ThreadedResolver()
        if public_only and "resolver" not in kwargs:
            kwargs["resolver"] = _PublicOnlyResolver()
        super().__init__(*args, **kwargs)

    async def close(self, *, abort_ssl: bool = False) -> None:
        try:
            await super().close(abort_ssl=abort_ssl)
        finally:
            await self._proxy_resolver.close()

    async def _resolve_host(self, host: str, port: int, traces=None):
        if _RESOLVING_PROXY.get():
            if aiohttp.helpers.is_ip_address(host):
                return await super()._resolve_host(host, port, traces)
            if self._closed:
                raise aiohttp.ClientConnectionError("Connector is closed")
            return await self._proxy_resolver.resolve(host, port, family=self._family)
        return await super()._resolve_host(host, port, traces)

    async def _check_public_target(self, host: str, port: int) -> str:
        if _check_public_host_literal(host):
            return host
        records = await self._resolver.resolve(host, port)
        if not records:
            raise PublicTargetError("Public HTTP(S) destination did not resolve")
        for record in records:
            if not is_public_ip(str(record["host"])):
                raise PublicTargetError(
                    "Public HTTP(S) connections cannot target local, private, or reserved addresses"
                )
        return str(records[0]["host"])

    async def connect(self, req, traces, timeout):
        loop = asyncio.get_running_loop()
        generation = _route_generations.get(loop, 0)
        # WebReader pins the resolved IP and keeps the original host for routing and TLS.
        target = req.url.with_host(req.server_hostname) if req.server_hostname else req.url
        resolver = self._route_resolver or system_route
        route = await asyncio.to_thread(resolver, str(target))
        target_port = req.port or (443 if req.is_ssl() else 80)
        req_id = id(req)
        if self.public_only:
            if route.proxy and self.proxy_remote_dns:
                _check_public_host_literal(req.host)
            else:
                checked_ip = await self._check_public_target(req.host, target_port)
                self._checked_targets[req_id] = (req.host, target_port, checked_ip)
        try:
            req.proxy = URL(route.proxy) if route.proxy else None
            if route.proxy and (route.username is not None or route.password is not None):
                req.proxy_auth = aiohttp.BasicAuth(route.username or "", route.password or "")
            else:
                req.proxy_auth = None
            connection = await super().connect(req, traces, timeout)
        finally:
            self._checked_targets.pop(req_id, None)
        if _route_generations.get(loop, 0) != generation:
            if connection.transport is not None:
                connection.transport.close()
            raise NetworkRouteChanged("System network route changed during connect")
        if connection.transport is not None:
            _transports.setdefault(loop, WeakSet()).add(connection.transport)
        if req.proxy and req.proxy.scheme == "socks5":
            # SOCKS tunnels carry an origin-form HTTP request, unlike HTTP forward proxies.
            req.proxy = None
            req.proxy_auth = None
        return connection

    async def _pin_proxy_target(self, req, target_port: int) -> str | None:
        """Resolve and pin a proxied destination IP when proxy-side DNS cannot be trusted."""
        if not self.public_only:
            return None
        if self.proxy_remote_dns:
            _check_public_host_literal(req.host)
            return None
        cached = self._checked_targets.get(id(req))
        if cached is not None and cached[0] == req.host and cached[1] == target_port:
            return cached[2]
        return await self._check_public_target(req.host, target_port)

    async def _create_proxy_connection(self, req, traces, timeout):
        target_port = req.port or (443 if req.is_ssl() else 80)
        checked_ip = await self._pin_proxy_target(req, target_port)
        if req.proxy.scheme != "socks5":
            proxy_token = _RESOLVING_PROXY.set(True)
            try:
                if checked_ip and checked_ip != req.host:
                    orig_url = req.url
                    orig_host = req.host
                    default_port = 443 if req.is_ssl() else 80
                    host_header = orig_host if orig_url.port in (None, default_port) else f"{orig_host}:{orig_url.port}"
                    req.headers.setdefault("Host", host_header)
                    if not req.server_hostname:
                        req.server_hostname = orig_host
                    # Pin the validated IP so the HTTP proxy cannot perform a second unvalidated DNS lookup.
                    req.url = orig_url.with_host(checked_ip)
                    try:
                        return await super()._create_proxy_connection(req, traces, timeout)
                    finally:
                        if req.is_ssl():
                            req.url = orig_url
                return await super()._create_proxy_connection(req, traces, timeout)
            finally:
                _RESOLVING_PROXY.reset(proxy_token)
        is_literal_ip = False
        try:
            ip_address(req.host)
            is_literal_ip = True
        except ValueError:
            pass
        dial_host = checked_ip or req.host
        proxy_auth = getattr(req, "proxy_auth", None)
        proxy_url = req.proxy
        if proxy_auth and (proxy_auth.login or proxy_auth.password):
            proxy_url = proxy_url.with_user(proxy_auth.login or "").with_password(proxy_auth.password or "")
        use_rdns = False if (checked_ip or is_literal_ip) else (not self.public_only or self.proxy_remote_dns)
        proxy = Proxy.from_url(
            str(proxy_url),
            rdns=use_rdns,
        )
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


def system_client_session(
    *,
    ssl: Any = True,
    public_only: bool = False,
    proxy_remote_dns: bool = False,
    route_resolver: Callable[[str], ProxyRoute] | None = None,
    **kwargs,
) -> aiohttp.ClientSession:
    resolver = _PublicOnlyResolver() if public_only else aiohttp.ThreadedResolver()
    return aiohttp.ClientSession(
        connector=SystemConnector(
            resolver=resolver,
            ssl=ssl,
            use_dns_cache=False,
            public_only=public_only,
            proxy_remote_dns=proxy_remote_dns,
            route_resolver=route_resolver,
        ),
        trust_env=False,
        **kwargs,
    )


_PROXY_AUTH_RE = re.compile(
    r"(?<!:)\b407\b|authentication|auth\s+failed|proxy\s+auth|username|password|invalid credentials",
    re.IGNORECASE,
)


def classify_proxy_error(exc: BaseException) -> str | None:
    """Return 'proxy_auth_failed', 'proxy_unreachable', 'config_error', or None for non-proxy errors."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(seen) < 6:
        seen.add(id(cur))
        if isinstance(cur, NetworkConfigurationError):
            return "config_error"
        if isinstance(cur, aiohttp.ClientHttpProxyError):
            return "proxy_auth_failed" if cur.status == 407 else "proxy_unreachable"
        if isinstance(cur, aiohttp.ClientProxyConnectionError):
            cause = cur.__cause__ or cur.os_error
            text = f"{cur} {cause or ''}"
            if _PROXY_AUTH_RE.search(text):
                return "proxy_auth_failed"
            return "proxy_unreachable"
        if isinstance(cur, ProxyError):
            if _PROXY_AUTH_RE.search(str(cur)):
                return "proxy_auth_failed"
            return "proxy_unreachable"
        cur = cur.__cause__ or cur.__context__
    return None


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
