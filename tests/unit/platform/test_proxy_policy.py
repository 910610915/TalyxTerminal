"""Platform global network proxy policy, Host Secrets storage, fail-closed propagation,
and SystemConnector SSRF/DNS hardening tests."""

from __future__ import annotations

import asyncio
import base64
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import network as sdk_network

from host.app import Host, HostConfig
from host.secrets import MemorySecrets


class LocalHttpTarget:
    """Minimal local HTTP server returning 204/200 for proxy tests."""

    def __init__(self, body: bytes = b'{"ok":true}', status: int = 200):
        self.body = body
        self.status = status
        self.requests: list[str] = []
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = (await reader.readline()).decode("latin-1")
            if line:
                self.requests.append(line.strip())
            while True:
                hdr = await reader.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            resp = (
                f"HTTP/1.1 {self.status} OK\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(self.body)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode() + self.body
            writer.write(resp)
            await writer.drain()
        finally:
            writer.close()

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


class LocalHttpProxy:
    """Local HTTP forward + CONNECT proxy with optional Basic auth."""

    def __init__(self, *, required_auth: tuple[str, str] | None = None):
        self.required_auth = required_auth
        self.seen_targets: list[str] = []
        self.seen_auth_headers: list[str | None] = []
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    def _check_auth(self, headers: dict[str, str]) -> bool:
        if self.required_auth is None:
            return True
        auth = headers.get("proxy-authorization")
        expected_token = base64.b64encode(
            f"{self.required_auth[0]}:{self.required_auth[1]}".encode()
        ).decode("ascii")
        return auth == f"Basic {expected_token}"

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            first = (await reader.readline()).decode("latin-1").strip()
            if not first:
                return
            parts = first.split()
            method, target = parts[0], parts[1]
            headers: dict[str, str] = {}
            while True:
                raw = await reader.readline()
                if not raw or raw in (b"\r\n", b"\n"):
                    break
                name, _, val = raw.decode("latin-1").partition(":")
                headers[name.strip().lower()] = val.strip()
            self.seen_targets.append(f"{method} {target}")
            self.seen_auth_headers.append(headers.get("proxy-authorization"))
            if not self._check_auth(headers):
                writer.write(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="test"\r\n'
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return
            if method.upper() == "CONNECT":
                host, _, port_s = target.rpartition(":")
                up_r, up_w = await asyncio.open_connection(host, int(port_s))
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()

                async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                    try:
                        while chunk := await src.read(4096):
                            dst.write(chunk)
                            await dst.drain()
                    except OSError:
                        pass
                    finally:
                        dst.close()

                await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer), return_exceptions=True)
                return

            from urllib.parse import urlsplit

            parsed = urlsplit(target)
            up_r, up_w = await asyncio.open_connection(parsed.hostname or "127.0.0.1", parsed.port or 80)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            up_w.write(f"{method} {path} HTTP/1.1\r\nHost: {parsed.netloc}\r\nConnection: close\r\n\r\n".encode())
            await up_w.drain()
            while chunk := await up_r.read(4096):
                writer.write(chunk)
                await writer.drain()
            up_w.close()
        finally:
            writer.close()

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


def closed_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _reset_global_policy():
    sdk_network.set_global_proxy_policy(None)
    yield
    sdk_network.set_global_proxy_policy(None)


def test_global_proxy_policy_resolution_and_credential_safety(monkeypatch):
    monkeypatch.setattr(sdk_network, "_windows_proxy_settings", lambda: {"ProxyEnable": 1, "ProxyServer": "127.0.0.1:8888"})
    monkeypatch.setattr(sdk_network.request, "getproxies_environment", lambda: {})

    assert sdk_network.get_global_proxy_policy().mode == "system"
    assert sdk_network.system_route("https://example.com").proxy == "http://127.0.0.1:8888"

    sdk_network.set_global_proxy_policy({"mode": "direct"})
    assert sdk_network.system_route("https://example.com").proxy is None

    sdk_network.set_global_proxy_policy(
        {
            "mode": "custom",
            "protocol": "socks5",
            "host": "127.0.0.1",
            "port": 10808,
            "username": "alice",
            "password": "super-secret-password",
        }
    )
    route = sdk_network.system_route("https://example.com")
    assert route.proxy == "socks5://127.0.0.1:10808"
    assert "super-secret-password" not in repr(route)
    assert "super-secret-password" not in repr(sdk_network.get_global_proxy_policy())
    assert route.remote_dns_address == "socks5h://alice:super-secret-password@127.0.0.1:10808"

    with pytest.raises(sdk_network.NetworkConfigurationError):
        sdk_network.set_global_proxy_policy({"mode": "custom", "protocol": "http", "host": "", "port": 7890})
    with pytest.raises(sdk_network.NetworkConfigurationError):
        sdk_network.set_global_proxy_policy({"mode": "custom", "protocol": "http", "host": "127.0.0.1", "port": 70000})


