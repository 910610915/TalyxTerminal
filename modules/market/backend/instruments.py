"""instruments.search / resolve / get / catalog, and loading directories into the identity table."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from weakref import WeakValueDictionary

from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument

from .codes import MARKET_CALENDARS, fx_canonical, market_codes, parse_typed
from .common import DAY_NS, MarketError, now_ns
from .display import place_name, presented
from .identity import FAR
from .network import localize_problem
from .routing import in_worker

DISCOVERY_MEMORY = 600.0
CATALOG_REFRESH_NS = 24 * 3600 * 10**9


def _cursor(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def _uncursor(text: str | None) -> dict:
    if not text:
        return {}
    try:
        return json.loads(base64.urlsafe_b64decode(text.encode()))
    except ValueError as exc:
        raise MarketError("invalid_input", t("Unknown cursor")) from exc


class Instruments:
    def __init__(self, market):
        self.market = market
        self.identity = market.identity
        self._loads: dict[tuple[str, str, str], asyncio.Task] = {}
        self._first_pages: dict[tuple[str, str, str], asyncio.Event] = {}
        self._environments: dict[tuple[str, str], list[dict]] = {}
        self._discoveries: dict[tuple, tuple[float, list[str]]] = {}
        # Callers share a lock only while looking up the same text, scope and set of enabled providers.
        self._discovery_locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()

    # ── directories ─────────────────────────────────────────────────────────

    def directories(self) -> list[tuple[str, str, str]]:
        """(source id, venue or market, family) of every directory a source can list.

        Deduplicates listing directories strictly by ``(market, family)`` using ``registry.rank`` so
        competing sources for the same ``(market, family)`` (e.g. ``twse`` vs ``fugle`` on ``("TW", "listings")``)
        never race, while distinct families (``sharadar`` ``delisted_listings``, ``eastmoney`` ``bse_listings``)
        stay independent.
        """
        contracts: set[tuple[str, str, str]] = set()
        listing_candidates: dict[tuple[str, str], set[str]] = {}
        listing_assets: dict[tuple[str, str], str] = {}
        for source_id, entry in self.market.registry.entries.items():
            if "catalog" not in entry.descriptor["supports"] or not self.market.registry.usable(entry):
                continue
            for item in ((entry.coverage or {}).get("rows") or ()):
                scope = item.get("scope") or {}
                for venue in (scope.get("venues") or ()):
                    contracts.add((source_id, venue, "contracts"))
                if item["kind"] == "listings":
                    family = entry.source.catalog_family
                    assets = scope.get("assetClasses") or ()
                    for market in (scope.get("markets") or ()):
                        key = (market, family)
                        listing_candidates.setdefault(key, set()).add(source_id)
                        if key not in listing_assets and assets:
                            listing_assets[key] = str(assets[0])
        found: list[tuple[str, str, str]] = list(contracts)
        for (market, family), sources in listing_candidates.items():
            if len(sources) == 1:
                winner = next(iter(sources))
            else:
                asset_class = listing_assets.get(
                    (market, family),
                    "crypto" if market == "COIN" else ("fx" if market == "FX" else "equity"),
                )
                probe = {
                    "identityVersion": 2,
                    "venueId": market,
                    "assetClass": asset_class,
                    "marketType": "spot",
                }
                ranked = [
                    sid for sid, _row in self.market.registry.rank(probe, "listings", history=False)
                    if sid in sources
                ]
                winner = ranked[0] if ranked else sorted(sources)[0]
            found.append((winner, market, family))
        return sorted(set(found))

    def start_loading(self, *, force: bool = False) -> None:
        states = {(c["venue"], c["family"]): c for c in self.identity.catalogs()}
        for source_id, venue, family in self.directories():
            state = states.get((venue, family))
            fresh = state and state["state"] == "ready" and state["loadedAt"] and \
                now_ns() - state["loadedAt"] < CATALOG_REFRESH_NS
            if fresh and not force:
                continue
            self.load(source_id, venue, family)

    def load(self, source_id: str, venue: str, family: str) -> asyncio.Task:
        key = (source_id, venue, family)
        task = self._loads.get(key)
        if task is None or task.done():
            self._first_pages[key] = asyncio.Event()
            task = self._loads[key] = asyncio.create_task(self._load(source_id, venue, family))
            self.market.track_task(task)
        return task

    async def _load(self, source_id: str, venue: str, family: str) -> None:
        await in_worker(self.identity.catalog_state, venue, family, "loading")
        try:
            scope = {"venues": [venue]} if family == "contracts" else {"markets": [venue]}
            cursor = None
            while True:
                candidates, cursor = await self.market.registry.call(source_id, "catalog", scope, "production", cursor)
                await in_worker(self.ingest, candidates, source_id)
                self._first_pages[(source_id, venue, family)].set()
                if cursor is None:
                    break
            await in_worker(self.identity.catalog_state, venue, family, "ready", revision=str(now_ns()))
            await self.market.after_catalog(source_id, venue, family)
        except MarketError as exc:
            await in_worker(self.identity.catalog_state, venue, family, "failed", exc.problem())
        finally:
            self._first_pages[(source_id, venue, family)].set()

    def ingest(self, candidates: list[dict], source_id: str, *, names: str = "replace") -> list[str]:
        """Store a directory page (its names replace older ones) or search answers (``names='fill'``)."""
        listings: dict[str, list[dict]] = {}
        contracts: dict[str, list[dict]] = {}
        for candidate in candidates:
            if candidate["type"] == "listing":
                listings.setdefault(candidate["market"], []).append(candidate)
            elif candidate["type"] == "contract":
                contracts.setdefault(candidate["instrument"]["venueId"], []).append(candidate["instrument"])
        ids = []
        for market, rows in listings.items():
            ids += self.identity.upsert_listings(market, rows, source=source_id, naming=names)
        for venue, rows in contracts.items():
            ids += self.identity.upsert_contracts(venue, rows)
        return ids

    async def environment_catalog(self, venue: str, environment: str) -> list[dict]:
        key = (venue, environment)
        if key not in self._environments:
            ranked = [sid for sid, entry in self.market.registry.entries.items()
                      if sid == venue and "catalog" in entry.descriptor["supports"]]
            if not ranked:
                raise MarketError("not_found", t("No {environment} directory for {venue}", environment=environment, venue=venue))
            candidates, _cursor_value = await self.market.registry.call(venue, "catalog", {"venues": [venue]},
                                                                        environment, None)
            # Shown like every other record (BTCUSDT.P, OKX), so OKX:BTCUSDT.P resolves in a test environment too.
            self._environments[key] = [presented(MarketInstrument.from_wire({**c["instrument"],
                                                                             "instrumentId": None}).wire_dict())
                                       for c in candidates if c["type"] == "contract"]
        return self._environments[key]

    # ── search and resolve ──────────────────────────────────────────────────

    async def search(self, value: dict, *, exact_code: bool = False) -> dict:
        query = value["query"].strip()
        limit = value.get("limit", 50)
        offset = _uncursor(value.get("cursor")).get("offset", 0)
        environment = value.get("environment") or "production"
        constraint = value.get("constraint")
        if constraint:
            environment = constraint["environment"]
        if environment != "production" or constraint:
            return await self._environment_search(value, query, limit, offset, environment, constraint)
        venue, sep, rest = query.partition(":")
        mt5_query = False
        if sep and venue.lower() == "mt5":
            mt5_query = True
            rest_clean = rest.strip()
            if ":" in rest_clean:
                server, _, sym = rest_clean.partition(":")
                market_key = f"mt5:{server.strip()}"
                if value.get("markets") and market_key.lower() not in {m.lower() for m in value["markets"]}:
                    return {"results": [], "venues": self.venue_states(value), "nextCursor": None}
                sym_clean = sym.strip()
                value = {**value, "markets": [market_key]}
                query = sym_clean if sym_clean else f"{market_key}:"
            # Otherwise keep `mt5:` or `mt5:<symbol>` intact for IdentityStore.search() so it never
            # falls through to `_venues()` (which filters identityVersion==1 crypto venues).
        elif rest and venue.lower() in self._venues():
            # EXCHANGE:SYMBOL, as TradingView's search box takes it (OKX:BTCUSDT.P): only that exchange.
            if value.get("venues") and venue.lower() not in value["venues"]:
                return {"results": [], "venues": self.venue_states(value), "nextCursor": None}
            query, value = rest.strip(), {**value, "venues": [venue.lower()]}
            await self._ensure_venue_catalog(venue.lower())
        elif rest and venue.upper() in MARKET_CALENDARS:
            market = venue.upper()
            if value.get("markets") and market not in value["markets"]:
                return {"results": [], "venues": self.venue_states(value), "nextCursor": None}
            _, normalized = parse_typed(f"{market}:{rest.strip()}")
            query, value = normalized, {**value, "markets": [market]}
        if query.upper().endswith("=X"):
            query = fx_canonical(query)
        kwargs = dict(markets=value.get("markets"), venues=value.get("venues"),
                      asset_classes=value.get("assetClasses"), market_types=value.get("marketTypes"),
                      include_inactive=value.get("includeInactive", False))
        sources = tuple(sid for sid, entry in self.market.registry.entries.items()
                        if "search" in entry.descriptor["supports"] and self.market.registry.usable(entry))
        key = (query.casefold(), tuple(sorted(value.get("markets") or ())), sources)
        expires, hits = self._discoveries.get(key, (0, []))
        cached = expires > time.monotonic()
        kwargs.update(limit=limit + 1, offset=offset)
        results = await in_worker(self.identity.search, query, discovered=hits if cached else (), **kwargs)
        # A local code prefix is enough while typing, EXCEPT crypto-only prefix matches (identityVersion 1)
        # and broker MT5 CFDs must not suppress remote primary-listing discovery (Yahoo) when searching equities/FX.
        asset_classes = value.get("assetClasses")
        crypto_only = bool(asset_classes) and set(asset_classes).issubset({"crypto", "tokenized_equity"})
        mt5_only = mt5_query or (bool(value.get("markets")) and all(m.lower().startswith("mt5:") for m in value["markets"]))
        want_listing = not value.get("venues") and not crypto_only and "/" not in query
        pool = [
            r for r in results
            if r["instrument"]["identityVersion"] == 2
            and (mt5_only or not str(r["instrument"].get("venueId") or "").lower().startswith("mt5:"))
        ] if want_listing else results
        non_mt5 = results if mt5_only else [
            r for r in results if not str(r["instrument"].get("venueId") or "").lower().startswith("mt5:")
        ]
        exact_any = bool(non_mt5 and non_mt5[0]["rank"] == 0) and not value.get("markets")
        if exact_code or query.startswith("^"):
            local_match = bool(pool and pool[0]["rank"] == 0) or exact_any
        else:
            local_match = bool(pool and (pool[0]["rank"] <= 1.5 or len(query) < 3)) or exact_any or (
                not want_listing and bool(results and (results[0]["rank"] <= 1.5 or len(query) < 3))
            )
        if sources and query and not cached and not offset and not value.get("venues") and not local_match and not mt5_only:
            lock = self._discovery_locks.setdefault(key, asyncio.Lock())
            try:
                async with lock:
                    expires, hits = self._discoveries.get(key, (0, []))
                    if expires <= time.monotonic():
                        hits = await self.discover(query, value.get("markets"), sources)
                        self._discoveries[key] = (time.monotonic() + DISCOVERY_MEMORY, hits)
            except MarketError:
                if exact_code or not results:
                    raise
            else:
                results = await in_worker(self.identity.search, query, discovered=hits, **kwargs)
        more = len(results) > limit
        results = results[:limit]
        return {"results": [self.search_result(r) for r in results], "venues": self.venue_states(value),
                "nextCursor": _cursor({"offset": offset + limit}) if more else None}

    def _venues(self) -> set[str]:
        """Exchanges with a directory (the venue names ``resolve`` takes before a colon)."""
        return {sid for sid, entry in self.market.registry.entries.items() if "catalog" in entry.descriptor["supports"]}

    async def _environment_search(self, value, query, limit, offset, environment, constraint) -> dict:
        venue = constraint["venueId"] if constraint else (value.get("venues") or [None])[0]
        if venue is None:
            raise MarketError("invalid_input", t("Searching a test environment needs one venue"))
        records = await self.environment_catalog(venue, environment) if environment != "production" else \
            [r["instrument"] for r in self.identity.search(query, venues=[venue], limit=500)]
        text = query.upper().replace("-", "/")
        products = (constraint or {}).get("products") or value.get("marketTypes")
        allowed = set((constraint or {}).get("instrumentIds") or [])
        matches = []
        for record in records:
            if products and record["marketType"] not in products:
                continue
            if allowed and record["instrumentId"] not in allowed:
                continue
            symbol = record["symbol"].upper()
            if text in symbol or text in (record.get("base") or ""):
                rank = 0 if symbol == text else 1 if symbol.startswith(text) else 2
                matches.append((rank, len(symbol), record))
        matches.sort(key=lambda item: item[:2])
        page = matches[offset:offset + limit + 1]
        return {"results": [{"instrument": r, "matched": "contract", "formerCode": None,
                             "local": self.market.has_local(r["instrumentId"], environment), "series": []} for _a, _b, r in page[:limit]],
                "venues": [{"venue": venue, "venueName": place_name(venue), "family": "spot", "state": "ready",
                            "problem": None}],
                "nextCursor": _cursor({"offset": offset + limit}) if len(page) > limit else None}

    def search_result(self, item: dict, environment: str = "production") -> dict:
        record = item["instrument"]
        return {"instrument": record, "matched": item["matched"], "formerCode": item["formerCode"],
                "local": self.market.has_local(record["instrumentId"], environment),
                "series": self.market.extra_series(record)[:20] if environment == "production" else []}

    def venue_states(self, value: dict) -> list[dict]:
        states = []
        for catalog in self.identity.catalogs():
            if catalog["family"] not in ("listings", "contracts"):
                continue  # code histories are not directories
            family = "listings" if catalog["family"] == "listings" else "spot"
            if value.get("markets") and catalog["venue"] not in value["markets"] and family == "listings":
                continue
            if value.get("venues") and catalog["venue"] not in value["venues"] and family != "listings":
                continue
            problem = catalog["problem"]
            if isinstance(problem, dict):
                problem = {**problem, "message": localize_problem(problem)}
            states.append({"venue": catalog["venue"], "venueName": place_name(catalog["venue"]), "family": family,
                           "state": catalog["state"], "problem": problem})
        return states

    async def discover(self, query: str, markets: list[str] | None, sources: tuple[str, ...]) -> list[str]:
        """Ask sources that search (Yahoo) once and keep the results that have prices."""
        hits = []
        for source_id in sources:
            entry = self.market.registry.entry(source_id)
            candidates = await self.market.registry.call(source_id, "search", query, {"markets": markets or []}, 10)
            listings = [c for c in candidates if c["type"] == "listing" and (not markets or c["market"] in markets)]
            checker = getattr(entry.source, "has_prices", None)
            if checker is not None:
                exact = [c for c in listings if c["code"].casefold() == query.casefold()]
                full_names = [c for c in listings if (c.get("name") or "").casefold() == query.casefold()]
                candidates = exact or full_names or listings[:3]
                verified = await asyncio.gather(*(checker(c["code"], c["market"]) for c in candidates),
                                                return_exceptions=True)
                listings = [c for c, ok in zip(candidates, verified, strict=True) if ok is True]
                for answer in verified:
                    if isinstance(answer, BaseException) and (not listings or not isinstance(answer, MarketError)):
                        raise answer
            if listings:
                hits.extend(await in_worker(self.ingest, listings, source_id, names="fill"))
        return hits

    async def _ensure_venue_catalog(self, venue: str) -> None:
        """Load an external extension source's contract catalog on demand if not yet ready."""
        from .sources.extension import ExtensionSource

        low = venue.lower()
        states = {(c["venue"].lower(), c["family"]): c for c in self.identity.catalogs()}
        for source_id, v, family in self.directories():
            if family != "contracts" or v.lower() != low:
                continue
            entry = self.market.registry.entries.get(source_id)
            if entry is None or not isinstance(entry.source, ExtensionSource):
                continue
            state = states.get((low, family))
            if state is None or state["state"] == "loading":
                await self.load(source_id, v, family)

    async def _ensure_catalog(self, market: str) -> None:
        """Load a listing market's directory (including cold-start ``mt5:*``) if not yet ready."""
        low = market.lower()
        is_mt5 = low.startswith("mt5:")
        states = {(c["venue"].lower(), c["family"]): c for c in self.identity.catalogs()}
        for source_id, venue, family in self.directories():
            if family != "listings":
                continue
            v_low = venue.lower()
            if v_low == low or (is_mt5 and v_low == "mt5:*"):
                state = states.get((v_low, family))
                if state is None or state["state"] == "loading":
                    await self.load(source_id, venue, family)

    async def resolve(self, value: dict) -> dict:
        text = value["text"].strip()
        at = int(value["at"]) if value.get("at") else None
        environment = value.get("environment") or "production"
        if ":" in text and not text.lower().startswith("mt5:") and text.split(":", 1)[0].lower() not in {m.lower() for m in MARKET_CALENDARS}:
            venue, symbol = text.split(":", 1)
            return await self._resolve_contract(venue.lower(), symbol.upper(), environment)
        if value.get("venueId"):
            return await self._resolve_base(text.upper(), value)
        explicit_market = value.get("market")
        if explicit_market and ":" not in text and explicit_market.upper() in MARKET_CALENDARS:
            market, code = parse_typed(f"{explicit_market}:{text}")
        else:
            market, code = parse_typed(text)
            if explicit_market:
                market = explicit_market
        candidates = []
        markets = [market] if market else list(MARKET_CALENDARS)
        for name in markets:
            for variant in market_codes(name, code):
                found = self.identity.find_code(name, variant, at)
                if found:
                    candidates.append(found)
        if not candidates and market:
            await self._ensure_catalog(market)
            for variant in market_codes(market, code):
                found = self.identity.find_code(market, variant, at)
                if found:
                    candidates.append(found)
        wanted = {variant.upper() for name in markets for variant in market_codes(name, code)}
        if not candidates and at is None:
            result = await self.search({"query": code, "markets": [market] if market else None, "limit": 10},
                                       exact_code=True)
            exact = [r for r in result["results"] if r["instrument"]["symbol"].upper() in wanted
                     or (r["instrument"].get("displaySymbol") or "").upper() in wanted
                     or (r["formerCode"] or {}).get("code", "").upper() in wanted]
            candidates = [r["instrument"]["instrumentId"] for r in exact]
        candidates = list(dict.fromkeys(candidates))
        if not candidates:
            raise MarketError("not_found", t("No instrument matches {text}", text=text))
        if len(candidates) > 1:
            raise MarketError("ambiguous", t("{text} matches several instruments", text=text),
                              details={"candidates": [self.identity.record(c) for c in candidates[:10]]})
        record = self.identity.record(candidates[0])
        matched = "code" if (record["symbol"].upper() in wanted
                             or (record.get("displaySymbol") or "").upper() in wanted) else "former_code"
        return {"instrument": record, "matched": matched}

    async def _resolve_contract(self, venue: str, symbol: str, environment: str) -> dict:
        def matching(records):
            # CCXT symbols and the exchange's chart labels both identify an exact, non-retired contract.
            return [r for r in records if (r["symbol"].upper() == symbol or "/" not in symbol
                    and r["displaySymbol"].upper() == symbol) and r.get("retiredAt") is None]

        if environment != "production":
            exact = matching(await self.environment_catalog(venue, environment))
        else:
            for first_page in (True, False):
                await self._directory_loaded(venue, first_page=first_page)
                exact = matching(r["instrument"] for r in self.identity.search(symbol, venues=[venue], limit=50))
                if exact:
                    break
        if not exact:
            self._directory_failed(venue)
            raise MarketError("not_found", t("Symbol {symbol} not found", symbol=symbol))
        return {"instrument": exact[0], "matched": "contract"}

    async def _resolve_base(self, base: str, value: dict) -> dict:
        await self._directory_loaded(value["venueId"])
        records = [r["instrument"] for r in self.identity.search(base, venues=[value["venueId"]], limit=200)]
        records = [r for r in records if (r.get("base") or "").upper() == base and r.get("retiredAt") is None
                   and (not value.get("marketType") or r["marketType"] == value["marketType"])
                   and (not value.get("quote") or r.get("quote") == value["quote"].upper())
                   and (not value.get("settle") or r.get("settle") == value["settle"].upper())]
        if not records:
            self._directory_failed(value["venueId"])
            raise MarketError("not_found", t("No {base} contract on {venueId}", base=base, venueId=value['venueId']))
        if len(records) > 1:
            raise MarketError("ambiguous", t("{base} matches several contracts", base=base), details={"candidates": records[:10]})
        return {"instrument": records[0], "matched": "contract"}

    async def _directory_loaded(self, venue: str, *, first_page=False) -> None:
        """A venue's contracts are resolved from its whole directory: a load still running (first
        start) or never made is awaited."""
        state = next((c for c in self.identity.catalogs() if (c["venue"], c["family"]) == (venue, "contracts")), None)
        if state is None or state["state"] == "loading":
            sources = [s for s, v, f in self.directories() if v == venue and f == "contracts"]
            if sources:
                task = self.load(sources[0], venue, "contracts")
                if first_page:
                    await self._first_pages[(sources[0], venue, "contracts")].wait()
                    if task.done():
                        task.result()
                else:
                    await task

    def _directory_failed(self, venue: str) -> None:
        """Nothing matched and the venue's directory could not load: the load's own error is the answer."""
        state = next((c for c in self.identity.catalogs() if (c["venue"], c["family"]) == (venue, "contracts")), None)
        if state is not None and state["state"] == "failed" and state["problem"]:
            problem = state["problem"]
            raise MarketError(problem["code"], localize_problem(problem), source_id=problem.get("sourceId"),
                              status=problem.get("status"))

    # ── get ─────────────────────────────────────────────────────────────────

    def accept_record(self, record: dict) -> dict:
        """A record from elsewhere (workspace, export, another machine) → a local id."""
        with self.identity._write:
            return self._accept_record(record)

    def _accept_record(self, record: dict) -> dict:
        instrument_id = record["instrumentId"]
        survivor = self.identity.survivor(instrument_id)
        if survivor is not None:
            return {"kind": "known", "id": survivor}
        if record["identityVersion"] == 1:
            if record["venueId"].upper() in MARKET_CALENDARS:
                # A listing rebuilt as a contract (its id dropped) is another instrument; it must not become one here.
                raise MarketError("invalid_input", t("{symbol} on {venueId} is a listing; send the record with the id Market assigned (identity version 2)", symbol=record['symbol'], venueId=record['venueId']))
            checked = MarketInstrument.from_wire(record).wire_dict()
            self.identity.upsert_contracts(checked["venueId"], [checked])
            return {"kind": "known", "id": checked["instrumentId"]}
        market, code = record["venueId"], record["symbol"]
        rows = self.identity.db().execute(
            "select distinct id from codes where market=? and code=? collate nocase", (market, code)).fetchall()
        local = []
        for (candidate,) in rows:
            other = self.identity.record(candidate)
            if other is None or other["symbol"].upper() != code.upper():
                continue
            if record.get("listedFrom") and other.get("listedFrom") and record["listedFrom"] != other["listedFrom"]:
                continue
            local.append(other)
        if not local:
            if rows:
                return {"kind": "missing", "candidates": [self.identity.record(r[0]) for r in rows[:10]]}
            self.identity.adopt(MarketInstrument.from_wire(record).wire_dict())
            return {"kind": "adopted", "id": instrument_id}
        if len(local) > 1:
            return {"kind": "missing", "candidates": local[:10]}
        self.identity.alias(instrument_id, local[0]["instrumentId"], record)
        return {"kind": "alias", "id": local[0]["instrumentId"]}

    def accept_records_bulk(
        self,
        records: list[dict],
        aliases: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], list[tuple[str, str]], list[str]]:
        """Align many exported instrument records in a single SQLite transaction with exact ``accept_record`` rules.

        Returns ``(id_map, missing_items[(symbol, market)], invalid_ids)``.
        """
        id_map: dict[str, str] = {}
        missing_items: list[tuple[str, str]] = []
        invalid_ids: list[str] = []

        with self.identity._write:
            db = self.identity.db()
            merged: dict[str, str] = {
                str(iid): str(target)
                for iid, target in db.execute("select id, merged_into from instruments where merged_into is not null")
            }
            raw_records: dict[str, str | dict] = {
                str(iid): raw for iid, raw in db.execute("select id, record from instruments")
            }
            codes_by_key: dict[tuple[str, str], set[str]] = {}
            existing_code_ids: set[str] = set()
            for mkt, code, iid in db.execute("select market, code, id from codes"):
                iid_s = str(iid)
                codes_by_key.setdefault((str(mkt), str(code).upper()), set()).add(iid_s)
                existing_code_ids.add(iid_s)

            def survivor(iid: str) -> str | None:
                if iid not in raw_records and iid not in merged:
                    return None
                cur = iid
                seen: set[str] = {cur}
                while cur in merged and merged[cur] not in seen:
                    cur = merged[cur]
                    seen.add(cur)
                return cur

            def record_of(iid: str) -> dict | None:
                sid = survivor(iid)
                if sid is None or sid not in raw_records:
                    return None
                val = raw_records[sid]
                if isinstance(val, str):
                    val = json.loads(val)
                    raw_records[sid] = val
                return val

            now = now_ns()
            touched_markets: set[str] = set()
            alias_rows: list[tuple] = []
            mutated = False

            def queue_alias(alias_id: str, survivor_id: str, base_rec: dict, fallback_asset: str | None = None) -> None:
                nonlocal mutated
                alias_rec = {**base_rec, "instrumentId": alias_id}
                alias_rows.append((
                    alias_id, "listing", base_rec["venueId"], alias_rec["symbol"], alias_rec.get("name"),
                    alias_rec.get("assetClass") or fallback_asset,
                    0 if alias_rec.get("active") is False else 1, survivor_id,
                    json.dumps(alias_rec), now,
                ))
                merged[alias_id] = survivor_id
                touched_markets.add(base_rec["venueId"])
                mutated = True

            db.execute("begin")
            try:
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    old_id = record.get("instrumentId")
                    if not isinstance(old_id, str) or not old_id:
                        continue
                    existing = survivor(old_id)
                    if existing is not None:
                        if existing != old_id:
                            id_map[old_id] = existing
                        continue

                    iv = record.get("identityVersion")
                    if iv == 1:
                        venue = record.get("venueId")
                        if not isinstance(venue, str) or venue.upper() in MARKET_CALENDARS:
                            invalid_ids.append(old_id)
                            continue
                        try:
                            checked = MarketInstrument.from_wire(
                                {**record, "identityVersion": 1, "instrumentId": None}
                            ).wire_dict()
                        except (MarketError, ValueError, KeyError, TypeError):
                            invalid_ids.append(old_id)
                            continue
                        cid = checked["instrumentId"]
                        self.identity._put(db, checked, kind="contract", market=checked["venueId"], code=checked["symbol"])
                        if cid not in existing_code_ids:
                            until = int(checked["retiredAt"]) + DAY_NS if checked.get("retiredAt") else None
                            db.execute(
                                "insert into codes(market, code, start, end, id, name) values(?,?,?,?,?,?)",
                                (checked["venueId"], checked["symbol"], -FAR, until, cid, checked.get("name")),
                            )
                            existing_code_ids.add(cid)
                            codes_by_key.setdefault((checked["venueId"], checked["symbol"].upper()), set()).add(cid)
                        raw_records[cid] = checked
                        mutated = True
                        if cid != old_id:
                            id_map[old_id] = cid
                        continue

                    if iv != 2 or not isinstance(record.get("venueId"), str) or not isinstance(record.get("symbol"), str):
                        invalid_ids.append(old_id)
                        continue

                    market, code = record["venueId"], record["symbol"]
                    candidates = codes_by_key.get((market, code.upper()), set())
                    local_by_id: dict[str, dict] = {}
                    for cand in candidates:
                        other = record_of(cand)
                        if other is None or other["symbol"].upper() != code.upper():
                            continue
                        if record.get("listedFrom") and other.get("listedFrom") and record["listedFrom"] != other["listedFrom"]:
                            continue
                        local_by_id[other["instrumentId"]] = other

                    if not local_by_id:
                        if candidates:
                            missing_items.append((code, market))
                            continue
                        try:
                            checked = MarketInstrument.from_wire(record).wire_dict()
                        except (MarketError, ValueError, KeyError, TypeError):
                            invalid_ids.append(old_id)
                            continue
                        self.identity._put(db, checked, kind="listing", market=market, code=checked["symbol"])
                        start = int(checked["listedFrom"]) if checked.get("listedFrom") else now
                        until = int(checked["delistedAt"]) if checked.get("delistedAt") else None
                        self.identity._add_code(
                            db, checked["instrumentId"], market, checked["symbol"], start, until, checked.get("name"), now
                        )
                        raw_records[checked["instrumentId"]] = checked
                        codes_by_key.setdefault((market, checked["symbol"].upper()), set()).add(checked["instrumentId"])
                        existing_code_ids.add(checked["instrumentId"])
                        touched_markets.add(market)
                        mutated = True
                        continue

                    if len(local_by_id) > 1:
                        missing_items.append((code, market))
                        continue

                    target = next(iter(local_by_id.values()))
                    target_id = target["instrumentId"]
                    queue_alias(old_id, target_id, record, target.get("assetClass"))
                    id_map[old_id] = target_id

                if isinstance(aliases, dict):
                    for old_id, src_survivor in sorted(aliases.items()):
                        if not isinstance(old_id, str) or not isinstance(src_survivor, str) or not old_id or not src_survivor:
                            continue
                        target_id = id_map.get(src_survivor) or survivor(src_survivor)
                        if not target_id or old_id == target_id:
                            continue
                        if survivor(old_id) is None:
                            target_rec = record_of(target_id)
                            if target_rec is not None and target_rec.get("identityVersion") == 2:
                                queue_alias(old_id, target_id, target_rec)
                        id_map[old_id] = target_id

                if alias_rows:
                    db.executemany(
                        "insert into instruments(id, kind, market, code, name, asset_class, active, merged_into, record, created) "
                        "values(?,?,?,?,?,?,?,?,?,?) on conflict(id) do update set "
                        "code=excluded.code, name=excluded.name, asset_class=excluded.asset_class, "
                        "active=excluded.active, merged_into=excluded.merged_into, record=excluded.record",
                        alias_rows,
                    )
                for mkt in sorted(touched_markets):
                    self.identity._bump_identity_revision(db, mkt)
                db.execute("commit")
            except BaseException:
                db.execute("rollback")
                raise

        if mutated:
            self.identity._bump_revision()
        return id_map, missing_items, invalid_ids

    # ── catalog ─────────────────────────────────────────────────────────────

    async def catalog(self, value: dict) -> dict:
        venue, environment = value["venueId"], value.get("environment") or "production"
        cursor, limit = _uncursor(value.get("cursor")), value["limit"]
        products = value.get("products")
        if environment != "production":
            records = await self.environment_catalog(venue, environment)
            if products:
                records = [r for r in records if r["marketType"] in products]
            offset = cursor.get("offset", 0)
            page = records[offset:offset + limit]
            return {"instruments": page, "nextCursor": _cursor({"offset": offset + limit}) if offset + limit < len(records) else None,
                    "revision": f"{environment}:{len(records)}", "complete": True, "loadedAt": str(now_ns()),
                    "environment": environment}
        states = {(c["venue"], c["family"]): c for c in self.identity.catalogs()}
        is_mt5 = venue.lower().startswith("mt5:")
        family = "listings" if (venue in MARKET_CALENDARS or is_mt5) else "contracts"
        state = states.get((venue, family))
        if state is None or state["state"] == "loading":
            matches = [
                (s, v) for s, v, f in self.directories()
                if f == family and (v == venue or (is_mt5 and (v.lower() == venue.lower() or v == "mt5:*")))
            ]
            if not matches:
                raise MarketError("not_found", t("No directory for {venue}", venue=venue))
            await self.load(matches[0][0], matches[0][1], family)
            states = {(c["venue"], c["family"]): c for c in self.identity.catalogs()}
            state = states.get((venue, family)) or states.get((matches[0][1], family))
        if cursor and cursor.get("revision") != state["revision"]:
            raise MarketError("invalid_input", t("The directory changed; start again without a cursor"))
        kinds = ("listing",) if family == "listings" else ("contract",)
        records = self.identity.catalog_page(venue, kinds=kinds, asset_classes=value.get("assetClasses"),
                                             market_types=products, include_inactive=value.get("includeInactive", False),
                                             after=cursor.get("after"), limit=limit + 1)
        more = len(records) > limit
        records = records[:limit]
        return {"instruments": records,
                "nextCursor": _cursor({"after": records[-1]["instrumentId"], "revision": state["revision"]}) if more else None,
                "revision": state["revision"] or "0", "complete": state["state"] == "ready",
                "loadedAt": str(state["loadedAt"] or now_ns()), "environment": environment}
