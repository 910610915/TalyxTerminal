"""Cross-module end-to-end integration tests for v0.4.0 Phase 1 (Block 3B).

Exercises real cross-module storage, contracts, and the Rust strategy engine (no mocking
of core storage/matching/upgrade logic):
1. Market -> Quant zero-copy high-frequency freeze (quotes, trades, 1s bars with order flow,
   open_interest, long_short_account_ratio, derived_value) -> Rust engine execution + ResearchData.
2. Market -> Quant two-stage paid precheck (60 US equities at 1s) before RunController._admit().
3. Quant -> Chart Option A large markers sidecar handoff, pure-tick display timeframe auto-choice,
   and manifest acyclicity check.
4. v0.3.90 in-place upgrade (Market format 7 -> 8 + Quant format 6 -> 7) + legacy strategy rerun.
5. Profile migration skipping >50 MiB HF freezes, verify_on_ticks independent persistence,
   real tick coverage gap 3-exit block, and ai.docs + runnable Pine/MQL5 migration examples.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jsonschema
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError
from talyx_sdk.migration import PostImportContext

from host import catalog
from modules.chart.backend.models import ResearchLayer
from modules.chart.backend.research import LayerStore
from modules.market.backend import entry as market_entry
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, ns_of_date
from modules.market.backend.public_inputs import Fetch as MarketFetchInput
from modules.market.backend.source_settings import FILE as SOURCE_SETTINGS_FILE
from modules.market.backend.sources.base import Source
from modules.market.backend.store import DocumentStore, SeriesKey, SeriesStore
from modules.quant.backend import (
    data_formats as quant_formats,
)
from modules.quant.backend import (
    data_freeze,
    market_capture,
    strategy_chart_layer,
    strategy_compute,
    strategy_specs,
)
from modules.quant.backend import (
    migration as quant_migration,
)
from modules.quant.backend.execution import RunController
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.run_store import RunStore
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.runtime import RustClockEngine
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from modules.quant.quant_api.research import ResearchData
from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(coro):
    return asyncio.run(coro)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_us_equity(market: Market, symbol: str) -> dict[str, Any]:
    iid = f"vi2_{hashlib.sha256(f'US:{symbol}'.encode()).hexdigest()[:32]}"
    rec = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId="US",
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass="equity",
        contractOrientation="none",
        calendarId="XNYS",
        adjustmentEligible=True,
        currency="USD",
        name=f"{symbol} Corp.",
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _make_fx_instrument(market: Market, symbol: str, venue: str = "FX") -> dict[str, Any]:
    iid = f"vi2_{hashlib.sha256(f'{venue}:{symbol}'.encode()).hexdigest()[:32]}"
    rec = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="cfd" if venue.startswith("mt5:") else "spot",
        assetClass="fx",
        contractOrientation="none",
        calendarId="FX_24_5",
        adjustmentEligible=False,
        nativeId=symbol,
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _make_crypto_perp(market: Market, symbol: str = "BTCUSDT", venue: str = "binance") -> dict[str, Any]:
    iid = f"vi2_{hashlib.sha256(f'{venue}:perp:{symbol}'.encode()).hexdigest()[:32]}"
    rec = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="swap",
        assetClass="crypto",
        contractOrientation="linear",
        calendarId="CRYPTO_24_7",
        adjustmentEligible=False,
        currency="USDT",
        nativeId=symbol,
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


class _UsageBilledStubSource(Source):
    """Minimal usage-billed Market source for deterministic Stage-1/Stage-2 precheck tests."""

    def __init__(self, source_id: str, *, cost_usd: float, coverage_rows: list[dict[str, Any]]):
        self.id = source_id
        self.name = "UsageBilledPro"
        self.paid = True
        self.usage_billed = True
        self.credentials = "required"
        self.key_configured = True
        self.settings: dict[str, Any] = {}
        self.secret_settings = ("apiKey",)
        self._rows = coverage_rows
        self._cost_usd = cost_usd
        self.cost_calls: list[tuple[Any, ...]] = []
        self.descriptor = {
            "sourceIds": [self.id],
            "name": self.name,
            "paid": True,
            "usageBilled": True,
            "credentials": "required",
            "supports": ["history"],
            "settings": [{"name": "apiKey", "type": "string", "secret": True}],
        }

    async def load_secrets(self, source_id: str) -> None:
        return None

    async def describe(self, source_id: str) -> dict[str, Any]:
        return {
            "rows": [{"live": "none", **row} for row in self._rows],
            "concurrency": 2,
            "requestsPerMinute": 60,
            "plan": "paid",
            "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }

    async def estimate_cost(self, source_id, symbols, timeframe, start, end, *, kind="bars", targets=None):
        self.cost_calls.append((kind, timeframe, list(symbols), start, end))
        return float(self._cost_usd)

    async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
        raise MarketError("payment_required", "Usage-billed source requires confirmation", source_id=source_id, status=402)


class _MarketBridgeCtx:
    """Thin task/action bridge wiring Quant capture & precheck directly to a live Market instance."""

    def __init__(self, market: Market, workspace_id: str = "ws_e2e"):
        self.market = market
        self.workspace_id = workspace_id

    async def call(self, action: str, payload: dict[str, Any]) -> Any:
        if action == "market.read_revisions":
            items = []
            for req in payload.get("series") or []:
                iid = req["instrumentId"]
                s = req["series"]
                key = SeriesKey(iid, s["capability"], s.get("priceBasis", "last"), s.get("sessionScope", "all"), s.get("timeframe"))
                ptr = self.market.store.pointer(key)
                items.append({
                    "seriesId": s["seriesId"],
                    "revision": int(ptr["revision"]) if ptr else 0,
                    "source": ptr.get("source") if ptr else None,
                })
            return {"items": items}
        if action == "market.estimate_fetch":
            call = SimpleNamespace(workspace_id=self.workspace_id, progress=None)
            return await self.market.public.estimate_fetch(payload, call)
        if action == "market.read_coverage":
            return await self.market.public.coverage(payload)
        if action == "market.calendar.sessions":
            return await self.market.public.sessions(payload)
        raise AssertionError(f"Unexpected action call: {action}")

    async def start_task(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert action == "market.export"
        selections = []
        for item in payload["series"]:
            rec = self.market.identity.record(item["instrumentId"])
            selections.append({
                "instrument": rec,
                "series": item["series"],
                "start": int(pd.Timestamp(payload["start"]).as_unit("ns").value),
                "end": int(pd.Timestamp(payload["end"]).as_unit("ns").value),
            })
        result = await self.market.exports.export(
            {
                "format": payload.get("format", "parquet"),
                "fill": payload.get("fill", "none"),
                "allowEmpty": payload.get("allowEmpty", False),
                "selections": selections,
            },
            workspace_id=self.workspace_id,
        )
        return {"taskId": "task-export", "_result": result}

    async def await_task(self, task_id: str, on_progress=None) -> dict[str, Any]:
        raise AssertionError("Use start_task + _result via monkeypatched run_task only if needed")


# ── Chain 1: Market -> Quant zero-copy HF freeze + derivatives + Rust engine ──


def test_e2e_market_to_quant_zero_copy_hf_freeze_and_derivatives_rust_engine(tmp_path):
    async def scenario():
        mkt_dir = tmp_path / "market"
        frz_dir = tmp_path / "quant" / "data-freeze"
        market = Market(None, mkt_dir, sources=[])
        freeze_store = DataFreezeStore(frz_dir)
        try:
            await market.start(load_catalogs=False)
            btc = _make_crypto_perp(market, "BTCUSDT", "binance")
            inst = MarketInstrument.from_wire(btc)
            iid = btc["instrumentId"]

            d1 = ns_of_date("2025-02-01")
            d2 = ns_of_date("2025-02-02")
            d3 = ns_of_date("2025-02-03")

            # 1) Write real daily-partitioned quotes (3 days so day 2 is an interior full-day hardlink)
            q_series = market_data_series(inst, "quotes")
            q_key = SeriesKey(iid, "quotes", "last", q_series.sessionScope, None)
            q_times = np.array(
                [
                    d1 + 10 * NS, d1 + 20 * NS,
                    d2 + 1 * NS, d2 + 2 * NS, d2 + 3 * NS, d2 + 4 * NS, d2 + 5 * NS, d2 + 6 * NS,
                    d3 + 10 * NS, d3 + 20 * NS,
                ],
                dtype=np.int64,
            )
            q_bids = np.array([100.0, 100.2, 100.5, 101.0, 101.5, 102.0, 102.5, 103.0, 103.2, 103.4])
            q_asks = q_bids + 0.10
            market.store.write(
                q_key,
                {"time": q_times, "bid": q_bids, "ask": q_asks, "flags": np.full(len(q_times), 6, dtype=np.int32)},
                source="binance",
                fetched=[(d1, d3 + DAY_NS)],
            )

            # 2) Write real daily-partitioned trades
            t_series = market_data_series(inst, "trades")
            t_key = SeriesKey(iid, "trades", "last", t_series.sessionScope, None)
            t_times = np.array([d1 + 10 * NS, d2 + 1 * NS, d2 + 3 * NS, d2 + 5 * NS, d3 + 10 * NS], dtype=np.int64)
            market.store.write(
                t_key,
                {
                    "time": t_times,
                    "price": np.array([100.1, 100.6, 101.6, 102.6, 103.3]),
                    "size": np.array([1.5, 2.0, 3.0, 2.5, 1.0]),
                    "side": np.array([1, 1, -1, 1, -1], dtype=np.int8),
                },
                source="binance",
                fetched=[(d1, d3 + DAY_NS)],
            )

            # 3) Write real 1s bars WITH order-flow columns (buyVolume / sellVolume / delta / spread)
            b1s_series = ohlcv_series(inst, "1s")
            b1s_key = SeriesKey(iid, "ohlcv", b1s_series.priceBasis, b1s_series.sessionScope, "1s")
            b_times = np.array(
                [d1 + 10 * NS, d2 + 1 * NS, d2 + 2 * NS, d2 + 3 * NS, d2 + 4 * NS, d2 + 5 * NS, d3 + 10 * NS],
                dtype=np.int64,
            )
            b_open = np.array([100.0, 100.5, 101.0, 101.5, 102.0, 102.5, 103.2])
            b_close = np.array([100.2, 101.0, 101.5, 102.0, 102.5, 103.0, 103.4])
            b_buy = np.array([60.0, 80.0, 70.0, 90.0, 50.0, 110.0, 40.0])
            b_sell = np.array([40.0, 20.0, 30.0, 10.0, 50.0, 30.0, 60.0])
            market.store.write(
                b1s_key,
                {
                    "time": b_times,
                    "close_time": b_times + NS,
                    "open": b_open,
                    "high": b_close + 0.2,
                    "low": b_open - 0.1,
                    "close": b_close,
                    "volume": b_buy + b_sell,
                    "buyVolume": b_buy,
                    "sellVolume": b_sell,
                    "delta": b_buy - b_sell,
                    "spread": np.full(len(b_times), 0.10),
                },
                source="binance",
                fetched=[(d1, d3 + DAY_NS)],
            )

            # 4) Write real derivatives & derived_value series into Market SeriesStore
            oi_key = SeriesKey(iid, "open_interest", "last", "all", "1h")
            market.store.write(
                oi_key,
                {
                    "time": np.array([d2, d2 + 3 * NS], dtype=np.int64),
                    "value": np.array([12_500.0, 13_200.0]),
                    "valueQuote": np.array([1_250_000.0, 1_340_000.0]),
                },
                source="binance",
                fetched=[(d1, d3 + DAY_NS)],
            )
            ls_key = SeriesKey(iid, "long_short_account_ratio", "last", "all", "1h")
            market.store.write(
                ls_key,
                {"time": np.array([d2, d2 + 3 * NS], dtype=np.int64), "ratio": np.array([1.45, 1.62])},
                source="binance",
                fetched=[(d1, d3 + DAY_NS)],
            )
            dv_key = SeriesKey(iid, "derived_value", "last", "all", "1h", provider="alpha_lab", key="funding_z")
            market.store.write(
                dv_key,
                {"time": np.array([d2, d2 + 3 * NS], dtype=np.int64), "value": np.array([2.15, 2.75])},
                source="alpha_lab",
                fetched=[(d1, d3 + DAY_NS)],
            )

            # Record store inode, mtime, and revision for day-2 interior partitions before handoff
            q_ptr_before = market.store.pointer(q_key)
            t_ptr_before = market.store.pointer(t_key)
            b_ptr_before = market.store.pointer(b1s_key)
            q_day2_src = market.store.directory(q_key) / q_ptr_before["parts"]["2025-02-02"]
            t_day2_src = market.store.directory(t_key) / t_ptr_before["parts"]["2025-02-02"]
            b_day2_src = market.store.directory(b1s_key) / b_ptr_before["parts"]["2025-02-02"]
            q_stat_before = q_day2_src.stat()
            t_stat_before = t_day2_src.stat()
            b_stat_before = b_day2_src.stat()

            # 5) Zero-copy handoff via real market.exports.export -> Quant market_capture._ingest_artifact_into_freeze_blocks
            export_res = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "selections": [
                        {"instrument": btc, "series": q_series.to_dict(), "start": d1 + 15 * NS, "end": d3 + 15 * NS},
                        {"instrument": btc, "series": t_series.to_dict(), "start": d1 + 5 * NS, "end": d3 + 15 * NS},
                        {"instrument": btc, "series": b1s_series.to_dict(), "start": d1 + 5 * NS, "end": d3 + 15 * NS},
                    ],
                },
                workspace_id="ws_e2e",
            )
            assert len(export_res["files"]) >= 6

            stream_inputs: dict[str, list[dict[str, Any]]] = {"quotes": [], "trades": [], "bars_1s": []}
            for item in export_res["files"]:
                ingested = market_capture._ingest_artifact_into_freeze_blocks(item["artifact"], freeze_store)
                content = str(item["content"])
                s_kind = "quotes" if content.startswith("quotes:") else ("trades" if content.startswith("trades:") else "bars_1s")
                stream_inputs[s_kind].append({
                    "srcPath": ingested["path"],
                    "sha256": ingested["sha256"],
                    "instrumentId": iid,
                    "kind": s_kind,
                    "timeframe": "1s" if s_kind == "bars_1s" else None,
                    "rows": int(item["rows"]),
                    "startNs": market_capture._timestamp_to_ns(item["range"]["start"]),
                    "endNs": market_capture._timestamp_to_ns(item["range"]["end"]),
                })

            # Verify zero-copy hardlink preserved exact inode & untouched mtime/revision for interior day 2
            q_day2_block = Path(stream_inputs["quotes"][1]["srcPath"])
            t_day2_block = Path(stream_inputs["trades"][1]["srcPath"])
            b_day2_block = Path(stream_inputs["bars_1s"][1]["srcPath"])
            assert q_day2_block.stat().st_ino == q_stat_before.st_ino
            assert t_day2_block.stat().st_ino == t_stat_before.st_ino
            assert b_day2_block.stat().st_ino == b_stat_before.st_ino
            assert q_day2_src.stat().st_mtime_ns == q_stat_before.st_mtime_ns
            assert t_day2_src.stat().st_mtime_ns == t_stat_before.st_mtime_ns
            assert b_day2_src.stat().st_mtime_ns == b_stat_before.st_mtime_ns
            assert market.store.pointer(q_key)["revision"] == q_ptr_before["revision"]
            assert market.store.pointer(t_key)["revision"] == t_ptr_before["revision"]
            assert market.store.pointer(b1s_key)["revision"] == b_ptr_before["revision"]

            # User-folder export MUST copy (never hardlink)
            user_out = tmp_path / "user_export"
            user_export = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "destination": {"folder": str(user_out)},
                    "selections": [{"instrument": btc, "series": q_series.to_dict(), "start": d1, "end": d3 + DAY_NS}],
                },
                workspace_id="ws_e2e",
            )
            for f in user_export["files"]:
                p = Path(f["path"])
                assert p.stat().st_ino != q_stat_before.st_ino
                assert p.stat().st_nlink == 1

            # 6) Commit DataFreezeStore v3 with streams + derivatives extras
            oi_cols = market.store.read(oi_key)
            ls_cols = market.store.read(ls_key)
            dv_cols = market.store.read(dv_key)
            extra_payloads = {
                "open_interest": {
                    "byInstrument": {
                        iid: [
                            {"time": int(t) // 1_000_000, "value": float(v), "valueQuote": float(q)}
                            for t, v, q in zip(oi_cols["time"], oi_cols["value"], oi_cols["valueQuote"], strict=True)
                        ]
                    }
                },
                "long_short_account_ratio": {
                    "byInstrument": {
                        iid: [
                            {"time": int(t) // 1_000_000, "ratio": float(r)}
                            for t, r in zip(ls_cols["time"], ls_cols["ratio"], strict=True)
                        ]
                    }
                },
                "derived_value": {
                    "byInstrument": {
                        "alpha_lab.funding_z": {
                            "provider": "alpha_lab",
                            "key": "funding_z",
                            "byInstrument": {
                                iid: [
                                    {"time": int(t) // 1_000_000, "value": float(v)}
                                    for t, v in zip(dv_cols["time"], dv_cols["value"], strict=True)
                                ]
                            },
                        }
                    }
                },
            }

            day2_bars_df = pq.read_table(b_day2_block).to_pandas()
            bar_times_ms = (day2_bars_df["time"].to_numpy(dtype=np.int64) // 1_000_000).astype(np.int64)
            bar_close_ms = (day2_bars_df["close_time"].to_numpy(dtype=np.int64) // 1_000_000).astype(np.int64)
            bars_panel = pd.DataFrame({
                "instrumentId": iid,
                "column": "BTCUSDT",
                "label": bar_times_ms,
                "time": bar_times_ms,
                "openAt": bar_times_ms,
                "closeAt": bar_close_ms,
                "knownAt": bar_close_ms,
                "open": day2_bars_df["open"].to_numpy(dtype=np.float64),
                "high": day2_bars_df["high"].to_numpy(dtype=np.float64),
                "low": day2_bars_df["low"].to_numpy(dtype=np.float64),
                "close": day2_bars_df["close"].to_numpy(dtype=np.float64),
                "volume": day2_bars_df["volume"].to_numpy(dtype=np.float64),
                "buyVolume": day2_bars_df["buyVolume"].to_numpy(dtype=np.float64),
                "sellVolume": day2_bars_df["sellVolume"].to_numpy(dtype=np.float64),
                "delta": day2_bars_df["delta"].to_numpy(dtype=np.float64),
                "spread": day2_bars_df["spread"].to_numpy(dtype=np.float64),
                "mp": np.ones(len(day2_bars_df), dtype=np.float64),
                "mv": np.ones(len(day2_bars_df), dtype=np.float64),
            })

            frz = freeze_store.write_freeze_v3(
                fingerprint_payload={"symbols": [iid], "timeframe": "1s", "start": "2025-02-01", "end": "2025-02-03"},
                timeframe="1s",
                start_date="2025-02-01",
                end_date="2025-02-03",
                bars=bars_panel,
                info={
                    "instruments": [{**btc, "column": "BTCUSDT", "source": "binance"}],
                    "dailyAnnualization": 365,
                },
                extras=extra_payloads,
                streams=stream_inputs,
            )
            fid = frz["freezeId"]
            assert frz["info"]["schemaVersion"] == 3

            q_stream_files, _ = freeze_store.read_stream_files(fid, "quotes", instrument_id=iid)
            assert len(q_stream_files) == 3
            assert Path(q_stream_files[1]["path"]).stat().st_ino == q_stat_before.st_ino

            # 7) Run real Rust engine (Part A: pure on_tick on frozen quote Parquet with real Bid/Ask + latency)
            spec = InstrumentSpec(
                symbol="BTCUSDT",
                instrument_id=iid,
                market="CRYPTO_PERP",
                asset_class="crypto",
                calendar_id="CRYPTO_24_7",
                currency="USDT",
                price_tick=0.01,
                qty_step=0.01,
                min_qty=0.01,
            )

            class _TickStrategy:
                def __init__(self):
                    self.seen_spreads: list[float] = []
                    self.same_cb_visible: bool = False
                    self.submitted = False
                    self.closed = False

                def on_tick(self, ctx, tick):
                    self.seen_spreads.append(round(tick.spread, 4))
                    if not self.submitted and tick.ts_ns >= d2 + 1 * NS:
                        order = ctx.broker.buy("BTCUSDT", 1.0, tag="tick_entry")
                        assert order is not None
                        # With latency_ms=100, newly submitted order is immediately visible in open_orders()
                        self.same_cb_visible = any(o.order_id == order.order_id for o in ctx.broker.open_orders("BTCUSDT"))
                        self.submitted = True
                    elif self.submitted and not self.closed and tick.ts_ns >= d2 + 5 * NS:
                        ctx.broker.sell("BTCUSDT", 1.0, tag="tick_exit")
                        self.closed = True

            tick_strat = _TickStrategy()
            tick_cfg = EngineConfig(
                initial_capital=100_000.0,
                event_mode="quotes",
                latency_ms=100,
            )
            tick_eng = RustClockEngine(None, tick_strat, tick_cfg, specs=[spec])
            try:
                tick_res = tick_eng.run_tick_parquet([(f["path"], 0) for f in q_stream_files], is_trade=False)
            finally:
                tick_eng.dispose()

            assert tick_strat.same_cb_visible is True
            assert len(tick_strat.seen_spreads) == 8
            assert all(s == pytest.approx(0.10) for s in tick_strat.seen_spreads)
            assert len(tick_res.fills) == 2
            # Buy fills at ask (next tick after +100ms latency = d2+2s ask=101.10), sell fills at bid (d2+6s bid=103.00)
            assert tick_res.fills[0].price == pytest.approx(101.10)
            assert tick_res.fills[1].price == pytest.approx(103.00)

            # 8) Run real Rust engine (Part B: on_bar + intrabar="tick" reading order flow & derivatives causally)
            loaded_extras = strategy_specs.load_extra_series_from_freeze(freeze_store, fid)
            n_b = len(day2_bars_df)
            md = build_market_data(
                specs=[spec],
                open_times_ns=day2_bars_df["time"].to_numpy(dtype=np.int64),
                close_times_ns=day2_bars_df["close_time"].to_numpy(dtype=np.int64),
                raw_open=day2_bars_df["open"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                raw_high=day2_bars_df["high"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                raw_low=day2_bars_df["low"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                raw_close=day2_bars_df["close"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                raw_volume=day2_bars_df["volume"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                buy_volume=day2_bars_df["buyVolume"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                sell_volume=day2_bars_df["sellVolume"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                delta=day2_bars_df["delta"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                spread=day2_bars_df["spread"].to_numpy(dtype=np.float64).reshape(n_b, 1),
                extra_series=loaded_extras,
            )

            class _BarIntrabarTickStrategy:
                def __init__(self):
                    self.observations: list[dict[str, Any]] = []
                    self.entered = False

                def on_bar(self, ctx, bar):
                    oi = ctx.open_interest(bar.symbol)
                    ls = ctx.long_short_ratio(bar.symbol)
                    fz = ctx.derived("alpha_lab", "funding_z", bar.symbol)
                    bv = float(ctx.history.buy_volumes(bar.symbol, 1)[-1])
                    sv = float(ctx.history.sell_volumes(bar.symbol, 1)[-1])
                    sp = float(ctx.history.spreads(bar.symbol, 1)[-1])
                    self.observations.append({"oi": oi, "ls": ls, "fz": fz, "bv": bv, "sv": sv, "sp": sp})
                    if not self.entered and bv > sv and (oi or 0.0) >= 12_500.0 and (fz or 0.0) > 2.0:
                        ctx.broker.buy(bar.symbol, 1.0, tag="intrabar_entry")
                        self.entered = True

            bar_strat = _BarIntrabarTickStrategy()
            bar_cfg = EngineConfig(
                initial_capital=100_000.0,
                intrabar="tick",
            )
            bar_eng = RustClockEngine(md, bar_strat, bar_cfg)
            try:
                bar_res = bar_eng.run(
                    tick_parquet_files=[(q_stream_files[1]["path"], 0)],
                    tick_is_trade=False,
                )
            finally:
                bar_eng.dispose()

            assert len(bar_strat.observations) == n_b
            # Causal step: bar 0 (close d2+2s) sees d2 values; bar 2 (close d2+4s) sees updated d2+3s values
            assert bar_strat.observations[0]["oi"] == pytest.approx(12_500.0)
            assert bar_strat.observations[0]["ls"]["ratio"] == pytest.approx(1.45)
            assert bar_strat.observations[0]["fz"] == pytest.approx(2.15)
            assert bar_strat.observations[0]["bv"] == pytest.approx(80.0)
            assert bar_strat.observations[0]["sv"] == pytest.approx(20.0)
            assert bar_strat.observations[0]["sp"] == pytest.approx(0.10)
            assert bar_strat.observations[2]["oi"] == pytest.approx(13_200.0)
            assert bar_strat.observations[2]["fz"] == pytest.approx(2.75)
            assert len(bar_res.fills) == 1

            # Also verify a pure stream-only v3 1s freeze (partitions=[], matching FreezeService.freeze_bars) reads cleanly
            frz_stream_only = freeze_store.write_freeze_v3(
                fingerprint_payload={"symbols": [iid], "timeframe": "1s", "streamOnly": True},
                timeframe="1s",
                start_date="2025-02-01",
                end_date="2025-02-03",
                bars=None,
                info={
                    "instruments": [{**btc, "column": "BTCUSDT", "source": "binance"}],
                    "dailyAnnualization": 365,
                    "calendars": {"CRYPTO_24_7": {"timezone": "UTC", "dayStart": "00:00", "sessions": {"2025-02-02": [d2 // 1_000_000, d3 // 1_000_000]}}},
                },
                streams={"bars": stream_inputs["bars_1s"]},
            )
            stream_bars_df, _ = freeze_store.read_bars(frz_stream_only["freezeId"])
            assert len(stream_bars_df) == len(b_times)
            assert "buyVolume" in stream_bars_df.columns

            # 9) Verify ResearchData exposes order-flow & frozen extras cleanly
            loaded_bars, loaded_info = freeze_store.read_bars(fid)
            rd = ResearchData(
                loaded_bars,
                loaded_info,
                extras={"open_interest": freeze_store.read_extra(fid, "open_interest")},
                adjustment="raw",
            )
            assert rd.buy_volume["BTCUSDT"].iloc[0] == pytest.approx(80.0)
            assert rd.sell_volume["BTCUSDT"].iloc[0] == pytest.approx(20.0)
            assert rd.delta["BTCUSDT"].iloc[0] == pytest.approx(60.0)
            assert rd.spread["BTCUSDT"].iloc[0] == pytest.approx(0.10)
            assert rd.extra("open_interest")["byInstrument"][iid][0]["value"] == pytest.approx(12_500.0)
        finally:
            freeze_store.close()
            await market.close()

    _run(scenario())


# ── Chain 2: Market -> Quant two-stage paid precheck (60 US stocks, 1s) ───────


def test_e2e_market_to_quant_two_stage_paid_precheck_60_us_stocks_1s(tmp_path):
    async def scenario():
        usage_src = _UsageBilledStubSource(
            "databento",
            cost_usd=18.75,
            coverage_rows=[
                {
                    "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                    "kind": "bars",
                    "periods": [{"timeframe": "1s", "depth": "2020-01-01"}],
                }
            ],
        )
        market = Market(None, tmp_path / "mkt", sources=[usage_src])
        q_root = tmp_path / "quant"
        records = WorkRecords(q_root)
        run_store = RunStore(records)
        controller = RunController(run_store, None, None, tmp_path / "common")
        try:
            await market.start(load_catalogs=False)
            symbols = [f"STK{i:02d}" for i in range(60)]
            for sym in symbols:
                _make_us_equity(market, sym)

            bridge_ctx = _MarketBridgeCtx(market)
            services = SimpleNamespace(ctx=bridge_ctx, lists=None, freeze_store=None)
            strategy_obj = {
                "id": "obj-60-us-1s",
                "kind": "strategy",
                "name": "US 60-Stock 1s Momentum",
                "entry": "strategy.py",
                "version": 1,
                "workspaceId": "ws_e2e",
                "settings": {
                    "data": {
                        "symbols": symbols,
                        "timeframe": "1s",
                        "start": "2025-01-02",
                        "end": "2025-01-03",
                    },
                    "run": {"eventMode": "bars", "intrabar": "ohlc", "positionMode": "net"},
                },
            }
            user_call = SimpleNamespace(caller=SimpleNamespace(origin="user"), task_id="task-precheck")

            # Stage 1: RunController.start intercepts BEFORE _admit() creates any qrun record
            with pytest.raises(ContractError) as exc_info:
                await controller.start(
                    adapter=SimpleNamespace(kind="strategy"),
                    mode="single",
                    args={},
                    obj=strategy_obj,
                    services=services,
                    call=user_call,
                )

            err = exc_info.value
            assert err.code == "payment_required"
            assert err.execution == "not_started"
            assert err.effects == "none"
            q_contract = json.loads((REPO_ROOT / "modules/quant/public/contract.json").read_text(encoding="utf-8"))
            assert "payment_required" in q_contract["actions"]["start_run"]["errors"]
            assert "payment_required" in q_contract["actions"]["analyze_run"]["errors"]
            # Zero failed junk runs created in RunsDock!
            assert records.list("qrun") == []
            # Stage 1 MUST NOT call the provider's remote billable cost estimator (includeCost=False)
            assert usage_src.cost_calls == []

            remedy = err.details["remedy"]
            assert remedy["action"] == "market.fetch"
            assert remedy["view"] == "market.fetch_confirm"
            assert remedy["input"]["billing"] == "paid"
            assert remedy["props"]["paidSources"] == ["databento"]
            assert err.details["paidSources"] == ["databento"]
            assert "databento" in str(err)
            assert len(remedy["input"]["symbols"]) == 60
            assert set(remedy["input"]["symbols"]) == set(symbols)
            assert MarketFetchInput.model_validate(remedy["input"]).billing == "paid"

            # Validate Remedy.props strictly against Market's declared fetch_confirm JSON Schema
            market_manifest = json.loads((REPO_ROOT / "modules/market/talyx.module.json").read_text(encoding="utf-8"))
            fetch_confirm_schema = market_manifest["views"]["fetch_confirm"]["props"]
            jsonschema.validate(instance=remedy["props"], schema=fetch_confirm_schema)

            # Stage 2: user opens confirm modal -> estimate_fetch(includeCost=True) returns exact cost + valid Fetch input
            stage2_call = SimpleNamespace(workspace_id="ws_e2e", progress=None)
            stage2_est = await market.public.estimate_fetch(
                {**remedy["input"], "includeCost": True},
                stage2_call,
            )
            assert stage2_est["paidRequired"] is True
            assert stage2_est["estimatedCostUsd"] == pytest.approx(18.75)
            assert len(usage_src.cost_calls) == 1
            validated_fetch = MarketFetchInput.model_validate(stage2_est["remedy"]["input"])
            assert validated_fetch.billing == "paid"
            assert len(validated_fetch.symbols) == 60
        finally:
            records.close()
            await market.close()

    _run(scenario())


# ── Chain 3: Quant -> Chart Option A large markers sidecar + no cycle ─────────


def test_e2e_quant_to_chart_option_a_large_markers_sidecar_and_no_cycle(tmp_path):
    async def scenario():
        run_dir = tmp_path / "run_big_markers"
        (run_dir / "tables").mkdir(parents=True)
        n_fills = 25_000
        base_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
        times_ms = base_ms + np.arange(n_fills, dtype=np.int64) * 5_000  # ~1.45 days (<= 7d)
        fills_df = pd.DataFrame({
            "time": times_ms,
            "barOpenTime": times_ms,
            "instrumentId": "vi2_xau_test",
            "symbol": "XAUUSD",
            "side": ["buy" if i % 2 == 0 else "sell" for i in range(n_fills)],
            "price": 2650.0 + (np.arange(n_fills) % 50) * 0.05,
            "quantity": np.full(n_fills, 0.1, dtype=np.float64),
            "positionId": [str(1000 + (i // 2)) for i in range(n_fills)],
            "tag": ["entry:scalp" if i % 2 == 0 else "exit:tp" for i in range(n_fills)],
        })
        fills_df.to_parquet(run_dir / "tables" / "fills.parquet", index=False)
        (run_dir / "report.json").write_text(
            json.dumps({
                "work": {
                    "equity": [[int(times_ms[0]), 100_000.0], [int(times_ms[-1]), 104_250.0]],
                    "plots": [],
                }
            }),
            encoding="utf-8",
        )

        run_short = {
            "id": "run-big-short",
            "name": "XAU Tick Scalp (2d)",
            "directory": str(run_dir),
            "assetClass": "commodity",
            "symbols": {
                "instruments": [{"instrumentId": "vi2_xau_test", "displaySymbol": "XAUUSD", "assetClass": "commodity"}],
            },
            "settings": {
                "data": {"timeframe": "quotes", "start": "2025-01-01", "end": "2025-01-02"},
                "run": {"eventMode": "quotes", "positionMode": "ticket"},
            },
        }
        services = SimpleNamespace(run_store=None, freeze_store=None, ctx=None)

        # Case A: <= 7d pure-tick run -> auto display timeframe = "1s", Option A markerFile emitted
        res_short = await strategy_chart_layer.build_strategy_chart_layer(run_short, {}, services)
        layer_dict = res_short["data"]["layer"]
        assert layer_dict["timeframe"] == "1s"
        assert layer_dict["markers"] == []
        assert layer_dict["markerCount"] == n_fills
        assert layer_dict["markerFile"] is not None
        quant_marker_path = Path(layer_dict["markerFile"]["path"])
        assert quant_marker_path.is_file()

        # Hand off to real Chart LayerStore (validates ResearchLayer Pydantic schema + copies sidecar)
        validated = ResearchLayer.model_validate(layer_dict)
        chart_store = LayerStore(tmp_path / "chart_store")
        digest = chart_store.write(validated, module_data=run_dir)

        # Delete Quant's original marker file to prove Chart owns an independent durable sidecar
        quant_marker_path.unlink()
        assert not quant_marker_path.exists()

        # Viewport-sliced read from Chart's persisted sidecar
        win_start = int(times_ms[1_000])
        win_end = int(times_ms[1_200])
        sliced = chart_store.slice_markers(digest, start_ms=win_start, end_ms=win_end, limit=500)
        assert sliced["total"] == 201
        assert len(sliced["markers"]) == 201
        assert sliced["markers"][0]["positionId"] == "1500"
        assert sliced["markers"][0]["label"] == "entry:scalp"

        # Case B: 5d pure-tick run -> auto display timeframe = "5s" (stays <= Chart BAR_LIMIT 200k)
        mid_dir = tmp_path / "run_big_mid"
        (mid_dir / "tables").mkdir(parents=True)
        mid_times = np.array([base_ms, base_ms + 5 * 86_400_000], dtype=np.int64)
        pd.DataFrame({
            "time": mid_times,
            "barOpenTime": mid_times,
            "instrumentId": "vi2_xau_test",
            "symbol": "XAUUSD",
            "side": ["buy", "sell"],
            "price": [2650.0, 2670.0],
            "quantity": [0.1, 0.1],
        }).to_parquet(mid_dir / "tables" / "fills.parquet", index=False)
        run_mid = {**run_short, "id": "run-big-mid", "directory": str(mid_dir)}
        res_mid = await strategy_chart_layer.build_strategy_chart_layer(run_mid, {}, services)
        assert res_mid["data"]["layer"]["timeframe"] == "5s"

        # Case C: > 10d pure-tick run -> auto display timeframe = "1m"
        long_dir = tmp_path / "run_big_long"
        (long_dir / "tables").mkdir(parents=True)
        long_times = np.array([base_ms, base_ms + 14 * 86_400_000], dtype=np.int64)
        pd.DataFrame({
            "time": long_times,
            "barOpenTime": long_times,
            "instrumentId": "vi2_xau_test",
            "symbol": "XAUUSD",
            "side": ["buy", "sell"],
            "price": [2650.0, 2670.0],
            "quantity": [0.1, 0.1],
        }).to_parquet(long_dir / "tables" / "fills.parquet", index=False)
        run_long = {**run_short, "id": "run-big-long", "directory": str(long_dir)}
        res_long = await strategy_chart_layer.build_strategy_chart_layer(run_long, {}, services)
        assert res_long["data"]["layer"]["timeframe"] == "1m"

        # Verify module manifests remain strictly acyclic (no Chart -> Quant or Market -> Quant/Chart)
        q_man = json.loads((REPO_ROOT / "modules/quant/talyx.module.json").read_text(encoding="utf-8"))
        c_man = json.loads((REPO_ROOT / "modules/chart/talyx.module.json").read_text(encoding="utf-8"))
        m_man = json.loads((REPO_ROOT / "modules/market/talyx.module.json").read_text(encoding="utf-8"))
        assert "quant" not in (c_man.get("requires") or {})
        assert "quant" not in (m_man.get("requires") or {})
        assert "chart" not in (m_man.get("requires") or {})
        assert "market" in (q_man.get("requires") or {})

    _run(scenario())


# ── Chain 4: v0.3.90 in-place upgrade (Market v7->v8 + Quant v6->v7) ─────────


def test_e2e_v0390_in_place_upgrade_market_v7_to_v8_and_quant_v6_to_v7(tmp_path):
    async def scenario():
        mkt_root = tmp_path / "v0390_market"
        mkt_root.mkdir(parents=True)
        q_root = tmp_path / "v0390_quant"
        q_root.mkdir(parents=True)

        # --- Seed v0.3.90 Market (format 7) ---
        with sqlite3.connect(mkt_root / SOURCE_SETTINGS_FILE) as db, db:
            db.execute("CREATE TABLE sources (id TEXT PRIMARY KEY, settings TEXT NOT NULL)")
            db.execute("INSERT INTO sources VALUES (?, ?)", ("yfinance", json.dumps({"enabled": False})))
            db.execute("INSERT INTO sources VALUES (?, ?)", ("databento", json.dumps({"enabled": True})))
            db.execute("INSERT INTO sources VALUES (?, ?)", ("alpaca", json.dumps({"enabled": True})))

        store = SeriesStore(mkt_root)
        q_key = SeriesKey("vi2_mt5_eur", "quotes", "last", "continuous", None)
        q_folder = store.directory(q_key)
        q_folder.mkdir(parents=True, exist_ok=True)
        d1 = ns_of_date("2025-01-02")
        d2 = ns_of_date("2025-01-03")
        pq.write_table(
            pa.table({
                "time": pa.array([d1 + 1000, d1 + 2000, d2 + 1000], type=pa.int64()),
                "bid": pa.array([1.1000, 1.1001, 1.1050], type=pa.float64()),
                "ask": pa.array([1.1002, 1.1003, 1.1052], type=pa.float64()),
                "flags": pa.array([6, 6, 6], type=pa.int32()),
            }),
            q_folder / "2025-01.parquet",
        )
        (q_folder / "pointer.json").write_text(
            json.dumps({
                "version": 1,
                "revision": 3,
                "source": "mt5",
                "first": d1 + 1000,
                "last": d2 + 1000,
                "rows": 3,
                "parts": {"2025-01": "2025-01.parquet"},
                "spans": [[d1, d2 + DAY_NS, "have"]],
            }),
            encoding="utf-8",
        )

        mkt = Market(None, mkt_root, sources=[])
        eur_rec = _make_fx_instrument(mkt, "EURUSD", "mt5:DemoBroker")
        nospec_rec = _make_fx_instrument(mkt, "NO_SPEC", "mt5:DemoBroker")
        await mkt.close()

        DocumentStore(mkt_root, "mt5-cache").write(
            "specs-DemoBroker",
            {"server": "DemoBroker", "symbols": {"EURUSD": {"point": 0.00001, "digits": 5}}},
        )
        eur_key = SeriesKey(eur_rec["instrumentId"], "ohlcv", "last", "continuous", "1m")
        nospec_key = SeriesKey(nospec_rec["instrumentId"], "ohlcv", "last", "continuous", "1m")
        t_bar = ns_of_date("2025-01-02")
        for k in (eur_key, nospec_key):
            store.write(
                k,
                {
                    "time": np.array([t_bar, t_bar + 60 * NS], dtype=np.int64),
                    "close_time": np.array([t_bar + 60 * NS, t_bar + 120 * NS], dtype=np.int64),
                    "open": np.array([1.100, 1.102]),
                    "high": np.array([1.105, 1.106]),
                    "low": np.array([1.098, 1.100]),
                    "close": np.array([1.102, 1.105]),
                    "volume": np.array([10.0, 20.0]),
                    "spread": np.array([15.0, 20.0]),
                },
                source="mt5",
            )

        # --- Seed v0.3.90 Quant (format 6): legacy strategy qobject, v2 freeze, historical report ---
        records = WorkRecords(q_root)
        legacy_obj = {
            "id": "obj-legacy-v0390",
            "kind": "strategy",
            "name": "Legacy SMA Strategy",
            "workspaceId": "ws_legacy",
            "settings": {
                "data": {"symbols": ["AAPL"], "timeframe": "1d", "start": "2024-01-02"},
                "run": {"initialCash": 100_000.0},
            },
        }
        records.put("qobject", legacy_obj)
        records.close()

        frz_store = DataFreezeStore(q_root / "data-freeze")
        bar_ms = np.array([1_704_153_600_000 + i * 86_400_000 for i in range(6)], dtype=np.int64)
        v2_bars = pd.DataFrame({
            "instrumentId": "vi2_aapl_v0390",
            "column": "AAPL",
            "label": bar_ms,
            "time": bar_ms,
            "openAt": bar_ms,
            "closeAt": bar_ms + 86_400_000,
            "knownAt": bar_ms + 86_400_000,
            "open": [100.0, 101.0, 102.0, 103.0, 105.0, 106.0],
            "high": [102.0, 103.0, 104.0, 106.0, 107.0, 108.0],
            "low": [99.0, 100.0, 101.0, 102.0, 104.0, 105.0],
            "close": [101.0, 102.0, 103.0, 105.0, 106.0, 107.0],
            "volume": [1000.0] * 6,
            "mp": [1.0] * 6,
            "mv": [1.0] * 6,
        })
        v2_frz = frz_store.write_freeze(
            fingerprint_payload={"symbols": ["vi2_aapl_v0390"], "timeframe": "1d"},
            timeframe="1d",
            start_date="2024-01-02",
            end_date="2024-01-07",
            bars=v2_bars,
            info={"instruments": [{"instrumentId": "vi2_aapl_v0390", "column": "AAPL", "displaySymbol": "AAPL"}]},
        )
        v2_info_path = Path(v2_frz["infoPath"])
        v2_info_sha_before = _sha256_file(v2_info_path)
        frz_store.close()

        hist_report = q_root / "runs" / "run-hist-v0390" / "report.json"
        hist_report.parent.mkdir(parents=True)
        hist_report.write_text(json.dumps({"metrics": {"totalReturn": 0.142, "trades": 4}}), encoding="utf-8")
        hist_report_sha_before = _sha256_file(hist_report)

        # --- Execute both real upgrades (Market 7->8 and Quant 6->7) ---
        mkt_ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(mkt_root)})))
        quant_ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(q_root)})))
        await market_entry.upgrade_v8_hf_roles_and_spread(mkt_ctx)
        q_upgrade = await quant_formats.upgrade_v040_compat(quant_ctx)
        assert q_upgrade == {"formatVersion": 7, "updatedStrategyObjects": 1}

        # Verify Market v8 upgrade results & idempotency
        with sqlite3.connect(mkt_root / SOURCE_SETTINGS_FILE) as db:
            saved_src = {sid: json.loads(raw) for sid, raw in db.execute("SELECT id, settings FROM sources")}
        assert saved_src["yfinance"]["role"] == "disabled"
        assert saved_src["databento"]["role"] == "supplement"
        assert saved_src["alpaca"]["role"] == "preferred"

        fresh_mkt_store = SeriesStore(mkt_root)
        q_ptr = fresh_mkt_store.pointer(q_key)
        assert sorted(q_ptr["parts"]) == ["2025-01-02", "2025-01-03"]
        assert len(fresh_mkt_store.read(q_key)["time"]) == 3
        assert fresh_mkt_store.read(eur_key)["spread"].tolist() == pytest.approx([0.00015, 0.00020])
        assert np.all(np.isnan(fresh_mkt_store.read(nospec_key)["spread"]))

        # Idempotent re-run must not re-scale spreads
        await market_entry.upgrade_v8_hf_roles_and_spread(mkt_ctx)
        assert SeriesStore(mkt_root).read(eur_key)["spread"].tolist() == pytest.approx([0.00015, 0.00020])

        # Verify Quant v7 upgrade results & zero mutation of v2 freeze / historical report
        reopened = WorkRecords(q_root)
        try:
            upgraded_obj = reopened.get("qobject", "obj-legacy-v0390")
            assert upgraded_obj["settings"]["run"]["eventMode"] == "bars"
            assert upgraded_obj["settings"]["run"]["intrabar"] == "ohlc"
            assert upgraded_obj["settings"]["run"]["positionMode"] == "net"
            assert upgraded_obj["settings"]["run"]["latencyMs"] == 0
        finally:
            reopened.close()
        assert _sha256_file(v2_info_path) == v2_info_sha_before
        assert _sha256_file(hist_report) == hist_report_sha_before

        # Run a zero-modification v0.3.90 legacy strategy script on the untouched v2 freeze via Rust engine
        frz_read = DataFreezeStore(q_root / "data-freeze")
        try:
            bars_after, _ = frz_read.read_bars(v2_frz["freezeId"])
        finally:
            frz_read.close()
        n = len(bars_after)
        spec = InstrumentSpec(symbol="AAPL", instrument_id="vi2_aapl_v0390", market="US", asset_class="equity")
        md = build_market_data(
            specs=[spec],
            open_times_ns=bars_after["openAt"].to_numpy(dtype=np.int64) * 1_000_000,
            close_times_ns=bars_after["closeAt"].to_numpy(dtype=np.int64) * 1_000_000,
            raw_open=bars_after["open"].to_numpy(dtype=np.float64).reshape(n, 1),
            raw_high=bars_after["high"].to_numpy(dtype=np.float64).reshape(n, 1),
            raw_low=bars_after["low"].to_numpy(dtype=np.float64).reshape(n, 1),
            raw_close=bars_after["close"].to_numpy(dtype=np.float64).reshape(n, 1),
            raw_volume=bars_after["volume"].to_numpy(dtype=np.float64).reshape(n, 1),
        )

        class _LegacyV0390Strategy:
            def on_bar(self, ctx, bar):
                closes = ctx.history.closes(bar.symbol, 2)
                if len(closes) == 2 and closes[-1] > closes[-2] and ctx.portfolio.position(bar.symbol).qty == 0:
                    ctx.broker.buy(bar.symbol, 10.0)

        eng = RustClockEngine(md, _LegacyV0390Strategy(), EngineConfig(initial_capital=100_000.0))
        try:
            res = eng.run()
        finally:
            eng.dispose()
        assert len(res.fills) == 1
        assert res.final_equity > 100_000.0

    _run(scenario())


# ── Chain 5: Migration HF skip, verify_on_ticks, tick gap exits, ai.docs & examples ──


def test_e2e_migration_skip_hf_verify_on_ticks_tick_gap_exits_and_ai_migration_guide(tmp_path):
    async def scenario():
        # --- Part A: Profile migration skips >50 MiB HF freeze, preserves config & small bars, warns on post_import ---
        src_data = tmp_path / "mig_src" / "data"
        src_user = tmp_path / "mig_src" / "user"
        src_data.mkdir(parents=True)
        (src_user / "common").mkdir(parents=True)

        rec_store = WorkRecords(src_data)
        rec_store.put("qobject", {"id": "obj-keep", "kind": "strategy", "name": "KeepMe", "settings": {}})
        rec_store.close()

        # Small 1d freeze (must be preserved)
        small_frz = src_data / "data-freeze" / "frz_smallbar001"
        small_frz.mkdir(parents=True)
        (small_frz / "info.json").write_text(json.dumps({"schemaVersion": 2, "timeframe": "1d"}), encoding="utf-8")
        (small_frz / "bars-0.parquet").write_bytes(b"small-bars")

        # Oversized >50 MiB HF quotes freeze (metadata kept, >50 MiB stream file skipped)
        big_frz = src_data / "data-freeze" / "frz_bighf001"
        big_frz.mkdir(parents=True)
        (big_frz / "info.json").write_text(
            json.dumps({
                "schemaVersion": 3,
                "timeframe": "quotes",
                "start": "2025-01-01",
                "end": "2025-01-31",
                "streams": {"quotes": [{"file": "stream-quotes-0.parquet", "kind": "quotes"}]},
            }),
            encoding="utf-8",
        )
        big_file = big_frz / "stream-quotes-0.parquet"
        with big_file.open("wb") as fh:
            fh.seek(51 * 1024 * 1024)
            fh.write(b"\x00")
        assert big_file.stat().st_size > quant_migration.HF_FREEZE_SKIP_BYTES

        bundle_dir = tmp_path / "mig_bundle"
        src_ctx = SimpleNamespace(
            platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(src_data), "userDir": str(src_user)}))
        )
        meta = await quant_migration.export_bundle(src_ctx, bundle_dir, ["library_snapshots"])
        skipped = meta.metadata.get("skippedHighFreqFreezes") or []
        assert len(skipped) == 1
        assert skipped[0]["freezeId"] == "frz_bighf001"
        assert (bundle_dir / "data" / "work-records.sqlite3").is_file()
        assert (bundle_dir / "data" / "data-freeze" / "frz_smallbar001" / "bars-0.parquet").is_file()
        assert (bundle_dir / "data" / "data-freeze" / "frz_bighf001" / "info.json").is_file()
        assert not (bundle_dir / "data" / "data-freeze" / "frz_bighf001" / "stream-quotes-0.parquet").exists()

        # Import target calls post_import and surfaces a clear warning
        dst_data = bundle_dir / "data"
        dst_user = bundle_dir / "user"
        dst_ctx = SimpleNamespace(
            platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(dst_data), "userDir": str(dst_user)}))
        )
        post_report = await quant_migration.post_import(
            dst_ctx,
            PostImportContext(
                sourceDataDir=str(src_data),
                sourceUserDir=str(src_user),
                sourceModuleDataDir=str(src_data),
                sourceModuleUserDir=str(src_user),
                includedExtras=["library_snapshots"],
                moduleMetadata=meta.metadata,
            ),
        )
        assert any("high-frequency" in w.lower() or "50 mib" in w.lower() for w in post_report.warnings)

        # --- Part B: verify_on_ticks writes analyses/verify_on_ticks.json without touching report.json ---
        vot_frz_store = DataFreezeStore(tmp_path / "vot_freezes")
        try:
            d0 = ns_of_date("2025-03-01")
            q_pq = tmp_path / "vot_quotes.parquet"
            pq.write_table(
                pa.table({
                    "time": pa.array([d0 + i * NS for i in range(1, 6)], type=pa.int64()),
                    "bid": pa.array([100.0, 100.5, 101.0, 101.5, 102.0], type=pa.float64()),
                    "ask": pa.array([100.1, 100.6, 101.1, 101.6, 102.1], type=pa.float64()),
                    "flags": pa.array([6] * 5, type=pa.int32()),
                }),
                q_pq,
            )
            vot_frz = vot_frz_store.write_freeze_v3(
                fingerprint_payload={"symbols": ["vi2_vot_eur"], "timeframe": "quotes"},
                timeframe="quotes",
                start_date="2025-03-01",
                end_date="2025-03-02",
                info={
                    "instruments": [
                        {
                            "instrumentId": "vi2_vot_eur",
                            "column": "EURUSD",
                            "symbol": "EURUSD",
                            "displaySymbol": "EURUSD",
                            "venueId": "FX",
                            "assetClass": "fx",
                            "marketType": "spot",
                            "calendarId": "FX_24_5",
                        }
                    ],
                    "dailyAnnualization": 252,
                },
                streams={
                    "quotes": [
                        {
                            "srcPath": str(q_pq),
                            "instrumentId": "vi2_vot_eur",
                            "kind": "quotes",
                            "rows": 5,
                            "startNs": d0 + NS,
                            "endNs": d0 + 5 * NS,
                        }
                    ]
                },
            )
            vot_run_dir = tmp_path / "vot_run"
            vot_run_dir.mkdir()
            orig_report = vot_run_dir / "report.json"
            orig_report.write_text(json.dumps({"metrics": {"totalReturn": 0.015, "trades": 1}}), encoding="utf-8")
            orig_report_sha = _sha256_file(orig_report)

            strat_src = (
                "class VerifyStrat:\n"
                "    def __init__(self):\n"
                "        self.bought = False\n"
                "    def on_tick(self, ctx, tick):\n"
                "        if not self.bought:\n"
                "            ctx.broker.buy(tick.symbol, 1.0)\n"
                "            self.bought = True\n"
            )
            vot_run = {
                "id": "run-vot-1",
                "name": "EURUSD Bar Run",
                "objectId": "obj-eur",
                "objectKind": "strategy",
                "runKind": "single",
                "metrics": {"totalReturn": 0.015, "trades": 1},
            }
            vot_out = await strategy_compute._analyze_verify_on_ticks(
                {"verifyFreezeId": vot_frz["freezeId"], "tickKind": "quotes"},
                vot_run,
                SimpleNamespace(freeze_store=vot_frz_store),
                {"run": {"initialCash": 10_000.0}, "params": {}},
                vot_frz["freezeId"],
                vot_run_dir,
                None,
                strat_src,
                "strategy.py",
                str(tmp_path),
            )
            vot_file = vot_run_dir / "analyses" / "verify_on_ticks.json"
            assert vot_file.is_file()
            assert _sha256_file(orig_report) == orig_report_sha
            saved_vot = json.loads(vot_file.read_text(encoding="utf-8"))
            assert saved_vot["computed"] is True
            assert saved_vot["ticksProcessed"] == 5
            assert vot_out["kind"] == "verify_on_ticks"
        finally:
            vot_frz_store.close()

        # --- Part C: Real tick coverage gap raises structured 3-exit block (through live market.public.coverage) ---
        fx_quotes_src = _UsageBilledStubSource(
            "dukascopy",
            cost_usd=0.0,
            coverage_rows=[
                {
                    "scope": {"markets": ["FX"], "assetClasses": ["fx"]},
                    "kind": "quotes",
                    "periods": [{"timeframe": None, "depth": "2020-01-01"}],
                }
            ],
        )
        fx_quotes_src.paid = False
        fx_quotes_src.usage_billed = False
        gap_mkt = Market(None, tmp_path / "gap_mkt", sources=[fx_quotes_src])
        try:
            await gap_mkt.start(load_catalogs=False)
            eur = _make_fx_instrument(gap_mkt, "EURUSD", "FX")
            q_s = market_data_series(MarketInstrument.from_wire(eur), "quotes")
            qk = SeriesKey(eur["instrumentId"], "quotes", "last", q_s.sessionScope, None)
            d_late = ns_of_date("2025-01-10")
            gap_mkt.store.write(
                qk,
                {
                    "time": np.array([d_late + NS, d_late + 2 * NS], dtype=np.int64),
                    "bid": np.array([1.10, 1.11]),
                    "ask": np.array([1.101, 1.111]),
                    "flags": np.array([6, 6], dtype=np.int32),
                },
                source="dukascopy",
                fetched=[(d_late, d_late + DAY_NS)],
            )
            with pytest.raises(ContractError) as gap_exc:
                await data_freeze.validate_real_tick_coverage(
                    _MarketBridgeCtx(gap_mkt),
                    [eur],
                    tick_kind="quotes",
                    start="2025-01-02",
                    end="2025-01-12",
                )
            assert gap_exc.value.code == "no_data"
            assert gap_exc.value.details["code"] == "tick_coverage_gap"
            assert gap_exc.value.details["suggestedStart"] == "2025-01-10"
            exit_ids = [item["id"] for item in gap_exc.value.details["exits"]]
            assert exit_ids == ["fill_missing_ticks", "shrink_start", "switch_to_bars_or_magnifier"]
        finally:
            await gap_mkt.close()

        # --- Part D: ai.docs indexing & execution of both runnable Pine/MQL5 migration examples ---
        quant_mod_dir = REPO_ROOT / "modules" / "quant"
        manifest = catalog.read_manifest(quant_mod_dir)
        guide_doc = catalog.read_guide(quant_mod_dir, manifest["ai"]["guide"])
        docs_map = catalog.read_docs(quant_mod_dir, manifest["ai"]["docs"])
        guide_body = guide_doc["text"]
        assert guide_body is not None and len(guide_body) <= 2500
        assert "Nautilus" not in guide_body
        assert set(docs_map) == {"strategy", "market-rules", "research", "migration"}
        mig_doc = docs_map["migration"]["text"]
        assert "DonchianAtrBreakout" in mig_doc and "XauTicketScalperEA" in mig_doc

        # Extract the two runnable Python examples from migration_pine_mql5.md and execute them on real Rust engine
        py_blocks = re.findall(r"```python\n(.*?)```", mig_doc, flags=re.DOTALL)
        pine_code = next(b for b in py_blocks if "class DonchianAtrBreakout" in b)
        mql_code = next(b for b in py_blocks if "class XauTicketScalperEA" in b)

        pine_params = {"entry_len": 5, "exit_len": 4, "atr_len": 5, "risk_pct": 1.0, "trail_mult": 1.5}
        pine_strat = instantiate_strategy_from_source(pine_code, pine_params, filename="pine_example.py")
        n_bars = 25
        t0_ns = ns_of_date("2025-01-02")
        o_ns = t0_ns + np.arange(n_bars, dtype=np.int64) * DAY_NS
        c_ns = o_ns + DAY_NS
        prices = np.concatenate([np.full(10, 100.0), np.linspace(102.0, 130.0, 10), np.linspace(128.0, 110.0, 5)])
        pine_md = build_market_data(
            specs=[InstrumentSpec(symbol="AAPL", instrument_id="vi2_aapl_doc", market="US", asset_class="equity")],
            open_times_ns=o_ns,
            close_times_ns=c_ns,
            raw_open=(prices - 0.5).reshape(n_bars, 1),
            raw_high=(prices + 1.0).reshape(n_bars, 1),
            raw_low=(prices - 1.0).reshape(n_bars, 1),
            raw_close=prices.reshape(n_bars, 1),
            raw_volume=np.full((n_bars, 1), 10_000.0),
        )
        pine_eng = RustClockEngine(
            pine_md,
            pine_strat,
            EngineConfig(initial_capital=100_000.0, params=pine_params),
        )
        try:
            pine_res = pine_eng.run()
        finally:
            pine_eng.dispose()
        assert len(pine_res.fills) >= 1

        mql_params = {"lots": 0.1, "sl_dist": 4.0, "tp_dist": 6.0, "be_trigger": 2.0, "max_spread": 0.5}
        mql_strat = instantiate_strategy_from_source(mql_code, mql_params, filename="mql5_example.py")
        xau_spec = InstrumentSpec(
            symbol="XAUUSD",
            instrument_id="vi2_xau_doc",
            market="MT5_CFD",
            asset_class="metal",
            calendar_id="FX_24_5",
            contract_multiplier=100.0,
            qty_step=0.01,
            min_qty=0.01,
            price_tick=0.01,
        )
        # Synthesize 3 minutes of rising XAUUSD quotes (triggers 1m bar close, EMA crossover, bracket entry, breakeven modify)
        xau_pq = tmp_path / "xau_doc_quotes.parquet"
        n_ticks = 180
        tick_t = t0_ns + np.arange(n_ticks, dtype=np.int64) * NS
        tick_bid = 2650.0 + np.linspace(0.0, 8.0, n_ticks)
        pq.write_table(
            pa.table({
                "time": pa.array(tick_t, type=pa.int64()),
                "bid": pa.array(tick_bid, type=pa.float64()),
                "ask": pa.array(tick_bid + 0.20, type=pa.float64()),
                "flags": pa.array([6] * n_ticks, type=pa.int32()),
            }),
            xau_pq,
        )
        mql_cfg = EngineConfig(
            initial_capital=100_000.0,
            event_mode="quotes",
            position_mode="ticket",
            params={"lots": 0.1, "sl_dist": 4.0, "tp_dist": 6.0, "be_trigger": 2.0, "max_spread": 0.5},
        )
        mql_eng = RustClockEngine(None, mql_strat, mql_cfg, specs=[xau_spec])
        try:
            # Must succeed with default record_history=False (streaming indicators update independently)
            mql_res = mql_eng.run_tick_parquet([(str(xau_pq), 0)], is_trade=False)
        finally:
            mql_eng.dispose()
        assert len(mql_res.fills) >= 1

    _run(scenario())