@pytest.mark.slow
def test_host_proxy_configure_secrets_broadcast_and_test_proxy(tmp_path: Path, monkeypatch):
    import host.app as host_app

    async def scenario():
        target = LocalHttpTarget()
        proxy_open = LocalHttpProxy()
        proxy_auth = LocalHttpProxy(required_auth=("trader", "s3cr3t!"))
        target_port = await target.start()
        open_port = await proxy_open.start()
        auth_port = await proxy_auth.start()
        closed_port = closed_local_port()
        probe_url = f"http://127.0.0.1:{target_port}/probe"
        monkeypatch.setattr(host_app, "PROXY_TEST_PROBES", (probe_url,))

        secrets_store = MemorySecrets()
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                secrets_store=secrets_store,
                only=set(),
            )
        )

        delivered: list[tuple[dict, bytes]] = []
        fake_endpoint = SimpleNamespace(deliver=lambda env, body=b"": delivered.append((env, body)))
        fake_proc = SimpleNamespace(module_id="market", endpoint=fake_endpoint)
        host.supervisor.processes["market"] = fake_proc
        host.on_module_connected(fake_proc)
        assert len(delivered) == 1 and delivered[0][0]["t"] == "network_policy"

        try:
            view = await host.configure_proxy(
                {
                    "mode": "custom",
                    "protocol": "http",
                    "host": "127.0.0.1",
                    "port": auth_port,
                    "username": "trader",
                    "password": "s3cr3t!",
                }
            )
            assert view == {
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": auth_port,
                "username": "trader",
                "passwordConfigured": True,
            }
            raw_settings = (tmp_path / "data" / "platform" / "settings.json").read_text(encoding="utf-8")
            assert "s3cr3t!" not in raw_settings
            assert host.secrets.read("platform", "network.proxy.password") == "s3cr3t!"
            assert len(delivered) >= 2 and delivered[-1][0]["t"] == "network_policy"

            ok_res = await host.test_proxy({})
            assert ok_res["ok"] is True
            assert ok_res["route"] == f"http://127.0.0.1:{auth_port}"
            assert ok_res["latencyMs"] >= 1
            assert len(proxy_auth.seen_targets) == 1

            bad_auth = await host.test_proxy({"password": "wrong-password-xyz"})
            assert bad_auth["ok"] is False
            assert bad_auth["errorCode"] == "proxy_auth_failed"
            assert "wrong-password-xyz" not in bad_auth["message"]
            assert len(target.requests) == 1

            closed_res = await host.test_proxy(
                {
                    "mode": "custom",
                    "protocol": "http",
                    "host": "127.0.0.1",
                    "port": closed_port,
                    "clearPassword": True,
                }
            )
            assert closed_res["ok"] is False
            assert closed_res["errorCode"] == "proxy_unreachable"
            assert len(target.requests) == 1

            open_res = await host.test_proxy(
                {
                    "mode": "custom",
                    "protocol": "http",
                    "host": "127.0.0.1",
                    "port": open_port,
                    "username": "",
                    "clearPassword": True,
                }
            )
            assert open_res["ok"] is True
            assert len(proxy_open.seen_targets) == 1

            cleared = await host.configure_proxy({"mode": "direct", "clearPassword": True})
            assert cleared["mode"] == "direct"
            assert cleared["passwordConfigured"] is False
            assert host.secrets.read("platform", "network.proxy.password") is None
        finally:
            await proxy_open.stop()
            await proxy_auth.stop()
            await target.stop()

    asyncio.run(scenario())


