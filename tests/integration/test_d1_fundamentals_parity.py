"""Cross-module D1 Fundamentals parity & integration tests (Market <-> Quant).

End-to-end integration tests exercising real registered Market sources, real DuckDB Screener,
real ``run_data_plan -> Market.estimate_fetch -> market_precheck -> market.fetch -> FreezeService``,
real ``RunController.start`` (isolated ``engine_worker.py`` subprocesses), and real multi-process
``WorkspaceWorkerPool(max_workers=2)`` sweeps without mocking valuation math or ``estimate_fetch``:

1. Real registered ``SecFilings + YahooSource`` free US end-to-end (inline HTTP ``ReplayEgress``):
   - Default ``strict`` mode: SEC fetches real 10-Q/10-K CompanyFacts (including ``dei`` cover-page
     shares dated 20-35 days after quarter end) and sidecar-commits PIT ``shares`` with zero extra SEC
     HTTP calls; Yahoo supplies 1d bars & corporate actions (and its non-PIT ``shares`` NEVER leak);
   - Exact 37-metric ``rtol <= 1e-12`` + 100% NaN-mask parity between Market Screener and Quant ``SignalPanel``;
   - SEC multi-class equity (GOOGL-style diverging ``dei`` classes) falls back to consolidated weighted
     average shares end-to-end;
   - SEC 20-F ADR (BABA-style) blanks SEC shares, blocks Yahoo non-PIT shares, keeps 29 accounting
     metrics + #37 ``dividend_yield``, and blanks #30-#36.
2. HK equity & legacy non-financials ``$size``/``$shares`` non-regression with real ``YahooSource``:
   - Non-financials ``$size``/``$shares`` and Market live screening (``asOf=None``) succeed for HK;
   - Historical ``strict`` fundamental valuation strictly rejects Yahoo non-PIT shares.
3. Real ``run_data_plan -> Market.estimate_fetch -> market_precheck -> FreezeService`` (no mock):
   - ``plan.source="yfinance"`` never bypasses the 60s financials precheck;
   - 1:1 window parity: 520d lookback + BaoStock 5-quarter warmup + ``shares`` ``includePrior=True``;
   - Uncached >60s raises clean ``fill_too_large`` (``code="financials_fill_too_large"``, never
     ``market.fetch_confirm``); ``autoFillFinancials=True`` drives real ``market.fetch(billing="free")``
     and completes freeze; cached pool passes immediately.
4. Split-day same-day boundary parity (Yahoo 00:00Z post-split shares vs NY midnight split ``exDate``):
   - Zero 10x double-multiplication on split day across Market Screener, Quant ``SignalPanel``, and
     ``FundamentalsCursor``.
5. Non-ADR cross-currency dynamic valuation parity (``fx_rep_to_trade != 1.0``, ``adr_guard=False``)
   across all 8 dynamic metrics + single-currency CN ``$pe_ttm + $size`` preserving mandatory USD FX
   + layered optional reporting FX vs mandatory trading FX.
6. Pure-financials decoupling (``$roe_ttm`` skips ``shares``/``actions``; ``$eps_yoy`` attaches
   ``actions``) and retroactive split ``eps_yoy`` recomputation when actions arrive after financials.
7. Classic 37-metric parity edge cases (restatement, exact stale decay boundaries 195/196d & 400/401d,
   CN multi-source ``baostock`` strict vs ``eastmoney`` ``statutory_lag``, dividend yield edge cases).
8. Full ``RunController.start`` end-to-end:
   - Signal ``mode="code"`` (``<run_id>/source/signal.py`` + helper module) produces finite scores;
   - Strategy ignores ``common/``, reports ``staleDecayedCount > 0``;
   - Real multi-process ``WorkspaceWorkerPool(max_workers=2)`` sweep with shared-memory fundamentals.
9. Strategy tick/walk-forward, Notebook ``q.data(..., extras=["financials"])``, and ``rawFinancials``
   validation, whitelist, and ``handle_evaluate_formulas``.
"""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import numpy as np
import orjson
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError
from talyx_sdk import ContractError

from modules.market.backend import calendars as market_calendars
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, ns_of_date
from modules.market.backend.financials_eval import evaluate_screener_fundamentals
from modules.market.backend.financials_norm import (
    CANONICAL_VERSION,
    STANDARD_FINANCIAL_METRICS,
    STANDARD_STORED_METRICS,
)
from modules.market.backend.research import doc_key
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.sec import parse_company_facts
from modules.market.backend.store import SeriesKey
from modules.quant import talyx_quant as q
from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.data_freeze import FreezeService
from modules.quant.backend.formula_screen import handle_evaluate_formulas
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.market_precheck import (
    precheck_object_run,
    run_auto_fill_financials,
)
from modules.quant.backend.object_routes import Services
from modules.quant.backend.public_inputs import FreezeResearchBars, ValidateObject
from modules.quant.backend.run_data_plan import (
    RESEARCH_LOOKBACK_DAYS,
    build_run_data_plan,
    required_market_specs,
)
from modules.quant.backend.signal_runs import _collect_signal_extras, _load_freeze_panel
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import capabilities as CAP
from modules.quant.native.fundamentals import (
    FundamentalsCursor,
    FundamentalsDataset,
    build_fundamentals_dataset,
    load_fundamentals_from_freeze,
)
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.runtime import RustClockEngine
from modules.quant.native.strategy_engine.sweep.bar_sweep import run_sweep
from modules.quant.native.strategy_engine.sweep.walk_forward import run_walk_forward
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from modules.quant.quant_api import notebook as nb_api
from modules.quant.quant_api.strategy import Strategy
from tests.fixtures.market.replay import ReplayEgress

EPOCH_ORD = date(1970, 1, 1).toordinal()
NY_TZ = "America/New_York"


def _run(coro):
    return asyncio.run(coro)


def _utc_ns(day_str: str, hour: int = 0, minute: int = 0) -> int:
    d = date.fromisoformat(day_str)
    return int(datetime(d.year, d.month, d.day, hour, minute, tzinfo=UTC).timestamp()) * NS


def _local_midnight_ns(day_str: str, cal_id: str) -> int:
    from zoneinfo import ZoneInfo

    tz_name = {
        "XNYS": "America/New_York",
        "XSHG": "Asia/Shanghai",
        "XSHE": "Asia/Shanghai",
        "XHKG": "Asia/Hong_Kong",
    }.get(cal_id, "UTC")
    d = date.fromisoformat(day_str)
    return int(datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(tz_name)).timestamp()) * NS


def _plain_json(res: Any) -> Any:
    return orjson.loads(
        orjson.dumps(
            res,
            default=lambda o: (
                o.to_list()
                if hasattr(o, "to_list")
                else (o.to_json() if hasattr(o, "to_json") else str(o))
            ),
        )
    )


class _MarketBridgeCtx:
    """In-process Quant <-> real Market bridge supporting read/estimate/fetch tasks & Services()."""

    def __init__(
        self,
        market: Market,
        root: Path | None = None,
        *,
        workspace_id: str = "ws-parity",
        record_research_calls: list[dict[str, Any]] | None = None,
        record_estimate_calls: list[dict[str, Any]] | None = None,
        record_fetch_calls: list[dict[str, Any]] | None = None,
    ):
        self.market = market
        self._ws = workspace_id
        self.record_research_calls = record_research_calls if record_research_calls is not None else []
        self.record_estimate_calls = record_estimate_calls if record_estimate_calls is not None else []
        self.record_fetch_calls = record_fetch_calls if record_fetch_calls is not None else []
        self._tasks: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._closers: list[Any] = []
        if root is not None:
            self.data_dir = root / "data"
            self.user_dir = root / "user"
            self.handoff = root / "handoff"
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.user_dir.mkdir(parents=True, exist_ok=True)
            self.handoff.mkdir(parents=True, exist_ok=True)
        else:
            self.data_dir = None
            self.user_dir = None
            self.handoff = None

    def workspace(self) -> str:
        return self._ws

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))

    def register_workspace_closer(self, fn: Any) -> None:
        self._closers.append(fn)

    async def hand_over(self, path: Path, name: str, *, move: bool = False) -> dict[str, Any]:
        if self.handoff is not None:
            dst = self.handoff / name
            dst.write_bytes(path.read_bytes())
            if move:
                path.unlink(missing_ok=True)
            return {"path": str(dst), "name": name, "bytes": dst.stat().st_size}
        return {"path": str(path), "name": name}

    async def call(self, action: str, payload: dict[str, Any]):
        dummy_call = SimpleNamespace(workspace_id=self._ws, progress=lambda _p: None)
        try:
            if action == "market.instruments.get":
                res = await self.market.public.get(payload)
            elif action == "market.instruments.terms":
                res = await self.market.public.terms(payload)
            elif action == "market.read_series":
                res = await self.market.public.series(payload)
            elif action == "market.read_research":
                self.record_research_calls.append(dict(payload))
                res = await self.market.public.research(payload)
            elif action == "market.read_coverage":
                res = await self.market.public.coverage(payload)
            elif action == "market.calendar.sessions":
                res = await self.market.public.sessions(payload)
            elif action == "market.calendar.bar_times":
                res = market_calendars.bar_times(
                    payload["calendarId"],
                    payload["timeframe"],
                    payload["sessionScope"],
                    int(payload["start"]),
                    int(payload["end"]) + 1,
                    int(payload["after"]) if payload.get("after") else None,
                    int(payload.get("limit", 250)),
                )
            elif action == "market.estimate_fetch":
                self.record_estimate_calls.append(dict(payload))
                res = await self.market.public.estimate_fetch(payload, dummy_call)
            elif action == "market.fetch":
                self.record_fetch_calls.append(dict(payload))
                task_id = f"mkt-fetch-{uuid4().hex[:10]}"
                state: dict[str, Any] = {"state": "running", "progress": None, "result": None, "error": None}

                def _prog(p: Any) -> None:
                    state["progress"] = p

                async def _runner() -> None:
                    fetch_call = SimpleNamespace(workspace_id=self._ws, progress=_prog)
                    try:
                        out = await self.market.public.fetch(payload, fetch_call)
                        state["result"] = _plain_json(out)
                        state["state"] = "completed"
                    except asyncio.CancelledError:
                        state["state"] = "cancelled"
                        raise
                    except MarketError as exc:
                        state["error"] = {"code": exc.code, "message": exc.message, "details": getattr(exc, "details", None)}
                        state["state"] = "failed"
                    except ContractError as exc:
                        state["error"] = exc.to_dict()
                        state["state"] = "failed"
                    except Exception as exc:  # noqa: BLE001
                        state["error"] = {"code": "execution_failed", "message": str(exc)}
                        state["state"] = "failed"

                state["task"] = asyncio.create_task(_runner())
                self._tasks[task_id] = state
                return {"taskId": task_id}
            elif action == "platform.tasks.get":
                tid = str(payload["taskId"])
                st = self._tasks[tid]
                return {
                    "taskId": tid,
                    "state": st["state"],
                    "progress": st["progress"],
                    "result": st["result"],
                    "error": st["error"],
                }
            elif action == "platform.tasks.cancel":
                tid = str(payload["taskId"])
                st = self._tasks.get(tid)
                if st and st.get("task") and not st["task"].done():
                    st["task"].cancel()
                return {"cancelled": True}
            else:
                raise AssertionError(f"Unexpected market action: {action}")
            return _plain_json(res)
        except MarketError as exc:
            raise ContractError(exc.code, exc.message, getattr(exc, "details", None)) from exc


def _register_equity(
    market: Market,
    mkt: str,
    code: str,
    name: str,
    currency: str,
    cal: str,
    *,
    listed_from: str | None = None,
) -> str:
    item: dict[str, Any] = {
        "code": code,
        "name": name,
        "assetClass": "equity",
        "currency": currency,
        "calendarId": cal,
    }
    if listed_from is not None:
        item["listedFrom"] = str(_utc_ns(listed_from))
    return market.identity.upsert_listings(mkt, [item], source="test")[0]


def _register_fx(market: Market, pair_code: str, quote_ccy: str = "CNY") -> str:
    return market.identity.upsert_listings(
        "FX",
        [{
            "code": pair_code,
            "name": pair_code,
            "assetClass": "fx",
            "marketType": "spot",
            "currency": quote_ccy,
            "calendarId": "24_7",
            "adjustmentEligible": False,
        }],
        source="test",
    )[0]


def _write_daily_bars(
    market: Market,
    inst_id: str,
    cal_id: str,
    day_closes: list[tuple[str, float]],
    *,
    session_scope: str = "regular",
) -> None:
    times: list[int] = []
    close_times: list[int] = []
    closes: list[float] = []
    sessions_map: dict[str, tuple[int, int]] = {}
    if cal_id != "24_7" and day_closes:
        d0 = date.fromisoformat(day_closes[0][0]) - timedelta(days=5)
        d1 = date.fromisoformat(day_closes[-1][0]) + timedelta(days=5)
        cal_page = market_calendars.sessions(cal_id, d0, d1)
        for s in cal_page["sessions"]:
            sessions_map[s["date"]] = (int(s["open"]), int(s["close"]))
    for day_str, px in day_closes:
        if day_str in sessions_map:
            _o_ns, c_ns = sessions_map[day_str]
            t_ns = _local_midnight_ns(day_str, cal_id)
        else:
            t_ns = _utc_ns(day_str, 0, 0)
            c_ns = t_ns + DAY_NS - 1
        times.append(t_ns)
        close_times.append(c_ns)
        closes.append(float(px))
    arr_c = np.asarray(closes, dtype=np.float64)
    key = SeriesKey(inst_id, "ohlcv", "last", session_scope, "1d")
    market.store.write(
        key,
        {
            "time": np.asarray(times, dtype=np.int64),
            "close_time": np.asarray(close_times, dtype=np.int64),
            "open": arr_c.copy(),
            "high": arr_c * 1.01,
            "low": arr_c * 0.99,
            "close": arr_c,
            "volume": np.full(len(closes), 1_000_000.0, dtype=np.float64),
            "turnover": arr_c * 1_000_000.0,
        },
        source="test",
    )


def _yahoo_chart_payload(
    cal_id: str,
    day_closes: list[tuple[str, float]],
    *,
    dividends: list[tuple[str, float]] | None = None,
    splits: list[tuple[str, int, int]] | None = None,
) -> dict[str, Any]:
    """Build a realistic Yahoo ``/v8/finance/chart`` JSON payload for ``ReplayEgress``."""
    from zoneinfo import ZoneInfo

    tz_name = {"XNYS": "America/New_York", "XHKG": "Asia/Hong_Kong", "XSHG": "Asia/Shanghai"}.get(cal_id, "UTC")
    open_hour = {"XNYS": 10, "XHKG": 10, "XSHG": 10}.get(cal_id, 12)
    tz = ZoneInfo(tz_name)
    stamps: list[int] = []
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    vols: list[float] = []
    for day_str, px in day_closes:
        d = date.fromisoformat(day_str)
        ts = int(datetime(d.year, d.month, d.day, open_hour, 0, tzinfo=tz).timestamp())
        stamps.append(ts)
        opens.append(px)
        highs.append(px * 1.01)
        lows.append(px * 0.99)
        closes.append(px)
        vols.append(1_000_000.0)
    events: dict[str, Any] = {}
    if dividends:
        ev_div: dict[str, Any] = {}
        for day_str, amt in dividends:
            d = date.fromisoformat(day_str)
            ts = int(datetime(d.year, d.month, d.day, open_hour, 0, tzinfo=tz).timestamp())
            ev_div[str(ts)] = {"amount": amt, "date": ts}
        events["dividends"] = ev_div
    if splits:
        ev_sp: dict[str, Any] = {}
        for day_str, num, den in splits:
            d = date.fromisoformat(day_str)
            ts = int(datetime(d.year, d.month, d.day, open_hour, 0, tzinfo=tz).timestamp())
            ev_sp[str(ts)] = {"date": ts, "numerator": num, "denominator": den}
        events["splits"] = ev_sp
    return {
        "chart": {
            "result": [{
                "meta": {"regularMarketPrice": closes[-1] if closes else 100.0},
                "timestamp": stamps,
                "events": events,
                "indicators": {
                    "quote": [{
                        "open": opens,
                        "high": highs,
                        "low": lows,
                        "close": closes,
                        "volume": vols,
                    }]
                },
            }],
            "error": None,
        }
    }


def _yahoo_shares_payload(symbol: str, day_shares: list[tuple[str, int]]) -> dict[str, Any]:
    stamps = [int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp()) for d, _ in day_shares]
    vals = [int(v) for _, v in day_shares]
    return {
        "timeseries": {
            "result": [{
                "meta": {"symbol": [symbol], "type": ["shares_out"]},
                "timestamp": stamps,
                "shares_out": vals,
            }],
            "error": None,
        }
    }


