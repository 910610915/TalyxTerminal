"""Bot-only experimental self-evolving experience orchestration, promotion, and consolidation.

Touches ONLY ``lessons.md`` and ``ledger.md`` inside the bot's writable knowledge
folder (default ``/workspace/experience``). Low-level locking, atomic persistence,
rolling backups, and stat-cached summary reads live in ``experience_store.py``.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from deepagents.middleware.filesystem import FilesystemPermission
from langchain_core.messages import HumanMessage, SystemMessage
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_atomic
from talyx_sdk.i18n import t
from wcmatch import glob as wcglob

from ..providers.errors import PROVIDER_ERRORS
from ..store import encode
from ..usage import UsageContext
from .experience_md import (
    CONSOLIDATION_SYSTEM_PROMPT,
    PROMOTE_MIN_OCCURRENCES,
    PROMOTE_MIN_TASKS,
    RECURRENCE_WINDOW_DAYS,
    STANDING_LIMIT,
    VALID_STATES,
    apply_consolidation_items,
    count_ledger_entries,
    extract_json_object,
    format_ledger_block,
    iso,
    lesson_signature,
    norm,
    parse_lessons_markdown,
    recurrence_30d,
    render_lessons_markdown,
    upsert_lesson,
)
from .experience_store import MAX_BACKUPS, ExperienceStore

log = logging.getLogger(__name__)

EXPERIENCE_MODES = frozenset({"off", "ask", "auto"})
EXPERIENCE_PROMOTE_ACTION = "experience_promote_lesson"
CONSOLIDATION_IDLE_SECONDS = 7200
CONSOLIDATION_MIN_NEW_RECORDS = 5

_CRED_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")

__all__ = [
    "BotExperience", "CONSOLIDATION_IDLE_SECONDS", "CONSOLIDATION_MIN_NEW_RECORDS",
    "EXPERIENCE_MODES", "EXPERIENCE_PROMOTE_ACTION", "MAX_BACKUPS",
    "PROMOTE_MIN_OCCURRENCES", "PROMOTE_MIN_TASKS", "RECURRENCE_WINDOW_DAYS",
    "STANDING_LIMIT", "count_ledger_entries", "parse_lessons_markdown", "render_lessons_markdown",
]


def _redact_url_creds(text: str) -> str:
    return _CRED_URL_RE.sub(r"\1***@", text)


class BotExperience:
    """Manages Bot-only experimental experience files, promotion, and idle consolidation."""

    def __init__(self, bots):
        self.bots, self.agent, self.store, self.db = bots, bots.agent, bots.store, bots.db
        self.exp_store = ExperienceStore(self.agent.root)
        self._consolidate_locks: dict[str, asyncio.Lock] = {}
        self._approval_locks: dict[str, list] = {}

    @asynccontextmanager
    async def _approval_lock(self, approval_id: str):
        entry = self._approval_locks.get(approval_id)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._approval_locks[approval_id] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0 and self._approval_locks.get(approval_id) is entry:
                self._approval_locks.pop(approval_id, None)

    @staticmethod
    def mode(bot: dict | None) -> str:
        val = bot.get("experienceMode", "off") if bot else "off"
        return val if val in EXPERIENCE_MODES else "off"

    @staticmethod
    def folder_virtual(bot: dict | None) -> str:
        return (bot.get("experienceFolder") or "/workspace") if bot else "/workspace"

    def resolve_folder_sync(self, ws: str, folder_virtual: str, workspace_path: Path) -> tuple[Path, str]:
        if folder_virtual == "/workspace":
            return workspace_path / "experience", "/workspace/experience"
        if folder_virtual.startswith("/knowledge/"):
            fid = folder_virtual.removeprefix("/knowledge/").strip("/")
            if fid and "/" not in fid:
                for item in self.agent.files.folders(ws):
                    if item["id"] == fid:
                        if not item["writable"]:
                            raise ContractError("permission_denied", t("Experience requires a writable knowledge folder"))
                        return Path(item["path"]) / "experience", f"/knowledge/{fid}/experience"
        raise ContractError("invalid_target", t("Choose a writable knowledge folder"))

    async def resolve_dir(self, ws: str, bot: dict) -> tuple[Path, str]:
        return self.resolve_folder_sync(ws, self.folder_virtual(bot), Path(await self.agent.ctx.platform.workspace_folder(ws)))

    # ── Thin storage delegators (preserved for internal & test callers) ───

    def _state_dir(self, exp_dir: Path) -> Path:
        return self.exp_store.state_dir(exp_dir)

    def _lessons_meta_path(self, exp_dir: Path) -> Path:
        return self.exp_store.lessons_meta_path(exp_dir)

    def _log_path(self, exp_dir: Path) -> Path:
        return self.exp_store.log_path(exp_dir)

    def _locked(self, exp_dir: Path):
        return self.exp_store.locked(exp_dir)

    async def _run_locked(self, exp_dir: Path, fn):
        return await self.exp_store.run_locked(exp_dir, fn)

    @staticmethod
    def _read_text(path: Path) -> str:
        return ExperienceStore.read_text(path)

    def _read_json(self, path: Path) -> dict:
        return self.exp_store.read_json(path)

    @staticmethod
    def _write_json(path: Path, data: dict) -> None:
        ExperienceStore.write_json(path, data)

    def _load_lessons(self, exp_dir: Path) -> list[dict]:
        return self.exp_store.load_lessons(exp_dir)

    def _save_lessons(self, exp_dir: Path, lessons: list[dict], ts: float) -> None:
        self.exp_store.save_lessons(exp_dir, lessons, ts)

    def _lessons_digest(self, exp_dir: Path) -> str:
        return self.exp_store.lessons_digest(exp_dir)

    def _append_log(self, exp_dir: Path, line: str) -> None:
        self.exp_store.append_log(exp_dir, line)

    def _update_state(self, exp_dir: Path, **fields) -> dict:
        return self.exp_store.update_state(exp_dir, **fields)

    def _mark_updated(self, exp_dir: Path, now: float, *, count_record: bool = False) -> None:
        state = self.exp_store.read_json(self.exp_store.state_path(exp_dir))
        state["lastNoteAt"] = now
        if count_record:
            state["recordsSinceConsolidation"] = int(state.get("recordsSinceConsolidation", 0)) + 1
        self.exp_store.refresh_summary_cache(exp_dir, state=state)

    def list_backups(self, exp_dir: Path) -> list[dict]:
        return self.exp_store.list_backups(exp_dir)

    def mount_permissions(self, bot: dict | None, folders: list[dict]) -> tuple[list[FilesystemPermission], dict[str, list[FilesystemPermission]]]:
        """Deny raw file-tool writes to experience/** and expose knowledge experience read-only without mkdir."""
        if not bot or self.mode(bot) == "off":
            return [], {}
        folder = self.folder_virtual(bot).rstrip("/")
        lit = wcglob.escape(folder + "/experience", unix=True)
        deny = [FilesystemPermission(operations=["write"], paths=[lit, lit + "/", lit + "/**"], mode="deny")]
        readonly: dict[str, list[FilesystemPermission]] = {}
        if folder.startswith("/knowledge/"):
            fid = folder.removeprefix("/knowledge/")
            if any(item["id"] == fid and item["writable"] for item in folders):
                parent_lit = wcglob.escape(folder, unix=True)
                readonly[f"/knowledge/{fid}/"] = [
                    FilesystemPermission(operations=["read"], paths=[parent_lit, parent_lit + "/"], mode="allow"),
                    FilesystemPermission(operations=["read"], paths=[lit, lit + "/", lit + "/**"], mode="allow"),
                ]
        return deny, readonly

    def writable_folders(self, ws: str, ws_path: Path) -> list[dict]:
        clean = re.sub(r"-[0-9a-f]{10,}$", "", ws_path.name) or ws_path.name
        return [
            {"id": "/workspace", "leaf": clean, "parent": t("this workspace"),
             "path": "/workspace/experience", "physical": str(ws_path / "experience")},
            *[
                {"id": f"/knowledge/{r['id']}", "leaf": (p := Path(r["path"])).name, "parent": str(p.parent),
                 "path": f"/knowledge/{r['id']}/experience", "physical": str(p / "experience")}
                for r in self.agent.files.folders(ws) if r["writable"]
            ],
        ]

    def _snapshot(self, bot: dict, exp_dir: Path, display: str, *, full: bool) -> dict:
        mode, folder = self.mode(bot), self.folder_virtual(bot)
        if not full:
            counts = self.exp_store.summary_counts_sync(exp_dir)
            return {"mode": mode, "folder": folder, "displayPath": display, **counts}
        lessons = self._load_lessons(exp_dir)
        ledger_md = self._read_text(exp_dir / "ledger.md")
        backups = self.list_backups(exp_dir)
        state = self._read_json(self.exp_store.state_path(exp_dir))
        return {
            "mode": mode,
            "folder": folder,
            "displayPath": display,
            "lessonsCount": len(lessons),
            "standingCount": min(STANDING_LIMIT, sum(1 for i in lessons if i.get("loaded"))),
            "ledgerCount": count_ledger_entries(ledger_md),
            "lastConsolidatedAt": state.get("lastConsolidatedAt"),
            "physicalPath": str(exp_dir),
            "lessonsMarkdown": self._read_text(exp_dir / "lessons.md"),
            "ledgerMarkdown": ledger_md,
            "logMarkdown": self._read_text(self._log_path(exp_dir)),
            "lessons": lessons,
            "backups": backups,
        }

    def summary_sync(self, ws: str, bot: dict, ws_path: Path | None) -> dict:
        mode, folder = self.mode(bot), self.folder_virtual(bot)
        empty = {"mode": mode, "folder": folder, "displayPath": folder + "/experience",
                 "lessonsCount": 0, "standingCount": 0, "ledgerCount": 0, "backupsCount": 0, "lastConsolidatedAt": None}
        if mode == "off" or ws_path is None:
            return empty
        try:
            exp_dir, display = self.resolve_folder_sync(ws, folder, ws_path)
        except ContractError:
            return empty
        return self._snapshot(bot, exp_dir, display, full=False)

    async def summary(self, ws: str, bot: dict, ws_path: Path | None) -> dict:
        """Async stat-cached summary for Bot list projection (all disk I/O off event loop)."""
        mode, folder = self.mode(bot), self.folder_virtual(bot)
        empty = {"mode": mode, "folder": folder, "displayPath": folder + "/experience",
                 "lessonsCount": 0, "standingCount": 0, "ledgerCount": 0, "backupsCount": 0, "lastConsolidatedAt": None}
        if mode == "off" or ws_path is None:
            return empty
        try:
            exp_dir, display = self.resolve_folder_sync(ws, folder, ws_path)
        except ContractError:
            return empty
        counts = await asyncio.to_thread(self.exp_store.summary_counts_sync, exp_dir)
        return {"mode": mode, "folder": folder, "displayPath": display, **counts}

    async def read(self, ws: str, bot_id: str) -> dict:
        bot = self.bots.entry(ws, bot_id, "bot")
        exp_dir, display = await self.resolve_dir(ws, bot)
        return await asyncio.to_thread(self._snapshot, bot, exp_dir, display, full=True)

    async def save_file(self, ws: str, bot_id: str, file_kind: str, content: str) -> dict:
        if file_kind not in {"lessons", "ledger"} or not isinstance(content, str):
            raise ContractError("invalid_input", t("Choose lessons or ledger to save"))
        exp_dir, _ = await self.resolve_dir(ws, self.bots.entry(ws, bot_id, "bot"))

        def write():
            exp_dir.mkdir(parents=True, exist_ok=True)
            write_atomic(exp_dir / f"{file_kind}.md", content.encode("utf-8"))
            if file_kind == "lessons":
                parsed = self._load_lessons(exp_dir)
                # Preserve existing occurrence metadata if non-empty manual Markdown yields 0 structured lessons.
                if parsed or not content.strip():
                    self._write_json(self._lessons_meta_path(exp_dir), {"version": 1, "lessons": parsed})
            self._mark_updated(exp_dir, time.time())

        await self._run_locked(exp_dir, write)
        self.bots.changed(ws)
        return await self.read(ws, bot_id)

    async def wake_prompt_section(self, conversation: dict) -> str:
        bot = self.bots.profile(conversation) if conversation.get("botId") else None
        if not bot or self.mode(bot) == "off":
            return ""
        try:
            exp_dir, display = await self.resolve_dir(conversation["workspaceId"], bot)
        except ContractError as exc:
            log.warning("Bot %s experience folder unavailable; degrading quietly: %s", bot["id"], exc)
            return ""
        standing = await asyncio.to_thread(lambda: [i for i in self._load_lessons(exp_dir) if i.get("loaded")][:STANDING_LIMIT])
        lines = [
            f"Experience (experimental, mode={self.mode(bot)}, folder={display}):",
            "Write NOTHING for routine chat, quote lookups, or daily briefs.",
            "Only after completing a real experiment/backtest comparison or fixing a bug, append one concise "
            "natural-language summary (what was tested, outcome, run links) via experience_record_ledger.",
            "Only when you hit a real pitfall, receive a direct user correction, or verify a counterintuitive "
            "pattern, record a pending lesson via experience_record_lesson (never edit skills, memory, or "
            f"experience files directly). Read existing L-xxx entries in {display}/lessons.md first: pass "
            "lesson_id to merge synonymous lessons and increment count, or mark refuted lessons "
            "contradicted/superseded to remove them from standing.",
        ]
        if standing:
            lines.append(f"Always-loaded standing lessons ({len(standing)} / {STANDING_LIMIT}):")
            lines.extend(f"- {i['id']}: {i['text']}" + (f" [when: {i['when']}]" if i.get("when") else "") for i in standing)
        return "\n".join(lines)

    def extract_turn_facts(self, turn_id: str) -> dict:
        metrics, run_links = [], []
        for (raw,) in self.db.execute(
            "SELECT value FROM cards WHERE turn_id=? AND json_extract(value,'$.type')='summary' ORDER BY rowid", (turn_id,)
        ):
            card = json.loads(raw)
            title = card.get("title", "")
            if ref := (card.get("openTarget") or {}).get("objectId") or card.get("subtitle") or title:
                run_links.append(f"{title} ({ref})" if title and title != ref else str(ref))
            for num in card.get("keyNumbers", []):
                if num.get("label") and (val := " ".join(p for p in (str(num.get("value", "")), str(num.get("unit", ""))) if p)):
                    metrics.append(f"{num['label']} {val}")
        return {"metrics": metrics, "runLinks": run_links}

    def append_ledger_sync(
        self, exp_dir: Path, *, bot_id: str, turn_id: str | None, run_label: str, hypothesis: str,
        done: str, result: str, event: str = "work", metrics: list[str] | None = None,
        run_links: list[str] | None = None, now: float | None = None, entry_key: str | None = None,
    ) -> dict:
        """Append one immutable factual entry to ``ledger.md`` (supports multiple entries per turn)."""
        ts = time.time() if now is None else now
        dedup_key = (
            f"key:{entry_key}" if entry_key else
            "entry:" + hashlib.sha256(encode([turn_id, run_label.strip(), norm(hypothesis), norm(done), norm(result)]).encode()).hexdigest()[:24]
            if turn_id else None
        )
        with self._locked(exp_dir):
            exp_dir.mkdir(parents=True, exist_ok=True)
            state_path = self.exp_store.state_path(exp_dir)
            state = self._read_json(state_path)
            recorded = list(state.get("recordedEntries", []))
            if dedup_key and dedup_key in recorded:
                return {"appended": False, "reason": "already_recorded"}
            ledger_path = exp_dir / "ledger.md"
            existing = self._read_text(ledger_path)
            block = format_ledger_block(ts, run_label, hypothesis, done, result, metrics, run_links)
            final = ("# Research Ledger\n\n" + block) if not existing.strip() else (existing + ("\n" if existing.endswith("\n") else "\n\n") + block)
            write_atomic(ledger_path, final.encode("utf-8"))
            state["lastNoteAt"] = ts
            state["recordsSinceConsolidation"] = int(state.get("recordsSinceConsolidation", 0)) + 1
            if dedup_key:
                state["recordedEntries"] = [*recorded, dedup_key][-500:]
            self.exp_store.refresh_summary_cache(exp_dir, ledger_count=count_ledger_entries(final), state=state)
            return {"appended": True, "id": "led_" + uuid4().hex[:10], "run": run_label}

    async def record_ledger(
        self, ws: str, bot: dict, *, turn_id: str | None, hypothesis: str, done: str, result: str,
        event: str = "work", run_label: str | None = None, turn: dict | None = None,
        now: float | None = None, entry_key: str | None = None,
    ) -> dict:
        if self.mode(bot) == "off":
            raise ContractError("permission_denied", t("Experience is turned off for this bot"))
        exp_dir, _ = await self.resolve_dir(ws, bot)
        facts = self.extract_turn_facts(turn_id) if turn_id else {"metrics": [], "runLinks": []}
        label = run_label or (facts["runLinks"][0] if facts["runLinks"] else (f"turn {turn_id[:8]}" if turn_id else "run"))
        async with self.exp_store.async_lock(exp_dir):
            saved = await asyncio.to_thread(
                self.append_ledger_sync, exp_dir, bot_id=bot["id"], turn_id=turn_id, run_label=label,
                hypothesis=hypothesis, done=done, result=result, event=event,
                metrics=facts["metrics"], run_links=facts["runLinks"], now=now, entry_key=entry_key,
            )
        if saved.get("appended"):
            if turn is not None:
                card_id = "exp_note_ledger_" + uuid4().hex[:10]
                self.agent.runtime_card(turn, {"id": card_id, "type": "experience_note", "botId": bot["id"], "file": "ledger", "label": label})
                saved["cardId"] = card_id
            self.bots.changed(ws)
        return saved

    async def record_lesson(
        self, ws: str, bot: dict, *, text: str, when: str, task_id: str, run_id: str = "",
        source: str = "", state: str = "pending", lesson_id: str | None = None, note: str = "",
        supersedes_id: str | None = None, turn: dict | None = None, now: float | None = None,
    ) -> dict:
        mode = self.mode(bot)
        if mode == "off":
            raise ContractError("permission_denied", t("Experience is turned off for this bot"))
        if state not in VALID_STATES:
            raise ContractError("invalid_input", t("Choose pending, verified, contradicted, superseded or stale"))
        if not text.strip():
            raise ContractError("invalid_input", t("Enter a lesson"))
        ts = time.time() if now is None else now
        exp_dir, display = await self.resolve_dir(ws, bot)
        auto_promote = mode == "auto" or (
            mode == "ask" and turn is not None and self.agent.permissions.allows(
                self.agent.permission_owner(self.agent.execution_conversation(turn)),
                EXPERIENCE_PROMOTE_ACTION, {"risks": ["write"]},
            )
        )

        def update_file():
            exp_dir.mkdir(parents=True, exist_ok=True)
            lessons = self._load_lessons(exp_dir)
            outcome = upsert_lesson(
                lessons, bot_id=bot["id"], text=text, when=when, task_id=task_id, run_id=run_id,
                source=source, state=state, lesson_id=lesson_id, note=note, supersedes_id=supersedes_id,
                ts=ts, auto_promote=auto_promote,
            )
            self._save_lessons(exp_dir, lessons, ts)
            self._mark_updated(exp_dir, ts, count_record=True)
            return outcome

        entry, times, tasks, standing, candidate, promoted = await self._run_locked(exp_dir, update_file)
        res = {
            "lesson": entry, "timesIn30Days": times, "tasksIn30Days": tasks,
            "standingCount": standing, "standingLimit": STANDING_LIMIT, "promoted": promoted, "approvalRequested": False,
        }
        if turn is not None:
            if promoted:
                res["cardId"] = "exp_promote_" + uuid4().hex
                self.agent.runtime_card(turn, {
                    "id": res["cardId"], "type": "experience_promoted", "botId": bot["id"],
                    "lessonId": entry["id"], "text": entry["text"], "folder": self.folder_virtual(bot), "undone": False,
                })
            elif candidate and mode == "ask":
                row = self.db.execute(
                    "SELECT a.value FROM approvals a JOIN conversations c ON a.conversation=c.id "
                    "WHERE c.workspace=? AND a.state='waiting' AND json_extract(a.value,'$.action')=? "
                    "AND json_extract(a.value,'$.input.botId')=? AND json_extract(a.value,'$.input.lessonId')=? "
                    "ORDER BY a.rowid DESC LIMIT 1",
                    (ws, EXPERIENCE_PROMOTE_ACTION, bot["id"], entry["id"]),
                ).fetchone()
                if row:
                    res.update(approvalRequested=True, approvalId=json.loads(row[0])["id"], deduplicated=True)
                else:
                    evidence = t("{times} times in 30 days, across {tasks} tasks ({runs})",
                                 times=times, tasks=tasks, runs=", ".join(entry.get("runs", [])[-5:]))
                    approval = self.store.request_approval(
                        turn["id"], f"exp_promote_{entry['id']}_{uuid4().hex[:8]}", f"exp_promote_{entry['id']}",
                        EXPERIENCE_PROMOTE_ACTION,
                        {"botId": bot["id"], "lessonId": entry["id"], "text": entry["text"], "when": entry.get("when", ""),
                         "evidence": evidence, "standing": f"{standing} / {STANDING_LIMIT}", "target": f"{display}/lessons.md"},
                        {"risks": ["write"]}, pause_turn=False,
                    )
                    res.update(approvalRequested=True, approvalId=approval["id"])
            else:
                res["cardId"] = "exp_note_lesson_" + uuid4().hex[:10]
                self.agent.runtime_card(turn, {"id": res["cardId"], "type": "experience_note", "botId": bot["id"],
                                               "file": "lessons", "lessonId": entry["id"], "label": entry["text"]})
        self.bots.changed(ws)
        return res

    async def set_standing(
        self, ws: str, bot_id: str, lesson_id: str, *, loaded: bool, now: float | None = None,
        restore_state: str | None = None,
    ) -> dict:
        if restore_state is not None and restore_state not in VALID_STATES:
            raise ContractError("invalid_input", t("Choose pending, verified, contradicted, superseded or stale"))
        exp_dir, _ = await self.resolve_dir(ws, self.bots.entry(ws, bot_id, "bot"))
        ts = time.time() if now is None else now

        def apply():
            lessons = self._load_lessons(exp_dir)
            if (target := next((i for i in lessons if i["id"] == lesson_id), None)) is None:
                raise ContractError("not_found", t("This lesson is unavailable"))
            if loaded and sum(1 for i in lessons if i.get("loaded") and i["id"] != lesson_id) >= STANDING_LIMIT:
                raise ContractError("conflict", t("At most {limit} lessons can be always loaded", limit=STANDING_LIMIT))
            previous_loaded = bool(target.get("loaded"))
            previous_state = str(target.get("state") or "pending")
            target["loaded"] = loaded
            if restore_state is not None:
                target["state"] = restore_state
            elif loaded and target.get("state") == "pending":
                target["state"] = "verified"
            self._save_lessons(exp_dir, lessons, ts)
            self._mark_updated(exp_dir, ts)
            return target, sum(1 for i in lessons if i.get("loaded")), previous_loaded, previous_state

        target, standing, previous_loaded, previous_state = await self._run_locked(exp_dir, apply)
        self.bots.changed(ws)
        return {
            "lesson": target,
            "standingCount": standing,
            "previousLoaded": previous_loaded,
            "previousState": previous_state,
        }

    async def decide_promotion(self, current: dict, workspace: str, version: int, decision: str, reason: str = "") -> dict:
        if decision not in {"allow", "allow_conversation", "deny"}:
            raise ContractError("invalid_input", t("Choose allow, allow_conversation or deny"))
        approval_id = current["id"]
        async with self._approval_lock(approval_id):
            fresh = self.store.approval(approval_id, workspace)
            if fresh["state"] != "waiting" or fresh["version"] != version:
                raise ContractError("conflict", t("This approval is no longer waiting"))
            payload = fresh["input"]
            applied, previous_loaded, previous_state = False, False, None
            if decision in {"allow", "allow_conversation"}:
                res = await self.set_standing(workspace, payload["botId"], payload["lessonId"], loaded=True)
                applied = True
                previous_loaded = bool(res.get("previousLoaded"))
                previous_state = res.get("previousState")
            try:
                with self.store.transaction():
                    approval = self.store.decide(approval_id, workspace, version, decision, reason)
                    if decision == "allow_conversation":
                        conv = self.store.conversation(approval["conversationId"], workspace)
                        self.agent.permissions.remember({**approval, "conversationId": self.agent.permission_owner(conv)})
            except BaseException as exc:
                # Never roll back lessons.md if another writer already committed an allow decision on this approval.
                should_rollback = applied and (not previous_loaded or previous_state != "verified")
                if should_rollback and isinstance(exc, ContractError) and exc.code == "conflict":
                    try:
                        latest = self.store.approval(approval_id, workspace)
                        if latest["state"] in {"allowed", "consumed"}:
                            should_rollback = False
                    except ContractError:
                        should_rollback = False
                if should_rollback:
                    try:
                        await self.set_standing(
                            workspace, payload["botId"], payload["lessonId"],
                            loaded=previous_loaded, restore_state=previous_state,
                        )
                    except (ContractError, OSError) as rb_exc:
                        log.warning("Failed to roll back standing lesson %s: %s", payload["lessonId"], rb_exc)
                raise
            self.bots.changed(workspace)
            return approval

    async def undo_promotion_card(self, turn: dict, card: dict, *, redo: bool) -> dict:
        result = await self.set_standing(turn["workspaceId"], card["botId"], card["lessonId"], loaded=redo)
        self.agent.runtime_card(turn, {**card, "undone": not redo})
        return result

    async def copy_workspace_state(self, source: str, copy_ws: str) -> None:
        try:
            src_ws = Path(await self.agent.ctx.platform.workspace_folder(source))
            dst_ws = Path(await self.agent.ctx.platform.workspace_folder(copy_ws))
        except ContractError:
            return
        if src_ws.resolve() == dst_ws.resolve():
            return
        await asyncio.to_thread(self.exp_store.copy_state_sync, src_ws / "experience", dst_ws / "experience")

    async def delete_workspace_state(self, workspace: str) -> None:
        try:
            ws_path = Path(await self.agent.ctx.platform.workspace_folder(workspace))
        except ContractError:
            return
        exp_dir = ws_path / "experience"
        async with self.exp_store.async_lock(exp_dir):
            await asyncio.to_thread(self.exp_store.delete_state_sync, exp_dir)
        self.exp_store.drop_async_lock(exp_dir)
        key = str(exp_dir.resolve())
        consolidate_lock = self._consolidate_locks.get(key)
        if consolidate_lock is not None and not consolidate_lock.locked():
            self._consolidate_locks.pop(key, None)

    def _bot_activity(self, ws: str, bot_id: str) -> tuple[bool, float | None]:
        active = self.db.execute(
            "SELECT 1 FROM bot_wakes w LEFT JOIN turns t ON w.turn_id=t.id "
            "WHERE w.workspace=? AND w.bot=? AND (w.result IS NULL OR t.state IN ('queued','running','stopping')) LIMIT 1",
            (ws, bot_id),
        ).fetchone() is not None
        row = self.db.execute(
            "SELECT MAX(COALESCE(json_extract(t.value,'$.finishedAt'), w.queued)) "
            "FROM bot_wakes w LEFT JOIN turns t ON w.turn_id=t.id WHERE w.workspace=? AND w.bot=?",
            (ws, bot_id),
        ).fetchone()
        return active, (float(row[0]) if row and row[0] is not None else None)

    def _should_consolidate_files(self, exp_dir: Path, last_bot: float | None, ts: float, idle_s: int, min_rec: int) -> bool:
        if not (exp_dir / "lessons.md").is_file() or not self._load_lessons(exp_dir):
            return False
        state = self._read_json(self.exp_store.state_path(exp_dir))
        if int(state.get("recordsSinceConsolidation", 0)) < min_rec or state.get("lastLessonsDigest") == self._lessons_digest(exp_dir):
            return False
        last = max((v for v in (last_bot, state.get("lastNoteAt")) if v is not None), default=None)
        return last is not None and (ts - last) >= idle_s

    def _idle_folder_context(self, ws: str, bots_in_folder: list[dict], ws_path: Path) -> tuple[dict, Path, float | None] | None:
        candidates = [b for b in bots_in_folder if self.mode(b) != "off" and not b.get("paused")]
        stats = [self._bot_activity(ws, b["id"]) for b in candidates]
        if not candidates or any(active for active, _ in stats):
            return None
        try:
            exp_dir, _ = self.resolve_folder_sync(ws, self.folder_virtual(candidates[0]), ws_path)
        except ContractError:
            return None
        return candidates[0], exp_dir, max((at for _, at in stats if at is not None), default=None)

    def should_consolidate_sync(
        self, ws: str, bot: dict, ws_path: Path, *, now: float | None = None,
        idle_seconds: int = CONSOLIDATION_IDLE_SECONDS, min_records: int = CONSOLIDATION_MIN_NEW_RECORDS,
    ) -> bool:
        ctx = self._idle_folder_context(ws, [bot], ws_path)
        return ctx is not None and self._should_consolidate_files(ctx[1], ctx[2], time.time() if now is None else now, idle_seconds, min_records)

    async def should_consolidate(
        self, ws: str, bots_in_folder: list[dict], ws_path: Path, *, now: float | None = None,
        idle_seconds: int = CONSOLIDATION_IDLE_SECONDS, min_records: int = CONSOLIDATION_MIN_NEW_RECORDS,
    ) -> dict | None:
        """Async check: DB queries on event loop, all file I/O and SHA-256 in worker thread."""
        ctx = self._idle_folder_context(ws, bots_in_folder, ws_path)
        if ctx is None:
            return None
        chosen, exp_dir, last = ctx
        ts = time.time() if now is None else now
        return chosen if await asyncio.to_thread(self._should_consolidate_files, exp_dir, last, ts, idle_seconds, min_records) else None

    async def _semantic_consolidation_plan(self, ws: str, bot: dict, lessons: list[dict], ts: float) -> dict | None:
        if not (model_id := bot.get("model")) or not lessons:
            return None
        try:
            self.agent.catalogue.resolve(model_id)
        except ContractError:
            return None
        compact = [
            {"id": i["id"], "text": i["text"], "when": i.get("when", ""), "state": i.get("state", "pending"),
             "loaded": bool(i.get("loaded")), "date": i.get("date", ""),
             "timesIn30Days": (rec := recurrence_30d(i, ts))[0], "tasksIn30Days": rec[1]}
            for i in lessons
        ]
        try:
            usage = UsageContext(workspace_id=ws, group_id=bot["id"], unattended=True)
            async with self.agent.model_runtime.model(model_id, require_tools=False, usage_context=usage) as lease:
                payload = json.dumps({"today": iso(ts), "lessons": compact}, ensure_ascii=False)
                resp = await lease.invoke([SystemMessage(CONSOLIDATION_SYSTEM_PROMPT), HumanMessage(payload)])
        except (ContractError, PROVIDER_ERRORS, IndexError, RuntimeError, OSError) as exc:
            log.warning("Bot %s semantic consolidation model call skipped: %s", bot["id"], _redact_url_creds(str(exc)))
            return None
        raw = resp.text if isinstance(getattr(resp, "text", None), str) else (resp.content if isinstance(getattr(resp, "content", None), str) else "")
        plan = extract_json_object(raw)
        return plan if plan and any(isinstance(plan.get(k), list) for k in ("merges", "updates", "demote")) else None

    async def consolidate(self, ws: str, bot_id: str, *, now: float | None = None, force: bool = False) -> dict:
        """Run semantic idle consolidation: backup on real changes, consolidate lessons.md, preserve concurrent writes."""
        bot = self.bots.entry(ws, bot_id, "bot")
        if self.mode(bot) == "off":
            raise ContractError("permission_denied", t("Experience is turned off for this bot"))
        exp_dir, _ = await self.resolve_dir(ws, bot)
        ts = time.time() if now is None else now

        def precheck():
            if not (exp_dir / "lessons.md").is_file() or not (lessons := self._load_lessons(exp_dir)):
                return "no_lessons", [], {}, 0
            state = self._read_json(self.exp_store.state_path(exp_dir))
            records = int(state.get("recordsSinceConsolidation", 0))
            if not force:
                if state.get("lastLessonsDigest") == self._lessons_digest(exp_dir):
                    return "no_new_notes", [], {}, 0
                if records < CONSOLIDATION_MIN_NEW_RECORDS:
                    return "too_few_records", [], {}, 0
            return None, lessons, {i["id"]: lesson_signature(i) for i in lessons}, records

        def apply_locked(plan, snap_sigs, snap_records):
            lessons_path, ledger_path = exp_dir / "lessons.md", exp_dir / "ledger.md"
            if not (lessons := self._load_lessons(exp_dir)):
                return {"ran": False, "reason": "no_lessons"}
            lessons_before, ledger_before = self._read_text(lessons_path), self._read_text(ledger_path)
            before_sigs = [(i["id"], lesson_signature(i)) for i in lessons]
            working = copy.deepcopy(lessons)
            merged_items, merged_count, stale, superseded = apply_consolidation_items(working, plan, snap_sigs, ts)
            after_sigs = [(i["id"], lesson_signature(i)) for i in merged_items]
            standing = sum(1 for i in merged_items if i.get("loaded"))
            state = self._read_json(self.exp_store.state_path(exp_dir))
            next_records = max(0, int(state.get("recordsSinceConsolidation", 0)) - snap_records)
            if before_sigs == after_sigs:
                self._update_state(
                    exp_dir,
                    recordsSinceConsolidation=next_records,
                    lastLessonsDigest=self._lessons_digest(exp_dir),
                )
                return {
                    "ran": False, "reason": "no_changes", "semanticModelUsed": plan is not None,
                    "merged": 0, "stale": 0, "superseded": 0,
                    "lessonsCount": len(merged_items), "standingCount": standing, "ledgerUntouched": True,
                }
            backup_id = self.exp_store.create_backup(exp_dir, bot["id"], ts, lessons_before, ledger_before)
            self._save_lessons(exp_dir, merged_items, ts)
            self._append_log(
                exp_dir,
                f"- {iso(ts, '%Y-%m-%d %H:%M')} · backup `{backup_id}` · merged {merged_count}, "
                f"stale {stale}, superseded/contradicted {superseded}, standing {standing}/{STANDING_LIMIT}\n",
            )
            next_state = {
                **state,
                "lastConsolidatedAt": ts,
                "lastBackupId": backup_id,
                "recordsSinceConsolidation": next_records,
                "lastLessonsDigest": self._lessons_digest(exp_dir),
            }
            self.exp_store.refresh_summary_cache(exp_dir, lessons=merged_items, state=next_state)
            return {
                "ran": True, "backupId": backup_id, "semanticModelUsed": plan is not None,
                "merged": merged_count, "stale": stale, "superseded": superseded,
                "lessonsCount": len(merged_items), "standingCount": standing,
                "ledgerUntouched": self._read_text(ledger_path) == ledger_before,
            }

        async with self._consolidate_locks.setdefault(str(exp_dir.resolve()), asyncio.Lock()):
            skip_reason, lessons, snap_sigs, snap_records = await self._run_locked(exp_dir, precheck)
            if skip_reason is not None:
                return {"ran": False, "reason": skip_reason}
            plan = await self._semantic_consolidation_plan(ws, bot, lessons, ts)
            result = await self._run_locked(exp_dir, lambda: apply_locked(plan, snap_sigs, snap_records))
        if result.get("ran"):
            self.bots.changed(ws)
        return result

    def rollback_sync(self, ws: str, bot: dict, ws_path: Path, backup_id: str | None = None) -> dict:
        exp_dir, _ = self.resolve_folder_sync(ws, self.folder_virtual(bot), ws_path)
        with self._locked(exp_dir):
            if not (backups := self.list_backups(exp_dir)):
                raise ContractError("not_found", t("No consolidation backup is available"))
            chosen = backups[0] if backup_id is None else next((b for b in backups if b["backupId"] == backup_id), None)
            if chosen is None:
                raise ContractError("not_found", t("This consolidation backup is unavailable"))
            bdir = self.exp_store.backups_dir(exp_dir) / chosen["backupId"]
            if not (bdir / "lessons.md").is_file():
                raise ContractError("not_found", t("The backup file is missing"))
            restored = (bdir / "lessons.md").read_bytes()
            restored_meta = (bdir / "lessons_meta.json").read_bytes() if (bdir / "lessons_meta.json").is_file() else None
            ts = time.time()
            current_lessons = self._read_text(exp_dir / "lessons.md")
            pre_backup_id = None
            if current_lessons and current_lessons.encode("utf-8") != restored:
                pre_backup_id = self.exp_store.create_backup(
                    exp_dir, bot["id"], ts, current_lessons, self._read_text(exp_dir / "ledger.md"),
                )
            exp_dir.mkdir(parents=True, exist_ok=True)
            write_atomic(exp_dir / "lessons.md", restored)
            if restored_meta is not None:
                self._state_dir(exp_dir).mkdir(parents=True, exist_ok=True)
                write_atomic(self._lessons_meta_path(exp_dir), restored_meta)
            else:
                self._lessons_meta_path(exp_dir).unlink(missing_ok=True)
            self._append_log(exp_dir, f"- {iso(ts, '%Y-%m-%d %H:%M')} · rolled back lessons.md to `{chosen['backupId']}`\n")
            lessons = self._load_lessons(exp_dir)
            cur_state = {**self._read_json(self.exp_store.state_path(exp_dir)), "lastLessonsDigest": self._lessons_digest(exp_dir)}
            self.exp_store.refresh_summary_cache(exp_dir, lessons=lessons, state=cur_state)
            result = {
                "rolledBackTo": chosen["backupId"],
                "lessonsCount": len(lessons),
                "standingCount": min(STANDING_LIMIT, sum(1 for i in lessons if i.get("loaded"))),
            }
            if pre_backup_id is not None:
                result["preRollbackBackupId"] = pre_backup_id
            return result

    async def rollback(self, ws: str, bot_id: str, backup_id: str | None = None) -> dict:
        bot = self.bots.entry(ws, bot_id, "bot")
        ws_path = Path(await self.agent.ctx.platform.workspace_folder(ws))
        exp_dir, _ = self.resolve_folder_sync(ws, self.folder_virtual(bot), ws_path)
        async with self.exp_store.async_lock(exp_dir):
            result = await asyncio.to_thread(self.rollback_sync, ws, bot, ws_path, backup_id)
        self.bots.changed(ws)
        return result
