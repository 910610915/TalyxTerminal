"""A freeze of industry, shares or index members is reused (identical content-addressed freezeId) only while Market
still returns the same revisions and data; any change produces a new freezeId while leaving prior freezes intact."""
from __future__ import annotations

import asyncio

import numpy as np

from modules.market.backend import calendars
from modules.market.backend.public_identity import instant
from modules.market.backend.research import _day, snapshot_days
from modules.market.backend.sources.baostock import day_ns
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService
from tests.fixtures.market.replay import BaostockReplay
from tests.unit.test_market_cn import open_cn, stock
from tests.unit.test_quant_freeze_repair import LocalMarket


def answer(name, known):
    return {
        "source": "baostock",
        "fetchedAt": 0,
        "revision": 1,
        "rows": [{
            "stock": "600519.SH",
            "scheme": "csrc",
            "level": "industry",
            "code": name,
            "name": name,
            "from": None,
            "until": None,
            "knownAt": str(known),
        }],
    }


def test_a_frozen_industry_and_share_count_are_reused_until_market_stores_a_new_answer(tmp_path, monkeypatch):
    """Through Market's public read and FreezeService: an A-share freeze is reused (same freezeId) while Market's
    industry and share count answers are unchanged, and gets a new freezeId when either moves."""
    BaostockReplay(monkeypatch, "cn")

    async def scenario():
        market = await open_cn(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            record = await stock(market, "600519.SH")
            iid = record["instrumentId"]
            bar_days = np.array(["2022-12-28", "2022-12-29", "2022-12-30"], dtype="datetime64[D]")
            opens, closes = calendars.daily_times("XSHG", bar_days)
            from modules.market.backend.store import SeriesKey
            from vocabulary.instruments import MarketInstrument, ohlcv_series

            series = ohlcv_series(MarketInstrument.from_wire(record), "1d", adjustment="raw")
            key = SeriesKey(iid, "ohlcv", "last", series.sessionScope, "1d")
            market.store.write(
                key,
                {
                    "time": opens,
                    "close_time": closes,
                    "open": np.array([1700.0, 1710.0, 1720.0]),
                    "high": np.array([1710.0, 1720.0, 1730.0]),
                    "low": np.array([1690.0, 1700.0, 1710.0]),
                    "close": np.array([1705.0, 1715.0, 1725.0]),
                    "volume": np.array([1000.0, 1000.0, 1000.0]),
                },
                fetched=[(int(opens[0]), int(closes[-1]))],
            )
            days = snapshot_days(
                instant("2022-06-01", record["calendarId"]),
                instant("2022-12-30", record["calendarId"], inclusive_end=True),
            )
            classification = market.research.documents["classification"]
            for day in days[:-1]:
                classification.write(f"market-CN-{_day(day)}", answer("A", day_ns("2022-01-01")))
            shares = market.research.documents["shares"]
            counts = [{"date": str(day_ns("2022-06-30")), "shares": "1256197800", "kind": "outstanding", "knownAt": str(day_ns("2022-08-01"))}]
            shares.write(iid, {"source": "baostock", "fetchedAt": 0, "revision": 1, "rows": counts})

            import orjson

            from modules.market.backend import models, public_inputs, public_results

            class _PublicCtx:
                actions = {
                    "market.instruments.get": (public_inputs.Get, market.public.get, public_results.Matches),
                    "market.read_series": (public_inputs.ReadSeries, market.public.series, models.DataReadOutput),
                    "market.read_research": (
                        public_inputs.Research,
                        lambda req: market.public.research({**req, "fill": "none"}),
                        public_results.Research | public_results.ResearchFile,
                    ),
                    "market.instruments.terms": (public_inputs.Terms, market.public.terms, public_results.Terms),
                    "market.calendar.sessions": (public_inputs.Sessions, market.public.sessions, public_results.Sessions),
                }

                async def call(self, name, args):
                    from pydantic import TypeAdapter

                    req_model, handler, resp_model = self.actions[name]
                    data = await handler(req_model.model_validate(args).model_dump(mode="json", exclude_unset=True))
                    if hasattr(resp_model, "model_validate"):
                        return orjson.loads(resp_model.model_validate(data).model_dump_json(exclude_unset=True))
                    ta = TypeAdapter(resp_model)
                    return orjson.loads(ta.dump_json(ta.validate_python(data), exclude_unset=True))

            service = FreezeService(_PublicCtx(), store, None)
            req = {"symbols": [iid], "start": "2022-06-01", "end": "2022-12-30", "extras": ["industry", "shares"], "export": False}
            first = (await service.freeze_bars(**req))["freezeId"]
            again = (await service.freeze_bars(**req))["freezeId"]
            assert again == first

            # New quarter classification answer moves the revision -> new freezeId.
            classification.write(f"market-CN-{_day(days[-1])}", answer("B", day_ns("2022-09-30")))
            after_cls = (await service.freeze_bars(**req))["freezeId"]
            assert after_cls != first

            # New shares filing moves the revision -> new freezeId; old freezes remain intact.
            shares.write(
                iid,
                {
                    "source": "baostock",
                    "fetchedAt": 1,
                    "revision": 2,
                    "rows": [*counts, {**counts[0], "date": str(day_ns("2022-09-30")), "knownAt": str(day_ns("2022-11-01"))}],
                },
            )
            after_shares = (await service.freeze_bars(**req))["freezeId"]
            assert len({first, after_cls, after_shares}) == 3
            assert len(DataFreezeStore.shares_extra_to_dict(store.read_shares_extra(first))["byInstrument"][iid]) == 1
            assert len(DataFreezeStore.shares_extra_to_dict(store.read_shares_extra(after_shares))["byInstrument"][iid]) == 2
        finally:
            store.close()
            await market.close()

    asyncio.run(scenario())


def test_index_freeze_reuses_when_unchanged_and_rebuilds_when_members_industry_or_shares_move(tmp_path):
    async def scenario():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            days = np.array(["2025-01-21", "2025-01-22", "2025-01-23"], dtype="datetime64[D]")
            times = calendars.local_midnight("XNYS", days)
            index = ctx.listing(1, symbol="IDX", assetClass="index", adjustmentEligible=False)
            stock_a = ctx.listing(2, symbol="AAA")
            stock_b = ctx.listing(3, symbol="BBB")
            ctx.seed(stock_a, times, "1d", price=100)
            ctx.seed(stock_b, times, "1d", price=200)

            ctx.market.research.documents["members"].write(index.instrumentId, {
                "source": "local", "revision": 1,
                "rows": [{"code": "AAA", "knownAt": str(times[0]), "from": str(times[0]), "until": None}],
            })
            ctx.market.research.documents["classification"].write(stock_a.instrumentId, {
                "source": "local", "revision": 1,
                "rows": [{"scheme": "gics", "level": "sector", "code": "45", "name": "Tech",
                          "knownAt": str(times[0]), "from": str(times[0]), "until": None}],
            })
            ctx.market.research.documents["shares"].write(stock_a.instrumentId, {
                "source": "local", "revision": 1,
                "rows": [{"date": str(times[0]), "shares": "1000000", "kind": "total", "knownAt": str(times[0])}],
            })

            req = {
                "index": {"symbol": index.instrumentId},
                "start": "2025-01-21",
                "end": "2025-01-23",
                "extras": ["industry", "shares"],
                "export": False,
            }
            fid1 = (await service.freeze_bars(**req))["freezeId"]
            fid_same = (await service.freeze_bars(**req))["freezeId"]
            assert fid_same == fid1

            # 1. Classification revision moves -> new freezeId
            ctx.market.research.documents["classification"].write(stock_a.instrumentId, {
                "source": "local", "revision": 2,
                "rows": [{"scheme": "gics", "level": "sector", "code": "20", "name": "Industrials",
                          "knownAt": str(times[0]), "from": str(times[0]), "until": None}],
            })
            fid_cls = (await service.freeze_bars(**req))["freezeId"]
            assert fid_cls != fid1

            # 2. Shares revision moves -> new freezeId
            ctx.market.research.documents["shares"].write(stock_a.instrumentId, {
                "source": "local", "revision": 2,
                "rows": [{"date": str(times[0]), "shares": "2000000", "kind": "total", "knownAt": str(times[0])}],
            })
            fid_shares = (await service.freeze_bars(**req))["freezeId"]
            assert fid_shares not in {fid1, fid_cls}

            # 3. Index members revision moves -> new freezeId including BBB
            ctx.market.research.documents["members"].write(index.instrumentId, {
                "source": "local", "revision": 2,
                "rows": [
                    {"code": "AAA", "knownAt": str(times[0]), "from": str(times[0]), "until": None},
                    {"code": "BBB", "knownAt": str(times[0]), "from": str(times[0]), "until": None},
                ],
            })
            fid_members = (await service.freeze_bars(**req))["freezeId"]
            assert fid_members not in {fid1, fid_cls, fid_shares}
            bars, _ = store.read_bars(fid_members)
            assert set(bars["instrumentId"]) == {stock_a.instrumentId, stock_b.instrumentId}
        finally:
            store.close()
            await ctx.market.close()

    asyncio.run(scenario())
