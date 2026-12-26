import asyncio
from unittest.mock import AsyncMock

import pytest

from modules.agent.backend.stock422.evidence import Evidence
from modules.agent.backend.stock422.report_view import financial_report

S = "000001.SZ"
D = "2024-03-31"
T = 1711814400000000000


def packet():
    rows = [
        dict(
            metric="cn." + key + "_ytd",
            value=value,
            periodKind="YTD",
            scope="extension",
            knownAt=T + 1,
            periodEnd=T,
            currency="CNY",
            unit="CNY",
        )
        for key, value in (
            ("revenue", "100000000"),
            ("net_income", "-2000000"),
            ("core_income", "1000000"),
            ("ocf", "0"),
        )
    ]
    standard = [
        dict(
            metric="revenue_yoy",
            value="0.125",
            periodKind="FQ",
            scope="standard",
            knownAt=T + 1,
            periodEnd=T,
            currency=None,
            unit="ratio",
        )
    ]
    return dict(
        symbol=S,
        standard=standard,
        extensions=rows,
        periodEnd=D,
        reportedDate="2024-04-29",
        standardSource="eastmoney",
        summarySource="main",
        asOfNs=T + 2,
        checks=[dict(match=True)],
        issues=[],
        filingDateMode="strict",
    )


def report(view, enabled=True):
    legacy = dict(
        symbol=S,
        rows=[
            dict(
                periodScope="cumulative",
                reportedDate="2024-04-29",
                currency="CNY",
                periodEnd=D,
                source="main",
                revenue=100000000,
                operatingCashFlow=0,
                netIncome=-2000000,
                coreIncome=1000000,
            )
        ],
        status="cached",
    )
    call = AsyncMock(side_effect=[legacy, view])
    ev = Evidence(S, None, call)
    ev.today = "2024-05-01"
    result = asyncio.run(financial_report(ev, integrated=enabled))
    assert call.await_count == 1 + int(enabled)
    assert result["年初累计"]["profit"] == -0.02
    assert result["年初累计"]["cash"] == 0
    return result


def test_additions_do_not_change_legacy():
    old = report(None, False)
    new = report(packet())
    assert new["财报拆解"]["单季营收同比%"] == 12.5
    assert "单季归母同比%" not in new.pop("财报拆解")
    assert new == old


@pytest.mark.parametrize(
    "problem",
    [
        "timeout",
        "missing",
        "symbol",
        "period",
        "stale",
        "unit",
        "future",
        "conflict",
        "dup",
        "invalid",
        "changed",
        "ratio",
        "nan",
        "wrong_scope",
        "date",
    ],
)
def test_preserve_original_when_unsafe(problem):
    v = packet()
    r = v["standard"][0]
    if problem == "timeout":
        v = TimeoutError()
    elif problem == "missing":
        v = {}
    elif problem == "symbol":
        v["symbol"] = "600036.SH"
    elif problem == "period":
        v["periodEnd"] = "2023-12-31"
    elif problem == "stale":
        r["periodEnd"] -= 86400 * 10**9
    elif problem == "unit":
        r["unit"] = "CNY"
    elif problem == "future":
        r["knownAt"] = T + 3
    elif problem == "conflict":
        v["checks"][0]["match"] = False
    elif problem == "dup":
        v["standard"].append(r)
    elif problem == "invalid":
        v["issues"].append("missing_summary")
    elif problem == "changed":
        v["extensions"][0]["value"] = "100000099"
    elif problem == "ratio":
        r["periodKind"] = "YTD"
    elif problem == "nan":
        r["value"] = "NaN"
    elif problem == "wrong_scope":
        r["scope"] = "extension"
    elif problem == "date":
        v["reportedDate"] = "2024-04-30"
    got = report(v)
    assert "提示" in got and "财报拆解" not in got
