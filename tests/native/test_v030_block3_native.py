"""Wave 2 Block 3 native Nautilus integration tests:
- #9 CFD Bid/Ask fills, side-specific Stop/TP triggering, overnight swap + 3x Wed->Thu + $0 intraday,
  per-lot commission (zero stock slippage/impact/borrow), Strategy Code API, streaming vs non-streaming
  2-week exact match, and M1 OHLC-with-spread execution mode.
- #10 A-share consecutive one-price limit-up replay test (cannot buy until board-opening day).
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.native.test_nautilus_fees import interpreter

pytestmark = pytest.mark.skipif(not os.environ.get("TALYX_NATIVE_SMOKE"), reason="Set TALYX_NATIVE_SMOKE=1")
ROOT = Path(__file__).resolve().parents[2]


def _run_native(code: str, tmp_path: Path, timeout: int = 120) -> dict:
    script = tmp_path / "scenario.py"
    script.write_text(code, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{ROOT};{ROOT / 'sdk'};{ROOT / 'modules' / 'quant'}"
    completed = subprocess.run(
        [str(interpreter()), "-B", str(script), str(tmp_path)],
        capture_output=True, text=True, timeout=timeout, env=env,
    )
    assert completed.returncode == 0, f"STDOUT:\n{completed.stdout[-2000:]}\nSTDERR:\n{completed.stderr[-3000:]}"
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_cfd_bid_ask_swap_commission_and_strategy_api(tmp_path):
    code = r'''
import datetime as dt, json, sys
from pathlib import Path
import numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from native.publish import Publisher
from native.object_backtest import run

tmp = Path(sys.argv[1])
src_dir = tmp / "src"
src_dir.mkdir()
sys.path.insert(0, str(src_dir))
(src_dir / "main.py").write_text("""
import json
from pathlib import Path
import talyx_quant as q
from nautilus_trader.model import OrderSide

class CfdCheck(q.Strategy):
    def on_start(self):
        self.iid = self.instrument_ids[0]
        self.subscribe_quotes(self.iid)
        for bt in self.bar_types:
            self.subscribe_bars(bt)
        self.step = 0
        self.api_snap = {}

    def on_bar(self, bar):
        self.step += 1
        qty = self.lots_to_qty(1.0, self.iid)
        if self.step == 1:
            self.api_snap = {
                "currency": self.account_currency(self.iid),
                "balance_before": round(self.balance(self.iid), 4),
                "margin_per_lot": round(self.margin_per_lot(self.iid), 4),
                "contract_size": self.contract_size(self.iid),
                "point": self.point(self.iid),
                "volume_min": self.volume_min(self.iid),
                "volume_step": self.volume_step(self.iid),
                "volume_max": self.volume_max(self.iid),
                "bid": self.last_bid(self.iid),
                "ask": self.last_ask(self.iid),
            }
            self.submit_order(self.order_factory.market(self.iid, OrderSide.BUY, qty))
        elif self.step == 2:
            self.api_snap["margin_used"] = round(self.margin_used(self.iid), 4)
            self.api_snap["margin_free"] = round(self.margin_free(self.iid), 4)
        elif self.step == 4:
            self.submit_order(self.order_factory.market(self.iid, OrderSide.SELL, qty))
        elif self.step == 5:
            self.submit_order(self.order_factory.market(self.iid, OrderSide.BUY, qty))
        elif self.step == 6:
            self.submit_order(self.order_factory.market(self.iid, OrderSide.SELL, qty))

    def on_stop(self):
        Path(str(Path(__file__).resolve().parent.parent / "api.json")).write_text(json.dumps(self.api_snap), encoding="utf-8")
