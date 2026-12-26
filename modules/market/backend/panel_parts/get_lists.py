"""Get-data dynamic lists, Scheme A mixed-selection capabilities, and batch splitting."""

from __future__ import annotations

import json
from typing import Any

from talyx_sdk.i18n import t

from .. import capabilities
from ..common import MarketError, now_ns, ns_of_date
from ..display import place_name
from ..routing import in_worker

_INDEX_LABELS: dict[str, str] = {
    "^GSPC": "S&P 500",
    "000300.SH": "CSI 300",
    "000905.SH": "CSI 500",
    "000016.SH": "SSE 50",
    "^HSI": "Hang Seng",
    "^NDX": "Nasdaq 100",
    "^DJI": "Dow Jones",
    "^RUT": "Russell 2000",
}


def index_display_name(symbol: str, raw_name: str | None) -> str:
    code = symbol.split(":", 1)[-1].upper()
    if code in _INDEX_LABELS:
        return t(_INDEX_LABELS[code])
    return raw_name or symbol


def active_member_rows(doc: dict | None) -> list[dict]:
    """Return deduplicated currently-active member rows from a research/members document."""
    rows = (doc or {}).get("rows") or []
    if not rows:
        return []
    open_ended = [r for r in rows if r.get("until") is None and r.get("end") is None]
    if open_ended:
        seen: set[str] = set()
        out: list[dict] = []
        for r in open_ended:
            key = str(r.get("instrumentId") or r.get("code") or "")
            if key and key not in seen:
                seen.add(key)
                out.append(r)
        return out
    latest_until = max((int(r["until"]) for r in rows if r.get("until") is not None), default=0)
    if latest_until > 0:
        seen = set()
        out = []
        for r in rows:
            if r.get("until") is not None and int(r["until"]) >= latest_until:
                key = str(r.get("instrumentId") or r.get("code") or "")
                if key and key not in seen:
                    seen.add(key)
                    out.append(r)
        return out
    return []


def _parse_start_ns(raw_start: Any) -> int | None:
    if raw_start is None or raw_start == "":
        return None
    if isinstance(raw_start, int):
        return raw_start
    text = str(raw_start).strip()
    if not text:
        return None
    if "-" in text:
        try:
            return ns_of_date(text[:10])
        except ValueError:
            return None
    try:
        return int(text)
    except ValueError:
        return None


def _classify_market_bucket(members: list[dict[str, Any]]) -> tuple[str, str | None, str | None]:
    venues = {str(m.get("venueId") or "") for m in members if m.get("venueId")}
    if venues == {"CN"}:
        return "cn", None, None
    if venues == {"US"}:
        return "us", None, None
    if venues == {"HK"}:
        return "hk", None, None
    if venues == {"TW"}:
        return "tw", None, None
    if venues == {"FX"}:
        return "fx", None, None
    if venues and all(v.lower().startswith("mt5:") for v in venues):
        return "mt5", (next(iter(venues)) if len(venues) == 1 else None), None
    if venues and all(
        m.get("identityVersion") == 1 or str(m.get("assetClass") or "").lower() == "crypto"
        for m in members
    ):
        wl_venue = next(iter(venues)) if len(venues) == 1 else None
        mts = {
            "swap" if str(m.get("marketType") or "").lower() in ("swap", "perpetual")
            else "future" if str(m.get("marketType") or "").lower() in ("future", "futures")
            else str(m.get("marketType") or "").lower()
            for m in members
        }
        wl_mt = next(iter(mts)) if len(mts) == 1 and next(iter(mts)) in ("spot", "swap", "future", "option") else None
        return "crypto", wl_venue, wl_mt
    return "mixed", None, None


async def resolve_screen_matches(market, screen_id: str, workspace_id: str | None, *, limit: int = 1000) -> list[str]:
    """Run a saved screen with fill='none' and return its actual matched instrument IDs / canonical symbols."""
    if not workspace_id:
        return []
    sc = await in_worker(market.screens.get, workspace_id, screen_id)
    mode = sc.get("mode") or "formula"
    if mode == "draft":
        mode = "conditions" if sc.get("conditions") else "formula"
    res = await market.screener.run(
        {
            "screenId": screen_id,
            "mode": mode,
            "limit": min(max(int(limit), 1), 1000),
            "fill": "none",
        },
        workspace_id,
    )
    cols = [c["name"] for c in (res.get("columns") or [])]
    idx_id = cols.index("instrumentId") if "instrumentId" in cols else -1
    idx_sym = cols.index("symbol") if "symbol" in cols else -1
    idx_ven = cols.index("venueId") if "venueId" in cols else -1
    out: list[str] = []
    seen: set[str] = set()
    for row in res.get("rows") or []:
        raw_id = str(row[idx_id]) if 0 <= idx_id < len(row) and row[idx_id] is not None else ""
        raw_sym = str(row[idx_sym]) if 0 <= idx_sym < len(row) and row[idx_sym] is not None else ""
        raw_ven = str(row[idx_ven]) if 0 <= idx_ven < len(row) and row[idx_ven] is not None else ""
        token = ""
        if raw_id and not raw_id.startswith("live-"):
            token = raw_id
        elif raw_sym:
            token = f"{raw_ven}:{raw_sym}" if (raw_ven and raw_ven not in ("CN", "US", "HK", "TW") and ":" not in raw_sym) else raw_sym
        if token and token not in seen:
            seen.add(token)
            out.append(token)
    return out


