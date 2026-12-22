"""Crypto board service: CCXT spot+swap snapshots, funding/OI, 24h sparklines, CoinGecko bundle, and news."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

import numpy as np
from talyx_sdk.i18n import language as active_language
from talyx_sdk.i18n import t

from ..common import MarketError, iso_of_ns, now_ns
from ..routing import in_worker
from ..sources.crypto import FUNDING_VENUES
from ..sources.crypto import VENUES as CRYPTO_VENUES
from .common import _opt_float
from .crypto_rules import _NON_CRYPTO_ASSET_CLASSES, _market_asset_class, crypto_sector_for

logger = logging.getLogger(__name__)


class CryptoBoardService:
    """Explicit service for Crypto exchange snapshots, funding/OI, sparklines, and CoinGecko metadata."""

    def __init__(self, board: Any) -> None:
        self.board = board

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
        """Dynamically generate Crypto scope options from enabled exchanges (Spot + Perpetual)."""
        enabled = self.board._enabled_crypto_venues()
        scopes: list[dict[str, Any]] = []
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
        """Resolve ``(venue, market_type)`` for crypto overview scopes."""
        enabled = self.board._enabled_crypto_venues()
        default_venue = "binance" if "binance" in enabled else (enabled[0] if enabled else "binance")
        if ":" in raw_scope:
            s_kind, _, s_ven = raw_scope.partition(":")
            mtype = "swap" if s_kind in ("perp", "swap") else "spot"
            return s_ven or venue or default_venue, mtype
        if raw_scope in ("perp", "swap"):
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
        """Fetch live tickers (+ funding rates & OI for perpetuals) from an enabled CCXT crypto venue."""
        if not self.board._source_enabled(venue):
            return False
        if self.board.market.ctx is None and not force:
            return False
        key = f"crypto:{venue}:{market_type}"
        want_swap = market_type in ("swap", "perp", "perpetual")

        async def _fetch() -> None:
            client, loaded_markets, tickers = await self._fetch_venue_tickers(venue, want_swap)
            funding_map = await self._fetch_venue_funding(venue, client) if want_swap else {}
            oi_map = await self._fetch_venue_oi(client) if want_swap else {}
            top_prelim = self._parse_venue_tickers(venue, want_swap, tickers, loaded_markets, funding_map, oi_map)
            rows = await in_worker(self._attach_ticker_ids, venue, top_prelim)
            if rows:
                self.board._crypto_snapshots[(venue, "swap" if want_swap else "spot")] = rows

        return await self.board._run_refresh(key, ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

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

    async def _fetch_venue_funding(self, venue: str, client: Any) -> dict[str, tuple[float, float]]:
        import ccxt

        from ..sources.crypto import (
            extract_funding_interval_hours,
            extract_funding_rate,
            normalize_funding_8h,
        )

        funding_map: dict[str, tuple[float, float]] = {}
        if venue not in FUNDING_VENUES or not hasattr(client, "fetch_funding_rates"):
            return funding_map
        try:
            frates = await client.fetch_funding_rates()
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError, ccxt.BaseError) as exc:
            logger.debug("fetch_funding_rates failed for %s: %s", venue, exc)
            return funding_map
        if not isinstance(frates, dict):
            return funding_map
        for sym_k, fr in frates.items():
            if not isinstance(fr, dict):
                continue
            try:
                r_val = extract_funding_rate(venue, fr)
                iv_h = extract_funding_interval_hours(venue, fr) or 8.0
                f8 = normalize_funding_8h(r_val, iv_h)
                if np.isfinite(f8):
                    funding_map[sym_k] = (round(f8 * 100.0, 4), round(f8 * 100.0 * 3.0 * 365.0, 2))
            except (ValueError, TypeError):
                continue
        return funding_map

    async def _fetch_venue_oi(self, client: Any) -> dict[str, float]:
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
        for sym_k, oi_rec in ois.items():
            if not isinstance(oi_rec, dict):
                continue
            oi_usd = _opt_float(oi_rec.get("openInterestValue"))
            if oi_usd is not None and oi_usd > 0:
                oi_map[sym_k] = oi_usd
        return oi_map

    @staticmethod
    def _parse_venue_tickers(
        venue: str,
        want_swap: bool,
        tickers: dict[str, Any],
        loaded_markets: dict[str, Any],
        funding_map: dict[str, tuple[float, float]],
        oi_map: dict[str, float],
    ) -> list[tuple[str, dict[str, Any]]]:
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
            if asset_cls in _NON_CRYPTO_ASSET_CLASSES:
                continue
            last = _opt_float(tk.get("last") or tk.get("close"))
            if last is None or last <= 0:
                continue
            pct_v = _opt_float(tk.get("percentage"))
            qv = _opt_float(tk.get("quoteVolume"))
            bv = _opt_float(tk.get("baseVolume"))
            if qv is None and bv is not None:
                qv = bv * last
            full_sym = f"{venue}:{sym_k}"
            f8, f_ann = funding_map.get(sym_k, (None, None))
            oi_val = oi_map.get(sym_k)
            if want_swap and oi_val is None and isinstance(tk.get("info"), dict):
                tinfo = tk["info"]
                for oi_k in ("openInterestValue", "oiValue", "open_interest_value", "openInterestUsd"):
                    cand_oi = _opt_float(tinfo.get(oi_k))
                    if cand_oi is not None and cand_oi > 0:
                        oi_val = cand_oi
                        break
            prelim.append((sym_k, {
                "instrumentId": None, "symbol": full_sym, "code": full_sym, "name": sym_k,
                "base": base, "venue": venue, "market": "CR", "kind": "perp" if want_swap else "spot",
                "assetClass": asset_cls, "ccy": quote_part,
                "dp": 2 if last >= 10 else 4 if last >= 0.1 else 6,
                "last": last, "prev": _opt_float(tk.get("open")),
                "pct": round(pct_v, 2) if pct_v is not None else None,
                "turnover": qv, "volume": bv, "funding8h": f8, "fundingAnnual": f_ann,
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
            if str(row_d.get("assetClass") or "").lower() in _NON_CRYPTO_ASSET_CLASSES:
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
