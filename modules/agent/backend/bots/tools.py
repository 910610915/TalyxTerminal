"""Private graph tools for managing the user's bots, groups and chat schedules."""

from langchain_core.tools import StructuredTool

from ..store import encode
from .tool_handlers import (
    BotToolContext,
    dispatch_manage,
    handle_delete,
    handle_record_ledger,
    handle_record_lesson,
)


def _core_tools(ctx: BotToolContext) -> list[StructuredTool]:
    async def read(id: str | None = None):
        """Without id: this workspace's bots (each with its routines: name, when, on or off, next run), groups, this
        chat's own schedules and the module events a bot routine can follow. With id: that bot, group, routine or event
        source in full (a bot's duty, skills, knowledge, settings and routines' instructions; an event's params)."""
        return encode(ctx.bots.directory(ctx.ws, ctx.owner, id))

    async def manage(operation: str, value: dict):
        """Manage the user's bots or schedules. create_bot takes name, intro and duty and optionally chosen skills and knowledge. set_duty takes id and duty;
        use only on creation or at the user's explicit request.
        set_resources takes id and the chosen skills (names) and knowledge (virtual paths).
        post_to_group sends a message to a group this bot belongs to; takes groupId and text.
        Mention a member as [[ref:member id]] to wake it. Use when the duty specifies a different destination.
        create_group takes member IDs. save_routine takes name, instruction, when (user's wording), zone (IANA),
        rrule (RFC 5545 e.g. FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0;BYSECOND=0), optional start
        (Unix seconds), optional id to edit. For a bot's module event supply source
        and params instead of zone and rrule. botId targets a bot; otherwise the routine belongs to this chat.
        toggle_routine takes id and active. run_routine takes the id of a bot's routine and runs it once now, as its
        Test run does: the run shows in that bot's runs, the way the schedule will run it.
        move_to_bot takes name,intro,duty and moves this chat's schedules to it."""
        return await dispatch_manage(ctx, operation, value)

    async def delete(id: str, kind: str):
        """Delete a routine (kind=routine) or a bot or group (kind=bot or group) by its workspace ID."""
        return await handle_delete(ctx, id, kind)

    return [
        StructuredTool.from_function(coroutine=handler, name=name)
        for name, handler in (("bot_read", read), ("bot_manage", manage), ("bot_delete", delete))
    ]


def _experience_tools(ctx: BotToolContext) -> list[StructuredTool]:
    async def record_ledger(
        hypothesis: str,
        done: str,
        result: str,
        event: str = "backtest",
        run_label: str | None = None,
    ) -> str:
        """Append one concise natural-language ledger entry to this bot's experience ledger.md (append-only).
        Use ONLY after finishing a real experiment, backtest comparison, or bug fix — never for routine chat or quote checks.
        System run metrics and run links are attached automatically."""
        return await handle_record_ledger(
            ctx, hypothesis=hypothesis, done=done, result=result, event=event, run_label=run_label
        )

    async def record_lesson(
        text: str,
        when: str,
        task_id: str,
        run_id: str = "",
        state: str = "pending",
        lesson_id: str | None = None,
        note: str = "",
        supersedes_id: str | None = None,
    ) -> str:
        """Record or update one lesson in this bot's experience lessons.md (never touches memory or skills).
        Use ONLY for genuine pitfalls, user corrections, or verified counterintuitive findings.
        Check existing L-xxx IDs first: pass lesson_id to merge a synonymous lesson and increment its count,
        or pass state='contradicted'/'superseded' or supersedes_id to demote a refuted older lesson."""
        return await handle_record_lesson(
            ctx,
            text=text,
            when=when,
            task_id=task_id,
            run_id=run_id,
            state=state,
            lesson_id=lesson_id,
            note=note,
            supersedes_id=supersedes_id,
        )

    return [
        StructuredTool.from_function(coroutine=record_ledger, name="experience_record_ledger"),
        StructuredTool.from_function(coroutine=record_lesson, name="experience_record_lesson"),
    ]


def bot_tools(service, turn):
    conversation = service.execution_conversation(turn)
    ctx = BotToolContext(
        service=service,
        bots=service.bots,
        turn=turn,
        ws=turn["workspaceId"],
        owner=conversation.get("botId"),
    )
    tools = _core_tools(ctx)
    if ctx.owner:
        bot_def = ctx.bots.entry(ctx.ws, ctx.owner, "bot")
        if ctx.bots.experience.mode(bot_def) != "off":
            tools.extend(_experience_tools(ctx))
    return tools
