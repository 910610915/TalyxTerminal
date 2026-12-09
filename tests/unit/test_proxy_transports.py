"""Real client traffic to process-local HTTP, SOCKS5 and PAC servers. No Windows settings are written."""
import asyncio
import contextlib
import socket
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import httpx2
import pytest
from talyx_sdk import network

from host.notifications import send_http
from host.updates import Updates, _UpdateTransport
from modules.market.backend import network as market_network
from modules.market.backend.network import Egress, open_tcp

pytestmark = pytest.mark.market_egress


@pytest.fixture
def settings(monkeypatch):
    snapshot = {}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(network.request, "getproxies_environment", lambda: {})
    monkeypatch.setattr(network, "_windows_proxy_settings", lambda: snapshot)
    return snapshot


async def accept_socks_domain(reader, writer):
    version, methods = await reader.readexactly(2)
    assert version == 5 and b"\0" in await reader.readexactly(methods)
    writer.write(b"\x05\0")
    assert await reader.readexactly(4) == b"\x05\x01\0\x03"  # proxy receives the domain
    size = (await reader.readexactly(1))[0]
    host = (await reader.readexactly(size)).decode()
    port = struct.unpack("!H", await reader.readexactly(2))[0]
    writer.write(b"\x05\0\0\x01\x7f\0\0\x01\0\x50")
    return host, port


