"""Integration boundary for the A-share read model. Never access a user store."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from modules.market.backend.fundamental_view import read_view
from modules.market.backend.fundamentals import BACKUP, MAIN, Fundamentals
from modules.market.backend.public_inputs import FundamentalViewQuery
from modules.market.backend.public_results import FundamentalView
from tests.integration.test_d1_fundamentals_parity import (
    Market,
    _std_29_rows,
    _utc_ns,
    _write_daily_bars,
    _write_financials_doc,
    _write_shares_doc,
)

S = "600036.SH"
T = _utc_ns("2024-05-01")
END = _utc_ns("2024-03-31")


def summary(period="2024-03-31", notice="2024-04-30", **fields):
    return {
        "periodEnd": period,
        "reportedDate": notice,
        "periodScope": "cumulative",
        "source": MAIN,
        "currency": "CNY",
        "updatedDate": None,
        "coreIncome": -5,
        "debtRatio": 42.2,
        "revenue": 100,
        "netIncome": 5,
        "currentRatio": 1.2,
        "roe": -3.1,
        **fields,
    }


def fake(tmp_path, rows=(), mode="strict"):
    archive = Fundamentals(tmp_path, None)
    research = AsyncMock(
        return_value=dict(
            coverage=[dict(filingDateMode=mode, sourceId="mock", pointInTime=mode == "strict")],
            rows=rows,
        )
    )
    identity = SimpleNamespace(
        find_code=Mock(return_value="i"),
        record=Mock(
            return_value=dict(
                symbol=S, venueId="CN", assetClass="equity", currency="CNY", instrumentId="i"
            )
        ),
    )
    return SimpleNamespace(
        identity=identity, fundamentals=archive, research=SimpleNamespace(read=research)
    )


def metric(**changes):
    return dict(
        dict(
            metric="revenue_q",
            periodKind="FQ",
            unit="CNY",
            currency="CNY",
            knownAt=str(T),
            periodEnd=str(END),
            revision=0,
            scope="standard",
            value="100",
            instrumentId="i",
            _sourceId="mock",
        ),
        **changes,
    )


async def run(market, **kwargs):
    value = await read_view(market, FundamentalViewQuery(symbol=S, **kwargs))
    return FundamentalView.model_validate(value).model_dump()


def ext(result):
    return {r["metric"]: float(r["value"]) for r in result["extensions"]}


def test_two_clocks_revisions_and_units(tmp_path):
    m = fake(tmp_path, [metric(), metric(knownAt=str(T + 1), value="120", revision=1)])
    m.fundamentals.save(S, [summary()], T // 10**6)
    m.fundamentals.save(S, [summary(revenue=120, coreIncome=0)], T // 10**6 + 1)
    m.fundamentals.read = AsyncMock(side_effect=AssertionError("live access"))

    def at(s):
        return asyncio.run(run(m, asOf=s))

    before = at("2024-04-30T23:59:59.999999999Z")
    assert before["standard"] == before["extensions"] == []
    current = at("2024-05-01T08:00:00+08:00")
    assert current["standard"][0]["value"] == "100"
    fields = ext(current)
    assert fields["cn.debt_to_assets_mrq"] == 0.422
    assert fields["cn.weighted_roe_ytd"] == -0.031
    assert fields["cn.current_ratio_mrq"] == 1.2
    assert fields["cn.core_income_q"] == -5
    later = at("2024-05-01T00:00:00.000000001Z")
    assert later["standard"][0]["value"] == "120" and "disagreement:revenue_q" in later["issues"]
    assert ext(later)["cn.revenue_ytd"] == 100
    corrected = at("2024-05-01T00:00:00.001Z")
    assert ext(corrected)["cn.core_income_q"] == 0
    assert corrected["checks"][0]["match"]
    assert all(call.args[0]["fill"] == "none" for call in m.research.read.await_args_list)
    m.fundamentals.read.assert_not_awaited()


def test_lagged_source_requires_explicit_historical_opt_in(tmp_path):
    m = fake(tmp_path, [metric()], "statutory_lag")
    when = "2024-06-01T00:00:00Z"
    assert not asyncio.run(run(m, asOf=when))["standard"]
    assert asyncio.run(run(m, asOf=when, pitMode="statutory_lag"))["standard"]
    with pytest.raises(ValidationError):
        FundamentalViewQuery(symbol=S, asOf=when, fill="await")
    with pytest.raises(ValidationError):
        FundamentalViewQuery(symbol=S, asOf="2024-06-01T00:00:00")
    with pytest.raises(ValueError):
        asyncio.run(run(m, asOf="2099-12-31T00:00:00Z"))


@pytest.mark.parametrize(
    "bad",
    [
        dict(unit="CNY/shares"),
        dict(currency="USD"),
        dict(periodKind="YTD"),
        dict(instrumentId="other"),
        dict(_sourceId="other"),
        dict(value="nan"),
    ],
)
def test_quarantine_invalid_fields(tmp_path, bad):
    m = fake(tmp_path, [metric(**bad)])
    m.fundamentals.save(S, [summary()], T // 10**6)
    v = asyncio.run(run(m))
    assert v["extensions"] and not v["standard"] and not v["checks"]
    assert "missing_standard" in v["issues"]


def test_do_not_splice_sources_or_periods(tmp_path):
    m = fake(tmp_path, [metric()])
    m.fundamentals.save(
        S,
        [
            summary(),
            summary(
                "2024-06-30", "2024-08-10", source=BACKUP, revenue=250, coreIncome=None, assets=None
            ),
        ],
        _utc_ns("2024-08-11") // 10**6,
    )
    latest = asyncio.run(run(m))
    assert latest["periodEnd"] == "2024-06-30" and not latest["standard"]
    assert "cn.revenue_q" not in ext(latest) and "cn.core_income_ytd" not in ext(latest)
    assert asyncio.run(run(m, periodEnd="2024-03-31"))["checks"][0]["match"]
    assert not asyncio.run(run(m, periodEnd="2023-03-31"))["extensions"]


def test_independent_failures_and_cancellation(tmp_path):
    m = fake(tmp_path, [metric()])
    m.fundamentals.read = AsyncMock(side_effect=TimeoutError)
    v = asyncio.run(run(m, fill="await"))
    assert v["standard"] and "summary_unavailable" in v["issues"]
    m.research.read.side_effect = OSError()
    m.fundamentals.save(S, [summary()], T // 10**6)
    v = asyncio.run(run(m))
    assert v["extensions"] and "standard_unavailable" in v["issues"]
    v = asyncio.run(run(m, fill="await"))
    assert not v["standard"] and not v["extensions"]
    m.research.read.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(m))


def test_native_engine_completed_close_and_valuation(tmp_path):
    async def scenario():
        m = Market(None, tmp_path / "cn", sources=[])
        await m.start(load_catalogs=False)
        try:
            iid = m.identity.upsert_listings(
                "CN",
                [
                    dict(
                        code=S,
                        name=S,
                        assetClass="equity",
                        currency="CNY",
                        calendarId="XSHG",
                        codeFrom=str(_utc_ns("2020-01-01")),
                    )
                ],
                source="test",
            )[0]
            rows = _std_29_rows(period_end_ns=END, known_at_ns=T, currency="CNY")
            _write_financials_doc(m, iid, "fixture", rows, functional_currency="CNY")
            _write_shares_doc(
                m,
                iid,
                "fixture",
                [dict(date=str(END), shares="100000000", kind="total", knownAt=str(T))],
            )
            _write_daily_bars(m, iid, "XSHG", [("2024-05-06", 10.0), ("2024-05-07", 13.0)])
            m.merged.rebuild()
            for hour, price in [(10, 10), (16, 13)]:
                v = await run(m, asOf=f"2024-05-07T{hour}:00:00+08:00", includeValuation=True)
                assert len(v["standard"]) == 29, v["issues"]
                val = v["valuation"]
                assert val and val["close"] == price, v["issues"]
                assert len(val["values"]) == 8
                assert val["values"]["market_cap"] == price * 100000000
                assert int(val["closeTime"]) <= int(v["asOfNs"])
        finally:
            await m.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "wire,result", [("2350065962150", "native_precision"), ("2350065962158", "conflict")]
)
def test_native_precision_does_not_hide_other_trillion_yuan_differences(tmp_path, wire, result):
    m = fake(tmp_path, [metric(metric="total_assets_mrq", periodKind="MRQ", value=wire)])
    m.fundamentals.save(S, [summary(assets=2350065962154.23, liabilities=1)], T // 10**6)
    v = asyncio.run(run(m))
    assert v["checks"][0]["result"] == result
    assert v["checks"][0]["match"] == (result != "conflict")
    assert v["extensions"] and v["standard"][0]["value"] == wire


def test_ytd_fq_ttm_and_disclosure_gap(tmp_path):
    m = fake(tmp_path)
    t = _utc_ns("2025-05-01") // 10**6
    m.fundamentals.save(
        S,
        [
            summary(coreIncome=13),
            summary("2024-12-31", "2025-03-29", coreIncome=80),
            summary("2025-03-31", "2025-04-29", coreIncome=19),
        ],
        t,
    )
    v = asyncio.run(run(m))
    fields = ext(v)
    assert fields["cn.core_income_q"] == 19 and fields["cn.core_income_ttm"] == 86
    assert "cn.core_income_q" not in ext(asyncio.run(run(m, periodEnd="2024-12-31")))
    m.fundamentals.save(S, [summary(coreIncome=17, updatedDate="2025-05-02")], t + 86400000)
    corrected = asyncio.run(run(m))
    assert ext(corrected)["cn.core_income_ttm"] == 82
    assert ext(asyncio.run(run(m, asOf="2025-05-01T23:59:59Z")))["cn.core_income_ttm"] == 86


def test_missing_identity_never_calls_other_security(tmp_path):
    m = fake(tmp_path)
    m.identity.find_code.return_value = None
    result = asyncio.run(run(m, includeValuation=True))
    assert "missing_identity" in result["issues"]
    assert result["valuation"] is None and not result["standard"]
    m.research.read.assert_not_awaited()


def test_cached_archive_and_current_call_are_separate(tmp_path):
    m = fake(tmp_path, [metric()])
    m.fundamentals.read = AsyncMock(
        return_value=dict(
            status="stale",
            issues=["offline"],
            rows=[summary(availableAt=T // 10**6, assets=None, liabilities=None)],
        )
    )
    v = asyncio.run(run(m, fill="await"))
    assert v["summaryStatus"] == "stale" and v["standard"]
    assert {"summary:offline", "summary_balance_missing"} <= set(v["issues"])
    assert m.research.read.await_args.args[0]["fill"] == "await"
    assert not asyncio.run(run(m))["extensions"]
    m.fundamentals.read.assert_awaited_once_with(S)
