"""Crypto board service: CCXT spot+swap snapshots, funding/OI, 24h sparklines, CoinGecko bundle, and news."""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from typing import Any

import numpy as np
from talyx_sdk.i18n import language as active_language
from talyx_sdk.i18n import t

from .. import bars, crypto_aggregate
from ..common import NS, MarketError, iso_of_ns, now_ns
from ..microstructure_parts import daily_store
from ..routing import PRIORITY, QUOTES, in_worker
from ..sources import crypto_derivatives
from ..sources.base import Target
from ..sources.crypto import FUNDING_VENUES
from ..sources.crypto import VENUES as CRYPTO_VENUES
from ..store import SeriesKey
from .common import _opt_float
from .crypto_rules import (
    _NON_CRYPTO_ASSET_CLASSES,
    _market_asset_class,
    crypto_sector_for,
    is_tokenized_equity_base,
)

logger = logging.getLogger(__name__)

BINANCE_UM_OI_URL = "https://fapi.binance.com/fapi/v1/openInterest"
BINANCE_CM_OI_URL = "https://dapi.binance.com/dapi/v1/openInterest"
BINANCE_TOP_OI_LIMIT = 80
BINANCE_TOP_OI_TTL_S = 60.0
ACTIVE_LS_RATIO_LIMIT = 80
ACTIVE_LS_RATIO_TTL_S = 300.0