def test_socks_domain_and_request_target_at_market_and_notification_egress(settings):
    observed = []

    async def socks5(reader, writer):
        try:
            host, port = await accept_socks_domain(reader, writer)
            line = (await reader.readline()).strip().decode()
            observed.append((host, port, line))
            if line == "BARS":
                writer.write(b"ok")
            else:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def scenario():
        async with await asyncio.start_server(socks5, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            settings.update(ProxyEnable=1, ProxyServer=f"socks=127.0.0.1:{port}")
            market = Egress()
            try:
                assert await market.json("local", "http://market.invalid/history") == {"ok": True}
                assert await send_http("http://channel.invalid/send", {}) == (200, {"ok": True})
                async with httpx.AsyncClient(transport=_UpdateTransport(), trust_env=False) as updates:
                    assert (await updates.get("http://updates.invalid/latest")).json() == {"ok": True}
                route = network.system_route("http://agent.invalid")
                async with httpx2.AsyncClient(proxy=route.proxy, trust_env=False) as model:
                    assert (await model.get("http://agent.invalid/models")).json() == {"ok": True}
                ccxt = market_network.ccxt_client("binance", pro=True)
                try:
                    assert await ccxt.fetch("http://ccxt.invalid/rest") == {"ok": True}
                finally:
                    await ccxt.close()
                def synchronous():
                    client = market_network.ccxt_client("binance", sync=True)
                    try:
                        return client.fetch("http://sync.invalid/rest")
                    finally:
                        client.session.close()
                assert await asyncio.to_thread(synchronous) == {"ok": True}
                def raw():
                    with open_tcp("raw.invalid", 10030) as sock:
                        sock.sendall(b"BARS\n")
                        return sock.recv(2)
                assert await asyncio.to_thread(raw) == b"ok"
            finally:
                await market.close()
    asyncio.run(scenario())
    assert observed == [("market.invalid", 80, "GET /history HTTP/1.1"),
                        ("channel.invalid", 80, "POST /send HTTP/1.1"),
                        ("updates.invalid", 80, "GET /latest HTTP/1.1"),
                        ("agent.invalid", 80, "GET /models HTTP/1.1"), ("ccxt.invalid", 80, "GET /rest HTTP/1.1"),
                        ("sync.invalid", 80, "GET /rest HTTP/1.1"), ("raw.invalid", 10030, "BARS")]


@contextlib.contextmanager
def http_server(reply):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            content_type, body = reply(self.path)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(sys.platform != "win32", reason="native WinHTTP PAC resolver")
def test_winhttp_selects_http_proxy_and_direct_and_caches_by_host(settings):
    script_reads, proxy_requests = [], []
    def forward(path):
        proxy_requests.append(path)
        return "application/json", b'{"routed":true}'
    with http_server(forward) as proxy, http_server(lambda _: ("application/json", b'{"routed":false}')) as direct:
        def script(path):
            script_reads.append(path)
            return "application/x-ns-proxy-autoconfig", (
                'function FindProxyForURL(url,host) { if(host == "127.0.0.1") return "DIRECT";'
                f' return "PROXY 127.0.0.1:{proxy}"; }}').encode()
        with http_server(script) as pac:
            settings.update(AutoConfigURL=f"http://127.0.0.1:{pac}/rules.pac", ProxyEnable=1, ProxyServer="incorrect:1")
            async def scenario():
                market = Egress()
                try:
                    assert await market.json("trial", "http://feed.invalid/a") == {"routed": True}
                    reads = len(script_reads)
                    assert await market.json("trial", "http://feed.invalid/b") == {"routed": True}
                    assert len(script_reads) == reads
                    assert await market.json("trial", f"http://127.0.0.1:{direct}/") == {"routed": False}
                finally:
                    await market.close()
            asyncio.run(scenario())
        assert script_reads
        assert proxy_requests == ["http://feed.invalid/a", "http://feed.invalid/b"]


@pytest.mark.skipif(sys.platform != "win32", reason="native WinHTTP PAC resolver")
@pytest.mark.parametrize(("name", "mime", "directive"), [
    ("rules", "text/html", 'PROXY test:8080'),
])
def test_unusable_pac_is_identified(settings, name, mime, directive, tmp_path):
    with http_server(lambda _: (mime, f'function FindProxyForURL(url, host) {{return "{directive}";}}'.encode())) as port:
        settings.update(AutoConfigURL=f"http://127.0.0.1:{port}/{name}", ProxyEnable=1, ProxyServer="wrong:80")
        with pytest.raises(network.UnsupportedProxyScript):
            network.system_route("wss://quote.invalid/")
        assert network.has_unsupported_pac()
        update = asyncio.run(Updates(lambda: True, tmp_path).check())
        assert update["problem"] == "Can't reach GitHub. Check your network or proxy."
        settings.clear()
        assert not network.has_unsupported_pac()


@pytest.mark.skipif(sys.platform != "win32", reason="native WinHTTP PAC resolver")
def test_unreachable_script_continues_to_manual_or_direct(settings):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        settings.update(AutoConfigURL=f"http://127.0.0.1:{reserved.getsockname()[1]}/missing.pac",
                        ProxyEnable=1, ProxyServer="manual:80")
        assert network.system_route("wss://prices.test").proxy == "http://manual:80"
        settings["ProxyEnable"] = 0
        assert network.system_route("wss://prices.test").proxy is None


def test_auto_discovery_then_explicit_pac_then_manual(settings, monkeypatch):
    calls = []
    def resolve(script, origin, generation):
        calls.append((script, origin))
        return network.ProxyRoute("http://selected:80", pac=True) if script else None
    monkeypatch.setattr(network, "_pac_route", resolve)
    settings.update(AutoDetect=True, AutoConfigURL="http://scripts/rules.pac", ProxyEnable=1, ProxyServer="manual:80")
    assert network.system_route("wss://prices.test/ws").proxy == "http://selected:80"
    assert calls == [(None, "https://prices.test/"), ("http://scripts/rules.pac", "https://prices.test/")]
    settings.pop("AutoConfigURL")
    assert network.system_route("wss://prices.test/ws").proxy == "http://manual:80"
    settings["ProxyEnable"] = 0
    assert network.system_route("wss://prices.test/ws").proxy is None

def test_websocket_reconnects_using_the_new_proxy_on_the_same_subscription(settings):
    import json

    from aiohttp import web

    from modules.market.backend.sources import stream

    async def scenario():
        async with contextlib.AsyncExitStack() as cleanup:
            async def proxy_node(node):
                async def handshake(request):
                    ws = web.WebSocketResponse()
                    await ws.prepare(request)
                    await ws.receive()
                    await ws.send_json({"node": node})
                    async for _message in ws:
                        pass
                    return ws
                app = web.Application()
                app.router.add_get("/{path:.*}", handshake)
                runner = web.AppRunner(app)
                await runner.setup()
                cleanup.push_async_callback(runner.cleanup)
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                return runner.addresses[0][1]
            first, second = await proxy_node(1), await proxy_node(2)
            settings.update(ProxyEnable=1, ProxyServer=f"127.0.0.1:{first}")
            market = Egress()
            cleanup.push_async_callback(market.close)
            pool = stream.WsPool(market, "trial", "ws://feed.invalid/", route=lambda data: [
                ("bars", {"type": "bar", "node": json.loads(data)["node"]})],
                subscribe=lambda topics: topics, unsubscribe=lambda topics: topics)
            cleanup.push_async_callback(pool.close)
            queue = await pool.subscribe("bars")
            async def next_bar():
                while True:
                    item = await queue.get()
                    if item["type"] == "bar":
                        return item["node"]
            assert await asyncio.wait_for(next_bar(), 3) == 1
            settings["ProxyServer"] = f"127.0.0.1:{second}"
            network.retire_network_connections()
            assert await asyncio.wait_for(next_bar(), 4) == 2
            assert pool.opened_connections == 2
    asyncio.run(scenario())

def test_socks_tunnel_keeps_webreader_pinned_ip_and_tls_hostname(settings, tmp_path):
    import ssl
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    cert_path, key_path = tmp_path / "server.pem", tmp_path / "server.key"
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "feed.test")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("feed.test")]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
            .sign(key, hashes.SHA256()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert_path, key_path)
    client_tls = ssl.create_default_context(cafile=str(cert_path))
    sni, destinations = [], []
    server_tls.set_servername_callback(lambda sock, host, ctx: sni.append(host))

    async def socks(reader, writer):
        try:
            assert await reader.readexactly(3) == bytes([5, 1, 0])
            writer.write(bytes([5, 0]))
            assert await reader.readexactly(4) == bytes([5, 1, 0, 1])
            destinations.append(socket.inet_ntoa(await reader.readexactly(4)))
            await reader.readexactly(2)
            writer.write(bytes([5, 0, 0, 1, 127, 0, 0, 1, 0, 80]))
            await writer.drain()
            await writer.start_tls(server_tls)
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def scenario():
        async with await asyncio.start_server(socks, "127.0.0.1", 0) as proxy:
            settings.update(ProxyEnable=1, ProxyServer=f"socks=127.0.0.1:{proxy.sockets[0].getsockname()[1]}",
                            ProxyOverride="203.0.113.1")
            async with network.system_client_session(ssl=client_tls) as client:
                async with client.get("https://203.0.113.1/", headers={"Host": "feed.test"}, server_hostname="feed.test") as response:
                    assert await response.text() == "ok"
    asyncio.run(scenario())
    assert destinations == ["203.0.113.1"] and sni == ["feed.test"]


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["http", "socks"])
def test_uv_resolves_from_a_local_proxy_without_touching_the_project(settings, monkeypatch, kind):
    import io
    import zipfile

    from scripts.net_check import package_index

    wheel = io.BytesIO()
    metadata = "Metadata-Version: 2.1\nName: socksio\nVersion: 1.0.0\n"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("socksio-1.0.0.dist-info/METADATA", metadata)
        archive.writestr("socksio-1.0.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    requests = []
    def response(path):
        requests.append(path)
        if path.endswith("/socksio/"):
            return "text/html", b'<a href="http://index.invalid/files/socksio-1.0.0-py3-none-any.whl" data-core-metadata="true">socksio-1.0.0-py3-none-any.whl</a>'
        if path.endswith(".metadata"):
            return "text/plain", metadata.encode()
        return "application/octet-stream", wheel.getvalue()
    monkeypatch.setenv("UV_DEFAULT_INDEX", "http://index.invalid/simple")
    monkeypatch.delenv("UV_EXTRA_INDEX_URL", raising=False)
    monkeypatch.delenv("UV_INDEX", raising=False)
    monkeypatch.setenv("UV_INSECURE_HOST", "index.invalid")

    def check(port):
        settings.update(ProxyEnable=1, ProxyServer=f"{kind}=127.0.0.1:{port}")
        assert package_index("http://index.invalid/simple") == "uv ✓"

    async def socks(reader, writer):
        try:
            host, port = await accept_socks_domain(reader, writer)
            assert (host, port) == ("index.invalid", 80)
            path = (await reader.readline()).split()[1].decode()
            await reader.readuntil(b"\r\n\r\n")
            mime, body = response("http://" + host + path)
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def run_socks():
        async with await asyncio.start_server(socks, "127.0.0.1", 0) as server:
            await asyncio.to_thread(check, server.sockets[0].getsockname()[1])

    if kind == "socks":
        asyncio.run(run_socks())
    else:
        with http_server(response) as proxy:
            check(proxy)
    assert "http://index.invalid/simple/socksio/" in requests


@pytest.mark.skipif(sys.platform != "win32", reason="native WinHTTP PAC resolver")
def test_an_unreachable_pac_is_asked_for_again_after_the_route_changes_or_a_minute(settings, monkeypatch):
    from talyx_sdk import proxy_windows

    reads, resolve, epoch, clock = [], proxy_windows.resolve, [0], [1000.0]
    monkeypatch.setattr(network.time, "monotonic", lambda: clock[0])
    def counted(script, url):
        reads.append(script)
        return resolve(script, url)
    monkeypatch.setattr(proxy_windows, "resolve", counted)
    monkeypatch.setattr(network, "system_route_epoch", lambda: epoch[0])
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        settings.update(AutoConfigURL=f"http://127.0.0.1:{reserved.getsockname()[1]}/missing.pac")
        for _ in range(3):
            assert network.system_route("http://prices.invalid").proxy is None
        assert len(reads) == 1
        epoch[0] += 1
        assert network.system_route("http://prices.invalid").proxy is None
        assert len(reads) == 2
        clock[0] += 60
        assert network.system_route("http://prices.invalid").proxy is None
        assert len(reads) == 3


@pytest.mark.skipif(sys.platform != "win32", reason="native WinHTTP PAC resolver")
@pytest.mark.parametrize(("directive", "proxy", "from_pac"), [
    ("SOCKS5 test:1080; DIRECT", None, True),
    ("SOCKS5 test:1080", "http://manual:80", False),
    ("SOCKS5 test:1080; PROXY available:8888", "http://available:8888", True),
])
def test_pac_uses_only_entries_winhttp_returns(settings, directive, proxy, from_pac):
    def script(_path):
        return "application/x-ns-proxy-autoconfig", f'function FindProxyForURL(url, host) {{return "{directive}";}}'.encode()
    with http_server(script) as port:
        settings.update(AutoConfigURL=f"http://127.0.0.1:{port}/rules.pac", ProxyEnable=1, ProxyServer="manual:80")
        route = network.system_route("wss://quote.invalid/")
        assert (route.proxy, route.pac) == (proxy, from_pac)
        assert not network.has_unsupported_pac()


@pytest.mark.skipif(sys.platform != "win32", reason="native WinHTTP PAC resolver")
def test_a_script_winhttp_cannot_evaluate_continues_to_manual(settings):
    with http_server(lambda _: ("application/x-ns-proxy-autoconfig", b"function FindProxyForURL(")) as port:
        settings.update(AutoConfigURL=f"http://127.0.0.1:{port}/rules.pac", ProxyEnable=1, ProxyServer="manual:80")
        assert network.system_route("https://origin.invalid/").proxy == "http://manual:80"
        assert not network.has_unsupported_pac()
