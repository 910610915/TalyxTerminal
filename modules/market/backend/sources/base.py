"""What a data source implements (the ``market.data_source`` extension point), in Python.

Official sources are Python objects with these methods; third-party sources are
reached through the extension point and wrapped in ``ExtensionSource`` so Market's
planner, reads and live sessions treat both the same way. A source only answers:
history returns raw rows of one target, one kind, one base period in [start, end)
as one upstream request gives them, with ``next`` to continue; with ``archive`` it answers
from that one declared file (``History.missing`` when the file is not there). Market's
planner decides which file or API request answers what (``planner``).
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from .. import bars
from ..common import MarketError


@dataclass
class History:
    columns: bars.Columns
    next: int | None = None
    empty_reason: str | None = None
    # Rows of other kinds the same upstream answer carried (Yahoo events with bars).
    extra: dict[str, list[dict]] = field(default_factory=dict)
    # Spans inside the request the source says hold nothing (a venue's zero-trade filler rows,
    # the gap where a reused code changed hands, a hole in the exchange's own files).
    none: list[tuple[int, int]] = field(default_factory=list)
    # Spans the source cannot serve (e.g. beyond MT5's terminal maxbars limit): (start, end, retry_at, problem).
    unavailable: list[tuple[int, int, int, dict]] = field(default_factory=list)
    # The file asked for (``archive``) is not there: late or never published. Says nothing about the span.
    missing: bool = False
    # For backward-paginating endpoints (e.g. OKX history-trades) that stop at a per-call page cap,
    # ``fetched_start`` is the earliest instant completely covered so callers commit ``[fetched_start, end)``
    # and continue backward up to ``fetched_start``.
    fetched_start: int | None = None
    # When True alongside ``fetched_start``, commit ``[fetched_start, end)`` and stop the current fill step
    # cleanly instead of looping backward in the same call, leaving ``[start, fetched_start)`` fetchable
    # on the next interactive scroll-back without poisoning it as ``unavailable``.
    stop_after_chunk: bool = False
    # Trading spans absent from a lazy-syncing source's answer (e.g. MT5 copy_rates_range): not marked
    # "have" immediately; rechecked with short cooldown up to a strict cap, then confirmed "none".
    partial_holes: list[tuple[int, int]] = field(default_factory=list)


@dataclass(frozen=True)
class Target:
    instrument: dict
    codes: list[dict]
    source_key: str | None = None
    key: str | None = None
    environment: str = "production"

    @property
    def market(self) -> str:
        return self.instrument["venueId"]

    def code_at(self, moment: int | None = None) -> str:
        """The code the listing used at ``moment`` (default: its current code)."""
        if moment is not None:
            for item in self.codes:
                start = int(item["from"]) if item.get("from") else None
                end = int(item["until"]) if item.get("until") else None
                if (start is None or start <= moment) and (end is None or moment < end):
                    return item["code"]
        return self.instrument["symbol"]

    def code_spans(self, start: int, end: int) -> list[tuple[str, int, int]]:
        """Split ``[start, end)`` across historical rename boundaries into ``(code, lo, hi)`` spans."""
        if end <= start:
            return []
        if not self.codes:
            return [(self.instrument["symbol"], start, end)]
        cuts = {start, end}
        for item in self.codes:
            for bound in (item.get("from"), item.get("until")):
                if bound is not None:
                    ts = int(bound)
                    if start < ts < end:
                        cuts.add(ts)
        points = sorted(cuts)
        spans: list[tuple[str, int, int]] = []
        for lo, hi in zip(points, points[1:], strict=False):
            code = self.code_at(lo)
            if spans and spans[-1][0] == code and spans[-1][2] == lo:
                spans[-1] = (code, spans[-1][1], hi)
            else:
                spans.append((code, lo, hi))
        return spans

    def wire(self) -> dict:
        """The target as the extension point declares it (``SourceTarget``)."""
        codes = [{"code": item["code"], "from": item.get("from"), "until": item.get("until")} for item in self.codes]
        value = {"instrument": self.instrument, "codes": codes, "sourceKey": self.source_key,
                 "environment": self.environment}
        if self.key is not None:
            value["key"] = self.key
        return value


@dataclass(frozen=True, slots=True)
class SettleRule:
    """Declarative rule describing when live-synthesized provisional bars settle against official history."""

    always_provisional: bool = False
    settle_delay_after_utc_day_ns: int | None = None


class Source:
    """Base for official sources. Subclasses set ``id``, ``descriptor`` and implement methods."""

    id: str = ""
    catalog_family = "listings"
    descriptor: dict[str, Any] = {}
    secret_settings: tuple[str, ...] = ()
    usage_billed: bool = False
    accepts_billing_policy: bool = False
    estimated_rows_per_sec: float = 10_000.0
    status_detail_key: str | None = None
    # Declarative PIT flags per multi-source research kind: {kind: (point_in_time, statutory_lag)}.
    research_pit_flags: dict[str, tuple[bool, bool]] = {}

    def __init__(self, market):
        self.market = market
        self.egress = market.egress
        self.settings: dict[str, Any] = {}
        self.key_configured = False
        self.configured_secrets: set[str] = set()
        self.secret_digest: str | None = None

    @property
    def source_ids(self) -> list[str]:
        return list(self.descriptor["sourceIds"])

    def supports(self, method: str) -> bool:
        return method in self.descriptor["supports"]

    async def describe(self, source_id: str) -> dict:
        raise NotImplementedError

    async def search(self, source_id: str, query: str, scope: dict, limit: int) -> list[dict]:
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.market.source_ref(source_id)["name"], kind=t("listings")), source_id=source_id)

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None
                      ) -> tuple[list[dict], str | None]:
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.market.source_ref(source_id)["name"], kind=t("listings")), source_id=source_id)

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None) -> History:
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.market.source_ref(source_id)["name"], kind=t(kind.replace("_", " "))), source_id=source_id)

    async def bulk(self, source_id: str, kind: str, timeframe: str | None, scope: dict, codes: list[str],
                   start: int, end: int) -> History:
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.market.source_ref(source_id)["name"], kind=t(kind.replace("_", " "))), source_id=source_id)

    async def bulk_artifact(self, value: dict) -> dict:
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.market.source_ref(value["sourceId"])["name"], kind=t(value["kind"].replace("_", " "))), source_id=value["sourceId"])

    def live(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str = "last",
             depth: int | None = None) -> AsyncIterator[dict]:
        """Live events: subscribed, bar (row, closed), ticker (quote), gap. Market fills gaps by history."""
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.market.source_ref(source_id)["name"], kind=t(kind.replace("_", " "))), source_id=source_id)

    async def _compute_secret_digest(self, source_id: str) -> str | None:
        if not self.secret_settings or not self.key_configured:
            return None
        parts = []
        for name in self.secret_settings:
            val = await self.secret(source_id, name)
            if not val:
                return None
            parts.append(f"{name}={val}")
        return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]

    async def configure(self, source_id: str, values: dict) -> dict:
        """Store settings; secrets go to Market's platform secrets, never to disk."""
        secrets = {name: values[name] for name in self.secret_settings if name in values}
        plain = {name: value for name, value in values.items() if name not in self.secret_settings}
        self.settings.update(plain)
        for name, value in secrets.items():
            await self.market.secrets_set(f"source:{source_id}:{name}", value)
        if secrets:
            configured = {
                name for name in self.secret_settings
                if await self.market.secret_configured(f"source:{source_id}:{name}")
            }
            self.configured_secrets = configured
            self.key_configured = all(name in configured for name in self.secret_settings)
            self.secret_digest = await self._compute_secret_digest(source_id)
        return {"keyConfigured": self.key_configured}

    async def secret(self, source_id: str, name: str) -> str | None:
        return await self.market.secret_get(f"source:{source_id}:{name}")

    async def load_secrets(self, source_id: str) -> None:
        if self.secret_settings:
            configured = {
                name for name in self.secret_settings
                if await self.market.secret_configured(f"source:{source_id}:{name}")
            }
            self.configured_secrets = configured
            self.key_configured = all(name in configured for name in self.secret_settings)
            self.secret_digest = await self._compute_secret_digest(source_id)

    async def research(self, source_id: str, target: Target, kind: str) -> list[dict] | Any:
        """Research rows (or ``ResearchPayload``) of one instrument (or, for members, one index); every row carries knownAt."""
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.descriptor["name"], kind=t(kind.replace("_", " "))), source_id=source_id)

    def note(self, source_id: str, kind: str) -> str | None:
        """A limitation of this source's rows in words (e.g. survivorship bias of a member list)."""
        return None

    def indices(self, source_id: str) -> list[dict]:
        """Indices whose member history this source gives: index record, start, end, pointInTime,
        survivorshipBias, note."""
        return []

    def rate_limit_scope(self, source_id: str, instrument: dict[str, Any]) -> str:
        """Partition HTTP 451/403 API refusal cooldowns within a source (e.g. spot vs futures)."""
        return "default"

    def gap_calendar(self, source_id: str, instrument: dict[str, Any]) -> str | None:
        """Calendar ID used for live gap detection; return ``None`` when the source lacks a reliable gap calendar."""
        return instrument.get("calendarId")

    def archive_settle_rules(self, source_id: str, timeframe: str | None) -> SettleRule:
        """Provisional settlement policy for live-synthesized bars."""
        return SettleRule()

    def status_detail(self, source_id: str) -> dict[str, Any] | None:
        """Optional offline-friendly status payload exposed in source views (e.g. local terminal state)."""
        return None

    def supports_historical_download(self, source_id: str, instrument: dict[str, Any], kind: str) -> bool:
        """True when historical download of ``kind`` is genuinely supported for ``instrument``."""
        return True

    def covers_instrument(self, source_id: str, instrument: dict[str, Any], kind: str) -> bool:
        """True when this source covers ``instrument`` for ``kind`` (declarative per-instrument filter)."""
        return True

    def supports_live_recording(self, source_id: str, instrument: dict[str, Any], kind: str) -> bool:
        """True when live recording of ``kind`` is genuinely supported for ``instrument``."""
        return True

    def depth_label_override(self, source_id: str, kind: str) -> str | None:
        """Optional custom depth label for capability UI (e.g. unkeyed partial access)."""
        return None

    def extra_capability_probes(self, source_id: str) -> list[tuple[str, list[tuple[dict[str, Any], str]]]]:
        """Optional extra capability buckets (e.g. connected local broker server) for capability discovery."""
        return []

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        """Current quotes by instrument id: {"quote": Quote} or {"problem": Problem}."""
        raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.market.source_ref(source_id)["name"], kind=t("quotes")), source_id=source_id)

    async def reset_network(self, source_id: str) -> None:
        """Drop any pooled transports/sockets held by this source after a route change."""
        pass

    async def close(self) -> None:
        pass


