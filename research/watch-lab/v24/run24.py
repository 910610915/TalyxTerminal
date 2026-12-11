import tempfile, time, json
from pathlib import Path
from bench import Feed, run, grade, metrics, compare, timings, clock, peak_mb
from dataset import ROOT, LAB, DAYS, GRID, LAST, load, normals, read, checked


def main(work):
    names, bars, tx = load()
    history = read(LAB / "v22/replay.json")
    legacy = {(q["code"], q["date"]): q["events"] for q in history["cases"]}
    days = {}
    durations = []
    warm = []
    perf = []
    for d in DAYS[3:]:
        t = time.perf_counter()
        norm = normals(bars, d)
        warm.append(round(time.perf_counter() - t, 3))
        a, p, k = run(work / "week.db", d, norm, [Feed("sina", d, bars[d])])
        checked(all(a[c] == legacy[c, d] for c in history["names"]), "old sample drift")
        day = grade(a, bars[d])
        days[d] = day
        durations += p.pop("batch")
        perf.append(p)
        print(d, k["total"], metrics([day]), p, flush=True)
    sina = a
    d = LAST
    main, p, k = run(
        work / "main.db", d, norm, [Feed("tx", d, tx), Feed("sina", d, bars[d])]
    )
    checked(
        all(main[q["code"]] == q["events"] for q in history["peers"]), "tx legacy drift"
    )
    txresult = grade(main, tx)
    experiments = {}

    def test(name, problem, rest=(), same=False):
        e, r, k = run(
            work / (name + ".db"),
            d,
            norm,
            [Feed("tx", d, tx, problem), Feed("sina", d, bars[d], problem)],
            rest,
        )
        if same:
            checked(main == e, name + " mismatch")
        r.pop("batch")
        experiments[name] = dict(audit=k, perf=r, compare=compare(main, e))
        print(
            name,
            k["bars"],
            k["total"],
            k["live"],
            k["silent"],
            k["changeCounts"],
            experiments[name]["compare"],
            flush=True,
        )
        return e

    # All times are minute END labels. Failure lasts until but excludes the right endpoint.
    start = GRID.index("10:00")
    end = GRID.index("10:15")
    test("restart", None, (start + 1, 120, GRID.index("13:14")), True)
    test(
        "short",
        lambda f, c, i, n: "timeout" if i == start and n < clock(start) + 8 else None,
        same=True,
    )
    test(
        "gap",
        lambda f, c, i, n: "error" if start <= i < end else None,
        (start + 4,),
        True,
    )
    test(
        "single",
        lambda f, c, i, n: "empty" if c == "sz002261" and start <= i < end else None,
        same=True,
    )
    test(
        "switch",
        lambda f, c, i, n: "timeout" if f == "tx" and start <= i < end else None,
        (start + 4,),
    )
    test(
        "bad",
        lambda f, c, i, n: (
            ["wrong", "duplicate", "stale", "hole"][i - start]
            if f == "tx" and start <= i < start + 4
            else None
        ),
    )
    test(
        "flap",
        lambda f, c, i, n: (
            "timeout"
            if f == "tx" and start <= i < end and (i - start) % 2 == 0
            else None
        ),
    )
    test(
        "recover_other",
        lambda f, c, i, n: (
            "error" if start <= i < (end if f == "tx" else start + 5) else None
        ),
    )
    test("lunch", lambda f, c, i, n: "timeout" if 117 <= i < 122 else None, same=True)
    test(
        "hole",
        lambda f, c, i, n: (
            "timeout"
            if start <= i < start + 2
            else "hole"
            if start + 2 <= i < start + 4
            else None
        ),
        same=True,
    )
    z = experiments
    checked(
        z["gap"]["audit"]["silent"] > 0 and z["short"]["audit"]["silent"] == 0,
        "gap behavior",
    )
    checked(z["switch"]["audit"]["bars"]["sina"] == 1600, "return after 2 probes")
    checked(z["flap"]["audit"]["changeCounts"]["转备用"] == 100, "cooldown")
    checked(z["recover_other"]["audit"]["silent"] > 0, "alternate recovery")
    checked(z["hole"]["audit"]["silent"] > 0, "partial missing")
    # Secondary reference is deliberately separate. Never re-label a provider disagreement as a program error.
    report = dict(
        names=names,
        grid=GRID,
        days=days,
        stats=metrics(list(days.values())),
        daily={d: metrics([v]) for d, v in days.items()},
        warm=warm,
        perf=perf,
        timing=timings(durations),
        tx=txresult,
        txstats=metrics([txresult]),
        txperf=p,
        cross=compare(main, sina),
        experiments=experiments,
        peakMB=peak_mb(),
    )
    (ROOT / "results.json").write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False), encoding="utf8"
    )
    print("summary", report["stats"], report["timing"], report["peakMB"])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        main(Path(folder))
