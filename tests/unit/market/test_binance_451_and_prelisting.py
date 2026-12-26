"""Tests for Binance 451 cooldown skip, empty perpetual failure propagation, and pre-listing none rule."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from pathlib import Path

import numpy as np

from modules.market.backend import common
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, MarketError, ns_of_date
from modules.market.backend.planner import PUBLISH_GRACE, RETRY_LATE, RETRY_REFUSED
from modules.market.backend.sources.base import History, Source, Target, archive, coverage, row
from modules.market.backend.sources.binance_files import BinanceFiles
from vocabulary.instruments import MarketInstrument, ohlcv_series

MINUTE = 60 * 10**9
HOUR = 60 * MINUTE


def _bars(start: int, end: int, step: int) -> dict[str, np.ndarray]:
    times = np.arange(start, end, step, dtype=np.int64)
    ones = np.ones(len(times), dtype=np.float64)
    return {
        "time": times,
        "close_time": times + step,
        "open": ones.copy(),
        "high": ones.copy(),
        "low": ones.copy(),
        "close": ones.copy(),
        "volume": ones.copy(),
    }


class _BinanceLikeSource(Source):
    """Self-contained Binance-like source with spot + futures/um archives, optional 451 API, and optional WS."""

    id = "binance"
    descriptor = {
        "name": "Binance",
        "sourceIds": ["binance"],
        "kinds": ["bars"],
        "assetClasses": ["crypto"],
        "credentials": "none",
        "paid": False,
        "supports": ["history", "live"],
    }

    def __init__(self, market, *, live_connects: bool = False):
        super().__init__(market)
        self.refuse_scopes: set[str] = set()
        self.empty_archives: set[str] = set()  # symbols whose archive files all 404
        self.fail_archives: dict[tuple[str, int], MarketError] = {}
        self.api_calls: list[tuple[str, int, int]] = []
        self.archive_calls: list[tuple[str, tuple[str, int]]] = []
        self.live_connects = live_connects
        self.live_queue: asyncio.Queue[dict] = asyncio.Queue()

    def rate_limit_scope(self, source_id: str, instrument: dict) -> str:
        return "spot" if instrument.get("marketType") == "spot" else "futures/um"

    async def describe(self, source_id: str) -> dict:
        files = [
            archive("month", "2020-01-01", "P3D"),
            archive("day", "2020-01-01", "PT12H"),
        ]
        spot = {"venues": ["binance"], "marketTypes": ["spot"]}
        swap = {"venues": ["binance"], "marketTypes": ["swap"]}
        return coverage(
            [
                row(spot, "bars", [("4h", "2020-01-01", 1000, {"archives": files})], live="none"),
                row(
                    swap,
                    "bars",
                    [
                        ("1m", "P30D", 1000, {"archives": files}),
                        ("4h", "P30D", 1000, {"archives": files}),
                    ],
                    live="realtime" if self.live_connects else "none",
                    live_periods=["1m"] if self.live_connects else None,
                ),
            ],
            concurrency=4,
            rpm=None,
        )

    async def history(
        self,
        source_id: str,
        target: Target,
        kind: str,
        timeframe: str | None,
        price_basis: str,
        start: int,
        end: int,
        archive: tuple[str, int] | None = None,
    ) -> History:
        sym = target.instrument["symbol"]
        scope = "spot" if target.instrument["marketType"] == "spot" else "futures/um"
        step = 4 * HOUR if timeframe == "4h" else MINUTE
        if archive is not None:
            self.archive_calls.append((sym, archive))
            if archive in self.fail_archives:
                raise self.fail_archives[archive]
            if sym in self.empty_archives:
                return History(_bars(0, 0, step), missing=True)
            return History(_bars(start, end, step))
        self.api_calls.append((sym, start, end))
        if scope in self.refuse_scopes:
            raise MarketError(
                "forbidden",
                "Binance refused the request (HTTP 451: not available from this region)",
                source_id="binance",
                status=451,
            )
        return History(_bars(start, end, step))

    async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
        yield {"type": "subscribed", "mode": "live"}
        while True:
            event = await self.live_queue.get()
            yield event


def _contract(symbol: str, *, market_type: str = "swap") -> dict:
    base = symbol.split("/")[0]
    spot = market_type == "spot"
    return {
        "identityVersion": 1,
        "venueId": "binance",
        "symbol": symbol,
        "displaySymbol": symbol,
        "base": base,
        "quote": "USDT",
        "settle": None if spot else "USDT",
        "marketType": market_type,
        "assetClass": "crypto",
        "contractOrientation": "none" if spot else "linear",
        "calendarId": "24_7",
        "adjustmentEligible": False,
        "active": True,
    }


async def _next_of(reader, want_type: str) -> dict:
    while True:
        item = await anext(reader)
        if item["type"] == want_type:
            return item


def test_binance_451_cooldown_skips_api_for_second_symbol_and_isolates_spot(tmp_path: Path):
    now = ns_of_date("2025-05-10") + 14 * HOUR
    common.set_clock(lambda: now)

    async def scenario():
        market = Market(None, tmp_path, sources=[])
        src = _BinanceLikeSource(market)
        src.refuse_scopes.add("futures/um")
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            ids = market.identity.upsert_contracts(
                "binance",
                [
                    _contract("BTC/USDT:USDT", market_type="swap"),
                    _contract("ETH/USDT:USDT", market_type="swap"),
                    _contract("BTC/USDT", market_type="spot"),
                ],
            )
            btc_perp, eth_perp, btc_spot = (market.identity.record(i) for i in ids)
            s_btc = ohlcv_series(MarketInstrument.from_wire(btc_perp), "4h")
            s_eth = ohlcv_series(MarketInstrument.from_wire(eth_perp), "4h")
            s_spot = ohlcv_series(MarketInstrument.from_wire(btc_spot), "4h")

            # 1) Cold open of BTC perp 4h: hits fapi once (451), then fills all published archive days cleanly.
            async with aclosing(market.sessions.open({"instrument": btc_perp, "series": s_btc.to_dict(), "warmup": 60})) as reader, asyncio.timeout(10):
                first = (await _next_of(reader, "replace"))["page"]
                whole = (await _next_of(reader, "replace"))["page"]
            assert first["fill"]["state"] == "filling"
            assert len(whole["columns"]["time"]) > 0
            assert whole["fill"]["state"] == "partial"
            assert whole["fill"]["problem"]["status"] == 451
            assert len([c for c in src.api_calls if c[0] == "BTC/USDT:USDT"]) == 1

            # 2) Cold open of ETH perp 4h during cooldown: ZERO API calls, straight to archive files!
            src.api_calls.clear()
            src.archive_calls.clear()
            async with aclosing(market.sessions.open({"instrument": eth_perp, "series": s_eth.to_dict(), "warmup": 60})) as reader, asyncio.timeout(10):
                _ = await _next_of(reader, "replace")
                whole_eth = (await _next_of(reader, "replace"))["page"]
            assert src.api_calls == []
            assert len(src.archive_calls) > 0
            assert len(whole_eth["columns"]["time"]) > 0
            assert whole_eth["fill"]["problem"]["status"] == 451

            # 3) Binance Spot scope is isolated: futures/um 451 does NOT skip spot API!
            plan_spot = market.data.plan(btc_spot, s_spot, now - 2 * DAY_NS)
            fill_spot = await market.data.fill(plan_spot, now - 2 * DAY_NS, now, limit=None)
            assert fill_spot.state == "done"
            assert any(c[0] == "BTC/USDT" for c in src.api_calls)

            # 4) Route change clears cooldown and lets API succeed once unblocked.
            src.refuse_scopes.clear()
            src.api_calls.clear()
            await market.route_changed()
            plan_eth = market.data.plan(eth_perp, s_eth, now - DAY_NS)
            fill_eth = await market.data.fill(plan_eth, now - DAY_NS, now, limit=None)
            assert fill_eth.state == "done"
            assert any(c[0] == "ETH/USDT:USDT" for c in src.api_calls)
        finally:
            await market.close()

    try:
        asyncio.run(scenario())
    finally:
        common.set_clock(None)


def test_empty_perpetual_chart_surfaces_451_problem_and_survives_live_status(tmp_path: Path):
    now = ns_of_date("2025-05-10") + 14 * HOUR
    common.set_clock(lambda: now)

    async def scenario():
        market = Market(None, tmp_path, sources=[])
        src = _BinanceLikeSource(market, live_connects=True)
        src.refuse_scopes.add("futures/um")
        src.empty_archives.add("NEWCOIN/USDT:USDT")
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_contracts(
                "binance", [_contract("NEWCOIN/USDT:USDT", market_type="swap")]
            )[0]
            record = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(record), "1m")

            seen_replaces: list[dict] = []
            seen_statuses: list[dict] = []
            async with aclosing(market.sessions.open({"instrument": record, "series": series.to_dict(), "warmup": 300})) as reader, asyncio.timeout(10):
                # Read until we see the post-fill empty replace AND the status carrying the 451 problem.
                for _ in range(12):
                    item = await anext(reader)
                    if item["type"] == "replace":
                        seen_replaces.append(item["page"])
                    elif item["type"] == "status":
                        seen_statuses.append(item)
                    if (
                        len(seen_replaces) >= 2
                        and any(s.get("problem") and s["problem"].get("status") == 451 for s in seen_statuses)
                    ):
                        break

                final_page = seen_replaces[-1]
                assert final_page["columns"]["time"] == []
                assert final_page["fill"]["state"] == "failed"
                assert final_page["fill"]["problem"]["status"] == 451

                # Even after WS is live, status keeps the 451 problem until an actual bar lands.
                problem_statuses = [s for s in seen_statuses if s.get("problem") and s["problem"].get("status") == 451]
                assert problem_statuses

                # Once a live bar arrives, the empty-fill problem clears cleanly.
                t_bar = now - MINUTE
                await src.live_queue.put({
                    "type": "bar",
                    "closed": True,
                    "row": {
                        "time": t_bar,
                        "close_time": t_bar + MINUTE,
                        "open": 1.0,
                        "high": 1.1,
                        "low": 0.9,
                        "close": 1.05,
                        "volume": 50.0,
                    },
                })
                cleared = False
                for _ in range(6):
                    item = await anext(reader)
                    if item["type"] == "status" and item.get("problem") is None:
                        cleared = True
                        break
                assert cleared
        finally:
            await market.close()

    try:
        asyncio.run(scenario())
    finally:
        common.set_clock(None)


def test_binance_files_archive_ignores_fapi_451_from_markets_call(tmp_path: Path):
    """Downloading a data.binance.vision archive must not fail just because fapi markets() returned 451."""

    class _FakeSource:
        market = None
        egress = None

        async def markets(self, venue: str):
            raise MarketError("forbidden", "HTTP 451", source_id=venue, status=451)

    bf = BinanceFiles(_FakeSource())
    called_file = []

    async def fake_segments(record, onboard):
        assert onboard is None
        return {"cuts": [], "none": []}

    async def fake_file(fam, native, kind, timeframe, basis, file, start, end, lower, upper, *, record=None):
        called_file.append((fam, native, file))
        return History(_bars(start, end, HOUR))

    bf.segments = fake_segments
    bf._file = fake_file

    start = ns_of_date("2025-01-01")
    end = start + DAY_NS
    target = Target(_contract("BTC/USDT:USDT", market_type="swap"), [])
    ans = asyncio.run(bf.history(target, "bars", "1h", "last", start, end, ("day", start)))
    assert len(called_file) == 1
    assert len(ans.columns["time"]) == 24


def test_pre_listing_old_missing_archives_marked_none_not_unavailable(tmp_path: Path):
    """Archives older than PUBLISH_GRACE (14d past publish deadline) with 404 across all layers become 'none',
    while missing archives within PUBLISH_GRACE still keep 6h RETRY_LATE and file errors stay unavailable/failed."""
    now = ns_of_date("2025-05-10") + 14 * HOUR
    common.set_clock(lambda: now)

    async def scenario():
        market = Market(None, tmp_path, sources=[])
        src = _BinanceLikeSource(market)
        src.empty_archives.add("RECENTCOIN/USDT:USDT")
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_contracts(
                "binance", [_contract("RECENTCOIN/USDT:USDT", market_type="swap")]
            )[0]
            record = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(record), "4h")

            # 1) Old pre-listing span (Jan 2022, > 3 years before NOW and outside P30D API):
            #    all month + day archives 404 -> recorded directly as "none", ZERO unavailable retries!
            old_start = ns_of_date("2022-01-01")
            old_end = ns_of_date("2022-02-01")
            plan = market.data.plan(record, series, old_start)
            fill_old = await market.data.fill(plan, old_start, old_end, limit=None)
            assert fill_old.state == "done" and fill_old.problem is None
            pointer = market.store.pointer(plan.key)
            assert pointer is not None
            assert pointer.get("unavailable", []) == []
            assert [old_start, old_end, "none"] in pointer["spans"]

            # Re-filling that pre-listing span does zero requests (already confirmed none).
            src.archive_calls.clear()
            assert (await market.data.fill(plan, old_start, old_end, limit=None)).state == "not_needed"
            assert src.archive_calls == []

            # 2) Recent missing archive within PUBLISH_GRACE (2025-04-05, whose April month file was due
            #    2025-05-04 = 6.5 days before NOW < 14d, and outside P30D API = 2025-04-10):
            #    must STILL record unavailable with RETRY_LATE (NOT none!).
            recent_start = ns_of_date("2025-04-05")
            recent_end = ns_of_date("2025-04-06")
            assert now - (ns_of_date("2025-05-01") + 3 * DAY_NS) < PUBLISH_GRACE
            fill_recent = await market.data.fill(plan, recent_start, recent_end, limit=None)
            assert fill_recent.problem is not None and fill_recent.problem["code"] == "no_data"
            gaps = [g for g in market.data.gaps(plan, recent_start, recent_end) if g["reason"] == "unavailable"]
            assert len(gaps) == 1
            assert gaps[0]["retryAt"] == str(now + RETRY_LATE)

            # 3) An old archive that failed with HTTP 403 (not 404/missing) must NEVER be marked none!
            err_start = ns_of_date("2022-03-01")
            err_end = ns_of_date("2022-03-02")
            src.fail_archives[("month", err_start)] = MarketError("forbidden", "403", source_id="binance", status=403)
            fill_err = await market.data.fill(plan, err_start, err_end, limit=None)
            assert fill_err.problem is not None and fill_err.problem["status"] == 403
            err_gaps = [g for g in market.data.gaps(plan, err_start, err_end) if g["reason"] == "unavailable"]
            assert len(err_gaps) == 1
            assert err_gaps[0]["retryAt"] == str(now + RETRY_REFUSED)
        finally:
            await market.close()

    try:
        asyncio.run(scenario())
    finally:
        common.set_clock(None)


def test_active_451_cooldown_never_marks_api_reachable_span_permanently_none(tmp_path: Path):
    """During a 451 API cooldown, a missing archive older than PUBLISH_GRACE that is still inside
    the API's depth must be recorded unavailable (451), never permanently 'none'."""
    now = ns_of_date("2025-05-10") + 14 * HOUR
    common.set_clock(lambda: now)

    async def scenario():
        market = Market(None, tmp_path, sources=[])
        src = _BinanceLikeSource(market)
        src.refuse_scopes.add("spot")
        src.empty_archives.add("SPOTNEW/USDT")
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_contracts(
                "binance", [_contract("SPOTNEW/USDT", market_type="spot")]
            )[0]
            record = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(record), "4h")

            # Spot API depth reaches back to 2020-01-01; seed active 451 cooldown for ("binance", "spot").
            old_start = ns_of_date("2023-01-01")
            old_end = ns_of_date("2023-01-02")
            plan = market.data.plan(record, series, old_start)
            prob = MarketError("forbidden", "HTTP 451", source_id="binance", status=451).problem()
            market.data.record_api_refusal(plan, now + RETRY_REFUSED, prob)

            # Archives 404 and are > 2 years old (> PUBLISH_GRACE), but API was skipped only due to 451 cooldown.
            fill = await market.data.fill(plan, old_start, old_end, limit=None)
            assert fill.problem is not None and fill.problem["status"] == 451
            pointer = market.store.pointer(plan.key)
            assert pointer is not None
            assert not [s for s in pointer["spans"] if s[2] == "none"]
            assert any(u[3].get("status") == 451 for u in pointer.get("unavailable", []))

            # Once proxy changes, API succeeds and fills the span instead of being locked out by a false 'none'.
            src.refuse_scopes.clear()
            await market.route_changed()
            fill_ok = await market.data.fill(plan, old_start, old_end, limit=None)
            assert fill_ok.state == "done" and fill_ok.problem is None
            assert len(market.store.read(plan.key, old_start, old_end)["time"]) == 6
        finally:
            await market.close()

    try:
        asyncio.run(scenario())
    finally:
        common.set_clock(None)
