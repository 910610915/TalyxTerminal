"""Bots share the conversation engine. Each member reads its own graph on each group line."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..store import encode
from . import service_config, service_messaging, service_routines
from .experience import BotExperience
from .records import SCHEMA, decode_rows, stamp
from .service_config import WELCOME as WELCOME
from .worker import BotWorker


class Bots:
    def __init__(self, agent):
        self.agent, self.store, self.db = agent, agent.store, agent.store.db
        self.db.executescript(SCHEMA)
        self.visible = {}
        self.sources = {}
        self.signal_channels = {}
        self.signal_channels_loaded = False
        self.listeners = {}

        self.experience = BotExperience(self)
        self.worker = BotWorker(self)

    def reconcile_budgets(self) -> int:
        """Ensure every persisted bot has a row in ``usage.sqlite:group_budgets``."""
        rows = self.db.execute("SELECT id, workspace FROM bot_entries WHERE kind='bot'").fetchall()
        return self.agent.usage.ensure_group_budgets((row["id"], row["workspace"]) for row in rows)

    async def ensure_signal_channels_for_routine(self, ws, args) -> None:
        """Refresh cached signal channels before validating a signal routine create or partial update."""
        source = args.get("source")
        if source is None and args.get("id"):
            with contextlib.suppress(ContractError):
                source = self.routine(ws, args["id"]).get("source")
        if source != "platform.signals.events":
            return
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        cid = params.get("channelId")
        if isinstance(cid, str) and cid.strip() and cid.strip() not in self.signal_channels:
            await self.refresh_signal_channels()

    async def start(self):
        self.reconcile_budgets()
        await self.worker.start()

    def changed(self, ws):
        for signal in self.listeners.get(ws, ()):
            signal.set()

    async def changes(self, ws):
        signal = asyncio.Event()
        listeners = self.listeners.setdefault(ws, set())
        listeners.add(signal)
        try:
            while True:
                yield {}
                await signal.wait()
                signal.clear()
        finally:
            listeners.discard(signal)

    def entries(self, ws):
        return decode_rows(
            self.db.execute(
                "SELECT value FROM bot_entries WHERE workspace=? ORDER BY rowid DESC", (ws,)
            )
        )

    def entry(self, ws, key, kind=None):
        row = self.db.execute(
            "SELECT value,kind FROM bot_entries WHERE id=? AND workspace=?", (key, ws)
        ).fetchone()
        if row is None or kind and kind != row["kind"]:
            raise ContractError("not_found", t("This bot or group is unavailable in this workspace"))
        return json.loads(row["value"])

    def put(self, ws, kind, data):
        self.db.execute(
            "INSERT INTO bot_entries VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
            (data["id"], ws, kind, encode(data)),
        )

    def profile(self, conversation):
        return (
            self.entry(conversation["workspaceId"], conversation["botId"], "bot")
            if conversation.get("botId")
            else None
        )

    def system_context(self, conversation):
        return service_messaging.build_system_context(self, conversation)

    def line(self, ws, bot, line):
        row = self.db.execute(
            "SELECT conversation FROM bot_lines WHERE bot=? AND line=?", (bot["id"], line)
        ).fetchone()
        if row:
            return row[0]
        kind = "bot" if line == bot["id"] else "group"
        if kind == "group" and bot["id"] not in self.entry(ws, line, "group")["members"]:
            raise ContractError("invalid_input", t("Choose a member of this group"))
        conversation = self.store.create(
            ws, kind=kind, title=bot["name"], model=bot["model"], bot_id=bot["id"], line_id=line
        )
        self.db.execute(
            "INSERT INTO bot_lines VALUES(?,?,?)", (bot["id"], line, conversation["id"])
        )
        self.apply_preferences(ws, conversation["id"], bot)
        return conversation["id"]

    def apply_preferences(self, ws, conversation, bot):
        self.agent.update_conversation(
            conversation,
            ws,
            {
                "modelId": bot["model"],
                "permission": bot["permission"],
                "thinking": {"effort": bot["thinking"]} if bot["thinking"] else None,
                "childrenEnabled": bot["subagents"],
                "memoryEnabled": bot["memoryOn"],
            },
        )

    def directory(self, ws, owner=None, id=None):
        """Compact bot, group and trigger descriptions shared by chat tools and public callers."""
        return service_routines.build_directory(self, ws, owner=owner, id=id)

    def make_bot(self, ws, args, *, key=None):
        return service_config.make_bot(self, ws, args, key=key)

    def make_group(self, ws, members, *, key=None):
        return service_config.make_group(self, ws, members, key=key)

    def message(self, ws, line, speaker, text, *, mentions=(), reply=None, turn=None):
        now = time.time()
        self.db.execute(
            "INSERT INTO bot_messages(workspace,line,speaker,at,text,mentions,reply,turn_id) VALUES(?,?,?,?,?,?,?,?)",
            (
                ws,
                line,
                speaker,
                now,
                text,
                encode(list(mentions)),
                encode(reply) if reply else None,
                turn,
            ),
        )
        entry = self.entry(ws, line)
        entry.update(
            last={"at": stamp(now), "text": text},
            unread=line not in self.visible.get(ws, {}).values(),
        )
        self.put(ws, "group" if "members" in entry else "bot", entry)

    def recipients(self, ws, args):
        return service_messaging.resolve_recipients(self, ws, args)

    async def send(self, ws, args):
        """Post the user's message and hand it to each bot it is for. Every bot is checked first (a model; to one bot,
        one that reads the attached images): the message goes to those that can take it and says which could not and
        why; only when none can is it not posted at all. Answers ``{skipped: [{botId, name, reason}]}``."""
        return await service_messaging.send_message(self, ws, args)

    def recent_posts(self, ws, line, bot, before, excluding=None):
        return service_messaging.recent_posts(self, ws, line, bot, before, excluding=excluding)

    def group_transcript(self, ws, line, bot):
        return "Public group posts observed since your previous run:\n" + encode(
            self.recent_posts(ws, line, bot, time.time())
        )

    def public_context(self, conversation, turn):
        """Public group observations are separate from authenticated user ingress."""
        return service_messaging.build_public_context(self, conversation, turn)

    def routine(self, ws, key):
        row = self.db.execute(
            "SELECT value FROM bot_routines WHERE workspace=? AND id=?", (ws, key)
        ).fetchone()
        if row is None:
            raise ContractError("not_found", t("This routine is unavailable"))
        return json.loads(row[0])

    def write_routine(self, ws, value):
        self.db.execute(
            "INSERT INTO bot_routines VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET bot=excluded.bot,"
            "conversation=excluded.conversation,value=excluded.value",
            (value["id"], ws, value["botId"], value["conversationId"], encode(value)),
        )

    async def refresh_signal_channels(self) -> dict:
        """Refresh the cached external signal channel map from the platform."""
        try:
            channels = await self.agent.ctx.call("platform.signals.channels", {})
        except ContractError:
            return self.signal_channels
        if isinstance(channels, list):
            self.signal_channels = {
                ch["channelId"]: ch
                for ch in channels
                if isinstance(ch, dict) and ch.get("channelId")
            }
            self.signal_channels_loaded = True
        return self.signal_channels

    def save_routine(self, ws, args, *, key=None):
        return service_routines.save_routine(self, ws, args, key=key)

    async def test_routine(self, ws, key, *, run=None):
        """Run a bot's routine once now (the routine's Test run): the run is in the bot's runs like a scheduled one."""
        return await service_routines.test_routine(self, ws, key, run=run)

    def resume_routine(self, ws, routine):
        return service_routines.resume_routine(self, ws, routine)

    def toggle_routine(self, ws, key, active):
        return service_routines.toggle_routine(self, ws, key, active)

    def schedules(self, ws):
        return service_routines.list_schedules(self, ws)

    async def notify(self, ws, key, line, reason, receipt, body, *, run):
        """Tell the user about a run, as the bot's notification settings say. A notification that did not go out is
        written on the run (the queued wake `run`)."""
        return await service_messaging.send_notification(
            self, ws, key, line, reason, receipt, body, run=run
        )

    async def stop(self, ws, key, *, bot_scope=False):
        return await service_messaging.stop_wakes(self, ws, key, bot_scope=bot_scope)

    async def patch(self, ws, key, change):
        change = self.checked(ws, key, change)
        if change.get("paused"):
            await self.stop(ws, key, bot_scope=True)
        self.write(ws, key, change)
        if change.get("paused"):
            await self.worker.cancel_bot_subscriptions(ws, key)

    def edit(self, ws, key, change):
        """Change settings that need nothing stopped first, in the caller's transaction."""
        change = self.checked(ws, key, change)
        if "paused" in change:
            raise ContractError("invalid_input", t("Pause or resume the bot from its settings"))
        self.write(ws, key, change)

    def checked(self, ws, key, change):
        return service_config.validate_change(self, ws, key, change)

    def write(self, ws, key, change):
        return service_config.apply_write(self, ws, key, change)

    def section(self, ws, old, new):
        return service_config.update_section(self, ws, old, new)

    async def delete_entry(self, ws, key):
        return await service_config.delete_entry(self, ws, key)

    async def delete_workspace(self, ws, *, preview):
        return await service_config.delete_workspace(self, ws, preview=preview)

    def restore(self, ws, call_id, direction):
        return service_config.restore_edit(self, ws, call_id, direction)
