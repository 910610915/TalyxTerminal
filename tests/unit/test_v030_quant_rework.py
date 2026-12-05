"""0.3.0 Rework tests for Quant (P0-10, P1-1, P1-2, P1-15, P2-8, P2-9, AI anchor)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parents[2]
QUANT = ROOT / "modules" / "quant"
if str(QUANT) not in sys.path:
    sys.path.insert(0, str(QUANT))


def _find_nautilus_python() -> str | None:
    """Locate a Python interpreter with `nautilus_trader` installed (current env or repo native-smoke env)."""
    try:
        import nautilus_trader  # noqa: F401
        return sys.executable
    except ImportError:
        pass
    candidates = [
        *sorted((ROOT / "output" / "native-smoke").glob("strategy-*/Scripts/python.exe")),
        *sorted((ROOT / "output" / "release-cache").glob("*/data-seed/python-environments/*/Scripts/python.exe")),
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _run_in_nautilus(script: str, tmp_path: Path) -> dict:
    py = _find_nautilus_python()
    if py is None:
        pytest.skip("nautilus_trader strategy environment not available")
    env = {
        **os.environ,
        "PYTHONPATH": str(QUANT) + os.pathsep + str(ROOT),
        "TEMP": str(tmp_path),
        "TMP": str(tmp_path),
        "PYTHONUTF8": "1",
    }
    proc = subprocess.run(
        [py, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"Nautilus runner failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    last_line = [line for line in proc.stdout.splitlines() if line.strip()][-1]
    return json.loads(last_line)


# --------------------------------------------------------------------------- P0-10: Cross-currency CFD FX & Report
def test_p0_10_resolve_and_freeze_cfd_fx_for_single_broker_cross_currency(tmp_path):
    from modules.quant.backend.object_data import freeze_cfd_fx_rates, resolve_cfd_fx_pairs

    usdjpy_inst = {
        "instrumentId": "mt5:demo:USDJPY", "venueId": "mt5:demo", "symbol": "USDJPY", "displaySymbol": "USDJPY",
        "marketType": "cfd", "assetClass": "fx", "base": "USD", "quote": "JPY", "currency": "JPY",
    }
    eurgbp_inst = {
        "instrumentId": "mt5:demo:EURGBP", "venueId": "mt5:demo", "symbol": "EURGBP", "displaySymbol": "EURGBP",
        "marketType": "cfd", "assetClass": "fx", "base": "EUR", "quote": "GBP", "currency": "GBP",
    }
    xauusd_inst = {
        "instrumentId": "mt5:demo:XAUUSD", "venueId": "mt5:demo", "symbol": "XAUUSD", "displaySymbol": "XAUUSD",
        "marketType": "cfd", "assetClass": "precious_metal", "base": "XAU", "quote": "USD", "currency": "USD",
    }
    catalog = {
        "EURUSD": {"instrumentId": "mt5:demo:EURUSD", "venueId": "mt5:demo", "symbol": "EURUSD", "displaySymbol": "EURUSD", "base": "EUR", "quote": "USD"},
        "GBPUSD": {"instrumentId": "mt5:demo:GBPUSD", "venueId": "mt5:demo", "symbol": "GBPUSD", "displaySymbol": "GBPUSD", "base": "GBP", "quote": "USD"},
    }

    class FakeCtx:
        async def call(self, action, params):
            if action == "market.instruments.search":
                q = params["query"].split(":")[-1].upper()
                hits = [item for sym, item in catalog.items() if sym == q]
                return {"results": [{"instrument": item} for item in hits]}
            raise AssertionError(f"Unexpected call {action}")

    ctx = FakeCtx()

    # 1. USD account running USDJPY -> self-resolves USDJPY (invert=True for JPY->USD)
    src_usdjpy = [{"instrument": usdjpy_inst, "nativeInstrument": "USDJPY.MT5_DEMO",
                   "cfd": {"currencyBase": "USD", "currencyProfit": "JPY", "currencyMargin": "USD"}}]
    pairs_jpy = asyncio.run(resolve_cfd_fx_pairs(ctx, src_usdjpy, "USD"))
    assert ("mt5:demo", "JPY") in pairs_jpy
    assert pairs_jpy[("mt5:demo", "JPY")]["symbol"] == "USDJPY"
    assert pairs_jpy[("mt5:demo", "JPY")]["invert"] is True

    # 2. USD account running EURGBP -> resolves both EURUSD and GBPUSD on same venue
    src_eurgbp = [{"instrument": eurgbp_inst, "nativeInstrument": "EURGBP.MT5_DEMO",
                   "cfd": {"currencyBase": "EUR", "currencyProfit": "GBP", "currencyMargin": "EUR"}}]
    pairs_eg = asyncio.run(resolve_cfd_fx_pairs(ctx, src_eurgbp, "USD"))
    assert pairs_eg[("mt5:demo", "GBP")]["symbol"] == "GBPUSD"
    assert pairs_eg[("mt5:demo", "EUR")]["symbol"] == "EURUSD"

    # 3. EUR account running XAUUSD -> resolves EURUSD (invert=True for USD->EUR)
    src_xau_eur = [{"instrument": xauusd_inst, "nativeInstrument": "XAUUSD.MT5_DEMO",
                    "cfd": {"currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}}]
    pairs_xau = asyncio.run(resolve_cfd_fx_pairs(ctx, src_xau_eur, "EUR"))
    assert pairs_xau[("mt5:demo", "USD")]["symbol"] == "EURUSD"
    assert pairs_xau[("mt5:demo", "USD")]["invert"] is True

    # Freeze USDJPY from bars.parquet (single broker) and verify `first`, `latest`, and `pairs`
    d0 = int(pd.Timestamp("2024-05-01T00:00:00Z").value)
    d1 = int(pd.Timestamp("2024-05-02T00:00:00Z").value)
    pd.DataFrame({
        "instrument": ["USDJPY.MT5_DEMO", "USDJPY.MT5_DEMO"],
        "ts_event": [d0, d1],
        "close": [150.0, 152.0],
    }).to_parquet(tmp_path / "bars.parquet", index=False)
    frozen = asyncio.run(freeze_cfd_fx_rates(ctx, pairs_jpy, src_usdjpy, d0 // 1_000_000, d1 // 1_000_000, tmp_path))
    assert frozen is not None
    assert frozen["first"]["USDJPY"] == pytest.approx(150.0)
    assert frozen["latest"]["USDJPY"] == pytest.approx(152.0)
    assert any(p["symbol"] == "USDJPY" and p["base"] == "USD" and p["quote"] == "JPY" for p in frozen["pairs"])


def test_p0_10_strategy_report_single_broker_cross_currency_without_accounts_section(tmp_path):
    """Report.equity_series / fill_rows / trade_rows must convert cross-currency CFD PnL/notional using fxRates
    even when `invocation["accounts"]` is absent (len(accounts) == 1)."""
    from native.strategy_costs import Ledger, Prices
    from native.strategy_report import Report

    days = pd.date_range("2024-05-01", periods=3, tz="UTC")
    ts_ns = [int((d + pd.Timedelta(hours=12)).value) for d in days]
    fx_path = tmp_path / "cfd-fx-rates.parquet"
    pq.write_table(pa.table({
        "symbol": ["USDJPY", "USDJPY", "GBPUSD", "GBPUSD", "EURUSD", "EURUSD"],
        "ts_ns": [ts_ns[0] - 86_400_000_000_000, ts_ns[2], ts_ns[0] - 86_400_000_000_000, ts_ns[2], ts_ns[0] - 86_400_000_000_000, ts_ns[2]],
        "rate": [150.0, 150.0, 1.25, 1.25, 1.10, 1.10],
    }), fx_path)

    for acct_ccy, inst_id, base_ccy, quote_ccy, open_px, close_px, qty, pnl_native, expected_pnl_acct in [
        ("USD", "USDJPY.MT5_DEMO", "USD", "JPY", 150.0, 151.5, 10_000.0, "15000 JPY", 100.0),
        ("USD", "EURGBP.MT5_DEMO", "EUR", "GBP", 0.86, 0.87, 10_000.0, "100 GBP", 125.0),
        ("EUR", "XAUUSD.MT5_DEMO", "XAU", "USD", 2400.0, 2411.0, 10.0, "110 USD", 100.0),
    ]:
        frame = pd.DataFrame({
            "instrument": [inst_id] * 3,
            "barType": [f"{inst_id}-1-DAY-LAST-EXTERNAL"] * 3,
            "ts_event": ts_ns,
            "ts_init": ts_ns,
            "open": [open_px, open_px, close_px],
            "high": [close_px, close_px, close_px],
            "low": [open_px, open_px, open_px],
            "close": [open_px, close_px, close_px],
            "volume": [100.0, 100.0, 100.0],
        })
        eq_df = pd.DataFrame([
            {"timestampNs": str(t), "account": "MT5_DEMO-001", "currency": acct_ccy, "equityNumeric": 10_000.0 + (expected_pnl_acct if idx == 2 else 0.0), "valuation": "complete"}
            for idx, t in enumerate(ts_ns)
        ])
        pos_df = pd.DataFrame([{
            "position_id": "P-1", "instrument_id": inst_id, "entry": "BUY",
            "ts_opened": ts_ns[0], "ts_closed": ts_ns[2],
            "avg_px_open": open_px, "avg_px_close": close_px,
            "peak_qty": qty, "quantity": qty, "realized_pnl": pnl_native,
            "opening_order_id": "O-1", "closing_order_id": "O-2", "events": [],
        }])
        fills_df = pd.DataFrame([
            {"instrument_id": inst_id, "client_order_id": "O-1", "order_side": "BUY", "last_px": open_px, "last_qty": qty, "ts_event": ts_ns[0], "commission": f"0 {acct_ccy}"},
            {"instrument_id": inst_id, "client_order_id": "O-2", "order_side": "SELL", "last_px": close_px, "last_qty": qty, "ts_event": ts_ns[2], "commission": f"0 {acct_ccy}"},
        ])
        engine = SimpleNamespace(
            generate_positions_report=lambda _p=pos_df: _p,
            generate_fills_report=lambda _f=fills_df: _f,
            cache=SimpleNamespace(orders=lambda: []),
        )
        config = {
            "venues": [{"name": "MT5_DEMO", "balances": [f"10000 {acct_ccy}"], "baseCurrency": acct_ccy}],
            "instruments": [{"id": inst_id, "type": "cfd", "currency": quote_ccy, "baseCurrency": base_ccy}],
        }
        # Deliberately omit `invocation["accounts"]` to verify single-broker cross-currency fxRates fallback!
        invocation = {"fxRates": {"path": str(fx_path)}}
        rep = Report(engine, None, config, invocation, frame, {"Account equity": eq_df}, Ledger(), Prices(frame, 252), 252, {inst_id: inst_id})
        eq = rep.equity_series()
        assert float(eq.iloc[-1]) == pytest.approx(10_000.0 + expected_pnl_acct)
        trades = rep.trade_rows()
        assert len(trades) == 1
        assert trades[0]["pnl"] == pytest.approx(expected_pnl_acct, rel=1e-6)


def test_p0_10_nautilus_end_to_end_cross_currency_cfd_backtests(tmp_path):
    """Real Nautilus `run_one()` end-to-end backtests for USD/USDJPY, USD/EURGBP, and EUR/XAUUSD."""
    script = f"""