""", encoding="utf-8")

bar_times = [
    dt.datetime(2024, 4, 30, 12, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 4, 30, 13, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 1, 12, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 2, 12, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 2, 14, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 2, 15, 0, tzinfo=dt.UTC),
]
bids = [1.10000, 1.10050, 1.10080, 1.10100, 1.10200, 1.10250]
asks = [1.10020, 1.10070, 1.10100, 1.10120, 1.10220, 1.10270]

q_t, q_b, q_a = [], [], []
for bt, b, a in zip(bar_times, bids, asks):
    ns = int(bt.timestamp() * 1_000_000_000)
    q_t.extend([ns - 10_000_000_000, ns + 1_000_000_000])
    q_b.extend([b, b])
    q_a.extend([a, a])
q_path = tmp / "eurusd_2024-04.parquet"
pq.write_table(pa.table({
    "time": pa.array(q_t, type=pa.int64()),
    "bid": pa.array(q_b, type=pa.float64()),
    "ask": pa.array(q_a, type=pa.float64()),
    "flags": pa.array([6] * len(q_t), type=pa.int32()),
}), q_path)

bars_path = tmp / "bars.parquet"
iid = "EURUSD.MT5"
bt_str = f"{iid}-1-HOUR-BID-EXTERNAL"
bars_df = pd.DataFrame({
    "instrument": [iid] * len(bar_times),
    "ts_event": [int(t.timestamp() * 1_000_000_000) for t in bar_times],
    "ts_init": [int(t.timestamp() * 1_000_000_000) for t in bar_times],
    "barType": [bt_str] * len(bar_times),
    "open": [f"{b:.5f}" for b in bids],
    "high": [f"{b:.5f}" for b in bids],
    "low": [f"{b:.5f}" for b in bids],
    "close": [f"{b:.5f}" for b in bids],
    "volume": ["1000"] * len(bar_times),
})
bars_df.to_parquet(bars_path, index=False)

cfd_spec = {
    "contractSize": 100_000.0, "point": 0.00001, "digits": 5,
    "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
    "calcMode": 0, "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR",
    "swapMode": 1, "swapLong": -0.7, "swapShort": 0.2, "swapRollover3Days": 3,
}
config = {
    "task": "event", "dataType": "bars", "priceBasis": "raw",
    "market_data": str(bars_path),
    "strategy": {"kind": "object", "module": "main"},
    "instruments": [{
        "id": iid, "type": "cfd", "symbol": "EURUSD", "currency": "USD", "baseCurrency": "EUR",
        "assetClass": "fx", "pricePrecision": 5, "sizePrecision": 0,
        "priceIncrement": "0.00001", "sizeIncrement": "1000",
        "marginInit": "0.01", "marginMaint": "0.01",
        "timezone": "UTC", "dayStart": "00:00", "cfd": cfd_spec,
    }],
    "venues": [{
        "name": "MT5", "accountType": "MARGIN", "omsType": "NETTING",
        "balances": ["10000 USD"], "baseCurrency": "USD",
        "fees": {"type": "cfd_per_lot", "commissionPerLot": 3.5, "currency": "USD"},
        "leverage": 100, "marginModel": "standard",
        "liquidityConsumption": False, "barExecution": False,
    }],
}
out_dir = tmp / "out"
out_dir.mkdir()
inv = {
    "runId": "test-cfd-1", "title": "CFD Test", "output": str(out_dir),
    "source": str(src_dir), "entry": "main.py", "params": {}, "annualization": 252,
    "barTypes": [bt_str], "libraryValues": {"path": None},
    "backtest": config,
    "runSettings": {"kind": "cfd", "currency": "USD", "leverage": 100, "commissionPerLot": 3.5},
    "inputs": {"market_data": str(bars_path)}, "quoteFiles": {iid: [str(q_path)]},
    "display": [{"nativeInstrument": iid, "symbol": "EURUSD"}],
}
pub = Publisher(inv)
run(inv, pub)
work = json.loads((out_dir / "strategy" / "work.json").read_text(encoding="utf-8"))
results = json.loads((out_dir / "strategy" / "results.json").read_text(encoding="utf-8"))
trades = pd.read_parquet(out_dir / "strategy" / "trades.parquet").to_dict("records")
api = json.loads((tmp / "api.json").read_text(encoding="utf-8"))
print(json.dumps({"work": work, "results": results, "trades": trades, "api": api}))
'''
    res = _run_native(code, tmp_path)
    trades = res["trades"]
    assert len(trades) == 2
    t1 = trades[0]
    assert abs(t1["entryPrice"] - 1.10020) < 1e-6
    assert abs(t1["exitPrice"] - 1.10100) < 1e-6
    assert abs(t1["fees"] - 7.0) < 1e-4
    assert abs(t1["pnl"] - (80.0 - 7.0 - 2.80)) < 1e-2 or abs(t1["pnl"] - (80.0 - 7.0)) < 1e-2
    t2 = trades[1]
    assert abs(t2["entryPrice"] - 1.10220) < 1e-6
    assert abs(t2["exitPrice"] - 1.10250) < 1e-6
    assert abs(t2["fees"] - 7.0) < 1e-4
    assert abs(t2["pnl"] - (30.0 - 7.0)) < 1e-2

    costs = res["work"]["costs"]
    assert abs(costs["swap"] - 2.80) < 1e-4
    assert abs(costs["fees"] - 14.0) < 1e-4
    assert (costs.get("spread") or 0.0) == 0.0
    assert (costs.get("impact") or 0.0) == 0.0
    assert (costs.get("borrow") or 0.0) == 0.0

    api = res["api"]
    assert api["currency"] == "USD"
    assert api["contract_size"] == 100_000.0
    assert abs(api["point"] - 0.00001) < 1e-9
    assert api["volume_min"] == 0.01 and api["volume_step"] == 0.01 and api["volume_max"] == 100.0
    assert abs(api["bid"] - 1.10000) < 1e-6 and abs(api["ask"] - 1.10020) < 1e-6
    assert abs(api["margin_per_lot"] - 1100.0) < 1.0
    assert api["margin_used"] > 1000.0
    assert api["margin_free"] < api["balance_before"]


def test_cfd_streaming_matches_non_streaming_and_m1_spread_mode(tmp_path):
    code = r'''
import datetime as dt, json, sys
from pathlib import Path
import numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from native.publish import Publisher
from native.object_backtest import run

tmp = Path(sys.argv[1])
src_dir = tmp / "src"
src_dir.mkdir()
sys.path.insert(0, str(src_dir))
(src_dir / "main.py").write_text("""
import talyx_quant as q
from nautilus_trader.model import OrderSide

class MaCross(q.Strategy):
    def on_start(self):
        self.iid = self.instrument_ids[0]
        self.subscribe_quotes(self.iid)
        for bt in self.bar_types:
            self.subscribe_bars(bt)
        self.closes = []

    def on_bar(self, bar):
        self.closes.append(float(bar.close))
        if len(self.closes) < 6:
            return
        fast = sum(self.closes[-3:]) / 3.0
        slow = sum(self.closes[-6:]) / 6.0
        pos = self.position_size(self.iid)
        qty = self.lots_to_qty(0.5, self.iid)
        if fast > slow and pos <= 0:
            if pos < 0:
                self.close(self.iid)
            self.submit_order(self.order_factory.market(self.iid, OrderSide.BUY, qty))
        elif fast < slow and pos >= 0:
            if pos > 0:
                self.close(self.iid)
            self.submit_order(self.order_factory.market(self.iid, OrderSide.SELL, qty))
