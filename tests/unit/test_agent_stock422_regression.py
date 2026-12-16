import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from talyx_sdk import ContractError, wire

from host.ai import AI, ANSWER_LIMIT
from modules.agent.backend.stock422.engine import measure
from modules.agent.backend.stock422.evidence import Evidence
from modules.agent.backend.stock422.ledger422 import Ledger
from modules.agent.backend.stock422.routing import plan
from modules.market.backend.intelligence_page import read_page
from modules.market.backend.public_inputs import IntelligencePageQuery

S = "000425.SZ"


def test_ai_page_contract_and_cursor():
    records = [dict(title="消息" * 1000, at=100 + i, provider="公告") for i in range(30)]

    async def source(symbol, at, stock_feed):
        assert at == "2025-06-01T00:00:00+08:00"
        return dict(symbol=symbol, sections=[dict(kind=stock_feed, source="t", rows=records)])

    async def raw(caller, name, value, host_id):
        if name == "full":
            return wire.encode(records)
        return wire.encode(await read_page(NS(read=source), IntelligencePageQuery(**value)))

    ai = AI.__new__(AI)
    ai.host = NS(workspaces=NS(require=lambda _: None), internal=NS(call_raw=raw))
    ai.find = lambda action: dict(name=action, effects=["read"])

    async def run():
        caller = dict(workspaceId="test")
        args = dict(symbol=S, kind="news", limit=24, asOf="2025-06-01T00:00:00+08:00")
        with pytest.raises(ContractError, match="20000"):
            await ai.invoke(caller, "full", args)
        seen = []
        while True:
            page = await ai.invoke(caller, "page", args)
            assert len(wire.encode(page).decode()) < ANSWER_LIMIT and page["total"] == 30
            seen.extend(r["at"] for r in page["rows"])
            if not page["nextCursor"]:
                break
            args.update(cursor=page["nextCursor"])
        assert seen == list(range(129, 99, -1))
        with pytest.raises(ContractError):
            await ai.invoke(caller, "page", dict(args, kind="daily"))
        records[0]["title"] = "更新"
        with pytest.raises(ContractError):
            await ai.invoke(caller, "page", args)

    asyncio.run(run())


def test_partial_feeds_and_supplement():
    calls = []

    async def call(name, p):
        assert name == "market.read_intelligence_page"
        k = p["kind"]
        calls.append(k)
        if k == "news":
            raise TimeoutError
        if k == "intraday":
            return dict(symbol="000710.SZ")
        rows = [dict(title="公告", at=1700000000000), dict(title="未来", at=4700000000000)]
        if k == "daily":
            rows = [
                dict(at=1704038400000 + 86400000 * i, amount=i * 10000, title=f"2024-01-0{i + 1}")
                for i in range(5)
            ]
        return dict(symbol=S, kind=k, rows=rows, source="测试")

    async def run():
        e = Evidence(S, None, call)
        await e.load(["M"])
        assert calls == ["daily"]
        await e.load(["news", "flow", "M"])
        assert sorted(calls) == ["daily", "filings", "intraday", "news"]
        assert measure("net5", e.b, e.extra, "") == 10
        assert set(e.context) >= {"news", "intraday"}
        assert [v["title"] for v in e.b["intelligence"]["events"].values()] == ["公告"]

    asyncio.run(run())
    assert {"M", "W", "news"} <= set(
        plan("五分钟的波动、资金连续流入吗？有公告吗？", dict(clarify="口径"))["topics"]
    )


@pytest.mark.parametrize(
    "quarter,old,source,expected",
    [
        (3, -14323432.29, "a", "0.2554188695"),
        (3, 0, "a", "0.1121845466"),
        (3, None, "a", None),
        (3, 10, "b", None),
        (1, None, "b", "0.1121845466"),
    ],
)
def test_core(quarter, old, source, expected):
    base = dict(
        currency="CNY",
        periodScope="cumulative",
        reportedDate="2024-10-30",
        revenue=200000,
        netIncome=500000,
        operatingCashFlow=20000,
    )

    async def call(name, p):
        rows = [
            dict(
                base,
                periodEnd="2024-09-30" if quarter == 3 else "2024-03-31",
                coreIncome=11218454.66,
                source="a",
            )
        ]
        if quarter == 3:
            rows.append(dict(base, periodEnd="2024-06-30", coreIncome=old, source=source))
        return dict(symbol=S, rows=rows, status="ok")

    e = Evidence(S, None, call)
    asyncio.run(e.load(["Q"]))
    book = Ledger(e.b, ["Q"], e.extra.__getitem__)
    book.add("Q", 1)
    if expected:
        assert measure("coreQ", e.b, e.extra, "") == Decimal(expected)
        assert expected in book.facts["Q"]
    else:
        with pytest.raises((KeyError, ValueError)):
            measure("coreQ", e.b, e.extra, "")
        if source == "a":
            assert "经营净现金" in book.facts["Q"]


@pytest.mark.parametrize(
    "state,run,name_ok",
    [
        ("completed", "r", True),
        ("completed", "r", False),
        ("running", "r", True),
        ("completed", "wrong", True),
    ],
)
def test_verified_rank(state, run, name_ok):
    async def call(name, p):
        if name == "quant.read_run":
            return dict(
                state=state,
                runId=run,
                kind="factor",
                objectName="动量",
                tested=dict(end="2025-12-01"),
            )
        if name == "market.instruments.search":
            if not name_ok:
                raise TimeoutError
            return dict(results=[dict(symbol=S, instrument=dict(symbol=S, name="徐工机械"))])
        return dict(
            columns=[dict(name=k) for k in ("symbol", "date", "rank")],
            total=1,
            rows=[[S, p["date"], 1]],
        )

    e = Evidence(S, "r", call)
    asyncio.run(e.load(["rank"]))
    if state == "completed" and run == "r":
        assert e.b["quant"]["state"] == "completed"
        book = Ledger(e.b, [], e.extra.__getitem__)
        book.add("rank", 1)
        assert ("徐工机械" in book.facts["rank"]) == name_ok
        assert "已完成" in book.facts["rank"]
    else:
        assert not e.b["quant"]
