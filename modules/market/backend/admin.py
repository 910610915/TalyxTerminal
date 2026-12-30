"""Sources as the user and AI see them: state, selection, settings, tests and switching.

``read_source`` lists sources (state, key configured or not, never the key), which source
ranks first for each market and data kind and why, and one source's details.
``write_source`` turns sources on and off, sets non-secret settings, tests sources and
reconnects them. Whether an AI may do so is decided by the AI side from the action's declared
effects; Market does not ask.

A test runs the same checks on any source (official or third party): the declaration is
well formed; a sample history answer has unique increasing nanosecond times inside the
asked window; a second page starts where the first ended (no repeated or missing rows); an
unknown code fails with a Market error code. "Test all" sends one sample request to every
source at once, disabled ones included, and reports latency or why it did not get through.

Switching: when the best source for stored series changes (a key configured, a source
turned on or off, a plan rejected), Market fetches the same spans from the new best source
in the background and swaps each series whole once its rows are in; until then the old rows
serve. A series never holds two sources' rows.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from talyx_sdk.i18n import mark, t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds
from vocabulary.instruments import ASSET_CLASSES, MarketInstrument

from . import bars, derived
from . import research as research_mod
from .common import DAY_NS, MarketError, now_ns
from .identity import ADJUSTMENT_MARKETS
from .network import localize_problem
from .routing import FREE_BILLING, JOBS, PRIORITY, _in_scope, depth_start, in_worker, period_start
from .sources.base import MeteredSource, Target
from .sources.extension import ExtensionSource

PAGE = 40
TEST_SECONDS = 10.0
SAMPLES = {
    "US": ("AAPL", "XNYS"),
    "HK": ("00700.HK", "XHKG"),
    "CN": ("600519.SH", "XSHG"),
    "TW": ("2330.TW", "XTAI"),
    "FX": ("EURUSD=X", "24_7"),
    "COIN": ("BTC", "24_7"),
}
INDEX_SAMPLES = {
    "US": ("^GSPC", "XNYS"),
    "CN": ("000300.SH", "XSHG"),
    "HK": ("^HSI", "XHKG"),
    "TW": ("^TWII", "XTAI"),
}
MARKET_KINDS = ("bars", "actions", "classification", "shares", "financials", "members", "listings")
_VALID_MARKET_TYPES = frozenset({"spot", "swap", "future", "option", "cfd", "unknown"})
_MARKET_TYPE_ALIASES = {"perpetual": "swap", "perp": "swap", "futures": "future"}


def _normalize_market_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = _MARKET_TYPE_ALIASES.get(value.strip().lower(), value.strip().lower())
    return normalized if normalized in _VALID_MARKET_TYPES else None


def _scope_market_types(scope: dict) -> list[str]:
    out: list[str] = []
    for raw in scope.get("marketTypes") or ():
        normalized = _normalize_market_type(raw)
        if normalized is not None and normalized not in out:
            out.append(normalized)
    return out


def _scope_asset_classes(scope: dict) -> list[str]:
    out: list[str] = []
    for raw in scope.get("assetClasses") or ():
        if isinstance(raw, str) and raw in ASSET_CLASSES and raw not in out:
            out.append(raw)
    return out


def _synthetic_v2_instrument(
    venue_id: str,
    symbol: str,
    *,
    asset_class: str,
    market_type: str,
    calendar_id: str,
    adjustment_eligible: bool,
) -> dict:
    orientation = "linear" if market_type in ("swap", "future") else "none"
    return MarketInstrument(
        instrumentId="vi2_" + "0" * 32,
        identityVersion=2,
        venueId=venue_id,
        symbol=symbol,
        displaySymbol=symbol,
        marketType=market_type,
        assetClass=asset_class,
        contractOrientation=orientation,
        calendarId=calendar_id,
        adjustmentEligible=adjustment_eligible,
    ).wire_dict()


def _synthetic_v1_instrument(venue_id: str, scope: dict, sample: str | None = None) -> dict:
    market_types = _scope_market_types(scope)
    market_type = market_types[0] if market_types else "spot"
    asset_classes = _scope_asset_classes(scope)
    asset_class = asset_classes[0] if asset_classes else "crypto"
    orientation = "linear" if market_type in ("swap", "future") else "none"
    symbol = sample or ("BTC/USDT:USDT" if market_type == "swap" else "BTC/USDT")
    base = quote = settle = None
    if "/" in symbol:
        base_part, rest = symbol.split("/", 1)
        quote_part, _, settle_part = rest.partition(":")
        base = base_part or None
        quote = quote_part or None
        settle = settle_part or (quote if market_type == "swap" else None)
    native_id = symbol.split(":", 1)[0].replace("/", "")
    return MarketInstrument(
        identityVersion=1,
        venueId=venue_id,
        symbol=symbol,
        displaySymbol=symbol,
        marketType=market_type,
        assetClass=asset_class,
        base=base,
        quote=quote,
        settle=settle,
        contractOrientation=orientation,
        calendarId="24_7",
        adjustmentEligible=False,
        nativeId=native_id,
    ).wire_dict()


def _unknown_target(target: Target) -> Target:
    """Build a schema-valid test target whose symbol does not exist on the source."""
    symbol = "699999.SH" if target.market == "CN" else "ZZZZQ.NOSUCH"
    fields = {
        **target.instrument,
        "symbol": symbol,
        "displaySymbol": "ZZZZQ",
        "nativeId": None,
    }
    if fields.get("identityVersion") == 1:
        fields["instrumentId"] = None
        if fields.get("base") is not None:
            fields["base"] = "ZZZZQ"
    return Target(MarketInstrument.from_wire(fields).wire_dict(), [])


def sample_target(
    source_entry,
    sample: str | None = None,
    identity=None,
    *,
    coverage: dict | None = None,
    kind: str | None = None,
) -> Target | None:
    """A sample instrument inside a source's declared scope (on a venue, its main BTC pair or a listed contract when its list is in)."""
    cov = coverage or source_entry.coverage or source_entry.descriptor.get("withKey") or {"rows": []}
    rows = cov.get("rows") or []
    if kind is not None:
        ordered_rows = (
            [r for r in rows if r.get("kind") == kind and r.get("periods")]
            + [r for r in rows if r.get("kind") != kind and r.get("periods")]
            + [r for r in rows if not r.get("periods")]
        )
    else:
        ordered_rows = [r for r in rows if r.get("periods")] + [r for r in rows if not r.get("periods")]
    fallback_venue: tuple[str, dict] | None = None
    for item in ordered_rows:
        scope = item.get("scope") or {}
        asset_classes = _scope_asset_classes(scope)
        market_types = _scope_market_types(scope)
        for market in scope.get("markets") or ():
            if market == "FX" and "precious_metal" in asset_classes:
                code = sample or "XAUUSD"
                return Target(
                    _synthetic_v2_instrument(
                        "FX",
                        code,
                        asset_class="precious_metal",
                        market_type="spot",
                        calendar_id="FX_24_5",
                        adjustment_eligible=False,
                    ),
                    [],
                )
            if market in SAMPLES:
                code, calendar = SAMPLES[market]
                code = sample or code
                asset_class = asset_classes[0] if asset_classes else (
                    "fx" if market == "FX" else ("crypto" if market == "COIN" else "equity")
                )
                market_type = market_types[0] if market_types else "spot"
                return Target(
                    _synthetic_v2_instrument(
                        market,
                        code,
                        asset_class=asset_class,
                        market_type=market_type,
                        calendar_id=calendar,
                        adjustment_eligible=(
                            asset_class == "equity" and market_type == "spot" and market in ADJUSTMENT_MARKETS
                        ),
                    ),
                    [],
                )
        for venue in scope.get("venues") or ():
            if identity is not None:
                listed = identity.search(
                    sample or "BTC",
                    venues=[venue],
                    asset_classes=asset_classes or None,
                    market_types=market_types or None,
                    limit=1,
                )
                if listed:
                    return Target(listed[0]["instrument"], [])
                if sample is None:
                    catalog = identity.catalog_page(
                        venue,
                        kinds=("contract",),
                        asset_classes=asset_classes or None,
                        market_types=market_types or None,
                        include_inactive=False,
                        after=None,
                        limit=1,
                    )
                    if catalog:
                        return Target(catalog[0], [])
            if fallback_venue is None:
                fallback_venue = (venue, scope)
    if fallback_venue is not None:
        venue, scope = fallback_venue
        if identity is not None:
            listed = identity.search(sample or "BTC", venues=[venue], limit=1)
            if listed:
                return Target(listed[0]["instrument"], [])
            if sample is None:
                catalog = identity.catalog_page(
                    venue,
                    kinds=("contract",),
                    asset_classes=None,
                    market_types=None,
                    include_inactive=False,
                    after=None,
                    limit=1,
                )
                if catalog:
                    return Target(catalog[0], [])
        return Target(_synthetic_v1_instrument(venue, scope, sample), [])
    return None


