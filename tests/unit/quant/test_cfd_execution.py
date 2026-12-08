"""CFD execution engine tests: MQL5 swap/margin/FX/lot rounding, quote freezing, hedging liquidation, and Nautilus E2E."""
from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import os
import pickle
import subprocess
import sys
import types
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

ROOT = Path(__file__).resolve().parents[3]
QUANT = ROOT / "modules" / "quant"
if str(QUANT) not in sys.path:
    sys.path.insert(0, str(QUANT))

from modules.quant import talyx_quant as qmod
from modules.quant.backend import object_data, strategy_settings
from modules.quant.backend.object_data import (
    freeze_cfd_fx_rates,
    instrument_terms,
    resolve_cfd_fx_pairs,
)
from modules.quant.backend.project_paths import MODULE, REPO_ROOT, with_repo_pythonpath
from modules.quant.backend.research_process import environment
from modules.quant.native import cfd_execution as ce
from modules.quant.native import strategy_research as SR
from modules.quant.native.cfd_execution import (
    CALC_CFD,
    CALC_CFDINDEX,
    CALC_CFDLEVERAGE,
    CALC_EXCH_STOCKS,
    CALC_FOREX,
    CALC_FOREX_NO_LEVERAGE,
    CALC_FUTURES,
    CALC_SERV_COLLATERAL,
    SWAP_CURRENCY_DEPOSIT,
    SWAP_CURRENCY_MARGIN,
    SWAP_CURRENCY_SYMBOL,
    SWAP_DISABLED,
    SWAP_INTEREST_CURRENT,
    SWAP_INTEREST_OPEN,
    SWAP_POINTS,
    SWAP_REOPEN_BID,
    SWAP_REOPEN_CURRENT,
    calc_margin,
    calc_margin_per_lot,
    calc_swap,
    calc_swap_per_night,
    effective_nautilus_margin_init,
    fast_dec128_16,
    freeze_quote_file,
    fx_convert,
    index_quote_files,
    iter_indexed_quote_batches,
    iter_quote_parquet_batches,
    overlapping_quote_rows,
    round_lots,
    synthesize_m1_quotes,
    unit_size_precision,
)
from modules.quant.strategy_base import build_strategy_class
from vocabulary.instruments import MarketInstrument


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


@pytest.mark.slow
def test_cfd_execution_imports_in_isolated_subprocess_with_and_without_pythonpath(tmp_path):
    """Subprocesses launched from Quant must import `native.cfd_execution` and `vocabulary`."""
    worker_env = environment()
    assert str(REPO_ROOT) in worker_env["PYTHONPATH"].split(os.pathsep)

    code = (
        "import sys; "
        f"sys.path.insert(0, {str(MODULE)!r}); "
        "from native.cfd_execution import synthesize_m1_quotes, calc_margin, round_lots; "
        "from vocabulary.trading_day import trading_day; "
        "import numpy as np; "
        "ts = np.array([1_700_000_000_000_000_000], dtype=np.int64); "
        "o = np.array([2000.0]); h = np.array([2005.0]); l = np.array([1998.0]); c = np.array([2002.0]); s = np.array([20.0]); "
        "ticks = synthesize_m1_quotes(ts, o, h, l, c, s, point=0.01); "
        "assert len(ticks[0]) == 4; "
        "print('OK')"
    )
    clean_env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TEMP", "TMP", "PATH", "COMSPEC", "PATHEXT") if k in os.environ}
    env_with_repo = with_repo_pythonpath(clean_env)
    proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(tmp_path), env=env_with_repo, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stderr: {proc.stderr}"
    assert "OK" in proc.stdout

    proc_no_pypath = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(tmp_path), env=clean_env, capture_output=True, text=True, timeout=30)
    assert proc_no_pypath.returncode == 0, f"stderr: {proc_no_pypath.stderr}"
    assert "OK" in proc_no_pypath.stdout


def test_cfd_execution_mode_three_tiers_and_hedge_oms():
    assert strategy_settings.EXECUTION_MODES == ("ticks", "m1", "bars")
    for mode in ("ticks", "m1", "bars"):
        checked = strategy_settings.check({"executionMode": mode})
        assert checked["executionMode"] == mode
        eff = strategy_settings.effective("cfd", checked, {})
        venue = strategy_settings.native_venue({"name": "MT5"}, eff, "cfd")
        assert venue["barExecution"] is (mode == "bars")

    with pytest.raises(ContractError):
        strategy_settings.check({"executionMode": "invalid"})

    terms_by_venue = {"MT5": [({"type": "cfd", "id": "EURUSD.MT5", "currency": "USD", "cfd": {"contractSize": 100_000.0}}, {}, "EURUSD")]}
    venue_hedge = object_data.venue_for(terms_by_venue, {"positionMode": "hedge", "currency": "USD"}, execution_mode="bars")[0]
    assert venue_hedge["omsType"] == "HEDGING"
    assert venue_hedge["barExecution"] is True

    venue_net = object_data.venue_for(terms_by_venue, {"positionMode": "net", "currency": "USD"}, execution_mode="ticks")[0]
    assert venue_net["omsType"] == "NETTING"
    assert venue_net["barExecution"] is False


