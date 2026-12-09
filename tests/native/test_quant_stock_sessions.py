"""A stock that starts trading during the run (listed, spun off or renamed) trades from its first bar like any other."""
import json
import os
import subprocess
from pathlib import Path

import pandas as pd
import pytest

from tests.fixtures.strategy.engine import sessions_file
from tests.native.test_nautilus_fees import interpreter

pytestmark = pytest.mark.skipif(not os.environ.get('TALYX_NATIVE_SMOKE'), reason='Set TALYX_NATIVE_SMOKE=1')
QUANT = Path('modules/quant').resolve()
DAY = 86_400_000
BASE = 1704204000000  # 2024-01-02 14:30 UTC


def stock(symbol, first_day, days, *, ohlc=('100', '101', '99', '100'), step='.01', precision=2):
    """A plain stock (no split, no limits) with one session a day from `first_day` to `days - 1`."""
    sessions = [{'sessionDate': pd.Timestamp(BASE + day * DAY, unit='ms').strftime('%Y-%m-%d'), 'openAt': BASE + day * DAY,
                 'closeAt': BASE + day * DAY + 23_400_000, 'rawOHLC': list(ohlc), 'adjustedOHLC': list(ohlc),
                 'rawVolume': '100000', 'adjustedVolume': '100000', 'rawLower': None, 'rawUpper': None, 'lower': None, 'upper': None,
                 'rawPriceIncrement': step, 'priceIncrement': step, 'priceMap': {'scale': '1', 'offset': '0', 'maxError': '0'}}
                for day in range(first_day, days)]
    commission = {'rate': '0', 'perShare': '0', 'minimum': '0', 'maximumRate': None}
    return {'id': symbol + '.SIM_USD', 'type': 'equity', 'symbol': symbol, 'currency': 'USD', 'pricePrecision': precision, 'sizePrecision': 0,
            'priceIncrement': step, 'sizeIncrement': '1', 'stockCommission': commission,
            'stock': {'orderSize': {'minimum': 1, 'increment': 1, 'oddLotSellAll': False}, 'settlement': {'sellAfterTradingDays': 0},
                      'commission': commission, 'sessions': sessions, 'taxes': [], 'corporateActions': [], 'materialVersion': 'test', 'limitations': []}}


def buy_on_first_bar(tmp_path, instruments):
    """Runs a strategy that buys 10 of each stock at its first bar; the native orders report."""
    return run_stocks(tmp_path, instruments, '''
import talyx_quant as q
from nautilus_trader.model import OrderSide, Quantity
class BuyOnFirstBar(q.Strategy):
    def __init__(self):
        super().__init__()
        self.bought = set()
    def on_start(self):
        for kind in self.bar_types:
            self.subscribe_bars(kind)
    def on_bar(self, bar):
        instrument = bar.bar_type.instrument_id
        if instrument not in self.bought:
            self.bought.add(instrument)
            self.submit_order(self.order_factory.market(instrument, OrderSide.BUY, Quantity.from_str('10')))
''')


