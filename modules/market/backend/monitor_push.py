"""Optional monitor fan-out. The platform owns credentials, durable delivery and HTTP retries."""
import asyncio
import json
import logging
import time
from uuid import uuid4

LOG = logging.getLogger(__name__)
KEY = "intraday-monitor.v1.push"
WINDOW = 5
DEFAULT = dict(enabled=False, channelIds=[], scope="both", minimum=2, merge=True, revision=0)
LEVELS = ("", "方向", "重要", "紧急")


def valid(cfg):
    return (isinstance(cfg, dict) and set(cfg) == set(DEFAULT)
            and type(cfg["enabled"]) is bool and type(cfg["merge"]) is bool
            and type(cfg["revision"]) is int and type(cfg["minimum"]) is int
            and cfg["minimum"] in (1, 2, 3) and cfg["scope"] in ("both", "smart", "manual")
            and isinstance(cfg["channelIds"], list)
            and all(isinstance(i, str) and i for i in cfg["channelIds"])
            and len(set(cfg["channelIds"])) == len(cfg["channelIds"]))


class MonitorPush:
    def __init__(self, owner):
        self.owner = owner
        self.cfg = DEFAULT.copy()
        self.pending = {}
        self.timer = None
        self.latest = {}
        self.active = 0
        self.slots = asyncio.Semaphore(8)
        self.closed = False
        self.overflow = False
        try:
            saved = json.loads(owner.store.get_meta(KEY) or "null")
            if valid(saved):
                self.cfg = saved
        except Exception:
            LOG.warning("Could not load monitor push settings, external delivery disabled")

    @property
    def ready(self):
        # Saving preferences never subscribes a user to future channels implicitly.
        return self.cfg["enabled"] and bool(self.cfg["channelIds"])

    def close(self):
        self.closed = True
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.pending.clear()

    async def _call(self, method, args):
        return await asyncio.wait_for(self.owner.market.ctx.call("platform.notifications." + method, args), 4)

    async def channels(self):
        rows = await self._call("channels", {})
        return [dict(id=c["id"], name=c["name"], kind=c["kind"], available=c["enabled"] and c["configured"])
                for c in rows]

    async def settings(self):
        try:
            channels = await self.channels()
        except Exception:
            return dict(config=self.cfg, channels=[], error="通知服务暂不可用，可关闭推送或稍后重新打开。")
        return dict(config=self.cfg, channels=channels)

    async def save(self, cfg):
        if not valid(cfg):
            return {"error": "请检查推送设置"}
        if cfg["enabled"] and cfg["channelIds"]:
            try:
                available = {c["id"] for c in await self.channels() if c["available"]}
            except Exception:
                return {"error": "无法核对推送渠道，请稍后重试"}
            if not available.issuperset(cfg["channelIds"]):
                return {"error": "所选渠道已失效，请重新选择"}
        if cfg["revision"] != self.cfg["revision"]:
            return {"error": "设置已在其他窗口修改，请重新打开"}
        new = dict(cfg, revision=cfg["revision"] + 1)
        self.owner.store.set_meta(KEY, json.dumps(new))
        self.cfg = new
        self.pending.clear()
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.overflow = False
        return {"config": new}

    def manual(self, event, kind):
        self.offer("manual", [(3 if kind == "unseal" else 2, event)])

    def smart(self, alerts):
        if not self.ready:
            return
        try:
            stocks = self.owner.config["stocks"]
            mode = self.owner.smart.mode
            rows = []
            for alert in alerts:
                level = alert["level"]
                if (mode == "off" or not level or (mode == "important" and level < 2)
                        or alert.get("late") or alert.get("repeat")):
                    continue
                symbol = alert["code"]
                if level == 2 and abs(alert["five"]) >= 3:
                    level = 3
                rows.append((level, dict(symbol=symbol, name=stocks[symbol]["name"], price=alert["price"],
                                         rule=alert["label"], time=alert["time"])))
            self.offer("smart", rows)
        except Exception:
            LOG.warning("Skipped invalid smart push batch")

    def offer(self, source, rows):
        # No IPC, network or waits on the polling / local notification path.
        cfg = self.cfg
        if self.closed or not self.ready or cfg["scope"] not in ("both", source):
            return
        try:
            for level, e in rows:
                if level < cfg["minimum"]:
                    continue
                key = (e["symbol"], e["time"], source, e["rule"])
                self.pending[key] = (level, e["name"], e["price"])
            if not self.pending or self.timer:
                return
            if cfg["merge"]:
                self.timer = asyncio.get_running_loop().call_later(WINDOW, self.flush)
            else:
                self.flush()
        except Exception:
            LOG.warning("Skipped monitor push, local alerts unaffected")

    def flush(self):
        self.timer = None
        rows, self.pending = self.pending, {}
        if not rows or not self.ready:
            return
        try:
            lines = []
            for (symbol, stamp, source, rule), (level, name, price) in sorted(
                    rows.items(), key=lambda x: -x[1][0]):
                clock = time.strftime("%m-%d %H:%M:%S", time.gmtime(stamp / 1000 + 28800))
                kind = "智能" if source == "smart" else "自定义"
                lines.append(f"{clock} {name} {symbol} · {price:.2f} · {LEVELS[level]} · {kind} {rule}")
            top = max(v[0] for v in rows.values())
            title = f"盯盘 · {LEVELS[top]} · {len(lines)} 条提醒"
            body = "\n".join(lines)
            if len(body) > 19000:
                body = body[:19000].rsplit("\n", 1)[0] + "\n更多请查看盯盘提醒记录"
            for channel in self.cfg["channelIds"]:
                if self.active >= 1024:
                    self.overflow = True
                    LOG.warning("Monitor push backlog full, local records retained")
                    break
                receipt = dict(notificationId="monitor-" + uuid4().hex, status="submitting")
                self.latest[channel] = receipt
                task = asyncio.create_task(self.submit(self.cfg, channel, receipt, title, body))
                self.active += 1
                self.owner.market.track_task(task)
        except Exception:
            LOG.warning("Monitor push queue error, local alerts unaffected")

    async def submit(self, cfg, channel, receipt, title, body):
        # Separate requests: a deleted channel cannot reject other recipients.
        payload = dict(notificationId=receipt["notificationId"], channelIds=[channel], title=title, body=body)
        try:
            for delay in (0, 1, 2):
                if delay:
                    await asyncio.sleep(delay)
                if self.closed or self.cfg is not cfg:
                    receipt["status"] = "cancelled"
                    return
                try:
                    # Reuse the ID if IPC failed after the host had accepted this request.
                    async with self.slots:
                        if self.closed or self.cfg is not cfg:
                            receipt["status"] = "cancelled"
                            return
                        result = await self._call("send", payload)
                    delivery = result["deliveries"][0]
                    receipt.update(status=delivery["status"], attempts=delivery["attempts"])
                    return
                except Exception as exc:
                    if getattr(exc, "code", None) in ("invalid_input", "conflict", "forbidden", "unavailable"):
                        receipt["status"] = "failed"
                        return
            receipt["status"] = "unknown"
            LOG.warning("Could not confirm monitor push submission")
        finally:
            self.active -= 1

    async def receipts(self):
        async def read(receipt):
            if receipt["status"] in ("pending", "sending", "unknown"):
                try:
                    data = await self._call("read_delivery", {"notificationId": receipt["notificationId"]})
                    delivery = data["deliveries"][0]
                    receipt.update(status=delivery["status"], attempts=delivery["attempts"])
                except Exception:
                    return dict(status="unknown")
            return dict(status=receipt["status"], attempts=receipt.get("attempts", 0))

        selected = {k: v for k, v in self.latest.items() if k in self.cfg["channelIds"]}
        return dict(overflow=self.overflow, latest=dict(zip(selected, await asyncio.gather(
            *(read(r) for r in selected.values())))))
