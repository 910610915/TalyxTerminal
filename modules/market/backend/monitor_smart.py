"""Local smart watch. Decisions made only from a single provider's closed bars."""

from dataclasses import dataclass
from statistics import median

from vocabulary.quality import candle_fields

GRID = tuple(f"{i // 60:02}:{i % 60:02}" for i in (*range(571, 691), *range(781, 898)))


def checked(ok, reason):
    if not ok:
        raise ValueError(reason)


@dataclass(frozen=True)
class Bar:
    close: float
    volume: int

    def __post_init__(self):
        checked(
            candle_fields(self.close, self.close, self.close, self.close, self.volume).permits("price", "volume")
            and self.volume == int(self.volume),
            "invalid close/volume",
        )


def pct(x, y):
    return round(100 * (x / y - 1), 8)


def move(day, i, n):
    return pct(day[i].close, day[i - n].close)


@dataclass(frozen=True)
class Normal:
    one: float
    five: float
    vol: float
    exact: float


def profile(history):
    """Only prior days; +/-10 minute neighbors within the same session, no mixing stocks."""
    checked(
        len(history) == 3 and all(len(h) == len(GRID) for h in history),
        "three complete prior days required",
    )
    typical = []
    for i in range(len(GRID)):
        slots = range(
            max(0 if i < 120 else 120, i - 10),
            min(120 if i < 120 else len(GRID), i + 11),
        )

        def center(n):
            return median(abs(move(d, k, n)) for d in history for k in slots if k >= n)

        typical.append(
            Normal(
                center(1),
                center(5),
                median(d[k].volume for d in history for k in slots),
                median(d[i].volume for d in history),
            )
        )
    return tuple(typical)


class Detector:
    def __init__(self, normals, cap=True):
        self.cap = cap
        self.normals = normals
        self.rows = []
        self.prev = (0, False)
        self.last = {}

    def measures(self, i):
        """Use only the closed prefix ending at i, including during catch-up."""
        rows = self.rows
        bar = rows[i]
        ref = self.normals[i]
        one, five = move(rows, i, 1), move(rows, i, 5)
        # Minimum two price increments for low-priced names.
        t1 = max(0.35, 4 * ref.one, 2 / rows[i - 1].close)
        t5 = max(
            0.30,
            min(0.80, 2.5 * ref.five) if self.cap else 2.5 * ref.five,
            2 / rows[i - 5].close,
        )
        # The first five afternoon closes use the median for the identical
        # minute of the previous three sessions. Never mix morning volume.
        opening = 120 <= i < 125
        prev_vol = ref.exact if opening else sum(v.volume for v in rows[i - 5 : i]) / 5
        recent = bar.volume / prev_vol if prev_vol else None
        typical = recent if opening else (bar.volume / ref.vol if ref.vol else None)
        return one, five, t1, t5, prev_vol, recent, typical

    def evidence(self, event):
        i = event["i"]
        one, five, t1, t5, base, recent, typical = self.measures(i)
        opening = 120 <= i < 125
        history = self.normals[i].exact if opening else self.normals[i].vol
        return dict(
            kind=event["kind"], side=event["side"], stage=event.get("stage"),
            one=one, two=move(self.rows, i, 2), five=five, t1=t1, t5=t5,
            from1=self.rows[i - 1].close, from5=self.rows[i - 5].close,
            volume=self.rows[i].volume, baseline=base, history=history,
            recent=recent, typical=typical, opening=opening,
            high5=max(x.close for x in self.rows[i - 5:i]),
            low5=min(x.close for x in self.rows[i - 5:i]),
        )

    def push(self, i, bar):
        checked(
            isinstance(bar, Bar) and i == len(self.rows) and 0 <= i < len(GRID),
            "missing, duplicate or out-of-order bar",
        )
        self.rows.append(bar)
        if i < 5:
            return None
        if i == 120:
            self.last.clear()
            self.prev = (0, False)
        one, five, t1, t5, prev_vol, recent, typical = self.measures(i)
        ref = self.normals[i]
        loud = (
            recent is not None
            and typical is not None
            and recent >= 2
            and typical >= 1.5
        )
        # A fresh one-minute shock overrides a stale, opposite five-minute move.
        n = 1 if abs(one) >= t1 else 5 if abs(five) >= t5 else 0
        change = one if n == 1 else five
        side = (1 if change > 0 else -1) if n else 0
        # Combo requires a move and a spike on this same bar. Suppress contradictory labels.
        combined = bool(side and loud and side * one >= 0)
        prior, was_loud = self.prev
        self.prev = side, loud

        def ready(key):
            return i - self.last.get(key, -100) >= 5

        fresh_price = side and side != prior and ready(side)
        fresh_vol = loud and not was_loud and ready("vol")
        combo = combined and (side != prior or not was_loud) and ready(("combo", side))
        if combo:
            label = "放量上涨" if side > 0 else "放量下跌"
            self.last[("combo", side)] = self.last["vol"] = self.last[side] = i
        elif fresh_price:
            label = "快速拉升" if side > 0 else "快速跳水"
            self.last[side] = i
        elif fresh_vol:
            label = "异常放量"
            self.last["vol"] = i
            side = 0
        else:
            return None
        return dict(
            i=i,
            label=label,
            side=side,
            window=n if side else 0,
            price=bar.close,
            one=one,
            five=five,
            t1=t1,
            t5=t5,
            volume=bar.volume,
            avg5=prev_vol,
            normalVol=ref.vol,
            recent=recent,
            typical=typical,
        )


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
            r[i].volume > 0
            and (
                r[i].volume >= (ref.exact if 120 <= i < 125 else ref.vol)
                or side * move(r, i - 1, 1) > 0
            )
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


