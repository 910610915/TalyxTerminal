import unittest
from collections import Counter
from core import ROOT, LAB, read, checksum, reference
from explain import visible, stamp, key, sector, move


class Isolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.a = read(ROOT / "audit.json")
        cls.raw = read(LAB / "v22/replay.json")

    def test_every_run(self):
        for g in ("cases", "peers"):
            expected = reference(self.raw[g])
            runs = self.a[g]["runs"]
            self.assertEqual(len(runs), 15)
            for r in runs:
                self.assertEqual(r["sha"], checksum(expected))
                self.assertEqual(r["total"], len(expected))
                self.assertEqual(r["tips"], 380 if g == "cases" else 22)
                self.assertEqual(r["diff"], 0)
                for f, codes in r["codes"].items():
                    self.assertEqual(len(codes), len(expected))
                    self.assertEqual(
                        Counter(codes),
                        Counter(
                            {
                                dict(
                                    ok="+",
                                    error="!",
                                    empty="-",
                                    skipped="~",
                                    timeout="T",
                                )[s]: n
                                for s, n in r["stats"][f].items()
                            }
                        ),
                    )

    def test_old_mutes(self):
        current = {key(e) for e in self.a["cases"]["notices"]}
        self.assertEqual(len(set(self.a["oldMuted"]) & current), 68)
        self.assertEqual(
            sum(
                self.a["after"][k]["outcome"] == "方向确认" for k in self.a["oldMuted"]
            ),
            35,
        )

    def test_stall_and_recovery(self):
        runs = {r["mode"]: r for r in self.a["cases"]["runs"]}
        self.assertEqual(runs["stall"]["stats"]["news"]["skipped"], 1886)
        for f, codes in runs["normal"]["codes"].items():
            for i, e in enumerate(self.a["cases"]["notices"]):
                self.assertEqual(
                    runs["mid"]["codes"][f][i],
                    "!" if e["time"].startswith("10:") else codes[i],
                )

    def test_clock(self):
        now = stamp("2026-12-11", 30)
        e = {"code": "sz002261", "date": "2026-12-11", "i": 30}
        for f in ("news", "filings", "hot", "flow"):
            row = dict(
                known=now,
                at=now,
                kind="intraday" if f == "flow" else f,
                origin="test",
                title="拓维信息",
                five=-1,
            )
            self.assertIsNone(visible(f, e, [dict(row, known=now + 1)]))
            self.assertIsNone(visible(f, e, [dict(row, availableAt=now + 1)]))
            self.assertIsNotNone(visible(f, e, [row]))
            if f == "flow":
                self.assertIsNone(visible(f, e, [dict(row, at=now - 600001)]))

    def test_market_boundaries(self):
        self.assertIsNone(move({115: 100, 120: 102}, 120))
        self.assertIsNone(move({1: 100, 7: 102}, 7))
        self.assertIsNone(
            sector(dict(code="sz002261", i=7, date="2026-12-11", five=0.2), {})
        )

    def test_core_gap(self):
        self.assertEqual(
            self.a["control"],
            dict(
                paused=[["sz002261", "2026-12-11", "10:00"]],
                noticesLost=12,
                otherDiff=0,
            ),
        )


if __name__ == "__main__":
    unittest.main()