def _build_full_sec_10q_10k_companyfacts(
    *,
    shares_cover: float = 15_500_000_000.0,
    scale: float = 1.0,
    multiclass: bool = False,
) -> dict[str, Any]:
    """Build realistic SEC EDGAR CompanyFacts JSON with 5 quarters + 10-K + ``dei`` cover-page shares.

    Includes ``dei:EntityCommonStockSharesOutstanding`` dated 25 days AFTER quarter end (testing
    the P0-2 fix end-to-end so Q1/Q2/Q3 balance sheet instants are preserved) and all XBRL tags
    required to populate ALL 29 canonical stored metrics (including TTM, MRQ, and YoY).
    """
    quarters = [
        # (start, end, cover_date, filed, form, fp, accn, rev_q, cogs_q, opinc_q, da_q, ni_q, ocf_q, capex_q, rd_q, div_q, eps_q)
        ("2023-01-01", "2023-03-31", "2023-04-21", "2023-05-05", "10-Q", "Q1", "a23q1", 90e9, 50e9, 27e9, 3e9, 22e9, 26e9, 3e9, 7e9, 3.5e9, 1.40),
        ("2023-04-01", "2023-06-30", "2023-07-21", "2023-08-04", "10-Q", "Q2", "a23q2", 95e9, 52e9, 28e9, 3e9, 23e9, 27e9, 3e9, 7.2e9, 3.6e9, 1.48),
        ("2023-07-01", "2023-09-30", "2023-10-20", "2023-11-03", "10-Q", "Q3", "a23q3", 98e9, 53e9, 29e9, 3.2e9, 24e9, 28e9, 3.2e9, 7.5e9, 3.7e9, 1.54),
        ("2023-10-01", "2023-12-31", "2024-01-22", "2024-02-02", "10-K", "FY", "a23fy", 107e9, 58e9, 33e9, 3.5e9, 27e9, 31e9, 3.5e9, 8.0e9, 3.9e9, 1.74),
        ("2024-01-01", "2024-03-31", "2024-04-22", "2024-05-03", "10-Q", "Q1", "a24q1", 105e9, 57e9, 31e9, 3.5e9, 26e9, 30e9, 3.3e9, 7.8e9, 3.8e9, 1.68),
    ]
    rev_rows, cogs_rows, op_rows, da_rows, ni_rows, ocf_rows, capex_rows, rd_rows, div_rows = (
        [], [], [], [], [], [], [], [], [],
    )
    eps_rows, dil_sh_rows, bas_sh_rows = [], [], []
    assets_rows, liab_rows, eq_rows, cash_rows, st_debt_rows, lt_debt_rows, ca_rows, cl_rows = (
        [], [], [], [], [], [], [], [],
    )
    dei_rows: list[dict[str, Any]] = []
    bs_sh_rows: list[dict[str, Any]] = []

    for idx, (s, e, cov_d, filed, form, fp, accn, rev, cogs, opinc, da, ni, ocf, capex, rd, div, eps) in enumerate(quarters):
        base = {"start": s, "end": e, "filed": filed, "form": form, "fp": fp, "accn": accn}
        rev_rows.append({**base, "val": rev * scale})
        cogs_rows.append({**base, "val": cogs * scale})
        op_rows.append({**base, "val": opinc * scale})
        da_rows.append({**base, "val": da * scale})
        ni_rows.append({**base, "val": ni * scale})
        ocf_rows.append({**base, "val": ocf * scale})
        capex_rows.append({**base, "val": capex * scale})
        rd_rows.append({**base, "val": rd * scale})
        div_rows.append({**base, "val": div * scale})
        eps_rows.append({**base, "val": eps})
        dil_sh_rows.append({**base, "val": shares_cover * 1.01})
        bas_sh_rows.append({**base, "val": shares_cover})

        inst_base = {"end": e, "filed": filed, "form": form, "fp": fp, "accn": accn}
        assets_rows.append({**inst_base, "val": (340e9 + idx * 3e9) * scale})
        liab_rows.append({**inst_base, "val": (270e9 + idx * 2e9) * scale})
        eq_rows.append({**inst_base, "val": (70e9 + idx * 1e9) * scale})
        cash_rows.append({**inst_base, "val": (62e9 + idx * 1e9) * scale})
        st_debt_rows.append({**inst_base, "val": 12e9 * scale})
        lt_debt_rows.append({**inst_base, "val": 98e9 * scale})
        ca_rows.append({**inst_base, "val": 140e9 * scale})
        cl_rows.append({**inst_base, "val": 130e9 * scale})

        if multiclass:
            # Multi-class issuer (e.g. GOOGL): 3 diverging share classes on cover page (> 1%)
            dei_rows.append({"end": cov_d, "filed": filed, "form": form, "fp": fp, "accn": accn, "val": round(shares_cover * 0.475)})
            dei_rows.append({"end": cov_d, "filed": filed, "form": form, "fp": fp, "accn": accn, "val": round(shares_cover * 0.070)})
            dei_rows.append({"end": cov_d, "filed": filed, "form": form, "fp": fp, "accn": accn, "val": round(shares_cover * 0.455)})
            bs_sh_rows.append({**inst_base, "val": round(shares_cover * 0.475)})
        else:
            dei_rows.append({"end": cov_d, "filed": filed, "form": form, "fp": fp, "accn": accn, "val": shares_cover})

    # Add FY 2023 full-year rows inside 10-K so Q4/FY paths are realistic
    fy_base = {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-02-02", "form": "10-K", "fp": "FY", "accn": "a23fy"}
    rev_rows.append({**fy_base, "val": 390e9 * scale})
    cogs_rows.append({**fy_base, "val": 213e9 * scale})
    op_rows.append({**fy_base, "val": 117e9 * scale})
    da_rows.append({**fy_base, "val": 12.7e9 * scale})
    ni_rows.append({**fy_base, "val": 96e9 * scale})
    ocf_rows.append({**fy_base, "val": 112e9 * scale})
    capex_rows.append({**fy_base, "val": 12.7e9 * scale})
    rd_rows.append({**fy_base, "val": 29.7e9 * scale})
    div_rows.append({**fy_base, "val": 14.7e9 * scale})
    dil_sh_rows.append({**fy_base, "val": shares_cover * 1.01})
    bas_sh_rows.append({**fy_base, "val": shares_cover})

    us_gaap: dict[str, Any] = {
        "Revenues": {"units": {"USD": rev_rows}},
        "CostOfRevenue": {"units": {"USD": cogs_rows}},
        "OperatingIncomeLoss": {"units": {"USD": op_rows}},
        "DepreciationDepletionAndAmortization": {"units": {"USD": da_rows}},
        "NetIncomeLoss": {"units": {"USD": ni_rows}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": ocf_rows}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": capex_rows}},
        "ResearchAndDevelopmentExpense": {"units": {"USD": rd_rows}},
        "PaymentsOfDividendsCommonStock": {"units": {"USD": div_rows}},
        "EarningsPerShareDiluted": {"units": {"USD/shares": eps_rows}},
        "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": dil_sh_rows}},
        "WeightedAverageNumberOfSharesOutstandingBasic": {"units": {"shares": bas_sh_rows}},
        "Assets": {"units": {"USD": assets_rows}},
        "Liabilities": {"units": {"USD": liab_rows}},
        "StockholdersEquity": {"units": {"USD": eq_rows}},
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": cash_rows}},
        "DebtCurrent": {"units": {"USD": st_debt_rows}},
        "LongTermDebtNoncurrent": {"units": {"USD": lt_debt_rows}},
        "AssetsCurrent": {"units": {"USD": ca_rows}},
        "LiabilitiesCurrent": {"units": {"USD": cl_rows}},
    }
    if bs_sh_rows:
        us_gaap["CommonStockSharesOutstanding"] = {"units": {"shares": bs_sh_rows}}

    return {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {"units": {"shares": dei_rows}},
            },
            "us-gaap": us_gaap,
        }
    }


def _build_sec_20f_adr_companyfacts() -> dict[str, Any]:
    """Build realistic SEC 20-F foreign ADR CompanyFacts JSON (CNY reporting, ordinary shares blocked)."""
    fy_23 = {"start": "2022-04-01", "end": "2023-03-31", "filed": "2023-05-24", "form": "20-F", "fp": "FY", "accn": "b23"}
    fy_24 = {"start": "2023-04-01", "end": "2024-03-31", "filed": "2024-05-23", "form": "20-F", "fp": "FY", "accn": "b24"}
    in_23 = {"end": "2023-03-31", "filed": "2023-05-24", "form": "20-F", "fp": "FY", "accn": "b23"}
    in_24 = {"end": "2024-03-31", "filed": "2024-05-23", "form": "20-F", "fp": "FY", "accn": "b24"}
    return {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2024-03-31", "filed": "2024-05-23", "form": "20-F", "fp": "FY", "accn": "b24", "val": 19_000_000_000},
                        ]
                    }
                }
            },
            "ifrs-full": {
                "Revenue": {"units": {"CNY": [{**fy_23, "val": 868e9}, {**fy_24, "val": 941e9}]}},
                "CostOfSales": {"units": {"CNY": [{**fy_23, "val": 549e9}, {**fy_24, "val": 586e9}]}},
                "ProfitLossFromOperatingActivities": {"units": {"CNY": [{**fy_23, "val": 100e9}, {**fy_24, "val": 113e9}]}},
                "DepreciationAndAmortisationExpense": {"units": {"CNY": [{**fy_23, "val": 45e9}, {**fy_24, "val": 48e9}]}},
                "ProfitLossAttributableToOwnersOfParent": {"units": {"CNY": [{**fy_23, "val": 72e9}, {**fy_24, "val": 80e9}]}},
                "CashFlowsFromUsedInOperatingActivities": {"units": {"CNY": [{**fy_23, "val": 199e9}, {**fy_24, "val": 182e9}]}},
                "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": {"units": {"CNY": [{**fy_23, "val": 34e9}, {**fy_24, "val": 32e9}]}},
                "ResearchAndDevelopmentExpense": {"units": {"CNY": [{**fy_23, "val": 56e9}, {**fy_24, "val": 52e9}]}},
                "DividendsPaid": {"units": {"CNY": [{**fy_23, "val": 18e9}, {**fy_24, "val": 28e9}]}},
                "DilutedEarningsLossPerShare": {"units": {"CNY/shares": [{**fy_23, "val": 3.40}, {**fy_24, "val": 3.90}]}},
                "WeightedAverageShares": {"units": {"shares": [{**fy_23, "val": 20.5e9}, {**fy_24, "val": 19.5e9}]}},
                "Assets": {"units": {"CNY": [{**in_23, "val": 1750e9}, {**in_24, "val": 1764e9}]}},
                "Liabilities": {"units": {"CNY": [{**in_23, "val": 630e9}, {**in_24, "val": 652e9}]}},
                "EquityAttributableToOwnersOfParent": {"units": {"CNY": [{**in_23, "val": 989e9}, {**in_24, "val": 986e9}]}},
                "CashAndCashEquivalents": {"units": {"CNY": [{**in_23, "val": 193e9}, {**in_24, "val": 248e9}]}},
                "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings": {"units": {"CNY": [{**in_23, "val": 20e9}, {**in_24, "val": 22e9}]}},
                "NoncurrentPortionOfNoncurrentBorrowings": {"units": {"CNY": [{**in_23, "val": 150e9}, {**in_24, "val": 148e9}]}},
                "CurrentAssets": {"units": {"CNY": [{**in_23, "val": 697e9}, {**in_24, "val": 752e9}]}},
                "CurrentLiabilities": {"units": {"CNY": [{**in_23, "val": 385e9}, {**in_24, "val": 421e9}]}},
            },
        }
    }


