"""Single source of truth for Market historical download, live recording, and mixed-selection capabilities.

All capability discovery is driven directly by enabled, usable sources' ``describe()`` coverage
declarations and ``routing.Registry.rank()``. No module or frontend should hardcode timeframes,
guess perpetuals by list-name regex, or fabricate a blind 5-market union for mixed selections.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from talyx_sdk.i18n import mark, t

from vocabulary.identity import timeframe_nanoseconds

from . import bars, calendars
from .common import DAY_NS, NS, now_ns
from .routing import _in_scope, period_start

_CRYPTO_MT_ALIASES: dict[str, tuple[str, ...]] = {
    "spot": ("spot",),
    "swap": ("swap", "perpetual"),
    "perpetual": ("swap", "perpetual"),
    "perp": ("swap", "perpetual"),
    "future": ("future", "futures"),
    "futures": ("future", "futures"),
    "option": ("option",),
}


def parse_crypto_scope(market_spec: str) -> tuple[bool, str | None, tuple[str, ...] | None]:
    """Parse ``crypto``, ``crypto:<marketType>``, ``crypto:<venue>``, or ``crypto:<venue>:<marketType>``.

    Returns ``(is_crypto, venue_id_or_None, market_types_tuple_or_None)``.
    """
    text = str(market_spec or "").strip()
    low = text.lower()
    if low == "crypto":
        return True, None, None
    if not low.startswith("crypto:"):
        return False, None, None
    parts = text.split(":")
    second = parts[1].strip() if len(parts) >= 2 else ""
    third = parts[2].strip() if len(parts) >= 3 else ""
    if len(parts) == 2 and second.lower() in _CRYPTO_MT_ALIASES:
        return True, None, _CRYPTO_MT_ALIASES[second.lower()]
    mt_tuple = _CRYPTO_MT_ALIASES.get(third.lower(), (third.lower(),)) if third else None
    return True, (second or None), mt_tuple


COMMON_BAR_TIMEFRAMES: tuple[tuple[str, str], ...] = (
    ("1d", mark("Daily")),
    ("4h", mark("4 hours")),
    ("1h", mark("1 hour")),
    ("30m", mark("30 minutes")),
    ("15m", mark("15 minutes")),
    ("5m", mark("5 minutes")),
    ("1m", mark("1 minute")),
)

GROUP_ORDER: tuple[tuple[str, str], ...] = (
    ("bars", mark("Market bars")),
    ("orderflow", mark("Order flow & high-frequency")),
    ("derivatives", mark("Derivatives")),
    ("fundamentals", mark("Fundamentals & research")),
)

ORDERFLOW_SPECS: tuple[tuple[str, str], ...] = (
    ("trades", mark("Trades")),
    ("quotes", mark("Quotes")),
    ("order_book", mark("Order-book snapshots")),
)

DERIVATIVE_SPECS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("funding_rate", mark("Funding"), frozenset({"swap", "perpetual"})),
    ("open_interest", mark("Open interest"), frozenset({"swap", "perpetual", "future", "futures", "option"})),
    ("long_short_account_ratio", mark("Long/short account ratio"), frozenset({"swap", "perpetual", "future", "futures"})),
    ("top_trader_account_ratio", mark("Top trader account ratio"), frozenset({"swap", "perpetual", "future", "futures"})),
    ("top_trader_position_ratio", mark("Top trader position ratio"), frozenset({"swap", "perpetual", "future", "futures"})),
    ("taker_volume", mark("Taker buy/sell volume"), frozenset({"swap", "perpetual", "future", "futures"})),
    ("option_metrics", mark("Option metrics"), frozenset({"option"})),
)

FUNDAMENTAL_SPECS: tuple[tuple[str, str], ...] = (
    ("actions", mark("Corporate actions")),
    ("financials", mark("Financials")),
    ("earnings_dates", mark("Earnings dates")),
    ("classification", mark("Classification")),
    ("shares", mark("Shares")),
    ("st", mark("ST status")),
    ("dragon_tiger", mark("Dragon-Tiger list")),
    ("margin", mark("Margin trading")),
)

INDEX_EXCLUDED_KINDS: frozenset[str] = frozenset({
    "actions",
    "financials",
    "earnings_dates",
    "classification",
    "shares",
    "st",
    "dragon_tiger",
    "margin",
})

ETF_EXCLUDED_KINDS: frozenset[str] = frozenset({
    "financials",
    "earnings_dates",
    "shares",
    "st",
    "dragon_tiger",
    "margin",
})

CRYPTO_MARKET_TYPES: tuple[str, ...] = ("spot", "swap", "future", "option")

_MARKET_DEFAULT_CALENDARS: dict[str, str] = {
    "CN": "XSHG",
    "US": "XNYS",
    "HK": "XHKG",
    "TW": "XTAI",
    "FX": calendars.FX_24_5,
}


def _source_label(market, source_id: str) -> str:
    ref = market.source_ref(source_id)
    name = ref["name"] if ref else source_id
    return t(name)


def depth_info(period: dict | None, now: int, *, price_basis: str = "last") -> tuple[str | None, int | None, int | None]:
    """Return ``(human_label, max_days, earliest_ns)`` for a declared period."""
    if period is None:
        return None, None, None
    earliest = max(period_start(period, price_basis, now), 0)
    span_days = max(1, int((now - earliest) // DAY_NS))
    if span_days <= 400:
        return t("{days} days", days=span_days), span_days, earliest
    year = datetime.fromtimestamp(earliest // NS, UTC).year
    return t("since {year}", year=year), None, earliest


def _mt5_allows_real_trades(market, instrument: dict[str, Any]) -> bool:
    """True only when MT5 symbol spec indicates real exchange trades (``chartMode == 1``)."""
    venue = str(instrument.get("venueId") or "")
    if not venue.lower().startswith("mt5:"):
        return True
    entry = market.registry.entries.get("mt5")
    if entry is None:
        return False
    source = entry.source
    fn = getattr(source, "supports_real_trades", None)
    if not callable(fn):
        return False
    server = venue.split(":", 1)[1] if ":" in venue else None
    if server == "*":
        server = None
    symbol = str(instrument.get("nativeId") or instrument.get("symbol") or "").strip()
    if symbol:
        return bool(fn(server, symbol))
    # Whole-server probe: prefer cached_specs() so disk-cached specs load offline before describe() runs.
    target_srv = server or (getattr(source, "_state", None) or {}).get("server")
    if not target_srv:
        return False
    cached_fn = getattr(source, "cached_specs", None)
    if callable(cached_fn):
        doc = cached_fn(target_srv)
    else:
        specs_map = getattr(source, "_specs", None) or {}
        doc = specs_map.get(target_srv)
    if not isinstance(doc, dict):
        return False
    return any(int((sym_spec or {}).get("chartMode") or 0) == 1 for sym_spec in (doc.get("symbols") or {}).values())


def supports_delisted(market, probes: list[dict[str, Any]]) -> bool:
    """True iff at least one enabled, usable source matching any probe declares ``delisted=True``."""
    registry = market.registry
    for entry in registry.entries.values():
        if not registry.usable(entry) or not entry.coverage:
            continue
        for cov_row in (entry.coverage.get("rows") or ()):
            if not cov_row.get("delisted"):
                continue
            if cov_row.get("kind") not in ("bars", "listings"):
                continue
            scope = cov_row.get("scope") or {}
            if any(_in_scope(scope, probe) for probe in probes):
                return True
    return False


def probe_bars_capability(
    market,
    probe: dict[str, Any],
    tf: str,
    cal_id: str,
    now: int,
    *,
    price_basis: str = "last",
) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    """Mirror ``Data.plan`` so we only advertise bar timeframes an enabled source can actually serve."""
    registry = market.registry
    intraday = bars.is_intraday(tf)
    if not intraday:
        ranked = registry.rank(probe, "bars", "1d", history=True)
        for sid, cov_row in ranked:
            bases = cov_row.get("priceBases") or ["last"]
            if price_basis not in bases:
                continue
            period = next(
                (p for p in registry.periods(sid, probe, "bars") if p["timeframe"] == "1d"),
                None,
            )
            if period is not None:
                return sid, period, cov_row
        if calendars.canonical(cal_id) != calendars.CONTINUOUS:
            return None
    ranked = registry.rank(probe, "bars", tf if intraday else "1m", history=True)
    for sid, cov_row in ranked:
        bases = cov_row.get("priceBases") or ["last"]
        if price_basis not in bases:
            continue
        dividing = [
            p for p in registry.periods(sid, probe, "bars")
            if bars.is_intraday(p["timeframe"]) and bars.divides(p["timeframe"], tf, cal_id)
        ]
        if not dividing:
            continue
        best = min(dividing, key=lambda p: period_start(p, price_basis, now))
        return sid, best, cov_row
    return None


def annotate_fine_coverage(
    bar_items: list[dict[str, Any]],
    cal_id: str,
    *,
    start_ns: int | None = None,
) -> list[dict[str, Any]]:
    """Mark coarse bar items with ``coveredBy`` ONLY when a finer timeframe's actual depth covers it.

    When ``start_ns`` is given, the finer timeframe must reach at least ``start_ns``; otherwise
    it must reach at least as far back as the coarse timeframe's own ``earliestNs``.
    """
    parsed = [
        (
            item,
            item["fetchKind"]["timeframe"],
            timeframe_nanoseconds(item["fetchKind"]["timeframe"]) or DAY_NS,
            item.get("earliestNs"),
        )
        for item in bar_items
    ]
    out: list[dict[str, Any]] = []
    for item, tf, step_ns, earliest_ns in parsed:
        required_start = start_ns if start_ns is not None else earliest_ns
        covered_by: str | None = None
        if bars.is_intraday(tf) and required_start is not None:
            covering_finer = [
                (fine_step, fine_tf)
                for _f_item, fine_tf, fine_step, fine_earliest in parsed
                if bars.is_intraday(fine_tf)
                and fine_step < step_ns
                and fine_earliest is not None
                and fine_earliest <= required_start
                and bars.divides(fine_tf, tf, cal_id)
            ]
            if covering_finer:
                # Prefer the coarsest covering fine period (or finest — pick finest that covers so 1m wins cleanly).
                covering_finer.sort(key=lambda pair: pair[0])
                covered_by = covering_finer[0][1]
        out.append({**item, "coveredBy": covered_by})
    return out


def _collect_bar_price_bases(market, probes: list[dict[str, Any]]) -> list[str]:
    registry = market.registry
    found: list[str] = []
    for probe in probes:
        for _sid, cov_row in registry.rank(probe, "bars", "1d", history=True) + registry.rank(probe, "bars", "1m", history=True):
            for basis in (cov_row.get("priceBases") or ["last"]):
                if basis not in found:
                    found.append(basis)
    return found or ["last"]


def _extra_kind_allowed(probe: dict[str, Any], kind_name: str, group: str) -> bool:
    is_crypto = probe.get("identityVersion") == 1 or str(probe.get("assetClass") or "").lower() == "crypto"
    ac = str(probe.get("assetClass") or "").lower()
    mt = str(probe.get("marketType") or "").lower()
    if group == "derivatives":
        if not is_crypto:
            return False
        allowed_mts = next((mts for k, _lbl, mts in DERIVATIVE_SPECS if k == kind_name), frozenset())
        return mt in allowed_mts
    if group == "fundamentals":
        if is_crypto:
            return False
        if ac == "index" and kind_name in INDEX_EXCLUDED_KINDS:
            return False
        if ac == "fund" and kind_name in ETF_EXCLUDED_KINDS:
            return False
        venue = str(probe.get("venueId") or "").upper()
        if venue not in ("CN", "US", "HK", "TW"):
            return False
        if kind_name in ("dragon_tiger", "margin", "st") and venue != "CN":
            return False
        return True
    return True


def capabilities_for_probes(
    market,
    probes: list[tuple[dict[str, Any], str]],
    *,
    now: int | None = None,
    start_ns: int | None = None,
    allow_order_book_record: bool | None = None,
) -> dict[str, Any]:
    """Compute canonical grouped capabilities for a homogeneous probe set."""
    if not probes:
        return {
            "downloadKinds": [],
            "groups": [],
            "recordKinds": [],
            "priceBases": ["last"],
            "supportsDelisted": False,
        }
    now = now_ns() if now is None else now
    registry = market.registry
    primary_probe, primary_cal = probes[0]
    probe_dicts = [p for p, _ in probes]
    is_crypto = primary_probe.get("identityVersion") == 1 or str(primary_probe.get("assetClass") or "").lower() == "crypto"
    venue_id = str(primary_probe.get("venueId") or "")
    if allow_order_book_record is None:
        allow_order_book_record = bool(is_crypto) and venue_id.upper() != "CN"

    price_bases = _collect_bar_price_bases(market, probe_dicts)

    # 1. Market bars across all 7 common timeframes
    bar_items: list[dict[str, Any]] = []
    for tf, label_key in COMMON_BAR_TIMEFRAMES:
        matched: tuple[str, dict[str, Any], dict[str, Any]] | None = None
        for probe, cal_id in probes:
            matched = probe_bars_capability(market, probe, tf, cal_id, now)
            if matched is not None:
                break
        if matched is None:
            for basis in price_bases:
                if basis == "last":
                    continue
                for probe, cal_id in probes:
                    matched = probe_bars_capability(market, probe, tf, cal_id, now, price_basis=basis)
                    if matched is not None:
                        break
                if matched is not None:
                    break
        if matched is None:
            continue
        sid, period, _cov_row = matched
        supported_bases = [
            b for b in price_bases
            if any(probe_bars_capability(market, p, tf, c_id, now, price_basis=b) is not None for p, c_id in probes)
        ] or ["last"]
        entry = registry.entries.get(sid)
        depth_label, max_days, earliest_ns = depth_info(period, now)
        bar_items.append({
            "id": f"bars:{tf}",
            "group": "bars",
            "fetchKind": {"kind": "bars", "timeframe": tf},
            "label": t(label_key),
            "sourceId": sid,
            "sourceName": _source_label(market, sid),
            "depthLabel": depth_label or "",
            "maxDays": max_days,
            "earliestNs": earliest_ns,
            "paid": bool(entry and entry.descriptor.get("paid")),
            "usageBilled": bool(entry and getattr(entry.source, "usage_billed", False)),
            "priceBases": supported_bases,
        })
    bar_items = annotate_fine_coverage(bar_items, primary_cal, start_ns=start_ns)

    # 2. Orderflow, derivatives, fundamentals
    extra_items: list[dict[str, Any]] = []
    candidate_specs: list[tuple[str, str, str, bool, bool]] = []
    for k, lbl in ORDERFLOW_SPECS:
        candidate_specs.append((k, lbl, "orderflow", True, True))
    for k, lbl, _mts in DERIVATIVE_SPECS:
        candidate_specs.append((k, lbl, "derivatives", True, True))
    for k, lbl in FUNDAMENTAL_SPECS:
        candidate_specs.append((k, lbl, "fundamentals", False, False))

    for kind_name, label_key, group, require_periods, history_only in candidate_specs:
        if not any(_extra_kind_allowed(p, kind_name, group) for p in probe_dicts):
            continue
        chosen: tuple[str, dict[str, Any]] | None = None
        for probe, _cal_id in probes:
            if not _extra_kind_allowed(probe, kind_name, group):
                continue
            if kind_name == "trades" and not _mt5_allows_real_trades(market, probe):
                continue
            ranked = registry.rank(
                probe,
                kind_name,
                "1m" if kind_name == "order_book" else None,
                history=history_only,
            )
            for sid, cov_row in ranked:
                # CN Tencent intraday trades are live/same-day only — NEVER offer in historical downloads!
                if kind_name == "trades" and sid == "tencent":
                    continue
                periods = cov_row.get("periods") or []
                if require_periods and not periods:
                    continue
                if kind_name == "trades" and periods:
                    first_depth = str(periods[0].get("depth") or "")
                    if first_depth == "P1D" and not periods[0].get("archives"):
                        continue
                chosen = (sid, cov_row)
                break
            if chosen is not None:
                break
        if chosen is None:
            continue
        sid, cov_row = chosen
        entry = registry.entries.get(sid)
        periods = cov_row.get("periods") or []
        best_period = min(periods, key=lambda p: period_start(p, "last", now)) if periods else None
        if sid == "tardis" and entry is not None and not getattr(entry.source, "key_configured", False):
            depth_label, max_days, earliest_ns = t("1st of month"), None, None
        else:
            depth_label, max_days, earliest_ns = depth_info(best_period, now)
        extra_items.append({
            "id": kind_name,
            "group": group,
            "fetchKind": {"kind": kind_name},
            "label": t(label_key),
            "sourceId": sid,
            "sourceName": _source_label(market, sid),
            "depthLabel": depth_label or "",
            "maxDays": max_days,
            "earliestNs": earliest_ns,
            "paid": bool(entry and entry.descriptor.get("paid")),
            "usageBilled": bool(entry and getattr(entry.source, "usage_billed", False)),
        })

    download_kinds = [*bar_items, *extra_items]

    # Build the 4 grouped blocks (hide empty groups)
    groups: list[dict[str, Any]] = []
    for gid, g_label in GROUP_ORDER:
        items = [item for item in download_kinds if item["group"] == gid]
        if items:
            group_obj: dict[str, Any] = {"id": gid, "label": t(g_label), "items": items}
            if gid == "bars":
                group_obj["priceBases"] = price_bases
            groups.append(group_obj)

    # 3. Live recording kinds (Trades, and Order-book snapshots where supported — NEVER for CN!)
    record_kinds: list[dict[str, Any]] = []
    for rec_kind, label_key in (("trades", mark("Trades")), ("order_book", mark("Order-book snapshots"))):
        if rec_kind == "order_book" and (not allow_order_book_record or venue_id.upper() == "CN"):
            continue
        rec_sid: str | None = None
        for probe, _cal_id in probes:
            if rec_kind == "trades" and not _mt5_allows_real_trades(market, probe):
                continue
            ranked = registry.rank(probe, rec_kind, None, history=False)
            for sid, cov_row in ranked:
                if cov_row.get("live") in ("realtime", "delayed"):
                    rec_sid = sid
                    break
            if rec_sid is not None:
                break
        if rec_sid is None:
            continue
        src_name = _source_label(market, rec_sid)
        note = f"{t('once a minute')} · {src_name}" if rec_kind == "order_book" else src_name
        record_kinds.append({
            "id": rec_kind,
            "label": t(label_key),
            "sourceId": rec_sid,
            "sourceName": src_name,
            "note": note,
        })

    return {
        "downloadKinds": download_kinds,
        "groups": groups,
        "recordKinds": record_kinds,
        "priceBases": price_bases,
        "supportsDelisted": supports_delisted(market, probe_dicts),
    }


def _instrument_calendar(instrument: dict[str, Any]) -> str:
    cal = instrument.get("calendarId")
    if cal:
        return str(cal)
    venue = str(instrument.get("venueId") or "")
    if venue in _MARKET_DEFAULT_CALENDARS:
        return _MARKET_DEFAULT_CALENDARS[venue]
    if venue.lower().startswith("mt5:"):
        return calendars.FX_24_5
    return "24_7"


def capabilities_for_instrument(
    market,
    instrument: dict[str, Any],
    *,
    now: int | None = None,
    start_ns: int | None = None,
) -> dict[str, Any]:
    """Canonical capabilities for a single real instrument."""
    cal_id = _instrument_calendar(instrument)
    is_crypto = instrument.get("identityVersion") == 1 or str(instrument.get("assetClass") or "").lower() == "crypto"
    allow_ob = bool(is_crypto) and str(instrument.get("venueId") or "").upper() != "CN"
    return capabilities_for_probes(
        market,
        [(instrument, cal_id)],
        now=now,
        start_ns=start_ns,
        allow_order_book_record=allow_ob,
    )


def _bucket_key(market, inst: dict[str, Any]) -> tuple[Any, ...]:
    venue = str(inst.get("venueId") or "")
    mt = str(inst.get("marketType") or "").lower()
    if mt == "perpetual":
        mt = "swap"
    ac = str(inst.get("assetClass") or "").lower()
    cal = _instrument_calendar(inst)
    is_delisted = bool(inst.get("delistedAt") or inst.get("active") is False)
    mt5_trades = _mt5_allows_real_trades(market, inst) if venue.lower().startswith("mt5:") else None
    return (inst.get("identityVersion"), venue, ac, mt, cal, is_delisted, mt5_trades)


def _bucket_scope_tag(instruments: list[dict[str, Any]]) -> str:
    """Short localized label summarizing a subset of instruments for Scheme A mixed-selection display."""
    n = len(instruments)
    if n == 0:
        return ""
    venues = {str(i.get("venueId") or "") for i in instruments}
    mts = {
        "swap" if str(i.get("marketType") or "").lower() in ("swap", "perpetual")
        else str(i.get("marketType") or "").lower()
        for i in instruments
    }
    acs = {str(i.get("assetClass") or "").lower() for i in instruments}
    is_crypto = all(i.get("identityVersion") == 1 or str(i.get("assetClass") or "").lower() == "crypto" for i in instruments)
    if is_crypto:
        if mts == {"swap"}:
            return t("{n} perpetuals", n=n)
        if mts == {"spot"}:
            return t("{n} crypto spot", n=n)
        if mts == {"future"}:
            return t("{n} futures", n=n)
        if mts == {"option"}:
            return t("{n} options", n=n)
        return t("{n} crypto", n=n)
    if venues == {"US"}:
        return t("{n} US stocks", n=n) if acs <= {"equity", "fund"} else t("{n} US", n=n)
    if venues == {"CN"}:
        return t("{n} A-shares", n=n)
    if venues == {"HK"}:
        return t("{n} HK stocks", n=n)
    if venues == {"TW"}:
        return t("{n} TW stocks", n=n)
    if venues == {"FX"}:
        return t("{n} FX", n=n)
    if all(v.lower().startswith("mt5:") for v in venues):
        return t("{n} MT5", n=n)
    return t("{n} symbols", n=n)


def capabilities_for_instruments(
    market,
    instruments: list[dict[str, Any]],
    *,
    now: int | None = None,
    start_ns: int | None = None,
) -> dict[str, Any]:
    """Scheme A capabilities for any single-market or mixed-market list of instruments.

    Every option carries ``applicableCount`` / ``totalCount`` / ``scopeLabel`` so mixed lists
    (e.g. 5 US stocks + 3 crypto perpetuals) display each side's capabilities clearly without crosstalk.
    """
    total = len(instruments)
    if total == 0:
        return {
            "downloadKinds": [],
            "groups": [],
            "recordKinds": [],
            "priceBases": ["last"],
            "priceBasisCounts": {},
            "supportsDelisted": False,
            "totalCount": 0,
            "mixed": False,
        }
    now = now_ns() if now is None else now
    buckets: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for inst in instruments:
        buckets.setdefault(_bucket_key(market, inst), []).append(inst)

    bucket_caps: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []
    for members in buckets.values():
        caps = capabilities_for_instrument(market, members[0], now=now, start_ns=start_ns)
        bucket_caps.append((members, caps))

    dl_merged: dict[str, dict[str, Any]] = {}
    dl_members: dict[str, list[dict[str, Any]]] = {}
    rec_merged: dict[str, dict[str, Any]] = {}
    rec_members: dict[str, list[dict[str, Any]]] = {}
    basis_members: dict[str, list[dict[str, Any]]] = {}
    any_delisted = False

    def _paid_sources(cap_item: dict[str, Any]) -> list[str]:
        if cap_item.get("paidSources"):
            return [str(s) for s in cap_item["paidSources"] if s]
        if (cap_item.get("usageBilled") or cap_item.get("paid")) and cap_item.get("sourceName"):
            return [str(cap_item["sourceName"])]
        return []

    for members, caps in bucket_caps:
        any_delisted = any_delisted or bool(caps.get("supportsDelisted"))
        for basis in caps.get("priceBases") or ["last"]:
            basis_members.setdefault(basis, []).extend(members)
        for item in caps.get("downloadKinds") or []:
            iid = item["id"]
            dl_members.setdefault(iid, []).extend(members)
            if iid not in dl_merged:
                entry_copy = dict(item)
                p_sources = _paid_sources(item)
                if p_sources:
                    entry_copy["paidSources"] = p_sources
                src_name = str(item.get("sourceName") or "").strip()
                entry_copy["_sourceNames"] = [src_name] if src_name else []
                dl_merged[iid] = entry_copy
            else:
                existing = dl_merged[iid]
                existing["paid"] = bool(existing.get("paid") or item.get("paid"))
                existing["usageBilled"] = bool(existing.get("usageBilled") or item.get("usageBilled"))
                merged_paid = list(dict.fromkeys([*_paid_sources(existing), *_paid_sources(item)]))
                if merged_paid:
                    existing["paidSources"] = merged_paid
                src_name = str(item.get("sourceName") or "").strip()
                names = list(existing.get("_sourceNames") or [])
                if src_name and src_name not in names:
                    names.append(src_name)
                existing["_sourceNames"] = names
                if names:
                    existing["sourceName"] = ", ".join(names)
                # Keep earliest depth and aggregate coveredBy only if ALL matching buckets are covered.
                if existing.get("coveredBy") != item.get("coveredBy"):
                    existing["coveredBy"] = None
                if item.get("earliestNs") is not None and (
                    existing.get("earliestNs") is None or item["earliestNs"] < existing["earliestNs"]
                ):
                    existing["earliestNs"] = item["earliestNs"]
                    existing["depthLabel"] = item["depthLabel"]
                    existing["maxDays"] = item["maxDays"]
                if item.get("priceBases"):
                    merged_bases = list(dict.fromkeys([*(existing.get("priceBases") or []), *item["priceBases"]]))
                    existing["priceBases"] = merged_bases
        for rec_item in caps.get("recordKinds") or []:
            rid = rec_item["id"]
            rec_members.setdefault(rid, []).extend(members)
            if rid not in rec_merged:
                rec_merged[rid] = dict(rec_item)

    download_kinds: list[dict[str, Any]] = []
    for iid, item in dl_merged.items():
        matched = dl_members[iid]
        cnt = len(matched)
        clean_item = {k: v for k, v in item.items() if k != "_sourceNames"}
        entry = {
            **clean_item,
            "applicableCount": cnt,
            "totalCount": total,
            "scopeLabel": _bucket_scope_tag(matched) if cnt < total else None,
        }
        download_kinds.append(entry)

    record_kinds: list[dict[str, Any]] = []
    for rid, item in rec_merged.items():
        matched = rec_members[rid]
        cnt = len(matched)
        record_kinds.append({
            **item,
            "applicableCount": cnt,
            "totalCount": total,
            "scopeLabel": _bucket_scope_tag(matched) if cnt < total else None,
        })

    price_bases = list(basis_members.keys()) or ["last"]
    price_basis_counts = {basis: len(m) for basis, m in basis_members.items()}
    price_basis_labels = {
        basis: (_bucket_scope_tag(m) if len(m) < total else None)
        for basis, m in basis_members.items()
    }

    groups: list[dict[str, Any]] = []
    for gid, g_label in GROUP_ORDER:
        items = [item for item in download_kinds if item["group"] == gid]
        if items:
            group_obj: dict[str, Any] = {"id": gid, "label": t(g_label), "items": items}
            if gid == "bars":
                group_obj["priceBases"] = price_bases
                group_obj["priceBasisCounts"] = price_basis_counts
                group_obj["priceBasisLabels"] = price_basis_labels
            groups.append(group_obj)

    return {
        "downloadKinds": download_kinds,
        "groups": groups,
        "recordKinds": record_kinds,
        "priceBases": price_bases,
        "priceBasisCounts": price_basis_counts,
        "priceBasisLabels": price_basis_labels,
        "supportsDelisted": any_delisted,
        "totalCount": total,
        "mixed": len(buckets) > 1,
    }


def _matching_kind_item(caps: dict[str, Any], kind_ref: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(kind_ref.get("kind") or "")
    if kind == "bars":
        tf = str(kind_ref.get("timeframe") or "1d")
        basis = str(kind_ref.get("priceBasis") or "last")
        item = next((i for i in caps["downloadKinds"] if i["id"] == f"bars:{tf}"), None)
        if item is None or basis not in (item.get("priceBases") or ["last"]):
            return None
        return item
    return next((i for i in caps["downloadKinds"] if i["id"] == kind), None)


def _instrument_supports_kind(caps: dict[str, Any], kind_ref: dict[str, Any]) -> bool:
    return _matching_kind_item(caps, kind_ref) is not None


def split_fetch_batches(
    market,
    instruments: list[dict[str, Any]],
    requested_kinds: list[dict[str, Any]],
    *,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Split a mixed-market fetch selection into crosstalk-free ``{instruments, kinds}`` batches.

    Guarantees that e.g. US stocks never receive ``funding_rate``/``open_interest``/``ohlcv.mark``,
    crypto perpetuals never receive ``actions``/``financials``, MT5 FX CFDs never receive ``trades``,
    and usage-billed vs free series never conflate billing modes.
    """
    if not instruments or not requested_kinds:
        return []
    now = now_ns() if now is None else now
    caps_by_bucket: dict[tuple[Any, ...], dict[str, Any]] = {}
    grouped: dict[tuple[str, ...], tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}

    for inst in instruments:
        bk = _bucket_key(market, inst)
        caps = caps_by_bucket.get(bk)
        if caps is None:
            caps = capabilities_for_instrument(market, inst, now=now)
            caps_by_bucket[bk] = caps
        matched_items = [
            (k, item)
            for k in requested_kinds
            if (item := _matching_kind_item(caps, k)) is not None
        ]
        if not matched_items:
            continue
        for billed_flag in (0, 1):
            tier_items = [(k, item) for k, item in matched_items if (1 if item.get("usageBilled") else 0) == billed_flag]
            if not tier_items:
                continue
            tier_kinds = [k for k, _item in tier_items]
            sig = tuple(
                f"{k.get('kind')}:{k.get('timeframe') or ''}:{k.get('priceBasis') or 'last'}:{billed_flag}"
                for k in tier_kinds
            )
            if sig not in grouped:
                grouped[sig] = ([], tier_kinds)
            grouped[sig][0].append(inst)

    return [{"instruments": insts, "kinds": kinds} for insts, kinds in grouped.values()]


