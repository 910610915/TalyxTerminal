"""Bot and group configuration, validation, section, deletion, and edit-restore helpers."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import PurePosixPath

from talyx_sdk import ContractError
from talyx_sdk.i18n import mark, t

from .experience import EXPERIENCE_MODES
from .records import avatar, decode_rows, identity, stamp, text_value
from .schedules import next_due

WELCOME = mark(
    "What's the main thing you want me to do? Tell me when to run, what to look at, and who to tell."
)

COMMON_FIELDS = {"name", "pinned", "hidden", "section"}
GROUP_FIELDS = {"members"}
BOT_FIELDS = {
    "look",
    "intro",
    "duty",
    "skills",
    "knowledge",
    "model",
    "thinking",
    "permission",
    "memoryOn",
    "experienceMode",
    "experienceFolder",
    "notify",
    "paused",
    "limit",
    "allowed",
}


def _default_thinking(bots, defaults, model: str | None) -> str:
    """Resolve the configured bot default thinking level if valid for `model`, else empty (provider default)."""
    if not model:
        return ""
    configured = (defaults.get("modelThinking") or {}).get(model)
    if not configured:
        return ""
    levels = bots.agent.catalogue.thinking(model)["levels"]
    return configured if configured in levels else ""


def make_bot(bots, ws, args, *, key=None):
    name = text_value(args.get("name"), t("Enter a bot name"))
    defaults = bots.store.defaults(ws, kind="bot")
    model = args.get("model")
    if model:
        bots.agent.catalogue.model(model)
    else:
        available = [m["id"] for m in bots.agent.catalogue.list_models() if m["tools"] is not False]
        model = (
            defaults["modelId"]
            if defaults["modelId"] in available
            else next(iter(available), None)
        )
    thinking = _default_thinking(bots, defaults, model)
    bot = {
        "id": key or identity(),
        "name": name,
        "look": avatar(args.get("look") or {"shape": "circle", "tint": "blue"}),
        "intro": args.get("intro", ""),
        "duty": args.get("duty", ""),
        "skills": [],
        "knowledge": [],
        "model": model,
        "permission": defaults["defaultPermission"],
        "thinking": thinking,
        "memoryOn": defaults["memoryEnabled"],
        "experienceMode": "off",
        "experienceFolder": "/workspace",
        "notify": {
            "needsYou": defaults["notifyNeedsYou"],
            "results": defaults["notifyResults"],
            "phone": defaults["notifyChannel"],
        },
        "pinned": False,
        "hidden": False,
        "unread": False,
        "paused": False,
        "failures": 0,
        # Only a bot without a duty asks for one, like Grok Bot; a preset or a bot the agent made already has it.
        "last": {"at": stamp(time.time()), "text": "" if args.get("duty") else t(WELCOME)},
    }
    with bots.store.transaction():
        bots.put(ws, "bot", bot)
        selected = {
            field: args[field]
            for field in ("skills", "knowledge", "experienceMode", "experienceFolder")
            if field in args and args[field] is not None
        }
        if selected:
            bots.edit(ws, bot["id"], selected)
        bots.line(ws, bot, bot["id"])
        bots.agent.usage.configure_group(bot["id"], ws, monthly_limit=None)
        if not bot["duty"]:
            bots.message(ws, bot["id"], bot["id"], t(WELCOME))
    bots.worker.ensure(ws)
    bots.changed(ws)
    return {"id": bot["id"]}


def make_group(bots, ws, members, *, key=None):
    if (
        not isinstance(members, list)
        or not all(isinstance(m, str) for m in members)
        or len(set(members)) != len(members)
        or len(members) < 2
    ):
        raise ContractError("invalid_input", t("Choose at least two distinct group members"))
    group_bots = [bots.entry(ws, m, "bot") for m in members]
    group = {
        "id": key or identity(),
        "name": t(", ").join(m["name"] for m in group_bots),
        "members": members,
        "rounds": 0,
        "limitNotified": False,
        "pinned": False,
        "hidden": False,
        "unread": False,
        "last": {"at": stamp(time.time()), "text": t("Group created")},
    }
    with bots.store.transaction():
        bots.put(ws, "group", group)
        for bot in group_bots:
            bots.line(ws, bot, group["id"])
    bots.changed(ws)
    return {"id": group["id"]}


def _validate_basic_fields(change):
    if "name" in change:
        change["name"] = text_value(change["name"], t("Enter a name"))
    if "look" in change:
        change["look"] = avatar(change["look"])
    if "thinking" in change and not isinstance(change["thinking"], str):
        raise ContractError("invalid_input", t("Thinking level must be a string"))
    for name in ("pinned", "hidden", "memoryOn", "paused"):
        if name in change and type(change[name]) is not bool:
            raise ContractError("invalid_input", t("{name} requires a boolean", name=name))
    for name in ("skills", "knowledge", "allowed", "members"):
        if name in change and (
            not isinstance(change[name], list) or not all(isinstance(x, str) for x in change[name])
        ):
            raise ContractError("invalid_input", t("{name} requires a list of names", name=name))


def _validate_resources(change):
    if "skills" in change and any(
        not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) for name in change["skills"]
    ):
        raise ContractError("invalid_input", t("Choose skill names from the library"))
    if "knowledge" in change and any(
        (p != "/workspace" and not p.startswith(("/workspace/", "/knowledge/")))
        or ".." in PurePosixPath(p).parts
        or "\\" in p
        for p in change["knowledge"]
    ):
        raise ContractError("invalid_input", t("Choose knowledge from the library"))


def _validate_experience(bots, ws, change):
    if "experienceMode" in change and change["experienceMode"] not in EXPERIENCE_MODES:
        raise ContractError("invalid_input", t("Choose off, ask or auto for bot experience"))
    if "experienceFolder" in change:
        folder = change["experienceFolder"]
        if not isinstance(folder, str) or (
            folder != "/workspace" and not folder.startswith("/knowledge/")
        ):
            raise ContractError("invalid_input", t("Choose a writable knowledge folder"))
        folder = folder.rstrip("/") or "/workspace"
        if folder != "/workspace":
            folder_id = folder.removeprefix("/knowledge/")
            matched = next(
                (item for item in bots.agent.files.folders(ws) if item["id"] == folder_id), None
            )
            if matched is None or not matched["writable"]:
                raise ContractError("invalid_input", t("Choose a writable knowledge folder"))
        change["experienceFolder"] = folder


def _validate_notify_section_members(bots, ws, change):
    if "notify" in change:
        notify = change["notify"]
        if (
            not isinstance(notify, dict)
            or set(notify) != {"needsYou", "results", "phone"}
            or any(type(notify[k]) is not bool for k in ("needsYou", "results"))
            or not isinstance(notify["phone"], str)
        ):
            raise ContractError(
                "invalid_input", t("Choose a notification channel and when to notify")
            )
    if (
        "section" in change
        and change["section"]
        and not bots.db.execute(
            "SELECT 1 FROM bot_sections WHERE workspace=? AND name=?", (ws, change["section"])
        ).fetchone()
    ):
        raise ContractError("not_found", t("The section no longer exists"))
    if "members" in change:
        if len(set(change["members"])) != len(change["members"]) or len(change["members"]) < 2:
            raise ContractError("invalid_input", t("A group needs two distinct bots"))
        for member in change["members"]:
            bots.entry(ws, member, "bot")


def validate_change(bots, ws, key, change):
    data = bots.entry(ws, key)
    fields = COMMON_FIELDS | (GROUP_FIELDS if "members" in data else BOT_FIELDS)
    if set(change) - fields:
        raise ContractError("invalid_input", t("Unknown bot or group setting"))
    _validate_basic_fields(change)
    _validate_resources(change)
    _validate_experience(bots, ws, change)
    _validate_notify_section_members(bots, ws, change)
    return change


def reset_bot_routines_on_resume(bots, ws: str, bot_id: str) -> bool:
    """Reset active routines' cursors/errors/schedules when a bot transitions out of paused state."""
    changed = False
    for routine in decode_rows(
        bots.db.execute("SELECT value FROM bot_routines WHERE workspace=? AND bot=?", (ws, bot_id))
    ):
        if routine.get("active"):
            bots.write_routine(ws, bots.resume_routine(ws, routine))
            if routine.get("kind") == "event":
                bots.worker.clear_routine_backoff(ws, routine["id"])
            changed = True
    return changed


