"""The identity table: instruments, code history, external ids and search.

Listings (identityVersion 2) get a random id the first time Market sees them and
keep it through renames, code changes, exchange moves and source changes. Codes
are (market, code, start, end) periods pointing at an id; a date before a code's
start does not match (codes are reused), so the start only moves earlier when a
source returns an earlier bar. Venue contracts (identityVersion 1, crypto) hash
their fields; a reused venue symbol is a separate contract with ``retiredAt``.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

import orjson
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument

from . import codes as codes_module
from .common import DAY_NS, MarketError, now_ns
from .display import presented, typed_codes

# Yahoo covers US, HK, CN and TW, Baostock and Tushare CN.
ADJUSTMENT_MARKETS = frozenset({"US", "HK", "CN", "TW"})
FAR = 2**62
SCHEMA = """
create table if not exists instruments(
  id text primary key, kind text not null, market text not null, code text not null, name text,
  asset_class text, active integer not null default 1, merged_into text, record text not null, created integer);
create index if not exists instruments_market on instruments(market, asset_class);
create index if not exists instruments_name on instruments(name collate nocase);
create table if not exists codes(
  market text not null, code text not null collate nocase, start integer not null, end integer, id text not null,
  name text);
create index if not exists codes_code on codes(code collate nocase, market);
create index if not exists codes_id on codes(id);
create table if not exists source_keys(source text not null, key text not null, start integer not null, id text not null,
  end integer, primary key(source, key, start));
create table if not exists conflicts(id text not null, code text not null, start integer, end integer, other text not null,
  claimed_by text not null, reason text not null);
create table if not exists catalogs(venue text not null, family text not null, state text not null, problem text,
  loaded_at integer, revision text, primary key(venue, family));
create table if not exists segments(venue text not null, family text not null, native text not null,
  value text not null, primary key(venue, family, native));
