"""Independent diagnostics, calculated after decisions. No changes to detection thresholds."""

from dataset import ROOT, LAST, GRID, load, read, normals, checked
from bench import replay, compare, raw
from collections import Counter


def main():
    results = read(ROOT / "results.json")
    names, bars, tx = load()
    ns = normals(bars, LAST)
    start = GRID.index("10:00")
    stop = GRID.index("10:16")
    mixed = {c: tx[c][:start] + bars[LAST][c][start:stop] + tx[c][stop:] for c in names}

    def all_events(source):
        return {c: replay(ns[c], v) for c, v in source.items()}

    normal = all_events(tx)
    switched = all_events(mixed)
    checked(
        compare(normal, switched) == results["experiments"]["switch"]["compare"],
        "switch reconstruction",
    )

    def alerts(q):
        return {
            (c, x["i"], x["kind"], x["side"], x["label"]): x
            for c, events in q.items()
            for x in events
            if x.get("fast")
        }

    a = alerts(normal)
    b = alerts(switched)
    changes = sorted(
        [[k[1], k[0], k[4], "-" if k in a else "+"] for k in a.keys() ^ b.keys()]
    )
    checked(min(z[0] for z in changes) >= start, "future leakage")

    def keydiff(v, w):
        return sum(x.close != y.close for x, y in zip(v, w)), sum(
            x.volume != y.volume for x, y in zip(v, w)
        )

    prices = [keydiff(tx[c][start:stop], mixed[c][start:stop]) for c in names]
    after = [z for z in changes if z[0] >= stop]
    details = Counter(
        k
        for ident in a.keys() & b.keys()
        for k in a[ident]
        if a[ident][k] != b[ident][k]
    )
    t = 0
    for v in results["days"].values():
        for c, i, s, *_ in v["tips"]:
            t += any(
                code == c
                and index > i
                and index <= i + 4
                and side == s
                and not i < 120 <= index
                for code, index, lead, side in v["moves"]
            )
    lunch = Counter(
        x[2] for v in results["days"].values() for x in v["notices"] if x[1] == 120
    )
    out = dict(
        priceDiff=sum(v[0] for v in prices),
        volumeDiff=sum(v[1] for v in prices),
        changes=changes,
        after=len(after),
        last=GRID[changes[-1][0]],
        detailFields=details,
        tipsToMove=t,
        lunch=lunch,
    )
    print({k: v for k, v in out.items() if k != "changes"})
    (ROOT / "diagnostics.json").write_text(raw(out), encoding="utf8")


if __name__ == "__main__":
    main()
