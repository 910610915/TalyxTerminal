"""Pinned minute-close inputs. Nothing here consults a running TALYX instance."""

from snapshots import ROOT, LAB, DAYS, GRID, checked, read, digest, select, rows, source
from inputs_local import Bar
from detector import profile
import json

LAST = DAYS[-1]


def freeze():
    symbols = select()
    files = {}
    for c in symbols:
        for p in [source(c), ROOT / "source" / f"{c}-tx.bin"]:
            meta = p.with_suffix(".meta.json")
            checked(digest(p) == read(meta)["sha"], "digest")
            for item in (p, meta):
                files[item.relative_to(LAB).as_posix()] = digest(item)
    for rel in (
        "v22/engine.py",
        "v21/detector.py",
        "v21/evaluate.py",
        "v22/replay.json",
    ):
        files[rel] = digest(LAB / rel)
    dest = ROOT / "inputs.json"
    with dest.open("x", encoding="utf8") as f:
        json.dump(dict(symbols=symbols, files=files), f, indent=1)


def load():
    frozen = read(ROOT / "inputs.json")
    for path, sha in frozen["files"].items():
        checked(digest(LAB / path) == sha, path)
    codes = frozen["symbols"]
    checked(len(set(codes)) == len(codes) == 100, "stock list")
    daybars = {d: {} for d in DAYS}
    alternate = {}
    names = {}
    for c in codes:
        grid = {x["day"]: x for x in rows(c)}
        for d in DAYS:
            a = [grid[d + " " + t + ":00"] for t in GRID]
            daybars[d][c] = tuple(Bar(float(z["close"]), int(z["volume"])) for z in a)
        p = ROOT / "source" / f"{c}-tx.bin"
        checked(
            "param=" + c + ",m1," in read(p.with_suffix(".meta.json"))["url"], "tx url"
        )
        raw = read(p)["data"][c]
        checked(raw["qt"][c][2] == c[2:], "symbol")
        names[c] = raw["qt"][c][1]
        items = raw["m1"][: len(GRID)]
        checked(
            [r[0] for r in items]
            == [LAST.replace("-", "") + t.replace(":", "") for t in GRID],
            "tx clock",
        )
        unit = 1 if c.startswith("sh688") else 100
        alternate[c] = tuple(Bar(float(r[2]), round(float(r[5]) * unit)) for r in items)
        # Audit only. Never calibrate online volumes using later minutes.
        ratio = sum(b.volume for b in alternate[c]) / sum(
            b.volume for b in daybars[LAST][c]
        )
        checked(0.80 < ratio < 1.2, "volume scale " + c)
    return names, daybars, alternate


def normals(daybars, d):
    j = DAYS.index(d)
    return {
        c: profile([daybars[prior][c] for prior in DAYS[j - 3 : j]]) for c in daybars[d]
    }


if __name__ == "__main__":
    if not (ROOT / "inputs.json").exists():
        freeze()
    n, a, t = load()
    print(len(n), len(a), len(t))