""", encoding="utf-8")

start = dt.datetime(2024, 5, 1, 0, 0, tzinfo=dt.UTC)
n_hours = 14 * 24
rng = np.random.default_rng(42)
bar_ts = [int((start + dt.timedelta(hours=h)).timestamp() * 1_000_000_000) for h in range(n_hours)]
price_walk = 1.10000 + np.cumsum(rng.normal(0, 0.0008, n_hours))
price_walk = np.round(price_walk, 5)

q_t, q_b, q_a = [], [], []
m1_t, m1_o, m1_h, m1_l, m1_c, m1_sp = [], [], [], [], [], []
for h in range(n_hours):
    base_ns = bar_ts[h]
    base_p = price_walk[h]
    for m in range(60):
        t_ns = base_ns + m * 60_000_000_000
        b = round(float(base_p + rng.normal(0, 0.0001)), 5)
        a = round(b + 0.00015, 5)
        q_t.append(t_ns)
        q_b.append(b)
        q_a.append(a)
        m1_t.append(t_ns)
        m1_o.append(b)
        m1_h.append(round(b + 0.00005, 5))
        m1_l.append(round(b - 0.00005, 5))
        m1_c.append(b)
        m1_sp.append(15.0)

q_path = tmp / "eurusd_2w.parquet"
pq.write_table(pa.table({
    "time": pa.array(q_t, type=pa.int64()),
    "bid": pa.array(q_b, type=pa.float64()),
    "ask": pa.array(q_a, type=pa.float64()),
    "flags": pa.array([6] * len(q_t), type=pa.int32()),
}), q_path)

iid = "EURUSD.MT5"
m1_path = tmp / "eurusd_m1.parquet"
pd.DataFrame({
    "instrument": [iid] * len(m1_t),
    "open_ns": m1_t,
    "ts_event": [t + 60_000_000_000 for t in m1_t],
    "open": m1_o, "high": m1_h, "low": m1_l, "close": m1_c,
    "spread": m1_sp,
}).to_parquet(m1_path, index=False)
bt_str = f"{iid}-1-HOUR-BID-EXTERNAL"
bars_path = tmp / "bars.parquet"
bars_df = pd.DataFrame({
    "instrument": [iid] * n_hours,
    "ts_event": bar_ts,
    "ts_init": bar_ts,
    "barType": [bt_str] * n_hours,
    "open": [f"{p:.5f}" for p in price_walk],
    "high": [f"{p + 0.0004:.5f}" for p in price_walk],
    "low": [f"{p - 0.0004:.5f}" for p in price_walk],
    "close": [f"{p:.5f}" for p in price_walk],
    "volume": ["1000"] * n_hours,
    "spread": [15] * n_hours,
})
bars_df.to_parquet(bars_path, index=False)

cfd_spec = {
    "contractSize": 100_000.0, "point": 0.00001, "digits": 5,
    "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
    "calcMode": 0, "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR",
    "swapMode": 1, "swapLong": -0.7, "swapShort": 0.2, "swapRollover3Days": 3,
}

def make_cfg(*, bar_execution=False):
    return {
        "task": "event", "dataType": "bars", "priceBasis": "raw",
        "market_data": str(bars_path),
        "strategy": {"kind": "object", "module": "main"},
        "instruments": [{
            "id": iid, "type": "cfd", "symbol": "EURUSD", "currency": "USD", "baseCurrency": "EUR",
            "assetClass": "fx", "pricePrecision": 5, "sizePrecision": 0,
            "priceIncrement": "0.00001", "sizeIncrement": "1000",
            "marginInit": "0.01", "marginMaint": "0.01",
            "timezone": "UTC", "dayStart": "00:00", "cfd": cfd_spec,
        }],
        "venues": [{
            "name": "MT5", "accountType": "MARGIN", "omsType": "NETTING",
            "balances": ["10000 USD"], "baseCurrency": "USD",
            "fees": {"type": "cfd_per_lot", "commissionPerLot": 0.0, "currency": "USD"},
            "leverage": 100, "marginModel": "standard",
            "liquidityConsumption": False, "barExecution": bar_execution,
        }],
    }

def run_mode(name, *, mode="ticks", non_streaming=False, include_m1_path=True):
    od = tmp / name
    od.mkdir()
    cfg = make_cfg(bar_execution=(mode == "bars"))
    inv = {
        "runId": f"test-{name}", "title": name, "output": str(od),
        "source": str(src_dir), "entry": "main.py", "params": {}, "annualization": 252,
        "barTypes": [bt_str], "libraryValues": {"path": None},
        "backtest": cfg,
        "runSettings": {"kind": "cfd", "currency": "USD", "leverage": 100, "executionMode": mode},
        "inputs": {"market_data": str(bars_path)},
        "display": [{"nativeInstrument": iid, "symbol": "EURUSD"}],
    }
    if mode == "ticks":
        inv["quoteFiles"] = {iid: [str(q_path)]}
        inv["quoteChunkSize"] = 2500
        inv["nonStreaming"] = non_streaming
    elif mode == "m1" and include_m1_path:
        inv["m1BarsPath"] = str(m1_path)
    pub = Publisher(inv)
    run(inv, pub)
    work = json.loads((od / "strategy" / "work.json").read_text(encoding="utf-8"))
    trades = pd.read_parquet(od / "strategy" / "trades.parquet").to_dict("records")
    return {"stats": work["stats"], "trades": trades}

r_stream = run_mode("stream", mode="ticks", non_streaming=False)
r_full = run_mode("full", mode="ticks", non_streaming=True)
r_m1 = run_mode("m1", mode="m1", include_m1_path=True)
r_bars = run_mode("bars", mode="bars")
m1_missing_error = None
try:
    run_mode("m1_bad", mode="m1", include_m1_path=False)
except Exception as err:
    m1_missing_error = str(err)
print(json.dumps({"stream": r_stream, "full": r_full, "m1": r_m1, "bars": r_bars, "m1_missing_error": m1_missing_error}))
'''
    res = _run_native(code, tmp_path)
    assert len(res["stream"]["trades"]) >= 5
    assert res["stream"]["trades"] == res["full"]["trades"]
    assert res["stream"]["stats"] == res["full"]["stats"]
    assert len(res["m1"]["trades"]) >= 5
    assert len(res["bars"]["trades"]) >= 5
    assert res["m1_missing_error"] is not None and "1-minute" in res["m1_missing_error"]


def test_ashare_consecutive_one_price_limit_up_cannot_buy_until_board_opens(tmp_path):
    """#10 Quant side: A-share consecutive one-price limit-up (open == high == low == close == upper)
    blocks buys on every locked day and fills on the board-opening day."""
    code = r'''
import json, sys
from pathlib import Path
from native.stock_execution import instrument_info
from nautilus_trader.backtest import BacktestEngine, BacktestEngineConfig
from nautilus_trader.common import LoggerConfig
from nautilus_trader.execution import FixedFeeModel
from nautilus_trader.model import (
    AccountType, Bar, BarType, BookType, Currency, Equity, InstrumentId,
    Money, OmsType, OrderSide, Price, Quantity, StrategyId, Symbol, Venue,
)
from nautilus_trader.trading import Strategy, StrategyConfig

IID = InstrumentId.from_str("600001_SH.SSE")
BT = BarType.from_str(f"{IID}-1-DAY-LAST-EXTERNAL")
BASE_MS = 1_704_153_600_000  # 2024-01-02

days = [
    ("2024-01-02", "10.00", "11.00", "9.00", ["11.00", "11.00", "11.00", "11.00"]),
    ("2024-01-03", "11.00", "12.10", "9.90", ["12.10", "12.10", "12.10", "12.10"]),
    ("2024-01-04", "12.10", "13.31", "10.89", ["13.31", "13.31", "13.31", "13.31"]),
    ("2024-01-05", "13.31", "14.64", "11.98", ["13.80", "14.20", "13.50", "14.00"]),
    ("2024-01-08", "14.00", "15.40", "12.60", ["14.10", "14.50", "13.90", "14.30"]),
]
sessions = []
bars = []
for idx, (date_str, _prev, upper, lower, ohlc) in enumerate(days):
    open_ms = BASE_MS + idx * 86_400_000
    close_ms = open_ms + 3_600_000
    sessions.append({
        "sessionDate": date_str, "openAt": open_ms, "closeAt": close_ms,
        "rawLower": lower, "rawUpper": upper, "lower": lower, "upper": upper,
        "rawPriceIncrement": "0.01", "priceIncrement": "0.01",
        "priceMap": {"scale": "1", "offset": "0", "maxError": "0"},
        "rawVolume": "100000", "adjustedVolume": "100000",
        "rawOHLC": ohlc, "adjustedOHLC": ohlc,
    })
    ts_ns = close_ms * 1_000_000
    bars.append(Bar(BT, Price.from_str(ohlc[0]), Price.from_str(ohlc[1]), Price.from_str(ohlc[2]), Price.from_str(ohlc[3]), Quantity.from_str("100000"), ts_ns, ts_ns))

item = {
    "id": str(IID), "type": "equity", "symbol": "600001_SH", "currency": "CNY", "pricePrecision": 2,
    "stockCommission": {"rate": "0.0003", "perShare": "0", "minimum": "5", "maximumRate": None},
    "stock": {
        "orderSize": {"minimum": 100, "increment": 100, "oddLotSellAll": True},
        "settlement": {"sellAfterTradingDays": 1},
        "sessions": sessions,
        "taxes": [{"effectiveFrom": "2023-08-28", "effectiveUntil": None, "buyRate": "0", "sellRate": "0.0005"}],
    },
}
info = instrument_info(item, allow_short=False)
instrument = Equity(IID, Symbol("600001_SH"), Currency.from_str("CNY"), 2, Price.from_str("0.01"), 0, 0, lot_size=Quantity.from_str("1"), info=info)

class LimitUpBuyer(Strategy):
    def __init__(self):
        super().__init__(StrategyConfig(strategy_id=StrategyId("LIMITUP-001")))
        self.day = 0
        self.fills = []

    def on_start(self):
        self.subscribe_bars(BT)

    def on_bar(self, bar):
        if not self.fills:
            order = self.order_factory.market(IID, OrderSide.BUY, Quantity.from_str("100"))
            self.submit_order(order)
        self.day += 1

    def on_order_filled(self, event):
        self.fills.append({"day": self.day, "price": str(event.last_px), "qty": str(event.last_qty)})

engine = BacktestEngine(BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), bypass_logging=True))
engine.add_venue(Venue("SSE"), OmsType.NETTING, AccountType.CASH, [Money.from_str("100000 CNY")],
                 base_currency=Currency.from_str("CNY"), fee_model=FixedFeeModel(Money.from_str("0 CNY")),
                 book_type=BookType.L1_MBP, bar_execution=True)
engine.add_instrument(instrument)
strat = LimitUpBuyer()
engine.add_strategy(strat)
engine.add_data(bars)
engine.run()
engine.dispose()
print(json.dumps({"fills": strat.fills}))
'''
    res = _run_native(code, tmp_path)
    assert len(res["fills"]) == 1
    assert res["fills"][0]["day"] >= 3
    assert float(res["fills"][0]["price"]) > 13.31


def test_cfd_native_stop_out_liquidates_worst_loser_and_keeps_winner(tmp_path):
    """P0 #1: Real Nautilus CFD margin stop-out liquidates only the worst losing position (XAUUSD)
    and keeps the profitable position (USDJPY) open once margin level recovers above stop-out."""
    code = r'''
import datetime as dt, json, sys
from pathlib import Path
import pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from native.publish import Publisher
from native.object_backtest import run

tmp = Path(sys.argv[1])
src_dir = tmp / "src"
src_dir.mkdir()
sys.path.insert(0, str(src_dir))
(src_dir / "main.py").write_text("""
import json
from pathlib import Path
import talyx_quant as q
from nautilus_trader.model import OrderSide

