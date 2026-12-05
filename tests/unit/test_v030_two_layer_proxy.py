"""Unit tests for the v0.3.0 two-layer network proxy:
1. Platform global proxy (system / custom HTTP & SOCKS5 with optional auth / direct),
   credential storage in Host Secrets (never leaked to settings.json, API reads, repr, or errors),
   strict no-fallback-to-direct on closed port or 407 auth failure, live test_proxy probe,
   and cross-process policy propagation via proxy_fingerprint() + network_policy frame.
2. Market per-source network routing override (global default for ALL sources including CN sources,
   direct bypass, custom proxy with optional auth) across Egress, _CcxtSession, and open_tcp.
"""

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
from modules.market.backend.app import Market
from modules.market.backend.common import MarketError
from modules.market.backend.network import _CcxtSession, open_tcp


class _LocalHttpTarget:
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


class _LocalHttpProxy:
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

            # Plain HTTP forward request: forward directly to target host:port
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


def _closed_local_port() -> int:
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

    # 1. Default mode is system -> uses OS proxy
    assert sdk_network.get_global_proxy_policy().mode == "system"
    assert sdk_network.system_route("https://example.com").proxy == "http://127.0.0.1:8888"

    # 2. Direct mode bypasses OS proxy and env vars
    sdk_network.set_global_proxy_policy({"mode": "direct"})
    assert sdk_network.system_route("https://example.com").proxy is None

    # 3. Custom mode with credentials never exposes password in route.proxy or repr()
    sdk_network.set_global_proxy_policy({
        "mode": "custom",
        "protocol": "socks5",
        "host": "127.0.0.1",
        "port": 10808,
        "username": "alice",
        "password": "super-secret-password",
    })
    route = sdk_network.system_route("https://example.com")
    assert route.proxy == "socks5://127.0.0.1:10808"
    assert "super-secret-password" not in repr(route)
    assert "super-secret-password" not in repr(sdk_network.get_global_proxy_policy())
    assert route.remote_dns_address == "socks5h://alice:super-secret-password@127.0.0.1:10808"

    # 4. Invalid custom proxy raises NetworkConfigurationError (never falls back to direct)
    with pytest.raises(sdk_network.NetworkConfigurationError):
        sdk_network.set_global_proxy_policy({"mode": "custom", "protocol": "http", "host": "", "port": 7890})
    with pytest.raises(sdk_network.NetworkConfigurationError):
        sdk_network.set_global_proxy_policy({"mode": "custom", "protocol": "http", "host": "127.0.0.1", "port": 70000})


