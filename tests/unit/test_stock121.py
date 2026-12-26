import asyncio
from unittest.mock import AsyncMock
import pytest
from modules.agent.backend.stock422.integration import analyze
from modules.agent.backend.stock422.direct import direct
from modules.agent.backend.stock422.evidence import Evidence
from modules.agent.backend.stock422.verified import review_answer
from tests.unit.test_agent_report_view import packet, S, D


def summary():
    return dict(
        symbol=S,
        status="ok",
        rows=[
            dict(
                currency="CNY",
                periodScope="cumulative",
                source="main",
                reportedDate="2024-04-29",
                periodEnd=D,
                netIncome=-2000000,
                coreIncome=1000000,
                operatingCashFlow=0,
                revenue=100000000,
            )
        ],
    )


@pytest.mark.parametrize("fault", [None, "timeout", "wrong", "conflict"])
def test_view_enrichment_or_safe_summary(fault):
    view = packet()
    if fault == "wrong":
        view["symbol"] = "000002.SZ"
    if fault == "conflict":
        view["checks"][0]["match"] = False
    api = AsyncMock(side_effect=[summary(), TimeoutError() if fault == "timeout" else view])
    ask = AsyncMock(return_value={"answer": "累计归母净利润为2.00亿元。"})
    q = S + "，查2024年一季报，只输出累计归母净利润，保留两位。"
    assert direct(q) == dict(symbol=S)
    result = asyncio.run(analyze(q, S, None, api, ask))
    assert result["answer"] == "累计归母净利润为-0.02亿元。"
    assert result["verification"]["verified"]
    assert ("financialDetails" in result) == (fault is None)
    assert [c.args[0] for c in api.await_args_list] == [
        "market.read_fundamentals",
        "market.read_fundamental_view",
    ]
    assert api.await_args_list[-1].args[1]["periodEnd"] == D


def test_year_and_replay():
    assert not direct(S + "，截至2024年6月当时已知的财报")
    api = AsyncMock(side_effect=[summary(), packet()])
    ask = AsyncMock()
    result = asyncio.run(analyze(S + "，查2023年一季报，只输出累计归母净利润。", S, None, api, ask))
    assert result.get("fallback") and not ask.called


def test_no_financial_request_for_quotes():
    api = AsyncMock(
        return_value=dict(
            symbol=S,
            asOf=1711956600000,
            price=9.9,
            prevClose=10,
            source="test",
            tracked=False,
            alertTimes=[],
        )
    )
    e = Evidence(S, None, api)
    asyncio.run(e.load(["day"]))
    assert api.await_count == 1 and api.await_args.args[0] == "market.read_monitor_snapshot"
    e.b["monitor"]["label"] = "盘中最新价"
    t = "收盘价为10元。"
    assert review_answer("查看收盘价", e, t)[0] == t


@pytest.mark.parametrize("quote, expected", [("2024-04-12", "corrected"), ("2024-04-11", "needs_review"), (None, "needs_review")])
def test_weekend_ordinal_matches_real_quote_or_preserves_draft(quote, expected):
    from datetime import datetime
    from modules.agent.backend.stock422.verified import short_answer

    def stamp(day):
        return int(datetime.fromisoformat(day + "T15:00:00+08:00").timestamp() * 1000)

    async def api(name, params):
        if name == "market.read_monitor_snapshot":
            if not quote:
                raise TimeoutError()
            return dict(symbol=S, asOf=stamp(quote), price=10, prevClose=9.9,
                        source="test", tracked=False, alertTimes=[])
        assert name == "market.read_intelligence_page"
        days = [f"2024-04-{i:02d}" for i in range(8, 13)]
        return dict(symbol=S, kind="daily", source="新浪财经 · 主力口径", rows=[
            dict(title=day, at=stamp(day), amount=(-41000 if day == days[-2] else 75000))
            for day in days
        ])

    e = Evidence(S, None, api)
    e.today = e.b["monitor"]["day"] = "2024-04-14"
    question = S + "，从新浪最近五日的资金表中取倒数第二个有数日，只输出当日主力净额，保留两位。"
    draft = "当日主力净额为7.50万元。"
    ask = AsyncMock(return_value={"answer": draft})
    result = asyncio.run(short_answer(question, e, "M", ask))
    text, audit = review_answer(question, e, result["text"])
    assert audit["status"] == expected, audit
    if expected == "corrected":
        assert audit["binding"]["period"] == "2024-04-11"
        assert "-4.10万元" in text
    else:
        assert text == draft


@pytest.mark.parametrize("source,provider,accept", [
    ("新浪财经 · 主力口径", "新浪财经 · 主力口径", True),
    ("东方财富", "东方财富", False), ("新浪财经", "东方财富", False),
    ("", None, False),
])
def test_named_daily_source_before_model(source, provider, accept):
    from datetime import datetime

    def stamp(day):
        return int(datetime.fromisoformat(day + "T15:00:00+08:00").timestamp() * 1000)

    async def api(name, params):
        if name == "market.read_monitor_snapshot":
            return dict(symbol=S, asOf=stamp("2024-04-12"), price=10, prevClose=9.9,
                        source="test", tracked=False, alertTimes=[])
        assert name == "market.read_intelligence_page"
        days = [f"2024-04-{i:02d}" for i in range(8, 13)]
        return dict(symbol=S, kind="daily", source=source, rows=[
            dict(title=day, at=stamp(day), amount=-41000, provider=provider) for day in days
        ])

    q = S + "，从新浪最近五日的资金表中取倒数第二个有数日，只输出当日主力净额，保留两位。"
    ask = AsyncMock(return_value={"answer": "当日主力净额为-4.10万元。"})
    answer = asyncio.run(analyze(q, S, None, api, ask))
    assert ask.called == accept
    assert not answer.get("fallback")
    if accept:
        assert answer["verification"]["period"] == "2024-04-11"
        assert answer["verification"]["status"] == "unchanged"
    else:
        assert "未取得可核验的新浪" in answer["answer"]
        assert "4.10" not in answer["answer"]
        assert answer["verification"]["status"] == "needs_review"
