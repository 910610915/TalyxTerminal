"""Persistent channel delivery, protocol adapters, real local HTTP receipts and secret boundaries."""

import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from aiohttp import web
from talyx_sdk import ContractError

from host.notifications import (
    ChannelSecrets,
    NotificationService,
    OutboundMessage,
    encoded,
    prepare_request,
    request_body,
    response_status,
    send_http,
    validate_channel,
)
from host.secrets import MAX_BYTES, MemorySecrets, Secrets


class FakeLocalSecretStore(ChannelSecrets):
    """Channel credentials kept in memory (``values`` shows what is stored)."""

    def __init__(self):
        self.memory = MemorySecrets()
        self.values = self.memory.values
        super().__init__(Secrets(Path("fixture-root"), self.memory))


async def configure(service, kind, *, settings=None, credentials=None, name=None):
    default_credentials = {
        "telegram": {"token": "123:fixture_token"},
        "feishu": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/fixture-id", "secret": "fixture-signing-secret"},
        "discord": {"webhook": "https://discord.com/api/webhooks/123/fixture-token"},
        "dingtalk": {"webhook": "https://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456", "secret": "SECfixture_secret"},
        "webhook": {"webhook": "https://example.invalid/hook", "secret": "wh-secret"},
    }[kind]
    default_settings = {"chatId": "123456"} if kind == "telegram" else {}
    return await service.configure({
        "operation": "save",
        "channelId": None,
        "expectedRevision": None,
        "kind": kind,
        "name": name or kind,
        "enabled": True,
        "settings": default_settings if settings is None else settings,
        "credentials": default_credentials if credentials is None else credentials,
    })


async def terminal(service, producer, identity):
    async with asyncio.timeout(10):
        while True:
            result = await service.read_delivery(producer, identity)
            if all(item["status"] not in {"pending", "sending"} for item in result["deliveries"]):
                return result
            await asyncio.sleep(0.01)


def test_three_channel_payloads_round_trip_and_dedup(tmp_path, monkeypatch):
    async def run():
        received = []

        async def receive(request):
            value = await request.json()
            received.append(value)
            if "chat_id" in value:
                response = web.StreamResponse()
                await response.prepare(request)
                await response.write(b'{"ok":')
                await asyncio.sleep(0.02)
                await response.write_eof(b'true,"result":{"message_id":9}}')
                return response
            if "msg_type" in value:
                return web.json_response({"code": 0})
            return web.json_response({"id": "receipt"})

        app = web.Application()
        app.router.add_post("/send", receive)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        async def sender(url, payload):
            assert url.startswith("https://")
            return await send_http(f"http://127.0.0.1:{port}/send", payload)

        monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "127.0.0.1"})
        monkeypatch.setattr("host.notifications.await_network_route", lambda operation, proxy: operation())
        secrets = FakeLocalSecretStore()
        service = NotificationService(tmp_path, secrets, sender=sender)
        try:
            for kind in ("telegram", "feishu", "discord"):
                await configure(service, kind)
            channels = await service.channels()
            assert all(item["credentialMask"] == "••••" and item["configured"] for item in channels)
            assert "fixture-token" not in json.dumps(channels)
            assert "fixture_token" not in (tmp_path / "notifications.sqlite").read_bytes().decode("utf-8", errors="ignore")
            args = {
                "notificationId": "analysis",
                "channelIds": [item["id"] for item in channels],
                "title": "BTC research",
                "body": "行情😀" * 10_000,
                "navigation": {"workspaceId": "a"},
            }
            await service.send("agent", args)
            await service.send("agent", args)
            await service.start()
            result = await terminal(service, "agent", "analysis")
            assert len(received) == 3
            assert all(item["status"] == "sent" and item["truncated"] for item in result["deliveries"])
            telegram = next(value for value in received if "chat_id" in value)
            assert len(telegram["text"]) <= 4096 and "parse_mode" not in telegram
            discord = next(value for value in received if "allowed_mentions" in value)
            assert len(discord["content"]) <= 2000 and discord["allowed_mentions"] == {"parse": []}
            feishu = next(value for value in received if "msg_type" in value)
            assert len(encoded(feishu).encode("utf-8")) <= 20_000 and feishu["sign"]
            assert all("navigation" not in value for value in received)
            with pytest.raises(ContractError, match="different content"):
                await service.send("agent", {**args, "body": "changed"})
            with pytest.raises(ContractError, match="producer"):
                await service.read_delivery("chart", "analysis")
            with pytest.raises(ContractError, match="destinations"):
                await service.send("agent", {**args, "url": "https://example.com"})
            test = await service.test(channels[0]["id"])
            assert test["producer"] == "platform" and test["deliveries"][0]["status"] == "sent"
        finally:
            await service.close()
            await runner.cleanup()

    asyncio.run(run())


