"""Storage keys, schema validation, PIT mode classification, declaration-based source ranking,
layered ``financials`` / ``financials_raw`` splitting, and ``eps_yoy`` recomputation."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from talyx_sdk.i18n import t

from ..common import MarketError, now_ns
from ..financials_norm import (
    STANDARD_STORED_SET,
    compute_yoy_series,
    derived_points_to_rows,
)
from ..sources.fundamentals_common import decode_eps_quarter_base, local_splits

KINDS = (
    "actions",
    "factors",
    "members",
    "classification",
    "shares",
    "financials",
    "earnings_dates",
    "market_cap",
    "categories",
    "st",
    "dragon_tiger",
    "margin",
)
STORED = (
    "members",
    "classification",
    "shares",
    "financials",
    "earnings_dates",
    "market_cap",
    "categories",
    "st",
    "dragon_tiger",
    "margin",
)
MULTI_SOURCE_KINDS = frozenset({"financials", "shares"})
BULK_DOC_MAX_CACHED = 32
FINANCIALS_AWAIT_LIMIT_SECONDS = 60.0
DEFAULT_FINANCIALS_SEC_PER_INSTRUMENT = 0.5

COLUMNS = {
    "actions": (
        "instrumentId",
        "exDate",
        "kind",
        "ratio",
        "amount",
        "currency",
        "recordDate",
        "payDate",
        "knownAt",
        "sourceId",
    ),
    "factors": ("instrumentId", "exDate", "splitFactor", "dividendFactor", "knownAt", "basis"),
    "members": ("indexId", "instrumentId", "code", "from", "until", "knownAt", "weight"),
    "classification": ("instrumentId", "scheme", "level", "code", "name", "from", "until", "knownAt"),
    "shares": ("instrumentId", "date", "shares", "kind", "knownAt"),
    "financials": (
        "instrumentId",
        "metric",
        "periodEnd",
        "periodKind",
        "value",
        "unit",
        "currency",
        "knownAt",
        "revision",
        "scope",
    ),
    "earnings_dates": ("instrumentId", "date", "time", "epsEstimate", "epsActual", "knownAt"),
    "market_cap": ("instrumentId", "date", "value", "currency", "knownAt"),
    "categories": ("instrumentId", "category", "name", "knownAt"),
    "st": ("instrumentId", "date", "isST", "knownAt"),
    "dragon_tiger": (
        "instrumentId",
        "date",
        "code",
        "tradeId",
        "reason",
        "buyAmount",
        "sellAmount",
        "netAmount",
        "dealAmount",
        "close",
        "changePct",
        "turnoverRate",
        "buySeats",
        "sellSeats",
        "knownAt",
    ),
    "margin": (
        "instrumentId",
        "date",
        "code",
        "financingBalance",
        "financingBuy",
        "financingRepay",
        "financingNetBuy",
        "lendingVolume",
        "lendingBalance",
        "lendingSell",
        "lendingRepay",
        "lendingNetSell",
        "totalBalance",
        "knownAt",
    ),
}
_WEIGHT_COLUMNS = ("code", "from", "until", "weight", "knownAt")
_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "actions": ("exDate", "kind", "knownAt"),
    "factors": ("exDate", "splitFactor", "dividendFactor", "knownAt"),
    "members": ("code", "from", "knownAt"),
    "weights": ("code", "from", "until", "weight", "knownAt"),
    "classification": ("scheme", "level", "knownAt"),
    "shares": ("date", "shares", "kind", "knownAt"),
    "financials": ("metric", "periodEnd", "periodKind", "value", "knownAt"),
    "earnings_dates": ("date", "knownAt"),
    "market_cap": ("date", "value", "knownAt"),
    "categories": ("category", "name", "knownAt"),
    "st": ("date", "isST", "knownAt"),
    "dragon_tiger": ("date", "code", "knownAt"),
    "margin": ("date", "code", "knownAt"),
}
_NONEMPTY_STR_FIELDS = frozenset({"code", "scheme", "level", "kind", "metric", "periodKind", "category", "name"})
_TIMESTAMP_FIELDS = frozenset({"knownAt", "exDate", "recordDate", "payDate", "from", "until", "date", "periodEnd"})
_CANONICAL_NS_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_VALID_SCOPES = frozenset({"standard", "raw"})


def doc_key(instrument_id: str, source_id: str | None = None) -> str:
    """Build a safe multi-source composite document key ``<instrumentId>__<sourceId>``."""
    if source_id:
        safe_src = str(source_id).strip()
        if not safe_src or "/" in safe_src or "\\" in safe_src or ".." in safe_src or ":" in safe_src:
            raise MarketError("invalid_input", t("Invalid source id {source}", source=source_id))
        return f"{instrument_id}__{safe_src}"
    return instrument_id


def parse_doc_key(key: str) -> tuple[str, str | None]:
    """Split a composite document key ``<instrumentId>__<sourceId>`` into ``(instrumentId, sourceId)``."""
    if "__" in key:
        inst_id, src_id = key.split("__", 1)
        if inst_id and src_id:
            return inst_id, src_id
    return key, None


def filing_mode_from_flags(is_pit: bool, is_stat: bool) -> str:
    """Derive 3-state ``filingDateMode`` strictly from declared ``pointInTime`` / ``statutoryLag`` flags."""
    if is_pit:
        return "strict"
    if is_stat:
        return "statutory_lag"
    return "none"


def declared_research_pit_flags(
    source_id: str | None,
    kind: str | None = None,
    *,
    registry: Any = None,
) -> tuple[bool, bool] | None:
    """Declaratively resolve ``(pointInTime, statutoryLag)`` for ``(source_id, kind)`` without hardcoding source IDs."""
    if not source_id:
        return None
    sid = str(source_id).strip()
    if not sid:
        return None
    check_kinds = (kind,) if kind is not None else ("shares", "financials")
    if registry is not None and sid in registry.entries:
        entry = registry.entries[sid]
        cov = entry.coverage or (entry.descriptor.get("withKey") or {})
        rows = cov.get("rows") or ()
        for k in check_kinds:
            for r in rows:
                if r.get("kind") == k:
                    return bool(r.get("pointInTime")), bool(r.get("statutoryLag"))
        flags_map = getattr(entry.source, "research_pit_flags", None) or {}
        for k in check_kinds:
            if k in flags_map:
                return bool(flags_map[k][0]), bool(flags_map[k][1])
    from ..app import _official_source_classes

    for cls in _official_source_classes():
        sids = (cls.descriptor or {}).get("sourceIds") or ((cls.id,) if getattr(cls, "id", "") else ())
        if sid in sids:
            flags_map = getattr(cls, "research_pit_flags", None) or {}
            for k in check_kinds:
                if k in flags_map:
                    return bool(flags_map[k][0]), bool(flags_map[k][1])
            return None
    return None


def doc_filing_date_mode(
    doc: dict[str, Any],
    *,
    kind: str | None = None,
    registry: Any = None,
) -> str:
    """Classify a stored research document into ``strict``, ``statutory_lag``, or ``none``.

    Self-heals legacy documents where ``pointInTime=False`` and ``statutoryLag=False`` were
    erroneously tagged as ``filingDateMode="strict"``, and never whitewashes legacy v8 documents
    missing ``pointInTime`` / ``filingDateMode`` when their source declares non-PIT or is unknown
    for ``shares``.
    """
    explicit = doc.get("filingDateMode")
    if doc.get("pointInTime") is False:
        if doc.get("statutoryLag") or explicit == "statutory_lag":
            return "statutory_lag"
        return "none"
    if explicit in ("strict", "statutory_lag", "none"):
        return str(explicit)
    if doc.get("pointInTime") is True:
        return "strict"
    if doc.get("statutoryLag"):
        return "statutory_lag"
    declared = declared_research_pit_flags(doc.get("source"), kind=kind, registry=registry)
    if declared is not None:
        return filing_mode_from_flags(declared[0], declared[1])
    if kind == "shares":
        return "none"
    rows = doc.get("rows")
    if isinstance(rows, list) and rows and isinstance(rows[0], dict) and "shares" in rows[0]:
        return "none"
    return "strict"


def doc_matches_pit_mode(
    kind: str,
    doc: dict[str, Any],
    pit_mode: str | None,
    *,
    registry: Any = None,
) -> bool:
    """Return True when ``doc`` satisfies ``pit_mode`` for ``kind``.

    - ``financials``: ``strict`` requires ``strict``; ``statutory_lag`` (or None) accepts
      ``strict`` or ``statutory_lag`` (never ``none``).
    - ``shares``: ``None`` allows all sources (preserving HK & legacy market-cap paths); explicit
      ``strict`` requires ``strict``; explicit ``statutory_lag`` accepts ``strict`` or
      ``statutory_lag`` (strictly rejecting ``none``).
    """
    mode = doc_filing_date_mode(doc, kind=kind, registry=registry)
    if kind == "financials":
        if pit_mode == "strict":
            return mode == "strict"
        return mode in ("strict", "statutory_lag")
    if kind == "shares":
        if pit_mode is None:
            return True
        if pit_mode == "strict":
            return mode == "strict"
        if pit_mode == "statutory_lag":
            return mode in ("strict", "statutory_lag")
    return True


def effective_pit_mode(
    kind: str,
    pit_mode: str | None,
    *,
    explicit_source: str | None = None,
) -> str | None:
    """Resolve effective PIT mode for a read/fetch/estimate request.

    - ``financials`` defaults to ``"strict"`` (unless an explicit ``source`` is given with no
      ``pitMode``, in which case both strict and statutory-lag declared sources are accepted).
    - ``shares`` preserves ``None`` when omitted so non-PIT shares (e.g. HK Yahoo) continue working
      for legacy market-cap callers, while explicit ``"strict"``/``"statutory_lag"`` enforces PIT.
    """
    if kind == "financials":
        if explicit_source is not None and pit_mode is None:
            return None
        return pit_mode or "strict"
    if kind == "shares":
        return pit_mode
    return None


def _mode_rank_pref(mode: str, pit_mode: str | None) -> int:
    if pit_mode == "statutory_lag":
        return 0 if mode == "statutory_lag" else (1 if mode == "strict" else 2)
    return 0 if mode == "strict" else (1 if mode == "statutory_lag" else 2)


def build_venue_source_ranks(
    market: Any,
    venues: set[str],
    kind: str,
    pit_mode: str | None,
) -> dict[tuple[str, str], tuple[int, ...]]:
    """Build declaration-driven ``(venue, sourceId) -> sort_tuple`` map without hardcoding source IDs.

    Live usable sources use ``registry.rank`` order (tier 0). Disabled/unconfigured registered
    sources fall back to their declared descriptor/coverage attributes (tier 1).
    """
    ranks: dict[tuple[str, str], tuple[int, ...]] = {}
    registry = getattr(market, "registry", None)
    if registry is None:
        return ranks

    for venue in venues:
        probe = {"identityVersion": 2, "venueId": venue, "assetClass": "equity", "marketType": "spot"}
        usable_ranked = registry.rank(probe, kind, history=False, pit_mode=pit_mode)
        for pos, (sid, _row) in enumerate(usable_ranked):
            ranks[(venue, sid)] = (0, pos)

        all_ranked = registry.rank(probe, kind, history=False, pit_mode=pit_mode, include_unusable=True)
        for pos, (sid, _row) in enumerate(all_ranked):
            ranks.setdefault((venue, sid), (1, pos))
    return ranks


def stored_source_rank_key(
    market: Any,
    venue: str,
    source_id: str | None,
    kind: str,
    pit_mode: str | None,
    *,
    rank_map: dict[tuple[str, str], tuple[int, ...]] | None = None,
    doc: dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    """Declaration-based sort key for choosing among stored multi-source documents (lower is better)."""
    sid = str(source_id or "")
    if rank_map is not None and (venue, sid) in rank_map:
        return (*rank_map[(venue, sid)], sid)

    registry = getattr(market, "registry", None)
    if registry is not None and sid in registry.entries:
        entry = registry.entries[sid]
        paid_tier = 0 if registry.is_paid_tier(entry) else 1
        cov = entry.coverage or (entry.descriptor.get("withKey") or {})
        cov_row = next((r for r in (cov.get("rows") or ()) if r.get("kind") == kind), None) or {}
        comp_rank = 1 if cov_row.get("completeness") == "partial" else 0
        mode = filing_mode_from_flags(bool(cov_row.get("pointInTime")), bool(cov_row.get("statutoryLag")))
        return (2, paid_tier, comp_rank, _mode_rank_pref(mode, pit_mode), sid)

    doc_mode = doc_filing_date_mode(doc, kind=kind, registry=registry) if doc is not None else "none"
    return (3, 0, 0, _mode_rank_pref(doc_mode, pit_mode), sid)


def row_scope_of(row: dict[str, Any]) -> str:
    explicit = row.get("scope")
    if explicit in _VALID_SCOPES:
        return str(explicit)
    return "standard" if str(row.get("metric") or "") in STANDARD_STORED_SET else "raw"


def split_financials_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition financial rows into ``(standard_rows, raw_rows)`` for layered storage."""
    standard_rows: list[dict[str, Any]] = []
    raw_rows: list[dict[str, Any]] = []
    for item in rows:
        scope = row_scope_of(item)
        if scope == "standard":
            standard_rows.append(item)
        else:
            raw_rows.append(item)
    return standard_rows, raw_rows