def _budget_paused(bots, key: str) -> bool:
    try:
        return bool(bots.agent.usage.group_status(key)["paused"])
    except ContractError as exc:
        if exc.code == "target_gone":
            return False
        raise


def _reconcile_bot_thinking(bots, ws: str, data: dict, change: dict) -> None:
    """When changing a bot's model without specifying thinking, reconcile thinking to the new model's bot default."""
    if "model" not in change or "thinking" in change or not data.get("model"):
        return
    levels = bots.agent.catalogue.thinking(data["model"])["levels"]
    if not data.get("thinking") or data["thinking"] not in levels:
        data["thinking"] = _default_thinking(bots, bots.store.defaults(ws, kind="bot"), data["model"])


def _apply_bot_side_effects(bots, ws: str, key: str, change: dict) -> None:
    if "limit" in change:
        status = bots.agent.usage.group_status(key)
        bots.agent.usage.configure_group(
            key, ws, monthly_limit=change.pop("limit"), expected_version=status["version"]
        )
    if "allowed" in change:
        remaining = change.pop("allowed")
        for row in bots.db.execute("SELECT conversation FROM bot_lines WHERE bot=?", (key,)):
            for rule in bots.agent.permissions.list(row[0]):
                if rule["action"] not in remaining:
                    bots.agent.permissions.revoke(row[0], rule["id"])
    if change.get("paused") is False:
        bots.agent.usage.resume_group(key)