def test_host_proxy_configure_secrets_broadcast_and_test_proxy(tmp_path: Path, monkeypatch):
    import host.app as host_app

    async def scenario():
        target = _LocalHttpTarget()
        proxy_open = _LocalHttpProxy()
        proxy_auth = _LocalHttpProxy(required_auth=("trader", "s3cr3t!"))
        target_port = await target.start()
        open_port = await proxy_open.start()
        auth_port = await proxy_auth.start()
        closed_port = _closed_local_port()
        probe_url = f"http://127.0.0.1:{target_port}/probe"
        monkeypatch.setattr(host_app, "PROXY_TEST_PROBES", (probe_url,))

        secrets_store = MemorySecrets()
        host = Host(HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=secrets_store,
            only=set(),
        ))

        # Attach a fake connected module process to verify network_policy broadcast
        delivered: list[tuple[dict, bytes]] = []
        fake_endpoint = SimpleNamespace(deliver=lambda env, body=b"": delivered.append((env, body)))
        fake_proc = SimpleNamespace(module_id="market", endpoint=fake_endpoint)
        host.supervisor.processes["market"] = fake_proc
        host.on_module_connected(fake_proc)
        assert len(delivered) == 1 and delivered[0][0]["t"] == "network_policy"

        try:
            # Configure authenticated custom proxy
            view = await host.configure_proxy({
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": auth_port,
                "username": "trader",
                "password": "s3cr3t!",
            })
            assert view == {
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": auth_port,
                "username": "trader",
                "passwordConfigured": True,
            }
            # Password must NOT exist in settings.json; MUST exist in secrets_store
            raw_settings = (tmp_path / "data" / "platform" / "settings.json").read_text(encoding="utf-8")
            assert "s3cr3t!" not in raw_settings
            assert host.secrets.read("platform", "network.proxy.password") == "s3cr3t!"
            # Module process received live update frame
            assert len(delivered) >= 2 and delivered[-1][0]["t"] == "network_policy"

            # 1. Valid auth passes through proxy
            ok_res = await host.test_proxy({})
            assert ok_res["ok"] is True
            assert ok_res["route"] == f"http://127.0.0.1:{auth_port}"
            assert ok_res["latencyMs"] >= 1
            assert len(proxy_auth.seen_targets) == 1

            # 2. Wrong password returns proxy_auth_failed, NEVER falls back to direct, NEVER leaks password
            bad_auth = await host.test_proxy({"password": "wrong-password-xyz"})
            assert bad_auth["ok"] is False
            assert bad_auth["errorCode"] == "proxy_auth_failed"
            assert "wrong-password-xyz" not in bad_auth["message"]
            assert len(target.requests) == 1  # target was NOT hit directly!

            # 3. Closed proxy port returns proxy_unreachable, NEVER falls back to direct
            closed_res = await host.test_proxy({
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": closed_port,
                "clearPassword": True,
            })
            assert closed_res["ok"] is False
            assert closed_res["errorCode"] == "proxy_unreachable"
            assert len(target.requests) == 1  # still NOT hit directly!

            # 4. Open proxy without auth succeeds
            open_res = await host.test_proxy({
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": open_port,
                "username": "",
                "clearPassword": True,
            })
            assert open_res["ok"] is True
            assert len(proxy_open.seen_targets) == 1

            # 5. Clear password removes secret from store
            cleared = await host.configure_proxy({"mode": "direct", "clearPassword": True})
            assert cleared["mode"] == "direct"
            assert cleared["passwordConfigured"] is False
            assert host.secrets.read("platform", "network.proxy.password") is None
        finally:
            await proxy_open.stop()
            await proxy_auth.stop()
            await target.stop()

    asyncio.run(scenario())


def test_market_per_source_network_routing_defaults_overrides_and_transports(tmp_path: Path):
    async def scenario():
        target = _LocalHttpTarget()
        global_proxy = _LocalHttpProxy()
        source_proxy = _LocalHttpProxy(required_auth=("binuser", "binpass"))
        target_port = await target.start()
        global_port = await global_proxy.start()
        source_port = await source_proxy.start()
        closed_port = _closed_local_port()
        url = f"http://127.0.0.1:{target_port}/ping"

        # Global proxy set to global_proxy
        sdk_network.set_global_proxy_policy({
            "mode": "custom",
            "protocol": "http",
            "host": "127.0.0.1",
            "port": global_port,
        })

        market = Market(None, tmp_path / "market", user_dir=tmp_path / "user")
        market.egress.reachability.probes = []
        try:
            # 1. ALL sources including CN sources default to "global"
            for sid in ("eastmoney", "sina", "tencent", "baostock", "binance", "yfinance"):
                assert market.source_network_view(sid)["mode"] == "global"

            # 2. With default "global", binance & eastmoney both use global_proxy
            await market.egress.json("binance", url)
            await market.egress.json("eastmoney", url)
            assert len(global_proxy.seen_targets) == 2

            # 3. Set eastmoney to "direct" -> bypasses global_proxy
            em_net = await market.configure_source_network("eastmoney", {"mode": "direct"})
            assert em_net["mode"] == "direct"
            await market.egress.json("eastmoney", url)
            assert len(global_proxy.seen_targets) == 2  # unchanged
            assert len(target.requests) == 3  # direct hit succeeded

            # 4. Set binance to authenticated custom source_proxy -> hits source_proxy, NOT global_proxy
            bn_net = await market.configure_source_network("binance", {
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": source_port,
                "username": "binuser",
                "password": "binpass",
            })
            assert bn_net["mode"] == "custom"
            assert bn_net["passwordConfigured"] is True
            await market.egress.json("binance", url)
            assert len(source_proxy.seen_targets) == 1
            assert len(global_proxy.seen_targets) == 2

            # 5. _CcxtSession uses per-source resolver
            sess = _CcxtSession(route_resolver=market.egress.resolver_for("binance"))
            sess.trust_env = False
            resp = await asyncio.to_thread(sess.get, url, timeout=5)
            assert resp.status_code == 200
            assert len(source_proxy.seen_targets) == 2

            # 6. open_tcp (Baostock) uses per-source resolver with HTTP CONNECT auth
            await market.configure_source_network("baostock", {
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": source_port,
                "username": "binuser",
                "password": "binpass",
            })
            sock = await asyncio.to_thread(
                open_tcp,
                "127.0.0.1",
                target_port,
                5.0,
                route_resolver=market.egress.resolver_for("baostock"),
            )
            sock.close()
            assert any(t.startswith("CONNECT 127.0.0.1:") for t in source_proxy.seen_targets)

            # 7. Closed per-source proxy raises clear proxy error and NEVER falls back to direct
            await market.configure_source_network("yfinance", {
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": closed_port,
            })
            before_direct = len(target.requests)
            with pytest.raises(MarketError) as exc_info:
                await market.egress.json("yfinance", url)
            assert exc_info.value.code == "source_unavailable"
            assert (exc_info.value.details or {}).get("reason") == "proxy_unreachable"
            assert len(target.requests) == before_direct
        finally:
            await market.close()
            await source_proxy.stop()
            await global_proxy.stop()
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


