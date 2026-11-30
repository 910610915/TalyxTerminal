"""The three ready-made strategies on synthetic bars and library values, in the fixed strategy environment.

Not part of the daily suite; see test_strategy_object.py for how to run the native checks.
"""
from __future__ import annotations

import itertools
import json
import os
import subprocess

import numpy as np
import pandas as pd
import pytest

from modules.quant.native.strategy_presets import PRESETS
from tests.native.environments import environment
from tests.native.test_strategy_object import QUANT

pytestmark = pytest.mark.skipif(not os.environ.get("TALYX_NATIVE_SMOKE"), reason="Set TALYX_NATIVE_SMOKE=1 to run native engines")

HOUR_NS = 3_600_000_000_000
NAMES = ["AAA", "BBB", "CCC", "DDD"]
HOURS = 24 * 12


def instrument_id(name, perpetual):
    return f"{name}USDT-PERP.OKX" if perpetual else f"{name}USDT.OKX"


def bars(root, perpetual, count):
    rng = np.random.default_rng(3)
    opened = pd.date_range("2024-01-01", periods=HOURS, freq="h", tz="UTC")
    ends = opened.as_unit("ns").asi8 + HOUR_NS
    frames, terms = [], []
    for number, name in enumerate(NAMES[:count]):
        identity = instrument_id(name, perpetual)
        close = 100 * (1 + number) * np.exp(np.cumsum(rng.normal((number - 1.5) * 0.0004, 0.004, HOURS)))
        start = np.r_[close[0], close[:-1]]
        text = lambda values: [format(round(float(value), 2), "f") for value in values]
        frames.append(pd.DataFrame({"open": text(start), "high": text(np.maximum(start, close) * 1.001), "low": text(np.minimum(start, close) * .999),
                                    "close": text(close), "volume": [format(value, "f") for value in rng.uniform(1000, 5000, HOURS).round(3)], "instrument": identity,
                                    "barType": identity + "-1-HOUR-LAST-EXTERNAL", "ts_event": ends, "ts_init": ends}))
        terms.append({"id": identity, "type": "perpetual" if perpetual else "spot", "symbol": f"{name}USDT" + ("-PERP" if perpetual else ""), "currency": "USDT",
                      "baseCurrency": name, "pricePrecision": 2, "sizePrecision": 3, "priceIncrement": "0.01", "sizeIncrement": "0.001",
                      **({"settlementCurrency": "USDT"} if perpetual else {})})
    pd.concat(frames, ignore_index=True).to_parquet(root / "bars.parquet", index=False)
    return terms, [instrument_id(name, perpetual) + "-1-HOUR-LAST-EXTERNAL" for name in NAMES[:count]]