def _std_29_rows(
    *,
    period_end_ns: int,
    known_at_ns: int,
    currency: str,
    scale: float = 1.0,
    revision: int = 0,
    extra_raw: list[dict[str, Any]] | None = None,
    overrides: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    base_vals: dict[str, tuple[str, float, str]] = {
        "revenue_ttm": ("TTM", 400e9 * scale, "currency"),
        "revenue_q": ("FQ", 105e9 * scale, "currency"),
        "gross_profit_ttm": ("TTM", 180e9 * scale, "currency"),
        "operating_income_ttm": ("TTM", 120e9 * scale, "currency"),
        "ebitda_ttm": ("TTM", 135e9 * scale, "currency"),
        "net_income_ttm": ("TTM", 100e9 * scale, "currency"),
        "net_income_q": ("FQ", 26e9 * scale, "currency"),
        "eps_ttm": ("TTM", 6.50 * scale, "per_share"),
        "ocf_ttm": ("TTM", 115e9 * scale, "currency"),
        "fcf_ttm": ("TTM", 102e9 * scale, "currency"),
        "rd_expense_ttm": ("TTM", 30e9 * scale, "currency"),
        "dividends_paid_ttm": ("TTM", 15e9 * scale, "currency"),
        "revenue_yoy": ("FQ", 0.08, "ratio"),
        "net_income_yoy": ("FQ", 0.12, "ratio"),
        "eps_yoy": ("FQ", 0.14, "ratio"),
        "total_assets_mrq": ("MRQ", 350e9 * scale, "currency"),
        "total_liabilities_mrq": ("MRQ", 280e9 * scale, "currency"),
        "book_value_mrq": ("MRQ", 70e9 * scale, "currency"),
        "cash_mrq": ("MRQ", 65e9 * scale, "currency"),
        "net_debt_mrq": ("MRQ", 45e9 * scale, "currency"),
        "roe_ttm": ("TTM", 1.4285714285714286, "ratio"),
        "roa_ttm": ("TTM", 0.2857142857142857, "ratio"),
        "gross_margin_ttm": ("TTM", 0.45, "ratio"),
        "net_margin_ttm": ("TTM", 0.25, "ratio"),
        "operating_margin_ttm": ("TTM", 0.30, "ratio"),
        "rd_to_revenue_ttm": ("TTM", 0.075, "ratio"),
        "debt_to_assets": ("MRQ", 0.80, "ratio"),
        "debt_to_equity": ("MRQ", 4.00, "ratio"),
        "current_ratio": ("MRQ", 1.07, "ratio"),
    }
    assert set(base_vals.keys()) == set(STANDARD_STORED_METRICS)
    if overrides:
        for k, v in overrides.items():
            pk, _old, u = base_vals[k]
            base_vals[k] = (pk, v, u)
    rows: list[dict[str, Any]] = []
    for metric, (pk, val, unit) in base_vals.items():
        rows.append({
            "metric": metric,
            "periodEnd": str(period_end_ns),
            "periodKind": pk,
            "value": repr(float(val)),
            "unit": unit,
            "currency": currency if unit in ("currency", "per_share") else None,
            "knownAt": str(known_at_ns),
            "revision": revision,
            "scope": "standard",
        })
    if extra_raw:
        rows.extend(extra_raw)
    return rows


def _write_financials_doc(
    market: Market,
    inst_id: str,
    source_id: str,
    rows: list[dict[str, Any]],
    *,
    filing_date_mode: str = "strict",
    cadence: str = "quarterly",
    adr_guard: bool = False,
    functional_currency: str | None = None,
    eps_quarter_base: list[dict[str, Any]] | None = None,
) -> None:
    std_rows = [r for r in rows if r.get("scope", "standard") == "standard"]
    raw_rows = [r for r in rows if r.get("scope") == "raw"]
    doc: dict[str, Any] = {
        "revision": 1,
        "source": source_id,
        "canonicalVersion": CANONICAL_VERSION,
        "pointInTime": filing_date_mode == "strict",
        "statutoryLag": filing_date_mode == "statutory_lag",
        "filingDateMode": filing_date_mode,
        "reportingCadence": cadence,
        "adrGuard": adr_guard,
        "functionalCurrency": functional_currency,
        "rows": std_rows,
        "spans": [[0, 2 * 10**18, "have"]],
    }
    if eps_quarter_base is not None:
        doc["epsQuarterBase"] = eps_quarter_base
    market.research.documents["financials"].write(doc_key(inst_id, source_id), doc)
    if raw_rows:
        market.research.financials_raw.write(
            doc_key(inst_id, source_id),
            {"revision": 1, "source": source_id, "rows": raw_rows},
        )


def _write_shares_doc(
    market: Market,
    inst_id: str,
    source_id: str,
    rows: list[dict[str, Any]],
    *,
    filing_date_mode: str = "strict",
) -> None:
    doc = {
        "revision": 1,
        "source": source_id,
        "pointInTime": filing_date_mode == "strict",
        "statutoryLag": filing_date_mode == "statutory_lag",
        "filingDateMode": filing_date_mode,
        "rows": rows,
        "spans": [[0, 2 * 10**18, "have"]],
    }
    market.research.documents["shares"].write(doc_key(inst_id, source_id), doc)


def _write_actions_doc(market: Market, inst_id: str, rows: list[dict[str, Any]]) -> None:
    market.actions.write(
        inst_id,
        rows,
        start=ns_of_date("2020-01-01"),
        end=ns_of_date("2026-01-01"),
        source="test",
        revision=1,
    )


def _assert_37_metric_parity(
    market: Market,
    panel: Any,
    check_days: tuple[str, ...],
    *,
    pit_mode: str = "strict",
) -> None:
    inst_by_col = {inst["column"]: inst for inst in panel.info["instruments"]}
    records = [market.identity.record(inst_by_col[c]["instrumentId"]) for c in panel.columns]
    assert all(r is not None for r in records)
    date_strs = [ts.strftime("%Y-%m-%d") for ts in panel.dates]
    for check_day in check_days:
        t_idx = date_strs.index(check_day)
        for col_idx, col in enumerate(panel.columns):
            px_val = float(panel.fields["raw_close"][t_idx, col_idx])
            if not math.isfinite(px_val):
                continue
            cutoff_ns = int(panel.bar_closes[t_idx, col_idx]) * 1_000_000
            mkt_vals = evaluate_screener_fundamentals(
                market.screener,
                [records[col_idx]],  # type: ignore[list-item]
                np.asarray([px_val], dtype=np.float64),
                set(STANDARD_FINANCIAL_METRICS),
                cutoff_ns,
                pit_mode=pit_mode,  # type: ignore[arg-type]
            )
            for metric in STANDARD_FINANCIAL_METRICS:
                q_val = float(panel.fields[metric][t_idx, col_idx])
                m_val = float(mkt_vals[metric][0])
                assert math.isnan(q_val) == math.isnan(m_val), (
                    f"NaN mismatch on {pit_mode} {check_day} {col}.{metric}: quant={q_val} market={m_val}"
                )
                if not math.isnan(q_val):
                    assert np.isclose(q_val, m_val, rtol=1e-12, atol=0.0), (
                        f"Value mismatch on {pit_mode} {check_day} {col}.{metric}: quant={q_val} market={m_val}"
                    )


# ── 1. Real SecFilings + YahooSource Free US End-to-End ─────────────────────


def test_real_sec_and_yahoo_free_us_end_to_end_37_metric_parity(tmp_path: Path):
    """Real registered SecFilings + YahooSource driven via inline HTTP ReplayEgress.

    Verifies:
    - Free US default ``strict`` succeeds end-to-end with zero ``ContractError("unsupported")``;
    - SEC fetches real 10-Q/10-K CompanyFacts (incl. ``dei`` cover-page shares) and sidecar-writes
      PIT ``shares`` with zero extra SEC HTTP requests;
    - Yahoo provides 1d bars & dividends while Yahoo non-PIT shares NEVER leak into ``strict``;
    - Exact 37-metric ``rtol <= 1e-12`` + 100% NaN-mask parity between Market Screener & Quant;
    - SEC multi-class equity (GOOGL) falls back to consolidated weighted-average shares;
    - SEC 20-F ADR (BABA) blocks shares, keeps 29 accounting metrics + ``dividend_yield``, blanks #30-#36.
    """
    us_days = [
        "2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07",
        "2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14",
    ]
    aapl_facts = _build_full_sec_10q_10k_companyfacts(shares_cover=15_500_000_000.0, scale=1.0, multiclass=False)
    googl_facts = _build_full_sec_10q_10k_companyfacts(shares_cover=12_366_000_000.0, scale=0.8, multiclass=True)
    baba_facts = _build_sec_20f_adr_companyfacts()

    sec_facts_hits: list[str] = []
    yahoo_shares_hits: list[str] = []

    egress = ReplayEgress()
    egress.add(
        "company_tickers.json",
        {
            "0": {"ticker": "AAPL", "cik_str": 320193},
            "1": {"ticker": "GOOGL", "cik_str": 1652044},
            "2": {"ticker": "BABA", "cik_str": 1577552},
        },
    )

    def _sec_facts(url: str, _params: dict[str, Any]) -> dict[str, Any]:
        sec_facts_hits.append(url)
        if "CIK0000320193" in url:
            return aapl_facts
        if "CIK0001652044" in url:
            return googl_facts
        if "CIK0001577552" in url:
            return baba_facts
        raise AssertionError(f"Unexpected SEC URL: {url}")

    egress.add("api/xbrl/companyfacts/CIK", _sec_facts)

    # Yahoo charts (1d bars + cash dividends)
    egress.add(
        lambda url, _p: "/v8/finance/chart/AAPL" in url,
        _yahoo_chart_payload("XNYS", [(d, 200.0 + i) for i, d in enumerate(us_days)], dividends=[("2024-05-10", 0.25), ("2024-02-09", 0.24)]),
    )
    egress.add(
        lambda url, _p: "/v8/finance/chart/GOOGL" in url,
        _yahoo_chart_payload("XNYS", [(d, 175.0 + i * 0.5) for i, d in enumerate(us_days)], dividends=[("2024-06-10", 0.20)]),
    )
    egress.add(
        lambda url, _p: "/v8/finance/chart/BABA" in url,
        _yahoo_chart_payload("XNYS", [(d, 80.0) for d in us_days], dividends=[("2024-06-05", 1.66)]),
    )
    # Yahoo non-PIT shares endpoint returns bogus 99B counts to catch ANY non-PIT leak immediately!
    def _yahoo_shares(url: str, _p: dict[str, Any]) -> dict[str, Any]:
        yahoo_shares_hits.append(url)
        sym = url.rsplit("/", 1)[-1]
        return _yahoo_shares_payload(sym, [("2024-03-31", 99_999_999_999)])

    fx_days_50 = [(date(2024, 5, 1) + timedelta(days=i)).isoformat() for i in range(50)]
    egress.add(
        lambda url, _p: "/v8/finance/chart/USDCNY" in url,
        _yahoo_chart_payload("24_7", [(d, 7.20) for d in fx_days_50]),
    )
    egress.add("/v1/finance/search", {"quotes": []})
    egress.add("fundamentals-timeseries/v1/finance/timeseries/", _yahoo_shares)

    async def scenario():
        market = Market(None, tmp_path / "market_real_us", egress=egress)
        await market.start(load_catalogs=False)
        try:
            assert "sec" in market.registry.entries
            assert "yfinance" in market.registry.entries
            await market.admin.configure("sec", {"contactEmail": "parity@example.com"}, allow_secrets=False)

            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            googl_id = _register_equity(market, "US", "GOOGL", "Alphabet", "USD", "XNYS")
            baba_id = _register_equity(market, "US", "BABA", "Alibaba ADR", "USD", "XNYS")
            usdcny_id = _register_fx(market, "USDCNY", "CNY")
            _write_daily_bars(
                market,
                usdcny_id,
                "24_7",
                [((date(2024, 5, 1) + timedelta(days=i)).isoformat(), 7.20) for i in range(50)],
                session_scope="continuous",
            )

            ctx = _MarketBridgeCtx(market)
            fstore = DataFreezeStore(tmp_path / "quant_real_us")
            freezer = FreezeService(ctx, fstore, None)

            # Live freeze (cache_only=False) drives REAL YahooSource bars/actions + REAL SecFilings financials & sidecar shares!
            frozen = await freezer.freeze_bars(
                symbols=["US:AAPL", "US:GOOGL", "US:BABA"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-14",
                extras=["financials", "shares", "corporate_actions", "fx"],
                filing_date_mode="strict",
                cache_only=False,
                export=False,
            )

            # Zero Yahoo non-PIT shares calls allowed on US strict path!
            assert yahoo_shares_hits == []
            # SEC fetched AAPL & GOOGL once each (sidecar shares avoided 2nd request!).
            assert sum("CIK0000320193" in u for u in sec_facts_hits) == 1
            assert sum("CIK0001652044" in u for u in sec_facts_hits) == 1

            # Verify stored shares coverage for AAPL & GOOGL came strictly from SEC (not yfinance)
            panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen["freezeId"])
            revs = panel.info["revisions"]
            assert revs[aapl_id]["shares"]["sourceId"] == "sec"
            assert revs[aapl_id]["shares"]["filingDateMode"] == "strict"
            assert revs[googl_id]["shares"]["sourceId"] == "sec"
            assert revs[googl_id]["shares"]["filingDateMode"] == "strict"
            assert revs[baba_id]["financials"]["adrGuard"] is True

            market.merged.ensure_synced()
            _assert_37_metric_parity(market, panel, ("2024-06-04", "2024-06-10", "2024-06-14"), pit_mode="strict")

            col_pos = {inst["instrumentId"]: i for i, inst in enumerate(panel.info["instruments"])}
            aapl_j, googl_j, baba_j = col_pos[aapl_id], col_pos[googl_id], col_pos[baba_id]

            # 1) AAPL: all 37 metrics finite (proving dei cover-page shares did NOT wipe Q1 balance sheet!)
            for m in STANDARD_FINANCIAL_METRICS:
                assert math.isfinite(panel.fields[m][-1, aapl_j]), f"AAPL missing {m}"
            assert math.isclose(panel.fields["market_cap"][-1, aapl_j], 209.0 * 15_500_000_000.0, rel_tol=1e-12)

            # 2) GOOGL multi-class: consolidated Basic weighted-average shares (12.366B), NOT single-class (~5.87B) or Yahoo (99B)
            assert math.isclose(panel.fields["market_cap"][-1, googl_j], 179.5 * 12_366_000_000.0, rel_tol=1e-12)

            # 3) BABA 20-F ADR: 29 accounting metrics finite (except FQ-only revenue_q/net_income_q on annual-only 20-F),
            #    #30-#36 strictly NaN, #37 dividend_yield == 1.66 / 80.0 preserved!
            assert math.isfinite(panel.fields["revenue_ttm"][-1, baba_j])
            assert math.isfinite(panel.fields["roe_ttm"][-1, baba_j])
            for blanked in ("market_cap", "pe_ttm", "pb_mrq", "ps_ttm", "pcf_ttm", "ev_ebitda", "fcf_yield"):
                assert math.isnan(panel.fields[blanked][-1, baba_j]), f"BABA ADR must blank {blanked}"
            assert math.isclose(panel.fields["dividend_yield"][-1, baba_j], 1.66 / 80.0, rel_tol=1e-12)

            # Also verify full Market Screener.run() matches Quant on 2024-06-14
            scr = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "pe_ttm > 0 and roe_ttm > 0",
                "asOf": "2024-06-14",
                "pitMode": "strict",
                "columns": ["pe_ttm", "roe_ttm", "market_cap"],
            })
            col_names = [c["name"] if isinstance(c, dict) else c for c in scr["columns"]]
            scr_rows = [dict(zip(col_names, r, strict=True)) for r in scr["rows"]]
            matched_ids = {row["instrumentId"] for row in scr_rows}
            assert matched_ids == {aapl_id, googl_id}
            assert baba_id not in matched_ids
        finally:
            await market.close()

    _run(scenario())


# ── 2. HK Equity & Legacy Non-Financials $size/$shares Non-Regression ───────


def test_hk_equity_and_legacy_non_financials_size_shares_non_regression(tmp_path: Path):
    """Real YahooSource non-PIT shares work for HK live Screener & Quant $size/$shares,
    while historical strict fundamental valuation strictly rejects non-PIT shares."""
    hk_days = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07"]
    fx_days_50 = [(date(2024, 5, 1) + timedelta(days=i)).isoformat() for i in range(50)]
    egress = ReplayEgress()
    egress.add("/v1/finance/search", {"quotes": []})
    egress.add(
        lambda url, _p: "/v8/finance/chart/USDHKD" in url,
        _yahoo_chart_payload("24_7", [(d, 7.80) for d in fx_days_50]),
    )
    egress.add(
        lambda url, _p: "/v8/finance/chart/0700.HK" in url,
        _yahoo_chart_payload("XHKG", [(d, 380.0 + i) for i, d in enumerate(hk_days)]),
    )
    egress.add(
        lambda url, _p: "fundamentals-timeseries/v1/finance/timeseries/0700.HK" in url,
        _yahoo_shares_payload("0700.HK", [("2024-03-31", 9_400_000_000)]),
    )

    async def scenario():
        market = Market(None, tmp_path / "market_hk", egress=egress)
        await market.start(load_catalogs=False)
        try:
            hk_id = _register_equity(market, "HK", "00700.HK", "Tencent", "HKD", "XHKG")
            hkd_id = _register_fx(market, "USDHKD", "HKD")
            _write_daily_bars(
                market,
                hkd_id,
                "24_7",
                [((date(2024, 5, 1) + timedelta(days=i)).isoformat(), 7.80) for i in range(50)],
                session_scope="continuous",
            )

            ctx = _MarketBridgeCtx(market)
            fstore = DataFreezeStore(tmp_path / "quant_hk")
            freezer = FreezeService(ctx, fstore, None)

            # 1) Legacy non-financials Quant $size / $shares path (omits pitMode -> allows Yahoo HK shares)
            extras_legacy = CAP.required_signal_extras({"mode": "formula", "formula": "$size + $shares"})
            assert "shares" in extras_legacy
            assert "financials" not in extras_legacy
            frozen_legacy = await freezer.freeze_bars(
                symbols=["HK:00700.HK"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-07",
                extras=extras_legacy,
                cache_only=False,
                export=False,
            )
            panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen_legacy["freezeId"])
            assert panel.shares is not None
            assert math.isclose(float(panel.shares[-1, 0]), 9_400_000_000.0, rel_tol=1e-12)
            size_mat = panel.derived("size")
            assert math.isfinite(float(size_mat[-1, 0])) and float(size_mat[-1, 0]) > 0.0

            # Verify stored Yahoo shares document is strictly tagged filingDateMode="none" (NEVER washed into "strict"!)
            sh_doc = market.research.stored(hk_id, "shares", source="yfinance")
            assert sh_doc is not None
            assert sh_doc["pointInTime"] is False
            assert sh_doc["filingDateMode"] == "none"

            # 2) Market Screener LIVE (asOf=None) allows Yahoo HK non-PIT shares for today's market_cap!
            market.merged.ensure_synced()
            live_scr = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "HK"},
                "formula": "market_cap > 0",
                "asOf": None,
                "liveQuotes": {hk_id: {"last": 384.0, "price": 384.0}},
                "columns": ["market_cap"],
            })
            live_cols = [c["name"] if isinstance(c, dict) else c for c in live_scr["columns"]]
            live_rows = [dict(zip(live_cols, r, strict=True)) for r in live_scr["rows"]]
            assert [r["instrumentId"] for r in live_rows] == [hk_id]
            assert math.isclose(float(live_rows[0]["market_cap"]), 384.0 * 9_400_000_000.0, rel_tol=1e-12)

            # 3) Historical STRICT screening strictly rejects Yahoo non-PIT shares -> market_cap is NaN (0 matches)!
            hist_scr = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "HK"},
                "formula": "market_cap > 0",
                "asOf": "2024-06-07",
                "pitMode": "strict",
                "columns": ["market_cap"],
            })
            assert hist_scr["rows"] == []

            # 4) Explicit strict read_research(data="shares", pitMode="strict") rejects Yahoo non-PIT shares!
            hk_rec = market.identity.record(hk_id)
            assert hk_rec is not None
            strict_page = await market.research.read({
                "kind": "shares",
                "instruments": [hk_rec],
                "pitMode": "strict",
                "fill": "none",
            })
            assert strict_page["columns"]["shares"] == []
        finally:
            await market.close()

    _run(scenario())


# ── 3. Real run_data_plan -> Market.estimate_fetch -> Precheck -> AutoFill ──