def test_global_proxy_change_wakes_await_network_route():
    async def scenario():
        fp = sdk_network.proxy_fingerprint()

        async def operation():
            await asyncio.sleep(0.02)
            sdk_network.set_global_proxy_policy({"mode": "direct"})
            await asyncio.Event().wait()

        with pytest.raises(sdk_network.NetworkRouteChanged):
            await sdk_network.await_network_route(operation, fp, poll_seconds=0.01)

    asyncio.run(scenario())


@pytest.mark.slow
def test_host_proxy_settings_write_validation_atomic_secrets_and_test_proxy_hardening(tmp_path: Path, monkeypatch):
    """platform.settings.write validates proxy policy; configure_proxy never half-writes secrets;
    test_proxy requires 200 <= status < 400 and enforces public_only=True on custom URLs."""
    from aiohttp import web
    from talyx_sdk import ContractError

    import host.app as host_app

    async def scenario():
        status_box = {"code": 204}
        app = web.Application()

        async def handle_probe(_request):
            return web.Response(status=status_box["code"], text="probe")

        app.router.add_get("/probe", handle_probe)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        probe_url = f"http://127.0.0.1:{port}/probe"
        monkeypatch.setattr(host_app, "PROXY_TEST_PROBES", (probe_url,))

        secrets_store = MemorySecrets()
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                secrets_store=secrets_store,
                only=set(),
            )
        )
        delivered: list[tuple[dict, bytes]] = []

        async def _noop_stop():
            return None

        fake_proc = SimpleNamespace(
            module_id="market",
            endpoint=SimpleNamespace(deliver=lambda env, body=b"": delivered.append((env, body))),
            stop=_noop_stop,
        )
        host.supervisor.processes["market"] = fake_proc
        try:
            with pytest.raises(ContractError) as exc_info:
                await host.settings.write("platform", "global", {"proxyMode": "custom", "proxyHost": ""})
            assert exc_info.value.code == "invalid_input"
            assert host._raw_proxy_settings()["mode"] == "system"
            assert delivered == []

            with pytest.raises(ContractError) as exc_info2:
                await host.settings.write("platform", "global", {"proxyMode": "custom", "proxyHost": "bad host/path", "proxyPort": 7890})
            assert exc_info2.value.code == "invalid_input"
            assert delivered == []

            ok_cfg = await host.configure_proxy(
                {
                    "mode": "custom",
                    "protocol": None,
                    "host": "127.0.0.1",
                    "port": 7890,
                    "username": None,
                    "password": "initial-secret",
                }
            )
            assert ok_cfg["mode"] == "custom"
            assert ok_cfg["protocol"] == "http"
            assert ok_cfg["passwordConfigured"] is True
            assert host.secrets.read("platform", "network.proxy.password") == "initial-secret"

            with pytest.raises(ContractError) as bad_port_err:
                await host.configure_proxy(
                    {
                        "mode": "direct",
                        "port": 999999,
                        "clearPassword": True,
                    }
                )
            assert bad_port_err.value.code == "invalid_input"
            assert host.secrets.read("platform", "network.proxy.password") == "initial-secret"
            assert host._proxy_password == "initial-secret"

            ssrf = await host.test_proxy({"mode": "direct", "url": probe_url})
            assert ssrf["ok"] is False
            assert ssrf["errorCode"] == "config_error"

            for failing_code in (403, 500, 502, 503):
                status_box["code"] = failing_code
                res = await host.test_proxy({"mode": "direct"})
                assert res["ok"] is False, f"HTTP {failing_code} must not succeed"
                assert res["status"] == failing_code
                assert res["errorCode"] == "network_error"

            for ok_code in (200, 204, 302):
                status_box["code"] = ok_code
                res = await host.test_proxy({"mode": "direct"})
                assert res["ok"] is True, f"HTTP {ok_code} should succeed"
                assert res["status"] == ok_code
        finally:
            await host.close()
            await runner.cleanup()

    asyncio.run(scenario())


