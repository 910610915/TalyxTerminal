"""The Bot panel's private read model and commands."""

import asyncio
import base64
import binascii
import json
import time
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from talyx_sdk import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.jobs import spawn_detached

from ..changes import humanize_action, is_raw_action_label
from ..skills import SkillsService
from .records import decode_rows, humanize_source, stamp

MAX_BOT_RUNS = 200
MAX_THREAD_WAKES = 200


def wake_label(cause):
    return cause.get("routine") or {
        "you": t("Your messages"),
        "mention": t("Other bots"),
        "resumed": t("Resumed runs"),
    }.get(cause["kind"], cause["kind"])


def present_wake(cause, bots=None):
    if cause["kind"] == "catchup":
        due = cause["due"]
        return {
            **{k: v for k, v in cause.items() if k != "events"},
            "due": stamp(due) if isinstance(due, (int, float)) else due,
        }
    if cause["kind"] == "event":
        raw_event = str(cause.get("event") or "").strip()
        source_id = cause.get("source") or (
            "platform.signals.events"
            if raw_event in {"signals.events", "platform.signals.events"}
            else ""
        )
        raw_events = cause.get("events") if isinstance(cause.get("events"), list) else []
        first_ev = raw_events[0] if raw_events and isinstance(raw_events[0], dict) else None
        channel_name = cause.get("channelName")
        channel_id = (
            first_ev.get("channelId")
            if first_ev and isinstance(first_ev.get("channelId"), str)
            else cause.get("channelId")
        )
        if (
            isinstance(channel_id, str)
            and channel_id
            and bots
            and isinstance(bots.signal_channels.get(channel_id), dict)
        ):
            live_name = bots.signal_channels[channel_id].get("name")
            if isinstance(live_name, str) and live_name.strip():
                channel_name = live_name.strip()
        if not channel_name and first_ev:
            if isinstance(first_ev.get("channelName"), str) and first_ev["channelName"].strip():
                channel_name = first_ev["channelName"].strip()
        summary = {k: v for k, v in cause.items() if k != "events"}
        needs_humanize = (
            bool(channel_name)
            or not raw_event
            or raw_event in {"signals.events", "platform.signals.events"}
            or (source_id and raw_event in {source_id, source_id.partition(".")[2]})
        )
        if needs_humanize:
            display = channel_name or humanize_source(
                source_id or raw_event,
                bots.sources.get(source_id) if (bots and source_id) else None,
                event=first_ev,
                signal_channels=bots.signal_channels if bots else None,
            )
            summary["event"] = display
        if isinstance(channel_id, str) and channel_id:
            summary["channelId"] = channel_id
        if channel_name:
            summary["channelName"] = channel_name
        return summary
    if "events" in cause:
        return {k: v for k, v in cause.items() if k != "events"}
    return cause