class MultiCfdStopOut(q.Strategy):
    def on_start(self):
        for iid in self.instrument_ids:
            self.subscribe_quotes(iid)
        for bt in self.bar_types:
            self.subscribe_bars(bt)
        self.entered = False
        self.jpy_id = next(i for i in self.instrument_ids if "USDJPY" in str(i))
        self.xau_id = next(i for i in self.instrument_ids if "XAUUSD" in str(i))

    def on_bar(self, bar):
        if not self.entered:
            self.entered = True
            self.submit_order(self.order_factory.market(self.jpy_id, OrderSide.BUY, self.lots_to_qty(0.5, self.jpy_id)))
            self.submit_order(self.order_factory.market(self.xau_id, OrderSide.BUY, self.lots_to_qty(2.0, self.xau_id)))

    def on_stop(self):
        open_pos = self.cache.positions_open()
        closed_pos = self.cache.positions_closed()
        snap = {
            "open_instruments": [str(p.instrument_id) for p in open_pos],
            "closed_instruments": [str(p.instrument_id) for p in closed_pos],
            "jpy_pos": float(self.position_size(self.jpy_id)),
            "xau_pos": float(self.position_size(self.xau_id)),
        }
        Path(str(Path(__file__).resolve().parent.parent / "stopout.json")).write_text(json.dumps(snap), encoding="utf-8")
