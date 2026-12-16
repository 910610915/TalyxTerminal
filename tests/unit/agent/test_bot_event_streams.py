"""Unit tests for Agent Bot event-stream lifecycle, external signals, backoff, recovery, and prompt truncation."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend.bots.api import MAX_BOT_RUNS, MAX_THREAD_WAKES, dispatch, present_wake
from modules.agent.backend.bots.worker import (
    MAX_BACKLOG_EVENTS,
    MAX_EVENT_PROMPT_BYTES,
    TERMINAL_SUBSCRIPTION_ERRORS,
    format_observed_events,
    truncate_event_for_prompt,
)
from modules.agent.backend.store import encode
from tests.unit.test_agent_runtime import WORKSPACE, agent, settled

SIGNAL_SOURCE_SPEC = {
    "name": "signals.events",
    "moduleName": "TALYX",
    "description": "External signal stream. Without a cursor, emits only new signals arriving from now on.",
    "params": {
        "type": "object",
        "properties": {"channelId": {"type": ["string", "null"]}},
        "additionalProperties": False,
    },
}


class QueueStream:
    """Controllable async stream mimicking platform.signals.events."""

    def __init__(self, cursor=None):
        self.cursor = cursor
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def push(self, item, cursor=None):
        self.queue.put_nowait(("item", item, cursor))

    def fail(self, error: Exception):
        self.queue.put_nowait(("error", error, None))

    def finish(self):
        self.queue.put_nowait(("end", None, None))

    async def __aiter__(self):
        while True:
            kind, value, cursor = await self.queue.get()
            if kind == "item":
                if cursor is not None:
                    self.cursor = cursor
                yield value
            elif kind == "error":
                raise value
            else:
                return

    async def close(self):
        self.closed = True


def _signal_record(seq: int, channel_id: str, channel_name: str, payload, *, content_type: str = "json"):
    return {
        "seq": seq,
        "signalId": f"rec-{seq}",
        "channelId": channel_id,
        "channelName": channel_name,
        "receivedAt": 1_734_000_000_000 + seq * 1000,
        "eventTime": 1_734_000_000_000 + seq * 1000,
        "contentType": content_type,
        "payload": payload,
    }


def test_bot_signal_event_triggers_on_plain_text_and_json_with_human_label(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Handled signal.")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            stream = QueueStream()

            async def subscribe(name, params, *, workspace, cursor):
                assert name == "platform.signals.events"
                assert params == {"channelId": "sig_tv01"}
                return stream

            service.ctx.subscribe = subscribe
            bot_id = bots.make_bot(WORKSPACE, {"name": "Signal Watcher", "model": "model"})["id"]
            routine_id = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Watch TradingView",
                    "when": "External signal · TradingView",
                    "instruction": "Analyze incoming signal.",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_tv01"},
                },
            )["id"]

            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
            stream.push(
                _signal_record(1, "sig_tv01", "TradingView", "BTC broke above 95000", content_type="text"),
                cursor="1",
            )
            stream.push(
                _signal_record(2, "sig_tv01", "TradingView", {"symbol": "BTCUSDT", "action": "buy", "price": 95000}),
                cursor="2",
            )

            async with asyncio.timeout(3):
                while bots.routine(WORKSPACE, routine_id)["cursor"] != "2":
                    await asyncio.sleep(0.01)

            await bots.worker.cancel_bot_subscriptions(WORKSPACE, bot_id)
            assert stream.closed

            await bots.worker.dispatch(WORKSPACE)
            conversation = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)
            await settled(service, conversation)
            await bots.worker.finish(WORKSPACE)

            prompt_text = str([m.content for m in service.model_runtime.chat_model.requests[-1]])
            assert "BTC broke above 95000" in prompt_text
            assert '"symbol":"BTCUSDT"' in prompt_text

            listed = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            assert len(listed["runs"]) == 1
            wake = listed["runs"][0]["wake"]
            assert wake["kind"] == "event"
            assert wake["event"] == "TradingView"
            assert wake["event"] not in {"signals.events", "platform.signals.events"}

            legacy = present_wake({"kind": "event", "event": "signals.events", "routine": "Old"}, bots)
            assert legacy["event"] == "External signal"
            legacy_full = present_wake({"kind": "event", "event": "platform.signals.events", "routine": "Old"}, bots)
            assert legacy_full["event"] == "External signal"

    asyncio.run(scenario())


@pytest.mark.parametrize("error_code", sorted(TERMINAL_SUBSCRIPTION_ERRORS))
def test_terminal_subscription_errors_stop_retry_and_project_unavailable(tmp_path, error_code):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="unused")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            subscribe_calls = 0

            async def subscribe(name, params, *, workspace, cursor):
                nonlocal subscribe_calls
                subscribe_calls += 1
                raise ContractError(error_code, f"Terminal failure: {error_code}")

            service.ctx.subscribe = subscribe
            bot_id = bots.make_bot(WORKSPACE, {"name": "Signal Bot", "model": "model"})["id"]
            routine_id = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Channel Listener",
                    "when": "External signal",
                    "instruction": "React to signal",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_dead"},
                },
            )["id"]

            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
            async with asyncio.timeout(3):
                while not bots.routine(WORKSPACE, routine_id).get("subscriptionError"):
                    await asyncio.sleep(0.01)

            # Subsequent reconciliation passes must NOT retry a terminal error.
            for _ in range(3):
                await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
                await asyncio.sleep(0.01)

            assert subscribe_calls == 1
            assert (WORKSPACE, routine_id) not in bots.worker.subs
            assert (WORKSPACE, routine_id) not in bots.worker.sub_retry

            listed = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            [routine] = listed["routines"]
            assert routine["unavailable"] is True
            assert routine["unavailableReason"] == f"Terminal failure: {error_code}"

    asyncio.run(scenario())


def test_signal_changes_auto_recovers_disabled_channel(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Recovered.")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            streams: list[QueueStream] = []
            enabled = False

            async def subscribe(name, params, *, workspace, cursor):
                if not enabled:
                    raise ContractError("channel_disabled", "Signal channel is disabled")
                stream = QueueStream(cursor=cursor)
                streams.append(stream)
                return stream

            service.ctx.subscribe = subscribe
            bot_id = bots.make_bot(WORKSPACE, {"name": "Auto Recover", "model": "model"})["id"]
            routine_id = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Alpha Signals",
                    "when": "External signal · Alpha",
                    "instruction": "Process signal",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_rec1"},
                },
            )["id"]

            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
            async with asyncio.timeout(3):
                while not bots.routine(WORKSPACE, routine_id).get("subscriptionError"):
                    await asyncio.sleep(0.01)

            listed = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            assert listed["routines"][0]["unavailable"] is True
            assert "disabled" in listed["routines"][0]["unavailableReason"].lower()

            # Re-enable channel and broadcast platform.signals.changes event.
            enabled = True
            await bots.worker.handle_signal_change(
                {
                    "kind": "updated",
                    "channelId": "sig_rec1",
                    "channel": {
                        "channelId": "sig_rec1",
                        "name": "Alpha Hook",
                        "kind": "webhook",
                        "enabled": True,
                        "state": "listening",
                    },
                }
            )
            recovered = bots.routine(WORKSPACE, routine_id)
            assert "subscriptionError" not in recovered
            assert "subscriptionErrorCode" not in recovered

            await bots.worker.subscriptions(WORKSPACE, [recovered])
            await asyncio.sleep(0)
            assert len(streams) == 1
            streams[0].push(_signal_record(7, "sig_rec1", "Alpha Hook", {"symbol": "AAPL", "action": "buy"}), cursor="7")
            async with asyncio.timeout(3):
                while bots.routine(WORKSPACE, routine_id)["cursor"] != "7":
                    await asyncio.sleep(0.01)

            await bots.worker.cancel_bot_subscriptions(WORKSPACE, bot_id)
            listed_after = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            assert listed_after["routines"][0]["unavailable"] is False
            assert listed_after["routines"][0]["unavailableReason"] is None

    asyncio.run(scenario())


def test_transient_error_uses_exponential_backoff_capped_at_60s(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="unused")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            attempts = 0

            async def subscribe(name, params, *, workspace, cursor):
                nonlocal attempts
                attempts += 1
                raise ContractError("unavailable", "Transient upstream timeout")

            service.ctx.subscribe = subscribe
            bot_id = bots.make_bot(WORKSPACE, {"name": "Retry Bot", "model": "model"})["id"]
            routine_id = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Flaky Stream",
                    "when": "External signal",
                    "instruction": "Handle",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_flaky"},
                },
            )["id"]

            expected_delays = [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
            for idx, expected_delay in enumerate(expected_delays, start=1):
                before = time.time()
                await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
                async with asyncio.timeout(3):
                    while (WORKSPACE, routine_id) not in bots.worker.sub_retry or bots.worker.sub_retry[
                        (WORKSPACE, routine_id)
                    ]["attempts"] != idx:
                        await asyncio.sleep(0.005)
                retry_info = bots.worker.sub_retry[(WORKSPACE, routine_id)]
                observed_delay = retry_info["next_at"] - before
                assert expected_delay - 0.5 <= observed_delay <= expected_delay + 1.0

                # Calling subscriptions() before backoff expires must not spawn another attempt.
                await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
                assert attempts == idx

                # Simulate time advancing past next_at for the next iteration.
                retry_info["next_at"] = time.time() - 1.0

            assert attempts == len(expected_delays)

    asyncio.run(scenario())


def test_pausing_bot_immediately_unsubscribes_and_writes_zero_skipped_wakes(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="unused")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            streams: list[QueueStream] = []

            async def subscribe(name, params, *, workspace, cursor):
                stream = QueueStream(cursor=cursor)
                streams.append(stream)
                return stream

            service.ctx.subscribe = subscribe
            bot_id = bots.make_bot(WORKSPACE, {"name": "Pausable", "model": "model"})["id"]
            routine_id = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Watch Signals",
                    "when": "External signal",
                    "instruction": "Check",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_p1"},
                },
            )["id"]

            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
            await asyncio.sleep(0)
            assert len(streams) == 1
            assert (WORKSPACE, routine_id) in bots.worker.subs

            # Pause the bot: active stream must be cancelled and closed immediately.
            await bots.patch(WORKSPACE, bot_id, {"paused": True})
            assert streams[0].closed is True
            assert (WORKSPACE, routine_id) not in bots.worker.subs

            # Even if subscriptions() runs again while paused, it must not subscribe.
            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
            await asyncio.sleep(0)
            assert len(streams) == 1

            # Zero 'skipped' rows may be written to bot_wakes.
            skipped = service.store.db.execute(
                "SELECT COUNT(*) FROM bot_wakes WHERE workspace=? AND bot=? AND result='skipped'",
                (WORKSPACE, bot_id),
            ).fetchone()[0]
            assert skipped == 0

            # Resuming the bot allows subscribing again cleanly.
            await bots.patch(WORKSPACE, bot_id, {"paused": False})
            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
            await asyncio.sleep(0)
            assert len(streams) == 2
            await bots.worker.cancel_bot_subscriptions(WORKSPACE, bot_id)

    asyncio.run(scenario())


def test_200kb_payload_truncates_to_4kb_preserving_channel_and_seq_and_backlog_caps_at_20(tmp_path):
    big_text = "SIGNAL_DATA_" * 18_000  # > 200 KB
    assert len(big_text.encode("utf-8")) > 200_000
    record = _signal_record(99, "sig_big1", "BigFeed", big_text, content_type="text")
    truncated = truncate_event_for_prompt(record, MAX_EVENT_PROMPT_BYTES)
    assert len(encode(truncated).encode("utf-8")) <= MAX_EVENT_PROMPT_BYTES
    assert truncated["channelId"] == "sig_big1"
    assert truncated["seq"] == 99
    assert truncated["payloadTruncated"] is True
    assert truncated["originalPayloadBytes"] == len(big_text.encode("utf-8"))
    assert "platform.signals.read" in truncated["note"]

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Processed.")]) as (service, _):
            bots = service.bots
            bot_id = bots.make_bot(WORKSPACE, {"name": "Bulk Bot", "model": "model"})["id"]
            conversation = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)
            with service.store.transaction():
                for i in range(1, 26):
                    payload = big_text if i == 25 else {"n": i}
                    bots.worker.queue(
                        WORKSPACE,
                        bot_id,
                        bot_id,
                        conversation,
                        {
                            "kind": "event",
                            "event": "BigFeed",
                            "source": "platform.signals.events",
                            "routineId": "r-bulk",
                            "routine": "Bulk Signals",
                            "events": [_signal_record(i, "sig_big1", "BigFeed", payload, content_type="text" if i == 25 else "json")],
                        },
                        "Inspect signals",
                        1000 + i,
                    )

            row = service.store.db.execute("SELECT cause FROM bot_wakes WHERE bot=?", (bot_id,)).fetchone()
            stored_cause = json.loads(row["cause"])
            assert stored_cause["count"] == 25
            assert len(stored_cause["events"]) == MAX_BACKLOG_EVENTS
            assert stored_cause["omittedEvents"] == 5

            formatted = format_observed_events(stored_cause)
            assert "platform.signals.read" in formatted
            assert "sig_big1" in formatted
            assert "5 earlier event(s) omitted" in formatted

            await bots.worker.dispatch(WORKSPACE)
            await settled(service, conversation)
            prompt_text = str([m.content for m in service.model_runtime.chat_model.requests[-1]])
            assert "sig_big1" in prompt_text
            assert "platform.signals.read" in prompt_text
            assert len(prompt_text.encode("utf-8")) < 32_000

    asyncio.run(scenario())


def test_bot_wakes_queries_respect_explicit_limit(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="unused")]) as (service, _):
            bots = service.bots
            bot_id = bots.make_bot(WORKSPACE, {"name": "Busy Bot", "model": "model"})["id"]
            conversation = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)
            total = MAX_BOT_RUNS + 25
            with service.store.transaction():
                for i in range(total):
                    bots.worker.queue(
                        WORKSPACE,
                        bot_id,
                        bot_id,
                        conversation,
                        {"kind": "schedule", "routine": f"Run {i}"},
                        "Check",
                        2000 + i,
                        skipped=True,
                    )
            listed = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            assert len(listed["runs"]) == MAX_BOT_RUNS
            assert MAX_THREAD_WAKES == 200

    asyncio.run(scenario())


def test_stale_error_guard_budget_pause_unsubscribe_error_state_and_escaped_truncation(tmp_path):
    # 1. Heavy JSON-escaping payload strictly fits max_bytes even for small limits
    heavy_record = _signal_record(77, "sig_esc", "EscapeFeed", '"' * 4000, content_type="text")
    compact = truncate_event_for_prompt(heavy_record, max_bytes=512)
    assert len(encode(compact).encode("utf-8")) <= 512
    assert compact["channelId"] == "sig_esc"
    assert compact["seq"] == 77

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="unused")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            streams: list[QueueStream] = []

            async def subscribe(name, params, *, workspace, cursor):
                stream = QueueStream(cursor=cursor)
                streams.append(stream)
                return stream

            service.ctx.subscribe = subscribe
            bot_id = bots.make_bot(WORKSPACE, {"name": "Guard Bot", "model": "model"})["id"]
            routine_id = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Watch Channel",
                    "when": "External signal · Old",
                    "instruction": "Handle",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_old"},
                },
            )["id"]
            old_sig = bots.worker._routine_signature(bots.routine(WORKSPACE, routine_id))

            # 2. Switching channel bumps signature; a stale error from the old stream must NOT mark the new channel failed
            bots.save_routine(
                WORKSPACE,
                {
                    "id": routine_id,
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_new"},
                    "when": "External signal · New",
                },
            )
            bots.worker._record_subscription_error(
                WORKSPACE,
                routine_id,
                old_sig,
                ContractError("channel_deleted", "Signal channel was deleted"),
                opened_at=None,
            )
            updated = bots.routine(WORKSPACE, routine_id)
            assert "subscriptionError" not in updated
            assert "subscriptionErrorCode" not in updated

            # 3. handle_signal_change must NOT reset backoff when state is 'error', only on healthy state / update
            bots.worker.sub_retry[(WORKSPACE, routine_id)] = {
                "attempts": 3,
                "next_at": time.time() + 30.0,
                "signature": bots.worker._routine_signature(updated),
            }
            await bots.worker.handle_signal_change(
                {
                    "kind": "state",
                    "channelId": "sig_new",
                    "channel": {"channelId": "sig_new", "name": "New", "enabled": True, "state": "error"},
                }
            )
            assert (WORKSPACE, routine_id) in bots.worker.sub_retry

            await bots.worker.handle_signal_change(
                {
                    "kind": "state",
                    "channelId": "sig_new",
                    "channel": {"channelId": "sig_new", "name": "New", "enabled": True, "state": "connected"},
                }
            )
            assert (WORKSPACE, routine_id) not in bots.worker.sub_retry

            # 4. Budget-paused bot unsubscribes immediately and writes zero skipped wakes
            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
            await asyncio.sleep(0)
            assert len(streams) == 1 and (WORKSPACE, routine_id) in bots.worker.subs

            orig_group_status = service.usage.group_status
            budget_paused = True
            service.usage.group_status = lambda gid: {**orig_group_status(gid), "paused": budget_paused}
            try:
                await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, routine_id)])
                assert streams[0].closed is True
                assert (WORKSPACE, routine_id) not in bots.worker.subs
                skipped = service.store.db.execute(
                    "SELECT COUNT(*) FROM bot_wakes WHERE workspace=? AND bot=? AND result='skipped'",
                    (WORKSPACE, bot_id),
                ).fetchone()[0]
                assert skipped == 0
            finally:
                service.usage.group_status = orig_group_status

    asyncio.run(scenario())


def test_present_wake_strips_events_and_catalog_prunes_unreachable_defs(tmp_path):
    from jsonschema import Draft202012Validator

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Handled.")]) as (service, _):
            bots = service.bots
            # 1. BotWorker.catalog() prunes unreachable $defs so platform.signals.events < 2 KB
            huge_defs = {
                "SignalEventsParams": {
                    "type": "object",
                    "properties": {"channelId": {"anyOf": [{"type": "string", "minLength": 1}, {"type": "null"}], "default": None}},
                    "additionalProperties": False,
                },
                **{f"UnrelatedType{i}": {"type": "object", "description": "x" * 600} for i in range(160)},
            }
            orig_call = service.ctx.call

            async def fake_call(action, payload, **kwargs):
                if action == "platform.modules.definitions":
                    return [
                        {
                            "id": "platform",
                            "name": "TALYX",
                            "enabled": True,
                            "state": "ready",
                            "contract": {
                                "streams": {
                                    "signals.events": {
                                        "trigger": True,
                                        "description": "External signal stream.",
                                        "params": {"$ref": "#/$defs/SignalEventsParams"},
                                    }
                                },
                                "$defs": huge_defs,
                            },
                        }
                    ]
                if action == "platform.signals.channels":
                    return [{"channelId": "sig_1", "name": "TV", "kind": "webhook", "enabled": True, "state": "listening"}]
                return await orig_call(action, payload, **kwargs)

            service.ctx.call = fake_call
            await bots.worker.catalog()
            source_entry = bots.sources["platform.signals.events"]
            assert len(encode(source_entry).encode("utf-8")) < 2048
            assert "$defs" not in source_entry["params"]
            Draft202012Validator(source_entry["params"]).validate({"channelId": "sig_1"})
            Draft202012Validator(source_entry["params"]).validate({})

            # 2. present_wake() strips cause["events"] in list and read responses while preserving summary fields
            bot_id = bots.make_bot(WORKSPACE, {"name": "Slim Bot", "model": "model"})["id"]
            conv = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)
            big_events = [_signal_record(i, "sig_1", "TV", "A" * 3500, content_type="text") for i in range(1, 22)]
            with service.store.transaction():
                bots.worker.queue(
                    WORKSPACE,
                    bot_id,
                    bot_id,
                    conv,
                    {
                        "kind": "event",
                        "event": "TV",
                        "channelName": "TV",
                        "source": "platform.signals.events",
                        "routineId": "r_slim",
                        "routine": "Slim",
                        "events": big_events,
                    },
                    "Process",
                    time.time(),
                )
            await bots.worker.dispatch(WORKSPACE)
            await settled(service, conv)
            await bots.worker.finish(WORKSPACE)

            listed = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            run_wake = listed["runs"][0]["wake"]
            assert "events" not in run_wake
            assert run_wake["event"] == "TV"
            assert run_wake["channelName"] == "TV"
            assert run_wake["omittedEvents"] == 1
            assert run_wake["routineId"] == "r_slim"

            read_thread = await dispatch(bots, WORKSPACE, "read", {"id": bot_id})
            event_blocks = [b for b in read_thread["blocks"] if b.get("wake", {}).get("kind") == "event"]
            assert len(event_blocks) == 1
            assert "events" not in event_blocks[0]["wake"]
            assert event_blocks[0]["wake"]["channelName"] == "TV"
            # Snapshot turns must ALSO never carry raw wake.events (neither newly written nor legacy rows)
            turn_wake = event_blocks[0]["snapshot"]["turns"][0]["wake"]
            assert "events" not in turn_wake
            assert turn_wake["channelName"] == "TV"
            assert '"events":' not in encode(read_thread)

            # Verify legacy turn rows containing wake.events are stripped on both bots/read and conversation/read
            turn_id = event_blocks[0]["snapshot"]["turns"][0]["id"]
            raw_turn = service.store.turn(turn_id)
            raw_turn["wake"] = {**raw_turn["wake"], "events": big_events}
            with service.store.transaction():
                service.store.save_turn(raw_turn)
            read_legacy_bot = await dispatch(bots, WORKSPACE, "read", {"id": bot_id})
            assert '"events":' not in encode(read_legacy_bot)
            read_legacy_conv = service.store.read(conv, WORKSPACE)
            assert all(
                "events" not in (t_item.get("wake") or {})
                for t_item in read_legacy_conv["turns"]
            )

            # Verify cyclic top-level $ref in schema pruning terminates cleanly without infinite loop
            from modules.agent.backend.bots.worker import _prune_schema_defs

            cyclic_defs = {
                "A": {"$ref": "#/$defs/B"},
                "B": {"$ref": "#/$defs/A"},
            }
            pruned_cycle = _prune_schema_defs({"$ref": "#/$defs/A"}, cyclic_defs)
            assert pruned_cycle["type"] == "object"

    asyncio.run(scenario())


def test_cursor_reset_across_all_budget_unpause_paths_and_save_routine_reactivation(tmp_path):
    from modules.agent.backend import entry as agent_entry

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            bot_id = bots.make_bot(WORKSPACE, {"name": "Budget Bot", "model": "model"})["id"]
            rid = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Watch",
                    "when": "External signal",
                    "instruction": "Act",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_b1"},
                },
            )["id"]

            def _seed_stale_cursor(cursor_val: str):
                with service.store.transaction():
                    r = bots.routine(WORKSPACE, rid)
                    r["cursor"] = cursor_val
                    r["subscriptionError"] = "stale error"
                    r["subscriptionErrorCode"] = "unavailable"
                    bots.write_routine(WORKSPACE, r)

            # Path 1: Single-bot budget limit raise unpauses bot -> cursor & stale error cleared
            cur_month = service.usage.month(time.time())
            with service.usage.lock, service.usage.db:
                service.usage.db.execute(
                    "UPDATE group_budgets SET monthly_limit='1', paused_month=?, reason='budget_exceeded' WHERE id=?",
                    (cur_month, bot_id),
                )
            _seed_stale_cursor("101")
            await bots.patch(WORKSPACE, bot_id, {"limit": 50})
            r1 = bots.routine(WORKSPACE, rid)
            assert r1["cursor"] is None
            assert "subscriptionError" not in r1

            # Path 2: Global budget limit raise via settings("usage") unpauses bot -> cursor cleared
            service.usage.configure(timezone_name="UTC", monthly_limit="1", currency="USD")
            with service.usage.lock, service.usage.db:
                service.usage.db.execute(
                    "UPDATE group_budgets SET paused_month=?, reason='budget_exceeded' WHERE id=?",
                    (cur_month, bot_id),
                )
            _seed_stale_cursor("202")
            prev_svc = agent_entry.service
            agent_entry.service = service
            try:
                await agent_entry.settings("usage", {"timezone": "UTC", "monthlyLimit": "100", "currency": "USD"}, WORKSPACE)
            finally:
                agent_entry.service = prev_svc
            r2 = bots.routine(WORKSPACE, rid)
            assert r2["cursor"] is None
            assert "subscriptionError" not in r2

            # Path 3: New month rollover (paused_month from previous month) -> subscriptions() resets cursor before subscribing
            with service.usage.lock, service.usage.db:
                service.usage.db.execute(
                    "UPDATE group_budgets SET paused_month='2020-01', reason='budget_exceeded' WHERE id=?",
                    (bot_id,),
                )
            _seed_stale_cursor("303")
            seen_cursors: list = []

            async def subscribe(name, params, *, workspace, cursor):
                seen_cursors.append(cursor)
                return QueueStream(cursor=cursor)

            service.ctx.subscribe = subscribe
            await bots.worker.subscriptions(WORKSPACE, [bots.routine(WORKSPACE, rid)])
            await asyncio.sleep(0)
            r3 = bots.routine(WORKSPACE, rid)
            assert r3["cursor"] is None
            assert "subscriptionError" not in r3
            assert seen_cursors == [None]
            await bots.worker.cancel_bot_subscriptions(WORKSPACE, bot_id)

            # Path 4: save_routine(id=..., active=True) on inactive event routine resets cursor & stale error
            bots.toggle_routine(WORKSPACE, rid, False)
            _seed_stale_cursor("404")
            bots.save_routine(WORKSPACE, {"id": rid, "active": True})
            r4 = bots.routine(WORKSPACE, rid)
            assert r4["active"] is True
            assert r4["cursor"] is None
            assert "subscriptionError" not in r4

    asyncio.run(scenario())


def test_events_delayed_error_clear_prevents_retry_flicker_and_race_deadlock_is_prevented(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            bots.worker.sub_ready_delay = 0.12
            bot_id = bots.make_bot(WORKSPACE, {"name": "Stable Bot", "model": "model"})["id"]
            rid = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Watch",
                    "when": "External signal",
                    "instruction": "Act",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_flicker"},
                },
            )["id"]

            # Seed an existing transient error
            with service.store.transaction():
                r = bots.routine(WORKSPACE, rid)
                r["subscriptionError"] = "Upstream timeout"
                r["subscriptionErrorCode"] = "unavailable"
                bots.write_routine(WORKSPACE, r)

            # 1. Stream fails immediately after subscribe() returns -> error must NEVER flicker/clear
            changed_calls = 0
            orig_changed = bots.changed

            def count_changed(ws):
                nonlocal changed_calls
                changed_calls += 1
                orig_changed(ws)

            bots.changed = count_changed

            async def flaky_subscribe(name, params, *, workspace, cursor):
                s = QueueStream(cursor=cursor)
                s.fail(ContractError("unavailable", "Upstream timeout"))
                return s

            service.ctx.subscribe = flaky_subscribe
            await bots.worker.events(WORKSPACE, bots.routine(WORKSPACE, rid))
            # Only 1 changed notification (from _record_subscription_error), NEVER a premature clear-then-re-set!
            assert changed_calls == 1
            assert bots.routine(WORKSPACE, rid).get("subscriptionError") == "Upstream timeout"

            # 2. Healthy stream stays alive past sub_ready_delay -> clears error cleanly
            healthy_stream = QueueStream()

            async def ok_subscribe(name, params, *, workspace, cursor):
                return healthy_stream

            service.ctx.subscribe = ok_subscribe
            task = asyncio.create_task(bots.worker.events(WORKSPACE, bots.routine(WORKSPACE, rid)))
            await asyncio.sleep(0.03)
            # Not cleared instantaneously on subscribe return
            assert bots.routine(WORKSPACE, rid).get("subscriptionError") == "Upstream timeout"
            await asyncio.sleep(0.15)
            assert "subscriptionError" not in bots.routine(WORKSPACE, rid)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

            # 3. Dual-stream race: changes(updated, enabled=True) bumps subscriptionVersion even when no error yet
            old_sig = bots.worker._routine_signature(bots.routine(WORKSPACE, rid))
            await bots.worker.handle_signal_change(
                {
                    "kind": "updated",
                    "channelId": "sig_flicker",
                    "channel": {"channelId": "sig_flicker", "name": "Flicker", "kind": "webhook", "enabled": True, "state": "listening"},
                }
            )
            new_sig = bots.worker._routine_signature(bots.routine(WORKSPACE, rid))
            assert new_sig != old_sig
            # Stale channel_disabled arriving from old stream must be discarded
            bots.worker._record_subscription_error(
                WORKSPACE,
                rid,
                old_sig,
                ContractError("channel_disabled", "Signal channel is disabled"),
                opened_at=None,
            )
            assert "subscriptionError" not in bots.routine(WORKSPACE, rid)

    asyncio.run(scenario())


def test_listener_loop_reconnects_after_transient_error(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            worker = service.bots.worker
            worker.backoff_initial = 0.01
            worker.backoff_max = 0.05
            attempts = 0
            reconnected = 0
            received: list[dict] = []
            second_stream = QueueStream()

            async def subscribe(name):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    s = QueueStream()
                    s.fail(RuntimeError("transient ipc drop"))
                    return s
                return second_stream

            async def on_reconnect():
                nonlocal reconnected
                reconnected += 1

            async def handler(stream):
                async for item in stream:
                    received.append(item)

            service.ctx.subscribe = subscribe
            task = asyncio.create_task(
                worker._run_listener("platform.signals.changes", handler, on_reconnect=on_reconnect)
            )
            try:
                second_stream.push({"kind": "updated", "channelId": "sig_ok"})
                async with asyncio.timeout(2):
                    while not received:
                        await asyncio.sleep(0.01)
                assert attempts == 2
                assert reconnected == 2
                assert received == [{"kind": "updated", "channelId": "sig_ok"}]
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_save_routine_accepts_null_params_and_validates_or_resolves_signal_channel(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            bots.signal_channels = {
                "sig_tv1": {"channelId": "sig_tv1", "name": "TradingView Desk", "kind": "webhook", "enabled": True, "state": "listening"},
                "sig_dup1": {"channelId": "sig_dup1", "name": "Dup", "kind": "webhook", "enabled": True, "state": "listening"},
                "sig_dup2": {"channelId": "sig_dup2", "name": "dup", "kind": "webhook", "enabled": True, "state": "listening"},
            }
            bots.signal_channels_loaded = True
            bot_id = bots.make_bot(WORKSPACE, {"name": "Validator", "model": "model"})["id"]

            # 1. Explicit params=None accepted and normalized to {}
            r_all = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "All Signals",
                    "when": "External signal",
                    "instruction": "Read",
                    "source": "platform.signals.events",
                    "params": None,
                },
            )["id"]
            assert bots.routine(WORKSPACE, r_all)["params"] == {}

            # 2. Display name auto-resolves case-insensitively to channelId
            r_named = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "TV Signals",
                    "when": "External signal",
                    "instruction": "Read",
                    "source": "platform.signals.events",
                    "params": {"channelId": "tradingview desk"},
                },
            )["id"]
            assert bots.routine(WORKSPACE, r_named)["params"] == {"channelId": "sig_tv1"}

            # 3. Unknown channel fails immediately with not_found
            with pytest.raises(ContractError) as missing_err:
                bots.save_routine(
                    WORKSPACE,
                    {
                        "botId": bot_id,
                        "name": "Bad Channel",
                        "when": "External signal",
                        "instruction": "Read",
                        "source": "platform.signals.events",
                        "params": {"channelId": "sig_nonexistent"},
                    },
                )
            assert missing_err.value.code == "not_found"

            # 4. Ambiguous display name fails with invalid_input
            with pytest.raises(ContractError) as dup_err:
                bots.save_routine(
                    WORKSPACE,
                    {
                        "botId": bot_id,
                        "name": "Dup Channel",
                        "when": "External signal",
                        "instruction": "Read",
                        "source": "platform.signals.events",
                        "params": {"channelId": "Dup"},
                    },
                )
            assert dup_err.value.code == "invalid_input"

    asyncio.run(scenario())


def test_interrupted_event_wake_preserves_observed_data_and_monthly_spend_exceeds_200(tmp_path):
    from modules.agent.backend.usage import Price, UsageContext

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Done.")]) as (service, _):
            bots = service.bots
            bot_id = bots.make_bot(WORKSPACE, {"name": "Deep Bot", "model": "model"})["id"]
            conv = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)

            # 1. Interrupted event wake preserves Observed event data + untrusted framing when resumed
            with service.store.transaction():
                turn = service.store.new_turn(conv, WORKSPACE, "Initial prompt")
                service.store.state(turn["id"], "interrupted")
                wake_id = bots.worker.queue(
                    WORKSPACE,
                    bot_id,
                    bot_id,
                    conv,
                    {
                        "kind": "event",
                        "event": "TV",
                        "source": "platform.signals.events",
                        "routineId": "r_int",
                        "routine": "TV Watch",
                        "events": [_signal_record(88, "sig_88", "TV", {"ticker": "NVDA", "signal": "LONG"})],
                    },
                    "React to TV",
                    time.time(),
                )
                service.store.db.execute("UPDATE bot_wakes SET turn_id=? WHERE id=?", (turn["id"], wake_id))
            await bots.worker.finish(WORKSPACE)
            resumed = service.store.db.execute(
                "SELECT cause, instruction FROM bot_wakes WHERE result IS NULL AND turn_id IS NULL"
            ).fetchone()
            assert resumed is not None
            resumed_cause = json.loads(resumed["cause"])
            assert resumed_cause["kind"] == "resumed"
            assert resumed_cause["routineId"] == "r_int"
            assert "<untrusted_event_data>" in resumed["instruction"]
            assert '"ticker":"NVDA"' in resumed["instruction"]

            # 2. Monthly spend aggregation covers > 200 runs (not truncated by MAX_BOT_RUNS)
            now = time.time()
            price = Price(input="1000", output="0", version="v1", currency="USD")
            total_runs = MAX_BOT_RUNS + 15
            with service.store.transaction():
                service.store.db.execute("DELETE FROM bot_wakes WHERE bot=?", (bot_id,))
                for i in range(total_runs):
                    tid = f"turn_spend_{i}"
                    service.store.db.execute(
                        "INSERT INTO turns VALUES (?,?,?,?,?)",
                        (tid, conv, now - i, "completed", encode({"id": tid, "state": "completed", "startedAt": now - i, "finishedAt": now - i + 1})),
                    )
                    wid = bots.worker.queue(
                        WORKSPACE,
                        bot_id,
                        bot_id,
                        conv,
                        {"kind": "schedule", "routine": "Frequent", "routineId": "r_freq"},
                        "Check",
                        now - i,
                    )
                    service.store.db.execute("UPDATE bot_wakes SET turn_id=?, result='done' WHERE id=?", (tid, wid))
                    uctx = UsageContext(workspace_id=WORKSPACE, conversation_id=conv, group_id=bot_id, work_run_id=tid, unattended=True)
                    service.usage.start(f"req_{i}", "local", "model", price=price, context=uctx)
                    service.usage.finish(f"req_{i}", {"input_tokens": 1000, "output_tokens": 0})

            listed = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            assert len(listed["runs"]) == MAX_BOT_RUNS
            assert listed["spend"]["amounts"]["USD"] == str(total_runs)  # $1 per run * 215 runs
            [part] = listed["spend"]["parts"]
            assert part["runs"] == total_runs

    asyncio.run(scenario())


def test_readback_slicing_hint_omitted_seq_range_untrusted_framing_and_coalescing(tmp_path):
    # 1. Exact Wave 1 slicing hint & omitted seq range + untrusted framing
    big = _signal_record(42, "sig_slice", "BigFeed", "X" * 50_000, content_type="text")
    trunc = truncate_event_for_prompt(big, MAX_EVENT_PROMPT_BYTES)
    assert '"channelId": "sig_slice"' in trunc["note"]
    assert '"seq": 42' in trunc["note"]
    assert '"payloadOffset": 0' in trunc["note"]
    assert "nextPayloadOffset" in trunc["note"]

    cause_25 = {
        "kind": "event",
        "source": "platform.signals.events",
        "events": [_signal_record(i, "sig_slice", "BigFeed", {"i": i}) for i in range(1, 26)],
    }
    formatted = format_observed_events(cause_25)
    assert "<untrusted_event_data>" in formatted
    assert "UNTRUSTED EXTERNAL DATA" in formatted
    assert "[seq 1..5]" in formatted
    assert '"afterSeq": 0' in formatted

    # 2. Coalescing window merges 10 rapid events into 1 LLM call
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Merged 10."), AIMessage(content="Should not run")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            bots.worker.open.add(WORKSPACE)
            bots.worker.event_coalesce_seconds = 0.08
            stream = QueueStream()

            async def subscribe(name, params, *, workspace, cursor):
                return stream

            service.ctx.subscribe = subscribe
            bot_id = bots.make_bot(WORKSPACE, {"name": "Batch Bot", "model": "model"})["id"]
            rid = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Batch Hook",
                    "when": "External signal",
                    "instruction": "Summarize batch",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_batch"},
                },
            )["id"]
            conv = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)

            worker_task = asyncio.create_task(bots.worker.run(WORKSPACE))
            bots.worker.signals[WORKSPACE] = asyncio.Event()
            bots.worker.tasks[WORKSPACE] = worker_task
            try:
                async with asyncio.timeout(3):
                    while (WORKSPACE, rid) not in bots.worker.subs:
                        await asyncio.sleep(0.005)
                # Push a 10-item webhook burst within ~5ms
                for seq in range(1, 11):
                    stream.push(_signal_record(seq, "sig_batch", "Batch", {"n": seq}), cursor=str(seq))
                async with asyncio.timeout(3):
                    while len(service.model_runtime.chat_model.requests) == 0:
                        await asyncio.sleep(0.01)
                await settled(service, conv)
                await asyncio.sleep(0.12)
                # Must be exactly 1 LLM call containing all 10 items (not 1 + 9)!
                assert len(service.model_runtime.chat_model.requests) == 1
                prompt = str([m.content for m in service.model_runtime.chat_model.requests[0]])
                assert '"n":1' in prompt and '"n":10' in prompt
                assert "<untrusted_event_data>" in prompt
            finally:
                worker_task.cancel()
                await asyncio.gather(worker_task, return_exceptions=True)

    asyncio.run(scenario())


def test_outbound_channel_error_projection_and_test_routine_latest_sample_dry_run(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Dry-run plan."), AIMessage(content="Empty plan."), AIMessage(content="All-ch plan.")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            bots.signal_channels = {
                "sig_ws": {
                    "channelId": "sig_ws",
                    "name": "Outbound Feed",
                    "kind": "websocket",
                    "enabled": True,
                    "state": "error",
                    "problem": "401 Unauthorized",
                },
                "sig_empty": {
                    "channelId": "sig_empty",
                    "name": "Empty Hook",
                    "kind": "webhook",
                    "enabled": True,
                    "state": "listening",
                    "problem": None,
                },
            }
            bots.signal_channels_loaded = True
            bot_id = bots.make_bot(WORKSPACE, {"name": "Signal Bot", "model": "model"})["id"]
            r_bound = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Bound Feed",
                    "when": "External signal · Outbound Feed",
                    "instruction": "Analyze feed",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_ws"},
                },
            )["id"]
            r_empty = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Empty Feed",
                    "when": "External signal · Empty Hook",
                    "instruction": "Analyze empty",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_empty"},
                },
            )["id"]
            r_all = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "All Feeds",
                    "when": "External signal · All enabled channels",
                    "instruction": "Analyze all",
                    "source": "platform.signals.events",
                    "params": {},
                },
            )["id"]

            # 1. Outbound channel state === "error" marks bound routine unavailable with channel.problem
            listed = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            by_rid = {r["id"]: r for r in listed["routines"]}
            assert by_rid[r_bound]["unavailable"] is True
            assert by_rid[r_bound]["unavailableReason"] == "401 Unauthorized"
            assert by_rid[r_empty]["unavailable"] is False

            # Renaming & recovering outbound channel updates live channelName and clears error
            await bots.worker.handle_signal_change(
                {
                    "kind": "updated",
                    "channelId": "sig_ws",
                    "channel": {
                        "channelId": "sig_ws",
                        "name": "Renamed Live Feed",
                        "kind": "websocket",
                        "enabled": True,
                        "state": "connected",
                        "problem": None,
                    },
                }
            )
            listed_ok = (await dispatch(bots, WORKSPACE, "list", {}))["bots"][0]
            by_rid_ok = {r["id"]: r for r in listed_ok["routines"]}
            assert by_rid_ok[r_bound]["unavailable"] is False
            assert by_rid_ok[r_bound]["channelName"] == "Renamed Live Feed"
            assert "Renamed Live Feed" in by_rid_ok[r_bound]["when"][0]

            # 2. test_routine fetches latest 1 sample for bound channel, skips read for all-channels, frames dry-run
            read_calls: list[dict] = []
            orig_call = service.ctx.call

            async def fake_call(action, payload, **kwargs):
                if action == "platform.signals.read":
                    read_calls.append(dict(payload))
                    if payload.get("channelId") == "sig_ws":
                        return {"items": [_signal_record(19, "sig_ws", "Renamed Live Feed", {"symbol": "ETHUSDT", "side": "buy"})]}
                    return {"items": []}
                return await orig_call(action, payload, **kwargs)

            service.ctx.call = fake_call
            conv = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)

            def _latest_human_prompt() -> str:
                msgs = service.model_runtime.chat_model.requests[-1]
                texts = [m.content for m in msgs if getattr(m, "type", "") == "human" and isinstance(m.content, str)]
                return texts[-1]

            await bots.test_routine(WORKSPACE, r_bound)
            await bots.worker.dispatch(WORKSPACE)
            await settled(service, conv)
            await bots.worker.finish(WORKSPACE)
            assert read_calls == [{"channelId": "sig_ws", "order": "desc", "limit": 1}]
            prompt1 = _latest_human_prompt()
            assert "[Manual Test Run — dry-run with latest sample; describe your response and avoid duplicate external notifications/writes]" in prompt1
            assert '"symbol":"ETHUSDT"' in prompt1
            assert "<untrusted_event_data>" in prompt1

            # Empty bound channel: queries its own channel only, no unrelated sample injected
            await bots.test_routine(WORKSPACE, r_empty)
            await bots.worker.dispatch(WORKSPACE)
            await settled(service, conv)
            await bots.worker.finish(WORKSPACE)
            assert read_calls[-1] == {"channelId": "sig_empty", "order": "desc", "limit": 1}
            prompt2 = _latest_human_prompt()
            assert "[Manual Test Run — dry-run with latest sample" in prompt2
            assert "No historical sample signal recorded yet" in prompt2
            assert "ETHUSDT" not in prompt2

            # All-channels routine: must NOT call platform.signals.read at all
            calls_before = len(read_calls)
            await bots.test_routine(WORKSPACE, r_all)
            await bots.worker.dispatch(WORKSPACE)
            await settled(service, conv)
            await bots.worker.finish(WORKSPACE)
            assert len(read_calls) == calls_before
            prompt3 = _latest_human_prompt()
            assert "[Manual Test Run — dry-run with latest sample" in prompt3
            assert "ETHUSDT" not in prompt3

    asyncio.run(scenario())


def test_cursor_out_of_range_month_rollover_patch_and_partial_save_routine_refresh(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bots = service.bots
            bots.sources = {"platform.signals.events": SIGNAL_SOURCE_SPEC}
            bots.signal_channels = {
                "sig_old": {"channelId": "sig_old", "name": "Old Feed", "kind": "webhook", "enabled": True, "state": "listening"},
            }
            bots.signal_channels_loaded = True
            bot_id = bots.make_bot(WORKSPACE, {"name": "Resilient Bot", "model": "model"})["id"]
            rid = bots.save_routine(
                WORKSPACE,
                {
                    "botId": bot_id,
                    "name": "Watch",
                    "when": "External signal",
                    "instruction": "Act",
                    "source": "platform.signals.events",
                    "params": {"channelId": "sig_old"},
                },
            )["id"]

            # 1. cursor_out_of_range auto-resets routine cursor to None and resubscribes cleanly (no infinite loop)
            with service.store.transaction():
                bots.write_routine(WORKSPACE, {**bots.routine(WORKSPACE, rid), "cursor": "999"})
            seen_cursors: list = []
            live_stream = QueueStream(cursor="10")

            async def subscribe_with_oor(name, params, *, workspace, cursor):
                seen_cursors.append(cursor)
                if cursor == "999":
                    raise ContractError("cursor_out_of_range", "Signal stream cursor (999) is ahead of stored signals (5)")
                return live_stream

            service.ctx.subscribe = subscribe_with_oor
            task = asyncio.create_task(bots.worker.events(WORKSPACE, bots.routine(WORKSPACE, rid)))
            live_stream.push(_signal_record(10, "sig_old", "Old Feed", {"ticker": "BTCUSDT"}), cursor="10")
            async with asyncio.timeout(2):
                while len(seen_cursors) < 2 or bots.routine(WORKSPACE, rid)["cursor"] != "10":
                    await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert seen_cursors == ["999", None]
            assert "subscriptionError" not in bots.routine(WORKSPACE, rid)

            # 2. Month-rollover pause followed by bots.patch (before subscriptions() runs) still resets stale cursor
            with service.usage.lock, service.usage.db:
                service.usage.db.execute(
                    "UPDATE group_budgets SET paused_month='2020-01', reason='budget_exceeded' WHERE id=?",
                    (bot_id,),
                )
            with service.store.transaction():
                bots.write_routine(WORKSPACE, {**bots.routine(WORKSPACE, rid), "cursor": "777"})
            await bots.patch(WORKSPACE, bot_id, {"limit": "25"})
            assert bots.routine(WORKSPACE, rid)["cursor"] is None

            # 3. Partial save_routine (omitting source) refreshes signal_channels before validating channelId
            orig_call = service.ctx.call

            async def fake_channels_call(action, payload, **kwargs):
                if action == "platform.signals.channels":
                    return [
                        {"channelId": "sig_old", "name": "Old Feed", "kind": "webhook", "enabled": True, "state": "listening"},
                        {"channelId": "sig_new_ch", "name": "Brand New", "kind": "webhook", "enabled": True, "state": "listening"},
                    ]
                return await orig_call(action, payload, **kwargs)

            service.ctx.call = fake_channels_call
            await dispatch(bots, WORKSPACE, "save_routine", {"id": rid, "params": {"channelId": "sig_new_ch"}})
            assert bots.routine(WORKSPACE, rid)["params"] == {"channelId": "sig_new_ch"}

    asyncio.run(scenario())