import json, pathlib, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from native.strategy_research import run_one
from native.publish import Publisher

root = pathlib.Path({str(tmp_path)!r})
out = {{}}

def run_case(label, acct_ccy, sym, base_ccy, quote_ccy, asset_class, cs, point, digits, open_px, close_px, fx_rows):
    d = root / label
    (d / "src").mkdir(parents=True)
    (d / "out").mkdir(parents=True)
    inst_id = f"{{sym}}.MT5_DEMO"
    bt = f"{{inst_id}}-1-HOUR-LAST-EXTERNAL"
    (d / "src" / "strat.py").write_text(f'''
import talyx_quant as q
from nautilus_trader.model import OrderSide

class CrossStrat(q.Strategy):
    def on_start(self):
        self.subscribe_bars(self.bar_type)
        self.step = 0
    def on_bar(self, bar):
        self.step += 1
        if self.step == 1:
            qty = self.lots_to_qty(0.1)
            self.submit_order(self.order_factory.market(self.instrument_id, OrderSide.BUY, qty))
        elif self.step == 3:
            self.close_all_positions(self.instrument_id)
''', encoding="utf-8")

    t0 = int(pd.Timestamp("2024-05-01T00:00:00Z").value)
    hr = 3_600_000_000_000
    bars = []
    quotes_t, quotes_b, quotes_a, quotes_f = [], [], [], []
    prices = [open_px, open_px, close_px, close_px, close_px]
    for i, px in enumerate(prices):
        ts_open = t0 + i * hr
        ts_close = ts_open + hr
        bars.append({{"instrument": inst_id, "barType": bt, "ts_event": ts_close, "ts_init": ts_close,
                      "open": f"{{px:.{{digits}}f}}", "high": f"{{px:.{{digits}}f}}", "low": f"{{px:.{{digits}}f}}", "close": f"{{px:.{{digits}}f}}", "volume": "100"}})
        for sec in (0, 1800, 3599):
            quotes_t.append(ts_open + sec * 1_000_000_000)
            quotes_b.append(float(px))
            quotes_a.append(float(px))
            quotes_f.append(6)
    bars_path = d / "bars.parquet"
    pd.DataFrame(bars).to_parquet(bars_path, index=False)
    q_path = d / "quotes.parquet"
    pq.write_table(pa.table({{"time": pa.array(quotes_t, type=pa.int64()), "bid": pa.array(quotes_b, type=pa.float64()),
                              "ask": pa.array(quotes_a, type=pa.float64()), "flags": pa.array(quotes_f, type=pa.int32())}}), q_path)
    fx_path = d / "fx.parquet"
    pq.write_table(pa.table({{
        "symbol": pa.array([r[0] for r in fx_rows], type=pa.string()),
        "ts_ns": pa.array([r[1] for r in fx_rows], type=pa.int64()),
        "rate": pa.array([r[2] for r in fx_rows], type=pa.float64()),
    }}), fx_path)
    inc = f"{{point:.{{digits}}f}}"
    config = {{
        "engine": "nautilus", "name": label, "task": "event", "dataType": "bars", "timezone": "UTC", "priceBasis": "raw",
        "instruments": [{{
            "id": inst_id, "type": "cfd", "symbol": sym, "currency": quote_ccy, "baseCurrency": base_ccy,
            "assetClass": asset_class, "pricePrecision": digits, "sizePrecision": 0,
            "priceIncrement": inc, "sizeIncrement": str(int(cs * 0.01)),
            "marginInit": "0.01", "marginMaint": "0.01", "timezone": "UTC", "dayStart": "00:00",
            "cfd": {{"contractSize": float(cs), "point": float(point), "digits": digits, "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
                    "currencyBase": base_ccy, "currencyProfit": quote_ccy, "currencyMargin": base_ccy if asset_class == "fx" else quote_ccy,
                    "swapMode": 0, "swapLong": 0.0, "swapShort": 0.0, "swapRollover3Days": 3}},
        }}],
        "venues": [{{
            "name": "MT5_DEMO", "accountType": "MARGIN", "omsType": "HEDGING",
            "balances": [f"10000 {{acct_ccy}}"], "baseCurrency": acct_ccy,
            "fees": {{"type": "cfd_per_lot", "commissionPerLot": 0.0, "currency": acct_ccy}},
            "leverage": 100.0, "marginModel": "standard", "liquidityConsumption": False, "barExecution": False,
        }}],
        "strategy": {{"kind": "object", "module": "strat"}},
    }}
    invocation = {{
        "runId": label, "title": label, "source": str(d / "src"), "output": str(d / "out"),
        "entry": "strat.py", "annualization": 252, "barTypes": [bt], "params": {{}},
        "materials": [{{"role": "market_data", "path": str(bars_path)}}],
        "libraryValues": {{"path": None, "items": []}},
        "quoteFiles": {{inst_id: [str(q_path)]}},
        "fxRates": {{"path": str(fx_path)}},
        "runSettings": {{"capital": 10000, "currency": acct_ccy, "executionMode": "ticks", "costs": {{"commissionPerLot": 0.0}}, "exchange": {{"leverage": 100, "positionMode": "hedge"}}}},
        "benchmark": {{"kind": "none"}}, "riskFree": {{"basis": "zero"}},
        "display": [{{"nativeInstrument": inst_id, "symbol": sym}}],
    }}
    import sys as _sys
    _sys.path.insert(0, str(d / "src"))
    pub = Publisher(invocation)
    run_one(invocation, pub, config, label)
    work = json.loads((d / "out" / "strategy" / "work.json").read_text(encoding="utf-8"))
    trades = pd.read_parquet(d / "out" / "strategy" / "trades.parquet").to_dict("records")
    out[label] = {{"currency": work["currency"], "net": work["costs"]["net"], "trades": len(trades), "pnl": trades[0]["pnl"] if trades else None}}

