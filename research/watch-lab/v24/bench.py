"""Offline market clock and replay harness. No sockets, sleeps or system notifications."""

import math, statistics, time, ctypes
from collections import Counter
from dataset import LAB, GRID, checked, digest
from monitor import Watch, raw, fingerprint
from engine import replay
from evaluate import moves


def clock(i):
    h, m = map(int, GRID[i].split(":"))
    return (60 * h + m) * 60


def peak_mb():
    from ctypes import wintypes as wt

    class Counters(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("faults", wt.DWORD)] + [
            (name, ctypes.c_size_t) for name in "peak current a b c d e f".split()
        ]

    x = Counters()
    x.size = ctypes.sizeof(x)
    k = ctypes.windll.kernel32
    k.GetCurrentProcess.restype = wt.HANDLE
    ok = ctypes.windll.psapi.GetProcessMemoryInfo(
        wt.HANDLE(k.GetCurrentProcess()), ctypes.byref(x), x.size
    )
    checked(ok, "memory counters")
    return round(x.peak / 2**20, 1)


class Feed:
    def __init__(self, name, day, bars, problem=None):
        self.name, self.day, self.bars, self.problem = name, day, bars, problem
        self.calls = 0

    def read(self, d, c, start, end, now):
        self.calls += 1
        checked(
            d == self.day and 0 <= start <= end < len(GRID) and clock(end) <= now,
            "clock",
        )
        mode = self.problem(self.name, c, end, now) if self.problem else None
        if mode == "timeout":
            raise TimeoutError(self.name)
        if mode == "error":
            raise ConnectionResetError()
        if mode == "empty":
            return []
        rows = [(d, c, j, self.bars[c][j]) for j in range(start, end + 1)]
        if mode == "stale":
            return [(d, c, end - 1, self.bars[c][max(0, end - 1)])]
        if mode == "hole":
            return rows[1:]
        if mode == "wrong":
            return [(d, "wrong", end, rows[-1][-1])]
        if mode == "duplicate":
            return rows + rows[-1:]
        return rows


def identity(norm, feeds):
    return (
        fingerprint(norm)
        + "".join(f.name for f in feeds)
        + digest(LAB / "v22/engine.py")
        + digest(LAB / "v21/detector.py")
    )


def tick(w, i):
    n = w.advance(i, clock(i))
    w.deliver(i)
    times = []
    for second in range(3, 60, 3):
        if not w.due:
            break
        now = clock(i) + second
        if not any(w.routes[c].next_try <= now for c in w.due):
            continue
        times.append(second)
        n += w.advance(i, now, retry_only=True)
        w.deliver(i)
    return n, times


def percentile(v, p):
    return sorted(v)[math.ceil(len(v) * p) - 1]


def timings(values):
    return dict(
        n=len(values),
        mean=round(statistics.mean(values), 3),
        p50=round(statistics.median(values), 3),
        p95=round(percentile(values, 0.95), 3),
        p99=round(percentile(values, 0.99), 3),
        max=round(max(values), 3),
    )


