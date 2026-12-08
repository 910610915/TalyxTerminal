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
