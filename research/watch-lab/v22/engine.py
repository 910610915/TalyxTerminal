"""Closed-bar event tracker. One instance per stock and trading day. No I/O."""

from extra import V
from detector import Detector, move
from inputs_local import GRID, checked

IDLE = 8
MAX_AGE = 30
WAIT = 4


class Tracker:
    def __init__(self, normal):
        self.base = Detector(normal)
        self.timeline = []
        self.series = 0
        self.active = None
        self.pending = None
        self.last_tip = {}
        self.last_raw = {}
        self.last_push = {}
        self.last_fast = {}
        self.done = False

    def close(self, i, reason):
        if self.pending:
            self.resolve(i, "观察截止")
        if self.active:
            self.timeline.append(dict(kind="end", i=i, group=self.series, label=reason))
            self.active = None

    def resolve(self, i, label):
        p = self.pending
        self.timeline.append(
            dict(
                kind="result",
                i=i,
                group=p["group"],
                label=label,
                ref=p["i"],
                side=p["side"],
            )
        )
        self.pending = None

    def start(self, i):
        self.series += 1
        self.active = dict(first=i, last=i, side=0, raw=False)

    def preview(self, i):
        # Require price movement rather than inferring a direction from volume alone.
        r = self.base.rows
        if i < 5 or 120 <= i < 122 or self.pending:
            return 0
        one, two, five = [move(r, i, k) for k in (1, 2, 5)]
        side = 1 if one > 0 else -1
        if (
            i - max(self.last_tip.get(side, -100), self.last_raw.get(side, -100))
            <= WAIT
        ):
            return 0
        ref = self.base.normals[i]
        if abs(one) < 0.10 or abs(r[i].close - r[i - 2].close) < 0.01999:
            return 0
        pace = side * two >= 0.45 and side * five >= 0.20
        building = side * five >= 0.50 and side * two >= 0.25
        if not (pace or building):
            return 0
        # Require an actual break of the recent closes, not merely a rebound inside their range.
        if any(side * (bar.close - r[i].close) >= 0 for bar in r[i - 5 : i]):
            return 0
        if not (
            r[i].volume > 0 and (r[i].volume >= ref.vol or side * move(r, i - 1, 1) > 0)
        ):
            return 0
        return side

    def push(self, i, bar):
        checked(
            not self.done and i == len(self.base.rows) and i < len(GRID),
            "unexpected minute",
        )
        boundary = len(self.timeline)
        raw = self.base.push(i, bar)
        if i == 120:
            self.close(i, "午休")
            self.last_push.clear()
            self.last_fast.clear()
            self.last_tip.clear()
            self.last_raw.clear()
        a = self.active
        if a and (i - a["last"] > IDLE or i - a["first"] >= MAX_AGE):
            self.close(i, "静默结束" if i - a["last"] > IDLE else "分段结束")
        side = raw["side"] if raw else 0
        confirmed = False
        if self.pending:
            if side:
                confirmed = side == self.pending["side"]
                self.resolve(i, "方向确认" if confirmed else "反向失效")
            elif i - self.pending["i"] >= WAIT:
                self.resolve(i, "到期未确认")
        tip = self.preview(i) if not side else 0
        if not raw and not tip:
            return self.timeline[boundary:]
        if not self.active:
            self.start(i)
        a = self.active
        a["last"] = i
        if raw:
            old = a["side"]
            pivot = bool(old and side and old != side)
            stage = (
                ("转为上行" if side > 0 else "转为下行")
                if pivot
                else (
                    "方向出现"
                    if side and not old
                    else "同向延续"
                    if side
                    else "量能更新"
                    if a["raw"]
                    else "首次放量"
                )
            )
            # A material new impulse may notify again once the previous alert is outside its window.
            strong = bool(
                side
                and (
                    raw["label"].startswith("放量")
                    or max(side * raw["one"], side * raw["five"]) >= 0.50
                )
            )

            def notify(clock):
                if not side:
                    return not a["raw"]
                return not old or pivot or (strong and i - clock.get(side, -100) > WAIT)

            push = notify(self.last_push)
            fast = notify(self.last_fast) and not confirmed and not tip
            if push:
                self.last_push[side] = i
            if fast:
                self.last_fast[side] = i
            if side:
                a["side"] = side
                self.last_raw[side] = i
            a["raw"] = True
            self.timeline.append(
                dict(
                    kind="signal",
                    i=i,
                    group=self.series,
                    side=side,
                    price=bar.close,
                    label=raw["label"],
                    stage=stage,
                    push=push,
                    fast=fast,
                    one=raw["one"],
                    five=raw["five"],
                    recent=raw["recent"],
                    typical=raw["typical"],
                )
            )
        if tip:
            p = dict(
                kind="tip",
                i=i,
                side=tip,
                group=self.series,
                price=bar.close,
                label="上行预警" if tip > 0 else "下行预警",
                one=move(self.base.rows, i, 1),
                two=move(self.base.rows, i, 2),
                five=move(self.base.rows, i, 5),
                push=False,
                fast=True,
            )
            self.timeline.append(p)
            self.last_tip[tip] = self.last_fast[tip] = i
            self.pending = p
        return self.timeline[boundary:]

    def finish(self):
        checked(not self.done and len(self.base.rows) == len(GRID), "incomplete day")
        self.close(len(GRID) - 1, "回放截止")
        self.done = True
        return self.timeline


def replay(normals, rows):
    stream = Tracker(normals)
    for i, bar in enumerate(rows):
        stream.push(i, bar)
    return stream.finish()