def apply_write(bots, ws, key, change):
    with bots.store.transaction():
        data = bots.entry(ws, key)
        group = "members" in data
        rolled_over = not group and bots.agent.usage.consume_rolled_over_group(key)
        was_paused = not group and (bool(data.get("paused")) or _budget_paused(bots, key) or rolled_over)
        if not group:
            _apply_bot_side_effects(bots, ws, key, change)
        data.update(change)
        if not group:
            data.pop("subagents", None)
            _reconcile_bot_thinking(bots, ws, data, change)
            now_paused = bool(data.get("paused")) or _budget_paused(bots, key)
            if was_paused and not now_paused:
                data["failures"] = 0
                reset_bot_routines_on_resume(bots, ws, key)
        bots.put(ws, "group" if group else "bot", data)
        if group:
            for member in data["members"]:
                bots.line(ws, bots.entry(ws, member), key)
        elif change.keys() & {"model", "thinking", "permission", "memoryOn"}:
            for row in bots.db.execute("SELECT conversation FROM bot_lines WHERE bot=?", (key,)):
                bots.apply_preferences(ws, row[0], data)
    bots.worker.ensure(ws)
    bots.changed(ws)


def update_section(bots, ws, old, new):
    if new:
        new = text_value(new, t("Enter a section name"))
    with bots.store.transaction():
        if new and not old:
            if bots.db.execute(
                "SELECT 1 FROM bot_sections WHERE workspace=? AND name=?", (ws, new)
            ).fetchone():
                raise ContractError("conflict", t("This section exists"))
            bots.db.execute("INSERT INTO bot_sections VALUES(?,?)", (ws, new))
        elif old:
            if (
                new
                and new != old
                and bots.db.execute(
                    "SELECT 1 FROM bot_sections WHERE workspace=? AND name=?", (ws, new)
                ).fetchone()
            ):
                raise ContractError("conflict", t("This section exists"))
            bots.db.execute("DELETE FROM bot_sections WHERE workspace=? AND name=?", (ws, old))
            if new:
                bots.db.execute("INSERT INTO bot_sections VALUES(?,?)", (ws, new))
            for item in bots.entries(ws):
                if item.get("section") == old:
                    bots.put(ws, "group" if "members" in item else "bot", {**item, "section": new})
    bots.changed(ws)