create table if not exists instrument_meta(id text primary key, industry text);
create table if not exists identity_revisions(market text primary key, revision integer not null default 0);
create virtual table if not exists names_prefix using fts5(id unindexed, name, prefix='1 2 3');
create virtual table if not exists names_tri using fts5(id unindexed, name, tokenize='trigram');
"""


def new_listing_id() -> str:
    return "vi2_" + uuid.uuid4().hex


class IdentityStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._local = threading.local()
        self._connections: set[sqlite3.Connection] = set()
        self._write = threading.RLock()
        with self.db() as db:
            db.executescript(SCHEMA)
        self.revision: int = now_ns()

    def _bump_revision(self) -> None:
        with self._write:
            self.revision = max(self.revision + 1, now_ns())

    def db(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            connection.execute("pragma journal_mode=wal")
            connection.execute("pragma synchronous=normal")
            self._local.connection = connection
            with self._write:
                self._connections.add(connection)
        return connection

    def close(self) -> None:
        with self._write:
            conns = list(self._connections)
            self._connections.clear()
        for connection in conns:
            connection.close()
        self._local.connection = None

    def identity_revision(self, market: str) -> int:
        """Persisted monotonically increasing structural mapping revision for ``market``."""
        row = self.db().execute("select revision from identity_revisions where market=?", (market,)).fetchone()
        return int(row[0]) if row else 0

    def identity_revisions(self) -> dict[str, int]:
        rows = self.db().execute("select market, revision from identity_revisions").fetchall()
        return {str(market): int(rev) for market, rev in rows}

    @staticmethod
    def _bump_identity_revision(db: sqlite3.Connection, market: str) -> int:
        db.execute(
            "insert into identity_revisions(market, revision) values(?, 1) "
            "on conflict(market) do update set revision = revision + 1",
            (market,),
        )
        row = db.execute("select revision from identity_revisions where market=?", (market,)).fetchone()
        return int(row[0])

    # ── records ─────────────────────────────────────────────────────────────

    def record(self, instrument_id: str) -> dict | None:
        row = self.db().execute("select record, merged_into from instruments where id=?", (instrument_id,)).fetchone()
        if row is None:
            return None
        if row[1]:
            return self.record(row[1])
        return presented(orjson.loads(row[0]))

    def records(self, instrument_ids: list[str]) -> dict[str, dict]:
        """Batch-load records for many instrument IDs in 500-item SQLite queries (following ``merged_into``)."""
        unique = list(dict.fromkeys(iid for iid in instrument_ids if iid))
        if not unique:
            return {}
        db = self.db()
        out: dict[str, dict] = {}
        merged: list[tuple[str, str]] = []
        for i in range(0, len(unique), 500):
            chunk = unique[i:i + 500]
            qs = ",".join("?" for _ in chunk)
            rows = db.execute(f"select id, record, merged_into from instruments where id in ({qs})", chunk).fetchall()
            for iid, raw, target in rows:
                if target:
                    merged.append((iid, target))
                else:
                    out[iid] = presented(orjson.loads(raw))
        for iid, target in merged:
            rec = out.get(target)
            if rec is None:
                rec = self.record(target)
            if rec is not None:
                out[iid] = rec
        return out

    def survivor(self, instrument_id: str) -> str | None:
        row = self.db().execute("select merged_into from instruments where id=?", (instrument_id,)).fetchone()
        if row is None:
            return None
        return self.survivor(row[0]) if row[0] else instrument_id

    def instrument(self, instrument_id: str) -> MarketInstrument:
        record = self.record(instrument_id)
        if record is None:
            raise MarketError("not_found", t("Market does not know instrument {instrument_id}", instrument_id=instrument_id))
        return MarketInstrument.from_wire(record)

    def codes(self, instrument_id: str) -> list[dict]:
        rows = self.db().execute("select code, name, start, end from codes where id=? order by start",
                                 (instrument_id,)).fetchall()
        return [{"code": code, "name": name, "from": str(start) if start > -FAR else None,
                 "until": None if end is None else str(end)} for code, name, start, end in rows]

    def codes_map(self, instrument_ids: list[str]) -> dict[str, list[dict]]:
        """Batch-load code history for many instrument IDs in 500-item SQLite queries."""
        unique = list(dict.fromkeys(iid for iid in instrument_ids if iid))
        if not unique:
            return {}
        db = self.db()
        out: dict[str, list[dict]] = {}
        for i in range(0, len(unique), 500):
            chunk = unique[i:i + 500]
            qs = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"select id, code, name, start, end from codes where id in ({qs}) order by id, start",
                chunk,
            ).fetchall()
            for iid, code, name, start, end in rows:
                out.setdefault(iid, []).append({
                    "code": code,
                    "name": name,
                    "from": str(start) if start > -FAR else None,
                    "until": None if end is None else str(end),
                })
        return out

    def external_ids(self, instrument_id: str) -> dict[str, str]:
        rows = self.db().execute("select source, key from source_keys where id=?", (instrument_id,)).fetchall()
        return {source: key for source, key in rows}

    def conflicts(self, instrument_id: str) -> list[dict]:
        rows = self.db().execute("select code, start, end, other, claimed_by, reason from conflicts where id=?",
                                 (instrument_id,)).fetchall()
        return [{"code": c, "from": None if s is None else str(s), "until": None if e is None else str(e),
                 "otherInstrumentId": o, "claimedBy": by, "reason": r} for c, s, e, o, by, r in rows][:50]

    def industry(self, instrument_id: str) -> str:
        target = self.survivor(instrument_id) or instrument_id
        row = self.db().execute("select industry from instrument_meta where id=?", (target,)).fetchone()
        return str(row[0]) if row and row[0] else ""

    def industries(self, instrument_ids: list[str] | None = None) -> dict[str, str]:
        db = self.db()
        if instrument_ids is None:
            rows = db.execute("select id, industry from instrument_meta where industry is not null and industry != ''").fetchall()
            return {iid: str(ind) for iid, ind in rows}
        out: dict[str, str] = {}
        for i in range(0, len(instrument_ids), 500):
            chunk = instrument_ids[i:i + 500]
            qs = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"select id, industry from instrument_meta where id in ({qs}) and industry is not null and industry != ''",
                chunk,
            ).fetchall()
            for iid, ind in rows:
                out[iid] = str(ind)
        return out

    def set_industries(self, mapping: dict[str, str]) -> int:
        pairs = [(iid, str(ind).strip()) for iid, ind in mapping.items() if iid and ind and str(ind).strip()]
        if not pairs:
            return 0
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                db.executemany(
                    "insert into instrument_meta(id, industry) values(?,?) "
                    "on conflict(id) do update set industry=excluded.industry",
                    pairs,
                )
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()
        return len(pairs)

    # ── writes ──────────────────────────────────────────────────────────────

    def _put(self, db, record: dict, *, kind: str, market: str, code: str) -> None:
        text = json.dumps(record)
        name = record.get("name")
        old = db.execute("select record, name from instruments where id=?", (record["instrumentId"],)).fetchone()
        if old is not None and old[0] == text:
            return  # unchanged (catalog refreshes rewrite nothing)
        db.execute(
            "insert into instruments(id, kind, market, code, name, asset_class, active, record, created) "
            "values(?,?,?,?,?,?,?,?,?) on conflict(id) do update set code=excluded.code, name=excluded.name, "
            "asset_class=excluded.asset_class, active=excluded.active, record=excluded.record",
            (record["instrumentId"], kind, market, code, name, record["assetClass"],
             0 if record.get("active") is False else 1, text, now_ns()))
        if old is not None and old[1] == name:
            return
        if old is not None and old[1]:
            # The name tables are not indexed by id: only an actual rename pays for the scan.
            db.execute("delete from names_prefix where id=?", (record["instrumentId"],))
            db.execute("delete from names_tri where id=?", (record["instrumentId"],))
        if name:
            db.execute("insert into names_prefix(id, name) values(?,?)", (record["instrumentId"], name))
            db.execute("insert into names_tri(id, name) values(?,?)", (record["instrumentId"], name))

    def find_code(self, market: str, code: str, at: int | None = None) -> str | None:
        at = now_ns() if at is None else at
        if market.lower().startswith("mt5:"):
            rows = self.db().execute(
                "select id from codes where market=? collate nocase and code=? collate nocase and start<=? "
                "and (end is null or end>?) order by start desc", (market, code, at, at)).fetchall()
        else:
            rows = self.db().execute(
                "select id from codes where market=? and code=? collate nocase and start<=? and (end is null or end>?) "
                "order by start desc", (market, code, at, at)).fetchall()
        return self.survivor(rows[0][0]) if rows else None

    def code_holders(self, market: str, code: str) -> list[tuple[int, int | None, str]]:
        """All holders and the half-open intervals for matching a file of dated prices."""
        db = self.db()
        if market.lower().startswith("mt5:"):
            rows = db.execute("select c.start, c.end, c.id, i.created from codes c join instruments i on c.id=i.id "
                              "where c.market=? collate nocase and c.code=? collate nocase order by c.start",
                              (market, code)).fetchall()
        else:
            rows = db.execute("select c.start, c.end, c.id, i.created from codes c join instruments i on c.id=i.id "
                              "where c.market=? and c.code=? collate nocase order by c.start", (market, code)).fetchall()
        if len(rows) == 1:
            start, end, id_, first_seen = rows[0]
            rec = self.record(id_)
            if end is None and not (rec and rec.get("listedFrom")) and len(self.codes(id_)) == 1 and (
                start == first_seen or (rec and rec.get("name") is None)
            ):
                # A current directory entry or user-imported listing without a fixed listing date accepts earlier history.
                return [(-FAR, None, self.survivor(id_))]
        return [(lo, hi, self.survivor(id_)) for lo, hi, id_, _ in rows]

    def find_code_between(self, market: str, code: str, start: int, end: int) -> str | None:
        """The listing that held ``code`` at some time in [start, end), the latest to take it up first."""
        rows = self.db().execute(
            "select id from codes where market=? and code=? collate nocase and start<? and (end is null or end>?) "
            "order by start desc", (market, code, end, start)).fetchall()
        return self.survivor(rows[0][0]) if rows else None

    def find_source_key(self, source: str, key: str) -> str | None:
        row = self.db().execute("select id from source_keys where source=? and key=?", (source, key)).fetchone()
        return self.survivor(row[0]) if row else None

    def upsert_listings(self, market: str, rows: list[dict], *, source: str, naming: str = "replace") -> list[str]:
        """Load listing candidates (a catalog page or search results) into the table in one transaction."""
        ids, now = [], now_ns()
        calendar = codes_module.MARKET_CALENDARS.get(market, "24_7")
        with self._write:
            db = self.db()
            periods: dict[str, list[list]] = {}
            for rowid, code, start, end, instrument_id in db.execute(
                    "select rowid, code, start, end, id from codes where market=?", (market,)):
                periods.setdefault(code.upper(), []).append([rowid, start, end, instrument_id])
            keys = {key: instrument_id for key, instrument_id in
                    db.execute("select key, id from source_keys where source=?", (source,))}
            identified = set(keys.values())
            merged = {i: m for i, m in db.execute("select id, merged_into from instruments where market=? and "
                                                  "merged_into is not null", (market,))}
            records = {i: r for i, r in db.execute("select id, record from instruments where market=?", (market,))}

            def survivor(instrument_id):
                while instrument_id in merged:
                    instrument_id = merged[instrument_id]
                return instrument_id

            def at(code, moment):
                matches = [p for p in periods.get(code.upper(), []) if p[1] <= moment and (p[2] is None or p[2] > moment)]
                return survivor(max(matches, key=lambda p: p[1])[3]) if matches else None

            puts, code_updates, code_inserts, key_inserts, meta_inserts = [], [], [], [], []
            names, renamed, alias_inserts = {}, [], []
            zh_dict: dict[str, str] | None = None
            for row in rows:
                code = row["code"]
                until = int(row["codeUntil"]) if row.get("codeUntil") else None
                start = int(row["codeFrom"]) if row.get("codeFrom") else None
                found = survivor(keys[row["sourceKey"]]) if row.get("sourceKey") in keys else None
                if found is None:
                    found = at(code, (until - 1) if until else now)
                    if found is None and start is not None:
                        found = at(code, start)
                    if row.get("sourceKey") and found in identified:
                        found = None  # this source already identifies that holder as another security
                instrument_id = found or new_listing_id()
                previous = json.loads(records[instrument_id]) if found and instrument_id in records else None
                if naming == "fill" and previous and previous.get("name"):
                    # A search answer (Yahoo's English name) does not replace the exchange list's name
                    # (the local listing name stays searchable); it only names a listing that has none.
                    row = {**row, "name": previous["name"]}
                other_current = (previous is not None and previous["symbol"] != code and
                                 at(previous["symbol"], now) == instrument_id)
                record = self._listing_record(instrument_id, market, calendar, row, previous, other_current)
                records[instrument_id] = json.dumps(record)
                puts.append((instrument_id, "listing", market, record["symbol"], record.get("name"), record["assetClass"],
                             0 if record.get("active") is False else 1, records[instrument_id], now))
                if record.get("name") and (previous is None or previous.get("name") != record["name"]):
                    # The FTS id is unindexed. A fresh directory has no old names to scan and delete.
                    if previous and previous.get("name") and instrument_id not in names:
                        renamed.append((instrument_id,))
                    names[instrument_id] = record["name"]
                if row.get("aliasKeys"):
                    if zh_dict is None:
                        zh_path = Path(__file__).resolve().parent.parent / "locales" / "zh-CN.json"
                        try:
                            zh_dict = json.loads(zh_path.read_text(encoding="utf-8")) if zh_path.is_file() else {}
                        except (OSError, ValueError):
                            zh_dict = {}
                    for akey in row.get("aliasKeys") or ():
                        tr_zh = zh_dict.get(akey)
                        if isinstance(tr_zh, str) and tr_zh and tr_zh != record.get("name"):
                            alias_inserts.append((instrument_id, tr_zh))
                existing = [p for p in periods.get(code.upper(), []) if p[3] == instrument_id]
                if existing:
                    period = existing[0]
                    new_start = min(period[1], start) if start is not None else period[1]
                    new_end = until if until is not None else (period[2] if period[2] is not None and period[2] <= now else None)
                    if (new_start, new_end) != (period[1], period[2]):
                        code_updates.append((new_start, new_end, row.get("name"), period[0]))
                        period[1], period[2] = new_start, new_end
                else:
                    value = [None, start if start is not None else now, until, instrument_id]
                    periods.setdefault(code.upper(), []).append(value)
                    code_inserts.append((market, code, value[1], until, instrument_id, row.get("name")))
                if row.get("sourceKey"):
                    keys[row["sourceKey"]] = instrument_id
                    identified.add(instrument_id)
                    key_inserts.append((source, row["sourceKey"], start or -FAR, instrument_id, until))
                for name, key in (row.get("externalIds") or {}).items():
                    key_inserts.append((name, key, -FAR, instrument_id, None))
                ind = str(row.get("industry") or row.get("sector") or "").strip()
                if ind and ind != "-":
                    meta_inserts.append((instrument_id, ind))
                ids.append(instrument_id)
            db.execute("begin")
            try:
                db.executemany(
                    "insert into instruments(id, kind, market, code, name, asset_class, active, record, created) "
                    "values(?,?,?,?,?,?,?,?,?) on conflict(id) do update set code=excluded.code, name=excluded.name, "
                    "asset_class=excluded.asset_class, active=excluded.active, record=excluded.record", puts)
                if meta_inserts:
                    db.executemany(
                        "insert into instrument_meta(id, industry) values(?,?) "
                        "on conflict(id) do update set industry=excluded.industry",
                        meta_inserts,
                    )
                db.executemany("delete from names_prefix where id=?", renamed)
                db.executemany("delete from names_tri where id=?", renamed)
                db.executemany("insert into names_prefix(id, name) values(?,?)", names.items())
                db.executemany("insert into names_tri(id, name) values(?,?)", names.items())
                if alias_inserts:
                    seen_aliases = set(names.items())
                    extra_aliases = [pair for pair in dict.fromkeys(alias_inserts) if pair not in seen_aliases]
                    if extra_aliases:
                        db.executemany("insert into names_prefix(id, name) values(?,?)", extra_aliases)
                        db.executemany("insert into names_tri(id, name) values(?,?)", extra_aliases)
                db.executemany("update codes set start=?, end=?, name=coalesce(?, name) where rowid=?", code_updates)
                db.executemany("insert into codes(market, code, start, end, id, name) values(?,?,?,?,?,?)", code_inserts)
                db.executemany("insert or ignore into source_keys(source, key, start, id, end) values(?,?,?,?,?)",
                               key_inserts)
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()
        return ids

    def _listing_record(self, instrument_id: str, market: str, calendar: str, row: dict, previous: dict | None,
                        other_current: bool) -> dict:
        asset = row.get("assetClass") or (previous or {}).get("assetClass") or "equity"
        active = row.get("delistedAt") is None and row.get("codeUntil") is None
        if not active and other_current:
            # A former code of a listing that still trades keeps the current code.
            active, current = True, previous["symbol"]
        else:
            current = row["code"]
        prev_listed = (previous or {}).get("listedFrom")
        new_listed = row.get("listedFrom")
        if prev_listed is not None and new_listed is not None:
            listed_from = str(min(int(prev_listed), int(new_listed)))
        else:
            listed_from = prev_listed if prev_listed is not None else new_listed
        record = {
            "instrumentId": instrument_id, "identityVersion": 2, "venueId": market, "symbol": current,
            "displaySymbol": row.get("displaySymbol") or current,
            "marketType": row.get("marketType") or (previous or {}).get("marketType") or "spot",
            "assetClass": asset, "base": row.get("base"), "quote": row.get("quote"),
            "settle": None, "contractOrientation": "none", "contractSize": row.get("contractSize"),
            "expiry": None, "strike": None,
            "optionSide": None, "underlyingSymbol": None, "retiredAt": None,
            "calendarId": row.get("calendarId") or (previous or {}).get("calendarId") or calendar,
            "adjustmentEligible": asset in ("equity", "fund") and market in ADJUSTMENT_MARKETS,
            "name": row.get("name") or (previous or {}).get("name"),
            "currency": row.get("currency") or (previous or {}).get("currency") or codes_module.MARKET_CURRENCIES.get(market),
            "securityType": row.get("securityType") or (previous or {}).get("securityType"),
            "mic": row.get("mic") or (previous or {}).get("mic"),
            "nativeId": row.get("nativeId") or (previous or {}).get("nativeId"),
            "listedFrom": listed_from,
            "delistedAt": None if active else row.get("delistedAt"), "active": active,
        }
        return {key: value for key, value in record.items() if value is not None or key in _REQUIRED_NULLS}

    def repair_mt5_crypto_calendars(self) -> int:
        """Upgrade existing v0.3.0 MT5 crypto listings from 24/5 ``mt5:<server>`` to ``24_7`` in place."""
        updated = 0
        with self._write:
            db = self.db()
            rows = db.execute(
                "select id, record from instruments where market like 'mt5:%' and asset_class='crypto'"
            ).fetchall()
            changes: list[tuple[str, str]] = []
            for instrument_id, raw in rows:
                record = json.loads(raw)
                if record.get("calendarId") != "24_7":
                    record["calendarId"] = "24_7"
                    changes.append((json.dumps(record), instrument_id))
            if changes:
                db.execute("begin")
                try:
                    db.executemany("update instruments set record=? where id=?", changes)
                    db.execute("commit")
                    updated = len(changes)
                except BaseException:
                    db.execute("rollback")
                    raise
        return updated

    def seed_builtin_precious_metals(self, store=None) -> list[str]:
        """Ensure built-in FX:XAUUSD and FX:XAGUSD exist, migrating legacy (FX, XAUUSD=X)/(FX, XAGUSD=X) in place.

        Preserves any legacy ``vi2_*`` instrumentId, updates its primary code to XAUUSD/XAGUSD with
        ``assetClass="precious_metal"`` and ``calendarId="FX_24_5"``, and keeps ``XAUUSD=X``/``XAGUSD=X``
        as an alias without deleting old cached yfinance series files (those clear on first dukascopy write).
        When ``store`` is given and a separate ``existing_id`` merges into ``legacy_id``, moves or removes
        ``existing_id``'s stored series so no orphan Parquet directory remains on disk.
        """
        import dataclasses

        from .network import translate_in
        from .sources.precious import PRECIOUS_LISTINGS

        ids: list[str] = []
        merges: list[tuple[str, str]] = []
        now = now_ns()
        zh_path = Path(__file__).resolve().parent.parent / "locales" / "zh-CN.json"
        zh_dict: dict[str, str] = {}
        try:
            zh_dict = json.loads(zh_path.read_text(encoding="utf-8")) if zh_path.is_file() else {}
        except (OSError, ValueError):
            zh_dict = {}
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                for item in PRECIOUS_LISTINGS:
                    code = item["code"]
                    legacy = item["legacyCode"]
                    existing_id = self.find_code("FX", code)
                    legacy_id = self.find_code("FX", legacy)
                    instrument_id = legacy_id or existing_id or new_listing_id()
                    previous = self.record(instrument_id) if (legacy_id or existing_id) else None
                    record = {
                        "instrumentId": instrument_id,
                        "identityVersion": 2,
                        "venueId": "FX",
                        "symbol": code,
                        "displaySymbol": code,
                        "marketType": "spot",
                        "assetClass": "precious_metal",
                        "base": item["base"],
                        "quote": item["quote"],
                        "settle": None,
                        "contractOrientation": "none",
                        "contractSize": None,
                        "expiry": None,
                        "strike": None,
                        "optionSide": None,
                        "underlyingSymbol": None,
                        "retiredAt": None,
                        "calendarId": item["calendarId"],
                        "adjustmentEligible": False,
                        "name": item["name"],
                        "currency": item["currency"],
                        "listedFrom": (previous or {}).get("listedFrom"),
                        "active": True,
                    }
                    record = {k: v for k, v in record.items() if v is not None or k in _REQUIRED_NULLS}
                    self._put(db, record, kind="listing", market="FX", code=code)
                    # Index localized search aliases (e.g. zh-CN Gold/Silver) while keeping canonical English record name.
                    aliases: list[str] = []
                    for akey in item.get("aliasKeys") or ():
                        tr_zh = zh_dict.get(akey) or translate_in("zh-CN", akey)
                        if isinstance(tr_zh, str) and tr_zh and tr_zh != item["name"] and tr_zh not in aliases:
                            aliases.append(tr_zh)
                    if aliases:
                        existing_names = {
                            r[0] for r in db.execute("select name from names_prefix where id=?", (instrument_id,)).fetchall()
                        }
                        for alias in aliases:
                            if alias not in existing_names:
                                db.execute("insert into names_prefix(id, name) values(?,?)", (instrument_id, alias))
                                db.execute("insert into names_tri(id, name) values(?,?)", (instrument_id, alias))
                    self._add_code(db, instrument_id, "FX", code, -FAR, None, item["name"], now)
                    self._add_code(db, instrument_id, "FX", legacy, -FAR, None, item["name"], now)
                    # If both a separate legacy_id and existing_id existed, redirect existing_id to legacy_id.
                    if legacy_id and existing_id and legacy_id != existing_id:
                        db.execute("update codes set id=? where id=?", (legacy_id, existing_id))
                        db.execute("update source_keys set id=? where id=?", (legacy_id, existing_id))
                        db.execute("update instruments set merged_into=? where id=?", (legacy_id, existing_id))
                        db.execute("update instruments set merged_into=? where merged_into=?", (legacy_id, existing_id))
                        db.execute("delete from names_prefix where id=?", (existing_id,))
                        db.execute("delete from names_tri where id=?", (existing_id,))
                        merges.append((existing_id, legacy_id))
                    ids.append(instrument_id)
                if merges:
                    self._bump_identity_revision(db, "FX")
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        if store is not None and merges:
            for old_id, survivor_id in merges:
                for key in list(store.keys(old_id, environment=None)):
                    target = dataclasses.replace(key, instrument_id=survivor_id)
                    theirs = store.pointer(key)
                    mine = store.pointer(target)
                    keep_theirs = (
                        mine is None
                        or not mine.get("parts")
                        or (theirs is not None and theirs.get("source") == "dukascopy" and mine.get("source") != "dukascopy")
                    )
                    if keep_theirs:
                        store.move(key, target)
                    else:
                        store.delete(key)
                old_dir = store.root / old_id
                if old_dir.is_dir() and not any(old_dir.iterdir()):
                    old_dir.rmdir()
        self._bump_revision()
        return ids

    def migrate_tw_listings(self, store=None) -> dict[str, int]:
        """Idempotently migrate v0.3.x Taiwan listings on startup:

        1. Normalize legacy Fugle index codes (``IX0001.TW`` -> ``^TWII``, ``IX0043.TWO`` -> ``^TPEX``)
           while preserving the legacy ``instrumentId`` in place (keeping legacy codes as aliases).
           If both legacy and canonical IDs exist separately, merge the canonical ID into the legacy
           survivor, moving stored series and actions documents without data loss.
        2. Flip persisted ``adjustmentEligible: False -> True`` for active/inactive TW equity/fund rows.
        """
        import dataclasses

        from .store import DocumentStore

        legacy_indices = (
            ("^TWII", "IX0001.TW", "TAIEX", "XTAI"),
            ("^TPEX", "IX0043.TWO", "TPEx Index", "ROCO"),
        )
        merges: list[tuple[str, str]] = []
        indices_migrated = 0
        adj_flipped = 0
        now = now_ns()

        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                for canonical_code, legacy_code, default_name, mic in legacy_indices:
                    legacy_id = self.find_code("TW", legacy_code)
                    canonical_id = self.find_code("TW", canonical_code)
                    if legacy_id is None:
                        continue
                    survivor_id = legacy_id
                    prev = self.record(survivor_id)
                    if prev is None:
                        continue
                    other = (
                        self.record(canonical_id)
                        if canonical_id is not None and canonical_id != survivor_id
                        else None
                    )
                    listed_candidates = [
                        int(rec["listedFrom"])
                        for rec in (prev, other)
                        if rec is not None and rec.get("listedFrom") is not None
                    ]
                    listed_from = str(min(listed_candidates)) if listed_candidates else None
                    code_rows = db.execute(
                        "select code from codes where id=? and market='TW'", (survivor_id,)
                    ).fetchall()
                    existing_codes = {str(r[0]).upper() for r in code_rows}
                    needs_update = (
                        prev.get("symbol") != canonical_code
                        or prev.get("displaySymbol") != canonical_code
                        or prev.get("mic") != mic
                        or prev.get("securityType") != "index"
                        or prev.get("assetClass") != "index"
                        or prev.get("calendarId") != "XTAI"
                        or prev.get("currency") != "TWD"
                        or prev.get("adjustmentEligible") is not False
                        or prev.get("listedFrom") != listed_from
                        or canonical_code.upper() not in existing_codes
                        or legacy_code.upper() not in existing_codes
                        or (canonical_id is not None and canonical_id != survivor_id)
                    )
                    if needs_update:
                        record = {
                            "instrumentId": survivor_id,
                            "identityVersion": 2,
                            "venueId": "TW",
                            "symbol": canonical_code,
                            "displaySymbol": canonical_code,
                            "marketType": "spot",
                            "assetClass": "index",
                            "base": None,
                            "quote": None,
                            "settle": None,
                            "contractOrientation": "none",
                            "contractSize": None,
                            "expiry": None,
                            "strike": None,
                            "optionSide": None,
                            "underlyingSymbol": None,
                            "retiredAt": None,
                            "calendarId": "XTAI",
                            "adjustmentEligible": False,
                            "name": prev.get("name") or (other or {}).get("name") or default_name,
                            "currency": "TWD",
                            "securityType": "index",
                            "mic": mic,
                            "listedFrom": listed_from,
                            "active": True,
                        }
                        record = {k: v for k, v in record.items() if v is not None or k in _REQUIRED_NULLS}
                        self._put(db, record, kind="listing", market="TW", code=canonical_code)
                        self._add_code(db, survivor_id, "TW", canonical_code, -FAR, None, record.get("name"), now)
                        self._add_code(db, survivor_id, "TW", legacy_code, -FAR, None, record.get("name"), now)
                        if canonical_id is not None and canonical_id != survivor_id:
                            extra_codes = db.execute(
                                "select market, code, start, end, name from codes where id=?", (canonical_id,)
                            ).fetchall()
                            for c_mkt, c_code, c_start, c_end, c_name in extra_codes:
                                self._add_code(db, survivor_id, c_mkt, c_code, c_start, c_end, c_name, now)
                            db.execute("delete from codes where id=?", (canonical_id,))
                            db.execute("update source_keys set id=? where id=?", (survivor_id, canonical_id))
                            db.execute("update instruments set merged_into=? where id=?", (survivor_id, canonical_id))
                            db.execute(
                                "update instruments set merged_into=? where merged_into=?", (survivor_id, canonical_id)
                            )
                            db.execute("delete from names_prefix where id=?", (canonical_id,))
                            db.execute("delete from names_tri where id=?", (canonical_id,))
                            db.execute("delete from instrument_meta where id=?", (canonical_id,))
                            merges.append((canonical_id, survivor_id))
                        indices_migrated += 1

                rows = db.execute(
                    "select id, record from instruments where market='TW' and asset_class in ('equity','fund') "
                    "and merged_into is null"
                ).fetchall()
                adj_updates: list[tuple[str, str]] = []
                for iid, raw in rows:
                    rec = json.loads(raw)
                    if rec.get("adjustmentEligible") is not True:
                        rec["adjustmentEligible"] = True
                        adj_updates.append((json.dumps(rec), iid))
                if adj_updates:
                    db.executemany("update instruments set record=? where id=?", adj_updates)
                    adj_flipped = len(adj_updates)

                if indices_migrated or merges:
                    self._bump_identity_revision(db, "TW")
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise

        if store is not None and merges:
            actions_docs = DocumentStore(store.root.parent, "actions")
            for old_id, survivor_id in merges:
                for key in list(store.keys(old_id, environment=None)):
                    target = dataclasses.replace(key, instrument_id=survivor_id)
                    theirs = store.pointer(key)
                    mine = store.pointer(target)
                    keep_theirs = (
                        mine is None
                        or not mine.get("parts")
                        or (theirs is not None and (theirs.get("rows") or 0) > (mine.get("rows") or 0))
                    )
                    if keep_theirs:
                        store.move(key, target)
                    else:
                        store.delete(key)
                old_dir = store.root / old_id
                if old_dir.is_dir() and not any(old_dir.iterdir()):
                    old_dir.rmdir()
                theirs_act = actions_docs.read_uncached(old_id)
                if theirs_act is not None:
                    mine_act = actions_docs.read_uncached(survivor_id)
                    if mine_act is None or len(theirs_act.get("rows", [])) > len(mine_act.get("rows", [])):
                        actions_docs.write(survivor_id, theirs_act)
                    actions_docs.delete(old_id)

        if indices_migrated or merges or adj_flipped:
            self._bump_revision()
        return {"indices": indices_migrated, "merged": len(merges), "adjustmentFlipped": adj_flipped}

    def seed_builtin_benchmarks(self) -> list[str]:
        """Idempotently ensure core global/regional benchmark indices, rates, FX and WTI exist out of the box.

        Never overwrites an existing instrument record for ``(market, code)``.
        """
        ids: list[str] = []
        inserted = False
        now = now_ns()
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                for item in BUILTIN_BENCHMARKS:
                    market = item["market"]
                    code = item["code"]
                    existing_id = self.find_code(market, code)
                    if existing_id is not None:
                        ids.append(existing_id)
                        continue
                    instrument_id = new_listing_id()
                    asset = item["assetClass"]
                    record = {
                        "instrumentId": instrument_id,
                        "identityVersion": 2,
                        "venueId": market,
                        "symbol": code,
                        "displaySymbol": code,
                        "marketType": "spot",
                        "assetClass": asset,
                        "base": None,
                        "quote": None,
                        "settle": None,
                        "contractOrientation": "none",
                        "contractSize": None,
                        "expiry": None,
                        "strike": None,
                        "optionSide": None,
                        "underlyingSymbol": None,
                        "retiredAt": None,
                        "calendarId": item["calendarId"],
                        "adjustmentEligible": False,
                        "name": item["name"],
                        "currency": item["currency"],
                        "securityType": "index" if asset == "index" else None,
                        "mic": item.get("mic"),
                        "active": True,
                    }
                    record = {k: v for k, v in record.items() if v is not None or k in _REQUIRED_NULLS}
                    self._put(db, record, kind="listing", market=market, code=code)
                    self._add_code(db, instrument_id, market, code, -FAR, None, item["name"], now)
                    ids.append(instrument_id)
                    inserted = True
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        if inserted:
            self._bump_revision()
        return ids

    def _add_code(self, db, instrument_id: str, market: str, code: str, start: int | None, until: int | None,
                  name: str | None, now: int) -> None:
        rows = db.execute("select rowid, start, end from codes where id=? and market=? and code=? collate nocase",
                          (instrument_id, market, code)).fetchall()
        if rows:
            rowid, old_start, old_end = rows[0]
            new_start = min(old_start, start) if start is not None else old_start
            new_end = until if until is not None else (old_end if old_end is not None and old_end <= now else None)
            db.execute("update codes set start=?, end=?, name=coalesce(?, name) where rowid=?",
                       (new_start, new_end, name, rowid))
            return
        db.execute("insert into codes(market, code, start, end, id, name) values(?,?,?,?,?,?)",
                   (market, code, start if start is not None else now, until, instrument_id, name))

    def upsert_contracts(self, venue: str, records: list[dict]) -> list[str]:
        """Venue contracts (crypto): id from the contract fields; code = venue symbol."""
        ids = []
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                for raw in records:
                    instrument = MarketInstrument.from_wire({**raw, "identityVersion": 1, "instrumentId": None})
                    record = instrument.wire_dict()
                    self._put(db, record, kind="contract", market=venue, code=record["symbol"])
                    exists = db.execute("select 1 from codes where id=?", (record["instrumentId"],)).fetchone()
                    if not exists:
                        # retiredAt is the day of the contract's last real trade: its code holds through that day.
                        until = int(record["retiredAt"]) + DAY_NS if record.get("retiredAt") else None
                        db.execute("insert into codes(market, code, start, end, id, name) values(?,?,?,?,?,?)",
                                   (venue, record["symbol"], -FAR, until, record["instrumentId"], record.get("name")))
                    ids.append(record["instrumentId"])
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()
        return ids

    def segments(self, venue: str, family: str, native: str) -> dict | None:
        """Where a reused exchange code changed hands (frozen once found; see sources/binance_files.py)."""
        row = self.db().execute("select value from segments where venue=? and family=? and native=?",
                                (venue, family, native)).fetchone()
        return json.loads(row[0]) if row else None

    def save_segments(self, venue: str, family: str, native: str, value: dict, current_id: str | None,
                      retired: list[dict]) -> None:
        """Freeze the segments: retired contracts get their own ids; the current code starts at the last cut."""
        with self._write:
            db = self.db()
            db.execute("insert or replace into segments(venue, family, native, value) values(?,?,?,?)",
                       (venue, family, native, json.dumps(value)))
        if retired:
            self.upsert_contracts(venue, retired)
        cuts = value.get("cuts")
        if current_id and cuts:
            with self._write:
                db = self.db()
                db.execute("begin")
                try:
                    db.execute("update codes set start=? where id=? and end is null",
                               (int(cuts[-1]["cut"]), current_id))
                    self._bump_identity_revision(db, venue)
                    db.execute("commit")
                except BaseException:
                    db.execute("rollback")
                    raise
            self._bump_revision()
        elif retired or cuts:
            with self._write:
                db = self.db()
                db.execute("begin")
                try:
                    self._bump_identity_revision(db, venue)
                    db.execute("commit")
                except BaseException:
                    db.execute("rollback")
                    raise
            self._bump_revision()

    def segments_of(self, venue: str, family: str) -> dict[str, dict]:
        rows = self.db().execute("select native, value from segments where venue=? and family=?",
                                 (venue, family)).fetchall()
        return {native: json.loads(value) for native, value in rows}

    def save_code_change(self, market: str, old: str, value: dict) -> None:
        """A checked A-share code change (or a delisted code checked and found to be none)."""
        with self._write:
            self.db().execute("insert or replace into segments(venue, family, native, value) values(?,?,?,?)",
                              (market, "code_change", old, json.dumps(value)))

    def apply_rename(self, market: str, old: str, new: str, at: int, source: str) -> dict:
        """A source says the listing trading as ``new`` from ``at`` traded as ``old`` before (FB → META).

        The listing that holds ``new`` now gets ``old`` until ``at`` and ``new`` from ``at``. A separate
        inactive listing whose ``old`` period ends at the rename is the same company and is merged into it
        (returned as ``merged``); a listing still trading as ``old`` before ``at`` contradicts the source:
        the rename is recorded as a conflict and not applied. Apply renames newest first so a later
        rename's old code is in place when an earlier one names it as new.
        """
        key = f"{source}:{old}>{new}@{at}"
        with self._write:
            db = self.db()
            if db.execute("select 1 from segments where venue=? and family='rename' and native=?",
                          (market, key)).fetchone():
                return {"state": "known"}
            rows = db.execute("select rowid, id, start, end from codes where market=? and code=? collate nocase",
                              (market, new)).fetchall()
            holders = [r for r in rows if r[3] is None or r[3] > at]
            if not holders:
                return {"state": "unknown"}
            rowid, instrument_id, start, end = max(holders, key=lambda r: r[2])
            instrument_id = self.survivor(instrument_id) or instrument_id
            others = [r for r in rows if r[0] != rowid and (r[3] is None or r[3] > at) and r[2] < (end or FAR)
                      and r[2] < at]
            if others:
                self.add_conflict(instrument_id, new, at, end, others[0][1], source,
                                  f"{source}: {old} became {new} on this date, but another listing used {new} then")
                return {"state": "conflict"}
            # The listing's history before the rename (a source's bars under the new code) belongs to the old code.
            old_start = start if -FAR < start < at else -FAR
            used = db.execute("select rowid, id, start, end from codes where market=? and code=? collate nocase "
                              "and start < ?", (market, old, at)).fetchall()
            merged = None
            to_delete: list[int] = []
            for other_rowid, other_id, other_start, other_end in used:
                other_id = self.survivor(other_id) or other_id
                if other_id == instrument_id:
                    old_start = other_start if old_start == -FAR else min(old_start, other_start)
                    to_delete.append(other_rowid)
                    continue
                if other_end is not None and other_end <= at - 30 * DAY_NS:
                    old_start = max(old_start, other_end)  # an earlier holder of the code: ours starts after it
                    continue
                record = self.record(other_id)
                if other_end is not None and abs(other_end - at) <= 7 * DAY_NS and record and \
                        record.get("active") is False:
                    merged = other_id  # the same company, known separately under its old code
                    old_start = other_start if old_start == -FAR else min(old_start, other_start)
                    to_delete.append(other_rowid)
                    continue
                self.add_conflict(instrument_id, old, None, at, other_id, source,
                                  f"{source}: {new} traded as {old} until this date, but another listing used {old}")
                return {"state": "conflict"}
            db.execute("begin")
            try:
                db.execute("update codes set start=? where rowid=?", (at, rowid))
                for del_rowid in to_delete:
                    db.execute("delete from codes where rowid=?", (del_rowid,))
                name = db.execute("select name from codes where rowid=?", (rowid,)).fetchone()[0]
                db.execute("insert into codes(market, code, start, end, id, name) values(?,?,?,?,?,?)",
                           (market, old, old_start, at, instrument_id, name))
                db.execute("insert or replace into segments(venue, family, native, value) values(?,?,?,?)",
                           (market, "rename", key, json.dumps({"instrumentId": instrument_id, "merged": merged})))
                self._bump_identity_revision(db, market)
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()
        return {"state": "applied", "instrumentId": instrument_id, "merged": merged}

    def adopt(self, record: dict) -> None:
        """Take another machine's listing record with its id."""
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                self._put(db, record, kind="listing", market=record["venueId"], code=record["symbol"])
                start = int(record["listedFrom"]) if record.get("listedFrom") else now_ns()
                self._add_code(db, record["instrumentId"], record["venueId"], record["symbol"], start,
                               int(record["delistedAt"]) if record.get("delistedAt") else None, record.get("name"), now_ns())
                self._bump_identity_revision(db, record["venueId"])
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()

    def alias(self, alias_id: str, survivor_id: str, record: dict) -> None:
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                self._put(db, {**record, "instrumentId": alias_id}, kind="listing", market=record["venueId"],
                          code=record["symbol"])
                db.execute("update instruments set merged_into=? where id=?", (survivor_id, alias_id))
                self._bump_identity_revision(db, record["venueId"])
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()

    def observe_first_bar(
        self,
        instrument_id: str,
        first_time: int,
        *,
        listed_from: int | None = None,
    ) -> bool:
        """A source returned a bar at ``first_time``: listedFrom and the first code period
        start no later than it. When the source also supplies an authoritative ``listed_from``
        (e.g. Yahoo ``meta.firstTradeDate``), use ``min(first_time, listed_from)`` (clamped
        >= 0) for ``listedFrom`` while keeping ``codes.start`` anchored to observed bars.
        Returns True when anything moved."""
        record = self.record(instrument_id)
        if record is None or record["identityVersion"] != 2:
            return False
        listed_target = max(0, min(first_time, int(listed_from))) if listed_from is not None else first_time
        changed = False
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                if record.get("listedFrom") is None or int(record["listedFrom"]) > listed_target:
                    record["listedFrom"] = str(listed_target)
                    self._put(db, record, kind="listing", market=record["venueId"], code=record["symbol"])
                    changed = True
                row = db.execute("select rowid, start from codes where id=? order by start limit 1",
                                 (instrument_id,)).fetchone()
                if row and row[1] > first_time:
                    db.execute("update codes set start=? where rowid=?", (first_time, row[0]))
                    changed = True
                if changed:
                    self._bump_identity_revision(db, record["venueId"])
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        if changed:
            self._bump_revision()
        return changed

    def set_code_periods(self, instrument_id: str, market: str, periods: list[tuple[str, int, int | None]]) -> None:
        """Replace the code history of an instrument (A-share code change, rename evidence)."""
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                db.execute("delete from codes where id=?", (instrument_id,))
                for code, start, end in periods:
                    db.execute("insert into codes(market, code, start, end, id) values(?,?,?,?,?)",
                               (market, code, start, end, instrument_id))
                current = next((code for code, _s, end in periods if end is None), None)
                record = self.record(instrument_id)
                if current and record:
                    record["symbol"] = record["displaySymbol"] = current
                    record["active"] = True
                    record.pop("delistedAt", None)
                    self._put(db, record, kind="listing", market=market, code=current)
                self._bump_identity_revision(db, market)
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()

    def merge(self, survivor_id: str, merged_id: str) -> None:
        """``merged_id`` was the same listing all along: its codes and keys move to the survivor."""
        if survivor_id == merged_id:
            return
        with self._write:
            db = self.db()
            db.execute("begin")
            try:
                db.execute("update codes set id=? where id=?", (survivor_id, merged_id))
                db.execute("update source_keys set id=? where id=?", (survivor_id, merged_id))
                db.execute("update instruments set merged_into=? where id=?", (survivor_id, merged_id))
                db.execute("update instruments set merged_into=? where merged_into=?", (survivor_id, merged_id))
                db.execute("delete from names_prefix where id=?", (merged_id,))
                db.execute("delete from names_tri where id=?", (merged_id,))
                merged_meta = db.execute("select industry from instrument_meta where id=?", (merged_id,)).fetchone()
                if merged_meta and merged_meta[0]:
                    db.execute(
                        "insert or ignore into instrument_meta(id, industry) values(?,?)",
                        (survivor_id, merged_meta[0]),
                    )
                db.execute("delete from instrument_meta where id=?", (merged_id,))
                merged = json.loads(db.execute("select record from instruments where id=?", (merged_id,)).fetchone()[0])
                survivor = self.record(survivor_id)
                if merged.get("listedFrom") and (not survivor.get("listedFrom")
                                                 or int(merged["listedFrom"]) < int(survivor["listedFrom"])):
                    survivor["listedFrom"] = merged["listedFrom"]
                    self._put(db, survivor, kind="listing", market=survivor["venueId"], code=survivor["symbol"])
                for market in sorted({m for m in (survivor.get("venueId") if survivor else None, merged.get("venueId")) if m}):
                    self._bump_identity_revision(db, market)
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise
        self._bump_revision()

    def add_conflict(self, instrument_id: str, code: str, start: int | None, end: int | None, other: str,
                     claimed_by: str, reason: str) -> None:
        with self._write:
            self.db().execute("insert into conflicts values(?,?,?,?,?,?,?)",
                              (instrument_id, code, start, end, other, claimed_by, reason[:300]))

    # ── catalogs ────────────────────────────────────────────────────────────

    def catalog_state(self, venue: str, family: str, state: str, problem: dict | None = None,
                      revision: str | None = None) -> None:
        with self._write:
            self.db().execute(
                "insert into catalogs values(?,?,?,?,?,?) on conflict(venue, family) do update set state=excluded.state, "
                "problem=excluded.problem, loaded_at=coalesce(excluded.loaded_at, loaded_at), "
                "revision=coalesce(excluded.revision, revision)",
                (venue, family, state, json.dumps(problem) if problem else None,
                 now_ns() if state == "ready" else None, revision))

    def clear_catalog_state(self, venue: str, family: str) -> None:
        with self._write:
            self.db().execute("delete from catalogs where venue=? and family=?", (venue, family))

    def catalogs(self) -> list[dict]:
        rows = self.db().execute("select venue, family, state, problem, loaded_at, revision from catalogs").fetchall()
        return [{"venue": v, "family": f, "state": s, "problem": json.loads(p) if p else None, "loadedAt": at,
                 "revision": r} for v, f, s, p, at, r in rows]

    def catalog_page(self, market: str, *, kinds: tuple[str, ...], asset_classes: list[str] | None,
                     market_types: list[str] | None, include_inactive: bool, after: str | None, limit: int
                     ) -> list[dict]:
        clauses, params = ["market=?", "merged_into is null"], [market]
        clauses.append(f"kind in ({','.join('?' * len(kinds))})")
        params += list(kinds)
        if not include_inactive:
            clauses.append("active=1")
        if asset_classes:
            clauses.append(f"asset_class in ({','.join('?' * len(asset_classes))})")
            params += asset_classes
        if after:
            clauses.append("id>?")
            params.append(after)
        rows = self.db().execute(f"select record from instruments where {' and '.join(clauses)} order by id limit ?",
                                 (*params, limit * 4 if market_types else limit)).fetchall()
        records = [presented(json.loads(row[0])) for row in rows]
        if market_types:
            records = [r for r in records if r["marketType"] in market_types][:limit]
        return records

    # ── search ──────────────────────────────────────────────────────────────

    def search(self, query: str, *, markets=None, venues=None, asset_classes=None, market_types=None,
               include_inactive=False, limit=50, offset=0, discovered=()) -> list[dict]:
        """Code (current and former) > contracts on that base > code prefix > name word prefix > name substring.

        Contracts of one base: spot and perpetuals, then futures, then options; USDT, USD, USDC before other
        quotes; larger venues first, each with its spot then its perpetual. Typing BTC shows BTC/USDT and
        BTC/USDT:USDT on Binance before BTC/AED.
        """
        text = query.strip()
        if not text:
            return []
        db = self.db()
        found: dict[str, tuple] = {}
        browse_markets: list[str] | None = None
        if ":" in text:
            prefix, _, rest = text.partition(":")
            if rest and prefix.upper() in codes_module.MARKET_CALENDARS:
                prefix_market = prefix.upper()
                if markets and prefix_market.lower() not in {m.lower() for m in markets}:
                    return []
                markets = [prefix_market]
                text = rest.strip()
                if not text:
                    return []
            elif prefix.lower() == "mt5":
                mt5_markets = [
                    r[0]
                    for r in db.execute(
                        "select distinct market from instruments where market like 'mt5:%' and merged_into is null"
                    ).fetchall()
                ]
                if not mt5_markets:
                    return []
                rest_clean = rest.strip()
                if ":" in rest_clean:
                    broker, _, sym_part = rest_clean.partition(":")
                    broker_market = f"mt5:{broker.strip()}"
                    matched_mt5 = [m for m in mt5_markets if m.lower() == broker_market.lower()]
                    if not matched_mt5:
                        return []
                    target_markets = matched_mt5
                    text = sym_part.strip()
                else:
                    target_markets = mt5_markets
                    text = rest_clean
                if markets:
                    allowed = {m.lower() for m in markets}
                    target_markets = [m for m in target_markets if m.lower() in allowed]
                    if not target_markets:
                        return []
                markets = target_markets
                if not text:
                    browse_markets = target_markets
        if browse_markets is not None:
            placeholders = ",".join("?" for _ in browse_markets)
            rows = db.execute(
                f"select id, code from instruments where market in ({placeholders}) "
                "and merged_into is null order by code limit 200",
                tuple(browse_markets),
            ).fetchall()
            for instrument_id, sym in rows:
                found[instrument_id] = (0, len(sym or ""), "code", None, None)
        if browse_markets is None:
            upper = text.upper()
            variants = {upper}
            crypto = upper.replace("-", "/")
            variants.add(crypto)
            allowed_markets = {m.upper() for m in markets} if markets else None
            tw_allowed = (
                not venues
                and (allowed_markets is None or "TW" in allowed_markets)
                and (not asset_classes or bool(set(asset_classes) & {"equity", "fund", "index"}))
            )
            try:
                typed = codes_module.parse_typed(text)
            except MarketError:
                typed = (None, upper)
            if typed[0] is not None and (allowed_markets is None or typed[0].upper() in allowed_markets):
                variants.add(typed[1].upper())  # 600519 → 600519.SH, 700.HK → 00700.HK
            # Expand bare codes to .TW/.TWO only when TW is allowed (never on US/CN/HK/crypto-scoped searches).
            if tw_allowed and "." not in upper and re.fullmatch(r"[A-Z0-9]{4,8}", upper):
                if typed[0] in (None, "TW") or (typed[0] == "CN" and upper.isdigit()):
                    variants.update(code.upper() for code in codes_module.market_codes("TW", upper))
            variants |= typed_codes(text)  # what the chart shows: BTCUSDT, BTCUSDT.P, BTCUSDTZ2026
            market_placeholders = ",".join("?" for _ in markets) if markets else ""
            market_params = tuple(m.lower() for m in markets) if markets else ()
            code_market_clause = f" and lower(market) in ({market_placeholders})" if market_placeholders else ""
            for variant in variants:
                # Shortest codes first: a base's pairs (BTC/USDT) before its thousands of dated options.
                rows = db.execute(
                    "select id, code, start, end, market from codes where code>=? collate nocase and code<? collate nocase"
                    f"{code_market_clause} order by length(code), code limit 200",
                    (variant, variant + "\U0010ffff", *market_params),
                ).fetchall()
                for instrument_id, code, _start, end, _market in rows:
                    exact = code.upper() == variant
                    rank = 0 if exact else 1
                    former = end is not None and end <= now_ns()
                    key = self.survivor(instrument_id) or instrument_id
                    entry = (rank, len(code), "former_code" if former else "code", code if former else None,
                             end if former else None)
                    if key not in found or entry[:2] < found[key][:2]:
                        found[key] = entry
            # Domestic directories write the CSI 300 and CSI 500 names without a space before the number.
            compact = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[0-9])", "", text)
            # An exact name must still be found when hundreds of ETFs contain the same words and FTS caps its hits.
            for (instrument_id,) in db.execute(
                "select id from instruments where name collate nocase in (?,?) and merged_into is null"
                f"{code_market_clause}",
                (text, compact, *market_params),
            ):
                found.setdefault(instrument_id, (1.5, 0, "name", None, None))
            phrases = ['"' + term.replace('"', '""') + '"' for term in dict.fromkeys((text, compact))]
            try:
                prefixes = " OR ".join(phrase + "*" for phrase in phrases)
                if market_placeholders:
                    rows = db.execute(
                        "select names_prefix.id from names_prefix join instruments on instruments.id = names_prefix.id "
                        f"where names_prefix match ? and instruments.merged_into is null "
                        f"and lower(instruments.market) in ({market_placeholders}) limit 200",
                        (prefixes, *market_params),
                    ).fetchall()
                else:
                    rows = db.execute("select id from names_prefix where names_prefix match ? limit 200", (prefixes,)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for (instrument_id,) in rows:
                found.setdefault(instrument_id, (2, 0, "name", None, None))
            # A source can recognize a translated name that is absent from the local name index.
            for position, instrument_id in enumerate(discovered):
                current = self.survivor(instrument_id) or instrument_id
                found.setdefault(current, (2.5, position, "name", None, None))
            if len(text) >= 3:
                if market_placeholders:
                    rows = db.execute(
                        "select names_tri.id from names_tri join instruments on instruments.id = names_tri.id "
                        f"where names_tri match ? and instruments.merged_into is null "
                        f"and lower(instruments.market) in ({market_placeholders}) limit 200",
                        (" OR ".join(phrases), *market_params),
                    ).fetchall()
                else:
                    rows = db.execute("select id from names_tri where names_tri match ? limit 200", (" OR ".join(phrases),)).fetchall()
            else:
                rows = db.execute(
                    f"select id from instruments where name like ? and merged_into is null{code_market_clause} limit 200",
                    (f"%{text}%", *market_params),
                ).fetchall()
                if market_placeholders:
                    rows.extend(db.execute(
                        "select names_prefix.id from names_prefix join instruments on instruments.id = names_prefix.id "
                        f"where names_prefix.name like ? and instruments.merged_into is null "
                        f"and lower(instruments.market) in ({market_placeholders}) limit 200",
                        (f"%{text}%", *market_params),
                    ).fetchall())
                else:
                    rows.extend(db.execute("select id from names_prefix where name like ? limit 200",
                                           (f"%{text}%",)).fetchall())
            for (instrument_id,) in rows:
                found.setdefault(instrument_id, (3, 0, "name", None, None))
        results = []
        fx_allows_precious = bool(asset_classes) and "fx" in asset_classes and "precious_metal" not in asset_classes
        for instrument_id, (rank, size, matched, former, until) in found.items():
            record = self.record(instrument_id)
            if record is None:
                continue
            if markets and (record["identityVersion"] != 2 or record["venueId"].lower() not in {m.lower() for m in markets}):
                continue
            if venues and (record["identityVersion"] != 1 or record["venueId"] not in venues):
                continue
            if asset_classes and record["assetClass"] not in asset_classes:
                if not (fx_allows_precious and record["assetClass"] == "precious_metal"):
                    continue
            if market_types and record["marketType"] not in market_types:
                continue
            inactive = record.get("active") is False or record.get("retiredAt") is not None
            if inactive and not include_inactive:
                continue
            if record["identityVersion"] == 1:
                if matched == "code":
                    matched = "contract"
                product = _PRODUCTS.get(record["marketType"], len(_PRODUCTS))
                order: tuple[int, int, int, int, int, str] = (
                    1,
                    1 + max(product, 1) - 1,
                    _QUOTES.get(record.get("quote"), len(_QUOTES)),
                    _VENUES.get(record["venueId"], len(_VENUES)),
                    product,
                    record["venueId"],
                )
                if rank == 1 and (record.get("base") or "").upper() in variants:
                    rank = 0.5
            else:
                # Primary exchange listings (US/HK/CN/FX) rank ahead of preferred/derivative shares and broker MT5 CFDs;
                # public FX precious metals rank ahead of broker MT5 listings with the same code.
                venue_id = record["venueId"]
                is_mt5 = venue_id.lower().startswith("mt5:")
                is_pref = _is_preferred_or_derivative(record)
                if venue_id == "FX" and record["assetClass"] == "precious_metal":
                    tier, sub, mkt_rank = 0, 0, 0
                elif is_mt5:
                    tier, sub, mkt_rank = 2, is_pref, 0
                else:
                    tier = 1
                    sub = is_pref
                    mkt_rank = _PRIMARY_MARKETS.get(venue_id, len(_PRIMARY_MARKETS))
                order = (tier, sub, mkt_rank, 0, 0, venue_id)
            results.append(((float(rank), order, int(size), str(record["symbol"])), {
                "instrument": record, "matched": matched,
                "formerCode": {"code": former, "until": str(until)} if former else None, "rank": rank}))
        results.sort(key=lambda item: item[0])
        return [item for _key, item in results[offset:offset + limit]]


_PRODUCTS = {"spot": 0, "swap": 1, "future": 2, "option": 3}
_QUOTES = {"USDT": 0, "USD": 1, "USDC": 2}
_PRIMARY_MARKETS = {"US": 0, "HK": 1, "CN": 2, "TW": 3, "FX": 4, "COIN": 5}
_SECONDARY_SEC_TYPES = frozenset({"preferred", "preferred_stock", "warrant", "right", "unit"})


def _is_preferred_or_derivative(record: dict) -> int:
    sec_type = str(record.get("securityType") or "").lower()
    if sec_type in _SECONDARY_SEC_TYPES:
        return 1
    sym = str(record.get("symbol") or "").upper()
    if "$" in sym or "-P" in sym or sym.endswith((".U", ".W", ".R")):
        return 1
    return 0
# Larger venues first, roughly by spot volume.
_VENUES = {venue: index for index, venue in enumerate((
    "binance", "okx", "bybit", "coinbase", "bitget", "gate", "kucoin", "htx", "mexc", "kraken", "cryptocom",
    "bitfinex", "hyperliquid", "deribit"))}

_REQUIRED_NULLS = {"base", "quote", "settle", "contractSize", "expiry", "strike", "optionSide", "underlyingSymbol",
                   "retiredAt"}

BUILTIN_BENCHMARKS: tuple[dict[str, str], ...] = (
    # US indices, volatility, Treasury yields, global Yahoo indices, and WTI crude
    {"market": "US", "code": "^GSPC", "name": "S&P 500", "assetClass": "index", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^NDX", "name": "Nasdaq 100", "assetClass": "index", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^IXIC", "name": "Nasdaq Composite", "assetClass": "index", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^DJI", "name": "Dow Jones Industrial Average", "assetClass": "index", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^RUT", "name": "Russell 2000", "assetClass": "index", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^VIX", "name": "CBOE Volatility Index", "assetClass": "index", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^TNX", "name": "US 10Y Treasury Yield", "assetClass": "rate", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^TYX", "name": "US 30Y Treasury Yield", "assetClass": "rate", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^IRX", "name": "13-Week Treasury Bill", "assetClass": "rate", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^FVX", "name": "US 5Y Treasury Yield", "assetClass": "rate", "calendarId": "XNYS", "currency": "USD"},
    {"market": "US", "code": "^N225", "name": "Nikkei 225", "assetClass": "index", "calendarId": "24_7", "currency": "JPY"},
    {"market": "US", "code": "^GDAXI", "name": "DAX", "assetClass": "index", "calendarId": "24_7", "currency": "EUR"},
    {"market": "US", "code": "^FTSE", "name": "FTSE 100", "assetClass": "index", "calendarId": "24_7", "currency": "GBP"},
    {"market": "US", "code": "^STOXX50E", "name": "EURO STOXX 50", "assetClass": "index", "calendarId": "24_7", "currency": "EUR"},
    {"market": "US", "code": "CL=F", "name": "WTI Crude Oil", "assetClass": "commodity", "calendarId": "24_7", "currency": "USD"},
    # Hong Kong indices
    {"market": "HK", "code": "^HSI", "name": "Hang Seng Index", "assetClass": "index", "calendarId": "XHKG", "currency": "HKD"},
    {"market": "HK", "code": "^HSTECH", "name": "Hang Seng Tech Index", "assetClass": "index", "calendarId": "XHKG", "currency": "HKD"},
    {"market": "HK", "code": "^HSCE", "name": "Hang Seng China Enterprises", "assetClass": "index", "calendarId": "XHKG", "currency": "HKD"},
    # FX & Dollar Index
    {"market": "FX", "code": "DX-Y.NYB", "name": "US Dollar Index", "assetClass": "index", "calendarId": "24_7", "currency": "USD"},
    {"market": "FX", "code": "EURUSD=X", "name": "EUR/USD", "assetClass": "fx", "calendarId": "24_7", "currency": "USD"},
    {"market": "FX", "code": "JPY=X", "name": "USD/JPY", "assetClass": "fx", "calendarId": "24_7", "currency": "USD"},
    {"market": "FX", "code": "GBPUSD=X", "name": "GBP/USD", "assetClass": "fx", "calendarId": "24_7", "currency": "USD"},
    {"market": "FX", "code": "CNY=X", "name": "USD/CNY", "assetClass": "fx", "calendarId": "24_7", "currency": "USD"},
    # China A-share benchmarks
    {"market": "CN", "code": "000001.SH", "name": "SSE Composite", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    {"market": "CN", "code": "399001.SZ", "name": "SZSE Component", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    {"market": "CN", "code": "399006.SZ", "name": "ChiNext Index", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    {"market": "CN", "code": "000300.SH", "name": "CSI 300", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    {"market": "CN", "code": "000905.SH", "name": "CSI 500", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    {"market": "CN", "code": "000016.SH", "name": "SSE 50", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    {"market": "CN", "code": "000852.SH", "name": "CSI 1000", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    {"market": "CN", "code": "899050.BJ", "name": "BSE 50", "assetClass": "index", "calendarId": "XSHG", "currency": "CNY"},
    # Taiwan benchmarks
    {"market": "TW", "code": "^TWII", "name": "TAIEX", "assetClass": "index", "calendarId": "XTAI", "currency": "TWD", "mic": "XTAI"},
    {"market": "TW", "code": "^TPEX", "name": "TPEx Index", "assetClass": "index", "calendarId": "XTAI", "currency": "TWD", "mic": "ROCO"},
)


def merged_note(code: str, until: int | None) -> dict[str, Any]:
    return {"code": code, "until": None if until is None else str(until)}
