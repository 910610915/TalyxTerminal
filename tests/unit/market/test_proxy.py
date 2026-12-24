"""Market per-source network routing overrides, Intel registered source IDs,
and Crypto WS pool/network error handling tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from talyx_sdk import network as sdk_network

from modules.market.backend.app import Market
from modules.market.backend.common import MarketError
from modules.market.backend.network import _CcxtSession, open_tcp
from tests.unit.platform.test_proxy_policy import LocalHttpProxy, LocalHttpTarget, closed_local_port


@pytest.fixture(autouse=True)
def _reset_global_policy():
    sdk_network.set_global_proxy_policy(None)
    yield
    sdk_network.set_global_proxy_policy(None)


def test_market_per_source_network_routing_defaults_overrides_and_transports(tmp_path: Path):
    async def scenario():
        target = LocalHttpTarget()
        global_proxy = LocalHttpProxy()
        source_proxy = LocalHttpProxy(required_auth=("binuser", "binpass"))
        target_port = await target.start()
        global_port = await global_proxy.start()
        source_port = await source_proxy.start()
        closed_port = closed_local_port()
        url = f"http://127.0.0.1:{target_port}/ping"

        sdk_network.set_global_proxy_policy(
            {
                "mode": "custom",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": global_port,
            }
        )

        market = Market(None, tmp_path / "market", user_dir=tmp_path / "user")
        market.egress.reachability.probes = []
        try:
            for sid in ("eastmoney", "sina", "tencent", "baostock", "binance", "yfinance"):
                assert market.source_network_view(sid)["mode"] == "global"

            await market.egress.json("binance", url)
            await market.egress.json("eastmoney", url)
            assert len(global_proxy.seen_targets) == 2

            em_net = await market.configure_source_network("eastmoney", {"mode": "direct"})
            assert em_net["mode"] == "direct"
            await market.egress.json("eastmoney", url)
            assert len(global_proxy.seen_targets) == 2
            assert len(target.requests) == 3

            bn_net = await market.configure_source_network(
                "binance",
                {
                    "mode": "custom",
                    "protocol": "http",
                    "host": "127.0.0.1",
                    "port": source_port,
                    "username": "binuser",
                    "password": "binpass",
                },
            )
            assert bn_net["mode"] == "custom"
            assert bn_net["passwordConfigured"] is True
            await market.egress.json("binance", url)
            assert len(source_proxy.seen_targets) == 1
            assert len(global_proxy.seen_targets) == 2

            sess = _CcxtSession(route_resolver=market.egress.resolver_for("binance"))
            sess.trust_env = False
            resp = await asyncio.to_thread(sess.get, url, timeout=5)
            assert resp.status_code == 200
            assert len(source_proxy.seen_targets) == 2

            await market.configure_source_network(
                "baostock",
                {
                    "mode": "custom",
                    "protocol": "http",
                    "host": "127.0.0.1",
                    "port": source_port,
                    "username": "binuser",
                    "password": "binpass",
                },
            )
            sock = await asyncio.to_thread(
                open_tcp,
                "127.0.0.1",
                target_port,
                5.0,
                route_resolver=market.egress.resolver_for("baostock"),
            )
            sock.close()
            assert any(t.startswith("CONNECT 127.0.0.1:") for t in source_proxy.seen_targets)

            await market.configure_source_network(
                "yfinance",
                {
                    "mode": "custom",
                    "protocol": "http",
                    "host": "127.0.0.1",
                    "port": closed_port,
                },
            )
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


def test_intel_egress_uses_registered_source_ids(tmp_path: Path):
    """Intel sub-channels map to registered source IDs so per-source proxy overrides apply."""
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
            market.intel.store.upsert_many(
                [
                    {
                        "kind": "filing",
                        "provider": "eastmoney_filings",
                        "externalId": "em-1",
                        "title": "CN filing",
                        "summary": "summary",
                        "url": "https://example.com/em",
                        "eventTimeNs": 1_700_000_000 * 1_000_000_000,
                    }
                ]
            )
            ev_id = market.intel.store.query(kinds=["filing"], limit=1)[0]["id"]
            await market.intel.read_event_body(ev_id)

            assert seen_sources == ["eastmoney", "eastmoney", "sina", "yfinance", "binance", "okx", "bybit", "eastmoney"]
        finally:
            await market.close()

    asyncio.run(scenario())


def test_crypto_close_venue_network_config_error_and_ws_profiles(tmp_path: Path):
    """close_venue closes string-keyed WsPools, _call catches NetworkConfigurationError,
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

            async def bad_cfg():
                raise sdk_network.NetworkConfigurationError("PAC script not supported")

            with pytest.raises(MarketError) as exc_info:
                await src._call("binance", bad_cfg)
            assert exc_info.value.code == "source_unavailable"
            assert exc_info.value.source_id == "binance"

            market.egress.set_source_policy(
                "binance",
                sdk_network.ProxyPolicy(mode="custom", protocol="http", host="127.0.0.1", port=18888),
            )
            profs = ExchangeProfiles(route_resolver=market.egress.resolve_route)
            ws_p = profs.websocket("binance", "wss://data-stream.binance.vision/stream")
            assert ws_p and "127.0.0.1:18888" in ws_p[0].scope

            def broken_resolver(_sid, _url):
                raise sdk_network.NetworkConfigurationError("malformed system proxy")

            ws_fallback = websocket_profiles(
                "binance", "wss://data-stream.binance.vision/stream", route_resolver=broken_resolver
            )
            assert ws_fallback and ws_fallback[0].scope.endswith(":dial")
        finally:
            await market.close()

    asyncio.run(scenario())


