"""Acquire only public quote snapshots. Never used by the offline runner."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
LAB = ROOT.parent
sys.path[:0] = [str(LAB / "v23"), str(LAB / "v21")]
from sources import ALL, REQUIRED, DAYS, GRID, read, digest, checked

MORE = "sh601088 sh601857 sh600028 sh601225 sh600030 sh601012 sh601166 sh601816 sh601390 sh601668 sh600050 sh601728 sh600104 sz000002 sz000063 sz000100 sz000725 sz002230 sz002415 sz002475 sz002714 sz300015 sz300124 sz300760 sz300014 sh600887 sh600309 sh600031 sh600585 sh600690 sh600438 sh601127 sh601919 sh601988 sh603259 sz002352 sz002466 sz300274 sz300122 sz300347 sh601888 sz000568 sz002304 sz000538 sh601899 sh600406 sh600009 sh600019 sh600048".split()
EXTRA = [c for c in MORE if c not in set(ALL) | set(REQUIRED)]


def source(c):
    return next(
        (
            p
            for d in ("v21", "v22", "v23", "v24")
            if (p := LAB / d / "source" / f"{c}-sina.bin").exists()
        ),
        None,
    )


def rows(c):
    p = source(c)
    if not p:
        return []
    m = read(p.with_suffix(".meta.json"))
    checked(
        digest(p) == m["sha"] and "symbol=" + c + "&scale=1&" in m["url"], "sina source"
    )
    return read(p)["result"]["data"] or []


def select():
    names = []
    for c in [*ALL, *REQUIRED, *EXTRA]:
        data = rows(c)
        if [v["day"] for v in data if v["day"][:10] in DAYS] == [
            d + " " + t + ":00" for d in DAYS for t in GRID + ["15:00"]
        ]:
            names.append(c)
        if len(names) == 100:
            break
    checked(len(set(names)) == 100, "need more complete symbols")
    return names


if __name__ == "__main__":
    import fetch

    fetch.collect.D = ROOT / "source"
    if "sina" in sys.argv:
        fetch.collect.run([fetch.job(c, "sina") for c in EXTRA[:30]])
    if "tx" in sys.argv:
        jobs = []
        for c in select():
            u, r = fetch.collect.urls(c)["tx1"]
            jobs.append((c + "-tx", u, r))
        fetch.collect.run(jobs)
