import asyncio
from datetime import datetime
from types import SimpleNamespace

from modules.market.backend import fuyao_live
from modules.market.backend.fuyao import Context, safe
from modules.market.backend.intelligence import Intelligence
from modules.market.backend.intelligence_page import read_page
from modules.market.backend.public_inputs import IntelligencePageQuery


def instant(hm):
    return int(datetime.fromisoformat("2026-12-17T" + hm + "+08:00").timestamp() * 1000)


def test_context_visibility_and_symbol():
    c = Context()
    c.add(
        "hour",
        dict(
            timestamp=instant("10:00"),
            item=[dict(thscode="000710.SZ", name="贝瑞基因", rank=1, heat="1345601")],
        ),
        instant("10:02"),
    )
    assert not c.stock("000710.SZ", instant("10:01"))
    assert not c.stock("000425.SZ", instant("10:03"))
    row = c.stock("000710.SZ", instant("10:03"))[0]
    assert row["availableAt"] == instant("10:02") and "1345601" in row["title"]
    assert not c.stock("000710.SZ", instant("10:07"))


def test_unmatched_keywords_are_not_membership():
    c = Context()
    t = instant("10:21")
    for k, item in [
        ("cn_concept", dict(thscode="885578.TI", name="基因测序")),
        ("indices", dict(thscode="885578.TI", price_change_ratio_pct=0.56)),
        (
            "reasons",
            dict(
                thscode="000710.SZ",
                stock_name="贝瑞基因",
                keyword_list=["基因测序"],
                tag_name="大涨",
                analysis_content="相关解读",
            ),
        ),
    ]:
        c.add(k, dict(timestamp=t, item=[item]), t)
    assert len(c.stock("000710.SZ", t)) == 1
    c.add("m885578", dict(timestamp=t, item=[dict(thscode="000710.SZ", name="贝瑞基因")]), t + 1000)
    assert len(c.stock("000710.SZ", t)) == 1
    assert len(c.stock("000710.SZ", t + 1000)) == 2


def test_conflict_missing_count_and_page(tmp_path, monkeypatch):
    monkeypatch.setattr("modules.market.backend.intelligence.now_ms", lambda: instant("10:20"))
    c = Context()
    t = instant("10:15")
    stock = dict(thscode="000710.SZ", name="贝瑞基因")
    c.add("up", dict(timestamp=t, item=[dict(stock, continue_day_text="首板")]), t)
    assert "开板次数未提供" in c.stock("000710.SZ", t)[0]["title"]
    info = Intelligence(tmp_path, None, fuyao=c)
    page = asyncio.run(
        read_page(
            info,
            IntelligencePageQuery(
                symbol="000710.SZ", kind="market_context", asOf="2026-12-17T10:15:00+08:00"
            ),
        )
    )
    assert page["total"] == 1
    c.add("burst", dict(timestamp=t, item=[stock]), t + 1)
    assert not c.stock("000710.SZ", t + 1)


