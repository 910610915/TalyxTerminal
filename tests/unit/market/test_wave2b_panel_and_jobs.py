"""Self-contained Wave 2B regression tests for Market Panel, Exports, Jobs, Auto-Update, and Board fixes."""

from __future__ import annotations

import asyncio
import csv
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.data import Fill
from modules.market.backend.sources.base import History
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument, market_data_series


def _run(coro):
    return asyncio.run(coro)


async def _make_offline_market(tmp_path: Path) -> Market:
    market = Market(None, tmp_path / "market")
    await market.start(load_catalogs=False)
    for sid in (
        "baostock",
        "sina",
        "tencent",
        "eastmoney",
        "yfinance",
        "sec",
        "binance",
        "okx",
        "fugle",
        "mt5",
        "tushare",
    ):
        entry = market.registry.entries.get(sid)
        if entry is not None and entry.coverage is None:
            entry.coverage = await entry.source.describe(sid)
    return market


def _seed_equity(market: Market, market_code: str, code: str, name: str, cal: str, ccy: str) -> str:
    t_2015 = str(int(datetime(2015, 1, 5, tzinfo=UTC).timestamp() * NS))
    ids = market.identity.upsert_listings(
        market_code,
        [{
            "type": "listing",
            "market": market_code,
            "code": code,
            "name": name,
            "assetClass": "equity",
            "currency": ccy,
            "calendarId": cal,
            "listedFrom": t_2015,
            "active": True,
        }],
        source="yfinance",
    )
    return ids[0]


def _seed_crypto(market: Market, venue: str, symbol: str, market_type: str, base: str = "BTC") -> str:
    ids = market.identity.upsert_contracts(
        venue,
        [{
            "identityVersion": 1,
            "venueId": venue,
            "symbol": symbol,
            "displaySymbol": symbol.replace("/", "").replace(":USDT", ""),
            "base": base,
            "quote": "USDT",
            "settle": "USDT" if market_type != "spot" else None,
            "marketType": market_type,
            "assetClass": "crypto",
            "contractOrientation": "linear" if market_type != "spot" else "none",
            "calendarId": "24_7",
            "adjustmentEligible": False,
            "nativeId": symbol,
            "active": True,
        }],
    )
    return ids[0]


def _create_global_watchlist(market: Market, name: str, instrument_ids: list[str]) -> dict:
    members = [{"instrument": market.identity.record(iid)} for iid in instrument_ids]
    return market.watchlists.create(name, [{"id": "default", "name": "Default", "members": members}])