def test_cfd_missing_quotes_or_m1_raises_no_data_instead_of_silent_fallback(tmp_path):
    class FakeCtx:
        async def call(self, action, payload):
            if action in ("market.export", "market.fetch"):
                return {"taskId": f"task-{action}"}
            if action == "platform.tasks.get":
                return {"state": "completed", "result": {"failures": [], "gaps": [], "files": [], "manifest": {"selections": []}}}
            if action == "market.read_series":
                return {
                    "columns": {"time": [], "open": [], "high": [], "low": [], "close": [], "volume": [], "spread": []},
                    "fill": {"problem": None}, "revision": "rev-m1-0", "source": {"sourceId": "mt5"}, "gaps": [], "nextCursor": None,
                }
            raise AssertionError(f"Unexpected action {action}")

        def let_go(self, *_a, **_kw):
            return None

    since_ms = int(dt.datetime(2024, 1, 1, tzinfo=dt.UTC).timestamp() * 1000)
    until_ms = int(dt.datetime(2024, 1, 31, tzinfo=dt.UTC).timestamp() * 1000)
    inst = MarketInstrument(
        venueId="mt5:demo", symbol="EURUSD", displaySymbol="EURUSD",
        base="EUR", quote="USD", assetClass="fx", marketType="cfd",
    ).to_dict()
    source = {"instrument": inst, "nativeInstrument": "EURUSD.MT5"}
    with pytest.raises(ContractError) as exc_q:
        asyncio.run(object_data.freeze_quote_files(FakeCtx(), [source], since_ms, until_ms, tmp_path / "quotes"))
    assert exc_q.value.code == "no_data"
    assert "EURUSD" in exc_q.value.message
    assert "2024-01-01" in exc_q.value.message

    with pytest.raises(ContractError) as exc_m1:
        asyncio.run(object_data.freeze_m1_bars(FakeCtx(), [source], since_ms, until_ms, tmp_path / "m1", "run-1"))
    assert exc_m1.value.code == "no_data"
    assert "EURUSD" in exc_m1.value.message


def test_prepare_reusing_checks_cfd_revisions_and_settings(tmp_path, monkeypatch):
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "bars.parquet").write_bytes(b"bars")
    (kept / "prices.parquet").write_bytes(b"prices")
    (kept / "m1-bars.parquet").write_bytes(b"m1")
    (kept / "cfd-fx-rates.parquet").write_bytes(b"fx")
    qdir = kept / "quotes" / "EURUSD.MT5"
    qdir.mkdir(parents=True)
    qfile = qdir / "2024-01.parquet"
    qfile.write_bytes(b"quotes")

    frozen = {
        "until": 1_706_745_600_000,
        "executionMode": "ticks",
        "currency": "USD",
        "research": [],
        "selections": [
            {"series": {"seriesId": "bars:1h:raw"}},
            {"series": {"seriesId": "quotes"}},
            {"series": {"seriesId": "m1-bars"}},
            {"series": {"seriesId": "cfd-fx-rates"}},
        ],
        "revisions": {
            "bars:1h:raw": "rev-bars-1",
            "quotes": "rev-quotes-1",
            "m1-bars": "rev-m1-1",
            "cfd-fx-rates": "rev-fx-1",
        },
    }
    prepared = {
        "frozen": frozen,
        "stockSessions": None,
        "quoteFiles": {"EURUSD.MT5": [str(qfile)]},
        "m1BarsPath": str(kept / "m1-bars.parquet"),
        "fxRates": {"path": str(kept / "cfd-fx-rates.parquet")},
    }
    (kept / "prepared-v7.pickle").write_bytes(pickle.dumps(prepared))

    revs_state = dict(frozen["revisions"])
    prepare_calls = []

    async def fake_revisions(_ctx, selections, _until):
        return {sel["series"]["seriesId"]: {"revision": revs_state[sel["series"]["seriesId"]]} for sel in selections}

    async def fake_unchanged(_ctx, _research):
        return True

    async def fake_prepare(_ctx, settings, _rid, directory, *, report=None):
        prepare_calls.append(settings)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "bars.parquet").write_bytes(b"bars")
        (directory / "prices.parquet").write_bytes(b"prices")
        return {**prepared, "reused": False}

    monkeypatch.setattr(object_data.M, "revisions", fake_revisions)
    monkeypatch.setattr(object_data.research_inputs, "unchanged", fake_unchanged)
    monkeypatch.setattr(object_data, "prepare", fake_prepare)

    base_settings = {"run": {"executionMode": "ticks", "currency": "USD"}}
    out1 = asyncio.run(object_data._prepare_reusing(object(), base_settings, "r1", tmp_path / "run1", kept))
    assert out1["reused"] is True and len(prepare_calls) == 0

    out2 = asyncio.run(object_data._prepare_reusing(object(), {"run": {"executionMode": "bars", "currency": "USD"}}, "r2", tmp_path / "run2", kept))
    assert out2["reused"] is False and len(prepare_calls) == 1
    out3 = asyncio.run(object_data._prepare_reusing(object(), {"run": {"executionMode": "ticks", "currency": "JPY"}}, "r3", tmp_path / "run3", kept))
    assert out3["reused"] is False and len(prepare_calls) == 2

    revs_state["quotes"] = "rev-quotes-2"
    out4 = asyncio.run(object_data._prepare_reusing(object(), base_settings, "r4", tmp_path / "run4", kept))
    assert out4["reused"] is False and len(prepare_calls) == 3

    revs_state["quotes"] = "rev-quotes-1"
    revs_state["m1-bars"] = "rev-m1-2"
    out5 = asyncio.run(object_data._prepare_reusing(object(), base_settings, "r5", tmp_path / "run5", kept))
    assert out5["reused"] is False and len(prepare_calls) == 4


