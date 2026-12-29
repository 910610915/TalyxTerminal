"""Single source of truth for Market historical download, live recording, and mixed-selection capabilities.

All capability discovery is driven directly by enabled, usable sources' ``describe()`` coverage
declarations and ``routing.Registry.rank()``. No module or frontend should hardcode timeframes,
guess perpetuals by list-name regex, or fabricate a blind 5-market union for mixed selections.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from talyx_sdk.i18n import mark, t, tc

from vocabulary.identity import is_sub_minute_timeframe, timeframe_nanoseconds

from . import bars, calendars
from .common import DAY_NS, NS, MarketError, now_ns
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
    ("30s", mark("30 seconds")),
    ("15s", mark("15 seconds")),
    ("5s", mark("5 seconds")),
    ("1s", mark("1 second")),
)

_SUB_MINUTE_TFS: frozenset[str] = frozenset({"30s", "15s", "5s", "1s"})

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
    ("liquidations", mark("Liquidations"), frozenset({"swap", "perpetual", "future", "futures"})),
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


def _source_allows_historical(market, sid: str, instrument: dict[str, Any], kind: str) -> bool:
    entry = market.registry.entries.get(sid)
    return entry is None or entry.source.supports_historical_download(sid, instrument, kind)


def _source_allows_live_recording(market, sid: str, instrument: dict[str, Any], kind: str) -> bool:
    entry = market.registry.entries.get(sid)
    return entry is None or entry.source.supports_live_recording(sid, instrument, kind)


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
    """Delegate bar-timeframe probing to ``Planner`` so capability discovery matches ``Data.plan`` identically."""
    return market.data.planner.probe_bars(probe, tf, cal_id, now, price_basis=price_basis)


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
            is_sub_minute = step_ns < 60 * NS
            covering_finer = [
                (fine_step, fine_tf)
                for _f_item, fine_tf, fine_step, fine_earliest in parsed
                if bars.is_intraday(fine_tf)
                and (fine_step < 60 * NS) == is_sub_minute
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
        for tf in ("1d", "1m"):
            for basis in registry.price_bases(probe, "bars", tf, history=True):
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


def _probe_bar_capabilities(
    market,
    probes: list[tuple[dict[str, Any], str]],
    price_bases: list[str],
    now: int,
    primary_cal: str,
    start_ns: int | None,
) -> list[dict[str, Any]]:
    registry = market.registry
    bar_items: list[dict[str, Any]] = []
    for tf, label_key in COMMON_BAR_TIMEFRAMES:
        matched_basis = "last"
        matched = next(
            (m for probe, cal_id in probes if (m := probe_bars_capability(market, probe, tf, cal_id, now)) is not None),
            None,
        )
        if matched is None:
            for basis in price_bases:
                if basis == "last":
                    continue
                matched = next(
                    (
                        m
                        for probe, cal_id in probes
                        if (m := probe_bars_capability(market, probe, tf, cal_id, now, price_basis=basis)) is not None
                    ),
                    None,
                )
                if matched is not None:
                    matched_basis = basis
                    break
        if matched is None:
            continue
        sid, period, _cov_row = matched
        supported_bases = [
            b for b in price_bases
            if any(probe_bars_capability(market, p, tf, c_id, now, price_basis=b) is not None for p, c_id in probes)
        ] or ["last"]
        entry = registry.entries.get(sid)
        depth_label, max_days, earliest_ns = depth_info(period, now, price_basis=matched_basis)
        published_through = _archive_only_published_through(period, matched_basis, now)
        if published_through is not None and depth_label:
            pub_date = datetime.fromtimestamp(max(published_through - 1, 0) // NS, UTC).strftime("%Y-%m")
            depth_label = t("{depth} (monthly archive through {month})", depth=depth_label, month=pub_date)
        bar_entry: dict[str, Any] = {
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
            "usageBilled": bool(entry and registry.is_usage_billed(entry)),
            "priceBases": supported_bases,
        }
        if published_through is not None:
            bar_entry["publishedThrough"] = str(published_through)
        for meta_key in ("synthesizedFrom", "downloadBytesPerDay", "diskBytesPerDay"):
            if period.get(meta_key) is not None:
                bar_entry[meta_key] = period[meta_key]
        bar_items.append(bar_entry)
    return annotate_fine_coverage(bar_items, primary_cal, start_ns=start_ns)


def _match_extra_kind(
    market,
    probes: list[tuple[dict[str, Any], str]],
    kind_name: str,
    group: str,
    require_periods: bool,
    history_only: bool,
) -> tuple[str, dict[str, Any]] | None:
    registry = market.registry
    for probe, _cal_id in probes:
        if not _extra_kind_allowed(probe, kind_name, group):
            continue
        if kind_name in ("financials", "shares"):
            # Match default fetch routing (strict PIT first, then statutory_lag, then non-PIT shares fallback for HK).
            ranked = registry.rank(probe, kind_name, None, history=history_only, pit_mode="strict")
            if not ranked:
                ranked = registry.rank(probe, kind_name, None, history=history_only, pit_mode="statutory_lag")
            if not ranked and kind_name == "shares":
                ranked = registry.rank(probe, kind_name, None, history=history_only, pit_mode=None)
        else:
            ranked = registry.rank(
                probe,
                kind_name,
                "1m" if kind_name == "order_book" else None,
                history=history_only,
                granularity="any" if kind_name == "liquidations" else None,
            )
        for sid, cov_row in ranked:
            if not _source_allows_historical(market, sid, probe, kind_name):
                continue
            periods = cov_row.get("periods") or []
            if require_periods and not periods:
                continue
            if kind_name == "trades" and periods:
                first_depth = str(periods[0].get("depth") or "")
                if first_depth == "P1D" and not periods[0].get("archives"):
                    continue
            return sid, cov_row
    if kind_name == "financials":
        # Surface keyless free financials sources (e.g. SEC EDGAR awaiting contactEmail) so DataGet can
        # show the Fundamentals option alongside a quiet inline settings link.
        for probe, _cal_id in probes:
            if not _extra_kind_allowed(probe, kind_name, group):
                continue
            candidates = registry.rank(
                probe,
                kind_name,
                None,
                history=False,
                include_unusable=True,
                pit_mode="strict",
            )
            for sid, cov_row in candidates:
                entry = registry.entries.get(sid)
                if (
                    entry is not None
                    and registry.enabled(sid)
                    and entry.rejected is None
                    and entry.descriptor.get("credentials") == "none"
                    and not entry.descriptor.get("paid")
                ):
                    return sid, cov_row
    return None


def _probe_extra_capabilities(
    market,
    probes: list[tuple[dict[str, Any], str]],
    probe_dicts: list[dict[str, Any]],
    now: int,
) -> list[dict[str, Any]]:
    registry = market.registry
    candidate_specs: list[tuple[str, str, str, bool, bool]] = [
        *((k, lbl, "orderflow", True, True) for k, lbl in ORDERFLOW_SPECS),
        *((k, lbl, "derivatives", True, True) for k, lbl, _mts in DERIVATIVE_SPECS),
        *((k, lbl, "fundamentals", False, False) for k, lbl in FUNDAMENTAL_SPECS),
    ]
    extra_items: list[dict[str, Any]] = []
    for kind_name, label_key, group, require_periods, history_only in candidate_specs:
        if not any(_extra_kind_allowed(p, kind_name, group) for p in probe_dicts):
            continue
        chosen = _match_extra_kind(market, probes, kind_name, group, require_periods, history_only)
        if chosen is None:
            continue
        sid, cov_row = chosen
        entry = registry.entries.get(sid)
        periods = cov_row.get("periods") or []
        best_period = min(periods, key=lambda p: period_start(p, "last", now)) if periods else None
        depth_override = entry.source.depth_label_override(sid, kind_name) if entry is not None else None
        if depth_override is not None:
            depth_label, max_days, earliest_ns = depth_override, None, None
        else:
            depth_label, max_days, earliest_ns = depth_info(best_period, now)
        fetch_kind: dict[str, Any] = {"kind": kind_name}
        if kind_name == "liquidations" and cov_row.get("granularity") == "periodic":
            offered_tfs = [str(p["timeframe"]) for p in periods if isinstance(p, dict) and p.get("timeframe")]
            fetch_kind["timeframe"] = "5m" if "5m" in offered_tfs else (offered_tfs[0] if offered_tfs else "5m")
        extra_entry: dict[str, Any] = {
            "id": kind_name,
            "group": group,
            "fetchKind": fetch_kind,
            "label": tc("download", "Financials") if kind_name == "financials" else t(label_key),
            "sourceId": sid,
            "sourceName": _source_label(market, sid),
            "depthLabel": depth_label or "",
            "maxDays": max_days,
            "earliestNs": earliest_ns,
            "paid": bool(entry and entry.descriptor.get("paid")),
            "usageBilled": bool(entry and registry.is_usage_billed(entry)),
        }
        if best_period is not None:
            for meta_key in ("synthesizedFrom", "downloadBytesPerDay", "diskBytesPerDay"):
                if best_period.get(meta_key) is not None:
                    extra_entry[meta_key] = best_period[meta_key]
        extra_items.append(extra_entry)
    return extra_items


def _probe_record_kinds(
    market,
    probes: list[tuple[dict[str, Any], str]],
    allow_order_book_record: bool,
    venue_id: str,
) -> list[dict[str, Any]]:
    registry = market.registry
    record_kinds: list[dict[str, Any]] = []
    for rec_kind, label_key in (
        ("trades", mark("Trades")),
        ("order_book", mark("Order-book snapshots")),
        ("liquidations", mark("Liquidations")),
    ):
        if rec_kind == "order_book" and (not allow_order_book_record or venue_id.upper() == "CN"):
            continue
        rec_sid: str | None = None
        for probe, _cal_id in probes:
            if rec_kind == "liquidations" and not _extra_kind_allowed(probe, "liquidations", "derivatives"):
                continue
            for sid, cov_row in registry.rank(
                probe,
                rec_kind,
                None,
                history=False,
                granularity="tick" if rec_kind == "liquidations" else None,
            ):
                if cov_row.get("live") in ("realtime", "delayed") and _source_allows_live_recording(
                    market, sid, probe, rec_kind
                ):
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
    return record_kinds


def _explain_missing_capability(
    market, probe_dicts: list[dict[str, Any]], primary_cal: str, kind_name: str, tf: str | None
) -> str:
    registry = market.registry
    disabled_names: list[str] = []
    unconfigured_names: list[str] = []
    for sid, entry in registry.entries.items():
        cov = entry.coverage or entry.descriptor.get("withKey") or {}
        covers = False
        for cov_row in (cov.get("rows") or ()):
            if cov_row.get("kind") != kind_name:
                continue
            scope = cov_row.get("scope") or {}
            if not any(_in_scope(scope, p) for p in probe_dicts):
                continue
            if tf is not None and not any(
                bars.is_intraday(p.get("timeframe", "")) and bars.divides(p["timeframe"], tf, primary_cal)
                for p in (cov_row.get("periods") or ())
            ):
                continue
            covers = True
            break
        if not covers:
            continue
        name = _source_label(market, sid)
        if registry.role(sid) == "disabled":
            disabled_names.append(name)
        elif not registry.configured(entry):
            unconfigured_names.append(name)
    if disabled_names:
        return t("Available via disabled source: {sources}", sources=", ".join(sorted(set(disabled_names))))
    if unconfigured_names:
        return t("Requires API key for {sources}", sources=", ".join(sorted(set(unconfigured_names))))
    return t("No enabled source provides this data for this market")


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
    primary_probe, primary_cal = probes[0]
    probe_dicts = [p for p, _ in probes]
    is_crypto = primary_probe.get("identityVersion") == 1 or str(primary_probe.get("assetClass") or "").lower() == "crypto"
    venue_id = str(primary_probe.get("venueId") or "")
    if allow_order_book_record is None:
        allow_order_book_record = bool(is_crypto) and venue_id.upper() != "CN"

    price_bases = _collect_bar_price_bases(market, probe_dicts)
    bar_items = _probe_bar_capabilities(market, probes, price_bases, now, primary_cal, start_ns)
    extra_items = _probe_extra_capabilities(market, probes, probe_dicts, now)
    download_kinds = [*bar_items, *extra_items]

    groups: list[dict[str, Any]] = []
    for gid, g_label in GROUP_ORDER:
        items = [item for item in download_kinds if item["group"] == gid]
        if items:
            group_obj: dict[str, Any] = {"id": gid, "label": t(g_label), "items": items}
            if gid == "bars":
                group_obj["priceBases"] = price_bases
            groups.append(group_obj)

    record_kinds = _probe_record_kinds(market, probes, allow_order_book_record, venue_id)
    available_ids = {item["id"] for item in download_kinds}
    unavailable_reasons: dict[str, str] = {}
    for tf in ("1s", "5s", "15s", "30s"):
        cap_id = f"bars:{tf}"
        if cap_id not in available_ids:
            unavailable_reasons[cap_id] = _explain_missing_capability(market, probe_dicts, primary_cal, "bars", tf)
    for kind_name in ("quotes", "trades"):
        if kind_name not in available_ids and any(_extra_kind_allowed(p, kind_name, "orderflow") for p in probe_dicts):
            unavailable_reasons[kind_name] = _explain_missing_capability(
                market, probe_dicts, primary_cal, kind_name, None
            )

    return {
        "downloadKinds": download_kinds,
        "groups": groups,
        "recordKinds": record_kinds,
        "priceBases": price_bases,
        "supportsDelisted": supports_delisted(market, probe_dicts),
        "unavailableReasons": unavailable_reasons,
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


def _trades_capability_tag(market, inst: dict[str, Any]) -> tuple[bool, bool]:
    registry = market.registry
    hist = any(
        _source_allows_historical(market, sid, inst, "trades")
        for sid, _row in registry.rank(inst, "trades", None, history=True)
    )
    live = any(
        _source_allows_live_recording(market, sid, inst, "trades")
        for sid, _row in registry.rank(inst, "trades", None, history=False)
    )
    return hist, live


def _bucket_key(market, inst: dict[str, Any]) -> tuple[Any, ...]:
    venue = str(inst.get("venueId") or "")
    mt = str(inst.get("marketType") or "").lower()
    if mt == "perpetual":
        mt = "swap"
    ac = str(inst.get("assetClass") or "").lower()
    cal = _instrument_calendar(inst)
    is_delisted = bool(inst.get("delistedAt") or inst.get("active") is False)
    return (inst.get("identityVersion"), venue, ac, mt, cal, is_delisted, _trades_capability_tag(market, inst))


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


def _archive_only_published_through(period: dict | None, price_basis: str, now: int) -> int | None:
    """For monthly-archive-only periods (no day archive and short/zero API depth), return the latest published archive end."""
    if not period:
        return None
    archives = [
        item for item in (period.get("archives") or ())
        if price_basis in (item.get("priceBases") or ())
    ]
    if not archives or any(item.get("unit") == "day" for item in archives):
        return None
    from .planner import Layers

    api_from = Layers(period, price_basis, now, 1, lambda _a, _b: 0, None).api_from
    if now - api_from >= DAY_NS and not period.get("synthesizedFrom"):
        return None
    return Layers.latest_archive_published_end(period, price_basis, now)


def _is_billed_for_plan(
    market,
    inst: dict[str, Any],
    kind_ref: dict[str, Any],
    item: dict[str, Any],
    *,
    start: int | None = None,
    source_override: str | None = None,
) -> bool:
    """Resolve exact usage-billed status for ``(inst, kind_ref)`` at ``start`` / ``source_override``."""
    from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series

    from .data_plan import SERIES_CAPABILITIES

    registry = market.registry
    if source_override:
        entry = registry.entries.get(source_override)
        if entry is not None:
            return registry.is_usage_billed(entry)
    kind = str(kind_ref.get("kind") or "")
    if kind == "bars" or kind in SERIES_CAPABILITIES:
        try:
            model = MarketInstrument.from_wire(inst)
            basis = str(kind_ref.get("priceBasis") or "last")
            if kind == "bars":
                tf = str(kind_ref.get("timeframe") or "1d")
                series = ohlcv_series(model, tf, price_basis=cast(Any, basis), adjustment="raw")
            else:
                tf = kind_ref.get("timeframe")
                series = market_data_series(model, cast(Any, kind), timeframe=tf, price_basis=cast(Any, basis))
            plan = market.data.planner.plan(
                inst,
                series,
                start,
                source_override=source_override,
                conflict_policy="keep_preferred",
            )
            if plan.source_id is not None:
                entry = registry.entries.get(plan.source_id)
                return bool(entry is not None and registry.is_usage_billed(entry))
        except (MarketError, KeyError, ValueError, TypeError):
            return bool(item.get("usageBilled"))
    return bool(item.get("usageBilled"))


def _source_override_covers(
    market,
    source_override: str,
    inst: dict[str, Any],
    kind_ref: dict[str, Any],
) -> bool:
    """Return True when ``source_override`` declares coverage for ``(inst, kind_ref)``."""
    registry = market.registry
    if source_override not in registry.entries:
        return False
    raw_kind = str(kind_ref.get("kind") or "")
    lookup_kind = "bars" if raw_kind == "ohlcv" else raw_kind
    tf = kind_ref.get("timeframe") if lookup_kind == "bars" else None
    cov_row = registry.row(source_override, inst, lookup_kind, timeframe=tf)
    if cov_row is not None:
        return True
    if lookup_kind == "bars" and tf:
        # Allow bar timeframes synthesized/resampled from a finer declared base period on the same source.
        from vocabulary.identity import timeframe_nanoseconds

        target_ns = timeframe_nanoseconds(str(tf))
        if target_ns is not None:
            for period in registry.periods(source_override, inst, "bars"):
                p_tf = period.get("timeframe")
                p_ns = timeframe_nanoseconds(str(p_tf)) if p_tf else None
                if p_ns is not None and p_ns <= target_ns and target_ns % p_ns == 0:
                    return True
    return False


def split_fetch_batches(
    market,
    instruments: list[dict[str, Any]],
    requested_kinds: list[dict[str, Any]],
    *,
    now: int | None = None,
    start: int | None = None,
    end: int | None = None,
    source_override: str | None = None,
) -> list[dict[str, Any]]:
    """Split a mixed-market fetch selection into crosstalk-free ``{instruments, kinds, billing}`` batches.

    Guarantees that e.g. US stocks never receive ``funding_rate``/``open_interest``/``ohlcv.mark``,
    crypto perpetuals never receive ``actions``/``financials``, MT5 FX CFDs never receive ``trades``,
    explicit ``source_override`` only receives instruments that source actually covers, and
    usage-billed vs free series never conflate billing modes.
    """
    if not instruments or not requested_kinds:
        return []
    now = now_ns() if now is None else now
    caps_by_bucket: dict[tuple[Any, ...], dict[str, Any]] = {}
    grouped: dict[tuple[str, ...], tuple[list[dict[str, Any]], list[dict[str, Any]], str]] = {}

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
            and (source_override is None or _source_override_covers(market, source_override, inst, k))
        ]
        if not matched_items:
            continue
        billed_pairs = [
            (k, 1 if _is_billed_for_plan(market, inst, k, item, start=start, source_override=source_override) else 0)
            for k, item in matched_items
        ]
        for billed_flag in (0, 1):
            tier_kinds = [k for k, bf in billed_pairs if bf == billed_flag]
            if not tier_kinds:
                continue
            sig = tuple(
                f"{k.get('kind')}:{k.get('timeframe') or ''}:{k.get('priceBasis') or 'last'}:{billed_flag}"
                for k in tier_kinds
            )
            if sig not in grouped:
                grouped[sig] = ([], tier_kinds, "paid" if billed_flag else "free")
            grouped[sig][0].append(inst)

    return [{"instruments": insts, "kinds": kinds, "billing": billing} for insts, kinds, billing in grouped.values()]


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

    # Include any extra source-declared capability buckets (e.g. connected local broker servers).
    for sid, entry in market.registry.entries.items():
        for bucket_key, extra_probes in entry.source.extra_capability_probes(sid):
            caps[bucket_key] = capabilities_for_probes(
                market, extra_probes, now=now, start_ns=start_ns, allow_order_book_record=False,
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


_SUMMARY_BAR_TIMEFRAMES: tuple[str, ...] = (
    "1s", "5s", "15s", "30s", "1m", "5m", "15m", "30m", "1h", "4h", "1d",
)


def _historical_trades_row_ok(market, sid: str, record: dict[str, Any], cov_row: dict[str, Any]) -> bool:
    if not _source_allows_historical(market, sid, record, "trades"):
        return False
    periods = cov_row.get("periods") or []
    if not periods:
        return False
    first_depth = str(periods[0].get("depth") or "")
    return not (first_depth == "P1D" and not periods[0].get("archives"))


def _local_series_summary(
    market, instrument_id: str, *, environment: str = "production"
) -> tuple[set[str], bool, bool]:
    local_bar_tfs: set[str] = set()
    local_quotes = False
    local_trades = False
    for key in market.store.keys(instrument_id, environment=environment):
        pointer = market.store.pointer(key)
        if not pointer or not pointer.get("rows"):
            continue
        if key.capability == "ohlcv" and key.timeframe:
            local_bar_tfs.add(key.timeframe)
        elif key.capability == "quotes":
            local_quotes = True
        elif key.capability == "trades":
            local_trades = True
    return local_bar_tfs, local_quotes, local_trades


def instrument_coverage_summary(
    market,
    record: dict[str, Any],
    *,
    environment: str = "production",
    now: int | None = None,
) -> dict[str, Any]:
    """Compute structured capability summary for one instrument from real source declarations and local store."""
    now = now_ns() if now is None else now
    registry = market.registry
    inst_id = record["instrumentId"]
    venue_id = str(record.get("venueId") or "")
    cal_id = str(record.get("calendarId") or _MARKET_DEFAULT_CALENDARS.get(venue_id.upper(), "24_7"))
    local_bar_tfs, local_quotes, local_trades = _local_series_summary(market, inst_id, environment=environment)

    bar_timeframes: list[str] = []
    for tf in _SUMMARY_BAR_TIMEFRAMES:
        supported = probe_bars_capability(market, record, tf, cal_id, now) is not None or any(
            bars.divides(stored_tf, tf, cal_id) for stored_tf in local_bar_tfs
        )
        if supported:
            bar_timeframes.append(tf)
    extra_local_tfs = sorted(
        (tf for tf in local_bar_tfs if tf not in bar_timeframes),
        key=lambda tf: timeframe_nanoseconds(tf) or 0,
    )
    bar_timeframes.extend(extra_local_tfs)
    sub_minute_timeframes = [tf for tf in bar_timeframes if is_sub_minute_timeframe(tf)]

    supports_quotes_history = local_quotes or any(
        bool(cov_row.get("periods"))
        for _sid, cov_row in registry.rank(record, "quotes", None, history=True)
    )

    supports_trades_history = local_trades or any(
        _historical_trades_row_ok(market, sid, record, cov_row)
        for sid, cov_row in registry.rank(record, "trades", None, history=True)
    )
    has_live_trades = any(
        cov_row.get("live") in ("realtime", "delayed") and _source_allows_live_recording(market, sid, record, "trades")
        for sid, cov_row in registry.rank(record, "trades", None, history=False)
    )
    is_hk = venue_id.upper() == "HK" or cal_id.upper() == "XHKG"
    has_minute_bars = any(tf in ("1m", "5m") for tf in bar_timeframes)
    supports_footprint = bool(supports_trades_history or has_live_trades) if is_hk else bool(
        supports_trades_history or has_live_trades or has_minute_bars
    )
    return {
        "supportsSubMinute": bool(sub_minute_timeframes),
        "supportsQuotesHistory": supports_quotes_history,
        "supportsTradesHistory": supports_trades_history,
        "supportsFootprint": supports_footprint,
        "barTimeframes": bar_timeframes,
        "subMinuteTimeframes": sub_minute_timeframes,
    }


def eligible_sources_for_dataset(
    market,
    sample_record: dict[str, Any] | None,
    kind: str,
    timeframe: str | None,
    *,
    price_basis: str = "last",
) -> list[dict[str, Any]]:
    """Delegate dataset source eligibility to ``Planner`` so rules stay single-sourced."""
    return market.data.planner.eligible_sources(sample_record, kind, timeframe, price_basis=price_basis)
