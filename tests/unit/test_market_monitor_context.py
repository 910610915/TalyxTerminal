"""Offline regressions for fund search and smart-watch context."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from modules.market.backend.intel_alerts import Explanations, describe
from modules.market.backend.monitor import Monitor
from modules.market.backend.monitor_delivery import match_key
from modules.market.backend.monitor_references import INDEX, five
from vocabulary.quality import evidence, instant, membership

CODE = "000710.SZ"
T = instant("2026-12-11 10:00")


def test_failed_sector_feeds_leave_price_evidence_intact():
    def offline(feed):
        raise TimeoutError(feed)

    view = SimpleNamespace(
        t=T, status=lambda *_: {"stale": False}, records=lambda *_, **__: [], board=offline,
    )
    hub = SimpleNamespace(view=lambda _: nullcontext(view))
    result = describe(hub, CODE, T, {CODE: "贝瑞基因"}, {CODE: 2.5}, {CODE: "C27"})
    assert "+2.50%" in result["lines"][0]
    assert "政策、市场快讯" in result["lines"][-1]
    assert "不可用" in result["verdict"] and not result["clues"]


def test_fund_search_resolves_mixed_input_without_duplicates():
    catalog = {CODE: "贝瑞基因", "002261.SZ": "拓维信息", "000425.SZ": "徐工机械"}
    lookup = SimpleNamespace(catalog=lambda: catalog)
    assert Monitor.lookup(lookup, "贝瑞")["matches"] == {CODE: "贝瑞基因"}
    result = Monitor.lookup(lookup, "贝瑞基因，sz002261 000425 000710.SZ 未知", exact=True)
    assert list(result["matches"]) == list(catalog)
    assert result["missing"] == ["未知"]


def test_only_known_constituents_and_observed_versions_are_visible():
    assert T == instant("2026-12-11T02:00:00Z")
    assert membership(T, T + 1, T, T).permits("universe")
    assert not membership(T, T + 1, T + 1, T).permits("universe")
    assert evidence(T, T, T, T).permits("information")
    assert not evidence(T, T, T + 1, T).permits("information")


def test_index_uses_six_contiguous_closes_without_future_prices():
    quote = [""] * 31
    quote[2], quote[30] = "000300", "20261211150000"
    bars = [[f"20261211{stamp}", "", price] for stamp, price in zip(
        ("0955", "0956", "0957", "0958", "0959", "1000", "1001"),
        (100, 101, 99, 101, 100, 100.3, 120),
    )]
    payload = {"data": {INDEX: {"qt": {INDEX: quote}, "m1": bars}}}
    assert five(payload, INDEX, T) == pytest.approx(0.3)
    bars.pop(2)
    assert five(payload, INDEX, T) is None


@pytest.mark.parametrize("index,expected", [(0.3, "跑赢 2.20"), (2.3, "跑赢 0.20"), (3, "跑输 0.50")])
def test_alert_compares_matching_five_minute_returns(index, expected):
    notes = SimpleNamespace(
        context=lambda *_: ({CODE: 2.5}, {}),
        refs=SimpleNamespace(samples={(CODE, T): {"index": index}}),
    )
    result = Explanations.highlights(notes, T, [CODE], {}, {CODE: {"enabled": True}}, False)
    change, fields = result[CODE]
    assert change == "+2.50%"
    assert expected + " 个百分点" in fields["index"]
    assert "peers" not in fields


def test_only_directional_alerts_near_the_close_can_merge():
    event = {"symbol": CODE, "time": T - 3000}
    assert match_key(event, "gain", T, "direction") == (CODE, T, 1)
    assert match_key(event, "loss", T, "direction") == (CODE, T, -1)
    assert match_key(event, "volume", T, "direction") is None
    assert match_key(event, "gain", T, "off") is None
    assert match_key(event, "gain", T + 5001, "direction") is None
