"""Offline replay + independent scoring. All market files are read-only inputs."""

from sources import (
    ALL,
    HERE,
    LAB,
    REQUIRED,
    DAYS,
    GRID,
    PEERS,
    EXTRA,
    read,
    digest,
    checked,
    stamp,
)
from context23 import MODES, Router, context, archive
from audit22 import get_extra, sina, tx, profile
from engine import Tracker
from statistics import median
from collections import Counter
import json, math


def inputs():
    hist = {c: (get_extra(c) if c in EXTRA else sina(c)) for c in ALL}
    minute = {
        d: {c: dict(enumerate(b.close for b in days[d])) for c, days in hist.items()}
        for d in DAYS[3:]
    }
    for c in REQUIRED:
        p = HERE / "source" / f"{c}-sina.bin"
        meta = read(p.with_suffix(".meta.json"))
        checked(
            digest(p) == meta["sha"] and "symbol=" + c + "&scale=1&" in meta["url"],
            "peer provenance",
        )
        data = read(p)["result"]["data"]
        a = {r["day"]: float(r["close"]) for r in data}
        checked(
            len(a) == len(data) and all(math.isfinite(v) and v > 0 for v in a.values()),
            "duplicate or bad close",
        )
        for d in minute:
            minute[d][c] = {
                i: a[k] for i, t in enumerate(GRID) if (k := d + " " + t + ":00") in a
            }
    return hist, minute


def run_case(q, bars, norm, minute, items):
    c, d = q["code"], q["date"]
    stream = Tracker(norm)
    routing = {k: Router() for k in MODES}
    tips = []
    for i, b in enumerate(bars):
        batch = stream.push(i, b)
        event = next((e for e in batch if e["kind"] == "tip"), None)
        if event:
            rec = context(c, d, event, minute, items)
            # Exact prefix parity: remove every later bar and record before evaluating again.
            truncated = {
                p: {j: v for j, v in minute[p].items() if j <= i} for p in PEERS[c][1]
            }
            checked(
                rec
                == context(
                    c,
                    d,
                    event,
                    truncated,
                    [r for r in items if r["known"] <= stamp(d, i)],
                ),
                "future leak",
            )
            tips.append(rec)
        for mode, r in routing.items():
            r.step(i, batch, bool(event and rec["chosen"][mode]))
    stream.finish()
    checked(
        stream.timeline == q["events"]
        and [b.close for b in bars] == q["close"]
        and [b.volume for b in bars] == q["volume"],
        "V2.2 drift",
    )
    checked(
        routing["v22"].events
        == [(e["i"], e["side"], e["kind"]) for e in stream.timeline if e.get("fast")],
        "routing drift",
    )
    # Only after the last decision of the day is recorded do we join labels.
    for x in tips:
        i = x["i"]
        x.update(q["checks"][str(i)])
        x["delta4"] = (
            round(x["side"] * 100 * (bars[i + 4].close / bars[i].close - 1), 6)
            if i + 4 < len(bars) and not i < 120 <= i + 4
            else None
        )
        checked(all(r["t"] <= stamp(d, i) for r in x["info"]), "news clock")
    targets = []
    for t in q["targets"]:
        leads = {
            k: max(
                (
                    t["i"] - i
                    for i, s, _ in r.events
                    if s == t["side"] and 0 <= t["i"] - i <= 4
                ),
                default=-1,
            )
            for k, r in routing.items()
        }
        checked(leads["v22"] == t["fast"], "target drift")
        strict = {
            k: max(
                (
                    t["i"] - i
                    for i, s, _ in r.events
                    if s == t["side"] and 0 <= t["i"] - i <= 4 and not i < 120 <= t["i"]
                ),
                default=-1,
            )
            for k, r in routing.items()
        }
        targets.append(dict(i=t["i"], side=t["side"], leads=leads, strict=strict))
    return dict(
        code=c,
        date=d,
        close=q["close"],
        tips=tips,
        targets=targets,
        alerts={k: r.events for k, r in routing.items()},
    )


def stats(rows):
    out = {}
    targets = [t for q in rows for t in q["targets"]]
    for mode in MODES:
        ts = [x for q in rows for x in q["tips"] if x["chosen"][mode]]
        outcomes = Counter(x["outcome"] for x in ts)
        ds = [x["delta4"] for x in ts if x["delta4"] is not None]
        leads = [t["leads"][mode] for t in targets]
        out[mode] = dict(
            n=len(ts),
            confirmed=outcomes["方向确认"],
            expired=outcomes["到期未确认"],
            opposite=outcomes["反向失效"],
            cut=outcomes["观察截止"],
            reached=sum(x["reached"] for x in ts),
            full=len(ds),
            positive=sum(v > 0 for v in ds),
            median=median(ds) if ds else None,
            early=sum(v > 0 for v in leads),
            on=leads.count(0),
            miss=leads.count(-1),
            total=len(leads),
            notices=sum(len(q["alerts"][mode]) for q in rows),
            noLunch=sum(t["strict"][mode] > 0 for t in targets),
        )
    return out


def main():
    ref = LAB / "v22/replay.json"
    checked(
        digest(ref)
        == "d6a03f6481fdf90622ad087e5bb3f1012786c0c707ca93cbc4915bdaba3273e9",
        "reference changed",
    )
    data = read(ref)
    hist, minute = inputs()
    records = archive()

    def run(q, alt):
        c, d = q["code"], q["date"]
        j = DAYS.index(d)
        days = hist[c]
        return run_case(
            q,
            tx(c) if alt else days[d],
            profile([days[k] for k in DAYS[j - 3 : j]]),
            minute[d],
            records[c],
        )

    cases = [run(q, False) for q in data["cases"]]
    alt = [run(q, True) for q in data["peers"]]
    groups = {
        "all": cases,
        "base": [q for q in cases if q["code"] not in EXTRA],
        "extra": [q for q in cases if q["code"] in EXTRA],
        "tencent": alt,
        "matched": [
            q
            for q in cases
            if (q["code"], q["date"]) in {(z["code"], z["date"]) for z in alt}
        ],
    }
    groups.update({d: [q for q in cases if q["date"] == d] for d in DAYS[3:]})
    summary = {k: stats(v) for k, v in groups.items()}
    gaps = {
        d: {p: len(GRID) - len(a) for p, a in m.items() if len(a) < len(GRID)}
        for d, m in minute.items()
    }
    result = dict(
        grid=GRID,
        names=ALL,
        extra=list(EXTRA),
        cases=cases,
        alternate=alt,
        stats=summary,
        baskets=PEERS,
        gaps=gaps,
    )
    (HERE / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf8"
    )
    for k, v in summary.items():
        for mode, w in v.items():
            if k == "all" or mode in ("v22", "v23"):
                print(k, mode, *w.values())
    print(gaps)


if __name__ == "__main__":
    main()
