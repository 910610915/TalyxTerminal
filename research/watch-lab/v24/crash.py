"""Kill only a self-launched disposable replay child. OS notifications are never used."""

import os, sys, subprocess, tempfile
from pathlib import Path
from dataset import ROOT, GRID, LAST, Bar, load, normals, read, checked
from bench import Feed, Watch, identity, tick, raw, replay
from detector import Normal


def fixture(folder):
    values = read(folder / "bars.json")
    norm = {c: tuple(Normal(*r) for r in data["norm"]) for c, data in values.items()}
    bars = {c: tuple(Bar(*r) for r in data["bars"]) for c, data in values.items()}
    feeds = [Feed("tx", LAST, bars)]
    return norm, bars, feeds


def worker(path, stage, at):
    norm, bars, feeds = fixture(path.parent)
    w = Watch(path, LAST, norm, feeds, identity(norm, feeds))
    for i in range(at):
        tick(w, i)

    def fault(point):
        if point == stage:
            os._exit(73)

    w.hook = fault
    tick(w, at)
    raise AssertionError("crash point not reached")


def main(folder):
    _, sina, tx = load()
    ns = normals(sina, LAST)
    data = {
        c: dict(
            bars=[[b.close, b.volume] for b in tx[c]],
            norm=[[r.one, r.five, r.vol] for r in ns[c]],
        )
        for c in tx
    }
    (folder / "bars.json").write_text(raw(data), encoding="utf8")
    norm, bars, feeds = fixture(folder)
    expected = {c: replay(ns[c], tx[c]) for c in tx}
    exp = {
        (c, e["i"], e["kind"]): raw(e)
        for c, events in expected.items()
        for e in events
        if e.get("fast")
    }
    # Test an active preview with an unresolved lifecycle in the original tape.
    at = next(
        e["i"] for e in expected["sz002261"] if e["kind"] == "tip" and 25 < e["i"] < 210
    )
    outcomes = []
    for stage in ("before_events", "after_commit", "after_delivery"):
        db = folder / (stage + ".db")
        proc = subprocess.run(
            [sys.executable, "-B", __file__, str(db), stage, str(at)], timeout=90
        )
        checked(proc.returncode == 73, "child did not terminate as expected")
        w = Watch(db, LAST, norm, feeds, identity(norm, feeds))
        count = lambda table: w.conn.execute(
            "SELECT count(*) FROM " + table + " WHERE i=?", (at,)
        ).fetchone()[0]
        before = [count(t) for t in ("bars", "events", "inbox")]
        expected_at = sum(i == at for c, i, k in exp)
        checked(
            before
            == {
                "before_events": [0, 0, 0],
                "after_commit": [100, expected_at, 0],
                "after_delivery": [100, expected_at, expected_at],
            }[stage],
            "crash stage",
        )
        for i in range(at, len(GRID)):
            tick(w, i)
            if i == at:
                tick(w, i)
        actual = {
            (c, i, k): body
            for c, i, k, body in w.conn.execute("SELECT c,i,kind,body FROM inbox")
        }
        checked(
            actual == exp
            and all(t.finish() == expected[c] for c, t in w.track.items()),
            "resume drift",
        )
        checked(
            w.conn.execute("SELECT count(*) FROM events WHERE acked<>1").fetchone()
            == (0,),
            "unacknowledged",
        )
        checked(
            w.conn.execute("PRAGMA integrity_check").fetchone() == ("ok",),
            "WAL recovery",
        )
        w.close()
        outcomes.append(
            dict(
                stage=stage,
                time=GRID[at],
                prior=before,
                total=len(actual),
                missing=len(exp.keys() - actual.keys()),
                extra=len(actual.keys() - exp.keys()),
            )
        )
        print(outcomes[-1], flush=True)
    (ROOT / "crash.json").write_text(raw(outcomes), encoding="utf8")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        worker(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
    else:
        with tempfile.TemporaryDirectory(dir=ROOT) as x:
            main(Path(x))