def test_cfd_execute_stream_strict_exec_mode_dispatch(monkeypatch):
    cfd_config = {
        "instruments": [{"id": "EURUSD.MT5", "type": "cfd", "pricePrecision": 5, "sizePrecision": 0, "priceIncrement": "0.00001"}],
        "venues": [{"name": "MT5", "barExecution": False}],
    }
    empty_frame = pd.DataFrame(columns=["instrument", "barType", "ts_event", "ts_init", "open", "high", "low", "close", "volume"])
    called: list[tuple[str, object]] = []
    monkeypatch.setattr(SR, "_StreamFeeder", lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(SR, "_run_bars_streaming", lambda *_a, **kw: called.append(("bars", kw.get("synthesize_cfd_ask"))))
    monkeypatch.setattr(SR, "_run_cfd_quotes_single", lambda *_a, **_kw: called.append(("quotes", None)))

    inv_ticks = {"runSettings": {"executionMode": "ticks"}, "quoteFiles": {}}
    with pytest.raises(ValueError, match="quoteFiles"):
        SR._execute_stream(SimpleNamespace(), cfd_config, inv_ticks, empty_frame, None, None, lambda *_: None, SimpleNamespace(stopped=False), SimpleNamespace(failure=None))
    assert called == []

    inv_m1 = {"runSettings": {"executionMode": "m1"}, "quoteFiles": {"EURUSD.MT5": ["stale.parquet"]}}
    with pytest.raises(ValueError, match="1-minute"):
        SR._execute_stream(SimpleNamespace(), cfd_config, inv_m1, empty_frame, None, None, lambda *_: None, SimpleNamespace(stopped=False), SimpleNamespace(failure=None))
    assert called == []

    inv_bars = {"runSettings": {"executionMode": "bars"}, "quoteFiles": {"EURUSD.MT5": ["stale.parquet"]}}
    assert SR._execute_stream(SimpleNamespace(), cfd_config, inv_bars, empty_frame, None, None, lambda *_: None, SimpleNamespace(stopped=False), SimpleNamespace(failure=None)) is True
    assert called == [("bars", True)]


def test_resolve_cfd_fx_pairs_includes_tick_value_currency_and_usd_triangular_legs():
    catalog = {
        "EURUSD": {"instrumentId": "mt5:demo:EURUSD", "venueId": "mt5:demo", "symbol": "EURUSD", "displaySymbol": "EURUSD", "base": "EUR", "quote": "USD"},
        "USDJPY": {"instrumentId": "mt5:demo:USDJPY", "venueId": "mt5:demo", "symbol": "USDJPY", "displaySymbol": "USDJPY", "base": "USD", "quote": "JPY"},
        "USDCHF": {"instrumentId": "mt5:demo:USDCHF", "venueId": "mt5:demo", "symbol": "USDCHF", "displaySymbol": "USDCHF", "base": "USD", "quote": "CHF"},
    }

    class FakeCtx:
        async def call(self, action, payload):
            assert action == "market.instruments.search"
            q = payload["query"].split(":")[-1]
            hits = [item for sym, item in catalog.items() if sym == q]
            return {"results": [{"instrument": item} for item in hits]}

    idx_inst = {"instrumentId": "mt5:demo:SMI", "venueId": "mt5:demo", "symbol": "SMI", "displaySymbol": "SMI", "marketType": "cfd", "assetClass": "index", "quote": "USD", "currency": "USD"}
    src_chf = [{"instrument": idx_inst, "nativeInstrument": "SMI.MT5", "cfd": {"currencyProfit": "USD", "currencyMargin": "USD", "tickValueCurrency": "CHF"}}]
    res_chf = asyncio.run(resolve_cfd_fx_pairs(FakeCtx(), src_chf, "USD"))
    assert ("mt5:demo", "CHF") in res_chf
    assert res_chf[("mt5:demo", "CHF")]["symbol"] == "USDCHF"

    dax_inst = {"instrumentId": "mt5:demo:DE40", "venueId": "mt5:demo", "symbol": "DE40", "displaySymbol": "DE40", "marketType": "cfd", "assetClass": "index", "quote": "EUR", "currency": "EUR"}
    src_eur = [{"instrument": dax_inst, "nativeInstrument": "DE40.MT5", "cfd": {"currencyProfit": "EUR", "currencyMargin": "EUR"}}]
    res_tri = asyncio.run(resolve_cfd_fx_pairs(FakeCtx(), src_eur, "JPY"))
    symbols = {info["symbol"] for info in res_tri.values()}
    assert symbols == {"EURUSD", "USDJPY"}


def test_cfd_liquidation_hedging_same_instrument_tracks_per_position_and_deducts_only_on_submit(monkeypatch):
    if "nautilus_trader" not in sys.modules:
        try:
            import nautilus_trader  # noqa: F401
        except ModuleNotFoundError:
            nt_pkg = types.ModuleType("nautilus_trader")
            nt_model = types.ModuleType("nautilus_trader.model")
            nt_model.StrategyId = lambda s: s
            nt_model.OrderSide = SimpleNamespace(BUY="BUY", SELL="SELL")
            nt_trading = types.ModuleType("nautilus_trader.trading")

            class _BaseStrategy:
                def __init__(self, _cfg=None):
                    pass

                @property
                def order_factory(self):
                    return self._fake_order_factory

            nt_trading.Strategy = _BaseStrategy
            nt_trading.StrategyConfig = lambda **kw: SimpleNamespace(**kw)
            monkeypatch.setitem(sys.modules, "nautilus_trader", nt_pkg)
            monkeypatch.setitem(sys.modules, "nautilus_trader.model", nt_model)
            monkeypatch.setitem(sys.modules, "nautilus_trader.trading", nt_trading)

    TalyxStrategy = build_strategy_class(qmod)
    strat = object.__new__(TalyxStrategy)
    strat.instrument_ids = ["EURUSD.MT5"]
    strat._cfd_ids = (None, [])
    strat._liquidation_orders = {}
    strat._inflight_cfd_liq = {}
    strat._ledger = None
    strat.strategy_id = "TALYX-001"
    strat.clock = SimpleNamespace(timestamp_ns=lambda: 1_000_000)

    class Cfd:
        def __init__(self):
            self.id = SimpleNamespace(venue="MT5")
            self.quote_currency = "USD"
            self.raw_symbol = "EURUSD"
            self.info = {"cfd": {"calcMode": 0, "contractSize": 100_000.0, "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR"}}

        def make_qty(self, val):
            return val

    inst = Cfd()
    pos1 = SimpleNamespace(id="EURUSD.MT5-H1", signed_qty="100000", avg_px_open=1.10)
    pos2 = SimpleNamespace(id="EURUSD.MT5-H2", signed_qty="100000", avg_px_open=1.099)
    existing_liq_order = SimpleNamespace(
        client_order_id="O-LIQ-1",
        instrument_id="EURUSD.MT5",
        position_id=None,
        tags=["exit:liquidation"],
        is_closed=False,
    )
    strat._inflight_cfd_liq["EURUSD.MT5-H1"] = "O-LIQ-1"

    order_store = {"O-LIQ-1": existing_liq_order}
    account = SimpleNamespace(
        base_currency="USD",
        balance_total=lambda _c: SimpleNamespace(as_decimal=lambda: "1000.0"),
        is_margin_account=lambda: True,
        total_maintenance_margin=lambda _c: SimpleNamespace(as_double=lambda: 2000.0),
    )

    class FakeCache:
        def instrument(self, _iid):
            return inst

        def positions_open(self, instrument_id=None):
            return [pos1, pos2]

        def account_for_venue(self, _venue):
            return account

        def orders_inflight(self, **_kw):
            return list(order_store.values())

        def orders_open(self, **_kw):
            return []

        def order(self, cid):
            return order_store.get(cid)

        def quote(self, _iid):
            return None

    submitted: list[tuple[object, object]] = []
    next_id = [2]

    def fake_market(iid, side, qty, **_kw):
        cid = f"O-LIQ-{next_id[0]}"
        next_id[0] += 1
        order = SimpleNamespace(client_order_id=cid, instrument_id=iid, side=side, qty=qty, position_id=None, tags=["exit:liquidation"], is_closed=False)
        order_store[cid] = order
        return order

    strat.cache = FakeCache()
    strat._fake_order_factory = SimpleNamespace(market=fake_market)
    strat.last_bid = lambda _iid: 1.095
    strat.last_ask = lambda _iid: 1.0952
    strat.last_close = lambda _iid: 1.095
    strat.cancel_order = lambda _cid: None
    strat.warming_up = lambda: False
    strat.submit_order = lambda order, position_id=None: submitted.append((order.client_order_id, position_id))

    old_settings = qmod._run_settings
    qmod._run_settings = {"executionMode": "bars", "leverage": 100, "exchange": {"liquidation": True, "maintenancePct": 50}}
    try:
        strat._sync_cfd_liquidation()
        assert submitted == [("O-LIQ-2", "EURUSD.MT5-H2")]
        assert set(strat._inflight_cfd_liq.keys()) == {"EURUSD.MT5-H1", "EURUSD.MT5-H2"}

        strat.on_order_rejected(SimpleNamespace(client_order_id="O-LIQ-2"))
        assert "EURUSD.MT5-H2" not in strat._inflight_cfd_liq
        order_store["O-LIQ-1"].is_closed = True
        strat._prune_inflight_cfd_liq()
        assert strat._inflight_cfd_liq == {}
    finally:
        qmod._run_settings = old_settings


def test_mql5_all_swap_modes_and_rollover_rules():
    eurusd = {
        "contractSize": 100_000.0, "point": 0.00001,
        "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR",
        "swapMode": SWAP_POINTS, "swapLong": -0.7, "swapShort": 0.2, "swapRollover3Days": 3,
    }
    xauusd = {
        "contractSize": 100.0, "point": 0.01,
        "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD",
        "swapMode": SWAP_POINTS, "swapLong": -12.6, "swapShort": 3.5, "swapRollover3Days": 3,
    }

    assert abs(calc_swap_per_night(eurusd, 1.0, current_price=1.1000) - (-0.70)) < 1e-9
    assert abs(calc_swap_per_night(xauusd, 1.0, current_price=2400.0) - (-12.60)) < 1e-9

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 5, 1), dt.date(2024, 5, 1), current_price=1.1000)
    assert val == 0.0 and nights == 0

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 4, 30), dt.date(2024, 5, 1), current_price=1.1000)
    assert nights == 1 and abs(val - (-0.70)) < 1e-9

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 5, 1), dt.date(2024, 5, 2), current_price=1.1000)
    assert nights == 3 and abs(val - (-2.10)) < 1e-9

    val, nights = calc_swap(eurusd, 1.0, dt.date(2024, 5, 3), dt.date(2024, 5, 6), current_price=1.1000)
    assert nights == 1 and abs(val - (-0.70)) < 1e-9

    assert calc_swap_per_night({**eurusd, "swapMode": SWAP_DISABLED}, 1.0, current_price=1.10) == 0.0
    s2 = calc_swap_per_night({**eurusd, "swapMode": SWAP_CURRENCY_SYMBOL, "swapLong": -5.0}, 1.0, current_price=1.10)
    assert abs(s2 - (-5.50)) < 1e-9
    s3 = calc_swap_per_night({**eurusd, "swapMode": SWAP_CURRENCY_MARGIN, "swapLong": -4.0}, 1.0, current_price=1.10)
    assert abs(s3 - (-4.40)) < 1e-9
    s4 = calc_swap_per_night({**eurusd, "swapMode": SWAP_CURRENCY_DEPOSIT, "swapLong": -3.25}, 2.0, current_price=1.10)
    assert abs(s4 - (-6.50)) < 1e-9
    s5 = calc_swap_per_night({**eurusd, "swapMode": SWAP_INTEREST_CURRENT, "swapLong": -3.6}, 1.0, current_price=1.20, open_price=1.10)
    assert abs(s5 - (-12.0)) < 1e-9
    s6 = calc_swap_per_night({**eurusd, "swapMode": SWAP_INTEREST_OPEN, "swapLong": -3.6}, 1.0, current_price=1.20, open_price=1.10)
    assert abs(s6 - (-11.0)) < 1e-9
    s7 = calc_swap_per_night({**eurusd, "swapMode": SWAP_REOPEN_CURRENT, "swapLong": -0.7}, 1.0, current_price=1.10)
    s8 = calc_swap_per_night({**eurusd, "swapMode": SWAP_REOPEN_BID, "swapLong": -0.7}, 1.0, current_price=1.10, bid_price=1.0999)
    assert abs(s7 - (-0.70)) < 1e-9 and abs(s8 - (-0.70)) < 1e-9