def run(path, d, norm, feeds, restarts=()):
    signature = identity(norm, feeds)
    w = Watch(path, d, norm, feeds, signature)
    durations = []
    restored = []
    retry = []
    begin = time.perf_counter()
    cpu = time.process_time()
    for i in range(len(GRID)):
        if i in restarts:
            w.close()
            t = time.perf_counter()
            w = Watch(path, d, norm, feeds, signature)
            restored.append(round((time.perf_counter() - t) * 1000, 2))
        t = time.perf_counter()
        n, tries = tick(w, i)
        durations.append((time.perf_counter() - t) * 1000)
        if tries:
            retry.append([i, tries])
    wall = time.perf_counter() - begin
    used = time.process_time() - cpu
    db = w.conn
    history = {c: [] for c in norm}
    provenance = {c: [] for c in norm}
    for c, i, p, v, src in db.execute(
        "SELECT c,i,p,v,src FROM bars WHERE d=? ORDER BY c,i", (d,)
    ):
        checked(i == len(history[c]), "gap in journal")
        history[c].append((p, v))
        provenance[c].append(src)
    changes = db.execute(
        "SELECT c,i,at,what FROM changes WHERE d=? ORDER BY rowid", (d,)
    ).fetchall()
    logged = {
        (c, i, k): v
        for c, i, k, v in db.execute("SELECT c,i,kind,body FROM events WHERE d=?", (d,))
    }
    sent = {
        (c, i, k): v
        for c, i, k, v in db.execute("SELECT c,i,kind,body FROM inbox WHERE d=?", (d,))
    }
    silent = {
        (c, i, k)
        for c, i, k in db.execute(
            "SELECT c,i,kind FROM events WHERE d=? AND acked=-1", (d,)
        )
    }
    checked(
        set(logged) == set(sent) | silent
        and not silent.intersection(sent)
        and all(v == logged[k] for k, v in sent.items()),
        "delivery",
    )
    events = {}
    bysrc = {f.name: f.bars for f in feeds}
    for c, t in w.track.items():
        checked(len(history[c]) == len(GRID), "unrecovered " + c)
        actual = [bysrc[f][c][i] for i, f in enumerate(provenance[c])]
        checked(history[c] == [(b.close, b.volume) for b in actual], "fabricated bar")
        events[c] = t.finish()
        checked(
            events[c] == replay(norm[c], actual), "detector drift for consumed history"
        )
    checked(
        logged
        == {
            (c, e["i"], e["kind"]): raw(e)
            for c, a in events.items()
            for e in a
            if e.get("fast")
        },
        "lost/duplicate",
    )
    checked(db.execute("PRAGMA quick_check").fetchone() == ("ok",), "sqlite integrity")
    w.close()
    perf = dict(
        timing=timings(durations),
        wall=round(wall, 4),
        cpu=round(used, 4),
        batch=durations,
        peakMB=peak_mb(),
        restarts=restored,
    )
    audit = dict(
        bars=Counter(s for v in provenance.values() for s in v),
        total=len(logged),
        live=len(sent),
        silent=len(silent),
        silentTips=sum(k == "tip" for c, i, k in silent),
        changeCounts=Counter(r[-1] for r in changes),
        changes=[r for r in changes if r[0] == "sz002261"][:80],
        retry=retry[:20],
        requests={f.name: f.calls for f in feeds},
    )
    return events, perf, audit


def grade(events, bars):
    tips = []
    segments = []
    pushes = []
    for c, timeline in events.items():
        check = {x["ref"]: x for x in timeline if x["kind"] == "result"}
        notices = [x for x in timeline if x.get("fast")]
        for e in notices:
            i = e["i"]
            pushes.append([c, i, e["label"], e["price"]])
            if e["kind"] == "tip":
                result = check[i]
                forward = (
                    None
                    if i + 4 >= len(GRID) or i < 120 <= i + 4
                    else round(
                        100 * e["side"] * (bars[c][i + 4].close / e["price"] - 1), 6
                    )
                )
                tips.append(
                    [c, i, e["side"], result["label"], result["i"] - i, forward]
                )
        for x in moves(bars[c]):
            lead = max(
                (
                    x["i"] - e["i"]
                    for e in notices
                    if e["side"] == x["side"]
                    and 0 <= x["i"] - e["i"] <= 4
                    and not e["i"] < 120 <= x["i"]
                ),
                default=-1,
            )
            segments.append([c, x["i"], lead, x["side"]])
    return dict(notices=sorted(pushes, key=lambda t: t[1]), tips=tips, moves=segments)


def metrics(days):
    tips = [t for d in days for t in d["tips"]]
    leads = [x[2] for d in days for x in d["moves"]]
    counts = [len(d["notices"]) for d in days]
    early = [x for x in leads if x > 0]
    result = Counter(t[3] for t in tips)
    forward = [t[5] for t in tips if t[5] is not None]
    bursts = [Counter(x[1] for x in d["notices"]) for d in days]
    return dict(
        days=len(days),
        total=sum(counts),
        perDay=sum(counts) / len(days),
        peakMinute=max(max(b.values()) for b in bursts),
        tips=len(tips),
        confirmation=result,
        full=len(forward),
        follow=sum(x > 0 for x in forward),
        targets=len(leads),
        early=len(early),
        same=leads.count(0),
        miss=leads.count(-1),
        lead=round(statistics.mean(early), 3) if early else None,
        labels=Counter(x[2] for d in days for x in d["notices"]),
    )


def compare(a, b):
    def keys(events):
        return {
            (c, e["i"], e["kind"], e["side"], e["label"]): raw(e)
            for c, ls in events.items()
            for e in ls
            if e.get("fast")
        }

    v, w = keys(a), keys(b)
    return dict(
        lost=len(v.keys() - w.keys()),
        added=len(w.keys() - v.keys()),
        detail=sum(v[k] != w[k] for k in v.keys() & w.keys()),
        tipLost=sum(k[2] == "tip" for k in v.keys() - w.keys()),
        tipAdded=sum(k[2] == "tip" for k in w.keys() - v.keys()),
    )