def test_real_run_data_plan_estimate_fetch_precheck_auto_fill_and_window_parity(tmp_path: Path):
    """Real unmocked ``run_data_plan -> Market.estimate_fetch -> market_precheck -> market.fetch -> FreezeService``."""
    us_days = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07"]
    n_pool = 130  # 130 * 0.5s = 65.0s > 60.0s on SecFilings
    sample_facts = _build_full_sec_10q_10k_companyfacts(shares_cover=1_000_000_000.0, scale=0.1)

    egress = ReplayEgress()
    egress.add(
        "company_tickers.json",
        {str(i): {"ticker": f"P{i:03d}", "cik_str": 100000 + i} for i in range(n_pool)},
    )
    egress.add("api/xbrl/companyfacts/CIK", lambda _u, _p: sample_facts)

    async def scenario():
        market = Market(None, tmp_path / "market_precheck", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("sec", {"contactEmail": "precheck@example.com"}, allow_secrets=False)

            syms: list[str] = []
            for i in range(n_pool):
                code = f"P{i:03d}"
                iid = _register_equity(market, "US", code, f"Pool {i}", "USD", "XNYS")
                _write_daily_bars(market, iid, "XNYS", [(d, 50.0 + (i % 10)) for d in us_days])
                syms.append(f"US:{code}")

            est_calls: list[dict[str, Any]] = []
            fetch_calls: list[dict[str, Any]] = []
            research_calls: list[dict[str, Any]] = []
            ctx = _MarketBridgeCtx(
                market,
                record_research_calls=research_calls,
                record_estimate_calls=est_calls,
                record_fetch_calls=fetch_calls,
            )
            fstore = DataFreezeStore(tmp_path / "quant_precheck")
            freezer = FreezeService(ctx, fstore, None)
            services = SimpleNamespace(ctx=ctx, freeze=freezer, freeze_store=fstore, lists=None)

            # (a) Explicit bar source="yfinance" MUST NOT bypass the 60s financials precheck!
            sig_obj = {
                "id": "sig-pool-130",
                "kind": "signal",
                "mode": "formula",
                "settings": {
                    "formula": "CSRank(-$pe_ttm)",
                    "data": {
                        "symbols": syms,
                        "timeframe": "1d",
                        "since": "2024-06-03",
                        "until": "2024-06-07",
                        "source": "yfinance",
                        "filingDateMode": "strict",
                    },
                },
            }
            with pytest.raises(ContractError) as exc_big:
                await precheck_object_run(sig_obj, {}, services, None)
            assert exc_big.value.code == "fill_too_large"
            assert exc_big.value.execution == "not_started"
            assert exc_big.value.effects == "none"
            details = exc_big.value.details or {}
            assert details["code"] == "financials_fill_too_large"
            assert float(details["estimatedSeconds"]) > 60.0
            # Never points to paid billing modal `market.fetch_confirm`!
            assert "remedy" not in details or details["remedy"].get("view") != "market.fetch_confirm"

            fin_est_req = next(
                c for c in est_calls
                if any(isinstance(d, dict) and d.get("kind") == "financials" for d in (c.get("data") or ()))
            )
            assert "source" not in fin_est_req  # plan.source="yfinance" NOT leaked onto financials!
            expected_520d = (date(2024, 6, 3) - timedelta(days=RESEARCH_LOOKBACK_DAYS)).isoformat()
            assert fin_est_req["start"] == expected_520d

            # (b) With autoFillFinancials=True -> precheck returns autoFillFinancialRequests ->
            #     real market.fetch(billing="free") downloads all 130 -> FreezeService completes -> cached precheck passes!
            pc_auto = await precheck_object_run(sig_obj, {"autoFillFinancials": True}, services, None)
            auto_reqs = pc_auto.get("autoFillFinancialRequests") or []
            assert len(auto_reqs) >= 1
            await run_auto_fill_financials(ctx, auto_reqs)
            assert len(fetch_calls) >= 1
            assert all(fc.get("billing") == "free" for fc in fetch_calls)

            # Cached now -> normal precheck passes with 0s financials estimate!
            pc_cached = await precheck_object_run(sig_obj, {}, services, None)
            assert pc_cached["checked"] is True

            # Freeze succeeds completely from cache and produces finite pe_ttm for all 130 symbols
            frozen = await freezer.freeze_bars(
                symbols=syms[:5],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-07",
                extras=["financials", "shares", "corporate_actions"],
                filing_date_mode="strict",
                cache_only=True,
                export=False,
            )
            panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen["freezeId"])
            assert np.all(np.isfinite(panel.fields["pe_ttm"]))

            # (c) 1:1 Window Parity: 520d lookback + BaoStock 5-quarter warmup + shares includePrior=True
            fin_read = next(c for c in research_calls if c.get("data") == "financials")
            sh_read = next(c for c in research_calls if c.get("data") == "shares")
            act_read = next(c for c in research_calls if c.get("data") == "actions")
            assert fin_read["start"] == expected_520d
            assert sh_read["start"] == expected_520d
            assert sh_read["includePrior"] is True
            assert act_read["start"] == expected_520d

            # Verify BaoStock 5-quarter warmup matches between research_parts and Market.estimate_fetch!
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG", listed_from="2015-01-01")
            cn_rec = market.identity.record(cn_id)
            assert cn_rec is not None
            bs_entry = market.registry.entries["baostock"]
            start_520_ns = _utc_ns(expected_520d)
            end_ns = _utc_ns("2024-06-08")
            bs_parts = bs_entry.source.research_parts(
                "baostock", Target(cn_rec, "CN", "600519.SH", None), "financials", start_520_ns, end_ns
            )
            assert bs_parts is not None and bs_parts[0] == "2021Q3"  # 2022Q4 minus 5 warmup quarters!
            cn_est = market.research.estimate_item(
                cn_rec, "financials", start_520_ns, end_ns, "production", pit_mode="strict", source="baostock"
            )
            assert cn_est is not None and cn_est["missing"] is True
            assert cn_est["requests"] == len(bs_parts) * 5

            # Verify shares includePrior=True carries forward a share row recorded > 520d before start
            # into the frozen shares extra & non-financials panel.shares, while PIT valuation (market_cap)
            # expires 3-year-old stale quarterly shares to NaN with exact Market Screener parity!
            prior_id = _register_equity(market, "US", "PRIORSH", "Prior Shares Co", "USD", "XNYS")
            _write_daily_bars(market, prior_id, "XNYS", [(d, 100.0) for d in us_days])
            _write_financials_doc(
                market, prior_id, "sec",
                _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="USD"),
                functional_currency="USD",
            )
            # Share observation on 2021-06-01 (3 full years before 2024-06-03, well outside 520d!)
            _write_shares_doc(market, prior_id, "sec", [
                {"date": str(_utc_ns("2021-06-01")), "shares": "2000000000", "kind": "total", "knownAt": str(_utc_ns("2021-06-01"))},
            ])
            market.merged.ensure_synced()
            prior_frozen = await freezer.freeze_bars(
                symbols=["US:PRIORSH"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-07",
                extras=["financials", "shares", "corporate_actions"],
                filing_date_mode="strict",
                cache_only=True,
                export=False,
            )
            prior_sh_tbl = fstore.read_extra_table(prior_frozen["freezeId"], "shares")
            assert prior_sh_tbl is not None and prior_sh_tbl.num_rows == 1
            prior_panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), prior_frozen["freezeId"])
            assert prior_panel.shares is not None
            assert math.isclose(float(prior_panel.shares[0, 0]), 2_000_000_000.0, rel_tol=1e-12)
            assert math.isnan(float(prior_panel.fields["market_cap"][0, 0]))
            _assert_37_metric_parity(market, prior_panel, ("2024-06-03",), pit_mode="strict")
        finally:
            await market.close()

    _run(scenario())


# ── 4. Split-Day Same-Day Boundary Parity (Zero 10x Double-Multiply) ────────


def test_split_day_same_day_boundary_parity_no_double_multiply(tmp_path: Path):
    """Yahoo 00:00Z post-split shares on split day vs NY midnight (04:00Z) split exDate:
    both Market Screener and Quant compare by exchange-local trading date (zero 10x double-multiply)."""
    us_days = ["2024-06-06", "2024-06-07", "2024-06-10", "2024-06-11", "2024-06-12"]

    async def scenario():
        market = Market(None, tmp_path / "market_splitday", sources=[])
        await market.start(load_catalogs=False)
        try:
            iid = _register_equity(market, "US", "SPLITDAY", "Split Day Co", "USD", "XNYS")
            _write_daily_bars(
                market, iid, "XNYS",
                [(d, 1200.0 if d < "2024-06-10" else 120.0) for d in us_days],
            )
            _write_financials_doc(
                market, iid, "sec",
                _std_29_rows(period_end_ns=_utc_ns("2024-04-28"), known_at_ns=_utc_ns("2024-05-29"), currency="USD", scale=0.5),
                functional_currency="USD",
            )
            # Pre-split row + SAME-DAY post-split row stamped at 00:00Z (4h before NY midnight 04:00Z!)
            _write_shares_doc(market, iid, "sec", [
                {"date": str(_utc_ns("2024-04-28", 0, 0)), "shares": "2460000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-29", 0, 0))},
                {"date": str(_utc_ns("2024-06-10", 0, 0)), "shares": "24600000000", "kind": "total", "knownAt": str(_utc_ns("2024-06-10", 0, 0))},
            ])
            # Split exDate at NY midnight (2024-06-10T04:00:00Z)
            _write_actions_doc(market, iid, [
                {"exDate": str(_local_midnight_ns("2024-06-10", "XNYS")), "kind": "split", "ratio": "10.0", "knownAt": str(_local_midnight_ns("2024-05-22", "XNYS"))},
            ])
            market.merged.rebuild()

            ctx = _MarketBridgeCtx(market)
            fstore = DataFreezeStore(tmp_path / "quant_splitday")
            freezer = FreezeService(ctx, fstore, None)
            frozen = await freezer.freeze_bars(
                symbols=["US:SPLITDAY"],
                timeframe="1d",
                start="2024-06-06",
                end="2024-06-12",
                extras=["financials", "shares", "corporate_actions"],
                filing_date_mode="strict",
                cache_only=True,
                export=False,
            )
            panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen["freezeId"])
            _assert_37_metric_parity(market, panel, ("2024-06-07", "2024-06-10", "2024-06-11"), pit_mode="strict")

            expected_mcap = 1200.0 * 2_460_000_000.0  # 2.952e12 on BOTH pre-split & split day!
            date_strs = [ts.strftime("%Y-%m-%d") for ts in panel.dates]
            for d_check in ("2024-06-07", "2024-06-10", "2024-06-11"):
                idx = date_strs.index(d_check)
                assert math.isclose(float(panel.fields["market_cap"][idx, 0]), expected_mcap, rel_tol=1e-12)

            # Also verify FundamentalsCursor agrees on split day
            _, info = fstore.read_bars(frozen["freezeId"])
            ds = load_fundamentals_from_freeze(fstore, frozen["freezeId"], info)
            assert ds is not None
            cur = FundamentalsCursor(ds)
            idx_10 = date_strs.index("2024-06-10")
            cutoff_10 = int(panel.bar_closes[idx_10, 0]) * 1_000_000
            assert math.isclose(cur.get("US:SPLITDAY", "market_cap", cutoff_10, 120.0), expected_mcap, rel_tol=1e-12)
        finally:
            await market.close()

    _run(scenario())


# ── 5. Non-ADR Cross-Currency Parity & Single-Currency CN $pe_ttm + $size ──


