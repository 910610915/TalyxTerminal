"""Replay lifecycle collaborator for ``ChartFlow``.

Owns the active ``Replay`` session, replay-only indicator bindings, cross-timeframe pending replay
restoration, future auto-extension, and replay bar stream forwarding so ``ChartFlow`` stays focused
on live feed and document coordination.
"""
from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.identity import is_sub_minute_timeframe

from .orderflow_alerts import timeframe_ms
from .pine.engine import Instance
from .replay import Replay, ReplayFeed

if TYPE_CHECKING:
    from .document import ChartDocument
    from .feeds import Feed
    from .flows import ChartFlow, IndicatorBinding

LOG = logging.getLogger(__name__)


def _chart_timezone(flow: ChartFlow, base: Feed) -> tzinfo:
    """Resolve the chart's displayed timezone: exchange timezone for daily+ bars, else display.timeZone or exchange."""
    exchange = str(base.syminfo.get("timezone") or "UTC")
    tf = base.series.get("timeframe")
    tf_ms = timeframe_ms(tf) if isinstance(tf, str) else None
    is_daily_or_longer = tf_ms is not None and tf_ms >= 86_400_000
    chosen = (
        flow.document.display.get("timeZone")
        if flow.document is not None and isinstance(flow.document.display, dict)
        else None
    )
    name = exchange if (is_daily_or_longer or not isinstance(chosen, str) or not chosen or chosen == "exchange") else chosen
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return UTC


def same_series_attrs(a_series: dict | None, b_series: dict | None) -> bool:
    """Whether two Market series specs share adjustment, session scope, price basis, and import source."""
    if not a_series or not b_series:
        return False
    return (
        a_series.get("adjustment") == b_series.get("adjustment")
        and a_series.get("sessionScope") == b_series.get("sessionScope")
        and a_series.get("priceBasis") == b_series.get("priceBasis")
        and (a_series.get("importId") or None) == (b_series.get("importId") or None)
    )


def bars_item(feed, op: str, start: int, end: int | None = None, replay: bool = False) -> dict:
    columns = feed.columns
    item = {
        "type": "bars",
        "op": op,
        "replay": replay,
        **{
            name: columns[name][start:end]
            for name in ("time", "closeTime", "open", "high", "low", "close", "volume")
        },
    }
    if feed.projected:
        item["sourceTime"] = columns["sourceTime"][start:end]
    if op == "splice":
        item["start"] = start
    if op == "replace":
        item.update(
            priceFormat=feed.price_format,
            hasMoreBefore=feed.has_more_before,
            hasMoreAfter=bool(getattr(feed, "has_more_after", False)),
            limitReached=feed.limit_reached,
        )
        is_filling = getattr(feed.raw, "is_filling", None)
        if is_filling if is_filling is not None else (not feed.raw.whole.is_set()):
            item["partial"] = True
        if getattr(feed.raw, "live_only", False):
            item["liveOnly"] = True
        if feed.projected and feed.spec is not None:
            item["boxSize"] = feed.spec.box_size
    return item


class ReplayListener:
    """The replay feed's bars on the stream, marked as replay."""

    def __init__(self, flow: ChartFlow):
        self.flow = flow

    def on_replaced(self, feed) -> None:
        if self.flow.current:
            self.flow.out.put(bars_item(feed, "replace", 0, replay=True))
            if not feed.projected and feed.raw.forming is not None:
                self.flow.out.put({"type": "update", "replay": True, "bar": feed.raw.forming})
                for binding in self.flow.comparisons.values():
                    binding.latest(allow_replay=True)

    def on_appended(self, feed, count: int) -> None:
        if not self.flow.current:
            return
        start = len(feed.columns["time"]) - count
        self.flow.out.put(bars_item(feed, "append", start, replay=True))
        for binding in self.flow.comparisons.values():
            binding.main_appended(start)

    def on_spliced(self, feed, start: int) -> None:
        if self.flow.current:
            self.flow.out.put(bars_item(feed, "splice", start, replay=True))
            for binding in self.flow.comparisons.values():
                binding.replace()

    def on_forming(self, feed) -> None:
        if self.flow.current and not feed.projected and feed.forming is not None:
            self.flow.out.put({"type": "update", "replay": True, "bar": feed.forming})
            for binding in self.flow.comparisons.values():
                binding.latest(allow_replay=True)

    def on_status(self, feed) -> None:
        pass

    def on_format(self, feed) -> None:
        pass


