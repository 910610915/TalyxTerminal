"""Pine instances in worker processes, shared by every consumer of the same computation.

Built-ins and plain user projects run in a pool of default worker processes (instances go to
the least loaded one, so windows compute side by side); a project with its own locked
dependencies gets a process of its own. Instances that read a chart's visible range run in one
more process of their environment, started when the first one comes: dragging a chart starts
them again and again, which must not hold up the other indicators. The pool starts with Chart
(``warm``). An instance is one definition with one set of params on one series window (a feed
key); a chart and an alert asking for the same one share it. The Host keeps
each instance's current output, so a consumer that attaches late starts from a replace.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from talyx_sdk.i18n import t

from ..derived import derived_of, parse_derived_suffix, suffix_label
from ..marketdata import market_timeframe
from . import history
from .process import PineProcess, WorkerGone
from .visible import VIEW

LOG = logging.getLogger(__name__)

START_SECONDS = 120.0
STEP_SECONDS = 10.0
DESCRIBE_START_SECONDS = 15.0
DESCRIBE_SECONDS = 10.0
SMOKE_SECONDS = 8.0
RETIRE_SECONDS = 60.0  # a replaced history file stays this long: children of the runs it fed may still read it
SLEEP_JUMP_SECONDS = 3.0  # monotonic gap larger than this indicates OS sleep/suspend/process freeze
MAX_BARS = 50_000
MAX_SECONDARY_BARS = 200_000
POOL = min(8, max(2, (os.cpu_count() or 2) // 2))  # default worker processes


def _norm_need(need: tuple[str, str] | tuple[str, str, str]) -> tuple[str, str] | tuple[str, str, str]:
    """Normalize secondary feed keys: 2-tuple ``(symbol, tf)`` for live global scope ``""``,
    3-tuple ``(scope, symbol, tf)`` for isolated historical/replay scopes."""
    if len(need) == 3 and not need[0]:
        return (need[1], need[2])
    return need


def _split_need(need: tuple[str, str] | tuple[str, str, str]) -> tuple[str, str, str]:
    return ("", need[0], need[1]) if len(need) == 2 else need


def pool_size(sites: tuple[str, ...]) -> int:
    return POOL if not sites else 1


def view_index(sites: tuple[str, ...]) -> int:
    """The process of the environment for instances that read the visible range: after its pool."""
    return pool_size(sites)


def series_unavailable(symbol: str, timeframe: str, reason: str) -> str:
    """Why a series a script reads cannot be had, naming the series in words ("No mark price for OKX:BTCUSDT: ..."),
    not as the script's request.security call."""
    derived = derived_of(symbol)
    if derived is None:
        try:
            timeframe = market_timeframe(timeframe)
        except ValueError:
            pass  # a timeframe Market has no name for: the script's own spelling
        return t("No {timeframe} bars for {symbol}: {reason}", timeframe=timeframe, symbol=symbol, reason=reason)
    parsed = parse_derived_suffix(derived[1])
    if parsed is not None:
        metric = f"{parsed[0]}:{parsed[1]}"
        if derived[0]:
            return t("No {kind} for {symbol}: {reason}", kind=metric, symbol=derived[0], reason=reason)
        return t("No {kind}: {reason}", kind=metric, reason=reason)
    kind = suffix_label(derived[1])
    display_sym = derived[0].split(":", 1)[-1] if ":" in derived[0] else derived[0]
    if reason and kind.lower() in reason.lower() and display_sym.lower() in reason.lower():
        return reason
    return t("No {kind} for {symbol}: {reason}", kind=kind, symbol=derived[0], reason=reason)


def worker_series_error(symbol: str, timeframe: str, reason: str, number: int) -> str:
    """A worker's reason a series could not be read (worker.MissingData), in words."""
    words = {"too_many": lambda: t("a script reads at most {limit} symbol and timeframe pairs", limit=number),
             "no_bars": lambda: t("Market sent none within {seconds} seconds", seconds=number)}[reason]()
    return series_unavailable(symbol, timeframe, words)


@dataclass(frozen=True)
class Definition:
    """Exact code to run: ``path`` (the main file), ``root`` (a user project's directory, whose
    modules each instance loads for itself), ``sites`` (the project's own dependency
    environment, empty for the default one) and ``digest`` (its content identity)."""
    digest: str
    path: Path
    root: Path | None = None
    sites: tuple[str, ...] = ()


Listener = Callable[[dict], None]


