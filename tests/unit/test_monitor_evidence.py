"""The UI must explain the original closed minute without changing delivery."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from modules.market.backend.monitor_smart import GRID, Bar, Lane, Normal
from modules.market.backend.monitor_smart_service import KEY, SmartService


def run(prices, volume=100, normal=Normal(.02, .06, 100, 120)):
    lane = Lane([normal] * len(GRID))
    bars = [Bar(p, 100) for p in prices]
    bars[-1] = Bar(prices[-1], volume)
    events = lane.consume("tx", bars, len(bars) - 1)
    return lane, events[-1]


@pytest.mark.parametrize("side,fast,combo,guard,tip", [
    (1, "快速拉升", "放量上涨", "5 分钟急涨", "上行预警"),
    (-1, "快速跳水", "放量下跌", "5 分钟急跌", "下行预警"),
])
def test_all_directions(side, fast, combo, guard, tip):
    for expected, (lane, e) in [
        (fast, run([100]*5 + [100 + side*.45])),
        (combo, run([100]*5 + [100 + side*.45], 240)),
        (guard, run([100]*5 + [100 + side*.45, 100 + side*1.1])),
        (tip, run([100]*4 + [100 + side*.24, 100 + side*.48], 100,
                  Normal(.15, .29, 100, 120))),
    ]:
        assert e["label"] == expected
        d = lane.stream.base.evidence(e)
        assert d["side"] == side and d["one"] == e["one"] and d["five"] == e["five"]
        assert d["from5"] == 100
        assert d["volume"] == (240 if expected == combo else 100)
        assert d["baseline"] == 100 and d["history"] == 100
        assert d["kind"] == ("tip" if expected == tip else "guard" if expected == guard else "signal")


def test_catchup_and_midday_do_not_leak_later_or_morning_volume():
    lane, e = run([100]*121, 360)
    d = lane.stream.base.evidence(e)
    assert e["label"] == "异常放量" and d["opening"]
    assert d["baseline"] == d["history"] == 120 and d["recent"] == d["typical"] == 3
    lane.consume("tx", [*lane.stream.base.rows, Bar(103, 100000)], 121)
    assert lane.stream.base.evidence(e) == d


def test_zero_baseline_no_fake_ratio():
    lane = Lane([Normal(.02, .06, 0, 0)] * len(GRID))
    e = lane.consume("tx", [Bar(100, 0)]*5 + [Bar(101, 20)], 5)[0]
    d = lane.stream.base.evidence(e)
    assert d["recent"] is None and d["typical"] is None


def test_persist_and_review_old_record_without_notification(monkeypatch):
    symbol = "000710.SZ"
    lane, e = run([100]*6, 250)
    evidence = lane.stream.base.evidence(e)
    t = 1797989760000  # 09:36 Shanghai
    store = {}
    owner = SimpleNamespace(market=SimpleNamespace(), config={"stocks": {symbol: {"name": "样本", "enabled": True}}},
                            store=SimpleNamespace(get_meta=store.get, set_meta=store.__setitem__), push=Mock())
    service = SmartService(owner)
    service.saved = dict(day=1, events=[], last={}, spoken=-1)
    service.batch = {5: [dict(e, evidence=evidence, code=symbol, time=t, late=True, source="sina")]}
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    asyncio.run(service.flush(0))
    stored = SmartService(owner)
    item = stored.saved["events"][0]
    assert item.pop("evidence") == evidence
    assert json.loads(store[KEY+".state"])["events"][0]["evidence"] == evidence
    days = {d: dict.fromkeys(range(len(GRID)), Bar(100, 100))
            for d in ("2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23")}
    days["2026-12-23"][5] = Bar(100, 250)
    stored.sina = AsyncMock(return_value=days)
    assert "error" in asyncio.run(stored.review(dict(item, time=t+1)))
    stored.sina.assert_not_called()
    assert asyncio.run(stored.review(item))["evidence"]["volume"] == 250
    days["2026-12-23"][5] = Bar(100.01, 250)
    assert "error" in asyncio.run(stored.review(item))
    stored.sina = AsyncMock(side_effect=TimeoutError)
    assert "error" in asyncio.run(stored.review(item))
    assert not stored.lanes and "evidence" not in item
    owner.push.smart.assert_not_called()
