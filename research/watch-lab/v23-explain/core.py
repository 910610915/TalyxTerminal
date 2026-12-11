"""V2.2-only producer. No imports of explanation code or optional data sources."""

import sys, json, hashlib
from pathlib import Path
from dataclasses import dataclass

ROOT = Path(__file__).resolve().parent
LAB = ROOT.parent
sys.path[:0] = [str(LAB / "v22"), str(LAB / "v21")]
from engine import Tracker
from inputs_local import GRID, DAYS, NAMES, Bar, checked, read, digest, tx, sina
from audit22 import profile, get_extra


def wire(row):
    return json.dumps(
        row, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def checksum(records):
    return hashlib.sha256(b"\n".join(records)).hexdigest()


def pack(code, date, event):
    return wire(dict(code=code, date=date, time=GRID[event["i"]], **event))


@dataclass(frozen=True)
class Session:
    code: str
    date: str
    bars: tuple
    norm: tuple


def load():
    path = LAB / "v22/replay.json"
    checked(
        digest(path)
        == "d6a03f6481fdf90622ad087e5bb3f1012786c0c707ca93cbc4915bdaba3273e9",
        "V22 reference",
    )
    old = read(path)
    hist = {c: (sina(c) if c in NAMES else get_extra(c)) for c in old["names"]}

    def prepare(q, alt):
        c, d = q["code"], q["date"]
        j = DAYS.index(d)
        norm = profile([hist[c][t] for t in DAYS[j - 3 : j]])
        bars = tx(c) if alt else hist[c][d]
        checked(
            [b.close for b in bars] == q["close"]
            and [b.volume for b in bars] == q["volume"],
            "bar mismatch",
        )
        return Session(c, d, tuple(bars), norm)

    return {
        k: ([prepare(q, k == "peers") for q in old[k]], old[k])
        for k in ("cases", "peers")
    }


def reference(cases):
    return [
        pack(q["code"], q["date"], e)
        for q in cases
        for e in q["events"]
        if e.get("fast")
    ]


class Producer:
    def __init__(self, channel=None):
        self.records = []
        self.stopped = []
        self.publish_errors = 0
        self.channel = channel

    def play(self, case):
        stream = Tracker(case.norm)
        for i in range(len(GRID)):
            b = case.bars[i] if i < len(case.bars) else None
            if not isinstance(b, Bar):
                # No zero-volume substitution, fabricated fills or compressed clock.
                self.stopped.append((case.code, case.date, GRID[i]))
                return stream.timeline
            for event in stream.push(i, b):
                if not event.get("fast"):
                    continue
                raw = pack(case.code, case.date, event)
                self.records.append(raw)
                if self.channel is not None:
                    try:
                        self.channel.put_nowait(raw)
                    except Exception:
                        self.publish_errors += 1
        return stream.finish()


if __name__ == "__main__":
    for key, (sessions, rows) in load().items():
        p = Producer()
        for s, q in zip(sessions, rows, strict=True):
            checked(p.play(s) == q["events"], "timeline")
        checked(p.records == reference(rows), "notifications")
        print(key, len(p.records), checksum(p.records))