@dataclass(eq=False)
class Instance:
    id: str
    key: str
    definition: Definition
    params: dict
    listeners: list[Listener] = field(default_factory=list)
    output: dict | None = None
    error: dict | None = None
    # Pending step budgets sent and not answered yet (kept as floats for direct inspection);
    # execution time is charged only while the worker actually holds ``runner_context._lock``.
    pending: deque[float] = field(default_factory=deque)
    pending_meta: deque[list] = field(default_factory=deque)  # parallel [kind, count] per pending entry
    since: float = 0.0
    elapsed: float = 0.0
    running: bool = False
    stuck: bool = False
    needs: set = field(default_factory=set)  # (symbol, timeframe) of request.security
    worker: tuple | None = None  # the key of the worker process it runs in
    run: int = 0  # each start is a new run; messages of an earlier run are dropped
    signals: dict | None = None  # external signal snapshot for reads_signals instances
    isolated: bool = False  # standalone snapshot instance (never shared in PineEngine.instances)
    sec_crash_retries: int = 0  # silent one-time auto-retry budget for transient security child crashes

    def share_key(self) -> tuple:
        return (self.key, self.definition, json.dumps(self.params, sort_keys=True))

    def enqueue_step(self, budget: float, kind: str) -> None:
        if kind in ("forming", "signal") and self.pending_meta and self.pending_meta[-1][0] == kind:
            self.pending_meta[-1][1] += 1
            return
        if not self.pending:
            self.since = time.monotonic()
            self.elapsed = 0.0
        self.pending.append(budget)
        self.pending_meta.append([kind, 1])

    def complete_steps(self, count: int) -> None:
        remaining = max(1, count)
        while remaining > 0 and self.pending:
            if self.pending_meta:
                meta = self.pending_meta[0]
                if meta[1] > remaining:
                    meta[1] -= remaining
                    remaining = 0
                else:
                    remaining -= meta[1]
                    self.pending_meta.popleft()
                    self.pending.popleft()
            else:
                self.pending.popleft()
                remaining -= 1

    def clear_pending(self) -> None:
        self.pending.clear()
        self.pending_meta.clear()

    def apply(self, message: dict) -> dict:
        """Folds a worker message into the kept output; returns the item to hand on."""
        op = message["op"]
        if op == "error":
            self.output, self.error = None, message
            return message
        if op == "replace":
            self.output = {"meta": message["meta"], "overlay": bool(message.get("overlay", False)),
                           "behindChart": message["behindChart"],
                           "noScale": message["noScale"], "time": list(message["time"]),
                           "drawings": keyed(message["drawings"]) if "drawings" in message else None,
                           "values": {key: list(value) for key, value in message["values"].items()},
                           "colors": {key: list(value) for key, value in message["colors"].items()},
                           "barIndexOffset": 0, "forming": None}
            self.error = None
            return {**message, "barIndexOffset": 0}
        output = self.output
        if output is None:
            return message
        if "meta" in message:
            output["meta"] = message["meta"]
        if "drawings" in message:
            output["drawings"] = keyed(message["drawings"])
        if "drawingChanges" in message:
            if output["drawings"] is None:
                output["drawings"] = {}
            for family, change in message["drawingChanges"].items():
                items = output["drawings"].setdefault(family, {})
                items.update((item["id"], item) for item in change["set"])
                for key in change["drop"]:
                    items.pop(key, None)
        if op == "update":
            updated = {**message, "barIndexOffset": output["barIndexOffset"]}
            output["forming"] = updated
            return updated
        output["forming"] = None
        count = len(output["time"])
        output["time"].extend(message["time"])
        for store, part in (("values", message["values"]), ("colors", message["colors"])):
            columns = output[store]
            for key in columns.keys() - part.keys():
                columns[key].extend([None] * len(message["time"]))
            for key, value in part.items():
                columns.setdefault(key, [None] * count).extend(value)
        drop = len(output["time"]) - MAX_BARS
        if drop > 0:
            del output["time"][:drop]
            for store in ("values", "colors"):
                for col in output[store].values():
                    del col[:drop]
            output["barIndexOffset"] += drop
        return {**message, "barIndexOffset": output["barIndexOffset"]}

    def replace(self) -> dict:
        """The kept output as one replace item (for a consumer attaching late), copied: the kept
        columns grow with later appends while the item may still wait to be sent."""
        output = self.output
        item = {"op": "replace", "meta": output["meta"], "overlay": bool(output.get("overlay", False)),
                "behindChart": output["behindChart"],
                "noScale": output["noScale"], "time": list(output["time"]),
                "values": {key: list(value) for key, value in output["values"].items()},
                "colors": {key: list(value) for key, value in output["colors"].items()},
                "barIndexOffset": output.get("barIndexOffset", 0)}
        if output["drawings"] is not None:
            item["drawings"] = {family: list(items.values()) for family, items in output["drawings"].items()}
        return item


def keyed(drawings: dict) -> dict:
    """A drawing snapshot as ``{family: {id: drawing}}``, in drawing order, for the changes that follow it."""
    return {family: {item["id"]: item for item in items} for family, items in drawings.items()}


def retire(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        pass


class Worker:
    def __init__(self, engine: PineEngine, sites: tuple[str, ...], index: int, restarted: bool = False):
        self.engine, self.sites, self.index, self.restarted = engine, sites, index, restarted
        self.key = (sites, index)
        name = ("default" if not sites else uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(sites)).hex[:12]) + \
            (f"-{index}" if index else "")
        self.process = PineProcess(sites, engine.logs / f"pine-{name}.log", engine.logs.parent / "feeds" / name,
                                   engine.logs.parent / "pycache", self.received, self.exited)
        self.series: set[str] = set()
        self.secondaries: set[str] = set()  # feeds for request.security this process has
        self.instances: dict[str, Instance] = {}
        self.stuck: list[Instance] = []
        self.active: Instance | None = None
        self.last_tick: float = time.monotonic()
        self.silent_restart: bool = False
        self.inflight_describes: int = 0
        self.started = asyncio.ensure_future(self.process.start())
        self.started.add_done_callback(lambda _: engine.health_changed())
        self.watchdog = asyncio.ensure_future(self.watch())

    def _shift_sleep(self, now: float) -> bool:
        """Detect OS sleep/suspend/process freeze via monotonic clock jump and shift clocks forward."""
        delta = now - self.last_tick
        self.last_tick = now
        if delta > SLEEP_JUMP_SECONDS:
            for instance in self.instances.values():
                if instance.pending or instance.running:
                    instance.since += delta
            return True
        return False

    def _pause_active(self, now: float) -> None:
        if self.active is not None:
            inst = self.active
            if inst.running:
                inst.elapsed += max(0.0, now - inst.since)
                inst.running = False
            self.active = None

    def state(self) -> tuple[str, str | None]:
        if not self.started.done():
            return ("restarting" if self.restarted else "starting"), None
        if self.started.cancelled() or self.started.exception() is not None:
            return "down", str(None if self.started.cancelled() else self.started.exception()) or "did not start"
        return "ok", None

    def _handle_error(self, instance: Instance, message: dict) -> bool:
        """Process a worker ``op == 'error'`` message; return True when retried silently."""
        instance.clear_pending()
        instance.elapsed = 0.0
        instance.running = False
        sec_crash = bool(message.pop("securityChildCrash", False))
        deterministic = bool(message.pop("deterministicScriptError", False))
        sec_detail = str(message.pop("securityChildDetail", "") or "")
        if "series" in message:  # a series the script reads that the worker could not get: said in words
            message["message"] = worker_series_error(*message.pop("series"))
            return False
        if not sec_crash:
            return False
        err_msg = str(message.get("message") or "")
        LOG.warning(
            "Pine security child failed (%s, id=%s, deterministic=%s, retry=%d): %s%s",
            self.process.log.name,
            instance.id,
            deterministic,
            instance.sec_crash_retries,
            err_msg,
            f" [{sec_detail}]" if sec_detail else "",
        )
        if (
            not deterministic
            and instance.sec_crash_retries < 1
            and instance.listeners
            and instance.key in self.engine.feeds
        ):
            instance.sec_crash_retries += 1
            self.start(instance)
            return True
        if not deterministic:
            message["message"] = t("Calculation interrupted, please retry")
            message["line"] = None
        return False

    def received(self, message: dict) -> None:
        op = message["op"]
        if op == "idle":
            now = time.monotonic()
            self._shift_sleep(now)
            self._pause_active(now)
            return
        instance = self.instances.get(message["id"])
        if instance is None or message.pop("run") != instance.run:
            return  # stopped meanwhile, or written by a run started over since
        now = time.monotonic()
        self._shift_sleep(now)
        if op == "running":
            if self.active is not instance:
                self._pause_active(now)
                self.active = instance
                instance.running = True
                instance.since = now
            return
        if op == "need":  # PyneCore resolved a request.security context of the script
            if self.active is instance:
                self._pause_active(now)
            need = _norm_need((str(message.get("scope") or ""), message["symbol"], message["timeframe"]))
            instance.needs.add(need)
            self.engine.need(self, need, instance, calc_bars_count=message.get("calc_bars_count"))
            return
        if op == "needs_restart":
            if self.active is instance:
                self._pause_active(now)
            self.start(instance)
            return
        if self.active is instance:
            self._pause_active(now)
        initial = bool(message.pop("initial", False))
        skipped = int(message.pop("skipped", 0) or 0)
        if not initial:
            instance.complete_steps(1 + max(0, skipped))
            instance.elapsed = 0.0
            instance.since = now
        if op == "replace":
            instance.sec_crash_retries = 0
        if op == "error" and self._handle_error(instance, message):
            return
        item = instance.apply(message)
        if op == "error" and not instance.listeners:
            share = instance.share_key()
            if share in self.engine._warm_instances:
                self.engine._evict_warm_share(share)
                return
        for listener in list(instance.listeners):
            listener(item)
        if op in ("replace", "error") and self.engine.release_waiting:
            self.engine.release_secondaries()  # it has asked for every feed it reads

    def exited(self) -> None:
        self.engine.restart(self)

    async def watch(self) -> None:
        self.last_tick = time.monotonic()
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            if self._shift_sleep(now):
                continue
            stuck = [
                instance for instance in self.instances.values()
                if instance.running and instance.pending
                and instance.elapsed + max(0.0, now - instance.since) > instance.pending[0]
            ]
            if stuck:
                self.stuck = stuck
                self.process.kill()
                return

    def ensure_series(self, key: str) -> None:
        if key not in self.series:
            self.series.add(key)
            self.process.send(self.engine.series_message(key))
            feed = self.engine.feeds[key]
            forming = feed["forming"]
            if forming is not None:
                seq = feed.get("forming_seq")
                self.process.send({"op": "bar", "series": key, "bar": forming, "closed": False,
                                   **({"seq": seq} if seq is not None else {})})

    def start(self, instance: Instance) -> None:
        self.ensure_series(instance.key)
        self.instances[instance.id] = instance
        if self.active is instance:
            self.active = None
        # The earlier run's output stands for no window any more: a consumer attaching now waits for this run.
        instance.output = instance.error = None
        instance.stuck = False
        instance.run += 1
        instance.clear_pending()
        instance.enqueue_step(START_SECONDS, "start")
        instance.elapsed = 0.0
        instance.running = False
        instance.since = time.monotonic()
        definition = instance.definition
        payload = {"op": "start", "id": instance.id, "run": instance.run, "series": instance.key,
                   "path": str(definition.path), "root": str(definition.root) if definition.root else None,
                   "params": instance.params}
        if instance.signals is not None:
            payload["signals"] = instance.signals
        self.process.send(payload)

    async def close(self) -> None:
        self.watchdog.cancel()
        try:
            await self.started
        except (OSError, AssertionError, ValueError):
            return  # it never ran (no process, or it died before saying ready)
        await self.process.close()