def test_unknown_survives_restart_and_channel_change_cancels_pending(tmp_path):
    async def run():
        calls = []

        async def uncertain(url, payload):
            calls.append(payload)
            raise TimeoutError

        secrets = FakeLocalSecretStore()
        service = NotificationService(tmp_path, secrets, sender=uncertain)
        channel, = await configure(service, "telegram")
        args = {"notificationId": "once", "channelIds": [channel["id"]], "title": "Done", "body": "Result"}
        await service.send("agent", args)
        await service.start()
        result = await terminal(service, "agent", "once")
        assert result["deliveries"][0]["status"] == "unknown"
        await service.close()
        restored = NotificationService(tmp_path, secrets, sender=uncertain)
        await restored.start()
        assert (await restored.channels())[0]["lastDelivery"]["status"] == "unknown"
        await restored.send("agent", args)
        await asyncio.sleep(0.03)
        assert len(calls) == 1
        await restored.send("agent", {**args, "notificationId": "pending"})
        await restored.configure({
            "operation": "save",
            "channelId": channel["id"],
            "expectedRevision": 1,
            "kind": "telegram",
            "name": "telegram",
            "enabled": False,
            "settings": channel["settings"],
        })
        assert (await restored.read_delivery("agent", "pending"))["deliveries"][0]["status"] == "cancelled"
        with pytest.raises(ContractError, match="changed"):
            await restored.configure({"operation": "delete", "channelId": channel["id"], "expectedRevision": 1})
        await restored.configure({"operation": "delete", "channelId": channel["id"], "expectedRevision": 2})
        assert (await restored.channels()) == [] and secrets.values == {}
        await restored.close()

    asyncio.run(run())


@pytest.mark.slow
def test_rate_limit_retries_in_same_delivery_and_crashed_claim_is_unknown(tmp_path):
    async def run():
        attempts = []

        async def retry(url, payload):
            attempts.append(payload)
            return (429, {"retry_after": 1}) if len(attempts) < 3 else (200, {"ok": True, "result": {"message_id": 1}})

        secrets = FakeLocalSecretStore()
        service = NotificationService(tmp_path, secrets, sender=retry)
        channel, = await configure(service, "telegram")
        args = {"notificationId": "retry", "channelIds": [channel["id"]], "title": "Result", "body": "Details"}
        await service.send("agent", args)
        await service.start()
        result = await terminal(service, "agent", "retry")
        assert result["deliveries"][0]["status"] == "sent" and result["deliveries"][0]["attempts"] == 3
        await service.send("agent", {**args, "notificationId": "crashed"})
        with service.db:
            service.db.execute("UPDATE deliveries SET status='sending' WHERE notification_id='crashed'")
        await service.close()
        restored = NotificationService(tmp_path, secrets, sender=retry)
        await restored.start()
        assert (await restored.read_delivery("agent", "crashed"))["deliveries"][0]["status"] == "unknown"
        assert len(attempts) == 3
        await restored.close()

    asyncio.run(run())


def test_provider_business_errors_and_official_destinations(tmp_path):
    assert response_status("feishu", 200, {"code": 19024}) == ("failed", "refused")
    assert response_status("discord", 200, {}) == ("unknown", "unconfirmed")
    assert response_status("telegram", 200, {"ok": False, "error_code": 403})[0] == "failed"
    assert response_status("telegram", 502, {})[0] == "unknown"
    service = NotificationService(tmp_path, FakeLocalSecretStore())
    with pytest.raises(ContractError, match="official"):
        asyncio.run(service.configure({
            "operation": "save",
            "channelId": None,
            "expectedRevision": None,
            "kind": "discord",
            "name": "Bad",
            "enabled": True,
            "settings": {},
            "credentials": {"webhook": "http://127.0.0.1:8000/secret"},
        }))
    url, payload, truncated = request_body("telegram", {"chatId": "1"}, {"token": "123:abc"}, "Title", "Details")
    assert url.endswith("/sendMessage") and payload["text"] == "Title\n\nDetails" and not truncated
    asyncio.run(service.close())