def test_intel_egress_uses_registered_source_ids(tmp_path: Path):
    """Audit #8 #2: Intel sub-channels must map to registered source IDs so per-source proxy overrides apply."""
    from modules.market.backend.intel import egress_source_id

    assert egress_source_id("eastmoney_live") == "eastmoney"
    assert egress_source_id("eastmoney_filings") == "eastmoney"
    assert egress_source_id("sina_live") == "sina"
    assert egress_source_id("binance_announcements") == "binance"
    assert egress_source_id("okx_announcements") == "okx"
    assert egress_source_id("bybit_announcements") == "bybit"
    assert egress_source_id("yahoo_news") == "yfinance"
    assert egress_source_id("sec_edgar") == "sec"
    assert egress_source_id("hkexnews") == "hkex"

    async def scenario():
        seen_sources: list[str] = []
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            async def fake_json(source_id: str, url: str, **kwargs):
                seen_sources.append(source_id)
                return {}

            async def fake_bytes(source_id: str, url: str, **kwargs):
                seen_sources.append(source_id)
                return b"<rss><channel></channel></rss>"

            async def fake_request(source_id: str, url: str, **kwargs):
                seen_sources.append(source_id)
                return 200, b"<html><body><article><p>Real body prose here.</p></article></body></html>", {"Content-Type": "text/html"}

            market.egress.json = fake_json  # type: ignore[method-assign]
            market.egress.bytes = fake_bytes  # type: ignore[method-assign]
            market.egress.request = fake_request  # type: ignore[method-assign]
            market.intel.binance_ann_url = "http://127.0.0.1:9/b"
            market.intel.okx_ann_url = "http://127.0.0.1:9/o"
            market.intel.bybit_ann_url = "http://127.0.0.1:9/by"

            await market.intel.fetch_eastmoney_live()
            await market.intel.fetch_eastmoney_filings()
            await market.intel.fetch_sina_live()
            await market.intel.fetch_yahoo_symbol_news("AAPL")
            await market.intel.fetch_crypto_announcements(["binance", "okx", "bybit"])
            market.intel.store.upsert_many([{
                "kind": "filing", "provider": "eastmoney_filings", "externalId": "em-1",
                "title": "CN filing", "summary": "summary", "url": "https://example.com/em",
                "eventTimeNs": 1_700_000_000 * 1_000_000_000,
            }])
            ev_id = market.intel.store.query(kinds=["filing"], limit=1)[0]["id"]
            await market.intel.read_event_body(ev_id)

            assert seen_sources == ["eastmoney", "eastmoney", "sina", "yfinance", "binance", "okx", "bybit", "eastmoney"]
        finally:
            await market.close()

    asyncio.run(scenario())