def test_process_network_policy_fail_closed_and_connector_single_dns_and_null_transport():
    """Invalid network_policy control frame switches process to fail-closed without crashing;
    SystemConnector resolves DNS once for public_only proxy and guards None transport."""
    from talyx_sdk import wire
    from talyx_sdk.declare import Module
    from talyx_sdk.process import ModuleProcess

    async def scenario():
        proc = ModuleProcess(Module("probe_mod"), None, SimpleNamespace(deliver=lambda *_a, **_k: None))
        proc._dispatch_frame({"t": "network_policy"}, wire.encode({"mode": "custom", "host": "", "port": 0}))
        with pytest.raises(sdk_network.NetworkConfigurationError):
            sdk_network.system_route("https://example.com")
        assert sdk_network.proxy_fingerprint()[0] == "error"

        proc._dispatch_frame({"t": "network_policy"}, wire.encode({"mode": "direct"}))
        assert sdk_network.system_route("https://example.com").proxy is None

        fake_key = SimpleNamespace(host="127.0.0.1", port=54072, ssl=False)
        err_54072 = sdk_network.aiohttp.ClientProxyConnectionError(
            fake_key, ConnectionRefusedError("Connect call failed ('127.0.0.1', 54072)")
        )
        assert sdk_network.classify_proxy_error(err_54072) == "proxy_unreachable"

        resolve_calls: list[tuple[str, int]] = []

        class _CountingResolver:
            async def resolve(self, host, port=0, family=0):
                resolve_calls.append((host, port))
                return [{"host": "93.184.216.34", "port": port, "hostname": host, "family": 2, "proto": 6, "flags": 0}]

            async def close(self):
                return None

        connector = sdk_network.SystemConnector(
            public_only=True,
            resolver=_CountingResolver(),
            route_resolver=lambda _url: sdk_network.ProxyRoute(proxy="http://127.0.0.1:7890"),
        )
        req = SimpleNamespace(
            host="example.com",
            port=443,
            url=sdk_network.URL("https://example.com/data"),
            server_hostname=None,
            proxy=None,
            proxy_auth=None,
            headers={},
            is_ssl=lambda: True,
        )

        async def fake_tcp_connect(self_conn, r, traces, timeout):
            await self_conn._create_proxy_connection(r, traces, timeout)
            return SimpleNamespace(transport=None)

        async def fake_parent_proxy(self_conn, r, traces, timeout):
            assert r.url.host == "93.184.216.34"
            return (SimpleNamespace(), SimpleNamespace())

        orig_tcp_connect = sdk_network.aiohttp.TCPConnector.connect
        orig_parent_proxy = sdk_network.aiohttp.TCPConnector._create_proxy_connection
        sdk_network.aiohttp.TCPConnector.connect = fake_tcp_connect
        sdk_network.aiohttp.TCPConnector._create_proxy_connection = fake_parent_proxy
        try:
            conn = await connector.connect(req, [], None)
            assert conn.transport is None
            assert len(resolve_calls) == 1
        finally:
            sdk_network.aiohttp.TCPConnector.connect = orig_tcp_connect
            sdk_network.aiohttp.TCPConnector._create_proxy_connection = orig_parent_proxy
            await connector.close()

    asyncio.run(scenario())


