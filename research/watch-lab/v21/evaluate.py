"""Replay sealed daily snapshots. Forward returns / move labels are computed after detection."""

from collections import Counter
from statistics import median
from inputs_local import *
from detector import play, profile, pct, move


def focus(e):
    return e["label"] in ("放量上涨", "放量下跌") or (
        e["side"] != 0 and max(e["one"] * e["side"], e["five"] * e["side"]) >= 1
    )


def outcome(events, rows):
    for event in events:
        i = event["i"]
        event["time"] = GRID[i]
        event["fwd"] = {
            str(n): pct(rows[i + n].close, rows[i].close) if i + n < len(rows) else None
            for n in (5, 15, 30)
        }


def moves(rows):
    # Independent descriptive reference: cluster same-sign >=1% 5-bar moves within 5 trading minutes.
    last = {}
    out = []
    for i in range(5, len(rows)):
        r = move(rows, i, 5)
        if abs(r) < 1:
            continue
        side = 1 if r > 0 else -1
        if i - last.get(side, -100) > 5:
            out.append(dict(i=i, side=side, change=r))
        last[side] = i
    return out


def hit(x, events):
    return any(e["side"] == x["side"] and 0 <= x["i"] - e["i"] < 5 for e in events)


def summary(cases, mode):
    a = [e for q in cases for e in q[mode]]
    direction = [e for e in a if e["side"]]
    same = {}
    for n in ("5", "15", "30"):
        ds = [e["fwd"][n] * e["side"] for e in direction if e["fwd"][n] is not None]
        same[n] = dict(
            total=len(ds),
            same=sum(r > 0 for r in ds),
            reverse=sum(r < 0 for r in ds),
            flat=sum(r == 0 for r in ds),
            median=median(ds) if ds else None,
        )
    freq = Counter(e["label"] for e in a)
    repeats = 0
    for q in cases:
        latest = {}
        for e in q[mode]:
            repeats += e["i"] - latest.get(e["side"], -100) < 5
            latest[e["side"]] = e["i"]
    return dict(
        total=len(a),
        directions=len(direction),
        freq=freq,
        neighbors=repeats,
        follow=same,
        matched=sum(hit(x, q[mode]) for q in cases for x in q["moves"]),
        targets=sum(len(q["moves"]) for q in cases),
    )


def pair(a, b):
    x = {(e["i"], e["label"]) for e in a}
    y = {(e["i"], e["label"]) for e in b}
    return dict(
        sina=len(x),
        tx=len(y),
        common=len(x & y),
        sinaOnly=sorted(x - y),
        txOnly=sorted(y - x),
    )


def main():
    base = read(ROOT / "v1.json")
    hashes = read(ROOT / "baseline_hashes.json")
    for name, val in hashes.items():
        p = (
            ROOT / "source" / name
            if name.endswith(".bin")
            else LAB.parent / "TalyxTerminal/modules/market/backend" / name
            if name in ("monitor.py", "monitor_rules.py")
            else ROOT / name
        )
        checked(digest(p) == val, "replay baseline stale " + name)
    cases = []
    for c, name in NAMES.items():
        days = sina(c)
        for j, d in enumerate(DAYS[3:], 3):
            trained = DAYS[j - 3 : j]
            prior = profile([days[k] for k in trained])
            rows = days[d]
            v2 = play(prior, rows)
            initial = play(prior, rows, cap=False)
            outcome(initial, rows)
            for e in v2:
                e["focus"] = focus(e)
            v1 = base[c][d]
            outcome(v2, rows)
            outcome(v1, rows)
            case = dict(
                code=c,
                name=name,
                date=d,
                prior=trained,
                v1=v1,
                initial=initial,
                v2=v2,
                important=[e for e in v2 if e["focus"]],
                moves=moves(rows),
                close=[r.close for r in rows],
                volume=[r.volume for r in rows],
                threshold5=[
                    max(0.30, min(0.8, 2.5 * u.five), 2 / rows[i - 5].close)
                    if i >= 5
                    else None
                    for i, u in enumerate(prior)
                ],
            )
            if j == 7 and c in ORIGINAL:
                other = play(prior, tx(c))
                case["other"] = other
                case["pair"] = pair(v2, other)
            cases.append(case)
    modes = ["v1", "initial", "v2", "important"]
    out = dict(
        grid=GRID,
        days=DAYS,
        names=NAMES,
        cases=cases,
        stats={m: summary(cases, m) for m in modes},
    )
    out["byday"] = {
        d: {m: summary([q for q in cases if q["date"] == d], m) for m in modes}
        for d in DAYS[3:]
    }
    out["bystock"] = {
        c: {m: summary([q for q in cases if q["code"] == c], m) for m in modes}
        for c in NAMES
    }
    out["pairs"] = {q["code"]: q["pair"] for q in cases if "pair" in q}
    out["groups"] = {
        group: {
            m: summary([q for q in cases if (q["code"] in ORIGINAL) == dev], m)
            for m in modes
        }
        for group, dev in [("original", True), ("extra", False)]
    }
    export(out, "replay.json")
    for m in modes:
        print(m, out["stats"][m])
    print(
        "cross",
        {k: sum(p[k] for p in out["pairs"].values()) for k in ["sina", "tx", "common"]},
    )
    for q in cases:
        if q["code"] == "sz002261" and "pair" in q:
            print("example", len(q["v1"]), q["pair"])
            for e in q["v2"]:
                print(
                    e["time"],
                    e["label"],
                    *[
                        round(e[k], 3)
                        for k in ("price", "one", "five", "t5", "recent", "typical")
                    ],
                    e["focus"],
                )
    print(
        "dates",
        [(d, [w["total"] for w in z.values()]) for d, z in out["byday"].items()],
    )


if __name__ == "__main__":
    main()
