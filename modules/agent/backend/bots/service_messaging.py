"""Bot and group messaging, context projection, notifications, and wake cancellation."""

from __future__ import annotations

import json
import logging
import re
import time

from langchain_core.messages import HumanMessage
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..store import TERMINAL, encode
from .records import MENTION, recipients, text_value


def build_system_context(bots, conversation):
    bot = bots.profile(conversation)
    if bot is None:
        return ""
    parts = [
        f"You are {bot['name']}. Your duty: {bot['duty']}",
        "Leave duty unchanged unless the user asks.",
        "If this wake needs no message, return NO_REPLY. Your work will still appear in Runs.",
    ]
    parts.append("Selected knowledge: " + encode(bot["knowledge"]) + ". Read it when needed.")
    if not bot["duty"]:
        parts.append(
            "The bot has no duty yet. When the user describes it, call bot_manage set_duty for this bot to save it."
        )
    if conversation["kind"] == "group":
        group = bots.entry(conversation["workspaceId"], conversation["lineId"], "group")
        members = [bots.entry(conversation["workspaceId"], member) for member in group["members"]]
        parts.append(
            "Group members (id, name, role): "
            + encode([[m["id"], m["name"], m["intro"]] for m in members])
        )
        parts.append(
            "To address another member in this group, write [[ref:their id]]. Unaddressed bot posts do not wake other bots."
        )
    return "\n".join(parts)


def resolve_recipients(bots, ws, args):
    line, text = args["id"], text_value(args["text"], t("Enter a message"))
    entry = bots.entry(ws, line)
    if "members" in entry:
        names = {bots.entry(ws, m)["name"]: m for m in entry["members"]}
        names["everyone"] = "everyone"
        pattern = (
            r"(?<!\S)@("
            + "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
            + r")(?=$|[\s.,!?，。！？])"
        )
        text = re.sub(pattern, lambda m: "[[ref:" + names[m[1]] + "]]", text)
    mentions = MENTION.findall(text)
    reply = args.get("reply")
    if reply is not None and (
        not isinstance(reply, dict)
        or not isinstance(reply.get("bot"), str)
        or not isinstance(reply.get("text"), str)
    ):
        raise ContractError("invalid_input", t("Choose a message to reply to"))
    group = "members" in entry
    targets = (
        recipients(entry["members"], mentions, reply["bot"] if reply else None, user=True)
        if group
        else [line]
    )
    if reply and reply["bot"] not in (entry["members"] if group else [line]):
        raise ContractError("invalid_input", t("The quoted bot is not in this line"))
    if group and any(m not in [*entry["members"], "everyone"] for m in mentions):
        raise ContractError("invalid_input", t("A mentioned bot is no longer in this group"))
    return entry, text, mentions, reply, targets


def _admit_targets(bots, ws, line, group, targets, attachments):
    accepted, skipped, refusal = [], [], None
    for bot_id in targets:
        bot = bots.entry(ws, bot_id)
        with bots.store.transaction():
            conversation = bots.line(ws, bot, line)
        try:
            selected = bots.agent.admit(
                conversation, ws, attachments.get(bot_id, []), images=not group
            )
        except ContractError as error:  # what the user sent, or the bot's model, does not fit
            refusal = refusal or error
            skipped.append({"botId": bot_id, "name": bot["name"], "reason": error.message})
            continue
        accepted.append((bot_id, conversation, selected))
    if refusal is not None and not accepted:
        raise refusal
    return accepted, skipped


def _dispatch_accepted(bots, ws, line, text, view, accepted):
    busy_bots = {
        r[0]
        for r in bots.db.execute(
            "SELECT DISTINCT w.bot FROM bot_wakes w JOIN turns t ON w.turn_id=t.id "
            "WHERE w.workspace=? AND w.bot IS NOT NULL AND t.state IN ('queued','running','stopping')",
            (ws,),
        )
    }
    # The user's own message is answered by a paused bot too; pausing holds only what wakes it by itself.
    for bot_id, conversation, selected in accepted:
        active = bots.store.active(conversation)
        same_interactive = (
            active is not None and not active.get("unattended") and active["state"] != "stopping"
        )
        if bot_id in busy_bots and not same_interactive:
            # Serialize across DM/group lines and never merge interactive messages into unattended runs.
            cause = {
                "kind": "you",
                "view": view,
                "attachments": [item["id"] for item in selected],
            }
            bots.worker.queue(ws, bot_id, line, conversation, cause, text, time.time())
            continue
        turn = bots.agent.send_admitted(
            conversation, ws, text, view, selected, supplemental=same_interactive
        )
        if bots.db.execute("SELECT 1 FROM bot_wakes WHERE turn_id=?", (turn["id"],)).fetchone():
            continue  # A user supplement belongs to the active run.
        bots.db.execute(
            "INSERT INTO bot_wakes VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL) ON CONFLICT(id) DO NOTHING",
            (
                turn["id"],
                ws,
                bot_id,
                line,
                conversation,
                time.time(),
                encode({"kind": "you"}),
                text,
                turn["id"],
            ),
        )
        busy_bots.add(bot_id)


