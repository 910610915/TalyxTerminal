"""Automated parity check between MetaTrader 5 Strategy Tester and TALYX Quant's CFD engine,
plus 6-month XAUUSD streaming performance benchmark.

Usage (portable MT5 copy — never touches Program Files MT5 directly):
    python scripts/mt5_tester_check.py \\
        --portable-dir output/tmp/mt5-portable \\
        --work-dir output/tmp/mt5-check-work \\
        --benchmark-xauusd

Optional `--via-market <base-url>` mode queries Market's exported quotes/bars when running against
an active TALYX Market backend instead of reading directly from portable MT5.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- Strategy source templates (exact MQL5 rewrites)
MOVING_AVERAGE_STRATEGY = r'''
"""Exact TALYX Quant rewrite of MetaQuotes standard `Examples/Moving Average/Moving Average.mq5`.

Subscribes ONLY to H1 bars (no 66M Python `on_quote` callbacks), while Nautilus Rust executes all orders
against the real QuoteTick L1 Bid/Ask book (`bar_execution=False`).
"""
from __future__ import annotations

import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd
import talyx_quant as q
from nautilus_trader.model import OrderSide


def _norm(value: float, digits: int) -> float:
    fmt = "1" if digits <= 0 else "0." + "0" * digits
    return float(Decimal(f"{value:.12f}").quantize(Decimal(fmt), rounding=ROUND_HALF_UP))


class MovingAverageMql5(q.Strategy):
    def __init__(self):
        super().__init__()
        self.max_risk = float(q.param("maximum_risk", 0.02))
        self.decrease_factor = float(q.param("decrease_factor", 3.0))
        self.moving_period = int(q.param("moving_period", 12))
        self.moving_shift = int(q.param("moving_shift", 6))
        self.warmup_path = str(q.param("warmup_path", ""))
        self.deals_out = str(q.param("deals_out", ""))
        self.exec_mode = str(q.param("exec_mode", "ticks"))

    def on_start(self):
        self.iid = self.instrument_ids[0]
        for bt in self.bar_types:
            self.subscribe_bars(bt)
        self.h1_closes: list[float] = []
        self.h1_opens: list[float] = []
        self.sma_buf: list[float] = []
        if self.warmup_path and Path(self.warmup_path).is_file():
            df = pd.read_parquet(self.warmup_path)
            for row in df.itertuples(index=False):
                self._append_h1(float(row.open), float(row.close))
        self.deal_profits: list[float] = []
        self.deals: list[dict] = []
        self._last_entry_px: float = 0.0
        self._last_entry_side: int = 0
        self._last_entry_lots: float = 0.0

    def _append_h1(self, o: float, c: float):
        self.h1_opens.append(o)
        self.h1_closes.append(c)
        n = len(self.h1_closes)
        p = self.moving_period
        if n < p:
            self.sma_buf.append(0.0)
        elif n == p:
            self.sma_buf.append(sum(self.h1_closes) / float(p))
        else:
            # Exact MQL5 incremental SMA recurrence (matches IEEE-754 tie behavior!)
            self.sma_buf.append(self.sma_buf[-1] + (c - self.h1_closes[-p - 1]) / float(p))

    def _trade_size_optimized(self, ask: float) -> float:
        margin_1 = self.margin_per_lot(self.iid, price=ask, side="buy")
        if margin_1 <= 0:
            return 0.0
        free_margin = self.margin_free(self.iid)
        lot = _norm(free_margin * self.max_risk / margin_1, 2)
        if self.decrease_factor > 0:
            losses = 0
            for p in reversed(self.deal_profits):
                if p > 0.0:
                    break
                if p < 0.0:
                    losses += 1
            if losses > 1:
                lot = _norm(lot - lot * losses / self.decrease_factor, 1)
        step = self.volume_step(self.iid)
        if step > 0:
            lot = step * _norm(lot / step, 0)
        vmin = self.volume_min(self.iid)
        vmax = self.volume_max(self.iid)
        if lot < vmin:
            lot = vmin
        if lot > vmax:
            lot = vmax
        return round(lot, 6)

    def on_bar(self, bar):
        # Each bar delivered here represents the JUST-CLOSED H1 bar `rt[0]`, stamped at the exact first tick
        # of the new H1 bar `rt[1]` (matching `rt[1].tick_volume == 1` in Moving Average.mq5!).
        # When `bar.open > 0`, append it as the newly closed H1 bar (skip sentinel first bar if already in warmup).
        bo, bc = float(bar.open), float(bar.close)
        if float(bar.volume) > 0:
            self._append_h1(bo, bc)
        if len(self.h1_closes) < 100:
            return
        idx = len(self.sma_buf) - max(self.moving_shift, 1)
        if idx < self.moving_period - 1:
            return
        ma0 = self.sma_buf[idx]
        prev_open = self.h1_opens[-1]
        prev_close = self.h1_closes[-1]
        pos = self.position_size(self.iid)
        if pos != 0:
            if pos > 0 and prev_open > ma0 and prev_close < ma0:
                self.close(self.iid)
            elif pos < 0 and prev_open < ma0 and prev_close > ma0:
                self.close(self.iid)
        else:
            side = None
            if prev_open > ma0 and prev_close < ma0:
                side = OrderSide.SELL
            elif prev_open < ma0 and prev_close > ma0:
                side = OrderSide.BUY
            if side is not None:
                ask = self.last_ask(self.iid) or bc
                lots = self._trade_size_optimized(ask)
                qty = self.lots_to_qty(lots, self.iid)
                if qty is not None:
                    self.submit_order(self.order_factory.market(self.iid, side, qty))

    def on_order_filled(self, event):
        ts_sec = int(event.ts_event) // 1_000_000_000
        side = "buy" if str(event.order_side).endswith("BUY") else "sell"
        px = float(event.last_px.as_double())
        lots = round(self.qty_to_lots(event.last_qty, self.iid), 6)
        pos_after = self.position_size(self.iid)
        direction = "in" if abs(pos_after) > 1e-9 else "out"
        gross = 0.0
        if direction == "in":
            self._last_entry_px = px
            self._last_entry_side = 1 if side == "buy" else -1
            self._last_entry_lots = lots
        else:
            cs = self.contract_size(self.iid)
            gross = (px - self._last_entry_px) * self._last_entry_side * self._last_entry_lots * cs
            self.deal_profits.append(gross)
        self.deals.append({
            "time_sec": ts_sec,
            "side": side,
            "direction": direction,
            "lots": lots,
            "price": px,
            "profit": round(gross, 4),
        })

    def on_stop(self):
        if self.deals_out:
            bal = self.balance(self.iid)
            # Mark any still-open position to exact liquidation side (Bid for long, Ask for short), matching MT5 end-of-test close
            pos = self.position_size(self.iid)
            upnl = 0.0
            if abs(pos) > 1e-9:
                liq = self.last_bid(self.iid) if pos > 0 else self.last_ask(self.iid)
                if liq is not None and self._last_entry_px > 0:
                    upnl = (liq - self._last_entry_px) * pos
            Path(self.deals_out).write_text(
                json.dumps({"deals": self.deals, "balance": bal, "equity": bal + upnl}),
                encoding="utf-8",
            )
'''

MACD_SAMPLE_STRATEGY = r'''
"""Exact TALYX Quant rewrite of MetaQuotes standard `Examples/MACD/MACD Sample.mq5`."""
from __future__ import annotations

import json
from collections import deque
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd
import talyx_quant as q
from nautilus_trader.model import OrderSide, TriggerType


def _norm(value: float, digits: int) -> float:
    fmt = "1" if digits <= 0 else "0." + "0" * digits
    return float(Decimal(f"{value:.12f}").quantize(Decimal(fmt), rounding=ROUND_HALF_UP))


class MacdSampleMql5(q.Strategy):
    def __init__(self):
        super().__init__()
        self.inp_lots = float(q.param("inp_lots", 0.1))
        self.inp_tp = int(q.param("inp_tp", 50))
        self.inp_trail = int(q.param("inp_trail", 30))
        self.inp_open_lvl = int(q.param("inp_open_lvl", 3))
        self.inp_close_lvl = int(q.param("inp_close_lvl", 2))
        self.inp_ma_period = int(q.param("inp_ma_period", 26))
        self.timeout_sec = int(q.param("timeout_sec", 10))
        self.warmup_path = str(q.param("warmup_path", ""))
        self.deals_out = str(q.param("deals_out", ""))
        self.exec_mode = str(q.param("exec_mode", "ticks"))

    def on_start(self):
        self.iid = self.instrument_ids[0]
        self.inst = self.cache.instrument(self.iid)
        self.subscribe_quotes(self.iid)
        self.digits = int(self.inst.price_precision)
        self.pt = self.point(self.iid)
        adj = 10 if self.digits in (3, 5) else 1
        self.adj_pt = self.pt * adj
        self.macd_open_lvl = self.inp_open_lvl * self.adj_pt
        self.macd_close_lvl = self.inp_close_lvl * self.adj_pt
        self.trail_dist = self.inp_trail * self.adj_pt
        self.tp_dist = self.inp_tp * self.adj_pt

        self.k12 = 2.0 / (12.0 + 1.0)
        self.k26 = 2.0 / (26.0 + 1.0)
        self.k_trend = 2.0 / (float(self.inp_ma_period) + 1.0)

        self.ema12: float | None = None
        self.ema26: float | None = None
        self.ema_trend: float | None = None
        self.macd_hist: deque[float] = deque(maxlen=16)
        self._sum8: float = 0.0
        self._sig_prev: float = 0.0
        self._macd_prev: float = 0.0
        self._has_ind: bool = False
        self.bar_count = 0

        if self.warmup_path and Path(self.warmup_path).is_file():
            df = pd.read_parquet(self.warmup_path)
            for row in df.itertuples(index=False):
                self._commit_bar_close(float(row.close))

        self.cur_hour: int | None = None
        self.cur_close: float = 0.0
        self.limit_time: int = 0
        self.pos_open_price: float = 0.0
        self.pos_side: int = 0
        self.cur_sl: float = 0.0
        self.cur_tp: float = 0.0
        self.pending_tp: float | None = None
        self.sl_order_id = None
        self.tp_order_id = None
        self.deals: list[dict] = []

    def _commit_bar_close(self, close: float):
        if self.ema12 is None:
            self.ema12 = close
            self.ema26 = close
            self.ema_trend = close
        else:
            self.ema12 = close * self.k12 + self.ema12 * (1.0 - self.k12)
            self.ema26 = close * self.k26 + self.ema26 * (1.0 - self.k26)
            self.ema_trend = close * self.k_trend + self.ema_trend * (1.0 - self.k_trend)
        m = self.ema12 - self.ema26
        self.macd_hist.append(m)
        self.bar_count += 1
        if len(self.macd_hist) >= 9:
            h = list(self.macd_hist)
            self._macd_prev = m
            self._sum8 = sum(h[-8:])
            self._sig_prev = sum(h[-9:]) / 9.0
            self._has_ind = True

    def _live_indicators(self, bid: float):
        if not self._has_ind:
            return None
        e12 = bid * self.k12 + self.ema12 * (1.0 - self.k12)
        e26 = bid * self.k26 + self.ema26 * (1.0 - self.k26)
        macd_cur = e12 - e26
        sig_cur = (self._sum8 + macd_cur) / 9.0
        ema_cur = bid * self.k_trend + self.ema_trend * (1.0 - self.k_trend)
        return macd_cur, self._macd_prev, sig_cur, self._sig_prev, ema_cur, self.ema_trend

    def _place_tp(self, side_sign: int, tp_price: float, qty):
        exit_side = OrderSide.SELL if side_sign > 0 else OrderSide.BUY
        tp_norm = _norm(tp_price, self.digits)
        if self.exec_mode == "ticks":
            # In real-tick mode MT5 fills TP at the better tick price on gaps (positive slippage), matching MARKET_IF_TOUCHED
            order = self.order_factory.market_if_touched(
                self.iid, exit_side, qty, self.inst.make_price(tp_norm),
                trigger_type=TriggerType.BID_ASK, reduce_only=True,
            )
        else:
            order = self.order_factory.limit(
                self.iid, exit_side, qty, self.inst.make_price(tp_norm),
                reduce_only=True,
            )
        self.tp_order_id = order.client_order_id
        self.cur_tp = tp_norm
        self.submit_order(order)

    def _replace_sl(self, side_sign: int, sl_price: float):
        if self.sl_order_id is not None:
            old = self.cache.order(self.sl_order_id)
            if old is not None and old.is_open:
                self.modify_order(self.sl_order_id, trigger_price=self.inst.make_price(sl_price))
                self.cur_sl = sl_price
                return
            self.sl_order_id = None
        qty = self.lots_to_qty(self.inp_lots, self.iid)
        if qty is None:
            return
        exit_side = OrderSide.SELL if side_sign > 0 else OrderSide.BUY
        order = self.order_factory.stop_market(
            self.iid, exit_side, qty, self.inst.make_price(sl_price),
            trigger_type=TriggerType.BID_ASK, reduce_only=True,
        )
        self.sl_order_id = order.client_order_id
        self.cur_sl = sl_price
        self.submit_order(order)

    def on_quote(self, tick):
        ts_sec = int(tick.ts_event) // 1_000_000_000
        bid = float(tick.bid_price.as_double())
        ask = float(tick.ask_price.as_double())
        hour = ts_sec // 3600

        if self.cur_hour is None:
            self.cur_hour = hour
            self.cur_close = bid
        elif hour != self.cur_hour:
            self._commit_bar_close(self.cur_close)
            self.cur_hour = hour
            self.cur_close = bid
        else:
            self.cur_close = bid

        if ts_sec < self.limit_time:
            return
        if (self.bar_count + 1) <= 2 * self.inp_ma_period:
            return
        ind = self._live_indicators(bid)
        if ind is None:
            return
        macd_cur, macd_prev, sig_cur, sig_prev, ema_cur, ema_prev = ind

        pos = self.pos_side
        processed = False
        if pos > 0:
            if macd_cur > 0 and macd_cur < sig_cur and macd_prev > sig_prev and macd_cur > self.macd_close_lvl:
                self.cancel_all_orders(self.iid)
                self.sl_order_id = self.tp_order_id = None
                self.close(self.iid)
                processed = True
            elif self.inp_trail > 0 and (bid - self.pos_open_price) > self.trail_dist:
                sl = _norm(bid - self.trail_dist, self.digits)
                if self.cur_sl == 0.0 or self.cur_sl < sl:
                    self._replace_sl(1, sl)
                    processed = True
        elif pos < 0:
            if macd_cur < 0 and macd_cur > sig_cur and macd_prev < sig_prev and abs(macd_cur) > self.macd_close_lvl:
                self.cancel_all_orders(self.iid)
                self.sl_order_id = self.tp_order_id = None
                self.close(self.iid)
                processed = True
            elif self.inp_trail > 0 and (self.pos_open_price - ask) > self.trail_dist:
                sl = _norm(ask + self.trail_dist, self.digits)
                if self.cur_sl == 0.0 or self.cur_sl > sl:
                    self._replace_sl(-1, sl)
                    processed = True
        else:
            if macd_cur < 0 and macd_cur > sig_cur and macd_prev < sig_prev and abs(macd_cur) > self.macd_open_lvl and ema_cur > ema_prev:
                qty = self.lots_to_qty(self.inp_lots, self.iid)
                if qty is not None and self.margin_free(self.iid) >= self.margin_per_lot(self.iid, price=ask, side="buy") * self.inp_lots:
                    self.pending_tp = _norm(bid + self.tp_dist, self.digits)
                    self.submit_order(self.order_factory.market(self.iid, OrderSide.BUY, qty))
                processed = True
            elif macd_cur > 0 and macd_cur < sig_cur and macd_prev > sig_prev and macd_cur > self.macd_open_lvl and ema_cur < ema_prev:
                qty = self.lots_to_qty(self.inp_lots, self.iid)
                if qty is not None and self.margin_free(self.iid) >= self.margin_per_lot(self.iid, price=bid, side="sell") * self.inp_lots:
                    self.pending_tp = _norm(ask - self.tp_dist, self.digits)
                    self.submit_order(self.order_factory.market(self.iid, OrderSide.SELL, qty))
                processed = True

        if processed:
            self.limit_time = ts_sec + self.timeout_sec

    def on_order_filled(self, event):
        ts_sec = int(event.ts_event) // 1_000_000_000
        side = "buy" if str(event.order_side).endswith("BUY") else "sell"
        px = float(event.last_px.as_double())
        lots = round(self.qty_to_lots(event.last_qty, self.iid), 6)
        pos_after = self.position_size(self.iid)
        direction = "in" if abs(pos_after) > 1e-9 else "out"
        if direction == "in":
            self.pos_open_price = px
            self.pos_side = 1 if side == "buy" else -1
            self.cur_sl = 0.0
            if self.pending_tp is not None:
                tp_val = self.pending_tp
                self.pending_tp = None
                qty = self.lots_to_qty(self.inp_lots, self.iid)
                if qty is not None:
                    self._place_tp(self.pos_side, tp_val, qty)
        else:
            self.cancel_all_orders(self.iid)
            self.sl_order_id = self.tp_order_id = None
            self.cur_sl = self.cur_tp = 0.0
            self.pos_open_price = 0.0
            self.pos_side = 0
        self.deals.append({
            "time_sec": ts_sec,
            "side": side,
            "direction": direction,
            "lots": lots,
            "price": px,
        })

    def on_stop(self):
        if self.deals_out:
            bal = self.balance(self.iid)
            pos = self.position_size(self.iid)
            upnl = 0.0
            if abs(pos) > 1e-9:
                liq = self.last_bid(self.iid) if pos > 0 else self.last_ask(self.iid)
                if liq is not None and self.pos_open_price > 0:
                    upnl = (liq - self.pos_open_price) * pos
            Path(self.deals_out).write_text(
                json.dumps({"deals": self.deals, "balance": bal, "equity": bal + upnl}),
                encoding="utf-8",
            )
'''


# --------------------------------------------------------------------------- MT5 HTML report parser (EN + zh-CN)
def _parse_float(text: str) -> float:
    cleaned = re.sub(r"[\s\u00a0]", "", text.strip())
    if not cleaned:
        return 0.0
    m = re.match(r"^[+-]?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else 0.0


def parse_mt5_report(htm_path: Path) -> dict[str, Any]:
    """Parse MT5 Strategy Tester UTF-16/UTF-8 HTML report into net profit, balance, swap, and deal list."""
    raw = htm_path.read_bytes()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", errors="replace")
    rows: list[list[str]] = []

    class TableParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.in_cell = False
            self.cur_row: list[str] = []
            self.cur_cell: list[str] = []

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self.cur_row = []
            elif tag in ("td", "th"):
                self.in_cell = True
                self.cur_cell = []

        def handle_endtag(self, tag):
            if tag in ("td", "th"):
                self.in_cell = False
                self.cur_row.append(" ".join("".join(self.cur_cell).split()))
            elif tag == "tr" and self.cur_row:
                rows.append(self.cur_row)

        def handle_data(self, data):
            if self.in_cell:
                self.cur_cell.append(data)

    TableParser().feed(text)

    net_profit = 0.0
    deposit = 100_000.0
    for row in rows[:60]:
        for idx in range(0, len(row) - 1, 2):
            k = row[idx].rstrip(":").strip()
            v = row[idx + 1]
            if k in ("Total Net Profit", "总净盈利"):
                net_profit = _parse_float(v)
            elif k in ("Initial Deposit", "初始入金"):
                deposit = _parse_float(v)

    deals_idx = next((i for i, r in enumerate(rows) if len(r) == 1 and r[0] in ("Deals", "成交")), None)
    deals: list[dict[str, Any]] = []
    if deals_idx is not None:
        for row in rows[deals_idx + 2 :]:
            if len(row) < 12:
                continue
            side = row[3].strip().lower()
            direction = row[4].strip().lower()
            if side not in ("buy", "sell") or direction not in ("in", "out", "in/out"):
                continue
            ts = dt.datetime.strptime(row[0].strip(), "%Y.%m.%d %H:%M:%S").replace(tzinfo=dt.UTC)
            deals.append({
                "time_sec": int(ts.timestamp()),
                "time_str": row[0].strip(),
                "symbol": row[2].strip(),
                "side": side,
                "direction": direction,
                "lots": _parse_float(row[5]),
                "price": _parse_float(row[6]),
                "commission": _parse_float(row[8]),
                "swap": _parse_float(row[9]),
                "profit": _parse_float(row[10]),
                "balance": _parse_float(row[11]),
                "comment": row[12].strip() if len(row) > 12 else "",
            })

    return {
        "deposit": deposit,
        "net_profit": net_profit,
        "final_balance": deposit + net_profit,
        "deals": deals,
    }


# --------------------------------------------------------------------------- Portable MT5 automation & data export
def kill_portable_mt5(portable_dir: Path) -> None:
    target = str((portable_dir / "terminal64.exe").resolve()).lower()
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='terminal64.exe'\" | "
        f"Where-Object {{ $_.ExecutablePath -and $_.ExecutablePath.ToLower() -eq '{target}' }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)


def run_mt5_tester(
    portable_dir: Path,
    expert_rel: str,
    symbol: str,
    from_date: str,
    to_date: str,
    model: int,
    report_name: str,
    *,
    deposit: float = 100_000.0,
    leverage: int = 100,
    timeout: int = 420,
) -> Path:
    kill_portable_mt5(portable_dir)
    ini_path = portable_dir / f"tester_{report_name}.ini"
    ini_text = "\r\n".join([
        "[Tester]",
        f"Expert={expert_rel}",
        f"Symbol={symbol}",
        "Period=H1",
        f"Deposit={int(deposit)}",
        "Currency=USD",
        f"Leverage={int(leverage)}",
        f"Model={int(model)}",
        "ExecutionMode=0",
        f"FromDate={from_date}",
        f"ToDate={to_date}",
        "ForwardMode=0",
        "Visual=0",
        f"Report={report_name}",
        "ReplaceReport=1",
        "ShutdownTerminal=1",
        "",
    ])
    ini_path.write_text(ini_text, encoding="ascii")
    htm_path = portable_dir / f"{report_name}.htm"
    if htm_path.exists():
        htm_path.unlink()
    proc = subprocess.Popen([str(portable_dir / "terminal64.exe"), "/portable", f"/config:{ini_path}"])
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_portable_mt5(portable_dir)
        raise RuntimeError(f"MT5 Strategy Tester timed out for {expert_rel} {symbol} model={model}") from None
    if not htm_path.is_file():
        raise RuntimeError(f"MT5 Strategy Tester did not produce {htm_path}")
    return htm_path


def _month_ranges(start_dt: dt.datetime, end_dt: dt.datetime) -> list[tuple[str, dt.datetime, dt.datetime]]:
    out = []
    cur = dt.datetime(start_dt.year, start_dt.month, 1, tzinfo=dt.UTC)
    while cur < end_dt:
        nxt = dt.datetime(cur.year + (1 if cur.month == 12 else 0), (cur.month % 12) + 1, 1, tzinfo=dt.UTC)
        a = max(cur, start_dt)
        b = min(nxt, end_dt)
        out.append((f"{cur.year:04d}-{cur.month:02d}", a, b))
        cur = nxt
    return out


def export_symbol_data_from_portable_mt5(
    portable_dir: Path,
    work_dir: Path,
    symbols: list[str],
    from_date: str,
    to_date: str,
) -> dict[str, dict[str, Any]]:
    """Export symbol specs, warm-up H1 bars, M1 bars (with spread), and immutable monthly quote Parquet files
    matching Market's exact `quotes` schema: `time` (int64 ns), `bid` (float64), `ask` (float64), `flags` (int32)."""
    import MetaTrader5 as mt5

    kill_portable_mt5(portable_dir)
    if not mt5.initialize(path=str(portable_dir / "terminal64.exe"), portable=True, timeout=60_000):
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")

    start_dt = dt.datetime.strptime(from_date, "%Y.%m.%d").replace(tzinfo=dt.UTC)
    end_dt = dt.datetime.strptime(to_date, "%Y.%m.%d").replace(tzinfo=dt.UTC)
    warmup_start = start_dt - dt.timedelta(days=45)
    meta: dict[str, dict[str, Any]] = {}

    try:
        for sym in symbols:
            mt5.symbol_select(sym, True)
            info = mt5.symbol_info(sym)
            if info is None:
                raise RuntimeError(f"Symbol {sym} not found in portable MT5")
            spec = {
                "symbol": sym,
                "digits": int(info.digits),
                "point": float(info.point),
                "contractSize": float(info.trade_contract_size),
                "calcMode": int(info.trade_calc_mode),
                "swapMode": int(info.swap_mode),
                "swapLong": float(info.swap_long),
                "swapShort": float(info.swap_short),
                "swapRollover3Days": int(info.swap_rollover3days),
                "volumeMin": float(info.volume_min),
                "volumeStep": float(info.volume_step),
                "volumeMax": float(info.volume_max),
                "currencyBase": str(info.currency_base),
                "currencyProfit": str(info.currency_profit),
                "currencyMargin": str(info.currency_margin),
                "assetClass": "precious_metal" if sym.startswith("XAU") or sym.startswith("XAG") else "fx",
            }
            sym_dir = work_dir / sym
            sym_dir.mkdir(parents=True, exist_ok=True)

            # 1. Warmup H1 bars strictly BEFORE start_dt
            h1_path = sym_dir / f"warmup_h1_{from_date}.parquet"
            if not h1_path.is_file():
                rates = None
                for _ in range(5):
                    rates = mt5.copy_rates_range(sym, mt5.TIMEFRAME_H1, warmup_start, start_dt - dt.timedelta(seconds=1))
                    if rates is not None and len(rates) >= 120:
                        break
                    time.sleep(2)
                if rates is None or len(rates) == 0:
                    raise RuntimeError(f"No warmup H1 bars for {sym}")
                df_h1 = pd.DataFrame({
                    "hour": (rates["time"].astype(np.int64) // 3600),
                    "open": rates["open"].astype(np.float64),
                    "high": rates["high"].astype(np.float64),
                    "low": rates["low"].astype(np.float64),
                    "close": rates["close"].astype(np.float64),
                })
                df_h1.to_parquet(h1_path, index=False)

            # 2. M1 bars (with spread) inside [start_dt, end_dt)
            m1_path = sym_dir / f"m1_{from_date}_{to_date}.parquet"
            if not m1_path.is_file():
                m1 = None
                for _ in range(5):
                    m1 = mt5.copy_rates_range(sym, mt5.TIMEFRAME_M1, start_dt, end_dt - dt.timedelta(seconds=1))
                    if m1 is not None and len(m1) > 1000:
                        break
                    time.sleep(2)
                if m1 is None or len(m1) == 0:
                    raise RuntimeError(f"No M1 bars for {sym}")
                df_m1 = pd.DataFrame({
                    "time": m1["time"].astype(np.int64) * 1_000_000_000,
                    "open": m1["open"].astype(np.float64),
                    "high": m1["high"].astype(np.float64),
                    "low": m1["low"].astype(np.float64),
                    "close": m1["close"].astype(np.float64),
                    "spread": m1["spread"].astype(np.float64),
                    "volume": m1["tick_volume"].astype(np.float64),
                })
                df_m1.to_parquet(m1_path, index=False)

            # 3. Monthly quote-tick Parquet files matching Market's exact `quotes` schema
            quote_files: list[str] = []
            total_ticks = 0
            for ym, m_start, m_end in _month_ranges(start_dt, end_dt):
                q_path = sym_dir / f"quotes_{ym}.parquet"
                if not q_path.is_file():
                    ticks = None
                    for _attempt in range(6):
                        ticks = mt5.copy_ticks_range(sym, m_start, m_end, mt5.COPY_TICKS_ALL)
                        if ticks is not None and len(ticks) > 0:
                            break
                        time.sleep(2)
                    if ticks is None or len(ticks) == 0:
                        continue
                    t_ns = ticks["time_msc"].astype(np.int64) * 1_000_000
                    lo_ns = int(m_start.timestamp() * 1_000_000_000)
                    hi_ns = int(m_end.timestamp() * 1_000_000_000)
                    bids = ticks["bid"].astype(np.float64)
                    asks = ticks["ask"].astype(np.float64)
                    flags = ticks["flags"].astype(np.int32)
                    mask = (t_ns >= lo_ns) & (t_ns < hi_ns) & (bids > 0) & (asks > 0)
                    if not mask.any():
                        continue
                    tbl = pa.table({
                        "time": pa.array(t_ns[mask], type=pa.int64()),
                        "bid": pa.array(bids[mask], type=pa.float64()),
                        "ask": pa.array(asks[mask], type=pa.float64()),
                        "flags": pa.array(flags[mask], type=pa.int32()),
                    })
                    pq.write_table(tbl, q_path, compression="snappy")
                pf = pq.ParquetFile(q_path)
                total_ticks += pf.metadata.num_rows
                quote_files.append(str(q_path))

            spec_path = sym_dir / "spec.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            meta[sym] = {
                "spec": spec,
                "warmup_h1": str(h1_path),
                "m1_path": str(m1_path),
                "quote_files": quote_files,
                "total_ticks": total_ticks,
            }
            print(f"[export] {sym}: {total_ticks:,} ticks across {len(quote_files)} monthly files", flush=True)
    finally:
        mt5.shutdown()
        kill_portable_mt5(portable_dir)
    return meta