class _JumpPlan(NamedTuple):
    base: Feed
    revision: int
    spec: tuple | None
    need_jump: bool
    was_extended: bool


class ReplayController:
    """Manages bar replay state, pending cross-timeframe restoration, and replay stepping for one ``ChartFlow``."""

    def __init__(self, flow: ChartFlow):
        self._flow = flow
        self.replay: Replay | None = None
        self.bindings: dict[str, IndicatorBinding] = {}
        self.pending: tuple[str, int, ReplayFeed | None] | None = None
        # Whether active/pending replay switched off a shared live feed via jump_to and should restore live on stop.
        self._jumped_from_live: bool = False
        self._pending_jumped_from_live: bool = False
        # Reference-counted live-stream suppression while jump_to() fetches a historical window for replay.
        self.suppressing_live: int = 0

    def clear_pending(self) -> None:
        self.pending = None
        self._pending_jumped_from_live = False

    def clear_pending_and_announce(self) -> None:
        if self.pending is not None:
            self.pending = None
            self._pending_jumped_from_live = False
            self._flow.out.put(self.item())

    def has_pending_for(self, inst_id: str | None) -> bool:
        return self.pending is not None and self.pending[0] == inst_id

    def prepare_for_series_switch(
        self,
        prev_document: ChartDocument | None,
        inst_id: str | None,
        inst_switched: bool,
    ) -> bool:
        """Stash active replay for same-instrument timeframe/type switches, or terminate replay otherwise.

        Returns True when replay restoration is pending after the feed switch.
        """
        if (
            not inst_switched
            and self.replay is not None
            and prev_document is not None
            and isinstance(inst_id, str)
            and prev_document.instrument.get("instrumentId") == inst_id
        ):
            self.pending = (inst_id, self.replay.raw.at, self.replay.raw)
            self._pending_jumped_from_live = self._jumped_from_live
            self.end(announce=False, preserve_pending=True)
        elif not inst_switched and self.has_pending_for(inst_id):
            pass  # keep pending replay across superseded switches on the same instrument
        else:
            self.end(announce=True)
        return self.pending is not None

    def handle_superseded_switch(self) -> None:
        flow = self._flow
        if self.pending is not None and (
            flow._instrument_switched
            or flow.latest_document is None
            or flow.latest_document.instrument.get("instrumentId") != self.pending[0]
        ):
            self.pending = None
            self._pending_jumped_from_live = False
            flow.out.put(self.item())

    def _stash_pending_if_superseded(
        self,
        document: ChartDocument,
        saved_at: int,
        saved_sub_raw: ReplayFeed | None,
        jumped_from_live: bool = False,
    ) -> None:
        flow = self._flow
        inst_id = document.instrument.get("instrumentId")
        latest_inst = flow.latest_document.instrument.get("instrumentId") if flow.latest_document is not None else None
        if not flow._instrument_switched and isinstance(inst_id, str) and inst_id and latest_inst == inst_id:
            self.pending = (inst_id, saved_at, saved_sub_raw)
            self._pending_jumped_from_live = jumped_from_live
        else:
            self._pending_jumped_from_live = False
            flow.out.put(self.item())

    def emit_snapshot(self, replay: Replay) -> None:
        """Emit bars, replay state, forming bar (when non-projected), and aligned comparisons in safe frontend order."""
        flow = self._flow
        flow.replaced_sent = True
        flow.out.put(bars_item(replay.feed, "replace", 0, replay=True))
        flow.out.put(self.item())
        if not replay.feed.projected and replay.raw.forming is not None:
            flow.out.put({"type": "update", "replay": True, "bar": replay.raw.forming})
        for binding in flow.comparisons.values():
            binding.replace()
            if not replay.feed.projected and replay.raw.forming is not None:
                binding.latest(allow_replay=True)

    async def restore_pending_after_switch(self, document: ChartDocument) -> None:
        """Consume pending replay state and restore replay on the newly switched series."""
        if self.pending is None:
            return
        _, saved_at, saved_sub_raw = self.pending
        jumped_from_live = self._pending_jumped_from_live
        self.pending = None
        self._pending_jumped_from_live = False
        await self._restore_after_switch(document, saved_at, saved_sub_raw, jumped_from_live=jumped_from_live)

    def _is_generation_current(self, base: Feed, revision: int, spec: tuple | None) -> bool:
        flow = self._flow
        return not (
            flow._closed
            or not flow.current
            or flow.feed is None
            or flow.feed.raw is not base
            or flow.feed_revision != revision
            or flow.feed_spec != spec
        )

    async def _restore_shared_feed_locked(self, failed_base: Feed, revision: int, spec: tuple | None) -> bool:
        """Roll back an unsubscribed private jump feed to the shared live feed and rebind all indicators."""
        flow = self._flow
        if not self._is_generation_current(failed_base, revision, spec):
            return False
        doc = flow.document
        cur_spec = flow.feed_spec
        if doc is None or cur_spec is None:
            return False
        flow.extended = False
        flow._pinned_box_size = None
        try:
            switched = await flow.switch_feed(doc, cur_spec, flow.feed_revision)
            if switched and flow.current and flow.feed is not None and flow.feed.ready.is_set():
                await flow.follow_indicators(doc)
            return bool(switched and flow.current and flow.feed is not None)
        except (ContractError, OSError, RuntimeError) as exc:
            LOG.warning("Failed to restore shared feed for chart %s after failed replay jump: %s", flow.chart_id, exc)
            return False

    @staticmethod
    def _needs_window_jump(base: Feed, target_ms: int) -> bool:
        out_of_window = (
            not base.columns["time"]
            or target_ms < base.columns["time"][0]
            or (getattr(base, "has_more_after", False) and target_ms > base.columns["time"][-1])
        )
        return out_of_window and bool(base.has_more_before or getattr(base, "has_more_after", False))

    @staticmethod
    def _pick_sub_source(base: Feed, saved_sub_raw: ReplayFeed | None) -> ReplayFeed | None:
        if saved_sub_raw is None or not same_series_attrs(base.series, saved_sub_raw.series):
            return None
        prev_tf_ms = timeframe_ms(saved_sub_raw.series.get("timeframe"))
        next_tf_ms = timeframe_ms(base.series.get("timeframe"))
        if prev_tf_ms is not None and next_tf_ms is not None and prev_tf_ms < next_tf_ms:
            return saved_sub_raw
        return None

    @staticmethod
    def _covers_target(base: Feed, target_ms: int) -> bool:
        times = base.columns["time"]
        if not times or target_ms < times[0]:
            return False
        if getattr(base, "has_more_after", False):
            closes = base.columns.get("closeTime") or ()
            last_end = closes[-1] if (closes and closes[-1] > times[-1]) else times[-1]
            if target_ms > last_end:
                return False
        return True

    async def _pin_active_base_locked(
        self,
        stack: contextlib.AsyncExitStack,
    ) -> tuple[Feed, int, tuple | None] | None:
        flow = self._flow
        async with flow.lock:
            if flow._closed or flow.feed is None or not flow.current:
                return None
            base = flow.feed.raw
            revision = flow.feed_revision
            spec = flow.feed_spec
            await stack.enter_async_context(flow.hub.pin(base))
            return base, revision, spec

    async def _wait_whole_for_restore(
        self,
        base: Feed,
        revision: int,
        spec: tuple | None,
        document: ChartDocument,
        saved_at: int,
        saved_sub_raw: ReplayFeed | None,
        jumped_from_live: bool = False,
    ) -> bool:
        flow = self._flow
        try:
            await base.wait_whole(latest_rows=1)
            return True
        except ContractError:
            async with flow.lock:
                if not self._is_generation_current(base, revision, spec):
                    self._stash_pending_if_superseded(document, saved_at, saved_sub_raw, jumped_from_live)
                    return False
                flow.out.put(self.item())
                if flow.feed is not None and flow.feed.status is not None:
                    flow.on_status(flow.feed)
                return False

    async def _prepare_jump_locked(
        self,
        stack: contextlib.AsyncExitStack,
        base: Feed,
        revision: int,
        spec: tuple | None,
        target_ms: int,
        *,
        document: ChartDocument | None = None,
        require_bars: bool = False,
    ) -> _JumpPlan | None:
        flow = self._flow
        async with flow.lock:
            if not self._is_generation_current(base, revision, spec):
                return None
            if require_bars and not base.columns["time"]:
                raise ContractError("unavailable", t("There are no closed bars to replay"))
            if not self._needs_window_jump(base, target_ms):
                return _JumpPlan(base, revision, spec, False, flow.extended)
            was_extended = flow.extended
            flow._pin_box_size_if_needed()
            if not flow.extended:
                target_doc = document if document is not None else flow.document
                cur_spec = flow.feed_spec
                if target_doc is None or cur_spec is None:
                    return None
                flow.extended = True
                switched = await flow.switch_feed(
                    target_doc, cur_spec, flow.feed_revision, suppress_emit=True, skip_subscribe=True,
                )
                if not switched or not flow.current or flow.feed is None:
                    return None
                base = flow.feed.raw
                revision = flow.feed_revision
                spec = flow.feed_spec
                await stack.enter_async_context(flow.hub.pin(base))
            return _JumpPlan(base, revision, spec, True, was_extended)

    async def _rollback_after_jump_error(self, plan: _JumpPlan) -> None:
        if not plan.was_extended or not plan.base.columns["time"]:
            async with self._flow.lock:
                await self._restore_shared_feed_locked(plan.base, plan.revision, plan.spec)

    async def _run_jump_unlocked(
        self,
        plan: _JumpPlan,
        target_ms: int,
        *,
        swallow_contract_error: bool,
    ) -> bool:
        if not plan.need_jump:
            return True
        try:
            await plan.base.jump_to(target_ms, require_target=True)
            return True
        except ContractError as exc:
            if swallow_contract_error:
                LOG.debug("Could not jump %s to replay time %d: %s", plan.base.key, target_ms, exc.message)
                return False
            await self._rollback_after_jump_error(plan)
            raise
        except BaseException:
            await self._rollback_after_jump_error(plan)
            raise

    async def _abort_restore_locked(self, plan: _JumpPlan) -> None:
        flow = self._flow
        if plan.need_jump and (not plan.was_extended or not plan.base.columns["time"]):
            await self._restore_shared_feed_locked(plan.base, plan.revision, plan.spec)
        flow.out.put(self.item())
        if flow.feed is not None and flow.feed.ready.is_set() and not flow.replaced_sent:
            flow.on_replaced(flow.feed)
        if flow.feed is not None and flow.feed.status is not None:
            flow.on_status(flow.feed)

    async def _open_replay_locked(
        self,
        base: Feed,
        at: int,
        document: ChartDocument,
        *,
        clock_ms: int | None,
        sub_source: ReplayFeed | None,
        follow_indicators: bool,
    ) -> Replay:
        flow = self._flow
        replay = Replay(
            base,
            at,
            document.chartType,
            flow._effective_projection(document),
            clock_ms=clock_ms,
            sub_source=sub_source,
        )
        await replay.open()
        replay.feed.listeners.append(ReplayListener(flow))
        self.replay = replay
        self.emit_snapshot(replay)
        if follow_indicators:
            await flow.follow_indicators(document, replay=True)
        for comp in flow.comparisons.values():
            comp.schedule_sync_window()
        return replay

    async def _restore_after_switch(
        self,
        document: ChartDocument,
        saved_at: int,
        saved_sub_raw: ReplayFeed | None,
        *,
        jumped_from_live: bool = False,
    ) -> None:
        """Keep replay active across timeframe / adjustment / chartType switches on the same instrument,
        jumping directly to ``saved_at`` outside ``flow.lock`` and rolling back cleanly on failure."""
        flow = self._flow
        async with contextlib.AsyncExitStack() as stack:
            pinned = await self._pin_active_base_locked(stack)
            if pinned is None:
                async with flow.lock:
                    self._stash_pending_if_superseded(document, saved_at, saved_sub_raw, jumped_from_live)
                return
            base, revision, spec = pinned
            if not await self._wait_whole_for_restore(
                base, revision, spec, document, saved_at, saved_sub_raw, jumped_from_live,
            ):
                return
            plan = await self._prepare_jump_locked(stack, base, revision, spec, saved_at, document=document)
            if plan is None:
                async with flow.lock:
                    self._stash_pending_if_superseded(document, saved_at, saved_sub_raw, jumped_from_live)
                return
            suppressed = False
            if plan.need_jump:
                self.suppressing_live += 1
                suppressed = True
            try:
                jump_ok = await self._run_jump_unlocked(plan, saved_at, swallow_contract_error=True)
                async with flow.lock:
                    if not self._is_generation_current(plan.base, plan.revision, plan.spec):
                        self._stash_pending_if_superseded(document, saved_at, saved_sub_raw, jumped_from_live)
                        return
                    if not jump_ok or not self._covers_target(plan.base, saved_at):
                        if suppressed:
                            self.suppressing_live -= 1
                            suppressed = False
                        await self._abort_restore_locked(plan)
                        return
                    await self._open_replay_locked(
                        plan.base,
                        saved_at,
                        document,
                        clock_ms=saved_at,
                        sub_source=self._pick_sub_source(plan.base, saved_sub_raw),
                        follow_indicators=False,
                    )
                    self._jumped_from_live = jumped_from_live or (plan.need_jump and not plan.was_extended)
            finally:
                if suppressed:
                    self.suppressing_live -= 1

    async def start(
        self,
        at: int,
        *,
        clock_ms: int | None = None,
        sub_source: ReplayFeed | None = None,
    ) -> ReplayFeed:
        flow = self._flow
        target_time = clock_ms if clock_ms is not None else at
        async with contextlib.AsyncExitStack() as stack:
            pinned = await self._pin_active_base_locked(stack)
            if pinned is None:
                raise flow.no_feed()
            base, revision, spec = pinned
            await base.wait_whole(latest_rows=1)
            plan = await self._prepare_jump_locked(
                stack, base, revision, spec, target_time, require_bars=True,
            )
            if plan is None:
                raise flow.no_feed()
            suppressed = False
            if plan.need_jump:
                self.suppressing_live += 1
                suppressed = True
            try:
                jump_result: dict | None = None
                if plan.need_jump:
                    try:
                        jump_result = await plan.base.jump_to(target_time, require_target=True)
                    except BaseException:
                        if suppressed:
                            self.suppressing_live -= 1
                            suppressed = False
                        await self._rollback_after_jump_error(plan)
                        raise
                async with flow.lock:
                    if not self._is_generation_current(plan.base, plan.revision, plan.spec):
                        raise flow.no_feed()
                    if not self._covers_target(plan.base, target_time):
                        if suppressed:
                            self.suppressing_live -= 1
                            suppressed = False
                        earliest_ms = (
                            jump_result.get("earliestTime")
                            if (jump_result is not None and jump_result.get("earliestTime") is not None)
                            else (
                                plan.base.columns["time"][0]
                                if (not plan.base.has_more_before and plan.base.columns["time"])
                                else None
                            )
                        )
                        if plan.need_jump and (not plan.was_extended or not plan.base.columns["time"]):
                            await self._restore_shared_feed_locked(plan.base, plan.revision, plan.spec)
                        elif (
                            plan.need_jump
                            and plan.was_extended
                            and self.replay is None
                            and flow.feed is not None
                            and (jump_result is None or jump_result.get("loaded", 0) > 0)
                        ):
                            flow.on_replaced(flow.feed)
                        if earliest_ms is not None and target_time < earliest_ms:
                            earliest_date = datetime.fromtimestamp(
                                earliest_ms / 1000, tz=_chart_timezone(flow, plan.base),
                            ).strftime("%Y-%m-%d")
                            raise ContractError(
                                "invalid_input",
                                t("Earliest available data for this chart starts on {date}", date=earliest_date),
                            )
                        raise ContractError("invalid_input", t("Backfill the chart to the replay date first"))
                    doc = flow.document
                    if doc is None:
                        raise flow.no_feed()
                    was_jumped_from_live = self._jumped_from_live
                    self.end()
                    replay = await self._open_replay_locked(
                        plan.base,
                        at,
                        doc,
                        clock_ms=clock_ms,
                        sub_source=sub_source,
                        follow_indicators=True,
                    )
                    self._jumped_from_live = was_jumped_from_live or (plan.need_jump and not plan.was_extended)
                    return replay.raw
            finally:
                if suppressed:
                    self.suppressing_live -= 1

    async def _maybe_extend_future(self, min_remaining: int) -> None:
        """Auto-extend replay forward when stepping near the end of the loaded historical buffer,
        advancing signal, derived, and comparison caches in lockstep."""
        if self.replay is None:
            return
        raw = self.replay.raw
        if not getattr(raw, "has_more_after", False) or not raw.all["time"]:
            return
        remaining = len(raw.all["time"]) - raw.shown
        tf = raw.series.get("timeframe")
        try:
            sub_minute = bool(tf and is_sub_minute_timeframe(tf))
        except ValueError:
            sub_minute = False
        threshold = max(min_remaining, 200 if sub_minute else 500)
        if remaining > threshold:
            return
        last_open = raw.all["time"][-1]
        if last_open is None:
            return
        close_times = raw.all.get("closeTime")
        prev_end_raw = close_times[-1] if close_times and close_times[-1] is not None else last_open
        prev_end = int(prev_end_raw)
        batch_size = (
            min(3_600, max(1_000, min_remaining + 500))
            if sub_minute
            else max(10_000, min_remaining + 1_000)
        )
        newer_cols, has_more_after = await raw.base._fetch_forward(int(last_open), batch_size)
        added = raw.append_future(newer_cols, has_more_after)
        if added > 0:
            new_close_times = raw.all.get("closeTime")
            new_last_open = raw.all["time"][-1]
            new_end_raw = (
                new_close_times[-1]
                if new_close_times and new_close_times[-1] is not None
                else new_last_open
            )
            if new_end_raw is None:
                return
            new_end = int(new_end_raw)
            for binding in list(self.bindings.values()):
                if binding.reads_signals:
                    await binding.extend_replay_signals(prev_end, new_end)
                ensure_range = getattr(binding.instance, "ensure_replay_range", None)
                if ensure_range is not None:
                    await ensure_range(new_end)
            for comp in self._flow.comparisons.values():
                await comp.sync_window()

    def _stage_signals_for_step(self, prev_at: int, target_at: int, next_open: int | None) -> list[tuple[IndicatorBinding, dict]]:
        deferred: list[tuple[IndicatorBinding, dict]] = []
        if target_at <= prev_at:
            return deferred
        for binding in list(self.bindings.values()):
            if binding.reads_signals:
                full_snap = binding.stage_replay_signals(prev_at, target_at, next_open=next_open)
                if full_snap is not None:
                    deferred.append((binding, full_snap))
        return deferred

    def _apply_deferred_signals(self, deferred: list[tuple[IndicatorBinding, dict]]) -> None:
        engine = self._flow.indicators.engine
        for binding, full_snap in deferred:
            if binding.live() and isinstance(binding.instance, Instance):
                engine.update_signals(binding.instance, full_snap, event_time=None)

    async def step(self, count: int) -> None:
        flow = self._flow
        async with flow.lock:
            if self.replay is None:
                raise ContractError("conflict", t("The chart is not replaying"))
            await self._maybe_extend_future(count)
            prev_at = self.replay.raw.at
            next_open = self.replay.raw.peek_next_open()
            stepped_at = self.replay.raw.peek_step_at(count)
            deferred = self._stage_signals_for_step(prev_at, stepped_at, next_open) if stepped_at is not None else []
            self.replay.raw.step(count)
            self._apply_deferred_signals(deferred)
            flow.out.put(self.item())

    async def advance_to(self, clock_ms: int, *, sub_source: ReplayFeed | None = None) -> None:
        """Advance a synced follower pane to the layout replay clock ``clock_ms``."""
        flow = self._flow
        async with flow.lock:
            if self.replay is None:
                return
            while (
                getattr(self.replay.raw, "has_more_after", False)
                and self.replay.raw.all["time"]
                and self.replay.raw.all["time"][-1] is not None
                and int(self.replay.raw.all["time"][-1]) < clock_ms
            ):
                prev_len = len(self.replay.raw.all["time"])
                await self._maybe_extend_future(10_000)
                if len(self.replay.raw.all["time"]) == prev_len:
                    break
            await self._maybe_extend_future(500)
            prev_at = self.replay.raw.at
            next_open = self.replay.raw.peek_next_open()
            deferred = self._stage_signals_for_step(prev_at, clock_ms, next_open)
            self.replay.raw.advance_to(clock_ms, sub_source=sub_source)
            self._apply_deferred_signals(deferred)
            flow.out.put(self.item())

    async def stop(self) -> None:
        flow = self._flow
        async with flow.lock:
            self.pending = None
            self._pending_jumped_from_live = False
            if self.replay is not None:
                restore_live = self._jumped_from_live
                cur_base = flow.feed.raw if flow.feed is not None else None
                cur_rev = flow.feed_revision
                cur_spec = flow.feed_spec
                self.end(announce=True)
                has_ready_extended_bars = bool(
                    flow.extended
                    and flow.feed is not None
                    and flow.feed.ready.is_set()
                    and flow.feed.raw.columns["time"]
                )
                if restore_live and cur_base is not None and not has_ready_extended_bars:
                    if await self._restore_shared_feed_locked(cur_base, cur_rev, cur_spec):
                        return
                if flow.feed is not None and flow.feed.ready.is_set():
                    flow.on_replaced(flow.feed)
                    for binding in flow.bindings.values():
                        binding.resend()
                    if flow.document is not None:
                        await flow.follow_indicators(flow.document)
                    if flow.feed.status is not None:
                        flow.on_status(flow.feed)

    def end(self, announce: bool = False, *, preserve_pending: bool = False) -> None:
        self._jumped_from_live = False
        if not preserve_pending:
            self.pending = None
            self._pending_jumped_from_live = False
        for binding in self.bindings.values():
            binding.unbind()
        self.bindings.clear()
        if self.replay is not None:
            self.replay.close()
            self.replay = None
            if announce:
                self._flow.out.put(self.item())

    def on_backfill_prepended(self, extended_base: Feed) -> None:
        """Sync replay history, comparisons, and replay signal indicators after older bars were backfilled."""
        if self.replay is None:
            return
        flow = self._flow
        self.replay.raw.base = extended_base
        added = self.replay.raw.prepend_history(extended_base.columns)
        if added > 0:
            for binding in flow.comparisons.values():
                binding.replace()
                binding.schedule_sync_window()
            for binding in list(self.bindings.values()):
                if binding.reads_signals:
                    flow.spawn(binding.refresh_window_signals())

    def item(self) -> dict:
        if self.replay is None:
            return {"type": "replay", "active": False, "at": None, "end": False}
        raw = self.replay.raw
        if raw.forming is not None:
            last_at = raw.forming["time"]
        elif raw.columns["time"]:
            last_at = raw.columns["time"][-1]
        else:
            last_at = raw.at
        return {
            "type": "replay",
            "active": True,
            "at": last_at,
            "end": (
                raw.shown >= len(raw.all["time"])
                and raw.forming is None
                and not getattr(raw, "has_more_after", False)
            ),
        }
