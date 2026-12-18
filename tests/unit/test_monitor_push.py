"""Exercise the actual monitor and durable notification service with isolated channels only."""
import asyncio
import json
import time
from collections import Counter
from datetime import datetime
from types import SimpleNamespace

from host.notifications import ChannelSecrets, NotificationService
from host.secrets import MemorySecrets, Secrets
from modules.market.backend import monitor_push
from modules.market.backend.monitor import Monitor
from modules.market.backend.workspace_store import WorkspaceStore

CODE = "000425.SZ"
STAMP = int(datetime.fromisoformat("2026-12-10T10:02:10+08:00").timestamp() * 1000)


def monitor(tmp_path, call, tasks):
    m = Monitor(SimpleNamespace(workspace_store=WorkspaceStore(tmp_path / "monitor.sqlite"),
                                ctx=SimpleNamespace(call=call), track_task=tasks.append))
    m.config["stocks"][CODE] = dict(name="徐工机械", enabled=True, sound=True, cooldown=0,
                                     rules=[dict(kind="crossUp", value=10, minutes=5)])
    m.smart.mode = "direction"
    return m


def feed(m, n, price):
    stamp = STAMP + n * 3000
    m.accept(CODE, dict(price=price, time=stamp, prevClose=10, high=11, low=9), stamp)


def smart(level, five, **kwargs):
    return dict(level=level, five=five, label="拉升", code=CODE, price=10.5, time=STAMP, **kwargs)


def test_monitor_push_opt_in_filter_and_disable(tmp_path):
    async def run():
        sent, tasks = [], []

        async def call(method, payload):
            if method.endswith(".channels"):
                return [dict(id="c", kind="telegram", enabled=True, configured=True, name="手机", settings={"chatId":"private"})]
            sent.append(payload)
            return {"deliveries": [dict(status="sent", attempts=1)]}

        m = monitor(tmp_path, call, tasks)
        push = m.push
        push.smart([smart(2, 4)])
        assert not tasks and not push.pending
        settings = await m.request({"action": "pushSettings"})
        assert "settings" not in settings["channels"][0]
        cfg = dict(settings["config"], enabled=True, channelIds=["c"], scope="smart", minimum=3)
        assert "error" in await push.save(dict(cfg, channelIds=["bad"]))
        assert "error" in await push.save(dict(cfg, minimum=0))
        assert "config" in await m.request(dict(action="pushSave", config=cfg))
        assert "error" in await push.save(cfg)
        assert monitor_push.MonitorPush(m).cfg == push.cfg
        push.manual({}, "unseal")
        push.smart([smart(1, 4), smart(2, 2.99), smart(2, 3, repeat=True), smart(2, 4, late=True)])
        assert not push.pending
        push.smart([smart(2, -3)])
        assert push.pending
        await push.save(dict(push.cfg, enabled=False))
        assert not push.pending and not tasks
        await push.save(dict(push.cfg, enabled=True, scope="manual", merge=False))
        push.smart([smart(2, 3)])
        event = dict(time=STAMP, symbol=CODE, name="徐工机械", price=10, rule="涨停打开")
        push.manual(event, "gain")
        push.manual(event, "unseal")
        await asyncio.gather(*tasks)
        assert len(sent) == 1 and "紧急" in sent[0]["title"]
        await push.save(dict(push.cfg, scope="both", minimum=1))
        m.smart.mode = "important"
        push.smart([smart(1, 1)])
        m.smart.mode = "direction"
        push.smart([smart(1, 1)])
        await asyncio.gather(*tasks)
        assert len(sent) == 2 and "方向" in sent[-1]["title"]
        m.store.close()

    asyncio.run(run())