RPM_SETTING = {"name": "requestsPerMinute", "label": mark("Requests per minute"), "type": "integer",
               "secret": False, "required": False}


def rpm_setting(default: int) -> dict[str, Any]:
    return {**RPM_SETTING, "default": default}


class MeteredSource(Source):
    """Charge each upstream HTTP request, including continuation pages, at the source gate."""

    default_rpm: int

    @property
    def rpm(self):
        return self.settings.get("requestsPerMinute") or self.default_rpm

    async def configure(self, source_id, values):
        if "requestsPerMinute" in values and values["requestsPerMinute"] is not None:
            rpm = values["requestsPerMinute"]
            if rpm < 1:
                raise MarketError("invalid_input", t("Requests per minute must be a positive integer"))
        return await super().configure(source_id, values)

    async def request(self, send, url, *, cost: int = 1, **options):
        from ..routing import PRIORITY

        gate = self.market.registry.entry(self.id).gate
        await gate.acquire(PRIORITY.get(), cost=cost)
        try:
            return await send(self.id, url, **options)
        finally:
            gate.release()


def empty_history(reason: str) -> History:
    return History(bars.empty(), None, reason)


def coverage(rows: list[dict], *, concurrency: int, rpm: int | None, plan: str | None = None,
             per_day: int | None = None, per_connection: int | None = None) -> dict:
    return {"rows": rows, "concurrency": concurrency, "requestsPerMinute": rpm, "plan": plan,
            "requestsPerDay": per_day, "subscriptionsPerConnection": per_connection}