def test_stopping_a_sending_delivery_records_unknown_without_resending(tmp_path):
    async def run():
        started = asyncio.Event()

        async def sending(url, payload):
            started.set()
            await asyncio.Event().wait()

        secrets = FakeLocalSecretStore()
        service = NotificationService(tmp_path, secrets, sender=sending)
        channel, = await configure(service, "telegram")
        await service.send("agent", {"notificationId": "sending", "channelIds": [channel["id"]], "title": "Title", "body": "Body"})
        await service.start()
        await asyncio.wait_for(started.wait(), 2)
        await service.close()
        restarted = NotificationService(tmp_path, secrets, sender=sending)
        await restarted.start()
        assert (await restarted.read_delivery("agent", "sending"))["deliveries"][0]["status"] == "unknown"
        await restarted.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind, settings, credentials", [
    ("telegram", {"chatId": "123456"}, {"token": "123:fixture_token"}),
    ("discord", {}, {"webhook": "https://discord.com/api/webhooks/123/fixture-token"}),
    ("feishu", {}, {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/fixture-id"}),
    ("dingtalk", {"keyword": "TALYX"}, {"webhook": "https://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456"}),
    ("webhook", {"template": '{"msg":"{{text}}"}'}, {"webhook": "http://127.0.0.1:9000/hook", "headers": {"X-Api": "v1"}}),
])
def test_a_channel_saved_through_the_declared_action_is_stored(tmp_path, kind, settings, credentials, monkeypatch):
    # The settings window saves through platform.notifications.configure: the declared model fills every optional
    # field with None, which the service must not see as a webhook on a Telegram channel or a chat ID on Discord.
    from host.platform import declarations
    from host.platform.declarations import ChannelSave

    async def run():
        service = NotificationService(tmp_path, FakeLocalSecretStore())
        try:
            monkeypatch.setattr(declarations.s, "HOST", SimpleNamespace(notifications=service))
            saved = ChannelSave.model_validate({
                "operation": "save",
                "channelId": None,
                "expectedRevision": None,
                "kind": kind,
                "name": kind,
                "enabled": True,
                "settings": settings,
                "credentials": credentials,
            })
            [channel] = await declarations.notifications_configure(saved, None)
            assert channel["kind"] == kind and channel["configured"] and channel["settings"] == settings
            assert channel["configuredCredentials"] == sorted(credentials)
            # Saving again without credentials keeps the stored ones.
            renamed = ChannelSave.model_validate({
                "operation": "save",
                "channelId": channel["id"],
                "expectedRevision": channel["revision"],
                "kind": kind,
                "name": "renamed",
                "enabled": True,
                "settings": settings,
            })
            [channel] = await declarations.notifications_configure(renamed, None)
            assert channel["name"] == "renamed" and channel["configured"]
            assert channel["configuredCredentials"] == sorted(credentials)
        finally:
            await service.close()

    asyncio.run(run())


