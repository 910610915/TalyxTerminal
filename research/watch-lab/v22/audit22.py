"""Only the evaluator sees outcomes. Frozen original detector, minute path and score definition."""

from collections import Counter
from statistics import median
import json, sys
from extra import ROOT, V, EXTRA
from inputs_local import (
    DAYS,
    GRID,
    NAMES,
    ORIGINAL,
    Bar,
    read,
    digest,
    sina,
    tx,
    checked,
)
from detector import profile
from evaluate import moves
from engine import replay


def get_extra(c):
    p = ROOT / "source" / f"{c}-sina.bin"
    m = read(p.with_suffix(".meta.json"))
    checked(digest(p) == m["sha"] and "symbol=" + c + "&scale=1&" in m["url"], "origin")
    a = read(p)["result"]["data"]
    out = {}
    for d in DAYS:
        rows = [r for r in a if r["day"][:10] == d]
        checked(
            [r["day"][11:] for r in rows] == [t + ":00" for t in GRID + ["15:00"]],
            "time",
        )
        out[d] = [Bar(float(r["close"]), int(r["volume"])) for r in rows[:-1]]
    return out


def audit(c, d, bars, norms, reference=None):
    timeline = replay(norms, bars)
    raw = [p for p in timeline if p["kind"] == "signal"]
    targets = moves(bars)
    if reference is not None:
        checked(
            [b.close for b in bars] == reference["close"]
            and [b.volume for b in bars] == reference["volume"],
            "changed input",
        )
        checked(targets == reference["moves"], "benchmark mismatch")
        checked(
            [(p["i"], p["label"], p["side"]) for p in raw]
            == [(p["i"], p["label"], p["side"]) for p in reference["v2"]],
            "changed V2.1",
        )
    tips = [e for e in timeline if e["kind"] == "tip"]
    results = [e for e in timeline if e["kind"] == "result"]
    checked(
        [(e["i"], e["group"]) for e in tips]
        == [(e["ref"], e["group"]) for e in results],
        "tip lifecycle",
    )
    checks = {}
    for t, result in zip(tips, results):
        # For diagnostics only, never used to send or amend an earlier alert.
        checks[t["i"]] = dict(
            outcome=result["label"],
            after=result["i"] - t["i"],
            reached=any(
                x["side"] == t["side"] and 1 <= x["i"] - t["i"] <= 4 for x in targets
            ),
        )
    for x in targets:
        for mode in ("v21", "push", "fast", "panel"):
            x[mode] = max(
                (
                    x["i"] - e["i"]
                    for e in timeline
                    if e["kind"] in ("signal", "tip")
                    and e["side"] == x["side"]
                    and 0 <= x["i"] - e["i"] <= 4
                    and (
                        mode == "panel"
                        or (mode == "v21" and e["kind"] == "signal")
                        or e.get(mode)
                    )
                ),
                default=-1,
            )
    return dict(
        code=c,
        date=d,
        close=[b.close for b in bars],
        volume=[b.volume for b in bars],
        events=timeline,
        targets=targets,
        checks=checks,
    )


def stats(cases):
    records = [p for case in cases for p in case["events"]]
    raw = [e for e in records if e["kind"] == "signal"]
    ref = [x for case in cases for x in case["targets"]]
    tips = [t for case in cases for t in case["checks"].values()]
    count = Counter(t["outcome"] for t in tips)
    totals = dict(
        days=len(cases),
        bars=sum(len(c["close"]) for c in cases),
        episodes=sum(e["kind"] == "end" for e in records),
        groupsMultiple=sum(
            sum(
                n > 1
                for n in Counter(
                    p["group"] for p in c["events"] if p["kind"] == "signal"
                ).values()
            )
            for c in cases
        ),
        targets=len(ref),
        tips=len(tips),
        confirmations=count,
        tipTargets=sum(e["reached"] for e in tips),
        merged=Counter(e["stage"] for e in raw if not e["push"]),
        turns=sum(e["stage"].startswith("转为") for e in raw),
    )
    for mode in ("v21", "push", "fast", "panel"):
        leads = Counter(t[mode] for t in ref)
        selected = lambda e: (
            e["kind"] in ("signal", "tip")
            and (
                mode == "panel"
                or (mode == "v21" and e["kind"] == "signal")
                or e.get(mode)
            )
        )
        recent = 0
        for q in cases:
            latest = {}
            for e in q["events"]:
                if selected(e):
                    recent += e["i"] - latest.get(e["side"], -100) < 5
                    latest[e["side"]] = e["i"]
        totals[mode] = dict(
            count=sum(bool(selected(e)) for e in records),
            sameWithin5=recent,
            early=sum(n for k, n in leads.items() if k > 0),
            at=leads[0],
            miss=leads[-1],
            leads=leads,
            better=sum(x[mode] > x["v21"] for x in ref),
            worse=sum(x[mode] < x["v21"] for x in ref),
            meanLead=round(sum(max(t[mode], 0) for t in ref) / max(len(ref), 1), 3),
        )
    return totals


def main(include_extra):
    old = read(V / "replay.json")
    checked(
        digest(V / "replay.json").upper()
        == "D79C712D5C8CB7055006CC393966F7AED798432B6C60491C9DE3F81D769D54E6",
        "old benchmark hash",
    )
    original = {(r["code"], r["date"]): r for r in old["cases"]}
    cases = []
    peers = []
    names = {**NAMES, **(EXTRA if include_extra else {})}
    for c in names:
        days = sina(c) if c in NAMES else get_extra(c)
        for j, d in enumerate(DAYS[3:], 3):
            normals = profile([days[k] for k in DAYS[j - 3 : j]])
            case = audit(c, d, days[d], normals, original.get((c, d)))
            cases.append(case)
            if c in ORIGINAL and d == DAYS[-1]:
                peers.append(audit(c, d, tx(c), normals))
    groups = {"base": [q for q in cases if q["code"] in NAMES], "tencent": peers}
    if include_extra:
        groups["extra"] = [q for q in cases if q["code"] in EXTRA]
    result = dict(
        grid=GRID,
        names=names,
        cases=cases,
        peers=peers,
        stats={k: stats(g) for k, g in groups.items()},
    )
    for k, r in result["stats"].items():
        print(k, r)
    (ROOT / "replay.json").write_text(
        json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf8"
    )


if __name__ == "__main__":
    main("--base" not in sys.argv)