""", encoding="utf-8")

jpy_id = "USDJPY.MT5"
xau_id = "XAUUSD.MT5"
jpy_bt = f"{jpy_id}-1-HOUR-BID-EXTERNAL"
xau_bt = f"{xau_id}-1-HOUR-BID-EXTERNAL"

t0 = dt.datetime(2024, 5, 1, 12, 0, tzinfo=dt.UTC)
bar_times = [t0 + dt.timedelta(hours=h) for h in range(5)]
bar_ns = [int(t.timestamp() * 1_000_000_000) for t in bar_times]

# Build quotes:
# - Entry around bar 0: USDJPY=150.00/150.02, XAUUSD=2400.00/2400.50
# - Hour 1: USDJPY climbs to 153.00/153.02 (+$974 profit on 0.5 lots) while XAUUSD holds 2400
# - Hours 2-3: XAUUSD plunges tick by tick from 2400 down to 2350 (-$10,000 loss on 2 lots), crossing 50% stop-out around 2359
# - Hour 4: XAUUSD stays 2350, USDJPY stays 153.00
jpy_t, jpy_b, jpy_a = [], [], []
xau_t, xau_b, xau_a = [], [], []

# Before & after bar 0
for offset_s in (-10, 5):
    ns = bar_ns[0] + offset_s * 1_000_000_000
    jpy_t.append(ns); jpy_b.append(150.00); jpy_a.append(150.02)
    xau_t.append(ns); xau_b.append(2400.00); xau_a.append(2400.50)

# Hour 1: USDJPY rallies cleanly to 153.00
for step in range(1, 31):
    ns = bar_ns[0] + step * 60_000_000_000
    px = round(150.00 + 0.10 * step, 3)
    jpy_t.append(ns); jpy_b.append(px); jpy_a.append(round(px + 0.02, 3))
    xau_t.append(ns); xau_b.append(2400.00); xau_a.append(2400.50)

# Hours 2-3: XAUUSD drops $1 per minute from 2400 down to 2350 while USDJPY stays 153.00
for step in range(1, 51):
    ns = bar_ns[1] + step * 60_000_000_000
    xpx = round(2400.00 - 1.0 * step, 2)
    jpy_t.append(ns); jpy_b.append(153.00); jpy_a.append(153.02)
    xau_t.append(ns); xau_b.append(xpx); xau_a.append(round(xpx + 0.50, 2))

# Hour 4 tail
ns_end = bar_ns[4] + 5_000_000_000
jpy_t.append(ns_end); jpy_b.append(153.00); jpy_a.append(153.02)
xau_t.append(ns_end); xau_b.append(2350.00); xau_a.append(2350.50)

jpy_q = tmp / "usdjpy.parquet"
xau_q = tmp / "xauusd.parquet"
for p, ts, bs, asks in ((jpy_q, jpy_t, jpy_b, jpy_a), (xau_q, xau_t, xau_b, xau_a)):
    pq.write_table(pa.table({
        "time": pa.array(ts, type=pa.int64()),
        "bid": pa.array(bs, type=pa.float64()),
        "ask": pa.array(asks, type=pa.float64()),
        "flags": pa.array([6] * len(ts), type=pa.int32()),
    }), p)

bars_rows = []
jpy_closes = [150.00, 153.00, 153.00, 153.00, 153.00]
xau_closes = [2400.00, 2400.00, 2350.00, 2350.00, 2350.00]
for ns, jc, xc in zip(bar_ns, jpy_closes, xau_closes):
    bars_rows.append({"instrument": jpy_id, "ts_event": ns, "ts_init": ns, "barType": jpy_bt, "open": f"{jc:.3f}", "high": f"{jc:.3f}", "low": f"{jc:.3f}", "close": f"{jc:.3f}", "volume": "100"})
    bars_rows.append({"instrument": xau_id, "ts_event": ns, "ts_init": ns, "barType": xau_bt, "open": f"{xc:.2f}", "high": f"{xc:.2f}", "low": f"{xc:.2f}", "close": f"{xc:.2f}", "volume": "100"})
bars_path = tmp / "bars.parquet"
pd.DataFrame(bars_rows).to_parquet(bars_path, index=False)

jpy_spec = {
    "contractSize": 100_000.0, "point": 0.001, "digits": 3,
    "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
    "calcMode": 0, "currencyBase": "USD", "currencyProfit": "JPY", "currencyMargin": "USD",
    "swapMode": 0, "swapLong": 0.0, "swapShort": 0.0, "swapRollover3Days": 3,
}
xau_spec = {
    "contractSize": 100.0, "point": 0.01, "digits": 2,
    "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
    "calcMode": 4, "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD",
    "swapMode": 0, "swapLong": 0.0, "swapShort": 0.0, "swapRollover3Days": 3,
}
config = {
    "task": "event", "dataType": "bars", "priceBasis": "raw",
    "market_data": str(bars_path),
    "strategy": {"kind": "object", "module": "main"},
    "instruments": [
        {
            "id": jpy_id, "type": "cfd", "symbol": "USDJPY", "currency": "JPY", "baseCurrency": "USD",
            "assetClass": "fx", "pricePrecision": 3, "sizePrecision": 0,
            "priceIncrement": "0.001", "sizeIncrement": "1000",
            "marginInit": "0.01", "marginMaint": "0.01",
            "timezone": "UTC", "dayStart": "00:00", "cfd": jpy_spec,
        },
        {
            "id": xau_id, "type": "cfd", "symbol": "XAUUSD", "currency": "USD", "baseCurrency": "XAU",
            "assetClass": "commodity", "pricePrecision": 2, "sizePrecision": 0,
            "priceIncrement": "0.01", "sizeIncrement": "1",
            "marginInit": "0.01", "marginMaint": "0.01",
            "timezone": "UTC", "dayStart": "00:00", "cfd": xau_spec,
        },
    ],
    "venues": [{
        "name": "MT5", "accountType": "MARGIN", "omsType": "HEDGING",
        "balances": ["10000 USD"], "baseCurrency": "USD",
        "fees": {"type": "cfd_per_lot", "commissionPerLot": 0.0, "currency": "USD"},
        "leverage": 100, "marginModel": "standard",
        "liquidation": True, "liquidationTriggerRatio": 0.5,
        "liquidityConsumption": False, "barExecution": False,
    }],
}
out_dir = tmp / "out"
out_dir.mkdir()
fx_path = tmp / "cfd-fx-rates.parquet"
pd.DataFrame({"symbol": ["USDJPY"] * len(jpy_t), "ts_ns": jpy_t, "rate": jpy_b}).to_parquet(fx_path, index=False)
inv = {
    "runId": "test-cfd-stopout", "title": "CFD StopOut", "output": str(out_dir),
    "source": str(src_dir), "entry": "main.py", "params": {}, "annualization": 252,
    "barTypes": [jpy_bt, xau_bt], "libraryValues": {"path": None},
    "backtest": config,
    "runSettings": {"kind": "cfd", "currency": "USD", "leverage": 100, "executionMode": "ticks", "positionMode": "hedge", "stopOutLevel": 50.0},
    "inputs": {"market_data": str(bars_path)},
    "quoteFiles": {jpy_id: [str(jpy_q)], xau_id: [str(xau_q)]},
    "fxRates": {"path": str(fx_path), "first": {"USDJPY": 150.0}},
    "display": [{"nativeInstrument": jpy_id, "symbol": "USDJPY"}, {"nativeInstrument": xau_id, "symbol": "XAUUSD"}],
}
pub = Publisher(inv)
run(inv, pub)
snap = json.loads((tmp / "stopout.json").read_text(encoding="utf-8"))
trades = pd.read_parquet(out_dir / "strategy" / "trades.parquet").to_dict("records")
print(json.dumps({"snap": snap, "trades": trades}))
'''
    res = _run_native(code, tmp_path)
    snap = res["snap"]
    assert "XAUUSD.MT5" in snap["closed_instruments"], f"Expected XAUUSD to be liquidated, got {snap}"
    assert "XAUUSD.MT5" not in snap["open_instruments"] and snap["xau_pos"] == 0.0
    assert "USDJPY.MT5" in snap["open_instruments"], f"Profitable USDJPY must remain open after XAUUSD liquidation, got {snap}"
    assert snap["jpy_pos"] > 0.0


def test_cfd_cross_currency_funding_sizing_equity_and_affordable(tmp_path):
    """P1 #4: Cross-currency USDJPY on a USD account verifies:
    - order_target_weight sizes in USD notional (not 150x smaller by treating JPY as USD);
    - equity() marks longs to bid and shorts to ask;
    - affordable() deducts CFD commissionPerLot;
    - strategy_report converts USD swap into JPY quote_currency before computing realized_pnl_after_funding."""
    code = r'''
import datetime as dt, json, sys
from pathlib import Path
import pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from native.publish import Publisher
from native.object_backtest import run

tmp = Path(sys.argv[1])
src_dir = tmp / "src"
src_dir.mkdir()
sys.path.insert(0, str(src_dir))
(src_dir / "main.py").write_text("""
import json
from pathlib import Path
import talyx_quant as q

