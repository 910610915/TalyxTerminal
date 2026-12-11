"""V2.1 offline prototype. One instance per stock per day, input is a closed minute."""

from dataclasses import dataclass
from statistics import median
from inputs_local import GRID, Bar, checked


def pct(x, y):
    return round(100 * (x / y - 1), 8)


def move(day, i, n):
    return pct(day[i].close, day[i - n].close)


@dataclass(frozen=True)
class Normal:
    one: float
    five: float
    vol: float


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

    def push(self, i, bar):
        checked(
            isinstance(bar, Bar) and i == len(self.rows) and 0 <= i < len(GRID),
            "missing, duplicate or out-of-order bar",
        )
        self.rows.append(bar)
        if i < 5:
            return None
        rows = self.rows
        ref = self.normals[i]
        one, five = move(rows, i, 1), move(rows, i, 5)
        # Minimum two price increments for low-priced names.
        t1 = max(0.35, 4 * ref.one, 2 / rows[i - 1].close)
        t5 = max(
            0.30,
            min(0.80, 2.5 * ref.five) if self.cap else 2.5 * ref.five,
            2 / rows[i - 5].close,
        )
        prev_vol = sum(v.volume for v in rows[i - 5 : i]) / 5
        recent = bar.volume / prev_vol if prev_vol else None
        typical = bar.volume / ref.vol if ref.vol else None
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


def play(normals, rows, cap=True):
    detector = Detector(normals, cap)
    return [
        evt for i, bar in enumerate(rows) if (evt := detector.push(i, bar)) is not None
    ]
