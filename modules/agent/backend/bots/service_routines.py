"""Bot routine management, schedule projection, and directory inspection helpers."""

from __future__ import annotations

import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .records import decode_rows, identity, stamp, text_value
from .schedules import due_run, next_due


def build_directory(bots, ws, owner=None, id=None):
    def routines(bot):
        return [
            json.loads(row[0])
            for row in bots.db.execute(
                "SELECT value FROM bot_routines WHERE workspace=? AND bot=? ORDER BY rowid",
                (ws, bot),
            )
        ]

    if id is None:
        entries = bots.entries(ws)
        return {
            "here": owner,
            "bots": [
                {
                    "id": item["id"],
                    "name": item["name"],
                    "intro": item["intro"],
                    "paused": item["paused"],
                    "routines": [
                        {
                            "id": r["id"],
                            "name": r["name"],
                            "when": r["when"],
                            "active": r["active"],
                            "next": stamp(r["nextDue"]) if r["nextDue"] else None,
                        }
                        for r in routines(item["id"])
                    ],
                }
                for item in entries
                if "duty" in item
            ],
            "groups": [
                {"id": item["id"], "name": item["name"], "members": item["members"]}
                for item in entries
                if "members" in item
            ],
            "chatSchedules": bots.schedules(ws),
            "eventSources": {name: source["description"] for name, source in bots.sources.items()},
        }
    if id in bots.sources:
        return {"source": id, **bots.sources[id]}
    if bots.db.execute(
        "SELECT 1 FROM bot_routines WHERE workspace=? AND id=?", (ws, id)
    ).fetchone():
        return bots.routine(ws, id)
    entry = bots.entry(ws, id)
    return {
        **{key: value for key, value in entry.items() if key not in {"look", "last", "unread"}},
        **({} if "members" in entry else {"routines": routines(id)}),
    }


def _apply_routine_trigger(bots, original, value, rule, bot, now):
    if value.get("source"):
        if not bot or value["source"] not in bots.sources:
            raise ContractError(
                "invalid_input", t("Choose an available trigger source for this bot")
            )
        params = value.get("params", {})
        errors = list(
            Draft202012Validator(bots.sources[value["source"]]["params"]).iter_errors(params)
        )
        if errors:
            raise ContractError("invalid_input", errors[0].message)
        changed_source = (
            original.get("source") != value["source"] or original.get("params") != params
        )
        rule.update(
            kind="event",
            source=value["source"],
            params=params,
            cursor=None if changed_source else original.get("cursor"),
        )
        return
    rule.update(
        kind="schedule",
        rrule=text_value(value.get("rrule"), t("Enter a recurrence")),
        zone=text_value(value.get("zone"), t("Enter a time zone")),
    )
    rule["nextDue"] = next_due(rule["rrule"], rule["zone"], rule["start"], now)


def save_routine(bots, ws, args, *, key=None):
    original = bots.routine(ws, args["id"]) if args.get("id") else {}
    value = {**original, **args}
    bot = value.get("botId")
    if bot:
        conversation = bots.line(ws, bots.entry(ws, bot, "bot"), bot)
    else:
        conversation = text_value(
            value.get("conversationId"), t("Enter the conversation for this routine")
        )
        bots.store.conversation(conversation, ws)
    now = time.time()
    rule = {
        "id": original.get("id") or key or identity(),
        "botId": bot,
        "conversationId": conversation,
        "name": text_value(value.get("name"), t("Enter a routine name")),
        "instruction": text_value(value.get("instruction"), t("Enter an instruction")),
        "when": text_value(
            value.get("when"), t("Enter the trigger in the when field, in your own words")
        ),
        "active": value.get("active", True),
        "start": value.get("start", now),
        "nextDue": None,
    }
    if type(rule["active"]) is not bool:
        raise ContractError("invalid_input", t("Active must be boolean"))
    _apply_routine_trigger(bots, original, value, rule, bot, now)
    with bots.store.transaction():
        bots.write_routine(ws, rule)
    bots.worker.ensure(ws)
    return {"id": rule["id"]}


def test_routine(bots, ws, key, *, run=None):
    rule = bots.routine(ws, key)
    if not rule["botId"] or bots.entry(ws, rule["botId"])["paused"]:
        raise ContractError("conflict", t("Resume this bot before testing its routine"))
    cause = {"kind": "you", "routine": rule["name"], "routineId": rule["id"], "test": True}
    with bots.store.transaction():
        result = bots.worker.queue(
            ws,
            rule["botId"],
            rule["botId"],
            rule["conversationId"],
            cause,
            rule["instruction"],
            time.time(),
            key=run,
        )
    bots.worker.ensure(ws)
    return {"id": result}


def resume_routine(bots, ws, routine):
    now = time.time()
    if routine["kind"] == "event":
        return {
            **routine,
            "cursor": None,
            "subscriptionVersion": routine.get("subscriptionVersion", 0) + 1,
        }
    cause, next_time = due_run(routine, now, True, True)
    if cause:
        cause["kind"] = "schedule"
        bots.worker.queue(
            ws,
            routine["botId"],
            routine["botId"] or routine["conversationId"],
            routine["conversationId"],
            cause,
            routine["instruction"],
            now,
            skipped=True,
        )
        return {**routine, "nextDue": next_time}
    return routine


def toggle_routine(bots, ws, key, active):
    if type(active) is not bool:
        raise ContractError("invalid_input", t("Active must be true or false"))
    value = bots.routine(ws, key)
    with bots.store.transaction():
        if active and not value["active"]:
            value = bots.resume_routine(ws, value)
        bots.write_routine(ws, {**value, "active": active})
    bots.worker.ensure(ws)


def list_schedules(bots, ws):
    result = []
    for r in decode_rows(
        bots.db.execute(
            "SELECT value FROM bot_routines WHERE workspace=? AND bot IS NULL ORDER BY rowid",
            (ws,),
        )
    ):
        due = (
            datetime.fromtimestamp(r["nextDue"], ZoneInfo(r["zone"])).strftime("%Y-%m-%d %H:%M")
            + " "
            + r["zone"]
            if r["nextDue"]
            else "—"
        )
        unavailable_reason = None
        try:
            conv = bots.store.conversation(r["conversationId"], ws)
            if not conv.get("modelId"):
                unavailable_reason = t("No model selected for this chat.")
            else:
                bots.agent.catalogue.model(conv["modelId"])
        except ContractError:
            unavailable_reason = t("The selected model is no longer available.")
        result.append(
            {
                "id": r["id"],
                "name": r["name"],
                "chat": r["conversationId"],
                "on": r["active"],
                "when": r["when"] if r["zone"] in r["when"] else r["when"] + " · " + r["zone"],
                "next": due,
                "unavailable": unavailable_reason is not None,
                "unavailableReason": unavailable_reason,
            }
        )
    return result