def test_cross_asset_capabilities_scheme_a_mixed_split_and_mt5_tw_rules(tmp_path: Path):
    """Cross-asset capabilities obey single source of truth, Scheme A mixed selection splits with zero crosstalk,
    TW has no derivatives/recording, MT5 distinguishes chartMode==0 vs chartMode==1, and supportsDelisted is accurate."""

    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            for vid in list(market.registry.entries):
                if vid in ("bitfinex", "bitget", "bybit", "coinbase", "cryptocom", "deribit", "gate", "htx", "hyperliquid", "kraken", "kucoin", "mexc", "okx"):
                    market.registry.set_enabled(vid, False)
            market.registry.set_enabled("yfinance", True)
            market.registry.set_enabled("sec", True)
            market.registry.set_enabled("binance", True)
            market.registry.set_enabled("mt5", True)

            # Configure Fugle with API key so TW capabilities are driven by an active usable source.
            fugle_entry = market.registry.entries["fugle"]
            market.registry.set_enabled("fugle", True)
            fugle_entry.state = "working"
            fugle_entry.source.key_configured = True
            fugle_entry.coverage = await fugle_entry.source.describe("fugle")

            # Configure MT5 mock specs: EURUSD has chartMode=0 (FX CFD, no real trades), SBER has chartMode=1 (real trades).
            mt5_entry = market.registry.entries["mt5"]
            mt5_entry.state = "working"
            mt5_entry.source._state["server"] = "DemoBroker"
            mt5_entry.source._specs["DemoBroker"] = {
                "symbols": {
                    "EURUSD": {"chartMode": 0},
                    "SBER": {"chartMode": 1},
                }
            }
            mt5_entry.coverage = await mt5_entry.source.describe("mt5")

            # Seed US stocks (5), TW stock (1), Binance spot/swap/future, MT5 EURUSD + SBER.
            us_ids = [_seed_equity(market, "US", sym, f"{sym} Corp", "XNYS", "USD") for sym in ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL")]
            tw_id = _seed_equity(market, "TW", "2330.TW", "TSMC", "XTAI", "TWD")
            spot_id = _seed_crypto(market, "binance", "BTC/USDT", "spot", "BTC")
            perp_ids = [
                _seed_crypto(market, "binance", f"{coin}/USDT:USDT", "swap", coin)
                for coin in ("BTC", "ETH", "SOL")
            ]
            fut_id = _seed_crypto(market, "binance", "BTC/USDT:USDT-261225", "future", "BTC")
            mt5_ids = market.identity.upsert_listings(
                "mt5:DemoBroker",
                [
                    {
                        "type": "listing",
                        "market": "mt5:DemoBroker",
                        "code": "EURUSD",
                        "name": "EURUSD",
                        "assetClass": "fx",
                        "currency": "USD",
                        "calendarId": "FX_24_5",
                        "active": True,
                    },
                    {
                        "type": "listing",
                        "market": "mt5:DemoBroker",
                        "code": "SBER",
                        "name": "SBER",
                        "assetClass": "equity",
                        "currency": "RUB",
                        "calendarId": "FX_24_5",
                        "active": True,
                    },
                ],
                source="mt5",
            )
            mt5_fx_id, mt5_real_id = mt5_ids

            # Global mixed watchlist (5 US stocks + 3 Binance perpetuals) — no workspace argument.
            wl = _create_global_watchlist(market, "Mixed Global", [*us_ids, *perp_ids])

            lists = await market.panel.call({"op": "get_lists"})

            # 1. Pure US stocks: no derivatives, no dragon_tiger, priceBases=["last"], supportsDelisted=False (only Yahoo+SEC).
            us_caps = lists["capabilities"]["us"]
            us_dl = {k["id"] for k in us_caps["downloadKinds"]}
            assert "bars:1d" in us_dl
            assert "funding_rate" not in us_dl
            assert "open_interest" not in us_dl
            assert "dragon_tiger" not in us_dl
            assert us_caps["priceBases"] == ["last"]
            assert us_caps["supportsDelisted"] is False

            # 2. Pure TW stocks: present in equityMarkets, no derivatives, no recordKinds.
            assert any(m["id"] == "TW" for m in lists["equityMarkets"])
            tw_caps = lists["capabilities"]["tw"]
            tw_dl = {k["id"] for k in tw_caps["downloadKinds"]}
            assert "bars:1d" in tw_dl
            assert "funding_rate" not in tw_dl
            assert "open_interest" not in tw_dl
            assert tw_caps["recordKinds"] == []

            # 3. Pure Binance spot vs futures vs perpetuals.
            assert any(m["id"] == "crypto:binance:future" for m in lists["cryptoMarkets"])
            spot_caps = lists["capabilities"]["crypto:binance:spot"]
            spot_dl = {k["id"] for k in spot_caps["downloadKinds"]}
            assert "funding_rate" not in spot_dl
            assert "open_interest" not in spot_dl
            assert spot_caps["priceBases"] == ["last"]

            # 4. MT5 broker entry present in markets.
            assert any(m["id"] == "mt5:DemoBroker" for m in lists["markets"])

            # 5. Scheme A mixed watchlist capabilities: exact applicableCount & totalCount.
            mixed_resp = await market.panel.call({"op": "capabilities", "symbols": [*us_ids, *perp_ids]})
            mixed_caps = mixed_resp["capabilities"]
            assert mixed_caps["mixed"] is True
            assert mixed_caps["totalCount"] == 8
            by_id = {item["id"]: item for item in mixed_caps["downloadKinds"]}
            assert by_id["funding_rate"]["applicableCount"] == 3
            assert by_id["funding_rate"]["totalCount"] == 8
            assert by_id["funding_rate"]["scopeLabel"]
            assert by_id["actions"]["applicableCount"] == 5
            assert by_id["actions"]["totalCount"] == 8
            assert by_id["actions"]["scopeLabel"]

            # 6. Scheme A split_fetch: zero crosstalk between US stocks and Binance perpetuals.
            split = await market.panel.call({
                "op": "split_fetch",
                "symbols": [*us_ids, *perp_ids],
                "data": [
                    {"kind": "bars", "timeframe": "1d", "priceBasis": "mark"},
                    {"kind": "funding_rate"},
                    {"kind": "actions"},
                ],
            })
            batches = split["batches"]
            assert len(batches) >= 2
            us_set, perp_set = set(us_ids), set(perp_ids)
            seen_us_actions = False
            seen_perp_funding = False
            for batch in batches:
                b_syms = set(batch["symbols"])
                b_kinds = batch["data"]
                if b_syms <= us_set:
                    assert all(k.get("kind") != "funding_rate" for k in b_kinds)
                    for k in b_kinds:
                        if k.get("kind") == "bars":
                            assert k.get("priceBasis", "last") == "last"
                        if k.get("kind") == "actions":
                            seen_us_actions = True
                elif b_syms <= perp_set:
                    assert all(k.get("kind") != "actions" for k in b_kinds)
                    for k in b_kinds:
                        if k.get("kind") == "funding_rate":
                            seen_perp_funding = True
                        if k.get("kind") == "bars":
                            assert k.get("priceBasis") == "mark"
                else:
                    pytest.fail(f"Mixed batch leaked incompatible symbols: {b_syms}")
            assert seen_us_actions is True
            assert seen_perp_funding is True

            # 7. MT5 per-symbol capabilities & recording guard.
            mt5_fx_caps = (await market.panel.call({"op": "capabilities", "symbols": [mt5_fx_id]}))["capabilities"]
            assert all(r["id"] != "trades" for r in mt5_fx_caps["recordKinds"])
            mt5_real_caps = (await market.panel.call({"op": "capabilities", "symbols": [mt5_real_id]}))["capabilities"]
            assert any(r["id"] == "trades" for r in mt5_real_caps["recordKinds"])

            with pytest.raises(MarketError) as exc_tw:
                await market.panel.call({"op": "start_recording", "symbols": [tw_id], "kinds": ["trades"]})
            assert exc_tw.value.code == "unsupported"

            with pytest.raises(MarketError) as exc_mt5:
                await market.panel.call({"op": "start_recording", "symbols": [mt5_fx_id], "kinds": ["trades"]})
            assert exc_mt5.value.code == "unsupported"

            # Verify watchlist appears in get_lists with precomputed capabilities.
            wl_row = next(w for w in lists["watchlists"] if w["id"] == wl["id"])
            assert wl_row["count"] == 8
            assert wl_row["capabilities"]["mixed"] is True
            assert spot_id and fut_id
        finally:
            await market.close()

    _run(scenario())


def test_exports_orderbook_trades_ms_quotes_daily_partition_and_date_range(tmp_path: Path):
    """Exports handle order_book JSON levels & string trade_id without float64 crash,
    preserve millisecond timestamps in CSV, read partition_unit for quotes, and enforce date range."""

    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            iid = _seed_crypto(market, "binance", "BTC/USDT:USDT", "swap", "BTC")
            base_ns = int(datetime(2025, 3, 10, 12, 0, 0, tzinfo=UTC).timestamp() * NS)
            ms_ns_1 = base_ns + 123_000_000  # .123s
            ms_ns_2 = base_ns + DAY_NS + 456_000_000  # next day .456s

            # 1. Write trades with string trade_id and millisecond timestamps.
            t_key = SeriesKey(iid, "trades", "last", "continuous", None)
            market.store.write(
                t_key,
                {
                    "time": np.array([ms_ns_1, ms_ns_2], dtype="int64"),
                    "price": np.array([90000.5, 91000.25], dtype="float64"),
                    "size": np.array([0.5, 1.2], dtype="float64"),
                    "side": np.array(["buy", "sell"], dtype=object),
                    "trade_id": np.array(["T-1001", "T-1002"], dtype=object),
                },
                source="binance",
            )

            # 2. Write order_book with JSON levels string column.
            ob_key = SeriesKey(iid, "order_book", "last", "continuous", "1m")
            market.store.write(
                ob_key,
                {
                    "time": np.array([base_ns, base_ns + 60 * NS], dtype="int64"),
                    "best_bid": np.array([90000.0, 90010.0], dtype="float64"),
                    "best_ask": np.array([90001.0, 90011.0], dtype="float64"),
                    "levels": np.array(['{"bids":[[90000,1]]}', '{"bids":[[90010,2]]}'], dtype=object),
                },
                source="binance",
            )

            # 3. Write quotes (daily partitioned in store, verifying partition_unit is respected).
            q_key = SeriesKey(iid, "quotes", "last", "continuous", None)
            market.store.write(
                q_key,
                {
                    "time": np.array([ms_ns_1, ms_ns_2], dtype="int64"),
                    "bid": np.array([90000.0, 91000.0], dtype="float64"),
                    "ask": np.array([90001.0, 91001.0], dtype="float64"),
                    "flags": np.array([0, 0], dtype="int64"),
                },
                source="binance",
            )

            rec = market.identity.record(iid)
            model = MarketInstrument.from_wire(rec)
            selections = [
                {"instrument": rec, "series": market_data_series(model, "trades").to_dict()},
                {"instrument": rec, "series": market_data_series(model, "order_book", timeframe="1m").to_dict()},
                {"instrument": rec, "series": market_data_series(model, "quotes").to_dict()},
            ]

            # Export all 3 to CSV (must not crash on string trade_id / JSON levels; must preserve milliseconds).
            out_csv = tmp_path / "export_csv"
            res_csv = await market.exports.export(
                {
                    "selections": selections,
                    "fill": "none",
                    "format": "csv",
                    "destination": {"folder": str(out_csv)},
                },
                workspace_id=None,
            )
            assert sum(f["rows"] for f in res_csv["files"]) == 6
            trades_csv = next(f["path"] for f in res_csv["files"] if "trades" in Path(f["path"]).name)
            with open(trades_csv, encoding="utf-8", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
            assert len(csv_rows) == 2
            assert ".123" in csv_rows[0]["time"]
            assert csv_rows[0]["trade_id"] == "T-1001"

            # Export all 3 to Parquet with date-range filter (only first day).
            out_pq = tmp_path / "export_pq"
            res_pq = await market.exports.export(
                {
                    "selections": selections,
                    "fill": "none",
                    "format": "parquet",
                    "destination": {"folder": str(out_pq)},
                    "start": "2025-03-10",
                    "end": "2025-03-10",
                },
                workspace_id=None,
            )
            assert sum(f["rows"] for f in res_pq["files"]) == 4
            ob_pq = next(f["path"] for f in res_pq["files"] if "order_book" in Path(f["path"]).name)
            tbl = pq.read_table(ob_pq)
            assert tbl.num_rows == 2
            assert "levels" in tbl.column_names

            # Invalid date range (start > end) must be rejected cleanly.
            with pytest.raises(MarketError) as exc_bad:
                await market.exports.export(
                    {
                        "selections": selections[:1],
                        "fill": "none",
                        "format": "csv",
                        "destination": {"folder": str(tmp_path / "export_bad")},
                        "start": "2025-03-12",
                        "end": "2025-03-10",
                    },
                    workspace_id=None,
                )
            assert exc_bad.value.code == "invalid_input"
        finally:
            await market.close()

    _run(scenario())


def test_jobs_100pct_failure_retry_failed_billing_key_and_tushare_bulk(tmp_path: Path, monkeypatch):
    """100% failed jobs end in state='failed' with failure details, retry_failed retries only failed items,
    dedup key includes billing, and Tushare run_bulk clips lifecycle and fills corporate actions."""

    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            aapl = _seed_equity(market, "US", "AAPL", "Apple", "XNYS", "USD")
            msft = _seed_equity(market, "US", "MSFT", "Microsoft", "XNYS", "USD")

            # 1. Dedup key includes billing.
            k_free = market.jobs.key({"symbols": [aapl], "data": [{"kind": "bars", "timeframe": "1d"}]})
            k_paid = market.jobs.key({"symbols": [aapl], "data": [{"kind": "bars", "timeframe": "1d"}], "billing": "paid"})
            assert k_free != k_paid

            # 2. 100% failure -> state="failed", summary exposes failures, retry_failed retries only failed items.
            should_fail = {"flag": True}
            filled_calls: list[str] = []

            async def fake_fill(plan, start, end, **kwargs):
                filled_calls.append(plan.instrument["symbol"])
                if should_fail["flag"]:
                    raise MarketError("source_unavailable", "HTTP 402 payment required", source_id="yfinance", status=402)
                t0 = int(datetime(2025, 1, 2, tzinfo=UTC).timestamp() * NS)
                market.store.write(
                    plan.key,
                    {
                        "time": np.array([t0], dtype="int64"),
                        "close_time": np.array([t0 + DAY_NS], dtype="int64"),
                        "open": np.array([100.0]),
                        "high": np.array([101.0]),
                        "low": np.array([99.0]),
                        "close": np.array([100.5]),
                        "volume": np.array([1000.0]),
                    },
                    source="yfinance",
                )
                return Fill("fetched")

            monkeypatch.setattr(market.data, "fill", fake_fill)

            async def fake_fill_actions_noop(plan, start, end, request_limit, environment):
                return None

            monkeypatch.setattr(market.data, "fill_actions", fake_fill_actions_noop)

            job = await market.jobs.prepare(
                {
                    "targets": [
                        {"instrument": market.identity.record(aapl)},
                        {"instrument": market.identity.record(msft)},
                    ],
                    "kinds": [{"kind": "bars", "timeframe": "1d"}],
                    "start": "2025-01-01",
                    "end": "2025-01-10",
                },
                "k-fail-100",
                workspace_id="ws-jobs",
            )
            market.jobs.jobs[job.record["jobId"]] = job
            await market.jobs.run(job)
            assert job.record["state"] == "failed"
            summary = market.jobs.summary(job.record)
            assert summary["state"] == "failed"
            assert summary["failed"] == 2
            assert len(summary["failures"]) == 2
            assert {f["target"] for f in summary["failures"]} == {"AAPL", "MSFT"}

            # Recover source and call panel:retry_failed.
            should_fail["flag"] = False
            filled_calls.clear()
            retried = await market.panel.call({"op": "retry_failed", "jobId": job.record["jobId"]}, "ws-jobs")
            assert retried["state"] in ("queued", "running", "completed")
            if job.task is not None:
                await job.task
            assert job.record["state"] == "completed"
            assert market.jobs.summary(job.record)["failed"] == 0
            assert set(filled_calls) == {"AAPL", "MSFT"}

            # 3. Tushare run_bulk clips by listedFrom/delistedAt and calls fill_actions.
            for sid in ("baostock", "sina", "tencent", "yfinance"):
                market.registry.set_enabled(sid, False)
            ts_entry = market.registry.entries["tushare"]
            market.registry.set_enabled("tushare", True)
            ts_entry.state = "working"
            ts_entry.source.key_configured = True
            ts_entry.coverage = await ts_entry.source.describe("tushare")

            # 600001.SH listed 2025-01-03 00:00 Beijing (= 2025-01-02 16:00 UTC) through 2025-01-06 00:00 Beijing.
            cn_listed = int(datetime(2025, 1, 2, 16, 0, tzinfo=UTC).timestamp() * NS)
            cn_delisted = int(datetime(2025, 1, 5, 16, 0, tzinfo=UTC).timestamp() * NS)
            cn_ids = market.identity.upsert_listings(
                "CN",
                [
                    {
                        "type": "listing",
                        "market": "CN",
                        "code": "600001.SH",
                        "name": "Clipped CN",
                        "assetClass": "equity",
                        "currency": "CNY",
                        "calendarId": "XSHG",
                        "listedFrom": str(cn_listed),
                        "delistedAt": str(cn_delisted),
                        "active": False,
                    },
                    *[
                        {
                            "type": "listing",
                            "market": "CN",
                            "code": f"{600002 + i:06d}.SH",
                            "name": f"Active CN {i}",
                            "assetClass": "equity",
                            "currency": "CNY",
                            "calendarId": "XSHG",
                            "listedFrom": str(int(datetime(2020, 1, 2, tzinfo=UTC).timestamp() * NS)),
                            "active": True,
                        }
                        for i in range(6)
                    ],
                ],
                source="tushare",
            )
            cn_id = cn_ids[0]

            async def fake_registry_call(source_id, op, *args, **kwargs):
                if op == "bulk":
                    _kind, _tf, _scope, codes, day_start, _day_end = args
                    n = len(codes)
                    return History({
                        "code": np.array(codes, dtype=object),
                        "time": np.full(n, int(day_start), dtype="int64"),
                        "close_time": np.full(n, int(day_start) + DAY_NS, dtype="int64"),
                        "open": np.full(n, 10.0, dtype="float64"),
                        "high": np.full(n, 11.0, dtype="float64"),
                        "low": np.full(n, 9.0, dtype="float64"),
                        "close": np.full(n, 10.5, dtype="float64"),
                        "volume": np.full(n, 500.0, dtype="float64"),
                    })
                return History({})

            monkeypatch.setattr(market.registry, "call", fake_registry_call)
            actions_called: list[str] = []

            async def fake_fill_actions(plan, start, end, request_limit, environment):
                actions_called.append(plan.instrument["instrumentId"])
                return None

            monkeypatch.setattr(market.data, "fill_actions", fake_fill_actions)

            bulk_job = await market.jobs.prepare(
                {
                    "targets": [{"instrument": market.identity.record(cid)} for cid in cn_ids],
                    "kinds": [{"kind": "bars", "timeframe": "1d"}],
                    "start": "2025-01-02",
                    "end": "2025-01-08",
                },
                "k-tushare-bulk",
                workspace_id="ws-jobs",
            )
            leftover = await market.jobs.run_bulk(bulk_job, list(bulk_job.record["items"]))
            assert leftover == []
            stored = market.store.read(SeriesKey(cn_id, "ohlcv", "last", "regular", "1d"), None, None)
            # 2025-01-02 (< listedFrom) and 2025-01-07/08 (> delistedAt) must be clipped out; only 01-03 and 01-06 remain.
            assert len(stored["time"]) == 2
            assert cn_id in actions_called
        finally:
            await market.close()

    _run(scenario())


def test_auto_update_once_all_timeframes_actions_derivatives_and_live_notify(tmp_path: Path, monkeypatch):
    """auto_update_once updates all stored bar timeframes + equity fill_actions + crypto funding/OI,
    skips trades/order_book/imports, and notifies live sessions via notify_history_updated."""

    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            aapl = _seed_equity(market, "US", "AAPL", "Apple", "XNYS", "USD")
            btc = _seed_crypto(market, "binance", "BTC/USDT:USDT", "swap", "BTC")
            old_ts = now_ns() - 5 * DAY_NS

            bar_cols = {
                "time": np.array([old_ts], dtype="int64"),
                "close_time": np.array([old_ts + DAY_NS], dtype="int64"),
                "open": np.array([100.0]),
                "high": np.array([101.0]),
                "low": np.array([99.0]),
                "close": np.array([100.5]),
                "volume": np.array([100.0]),
            }
            market.store.write(SeriesKey(aapl, "ohlcv", "last", "regular", "1d"), bar_cols, source="yfinance")
            market.store.write(SeriesKey(aapl, "ohlcv", "last", "regular", "15m"), bar_cols, source="yfinance")
            market.store.write(SeriesKey(btc, "ohlcv", "last", "continuous", "4h"), bar_cols, source="binance")
            market.store.write(
                SeriesKey(btc, "funding_rate", "last", "continuous", "8h"),
                {"time": np.array([old_ts], dtype="int64"), "rate": np.array([0.0001]), "intervalHours": np.array([8.0])},
                source="binance",
            )
            market.store.write(
                SeriesKey(btc, "open_interest", "last", "continuous", "1h"),
                {"time": np.array([old_ts], dtype="int64"), "value": np.array([5000.0]), "valueQuote": np.array([450_000_000.0])},
                source="binance",
            )
            market.store.write(
                SeriesKey(btc, "trades", "last", "continuous", None),
                {
                    "time": np.array([old_ts], dtype="int64"),
                    "price": np.array([90000.0]),
                    "size": np.array([1.0]),
                    "side": np.array(["buy"], dtype=object),
                    "trade_id": np.array(["1"], dtype=object),
                },
                source="binance",
            )
            market.store.write(
                SeriesKey(btc, "order_book", "last", "continuous", "1m"),
                {
                    "time": np.array([old_ts], dtype="int64"),
                    "best_bid": np.array([90000.0]),
                    "best_ask": np.array([90001.0]),
                    "levels": np.array(["{}"], dtype=object),
                },
                source="binance",
            )

            updated_series: list[tuple[str, str, str | None]] = []
            actions_updated: list[str] = []
            notified_keys: list[SeriesKey] = []

            async def fake_fill(plan, start, end, **kwargs):
                updated_series.append((plan.instrument["instrumentId"], plan.key.capability, plan.key.timeframe))
                return Fill("fetched")

            async def fake_fill_actions(plan, start, end, request_limit, environment):
                actions_updated.append(plan.instrument["instrumentId"])
                return None

            async def fake_notify(keys):
                notified_keys.extend(keys)

            monkeypatch.setattr(market.data, "fill", fake_fill)
            monkeypatch.setattr(market.data, "fill_actions", fake_fill_actions)
            monkeypatch.setattr(market.sessions, "notify_history_updated", fake_notify, raising=False)

            async def always_enabled():
                return True

            monkeypatch.setattr(market, "auto_update_enabled", always_enabled)

            count = await market.auto_update_once()
            assert count == 5
            assert (aapl, "ohlcv", "1d") in updated_series
            assert (aapl, "ohlcv", "15m") in updated_series
            assert (btc, "ohlcv", "4h") in updated_series
            assert (btc, "funding_rate", "8h") in updated_series
            assert (btc, "open_interest", "1h") in updated_series
            assert all(k not in ("trades", "order_book") for _, k, _ in updated_series)
            assert actions_updated == [aapl]
            assert len(notified_keys) == 5
        finally:
            await market.close()

    _run(scenario())


def test_panel_updates_per_source_batching_and_recording_enrichment(tmp_path: Path):
    """panel:updates splits per (venue, source, kind, timeframe) and excludes live-only trades/order_book;
    panel:recordings enriches rows with real bytes, gaps, lastAt, marketOpen, and silent-stall detection."""

    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            aapl = _seed_equity(market, "US", "AAPL", "Apple", "XNYS", "USD")
            btc = _seed_crypto(market, "binance", "BTC/USDT:USDT", "swap", "BTC")
            old_ts = now_ns() - 3 * DAY_NS
            bar_cols = {
                "time": np.array([old_ts], dtype="int64"),
                "close_time": np.array([old_ts + DAY_NS], dtype="int64"),
                "open": np.array([100.0]),
                "high": np.array([101.0]),
                "low": np.array([99.0]),
                "close": np.array([100.5]),
                "volume": np.array([100.0]),
            }
            market.store.write(SeriesKey(aapl, "ohlcv", "last", "regular", "1d"), bar_cols, source="yfinance")
            market.store.write(SeriesKey(btc, "ohlcv", "last", "continuous", "1d"), bar_cols, source="binance")
            # Live-recorded order_book (no historical archive source) must be skipped by panel:updates.
            market.store.write(
                SeriesKey(btc, "order_book", "last", "continuous", "1m"),
                {
                    "time": np.array([old_ts], dtype="int64"),
                    "best_bid": np.array([90000.0]),
                    "best_ask": np.array([90001.0]),
                    "levels": np.array(["{}"], dtype=object),
                },
                source="binance",
            )

            updates = await market.panel.call({"op": "updates"})
            reqs = updates["requests"]
            assert len(reqs) == 2
            assert all(r["data"][0]["kind"] == "bars" for r in reqs)
            assert {tuple(r["symbols"]) for r in reqs} == {(aapl,), (btc,)}

            ten_min_ago = now_ns() - 600 * NS
            market.microstructure.list_recordings = lambda: [{
                "id": "rec-1",
                "instrumentId": btc,
                "symbol": "BTC/USDT:USDT",
                "venue": "binance",
                "kind": "order_book",
                "active": True,
                "rows": 1,
                "createdAt": str(ten_min_ago - 60 * NS),
                "lastAt": str(ten_min_ago),
                "error": None,
            }]
            recs = await market.panel.call({"op": "recordings"})
            row = recs["recordings"][0]
            assert row["bytes"] > 0
            assert row["marketOpen"] is True
            assert row["stalled"] is True
            assert isinstance(row["gaps"], int)
        finally:
            await market.close()

    _run(scenario())


def test_board_us_quarterly_financials_and_english_events_global_watchlists(tmp_path: Path):
    """US quarterly financials strip us-gaap: prefix & ignore dei: cover rows (no 32 dashes);
    English-mode Events filters SEC Form 4/144/424B2 & Chinese CN/HK filings and supports global all/single watchlist."""

    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            aapl = _seed_equity(market, "US", "AAPL", "Apple", "XNYS", "USD")
            msft = _seed_equity(market, "US", "MSFT", "Microsoft", "XNYS", "USD")

            # 1. US financials with us-gaap: prefixes + dei: cover sheet rows.
            p1 = str(int(datetime(2025, 3, 29, tzinfo=UTC).timestamp() * NS))
            p2 = str(int(datetime(2025, 6, 28, tzinfo=UTC).timestamp() * NS))
            market.research.documents["financials"].write(
                aapl,
                {
                    "source": "sec",
                    "fetchedAt": now_ns(),
                    "revision": 1,
                    "rows": [
                        {"metric": "dei:EntityCommonStockSharesOutstanding", "periodEnd": p2, "periodKind": "FQ", "knownAt": p2, "value": 15_000_000_000},
                        {"metric": "us-gaap:Revenues", "periodEnd": p2, "periodKind": "FQ", "knownAt": p2, "value": 95_000_000_000.0},
                        {"metric": "us-gaap:NetIncomeLoss", "periodEnd": p2, "periodKind": "FQ", "knownAt": p2, "value": 24_000_000_000.0},
                        {"metric": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax", "periodEnd": p1, "periodKind": "FQ", "knownAt": p1, "value": 90_000_000_000.0},
                        {"metric": "us-gaap:NetIncomeLoss", "periodEnd": p1, "periodKind": "FQ", "knownAt": p1, "value": 23_000_000_000.0},
                    ],
                },
            )
            fin_rows = market.board._detail._load_local_financials(aapl)
            assert len(fin_rows) == 2
            assert fin_rows[0]["revenue"] == 95_000_000_000.0
            assert fin_rows[0]["netIncome"] == 24_000_000_000.0
            assert fin_rows[1]["revenue"] == 90_000_000_000.0
            assert fin_rows[1]["netIncome"] == 23_000_000_000.0

            # 2. English-mode Events filtering & global watchlist selection (all vs single).
            ts = now_ns()
            market.intel.store.upsert_many([
                {
                    "externalId": "sec-noise-4",
                    "kind": "filing",
                    "provider": "sec_edgar",
                    "title": "AAPL Form 4 Insider Trade",
                    "eventTimeNs": ts,
                    "publishedAtNs": ts,
                    "instrumentId": aapl,
                    "symbol": "AAPL",
                    "country": "US",
                    "meta": {"form": "4"},
                },
                {
                    "externalId": "sec-noise-424b2",
                    "kind": "filing",
                    "provider": "sec_edgar",
                    "title": "MSFT Form 424B2 Structured Note",
                    "eventTimeNs": ts - 10,
                    "publishedAtNs": ts - 10,
                    "instrumentId": msft,
                    "symbol": "MSFT",
                    "country": "US",
                    "meta": {"form": "424B2"},
                },
                {
                    "externalId": "sec-signal-10q-aapl",
                    "kind": "filing",
                    "provider": "sec_edgar",
                    "title": "AAPL Form 10-Q Quarterly Report",
                    "eventTimeNs": ts - 20,
                    "publishedAtNs": ts - 20,
                    "instrumentId": aapl,
                    "symbol": "AAPL",
                    "country": "US",
                    "meta": {"form": "10-Q"},
                },
                {
                    "externalId": "sec-signal-10k-msft",
                    "kind": "filing",
                    "provider": "sec_edgar",
                    "title": "MSFT Form 10-K Annual Report",
                    "eventTimeNs": ts - 30,
                    "publishedAtNs": ts - 30,
                    "instrumentId": msft,
                    "symbol": "MSFT",
                    "country": "US",
                    "meta": {"form": "10-K"},
                },
                {
                    "externalId": "cn-eastmoney-filing",
                    "kind": "filing",
                    "provider": "eastmoney_filings",
                    "title": "贵州茅台：年度报告摘要",
                    "eventTimeNs": ts - 40,
                    "publishedAtNs": ts - 40,
                    "country": "CN",
                    "meta": {},
                },
                {
                    "externalId": "hk-zh-filing",
                    "kind": "filing",
                    "provider": "hkexnews",
                    "title": "騰訊控股：中期業績公告",
                    "eventTimeNs": ts - 50,
                    "publishedAtNs": ts - 50,
                    "country": "HK",
                    "meta": {},
                },
                {
                    "externalId": "hk-en-filing",
                    "kind": "filing",
                    "provider": "hkexnews",
                    "title": "Tencent Holdings: Interim Results Announcement",
                    "eventTimeNs": ts - 60,
                    "publishedAtNs": ts - 60,
                    "country": "HK",
                    "meta": {},
                },
            ])

            wl1 = _create_global_watchlist(market, "Apple Only", [aapl])
            wl2 = _create_global_watchlist(market, "Microsoft Only", [msft])

            svc = market.board._events
            now = now_ns()

            en_all = svc._build_events_payload(
                "en", False, None, None, None, set(),
                now - DAY_NS, now + DAY_NS, now, False, False,
            )
            en_titles = {ev["title"] for ev in en_all["stream"]}
            assert "AAPL Form 4 Insider Trade" not in en_titles
            assert "MSFT Form 424B2 Structured Note" not in en_titles
            assert "贵州茅台：年度报告摘要" not in en_titles
            assert "騰訊控股：中期業績公告" not in en_titles
            assert "AAPL Form 10-Q Quarterly Report" in en_titles
            assert "MSFT Form 10-K Annual Report" in en_titles
            assert "Tencent Holdings: Interim Results Announcement" in en_titles
            assert {w["id"] for w in en_all["watchlists"]} == {wl1["id"], wl2["id"]}

            _, all_ids, all_coins, all_syms = svc._watchlist_scope(True, None)
            wl_all = svc._build_events_payload(
                "en", True, None, all_ids, all_coins, all_syms,
                now - DAY_NS, now + DAY_NS, now, False, False,
            )
            assert {ev["title"] for ev in wl_all["stream"]} == {
                "AAPL Form 10-Q Quarterly Report",
                "MSFT Form 10-K Annual Report",
            }

            _, one_ids, one_coins, one_syms = svc._watchlist_scope(True, wl1["id"])
            wl_one = svc._build_events_payload(
                "en", True, None, one_ids, one_coins, one_syms,
                now - DAY_NS, now + DAY_NS, now, False, False,
            )
            assert {ev["title"] for ev in wl_one["stream"]} == {"AAPL Form 10-Q Quarterly Report"}
        finally:
            await market.close()

    _run(scenario())


def test_review_fixes_capabilities_exports_crypto_scope_and_jobs_summary(tmp_path: Path):
    """Regression coverage for Step 1 review fixes across capabilities, exports, jobs, recordings, and screens."""

    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            # 1. OKX swap bars carry mark/index priceBases on bars:* items and pass split_fetch with mark basis.
            okx_swap = _seed_crypto(market, "okx", "BTC/USDT:USDT", "swap", "BTC")
            us_aapl = _seed_equity(market, "US", "AAPL", "Apple", "XNYS", "USD")
            us_del = market.identity.upsert_listings(
                "US",
                [{
                    "type": "listing",
                    "market": "US",
                    "code": "ENRN",
                    "name": "Delisted Co",
                    "assetClass": "equity",
                    "currency": "USD",
                    "calendarId": "XNYS",
                    "delistedAt": str(now_ns() - 30 * DAY_NS),
                    "active": False,
                }],
                source="yfinance",
            )[0]

            okx_caps = (await market.panel.call({"op": "capabilities", "symbols": [okx_swap]}))["capabilities"]
            bars_1h = next(item for item in okx_caps["downloadKinds"] if item["id"] == "bars:1h")
            assert "mark" in bars_1h["priceBases"]
            assert "index" in bars_1h["priceBases"]
            mark_split = await market.panel.call({
                "op": "split_fetch",
                "symbols": [okx_swap],
                "data": [{"kind": "bars", "timeframe": "1h", "priceBasis": "mark"}],
            })
            assert len(mark_split["batches"]) == 1
            assert mark_split["batches"][0]["data"] == [{"kind": "bars", "timeframe": "1h", "priceBasis": "mark"}]

            # 2. Mixed active + delisted US equities do not share a bucket, and instruments-scoped screen resolves in get_lists.
            saved_sc = market.screens.save(
                "ws-rev",
                None,
                None,
                {
                    "name": "Explicit Instruments",
                    "mode": "formula",
                    "scope": {"kind": "instruments", "instruments": [us_aapl, us_del]},
                    "timeframe": "1d",
                    "formula": "close > 0",
                },
            )
            lists = await market.panel.call({"op": "get_lists"}, "ws-rev")
            sc_row = next(s for s in lists["screens"] if s["id"] == saved_sc["id"])
            assert set(sc_row["symbols"]) == {us_aapl, us_del}

            # 3. Usage-billed Databento + free Binance trades OR-ing in mixed capabilities and split_fetch separation.
            db_entry = market.registry.entries["databento"]
            market.registry.set_enabled("databento", True)
            db_entry.state = "working"
            db_entry.source.key_configured = True
            db_entry.coverage = await db_entry.source.describe("databento")
            market.registry.set_enabled("binance", True)
            bn_spot = _seed_crypto(market, "binance", "ETH/USDT", "spot", "ETH")

            mixed_trades = (await market.panel.call({"op": "capabilities", "symbols": [bn_spot, us_aapl]}))["capabilities"]
            trades_cap = next(k for k in mixed_trades["downloadKinds"] if k["id"] == "trades")
            assert trades_cap["usageBilled"] is True
            assert "Databento" in (trades_cap.get("paidSources") or [])

            split_trades = await market.panel.call({
                "op": "split_fetch",
                "symbols": [bn_spot, us_aapl],
                "data": [{"kind": "bars", "timeframe": "1d"}, {"kind": "trades"}],
            })
            assert len(split_trades["batches"]) >= 2
            for b in split_trades["batches"]:
                if us_aapl in b["symbols"]:
                    assert len(b["data"]) == 1  # free bars:1d and usage-billed trades never share a batch

            # 4. Offline MT5 whole-server capabilities load cached_specs from disk even before _specs is populated in RAM.
            mt5_entry = market.registry.entries["mt5"]
            market.registry.set_enabled("mt5", True)
            mt5_entry.state = "working"
            mt5_entry.source._state["server"] = "OfflineSrv"
            mt5_entry.source._specs.clear()
            mt5_entry.source.cache.write("specs-OfflineSrv", {"server": "OfflineSrv", "symbols": {"SBER": {"chartMode": 1}}})
            from modules.market.backend.capabilities import _mt5_allows_real_trades
            assert _mt5_allows_real_trades(market, {"venueId": "mt5:OfflineSrv"}) is True

            # 5. "crypto:swap" & "crypto:spot" market scope works cleanly in jobs._estimate_initial_total, jobs.expand, and recordings.
            assert market.jobs._estimate_initial_total({"targets": [{"market": "crypto:swap"}], "kinds": [{"kind": "bars"}]}) >= 1
            expanded, _, exp_fails = await market.jobs.expand([{"market": "crypto:swap"}], None, None, "production")
            assert not exp_fails
            assert any(rec["instrumentId"] == okx_swap for _lbl, rec in expanded)

            started_spot = await market.panel.call({"op": "start_recording", "market": "crypto:spot", "kinds": ["order_book"]})
            assert len(started_spot["started"]) == 1
            assert started_spot["started"][0]["instrumentId"] == bn_spot
            await market.panel.call({"op": "stop_recording", "id": started_spot["started"][0]["id"]})

            # 6. Expansion-failure-only job sets failed > 0 and canRetry=False so panel avoids 409 Retry button.
            bad_job = await market.jobs.prepare(
                {"targets": [{"symbol": "DEFINITELY_MISSING_XYZ"}], "kinds": [{"kind": "bars", "timeframe": "1d"}]},
                "k-exp-fail",
                workspace_id="ws-rev",
            )
            market.jobs.jobs[bad_job.record["jobId"]] = bad_job
            await market.jobs.run(bad_job)
            bad_summary = market.jobs.summary(bad_job.record)
            assert bad_summary["state"] == "failed"
            assert bad_summary["failed"] == 1
            assert bad_summary["canRetry"] is False

            # 7. Multi-instrument exports with heterogeneous optional columns align cleanly in Parquet and CSV.
            t0 = int(datetime(2025, 4, 1, 10, 0, tzinfo=UTC).timestamp() * NS)
            bn_rec = market.identity.record(bn_spot)
            okx_rec = market.identity.record(okx_swap)
            market.store.write(
                SeriesKey(bn_spot, "trades", "last", "continuous", None),
                {
                    "time": np.array([t0], dtype="int64"),
                    "price": np.array([2000.0]),
                    "size": np.array([1.0]),
                    "side": np.array([1], dtype="int8"),
                },
                source="binance",
            )
            market.store.write(
                SeriesKey(okx_swap, "trades", "last", "continuous", None),
                {
                    "time": np.array([t0 + NS], dtype="int64"),
                    "price": np.array([80000.0]),
                    "size": np.array([0.5]),
                    "side": np.array(["sell"], dtype=object),
                    "trade_id": np.array(["okx-1"], dtype=object),
                },
                source="okx",
            )
            selections = [
                {"instrument": bn_rec, "series": market_data_series(MarketInstrument.from_wire(bn_rec), "trades").to_dict()},
                {"instrument": okx_rec, "series": market_data_series(MarketInstrument.from_wire(okx_rec), "trades").to_dict()},
            ]
            res_pq = await market.exports.export({
                "selections": selections,
                "fill": "none",
                "format": "parquet",
                "destination": {"folder": str(tmp_path / "exp_mixed_pq")},
            })
            assert res_pq["files"][0]["rows"] == 2
            res_csv = await market.exports.export({
                "selections": selections,
                "fill": "none",
                "format": "csv",
                "destination": {"folder": str(tmp_path / "exp_mixed_csv")},
            })
            assert res_csv["files"][0]["rows"] == 2
        finally:
            await market.close()

    _run(scenario())