def test_monitor_push_blocked_ipc_does_not_block_quotes_or_toasts(tmp_path):
    async def run():
        gate = asyncio.Event()
        waiting = asyncio.Event()
        toasts, requests, tasks = [], [], []

        async def call(method, payload):
            if method.endswith(".toast"):
                toasts.append(payload)
                return
            requests.append(payload)
            waiting.set()
            await gate.wait()
            if len(requests) == 1:
                raise TimeoutError()
            return {"deliveries": [dict(status="pending", attempts=0)]}

        m = monitor(tmp_path, call, tasks)
        m.push.cfg = dict(m.push.cfg, enabled=True, channelIds=["c"], merge=False)
        feed(m, 0, 9)
        feed(m, 1, 11)
        await asyncio.wait_for(waiting.wait(), 1)
        for i in range(2, 102):
            feed(m, i, 10.5)
        await asyncio.sleep(0)
        assert m.quotes[CODE]["time"] == STAMP + 101 * 3000
        assert len(toasts) == len(m.events) == 1 and not m.events[0].get("failed")
        gate.set()
        await asyncio.gather(*tasks)
        assert len(requests) == 2 and requests[0] == requests[1]
        m.store.close()

    asyncio.run(run())


def test_monitor_push_merged_batch_real_host_retries_independent_channels(tmp_path):
    async def run():
        attempts, tasks, toasts = Counter(), [], []
        bodies = []
        async def sender(url, body):
            name = url.rsplit("/", 1)[-1]
            bodies.append(json.loads(body)['body'])
            attempts[name] += 1
            if name == "timeout":
                raise TimeoutError()
            if name == "down" or (name == "recover" and attempts[name] < 3):
                return 429, {}
            return 200, {}

        service = NotificationService(tmp_path, ChannelSecrets(Secrets(tmp_path, MemorySecrets())), sender=sender)
        async def call(method, payload):
            if method.endswith(".channels"):
                return await service.channels()
            if method.endswith(".toast"):
                toasts.append(payload)
                return
            if method.endswith(".read_delivery"):
                return await service.read_delivery("market", payload["notificationId"])
            assert method == "platform.notifications.send"
            return await service.send("market", payload)

        m = monitor(tmp_path, call, tasks)
        try:
            for name in ["down", "recover", "ok", "timeout"]:
                await service.configure(dict(operation="save", channelId=None, expectedRevision=None,
                    kind="webhook", name=name, enabled=True, settings={},
                    credentials=dict(webhook="https://example.invalid/" + name)))
            await service.start()
            ids = {c["name"]:c["id"] for c in await service.channels()}
            assert "config" in await m.push.save(dict(m.push.cfg, enabled=True, channelIds=list(ids.values())))
            feed(m, 0, 9)
            feed(m, 1, 11)
            stamp = int(time.time() * 1000)
            m.smart.saved = dict(spoken=-1, events=[], last={}, day="")
            m.smart.batch = {1:[dict(smart(2, 3.1, late=False), time=stamp, side=1, source="sina")]}
            await m.smart.flush(m.smart.generation)
            assert len(toasts) == 2 and len(m.smart.saved["events"]) == 1
            async with asyncio.timeout(20):
                while True:
                    latest = (await m.push.receipts())["latest"]
                    if len(latest) == 4 and all(v["status"] in ("sent","failed","unknown") for v in latest.values()):
                        break
                    await asyncio.sleep(.05)
            assert latest[ids["down"]]["status"] == "failed"
            assert latest[ids["timeout"]]["status"] == "unknown"
            assert latest[ids["recover"]]["status"] == latest[ids["ok"]]["status"] == "sent"
            assert attempts == {"down":3, "recover":3, "ok":1, "timeout":1}
            assert all("自定义" in body and "拉升" in body for body in bodies)
            feed(m, 2, 9)
            feed(m, 3, 11)
            await asyncio.sleep(0)
            assert len(m.events) == 2 and len(toasts) == 3 and not m.error
        finally:
            if m.push.timer:
                m.push.timer.cancel()
            await asyncio.gather(*tasks)
            await service.close()
            m.store.close()

    asyncio.run(run())

