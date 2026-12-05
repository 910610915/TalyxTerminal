"""Pure Markdown parsing, rendering, lesson upsert, and consolidation rules for Bot experience."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from ..store import encode

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def file_lock(lock_path: Path, thread_lock: threading.Lock, timeout: float = 30.0):
    """Serialize in-process threads and cross-process writers on a private lockfile."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with thread_lock, lock_path.open("a+b") as fh:
        deadline = time.monotonic() + timeout
        if os.name == "nt":
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            while True:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
        else:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

STANDING_LIMIT = 12
PROMOTE_MIN_OCCURRENCES = 3
PROMOTE_MIN_TASKS = 2
RECURRENCE_WINDOW_DAYS = 30
VALID_STATES = frozenset({"pending", "verified", "contradicted", "superseded", "stale"})

_LESSONS_META_RE = re.compile(r"<!--\s*talyx-lessons-meta:\s*(\{.*?\})\s*-->", re.DOTALL)
_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+")
_TABLE_HEAD = "| ID | Lesson | Holds when | State | In 30 days | Last seen | Runs |\n|---|---|---|---|---|---|---|"
CONSOLIDATION_SYSTEM_PROMPT = (
    "You consolidate a trading research bot's lessons.md. Return ONLY a valid JSON object with optional keys:\n"
    '- "merges": [{"keep": "L-001", "drop": ["L-002"], "text": "refined merged rule", "when": "scope"}]\n'
    '- "updates": [{"id": "L-003", "state": "stale|contradicted|superseded|verified|pending", "note": "short reason"}]\n'
    '- "demote": ["L-004"]\n'
    "Merge only truly synonymous duplicate lessons. Mark contradicted/superseded/stale lessons cleanly. "
    f"Keep at most {STANDING_LIMIT} standing (loaded=true) lessons. Never invent new lessons."
)


def iso(ts: float, fmt: str = "%Y-%m-%d") -> str:
    return datetime.fromtimestamp(ts, UTC).strftime(fmt)


def norm(text: str) -> str:
    return " ".join(_TOKEN_RE.findall(text.casefold()))


def _cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def recurrence_30d(lesson: dict, now: float) -> tuple[int, int]:
    cutoff = now - RECURRENCE_WINDOW_DAYS * 86400
    recent = [o for o in lesson.get("occurrences", []) if float(o.get("at", 0)) >= cutoff]
    return len(recent), len({str(o["taskId"]) for o in recent if o.get("taskId")})


def lesson_signature(item: dict) -> str:
    core = {k: item.get(k) for k in ("text", "when", "state", "note", "loaded", "date", "runs", "occurrences")}
    return hashlib.sha256(encode(core).encode("utf-8")).hexdigest()


def extract_json_object(raw: str) -> dict | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
    braced = text[text.find("{") : text.rfind("}") + 1] if "{" in text and "}" in text else ""
    for candidate in (text, braced):
        if candidate:
            try:
                if isinstance(parsed := json.loads(candidate), dict):
                    return parsed
            except ValueError:
                pass
    return None


def render_lessons_markdown(lessons: list[dict], now: float | None = None) -> str:
    ts = time.time() if now is None else now
    loaded = [i for i in lessons if i.get("loaded")][:STANDING_LIMIT]
    loaded_ids = {i["id"] for i in loaded}
    rest = [i for i in lessons if i["id"] not in loaded_ids]

    def row(i: dict) -> str:
        times, tasks = recurrence_30d(i, ts)
        rec = f"{times} times · {tasks} tasks" if times else "–"
        st, note = i.get("state", "pending"), i.get("note", "").strip()
        runs = " · ".join(i.get("runs", [])[-6:]) or "–"
        return (
            f"| {_cell(i['id'])} | {_cell(i['text'])} | {_cell(i.get('when', ''))} "
            f"| {_cell(f'{st} ({note})' if note else st)} | {_cell(rec)} | {_cell(i.get('date', ''))} | {_cell(runs)} |"
        )

    parts = [
        f"## Always loaded ({len(loaded)} / {STANDING_LIMIT})", "", _TABLE_HEAD, *(row(i) for i in loaded),
        "", "## The rest", "", _TABLE_HEAD, *(row(i) for i in rest), "",
    ]
    return "\n".join(parts)


_BULLET_LESSON_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)(.+)$")
_EXPLICIT_ID_RE = re.compile(r"^(L-\d+)\s*[:：\-–—]\s*(.+)$")


