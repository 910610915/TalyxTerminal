"""Unit and HTTP/stream tests for platform cursor streams, platform long tasks, and external signals."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json

import httpx
import pytest
from aiohttp import web
from talyx_sdk.declare import Model
from talyx_sdk.errors import ContractError

from host.app import Host, HostConfig
from host.platform import declarations as platform_decl
from host.secrets import MemorySecrets
from host.server import create_app
from host.signals.server import create_signal_app
from kernel.router import Endpoint

USER_CALLER = {"origin": "user", "module": None, "workspaceId": None}
AI_CALLER = {"origin": "ai", "module": None, "workspaceId": "ws-1", "ai": {"client": "test"}}
MOD_CALLER = {"origin": "module", "module": "consumer", "workspaceId": "ws-1"}


class _RecordingEndpoint(Endpoint):
    name, module = "test-sub", None

    def __init__(self, caller: dict):
        self._caller = caller
        self.frames: list[tuple[dict, bytes]] = []
        self.queue: asyncio.Queue[tuple[dict, bytes]] = asyncio.Queue()

    def caller(self, envelope: dict) -> dict:
        return self._caller

    def deliver(self, envelope: dict, body: bytes = b"") -> None:
        self.frames.append((envelope, body))
        self.queue.put_nowait((envelope, body))


def _make_host(tmp_path, *, port: int = 18765, web_dist=None, signal_port: int | None = 0) -> Host:
    return Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            port=port,
            secrets_store=MemorySecrets(),
            only=set(),
            web_dist=web_dist,
            signal_port=signal_port,
        )
    )


class _TaskIn(Model):
    mode: str


class _TaskOut(Model):
    done: int


def test_platform_long_task_progress_completion_and_cancel(tmp_path):
    async def scenario():
        host = _make_host(tmp_path)
        started_event = asyncio.Event()
        release_event = asyncio.Event()

        @platform_decl.module.action("test_long_task", effects=["write"], task=True)
        async def _test_long_task(input: _TaskIn, call) -> _TaskOut:
            """Temporary platform task for unit testing."""
            assert call.task_id is not None
            call.progress(1, 2, "halfway")
            started_event.set()
            if input.mode == "wait":
                await release_event.wait()
            return {"done": 2}

        try:
            # 1. Normal completion with progress
            res = await host.internal.call(USER_CALLER, "platform.test_long_task", {"mode": "fast"})
            task_id = res["taskId"]
            for _ in range(50):
                state = await host.internal.call(USER_CALLER, "platform.tasks.get", {"taskId": task_id})
                if state["state"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert state["state"] == "completed"
            assert state["module"] == "platform"
            assert state["progress"] == {"done": 1, "total": 2, "detail": "halfway"}
            assert state["result"] == {"done": 2}

            # 2. Cancellation
            started_event.clear()
            res2 = await host.internal.call(USER_CALLER, "platform.test_long_task", {"mode": "wait"})
            task_id_2 = res2["taskId"]
            await asyncio.wait_for(started_event.wait(), 2.0)
            await host.internal.call(USER_CALLER, "platform.tasks.cancel", {"taskId": task_id_2})
            for _ in range(50):
                state2 = await host.internal.call(USER_CALLER, "platform.tasks.get", {"taskId": task_id_2})
                if state2["state"] == "cancelled":
                    break
                await asyncio.sleep(0.01)
            assert state2["state"] == "cancelled"
            assert state2["error"]["code"] == "cancelled"
        finally:
            platform_decl.module.actions.pop("test_long_task", None)
            await host.close()

    asyncio.run(scenario())


def test_inbound_webhook_auth_hmac_rate_limit_limits_dedup_and_405(tmp_path):
    async def scenario():
        web_dist = tmp_path / "dist"
        web_dist.mkdir()
        (web_dist / "index.html").write_text("<html>SPA</html>", encoding="utf-8")

        host = _make_host(tmp_path, port=18766, web_dist=web_dist)
        main_app = create_app(host)
        sig_app = create_signal_app(host.signals)
        await host.start()
        try:
            sig_port = host.signal_server.bound_port
            assert sig_port is not None and sig_port != 18766
            transport = httpx.ASGITransport(app=sig_app)
            main_transport = httpx.ASGITransport(app=main_app)
            async with (
                httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{sig_port}") as client,
                httpx.AsyncClient(transport=main_transport, base_url="http://127.0.0.1:18766") as main_client,
            ):
                # 1. Create header-auth webhook channel (explicit payload_id dedup for batch dedup check)
                created = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "TV Hook",
                        "kind": "webhook",
                        "rateLimitPerMin": 5,
                        "dedupMode": "payload_id",
                    },
                )
                ch = created["channel"]
                secret = created["secret"]
                assert ch["channelId"].startswith("sig_")
                assert secret and len(secret) == 64
                assert ch["webhookUrl"] == f"http://127.0.0.1:{sig_port}/hooks/signals/{ch['channelId']}"
                assert ch["state"] == "listening"
                assert ch["dedupMode"] == "payload_id"
                # channels() must never leak secret
                listed = await host.internal.call(USER_CALLER, "platform.signals.channels", {})
                assert secret not in json.dumps(listed)

                # Main port no longer mounts /hooks/signals/*
                r_main_hook_post = await main_client.post(f"/hooks/signals/{ch['channelId']}", json={"x": 1})
                assert r_main_hook_post.status_code in (404, 405)
                r_main_hook_get = await main_client.get(f"/hooks/signals/{ch['channelId']}")
                assert r_main_hook_get.status_code == 404

                # 2. Non-POST on webhook returns 405 (never index.html) even with web_dist!
                r_get = await client.get(f"/hooks/signals/{ch['channelId']}")
                assert r_get.status_code == 405
                assert r_get.headers.get("allow") == "POST"
                assert "SPA" not in r_get.text
                r_unknown_hook = await client.get("/hooks/something-else")
                assert r_unknown_hook.status_code == 404
                assert "SPA" not in r_unknown_hook.text

                # 3. Subscribe to platform.signals.events with cursor=None (tail only)
                sub_ep = _RecordingEndpoint(MOD_CALLER)
                host.router.receive(
                    sub_ep,
                    {"t": "sub", "sub": "s1", "cap": "platform.signals.events"},
                    json.dumps({"channelId": ch["channelId"]}).encode(),
                )
                ack, _ = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                assert ack["t"] == "result"
                for _ in range(50):
                    if host.signals._event_listeners:
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.02)

                # 4. Valid POST with tunnel Host header -> 200, no permissive CORS, stream receives same seq
                r_ok = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={
                        "Host": "my-tunnel.ngrok-free.app",
                        "X-Talyx-Secret": secret,
                        "Content-Type": "application/json",
                    },
                    json={"symbol": "BTCUSDT", "action": "buy", "price": 95000, "time": 1734000000},
                )
                assert r_ok.status_code == 200
                assert "access-control-allow-origin" not in {k.lower() for k in r_ok.headers}
                body = r_ok.json()
                assert body["accepted"] == 1 and body["duplicates"] == 0 and body["duplicate"] is False
                seq1 = body["seqs"][0]

                ev_env, ev_body = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                assert ev_env["t"] == "item"
                assert ev_env["cursor"] == str(seq1)
                record = json.loads(ev_body)
                assert record["seq"] == seq1
                assert record["eventTime"] == 1734000000000  # 10-digit seconds -> ms
                assert record["payload"]["symbol"] == "BTCUSDT"

                # 5. Wrong secret -> 401 and audit log must not contain secret
                r_bad = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={"X-Talyx-Secret": "wrong-secret-value-123"},
                    json={"msg": "nope"},
                )
                assert r_bad.status_code == 401
                logs = await host.internal.call(AI_CALLER, "platform.signals.log", {"channelId": ch["channelId"]})
                assert any(e["code"] == "invalid_secret" and e["statusCode"] == 401 for e in logs["entries"])
                assert secret not in json.dumps(logs)
                assert "wrong-secret-value-123" not in json.dumps(logs)

                # 6. Out-of-window timestamp -> falls back to receivedAt + timestamp_fallback audit entry
                r_old = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={"X-Talyx-Secret": secret},
                    json={"msg": "old", "time": "1990-01-01T00:00:00Z"},
                )
                assert r_old.status_code == 200
                ev2_env, ev2_body = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                rec2 = json.loads(ev2_body)
                assert rec2["eventTime"] == rec2["receivedAt"]
                logs2 = await host.internal.call(AI_CALLER, "platform.signals.log", {"channelId": ch["channelId"]})
                assert any(e["code"] == "timestamp_fallback" for e in logs2["entries"])

                # 7. Batch array 3 items with 1 duplicate id -> 200 {accepted: 2, duplicates: 1}
                r_batch = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={"X-Talyx-Secret": secret},
                    json=[
                        {"id": "dup-1", "v": 1},
                        {"id": "dup-1", "v": 2},
                        {"id": "uniq-2", "v": 3},
                    ],
                )
                assert r_batch.status_code == 200
                b_json = r_batch.json()
                assert b_json["accepted"] == 2 and b_json["duplicates"] == 1
                assert len(b_json["ids"]) == 2
                # Only 2 items broadcast
                _, b1 = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                _, b2 = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                assert json.loads(b1)["payload"]["v"] == 1
                assert json.loads(b2)["payload"]["v"] == 3
                assert sub_ep.queue.empty()

                # 8. Idempotency-Key deduplication on single request
                r_idem_1 = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={"X-Talyx-Secret": secret, "Idempotency-Key": "req-abc"},
                    content="plain text signal",
                )
                assert r_idem_1.status_code == 200 and r_idem_1.json()["accepted"] == 1
                _, plain_body = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                assert json.loads(plain_body)["contentType"] == "text"
                assert json.loads(plain_body)["payload"] == "plain text signal"

                r_idem_2 = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={"X-Talyx-Secret": secret, "Idempotency-Key": "req-abc"},
                    content="plain text signal",
                )
                assert r_idem_2.status_code == 200
                assert r_idem_2.json()["accepted"] == 0 and r_idem_2.json()["duplicates"] == 1
                assert r_idem_2.json()["duplicate"] is True

                # 9. Rate limit exceeded (rateLimitPerMin=5, already used 5 valid calls above!)
                r_429 = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={"X-Talyx-Secret": secret},
                    json={"k": "over"},
                )
                assert r_429.status_code == 429
                assert int(r_429.headers["Retry-After"]) >= 1

                # 10. Streaming > 1 MiB body -> 413 (even without Content-Length via chunked generator)
                async def big_chunks():
                    for _ in range(18):
                        yield b"a" * (64 * 1024)

                r_413 = await client.post(
                    f"/hooks/signals/{ch['channelId']}",
                    headers={"X-Talyx-Secret": secret, "Content-Type": "text/plain"},
                    content=big_chunks(),
                )
                assert r_413.status_code == 413

                # 11. HMAC-SHA256 channel: sha256=<HEX> and pure <hex>
                hmac_res = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "HMAC Hook", "kind": "webhook", "authMode": "hmac_sha256"},
                )
                h_ch = hmac_res["channel"]
                h_secret = hmac_res["secret"]
                raw = b'{"event":"ping"}'
                sig_hex = hmac.new(h_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()

                r_h1 = await client.post(
                    f"/hooks/signals/{h_ch['channelId']}",
                    headers={"X-Talyx-Signature-256": f"sha256={sig_hex.upper()}", "Content-Type": "application/json"},
                    content=raw,
                )
                assert r_h1.status_code == 200
                r_h2 = await client.post(
                    f"/hooks/signals/{h_ch['channelId']}",
                    headers={"X-Talyx-Signature-256": sig_hex.lower(), "Content-Type": "application/json"},
                    content=raw,
                )
                assert r_h2.status_code == 200
                r_h_bad = await client.post(
                    f"/hooks/signals/{h_ch['channelId']}",
                    headers={"X-Talyx-Signature-256": "sha256=deadbeef", "Content-Type": "application/json"},
                    content=raw,
                )
                assert r_h_bad.status_code == 401
                # Non-ASCII trailing characters must never be silently ignored during HMAC verification.
                from host.signals.models import verify_inbound_auth

                ok_non_ascii, err_non_ascii = verify_inbound_auth(
                    auth_mode="hmac_sha256",
                    header_name="X-Talyx-Signature-256",
                    stored_secret=h_secret,
                    headers={"X-Talyx-Signature-256": f"sha256={sig_hex}é"},
                    raw_body=raw,
                )
                assert ok_non_ascii is False and err_non_ascii == "invalid_signature"

                # 12. Secret rotation invalidates old secret and activates new secret
                rotated = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "rotate_secret", "channelId": h_ch["channelId"]},
                )
                new_secret = rotated["secret"]
                assert new_secret and new_secret != h_secret
                r_old_sig = await client.post(
                    f"/hooks/signals/{h_ch['channelId']}",
                    headers={"X-Talyx-Signature-256": sig_hex, "Content-Type": "application/json"},
                    content=raw,
                )
                assert r_old_sig.status_code == 401
                new_sig = hmac.new(new_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
                r_new_sig = await client.post(
                    f"/hooks/signals/{h_ch['channelId']}",
                    headers={"X-Talyx-Signature-256": new_sig, "Content-Type": "application/json"},
                    content=raw,
                )
                assert r_new_sig.status_code == 200

                # 13. Disabling channel terminates active events stream with channel_disabled
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "update", "channelId": ch["channelId"], "enabled": False},
                )
                end_env, _ = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                assert end_env["t"] == "end" and end_env["err"]["code"] == "channel_disabled"

                # 14. AI caller permissions: configure & simulate refused; test is dry-run (0 records written)
                with pytest.raises(ContractError) as denied:
                    await host.internal.call(
                        AI_CALLER,
                        "platform.signals.configure",
                        {"operation": "delete", "channelId": ch["channelId"]},
                    )
                assert denied.value.code == "permission_denied"
                with pytest.raises(ContractError) as denied_sim:
                    await host.internal.call(
                        AI_CALLER,
                        "platform.signals.simulate",
                        {"channelId": h_ch["channelId"], "payload": {"msg": "nope"}},
                    )
                assert denied_sim.value.code == "permission_denied"
                before_read = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": h_ch["channelId"]})
                before_count = len(before_read["items"])
                test_res = await host.internal.call(AI_CALLER, "platform.signals.test", {"channelId": h_ch["channelId"]})
                assert test_res["ok"] is True and test_res["seq"] is None and test_res["signalId"] is None
                after_read = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": h_ch["channelId"]})
                assert len(after_read["items"]) == before_count
                h_logs = await host.internal.call(AI_CALLER, "platform.signals.log", {"channelId": h_ch["channelId"]})
                assert any(e["code"] == "probe_ok" for e in h_logs["entries"])

                # 15. User-only simulate writes record and clear_records wipes channel history while keeping config & secret
                sim_res = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.simulate",
                    {"channelId": h_ch["channelId"], "payload": {"event": "sim_ping"}},
                )
                assert sim_res["ok"] is True and sim_res["accepted"] == 1 and len(sim_res["seqs"]) == 1
                cleared = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "clear_records", "channelId": h_ch["channelId"]},
                )
                assert cleared["clearedCount"] >= 1
                empty_read = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": h_ch["channelId"]})
                assert empty_read["items"] == []
                assert host.signals.secrets.read(h_ch["channelId"]) == new_secret
        finally:
            await host.close()

    asyncio.run(scenario())


def test_read_byte_budget_and_cursor_catchup(tmp_path):
    async def scenario():
        host = _make_host(tmp_path, port=18767)
        await host.start()
        try:
            created = await host.internal.call(
                USER_CALLER,
                "platform.signals.configure",
                {"operation": "create", "name": "Bulk", "kind": "webhook"},
            )
            cid = created["channel"]["channelId"]
            # Insert 30 records of ~200 KB each (~6 MB total)
            blob = "x" * (200 * 1024)
            items = [
                {
                    "dedup_key": None,
                    "received_at": 1734000000000 + i * 1000,
                    "event_time": 1734000000000 + i * 1000,
                    "expires_at": None,
                    "content_type": "json",
                    "payload_text": json.dumps({"idx": i, "blob": blob}),
                    "payload": {"idx": i, "blob": blob},
                }
                for i in range(30)
            ]
            accepted, _ = await host.signals.store.io(host.signals.store.insert_records, cid, "Bulk", items)
            assert len(accepted) == 30

            # Module caller: automatic <= 4 MiB byte-budget pagination across pages
            collected = []
            cursor = None
            pages = 0
            while True:
                page = await host.internal.call(
                    MOD_CALLER,
                    "platform.signals.read",
                    {"channelId": cid, "limit": 500, **({"cursor": cursor} if cursor else {})},
                )
                assert len(json.dumps(page)) <= 4 * 1024 * 1024 + 4096
                collected.extend(page["items"])
                pages += 1
                cursor = page["nextCursor"]
                if not cursor:
                    break
            assert pages >= 2
            assert len(collected) == 30
            assert [r["payload"]["idx"] for r in collected] == list(range(30))

            # AI caller: strictly <= 18 KB char budget per page
            ai_page = await host.internal.call(
                AI_CALLER,
                "platform.signals.read",
                {"channelId": cid, "limit": 500},
            )
            assert len(json.dumps(ai_page, ensure_ascii=False)) <= 18_500
            assert len(ai_page["items"]) == 1
            assert ai_page["items"][0]["payloadTruncated"] is True
            assert ai_page["nextCursor"] == str(accepted[0]["seq"])

            # Cursor=None does NOT replay 30 old records; cursor=seq_28 replays seq_29 and seq_30 in order
            tail_ep = _RecordingEndpoint(MOD_CALLER)
            host.router.receive(
                tail_ep,
                {"t": "sub", "sub": "tail", "cap": "platform.signals.events"},
                json.dumps({"channelId": cid}).encode(),
            )
            ack, _ = await asyncio.wait_for(tail_ep.queue.get(), 2.0)
            assert ack["t"] == "result"
            await asyncio.sleep(0.05)
            assert tail_ep.queue.empty()  # No historical replay!

            catch_ep = _RecordingEndpoint(MOD_CALLER)
            host.router.receive(
                catch_ep,
                {"t": "sub", "sub": "catch", "cap": "platform.signals.events", "cursor": str(accepted[27]["seq"])},
                json.dumps({"channelId": cid}).encode(),
            )
            ack2, _ = await asyncio.wait_for(catch_ep.queue.get(), 2.0)
            assert ack2["t"] == "result"
            e1, b1 = await asyncio.wait_for(catch_ep.queue.get(), 2.0)
            e2, b2 = await asyncio.wait_for(catch_ep.queue.get(), 2.0)
            assert json.loads(b1)["payload"]["idx"] == 28
            assert e1["cursor"] == str(accepted[28]["seq"])
            assert json.loads(b2)["payload"]["idx"] == 29
            assert e2["cursor"] == str(accepted[29]["seq"])

            # Deleting channel ends active stream with channel_deleted
            await host.internal.call(
                USER_CALLER,
                "platform.signals.configure",
                {"operation": "delete", "channelId": cid},
            )
            end_frame, _ = await asyncio.wait_for(tail_ep.queue.get(), 2.0)
            assert end_frame["t"] == "end" and end_frame["err"]["code"] == "channel_deleted"
        finally:
            await host.close()

    asyncio.run(scenario())


def test_outbound_sse_last_event_id_ws_and_redirect_guard(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "127.0.0.1,localhost"})
        seen_last_event_ids: list[str | None] = []
        sse_attempt = 0
        sse_done = asyncio.Event()
        ws_sent = asyncio.Event()
        host_port = 18768

        async def sse_handler(request: web.Request):
            nonlocal sse_attempt
            sse_attempt += 1
            seen_last_event_ids.append(request.headers.get("Last-Event-ID"))
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            if sse_attempt == 1:
                await resp.write(b'id: 42\ndata: {"seqNum":1}\n\n')
                await resp.write_eof()
                return resp
            await resp.write(b'id: 43\ndata: {"seqNum":2}\n\n')
            sse_done.set()
            await asyncio.sleep(5)
            return resp

        async def redirect_to_host(request: web.Request):
            raise web.HTTPFound(location=f"http://127.0.0.1:{host_port}/api/platform/health")

        async def ws_redirect_to_host(request: web.Request):
            raise web.HTTPFound(location=f"ws://127.0.0.1:{host_port}/ws/bridge")

        async def ws_valid_redirect(request: web.Request):
            raise web.HTTPFound(location=f"ws://127.0.0.1:{mock_port}/ws")

        async def ws_loop_redirect(request: web.Request):
            raise web.HTTPFound(location=f"ws://127.0.0.1:{mock_port}/ws-loop")

        sse_eof_done = asyncio.Event()

        async def sse_truncated_eof(request: web.Request):
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(b'data: {"truncated":true')  # No blank line terminator before EOF
            await resp.write_eof()
            sse_eof_done.set()
            return resp

        async def ws_handler(request: web.Request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({"wsMsg": "hello"})
            ws_sent.set()
            try:
                async for _ in ws:
                    pass
            except asyncio.CancelledError:
                pass
            return ws

        mock_app = web.Application()
        mock_app.router.add_get("/sse", sse_handler)
        mock_app.router.add_get("/sse-truncated", sse_truncated_eof)
        mock_app.router.add_get("/evil-redirect", redirect_to_host)
        mock_app.router.add_get("/evil-ws-redirect", ws_redirect_to_host)
        mock_app.router.add_get("/ws-redirect", ws_valid_redirect)
        mock_app.router.add_get("/ws-loop", ws_loop_redirect)
        mock_app.router.add_get("/ws", ws_handler)
        runner = web.AppRunner(mock_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        mock_port = site._server.sockets[0].getsockname()[1]

        host = _make_host(tmp_path, port=host_port)
        host.signals._outbound._initial_backoff = 0.05
        host.signals._outbound._max_backoff = 0.2
        await host.start()
        try:
            # 1. SSE with Last-Event-ID resume across disconnect/reconnect
            sse_ch = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "Mock SSE", "kind": "sse", "url": f"http://127.0.0.1:{mock_port}/sse"},
                )
            )["channel"]
            await asyncio.wait_for(sse_done.wait(), 5.0)
            for _ in range(50):
                page = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": sse_ch["channelId"]})
                if len(page["items"]) >= 2:
                    break
                await asyncio.sleep(0.02)
            assert seen_last_event_ids[0] is None
            assert seen_last_event_ids[1] == "42"
            assert [r["payload"]["seqNum"] for r in page["items"]] == [1, 2]

            # 2. Outbound WebSocket ingestion
            ws_ch = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "Mock WS", "kind": "websocket", "url": f"ws://127.0.0.1:{mock_port}/ws"},
                )
            )["channel"]
            await asyncio.wait_for(ws_sent.wait(), 5.0)
            for _ in range(50):
                ws_page = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": ws_ch["channelId"]})
                if len(ws_page["items"]) >= 1:
                    break
                await asyncio.sleep(0.02)
            assert ws_page["items"][0]["payload"] == {"wsMsg": "hello"}

            # 3. Redirect targeting Host's own listening port is blocked & audited
            evil_ch = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "Evil Redirect",
                        "kind": "sse",
                        "url": f"http://127.0.0.1:{mock_port}/evil-redirect",
                    },
                )
            )["channel"]
            probe = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": evil_ch["channelId"]})
            assert probe["ok"] is False
            for _ in range(50):
                audit = await host.internal.call(USER_CALLER, "platform.signals.log", {"channelId": evil_ch["channelId"]})
                if any(e["code"] == "redirect_blocked" for e in audit["entries"]):
                    break
                await asyncio.sleep(0.02)
            assert any(e["code"] == "redirect_blocked" for e in audit["entries"])

            # 4. WebSocket redirect targeting Host's own listening port is blocked specifically as loopback
            evil_ws = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "Evil WS Redirect",
                        "kind": "websocket",
                        "url": f"ws://127.0.0.1:{mock_port}/evil-ws-redirect",
                    },
                )
            )["channel"]
            ws_probe = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": evil_ws["channelId"]})
            assert ws_probe["ok"] is False
            assert "Blocked loopback" in ws_probe["message"]
            for _ in range(50):
                ws_audit = await host.internal.call(USER_CALLER, "platform.signals.log", {"channelId": evil_ws["channelId"]})
                if any(e["code"] == "redirect_blocked" and "Blocked loopback" in e["detail"] for e in ws_audit["entries"]):
                    break
                await asyncio.sleep(0.02)
            assert any(
                e["code"] == "redirect_blocked" and "Blocked loopback" in e["detail"] for e in ws_audit["entries"]
            )

            # 5. Legitimate 1-hop WS redirect succeeds; >3-hop WS redirect loop is blocked
            redir_ws = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "Valid WS Redirect",
                        "kind": "websocket",
                        "url": f"ws://127.0.0.1:{mock_port}/ws-redirect",
                    },
                )
            )["channel"]
            redir_probe = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": redir_ws["channelId"]})
            assert redir_probe["ok"] is True and redir_probe["status"] == 101

            loop_ws = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "Loop WS Redirect",
                        "kind": "websocket",
                        "url": f"ws://127.0.0.1:{mock_port}/ws-loop",
                    },
                )
            )["channel"]
            loop_probe = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": loop_ws["channelId"]})
            assert loop_probe["ok"] is False and "Exceeded maximum redirects" in loop_probe["message"]

            # 6. Incomplete SSE frame without blank-line terminator on EOF is discarded (not ingested)
            trunc_sse = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "Truncated SSE",
                        "kind": "sse",
                        "url": f"http://127.0.0.1:{mock_port}/sse-truncated",
                    },
                )
            )["channel"]
            await asyncio.wait_for(sse_eof_done.wait(), 5.0)
            await asyncio.sleep(0.05)
            trunc_page = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": trunc_sse["channelId"]})
            assert trunc_page["items"] == []
        finally:
            await host.close()
            await runner.cleanup()

    asyncio.run(scenario())


def test_signal_safety_64bit_int_ai_escaping_update_atomicity_and_loopback_literals(tmp_path):
    from host.signals.models import RedirectBlockedError, validate_outbound_target

    async def scenario():
        # 1. Shorthand/integer/hex loopback literals are blocked immediately without DNS
        for bad_url in (
            "http://127.1:18769/api",
            "http://2130706433:18769/api",
            "http://0x7f000001:18769/api",
            "http://0:18769/api",
        ):
            with pytest.raises(RedirectBlockedError):
                await validate_outbound_target(
                    bad_url,
                    host_port=18769,
                    allowed_schemes=("http", "https"),
                    resolve_dns=False,
                )

        host = _make_host(tmp_path, port=18769)
        app = create_signal_app(host.signals)
        await host.start()
        try:
            sig_port = host.signal_server.bound_port
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{sig_port}") as client:
                c1 = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "Chan One", "kind": "webhook"},
                )
                c2 = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "Chan Two", "kind": "webhook"},
                )
                ch1, sec1 = c1["channel"], c1["secret"]
                ch2, sec2 = c2["channel"], c2["secret"]

                # 2. Failed update (duplicate name) must NOT overwrite stored secret
                with pytest.raises(ContractError) as conflict:
                    await host.internal.call(
                        USER_CALLER,
                        "platform.signals.configure",
                        {
                            "operation": "update",
                            "channelId": ch2["channelId"],
                            "name": "Chan One",
                            "secret": "should-never-be-saved",
                        },
                    )
                assert conflict.value.code == "already_exists"
                assert host.signals.secrets.read(ch2["channelId"]) == sec2

                # 3. 64-bit integer > 2^53-1 + quoted epoch string do not poison signals.read or signals.events
                sub_ep = _RecordingEndpoint(MOD_CALLER)
                host.router.receive(
                    sub_ep,
                    {"t": "sub", "sub": "s-big", "cap": "platform.signals.events"},
                    json.dumps({"channelId": ch1["channelId"]}).encode(),
                )
                ack, _ = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                assert ack["t"] == "result"
                for _ in range(50):
                    if host.signals._event_listeners:
                        break
                    await asyncio.sleep(0.01)

                r_big = await client.post(
                    f"/hooks/signals/{ch1['channelId']}",
                    headers={"X-Talyx-Secret": sec1, "Content-Type": "application/json"},
                    content=b'{"id":"sf-1","snowflake":9007199254740993,"time":"1734000000"}',
                )
                assert r_big.status_code == 200
                ev_env, ev_body = await asyncio.wait_for(sub_ep.queue.get(), 2.0)
                assert ev_env["t"] == "item"
                ev_rec = json.loads(ev_body)
                assert ev_rec["contentType"] == "text"
                assert ev_rec["eventTime"] == 1734000000000
                assert "9007199254740993" in ev_rec["payload"]

                read_res = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": ch1["channelId"]})
                assert len(read_res["items"]) == 1
                assert "9007199254740993" in read_res["items"][0]["payload"]

                # 4. Heavy JSON-escaping 14,000-quote payload stays strictly under AI ANSWER_LIMIT (20,000 chars)
                heavy_quotes = '"' * 14_000
                r_esc = await client.post(
                    f"/hooks/signals/{ch1['channelId']}",
                    headers={"X-Talyx-Secret": sec1, "Content-Type": "text/plain"},
                    content=heavy_quotes.encode("utf-8"),
                )
                assert r_esc.status_code == 200
                ai_page = await host.internal.call(
                    AI_CALLER,
                    "platform.signals.read",
                    {"channelId": ch1["channelId"], "afterSeq": ev_rec["seq"], "limit": 10},
                )
                assert len(json.dumps(ai_page, ensure_ascii=False, separators=(",", ":"))) <= 18_500
                assert len(ai_page["items"]) == 1
                assert ai_page["items"][0]["payloadTruncated"] is True
        finally:
            await host.close()

    asyncio.run(scenario())


def test_dedicated_signal_port_control_plane_guard_and_port_conflict(tmp_path):
    import socket

    from fastapi.testclient import TestClient

    async def scenario():
        # Occupy a port to force deterministic port_conflict on startup
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = int(blocker.getsockname()[1])

        free_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        free_sock.bind(("127.0.0.1", 0))
        rebind_port = int(free_sock.getsockname()[1])
        free_sock.close()

        host = _make_host(tmp_path, port=18770, signal_port=occupied_port)
        try:
            await host.start()
            status = await host.internal.call(USER_CALLER, "platform.signals.status", {})
            assert status["state"] == "port_conflict"
            assert status["boundPort"] is None
            assert status["hasEnabledWebhooks"] is False

            created = await host.internal.call(
                USER_CALLER,
                "platform.signals.configure",
                {"operation": "create", "name": "Conflict Hook", "kind": "webhook"},
            )
            ch = created["channel"]
            assert ch["state"] == "error"
            assert ch["webhookUrl"] is None
            status2 = await host.internal.call(USER_CALLER, "platform.signals.status", {})
            assert status2["hasEnabledWebhooks"] is True
            probe_fail = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": ch["channelId"]})
            assert probe_fail["ok"] is False

            # Cannot configure signalWebhookPort == main Host port
            with pytest.raises(ContractError) as same_port_err:
                await host.internal.call(
                    USER_CALLER,
                    "platform.settings.write",
                    {"module": "platform", "workspaceId": "global", "values": {"signalWebhookPort": 18770}},
                )
            assert same_port_err.value.code == "invalid_input"

            # Rebind to free port immediately recovers listener and updates webhook URL
            await host.internal.call(
                USER_CALLER,
                "platform.settings.write",
                {"module": "platform", "workspaceId": "global", "values": {"signalWebhookPort": rebind_port}},
            )
            status3 = await host.internal.call(USER_CALLER, "platform.signals.status", {})
            assert status3["state"] == "listening" and status3["boundPort"] == rebind_port
            probe_ok = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": ch["channelId"]})
            assert probe_ok["ok"] is True and probe_ok["seq"] is None

            # Dedicated signal port returns 404 JSON for control-plane paths
            async with httpx.AsyncClient(trust_env=False, base_url=f"http://127.0.0.1:{rebind_port}") as sig_client:
                for forbidden_path in ("/", "/ws/bridge", "/api/platform/health", "/mcp", "/docs"):
                    resp = await sig_client.get(forbidden_path)
                    assert resp.status_code == 404, f"{forbidden_path} returned {resp.status_code}"
                    assert resp.json()["error"]["code"] == "not_found"

            # Main port LocalControlPlaneGuard blocks non-local Host and reverse-proxy headers on HTTP and WebSocket
            main_app = create_app(host)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main_app),
                base_url="http://127.0.0.1:18770",
            ) as main_client:
                # Localhost on another port (Vite proxy) is allowed
                ok_vite = await main_client.get("/api/platform/health", headers={"Host": "127.0.0.1:5173"})
                assert ok_vite.status_code == 200
                # Tunnel Host rejected
                bad_host = await main_client.get("/api/platform/health", headers={"Host": "abc.ngrok-free.app"})
                assert bad_host.status_code == 403
                # Reverse-proxy headers rejected even with local Host
                for hdr_name, hdr_val in (
                    ("X-Forwarded-For", "203.0.113.5"),
                    ("X-Forwarded-Host", "abc.ngrok-free.app"),
                    ("Forwarded", "for=203.0.113.5"),
                    ("CF-Connecting-IP", "203.0.113.5"),
                    ("X-Real-IP", "203.0.113.5"),
                ):
                    bad_fwd = await main_client.get("/api/platform/health", headers={hdr_name: hdr_val})
                    assert bad_fwd.status_code == 403, f"{hdr_name} was not rejected"

            # WebSocket /ws/bridge also blocked by pure ASGI guard when forwarded or non-local Host
            ws_client = TestClient(main_app, base_url="http://127.0.0.1:18770")
            with pytest.raises(Exception):  # noqa: B017
                with ws_client.websocket_connect(
                    "/ws/bridge",
                    headers={"Origin": "http://127.0.0.1:18770", "X-Forwarded-For": "203.0.113.9"},
                ):
                    pass
            with pytest.raises(Exception):  # noqa: B017
                with ws_client.websocket_connect(
                    "/ws/bridge",
                    headers={"Host": "evil.trycloudflare.com", "Origin": "http://127.0.0.1:18770"},
                ):
                    pass
        finally:
            blocker.close()
            await host.close()

    asyncio.run(scenario())


def test_tradingview_body_secret_query_token_default_dedup_and_large_payload_slicing(tmp_path):
    async def scenario():
        host = _make_host(tmp_path, port=18771, signal_port=0)
        await host.start()
        try:
            sig_port = host.signal_server.bound_port
            assert sig_port is not None
            async with httpx.AsyncClient(trust_env=False, base_url=f"http://127.0.0.1:{sig_port}") as client:
                # 1. body_secret (TradingView text/plain + BOM + >53-bit int -> secret stripped BEFORE fallback encoding)
                created_bs = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "TV Body", "kind": "webhook", "authMode": "body_secret"},
                )
                bs_ch, bs_secret = created_bs["channel"], created_bs["secret"]
                assert bs_ch["authMode"] == "body_secret"
                assert bs_ch["secretField"] == "secret"
                assert bs_ch["dedupMode"] == "header_only"

                # Invalid secret / non-string secret / non-JSON -> 401
                for bad_body in (
                    b'{"secret":"wrong","msg":"x"}',
                    b'{"secret":12345,"msg":"x"}',
                    b"not json at all",
                ):
                    r_bad = await client.post(
                        f"/hooks/signals/{bs_ch['channelId']}",
                        headers={"Content-Type": "text/plain; charset=utf-8"},
                        content=bad_body,
                    )
                    assert r_bad.status_code == 401

                # Valid TradingView text/plain with BOM + 64-bit integer
                tv_raw = (
                    b"\xef\xbb\xbf"
                    + json.dumps({"secret": bs_secret, "id": 1, "symbol": "NASDAQ:AAPL", "big": 9007199254740995}).encode("utf-8")
                )
                r_tv1 = await client.post(
                    f"/hooks/signals/{bs_ch['channelId']}",
                    headers={"Content-Type": "text/plain; charset=utf-8"},
                    content=tv_raw,
                )
                assert r_tv1.status_code == 200 and r_tv1.json()["accepted"] == 1
                # Default dedupMode="header_only": second payload with same "id": 1 is ALSO accepted
                r_tv2 = await client.post(
                    f"/hooks/signals/{bs_ch['channelId']}",
                    headers={"Content-Type": "text/plain; charset=utf-8"},
                    content=tv_raw,
                )
                assert r_tv2.status_code == 200 and r_tv2.json()["accepted"] == 1

                # Stored records & audit log must NEVER contain bs_secret even when >53-bit fell back to text
                read_bs = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": bs_ch["channelId"]})
                assert len(read_bs["items"]) == 2
                assert bs_secret not in json.dumps(read_bs)
                assert "9007199254740995" in str(read_bs["items"][0]["payload"])

                # Dry-run test on body_secret succeeds with 0 new records
                probe_bs = await host.internal.call(AI_CALLER, "platform.signals.test", {"channelId": bs_ch["channelId"]})
                assert probe_bs["ok"] is True and probe_bs["seq"] is None
                read_bs_after = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": bs_ch["channelId"]})
                assert len(read_bs_after["items"]) == 2

                # 2. query_token -> list URL has placeholder only, never real secret
                created_qt = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "TV Query", "kind": "webhook", "authMode": "query_token"},
                )
                qt_ch, qt_secret = created_qt["channel"], created_qt["secret"]
                assert qt_ch["webhookUrl"].endswith("?token=<secret>")
                assert qt_secret not in json.dumps(await host.internal.call(USER_CALLER, "platform.signals.channels", {}))
                assert (await client.post(f"/hooks/signals/{qt_ch['channelId']}?token=wrong", content="hi")).status_code == 401
                r_qt = await client.post(f"/hooks/signals/{qt_ch['channelId']}?token={qt_secret}", content="hello plain")
                assert r_qt.status_code == 200 and r_qt.json()["accepted"] == 1
                probe_qt = await host.internal.call(AI_CALLER, "platform.signals.test", {"channelId": qt_ch["channelId"]})
                assert probe_qt["ok"] is True
                qt_logs = await host.internal.call(AI_CALLER, "platform.signals.log", {"channelId": qt_ch["channelId"]})
                assert qt_secret not in json.dumps(qt_logs)

                # Missing secret makes signals.test return ok=False
                host.signals.secrets.write(qt_ch["channelId"], None)
                probe_missing = await host.internal.call(AI_CALLER, "platform.signals.test", {"channelId": qt_ch["channelId"]})
                assert probe_missing["ok"] is False

                # 3. 50 KB signal lossless AI slicing via seq + payloadOffset, plus desc order & 64-bit bounds
                large_text = "".join(f"[{i:05d}]" for i in range(7200))  # 50,400 chars
                sim_large = await host.internal.call(
                    USER_CALLER,
                    "platform.signals.simulate",
                    {"channelId": bs_ch["channelId"], "payload": large_text, "contentType": "text"},
                )
                large_seq = sim_large["seqs"][0]
                desc_page = await host.internal.call(
                    AI_CALLER,
                    "platform.signals.read",
                    {"channelId": bs_ch["channelId"], "order": "desc", "limit": 2},
                )
                assert desc_page["items"][0]["seq"] == large_seq
                assert desc_page["items"][0]["totalPayloadChars"] == len(large_text)

                reassembled = []
                offset = 0
                while True:
                    chunk_page = await host.internal.call(
                        AI_CALLER,
                        "platform.signals.read",
                        {"channelId": bs_ch["channelId"], "seq": large_seq, "payloadOffset": offset},
                    )
                    assert len(json.dumps(chunk_page, ensure_ascii=False)) <= 18_500
                    rec = chunk_page["items"][0]
                    reassembled.append(rec["payload"])
                    assert rec["totalPayloadChars"] == len(large_text)
                    nxt = rec["nextPayloadOffset"]
                    if nxt is None:
                        break
                    assert nxt > offset
                    offset = nxt
                assert "".join(reassembled) == large_text

                # 64-bit integer overflow via string cursor or direct service call rejected cleanly as invalid_input
                with pytest.raises(ContractError) as ovf_cur:
                    await host.internal.call(AI_CALLER, "platform.signals.read", {"cursor": str(1 << 70)})
                assert ovf_cur.value.code == "invalid_input"
                with pytest.raises(ContractError) as ovf_direct:
                    await host.signals.read(since=1 << 70)
                assert ovf_direct.value.code == "invalid_input"

                # Future cursor rejected with cursor_out_of_range
                with pytest.raises(ContractError) as cur_err:
                    async for _ in host.signals.events(bs_ch["channelId"], str(large_seq + 500)):
                        pass
                assert cur_err.value.code == "cursor_out_of_range"
        finally:
            await host.close()

    asyncio.run(scenario())


def test_outbound_reliability_subscribe_message_content_type_missing_secret_and_malformed_redirect(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "127.0.0.1,localhost"})
        ws_received_sub = asyncio.Event()
        ws_sub_texts: list[str] = []
        auth_hit_count = 0

        async def bad_redirect_handler(request: web.Request):
            return web.Response(status=302, headers={"Location": "http://example.com:99999/"})

        async def html_sse_handler(request: web.Request):
            return web.Response(status=200, text="<html>not sse</html>", content_type="text/html")

        async def auth_endpoint_handler(request: web.Request):
            nonlocal auth_hit_count
            auth_hit_count += 1
            return web.Response(status=401, text="unauthorized")

        async def ws_sub_handler(request: web.Request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            msg = await ws.receive()
            if msg.type == web.WSMsgType.TEXT:
                ws_sub_texts.append(msg.data)
                ws_received_sub.set()
                await ws.send_json({"subscribed": True, "echo": msg.data})
            try:
                async for _ in ws:
                    pass
            except asyncio.CancelledError:
                pass
            return ws

        mock_app = web.Application()
        mock_app.router.add_get("/bad-redir", bad_redirect_handler)
        mock_app.router.add_get("/html-sse", html_sse_handler)
        mock_app.router.add_get("/auth-sse", auth_endpoint_handler)
        mock_app.router.add_get("/ws-sub", ws_sub_handler)
        runner = web.AppRunner(mock_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        mock_port = site._server.sockets[0].getsockname()[1]

        host = _make_host(tmp_path, port=18772, signal_port=0)
        host.signals._outbound._initial_backoff = 0.05
        host.signals._outbound._max_backoff = 0.5
        await host.start()
        try:
            # 1. Malformed redirect Location -> controlled redirect_blocked error, no crash
            bad_redir = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "Bad Redir", "kind": "sse", "url": f"http://127.0.0.1:{mock_port}/bad-redir"},
                )
            )["channel"]
            redir_probe = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": bad_redir["channelId"]})
            assert redir_probe["ok"] is False

            # 2. SSE returning 200 text/html fails probe with invalid_content_type
            html_sse = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "HTML SSE", "kind": "sse", "url": f"http://127.0.0.1:{mock_port}/html-sse"},
                )
            )["channel"]
            html_probe = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": html_sse["channelId"]})
            assert html_probe["ok"] is False and "text/event-stream" in html_probe["message"]

            # 3. WS subscribeMessage sent immediately on connect
            ws_sub_ch = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "WS Sub",
                        "kind": "websocket",
                        "url": f"ws://127.0.0.1:{mock_port}/ws-sub",
                        "subscribeMessage": '{"op":"subscribe","topic":"alerts"}',
                    },
                )
            )["channel"]
            await asyncio.wait_for(ws_received_sub.wait(), 5.0)
            assert ws_sub_texts == ['{"op":"subscribe","topic":"alerts"}']
            for _ in range(50):
                page = await host.internal.call(MOD_CALLER, "platform.signals.read", {"channelId": ws_sub_ch["channelId"]})
                if page["items"]:
                    break
                await asyncio.sleep(0.02)
            assert page["items"][0]["payload"]["subscribed"] is True

            # 4. Validation: embedded creds rejected, duplicate headers rejected, clearSecret with authMode!=none rejected, bearer->header resets headerName
            with pytest.raises(ContractError):
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "create", "name": "Cred URL", "kind": "sse", "url": f"http://user:pass@127.0.0.1:{mock_port}/html-sse"},
                )
            with pytest.raises(ContractError):
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "Dup Hdr",
                        "kind": "sse",
                        "url": f"http://127.0.0.1:{mock_port}/html-sse",
                        "headers": {"X-Custom": "1", "x-custom": "2"},
                    },
                )
            auth_ch = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {
                        "operation": "create",
                        "name": "Auth SSE",
                        "kind": "sse",
                        "enabled": False,
                        "url": f"http://127.0.0.1:{mock_port}/auth-sse",
                        "authMode": "bearer",
                        "secret": "initial-secret",
                    },
                )
            )["channel"]
            with pytest.raises(ContractError):
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "update", "channelId": auth_ch["channelId"], "clearSecret": True},
                )
            switched = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "update", "channelId": auth_ch["channelId"], "authMode": "header"},
                )
            )["channel"]
            assert switched["headerName"] == "X-Talyx-Secret"

            # 5. Missing secret suspends auth-required outbound channel in error state with ZERO network requests
            host.signals.secrets.write(auth_ch["channelId"], None)
            await host.internal.call(
                USER_CALLER,
                "platform.signals.configure",
                {"operation": "update", "channelId": auth_ch["channelId"], "enabled": True, "authMode": "none"},
            )
            # Re-enable with header auth via DB directly to simulate post-migration missing secret
            await host.signals.store.io(
                host.signals.store.update_channel,
                auth_ch["channelId"],
                name="Auth SSE",
                enabled=True,
                config={**switched, "url": f"http://127.0.0.1:{mock_port}/auth-sse", "authMode": "header", "authHeaderName": "X-Talyx-Secret", "headers": {}, "dedupMode": "header_only", "subscribeMessage": None},
            )
            auth_hit_count = 0
            host.signals._outbound.sync(await host.signals.store.io(host.signals.store.get_channel, auth_ch["channelId"]))
            await asyncio.sleep(0.15)
            assert auth_hit_count == 0
            ch_list = await host.internal.call(USER_CALLER, "platform.signals.channels", {})
            auth_proj = next(c for c in ch_list if c["channelId"] == auth_ch["channelId"])
            assert auth_proj["state"] == "error"
            missing_probe = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": auth_ch["channelId"]})
            assert missing_probe["ok"] is False and auth_hit_count == 0

            # 6. User can disable an outbound channel whose secret is missing, while re-enabling still requires secret
            disabled = (
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "update", "channelId": auth_ch["channelId"], "enabled": False},
                )
            )["channel"]
            assert disabled["enabled"] is False and disabled["state"] == "disabled"
            with pytest.raises(ContractError) as missing_reenable:
                await host.internal.call(
                    USER_CALLER,
                    "platform.signals.configure",
                    {"operation": "update", "channelId": auth_ch["channelId"], "enabled": True},
                )
            assert missing_reenable.value.code == "invalid_input"
        finally:
            await host.close()
            await runner.cleanup()

    asyncio.run(scenario())


def test_host_guard_connector_blocks_proxy_dns_rebinding_to_host_port():
    from types import SimpleNamespace

    from host.signals.models import RedirectBlockedError
    from host.signals.outbound import _HostGuardConnector

    async def scenario():
        connector = _HostGuardConnector(lambda: (8000, 8752), use_dns_cache=False)
        try:
            async def fake_resolve_loopback(host, port, **kwargs):
                return [{"host": "127.0.0.1", "port": port}]

            async def fake_resolve_public(host, port, **kwargs):
                return [{"host": "93.184.216.34", "port": port}]

            # Blocked port with domain resolving to loopback -> blocked before proxy dials
            connector._resolver.resolve = fake_resolve_loopback  # type: ignore[method-assign]
            req_blocked = SimpleNamespace(host="rebind.example.test")
            with pytest.raises(RedirectBlockedError):
                await connector._pin_proxy_target(req_blocked, 8000)
            with pytest.raises(RedirectBlockedError):
                await connector._pin_proxy_target(req_blocked, 8752)

            # Blocked port with domain resolving to public IP -> pinned to validated non-loopback IP
            connector._resolver.resolve = fake_resolve_public  # type: ignore[method-assign]
            pinned = await connector._pin_proxy_target(req_blocked, 8000)
            assert pinned == "93.184.216.34"

            # Non-blocked port -> returns None so normal proxy remote DNS stays unaffected
            assert await connector._pin_proxy_target(req_blocked, 443) is None
        finally:
            await connector.close()

    asyncio.run(scenario())


def test_signal_overflow_drains_records_before_overflow_control_and_preserves_terminal(tmp_path):
    from host.signals.service import SignalService

    async def scenario():
        host = _make_host(tmp_path, port=18791)
        await host.start()
        try:
            q_overflow: asyncio.Queue = asyncio.Queue(maxsize=2)
            q_overflow.put_nowait(("record", {"seq": 1, "channelId": "sig_a"}))
            q_overflow.put_nowait(("record", {"seq": 2, "channelId": "sig_a"}))
            host.signals._event_listeners.add(("sig_a", q_overflow))
            host.signals._broadcast_records([{"seq": 3, "channelId": "sig_a"}])
            # First item delivered MUST be overflow (stale records drained so cursor never skips seq 1)
            assert q_overflow.get_nowait() == ("control", "overflow")
            assert q_overflow.empty()
            host.signals._event_listeners.discard(("sig_a", q_overflow))

            # Terminal control ahead of overflow must be preserved
            q_term: asyncio.Queue = asyncio.Queue(maxsize=2)
            q_term.put_nowait(("control", "channel_disabled"))
            q_term.put_nowait(("record", {"seq": 10, "channelId": "sig_b"}))
            SignalService._enqueue_overflow(q_term)
            assert q_term.get_nowait() == ("control", "channel_disabled")
            assert q_term.get_nowait() == ("control", "overflow")
        finally:
            await host.close()

    asyncio.run(scenario())


def test_signal_probe_body_secret_field_probe_and_query_token_redaction(tmp_path):
    from unittest import mock

    async def scenario():
        host = _make_host(tmp_path, port=18792)
        await host.start()
        try:
            # 1. body_secret with secretField == "probe" passes dry-run probe
            created = await host.internal.call(
                USER_CALLER,
                "platform.signals.configure",
                {
                    "operation": "create",
                    "name": "Probe Field Hook",
                    "kind": "webhook",
                    "authMode": "body_secret",
                    "secretField": "probe",
                },
            )
            ch_id = created["channel"]["channelId"]
            res = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": ch_id})
            assert res["ok"] is True and res["status"] == 200

            # 2. query_token transport exception redacts both raw and percent-encoded secret
            qt = await host.internal.call(
                USER_CALLER,
                "platform.signals.configure",
                {
                    "operation": "create",
                    "name": "QT Hook",
                    "kind": "webhook",
                    "authMode": "query_token",
                    "secret": "a+b/c=d",
                },
            )
            qt_id = qt["channel"]["channelId"]

            async def boom_post(self_client, url, **kwargs):
                raise httpx.ConnectError(f"Failed connecting to {url}")

            with mock.patch.object(httpx.AsyncClient, "post", new=boom_post):
                err_res = await host.internal.call(USER_CALLER, "platform.signals.test", {"channelId": qt_id})
            assert err_res["ok"] is False
            assert "a+b/c=d" not in err_res["message"]
            assert "a%2Bb%2Fc%3Dd" not in err_res["message"]
            assert "[REDACTED]" in err_res["message"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_ai_single_record_lossless_slicing_under_heavy_escaping_and_audit_tumbling_window(tmp_path):
    async def scenario():
        host = _make_host(tmp_path, port=18793)
        await host.start()
        try:
            created = await host.internal.call(
                USER_CALLER,
                "platform.signals.configure",
                {"operation": "create", "name": "Escape Hook", "kind": "webhook"},
            )
            ch_id = created["channel"]["channelId"]
            # 10,000 raw chars (<= 14,000) that expand past AI_PAGE_BUDGET_CHARS when JSON-escaped
            heavy_text = ('"\\' * 5000)
            sim = await host.internal.call(
                USER_CALLER,
                "platform.signals.simulate",
                {"channelId": ch_id, "payload": heavy_text, "contentType": "text"},
            )
            seq = sim["seqs"][0]
            reconstructed: list[str] = []
            offset = 0
            for _ in range(10):
                page = await host.internal.call(
                    AI_CALLER,
                    "platform.signals.read",
                    {"channelId": ch_id, "seq": seq, "payloadOffset": offset},
                )
                assert len(page["items"]) == 1
                item = page["items"][0]
                assert item["payloadOffset"] == offset
                assert item["totalPayloadChars"] == len(heavy_text)
                reconstructed.append(item["payload"])
                if item["nextPayloadOffset"] is None:
                    break
                offset = item["nextPayloadOffset"]
            assert "".join(reconstructed) == heavy_text

            # Audit folding uses a fixed 60s tumbling window (does not stay buried forever)
            e1 = await host.signals.store.io(
                host.signals.store.append_audit,
                channel_id=ch_id,
                channel_name="Escape Hook",
                direction="outbound",
                outcome="error",
                code="connection_error",
                detail="timed out",
                timestamp=1_000_000,
            )
            e2 = await host.signals.store.io(
                host.signals.store.append_audit,
                channel_id=ch_id,
                channel_name="Escape Hook",
                direction="outbound",
                outcome="error",
                code="connection_error",
                detail="timed out",
                timestamp=1_050_000,
            )
            assert e2["id"] == e1["id"] and "×2" in e2["detail"]
            # Insert a newer unrelated audit entry, then emit the same error past the 60s tumbling window
            other = await host.signals.store.io(
                host.signals.store.append_audit,
                channel_id=ch_id,
                channel_name="Escape Hook",
                direction="inbound",
                outcome="accepted",
                code="accepted",
                detail="ok",
                timestamp=1_055_000,
            )
            e3 = await host.signals.store.io(
                host.signals.store.append_audit,
                channel_id=ch_id,
                channel_name="Escape Hook",
                direction="outbound",
                outcome="error",
                code="connection_error",
                detail="timed out",
                timestamp=1_070_000,
            )
            assert e3["id"] > other["id"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_outbound_sse_idle_reconnect_backoff_reset_and_last_event_id_durability(tmp_path):
    from aiohttp import web

    from host.signals.outbound import OutboundManager

    async def scenario():
        seen_last_ids: list[str | None] = []
        second_sent = asyncio.Event()
        conn_count = 0

        async def sse_idle_handler(request: web.Request) -> web.StreamResponse:
            nonlocal conn_count
            conn_count += 1
            seen_last_ids.append(request.headers.get("Last-Event-ID"))
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            if conn_count == 1:
                await resp.write(b'id: ev-1\ndata: {"n": 1}\n\n')
                # Stay idle past sse_read_timeout so client triggers seamless reconnect
                await asyncio.sleep(5.0)
            else:
                await resp.write(b'id: ev-2\ndata: {"n": 2}\n\n')
                second_sent.set()
                await asyncio.sleep(5.0)
            return resp

        app = web.Application()
        app.router.add_get("/sse-idle", sse_idle_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = int(site._server.sockets[0].getsockname()[1])

        events_seen: list[tuple[str, str | None]] = []
        states_seen: list[tuple[str, str | None]] = []
        last_ids_persisted: list[str] = []
        fail_next_emit = {"armed": False}

        async def on_message(cid: str, raw_text: str, sse_id: str | None) -> None:
            if fail_next_emit["armed"]:
                fail_next_emit["armed"] = False
                raise RuntimeError("transient db error")
            events_seen.append((raw_text, sse_id))

        async def on_state(cid: str, state: str, problem: str | None, code: str | None, status: int | None) -> None:
            states_seen.append((state, code))

        async def on_last_id(cid: str, eid: str) -> None:
            last_ids_persisted.append(eid)

        async def read_secret(_cid: str) -> str | None:
            return None

        mgr = OutboundManager(
            host_port_fn=lambda: 18799,
            read_secret=read_secret,
            on_message=on_message,
            on_state=on_state,
            on_last_event_id=on_last_id,
            redactor=lambda s: s,
            initial_backoff=0.05,
            max_backoff=0.5,
            sse_read_timeout=0.15,
            min_healthy_uptime=0.05,
        )
        try:
            channel = {
                "channelId": "sig_idle_sse",
                "name": "Idle SSE",
                "kind": "sse",
                "enabled": True,
                "lastEventId": None,
                "config": {
                    "url": f"http://127.0.0.1:{port}/sse-idle",
                    "headers": {},
                    "authMode": "none",
                    "authHeaderName": "Authorization",
                    "dedupMode": "header_only",
                    "subscribeMessage": None,
                },
            }
            mgr.sync(channel)
            await asyncio.wait_for(second_sent.wait(), 5.0)
            await asyncio.sleep(0.05)
            # Reconnected seamlessly with Last-Event-ID=ev-1 and NO connection_error
            assert seen_last_ids[:2] == [None, "ev-1"]
            assert ("{\"n\": 1}", "ev-1") in events_seen
            assert ("{\"n\": 2}", "ev-2") in events_seen
            assert not any(code == "connection_error" for _, code in states_seen)

            # Verify lastEventId is NOT persisted if _emit_message fails
            mgr.stop_channel("sig_idle_sse")
            await asyncio.sleep(0.05)

            class _FakeStream:
                async def iter_chunked(self, _n: int):
                    yield b'id: ev-fail\ndata: {"bad": true}\n\n'

            class _FakeResp:
                content = _FakeStream()

            fail_next_emit["armed"] = True
            durable_ch = {"channelId": "sig_dur", "lastEventId": "ev-prev"}
            mgr._tasks["sig_dur"] = asyncio.current_task()  # type: ignore[assignment]
            try:
                with pytest.raises(RuntimeError, match="transient db error"):
                    await mgr._read_sse_stream(durable_ch, _FakeResp())  # type: ignore[arg-type]
            finally:
                mgr._tasks.pop("sig_dur", None)
            assert durable_ch["lastEventId"] == "ev-prev"
            assert "ev-fail" not in last_ids_persisted
        finally:
            await mgr.close()
            await runner.cleanup()

    asyncio.run(scenario())


def test_outbound_healthy_session_exception_resets_backoff():
    from host.signals.outbound import OutboundManager

    async def scenario():
        sleeps: list[float] = []
        attempt = {"n": 0}
        done = asyncio.Event()

        async def read_secret(_cid: str) -> str | None:
            return None

        mgr = OutboundManager(
            host_port_fn=lambda: 18799,
            read_secret=read_secret,
            on_message=lambda *_a: asyncio.sleep(0),
            on_state=lambda *_a: asyncio.sleep(0),
            on_last_event_id=lambda *_a: asyncio.sleep(0),
            redactor=lambda s: s,
            initial_backoff=0.1,
            max_backoff=1.6,
            min_healthy_uptime=0.05,
        )

        async def fake_consume(channel, secret, *, on_healthy=None):
            attempt["n"] += 1
            if attempt["n"] <= 2:
                raise OSError("initial failure")
            if attempt["n"] == 3:
                if on_healthy is not None:
                    on_healthy()
                raise OSError("drop after healthy session")
            done.set()
            raise asyncio.CancelledError

        async def fake_sleep(seconds: float) -> bool:
            sleeps.append(seconds)
            return False

        mgr._consume_sse = fake_consume  # type: ignore[method-assign]
        mgr._sleep_backoff = fake_sleep  # type: ignore[method-assign]
        channel = {
            "channelId": "sig_bk",
            "name": "BK",
            "kind": "sse",
            "enabled": True,
            "lastEventId": None,
            "config": {"url": "http://127.0.0.1:9999/sse", "authMode": "none", "headers": {}},
        }
        try:
            mgr.sync(channel)
            await asyncio.wait_for(done.wait(), 3.0)
            # Failures 1 & 2 escalate (0.1 -> 0.2); attempt 3 ran healthy before OSError so backoff resets to 0.1
            assert sleeps == [0.1, 0.2, 0.1]
        finally:
            await mgr.close()

    asyncio.run(scenario())


def test_sse_ignores_heartbeat_event_and_export_skeleton_redacts_sensitive_headers(tmp_path):
    """SSE client ignores event: heartbeat without emitting records, and export_skeleton redacts sensitive custom headers."""
    import sqlite3

    from host.signals.outbound import OutboundManager
    from host.signals.store import SignalStore

    async def scenario():
        messages: list[tuple[str, str, str | None]] = []
        healthy_ticks = 0

        async def on_message(cid: str, text: str, eid: str | None) -> None:
            messages.append((cid, text, eid))

        async def on_state(*_args) -> None:
            return None

        async def on_last_event_id(*_args) -> None:
            return None

        async def read_secret(_cid: str) -> str | None:
            return None

        def mark_healthy() -> None:
            nonlocal healthy_ticks
            healthy_ticks += 1

        mgr = OutboundManager(
            host_port_fn=lambda: 18799,
            read_secret=read_secret,
            on_message=on_message,
            on_state=on_state,
            on_last_event_id=on_last_event_id,
            redactor=lambda s: s,
        )

        class _FakeStream:
            async def iter_chunked(self, _size: int):
                yield (
                    b"event: heartbeat\n"
                    b"data: {\"ts\": 1}\n\n"
                    b"event: HEARTBEAT\n"
                    b"data: keepalive\n\n"
                    b"id: ev-2\n"
                    b"data: {\"symbol\":\"BTCUSDT\",\"action\":\"buy\"}\n\n"
                    b"event: alert\n"
                    b"id: ev-3\n"
                    b"data: {\"symbol\":\"ETHUSDT\",\"action\":\"sell\"}\n\n"
                )

        class _FakeResp:
            content = _FakeStream()

        ch = {"channelId": "sig_hb", "lastEventId": None}
        mgr._tasks["sig_hb"] = asyncio.current_task()  # type: ignore[assignment]
        try:
            received_any = await mgr._read_sse_stream(ch, _FakeResp(), on_healthy=mark_healthy)  # type: ignore[arg-type]
        finally:
            mgr._tasks.pop("sig_hb", None)
            await mgr.close()

        assert received_any is True
        assert healthy_ticks >= 2
        # Heartbeat frames were ignored; only real events were emitted
        assert len(messages) == 2
        assert messages[0] == ("sig_hb", '{"symbol":"BTCUSDT","action":"buy"}', "ev-2")
        assert messages[1] == ("sig_hb", '{"symbol":"ETHUSDT","action":"sell"}', "ev-3")
        assert ch["lastEventId"] == "ev-3"

    asyncio.run(scenario())

    # Export skeleton must redact sensitive outbound custom headers without altering live store
    store = SignalStore(tmp_path / "live")
    try:
        created = store.create_channel(
            name="Sensitive Outbound",
            kind="sse",
            enabled=True,
            config={
                "url": "https://feed.example.com/events",
                "authMode": "none",
                "authHeaderName": "Authorization",
                "dedupMode": "header_only",
                "subscribeMessage": None,
                "headers": {
                    "X-Client": "talyx-desktop",
                    "Accept-Language": "en-US",
                    "X-API-Key": "super-secret-api-key",
                    "Authorization": "Bearer live-secret-token",
                    "X-Auth-Token": "tok-abc-123456",
                    "X-Custom-Header": "Bearer inline-bearer-999999",
                    "X-Webhook-Secret": "whsec_987654321",
                },
            },
        )
        exported_db = tmp_path / "exported" / "signals.sqlite"
        store.export_skeleton(exported_db)

        # Live store retains original headers untouched
        live_ch = store.get_channel(created["channelId"])
        assert live_ch is not None
        assert live_ch["config"]["headers"]["X-API-Key"] == "super-secret-api-key"
        assert live_ch["config"]["headers"]["Authorization"] == "Bearer live-secret-token"

        # Exported skeleton DB redacts sensitive header values and preserves non-sensitive ones
        conn = sqlite3.connect(str(exported_db))
        try:
            row = conn.execute("SELECT config_json FROM signal_channels WHERE channel_id = ?", (created["channelId"],)).fetchone()
            assert row is not None
            exported_cfg = json.loads(row[0])
            headers = exported_cfg["headers"]
            assert headers["X-Client"] == "talyx-desktop"
            assert headers["Accept-Language"] == "en-US"
            assert headers["X-API-Key"] == "[REDACTED]"
            assert headers["Authorization"] == "[REDACTED]"
            assert headers["X-Auth-Token"] == "[REDACTED]"
            assert headers["X-Custom-Header"] == "[REDACTED]"
            assert headers["X-Webhook-Secret"] == "[REDACTED]"
        finally:
            conn.close()
    finally:
        asyncio.run(store.close())