t_pre = int(pd.Timestamp("2024-04-30T00:00:00Z").value)
t_end = int(pd.Timestamp("2024-05-02T00:00:00Z").value)
# 1. USD account running USDJPY: 0.1 lot = 10,000 USD; move 150 -> 151.5 = +15,000 JPY / 151.5 = +99.0099 USD
run_case("usd_usdjpy", "USD", "USDJPY", "USD", "JPY", "fx", 100_000, 0.001, 3, 150.0, 151.5, [("USDJPY", t_pre, 150.0), ("USDJPY", t_end, 151.5)])
# 2. USD account running EURGBP: 0.1 lot = 10,000 EUR; move 0.86 -> 0.87 = +100 GBP * 1.25 = +125.00 USD
run_case("usd_eurgbp", "USD", "EURGBP", "EUR", "GBP", "fx", 100_000, 0.00001, 5, 0.86, 0.87, [("GBPUSD", t_pre, 1.25), ("GBPUSD", t_end, 1.25), ("EURUSD", t_pre, 1.075), ("EURUSD", t_end, 1.0875)])
# 3. EUR account running XAUUSD: 0.1 lot = 10 oz; move 2400 -> 2411 = +110 USD / 1.10 = +100.00 EUR
run_case("eur_xauusd", "EUR", "XAUUSD", "XAU", "USD", "precious_metal", 100, 0.01, 2, 2400.0, 2411.0, [("EURUSD", t_pre, 1.10), ("EURUSD", t_end, 1.10)])
print(json.dumps(out))
"""
    res = _run_in_nautilus(script, tmp_path)
    assert res["usd_usdjpy"]["currency"] == "USD" and res["usd_usdjpy"]["trades"] == 1
    assert res["usd_usdjpy"]["net"] == pytest.approx(15_000.0 / 151.5, rel=1e-2)
    assert res["usd_eurgbp"]["currency"] == "USD" and res["usd_eurgbp"]["trades"] == 1
    assert res["usd_eurgbp"]["net"] == pytest.approx(125.0, rel=1e-2)
    assert res["eur_xauusd"]["currency"] == "EUR" and res["eur_xauusd"]["trades"] == 1
    assert res["eur_xauusd"]["net"] == pytest.approx(100.0, rel=1e-2)


# --------------------------------------------------------------------------- P1-1: CFD Hedge Swap + Open-At-End Swap
def test_p1_1_hedge_dual_positions_and_open_at_end_swap_nautilus(tmp_path):
    """In HEDGING mode, opening both Long and Short simultaneously must NEVER cancel each other's swap queues,
    and an open position remaining at backtest end must accrue its swap into costs.swap, trade.funding/pnl, and equity."""
    script = f"""
import json, pathlib, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from native.strategy_research import run_one
from native.publish import Publisher

d = pathlib.Path({str(tmp_path)!r}) / "hedge_swap"
(d / "src").mkdir(parents=True)
(d / "out").mkdir(parents=True)
inst_id = "EURUSD.MT5_DEMO"
bt = f"{{inst_id}}-1-DAY-LAST-EXTERNAL"

# Strategy:
# - Day 1 (2024-04-29 Mon): open BOTH Long 1.0 lot AND Short 1.0 lot (HEDGING!)
# - Day 2 (2024-04-30 Tue): hold both overnight (1 night Mon->Tue)
# - Day 3 (2024-05-01 Wed): close ONLY Long position (2 nights: Mon->Tue=1, Tue->Wed=1 => 2 nights * -10 = -20 USD)
# - Day 4 (2024-05-02 Thu): end of backtest with Short STILL OPEN!
#   Short held Mon->Tue (1) + Tue->Wed (1) + Wed->Thu (3x rollover!) = 5 nights * -4 USD = -20 USD unsettled open swap!
(d / "src" / "strat.py").write_text('''
import talyx_quant as q
from nautilus_trader.model import OrderSide, PositionSide

class HedgeSwapStrat(q.Strategy):
    def on_start(self):
        self.subscribe_bars(self.bar_type)
        self.day = 0
    def on_bar(self, bar):
        self.day += 1
        iid = self.instrument_id
        if self.day == 1:
            qty = self.lots_to_qty(1.0)
            self.submit_order(self.order_factory.market(iid, OrderSide.BUY, qty))
            self.submit_order(self.order_factory.market(iid, OrderSide.SELL, qty))
        elif self.day == 3:
            for pos in self.cache.positions_open(instrument_id=iid):
                if pos.side == PositionSide.LONG:
                    self.close_position(pos)
''', encoding="utf-8")

days = ["2024-04-29", "2024-04-30", "2024-05-01", "2024-05-02"]
bars = []
qt, qb, qa, qf = [], [], [], []
for day_str in days:
    t_open = int(pd.Timestamp(day_str + "T00:00:00Z").value)
    t_mid = int(pd.Timestamp(day_str + "T12:00:00Z").value)
    t_close = int(pd.Timestamp(day_str + "T23:59:00Z").value)
    bars.append({{"instrument": inst_id, "barType": bt, "ts_event": t_mid, "ts_init": t_mid,
                  "open": "1.10000", "high": "1.10000", "low": "1.10000", "close": "1.10000", "volume": "100"}})
    for t in (t_open, t_mid, t_close):
        qt.append(t); qb.append(1.10000); qa.append(1.10000); qf.append(6)

bars_path = d / "bars.parquet"
pd.DataFrame(bars).to_parquet(bars_path, index=False)
q_path = d / "quotes.parquet"
pq.write_table(pa.table({{"time": pa.array(qt, type=pa.int64()), "bid": pa.array(qb, type=pa.float64()),
                          "ask": pa.array(qa, type=pa.float64()), "flags": pa.array(qf, type=pa.int32())}}), q_path)

