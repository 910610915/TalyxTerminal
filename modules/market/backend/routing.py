"""Which source serves what: registry, per-source gates and the ranking rule.

Market never hard-codes a source's limits: each source's ``describe`` declares its
concurrency and requests per minute, and every request waits at that source's gate
(priority order: interactive reads, live gap fills, quotes, fetch jobs). A rate
limit closes the gate until the source's retryAt; waiting is not failing.

Ranking (per market or venue, data kind, daily or intraday): usable (enabled, key
configured, not rejected) > covers it and not recent-only for history > deeper history > delisted /
point-in-time coverage > realtime over delayed (live kinds) >
bulk and wider limits > paid > source id. One series holds one source's rows.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import heapq
import itertools
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal

from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds

from . import derived
from .common import DAY_NS, NS, MarketError, now_ns, ns_of_date
from .source_settings import VALID_ROLES, SourceSettings
from .sources.base import Source

MINUTE_NS = 60 * NS

INTERACTIVE, LIVE, QUOTES, JOBS = range(4)
PRIORITY: contextvars.ContextVar[int] = contextvars.ContextVar("market_priority", default=INTERACTIVE)


@dataclass(frozen=True, slots=True)
class BillingPolicy:
    """Explicit billing authorization passed through planning, fetching, and source calls."""

    mode: Literal["free", "paid"] = "free"
    max_cost_usd: float | None = None

    @property
    def is_paid(self) -> bool:
        return self.mode == "paid"


FREE_BILLING = BillingPolicy("free")
PAID_BILLING = BillingPolicy("paid")
LIVE_KINDS = {"quotes", "trades", "order_book", "liquidations"}
_STREAMABLE_KINDS = frozenset({
    "bars",
    "quotes",
    "trades",
    "order_book",
    "funding_rate",
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "option_metrics",
    "liquidations",
    "derived_value",
})
_HISTORY_PERIOD_KINDS = frozenset({
    "bars",
    "quotes",
    "trades",
    "order_book",
    "funding_rate",
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "option_metrics",
    "liquidations",
})
# A request or live stream that did not get through (the source down, refusing, or the network gone); rate limits, rejected
# keys and plans have their own states, and an answer that a symbol or kind is not there is an answer.
UNREACHED = {"source_unavailable", "network_unreachable"}
# Fetch jobs' file and parsing work has its own threads: a download of a thousand series keeps them all busy.
_JOB_WORKERS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="market-jobs")


async def in_worker(func, /, *args, **kwargs) -> Any:
    """``asyncio.to_thread`` on the workers of the caller's priority: a fetch job's work queues on its own threads,
    so a chart's read or a live session never waits behind a download."""
    pool = _JOB_WORKERS if PRIORITY.get() == JOBS else None
    call = functools.partial(contextvars.copy_context().run, func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(pool, call)


class Gate:
    """Concurrency, requests per minute and cooldown for one source, by priority."""

    def __init__(self, concurrency: int, rpm: int | None):
        self.concurrency, self.rpm = max(1, concurrency), rpm
        self.active = 0
        self.sent: list[float] = []
        self.cool_until = 0  # ns
        self.cool_reason: str | None = None
        self._waiting: list[tuple[int, int, int, asyncio.Future, list[int]]] = []
        self._seq = itertools.count()
        self._wake: asyncio.TimerHandle | None = None

    def configure(self, concurrency: int, rpm: int | None) -> None:
        self.concurrency, self.rpm = max(1, concurrency), rpm
        self._pump()

    async def acquire(self, priority: int, cost: int = 1) -> None:
        req_cost = max(1, int(cost))
        future = asyncio.get_running_loop().create_future()
        granted: list[int] = [0]
        heapq.heappush(self._waiting, (priority, next(self._seq), req_cost, future, granted))
        self._pump()
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                if self.rpm and granted[0] > 0:
                    del self.sent[-min(granted[0], len(self.sent)):]
                self.release()
            else:
                if not future.done():
                    future.cancel()
                self._pump()
            raise

    def release(self) -> None:
        self.active -= 1
        self._pump()

    def cool(self, until: int, reason: str) -> None:
        if until > self.cool_until:
            self.cool_until, self.cool_reason = until, reason
        self._pump()

    def _pump(self) -> None:
        now = time.monotonic()
        if self.rpm:
            self.sent = [t for t in self.sent if t > now - 60]
        while self._waiting and self.active < self.concurrency:
            if self._waiting[0][3].cancelled():
                heapq.heappop(self._waiting)
                continue
            if now_ns() < self.cool_until:
                self._schedule((self.cool_until - now_ns()) / 1e9)
                return
            _priority, _seq, req_cost, _future, _granted = self._waiting[0]
            eff_cost = min(req_cost, self.rpm) if self.rpm else 1
            if self.rpm and len(self.sent) + eff_cost > self.rpm:
                needed = len(self.sent) + eff_cost - self.rpm
                self._schedule(self.sent[needed - 1] + 60 - now)
                return
            _priority, _seq, _req_cost, future, granted = heapq.heappop(self._waiting)
            if future.cancelled():
                continue
            self.active += 1
            if self.rpm:
                self.sent.extend([now] * eff_cost)
                granted[0] = eff_cost
            future.set_result(None)

    def _schedule(self, delay: float) -> None:
        if self._wake is not None:
            self._wake.cancel()
        self._wake = asyncio.get_running_loop().call_later(max(delay, 0.01), self._pump)

    @property
    def waiting(self) -> int:
        return sum(1 for item in self._waiting if not item[3].done())


def depth_start(depth: str, now: int) -> int:
    """A declared depth (ISO duration back from now, or a start date) as an instant."""
    match = re.fullmatch(r"P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", depth)
    if match and depth != "P":
        years, months, days, hours, minutes = (int(x) if x else 0 for x in match.groups())
        return now - ((years * 365 + months * 30 + days) * DAY_NS + (hours * 60 + minutes) * 60 * 10**9)
    return ns_of_date(date.fromisoformat(depth))


def zone_offset(text: str) -> int:
    """A declared day zone ("+08:00") as nanoseconds east of UTC."""
    sign = -1 if text[0] == "-" else 1
    hours, minutes = text[1:].split(":")
    return sign * (int(hours) * 3600 + int(minutes) * 60) * 10**9


def local_date(text: str, zone: str) -> int:
    """Midnight of a declared date (archives' from and until) in the archive's day zone."""
    return ns_of_date(date.fromisoformat(text)) - zone_offset(zone)


_REACH_END = 2**62


def period_reach_spans(period: dict, price_basis: str, now: int) -> list[tuple[int, int]]:
    """Merged ``[start, end)`` spans reachable for ``period`` and ``price_basis`` (API + matching archives)."""
    spans: list[tuple[int, int]] = [(depth_start(period["depth"], now), _REACH_END)]
    for item in (period.get("archives") or ()):
        if price_basis not in (item.get("priceBases") or ()):
            continue
        lo = local_date(item["from"], item["dayZone"])
        hi = local_date(item["until"], item["dayZone"]) if item.get("until") else _REACH_END
        if hi > lo:
            spans.append((lo, hi))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def period_start(period: dict, price_basis: str, now: int) -> int:
    """The earliest instant continuously reachable back from ``now`` for a price basis.

    Respects each archive's ``until`` bound: a discontinued archive (e.g. Gate Spot 1m/5m stopping
    at 2024-04) that leaves a gap before the API's depth does NOT inflate continuous recent reach.
    """
    merged = period_reach_spans(period, price_basis, now)
    for lo, hi in reversed(merged):
        if hi >= now:
            return lo
    return merged[0][0] if merged else depth_start(period["depth"], now)


def period_reaches(period: dict, price_basis: str, target_start: int, now: int) -> bool:
    """True when ``target_start`` falls inside any reachable span (API or archive) of ``period``."""
    return any(lo <= target_start < hi for lo, hi in period_reach_spans(period, price_basis, now))


def duration_ns(text: str | None) -> int:
    if not text:
        return 0
    now = now_ns()  # one clock reading: two drifted the duration by the time between them
    return now - depth_start(text, now)


@dataclass
class SourceEntry:
    source_id: str
    source: Any
    descriptor: dict
    coverage: dict | None = None
    problem: dict | None = None
    gate: Gate = field(default_factory=lambda: Gate(1, None))
    rejected: str | None = None  # "unauthorized" or "unsubscribed"
    denied_kinds: set[str] = field(default_factory=set)
    test: dict | None = None
    reached: int | None = None  # when a request or live stream last got an answer from it (ns), since Market started
    failed: dict | None = None  # why the last request or live stream that did not get through failed, until one does


class Registry:
    def __init__(self, root: Path):
        self.preferences = SourceSettings(root)
        self.saved = self.preferences.saved
        self.entries: dict[str, SourceEntry] = {}
        self.listeners: list = []

    def add(self, source, *, source_ids=None) -> None:
        declared = source.descriptor.get("settings") or []
        secret = {item["name"] for item in declared if item.get("secret")}
        for source_id in source_ids or source.source_ids:
            self.entries[source_id] = SourceEntry(source_id, source, source.descriptor)
            saved = self.saved.get(source_id, {})
            saved_settings = saved.get("settings")
            if isinstance(saved_settings, dict):
                source.settings.update({k: v for k, v in saved_settings.items() if k not in secret})

    def remove_module_sources(self, prefix: str) -> None:
        for source_id, entry in list(self.entries.items()):
            if getattr(entry.source, "id", "").startswith(prefix):
                del self.entries[source_id]

    def entry(self, source_id: str) -> SourceEntry:
        entry = self.entries.get(source_id)
        if entry is None:
            raise MarketError("not_found", t("No data source {source_id}", source_id=source_id))
        return entry

    @staticmethod
    def is_usage_billed(entry: SourceEntry) -> bool:
        """True when the source charges per request/usage (declared on source or extension descriptor)."""
        return bool(getattr(entry.source, "usage_billed", False) or entry.descriptor.get("usageBilled"))

    @staticmethod
    def is_unkeyed_paid(entry: SourceEntry) -> bool:
        """True for paid sources with optional credentials when no API key is configured (e.g. unkeyed Tardis)."""
        return bool(
            entry.descriptor.get("paid")
            and entry.descriptor.get("credentials") == "optional"
            and not getattr(entry.source, "key_configured", False)
        )

    @classmethod
    def is_paid_tier(cls, entry: SourceEntry) -> bool:
        """True when the source operates in its paid tier (paid subscription or usage-billed, not unkeyed free mode)."""
        return bool(entry.descriptor.get("paid") and not cls.is_unkeyed_paid(entry))

    def default_role(self, entry: SourceEntry) -> str:
        """Derive a source's default role purely from its declared metadata (never hardcoding source IDs).

        - Usage-billed sources default to ``supplement``.
        - Optional-credential paid sources without a configured key (e.g. unkeyed Tardis) default to ``supplement``.
        - Third-party extensions may declare ``defaultRole`` in their descriptor.
        - All other free, free-key, and subscription paid sources default to ``preferred``.
        """
        if self.is_usage_billed(entry) or self.is_unkeyed_paid(entry):
            return "supplement"
        declared_default = entry.descriptor.get("defaultRole")
        if declared_default in ("preferred", "supplement"):
            return str(declared_default)
        return "preferred"

    def role(self, source_id: str) -> str:
        """Effective single-source role: ``preferred``, ``supplement``, or ``disabled``."""
        saved = self.saved.get(source_id, {})
        explicit = saved.get("role")
        if explicit in VALID_ROLES:
            return str(explicit)
        if saved.get("enabled") is False:
            return "disabled"
        entry = self.entries.get(source_id)
        return self.default_role(entry) if entry is not None else "preferred"

    def set_role(self, source_id: str, role: str, call=None) -> None:
        self.entry(source_id)
        if role not in VALID_ROLES:
            raise MarketError("invalid_input", t("Unknown source role {role}", role=role))
        self.preferences.write(
            source_id,
            "role",
            {"role", "enabled"},
            {"role": role, "enabled": role != "disabled"},
            call,
        )

    def enabled(self, source_id: str) -> bool:
        return self.role(source_id) != "disabled"

    def set_enabled(self, source_id: str, value: bool, call=None) -> None:
        entry = self.entry(source_id)
        target_role = self.default_role(entry) if value else "disabled"
        self.set_role(source_id, target_role, call)

    def set_settings(self, source_id: str, values: dict, call=None, *, fields=None) -> None:
        self.preferences.write(source_id, "settings", values.keys() if fields is None else fields, values, call)

    def set_rejected(self, source_id: str, reason: str | None, problem: dict | None = None) -> None:
        """Set or clear a source's auth/plan rejection and persist it keyed by the current secret digest."""
        entry = self.entry(source_id)
        entry.rejected = reason
        if reason is not None and problem is not None:
            entry.problem = problem
        elif reason is None and entry.problem and entry.problem.get("code") in ("unauthorized", "forbidden"):
            entry.problem = None
        digest = getattr(entry.source, "secret_digest", None)
        if reason is not None and digest:
            record = {"reason": reason, "digest": digest, "problem": problem}
            self.preferences.write(source_id, "rejected", {"rejected"}, {"rejected": record})
        elif self.saved.get(source_id, {}).get("rejected") is not None:
            self.preferences.write(source_id, "rejected", {"rejected"}, {})

    def restore_rejected(self, source_id: str) -> None:
        """Restore a persisted rejection if the same secret digest is still configured; otherwise clear it."""
        entry = self.entry(source_id)
        stored = self.saved.get(source_id, {}).get("rejected")
        if not isinstance(stored, dict):
            return
        digest = getattr(entry.source, "secret_digest", None)
        if entry.source.key_configured and digest and stored.get("digest") == digest and stored.get("reason"):
            entry.rejected = stored["reason"]
            entry.problem = stored.get("problem")
        else:
            self.set_rejected(source_id, None)

    def reached(self, source_id: str) -> None:
        """The source answered a real request or a live subscription: it is known to be reachable."""
        entry = self.entry(source_id)
        entry.reached, entry.failed = now_ns(), None
        if entry.rejected is not None or self.saved.get(source_id, {}).get("rejected") is not None:
            self.set_rejected(source_id, None)

    def unreached(self, source_id: str, error: MarketError, retry_at: int | None = None) -> None:
        """A real request or live stream did not get through: the source is failing for this reason (and is tried again at
        ``retry_at`` when that is known) until one gets an answer. A keyless source refusing (HTTP 403, 451) is blocked."""
        entry = self.entry(source_id)
        if error.code in UNREACHED or (error.code == "forbidden" and entry.descriptor["credentials"] != "required"):
            problem = error.problem()
            entry.failed = {**problem, "sourceId": source_id, "retryAt": str(retry_at) if retry_at is not None else problem["retryAt"]}

    def configured(self, entry: SourceEntry) -> bool:
        """Whether all required credentials and required non-secret settings without defaults are present."""
        if entry.descriptor["credentials"] == "required" and not entry.source.key_configured:
            return False
        values = getattr(entry.source, "settings", {})
        for spec in entry.descriptor.get("settings") or ():
            if spec.get("required") and not spec.get("secret"):
                if spec.get("type") == "choice" and spec.get("choices"):
                    continue
                value = values.get(spec["name"])
                if value is None or (isinstance(value, str) and not value.strip()):
                    return False
        return True

    def usable(self, entry: SourceEntry) -> bool:
        if not self.enabled(entry.source_id) or entry.rejected or entry.coverage is None:
            return False
        return self.configured(entry)

    async def refresh(self, source_id: str) -> None:
        entry = self.entry(source_id)
        try:
            entry.coverage = await entry.source.describe(source_id)
            entry.problem = None
        except MarketError as exc:
            entry.coverage, entry.problem = None, exc.problem()
            if exc.code == "unauthorized" and (
                entry.descriptor["credentials"] == "required" or getattr(entry.source, "key_configured", False)
            ):
                self.set_rejected(source_id, "unauthorized", exc.problem())
            return
        entry.gate.configure(entry.coverage["concurrency"], entry.coverage.get("requestsPerMinute"))

    # ── ranking ─────────────────────────────────────────────────────────────

    def resolve_derived(
        self,
        instrument: dict,
        provider: str | None,
        key: str | None,
        timeframe: str | None = None,
        *,
        include_unusable: bool = False,
    ) -> derived.ResolvedDerived | None:
        """Exact ``(provider, key)`` lookup across ``instrument``, ``asset``, and ``global`` bindings."""
        if not derived.is_valid_derived_id(provider) or not derived.is_valid_derived_id(key):
            return None
        entry = self.entries.get(provider)
        if entry is None:
            return None
        usable = self.usable(entry)
        if not usable and not include_unusable:
            return None
        coverage = entry.coverage if entry.coverage is not None else (entry.descriptor.get("withKey") or None)
        if coverage is None or "derived_value" in entry.denied_kinds:
            return None
        tf = normalize_timeframe(timeframe) if timeframe else None
        for item in (coverage.get("rows") or ()):
            if item.get("kind") != "derived_value":
                continue
            for metric in (item.get("metrics") or ()):
                if metric.get("key") != key:
                    continue
                matched = derived.metric_matches_instrument(provider, item, metric, instrument, _in_scope)
                if matched is None:
                    continue
                periods = derived.metric_periods(item, metric)
                if tf is not None and periods and not any(p.get("timeframe") == tf for p in periods):
                    continue
                binding = metric.get("binding") or "instrument"
                return derived.ResolvedDerived(
                    source_id=provider,
                    provider=provider,
                    key=key,
                    binding=binding,
                    storage_instrument_id=matched[0],
                    asset_code=matched[1],
                    metric=metric,
                    row=item,
                    periods=periods,
                    live=derived.metric_live(item, metric),
                )
        return None

    def rank(self, instrument: dict, kind: str, timeframe: str | None = None, *, history: bool = True,
             include_unusable: bool = False, provider: str | None = None, key: str | None = None,
             pit_mode: str | None = None, price_basis: str | None = None,
             granularity: Literal["tick", "periodic", "any"] | None = None) -> list[tuple[str, dict]]:
        """Sources able to serve this instrument and kind, best first, with the matching coverage row."""
        if kind == "derived_value":
            if not provider or not key:
                return []
            resolved = self.resolve_derived(instrument, provider, key, timeframe, include_unusable=include_unusable)
            if resolved is None:
                return []
            if not history and resolved.live == "none":
                return []
            return [(resolved.source_id, resolved.row)]
        any_intraday = timeframe == "intraday"
        daily = not any_intraday and (timeframe is None or not _intraday(timeframe))
        target_ns = None if (daily or any_intraday or timeframe is None) else timeframe_nanoseconds(timeframe)
        want_basis = price_basis.lower() if isinstance(price_basis, str) and price_basis else None
        candidates = []
        now = now_ns()
        for source_id, entry in self.entries.items():
            usable = self.usable(entry)
            if not usable and not include_unusable:
                continue
            coverage = entry.coverage if entry.coverage is not None else (entry.descriptor.get("withKey") or None)
            if coverage is None:
                continue
            for item in (coverage.get("rows") or ()):
                if item["kind"] != kind or not _in_scope(item.get("scope") or {}, instrument):
                    continue
                if not _matches_granularity(item, kind, timeframe, history=history, granularity=granularity):
                    continue
                if isinstance(entry.source, Source) and not entry.source.covers_instrument(source_id, instrument, kind):
                    continue
                if want_basis is not None:
                    row_bases = [b.lower() for b in (item.get("priceBases") or ("last",)) if isinstance(b, str)]
                    if want_basis not in row_bases:
                        continue
                if kind == "financials":
                    is_pit = bool(item.get("pointInTime"))
                    is_stat = bool(item.get("statutoryLag"))
                    if pit_mode == "strict":
                        if not is_pit:
                            continue
                    elif pit_mode == "statutory_lag":
                        if not (is_pit or is_stat):
                            continue
                    elif pit_mode is None:
                        if not (is_pit or is_stat):
                            continue
                elif kind == "shares":
                    is_pit = bool(item.get("pointInTime"))
                    is_stat = bool(item.get("statutoryLag"))
                    if pit_mode == "strict":
                        if not is_pit:
                            continue
                    elif pit_mode == "statutory_lag":
                        if not (is_pit or is_stat):
                            continue
                if not history and kind in _STREAMABLE_KINDS and item.get("live", "none") == "none":
                    if not (kind == "quotes" and "quotes" in (entry.descriptor.get("supports") or ())):
                        continue
                item_periods = item.get("periods") or ()
                if any_intraday:
                    periods = [p for p in item_periods if _intraday(p["timeframe"])]
                elif daily:
                    if kind == "liquidations" and timeframe is not None:
                        day_target_ns = timeframe_nanoseconds(timeframe)
                        periods = [
                            p for p in item_periods
                            if not _intraday(p["timeframe"])
                            or (
                                day_target_ns is not None
                                and (p_ns := timeframe_nanoseconds(p["timeframe"])) is not None
                                and 0 < p_ns <= day_target_ns
                                and day_target_ns % p_ns == 0
                            )
                        ]
                    else:
                        periods = [p for p in item_periods if timeframe is None or not _intraday(p["timeframe"])]
                else:
                    periods = [
                        p for p in item_periods
                        if _intraday(p["timeframe"]) and _divides_intraday(p["timeframe"], target_ns)
                    ]
                if history and kind in _HISTORY_PERIOD_KINDS and not periods:
                    continue
                if instrument.get("delistedAt") and kind in ("bars", "actions") and not item.get("delisted"):
                    continue
                if kind in entry.denied_kinds:
                    continue
                first = min((period_start(p, want_basis or "last", now) for p in periods), default=now)
                live = {"realtime": 2, "delayed": 1, "none": 0}.get(item.get("live", "none"), 0)
                role = self.role(source_id)
                role_rank = 1 if role == "supplement" else 0
                unkeyed_paid = self.is_unkeyed_paid(entry)
                # Ranking within usable sources:
                # 1. preferred (0) strictly before supplement (1)
                # 2. paid subscription / promoted paid (0) before free tier (1);
                #    keyless free and free-key share the same free tier (1) ordered by delisted/PIT & depth.
                # 3. unkeyed optional-paid sources rank behind keyed sources within their role.
                paid_tier = 0 if self.is_paid_tier(entry) else 1
                recent_only = bool(history and item.get("historyRole") == "recent_only" and kind not in LIVE_KINDS)
                if kind in ("financials", "shares") and pit_mode == "statutory_lag":
                    # In statutory_lag mode: paid full PIT > free full statements (incl. statutory_lag) > free partial PIT.
                    completeness_rank = 1 if item.get("completeness") == "partial" else 0
                    pit_pref = (completeness_rank, 0 if item.get("statutoryLag") else 1)
                elif kind == "financials":
                    completeness_rank = 1 if item.get("completeness") == "partial" else 0
                    pit_pref = (completeness_rank, 0 if item.get("pointInTime") else 1)
                else:
                    pit_pref = (0 if item.get("delisted") or item.get("pointInTime") else 1, 0)
                key = (
                    0 if usable else 1,
                    role_rank,
                    1 if unkeyed_paid else 0,
                    1 if recent_only else 0,
                    paid_tier,
                    pit_pref[0],
                    pit_pref[1],
                    first,
                    -live if kind in LIVE_KINDS or not history else 0,
                    0 if "bulk" in entry.descriptor["supports"] else 1,
                    -(coverage.get("requestsPerMinute") or 10**6),
                    source_id,
                )
                candidates.append((key, source_id, item))
                break
        candidates.sort(key=lambda value: value[0])
        return [(source_id, item) for _key, source_id, item in candidates]

    def periods(
        self,
        source_id: str,
        instrument: dict,
        kind: str = "bars",
        *,
        granularity: Literal["tick", "periodic", "any"] | None = None,
    ) -> list[dict]:
        """Every period the source declares for this kind and instrument (a source may declare daily and intraday
        periods in separate rows, e.g. with different publish delays)."""
        entry = self.entry(source_id)
        return [
            period
            for item in ((entry.coverage or {}).get("rows") or ())
            if item["kind"] == kind
            and _in_scope(item.get("scope") or {}, instrument)
            and (granularity is None or _matches_granularity(item, kind, None, history=True, granularity=granularity))
            for period in (item.get("periods") or ())
        ]

    def row(
        self,
        source_id: str,
        instrument: dict,
        kind: str,
        timeframe: str | None = None,
        *,
        granularity: Literal["tick", "periodic", "any"] | None = None,
    ) -> dict | None:
        """The coverage row declaring this kind for the instrument; with ``timeframe``, the row declaring that period."""
        entry = self.entry(source_id)
        for item in ((entry.coverage or {}).get("rows") or ()):
            if (
                item["kind"] == kind
                and _in_scope(item.get("scope") or {}, instrument)
                and (
                    granularity is None
                    or _matches_granularity(item, kind, timeframe, history=True, granularity=granularity)
                )
                and (timeframe is None or any(p["timeframe"] == timeframe for p in (item.get("periods") or ())))
            ):
                return item
        return None

    def price_bases(
        self,
        instrument: dict,
        kind: str = "bars",
        timeframe: str | None = None,
        *,
        source_id: str | None = None,
        history: bool = True,
        include_unusable: bool = False,
        explicit_only: bool = False,
        exact_timeframe: bool = False,
    ) -> list[str]:
        """Deduplicated price bases across ALL matching coverage rows (avoids first-row shadowing on multi-row venues)."""
        any_intraday = timeframe == "intraday"
        daily = not any_intraday and (timeframe is None or not _intraday(timeframe))
        target_ns = None if (daily or any_intraday or timeframe is None) else timeframe_nanoseconds(timeframe)
        if source_id is not None:
            entry = self.entries.get(source_id)
            targets = [(source_id, entry)] if entry is not None else []
        else:
            targets = list(self.entries.items())
        found: list[str] = []
        has_explicit = False
        for sid, entry in targets:
            if not self.usable(entry) and not include_unusable:
                continue
            if kind in entry.denied_kinds:
                continue
            coverage = entry.coverage if entry.coverage is not None else (entry.descriptor.get("withKey") or None)
            if coverage is None:
                continue
            for item in (coverage.get("rows") or ()):
                if item["kind"] != kind or not _in_scope(item.get("scope") or {}, instrument):
                    continue
                if isinstance(entry.source, Source) and not entry.source.covers_instrument(sid, instrument, kind):
                    continue
                if not history and kind in _STREAMABLE_KINDS and item.get("live", "none") == "none":
                    continue
                item_periods = item.get("periods") or ()
                if timeframe is None:
                    periods = list(item_periods)
                elif exact_timeframe:
                    periods = [p for p in item_periods if p.get("timeframe") == timeframe]
                elif any_intraday:
                    periods = [p for p in item_periods if _intraday(p["timeframe"])]
                elif daily:
                    periods = [p for p in item_periods if not _intraday(p["timeframe"])]
                else:
                    periods = [
                        p for p in item_periods
                        if _intraday(p["timeframe"]) and _divides_intraday(p["timeframe"], target_ns)
                    ]
                if (history and kind in _HISTORY_PERIOD_KINDS and not periods) or (timeframe is not None and not periods):
                    continue
                if instrument.get("delistedAt") and kind in ("bars", "actions") and not item.get("delisted"):
                    continue
                raw_bases = item.get("priceBases")
                if raw_bases:
                    has_explicit = True
                    row_bases = raw_bases
                else:
                    row_bases = () if explicit_only else ("last",)
                for basis in row_bases:
                    if isinstance(basis, str) and basis:
                        norm = basis.lower()
                        if norm not in found:
                            found.append(norm)
        if explicit_only and not has_explicit:
            return []
        return found

    async def call(
        self,
        source_id: str,
        method: str,
        *args,
        priority: int | None = None,
        billing: BillingPolicy | None = None,
    ):
        """One source request through the source's gate; rate limits close the gate."""
        entry = self.entry(source_id)
        if self.role(source_id) == "disabled":
            raise MarketError(
                "source_unavailable",
                t("Data source {source} is disabled", source=entry.descriptor.get("name") or source_id),
                source_id=source_id,
            )
        policy = billing or FREE_BILLING
        if (
            method == "history"
            and self.is_usage_billed(entry)
            and not policy.is_paid
            and not getattr(entry.source, "accepts_billing_policy", False)
        ):
            raise MarketError(
                "payment_required",
                t(
                    "{Source} historical data is billed per request; estimate cost and run fetch with billing='paid'",
                    Source=entry.descriptor["name"],
                ),
                source_id=source_id,
                status=402,
            )
        priority = PRIORITY.get() if priority is None else priority
        from talyx_sdk import rest_queue
        token = rest_queue.PRIORITY.set({INTERACTIVE: rest_queue.INTERACTIVE, LIVE: rest_queue.LIVE,
                                         QUOTES: rest_queue.LIVE, JOBS: rest_queue.BULK}[priority])
        from .sources.base import MeteredSource
        metered = isinstance(entry.source, MeteredSource)
        if not metered:
            await entry.gate.acquire(priority)
        try:
            fn = getattr(entry.source, method)
            if method == "history" and getattr(entry.source, "accepts_billing_policy", False):
                answer = await fn(source_id, *args, billing=policy)
            else:
                answer = await fn(source_id, *args)
        except MarketError as exc:
            if exc.code == "rate_limited" or exc.status == 429:
                entry.gate.cool(exc.retry_at or now_ns() + 60 * 10**9, exc.message)
            if exc.code == "unauthorized" and (
                entry.descriptor["credentials"] == "required" or getattr(entry.source, "key_configured", False)
            ):
                self.set_rejected(source_id, "unauthorized", exc.problem())
            if exc.code == "forbidden" and exc.status != 451 and entry.descriptor["credentials"] == "required":
                denied = (exc.details or {}).get("dataKind")
                if denied:
                    entry.denied_kinds.add(denied)
                else:
                    self.set_rejected(source_id, "unsubscribed", exc.problem())
            self.unreached(source_id, exc)
            raise
        finally:
            if not metered:
                entry.gate.release()
            rest_queue.PRIORITY.reset(token)
        self.reached(source_id)
        return answer


def _matches_granularity(
    item: dict,
    kind: str,
    timeframe: str | None,
    *,
    history: bool,
    granularity: str | None,
) -> bool:
    if kind != "liquidations" or granularity == "any":
        return True
    row_gran = item.get("granularity")
    want = granularity
    if want is None:
        if history:
            want = "tick" if timeframe is None else "periodic"
        else:
            return True if timeframe is None else row_gran != "tick"
    if want == "tick":
        return row_gran != "periodic"
    if want == "periodic":
        return row_gran == "periodic"
    return True


def _intraday(timeframe: str) -> bool:
    step = timeframe_nanoseconds(timeframe)
    return step is not None and step < DAY_NS


def _divides_intraday(base: str, target_ns: int | None) -> bool:
    if target_ns is None:
        return True
    base_ns = timeframe_nanoseconds(base)
    if base_ns is None:
        return False
    if (base_ns < MINUTE_NS) != (target_ns < MINUTE_NS):
        return False
    return base_ns <= target_ns and target_ns % base_ns == 0


def _in_scope(
    scope: dict,
    instrument: dict,
    *,
    binding: str = "instrument",
    assets: list[str] | None = None,
    base_aliases: dict[str, str] | None = None,
) -> bool:
    if binding == "global":
        return True
    if binding == "asset":
        market_types = scope.get("marketTypes") or ()
        if market_types and instrument.get("marketType") not in market_types:
            return False
        if instrument.get("identityVersion") == 1:
            venues = scope.get("venues") or ()
            if venues and instrument.get("venueId") not in venues:
                return False
        else:
            markets = scope.get("markets") or ()
            if markets and instrument.get("venueId") not in markets:
                return False
        return (
            derived.normalize_asset_code(
                instrument,
                asset_classes=scope.get("assetClasses"),
                assets=assets,
                base_aliases=base_aliases,
            )
            is not None
        )
    if instrument["identityVersion"] == 2:
        venue = instrument["venueId"]
        markets = scope.get("markets") or ()
        matched = venue in markets or (venue.lower().startswith("mt5:") and any(
            m == "mt5:*" or m.lower() == venue.lower() for m in markets
        ))
        if not matched:
            return False
    else:
        venues = scope.get("venues") or ()
        if instrument["venueId"] not in venues:
            return False
    asset_classes = scope.get("assetClasses") or ()
    if asset_classes and instrument["assetClass"] not in asset_classes:
        return False
    market_types = scope.get("marketTypes") or ()
    if market_types and instrument["marketType"] not in market_types:
        return False
    return True