def test_all_five_adapters_and_bounded_fanout(tmp_path):
    async def run():
        attempts, tasks, submitted = [], [], set()
        active = peak = 0

        async def sender(url, body):
            attempts.append(url)
            return 200, {"ok": True, "result": {"message_id": 1}, "code": 0, "errcode": 0, "id": "1"}

        service = NotificationService(tmp_path, ChannelSecrets(Secrets(tmp_path, MemorySecrets())), sender=sender)

        async def call(method, payload):
            nonlocal active, peak
            if method.endswith(".channels"):
                return await service.channels()
            if method.endswith(".read_delivery"):
                return await service.read_delivery("market", payload["notificationId"])
            submitted.add(payload["notificationId"])
            active += 1
            peak = max(peak, active)
            try:
                return await service.send("market", payload)
            finally:
                active -= 1

        m = monitor(tmp_path, call, tasks)
        try:
            for kind, credentials in [
                ("telegram", {"token": "123:fixture_token"}),
                ("feishu", {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/fixture-id"}),
                ("discord", {"webhook": "https://discord.com/api/webhooks/123/fixture-token"}),
                ("dingtalk", {"webhook": "https://oapi.dingtalk.com/robot/send?access_token=fixture_token_123456"}),
                ("webhook", {"webhook": "https://example.invalid/test"}),
            ]:
                settings = {"chatId": "123456"} if kind == "telegram" else {}
                await service.configure(dict(operation="save", channelId=None, expectedRevision=None,
                    kind=kind, name=kind, enabled=True, settings=settings, credentials=credentials))
            ids = [c["id"] for c in await service.channels()]
            await service.start()
            await m.push.save(dict(m.push.cfg, enabled=True, channelIds=ids, merge=False))
            for i in range(100):
                m.push.manual(dict(time=STAMP, symbol=f"{i:06}.SZ", name="fixture", price=10, rule="上穿"), "crossUp")
            await asyncio.gather(*tasks)
            assert peak <= 8 and not m.push.overflow and not m.push.active
            assert len(submitted) == 500
            # The host persists every delivery. Slow disks can take over 20s to drain
            # a burst. Bound stalls separately and verify every receipt, not just the last five.
            async with asyncio.timeout(120):
                while len(attempts) < len(submitted):
                    service.progressed.clear()
                    await asyncio.wait_for(service.progressed.wait(), 20)
                for identity in submitted:
                    while True:
                        service.progressed.clear()
                        result = await service.read_delivery("market", identity)
                        row, = result["deliveries"]
                        if row["status"] not in ("pending", "sending"):
                            break
                        await asyncio.wait_for(service.progressed.wait(), 20)
                    assert row["status"] == "sent" and row["attempts"] == 1
            latest = (await m.push.receipts())["latest"]
            assert len(latest) == 5 and all(v["status"] == "sent" for v in latest.values())
            assert len(attempts) == 500
            await m.push.save(dict(m.push.cfg, merge=True))
            m.push.smart([smart(2, 4)])
            timer = m.push.timer
            m.push.close()
            assert timer.cancelled() and not m.push.pending
        finally:
            await service.close()
            m.store.close()

    asyncio.run(run())

def test_save_enabled_without_channels_pending_until_explicit_selection(tmp_path):
    async def run():
        calls, tasks = [], []

        async def call(method, payload):
            calls.append(method)
            assert method.endswith(".channels")
            return [dict(id="new", kind="webhook", enabled=True, configured=True, name="phone")]

        m = monitor(tmp_path, call, tasks)
        draft = dict(m.push.cfg, enabled=True, minimum=3, scope="both", merge=False)
        result = await m.request(dict(action="pushSave", config=draft))
        assert result["config"] == dict(draft, revision=1)
        m.push = monitor_push.MonitorPush(m)
        assert m.push.cfg == result["config"] and not calls
        snap = m.read([])
        assert snap["pushPending"] and not snap["pushEnabled"]
        assert (await m.push.settings())["channels"][0]["id"] == "new"
        m.push.smart([smart(2, 4)])
        m.push.manual(dict(time=STAMP, symbol=CODE, name="徐工机械", price=10, rule="涨停打开"), "unseal")
        assert calls == ["platform.notifications.channels"]
        assert not tasks and not m.push.pending and m.push.timer is None
        await m.push.save(dict(m.push.cfg, channelIds=["new"]))
        assert m.read([])["pushEnabled"] and not m.read([])["pushPending"]
        await m.push.save(dict(m.push.cfg, channelIds=[]))
        assert m.read([])["pushPending"] and not m.push.ready
        await m.push.save(dict(m.push.cfg, enabled=False))
        assert not m.read([])["pushPending"] and not m.push.ready
        m.store.close()

    asyncio.run(run())