def test_mql5_margin_formulas_cross_fx_and_volume_rounding():
    eurusd = {"calcMode": CALC_FOREX, "contractSize": 100_000.0, "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR"}
    m_eur = calc_margin(eurusd, 1.0, 1.10, leverage=100.0, account_currency="USD")
    assert abs(m_eur - 1100.0) < 1e-9
    assert effective_nautilus_margin_init(eurusd, 1.10, leverage=100.0, account_currency="USD") == Decimal("0.01000000")

    xauusd = {"calcMode": CALC_CFDLEVERAGE, "contractSize": 100.0, "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}
    assert abs(calc_margin(xauusd, 1.0, 2400.0, leverage=100.0, account_currency="USD") - 2400.0) < 1e-9
    assert abs(calc_margin({**xauusd, "calcMode": CALC_CFD, "marginRate": 0.05}, 1.0, 2400.0, leverage=100.0) - 12000.0) < 1e-9
    assert abs(calc_margin({**eurusd, "calcMode": CALC_FOREX_NO_LEVERAGE}, 1.0, 1.10, leverage=100.0) - 110_000.0) < 1e-9
    idx_spec = {"calcMode": CALC_CFDINDEX, "contractSize": 1.0, "tickSize": 0.25, "tickValue": 0.5, "tickValueCurrency": "USD", "currencyMargin": "USD"}
    assert abs(calc_margin(idx_spec, 2.0, 5000.0, leverage=100.0) - 20_000.0) < 1e-9

    fx = {"USDJPY": 150.0, "EURUSD": 1.10}
    us500_no_tv_ccy = {
        "calcMode": CALC_CFDINDEX, "contractSize": 1.0, "tickSize": 0.01, "tickValue": 1.50,
        "currencyProfit": "USD", "currencyMargin": "USD", "marginRate": 0.05,
    }
    m_usd = calc_margin(us500_no_tv_ccy, 2.0, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    m_jpy = calc_margin(us500_no_tv_ccy, 2.0, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    m_eur = calc_margin(us500_no_tv_ccy, 2.0, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert abs(m_usd - 500.0) < 1e-6
    assert abs(fx_convert(m_jpy, "JPY", "USD", fx) - m_usd) < 1e-6
    assert abs(fx_convert(m_eur, "EUR", "USD", fx) - m_usd) < 1e-6
    r_usd = effective_nautilus_margin_init(us500_no_tv_ccy, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    r_jpy = effective_nautilus_margin_init(us500_no_tv_ccy, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    r_eur = effective_nautilus_margin_init(us500_no_tv_ccy, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert r_usd == r_jpy == r_eur == Decimal("0.05000000")

    us500_jpy_tv = {**us500_no_tv_ccy, "tickValueCurrency": "JPY"}
    mt_usd = calc_margin(us500_jpy_tv, 2.0, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    mt_jpy = calc_margin(us500_jpy_tv, 2.0, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    mt_eur = calc_margin(us500_jpy_tv, 2.0, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert abs(mt_usd - 500.0) < 1e-6
    assert abs(fx_convert(mt_jpy, "JPY", "USD", fx) - mt_usd) < 1e-6
    assert abs(fx_convert(mt_eur, "EUR", "USD", fx) - mt_usd) < 1e-6
    rt_usd = effective_nautilus_margin_init(us500_jpy_tv, 5000.0, leverage=100.0, account_currency="USD", fx_rates=fx)
    rt_jpy = effective_nautilus_margin_init(us500_jpy_tv, 5000.0, leverage=100.0, account_currency="JPY", fx_rates=fx)
    rt_eur = effective_nautilus_margin_init(us500_jpy_tv, 5000.0, leverage=100.0, account_currency="EUR", fx_rates=fx)
    assert abs(float(rt_usd) - 0.05) < 1e-6 and rt_usd == rt_jpy == rt_eur
    assert abs(calc_margin({"calcMode": CALC_FUTURES, "marginInitial": 1500.0, "currencyMargin": "USD"}, 2.0, 100.0) - 3000.0) < 1e-9
    assert calc_margin({"calcMode": CALC_SERV_COLLATERAL, "currencyMargin": "USD"}, 1.0, 100.0) == 0.0

    assert abs(fx_convert(1000.0, "EUR", "USD", {"EURUSD": 1.10}) - 1100.0) < 1e-9
    assert abs(fx_convert(15_000.0, "JPY", "USD", {"USDJPY.m": 150.0}) - 100.0) < 1e-9
    with pytest.raises(ValueError, match="Missing cross-currency conversion pair"):
        fx_convert(1000.0, "CHF", "USD", {"EURUSD": 1.10})

    assert round_lots(0.129, 0.01, 0.01, 10.0) == 0.12
    assert round_lots(0.005, 0.01, 0.01, 10.0) == 0.0
    assert round_lots(15.0, 0.01, 0.01, 10.0) == 10.0
    assert unit_size_precision(0.01, 100_000.0) == (0, "1000")
    assert unit_size_precision(0.01, 100.0) == (0, "1")
    assert unit_size_precision(0.01, 10.0) == (1, "0.1")


def test_last_chart_cfd_rejected_and_hardlink_freeze_and_m1_synthesis(tmp_path):
    bad_inst = {
        "instrumentId": "mt5:demo:FUT_LAST", "venueId": "mt5:demo", "symbol": "FUT_LAST", "displaySymbol": "FUT_LAST",
        "marketType": "cfd", "assetClass": "index", "currency": "USD", "calendarId": "UTC",
    }
    dummy_frame = pd.DataFrame({"open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [10]})
    bad_term = {"priceIncrement": "0.01", "cfd": {"chartMode": "last", "contractSize": 1.0, "point": 0.01, "digits": 2, "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01}}
    with pytest.raises(ContractError, match="no execution terms"):
        instrument_terms(bad_inst, dummy_frame, bad_term)

    src = tmp_path / "market_quotes_2024-01.parquet"
    tbl = pa.table({
        "time": pa.array([1_704_067_200_000_000_000, 1_704_067_201_000_000_000], type=pa.int64()),
        "bid": pa.array([1.10000, 1.10010], type=pa.float64()),
        "ask": pa.array([1.10020, 1.10030], type=pa.float64()),
        "flags": pa.array([6, 6], type=pa.int32()),
    })
    pq.write_table(tbl, src)
    c1 = freeze_quote_file(src, tmp_path / "cell1" / "q.parquet")
    c2 = freeze_quote_file(src, tmp_path / "cell2" / "q.parquet")
    assert os.stat(src).st_ino == os.stat(c1).st_ino == os.stat(c2).st_ino
    batches = list(iter_quote_parquet_batches([c1]))
    assert len(batches) == 1 and len(batches[0][0]) == 2

    t_arr, b_arr, a_arr = synthesize_m1_quotes(
        np.array([1_704_067_200_000_000_000, 1_704_067_260_000_000_000], dtype=np.int64),
        np.array([1.1000, 1.1010]),
        np.array([1.1020, 1.1015]),
        np.array([1.0990, 1.0980]),
        np.array([1.1010, 1.0990]),
        np.array([15.0, 20.0]),
        point=0.00001,
    )
    assert len(t_arr) == 8
    assert list(b_arr[:4]) == [1.1000, 1.0990, 1.1020, 1.1010]
    assert list(b_arr[4:]) == [1.1010, 1.1015, 1.0980, 1.0990]
    assert abs((a_arr[0] - b_arr[0]) - 0.00015) < 1e-12
    assert abs((a_arr[4] - b_arr[4]) - 0.00020) < 1e-12

    arr = fast_dec128_16(np.array([1.10020, 2345.67]), precision=5)
    assert arr[0].as_py() == Decimal("1.1002000000000000")
    assert arr[1].as_py() == Decimal("2345.6700000000000000")
    with pytest.raises(ValueError, match="precision"):
        fast_dec128_16(np.array([1.0]), precision=-1)
    with pytest.raises(ValueError, match="precision"):
        fast_dec128_16(np.array([1.0]), precision=17)
    with pytest.raises(ValueError, match="negative"):
        fast_dec128_16(np.array([-0.5]), precision=2)
    with pytest.raises(ValueError, match="finite"):
        fast_dec128_16(np.array([np.nan]), precision=2)

    wide_src = tmp_path / "wide_quotes.parquet"
    t0 = 1_704_067_200_000_000_000
    n_wide = 10_000
    step_ns = 1_000_000_000
    pq.write_table(pa.table({
        "time": pa.array([t0 + i * step_ns for i in range(n_wide)], type=pa.int64()),
        "bid": pa.array([1.1] * n_wide, type=pa.float64()),
        "ask": pa.array([1.1002] * n_wide, type=pa.float64()),
    }), wide_src)
    indexed = index_quote_files([wide_src])
    full_est = overlapping_quote_rows(indexed, t0, t0 + (n_wide - 1) * step_ns)
    tenth_est = overlapping_quote_rows(indexed, t0, t0 + (n_wide // 10) * step_ns)
    assert full_est == n_wide
    assert 900 <= tenth_est <= 1100
    assert overlapping_quote_rows(indexed, t0 - 10 * step_ns, t0 - step_ns) == 0


def test_effective_nautilus_margin_init_guards_missing_profit_ccy_and_mismatch():
    fx = {"EURUSD": 1.10}
    price = 100.0
    cs = 10.0
    for mode, margin_rate in (
        (CALC_CFDLEVERAGE, 1.0),
        (CALC_CFD, 0.25),
        (CALC_EXCH_STOCKS, 0.50),
        (CALC_CFDINDEX, 0.10),
        (CALC_FUTURES, 1.0),
    ):
        spec_missing_profit = {
            "calcMode": mode,
            "contractSize": cs,
            "marginRate": margin_rate,
            "marginInitial": 0.0,
            "currencyMargin": "EUR",
        }
        ratio = effective_nautilus_margin_init(spec_missing_profit, price, leverage=100.0, account_currency="USD", fx_rates=fx)
        expected_margin = calc_margin_per_lot(spec_missing_profit, price, leverage=100.0, account_currency="USD", fx_rates=fx)
        nautilus_locked = float(ratio) * fx_convert(cs * price, "USD", "USD", fx)
        assert abs(nautilus_locked - expected_margin) < 1e-4, f"mode={mode}: {nautilus_locked} vs {expected_margin}"
        assert abs(float(ratio) - expected_margin / (cs * price)) < 1e-6


def test_resolve_and_freeze_cfd_fx_for_single_broker_cross_currency(tmp_path):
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

    src_usdjpy = [{"instrument": usdjpy_inst, "nativeInstrument": "USDJPY.MT5_DEMO",
                   "cfd": {"currencyBase": "USD", "currencyProfit": "JPY", "currencyMargin": "USD"}}]
    pairs_jpy = asyncio.run(resolve_cfd_fx_pairs(ctx, src_usdjpy, "USD"))
    assert ("mt5:demo", "JPY") in pairs_jpy
    assert pairs_jpy[("mt5:demo", "JPY")]["symbol"] == "USDJPY"
    assert pairs_jpy[("mt5:demo", "JPY")]["invert"] is True

    src_eurgbp = [{"instrument": eurgbp_inst, "nativeInstrument": "EURGBP.MT5_DEMO",
                   "cfd": {"currencyBase": "EUR", "currencyProfit": "GBP", "currencyMargin": "EUR"}}]
    pairs_eg = asyncio.run(resolve_cfd_fx_pairs(ctx, src_eurgbp, "USD"))
    assert pairs_eg[("mt5:demo", "GBP")]["symbol"] == "GBPUSD"
    assert pairs_eg[("mt5:demo", "EUR")]["symbol"] == "EURUSD"

    src_xau_eur = [{"instrument": xauusd_inst, "nativeInstrument": "XAUUSD.MT5_DEMO",
                    "cfd": {"currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}}]
    pairs_xau = asyncio.run(resolve_cfd_fx_pairs(ctx, src_xau_eur, "EUR"))
    assert pairs_xau[("mt5:demo", "USD")]["symbol"] == "EURUSD"
    assert pairs_xau[("mt5:demo", "USD")]["invert"] is True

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


def test_cfd_margin_calibration_no_end_of_period_lookahead():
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
    assert terms["referencePrice"] == pytest.approx(0.85)
    assert effective_nautilus_margin_init(market["cfd"], 0.85, leverage=100.0, account_currency="USD") == Decimal("0.01000000")
    xau = {"calcMode": CALC_CFDLEVERAGE, "contractSize": 100.0, "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "USD"}
    assert effective_nautilus_margin_init(xau, 2400.0, leverage=50.0, account_currency="EUR") == Decimal("0.02000000")


def test_quant_contract_documents_cfd_run_fields():
    contract = json.loads((QUANT / "public" / "contract.json").read_text(encoding="utf-8"))
    run_desc = contract["$defs"]["NewObject"]["properties"]["run"]["description"]
    assert "executionMode" in run_desc
    assert "positionMode" in run_desc
    assert "leverage" in run_desc
    assert "currency" in run_desc


def test_cfd_calc_margin_precision_xauusd_cross_currency_and_index():
    assert not hasattr(ce, "cfd_swap_module")

    xau_spec = {
        "calcMode": ce.CALC_CFDLEVERAGE, "contractSize": 100.0,
        "currencyBase": "XAU", "currencyProfit": "USD", "currencyMargin": "XAU",
    }
    assert ce.calc_margin(xau_spec, 1.0, 2500.0, leverage=100.0, account_currency="USD") == pytest.approx(2500.0)
    assert ce.calc_margin(
        xau_spec, 1.0, 2500.0, leverage=100.0, account_currency="EUR", fx_rates={"EURUSD": 1.10},
    ) == pytest.approx(2500.0 / 1.10)

    eq_cfd = {
        "calcMode": ce.CALC_CFD, "contractSize": 100.0, "marginRate": 0.20,
        "currencyBase": "AAPL", "currencyProfit": "USD", "currencyMargin": "AAPL",
    }
    assert ce.calc_margin(eq_cfd, 2.0, 150.0, leverage=100.0, account_currency="USD") == pytest.approx(6000.0)

    idx_cfd = {
        "calcMode": ce.CALC_CFDINDEX, "contractSize": 10.0, "tickSize": 0.01, "tickValue": 0.10, "marginRate": 0.05,
        "currencyBase": "US500", "currencyProfit": "USD", "currencyMargin": "USD",
    }
    assert ce.calc_margin(idx_cfd, 1.0, 5000.0, leverage=100.0, account_currency="USD") == pytest.approx(2500.0)


def test_cfd_streaming_quote_row_group_pruning_and_mt5_ny17_day_start(tmp_path):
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


def test_talyx_quant_cfd_shorting_and_cross_currency_equity(monkeypatch):
    class Cfd:
        pass

    qmod._run_settings.clear()
    assert qmod.can_short(Cfd()) is True
    qmod._run_settings["shorting"] = "off"
    assert qmod.can_short(Cfd()) is False
    qmod._run_settings.clear()

    class _Money:
        def __init__(self, v):
            self._v = float(v)

        def as_double(self):
            return self._v

        def as_decimal(self):
            return Decimal(str(self._v))

    class _Account:
        base_currency = "USD"
        account_type = "MARGIN"

        def balance_total(self, ccy):
            return _Money(10_000.0) if str(ccy) == "USD" else None

        def balance_free(self, ccy):
            return _Money(8_000.0) if str(ccy) == "USD" else None

    class _CfdInst:
        id = SimpleNamespace(venue="MT5")
        quote_currency = "JPY"
        settlement_currency = None
        raw_symbol = "USDJPY"
        margin_init = Decimal("0.01")
        info = {
            "cfd": {
                "currencyBase": "USD",
                "currencyProfit": "JPY",
                "currencyMargin": "USD",
                "contractSize": 100_000.0,
            }
        }

    _CfdInst.__name__ = "Cfd"

    nt_mod = ModuleType("nautilus_trader")
    nt_mod.__path__ = []
    nt_model = ModuleType("nautilus_trader.model")
    nt_model.StrategyId = type("StrategyId", (), {})
    nt_trading = ModuleType("nautilus_trader.trading")
    nt_trading.__path__ = []
    nt_trading.Strategy = type("Strategy", (), {})
    nt_trading.StrategyConfig = type("StrategyConfig", (), {})
    nt_strat = ModuleType("nautilus_trader.trading.strategy")
    nt_strat.Strategy = nt_trading.Strategy
    monkeypatch.setitem(sys.modules, "nautilus_trader", nt_mod)
    monkeypatch.setitem(sys.modules, "nautilus_trader.model", nt_model)
    monkeypatch.setitem(sys.modules, "nautilus_trader.trading", nt_trading)
    monkeypatch.setitem(sys.modules, "nautilus_trader.trading.strategy", nt_strat)
    qmod.__dict__.pop("Strategy", None)
    try:
        StrategyCls = qmod.Strategy
        strat = object.__new__(StrategyCls)
        inst = _CfdInst()
        pos = SimpleNamespace(signed_qty="100000", avg_px_open=149.0)
        strat.instrument_ids = ["USDJPY.MT5"]
        strat.bar_types = []
        strat._ledger = SimpleNamespace(entries=[], _cfd_fx=lambda _ts: {"USDJPY": 150.0})
        strat._balances = {}
        strat._entries_seen = 0
        strat._balance_changed = -1
        strat.clock = SimpleNamespace(timestamp_ns=lambda: 1_700_000_000_000_000_000)
        strat.cache = SimpleNamespace(
            instrument=lambda _i: inst,
            account_for_venue=lambda _v: _Account(),
            positions_open=lambda instrument_id=None: [pos],
            quote=lambda _i: SimpleNamespace(bid_price=_Money(150.0), ask_price=_Money(150.02)),
        )

        eq = strat.equity()
        assert abs(eq - (10_000.0 + 100_000.0 / 150.0)) < 1e-4
        aff = strat.affordable("USDJPY.MT5", 150.0)
        assert aff > 700_000.0
    finally:
        qmod.__dict__.pop("Strategy", None)

    assert "unit" in inspect.signature(qmod.param).parameters
    assert callable(qmod.trading_day)
    assert callable(qmod.rebalance_period_key)


@pytest.mark.slow
def test_nautilus_end_to_end_cross_currency_cfd_backtests(tmp_path):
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
run_case("usd_usdjpy", "USD", "USDJPY", "USD", "JPY", "fx", 100_000, 0.001, 3, 150.0, 151.5, [("USDJPY", t_pre, 150.0), ("USDJPY", t_end, 151.5)])
run_case("usd_eurgbp", "USD", "EURGBP", "EUR", "GBP", "fx", 100_000, 0.00001, 5, 0.86, 0.87, [("GBPUSD", t_pre, 1.25), ("GBPUSD", t_end, 1.25), ("EURUSD", t_pre, 1.075), ("EURUSD", t_end, 1.0875)])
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


@pytest.mark.slow
def test_hedge_dual_positions_and_open_at_end_swap_nautilus(tmp_path):
    """In HEDGING mode, Long & Short keep independent swap queues and open-at-end swap accrues into costs & equity."""
    script = f"""
import json, pathlib, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from native.strategy_research import run_one
from native.publish import Publisher

d = pathlib.Path({str(tmp_path)!r}) / "hedge_swap"
(d / "src").mkdir(parents=True)
(d / "out").mkdir(parents=True)
inst_id = "EURUSD.MT5_DEMO"
bt = f"{{inst_id}}-1-DAY-LAST-EXTERNAL"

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


@pytest.mark.slow
def test_cfd_m1_mode_on_1m_bars_fills_on_next_bar_open(tmp_path):
    """In executionMode='m1' on 1m bars, an on_bar() market order fills on the next 1m bar open without look-ahead."""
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
    assert res["entryPrice"] == pytest.approx(1.10510, abs=1e-6)
    assert res["entryMs"] == res["bar1CloseMs"]
    assert res["exitPrice"] == pytest.approx(1.10800, abs=1e-6)


@pytest.mark.slow
def test_cfd_stop_out_and_btc_breakout_zero_rejections_nautilus(tmp_path):
    """CFD Stop-Out liquidates an over-leveraged losing position and BTC breakout runs with 0 rejections."""
    script = f"""
import json, pathlib, sys, numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from modules.quant.native.strategy_presets import PRESETS
from native.strategy_research import run_one
from native.publish import Publisher

root = pathlib.Path({str(tmp_path)!r})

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


def test_netting_swap_dedup_reopened_position_and_rollover3days(monkeypatch):
    import types

    nt_pkg = types.ModuleType("nautilus_trader")
    nt_pkg.__path__ = []
    nt_model = types.ModuleType("nautilus_trader.model")

    class _Currency:
        def __init__(self, code):
            self.code = str(code)

        @classmethod
        def from_str(cls, code):
            return cls(code)

    class _Money:
        def __init__(self, amount, currency):
            self.amount, self.currency = Decimal(str(amount)), currency

        def as_double(self):
            return float(self.amount)

    nt_model.Currency, nt_model.Money = _Currency, _Money
    nt_backtest = types.ModuleType("nautilus_trader.backtest")
    nt_backtest.SimulationModule = type("_SimulationModule", (), {"__init__": lambda self: None})
    monkeypatch.setitem(sys.modules, "nautilus_trader", nt_pkg)
    monkeypatch.setitem(sys.modules, "nautilus_trader.model", nt_model)
    monkeypatch.setitem(sys.modules, "nautilus_trader.backtest", nt_backtest)

    from modules.quant.native.cfd_execution import SWAP_POINTS, cfd_nightly_swap_module

    def _ns(iso_str: str) -> int:
        return int(dt.datetime.fromisoformat(iso_str).replace(tzinfo=dt.UTC).timestamp() * 1_000_000_000)

    eur_spec = {
        "contractSize": 100_000.0, "point": 0.00001, "currencyBase": "EUR", "currencyProfit": "USD",
        "currencyMargin": "EUR", "swapMode": SWAP_POINTS, "swapLong": -1.0, "swapShort": 0.5, "swapRollover3Days": 3,
    }
    ledger = SimpleNamespace(entries=[])
    mod = cfd_nightly_swap_module({"EURUSD.MT5": eur_spec}, {"EURUSD.MT5": ("UTC", "00:00")}, "USD", ledger, price_lookup=lambda _n, _t: 1.10)

    pos_mon = SimpleNamespace(id="EURUSD.MT5-TALYX-001", instrument_id="EURUSD.MT5", signed_qty=100_000.0, avg_px_open=1.10, ts_opened=_ns("2024-05-06T10:00:00"))
    assert mod.process(_ns("2024-05-06T10:00:00"), SimpleNamespace(positions=[pos_mon])) is None
    assert mod.process(_ns("2024-05-06T23:59:59"), SimpleNamespace(positions=[pos_mon])) is None
    res_tue = mod.process(_ns("2024-05-07T00:00:00"), SimpleNamespace(positions=[pos_mon]))
    assert len(res_tue) == 1 and res_tue[0].as_double() == pytest.approx(-1.0) and ledger.entries[-1]["nights"] == 1
    assert mod.process(_ns("2024-05-07T06:00:00"), SimpleNamespace(positions=[pos_mon])) is None

    # NETTING close & reopen with same position.id on Wednesday (new ts_opened) -> 3x Thu rollover & prunes old key
    pos_wed = SimpleNamespace(id="EURUSD.MT5-TALYX-001", instrument_id="EURUSD.MT5", signed_qty=100_000.0, avg_px_open=1.11, ts_opened=_ns("2024-05-08T10:00:00"))
    res_thu = mod.process(_ns("2024-05-09T00:00:00"), SimpleNamespace(positions=[pos_wed]))
    assert len(res_thu) == 1 and res_thu[0].as_double() == pytest.approx(-3.0) and ledger.entries[-1]["nights"] == 3
    assert list(mod._position_days.keys()) == [("EURUSD.MT5-TALYX-001", pos_wed.ts_opened)]

    res_mon = mod.process(_ns("2024-05-13T00:00:00"), SimpleNamespace(positions=[pos_wed]))
    assert len(res_mon) == 1 and res_mon[0].as_double() == pytest.approx(-2.0)

    mod.acknowledge([SimpleNamespace(applied=False, error="insufficient")])
    assert ledger.entries[-1]["kind"] == "rejected" and ledger.entries[-1]["error"] == "insufficient"
    mod.reset()
    assert mod._position_days == {} and mod._min_next_ns is None