class PineEngine:
    def __init__(self, logs: Path):
        self.logs = logs
        self.workers: dict[tuple[str, ...], Worker] = {}
        self.instances: dict[tuple, Instance] = {}
        self.abandoned: set[Instance] = set()
        self.feeds: dict[str, dict] = {}
        # request.security: Chart supplies another symbol's or timeframe's bars from a start time
        # (``supply`` / ``supply_scoped`` starts that, the returned callable ends it); bars go to the workers that asked.
        self.supply: Callable[[str, str, int | None], Callable[[], None]] | None = None
        self.supply_scoped: Callable[[str, str, str, int | None, int | None], Callable[[], None]] | None = None
        self.secondaries: dict[tuple[str, str] | tuple[str, str, str], dict] = {}
        self.supplies: dict[tuple[str, str] | tuple[str, str, str], tuple[Callable[[], None], int | None, int | None]] = {}  # (stop, start, end)
        self.history = logs / "history"  # secondary histories for the workers (history.py), beside their logs
        shutil.rmtree(self.history, ignore_errors=True)  # what an earlier run left
        # A feed nothing reads any more is let go after this long: an input change starts the
        # new instance before it asks for the feeds it shares with the old one.
        self.grace = 5.0
        self.warm_grace = 45.0
        self.warm_max = 16
        self._warm_instances: OrderedDict[tuple, tuple[Instance, asyncio.TimerHandle]] = OrderedDict()
        self.release_waiting = False  # a release waits for instances still asking for their feeds
        # Chart's health item: each listener gets ``health()`` whenever the pool's state changes.
        self.health_listeners: list[Callable[[dict], None]] = []
        self.closing = False
        self._bg_tasks: set[asyncio.Task] = set()

    # ── series ──

    def _uses_scoped_supply(self) -> bool:
        return self.supply_scoped is not None and (
            self.supply is None or getattr(self.supply, "__self__", None) is getattr(self.supply_scoped, "__self__", None)
        )

    def _effective_scope(self, feed: dict) -> str:
        scope = feed.get("scope", "")
        if scope and self.supply is not None and not self._uses_scoped_supply():
            return ""
        return scope

    def series_message(self, key: str) -> dict:
        feed = self.feeds[key]
        # Snapshot column lists so ``asyncio.to_thread(orjson.dumps, ...)`` never races with
        # concurrent ``bar()``/``bars()`` mutations on the event loop.
        return {
            "op": "series",
            "series": key,
            "syminfo": dict(feed["syminfo"]),
            "bars": {name: list(values) for name, values in feed["bars"].items()},
            "replay": feed.get("replay", False),
            "scope": self._effective_scope(feed),
        }

    def _drop_scoped_secondaries(self, scope: str) -> None:
        """Cancel and drop all worker-cached secondary feeds bound to ``scope`` before starting a new window."""
        if not scope:
            return
        targets = {need for need in self.supplies if len(need) == 3 and need[0] == scope} | {
            need for need in self.secondaries if len(need) == 3 and need[0] == scope
        }
        for worker in self.workers.values():
            for need in list(worker.secondaries):
                if len(need) == 3 and need[0] == scope:
                    targets.add(need)
        for need in targets:
            _sc, symbol, timeframe = _split_need(need)
            supplied = self.supplies.pop(need, None)
            if supplied is not None:
                supplied[0]()
            old_data = self.secondaries.pop(need, None)
            if old_data is not None:
                self.discard(old_data)
            for worker in self.workers.values():
                worker.secondaries.discard(need)
                for inst in worker.instances.values():
                    if inst.key == scope:
                        inst.needs.discard(need)
                if worker.state()[0] == "ok":
                    worker.process.send({
                        "op": "feed_drop",
                        "scope": scope,
                        "symbol": symbol,
                        "timeframe": timeframe,
                    })

    def set_series(self, key: str, syminfo: dict, bars: dict, forming: dict | None, *,
                   whole: bool = True, replay: bool = False, historical: bool = False,
                   forming_seq: int | None = None, end: int | None = None) -> None:
        """A feed's window (closed bars as columns) and its forming bar; every instance on it
        recomputes and sends a replace. ``whole`` is False for Market's newest page while it fills
        the rest: shown at once, its instances get no request.security feeds until the whole window.
        When ``historical`` or ``replay`` is True (and scoped supply is available), secondary feeds
        are strictly scoped to ``key`` so historical/replay windows never collide with live charts or alerts.
        ``end`` optionally supplies an explicit upper bound (e.g. a replay feed's full buffer end)."""
        prev = self.feeds.get(key)
        allow_scope = self._uses_scoped_supply() or self.supply is None
        scope = key if ((historical or replay) and allow_scope) else ""
        times = bars.get("time") or ()
        close_times = bars.get("closeTime") or ()
        bound_end = end if end is not None else (close_times[-1] if close_times else (times[-1] if times else None))
        bounds = (times[0], bound_end) if times else None
        prev_scope = prev.get("scope", "") if prev is not None else ""
        prev_times = (prev["bars"].get("time") or ()) if prev is not None else ()
        prev_closes = (prev["bars"].get("closeTime") or ()) if prev is not None else ()
        prev_end = prev.get("end") if prev is not None else None
        prev_bound_end = prev_end if prev_end is not None else (prev_closes[-1] if prev_closes else (prev_times[-1] if prev_times else None))
        prev_bounds = (prev_times[0], prev_bound_end) if prev_times else None
        if (scope != "" and bounds != prev_bounds) or (prev_scope != "" and prev_scope != scope):
            self._drop_scoped_secondaries(prev_scope or scope)
        self.feeds[key] = {"syminfo": syminfo, "bars": {name: list(values) for name, values in bars.items()},
                           "forming": forming, "forming_seq": forming_seq if forming is not None else None,
                           "whole": whole, "replay": replay, "historical": historical, "scope": scope, "end": end}
        for worker in self.workers.values():
            if key in worker.series and worker.state()[0] == "ok":
                worker.process.send(self.series_message(key))
                if forming is not None:
                    worker.process.send({"op": "bar", "series": key, "bar": forming, "closed": False,
                                         **({"seq": forming_seq} if forming_seq is not None else {})})
                for instance in [item for item in worker.instances.values() if item.key == key]:
                    instance.sec_crash_retries = 0
                    worker.start(instance)
        for instance in [item for item in list(self.abandoned) if item.key == key and item.listeners]:
            self._schedule_revive(instance)

    def bar(self, key: str, bar: dict, closed: bool, *, seq: int | None = None) -> None:
        """``bar``: {time, open, high, low, close, volume}."""
        feed = self.feeds[key]
        if closed:
            for name in feed["bars"]:
                feed["bars"][name].append(bar[name])
            drop = len(feed["bars"]["time"]) - MAX_BARS
            if drop > 0:
                for col in feed["bars"].values():
                    del col[:drop]
            feed["forming"] = None
            feed["forming_seq"] = None
        else:
            feed["forming"] = bar
            feed["forming_seq"] = seq
        payload = {"op": "bar", "series": key, "bar": bar, "closed": closed,
                   **({"seq": seq} if seq is not None and not closed else {})}
        kind = "closed" if closed else "forming"
        for worker in self.workers.values():
            if key in worker.series and worker.state()[0] == "ok":
                worker.process.send(payload)
                for instance in worker.instances.values():
                    if instance.key == key and instance.error is None:
                        instance.enqueue_step(STEP_SECONDS, kind)

    def bars(self, key: str, rows: list[dict]) -> None:
        """Append a catch-up batch of closed bars in one worker round-trip with a proportional budget."""
        if not rows:
            return
        if len(rows) == 1:
            self.bar(key, rows[0], True)
            return
        feed = self.feeds[key]
        for name in feed["bars"]:
            feed["bars"][name].extend(row[name] for row in rows)
        drop = len(feed["bars"]["time"]) - MAX_BARS
        if drop > 0:
            for col in feed["bars"].values():
                del col[:drop]
        feed["forming"] = None
        feed["forming_seq"] = None
        budget = min(START_SECONDS, STEP_SECONDS + len(rows) * 0.25)
        payload = {"op": "bars", "series": key, "bars": rows}
        for worker in self.workers.values():
            if key in worker.series and worker.state()[0] == "ok":
                worker.process.send(payload)
                for instance in worker.instances.values():
                    if instance.key == key and instance.error is None:
                        instance.enqueue_step(budget, "closed")

    # ── other symbols and timeframes (request.security) ──

    def _start_supply(self, scope: str, symbol: str, timeframe: str, start: int | None, end: int | None) -> Callable[[], None]:
        if self._uses_scoped_supply():
            return self.supply_scoped(scope, symbol, timeframe, start, end)
        return self.supply(symbol, timeframe, start)

    def need(self, worker: Worker, need: tuple[str, str] | tuple[str, str, str], instance: Instance, *,
             calc_bars_count: int | None = None) -> None:
        """A feed an instance reads, from the start of its chart's window (or bounded by the script's
        ``calc_bars_count``). Historical and replay series carry a non-empty ``scope`` and an explicit
        ``end`` timestamp so their secondary feeds are strictly isolated from shared live feeds."""
        scope, symbol, timeframe = _split_need(need)
        need = _norm_need(need)
        feed = self.feeds[instance.key]
        times = feed["bars"]["time"]
        close_times = feed["bars"].get("closeTime") or []
        is_bounded = bool(feed.get("historical") or feed.get("replay"))
        default_end = (close_times[-1] if close_times else times[-1]) if times else None
        end = (feed["end"] if feed.get("end") is not None else default_end) if is_bounded else None
        if feed["whole"] and times:
            if isinstance(calc_bars_count, int) and calc_bars_count > 0:
                start = times[max(0, len(times) - calc_bars_count)]
            else:
                start = times[0]
        else:
            start = None
        supplied = self.supplies.get(need)
        should_replace = (
            supplied is None
            or (scope != "" and supplied[2] != end)
            or (start is not None and (supplied[1] is None or start < supplied[1]))
        )
        if should_replace:
            if supplied is not None:
                supplied[0]()
                # Withdraw stale READY in workers before the expanded history arrives so waiting instances
                # never read the narrower file while the replacement is being fetched.
                old_data = self.secondaries.get(need)
                if old_data is not None:
                    old_data["file"] = None
                for target_worker in self.workers.values():
                    if need in target_worker.secondaries and target_worker.state()[0] == "ok":
                        target_worker.process.send({"op": "feed_drop", "scope": scope, "symbol": symbol, "timeframe": timeframe})
            self.supplies[need] = (self._start_supply(scope, symbol, timeframe, start, end), start, end)
            return
        data = self.secondaries.get(need)
        if data is not None and data["file"] is not None and need not in worker.secondaries:
            worker.secondaries.add(need)
            worker.process.send(self.secondary_message(need))

    def secondary_message(self, need: tuple[str, str] | tuple[str, str, str]) -> dict:
        """The history file (with its exact on-disk row count ``file_count``) and the bars after it."""
        need = _norm_need(need)
        scope, symbol, timeframe = _split_need(need)
        data = self.secondaries[need]
        columns, count, file_count = data["columns"], data["count"], data["file_count"]
        tail = [{name: columns[name][index] for name in history.FIELDS} for index in range(count, len(columns["time"]))]
        return {"op": "feed", "scope": scope, "symbol": symbol, "timeframe": timeframe, "kind": "replace",
                "file": str(data["file"]), "count": file_count, "tail": tail, "forming": data["forming"]}

    def set_secondary(self, need: tuple[str, str] | tuple[str, str, str], columns: dict, forming: dict | None) -> None:
        """The whole history of a feed a script reads with request.security (closed bars as columns:
        time, closeTime, open, high, low, close, volume), handed to the workers as a file
        (``history.py``). When it replaces one a worker had, the instances reading it start again,
        with a start's time to recompute."""
        need = _norm_need(need)
        drop = len(columns["time"]) - MAX_SECONDARY_BARS
        if drop > 0:
            columns = {name: list(columns[name][drop:]) for name in history.FIELDS}
        old = self.secondaries.get(need)
        data = self.secondaries[need] = {
            "columns": columns, "forming": forming, "file": None, "file_count": 0,
            "count": 0, "generation": 1, "pending_restart": True,
        }
        data["writing"] = asyncio.ensure_future(self.publish(need, data, 1))
        if old is not None:
            self.discard(old)

    async def publish(self, need: tuple[str, str] | tuple[str, str, str], data: dict, generation: int | None = None) -> None:
        count = len(data["columns"]["time"])
        path = self.history / f"{uuid.uuid4().hex}.bin"
        try:
            await history.write(path, data["columns"], count)
        except asyncio.CancelledError:
            path.unlink(missing_ok=True)
            raise
        except OSError as error:  # the disk: the scripts reading the feed say why
            path.unlink(missing_ok=True)
            if generation is None or (self.secondaries.get(need) is data and data["generation"] == generation):
                _scope, symbol, timeframe = _split_need(need)
                self.secondary_failed(need, series_unavailable(symbol, timeframe, t("Chart could not write them to disk for the script ({error})",
                                                                                    error=error.strerror or str(error))))
            return
        if self.secondaries.get(need) is not data or (generation is not None and data["generation"] != generation):
            path.unlink(missing_ok=True)
            return
        old_file = data["file"]
        data["file"], data["file_count"], data["count"] = path, count, count
        restart = data["pending_restart"]
        data["pending_restart"] = False
        if old_file is not None:
            asyncio.get_running_loop().call_later(RETIRE_SECONDS, retire, old_file)
        for worker in self.workers.values():
            if worker.state()[0] != "ok":
                continue
            changed = need in worker.secondaries
            affected = [item for item in worker.instances.values() if need in item.needs]
            if not changed and not affected:
                continue
            # Live secondary rebuilds (scope == "") must not restart already-running replay instances,
            # while a replay's own scoped secondary (scope != "") must restart its instances cleanly.
            need_scope, _sym, _tf = _split_need(need)
            restart_targets = [
                item for item in affected
                if need_scope != "" or not self.feeds.get(item.key, {}).get("replay", False)
            ]
            if changed and restart:
                # Stop existing live instances BEFORE replacing the .jsonl file so running security children
                # signal stop_event and exit instead of hitting AcceptedObservationStream mismatch errors.
                for instance in restart_targets:
                    if worker.active is instance:
                        worker.active = None
                    worker.process.send({"op": "stop", "id": instance.id})
            worker.secondaries.add(need)
            worker.process.send(self.secondary_message(need))
            if changed and restart:
                for instance in restart_targets:
                    worker.start(instance)

    def discard(self, data: dict) -> None:
        """A history no worker is given any more: its writing stops, its file goes a little later
        (one still open in a stopping child on Windows goes with the next start's cleanup)."""
        data["writing"].cancel()
        if data["file"] is not None:
            asyncio.get_running_loop().call_later(RETIRE_SECONDS, retire, data["file"])

    def secondary_bar(self, need: tuple[str, str] | tuple[str, str, str], bar: dict, closed: bool) -> None:
        need = _norm_need(need)
        data = self.secondaries.get(need)
        if data is None:
            return  # let go or failed: its link goes when the supply's task ends
        if closed:
            for name in history.FIELDS:
                data["columns"][name].append(bar[name])
            drop = len(data["columns"]["time"]) - MAX_SECONDARY_BARS
            if drop > 0:
                for name in history.FIELDS:
                    del data["columns"][name][:drop]
                data["count"] = max(0, data["count"] - drop)
                data["generation"] += 1
                data["pending_restart"] = True
                writing = data.get("writing")
                if writing is not None and not writing.done():
                    writing.cancel()
                data["writing"] = asyncio.ensure_future(self.publish(need, data, data["generation"]))
            data["forming"] = None
        else:
            data["forming"] = bar
        if data["file"] is None:
            return  # the history being written takes it along
        scope, symbol, timeframe = _split_need(need)
        for worker in self.workers.values():
            if need in worker.secondaries and worker.state()[0] == "ok":
                worker.process.send({"op": "feed", "scope": scope, "symbol": symbol, "timeframe": timeframe,
                                     "kind": "bar", "bar": bar, "closed": closed})

    def secondary_failed(self, need: tuple[str, str] | tuple[str, str, str], message: str) -> None:
        """A feed a script reads cannot be had: the instances waiting for it or reading it fail
        with why (the worker says so for each); asking again supplies it afresh."""
        need = _norm_need(need)
        scope, symbol, timeframe = _split_need(need)
        supplied = self.supplies.pop(need, None)
        if supplied is not None:
            supplied[0]()
        data = self.secondaries.pop(need, None)
        if data is not None:
            self.discard(data)
        for worker in self.workers.values():
            worker.secondaries.discard(need)
            if worker.state()[0] == "ok":
                worker.process.send({"op": "feed_failed", "scope": scope, "symbol": symbol,
                                     "timeframe": timeframe, "message": message})

    def release_secondaries(self) -> None:
        """Lets go of the feeds no instance reads, once no instance is still starting (it may yet
        ask for one: PyneCore resolves its contexts while it computes the window)."""
        running = [item for worker in self.workers.values() for item in worker.instances.values()]
        self.release_waiting = any(item.output is None and item.error is None for item in running)
        if self.release_waiting:
            return
        wanted = {need for item in running for need in item.needs}
        for need in [need for need in self.supplies if need not in wanted]:
            scope, symbol, timeframe = _split_need(need)
            self.supplies.pop(need)[0]()
            data = self.secondaries.pop(need, None)
            if data is not None:
                self.discard(data)
            for worker in self.workers.values():
                if need in worker.secondaries:  # a run that asks for it again waits for a new history
                    worker.secondaries.discard(need)
                    if worker.state()[0] == "ok":
                        worker.process.send({"op": "feed_drop", "scope": scope, "symbol": symbol, "timeframe": timeframe})

    def drop_series(self, key: str) -> None:
        self.evict_warm_for_series(key)
        del self.feeds[key]
        for worker in self.workers.values():
            if key in worker.series:
                worker.series.discard(key)
                if worker.state()[0] == "ok":
                    worker.process.send({"op": "drop", "series": key})
                for instance_id in [item.id for item in worker.instances.values() if item.key == key]:
                    del worker.instances[instance_id]
        for share in [share for share, instance in self.instances.items() if instance.key == key]:
            del self.instances[share]
        for instance in [item for item in list(self.abandoned) if item.key == key]:
            self.abandoned.discard(instance)
        self.release_secondaries()

    # ── instances ──

    def worker(self, sites: tuple[str, ...], index: int = 0, restarted: bool = False) -> Worker:
        if (sites, index) not in self.workers:
            self.workers[(sites, index)] = Worker(self, sites, index, restarted)
            self.health_changed()
        return self.workers[(sites, index)]

    def place(self, sites: tuple[str, ...], params: dict) -> Worker:
        """The environment's least busy process (preferring fewer actively warming/computing
        instances, then fewer live-listener instances, then total instances), or its visible-range process."""
        if VIEW in params:
            return self.worker(sites, view_index(sites))
        return min(
            (self.worker(sites, index) for index in range(pool_size(sites))),
            key=lambda worker: (
                sum(1 for inst in worker.instances.values() if inst.pending or inst.running),
                sum(1 for inst in worker.instances.values() if inst.listeners),
                len(worker.instances),
            ),
        )

    async def warm(self) -> None:
        """The default pool's processes, started side by side before anything is asked."""
        await asyncio.gather(*(self.worker((), index).started for index in range(pool_size(()))))

    async def attach(self, key: str, definition: Definition, params: dict, listener: Listener, *,
                     signals: dict | None = None, isolated: bool = False) -> Instance:
        """Starts (or joins) the instance; the listener receives its items from now on, beginning
        with a replace (or an error). When ``isolated=True``, starts a private one-off instance
        without registering in ``self.instances`` so active chart instances are never disturbed."""
        share = (key, definition, json.dumps(params, sort_keys=True))
        if not isolated:
            warm = self._warm_instances.pop(share, None)
            if warm is not None:
                warm[1].cancel()
        instance = None if isolated else self.instances.get(share)
        if instance is None:
            instance = Instance(uuid.uuid4().hex, key, definition, params, signals=signals, isolated=isolated)
            if not isolated:
                self.instances[share] = instance
            worker = self.place(definition.sites, params)
            instance.worker = worker.key
            worker.instances[instance.id] = instance  # counts for the next placement at once
            try:
                await worker.started
            except BaseException:
                worker.instances.pop(instance.id, None)
                if not isolated and self.instances.get(share) is instance:
                    del self.instances[share]
                raise
            worker.start(instance)
        elif signals is not None and instance.signals != signals and instance.error is None:
            instance.listeners.append(listener)
            self.update_signals(instance, signals, event_time=None)
            return instance
        elif instance.output is not None:
            listener(instance.replace())
            forming = instance.output.get("forming")
            if forming is not None:
                listener(dict(forming))
        elif instance.error is not None:
            listener(instance.error)
        instance.listeners.append(listener)
        return instance

    def update_signals(
        self,
        instance: Instance,
        signals_data: dict,
        *,
        event_time: int | None = None,
        delta: dict | None = None,
    ) -> None:
        """Deliver updated external signals to ONLY this indicator instance (never to shared Series)."""
        if (
            instance.signals == signals_data
            and instance.error is None
            and (instance.output is not None or instance.pending)
        ):
            return
        instance.signals = signals_data
        if instance.key not in self.feeds:
            return
        worker = self.workers.get(instance.worker) if instance.worker is not None else None
        if worker is None or worker.instances.get(instance.id) is not instance or worker.state()[0] != "ok":
            return
        if instance.error is not None:
            return
        feed = self.feeds[instance.key]
        forming = feed.get("forming")
        can_forming = (
            instance.output is not None
            and forming is not None
            and event_time is not None
            and event_time >= forming["time"]
        )
        if not can_forming:
            worker.start(instance)
            return
        instance.enqueue_step(STEP_SECONDS, "signal")
        payload = {
            "op": "signal_update",
            "id": instance.id,
            "signals": delta if delta is not None else signals_data,
            "eventTime": event_time,
        }
        if delta is not None:
            payload["delta"] = True
        worker.process.send(payload)

    def stage_signals(
        self,
        instance: Instance,
        delta_signals: dict,
        full_signals: dict | None = None,
    ) -> None:
        """Stage incremental signals into a live worker instance before upcoming replay bar(s)
        so stepping executes incrementally without restarting the instance."""
        if full_signals is not None:
            instance.signals = full_signals
        if instance.key not in self.feeds or instance.error is not None:
            return
        worker = self.workers.get(instance.worker) if instance.worker is not None else None
        if worker is None or worker.instances.get(instance.id) is not instance or worker.state()[0] != "ok":
            return
        worker.process.send({
            "op": "signal_update",
            "id": instance.id,
            "signals": delta_signals,
            "delta": True,
            "stage": True,
        })

    def _stop_instance_now(self, instance: Instance) -> None:
        self.abandoned.discard(instance)
        share = instance.share_key()
        warm = self._warm_instances.pop(share, None)
        if warm is not None:
            warm[1].cancel()
        if self.instances.get(share) is instance:
            del self.instances[share]
        worker = self.workers.get(instance.worker)  # a stopped instance's worker may be gone
        if worker is not None:
            if worker.active is instance:
                worker.active = None
            if worker.instances.pop(instance.id, None) is not None and worker.state()[0] == "ok":
                worker.process.send({"op": "stop", "id": instance.id})
        if not self.closing:
            try:
                asyncio.get_running_loop().call_later(self.grace, self.release_secondaries)
            except RuntimeError:
                pass

    def _evict_warm_share(self, share: tuple) -> None:
        entry = self._warm_instances.pop(share, None)
        if entry is None:
            return
        instance, handle = entry
        handle.cancel()
        if instance.listeners:
            return
        self._stop_instance_now(instance)

    def evict_warm_for_series(self, key: str) -> None:
        """Immediately stop all warm-cached zero-listener instances on series ``key``."""
        targets = [share for share, (inst, _h) in list(self._warm_instances.items()) if inst.key == key]
        for share in targets:
            self._evict_warm_share(share)

    def evict_warm_matching(self, predicate: Callable[[Instance], bool]) -> None:
        """Immediately stop warm-cached zero-listener instances matching ``predicate``."""
        targets = [share for share, (inst, _h) in list(self._warm_instances.items()) if predicate(inst)]
        for share in targets:
            self._evict_warm_share(share)

    def flush_warm(self) -> None:
        """Immediately stop every warm-cached zero-listener instance."""
        for share in list(self._warm_instances):
            self._evict_warm_share(share)

    def _is_warm_eligible(self, instance: Instance) -> bool:
        feed = self.feeds.get(instance.key)
        return (
            not self.closing
            and not instance.isolated
            and self.warm_grace > 0
            and self.warm_max > 0
            and instance.error is None
            and not instance.stuck
            and feed is not None
            and not feed.get("replay", False)
            and not feed.get("historical", False)
            and VIEW not in instance.params
            and instance.signals is None
            and "@" not in instance.key
        )

    def detach(self, instance: Instance, listener: Listener, *, keep_warm: bool = False) -> None:
        instance.listeners.remove(listener)
        if instance.listeners:
            return
        if keep_warm and self._is_warm_eligible(instance):
            share = instance.share_key()
            prev = self._warm_instances.pop(share, None)
            if prev is not None:
                prev[1].cancel()
            handle = asyncio.get_running_loop().call_later(self.warm_grace, self._evict_warm_share, share)
            self._warm_instances[share] = (instance, handle)
            while len(self._warm_instances) > self.warm_max:
                old_share, (old_inst, old_handle) = self._warm_instances.popitem(last=False)
                old_handle.cancel()
                if not old_inst.listeners:
                    self._stop_instance_now(old_inst)
            return
        self._stop_instance_now(instance)

    def _schedule_revive(self, instance: Instance) -> None:
        """Re-place and start an abandoned/stuck instance on a live worker."""
        self.abandoned.discard(instance)
        if not instance.listeners or instance.key not in self.feeds:
            return
        instance.stuck = False
        instance.sec_crash_retries = 0
        instance.output = instance.error = None
        worker = self.place(instance.definition.sites, instance.params)
        instance.worker = worker.key
        worker.instances[instance.id] = instance
        if not instance.isolated:
            self.instances.setdefault(instance.share_key(), instance)
        if worker.state()[0] == "ok":
            worker.start(instance)
            return

        async def run():
            try:
                await worker.started
            except BaseException as error:
                failed = {"op": "error", "code": "worker_down",
                          "message": str(error) or t("The indicator process could not start"), "line": None}
                instance.error = failed
                for listener in list(instance.listeners):
                    listener(failed)
                return
            if instance.listeners and instance.key in self.feeds and worker.instances.get(instance.id) is instance:
                worker.start(instance)

        task = asyncio.ensure_future(run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def retry_instance(self, instance: Instance) -> None:
        """Explicitly restart a single indicator instance (clearing stuck/error state and recomputing)."""
        if not instance.listeners or instance.key not in self.feeds:
            return
        self.abandoned.discard(instance)
        instance.stuck = False
        instance.sec_crash_retries = 0
        worker = self.workers.get(instance.worker) if instance.worker is not None else None
        if worker is None or instance.id not in worker.instances or worker.state()[0] == "down":
            worker = self.place(instance.definition.sites, instance.params)
            instance.worker = worker.key
            worker.instances[instance.id] = instance
        if not instance.isolated:
            self.instances.setdefault(instance.share_key(), instance)
        await worker.started
        if instance.listeners and instance.key in self.feeds:
            worker.start(instance)

    def _pick_describe_worker(self, sites: tuple[str, ...]) -> Worker:
        def _rank(worker: Worker) -> tuple[int, int, int]:
            st = worker.state()[0]
            tier = 0 if st == "ok" else 1 if st in ("starting", "restarting") else 2
            return (tier, worker.inflight_describes, len(worker.instances))

        return min((self.worker(sites, index) for index in range(pool_size(sites))), key=_rank)

    async def describe(self, definition: Definition) -> dict:
        last_error: str | None = None
        for attempt in range(2):
            worker = self._pick_describe_worker(definition.sites)
            worker.inflight_describes += 1
            try:
                await asyncio.wait_for(asyncio.shield(worker.started), DESCRIBE_START_SECONDS)
                return await asyncio.wait_for(
                    worker.process.describe(definition.path, definition.root),
                    DESCRIBE_SECONDS,
                )
            except TimeoutError:
                if worker.state()[0] == "ok":
                    worker.silent_restart = True
                    worker.process.kill()
                return {"error": t("The indicator took too long to load"), "line": None, "transient": True}
            except WorkerGone as error:
                last_error = str(error) or t("The indicator process stopped while loading")
                if attempt == 0:
                    continue
                return {"error": last_error, "line": None, "transient": True}
            except (OSError, AssertionError, ValueError) as error:
                return {
                    "error": str(error) or t("The indicator process stopped while loading"),
                    "line": None,
                    "transient": True,
                }
            finally:
                worker.inflight_describes = max(0, worker.inflight_describes - 1)
        return {"error": last_error or t("The indicator process stopped while loading"), "line": None, "transient": True}

    async def smoke(self, definition: Definition, timeout: float = SMOKE_SECONDS) -> dict:
        worker = self._pick_describe_worker(definition.sites)
        worker.inflight_describes += 1
        try:
            await asyncio.wait_for(asyncio.shield(worker.started), DESCRIBE_START_SECONDS)
            return await asyncio.wait_for(worker.process.smoke(definition.path, definition.root), timeout)
        except TimeoutError:
            if worker.state()[0] == "ok":
                worker.silent_restart = True
                worker.process.kill()
            return {"error": t("Smoke run timed out after {seconds} seconds", seconds=f"{timeout:.0f}"), "line": None, "timeout": True}
        except (WorkerGone, OSError, AssertionError, ValueError) as error:
            return {"error": str(error) or t("The indicator process stopped during smoke run"), "line": None}
        finally:
            worker.inflight_describes = max(0, worker.inflight_describes - 1)

    # ── health ──

    def health(self) -> dict:
        """The default pool's state for Chart's health item: ``ok`` (every process up),
        ``starting``, ``restarting`` (a process stopped; its instances are starting again in a
        new one) or ``down`` (a process could not start; ``reason`` says why). ``processes``: each
        process's state and how many instances it runs; the visible-range process once it started."""
        processes = []
        for index in self.default_indexes():
            worker = self.workers.get(((), index))
            state, reason = worker.state() if worker is not None else ("down", "not running")
            processes.append({"state": state, "reason": reason,
                              "instances": len(worker.instances) if worker is not None else 0})
        for state in ("down", "restarting", "starting"):
            worst = [item for item in processes if item["state"] == state]
            if worst:
                return {"state": state, "reason": worst[0]["reason"], "processes": processes}
        return {"state": "ok", "reason": None, "processes": processes}

    def health_changed(self) -> None:
        if self.closing:
            return
        health = self.health()
        for listener in list(self.health_listeners):
            listener(health)

    def default_indexes(self) -> list[int]:
        """The default environment's processes: its pool, and its visible-range process once started."""
        return [*range(pool_size(())), *([view_index(())] if ((), view_index(())) in self.workers else [])]

    def restart_pool(self) -> None:
        """Every default process anew (the health item's restart): a running one is killed (its
        instances say so and start again, as after a crash); one that could not start is
        started again. Previously stuck default-pool instances are revived too."""
        revive = [inst for inst in list(self.abandoned)
                  if not inst.definition.sites and inst.listeners and inst.key in self.feeds]
        deferred: list[Instance] = []
        for inst in revive:
            self.abandoned.discard(inst)
            target = self.place(inst.definition.sites, inst.params)
            if target.started.done() and target.state()[0] == "ok":
                inst.stuck = False
                inst.worker = target.key
                target.instances[inst.id] = inst
                self.instances.setdefault(inst.share_key(), inst)
            else:
                deferred.append(inst)
        for index in self.default_indexes():
            worker = self.workers.get(((), index))
            if worker is None:
                self.worker((), index, restarted=True)
            elif worker.started.done() and worker.state()[0] == "ok":
                worker.process.kill()  # restart() follows when it has exited
            elif worker.started.done():  # down: nothing runs in it
                del self.workers[worker.key]
                worker.watchdog.cancel()
                self.worker((), index, restarted=True)
        for inst in deferred:
            self._schedule_revive(inst)

    def restart(self, worker: Worker) -> None:
        """The process died or was killed: its instances say so, then start again in a new one.
        When killed solely because a single script timed out, innocent sibling instances recover
        silently in the replacement worker without surfacing spurious errors."""
        del self.workers[worker.key]
        worker.watchdog.cancel()
        worker.active = None
        silent = bool(worker.stuck) or worker.silent_restart
        instances = []
        for instance in worker.instances.values():
            if instance in worker.stuck:
                continue
            if not instance.listeners:
                share = instance.share_key()
                warm = self._warm_instances.pop(share, None)
                if warm is not None:
                    warm[1].cancel()
                if self.instances.get(share) is instance:
                    del self.instances[share]
                continue
            instances.append(instance)
        for instance in worker.stuck:
            instance.clear_pending()
            instance.elapsed = 0.0
            instance.running = False
            instance.stuck = True
            instance.worker = None
            share = instance.share_key()
            if self.instances.get(share) is instance:
                del self.instances[share]
            if instance.listeners:
                self.abandoned.add(instance)
            item = instance.apply({"op": "error", "code": "script_error", "line": None,
                                   "message": t("The script did not finish a bar in time and was stopped.")})
            for listener in list(instance.listeners):
                listener(item)
        for instance in instances:
            instance.clear_pending()
            instance.elapsed = 0.0
            instance.running = False
            instance.sec_crash_retries = 0
            if not silent:
                instance.output = None
                notice = {"op": "error", "code": "worker_restarted",
                          "message": t("The indicator process stopped; it is starting again."), "line": None}
                instance.error = notice
                for listener in list(instance.listeners):
                    listener(notice)
        if not instances and (worker.sites or worker.index == view_index(worker.sites)):
            return  # a project's or the visible-range process starts again when something asks for it
        replacement = self.worker(worker.sites, worker.index, restarted=True)  # the pool stays whole

        async def again():
            try:
                await replacement.started
            except BaseException as error:
                failed = {"op": "error", "code": "worker_down",
                          "message": str(error) or t("The indicator process could not start"), "line": None}
                for instance in instances:
                    instance.error = failed
                    for listener in list(instance.listeners):
                        listener(failed)
                return
            for instance in instances:
                if instance.listeners and instance.key in self.feeds:
                    instance.worker = replacement.key
                    replacement.start(instance)
        task = asyncio.ensure_future(again())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def close(self) -> None:
        self.closing = True
        for _share, (_inst, handle) in list(self._warm_instances.items()):
            handle.cancel()
        self._warm_instances.clear()
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()
        for data in self.secondaries.values():
            data["writing"].cancel()
        for worker in list(self.workers.values()):
            await worker.close()
        self.workers.clear()
        shutil.rmtree(self.history, ignore_errors=True)