def library(root, perpetual, signal, count, skip=None):
    """One value per symbol at each midnight (the close of the day's last hour), AAA..DDD scored by `signal(day, number)`."""
    rows = []
    start = pd.Timestamp("2024-01-01", tz="UTC").value
    for day in range(1, HOURS // 24):
        available = start + day * 24 * HOUR_NS
        for number, name in enumerate(NAMES[:count]):
            if skip == (day, name):
                continue
            if signal(day, number) is None:
                continue
            rows.append({"name": "momentum", "instrument": instrument_id(name, perpetual), "field": "score", "value": float(signal(day, number)), "version": 2,
                         "ts_event": available - HOUR_NS, "ts_init": available})
    pd.DataFrame(rows).sort_values("ts_init", kind="stable").to_parquet(root / "library.parquet", index=False)


def run(root, preset, params, *, perpetual=False, signal=lambda day, number: number, skip=None, symbols=len(NAMES)):
    (root / "source").mkdir()
    (root / "output").mkdir()
    (root / "source" / "strategy.py").write_text(PRESETS[preset]["source"], encoding="utf-8")
    terms, bar_types = bars(root, perpetual, symbols)
    library(root, perpetual, signal, symbols, skip)
    margin = {"name": "OKX", "accountType": "MARGIN", "omsType": "NETTING", "balances": ["100000 USDT"], "baseCurrency": "USDT",
              "fees": {"type": "maker_taker", "maker": 0.0002, "taker": 0.0005}, "leverage": 1}
    cash = {**margin, "accountType": "CASH"}
    cash.pop("baseCurrency")
    backtest = {"engine": "nautilus", "name": "preset", "task": "event", "dataType": "bars", "timezone": "UTC", "priceBasis": "raw", "instruments": terms,
                "venues": [margin if perpetual else cash], "strategy": {"kind": "object", "module": "strategy"}}
    invocation = {"runId": "preset-smoke", "title": "preset", "workbench": "strategy", "entry": "strategy.py", "source": str(root / "source"),
                  "output": str(root / "output"), "library": None, "materials": [{"role": "market_data", "path": str(root / "bars.parquet")}],
                  "mode": "run", "operation": "strategy.backtest", "options": {}, "sourceRefs": [], "annualization": 365, "barTypes": bar_types,
                  "params": params, "backtest": backtest, "recipeRef": None,
                  "libraryValues": {"path": str(root / "library.parquet"), "items": [{"name": "momentum", "version": 2, "versionId": "momentum-v2"}]},
                  "models": [], "index": None}
    (root / "invocation.json").write_text(json.dumps(invocation), encoding="utf-8")
    interpreter = environment("strategy.lock", "3.13.13")
    done = subprocess.run([str(interpreter), "-B", str(QUANT / "native" / "object_worker.py"), str(root / "invocation.json")],
                          cwd=root / "source", capture_output=True, text=True, timeout=600)
    result = json.loads((root / "output" / "result-index.json").read_text(encoding="utf-8"))
    return result, done.stderr


def table(root, result, title):
    item = next(entry for entry in result["artifacts"] if entry["kind"] == "table" and entry["title"] == title)
    return pd.read_parquet(root / "output" / item["name"])


def held(root, result):
    """The symbols with a fill, and how many fills each had."""
    fills = table(root, result, "Fills")
    return fills.groupby("instrument_id").size().to_dict() if len(fills) else {}


def test_ranked_holds_the_top_names_and_ranks_a_period_with_a_missing_value_among_the_rest(tmp_path):
    result, stderr = run(tmp_path, "ranked", {"signal": "momentum", "top_n": 2, "rebalance_every": 1}, skip=(3, "BBB"))
    assert result["status"] == "completed", (result.get("error"), stderr[-1500:])
    assert set(held(tmp_path, result)) == {"CCCUSDT.OKX", "DDDUSDT.OKX"}
    rebalances = table(tmp_path, result, "Signal rebalances")
    skipped = rebalances[rebalances["state"] == "skipped"]
    assert len(skipped) == 0  # BBB has no value in one period: the top 2 are ranked among the three that have one
    assert (rebalances["state"] == "rebalanced").sum() == HOURS // 24 - 1
    ranking = table(tmp_path, result, "Signal ranking")
    assert set(ranking[ranking["rank"] <= 2]["instrument"]) == {"CCCUSDT.OKX", "DDDUSDT.OKX"}
    assert abs(ranking[ranking["ts_available"] == ranking["ts_available"].min()]["weight"].sum() - 0.95) < 1e-9


def test_ranked_shorts_the_bottom_names_on_perpetuals_and_refuses_to_on_spot(tmp_path):
    result, stderr = run(tmp_path, "ranked", {"signal": "momentum", "top_n": 1, "short_n": 1}, perpetual=True)
    assert result["status"] == "completed", (result.get("error"), stderr[-1500:])
    fills = table(tmp_path, result, "Fills")
    # Rebalancing to constant weights trades a little both ways as prices drift; what opened each position says which leg it is.
    opening = fills.groupby("instrument_id")["order_side"].first().map(str).to_dict()
    assert opening == {"DDDUSDT-PERP.OKX": "BUY", "AAAUSDT-PERP.OKX": "SELL"}
    spot = tmp_path / "spot"
    spot.mkdir()
    refused, _ = run(spot, "ranked", {"signal": "momentum", "top_n": 1, "short_n": 1})
    assert refused["status"] == "failed" and "cannot be shorted" in refused["error"]


def test_rebalance_trades_to_the_published_weights_and_waits_inside_the_tolerance(tmp_path):
    def weights(day, number):
        # Zero is an explicit weight; a missing member skips the complete batch.
        return [0.5, 0.3, 0.2, 0.0][number] if day % 2 else [0.4, 0.4, 0.2, 0.0][number]

    result, stderr = run(tmp_path, "rebalance", {"signal": "momentum", "tolerance": 0.0}, signal=weights, skip=(3, 'BBB'))
    assert result["status"] == "completed", (result.get("error"), stderr[-1500:])
    assert set(held(tmp_path, result)) == {"AAAUSDT.OKX", "BBBUSDT.OKX", "CCCUSDT.OKX"}
    targets = table(tmp_path, result, "Weight targets")
    first = targets[targets["ts_available"] == targets["ts_available"].min()].set_index("instrument")
    assert first["target_weight"].round(6).to_dict() == {"AAAUSDT.OKX": 0.5, "BBBUSDT.OKX": 0.3, "CCCUSDT.OKX": 0.2, "DDDUSDT.OKX": 0.0}
    skipped = table(tmp_path, result, "Signal rebalances")
    assert skipped.loc[skipped['state'] == 'skipped', 'reason'].str.contains('No weight for BBBUSDT.OKX', regex=False).any()
    (tmp_path / "loose").mkdir()
    loose, stderr = run(tmp_path / "loose", "rebalance", {"signal": "momentum", "tolerance": 0.3}, signal=weights)
    assert loose["status"] == "completed", (loose.get("error"), stderr[-1500:])
    rebalances = table(tmp_path / "loose", loose, "Signal rebalances")
    assert (rebalances["state"] == "skipped").any() and "within the tolerance" in " ".join(rebalances["reason"].dropna())


def test_signal_trader_buys_above_the_level_and_sells_below_it(tmp_path):
    result, stderr = run(tmp_path, "signal", {"signal": "momentum", "buy_above": 0.5, "sell_below": -0.5}, signal=lambda day, number: 1.0 if day in (2, 3) else -1.0 if day in (6, 7) else 0.0, symbols=1)
    assert result["status"] == "completed", (result.get("error"), stderr[-1500:])
    decisions = table(tmp_path, result, "Signal decisions")
    actions = decisions.set_index(decisions["ts_available"].rank().astype(int))["action"].to_dict()
    assert [actions[day] for day in (1, 2, 3)] == ["none", "buy", "none"] and actions[6] == "sell"
    fills = table(tmp_path, result, "Fills")
    # A bar's volume caps what one order fills, so an order can take more than one fill.
    assert [side for side, _ in itertools.groupby(map(str, fills["order_side"]))] == ["BUY", "SELL"]


def test_ranked_cash_rotation_fills_sells_before_buys_on_same_next_bar(tmp_path):
    """Q-P0-15 / UD-Q3: Rotating 95% equity on a CASH account (even selling DDD to buy alphabetically-first AAA)
    must not trigger RiskEngine balance denial and must fill sells and buys on the same D+1 bar."""
    def alternating(day, number):
        # Odd days rank DDD highest; even days rank AAA highest -> full 95% rotation every day.
        return (3 - number) if day % 2 == 0 else number

    result, stderr = run(
        tmp_path,
        "ranked",
        {"signal": "momentum", "top_n": 1, "invest_fraction": 0.95, "rebalance_every": 1},
        perpetual=False,
        signal=alternating,
    )
    assert result["status"] == "completed", (result.get("error"), stderr[-1500:])
    orders = table(tmp_path, result, "Orders")
    denied_or_rejected = orders[orders["status"].isin(["DENIED", "REJECTED"])]
    assert len(denied_or_rejected) == 0, denied_or_rejected.to_dict("records")
    fills = table(tmp_path, result, "Fills")
    counts = fills.groupby("instrument_id").size().to_dict()
    assert counts.get("AAAUSDT.OKX", 0) >= 4 and counts.get("DDDUSDT.OKX", 0) >= 4
    # On each rotation, every buy fills within 1 ns of its paired sell (same D+1 bar, not D+2).
    orders_extra = pd.read_parquet(tmp_path / "output" / "strategy" / "orders.parquet")
    rebal_orders = orders_extra[orders_extra["status"] == "Filled"]
    for _, grp in rebal_orders.groupby("time"):
        sides = set(grp["side"])
        if sides == {"Buy", "Sell"}:
            assert int(grp["filledAt"].max()) - int(grp["filledAt"].min()) == 0


def test_ranked_cn_t1_rotation_unlocks_next_session_and_blocks_same_day_resale(tmp_path):
    """Q-P0-15 / UD-Q3: CN A-share CASH account (sellAfterTradingDays=1, 100-share lots, 95% invested,
    rebalance_every=1) rotates cleanly across consecutive daily sessions without false T+1 rejection or cash denial,
    while an illegal same-day T+0 sell after a D+1 continuation buy is still strictly blocked."""
    from tests.fixtures.strategy.engine import sessions_file

    base_ms = 1_704_153_600_000  # 2024-01-02 00:00 UTC
    day_ms = 86_400_000
    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09"]

    def make_cn_stock(symbol):
        sessions = []
        for idx, text in enumerate(days):
            open_at = base_ms + idx * day_ms
            close_at = open_at + 3_600_000
            sessions.append({
                "sessionDate": text,
                "openAt": open_at,
                "closeAt": close_at,
                "rawOHLC": ["10", "10.2", "9.8", "10"],
                "adjustedOHLC": ["10", "10.2", "9.8", "10"],
                "rawVolume": "100000",
                "adjustedVolume": "100000",
                "rawLower": "9.00",
                "rawUpper": "11.00",
                "lower": "9.00",
                "upper": "11.00",
                "rawPriceIncrement": "0.01",
                "priceIncrement": "0.01",
                "priceMap": {"scale": "1", "offset": "0", "maxError": "0"},
            })
        comm = {"rate": "0.0003", "perShare": "0", "minimum": "5", "maximumRate": None}
        return {
            "id": f"{symbol}.SIM_CNY",
            "type": "equity",
            "symbol": symbol,
            "currency": "CNY",
            "pricePrecision": 2,
            "sizePrecision": 0,
            "priceIncrement": "0.01",
            "sizeIncrement": "1",
            "stockCommission": comm,
            "stock": {
                "orderSize": {"minimum": 100, "increment": 100, "oddLotSellAll": True},
                "settlement": {"sellAfterTradingDays": 1},
                "commission": comm,
                "sessions": sessions,
                "taxes": [{"effectiveFrom": "2023-08-28", "effectiveUntil": None, "buyRate": "0", "sellRate": "0.0005"}],
                "corporateActions": [],
                "materialVersion": "cn-t1-test",
                "limitations": [],
            },
        }

    def run_cn(sub, code, *, with_lib=True):
        (sub / "source").mkdir()
        (sub / "output").mkdir()
        (sub / "source" / "strategy.py").write_text(code, encoding="utf-8")
        instruments = [make_cn_stock("000001"), make_cn_stock("600000")]
        bar_rows, bar_types = [], []
        for item in instruments:
            bt = item["id"] + "-1-DAY-LAST-EXTERNAL"
            bar_types.append(bt)
            for s in item["stock"]["sessions"]:
                bar_rows.append({
                    "instrument": item["id"],
                    "barType": bt,
                    "open": s["adjustedOHLC"][0],
                    "high": s["adjustedOHLC"][1],
                    "low": s["adjustedOHLC"][2],
                    "close": s["adjustedOHLC"][3],
                    "volume": s["adjustedVolume"],
                    "ts_event": s["closeAt"] * 1_000_000,
                    "ts_init": s["closeAt"] * 1_000_000,
                })
        pd.DataFrame(bar_rows).to_parquet(sub / "bars.parquet", index=False)
        lib_path = None
        lib_items = []
        if with_lib:
            lib_rows = []
            # Day 0: buy 600000; Day 1: rotate 600000 -> 000001; Day 2: rotate 000001 -> 600000; Day 3: rotate 600000 -> 000001.
            for idx in range(len(days) - 1):
                ts = instruments[0]["stock"]["sessions"][idx]["closeAt"] * 1_000_000
                scores = (1.0, 2.0) if idx % 2 == 0 else (2.0, 1.0)
                for item, val in zip(instruments, scores, strict=True):
                    lib_rows.append({
                        "name": "momentum",
                        "instrument": item["id"],
                        "field": "score",
                        "value": val,
                        "version": 1,
                        "ts_event": ts,
                        "ts_init": ts,
                    })
            lib_path = str(sub / "library.parquet")
            pd.DataFrame(lib_rows).to_parquet(lib_path, index=False)
            lib_items = [{"name": "momentum", "version": 1, "versionId": "mom-v1"}]
        backtest = {
            "engine": "nautilus",
            "name": "cn-t1",
            "task": "event",
            "dataType": "bars",
            "timezone": "UTC",
            "priceBasis": "split_dividend",
            "instruments": instruments,
            "venues": [{"name": "SIM_CNY", "accountType": "CASH", "omsType": "NETTING", "balances": ["100000 CNY"], "fees": {"type": "instrument_conditions"}, "leverage": 1}],
            "strategy": {"kind": "object", "module": "strategy"},
        }
        invocation = {
            "runId": "cn-t1-smoke",
            "title": "CN T+1",
            "workbench": "strategy",
            "entry": "strategy.py",
            "source": str(sub / "source"),
            "output": str(sub / "output"),
            "library": None,
            "materials": [{"role": "market_data", "path": str(sub / "bars.parquet")}],
            "mode": "run",
            "operation": "strategy.backtest",
            "options": {},
            "sourceRefs": [],
            "annualization": 252,
            "barTypes": bar_types,
            "params": {"signal": "momentum", "top_n": 1, "invest_fraction": 0.95, "rebalance_every": 1} if with_lib else {},
            "backtest": backtest,
            "recipeRef": None,
            "libraryValues": {"path": lib_path, "items": lib_items},
            "models": [],
            "index": None,
            "stockSessions": sessions_file(sub, instruments),
        }
        (sub / "invocation.json").write_text(json.dumps(invocation), encoding="utf-8")
        interpreter = environment("strategy.lock", "3.13.13")
        done = subprocess.run([str(interpreter), "-B", str(QUANT / "native" / "object_worker.py"), str(sub / "invocation.json")],
                              cwd=sub / "source", capture_output=True, text=True, timeout=600)
        return json.loads((sub / "output" / "result-index.json").read_text(encoding="utf-8")), done.stderr

    # Part 1: RankedPortfolio daily rotation on CN A-share CASH account succeeds with zero rejections/denials.
    rot_dir = tmp_path / "rot"
    rot_dir.mkdir()
    res, stderr = run_cn(rot_dir, PRESETS["ranked"]["source"], with_lib=True)
    assert res["status"] == "completed", (res.get("error"), stderr[-1500:])
    orders = table(rot_dir, res, "Orders")
    bad = orders[orders["status"].isin(["DENIED", "REJECTED"])]
    assert len(bad) == 0, bad.to_dict("records")
    fills = table(rot_dir, res, "Fills")
    # Both 000001 and 600000 must have bought AND sold across consecutive-day T+1 rotations.
    for iid in ("000001.SIM_CNY", "600000.SIM_CNY"):
        sides = set(fills.loc[fills["instrument_id"] == iid, "order_side"].map(str))
        assert sides == {"BUY", "SELL"}, (iid, sides)

    # Part 2: Verify T+0 same-day resale after a D+1 continuation buy is STILL strictly blocked by TradingConditions.
    t0_code = '''
import talyx_quant as q
from nautilus_trader.model import OrderSide, Quantity

class T0Probe(q.Strategy):
    def __init__(self):
        super().__init__()
        self.day = 0
        self.seen = set()
        self.t0_events = []

    def on_start(self):
        for bt in self.bar_types:
            self.subscribe_bars(bt)

    def on_bar(self, bar):
        self.seen.add(str(bar.bar_type.instrument_id))
        if len(self.seen) < 2:
            return
        self.seen.clear()
        self.day += 1
        a, b = self.instrument_ids[0], self.instrument_ids[1]
        if self.day == 1:
            self.rebalance_to({b: 0.95})
        elif self.day == 3:
            # b's Day 1 buy is settled and unlocked; rotate b -> a (a's buy fills on day 4 via staged continuation).
            assert self.position_size(b) > 0, "b must be held before Day 3 rotation"
            self.rebalance_to({b: 0.0, a: 0.95})
        elif self.day == 4:
            # Now day 4 (D+1): a was just bought on day 4; attempt an illegal same-day T+0 sell of a.
            held_a = self.position_size(a)
            assert held_a > 0, "D+1 continuation buy of a must already be filled before day 4 on_bar"
            # Submit a limit sell at 10.00 (same session) to test TradingConditions T+1 freeze directly.
            from nautilus_trader.model import Price
            self.submit_order(self.order_factory.limit(a, OrderSide.SELL, Quantity.from_str("100"), Price.from_str("10.00")))
'''
    t0_dir = tmp_path / "t0"
    t0_dir.mkdir()
    t0_res, t0_stderr = run_cn(t0_dir, t0_code, with_lib=False)
    assert t0_res["status"] == "completed", (t0_res.get("error"), t0_stderr[-1500:])
    t0_orders = pd.read_parquet(t0_dir / "output" / "strategy" / "orders.parquet")
    t0_sells_a = t0_orders[(t0_orders["instrument"] == "000001.SIM_CNY") & (t0_orders["side"] == "Sell")]
    assert len(t0_sells_a) == 1
    # Must NOT fill on day 4 (2024-01-05): either rejected/unfilled on day 4 or only fillable from day 5 (2024-01-08) onward.
    day4_close_ms = (base_ms + 3 * day_ms) + 3_600_000
    filled_at = t0_sells_a["filledAt"].iloc[0]
    assert pd.isna(filled_at) or int(filled_at) > day4_close_ms, t0_sells_a.to_dict("records")
