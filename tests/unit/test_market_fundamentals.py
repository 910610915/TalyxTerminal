import asyncio
from types import SimpleNamespace

import pytest

from modules.market.backend.fundamentals import (
    BACKUP,
    DATACENTER_URL,
    MAIN,
    Fundamentals,
    normalize,
)

S = "002261.SZ"
SEEN = 1767225600000


def record(**changes):
    return dict(
        {
            "SECUCODE": S,
            "REPORT_DATE": "2025-09-30",
            "NOTICE_DATE": "2025-10-31",
            "CURRENCY": "CNY",
            "TOTALOPERATEREVE": 202.15,
            "PARENTNETPROFIT": 15,
            "PARENTNETPROFITTZ": -2,
            "ROEJQ": 5.217,
            "NETCASH_OPERATE_PK": -55,
            "MGJYXJJE": -0.15,
            "KCFJCXSYJLR": 12,
            "TOTAL_ASSETS_PK": 100,
            "LIABILITY": 70,
            "TOTAL_EQUITY_PK": 30,
            "ZCFZL": 70,
        },
        **changes,
    )


def payload(*rows):
    return {"result": {"data": list(rows)}}


def board(fetch):
    return SimpleNamespace(
        _source_enabled=lambda _: True,
        _can_refresh=lambda _: True,
        fin_summary_url=DATACENTER_URL,
        _dc_json=fetch,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"NOTICE_DATE": None},
        {"NOTICE_DATE": "2025-09-01"},
        {"UPDATE_DATE": "2026-02-01"},
        {"REPORT_DATE": "2025-08-31"},
        {"PARENTNETPROFIT": "nan"},
        {"TOTALOPERATEREVE": "--"},
        {"SECUCODE": "000710.SZ"},
        {"SECURITY_CODE": "000710"},
        {"REPORT_TYPE": "单季"},
        {"CURRENCY": "USD"},
        {"CURRENCY": None},
        {"SECUCODE": None},
    ],
)
def test_bad_statement(changes):
    assert not normalize(S, MAIN, payload(record(**changes)), SEEN)[0]


def test_comparable_growth_and_gaps():
    prior = record(
        REPORT_DATE="2024-09-30",
        NOTICE_DATE="2024-10-31",
        PARENTNETPROFIT=-10,
        TOTALOPERATEREVE=0,
        KCFJCXSYJLR=None,
    )
    rows, _ = normalize(S, MAIN, payload(prior, record(), record()), SEEN)
    assert len(rows) == 2
    assert rows[0]["netIncomeYoY"] == 250 and rows[0]["vendorNetIncomeYoY"] == -2
    assert rows[0]["revenueYoY"] is None and rows[0]["coreIncomeYoY"] is None
    assert rows[1]["comparisonPeriod"] is None and rows[1]["revenue"] == 0
    assert normalize(S, MAIN, payload(record(), record(ROEJQ=12)), SEEN)[0] == []
    rows, issues = normalize(S, MAIN, payload(record(LIABILITY=55)), SEEN)
    assert issues == ["unbalanced"] and rows[0]["assets"] is None and rows[0]["netIncome"] == 15


def test_cold_fallback_and_cached_outage(tmp_path):
    async def run():
        now = [SEEN]

        async def fetch(params, timeout):
            if params["reportName"] == MAIN:
                return {"code": 9501}
            if now[0] != SEEN:
                raise OSError
            return payload(
                dict(
                    SECUCODE=S,
                    REPORTDATE="2025-09-30",
                    NOTICE_DATE="2025-10-31",
                    TOTAL_OPERATE_INCOME=100,
                    PARENT_NETPROFIT=12,
                    MGJYXJJE=2,
                    WEIGHTAVG_ROE=7,
                )
            )

        service = Fundamentals(tmp_path, board(fetch), lambda: now[0])
        result = await service.read(S)
        assert result["status"] == "partial" and result["rows"][0]["source"] == BACKUP
        assert result["rows"][0]["operatingCashFlow"] is None
        assert result["rows"][0]["operatingCashFlowPerShare"] == 2
        now[0] += 61000
        assert (await service.read(S))["status"] == "stale"
        assert (await service.read("000710.SZ"))["status"] == "missing"
        with pytest.raises(ValueError):
            await service.read(S, "2025-12-01")

    asyncio.run(run())


def test_failover_preserves_equal_date_main_and_recovery(tmp_path):
    async def run():
        now, fail = [SEEN], [False]

        async def fetch(params, timeout):
            if params["reportName"] == MAIN:
                if fail[0]:
                    raise TimeoutError
                return payload(record())
            return payload(
                dict(
                    SECUCODE=S,
                    REPORTDATE="2025-09-30",
                    NOTICE_DATE="2025-10-31",
                    TOTAL_OPERATE_INCOME=202.15,
                    PARENT_NETPROFIT=15,
                )
            )

        service = Fundamentals(tmp_path, board(fetch), lambda: now[0])
        await service.read(S)
        now[0] += service.ttl_ms + 1
        fail[0] = True
        result = await service.read(S)
        assert "retained_version" in result["issues"]
        assert result["rows"][0]["operatingCashFlow"] == -55
        fail[0] = False
        now[0] += 61000
        assert (await service.read(S))["status"] == "ok"
        assert len(service.archive([S])["rows"]) == 1

    asyncio.run(run())


def test_pinned_archive_pagination(tmp_path):
    service = Fundamentals(tmp_path, board(None))
    rows, _ = normalize(S, MAIN, payload(record()), SEEN)
    service.save(S, [dict(rows[0], revenue=x) for x in range(501)], SEEN)
    first = service.archive([S])
    assert len(first["rows"]) == 500
    service.save(S, [dict(rows[0], revenue=501)], SEEN + 1)
    last = service.archive([S], first["nextCursor"], first["through"])
    assert last["nextCursor"] is None and len(last["rows"]) == 1
    assert last["rows"][0]["row"]["revenue"] == 500
