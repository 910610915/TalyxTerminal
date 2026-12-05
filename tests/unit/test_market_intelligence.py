import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from modules.market.backend import entry
from modules.market.backend.public_inputs import IntelligenceArchive
from modules.market.backend.intelligence import Intelligence
from modules.quant import talyx_quant as q
from modules.quant.backend.intelligence import freeze


def test_replay_observations_and_corrections(tmp_path, monkeypatch):
    market = Intelligence(tmp_path, None)
    symbol = "000425.SZ"
    original = {"title": "original", "url": "https://example.org/disclosure", "at": 100, "availableAt": 200}
    market.save(symbol, "filings", 300, [original])
    market.save(symbol, "filings", 400, [{**original, "title": "corrected"}])
    market.save(symbol, "daily", 500, [{"title": "day", "at": 100, "amount": -5}])
    for limit, expected in [(199, []), (200, ["original"]), (399, ["original"]), (400, ["corrected"])]:
        assert [r["title"] for r in market.history(symbol, "filings", limit)[1]] == expected
    assert market.history(symbol, "daily", 499)[1] == []

    monkeypatch.setattr(entry, "market", SimpleNamespace(intelligence=market), raising=False)

    async def call(action, args):
        assert action == "market.read_intelligence_archive"
        return await entry.read_intelligence_archive(IntelligenceArchive(**args), None)

    file = asyncio.run(freeze(SimpleNamespace(call=call), tmp_path, [symbol, "AAPL"]))
    for name in ("_intelligence_file", "_frozen_intelligence", "_intelligence_rows"):
        monkeypatch.setattr(q, name, getattr(q, name))
    q._bind_intelligence(file)
    monkeypatch.setattr(q, "_strategy", SimpleNamespace(clock=SimpleNamespace(timestamp_ns=lambda: 350_000_000)))
    assert [r["title"] for r in q.intelligence(symbol)] == ["original"]
    assert q.intelligence("002261.SZ") == []
    with pytest.raises(ValueError, match="simulation clock"):
        q.intelligence(symbol, as_of=datetime.fromtimestamp(1, timezone.utc))


def test_minute_flow_windows(tmp_path):
    class Feed:
        async def json(self, *args, **kwargs):
            return {"data": {"code": "002261", "klines": [
                "2026-12-04 09:35,17", "2026-12-04 09:40,9", "2026-12-04 11:30,100",
                "2026-12-04 13:05,120", "2026-12-04 13:15,150"]}}
    rows = asyncio.run(Intelligence(tmp_path, Feed()).fetch("002261.SZ", "intraday"))
    assert [r.get("five") for r in reversed(rows)] == [17, -8, None, 20, None]