class Lane:
    """Keep commits immutable and warm a fresh source from its own session prefix."""

    def __init__(self, normal):
        self.normal = normal
        self.name = None
        self.switched = False
        self.stream = None
        self.last = -1
        self.last_cross = {}
        self.last_direction = {}
        self.probes = 0
        self.last_probe = -1

    def _push(self, i, b):
        batch = self.stream.push(i, b)
        out = []
        for v in batch:
            if not v.get("fast"):
                continue
            if v["side"]:
                impact = max(abs(v["one"]), abs(v["five"]))
                level = 2 if impact >= 1 or abs(v["one"]) >= 0.75 else 1
            else:
                level = 0
            out.append(dict(v, level=level, source=self.name))
        if i >= 5:
            r = self.stream.base.rows
            five = move(r, i, 5)
            if abs(five) >= 1:
                side = 1 if five > 0 else -1
                first = i - self.last_cross.get(side, -100) > 5
                self.last_cross[side] = i
                if first:
                    matched = next((x for x in out if x["side"] == side), None)
                    if matched:
                        matched["level"] = 2
                    else:
                        out.append(
                            dict(
                                kind="guard",
                                side=side,
                                price=b.close,
                                i=i,
                                five=five,
                                one=move(r, i, 1),
                                source=self.name,
                                level=2,
                                label="5 分钟急涨" if side > 0 else "5 分钟急跌",
                            )
                        )
        return out

    def consume(self, name, rows, end):
        """Rows are a validated, contiguous session prefix. Do not emit warm-up events."""
        checked(0 <= end < len(GRID) and len(rows) > end, "missing minute")
        if end <= self.last:
            return []
        if name != self.name:
            if self.stream:
                older = self.stream.base.rows
                deviations = [
                    abs(rows[j].close / older[j].close - 1)
                    for j in range(max(0, self.last - 4), self.last + 1)
                ]
                if median(deviations) > 0.02:
                    raise ValueError("provider scale mismatch")
                if self.last >= 4:
                    window = range(max(0, self.last - 14), self.last + 1)
                    old_vol = sum(older[j].volume for j in window)
                    new_vol = sum(rows[j].volume for j in window)
                    if old_vol and new_vol and not 0.1 <= new_vol / old_vol <= 10:
                        raise ValueError("provider volume units mismatch")
            stream = Tracker(self.normal)
            for j in range(self.last + 1):
                stream.push(j, rows[j])
            self.stream = stream
            self.name = name
        output = []
        for j in range(self.last + 1, end + 1):
            for e in self._push(j, rows[j]):
                # A new source must not duplicate a recent preview. Always preserve hard crossings.
                if (
                    e["kind"] == "tip"
                    and e["level"] == 1
                    and j - self.last_direction.get(e["side"], -100) <= 4
                    and self.last_direction.get((e["side"], "src")) != name
                ):
                    e["repeat"] = True
                if (
                    self.name == "sina"
                    and self.switched
                    and e["side"]
                    and not e.get("repeat")
                ):
                    e["backup"] = True
                    e["level"] = 2
                if e["level"] and e["side"]:
                    self.last_direction[e["side"]] = j
                    self.last_direction[e["side"], "src"] = name
                output.append(e)
            self.last = j
        return output

    def choose(self, primary, backup, end):
        self.switched = True
        # A complete prior minute is also needed to avoid accepting stale snapshots.
        if self.name == "sina":
            if primary is not None and len(primary) > end:
                if end > self.last_probe:
                    self.probes = self.probes + 1 if end == self.last_probe + 1 else 1
                    self.last_probe = end
            else:
                self.probes = 0
            if self.probes < 2 and backup is not None and len(backup) > end:
                return self.consume("sina", backup, end)
        if primary is not None and len(primary) > end:
            try:
                result = self.consume("tx", primary, end)
            except ValueError:
                self.probes = 0
                if self.name == "sina" and backup is not None and len(backup) > end:
                    return self.consume("sina", backup, end)
                raise
            self.probes = 0
            return result
        if backup is not None and len(backup) > end:
            self.probes = 0
            return self.consume("sina", backup, end)
        raise ValueError("no complete provider")


def packet(items):
    """One minute, one notification, all members retained in history."""
    keep = sorted(
        (x for x in items if x["level"] > 0 and not x.get("repeat")),
        key=lambda x: (-x["level"], -abs(x["five"]), x["code"]),
    )
    if not keep:
        return None
    important = [v for v in keep if v["level"] == 2]
    return dict(level=2 if important else 1, items=keep, important=len(important))