def test_egress_request_transient_retry_get_only_and_skips_proxy_errors():
    """Egress.request retries transient GET errors up to 2 times, never retries POST or proxy/config errors."""
    import aiohttp
    from aiohttp.client_reqrep import ConnectionKey

    from modules.market.backend.network import Egress

    conn_key = ConnectionKey("example.com", 443, True, True, None, None, None)

    class _FakeResponse:
        def __init__(self, status: int = 200, body: bytes = b'{"ok":true}'):
            self.status = status
            self._body = body
            self.headers: dict[str, str] = {}

        async def read(self) -> bytes:
            return self._body

    class _FakeReqCtx:
        def __init__(self, outcome):
            self._outcome = outcome

        async def __aenter__(self):
            if isinstance(self._outcome, BaseException):
                raise self._outcome
            return self._outcome

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _ScriptedSession:
        def __init__(self, outcomes: list):
            self.outcomes = list(outcomes)
            self.calls: list[tuple[str, str]] = []
            self.closed = False

        def request(self, method: str, url: str, **_kwargs):
            self.calls.append((method, url))
            return _FakeReqCtx(self.outcomes.pop(0))

        async def close(self):
            self.closed = True

    async def scenario():
        egress = Egress()
        egress._retry_delays = (0.0, 0.0)
        egress.reachability.probes = []

        # 1) GET recovers after ServerDisconnectedError + ClientConnectorError (2 retries -> 3 attempts)
        sess_get = _ScriptedSession([
            aiohttp.ServerDisconnectedError("reset by peer"),
            aiohttp.ClientConnectorError(conn_key, OSError("temporary dns blip")),
            _FakeResponse(200, b"ok"),
        ])
        egress._session = sess_get  # type: ignore[assignment]
        status, body, _hdrs = await egress.request("sec", "http://127.0.0.1:18080/data", method="GET")
        assert status == 200 and body == b"ok"
        assert len(sess_get.calls) == 3

        # 2) POST does NOT retry transient transport error (1 attempt only)
        sess_post = _ScriptedSession([
            aiohttp.ServerDisconnectedError("reset on post"),
            _FakeResponse(200, b"should-not-run"),
        ])
        egress._session = sess_post  # type: ignore[assignment]
        with pytest.raises(MarketError) as exc_post:
            await egress.request("tushare", "http://127.0.0.1:18080/post", method="POST", json_body={"a": 1})
        assert exc_post.value.code in ("source_unavailable", "network_unreachable")
        assert len(sess_post.calls) == 1

        # 3) GET proxy auth failure (407) does NOT retry (1 attempt)
        req_info = aiohttp.RequestInfo(
            url=aiohttp.client.URL("http://127.0.0.1:18080/a"),
            method="GET",
            headers={},
            real_url=aiohttp.client.URL("http://127.0.0.1:18080/a"),
        )
        sess_auth = _ScriptedSession([
            aiohttp.ClientHttpProxyError(req_info, (), status=407, message="Proxy Authentication Required"),
            _FakeResponse(200, b"should-not-run"),
        ])
        egress._session = sess_auth  # type: ignore[assignment]
        with pytest.raises(MarketError) as exc_auth:
            await egress.request("sec", "http://127.0.0.1:18080/a", method="GET")
        assert (exc_auth.value.details or {}).get("reason") == "proxy_auth_failed"
        assert len(sess_auth.calls) == 1

        # 4) GET proxy unreachable does NOT retry (1 attempt)
        sess_proxy = _ScriptedSession([
            aiohttp.ClientProxyConnectionError(conn_key, OSError("proxy refused")),
            _FakeResponse(200, b"should-not-run"),
        ])
        egress._session = sess_proxy  # type: ignore[assignment]
        with pytest.raises(MarketError) as exc_proxy:
            await egress.request("sec", "http://127.0.0.1:18080/b", method="GET")
        assert (exc_proxy.value.details or {}).get("reason") == "proxy_unreachable"
        assert len(sess_proxy.calls) == 1

        # 5) GET NetworkConfigurationError does NOT retry (1 attempt)
        sess_cfg = _ScriptedSession([
            sdk_network.NetworkConfigurationError("bad proxy uri"),
            _FakeResponse(200, b"should-not-run"),
        ])
        egress._session = sess_cfg  # type: ignore[assignment]
        with pytest.raises(MarketError) as exc_cfg:
            await egress.request("sec", "http://127.0.0.1:18080/c", method="GET")
        assert (exc_cfg.value.details or {}).get("kind") == "config_error"
        assert len(sess_cfg.calls) == 1

        # 6) GET permanent TLS certificate verification error does NOT retry (1 attempt)
        import ssl

        sess_cert = _ScriptedSession([
            ssl.SSLCertVerificationError("certificate verify failed"),
            _FakeResponse(200, b"should-not-run"),
        ])
        egress._session = sess_cert  # type: ignore[assignment]
        with pytest.raises(MarketError) as exc_cert:
            await egress.request("sec", "http://127.0.0.1:18080/d", method="GET")
        assert exc_cert.value.code in ("source_unavailable", "network_unreachable")
        assert len(sess_cert.calls) == 1

    asyncio.run(scenario())
