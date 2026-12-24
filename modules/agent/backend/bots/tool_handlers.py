"""Operation handlers backing the private bot management LangChain tools."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..store import encode
from ..tools import TOOL_CALL
from .api import dispatch
from .records import MENTION, text_value


@dataclass(frozen=True, slots=True)
class BotToolContext:
    service: Any
    bots: Any
    turn: dict[str, Any]
    ws: str
    owner: str | None


def make_call_id(turn: dict[str, Any]) -> str:
    return uuid5(NAMESPACE_URL, turn["id"] + ":" + TOOL_CALL.get()).hex


def record_created(ctx: BotToolContext, call_id: str, label: str) -> None:
    # Listed on the turn's change card and counted as "its own" for deleting; not undoable.
    ctx.service.changes.add(
        ctx.turn,
        "bots",
        {
            "callId": call_id,
            "objectId": call_id,
            "kind": "created",
            "label": label,
            "openTarget": None,
            "reversible": False,
        },
    )


def record_edit(
    ctx: BotToolContext,
    call_id: str,
    bot_id: str,
    field: str,
    object_id: str,
    before: Any,
    after: Any,
    label: str,
) -> None:
    ctx.bots.db.execute(
        "INSERT INTO bot_edits VALUES(?,?,?,?,?,?,?)",
        (call_id, ctx.ws, bot_id, field, object_id, encode(before), encode(after)),
    )
    ctx.service.changes.add(
        ctx.turn,
        "bots",
        {
            "callId": call_id,
            "objectId": object_id,
            "kind": "created" if before is None else "deleted" if after is None else "updated",
            "label": label,
            "openTarget": None,
            "reversible": True,
        },
    )


async def handle_post_to_group(ctx: BotToolContext, call_id: str, value: dict[str, Any]) -> str:
    bots, ws, owner, turn = ctx.bots, ctx.ws, ctx.owner, ctx.turn
    if not owner:
        raise ContractError("invalid_input", t("A group post must come from a member bot"))
    group = bots.entry(ws, text_value(value.get("groupId"), t("Enter the group ID")), "group")
    if owner not in group["members"]:
        raise ContractError(
            "permission_denied", t("This bot is not a member of the destination group")
        )
    message = text_value(value.get("text"), t("Enter a group message"))
    tag = "post:" + call_id
    with bots.store.transaction():
        if bots.db.execute("SELECT 1 FROM bot_messages WHERE turn_id=?", (tag,)).fetchone():
            return "Posted"
        mentions = MENTION.findall(message)
        wake = bots.db.execute(
            "SELECT id FROM bot_wakes WHERE turn_id=?", (turn["id"],)
        ).fetchone()
        bots.message(ws, group["id"], owner, message, mentions=mentions, turn=tag)
        notice = bots.worker.group_handoffs(
            ws,
            group["id"],
            bots.entry(ws, owner),
            message,
            mentions,
            wake[0] if wake else turn["id"],
        )
    bots.changed(ws)
    bots.worker.ensure(ws)
    reason, body = notice or ("results", message)
    await bots.notify(ws, owner, group["id"], reason, call_id, body, run=wake[0] if wake else None)
    return "Posted to the group. Return NO_REPLY if the original line needs no further answer."


def handle_create_or_move_bot(
    ctx: BotToolContext, call_id: str, operation: str, value: dict[str, Any]
) -> str:
    bots, ws, turn = ctx.bots, ctx.ws, ctx.turn
    if not bots.db.execute(
        "SELECT 1 FROM bot_entries WHERE workspace=? AND id=?", (ws, call_id)
    ).fetchone():
        with bots.store.transaction():
            result = bots.make_bot(ws, value, key=call_id)
            record_created(ctx, call_id, value.get("name") or "Bot")
    else:
        result = {"id": call_id}
    if operation == "move_to_bot":
        bot = bots.entry(ws, call_id)
        line = bots.line(ws, bot, call_id)
        moved = False
        with bots.store.transaction():
            for row in bots.db.execute(
                "SELECT value FROM bot_routines WHERE conversation=? AND bot IS NULL",
                (turn["conversationId"],),
            ).fetchall():
                routine = json.loads(row[0])
                bots.write_routine(ws, {**routine, "botId": call_id, "conversationId": line})
                moved = True
        if moved:
            bots.changed(ws)
    return encode(result)


async def handle_run_routine(ctx: BotToolContext, call_id: str, value: dict[str, Any]) -> str:
    bots, ws = ctx.bots, ctx.ws
    if bots.db.execute("SELECT 1 FROM bot_wakes WHERE id=?", (call_id,)).fetchone() is None:
        await bots.test_routine(ws, text_value(value.get("id"), t("Enter the routine ID")), run=call_id)
    return "Started. The run shows in the bot's runs; its answer comes in the bot's own chat."


def handle_set_resources(ctx: BotToolContext, call_id: str, value: dict[str, Any]) -> str:
    bots, ws, owner = ctx.bots, ctx.ws, ctx.owner
    bot = bots.entry(ws, value.get("id") or owner, "bot")
    selected = {key: value[key] for key in ("skills", "knowledge") if key in value}
    if not selected:
        raise ContractError("invalid_input", t("Choose skills or knowledge"))
    with bots.store.transaction():
        before = {key: bot[key] for key in selected}
        bots.edit(ws, bot["id"], selected)
        record_edit(
            ctx,
            call_id,
            bot["id"],
            "resources",
            bot["id"],
            before,
            selected,
            t("{name} skills and knowledge", name=bot["name"]),
        )
    return "Saved"


def handle_set_duty(ctx: BotToolContext, call_id: str, value: dict[str, Any]) -> str:
    bots, ws, owner = ctx.bots, ctx.ws, ctx.owner
    bot = bots.entry(ws, value.get("id") or owner, "bot")
    before, after = bot["duty"], text_value(value.get("duty"), t("Enter a duty"))
    with bots.store.transaction():
        bots.edit(ws, bot["id"], {"duty": after})
        record_edit(
            ctx, call_id, bot["id"], "duty", bot["id"], before, after, t("{name} duty", name=bot["name"])
        )
    return "Saved"


def handle_create_group(ctx: BotToolContext, call_id: str, value: dict[str, Any]) -> str:
    bots, ws = ctx.bots, ctx.ws
    if not bots.db.execute(
        "SELECT 1 FROM bot_entries WHERE workspace=? AND id=?", (ws, call_id)
    ).fetchone():
        with bots.store.transaction():
            result = bots.make_group(ws, value.get("members"), key=call_id)
            record_created(ctx, call_id, bots.entry(ws, result["id"])["name"])
        return encode(result)
    return encode({"id": call_id})


def handle_routine_change(
    ctx: BotToolContext, call_id: str, operation: str, value: dict[str, Any]
) -> str:
    bots, ws, owner, turn = ctx.bots, ctx.ws, ctx.owner, ctx.turn
    before = bots.routine(ws, value["id"]) if value.get("id") else None
    with bots.store.transaction():
        if operation == "save_routine":
            base = {} if before else {"conversationId": turn["conversationId"], "botId": owner}
            result = bots.save_routine(ws, {**base, **value}, key=call_id)
        else:
            bots.toggle_routine(
                ws, text_value(value.get("id"), t("Enter the routine ID")), value.get("active")
            )
            result = {"id": value["id"]}
        after = bots.routine(ws, result["id"])
        record_edit(
            ctx, call_id, after["botId"] or "", "routine", result["id"], before, after, after["name"]
        )
    return encode(result)


async def dispatch_manage(ctx: BotToolContext, operation: str, value: dict[str, Any]) -> str:
    call_id = make_call_id(ctx.turn)
    if operation == "post_to_group":
        return await handle_post_to_group(ctx, call_id, value)
    if operation in {"create_bot", "move_to_bot"}:
        return handle_create_or_move_bot(ctx, call_id, operation, value)
    if operation == "run_routine":
        return await handle_run_routine(ctx, call_id, value)
    existing = ctx.bots.db.execute(
        "SELECT * FROM bot_edits WHERE workspace=? AND id=?", (ctx.ws, call_id)
    ).fetchone()
    if existing:
        return encode({"id": existing["object_id"]})
    if operation == "set_resources":
        return handle_set_resources(ctx, call_id, value)
    if operation == "set_duty":
        return handle_set_duty(ctx, call_id, value)
    if operation == "create_group":
        return handle_create_group(ctx, call_id, value)
    if operation in {"save_routine", "toggle_routine"}:
        if operation == "save_routine":
            await ctx.bots.ensure_signal_channels_for_routine(ctx.ws, value)
        return handle_routine_change(ctx, call_id, operation, value)
    raise ContractError("invalid_input", t("Unknown bot management operation"))


async def handle_delete(ctx: BotToolContext, id: str, kind: str) -> str:
    if kind not in {"routine", "bot", "group"}:
        raise ContractError("invalid_input", t("Choose routine, bot or group"))
    if id == ctx.owner:
        raise ContractError("invalid_input", t("Stop the current bot before deleting it"))
    await dispatch(ctx.bots, ctx.ws, "delete_routine" if kind == "routine" else "delete", {"id": id})
    return "Deleted"


async def handle_record_ledger(
    ctx: BotToolContext,
    hypothesis: str,
    done: str,
    result: str,
    event: str = "backtest",
    run_label: str | None = None,
) -> str:
    saved = await ctx.bots.experience.record_ledger(
        ctx.ws,
        ctx.bots.entry(ctx.ws, ctx.owner, "bot"),
        turn_id=ctx.turn["id"],
        hypothesis=hypothesis,
        done=done,
        result=result,
        event=event,
        run_label=run_label,
        turn=ctx.turn,
    )
    return encode(saved)


async def handle_record_lesson(
    ctx: BotToolContext,
    text: str,
    when: str,
    task_id: str,
    run_id: str = "",
    state: str = "pending",
    lesson_id: str | None = None,
    note: str = "",
    supersedes_id: str | None = None,
) -> str:
    saved = await ctx.bots.experience.record_lesson(
        ctx.ws,
        ctx.bots.entry(ctx.ws, ctx.owner, "bot"),
        text=text,
        when=when,
        task_id=task_id,
        run_id=run_id,
        source=f"bot:{ctx.owner}",
        state=state,
        lesson_id=lesson_id,
        note=note,
        supersedes_id=supersedes_id,
        turn=ctx.turn,
    )
    return encode(saved)
