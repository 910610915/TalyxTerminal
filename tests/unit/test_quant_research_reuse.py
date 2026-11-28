"""A freeze of industry, shares or index members is reused only while Market still has them as frozen. Market gives the revision of
each research document it read (as a series has one), so Quant's reuse check counts them: before, only the price series' revisions
were compared, and a changed industry, share count or membership kept being served from the old freeze."""
from __future__ import annotations

import asyncio
import pickle
from types import SimpleNamespace

from modules.market.backend.public_identity import instant
from modules.market.backend.research import _day, snapshot_days
from modules.market.backend.sources.baostock import day_ns
from modules.quant.backend import object_data, research_data, research_inputs
from tests.fixtures.market.replay import BaostockReplay
from tests.unit.test_market_cn import open_cn, stock


def answer(day, name, known):
    return {"source": "baostock", "fetchedAt": 0, "revision": 1,
            "rows": [{"stock": "600519.SH", "scheme": "csrc", "level": "industry", "code": name, "name": name,
                      "from": None, "until": None, "knownAt": str(known)}]}


def test_a_frozen_industry_and_share_count_are_reused_until_market_stores_a_new_answer(tmp_path, monkeypatch):
    """Through Market's public read: an A-share industry over 2018-2022 is read from the quarter dates' answers; a date answered later (a
    new quarter's classification) or a share count the source answered differently moves the revision, and the freeze is not reused.
    Nothing stored since: reused."""
    BaostockReplay(monkeypatch, "cn")

    async def scenario():
        market = await open_cn(tmp_path)
        try:
            record = await stock(market, "600519.SH")
            ctx = SimpleNamespace(call=lambda name, value: market.public.research(value))
            # the quarter dates Market reads the window on, from the window's local instants
            days = snapshot_days(instant("2018-01-02", record["calendarId"]), instant("2022-12-30", record["calendarId"], inclusive_end=True))
            classification = market.research.documents["classification"]
            for day in days[:-1]:
                classification.write(f"market-CN-{_day(day)}", answer(day, "A", day_ns("2018-01-01")))
            shares = market.research.documents["shares"]
            counts = [{"date": str(day_ns("2020-06-30")), "shares": "1256197800", "kind": "outstanding", "knownAt": str(day_ns("2020-08-01"))}]
            shares.write(record["instrumentId"], {"source": "baostock", "fetchedAt": 0, "revision": 1, "rows": counts})

            industry = {"data": "classification", "start": "2018-01-02", "end": "2022-12-30"}
            owned = {"data": "shares", "end": "2022-12-30"}
            reads = []
            for request in (industry, owned):
                page = await research_inputs.read_pages(ctx, {**request, "symbols": [record["instrumentId"]], "asOf": "2022-12-30", "fill": "none"})
                reads.append(research_inputs.frozen_read(request, page["coverage"]))
            assert reads[0]["revisions"] == {record["instrumentId"]: [len(days) - 1]} and reads[1]["revisions"] == {record["instrumentId"]: [1]}
            assert await research_inputs.unchanged(ctx, reads)

            classification.write(f"market-CN-{_day(days[-1])}", answer(days[-1], "B", day_ns("2022-09-30")))
            assert not await research_inputs.unchanged(ctx, reads)  # the last quarter's answer came in: the industry history changed
            assert await research_inputs.unchanged(ctx, [reads[1]])

            shares.write(record["instrumentId"], {"source": "baostock", "fetchedAt": 1, "revision": 2,
                                                  "rows": [*counts, {**counts[0], "date": str(day_ns("2020-09-30")), "knownAt": str(day_ns("2020-11-01"))}]})
            assert not await research_inputs.unchanged(ctx, [reads[1]])
        finally:
            await market.close()
    asyncio.run(scenario())


class Revisions:
    """Market's read_research as the reuse check calls it: the meta of each name asked (members: the index's members and weights)."""

    def __init__(self, revisions):
        self.revisions, self.calls = revisions, []

    async def call(self, name, value):
        assert name == "market.read_research" and value["fill"] == "none" and value["limit"] == 1
        self.calls.append(value)
        if value["data"] == "members":
            return {"meta": [{"instrumentId": "index", "revision": revision} for revision in self.revisions["members"]]}
        return {"meta": [{"instrumentId": identity, "revision": self.revisions[value["data"]][identity]} for identity in value["symbols"]]}


