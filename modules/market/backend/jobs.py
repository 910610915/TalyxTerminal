"""Fetch jobs: resumable downloads into local storage.

One job is one ``fetch`` call's targets × kinds over a range. Items (one instrument
and one kind) run at most eight at a time; each fills only what is missing, so a
resumed job requests only what is left. Rate limits wait for the source's cooldown
and continue; a lost network waits for it to come back. A job belongs to the
workspace that started it. Closing the workspace interrupts its active downloads;
opening it resumes its interrupted downloads. A caller can list jobs and cancel or
resume one by ID in that workspace.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import shutil
import threading
import time
import uuid
import weakref
from contextlib import suppress
from typing import Any

import numpy as np
import orjson
from talyx_sdk.atomic import write_atomic
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe
from vocabulary.instruments import (
    MarketInstrument,
    derived_value_series,
    market_data_series,
    ohlcv_series,
)

from . import derived
from .common import DAY_NS, MarketError, now_ns, ns_of_date, problem_of
from .data import (
    SERIES_CAPABILITIES,
    _default_timeframe,
    build_payment_required_remedy,
    build_resume_paid_remedy,
)
from .display import place_name
from .routing import JOBS, PRIORITY, BillingPolicy, in_worker

log = logging.getLogger(__name__)

CONCURRENCY = 8
ROW_BYTES = 32          # calibrated stored bytes per bar row (zstd Parquet)
TICK_ROW_BYTES = 24     # calibrated stored bytes per trade/quote tick row (zstd Parquet)
BOOK_FRAME_BYTES = 1500  # calibrated stored bytes per 1m order-book depth snapshot
FILE_OVERHEAD_BYTES = 2300  # Parquet footer + metadata per part file
RESEARCH_ITEM_BYTES = 4096  # typical stored JSON document per instrument for research kinds
MIN_RATE_SAMPLE_ROWS = 200  # ignore tiny incremental fills that pollute throughput estimates
MIN_RATE_FLOOR_RATIO = 0.25  # never let cached rows/s drop below 25% of source default
BASE_REQUEST_LATENCY_SEC = 0.25  # baseline round-trip latency per source request
MAX_FAILURES_LISTED = 20
NETWORK_RETRY_SECONDS = 15.0
SAVE_SECONDS = 1.0
LARGE_JOB_SAVE_SECONDS = 5.0
LARGE_JOB_ITEMS = 200
DEFAULT_SOURCE_ROWS_PER_SEC = 10_000.0


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def instant(value, *, end: bool = False) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and "-" in value:
        return ns_of_date(value) + (DAY_NS if end else 0)
    return int(value)


def _trading_days(calendar: str, start: int, end: int) -> list[tuple[int, int]]:
    """[local midnight, next local midnight) of each trading day whose midnight is in [start, end)."""
    from . import calendars
    days = calendars._schedule(calendar)[0]
    opens = calendars.local_midnight(calendar, days)
    picked = (opens >= start) & (opens < end)
    return [(int(value), int(value) + DAY_NS) for value in np.asarray(opens)[picked]]


def item_id(target: str, kind: str) -> str:
    return hashlib.sha256(f"{target}\0{kind}".encode()).hexdigest()[:16]


class Job:
    """A job's persisted record plus its running state; ``done`` is set while it is not running."""

    def __init__(self, record: dict):
        self.record = record
        self.task: asyncio.Task | None = None
        self.listeners: list = []
        self._pending_indices: list[dict[str, Any]] = []
        self._estimated_items: int | None = None
        self.waiters: int = 0
        self.done = asyncio.Event()
        self.done.set()
        self.saved_at = 0.0
        self.activity = {}
        self.activity_at = 0.0
        self._save_lock: asyncio.Lock | None = None
        self._save_task: asyncio.Task | None = None
        self._disk_lock = threading.Lock()
        self._gen_lock = threading.Lock()
        self._save_gen = 0
        self._written_gen = 0

    @property
    def id(self) -> str:
        return self.record["jobId"]

    def save_lock(self) -> asyncio.Lock:
        if self._save_lock is None:
            self._save_lock = asyncio.Lock()
        return self._save_lock


def _compact_record_for_disk(record: dict) -> dict:
    """Deduplicate repeated instrument dicts and huge target arrays before serializing a job to disk."""
    items = record.get("items") or []
    if len(items) < 20 and len((record.get("request") or {}).get("targets") or ()) < 50:
        return {k: v for k, v in record.items()}
    instruments_by_id: dict[str, dict] = {}
    compact_items = []
    for item in items:
        inst = item.get("instrument")
        iid = inst.get("instrumentId") if isinstance(inst, dict) else item.get("instrumentId")
        if isinstance(inst, dict) and iid:
            instruments_by_id.setdefault(iid, inst)
            compact_items.append({**{k: v for k, v in item.items() if k != "instrument"}, "instrumentId": iid})
        else:
            compact_items.append(dict(item))
    req = record.get("request") or {}
    targets = req.get("targets") or []
    if len(targets) >= 50:
        req = _request_summary(req)
    out = {k: v for k, v in record.items() if k not in ("items", "request")}
    out["request"] = req
    out["items"] = compact_items
    out["instrumentsById"] = instruments_by_id
    return out


def _hydrate_record_from_disk(record: dict, identity) -> dict:
    """Restore compact persisted items back to in-memory shape with ``item['instrument']``."""
    by_id = record.pop("instrumentsById", None) or {}
    if by_id or any("instrument" not in i and "instrumentId" in i for i in record.get("items") or ()):
        for item in record.get("items") or ():
            if "instrument" not in item:
                iid = item.pop("instrumentId", None)
                inst = by_id.get(iid) if iid else None
                if inst is None and iid and identity is not None:
                    inst = identity.record(iid)
                if inst is not None:
                    item["instrument"] = inst
    return record