def raw_rows_digest(raw_rows: list[dict[str, Any]]) -> str | None:
    """Stable SHA-256 digest of ``raw_rows`` for zero-I/O unchanged-document checks."""
    if not raw_rows:
        return None
    blob = json.dumps(raw_rows, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def prepare_financials_write(
    document: dict[str, Any],
    *,
    source_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Split a financials document into ``(slim_main_doc, raw_sidecar_doc_or_None)``.

    Main doc holds ONLY ``scope == "standard"`` rows plus compact metadata (including optional
    ``epsQuarterBase`` and ``rawHash``). Sidecar doc holds ``scope == "raw"`` / ``raw:*`` rows
    written to ``research/financials_raw/<key>.json`` and is never cached in memory.
    """
    all_rows = list(document.get("rows") or ())
    is_canonical = bool(document.get("canonicalVersion"))
    if is_canonical:
        standard_rows, raw_rows = split_financials_rows(all_rows)
    else:
        standard_rows = []
        raw_rows = []
        for item in all_rows:
            raw_met = str(item.get("metric") or "")
            if item.get("scope") == "raw" or raw_met.startswith("raw:"):
                raw_rows.append(item)
            else:
                standard_rows.append(item)
    src = source_id or document.get("source")
    raw_hash = raw_rows_digest(raw_rows)
    main_doc: dict[str, Any] = {
        **document,
        "rows": standard_rows,
    }
    if src is not None:
        main_doc["source"] = src
    if raw_hash is not None:
        main_doc["rawHash"] = raw_hash
        main_doc["rawRowCount"] = len(raw_rows)
    else:
        main_doc.pop("rawHash", None)
        main_doc.pop("rawRowCount", None)
    main_doc.setdefault("revision", 1)
    main_doc.setdefault("fetchedAt", now_ns())

    if raw_rows:
        raw_doc: dict[str, Any] | None = {
            "source": src,
            "fetchedAt": main_doc["fetchedAt"],
            "revision": main_doc["revision"],
            "rows": raw_rows,
        }
    else:
        raw_doc = None
    return main_doc, raw_doc


def recompute_eps_yoy_rows(
    doc: dict[str, Any],
    *,
    market: Any,
    instrument_id: str,
    tz_name: str,
) -> list[dict[str, Any]] | None:
    """Recompute split-adjusted ``eps_yoy`` rows from ``doc['epsQuarterBase']`` and local splits.

    Returns ``None`` when the document carries no ``epsQuarterBase`` (legacy/stub docs or sources
    without single-quarter EPS base keep their stored ``eps_yoy`` rows untouched).
    """
    raw_base = doc.get("epsQuarterBase")
    if not raw_base:
        return None
    splits = local_splits(market, instrument_id, tz_name)
    base_pts = decode_eps_quarter_base(raw_base, tz_name=tz_name, splits=splits)
    if not base_pts:
        return []
    period_kind = "FY" if str(doc.get("reportingCadence") or "quarterly") == "annual" else "FQ"
    yoy_pts = compute_yoy_series(
        base_pts,
        period_kind=period_kind,
        require_positive_prior=True,
        splits=splits,
        tz_name=tz_name,
    )
    return derived_points_to_rows("eps_yoy", yoy_pts, tz_name, scope="standard")


def apply_recomputed_eps_yoy(
    rows: list[dict[str, Any]],
    doc: dict[str, Any],
    *,
    market: Any,
    instrument_id: str,
    tz_name: str,
) -> list[dict[str, Any]]:
    """Replace ``eps_yoy`` rows with freshly split-adjusted rows when ``doc`` has ``epsQuarterBase``."""
    recomputed = recompute_eps_yoy_rows(doc, market=market, instrument_id=instrument_id, tz_name=tz_name)
    if recomputed is None:
        return rows
    kept = [r for r in rows if r.get("metric") != "eps_yoy"]
    kept.extend(recomputed)
    return kept


def validate_research_rows(
    kind: str,
    rows: Any,
    *,
    source_id: str | None = None,
    strict_columns: bool = True,
) -> list[dict]:
    """Validate research rows against ``COLUMNS[kind]`` and canonical ``knownAt`` nanosecond strings."""
    allowed_tuple = _WEIGHT_COLUMNS if kind == "weights" else COLUMNS.get(kind)
    if allowed_tuple is None:
        raise MarketError("invalid_input", t("{name} is not a research kind", name=kind), source_id=source_id)
    if not isinstance(rows, list):
        raise MarketError("source_unavailable", t("Source returned an invalid research payload"), source_id=source_id)
    allowed = set(allowed_tuple)
    required = _REQUIRED_FIELDS.get(kind, ("knownAt",))
    validated: list[dict] = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise MarketError(
                "source_unavailable",
                t("Research {kind} row must be an object", kind=kind),
                source_id=source_id,
            )
        if strict_columns:
            unknown = [col for col in raw if col not in allowed]
            if unknown:
                raise MarketError(
                    "source_unavailable",
                    t(
                        "Research {kind} row has unexpected columns: {columns}",
                        kind=kind,
                        columns=", ".join(sorted(unknown)),
                    ),
                    source_id=source_id,
                )
        for field in required:
            if field not in raw or raw[field] is None:
                raise MarketError(
                    "source_unavailable",
                    t("Research {kind} row is missing required field {field}", kind=kind, field=field),
                    source_id=source_id,
                )
            if field in _NONEMPTY_STR_FIELDS and (not isinstance(raw[field], str) or not raw[field].strip()):
                raise MarketError(
                    "source_unavailable",
                    t("Research {kind} row has invalid field {field}", kind=kind, field=field),
                    source_id=source_id,
                )
        if kind == "st" and not isinstance(raw["isST"], bool):
            raise MarketError(
                "source_unavailable",
                t("Research {kind} row has invalid field {field}", kind=kind, field="isST"),
                source_id=source_id,
            )
        if kind == "financials" and "scope" in raw and raw["scope"] is not None:
            if raw["scope"] not in _VALID_SCOPES:
                raise MarketError(
                    "source_unavailable",
                    t("Research {kind} row has invalid field {field}", kind=kind, field="scope"),
                    source_id=source_id,
                )
        for field in _TIMESTAMP_FIELDS:
            if field in raw and raw[field] is not None:
                val = raw[field]
                if not isinstance(val, str) or not _CANONICAL_NS_RE.fullmatch(val):
                    raise MarketError(
                        "source_unavailable",
                        t("Research {kind} row has invalid timestamp field {field}", kind=kind, field=field),
                        source_id=source_id,
                    )
        clean = dict(raw)
        if kind in ("classification", "members"):
            clean.setdefault("from", None)
            clean.setdefault("until", None)
        if kind == "financials":
            clean.setdefault("scope", "standard" if clean["metric"] in STANDARD_STORED_SET else "raw")
        validated.append(clean)
    return validated
