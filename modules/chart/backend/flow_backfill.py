"""Sliding-window and jump backfill collaborator for ``ChartFlow``.

Coordinates feed pinning via ``Hub.pin``, lock-free I/O backfills/jumps, generation verification,
failed-jump rollback, and returning to the shared live feed without mutating ``feed.users`` directly.
"""
from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

from talyx_sdk import ContractError

from .orderflow_alerts import timeframe_ms

if TYPE_CHECKING:
    from .feeds import Feed
    from .flows import ChartFlow

LOG = logging.getLogger(__name__)


class BackfillCoordinator:
    """Coordinates sliding/jump historical backfills and live re-attachment for one ``ChartFlow``."""

    def __init__(self, flow: ChartFlow):
        self._flow = flow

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

    @staticmethod
    def _plan_backfill_locked(
        base: Feed,
        to: int | None,
        direction: str,
        in_replay: bool,
    ) -> tuple[dict | None, bool]:
        """Determine whether a backfill is a no-op or requires a one-step ``jump_to``."""
        series_dict = getattr(base, "series", None) or {}
        tf_ms = timeframe_ms(series_dict.get("timeframe")) or 60_000
        jump_dist = tf_ms * 10_000
        has_more_after = bool(getattr(base, "has_more_after", False))

        if direction == "forward":
            if in_replay or not has_more_after:
                return {
                    "loaded": 0,
                    "reachedStart": not base.has_more_before,
                    "limitReached": False,
                    "hasMoreAfter": has_more_after if in_replay else False,
                    "reattached": False,
                }, False
            return None, False

        need_jump = False
        if to is not None:
            if base.columns["time"]:
                first_t, last_t = base.columns["time"][0], base.columns["time"][-1]
                if in_replay and to > last_t:
                    return {
                        "loaded": 0,
                        "reachedStart": not base.has_more_before,
                        "limitReached": False,
                        "hasMoreAfter": has_more_after,
                        "reattached": False,
                    }, False
                if first_t <= to <= last_t:
                    return {
                        "loaded": 0,
                        "reachedStart": not base.has_more_before,
                        "limitReached": False,
                        "hasMoreAfter": has_more_after,
                        "reattached": False,
                    }, False
                if not in_replay and (to < first_t - jump_dist or (has_more_after and to > last_t + jump_dist)):
                    need_jump = True
            elif not in_replay:
                need_jump = True

        can_slide_forward = not in_replay and to is not None and has_more_after and to > (
            base.columns["time"][-1] if base.columns["time"] else -1
        )
        if not need_jump and not base.has_more_before and not can_slide_forward:
            return {
                "loaded": 0,
                "reachedStart": True,
                "limitReached": False,
                "hasMoreAfter": has_more_after,
                "reattached": False,
            }, False

        return None, need_jump

    async def _ensure_extended_feed_locked(self, need_jump: bool, in_replay: bool) -> bool:
        """Promote the chart to its private sliding feed when not yet extended; returns prior extended flag."""
        flow = self._flow
        was_extended = flow.extended
        if flow.extended:
            return was_extended
        doc = flow.document
        spec = flow.feed_spec
        if doc is None or spec is None:
            raise flow.no_feed()
        flow._pin_box_size_if_needed()
        flow.extended = True
        if in_replay or need_jump:
            switched = await flow.switch_feed(
                doc,
                spec,
                flow.feed_revision,
                suppress_emit=True,
                skip_subscribe=need_jump,
            )
        else:
            switched = await flow.switch_feed(doc, spec, flow.feed_revision)
        if not switched or not flow.current:
            raise flow.no_feed()
        if not need_jump and flow.feed is not None and flow.feed.ready.is_set() and flow.document is not None:
            await flow.follow_indicators(flow.document)
        return was_extended

    async def _run_io_backfill(
        self,
        extended_base: Feed,
        *,
        need_jump: bool,
        was_extended: bool,
        in_replay: bool,
        revision: int,
        spec: tuple | None,
        to: int | None,
        bars: int | None,
        direction: str,
        end: int | None,
    ) -> tuple[dict, bool]:
        """Run network/disk jump or backfill outside ``flow.lock``. Returns ``(result, restored_empty)``."""
        if need_jump and to is not None:
            try:
                result = await extended_base.jump_to(to, end_ms=end)
            except BaseException:
                if not was_extended and not extended_base.columns["time"]:
                    await self._restore_shared_feed_after_failed_jump(extended_base, revision, spec)
                raise
            if not result["loaded"] and not was_extended and not extended_base.columns["time"]:
                await self._restore_shared_feed_after_failed_jump(extended_base, revision, spec)
                return result, True
            return result, False

        await extended_base.wait_whole(latest_rows=1)
        if in_replay:
            result = await extended_base.backfill(to=to, bars=bars, direction=direction, end=end, slide=False)
        elif direction == "backward" and end is None:
            result = await extended_base.backfill(to=to, bars=bars)
        else:
            result = await extended_base.backfill(to=to, bars=bars, direction=direction, end=end)
        return result, False

    async def backfill(
        self,
        to: int | None,
        bars: int | None,
        *,
        direction: str = "backward",
        end: int | None = None,
    ) -> dict:
        flow = self._flow
        async with contextlib.AsyncExitStack() as stack:
            async with flow.lock:
                if flow._closed or not flow.current or flow.feed is None:
                    raise flow.no_feed()
                base = flow.feed.raw
                revision = flow.feed_revision
                spec = flow.feed_spec
                await stack.enter_async_context(flow.hub.pin(base))

            await base.wait_whole(latest_rows=1)

            async with flow.lock:
                if not self._is_generation_current(base, revision, spec):
                    raise flow.no_feed()
                in_replay = flow.replay is not None
                noop_result, need_jump = self._plan_backfill_locked(base, to, direction, in_replay)
                if noop_result is not None:
                    return noop_result
                was_extended = await self._ensure_extended_feed_locked(need_jump, in_replay)
                extended_base = flow.feed.raw
                revision = flow.feed_revision
                spec = flow.feed_spec
                if extended_base is not base:
                    await stack.enter_async_context(flow.hub.pin(extended_base))

            result, restored_empty = await self._run_io_backfill(
                extended_base,
                need_jump=need_jump,
                was_extended=was_extended,
                in_replay=in_replay,
                revision=revision,
                spec=spec,
                to=to,
                bars=bars,
                direction=direction,
                end=end,
            )
            if restored_empty:
                return result

            async with flow.lock:
                if not self._is_generation_current(extended_base, revision, spec):
                    raise flow.no_feed()
                if need_jump and flow.feed is not None and flow.feed.ready.is_set() and flow.document is not None:
                    await flow.follow_indicators(flow.document)
                if flow.replay is not None and result["loaded"] > 0:
                    flow.replay_controller.on_backfill_prepended(extended_base)
                return result

    async def _restore_shared_feed_after_failed_jump(self, failed_base: Feed, revision: int, spec: tuple | None) -> None:
        """If an initial one-step ``jump_to`` fails or yields zero bars on a fresh unsubscribed private
        feed, switch cleanly back to the shared live feed instead of leaving the chart blank."""
        flow = self._flow
        async with flow.lock:
            if not self._is_generation_current(failed_base, revision, spec):
                return
            doc = flow.document
            feed_spec = flow.feed_spec
            if doc is None or feed_spec is None:
                return
            flow.extended = False
            flow._pinned_box_size = None
            try:
                switched = await flow.switch_feed(doc, feed_spec, flow.feed_revision)
                if switched and flow.current and flow.feed is not None and flow.feed.ready.is_set() and flow.document is not None:
                    await flow.follow_indicators(flow.document)
            except (ContractError, OSError, RuntimeError) as exc:
                LOG.warning("Failed to restore shared feed for chart %s after failed jump_to: %s", flow.chart_id, exc)

    async def jump_latest(self) -> dict:
        """Switch cleanly back to the shared live 10k feed (user clicked 'Jump to latest')."""
        flow = self._flow
        async with flow.lock:
            if flow._closed or not flow.current or flow.feed is None:
                raise flow.no_feed()
            if flow.replay is not None:
                return {"switched": False, "rows": len(flow.replay.feed.columns["time"])}
            if not flow.extended and not getattr(flow.feed.raw, "has_more_after", False):
                return {"switched": False, "rows": len(flow.feed.columns["time"])}
            doc = flow.document
            feed_spec = flow.feed_spec
            if doc is None or feed_spec is None:
                raise flow.no_feed()
            flow.extended = False
            flow._pinned_box_size = None
            switched = await flow.switch_feed(doc, feed_spec, flow.feed_revision)
            if not switched or not flow.current or flow.feed is None:
                raise flow.no_feed()
            if flow.feed.ready.is_set() and flow.document is not None:
                await flow.follow_indicators(flow.document)
            for comp in flow.comparisons.values():
                comp.schedule_sync_window()
            return {"switched": True, "rows": len(flow.feed.columns["time"])}