def test_non_adr_cross_currency_valuation_parity_and_single_ccy_cn_size_fx(tmp_path: Path):
    """Exact 8-dynamic-valuation parity for non-ADR cross-currency issuer (EUR report, USD trade,
    time-varying EURUSD FX, ``adr_guard=False``) + single-currency CN ``$pe_ttm + $size`` FX retention
    + layered optional reporting FX vs mandatory trading FX."""
    us_days = [
        "2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07",
        "2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14",
    ]
    cn_days = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07"]
    fx_days = [(date(2024, 5, 1) + timedelta(days=i)).isoformat() for i in range(50)]

    async def scenario():
        market = Market(None, tmp_path / "market_fx_parity", sources=[])
        await market.start(load_catalogs=False)
        try:
            eur_id = _register_equity(market, "US", "EURCORP", "Euro Reporter USD Trade", "USD", "XNYS")
            eur_fb_id = _register_equity(market, "US", "EURFB", "Euro Reporter Div Fallback", "USD", "XNYS")
            obs_id = _register_equity(market, "US", "OBSCURE", "Obscure Ccy Corp", "USD", "XNYS")
            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            cn1_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            cn2_id = _register_equity(market, "CN", "000001.SZ", "PingAn", "CNY", "XSHE")
            eurusd_id = _register_fx(market, "EURUSD", "USD")
            usdcny_id = _register_fx(market, "USDCNY", "CNY")

            # Time-varying EURUSD: 1.08 through 2024-06-07, then 1.10 from 2024-06-08 onward
            _write_daily_bars(
                market, eurusd_id, "24_7",
                [(d, 1.08 if d <= "2024-06-07" else 1.10) for d in fx_days],
                session_scope="continuous",
            )
            _write_daily_bars(market, usdcny_id, "24_7", [(d, 7.20) for d in fx_days], session_scope="continuous")

            _write_daily_bars(market, eur_id, "XNYS", [(d, 100.0) for d in us_days])
            _write_daily_bars(market, eur_fb_id, "XNYS", [(d, 100.0) for d in us_days])
            _write_daily_bars(market, obs_id, "XNYS", [(d, 50.0) for d in us_days])
            _write_daily_bars(market, aapl_id, "XNYS", [(d, 200.0) for d in us_days])
            _write_daily_bars(market, cn1_id, "XSHG", [(d, 1600.0) for d in cn_days])
            _write_daily_bars(market, cn2_id, "XSHE", [(d, 11.0) for d in cn_days])

            # Non-ADR cross-currency: reports EUR, trades USD, adr_guard=False!
            _write_financials_doc(
                market, eur_id, "sec",
                _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="EUR", scale=0.1),
                adr_guard=False,
                functional_currency="EUR",
            )
            _write_shares_doc(market, eur_id, "sec", [
                {"date": str(_utc_ns("2024-03-31")), "shares": "1000000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
            ])
            # Cash dividend in EUR -> converted to USD via EURUSD FX!
            _write_actions_doc(market, eur_id, [
                {"exDate": str(_local_midnight_ns("2024-05-15", "XNYS")), "kind": "cash_dividend", "amount": "2.0", "currency": "EUR", "knownAt": str(_local_midnight_ns("2024-05-01", "XNYS"))},
            ])

            _write_financials_doc(
                market, eur_fb_id, "sec",
                _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="EUR", scale=0.1),
                adr_guard=False,
                functional_currency="EUR",
            )
            _write_shares_doc(market, eur_fb_id, "sec", [
                {"date": str(_utc_ns("2024-03-31")), "shares": "1000000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
            ])

            _write_financials_doc(
                market, aapl_id, "sec",
                _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="USD"),
                functional_currency="USD",
            )
            _write_shares_doc(market, aapl_id, "sec", [
                {"date": str(_utc_ns("2024-03-31")), "shares": "15500000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
            ])

            # OBSCURE reports ZZZ (no FX:ZZZUSD stored anywhere)
            _write_financials_doc(
                market, obs_id, "sec",
                _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="ZZZ"),
                functional_currency="ZZZ",
            )
            _write_shares_doc(market, obs_id, "sec", [
                {"date": str(_utc_ns("2024-03-31")), "shares": "100000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
            ])

            for cid, sh in ((cn1_id, "1256197800"), (cn2_id, "19405918198")):
                _write_financials_doc(
                    market, cid, "baostock",
                    _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-04-27"), currency="CNY"),
                    functional_currency="CNY",
                )
                _write_shares_doc(market, cid, "baostock", [
                    {"date": str(_utc_ns("2024-03-31")), "shares": sh, "kind": "total", "knownAt": str(_utc_ns("2024-04-27"))},
                ])

            market.merged.rebuild()
            ctx = _MarketBridgeCtx(market)
            fstore = DataFreezeStore(tmp_path / "quant_fx_parity")
            freezer = FreezeService(ctx, fstore, None)

            # Part A: Non-ADR cross-currency exact 37-metric parity across both FX regimes (1.08 & 1.10)!
            frozen_eur = await freezer.freeze_bars(
                symbols=["US:EURCORP", "US:EURFB", "US:AAPL", "US:OBSCURE"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-14",
                extras=["financials", "shares", "corporate_actions"],
                cache_only=True,
                export=False,
            )
            panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen_eur["freezeId"])
            _assert_37_metric_parity(market, panel, ("2024-06-05", "2024-06-12"), pit_mode="strict")

            date_strs = [ts.strftime("%Y-%m-%d") for ts in panel.dates]
            col_pos = {inst["instrumentId"]: i for i, inst in enumerate(panel.info["instruments"])}
            eur_j, fb_j, obs_j = col_pos[eur_id], col_pos[eur_fb_id], col_pos[obs_id]

            # Hand-verify exact cross-currency formulas on 2024-06-05 (fx=1.08) and 2024-06-12 (fx=1.10)
            mcap_usd = 100.0 * 1e9  # 100B USD
            for day_s, fx_r in (("2024-06-05", 1.08), ("2024-06-12", 1.10)):
                ti = date_strs.index(day_s)
                assert math.isclose(panel.fields["market_cap"][ti, eur_j], mcap_usd, rel_tol=1e-12)
                assert math.isclose(panel.fields["pe_ttm"][ti, eur_j], mcap_usd / (10e9 * fx_r), rel_tol=1e-12)
                assert math.isclose(panel.fields["pb_mrq"][ti, eur_j], mcap_usd / (7e9 * fx_r), rel_tol=1e-12)
                assert math.isclose(panel.fields["ps_ttm"][ti, eur_j], mcap_usd / (40e9 * fx_r), rel_tol=1e-12)
                assert math.isclose(panel.fields["pcf_ttm"][ti, eur_j], mcap_usd / (11.5e9 * fx_r), rel_tol=1e-12)
                assert math.isclose(panel.fields["ev_ebitda"][ti, eur_j], (mcap_usd + 4.5e9 * fx_r) / (13.5e9 * fx_r), rel_tol=1e-12)
                assert math.isclose(panel.fields["fcf_yield"][ti, eur_j], (10.2e9 * fx_r) / mcap_usd, rel_tol=1e-12)
                assert math.isclose(panel.fields["dividend_yield"][ti, eur_j], (2.0 * fx_r) / 100.0, rel_tol=1e-12)
                assert math.isclose(panel.fields["dividend_yield"][ti, fb_j], (1.5e9 * fx_r) / mcap_usd, rel_tol=1e-12)

            # Verify OBSCURE missing optional reporting FX ZZZ degrades ONLY OBSCURE's #31-#37
            assert panel.info.get("missingReportingFx") == ["ZZZ"]
            assert math.isfinite(panel.fields["market_cap"][-1, obs_j])
            for m in ("pe_ttm", "pb_mrq", "ps_ttm", "pcf_ttm", "ev_ebitda", "fcf_yield", "dividend_yield"):
                assert math.isnan(panel.fields[m][-1, obs_j])

            # Part B: Single-currency CN `$pe_ttm + $size` MUST preserve mandatory USD FX (FX:CNY_USD)!
            extras_cn_size = _collect_signal_extras(
                {}, {"mode": "formula", "formula": "CSRank(-$pe_ttm) + CSRank($size)"}, {}
            )
            assert {"financials", "shares", "corporate_actions", "fx"}.issubset(set(extras_cn_size))
            frozen_cn_size = await freezer.freeze_bars(
                symbols=["CN:600519.SH", "CN:000001.SZ"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-07",
                extras=extras_cn_size,
                cache_only=True,
                export=False,
            )
            fx_saved = fstore.read_extra(frozen_cn_size["freezeId"], "fx")
            assert fx_saved is not None
            assert "FX:CNY_USD" in (fx_saved.get("byInstrument") or {})

            # Single-currency CN `$pe_ttm` alone does NOT require FX!
            extras_cn_pe_only = _collect_signal_extras(
                {}, {"mode": "formula", "formula": "CSRank(-$pe_ttm)"}, {}
            )
            assert "fx" not in extras_cn_pe_only

            # Part C: Mandatory multi-currency trading FX missing (US USD + CN CNY without USDCNY) -> raises no_data
            market2 = Market(None, tmp_path / "market_no_fx", sources=[])
            await market2.start(load_catalogs=False)
            try:
                u_id = _register_equity(market2, "US", "AAPL", "Apple", "USD", "XNYS")
                c_id = _register_equity(market2, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
                _write_daily_bars(market2, u_id, "XNYS", [(d, 200.0) for d in cn_days])
                _write_daily_bars(market2, c_id, "XSHG", [(d, 1600.0) for d in cn_days])
                # Single-currency CN `$pe_ttm` succeeds with ZERO FX in Market!
                _write_financials_doc(
                    market2, c_id, "baostock",
                    _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-04-27"), currency="CNY"),
                    functional_currency="CNY",
                )
                _write_shares_doc(market2, c_id, "baostock", [
                    {"date": str(_utc_ns("2024-03-31")), "shares": "1256197800", "kind": "total", "knownAt": str(_utc_ns("2024-04-27"))},
                ])
                market2.merged.rebuild()
                f2 = FreezeService(_MarketBridgeCtx(market2), DataFreezeStore(tmp_path / "q_no_fx"), None)
                ok_cn = await f2.freeze_bars(
                    symbols=["CN:600519.SH"],
                    timeframe="1d",
                    start="2024-06-03",
                    end="2024-06-07",
                    extras=extras_cn_pe_only,
                    cache_only=True,
                    export=False,
                )
                assert ok_cn["freezeId"]
                # Mixed US+CN with mandatory trading FX missing raises no_data!
                with pytest.raises(ContractError) as err_fx:
                    await f2.freeze_bars(
                        symbols=["US:AAPL", "CN:600519.SH"],
                        timeframe="1d",
                        start="2024-06-03",
                        end="2024-06-07",
                        extras=["fx"],
                        cache_only=True,
                        export=False,
                    )
                assert err_fx.value.code == "no_data"
            finally:
                await market2.close()
        finally:
            await market.close()

    _run(scenario())


# ── 6. Pure-Financials Decoupling & Retroactive Split eps_yoy Recomputation ─


def test_pure_financials_decoupling_and_eps_yoy_retroactive_split_recompute(tmp_path: Path):
    """Pure stored ``$roe_ttm`` skips ``shares`` & ``actions``; ``$eps_yoy`` attaches ``actions``
    (not ``shares``) and automatically recomputes split-adjusted ``eps_yoy`` when splits arrive later."""
    # 1) Pure-financials decoupling checks
    roe_extras = _collect_signal_extras({}, {"mode": "formula", "formula": "CSRank($roe_ttm)"}, {})
    assert roe_extras == ["financials"]

    eps_extras = _collect_signal_extras({}, {"mode": "formula", "formula": "CSRank($eps_yoy)"}, {})
    assert eps_extras == ["corporate_actions", "financials"]

    plan_roe = build_run_data_plan(
        data_cfg={"symbols": ["US:SPLITCO"], "timeframe": "1d", "start": "2024-06-03", "end": "2024-06-07", "extras": roe_extras},
        run_cfg={},
        object_kind="signal",
    )
    roe_specs = required_market_specs(plan_roe)
    roe_kinds = {s["kind"] for req in roe_specs for s in req["data"]}
    assert "financials" in roe_kinds
    assert "shares" not in roe_kinds
    assert "actions" not in roe_kinds

    # 2) Retroactive split recomputation: financials written FIRST (before 4:1 split exists),
    #    then split committed -> eps_yoy automatically flips from -0.70 to +0.20 in Market & Quant!
    sec_split_facts = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {"start": "2023-01-01", "end": "2023-03-31", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "s23q1", "val": 100e6},
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "s24q1", "val": 120e6},
                        ]
                    }
                },
                "EarningsPerShareDiluted": {
                    "units": {
                        "USD/shares": [
                            # Pre-split 2023Q1 EPS = $2.00; post-4:1-split 2024Q1 EPS = $0.60
                            {"start": "2023-01-01", "end": "2023-03-31", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "s23q1", "val": 2.00},
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "s24q1", "val": 0.60},
                        ]
                    }
                },
                "Assets": {
                    "units": {
                        "USD": [
                            {"end": "2023-03-31", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "s23q1", "val": 500e6},
                            {"end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "s24q1", "val": 550e6},
                        ]
                    }
                },
            }
        }
    }
    us_days = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07"]

    async def scenario():
        market = Market(None, tmp_path / "market_retro_split", sources=[])
        await market.start(load_catalogs=False)
        try:
            iid = _register_equity(market, "US", "SPLITCO", "Split Co", "USD", "XNYS")
            _write_daily_bars(market, iid, "XNYS", [(d, 50.0) for d in us_days])

            # Step 1: Parse & commit SEC financials BEFORE any split action exists!
            payload = parse_company_facts(sec_split_facts, splits=[])
            assert payload.meta.get("epsQuarterBase")
            _write_financials_doc(
                market,
                iid,
                "sec",
                payload.rows,
                functional_currency="USD",
                eps_quarter_base=payload.meta["epsQuarterBase"],
            )
            market.merged.rebuild()

            rec = market.identity.record(iid)
            assert rec is not None
            before_vals = evaluate_screener_fundamentals(
                market.screener, [rec], np.asarray([50.0]), {"eps_yoy"}, _utc_ns("2024-06-07", 20, 0), pit_mode="strict"
            )
            assert math.isclose(float(before_vals["eps_yoy"][0]), -0.70, rel_tol=1e-9)

            # Verify $roe_ttm freeze makes ZERO shares/actions calls
            roe_calls: list[dict[str, Any]] = []
            ctx_roe = _MarketBridgeCtx(market, record_research_calls=roe_calls)
            fstore = DataFreezeStore(tmp_path / "quant_retro_split")
            freezer_roe = FreezeService(ctx_roe, fstore, None)
            await freezer_roe.freeze_bars(
                symbols=["US:SPLITCO"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-07",
                extras=roe_extras,
                cache_only=True,
                export=False,
            )
            roe_called = {c["data"] for c in roe_calls}
            assert "financials" in roe_called
            assert "shares" not in roe_called
            assert "actions" not in roe_called

            # Step 2: Now commit the 4:1 split on 2024-02-01 (WITHOUT re-fetching financials!)
            _write_actions_doc(market, iid, [
                {"exDate": str(_local_midnight_ns("2024-02-01", "XNYS")), "kind": "split", "ratio": "4.0", "knownAt": str(_local_midnight_ns("2024-01-15", "XNYS"))},
            ])
            market.merged.ensure_synced()

            # Step 3: Both Market Screener AND Quant SignalPanel automatically observe recomputed +0.20!
            after_vals = evaluate_screener_fundamentals(
                market.screener, [rec], np.asarray([50.0]), {"eps_yoy"}, _utc_ns("2024-06-07", 20, 0), pit_mode="strict"
            )
            assert math.isclose(float(after_vals["eps_yoy"][0]), 0.20, rel_tol=1e-9)

            eps_calls: list[dict[str, Any]] = []
            freezer_eps = FreezeService(_MarketBridgeCtx(market, record_research_calls=eps_calls), fstore, None)
            frozen_eps = await freezer_eps.freeze_bars(
                symbols=["US:SPLITCO"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-07",
                extras=eps_extras,
                cache_only=True,
                export=False,
            )
            eps_called = {c["data"] for c in eps_calls}
            assert {"financials", "actions"}.issubset(eps_called)
            assert "shares" not in eps_called
            panel_eps = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen_eps["freezeId"])
            assert math.isclose(float(panel_eps.fields["eps_yoy"][-1, 0]), 0.20, rel_tol=1e-9)
        finally:
            await market.close()

    _run(scenario())


# ── 7. Classic 37-Metric Parity Edge Cases (Restatement, Stale, CN, Div) ────


def _populate_edge_case_market(market: Market) -> dict[str, str]:
    us_days = [
        "2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07",
        "2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14",
    ]
    cn_days = [
        "2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07",
        "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14",
    ]
    fx_days = [(date(2024, 5, 1) + timedelta(days=i)).isoformat() for i in range(50)]

    ids = {
        "AAPL": _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS"),
        "NODIVACT": _register_equity(market, "US", "NODIVACT", "No Div Actions", "USD", "XNYS"),
        "OLDDIV": _register_equity(market, "US", "OLDDIV", "Old Div Only", "USD", "XNYS"),
        "DIVSPLIT": _register_equity(market, "US", "DIVSPLIT", "Div Before Split", "USD", "XNYS"),
        "RESTATE": _register_equity(market, "US", "RESTATE", "Restated Co", "USD", "XNYS"),
        "STALEQ": _register_equity(market, "US", "STALEQ", "Stale Quarterly", "USD", "XNYS"),
        "STALEA": _register_equity(market, "US", "STALEA", "Stale Annual", "USD", "XNYS"),
        "MOUTAI": _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG"),
        "PINGAN": _register_equity(market, "CN", "000001.SZ", "PingAn", "CNY", "XSHE"),
        "USDCNY": _register_fx(market, "USDCNY", "CNY"),
    }
    _write_daily_bars(market, ids["USDCNY"], "24_7", [(d, 7.20) for d in fx_days], session_scope="continuous")

    _write_daily_bars(market, ids["AAPL"], "XNYS", [(d, 200.0 + i) for i, d in enumerate(us_days)])
    _write_financials_doc(
        market, ids["AAPL"], "sec",
        _std_29_rows(
            period_end_ns=_utc_ns("2024-03-31"),
            known_at_ns=_utc_ns("2024-05-03", 23, 59),
            currency="USD",
            extra_raw=[
                {
                    "metric": "raw:sec:us-gaap:DeferredRevenue",
                    "periodEnd": str(_utc_ns("2024-03-31")),
                    "periodKind": "MRQ",
                    "value": "8420000000.0",
                    "unit": "currency",
                    "currency": "USD",
                    "knownAt": str(_utc_ns("2024-05-03", 23, 59)),
                    "revision": 0,
                    "scope": "raw",
                },
                {
                    "metric": "raw:sec:us-gaap:OtherHiddenTag",
                    "periodEnd": str(_utc_ns("2024-03-31")),
                    "periodKind": "MRQ",
                    "value": "123456.0",
                    "unit": "currency",
                    "currency": "USD",
                    "knownAt": str(_utc_ns("2024-05-03", 23, 59)),
                    "revision": 0,
                    "scope": "raw",
                },
            ],
        ),
        functional_currency="USD",
    )
    _write_shares_doc(market, ids["AAPL"], "sec", [
        {"date": str(_utc_ns("2024-03-31")), "shares": "15500000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-03", 23, 59))},
    ])

    _write_daily_bars(market, ids["NODIVACT"], "XNYS", [(d, 100.0) for d in us_days])
    _write_financials_doc(
        market, ids["NODIVACT"], "sec",
        _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="USD", scale=0.1),
        functional_currency="USD",
    )
    _write_shares_doc(market, ids["NODIVACT"], "sec", [
        {"date": str(_utc_ns("2024-03-31")), "shares": "500000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
    ])

    _write_daily_bars(market, ids["OLDDIV"], "XNYS", [(d, 100.0) for d in us_days])
    _write_financials_doc(
        market, ids["OLDDIV"], "sec",
        _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="USD", scale=0.1),
        functional_currency="USD",
    )
    _write_shares_doc(market, ids["OLDDIV"], "sec", [
        {"date": str(_utc_ns("2024-03-31")), "shares": "500000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
    ])
    _write_actions_doc(market, ids["OLDDIV"], [
        {"exDate": str(_local_midnight_ns("2022-03-15", "XNYS")), "kind": "cash_dividend", "amount": "1.00", "currency": "USD", "knownAt": str(_local_midnight_ns("2022-03-01", "XNYS"))},
    ])

    _write_daily_bars(market, ids["DIVSPLIT"], "XNYS", [(d, 50.0) for d in us_days])
    _write_financials_doc(
        market, ids["DIVSPLIT"], "sec",
        _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01"), currency="USD", scale=0.1),
        functional_currency="USD",
    )
    _write_shares_doc(market, ids["DIVSPLIT"], "sec", [
        {"date": str(_utc_ns("2024-03-31")), "shares": "200000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
    ])
    _write_actions_doc(market, ids["DIVSPLIT"], [
        {"exDate": str(_local_midnight_ns("2024-03-01", "XNYS")), "kind": "cash_dividend", "amount": "2.00", "currency": "USD", "knownAt": str(_local_midnight_ns("2024-02-15", "XNYS"))},
        {"exDate": str(_local_midnight_ns("2024-05-01", "XNYS")), "kind": "split", "ratio": "2.0", "knownAt": str(_local_midnight_ns("2024-04-15", "XNYS"))},
    ])

    _write_daily_bars(market, ids["RESTATE"], "XNYS", [(d, 150.0) for d in us_days])
    _write_financials_doc(
        market, ids["RESTATE"], "sec",
        _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-05-01", 23, 59), currency="USD", revision=0, overrides={"net_income_ttm": 100e9})
        + _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-06-06", 12, 0), currency="USD", revision=1, overrides={"net_income_ttm": 120e9}),
        functional_currency="USD",
    )
    _write_shares_doc(market, ids["RESTATE"], "sec", [
        {"date": str(_utc_ns("2024-03-31")), "shares": "1000000000", "kind": "total", "knownAt": str(_utc_ns("2024-05-01"))},
    ])

    _write_daily_bars(market, ids["STALEQ"], "XNYS", [(d, 60.0) for d in us_days])
    _write_financials_doc(
        market, ids["STALEQ"], "sec",
        _std_29_rows(period_end_ns=_utc_ns("2023-11-01"), known_at_ns=_utc_ns("2023-11-28", 21, 0), currency="USD", scale=0.05),
        cadence="quarterly",
        functional_currency="USD",
    )
    _write_shares_doc(market, ids["STALEQ"], "sec", [
        {"date": str(_utc_ns("2023-11-01")), "shares": "100000000", "kind": "total", "knownAt": str(_utc_ns("2023-11-28"))},
    ])

    _write_daily_bars(market, ids["STALEA"], "XNYS", [(d, 70.0) for d in us_days])
    _write_financials_doc(
        market, ids["STALEA"], "sec",
        _std_29_rows(period_end_ns=_utc_ns("2023-03-31"), known_at_ns=_utc_ns("2023-05-07", 21, 0), currency="USD", scale=0.05),
        cadence="annual",
        functional_currency="USD",
    )
    _write_shares_doc(market, ids["STALEA"], "sec", [
        {"date": str(_utc_ns("2023-03-31")), "shares": "100000000", "kind": "total", "knownAt": str(_utc_ns("2023-05-07"))},
    ])

    _write_daily_bars(market, ids["MOUTAI"], "XSHG", [(d, 1600.0) for d in cn_days])
    _write_financials_doc(
        market, ids["MOUTAI"], "baostock",
        _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-04-27", 15, 59), currency="CNY", overrides={"roe_ttm": 0.30}),
        filing_date_mode="strict",
        functional_currency="CNY",
    )
    _write_financials_doc(
        market, ids["MOUTAI"], "eastmoney",
        _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-04-30", 15, 59), currency="CNY", overrides={"roe_ttm": 0.33}),
        filing_date_mode="statutory_lag",
        functional_currency="CNY",
    )
    _write_shares_doc(market, ids["MOUTAI"], "baostock", [
        {"date": str(_utc_ns("2024-03-31")), "shares": "1256197800", "kind": "total", "knownAt": str(_utc_ns("2024-04-27"))},
    ], filing_date_mode="strict")

    _write_daily_bars(market, ids["PINGAN"], "XSHE", [(d, 11.0) for d in cn_days])
    _write_financials_doc(
        market, ids["PINGAN"], "eastmoney",
        _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-04-30", 15, 59), currency="CNY", scale=0.2, overrides={"roe_ttm": 0.11}),
        filing_date_mode="statutory_lag",
        functional_currency="CNY",
    )
    _write_shares_doc(market, ids["PINGAN"], "eastmoney", [
        {"date": str(_utc_ns("2024-03-31")), "shares": "19405918198", "kind": "total", "knownAt": str(_utc_ns("2024-04-30"))},
    ], filing_date_mode="statutory_lag")

    market.merged.rebuild()
    return ids


@pytest.mark.parametrize("pit_mode", ["strict", "statutory_lag"])
def test_37_metric_edge_cases_parity_restatement_stale_cn_and_dividends(tmp_path: Path, pit_mode: str):
    async def scenario():
        market = Market(None, tmp_path / "market_edges", sources=[])
        await market.start(load_catalogs=False)
        try:
            ids = _populate_edge_case_market(market)
            research_calls: list[dict[str, Any]] = []
            ctx = _MarketBridgeCtx(market, record_research_calls=research_calls)
            fstore = DataFreezeStore(tmp_path / "quant_edges")
            freezer = FreezeService(ctx, fstore, None)

            all_syms = [
                "US:AAPL", "US:NODIVACT", "US:OLDDIV", "US:DIVSPLIT", "US:RESTATE",
                "US:STALEQ", "US:STALEA", "CN:600519.SH", "CN:000001.SZ",
            ]
            frozen = await freezer.freeze_bars(
                symbols=all_syms,
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-14",
                extras=["financials", "shares", "corporate_actions", "fx"],
                filing_date_mode=pit_mode,
                cache_only=True,
                export=False,
            )
            fin_calls = [c for c in research_calls if c.get("data") == "financials"]
            assert len(fin_calls) == 1
            assert fin_calls[0]["format"] == "file"
            assert fin_calls[0]["scope"] == "standard"
            assert fin_calls[0]["pitMode"] == pit_mode
            assert fin_calls[0]["includeRevisions"] is True

            panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen["freezeId"])
            assert panel.fundamentals_meta is not None
            if pit_mode == "strict":
                assert panel.fundamentals_meta["statutoryLagUsed"] is False
            else:
                assert panel.fundamentals_meta["statutoryLagUsed"] is True
                assert "eastmoney" in panel.fundamentals_meta["statutoryLagSources"]

            _assert_37_metric_parity(market, panel, ("2024-06-04", "2024-06-07", "2024-06-10", "2024-06-11"), pit_mode=pit_mode)

            date_strs = [ts.strftime("%Y-%m-%d") for ts in panel.dates]
            col_pos = {inst["instrumentId"]: i for i, inst in enumerate(panel.info["instruments"])}
            t_04, t_07, t_10, t_11 = (date_strs.index(d) for d in ("2024-06-04", "2024-06-07", "2024-06-10", "2024-06-11"))

            # Dividend yield edge cases
            assert math.isclose(panel.fields["dividend_yield"][t_10, col_pos[ids["NODIVACT"]]], 1.5e9 / (100.0 * 5e8), rel_tol=1e-12)
            assert panel.fields["dividend_yield"][t_10, col_pos[ids["OLDDIV"]]] == 0.0
            assert math.isclose(panel.fields["dividend_yield"][t_10, col_pos[ids["DIVSPLIT"]]], (2.0 / 2.0) / 50.0, rel_tol=1e-12)
            # Restatement before vs after 2024-06-06
            assert math.isclose(panel.fields["net_income_ttm"][t_04, col_pos[ids["RESTATE"]]], 100e9, rel_tol=1e-12)
            assert math.isclose(panel.fields["net_income_ttm"][t_07, col_pos[ids["RESTATE"]]], 120e9, rel_tol=1e-12)
            # Exact stale decay boundaries (195/196d quarterly, 400/401d annual)
            assert math.isfinite(panel.fields["roe_ttm"][t_10, col_pos[ids["STALEQ"]]])
            assert math.isnan(panel.fields["roe_ttm"][t_11, col_pos[ids["STALEQ"]]])
            assert math.isfinite(panel.fields["roe_ttm"][t_10, col_pos[ids["STALEA"]]])
            assert math.isnan(panel.fields["roe_ttm"][t_11, col_pos[ids["STALEA"]]])
            # CN multi-source strict vs statutory_lag
            if pit_mode == "strict":
                assert math.isclose(panel.fields["roe_ttm"][t_11, col_pos[ids["MOUTAI"]]], 0.30, rel_tol=1e-12)
                assert math.isnan(panel.fields["roe_ttm"][t_11, col_pos[ids["PINGAN"]]])
            else:
                assert math.isclose(panel.fields["roe_ttm"][t_11, col_pos[ids["MOUTAI"]]], 0.33, rel_tol=1e-12)
                assert math.isclose(panel.fields["roe_ttm"][t_11, col_pos[ids["PINGAN"]]], 0.11, rel_tol=1e-12)
        finally:
            await market.close()

    _run(scenario())


# ── 8. Full RunController.start (Signal Code, Strategy Stale/Common, MP Sweep) ─


def test_full_run_controller_signal_code_strategy_stale_common_and_multiprocess_sweep(tmp_path: Path):
    """Real ``RunController.start`` through ``engine_worker.py`` subprocesses + real ``WorkspaceWorkerPool(max_workers=2)``.

    Verifies:
    1. Signal ``mode="code"`` with source in ``<run_id>/source/signal.py`` + helper ``fin_helpers.py``
       (only the helper touches ``data.fundamentals["pe_ttm"]``) auto-freezes fundamentals and yields
       non-empty finite scores in ``values.parquet``.
    2. Strategy ``prepare`` ignores ``common/`` files referencing ``ctx.fundamentals`` for unrelated strategies.
    3. Strategy querying stale fundamentals reports ``fundamentalsMeta["staleDecayedCount"] > 0``.
    4. Real multi-process ``WorkspaceWorkerPool(max_workers=2)`` sweep executes across 2 worker processes
       passing ``FundamentalsDataset`` via shared memory.
    """
    us_days = [s["date"] for s in market_calendars.sessions("XNYS", date(2024, 5, 1), date(2024, 6, 14))["sessions"]]

    async def scenario():
        market = Market(None, tmp_path / "market_rc", sources=[])
        await market.start(load_catalogs=False)
        ctx = _MarketBridgeCtx(market, tmp_path / "quant_rc", workspace_id="ws-rc")
        records = WorkRecords(ctx.data_dir)
        services = Services(ctx, records)
        try:
            # Populate 4 US stocks (3 fresh + 1 quarterly-stale expiring on 2024-06-11)
            for idx, (code, base_px, scale) in enumerate((
                ("AAPL", 200.0, 1.0),
                ("MSFT", 420.0, 0.9),
                ("GOOGL", 175.0, 0.8),
            )):
                iid = _register_equity(market, "US", code, code, "USD", "XNYS")
                _write_daily_bars(market, iid, "XNYS", [(d, base_px + i * (0.5 + idx * 0.2)) for i, d in enumerate(us_days)])
                _write_financials_doc(
                    market, iid, "sec",
                    _std_29_rows(period_end_ns=_utc_ns("2024-03-31"), known_at_ns=_utc_ns("2024-04-25"), currency="USD", scale=scale),
                    functional_currency="USD",
                )
                _write_shares_doc(market, iid, "sec", [
                    {"date": str(_utc_ns("2024-03-31")), "shares": str(int(10e9 + idx * 2e9)), "kind": "total", "knownAt": str(_utc_ns("2024-04-25"))},
                ])

            stale_id = _register_equity(market, "US", "STALEQ", "Stale Q", "USD", "XNYS")
            _write_daily_bars(market, stale_id, "XNYS", [(d, 60.0 + i * 0.1) for i, d in enumerate(us_days)])
            _write_financials_doc(
                market, stale_id, "sec",
                _std_29_rows(period_end_ns=_utc_ns("2023-11-01"), known_at_ns=_utc_ns("2023-11-28", 21, 0), currency="USD", scale=0.05),
                cadence="quarterly",
                functional_currency="USD",
            )
            _write_shares_doc(market, stale_id, "sec", [
                {"date": str(_utc_ns("2023-11-01")), "shares": "100000000", "kind": "total", "knownAt": str(_utc_ns("2023-11-28"))},
            ])
            market.merged.rebuild()

            jobs = services.run_store.jobs

            # Plant a ctx.fundamentals reference inside global common/ to verify Strategy never mis-scans it!
            common_root = jobs.common_root
            common_root.mkdir(parents=True, exist_ok=True)
            (common_root / "shared_fin_helper.py").write_text(
                "def shared_pe(ctx, sym):\n    return ctx.fundamentals.get(sym, 'pe_ttm')\n",
                encoding="utf-8",
            )

            # 1) Signal mode="code" with helper file inside <run_id>/source/
            sig_obj = services.store.create(
                {
                    "kind": "signal",
                    "mode": "code",
                    "name": "Code Fundamentals Signal",
                    "code": (
                        "from fin_helpers import value_score\n\n"
                        "def compute(data):\n"
                        "    return value_score(data)\n"
                    ),
                    "data": {
                        "symbols": ["US:AAPL", "US:MSFT", "US:GOOGL", "US:STALEQ"],
                        "timeframe": "1d",
                        "since": "2024-05-01",
                        "until": "2024-06-14",
                        "cacheOnly": True,
                        "filingDateMode": "strict",
                    },
                    "run": {"holding": 2, "delay": 1, "groups": 2, "minNames": 2},
                },
                workspace_id="ws-rc",
            )
            # Add helper module next to signal.py (ONLY this helper mentions data.fundamentals["pe_ttm"]!)
            (Path(sig_obj["directory"]) / "fin_helpers.py").write_text(
                "def value_score(data):\n    return -data.fundamentals['pe_ttm']\n",
                encoding="utf-8",
            )
            sig_summary = await jobs.start(SignalAdapter(), "single", {}, sig_obj, services, None)
            assert sig_summary["state"] == "completed"
            sig_run = services.run_store.get(sig_summary["runId"])
            sig_fid = sig_run["freezeId"]
            assert sig_fid is not None
            _, sig_info = services.freeze_store.read_bars(sig_fid)
            assert "financials" in (sig_info.get("extras") or {})
            sig_vals = pq.read_table(services.run_store.run_dir(sig_run["id"]) / "tables" / "values.parquet").to_pandas()
            assert len(sig_vals) > 0
            assert np.isfinite(sig_vals["value"]).any()

            # 2) Unrelated Strategy (does NOT touch ctx.fundamentals) MUST NOT scan common/ or freeze financials!
            plain_strat = services.store.create(
                {
                    "kind": "strategy",
                    "name": "Plain Strategy",
                    "code": (
                        "class PlainStrat:\n"
                        "    def on_bars(self, ctx, bars):\n"
                        "        if ctx.bar_index == 0:\n"
                        "            ctx.broker.buy('AAPL', 10)\n"
                    ),
                    "data": {
                        "symbols": ["US:AAPL"],
                        "timeframe": "1d",
                        "since": "2024-06-03",
                        "until": "2024-06-14",
                        "cacheOnly": True,
                    },
                    "run": {"capital": 100_000.0, "currency": "USD"},
                },
                workspace_id="ws-rc",
            )
            plain_summary = await jobs.start(StrategyAdapter(), "single", {}, plain_strat, services, None)
            assert plain_summary["state"] == "completed"
            plain_run = services.run_store.get(plain_summary["runId"])
            _, plain_info = services.freeze_store.read_bars(plain_run["freezeId"])
            assert "financials" not in (plain_info.get("extras") or {})

            # 3) Fundamentals Strategy querying STALEQ across expiry date reports staleDecayedCount > 0!
            stale_strat = services.store.create(
                {
                    "kind": "strategy",
                    "name": "Stale Decay Strategy",
                    "code": (
                        "import math\n"
                        "class StaleStrat:\n"
                        "    def on_bars(self, ctx, bars):\n"
                        "        roe = ctx.fundamentals.get('STALEQ', 'roe_ttm')\n"
                        "        pos = ctx.portfolio.position('STALEQ')\n"
                        "        if math.isfinite(roe) and roe > 0 and pos.qty == 0:\n"
                        "            ctx.broker.buy('STALEQ', 10)\n"
                        "        elif math.isnan(roe) and pos.qty > 0:\n"
                        "            ctx.broker.sell('STALEQ', pos.qty)\n"
                    ),
                    "data": {
                        "symbols": ["US:STALEQ"],
                        "timeframe": "1d",
                        "since": "2024-06-03",
                        "until": "2024-06-14",
                        "cacheOnly": True,
                        "filingDateMode": "strict",
                    },
                    "run": {"capital": 100_000.0, "currency": "USD"},
                },
                workspace_id="ws-rc",
            )
            stale_summary = await jobs.start(StrategyAdapter(), "single", {}, stale_strat, services, None)
            assert stale_summary["state"] == "completed"
            stale_run = services.run_store.get(stale_summary["runId"])
            report_doc = orjson.loads((services.run_store.run_dir(stale_run["id"]) / "report.json").read_bytes())
            settings_sec = (report_doc.get("sections") or {}).get("settings") or {}
            fin_meta = settings_sec.get("fundamentalsMeta") or {}
            assert int(fin_meta.get("staleDecayedCount") or 0) > 0

            # 4) Real multi-process WorkspaceWorkerPool(max_workers=2) parameter sweep!
            ds = _make_sample_fundamentals_dataset("US:AAPL")
            n = 90
            start_d = date(2024, 2, 1)
            open_ns = np.asarray(
                [((start_d + timedelta(days=i)).toordinal() - EPOCH_ORD) * DAY_NS + 14 * 3600 * NS for i in range(n)],
                dtype=np.int64,
            )
            close_ns = open_ns + 6 * 3600 * NS
            close = np.linspace(150.0, 268.0, n, dtype=np.float64)
            spec = InstrumentSpec(
                symbol="US:AAPL",
                instrument_id="US:AAPL",
                market="US",
                asset_class="equity",
                currency="USD",
                timezone="America/New_York",
                day_start="00:00",
                calendar_id="XNYS",
                min_qty=1.0,
                qty_step=1.0,
                price_tick=0.01,
            )
            md = build_market_data(
                specs=[spec],
                open_times_ns=open_ns,
                close_times_ns=close_ns,
                raw_open=close[:, None],
                raw_high=(close * 1.01)[:, None],
                raw_low=(close * 0.99)[:, None],
                raw_close=close[:, None],
                raw_volume=np.full((n, 1), 1_000_000.0, dtype=np.float64),
                fundamentals=ds,
            )
            cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="next_close")
            sweep_src = (
                "import math\n"
                "class MpSweepStrat:\n"
                "    def on_bars(self, ctx, bars):\n"
                "        pe = ctx.fundamentals.get('US:AAPL', 'pe_ttm')\n"
                "        pos = ctx.portfolio.position('US:AAPL')\n"
                "        pe_max = float(ctx.params['pe_max'])\n"
                "        if math.isfinite(pe) and pe < pe_max and pos.qty == 0:\n"
                "            ctx.broker.buy('US:AAPL', 10)\n"
                "        elif math.isfinite(pe) and pe >= pe_max and pos.qty > 0:\n"
                "            ctx.broker.sell('US:AAPL', pos.qty)\n"
            )
            mp_res = await run_sweep(
                md,
                [{"name": "pe_max", "values": [17.0, 20.0, 23.0, 26.0]}],
                cfg,
                source=sweep_src,
                max_workers=2,
            )
            assert len(mp_res["cells"]) == 4
            assert all(c["state"] == "completed" for c in mp_res["cells"])
            returns = [c["metrics"]["totalReturn"] for c in mp_res["cells"]]
            assert len(set(round(r, 8) for r in returns)) >= 2
            assert int(mp_res.get("workerPeakRssBytes") or 0) > 0
        finally:
            await services.close()
            records.close()
            await market.close()

    _run(scenario())