def _derived_sample_target(
    source_id: str,
    row: dict,
    metric: dict,
    entry,
    sample: str | None = None,
    identity=None,
) -> Target:
    """Build a valid ``Target`` with ``key`` populated for testing a ``derived_value`` metric."""
    key = metric["key"]
    binding = metric.get("binding") or "instrument"
    scope = row.get("scope") or {}
    if binding == "global":
        return Target(derived.global_instrument_wire(source_id, key), [], key=key)
    if binding == "asset":
        assets = metric.get("assets") or []
        code = (sample or (assets[0] if assets else "BTC")).strip().upper()
        acs = metric.get("assetClasses") or _scope_asset_classes(scope) or ["crypto"]
        ac = acs[0]
        if ac == "crypto":
            venues = scope.get("venues") or []
            venue = venues[0] if venues else "binance"
            inst = _synthetic_v1_instrument(venue, {**scope, "assetClasses": ["crypto"]}, f"{code}/USDT")
            return Target(inst, [], source_key=code, key=key)
        base_target = sample_target(entry, sample or code, identity, coverage={"rows": [row]}, kind="derived_value")
        if base_target is not None:
            return Target(base_target.instrument, base_target.codes, source_key=code, key=key,
                          environment=base_target.environment)
        inst = _synthetic_v2_instrument("US", code, asset_class=ac, market_type="spot",
                                        calendar_id="24_7", adjustment_eligible=False)
        return Target(inst, [], source_key=code, key=key)
    base_target = sample_target(entry, sample, identity, coverage={"rows": [row]}, kind="derived_value")
    if base_target is not None:
        return Target(base_target.instrument, base_target.codes, source_key=base_target.source_key, key=key,
                      environment=base_target.environment)
    acs = _scope_asset_classes(scope)
    if acs == ["crypto"] or "crypto" in acs:
        venues = scope.get("venues") or []
        venue = venues[0] if venues else source_id
        return Target(_synthetic_v1_instrument(venue, scope, sample), [], key=key)
    markets = scope.get("markets") or []
    market = markets[0] if markets else "US"
    code = sample or SAMPLES.get(market, ("AAPL", "XNYS"))[0]
    calendar = SAMPLES.get(market, ("AAPL", "XNYS"))[1]
    ac = acs[0] if acs else "equity"
    mt = (_scope_market_types(scope) or ["spot"])[0]
    return Target(
        _synthetic_v2_instrument(
            market,
            code,
            asset_class=ac,
            market_type=mt,
            calendar_id=calendar,
            adjustment_eligible=(ac == "equity" and mt == "spot" and market in ADJUSTMENT_MARKETS),
        ),
        [],
        key=key,
    )


def _research_sample_target(
    source_id: str,
    row: dict,
    entry,
    sample: str | None = None,
    identity=None,
) -> Target:
    """Pick a sample target dynamically from a research coverage row's declared scope."""
    kind = row["kind"]
    scope = row.get("scope") or {}
    if kind == "members":
        if sample is None:
            declared = getattr(entry.source, "indices", lambda _sid: [])(source_id)
            if declared and isinstance(declared[0], dict) and isinstance(declared[0].get("index"), dict):
                return Target(declared[0]["index"], [])
        markets = list(scope.get("markets") or ())
        chosen_market = next((m for m in markets if m in INDEX_SAMPLES), markets[0] if markets else "US")
        default_code, calendar = INDEX_SAMPLES.get(chosen_market, (f"^{chosen_market}", "24_7"))
        return Target(
            _synthetic_v2_instrument(
                chosen_market,
                sample or default_code,
                asset_class="index",
                market_type="spot",
                calendar_id=calendar,
                adjustment_eligible=False,
            ),
            [],
        )
    target = sample_target(entry, sample, identity, coverage={"rows": [row]}, kind=kind)
    if target is not None:
        return target
    markets = list(scope.get("markets") or ())
    acs = _scope_asset_classes(scope)
    mts = _scope_market_types(scope)
    if markets:
        market = markets[0]
        ac = acs[0] if acs else "equity"
        mt = mts[0] if mts else "spot"
        return Target(
            _synthetic_v2_instrument(
                market,
                sample or "TEST",
                asset_class=ac,
                market_type=mt,
                calendar_id="24_7",
                adjustment_eligible=False,
            ),
            [],
        )
    if acs and acs[0] == "crypto":
        return Target(_synthetic_v1_instrument(source_id, scope, sample), [])
    return Target(
        _synthetic_v2_instrument(
            "US",
            sample or "AAPL",
            asset_class=acs[0] if acs else "equity",
            market_type=mts[0] if mts else "spot",
            calendar_id="XNYS",
            adjustment_eligible=(not acs or acs[0] == "equity"),
        ),
        [],
    )


def unreachable_of(exc: BaseException) -> tuple[str | None, int | None]:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout", None
    if not isinstance(exc, MarketError):
        return None, None
    details = exc.details or {}
    if details.get("reason") == "local_program_off":
        return "local_program_off", None
    if exc.code == "unauthorized":
        return "key_rejected", exc.status
    if exc.code == "forbidden" and (exc.status == 402 or (exc.details or {}).get("reason") == "unsubscribed"):
        return "unsubscribed", exc.status
    if exc.code == "rate_limited":
        return "rate_limited", exc.status
    if exc.code == "network_unreachable":
        return "network_unreachable", None
    if exc.status is not None:
        return "http_error", exc.status
    return None, None