async def delete_entry(bots, ws, key):
    item = bots.entry(ws, key)
    await bots.stop(ws, key, bot_scope="members" not in item)
    if "members" not in item:
        await bots.worker.cancel_bot_subscriptions(ws, key)
    lines = bots.db.execute(
        "SELECT conversation FROM bot_lines WHERE bot=? OR line=?", (key, key)
    ).fetchall()
    for (line,) in lines:
        await bots.agent.stop(line, ws)
        await bots.agent.delete(line, ws)
    with bots.store.transaction():
        bots.db.execute("DELETE FROM bot_lines WHERE bot=? OR line=?", (key, key))
        bots.db.execute("DELETE FROM bot_routines WHERE bot=?", (key,))
        bots.db.execute("DELETE FROM bot_wakes WHERE bot=? OR line=?", (key, key))
        bots.db.execute("DELETE FROM bot_messages WHERE line=?", (key,))
        bots.db.execute(
            "UPDATE bot_messages SET turn_id=NULL,speaker=? WHERE speaker=?",
            ("former:" + item["name"], key),
        )
        bots.db.execute("DELETE FROM bot_edits WHERE bot=?", (key,))
        bots.agent.memory.forget_bot(key)
        bots.db.execute("DELETE FROM bot_entries WHERE id=?", (key,))
        if "members" not in item:
            for group in bots.entries(ws):
                if key in group.get("members", []):
                    group["members"].remove(key)
                    bots.put(ws, "group", group)
    if "duty" in item:
        bots.agent.usage.delete_groups(ws, key)
    bots.worker.signal(ws)
    bots.changed(ws)


async def delete_workspace(bots, ws, *, preview):
    values = bots.entries(ws)
    if preview:
        return [("Group" if "members" in b else "Bot") + " · " + b["name"] for b in values]
    await bots.worker.quant_reviews.stop(ws)
    if ws in bots.worker.tasks:
        task = bots.worker.tasks[ws]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    with bots.store.transaction():
        bots.db.execute(
            "DELETE FROM bot_lines WHERE bot IN (SELECT id FROM bot_entries WHERE workspace=?)",
            (ws,),
        )
        for table in (
            "bot_routines",
            "bot_wakes",
            "bot_messages",
            "bot_entries",
            "bot_sections",
            "bot_edits",
            "quant_review_cursor",
            "quant_review_runs",
        ):
            bots.db.execute(f"DELETE FROM {table} WHERE workspace=?", (ws,))
    bots.agent.usage.delete_groups(ws)
    return []


def restore_edit(bots, ws, call_id, direction):
    row = bots.db.execute(
        "SELECT * FROM bot_edits WHERE workspace=? AND id=?", (ws, call_id)
    ).fetchone()
    if row is None:
        raise ContractError("not_found", t("This bot change is unavailable"))
    value = json.loads(row["before"] if direction == "undo" else row["after"])
    if row["field"] == "routine":
        with bots.store.transaction():
            if value is None:
                bots.db.execute(
                    "DELETE FROM bot_routines WHERE workspace=? AND id=?", (ws, row["object_id"])
                )
            else:
                restored = dict(value)
                if (
                    restored.get("kind") == "schedule"
                    and restored.get("rrule")
                    and restored.get("zone")
                ):
                    now = time.time()
                    if restored.get("nextDue") is None or restored["nextDue"] <= now:
                        restored["nextDue"] = next_due(
                            restored["rrule"], restored["zone"], restored["start"], now
                        )
                bots.write_routine(ws, restored)
        bots.worker.ensure(ws)
        bots.changed(ws)
        return
    bot = bots.entry(ws, row["bot"], "bot")
    if row["field"] == "resources":
        bot.update(value)
    else:
        bot[row["field"]] = value
    with bots.store.transaction():
        bots.put(ws, "bot", bot)
    bots.changed(ws)