def test_delivery_failures_are_stored_as_codes_and_shown_in_the_current_language(tmp_path):
    from talyx_sdk import i18n

    async def scenario():
        folder = tmp_path / "platform" / "notifications"
        secrets = FakeLocalSecretStore()
        service = NotificationService(folder, secrets)
        channel, = await configure(service, "telegram")
        await service.send("agent", {"notificationId": "n1", "channelIds": [channel["id"]], "title": "Title", "body": "Body"})
        with service.db:
            service.db.execute("UPDATE deliveries SET status='unknown',error='unconfirmed'")
        try:
            i18n.configure({"zh-CN": Path(__file__).resolve().parents[2] / "host/locales/zh-CN.json"}, "zh-CN")
            assert (await service.channels())[0]["lastDelivery"]["error"] == "可能已送达，没收到确认"
            i18n.set_language("en")
            assert (await service.read_delivery("agent", "n1"))["deliveries"][0]["error"] == "May have been delivered; no confirmation"
            with service.db:  # a failure recorded by an earlier version, in its words: not shown
                service.db.execute("UPDATE deliveries SET error='Host stopped before a delivery receipt was recorded'")
            assert (await service.channels())[0]["lastDelivery"]["error"] is None
        finally:
            i18n.configure({}, "en")
            await service.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("bad_url", [
    "http://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456",
    "https://evil.example/robot/send?access_token=fixture_token_123456",
    "https://oapi.dingtalk.com/robot/other?access_token=fixture_token_123456",
    "https://oapi.dingtalk.com/robot/send?access_token=short",
    "https://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456&extra=1",
    "https://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456&",
    "https://user:pass@oapi.dingtalk.com/robot/send?access_token=fixture_token_123456",
    "https://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456#frag",
    "https://oapi.dingtalk.com/robot/send",
])
def test_dingtalk_url_validation_rejects_unofficial_or_malformed_urls(bad_url):
    with pytest.raises(ContractError) as exc:
        validate_channel("dingtalk", {}, {"webhook": bad_url})
    assert exc.value.code == "invalid_input"


def test_dingtalk_signing_keyword_truncation_and_response_status(monkeypatch):
    monkeypatch.setattr("host.notifications.adapters.time.time", lambda: 1_700_000_000.123)
    secret = "SECmy_signing_secret"
    webhook = "https://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456"
    msg = OutboundMessage("chart", "n-1", "Price Alert", "BTC crossed 100k", "2026-12-08T00:00:00+00:00")

    # Signing + auto-prepended keyword
    req = prepare_request("dingtalk", {"keyword": "TALYX"}, {"webhook": webhook, "secret": secret}, msg)
    parsed = urlsplit(req.url)
    qs = parse_qs(parsed.query)
    assert qs["access_token"] == ["fixture_token_123456"]
    assert qs["timestamp"] == ["1700000000123"]
    expected_digest = hmac.new(
        secret.encode("utf-8"),
        f"1700000000123\n{secret}".encode(),
        hashlib.sha256,
    ).digest()
    assert qs["sign"] == [base64.b64encode(expected_digest).decode("ascii")]
    assert req.body == {"msgtype": "text", "text": {"content": "[TALYX] Price Alert\n\nBTC crossed 100k"}}
    assert not req.truncated

    # Keyword already present in title/body: do not duplicate prefix
    msg_with_kw = OutboundMessage("chart", "n-2", "TALYX Alert", "Ready", "2026-12-08T00:00:00+00:00")
    req_present = prepare_request("dingtalk", {"keyword": "TALYX"}, {"webhook": webhook}, msg_with_kw)
    assert req_present.body["text"]["content"] == "TALYX Alert\n\nReady"

    # Keyword only at the very end of an oversized body: must survive 20,000-byte UTF-8 truncation!
    late_kw_msg = OutboundMessage("chart", "n-3", "Alert", ("行情😀" * 5000) + " SECRET_KW", "2026-12-08T00:00:00+00:00")
    req_trunc = prepare_request("dingtalk", {"keyword": "SECRET_KW"}, {"webhook": webhook}, late_kw_msg)
    assert req_trunc.truncated is True
    assert "SECRET_KW" in req_trunc.body["text"]["content"]
    assert len(encoded(req_trunc.body).encode("utf-8")) <= 20_000

    # Keyword > 200 UTF-8 bytes rejected
    with pytest.raises(ContractError) as exc:
        validate_channel("dingtalk", {"keyword": "中" * 70}, {"webhook": webhook})
    assert exc.value.code == "invalid_input"

    # Response status rules
    assert response_status("dingtalk", 200, {"errcode": 0, "errmsg": "ok"}) == ("sent", None)
    assert response_status("dingtalk", 200, {"errcode": 130101, "errmsg": "rate limited"}) == ("failed", "refused")
    assert response_status("dingtalk", 200, {"errcode": 90030, "errmsg": "rate limited"}) == ("failed", "refused")
    assert response_status("dingtalk", 200, {"errcode": 310000, "errmsg": "keywords not in content"}) == ("failed", "refused")
    assert response_status("dingtalk", 200, {"errmsg": "no code"}) == ("unknown", "unconfirmed")
    assert response_status("dingtalk", 200, None) == ("unknown", "unconfirmed")
    assert response_status("dingtalk", 502, None) == ("unknown", "unconfirmed")


