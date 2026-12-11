"""Boundary fixtures are synthetic only here. Report source is exclusively frozen quotes."""

import unittest
from inputs_local import *
from detector import Normal, Detector, play, profile
from evaluate import summary

NORMAL = (Normal(0.05, 0.1, 100),) * len(GRID)


def sample(price=10, v=100):
    return [Bar(10, 100)] * 5 + [Bar(price, v)]


class Check(unittest.TestCase):
    def test_price_and_direction(self):
        for p, label in [(10.1, "快速拉升"), (9.9, "快速跳水")]:
            self.assertEqual(play(NORMAL, sample(p))[0]["label"], label)

    def test_vol_requires_both(self):
        self.assertFalse(play(NORMAL, sample(10, 199)))
        self.assertEqual(play(NORMAL, sample(10, 200))[0]["label"], "异常放量")
        self.assertFalse(play((Normal(0.05, 0.1, 200),) * 237, sample(10, 220)))
        self.assertFalse(play(NORMAL, [Bar(10, 0)] * 5 + [Bar(10, 600)]))

    def test_combo(self):
        for p, label in [(10.1, "放量上涨"), (9.9, "放量下跌")]:
            self.assertEqual(
                [e["label"] for e in play(NORMAL, sample(p, 300))], [label]
            )

    def test_adaptation(self):
        high = (Normal(0.5, 0.7, 100),) * 237
        self.assertFalse(play(high, sample(10.06)))
        self.assertTrue(play(NORMAL, sample(10.06)))
        self.assertTrue(play(high, sample(10.1)))
        self.assertFalse(play(high, sample(10.1), False))

    def test_gap_and_duplicate(self):
        d = Detector(NORMAL)
        d.push(0, Bar(10, 10))
        for i in (0, 2):
            with self.assertRaises(ValueError):
                d.push(i, Bar(10, 10))
        with self.assertRaises(ValueError):
            profile([])
        for x in (0, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                Bar(x, 10)

    def test_cooldown_reversal(self):
        e = play(NORMAL, sample(10.1) + [Bar(10, 100), Bar(10.1, 100)])
        self.assertEqual([x["side"] for x in e], [1, -1])

    def test_lookback(self):
        rows = sample(10.2, 100) + [Bar(10.4, 300)]
        self.assertEqual(
            [e["label"] for e in play(NORMAL, rows)], ["快速拉升", "放量上涨"]
        )

    def test_real_prefix_and_evidence(self):
        report = read(ROOT / "replay.json")
        self.assertEqual(len(report["cases"]), 70)
        for q in report["cases"]:
            data = sina(q["code"])
            self.assertEqual(
                q["prior"], DAYS[DAYS.index(q["date"]) - 3 : DAYS.index(q["date"])]
            )
            pr = profile([data[k] for k in q["prior"]])
            rows = data[q["date"]]
            for end in [6, 43, 120, 126, 186, 237]:
                actual = play(pr, rows[:end])
                self.assertEqual(
                    actual,
                    [
                        {
                            k: v
                            for k, v in e.items()
                            if k not in ("focus", "fwd", "time")
                        }
                        for e in q["v2"]
                        if e["i"] < end
                    ],
                )
            self.assertEqual(len({e["i"] for e in q["v2"]}), len(q["v2"]))
            for event in q["v2"]:
                i = event["i"]
                self.assertEqual(event["price"], rows[i].close)
                self.assertAlmostEqual(
                    event["five"],
                    100 * (rows[i].close - rows[i - 5].close) / rows[i - 5].close,
                    6,
                )
                if "放量" in event["label"]:
                    self.assertGreaterEqual(
                        5 * rows[i].volume,
                        2 * sum(row.volume for row in rows[i - 5 : i]),
                    )
                    self.assertGreaterEqual(rows[i].volume, 1.5 * event["normalVol"])
                if event["side"]:
                    window = event["window"]
                    self.assertGreaterEqual(
                        event["side"] * event["one" if window == 1 else "five"],
                        event["t1" if window == 1 else "t5"],
                    )
                for n in (5, 15, 30):
                    expected = (
                        round((rows[i + n].close / rows[i].close - 1) * 100, 8)
                        if i + n < len(rows)
                        else None
                    )
                    self.assertEqual(expected, event["fwd"][str(n)])
        for m in report["stats"]:
            self.assertEqual(summary(report["cases"], m), report["stats"][m])


if __name__ == "__main__":
    unittest.main()
