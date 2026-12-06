import asyncio
from types import SimpleNamespace

import pytest

from modules.market.backend.common import MarketError
from modules.market.backend.home_rankings import HomeRankings


def test_gainers_sort_filter_and_share_success_across_windows():
    calls = []
    async def request(source, url, *, params, timeout):
        calls.append(source)
        if source == "eastmoney":
            assert "北京证券交易所" in params["filter"]
            return {"success": True, "result": {"data": [
                {"SECUCODE": "920001.BJ", "SECURITY_NAME_ABBR": "A", "MAX_TRADE_DATE": "2026-12-04", "NEW_PRICE": 11, "CHANGE_RATE": 10},
                {"SECUCODE": "600001.SH", "SECURITY_NAME_ABBR": "B", "MAX_TRADE_DATE": "2026-12-03", "NEW_PRICE": 11, "CHANGE_RATE": 20}]}}
        assert params == {"instType": "SPOT"}
        return {"code": "0", "data": [
            {"instId": symbol, "open24h": opening, "last": last, "vol24h": "1", "ts": "1796568431470"}
            for symbol, opening, last in (("A-USDT", "10", "12"), ("B-USDT", "10", "15"),
                                          ("C-USDC", "1", "4"), ("D-USDT", "0", "2"),
                                          ("E-USDT", "10", "9"))]}

    async def run():
        registry = SimpleNamespace(enabled=lambda source: True)
        rankings = HomeRankings(SimpleNamespace(egress=SimpleNamespace(json=request), registry=registry))
        first, second, crypto = await asyncio.gather(rankings.read("cn"), rankings.read("cn"), rankings.read("crypto"))
        assert first == second and [r["symbol"] for r in first["rows"]] == ["920001.BJ"]
        assert [(r["name"], round(r["pct"])) for r in crypto["rows"]] == [("B", 50), ("A", 20)]
        assert calls.count("eastmoney") == calls.count("okx") == 1
        registry.enabled = lambda source: False
        with pytest.raises(MarketError):
            await rankings.read("cn")

    asyncio.run(run())