class Jobs:
    def __init__(self, market):
        self.market = market
        self.root = market.root / "jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        self._planning = weakref.WeakValueDictionary()
        from .store import DocumentStore
        self._rates = DocumentStore(market.root, "source-rates")
        # A started job's task is registered as its workspace's background work (entry.py).
        self.on_started = lambda job: None
        self.open_workspaces: set[str] | None = None   # None: the host does not report workspaces (tests)
        for path in self.root.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                record = _hydrate_record_from_disk(record, market.identity)
            except (OSError, ValueError):
                continue
            if record["state"] in ("running", "waiting", "queued"):
                record["state"] = "interrupted"
                record["interruption"] = "host_stopped"
            if record["state"] == "interrupted":
                record["key"] = self.key(record["request"])
            self.jobs[record["jobId"]] = Job(record)

    # ── persistence ─────────────────────────────────────────────────────────

    def save_progress(self, job: Job) -> None:
        """Throttle progress persistence and write off the event loop so huge jobs never block cancellation."""
        moment = time.monotonic()
        interval = LARGE_JOB_SAVE_SECONDS if len(job.record["items"]) > LARGE_JOB_ITEMS else SAVE_SECONDS
        if moment - job.saved_at < interval:
            return
        if job._save_task is not None and not job._save_task.done():
            return
        job.saved_at = moment
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.save(job)
            return
        job._save_task = self.market.track_task(asyncio.create_task(self.save_async(job)))

    def save(self, job: Job) -> None:
        path = self.root / f"{job.id}.json"
        raw = orjson.dumps(_compact_record_for_disk(job.record))
        with job._gen_lock:
            job._save_gen += 1
            gen = job._save_gen
        self._write_bytes_locked(job, path, raw, gen)

    async def save_async(self, job: Job) -> None:
        path = self.root / f"{job.id}.json"
        async with job.save_lock():
            # Serialize to immutable bytes synchronously on the event-loop thread so concurrent
            # mutations to job.record/items can never tear worker-thread serialization.
            raw = orjson.dumps(_compact_record_for_disk(job.record))
            with job._gen_lock:
                job._save_gen += 1
                gen = job._save_gen
            write_fut = asyncio.ensure_future(in_worker(self._write_bytes_locked, job, path, raw, gen))
            await asyncio.shield(write_fut)

    @staticmethod
    def _write_bytes_locked(job: Job, path, raw: bytes, gen: int) -> None:
        with job._disk_lock:
            with job._gen_lock:
                if gen < job._written_gen or gen < job._save_gen:
                    return
            write_atomic(path, raw)
            with job._gen_lock:
                if gen > job._written_gen:
                    job._written_gen = gen

    def list(self, workspace_id: str | None) -> list[dict]:
        return [job.record for job in sorted(self.jobs.values(), key=lambda j: j.record["createdAt"], reverse=True)
                if job.record["workspaceId"] == workspace_id]

    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise MarketError("not_found", t("No fetch job {job_id}", job_id=job_id))
        return job

    # ── the fetch action ────────────────────────────────────────────────────

    def key(self, value: dict) -> str:
        wanted = {name: value.get(name) for name in ("targets", "kinds", "start", "end")}
        # Display metadata and selection order do not change which series the job fetches.
        if "targets" in value:
            targets = []
            for entry in value["targets"]:
                target = dict(entry)
                for name in ("index", "instrument"):
                    if name in target:
                        target[name] = target[name]["instrumentId"]
                if "kinds" in target:
                    target["kinds"] = sorted(map(canonical, target["kinds"]))
                targets.append(canonical(target))
        else:
            # Requests can be keyed before symbols/data have been resolved to targets/kinds.
            targets = list(map(canonical, value.get("symbols", [])))
        kinds = value.get("kinds", value.get("data", []))
        wanted.update(targets=sorted(set(targets)), kinds=sorted(map(canonical, kinds)))
        wanted["environment"] = value.get("environment", "production")
        wanted["billing"] = value.get("billing", "free")
        if value.get("source"):
            wanted["source"] = value["source"]
        if value.get("pitMode"):
            wanted["pitMode"] = value["pitMode"]
        if value.get("replaceSource"):
            wanted["replaceSource"] = True
        return hashlib.sha256(canonical(wanted).encode()).hexdigest()

    async def fetch(self, value: dict, *, workspace_id: str | None, progress=None) -> dict:
        """Start a new job or join an already active job for this request and wait for it."""
        key = self.key(value)
        # create() publishes an empty placeholder before it awaits index expansion. Another caller
        # must wait for the real plan instead of starting that placeholder as an empty successful job.
        async with self._planning.setdefault((workspace_id, key), asyncio.Lock()):
            job = next((j for j in self.jobs.values() if j.record["key"] == key and j.record["workspaceId"] == workspace_id
                        and j.record["state"] in ("running", "queued", "waiting")), None)
            if job is None:
                job = await self.create(value, key, workspace_id=workspace_id)
                if job.record["state"] == "interrupted":
                    return self.result(job)
            if job.record["state"] != "cancelled" and (job.task is None or job.task.done()):
                self.start(job)
        if progress is not None:
            job.listeners.append(progress)
            if job.task is not None and not job.task.done():
                self.notify(job)
        job.waiters += 1
        try:
            await asyncio.shield(job.done.wait())
        except asyncio.CancelledError:
            job.waiters = max(0, job.waiters - 1)
            if job.waiters == 0 and job.record["state"] in ("running", "queued", "waiting"):
                self._cancel_now(job)
            raise
        else:
            job.waiters = max(0, job.waiters - 1)
        finally:
            if progress is not None and progress in job.listeners:
                job.listeners.remove(progress)
        return self.result(job)

    def _estimate_initial_total(self, value: dict) -> int:
        from .capabilities import parse_crypto_scope

        targets = value.get("targets") or []
        kinds = value.get("kinds") or []
        per_inst = max(1, len(kinds))
        total = 0
        db = self.market.identity.db()
        for target in targets:
            if "market" in target:
                mkt = str(target["market"])
                inc_inactive = bool(target.get("includeInactive", False))
                active_sql = "" if inc_inactive else " and active=1"
                is_crypto, venue, mt_list = parse_crypto_scope(mkt)
                if is_crypto:
                    if venue is not None:
                        if mt_list:
                            cnt = sum(
                                1
                                for (raw_rec,) in db.execute(
                                    f"select record from instruments where market=? and merged_into is null{active_sql}",
                                    (venue,),
                                )
                                if (json.loads(raw_rec).get("marketType") or "").lower() in mt_list
                            )
                        else:
                            cnt = db.execute(
                                f"select count(*) from instruments where market=? and merged_into is null{active_sql}",
                                (venue,),
                            ).fetchone()[0]
                    elif mt_list:
                        cnt = sum(
                            1
                            for (raw_rec,) in db.execute(
                                f"select record from instruments where kind='contract' and merged_into is null{active_sql}"
                            )
                            if (json.loads(raw_rec).get("marketType") or "").lower() in mt_list
                        )
                    else:
                        cnt = db.execute(
                            f"select count(*) from instruments where kind='contract' and merged_into is null{active_sql}"
                        ).fetchone()[0]
                else:
                    cnt = db.execute(
                        f"select count(*) from instruments where market=? and merged_into is null{active_sql}",
                        (mkt,),
                    ).fetchone()[0]
                total += int(cnt) * per_inst
            else:
                t_kinds = target.get("kinds")
                total += len(t_kinds) if isinstance(t_kinds, list) and t_kinds else per_inst
        return total

    async def create(self, value: dict, key: str, *, workspace_id: str | None) -> Job:
        # Register a placeholder job before slow index expansion so the panel shows progress immediately.
        job_id = "job_" + uuid.uuid4().hex
        est_total = await in_worker(self._estimate_initial_total, value)
        placeholder = Job({
            "jobId": job_id, "key": key, "request": value, "createdAt": now_ns(),
            "workspaceId": workspace_id, "state": "queued",
            "start": instant(value.get("start")), "end": instant(value.get("end"), end=True),
            "environment": value.get("environment", "production"), "items": [],
            "estimatedTotal": est_total,
            "unmappedMembers": 0, "expansionFailures": [], "waitingFor": None,
            "waitingUntil": None, "interruption": None,
        })
        self.jobs[job_id] = placeholder
        try:
            job = await self.prepare(value, key, workspace_id=workspace_id, job_id=job_id)
            self.jobs[job.id] = job
            # Planning every item reads its stored pointer: a thousand files, in a worker, not on the event loop.
            await in_worker(self.check_space, job)
            await self.check_max_cost(job)
        except BaseException:
            self.jobs.pop(job_id, None)
            raise
        if placeholder.record["state"] in ("cancelled", "interrupted"):
            job.record.update(state=placeholder.record["state"], interruption=placeholder.record["interruption"])
        await self.save_async(job)
        return job

    async def prepare(
        self,
        value: dict,
        key: str,
        *,
        workspace_id: str | None,
        job_id: str | None = None,
        allow_fetch: bool = True,
    ) -> Job:
        start = instant(value.get("start"))
        end = instant(value.get("end"), end=True)
        environment = value.get("environment", "production")
        pending_indices: list[dict[str, Any]] = []
        instruments, unmapped, failures = await self.expand(
            value["targets"],
            start,
            end,
            environment,
            allow_fetch=allow_fetch,
            pending_indices=pending_indices,
        )
        items = []
        exact = {}
        for target in value["targets"]:
            if "kinds" in target:
                kinds = exact.setdefault(target["instrument"]["instrumentId"], [])
                kinds.extend(kind for kind in target["kinds"] if kind not in kinds)
        for label, instrument in instruments:
            for kind in exact.get(instrument["instrumentId"], value["kinds"]):
                name = self._kind_item_name(kind)
                items.append({"id": item_id(instrument["instrumentId"], name), "target": label,
                              "instrument": instrument, "kind": kind, "name": name, "state": "pending",
                              "rows": 0, "bytes": 0, "problem": None})
        record = {"jobId": job_id or ("job_" + uuid.uuid4().hex), "key": key, "request": value, "createdAt": now_ns(),
                  "workspaceId": workspace_id, "state": "queued",
                  "start": start, "end": end, "environment": environment, "items": items,
                  "unmappedMembers": unmapped, "expansionFailures": failures, "waitingFor": None,
                  "waitingUntil": None, "interruption": None}
        job = Job(record)
        job._pending_indices = pending_indices
        return job

    async def expand(
        self,
        targets: list[dict],
        start,
        end,
        environment,
        *,
        allow_fetch: bool = True,
        pending_indices: list[dict[str, Any]] | None = None,
    ) -> tuple[list, int, list]:
        """Targets become (label, instrument record) pairs; an index brings its members in the range."""
        found: dict[str, tuple[str, dict]] = {}
        unmapped, failures = 0, []
        instruments = self.market.instruments
        for target in targets:
            try:
                if "instrument" in target:
                    raw_inst = target["instrument"]
                    if derived.is_any_global_instrument(raw_inst):
                        record = MarketInstrument.from_wire(raw_inst).wire_dict()
                    else:
                        # Identity reads in a worker: "update all" hands in a thousand instruments, 1.9 s on the loop.
                        record = await in_worker(self.market.instrument_record, raw_inst)
                    found.setdefault(record["instrumentId"], (record["symbol"], record))
                elif "symbol" in target:
                    value = {"text": target["symbol"]}
                    if environment != "production":
                        value["environment"] = environment
                    record = (await instruments.resolve(value))["instrument"]
                    found.setdefault(record["instrumentId"], (target["symbol"], record))
                elif "market" in target:
                    from .capabilities import parse_crypto_scope

                    mkt = str(target["market"])
                    inc_inactive = bool(target.get("includeInactive", False))
                    is_crypto, venue, market_types = parse_crypto_scope(mkt)
                    if is_crypto:
                        if venue is not None:
                            expand_markets = [venue]
                        else:
                            def _crypto_venues():
                                return sorted(
                                    r[0] for r in self.market.identity.db().execute(
                                        "select distinct market from instruments where kind='contract' and merged_into is null"
                                    ).fetchall()
                                )
                            expand_markets = await in_worker(_crypto_venues)
                    else:
                        expand_markets = [mkt]
                    for expand_mkt in expand_markets:
                        after = None
                        while True:
                            page = await in_worker(
                                self.market.identity.catalog_page,
                                expand_mkt,
                                kinds=("listing", "contract"),
                                asset_classes=None,
                                market_types=market_types,
                                include_inactive=inc_inactive,
                                after=after,
                                limit=5000,
                            )
                            if not page:
                                break
                            for rec in page:
                                found.setdefault(rec["instrumentId"], (rec["symbol"], rec))
                            if len(page) < 5000:
                                break
                            after = page[-1]["instrumentId"]
                else:
                    mem_start = instant(target.get("membersFrom")) or start
                    mem_end = instant(target.get("membersUntil")) or end
                    members, missing = await self.market.research.members_between(
                        target["index"],
                        mem_start,
                        mem_end,
                        candidates=True,
                        allow_fetch=allow_fetch,
                    )
                    if not allow_fetch and pending_indices is not None:
                        idx_rec = await self.market.research.index_record(target["index"])
                        pending_indices.append({
                            "index": idx_rec,
                            "start": mem_start,
                            "end": mem_end,
                            "localCount": len(members),
                        })
                    unmapped += missing
                    for record in members:
                        found.setdefault(record["instrumentId"], (record["symbol"], record))
            except MarketError as exc:
                label = target.get("symbol") or str(target.get("index") or target.get("instrument", {}).get("symbol"))
                failures.append({"target": label[:64], "instrumentId": None, "kind": "identity",
                                 "problem": exc.problem()})
        return list(found.values()), unmapped, failures

    # ── space ───────────────────────────────────────────────────────────────

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.market.root).free

    def _default_rows_per_sec(self, source_id: str) -> float:
        entry = self.market.registry.entries.get(source_id)
        if entry is None:
            return DEFAULT_SOURCE_ROWS_PER_SEC
        return float(getattr(entry.source, "estimated_rows_per_sec", DEFAULT_SOURCE_ROWS_PER_SEC))

    def _record_rate(self, source_id: str | None, rows: int, elapsed: float) -> None:
        if not source_id or rows < MIN_RATE_SAMPLE_ROWS or elapsed <= 0.001:
            return
        default = self._default_rows_per_sec(source_id)
        floor = max(100.0, default * MIN_RATE_FLOOR_RATIO)
        sample = max(floor, rows / elapsed)
        doc = self._rates.read(source_id) or {"rowsPerSec": sample, "samples": 0}
        prev = max(floor, float(doc.get("rowsPerSec") or sample))
        count = int(doc.get("samples") or 0)
        # Exponential moving average after initial warmup so serial sources track real rows/s.
        updated = (prev * count + sample) / (count + 1) if count < 5 else 0.7 * prev + 0.3 * sample
        self._rates.write(source_id, {"rowsPerSec": round(max(floor, updated), 2), "samples": count + 1})

    def _rows_per_sec(self, source_id: str) -> float:
        default = self._default_rows_per_sec(source_id)
        floor = max(100.0, default * MIN_RATE_FLOOR_RATIO)
        doc = self._rates.read(source_id)
        if doc and doc.get("rowsPerSec"):
            return max(floor, float(doc["rowsPerSec"]))
        return default

    def _clip_lifecycle(self, instrument: dict, start: int, end: int) -> tuple[int, int]:
        listed = instrument.get("listedFrom")
        delisted = instrument.get("delistedAt")
        lo = max(start, int(listed)) if listed else start
        hi = min(end, int(delisted) + DAY_NS) if delisted else end
        return lo, hi

    @staticmethod
    def _is_paid_job(job: Job) -> bool:
        req_billing = (job.record.get("request") or {}).get("billing", "free")
        return req_billing == "paid" or job.record.get("billing") == "paid"

    @classmethod
    def _billing_policy(cls, job: Job) -> BillingPolicy:
        req = job.record.get("request") or {}
        max_cost = req.get("maxCostUsd")
        return BillingPolicy(
            "paid" if cls._is_paid_job(job) else "free",
            max_cost_usd=float(max_cost) if max_cost is not None else None,
        )

    def estimate_details(self, job: Job, *, remaining_only: bool = False) -> dict[str, Any]:
        """Compute calibrated disk & download bytes, ETA, conflicts, unplanned-kind failures, and per-gap paid queries."""
        from .store import partition_unit

        return self._estimate_details_inner(job, partition_unit, remaining_only=remaining_only)

    @staticmethod
    def _record_unplanned(unplanned_by_kind: dict[str, dict[str, Any]], item: dict, exc: MarketError | None = None) -> None:
        name = item["name"]
        existing = unplanned_by_kind.get(name)
        if existing is None:
            msg = exc.message if exc is not None else t(
                "No source gives {name} for {symbol}",
                name=name, symbol=item["instrument"]["symbol"],
            )
            prob = exc.problem() if exc is not None else MarketError("unsupported", msg).problem()
            unplanned_by_kind[name] = {
                "target": item["target"][:64],
                "instrumentId": item["instrument"]["instrumentId"],
                "kind": name,
                "problem": prob,
                "count": 1,
                "specific": exc is not None,
            }
        else:
            existing["count"] += 1

    def _unconfigured_free_setting_error(
        self,
        instrument: dict[str, Any],
        kind_name: str,
        pit_mode: str | None,
    ) -> MarketError | None:
        """Return a specific setting-missing error when a keyless free source (e.g. SEC contactEmail) needs setup."""
        registry = self.market.registry
        candidates = registry.rank(
            instrument,
            kind_name,
            None,
            history=False,
            include_unusable=True,
            pit_mode=pit_mode or "strict",
        )
        for sid, _cov_row in candidates:
            entry = registry.entries.get(sid)
            if (
                entry is None
                or not registry.enabled(sid)
                or entry.rejected is not None
                or entry.descriptor.get("credentials") != "none"
                or entry.descriptor.get("paid")
                or registry.configured(entry)
            ):
                continue
            values = getattr(entry.source, "settings", {}) or {}
            for spec in entry.descriptor.get("settings") or ():
                if spec.get("required") and not spec.get("secret"):
                    val = values.get(spec["name"])
                    if val is None or (isinstance(val, str) and not val.strip()):
                        label = str(spec.get("label") or spec["name"])
                        return MarketError(
                            "unsupported",
                            t(
                                "{Source} needs {setting} in its settings",
                                Source=t(entry.descriptor["name"]),
                                setting=t(label),
                            ),
                            source_id=sid,
                        )
        return None

    @staticmethod
    def _estimate_gap_requests(layers, period: dict, gaps: list[tuple[int, int]], days_missing: float) -> int:
        reqs_per_day = period.get("requestsPerDay")
        if layers is not None:
            units = layers.units(gaps)
            if reqs_per_day:
                rpd = int(reqs_per_day)
                return sum(
                    max(1, math.ceil(((u.end - u.start) / DAY_NS) * rpd))
                    for u in units
                    if u.retry_at is None and not u.none
                )
            return layers.requests(units)
        if reqs_per_day:
            return max(1, math.ceil(days_missing * int(reqs_per_day)))
        return len(gaps)

    def _accumulate_series_gaps(
        self, job: Job, plan, gaps: list[tuple[int, int]], partition_unit, now: int, acc: dict[str, Any]
    ) -> None:
        data = self.market.data
        period = plan.period or {}
        gap_ns = sum(max(0, b - a) for a, b in gaps)
        days_missing = gap_ns / DAY_NS
        if plan.key.capability in ("trades", "quotes", "order_book"):
            rows_missing, est_row_bytes, rate_override = _estimate_microstructure_gap(data, plan, gaps)
        else:
            tf_est = plan.base or _default_timeframe(plan.series)
            rows_missing = sum(data.bars_between(plan.instrument, tf_est, a, b, plan.series.sessionScope) for a, b in gaps)
            est_row_bytes, rate_override = rows_missing * ROW_BYTES, None
        if rows_missing <= 0 and not period.get("diskBytesPerDay") and not period.get("downloadBytesPerDay"):
            return
        est_disk = max(1, round(max(days_missing, 1.0 / 24.0) * float(period["diskBytesPerDay"]))) if period.get("diskBytesPerDay") else est_row_bytes
        est_dl = max(1, round(max(days_missing, 1.0 / 24.0) * float(period["downloadBytesPerDay"]))) if period.get("downloadBytesPerDay") else est_disk
        unit = partition_unit(plan.base, plan.key.capability)
        unit_span = DAY_NS if unit == "day" else 30 * DAY_NS if unit == "month" else 365 * DAY_NS
        parts = 1 if unit == "all" else max(1, int(gap_ns // unit_span) + 1)
        acc["total_bytes"] += est_disk + parts * FILE_OVERHEAD_BYTES
        acc["total_dl"] += est_dl
        reqs = self._estimate_gap_requests(data.layers(plan, now), period, gaps, days_missing)
        grp = acc["by_source"].setdefault(plan.source_id, {"rows": 0, "requests": 0, "tickRows": 0, "downloadBytes": 0})
        if period.get("downloadBytesPerDay"):
            grp["downloadBytes"] += est_dl
        grp["tickRows" if rate_override is not None else "rows"] += rows_missing
        grp["requests"] += max(1, reqs)
        entry = self.market.registry.entries.get(plan.source_id)
        if entry is not None and self.market.registry.is_usage_billed(entry):
            if plan.source_id not in acc["paid_sources"]:
                acc["paid_sources"].append(plan.source_id)
            target_obj = data.target(plan.instrument, job.record["environment"], plan.source_id)
            for gap_lo, gap_hi in gaps:
                if gap_hi > gap_lo:
                    acc["paid_queries"].append((plan.source_id, plan.kind, target_obj, plan.base or "1d", gap_lo, gap_hi, 1))

    def _estimate_series_item(
        self, job: Job, item: dict, partition_unit, now: int, acc: dict[str, Any]
    ) -> None:
        try:
            plan = self.plan(job, item, conflict_policy="report")
        except MarketError as exc:
            self._record_unplanned(acc["unplanned"], item, exc)
            return
        if plan is None or plan.source_id is None:
            self._record_unplanned(acc["unplanned"], item)
            return
        if plan.conflict is not None:
            ck = (
                plan.conflict.get("preferredSource", {}).get("sourceId"),
                plan.conflict.get("deeperSource", {}).get("sourceId"),
                plan.kind,
                plan.base,
            )
            if ck not in acc["conflict_keys"] and len(acc["conflicts"]) < 20:
                acc["conflict_keys"].add(ck)
                acc["conflicts"].append(plan.conflict)
        start, end = self.window(job, plan)
        start, end = self._clip_lifecycle(plan.instrument, start, min(end, now))
        if end <= start:
            return
        gaps = self.market.data.missing(plan, start, end)
        if gaps:
            self._accumulate_series_gaps(job, plan, gaps, partition_unit, now, acc)

    def _estimate_research_item(self, job: Job, item: dict, acc: dict[str, Any]) -> None:
        instrument = item["instrument"]
        kind_name = item["kind"]["kind"]
        if kind_name in ("actions", "factors"):
            if instrument.get("identityVersion") != 2:
                self._record_unplanned(acc["unplanned"], item)
                return
            ranked = self.market.registry.rank(instrument, "actions", None, history=False)
            if not ranked:
                self._record_unplanned(acc["unplanned"], item)
                return
            now = now_ns()
            lo = job.record["start"] if job.record["start"] is not None else ns_of_date("1970-01-02")
            hi = min(job.record["end"], now) if job.record["end"] is not None else now
            lo, hi = self._clip_lifecycle(instrument, lo, hi)
            if hi <= lo or not self.market.actions.missing(instrument["instrumentId"], lo, hi):
                return
            source_id = ranked[0][0]
            acc["total_bytes"] += RESEARCH_ITEM_BYTES
            acc["total_dl"] += RESEARCH_ITEM_BYTES
            grp = acc["by_source"].setdefault(
                source_id, {"rows": 0, "requests": 0, "tickRows": 0, "downloadBytes": 0, "researchSeconds": 0.0}
            )
            grp["rows"] += 20
            grp["requests"] += 1
            return
        req = job.record.get("request") or {}
        explicit_source = item["kind"].get("source") or req.get("source")
        pit_mode = item["kind"].get("pitMode") or req.get("pitMode")
        try:
            est = self.market.research.estimate_item(
                instrument,
                kind_name,
                job.record["start"],
                job.record["end"],
                job.record["environment"],
                pit_mode=pit_mode,
                source=explicit_source,
            )
        except MarketError as exc:
            self._record_unplanned(acc["unplanned"], item, exc)
            return
        if est is None:
            hint_exc = (
                self._unconfigured_free_setting_error(instrument, kind_name, pit_mode)
                if explicit_source is None
                else None
            )
            self._record_unplanned(acc["unplanned"], item, hint_exc)
            return
        if not est["missing"]:
            return
        source_id = est["sourceId"]
        acc["total_bytes"] += int(est["bytes"])
        acc["total_dl"] += int(est["bytes"])
        grp = acc["by_source"].setdefault(
            source_id,
            {"rows": 0, "requests": 0, "tickRows": 0, "downloadBytes": 0, "researchSeconds": 0.0, "researchRpmUnits": 0},
        )
        # Keep research raw seconds AND Gate/Metered rpm units so _estimate_duration_seconds enforces
        # the real Gate(rpm) / MeteredSource(rpm) throughput floor (e.g. BaoStock rpm=30, Tushare rpm=50).
        grp["researchSeconds"] = float(grp.get("researchSeconds", 0.0)) + float(
            est.get("rawSeconds", est["seconds"])
        )
        grp["researchRpmUnits"] = int(grp.get("researchRpmUnits", 0)) + int(
            est.get("rpmUnits", est.get("requests", 1))
        )

    def _estimate_duration_seconds(self, by_source: dict[str, dict[str, Any]]) -> float:
        est_seconds = 0.0
        for source_id, grp in by_source.items():
            entry = self.market.registry.entries.get(source_id)
            cov = (entry.coverage or {}) if entry else {}
            conc = max(1, int(cov.get("concurrency") or 1))
            rpm = cov.get("requestsPerMinute")
            if rpm is None and entry is not None and getattr(entry, "gate", None) is not None:
                rpm = entry.gate.rpm
            rps = self._rows_per_sec(source_id)
            sec_by_rows = (grp["rows"] / rps + grp.get("tickRows", 0) / 200_000.0) / conc
            sec_by_download = (grp.get("downloadBytes", 0) / (4.0 * 1024 * 1024)) / conc if grp.get("downloadBytes") else 0.0
            sec_by_rpm = (grp["requests"] / (rpm / 60.0)) if rpm else 0.0
            sec_by_latency = (grp["requests"] * BASE_REQUEST_LATENCY_SEC) / conc
            sec_by_research_raw = float(grp.get("researchSeconds") or 0.0)
            research_rpm_units = int(grp.get("researchRpmUnits") or 0)
            sec_by_research_rpm = (research_rpm_units / (rpm / 60.0)) if (rpm and research_rpm_units > 0) else 0.0
            sec_by_research = max(sec_by_research_raw, sec_by_research_rpm)
            est_seconds += max(sec_by_rows, sec_by_download, sec_by_rpm, sec_by_latency) + sec_by_research
        return round(est_seconds, 2)

    @staticmethod
    def _build_paid_fetch_input(job: Job) -> dict[str, Any]:
        """Build a public ``market.fetch`` schema-valid input dict with ``billing='paid'``."""
        req = dict(job.record.get("request") or {})
        pub = req.get("_publicRequest")
        if isinstance(pub, dict):
            return {**pub, "billing": "paid"}
        out: dict[str, Any] = {"billing": "paid"}
        targets = req.get("targets") or []
        if len(targets) == 1 and isinstance(targets[0], dict) and targets[0].get("market"):
            out["market"] = targets[0]["market"]
            if targets[0].get("includeInactive"):
                out["includeInactive"] = True
        elif len(targets) == 1 and isinstance(targets[0], dict) and targets[0].get("index"):
            idx = targets[0]["index"]
            out["index"] = {"symbol": idx["symbol"] if isinstance(idx, dict) else str(idx)}
        else:
            syms: list[str] = []
            for t_obj in targets:
                if not isinstance(t_obj, dict):
                    continue
                if t_obj.get("symbol"):
                    syms.append(str(t_obj["symbol"]))
                elif isinstance(t_obj.get("instrument"), dict):
                    inst = t_obj["instrument"]
                    syms.append(
                        f"{inst['venueId']}:{inst['symbol']}"
                        if inst.get("identityVersion") == 1 and inst.get("venueId")
                        else inst["symbol"]
                    )
            if syms:
                out["symbols"] = syms
        if req.get("kinds"):
            out["data"] = list(req["kinds"])
        for k in ("start", "end", "maxCostUsd", "source", "pitMode", "replaceSource", "environment"):
            if req.get(k) is not None:
                out[k] = req[k]
        return out

    @staticmethod
    def _kind_item_name(kind: dict[str, Any]) -> str:
        if kind["kind"] == "derived_value":
            provider = kind.get("provider") or ""
            mkey = kind.get("key") or ""
            tf_part = f":{normalize_timeframe(kind['timeframe'])}" if kind.get("timeframe") else ""
            return f"derived_value:{provider}:{mkey}{tf_part}"
        basis = kind.get("priceBasis")
        basis_suffix = f":{basis}" if basis and basis != "last" else ""
        return kind["kind"] + (f":{normalize_timeframe(kind['timeframe'])}" if kind.get("timeframe") else "") + basis_suffix

    @staticmethod
    def _approx_index_member_count(index_record: dict, stored_doc: dict | None) -> int:
        sym = str(index_record.get("symbol") or "").upper()
        known = {
            "000300.SH": 300,
            "000905.SH": 500,
            "000016.SH": 50,
            "000852.SH": 1000,
            "^GSPC": 500,
            "^NDX": 100,
            "^DJI": 30,
            "^HSI": 82,
        }
        known_count = known.get(sym)
        if stored_doc and stored_doc.get("rows"):
            active_codes = {r.get("code") for r in stored_doc["rows"] if r.get("code") and not r.get("until")}
            stored_count = len(active_codes)
            if not stored_count:
                all_codes = {r.get("code") for r in stored_doc["rows"] if r.get("code")}
                stored_count = len(all_codes)
            if stored_count:
                return max(stored_count, known_count or 0)
        return known_count if known_count is not None else 100

    def _template_equity_for_index(self, index_record: dict) -> dict[str, Any]:
        venue = str(index_record.get("venueId") or "US")
        cal = str(index_record.get("calendarId") or "XNYS")
        default_ccy = {"CN": "CNY", "US": "USD", "HK": "HKD", "TW": "TWD"}.get(venue, "USD")
        default_sym = {"CN": "600519.SH", "US": "AAPL", "HK": "00700.HK", "TW": "2330.TW"}.get(venue, "SAMPLE")
        sample = MarketInstrument(
            instrumentId="vi2_" + "0" * 32,
            identityVersion=2,
            venueId=venue,
            symbol=default_sym,
            displaySymbol=default_sym,
            marketType="spot",
            assetClass="equity",
            contractOrientation="none",
            calendarId=cal,
            adjustmentEligible=True,
            currency=default_ccy,
        ).wire_dict()
        return sample

    def _estimate_pending_index(
        self,
        job: Job,
        pending: dict[str, Any],
        partition_unit,
        now: int,
        acc: dict[str, Any],
    ) -> int:
        idx_rec = pending["index"]
        mem_start = pending.get("start")
        mem_end = pending.get("end")
        local_count = int(pending.get("localCount") or 0)
        mem_item = {
            "target": idx_rec["symbol"],
            "instrument": idx_rec,
            "name": "members",
        }
        stored_doc = self.market.research.stored(idx_rec["instrumentId"], "members")
        try:
            mem_est = self.market.research.estimate_item(
                idx_rec,
                "members",
                mem_start,
                mem_end,
                job.record["environment"],
            )
        except MarketError as exc:
            self._record_unplanned(acc["unplanned"], mem_item, exc)
            return 0
        if mem_est is None:
            if stored_doc is None:
                self._record_unplanned(acc["unplanned"], mem_item)
            return 0
        if not mem_est["missing"]:
            return 0
        acc["total_bytes"] += int(mem_est["bytes"])
        acc["total_dl"] += int(mem_est["bytes"])
        grp = acc["by_source"].setdefault(
            mem_est["sourceId"],
            {"rows": 0, "requests": 0, "tickRows": 0, "downloadBytes": 0, "researchSeconds": 0.0, "researchRpmUnits": 0},
        )
        grp["researchSeconds"] = float(grp.get("researchSeconds", 0.0)) + float(
            mem_est.get("rawSeconds", mem_est["seconds"])
        )
        grp["researchRpmUnits"] = int(grp.get("researchRpmUnits", 0)) + int(
            mem_est.get("rpmUnits", mem_est.get("requests", 1))
        )

        approx_total = max(local_count, self._approx_index_member_count(idx_rec, stored_doc))
        missing_members = max(0, approx_total - local_count)
        if missing_members <= 0:
            return 0

        kinds = (job.record.get("request") or {}).get("kinds") or ()
        if not kinds:
            return 0

        template = self._template_equity_for_index(idx_rec)
        sample_acc: dict[str, Any] = {
            "total_bytes": 0, "total_dl": 0, "by_source": {},
            "paid_queries": [], "paid_sources": [], "conflicts": [],
            "conflict_keys": set(acc["conflict_keys"]), "unplanned": {},
        }
        for kind in kinds:
            kind_name = kind["kind"]
            name = self._kind_item_name(kind)
            sample_item = {
                "id": item_id(template["instrumentId"], name),
                "target": idx_rec["symbol"],
                "instrument": template,
                "kind": kind,
                "name": name,
                "state": "pending",
                "rows": 0,
                "bytes": 0,
                "problem": None,
            }
            if kind_name == "bars" or kind_name in SERIES_CAPABILITIES:
                self._estimate_series_item(job, sample_item, partition_unit, now, sample_acc)
            else:
                self._estimate_research_item(job, sample_item, sample_acc)

        acc["total_bytes"] += int(sample_acc["total_bytes"]) * missing_members
        acc["total_dl"] += int(sample_acc["total_dl"]) * missing_members
        for sid, sgrp in sample_acc["by_source"].items():
            dst = acc["by_source"].setdefault(
                sid,
                {"rows": 0, "requests": 0, "tickRows": 0, "downloadBytes": 0, "researchSeconds": 0.0, "researchRpmUnits": 0},
            )
            dst["rows"] += int(sgrp.get("rows", 0)) * missing_members
            dst["requests"] += int(sgrp.get("requests", 0)) * missing_members
            dst["tickRows"] += int(sgrp.get("tickRows", 0)) * missing_members
            dst["downloadBytes"] += int(sgrp.get("downloadBytes", 0)) * missing_members
            dst["researchSeconds"] = float(dst.get("researchSeconds", 0.0)) + float(sgrp.get("researchSeconds", 0.0)) * missing_members
            dst["researchRpmUnits"] = int(dst.get("researchRpmUnits", 0)) + int(sgrp.get("researchRpmUnits", 0)) * missing_members
        for sid in sample_acc["paid_sources"]:
            if sid not in acc["paid_sources"]:
                acc["paid_sources"].append(sid)
        for sid, kind, target_obj, tf, lo, hi, scale in sample_acc["paid_queries"]:
            acc["paid_queries"].append((sid, kind, target_obj, tf, lo, hi, scale * missing_members))
        for conflict in sample_acc["conflicts"]:
            if len(acc["conflicts"]) < 20:
                acc["conflicts"].append(conflict)
        acc["conflict_keys"].update(sample_acc["conflict_keys"])
        for k_name, failure in sample_acc["unplanned"].items():
            scaled = dict(failure)
            scaled["count"] = int(failure.get("count", 1)) * missing_members
            existing = acc["unplanned"].get(k_name)
            if existing is None:
                acc["unplanned"][k_name] = scaled
            else:
                existing["count"] += scaled["count"]
        return missing_members * len(kinds)

    def _estimate_details_inner(
        self, job: Job, partition_unit, *, remaining_only: bool = False
    ) -> dict[str, Any]:
        now = now_ns()
        acc: dict[str, Any] = {
            "total_bytes": 0, "total_dl": 0, "by_source": {},
            "paid_queries": [], "paid_sources": [], "conflicts": [],
            "conflict_keys": set(), "unplanned": {},
        }
        items = (
            [item for item in job.record["items"] if item.get("state") != "done"]
            if remaining_only
            else job.record["items"]
        )
        for item in items:
            kind_name = item["kind"]["kind"]
            if kind_name == "bars" or kind_name in SERIES_CAPABILITIES:
                self._estimate_series_item(job, item, partition_unit, now, acc)
            else:
                self._estimate_research_item(job, item, acc)

        extra_items = 0
        if not remaining_only:
            for pending in getattr(job, "_pending_indices", ()):
                extra_items += self._estimate_pending_index(job, pending, partition_unit, now, acc)

        plan_failures: list[dict[str, Any]] = []
        for failure in acc["unplanned"].values():
            prob = dict(failure["problem"])
            if failure["count"] > 1 and not failure.get("specific"):
                prob["message"] = t(
                    "No enabled source provides {kind} ({count} instruments skipped)",
                    kind=failure["kind"], count=failure["count"],
                )[:300]
            plan_failures.append({
                "target": failure["target"],
                "instrumentId": failure["instrumentId"],
                "kind": failure["kind"],
                "problem": prob,
            })

        remedy: dict[str, Any] | None = None
        if acc["paid_queries"]:
            paid_req = self._build_paid_fetch_input(job)
            remedy = build_payment_required_remedy(request=paid_req, paid_sources=acc["paid_sources"])

        return {
            "estimatedBytes": int(acc["total_bytes"]),
            "estimatedDownloadBytes": int(acc["total_dl"]),
            "freeBytes": self.free_bytes(),
            "estimatedSeconds": self._estimate_duration_seconds(acc["by_source"]),
            "paidRequired": bool(acc["paid_queries"]),
            "paidSources": acc["paid_sources"],
            "conflicts": acc["conflicts"],
            "remedy": remedy,
            "planFailures": plan_failures,
            "_paidQueries": acc["paid_queries"],
            "_estimatedItems": len(items) + extra_items,
        }

    def estimate_bytes(self, job: Job) -> int:
        return self.estimate_details(job)["estimatedBytes"]

    def space(self, job: Job) -> dict:
        details = self.estimate_details(job)
        return {
            "estimatedBytes": details["estimatedBytes"],
            "estimatedDownloadBytes": details["estimatedDownloadBytes"],
            "freeBytes": details["freeBytes"],
            "estimatedSeconds": details["estimatedSeconds"],
            "paidRequired": details["paidRequired"],
            "paidSources": details["paidSources"],
            "conflicts": details["conflicts"],
            "remedy": details["remedy"],
        }

    async def estimate(
        self, job: Job, *, include_cost: bool = True, remaining_only: bool = False
    ) -> dict[str, Any]:
        """Full estimation (``include_cost=True`` queries upstream USD cost per gap) or fast local check (``include_cost=False``)."""
        details = await in_worker(self.estimate_details, job, remaining_only=remaining_only)
        paid_queries = details.pop("_paidQueries", [])
        est_items = details.pop("_estimatedItems", None)
        plan_failures = details.pop("planFailures", [])
        if plan_failures:
            existing_keys = {
                (f.get("kind"), (f.get("problem") or {}).get("code"))
                for f in job.record["expansionFailures"]
            }
            for item in plan_failures:
                key = (item.get("kind"), (item.get("problem") or {}).get("code"))
                if key not in existing_keys:
                    job.record["expansionFailures"].append(item)
                    existing_keys.add(key)
        cost_usd: float | None = None
        if include_cost and paid_queries:
            total_cost = 0.0
            unknown_cost = False
            grouped: dict[tuple[str, str, str, int, int, int], list[Any]] = {}
            for sid, kind, target_obj, tf, lo, hi, scale in paid_queries:
                grouped.setdefault((sid, kind, tf, lo, hi, scale), []).append(target_obj)
            for (sid, kind, tf, lo, hi, scale), target_objs in grouped.items():
                entry = self.market.registry.entries.get(sid)
                estimator = getattr(entry.source, "estimate_cost", None) if entry else None
                if estimator is None:
                    unknown_cost = True
                    break
                syms = [t_obj.instrument["symbol"] for t_obj in target_objs]
                try:
                    part_cost = await estimator(sid, syms, tf, lo, hi, kind=kind, targets=target_objs)
                except TypeError:
                    try:
                        part_cost = await estimator(sid, syms, tf, lo, hi, kind=kind)
                    except TypeError:
                        part_cost = await estimator(sid, syms, tf, lo, hi)
                if part_cost is None:
                    unknown_cost = True
                    break
                total_cost += float(part_cost) * scale
            cost_usd = None if unknown_cost else round(total_cost, 6)
        details["estimatedCostUsd"] = cost_usd
        details["failures"] = job.record["expansionFailures"][:MAX_FAILURES_LISTED]
        if est_items is not None:
            job._estimated_items = int(est_items)
        return details

    async def check_max_cost(
        self,
        job: Job,
        *,
        max_cost_override: float | None = None,
        remaining_only: bool = False,
    ) -> float | None:
        """Enforce optional ``maxCostUsd`` ceiling (+10% tolerance) before running any paid usage-billed job."""
        req = job.record.get("request") or {}
        if not self._is_paid_job(job):
            return None
        cap = max_cost_override if max_cost_override is not None else req.get("maxCostUsd")
        if cap is None:
            return None
        effective_cap = float(cap)
        if remaining_only and max_cost_override is None:
            items = job.record.get("items") or []
            base_done = int(job.record.get("budgetBaseDone") or 0)
            done_since = max(0, sum(1 for item in items if item.get("state") == "done") - base_done)
            total_since = max(1, len(items) - base_done)
            init_est = job.record.get("initialEstimatedCostUsd")
            if done_since > 0 and init_est is not None:
                spent_est = float(init_est) * (done_since / total_since)
                effective_cap = max(0.0, effective_cap - spent_est)
        est = await self.estimate(job, include_cost=True, remaining_only=remaining_only)
        live_cost = est.get("estimatedCostUsd")
        if live_cost is None:
            if est.get("paidRequired"):
                raise MarketError(
                    "cost_exceeded",
                    t(
                        "Cannot verify maxCostUsd limit (${limit:.4f}) because the source does not provide cost estimates; omit maxCostUsd to proceed",
                        limit=effective_cap,
                    ),
                    status=409,
                    details={
                        "estimatedCostUsd": None,
                        "maxCostUsd": effective_cap,
                        "allowedMaxCostUsd": round(effective_cap * 1.10, 6),
                        "paidSources": list(est.get("paidSources") or ()),
                    },
                    execution="not_started",
                    effects="none",
                )
            return None
        limit_usd = effective_cap * 1.10
        if float(live_cost) > limit_usd + 1e-9:
            raise MarketError(
                "cost_exceeded",
                t(
                    "Estimated cost (${actual:.4f}) exceeds maxCostUsd limit (${limit:.4f} + 10%)",
                    actual=float(live_cost),
                    limit=effective_cap,
                ),
                status=409,
                details={
                    "estimatedCostUsd": float(live_cost),
                    "maxCostUsd": effective_cap,
                    "allowedMaxCostUsd": round(limit_usd, 6),
                },
                execution="not_started",
                effects="none",
            )
        if not remaining_only:
            job.record["initialEstimatedCostUsd"] = float(live_cost)
            job.record.setdefault("budgetBaseDone", 0)
        return float(live_cost)

    def check_space(self, job: Job) -> None:
        space = self.space(job)
        estimated, free = space["estimatedBytes"], space["freeBytes"]
        if estimated > free:
            raise MarketError("insufficient_space",
                              t("This download needs about {estimated} bytes but only {free} are free", estimated=f'{estimated:,}', free=f'{free:,}'),
                              details={"estimatedBytes": estimated, "freeBytes": free})
        billing = (job.record.get("request") or {}).get("billing", "free")
        if billing != "paid" and space.get("paidRequired"):
            raise MarketError(
                "payment_required",
                t("This download requires a usage-billed source; estimate cost first and confirm with billing='paid'"),
                status=402,
                details=space,
                remedy=space.get("remedy"),
            )

    # ── running ─────────────────────────────────────────────────────────────

    def start(self, job: Job) -> None:
        job.record.update(state="queued", interruption=None, waitingFor=None, waitingUntil=None)
        job.done.clear()
        job.task = self.market.track_task(asyncio.ensure_future(self.run(job)))
        self.on_started(job)

    def _resolve_liquidation_fetch_timeframe(
        self, instrument: dict, explicit_tf: str | None, source_override: str | None
    ) -> str | None:
        """When ``liquidations`` fetch omits ``timeframe``, fall back to periodic (e.g. ``5m``) if no tick history exists."""
        if explicit_tf is not None:
            return explicit_tf
        registry = self.market.registry
        if source_override:
            tick_row = registry.row(source_override, instrument, "liquidations", granularity="tick")
            if tick_row and (tick_row.get("periods") or []):
                return None
            per_row = registry.row(source_override, instrument, "liquidations", granularity="periodic")
            if per_row and (per_row.get("periods") or []):
                offered = [str(p["timeframe"]) for p in per_row["periods"] if p.get("timeframe")]
                return "5m" if "5m" in offered else (offered[0] if offered else "5m")
            return None
        tick_ranked = [
            (sid, crow)
            for sid, crow in registry.rank(instrument, "liquidations", None, history=True, granularity="tick")
            if crow.get("periods")
        ]
        if tick_ranked:
            return None
        per_ranked = [
            (sid, crow)
            for sid, crow in registry.rank(instrument, "liquidations", None, history=True, granularity="periodic")
            if crow.get("periods")
        ]
        if per_ranked:
            offered = [str(p["timeframe"]) for p in per_ranked[0][1]["periods"] if p.get("timeframe")]
            return "5m" if "5m" in offered else (offered[0] if offered else "5m")
        return None

    def plan(self, job: Job, item: dict, *, conflict_policy: str = "keep_preferred"):
        """The stored series an item fills: bars, or a crypto capability (funding, open interest, ...); None for
        research kinds, which are documents."""
        kind = item["kind"]
        req = job.record.get("request") or {}
        source_override = req.get("source")
        model = MarketInstrument.from_wire(item["instrument"])
        if kind["kind"] == "bars":
            series = ohlcv_series(model, kind.get("timeframe") or "1d", price_basis=kind.get("priceBasis") or "last")
        elif kind["kind"] == "derived_value":
            series = derived_value_series(
                model,
                kind["provider"],
                kind["key"],
                timeframe=kind.get("timeframe"),
            )
        elif kind["kind"] in SERIES_CAPABILITIES:
            eff_tf = (
                self._resolve_liquidation_fetch_timeframe(item["instrument"], kind.get("timeframe"), source_override)
                if kind["kind"] == "liquidations"
                else kind.get("timeframe")
            )
            series = market_data_series(model, kind["kind"], timeframe=eff_tf)
        else:
            return None
        return self.market.data.plan(
            item["instrument"],
            series,
            job.record["start"],
            environment=job.record["environment"],
            source_override=source_override,
            replace_source=bool(req.get("replaceSource", False)),
            conflict_policy=conflict_policy,
        )

    def window(self, job: Job, plan) -> tuple[int, int]:
        """The job's range for one instrument. Dates are the instrument's own trading dates: a Shanghai
        bar of 2024-06-18 starts at Beijing midnight, eight hours before that UTC day."""
        start = job.record["start"]
        if start is None:
            from .routing import period_start
            start = period_start(plan.period, plan.series.priceBasis, now_ns()) if plan.period \
                else ns_of_date("1970-01-02")
        end = job.record["end"] if job.record["end"] is not None else now_ns() + DAY_NS
        request, calendar = job.record.get("request") or {}, plan.instrument.get("calendarId")
        if calendar:
            from datetime import date, timedelta

            from .calendars import local_midnight
            for name in ("start", "end"):
                text = request.get(name)
                if isinstance(text, str) and "-" in text:
                    day = date.fromisoformat(text[:10]) + timedelta(days=1 if name == "end" else 0)
                    value = int(local_midnight(calendar, np.asarray([np.datetime64(day, "D")]))[0])
                    start, end = (value, end) if name == "start" else (start, value)
        return start, end

    async def run(self, job: Job) -> None:
        record = job.record
        record.update(state="running", interruption=None)
        await self.save_async(job)
        self.notify(job)
        token = PRIORITY.set(JOBS)
        try:
            pending = [item for item in record["items"] if item["state"] == "pending"]
            pending = await self.run_bulk(job, pending)

            # Pin each pending research item's initially-ranked source so a forbidden/unsubscribed
            # failure on item 1 fails the rest of that same (kind, source) batch consistently instead
            # of silently falling back to a lower-ranked source mid-job.
            req_meta = record.get("request") or {}
            forbidden_batch: dict[tuple[str, str], MarketError] = {}

            def _resolve_initial_research_sources() -> dict[int, str | None]:
                resolved_map: dict[int, str | None] = {}
                for item in pending:
                    k_name = item["kind"]["kind"]
                    if k_name == "bars" or k_name in SERIES_CAPABILITIES or k_name in ("actions", "factors"):
                        continue
                    exp_src = item["kind"].get("source") or req_meta.get("source")
                    pit_m = item["kind"].get("pitMode") or req_meta.get("pitMode")
                    try:
                        resolved_map[id(item)] = self.market.research.source_for(
                            item["instrument"], k_name, pit_mode=pit_m, source=exp_src
                        )
                    except MarketError:
                        resolved_map[id(item)] = exp_src
                return resolved_map

            initial_research_sources = await in_worker(_resolve_initial_research_sources) if pending else {}

            pending_iter = iter(pending)

            async def worker():
                for item in pending_iter:
                    await self.run_item(
                        job,
                        item,
                        initial_research_sources=initial_research_sources,
                        forbidden_batch=forbidden_batch,
                    )

            # Bounded worker pool: cancels in milliseconds even for 10k+ item market-wide downloads.
            if pending:
                async with asyncio.TaskGroup() as group:
                    for _ in range(min(CONCURRENCY, len(pending))):
                        group.create_task(worker())
            items = record["items"]
            done_cnt = sum(1 for i in items if i["state"] == "done")
            failed_cnt = sum(1 for i in items if i["state"] == "failed")
            all_failed = (bool(items) and done_cnt == 0 and failed_cnt > 0) or (
                not items and bool(record.get("expansionFailures"))
            )
            record.update(state="failed" if all_failed else "completed", waitingFor=None, waitingUntil=None)
        except asyncio.CancelledError:
            if record["state"] != "cancelled":
                record["state"] = "interrupted"
            raise
        finally:
            PRIORITY.reset(token)
            job.done.set()   # not running: completed, cancelled or interrupted
            self.notify(job)
            await asyncio.shield(self.save_async(job))

    async def run_bulk(self, job: Job, pending: list[dict]) -> list[dict]:
        """Daily bars of many instruments from a source that answers a whole trading day at once (Tushare
        by trade_date): one request per missing day instead of one per instrument. Returns the items left."""
        groups: dict[tuple[str, str], list[tuple[dict, Any]]] = {}
        plans = await in_worker(lambda: {id(item): self.plan(job, item) for item in pending
                                         if item["kind"]["kind"] == "bars"
                                         and item["instrument"]["identityVersion"] == 2})
        for item in pending:
            if id(item) not in plans:
                continue
            plan = plans[id(item)]
            if plan is None or plan.source_id is None or plan.source_id not in self.market.registry.entries:
                continue
            entry = self.market.registry.entry(plan.source_id)
            if "bulk" not in entry.descriptor["supports"] or plan.key.timeframe != "1d" or plan.replace_source is not None:
                continue
            groups.setdefault((plan.source_id, item["instrument"]["venueId"]), []).append((item, plan))
        handled: set[int] = set()
        data = self.market.data
        for (source_id, market), members in groups.items():
            start, end = self.window(job, members[0][1])
            end = min(end, now_ns())
            calendar = members[0][0]["instrument"]["calendarId"]
            days = _trading_days(calendar, start, end)
            if len(members) < 2 or len(days) > len(members):
                continue  # one request per instrument is fewer
            targets = {id(item): data.target(item["instrument"], job.record["environment"], source_id)
                       for item, _p in members}
            lifecycles = {
                id(item): self._clip_lifecycle(item["instrument"], start, end)
                for item, _p in members
            }
            for day_start, day_end in days:
                wanted = [
                    (item, plan) for item, plan in members
                    if id(item) not in handled
                    and lifecycles[id(item)][0] < lifecycles[id(item)][1]
                    and day_start >= lifecycles[id(item)][0]
                    and day_start < lifecycles[id(item)][1]
                    and data.missing(plan, day_start, day_end)
                ]
                if not wanted:
                    continue
                codes = [targets[id(item)].code_at(day_start) for item, _p in wanted]
                while True:
                    try:
                        history = await self.market.registry.call(source_id, "bulk", "bars", "1d",
                                                                  {"markets": [market]}, codes, day_start, day_end)
                        break
                    except MarketError as exc:
                        if await self.wait_out(job, exc):
                            continue
                        for item, _plan in wanted:
                            item.update(state="failed", problem=exc.problem())
                            handled.add(id(item))
                        wanted = []
                        break
                columns = history.columns if wanted else {}
                for (item, plan), code in zip(wanted, codes, strict=False):
                    if id(item) in handled:
                        continue
                    from . import bars
                    from .sources.base import History
                    mask = columns["code"] == code
                    rows = {name: values[mask] for name, values in columns.items() if name != "code"}
                    one = History(rows) if bars.length(rows) else History(bars.empty(), None, "source_has_none")
                    async with data.lock(plan.key):
                        pointer = data.store.pointer(plan.key)
                        if pointer and pointer["parts"] and pointer["source"] != source_id:
                            continue
                        await data.commit(plan, one, day_start, day_end)
            for item, plan in members:
                if id(item) in handled:
                    continue
                lo, hi = lifecycles[id(item)]
                if lo < hi and item["instrument"].get("identityVersion") == 2:
                    while True:
                        try:
                            await data.fill_actions(plan, lo, hi, None, job.record["environment"])
                            break
                        except MarketError as exc:
                            if await self.wait_out(job, exc):
                                continue
                            item.update(state="failed", problem=exc.problem())
                            handled.add(id(item))
                            break
                    if id(item) in handled:
                        continue
                pointer = data.store.pointer(plan.key)
                rows = int(pointer["rows"]) if pointer and pointer.get("rows") is not None else 0
                item.update(state="done", rows=rows, bytes=rows * ROW_BYTES)
                handled.add(id(item))
            await self.save_async(job)
            self.notify(job)
        return [item for item in pending if id(item) not in handled]

    async def run_item(
        self,
        job: Job,
        item: dict,
        *,
        initial_research_sources: dict[int, str | None] | None = None,
        forbidden_batch: dict[tuple[str, str], MarketError] | None = None,
    ) -> None:
        kind_name = item["kind"]["kind"]
        init_src = initial_research_sources.get(id(item)) if initial_research_sources else None
        if forbidden_batch and init_src and (kind_name, init_src) in forbidden_batch:
            item.update(state="failed", problem=forbidden_batch[(kind_name, init_src)].problem())
            self.save_progress(job)
            self.notify(job)
            return
        while True:
            try:
                rows = await self.fill_item(job, item, pinned_research_source=init_src)
            except MarketError as exc:
                if await self.wait_out(job, exc):
                    continue
                if forbidden_batch is not None and exc.code in ("forbidden", "unauthorized") and exc.source_id:
                    forbidden_batch[(kind_name, exc.source_id)] = exc
                elif forbidden_batch and init_src and (kind_name, init_src) in forbidden_batch:
                    exc = forbidden_batch[(kind_name, init_src)]
                item.update(state="failed", problem=exc.problem())
                break
            except OSError as exc:
                # A file Windows kept refusing (see store._patiently): this item fails with the system's
                # words, the job goes on with the others.
                item.update(state="failed", problem=problem_of(exc))
                break
            item.update(state="done", rows=rows, bytes=rows * ROW_BYTES)
            break
        self.save_progress(job)
        self.notify(job)

    async def fill_item(self, job: Job, item: dict, *, pinned_research_source: str | None = None) -> int:
        kind = item["kind"]["kind"]
        data = self.market.data
        if kind == "bars" or kind in SERIES_CAPABILITIES:
            def planned():  # stored pointers and the calendar's local midnights: in a worker
                plan = self.plan(job, item)
                return plan, self.window(job, plan) if plan.source_id is not None else None
            plan, window = await in_worker(planned)
            if plan.source_id is None:
                raise MarketError("unsupported", t("No source gives {name} for {symbol}", name=item['name'], symbol=item['instrument']['symbol']))
            start, end = window
            before_ptr = await in_worker(data.store.pointer, plan.key)
            before_rows = int(before_ptr["rows"]) if before_ptr and before_ptr.get("rows") is not None else 0
            t0 = time.perf_counter()
            fill = await data.fill(
                plan, start, end, billing=self._billing_policy(job), limit=None, retry_unavailable=True
            )
            fill_elapsed = time.perf_counter() - t0
            pointer = await in_worker(data.store.pointer, plan.key)
            after_rows = int(pointer["rows"]) if pointer and pointer.get("rows") is not None else 0
            if fill.problem is not None:
                pending_tail = (
                    fill.problem.get("code") == "no_data"
                    and bool(fill.problem.get("retryAt"))
                    and after_rows > 0
                )
                if not pending_tail:
                    raise MarketError(
                        fill.problem["code"],
                        fill.problem["message"],
                        source_id=fill.problem.get("sourceId"),
                        status=fill.problem.get("status"),
                        retry_at=int(fill.problem["retryAt"]) if fill.problem.get("retryAt") else None,
                    )
            if after_rows > before_rows:
                await in_worker(self._record_rate, plan.source_id, after_rows - before_rows, fill_elapsed)
            if kind == "bars" and item["instrument"]["identityVersion"] == 2:
                await data.fill_actions(plan, start, end, None, job.record["environment"])
            return after_rows
        progress = None
        if kind in ("shares", "classification"):
            def progress(source, part):
                provider = self.market.source_ref(source)
                job.activity = {"providers": [provider["name"] if provider else source],
                                "activity": " · ".join(filter(None, (item["target"], part)))}
                now = time.monotonic()
                if now - job.activity_at >= .5:
                    job.activity_at = now
                    self.notify(job)
        req = job.record.get("request") or {}
        explicit_source = item["kind"].get("source") or req.get("source")
        effective_source = explicit_source or pinned_research_source
        pit_mode = item["kind"].get("pitMode") or req.get("pitMode")
        if effective_source is None:
            from .research_parts.storage import effective_pit_mode

            effective_pit = effective_pit_mode(kind, pit_mode)
            if self.market.research.source_for(item["instrument"], kind, pit_mode=effective_pit) is None:
                hint_exc = self._unconfigured_free_setting_error(item["instrument"], kind, effective_pit or "strict")
                if hint_exc is not None:
                    raise hint_exc
        return await self.market.research.fetch(
            item["instrument"],
            item["kind"],
            job.record["start"],
            job.record["end"],
            job.record["environment"],
            pit_mode=pit_mode,
            source=effective_source,
            **({"progress": progress} if progress else {}),
        )

    async def wait_out(self, job: Job, exc: MarketError) -> bool:
        """Wait out a rate limit (429) or lost network on the SAME source;
        never falls back to another source mid-series. True when the item should be tried again."""
        record = job.record
        if exc.code == "rate_limited" or exc.status == 429:
            until = exc.retry_at or now_ns() + 60 * 10**9
            entry = self.market.registry.entries.get(exc.source_id) if exc.source_id else None
            if entry is not None:
                entry.gate.cool(until, exc.message)
                until = max(until, entry.gate.cool_until)
            record.update(state="waiting", waitingFor=exc.source_id, waitingUntil=until)
            await self.save_async(job)
            self.notify(job, f"Waiting for {exc.source_id} until {until}")
            await asyncio.sleep(max(0.0, (until - now_ns()) / 1e9))
            record.update(state="running", waitingFor=None, waitingUntil=None)
            self.notify(job)
            return True
        if exc.code == "network_unreachable":
            record.update(state="waiting", waitingFor="network", waitingUntil=None)
            await self.save_async(job)
            self.notify(job, "Waiting for the network")
            while not await self.market.egress.reachability.network_up(self.market.egress, ""):
                await asyncio.sleep(NETWORK_RETRY_SECONDS)
            record.update(state="running", waitingFor=None)
            self.notify(job)
            return True
        return False

    def notify(self, job: Job, message: str | None = None) -> None:
        record = job.record
        items = record["items"]
        event = {"done": sum(1 for i in items if i["state"] != "pending"), "total": len(items),
                 "waitingFor": record["waitingFor"],
                 "waitingUntil": str(record["waitingUntil"]) if record["waitingUntil"] else None,
                 "message": message or record["state"]}
        if record["state"] == "running":
            event.update(job.activity)
        for listener in list(job.listeners):
            with suppress(Exception):
                listener(event)

    # ── workspaces and the panel ────────────────────────────────────────────

    async def interrupt(self, job: Job, reason: str) -> None:
        if job.task is not None and not job.task.done():
            job.record["interruption"] = reason
            job.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await job.task
        if job.record["state"] not in ("completed", "cancelled", "failed"):
            job.record.update(state="interrupted", interruption=reason)
            await self.save_async(job)
            self.notify(job)

    async def workspace_closed(self, workspace_id: str) -> None:
        for job in list(self.jobs.values()):
            if job.record["workspaceId"] == workspace_id and job.record["state"] in ("running", "waiting", "queued"):
                await self.interrupt(job, "workspace_closed")

    def workspace_opened(self, workspace_id: str) -> None:
        """Resume unfinished free jobs owned by the reopened workspace.

        Paid (``billing='paid'``) jobs stay ``interrupted`` until the user explicitly reviews and resumes them.
        """
        for job in self.jobs.values():
            if job.record["workspaceId"] == workspace_id and job.record["state"] == "interrupted":
                if (job.record.get("request") or {}).get("billing", "free") == "paid":
                    continue
                self.start(job)

    async def inspect_resume(self, job_id: str, workspace_id: str | None) -> dict[str, Any]:
        """Inspect remaining unfinished items and live upstream cost estimate for resuming ``job_id``."""
        job = self.get(job_id)
        if job.record["workspaceId"] != workspace_id:
            raise MarketError("not_found", t("No fetch job {job_id} in this workspace", job_id=job_id))
        est = await self.estimate(job, include_cost=True, remaining_only=True)
        items = job.record["items"]
        done = sum(1 for item in items if item.get("state") == "done")
        total = len(items)
        req = job.record.get("request") or {}
        return {
            "jobId": job.id,
            "state": job.record["state"],
            "billing": "paid" if self._is_paid_job(job) else "free",
            "done": done,
            "total": total,
            "remainingSeries": max(0, total - done),
            "remainingBytes": int(est["estimatedBytes"]),
            "remainingDownloadBytes": est.get("estimatedDownloadBytes"),
            "freeBytes": int(est["freeBytes"]),
            "estimatedSeconds": est.get("estimatedSeconds"),
            "estimatedCostUsd": est.get("estimatedCostUsd"),
            "paidSources": list(est.get("paidSources") or ()),
            "interruption": job.record.get("interruption"),
            "maxCostUsd": req.get("maxCostUsd"),
        }

    async def control(
        self,
        op: str,
        job_id: str,
        workspace_id: str | None,
        *,
        max_cost_usd: float | None = None,
    ) -> dict:
        job = self.get(job_id)
        if job.record["workspaceId"] != workspace_id:
            raise MarketError("not_found", t("No fetch job {job_id} in this workspace", job_id=job_id))
        if op == "inspect_resume":
            return await self.inspect_resume(job_id, workspace_id)
        if op == "cancel":
            await self.cancel(job_id)
        elif op == "retry_failed":
            if self._is_paid_job(job):
                raise MarketError(
                    "payment_required",
                    t("Paid download {job_id} requires resume_paid with cost review", job_id=job_id),
                    status=402,
                    details={"jobId": job_id, "billing": "paid"},
                    remedy=build_resume_paid_remedy(job_id),
                )
            self.retry_failed(job_id)
        elif op == "resume_paid":
            state = job.record["state"]
            failed_items = [item for item in job.record["items"] if item.get("state") == "failed"]
            if state in ("running", "waiting", "queued"):
                raise MarketError("conflict", t("Download is already running"))
            if state not in ("interrupted", "cancelled") and not failed_items:
                raise MarketError("conflict", t("Only interrupted or failed downloads can be resumed"))
            live_cost = await self.check_max_cost(job, max_cost_override=max_cost_usd, remaining_only=True)
            if max_cost_usd is not None:
                job.record.setdefault("request", {})["maxCostUsd"] = float(max_cost_usd)
                job.record["budgetBaseDone"] = sum(
                    1 for item in job.record["items"] if item.get("state") == "done"
                )
                if live_cost is not None:
                    job.record["initialEstimatedCostUsd"] = float(live_cost)
            for item in failed_items:
                item["state"] = "pending"
                item["problem"] = None
            job.done.clear()
            self.start(job)
        else:
            if self._is_paid_job(job):
                raise MarketError(
                    "payment_required",
                    t("Paid download {job_id} requires resume_paid with cost review", job_id=job_id),
                    status=402,
                    details={"jobId": job_id, "billing": "paid"},
                    remedy=build_resume_paid_remedy(job_id),
                )
            self.resume(job_id)
        return {"state": job.record["state"]}

    @staticmethod
    def summary(record: dict) -> dict:
        items = record["items"]
        total = len(items) if items else int(record.get("estimatedTotal") or 0)
        failed_items = [i for i in items if i["state"] == "failed"]
        exp_failures = record.get("expansionFailures") or []
        failed_count = len(failed_items) if items else len(exp_failures)
        failures = [
            *exp_failures,
            *(
                {
                    "target": i["target"][:64],
                    "instrumentId": (i.get("instrument") or {}).get("instrumentId"),
                    "kind": i["name"],
                    "problem": i["problem"],
                }
                for i in failed_items
            ),
        ][:MAX_FAILURES_LISTED]
        return {
            "jobId": record["jobId"], "state": record["state"], "createdAt": str(record["createdAt"]),
            "request": _request_summary(record["request"]), "done": sum(1 for i in items if i["state"] == "done"),
            "total": total, "rows": sum(i["rows"] for i in items),
            "bytes": sum(i["bytes"] for i in items), "failed": failed_count,
            "canRetry": bool(failed_items),
            "failures": failures,
            "waitingFor": record["waitingFor"], "waitingUntil": str(record["waitingUntil"]) if record["waitingUntil"] else None,
            "interruption": record.get("interruption"),
        }

    def retry_failed(self, job_id: str) -> None:
        job = self.get(job_id)
        if job.record["state"] in ("running", "waiting", "queued"):
            raise MarketError("conflict", t("Download is already running"))
        failed_items = [item for item in job.record["items"] if item["state"] == "failed"]
        if not failed_items:
            raise MarketError("conflict", t("No failed items to retry"))
        for item in failed_items:
            item["state"] = "pending"
            item["problem"] = None
        job.done.clear()
        self.start(job)

    def resume(self, job_id: str) -> None:
        job = self.get(job_id)
        if job.record["state"] not in ("interrupted", "cancelled"):
            raise MarketError("conflict", t("Only interrupted downloads can be resumed"))
        job.done.clear()
        self.start(job)

    def _cancel_now(self, job: Job) -> None:
        """Immediately stop a running job synchronously (safe from CancelledError handlers)."""
        job.record["state"] = "cancelled"
        if job.task is not None and not job.task.done():
            job.task.cancel()
        job.done.set()
        self.notify(job)
        self.market.track_task(asyncio.ensure_future(self.save_async(job)))

    async def cancel(self, job_id: str) -> None:
        job = self.get(job_id)
        if job.record["state"] in ("completed", "failed"):
            raise MarketError("conflict", t("Download already {state}", state=job.record['state']))
        job.record["state"] = "cancelled"
        if job.task is not None and not job.task.done():
            job.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await job.task
        job.record["state"] = "cancelled"
        job.done.set()
        self.notify(job)
        await self.save_async(job)

    def result(self, job: Job) -> dict:
        record = job.record
        items = record["items"]
        failed = [i for i in items if i["state"] == "failed"]
        failures = [*record["expansionFailures"],
                    *({"target": i["target"][:64], "instrumentId": i["instrument"]["instrumentId"], "kind": i["name"],
                       "problem": i["problem"]} for i in failed)]
        counts: dict[str, int] = {}
        for failure in failures:
            counts[failure["problem"]["code"]] = counts.get(failure["problem"]["code"], 0) + 1
        instruments = {i["instrument"]["instrumentId"] for i in items}
        completed = {i["instrument"]["instrumentId"] for i in items} - \
            {i["instrument"]["instrumentId"] for i in items if i["state"] != "done"}
        return {"jobId": record["jobId"], "instruments": len(instruments), "completed": len(completed),
                "rows": sum(i["rows"] for i in items), "bytes": sum(i["bytes"] for i in items),
                "failures": failures[:MAX_FAILURES_LISTED], "failureCount": len(failures), "failureCounts": counts,
                "unmappedMembers": record["unmappedMembers"],
                "state": record["state"]}

    async def close(self) -> None:
        for job in self.jobs.values():
            if job.task is not None and not job.task.done():
                job.task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await job.task
            if job._save_task is not None and not job._save_task.done():
                with suppress(asyncio.CancelledError, Exception):
                    await job._save_task


def _estimate_microstructure_gap(data, plan, gaps: list[tuple[int, int]]) -> tuple[int, int, float]:
    """Realistic row & byte estimates for trades, quotes, and order_book instead of 1 row/day * 32 B."""
    from . import calendars
    cap = plan.key.capability
    inst = plan.instrument
    cal = inst.get("calendarId") or "24_7"
    is_cont = calendars.canonical(cal) == calendars.CONTINUOUS
    if is_cont:
        days = sum(max(0, b - a) for a, b in gaps) / DAY_NS
    else:
        days = float(sum(data.bars_between(inst, "1d", a, b, plan.series.sessionScope) for a, b in gaps))
        if days <= 0 and any(b > a for a, b in gaps):
            days = sum(max(0, b - a) for a, b in gaps) / DAY_NS
    if days <= 0:
        return 0, 0, 200_000.0
    asset_cls = (inst.get("assetClass") or "").lower()
    if cap == "order_book":
        frames_per_day = 1440.0 if is_cont else 390.0
        rows = max(1, round(days * frames_per_day))
        return rows, rows * BOOK_FRAME_BYTES, 200_000.0
    if cap == "quotes":
        per_day = 200_000.0 if asset_cls == "crypto" else 120_000.0 if asset_cls in ("fx", "precious_metal", "cfd") else 60_000.0
        rows = max(1, round(days * per_day))
        return rows, rows * TICK_ROW_BYTES, 200_000.0
    # trades
    per_day = 150_000.0 if asset_cls == "crypto" else 80_000.0 if asset_cls in ("fx", "precious_metal", "cfd") else 40_000.0
    rows = max(1, round(days * per_day))
    return rows, rows * TICK_ROW_BYTES, 200_000.0


def _market_target_label(market_text: str) -> str:
    low = market_text.lower()
    if market_text == "CN":
        return t("A-shares")
    if market_text == "US":
        return t("US")
    if market_text == "HK":
        return t("HK")
    if market_text == "TW":
        return t("Taiwan")
    if market_text == "FX":
        return t("FX and metals")
    if low.startswith("mt5:"):
        return f"MT5 · {market_text.split(':', 1)[1]}"
    if low == "crypto":
        return t("Crypto")
    if low.startswith("crypto:"):
        parts = market_text.split(":")
        venue = parts[1] if len(parts) >= 2 and parts[1] else ""
        mt = parts[2].lower() if len(parts) >= 3 and parts[2] else ""
        vname = place_name(venue) if venue else t("Crypto")
        if mt in ("swap", "perpetual"):
            return t("{venue} · Perpetual", venue=vname)
        if mt in ("future", "futures"):
            return t("{venue} · Futures", venue=vname)
        if mt == "spot":
            return t("{venue} · Spot", venue=vname)
        return vname
    return market_text


def _request_summary(request: dict) -> dict:
    targets = request.get("targets", [])
    head: list[dict] = []
    if targets:
        first = dict(targets[0]) if isinstance(targets[0], dict) else targets[0]
        if (
            isinstance(first, dict)
            and "market" in first
            and "symbol" not in first
            and "index" not in first
            and "instrument" not in first
        ):
            first["symbol"] = _market_target_label(str(first["market"]))
        head = [first]
    return {
        **{key: value for key, value in request.items() if key != "targets"},
        "targets": head,
        "targetCount": request.get("targetCount", len(targets)),
    }