class CryptoBoardService:
    """Explicit service for Crypto exchange snapshots, funding/OI, sparklines, and CoinGecko metadata."""

    def __init__(self, board: Any) -> None:
        self.board = board
        self._binance_oi_cache: dict[str, tuple[float, float]] = {}
        self._ls_ratio_cache: dict[tuple[str, str], float] = {}
        self._perp_all_aggregate: dict[str, Any] | None = None
        self.binance_um_oi_url = BINANCE_UM_OI_URL
        self.binance_cm_oi_url = BINANCE_CM_OI_URL

    def _known_us_tickers(self) -> set[str]:
        """Return known US equity/ETF tickers from local catalog and live snapshot for tokenized-stock filtering."""
        tickers: set[str] = set()
        try:
            db = self.board.market.identity.db()
            for (code,) in db.execute(
                "SELECT code FROM instruments WHERE market = 'US' AND merged_into IS NULL AND active = 1"
            ).fetchall():
                if code:
                    tickers.add(str(code).upper())
        except sqlite3.Error as exc:
            logger.debug("US ticker lookup skipped for crypto filtering: %s", exc)
        for row in self.board._us_all_snapshot or self.board._us_top_snapshot:
            c = str(row.get("code") or "").upper()
            if c:
                tickers.add(c)
        return tickers

    def _coingecko_source(self):
        if not self.board._source_enabled("coingecko"):
            return None
        entry = self.board.market.registry.entries.get("coingecko")
        return entry.source if entry is not None else None

    def _enabled_crypto_venues(self) -> list[str]:
        return [vid for vid in CRYPTO_VENUES if self.board.market.registry.enabled(vid)]

    def _crypto_scopes(self) -> list[dict[str, Any]]:
        """Dynamically generate Crypto scope options from enabled exchanges (Spot + Perpetual, with ``perp:all`` first)."""
        enabled = self.board._enabled_crypto_venues()
        scopes: list[dict[str, Any]] = []
        perp_venues = [vid for vid in enabled if vid in FUNDING_VENUES]
        if perp_venues:
            scopes.append({
                "id": "perp:all",
                "label": t("All Exchanges · Perpetual"),
                "venue": "all",
                "marketType": "swap",
            })
        for vid in enabled:
            vname = CRYPTO_VENUES[vid]["name"]
            scopes.append({
                "id": f"spot:{vid}",
                "label": t("{venue} · Spot", venue=vname),
                "venue": vid,
                "marketType": "spot",
            })
            if vid in FUNDING_VENUES:
                scopes.append({
                    "id": f"perp:{vid}",
                    "label": t("{venue} · Perpetual", venue=vname),
                    "venue": vid,
                    "marketType": "swap",
                })
        return scopes

    def resolve_scope(self, raw_scope: str, venue: str) -> tuple[str, str]:
        """Resolve ``(venue, market_type)`` for crypto overview scopes, including ``perp:all``."""
        enabled = self.board._enabled_crypto_venues()
        default_venue = "binance" if "binance" in enabled else (enabled[0] if enabled else "binance")
        norm = (raw_scope or "").strip().lower()
        if norm in ("perp:all", "swap:all", "all"):
            return "all", "swap"
        if ":" in raw_scope:
            s_kind, _, s_ven = raw_scope.partition(":")
            mtype = "swap" if s_kind.lower() in ("perp", "swap") else "spot"
            if s_ven.lower() == "all" and mtype == "swap":
                return "all", "swap"
            return s_ven or venue or default_venue, mtype
        if norm in ("perp", "swap"):
            if (venue or "").strip().lower() == "all":
                return "all", "swap"
            return venue or default_venue, "swap"
        return venue or default_venue, "spot"

    async def refresh_crypto_snapshot_if_stale(
        self,
        venue: str,
        market_type: str = "spot",
        *,
        ttl_seconds: float = 10.0,
        wait: bool = False,
        force: bool = False,
        timeout: float = 8.0,
    ) -> bool:
        """Fetch live tickers (+ funding rates & OI for perpetuals) from an enabled CCXT crypto venue or ``perp:all``."""
        want_swap = market_type in ("swap", "perp", "perpetual")
        if venue == "all" and want_swap:
            return await self._refresh_perp_all_snapshot(
                ttl_seconds=ttl_seconds, wait=wait, force=force, timeout=timeout
            )
        if not self.board._source_enabled(venue):
            return False
        if self.board.market.ctx is None and not force:
            return False
        key = f"crypto:{venue}:{market_type}"

        async def _fetch() -> None:
            client, loaded_markets, tickers = await self._fetch_venue_tickers(venue, want_swap)
            funding_map, mark_index_map = (
                await self._fetch_venue_funding_and_basis(venue, client) if want_swap else ({}, {})
            )
            oi_map = await self._fetch_venue_oi(venue, client, loaded_markets, tickers) if want_swap else {}
            top_prelim = self._parse_venue_tickers(
                venue, want_swap, tickers, loaded_markets, funding_map, oi_map, mark_index_map
            )
            rows = await in_worker(self._attach_ticker_ids, venue, top_prelim)
            if rows:
                if want_swap:
                    self._overlay_cached_derivatives(venue, rows)
                self.board._crypto_snapshots[(venue, "swap" if want_swap else "spot")] = rows
                if want_swap and venue == "binance":
                    await self.refresh_binance_top_oi(rows, wait=False, force=False)
                if want_swap and venue in crypto_derivatives.VENUE_SUPPORTED_RATIOS:
                    await self.refresh_active_ls_ratios(venue, rows, wait=False, force=False)

        return await self.board._run_refresh(key, ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def _refresh_perp_all_snapshot(
        self,
        *,
        ttl_seconds: float = 10.0,
        wait: bool = False,
        force: bool = False,
        timeout: float = 8.0,
    ) -> bool:
        """Refresh all enabled perpetual venues and compute ``scope='perp:all'`` aggregated snapshot rows."""
        perp_venues = [v for v in self._enabled_crypto_venues() if v in FUNDING_VENUES]
        if not perp_venues:
            return False
        if self.board.market.ctx is None and not force:
            # Build aggregate from whatever snapshots are already populated in memory (tests / offline).
            await in_worker(self._rebuild_perp_all_from_cache)
            return bool(self.board._crypto_snapshots.get(("all", "swap")))

        async def _fetch_all() -> None:
            await asyncio.gather(
                *(
                    self.refresh_crypto_snapshot_if_stale(
                        v,
                        "swap",
                        ttl_seconds=max(ttl_seconds, 15.0),
                        wait=True,
                        force=force,
                        timeout=max(3.5, timeout - 1.0),
                    )
                    for v in perp_venues
                ),
                return_exceptions=True,
            )
            if "binance" in perp_venues:
                bn_rows = self.board._crypto_snapshots.get(("binance", "swap")) or []
                if bn_rows:
                    cold_bn = not any(
                        isinstance(r.get("oi"), (int, float)) and float(r["oi"]) > 0 for r in bn_rows[:10]
                    )
                    await self.refresh_binance_top_oi(
                        bn_rows,
                        wait=cold_bn,
                        force=False,
                        timeout=min(3.5, max(1.0, timeout / 2.0)) if cold_bn else None,
                    )
            await in_worker(self._rebuild_perp_all_from_cache)

        return await self.board._run_refresh(
            "crypto:all:swap", ttl_seconds, _fetch_all, wait=wait, force=force, timeout=timeout
        )

    def _rebuild_perp_all_from_cache(
        self,
        *,
        margin_scope: str = "all_perp",
        sort_by: str = "oi",
        limit: int = 400,
    ) -> dict[str, Any]:
        """Compute full ``perp:all`` snapshot rows & panorama payload across all enabled perp venues (no AI 20k truncation)."""
        entries, oi_cov = crypto_aggregate._snapshot_entries_from_market(self.board.market, margin_scope)
        cg_px, cg_mc = crypto_aggregate._coingecko_spot_prices(self.board.market)
        agg = crypto_aggregate.compute_crypto_derivatives_aggregate(
            entries,
            oi_coverage=oi_cov,
            coingecko_prices=cg_px,
            coingecko_mcaps=cg_mc,
            margin_scope=margin_scope,
            sort_by=sort_by,
            include_venues=True,
            limit=limit,
            enforce_ai_budget=False,
        )
        self._perp_all_aggregate = agg
        board_rows: list[dict[str, Any]] = []
        for r in agg["rows"]:
            coin = r["coin"]
            last_px = r["refPrice"]
            f8_dec = r.get("funding8h")
            f_ann_dec = r.get("fundingAnnual")
            f_spread_dec = r.get("fundingSpread8h")
            board_rows.append({
                "instrumentId": r.get("defaultInstrumentId"),
                "defaultInstrumentId": r.get("defaultInstrumentId"),
                "symbol": f"all:{coin}",
                "code": coin,
                "name": coin,
                "base": coin,
                "venue": "all",
                "market": "CR",
                "kind": "perp",
                "assetClass": "crypto",
                "ccy": "USDT",
                "dp": 2 if last_px >= 10 else 4 if last_px >= 0.1 else 6,
                "last": last_px,
                "prev": None,
                "pct": round(float(r["change24hPct"]), 2) if r.get("change24hPct") is not None else None,
                "turnover": r.get("turnover24hUsd"),
                "volume": None,
                "marketCap": r.get("marketCapUsd"),
                "cap": r.get("marketCapUsd"),
                "oi": r.get("oiUsd"),
                "oiUsd": r.get("oiUsd"),
                "oiCoin": r.get("oiCoin"),
                "oiChange24hPct": r.get("oiChange24hPct"),
                "oiToTurnover": r.get("oiToTurnover"),
                "oiToMarketCap": r.get("oiToMarketCap"),
                "funding8h": round(float(f8_dec) * 100.0, 4) if f8_dec is not None else None,
                "fundingAnnual": round(float(f_ann_dec) * 100.0, 2) if f_ann_dec is not None else None,
                "fundingSpread8h": round(float(f_spread_dec) * 100.0, 4) if f_spread_dec is not None else None,
                "liqLong24hUsd": r.get("liqLong24hUsd"),
                "liqShort24hUsd": r.get("liqShort24hUsd"),
                "liqTotal24hUsd": r.get("liqTotal24hUsd"),
                "liqCoveredVenues": r.get("liqCoveredVenues") or [],
                "venues": r.get("venues") or [],
                "sym": True,
                "crypto": True,
                "industry": crypto_sector_for(coin, translate=False),
                "closed": False,
            })
        if board_rows:
            self.board._crypto_snapshots[("all", "swap")] = board_rows
        return agg

    async def perp_all_overview(
        self,
        *,
        margin_scope: str = "all_perp",
        sort_by: str = "oi",
        limit: int = 200,
        force: bool = False,
    ) -> dict[str, Any]:
        """Build full ``scope='perp:all'`` overview payload with panorama table and right-rail leaderboards."""
        if force or not self.board._crypto_snapshots.get(("all", "swap")):
            await self._refresh_perp_all_snapshot(wait=True, force=force)
        elif self.board._source_enabled("binance"):
            bn_rows = self.board._crypto_snapshots.get(("binance", "swap")) or []
            if bn_rows and not any(isinstance(r.get("oi"), (int, float)) and float(r["oi"]) > 0 for r in bn_rows[:10]):
                await self.refresh_binance_top_oi(bn_rows, wait=False, force=False)
        agg = await in_worker(
            self._rebuild_perp_all_from_cache, margin_scope=margin_scope, sort_by=sort_by, limit=max(limit, 400)
        )
        all_rows = list(agg["rows"])
        rows = all_rows[:limit]
        top_oi = sorted(all_rows, key=lambda x: -(x.get("oiUsd") or 0.0))[:12]
        funding_arb = sorted(
            [x for x in all_rows if x.get("fundingSpread8h") is not None],
            key=lambda x: -(x.get("fundingSpread8h") or 0.0),
        )[:12]
        crowded_lev = sorted(
            [x for x in all_rows if x.get("oiToTurnover") is not None],
            key=lambda x: -(x.get("oiToTurnover") or 0.0),
        )[:12]
        top_liq = sorted(
            [x for x in all_rows if x.get("liqTotal24hUsd") is not None],
            key=lambda x: -(x.get("liqTotal24hUsd") or 0.0),
        )[:12]
        return {
            **agg,
            "scope": "perp:all",
            "rows": rows,
            "lists": {
                "topOi": top_oi,
                "fundingArb": funding_arb,
                "crowdedLeverage": crowded_lev,
                "topLiquidations": top_liq,
            },
        }

    def _overlay_cached_derivatives(self, venue: str, rows: list[dict[str, Any]]) -> None:
        """Overlay cached Binance Top-80 OI, stored/cached L/S ratios, and honest 24h liquidations onto swap rows."""
        store = getattr(self.board.market, "store", None)
        identity = getattr(self.board.market, "identity", None)
        now_m = time.monotonic()
        for row_d in rows:
            sym_name = str(row_d.get("name") or "")
            if venue == "binance" and (row_d.get("oi") is None or float(row_d.get("oi") or 0.0) <= 0):
                cached_oi = self._binance_oi_cache.get(sym_name)
                if cached_oi is not None and (now_m - cached_oi[0]) <= BINANCE_TOP_OI_TTL_S * 5:
                    row_d["oi"] = cached_oi[1]
            iid = row_d.get("instrumentId")
            if not iid:
                continue
            cached_ls = self._ls_ratio_cache.get((venue, iid))
            if cached_ls is None and store is not None:
                cols = store.last_rows(SeriesKey(iid, "long_short_account_ratio", "last", "continuous", "5m"), None, 1)
                if cols and len(cols.get("ratio", ())):
                    val = float(cols["ratio"][-1])
                    if math.isfinite(val):
                        cached_ls = val
                        self._ls_ratio_cache[(venue, iid)] = val
            if cached_ls is not None:
                row_d["lsRatio"] = round(cached_ls, 6)
            if identity is not None and store is not None:
                rec = identity.record(iid)
                if rec is not None:
                    liq_sum = crypto_aggregate.summarize_liquidation_24h(self.board.market, rec)
                    if liq_sum["covered24h"]:
                        row_d["liqCovered24h"] = True
                        row_d["liqLong24hUsd"] = liq_sum["longUsd"]
                        row_d["liqShort24hUsd"] = liq_sum["shortUsd"]

    async def refresh_binance_top_oi(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        top_n: int = BINANCE_TOP_OI_LIMIT,
        ttl_seconds: float = BINANCE_TOP_OI_TTL_S,
        pace_seconds: float = 0.02,
        wait: bool = False,
        force: bool = False,
        timeout: float | None = None,
    ) -> bool:
        """Rate-limited ``QUOTES``-priority poller for top-80 Binance perpetual open interest (60s cadence)."""
        if not self.board._source_enabled("binance"):
            return False
        if self.board.market.ctx is None and not force:
            return False

        async def _poll() -> None:
            snap_rows = rows if rows is not None else (self.board._crypto_snapshots.get(("binance", "swap")) or [])
            if not snap_rows:
                return
            ranked = sorted(snap_rows, key=lambda r: -(r.get("turnover") or 0.0))[: max(1, int(top_n))]
            identity = self.board.market.identity
            egress = self.board.market.egress
            token = PRIORITY.set(QUOTES)
            updated = False
            try:
                for row_d in ranked:
                    if not self.board._source_enabled("binance"):
                        break
                    iid = row_d.get("instrumentId")
                    rec = await in_worker(identity.record, iid) if iid else None
                    sym_name = str(row_d.get("name") or "")
                    native = (
                        (rec or {}).get("nativeId")
                        or sym_name.split(":", 1)[0].replace("/", "")
                    )
                    if not native:
                        continue
                    inferred_orient = daily_store.infer_contract_orientation(
                        rec or {"symbol": sym_name, "nativeId": native, "base": row_d.get("base"), "ccy": row_d.get("ccy")}
                    )
                    is_inv = inferred_orient == "inverse"
                    if rec is None and is_inv:
                        # Never silently guess wrong contractSize for unknown Coin-M symbols.
                        continue
                    url = self.binance_cm_oi_url if is_inv else self.binance_um_oi_url
                    try:
                        payload = await egress.json("binance", url, params={"symbol": native}, timeout=8.0)
                    except MarketError as exc:
                        if exc.code == "rate_limited":
                            break
                        continue
                    if not isinstance(payload, dict) or payload.get("openInterest") in (None, ""):
                        continue
                    try:
                        oi_amt = float(payload["openInterest"])
                    except (TypeError, ValueError):
                        continue
                    last_px = _opt_float(row_d.get("last"))
                    cm_default_cs = "100" if (sym_name.upper().startswith("BTC/") or native.upper().startswith("BTC")) else "10"
                    inst_for_conv = rec or {
                        "venueId": "binance",
                        "contractOrientation": "inverse" if is_inv else "linear",
                        "contractSize": cm_default_cs if is_inv else "1",
                    }
                    oi_usd, _oi_coin = crypto_aggregate.oi_usd_and_coin(
                        inst_for_conv,
                        oi_amount=oi_amt,
                        oi_value=None,
                        ref_price=last_px,
                    )
                    if oi_usd is not None and math.isfinite(oi_usd) and oi_usd > 0:
                        rounded = round(oi_usd, 2)
                        self._binance_oi_cache[sym_name] = (time.monotonic(), rounded)
                        row_d["oi"] = rounded
                        updated = True
                    if pace_seconds > 0:
                        await asyncio.sleep(pace_seconds)
            finally:
                PRIORITY.reset(token)
            if updated:
                await in_worker(self._rebuild_perp_all_from_cache)

        eff_timeout = timeout if timeout is not None else (15.0 if wait else None)
        return await self.board._run_refresh(
            "crypto:binance:top_oi", ttl_seconds, _poll, wait=wait, force=force, timeout=eff_timeout
        )

    async def refresh_active_ls_ratios(
        self,
        venue: str,
        rows: list[dict[str, Any]] | None = None,
        *,
        top_n: int = ACTIVE_LS_RATIO_LIMIT,
        ttl_seconds: float = ACTIVE_LS_RATIO_TTL_S,
        pace_seconds: float = 0.05,
        wait: bool = False,
        force: bool = False,
    ) -> bool:
        """Low-priority background refresher for Top-80 active perpetual L/S ratios (zero disclaimer UI)."""
        if venue not in crypto_derivatives.VENUE_SUPPORTED_RATIOS:
            return False
        if not self.board._source_enabled(venue):
            return False
        if self.board.market.ctx is None and not force:
            return False

        async def _poll() -> None:
            snap_rows = rows if rows is not None else (self.board._crypto_snapshots.get((venue, "swap")) or [])
            if not snap_rows:
                return
            ranked = sorted(snap_rows, key=lambda r: -(r.get("turnover") or 0.0))[: max(1, int(top_n))]
            identity = self.board.market.identity
            store = self.board.market.store
            entry = self.board.market.registry.entries.get(venue)
            if entry is None:
                return
            data_mod = getattr(self.board.market, "data", None)
            lock_fn: Any = getattr(data_mod, "lock", None) if data_mod is not None else None
            token = PRIORITY.set(QUOTES)
            try:
                end_t = now_ns()
                start_t = max(0, end_t - 60 * 60 * NS)
                registry = self.board.market.registry
                for row_d in ranked:
                    if not self.board._source_enabled(venue):
                        break
                    iid = row_d.get("instrumentId")
                    if not iid:
                        continue
                    rec = await in_worker(identity.record, iid)
                    if rec is None:
                        continue
                    target = Target(rec, [])
                    try:
                        hist = await registry.call(
                            venue,
                            "history",
                            target,
                            "long_short_account_ratio",
                            "5m",
                            "last",
                            start_t,
                            end_t,
                            priority=QUOTES,
                        )
                    except MarketError as exc:
                        if exc.code == "rate_limited":
                            break
                        continue
                    if bars.length(hist.columns) and "ratio" in hist.columns:
                        latest_r = float(hist.columns["ratio"][-1])
                        if math.isfinite(latest_r):
                            self._ls_ratio_cache[(venue, iid)] = latest_r
                            row_d["lsRatio"] = round(latest_r, 6)
                            key = SeriesKey(iid, "long_short_account_ratio", "last", "continuous", "5m")
                            last_bar_close = int(hist.columns["time"][-1]) + 5 * 60 * NS
                            span_lo = max(start_t, int(hist.fetched_start)) if hist.fetched_start is not None else start_t
                            # MS-C3: Clamp span_hi to the last returned closed bar — NEVER raw now_ns()!
                            raw_hi = min(end_t, int(hist.next)) if hist.next is not None else end_t
                            span_hi = min(raw_hi, last_bar_close)
                            fetched_spans = [(span_lo, span_hi)] if span_hi > span_lo else []
                            try:
                                if lock_fn is not None:
                                    async with lock_fn(key):
                                        await in_worker(
                                            store.write,
                                            key,
                                            hist.columns,
                                            fetched=fetched_spans,
                                            source=venue,
                                        )
                                else:
                                    await in_worker(
                                        store.write,
                                        key,
                                        hist.columns,
                                        fetched=fetched_spans,
                                        source=venue,
                                    )
                            except MarketError:
                                # Single-source conflict (e.g. series previously cached from coinalyze): keep in-memory cache & continue loop.
                                pass
                    if pace_seconds > 0:
                        await asyncio.sleep(pace_seconds)
            finally:
                PRIORITY.reset(token)

        return await self.board._run_refresh(
            f"crypto:{venue}:active_ls_ratios",
            ttl_seconds,
            _poll,
            wait=wait,
            force=force,
            timeout=15.0 if wait else None,
        )

    def active_ls_ratio_leaderboard(self, venue: str, *, limit: int = 12) -> dict[str, list[dict[str, Any]]]:
        """Active perpetual Long/Short ratio leaderboard (crowded longs / crowded shorts) with zero disclaimer fields."""
        snap_rows = self.board._crypto_snapshots.get((venue, "swap")) or []
        with_ratio = [
            r for r in snap_rows
            if isinstance(r.get("lsRatio"), (int, float)) and math.isfinite(float(r["lsRatio"]))
        ]
        crowded_longs = sorted(with_ratio, key=lambda r: -float(r["lsRatio"]))[:limit]
        crowded_shorts = sorted(with_ratio, key=lambda r: float(r["lsRatio"]))[:limit]
        return {
            "crowdedLongs": crowded_longs,
            "crowdedShorts": crowded_shorts,
        }

    async def _fetch_venue_tickers(
        self, venue: str, want_swap: bool
    ) -> tuple[Any, dict[str, Any], dict[str, Any]]:
        import ccxt

        entry = self.board.market.registry.entries.get(venue)
        if entry is None:
            raise MarketError("source_unavailable", t("Crypto exchange {venue} is not registered", venue=venue))
        client = entry.source.client(venue, "production")
        if not getattr(client, "markets", None) and hasattr(client, "load_markets"):
            try:
                await client.load_markets()
            except (ccxt.BaseError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                logger.debug("load_markets failed for %s: %s", venue, exc)
        loaded_markets = getattr(client, "markets", None) or {}
        try:
            tickers = await client.fetch_tickers(params={"type": "swap" if want_swap else "spot"})
        except (TypeError, ccxt.BaseError):
            tickers = await client.fetch_tickers()
        if not isinstance(tickers, dict) or not tickers:
            raise MarketError("source_unavailable", t("No live tickers returned by {venue}", venue=venue))
        return client, loaded_markets, tickers

    async def _fetch_venue_funding_and_basis(
        self, venue: str, client: Any
    ) -> tuple[dict[str, tuple[float, float]], dict[str, tuple[float | None, float | None]]]:
        import ccxt

        from ..sources.crypto import (
            extract_funding_interval_hours,
            extract_funding_rate,
            normalize_funding_8h,
        )

        funding_map: dict[str, tuple[float, float]] = {}
        mark_index_map: dict[str, tuple[float | None, float | None]] = {}
        if venue not in FUNDING_VENUES or not hasattr(client, "fetch_funding_rates"):
            return funding_map, mark_index_map
        try:
            frates = await client.fetch_funding_rates()
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError, ccxt.BaseError) as exc:
            logger.debug("fetch_funding_rates failed for %s: %s", venue, exc)
            return funding_map, mark_index_map
        if not isinstance(frates, dict):
            return funding_map, mark_index_map
        for sym_k, fr in frates.items():
            if not isinstance(fr, dict):
                continue
            raw_info = fr.get("info")
            info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            mark_p = _opt_float(fr.get("markPrice") or info.get("markPrice") or info.get("markPx"))
            idx_p = _opt_float(fr.get("indexPrice") or info.get("indexPrice") or info.get("indexPx"))
            if mark_p is not None or idx_p is not None:
                mark_index_map[sym_k] = (mark_p, idx_p)
            try:
                r_val = extract_funding_rate(venue, fr)
                iv_h = extract_funding_interval_hours(venue, fr) or 8.0
                f8 = normalize_funding_8h(r_val, iv_h)
                if np.isfinite(f8):
                    funding_map[sym_k] = (round(f8 * 100.0, 4), round(f8 * 100.0 * 3.0 * 365.0, 2))
            except (ValueError, TypeError):
                continue
        return funding_map, mark_index_map

    async def _fetch_venue_funding(self, venue: str, client: Any) -> dict[str, tuple[float, float]]:
        funding_map, _ = await self._fetch_venue_funding_and_basis(venue, client)
        return funding_map

    async def _fetch_venue_oi(
        self,
        venue: str,
        client: Any,
        loaded_markets: dict[str, Any] | None = None,
        tickers: dict[str, Any] | None = None,
    ) -> dict[str, float]:
        import ccxt

        oi_map: dict[str, float] = {}
        has_oi = getattr(client, "has", None) or {}
        if not (has_oi.get("fetchOpenInterests") and hasattr(client, "fetch_open_interests")):
            return oi_map
        try:
            ois = await asyncio.wait_for(client.fetch_open_interests(), timeout=3.5)
        except (
            MarketError, OSError, TimeoutError, ValueError, TypeError,
            RuntimeError, ccxt.BaseError, NotImplementedError, AttributeError,
        ) as exc:
            logger.debug("fetch_open_interests failed: %s", exc)
            return oi_map
        if not isinstance(ois, dict):
            return oi_map
        mkts = loaded_markets or {}
        tks = tickers or {}
        for sym_k, oi_rec in ois.items():
            if not isinstance(oi_rec, dict):
                continue
            raw_mkt = mkts.get(sym_k)
            mkt: dict[str, Any] = raw_mkt if isinstance(raw_mkt, dict) else {}
            raw_tk = tks.get(sym_k)
            tk: dict[str, Any] = raw_tk if isinstance(raw_tk, dict) else {}
            ref_px = _opt_float(tk.get("last") or tk.get("close"))
            is_inv = bool(mkt.get("inverse")) or (":USD" not in sym_k and "/USD:" in sym_k)
            inst_hint = {
                "venueId": venue,
                "contractOrientation": "inverse" if is_inv else "linear",
                "contractSize": mkt.get("contractSize"),
            }
            oi_usd, _oi_coin = crypto_aggregate.oi_usd_and_coin(
                inst_hint,
                oi_amount=_opt_float(oi_rec.get("openInterestAmount")),
                oi_value=_opt_float(oi_rec.get("openInterestValue")),
                ref_price=ref_px,
            )
            if oi_usd is not None and math.isfinite(oi_usd) and oi_usd > 0:
                oi_map[sym_k] = oi_usd
        return oi_map

    @staticmethod
    def _ticker_oi_usd(
        venue: str,
        tinfo: dict[str, Any],
        *,
        cs: float,
        last: float,
        is_inverse: bool,
    ) -> float | None:
        """Extract 1-sided USD open interest from exchange ticker ``info`` when ``oi_map`` lacks a symbol."""
        if not tinfo:
            return None
        for oi_k in ("openInterestValue", "oiValue", "open_interest_value", "openInterestUsd"):
            cand_oi = _opt_float(tinfo.get(oi_k))
            if cand_oi is not None and cand_oi > 0:
                return cand_oi
        if venue == "gate":
            # Gate futures ticker total_size is double-sided contracts (2 * position_size).
            raw = _opt_float(tinfo.get("total_size"))
            if raw is not None and raw > 0:
                return (raw * cs / 2.0) if is_inverse else (raw * cs * last / 2.0)
        elif venue == "bitget":
            # Bitget v2 swap ticker holdingAmount is double-sided (base coins for linear, contracts for inverse).
            raw = _opt_float(tinfo.get("holdingAmount"))
            if raw is not None and raw > 0:
                return (raw * cs / 2.0) if is_inverse else (raw * last / 2.0)
        elif venue == "mexc":
            raw = _opt_float(tinfo.get("holdVol"))
            if raw is not None and raw > 0:
                return (raw * cs) if is_inverse else (raw * cs * last)
        elif venue in ("kucoin", "hyperliquid"):
            raw = _opt_float(tinfo.get("openInterest"))
            if raw is not None and raw > 0:
                return (raw * cs) if is_inverse else (raw * cs * last)
        return None

    @staticmethod
    def _parse_venue_tickers(
        venue: str,
        want_swap: bool,
        tickers: dict[str, Any],
        loaded_markets: dict[str, Any],
        funding_map: dict[str, tuple[float, float]],
        oi_map: dict[str, float],
        mark_index_map: dict[str, tuple[float | None, float | None]] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        mi_map = mark_index_map or {}
        prelim: list[tuple[str, dict[str, Any]]] = []
        for sym_k, tk in tickers.items():
            if not isinstance(tk, dict):
                continue
            if (want_swap and ":" not in sym_k) or (not want_swap and ":" in sym_k):
                continue
            quote_part = sym_k.split("/", 1)[1].split(":", 1)[0] if "/" in sym_k else ""
            if quote_part not in ("USDT", "USD", "USDC"):
                continue
            base = sym_k.split("/", 1)[0].upper()
            asset_cls = _market_asset_class(loaded_markets.get(sym_k))
            if asset_cls in _NON_CRYPTO_ASSET_CLASSES or is_tokenized_equity_base(base, asset_class=asset_cls):
                continue
            last = _opt_float(tk.get("last") or tk.get("close"))
            if last is None or last <= 0:
                continue
            pct_v = _opt_float(tk.get("percentage"))
            qv = _opt_float(tk.get("quoteVolume"))
            bv = _opt_float(tk.get("baseVolume"))
            tinfo = tk["info"] if isinstance(tk.get("info"), dict) else {}
            raw_mkt = loaded_markets.get(sym_k)
            mkt: dict[str, Any] = raw_mkt if isinstance(raw_mkt, dict) else {}
            cs_raw = _opt_float(mkt.get("contractSize"))
            cs = cs_raw if (cs_raw is not None and cs_raw > 0) else 1.0
            is_contract = bool(mkt.get("contract")) or want_swap
            is_inverse = bool(mkt.get("inverse")) or (
                want_swap and "/USD:" in sym_k and not sym_k.endswith((":USDT", ":USDC"))
            )
            if venue == "okx" and want_swap and tinfo.get("volCcy24h") not in (None, ""):
                # Live-verified OKX fix: CCXT baseVolume is contracts (not coins), inflating turnover 100x-483x;
                # volCcy24h is exact base coins for both linear and inverse OKX swaps.
                vol_ccy = _opt_float(tinfo.get("volCcy24h"))
                if vol_ccy is not None and vol_ccy >= 0:
                    qv = vol_ccy * last
            elif is_inverse and qv is not None and bv is not None and bv > 0:
                # Live-verified KuCoin inverse fix: quoteVolume is in base coin (e.g. BTC) while baseVolume is USD contracts.
                usd_from_contracts = bv * cs
                if usd_from_contracts > qv * 5.0 and abs(qv * last - usd_from_contracts) < abs(qv - usd_from_contracts):
                    qv = usd_from_contracts
            elif qv is None and bv is not None:
                if is_inverse:
                    qv = bv * cs
                elif is_contract and cs != 1.0:
                    qv = bv * cs * last
                else:
                    qv = bv * last
            full_sym = f"{venue}:{sym_k}"
            f8, f_ann = funding_map.get(sym_k, (None, None))
            oi_val = oi_map.get(sym_k)
            if want_swap and oi_val is None and tinfo:
                oi_val = CryptoBoardService._ticker_oi_usd(
                    venue, tinfo, cs=cs, last=last, is_inverse=is_inverse
                )
            mark_p, idx_p = mi_map.get(sym_k, (None, None))
            if mark_p is None:
                mark_p = _opt_float(tk.get("markPrice") or tinfo.get("markPrice") or tinfo.get("markPx"))
            if idx_p is None:
                idx_p = _opt_float(tk.get("indexPrice") or tinfo.get("indexPrice") or tinfo.get("idxPx") or tinfo.get("indexPx"))
            basis_pct = (
                round(((mark_p - idx_p) / idx_p) * 100.0, 4)
                if (want_swap and mark_p is not None and idx_p is not None and idx_p > 0)
                else None
            )
            prelim.append((sym_k, {
                "instrumentId": None, "symbol": full_sym, "code": full_sym, "name": sym_k,
                "base": base, "venue": venue, "market": "CR", "kind": "perp" if want_swap else "spot",
                "assetClass": asset_cls, "ccy": quote_part,
                "dp": 2 if last >= 10 else 4 if last >= 0.1 else 6,
                "last": last, "prev": _opt_float(tk.get("open")),
                "pct": round(pct_v, 2) if pct_v is not None else None,
                "turnover": qv, "volume": bv, "funding8h": f8, "fundingAnnual": f_ann,
                "mark": mark_p, "index": idx_p, "basisPct": basis_pct,
                "oi": oi_val, "sym": True, "crypto": True,
                "industry": crypto_sector_for(base, translate=False), "closed": False,
            }))
        prelim.sort(key=lambda pair: -(pair[1].get("turnover") or 0.0))
        return prelim[:400]

    def _attach_ticker_ids(
        self, venue: str, top_prelim: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        out_rows: list[dict[str, Any]] = []
        for sym_k, row_d in top_prelim:
            iid = self.board.market.identity.find_code(venue, sym_k)
            row_d["instrumentId"] = iid
            if iid:
                rec = self.board.market.identity.record(iid)
                if rec and rec.get("assetClass"):
                    row_d["assetClass"] = str(rec["assetClass"])
            if str(row_d.get("assetClass") or "").lower() in _NON_CRYPTO_ASSET_CLASSES or is_tokenized_equity_base(
                str(row_d.get("base") or ""), asset_class=row_d.get("assetClass")
            ):
                continue
            out_rows.append(row_d)
        return out_rows

    async def _fetch_crypto_sparklines(
        self,
        pairs: list[tuple[str, str]],
        *,
        ttl_seconds: float = 60.0,
        force: bool = False,
        timeout: float = 4.5,
    ) -> dict[str, dict[str, Any]]:
        """Fetch real 24h 1h OHLCV closes via CCXT for crypto tiles, Global BTC/ETH, and Watchlist rows."""
        if not pairs or (self.board.market.ctx is None and not force):
            return self.board._crypto_sparks
        needed: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for venue, sym in pairs:
            if not venue or not sym or (venue, sym) in seen:
                continue
            seen.add((venue, sym))
            full_key = f"{venue}:{sym}"
            if not force and self.board._cache.is_fresh_entry(self.board._crypto_sparks.get(full_key), ttl_seconds):
                continue
            needed.append((venue, sym))
        if not needed:
            return self.board._crypto_sparks

        async def _one(venue: str, sym: str) -> None:
            if not self.board._source_enabled(venue):
                return
            entry = self.board.market.registry.entries.get(venue)
            if entry is None:
                return

            async def _load_spark() -> dict[str, Any] | None:
                client = entry.source.client(venue, "production")
                ohlcv = await asyncio.wait_for(client.fetch_ohlcv(sym, "1h", limit=25), timeout=timeout)
                valid_bars = [bar for bar in (ohlcv or []) if len(bar) >= 5 and bar[4] is not None and float(bar[4]) > 0]
                if len(valid_bars) < 2:
                    return None
                tail = valid_bars[-24:]
                closes = [float(bar[4]) for bar in tail]
                sp_vals = [round(x, 6 if x < 1 else 4 if x < 100 else 2) for x in closes]
                intraday_pts = [
                    {
                        "t": iso_of_ns(int(bar[0]) * 1_000_000),
                        "c": float(bar[4]),
                        "v": float(bar[5] or 0.0) if len(bar) >= 6 and bar[5] is not None else 0.0,
                    }
                    for bar in tail
                ]
                return {
                    "spark": sp_vals,
                    "intradaySpark": sp_vals,
                    "intraday": intraday_pts,
                    "prev": closes[0],
                    "last": closes[-1],
                }

            await self.board._cache.fetch_entry(
                self.board._crypto_sparks,
                f"{venue}:{sym}",
                ttl_seconds,
                _load_spark,
                force=force,
                timeout=timeout,
                task_namespace="crypto_spark",
            )

        await asyncio.gather(*(_one(v, s) for v, s in needed[:12]), return_exceptions=True)
        return self.board._crypto_sparks

    async def _fetch_coingecko_bundle(
        self, *, force: bool = False, wait: bool = True, timeout: float = 6.0
    ) -> dict[str, Any]:
        """Fetch CoinGecko markets, categories, and global stats with independent caches and sequential pacing."""
        cg = self.board._coingecko_source()
        if cg is None or not self.board._can_refresh(cg.base_url):
            return {"bySymbol": {}, "categories": [], "global": None, "attribution": None}

        async def _run_part(part_key: str, ttl: float, fn: Any) -> None:
            await self.board._run_refresh(part_key, ttl, lambda: fn(force=force), wait=wait, force=force, timeout=timeout)

        await _run_part("coingecko:global", 300.0, cg.fetch_global)
        await _run_part("coingecko:markets", 300.0, cg.fetch_markets_snapshot)
        await _run_part("coingecko:categories", 360.0, cg.fetch_categories)

        cg_errs = [self.board._errors[k] for k in ("coingecko:markets", "coingecko:categories", "coingecko:global") if k in self.board._errors]
        if len(cg_errs) == 3:
            self.board._errors["coingecko"] = cg_errs[0]
        else:
            self.board._errors.pop("coingecko", None)

        return {
            "bySymbol": (cg._markets_cache or {}).get("bySymbol") or {},
            "categories": (cg._categories_cache or {}).get("categories") or [],
            "global": cg._global_cache,
            "attribution": getattr(cg, "descriptor", {}).get("attribution") or "Data provided by CoinGecko",
        }

    async def crypto_categories(self, *, force: bool = False) -> dict[str, Any]:
        bundle = await self.board._fetch_coingecko_bundle(force=force, wait=True, timeout=6.0)
        return {
            "categories": bundle["categories"],
            "attribution": bundle["attribution"],
            "refreshedAt": iso_of_ns(now_ns()),
        }

    async def crypto_global(self, *, force: bool = False) -> dict[str, Any]:
        bundle = await self.board._fetch_coingecko_bundle(force=force, wait=True, timeout=6.0)
        g = bundle["global"] or {}
        return {
            "totalMarketCapUsd": g.get("totalMarketCapUsd"),
            "totalVolume24hUsd": g.get("totalVolume24hUsd"),
            "btcDominance": g.get("btcDominance"),
            "ethDominance": g.get("ethDominance"),
            "marketCapChange24h": g.get("marketCapChange24h"),
            "activeCryptocurrencies": g.get("activeCryptocurrencies"),
            "attribution": bundle["attribution"],
            "refreshedAt": iso_of_ns(now_ns()),
        }

    def _crypto_news_rows(self, ui_language: str | None = None, *, limit: int = 8) -> list[dict[str, Any]]:
        """Latest crypto news from enabled ``crypto_rss`` feeds or coin-tagged enabled flashes."""
        lang = ui_language or active_language()
        switches = self.board.market.intel.store.provider_switches(lang)
        enabled_all = [s["id"] for s in switches if s["enabled"]]
        enabled_crypto_rss = [
            s["id"] for s in switches if s["enabled"] and s.get("category") == "crypto_rss"
        ]
        return self.board.market.intel.store.query_crypto_news(
            enabled_crypto_rss, flash_providers=enabled_all, limit=limit
        )

    async def _ensure_crypto_news(self, ui_language: str | None = None, *, force: bool = False) -> None:
        """Non-blocking refresh of flashes for crypto overview; waits up to 2.5s on cold start if empty."""
        lang = ui_language or active_language()
        existing = await in_worker(self.board._crypto_news_rows, lang, limit=1)
        intel = self.board.market.intel
        if not existing:
            await self.board._await_bounded(
                asyncio.create_task(intel.refresh_flashes_if_stale(lang, wait=True, force=force)),
                2.5,
            )
        else:
            await intel.refresh_flashes_if_stale(lang, wait=False, force=force)
