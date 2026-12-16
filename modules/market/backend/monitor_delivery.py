"""Merge only pending manual toasts. Neither engine's event log is modified."""
import asyncio

from .monitor_rules import MINUTE
from .monitor_smart import GRID

WINDOW = 5
UP = {"crossUp", "above", "gain", "rise", "bounce"}
DOWN = {"crossDown", "below", "loss", "fall", "pullback", "unseal"}
CLOSES = {int(t[:2])*60+int(t[3:]) for t in GRID}


def match_key(event, kind, tick, mode):
    side = 1 if kind in UP else -1 if kind in DOWN else 0
    if not side or mode == "off" or not event["symbol"].endswith((".SH", ".SZ")):
        return None
    # Exchange timestamps use end-labelled minutes. An exact close belongs to that candle.
    end = ((event["time"] + MINUTE - 1) // MINUTE) * MINUTE
    if (end // MINUTE + 480) % 1440 not in CLOSES or abs(end - tick) > WINDOW*1000:
        return None
    return event["symbol"], end, side


class Delivery:
    def __init__(self, owner):
        self.owner = owner
        self.pending = {}

    def manual(self, event, kind, sound, tick):
        key = match_key(event, kind, tick, self.owner.smart.mode)
        if not key:
            task = self.owner.notify(event, sound)
        else:
            loop = asyncio.get_running_loop()
            token = id(event)
            ready = asyncio.Event()
            self.pending[token] = (key, event, sound, loop.time()+WINDOW, ready)
            task = self._wait(token, ready)
        self.owner.market.track_task(asyncio.create_task(task))

    async def _wait(self, token, ready):
        try:
            try:
                await asyncio.wait_for(ready.wait(), WINDOW)
            except TimeoutError:
                pass
        finally:
            item = self.pending.pop(token, None)
        if item:
            await self.owner.notify(item[1], item[2])

    def take(self, alerts):
        if not self.pending:
            return []
        keys = {(a["code"], a["time"], a["side"]) for a in alerts if a["side"]}
        now = asyncio.get_running_loop().time()
        selected = []
        for token, (key, event, sound, expiry, ready) in list(self.pending.items()):
            if key in keys and now <= expiry:
                self.pending.pop(token)
                ready.set()
                selected.append((event, sound))
        return selected

    def release(self):
        for _, _, _, _, ready in self.pending.values():
            ready.set()

    async def smart(self, alerts, title, message, sound):
        merged = self.take(alerts)
        if merged:
            title += f" · 自定义 {len(merged)} 条"
            reasons = "，".join(e["name"]+" "+e["rule"] for e, _ in merged[:2])
            message += "；自定义 " + reasons + (" 等，详见提醒记录" if len(merged)>2 else "")
            sound = sound or any(flag for _,flag in merged)
        try:
            await self.owner.market.ctx.call("platform.notifications.toast",
                dict(title=title, message=message, silent=not sound))
        except Exception:
            # A broken combined toast must not silently consume a manual reminder.
            for event, flag in merged:
                await self.owner.notify(event, flag)
            raise
