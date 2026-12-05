"""Shared deterministic context trimming engine for idle auto-compact and runtime working-set.

Trims only old large ToolMessage outputs by writing the full output to
``<service.root>/files/<conv_id>/.agent/tool_outputs/<tool_call_id>.txt``
(virtual path ``/.agent/tool_outputs/<tool_call_id>.txt``) and replacing the
model-sent ToolMessage content with a deterministic constant short placeholder.
User messages, memory tool calls, and approval decisions are never trimmed.
The trim boundary is persisted in ``context_trim_boundaries`` so active turns
never shift the prefix or invalidate prompt caches. Zero extra model calls.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from talyx_sdk.atomic import write_atomic

from .store import encode

TOOL_OUTPUTS_REL = Path(".agent") / "tool_outputs"
MIN_TRIM_CHARS = 1200
PROTECTED_TOOL_NAMES = frozenset({"remember", "search_memory"})

# Default for runtime working-set trimming (no user toggle per build.md).
# Updated only if the 3v3 real-model benchmark shows lower USD cost and non-decreasing completion rate.
RUNTIME_WORKING_SET_ENABLED = False
WORKING_SET_TRIGGER_TOKENS = 16000
WORKING_SET_KEEP_RECENT_TOOLS = 2

_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_tool_call_filename(tool_call_id: str) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", str(tool_call_id or "")).strip()
    return cleaned or "tool_output"


def tool_output_virtual_path(tool_call_id: str) -> str:
    return f"/.agent/tool_outputs/{safe_tool_call_filename(tool_call_id)}.txt"


def tool_output_placeholder(tool_call_id: str) -> str:
    path = tool_output_virtual_path(tool_call_id)
    return f'[Tool output trimmed. Read full output with read_file("{path}").]'


def extract_tool_text(content) -> str | None:
    """Return plain text from ToolMessage.content, or None if it contains non-text blocks (e.g. images)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                return None
        return "\n".join(parts)
    return None


def _is_approval_payload(raw_text: str) -> bool:
    stripped = raw_text.lstrip()
    if not stripped.startswith("{"):
        return False
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    approval = parsed.get("approval")
    return isinstance(approval, dict) and ("decision" in approval or "whatHappened" in approval)