def test_single_flight_and_failure(monkeypatch):
    calls = []

    async def bad(*args, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(args)
        raise TimeoutError

    async def secret(k):
        assert k == fuyao_live.SECRET
        return "fixture"

    async def run():
        svc = fuyao_live.Live(
            SimpleNamespace(
                secret_get=secret, egress=SimpleNamespace(json=bad), track_task=lambda t: t
            )
        )
        a = svc.kick()
        assert svc.kick() is a
        await a
        assert calls and svc.failed and svc.kick() is None
        assert safe(SimpleNamespace(fuyao=svc), "000710.SZ", instant("10:15"), "stock") == []

    monkeypatch.setattr(fuyao_live, "clock", lambda: instant("10:15"))
    asyncio.run(run())


def test_partial_ranking_cache_still_waits_for_board(monkeypatch):
    t = instant("10:16")
    monkeypatch.setattr(fuyao_live, "clock", lambda: t)

    async def run():
        svc = fuyao_live.Live(None)
        svc.add("hour", dict(timestamp=t, item=[]), t)

        async def remaining():
            await asyncio.sleep(0)
            svc.add("burst", dict(timestamp=t, item=[]), t)

        task = asyncio.create_task(remaining())
        await svc.ready(task)
        assert task.done() and svc.get("burst", t)

    asyncio.run(run())


def test_daily_cache_and_fast_lane(tmp_path, monkeypatch):
    from modules.market.backend import fuyao_cache

    t = instant("10:15")
    a, b = "881101.TI", "885540.TI"

    def data(items):
        return dict(timestamp=t, item=items)

    path = tmp_path / "fuyao-boards.sqlite"
    fuyao_cache.store(
        path,
        [
            ("industry", t, data([dict(thscode=a, name="甲")])),
            ("cn_concept", t, data([dict(thscode=b, name="乙")])),
            (
                "m885540",
                t,
                data(
                    [
                        dict(thscode="000710.SZ", name="贝瑞基因"),
                        dict(thscode="834683.NQ", name="爹地宝贝"),
                    ]
                ),
            ),
        ],
    )
    c = fuyao_cache.restore(path, t)
    assert not fuyao_cache.restore(path, t + 86400000).history
    assert not fuyao_cache.restore(path, t - 1).history
    c.add("indices", data([dict(thscode=x, price_change_ratio_pct=1) for x in (a, b)]), t)
    assert not c.stock("834683.BJ", t)
    c.add_fast(
        dict(timestamp=t + 180000, item=[dict(thscode=b, price_change_ratio_pct=4)]), t + 181000
    )
    assert c.stock("000710.SZ", t + 180500)[0]["percent"] == 1
    rows = c.sections(None, t + 181000)[0]["rows"]
    assert [(r["title"], r["percent"]) for r in rows] == [("乙", 4), ("甲", 1)]
    assert c.stock("000710.SZ", t + 181000)[0]["availableAt"] == t + 181000
    assert not c.sections(None, t + 400000)


def test_full_coverage_priority_and_restart(tmp_path, monkeypatch):
    now = [instant("10:15")]
    monkeypatch.setattr(fuyao_live, "clock", lambda: now[0])
    ids = [f"{881100 + i}.TI" for i in range(60)]
    calls = []

    async def fake(_, url, params, **kwargs):
        calls.append((url, params))
        if "catalog" in url:
            rows = [
                dict(thscode=x, name=x)
                for x in (ids[:20] if params["tag"] == "industry" else ids[20:])
            ]
        elif "prices" in url:
            rows = [
                dict(thscode=x, price_change_ratio_pct=i)
                for i, x in enumerate(params["thscodes"].split(","))
            ]
        elif "constituents" in url:
            rows = [
                dict(
                    thscode="000710.SZ" if params["thscode"] == ids[0] else "000425.SZ", name="测试"
                )
            ]
        else:
            rows = []
        return dict(code=0, data=dict(item=rows, timestamp=now[0]))

    async def secret(_):
        return "test"

    async def run():
        market = SimpleNamespace(
            root=tmp_path,
            track_task=lambda t: t,
            egress=SimpleNamespace(json=fake),
            secret_get=secret,
        )
        svc = fuyao_live.Live(market)
        svc.batch = 27
        await svc.kick(["000710.SZ"])
        await svc.loader
        assert svc.coverage() == (60, 60)
        assert len(svc.sections(None, now[0])[0]["rows"]) == 60
        assert len(svc.stock("000425.SZ", now[0])) == 59
        calls.clear()
        now[0] += 61000
        await svc.kick(["000710.SZ"])
        quotes = [p["thscodes"].split(",") for u, p in calls if "prices" in u]
        assert len(quotes) == 1 and len(quotes[0]) == 21 and ids[0] in quotes[0]
        now[0] += 180000
        calls.clear()
        await svc.kick()
        assert sum(len(p["thscodes"].split(",")) for u, p in calls if "prices" in u) == 60
        svc2 = fuyao_live.Live(market)
        calls.clear()
        await svc2.kick()
        assert svc2.coverage() == (60, 60)
        assert not any("constituents" in u or "catalog" in u for u, p in calls)

    async def no_wait(_):
        return

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    asyncio.run(run())


def test_rate_limit_pauses_collection(monkeypatch):
    now = instant("10:15")
    monkeypatch.setattr(fuyao_live, "clock", lambda: now)
    calls = []

    async def limited(*args, **kwargs):
        calls.append(1)
        return dict(code=4001)

    async def secret(_):
        return "test"

    async def run():
        svc = fuyao_live.Live(
            SimpleNamespace(
                track_task=lambda t: t, egress=SimpleNamespace(json=limited), secret_get=secret
            )
        )
        await svc.kick()
        assert len(calls) == 1 and svc.blocked >= now + 60000 and svc.kick() is None
        assert svc.stock("000710.SZ", now) == []

    asyncio.run(run())


def test_membership_does_not_require_quote():
    c = Context()
    t = instant("10:10")
    c.add("industry", dict(timestamp=t, item=[dict(thscode="881101.TI", name="测试行业")]), t)
    c.add("m881101", dict(timestamp=t, item=[dict(thscode="000425.SZ", name="测试")]), t + 1000)
    assert not c.stock("000425.SZ", t)
    r = c.stock("000425.SZ", t + 1000)[0]
    assert "行情暂缺" in r["title"] and "percent" not in r and r["availableAt"] == t + 1000
    assert not c.stock("000425.SZ", t + 86400000)


def test_paged_agent_membership_and_duplicates():
    from modules.agent.backend.stock422.evidence import Evidence

    n = 68

    async def call(name, q):
        assert name == "market.read_intelligence_page" and q["limit"] == 24
        start = int(q.get("cursor", 0))
        rows = [
            dict(
                title=f"行业概念 · 板块{i} · 行情暂缺",
                at=1700000000000,
                availableAt=1700000000000,
                provider="test",
            )
            for i in range(start, min(start + 24, n))
        ]
        return dict(
            kind="market_context",
            symbol=q["symbol"],
            rows=rows,
            nextCursor=str(start + 24) if start + 24 < n else None,
        )

    e = Evidence("000425.SZ", None, call, market_context=True)
    asyncio.run(e.load(["market_context"]))
    assert len(e.b["intelligence"]["market_context"]) == n


def test_agent_market_context_failure_is_visible_without_partial_evidence():
    from modules.agent.backend.stock422.evidence import Evidence

    async def call(name, q):
        if q.get("cursor"):
            raise RuntimeError("sensitive provider detail")
        row = dict(title="partial", at=1700000000000, availableAt=1700000000000, provider="test")
        return dict(kind="market_context", symbol=q["symbol"], rows=[row], nextCursor="next")

    e = Evidence("000425.SZ", None, call, market_context=True)
    asyncio.run(e.load(["market_context"]))
    assert "market_context" not in e.b["intelligence"]
    assert "暂不可用" in e.context["market_context"]
    assert "sensitive provider detail" not in str(e.b)