config = {{
    "engine": "nautilus", "name": "hedge_swap", "task": "event", "dataType": "bars", "timezone": "UTC", "priceBasis": "raw",
    "instruments": [{{
        "id": inst_id, "type": "cfd", "symbol": "EURUSD", "currency": "USD", "baseCurrency": "EUR",
        "assetClass": "fx", "pricePrecision": 5, "sizePrecision": 0,
        "priceIncrement": "0.00001", "sizeIncrement": "1000",
        "marginInit": "0.01", "marginMaint": "0.01", "timezone": "UTC", "dayStart": "00:00",
        "cfd": {{"contractSize": 100000.0, "point": 0.00001, "digits": 5, "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
                "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR",
                "swapMode": 1, "swapLong": -10.0, "swapShort": -4.0, "swapRollover3Days": 3}},
    }}],
    "venues": [{{
        "name": "MT5_DEMO", "accountType": "MARGIN", "omsType": "HEDGING",
        "balances": ["10000 USD"], "baseCurrency": "USD",
        "fees": {{"type": "cfd_per_lot", "commissionPerLot": 0.0, "currency": "USD"}},
        "leverage": 100.0, "marginModel": "standard", "liquidityConsumption": False, "barExecution": False,
    }}],
    "strategy": {{"kind": "object", "module": "strat"}},
}}
invocation = {{
    "runId": "hedge_swap", "title": "hedge_swap", "source": str(d / "src"), "output": str(d / "out"),
    "entry": "strat.py", "annualization": 252, "barTypes": [bt], "params": {{}},
    "materials": [{{"role": "market_data", "path": str(bars_path)}}],
    "libraryValues": {{"path": None, "items": []}},
    "quoteFiles": {{inst_id: [str(q_path)]}},
    "runSettings": {{"capital": 10000, "currency": "USD", "executionMode": "ticks", "costs": {{"commissionPerLot": 0.0}}, "exchange": {{"leverage": 100, "positionMode": "hedge"}}}},
    "benchmark": {{"kind": "none"}}, "riskFree": {{"basis": "zero"}},
    "display": [{{"nativeInstrument": inst_id, "symbol": "EURUSD"}}],
}}
import sys as _sys
_sys.path.insert(0, str(d / "src"))
pub = Publisher(invocation)
run_one(invocation, pub, config, "hedge_swap")
work = json.loads((d / "out" / "strategy" / "work.json").read_text(encoding="utf-8"))
trades = pd.read_parquet(d / "out" / "strategy" / "trades.parquet").to_dict("records")
print(json.dumps({{
    "swap": work["costs"]["swap"],
    "fees": work["costs"]["fees"],
    "net": work["costs"]["net"],
    "end_equity": work["equity"][-1][1],
    "trades": [{{"side": t["side"], "exitBy": t["exitBy"], "funding": t["funding"], "pnl": t["pnl"]}} for t in trades],
}}))
"""
    res = _run_in_nautilus(script, tmp_path)
    # Long closed on Wed (Mon->Tue=1, Tue->Wed=1 => 2 nights * 10 USD = 20 USD cost)
    # Short still open at Thu (Mon->Tue=1, Tue->Wed=1, Wed->Thu=3 => 5 nights * 4 USD = 20 USD cost)
    assert res["fees"] == pytest.approx(0.0, abs=1e-6)
    assert res["swap"] == pytest.approx(40.0, abs=1e-4)
    assert res["net"] == pytest.approx(-40.0, abs=1e-4)
    assert res["end_equity"] == pytest.approx(9960.0, abs=1e-3)
    by_side = {t["side"]: t for t in res["trades"]}
    assert by_side["Long"]["funding"] == pytest.approx(20.0, abs=1e-4)
    assert by_side["Long"]["pnl"] == pytest.approx(-20.0, abs=1e-4)
    assert by_side["Short"]["exitBy"] == "open at the end"
    assert by_side["Short"]["funding"] == pytest.approx(20.0, abs=1e-4)
    assert by_side["Short"]["pnl"] == pytest.approx(-20.0, abs=1e-4)


# --------------------------------------------------------------------------- P1-2: M1 executionMode on 1m bars zero +1m look-ahead
def test_p1_2_cfd_m1_mode_on_1m_bars_fills_on_next_bar_open(tmp_path):
    """When executionMode='m1' and timeframe='1m' (m1BarsPath=None), synthetic quotes must use openNs = closeNs - 60s
    so an on_bar() market order fills on the NEXT 1m bar's open, never peeking into the current bar's past OHLC."""
    script = f"""
import json, pathlib, pandas as pd
from native.strategy_research import run_one
from native.publish import Publisher

d = pathlib.Path({str(tmp_path)!r}) / "m1_1m"
(d / "src").mkdir(parents=True)
(d / "out").mkdir(parents=True)
inst_id = "EURUSD.MT5_DEMO"
bt = f"{{inst_id}}-1-MINUTE-LAST-EXTERNAL"

(d / "src" / "strat.py").write_text('''
import talyx_quant as q
from nautilus_trader.model import OrderSide

class M1OrderStrat(q.Strategy):
    def on_start(self):
        self.subscribe_bars(self.bar_type)
        self.n = 0
    def on_bar(self, bar):
        self.n += 1
        if self.n == 1:
            self.submit_order(self.order_factory.market(self.instrument_id, OrderSide.BUY, self.lots_to_qty(0.1)))
        elif self.n == 2:
            self.close_all_positions(self.instrument_id)
''', encoding="utf-8")

t0 = int(pd.Timestamp("2024-05-01T10:00:00Z").value)
m = 60_000_000_000
# Bar 1 [10:00, 10:01]: open=1.10000, close=1.10100 (closeNs = 10:01:00)
# Bar 2 [10:01, 10:02]: open=1.10500, close=1.10600 (closeNs = 10:02:00)
# Bar 3 [10:02, 10:03]: open=1.10800, close=1.10900 (closeNs = 10:03:00)
bars = [
    {{"instrument": inst_id, "barType": bt, "ts_event": t0 + m,     "ts_init": t0 + m,     "open": "1.10000", "high": "1.10200", "low": "1.09900", "close": "1.10100", "volume": "10", "spread": 10.0}},
    {{"instrument": inst_id, "barType": bt, "ts_event": t0 + 2 * m, "ts_init": t0 + 2 * m, "open": "1.10500", "high": "1.10700", "low": "1.10400", "close": "1.10600", "volume": "10", "spread": 10.0}},
    {{"instrument": inst_id, "barType": bt, "ts_event": t0 + 3 * m, "ts_init": t0 + 3 * m, "open": "1.10800", "high": "1.10900", "low": "1.10700", "close": "1.10900", "volume": "10", "spread": 10.0}},
]
bars_path = d / "bars.parquet"
pd.DataFrame(bars).to_parquet(bars_path, index=False)