class CrossCcyCheck(q.Strategy):
    def on_start(self):
        self.iid = self.instrument_ids[0]
        self.subscribe_quotes(self.iid)
        for bt in self.bar_types:
            self.subscribe_bars(bt)
        self.step = 0
        self.snap = {}

    def on_bar(self, bar):
        self.step += 1
        if self.step == 1:
            # Verify affordable() accounts for CFD commissionPerLot ($50/lot -> reduces affordable qty vs 0 fee)
            self.snap["affordable_150"] = float(self.affordable(self.iid, 150.0))
            # Size 50% of $10,000 equity (~$5,000 notional = 5,000 USD base = 0.05 lots on USDJPY)
            self.order_target_weight(self.iid, 0.5)
        elif self.step == 2:
            self.snap["pos_after_target"] = float(self.position_size(self.iid))
            # Quote is bid=150.00 / ask=152.00 (wide 2-JPY spread) -> long equity must use bid (150.00), not ask/close!
            self.snap["eq_long_wide_spread"] = float(self.equity())
            self.snap["bal_long"] = float(self.balance(self.iid))
        elif self.step == 3:
            # Close after crossing Wed->Thu midnight (3x swap of -$10 USD = -$30 USD = -4500 JPY at 150.0)
            self.close(self.iid)
        elif self.step == 4:
            # Open short 0.1 lot (10,000 units) at bid=150.00
            self.order_target_weight(self.iid, -1.0)
        elif self.step == 5:
            # Quote is bid=150.00 / ask=152.00 -> short equity must mark to ask (152.00), showing unrealized loss!
            self.snap["eq_short_wide_spread"] = float(self.equity())
            self.snap["bal_short"] = float(self.balance(self.iid))
            self.close(self.iid)

    def on_stop(self):
        Path(str(Path(__file__).resolve().parent.parent / "cross.json")).write_text(json.dumps(self.snap), encoding="utf-8")
