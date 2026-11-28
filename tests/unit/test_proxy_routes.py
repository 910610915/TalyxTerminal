"""System routes use only settings supplied by the test process."""
import pytest
from talyx_sdk import network


@pytest.fixture
def settings(monkeypatch):
    values = {}
    monkeypatch.setattr(network, "_windows_proxy_settings", lambda: values)
    monkeypatch.setattr(network.request, "getproxies_environment", lambda: {})
    return values


@pytest.mark.parametrize(("server", "target", "expected"), [
    ("proxy.test:8080;", "https://quotes.test", "http://proxy.test:8080"),
    ("http=one:1;https=two:2;", "wss://quotes.test/", "http://two:2"),
    ("http=one:1;https=two:2;", "ws://quotes.test/", "http://one:1"),
    ("socks=[::1]:1080", "https://quotes.test/", "socks5://[::1]:1080"),
    ("socks=proxy:1080;http=web:80", "https://quotes.test/", "socks5://proxy:1080"),
    ("socks=http://proxy:1080", "ws://quotes.test/", "socks5://proxy:1080"),
    ("socks5h://proxy:1080", "http://quotes.test/", "socks5://proxy:1080"),
    ("http=only:80", "https://quotes.test/", None),
])
def test_manual(settings, server, target, expected):
    settings.update(ProxyEnable=1, ProxyServer=server)
    assert network.system_route(target).proxy == expected


@pytest.mark.parametrize("target", ["https://node", "https://a.office.test", "https://[::1]", "http://host.test:8000"])
def test_windows_bypass(settings, target):
    settings.update(ProxyEnable=1, ProxyServer="proxy:80", ProxyOverride="<local>;*.office.test;[::1];host.test:8000")
    assert network.system_route(target).proxy is None


def test_environment_replaces_registry_and_respects_no_proxy(settings, monkeypatch):
    settings.update(AutoDetect=True, ProxyEnable=1, ProxyServer="wrong:80")
    monkeypatch.setattr(network.request, "getproxies_environment", lambda: {
        "https": "socks5h://proxy:1080", "no": ".local.test,localhost,host.test:1337"})
    assert network.system_route("wss://quotes.test").proxy == "socks5://proxy:1080"
    for url in ("https://a.local.test", "https://localhost", "https://host.test:1337", "http://quotes.test"):
        assert network.system_route(url).proxy is None


def test_no_proxy_alone_leaves_the_route_to_the_system_settings(settings, monkeypatch):
    settings.update(ProxyEnable=1, ProxyServer="proxy:80")
    monkeypatch.setattr(network.request, "getproxies_environment", lambda: {"no": "localhost"})
    assert network.system_route("https://quotes.test").proxy == "http://proxy:80"


def test_credentials_rejected_without_disclosing_proxy(settings):
    settings.update(ProxyEnable=1, ProxyServer="http://user:secret@proxy:80")
    with pytest.raises(network.NetworkConfigurationError) as error:
        network.system_route("http://quotes.test")
    assert "secret" not in str(error.value)


def test_a_proxy_reached_over_tls_is_not_supported(settings):
    settings.update(ProxyEnable=1, ProxyServer="https://secure.proxy:8443")
    with pytest.raises(network.NetworkConfigurationError):
        network.system_route("https://quotes.test/")

def test_quiet_operation_cancels_when_a_bypass_change_alters_the_fingerprint(settings):
    import asyncio
    settings.update(ProxyEnable=1, ProxyServer="proxy:80")
    async def scenario():
        async def operation():
            settings["ProxyOverride"] = "*.test"
            await asyncio.Event().wait()
        with pytest.raises(network.NetworkRouteChanged):
            await network.await_network_route(operation, network.proxy_fingerprint(), poll_seconds=0.01)
    asyncio.run(scenario())


def test_uv_uses_remote_dns_and_keeps_parent_environment(settings, monkeypatch):
    import os

    from talyx_sdk.uv import uv_environment

    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("UV_DEFAULT_INDEX", raising=False)
    monkeypatch.delenv("UV_INDEX_URL", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("TALYX_PARENT_VARIABLE", "kept")
    settings.update(ProxyEnable=1, ProxyServer="https=proxy:8443;socks=resolver:1080")
    child = uv_environment()
    assert child["HTTP_PROXY"] == "socks5h://resolver:1080"
    assert child["HTTPS_PROXY"] == "http://proxy:8443"
    assert child["TALYX_PARENT_VARIABLE"] == "kept" and "HTTPS_PROXY" not in os.environ
    settings["ProxyOverride"] = "pypi.org;*.intranet.test;<local>"
    child = uv_environment()
    assert "HTTPS_PROXY" not in child and "HTTP_PROXY" not in child and "NO_PROXY" not in child