def parse_lessons_markdown(text: str) -> list[dict]:
    if not text.strip():
        return []
    if match := _LESSONS_META_RE.search(text):
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict) and isinstance(parsed.get("lessons"), list):
                return [dict(i) for i in parsed["lessons"] if isinstance(i, dict) and i.get("id")]
        except ValueError:
            pass
    lessons, in_loaded = [], False
    raw_bullets: list[tuple[str | None, str, bool]] = []
    for line in (ln.strip() for ln in text.splitlines()):
        if line.startswith("## "):
            in_loaded = line.startswith("## Always loaded")
        elif line.startswith("|") and not line.startswith(("|---", "| ID ")):
            cols = [c.strip().replace(r"\|", "|") for c in re.split(r"(?<!\\)\|", line.strip("|"))]
            if len(cols) < 6:
                continue
            lid, body, when, st_raw, _rec, date = cols[:6]
            runs = [r.strip() for r in (cols[6] if len(cols) > 6 else "").split("·") if r.strip() and r.strip() != "–"]
            state = st_raw.split("(", 1)[0].strip() or "pending"
            note = st_raw.split("(", 1)[1].strip().removesuffix(")").strip() if "(" in st_raw else ""
            lessons.append({
                "id": lid, "text": body, "when": when, "state": state, "note": note,
                "source": "manual", "date": date or iso(time.time()), "runs": runs, "occurrences": [], "loaded": in_loaded,
            })
        elif m := _BULLET_LESSON_RE.match(line):
            raw_body = m.group(1).strip()
            if not raw_body:
                continue
            if id_match := _EXPLICIT_ID_RE.match(raw_body):
                lid, body = id_match.group(1), id_match.group(2).strip()
            else:
                lid, body = None, raw_body
            if not body:
                continue
            raw_bullets.append((lid, body, in_loaded))
    if lessons:
        used_ids = {item["id"] for item in lessons if item["id"]}
        next_num = 1
        for item in lessons:
            if not item["id"]:
                while f"L-{next_num:03d}" in used_ids:
                    next_num += 1
                item["id"] = f"L-{next_num:03d}"
                used_ids.add(item["id"])
                next_num += 1
        return lessons
    used_ids = {lid for lid, _, _ in raw_bullets if lid}
    next_num = 1
    bullet_lessons: list[dict] = []
    today = iso(time.time())
    for lid, body, loaded in raw_bullets:
        if lid is None:
            while f"L-{next_num:03d}" in used_ids:
                next_num += 1
            lid = f"L-{next_num:03d}"
            used_ids.add(lid)
            next_num += 1
        bullet_lessons.append({
            "id": lid, "text": body, "when": "", "state": "verified" if loaded else "pending",
            "note": "", "source": "manual", "date": today, "runs": [], "occurrences": [], "loaded": loaded,
        })
    return bullet_lessons


def count_ledger_entries(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.startswith("### "))


def format_ledger_block(
    ts: float, run_label: str, hypothesis: str, done: str, result: str,
    metrics: list[str] | None, run_links: list[str] | None,
) -> str:
    lines = [
        f"### {iso(ts, '%Y-%m-%d %H:%M')} · {run_label}", "",
        f"- Hypothesis: {hypothesis.strip() or '—'}",
        f"- Done: {done.strip() or '—'}",
        f"- Result: {result.strip() or '—'}",
    ]
    if metrics:
        lines.append(f"- Metrics: {' · '.join(metrics)}")
    if run_links:
        lines.append(f"- Run: {', '.join(run_links)}")
    return "\n".join(lines) + "\n\n"


def merge_lesson_into(target: dict, source: dict) -> None:
    seen = {(o.get("date"), o.get("taskId"), o.get("runId")) for o in target.setdefault("occurrences", [])}
    for occ in source.get("occurrences", []):
        if (key := (occ.get("date"), occ.get("taskId"), occ.get("runId"))) not in seen:
            target["occurrences"].append(dict(occ))
            seen.add(key)
    for run in source.get("runs", []):
        if run not in target.setdefault("runs", []):
            target["runs"].append(run)
    target["date"] = max(target.get("date", ""), source.get("date", ""))
    target["loaded"] = bool(target.get("loaded") or source.get("loaded"))
    if source.get("state") in {"contradicted", "superseded"}:
        target["state"], target["loaded"] = source["state"], False
        target["note"] = source.get("note") or target.get("note", "")
    elif source.get("state") == "verified" and target.get("state") == "pending":
        target["state"] = "verified"