def test_a_factor_freeze_is_not_reused_once_its_members_industry_or_shares_moved(monkeypatch):
    """research_data.unchanged decides a factor's (and code's bars') reuse: the prices at their revisions, then each research read the freeze
    made, the names asked 25 a call."""
    names = [f"i:{number}" for number in range(30)]
    now = {"members": [4, 1], "classification": {name: 2 for name in names}, "shares": {name: 1 for name in names}}
    ctx = Revisions(now)
    monkeypatch.setattr(research_data.M, "price_series", lambda instrument, timeframe, adjusted: {"seriesId": "raw"})

    async def revisions(ctx, selections, until):
        return {"raw": {"revision": 3, "source": "s"}}
    monkeypatch.setattr(research_data.M, "revisions", revisions)
    info = {"timeframe": "1d", "until": 5, "instruments": [{"instrument": {}, "series": {"seriesId": "raw"}}], "revisions": {"raw": 3},
            "index": {"research": {"read": {"data": "members", "index": {"symbol": "index"}, "start": "2020-01-01", "end": "2020-12-31"},
                                   "revisions": {"index": [4, 1]}}},
            "research": [{"read": {"data": "classification", "start": "2020-01-01", "end": "2020-12-31"}, "revisions": {name: [2] for name in names}},
                         {"read": {"data": "shares", "end": "2020-12-31"}, "revisions": {name: [1] for name in names}}]}
    assert asyncio.run(research_data.unchanged(ctx, info))
    assert sorted(len(call.get("symbols", ())) for call in ctx.calls) == [0, 5, 5, 25, 25]
    for kind, change in (("members", lambda: now["members"].__setitem__(1, 2)),  # the index's weights were refreshed with new values
                         ("classification", lambda: now["classification"].__setitem__("i:29", 3)),
                         ("shares", lambda: now["shares"].__setitem__("i:0", 2))):
        change()
        assert not asyncio.run(research_data.unchanged(ctx, info)), kind
        now.update(members=[4, 1], classification={name: 2 for name in names}, shares={name: 1 for name in names})
        assert asyncio.run(research_data.unchanged(ctx, info))


def test_a_strategy_freeze_of_an_index_is_prepared_again_when_its_members_moved(tmp_path, monkeypatch):
    """object_data.prepare_reusing: the same settings with the prices at their revisions copy the freeze; Market's members of the index at
    another revision (the source's list changed) prepare it again."""
    calls, now = [], {"members": [7]}
    members = {"read": {"data": "members", "index": {"symbol": "index"}, "start": "2020-01-01", "end": "2020-12-31"}, "revisions": {"index": [7]}}

    async def prepare(ctx, settings, owner, directory, report=None):
        calls.append(owner)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "bars.parquet").write_text(owner)
        return {"barsPath": str(directory / "bars.parquet"), "pricesPath": str(directory / "prices.parquet"), "stockSessions": None,
                "frozen": {"until": 9, "selections": [], "revisions": {"s": 1}, "research": [{**members, "revisions": {"index": list(now["members"])}}]}}

    async def revisions(ctx, selections, until):
        return {"s": {"revision": 1, "source": "x"}}
    monkeypatch.setattr(object_data, "prepare", prepare)
    monkeypatch.setattr(object_data.M, "revisions", revisions)
    ctx = Revisions(now)
    kept = tmp_path / "kept"
    kept.mkdir()
    # a freeze kept before the members' revisions were (v3) is prepared again
    (kept / "prepared-v3.pickle").write_bytes(pickle.dumps({"frozen": {"until": 9, "selections": [], "revisions": {"s": 1}}}))

    def run(name):
        return asyncio.run(object_data.prepare_reusing(ctx, {}, name, tmp_path / name, kept))
    run("run-1")
    second = run("run-2")
    assert calls == ["run-1"] and second["reused"]
    now["members"] = [8]
    run("run-3")
    assert calls == ["run-1", "run-3"]
