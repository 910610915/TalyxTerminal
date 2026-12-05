"""Continue a chat from one of its saved message boundaries."""

import asyncio
import json
import shutil
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph.message import add_messages
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import checkpoints
from .store import encode


def _has_unanswered_tool_calls(messages) -> bool:
    """Return True when any AIMessage tool call has no subsequent ToolMessage."""
    if not messages:
        return False
    answered = {
        getattr(msg, "tool_call_id", None)
        for msg in messages
        if isinstance(msg, ToolMessage) and getattr(msg, "tool_call_id", None)
    }
    for msg in messages:
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            for call in msg.tool_calls:
                call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
                if call_id and call_id not in answered:
                    return True
    return False


def _checkpoint_is_dirty(item) -> bool:
    """Return True when a LangGraph checkpoint has dangling interrupts or unanswered tool calls."""
    if item is None:
        return False
    for write in item.pending_writes or []:
        if len(write) >= 2 and write[1] == "__interrupt__":
            return True
    values = item.checkpoint.get("channel_values") or {}
    return _has_unanswered_tool_calls(values.get("messages"))


class History:
    def __init__(self, service):
        self.service, self.store, self.db = service, service.store, service.store.db
        self.db.execute("CREATE TABLE IF NOT EXISTS graph_branches "
                        "(thread TEXT PRIMARY KEY, conversation TEXT NOT NULL)")

    def thread(self, conversation):
        row = self.db.execute("SELECT thread FROM graph_branches WHERE conversation=? ORDER BY rowid DESC LIMIT 1",
                              (conversation,)).fetchone()
        return row[0] if row else conversation

    async def checkpoint(self, conversation):
        point = await self.service.engine.checkpointer.aget_tuple(checkpoints.config(self.thread(conversation)))
        return point.checkpoint["id"] if point else None

    async def rewind_to_checkpoint(self, cid, checkpoint_id):
        """Switch a conversation onto a fresh graph branch at ``checkpoint_id`` (or empty if None)."""
        dest = uuid4().hex
        saver = self.service.engine.checkpointer
        if checkpoint_id is not None:
            try:
                await checkpoints.copy_thread(saver, self.thread(cid), dest, checkpoint_id)
            except ContractError as error:
                if error.code != "not_found":
                    raise
        with self.store.transaction():
            self.db.execute("INSERT INTO graph_branches VALUES (?,?)", (dest, cid))
        return dest

    async def ensure_clean_head(self, cid):
        """Rewind away any dangling tool calls or unresolved interrupts left by a stopped/failed turn."""
        saver = self.service.engine.checkpointer
        head = await saver.aget_tuple(checkpoints.config(self.thread(cid)))
        if not _checkpoint_is_dirty(head):
            return False
        cursor = head
        clean_id = None
        while cursor is not None and cursor.parent_config:
            parent = await saver.aget_tuple(cursor.parent_config)
            if parent is None:
                break
            if not _checkpoint_is_dirty(parent):
                clean_id = parent.checkpoint["id"]
                break
            cursor = parent
        await self.rewind_to_checkpoint(cid, clean_id)
        return True

    def boundary(self, cid, workspace, item, role):
        conversation = self.store.conversation(cid, workspace)
        if conversation.get("kind", "chat") != "chat" or self.store.active(cid):
            raise ContractError("conflict", t("Choose a finished chat before changing its history"))
        row = self.db.execute("SELECT turn_id,value FROM cards WHERE id=? AND conversation=?", (item, cid)).fetchone()
        if row is None:
            raise ContractError("not_found", t("This message is unavailable"))
        card = json.loads(row["value"])
        if card.get("role") != role or "checkpointId" not in card:
            raise ContractError("invalid_input", t("This message has no saved boundary for this operation"))
        event = self.db.execute("SELECT MIN(seq) FROM events WHERE conversation=? AND json_extract(value,'$.type')='card' "
                                "AND json_extract(value,'$.payload.id')=?", (cid, item)).fetchone()[0]
        return conversation, row["turn_id"], card, event

    def cards_at(self, cid, seq):
        rows = self.db.execute("SELECT value FROM events WHERE conversation=? AND seq<=? "
                               "AND json_extract(value,'$.type')='card' ORDER BY seq", (cid, seq))
        cards = {}
        for row in rows:
            event = json.loads(row[0])
            card = event["payload"]
            cards[card["id"]] = (event["turnId"] or "", card)
        return cards

    def copy_answer(self, saved, conversation, turn):
        refs = []
        for source in saved.get("references", []):
            ref = {**source, "id": uuid4().hex}
            self.db.execute("INSERT INTO references_data VALUES (?,?,?,?)", (ref["id"], conversation, turn, encode(ref)))
            saved["text"] = saved["text"].replace("[[ref:" + source["id"] + "]]", "[[ref:" + ref["id"] + "]]")
            refs.append(ref)
        saved["references"] = refs

    def copy_child(self, saved, source_id, conversation, turn):
        source = self.service.children.read(source_id)
        child_id = saved["id"]
        cursor = 0
        for row in self.db.execute("SELECT card_id,value FROM child_details WHERE child=? AND seq<=? ORDER BY seq",
                                   (source_id, saved["detailCursor"])).fetchall():
            detail = {**json.loads(row["value"]), "childRunId": child_id}
            cursor = self.db.execute("INSERT INTO child_details(child,card_id,value) VALUES (?,?,?)",
                                     (child_id, row["card_id"], encode(detail))).lastrowid
        saved.update(conversationId=conversation, turnId=turn, detailCursor=cursor)
        child = {**source, **saved}
        self.db.execute("INSERT INTO child_runs VALUES (?,?,?,?)", (child_id, conversation, turn, encode(child)))

    async def _thread_messages(self, target_thread):
        saver = self.service.engine.checkpointer
        item = await saver.aget_tuple(checkpoints.config(target_thread))
        if item is None:
            return []
        chain = []
        while item is not None:
            chain.append(item)
            if "messages" in (item.checkpoint.get("channel_values") or {}):
                break
            item = await saver.aget_tuple(item.parent_config) if item.parent_config else None
        messages = []
        for step in reversed(chain):
            snap = (step.checkpoint.get("channel_values") or {}).get("messages")
            if isinstance(snap, list):
                messages = list(snap)
            for _task, channel, payload in step.pending_writes or []:
                if channel == "messages" and payload is not None:
                    messages = add_messages(messages, payload)
        return messages

    async def _clamped_trim_boundary(self, cid, target_thread):
        row = self.db.execute(
            "SELECT boundary_index, boundary_message_id, trimmed_tool_calls, updated_at "
            "FROM context_trim_boundaries WHERE conversation=?",
            (cid,),
        ).fetchone()
        if row is None or target_thread is None:
            return None
        messages = await self._thread_messages(target_thread)
        if not messages:
            return None
        boundary_id = row["boundary_message_id"]
        resolved_index: int | None = None
        if boundary_id:
            for idx, msg in enumerate(messages):
                if getattr(msg, "id", None) == boundary_id:
                    resolved_index = idx + 1
                    break
        stored_trimmed = json.loads(row["trimmed_tool_calls"])
        if resolved_index is not None:
            clamped_index = resolved_index
            surviving_before = {
                getattr(msg, "tool_call_id", None)
                for msg in messages[:clamped_index]
                if isinstance(msg, ToolMessage) and getattr(msg, "tool_call_id", None)
            }
            kept_trimmed = [tc_id for tc_id in stored_trimmed if tc_id in surviving_before]
        else:
            # Boundary message is absent (compacted away or checkpoint predates it): locate strictly from
            # surviving trimmed ToolMessages so pre/post-compaction message indices are never mixed.
            all_surviving_tool_ids = {
                getattr(msg, "tool_call_id", None)
                for msg in messages
                if isinstance(msg, ToolMessage) and getattr(msg, "tool_call_id", None)
            }
            kept_trimmed = [tc_id for tc_id in stored_trimmed if tc_id in all_surviving_tool_ids]
            if not kept_trimmed:
                return None
            kept_set = set(kept_trimmed)
            clamped_index = max(
                idx + 1
                for idx, msg in enumerate(messages)
                if isinstance(msg, ToolMessage) and getattr(msg, "tool_call_id", None) in kept_set
            )
        if clamped_index <= 0:
            return None
        boundary_msg_id = getattr(messages[clamped_index - 1], "id", None)
        return (clamped_index, boundary_msg_id, encode(kept_trimmed), None, row["updated_at"])

    async def fork(self, cid, workspace, item):
        original, _, card, seq = self.boundary(cid, workspace, item, "assistant")
        dest = uuid4().hex
        saver = self.service.engine.checkpointer
        await checkpoints.copy_thread(saver, self.thread(cid), dest, card["checkpointId"])
        clamped_trim = await self._clamped_trim_boundary(cid, dest)
        material_files = self.service.root / "attachments"
        cards = self.cards_at(cid, seq)
        attachments = {old: uuid4().hex for _, saved in cards.values() for old in saved.get("attachments", [])}
        private_files = self.service.root / "files"
        try:
            for old, copied in attachments.items():
                await asyncio.to_thread(shutil.copyfile, material_files / old, material_files / copied)
            if (private_files / cid).is_dir():
                await asyncio.to_thread(shutil.copytree, private_files / cid, private_files / dest)
            with self.store.transaction():
                new = {**original, "id": dest, "title": (original["title"] + " (fork)")[:160],
                       "queued": [], "pinned": False, "archived": False}
                self.store.save_conversation(new)
                settings = self.store.runtime_settings(cid)
                self.db.execute("INSERT OR REPLACE INTO conversation_runtime VALUES (?,?)", (dest, encode(settings)))
                if clamped_trim is not None:
                    self.db.execute(
                        "INSERT OR REPLACE INTO context_trim_boundaries "
                        "(conversation, boundary_index, boundary_message_id, trimmed_tool_calls, turn_id, updated_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (dest, *clamped_trim),
                    )
                for old, copied in attachments.items():
                    metadata = self.service.attachment(old, cid)
                    self.db.execute("INSERT INTO attachments VALUES (?,?,?)", (copied, dest, encode({**metadata, "id":copied})))
                turns = {}
                for old_turn, saved in cards.values():
                    turn = None
                    if old_turn:
                        if old_turn not in turns:
                            turns[old_turn] = uuid4().hex
                            prior = self.store.turn(old_turn)
                            self.store.save_turn({**prior,"id":turns[old_turn],"conversationId":dest,
                                "attachments":[attachments[a] for a in prior["attachments"] if a in attachments],
                                "inbox":[],"interrupts":{},"state":"completed"})
                        turn = turns[old_turn]
                    source_id = saved["id"]
                    prefix = "model_" if source_id.startswith("model_") else ""
                    saved = {**saved, "id":prefix + uuid4().hex}
                    if saved["type"] == "answer":
                        self.copy_answer(saved, dest, turn)
                    if saved["type"] == "child_run":
                        self.copy_child(saved, source_id, dest, turn)
                    if "attachments" in saved:
                        saved["attachments"] = [attachments[a] for a in saved["attachments"]]
                        saved.pop("materials", None)
                    if saved["type"] == "changes":
                        saved["items"] = [{**item,"reversible":False} for item in saved["items"]]
                    if saved["type"] == "memory_saved":
                        saved["changeId"] = None
                    if saved["type"] == "approval":
                        saved.update(conversationId=dest, turnId=turn)
                    self.db.execute("INSERT INTO cards VALUES (?,?,?,?,?)", (saved["id"],dest,turn or "",saved["createdAt"],encode(saved)))
                    self.store.event(dest, turn, "card", saved)
                self.store.event(dest, None, "conversation", new)
            return self.store.describe(new)
        except BaseException:
            await saver.adelete_thread(dest)
            for copied in attachments.values():
                (material_files / copied).unlink(missing_ok=True)
            if (private_files / dest).is_dir():
                await asyncio.to_thread(shutil.rmtree, private_files / dest)
            raise

    async def rewrite(self, cid, workspace, item, text, undo):
        if not isinstance(text, str) or not text.strip() or len(text) > 100000 or type(undo) is not bool:
            raise ContractError("invalid_input", t("Enter an edited message and choose whether to undo changes"))
        original, _, card, seq = self.boundary(cid, workspace, item, "user")
        dest = uuid4().hex
        saver = self.service.engine.checkpointer
        if card["checkpointId"] is not None:
            await checkpoints.copy_thread(saver, self.thread(cid), dest, card["checkpointId"])
        clamped_trim = await self._clamped_trim_boundary(cid, dest if card["checkpointId"] is not None else None)
        try:
            if undo:
                for row in self.db.execute("SELECT turn_id FROM turn_changes WHERE conversation=? AND changed>=? "
                                           "AND EXISTS (SELECT 1 FROM cards WHERE cards.turn_id=turn_changes.turn_id) "
                                           "GROUP BY turn_id ORDER BY MAX(changed) DESC", (cid, card["createdAt"])).fetchall():
                    await self.service.changes.revert(workspace, cid, row[0], "undo", since=card["createdAt"])
            keep = self.cards_at(cid, seq - 1)
            with self.store.transaction():
                self.db.execute("INSERT INTO graph_branches VALUES (?,?)", (dest, cid))
                if clamped_trim is None:
                    self.db.execute("DELETE FROM context_trim_boundaries WHERE conversation=?", (cid,))
                else:
                    self.db.execute(
                        "INSERT OR REPLACE INTO context_trim_boundaries "
                        "(conversation, boundary_index, boundary_message_id, trimmed_tool_calls, turn_id, updated_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (cid, *clamped_trim),
                    )
                self.db.execute("DELETE FROM events WHERE conversation=? AND seq>=?", (cid, seq))
                self.db.execute("DELETE FROM cards WHERE conversation=?", (cid,))
                for key, (turn, value) in keep.items():
                    self.db.execute("INSERT INTO cards VALUES (?,?,?,?,?)",
                                    (key, cid, turn, value["createdAt"], encode(value)))
                self.store.event(cid, None, "rewind", {"messageId": item})
                turn = self.store.new_turn(cid, workspace, text, view=card["view"], attachments=card["attachments"])
                self.service.record_user(turn)
        except BaseException:
            await saver.adelete_thread(dest)
            raise
        self.service.schedule(cid)
        return self.store.describe(original)