async def build_get_lists(market, value: dict, workspace_id: str | None) -> dict:
    """Dynamic lists for Get data driven solely by ``capabilities.py`` (4 groups + Scheme A mixed counts)."""
    from ..sources.crypto import VENUES

    start_ns = _parse_start_ns(value.get("start"))
    members_info = await market.research.describe({"kinds": ["members"]})

    def build() -> dict:
        now = now_ns()
        caps_map = capabilities.build_market_capabilities(market, now=now, start_ns=start_ns)

        # Global watchlists (shared across all workspaces; no workspace_id dependency).
        watchlists: list[dict[str, Any]] = []
        for wl in market.watchlists.all():
            members = [m["instrument"] for s in wl["sections"] for m in s["members"]]
            if not members:
                continue
            mkt, wl_venue, wl_mt = _classify_market_bucket(members)
            wl_caps = capabilities.capabilities_for_instruments(market, members, now=now, start_ns=start_ns)
            item: dict[str, Any] = {
                "id": wl["id"],
                "name": wl["name"],
                "count": len(members),
                "market": mkt,
                "symbols": [m["instrumentId"] for m in members],
                "items": [
                    {
                        "instrumentId": m["instrumentId"],
                        "symbol": market.public.spelling(m),
                        "venue": m.get("venueId") or "",
                        "marketType": m.get("marketType"),
                    }
                    for m in members
                ],
                "capabilities": wl_caps,
                "supportsDelisted": bool(wl_caps.get("supportsDelisted")),
            }
            if wl_venue:
                item["venue"] = wl_venue
            if wl_mt:
                item["marketType"] = wl_mt
            watchlists.append(item)

        screens: list[dict[str, Any]] = []
        if workspace_id:
            for sc in market.screens.all(workspace_id):
                scope = sc.get("scope") or {}
                single_mkt = scope.get("market")
                single_ven = scope.get("venue")
                raw_mt = str(scope.get("marketType") or "").lower()
                sc_mt = (
                    "swap" if raw_mt in ("swap", "perpetual", "perp")
                    else "future" if raw_mt in ("future", "futures")
                    else raw_mt if raw_mt in ("spot", "option")
                    else None
                )
                scope_markets = scope.get("markets") or ([single_mkt] if single_mkt else [])
                scope_venues = scope.get("venues") or ([single_ven] if single_ven else [])
                raw_insts = list(scope.get("instruments") or [])
                sc_symbols: list[str] = list(scope.get("symbols") or [])
                sc_members: list[dict[str, Any]] = []
                if scope.get("watchlistId"):
                    try:
                        wl = market.watchlists.get(scope["watchlistId"])
                        sc_members = [m["instrument"] for s in wl["sections"] for m in s["members"]]
                        sc_symbols = [m["instrumentId"] for m in sc_members]
                    except MarketError:
                        sc_symbols = []
                elif sc_symbols:
                    for sym_id in sc_symbols:
                        rec = market.identity.record(sym_id)
                        if rec is not None:
                            sc_members.append(rec)
                elif raw_insts:
                    resolved_ids: list[str] = []
                    for item in raw_insts:
                        if isinstance(item, dict):
                            iid = item.get("instrumentId")
                            rec = market.identity.record(iid) if iid else None
                            rec = rec or (item if iid else None)
                        else:
                            iid = str(item or "")
                            rec = market.identity.record(iid) if iid else None
                        if rec is not None:
                            sc_members.append(rec)
                            resolved_ids.append(str(rec.get("instrumentId") or ""))
                        elif iid:
                            resolved_ids.append(str(iid))
                    sc_symbols = [s for s in resolved_ids if s]

                sc_caps: dict[str, Any] | None = None
                sc_venue: str | None = None
                if sc_members:
                    mkt, sc_venue, inferred_mt = _classify_market_bucket(sc_members)
                    sc_mt = sc_mt or inferred_mt
                    target_mkt = sc_venue or (mkt.upper() if mkt in ("cn", "us", "hk", "tw", "fx") else mkt)
                    sc_caps = capabilities.capabilities_for_instruments(market, sc_members, now=now, start_ns=start_ns)
                elif scope_markets == ["CN"]:
                    mkt, target_mkt = "cn", "CN"
                elif scope_markets == ["US"]:
                    mkt, target_mkt = "us", "US"
                elif scope_markets == ["HK"]:
                    mkt, target_mkt = "hk", "HK"
                elif scope_markets == ["TW"]:
                    mkt, target_mkt = "tw", "TW"
                elif scope_markets == ["FX"]:
                    mkt, target_mkt = "fx", "FX"
                elif scope_venues:
                    sc_venue = str(scope_venues[0]) if len(scope_venues) == 1 else None
                    if sc_venue and sc_venue.lower().startswith("mt5:"):
                        mkt, target_mkt = "mt5", sc_venue
                    else:
                        mkt, target_mkt = "crypto", sc_venue or "crypto"
                elif str(single_mkt or "").lower() == "crypto":
                    mkt = f"crypto:{sc_mt}" if sc_mt in ("spot", "swap") else "crypto"
                    target_mkt = "crypto"
                elif str(single_mkt or "").lower().startswith("mt5"):
                    mkt, target_mkt = "mt5", str(single_mkt)
                else:
                    mkt = "mixed"
                    target_mkt = scope_markets[0] if len(scope_markets) == 1 else None
                sc_entry: dict[str, Any] = {
                    "id": sc["id"],
                    "name": sc["name"],
                    "market": mkt,
                    "targetMarket": target_mkt,
                    "symbols": sc_symbols or None,
                    "scope": scope,
                }
                if sc_venue:
                    sc_entry["venue"] = sc_venue
                if sc_mt:
                    sc_entry["marketType"] = sc_mt
                if sc_caps is not None:
                    sc_entry["capabilities"] = sc_caps
                screens.append(sc_entry)

        # Dynamic historical indices from members coverage (filter out count == 0).
        indices: list[dict[str, Any]] = []
        for idx_item in (members_info or {}).get("indices") or []:
            rec = idx_item.get("index") or {}
            sym = market.public.spelling(rec) if rec else ""
            if not sym:
                continue
            doc = market.research.documents["members"].read(rec["instrumentId"])
            active_cnt = len(active_member_rows(doc))
            if active_cnt <= 0:
                continue
            v = str(rec.get("venueId") or "US")
            mkt = "cn" if v == "CN" else "hk" if v == "HK" else "tw" if v == "TW" else "us"
            indices.append({
                "id": rec["instrumentId"],
                "name": index_display_name(sym, rec.get("name")),
                "symbol": sym,
                "count": active_cnt,
                "market": mkt,
                "source": idx_item.get("source"),
            })

        # Live catalog counts per whole market (CN/US/HK/TW/FX + MT5 brokers) and per enabled crypto exchange.
        counts: dict[str, int] = {"CN": 0, "US": 0, "HK": 0, "TW": 0, "FX": 0}
        mt5_counts: dict[str, int] = {}
        crypto_counts: dict[tuple[str, str], int] = {}
        db = market.identity.db()
        for market_key, raw_rec in db.execute(
            "select market, record from instruments where merged_into is null and active=1"
        ):
            if market_key in counts:
                counts[market_key] += 1
            elif str(market_key).lower().startswith("mt5:"):
                mt5_counts[str(market_key)] = mt5_counts.get(str(market_key), 0) + 1
            elif market_key in VENUES:
                try:
                    mt = str(json.loads(raw_rec).get("marketType") or "").lower()
                except ValueError:
                    mt = ""
                if mt in ("swap", "perpetual"):
                    bucket = "swap"
                elif mt == "spot":
                    bucket = "spot"
                elif mt in ("future", "futures"):
                    bucket = "future"
                else:
                    # Options etc. must NEVER be miscounted into Spot!
                    continue
                crypto_counts[(market_key, bucket)] = crypto_counts.get((market_key, bucket), 0) + 1

        def _cap_delisted(cap_key: str) -> bool:
            return bool((caps_map.get(cap_key) or {}).get("supportsDelisted"))

        equity_markets: list[dict[str, Any]] = [
            item
            for item in (
                {"id": "CN", "name": t("A-shares"), "market": "cn", "count": counts["CN"], "supportsDelisted": _cap_delisted("cn")},
                {"id": "US", "name": t("US"), "market": "us", "count": counts["US"], "supportsDelisted": _cap_delisted("us")},
                {"id": "HK", "name": t("HK"), "market": "hk", "count": counts["HK"], "supportsDelisted": _cap_delisted("hk")},
                {"id": "TW", "name": t("Taiwan"), "market": "tw", "count": counts["TW"], "supportsDelisted": _cap_delisted("tw")},
                {"id": "FX", "name": t("FX and metals"), "market": "fx", "count": counts["FX"], "supportsDelisted": _cap_delisted("fx")},
            )
            if item["count"] > 0
        ]

        # MT5 broker servers with active catalog instruments.
        for srv_key in sorted(mt5_counts):
            cnt = mt5_counts[srv_key]
            if cnt <= 0:
                continue
            if srv_key not in caps_map:
                caps_map[srv_key] = capabilities.capabilities_for_probes(
                    market,
                    [({"identityVersion": 2, "venueId": srv_key, "assetClass": "fx", "marketType": "cfd"}, "FX_24_5")],
                    now=now,
                    start_ns=start_ns,
                    allow_order_book_record=False,
                )
            broker_name = srv_key.split(":", 1)[1] if ":" in srv_key else srv_key
            equity_markets.append({
                "id": srv_key,
                "name": f"MT5 · {broker_name}",
                "market": "mt5",
                "venue": srv_key,
                "count": cnt,
                "supportsDelisted": _cap_delisted(srv_key),
            })

        crypto_markets: list[dict[str, Any]] = []
        for venue_id in sorted(VENUES):
            entry = market.registry.entries.get(venue_id)
            if entry is None or not market.registry.enabled(venue_id):
                continue
            vname = place_name(venue_id)
            spot_cnt = crypto_counts.get((venue_id, "spot"), 0)
            if spot_cnt > 0:
                cap_k = f"crypto:{venue_id}:spot"
                crypto_markets.append({
                    "id": cap_k,
                    "listKey": cap_k,
                    "name": t("{venue} · Spot", venue=vname),
                    "market": "crypto",
                    "venue": venue_id,
                    "marketType": "spot",
                    "count": spot_cnt,
                    "supportsDelisted": _cap_delisted(cap_k),
                })
            swap_cnt = crypto_counts.get((venue_id, "swap"), 0)
            if swap_cnt > 0:
                cap_k = f"crypto:{venue_id}:swap"
                crypto_markets.append({
                    "id": cap_k,
                    "listKey": cap_k,
                    "name": t("{venue} · Perpetual", venue=vname),
                    "market": "crypto",
                    "venue": venue_id,
                    "marketType": "swap",
                    "count": swap_cnt,
                    "supportsDelisted": _cap_delisted(cap_k),
                })
            future_cnt = crypto_counts.get((venue_id, "future"), 0)
            if future_cnt > 0:
                cap_k = f"crypto:{venue_id}:future"
                crypto_markets.append({
                    "id": cap_k,
                    "listKey": cap_k,
                    "name": t("{venue} · Futures", venue=vname),
                    "market": "crypto",
                    "venue": venue_id,
                    "marketType": "future",
                    "count": future_cnt,
                    "supportsDelisted": _cap_delisted(cap_k),
                })

        markets: list[dict[str, Any]] = [*equity_markets, *crypto_markets]

        # Backward-compatible sourceMap derived from real capabilities.
        def _cap_source(cap_key: str, item_id: str, *, record: bool = False) -> str | None:
            bucket = caps_map.get(cap_key) or {}
            rows = bucket.get("recordKinds" if record else "downloadKinds") or []
            found = next((r for r in rows if r["id"] == item_id), None)
            return found["sourceName"] if found else None

        source_map: dict[str, dict[str, str | None]] = {}
        for m_key in ("cn", "us", "hk", "tw", "fx", "mt5", "crypto"):
            source_map[m_key] = {
                "daily": _cap_source(m_key, "bars:1d"),
                "4h": _cap_source(m_key, "bars:4h"),
                "1h": _cap_source(m_key, "bars:1h"),
                "30m": _cap_source(m_key, "bars:30m"),
                "15m": _cap_source(m_key, "bars:15m"),
                "5m": _cap_source(m_key, "bars:5m"),
                "1m": _cap_source(m_key, "bars:1m"),
                "1s": _cap_source(m_key, "bars:1s"),
                "trades": _cap_source(m_key, "trades"),
                "order_book": _cap_source(m_key, "order_book"),
                "quotes": _cap_source(m_key, "quotes"),
                "actions": _cap_source(m_key, "actions"),
                "financials": _cap_source(m_key, "financials"),
                "funding": _cap_source(m_key, "funding_rate"),
                "oi": _cap_source(m_key, "open_interest"),
                "lhb": _cap_source(m_key, "dragon_tiger"),
                "margin": _cap_source(m_key, "margin"),
                "rec_trades": _cap_source(m_key, "trades", record=True),
                "rec_book": _cap_source(m_key, "order_book", record=True),
            }
        for venue_id in sorted(VENUES):
            if not market.registry.enabled(venue_id):
                continue
            ck = f"crypto:{venue_id}"
            source_map[ck] = {
                "daily": _cap_source(ck, "bars:1d"),
                "4h": _cap_source(ck, "bars:4h"),
                "1h": _cap_source(ck, "bars:1h"),
                "30m": _cap_source(ck, "bars:30m"),
                "15m": _cap_source(ck, "bars:15m"),
                "5m": _cap_source(ck, "bars:5m"),
                "1m": _cap_source(ck, "bars:1m"),
                "1s": _cap_source(ck, "bars:1s"),
                "trades": _cap_source(ck, "trades"),
                "order_book": _cap_source(ck, "order_book"),
                "funding": _cap_source(ck, "funding_rate"),
                "oi": _cap_source(ck, "open_interest"),
                "rec_trades": _cap_source(ck, "trades", record=True),
                "rec_book": _cap_source(ck, "order_book", record=True),
            }

        return {
            "watchlists": watchlists,
            "screens": screens,
            "indices": indices,
            "equityMarkets": equity_markets,
            "cryptoMarkets": crypto_markets,
            "markets": markets,
            "capabilities": caps_map,
            "sourceMap": source_map,
        }

    return await in_worker(build)