def run_stocks(tmp_path, instruments, code):
    """Runs the strategy `code` on the stocks the way the Host does (no run settings); the native orders report."""
    source, output = tmp_path / 'source', tmp_path / 'output'
    source.mkdir()
    output.mkdir()
    (source / 'strategy.py').write_text(code, encoding='utf8')
    rows, kinds = [], []
    for item in instruments:
        kind = item['id'] + '-1-DAY-LAST-EXTERNAL'
        kinds.append(kind)
        for session in item['stock']['sessions']:
            rows.append({'instrument': item['id'], 'barType': kind, **dict(zip(('open', 'high', 'low', 'close'), session['adjustedOHLC'], strict=True)),
                         'volume': session['adjustedVolume'], 'ts_event': session['closeAt'] * 1_000_000, 'ts_init': session['closeAt'] * 1_000_000})
    bars = tmp_path / 'bars.parquet'
    pd.DataFrame(rows).to_parquet(bars, index=False)
    config = {'engine': 'nautilus', 'task': 'event', 'dataType': 'bars', 'timezone': 'UTC', 'priceBasis': 'split_dividend', 'instruments': instruments,
              'venues': [{'name': 'SIM_USD', 'accountType': 'CASH', 'omsType': 'NETTING', 'balances': ['100000 USD'], 'fees': {'type': 'instrument_conditions'}, 'leverage': 1}],
              'strategy': {'kind': 'object', 'module': 'strategy'}}
    invocation = {'runId': 'late-listing', 'title': 'Late listing', 'workbench': 'strategy', 'entry': 'strategy.py', 'source': str(source), 'output': str(output),
                  'library': None, 'materials': [{'role': 'market_data', 'path': str(bars)}], 'mode': 'run', 'operation': 'strategy.backtest', 'options': {},
                  'sourceRefs': [], 'annualization': 252, 'barTypes': kinds, 'params': {}, 'backtest': config, 'recipeRef': None,
                  'libraryValues': {'path': None, 'items': []}, 'models': [], 'index': None}
    invocation['stockSessions'] = sessions_file(tmp_path, instruments)
    path = tmp_path / 'invocation.json'
    path.write_text(json.dumps(invocation), encoding='utf8')
    done = subprocess.run([str(interpreter()), '-B', str(QUANT / 'native/object_worker.py'), str(path)], cwd=source, capture_output=True, text=True,
                          encoding='utf8', timeout=120)
    result = json.loads((output / 'result-index.json').read_text(encoding='utf8'))
    assert result['status'] == 'completed', (result.get('failure'), done.stderr[-2000:])
    return pd.read_parquet(output / next(item for item in result['artifacts'] if item['title'] == 'Orders')['name'])


def test_a_stock_listed_months_into_the_run_fills_its_orders(tmp_path):
    # LATE's first session is 100 days in, past the two months of sessions the venue is given at the start.
    orders = buy_on_first_bar(tmp_path, [stock('EARLY', 0, 110), stock('LATE', 100, 110)])
    assert sorted(orders['status']) == ['FILLED', 'FILLED'], orders[['instrument_id', 'status']].to_string()


def test_a_price_step_that_is_not_a_power_of_ten_fills_on_its_multiples(tmp_path):
    # A Hong Kong step of 0.05 under adjusted prices with four places: the cost-moved price must land on a multiple of the step, or the venue
    # skips the fill and the order stays submitted for the rest of the run.
    orders = buy_on_first_bar(tmp_path, [stock('STEP', 0, 5, ohlc=('85.0067', '85.4832', '82.2431', '82.8625'), step='0.0500', precision=4)])
    assert list(orders['status']) == ['FILLED'], orders[['instrument_id', 'status']].to_string()
    assert float(orders['avg_px'].iloc[0]) / 0.05 == pytest.approx(round(float(orders['avg_px'].iloc[0]) / 0.05)), orders['avg_px'].to_string()


def test_ashare_consecutive_one_price_limit_up_cannot_buy_until_board_opens(tmp_path):
    """A-share consecutive one-price limit-up (open == high == low == close == upper)
    blocks buys on every locked day and fills on the board-opening day."""
    root = Path(__file__).resolve().parents[2]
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
    script = tmp_path / "scenario.py"
    script.write_text(code, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{root};{root / 'sdk'};{root / 'modules' / 'quant'}"
    completed = subprocess.run(
        [str(interpreter()), "-B", str(script), str(tmp_path)],
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert completed.returncode == 0, f"STDOUT:\n{completed.stdout[-2000:]}\nSTDERR:\n{completed.stderr[-3000:]}"
    res = json.loads(completed.stdout.strip().splitlines()[-1])
    assert len(res["fills"]) == 1
    assert res["fills"][0]["day"] >= 3
    assert float(res["fills"][0]["price"]) > 13.31