class ContextTrimmer:
    """Persistent boundary-locked trimming of old large ToolMessage outputs."""

    def __init__(
        self,
        service,
        turn,
        *,
        min_chars: int = MIN_TRIM_CHARS,
        working_set_enabled: bool | None = None,
        working_set_trigger_tokens: int = WORKING_SET_TRIGGER_TOKENS,
        working_set_keep_recent_tools: int = WORKING_SET_KEEP_RECENT_TOOLS,
    ):
        self.service = service
        self.store = service.store
        self.db = service.store.db
        self.turn = turn
        self.conversation_id = turn["conversationId"]
        self.min_chars = min_chars
        if working_set_enabled is None:
            override = getattr(service, "runtime_working_set_override", None)
            self.working_set_enabled = RUNTIME_WORKING_SET_ENABLED if override is None else bool(override)
        else:
            self.working_set_enabled = bool(working_set_enabled)
        self.working_set_trigger_tokens = working_set_trigger_tokens
        self.working_set_keep_recent_tools = working_set_keep_recent_tools

    def load_boundary(self) -> dict | None:
        row = self.db.execute(
            "SELECT boundary_index, boundary_message_id, trimmed_tool_calls, turn_id, updated_at "
            "FROM context_trim_boundaries WHERE conversation=?",
            (self.conversation_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "boundaryIndex": row["boundary_index"],
            "boundaryMessageId": row["boundary_message_id"],
            "trimmedToolCalls": json.loads(row["trimmed_tool_calls"]),
            "turnId": row["turn_id"],
            "updatedAt": row["updated_at"],
        }

    def save_boundary(
        self,
        boundary_index: int,
        boundary_message_id: str | None,
        trimmed_tool_calls: list[str],
        turn_id: str,
        updated_at: float,
    ) -> None:
        with self.store.transaction():
            self.db.execute(
                "INSERT OR REPLACE INTO context_trim_boundaries "
                "(conversation, boundary_index, boundary_message_id, trimmed_tool_calls, turn_id, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    self.conversation_id,
                    boundary_index,
                    boundary_message_id,
                    encode(trimmed_tool_calls),
                    turn_id,
                    updated_at,
                ),
            )

    def _approved_tool_call_ids(self) -> set[str]:
        rows = self.db.execute(
            "SELECT tool_call FROM approvals WHERE conversation=?",
            (self.conversation_id,),
        ).fetchall()
        return {row[0] for row in rows if row[0]}

    def _last_activity_at(self) -> float | None:
        row = self.db.execute(
            "SELECT MAX(COALESCE(json_extract(value, '$.finishedAt'), created)) "
            "FROM turns WHERE conversation=? AND id!=?",
            (self.conversation_id, self.turn["id"]),
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def _current_turn_cutoff(self, messages) -> int:
        """Index of the first message belonging to the current turn (all indices before it are prior turns)."""
        target_id = self.turn.get("messageId")
        if target_id:
            for index, msg in enumerate(messages):
                if getattr(msg, "id", None) == target_id:
                    return index
        for index in range(len(messages) - 1, -1, -1):
            msg = messages[index]
            if isinstance(msg, HumanMessage) and not str(getattr(msg, "id", "") or "").startswith("materials_"):
                return index
        return 0

    def _working_set_cutoff(self, messages) -> int:
        tool_indices = [idx for idx, msg in enumerate(messages) if isinstance(msg, ToolMessage)]
        if len(tool_indices) <= self.working_set_keep_recent_tools:
            return 0
        keep_from = tool_indices[-self.working_set_keep_recent_tools]
        last_ai = next(
            (idx for idx in range(len(messages) - 1, -1, -1) if isinstance(messages[idx], AIMessage)),
            None,
        )
        if last_ai is None:
            return 0
        return min(keep_from, last_ai)

    def _eligible_entries(self, messages, cutoff: int, already_trimmed: set[str]) -> list[tuple[str, str]]:
        approved_ids = self._approved_tool_call_ids()
        entries: list[tuple[str, str]] = []
        for index in range(min(cutoff, len(messages))):
            msg = messages[index]
            if not isinstance(msg, ToolMessage):
                continue
            tool_call_id = getattr(msg, "tool_call_id", None)
            if not tool_call_id or tool_call_id in already_trimmed:
                continue
            if getattr(msg, "name", None) in PROTECTED_TOOL_NAMES:
                continue
            if tool_call_id in approved_ids:
                continue
            raw_text = extract_tool_text(msg.content)
            if raw_text is None or len(raw_text) < self.min_chars:
                continue
            if raw_text == tool_output_placeholder(tool_call_id):
                continue
            if _is_approval_payload(raw_text):
                continue
            entries.append((tool_call_id, raw_text))
        return entries

    def _write_outputs(self, entries: list[tuple[str, str]]) -> None:
        out_dir = self.service.root / "files" / self.conversation_id / TOOL_OUTPUTS_REL
        out_dir.mkdir(parents=True, exist_ok=True)
        for tool_call_id, raw_text in entries:
            dest = out_dir / f"{safe_tool_call_filename(tool_call_id)}.txt"
            if not dest.exists():
                write_atomic(dest, raw_text.encode("utf-8"))

    async def maybe_advance(self, messages, *, now: float | None = None) -> bool:
        """Advance the persisted trim boundary if idle threshold or runtime working-set triggers.

        Never shifts the boundary during active turns below idle threshold (when working-set is off).
        """
        current_time = time.time() if now is None else now
        owner = self.service.execution_conversation(self.turn)
        settings = self.store.defaults(self.turn["workspaceId"], kind=owner.get("kind", "chat"))
        boundary = self.load_boundary()
        existing_ids = list(boundary["trimmedToolCalls"]) if boundary else []
        already_trimmed = set(existing_ids)

        cutoff = 0
        triggered = False

        # Trigger 1: Idle auto-compact (user setting, default off; locks boundary once woken for this turn)
        if settings.get("idleCompact"):
            already_handled_turn = boundary is not None and boundary.get("turnId") == self.turn["id"]
            if not already_handled_turn:
                last_active = self._last_activity_at()
                if last_active is not None:
                    if boundary is not None and boundary["updatedAt"] > last_active:
                        last_active = boundary["updatedAt"]
                    idle_seconds = max(1, int(settings.get("idleCompactMinutes", 60))) * 60
                    if current_time - last_active >= idle_seconds:
                        cutoff = max(cutoff, self._current_turn_cutoff(messages))
                        triggered = True

        # Trigger 2: Runtime working-set (internal, no user toggle)
        if self.working_set_enabled:
            applied = self._apply_with_ids(messages, already_trimmed)
            estimated = await asyncio.to_thread(count_tokens_approximately, applied)
            if estimated >= self.working_set_trigger_tokens:
                ws_cutoff = self._working_set_cutoff(messages)
                if ws_cutoff > cutoff:
                    cutoff = ws_cutoff
                    triggered = True

        if not triggered or cutoff <= 0:
            return False

        prev_index = 0
        if boundary is not None:
            prev_msg_id = boundary.get("boundaryMessageId")
            if prev_msg_id:
                found = next(
                    (idx + 1 for idx, msg in enumerate(messages) if getattr(msg, "id", None) == prev_msg_id),
                    None,
                )
                prev_index = found if found is not None else 0
            elif boundary["boundaryIndex"] <= len(messages):
                prev_index = boundary["boundaryIndex"]

        final_index = min(max(cutoff, prev_index), len(messages))
        boundary_msg_id = getattr(messages[final_index - 1], "id", None) if 0 < final_index <= len(messages) else None

        entries = self._eligible_entries(messages, cutoff, already_trimmed)
        if not entries:
            if (
                boundary is None
                or final_index != boundary["boundaryIndex"]
                or boundary.get("boundaryMessageId") != boundary_msg_id
                or boundary.get("turnId") != self.turn["id"]
            ):
                self.save_boundary(final_index, boundary_msg_id, existing_ids, self.turn["id"], current_time)
            return False

        await asyncio.to_thread(self._write_outputs, entries)
        updated_ids = [*existing_ids, *(tool_call_id for tool_call_id, _ in entries)]
        self.save_boundary(final_index, boundary_msg_id, updated_ids, self.turn["id"], current_time)
        return True

    @staticmethod
    def _apply_with_ids(messages, trimmed_ids: set[str]):
        if not trimmed_ids:
            return list(messages)
        result = []
        for msg in messages:
            if isinstance(msg, ToolMessage) and getattr(msg, "tool_call_id", None) in trimmed_ids:
                result.append(msg.model_copy(update={"content": tool_output_placeholder(msg.tool_call_id)}))
            else:
                result.append(msg)
        return result

    def apply(self, messages):
        """Deterministically apply the persisted trim boundary without shifting it."""
        boundary = self.load_boundary()
        if boundary is None or not boundary["trimmedToolCalls"]:
            return list(messages)
        return self._apply_with_ids(messages, set(boundary["trimmedToolCalls"]))
