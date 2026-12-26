"""Self-contained Wave 1 Block 1A regression tests:
- data_format 6 -> 7 upgrade (global watchlists + monthly->daily Parquet), v5->v6->v7, v6 backup import into v7
- clear_workspace never deletes global watchlists + single global market.watchlists stream
- Daily-partitioned high-frequency trades/order_book, trade_id preservation, recording -> backfill -> footprint/CVD,
  day-cached render() POC (no full-range read_trades), throttled order-book writes, ENOSPC clean stop
- bars.merge column-level extension preservation & month-archive missing-day verification before marking 'have'
- Routing iron laws (history=False filters live=='none', non-bars filters periods=[], paid ranking,
  Databento 402 -> Yahoo fallback, IB/Futu unblocked, Gate archive 'until' respected)
- Single source of truth capabilities.py (US/CN/HK/TW/FX/MT5/crypto spot/swap/future/option, index/ETF filters,
  dynamic supportsDelisted, 7 timeframes + coveredBy, Scheme A mixed-selection counts & zero-crosstalk split_fetch_batches)
- Footprint floor bucketing, bin_order_book float epsilon, low-price coin step, imbalance min-vol + gap-sweep,
  read_footprint closes[-1] cache safety, backfill unit.none skip, FootprintSessionParams.mode, DeleteData market/venue.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from talyx_sdk.migration import PostImportContext

from modules.market.backend import bars, capabilities, routing
from modules.market.backend import migration as market_migration
from modules.market.backend import public_inputs as inputs
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns, ns_of_date
from modules.market.backend.entry import upgrade_v7_global_watchlists_and_daily_store
from modules.market.backend.microstructure_calc import (
    _auto_price_step,
    bin_order_book,
    bin_price,
    build_footprint_bars,
)
from modules.market.backend.microstructure_parts import backfill as ms_backfill
from modules.market.backend.microstructure_parts.daily_store import (
    is_daily_label,
    is_monthly_label,
    migrate_monthly_to_daily,
)
from modules.market.backend.models import FootprintSessionParams
from modules.market.backend.planner import Unit
from modules.market.backend.sources.base import History, Source, archive, coverage, row
from modules.market.backend.store import (
    SeriesKey,
    SeriesStore,
    Spans,
    partition_bounds,
    partition_unit,
)
from modules.market.backend.workspace_store import WorkspaceStore
from vocabulary.identity import instrument_id
from vocabulary.instruments import MarketInstrument, ohlcv_series


def _run(coro):
    return asyncio.run(coro)


def _crypto_inst(venue: str, symbol: str, market_type: str = "swap") -> dict:
    base = symbol.split("/")[0]
    quote = symbol.split("/")[1].split(":")[0]
    raw = {
        "identityVersion": 1,
        "venueId": venue,
        "symbol": symbol,
        "displaySymbol": symbol,
        "marketType": market_type,
        "assetClass": "crypto",
        "base": base,
        "quote": quote,
        "settle": quote if market_type != "spot" else None,
        "contractOrientation": "linear" if market_type != "spot" else "none",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }
    return {**raw, "instrumentId": instrument_id(raw)}


def _stock_inst(market: str, code: str, *, asset_class: str = "equity", cal: str | None = None) -> dict:
    cal_id = cal or {"US": "XNYS", "CN": "XSHG", "HK": "XHKG", "TW": "XTAI", "FX": "FX_24_5"}.get(market, "XNYS")
    raw = {
        "identityVersion": 2,
        "venueId": market,
        "symbol": code,
        "displaySymbol": code,
        "marketType": "spot",
        "assetClass": asset_class,
        "calendarId": cal_id,
        "adjustmentEligible": asset_class in ("equity", "fund"),
    }
    return {**raw, "instrumentId": f"vi2_{market.lower()}_{code.lower().replace('.', '_').replace('^', '')}"}


def _write_legacy_monthly_part(store: SeriesStore, key: SeriesKey, month_label: str, cols: bars.Columns, source: str) -> None:
    """Create a v6-style YYYY-MM part and pointer.json directly on disk for migration testing."""
    directory = store.directory(key)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{month_label}.20261101000000000000.parquet"
    store._write_part(directory / name, cols)
    ptr = store.pointer(key) or {"revision": 1, "source": source, "spans": [], "parts": {}}
    ptr["parts"][month_label] = name
    t0, t1 = int(np.min(cols["time"])), int(np.max(cols["time"])) + 1
    ptr["spans"] = [[t0, t1, "have"]]
    store._summarize(directory, ptr)
    store._commit(key, directory, ptr, [])


# ── 1. Data format 6 -> 7, v5 -> v6 -> v7, v6 backup import into v7, clear_workspace ──


def test_v6_to_v7_upgrade_global_watchlists_and_monthly_to_daily_migration(tmp_path: Path):
    data_dir = tmp_path / "market_v6"
    data_dir.mkdir()
    ws_store = WorkspaceStore(data_dir / "workspace.sqlite")

    btc = _crypto_inst("okx", "BTC/USDT", "spot")
    aapl = _stock_inst("US", "AAPL")
    nvda = _stock_inst("US", "NVDA")
    msft = _stock_inst("US", "MSFT")
    amd = _stock_inst("US", "AMD")
    tsla = _stock_inst("US", "TSLA")

    def _insert_v6_wl(wl_id: str, ws: str, name: str, sections: list[dict], pos: int = 0) -> None:
        with ws_store.transaction():
            ws_store.db.execute(
                "INSERT INTO watchlists(id, workspace, name, revision, sections, position, updated_at) "
                "VALUES(?, ?, ?, 1, ?, ?, 1000)",
                (wl_id, ws, name, json.dumps(sections, separators=(",", ":")), pos),
            )

    def_sections = [
        {"id": "s1", "name": "Crypto", "members": [{"instrument": btc}]},
        {"id": "s2", "name": "Stocks", "members": [{"instrument": aapl}, {"instrument": nvda}]},
    ]
    def_sections_zh = [
        {"id": "s1", "name": "加密货币", "members": [{"instrument": btc}]},
        {"id": "s2", "name": "美股", "members": [{"instrument": aapl}, {"instrument": nvda}]},
    ]
    core_sections = [{"id": "s1", "name": "Core", "members": [{"instrument": aapl}, {"instrument": nvda}]}]

    # 3 workspaces: defaults (EN + EN + ZH), identical custom ("Core"), same-name different-content ("Tech")
    _insert_v6_wl("wl-def-1", "ws-alpha", "Watchlist", def_sections, 0)
    _insert_v6_wl("wl-core-1", "ws-alpha", "Core", core_sections, 1)
    _insert_v6_wl("wl-tech-1", "ws-alpha", "Tech", [{"id": "s1", "name": "", "members": [{"instrument": aapl}, {"instrument": msft}]}], 2)

    _insert_v6_wl("wl-def-2", "ws-beta", "Watchlist", def_sections, 0)
    _insert_v6_wl("wl-core-2", "ws-beta", "Core", core_sections, 1)
    _insert_v6_wl("wl-tech-2", "ws-beta", "Tech", [{"id": "s1", "name": "", "members": [{"instrument": nvda}, {"instrument": amd}]}], 2)

    _insert_v6_wl("wl-def-3", "ws-deleted-9999", "自选", def_sections_zh, 0)
    _insert_v6_wl("wl-tech-3", "ws-deleted-9999", "Tech", [{"id": "s1", "name": "", "members": [{"instrument": tsla}]}], 1)

    # Saved screens referencing the deduplicated watchlist IDs in ws-beta
    ws_store.put_screen("ws-beta", {
        "id": "sc-beta-def", "name": "On Default", "revision": 1, "mode": "formula",
        "scope": {"kind": "watchlist", "watchlistId": "wl-def-2"}, "timeframe": "1d", "formula": "close > 10",
    })
    ws_store.put_screen("ws-beta", {
        "id": "sc-beta-core", "name": "On Core", "revision": 1, "mode": "formula",
        "scope": {"kind": "watchlist", "watchlistId": "wl-core-2"}, "timeframe": "1d", "formula": "close > 10",
    })
    ws_store.close()

    # Legacy monthly Parquet parts for trades (3 days + same-ms trade_id) and order_book (2 days)
    sstore = SeriesStore(data_dir)
    d1 = ns_of_date("2026-11-01")
    d2 = ns_of_date("2026-11-02")
    d3 = ns_of_date("2026-11-03")
    tr_key = SeriesKey(btc["instrumentId"], "trades", "last", "continuous", None)
    tr_cols = {
        "time": np.asarray([d1 + 1000, d1 + 1000, d2 + 2000, d3 + 3000], dtype=np.int64),
        "price": np.asarray([70000.0, 70000.0, 71000.0, 72000.0], dtype=np.float64),
        "size": np.asarray([1.5, 1.5, 2.0, 3.0], dtype=np.float64),
        "side": np.asarray([1, 1, -1, 1], dtype=np.int8),
        "trade_id": np.asarray(["tid-a", "tid-b", "tid-c", "tid-d"], dtype=object),
    }
    _write_legacy_monthly_part(sstore, tr_key, "2026-11", tr_cols, "okx")

    ob_key = SeriesKey(btc["instrumentId"], "order_book", "last", "continuous", "1m")
    ob_cols = {
        "time": np.asarray([d1, d2], dtype=np.int64),
        "levels": np.asarray([
            json.dumps({"bids": [[70000.0, 2.0]], "asks": [[70010.0, 1.0]]}),
            json.dumps({"bids": [[71000.0, 3.0]], "asks": [[71010.0, 2.0]]}),
        ], dtype=object),
    }
    _write_legacy_monthly_part(sstore, ob_key, "2026-11", ob_cols, "okx")

    async def fake_call(action: str, _payload: dict):
        if action == "platform.workspace.list":
            return {"saved": [{"workspaceId": "ws-alpha", "name": "Alpha"}], "unreadable": []}
        if action == "platform.workspace.list_open":
            return [{"workspaceId": "ws-beta", "name": "Beta"}]
        raise AssertionError(f"Unexpected action {action}")

    ctx = SimpleNamespace(
        platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(data_dir)})),
        call=fake_call,
    )
    _run(upgrade_v7_global_watchlists_and_daily_store(ctx))
    # Run a second time to verify strict idempotency
    _run(upgrade_v7_global_watchlists_and_daily_store(ctx))

    market = Market(None, data_dir, sources=[])
    try:
        all_wls = market.watchlists.all()
        by_id = {w["id"]: w for w in all_wls}
        # Expect: wl-def-1, wl-core-1, wl-tech-1 ("Tech"), wl-tech-2 ("Tech (Beta)"), wl-tech-3 ("Tech (ws-delet)")
        assert set(by_id) == {"wl-def-1", "wl-core-1", "wl-tech-1", "wl-tech-2", "wl-tech-3"}
        assert by_id["wl-tech-1"]["name"] == "Tech"
        assert by_id["wl-tech-2"]["name"] == "Tech (Beta)"
        assert by_id["wl-tech-3"]["name"] == "Tech (ws-delet)"

        # Screens rewritten to canonical IDs
        sc_def = market.screens.get("ws-beta", "sc-beta-def")
        sc_core = market.screens.get("ws-beta", "sc-beta-core")
        assert sc_def["scope"]["watchlistId"] == "wl-def-1"
        assert sc_core["scope"]["watchlistId"] == "wl-core-1"

        # Redirects stored in meta and transparently resolved by Watchlists.get and read_action
        redirects = market.workspace_store.get_watchlist_redirects()
        assert redirects["wl-def-2"] == "wl-def-1"
        assert redirects["wl-def-3"] == "wl-def-1"
        assert redirects["wl-core-2"] == "wl-core-1"
        assert market.watchlists.get("wl-def-2")["id"] == "wl-def-1"
        assert market.watchlists.get("ws-beta", "wl-core-2")["id"] == "wl-core-1"
        detail = _run(market.watchlists.read_action({"view": "one", "watchlistId": "wl-def-3", "includeQuotes": False}))
        assert detail["watchlist"]["id"] == "wl-def-1"

        # Monthly trades & order_book migrated to daily YYYY-MM-DD parts with 100% data preserved
        tr_ptr = market.store.pointer(tr_key)
        assert tr_ptr is not None
        assert set(tr_ptr["parts"]) == {"2026-11-01", "2026-11-02", "2026-11-03"}
        assert all(is_daily_label(lbl) for lbl in tr_ptr["parts"])
        tr_read = market.store.read(tr_key)
        assert len(tr_read["time"]) == 4
        assert sorted(tr_read["trade_id"].tolist()) == ["tid-a", "tid-b", "tid-c", "tid-d"]

        ob_ptr = market.store.pointer(ob_key)
        assert ob_ptr is not None
        assert set(ob_ptr["parts"]) == {"2026-11-01", "2026-11-02"}
        ob_read = market.store.read(ob_key)
        assert len(ob_read["time"]) == 2
    finally:
        _run(market.close())


def test_v5_to_v6_to_v7_migrate_and_v6_backup_import_into_v7_idempotent(tmp_path: Path):
    market = Market(None, tmp_path / "m_v57", sources=[])
    try:
        btc = _crypto_inst("okx", "BTC/USDT", "spot")
        aapl = _stock_inst("US", "AAPL")
        nvda = _stock_inst("US", "NVDA")

        # v5 -> v6 -> v7 path: Watchlists.migrate() reuses unified global merge & dedupe logic
        res = market.watchlists.migrate([
            {
                "workspaceId": "ws-1",
                "name": "Desk One",
                "seeded": True,
                "watchlists": [
                    {"id": "wl-a", "name": "Watchlist", "revision": 1, "sections": [{"id": "s1", "name": "Crypto", "members": [{"instrument": btc}]}]},
                    {"id": "wl-c1", "name": "Leaders", "revision": 2, "sections": [{"id": "s1", "name": "", "members": [{"instrument": aapl}]}]},
                ],
            },
            {
                "workspaceId": "ws-2",
                "name": "Desk Two",
                "seeded": True,
                "watchlists": [
                    {"id": "wl-b", "name": "Watchlist", "revision": 1, "sections": [{"id": "s1", "name": "Crypto", "members": [{"instrument": btc}]}]},
                    {"id": "wl-c2", "name": "Leaders", "revision": 1, "sections": [{"id": "s1", "name": "", "members": [{"instrument": nvda}]}]},
                ],
            },
        ], done=True)
        assert res["migrated"] == 3 and res["skipped"] == 1
        by_id = {w["id"]: w for w in market.watchlists.all()}
        assert set(by_id) == {"wl-a", "wl-c1", "wl-c2"}
        assert by_id["wl-c2"]["name"] == "Leaders (Desk Two)"
        assert market.watchlists.get("wl-b")["id"] == "wl-a"

        # Mixed state: existing v7 daily part (2026-11-01) + legacy v6 monthly part (2026-11 covering Nov 1 & Nov 2)
        d1 = ns_of_date("2026-11-01")
        d2 = ns_of_date("2026-11-02")
        tr_key = SeriesKey(btc["instrumentId"], "trades", "last", "continuous", None)
        market.store.write(
            tr_key,
            {
                "time": np.asarray([d1 + 100], dtype=np.int64),
                "price": np.asarray([69000.0]),
                "size": np.asarray([1.0]),
                "side": np.asarray([1], dtype=np.int8),
                "trade_id": np.asarray(["v7-1"], dtype=object),
            },
            fetched=[(d1, d1 + DAY_NS)],
            source="okx",
        )
        assert set(market.store.pointer(tr_key)["parts"]) == {"2026-11-01"}

        # Simulate importing a v6 monthly part alongside existing v7 daily part
        _write_legacy_monthly_part(
            market.store,
            tr_key,
            "2026-11",
            {
                "time": np.asarray([d1 + 100, d2 + 200], dtype=np.int64),
                "price": np.asarray([69000.0, 69500.0]),
                "size": np.asarray([1.0, 2.5]),
                "side": np.asarray([1, -1], dtype=np.int8),
                "trade_id": np.asarray(["v7-1", "v6-2"], dtype=object),
            },
            "okx",
        )
        assert any(is_monthly_label(k) for k in market.store.pointer(tr_key)["parts"])

        stats1 = migrate_monthly_to_daily(market.store)
        assert stats1["series_migrated"] == 1
        assert set(market.store.pointer(tr_key)["parts"]) == {"2026-11-01", "2026-11-02"}
        merged = market.store.read(tr_key)
        assert len(merged["time"]) == 2
        assert sorted(merged["trade_id"].tolist()) == ["v6-2", "v7-1"]

        # Running post_import on already-v7 store is strictly idempotent and succeeds cleanly
        ctx = SimpleNamespace(
            platform=SimpleNamespace(
                storage=lambda: asyncio.sleep(0, result={"dataDir": str(market.root), "userDir": str(market.root / "user")}),
                secret_configured=lambda _k: asyncio.sleep(0, result=False),
            )
        )
        report = _run(market_migration.post_import(ctx, PostImportContext(archiveFormatVersion=6, currentFormatVersion=7)))
        assert report.warnings == []
        stats2 = migrate_monthly_to_daily(market.store)
        assert stats2["series_migrated"] == 0
    finally:
        _run(market.close())


def test_clear_workspace_preserves_global_watchlists_and_single_global_stream(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m_global_wl", sources=[])
        try:
            aapl = _stock_inst("US", "AAPL")
            wl = market.watchlists.create("Global Core", [{"id": "s1", "name": "US", "members": [{"instrument": aapl}]}])
            market.screens.save("ws-1", None, None, {
                "name": "S1", "mode": "formula",
                "scope": {"kind": "watchlist", "watchlistId": wl["id"]}, "timeframe": "1d", "formula": "close > 1",
            })

            # Subscribe two consumers with different workspaces to the single global stream
            s1 = market.watchlists.stream("ws-1")
            s2 = market.watchlists.stream(None)
            snap1 = await anext(s1)
            snap2 = await anext(s2)
            assert snap1["type"] == "snapshot" and len(snap1["watchlists"]) == 1
            assert snap2["type"] == "snapshot" and len(snap2["watchlists"]) == 1

            # Create another watchlist -> BOTH global stream subscribers receive the update
            wl2 = market.watchlists.create("Second", [])
            ev1 = await asyncio.wait_for(anext(s1), timeout=1.0)
            ev2 = await asyncio.wait_for(anext(s2), timeout=1.0)
            assert ev1["type"] == "watchlist" and ev1["value"]["id"] == wl2["id"]
            assert ev2["type"] == "watchlist" and ev2["value"]["id"] == wl2["id"]

            await s1.aclose()
            await s2.aclose()

            # clear_workspace("ws-1") removes ws-1's screens ONLY; global watchlists stay intact!
            assert market.watchlists.delete_workspace("ws-1", preview=True) == []
            market.workspace_store.clear_workspace("ws-1")
            assert market.screens.all("ws-1") == []
            assert {w["id"] for w in market.watchlists.all()} == {wl["id"], wl2["id"]}
        finally:
            await market.close()

    _run(scenario())


# ── 2. Recording -> Backfill -> Footprint / CVD / Day-cached POC / ENOSPC ──


def test_recording_to_backfill_to_footprint_cvd_and_enospc_clean_stop(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m_rec", sources=[])
        try:
            btc = _crypto_inst("binance", "BTC/USDT:USDT", "swap")
            market.identity.upsert_contracts("binance", [btc])
            rec = market.identity.record(btc["instrumentId"])
            assert rec is not None

            # Use today's 4h/1d window (anchored to today UTC so today 4h/1d coverage is tested too)
            now = now_ns()
            today_start = (now // DAY_NS) * DAY_NS
            bar_start = today_start
            bar_end = today_start + 4 * 3600 * NS

            # Seed a closed 1h bar before now (or yesterday 4h/1d + today 4h/1d)
            prev_day = today_start - DAY_NS
            bar_1h_open = prev_day + 10 * 3600 * NS
            bar_1h_close = bar_1h_open + 3600 * NS
            bar_key_1h = SeriesKey(rec["instrumentId"], "ohlcv", "last", "continuous", "1h")
            market.store.write(
                bar_key_1h,
                {
                    "time": np.asarray([bar_1h_open], dtype=np.int64),
                    "close_time": np.asarray([bar_1h_close], dtype=np.int64),
                    "open": np.asarray([70000.0]),
                    "high": np.asarray([70100.0]),
                    "low": np.asarray([69950.0]),
                    "close": np.asarray([70080.0]),
                    "volume": np.asarray([500.0]),
                },
                fetched=[(bar_1h_open, bar_1h_close)],
                source="binance",
            )

            # 1. Record 500 trades across the full 1h bar (including 2 same-ms same-px same-size different trade_id!)
            buf: list[tuple[int, float, float, int, str]] = [
                (bar_1h_open + 1000, 70010.0, 2.5, 1, "same-ms-1"),
                (bar_1h_open + 1000, 70010.0, 2.5, 1, "same-ms-2"),
            ]
            for i in range(498):
                ts = bar_1h_open + 2000 + int((i / 498.0) * (3590 * NS))
                px = 70000.0 + (i % 5) * 10.0
                side = 1 if i % 3 != 0 else -1
                buf.append((ts, px, 1.0, side, f"rec-{i}"))

            stats = {"rows": 0, "lastAt": None, "error": None}
            await market.microstructure._flush_trades(
                rec, buf, "binance", "production", stats, fetched=[(bar_1h_open, bar_1h_close)]
            )

            # Also record today's trades spanning today's 4h bar up to now so today 4h/1d is covered
            today_end = min(bar_end, now)
            if today_end > bar_start + 10 * NS:
                today_buf = [
                    (bar_start + int((k / 20.0) * (today_end - bar_start - NS)), 70200.0 + (k % 3) * 10.0, 2.0, 1 if k % 2 == 0 else -1, f"today-{k}")
                    for k in range(20)
                ]
                await market.microstructure._flush_trades(
                    rec, today_buf, "binance", "production", stats, fetched=[(bar_start, today_end)]
                )

            tr_key = market.microstructure.trades_key(rec)
            ptr = market.store.pointer(tr_key)
            assert ptr is not None
            assert all(is_daily_label(lbl) for lbl in ptr["parts"])
            assert len(ptr["spans"]) >= 1

            # Verify both same-ms trades survived
            stored_1h = market.store.read(tr_key, bar_1h_open, bar_1h_close)
            assert len(stored_1h["time"]) == 500
            same_ms_mask = stored_1h["time"] == (bar_1h_open + 1000)
            assert int(np.sum(same_ms_mask)) == 2
            assert sorted(stored_1h["trade_id"][same_ms_mask].tolist()) == ["same-ms-1", "same-ms-2"]

            # 2. Overlapping historical backfill covering [bar_1h_open - 60s, bar_1h_close + 60s)
            # MUST NOT strip recorded trades inside already-'have' [bar_1h_open, bar_1h_close)!
            hist_cols = {
                "time": np.asarray([bar_1h_open - 30 * NS, bar_1h_close + 30 * NS], dtype=np.int64),
                "price": np.asarray([69990.0, 70090.0]),
                "size": np.asarray([3.0, 4.0]),
                "side": np.asarray([-1, 1], dtype=np.int8),
                "trade_id": np.asarray(["hist-before", "hist-after"], dtype=object),
            }
            market.store.write(
                tr_key,
                hist_cols,
                fetched=[(bar_1h_open - 60 * NS, bar_1h_close + 60 * NS)],
                source="binance",
            )
            after_backfill = market.store.read(tr_key, bar_1h_open, bar_1h_close)
            assert len(after_backfill["time"]) == 500  # 100% of recorded trades survived!

            # 3. K-line buyVolume/sellVolume backfilled -> CVD/Delta non-empty!
            bar_after = market.store.read(bar_key_1h, bar_1h_open, bar_1h_close)
            assert not np.isnan(bar_after["buyVolume"][0])
            assert not np.isnan(bar_after["sellVolume"][0])
            expected_buy = sum(r[2] for r in buf if r[3] > 0)
            expected_sell = sum(r[2] for r in buf if r[3] < 0)
            assert bar_after["buyVolume"][0] == pytest.approx(expected_buy)
            assert bar_after["sellVolume"][0] == pytest.approx(expected_sell)

            # 4. read_footprint(mode="trades") & read_footprint(mode="auto") return bars (including today 4h)
            fp_trades = await market.microstructure._read_footprint_impl(
                {
                    "symbol": rec["instrumentId"],
                    "timeframe": "1h",
                    "mode": "trades",
                    "start": datetime.fromtimestamp(bar_1h_open / NS, UTC).isoformat().replace("+00:00", "Z"),
                    "end": datetime.fromtimestamp((bar_1h_close - NS) / NS, UTC).isoformat().replace("+00:00", "Z"),
                    "priceStep": 10.0,
                },
                autofill_max_span_ns=0, max_units=0,
            )
            assert len(fp_trades["bars"]) == 1
            assert fp_trades["bars"][0]["buyVolume"] == pytest.approx(expected_buy)

            if today_end > bar_start + 10 * NS:
                fp_today_4h = await market.microstructure._read_footprint_impl(
                    {
                        "symbol": rec["instrumentId"],
                        "timeframe": "4h",
                        "mode": "trades",
                        "start": datetime.fromtimestamp(bar_start / NS, UTC).isoformat().replace("+00:00", "Z"),
                        "end": datetime.fromtimestamp(today_end / NS, UTC).isoformat().replace("+00:00", "Z"),
                        "priceStep": 10.0,
                    },
                    autofill_max_span_ns=0, max_units=0,
                )
                assert len(fp_today_4h["bars"]) == 1

            # 5. Plain render() computes POC via day cache and NEVER calls full-range read_trades!
            def _forbid_full_read(*_args, **_kwargs):
                raise AssertionError("render() must NOT call full-range read_trades!")

            orig_read_trades = market.microstructure.read_trades
            market.microstructure.read_trades = _forbid_full_read
            try:
                series = ohlcv_series(MarketInstrument.from_wire(rec), "1h")
                plan = market.data.plan(rec, series, bar_1h_open, local_only=True)
                rendered = market.data.render(plan, bar_after)
                assert "poc" in rendered and np.isfinite(rendered["poc"][0])
                assert "delta" in rendered and rendered["delta"][0] == pytest.approx(expected_buy - expected_sell)
            finally:
                market.microstructure.read_trades = orig_read_trades

            # 6. Order-book recording throttling (100 frames across 10 minutes -> ~10 disk writes, not 100) + ENOSPC clean stop
            write_count = [0]
            orig_write_part = SeriesStore._write_part

            def _counting_write(path, columns, *, compression_level=6):
                write_count[0] += 1
                return orig_write_part(path, columns, compression_level=compression_level)

            class FakeBookAndDiskFullSource(Source):
                id = "binance"
                descriptor = {
                    "name": "Binance", "sourceIds": ["binance"], "kinds": ["trades", "order_book"],
                    "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["live"],
                }

                async def describe(self, source_id):
                    return coverage([
                        row({"venues": ["binance"]}, "order_book", live="realtime"),
                        row({"venues": ["binance"]}, "trades", live="realtime"),
                    ], concurrency=1, rpm=None)

                async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
                    yield {"type": "subscribed"}
                    if kind == "order_book":
                        for m_idx in range(10):
                            for frame in range(10):
                                yield {
                                    "type": "book",
                                    "time": prev_day + m_idx * 60 * NS + frame * NS,
                                    "bids": [[70000.0, 1.0 + frame]],
                                    "asks": [[70010.0, 2.0]],
                                }
                    else:
                        for i in range(5):
                            yield {"type": "trade", "time": prev_day + i * NS, "price": 70000.0, "size": 1.0, "side": "buy", "id": f"e-{i}"}

            market.registry.add(FakeBookAndDiskFullSource(market))
            await market.registry.refresh("binance")
            SeriesStore._write_part = staticmethod(_counting_write)
            try:
                rec_info = await market.microstructure.start_recording(rec, "order_book", price_step=10.0)
                await market.microstructure._tasks[rec_info["id"]]
                # 100 WS frames across 10 minutes -> throttled to ~10 flushes (not 100!)
                assert write_count[0] <= 12
                ob_rows = market.microstructure.read_order_book(rec, prev_day, prev_day + 15 * 60 * NS)
                assert len(ob_rows) == 10
                listed = market.microstructure.list_recordings()
                assert listed[0]["bytes"] > 0 and listed[0]["rows"] == 10
            finally:
                SeriesStore._write_part = staticmethod(orig_write_part)

            # ENOSPC clean stop: must NOT invoke a second flush_trades in except block!
            flush_attempts = [0]
            orig_write_trades = market.microstructure.write_trades

            def _enospc_write(*_args, **_kwargs):
                flush_attempts[0] += 1
                raise MarketError("disk_full", "The disk is full; Market stopped writing")

            market.microstructure.write_trades = _enospc_write
            try:
                tr_rec = await market.microstructure.start_recording(rec, "trades")
                await market.microstructure._tasks[tr_rec["id"]]
                assert flush_attempts[0] == 1  # NO second flush after disk_full!
                assert "disk is full" in (market.microstructure._stats[tr_rec["id"]].get("error") or "").lower()
            finally:
                market.microstructure.write_trades = orig_write_trades
        finally:
            await market.close()

    _run(scenario())


# ── 3. bars.merge column preservation & month archive missing-day verification ──


def test_bars_column_merge_and_month_archive_missing_day_not_marked_have(tmp_path: Path):
    t1 = ns_of_date("2026-11-01")
    t2 = ns_of_date("2026-11-02")
    t3 = ns_of_date("2026-11-03")
    old_cols = {
        "time": np.asarray([t1, t2], dtype=np.int64),
        "close_time": np.asarray([t1 + DAY_NS, t2 + DAY_NS], dtype=np.int64),
        "open": np.asarray([100.0, 102.0]),
        "high": np.asarray([105.0, 106.0]),
        "low": np.asarray([99.0, 101.0]),
        "close": np.asarray([104.0, 105.0]),
        "volume": np.asarray([10.0, 20.0]),
        "turnover": np.asarray([1020.0, 2080.0]),
        "buyVolume": np.asarray([6.0, 12.0]),
        "sellVolume": np.asarray([4.0, 8.0]),
        "spread": np.asarray([0.1, 0.2]),
    }
    # Incoming REST/WS overlaps t2 WITHOUT optional columns and adds t3
    new_cols = {
        "time": np.asarray([t2, t3], dtype=np.int64),
        "close_time": np.asarray([t2 + DAY_NS, t3 + DAY_NS], dtype=np.int64),
        "open": np.asarray([102.0, 105.0]),
        "high": np.asarray([107.0, 108.0]),
        "low": np.asarray([101.0, 104.0]),
        "close": np.asarray([106.0, 107.0]),
        "volume": np.asarray([21.0, 15.0]),
    }
    merged = bars.merge(old_cols, new_cols)
    assert merged["time"].tolist() == [t1, t2, t3]
    assert merged["close"][1] == pytest.approx(106.0)
    assert merged["turnover"][1] == pytest.approx(2080.0)
    assert merged["buyVolume"][1] == pytest.approx(12.0)
    assert merged["sellVolume"][1] == pytest.approx(8.0)
    assert merged["spread"][1] == pytest.approx(0.2)
    assert np.isnan(merged["buyVolume"][2])

    # Month archive missing day where day backfill fails MUST NOT mark missing day 'have'
    async def scenario():
        class PartialMonthSource(Source):
            id = "archtest"
            descriptor = {
                "name": "ArchTest", "sourceIds": ["archtest"], "kinds": ["bars"],
                "assetClasses": ["crypto"], "credentials": "none", "paid": False, "supports": ["history"],
            }

            async def describe(self, source_id):
                return coverage([
                    row(
                        {"venues": ["archtest"]},
                        "bars",
                        [(
                            "1d",
                            "P5D",
                            100,
                            {
                                "archives": [
                                    archive("month", "2026-01-01", "P2D", day_zone="+00:00", bases=("last",)),
                                    archive("day", "2026-01-01", "P1D", day_zone="+00:00", bases=("last",)),
                                ]
                            },
                        )],
                    )
                ], concurrency=1, rpm=None)

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, arch=None):
                if arch is not None and arch[0] == "month":
                    # Month file is missing 2026-01-02 (only has Jan 1 & Jan 3..31)
                    days = [ns_of_date(f"2026-01-{d:02d}") for d in range(1, 32) if d != 2]
                    t_arr = np.asarray(days, dtype=np.int64)
                    return History({
                        "time": t_arr, "close_time": t_arr + DAY_NS,
                        "open": np.full(len(t_arr), 100.0), "high": np.full(len(t_arr), 101.0),
                        "low": np.full(len(t_arr), 99.0), "close": np.full(len(t_arr), 100.5),
                        "volume": np.full(len(t_arr), 10.0),
                    })
                # Day backfill fails with transient network error!
                raise MarketError("source_unavailable", "day file down", source_id=source_id)

        market = Market(None, tmp_path / "m_arch", sources=[])
        market.registry.add(PartialMonthSource(market))
        await market.registry.refresh("archtest")
        try:
            inst = _crypto_inst("archtest", "BTC/USDT", "spot")
            market.identity.upsert_contracts("archtest", [inst])
            rec = market.identity.record(inst["instrumentId"])
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
            s_jan = ns_of_date("2026-01-01")
            e_jan = ns_of_date("2026-02-01")
            plan = market.data.plan(rec, series, s_jan)
            fill_res = await market.data.fill(plan, s_jan, e_jan, limit=50)
            assert fill_res.state in ("partial", "failed")
            # Missing day Jan 2 MUST still show up in data.missing() — NOT falsely marked 'have'!
            jan2_lo, jan2_hi = ns_of_date("2026-01-02"), ns_of_date("2026-01-03")
            missing_jan2 = market.data.missing(plan, jan2_lo, jan2_hi)
            assert missing_jan2 == [(jan2_lo, jan2_hi)]
            # Present day Jan 1 IS marked 'have'
            assert market.data.missing(plan, s_jan, jan2_lo) == []
        finally:
            await market.close()

    _run(scenario())


# ── 4. Routing iron laws, Databento 402 fallback, IB/Futu, Gate 'until' ──


def test_routing_iron_laws_databento_fallback_ib_futu_and_gate_until(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m_route")
        await market.start(load_catalogs=False)
        try:
            # Populate coverages offline
            for sid in ("yfinance", "sharadar", "databento", "tardis", "binance", "ib", "futu"):
                entry = market.registry.entries[sid]
                if sid in ("sharadar", "databento", "tardis"):
                    entry.source.key_configured = True
                entry.coverage = await entry.source.describe(sid)

            us_stock = _stock_inst("US", "AAPL")
            btc_swap = _crypto_inst("binance", "BTC/USDT:USDT", "swap")

            # 1. history=False MUST filter live=='none' -> Tardis & Databento NEVER selected for live/recording!
            live_tr = [sid for sid, _ in market.registry.rank(btc_swap, "trades", history=False)]
            assert "tardis" not in live_tr and "binance" in live_tr
            live_ob = [sid for sid, _ in market.registry.rank(btc_swap, "order_book", history=False)]
            assert "tardis" not in live_ob and "binance" in live_ob
            live_us_tr = [sid for sid, _ in market.registry.rank(us_stock, "trades", history=False)]
            assert "databento" not in live_us_tr

            # 2. history=True filters periods=[] for non-bars -> Tardis selected for historical crypto order_book!
            hist_ob = [sid for sid, _ in market.registry.rank(btc_swap, "order_book", history=True)]
            assert hist_ob and hist_ob[0] == "tardis"

            # 3. Keyed subscription paid source (Sharadar) ranks ahead of free Yahoo on US 1d!
            us_1d = [sid for sid, _ in market.registry.rank(us_stock, "bars", "1d", history=True)]
            assert us_1d[0] == "sharadar"

            # 4. Databento (usage_billed=True) defaults to role='supplement' so Yahoo ('preferred') stays #1;
            #    Databento ranks #1 once promoted to role='preferred' (and steps in on 1s/trades).
            us_1m_free = [sid for sid, _ in market.registry.rank(us_stock, "bars", "1m", history=True)]
            assert us_1m_free[0] == "yfinance"
            try:
                us_1m_supp = [sid for sid, _ in market.registry.rank(us_stock, "bars", "1m", history=True)]
                assert us_1m_supp[0] == "yfinance"
                us_1s_supp = [sid for sid, _ in market.registry.rank(us_stock, "bars", "1s", history=True)]
                assert us_1s_supp[0] == "databento"
                market.registry.set_role("databento", "preferred")
                us_1m_pref = [sid for sid, _ in market.registry.rank(us_stock, "bars", "1m", history=True)]
                assert us_1m_pref[0] == "databento"
            finally:
                market.registry.set_role("databento", "supplement")

            # 5. Even if a source raises 402 during Data.page (free billing), fallback to Yahoo succeeds!
            aapl_id = market.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "calendarId": "XNYS"}], source="test")[0]
            aapl_rec = market.identity.record(aapl_id)
            day = ns_of_date("2026-11-02")

            async def fake_yahoo_hist(source_id, target, kind, tf, basis, start, end, arch=None):
                return History({
                    "time": np.asarray([day], dtype=np.int64),
                    "close_time": np.asarray([day + DAY_NS], dtype=np.int64),
                    "open": np.asarray([200.0]), "high": np.asarray([205.0]),
                    "low": np.asarray([199.0]), "close": np.asarray([204.0]), "volume": np.asarray([1000.0]),
                })

            market.registry.entry("yfinance").source.history = fake_yahoo_hist
            market.registry.set_enabled("sharadar", False)
            # Force plan to start at databento to exercise the 402 -> Yahoo fallback in Data.page
            from dataclasses import replace as dc_replace

            orig_plan = market.data.planner.plan

            def _force_db_plan(inst, series, start, **kw):
                p = orig_plan(inst, series, start, **kw)
                return dc_replace(
                    p,
                    source_id="databento",
                    period=market.registry.periods("databento", inst, "bars")[0],
                )

            market.data.planner.plan = _force_db_plan
            try:
                page = await market.data.page(
                    aapl_rec, ohlcv_series(MarketInstrument.from_wire(aapl_rec), "1d"),
                    start=day, end=day + DAY_NS, fill="await",
                )
                assert page["source"]["sourceId"] == "yfinance"
                assert len(page["columns"]["close"]) == 1
            finally:
                market.data.planner.plan = orig_plan

            # 6. IB & Futu: unconfigured (no port) stays out of routing; once port is configured, unblocked!
            market.registry.set_enabled("yfinance", False)
            market.registry.set_enabled("databento", False)
            us_gw_unconfigured = [sid for sid, _ in market.registry.rank(us_stock, "bars", "1m", history=True)]
            assert "ib" not in us_gw_unconfigured and "futu" not in us_gw_unconfigured
            market.registry.entry("ib").source.settings["port"] = 4001
            market.registry.entry("futu").source.settings["port"] = 11111
            us_gw = [sid for sid, _ in market.registry.rank(us_stock, "bars", "1m", history=True)]
            assert "ib" in us_gw and "futu" in us_gw

            # 7. Gate archive 'until' respected by period_start() -> recent 15m/30m won't fall into 5m 34d trap!
            now = int(datetime(2026, 12, 18, tzinfo=UTC).timestamp()) * NS
            gate_5m = {
                "timeframe": "5m", "depth": "P34D", "requestRows": 1000,
                "archives": [archive("month", "2018-01-01", "P5D", day_zone="+00:00", until="2024-04-01", bases=("last",))],
            }
            gate_15m = {"timeframe": "15m", "depth": "P104D", "requestRows": 1000}
            ps_5m = routing.period_start(gate_5m, "last", now)
            ps_15m = routing.period_start(gate_15m, "last", now)
            assert ps_15m < ps_5m  # 15m continuous depth (104d) is DEEPER than 5m continuous depth (34d)!
            assert routing.period_reaches(gate_5m, "last", ns_of_date("2022-06-01"), now) is True
            assert routing.period_reaches(gate_5m, "last", ns_of_date("2025-06-01"), now) is False
        finally:
            await market.close()

    _run(scenario())


# ── 5. Capabilities single source of truth & Scheme A mixed selection ──


def test_capabilities_single_source_of_truth_and_mixed_scheme_a(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m_caps")
        await market.start(load_catalogs=False)
        try:
            for sid in ("yfinance", "baostock", "sina", "tencent", "eastmoney", "fugle", "binance", "okx", "kraken", "tardis", "mt5", "sharadar"):
                entry = market.registry.entries.get(sid)
                if entry is None:
                    continue
                if sid == "fugle":
                    entry.source.key_configured = True
                entry.coverage = await entry.source.describe(sid)

            # 1. Pure US stock without Sharadar -> supportsDelisted=False, NO funding/OI/mark!
            us_eq = _stock_inst("US", "AAPL")
            us_caps = capabilities.capabilities_for_instrument(market, us_eq)
            us_ids = {k["id"] for k in us_caps["downloadKinds"]}
            assert "bars:1d" in us_ids and "bars:1h" in us_ids and "bars:15m" in us_ids and "bars:5m" in us_ids and "bars:1m" in us_ids
            assert "actions" in us_ids
            assert "funding_rate" not in us_ids and "open_interest" not in us_ids
            assert us_caps["priceBases"] == ["last"]
            assert us_caps["supportsDelisted"] is False

            # With Sharadar keyed -> US supportsDelisted=True!
            market.registry.entry("sharadar").source.key_configured = True
            assert capabilities.capabilities_for_instrument(market, us_eq)["supportsDelisted"] is True
            market.registry.entry("sharadar").source.key_configured = False

            # 2. TW stock supported cleanly (no crypto fallback!)
            tw_eq = _stock_inst("TW", "2330.TW")
            tw_caps = capabilities.capabilities_for_instrument(market, tw_eq)
            tw_ids = {k["id"] for k in tw_caps["downloadKinds"]}
            assert "bars:1d" in tw_ids and "bars:1m" in tw_ids
            assert "funding_rate" not in tw_ids and "open_interest" not in tw_ids
            assert tw_caps["supportsDelisted"] is False

            # 3. US Index & ETF filter out equity-only fundamentals
            us_idx = _stock_inst("US", "^GSPC", asset_class="index")
            idx_ids = {k["id"] for k in capabilities.capabilities_for_instrument(market, us_idx)["downloadKinds"]}
            assert "bars:1d" in idx_ids and "financials" not in idx_ids and "actions" not in idx_ids and "shares" not in idx_ids

            us_etf = _stock_inst("US", "SPY", asset_class="fund")
            etf_ids = {k["id"] for k in capabilities.capabilities_for_instrument(market, us_etf)["downloadKinds"]}
            assert "actions" in etf_ids and "financials" not in etf_ids and "shares" not in etf_ids

            # 4. Crypto Spot vs Swap: Spot has NO funding/OI; Swap has funding/OI/mark & Binance supportsDelisted=True!
            bn_spot = _crypto_inst("binance", "BTC/USDT", "spot")
            bn_swap = _crypto_inst("binance", "BTC/USDT:USDT", "swap")
            spot_caps = capabilities.capabilities_for_instrument(market, bn_spot)
            swap_caps = capabilities.capabilities_for_instrument(market, bn_swap)
            assert "funding_rate" not in {k["id"] for k in spot_caps["downloadKinds"]}
            assert "open_interest" not in {k["id"] for k in spot_caps["downloadKinds"]}
            assert "funding_rate" in {k["id"] for k in swap_caps["downloadKinds"]}
            assert "open_interest" in {k["id"] for k in swap_caps["downloadKinds"]}
            assert "mark" in swap_caps["priceBases"]
            assert swap_caps["supportsDelisted"] is True

            # 5. MT5 FX CFD (chartMode=0) has NO trades; MT5 exchange symbol (chartMode=1) DOES!
            mt5_src = market.registry.entry("mt5").source
            mt5_src._state["server"] = "DemoSrv"
            mt5_src._specs["DemoSrv"] = {
                "server": "DemoSrv",
                "symbols": {
                    "EURUSD": {"name": "EURUSD", "chartMode": 0},
                    "WINZ26": {"name": "WINZ26", "chartMode": 1},
                },
            }
            market.registry.entry("mt5").coverage = await mt5_src.describe("mt5")
            mt5_cfd = _stock_inst("mt5:DemoSrv", "EURUSD", asset_class="fx", cal="FX_24_5")
            mt5_cfd["marketType"] = "cfd"
            mt5_exch = _stock_inst("mt5:DemoSrv", "WINZ26", asset_class="future", cal="FX_24_5")
            mt5_exch["marketType"] = "future"

            cfd_caps = capabilities.capabilities_for_instrument(market, mt5_cfd)
            exch_caps = capabilities.capabilities_for_instrument(market, mt5_exch)
            assert "trades" not in {k["id"] for k in cfd_caps["downloadKinds"]}
            assert "trades" not in {r["id"] for r in cfd_caps["recordKinds"]}
            assert "trades" in {k["id"] for k in exch_caps["downloadKinds"]}
            assert "trades" in {r["id"] for r in exch_caps["recordKinds"]}

            # 6. Fine-period coverage annotation (coveredBy): Yahoo 1m (30d) covers 1h ONLY when start is within 30d!
            now = now_ns()
            us_short = capabilities.capabilities_for_instrument(market, us_eq, now=now, start_ns=now - 7 * DAY_NS)
            us_long = capabilities.capabilities_for_instrument(market, us_eq, now=now, start_ns=now - 365 * DAY_NS)
            bar_1h_short = next(k for k in us_short["downloadKinds"] if k["id"] == "bars:1h")
            bar_1h_long = next(k for k in us_long["downloadKinds"] if k["id"] == "bars:1h")
            assert bar_1h_short["coveredBy"] == "1m"
            assert bar_1h_long["coveredBy"] is None

            # 7. Scheme A mixed watchlist: 5 US stocks + 3 Binance perpetuals
            us_list = [_stock_inst("US", sym) for sym in ("AAPL", "MSFT", "NVDA", "AMZN", "META")]
            perp_list = [_crypto_inst("binance", f"{c}/USDT:USDT", "swap") for c in ("BTC", "ETH", "SOL")]
            mixed = [*us_list, *perp_list]
            mixed_caps = capabilities.capabilities_for_instruments(market, mixed, now=now)
            assert mixed_caps["mixed"] is True and mixed_caps["totalCount"] == 8
            by_id = {k["id"]: k for k in mixed_caps["downloadKinds"]}
            assert by_id["funding_rate"]["applicableCount"] == 3
            assert by_id["open_interest"]["applicableCount"] == 3
            assert by_id["actions"]["applicableCount"] == 5
            assert by_id["bars:1d"]["applicableCount"] == 8
            assert mixed_caps["priceBasisCounts"]["mark"] == 3
            assert mixed_caps["priceBasisCounts"]["last"] == 8

            # split_fetch_batches eliminates crosstalk completely!
            batches = capabilities.split_fetch_batches(
                market,
                mixed,
                [
                    {"kind": "bars", "timeframe": "1d", "priceBasis": "last"},
                    {"kind": "bars", "timeframe": "1d", "priceBasis": "mark"},
                    {"kind": "funding_rate"},
                    {"kind": "actions"},
                ],
                now=now,
            )
            for batch in batches:
                batch_kinds = {(k["kind"], k.get("priceBasis", "last")) for k in batch["kinds"]}
                for inst in batch["instruments"]:
                    if inst["venueId"] == "US":
                        assert ("funding_rate", "last") not in batch_kinds
                        assert ("bars", "mark") not in batch_kinds
                    else:
                        assert ("actions", "last") not in batch_kinds
        finally:
            await market.close()

    _run(scenario())


# ── 6. Footprint bucketing, epsilon, low-price step, imbalance, cache safety, unit.none, DeleteData, jobs day ──


def test_footprint_bucketing_imbalance_cache_backfill_none_and_delete_dataset(tmp_path: Path):
    # 1. Unified floor bucketing [price, price + step] (no half-step offset) & float epsilon
    assert bin_price(100.0, 10.0) == 100.0
    assert bin_price(105.0, 10.0) == 100.0
    assert bin_price(109.99, 10.0) == 100.0
    assert bin_price(110.0, 10.0) == 110.0
    assert bin_price(0.3, 0.1) == pytest.approx(0.3)

    ob_eps = bin_order_book([[0.3, 5.0]], [[0.3, 4.0]], price_step=0.1)
    assert ob_eps["bids"][0][0] == pytest.approx(0.3)
    assert ob_eps["asks"][0][0] == pytest.approx(0.3)

    # 2. Low-price coin (< $0.001, e.g. PEPE 0.000012) adaptive step preserves resolution
    pepe_prices = np.asarray([0.0000120, 0.0000121, 0.0000125, 0.0000129], dtype=np.float64)
    pepe_step = _auto_price_step(pepe_prices)
    assert pepe_step <= 1e-6
    pepe_ob = bin_order_book(
        [[0.0000120, 1e6], [0.0000121, 2e6], [0.0000122, 3e6]],
        [[0.0000123, 1e6], [0.0000124, 2e6]],
        price_step=pepe_step,
    )
    assert len(pepe_ob["bids"]) == 3 and len(pepe_ob["asks"]) == 2

    # 3. Diagonal imbalance: rejects dust volume AND detects gap-sweep buy across empty tick
    t0 = ns_of_date("2026-11-01")
    trades_imb = {
        "time": np.asarray([t0 + i * NS for i in range(4)], dtype=np.int64),
        # Level 100: sell 100; Level 110: EMPTY (gap sweep!); Level 120: buy 50 (real sweep!); Level 130: buy 0.0001 (dust!)
        "price": np.asarray([100.0, 120.0, 130.0, 100.0]),
        "size": np.asarray([100.0, 50.0, 0.0001, 20.0]),
        "side": np.asarray([-1, 1, 1, -1], dtype=np.int8),
    }
    fp_bars = build_footprint_bars(
        np.asarray([t0], dtype=np.int64),
        np.asarray([t0 + 60 * NS], dtype=np.int64),
        trades_imb,
        price_step=10.0,
        imbalance_ratio=3.0,
        min_run=1,
    )
    lvl_by_px = {lvl["price"]: lvl for lvl in fp_bars[0]["levels"]}
    assert lvl_by_px[120.0]["buyImbalance"] is True   # gap-sweep across empty 110 detected!
    assert lvl_by_px[130.0]["buyImbalance"] is False  # dust 0.0001 suppressed by min volume threshold!

    # 4. FootprintSessionParams accepts mode="trades"
    fp_params = FootprintSessionParams(instrument=_crypto_inst("binance", "BTC/USDT:USDT", "swap"), timeframe="5m", mode="trades")
    assert fp_params.mode == "trades"

    # 5. Async checks: read_footprint closes[-1] cache safety, backfill unit.none skip, DeleteData market/venue, jobs day unit
    async def scenario():
        market = Market(None, tmp_path / "m_misc", sources=[])
        try:
            btc = _crypto_inst("binance", "BTC/USDT:USDT", "swap")
            market.identity.upsert_contracts("binance", [btc])
            rec = market.identity.record(btc["instrumentId"])
            us_id = market.identity.upsert_listings("US", [{"code": "AAPL", "assetClass": "equity", "calendarId": "XNYS"}], source="test")[0]

            # Write trades in both first half and second half of a closed 1h bar
            b_open = ns_of_date("2026-10-10")
            b_mid = b_open + 1800 * NS
            b_close = b_open + 3600 * NS
            market.microstructure.write_trades(
                rec,
                {
                    "time": np.asarray([b_open + 60 * NS, b_mid + 60 * NS], dtype=np.int64),
                    "price": np.asarray([70000.0, 70010.0]),
                    "size": np.asarray([2.0, 8.0]),
                    "side": np.asarray([1, 1], dtype=np.int8),
                },
                source="binance",
                fetched=[(b_open, b_close)],
            )
            # Request end=b_mid (inside the closed bar): MUST read through closes[-1]=b_close so cache gets total=10.0!
            fp_partial_end = await market.microstructure._read_footprint_impl(
                {
                    "symbol": rec["instrumentId"],
                    "timeframe": "1h",
                    "mode": "trades",
                    "start": datetime.fromtimestamp(b_open / NS, UTC).isoformat().replace("+00:00", "Z"),
                    "end": datetime.fromtimestamp(b_mid / NS, UTC).isoformat().replace("+00:00", "Z"),
                    "priceStep": 10.0,
                },
                autofill_max_span_ns=0, max_units=0,
            )
            assert fp_partial_end["bars"][0]["volume"] == pytest.approx(10.0)

            # backfill._run_backfill_unit skips Unit(..., none=True) without calling history!
            called = [0]

            async def _forbid_call(*_a, **_kw):
                called[0] += 1
                raise AssertionError("Should not call history on unit.none=True")

            ctx_bf = SimpleNamespace(
                ms=SimpleNamespace(_call_history_dedup=_forbid_call),
                incomplete_out=[],
            )
            assert await ms_backfill._run_backfill_unit(ctx_bf, Unit(b_open, b_close, none=True)) is False
            assert called[0] == 0

            # DeleteData contract validation & market/venue + kinds single-dataset deletion
            validated = inputs.WriteData.model_validate({
                "operation": {"op": "delete", "venue": "binance", "kinds": [{"kind": "trades"}]}
            })
            assert validated.operation.venue == "binance"

            # Write US 1d bars + Binance 1d bars alongside Binance trades; delete ONLY Binance trades!
            us_bar_key = SeriesKey(us_id, "ohlcv", "last", "regular", "1d")
            bn_bar_key = SeriesKey(rec["instrumentId"], "ohlcv", "last", "continuous", "1d")
            sample_bar = {
                "time": np.asarray([b_open], dtype=np.int64),
                "close_time": np.asarray([b_open + DAY_NS], dtype=np.int64),
                "open": np.asarray([100.0]), "high": np.asarray([101.0]),
                "low": np.asarray([99.0]), "close": np.asarray([100.5]), "volume": np.asarray([10.0]),
            }
            market.store.write(us_bar_key, sample_bar, fetched=[(b_open, b_open + DAY_NS)], source="yfinance")
            market.store.write(bn_bar_key, sample_bar, fetched=[(b_open, b_open + DAY_NS)], source="binance")

            del_res = await market.write_data.delete({
                "op": "delete",
                "venue": "binance",
                "kinds": [{"kind": "trades"}],
            })
            assert del_res["deletedBytes"] > 0
            assert market.store.pointer(market.microstructure.trades_key(rec)) is None
            assert market.store.pointer(bn_bar_key) is not None  # Binance bars untouched!
            assert market.store.pointer(us_bar_key) is not None  # US bars untouched!

            # partition_unit returns "day" for trades/order_book & partition_bounds handles both YYYY-MM-DD and YYYY-MM
            assert partition_unit(None, "trades") == "day"
            assert partition_unit("1m", "order_book") == "day"
            lo_d, hi_d = partition_bounds("day", "2026-11-01")
            assert hi_d - lo_d == DAY_NS
            lo_m, hi_m = partition_bounds("day", "2026-11")
            assert hi_m - lo_m == 30 * DAY_NS
        finally:
            await market.close()

    _run(scenario())


def test_daily_store_multi_month_overlap_enospc_and_store_answer_exclusions(tmp_path: Path):
    import errno

    from modules.market.backend.microstructure_parts.orderbook import (
        _RecordingState,
        _safe_flush_on_exit,
    )

    async def scenario():
        market = Market(None, tmp_path / "m_rev", sources=[])
        try:
            btc = _crypto_inst("binance", "BTC/USDT:USDT", "swap")
            market.identity.upsert_contracts("binance", [btc])
            tr_key = SeriesKey(btc["instrumentId"], "trades", "last", "continuous", None)

            # Write two monthly parts ("2026-10" and "2026-11") that both contain rows on 2026-11-01 UTC.
            d1 = ns_of_date("2026-11-01")
            _write_legacy_monthly_part(
                market.store,
                tr_key,
                "2026-10",
                {
                    "time": np.asarray([ns_of_date("2026-10-31") + 100, d1 + 100], dtype=np.int64),
                    "price": np.asarray([68000.0, 69000.0]),
                    "size": np.asarray([1.0, 1.0]),
                    "side": np.asarray([1, 1], dtype=np.int8),
                    "trade_id": np.asarray(["t-oct", "t-ov1"], dtype=object),
                },
                "binance",
            )
            _write_legacy_monthly_part(
                market.store,
                tr_key,
                "2026-11",
                {
                    "time": np.asarray([d1 + 200], dtype=np.int64),
                    "price": np.asarray([69100.0]),
                    "size": np.asarray([2.0]),
                    "side": np.asarray([-1], dtype=np.int8),
                    "trade_id": np.asarray(["t-ov2"], dtype=object),
                },
                "binance",
            )
            mig = migrate_monthly_to_daily(market.store)
            assert mig["series_migrated"] == 1
            ptr = market.store.pointer(tr_key)
            assert ptr is not None
            assert (market.store.directory(tr_key) / ptr["parts"]["2026-11-01"]).is_file()
            read_tr = market.store.read(tr_key)
            assert sorted(read_tr["trade_id"].tolist()) == ["t-oct", "t-ov1", "t-ov2"]

            # Raw OSError(ENOSPC) inside _safe_flush_on_exit returns False cleanly without raising.
            state = _RecordingState(fixed_step=0.1, last_flush=0.0, trade_buf=[(d1 + 10, 100.0, 1.0, 1, "x")])
            stats: dict = {"rows": 0, "error": None}
            fake_ms = SimpleNamespace(
                trades_key=lambda *_a, **_kw: tr_key,
                market=SimpleNamespace(data=SimpleNamespace(lock=market.data.lock)),
                write_trades=lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")),
            )
            ok = await _safe_flush_on_exit(fake_ms, btc, "trades", state, "binance", "production", stats)
            assert ok is False
            assert state.trade_buf == []
            assert "space" in str(stats["error"]).lower()

            # _store_answer preserves exclude_spans alongside partial_holes.
            us_id = market.identity.upsert_listings(
                "US",
                [{"type": "listing", "market": "US", "code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD"}],
                source="yfinance",
            )[0]
            us_rec = market.identity.record(us_id)
            series = ohlcv_series(MarketInstrument.from_wire(us_rec), "1d")
            t0 = ns_of_date("2025-01-02")
            plan = market.data.plan(us_rec, series, t0, local_only=True)
            t1 = t0 + DAY_NS
            t2 = t0 + 2 * DAY_NS
            t3 = t0 + 3 * DAY_NS
            history = History(
                columns={
                    "time": np.asarray([t0], dtype=np.int64),
                    "close_time": np.asarray([t1], dtype=np.int64),
                    "open": np.asarray([100.0]),
                    "high": np.asarray([101.0]),
                    "low": np.asarray([99.0]),
                    "close": np.asarray([100.5]),
                    "volume": np.asarray([10.0]),
                },
                partial_holes=[(t2, t3)],
            )
            market.data._store_answer(plan, history, t0, t3, 0, exclude_spans=[(t1, t2)])
            s_ptr = market.store.pointer(plan.key)
            assert s_ptr is not None
            have_spans = [sp for sp in s_ptr["spans"] if sp[2] == "have"]
            assert Spans.missing(have_spans, t1, t2) == [(t1, t2)]
            assert Spans.missing(have_spans, t0, t1) == []
        finally:
            await market.close()

    _run(scenario())