# ── 9. Strategy Bars / Tick / Walk-Forward, Notebook q.data & rawFinancials ──


class _FundamentalsBarStrategy(Strategy):
    def __init__(self, params: dict[str, Any] | None = None):
        self.params = dict(params or {})
        self.seen_pe: list[float] = []
        self.seen_raw: list[float] = []
        self.seen_missing_sym: list[float] = []
        self.seen_snapshot_keys: int = 0

    def on_bars(self, ctx, bars):
        sym = self.params.get("sym", "US:AAPL")
        pe_max = float(self.params.get("pe_max", 50.0))
        pe = ctx.fundamentals.get(sym, "pe_ttm")
        raw_v = ctx.fundamentals.raw(sym, "deferred_rev")
        self.seen_pe.append(pe)
        self.seen_raw.append(raw_v)
        self.seen_missing_sym.append(ctx.fundamentals.get("OKX:BTC/USDT", "pe_ttm"))
        if not self.seen_snapshot_keys:
            self.seen_snapshot_keys = len(ctx.fundamentals.snapshot(sym))
        pos = ctx.portfolio.position(sym)
        if math.isfinite(pe) and pe < pe_max and pos.qty == 0:
            ctx.broker.buy(sym, 10)
        elif math.isfinite(pe) and pe >= pe_max and pos.qty > 0:
            ctx.broker.sell(sym, pos.qty)


