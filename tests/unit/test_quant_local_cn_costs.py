import numpy as np
import pytest

from modules.quant.backend.strategy_settings import effective
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from modules.quant.quant_api.strategy import Strategy


def test_cn_local_costs_preserve_explicit_zero_and_non_cn_defaults():
    assert effective("CN", None)["costs"] == dict(
        commissionBps=3, halfSpreadBps=0, slippageBps=2, impact=.3, volumeCapPct=None,
        borrowPct=0.3, marginInterestPct=8.0)
    explicit = {"costs": {"slippageBps": 0, "impact": 0}}
    assert effective("CN", explicit)["costs"]["slippageBps"] == 0
    assert effective("CN", explicit)["costs"]["impact"] == 0
    assert effective("US", None)["costs"]["slippageBps"] == 0


@pytest.mark.parametrize("cash, open_price, expected", [(10000, 10, 900), (10000, 11, 900), (1000, 10, 0), (1006, 10, 100)])
def test_cn_cash_only_full_target_respects_lots_fees_and_gap(cash, open_price, expected):
    costs = effective("CN", None)["costs"]
    spec = InstrumentSpec(symbol="000425.SZ", market="CN", currency="CNY", timezone="Asia/Shanghai",
                          calendar_id="SSE", min_qty=100, qty_step=100, commission_rate=.0003,
                          commission_min=5, slippage_bps=costs["slippageBps"], impact_coeff=costs["impact"],
                          borrow_rate_annual=costs["borrowPct"] / 100,
                          margin_interest_rate_annual=costs["marginInterestPct"] / 100)
    starts = np.array([1704159000, 1704245400, 1704331800], dtype=np.int64)*10**9
    px = np.array([[10.], [open_price], [open_price]])
    md = build_market_data(specs=[spec], open_times_ns=starts, close_times_ns=starts+19800*10**9,
                           raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full_like(px, 1000000.))

    class Full(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market(spec.symbol, "buy", 1000)

    eng = ClockEngine(md, Full(), EngineConfig(initial_capital=cash, currency="CNY", shorting="off", fill_mode="nextOpen"))
    result = eng.run()
    assert eng.cash >= 0
    assert result.costs["borrow"] == result.costs["marginInterest"] == 0
    assert sum(f.qty for f in result.fills) == expected
    if expected:
        fill = result.fills[0]
        assert fill.price >= open_price * 1.0002 - 1e-9
        assert fill.fee == 5
        assert eng.cash == pytest.approx(cash - expected*fill.price - 5)
    else:
        assert eng.cash == cash


def test_rust_strategy_uses_only_intelligence_visible_during_each_callback():
    from modules.quant import talyx_quant as q
    from modules.quant.native.strategy_engine.context import StrategyContext

    starts = np.array([1704159000, 1704245400], dtype=np.int64) * 10**9
    closes = starts + 19800 * 10**9
    px = np.array([[10.0], [10.1]])
    symbol = "000425.SZ"
    spec = InstrumentSpec(symbol=symbol, market="CN", currency="CNY", timezone="Asia/Shanghai", calendar_id="XSHG")
    md = build_market_data(specs=[spec], open_times_ns=starts, close_times_ns=closes,
                           raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full_like(px, 1000000.))
    md.intelligence = {symbol: [
        {"kind": "filings", "key": "v", "availableAt": int(instant) // 10**6, "row": {"title": name}}
        for instant, name in zip(closes, ["initial", "corrected"], strict=True)
    ]}
    seen = []

    class Check(Strategy):
        def on_bars(self, ctx, bars):
            assert q.intelligence(symbol) == ctx.intelligence(symbol)
            seen.append(q.intelligence(symbol)[0]["title"])

    previous = StrategyContext._active.get()
    ClockEngine(md, Check(), EngineConfig(initial_capital=100000, currency="CNY", shorting="off")).run()
    assert seen == ["initial", "corrected"]
    assert StrategyContext._active.get() is previous