def test_webhook_validation_template_headers_hmac_and_status(monkeypatch):
    # URL validation
    validate_channel("webhook", {}, {"webhook": "http://127.0.0.1:8080/notify?token=abc&x=1"})
    validate_channel("webhook", {}, {"webhook": "https://hooks.internal.local/v1/events"})
    for bad_url in (
        "ftp://example.com/hook",
        "https://user:pass@example.com/hook",
        "http:///no-host",
        "https://example.com/has space",
    ):
        with pytest.raises(ContractError):
            validate_channel("webhook", {}, {"webhook": bad_url})

    # Template validation
    for bad_template in ("not json", "[1,2,3]", '"string"', '{"x": NaN}', '{"x":"' + "a" * 16_400 + '"}'):
        with pytest.raises(ContractError):
            validate_channel("webhook", {"template": bad_template}, {"webhook": "https://example.com/hook"})

    # Header validation (forbidden headers + CRLF + invalid name)
    for bad_headers in (
        {"Host": "evil.com"},
        {"content-length": "0"},
        {"Transfer-Encoding": "chunked"},
        {"Connection": "keep-alive"},
        {"Proxy-Authorization": "Basic abc"},
        {"Expect": "100-continue"},
        {"X-Bad Name": "1"},
        {"X-Ok": "line1\r\nInjected: 1"},
    ):
        with pytest.raises(ContractError):
            validate_channel("webhook", {}, {"webhook": "https://example.com/hook", "headers": bad_headers})

    # Single-pass template expansion & JSON escaping + HMAC signature cannot be overridden
    monkeypatch.setattr("host.notifications.adapters.time.time", lambda: 1_700_000_555.9)
    msg = OutboundMessage(
        producer="chart",
        notification_id="alert-42",
        title='Quote "A" & {{body}}',
        body="Line1\nLine2\\slash",
        timestamp="2026-12-08T10:00:00+00:00",
    )
    template = '{"nested":{"t":"{{title}}","b":"{{body}}","full":"{{text}}","src":"{{producer}}","ts":"{{timestamp}}"},"ok":true}'
    req = prepare_request(
        "webhook",
        {"template": template},
        {
            "webhook": "http://127.0.0.1:9999/hook",
            "secret": "top-secret",
            "headers": {"Authorization": "Bearer tok", "x-talyx-signature": "forged", "X-TALYX-Timestamp": "0"},
        },
        msg,
    )
    assert isinstance(req.body, bytes)
    parsed = json.loads(req.body.decode("utf-8"))
    # {{body}} inside title MUST NOT be expanded a second time!
    assert parsed["nested"]["t"] == 'Quote "A" & {{body}}'
    assert parsed["nested"]["b"] == "Line1\nLine2\\slash"
    assert parsed["nested"]["full"] == 'Quote "A" & {{body}}\n\nLine1\nLine2\\slash'
    assert parsed["nested"]["src"] == "chart"
    assert parsed["nested"]["ts"] == "2026-12-08T10:00:00+00:00"
    assert parsed["ok"] is True

    expected_sig = hmac.new(b"top-secret", b"1700000555." + req.body, hashlib.sha256).hexdigest()
    assert req.headers["Authorization"] == "Bearer tok"
    assert req.headers["X-TALYX-Timestamp"] == "1700000555"
    assert req.headers["X-TALYX-Signature"] == f"sha256={expected_sig}"
    assert "x-talyx-signature" not in req.headers

    # Default JSON body when template is omitted
    default_req = prepare_request("webhook", {}, {"webhook": "http://127.0.0.1:9999/hook"}, msg)
    assert json.loads(default_req.body.decode("utf-8")) == {
        "event": "notification",
        "producer": "chart",
        "notificationId": "alert-42",
        "title": msg.title,
        "body": msg.body,
        "timestamp": msg.timestamp,
    }

    # Response status rules
    assert response_status("webhook", 200, None) == ("sent", None)
    assert response_status("webhook", 204, None) == ("sent", None)
    assert response_status("webhook", 201, {"ignored": True}) == ("sent", None)
    assert response_status("webhook", 429, None) == ("retry", "refused")
    assert response_status("webhook", 302, None) == ("failed", "refused")
    assert response_status("webhook", 400, None) == ("failed", "refused")
    assert response_status("webhook", 500, None) == ("unknown", "unconfirmed")
    assert response_status("webhook", 503, None) == ("unknown", "unconfirmed")


