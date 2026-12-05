"""On-disk persistence, locking, rolling backups, and stat-cached summaries for Bot experience.

Touches ONLY ``lessons.md`` and ``ledger.md`` inside the bot's writable folder. Internal
metadata, cross-process lock, consolidation state, summary cache, rolling backups (<=10),
and logs live under ``agent_root / "experience_state" / <hash>``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import threading
import time
from pathlib import Path
from uuid import uuid4

from talyx_sdk.atomic import write_atomic

from ..store import encode
from .experience_md import (
    STANDING_LIMIT,
    count_ledger_entries,
    file_lock,
    iso,
    parse_lessons_markdown,
    render_lessons_markdown,
)

MAX_BACKUPS = 10
log = logging.getLogger(__name__)


def _file_stat(path: Path) -> list[int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return [st.st_mtime_ns, st.st_size]


def _dir_mtime_ns(path: Path) -> int | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_mtime_ns


class ExperienceStore:
    """Thread-safe and process-safe file store for a bot experience directory."""

    def __init__(self, agent_root: Path):
        self.agent_root = agent_root
        self._async_locks: dict[str, asyncio.Lock] = {}
        self._thread_locks: dict[str, threading.Lock] = {}
        self._thread_guard = threading.Lock()

    def state_dir(self, exp_dir: Path) -> Path:
        digest = hashlib.sha256(str(exp_dir.resolve()).encode("utf-8")).hexdigest()[:24]
        return self.agent_root / "experience_state" / digest

    def lessons_meta_path(self, exp_dir: Path) -> Path:
        return self.state_dir(exp_dir) / "lessons_meta.json"

    def state_path(self, exp_dir: Path) -> Path:
        return self.state_dir(exp_dir) / "state.json"

    def log_path(self, exp_dir: Path) -> Path:
        return self.state_dir(exp_dir) / "consolidation.log.md"

    def backups_dir(self, exp_dir: Path) -> Path:
        return self.state_dir(exp_dir) / "backups"

    def async_lock(self, exp_dir: Path) -> asyncio.Lock:
        return self._async_locks.setdefault(str(exp_dir.resolve()), asyncio.Lock())

    def locked(self, exp_dir: Path):
        with self._thread_guard:
            tlock = self._thread_locks.setdefault(str(exp_dir.resolve()), threading.Lock())
        return file_lock(self.state_dir(exp_dir) / ".lock", tlock)

    async def run_locked(self, exp_dir: Path, fn):
        def wrapped():
            with self.locked(exp_dir):
                return fn()

        async with self.async_lock(exp_dir):
            return await asyncio.to_thread(wrapped)

    @staticmethod
    def read_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def read_json(self, path: Path) -> dict:
        try:
            data = json.loads(raw) if (raw := self.read_text(path)) else {}
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    @staticmethod
    def write_json(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, encode(data).encode("utf-8"))

    def load_lessons(self, exp_dir: Path) -> list[dict]:
        """Treat ``lessons.md`` as authoritative; enrich with internal occurrence metadata."""
        if not (lessons_path := exp_dir / "lessons.md").is_file():
            return []
        if not (md_lessons := parse_lessons_markdown(self.read_text(lessons_path))):
            return []
        raw_meta = self.read_json(self.lessons_meta_path(exp_dir)).get("lessons")
        by_id = {
            m["id"]: m for m in raw_meta if isinstance(m, dict) and m.get("id")
        } if isinstance(raw_meta, list) else {}
        merged = []
        for row in md_lessons:
            item = dict(row)
            if prior := by_id.get(item["id"]):
                if isinstance(prior.get("occurrences"), list):
                    item["occurrences"] = [dict(o) for o in prior["occurrences"] if isinstance(o, dict)]
                if prior.get("source"):
                    item["source"] = prior["source"]
            merged.append(item)
        return merged

    def save_lessons(self, exp_dir: Path, lessons: list[dict], ts: float) -> None:
        exp_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(exp_dir / "lessons.md", render_lessons_markdown(lessons, ts).encode("utf-8"))
        self.write_json(self.lessons_meta_path(exp_dir), {"version": 1, "lessons": lessons})

    def lessons_digest(self, exp_dir: Path) -> str:
        return hashlib.sha256(self.read_text(exp_dir / "lessons.md").encode("utf-8")).hexdigest()

    def append_log(self, exp_dir: Path, line: str) -> None:
        log_path = self.log_path(exp_dir)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        existing = self.read_text(log_path)
        body = ("# Consolidation Log\n\n" + line) if not existing.strip() else (existing + line)
        write_atomic(log_path, body.encode("utf-8"))

    def update_state(self, exp_dir: Path, **fields) -> dict:
        path = self.state_path(exp_dir)
        state = {**self.read_json(path), **fields}
        self.write_json(path, state)
        return state

    def backup_entries(self, exp_dir: Path) -> list[tuple[float, str, Path, dict]]:
        root = self.backups_dir(exp_dir)
        if not root.is_dir():
            return []
        entries = [
            (float(m.get("createdAt", 0)), e.name, e, m)
            for e in root.iterdir()
            if e.is_dir() and (m := self.read_json(e / "manifest.json")).get("backupId")
        ]
        return sorted(entries, key=lambda r: (r[0], r[1]), reverse=True)

    def list_backups(self, exp_dir: Path) -> list[dict]:
        return [m for _, _, _, m in self.backup_entries(exp_dir)]

    def create_backup(
        self, exp_dir: Path, bot_id: str, ts: float, lessons_before: str, ledger_before: str,
    ) -> str:
        backup_id = f"{iso(ts, '%Y%m%dT%H%M%SZ')}_{int((ts % 1) * 1_000_000):06d}_{uuid4().hex[:6]}"
        bdir = self.backups_dir(exp_dir) / backup_id
        bdir.mkdir(parents=True, exist_ok=True)
        write_atomic(bdir / "lessons.md", lessons_before.encode("utf-8"))
        for src, name in ((self.lessons_meta_path(exp_dir), "lessons_meta.json"), (exp_dir / "ledger.md", "ledger.md")):
            if src.is_file():
                write_atomic(bdir / name, src.read_bytes())
        self.write_json(bdir / "manifest.json", {
            "backupId": backup_id,
            "createdAt": ts,
            "at": iso(ts, "%Y-%m-%d %H:%M"),
            "botId": bot_id,
            "lessonsDigest": hashlib.sha256(lessons_before.encode("utf-8")).hexdigest(),
            "ledgerDigest": hashlib.sha256(ledger_before.encode("utf-8")).hexdigest(),
        })
        for _, _, old_dir, _ in self.backup_entries(exp_dir)[MAX_BACKUPS:]:
            shutil.rmtree(old_dir, ignore_errors=True)
        return backup_id

    def _summary_signature(self, exp_dir: Path) -> dict:
        return {
            "lessonsStat": _file_stat(exp_dir / "lessons.md"),
            "ledgerStat": _file_stat(exp_dir / "ledger.md"),
            "backupsMtimeNs": _dir_mtime_ns(self.backups_dir(exp_dir)),
        }

    def refresh_summary_cache(
        self,
        exp_dir: Path,
        *,
        lessons: list[dict] | None = None,
        ledger_count: int | None = None,
        backups_count: int | None = None,
        state: dict | None = None,
    ) -> dict:
        """Persist stat-keyed summary counts into ``state.json`` (call while holding lock)."""
        if lessons is None:
            lessons = self.load_lessons(exp_dir)
        if ledger_count is None:
            ledger_count = count_ledger_entries(self.read_text(exp_dir / "ledger.md"))
        if backups_count is None:
            backups_count = len(self.backup_entries(exp_dir))
        cache = {
            **self._summary_signature(exp_dir),
            "lessonsCount": len(lessons),
            "standingCount": min(STANDING_LIMIT, sum(1 for i in lessons if i.get("loaded"))),
            "ledgerCount": ledger_count,
            "backupsCount": backups_count,
        }
        cur_state = self.read_json(self.state_path(exp_dir)) if state is None else dict(state)
        cur_state["summaryCache"] = cache
        self.write_json(self.state_path(exp_dir), cur_state)
        return cache

    def summary_counts_sync(self, exp_dir: Path) -> dict:
        """Read summary counts from stat-validated ``state.json`` cache; recompute under lock on miss."""
        sig = self._summary_signature(exp_dir)
        state = self.read_json(self.state_path(exp_dir))
        cached = state.get("summaryCache")
        if (
            isinstance(cached, dict)
            and cached.get("lessonsStat") == sig["lessonsStat"]
            and cached.get("ledgerStat") == sig["ledgerStat"]
            and cached.get("backupsMtimeNs") == sig["backupsMtimeNs"]
            and all(isinstance(cached.get(k), int) for k in ("lessonsCount", "standingCount", "ledgerCount", "backupsCount"))
        ):
            return {
                "lessonsCount": cached["lessonsCount"],
                "standingCount": cached["standingCount"],
                "ledgerCount": cached["ledgerCount"],
                "backupsCount": cached["backupsCount"],
                "lastConsolidatedAt": state.get("lastConsolidatedAt"),
            }
        # Avoid creating experience_state directories when the experience folder has no files yet.
        if sig["lessonsStat"] is None and sig["ledgerStat"] is None and sig["backupsMtimeNs"] is None:
            return {
                "lessonsCount": 0,
                "standingCount": 0,
                "ledgerCount": 0,
                "backupsCount": 0,
                "lastConsolidatedAt": state.get("lastConsolidatedAt"),
            }
        with self.locked(exp_dir):
            cur_state = self.read_json(self.state_path(exp_dir))
            cache = self.refresh_summary_cache(exp_dir, state=cur_state)
            return {
                "lessonsCount": cache["lessonsCount"],
                "standingCount": cache["standingCount"],
                "ledgerCount": cache["ledgerCount"],
                "backupsCount": cache["backupsCount"],
                "lastConsolidatedAt": cur_state.get("lastConsolidatedAt"),
            }

    def copy_state_sync(self, src_exp: Path, dst_exp: Path) -> None:
        src_state, dst_state = self.state_dir(src_exp), self.state_dir(dst_exp)
        if src_state.is_dir():
            with self.locked(src_exp):
                shutil.copytree(src_state, dst_state, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".lock"))

    def drop_async_lock(self, exp_dir: Path) -> None:
        """Remove cached asyncio.Lock from the event-loop thread once idle."""
        key = str(exp_dir.resolve())
        lock = self._async_locks.get(key)
        if lock is not None and not lock.locked():
            self._async_locks.pop(key, None)

    def delete_state_sync(self, exp_dir: Path) -> None:
        sdir = self.state_dir(exp_dir)
        key = str(exp_dir.resolve())
        if sdir.is_dir():
            # Drain any concurrent writer first, then exit the lock context so `.lock` is closed before rmtree.
            with self.locked(exp_dir):
                pass
            last_err: OSError | None = None
            for attempt in range(3):
                if not sdir.exists():
                    last_err = None
                    break
                try:
                    shutil.rmtree(sdir)
                    last_err = None
                    break
                except FileNotFoundError:
                    last_err = None
                    break
                except OSError as exc:
                    last_err = exc
                    if attempt < 2:
                        time.sleep(0.05 * (attempt + 1))
            if last_err is not None:
                log.warning("Failed to remove experience state directory %s: %s", sdir, last_err)
        with self._thread_guard:
            self._thread_locks.pop(key, None)
