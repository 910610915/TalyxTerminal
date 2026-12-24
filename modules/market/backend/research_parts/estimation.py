"""Rate-limit-aware estimation for research reads (60s guard) and fetch jobs.

Incorporates each source's declared ``Gate(rpm)`` / ``MeteredSource(rpm)`` throughput floor so
rate-limited sources (e.g. BaoStock ``rpm=30`` -> >=2s/part, Tushare ``rpm=50`` -> >=4.8s/stock)
never bypass the 60-second interactive guard or underestimate fetch job durations.
"""

from __future__ import annotations

from typing import Any

from ..common import DAY_NS, now_ns
from ..sources.base import MeteredSource
from .storage import (
    DEFAULT_FINANCIALS_SEC_PER_INSTRUMENT,
    MULTI_SOURCE_KINDS,
    effective_pit_mode,
)


def _source_rpm(entry: Any) -> int | None:
    if entry is None:
        return None
    cov = entry.coverage or {}
    rpm = cov.get("requestsPerMinute")
    if rpm is None and getattr(entry, "gate", None) is not None:
        rpm = entry.gate.rpm
    try:
        val = int(rpm) if rpm is not None else None
    except (ValueError, TypeError):
        return None
    return val if (val is not None and val > 0) else None


def estimate_item(
    research: Any,
    instrument: dict,
    kind: str,
    start: int | None,
    end: int | None,
    environment: str = "production",
    *,
    pit_mode: str | None = None,
    source: str | None = None,
) -> dict[str, Any] | None:
    """Estimate missing requests, bytes, and wall-clock seconds for one research item.

    Returns ``None`` when no eligible source covers ``(instrument, kind)`` (or raises when an
    explicit ``source`` violates ``pit_mode``).
    """
    eff_pit = effective_pit_mode(kind, pit_mode, explicit_source=source)
    resolved = research.source_for(instrument, kind, pit_mode=eff_pit, source=source)
    if resolved is None:
        return None
    entry = research.market.registry.entries.get(resolved)
    src_obj = entry.source if entry is not None else None
    is_metered = isinstance(src_obj, MeteredSource)
    rpm = _source_rpm(entry)
    doc = research.stored(instrument["instrumentId"], kind, source=resolved)
    parts_of = getattr(src_obj, "research_parts", None) if src_obj is not None else None
    if parts_of is not None:
        target = research.market.data.target(instrument, environment, resolved)
        parts = parts_of(resolved, target, kind, start, end)
        if parts is not None:
            done = set(doc.get("parts") or []) if (doc and doc.get("source") == resolved) else set()
            empty_checked = (doc.get("emptyCheckedAt") or {}) if (doc and doc.get("source") == resolved) else {}
            now = now_ns()
            remaining = []
            for p in parts:
                if p in done:
                    continue
                if p in empty_checked:
                    try:
                        if (now - int(empty_checked[p])) < DAY_NS:
                            continue
                    except (ValueError, TypeError):
                        pass
                remaining.append(p)
            if not remaining:
                return {
                    "sourceId": resolved,
                    "requests": 0,
                    "rpmUnits": 0,
                    "bytes": 0,
                    "rawSeconds": 0.0,
                    "seconds": 0.0,
                    "missing": False,
                }
            reqs_per_part_map = getattr(src_obj, "research_requests_per_part", None)
            reqs_per_part = int(reqs_per_part_map.get(kind, 1)) if isinstance(reqs_per_part_map, dict) else 1
            sec_per_part_map = getattr(src_obj, "research_seconds_per_part", None)
            sec_per_part = float(sec_per_part_map.get(kind, 0.44)) if isinstance(sec_per_part_map, dict) else 0.44
            reqs = len(remaining) * max(1, reqs_per_part)
            # MeteredSource paces every upstream sub-request at rpm; Gate-backed Source acquires Gate once per research_part.
            rpm_units = reqs if is_metered else len(remaining)
            raw_secs = len(remaining) * max(0.0, sec_per_part)
            rpm_floor = (rpm_units / (rpm / 60.0)) if rpm else 0.0
            return {
                "sourceId": resolved,
                "requests": reqs,
                "rpmUnits": rpm_units,
                "bytes": len(remaining) * 2048,
                "rawSeconds": raw_secs,
                "seconds": max(raw_secs, rpm_floor),
                "missing": True,
            }

    # Non-part source: check whether local document is already cached & within 24h cooldown.
    now = now_ns()
    target_end = end if end is not None else now
    if doc is not None:
        fetched_at = int(doc.get("fetchedAt") or 0)
        needs_refresh = (
            kind in MULTI_SOURCE_KINDS
            and fetched_at < target_end
            and (now - fetched_at) >= DAY_NS
        )
        if not needs_refresh:
            return {
                "sourceId": resolved,
                "requests": 0,
                "rpmUnits": 0,
                "bytes": 0,
                "rawSeconds": 0.0,
                "seconds": 0.0,
                "missing": False,
            }

    reqs_map = getattr(src_obj, "research_requests_per_instrument", None)
    reqs = max(1, int(reqs_map.get(kind, 1)) if isinstance(reqs_map, dict) else 1)
    default_sec = DEFAULT_FINANCIALS_SEC_PER_INSTRUMENT if kind == "financials" else 0.25
    sec_map = getattr(src_obj, "research_seconds_per_instrument", None)
    raw_secs = (
        float(sec_map.get(kind, default_sec))
        if isinstance(sec_map, dict)
        else float(sec_map or default_sec)
    )
    raw_secs = max(0.0, raw_secs)
    rpm_units = reqs if is_metered else 1
    rpm_floor = (rpm_units / (rpm / 60.0)) if rpm else 0.0
    est_bytes = 65_536 if kind == "financials" else 4096
    return {
        "sourceId": resolved,
        "requests": reqs,
        "rpmUnits": rpm_units,
        "bytes": est_bytes,
        "rawSeconds": raw_secs,
        "seconds": max(raw_secs, rpm_floor),
        "missing": True,
    }


def estimate_research_fill(
    research: Any,
    instruments: list[dict],
    kind: str,
    start: int | None,
    end: int | None,
    environment: str = "production",
    *,
    pit_mode: str | None = None,
    source: str | None = None,
) -> tuple[float, int]:
    """Return ``(estimated_seconds, missing_instrument_count)`` for an awaited multi-source research read."""
    by_source: dict[str, list[float]] = {}
    missing_count = 0
    for inst in instruments:
        est = estimate_item(
            research,
            inst,
            kind,
            start,
            end,
            environment,
            pit_mode=pit_mode,
            source=source,
        )
        if est is not None and est["missing"]:
            sid = str(est["sourceId"])
            bucket = by_source.setdefault(sid, [0.0, 0.0])
            bucket[0] += float(est["rawSeconds"])
            bucket[1] += float(est["rpmUnits"])
            missing_count += 1

    total_sec = 0.0
    for sid, (raw_sum, rpm_units_sum) in by_source.items():
        entry = research.market.registry.entries.get(sid)
        rpm = _source_rpm(entry)
        rpm_floor = (rpm_units_sum / (rpm / 60.0)) if rpm else 0.0
        total_sec += max(raw_sum, rpm_floor)
    return total_sec, missing_count