def build_market_capabilities(
    market,
    *,
    now: int | None = None,
    start_ns: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Build canonical per-market and per-venue capability map for Get Data & recording discovery."""
    from .sources.crypto import VENUES

    now = now_ns() if now is None else now
    caps: dict[str, dict[str, Any]] = {
        "cn": capabilities_for_probes(
            market,
            [({"identityVersion": 2, "venueId": "CN", "assetClass": "equity", "marketType": "spot"}, "XSHG")],
            now=now, start_ns=start_ns, allow_order_book_record=False,
        ),
        "us": capabilities_for_probes(
            market,
            [({"identityVersion": 2, "venueId": "US", "assetClass": "equity", "marketType": "spot"}, "XNYS")],
            now=now, start_ns=start_ns, allow_order_book_record=False,
        ),
        "hk": capabilities_for_probes(
            market,
            [({"identityVersion": 2, "venueId": "HK", "assetClass": "equity", "marketType": "spot"}, "XHKG")],
            now=now, start_ns=start_ns, allow_order_book_record=False,
        ),
        "tw": capabilities_for_probes(
            market,
            [({"identityVersion": 2, "venueId": "TW", "assetClass": "equity", "marketType": "spot"}, "XTAI")],
            now=now, start_ns=start_ns, allow_order_book_record=False,
        ),
        # FX probed BEFORE precious_metal so EURUSD/major FX pairs don't inherit precious-only depth.
        "fx": capabilities_for_probes(
            market,
            [
                ({"identityVersion": 2, "venueId": "FX", "assetClass": "fx", "marketType": "spot"}, calendars.FX_24_5),
                ({"identityVersion": 2, "venueId": "FX", "assetClass": "precious_metal", "marketType": "spot"}, calendars.FX_24_5),
            ],
            now=now, start_ns=start_ns, allow_order_book_record=False,
        ),
        "mt5": capabilities_for_probes(
            market,
            [({"identityVersion": 2, "venueId": "mt5:*", "assetClass": "fx", "marketType": "cfd"}, calendars.FX_24_5)],
            now=now, start_ns=start_ns, allow_order_book_record=False,
        ),
    }

    # Include any connected or discovered MT5 broker server specifically.
    mt5_entry = market.registry.entries.get("mt5")
    if mt5_entry is not None:
        server = (getattr(mt5_entry.source, "_state", None) or {}).get("server")
        if server:
            srv_key = f"mt5:{server}"
            caps[srv_key] = capabilities_for_probes(
                market,
                [({"identityVersion": 2, "venueId": srv_key, "assetClass": "fx", "marketType": "cfd"}, calendars.FX_24_5)],
                now=now, start_ns=start_ns, allow_order_book_record=False,
            )

    enabled_venues = [v for v in sorted(VENUES) if market.registry.enabled(v)]
    for venue_id in enabled_venues:
        for mt in CRYPTO_MARKET_TYPES:
            probe = {"identityVersion": 1, "venueId": venue_id, "assetClass": "crypto", "marketType": mt}
            caps[f"crypto:{venue_id}:{mt}"] = capabilities_for_probes(
                market, [(probe, "24_7")], now=now, start_ns=start_ns, allow_order_book_record=True,
            )
        caps[f"crypto:{venue_id}"] = caps[f"crypto:{venue_id}:swap"]

    default_crypto = next(
        (v for v in ("binance", "okx", "bybit") if v in enabled_venues),
        enabled_venues[0] if enabled_venues else None,
    )
    if default_crypto is not None:
        caps["crypto"] = caps[f"crypto:{default_crypto}:swap"]
        caps["crypto:spot"] = caps[f"crypto:{default_crypto}:spot"]
        caps["crypto:swap"] = caps[f"crypto:{default_crypto}:swap"]
        caps["crypto:future"] = caps[f"crypto:{default_crypto}:future"]
    else:
        empty_cap = {
            "downloadKinds": [],
            "groups": [],
            "recordKinds": [],
            "priceBases": ["last"],
            "supportsDelisted": False,
        }
        caps["crypto"] = dict(empty_cap)
        caps["crypto:spot"] = dict(empty_cap)
        caps["crypto:swap"] = dict(empty_cap)
        caps["crypto:future"] = dict(empty_cap)

    return caps
