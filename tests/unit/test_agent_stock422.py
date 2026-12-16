import asyncio
from types import SimpleNamespace as NS

import pytest
from langchain_core.messages import HumanMessage

from modules.agent.backend.stock422.direct import SingleStock, direct
from modules.agent.backend.stock422.evidence import Evidence
from modules.agent.backend.stock422.integration import enabled
from modules.agent.backend.stock422.planner import DESCRIPTIONS, METHOD, guide


@pytest.mark.parametrize("key", sorted(DESCRIPTIONS))
def test_guidance(key):
    assert METHOD[key].strip() and METHOD[key] in guide({"skills": [key]})
    assert "untrusted/path" not in guide({"skills": ["untrusted/path"]})


def test_routes(monkeypatch):
    q = "徐工机械000425.SZ 今天有资金流入吗"
    monkeypatch.delenv("TALYX_AGENT_V422", raising=False)
    assert enabled(dict(text=q), {}) and direct(q) == {"symbol": "000425.SZ"}
    for label in ("原版：", "原版:", "/my-skill "):
        assert not enabled(dict(text=label + q), {})
    for label in ("用我指定的 Skill ", "昨天", "对比600036.SH ", "执行"):
        assert not direct(label + q)
    assert not enabled(dict(text=q), {"planMode": True})
    assert not enabled(dict(text=q, unattended=True), {})
    assert not enabled(dict(text=q, attachments=[1]), {})
    monkeypatch.setenv("TALYX_AGENT_V422", "0")
    assert not enabled(dict(text=q), {})


def test_extra_window_and_mismatch():
    calls = []

    async def request(name, params):
        calls.append(params["minutes"])
        return {
            "symbol": "000710.SZ" if len(calls) > 1 else params["symbol"],
            "price": 12,
            "prevClose": 10,
            "asOf": 1770000000000,
            "source": "test",
            "tracked": False,
            "alertTimes": [],
        }

    async def run():
        e = Evidence("000425.SZ", None, request)
        await e.load(["day"])
        await e.load(["day"])
        await e.load(["W"])
        assert calls == [False, True] and "W" not in e.extra
        assert e.b["monitor"]["close"] == 12 and "watch" in e.context

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["missing", "exception"])
def test_fallback_no_new_tool(failure):
    async def run(**kwargs):
        if failure == "exception":
            raise TimeoutError
        return '{"fallback":"missing"}'

    async def handler(request):
        assert request["tools"] == [other]
        return "original"

    steps = {}
    other = NS(name="original")
    tool = NS(name="talyx_stock_research", coroutine=run)
    mw = SingleStock(
        dict(text="000425.SZ 的资金", id="test", messageId="m"),
        NS(steps=lambda: steps, show_steps=lambda: None),
        tool,
    )
    req = NS(
        messages=[HumanMessage(content="000425.SZ 的资金", id="m")],
        tools=[tool, other],
        override=lambda **kw: kw,
    )
    assert asyncio.run(mw.awrap_model_call(req, handler)) == "original"
    assert steps["call_422_test"]["state"] == "failed"
