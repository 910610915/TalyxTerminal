"""Single source of truth for ``derived_value`` (custom external numeric series) rules.

Handles strict identifier validation, three-tier ``binding`` matching (``instrument``,
``asset``, ``global``), crypto multiplier-prefix normalization, Windows-safe two-layer
physical storage keys, coverage validation, and public catalog discovery.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe
from vocabulary.instruments import MarketInstrument, derived_value_instrument, derived_value_series

from .common import MarketError

DERIVED_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
ASSET_CODE_RE = re.compile(r"^[A-Z0-9_-]{1,32}$")
ASSET_CLASS_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

# Longest prefixes first so 1000000 is stripped before 10000 before 1000.
DEFAULT_MULTIPLIER_PREFIXES: tuple[str, ...] = ("1000000", "10000", "1000", "1M")

ASSET_STORAGE_PREFIX = "asset__"
GLOBAL_STORAGE_PREFIX = "global__"

VALID_BINDINGS = frozenset({"instrument", "asset", "global"})
VALID_STYLES = frozenset({"line", "histogram", "area"})
VALID_LIVE = frozenset({"none", "realtime", "delayed"})
EXCLUDED_ASSET_BINDING_CLASSES = frozenset({"fx"})


@dataclass(frozen=True, slots=True)
class ResolvedDerived:
    source_id: str
    provider: str
    key: str
    binding: Literal["instrument", "asset", "global"]
    storage_instrument_id: str
    asset_code: str | None
    metric: dict[str, Any]
    row: dict[str, Any]
    periods: list[dict[str, Any]]
    live: Literal["none", "realtime", "delayed"]


def is_valid_derived_id(value: Any) -> bool:
    return isinstance(value, str) and bool(DERIVED_ID_RE.fullmatch(value))


def validate_derived_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not DERIVED_ID_RE.fullmatch(value.strip()):
        raise MarketError(
            "invalid_input",
            t("{field} must match ^[a-z][a-z0-9_-]{{0,63}}$", field=field),
        )
    return value.strip()


def asset_storage_id(asset_class: str, code: str) -> str:
    ac = asset_class.strip().lower()
    norm = code.strip().upper()
    if not ASSET_CLASS_RE.fullmatch(ac) or ac in EXCLUDED_ASSET_BINDING_CLASSES:
        raise MarketError("invalid_input", t("Invalid asset class {asset_class} for asset binding", asset_class=asset_class))
    if not ASSET_CODE_RE.fullmatch(norm):
        raise MarketError("invalid_input", t("Invalid asset code {code} for asset binding", code=code))
    return f"{ASSET_STORAGE_PREFIX}{ac}__{norm}"


def global_storage_id(provider: str) -> str:
    return f"{GLOBAL_STORAGE_PREFIX}{validate_derived_id(provider, 'provider')}"


def is_asset_storage_id(inst_id: str) -> bool:
    return parse_asset_storage_id(inst_id) is not None


def parse_asset_storage_id(inst_id: str) -> tuple[str, str] | None:
    if not isinstance(inst_id, str) or not inst_id.startswith(ASSET_STORAGE_PREFIX):
        return None
    rest = inst_id[len(ASSET_STORAGE_PREFIX):]
    asset_class, sep, code = rest.partition("__")
    if not sep or not ASSET_CLASS_RE.fullmatch(asset_class) or not ASSET_CODE_RE.fullmatch(code):
        return None
    return asset_class, code


def is_global_storage_id(inst_id: str) -> bool:
    return parse_global_storage_id(inst_id) is not None


def parse_global_storage_id(inst_id: str) -> str | None:
    if not isinstance(inst_id, str) or not inst_id.startswith(GLOBAL_STORAGE_PREFIX):
        return None
    provider = inst_id[len(GLOBAL_STORAGE_PREFIX):]
    return provider if is_valid_derived_id(provider) else None


def is_derived_storage_id(inst_id: str) -> bool:
    return is_asset_storage_id(inst_id) or is_global_storage_id(inst_id)


def strip_multiplier_prefix(raw_base: str) -> str | None:
    """Strip common crypto contract multiplier prefixes (1000000, 10000, 1000, 1M) when followed by a letter."""
    upper = raw_base.strip().upper()
    for prefix in DEFAULT_MULTIPLIER_PREFIXES:
        if upper.startswith(prefix) and len(upper) > len(prefix) and upper[len(prefix)].isalpha():
            return upper[len(prefix):]
    return None


def _extract_raw_base(instrument: dict) -> str | None:
    raw = (instrument.get("base") or "").strip().upper()
    if raw:
        return raw
    if instrument.get("assetClass") == "crypto":
        symbol = (instrument.get("symbol") or "").strip().upper()
        if "/" in symbol:
            head = symbol.split("/", 1)[0].strip()
            if head:
                return head
        if instrument.get("venueId") == "COIN" and symbol:
            return symbol
    return None


def normalize_asset_code(
    instrument: dict,
    *,
    asset_classes: list[str] | None = None,
    assets: list[str] | None = None,
    base_aliases: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """Return ``(asset_class, normalized_code)`` for an asset-bound metric, or ``None`` if not eligible.

    First-phase focuses on crypto normalized base; FX pairs are strictly excluded and same-ticker
    equities/ETFs never match crypto asset bindings.
    """
    inst_ac = (instrument.get("assetClass") or "").strip().lower()
    if not inst_ac or inst_ac in EXCLUDED_ASSET_BINDING_CLASSES:
        return None
    allowed_ac = [
        str(ac).strip().lower()
        for ac in (asset_classes or ["crypto"])
        if str(ac).strip().lower() not in EXCLUDED_ASSET_BINDING_CLASSES
    ]
    if inst_ac not in allowed_ac:
        return None
    raw_base = _extract_raw_base(instrument)
    if not raw_base:
        return None

    alias_map: dict[str, str] = {}
    if isinstance(base_aliases, dict):
        for k, v in base_aliases.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                alias_map[k.strip().upper()] = v.strip().upper()

    aliased = alias_map.get(raw_base)
    stripped = strip_multiplier_prefix(raw_base)

    allowed_assets = {
        str(item).strip().upper()
        for item in (assets or ())
        if isinstance(item, str) and item.strip()
    }
    if allowed_assets:
        if aliased and aliased in allowed_assets:
            code = aliased
        elif stripped and stripped in allowed_assets:
            code = stripped
        elif raw_base in allowed_assets:
            code = raw_base
        else:
            return None
    else:
        code = aliased or stripped or raw_base

    if not ASSET_CODE_RE.fullmatch(code):
        return None
    return inst_ac, code


def is_global_instrument(instrument: dict, provider: str, key: str) -> bool:
    if not is_valid_derived_id(provider) or not is_valid_derived_id(key):
        return False
    expected = derived_value_instrument(provider, key)
    return instrument.get("instrumentId") == expected.instrumentId


def is_any_global_instrument(instrument: dict) -> bool:
    """True iff ``instrument`` matches ``derived_value_instrument(provider, key)`` cryptographically."""
    if not isinstance(instrument, dict):
        return False
    if (
        instrument.get("identityVersion") != 1
        or instrument.get("marketType") != "unknown"
        or instrument.get("assetClass") != "unknown"
    ):
        return False
    venue = instrument.get("venueId")
    key = instrument.get("displaySymbol") or (instrument.get("symbol") or "").lower()
    if not is_valid_derived_id(venue) or not is_valid_derived_id(key):
        return False
    return is_global_instrument(instrument, venue, key)


def global_instrument_wire(provider: str, key: str) -> dict[str, Any]:
    return derived_value_instrument(provider, key).wire_dict()


def synthetic_asset_instrument_wire(asset_class: str, code: str) -> dict[str, Any]:
    """Synthetic v1 wire instrument for orphan ``asset__<class>__<code>`` Library rows with no local venue contract."""
    ac = asset_class.strip().lower()
    norm = code.strip().upper()
    return MarketInstrument(
        identityVersion=1,
        venueId=f"asset:{ac}",
        symbol=norm,
        displaySymbol=norm,
        marketType="spot",
        assetClass=ac,
        base=norm,
        contractOrientation="none",
        calendarId="24_7",
        adjustmentEligible=False,
    ).wire_dict()


def is_synthetic_asset_instrument(instrument: dict) -> bool:
    if not isinstance(instrument, dict):
        return False
    venue = instrument.get("venueId")
    return (
        instrument.get("identityVersion") == 1
        and isinstance(venue, str)
        and venue.startswith("asset:")
        and bool(instrument.get("symbol"))
    )


def metric_periods(row: dict, metric: dict) -> list[dict[str, Any]]:
    row_periods = [dict(p) for p in (row.get("periods") or ()) if isinstance(p, dict)]
    by_tf = {normalize_timeframe(p["timeframe"]): p for p in row_periods if p.get("timeframe")}
    declared = metric.get("periods")
    if not declared:
        return row_periods
    out: list[dict[str, Any]] = []
    for item in declared:
        if isinstance(item, dict) and item.get("timeframe"):
            tf = normalize_timeframe(item["timeframe"])
            out.append({**item, "timeframe": tf})
        elif isinstance(item, str) and item.strip():
            tf = normalize_timeframe(item)
            out.append(dict(by_tf[tf]) if tf in by_tf else {"timeframe": tf, "depth": "P365D"})
    return out


def metric_live(row: dict, metric: dict) -> Literal["none", "realtime", "delayed"]:
    raw = metric.get("live") or row.get("live") or "none"
    return raw if raw in VALID_LIVE else "none"


def metric_matches_instrument(
    source_id: str,
    row: dict,
    metric: dict,
    instrument: dict,
    scope_matcher,
) -> tuple[str, str | None] | None:
    """Return ``(storage_instrument_id, asset_code)`` when ``metric`` applies to ``instrument``, else ``None``."""
    key = metric.get("key")
    if not is_valid_derived_id(source_id) or not is_valid_derived_id(key):
        return None
    binding = metric.get("binding") or "instrument"
    if binding not in VALID_BINDINGS:
        return None

    global_match = is_global_instrument(instrument, source_id, key)
    if is_any_global_instrument(instrument) and not global_match:
        return None
    if binding == "global":
        return global_storage_id(source_id), None
    if global_match:
        return None

    scope = row.get("scope") or {}
    if binding == "asset":
        market_types = scope.get("marketTypes") or ()
        if market_types and instrument.get("marketType") not in market_types:
            return None
        if instrument.get("identityVersion") == 1:
            venues = scope.get("venues") or ()
            if venues and instrument.get("venueId") not in venues:
                return None
        else:
            markets = scope.get("markets") or ()
            if markets and instrument.get("venueId") not in markets:
                return None
        asset_classes = metric.get("assetClasses") or scope.get("assetClasses")
        norm = normalize_asset_code(
            instrument,
            asset_classes=asset_classes,
            assets=metric.get("assets"),
            base_aliases=metric.get("baseAliases"),
        )
        if norm is None:
            return None
        ac, code = norm
        return asset_storage_id(ac, code), code

    # binding == "instrument"
    if not scope_matcher(scope, instrument):
        return None
    metric_acs = metric.get("assetClasses") or ()
    if metric_acs and instrument.get("assetClass") not in metric_acs:
        return None
    metric_assets = metric.get("assets") or ()
    if metric_assets:
        allowed = {str(item).strip().upper() for item in metric_assets if isinstance(item, str) and item.strip()}
        candidates = {
            val
            for val in (
                (instrument.get("symbol") or "").strip().upper(),
                (instrument.get("base") or "").strip().upper(),
            )
            if val
        }
        if not (candidates & allowed):
            return None
    return instrument["instrumentId"], None


def candidate_storage_ids(instrument: dict, provider: str, key: str) -> list[str]:
    """Ordered candidate physical storage ids for offline/local lookup or delete of a derived series."""
    out: list[str] = []
    if is_valid_derived_id(provider):
        if is_global_instrument(instrument, provider, key):
            return [global_storage_id(provider)]
        inst_id = instrument.get("instrumentId")
        if isinstance(inst_id, str) and inst_id:
            out.append(inst_id)
        ac = (instrument.get("assetClass") or "").strip().lower()
        if ac and ac not in EXCLUDED_ASSET_BINDING_CLASSES:
            raw_base = _extract_raw_base(instrument)
            if raw_base:
                stripped = strip_multiplier_prefix(raw_base)
                for code in (stripped, raw_base):
                    if code and ASSET_CODE_RE.fullmatch(code) and ASSET_CLASS_RE.fullmatch(ac):
                        sid = asset_storage_id(ac, code)
                        if sid not in out:
                            out.append(sid)
        gid = global_storage_id(provider)
        if gid not in out:
            out.append(gid)
    return out


def validate_derived_coverage_row(source_id: str, row: dict) -> list[str]:
    """Validate one ``derived_value`` coverage row from ``describe()``; returns error messages."""
    errors: list[str] = []
    if not is_valid_derived_id(source_id):
        errors.append(f"derived_value provider id '{source_id}' must match ^[a-z][a-z0-9_-]{{0,63}}$")
    metrics = row.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        errors.append("derived_value coverage row must declare a non-empty metrics list")
        return errors
    seen_keys: set[str] = set()
    for idx, metric in enumerate(metrics):
        if not isinstance(metric, dict):
            errors.append(f"metrics[{idx}] must be an object")
            continue
        key = metric.get("key")
        if not is_valid_derived_id(key):
            errors.append(f"metrics[{idx}].key '{key}' must match ^[a-z][a-z0-9_-]{{0,63}}$")
        elif key in seen_keys:
            errors.append(f"duplicate derived_value metric key '{key}'")
        else:
            seen_keys.add(key)
        label = metric.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"metrics[{idx}].label must be a non-empty string")
        binding = metric.get("binding") or "instrument"
        if binding not in VALID_BINDINGS:
            errors.append(f"metrics[{idx}].binding '{binding}' must be instrument, asset, or global")
        style = metric.get("defaultStyle") or "line"
        if style not in VALID_STYLES:
            errors.append(f"metrics[{idx}].defaultStyle '{style}' must be line, histogram, or area")
        live = metric.get("live")
        if live is not None and live not in VALID_LIVE:
            errors.append(f"metrics[{idx}].live '{live}' must be none, realtime, or delayed")
        if binding == "asset":
            acs = metric.get("assetClasses") or (row.get("scope") or {}).get("assetClasses") or ["crypto"]
            non_fx = [str(a).strip().lower() for a in acs if str(a).strip().lower() != "fx"]
            if not non_fx:
                errors.append(f"metrics[{idx}] with binding='asset' cannot target FX")
        for period in metric.get("periods") or ():
            tf = period.get("timeframe") if isinstance(period, dict) else period
            try:
                if not isinstance(tf, str):
                    raise ValueError("timeframe must be a string")
                normalize_timeframe(tf)
            except ValueError:
                errors.append(f"metrics[{idx}] has invalid timeframe '{tf}'")
    return errors


def _lookup_metric(market, provider: str | None, key: str | None) -> dict[str, Any] | None:
    if not provider or not key:
        return None
    entry = market.registry.entries.get(provider)
    if entry is None:
        return None
    coverage = entry.coverage or entry.descriptor.get("withKey") or {}
    for row in coverage.get("rows") or ():
        if row.get("kind") != "derived_value":
            continue
        for metric in row.get("metrics") or ():
            if metric.get("key") == key:
                return metric
    return None


def metric_label_for(market, provider: str | None, key: str | None) -> str | None:
    metric = _lookup_metric(market, provider, key)
    return metric.get("label") if metric else None


def metric_unit_for(market, provider: str | None, key: str | None) -> str | None:
    metric = _lookup_metric(market, provider, key)
    return metric.get("unit") if metric else None


def _has_local_metric(market, storage_inst_id: str | None, provider: str, key: str, environment: str) -> bool:
    if not storage_inst_id:
        return False
    for sk in market.store.keys(storage_inst_id, environment=environment):
        if sk.capability == "derived_value" and sk.provider == provider and sk.key == key:
            ptr = market.store.pointer(sk)
            if ptr and ptr.get("rows"):
                return True
    return False


def catalog_items(
    market,
    *,
    instrument: dict | None = None,
    provider: str | None = None,
    binding: str | None = None,
    query: str | None = None,
    environment: str = "production",
) -> list[dict[str, Any]]:
    """Enumerate available ``derived_value`` metrics across all enabled/usable sources."""
    from .routing import _in_scope

    needle = (query or "").strip().casefold()
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    binding_order = {"instrument": 0, "asset": 1, "global": 2}

    for source_id in sorted(market.registry.entries):
        if provider is not None and source_id != provider:
            continue
        entry = market.registry.entries[source_id]
        if not market.registry.usable(entry) or not entry.coverage:
            continue
        if not is_valid_derived_id(source_id):
            continue
        source_ref = market.source_ref(source_id) or {"sourceId": source_id, "name": source_id}
        source_name = source_ref["name"]
        for row in entry.coverage.get("rows") or ():
            if row.get("kind") != "derived_value":
                continue
            for metric in row.get("metrics") or ():
                m_key = metric.get("key")
                if not is_valid_derived_id(m_key):
                    continue
                if (source_id, m_key) in seen:
                    continue
                m_binding = metric.get("binding") or "instrument"
                if m_binding not in VALID_BINDINGS:
                    continue
                if binding is not None and m_binding != binding:
                    continue

                storage_inst_id: str | None = None
                asset_code: str | None = None
                logical_inst: dict[str, Any] | None = None
                if instrument is not None:
                    matched = metric_matches_instrument(source_id, row, metric, instrument, _in_scope)
                    if matched is None:
                        continue
                    storage_inst_id, asset_code = matched
                    logical_inst = (
                        global_instrument_wire(source_id, m_key) if m_binding == "global" else instrument
                    )
                elif m_binding == "global":
                    storage_inst_id = global_storage_id(source_id)
                    logical_inst = global_instrument_wire(source_id, m_key)

                label = str(metric.get("label") or m_key)
                unit = metric.get("unit")
                description = metric.get("description")
                if needle:
                    haystack = " ".join(
                        part
                        for part in (source_id, source_name, m_key, label, unit or "", description or "")
                        if part
                    ).casefold()
                    if needle not in haystack:
                        continue

                periods = [p["timeframe"] for p in metric_periods(row, metric) if p.get("timeframe")]
                default_tf = periods[0] if periods else None
                live = metric_live(row, metric)
                default_style = metric.get("defaultStyle") if metric.get("defaultStyle") in VALID_STYLES else "line"
                series_wire = (
                    derived_value_series(
                        MarketInstrument.from_wire(logical_inst),
                        source_id,
                        m_key,
                        timeframe=default_tf,
                    ).to_dict()
                    if logical_inst is not None
                    else None
                )
                seen.add((source_id, m_key))
                items.append({
                    "id": f"{source_id}:{m_key}",
                    "provider": source_id,
                    "sourceId": source_id,
                    "sourceName": source_name,
                    "key": m_key,
                    "label": label,
                    "unit": unit,
                    "description": description,
                    "binding": m_binding,
                    "defaultStyle": default_style,
                    "periods": periods,
                    "defaultTimeframe": default_tf,
                    "live": live,
                    "assetClasses": list(metric["assetClasses"]) if metric.get("assetClasses") else None,
                    "assets": list(metric["assets"]) if metric.get("assets") else None,
                    "assetCode": asset_code,
                    "instrumentId": logical_inst["instrumentId"] if logical_inst is not None else None,
                    "storageInstrumentId": storage_inst_id,
                    "series": series_wire,
                    "hasLocalData": _has_local_metric(market, storage_inst_id, source_id, m_key, environment),
                })

    items.sort(key=lambda item: (binding_order.get(item["binding"], 9), item["sourceName"].casefold(), item["label"].casefold(), item["key"]))
    return items