class _UnusedFundamentalsStrategy(Strategy):
    def __init__(self, params: dict[str, Any] | None = None):
        self.params = dict(params or {})
        self.view_was_created = False

    def on_bars(self, ctx, bars):
        if getattr(ctx, "_fundamentals", None) is not None:
            self.view_was_created = True


class _FundamentalsTickStrategy(Strategy):
    def __init__(self, params: dict[str, Any] | None = None):
        self.params = dict(params or {})
        self.pe_on_ticks: list[float] = []

    def on_tick(self, ctx, tick):
        self.pe_on_ticks.append(ctx.fundamentals.get(tick.symbol, "pe_ttm"))


def _make_sample_fundamentals_dataset(inst_id: str = "US:AAPL") -> FundamentalsDataset:
    import pyarrow as pa

    k_at = _utc_ns("2024-01-01", 0, 0)
    p_end = _utc_ns("2023-12-31", 0, 0)
    fin_tbl = pa.table({
        "instrumentId": [inst_id, inst_id, inst_id],
        "sourceId": ["sec", "sec", "sec"],
        "metric": ["net_income_ttm", "roe_ttm", "raw:sec:us-gaap:DeferredRevenue"],
        "periodEnd": [p_end, p_end, p_end],
        "periodKind": ["TTM", "TTM", "MRQ"],
        "value": [100e9, 0.35, 8.42e9],
        "unit": ["currency", "ratio", "currency"],
        "currency": ["USD", None, "USD"],
        "knownAt": [k_at, k_at, k_at],
        "revision": [0, 0, 0],
        "scope": ["standard", "standard", "raw"],
    })
    shares_tbl = pa.table({
        "instrumentId": [inst_id],
        "sourceId": ["sec"],
        "date": [p_end],
        "shares": [10e9],
        "kind": ["total"],
        "knownAt": [k_at],
    })
    info = {
        "instruments": [{
            "instrumentId": inst_id,
            "symbol": inst_id,
            "displaySymbol": "AAPL",
            "column": inst_id,
            "currency": "USD",
            "calendarId": "XNYS",
            "assetClass": "equity",
        }],
        "calendars": {"XNYS": {"timezone": "America/New_York", "dayStart": "00:00"}},
        "extras": {
            "financials": {
                "filingDateMode": "strict",
                "rawSpecs": [{"alias": "deferred_rev", "metric": "raw:sec:us-gaap:DeferredRevenue"}],
            }
        },
        "revisions": {
            inst_id: {"financials": {"sourceId": "sec", "filingDateMode": "strict", "reportingCadence": "quarterly"}}
        },
    }
    return build_fundamentals_dataset(financials_table=fin_tbl, info=info, shares_extra=shares_tbl)


def test_strategy_ctx_fundamentals_bars_tick_walk_forward_and_ast(tmp_path: Path):
    strat_dir = tmp_path / "strat_proj"
    strat_dir.mkdir()
    (strat_dir / "strategy.py").write_text(
        "from helpers import is_cheap\nclass S:\n    def on_bars(self, ctx, bars):\n        is_cheap(ctx, 'US:AAPL')\n",
        encoding="utf-8",
    )
    (strat_dir / "helpers.py").write_text(
        "def is_cheap(ctx, sym):\n    return ctx.fundamentals.get(sym, 'pe_ttm') < 25\n",
        encoding="utf-8",
    )
    assert CAP.detect_strategy_fundamentals_usage(strat_dir) is True

    ds = _make_sample_fundamentals_dataset("US:AAPL")
    n = 90
    start_d = date(2024, 2, 1)
    open_ns = np.asarray([((start_d + timedelta(days=i)).toordinal() - EPOCH_ORD) * DAY_NS + 14 * 3600 * NS for i in range(n)], dtype=np.int64)
    close_ns = open_ns + 6 * 3600 * NS
    close = np.linspace(150.0, 268.0, n, dtype=np.float64)
    spec = InstrumentSpec(
        symbol="US:AAPL",
        instrument_id="US:AAPL",
        market="US",
        asset_class="equity",
        currency="USD",
        timezone="America/New_York",
        day_start="00:00",
        calendar_id="XNYS",
        min_qty=1.0,
        qty_step=1.0,
        price_tick=0.01,
    )
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=close[:, None],
        raw_high=(close * 1.01)[:, None],
        raw_low=(close * 0.99)[:, None],
        raw_close=close[:, None],
        raw_volume=np.full((n, 1), 1_000_000.0, dtype=np.float64),
        fundamentals=ds,
    )
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="next_close")

    strat = _FundamentalsBarStrategy({"sym": "US:AAPL", "pe_max": 20.0})
    eng_single = ClockEngine(md, strat, cfg)
    try:
        eng_single.run()
    finally:
        eng_single.dispose()
    assert strat.seen_snapshot_keys == 37
    assert math.isclose(strat.seen_pe[0], 15.0, rel_tol=1e-12)
    assert math.isclose(strat.seen_pe[-1], 26.8, rel_tol=1e-12)
    assert math.isclose(strat.seen_raw[0], 8.42e9, rel_tol=1e-12)
    assert all(math.isnan(v) for v in strat.seen_missing_sym)

    unused = _UnusedFundamentalsStrategy()
    eng_unused = ClockEngine(md, unused, cfg)
    try:
        eng_unused.run()
    finally:
        eng_unused.dispose()
    assert unused.view_was_created is False

    wf_src = (
        "import math\n"
        "class WfStrat:\n"
        "    def on_bars(self, ctx, bars):\n"
        "        pe = ctx.fundamentals.get('US:AAPL', 'pe_ttm')\n"
        "        pos = ctx.portfolio.position('US:AAPL')\n"
        "        pe_max = float(ctx.params['pe_max'])\n"
        "        if math.isfinite(pe) and pe < pe_max and pos.qty == 0:\n"
        "            ctx.broker.buy('US:AAPL', 10)\n"
        "        elif math.isfinite(pe) and pe >= pe_max and pos.qty > 0:\n"
        "            ctx.broker.sell('US:AAPL', pos.qty)\n"
    )
    wf_res = run_walk_forward(
        md,
        [{"name": "pe_max", "values": [18.0, 24.0]}],
        cfg,
        source=wf_src,
        unit="day",
        train_length=30,
        test_length=20,
        max_workers=1,
    )
    assert len(wf_res["windows"]) >= 2
    assert isinstance(wf_res.get("stitchedStats"), dict)

    tick_cfg = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", tick_kind="quotes")
    t_strat = _FundamentalsTickStrategy()
    t_engine = RustClockEngine(None, t_strat, tick_cfg, specs=[spec], fundamentals=ds)
    t_base = _utc_ns("2024-02-05", 15, 0)
    try:
        t_engine.run_tick_arrays(
            np.asarray([t_base, t_base + 60 * NS], dtype=np.int64),
            np.asarray([180.0, 220.0], dtype=np.float64),
            np.asarray([180.0, 220.0], dtype=np.float64),
            is_trade=False,
        )
    finally:
        t_engine.dispose()
    assert len(t_strat.pe_on_ticks) == 2
    assert math.isclose(t_strat.pe_on_ticks[0], 18.0, rel_tol=1e-12)
    assert math.isclose(t_strat.pe_on_ticks[1], 22.0, rel_tol=1e-12)


def test_notebook_q_data_fundamentals_and_raw_financials(tmp_path: Path, monkeypatch):
    async def build_freeze() -> tuple[str, Path, Path, dict[str, Any]]:
        market = Market(None, tmp_path / "nb_market", sources=[])
        await market.start(load_catalogs=False)
        try:
            _populate_edge_case_market(market)
            ctx = _MarketBridgeCtx(market)
            fstore = DataFreezeStore(tmp_path / "nb_quant")
            freezer = FreezeService(ctx, fstore, None)
            frozen = await freezer.freeze_bars(
                symbols=["US:AAPL", "US:RESTATE"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-14",
                extras=["financials"],
                filing_date_mode="strict",
                raw_financials=[{"alias": "deferred_rev", "metric": "raw:sec:us-gaap:DeferredRevenue"}],
                cache_only=True,
                export=True,
            )
            return frozen["freezeId"], Path(frozen["bars"]["path"]), Path(frozen["info"]["path"]), frozen["extras"]
        finally:
            await market.close()

    fid, bars_path, info_path, extras_exported = _run(build_freeze())
    seen_payloads: list[dict[str, Any]] = []

    def fake_call(name: str, payload: dict[str, Any], timeout=None):
        if name == "quant.freeze_research_bars":
            seen_payloads.append(dict(payload))
            return {"taskId": "task-nb-fin"}
        if name == "platform.tasks.get":
            return {
                "state": "completed",
                "result": {
                    "freezeId": fid,
                    "bars": {"path": str(bars_path)},
                    "info": {"path": str(info_path)},
                    "extras": extras_exported,
                },
            }
        raise AssertionError(f"Unexpected call {name}")

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_call)

    rd = q.data(
        ["US:AAPL", "US:RESTATE"],
        "1d",
        "2024-06-03",
        "2024-06-14",
        extras=["financials"],
        filing_date="strict",
        raw_financials=[{"alias": "deferred_rev", "metric": "raw:sec:us-gaap:DeferredRevenue"}],
        poll_interval=0,
    )
    assert seen_payloads[0]["filingDateMode"] == "strict"
    assert {"financials", "shares", "corporate_actions"}.issubset(set(seen_payloads[0]["extras"]))
    fmap = rd.fundamentals
    assert set(STANDARD_FINANCIAL_METRICS).issubset(set(fmap.keys()))
    assert "raw_fin.deferred_rev" in fmap
    assert math.isclose(float(fmap["raw_fin.deferred_rev"]["AAPL"].iloc[-1]), 8.42e9, rel_tol=1e-12)


def test_raw_financials_signal_evaluate_formulas_validation_and_whitelist(tmp_path: Path):
    too_many = [{"alias": f"f_{i}", "metric": f"raw:sec:tag_{i}"} for i in range(21)]
    with pytest.raises(ValidationError):
        FreezeResearchBars(symbols=["US:AAPL"], timeframe="1d", start="2024-06-03", rawFinancials=too_many)
    with pytest.raises(ValidationError):
        FreezeResearchBars(
            symbols=["US:AAPL"], timeframe="1d", start="2024-06-03",
            rawFinancials=[{"alias": "dup", "metric": "raw:a"}, {"alias": "dup", "metric": "raw:b"}],
        )
    with pytest.raises(ValidationError):
        FreezeResearchBars(
            symbols=["US:AAPL"], timeframe="1d", start="2024-06-03",
            rawFinancials=[{"alias": "1bad", "metric": "raw:a"}],
        )
    with pytest.raises(ValidationError):
        ValidateObject(mode="formula", formula="$raw_fin.x", rawFinancials=[{"alias": "bad-name", "metric": "raw:a"}])

    adapter = SignalAdapter()
    ok = _run(adapter.validate_object(
        "formula",
        {"formula": "$raw_fin.deferred_rev / $revenue_ttm",
         "rawFinancials": [{"alias": "deferred_rev", "metric": "raw:sec:us-gaap:DeferredRevenue"}]},
        None,
        SimpleNamespace(store=None),
    ))
    assert ok["valid"] is True
    bad = _run(adapter.validate_object(
        "formula",
        {"formula": "$raw_fin.undeclared_field",
         "rawFinancials": [{"alias": "deferred_rev", "metric": "raw:sec:us-gaap:DeferredRevenue"}]},
        None,
        SimpleNamespace(store=None),
    ))
    assert bad["valid"] is False

    async def scenario():
        market = Market(None, tmp_path / "raw_market", sources=[])
        await market.start(load_catalogs=False)
        try:
            _populate_edge_case_market(market)
            calls: list[dict[str, Any]] = []
            ctx = _MarketBridgeCtx(market, record_research_calls=calls)
            fstore = DataFreezeStore(tmp_path / "raw_quant")
            freezer = FreezeService(ctx, fstore, None)
            raw_specs = [{"alias": "deferred_rev", "metric": "raw:sec:us-gaap:DeferredRevenue"}]
            frozen = await freezer.freeze_bars(
                symbols=["US:AAPL", "US:DIVSPLIT", "US:RESTATE"],
                timeframe="1d",
                start="2024-06-03",
                end="2024-06-14",
                extras=["financials", "shares", "corporate_actions"],
                raw_financials=raw_specs,
                cache_only=True,
                export=False,
            )
            fin_call = next(c for c in calls if c.get("data") == "financials")
            assert fin_call["scope"] == "all"
            assert fin_call["metrics"] == [*STANDARD_STORED_METRICS, "raw:sec:us-gaap:DeferredRevenue"]

            fin_tbl = fstore.read_extra_table(frozen["freezeId"], "financials")
            assert fin_tbl is not None
            stored_metrics_in_pq = set(fin_tbl.column("metric").to_pylist())
            assert "raw:sec:us-gaap:DeferredRevenue" in stored_metrics_in_pq
            assert "raw:sec:us-gaap:OtherHiddenTag" not in stored_metrics_in_pq

            _, info = fstore.read_bars(frozen["freezeId"])
            ds = load_fundamentals_from_freeze(fstore, frozen["freezeId"], info)
            assert ds is not None
            cur = FundamentalsCursor(ds)
            assert math.isclose(cur.raw("US:AAPL", "deferred_rev", _utc_ns("2024-06-10", 20, 0)), 8.42e9, rel_tol=1e-12)

            services = SimpleNamespace(freeze_store=fstore, freeze=freezer, library_store=None)
            ev = await handle_evaluate_formulas(
                {
                    "freezeId": frozen["freezeId"],
                    "formulas": ["$pe_ttm", "$raw_fin.deferred_rev / $revenue_ttm"],
                    "names": ["pe", "def_ratio"],
                    "holding": 2,
                    "delay": 1,
                    "minNames": 2,
                    "filingDateMode": "strict",
                    "rawFinancials": raw_specs,
                },
                services,
                None,
            )
            assert ev["evaluated"] == 2
            assert ev["fundamentalsMeta"] is not None
            assert ev["fundamentalsMeta"]["rawAliases"] == ["deferred_rev"]
        finally:
            await market.close()

    _run(scenario())