async def _resolve_symbol_records(market, symbols: list[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sym in symbols:
        token = str(sym or "").strip()
        if not token:
            continue
        rec = await in_worker(market.identity.record, token)
        if rec is None:
            try:
                rec = await market.public.record(token)
            except MarketError:
                continue
        iid = rec["instrumentId"]
        if iid not in seen:
            seen.add(iid)
            records.append(rec)
    return records


async def resolve_capabilities(market, value: dict) -> dict[str, Any]:
    """Resolve Scheme A capabilities for an arbitrary set of symbols or a market key, optionally with ``start``."""
    start_ns = _parse_start_ns(value.get("start"))
    symbols = value.get("symbols") or []
    if symbols:
        records = await _resolve_symbol_records(market, list(symbols))
        caps = await in_worker(capabilities.capabilities_for_instruments, market, records, start_ns=start_ns)
        by_symbol = await in_worker(
            lambda: {
                rec["instrumentId"]: {
                    "recordKinds": capabilities.capabilities_for_instrument(market, rec, start_ns=start_ns)["recordKinds"],
                }
                for rec in records
            }
        )
        return {"capabilities": caps, "bySymbol": by_symbol}

    market_key = str(value.get("market") or "").strip()
    if market_key:
        def _single_market() -> dict[str, Any]:
            all_caps = capabilities.build_market_capabilities(market, start_ns=start_ns)
            key_low = market_key.lower()
            if market_key in all_caps:
                return all_caps[market_key]
            if key_low in all_caps:
                return all_caps[key_low]
            return {
                "downloadKinds": [],
                "groups": [],
                "recordKinds": [],
                "priceBases": ["last"],
                "supportsDelisted": False,
            }
        return {"capabilities": await in_worker(_single_market), "bySymbol": {}}

    return {
        "capabilities": {
            "downloadKinds": [],
            "groups": [],
            "recordKinds": [],
            "priceBases": ["last"],
            "supportsDelisted": False,
        },
        "bySymbol": {},
    }


async def split_fetch_for_panel(market, value: dict) -> dict[str, Any]:
    """Split a mixed-market symbol selection into crosstalk-free ``{symbols, data, billing}`` fetch batches."""
    from ..jobs import instant

    symbols = list(value.get("symbols") or [])
    requested_kinds = list(value.get("data") or [])
    if not symbols or not requested_kinds:
        return {"batches": []}
    start_ns = instant(value.get("start")) if value.get("start") else None
    end_ns = instant(value.get("end"), end=True) if value.get("end") else None
    source_override = str(value.get("source") or "").strip() or None
    records = await _resolve_symbol_records(market, symbols)
    batches = await in_worker(
        capabilities.split_fetch_batches,
        market,
        records,
        requested_kinds,
        start=start_ns,
        end=end_ns,
        source_override=source_override,
    )
    return {
        "batches": [
            {
                "symbols": [inst["instrumentId"] for inst in batch["instruments"]],
                "data": batch["kinds"],
                "billing": batch.get("billing", "free"),
            }
            for batch in batches
        ]
    }