def test_public_host_literal_rejects_noncanonical_ipv4_single_label_local_and_ipv6_mapped():
    """check_public_host_literal and WebReader reject non-canonical IPv4 literals, single-label hosts,
    local suffixes, and private/mapped IPv6."""
    from talyx_sdk import ContractError

    from modules.agent.backend.search.web import _public_proxy_target, public_target

    bad_hosts = [
        "127.1",
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "0",
        "0x7f.0.0.1",
        "093.184.216.34",
        "127.0.0.01",
        "example.123",
        "metadata",
        "router",
        "localhost",
        "sub.localhost",
        "printer.local",
        "box.lan",
        "metadata.google.internal",
        "gateway.home.arpa",
        "[::1]",
        "[::ffff:127.0.0.1]",
        "[::ffff:7f00:1]",
        "[fe80::1]",
        "[fe80::1%eth0]",
        "[fc00::1]",
        "[::]",
        "[64:ff9b::127.0.0.1]",
    ]
    for bad in bad_hosts:
        with pytest.raises(sdk_network.PublicTargetError, match="local, private, or reserved"):
            sdk_network.check_public_host_literal(bad)
        url = f"http://{bad}/"
        with pytest.raises(ContractError) as exc_proxy:
            _public_proxy_target(url)
        assert exc_proxy.value.code == "invalid_input"
        with pytest.raises(ContractError) as exc_direct:
            asyncio.run(public_target(url))
        assert exc_direct.value.code == "invalid_input"

    assert sdk_network.check_public_host_literal("93.184.216.34") is True
    assert sdk_network.check_public_host_literal("[2606:2800:220:1:248:1893:25c8:1946]") is True
    assert sdk_network.check_public_host_literal("example.com") is False
    assert sdk_network.check_public_host_literal("123.cdn.example.com") is False
    url_ok, host_ok, _ = _public_proxy_target("https://123.cdn.example.com/report")
    assert url_ok == "https://123.cdn.example.com/report" and host_ok == "123.cdn.example.com"


def test_system_connector_cleans_checked_targets_on_proxy_error_and_preserves_nondefault_host_port():
    """SystemConnector cleans _checked_targets even if URL/BasicAuth fails, and preserves
    non-default ports in Host header (http://host:443, https://host:80)."""

    async def scenario():
        class _StaticResolver:
            async def resolve(self, host, port=0, family=0):
                return [{"host": "93.184.216.34", "port": port, "hostname": host, "family": 2, "proto": 6, "flags": 0}]

            async def close(self):
                return None

        bad_auth_conn = sdk_network.SystemConnector(
            public_only=True,
            resolver=_StaticResolver(),
            route_resolver=lambda _url: sdk_network.ProxyRoute(
                proxy="http://127.0.0.1:7890", username="bad:user", password="secret"
            ),
        )
        req_bad = SimpleNamespace(
            host="example.com",
            port=443,
            url=sdk_network.URL("https://example.com/test"),
            server_hostname=None,
            proxy=None,
            proxy_auth=None,
            headers={},
            is_ssl=lambda: True,
        )
        try:
            with pytest.raises(ValueError):
                await bad_auth_conn.connect(req_bad, [], None)
            assert bad_auth_conn._checked_targets == {}
        finally:
            await bad_auth_conn.close()

        seen_hosts: list[str] = []
        conn = sdk_network.SystemConnector(
            public_only=True,
            resolver=_StaticResolver(),
            route_resolver=lambda _url: sdk_network.ProxyRoute(proxy="http://127.0.0.1:7890"),
        )

        async def fake_parent_proxy(_self, r, _traces, _timeout):
            seen_hosts.append(r.headers["Host"])
            return (SimpleNamespace(), SimpleNamespace())

        orig_parent = sdk_network.aiohttp.TCPConnector._create_proxy_connection
        sdk_network.aiohttp.TCPConnector._create_proxy_connection = fake_parent_proxy
        try:
            for url_str, ssl_flag, expected_host in (
                ("http://example.com:443/a", False, "example.com:443"),
                ("https://example.com:80/b", True, "example.com:80"),
                ("http://example.com:80/c", False, "example.com"),
                ("https://example.com:443/d", True, "example.com"),
            ):
                u = sdk_network.URL(url_str)
                r = SimpleNamespace(
                    host="example.com",
                    port=u.port,
                    url=u,
                    server_hostname=None,
                    proxy=sdk_network.URL("http://127.0.0.1:7890"),
                    proxy_auth=None,
                    headers={},
                    is_ssl=lambda flag=ssl_flag: flag,
                )
                await conn._create_proxy_connection(r, [], None)
                assert seen_hosts[-1] == expected_host
            assert seen_hosts == ["example.com:443", "example.com:80", "example.com", "example.com"]
        finally:
            sdk_network.aiohttp.TCPConnector._create_proxy_connection = orig_parent
            await conn.close()

    asyncio.run(scenario())


