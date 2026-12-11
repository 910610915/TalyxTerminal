"""Replay independently from raw bars for every fault, including the Tencent cross-check."""

import json, threading
from collections import Counter
from dataclasses import replace
from core import (
    load,
    reference,
    Producer,
    checksum,
    checked,
    ROOT,
    GRID,
    read,
    LAB,
)
from explain import FEEDS, Sidecar, History, key, stamp

SCENARIOS = {
    "normal": "全部正常读取",
    **{f: title + "断开" for f, title in FEEDS.items()},
    "all": "六项同时断开",
    "timeout": "六项全部超时",
    "empty": "六项均返回空数据",
    "bad": "异常响应和字段缺失",
    "mid": "10:00–10:59 断开后恢复",
    "stall": "新闻线程阻塞、队列挤满",
    "broken": "整个解释层抛错",
    "absent": "不加载解释层",
}


class Broken:
    def put_nowait(self, raw):
        raise RuntimeError("sidecar unavailable")


def run(mode, sessions, ref, history, baseline=None):
    released = threading.Event()
    blocked = threading.Event()

    def opener(f):
        if mode in (f, "all"):
            raise ConnectionError(f)
        if mode == "stall" and f == "news":
            blocked.set()
            if not released.wait(30):
                raise TimeoutError()
        lookup = history.open(f)

        def injected(e):
            if mode == "timeout":
                raise TimeoutError()
            if mode == "empty":
                return None
            if mode == "bad":
                e["price"] = -1
                if f == "sector":
                    del e["code"]
                else:
                    json.loads("{")
            if mode == "mid" and "10:00" <= e["time"] < "11:00":
                raise ConnectionError(f)
            return lookup(e)

        return injected

    bus = (
        None
        if mode == "absent"
        else Broken()
        if mode == "broken"
        else Sidecar(opener, {"news": 1} if mode == "stall" else None)
    )
    if mode == "stall":
        checked(blocked.wait(3), "did not block")
    producer = Producer(bus)
    expected = reference(ref)
    try:
        for s, q in zip(sessions, ref, strict=True):
            checked(
                producer.play(s) == q["events"], f"timeline mismatch {s.code} {s.date}"
            )
        checked(
            not producer.stopped and producer.records == expected, "core record drift"
        )
        checked(
            producer.publish_errors == (len(expected) if mode == "broken" else 0),
            "channel error",
        )
        if mode == "stall":
            w = bus.workers["news"]
            checked(
                w.dropped == len(expected) - 1 and not w.answers, "stall not isolated"
            )
    finally:
        released.set()
    answers = bus.collect(producer.records) if isinstance(bus, Sidecar) else {}
    stats = {}
    codes = {}
    notices = list(map(json.loads, producer.records))
    for f, res in answers.items():
        counts = Counter()
        states = []
        for n, e in enumerate(notices):
            k = key(e)
            row = res.get(k, {"state": "skipped"})
            state = row["state"]
            counts[state] += 1
            states.append(
                {"ok": "+", "empty": "-", "timeout": "T", "error": "!", "skipped": "~"}[
                    state
                ]
            )
            if mode in (f, "all", "bad") or (
                mode == "mid" and "10:00" <= e["time"] < "11:00"
            ):
                checked(state == "error", f"fault not detected {mode} {f} {k} {state}")
            elif mode == "timeout":
                checked(state == "timeout", "timeout not detected")
            elif mode == "empty":
                checked(state == "empty", "wrong empty state")
            elif mode == "stall" and f == "news" and n:
                checked(state == "skipped", "backpressure")
            elif mode == "normal":
                checked(state in ("empty", "ok"), "unexpected failure")
                if state == "ok" and f in ("news", "filings", "hot", "flow"):
                    checked(
                        all(
                            v["time"] <= stamp(e["date"], e["i"]) for v in row["value"]
                        ),
                        "future data",
                    )
            else:
                checked(row == baseline[f][k], "healthy source affected")
        stats[f] = counts
        codes[f] = "".join(states)
    if mode == "mid":
        checked(
            all(
                any(e["time"] >= t and e["time"] < end for e in notices)
                for t, end in [
                    ("09:30", "10:00"),
                    ("10:00", "11:00"),
                    ("11:00", "15:00"),
                ]
            ),
            "outage coverage",
        )
    tips = sum(e["kind"] == "tip" for e in notices)
    result = dict(
        mode=mode,
        total=len(notices),
        tips=tips,
        sha=checksum(producer.records),
        diff=sum(a != b for a, b in zip(producer.records, expected, strict=True)),
        stats=stats,
        codes=codes,
    )
    return result, answers


def negative_controls(sessions, ref):
    s = next(s for s in sessions if s.code == "sz002261" and s.date == "2026-12-11")
    pos = GRID.index("10:00")
    damaged = replace(s, bars=s.bars[:pos] + (None,) + s.bars[pos + 1 :])
    p = Producer()
    for other in sessions:
        p.play(damaged if other == s else other)
    expected = reference(ref)
    remaining = [
        r
        for r in expected
        if not (
            (e := json.loads(r))["code"] == s.code
            and e["date"] == s.date
            and e["i"] >= pos
        )
    ]
    checked(
        p.stopped == [(s.code, s.date, GRID[pos])]
        and p.records == remaining
        and len(remaining) < len(expected),
        "missing core feed",
    )
    return dict(
        paused=p.stopped, noticesLost=len(expected) - len(remaining), otherDiff=0
    )


def main():
    groups = load()
    history = History(groups["cases"][0])
    out = {"scenarios": SCENARIOS, "feeds": FEEDS, "grid": GRID}
    for group, (sessions, ref) in groups.items():
        baseline = None
        runs = []
        for mode in SCENARIOS:
            report, answers = run(mode, sessions, ref, history, baseline)
            if mode == "normal":
                baseline = answers
            print(
                group,
                mode,
                report["total"],
                report["tips"],
                report["sha"][:14],
                flush=True,
            )
            runs.append(report)
        notices = list(map(json.loads, reference(ref)))
        out[group] = dict(
            runs=runs,
            days=len(sessions),
            bars=len(sessions) * len(GRID),
            notices=notices,
            explanations=baseline,
        )
    out["control"] = negative_controls(*groups["cases"])
    old = read(LAB / "v23/result.json")
    out["baseline"] = {k: checksum(reference(v[1])) for k, v in groups.items()}
    out["dates"] = sorted({s.date for s in groups["cases"][0]})
    out["names"] = old["names"]
    out["oldMuted"] = [
        key(dict(code=q["code"], date=q["date"], i=x["i"], kind="tip"))
        for q in old["cases"]
        for x in q["tips"]
        if not x["chosen"]["v23"]
    ]
    out["after"] = {
        key(dict(code=q["code"], date=q["date"], i=int(i), kind="tip")): v
        for q in groups["cases"][1]
        for i, v in q["checks"].items()
    }
    checked(len(out["oldMuted"]) == 68, "old mute count")
    print(out["control"], out["cases"]["runs"][0]["stats"])
    (ROOT / "audit.json").write_text(
        json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        encoding="utf8",
    )


if __name__ == "__main__":
    main()