def test_pit_shares_staleness_exact_parity_quarterly_annual_and_splits(tmp_path: Path):
    """Exact parity for PIT shares staleness (quarterly 195/230d & annual 400/510d + splits) across:
    1. Quant ``compile_effective_shares_schedule`` vs ``effective_pit_shares`` at every boundary ns.
    2. Market Screener, Quant SignalPanel, and Quant Strategy Cursor/Engine before & after expiry.
    """
    from bisect import bisect_right

    from modules.quant.native.fundamentals import (
        ShareObservation as QShareObs,
    )
    from modules.quant.native.fundamentals import (
        SplitEvent as QSplitEvent,
    )
    from modules.quant.native.fundamentals import (
        compile_effective_shares_schedule,
        stale_cutoff_ns,
    )
    from modules.quant.native.fundamentals import (
        effective_pit_shares as q_effective_pit_shares,
    )

    # ── Part 1: Bit-for-bit nanosecond boundary parity between schedule and point evaluator ──
    d0 = _local_midnight_ns("2024-03-31", "XNYS")
    k0 = _utc_ns("2024-05-01", 20, 0)
    sp_before = _local_midnight_ns("2024-06-10", "XNYS")
    sp_after = _local_midnight_ns("2024-12-01", "XNYS")
    d1 = _local_midnight_ns("2024-12-31", "XNYS")
    k1 = _utc_ns("2025-02-15", 20, 0)
    # Late-filed row already stale at its own knownAt (periodEnd + 230d < knownAt)
    d_old = _local_midnight_ns("2025-03-31", "XNYS")
    k_very_late = _utc_ns("2026-01-10", 20, 0)

    sh_rows = [
        QShareObs(date_ns=d0, shares=1_000_000_000.0, kind="outstanding", known_at_ns=k0),
        QShareObs(date_ns=d1, shares=4_000_000_000.0, kind="outstanding", known_at_ns=k1),
        QShareObs(date_ns=d_old, shares=4_100_000_000.0, kind="outstanding", known_at_ns=k_very_late),
    ]
    sp_rows = [
        QSplitEvent(ex_date_ns=sp_before, ratio=2.0, known_at_ns=_utc_ns("2024-05-20", 12, 0)),
        QSplitEvent(ex_date_ns=sp_after, ratio=2.0, known_at_ns=_utc_ns("2024-11-25", 12, 0)),
    ]

    for cadence in ("quarterly", "annual", None):
        sched = compile_effective_shares_schedule(sh_rows, sp_rows, tz_name=NY_TZ, reporting_cadence=cadence)
        probe_times = [k0 - 1, k0, sp_before - 1, sp_before, sp_before + DAY_NS, sp_after - 1, sp_after, k1 - 1, k1, k_very_late - 1, k_very_late]
        if cadence is not None:
            for obs in sh_rows:
                sc = stale_cutoff_ns(obs.known_at_ns, obs.date_ns, cadence)
                probe_times.extend([sc - 1, sc, sc + 1, sc + DAY_NS])
        for ts in sorted(set(probe_times)):
            expected = q_effective_pit_shares(ts, sh_rows, sp_rows, tz_name=NY_TZ, reporting_cadence=cadence)
            pos = bisect_right(sched.starts_ns, ts) - 1
            actual = sched.eff_shares[pos] if pos >= 0 else math.nan
            assert math.isnan(actual) == math.isnan(expected), (
                f"NaN mismatch for cadence={cadence} ts={ts}: actual={actual} expected={expected}"
            )
            if not math.isnan(expected):
                assert math.isclose(actual, expected, rel_tol=1e-12), (
                    f"Value mismatch for cadence={cadence} ts={ts}: actual={actual} expected={expected}"
                )

    # ── Part 2: 3-way Market Screener vs Quant SignalPanel vs Quant Strategy Cursor/Engine ──
    # Quarterly stock QSTALE: shares dated 2024-03-31 known 2024-05-01 -> stale_at = min(2024-11-12, 2024-11-16) = 2024-11-12!
    # 2:1 split on 2024-06-10 applies BEFORE expiry, then shares expire on 2024-11-14, then fresh shares arrive 2024-12-02!
    # Annual stock ASTALE (cadence="annual"): shares dated 2024-03-31 known 2024-05-01 ->
    #   still VALID on 2024-11-14 (day 197 after knownAt, past quarterly limit!), expires on 2025-06-06 (> 400d after knownAt)!
    bar_days = [
        ("2024-06-07", 100.0),  # pre-split, both fresh
        ("2024-06-10", 50.0),   # split day (2:1 on QSTALE), both fresh
        ("2024-11-14", 55.0),   # QSTALE expired (> 195d from 2024-05-01), ASTALE still valid (annual <= 400d)
        ("2024-12-03", 60.0),   # QSTALE fresh again (new shares filed 2024-12-02), ASTALE still valid
        ("2025-06-09", 62.0),   # QSTALE expired again (> 195d from 2024-12-02? No: 189d -> fresh!), ASTALE expired (> 400d from 2024-05-01)
    ]

    async def scenario():
        market = Market(None, tmp_path / "m_sh_stale", sources=[])
        await market.start(load_catalogs=False)
        try:
            q_id = _register_equity(market, "US", "QSTALE", "Quarterly Co", "USD", "XNYS")
            a_id = _register_equity(market, "US", "ASTALE", "Annual Co", "USD", "XNYS")
            _write_daily_bars(market, q_id, "XNYS", bar_days)
            _write_daily_bars(market, a_id, "XNYS", bar_days)

            # Keep financial facts fresh across all dates so ONLY shares staleness governs market_cap / pe_ttm!
            q_fin_rows = (
                _std_29_rows(period_end_ns=_local_midnight_ns("2024-03-31", "XNYS"), known_at_ns=_utc_ns("2024-05-01", 20, 0), currency="USD", scale=0.25)
                + _std_29_rows(period_end_ns=_local_midnight_ns("2024-09-30", "XNYS"), known_at_ns=_utc_ns("2024-11-01", 20, 0), currency="USD", scale=0.25)
                + _std_29_rows(period_end_ns=_local_midnight_ns("2025-03-31", "XNYS"), known_at_ns=_utc_ns("2025-05-01", 20, 0), currency="USD", scale=0.25)
            )
            _write_financials_doc(market, q_id, "sec", q_fin_rows, cadence="quarterly", functional_currency="USD")
            _write_shares_doc(
                market,
                q_id,
                "sec",
                [
                    {"date": str(_local_midnight_ns("2024-03-31", "XNYS")), "shares": "1000000000", "kind": "outstanding", "knownAt": str(_utc_ns("2024-05-01", 20, 0))},
                    {"date": str(_local_midnight_ns("2024-11-29", "XNYS")), "shares": "2100000000", "kind": "outstanding", "knownAt": str(_utc_ns("2024-12-02", 20, 0))},
                ],
            )
            _write_actions_doc(
                market,
                q_id,
                [{"kind": "split", "exDate": str(_local_midnight_ns("2024-06-10", "XNYS")), "ratio": "2.0", "knownAt": str(_utc_ns("2024-05-20", 12, 0))}],
            )

            # Annual stock: 2024-03-31 shares known 2024-05-01 (no later share update), annual facts
            a_fin_rows = (
                _std_29_rows(period_end_ns=_local_midnight_ns("2024-03-31", "XNYS"), known_at_ns=_utc_ns("2024-05-01", 20, 0), currency="USD", scale=0.5)
                + _std_29_rows(period_end_ns=_local_midnight_ns("2025-03-31", "XNYS"), known_at_ns=_utc_ns("2025-05-01", 20, 0), currency="USD", scale=0.5)
            )
            _write_financials_doc(market, a_id, "sec", a_fin_rows, cadence="annual", functional_currency="USD")
            _write_shares_doc(
                market,
                a_id,
                "sec",
                [{"date": str(_local_midnight_ns("2024-03-31", "XNYS")), "shares": "500000000", "kind": "outstanding", "knownAt": str(_utc_ns("2024-05-01", 20, 0))}],
            )
            market.merged.ensure_synced()

            ctx = _MarketBridgeCtx(market)
            fstore = DataFreezeStore(tmp_path / "q_sh_stale")
            freezer = FreezeService(ctx, fstore, None)
            frozen = await freezer.freeze_bars(
                symbols=["US:QSTALE", "US:ASTALE"],
                timeframe="1d",
                start="2024-06-07",
                end="2025-06-09",
                extras=["financials", "shares", "corporate_actions"],
                cache_only=True,
                export=False,
            )
            panel = _load_freeze_panel(SimpleNamespace(freeze_store=fstore), frozen["freezeId"])
            check_days = tuple(d for d, _ in bar_days)

            # 1) Exact 37-metric parity between Market Screener and Quant SignalPanel on ALL 5 dates
            _assert_37_metric_parity(market, panel, check_days, pit_mode="strict")

            # Spot-check expected stale/fresh transitions on SignalPanel
            q_col = panel.columns.index("QSTALE")
            a_col = panel.columns.index("ASTALE")
            assert math.isclose(panel.fields["market_cap"][0, q_col], 100.0 * 1e9, rel_tol=1e-12)
            assert math.isclose(panel.fields["market_cap"][1, q_col], 50.0 * 2e9, rel_tol=1e-12)  # 2:1 split before expiry
            assert math.isnan(panel.fields["market_cap"][2, q_col])  # 2024-11-14: QSTALE expired (>195d)
            assert math.isnan(panel.fields["pe_ttm"][2, q_col])      # valuation multiples decay with stale shares
            assert math.isfinite(panel.fields["roe_ttm"][2, q_col])  # fresh stored financial ratio still valid
            assert math.isclose(panel.fields["market_cap"][3, q_col], 60.0 * 2.1e9, rel_tol=1e-12)  # fresh 2024-12-02 shares
            assert math.isclose(panel.fields["market_cap"][4, q_col], 62.0 * 2.1e9, rel_tol=1e-12)  # 189d <= 195d, still fresh

            assert math.isclose(panel.fields["market_cap"][2, a_col], 55.0 * 5e8, rel_tol=1e-12)  # ASTALE annual still valid at 197d!
            assert math.isnan(panel.fields["market_cap"][4, a_col])  # 2025-06-09: ASTALE expired (>400d from 2024-05-01)!

            # 2) Quant Strategy FundamentalsCursor + ClockEngine FundamentalsView exact parity with SignalPanel
            bars_df, info = fstore.read_bars(frozen["freezeId"])
            ds = load_fundamentals_from_freeze(fstore, frozen["freezeId"], info)
            assert ds is not None
            cur = FundamentalsCursor(ds)
            for t_idx in range(len(bar_days)):
                for col_idx, col in enumerate(panel.columns):
                    cutoff_ns = int(panel.bar_closes[t_idx, col_idx]) * 1_000_000
                    px = float(panel.fields["raw_close"][t_idx, col_idx])
                    for met in ("market_cap", "pe_ttm", "pb_mrq"):
                        c_val = cur.get(col, met, cutoff_ns, px)
                        p_val = float(panel.fields[met][t_idx, col_idx])
                        assert math.isnan(c_val) == math.isnan(p_val)
                        if not math.isnan(p_val):
                            assert math.isclose(c_val, p_val, rel_tol=1e-12)

            specs = [
                InstrumentSpec(symbol="QSTALE", instrument_id=q_id, market="US", currency="USD", timezone=NY_TZ),
                InstrumentSpec(symbol="ASTALE", instrument_id=a_id, market="US", currency="USD", timezone=NY_TZ),
            ]
            open_ns = panel.bar_opens[:, 0].astype(np.int64) * 1_000_000
            close_ns = panel.bar_closes[:, 0].astype(np.int64) * 1_000_000
            px_mat = np.stack([panel.fields["raw_close"][:, q_col], panel.fields["raw_close"][:, a_col]], axis=1)
            vol_mat = np.full_like(px_mat, 1_000_000.0)
            md = build_market_data(
                specs=specs,
                open_times_ns=open_ns,
                close_times_ns=close_ns,
                raw_open=px_mat,
                raw_high=px_mat,
                raw_low=px_mat,
                raw_close=px_mat,
                raw_volume=vol_mat,
                fundamentals=ds,
            )
            recorded_mcaps: list[tuple[float, float]] = []

            class _ParityStrat:
                def on_bars(self, sctx, _bars):
                    recorded_mcaps.append((
                        sctx.fundamentals.get("QSTALE", "market_cap"),
                        sctx.fundamentals.get("ASTALE", "market_cap"),
                    ))

            eng = ClockEngine(md, _ParityStrat(), EngineConfig(initial_capital=100_000.0, currency="USD"))
            try:
                eng.run()
            finally:
                eng.dispose()

            assert len(recorded_mcaps) == len(bar_days)
            for t_idx, (q_mcap, a_mcap) in enumerate(recorded_mcaps):
                q_exp = float(panel.fields["market_cap"][t_idx, q_col])
                a_exp = float(panel.fields["market_cap"][t_idx, a_col])
                assert math.isnan(q_mcap) == math.isnan(q_exp)
                assert math.isnan(a_mcap) == math.isnan(a_exp)
                if not math.isnan(q_exp):
                    assert math.isclose(q_mcap, q_exp, rel_tol=1e-12)
                if not math.isnan(a_exp):
                    assert math.isclose(a_mcap, a_exp, rel_tol=1e-12)

            # 3) Screener subset-invariance: querying metrics absent from an annual issuer or 20-F ADR
            #    (e.g. bank omitting net_debt_mrq/ebitda_ttm/rd_expense_ttm) MUST NOT lose reportingCadence
            #    or bypass adrGuard when evaluating market_cap alongside those metrics!
            from modules.market.backend.financials_eval import evaluate_screener_fundamentals

            bank_a_id = _register_equity(market, "US", "ABANK", "Annual Bank", "USD", "XNYS")
            adr_id = _register_equity(market, "US", "AADR", "Annual ADR", "USD", "XNYS")
            minimal_rows = [
                r
                for r in _std_29_rows(
                    period_end_ns=_local_midnight_ns("2024-03-31", "XNYS"),
                    known_at_ns=_utc_ns("2024-05-01", 20, 0),
                    currency="USD",
                    scale=0.5,
                )
                if r["metric"] not in ("net_debt_mrq", "ebitda_ttm", "rd_expense_ttm")
            ]
            _write_financials_doc(market, bank_a_id, "sec", minimal_rows, cadence="annual", functional_currency="USD")
            _write_shares_doc(
                market,
                bank_a_id,
                "sec",
                [{"date": str(_local_midnight_ns("2024-03-31", "XNYS")), "shares": "400000000", "kind": "outstanding", "knownAt": str(_utc_ns("2024-05-01", 20, 0))}],
            )
            _write_financials_doc(
                market, adr_id, "sec", minimal_rows, cadence="annual", functional_currency="USD", adr_guard=True
            )
            _write_shares_doc(
                market,
                adr_id,
                "sec",
                [{"date": str(_local_midnight_ns("2024-03-31", "XNYS")), "shares": "300000000", "kind": "outstanding", "knownAt": str(_utc_ns("2024-05-01", 20, 0))}],
            )
            market.merged.on_financials_commit(bank_a_id)
            market.merged.on_shares_commit(bank_a_id)
            market.merged.ensure_synced()

            recs = [market.identity.record(bank_a_id), market.identity.record(adr_id)]
            px_vec = np.array([55.0, 80.0], dtype=np.float64)
            day_197_ns = _utc_ns("2024-11-14", 21, 0)  # > 195d quarterly, <= 400d annual
            for req_set in (
                {"market_cap"},
                {"market_cap", "ev_ebitda"},
                {"market_cap", "rd_expense_ttm"},
            ):
                sc_res = evaluate_screener_fundamentals(
                    market.screener, recs, px_vec, req_set, day_197_ns, pit_mode="strict"
                )
                assert math.isclose(float(sc_res["market_cap"][0]), 55.0 * 4e8, rel_tol=1e-12), (
                    f"Annual bank lost annual cadence for metrics={req_set}"
                )
                assert math.isnan(float(sc_res["market_cap"][1])), (
                    f"20-F ADR bypassed adrGuard for metrics={req_set}"
                )
        finally:
            await market.close()

    _run(scenario())