@pytest.mark.slow
def test_host_apply_network_policy_broadcasts_invalid_config_for_module_fail_closed(tmp_path: Path):
    """_apply_network_policy broadcasts invalid payload when broadcast=True so child
    ModuleProcess enters fail-closed synchronously with Host."""
    from talyx_sdk.declare import Module
    from talyx_sdk.process import ModuleProcess

    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=MemorySecrets(),
            only=set(),
        )
    )
    delivered: list[tuple[dict, bytes]] = []
    fake_proc = SimpleNamespace(
        module_id="market",
        endpoint=SimpleNamespace(deliver=lambda env, body=b"": delivered.append((env, body))),
    )
    host.supervisor.processes["market"] = fake_proc
    host._raw_proxy_settings = lambda: {"mode": "custom", "protocol": "http", "host": "", "port": 0, "username": ""}

    host._apply_network_policy(broadcast=True)
    assert len(delivered) == 1
    env, body = delivered[0]
    assert env == {"t": "network_policy"}
    assert sdk_network.proxy_fingerprint()[0] == "error"

    sdk_network.set_global_proxy_policy({"mode": "direct"})
    child_proc = ModuleProcess(Module("market"), None, SimpleNamespace(deliver=lambda *_a, **_k: None))
    child_proc._dispatch_frame(env, body)
    assert sdk_network.proxy_fingerprint()[0] == "error"
    with pytest.raises(sdk_network.NetworkConfigurationError):
        sdk_network.system_route("https://example.com")


def test_system_connector_domain_proxy_localhost_bypasses_target_ip_validator():
    """Domain-based local proxy (http://localhost:<port>) resolves via proxy resolver without triggering
    _PublicOnlyResolver or _GitHubSafeResolver, while direct resolution of localhost remains blocked."""
    from aiohttp import web

    from host.module_packages import _GitHubSafeResolver

    async def scenario():
        seen_proxies: list[str] = []

        async def proxy_handler(request: web.Request):
            seen_proxies.append(str(request.url))
            return web.Response(status=200, text="via-localhost-proxy")

        proxy_app = web.Application()
        proxy_app.router.add_route("*", "/{tail:.*}", proxy_handler)
        runner = web.AppRunner(proxy_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        proxy_port = site._server.sockets[0].getsockname()[1]

        try:
            # 1. SystemConnector(public_only=True) through http://localhost:<port> succeeds for public domain
            class _PublicTargetResolver:
                async def resolve(self, host, port=0, family=0):
                    if host == "localhost":
                        raise sdk_network.PublicTargetError("Should never validate proxy host as target")
                    return [{"host": "93.184.216.34", "port": port, "hostname": host, "family": 2, "proto": 6, "flags": 0}]

                async def close(self):
                    return None

            conn_pub = sdk_network.SystemConnector(
                public_only=True,
                resolver=_PublicTargetResolver(),
                use_dns_cache=False,
                route_resolver=lambda _u: sdk_network.ProxyRoute(proxy=f"http://localhost:{proxy_port}"),
            )
            async with sdk_network.aiohttp.ClientSession(connector=conn_pub, trust_env=False) as session:
                async with session.get("http://example.com/hello") as resp:
                    assert resp.status == 200
                    assert await resp.text() == "via-localhost-proxy"

            # 2. _GitHubSafeResolver + SystemConnector(proxy_remote_dns=True) through http://localhost:<port> succeeds
            conn_gh = sdk_network.SystemConnector(
                public_only=False,
                proxy_remote_dns=True,
                resolver=_GitHubSafeResolver(),
                use_dns_cache=False,
                route_resolver=lambda _u: sdk_network.ProxyRoute(proxy=f"http://localhost:{proxy_port}"),
            )
            async with sdk_network.aiohttp.ClientSession(connector=conn_gh, trust_env=False) as session:
                async with session.get("http://api.github.com/repos/a/b") as resp:
                    assert resp.status == 200
                    assert await resp.text() == "via-localhost-proxy"

            # 3. Direct resolution of localhost on _GitHubSafeResolver is still blocked!
            with pytest.raises(sdk_network.PublicTargetError):
                await _GitHubSafeResolver().resolve("localhost", 443)
            assert len(seen_proxies) == 2
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
