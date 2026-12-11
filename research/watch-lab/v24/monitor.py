"""V2.4 closed-bar monitor. Logical time in seconds, transport injected by the caller."""

import sqlite3, json, hashlib, math
from dataclasses import dataclass, asdict
from dataset import Bar, GRID, checked
from engine import Tracker


def raw(v):
    return json.dumps(
        v, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    )


def fingerprint(norm):
    return hashlib.sha256(repr(norm).encode()).hexdigest()


@dataclass
class Route:
    active: int = 0
    next_try: int = 0
    fails: int = 0
    probe: int = 0
    successes: int = 0


class Watch:
    def __init__(self, path, day, norm, providers, identity):
        self.conn = sqlite3.connect(path)
        self.conn.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS meta(d TEXT PRIMARY KEY,identity TEXT);
        CREATE TABLE IF NOT EXISTS bars(d TEXT,c TEXT,i INTEGER,p REAL,v INTEGER,src TEXT,PRIMARY KEY(d,c,i)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS routes(d TEXT,c TEXT,state TEXT,PRIMARY KEY(d,c)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS events(d TEXT,c TEXT,i INTEGER,kind TEXT,body TEXT,seen INTEGER,acked INTEGER,
            PRIMARY KEY(d,c,i,kind)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS waiting ON events(d,acked) WHERE acked=0;
        CREATE TABLE IF NOT EXISTS inbox(d TEXT,c TEXT,i INTEGER,kind TEXT,body TEXT,PRIMARY KEY(d,c,i,kind)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS changes(d TEXT,c TEXT,i INTEGER,at INTEGER,what TEXT);
        """)
        self.day = day
        self.feeds = providers
        self.routes = {c: Route() for c in norm}
        self.track = {c: Tracker(v) for c, v in norm.items()}
        self.due = set()
        self.failed = False
        self.hook = lambda _: None
        self.conn.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (day, identity))
        self.conn.commit()
        checked(
            self.conn.execute("SELECT identity FROM meta WHERE d=?", (day,)).fetchone()
            == (identity,),
            "history, rules or providers changed",
        )
        for c, s in self.conn.execute("SELECT c,state FROM routes WHERE d=?", (day,)):
            self.routes[c] = Route(**json.loads(s))
            if self.routes[c].fails:
                self.due.add(c)
        # Rebuild detector windows, pending previews, grouping and cooldown from committed bars.
        for c, i, p, v in self.conn.execute(
            "SELECT c,i,p,v FROM bars WHERE d=? ORDER BY c,i", (day,)
        ):
            self.track[c].push(i, Bar(p, v))

    def close(self):
        self.conn.close()

    def request(self, f, c, start, end, now):
        try:
            block = self.feeds[f].read(self.day, c, start, end, now)
            if not block:
                return None
            # Reject holes, duplicates, out of order, stale timestamps and look-ahead.
            if len(block) != end - start + 1:
                return None
            for j, (d, code, idx, bar) in enumerate(block, start):
                if d != self.day or code != c or idx != j or not isinstance(bar, Bar):
                    return None
                if not math.isfinite(bar.close) or bar.close <= 0 or bar.volume < 0:
                    return None
            return block
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
            return None

    def choose(self, c, start, i, now, changes):
        st = self.routes[c]
        if now < st.next_try:
            return None

        def mark(msg):
            changes.append((self.day, c, i, now, msg))

        if st.active and now >= st.probe:
            ok = self.request(0, c, i, i, now)
            st.probe = now + 60
            st.successes = st.successes + 1 if ok else 0
            if st.successes >= 2:
                st.active = 0
                st.successes = 0
                mark("主源探测恢复")
        for f in (st.active, 1 - st.active):
            if f >= len(self.feeds):
                continue
            block = self.request(f, c, start, i, now)
            if block is None:
                continue
            if f != st.active:
                st.active = f
                st.successes = 0
                st.probe = now + 60
                mark("转备用" if f else "转主源")
            if st.fails:
                mark("重连成功")
            st.next_try = st.fails = 0
            self.due.discard(c)
            return block, self.feeds[f].name
        st.fails += 1
        st.next_try = now + min(30, 3 * 2 ** min(4, st.fails - 1))
        st.successes = 0
        mark("双源暂停" if st.fails == 1 else "重试失败")
        self.due.add(c)
        return None

    def advance(self, i, now, retry_only=False):
        checked(not self.failed and 0 <= i < len(GRID), "invalid monitor state")
        bars = []
        events = []
        states = []
        changes = []
        codes = tuple(self.due) if retry_only else self.track
        try:
            for c in codes:
                t = self.track[c]
                start = len(t.base.rows)
                if start > i or self.routes[c].next_try > now:
                    continue
                old = self.routes[c]
                before = tuple(vars(old).values())
                result = self.choose(c, start, i, now, changes)
                if before != tuple(vars(old).values()):
                    states.append((self.day, c, raw(asdict(old))))
                if not result:
                    continue
                block, source = result
                for d, code, j, b in block:
                    bars.append((d, c, j, b.close, b.volume, source))
                    for e in t.push(j, b):
                        if e.get("fast"):
                            # Keep the historical timestamp. Never sound old alerts on reconnect.
                            events.append(
                                (d, c, j, e["kind"], raw(e), i, -1 if j < i else 0)
                            )
            if not (bars or states or changes):
                return 0
            with self.conn:
                self.conn.executemany("INSERT INTO bars VALUES(?,?,?,?,?,?)", bars)
                self.hook("before_events")
                self.conn.executemany(
                    "INSERT INTO events VALUES(?,?,?,?,?,?,?)", events
                )
                self.conn.executemany(
                    "INSERT OR REPLACE INTO routes VALUES(?,?,?)", states
                )
                self.conn.executemany("INSERT INTO changes VALUES(?,?,?,?,?)", changes)
            self.hook("after_commit")
            return len(bars)
        except BaseException:
            self.failed = True
            raise

    def deliver(self, i):
        # The local simulated receiver enforces idempotency by event ID. No OS alerts.
        rows = self.conn.execute(
            "SELECT d,c,i,kind,body FROM events WHERE d=? AND acked=0", (self.day,)
        ).fetchall()
        if not rows:
            return 0
        with self.conn:
            self.conn.executemany(
                "INSERT OR IGNORE INTO inbox VALUES(?,?,?,?,?)",
                (r for r in rows if r[2] == i),
            )
        self.hook("after_delivery")
        with self.conn:
            self.conn.execute(
                "UPDATE events SET acked=CASE WHEN i=? OR EXISTS (SELECT 1 FROM inbox x WHERE (x.d,x.c,x.i,x.kind)=(events.d,events.c,events.i,events.kind)) THEN 1 ELSE -1 END WHERE d=? AND acked=0",
                (i, self.day),
            )
        return len(rows)