def test_crypto_close_venue_network_config_error_and_ws_profiles(tmp_path: Path):
    """Audit #8 #8 & #9: close_venue closes string-keyed WsPools, _call catches NetworkConfigurationError,
    and websocket_profiles respects per-source route_resolver and survives NetworkConfigurationError."""
    from modules.market.backend.exchange_limits import ExchangeProfiles, websocket_profiles
    from modules.market.backend.sources.crypto import CryptoSource

    class _FakePool:
        def __init__(self) -> None:
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    async def scenario():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            src = CryptoSource(market)
            p_bn_spot = _FakePool()
            p_bn_usdm = _FakePool()
            p_okx = _FakePool()
            src._pools["binance:spot"] = p_bn_spot
            src._pools["binance:usdm"] = p_bn_usdm
            src._pools["okx:public"] = p_okx

            await src.close_venue("binance")
            assert p_bn_spot.closed is True
            assert p_bn_usdm.closed is True
            assert p_okx.closed is False
            assert "binance:spot" not in src._pools
            assert "binance:usdm" not in src._pools
            assert "okx:public" in src._pools

            # _call maps NetworkConfigurationError -> MarketError("source_unavailable")
            async def bad_cfg():
                raise sdk_network.NetworkConfigurationError("PAC script not supported")

            with pytest.raises(MarketError) as exc_info:
                await src._call("binance", bad_cfg)
            assert exc_info.value.code == "source_unavailable"
            assert exc_info.value.source_id == "binance"

            # websocket_profiles honors per-source route_resolver
            market.egress.set_source_policy("binance", sdk_network.ProxyPolicy(
                mode="custom", protocol="http", host="127.0.0.1", port=18888,
            ))
            profs = ExchangeProfiles(route_resolver=market.egress.resolve_route)
            ws_p = profs.websocket("binance", "wss://data-stream.binance.vision/stream")
            assert ws_p and "127.0.0.1:18888" in ws_p[0].scope

            # websocket_profiles survives NetworkConfigurationError without blocking WS
            def broken_resolver(_sid, _url):
                raise sdk_network.NetworkConfigurationError("malformed system proxy")

            ws_fallback = websocket_profiles("binance", "wss://data-stream.binance.vision/stream", route_resolver=broken_resolver)
            assert ws_fallback and ws_fallback[0].scope.endswith(":dial")
        finally:
            await market.close()

    asyncio.run(scenario())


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
        host = Host(HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=secrets_store,
            only=set(),
        ))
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
            # 1. platform.settings.write rejects invalid custom proxy and never persists/broadcasts it
            with pytest.raises(ContractError) as exc_info:
                await host.settings.write("platform", "global", {"proxyMode": "custom", "proxyHost": ""})
            assert exc_info.value.code == "invalid_input"
            assert host._raw_proxy_settings()["mode"] == "system"
            assert delivered == []

            with pytest.raises(ContractError) as exc_info2:
                await host.settings.write("platform", "global", {"proxyMode": "custom", "proxyHost": "bad host/path", "proxyPort": 7890})
            assert exc_info2.value.code == "invalid_input"
            assert delivered == []

            # 2. configure_proxy filters explicit None values cleanly
            ok_cfg = await host.configure_proxy({
                "mode": "custom",
                "protocol": None,
                "host": "127.0.0.1",
                "port": 7890,
                "username": None,
                "password": "initial-secret",
            })
            assert ok_cfg["mode"] == "custom"
            assert ok_cfg["protocol"] == "http"
            assert ok_cfg["passwordConfigured"] is True
            assert host.secrets.read("platform", "network.proxy.password") == "initial-secret"

            # 3. configure_proxy validates settings schema BEFORE mutating secrets (no half-write!)
            with pytest.raises(ContractError) as bad_port_err:
                await host.configure_proxy({
                    "mode": "direct",
                    "port": 999999,
                    "clearPassword": True,
                })
            assert bad_port_err.value.code == "invalid_input"
            assert host.secrets.read("platform", "network.proxy.password") == "initial-secret"
            assert host._proxy_password == "initial-secret"

            # 4. test_proxy enforces public_only=True on custom URLs (blocks loopback/private SSRF)
            ssrf = await host.test_proxy({"mode": "direct", "url": probe_url})
            assert ssrf["ok"] is False
            assert ssrf["errorCode"] == "config_error"

            # 5. test_proxy tightens success strictly to 200 <= status < 400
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
        # 1. Invalid network_policy frame enters fail-closed state instead of crashing loop
        proc = ModuleProcess(Module("probe_mod"), None, SimpleNamespace(deliver=lambda *_a, **_k: None))
        proc._dispatch_frame({"t": "network_policy"}, wire.encode({"mode": "custom", "host": "", "port": 0}))
        with pytest.raises(sdk_network.NetworkConfigurationError):
            sdk_network.system_route("https://example.com")
        assert sdk_network.proxy_fingerprint()[0] == "error"

        # Valid subsequent frame restores policy cleanly
        proc._dispatch_frame({"t": "network_policy"}, wire.encode({"mode": "direct"}))
        assert sdk_network.system_route("https://example.com").proxy is None

        # Closed proxy on port containing '407' (e.g. 54072) must classify as proxy_unreachable, not proxy_auth_failed
        fake_key = SimpleNamespace(host="127.0.0.1", port=54072, ssl=False)
        err_54072 = sdk_network.aiohttp.ClientProxyConnectionError(
            fake_key, ConnectionRefusedError("Connect call failed ('127.0.0.1', 54072)")
        )
        assert sdk_network.classify_proxy_error(err_54072) == "proxy_unreachable"

        # 2. SystemConnector(public_only=True) does a single DNS lookup for a proxied request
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

        # Simulate super().connect invoking _create_proxy_connection and returning transport=None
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
    """R1 #2: check_public_host_literal and WebReader _public_proxy_target/public_target reject
    non-canonical IPv4 literals, single-label hosts, local suffixes, and private/mapped IPv6."""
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
    """R1 #6: SystemConnector cleans _checked_targets even if URL/BasicAuth fails, and preserves
    non-default ports in Host header (http://host:443, https://host:80)."""
    async def scenario():
        class _StaticResolver:
            async def resolve(self, host, port=0, family=0):
                return [{"host": "93.184.216.34", "port": port, "hostname": host, "family": 2, "proto": 6, "flags": 0}]

            async def close(self):
                return None

        # 1. Invalid BasicAuth password/username with ':' raises before super().connect(), _checked_targets MUST be cleaned.
        bad_auth_conn = sdk_network.SystemConnector(
            public_only=True,
            resolver=_StaticResolver(),
            route_resolver=lambda _url: sdk_network.ProxyRoute(
                proxy="http://127.0.0.1:7890", username="bad:user", password="secret",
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

        # 2. Host header preserves :443 on plain http:// and :80 on https://, omits default ports.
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


def test_host_apply_network_policy_broadcasts_invalid_config_for_module_fail_closed(tmp_path: Path):
    """R1 #7: _apply_network_policy broadcasts invalid payload when broadcast=True so child
    ModuleProcess enters fail-closed synchronously with Host."""
    from talyx_sdk.declare import Module
    from talyx_sdk.process import ModuleProcess

    host = Host(HostConfig(
        data_dir=tmp_path / "data",
        user_dir=tmp_path / "user",
        secrets_store=MemorySecrets(),
        only=set(),
    ))
    delivered: list[tuple[dict, bytes]] = []
    fake_proc = SimpleNamespace(
        module_id="market",
        endpoint=SimpleNamespace(deliver=lambda env, body=b"": delivered.append((env, body))),
    )
    host.supervisor.processes["market"] = fake_proc
    # Inject invalid custom proxy settings directly (simulating corrupted settings.json on disk).
    host._raw_proxy_settings = lambda: {"mode": "custom", "protocol": "http", "host": "", "port": 0, "username": ""}

    host._apply_network_policy(broadcast=True)
    assert len(delivered) == 1
    env, body = delivered[0]
    assert env == {"t": "network_policy"}
    assert sdk_network.proxy_fingerprint()[0] == "error"

    # Reset SDK policy to valid, then feed the broadcast frame into a real ModuleProcess -> enters fail-closed.
    sdk_network.set_global_proxy_policy({"mode": "direct"})
    child_proc = ModuleProcess(Module("market"), None, SimpleNamespace(deliver=lambda *_a, **_k: None))
    child_proc._dispatch_frame(env, body)
    assert sdk_network.proxy_fingerprint()[0] == "error"
    with pytest.raises(sdk_network.NetworkConfigurationError):
        sdk_network.system_route("https://example.com")
