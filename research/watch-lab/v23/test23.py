import unittest
from sources import HERE, LAB, ALL, PEERS, read, digest, stamp
from context23 import evidence, context, Router, H


class Test23(unittest.TestCase):
    def test_no_self(self):
        for c, (_, peers) in PEERS.items():
            self.assertNotIn(c, peers)
            self.assertEqual(len(peers), len(set(peers)))
            self.assertGreaterEqual(len(peers), 3)

    def test_data_clock(self):
        c = "sz002261"
        now = stamp("2026-12-08", 40)
        news = dict(
            known=now, availableAt=now + 1, feed="news", origin="回溯", title=ALL[c]
        )
        self.assertFalse(evidence(c, now, [news], 1))
        self.assertTrue(evidence(c, now + 1, [news], 1))
        self.assertFalse(evidence(c, now + 1, [news], 1, True))
        self.assertFalse(evidence(c, now + 6 * H + 2, [news], 1))
        self.assertFalse(evidence(c, now + 1, [dict(news, title="无直接提及")], 1))
        for k in ("filings", "hot", "buyers", "intraday"):
            r = dict(
                known=now, feed=k, origin="存档", title=ALL[c], amount=100, five=100
            )
            self.assertFalse(evidence(c, now - 1, [r], 1))
            self.assertTrue(evidence(c, now, [r], 1))
            if k in ("buyers", "intraday"):
                self.assertFalse(evidence(c, now + 600001, [r], 1))
                self.assertFalse(evidence(c, now, [r], -1))

    def test_fallback_and_sign(self):
        c = "sz002261"
        d = "2026-12-08"
        e = dict(i=10, side=-1, five=-0.4, price=12)
        prices = {p: {5: 10, 10: 9.98} for p in PEERS[c][1]}
        x = context(c, d, e, prices, [])
        self.assertTrue(x["chosen"]["sector"])
        self.assertAlmostEqual(x["rel"], -0.20)
        for p in list(prices)[:2]:
            del prices[p][10]
        x = context(c, d, e, prices, [])
        self.assertIsNone(x["med"])
        self.assertTrue(x["chosen"]["v23"])

    def test_silent_does_not_cancel_alert(self):
        for accepted in (False, True):
            r = Router()
            r.step(10, [dict(kind="tip", side=1)], accepted)
            r.step(
                11,
                [
                    dict(kind="result", ref=10, label="方向确认"),
                    dict(kind="signal", stage="方向出现", side=1, push=True),
                ],
                False,
            )
            self.assertEqual(
                r.events, [(10, 1, "tip")] if accepted else [(11, 1, "signal")]
            )

    def test_full_replay(self):
        a = read(HERE / "result.json")
        self.assertEqual(len(a["cases"]), 105)
        self.assertEqual(len(a["alternate"]), 7)
        for k, v in a["stats"]["all"].items():
            self.assertEqual(
                v["n"], sum(v[j] for j in ["expired", "cut", "opposite", "confirmed"])
            )
            self.assertEqual(v["total"], v["early"] + v["on"] + v["miss"])
        for q in a["cases"] + a["alternate"]:
            for t in q["tips"]:
                self.assertTrue(
                    all(r["t"] <= stamp(q["date"], t["i"]) for r in t["info"])
                )
                self.assertTrue(t["chosen"]["v23"] or not t["chosen"]["combined"])
                self.assertNotIn(q["code"], t["peers"])

    def test_inputs(self):
        for c in ALL:
            self.assertFalse(read(HERE / "public" / f"{c}.json")["errors"])
        for path, sha in read(HERE / "sha256.json").items():
            self.assertEqual(digest(LAB / path), sha, path)


if __name__ == "__main__":
    unittest.main()