def upsert_lesson(
    lessons: list[dict], *, bot_id: str, text: str, when: str, task_id: str, run_id: str,
    source: str, state: str, lesson_id: str | None, note: str, supersedes_id: str | None,
    ts: float, auto_promote: bool,
) -> tuple[dict, int, int, int, bool, bool]:
    entry = next((i for i in lessons if lesson_id and i["id"] == lesson_id), None) or next(
        (i for i in lessons if norm(i["text"]) == norm(text) and norm(i.get("when", "")) == norm(when)), None
    )
    occ = {"at": ts, "date": iso(ts), "taskId": task_id, "runId": run_id or f"run-{int(ts)}"}
    refuted = state in {"contradicted", "superseded"}
    if entry is None:
        hi = max((int(m.group(1)) for i in lessons if (m := re.match(r"^L-(\d+)$", str(i.get("id", ""))))), default=0)
        entry = {
            "id": f"L-{hi + 1:03d}", "text": text.strip(), "when": when.strip(), "state": state,
            "note": note.strip(), "source": source or f"bot:{bot_id}", "date": iso(ts),
            "runs": [occ["runId"]] if occ["runId"] else [], "occurrences": [] if refuted else [occ], "loaded": False,
        }
        lessons.append(entry)
    else:
        entry["text"], entry["date"] = text.strip(), iso(ts)
        entry["when"] = when.strip() or entry.get("when", "")
        if state != "pending" or entry.get("state") == "stale":
            entry["state"] = state
        if refuted:
            entry["loaded"] = False
        entry["note"] = note.strip() or entry.get("note", "")
        if not refuted:
            entry.setdefault("occurrences", []).append(occ)
        if occ["runId"] and occ["runId"] not in entry.setdefault("runs", []):
            entry["runs"].append(occ["runId"])
    if supersedes_id:
        for other in lessons:
            if other["id"] == supersedes_id and other["id"] != entry["id"]:
                other.update(state="superseded", loaded=False, note=f"superseded by {entry['id']}")
    standing = sum(1 for i in lessons if i.get("loaded"))
    times, tasks = recurrence_30d(entry, ts)
    candidate = (
        not entry.get("loaded") and entry.get("state") not in {"contradicted", "superseded", "stale"}
        and times >= PROMOTE_MIN_OCCURRENCES and tasks >= PROMOTE_MIN_TASKS and standing < STANDING_LIMIT
    )
    promoted = bool(candidate and auto_promote)
    if promoted:
        entry["loaded"], standing = True, standing + 1
        if entry["state"] == "pending":
            entry["state"] = "verified"
    return entry, times, tasks, standing, candidate, promoted


def apply_consolidation_items(
    lessons: list[dict], plan: dict | None, snap_sigs: dict[str, str], ts: float,
) -> tuple[list[dict], int, int, int]:
    """Apply an LLM consolidation plan safely (preserving any lesson added/edited after snapshot),
    then enforce exact-normalized dedup, stale/refuted hygiene, and the 12-lesson standing cap."""
    by_id = {i["id"]: i for i in lessons}
    unchanged = {i["id"] for i in lessons if snap_sigs.get(i["id"]) == lesson_signature(i)}
    dropped, merged = set(), 0
    if isinstance(plan, dict):
        for m in plan.get("merges") or []:
            if (
                isinstance(m, dict)
                and isinstance(kid := m.get("keep"), str)
                and kid in by_id
                and kid in unchanged
                and kid not in dropped
                and isinstance(m.get("drop"), list)
            ):
                did_any = False
                for did in m["drop"]:
                    if isinstance(did, str) and did != kid and did in unchanged and did not in dropped:
                        merge_lesson_into(by_id[kid], by_id[did])
                        dropped.add(did)
                        merged, did_any = merged + 1, True
                if did_any:
                    for field in ("text", "when"):
                        if isinstance(m.get(field), str) and m[field].strip():
                            by_id[kid][field] = m[field].strip()
        for u in plan.get("updates") or []:
            if isinstance(u, dict) and isinstance(uid := u.get("id"), str) and uid in unchanged and uid not in dropped:
                if isinstance(st := u.get("state"), str) and st in VALID_STATES:
                    by_id[uid]["state"] = st
                    if st in {"contradicted", "superseded"}:
                        by_id[uid]["loaded"] = False
                if isinstance(u.get("note"), str) and u["note"].strip():
                    by_id[uid]["note"] = u["note"].strip()
        for did in plan.get("demote") or []:
            if isinstance(did, str) and did in unchanged and did not in dropped:
                by_id[did]["loaded"] = False

    deduped: list[dict] = []
    for item in (i for i in lessons if i["id"] not in dropped):
        if match := next((k for k in deduped if norm(k.get("when", "")) == norm(item.get("when", "")) and norm(k["text"]) == norm(item["text"])), None):
            merge_lesson_into(match, item)
            merged += 1
        else:
            deduped.append(item)

    stale = superseded = 0
    cutoff = iso(ts - RECURRENCE_WINDOW_DAYS * 86400)
    for item in deduped:
        if item.get("state") in {"contradicted", "superseded"}:
            item["loaded"], superseded = False, superseded + 1
        elif not item.get("loaded") and recurrence_30d(item, ts)[0] == 0 and item.get("date", "") < cutoff and item.get("state") != "stale":
            item["state"], item["note"], stale = "stale", item.get("note") or "not seen for 30 days", stale + 1

    standing = [i for i in deduped if i.get("loaded")]
    if len(standing) > STANDING_LIMIT:
        standing.sort(key=lambda i: (recurrence_30d(i, ts), i.get("date", "")), reverse=True)
        keep_ids = {i["id"] for i in standing[:STANDING_LIMIT]}
        for item in deduped:
            if item.get("loaded") and item["id"] not in keep_ids:
                item["loaded"] = False
    return deduped, merged, stale, superseded
