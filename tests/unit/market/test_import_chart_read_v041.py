"""v0.4.1 regression tests for Market-side imported data opened in Chart.

Covers:
1. FX / XAUUSD / MT5 imports store under ``default_session_scope`` (``continuous`` for 24_7/FX_24_5,
   ``regular`` for broker-calendar MT5 CFDs) and open cleanly via ``read_series`` and ``WindowFill``.
2. v0.4.0 backward compatibility: legacy FX / XAUUSD / MT5-crypto imports stored under ``regular``
   remain transparently readable and aggregatable under ``continuous``, including in Library detail.
3. Historical import windowing: 2022–2024 imports opened with ``latest`` (no ``start``) across ALL
   fill modes (``none``, ``filling``, ``await``) snap to ``pointer["last"]`` immediately without
   0-row passes, background online fills, or history-polling loops.
4. On-the-fly timeframe aggregation for imported bars: ``1m`` -> ``5m`` / ``1h`` / ``1d``, partial
   boundary bars preserved, coarsest dividing base selected, and ``before`` left-scroll pagination.
5. Multi-symbol import library listing exposes bounded ``sampleInstruments`` with truncation flag
   and searchable ``library_rows``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import numpy as np

from modules.market.backend import bars
from modules.market.backend.app import Market
from modules.market.backend.common import NS, iso_of_ns
from modules.market.backend.panel_parts import library as panel_lib
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import (
    MarketInstrument,
    MarketSeries,
    default_session_scope,
    ohlcv_series,
)


def run(coro):
    return asyncio.run(coro)


def _ns(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()) * NS


def _seed_builtin_fx_and_mt5(market: Market) -> tuple[dict, dict, dict]:
    """Seed FX XAUUSD (FX_24_5), MT5 crypto (24_7), and MT5 FX CFD (mt5:TestBroker) listings."""
    xau_id = market.identity.upsert_listings(
        "FX",
        [{
            "code": "XAUUSD",
            "assetClass": "precious_metal",
            "name": "Gold Spot (XAU/USD)",
            "currency": "USD",
            "calendarId": "FX_24_5",
        }],
        source="builtin:precious",
    )[0]
    mt5_btc_id = market.identity.upsert_listings(
        "mt5:TestBroker",
        [{
            "code": "BTCUSD",
            "assetClass": "crypto",
            "marketType": "cfd",
            "name": "Bitcoin CFD",
            "currency": "USD",
            "calendarId": "24_7",
        }],
        source="mt5",
    )[0]
    mt5_eur_id = market.identity.upsert_listings(
        "mt5:TestBroker",
        [{
            "code": "EURUSD",
            "assetClass": "fx",
            "marketType": "cfd",
            "name": "EUR/USD CFD",
            "currency": "USD",
            "calendarId": "mt5:TestBroker",
        }],
        source="mt5",
    )[0]
    return (
        market.identity.record(xau_id),
        market.identity.record(mt5_btc_id),
        market.identity.record(mt5_eur_id),
    )


def test_fx_xauusd_mt5_import_uses_default_session_scope_and_opens_in_chart(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "m_scope", sources=[])
        try:
            xau_rec, mt5_btc_rec, mt5_eur_rec = _seed_builtin_fx_and_mt5(market)
            assert default_session_scope(MarketInstrument.from_wire(xau_rec)) == "continuous"
            assert default_session_scope(MarketInstrument.from_wire(mt5_btc_rec)) == "continuous"
            assert default_session_scope(MarketInstrument.from_wire(mt5_eur_rec)) == "regular"

            # 1. Import XAUUSD (FX_24_5, identityVersion=2)
            xau_csv = tmp_path / "XAUUSD_M1.tsv"
            xau_csv.write_text(
                "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"
                "2022.05.10\t10:00:00\t1850.0\t1852.0\t1849.5\t1851.5\t100\t0\t12\n"
                "2022.05.10\t10:01:00\t1851.5\t1853.0\t1851.0\t1852.5\t120\t0\t11\n"
                "2022.05.10\t10:02:00\t1852.5\t1854.0\t1852.0\t1853.0\t90\t0\t10\n",
                encoding="utf-8",
            )
            res_xau = await market.write_data.import_folder(xau_csv, {"market": "FX", "timezone": "UTC"})
            assert res_xau["rows"] == 3
            xau_key = next(k for k in market.store.keys(xau_rec["instrumentId"]) if k.import_id == res_xau["importId"])
            assert xau_key.session_scope == "continuous"

            # Chart opens XAUUSD with ohlcv_series (sessionScope="continuous") via read_series & WindowFill
            xau_series = ohlcv_series(MarketInstrument.from_wire(xau_rec), "1m", import_id=res_xau["importId"])
            assert xau_series.sessionScope == "continuous"
            page = await market.data.read({
                "instrument": xau_rec,
                "series": xau_series.to_dict(),
                "limit": 500,
                "fill": "await",
            })
            assert len(page["columns"]["time"]) == 3
            assert page["fill"] == {"state": "not_needed", "problem": None}
            assert page["gaps"] == []

            # Live session / WindowFill returns real bars immediately without polling or background fill task
            session = await market.sessions._session({
                "instrument": xau_rec,
                "series": xau_series.to_dict(),
                "warmup": 500,
            })
            replace_page = await session.build_replace()
            assert len(replace_page["columns"]["time"]) == 3
            assert replace_page["fill"]["state"] == "not_needed"
            assert session.window.done.is_set()
            assert session.window.task is None
            assert session.state == "history_only"
            assert session._poller is None

            # 2. Import auto-listed FX pair (EURUSD -> calendarId 24_7) -> continuous
            eur_csv = tmp_path / "EURUSD_1m.csv"
            eur_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-05-10T10:00:00Z,1.0550,1.0560,1.0545,1.0555,50\n"
                "2022-05-10T10:01:00Z,1.0555,1.0565,1.0550,1.0560,60\n",
                encoding="utf-8",
            )
            res_eur = await market.write_data.import_folder(eur_csv, {"market": "FX", "timezone": "UTC"})
            eur_key = next(k for k in market.store.keys() if k.import_id == res_eur["importId"])
            assert eur_key.session_scope == "continuous"

            # 3. Import into MT5 crypto (24_7 -> continuous) and MT5 FX CFD (mt5:TestBroker -> regular)
            mt5_btc_csv = tmp_path / "BTCUSD_1m.csv"
            mt5_btc_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-05-10T10:00:00Z,31000,31100,30900,31050,10\n",
                encoding="utf-8",
            )
            res_mb = await market.write_data.import_folder(
                mt5_btc_csv, {"market": "mt5:TestBroker", "timeframe": "1m", "timezone": "UTC"}
            )
            mb_key = next(k for k in market.store.keys(mt5_btc_rec["instrumentId"]) if k.import_id == res_mb["importId"])
            assert mb_key.session_scope == "continuous"

            mt5_eur_csv = tmp_path / "EURUSD_mt5.csv"
            mt5_eur_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-05-10T10:00:00Z,1.0550,1.0560,1.0545,1.0555,10\n",
                encoding="utf-8",
            )
            res_me = await market.write_data.import_folder(
                mt5_eur_csv, {"market": "mt5:TestBroker", "symbol": "EURUSD", "timeframe": "1m", "timezone": "UTC"}
            )
            me_key = next(k for k in market.store.keys(mt5_eur_rec["instrumentId"]) if k.import_id == res_me["importId"])
            assert me_key.session_scope == "regular"
            me_series = ohlcv_series(MarketInstrument.from_wire(mt5_eur_rec), "1m", import_id=res_me["importId"])
            assert me_series.sessionScope == "regular"
            me_page = await market.data.read({
                "instrument": mt5_eur_rec,
                "series": me_series.to_dict(),
                "limit": 100,
                "fill": "filling",
            })
            assert len(me_page["columns"]["time"]) == 1
        finally:
            await market.close()

    run(scenario())


def test_legacy_v040_regular_fx_import_fallback_readable_and_aggregatable(tmp_path):
    """Existing v0.4.0 users have FX / XAUUSD / MT5-crypto imports stored under session_scope='regular'.
    v0.4.1 must transparently read, aggregate, and inspect them under 'continuous' without re-importing."""

    async def scenario():
        market = Market(None, tmp_path / "m_legacy", sources=[])
        try:
            xau_rec, _mt5_btc, _mt5_eur = _seed_builtin_fx_and_mt5(market)
            import_id = "legacy-xau-v040"
            t0 = _ns(2022, 6, 7, 10, 0)  # Tuesday in FX_24_5
            times = np.asarray([t0 + i * 60 * NS for i in range(10)], dtype=np.int64)
            cols = {
                "time": times,
                "close_time": times + 60 * NS,
                "open": np.asarray([1840.0 + i for i in range(10)], dtype=np.float64),
                "high": np.asarray([1841.5 + i for i in range(10)], dtype=np.float64),
                "low": np.asarray([1839.0 + i for i in range(10)], dtype=np.float64),
                "close": np.asarray([1840.5 + i for i in range(10)], dtype=np.float64),
                "volume": np.full(10, 10.0, dtype=np.float64),
            }
            # Simulate v0.4.0 on-disk storage under session_scope="regular"
            legacy_key = SeriesKey(xau_rec["instrumentId"], "ohlcv", "last", "regular", "1m", import_id)
            market.store.write(
                legacy_key,
                cols,
                fetched=[(int(times[0]), int(times[-1]) + 60 * NS)],
                none=[],
                source=f"import:{import_id}",
            )

            model = MarketInstrument.from_wire(xau_rec)
            # 1. Exact 1m read under sessionScope="continuous" transparently finds legacy "regular"
            series_1m = ohlcv_series(model, "1m", import_id=import_id)
            assert series_1m.sessionScope == "continuous"
            page_1m = await market.data.read({
                "instrument": xau_rec,
                "series": series_1m.to_dict(),
                "limit": 100,
                "fill": "filling",
            })
            assert len(page_1m["columns"]["time"]) == 10
            assert page_1m["fill"]["state"] == "not_needed"

            # 2. Aggregated 5m read under sessionScope="continuous" aggregates legacy "regular" 1m bars
            series_5m = ohlcv_series(model, "5m", import_id=import_id)
            page_5m = await market.data.read({
                "instrument": xau_rec,
                "series": series_5m.to_dict(),
                "limit": 100,
                "fill": "await",
            })
            assert len(page_5m["columns"]["time"]) == 2
            assert float(page_5m["columns"]["open"][0]) == 1840.0
            assert float(page_5m["columns"]["high"][0]) == 1845.5
            assert float(page_5m["columns"]["low"][0]) == 1839.0
            assert float(page_5m["columns"]["close"][0]) == 1844.5
            assert float(page_5m["columns"]["volume"][0]) == 50.0

            # 3. Panel library detail succeeds even when caller omits sessionScope (defaults to "continuous")
            detail = await panel_lib.build_detail(market, {
                "instrumentId": xau_rec["instrumentId"],
                "capability": "ohlcv",
                "timeframe": "1m",
                "importId": import_id,
            })
            assert detail["rows"] == 10
            assert len(detail["latest"]) == 10
        finally:
            await market.close()

    run(scenario())


def test_historical_import_windowing_all_fill_modes_and_partial_tail(tmp_path):
    """Historical imports (2022 bars AND bars ending months before now) return full limit across
    fill='none', 'filling', and 'await' without 0-row passes or online fetches."""

    async def scenario():
        market = Market(None, tmp_path / "m_hist", sources=[])
        try:
            # 20 daily bars in 2022
            csv_2022 = tmp_path / "AAPL_1d.csv"
            lines = ["date,open,high,low,close,volume"]
            for d in range(1, 29):
                dt = datetime(2022, 3, d, tzinfo=UTC)
                if dt.weekday() < 5:
                    lines.append(f"{dt.date().isoformat()},{150 + d},{152 + d},{149 + d},{151 + d},1000")
            csv_2022.write_text("\n".join(lines) + "\n", encoding="utf-8")
            res = await market.write_data.import_folder(csv_2022, {"market": "US", "timeframe": "1d"})
            total_rows = res["rows"]
            assert total_rows == 20

            key = next(k for k in market.store.keys() if k.import_id == res["importId"])
            rec = market.identity.record(key.instrument_id)
            series = MarketSeries(
                instrumentId=rec["instrumentId"],
                capability="ohlcv",
                timeframe="1d",
                priceBasis="last",
                sessionScope="regular",
                adjustment="raw",
                importId=res["importId"],
            )

            for fill_mode in ("none", "filling", "await"):
                page = await market.data.read({
                    "instrument": rec,
                    "series": series.to_dict(),
                    "limit": 10,
                    "fill": fill_mode,
                })
                assert len(page["columns"]["time"]) == 10, f"fill={fill_mode} should return 10 bars"
                expected_state = "skipped" if fill_mode == "none" else "not_needed"
                assert page["fill"] == {"state": expected_state, "problem": None}
                assert page["hasMoreBefore"] is True
                assert page["nextBefore"] is not None

            # Verify partial-tail snap: 30 bars ending 15 days before "now" with limit=25 still returns 25 bars
            # (not just the ~10 bars inside [now - 25d, now])
            clock_now = _ns(2026, 6, 1, 0, 0)
            orig_clock = market.data.renderer._clock
            orig_plan_clock = market.data.planner._clock
            market.data.renderer._clock = lambda: clock_now
            market.data.planner._clock = lambda: clock_now
            try:
                eur_id = market.identity.upsert_listings(
                    "FX", [{"code": "USDJPY", "assetClass": "fx", "calendarId": "24_7"}], source="import:tail"
                )[0]
                eur_rec = market.identity.record(eur_id)
                t_start = _ns(2026, 4, 17, 0, 0)
                t_arr = np.asarray([t_start + i * 86_400 * NS for i in range(30)], dtype=np.int64)
                tail_cols = {
                    "time": t_arr,
                    "close_time": t_arr + 86_400 * NS,
                    "open": np.full(30, 150.0, dtype=np.float64),
                    "high": np.full(30, 151.0, dtype=np.float64),
                    "low": np.full(30, 149.0, dtype=np.float64),
                    "close": np.full(30, 150.5, dtype=np.float64),
                    "volume": np.full(30, 100.0, dtype=np.float64),
                }
                t_key = SeriesKey(eur_id, "ohlcv", "last", "continuous", "1d", "tail-imp")
                market.store.write(
                    t_key,
                    tail_cols,
                    fetched=[(int(t_arr[0]), int(t_arr[-1]) + 86_400 * NS)],
                    none=[],
                    source="import:tail-imp",
                )
                tail_series = ohlcv_series(MarketInstrument.from_wire(eur_rec), "1d", import_id="tail-imp")
                tail_page = await market.data.read({
                    "instrument": eur_rec,
                    "series": tail_series.to_dict(),
                    "limit": 25,
                    "fill": "filling",
                })
                assert len(tail_page["columns"]["time"]) == 25
                assert tail_page["fill"]["state"] == "not_needed"
            finally:
                market.data.renderer._clock = orig_clock
                market.data.planner._clock = orig_plan_clock
        finally:
            await market.close()

    run(scenario())


def test_imported_bars_on_the_fly_aggregation_and_pagination(tmp_path):
    """Imported 1m bars aggregate accurately to 5m and 1h (including partial boundary bars,
    before left-scroll pagination, coarsest-base preference, and finer-TF clean empty read)."""

    async def scenario():
        market = Market(None, tmp_path / "m_agg", sources=[])
        try:
            # 180 minutes (09:00..11:59 UTC) on 2022-03-15 (Tuesday)
            t0 = _ns(2022, 3, 15, 9, 0)
            csv_1m = tmp_path / "EURUSD_1m.csv"
            lines = ["time,open,high,low,close,volume"]
            for i in range(180):
                ts = iso_of_ns(t0 + i * 60 * NS)
                o = 1.1000 + i * 0.0001
                h = o + 0.0005 + (0.0010 if i % 5 == 2 else 0.0)
                lo = o - 0.0003 - (0.0007 if i % 5 == 3 else 0.0)
                c = o + 0.0002
                v = float(i + 1)
                lines.append(f"{ts},{o:.4f},{h:.4f},{lo:.4f},{c:.4f},{v:.1f}")
            csv_1m.write_text("\n".join(lines) + "\n", encoding="utf-8")

            res = await market.write_data.import_folder(csv_1m, {"market": "FX", "timezone": "UTC"})
            import_id = res["importId"]
            assert res["rows"] == 180
            base_key = next(k for k in market.store.keys() if k.import_id == import_id)
            rec = market.identity.record(base_key.instrument_id)
            model = MarketInstrument.from_wire(rec)

            # 1. Read at 5m -> 36 bars with exact OHLCV reduction
            s_5m = ohlcv_series(model, "5m", import_id=import_id)
            plan_5m = market.data.plan(rec, s_5m, None)
            assert plan_5m.base == "1m"
            assert plan_5m.key == base_key

            page_5m = await market.data.read({
                "instrument": rec,
                "series": s_5m.to_dict(),
                "limit": 100,
                "fill": "filling",
            })
            assert len(page_5m["columns"]["time"]) == 36
            assert page_5m["fill"]["state"] == "not_needed"
            assert page_5m["hasMoreBefore"] is False
            # Verify first 5m bar (minutes 0..4)
            assert int(page_5m["columns"]["time"][0]) == t0
            assert abs(float(page_5m["columns"]["open"][0]) - 1.1000) < 1e-9
            assert abs(float(page_5m["columns"]["high"][0]) - (1.1002 + 0.0015)) < 1e-9
            assert abs(float(page_5m["columns"]["low"][0]) - (1.1003 - 0.0010)) < 1e-9
            assert abs(float(page_5m["columns"]["close"][0]) - (1.1004 + 0.0002)) < 1e-9
            assert abs(float(page_5m["columns"]["volume"][0]) - 15.0) < 1e-9  # 1+2+3+4+5

            # 2. Read at 1h with limit=2 and paginate left using before=nextBefore
            s_1h = ohlcv_series(model, "1h", import_id=import_id)
            page_h1 = await market.data.read({
                "instrument": rec,
                "series": s_1h.to_dict(),
                "limit": 2,
                "fill": "await",
            })
            assert [int(x) for x in page_h1["columns"]["time"]] == [
                _ns(2022, 3, 15, 10, 0),
                _ns(2022, 3, 15, 11, 0),
            ]
            assert page_h1["hasMoreBefore"] is True
            assert page_h1["nextBefore"] == str(_ns(2022, 3, 15, 10, 0))
            assert abs(float(page_h1["columns"]["volume"][1]) - sum(range(121, 181))) < 1e-6

            page_h2 = await market.data.read({
                "instrument": rec,
                "series": s_1h.to_dict(),
                "before": page_h1["nextBefore"],
                "limit": 2,
                "fill": "await",
            })
            assert [int(x) for x in page_h2["columns"]["time"]] == [_ns(2022, 3, 15, 9, 0)]
            assert page_h2["hasMoreBefore"] is False
            assert page_h2["nextBefore"] is None
            assert abs(float(page_h2["columns"]["volume"][0]) - sum(range(1, 61))) < 1e-6

            # 3. Coarsest dividing base: add 5m under same importId -> 15m picks 5m (not 1m)
            key_5m = SeriesKey(rec["instrumentId"], "ohlcv", "last", "continuous", "5m", import_id)
            raw_1m = market.store.read(base_key)
            agg_5m = bars.aggregate(raw_1m, "1m", "5m", rec["calendarId"], "continuous")
            market.store.write(
                key_5m,
                agg_5m,
                fetched=[(int(agg_5m["time"][0]), int(agg_5m["close_time"][-1]))],
                none=[],
                source=f"import:{import_id}",
            )
            plan_15m = market.data.plan(rec, ohlcv_series(model, "15m", import_id=import_id), None)
            assert plan_15m.base == "5m"
            assert plan_15m.key == key_5m

            # 4. Partial boundary bars (e.g. file starting at 00:01 instead of 00:00) are preserved when aggregated
            partial_csv = tmp_path / "GBPUSD_1m.csv"
            partial_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-03-15T00:01:00Z,1.3000,1.3010,1.2995,1.3005,10\n"
                "2022-03-15T00:02:00Z,1.3005,1.3020,1.3000,1.3015,20\n"
                "2022-03-15T00:03:00Z,1.3015,1.3025,1.3010,1.3020,30\n",
                encoding="utf-8",
            )
            res_p = await market.write_data.import_folder(partial_csv, {"market": "FX", "timezone": "UTC"})
            p_key = next(k for k in market.store.keys() if k.import_id == res_p["importId"])
            p_rec = market.identity.record(p_key.instrument_id)
            p_page = await market.data.read({
                "instrument": p_rec,
                "series": ohlcv_series(MarketInstrument.from_wire(p_rec), "5m", import_id=res_p["importId"]).to_dict(),
                "limit": 10,
                "fill": "filling",
            })
            assert len(p_page["columns"]["time"]) == 1
            assert abs(float(p_page["columns"]["volume"][0]) - 60.0) < 1e-9

            # 5. Requesting finer timeframe (1s) than stored (1m) returns 0 rows cleanly with no fill/error
            page_finer = await market.data.read({
                "instrument": p_rec,
                "series": ohlcv_series(MarketInstrument.from_wire(p_rec), "1s", import_id=res_p["importId"]).to_dict(),
                "limit": 10,
                "fill": "await",
            })
            assert len(page_finer["columns"]["time"]) == 0
            assert page_finer["fill"] == {"state": "not_needed", "problem": None}
        finally:
            await market.close()

    run(scenario())


def test_multi_symbol_import_library_view_exposes_selectable_symbols_and_truncation(tmp_path, monkeypatch):
    async def scenario():
        market = Market(None, tmp_path / "m_multi", sources=[])
        try:
            folder = tmp_path / "fx_basket"
            folder.mkdir()
            for sym in ("XAUUSD", "EURUSD", "GBPUSD"):
                (folder / f"{sym}_M1.csv").write_text(
                    "time,open,high,low,close,volume\n"
                    "2023-04-03T10:00:00Z,10,11,9,10.5,100\n"
                    "2023-04-03T10:01:00Z,10.5,11.5,10,11.0,120\n",
                    encoding="utf-8",
                )

            res = await market.write_data.import_folder(folder, {"market": "FX", "timezone": "UTC"})
            import_id = res["importId"]
            assert res["instruments"] == 3

            view = panel_lib.library_view(market.panel)
            ds = next(d for d in view["datasets"] if d["importId"] == import_id)
            assert ds["instruments"] == 3
            assert ds["timeframe"] == "1m"
            assert ds.get("sampleInstrumentsTruncated") is None
            assert [item["symbol"] for item in ds["sampleInstruments"]] == ["EURUSD", "GBPUSD", "XAUUSD"]
            assert all(item["instrumentId"] and item["displaySymbol"] and item["timeframe"] == "1m" for item in ds["sampleInstruments"])

            # Verify truncation bound + searchable library_rows fallback
            monkeypatch.setattr(panel_lib, "SAMPLE_INSTRUMENTS_LIMIT", 2)
            with market.panel._library_cache_lock:
                market.panel._library_cache = None
            view_trunc = panel_lib.library_view(market.panel)
            ds_trunc = next(d for d in view_trunc["datasets"] if d["importId"] == import_id)
            assert len(ds_trunc["sampleInstruments"]) == 2
            assert ds_trunc["sampleInstrumentsTruncated"] is True

            search_page = panel_lib.library_rows(market, ds_trunc["id"], "XAU", 0)
            cols = search_page["series"]["columns"]
            found = [dict(zip(cols, row, strict=True)) for row in search_page["series"]["rows"]]
            assert [r["symbol"] for r in found] == ["XAUUSD"]
        finally:
            await market.close()

    run(scenario())


def test_imported_intraday_aggregates_to_daily_on_non_24_7_calendars_and_board_reads_continuous(tmp_path):
    """Imported 1m bars on FX_24_5 (XAUUSD), XNYS (AAPL), and mt5:* calendars aggregate cleanly to 1d/1w,
    sub-minute 1s stays strictly isolated from 1m/1d, and Board watchlist/summary read FX_24_5 under continuous."""

    async def scenario():
        market = Market(None, tmp_path / "m_cal_agg", sources=[])
        try:
            xau_rec, _mt5_btc_rec, mt5_eur_rec = _seed_builtin_fx_and_mt5(market)
            aapl_id = market.identity.upsert_listings(
                "US",
                [{
                    "code": "AAPL",
                    "assetClass": "equity",
                    "name": "Apple Inc.",
                    "currency": "USD",
                    "calendarId": "XNYS",
                }],
                source="import:test",
            )[0]
            aapl_rec = market.identity.record(aapl_id)

            # 1. XAUUSD (FX_24_5) 1m bars across two FX trading days -> aggregates to 2 daily bars and 1 weekly bar
            xau_csv = tmp_path / "XAUUSD_M1_days.csv"
            xau_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-05-10T10:00:00Z,1850.0,1855.0,1849.0,1852.0,100\n"
                "2022-05-10T10:01:00Z,1852.0,1858.0,1851.0,1856.0,150\n"
                "2022-05-11T10:00:00Z,1860.0,1865.0,1859.0,1863.0,200\n",
                encoding="utf-8",
            )
            res_xau = await market.write_data.import_folder(xau_csv, {"market": "FX", "timeframe": "1m", "timezone": "UTC"})
            xau_model = MarketInstrument.from_wire(xau_rec)
            xau_1d = await market.data.read({
                "instrument": xau_rec,
                "series": ohlcv_series(xau_model, "1d", import_id=res_xau["importId"]).to_dict(),
                "limit": 100,
                "fill": "filling",
            })
            assert len(xau_1d["columns"]["time"]) == 2
            assert float(xau_1d["columns"]["open"][0]) == 1850.0
            assert float(xau_1d["columns"]["high"][0]) == 1858.0
            assert float(xau_1d["columns"]["low"][0]) == 1849.0
            assert float(xau_1d["columns"]["close"][0]) == 1856.0
            assert float(xau_1d["columns"]["volume"][0]) == 250.0
            assert xau_1d["fill"]["state"] == "not_needed"

            xau_1w = await market.data.read({
                "instrument": xau_rec,
                "series": ohlcv_series(xau_model, "1w", import_id=res_xau["importId"]).to_dict(),
                "limit": 100,
                "fill": "await",
            })
            assert len(xau_1w["columns"]["time"]) == 1
            assert float(xau_1w["columns"]["volume"][0]) == 450.0

            # 2. AAPL (XNYS) 1m bars -> aggregates to 1d cleanly
            aapl_csv = tmp_path / "AAPL_1m.csv"
            aapl_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-05-10T13:30:00Z,155.0,156.5,154.5,156.0,1000\n"
                "2022-05-10T13:31:00Z,156.0,157.0,155.5,156.8,1200\n",
                encoding="utf-8",
            )
            res_aapl = await market.write_data.import_folder(aapl_csv, {"market": "US", "timeframe": "1m", "timezone": "UTC"})
            aapl_1d = await market.data.read({
                "instrument": aapl_rec,
                "series": ohlcv_series(
                    MarketInstrument.from_wire(aapl_rec), "1d", adjustment="raw", import_id=res_aapl["importId"]
                ).to_dict(),
                "limit": 100,
                "fill": "filling",
            })
            assert len(aapl_1d["columns"]["time"]) == 1
            assert float(aapl_1d["columns"]["open"][0]) == 155.0
            assert float(aapl_1d["columns"]["high"][0]) == 157.0
            assert float(aapl_1d["columns"]["close"][0]) == 156.8
            assert float(aapl_1d["columns"]["volume"][0]) == 2200.0

            # 3. MT5 CFD (mt5:TestBroker) 1m bars -> aggregates to 1d cleanly
            mt5_csv = tmp_path / "EURUSD_mt5_1m.csv"
            mt5_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-05-10T10:00:00Z,1.0550,1.0570,1.0540,1.0560,30\n"
                "2022-05-10T10:01:00Z,1.0560,1.0580,1.0555,1.0575,40\n",
                encoding="utf-8",
            )
            res_mt5 = await market.write_data.import_folder(
                mt5_csv, {"market": "mt5:TestBroker", "symbol": "EURUSD", "timeframe": "1m", "timezone": "UTC"}
            )
            mt5_1d = await market.data.read({
                "instrument": mt5_eur_rec,
                "series": ohlcv_series(MarketInstrument.from_wire(mt5_eur_rec), "1d", import_id=res_mt5["importId"]).to_dict(),
                "limit": 100,
                "fill": "filling",
            })
            assert len(mt5_1d["columns"]["time"]) == 1
            assert float(mt5_1d["columns"]["volume"][0]) == 70.0

            # 4. Sub-minute 1s import MUST stay strictly isolated from 1m / 1d
            s1_csv = tmp_path / "XAUUSD_1s.csv"
            s1_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2022-05-10T10:00:00Z,1850.0,1850.5,1849.5,1850.2,10\n"
                "2022-05-10T10:00:01Z,1850.2,1850.6,1850.0,1850.4,12\n",
                encoding="utf-8",
            )
            res_s1 = await market.write_data.import_folder(s1_csv, {"market": "FX", "timeframe": "1s", "timezone": "UTC"})
            s1_to_1d = await market.data.read({
                "instrument": xau_rec,
                "series": ohlcv_series(xau_model, "1d", import_id=res_s1["importId"]).to_dict(),
                "limit": 100,
                "fill": "await",
            })
            assert len(s1_to_1d["columns"]["time"]) == 0

            # 5. Board WatchlistMetricsService & BoardTransportService read FX_24_5 local bars under 'continuous'
            day_times = np.asarray([_ns(2022, 5, 9, 21, 0), _ns(2022, 5, 10, 21, 0)], dtype=np.int64)
            daily_cols = {
                "time": day_times,
                "close_time": day_times + 86_400 * NS,
                "open": np.asarray([1850.0, 1860.0], dtype=np.float64),
                "high": np.asarray([1862.0, 1875.0], dtype=np.float64),
                "low": np.asarray([1845.0, 1855.0], dtype=np.float64),
                "close": np.asarray([1860.0, 1870.0], dtype=np.float64),
                "volume": np.asarray([1000.0, 1200.0], dtype=np.float64),
            }
            market.store.write(
                SeriesKey(xau_rec["instrumentId"], "ohlcv", "last", "continuous", "1d"),
                daily_cols,
                fetched=[(int(day_times[0]), int(day_times[-1]) + 86_400 * NS)],
                none=[],
                source="dukascopy",
            )
            _recs, local_base, _missing = market.board._watchlist._load_records_and_local_bars([xau_rec["instrumentId"]])
            assert local_base[xau_rec["instrumentId"]]["last"] == 1870.0
            intra_times = np.asarray([_ns(2022, 5, 10, 10, 0), _ns(2022, 5, 10, 10, 1), _ns(2022, 5, 10, 10, 2)], dtype=np.int64)
            market.store.write(
                SeriesKey(xau_rec["instrumentId"], "ohlcv", "last", "continuous", "1m"),
                {
                    "time": intra_times,
                    "close_time": intra_times + 60 * NS,
                    "open": np.asarray([1850.0, 1852.0, 1854.0], dtype=np.float64),
                    "high": np.asarray([1853.0, 1855.0, 1856.0], dtype=np.float64),
                    "low": np.asarray([1849.0, 1851.0, 1853.0], dtype=np.float64),
                    "close": np.asarray([1852.0, 1854.0, 1855.0], dtype=np.float64),
                    "volume": np.asarray([10.0, 12.0, 15.0], dtype=np.float64),
                },
                fetched=[(int(intra_times[0]), int(intra_times[-1]) + 60 * NS)],
                none=[],
                source="dukascopy",
            )
            spark_item: dict = {}
            market.board._watchlist._overlay_local_intraday_spark(xau_rec["instrumentId"], xau_rec, False, spark_item)
            assert spark_item.get("intradaySpark") == [1852.0, 1854.0, 1855.0]
            summary = market.board._transport._local_summary(xau_rec, industry="")
            assert summary["last"] == 1870.0
        finally:
            await market.close()

    run(scenario())
