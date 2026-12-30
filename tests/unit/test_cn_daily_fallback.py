"""Fork: daily bar failover is an atomic, source-labelled replacement."""
import asyncio
from types import SimpleNamespace

import pytest

from modules.market.backend.common import MarketError
from modules.market.backend.intelligence import Intelligence
from modules.market.backend.sources.baostock import BaostockClient, day_ns
from tests.fixtures.market.replay import BaostockReplay
from tests.unit.test_market_cn import open_cn, read, series, stock


def test_refusal_survives_restart_and_rejects_parallel_sessions(tmp_path, monkeypatch):
    attempts = []

    def login():
        attempts.append(1)
        return SimpleNamespace(error_code="10001011", error_msg="黑名单用户，请与管理员联系")

    monkeypatch.setattr(BaostockClient, "_prepare", lambda self: SimpleNamespace(login=login))
    one, two = (BaostockClient(root=tmp_path) for _ in range(2))
    try:
        one._lease.acquire()
        with pytest.raises(MarketError) as busy:
            two._run("query_stock_basic", ())
        assert busy.value.code == "source_unavailable" and not attempts
        one._lease.release()
        for client in (one, one, two):
            with pytest.raises(MarketError) as denied:
                client._run("query_stock_basic", ())
            assert denied.value.code == "forbidden" and denied.value.problem()["retryAt"]
        assert attempts == [1]
    finally:
        one.close()
        two.close()


@pytest.mark.parametrize("failure", ["forbidden", "source_unavailable", "network_unreachable"])
def test_daily_failover_reuses_raw_sina_and_adjusts_separately(tmp_path, monkeypatch, failure):
    BaostockReplay(monkeypatch, "cn")
    calls = []

    async def scenario():
        m = await open_cn(tmp_path, allow_sina=True)
        try:
            rec = await stock(m, "600519.SH")
            async def blocked(*args, **kw):
                raise MarketError(failure, "blocked", source_id="baostock")

            async def backup(url, params):
                calls.append(params["symbol"])
                return [dict(day="2024-06-18", open=15, close=16, high=17, low=14, volume=1200)]

            async def actions(*args, **kw):
                from modules.market.backend.sources.base import History
                from modules.market.backend import bars
                ret = History(bars.empty(("time",)))
                ret.extra["actions"] = []
                return ret

            monkeypatch.setattr(m.registry.entry("baostock").source, "history", blocked)
            monkeypatch.setattr(m.registry.entry("sina").source, "_paced_json", backup)
            monkeypatch.setattr(m.registry.entry("yfinance").source, "history", actions)
            for _ in range(2):
                page = await read(m, rec, "2024-06-17", "2024-06-19")
                assert page["source"]["sourceId"] == "sina"
                assert page["columns"]["time"] == [str(day_ns("2024-06-18"))]
                assert float(page["columns"]["close"][0]) == 16
                assert not page["fill"]["problem"]
            assert calls == ["sh600519"]
        finally:
            await m.close()

    asyncio.run(scenario())


def test_disabled_backup_and_explicit_source_and_cached_refusal(tmp_path, monkeypatch):
    BaostockReplay(monkeypatch, "cn")

    async def scenario():
        m = await open_cn(tmp_path, allow_sina=True)
        try:
            rec = await stock(m, "600519.SH")
            calls = []
            async def blocked(*args, **kw):
                calls.append("blocked")
                raise MarketError("forbidden", "blocked", source_id="baostock")

            async def ok(url, params):
                calls.append("backup")
                return [dict(day="2024-06-18", open=15, close=16, high=17, low=14, volume=1200)]

            monkeypatch.setattr(m.registry.entry("baostock").source, "history", blocked)
            monkeypatch.setattr(m.registry.entry("sina").source, "_paced_json", ok)
            req = dict(instrument=rec, series=series(rec, "raw"), fill="await",
                       start=str(day_ns("2024-06-18")), end=str(day_ns("2024-06-19")))
            for mode in ("pinned", "disabled", "auto"):
                m.registry.set_enabled("sina", mode != "disabled")
                try:
                    out = await m.data.read({**req, **({"source": "baostock"} if mode == "pinned" else {})})
                except MarketError as exc:
                    assert mode != "auto" and exc.code == "forbidden"
                else:
                    assert bool(out["columns"]["time"]) == (mode == "auto")
                assert ("backup" in calls) == (mode == "auto")
            assert calls == ["blocked", "backup"]
        finally:
            await m.close()

    asyncio.run(scenario())


def test_sector_ranking_retains_native_id(tmp_path):
    async def fetch(*args, **kwargs):
        return {"data": {"diff": [dict(f12="BK1234", f14="氨纶", f3=1.2, f62=0, f104=2, f105=0)]}}
    info = Intelligence(tmp_path, SimpleNamespace(json=fetch))
    rows = asyncio.run(info.fetch("market", "sectors"))
    assert rows[0]["boardCode"] == "BK1234" and "symbol" not in rows[0]



@pytest.mark.parametrize("backup_day", ["2024-06-18", None])
def test_incomplete_backup_does_not_replace_cached_baostock(tmp_path, monkeypatch, backup_day):
    from modules.market.backend.sources.base import History
    from modules.market.backend.sources.sina import parse_sina_daily

    BaostockReplay(monkeypatch, "cn")

    def bar(day):
        return dict(day=day, open=17, high=19, low=16, close=18, volume=900)

    async def scenario():
        m = await open_cn(tmp_path, allow_sina=True)
        try:
            rec = await stock(m, "600519.SH")
            source = m.registry.entry("baostock").source

            async def initial(*args, **kwargs):
                return History(parse_sina_daily([bar("2024-06-17")]))

            async def refused(*args, **kwargs):
                raise MarketError("forbidden", "blocked", source_id="baostock")

            async def backup(url, params):
                return [] if backup_day is None else [bar(backup_day)]

            monkeypatch.setattr(source, "history", initial)
            req = dict(instrument=rec, series=series(rec, "raw"), fill="await",
                       start=str(day_ns("2024-06-17")), end=str(day_ns("2024-06-18")))
            first = await m.data.read(req)
            assert first["source"]["sourceId"] == "baostock"
            monkeypatch.setattr(source, "history", refused)
            monkeypatch.setattr(m.registry.entry("sina").source, "_paced_json", backup)
            req["end"] = str(day_ns("2024-06-19"))
            try:
                await m.data.read(req)
            except MarketError as exc:
                assert exc.code == "forbidden"
            stored = await m.data.read(dict(req, fill="none"))
            assert stored["source"]["sourceId"] == "baostock"
            assert stored["columns"]["time"] == [str(day_ns("2024-06-17"))]
        finally:
            await m.close()

    asyncio.run(scenario())