def _aggregate_monthly_spend(bots, ws, key, budget, costs, time_zone):
    """Aggregate the bot's full-month spend and run counts without being truncated by MAX_BOT_RUNS (LIMIT 200)."""
    year, month_num = map(int, budget["month"].split("-"))
    month_start = datetime(year, month_num, 1, tzinfo=time_zone).timestamp()
    month_end = datetime(year + month_num // 12, month_num % 12 + 1, 1, tzinfo=time_zone).timestamp()
    cost_turn_ids = [tid for tid in costs if tid]
    if cost_turn_ids:
        placeholders = ",".join("?" for _ in cost_turn_ids)
        spend_rows = bots.db.execute(
            f"SELECT w.queued, w.turn_id, "
            f"json_extract(w.cause, '$.kind') AS cause_kind, "
            f"json_extract(w.cause, '$.routine') AS cause_routine, "
            f"json_extract(t.value, '$.startedAt') AS started_at "
            f"FROM bot_wakes w LEFT JOIN turns t ON w.turn_id=t.id "
            f"WHERE w.workspace=? AND w.bot=? AND ("
            f"  (w.queued >= ? AND w.queued < ?) OR w.turn_id IN ({placeholders})"
            f")",
            (ws, key, month_start - 86400, month_end + 86400, *cost_turn_ids),
        ).fetchall()
    else:
        spend_rows = bots.db.execute(
            "SELECT w.queued, w.turn_id, "
            "json_extract(w.cause, '$.kind') AS cause_kind, "
            "json_extract(w.cause, '$.routine') AS cause_routine, "
            "json_extract(t.value, '$.startedAt') AS started_at "
            "FROM bot_wakes w LEFT JOIN turns t ON w.turn_id=t.id "
            "WHERE w.workspace=? AND w.bot=? AND w.queued >= ? AND w.queued < ?",
            (ws, key, month_start - 86400, month_end + 86400),
        ).fetchall()
    month = defaultdict(lambda: {"runs": 0, "amounts": defaultdict(Decimal), "unpriced": False})
    totals = defaultdict(Decimal)
    matched_turns: set[str] = set()
    for row in spend_rows:
        turn_id = row["turn_id"]
        if turn_id:
            matched_turns.add(turn_id)
        start = row["started_at"] or row["queued"]
        _, amounts, unpriced = costs.get(turn_id, (0, {}, False))
        started_this_month = datetime.fromtimestamp(start, time_zone).strftime("%Y-%m") == budget["month"]
        if started_this_month or amounts or unpriced:
            label = wake_label({"kind": row["cause_kind"] or "", "routine": row["cause_routine"]})
            part = month[label]
            part["runs"] += int(started_this_month)
            part["unpriced"] |= unpriced
            for currency, amount in amounts.items():
                part["amounts"][currency] += amount
        for currency, amount in amounts.items():
            totals[currency] += amount
    unpriced_extra = False
    for turn_id, (_, amounts, unpriced) in costs.items():
        if turn_id in matched_turns:
            continue
        unpriced_extra |= unpriced
        for currency, amount in amounts.items():
            totals[currency] += amount
    return month, totals, unpriced_extra


def project_bot(bots, ws, bot, ws_path=None, *, experience_summary=None):
    key = bot["id"]
    rows = bots.db.execute(
        "SELECT w.*,t.state,t.value FROM bot_wakes w LEFT JOIN turns t ON w.turn_id=t.id "
        "WHERE w.workspace=? AND w.bot=? ORDER BY w.queued DESC LIMIT ?",
        (ws, key, MAX_BOT_RUNS),
    ).fetchall()
    ledger = bots.agent.usage
    budget = ledger.group_status(key)
    costs = ledger.run_costs(key, budget["month"])
    time_zone = ZoneInfo(ledger.settings()["timezone"])
    effects_by_turn = defaultdict(list)
    turn_ids = [row["turn_id"] for row in rows if row["turn_id"]]
    if turn_ids:
        placeholders = ",".join("?" for _ in turn_ids)
        change_rows = bots.db.execute(
            f"SELECT ch.turn_id,ch.owner,ch.object_id,ch.item,ch.undone FROM turn_changes ch "
            f"WHERE ch.turn_id IN ({placeholders}) ORDER BY ch.rowid",
            turn_ids,
        ).fetchall()
        parsed_rows = [(turn_id, owner, object_id, json.loads(raw), undone) for turn_id, owner, object_id, raw, undone in change_rows]
        irreversible_objects = {
            (turn_id, owner, object_id)
            for turn_id, owner, object_id, item, _undone in parsed_rows
            if object_id is not None and not item["reversible"]
        }
        for turn_id, owner, object_id, item, undone in parsed_rows:
            label = item["label"]
            raw_action = item.get("action")
            if raw_action is None and item.get("objectId") is None and item.get("openTarget") is None and isinstance(label, str) and is_raw_action_label(label):
                raw_action = label
                label = humanize_action(label)
            reversible = bool(item["reversible"]) and (
                object_id is None or (turn_id, owner, object_id) not in irreversible_objects
            )
            effect = {
                "id": item["callId"],
                "kind": "memory" if item.get("memory") else "change",
                "label": label,
                "what": item.get("kind"),
                "undone": bool(undone),
                "reversible": reversible,
            }
            if raw_action is not None:
                effect["action"] = raw_action
            effects_by_turn[turn_id].append(effect)
    month, totals, unpriced_extra = _aggregate_monthly_spend(bots, ws, key, budget, costs, time_zone)
    runs = []
    for row in rows:
        cause = json.loads(row["cause"])
        turn = json.loads(row["value"]) if row["value"] else {}
        start = turn.get("startedAt") or row["queued"]
        duration = max(0, int((turn.get("finishedAt") or time.time()) - start))
        # Costs are this month's, as the budget counts them; an older run shows its tokens nowhere here.
        tokens, amounts, unpriced = costs.get(row["turn_id"], (0, {}, False))
        outcome = row["result"] or {
            "waiting_approval": "waiting",
            "failed": "failed",
            "cancelled": "stopped",
        }.get(row["state"], "running")
        amounts_text = [f"{amount:.4f} {currency}" for currency, amount in sorted(amounts.items())]
        if unpriced:
            amounts_text.append(t("Unpriced usage"))
        effects = effects_by_turn[row["turn_id"]]
        runs.append(
            {
                "id": row["id"],
                "at": stamp(start),
                "wake": present_wake(cause, bots),
                "outcome": outcome,
                "duration": t("{minutes}m {seconds}s", minutes=duration // 60, seconds=duration % 60),
                "cost": ", ".join(amounts_text),
                "tokens": f"{tokens:,}",
                "effects": effects,
                "notice": json.loads(row["notice"]) if row["notice"] else None,
            }
        )
    routines = []
    unavailable_reasons = []
    for routine in decode_rows(
        bots.db.execute(
            "SELECT value FROM bot_routines WHERE workspace=? AND bot=? ORDER BY rowid", (ws, key)
        )
    ):
        when = routine["when"] + (
            " · " + routine["zone"]
            if routine["kind"] == "schedule" and routine["zone"] not in routine["when"]
            else ""
        )
        trigger_unavailable = routine["kind"] == "event" and routine["source"] not in bots.sources
        sub_error = routine.get("subscriptionError")
        channel_error = None
        live_channel_name = None
        if routine["kind"] == "event" and routine.get("source") == "platform.signals.events":
            cid = (routine.get("params") or {}).get("channelId")
            if isinstance(cid, str) and cid:
                ch = bots.signal_channels.get(cid)
                if isinstance(ch, dict):
                    ch_name = ch.get("name")
                    if isinstance(ch_name, str) and ch_name.strip():
                        live_channel_name = ch_name.strip()
                    if ch.get("state") == "error":
                        channel_error = (ch.get("problem") or "").strip() or t("Signal channel connection error.")
                    elif not ch.get("enabled", True) and not sub_error:
                        channel_error = t("Signal channel is disabled.")
        if live_channel_name and (
            when.startswith(("External signal · ", t("External signal") + " · "))
            or when in {"External signal", t("External signal")}
        ):
            when = f"{t('External signal')} · {live_channel_name}"
        effective_error = sub_error or channel_error
        if trigger_unavailable:
            when += " · " + t("Trigger unavailable")
            if routine.get("active"):
                unavailable_reasons.append(t("Trigger source for {name} is unavailable.", name=routine["name"]))
        elif effective_error and routine.get("active"):
            unavailable_reasons.append(t("{name}: {reason}", name=routine["name"], reason=effective_error))
        source_label = (
            humanize_source(
                routine["source"],
                bots.sources.get(routine["source"]),
                params=routine.get("params"),
                signal_channels=bots.signal_channels,
            )
            if routine["kind"] == "event"
            else None
        )
        next_label = None
        if routine["nextDue"]:
            if routine["kind"] == "schedule" and routine.get("zone"):
                next_label = datetime.fromtimestamp(routine["nextDue"], ZoneInfo(routine["zone"])).strftime("%Y-%m-%d %H:%M") + " " + routine["zone"]
            else:
                next_label = stamp(routine["nextDue"])
        routines.append(
            {
                **routine,
                "when": [when],
                "next": next_label,
                "sourceLabel": source_label,
                **({"channelName": live_channel_name} if live_channel_name else {}),
                "unavailable": trigger_unavailable or bool(effective_error),
                "unavailableReason": (
                    t("Trigger source is unavailable.")
                    if trigger_unavailable
                    else effective_error
                ),
            }
        )
    model_id = bot["model"] or ""
    model_unavailable = False
    if not model_id:
        model_unavailable = True
        unavailable_reasons.insert(0, t("No model selected. Choose a model in Bot settings."))
    else:
        try:
            bots.agent.catalogue.model(model_id)
        except ContractError:
            model_unavailable = True
            unavailable_reasons.insert(0, t("The selected model was removed. Choose another model in Bot settings."))
    has_waiting_approval = bots.db.execute(
        "SELECT 1 FROM approvals a JOIN bot_lines l ON l.conversation=a.conversation "
        "WHERE l.bot=? AND a.state='waiting' LIMIT 1",
        (key,),
    ).fetchone() is not None
    state = "idle"
    if runs:
        state = {"failed": "failed", "running": "running", "waiting": "approval"}.get(
            runs[0]["outcome"], "idle"
        )
    if any(run["outcome"] == "waiting" for run in runs) or has_waiting_approval:
        state = "approval"
    elif any(run["outcome"] == "running" for run in runs):
        state = "running"
    if model_unavailable:
        final_state = "unavailable"
    elif bot["paused"] or budget["paused"]:
        final_state = "paused"
    else:
        final_state = state
    rules = set()
    for (line,) in bots.db.execute("SELECT conversation FROM bot_lines WHERE bot=?", (key,)):
        rules.update(r["action"] for r in bots.agent.permissions.list(line))
    return {
        **{k: v for k, v in bot.items() if k != "subagents"},
        "experienceMode": bots.experience.mode(bot),
        "experienceFolder": bots.experience.folder_virtual(bot),
        "experience": experience_summary if experience_summary is not None else bots.experience.summary_sync(ws, bot, ws_path),
        "model": model_id,
        "state": final_state,
        "unavailableReason": " ".join(unavailable_reasons) if unavailable_reasons else None,
        "runs": runs,
        "routines": routines,
        "allowed": sorted(rules),
        "spend": {
            "month": float(budget["spent"]) if budget["spent"] is not None else None,
            "currency": budget["currency"],
            "amounts": {k: str(v) for k, v in sorted(totals.items())},
            "unpriced": unpriced_extra or any(v["unpriced"] for v in month.values()),
            "limit": float(budget["monthlyLimit"]) if budget["monthlyLimit"] is not None else None,
            "parts": [{"label": label, "runs": value["runs"], "unpriced": value["unpriced"],
                       "amounts": {k: str(v) for k, v in sorted(value["amounts"].items())}} for label, value in month.items()],
        },
    }


def thread(bots, ws, line):
    bots.entry(ws, line)
    blocks = []
    for row in bots.db.execute(
        "SELECT m.*, w.id AS graph_result FROM bot_messages m LEFT JOIN bot_wakes w ON w.turn_id=m.turn_id AND w.line=m.line AND w.bot=m.speaker WHERE m.workspace=? AND m.line=? ORDER BY m.seq",
        (ws, line),
    ):
        if row["graph_result"]:
            continue  # the answer and its tools are projected together below
        key = f"message-{row['seq']}"
        item = {
            "kind": "user" if row["speaker"] is None else "answer",
            "id": key,
            "text": row["text"],
            "refs": {},
        }
        blocks.append(
            {
                "id": key,
                "at": stamp(row["at"]),
                "time": row["at"],
                "bot": row["speaker"],
                "items": [item],
                "reply": json.loads(row["reply"]) if row["reply"] else None,
            }
        )
    running = False
    for row in bots.db.execute(
        "SELECT * FROM bot_wakes WHERE workspace=? AND line=? AND turn_id IS NOT NULL ORDER BY queued DESC LIMIT ?",
        (ws, line, MAX_THREAD_WAKES),
    ):
        if row["result"] == "skipped":
            continue
        turn = bots.store.turn(row["turn_id"])
        values = [
            {**bots.store.with_materials(card), "turnId": turn["id"]}
            for card in decode_rows(
                bots.db.execute(
                    "SELECT value FROM cards WHERE turn_id=? AND "
                    "COALESCE(json_extract(value,'$.role'),'')!='user' ORDER BY created,rowid",
                    (turn["id"],),
                )
            )
        ]
        running |= turn["state"] in {"queued", "running"}
        is_quiet = row["result"] == "quiet" or any(
            c.get("role") == "assistant" and c.get("text", "").strip() == "NO_REPLY" for c in values
        )
        if is_quiet:
            has_surface_card = any(c.get("type") in {"approval", "experience_promoted"} for c in values)
            if not has_surface_card:
                continue
            values = [
                c for c in values
                if not (c.get("role") == "assistant" and c.get("text", "").strip() == "NO_REPLY")
            ]
        if not values:
            continue
        turn_wake = turn.get("wake")
        presented_turn = (
            {**turn, "wake": present_wake(turn_wake, bots)}
            if isinstance(turn_wake, dict) and turn_wake.get("kind") != "user"
            else turn
        )
        snapshot = {
            "conversation": bots.store.describe(bots.store.conversation(row["conversation"], ws)),
            "turns": [presented_turn],
            "cards": values,
            "watermark": 0,
            "nextBefore": None,
        }
        blocks.append(
            {
                "id": row["id"],
                "bot": row["bot"],
                "at": stamp(row["queued"]),
                "time": row["queued"],
                "wake": present_wake(json.loads(row["cause"]), bots),
                "snapshot": snapshot,
            }
        )
    return {"id": line, "running": running, "blocks": sorted(blocks, key=lambda item: item["time"])}


async def library(bots, ws):
    folder = Path(await bots.agent.ctx.platform.workspace_folder(ws))

    folders = bots.agent.files.folders(ws)
    skills = [
        {"name": s["name"], "detail": s["description"], "place": "global"}
        for s in bots.agent.skills.snapshot()["items"]
    ]
    local = folder / "skills"
    if local.is_dir():
        skills.extend(
            {"name": s["name"], "detail": s["description"], "place": "workspace"}
            for s in SkillsService(local).snapshot()["items"]
        )

    def files():
        result = []
        mounts = [
            ("/workspace", folder, "workspace"),
            *[
                (
                    f"/knowledge/{row['id']}",
                    Path(row["path"]),
                    "workspace" if row["workspace"] else "global",
                )
                for row in folders
            ],
        ]
        for prefix, path, place in mounts:
            if not path.is_dir():
                continue
            for item in [path, *path.rglob("*")]:
                if not item.resolve().is_relative_to(path.resolve()):
                    continue
                is_dir = item.is_dir()
                result.append(
                    {
                        "path": prefix
                        + ("/" + item.relative_to(path).as_posix() if item != path else ""),
                        "label": path.name if item == path else item.relative_to(path).as_posix(),
                        "folder": path.name,
                        "place": place,
                        "kind": "folder" if is_dir else "file",
                        "size": "" if is_dir else f"{item.stat().st_size:,} B",
                    }
                )
        return result

    skills = list({skill["name"]: skill for skill in skills}.values())
    try:
        raw_signal_channels = await bots.agent.ctx.call("platform.signals.channels", {})
    except ContractError:
        raw_signal_channels = None
    if isinstance(raw_signal_channels, list):
        signal_channels = [
            {
                "channelId": ch["channelId"],
                "name": ch["name"],
                "kind": ch["kind"],
                "enabled": bool(ch.get("enabled", True)),
                "state": ch.get("state", "listening"),
                "problem": ch.get("problem"),
            }
            for ch in raw_signal_channels
            if isinstance(ch, dict) and ch.get("channelId")
        ]
        bots.signal_channels = {ch["channelId"]: ch for ch in signal_channels}
        bots.signal_channels_loaded = True
    else:
        signal_channels = [
            {
                "channelId": ch["channelId"],
                "name": ch["name"],
                "kind": ch["kind"],
                "enabled": bool(ch.get("enabled", True)),
                "state": ch.get("state", "listening"),
                "problem": ch.get("problem"),
            }
            for ch in bots.signal_channels.values()
            if isinstance(ch, dict) and ch.get("channelId")
        ]
    event_sources = [
        {
            "id": source_id,
            "label": humanize_source(source_id, meta),
            "description": meta.get("description", ""),
            "params": meta.get("params", {}),
        }
        for source_id, meta in bots.sources.items()
    ]
    return {
        "knowledge": await asyncio.to_thread(files),
        "writableFolders": bots.experience.writable_folders(ws, folder),
        "skills": skills,
        "channels": await bots.agent.ctx.call("platform.notifications.channels", {}),
        "signalChannels": signal_channels,
        "eventSources": event_sources,
    }


async def upload(bots, ws, args):
    bot = bots.entry(ws, args["id"], "bot")
    name = args["name"]
    if not isinstance(name, str) or Path(name).name != name or name in {".", "..", ""}:
        raise ContractError("invalid_input", t("Choose a file name"))
    folder = Path(await bots.agent.ctx.platform.workspace_folder(ws))
    path = (folder / name).resolve()
    if path.parent != folder.resolve():
        raise ContractError("invalid_input", t("The upload must stay in the workspace folder"))
    try:
        data = base64.b64decode(args["data"], validate=True)
        with path.open("xb") as stream:
            stream.write(data)
    except FileExistsError as exc:
        raise ContractError(
            "conflict", t("A file with this name already exists in the workspace")
        ) from exc
    except (ValueError, binascii.Error) as exc:
        raise ContractError("invalid_input", t("Could not read the uploaded file")) from exc
    await bots.patch(ws, bot["id"], {"knowledge": [*bot["knowledge"], "/workspace/" + name]})


async def dispatch(bots, ws, operation, args):
    if ws is None:
        raise ContractError("invalid_target", t("Open a workspace to use Bots"))
    if not isinstance(args, dict):
        raise ContractError("invalid_input", t("Bot requests require an object"))
    if operation == "list":
        entries = bots.entries(ws)
        ws_path = None
        try:
            ws_path = Path(await bots.agent.ctx.platform.workspace_folder(ws))
        except ContractError:
            ws_path = None
        bot_entries = [v for v in entries if "duty" in v]
        summaries = await asyncio.gather(*(bots.experience.summary(ws, v, ws_path) for v in bot_entries))
        return {
            "bots": [
                project_bot(bots, ws, v, ws_path, experience_summary=summary)
                for v, summary in zip(bot_entries, summaries, strict=True)
            ],
            "groups": [v for v in entries if "members" in v],
            "sections": [
                r[0]
                for r in bots.db.execute(
                    "SELECT name FROM bot_sections WHERE workspace=? ORDER BY rowid", (ws,)
                )
            ],
        }
    if operation == "read":
        return thread(bots, ws, args["id"])
    if operation == "library":
        return await library(bots, ws)
    if operation == "upload":
        return await upload(bots, ws, args)
    if operation == "presence":
        line = args.get("id")
        if line:
            entry = bots.entry(ws, line)
            with bots.store.transaction():
                bots.put(
                    ws, "group" if "members" in entry else "bot", {**entry, "unread": False}
                )
        panels = bots.visible.setdefault(ws, {})
        panel = args.get("panelId") or ""
        if line:
            panels[panel] = line
        else:
            panels.pop(panel, None)
        return None
    if operation == "create":
        return bots.make_bot(ws, args)
    if operation == "create_group":
        return bots.make_group(ws, args["members"])
    if operation == "patch":
        return await bots.patch(ws, args["id"], args["changes"])
    if operation == "delete":
        return await bots.delete_entry(ws, args["id"])
    if operation == "section":
        return bots.section(ws, args.get("old"), args.get("name"))
    if operation == "recipients":
        entry, _, _, _, targets = bots.recipients(ws, args)
        with bots.store.transaction():
            return {key: bots.line(ws, bots.entry(ws, key), entry["id"]) for key in targets}
    if operation == "test_routine":
        return await bots.test_routine(ws, args["id"])
    if operation == "send":
        return await bots.send(ws, args)
    if operation == "stop":
        return await bots.stop(ws, args["id"])
    if operation == "schedules":
        return bots.schedules(ws)
    if operation == "save_routine":
        await bots.ensure_signal_channels_for_routine(ws, args)
        return bots.save_routine(ws, args)
    if operation == "toggle_routine":
        return bots.toggle_routine(ws, args["id"], args["active"])
    if operation == "delete_routine":
        bots.routine(ws, args["id"])
        with bots.store.transaction():
            bots.db.execute("DELETE FROM bot_routines WHERE id=?", (args["id"],))
            # Its wakes still waiting in the queue go with it; a run already started finishes.
            bots.db.execute("UPDATE bot_wakes SET result='stopped' WHERE workspace=? AND turn_id IS NULL AND result IS NULL "
                            "AND json_extract(cause,'$.routineId')=?", (ws, args["id"]))
        bots.worker.cancel_routine_subscription(ws, args["id"])
        bots.worker.signal(ws)
        bots.changed(ws)
        return None
    if operation == "retry":
        row = bots.db.execute(
            "SELECT conversation,turn_id FROM bot_wakes WHERE workspace=? AND id=? AND result='failed'",
            (ws, args["id"]),
        ).fetchone()
        if row is None:
            raise ContractError("conflict", t("This bot run cannot be retried now"))
        await bots.agent.card_decision("retry", {"conversationId": row[0], "cardId": args["cardId"]}, ws)
        with bots.store.transaction():
            bots.db.execute("UPDATE bot_wakes SET result=NULL WHERE id=?", (args["id"],))
        bots.worker.ensure(ws)
        bots.changed(ws)
        return None
    if operation == "revert_run":
        row = bots.db.execute(
            "SELECT conversation,turn_id FROM bot_wakes WHERE id=? AND workspace=?",
            (args["id"], ws),
        ).fetchone()
        if not row or not row["turn_id"]:
            raise ContractError("not_found", t("This run's changes are unavailable"))
        try:
            return await bots.agent.changes.revert(ws, row[0], row[1], args["direction"])
        finally:
            bots.changed(ws)
    if operation == "experience_read":
        return await bots.experience.read(ws, args["id"])
    if operation == "experience_save_file":
        return await bots.experience.save_file(ws, args["id"], args["file"], args["content"])
    if operation == "experience_consolidate":
        return await bots.experience.consolidate(ws, args["id"], force=bool(args.get("force", True)))
    if operation == "experience_rollback":
        return await bots.experience.rollback(ws, args["id"], args.get("backupId"))
    if operation == "experience_open_folder":
        bot_def = bots.entry(ws, args["id"], "bot")
        exp_dir, _ = await bots.experience.resolve_dir(ws, bot_def)
        exp_dir.mkdir(parents=True, exist_ok=True)
        file_kind = args.get("file")
        target_path = exp_dir / f"{file_kind}.md" if file_kind in {"lessons", "ledger"} else exp_dir
        if target_path.is_file():
            await asyncio.to_thread(spawn_detached, ["explorer.exe", "/select,", str(target_path)])
        else:
            await asyncio.to_thread(spawn_detached, ["explorer.exe", str(exp_dir)])
        return {}
    raise ContractError("invalid_input", t("Unknown bot operation"))