config = {{
    "engine": "nautilus", "name": "m1_1m", "task": "event", "dataType": "bars", "timezone": "UTC", "priceBasis": "raw",
    "instruments": [{{
        "id": inst_id, "type": "cfd", "symbol": "EURUSD", "currency": "USD", "baseCurrency": "EUR",
        "assetClass": "fx", "pricePrecision": 5, "sizePrecision": 0,
        "priceIncrement": "0.00001", "sizeIncrement": "1000",
        "marginInit": "0.01", "marginMaint": "0.01", "timezone": "UTC", "dayStart": "00:00",
        "cfd": {{"contractSize": 100000.0, "point": 0.00001, "digits": 5, "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
                "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR",
                "swapMode": 0, "swapLong": 0.0, "swapShort": 0.0, "swapRollover3Days": 3}},
    }}],
    "venues": [{{
        "name": "MT5_DEMO", "accountType": "MARGIN", "omsType": "HEDGING",
        "balances": ["10000 USD"], "baseCurrency": "USD",
        "fees": {{"type": "cfd_per_lot", "commissionPerLot": 0.0, "currency": "USD"}},
        "leverage": 100.0, "marginModel": "standard", "liquidityConsumption": False, "barExecution": False,
    }}],
    "strategy": {{"kind": "object", "module": "strat"}},
}}
invocation = {{
    "runId": "m1_1m", "title": "m1_1m", "source": str(d / "src"), "output": str(d / "out"),
    "entry": "strat.py", "annualization": 252, "barTypes": [bt], "params": {{}},
    "materials": [{{"role": "market_data", "path": str(bars_path)}}],
    "libraryValues": {{"path": None, "items": []}},
    "m1BarsPath": None,
    "runSettings": {{"capital": 10000, "currency": "USD", "executionMode": "m1", "costs": {{"commissionPerLot": 0.0}}, "exchange": {{"leverage": 100, "positionMode": "hedge"}}}},
    "benchmark": {{"kind": "none"}}, "riskFree": {{"basis": "zero"}},
    "display": [{{"nativeInstrument": inst_id, "symbol": "EURUSD"}}],
}}
import sys as _sys
_sys.path.insert(0, str(d / "src"))
pub = Publisher(invocation)
run_one(invocation, pub, config, "m1_1m")
trades = pd.read_parquet(d / "out" / "strategy" / "trades.parquet").to_dict("records")
print(json.dumps({{
    "entryPrice": trades[0]["entryPrice"],
    "exitPrice": trades[0]["exitPrice"],
    "entryMs": trades[0]["entry"],
    "bar1CloseMs": (t0 + m) // 1_000_000,
    "bar2CloseMs": (t0 + 2 * m) // 1_000_000,
}}))
"""
    res = _run_in_nautilus(script, tmp_path)
    # Bar 1 on_bar() at 10:01 -> BUY fills at Bar 2 open ask (1.10500 + 10 * 0.00001 = 1.10510), NOT Bar 1 open (1.10010)!
    assert res["entryPrice"] == pytest.approx(1.10510, abs=1e-6)
    assert res["entryMs"] == res["bar1CloseMs"]
    # Bar 2 on_bar() at 10:02 -> SELL close fills at Bar 3 open bid (1.10800)!
    assert res["exitPrice"] == pytest.approx(1.10800, abs=1e-6)


# --------------------------------------------------------------------------- P1-15 & P2-8 & P2-9
def test_p1_15_brinson_with_user_cash_group_and_uninvested_cash_closes_exactly():
    from native.allocation_results import brinson

    dates = pd.date_range("2024-01-02", periods=5, freq="B")
    asset_r = pd.DataFrame({
        "SPY": [0.02, -0.01, 0.03, 0.01, -0.02],
        "SGOV": [0.0002, 0.0002, 0.0002, 0.0002, 0.0002],
    }, index=dates)
    # User names SGOV's group "Cash", AND portfolio only invests 80% (20% uninvested cash!)
    p_w = pd.DataFrame({"SPY": [0.50] * 5, "SGOV": [0.30] * 5}, index=dates)
    b_w = pd.DataFrame({"SPY": [0.60] * 5, "SGOV": [0.40] * 5}, index=dates)
    groups = {"SPY": "Stocks", "SGOV": "Cash"}

    port_r = (p_w * asset_r).sum(axis=1)
    bench_r = (b_w * asset_r).sum(axis=1)
    expected_excess = float((1.0 + port_r).prod() - (1.0 + bench_r).prod())

    out = brinson(p_w, asset_r, groups, bench_weights=b_w, bench_returns=bench_r)
    assert out["outOfPool"] is False
    row_names = [row["group"] for row in out["rows"]]
    assert "Cash" in row_names and "Uninvested cash" in row_names
    total = out["total"]
    assert abs((total["allocation"] + total["selection"] + total["interaction"]) - expected_excess) < 1e-12
    assert abs(sum(r["total"] for r in out["rows"]) - expected_excess) < 1e-12


def test_p2_9_cfd_margin_calibration_no_end_of_period_lookahead():
    from modules.quant.backend.object_data import instrument_terms
    from modules.quant.native.cfd_execution import (
        CALC_CFDLEVERAGE,
        CALC_FOREX,
        effective_nautilus_margin_init,
    )

    inst = {
        "instrumentId": "mt5:demo:EURGBP", "venueId": "mt5:demo", "symbol": "EURGBP", "displaySymbol": "EURGBP",
        "marketType": "cfd", "assetClass": "fx", "base": "EUR", "quote": "GBP", "currency": "GBP", "calendarId": "UTC",
    }
    frame = pd.DataFrame({
        "open": [0.85, 0.90, 0.95],
        "high": [0.86, 0.91, 0.96],
        "low": [0.84, 0.89, 0.94],
        "close": [0.855, 0.905, 0.955],
        "volume": [10, 10, 10],
    })
    market = {
        "priceIncrement": "0.00001",
        "cfd": {
            "calcMode": CALC_FOREX, "contractSize": 100_000.0, "point": 0.00001, "digits": 5,
            "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
            "currencyBase": "EUR", "currencyProfit": "GBP", "currencyMargin": "EUR",
        },
    }
    terms, _venue = instrument_terms(inst, frame, market)
    # Initial open price (0.85), never end-of-period close (0.955)!
    assert terms["referencePrice"] == pytest.approx(0.85)
    # Exact algebraic margin ratio independent of FX timestamp mismatch
    assert effective_nautilus_margin_init(market["cfd"], 0.85, leverage=100.0, account_currency="USD") == Decimal("0.01000000")
    xau = {"calcMode": CALC_CFDLEVERAGE, "contractSize": 100.0, "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}
    assert effective_nautilus_margin_init(xau, 2400.0, leverage=50.0, account_currency="EUR") == Decimal("0.02000000")


def test_p1_15_p2_8_frontend_settings_revert_and_watchlist_pagination():
    settings_src = (QUANT / "frontend" / "allocation" / "Settings.tsx").read_text(encoding="utf-8")
    assert "setOwnBenchmark(false)" in settings_src
    assert "autoBenchLabel" in settings_src
    assert "editingOwnBench" in settings_src

    data_src = (QUANT / "frontend" / "DataSettings.tsx").read_text(encoding="utf-8")
    assert 'view: "list", limit: 200, cursor' in data_src
    assert "res.nextCursor" in data_src


def test_quant_ai_anchor_cfd_run_schema_and_guide_budget():
    guide = (QUANT / "GUIDE.md").read_text(encoding="utf-8")
    assert len(guide) <= 2500, f"GUIDE.md is {len(guide)} chars (limit 2500)"

    contract = json.loads((QUANT / "public" / "contract.json").read_text(encoding="utf-8"))
    run_desc = contract["$defs"]["NewObject"]["properties"]["run"]["description"]
    assert "executionMode" in run_desc
    assert "positionMode" in run_desc
    assert "leverage" in run_desc
    assert "currency" in run_desc


def test_cfd_calc_margin_precision_xauusd_cross_currency_and_index():
    """Verify calc_margin avoids double FX conversion on CFD/CFDLEVERAGE and double contractSize on CFDINDEX."""
    from modules.quant.native import cfd_execution as ce

    assert not hasattr(ce, "cfd_swap_module")

    # 1. XAUUSD (CALC_CFDLEVERAGE): margin_ccy=XAU, profit_ccy=USD, 1 lot = 100 oz @ $2500, lev=100 -> $2500 (NOT $6.25M!)
    xau_spec = {
        "calcMode": ce.CALC_CFDLEVERAGE, "contractSize": 100.0,
        "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "XAU",
    }
    assert ce.calc_margin(xau_spec, 1.0, 2500.0, leverage=100.0, account_currency="USD") == pytest.approx(2500.0)

    # 2. Cross-currency XAUUSD in EUR account (EURUSD=1.10): $2500 / 1.10 EUR
    assert ce.calc_margin(
        xau_spec, 1.0, 2500.0, leverage=100.0, account_currency="EUR", fx_rates={"EURUSD": 1.10},
    ) == pytest.approx(2500.0 / 1.10)

    # 3. Stock/equity CFD (CALC_CFD, no leverage, marginRate=0.20): 2 lots * 100 * 150 * 0.20 = 6000 USD
    eq_cfd = {
        "calcMode": ce.CALC_CFD, "contractSize": 100.0, "marginRate": 0.20,
        "currencyBase": "AAPL", "currencyProfit": "USD", "currencyMargin": "AAPL",
    }
    assert ce.calc_margin(eq_cfd, 2.0, 150.0, leverage=100.0, account_currency="USD") == pytest.approx(6000.0)

    # 4. Index CFD (CALC_CFDINDEX): tickValue already includes contractSize and is in account currency
    idx_cfd = {
        "calcMode": ce.CALC_CFDINDEX, "contractSize": 10.0, "tickSize": 0.01, "tickValue": 0.10, "marginRate": 0.05,
        "currencyBase": "US500", "currencyProfit": "USD", "currencyMargin": "USD",
    }
    assert ce.calc_margin(idx_cfd, 1.0, 5000.0, leverage=100.0, account_currency="USD") == pytest.approx(2500.0)


def test_cfd_streaming_quote_row_group_pruning_and_mt5_ny17_day_start(tmp_path):
    """Streaming quote helpers must skip non-overlapping files/row-groups, and mt5:<server> America/New_York uses 17:00."""
    from modules.quant.backend.object_data import instrument_terms
    from modules.quant.native.cfd_execution import (
        index_quote_files,
        iter_indexed_quote_batches,
        overlapping_quote_rows,
    )

    t_jan = int(pd.Timestamp("2024-01-15T12:00:00Z").value)
    t_feb = int(pd.Timestamp("2024-02-15T12:00:00Z").value)
    p1 = tmp_path / "2024-01.parquet"
    p2 = tmp_path / "2024-02.parquet"
    pq.write_table(pa.table({"time": pa.array([t_jan], type=pa.int64()), "bid": [1.1], "ask": [1.1001]}), p1)
    pq.write_table(pa.table({"time": pa.array([t_feb], type=pa.int64()), "bid": [1.2], "ask": [1.2001]}), p2)

    indexed = index_quote_files([p1, p2])
    assert overlapping_quote_rows(indexed, t_feb - 1000, t_feb + 1000) == 1
    batches = list(iter_indexed_quote_batches(indexed, start_ns=t_feb - 1000, end_ns=t_feb + 1000))
    assert len(batches) == 1 and int(batches[0][0][0]) == t_feb

    mt5_inst = {
        "instrumentId": "mt5:demo:XAUUSD", "venueId": "mt5:demo", "symbol": "XAUUSD", "displaySymbol": "XAUUSD",
        "marketType": "cfd", "assetClass": "precious_metal", "base": "XAU", "quote": "USD", "currency": "USD",
        "calendarId": "mt5:demo", "timezone": "America/New_York",
    }
    frame = pd.DataFrame({"open": [2400.0], "high": [2410.0], "low": [2390.0], "close": [2405.0], "volume": [10.0]})
    terms, _ = instrument_terms(mt5_inst, frame, {"priceIncrement": "0.01", "cfd": {"timezone": "America/New_York"}})
    assert terms["dayStart"] == "17:00"


def test_brinson_long_short_net_zero_group_and_fx_ffill_before_conversion():
    """Brinson must close exactly when long+short weights cancel to 0 in a group, and FX must ffill before converting."""
    from native.allocation_holdings import composite_benchmark
    from native.allocation_results import brinson

    dates = pd.date_range("2024-01-02", periods=4, freq="B")
    r = pd.DataFrame({
        "A": [0.05, -0.02, 0.03, 0.01],
        "B": [-0.01, 0.04, -0.02, 0.02],
        "C": [0.01, 0.01, 0.01, 0.01],
    }, index=dates)
    # Group "Tech" has A (+0.5) and B (-0.5) -> net group weight wp_sum == 0, yet nonzero group P&L!
    p_w = pd.DataFrame({"A": [0.5] * 4, "B": [-0.5] * 4, "C": [1.0] * 4}, index=dates)
    b_w = pd.DataFrame({"A": [0.3] * 4, "B": [0.3] * 4, "C": [0.4] * 4}, index=dates)
    groups = {"A": "Tech", "B": "Tech", "C": "Bonds"}
    port_r = (p_w * r).sum(axis=1)
    bench_r = (b_w * r).sum(axis=1)
    expected_excess = float((1.0 + port_r).prod() - (1.0 + bench_r).prod())

    out = brinson(p_w, r, groups, bench_weights=b_w, bench_returns=bench_r)
    total = out["total"]
    assert abs((total["allocation"] + total["selection"] + total["interaction"]) - expected_excess) < 1e-12
    assert abs(sum(row["total"] for row in out["rows"]) - expected_excess) < 1e-12

    # FX ffill before conversion: day 2 has asset close but missing FX bar -> uses day 1 FX rate!
    d1, d2 = pd.Timestamp("2024-01-02T00:00:00Z"), pd.Timestamp("2024-01-03T00:00:00Z")
    bars = pd.DataFrame({
        "column": ["ASSET", "ASSET", "FX"],
        "label": [int(d1.value // 1_000_000), int(d2.value // 1_000_000), int(d1.value // 1_000_000)],
        "close": [100.0, 110.0, 2.0],
    })
    days_idx = pd.DatetimeIndex([pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")])
    bench_series, _ = composite_benchmark(bars, {"ASSET": 1.0}, days_idx, fx_columns={"ASSET": {"column": "FX", "invert": False}})
    assert float(bench_series.iloc[-1]) == pytest.approx(0.10, rel=1e-6)


def test_cold_start_default_data_graceful_gspc_fallback(tmp_path):
    """Cold start default_data/strategy_data must not raise when Market cannot resolve ^GSPC or preset symbols."""
    from talyx_sdk import ContractError

    from modules.quant.backend.object_store import ObjectStore

    class _UnavailableCtx:
        async def call(self, action, params):
            raise ContractError("not_found", "Unknown symbol ^GSPC")

    store = object.__new__(ObjectStore)
    store.ctx = _UnavailableCtx()
    data = asyncio.run(store.default_data(default_universe=True))
    assert "index" not in data and data["timeframe"] == "1d"
    sdata = asyncio.run(store.strategy_data({"symbols": [{"symbol": "okx:BTC/USDT:USDT"}], "timeframe": "1h", "years": 1}))
    assert sdata["symbols"] == [] and sdata["timeframe"] == "1h"


def test_cfd_stop_out_and_btc_breakout_zero_rejections_nautilus(tmp_path):
    """Verify CFD Stop-Out actually liquidates an over-leveraged losing position and BTC breakout runs with 0 rejections."""
    script = f"""
