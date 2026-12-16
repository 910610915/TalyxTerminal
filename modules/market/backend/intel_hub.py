"""TALYX Information V2.1. SQLite journal shared by readers, no networking on reads."""

import hashlib
import json
import math
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

CN = timezone(timedelta(hours=8))
DAY = 86400000


def clock():
    return time.time_ns() // 1000000


def ms(text):
    t = datetime.fromisoformat(text)
    if t.tzinfo is None:
        t = t.replace(tzinfo=CN)
    return round(t.timestamp() * 1000)


def timestamp(t):
    if type(t) != int or not 946684800000 <= t < 4102444800000:
        raise ValueError("expected epoch milliseconds")
    return t


def symbol(s):
    if s == "market":
        return s
    s = s.strip().upper()
    if re.fullmatch(r"(SH|SZ|BJ)[0-9]{6}", s):
        s = s[2:] + "." + s[:2]
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", s):
        raise ValueError("exchange required")
    return s


def encode(x):
    return json.dumps(
        x, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(b):
    return hashlib.sha256(b).hexdigest()


def fingerprint(x):
    return digest(encode(x).encode())


from vocabulary.intel_cards import cluster
from vocabulary.intel_cards import headline_key as headline_key
from vocabulary.intel_cards import normalize as normalize


@dataclass(frozen=True)
class Record:
    key: str
    kind: str
    published: int
    available: int
    data: dict
    direct: bool = True

    def check(self):
        if not isinstance(self.key, str) or not self.key.strip() or not self.kind:
            raise ValueError("empty key")
        if timestamp(self.published) > timestamp(self.available):
            raise ValueError("invalid release time")
        if self.kind in ("新闻", "快讯", "公告"):
            if not self.data["title"].strip():
                raise ValueError("empty title")
            url = self.data.get("url")
            if url and (
                urlsplit(url).scheme not in ("http", "https")
                or not urlsplit(url).hostname
            ):
                raise ValueError("invalid URL")
        if self.kind in ("minute", "daily"):
            if not math.isfinite(self.data["amount"]):
                raise ValueError("bad money")
            if self.published != ms(
                self.key if self.kind == "minute" else self.key + " 15:00"
            ):
                raise ValueError("bad interval")


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS batches(
 id TEXT PRIMARY KEY,subject TEXT NOT NULL,feed TEXT NOT NULL,observed INTEGER NOT NULL,
 status TEXT NOT NULL,origin TEXT NOT NULL, note TEXT NOT NULL, n INTEGER NOT NULL,
 UNIQUE(subject,feed,observed));
CREATE TABLE IF NOT EXISTS revisions(
 vid TEXT PRIMARY KEY,feed TEXT NOT NULL,key TEXT NOT NULL,kind TEXT NOT NULL,
 published INTEGER NOT NULL,available INTEGER NOT NULL,body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chunks(
 chunk INTEGER PRIMARY KEY,sha TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS members(
 chunk INTEGER REFERENCES chunks(chunk),key TEXT NOT NULL,
 vid TEXT NOT NULL REFERENCES revisions(vid),direct INTEGER NOT NULL,
 PRIMARY KEY(chunk,key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS links(
 batch TEXT REFERENCES batches(id),chunk INTEGER REFERENCES chunks(chunk),
 PRIMARY KEY(batch,chunk)) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS sightings AS
 SELECT b.subject,b.feed,m.key,b.observed,m.vid,b.id AS batch,m.direct
 FROM batches b JOIN links l ON b.id=l.batch JOIN members m ON m.chunk=l.chunk;
CREATE INDEX IF NOT EXISTS batches_feed_clock ON batches(subject,feed,observed) WHERE n>0;
"""


class Hub:
    def __init__(self, path, project=None):
        self.project = project
        self.path = Path(path).resolve()
        with closing(self.connect()) as db:
            if db.execute("pragma user_version").fetchone()[0] not in (0, 2):
                raise ValueError("unknown schema")
            db.executescript(SCHEMA)

    def connect(self, ro=False):
        db = sqlite3.connect(
            self.path.as_uri() + ("?mode=ro" if ro else ""), uri=True, timeout=15
        )
        db.execute("PRAGMA foreign_keys=ON")
        db.row_factory = sqlite3.Row
        return db

    def ingest(self, subject, feed, observed, origin, records, *, issue="", partial=""):
        subject = symbol(subject)
        timestamp(observed)
        if not feed or not origin:
            raise ValueError("source required")
        prepared = {}
        for r in records:
            r.check()
            rev = (feed, r.key, r.kind, r.published, r.available, encode(r.data))
            # Equal prices or amounts for distinct instruments must remain separate facts.
            identity = rev if r.kind in ("新闻", "快讯") else (subject, rev)
            v = (fingerprint(identity), *rev, int(r.direct))
            if prepared.setdefault(r.key, v) != v:
                raise ValueError("conflicting values for one source identity")
        if issue and prepared:
            raise ValueError("failure cannot replace data")
        status = (
            "error"
            if issue
            else "partial"
            if partial
            else "ok"
            if prepared
            else "empty"
        )
        meta = (
            subject,
            feed,
            observed,
            status,
            encode(origin),
            issue or partial,
            len(prepared),
        )
        bid = fingerprint((meta, sorted((r[0], r[-1]) for r in prepared.values())))
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM batches WHERE id=?", (bid,)).fetchone():
                return False
            db.execute("INSERT INTO batches VALUES(?,?,?,?,?,?,?,?)", (bid, *meta))
            # Stable time chunks share unchanged history, even when the latest bar changes.
            chunks = defaultdict(list)
            for key, v in prepared.items():
                kind = v[3]
                if kind == "minute":
                    group = key[:14]
                elif kind == "bar":
                    group = key[:11]
                elif kind == "daily":
                    group = key[:7]
                else:
                    group = "events"
                chunks[group].append(key)
            for keys in chunks.values():
                fp = fingerprint(
                    sorted((prepared[k][0], prepared[k][-1]) for k in keys)
                )
                row = db.execute(
                    "SELECT chunk FROM chunks WHERE sha=?", (fp,)
                ).fetchone()
                if row:
                    chunk = row[0]
                else:
                    chunk = db.execute(
                        "INSERT INTO chunks(sha) VALUES(?)", (fp,)
                    ).lastrowid
                    db.executemany(
                        "INSERT INTO revisions VALUES(?,?,?,?,?,?,?) ON CONFLICT(vid) DO NOTHING",
                        (prepared[k][:-1] for k in keys),
                    )
                    db.executemany(
                        "INSERT INTO members VALUES(?,?,?,?)",
                        ((chunk, k, prepared[k][0], prepared[k][-1]) for k in keys),
                    )
                db.execute("INSERT INTO links VALUES(?,?)", (bid, chunk))
            if prepared and self.project:
                self.project(db, subject, feed, observed, records)
        return True

    @contextmanager
    def view(self, asof):
        with closing(self.connect(True)) as db:
            db.execute("BEGIN")
            db.execute("SELECT 1 FROM batches LIMIT 1").fetchone()
            yield View(db, timestamp(asof))

    def trace(self, bid):
        with closing(self.connect(True)) as db:
            row = db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
            if not row:
                raise KeyError(bid)
            return {**dict(row), "origin": json.loads(row["origin"])}


class View:
    def __init__(self, db, t):
        self.db = db
        self.t = t

    def status(self, subject, feed, ttl=None):
        args = (symbol(subject), feed, self.t)
        last = self.db.execute(
            "SELECT observed,status,n,note,id FROM batches WHERE subject=? AND feed=? AND observed<=? ORDER BY observed DESC LIMIT 1",
            args,
        ).fetchone()
        if not last:
            return dict(status="unseen", stale=True, lastGood=None)
        good = self.db.execute(
            "SELECT max(observed) FROM batches WHERE subject=? AND feed=? AND observed<=? AND n>0",
            args,
        ).fetchone()[0]
        return dict(
            **dict(last),
            lastGood=good,
            stale=last["status"] != "ok"
            or (ttl is not None and self.t - last["observed"] >= ttl),
        )

    def records(self, subject, feeds, *, since=0, key=None, direct=True):
        if not feeds:
            return []
        marks = ",".join("?" for _ in feeds)
        # Choose the latest eligible revision before filtering title matches or lookback.
        sql = f"""WITH eligible AS (
          SELECT s.*,v.kind,v.published,v.available,
            row_number() over (partition by s.feed,s.key order by s.observed desc) AS pos,
            min(s.observed) over (partition by s.vid) AS firstSeen
          FROM sightings s JOIN revisions v ON v.vid=s.vid
          WHERE s.subject=? AND s.feed IN ({marks}) AND s.observed<=? AND v.available<=?
          {"AND s.key=?" if key is not None else ""})
          SELECT e.*,v.body FROM eligible e JOIN revisions v USING(vid)
          WHERE pos=1 AND e.published>? AND e.direct>=? ORDER BY e.published DESC,e.feed,e.key"""
        args = [symbol(subject), *feeds, self.t, self.t]
        if key is not None:
            args.append(key)
        rows = []
        for row in self.db.execute(sql, args + [since, int(direct)]):
            d = dict(row)
            d.pop("pos")
            d["payload"] = json.loads(d.pop("body"))
            rows.append(d)
        return rows

    def events(self, subject, lookback=DAY, *, include_related=False):
        feeds = (
            ("wscn", "liveCheck", "sinaLive")
            if subject == "market"
            else ("news", "search", "filings", "emAnn")
        )
        return cluster(
            self.records(
                subject, feeds, since=self.t - lookback, direct=not include_related
            )
        )

    def five(self, subject, day, end, provider="sina"):
        if provider not in ("sina", "em"):
            raise ValueError("unknown provider")
        at = datetime.strptime(day + " " + end, "%Y-%m-%d %H:%M")
        k = at.hour * 60 + at.minute
        if not (575 <= k <= 690 or 785 <= k <= 900):
            return None
        prior = "11:30" if k == 785 else (at - timedelta(minutes=5)).strftime("%H:%M")

        def sample(t):
            r = self.records(subject, [provider + "_min"], key=day + " " + t)
            return r[0] if r else None

        a, b = sample(prior), sample(end)
        if not a or not b:
            return None
        return dict(
            provider=provider,
            estimated=provider == "sina",
            start=prior,
            end=end,
            amount=b["payload"]["amount"] - a["payload"]["amount"],
            evidence=[a, b],
        )

    def changes(self, subject, after):
        """Net changes between eligible snapshots, not repeated polling or trading alerts."""
        timestamp(after)
        if after > self.t:
            raise ValueError("reversed interval")
        feeds = (
            ("wscn", "liveCheck", "sinaLive")
            if subject == "market"
            else ("news", "search", "filings", "emAnn")
        )

        def keyed(view):
            return {
                (x["feed"], x["key"]): x
                for x in view.records(subject, feeds, direct=False)
            }

        old = keyed(View(self.db, after))
        out = []
        for key, r in keyed(self).items():
            then = old.get(key)
            if not then:
                category = "new"
            elif then["direct"] != r["direct"]:
                category = "association"
            elif then["vid"] == r["vid"]:
                continue
            elif then["payload"] == r["payload"]:
                category = "time"
            else:
                category = "revision"
            out.append(dict(change=category, current=r, previous=then))
        return out

    def funds(self, subject, day, end):
        def daily(src):
            data = self.records(subject, [src + "_day"], key=day)
            return data[0] if data else None

        return {
            src: dict(five=self.five(subject, day, end, src), day=daily(src))
            for src in ("sina", "em")
        }

    def board(self, feed):
        current = self.records("market", [feed], key="snapshot")
        return current[0] if current else None

    def context(self, subject, lookback=DAY):
        fields = (
            (
                "news",
                "search",
                "filings",
                "emAnn",
                "sina_min",
                "sina_day",
                "em_min",
                "em_day",
                "tx",
            )
            if subject != "market"
            else (
                "wscn",
                "liveCheck",
                "sinaLive",
                "hot",
                "buyers",
                "sectors",
                "trends",
                "headlines",
            )
        )
        return dict(
            subject=symbol(subject),
            asOf=self.t,
            events=self.events(subject, lookback),
            status={
                f: self.status(
                    subject, f, 60000 if f.endswith("_min") or f == "tx" else 300000
                )
                for f in fields
            },
        )
