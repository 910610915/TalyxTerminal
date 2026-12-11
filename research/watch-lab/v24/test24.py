import unittest, tempfile
from pathlib import Path
from dataset import ROOT, LAST, GRID, read, load, normals
from bench import Feed, Watch, identity, tick, replay, clock


class Check(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        names, hist, tx = load()
        cls.c = "sz002261"
        cls.norm = normals({d: {cls.c: rows[cls.c]} for d, rows in hist.items()}, LAST)
        cls.tx = {cls.c: tx[cls.c]}
        cls.expected = replay(cls.norm[cls.c], tx[cls.c])

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "test.db"

    def watch(self, problem=None):
        f = [Feed("tx", LAST, self.tx, problem)]
        w = Watch(self.path, LAST, self.norm, f, identity(self.norm, f))
        self.addCleanup(w.close)
        return w

    def test_recovery_from_long_gap(self):
        w = self.watch(lambda f, c, i, t: "timeout" if 28 <= i < 85 else None)
        for i in range(85):
            tick(w, i)
        self.assertEqual(len(w.track[self.c].base.rows), 28)
        self.assertIn(self.c, w.due)
        w.close()
        w = self.watch()
        for i in range(85, len(GRID)):
            tick(w, i)
        self.assertEqual(w.track[self.c].finish(), self.expected)
        self.assertGreater(
            w.conn.execute("SELECT count(*) FROM events WHERE acked=-1").fetchone()[0],
            0,
        )
        self.assertEqual(
            w.conn.execute(
                "SELECT count(*) FROM inbox WHERE i>=28 AND i<85"
            ).fetchone()[0],
            0,
        )

    def test_old_pending_is_silent(self):
        i = next(e["i"] for e in self.expected if e.get("fast"))
        w = self.watch()
        for n in range(i):
            tick(w, n)
        w.advance(i, clock(i))
        w.close()
        w = self.watch()
        tick(w, i + 1)
        self.assertEqual(
            w.conn.execute("SELECT count(*) FROM inbox WHERE i=?", (i,)).fetchone()[0],
            0,
        )
        self.assertEqual(
            w.conn.execute("SELECT acked FROM events WHERE i=?", (i,)).fetchone()[0], -1
        )

    def test_reordered_duplicate(self):
        w = self.watch()
        for i in range(len(GRID)):
            tick(w, i)
            if i > 0:
                tick(w, i - 1)
            tick(w, i)
        self.assertEqual(w.track[self.c].finish(), self.expected)
        self.assertEqual(
            w.conn.execute("SELECT count(*) FROM inbox").fetchone()[0],
            sum(bool(e.get("fast")) for e in self.expected),
        )

    def test_missing_core(self):
        w = self.watch(lambda *a: "wrong")
        for i in range(5):
            tick(w, i)
        self.assertEqual(len(w.track[self.c].base.rows), 0)
        self.assertEqual(w.conn.execute("SELECT count(*) FROM events").fetchone()[0], 0)

    def test_same_feed(self):
        r = read(ROOT / "results.json")
        for key in ("gap", "single", "short", "restart", "hole", "lunch"):
            row = r["experiments"][key]
            self.assertFalse(any(row["compare"].values()))
            self.assertEqual(
                row["audit"]["total"], row["audit"]["live"] + row["audit"]["silent"]
            )
        self.assertEqual(r["experiments"]["short"]["audit"]["retry"][0][1], [3, 9])

    def test_process_exit(self):
        cases = read(ROOT / "crash.json")
        self.assertEqual(len(cases), 3)
        self.assertTrue(all(not (x["missing"] or x["extra"]) for x in cases))

    def test_score(self):
        r = read(ROOT / "results.json")
        m = r["stats"]
        self.assertEqual(m["targets"], m["early"] + m["same"] + m["miss"])
        self.assertEqual(m["tips"], sum(m["confirmation"].values()))
        self.assertEqual(len(set(r["names"])), 100)
        self.assertEqual(len(r["days"]), 5)
        self.assertEqual(
            sum(len(day["notices"]) for day in r["days"].values()), m["total"]
        )


if __name__ == "__main__":
    unittest.main()
