"""Exploratory chronological comparison after observing the aggregate gate results. No parameter search."""

from sources import HERE, LAB, read, DAYS
import numpy as np
from scipy.special import expit
from scipy.stats import rankdata
import json


def features(q, x):
    i, s = x["i"], x["side"]
    prices = q["close"][: i + 1]
    volumes = q["volume"][: i + 1]
    ret = [s * 100 * (prices[-1] / prices[-1 - n] - 1) for n in (1, 2, 5)]
    base = [*ret, np.log1p(volumes[-1] / max(1, np.mean(volumes[-6:-1]))), s]
    med = s * (x["med"] or 0)
    sector = [med, (x["breadth"] if x["breadth"] is not None else 0.5) - 0.5]
    strength = [abs(x["rel"] or 0), float(x["chosen"]["relative"])]
    infos = [
        int(any(r["kind"] == k for r in x["info"]))
        for k in ("news", "filings", "hot", "intraday", "buyers")
    ]
    return dict(
        price=base,
        industry=base + sector,
        relative=base + sector + strength,
        full=base + sector + strength + infos,
    )


def predict(train, y, test):
    scale = train.std(0)
    valid = scale > 1e-8

    def norm(a):
        z = ((a[:, valid] - train.mean(0)[valid]) / scale[valid]).clip(-4, 4)
        return np.column_stack((np.ones(len(z)), z))

    a = norm(train)
    w = np.zeros(a.shape[1])
    penalty = np.eye(len(w)) * 0.05 * len(a)
    penalty[0, 0] = 0
    for _ in range(30):
        p = expit(a @ w)
        update = np.linalg.solve(
            a.T @ ((p * (1 - p))[:, None] * a) + penalty, a.T @ (p - y) + penalty @ w
        )
        w -= update
        if np.linalg.norm(update) < 1e-9:
            break
    return expit(norm(test) @ w)


def score(p, y):
    p, y = np.asarray(p), np.asarray(y)
    sel = p >= 0.5
    n = int(y.sum())
    auc = float((rankdata(p)[y == 1].sum() - n * (n + 1) / 2) / n / (len(y) - n))
    return dict(
        n=len(y),
        ok=n,
        selected=int(sel.sum()),
        hits=int(y[sel].sum()),
        brier=float(np.mean((p - y) ** 2)),
        auc=auc,
    )


def run():
    saved = read(HERE / "result.json")
    raw = {(r["code"], r["date"]): r for r in read(LAB / "v22/replay.json")["cases"]}
    rows = [
        (q["date"], features(raw[q["code"], q["date"]], x), x)
        for q in saved["cases"]
        for x in q["tips"]
    ]
    out = {}
    for label in ("confirmation", "follow"):

        def outcome(x, label=label):
            if label == "confirmation":
                return (
                    int(x["outcome"] == "方向确认")
                    if x["outcome"] != "观察截止"
                    else None
                )
            return int(x["delta4"] > 0) if x["delta4"] is not None else None

        out[label] = {}
        for mode in rows[0][1]:
            bydate = {}
            pred = []
            actual = []
            for d in DAYS[5:]:
                earlier = [
                    (f[mode], outcome(x))
                    for day, f, x in rows
                    if day < d and outcome(x) is not None
                ]
                today = [(f[mode], x) for day, f, x in rows if day == d]
                # Score every candidate before looking at which outcomes will be evaluable.
                p = predict(
                    np.array([a for a, y in earlier]),
                    np.array([y for a, y in earlier]),
                    np.array([a for a, x in today]),
                )
                evaluated = [
                    (v, outcome(x))
                    for v, (_, x) in zip(p, today)
                    if outcome(x) is not None
                ]
                pp, yy = zip(*evaluated)
                bydate[d] = score(pp, yy)
                pred.extend(pp)
                actual.extend(yy)
            out[label][mode] = dict(all=score(pred, actual), daily=bydate)
            print(label, mode, out[label][mode]["all"])
    (HERE / "forward.json").write_text(
        json.dumps(out, indent=2, allow_nan=False), encoding="utf8"
    )


if __name__ == "__main__":
    run()
