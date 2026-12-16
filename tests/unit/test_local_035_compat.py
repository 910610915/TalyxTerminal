"""Local compatibility boundaries across the 0.3.5 Quant rewrite."""
import asyncio
import json
from types import SimpleNamespace as NS

import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.agent.backend.stock422.evidence import Evidence
from modules.quant import talyx_quant as q
from modules.quant.backend.intelligence import snapshot
from modules.quant.backend.legacy_reads import lookup
from modules.quant.backend.materials import check_history
from modules.quant.native.strategy_engine.context import StrategyContext


def test_archive_refuses_unknown_or_unverified_runs(tmp_path):
    root = tmp_path / "archive-v0.3"
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps({"copies": {"work-records.sqlite3": "0" * 64}}))
    assert lookup(tmp_path, {"runId": "../run-" + "1" * 32}) is None
    assert lookup(tmp_path, {"runId": "r_test"}) is None
    with pytest.raises(ValueError):
        lookup(tmp_path, {"runId": "run-" + "1" * 32})


def test_native_price_guard_uses_open_and_release_times():
    frame = pd.DataFrame([dict(time=0, openAt=10, closeAt=20, knownAt=20, open=9, high=11,
                               low=8, close=10, volume=23)])
    selection = {"instrument": {"assetClass": "equity"}}
    check_history(frame, selection)
    for key, value in (("knownAt", 19), ("high", 9), ("volume", -2)):
        with pytest.raises(ContractError):
            check_history(frame.assign(**{key: value}), selection)


def test_strategy_time_and_market_outage():
    symbol = "000425.SZ"

    async def call(name, args):
        assert name == "market.read_intelligence_archive"
        return {"through": 2, "nextCursor": None, "rows": [
            {"symbol": symbol, "kind": "filings", "key": "one", "availableAt": stamp,
             "row": {"title": title}} for stamp, title in ((400, "correction"), (300, "first"))]}

    async def down(*args):
        raise OSError()

    stocks = [{"column": "CN:" + symbol}]
    assert asyncio.run(snapshot(NS(call=down), stocks)) is None
    captured = asyncio.run(snapshot(NS(call=call), stocks))
    ctx = StrategyContext.__new__(StrategyContext)
    ctx._engine = NS(event_ns=350_000_000, data=NS(intelligence=captured["records"]))
    token = StrategyContext._active.set(ctx)
    try:
        assert q.intelligence(symbol)[0]["title"] == "first"
        assert q.intelligence("002261.SZ") == []
        with pytest.raises(ValueError):
            q.intelligence(symbol, as_of="1970-01-01T00:00:01Z")
        ctx._engine.event_ns = 400_000_000
        assert q.intelligence(symbol)[0]["title"] == "correction"
    finally:
        StrategyContext._active.reset(token)


def test_native_signal_uses_score_not_future_return_and_skips_weekend():
    async def call(name, args):
        if name == "quant.read_run":
            return dict(runId="test", objectKind="signal", name="rank", state="completed",
                        tested=None, resolvedUntil="2025-01-06")
        rows = [] if args["date"] in {"2025-01-04", "2025-01-05"} else [
            [args["date"], "CN:600519.SH", 1, 99], [args["date"], "CN:000425.SZ", 2, -10]]
        return dict(columns=[{"name": k} for k in ("date", "symbol", "value", "forwardReturn")],
                    rows=rows, total=len(rows))
    evidence = Evidence("600519.SH", "test", call)
    evidence.b["name"] = "贵州茅台"
    asyncio.run(evidence.runs())
    result = evidence.b["quant"]
    assert (result["rank"], result["universe"], result["priorDate"]) == (2, 2, "2025-01-03")


def test_native_trades_exclude_unclosed_and_other_symbols():
    async def call(name, args):
        if name == "quant.read_run":
            return dict(runId="test", objectKind="strategy", name="risk", state="completed",
                        tested={"end": "2025-01-06"})
        return dict(columns=[{"name": k} for k in ("instrument", "exit", "pnl")],
                    rows=[["CN:600519.SH", None, 10], ["600519.SH", 1, -5],
                          ["002261.SZ", 2, 30]], total=3)
    evidence = Evidence("600519.SH", "test", call)
    evidence.b["name"] = "贵州茅台"
    asyncio.run(evidence.runs())
    result = evidence.b["backtest"]
    assert (result["closed"], result["unclosed"], result["pnlCNY"]) == (1, 1, -5)


def test_old_and_new_run_id_lengths_do_not_count_as_stock_codes():
    from modules.agent.backend.stock422.direct import direct
    question = "贵州茅台600519.SH 这次回测平仓几笔，胜率和损益怎么样？运行编号 "
    for identity in ("run-a000425bcdefabcd", "run-" + "a" * 32):
        assert direct(question + identity)["runId"] == identity
    assert direct(question + "run-" + "a" * 17) is None
