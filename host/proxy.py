"""Platform network proxy policy validation and connectivity probing."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import aiohttp
from talyx_sdk import network
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

PROXY_SETTING_KEYS = frozenset({"proxyMode", "proxyProtocol", "proxyHost", "proxyPort", "proxyUsername"})
PROXY_PASSWORD_SECRET = "network.proxy.password"
PROXY_TEST_PROBES = (
    "https://www.gstatic.com/generate_204",
    "https://cp.cloudflare.com/generate_204",
)


def _proxy_result(
    *,
    ok: bool,
    mode: str,
    route: str | None = None,
    latency_ms: int | None = None,
    status: int | None = None,
    error_code: str | None = None,
    message: str = "",
) -> dict[str, Any]:
    return {
        "ok": ok,
        "mode": mode,
        "route": route,
        "latencyMs": latency_ms,
        "status": status,
        "errorCode": error_code,
        "message": message,
    }


def merge_proxy_inputs(
    current: dict[str, Any],
    stored_password: str | None,
    values: dict[str, Any],
    *,
    require_mode: bool = False,
) -> tuple[network.ProxyPolicy, str | None, bool, dict[str, Any]]:
    """Merge caller-supplied proxy overrides with current settings and return ``(policy, next_password, has_pw_update, raw_fields)``."""
    mode = values["mode"] if require_mode else (current["mode"] if values.get("mode") is None else values["mode"])
    raw_protocol = values.get("protocol")
    protocol = current["protocol"] if raw_protocol is None else raw_protocol
    raw_host = values.get("host")
    host = current["host"] if raw_host is None else (raw_host.strip() if isinstance(raw_host, str) else raw_host)
    raw_port = values.get("port")
    port = current["port"] if raw_port is None else raw_port
    raw_username = values.get("username")
    username = current["username"] if raw_username is None else (
        raw_username.strip() if isinstance(raw_username, str) else raw_username
    )
    clear_password = bool(values.get("clearPassword", False))
    has_password_update = clear_password or ("password" in values and values["password"] is not None)
    if clear_password:
        next_password = None
    elif "password" in values and values["password"] is not None:
        next_password = values["password"] or None
    else:
        next_password = stored_password
    policy = network.validate_proxy_policy(network.ProxyPolicy(
        mode=mode,
        protocol=protocol,
        host=host,
        port=port,
        username=username,
        password=next_password,
    ))
    raw_fields = {"host": host, "port": port, "username": username}
    return policy, next_password, has_password_update, raw_fields


async def probe_proxy_connectivity(
    current: dict[str, Any],
    stored_password: str | None,
    values: dict[str, Any],
    *,
    default_probes: tuple[str, ...] = PROXY_TEST_PROBES,
) -> dict[str, Any]:
    """Validate candidate proxy settings and run an HTTP connectivity probe."""
    raw_mode = values.get("mode")
    fallback_mode = current["mode"] if raw_mode is None else raw_mode
    try:
        policy, _, _, _ = merge_proxy_inputs(current, stored_password, values, require_mode=False)
    except network.NetworkConfigurationError as exc:
        mode_val = fallback_mode if fallback_mode in ("system", "custom", "direct") else "system"
        return _proxy_result(ok=False, mode=mode_val, error_code="config_error", message=str(exc))

    custom_url = values.get("url")
    if custom_url:
        if not isinstance(custom_url, str) or not custom_url.startswith(("http://", "https://")):
            raise ContractError("invalid_input", t("Probe URL must start with http:// or https://"))
        probes = (custom_url,)
    else:
        probes = default_probes

    def resolver(target_url: str) -> network.ProxyRoute:
        return network.resolve_proxy_policy(policy, target_url)

    last_error: dict[str, Any] | None = None
    async with network.system_client_session(
        timeout=aiohttp.ClientTimeout(total=8),
        public_only=bool(custom_url),
        route_resolver=resolver,
    ) as session:
        for probe_url in probes:
            try:
                route = await asyncio.to_thread(resolver, probe_url)
            except network.NetworkConfigurationError as exc:
                return _proxy_result(ok=False, mode=policy.mode, error_code="config_error", message=str(exc))
            route_label = route.proxy or "direct"
            started = time.perf_counter()
            try:
                async with session.get(probe_url, allow_redirects=False) as response:
                    await response.read()
                    if response.status == 407:
                        return _proxy_result(
                            ok=False,
                            mode=policy.mode,
                            route=route.proxy,
                            status=407,
                            error_code="proxy_auth_failed",
                            message=t("Proxy authentication failed. Check username and password."),
                        )
                    latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                    if 200 <= response.status < 400:
                        return _proxy_result(
                            ok=True,
                            mode=policy.mode,
                            route=route_label,
                            latency_ms=latency_ms,
                            status=response.status,
                            message=t("Connected ({ms} ms)", ms=latency_ms),
                        )
                    last_error = _proxy_result(
                        ok=False,
                        mode=policy.mode,
                        route=route_label,
                        latency_ms=latency_ms,
                        status=response.status,
                        error_code="network_error",
                        message=t(
                            "Probe returned HTTP {status} via {route}.",
                            status=response.status,
                            route=route.proxy or t("direct connection"),
                        ),
                    )
                    continue
            except (aiohttp.ClientError, TimeoutError, OSError, network.NetworkConfigurationError) as exc:
                kind = network.classify_proxy_error(exc)
                if kind == "config_error":
                    return _proxy_result(ok=False, mode=policy.mode, route=route.proxy, error_code="config_error", message=str(exc))
                if kind == "proxy_auth_failed":
                    return _proxy_result(
                        ok=False,
                        mode=policy.mode,
                        route=route.proxy,
                        status=407,
                        error_code="proxy_auth_failed",
                        message=t("Proxy authentication failed. Check username and password."),
                    )
                if kind == "proxy_unreachable":
                    return _proxy_result(
                        ok=False,
                        mode=policy.mode,
                        route=route.proxy,
                        error_code="proxy_unreachable",
                        message=t(
                            "Cannot connect to proxy {proxy}. Check that the proxy is running and the port is open.",
                            proxy=route.proxy or "",
                        ),
                    )
                if isinstance(exc, TimeoutError):
                    last_error = _proxy_result(
                        ok=False,
                        mode=policy.mode,
                        route=route_label,
                        error_code="timeout",
                        message=t("Connection timed out via {route}.", route=route.proxy or t("direct connection")),
                    )
                else:
                    last_error = _proxy_result(
                        ok=False,
                        mode=policy.mode,
                        route=route_label,
                        error_code="network_error",
                        message=t("Connection failed via {route}.", route=route.proxy or t("direct connection")),
                    )
    return last_error or _proxy_result(ok=False, mode=policy.mode, error_code="network_error", message=t("Connection failed."))
