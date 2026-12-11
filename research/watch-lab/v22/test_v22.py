"""Regression, causality and edge-case checks. No external I/O or simulated fills."""

import unittest, copy
from extra import ROOT, V, EXTRA
from inputs_local import Bar, GRID, DAYS, NAMES, sina, tx, read
from detector import profile, Normal
from engine import Tracker
from audit22 import stats, get_extra
from collections import Counter


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.stream = Tracker([Normal(0.20, 0.40, 100)] * len(GRID))

    def feed(self, rows):
        events = []
        for price, vol in rows:
            events.extend(self.stream.push(len(self.stream.base.rows), Bar(price, vol)))
        return events

    def test_invalid(self):
        self.stream.push(0, Bar(10, 1))
        for ix in (0, 2):
            with self.assertRaises(ValueError):
                self.stream.push(ix, Bar(10, 1))
        with self.assertRaises(ValueError):
            self.stream.finish()

    def test_tip_confirmed(self):
        trace = self.feed([(10, 100)] * 5 + [(10.06, 100), (10.11, 100)])
        self.assertEqual(
            [e["label"] for e in trace], ["上行预警", "方向确认", "快速拉升"]
        )
        self.assertEqual([e["fast"] for e in trace if "fast" in e], [True, False])
        self.assertEqual([e["push"] for e in trace if "push" in e], [False, True])

    def test_expiry(self):
        log = self.feed([(10, 100)] * 5 + [(10.06, 100)] * 5)
        self.assertEqual(
            (log[-1]["label"], log[-1]["i"] - log[-1]["ref"]), ("到期未确认", 4)
        )

    def test_rejection(self):
        log = self.feed([(10, 100)] * 5 + [(10.06, 100), (9.85, 100)])
        self.assertEqual(log[-2]["label"], "反向失效")
        self.assertTrue(log[-1]["fast"] and log[-1]["push"])

    def test_link_reversal(self):
        trace = self.feed(
            [(10, 100)] * 5 + [(10, 250), (10.2, 100), (9.80, 100), (9.75, 800)]
        )
        sig = [e for e in trace if e["kind"] == "signal"]
        self.assertEqual([e["side"] for e in sig], [0, 1, -1, -1])
        self.assertEqual([e["push"] for e in sig], [True, True, True, False])
        self.assertEqual(len(set(e["group"] for e in sig)), 1)

    def test_timeout_and_lunch(self):
        timeline = self.feed(
            [(10, 100)] * 5
            + [(10, 400)]
            + [(10, 100)] * 113
            + [(10.06, 100), (10.20, 100)]
        )
        self.assertIn("静默结束", [r["label"] for r in timeline])
        self.assertIn("观察截止", [r["label"] for r in timeline])
        self.assertIn("午休", [r["label"] for r in timeline])
        self.assertGreater(timeline[-1]["group"], timeline[-2]["group"])

    def test_no_change_to_prior_records(self):
        self.feed([(10, 100)] * 5 + [(10.06, 100)])
        old = copy.deepcopy(self.stream.timeline)
        self.feed([(10.11, 100)] * 13)
        self.assertEqual(old, self.stream.timeline[: len(old)])

    def test_real_prefixes_and_lifecycle(self):
        r = read(ROOT / "replay.json")
        data = {k: (sina(k) if k in NAMES else get_extra(k)) for k in (*NAMES, *EXTRA)}
        self.assertEqual(len(r["cases"]), 105)
        for q in r["cases"] + r["peers"]:
            c = q["code"]
            day = q["date"]
            j = DAYS.index(day)
            norm = profile([data[c][k] for k in DAYS[j - 3 : j]])
            bars = tx(c) if any(q is peer for peer in r["peers"]) else data[c][day]
            stream = Tracker(norm)
            for i, b in enumerate(bars):
                stream.push(i, b)
                if i in (5, 22, 72, 119, 120, 131, 132, 133, 157, 206, 235):
                    self.assertEqual(
                        stream.timeline, [e for e in q["events"] if e["i"] <= i]
                    )
            self.assertEqual(stream.finish(), q["events"])
            for key in ("fast", "push"):
                self.assertLessEqual(
                    max(
                        Counter(e["i"] for e in q["events"] if e.get(key)).values(),
                        default=0,
                    ),
                    1,
                )
            for e in q["events"]:
                if e["kind"] == "signal" and e["stage"].startswith("转为"):
                    self.assertTrue(e["push"])
                if e["kind"] == "tip":
                    cks = q["checks"][str(e["i"])]
                    self.assertLessEqual(cks["after"], 4)
                if e["kind"] == "end":
                    legs = [
                        p["i"]
                        for p in q["events"]
                        if p["kind"] in ("signal", "tip") and p["group"] == e["group"]
                    ]
                    self.assertLess(max(legs) - min(legs), 30)
                    self.assertEqual(min(legs) < 120, max(legs) < 120)

    def test_reference_recounts(self):
        r = read(ROOT / "replay.json")
        for q in r["cases"] + r["peers"]:
            for x in q["targets"]:
                for k in ("v21", "push", "fast", "panel"):
                    positions = [
                        e["i"]
                        for e in q["events"]
                        if e["kind"] in ("signal", "tip")
                        and e["side"] == x["side"]
                        and x["i"] - 4 <= e["i"] <= x["i"]
                        and (
                            k == "panel"
                            or (k == "v21" and e["kind"] == "signal")
                            or e.get(k)
                        )
                    ]
                    self.assertEqual(x[k], x["i"] - min(positions) if positions else -1)
        self.assertEqual(stats(r["cases"])["v21"]["count"], 2090)


if __name__ == "__main__":
    unittest.main()
