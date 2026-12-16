import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from modules.market.backend.intel_hub import DAY, Hub, Record, headline_key, ms, symbol
from modules.market.backend.intel_shared import Page, Shared

T = ms("2026-12-11 15:00")
C = "000425.SZ"


def doc(key="a", title="徐工机械：关于增持的公告", p=T, delay=0, direct=True):
    return Record(
        key,
        "公告",
        p,
        p + delay,
        dict(title=title, titleKey=headline_key(title, "徐工机械", "公告")),
        direct,
    )


class Base:
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "test.sqlite"
        self.h = Hub(self.path)

    def put(self, t, *rows, k="filings", c=C):
        return self.h.ingest(c, k, t, ["test"], rows)

    def events(self, t):
        with self.h.view(t) as v:
            return v.events(C, 10 * DAY)


class Tests(Base, unittest.TestCase):
    def test_equivalent(self):
        self.assertEqual(symbol("sz000425"), C)
        with self.assertRaises(ValueError):
            symbol("000425")
        self.put(T, doc(), c="sz000425")
        self.assertEqual(len(self.events(T)), 1)

    def test_late(self):
        self.put(T + 500, doc())
        self.assertFalse(self.events(T + 499))
        self.assertTrue(self.events(T + 500))

    def test_future(self):
        self.put(T, doc(delay=DAY))
        self.assertFalse(self.events(T + DAY - 1))
        self.assertTrue(self.events(T + DAY))

    def test_revisions_and_out_of_order(self):
        self.put(T + 20, doc(title="更正后的公告"))
        self.put(T, doc())
        self.put(T + 30, doc())
        self.assertEqual(self.events(T + 19)[0]["title"], doc().data["title"])
        self.assertEqual(self.events(T + 20)[0]["title"], "更正后的公告")
        self.assertEqual(self.events(T + 30)[0]["title"], doc().data["title"])

    def test_title_only_change(self):
        self.put(T, doc(), k="news")
        self.put(T + 10, doc(direct=False), k="news")
        self.assertFalse(self.events(T + 10))

    def test_reprint(self):
        self.put(T, doc(title="徐工机械：徐工机械股权激励公告"), k="emAnn")
        self.put(T + 100, doc(title="徐工机械股权激励公告"))
        self.assertEqual(len(self.events(T)[0]["evidence"]), 1)
        self.assertEqual(len(self.events(T + 100)[0]["evidence"]), 2)

    def test_other_symbol(self):
        self.put(T, doc(), c="sz002261")
        self.assertFalse(self.events(T))

    def test_ambiguous(self):
        self.put(T, doc(), doc("b"))
        self.put(T + 1, doc(), k="emAnn")
        self.assertEqual(len(self.events(T + 1)), 3)

    def test_time_apart(self):
        self.put(T, doc())
        self.put(T + DAY, doc(p=T + DAY), k="emAnn")
        self.assertEqual(len(self.events(T + DAY)), 2)

    def test_negative_numbers(self):
        self.put(T, doc(title="收益变化+3.5%"))
        self.put(T, doc(title="收益变化-3.5%"), k="emAnn")
        self.assertEqual(len(self.events(T)), 2)

    def test_supplement(self):
        self.put(T, doc())
        self.put(T, doc(title="徐工机械关于增持的补充公告"), k="emAnn")
        self.assertEqual(len(self.events(T)), 2)

    def test_consistency(self):
        self.put(T, doc())
        with self.h.view(T + 20) as v:
            self.put(T + 10, doc(title="更正后的公告"))
            self.assertEqual(v.events(C)[0]["title"], doc().data["title"])
        self.assertEqual(self.events(T + 20)[0]["title"], "更正后的公告")

    def test_invalid_record(self):
        with self.assertRaises(ValueError):
            self.put(T, doc(), doc("b", " "))
        self.assertFalse(self.events(T))
        with self.assertRaises(ValueError):
            self.put(T, doc(), doc(title="冲突公告"))
        with self.assertRaises(ValueError):
            self.put(T // 1000, doc())

    def test_idempotent(self):
        self.assertTrue(self.put(T, doc(), doc()))
        self.assertFalse(self.put(T, doc()))
        with self.assertRaises(sqlite3.IntegrityError):
            self.put(T, doc("other"))
        self.assertEqual(len(self.events(T)), 1)

    def test_crash_rollback(self):
        db = self.h.connect()
        db.execute(
            "CREATE TRIGGER crash BEFORE INSERT ON members BEGIN SELECT RAISE(ABORT, 'fault'); END"
        )
        db.close()
        with self.assertRaises(sqlite3.IntegrityError):
            self.put(T, doc())
        db = Hub(self.path).connect(True)
        self.assertEqual(
            [
                db.execute("select count(*) from " + tbl).fetchone()[0]
                for tbl in ("batches", "revisions", "chunks", "members")
            ],
            [0] * 4,
        )
        db.close()

    def test_rollover(self):
        def amt(slot, n):
            return Record(slot, "minute", ms(slot), ms(slot), dict(amount=n))

        self.put(
            T,
            amt("2026-12-11 11:30", 50),
            amt("2026-12-11 13:05", 30),
            amt("2026-12-11 14:55", 2),
            k="sina_min",
        )
        self.put(T, amt("2026-12-11 15:00", 7), amt("2026-12-10 14:55", 2), k="em_min")
        with self.h.view(T) as v:
            self.assertEqual(v.five(C, "2026-12-11", "13:05")["amount"], -20)
            self.assertIsNone(v.five(C, "2026-12-11", "13:04"))
            self.assertIsNone(v.five(C, "2026-12-11", "15:00"))
            self.assertIsNone(v.five(C, "2026-12-11", "15:00", "em"))

    def test_change_log(self):
        self.put(T, doc(), doc("b", delay=100))
        self.put(T + 10, doc())
        self.put(T + 20, doc(p=T - 100))
        self.put(T + 30, doc(title="更正公告"))
        with self.h.view(T + 10) as v:
            self.assertFalse(v.changes(C, T))
        with self.h.view(T + 20) as v:
            self.assertEqual(v.changes(C, T)[0]["change"], "time")
        with self.h.view(T + 30) as v:
            self.assertEqual(v.changes(C, T + 20)[0]["change"], "revision")
        with self.h.view(T + 100) as v:
            self.assertEqual(v.changes(C, T + 30)[0]["change"], "new")

    def test_numeric(self):
        with self.assertRaises(ValueError):
            self.put(T, Record("2026-12-11", "daily", T, T, dict(amount=float("nan"))))

    def test_repeat_evidence(self):
        self.put(T, doc())
        self.put(T + 5, doc())
        e = self.events(T + 5)[0]["evidence"][0]
        self.assertEqual((e["firstSeen"], e["observed"]), (T, T + 5))
        self.assertEqual(self.h.trace(e["batch"])["observed"], T + 5)


class AsyncTests(Base, unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_waiter(self):
        svc = Shared(self.h, lambda: T)
        event = asyncio.Event()
        calls = []

        async def fetch(*a):
            calls.append(a)
            await event.wait()
            return Page([doc()], ["test"])

        a = asyncio.create_task(svc.refresh(C, "filings", fetch))
        b = asyncio.create_task(svc.refresh("sz000425", "filings", fetch))
        await asyncio.sleep(0.01)
        a.cancel()
        event.set()
        with self.assertRaises(asyncio.CancelledError):
            await a
        self.assertEqual((await b)["status"], "ok")
        self.assertEqual(len(calls), 1)

    async def test_restart_and_error(self):
        self.put(T, doc())
        t = T + 60001
        calls = []

        async def fail(*a):
            calls.append(a)
            raise TimeoutError()

        svc = Shared(self.h, lambda: t)
        self.assertEqual((await svc.refresh(C, "filings", fail))["status"], "error")
        t += 1000
        other = Shared(Hub(self.path), lambda: t)
        self.assertTrue((await other.refresh(C, "filings", fail))["stale"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(other.read([C])[C]["events"]), 1)
        with self.assertRaises(ValueError):
            other.read([C], asof=t + 1)
        t += 30000

        async def recover(*a):
            return Page([doc()], ["test"])

        self.assertFalse((await other.refresh(C, "filings", recover))["stale"])


if __name__ == "__main__":
    unittest.main()
