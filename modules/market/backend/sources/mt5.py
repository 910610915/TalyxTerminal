"""MetaTrader 5 local terminal data source (``mt5``).

Connects to an already-running MetaTrader 5 terminal via an isolated child process
(``mt5_worker.py``) so C-extension IPC never blocks Market's event loop. Never starts
MT5 silently: when the configured terminal is not running, returns ``local_program_off``
with a ``remedy`` pointing to ``market.launch_source``.

Key invariants:
- ``mt5:<server>:<symbol>`` v2 identity (``venueId = f"mt5:{server}"``, exact broker case in
  ``displaySymbol`` and ``nativeId``).
- Server timezone inference filters trailing Friday ``tick_volume <= 5`` ghost bars (e.g.
  MetaQuotes-Demo's Friday 23:00 1-tick bar on US/EU DST mismatch weeks) and falls back to
  an explicit preset rule selector when uninferrable.
- ``maxbars`` limit: pages strictly below ``maxbars`` and reports out-of-range 1-bar/empty
  returns as ``unavailable`` with an explanatory reason rather than ``source_has_none``.
- Offline cache stores discovered terminals, active server/account, ``maxbars``, and every
  symbol's ``CfdExecutionMaterial`` so UI, terms, and Quant backtests work when MT5 is closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import sys
import tempfile
from collections import Counter, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
import pyarrow.parquet as pq
from talyx_sdk.i18n import mark, t
from talyx_sdk.jobs import spawn

from vocabulary.identity import timeframe_nanoseconds

from .. import bar_gaps, bars, calendars
from ..common import DAY_NS, NS, MarketError, iso_of_ns, now_ns
from ..routing import in_worker
from ..store import DocumentStore
from . import tick_agg
from ._fanout import CLOSED as _CLOSED
from ._fanout import BoundedFanoutHub, BoundedSubscriberQueue
from .base import History, SettleRule, Source, Target, coverage, row
from .mt5_helpers import (
    _ATHENS as _ATHENS,
)
from .mt5_helpers import (
    _EPOCH_NAIVE as _EPOCH_NAIVE,
)
from .mt5_helpers import (
    _EPOCH_UTC as _EPOCH_UTC,
)
from .mt5_helpers import (
    _NY as _NY,
)
from .mt5_helpers import (
    _TIMEFRAMES as _TIMEFRAMES,
)
from .mt5_helpers import (
    MS as MS,
)
from .mt5_helpers import (
    MT5_CHUNK_BARS as MT5_CHUNK_BARS,
)
from .mt5_helpers import (
    MT5_HISTORY_PAGE_BARS as MT5_HISTORY_PAGE_BARS,
)
from .mt5_helpers import (
    MT5_TICK_CHUNK_NS as MT5_TICK_CHUNK_NS,
)
from .mt5_helpers import (
    TICK_FLAG_BUY as TICK_FLAG_BUY,
)
from .mt5_helpers import (
    TICK_FLAG_LAST as TICK_FLAG_LAST,
)
from .mt5_helpers import (
    TICK_FLAG_SELL as TICK_FLAG_SELL,
)
from .mt5_helpers import (
    TICK_FLAG_VOLUME as TICK_FLAG_VOLUME,
)
from .mt5_helpers import (
    TZ_CHOICES as TZ_CHOICES,
)
from .mt5_helpers import (
    _disconnected_error as _disconnected_error,
)
from .mt5_helpers import (
    _dt_to_epoch_sec as _dt_to_epoch_sec,
)
from .mt5_helpers import (
    _is_weekend_window as _is_weekend_window,
)
from .mt5_helpers import (
    _maxbars_horizon_ns as _maxbars_horizon_ns,
)
from .mt5_helpers import (
    _off_error as _off_error,
)
from .mt5_helpers import (
    _rule_label as _rule_label,
)
from .mt5_helpers import (
    _translate_worker_message as _translate_worker_message,
)
from .mt5_helpers import (
    calendar_spec_for_rule as calendar_spec_for_rule,
)
from .mt5_helpers import (
    infer_asset_class as infer_asset_class,
)
from .mt5_helpers import (
    infer_server_timezone as infer_server_timezone,
)
from .mt5_helpers import (
    mt5_periods_for_maxbars,
    mt5_server_has_real_trades,
)
from .mt5_helpers import (
    mt5_uses_24_5_gap_calendar as mt5_uses_24_5_gap_calendar,
)
from .mt5_helpers import (
    parse_mt5_trade_ticks as parse_mt5_trade_ticks,
)
from .mt5_helpers import (
    server_to_utc_ns_array as server_to_utc_ns_array,
)
from .mt5_helpers import (
    server_to_utc_sec as server_to_utc_sec,
)
from .mt5_helpers import (
    spread_points_to_price_diff as spread_points_to_price_diff,
)
from .mt5_helpers import (
    symbol_to_cfd_material as symbol_to_cfd_material,
)
from .mt5_helpers import (
    utc_to_server_sec as utc_to_server_sec,
)
from .mt5_service_client import (
    _BridgeServiceClient,
    inspect_bridge_status,
    install_bridge_plugin,
    mt5_transport_mode,
    normalize_terminal_path_input,
    resolve_terminal_layout,
)
from .mt5_service_client import (
    discover_terminals_cross_platform as discover_terminals,
)
from .mt5_service_client import (
    find_running_terminal_pid_cross_platform as find_running_terminal_pid,
)
from .mt5_service_client import (
    is_valid_terminal_path as _is_valid_terminal_path,
)
from .mt5_worker import is_portable_terminal
from .quotes import make_quote

logger = logging.getLogger(__name__)
_LIVE_OPS = frozenset({"rates_last", "ticks_last", "ticks_from"})


class _Mt5Transport(Protocol):
    """Unified async RPC transport implemented by Windows ``_WorkerClient`` and cross-platform ``_BridgeServiceClient``."""

    async def call(self, op: str, *, timeout: float | None = None, **params: Any) -> dict[str, Any]: ...
    async def close(self) -> None: ...


class _PriorityGate:
    """Exclusive async gate that lets live RPCs jump ahead of queued history RPCs without starving history."""

    def __init__(self, *, max_high_streak: int = 8):
        self._locked = False
        self._high: deque[asyncio.Future[None]] = deque()
        self._normal: deque[asyncio.Future[None]] = deque()
        self._high_streak = 0
        self._max_high_streak = max_high_streak

    async def acquire(self, *, high: bool = False) -> None:
        if not self._locked and not self._high and not self._normal:
            self._locked = True
            self._high_streak = 1 if high else 0
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        queue = self._high if high else self._normal
        queue.append(fut)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                self.release()
            else:
                with contextlib.suppress(ValueError):
                    queue.remove(fut)
            raise

    def release(self) -> None:
        while self._high and self._high[0].done():
            self._high.popleft()
        while self._normal and self._normal[0].done():
            self._normal.popleft()
        pick_high = bool(self._high) and (not self._normal or self._high_streak < self._max_high_streak)
        if pick_high:
            fut = self._high.popleft()
            self._high_streak += 1
            fut.set_result(None)
        elif self._normal:
            fut = self._normal.popleft()
            self._high_streak = 0
            fut.set_result(None)
        elif self._high:
            fut = self._high.popleft()
            self._high_streak = 1
            fut.set_result(None)
        else:
            self._locked = False
            self._high_streak = 0

    @contextlib.asynccontextmanager
    async def hold(self, *, high: bool = False):
        await self.acquire(high=high)
        try:
            yield
        finally:
            self.release()


class _WorkerClient:
    """Async JSON-RPC client owning one ``mt5_worker.py`` subprocess."""

    def __init__(self, *, default_timeout: float = 60.0):
        self._proc: asyncio.subprocess.Process | None = None
        self._job = None
        self._gate = _PriorityGate()
        self._seq = 0
        self._default_timeout = float(default_timeout)
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=64)
        self._dirty = False

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._stderr_tail.append(line)
                    logger.debug("mt5_worker stderr: %s", line)
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError) as exc:
            logger.debug("mt5_worker stderr reader stopped: %s", exc)

    async def _cancel_stderr(self, task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, OSError, ValueError):
            pass

    async def _reset_proc(self) -> None:
        proc = self._proc
        job = self._job
        stderr_task = self._stderr_task
        self._proc = None
        self._job = None
        self._stderr_task = None
        self._dirty = False
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    pass
            except (OSError, RuntimeError):
                pass
        await self._cancel_stderr(stderr_task)
        if job is not None:
            job.close()

    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        await self._reset_proc()
        self._stderr_tail.clear()
        worker_module = "modules.market.backend.sources.mt5_worker"
        env = dict(os.environ)
        proc, job = await spawn(
            [sys.executable, "-u", "-m", worker_module],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
            env=env,
        )
        self._proc = proc
        self._job = job
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc))
        return proc

    async def call(self, op: str, *, timeout: float | None = None, **params) -> dict[str, Any]:
        eff_timeout = (
            float(timeout)
            if timeout is not None
            else (min(15.0, self._default_timeout) if op == "ticks_last" else self._default_timeout)
        )
        async with self._gate.hold(high=op in _LIVE_OPS):
            if self._dirty:
                await self._reset_proc()
            proc = await self._ensure_proc()
            self._seq += 1
            req_id = self._seq
            payload = (json.dumps({"id": req_id, "op": op, **params}, separators=(",", ":")) + "\n").encode("utf-8")
            assert proc.stdin is not None and proc.stdout is not None
            self._dirty = True
            proc.stdin.write(payload)
            await proc.stdin.drain()
            self._dirty = False

            loop = asyncio.get_running_loop()
            deadline = loop.time() + eff_timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    await self._reset_proc()
                    raise MarketError("source_unavailable", t("MetaTrader 5 request timed out"), source_id="mt5")
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except TimeoutError:
                    await self._reset_proc()
                    raise MarketError("source_unavailable", t("MetaTrader 5 request timed out"), source_id="mt5") from None
                if not line:
                    stderr_task = self._stderr_task
                    if stderr_task is not None and not stderr_task.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.5)
                        except (TimeoutError, asyncio.CancelledError):
                            pass
                    err_text = "\n".join(self._stderr_tail).strip()
                    await self._reset_proc()
                    raise MarketError(
                        "source_unavailable",
                        t("MetaTrader 5 worker exited unexpectedly: {err}", err=err_text[-200:]),
                        source_id="mt5",
                    )
                try:
                    reply = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    await self._reset_proc()
                    raise MarketError(
                        "source_unavailable",
                        t("MetaTrader 5 worker returned malformed response: {err}", err=str(exc)[:120]),
                        source_id="mt5",
                    ) from exc
                reply_id = reply.get("id")
                if isinstance(reply_id, int) and reply_id < req_id:
                    logger.debug("Discarding stale MT5 worker reply id=%s (expected %s)", reply_id, req_id)
                    continue
                if reply_id != req_id:
                    await self._reset_proc()
                    raise MarketError(
                        "source_unavailable",
                        t("MetaTrader 5 worker protocol mismatch"),
                        source_id="mt5",
                    )
                break

            if not reply.get("ok"):
                code = reply.get("code") or "source_unavailable"
                raw_msg = reply.get("message")
                if code == "local_program_off":
                    raise _off_error(raw_msg)
                msg = _translate_worker_message(raw_msg) if raw_msg else t("MetaTrader 5 request failed")
                raise MarketError(code, msg, source_id="mt5")
            return reply["result"]

    async def close(self) -> None:
        async with self._gate.hold(high=True):
            proc = self._proc
            job = self._job
            stderr_task = self._stderr_task
            self._proc = None
            self._job = None
            self._stderr_task = None
            self._dirty = False
            if proc is not None and proc.returncode is None:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(b'{"id":0,"op":"shutdown"}\n')
                    await proc.stdin.drain()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except (TimeoutError, OSError, RuntimeError) as exc:
                    logger.debug("Graceful MT5 worker shutdown failed: %s", exc)
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        logger.debug("MT5 worker already exited before terminate")
                    else:
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except TimeoutError:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                logger.debug("MT5 worker already exited before kill")
                            else:
                                try:
                                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                                except TimeoutError:
                                    pass
                        except (OSError, RuntimeError):
                            pass
            await self._cancel_stderr(stderr_task)
            if job is not None:
                job.close()


class _Mt5QuotePoller:
    """Single batched ``ticks_last`` poller using bounded fanout across live MT5 quote and 1s bar subscriptions."""

    def __init__(self, source: Mt5Source, *, maxsize: int = 256):
        self.source = source
        self._hub = BoundedFanoutHub(maxsize=maxsize, policy="drop_oldest", sentinel=_CLOSED)
        self._rules: dict[str, str] = {}
        self._servers: dict[str, str | None] = {}
        self._queue_servers: dict[BoundedSubscriberQueue, str | None] = {}
        self._mismatched_queues: set[BoundedSubscriberQueue] = set()
        self._subscribed_queues: set[BoundedSubscriberQueue] = set()
        self._last_msc: dict[str, int] = {}
        self._task: asyncio.Task | None = None
        self._closed = False

    @property
    def _subscribers(self):
        return self._hub._subscribers

    def subscribe(self, symbol: str, rule: str, *, server: str | None = None) -> BoundedSubscriberQueue:
        self._closed = False
        queue = self._hub.subscribe(symbol)
        self._rules[symbol] = rule
        self._servers[symbol] = server
        self._queue_servers[queue] = server
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._poll())
        return queue

    def refresh_rules(self) -> None:
        """Hot-update active quote poller timezone rules after ``timezoneRule`` changes."""
        for sym in list(self._rules):
            eff = self.source._effective_rule(self._servers.get(sym))
            if eff:
                self._rules[sym] = eff
        self._last_msc.clear()

    def unsubscribe(self, symbol: str, queue: BoundedSubscriberQueue) -> None:
        self._subscribed_queues.discard(queue)
        self._queue_servers.pop(queue, None)
        self._mismatched_queues.discard(queue)
        if self._hub.unsubscribe(symbol, queue):
            self._rules.pop(symbol, None)
            self._servers.pop(symbol, None)
            self._last_msc.pop(symbol, None)
        if not self._hub.has_subscribers() and self._task is not None and not self._task.done():
            self._task.cancel()
            self._task = None

    def _broadcast_all(self, event: dict) -> None:
        self._hub.broadcast_all(event)

    def _partition_by_server(
        self, sym: str, active_server: str | None
    ) -> tuple[list[BoundedSubscriberQueue], list[tuple[BoundedSubscriberQueue, str]]]:
        matched: list[BoundedSubscriberQueue] = []
        mismatched: list[tuple[BoundedSubscriberQueue, str]] = []
        for queue in self._hub.subscribers(sym):
            exp = self._queue_servers.get(queue)
            if exp and active_server and exp.lower() != active_server.lower():
                mismatched.append((queue, exp))
            else:
                matched.append(queue)
        return matched, mismatched

    async def _poll(self) -> None:
        # Let sibling Feeds attached in the same quotes.open() batch register before the first IPC call.
        await asyncio.sleep(0)
        degraded = False
        while self._hub.has_subscribers() and not self._closed:
            path = self.source._resolved_terminal_path()
            if not path:
                err = _off_error("mt5_not_found")
                if not degraded:
                    degraded = True
                    self._subscribed_queues.clear()
                    self._mismatched_queues.clear()
                    self._broadcast_all({"type": "gap", "problem": err.problem()})
                await asyncio.sleep(min(2.0, max(self.source.poll_seconds * 20, 0.02)))
                continue
            symbols = sorted(self._hub.keys())
            active_server = await self.source._active_server(path)
            eligible_symbols: list[str] = []
            for sym in symbols:
                matched, mismatched = self._partition_by_server(sym, active_server)
                for queue, exp in mismatched:
                    if queue not in self._mismatched_queues:
                        self._mismatched_queues.add(queue)
                        self._subscribed_queues.discard(queue)
                        assert active_server is not None
                        queue.put_nowait({
                            "type": "gap",
                            "problem": self.source._server_mismatch_error(exp, active_server).problem(),
                        })
                if matched:
                    eligible_symbols.append(sym)
                else:
                    self._last_msc.pop(sym, None)
            if not eligible_symbols:
                await asyncio.sleep(min(1.0, max(self.source.poll_seconds * 10, 0.02)))
                continue
            try:
                res = await self.source.worker.call("ticks_last", path=path, symbols=eligible_symbols)
            except MarketError as exc:
                self.source._connected_path = None
                degraded = True
                self._subscribed_queues.clear()
                self._mismatched_queues.clear()
                self._broadcast_all({"type": "gap", "problem": exc.problem()})
                await asyncio.sleep(min(2.0, max(self.source.poll_seconds * 20, 0.02)))
                continue
            if res.get("connected") is False:
                if not degraded:
                    degraded = True
                    self._subscribed_queues.clear()
                    self._mismatched_queues.clear()
                    self._broadcast_all({"type": "gap", "problem": _disconnected_error().problem()})
                await asyncio.sleep(min(2.0, max(self.source.poll_seconds * 10, 0.02)))
                continue
            degraded = False
            post_server = await self.source._active_server(path)
            ticks = res.get("ticks") or {}
            for sym in eligible_symbols:
                deliver_queues, post_mismatched = self._partition_by_server(sym, post_server)
                for queue, exp in post_mismatched:
                    if queue not in self._mismatched_queues:
                        self._mismatched_queues.add(queue)
                        self._subscribed_queues.discard(queue)
                        assert post_server is not None
                        queue.put_nowait({
                            "type": "gap",
                            "problem": self.source._server_mismatch_error(exp, post_server).problem(),
                        })
                if not deliver_queues:
                    self._last_msc.pop(sym, None)
                    continue
                for queue in deliver_queues:
                    self._mismatched_queues.discard(queue)
                    if queue not in self._subscribed_queues:
                        self._subscribed_queues.add(queue)
                        queue.put_nowait({"type": "subscribed", "mode": "live"})
                tick = ticks.get(sym)
                if tick is None:
                    continue
                msc = int(tick["time_msc"])
                if self._last_msc.get(sym) == msc:
                    continue
                self._last_msc[sym] = msc
                rule = self.source._effective_rule(self._servers.get(sym)) or self._rules.get(sym, "ny17")
                ts_ns = int(server_to_utc_ns_array(np.asarray([msc], dtype=np.int64), rule)[0])
                bid, ask = float(tick["bid"]), float(tick["ask"])
                last_px = float(tick["last"]) if tick.get("last") else 0.0
                price = last_px if last_px > 0 else bid if bid > 0 else ask
                ts_s = str(ts_ns)
                event = {
                    "type": "ticker",
                    "quote": make_quote(
                        price=price,
                        last=last_px if last_px > 0 else None,
                        bid=bid if bid > 0 else None,
                        ask=ask if ask > 0 else None,
                        as_of=ts_ns,
                        field_as_of={"price": ts_s, **({"bid": ts_s} if bid > 0 else {}),
                                     **({"ask": ts_s} if ask > 0 else {})},
                        delayed=False,
                    ),
                }
                for queue in deliver_queues:
                    queue.put_nowait(event)
            await asyncio.sleep(self.source.poll_seconds)

    async def close(self) -> None:
        self._closed = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        self._hub.close_all()
        self._rules.clear()
        self._servers.clear()
        self._queue_servers.clear()
        self._mismatched_queues.clear()
        self._subscribed_queues.clear()
        self._last_msc.clear()


class Mt5Source(Source):
    """Local MetaTrader 5 source (subprocess IPC, server timezone inference, bars + ticks)."""

    id = "mt5"
    estimated_rows_per_sec = 80_000.0
    status_detail_key = "mt5"
    descriptor = {
        "name": "MetaTrader 5",
        "sourceIds": ["mt5"],
        "kinds": ["listings", "bars", "quotes", "trades"],
        "assetClasses": ["fx", "precious_metal", "index", "commodity", "crypto", "equity"],
        "credentials": "none",
        "paid": False,
        "supports": ["catalog", "history", "live", "configure"],
        "localGateway": True,
        "settings": [
            {"name": "terminalPath", "label": mark("Terminal"), "type": "string", "secret": False, "required": False},
            {"name": "timezoneRule", "label": mark("Server timezone rule"), "type": "choice",
             "choices": list(TZ_CHOICES), "secret": False, "required": False, "default": "auto"},
            {"name": "autoLaunchOnStartup", "label": mark("Launch MetaTrader 5 when TALYX starts"),
             "type": "boolean", "secret": False, "required": False, "default": False},
        ],
    }

    def archive_settle_rules(self, source_id: str, timeframe: str | None) -> SettleRule:
        # 100ms-polled live 1s bars can miss intra-poll ticks; mark provisional so real copy_ticks_range history settles them.
        if timeframe == "1s":
            return SettleRule(always_provisional=True)
        return SettleRule()

    def status_detail(self, source_id: str) -> dict[str, Any] | None:
        return self.cached_status()

    def gap_calendar(self, source_id: str, instrument: dict[str, Any]) -> str | None:
        return instrument.get("calendarId") if mt5_uses_24_5_gap_calendar(instrument) else None

    def _allows_real_trades_for_instrument(self, instrument: dict[str, Any]) -> bool:
        venue = str(instrument.get("venueId") or "")
        if not venue.lower().startswith("mt5:"):
            return True
        server = venue.split(":", 1)[1] if ":" in venue else None
        if server == "*":
            server = None
        symbol = str(instrument.get("nativeId") or instrument.get("symbol") or "").strip()
        if symbol:
            return bool(self.supports_real_trades(server, symbol))
        target_srv = server or self._state.get("server")
        if not target_srv:
            return False
        doc = self.cached_specs(target_srv)
        if not isinstance(doc, dict):
            return False
        return any(int((sym_spec or {}).get("chartMode") or 0) == 1 for sym_spec in (doc.get("symbols") or {}).values())

    def supports_historical_download(self, source_id: str, instrument: dict[str, Any], kind: str) -> bool:
        if kind == "trades":
            return self._allows_real_trades_for_instrument(instrument)
        return True

    def supports_live_recording(self, source_id: str, instrument: dict[str, Any], kind: str) -> bool:
        if kind == "trades":
            return self._allows_real_trades_for_instrument(instrument)
        return True

    def extra_capability_probes(self, source_id: str) -> list[tuple[str, list[tuple[dict[str, Any], str]]]]:
        server = self._state.get("server")
        if not server:
            return []
        srv_key = f"mt5:{server}"
        return [(
            srv_key,
            [({"identityVersion": 2, "venueId": srv_key, "assetClass": "fx", "marketType": "cfd"}, calendars.FX_24_5)],
        )]

    poll_seconds = 0.1  # 100ms live tick polling -> tick-to-screen p95 well under 0.5s

    def __init__(
        self,
        market,
        *,
        worker: _Mt5Transport | None = None,
        transport_mode: Literal["native", "service"] | None = None,
    ):
        super().__init__(market)
        self.cache = DocumentStore(market.root, "mt5-cache")
        self._transport_mode: Literal["native", "service"] = transport_mode or mt5_transport_mode()
        if worker is not None:
            self.worker: _Mt5Transport = worker
        elif self._transport_mode == "service":
            self.worker = _BridgeServiceClient()
        else:
            self.worker = _WorkerClient()
        self._state: dict[str, Any] = self.cache.read("state") or {}
        self._state.setdefault("inferredByServer", {})
        self._specs: dict[str, dict[str, Any]] = {}
        self._connected_path: str | None = None
        self._connect_lock = asyncio.Lock()
        self._tz_failed_servers: set[str] = set()
        self._quote_poller = _Mt5QuotePoller(self)
        self._restore_cached_calendar()

    def _restore_cached_calendar(self) -> None:
        inferred_map: dict[str, str] = dict(self._state.get("inferredByServer") or {})
        legacy_server = self._state.get("server")
        legacy_rule = self._state.get("inferredTimezoneRule")
        if legacy_server and legacy_rule and legacy_server not in inferred_map:
            inferred_map[legacy_server] = legacy_rule
            self._state["inferredByServer"] = inferred_map
        for srv, srv_rule in inferred_map.items():
            if not srv:
                continue
            eff = self._effective_rule(srv)
            tz, cutoff = calendar_spec_for_rule(eff or srv_rule or "ny17")
            calendars.register_calendar(
                f"mt5:{srv}",
                timezone=tz,
                day_start=cutoff,
                verified=bool(eff or srv_rule),
            )
        server = self._state.get("server")
        if server:
            rule = self._effective_rule(server)
            tz, cutoff = calendar_spec_for_rule(rule or "ny17")
            calendars.register_calendar(
                f"mt5:{server}",
                timezone=tz,
                day_start=cutoff,
                verified=bool(rule),
            )

    def _save_state(self) -> None:
        self.cache.write("state", self._state)

    def _inferred_rule(self, server: str | None = None) -> str | None:
        srv = server or self._state.get("server")
        inferred_map = self._state.get("inferredByServer") or {}
        if srv and srv in inferred_map and inferred_map[srv]:
            return str(inferred_map[srv])
        if srv is None or srv == self._state.get("server"):
            return self._state.get("inferredTimezoneRule")
        return None

    def _effective_rule(self, server: str | None = None) -> str | None:
        chosen = self.settings.get("timezoneRule")
        if chosen and chosen != "auto":
            return str(chosen)
        return self._inferred_rule(server)

    def _resolved_terminal_path(self) -> str | None:
        configured = normalize_terminal_path_input(self.settings.get("terminalPath"))
        if configured and _is_valid_terminal_path(configured):
            return configured
        cached = normalize_terminal_path_input(self._state.get("terminalPath"))
        if cached and _is_valid_terminal_path(cached):
            return cached
        terminals = discover_terminals()
        if terminals:
            return terminals[0]["path"]
        return None

    @staticmethod
    def _target_server(target: Target) -> str | None:
        venue = str(target.instrument.get("venueId") or "")
        if not venue.lower().startswith("mt5:"):
            return None
        srv = venue.split(":", 1)[1].strip()
        if not srv or srv == "*":
            return None
        return srv

    async def _active_server(self, path: str) -> str | None:
        peek = getattr(self.worker, "peek_active_account", None)
        if callable(peek):
            acct = await in_worker(peek, path)
            if isinstance(acct, tuple) and acct and acct[0]:
                return str(acct[0])
        return None

    def _server_mismatch_error(self, expected_server: str, actual_server: str) -> MarketError:
        return MarketError(
            "source_unavailable",
            t(
                "MetaTrader 5 is connected to {actual}, not {expected}",
                actual=actual_server,
                expected=expected_server,
            ),
            source_id=self.id,
            details={
                "reason": "mt5_server_mismatch",
                "expectedServer": expected_server,
                "activeServer": actual_server,
            },
        )

    async def _verify_server_parity(
        self, path: str, expected_server: str | None, *, current_server: str | None = None
    ) -> None:
        if not expected_server:
            return
        active = current_server or await self._active_server(path)
        if active and active.lower() != expected_server.lower():
            self._connected_path = None
            raise self._server_mismatch_error(expected_server, active)

    def bridge_status(self, path: str | None = None) -> dict[str, Any]:
        """Return bridge plugin state (``mode``, ``installed``, ``running``, protocol version, ``servicePath``)."""
        if path is None:
            target = self._resolved_terminal_path()
        else:
            target = normalize_terminal_path_input(path) or None
        bridge, _hb = inspect_bridge_status(self._transport_mode, target)
        return bridge

    async def install_bridge(self, *, terminal_path: str | None = None) -> dict[str, Any]:
        """Install or update precompiled ``TALYXBridge.ex5`` into the target MT5's ``MQL5/Services/`` folder."""
        explicit = normalize_terminal_path_input(terminal_path) if terminal_path is not None else ""
        path = explicit or self._resolved_terminal_path()
        if not path:
            raise MarketError(
                "not_found",
                t("No installed MetaTrader 5 terminal was found on this computer"),
                source_id="mt5",
            )
        return await in_worker(install_bridge_plugin, path)

    def cached_status(self) -> dict[str, Any]:
        """Offline-friendly metadata for UI (discovered terminals, account, maxbars, timezone state, bridge)."""
        terminals = list(discover_terminals())
        path = self._resolved_terminal_path()
        bridge, live_hb = inspect_bridge_status(self._transport_mode, path)
        running = bool(path and find_running_terminal_pid(path) is not None) or bool(bridge["running"])
        if path:
            path_norm = os.path.normcase(os.path.abspath(path))
            known_norms = {os.path.normcase(os.path.abspath(item["path"])) for item in terminals}
            if path_norm not in known_norms:
                p_obj = Path(path)
                fallback_label = p_obj.stem if p_obj.suffix.lower() == ".app" else (p_obj.parent.name or "MetaTrader 5")
                terminals.insert(0, {
                    "label": fallback_label,
                    "path": path,
                    "running": running,
                })
        maxbars = int((live_hb.maxbars if live_hb and live_hb.maxbars else None) or self._state.get("maxbars") or 100000)
        acct_info = self._state.get("account")
        acct_label = (
            str(live_hb.login)
            if live_hb and live_hb.login
            else (
                str(acct_info.get("login"))
                if isinstance(acct_info, dict) and acct_info.get("login")
                else (str(acct_info) if acct_info else None)
            )
        )
        cached_path = self._state.get("terminalPath")
        cached_norm = os.path.normcase(os.path.abspath(cached_path)) if cached_path else None
        path_norm_sel = os.path.normcase(os.path.abspath(path)) if path else None
        server = (live_hb.server if live_hb and live_hb.server else None) or self._state.get("server")
        chosen = self.settings.get("timezoneRule")
        inferred_rule = self._inferred_rule(server)
        effective = self._effective_rule(server)
        earliest_1m_ns = _maxbars_horizon_ns(now_ns(), maxbars, 60 * NS, effective or "ny17", skip_weekends=True)
        earliest_1m_month = datetime.fromtimestamp(earliest_1m_ns // NS, UTC).strftime("%Y-%m")
        timezone_inferred = bool(inferred_rule and (not chosen or chosen == "auto"))
        active_norm = path_norm_sel if live_hb else cached_norm
        return {
            "terminals": [
                {
                    "label": item["label"],
                    "folder": item["label"],
                    "path": item["path"],
                    "running": bool(item["running"]) or (
                        bool(bridge["running"])
                        and path_norm_sel is not None
                        and os.path.normcase(os.path.abspath(item["path"])) == path_norm_sel
                    ),
                    "server": (
                        server
                        if active_norm and os.path.normcase(os.path.abspath(item["path"])) == active_norm
                        else None
                    ),
                    "account": (
                        acct_label
                        if active_norm and os.path.normcase(os.path.abspath(item["path"])) == active_norm
                        else None
                    ),
                }
                for item in terminals
            ],
            "path": path,
            "selectedPath": path,
            "running": running,
            "server": server,
            "account": acct_label,
            "maxbars": maxbars,
            "earliest1mMonth": earliest_1m_month,
            "timezoneRule": chosen or "auto",
            "inferredTimezoneRule": inferred_rule,
            "effectiveTimezoneRule": effective,
            "timezoneInferred": timezone_inferred,
            "timezoneLabel": _rule_label(effective),
            "needsTimezoneSelection": bool(server) and effective is None,
            "observedAt": self._state.get("observedAt"),
            "bridge": bridge,
        }

    def cached_specs(self, server: str) -> dict[str, Any]:
        if server not in self._specs:
            doc = self.cache.read(f"specs-{server}")
            self._specs[server] = doc or {"server": server, "observedAt": None, "symbols": {}}
        return self._specs[server]

    def cfd_terms(self, record: dict) -> dict[str, Any] | None:
        """Return offline-cached ``CfdExecutionMaterial`` for an ``mt5:<server>:<symbol>`` record."""
        venue = record.get("venueId") or ""
        if not venue.lower().startswith("mt5:"):
            return None
        server = venue[4:]
        doc = self.cached_specs(server)
        symbols = doc.get("symbols") or {}
        key = record.get("nativeId") or record.get("displaySymbol") or record["symbol"]
        raw = symbols.get(key)
        if raw is None:
            upper = key.upper()
            raw = next((v for k, v in symbols.items() if k.upper() == upper), None)
        if raw is None:
            return None
        rule = self._effective_rule(server)
        if rule:
            tz, cutoff = calendar_spec_for_rule(rule)
        else:
            cal_id = f"mt5:{server}"
            tz = calendars.timezone(cal_id)
            cutoff = calendars.day_start(cal_id)
        account_currency = doc.get("accountCurrency")
        if not account_currency and self._state.get("server") == server:
            acct = self._state.get("account")
            if isinstance(acct, dict):
                account_currency = acct.get("currency")
        return symbol_to_cfd_material(
            raw,
            doc.get("observedAt") or iso_of_ns(now_ns()),
            timezone=tz,
            day_start=cutoff,
            account_currency=str(account_currency) if account_currency else None,
        )

    async def launch_plan(self, source_id: str, *, terminal_path: str | None = None) -> dict[str, Any]:
        explicit = normalize_terminal_path_input(terminal_path) if terminal_path is not None else ""
        path = explicit or self._resolved_terminal_path()
        if not path or not _is_valid_terminal_path(path):
            return {"alreadyRunning": False, "argv": None,
                    "message": t("No installed MetaTrader 5 terminal was found on this computer")}
        pid = await in_worker(find_running_terminal_pid, path)
        if pid is not None:
            return {"alreadyRunning": True, "pid": pid, "message": t("MetaTrader 5 is already running")}
        if sys.platform == "darwin":
            target = Path(path)
            app_path = target if target.suffix.lower() == ".app" else None
            if app_path is None:
                layout = await in_worker(resolve_terminal_layout, path)
                app_path = layout.app_path if layout is not None else None
            if app_path is None:
                return {"alreadyRunning": False, "argv": None,
                        "message": t("No installed MetaTrader 5 terminal was found on this computer")}
            return {"alreadyRunning": False, "argv": ["/usr/bin/open", "-a", str(app_path)], "cwd": None,
                    "message": t("Started MetaTrader 5")}
        exe = Path(path)
        argv = [str(exe)]
        if is_portable_terminal(exe):
            argv.append("/portable")
        return {"alreadyRunning": False, "argv": argv, "cwd": str(exe.parent),
                "message": t("Started MetaTrader 5")}

    def supports_real_trades(self, server: str | None, symbol: str) -> bool:
        """True when cached MT5 symbol spec indicates exchange/last-price real trade ticks (chartMode == 1)."""
        srv = server or self._state.get("server")
        if not srv:
            return False
        doc = self._specs.get(srv) or self.cache.read(f"specs-{srv}")
        if not doc:
            return False
        symbols = doc.get("symbols") or {}
        raw = symbols.get(symbol)
        if raw is None:
            upper = symbol.upper()
            raw = next((v for k, v in symbols.items() if k.upper() == upper), None)
        if not raw:
            return False
        # SYMBOL_CHART_MODE_LAST == 1 (exchange instruments with real last trade price & volume)
        return int(raw.get("chartMode") or 0) == 1

    def _explicitly_disallows_real_trades(self, server: str | None, symbol: str) -> bool:
        """True only when cached spec explicitly declares a non-exchange chartMode (e.g. bid-only FX/CFD)."""
        srv = server or self._state.get("server")
        if not srv:
            return False
        doc = self._specs.get(srv) or self.cache.read(f"specs-{srv}")
        if not doc:
            return False
        symbols = doc.get("symbols") or {}
        raw = symbols.get(symbol)
        if raw is None:
            upper = symbol.upper()
            raw = next((v for k, v in symbols.items() if k.upper() == upper), None)
        if not raw or "chartMode" not in raw or raw["chartMode"] is None:
            return False
        return int(raw["chartMode"]) != 1

    async def describe(self, source_id: str) -> dict:
        server = self._state.get("server")
        markets = [f"mt5:{server}"] if server else ["mt5:*"]
        scope = {"markets": markets}
        maxbars = int(self._state.get("maxbars") or 100000)
        bar_rows = max(500, min(MT5_HISTORY_PAGE_BARS, maxbars - 100))
        rule = self._effective_rule(server) or "ny17"
        periods = mt5_periods_for_maxbars(maxbars, bar_rows, rule)
        rows = [
            row(scope, "listings"),
            row(scope, "bars", periods, live="realtime", live_periods=list(_TIMEFRAMES), price_bases=["last"]),
            row(
                scope,
                "bars",
                [("1s", "2020-01-01", 86400, {
                    "synthesizedFrom": "quotes",
                    "downloadBytesPerDay": 7_500_000,
                    "diskBytesPerDay": 2_000_000,
                })],
                live="realtime",
                live_periods=["1s"],
                price_bases=["last"],
            ),
            row(
                scope,
                "quotes",
                [("1m", "2020-01-01", 100000, {
                    "downloadBytesPerDay": 7_500_000,
                    "diskBytesPerDay": 6_000_000,
                })],
                live="realtime",
            ),
        ]
        specs = self.cached_specs(server) if server else None
        if mt5_server_has_real_trades(specs):
            rows.append(row(scope, "trades", [("1m", "2020-01-01", 100000)], live="realtime"))
        return coverage(rows, concurrency=1, rpm=None)

    def _ipc_tmp_dir(self) -> Path:
        root = getattr(self.market, "root", None)
        base = (Path(root) / "tmp" / "mt5-ipc") if root is not None else (Path(tempfile.gettempdir()) / "mt5-ipc")
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _symbol_point(self, server: str | None, symbol: str) -> float | None:
        srv = server or self._state.get("server")
        if not srv:
            return None
        doc = self._specs.get(srv) or self.cache.read(f"specs-{srv}")
        if not doc:
            return None
        symbols = doc.get("symbols") or {}
        raw = symbols.get(symbol)
        if raw is None:
            upper = symbol.upper()
            raw = next((v for k, v in symbols.items() if k.upper() == upper), None)
        if not raw:
            return None
        pt = float(raw.get("point") or 0.0)
        if pt > 0.0 and math.isfinite(pt):
            return pt
        digits = int(raw.get("digits") or 0)
        if digits > 0:
            return 10.0 ** -digits
        return None

    @staticmethod
    def _read_and_unlink_parquet(path_str: str) -> dict[str, np.ndarray]:
        p = Path(path_str)
        try:
            table = pq.read_table(p)
            return {name: table.column(name).to_numpy(zero_copy_only=False) for name in table.column_names}
        finally:
            p.unlink(missing_ok=True)

    async def _on_connected(self, server: str, *, wait_catalog: bool = False) -> None:
        """Refresh coverage, clear stale ``mt5:*`` catalog failure, and load broker listings."""
        if not server:
            return
        entry = self.market.registry.entry("mt5") if hasattr(self.market, "registry") else None
        if entry is not None:
            entry.coverage = await self.describe("mt5")
            if entry.problem and entry.problem.get("code") == "local_program_off":
                entry.problem = None
            if entry.failed and entry.failed.get("code") == "local_program_off":
                entry.failed = None
        if not hasattr(self.market, "identity") or not hasattr(self.market, "instruments"):
            return
        await in_worker(self.market.identity.clear_catalog_state, "mt5:*", "listings")
        market_key = f"mt5:{server}"
        cats = await in_worker(self.market.identity.catalogs)
        already_ready = any(
            c["venue"] == market_key and c["family"] == "listings" and c["state"] == "ready"
            for c in cats
        )
        if not already_ready:
            task = self.market.instruments.load("mt5", market_key, "listings")
            if wait_catalog:
                await task

    async def probe(self, source_id: str) -> dict[str, Any]:
        """Connectivity check used by write_source(test / test_all) without launching MT5."""
        self._tz_failed_servers.clear()
        self._connected_path = None
        info = await self._connect(auto_catalog=False)
        server = info["account"]["server"] or self._state.get("server") or "MetaTrader5"
        await self._on_connected(server, wait_catalog=True)
        return info

    async def _ensure_session(self, path: str) -> str:
        """Reuse the active MT5 connection metadata instead of firing a connect RPC before every history page."""
        if self._connected_path == path and isinstance(self.worker, _BridgeServiceClient):
            active = await in_worker(self.worker.peek_active_account, path)
            if active is not None:
                cur_srv = str(self._state.get("server") or "")
                acct = self._state.get("account")
                cur_login = int(acct.get("login") or 0) if isinstance(acct, dict) else 0
                if (active[0] and active[0] != cur_srv) or (active[1] and cur_login and active[1] != cur_login):
                    self._connected_path = None
        server = self._state.get("server")
        if self._connected_path == path and server:
            return server
        async with self._connect_lock:
            server = self._state.get("server")
            if self._connected_path == path and server:
                return server
            info = await self._connect()
            return info["account"]["server"] or self._state.get("server") or "MetaTrader5"

    async def _connect(self, *, auto_catalog: bool = True) -> dict[str, Any]:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error("mt5_not_found")
        prev_server = self._state.get("server")
        prev_path = self._connected_path
        info = await self.worker.call("connect", path=path)
        acct = info["account"]
        term = info["terminal"]
        server = acct["server"] or "MetaTrader5"
        if prev_server != server or prev_path != path:
            self._tz_failed_servers.clear()
        self._connected_path = path
        self._state.update({
            "terminalPath": path,
            "server": server,
            "account": acct,
            "maxbars": int(term.get("maxbars") or 100000),
            "observedAt": iso_of_ns(now_ns()),
        })
        await in_worker(self._save_state)
        self._restore_cached_calendar()
        if auto_catalog and prev_server != server:
            await self._on_connected(server, wait_catalog=False)
        return info

    async def _ensure_timezone(self, path: str, server: str, symbols: list[dict[str, Any]] | None = None) -> str:
        rule = self._effective_rule(server)
        if rule:
            self._tz_failed_servers.discard(server)
            return rule
        if server in self._tz_failed_servers:
            return "ny17"
        # Pick benchmark FX symbol for H1 timezone inference.
        if symbols is None:
            cached = self.cached_specs(server).get("symbols") or {}
            if cached:
                symbols = [{"name": k, **v} for k, v in cached.items()]
        bench_candidates: list[str] = []
        if symbols:
            names = {s["name"].upper(): s["name"] for s in symbols}
            for pref in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
                if pref in names:
                    bench_candidates.append(names[pref])
            if not bench_candidates:
                for pref in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
                    for up, orig in names.items():
                        if up.startswith(pref):
                            bench_candidates.append(orig)
                            break
            if not bench_candidates:
                for s in symbols:
                    if infer_asset_class(s["name"], s.get("path", "")) in ("fx", "precious_metal"):
                        bench_candidates.append(s["name"])
                        break
        else:
            bench_candidates = ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]
        now_s = now_ns() // NS
        start_s = now_s - 365 * 86400
        # Add +14h to end_s so UTC+2..+14 broker server times aren't truncated on the current day.
        end_s = now_s + 14 * 3600
        for bench in bench_candidates[:2]:
            try:
                res = await self.worker.call("rates_range", path=path, symbol=bench, timeframe="1h",
                                             start=start_s, end=end_s)
                rows = res.get("rows") or []
                if not rows:
                    continue
                inferred = infer_server_timezone(rows, now_utc_sec=now_s)
                self._state["inferredTimezoneRule"] = inferred["rule"]
                self._state["timezoneCandidates"] = inferred["candidates"]
                if inferred["rule"]:
                    self._state.setdefault("inferredByServer", {})[server] = inferred["rule"]
                await in_worker(self._save_state)
                if inferred["rule"]:
                    self._restore_cached_calendar()
                    return inferred["rule"]
                break
            except MarketError:
                continue
        # Default fallback until user picks in preset selector; cache negative result for this session.
        self._tz_failed_servers.add(server)
        self._restore_cached_calendar()
        return "ny17"

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None
                      ) -> tuple[list[dict], str | None]:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        res = await self.worker.call("symbols", path=path)
        acct = res["account"]
        term = res["terminal"]
        server = acct["server"] or "MetaTrader5"
        observed = iso_of_ns(now_ns())
        self._connected_path = path
        self._state.update({
            "terminalPath": path,
            "server": server,
            "account": acct,
            "maxbars": int(term.get("maxbars") or 100000),
            "observedAt": observed,
        })
        await in_worker(self._save_state)
        raw_symbols = res.get("symbols") or []
        self._tz_failed_servers.discard(server)
        await self._ensure_timezone(path, server, raw_symbols)

        spec_map = {item["name"]: item for item in raw_symbols}
        doc = {
            "server": server,
            "accountCurrency": acct.get("currency") or None,
            "observedAt": observed,
            "symbols": spec_map,
        }
        self._specs[server] = doc
        await in_worker(self.cache.write, f"specs-{server}", doc)
        entry = self.market.registry.entries.get("mt5") if hasattr(self.market, "registry") else None
        if entry is not None:
            entry.coverage = await self.describe("mt5")

        market_key = f"mt5:{server}"
        calendar_id = market_key
        candidates = []
        for item in raw_symbols:
            sym = item["name"]
            asset_class = infer_asset_class(sym, item.get("path", ""))
            candidates.append({
                "type": "listing",
                "market": market_key,
                "code": sym,
                "displaySymbol": sym,
                "nativeId": sym,
                "name": item.get("description") or sym,
                "marketType": "cfd",
                "assetClass": asset_class,
                "currency": item.get("currencyProfit") or acct.get("currency") or "USD",
                "base": item.get("currencyBase") or None,
                "quote": item.get("currencyProfit") or None,
                "contractSize": np.format_float_positional(float(item.get("contractSize") or 1.0), trim="-"),
                "calendarId": "24_7" if asset_class == "crypto" else calendar_id,
            })
        return candidates, None

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive: tuple[str, int] | None = None) -> History:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        server = await self._ensure_session(path)
        expected_server = self._target_server(target)
        await self._verify_server_parity(path, expected_server, current_server=server)
        rule = await self._ensure_timezone(path, server)
        native = target.instrument.get("nativeId") or target.instrument.get("displaySymbol") or target.instrument["symbol"]

        if kind == "quotes":
            return await self._ticks_history(path, native, rule, start, end, expected_server=expected_server)
        if kind == "trades":
            if self._explicitly_disallows_real_trades(server, native):
                raise MarketError(
                    "unsupported",
                    t("MetaTrader 5 symbol {symbol} has no real exchange trade ticks", symbol=native),
                    source_id=self.id,
                )
            return await self._trades_history(path, native, rule, start, end, expected_server=expected_server)
        if kind != "bars":
            raise MarketError("unsupported", t("MetaTrader 5 does not provide {kind}", kind=kind), source_id=self.id)
        if price_basis != "last":
            raise MarketError("unsupported", t("MetaTrader 5 only provides last price bars"), source_id=self.id)

        tf = timeframe or "1m"
        if tf == "1s":
            return await self._bars_1s_history(
                path, server, native, target, rule, start, end, expected_server=expected_server
            )
        step = timeframe_nanoseconds(tf)
        maxbars = int(self._state.get("maxbars") or 100000)
        page_bars = max(500, min(MT5_HISTORY_PAGE_BARS, maxbars - 100))
        page_span = page_bars * step
        stop = min(end, start + page_span)
        nxt = stop if stop < end else None

        # Chunk large ranges so live 100ms polls can preempt between IPC chunks via _PriorityGate.
        chunk_span = min(page_bars, MT5_CHUNK_BARS) * step
        raw_rows: list[list[float]] = []
        worker_point: float | None = None
        chunk_start = start
        try:
            while chunk_start < stop:
                await self._verify_server_parity(path, expected_server)
                chunk_stop = min(stop, chunk_start + chunk_span)
                req_start_s = utc_to_server_sec(max(chunk_start, 0) // NS, rule)
                req_end_s = utc_to_server_sec(max(chunk_stop, 0) // NS, rule)
                res = await self.worker.call("rates_range", path=path, symbol=native, timeframe=tf,
                                             start=req_start_s, end=req_end_s)
                await self._verify_server_parity(path, expected_server)
                if res.get("point") and float(res["point"]) > 0:
                    worker_point = float(res["point"])
                raw_rows.extend(res.get("rows") or [])
                chunk_start = chunk_stop
        except MarketError:
            self._connected_path = None
            raise

        # Detect MT5's maxbars silent out-of-range behavior (empty or 1 boundary bar outside requested span).
        cal_id = target.instrument.get("calendarId") or f"mt5:{server}"
        skip_weekends = (target.instrument.get("assetClass") or "") != "crypto"
        maxbars_horizon = _maxbars_horizon_ns(now_ns(), maxbars, step, rule, skip_weekends=skip_weekends)
        is_weekend = skip_weekends and _is_weekend_window(start, stop, rule)
        if not raw_rows or (len(raw_rows) == 1 and server_to_utc_sec(int(raw_rows[0][0]), rule) * NS >= stop):
            if start < maxbars_horizon and not is_weekend:
                prob = MarketError(
                    "no_data",
                    t("Beyond MetaTrader 5 Max bars in chart limit ({maxbars} bars)", maxbars=maxbars),
                    source_id=self.id,
                ).problem()
                return History(bars.empty(), next=nxt, unavailable=[(start, stop, now_ns() + DAY_NS, prob)])
            holes = [] if is_weekend else await in_worker(
                bar_gaps.find_missing_bar_spans,
                cal_id, tf, "regular", start, stop, np.empty(0, dtype=np.int64),
            )
            if holes:
                return History(bars.empty(), next=nxt, partial_holes=holes)
            return History(bars.empty(), next=nxt, empty_reason="source_has_none")

        arr = np.asarray(raw_rows, dtype=np.float64)
        server_ms = arr[:, 0].astype(np.int64) * 1000
        times = server_to_utc_ns_array(server_ms, rule)
        # Prefer real_volume when available (> 0), else tick_volume.
        real_vol = arr[:, 6]
        tick_vol = arr[:, 5]
        vol = np.where(real_vol > 0, real_vol, tick_vol)
        if tf == "1d" and calendars.canonical(cal_id) != calendars.CONTINUOUS:
            _, close_times = calendars.daily_times(cal_id, calendars.trading_day(cal_id, times + 12 * 3600 * NS))
        else:
            close_times = times + step
        cols_dict = {
            "time": times,
            "close_time": close_times,
            "open": arr[:, 1],
            "high": arr[:, 2],
            "low": arr[:, 3],
            "close": arr[:, 4],
            "volume": vol,
        }
        if arr.shape[1] > 7:
            point = worker_point or self._symbol_point(server, native)
            if point is not None and point > 0.0:
                cols_dict["spread"] = spread_points_to_price_diff(arr[:, 7], point)
        cols = bars.sort_unique(cols_dict)
        cols = bars.window(cols, start, stop)
        if not bars.length(cols) and start < maxbars_horizon and not is_weekend:
            prob = MarketError(
                "no_data",
                t("Beyond MetaTrader 5 Max bars in chart limit ({maxbars} bars)", maxbars=maxbars),
                source_id=self.id,
            ).problem()
            return History(bars.empty(), next=nxt, unavailable=[(start, stop, now_ns() + DAY_NS, prob)])
        holes = [] if is_weekend else await in_worker(
            bar_gaps.find_missing_bar_spans,
            cal_id, tf, "regular", start, stop, cols["time"] if bars.length(cols) else np.empty(0, dtype=np.int64),
        )
        if not bars.length(cols) and not holes:
            return History(bars.empty(), next=nxt, empty_reason="source_has_none")
        return History(cols, next=nxt, partial_holes=holes)

    async def _fetch_ticks_chunk(
        self,
        path: str,
        native: str,
        rule: str,
        chunk_start: int,
        chunk_stop: int,
        *,
        expected_server: str | None = None,
    ) -> dict[str, np.ndarray]:
        """Fetch one <=6h tick slice using temporary Parquet IPC (falling back to inline JSON for legacy mocks)."""
        await self._verify_server_parity(path, expected_server)
        req_start_s = utc_to_server_sec(max(chunk_start, 0) // NS, rule)
        req_end_s = utc_to_server_sec(max(chunk_stop, 0) // NS, rule)
        out_dir = str(self._ipc_tmp_dir())
        try:
            res = await self.worker.call(
                "ticks_range", path=path, symbol=native, start=req_start_s, end=req_end_s, out_dir=out_dir
            )
            await self._verify_server_parity(path, expected_server)
        except MarketError:
            self._connected_path = None
            raise
        if "parquetPath" in res:
            pq_path = res.get("parquetPath")
            if not pq_path:
                return {}
            raw = await in_worker(self._read_and_unlink_parquet, pq_path)
            t_msc = raw.get("time_msc")
            if t_msc is None or len(t_msc) == 0:
                return {}
            server_ms = np.asarray(t_msc, dtype=np.int64)
            bids = np.asarray(raw["bid"], dtype=np.float64)
            asks = np.asarray(raw["ask"], dtype=np.float64)
            flags = np.asarray(raw["flags"], dtype=np.int32)
        else:
            t_msc = res.get("time_msc") or []
            if not t_msc:
                return {}
            server_ms = np.asarray(t_msc, dtype=np.int64)
            bids = np.asarray(res["bid"], dtype=np.float64)
            asks = np.asarray(res["ask"], dtype=np.float64)
            flags = np.asarray(res["flags"], dtype=np.int32)
        times = server_to_utc_ns_array(server_ms, rule)
        mask = (times >= chunk_start) & (times < chunk_stop)
        if not mask.any():
            return {}
        return {
            "time": times[mask],
            "bid": bids[mask],
            "ask": asks[mask],
            "flags": flags[mask],
        }

    async def _fetch_trades_chunk(
        self,
        path: str,
        native: str,
        rule: str,
        chunk_start: int,
        chunk_stop: int,
        *,
        expected_server: str | None = None,
    ) -> dict[str, np.ndarray]:
        """Fetch one <=6h trade-tick slice using temporary Parquet IPC (falling back to inline JSON for mocks)."""
        await self._verify_server_parity(path, expected_server)
        req_start_s = utc_to_server_sec(max(chunk_start, 0) // NS, rule)
        req_end_s = utc_to_server_sec(max(chunk_stop, 0) // NS, rule)
        out_dir = str(self._ipc_tmp_dir())
        try:
            res = await self.worker.call(
                "trades_range", path=path, symbol=native, start=req_start_s, end=req_end_s, out_dir=out_dir
            )
            await self._verify_server_parity(path, expected_server)
        except MarketError:
            self._connected_path = None
            raise
        if "parquetPath" in res:
            pq_path = res.get("parquetPath")
            if not pq_path:
                return {}
            raw = await in_worker(self._read_and_unlink_parquet, pq_path)
            if not raw or len(raw.get("time_msc", ())) == 0:
                return {}
            return parse_mt5_trade_ticks(raw, rule, chunk_start, chunk_stop)
        return parse_mt5_trade_ticks(res, rule, chunk_start, chunk_stop)

    async def _ticks_history(
        self,
        path: str,
        native: str,
        rule: str,
        start: int,
        end: int,
        *,
        expected_server: str | None = None,
    ) -> History:
        # Page one UTC day at a time and transfer <=6h slices over temp Parquet to stay far below 64 MiB IPC limit.
        stop = min(end, start + DAY_NS)
        nxt = stop if stop < end else None
        parts: list[dict[str, np.ndarray]] = []
        cursor = start
        while cursor < stop:
            c_stop = min(stop, cursor + MT5_TICK_CHUNK_NS)
            part = await self._fetch_ticks_chunk(
                path, native, rule, cursor, c_stop, expected_server=expected_server
            )
            if part and len(part["time"]):
                parts.append(part)
            cursor = c_stop
        if not parts:
            return History({}, next=nxt, empty_reason=None if nxt else "source_has_none")
        if len(parts) == 1:
            cols = parts[0]
        else:
            cols = {
                "time": np.concatenate([p["time"] for p in parts]),
                "bid": np.concatenate([p["bid"] for p in parts]),
                "ask": np.concatenate([p["ask"] for p in parts]),
                "flags": np.concatenate([p["flags"] for p in parts]),
            }
        order = np.argsort(cols["time"], kind="mergesort")
        cols = {k: v[order] for k, v in cols.items()}
        return History(cols, next=nxt)

    async def _trades_history(
        self,
        path: str,
        native: str,
        rule: str,
        start: int,
        end: int,
        *,
        expected_server: str | None = None,
    ) -> History:
        """Page exchange trade ticks (``COPY_TICKS_TRADE``) one day at a time in <=6h Parquet IPC slices."""
        stop = min(end, start + DAY_NS)
        nxt = stop if stop < end else None
        parts: list[dict[str, np.ndarray]] = []
        cursor = start
        while cursor < stop:
            c_stop = min(stop, cursor + MT5_TICK_CHUNK_NS)
            part = await self._fetch_trades_chunk(
                path, native, rule, cursor, c_stop, expected_server=expected_server
            )
            if part and len(part["time"]):
                parts.append(part)
            cursor = c_stop
        if not parts:
            return History({}, next=nxt, empty_reason=None if nxt else "source_has_none")
        if len(parts) == 1:
            cols = parts[0]
        else:
            cols = {
                "time": np.concatenate([p["time"] for p in parts]),
                "price": np.concatenate([p["price"] for p in parts]),
                "size": np.concatenate([p["size"] for p in parts]),
                "side": np.concatenate([p["side"] for p in parts]),
            }
        order = np.argsort(cols["time"], kind="mergesort")
        cols = {k: v[order] for k, v in cols.items()}
        return History(cols, next=nxt)

    async def _bars_1s_history(
        self,
        path: str,
        server: str,
        native: str,
        target: Target,
        rule: str,
        start: int,
        end: int,
        *,
        expected_server: str | None = None,
    ) -> History:
        """Synthesize MT5 1s bars: exchange mode uses trade prices; FX/CFD mode uses Bid + mean price spread."""
        stop = min(end, start + DAY_NS)
        nxt = stop if stop < end else None
        exchange_mode = self.supports_real_trades(server, native)
        if exchange_mode:
            local_tr = await in_worker(
                tick_agg.local_day_trades,
                self.market,
                target.instrument,
                start,
                stop,
                environment=target.environment,
            )
            if local_tr is not None:
                cols = await in_worker(tick_agg.aggregate_trades_columns, local_tr, NS, start=start, end=stop)
                if not bars.length(cols):
                    return History(bars.empty(), next=nxt, empty_reason=None if nxt else "source_has_none")
                return History(cols, next=nxt)
            agg = tick_agg.TradeBarAggregator(NS, start=start, end=stop)
            cursor = start
            while cursor < stop:
                c_stop = min(stop, cursor + MT5_TICK_CHUNK_NS)
                part = await self._fetch_trades_chunk(
                    path, native, rule, cursor, c_stop, expected_server=expected_server
                )
                if part and len(part["time"]):
                    await in_worker(agg.add_arrays, part["time"], part["price"], part["size"], part["side"])
                cursor = c_stop
            cols = await in_worker(agg.finish)
        else:
            point = self._symbol_point(server, native)
            sp_dec = min(10, max(2, -int(math.floor(math.log10(point))) + 2)) if point else 10
            local_q = await in_worker(
                tick_agg.local_day_quotes,
                self.market,
                target.instrument,
                start,
                stop,
                environment=target.environment,
            )
            if local_q is not None:
                cols = await in_worker(
                    tick_agg.aggregate_quotes_columns,
                    local_q,
                    NS,
                    price_mode="bid",
                    spread_decimals=sp_dec,
                    start=start,
                    end=stop,
                )
                if not bars.length(cols):
                    return History(bars.empty(), next=nxt, empty_reason=None if nxt else "source_has_none")
                return History(cols, next=nxt)
            agg_q = tick_agg.QuoteBarAggregator(
                NS, price_mode="bid", spread_decimals=sp_dec, start=start, end=stop
            )
            cursor = start
            while cursor < stop:
                c_stop = min(stop, cursor + MT5_TICK_CHUNK_NS)
                part = await self._fetch_ticks_chunk(
                    path, native, rule, cursor, c_stop, expected_server=expected_server
                )
                if part and len(part["time"]):
                    await in_worker(agg_q.add_arrays, part["time"], part["bid"], part["ask"])
                cursor = c_stop
            cols = await in_worker(agg_q.finish)
        if not bars.length(cols):
            return History(bars.empty(), next=nxt, empty_reason=None if nxt else "source_has_none")
        return History(cols, next=nxt)

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        server = await self._ensure_session(path)
        rule = await self._ensure_timezone(path, server)
        out: dict[str, dict] = {}
        matched_pairs: list[tuple[Target, str]] = []
        for target in targets:
            inst_id = target.instrument["instrumentId"]
            expected_server = self._target_server(target)
            if expected_server and server and expected_server.lower() != server.lower():
                out[inst_id] = {"problem": self._server_mismatch_error(expected_server, server).problem()}
                continue
            name = target.instrument.get("nativeId") or target.instrument.get("displaySymbol") or target.instrument["symbol"]
            matched_pairs.append((target, name))
        if not matched_pairs:
            return out
        names = [name for _, name in matched_pairs]
        try:
            res = await self.worker.call("ticks_last", path=path, symbols=names)
        except MarketError:
            self._connected_path = None
            raise
        post_server = await self._active_server(path)
        ticks = res.get("ticks") or {}
        for target, name in matched_pairs:
            inst_id = target.instrument["instrumentId"]
            expected_server = self._target_server(target)
            if expected_server and post_server and expected_server.lower() != post_server.lower():
                self._connected_path = None
                out[inst_id] = {"problem": self._server_mismatch_error(expected_server, post_server).problem()}
                continue
            tick = ticks.get(name)
            if not tick:
                out[inst_id] = {"problem": MarketError("no_data", t("No tick for {name}", name=name),
                                                       source_id=self.id).problem()}
                continue
            ts_ns = int(server_to_utc_ns_array(np.asarray([int(tick["time_msc"])], dtype=np.int64), rule)[0])
            ts = str(ts_ns)
            bid, ask = float(tick["bid"]), float(tick["ask"])
            last = float(tick["last"]) if tick.get("last") else bid
            price = last if last > 0 else bid if bid > 0 else ask
            out[inst_id] = {
                "quote": {
                    "price": np.format_float_positional(price, trim="-"),
                    "last": np.format_float_positional(last, trim="-") if last > 0 else None,
                    "bid": np.format_float_positional(bid, trim="-") if bid > 0 else None,
                    "ask": np.format_float_positional(ask, trim="-") if ask > 0 else None,
                    "mark": None,
                    "index": None,
                    "change": None,
                    "changePercent": None,
                    "changeBasis": None,
                    "asOf": ts,
                    "fieldAsOf": {"price": ts, "bid": ts, "ask": ts},
                    "delayed": False,
                }
            }
        return out

    async def _live_quotes(self, native: str, rule: str, *, server: str | None = None):
        queue = self._quote_poller.subscribe(native, rule, server=server)
        try:
            while True:
                event = await queue.get()
                if event is _CLOSED:
                    return
                yield event
        finally:
            self._quote_poller.unsubscribe(native, queue)

    async def _live_1s_bars(self, native: str, rule: str, *, server: str | None = None, exchange_mode: bool = False):
        """Drive live 1s bars by reusing ``_Mt5QuotePoller`` without opening a second IPC loop."""
        queue = self._quote_poller.subscribe(native, rule, server=server)
        # In exchange mode without real trade volumes, never fabricate volume=1.0 per polled quote.
        tracker = tick_agg.LiveQuoteBarTracker(tick_volume=0.0 if exchange_mode else 1.0)
        try:
            while True:
                wait_s = tracker.rollover_timeout(now_ns())
                try:
                    event = await (asyncio.wait_for(queue.get(), timeout=wait_s) if wait_s is not None else queue.get())
                except TimeoutError:
                    closed_evt = tracker.flush_closed(now_ns())
                    if closed_evt is not None:
                        yield closed_evt
                    continue
                if event is _CLOSED:
                    return
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype != "ticker":
                    continue
                q = event.get("quote") or {}
                raw_ts = q.get("asOf")
                if not raw_ts:
                    continue
                ts = int(raw_ts)
                tracker.observe_time(ts, now_ns())
                bid = float(q["bid"]) if q.get("bid") not in (None, "") else 0.0
                ask = float(q["ask"]) if q.get("ask") not in (None, "") else 0.0
                last_px = float(q["last"]) if q.get("last") not in (None, "") else 0.0
                px = (last_px if last_px > 0.0 else bid) if exchange_mode else (bid if bid > 0.0 else last_px)
                if px <= 0.0 or not math.isfinite(px):
                    continue
                sp = (ask - bid) if (bid > 0.0 and ask > 0.0) else None
                bucket = ts - (ts % NS)
                for bar_event in tracker.update(bucket, bucket + NS, px, sp):
                    yield bar_event
        finally:
            self._quote_poller.unsubscribe(native, queue)

    async def live(self, source_id: str, target: Target, kind: str, timeframe: str | None,
                   price_basis: str = "last", depth: int | None = None):
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        native = target.instrument.get("nativeId") or target.instrument.get("displaySymbol") or target.instrument["symbol"]
        expected_server = self._target_server(target)
        if kind == "quotes":
            server = await self._ensure_session(path)
            target_server = expected_server or server
            rule = await self._ensure_timezone(path, target_server)
            async for event in self._live_quotes(native, rule, server=target_server):
                yield event
            return
        if kind == "bars" and timeframe == "1s":
            server = await self._ensure_session(path)
            target_server = expected_server or server
            rule = await self._ensure_timezone(path, target_server)
            exchange_mode = self.supports_real_trades(target_server, native)
            async for event in self._live_1s_bars(native, rule, server=target_server, exchange_mode=exchange_mode):
                yield event
            return
        info = await self._connect()
        server = info["account"]["server"] or self._state.get("server") or "MetaTrader5"
        target_server = expected_server or server
        if kind == "trades":
            if self._explicitly_disallows_real_trades(target_server, native):
                raise MarketError(
                    "unsupported",
                    t("MetaTrader 5 symbol {symbol} has no real exchange trade ticks", symbol=native),
                    source_id=self.id,
                )
        rule = await self._ensure_timezone(path, target_server)
        tf = timeframe or "1m"
        step = timeframe_nanoseconds(tf) if kind == "bars" else 60 * NS
        cal_id = target.instrument.get("calendarId") or f"mt5:{target_server}"
        term_info = info.get("terminal") or {}
        if expected_server and server and expected_server.lower() != server.lower():
            degraded = True
            yield {"type": "gap", "problem": self._server_mismatch_error(expected_server, server).problem()}
        elif term_info.get("connected") is False:
            degraded = True
            yield {"type": "gap", "problem": _disconnected_error().problem()}
        else:
            degraded = False
            yield {"type": "subscribed", "mode": "live"}

        last_trade_msc = utc_to_server_sec(now_ns() // NS, rule) * 1000
        last_msc_counts: Counter[tuple[float, float, int]] = Counter()
        last_msc_emitted = 0
        current_open: int | None = None
        last_bar_sig: tuple[Any, ...] | None = None
        while True:
            # Hot-reload timezoneRule so changing broker timezone updates live streams immediately.
            rule = self._effective_rule(target_server) or rule
            active_srv = await self._active_server(path)
            if active_srv and active_srv.lower() != target_server.lower():
                self._connected_path = None
                if not degraded:
                    degraded = True
                    yield {"type": "gap", "problem": self._server_mismatch_error(target_server, active_srv).problem()}
                await asyncio.sleep(min(1.0, max(self.poll_seconds * 10, 0.02)))
                continue
            try:
                if kind == "trades":
                    res = await self.worker.call("ticks_from", path=path, symbol=native, from_msc=last_trade_msc)
                else:
                    res = await self.worker.call("rates_last", path=path, symbol=native, timeframe=tf, count=2)
            except MarketError as exc:
                self._connected_path = None
                degraded = True
                yield {"type": "gap", "problem": exc.problem()}
                await asyncio.sleep(min(2.0, max(self.poll_seconds * 20, 0.02)))
                continue
            post_srv = await self._active_server(path)
            if post_srv and post_srv.lower() != target_server.lower():
                self._connected_path = None
                if not degraded:
                    degraded = True
                    yield {"type": "gap", "problem": self._server_mismatch_error(target_server, post_srv).problem()}
                await asyncio.sleep(min(1.0, max(self.poll_seconds * 10, 0.02)))
                continue
            if res.get("connected") is False:
                if not degraded:
                    degraded = True
                    yield {"type": "gap", "problem": _disconnected_error().problem()}
                await asyncio.sleep(min(2.0, max(self.poll_seconds * 10, 0.02)))
                continue
            rule = self._effective_rule(target_server) or rule
            just_reconnected = False
            if degraded:
                degraded = False
                just_reconnected = True
                yield {"type": "subscribed", "mode": "live"}

            if kind == "trades":
                t_mscs = res.get("time_msc") or []
                lasts = res.get("last") or []
                vols = res.get("volume") or []
                flags_list = res.get("flags") or []
                if t_mscs:
                    server_ms = np.asarray(t_mscs, dtype=np.int64)
                    ts_arr = server_to_utc_ns_array(server_ms, rule)
                    out_rows: list[dict[str, Any]] = []
                    batch_counts_at_last: Counter[tuple[float, float, int]] = Counter()
                    for i, raw_msc in enumerate(t_mscs):
                        msc = int(raw_msc)
                        if msc < last_trade_msc:
                            continue
                        px = float(lasts[i]) if i < len(lasts) else 0.0
                        vol = float(vols[i]) if i < len(vols) else 0.0
                        fl = int(flags_list[i]) if i < len(flags_list) else 0
                        if px <= 0 or vol <= 0:
                            continue
                        sig = (px, vol, fl)
                        if msc == last_trade_msc:
                            batch_counts_at_last[sig] += 1
                            if batch_counts_at_last[sig] <= last_msc_counts[sig]:
                                continue
                            last_msc_counts[sig] = batch_counts_at_last[sig]
                            seq = last_msc_emitted
                            last_msc_emitted += 1
                        else:
                            last_trade_msc = msc
                            last_msc_counts = Counter({sig: 1})
                            batch_counts_at_last = Counter({sig: 1})
                            seq = 0
                            last_msc_emitted = 1
                        is_buy = bool(fl & TICK_FLAG_BUY)
                        is_sell = bool(fl & TICK_FLAG_SELL)
                        side = "buy" if (is_buy and not is_sell) else "sell" if (is_sell and not is_buy) else None
                        out_rows.append({
                            "id": f"{msc}:{seq}",
                            "time": str(int(ts_arr[i])),
                            "price": np.format_float_positional(px, trim="-"),
                            "amount": np.format_float_positional(vol, trim="-"),
                            "side": side,
                        })
                    if out_rows:
                        yield {"type": "trades", "rows": out_rows}
            elif kind == "bars":
                raw_rows = res.get("rows") or []
                if raw_rows:
                    arr = np.asarray(raw_rows, dtype=np.float64)
                    server_ms = arr[:, 0].astype(np.int64) * 1000
                    times = server_to_utc_ns_array(server_ms, rule)
                    if tf == "1d" and calendars.canonical(cal_id) != calendars.CONTINUOUS:
                        _, closes = calendars.daily_times(cal_id, calendars.trading_day(cal_id, times + 12 * 3600 * NS))
                    else:
                        closes = times + step
                    real_vol = arr[:, 6]
                    tick_vol = arr[:, 5]
                    vols = np.where(real_vol > 0, real_vol, tick_vol)

                    live_point = (
                        float(res["point"]) if res.get("point") and float(res["point"]) > 0
                        else self._symbol_point(server, native)
                    )

                    def _bar_dict(idx: int) -> dict[str, Any]:
                        out: dict[str, Any] = {
                            "time": int(times[idx]),
                            "close_time": int(closes[idx]),
                            "open": float(arr[idx, 1]),
                            "high": float(arr[idx, 2]),
                            "low": float(arr[idx, 3]),
                            "close": float(arr[idx, 4]),
                            "volume": float(vols[idx]),
                        }
                        if arr.shape[1] > 7 and live_point is not None and live_point > 0.0:
                            out["spread"] = float(spread_points_to_price_diff(float(arr[idx, 7]), live_point))
                        return out

                    latest_open = int(times[-1])
                    if current_open is None and len(times) >= 2:
                        # Emit the immediately preceding finalized bar on initial poll so starting right
                        # on a bar rollover never drops that bar (Upstream deduplicates if already stored).
                        yield {"type": "bar", "row": _bar_dict(-2), "closed": True}
                    poll_kind, closed_idx = bar_gaps.classify_mt5_poll(current_open, times)
                    if poll_kind == "closed" and closed_idx is not None:
                        # Emit finalized previous bar with authoritative MT5 tick/real volume.
                        yield {"type": "bar", "row": _bar_dict(closed_idx), "closed": True}
                    elif poll_kind == "gap":
                        # Avoid emitting a duplicate gap+subscribed on the same poll that just reconnected
                        # (which already emitted subscribed -> catch_up).
                        if not just_reconnected:
                            yield {"type": "gap", "problem": None}
                            yield {"type": "subscribed", "mode": "live"}
                        if closed_idx is not None:
                            yield {"type": "bar", "row": _bar_dict(closed_idx), "closed": True}
                    current_open = latest_open
                    latest = _bar_dict(-1)
                    sig = (
                        latest["time"], latest["open"], latest["high"], latest["low"],
                        latest["close"], latest["volume"], latest.get("spread"),
                    )
                    if sig != last_bar_sig:
                        last_bar_sig = sig
                        yield {"type": "bar", "row": latest, "closed": False}
            await asyncio.sleep(self.poll_seconds)

    async def configure(self, source_id: str, values: dict[str, Any]) -> bool:
        normalized_path = ""
        if "terminalPath" in values:
            normalized_path = normalize_terminal_path_input(values["terminalPath"])
            if normalized_path and not _is_valid_terminal_path(normalized_path):
                raise MarketError(
                    "invalid_input",
                    t("MetaTrader 5 was not found at {path}", path=normalized_path),
                    source_id="mt5",
                )
        await super().configure(source_id, values)
        if "timezoneRule" in values:
            self._tz_failed_servers.clear()
            self._restore_cached_calendar()
            self._quote_poller.refresh_rules()
            entry = self.market.registry.entries.get("mt5") if hasattr(self.market, "registry") else None
            if entry is not None:
                entry.coverage = await self.describe("mt5")
        if "terminalPath" in values:
            self._tz_failed_servers.clear()
            self._connected_path = None
            if normalized_path:
                self.settings["terminalPath"] = normalized_path
                self._state["terminalPath"] = normalized_path
            else:
                self.settings.pop("terminalPath", None)
                self._state.pop("terminalPath", None)
            await in_worker(self._save_state)
        return self.key_configured

    async def close(self) -> None:
        self._connected_path = None
        await self._quote_poller.close()
        await self.worker.close()
        root = getattr(self.market, "root", None)
        if root is not None:
            ipc_dir = Path(root) / "tmp" / "mt5-ipc"
            if ipc_dir.is_dir():
                for stale in ipc_dir.glob("mt5_*.parquet"):
                    stale.unlink(missing_ok=True)