def test_webhook_real_local_http_round_trip_headers_hmac_and_non_json_2xx(tmp_path, monkeypatch):
    async def run():
        captured = []

        async def handle_204(request):
            raw = await request.read()
            captured.append((request.path, dict(request.headers), raw))
            return web.Response(status=204)

        async def handle_text(request):
            raw = await request.read()
            captured.append((request.path, dict(request.headers), raw))
            return web.Response(status=200, text="accepted", content_type="text/plain")

        async def handle_redirect(request):
            return web.Response(status=302, headers={"Location": "/ok"})

        app = web.Application()
        app.router.add_post("/empty", handle_204)
        app.router.add_post("/text", handle_text)
        app.router.add_post("/redir", handle_redirect)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "127.0.0.1"})
        monkeypatch.setattr("host.notifications.await_network_route", lambda operation, proxy: operation())

        service = NotificationService(tmp_path, FakeLocalSecretStore())
        try:
            await configure(
                service,
                "webhook",
                name="Empty 204",
                settings={},
                credentials={
                    "webhook": f"http://127.0.0.1:{port}/empty",
                    "secret": "live-hmac-secret",
                    "headers": {"X-Custom": "abc123"},
                },
            )
            await configure(
                service,
                "webhook",
                name="Text 200",
                settings={"template": '{"text":"{{title}}: {{body}}"}'},
                credentials={"webhook": f"http://127.0.0.1:{port}/text"},
            )
            channels = await configure(
                service,
                "webhook",
                name="Redirect 302",
                settings={},
                credentials={"webhook": f"http://127.0.0.1:{port}/redir"},
            )
            by_name = {c["name"]: c for c in channels}
            ch_empty, ch_text, ch_redir = by_name["Empty 204"], by_name["Text 200"], by_name["Redirect 302"]
            await service.start()
            await service.send("quant", {
                "notificationId": "live-1",
                "channelIds": [ch_empty["id"], ch_text["id"], ch_redir["id"]],
                "title": "Run done",
                "body": "Sharpe 2.1",
            })
            result = await terminal(service, "quant", "live-1")
            by_id = {d["channelId"]: d for d in result["deliveries"]}
            assert by_id[ch_empty["id"]]["status"] == "sent"
            assert by_id[ch_text["id"]]["status"] == "sent"
            assert by_id[ch_redir["id"]]["status"] == "failed"

            empty_req = next(item for item in captured if item[0] == "/empty")
            hdrs, raw_body = empty_req[1], empty_req[2]
            assert hdrs["X-Custom"] == "abc123"
            assert hdrs["Content-Type"] == "application/json"
            ts = hdrs["X-TALYX-Timestamp"]
            expected = "sha256=" + hmac.new(b"live-hmac-secret", f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
            assert hdrs["X-TALYX-Signature"] == expected

            text_req = next(item for item in captured if item[0] == "/text")
            assert json.loads(text_req[2].decode("utf-8")) == {"text": "Run done: Sharpe 2.1"}
        finally:
            await service.close()
            await runner.cleanup()

    asyncio.run(run())


def test_partial_credential_edits_clearing_and_2560_byte_cap(tmp_path):
    async def run():
        secrets = FakeLocalSecretStore()
        service = NotificationService(tmp_path, secrets)
        try:
            [ch] = await configure(
                service,
                "webhook",
                name="My Hook",
                settings={"template": '{"t":"{{title}}"}'},
                credentials={
                    "webhook": "https://example.com/hook",
                    "secret": "initial-secret",
                    "headers": {"X-One": "1"},
                },
            )
            assert ch["configuredCredentials"] == ["headers", "secret", "webhook"]

            # Partial edit: update ONLY secret without re-entering webhook or headers
            [ch] = await service.configure({
                "operation": "save",
                "channelId": ch["id"],
                "expectedRevision": ch["revision"],
                "kind": "webhook",
                "name": "My Hook",
                "enabled": True,
                "settings": {"template": ""},  # clearing optional template drops key
                "credentials": {"secret": "rotated-secret"},
            })
            assert ch["settings"] == {}
            assert ch["configuredCredentials"] == ["headers", "secret", "webhook"]
            stored = json.loads(next(iter(secrets.values.values())))
            assert stored == {"webhook": "https://example.com/hook", "secret": "rotated-secret", "headers": {"X-One": "1"}}

            # Clear optional secret and headers while keeping webhook untouched
            [ch] = await service.configure({
                "operation": "save",
                "channelId": ch["id"],
                "expectedRevision": ch["revision"],
                "kind": "webhook",
                "name": "My Hook",
                "enabled": True,
                "settings": {},
                "clearCredentials": ["secret", "headers"],
            })
            assert ch["configuredCredentials"] == ["webhook"]
            stored = json.loads(next(iter(secrets.values.values())))
            assert stored == {"webhook": "https://example.com/hook"}

            # 2560-byte cap rejected cleanly before writing secrets
            oversized_headers = {f"X-Key-{i}": "v" * 200 for i in range(20)}
            assert len(encoded({"webhook": "https://example.com/hook", "headers": oversized_headers}).encode("utf-8")) > MAX_BYTES
            with pytest.raises(ContractError, match=str(MAX_BYTES)):
                await service.configure({
                    "operation": "save",
                    "channelId": ch["id"],
                    "expectedRevision": ch["revision"],
                    "kind": "webhook",
                    "name": "My Hook",
                    "enabled": True,
                    "settings": {},
                    "credentials": {"headers": oversized_headers},
                })
            # Prior secret remains untouched after rejected save
            assert json.loads(next(iter(secrets.values.values()))) == {"webhook": "https://example.com/hook"}
        finally:
            await service.close()

    asyncio.run(run())


def test_legacy_sqlite_schema_and_credentials_upgrade_compat(tmp_path):
    """Existing v1 notifications.sqlite rows and secrets read cleanly without migration or re-entry."""
    import sqlite3

    async def run():
        secrets = FakeLocalSecretStore()
        secrets.write("notifications/legacy-1/1", encoded({"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/legacy-id"}))
        db = sqlite3.connect(tmp_path / "notifications.sqlite")
        db.executescript("""
            CREATE TABLE channels (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL,
                revision INTEGER NOT NULL, settings TEXT NOT NULL, secret_ref TEXT NOT NULL);
            CREATE TABLE notifications (
                producer TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(producer,id));
            CREATE TABLE deliveries (
                producer TEXT NOT NULL, notification_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                channel_revision INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT, truncated INTEGER NOT NULL,
                PRIMARY KEY(producer,notification_id,channel_id));
        """)
        db.execute(
            "INSERT INTO channels VALUES (?,?,?,?,?,?,?)",
            ("legacy-1", "feishu", "Legacy Feishu", 1, 1, "{}", "notifications/legacy-1/1"),
        )
        db.commit()
        db.close()

        service = NotificationService(tmp_path, secrets)
        try:
            [ch] = await service.channels()
            assert ch["id"] == "legacy-1"
            assert ch["configured"] is True
            assert ch["configuredCredentials"] == ["webhook"]
            # Editing to add a signing secret preserves the legacy webhook without re-entering it
            [ch] = await service.configure({
                "operation": "save",
                "channelId": "legacy-1",
                "expectedRevision": 1,
                "kind": "feishu",
                "name": "Legacy Feishu",
                "enabled": True,
                "settings": {},
                "credentials": {"secret": "added-secret"},
            })
            assert ch["configuredCredentials"] == ["secret", "webhook"]
        finally:
            await service.close()

    asyncio.run(run())


def test_malformed_ipv6_urls_port_zero_and_duplicate_headers_raise_contract_error():
    for kind in ("feishu", "discord", "dingtalk", "webhook"):
        with pytest.raises(ContractError) as exc:
            validate_channel(kind, {}, {"webhook": "https://[::1/bad"})
        assert exc.value.code == "invalid_input"

    with pytest.raises(ContractError) as exc:
        validate_channel("webhook", {}, {"webhook": "http://127.0.0.1:0/hook"})
    assert exc.value.code == "invalid_input"

    with pytest.raises(ContractError) as exc:
        validate_channel(
            "webhook",
            {},
            {"webhook": "https://example.com/hook", "headers": {"Authorization": "A", "authorization": "B"}},
        )
    assert exc.value.code == "invalid_input"


def test_clear_credentials_validated_against_channel_kind(tmp_path):
    async def run():
        secrets = FakeLocalSecretStore()
        service = NotificationService(tmp_path, secrets)
        try:
            [feishu] = await configure(service, "feishu")
            with pytest.raises(ContractError) as exc:
                await service.configure({
                    "operation": "save",
                    "channelId": feishu["id"],
                    "expectedRevision": feishu["revision"],
                    "kind": "feishu",
                    "name": "Feishu",
                    "enabled": True,
                    "settings": {},
                    "clearCredentials": ["headers"],
                })
            assert exc.value.code == "invalid_input"

            tg = next(item for item in await configure(service, "telegram") if item["kind"] == "telegram")
            with pytest.raises(ContractError) as exc:
                await service.configure({
                    "operation": "save",
                    "channelId": tg["id"],
                    "expectedRevision": tg["revision"],
                    "kind": "telegram",
                    "name": "Telegram",
                    "enabled": True,
                    "settings": {"chatId": "123"},
                    "clearCredentials": ["secret"],
                })
            assert exc.value.code == "invalid_input"
        finally:
            await service.close()

    asyncio.run(run())


def test_delivery_worker_survives_proxy_and_generic_aiohttp_client_errors(tmp_path, monkeypatch):
    async def run():
        import host.notifications.service as svc_mod

        real_sleep = asyncio.sleep
        monkeypatch.setattr(svc_mod.asyncio, "sleep", lambda _s: real_sleep(0))
        attempts = 0

        async def sender(_url, _payload, _headers=None):
            nonlocal attempts
            attempts += 1
            if attempts <= 3:
                raise aiohttp.ClientHttpProxyError(
                    request_info=aiohttp.RequestInfo(
                        url=aiohttp.client.URL("https://example.com/hook"),
                        method="POST",
                        headers={},
                        real_url=aiohttp.client.URL("https://example.com/hook"),
                    ),
                    history=(),
                    status=407,
                    message="Proxy Authentication Required",
                )
            if attempts == 4:
                raise aiohttp.ClientError("unexpected transport fault")
            return 200, {"ok": True}

        secrets = FakeLocalSecretStore()
        service = NotificationService(tmp_path, secrets, sender=sender)
        await service.start()
        try:
            [ch] = await service.configure({
                "operation": "save",
                "channelId": None,
                "expectedRevision": None,
                "kind": "webhook",
                "name": "Hook",
                "enabled": True,
                "settings": {},
                "credentials": {"webhook": "https://example.com/hook"},
            })

            await service.send("agent", {"notificationId": "proxy-fail", "channelIds": [ch["id"]], "title": "T", "body": "B"})
            first = await terminal(service, "agent", "proxy-fail")
            assert first["deliveries"][0]["status"] == "failed"
            assert first["deliveries"][0]["attempts"] == 3

            # Worker must still be alive and handle generic ClientError -> unknown, then continue delivering!
            await service.send("agent", {"notificationId": "client-err", "channelIds": [ch["id"]], "title": "T", "body": "B"})
            second = await terminal(service, "agent", "client-err")
            assert second["deliveries"][0]["status"] == "unknown"

            await service.send("agent", {"notificationId": "after-err", "channelIds": [ch["id"]], "title": "T", "body": "B"})
            third = await terminal(service, "agent", "after-err")
            assert third["deliveries"][0]["status"] == "sent"
            assert service.worker is not None and not service.worker.done()
        finally:
            await service.close()

    asyncio.run(run())
