"""SQLite persistence layer (``intel.sqlite``) for Market Intel events and bounded LRU body cache."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .common import DAY_NS, NS, iso_of_ns, now_ns
from .intel_parsers import (
    DEDUP_SIMILARITY_THRESHOLD,
    DEDUP_WINDOW_NS,
    DEFAULT_BODY_CACHE_MAX_BYTES,
    FLASH_PROVIDERS,
    UNLINKED_RETENTION_DAYS,
    _clean_stat,
    _extract_sec_accession,
    _normalize_region,
    _stable_id,
    clean_news_text,
    normalize_title,
    provider_display_name,
    title_similarity,
)


def _needs_html_clean(text: str) -> bool:
    return bool(text) and ("<" in text or "&" in text)


class IntelStore:
    """Thread-safe ``intel.sqlite`` storage with tiered retention, strict dedup, and bounded body cache."""

    def __init__(
        self,
        path: Path,
        *,
        max_body_cache_bytes: int = DEFAULT_BODY_CACHE_MAX_BYTES,
        on_provider_toggle: Callable[[str, bool], None] | None = None,
    ):
        self.path = path
        self.max_body_cache_bytes = max_body_cache_bytes
        self._on_provider_toggle = on_provider_toggle
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._install()

    def _install(self) -> None:
        with self._lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    country TEXT,
                    currency TEXT,
                    importance INTEGER NOT NULL DEFAULT 1,
                    event_time_ns INTEGER NOT NULL,
                    published_at_ns INTEGER NOT NULL,
                    actual TEXT,
                    forecast TEXT,
                    previous TEXT,
                    period TEXT,
                    instrument_id TEXT,
                    symbol TEXT,
                    coin TEXT,
                    url TEXT,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    permanent INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(provider, external_id)
                );
                CREATE INDEX IF NOT EXISTS idx_events_time ON events(event_time_ns DESC);
                CREATE INDEX IF NOT EXISTS idx_events_inst ON events(instrument_id, event_time_ns DESC);
                CREATE INDEX IF NOT EXISTS idx_events_coin ON events(coin, event_time_ns DESC);
                CREATE INDEX IF NOT EXISTS idx_events_kind_time ON events(kind, event_time_ns DESC);

                CREATE TABLE IF NOT EXISTS body_cache (
                    event_id TEXT PRIMARY KEY,
                    content_text TEXT NOT NULL,
                    content_type TEXT NOT NULL DEFAULT 'text/plain',
                    byte_size INTEGER NOT NULL,
                    fetched_at_ns INTEGER NOT NULL,
                    last_access_ns INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS provider_settings (
                    provider TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL
                );
            """)
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    # ── Provider switches (defaulting by UI language) ───────────────────────

    def provider_switches(self, ui_language: str = "en") -> list[dict[str, Any]]:
        is_zh = ui_language.lower().startswith("zh")
        with self._lock:
            saved = dict(self.db.execute("SELECT provider, enabled FROM provider_settings").fetchall())
        out = []
        for p in FLASH_PROVIDERS:
            pid = p["id"]
            if pid in saved:
                enabled = bool(saved[pid])
            else:
                enabled = (p["lang"] == "zh-CN") if is_zh else (p["lang"] == "en")
            out.append({**p, "name": provider_display_name(pid, ui_language), "enabled": enabled})
        return out

    def set_provider_enabled(self, provider: str, enabled: bool) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO provider_settings(provider, enabled) VALUES(?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET enabled = excluded.enabled",
                (provider, 1 if enabled else 0),
            )
            self.db.commit()
        if self._on_provider_toggle is not None:
            self._on_provider_toggle(provider, enabled)

    # ── Ingestion with dedup & tiered permanence ────────────────────────────

    def upsert_many(self, items: list[dict[str, Any]]) -> dict[str, int]:
        """Insert or update events with strict deduplication across news, calendar, earnings, and filings."""
        inserted = 0
        merged = 0
        updated = 0
        with self._lock:
            for item in items:
                kind = str(item["kind"])
                provider = str(item["provider"])
                external_id = str(item["externalId"]).strip()
                url = item.get("url") or None
                if kind == "filing" and provider == "sec_edgar":
                    acc = _extract_sec_accession(external_id) or _extract_sec_accession(str(url or ""))
                    if acc:
                        external_id = acc
                raw_title = str(item["title"]).strip()
                title = clean_news_text(raw_title) if _needs_html_clean(raw_title) else raw_title
                raw_summary = str(item.get("summary") or "").strip()
                if _needs_html_clean(raw_summary):
                    raw_summary = clean_news_text(raw_summary, preserve_newlines=True)
                summary = "" if raw_summary == title else raw_summary
                ev_time = int(item["eventTimeNs"])
                pub_time = int(item.get("publishedAtNs") or ev_time)
                inst_id = item.get("instrumentId")
                coin = item.get("coin")
                symbol = item.get("symbol")
                actual = _clean_stat(item.get("actual"))
                forecast = _clean_stat(item.get("forecast"))
                previous = _clean_stat(item.get("previous"))
                permanent = 1 if (kind in ("macro", "central_bank", "earnings", "filing") or inst_id or coin) else 0
                importance = max(1, min(3, int(item.get("importance") or 1)))
                meta = dict(item.get("meta") or {})
                country = item.get("country")
                currency = item.get("currency")
                if kind in ("macro", "central_bank") and (country or currency or meta.get("countryName")):
                    country, currency = _normalize_region(
                        country,
                        currency,
                        country_name=meta.get("countryName"),
                        source="wscn" if provider == "wscn_calendar" else "",
                    )

                def _update_row(ev_id: str) -> None:
                    self.db.execute(
                        "UPDATE events SET title=?, summary=CASE WHEN ?!='' THEN ? ELSE summary END, "
                        "country=COALESCE(?, country), currency=COALESCE(?, currency), importance=?, event_time_ns=?, "
                        "actual=COALESCE(?, actual), forecast=COALESCE(?, forecast), "
                        "previous=COALESCE(?, previous), instrument_id=COALESCE(?, instrument_id), "
                        "symbol=COALESCE(?, symbol), coin=COALESCE(?, coin), url=COALESCE(?, url), "
                        "permanent=MAX(permanent, ?), meta_json=? WHERE id=?",
                        (
                            title, summary, summary, country, currency, importance, ev_time,
                            actual, forecast, previous, inst_id, symbol, coin, url, permanent,
                            json.dumps(meta, separators=(",", ":"), ensure_ascii=False), ev_id,
                        ),
                    )

                # 1. Exact (provider, external_id)
                existing = self.db.execute(
                    "SELECT id FROM events WHERE provider = ? AND external_id = ?",
                    (provider, external_id),
                ).fetchone()
                if existing is not None:
                    _update_row(existing[0])
                    updated += 1
                    continue

                # 2. Macro / central-bank content-fingerprint dedup
                if kind in ("macro", "central_bank"):
                    norm_t = normalize_title(title)
                    cal_cands = self.db.execute(
                        "SELECT id, title, country, currency FROM events "
                        "WHERE provider = ? AND kind IN ('macro', 'central_bank') AND event_time_ns BETWEEN ? AND ?",
                        (provider, ev_time - 60 * NS, ev_time + 60 * NS),
                    ).fetchall()
                    matched_cal_id: str | None = None
                    for cid, ctitle, ccountry, ccurrency in cal_cands:
                        if normalize_title(ctitle) == norm_t:
                            nc, _ = _normalize_region(ccountry, ccurrency, source="wscn" if provider == "wscn_calendar" else "")
                            if not country or not nc or nc == country:
                                matched_cal_id = cid
                                break
                    if matched_cal_id is not None:
                        _update_row(matched_cal_id)
                        updated += 1
                        continue

                # 3. Earnings same-provider + same-symbol + same-day dedup
                if kind == "earnings" and symbol:
                    earn_cand = self.db.execute(
                        "SELECT id FROM events WHERE provider = ? AND kind = 'earnings' AND symbol = ? "
                        "AND event_time_ns BETWEEN ? AND ?",
                        (provider, symbol, ev_time - 12 * 3600 * NS, ev_time + 12 * 3600 * NS),
                    ).fetchone()
                    if earn_cand is not None:
                        _update_row(earn_cand[0])
                        updated += 1
                        continue

                # 4. Filings dedup
                if kind == "filing":
                    matched_filing_id: str | None = None
                    if url:
                        row_u = self.db.execute(
                            "SELECT id FROM events WHERE provider = ? AND kind = 'filing' AND url = ?",
                            (provider, url),
                        ).fetchone()
                        if row_u is not None:
                            matched_filing_id = row_u[0]
                    if matched_filing_id is None and symbol:
                        norm_t = normalize_title(title)
                        rows_f = self.db.execute(
                            "SELECT id, title FROM events WHERE provider = ? AND kind = 'filing' "
                            "AND symbol = ? AND event_time_ns = ?",
                            (provider, symbol, ev_time),
                        ).fetchall()
                        for fid, ftitle in rows_f:
                            if normalize_title(ftitle) == norm_t:
                                matched_filing_id = fid
                                break
                    if matched_filing_id is not None:
                        _update_row(matched_filing_id)
                        updated += 1
                        continue

                # 5. Flashes (kind == 'news'): 15-minute window normalized 3-gram similarity >= 0.75
                if kind == "news":
                    lo = ev_time - DEDUP_WINDOW_NS
                    hi = ev_time + DEDUP_WINDOW_NS
                    candidates = self.db.execute(
                        "SELECT id, title, importance, provider, meta_json, permanent, summary, url FROM events "
                        "WHERE kind = 'news' AND event_time_ns BETWEEN ? AND ?",
                        (lo, hi),
                    ).fetchall()
                    dup_id: str | None = None
                    dup_row = None
                    for row in candidates:
                        if title_similarity(title, row[1]) >= DEDUP_SIMILARITY_THRESHOLD:
                            dup_id = row[0]
                            dup_row = row
                            break
                    if dup_id is not None and dup_row is not None:
                        old_meta = json.loads(dup_row[4] or "{}")
                        sources = list(dict.fromkeys([dup_row[3], *(old_meta.get("sources") or []), provider]))
                        old_meta["sources"] = sources
                        new_imp = max(int(dup_row[2]), importance)
                        new_perm = max(int(dup_row[5]), permanent)
                        keep_summary = dup_row[6] if len(dup_row[6] or "") >= len(summary) else summary
                        keep_url = dup_row[7] or url
                        self.db.execute(
                            "UPDATE events SET importance=?, permanent=?, summary=?, url=?, "
                            "instrument_id=COALESCE(instrument_id, ?), "
                            "coin=COALESCE(coin, ?), meta_json=? WHERE id=?",
                            (
                                new_imp, new_perm, keep_summary, keep_url, inst_id, coin,
                                json.dumps(old_meta, separators=(",", ":"), ensure_ascii=False), dup_id,
                            ),
                        )
                        merged += 1
                        continue

                ev_id = _stable_id(provider, external_id)
                self.db.execute(
                    "INSERT OR REPLACE INTO events("
                    "id, kind, provider, external_id, title, summary, country, currency, importance, "
                    "event_time_ns, published_at_ns, actual, forecast, previous, period, "
                    "instrument_id, symbol, coin, url, meta_json, permanent"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ev_id, kind, provider, external_id, title, summary,
                        country, currency, importance,
                        ev_time, pub_time, actual, forecast, previous,
                        item.get("period"), inst_id, symbol, coin, url,
                        json.dumps(meta, separators=(",", ":"), ensure_ascii=False), permanent,
                    ),
                )
                inserted += 1
            self.db.commit()
        return {"inserted": inserted, "merged": merged, "updated": updated}

    def purge_expired(self, now_timestamp_ns: int | None = None) -> int:
        """Delete ONLY unlinked general media flashes older than 90 days; keep everything else permanently."""
        cutoff = (now_timestamp_ns if now_timestamp_ns is not None else now_ns()) - UNLINKED_RETENTION_DAYS * DAY_NS
        with self._lock:
            cur = self.db.execute(
                "DELETE FROM events WHERE permanent = 0 AND kind = 'news' "
                "AND instrument_id IS NULL AND coin IS NULL AND published_at_ns < ?",
                (cutoff,),
            )
            deleted = cur.rowcount
            self.db.commit()
        return deleted

    # ── Querying ────────────────────────────────────────────────────────────

    def query(
        self,
        *,
        kinds: list[str] | None = None,
        instrument_ids: list[str] | None = None,
        coins: list[str] | None = None,
        start_ns: int | None = None,
        end_ns: int | None = None,
        min_importance: int = 1,
        providers: list[str] | None = None,
        exclude_providers: list[str] | None = None,
        order: str = "desc",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["importance >= ?"]
        params: list[Any] = [int(min_importance)]
        if kinds:
            qs = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({qs})")
            params.extend(kinds)
        if providers is not None:
            if not providers:
                return []
            qs = ",".join("?" for _ in providers)
            clauses.append(f"provider IN ({qs})")
            params.extend(providers)
        if exclude_providers:
            qs = ",".join("?" for _ in exclude_providers)
            clauses.append(f"provider NOT IN ({qs})")
            params.extend(exclude_providers)
        if start_ns is not None:
            clauses.append("event_time_ns >= ?")
            params.append(int(start_ns))
        if end_ns is not None:
            clauses.append("event_time_ns <= ?")
            params.append(int(end_ns))
        if instrument_ids is not None or coins is not None:
            link_parts: list[str] = []
            if instrument_ids:
                qs = ",".join("?" for _ in instrument_ids)
                link_parts.append(f"instrument_id IN ({qs})")
                params.extend(instrument_ids)
            if coins:
                qs = ",".join("?" for _ in coins)
                link_parts.append(f"coin IN ({qs})")
                params.extend(coins)
            if link_parts:
                clauses.append("(" + " OR ".join(link_parts) + ")")
            else:
                return []
        where = " AND ".join(clauses)
        direction = "ASC" if order.lower() == "asc" else "DESC"
        with self._lock:
            rows = self.db.execute(
                f"SELECT id, kind, provider, external_id, title, summary, country, currency, importance, "
                f"event_time_ns, published_at_ns, actual, forecast, previous, period, "
                f"instrument_id, symbol, coin, url, meta_json, permanent "
                f"FROM events WHERE {where} ORDER BY event_time_ns {direction}, id ASC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def query_crypto_news(
        self,
        providers: list[str],
        *,
        flash_providers: list[str] | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Latest crypto news from enabled ``crypto_rss`` providers or coin-tagged enabled flashes."""
        clauses: list[str] = []
        bind: list[Any] = []
        if providers:
            qs = ",".join("?" for _ in providers)
            clauses.append(f"provider IN ({qs})")
            bind.extend(providers)
        if flash_providers is None:
            clauses.append("coin IS NOT NULL")
        elif flash_providers:
            fqs = ",".join("?" for _ in flash_providers)
            clauses.append(f"(coin IS NOT NULL AND provider IN ({fqs}))")
            bind.extend(flash_providers)
        if not clauses:
            return []
        where_or = " OR ".join(clauses)
        sql = (
            "SELECT id, kind, provider, external_id, title, summary, country, currency, importance, "
            "event_time_ns, published_at_ns, actual, forecast, previous, period, "
            "instrument_id, symbol, coin, url, meta_json, permanent "
            f"FROM events WHERE kind = 'news' AND ({where_or}) "
            "ORDER BY event_time_ns DESC, id ASC LIMIT ?"
        )
        params: tuple[Any, ...] = (*bind, int(limit))
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get(self, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT id, kind, provider, external_id, title, summary, country, currency, importance, "
                "event_time_ns, published_at_ns, actual, forecast, previous, period, "
                "instrument_id, symbol, coin, url, meta_json, permanent FROM events WHERE id = ?",
                (event_id,),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    @staticmethod
    def _row_to_dict(row: tuple) -> dict[str, Any]:
        meta = json.loads(row[19] or "{}")
        kind = row[1]
        provider = row[2]
        raw_title = str(row[4] or "")
        title = clean_news_text(raw_title) if _needs_html_clean(raw_title) else raw_title
        raw_summary = (row[5] or "").strip()
        if _needs_html_clean(raw_summary):
            raw_summary = clean_news_text(raw_summary, preserve_newlines=True)
        summary = "" if raw_summary == title.strip() else raw_summary
        country = row[6]
        currency = row[7]
        if kind in ("macro", "central_bank") and (country or currency or meta.get("countryName")):
            country, currency = _normalize_region(
                country,
                currency,
                country_name=meta.get("countryName"),
                source="wscn" if provider == "wscn_calendar" else "",
            )
        return {
            "id": row[0],
            "kind": kind,
            "provider": provider,
            "providerName": provider_display_name(provider),
            "externalId": row[3],
            "title": title,
            "summary": summary,
            "country": country,
            "currency": currency,
            "importance": int(row[8]),
            "time": iso_of_ns(int(row[9])),
            "timeNs": int(row[9]),
            "publishedAt": iso_of_ns(int(row[10])),
            "actual": _clean_stat(row[11]),
            "forecast": _clean_stat(row[12]),
            "previous": _clean_stat(row[13]),
            "period": row[14],
            "instrumentId": row[15],
            "symbol": row[16],
            "coin": row[17],
            "url": row[18],
            "meta": meta,
            "permanent": bool(row[20]),
        }

    # ── Bounded LRU Body Cache ──────────────────────────────────────────────

    def get_cached_body(self, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT content_text, content_type, fetched_at_ns FROM body_cache WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE body_cache SET last_access_ns = ? WHERE event_id = ?", (now_ns(), event_id))
            self.db.commit()
        return {"text": row[0], "contentType": row[1], "fetchedAt": iso_of_ns(int(row[2]))}

    def delete_cached_body(self, event_id: str) -> None:
        with self._lock:
            self.db.execute("DELETE FROM body_cache WHERE event_id = ?", (event_id,))
            self.db.commit()

    def put_cached_body(self, event_id: str, text: str, content_type: str = "text/plain") -> None:
        encoded = text.encode("utf-8")
        size = len(encoded)
        ts = now_ns()
        with self._lock:
            self.db.execute(
                "INSERT INTO body_cache(event_id, content_text, content_type, byte_size, fetched_at_ns, last_access_ns) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(event_id) DO UPDATE SET content_text=excluded.content_text, "
                "content_type=excluded.content_type, byte_size=excluded.byte_size, "
                "fetched_at_ns=excluded.fetched_at_ns, last_access_ns=excluded.last_access_ns",
                (event_id, text, content_type, size, ts, ts),
            )
            total = int(self.db.execute("SELECT COALESCE(SUM(byte_size), 0) FROM body_cache").fetchone()[0])
            if total > self.max_body_cache_bytes:
                victims = self.db.execute(
                    "SELECT event_id, byte_size FROM body_cache WHERE event_id != ? ORDER BY last_access_ns ASC",
                    (event_id,),
                ).fetchall()
                for vid, vsize in victims:
                    if total <= self.max_body_cache_bytes:
                        break
                    self.db.execute("DELETE FROM body_cache WHERE event_id = ?", (vid,))
                    total -= int(vsize)
            self.db.commit()