import json, pathlib, sys, numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from modules.quant.native.strategy_presets import PRESETS
from native.strategy_research import run_one
from native.publish import Publisher

root = pathlib.Path({str(tmp_path)!r})

# 1. CFD Stop-Out test: $1,000 account, 100x leverage, 0.5 lot XAUUSD (~$1,200 margin @ $2400 -> 50% SO @ $600)
# Price drops from 2400 to 2380 -> PnL = 50 oz * (-20) = -$1000 -> equity <= 0 -> liquidated!
d1 = root / "cfd_so"
(d1 / "src").mkdir(parents=True); (d1 / "out").mkdir(parents=True)
inst_id = "XAUUSD.MT5_DEMO"
bt = inst_id + "-1-HOUR-LAST-EXTERNAL"
(d1 / "src" / "strat.py").write_text('''
import talyx_quant as q
from nautilus_trader.model import OrderSide

class OverLev(q.Strategy):
    def on_start(self):
        self.subscribe_bars(self.bar_type)
        self.entered = False
    def on_bar(self, bar):
        if not self.entered:
            self.entered = True
            self.submit_order(self.order_factory.market(self.instrument_id, OrderSide.BUY, self.lots_to_qty(0.4)))
''', encoding="utf-8")
t0 = int(pd.Timestamp("2024-05-01T00:00:00Z").value)
hr = 3_600_000_000_000
prices = [2400.0, 2395.0, 2385.0, 2375.0, 2370.0]
bars, qt, qb, qa, qf = [], [], [], [], []
for i, px in enumerate(prices):
    ts_open = t0 + i * hr
    ts_close = ts_open + hr
    bars.append({{"instrument": inst_id, "barType": bt, "ts_event": ts_close, "ts_init": ts_close,
                  "open": f"{{px:.2f}}", "high": f"{{px:.2f}}", "low": f"{{px:.2f}}", "close": f"{{px:.2f}}", "volume": "10"}})
    for sec in (0, 1800, 3599):
        qt.append(ts_open + sec * 1_000_000_000); qb.append(px); qa.append(px); qf.append(6)
pd.DataFrame(bars).to_parquet(d1 / "bars.parquet", index=False)
pq.write_table(pa.table({{"time": pa.array(qt, type=pa.int64()), "bid": pa.array(qb, type=pa.float64()),
                          "ask": pa.array(qa, type=pa.float64()), "flags": pa.array(qf, type=pa.int32())}}), d1 / "quotes.parquet")