def row(scope: dict, kind: str, periods: list[tuple] = (), *, live: str = "none",
        live_limit: int | None = None, publish_delay: str | None = None, history_role: str = "bulk",
        delisted: bool = False, point_in_time: bool = False, statutory_lag: bool = False,
        completeness: str | None = None, live_periods: list[str] | None = None,
        price_bases: list[str] | None = None, metrics: list[dict] | None = None,
        granularity: str | None = None) -> dict:
    """A coverage row; each period is (timeframe, depth, request rows[, more period fields: archives, basisRows])."""
    value = {"scope": scope, "kind": kind,
             "periods": [{"timeframe": tf, "depth": depth, **({"requestRows": rows} if rows else {}), **dict(*more)}
                         for tf, depth, rows, *more in periods],
             "live": live, "liveLimit": live_limit, "publishDelay": publish_delay, "historyRole": history_role,
             "delisted": delisted, "pointInTime": point_in_time, "statutoryLag": statutory_lag}
    if completeness is not None:
        value["completeness"] = completeness
    if live_periods is not None:
        value["livePeriods"] = list(live_periods)
    if price_bases is not None:
        value["priceBases"] = list(price_bases)
    if metrics is not None:
        value["metrics"] = list(metrics)
    if granularity is not None:
        value["granularity"] = granularity
    return value


def archive(unit: str, start: str, publish_delay: str, *, day_zone: str = "+00:00", until: str | None = None,
            bases: tuple[str, ...] = ("last",)) -> dict:
    """One declared file layer of a period (see ``planner``)."""
    return {"unit": unit, "from": start, "until": until, "publishDelay": publish_delay, "dayZone": day_zone,
            "priceBases": list(bases)}


def float_column(values) -> np.ndarray:
    return np.asarray([np.nan if v is None else float(v) for v in values], dtype=np.float64)