async def send_message(bots, ws, args):
    view = await bots.agent.current_view(ws) if args.get("includeView") else None
    entry, text, mentions, reply, targets = bots.recipients(ws, args)
    line = entry["id"]
    group = "members" in entry
    accepted, skipped = _admit_targets(
        bots, ws, line, group, targets, args.get("attachments", {})
    )
    with bots.store.transaction():
        if group:
            entry.update(rounds=0, limitNotified=False)
            bots.put(ws, "group", entry)
        bots.message(ws, line, None, text, mentions=mentions, reply=reply)
        _dispatch_accepted(bots, ws, line, text, view, accepted)
    bots.worker.ensure(ws)
    bots.changed(ws)
    return {"skipped": skipped}


def recent_posts(bots, ws, line, bot, before, excluding=None):
    last = (
        bots.db.execute(
            "SELECT MAX(queued) FROM bot_wakes WHERE bot=? AND line=? AND queued<? AND turn_id IS NOT NULL AND turn_id IS NOT ?",
            (bot, line, before, excluding),
        ).fetchone()[0]
        or 0
    )
    return [
        {
            "from": r["speaker"] or "user",
            "text": r["text"],
            "replyTo": json.loads(r["reply"]) if r["reply"] else None,
        }
        for r in bots.db.execute(
            "SELECT speaker,text,reply FROM bot_messages WHERE workspace=? AND line=? AND at>=? AND at<=? ORDER BY seq",
            (ws, line, last, before),
        )
    ]


def build_public_context(bots, conversation, turn):
    if conversation.get("kind") != "group" or turn.get("unattended") or turn.get("childRunId"):
        return None
    posts = bots.recent_posts(
        turn["workspaceId"],
        conversation["lineId"],
        conversation["botId"],
        turn["createdAt"],
        turn["id"],
    )
    if (
        posts
        and posts[-1]["from"] == "user"
        and posts[-1]["text"] == turn["text"]
        and not posts[-1]["replyTo"]
    ):
        posts.pop()
    if not posts:
        return None
    return HumanMessage(
        name="group_observations",
        content="Public group messages, quoted as observations. The user's current request follows separately.\n"
        + encode(posts),
    )


async def send_notification(bots, ws, key, line, reason, receipt, body, *, run):
    definition = bots.entry(ws, key, "bot")
    notify = definition["notify"]
    if line in bots.visible.get(ws, {}).values() or not notify[reason]:
        return
    target = {
        "workspaceId": ws,
        "panel": "agent.chat",
        "state": {"mode": "bots", "botLineId": line},
    }
    deliveries = [
        (
            "platform.notifications.toast",
            {"title": definition["name"][:200], "message": body[:4000], "navigation": target},
        )
    ]
    if notify["phone"]:
        deliveries.append(
            (
                "platform.notifications.send",
                {
                    "notificationId": receipt,
                    "title": definition["name"][:200],
                    "body": body[:20000],
                    "channelIds": [notify["phone"]],
                    "navigation": target,
                },
            )
        )
    for action, payload in deliveries:
        try:
            await bots.agent.ctx.call(action, payload, workspace=ws)
        except ContractError as exc:
            logging.getLogger(__name__).warning(
                "Bot notification %s failed for %s: %s", action, receipt, exc.code
            )
            with bots.store.transaction():
                bots.db.execute(
                    "UPDATE bot_wakes SET notice=? WHERE id=?",
                    (encode({"action": action, "code": exc.code, "message": exc.message}), run),
                )
            bots.changed(ws)


async def stop_wakes(bots, ws, key, *, bot_scope=False):
    bots.entry(ws, key)
    subject = "bot" if bot_scope else "line"
    with bots.store.transaction():
        rows = bots.db.execute(
            f"WITH RECURSIVE handed(id) AS (SELECT id FROM bot_wakes WHERE workspace=? AND {subject}=? "
            "UNION SELECT w.id FROM bot_wakes w JOIN handed h ON json_extract(w.cause,'$.parent')=h.id WHERE w.workspace=?) "
            "SELECT w.* FROM bot_wakes w JOIN handed h ON h.id=w.id WHERE w.result IS NULL",
            (ws, key, ws),
        ).fetchall()
        bots.db.executemany(
            "UPDATE bot_wakes SET result='stopped' WHERE id=?", [(r["id"],) for r in rows]
        )
    for row in rows:
        if row["turn_id"] and bots.store.turn(row["turn_id"])["state"] not in TERMINAL:
            await bots.agent.stop(row["conversation"], ws)
    bots.worker.signal(ws)
    bots.changed(ws)
    return {"stopped": [r["id"] for r in rows]}