# --------------------------------------------------------------------------- Nautilus Quant CFD runner
def find_nautilus_python(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env_py = os.environ.get("TALYX_NATIVE_PYTHON")
    if env_py and Path(env_py).is_file():
        return Path(env_py)
    base = ROOT / "output" / "native-smoke"
    if base.is_dir():
        for pattern in ("strategy-*/Scripts/python.exe", "fees-*/Scripts/python.exe"):
            for cand in sorted(base.glob(pattern)):
                return cand
    raise RuntimeError("Could not locate Nautilus strategy Python interpreter; pass --nautilus-python")


def run_quant_cfd(
    nautilus_py: Path,
    work_dir: Path,
    ea_key: str,
    symbol: str,
    mode: str,
    sym_meta: dict[str, Any],
    from_date: str,
    to_date: str,
    *,
    deposit: float = 100_000.0,
    leverage: int = 100,
    non_streaming: bool = False,
    start_ns_override: int | None = None,
    end_ns_override: int | None = None,
) -> dict[str, Any]:
    run_dir = work_dir / f"quant_{ea_key}_{symbol}_{mode}{'_full' if non_streaming else ''}"
    run_dir.mkdir(parents=True, exist_ok=True)
    src_dir = run_dir / "src"
    src_dir.mkdir(exist_ok=True)
    (src_dir / "main.py").write_text(
        MOVING_AVERAGE_STRATEGY if ea_key == "ma" else MACD_SAMPLE_STRATEGY,
        encoding="utf-8",
    )
    deals_out = run_dir / "deals.json"
    if deals_out.exists():
        deals_out.unlink()

    spec = sym_meta["spec"]
    runner_script = run_dir / "run_nautilus.py"
    payload = {
        "src_dir": str(src_dir),
        "deals_out": str(deals_out),
        "ea_key": ea_key,
        "symbol": symbol,
        "mode": mode,
        "spec": spec,
        "warmup_h1": sym_meta["warmup_h1"],
        "m1_path": sym_meta["m1_path"],
        "quote_files": sym_meta["quote_files"],
        "deposit": deposit,
        "leverage": leverage,
        "non_streaming": non_streaming,
        "start_ns": start_ns_override,
        "end_ns": end_ns_override,
    }
    payload_path = run_dir / "payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")

    runner_code = r'''
import json, sys, time
from pathlib import Path
import numpy as np, pandas as pd
from native.cfd_execution import (
    DEFAULT_CHUNK_SIZE, QuoteWranglerCache, build_cfd_instrument, cfd_fee_model, cfd_m1_fill_model,
    cfd_nightly_swap_module, effective_nautilus_margin_init, iter_quote_parquet_batches, iter_wrangled_quote_chunks,
    synthesize_m1_quotes, unit_size_precision,
)
from native.object_backtest import load_strategy
from native.process_memory import peak_memory
from native.strategy_costs import Ledger
from nautilus_trader.backtest import BacktestEngine, BacktestEngineConfig
from nautilus_trader.common import LoggerConfig
from nautilus_trader.data import DataEngineConfig
from nautilus_trader.model import (
    AccountType, Bar, BarType, BookType, Currency, InstrumentId, Money, OmsType,
    Price, Quantity, StandardMarginModel, Venue,
)
from nautilus_trader.portfolio import PortfolioConfig
from nautilus_trader.risk import RiskEngineConfig
import talyx_quant as q

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
sys.path.insert(0, cfg["src_dir"])

spec = cfg["spec"]
sym = cfg["symbol"]
iid_str = f"{sym}.MT5"
bt_str = f"{iid_str}-1-HOUR-BID-EXTERNAL"
digits = int(spec["digits"])
point = float(spec["point"])
cs = float(spec["contractSize"])
sz_prec, sz_inc = unit_size_precision(float(spec["volumeStep"]), cs)

df_w = pd.read_parquet(cfg["warmup_h1"])
init_px = float(df_w["close"].iloc[-1])
m_init = effective_nautilus_margin_init(spec, init_px, leverage=cfg["leverage"], account_currency="USD")

inst_item = {
    "id": iid_str, "type": "cfd", "symbol": sym,
    "currency": spec["currencyProfit"] or "USD", "baseCurrency": spec["currencyBase"],
    "assetClass": spec["assetClass"], "pricePrecision": digits, "sizePrecision": sz_prec,
    "priceIncrement": f"{point:.{digits}f}", "sizeIncrement": sz_inc,
    "marginInit": str(m_init), "marginMaint": str(m_init),
    "timezone": "UTC", "dayStart": "00:00", "cfd": spec,
}

t_start = time.perf_counter()
ledger = Ledger()
strategy_box = [None]
iid_obj = InstrumentId.from_str(iid_str)
bt_obj = BarType.from_str(bt_str)

def _clock():
    return strategy_box[0].clock.timestamp_ns() if strategy_box[0] is not None else 0

def _px(name, ts_ns):
    s = strategy_box[0]
    if s is not None:
        tk = s.cache.quote(iid_obj)
        if tk is not None:
            return float(tk.bid_price.as_double())
    return init_px

fee_mod = cfd_fee_model(0.0, "USD", {iid_str: cs})
has_swap = int(spec.get("swapMode") or 0) != 0 and (
    float(spec.get("swapLong") or 0.0) != 0.0 or float(spec.get("swapShort") or 0.0) != 0.0
)
swap_modules = (
    [cfd_nightly_swap_module({iid_str: spec}, {iid_str: ("UTC", "00:00")}, "USD", ledger, _px)]
    if has_swap
    else []
)
engine = BacktestEngine(BacktestEngineConfig(
    logging=LoggerConfig(bypass_logging=True, print_config=False),
    bypass_logging=True,
    portfolio=PortfolioConfig(snapshot_interval_ms=None),
    data_engine=DataEngineConfig(),
    risk_engine=RiskEngineConfig(),
))
engine.add_venue(
    Venue("MT5"), OmsType.NETTING, AccountType.MARGIN,
    [Money.from_str(f"{cfg['deposit']} USD")],
    base_currency=Currency.from_str("USD"),
    fee_model=fee_mod,
    fill_model=cfd_m1_fill_model() if cfg["mode"] == "m1" else None,
    modules=swap_modules,
    book_type=BookType.L1_MBP,
    default_leverage=cfg["leverage"],
    margin_model=StandardMarginModel(),
    liquidity_consumption=False,
    bar_execution=False,
    liquidation_enabled=False,
)
engine.add_instrument(build_cfd_instrument(inst_item))

q._bind_parameters({"warmup_path": cfg["warmup_h1"], "deals_out": cfg["deals_out"], "exec_mode": cfg["mode"]})
q._bind_calendars({iid_str: ("UTC", "00:00")})
invocation = {
    "source": cfg["src_dir"],
    "barTypes": [bt_str] if cfg["ea_key"] == "ma" else [],
    "runSettings": {"kind": "cfd", "currency": "USD", "leverage": cfg["leverage"]},
}
strat = load_strategy(invocation, {"strategy": {"module": "main"}, "instruments": [inst_item]})
strategy_box[0] = strat
engine.add_strategy(strat)

# Helper to build exact H1 boundary bars from tick arrays (so bar-driven strategies like Moving Average
# never take 66M Python on_quote callbacks, while Nautilus Rust fills against every exact L1 Bid/Ask tick!)
class H1BarEmitter:
    def __init__(self):
        self.cur_hour = None
        self.cur_o = 0.0
        self.cur_c = 0.0
        self.tick_vol = 0

    def extract(self, t_arr: np.ndarray, b_arr: np.ndarray, flags_arr: np.ndarray | None = None) -> list:
        hours = t_arr // 3_600_000_000_000
        change_idx = np.flatnonzero(np.r_[True, hours[1:] != hours[:-1]])
        bars = []
        for k in range(len(change_idx)):
            i0 = int(change_idx[k])
            i1 = int(change_idx[k + 1] - 1) if k + 1 < len(change_idx) else len(t_arr) - 1
            h = int(hours[i0])
            o_val = float(b_arr[i0])
            c_val = float(b_arr[i1])
            ts = int(t_arr[i0])
            if self.cur_hour is None:
                px_s = f"{o_val:.{digits}f}"
                bars.append(Bar(bt_obj, Price.from_str(px_s), Price.from_str(px_s), Price.from_str(px_s), Price.from_str(px_s), Quantity.from_str("0"), ts + 1, ts + 1))
                self.cur_hour = h
                self.cur_o = o_val
                self.cur_c = c_val
                self.tick_vol = 1
            elif h != self.cur_hour:
                os_ = f"{self.cur_o:.{digits}f}"
                cs_ = f"{self.cur_c:.{digits}f}"
                hi_ = f"{max(self.cur_o, self.cur_c):.{digits}f}"
                lo_ = f"{min(self.cur_o, self.cur_c):.{digits}f}"
                bars.append(Bar(bt_obj, Price.from_str(os_), Price.from_str(hi_), Price.from_str(lo_), Price.from_str(cs_), Quantity.from_str("1"), ts + 1, ts + 1))
                self.cur_hour = h
                self.cur_o = o_val
                self.cur_c = c_val
                self.tick_vol = 1
            else:
                self.cur_c = c_val
            # In MT5 real-tick mode, Ask-only ticks (without TICK_FLAG_BID=2) do NOT increment rt[1].tick_volume,
            # so Moving Average.mq5 sees rt[1].tick_volume == 1 again until a second Bid tick arrives!
            if flags_arr is not None and self.tick_vol == 1:
                j_start = i0 + 1 if (k > 0 or h == self.cur_hour) else i0
                j = j_start
                while j <= i1 and self.tick_vol == 1:
                    if int(flags_arr[j]) & 2:
                        self.tick_vol += 1
                        break
                    px_s = f"{float(b_arr[j]):.{digits}f}"
                    tj = int(t_arr[j])
                    bars.append(Bar(bt_obj, Price.from_str(px_s), Price.from_str(px_s), Price.from_str(px_s), Price.from_str(px_s), Quantity.from_str("0"), tj + 1, tj + 1))
                    j += 1
        return bars

emitter = H1BarEmitter() if cfg["ea_key"] == "ma" else None
cache = QuoteWranglerCache(iid_str, digits, sz_prec)
tick_count = 0
last_ts_ns = 0

if cfg["mode"] == "ticks":
    if cfg["non_streaming"]:
        all_ticks, all_bars = [], []
        for batch in iter_quote_parquet_batches(
            cfg["quote_files"], start_ns=cfg["start_ns"], end_ns=cfg["end_ns"], batch_size=DEFAULT_CHUNK_SIZE, with_flags=(emitter is not None)
        ):
            t_arr, b_arr, a_arr = batch[0], batch[1], batch[2]
            f_arr = batch[3] if emitter is not None else None
            tick_count += len(t_arr)
            last_ts_ns = int(t_arr[-1])
            all_ticks.extend(cache.wrangle(t_arr, b_arr, a_arr))
            if emitter is not None:
                all_bars.extend(emitter.extract(t_arr, b_arr, f_arr))
        if all_ticks:
            engine.add_data(all_ticks, validate=False, sort=True)
        if all_bars:
            engine.add_data(all_bars, validate=False, sort=True)
        engine.run()
    else:
        if emitter is not None:
            # Prefetch ticks AND H1 bars together in background thread
            from concurrent.futures import ThreadPoolExecutor
            def _prod(t_arr, b_arr, a_arr, f_arr):
                return int(t_arr[-1]), len(t_arr), cache.wrangle(t_arr, b_arr, a_arr), emitter.extract(t_arr, b_arr, f_arr)
            batches = iter_quote_parquet_batches(cfg["quote_files"], start_ns=cfg["start_ns"], end_ns=cfg["end_ns"], batch_size=DEFAULT_CHUNK_SIZE, with_flags=True)
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    first = next(batches)
                except StopIteration:
                    first = None
                if first is not None:
                    pending = pool.submit(_prod, *first)
                    for nxt in batches:
                        c_end, cnt, ticks, bars = pending.result()
                        pending = pool.submit(_prod, *nxt)
                        tick_count += cnt; last_ts_ns = c_end
                        engine.add_data(ticks, validate=False, sort=True)
                        if bars:
                            engine.add_data(bars, validate=False, sort=True)
                        engine.run(streaming=True)
                        engine.clear_data()
                    c_end, cnt, ticks, bars = pending.result()
                    tick_count += cnt; last_ts_ns = c_end
                    engine.add_data(ticks, validate=False, sort=True)
                    if bars:
                        engine.add_data(bars, validate=False, sort=True)
                    engine.run(streaming=True)
                    engine.clear_data()
        else:
            for c_end, cnt, _lb, _la, ticks in iter_wrangled_quote_chunks(
                cache, cfg["quote_files"], start_ns=cfg["start_ns"], end_ns=cfg["end_ns"], batch_size=DEFAULT_CHUNK_SIZE
            ):
                tick_count += cnt; last_ts_ns = c_end
                engine.add_data(ticks, validate=False, sort=True)
                engine.run(streaming=True)
                engine.clear_data()
        engine.end()
else:
    df_m1 = pd.read_parquet(cfg["m1_path"])
    if cfg["start_ns"] is not None:
        df_m1 = df_m1[df_m1["time"] >= cfg["start_ns"]]
    if cfg["end_ns"] is not None:
        df_m1 = df_m1[df_m1["time"] <= cfg["end_ns"]]
    rows_per_chunk = max(1, DEFAULT_CHUNK_SIZE // 4)
    for off in range(0, len(df_m1), rows_per_chunk):
        sl = df_m1.iloc[off : off + rows_per_chunk]
        t_arr, b_arr, a_arr = synthesize_m1_quotes(
            sl["time"].to_numpy(dtype=np.int64),
            sl["open"].to_numpy(dtype=np.float64),
            sl["high"].to_numpy(dtype=np.float64),
            sl["low"].to_numpy(dtype=np.float64),
            sl["close"].to_numpy(dtype=np.float64),
            sl["spread"].to_numpy(dtype=np.float64),
            point,
        )
        tick_count += len(t_arr); last_ts_ns = int(t_arr[-1])
        engine.add_data(cache.wrangle(t_arr, b_arr, a_arr), validate=False, sort=True)
        if emitter is not None:
            bars = emitter.extract(t_arr, b_arr)
            if bars:
                engine.add_data(bars, validate=False, sort=True)
        engine.run(streaming=True)
        engine.clear_data()
    engine.end()

elapsed = round(time.perf_counter() - t_start, 3)
peak_mem = peak_memory()
out_data = json.loads(Path(cfg["deals_out"]).read_text(encoding="utf-8"))
settled_swap_cost = sum(float(e["amount"]) for e in ledger.entries if e["kind"] == "swap")
final_eq = out_data["equity"]
engine.dispose()
print(json.dumps({
    "ticks": tick_count,
    "elapsed_s": elapsed,
    "peak_memory_bytes": peak_mem,
    "swap_net": round(-settled_swap_cost, 4),
    "final_balance": round(out_data["balance"], 4),
    "final_equity": round(final_eq, 4),
    "net_profit": round(final_eq - cfg["deposit"], 4),
    "deals": out_data["deals"],
}))
'''
    runner_script.write_text(runner_code, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{ROOT};{ROOT / 'sdk'};{ROOT / 'modules' / 'quant'}"
    completed = subprocess.run(
        [str(nautilus_py), "-B", str(runner_script), str(payload_path)],
        capture_output=True, text=True, timeout=600, env=env,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"Quant CFD run failed ({ea_key}/{symbol}/{mode}):\n{completed.stderr[-3000:]}")
    return json.loads(completed.stdout.strip().splitlines()[-1])


# --------------------------------------------------------------------------- Parity comparator
def compare_runs(mt5_res: dict[str, Any], quant_res: dict[str, Any], point: float) -> dict[str, Any]:
    mt5_deals = [d for d in mt5_res["deals"] if d.get("comment") != "end of test"]
    q_deals = quant_res["deals"]

    n_mt5, n_q = len(mt5_deals), len(q_deals)
    n_min = min(n_mt5, n_q)
    max_price_diff_pts = 0.0
    max_time_diff_sec = 0
    dir_mismatches = 0
    lot_mismatches = 0
    first_mismatch = None

    for i in range(n_min):
        md, qd = mt5_deals[i], q_deals[i]
        t_diff = abs(int(md["time_sec"]) - int(qd["time_sec"]))
        p_diff_pts = abs(float(md["price"]) - float(qd["price"])) / point
        if t_diff > max_time_diff_sec:
            max_time_diff_sec = t_diff
        if p_diff_pts > max_price_diff_pts:
            max_price_diff_pts = p_diff_pts
        if md["side"] != qd["side"] or md["direction"] != qd["direction"]:
            dir_mismatches += 1
            if first_mismatch is None:
                first_mismatch = {"index": i, "mt5": md, "quant": qd}
        if abs(float(md["lots"]) - float(qd["lots"])) > 1e-6:
            lot_mismatches += 1
            if first_mismatch is None:
                first_mismatch = {"index": i, "mt5": md, "quant": qd}

    mt5_np = float(mt5_res["net_profit"])
    q_np = float(quant_res["net_profit"])
    denom = max(abs(mt5_np), 1.0)
    net_profit_diff_pct = abs(q_np - mt5_np) / denom * 100.0

    passed = (
        n_mt5 == n_q
        and dir_mismatches == 0
        and lot_mismatches == 0
        and max_price_diff_pts <= 1.0 + 1e-6
        and net_profit_diff_pct <= 1.0
    )
    return {
        "passed": passed,
        "mt5_deals": n_mt5,
        "quant_deals": n_q,
        "dir_mismatches": dir_mismatches,
        "lot_mismatches": lot_mismatches,
        "max_time_diff_sec": max_time_diff_sec,
        "max_price_diff_pts": round(max_price_diff_pts, 4),
        "mt5_net_profit": round(mt5_np, 2),
        "quant_net_profit": round(q_np, 2),
        "net_profit_diff_pct": round(net_profit_diff_pct, 4),
        "quant_elapsed_s": quant_res["elapsed_s"],
        "quant_peak_mb": round((quant_res.get("peak_memory_bytes") or 0) / (1024 * 1024), 1),
        "quant_ticks": quant_res["ticks"],
        "first_mismatch": first_mismatch,
    }


def main():
    parser = argparse.ArgumentParser(description="MT5 Strategy Tester vs TALYX Quant CFD parity & benchmark tool")
    parser.add_argument("--portable-dir", required=True, help="Isolated portable MT5 folder (NEVER Program Files)")
    parser.add_argument("--work-dir", default=str(ROOT / "output" / "tmp" / "mt5-check-work"))
    parser.add_argument("--nautilus-python", default=None)
    parser.add_argument("--from-date", default="2025.07.01")
    parser.add_argument("--to-date", default="2025.12.31")
    parser.add_argument("--symbols", default="EURUSD,XAUUSD")
    parser.add_argument("--eas", default="ma,macd")
    parser.add_argument("--modes", default="ticks,m1")
    parser.add_argument("--benchmark-xauusd", action="store_true")
    parser.add_argument("--skip-mt5", action="store_true", help="Reuse existing MT5 HTML reports & exported data in work-dir")
    parser.add_argument("--via-market", default=None, help="Optional TALYX Market base URL for quote/bar export")
    args = parser.parse_args()

    portable_dir = Path(args.portable_dir).resolve()
    if "program files" in str(portable_dir).lower():
        raise SystemExit("Refusing to run against Program Files MetaTrader 5 — use an isolated portable copy.")
    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    nautilus_py = find_nautilus_python(args.nautilus_python)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    eas = [e.strip().lower() for e in args.eas.split(",") if e.strip()]
    modes = [m.strip().lower() for m in args.modes.split(",") if m.strip()]

    ea_paths = {
        "ma": r"Examples\Moving Average\Moving Average.ex5",
        "macd": r"Examples\MACD\MACD Sample.ex5",
    }
    mode_models = {"ticks": 4, "m1": 1}

    # Step 1: Run MT5 Strategy Tester first so portable MT5 downloads complete tick & M1 history from server!
    mt5_results: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ea in eas:
        for sym in symbols:
            for mode in modes:
                report_name = f"chk_{ea}_{sym}_{mode}"
                htm = portable_dir / f"{report_name}.htm"
                if not (args.skip_mt5 and htm.is_file()):
                    print(f"[mt5] Running {ea.upper()} | {sym} | {mode} ({args.from_date}..{args.to_date})...", flush=True)
                    htm = run_mt5_tester(portable_dir, ea_paths[ea], sym, args.from_date, args.to_date, mode_models[mode], report_name)
                mt5_results[(ea, sym, mode)] = parse_mt5_report(htm)
                r = mt5_results[(ea, sym, mode)]
                print(f"[mt5]   {ea.upper()} {sym} {mode}: deals={len(r['deals'])} net_profit={r['net_profit']:.2f}", flush=True)

    # Step 2: Export the exact downloaded monthly Parquet ticks + M1 + warmup H1 bars from portable MT5
    if args.skip_mt5 and all((work_dir / s / "spec.json").is_file() for s in symbols):
        meta = {}
        for s in symbols:
            sd = work_dir / s
            qfiles = sorted(str(p) for p in sd.glob("quotes_*.parquet"))
            meta[s] = {
                "spec": json.loads((sd / "spec.json").read_text(encoding="utf-8")),
                "warmup_h1": str(sd / f"warmup_h1_{args.from_date}.parquet"),
                "m1_path": str(sd / f"m1_{args.from_date}_{args.to_date}.parquet"),
                "quote_files": qfiles,
                "total_ticks": sum(pq.ParquetFile(p).metadata.num_rows for p in qfiles),
            }
    else:
        meta = export_symbol_data_from_portable_mt5(portable_dir, work_dir, symbols, args.from_date, args.to_date)

    # Step 3: Run Quant CFD engine and compare every case
    summary = []
    all_ok = True
    for ea in eas:
        for sym in symbols:
            for mode in modes:
                print(f"\n=== Quant {ea.upper()} | {sym} | {mode} ({args.from_date}..{args.to_date}) ===", flush=True)
                q_res = run_quant_cfd(nautilus_py, work_dir, ea, sym, mode, meta[sym], args.from_date, args.to_date)
                cmp_res = compare_runs(mt5_results[(ea, sym, mode)], q_res, float(meta[sym]["spec"]["point"]))
                cmp_res.update({"ea": ea, "symbol": sym, "mode": mode})
                summary.append(cmp_res)
                if not cmp_res["passed"]:
                    all_ok = False
                print(json.dumps(cmp_res, indent=2), flush=True)

    if args.benchmark_xauusd and "XAUUSD" in meta:
        print("\n=== 2-week XAUUSD streaming vs non-streaming exact match ===", flush=True)
        start_dt = dt.datetime.strptime(args.from_date, "%Y.%m.%d").replace(tzinfo=dt.UTC)
        w_start = int(start_dt.timestamp() * 1_000_000_000)
        w_end = int((start_dt + dt.timedelta(days=14)).timestamp() * 1_000_000_000)
        r_stream = run_quant_cfd(nautilus_py, work_dir, "ma", "XAUUSD", "ticks", meta["XAUUSD"], args.from_date, args.to_date, non_streaming=False, start_ns_override=w_start, end_ns_override=w_end)
        r_full = run_quant_cfd(nautilus_py, work_dir, "ma", "XAUUSD", "ticks", meta["XAUUSD"], args.from_date, args.to_date, non_streaming=True, start_ns_override=w_start, end_ns_override=w_end)
        exact_match = (r_stream["deals"] == r_full["deals"]) and (abs(r_stream["final_equity"] - r_full["final_equity"]) < 1e-6)
        print(f"2-week streaming vs non-streaming exact match: {exact_match} (deals={len(r_stream['deals'])}, eq={r_stream['final_equity']})", flush=True)
        if not exact_match:
            all_ok = False

    (work_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===")
    for row in summary:
        status = "PASS" if row["passed"] else "FAIL"
        print(
            f"[{status}] {row['ea']:4s} {row['symbol']:6s} {row['mode']:5s} | "
            f"deals {row['quant_deals']}/{row['mt5_deals']} | "
            f"maxPxDiff={row['max_price_diff_pts']}pt | "
            f"netProfit Q={row['quant_net_profit']} vs MT5={row['mt5_net_profit']} ({row['net_profit_diff_pct']}%) | "
            f"time={row['quant_elapsed_s']}s peakRAM={row['quant_peak_mb']}MB ticks={row['quant_ticks']:,}"
        )
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