TEST_PROBLEMS = {
    "timeout": ("source_unavailable", mark("No answer within 10 s")),
    "http_error": ("source_unavailable", mark("The source refused the request")),
    "key_rejected": ("unauthorized", mark("Key rejected")),
    "unsubscribed": ("forbidden", mark("Needs a paid plan")),
    "local_program_off": ("source_unavailable", mark("The program on this computer is not running")),
    "network_unreachable": ("network_unreachable", mark("No network")),
}


class SourceAdmin:
    def __init__(self, market):
        self.market = market
        self.registry = market.registry
        self.last_tests: dict[str, dict] = {}
        self.switching: asyncio.Task | None = None
        self.switched: list[dict] = []

    # ── reading ─────────────────────────────────────────────────────────────

    def state(self, source_id: str) -> tuple[str, dict | None]:
        entry = self.registry.entry(source_id)
        if not self.registry.enabled(source_id):
            return "off", None
        if entry.rejected == "unsubscribed":
            return "unsubscribed", _localized_problem(entry.problem)
        if entry.rejected == "unauthorized" or (entry.coverage is None and entry.problem is not None):
            return "failing", _localized_problem(entry.problem)
        if not self.registry.configured(entry):
            return "not_configured", None
        if entry.coverage is None:
            return "failing", _localized_problem(entry.problem)
        if entry.gate.cool_until > now_ns():
            return "rate_limited", {"code": "rate_limited", "message": t("Rate limited"),
                                    "sourceId": source_id, "status": None, "retryAt": str(entry.gate.cool_until)}
        # A last test that did not get through stands until the next test.
        last = (self.last_tests.get(source_id) or {"tests": [{}]})["tests"][0]
        if last.get("unreachable") in TEST_PROBLEMS:
            code, message = TEST_PROBLEMS[last["unreachable"]]
            message = t(message)
            status = last["httpStatus"]
            if last["unreachable"] == "unsubscribed":
                return "unsubscribed", {"code": code, "message": message,
                                        "sourceId": source_id, "status": status, "retryAt": None}
            if status in (403, 451) and entry.descriptor["credentials"] != "required":
                code, message = "forbidden", t("Blocked in your region. Change your proxy.")
            if last["unreachable"] == "local_program_off":
                name = entry.descriptor["name"]
                message = t("{Program} isn't running. It reconnects once you open it.", Program=name)
                problem = {"code": "local_program_off", "message": message,
                           "sourceId": source_id, "status": status, "retryAt": None}
                if hasattr(entry.source, "launch_plan"):
                    problem["remedy"] = {"label": t("Start {Program}", Program=name),
                                         "action": "market.launch_source", "input": {"source": source_id}}
                return "failing", problem
            return "failing", {"code": code, "message": message,
                               "sourceId": source_id, "status": status, "retryAt": None}
        # A real request or live stream that did not get through, until one does (a test that gets through counts).
        if entry.failed is not None:
            return "failing", _localized_problem(entry.failed)
        # Working only once it answered: a test that got through, or a real request or live stream since Market started.
        if last.get("latencyMs") is None and entry.reached is None:
            return "untested", None
        return "working", None

    @staticmethod
    def _scope_signatures(entry) -> list[tuple[str, frozenset[str], frozenset[str], frozenset[str]]]:
        cov = entry.coverage or entry.descriptor.get("withKey") or {}
        out: list[tuple[str, frozenset[str], frozenset[str], frozenset[str]]] = []
        for cov_row in (cov.get("rows") or ()):
            kind = str(cov_row.get("kind") or "")
            if not kind or kind == "listings":
                continue
            scope = cov_row.get("scope") or {}
            places = frozenset(
                str(p).lower()
                for p in (*(scope.get("markets") or ()), *(scope.get("venues") or ()))
                if p
            )
            assets = frozenset(str(a).lower() for a in (scope.get("assetClasses") or ()) if a)
            mtypes = frozenset(str(m).lower() for m in (scope.get("marketTypes") or ()) if m)
            out.append((kind, places, assets, mtypes))
        return out

    @staticmethod
    def _sigs_overlap(
        a: tuple[str, frozenset[str], frozenset[str], frozenset[str]],
        b: tuple[str, frozenset[str], frozenset[str], frozenset[str]],
    ) -> bool:
        if a[0] != b[0]:
            return False
        if a[1] and b[1] and not (a[1] & b[1]):
            return False
        if a[2] and b[2] and not (a[2] & b[2]):
            return False
        if a[3] and b[3] and not (a[3] & b[3]):
            return False
        return True

    def source_category(self, source_id: str) -> str:
        """Declaratively group a source into one of 5 UX categories from its declared metadata."""
        entry = self.registry.entry(source_id)
        desc = entry.descriptor
        declared_category = desc.get("category")
        if isinstance(declared_category, str) and declared_category in (
            "equities",
            "fx_local",
            "paid",
            "crypto",
            "reference",
        ):
            return declared_category
        kinds = set(desc.get("kinds") or ())
        assets = set(desc.get("assetClasses") or ())
        cov_rows = (entry.coverage or desc.get("withKey") or {}).get("rows") or ()
        if desc.get("paid") or self.registry.is_usage_billed(entry):
            return "paid"
        if desc.get("localGateway") or (assets and assets <= {"fx", "precious_metal"}):
            return "fx_local"
        has_venue_bars = any(
            r.get("kind") == "bars" and bool((r.get("scope") or {}).get("venues"))
            for r in cov_rows
        )
        if has_venue_bars or ("bars" in kinds and "crypto" in assets):
            return "crypto"
        if not (kinds & {"bars", "quotes", "trades"}):
            return "reference"
        return "equities"

    def has_competing_overlap(self, source_id: str) -> bool:
        """True iff another registered source meaningfully competes for this source's (place, kind) coverage."""
        entry = self.registry.entry(source_id)
        my_sigs = self._scope_signatures(entry)
        if not my_sigs:
            return False
        my_kinds = set(entry.descriptor.get("kinds") or ())
        my_is_supplement_default = (
            self.registry.is_usage_billed(entry)
            or self.registry.is_unkeyed_paid(entry)
            or self.registry.default_role(entry) == "supplement"
        )
        for other_id, other in self.registry.entries.items():
            if other_id == source_id:
                continue
            other_kinds = set(other.descriptor.get("kinds") or ())
            other_is_supplement_default = (
                self.registry.is_usage_billed(other)
                or self.registry.is_unkeyed_paid(other)
                or self.registry.default_role(other) == "supplement"
            )
            # A venue's sole bars source is not made "competing" merely because an optional/supplement
            # microstructure-only archive overlaps its trades/order_book.
            if (
                not my_is_supplement_default
                and other_is_supplement_default
                and "bars" in my_kinds
                and "bars" not in other_kinds
            ):
                continue
            other_sigs = self._scope_signatures(other)
            if any(self._sigs_overlap(a, b) for a in my_sigs for b in other_sigs):
                return True
        return False

    def row(self, source_id: str) -> dict:
        entry = self.registry.entry(source_id)
        state, problem = self.state(source_id)
        key = entry.source.key_configured if entry.descriptor["credentials"] != "none" else None
        return {
            "source": self.market.source_ref(source_id),
            "state": state,
            "problem": problem,
            "keyConfigured": key,
            "paid": bool(entry.descriptor.get("paid")),
            "enabled": self.registry.enabled(source_id),
            "role": self.registry.role(source_id),
            "defaultRole": self.registry.default_role(entry),
            "usageBilled": self.registry.is_usage_billed(entry),
            "hasCompetingOverlap": self.has_competing_overlap(source_id),
            "category": self.source_category(source_id),
            "openTarget": f"source:{source_id}",
        }

    def selection(self, market: str | None = None) -> list[dict]:
        markets = [market] if market else ["US", "CN", "HK", "TW"]
        out = []
        for name in markets:
            probe = {"identityVersion": 2, "venueId": name, "assetClass": "equity", "marketType": "spot"}
            for kind in MARKET_KINDS:
                spans = (("daily", "1d"), ("intraday", "1m")) if kind == "bars" else ((None, None),)
                for label, timeframe in spans:
                    ranked = self.registry.rank(probe, kind, timeframe, history=kind != "listings")
                    if not ranked and kind != "bars":
                        continue
                    item = {"market": name, "kind": kind, "source": None, "reason": t("No enabled source covers it")}
                    if ranked:
                        item.update(source=self.market.source_ref(ranked[0][0]),
                                    reason=self.reason(ranked, probe, kind, timeframe))
                    if label:
                        item["timeframes"] = label
                    out.append(item)
        if not market:
            extra_probes = [
                ("FX", {"identityVersion": 2, "venueId": "FX", "assetClass": "fx", "marketType": "spot"}, ("bars",)),
                ("COIN", {"identityVersion": 2, "venueId": "COIN", "assetClass": "crypto", "marketType": "spot"},
                 ("listings", "market_cap")),
            ]
            for name, probe, kinds in extra_probes:
                for kind in kinds:
                    ranked = self.registry.rank(probe, kind, "1d" if kind == "bars" else None,
                                                history=kind != "listings")
                    if ranked:
                        out.append({"market": name, "kind": kind, "source": self.market.source_ref(ranked[0][0]),
                                    "reason": self.reason(ranked, probe, kind, "1d" if kind == "bars" else None)})
            for source_id, entry in sorted(self.registry.entries.items()):
                if not self.registry.usable(entry) or not entry.coverage:
                    continue
                for row in entry.coverage.get("rows") or ():
                    venues = (row.get("scope") or {}).get("venues") or ()
                    if source_id in venues and row.get("kind") == "bars":
                        probe = {"identityVersion": 1, "venueId": source_id, "assetClass": "crypto", "marketType": "spot"}
                        ranked = self.registry.rank(probe, "bars", "1d")
                        if ranked and ranked[0][0] == source_id:
                            out.append({"market": self.market.source_ref(source_id)["name"], "kind": "bars",
                                        "source": self.market.source_ref(source_id),
                                        "reason": self.reason(ranked, probe, "bars", "1d")})
                        break
        return out[:120]

    def reason(self, ranked: list, probe: dict, kind: str, timeframe: str | None) -> str:
        first_id, first = ranked[0]
        if len(ranked) == 1:
            return t("The only enabled source that covers it")
        second_id, second = ranked[1]
        now = now_ns()

        def earliest(item):
            return min((period_start(p, "last", now) for p in (item.get("periods") or ())), default=now)

        if earliest(first) < earliest(second):
            return t("Deeper history than {source}", source=self.market.source_ref(second_id)["name"])
        if first.get("live") != second.get("live") and first.get("live") == "realtime":
            return t("Realtime")
        if "bulk" in self.registry.entry(first_id).descriptor["supports"]:
            return t("Answers many instruments per request")
        return t("Ranks before {source}", source=self.market.source_ref(second_id)["name"])

    async def read(self, value: dict) -> dict:
        view = value["view"]
        result = {"sources": [], "selection": [], "details": None, "nextCursor": None}
        if view == "list":
            ids = sorted(self.registry.entries)
            offset = int(value.get("cursor") or 0)
            result["sources"] = [self.row(source_id) for source_id in ids[offset:offset + PAGE]]
            result["nextCursor"] = str(offset + PAGE) if offset + PAGE < len(ids) else None
        elif view == "selection":
            result["selection"] = self.selection(value.get("market"))
        else:
            source_id = value["source"]
            if source_id not in self.registry.entries:
                raise MarketError("not_found", t("No data source {source_id}", source_id=source_id))
            result["sources"] = [self.row(source_id)]
            result["details"] = await in_worker(self.details, source_id)
        return result

    def details(self, source_id: str, *, include_status_detail: bool = True) -> dict:
        entry = self.registry.entry(source_id)
        declared = entry.descriptor.get("settings") or []
        secret = {item["name"] for item in declared if item.get("secret")}
        values: dict[str, Any] = {
            item["name"]: item["default"]
            for item in declared
            if not item.get("secret") and item.get("default") is not None
        }
        values.update({
            k: v for k, v in entry.source.settings.items()
            if k not in secret and v is not None
        })
        if isinstance(entry.source, MeteredSource):
            values["requestsPerMinute"] = entry.source.rpm
        configured_set = getattr(entry.source, "configured_secrets", None)
        if isinstance(configured_set, set) and entry.source.secret_settings:
            configured_secrets = [item["name"] for item in declared if item.get("secret") and item["name"] in configured_set]
        elif isinstance(configured_set, set) and configured_set:
            configured_secrets = [item["name"] for item in declared if item.get("secret") and item["name"] in configured_set]
        elif entry.source.key_configured:
            configured_secrets = [item["name"] for item in declared if item.get("secret")]
        else:
            configured_secrets = []
        settings = {"schema": declared, "values": values, "configuredSecrets": configured_secrets}
        coverage = entry.coverage or entry.descriptor.get("withKey") or {
            "rows": [], "concurrency": 1, "requestsPerMinute": None, "plan": None, "requestsPerDay": None,
            "subscriptionsPerConnection": None}
        local = bool(entry.descriptor.get("localGateway"))
        if local:
            route_via = "this computer (127.0.0.1)"
        else:
            net = self.market.source_network_view(source_id)
            if net["mode"] == "direct":
                route_via = "direct"
            elif net["mode"] == "custom":
                route_via = f"{net['protocol']}://{net['host']}:{net['port']}"
            else:
                route_via = "global proxy setting"
        out: dict[str, Any] = {
            "coverage": coverage,
            "settings": settings,
            "lastTest": self.last_tests.get(source_id),
            "route": {"via": route_via},
            "wouldUse": [],
            "adds": [],
        }
        if include_status_detail:
            detail_key = getattr(entry.source, "status_detail_key", None)
            if detail_key:
                detail = entry.source.status_detail(source_id)
                if detail is not None:
                    out[detail_key] = detail
        return out

    # ── writing ─────────────────────────────────────────────────────────────

    async def write(self, value: dict, call_ctx=None) -> dict:
        operation = value["operation"]
        op = operation["op"]
        if op in ("enable", "disable", "set_role"):
            source_id = operation["source"]
            entry = self.registry.entry(source_id)
            if op == "set_role":
                target_role = operation["role"]
                self.registry.set_role(source_id, target_role, call_ctx)
                turning_off = target_role == "disabled"
            else:
                self.registry.set_enabled(source_id, op == "enable", call_ctx)
                turning_off = op == "disable"
            if turning_off:
                entry.problem = None
                entry.failed = None
                self.market.board.clear_source_errors(source_id)
                if self.market.sessions is not None:
                    self.market.sessions.fail_source(
                        source_id,
                        "source_unavailable",
                        t("Data source {source} was disabled", source=source_id),
                    )
            else:
                await self.registry.refresh(source_id)
                if entry.source.supports("catalog"):
                    self.market.instruments.start_loading()
                self.start_switch()
            return {"tests": [], "changed": True}
        if op == "configure":
            await self.configure(operation["source"], operation["settings"], allow_secrets=False, call=call_ctx)
            return {"tests": [], "changed": True}
        if op == "test":
            tests = [await self.test(source_id, operation.get("sample")) for source_id in operation["sources"]]
            return {"tests": tests, "changed": False}
        if op == "test_all":
            return {"tests": await self.test_all(), "changed": False}
        if op == "reconnect":
            source_id = operation["source"]
            entry = self.registry.entry(source_id)
            await entry.source.close()
            self.registry.set_rejected(source_id, None)
            entry.problem = None
            entry.failed = None
            entry.denied_kinds.clear()
            if isinstance(entry.source, ExtensionSource):
                await self.market._init_extension_source(source_id, load_catalogs=True)
            else:
                await entry.source.load_secrets(source_id)
                await self.registry.refresh(source_id)
                if entry.source.supports("catalog") and self.registry.usable(entry):
                    self.market.instruments.start_loading()
            return {"tests": [], "changed": True}
        raise MarketError("invalid_input", t("Unknown operation {op}", op=op))

    async def configure(self, source_id: str, values: dict, *, allow_secrets: bool, call=None,
                        defer_switch: bool = False) -> dict:
        """Settings checked against the source's declaration; secret fields only from the Market panel."""
        entry = self.registry.entry(source_id)
        declared = {item["name"]: item for item in entry.descriptor.get("settings") or []}
        for name, item in values.items():
            spec = declared.get(name)
            if spec is None:
                raise MarketError("invalid_input", t("{source_id} has no setting {name}", source_id=self.market.source_ref(source_id)["name"], name=name))
            if spec.get("secret") and not allow_secrets:
                raise MarketError("invalid_input", t("{name} is secret: enter it in the Market panel", name=name))
            kind = spec["type"]
            if item is not None and ((kind == "integer" and type(item) is not int)
                                     or (kind == "boolean" and not isinstance(item, bool))
                                     or (kind in ("string", "choice") and not isinstance(item, str))
                                     or (kind == "choice" and item not in (spec.get("choices") or ()))):
                raise MarketError("invalid_input", t("{source_id}.{name} must be a {kind}", source_id=self.market.source_ref(source_id)["name"], name=name, kind=kind))
        result = await entry.source.configure(source_id, values)
        plain_keys = [k for k in values if not declared[k].get("secret")]
        if plain_keys:
            plain = {k: entry.source.settings[k] for k in plain_keys if k in entry.source.settings}
            self.registry.set_settings(source_id, plain, call, fields=set(plain_keys))
        self.registry.set_rejected(source_id, None)
        entry.problem = None
        entry.failed = None
        entry.denied_kinds.clear()
        self.last_tests.pop(source_id, None)
        await self.registry.refresh(source_id)
        if not defer_switch:
            if any(declared[name].get("secret") for name in values) and entry.source.key_configured:
                if entry.source.supports("catalog"):
                    self.market.instruments.start_loading()
                if hasattr(entry.source, "code_history"):
                    self.market.track_task(asyncio.ensure_future(self.market.load_code_history(force=True)))
            self.start_switch()
        return result

    async def revert(self, call_id, direction):
        source, section, fields, values = self.registry.preferences.change(call_id, direction)
        entry = self.registry.entry(source)
        if section == "settings":
            await entry.source.configure(source, {key: values.get(key) for key in fields})
            for key in fields - values.keys():
                entry.source.settings.pop(key, None)
        self.registry.preferences.write(source, section, fields, values)
        self.registry.set_rejected(source, None)
        entry.denied_kinds.clear()
        await self.registry.refresh(source)
        self.start_switch()

    # ── tests ───────────────────────────────────────────────────────────────

    def _record_probe_error(self, source_id: str, entry, exc: BaseException) -> None:
        """Record auth/plan/transport failures discovered by test/probe on the registry entry."""
        if not isinstance(exc, MarketError):
            return
        if exc.code == "unauthorized":
            self.registry.set_rejected(source_id, "unauthorized", exc.problem())
        elif exc.code == "forbidden" and exc.status != 451 and entry.descriptor["credentials"] == "required":
            self.registry.set_rejected(source_id, "unsubscribed", exc.problem())
        self.registry.unreached(source_id, exc)

    async def probe(self, source_id: str) -> dict:
        """One sample request: latency or why it did not get through."""
        entry = self.registry.entry(source_id)
        result = {"source": source_id, "latencyMs": None, "unreachable": None, "httpStatus": None, "passed": 0,
                  "failed": []}
        if not self.registry.configured(entry):
            result["unreachable"] = "key_missing"
            return result
        started = time.perf_counter()
        try:
            await asyncio.wait_for(self._sample(source_id, entry), TEST_SECONDS)
        except (TimeoutError, MarketError) as exc:
            self._record_probe_error(source_id, entry, exc)
            reason, status = unreachable_of(exc)
            result.update(unreachable=reason, httpStatus=status)
            if reason is None:
                result["failed"].append({"check": "sample", "detail": str(getattr(exc, "message", exc))[:300]})
            else:
                result["latencyMs"] = None
            return result
        entry.rejected = None
        entry.problem = None
        self.registry.reached(source_id)
        result["latencyMs"] = int((time.perf_counter() - started) * 1000)
        result["passed"] = 1
        return result

    async def _resolve_sample_target(
        self,
        source_id: str,
        entry,
        coverage: dict,
        *,
        kind: str | None = None,
        sample: str | None = None,
        catalog_cache: dict[str, list[dict]] | None = None,
    ) -> Target | None:
        target = sample_target(entry, sample, self.market.identity, coverage=coverage, kind=kind)
        if target is None or sample is not None or not entry.source.supports("catalog"):
            return target
        inst = target.instrument
        if inst.get("identityVersion") != 1:
            return target
        venue = str(inst.get("venueId") or "")
        if not venue:
            return target
        if self.market.identity.catalog_page(
            venue, kinds=("contract",), asset_classes=None, market_types=None, include_inactive=False, after=None, limit=1,
        ):
            return target
        cache = catalog_cache if catalog_cache is not None else {}
        if venue not in cache:
            try:
                candidates, _ = await asyncio.wait_for(
                    entry.source.catalog(source_id, {"venues": [venue]}, "production", None),
                    TEST_SECONDS,
                )
            except (TimeoutError, MarketError):
                candidates = []
            cache[venue] = [
                c["instrument"] for c in (candidates or ())
                if isinstance(c, dict) and c.get("type") == "contract" and isinstance(c.get("instrument"), dict)
            ]
        contracts = cache[venue]
        if not contracts:
            return target
        wanted_ac = inst.get("assetClass")
        wanted_mt = inst.get("marketType")
        picked = next(
            (c for c in contracts if (not wanted_ac or c.get("assetClass") == wanted_ac)
             and (not wanted_mt or c.get("marketType") == wanted_mt)),
            contracts[0],
        )
        try:
            real_wire = MarketInstrument(
                identityVersion=1,
                **{k: v for k, v in picked.items() if k != "instrumentId"},
            ).wire_dict()
        except (TypeError, ValueError):
            return target
        return Target(real_wire, [])

    async def _sample(self, source_id: str, entry) -> Any:
        source = entry.source
        custom = getattr(source, "probe", None)
        if custom is not None:
            sample = await custom(source_id)
            if sample is not NotImplemented:
                return sample
        supports = entry.descriptor["supports"]
        coverage = None
        catalog_cache: dict[str, list[dict]] = {}

        async def _cov() -> dict:
            nonlocal coverage
            if coverage is None:
                coverage = entry.coverage or await source.describe(source_id)
            return coverage

        if "history" in supports:
            cov = await _cov()
            rows = cov.get("rows") or []
            period_rows = [r for r in rows if r.get("kind") != "derived_value" and r.get("periods")]
            target = await self._resolve_sample_target(source_id, entry, cov, catalog_cache=catalog_cache)
            row = (
                next((r for r in period_rows if _in_scope(r.get("scope") or {}, target.instrument)), None)
                if target is not None
                else None
            ) or (period_rows[0] if period_rows else None)
            if target is not None and row is not None:
                timeframe = row["periods"][-1]["timeframe"]
                now = now_ns()
                return await source.history(source_id, target, row["kind"], timeframe, "last", now - 10 * DAY_NS, now)
            derived_row = next((r for r in rows if r.get("kind") == "derived_value" and r.get("metrics")), None)
            if derived_row is not None:
                metric = derived_row["metrics"][0]
                d_target = _derived_sample_target(source_id, derived_row, metric, entry, None, self.market.identity)
                m_periods = derived.metric_periods(derived_row, metric)
                timeframe = m_periods[-1]["timeframe"] if m_periods else None
                now = now_ns()
                span = 365 * DAY_NS if timeframe in ("1mo", "1y") else 10 * DAY_NS
                return await source.history(source_id, d_target, "derived_value", timeframe, "last", now - span, now)
        if "quotes" in supports:
            cov = await _cov()
            q_target = await self._resolve_sample_target(source_id, entry, cov, kind="quotes", catalog_cache=catalog_cache)
            if q_target is not None:
                return await source.quotes(source_id, [q_target], "rolling_24h")
        if "catalog" in supports:
            cov = await _cov()
            rows = cov.get("rows") or []
            scope = (rows[0].get("scope") or {}) if rows else {}
            return await source.catalog(source_id, scope, "production", None)
        if "research" in supports:
            cov = await _cov()
            rows = cov.get("rows") or []
            row = next(
                (r for r in rows if r.get("kind") in research_mod.STORED or r.get("kind") in research_mod.KINDS),
                rows[0] if rows else None,
            )
            if row is not None:
                from .financials_norm import ResearchPayload

                target = _research_sample_target(source_id, row, entry, None, self.market.identity)
                returned = await source.research(source_id, target, row["kind"])
                raw_rows = returned.rows if isinstance(returned, ResearchPayload) else returned
                return research_mod.validate_research_rows(
                    row["kind"],
                    raw_rows,
                    source_id=source_id,
                    strict_columns=isinstance(source, ExtensionSource),
                )
        return await source.describe(source_id)

    async def test_all(self) -> list[dict]:
        ids = sorted(self.registry.entries)
        results = await asyncio.gather(*(self.probe(source_id) for source_id in ids))
        for item in results:
            self.last_tests[item["source"]] = {"tests": [item], "changed": False}
        return list(results)[:100]

    async def test(self, source_id: str, sample: str | None = None) -> dict:
        """The conformance checks every source gets (see the module docstring); the result stands until the next
        test, whether it got through or not."""
        result = await self._checks(source_id, sample)
        self.last_tests[source_id] = {"tests": [result], "changed": False}
        return result

    async def _checks(self, source_id: str, sample: str | None) -> dict:
        entry = self.registry.entry(source_id)
        source = entry.source
        result = {"source": source_id, "latencyMs": None, "unreachable": None, "httpStatus": None, "passed": 0,
                  "failed": []}
        failed = result["failed"]

        def check(name: str, ok: bool, detail: str = "") -> None:
            if ok:
                result["passed"] += 1
            elif len(failed) < 20:
                failed.append({"check": name, "detail": detail[:300]})

        if not self.registry.configured(entry):
            result["unreachable"] = "key_missing"
            return result
        latencies = []
        try:
            started = time.perf_counter()
            coverage = await asyncio.wait_for(source.describe(source_id), TEST_SECONDS)
            latencies.append(time.perf_counter() - started)
        except (TimeoutError, MarketError) as exc:
            self._record_probe_error(source_id, entry, exc)
            reason, status = unreachable_of(exc)
            result.update(unreachable=reason or "http_error", httpStatus=status)
            return result
        rows = coverage.get("rows") or []
        check("describe", bool(rows) and all("scope" in r and "kind" in r and "live" in r for r in rows),
              "describe() must give rows with scope, kind and live")
        derived_rows = [r for r in rows if r.get("kind") == "derived_value"]
        if derived_rows:
            derived_err = ""
            for d_row in derived_rows:
                errs = derived.validate_derived_coverage_row(source_id, d_row)
                if errs:
                    derived_err = "; ".join(errs)
                    break
            check("derived_metrics", not derived_err, derived_err)
        bar_periods = [(r["kind"], p) for r in rows for p in (r.get("periods") or ()) if r["kind"] == "bars"]
        derived_tfs: list[str] = []
        derived_periods_valid = True
        for r in derived_rows:
            for m in (r.get("metrics") or ()):
                try:
                    for p in derived.metric_periods(r, m):
                        derived_tfs.append(p["timeframe"])
                except ValueError:
                    derived_periods_valid = False

        def _valid_derived_tf(tf: str) -> bool:
            try:
                normalize_timeframe(tf)
                return True
            except ValueError:
                return False

        check(
            "periods",
            derived_periods_valid
            and all(timeframe_nanoseconds(p["timeframe"]) for _k, p in bar_periods)
            and all(_valid_derived_tf(tf) for tf in derived_tfs),
            "every period needs a known timeframe",
        )
        supports = entry.descriptor["supports"]
        usage_billed = bool(getattr(source, "usage_billed", False))
        catalog_cache: dict[str, list[dict]] = {}
        target = await self._resolve_sample_target(
            source_id, entry, coverage, kind="bars", sample=sample, catalog_cache=catalog_cache,
        )
        testable_derived = [r for r in derived_rows if r.get("metrics")]
        quotes_rows = [r for r in rows if r.get("kind") == "quotes"]
        research_rows = [
            r for r in rows if r.get("kind") in research_mod.STORED or r.get("kind") in research_mod.KINDS
        ]

        ran_any = False
        if not usage_billed and target is not None and bar_periods and "history" in supports:
            matching_periods = [
                (r["kind"], p)
                for r in rows
                if r["kind"] == "bars" and _in_scope(r.get("scope") or {}, target.instrument)
                for p in (r.get("periods") or ())
            ]
            kind, period = min(matching_periods or bar_periods, key=lambda item: timeframe_nanoseconds(item[1]["timeframe"]))
            timeframe = period["timeframe"]
            step = timeframe_nanoseconds(timeframe)
            now = now_ns()
            rows_per_request = int(period.get("requestRows") or 1000)
            span = min(2 * rows_per_request * step + 3 * DAY_NS, 30 * DAY_NS)
            start = max(now - span, depth_start(period["depth"], now))
            try:
                started = time.perf_counter()
                first = await asyncio.wait_for(source.history(source_id, target, kind, timeframe, "last", start, now),
                                               TEST_SECONDS)
                latencies.append(time.perf_counter() - started)
            except (TimeoutError, MarketError) as exc:
                self._record_probe_error(source_id, entry, exc)
                reason, status = unreachable_of(exc)
                result.update(unreachable=reason, httpStatus=status)
                if reason is None:
                    check("history", False, f"sample history failed: {getattr(exc, 'message', exc)}")
                return result
            entry.rejected = None
            entry.problem = None
            self.registry.reached(source_id)
            ran_any = True
            columns = first.columns
            times = columns.get("time") if columns else None
            has_rows = times is not None and len(times) > 0
            check("columns", all(name in columns for name in ("time", "close_time", "open", "high", "low", "close",
                                                              "volume")), "history must give time, close_time, OHLCV")
            if has_rows:
                values = [int(t) for t in times]
                check("order", all(a < b for a, b in zip(values, values[1:], strict=False)),
                      "times must increase without repeats")
                nanoseconds = min(values) > 10**17
                check("time_unit", nanoseconds and int(columns["close_time"][0]) > values[0],
                      f"times must be UTC nanoseconds (first {values[0]}); closeTime after time")
                if nanoseconds:  # a window check on misread times would only repeat the unit failure
                    check("window", min(values) >= start and max(values) < now, "rows must lie inside the asked window")
            if first.next is not None:
                try:
                    second = await asyncio.wait_for(
                        source.history(source_id, target, kind, timeframe, "last", int(first.next), now), TEST_SECONDS)
                    second_times = second.columns.get("time") if second.columns else None
                    later = [int(t) for t in second_times] if second_times is not None else []
                    earlier = [int(t) for t in times] if has_rows else []
                    overlap = bool(later and earlier and min(later) <= max(earlier))
                    check("paging", not overlap and (not later or min(later) >= int(first.next)),
                          "the next page repeats rows of the previous one" if overlap
                          else "the next page starts before the continuation point")
                except (TimeoutError, MarketError) as exc:
                    check("paging", False, f"the next page failed: {getattr(exc, 'message', exc)}")
            unknown = _unknown_target(target)
            try:
                empty = await asyncio.wait_for(source.history(source_id, unknown, kind, timeframe, "last", start, now),
                                               TEST_SECONDS)
                check("errors", not bars.length(empty.columns), "an unknown code must give no rows or not_found")
            except MarketError:
                check("errors", True)
            except TimeoutError:
                check("errors", False, "an unknown code did not answer in time")
            except Exception as exc:  # noqa: BLE001 - a source must answer with a Market error code
                check("errors", False, f"an unknown code raised {type(exc).__name__} instead of a Market error code")

        def fail_probe(check_name: str, label: str, exc: BaseException) -> bool:
            """Record a probe exception; return True if this was the first probe and _checks should return early."""
            self._record_probe_error(source_id, entry, exc)
            reason, status = unreachable_of(exc)
            if not ran_any:
                result.update(unreachable=reason, httpStatus=status)
                if reason is None:
                    check(check_name, False, f"{label}: {getattr(exc, 'message', exc)}")
                return True
            check(check_name, False, f"{label}: {getattr(exc, 'message', exc)}")
            return False

        if not usage_billed and testable_derived and "history" in supports:
            abort, ran_any = await self._probe_derived_value(
                source_id, entry, testable_derived[0], sample, check, latencies, fail_probe, ran_any,
            )
            if abort:
                return result

        if not usage_billed and "quotes" in supports and quotes_rows and (not ran_any or isinstance(source, ExtensionSource)):
            abort, ran_any = await self._probe_quotes(
                source_id, entry, quotes_rows, sample, check, latencies, fail_probe, ran_any, catalog_cache,
            )
            if abort:
                return result

        if not usage_billed and "research" in supports and research_rows and (not ran_any or isinstance(source, ExtensionSource)):
            custom_probe = getattr(source, "probe", None)
            if not isinstance(source, ExtensionSource) and custom_probe is not None:
                try:
                    started = time.perf_counter()
                    await asyncio.wait_for(custom_probe(source_id), TEST_SECONDS)
                    latencies.append(time.perf_counter() - started)
                except (TimeoutError, MarketError) as exc:
                    if fail_probe("research", "sample research failed", exc):
                        return result
                else:
                    entry.rejected = None
                    entry.problem = None
                    self.registry.reached(source_id)
                    check("research", True)
                    ran_any = True
            else:
                abort, ran_any = await self._probe_research(
                    source_id, entry, research_rows[0], sample, check, latencies, fail_probe, ran_any,
                )
                if abort:
                    return result

        if not ran_any:
            try:
                started = time.perf_counter()
                await asyncio.wait_for(self._sample(source_id, entry), TEST_SECONDS)
                latencies.append(time.perf_counter() - started)
            except (TimeoutError, MarketError) as exc:
                fail_probe("sample", "sample check failed", exc)
                return result
            entry.rejected = None
            entry.problem = None
            self.registry.reached(source_id)
            result["latencyMs"] = int(1000 * latencies[-1])
            return result

        result["latencyMs"] = int(1000 * sorted(latencies)[len(latencies) // 2])
        return result

    async def _probe_derived_value(
        self, source_id: str, entry, d_row: dict, sample: str | None,
        check, latencies: list[float], fail_probe, ran_any: bool,
    ) -> tuple[bool, bool]:
        import numpy as np

        metric = d_row["metrics"][0]
        d_target = _derived_sample_target(source_id, d_row, metric, entry, sample, self.market.identity)
        try:
            m_periods = derived.metric_periods(d_row, metric)
        except ValueError:
            m_periods = []
        d_period = m_periods[0] if m_periods else None
        d_tf = d_period["timeframe"] if d_period is not None else None
        d_step = timeframe_nanoseconds(d_tf) if d_tf else None
        now = now_ns()
        if d_step is not None:
            rpr = int((d_period or {}).get("requestRows") or 1000)
            d_span = min(2 * rpr * d_step + 3 * DAY_NS, 30 * DAY_NS)
        else:
            d_span = 365 * DAY_NS
        raw_depth = (d_period or {}).get("depth")
        depth_floor = 0 if not raw_depth or raw_depth == "all" else depth_start(raw_depth, now)
        d_start = max(now - d_span, depth_floor)
        try:
            started = time.perf_counter()
            d_first = await asyncio.wait_for(
                entry.source.history(source_id, d_target, "derived_value", d_tf, "last", d_start, now),
                TEST_SECONDS,
            )
            latencies.append(time.perf_counter() - started)
        except (TimeoutError, MarketError) as exc:
            return fail_probe("derived_history", "sample derived_value failed", exc), ran_any

        entry.rejected = None
        entry.problem = None
        self.registry.reached(source_id)
        d_cols = d_first.columns
        d_times = d_cols.get("time") if d_cols else None
        d_vals = d_cols.get("value") if d_cols else None
        check("derived_columns", d_times is not None and d_vals is not None,
              "derived_value history must give time and value columns")
        if d_times is not None and d_vals is not None and len(d_times) > 0:
            t_list = [int(v) for v in d_times]
            check("derived_order", all(a < b for a, b in zip(t_list, t_list[1:], strict=False)),
                  "derived_value times must strictly increase without repeats")
            nanoseconds = min(t_list) > 10**17
            check("derived_time_unit", nanoseconds,
                  f"derived_value times must be UTC nanoseconds (first {t_list[0]})")
            if nanoseconds:
                check("derived_window", min(t_list) >= d_start and max(t_list) < now,
                      "derived_value rows must lie inside the asked window")
            arr = np.asarray(d_vals, dtype=np.float64)
            check("derived_values", bool(np.isfinite(arr).all()),
                  "derived_value values must be finite float64 (no NaN or Inf)")
        if d_first.next is not None:
            try:
                d_second = await asyncio.wait_for(
                    entry.source.history(source_id, d_target, "derived_value", d_tf, "last", int(d_first.next), now),
                    TEST_SECONDS,
                )
                s_times = d_second.columns.get("time") if d_second.columns else None
                later = [int(v) for v in s_times] if s_times is not None else []
                earlier = [int(v) for v in d_times] if d_times is not None and len(d_times) > 0 else []
                overlap = bool(later and earlier and min(later) <= max(earlier))
                check("derived_paging", not overlap and (not later or min(later) >= int(d_first.next)),
                      "the next derived_value page repeats rows" if overlap
                      else "the next derived_value page starts before continuation point")
            except (TimeoutError, MarketError) as exc:
                check("derived_paging", False, f"the next derived_value page failed: {getattr(exc, 'message', exc)}")
        return False, True

    async def _probe_quotes(
        self, source_id: str, entry, quotes_rows: list[dict], sample: str | None,
        check, latencies: list[float], fail_probe, ran_any: bool,
        catalog_cache: dict[str, list[dict]] | None = None,
    ) -> tuple[bool, bool]:
        q_target = await self._resolve_sample_target(
            source_id, entry, {"rows": quotes_rows}, kind="quotes", sample=sample, catalog_cache=catalog_cache,
        )
        if q_target is None:
            return False, ran_any
        try:
            started = time.perf_counter()
            q_res = await asyncio.wait_for(entry.source.quotes(source_id, [q_target], "rolling_24h"), TEST_SECONDS)
            latencies.append(time.perf_counter() - started)
        except (TimeoutError, MarketError) as exc:
            return fail_probe("quotes", "sample quotes failed", exc), ran_any
        iid = q_target.instrument["instrumentId"]
        q_item = q_res.get(iid) if isinstance(q_res, dict) else None
        ok_quote = isinstance(q_item, dict) and (q_item.get("quote") is not None or q_item.get("problem") is not None)
        check("quotes", ok_quote, "quotes() must return a quote or problem for the requested instrument")
        if ok_quote:
            entry.rejected = None
            entry.problem = None
            self.registry.reached(source_id)
            return False, True
        return False, ran_any

    async def _probe_research(
        self, source_id: str, entry, r_row: dict, sample: str | None,
        check, latencies: list[float], fail_probe, ran_any: bool,
    ) -> tuple[bool, bool]:
        r_target = _research_sample_target(source_id, r_row, entry, sample, self.market.identity)
        try:
            from .financials_norm import ResearchPayload

            started = time.perf_counter()
            r_ans = await asyncio.wait_for(entry.source.research(source_id, r_target, r_row["kind"]), TEST_SECONDS)
            latencies.append(time.perf_counter() - started)
            r_rows = r_ans.rows if isinstance(r_ans, ResearchPayload) else r_ans
            research_mod.validate_research_rows(
                r_row["kind"],
                r_rows,
                source_id=source_id,
                strict_columns=isinstance(entry.source, ExtensionSource),
            )
        except (TimeoutError, MarketError) as exc:
            return fail_probe("research", "sample research failed", exc), ran_any
        entry.rejected = None
        entry.problem = None
        self.registry.reached(source_id)
        check("research", True)
        return False, True

    # ── switching ───────────────────────────────────────────────────────────

    def start_switch(self) -> asyncio.Task:
        """Start (or restart after the current one) moving stored series to their best source."""
        previous = self.switching

        async def run():
            if previous is not None and not previous.done():
                await asyncio.gather(previous, return_exceptions=True)
            return await self.switch()

        self.switching = self.market.track_task(asyncio.ensure_future(run()))
        return self.switching

    def moves(self) -> list[tuple]:
        """Compute safe background source upgrades via the shared ``Planner``."""
        return self.market.data.planner.plan_background_moves()

    async def switch(self) -> list[dict]:
        from vocabulary.instruments import MarketInstrument, ohlcv_series

        from .data import FetchPlan

        done = []
        token = PRIORITY.set(JOBS)
        try:
            for key, record, old, new in await in_worker(self.moves):
                pointer = self.market.store.pointer(key)
                spans = [list(s) for s in pointer["spans"] if s[2] == "have"] if pointer else []
                if not spans:
                    continue
                cutoff = now_ns()
                clipped_spans = [(s, min(e, cutoff)) for s, e, _st in spans if min(e, cutoff) > s]
                if not clipped_spans:
                    continue
                series = ohlcv_series(
                    MarketInstrument.from_wire(record),
                    key.timeframe or "1d",
                    price_basis=key.price_basis,
                    session_scope=key.session_scope,
                )
                period = self.market.data.planner.period_of(new, record, key.timeframe)
                plan = FetchPlan(
                    record, series, "bars", key, key.timeframe, new, period,
                    paid_tier=self.market.data.planner.is_paid_tier(new),
                )
                try:
                    fill, changed = await self.market.data.fetcher.replace_series(
                        plan, clipped_spans, billing=FREE_BILLING, min_overlap=0.98, cutoff_ns=cutoff
                    )
                except MarketError as exc:
                    done.append({"instrumentId": key.instrument_id, "from": old, "to": new, "problem": exc.problem()})
                    continue
                if fill.problem is not None:
                    done.append({"instrumentId": key.instrument_id, "from": old, "to": new, "problem": fill.problem})
                    continue
                if not changed:
                    continue
                done.append({"instrumentId": key.instrument_id, "from": old, "to": new, "problem": None})
        finally:
            PRIORITY.reset(token)
        self.switched = done
        return done


def _localized_problem(problem: dict | None) -> dict | None:
    if not problem:
        return problem
    return {**problem, "message": localize_problem(problem)}


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))