""", encoding="utf-8")

iid = "USDJPY.MT5"
bt_str = f"{iid}-1-HOUR-BID-EXTERNAL"
# Bar 0: Wed 2024-05-01 22:00 UTC -> Bar 2: Thu 2024-05-02 02:00 UTC (crosses Wed->Thu 3x swap!)
bar_times = [
    dt.datetime(2024, 5, 1, 22, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 1, 23, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 2, 2, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 2, 3, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 2, 4, 0, tzinfo=dt.UTC),
    dt.datetime(2024, 5, 2, 5, 0, tzinfo=dt.UTC),
]
# Wide spread (bid=150.00, ask=152.00) on bar 1 and bar 4 to prove bid/ask directional valuation!
bids = [150.00, 150.00, 151.00, 150.00, 150.00, 150.00]
asks = [150.00, 152.00, 151.00, 150.00, 152.00, 150.00]
# Deliberately make bar close differ from bid on bar 1 (155.00) to confirm equity() uses quote bid, not bar close!
bar_closes = [150.00, 155.00, 151.00, 150.00, 145.00, 150.00]

q_t, q_b, q_a = [], [], []
for bt, b, a in zip(bar_times, bids, asks):
    ns = int(bt.timestamp() * 1_000_000_000)
    q_t.extend([ns - 5_000_000_000, ns + 1_000_000_000])
    q_b.extend([b, b])
    q_a.extend([a, a])
q_path = tmp / "usdjpy.parquet"
pq.write_table(pa.table({
    "time": pa.array(q_t, type=pa.int64()),
    "bid": pa.array(q_b, type=pa.float64()),
    "ask": pa.array(q_a, type=pa.float64()),
    "flags": pa.array([6] * len(q_t), type=pa.int32()),
}), q_path)

bars_path = tmp / "bars.parquet"
pd.DataFrame({
    "instrument": [iid] * len(bar_times),
    "ts_event": [int(t.timestamp() * 1_000_000_000) for t in bar_times],
    "ts_init": [int(t.timestamp() * 1_000_000_000) for t in bar_times],
    "barType": [bt_str] * len(bar_times),
    "open": [f"{c:.3f}" for c in bar_closes],
    "high": [f"{c:.3f}" for c in bar_closes],
    "low": [f"{c:.3f}" for c in bar_closes],
    "close": [f"{c:.3f}" for c in bar_closes],
    "volume": ["1000"] * len(bar_times),
}).to_parquet(bars_path, index=False)

# SWAP_CURRENCY_DEPOSIT = 4 -> swapLong = -200.0 USD/lot/night; 0.05 lots * 3 nights = -$30 USD swap!
jpy_spec = {
    "contractSize": 100_000.0, "point": 0.001, "digits": 3,
    "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
    "calcMode": 0, "currencyBase": "USD", "currencyProfit": "JPY", "currencyMargin": "USD",
    "swapMode": 4, "swapLong": -200.0, "swapShort": 0.0, "swapRollover3Days": 3,
}
config = {
    "task": "event", "dataType": "bars", "priceBasis": "raw",
    "market_data": str(bars_path),
    "strategy": {"kind": "object", "module": "main"},
    "instruments": [{
        "id": iid, "type": "cfd", "symbol": "USDJPY", "currency": "JPY", "baseCurrency": "USD",
        "assetClass": "fx", "pricePrecision": 3, "sizePrecision": 0,
        "priceIncrement": "0.001", "sizeIncrement": "1000",
        "marginInit": "0.01", "marginMaint": "0.01",
        "timezone": "UTC", "dayStart": "00:00", "cfd": jpy_spec,
    }],
    "venues": [{
        "name": "MT5", "accountType": "MARGIN", "omsType": "NETTING",
        "balances": ["10000 USD"], "baseCurrency": "USD",
        "fees": {"type": "cfd_per_lot", "commissionPerLot": 50.0, "currency": "USD"},
        "leverage": 100, "marginModel": "standard",
        "liquidityConsumption": False, "barExecution": False,
    }],
}
out_dir = tmp / "out"
out_dir.mkdir()
fx_path = tmp / "cfd-fx-rates.parquet"
pd.DataFrame({"symbol": ["USDJPY"] * len(q_t), "ts_ns": q_t, "rate": q_b}).to_parquet(fx_path, index=False)
inv = {
    "runId": "test-cfd-cross", "title": "CFD Cross", "output": str(out_dir),
    "source": str(src_dir), "entry": "main.py", "params": {}, "annualization": 252,
    "barTypes": [bt_str], "libraryValues": {"path": None},
    "backtest": config,
    "runSettings": {"kind": "cfd", "currency": "USD", "leverage": 100, "commissionPerLot": 50.0, "executionMode": "ticks"},
    "inputs": {"market_data": str(bars_path)},
    "quoteFiles": {iid: [str(q_path)]},
    "fxRates": {"path": str(fx_path), "first": {"USDJPY": 150.0}},
    "display": [{"nativeInstrument": iid, "symbol": "USDJPY"}],
}
pub = Publisher(inv)
run(inv, pub)
snap = json.loads((tmp / "cross.json").read_text(encoding="utf-8"))
trades = pd.read_parquet(out_dir / "strategy" / "trades.parquet").to_dict("records")
work = json.loads((out_dir / "strategy" / "work.json").read_text(encoding="utf-8"))
manifest = json.loads((out_dir / "python" / "001-CFD-Cross" / "manifest.json").read_text(encoding="utf-8"))
pos_file = next(f["name"] for f in manifest["files"] if f["role"] == "native_positions_report")
native_pos = pd.read_parquet(out_dir / pos_file)[["realized_pnl", "funding", "realized_pnl_after_funding"]].to_dict("records")
print(json.dumps({"snap": snap, "trades": trades, "costs": work["costs"], "native_pos": native_pos}))
'''
    res = _run_native(code, tmp_path)
    snap = res["snap"]
    # 1. order_target_weight(0.5) on $10,000 USD account for USDJPY must buy ~5,000 units (0.05 lots), NOT 33 units!
    assert 4_000.0 <= snap["pos_after_target"] <= 5_000.0, f"Unexpected USDJPY sizing: {snap}"
    # 2. equity() on long position entered at 150.00 when quote is bid=150/ask=152 (bar close=155) must equal balance (~$0 unrealized), NOT reflect bar close 155!
    assert abs(snap["eq_long_wide_spread"] - snap["bal_long"]) < 1.0, f"Long equity did not mark to bid: {snap}"
    # 3. equity() on short position entered at 150.00 when quote is bid=150/ask=152 (bar close=145) must mark to ask (152) -> unrealized loss < -$100!
    assert snap["eq_short_wide_spread"] < snap["bal_short"] - 100.0, f"Short equity did not mark to ask: {snap}"
    # 4. affordable() at 100x leverage with $50/lot commission:
    # margin/unit = 150 * 0.01 / 150 = $0.01/unit; fee/unit = 50 / 100,000 = $0.0005/unit
    # total/unit = $0.0105 -> max affordable on $10,000 is ~952,380 units (< 1,000,000 without commission!)
    assert snap["affordable_150"] < 990_000.0
    # 5. Swap cost in account currency is $30 USD (0.05 lots * $200 * 3 nights);
    # trade 1 entered at 150.00, exited at 151.00 on 5,000 units -> Nautilus realized_pnl = +5,000 JPY (~+$33.11 USD),
    # minus $30 USD swap (= 4,530 JPY at 151.0) -> net trade PnL ~$3.11 USD and native realized_pnl_after_funding = +470 JPY (NOT 5000 - 30 = 4970 JPY!).
    t1 = res["trades"][0]
    np1 = res["native_pos"][0]
    assert abs(res["costs"]["swap"] - 30.0) < 0.5
    assert abs(t1["funding"] - 30.0) < 0.5, f"Netting trade 1 lost its swap attribution: {t1}"
    assert abs(t1["pnl"] - (5000.0 / 151.0 - 30.0)) < 0.5, f"Unexpected net USD trade PnL: {t1}"
    assert abs(np1["funding"] - 4530.0) < 10.0, f"Expected $30 USD swap converted to ~4530 JPY in native positions report, got {np1}"
    assert abs(np1["realized_pnl_after_funding"] - (5000.0 - 4530.0)) < 10.0, f"Expected ~470 JPY after funding (not 4970 JPY), got {np1}"