cfg1 = {{
    "engine": "nautilus", "name": "cfd_so", "task": "event", "dataType": "bars", "timezone": "UTC", "priceBasis": "raw",
    "instruments": [{{
        "id": inst_id, "type": "cfd", "symbol": "XAUUSD", "currency": "USD", "baseCurrency": "XAU",
        "assetClass": "precious_metal", "pricePrecision": 2, "sizePrecision": 0,
        "priceIncrement": "0.01", "sizeIncrement": "1",
        "marginInit": "0.01", "marginMaint": "0.01", "timezone": "UTC", "dayStart": "00:00",
        "cfd": {{"calcMode": 4, "contractSize": 100.0, "point": 0.01, "digits": 2, "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
                "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "XAU", "swapMode": 0, "swapLong": 0.0, "swapShort": 0.0, "swapRollover3Days": 3}},
    }}],
    "venues": [{{
        "name": "MT5_DEMO", "accountType": "MARGIN", "omsType": "HEDGING",
        "balances": ["1000 USD"], "baseCurrency": "USD",
        "fees": {{"type": "cfd_per_lot", "commissionPerLot": 0.0, "currency": "USD"}},
        "leverage": 100.0, "marginModel": "standard", "liquidation": True, "liquidationTriggerRatio": 0.5,
        "liquidityConsumption": False, "barExecution": False,
    }}],
    "strategy": {{"kind": "object", "module": "strat"}},
}}
inv1 = {{
    "runId": "cfd_so", "title": "cfd_so", "source": str(d1 / "src"), "output": str(d1 / "out"),
    "entry": "strat.py", "annualization": 252, "barTypes": [bt], "params": {{}},
    "materials": [{{"role": "market_data", "path": str(d1 / "bars.parquet")}}],
    "libraryValues": {{"path": None, "items": []}},
    "quoteFiles": {{inst_id: [str(d1 / "quotes.parquet")]}},
    "runSettings": {{"capital": 1000, "currency": "USD", "executionMode": "ticks", "costs": {{"commissionPerLot": 0.0}},
                    "exchange": {{"leverage": 100, "liquidation": True, "maintenancePct": 50.0, "positionMode": "hedge"}}}},
    "benchmark": {{"kind": "none"}}, "riskFree": {{"basis": "zero"}},
    "display": [{{"nativeInstrument": inst_id, "symbol": "XAUUSD"}}],
}}
sys.path.insert(0, str(d1 / "src"))
run_one(inv1, Publisher(inv1), cfg1, "cfd_so")
so_trades = pd.read_parquet(d1 / "out" / "strategy" / "trades.parquet").to_dict("records")

# 2. BTC breakout 0-rejection test
d2 = root / "btc_brk"
(d2 / "src").mkdir(parents=True); (d2 / "out").mkdir(parents=True)
(d2 / "src" / "brk.py").write_text(PRESETS["breakout"]["source"], encoding="utf-8")
btc_id = "BTC-USDT-SWAP.OKX"
btc_bt = btc_id + "-1-HOUR-LAST-EXTERNAL"
count = 24 * 180
rng = np.random.default_rng(42)
x = np.zeros(count)
for i in range(1, count):
    x[i] = 0.998 * x[i-1] + rng.normal(0, 0.008)
close = 60000 * np.exp(x + 0.25 * np.sin(np.arange(count) / 300))
opened = pd.date_range("2024-01-01", periods=count, freq="h", tz="UTC")
begin = np.concatenate([[close[0]], close[:-1] * (1 + rng.normal(0, 0.001, count - 1))])
high = np.maximum(begin, close) * (1 + rng.uniform(0.001, 0.015, count))
low = np.minimum(begin, close) * (1 - rng.uniform(0.001, 0.015, count))
ts = (opened.astype("int64") + 3600 * 10**9).to_numpy()
pd.DataFrame({{
    "instrument": btc_id, "barType": btc_bt, "ts_event": ts, "ts_init": ts,
    "open": [f"{{v:.1f}}" for v in begin], "high": [f"{{v:.1f}}" for v in high],
    "low": [f"{{v:.1f}}" for v in low], "close": [f"{{v:.1f}}" for v in close],
    "volume": [f"{{v:.2f}}" for v in rng.uniform(50, 500, count)],
}}).to_parquet(d2 / "bars.parquet", index=False)
cfg2 = {{
    "engine": "nautilus", "name": "btc_brk", "task": "event", "dataType": "bars", "timezone": "UTC", "priceBasis": "raw",
    "instruments": [{{
        "id": btc_id, "type": "perpetual", "symbol": "BTC-USDT-SWAP", "currency": "USDT", "baseCurrency": "BTC",
        "settlementCurrency": "USDT", "pricePrecision": 1, "sizePrecision": 4,
        "priceIncrement": "0.1", "sizeIncrement": "0.0001",
        "marginInit": "1.0", "marginMaint": "0.005", "makerFee": "0.0002", "takerFee": "0.0005",
        "timezone": "UTC", "dayStart": "00:00",
    }}],
    "venues": [{{
        "name": "OKX", "accountType": "MARGIN", "omsType": "NETTING",
        "balances": ["10000 USDT"], "baseCurrency": "USDT",
        "fees": {{"type": "maker_taker", "maker": 0.0002, "taker": 0.0005}},
        "leverage": 1.0, "marginModel": "leveraged",
    }}],
    "strategy": {{"kind": "object", "module": "brk"}},
}}
inv2 = {{
    "runId": "btc_brk", "title": "btc_brk", "source": str(d2 / "src"), "output": str(d2 / "out"),
    "entry": "brk.py", "annualization": 365, "barTypes": [btc_bt], "params": {{}},
    "materials": [{{"role": "market_data", "path": str(d2 / "bars.parquet")}}],
    "libraryValues": {{"path": None, "items": []}},
    "runSettings": {{
        "capital": 10000, "currency": "USDT", "maxPosition": 1, "fill": "nextOpen",
        "costs": {{"feePct": 0.05, "makerPct": 0.02, "halfSpreadBps": 1.0, "impact": 0.1}},
        "exchange": {{"leverage": 1, "marginModel": "leveraged", "liquidation": True, "maintenancePct": 0.5, "stopTrigger": "last", "positionMode": "oneway"}},
        "shorting": "allowed",
    }},
    "benchmark": {{"kind": "none"}}, "riskFree": {{"basis": "zero"}},
    "display": [{{"nativeInstrument": btc_id, "symbol": "BTC/USDT:USDT"}}],
}}
sys.path.insert(0, str(d2 / "src"))
run_one(inv2, Publisher(inv2), cfg2, "btc_brk")
brk_work = json.loads((d2 / "out" / "strategy" / "work.json").read_text(encoding="utf-8"))
print(json.dumps({{
    "so_exits": [t["exitBy"] for t in so_trades],
    "brk_trades": brk_work["stats"]["trades"],
    "brk_rejected": brk_work["stats"]["rejected"],
}}))
"""
    res = _run_in_nautilus(script, tmp_path)
    assert res["so_exits"] == ["liquidation"]
    assert res["brk_trades"] > 10
    assert res["brk_rejected"] == 0


def test_audit_cfd_shorting_margin_fallback_and_account_section():
    """Verify #11 #2 (CFD shorting allowed), #3 (CFD Account held/upkeep), and #4 (algebraic margin + fallback)."""
    from modules.quant.backend.object_store import ObjectStore
    from modules.quant.backend.strategy_settings import native_instrument
    from modules.quant.native.cfd_execution import (
        CALC_CFD,
        CALC_CFDINDEX,
        CALC_CFDLEVERAGE,
        CALC_FOREX,
        CALC_FUTURES,
        effective_nautilus_margin_init,
        fallback_nautilus_margin_init,
    )

    # #2: check_short permits CFD presets to short regardless of assetClass (fx / precious_metal / index)
    store = object.__new__(ObjectStore)
    cfd_fx = {"instrument": {"displaySymbol": "EURUSD", "marketType": "cfd", "assetClass": "fx"}}
    cfd_gold = {"instrument": {"displaySymbol": "XAUUSD", "marketType": "cfd", "assetClass": "precious_metal"}}
    record = {"preset": "crossover", "settings": {"run": {}}}
    store.check_short(record, {"shorts": True}, {"symbols": [cfd_fx, cfd_gold]})

    # #4: margin_ccy == profit_ccy cancels algebraically without fx_rates; fallback only divides by lev for FOREX/CFDLEVERAGE
    eur_stock_cfd = {
        "calcMode": CALC_CFD, "contractSize": 1.0, "marginRate": 0.20,
        "currencyBase": "EUR", "currencyProfit": "EUR", "currencyMargin": "EUR",
    }
    assert effective_nautilus_margin_init(eur_stock_cfd, 150.0, leverage=100.0, account_currency="USD") == Decimal("0.20000000")
    assert fallback_nautilus_margin_init(eur_stock_cfd, leverage=100.0) == "0.20000000"

    idx_cfd = {
        "calcMode": CALC_CFDINDEX, "contractSize": 1.0, "marginRate": 0.05,
        "currencyBase": "EUR", "currencyProfit": "EUR", "currencyMargin": "EUR",
    }
    assert effective_nautilus_margin_init(idx_cfd, 18000.0, leverage=100.0, account_currency="USD") == Decimal("0.05000000")
    assert fallback_nautilus_margin_init(idx_cfd, leverage=100.0) == "0.05000000"

    fut_cfd = {
        "calcMode": CALC_FUTURES, "contractSize": 100.0, "marginInitial": 2500.0, "marginRate": 1.0,
        "currencyBase": "EUR", "currencyProfit": "EUR", "currencyMargin": "EUR",
    }
    assert effective_nautilus_margin_init(fut_cfd, 50.0, leverage=100.0, account_currency="USD") == Decimal("0.50000000")
    assert fallback_nautilus_margin_init(fut_cfd, leverage=100.0) == "1.00000000"

    fx_lev = {"calcMode": CALC_FOREX, "marginRate": 1.0}
    cfd_lev = {"calcMode": CALC_CFDLEVERAGE, "marginRate": 0.5}
    assert fallback_nautilus_margin_init(fx_lev, leverage=100.0) == "0.01000000"
    assert fallback_nautilus_margin_init(cfd_lev, leverage=100.0) == "0.00500000"

    ni = native_instrument(
        {"type": "cfd", "cfd": eur_stock_cfd, "referencePrice": 0.0},
        {"currency": "USD", "exchange": {"leverage": 100}, "costs": {"commissionPerLot": 0.0}},
        "cfd",
    )
    assert ni["marginInit"] == "0.20000000" and ni["marginMaint"] == "0.20000000"

    # #3: CFD report Account section uses Nautilus `locked` directly and computes maintenance as % of used margin
    from modules.quant.native.strategy_report import Report

    day = pd.Timestamp("2026-01-02T00:00:00Z")
    acct_df = pd.DataFrame(
        {"currency": ["USD"], "total": ["10000 USD"], "locked": ["1000 USD"]},
        index=pd.DatetimeIndex([day + pd.Timedelta(hours=12)]),
    )
    fake_engine = SimpleNamespace(
        list_venues=lambda: ["MT5"],
        generate_account_report=lambda venue: acct_df,
        cache=SimpleNamespace(account_for_venue=lambda venue: SimpleNamespace(account_type="MARGIN")),
    )
    report = object.__new__(Report)
    report.engine = fake_engine
    report.currency = "USD"
    report.rates = {}
    report.days = pd.DatetimeIndex([day])
    report.closing_rates = lambda unit, days: pd.Series(1.0, index=days)
    report.run_settings = {"exchange": {"leverage": 100, "maintenancePct": 50.0, "liquidation": True}}
    report.config = {"instruments": [{"type": "cfd"}]}
    report.crypto = True
    report.missing = {}
    report.trades_cache = []
    report.order_rows = lambda: []

    sec = report.account_section(
        pd.Series([10000.0], index=report.days),
        {"gross": pd.Series([10.0], index=report.days)},
    )
    pt = sec["points"][0]
    assert pt["marginUsed"] == pytest.approx(1000.0)
    assert pt["marginMaint"] == pytest.approx(500.0)
    assert sec["marginEvents"] == []  # 10,000 / 500 = 20x >> 1.2 -> no false Near liquidation event!


def test_open_trade_uses_native_snapshot_mark_and_end_timestamp():
    """Open-at-end trades in Report.trade_rows() align markPrice, unrealized PnL, and end_ns swap window
    with Native position unrealized PnL (e.g. M1 23:59:59 ask mark vs daily bar 22:00 close)."""
    from types import SimpleNamespace

    import pandas as pd

    from modules.quant.native.strategy_report import Report

    day_close_ns = int(pd.Timestamp("2026-11-30T22:00:00Z").value)
    m1_end_ns = int(pd.Timestamp("2026-11-30T23:59:59Z").value)
    open_ns = int(pd.Timestamp("2026-11-12T22:00:00Z").value)
    late_swap_ns = int(pd.Timestamp("2026-11-30T23:00:00Z").value)
    inst = "XAUUSD.MT5_METAQUOTES_DEMO"

    positions_df = pd.DataFrame(
        [
            {
                "position_id": "P-OPEN-1",
                "instrument_id": inst,
                "ts_opened": open_ns,
                "ts_closed": pd.NaT,
                "avg_px_open": 3874.70,
                "avg_px_close": None,
                "peak_qty": 2.0,
                "quantity": 2.0,
                "entry": "SELL",
                "realized_pnl": "0.00 USD",
                "opening_order_id": "O-1",
                "closing_order_id": None,
                "events": [],
            }
        ]
    )
    snap_df = pd.DataFrame(
        [
            {
                "positionId": "P-OPEN-1",
                "instrument": inst,
                "state": "completed",
                "markPriceNumeric": 3620.04,
                "unrealizedPnLNumeric": 509.32,
                "currency": "USD",
                "snapshotAtNs": str(m1_end_ns),
                "quoteAvailableAtNs": str(m1_end_ns),
            }
        ]
    )

    def _make_report(*, with_snap: bool, cut_ns=None):
        rep = object.__new__(Report)
        rep.engine = SimpleNamespace(
            generate_positions_report=lambda: positions_df,
            generate_fills_report=lambda: pd.DataFrame(),
            cache=SimpleNamespace(orders=lambda: []),
        )
        rep.frame = pd.DataFrame({"ts_event": [day_close_ns]})
        rep.prices = SimpleNamespace(close=lambda name, ns: 3625.55, by={})
        rep.ledger = SimpleNamespace(
            entries=[
                {"kind": "swap", "instrument": inst, "t": late_swap_ns, "amount": 1.472, "currency": "USD", "position_id": "P-OPEN-1", "ts_opened": open_ns}
            ],
            order_costs=lambda fills: [],
            moments={},
        )
        rep.instruments = {inst: {"id": inst, "currency": "USD", "settlementCurrency": "USD"}}
        rep.display = {inst: "XAUUSD"}
        rep.currency = "USD"
        rep.rates = {}
        rep.cut_ns = cut_ns
        rep.reports = {"Native position unrealized PnL": snap_df} if with_snap else {}
        return rep

    # Completed run uses exact M1 Ask mark (3620.04) and includes swap up to m1_end_ns (23:59:59 UTC)
    rows = _make_report(with_snap=True).trade_rows()
    assert len(rows) == 1
    assert rows[0]["markPrice"] == pytest.approx(3620.04)
    assert rows[0]["funding"] == pytest.approx(1.472)
    assert rows[0]["pnl"] == pytest.approx(509.32 - 1.472, abs=1e-4)

    # Stopped run (cut_ns set) or missing native snapshot falls back to strategy bar close (3625.55)
    fallback_rows = _make_report(with_snap=True, cut_ns=day_close_ns).trade_rows()
    assert fallback_rows[0]["markPrice"] == pytest.approx(3625.55)
    assert fallback_rows[0]["pnl"] == pytest.approx((3874.70 - 3625.55) * 2.0, abs=1e-4)
