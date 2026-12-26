"""Unit tests for v0.4.0 Phase 1 Block 1A-1: Market core skeleton, single-source 3-role model,
conflict/billing safety rules, 1s high-frequency landmine fixes, format 7 -> 8 upgrade,
and end-to-end zero-copy delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from modules.market.backend import bar_gaps, bars, calendars, capabilities, routing
from modules.market.backend import entry as market_entry
from modules.market.backend import migration as market_migration
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, ns_of_date
from modules.market.backend.microstructure_parts import storage as micro_storage
from modules.market.backend.models import Remedy
from modules.market.backend.source_settings import FILE as SOURCE_SETTINGS_FILE
from modules.market.backend.source_settings import migrate_enabled_to_role
from modules.market.backend.sources.base import History, Source, Target
from modules.market.backend.sources.databento import DatabentoSource
from modules.market.backend.store import (
    TABLE_CACHE_MAX_PART_ROWS,
    DocumentStore,
    SeriesKey,
    SeriesStore,
    partition_unit,
)
from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series


def run(coro):
    return asyncio.run(coro)


def _us_record(market: Market, symbol: str = "AAPL") -> dict:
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
        name=f"{symbol} Inc.",
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _fx_record(market: Market, symbol: str = "EURUSD", venue: str = "FX") -> dict:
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


def _period(timeframe: str | None, depth: str, **extra) -> dict:
    row: dict = {"depth": depth, **extra}
    if timeframe is not None:
        row["timeframe"] = timeframe
    return row


def _archive(unit: str, start_from: str, *, day_zone: str = "+00:00", price_bases: list[str] | None = None) -> dict:
    return {
        "unit": unit,
        "from": start_from,
        "until": None,
        "dayZone": day_zone,
        "priceBases": price_bases or ["last"],
        "publishDelay": "PT0S",
    }


def _daily_bars(start_day: str, count: int, price: float = 100.0) -> dict[str, np.ndarray]:
    t0 = ns_of_date(start_day)
    times = np.arange(count, dtype=np.int64) * DAY_NS + t0
    vals = np.full(count, price, dtype=np.float64)
    return {
        "time": times,
        "close_time": times + DAY_NS,
        "open": vals.copy(),
        "high": vals + 1.0,
        "low": vals - 1.0,
        "close": vals.copy(),
        "volume": np.full(count, 1_000.0, dtype=np.float64),
    }


class StubSource(Source):
    """Configurable stub data source for deterministic routing, billing, and conflict tests."""

    def __init__(
        self,
        source_id: str,
        *,
        name: str | None = None,
        paid: bool = False,
        usage_billed: bool = False,
        credentials: str = "none",
        key_configured: bool = False,
        default_role: str | None = None,
        coverage_rows: list[dict] | None = None,
        cost_usd: float = 0.25,
        history_fn=None,
    ):
        self.id = source_id
        self.name = name or source_id.title()
        self.paid = paid
        self.usage_billed = usage_billed
        self.credentials = credentials
        self.key_configured = key_configured
        self.settings = {}
        self.secret_settings = ("apiKey",) if credentials != "none" else ()
        self._default_role = default_role
        self._rows = coverage_rows or []
        self._cost_usd = cost_usd
        self._history_fn = history_fn
        self.cost_calls: list[tuple] = []
        self.history_calls: list[tuple] = []
        desc = {
            "sourceIds": [self.id],
            "name": self.name,
            "paid": self.paid,
            "usageBilled": self.usage_billed,
            "credentials": self.credentials,
            "supports": ["history"],
            "settings": [{"name": "apiKey", "type": "string", "secret": True}] if self.credentials != "none" else [],
        }
        if self._default_role is not None:
            desc["defaultRole"] = self._default_role
        self.descriptor = desc

    async def load_secrets(self, source_id: str) -> None:
        return None

    async def describe(self, source_id: str) -> dict:
        return {
            "rows": [{"live": "none", **row} for row in self._rows],
            "concurrency": 2,
            "requestsPerMinute": 60,
            "plan": "paid" if self.paid else "free",
            "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }

    accepts_billing_policy = True

    async def estimate_cost(self, source_id, symbols, timeframe, start, end, *, kind="bars", targets=None):
        self.cost_calls.append((kind, timeframe, list(symbols), start, end, targets))
        return float(self._cost_usd)

    async def history(
        self,
        source_id,
        target,
        kind,
        timeframe,
        price_basis,
        start,
        end,
        archive=None,
        *,
        billing: routing.BillingPolicy = routing.FREE_BILLING,
    ):
        self.history_calls.append((target.instrument["symbol"], kind, timeframe, start, end, archive))
        if self._history_fn is not None:
            return self._history_fn(source_id, target, kind, timeframe, price_basis, start, end, archive)
        if self.usage_billed and not billing.is_paid:
            raise MarketError(
                "payment_required",
                "Usage-billed history requires confirmation",
                source_id=source_id,
                status=402,
            )
        t0 = start
        step = 10**9 if timeframe == "1s" else DAY_NS
        return History(
            columns={
                "time": np.array([t0], dtype=np.int64),
                "close_time": np.array([t0 + step], dtype=np.int64),
                "open": np.array([150.0]),
                "high": np.array([151.0]),
                "low": np.array([149.0]),
                "close": np.array([150.5]),
                "volume": np.array([500.0]),
            },
        )


# ── 1. Single-source 3-role model, ranking & disabled double interception ────


def test_three_roles_default_derivation_ranking_and_disabled_interception(tmp_path):
    async def scenario():
        sub_paid = StubSource(
            "sub_paid",
            paid=True,
            credentials="required",
            key_configured=True,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2015-01-01")], "delisted": True}
            ],
        )
        free_key = StubSource(
            "free_key",
            paid=False,
            credentials="required",
            key_configured=True,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2020-01-01")], "delisted": False}
            ],
        )
        free_keyless_deeper = StubSource(
            "free_nokey",
            paid=False,
            credentials="none",
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2000-01-01")], "delisted": True}
            ],
        )
        unkeyed_optional_paid = StubSource(
            "opt_paid_nokey",
            paid=True,
            credentials="optional",
            key_configured=False,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2010-01-01")]}
            ],
        )
        ext_supplement = StubSource(
            "ext_supp",
            paid=False,
            credentials="none",
            default_role="supplement",
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "1990-01-01")]}
            ],
        )
        usage_src = StubSource(
            "usage_src",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2018-01-01")], "delisted": True}
            ],
        )

        market = Market(
            None,
            tmp_path,
            sources=[sub_paid, free_key, free_keyless_deeper, unkeyed_optional_paid, ext_supplement, usage_src],
        )
        try:
            await market.start(load_catalogs=False)
            rec = _us_record(market, "AAPL")

            # Default roles derived strictly from declarations (zero hardcoded source IDs).
            assert market.registry.role("sub_paid") == "preferred"
            assert market.registry.role("free_key") == "preferred"
            assert market.registry.role("free_nokey") == "preferred"
            assert market.registry.role("opt_paid_nokey") == "supplement"
            assert market.registry.role("ext_supp") == "supplement"
            assert market.registry.role("usage_src") == "supplement"

            # Ranking order: subscription paid > free tier (delisted & deeper wins across keyless vs free-key) > supplement.
            ranked_ids = [sid for sid, _ in market.registry.rank(rec, "bars", "1d", history=True)]
            assert ranked_ids[:3] == ["sub_paid", "free_nokey", "free_key"]
            assert set(ranked_ids[3:]) == {"usage_src", "opt_paid_nokey", "ext_supp"}

            # write_source op="set_role" and backward-compatible enable/disable.
            await market.admin.write({"operation": {"op": "disable", "source": "usage_src"}})
            assert market.registry.role("usage_src") == "disabled"
            await market.admin.write({"operation": {"op": "enable", "source": "usage_src"}})
            # Re-enabling a usage-billed source MUST restore it to supplement, never preferred.
            assert market.registry.role("usage_src") == "supplement"

            # Double interception on disabled source:
            # 1) Registry.call raises source_unavailable
            # 2) Data.source_for returns None, while existing local cache stays readable offline.
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d", adjustment="raw")
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", series.sessionScope, "1d")
            market.store.write(
                key,
                _daily_bars("2024-06-03", 3, price=123.0),
                source="free_nokey",
                fetched=[(ns_of_date("2024-06-03"), ns_of_date("2024-06-06"))],
            )
            await market.admin.write({"operation": {"op": "set_role", "source": "free_nokey", "role": "disabled"}})
            assert market.registry.role("free_nokey") == "disabled"

            with pytest.raises(MarketError) as exc_info:
                await market.registry.call(
                    "free_nokey",
                    "history",
                    Target(rec, []),
                    "bars",
                    "1d",
                    ns_of_date("2024-06-03"),
                    ns_of_date("2024-06-06"),
                )
            assert exc_info.value.code == "source_unavailable"

            # Disable all other sources too so source_for has no fallback.
            for sid in ("sub_paid", "free_key", "opt_paid_nokey", "ext_supp", "usage_src"):
                market.registry.set_role(sid, "disabled")
            assert market.data.source_for(rec, "bars", "1d", key) is None
            page = await market.data.read(
                {
                    "instrument": rec,
                    "series": series.to_dict(),
                    "start": str(ns_of_date("2024-06-03")),
                    "end": str(ns_of_date("2024-06-06")),
                }
            )
            assert len(page["columns"]["time"]) == 3
            assert float(page["columns"]["close"][0]) == pytest.approx(123.0)
        finally:
            await market.close()

    run(scenario())


# ── 2. Four hard rules: conflicts, atomic upgrade, no downgrade, 98% overlap ─


def test_conflict_policies_atomic_upgrade_and_no_auto_downgrade(tmp_path):
    async def scenario():
        sub_shallow = StubSource(
            "sub_shallow",
            paid=True,
            credentials="required",
            key_configured=True,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2020-01-01")]}
            ],
        )
        free_deep = StubSource(
            "free_deep",
            paid=False,
            credentials="none",
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2000-01-01")]}
            ],
        )
        usage_paid = StubSource(
            "usage_paid",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            coverage_rows=[
                {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2018-01-01")]}
            ],
        )

        market = Market(None, tmp_path, sources=[sub_shallow, free_deep, usage_paid])
        try:
            await market.start(load_catalogs=False)
            rec = _us_record(market, "AAPL")
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d", adjustment="raw")
            req_start = ns_of_date("2015-01-01")

            # Depth conflict: preferred sub_shallow starts 2020-01-01, free_deep reaches 2000-01-01.
            p_keep = market.data.plan(rec, series, req_start, conflict_policy="keep_preferred")
            assert p_keep.source_id == "sub_shallow"
            assert p_keep.conflict is None

            p_deeper = market.data.plan(rec, series, req_start, conflict_policy="prefer_deeper")
            assert p_deeper.source_id == "free_deep"
            assert p_deeper.selection_reason is not None
            assert "Sub_Shallow" in p_deeper.selection_reason

            p_report = market.data.plan(rec, series, req_start, conflict_policy="report")
            assert p_report.source_id == "sub_shallow"
            assert p_report.conflict is not None
            assert p_report.conflict["code"] == "source_depth_conflict"
            assert {opt["sourceId"] for opt in p_report.conflict["options"]} == {"sub_shallow", "free_deep"}

            # Explicit source override & replace_source works cleanly.
            p_override = market.data.plan(
                rec, series, req_start, source_override="free_deep", replace_source=True
            )
            assert p_override.source_id == "free_deep"
            assert p_override.replace_source is None  # no prior cached rows yet

            # Usage-billed source promoted to preferred STILL raises 402 payment_required with unified Remedy.
            market.registry.set_role("usage_paid", "preferred")
            p_usage = market.data.plan(
                rec, series, ns_of_date("2024-06-03"), source_override="usage_paid"
            )
            with pytest.raises(MarketError) as pay_exc:
                await market.data.fill(p_usage, ns_of_date("2024-06-03"), ns_of_date("2024-06-05"))
            assert pay_exc.value.code == "payment_required"
            assert pay_exc.value.status == 402
            remedy = pay_exc.value.problem()["remedy"]
            assert remedy["action"] == "market.fetch"
            assert remedy["view"] == "market.fetch_confirm"
            assert remedy["input"]["billing"] == "paid"

            # Verify Remedy pydantic model accepts both action+input and optional view+props.
            model = Remedy.model_validate(remedy)
            assert model.action == "market.fetch"
            assert model.view == "market.fetch_confirm"

            # admin.moves() safety rules:
            # (a) NEVER overwrite a usage_billed (Databento) cache with a free source.
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", series.sessionScope, "1d")
            market.store.write(
                key,
                _daily_bars("2024-06-03", 5, price=200.0),
                source="usage_paid",
                fetched=[(ns_of_date("2024-06-03"), ns_of_date("2024-06-08"))],
            )
            market.registry.set_role("usage_paid", "supplement")
            assert market.admin.moves() == []

            # (b) NEVER truncate a deeper free cache (2015..2024) when a shallower subscription source (2020+) ranks higher.
            market.store.replace(
                key,
                _daily_bars("2015-01-05", 5, price=50.0),
                [[ns_of_date("2015-01-05"), ns_of_date("2015-01-10"), "have"]],
                "free_deep",
            )
            assert market.admin.moves() == []

            # (c) NEVER auto-downgrade a subscription paid cache to a free source when paid is disabled.
            market.store.replace(
                key,
                _daily_bars("2024-06-03", 5, price=210.0),
                [[ns_of_date("2024-06-03"), ns_of_date("2024-06-08"), "have"]],
                "sub_shallow",
            )
            market.registry.set_role("sub_shallow", "disabled")
            assert market.admin.moves() == []

            # (d) Shallow free cache upgrades atomically when deeper free source is requested further back.
            market.registry.set_role("free_deep", "preferred")
            shallow_free = StubSource(
                "free_shallow",
                paid=False,
                credentials="none",
                coverage_rows=[
                    {"kind": "bars", "scope": {"markets": ["US"]}, "periods": [_period("1d", "2023-01-01")]}
                ],
            )
            market.registry.add(shallow_free)
            await market.registry.refresh("free_shallow")
            market.store.replace(
                key,
                _daily_bars("2024-06-03", 3, price=100.0),
                [[ns_of_date("2024-06-03"), ns_of_date("2024-06-06"), "have"]],
                "free_shallow",
            )
            p_upgrade = market.data.plan(rec, series, ns_of_date("2020-01-01"))
            assert p_upgrade.source_id == "free_deep"
            assert p_upgrade.replace_source == "free_shallow"
            fill_up = await market.data.fill(p_upgrade, ns_of_date("2020-01-02"), ns_of_date("2020-01-05"))
            assert fill_up.problem is None
            assert market.store.pointer(key)["source"] == "free_deep"
        finally:
            await market.close()

    run(scenario())


def test_store_switch_source_98_percent_overlap_tolerance(tmp_path):
    store = SeriesStore(tmp_path)
    key = SeriesKey("vi2_overlap", "ohlcv", "last", "regular", "1d")
    old_bars = _daily_bars("2024-01-01", 100, price=10.0)
    store.write(
        key,
        old_bars,
        source="old_src",
        fetched=[(int(old_bars["time"][0]), int(old_bars["time"][-1]) + DAY_NS)],
    )
    # 99/100 overlap (99% >= 98%) -> accepted.
    new_99 = {k: v[:99] for k, v in _daily_bars("2024-01-01", 100, price=11.0).items()}
    assert store.switch_source(
        key,
        new_99,
        [[int(new_99["time"][0]), int(new_99["time"][-1]) + DAY_NS, "have"]],
        "new_src",
    )
    assert store.pointer(key)["source"] == "new_src"

    # 90/99 overlap (90.9% < 98%) -> rejected.
    new_90 = {k: v[:90] for k, v in _daily_bars("2024-01-01", 99, price=12.0).items()}
    assert not store.switch_source(
        key,
        new_90,
        [[int(new_90["time"][0]), int(new_90["time"][-1]) + DAY_NS, "have"]],
        "worse_src",
    )
    assert store.pointer(key)["source"] == "new_src"


# ── 3. Billing safety, Databento fixes, maxCostUsd & Agent funds guard ───────


def test_estimate_fetch_fast_mode_disjoint_gaps_max_cost_and_paid_resume(tmp_path):
    async def scenario():
        usage_src = StubSource(
            "usage_db",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            cost_usd=0.60,
            coverage_rows=[
                {
                    "kind": "bars",
                    "scope": {"markets": ["US"]},
                    "periods": [
                        _period(
                            "1d",
                            "2020-01-01",
                            downloadBytesPerDay=4096,
                            diskBytesPerDay=1024,
                        )
                    ],
                }
            ],
        )
        market = Market(None, tmp_path, sources=[usage_src])
        try:
            await market.start(load_catalogs=False)
            rec = _us_record(market, "AAPL")
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d", adjustment="raw")
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", series.sessionScope, "1d")
            # Pre-store middle span so requested [2024-06-01, 2024-06-20) has TWO disjoint gaps!
            market.store.write(
                key,
                _daily_bars("2024-06-08", 4, price=180.0),
                source="usage_db",
                fetched=[(ns_of_date("2024-06-08"), ns_of_date("2024-06-12"))],
            )
            params = {
                "targets": [{"instrument": rec}],
                "kinds": [{"kind": "bars", "timeframe": "1d"}],
                "billing": "paid",
                "start": "2024-06-03",
                "end": "2024-06-18",
                "environment": "production",
            }

            # 1) includeCost=False fast local routing check: zero remote estimate_cost calls.
            job = await market.jobs.prepare(params, market.jobs.key(params), workspace_id="ws1")
            fast_est = await market.jobs.estimate(job, include_cost=False)
            assert usage_src.cost_calls == []
            assert fast_est["estimatedCostUsd"] is None
            assert fast_est["paidSources"] == ["usage_db"]
            assert fast_est["estimatedDownloadBytes"] > fast_est["estimatedBytes"]

            # 2) includeCost=True: queries EACH disjoint gap separately and passes Target objects.
            full_est = await market.jobs.estimate(job, include_cost=True)
            assert len(usage_src.cost_calls) == 2
            assert all(call[5] and isinstance(call[5][0], Target) for call in usage_src.cost_calls)
            assert full_est["estimatedCostUsd"] == pytest.approx(1.20)

            # 3) maxCostUsd ceiling (10% tolerance): maxCostUsd=1.0 allows up to 1.10; 1.20 -> cost_exceeded.
            with pytest.raises(MarketError) as exc_info:
                capped_params = {**params, "maxCostUsd": 1.0}
                await market.jobs.create(
                    capped_params,
                    market.jobs.key(capped_params),
                    workspace_id="ws1",
                )
            assert exc_info.value.code == "cost_exceeded"
            assert exc_info.value.execution == "not_started"
            assert exc_info.value.effects == "none"

            # 4) Interrupted billing="paid" job must NOT auto-resume on workspace_opened().
            paid_job = await market.jobs.prepare(params, market.jobs.key(params), workspace_id="ws1")
            paid_job.record["state"] = "interrupted"
            paid_job.record["billing"] = "paid"
            market.jobs.jobs[paid_job.id] = paid_job
            market.jobs.save(paid_job)
            market.jobs.workspace_opened("ws1")
            assert paid_job.record["state"] == "interrupted"
            assert paid_job.task is None
        finally:
            await market.close()

    run(scenario())


def test_databento_equs_summary_excludes_1s_and_code_spans_cost(tmp_path):
    async def scenario():
        market = Market(None, tmp_path, sources=[])
        try:
            db = DatabentoSource(market)
            db.key_configured = True
            await market.secrets_set("source:databento:apiKey", "db-test-key")

            # EQUS.SUMMARY must strictly cover ("1d",) only (exclude 1s/intraday/trades/order_book).
            db.settings["dataset"] = "EQUS.SUMMARY"
            cov_summary = await db.describe("databento")
            bar_tfs = [
                p["timeframe"]
                for row in cov_summary["rows"]
                if row["kind"] == "bars"
                for p in row.get("periods") or ()
            ]
            assert bar_tfs == ["1d"]
            assert all(row["kind"] == "bars" for row in cov_summary["rows"])

            # EQUS.MINI includes 1s and 1m and trades.
            db.settings["dataset"] = "EQUS.MINI"
            cov_mini = await db.describe("databento")
            mini_tfs = {
                p["timeframe"]
                for row in cov_mini["rows"]
                if row["kind"] == "bars"
                for p in row.get("periods") or ()
            }
            assert "1s" in mini_tfs and "1m" in mini_tfs and "1d" in mini_tfs

            # estimate_cost expands target.code_spans across rename boundary.
            posted: list[dict] = []

            async def fake_bytes(_source_id, _url, *, data=None, **_kwargs):
                posted.append(dict(data or {}))
                return b"0.15"

            market.egress.bytes = fake_bytes
            rec = _us_record(market, "META")
            target = Target(
                rec,
                [
                    {"code": "FB", "from": ns_of_date("2012-05-18"), "until": ns_of_date("2022-06-09")},
                    {"code": "META", "from": ns_of_date("2022-06-09"), "until": None},
                ],
            )
            res = await db.estimate_cost(
                "databento",
                ["META"],
                "1s",
                ns_of_date("2022-06-01"),
                ns_of_date("2022-06-20"),
                kind="bars",
                targets=[target],
            )
            assert len(posted) == 2
            assert {p["symbols"] for p in posted} == {"FB", "META"}
            assert all(p["schema"] == "ohlcv-1s" for p in posted)
            assert res == pytest.approx(0.30)
        finally:
            await market.close()

    run(scenario())


def test_agent_live_ts_blocks_always_allow_for_funds():
    live_ts = (Path(__file__).parents[2] / "modules" / "agent" / "frontend" / "chat" / "live.ts").read_text(
        encoding="utf-8"
    )
    assert '!card.proposal.risks.includes("delete") && !card.proposal.risks.includes("funds")' in live_ts


# ── 4. 1s landmines & 1A-2 seams ─────────────────────────────────────────────


def test_1s_calendar_math_cross_boundary_isolation_and_spread_mean():
    # O(log S) calendar operations over a multi-year 1s range (would be >15M rows if materialized).
    t0 = ns_of_date("2020-01-02")
    t1 = ns_of_date("2025-01-02")
    count = calendars.bar_count("XNYS", "1s", t0, t1, "regular")
    assert count > 20_000_000

    first_open = calendars.first_bar_opening_in("XNYS", "1s", t0, t1, "regular")
    last_open = calendars.last_bar_opening_before("XNYS", "1s", t0, t1, "regular")
    assert first_open is not None and last_open is not None and first_open[0] < last_open[0]

    # bar_times enforces 100,000 row hard limit.
    with pytest.raises(MarketError) as exc_info:
        calendars.bar_times("24_7", "1s", "continuous", t0, t0 + 200_000 * NS, None, 100_001)
    assert exc_info.value.code == "invalid_input"
    page = calendars.bar_times("24_7", "1s", "continuous", t0, t0 + 10_000 * NS, None, 50)
    assert len(page["open"]) == 50 and page["next"] is not None

    # Strict < 1m vs >= 1m isolation in bars.divides, routing._divides_intraday, capabilities.annotate_fine_coverage.
    assert bars.divides("1s", "5s", "24_7")
    assert bars.divides("1s", "30s", "XNYS")
    assert not bars.divides("1s", "1m", "24_7")
    assert not bars.divides("1s", "1h", "24_7")
    assert not bars.divides("1s", "1d", "24_7")
    assert not bars.divides("30s", "1m", "24_7")
    assert not routing._divides_intraday("1s", 60 * NS)
    assert routing._divides_intraday("1s", 15 * NS)

    annotated = capabilities.annotate_fine_coverage(
        [
            {"id": "bars:1m", "fetchKind": {"kind": "bars", "timeframe": "1m"}, "earliestNs": t0},
            {"id": "bars:5s", "fetchKind": {"kind": "bars", "timeframe": "5s"}, "earliestNs": t0},
            {"id": "bars:1s", "fetchKind": {"kind": "bars", "timeframe": "1s"}, "earliestNs": t0},
        ],
        "24_7",
    )
    by_id = {item["id"]: item for item in annotated}
    assert by_id["bars:1m"]["coveredBy"] is None
    assert by_id["bars:5s"]["coveredBy"] == "1s"

    # bars.group aggregates spread as non-null arithmetic mean (NOT fmin).
    slot0 = ns_of_date("2025-01-02")
    cols = {
        "time": np.array([slot0, slot0 + NS, slot0 + 2 * NS], dtype=np.int64),
        "close_time": np.array([slot0 + NS, slot0 + 2 * NS, slot0 + 3 * NS], dtype=np.int64),
        "open": np.array([1.0, 2.0, 3.0]),
        "high": np.array([2.0, 3.0, 4.0]),
        "low": np.array([0.5, 1.5, 2.5]),
        "close": np.array([1.5, 2.5, 3.5]),
        "volume": np.array([10.0, 20.0, 30.0]),
        "spread": np.array([0.0002, np.nan, 0.0006]),
    }
    agg = bars.aggregate(cols, "1s", "5s", "24_7")
    assert len(agg["spread"]) == 1
    assert agg["spread"][0] == pytest.approx(0.0004)


def test_1s_partitioning_cache_eviction_sparse_gaps_autoupdate_and_quotes_seam(tmp_path):
    assert partition_unit("1s", "ohlcv") == "day"
    assert partition_unit("5s", "ohlcv") == "day"
    assert partition_unit("1m", "ohlcv") == "month"
    assert partition_unit(None, "quotes") == "day"
    assert "quotes" in routing._HISTORY_PERIOD_KINDS

    # store._tables rejects quotes/trades and large parts, and invalidates on delete/move.
    store = SeriesStore(tmp_path / "store")
    q_key = SeriesKey("vi2_q", "quotes", "last", "continuous", None)
    t0 = ns_of_date("2025-01-02")
    store.write(
        q_key,
        {
            "time": np.array([t0, t0 + 1000], dtype=np.int64),
            "bid": np.array([1.1000, 1.1001]),
            "ask": np.array([1.1002, 1.1003]),
            "flags": np.array([6, 6], dtype=np.int32),
        },
        source="dukascopy",
    )
    store.read(q_key)
    assert len(store._tables) == 0

    b_key = SeriesKey("vi2_b", "ohlcv", "last", "continuous", "1d")
    store.write(b_key, _daily_bars("2025-01-01", 3), source="test")
    store.read(b_key)
    assert len(store._tables) == 1
    b_key2 = SeriesKey("vi2_b2", "ohlcv", "last", "continuous", "1d")
    store.move(b_key, b_key2)
    assert len(store._tables) == 0
    store.read(b_key2)
    assert len(store._tables) == 1
    store.delete(b_key2)
    assert len(store._tables) == 0

    # Large part (> TABLE_CACHE_MAX_PART_ROWS) is never cached.
    big_key = SeriesKey("vi2_big", "ohlcv", "last", "continuous", "1s")
    n_big = TABLE_CACHE_MAX_PART_ROWS + 5
    big_times = np.arange(n_big, dtype=np.int64) * 1000 + t0
    store.write(
        big_key,
        {
            "time": big_times,
            "close_time": big_times + NS,
            "open": np.ones(n_big),
            "high": np.ones(n_big),
            "low": np.ones(n_big),
            "close": np.ones(n_big),
            "volume": np.ones(n_big),
        },
        source="test",
    )
    store.read(big_key)
    assert len(store._tables) == 0

    # Sparse < 1m: find_missing_bar_spans returns []; backfill_bar_volumes_from_trades skips < 1m.
    assert bar_gaps.find_missing_bar_spans("24_7", "1s", "continuous", t0, t0 + 100 * NS, np.array([t0], dtype=np.int64)) == []
    sample_trades = {
        "time": np.array([t0], dtype=np.int64),
        "price": np.array([1.0]),
        "size": np.array([10.0]),
        "side": np.array([1], dtype=np.int8),
    }
    assert micro_storage.backfill_bar_volumes_from_trades(store, big_key.instrument_id, sample_trades, only_key=big_key) == 0

    # Quotes historical period + synthesizedFrom metadata + autoUpdate skips < 1m.
    async def scenario():
        quote_src = StubSource(
            "duka_stub",
            coverage_rows=[
                {
                    "kind": "quotes",
                    "scope": {"markets": ["FX"]},
                    "periods": [
                        _period(
                            None,
                            "2010-01-01",
                            archives=[_archive("day", "2010-01-01", day_zone="+00:00", price_bases=["last"])],
                            downloadBytesPerDay=12_000_000,
                            diskBytesPerDay=20_000_000,
                        )
                    ],
                },
                {
                    "kind": "bars",
                    "scope": {"markets": ["FX"]},
                    "periods": [
                        _period(
                            "1s",
                            "2020-01-01",
                            synthesizedFrom="quotes",
                            downloadBytesPerDay=12_000_000,
                            diskBytesPerDay=2_000_000,
                        )
                    ],
                },
            ],
        )
        market = Market(None, tmp_path / "mkt", sources=[quote_src])
        try:
            await market.start(load_catalogs=False)
            fx = _fx_record(market, "EURUSD", "FX")

            # Quotes history planning works through standard Data.plan + planner.Layers.
            q_series = market_data_series(MarketInstrument.from_wire(fx), "quotes")
            q_plan = market.data.plan(fx, q_series, ns_of_date("2024-06-03"))
            assert q_plan.source_id == "duka_stub"
            layers = market.data.layers(q_plan, ns_of_date("2024-06-10"))
            assert layers is not None and len(layers.archives) == 1

            # Capabilities expose 1s + synthesizedFrom / downloadBytesPerDay / diskBytesPerDay + unavailableReasons.
            caps = capabilities.capabilities_for_instrument(market, fx)
            by_id = {item["id"]: item for item in caps["downloadKinds"]}
            assert "bars:1s" in by_id
            assert by_id["bars:1s"]["synthesizedFrom"] == "quotes"
            assert by_id["bars:1s"]["downloadBytesPerDay"] == 12_000_000
            assert "quotes" in by_id
            assert "trades" in caps["unavailableReasons"]

            # auto_update_once strictly skips < 1m bars.
            s1_series = ohlcv_series(MarketInstrument.from_wire(fx), "1s", adjustment="raw")
            s1_key = SeriesKey(fx["instrumentId"], "ohlcv", "last", s1_series.sessionScope, "1s")
            recent = int(time.time() * NS) - 3600 * NS
            market.store.write(
                s1_key,
                {
                    "time": np.array([recent], dtype=np.int64),
                    "close_time": np.array([recent + NS], dtype=np.int64),
                    "open": np.array([1.1]),
                    "high": np.array([1.1]),
                    "low": np.array([1.1]),
                    "close": np.array([1.1]),
                    "volume": np.array([1.0]),
                },
                source="duka_stub",
                fetched=[(recent - 60 * NS, recent + NS)],
            )
            updated = await market.auto_update_once()
            assert updated == 0
            assert quote_src.history_calls == []

            # public_data.table slices Arrow table BEFORE calling .to_pylist().
            total_rows = 50_000
            t_start = ns_of_date("2025-01-02")
            times = np.arange(total_rows, dtype=np.int64) * NS + t_start
            s1_table = pa.table(
                {
                    "symbol": pa.repeat("EURUSD", total_rows),
                    "time": pa.array([f"2025-01-02T00:00:{i % 60:02d}Z" for i in range(total_rows)]),
                    "open": pa.array(np.ones(total_rows)),
                    "high": pa.array(np.ones(total_rows)),
                    "low": pa.array(np.ones(total_rows)),
                    "close": pa.array(np.ones(total_rows)),
                    "volume": pa.array(np.ones(total_rows)),
                }
            )
            sliced_lengths: list[int] = []
            orig_slice = s1_table.slice

            class SpyTable:
                def __init__(self, inner):
                    self._inner = inner
                    self.column_names = inner.column_names
                    self.schema = inner.schema

                def __len__(self):
                    return len(self._inner)

                def slice(self, offset, length):
                    sliced_lengths.append(length)
                    return orig_slice(offset, length)

                @property
                def columns(self):
                    raise AssertionError("Must not call .columns/.to_pylist() on unsliced full table")

            spy = SpyTable(s1_table)
            fake_meta = {"symbol": "EURUSD", "instrumentId": fx["instrumentId"], "source": "duka_stub"}
            market.public.instrument_table = lambda *_a, **_kw: (spy, fake_meta)
            prepared = [(fx, s1_series, q_plan, [], t_start, int(times[-1]) + NS, False, False)]
            page = market.public.table(prepared, {"data": "bars", "timeframe": "1s"}, [])
            assert page["total"] == total_rows
            assert page["nextCursor"] is not None
            assert sliced_lengths and max(sliced_lengths) <= 2048
        finally:
            await market.close()

    run(scenario())


# ── 5. Market data_format 7 -> 8 upgrade & migration compatibility ───────────


def test_data_format_8_upgrade_quotes_roles_and_mt5_spread(tmp_path):
    assert market_entry.module.format_version >= 8

    async def scenario():
        root = tmp_path / "v7data"
        root.mkdir(parents=True)

        # 1) Legacy source-settings.sqlite3 with boolean `enabled` only.
        with sqlite3.connect(root / SOURCE_SETTINGS_FILE) as db, db:
            db.execute("CREATE TABLE sources (id TEXT PRIMARY KEY, settings TEXT NOT NULL)")
            db.execute("INSERT INTO sources VALUES (?, ?)", ("yfinance", json.dumps({"enabled": False})))
            db.execute("INSERT INTO sources VALUES (?, ?)", ("databento", json.dumps({"enabled": True})))
            db.execute("INSERT INTO sources VALUES (?, ?)", ("alpaca", json.dumps({"enabled": True})))

        # 2) Legacy monthly MT5 quotes part (2025-01.parquet spanning 2 days).
        store = SeriesStore(root)
        q_key = SeriesKey("vi2_mt5_eur", "quotes", "last", "continuous", None)
        q_folder = store.directory(q_key)
        q_folder.mkdir(parents=True, exist_ok=True)
        d1 = ns_of_date("2025-01-02")
        d2 = ns_of_date("2025-01-03")
        q_tbl = pa.table(
            {
                "time": pa.array([d1 + 1000, d1 + 2000, d2 + 1000], type=pa.int64()),
                "bid": pa.array([1.1000, 1.1001, 1.1050], type=pa.float64()),
                "ask": pa.array([1.1002, 1.1003, 1.1052], type=pa.float64()),
                "flags": pa.array([6, 6, 6], type=pa.int32()),
            }
        )
        pq.write_table(q_tbl, q_folder / "2025-01.parquet")
        (q_folder / "pointer.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "revision": 3,
                    "source": "mt5",
                    "first": d1 + 1000,
                    "last": d2 + 1000,
                    "rows": 3,
                    "parts": {"2025-01": "2025-01.parquet"},
                    "spans": [[d1, d2 + DAY_NS, "have"]],
                }
            ),
            encoding="utf-8",
        )

        # 3) Legacy MT5 1m bar series with integer-point spread (15 points * 0.00001 = 0.00015),
        #    plus another MT5 symbol with no cached spec (spread -> NaN).
        mkt = Market(None, root, sources=[])
        eur_rec = _fx_record(mkt, "EURUSD", "mt5:DemoBroker")
        missing_rec = _fx_record(mkt, "NO_SPEC", "mt5:DemoBroker")
        await mkt.close()

        DocumentStore(root, "mt5-cache").write(
            "specs-DemoBroker",
            {"server": "DemoBroker", "symbols": {"EURUSD": {"point": 0.00001, "digits": 5}}},
        )

        eur_key = SeriesKey(eur_rec["instrumentId"], "ohlcv", "last", "continuous", "1m")
        miss_key = SeriesKey(missing_rec["instrumentId"], "ohlcv", "last", "continuous", "1m")
        t_bar = ns_of_date("2025-01-02")
        for k in (eur_key, miss_key):
            store.write(
                k,
                {
                    "time": np.array([t_bar, t_bar + 60 * NS], dtype=np.int64),
                    "close_time": np.array([t_bar + 60 * NS, t_bar + 120 * NS], dtype=np.int64),
                    "open": np.array([1.1, 1.1]),
                    "high": np.array([1.1, 1.1]),
                    "low": np.array([1.1, 1.1]),
                    "close": np.array([1.1, 1.1]),
                    "volume": np.array([10.0, 20.0]),
                    "spread": np.array([15.0, 20.0]),
                },
                source="mt5",
            )

        ctx = SimpleNamespace(
            platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(root)}))
        )
        await market_entry.upgrade_v8_hf_roles_and_spread(ctx)

        # Verify (1) source roles migrated cleanly.
        with sqlite3.connect(root / SOURCE_SETTINGS_FILE) as db:
            saved = {sid: json.loads(raw) for sid, raw in db.execute("SELECT id, settings FROM sources")}
        assert saved["yfinance"]["role"] == "disabled" and saved["yfinance"]["enabled"] is False
        assert saved["databento"]["role"] == "supplement" and saved["databento"]["enabled"] is True
        assert saved["alpaca"]["role"] == "preferred" and saved["alpaca"]["enabled"] is True

        # Re-open store after offline format upgrade (same as startup).
        fresh_store = SeriesStore(root)

        # Verify (2) legacy monthly quotes split losslessly into daily parts with partHashes.
        q_ptr = fresh_store.pointer(q_key)
        assert sorted(q_ptr["parts"]) == ["2025-01-02", "2025-01-03"]
        assert set(q_ptr["partHashes"]) == set(q_ptr["parts"].values())
        q_rows = fresh_store.read(q_key)
        assert len(q_rows["time"]) == 3

        # Verify (3) MT5 spread converted from integer points to price diff, missing spec -> NaN.
        eur_rows = fresh_store.read(eur_key)
        assert eur_rows["spread"].tolist() == pytest.approx([0.00015, 0.00020])
        assert fresh_store.pointer(eur_key)["spreadUnit"] == "price"
        miss_rows = fresh_store.read(miss_key)
        assert np.all(np.isnan(miss_rows["spread"]))
        assert fresh_store.pointer(miss_key)["spreadUnit"] == "price"

        # Verify idempotency: running v8 upgrade a second time MUST NOT multiply spread again.
        await market_entry.upgrade_v8_hf_roles_and_spread(ctx)
        eur_rows_again = SeriesStore(root).read(eur_key)
        assert eur_rows_again["spread"].tolist() == pytest.approx([0.00015, 0.00020])
        assert migrate_enabled_to_role(root) == 0

        # Verify migration.py respects both role="disabled" and legacy enabled=False.
        saved_rows = market_migration._read_source_settings_rows(root / SOURCE_SETTINGS_FILE)
        assert saved_rows["yfinance"]["role"] == "disabled"

    run(scenario())


# ── 6. End-to-end zero-copy delivery ─────────────────────────────────────────


def test_zero_copy_sha256_ttl_sidecar_hardlink_vs_user_copy_and_pin_delete(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "mkt", sources=[])
        try:
            await market.start(load_catalogs=False)
            fx = _fx_record(market, "EURUSD", "FX")
            q_series = market_data_series(MarketInstrument.from_wire(fx), "quotes")
            q_key = SeriesKey(fx["instrumentId"], "quotes", "last", q_series.sessionScope, None)

            d1 = ns_of_date("2025-01-02")
            d2 = ns_of_date("2025-01-03")
            d3 = ns_of_date("2025-01-04")
            market.store.write(
                q_key,
                {
                    "time": np.array(
                        [d1 + 1000, d1 + 10 * NS, d2 + 1000, d2 + 2000, d3 + 1000, d3 + 10 * NS],
                        dtype=np.int64,
                    ),
                    "bid": np.array([1.10, 1.11, 1.12, 1.13, 1.14, 1.15]),
                    "ask": np.array([1.101, 1.111, 1.121, 1.131, 1.141, 1.151]),
                    "flags": np.array([6, 6, 6, 6, 6, 6], dtype=np.int32),
                },
                source="dukascopy",
                fetched=[(d1, d3 + DAY_NS)],
            )

            # 1) partHashes cached on write; lazy backfill does NOT increment revision.
            ptr = market.store.pointer(q_key)
            assert set(ptr["partHashes"]) == set(ptr["parts"].values())
            rev_before = ptr["revision"]
            # Remove one cached hash on disk to exercise lazy backfill.
            mid_filename = ptr["parts"]["2025-01-03"]
            ptr_copy = dict(ptr)
            ptr_copy["partHashes"] = {k: v for k, v in ptr["partHashes"].items() if k != mid_filename}
            (market.store.directory(q_key) / "pointer.json").write_text(json.dumps(ptr_copy), encoding="utf-8")
            with market.store._pins:
                market.store._pointers.pop(q_key, None)
            mid_part = market.store.directory(q_key) / mid_filename
            digest = market.store.part_sha256(q_key, "2025-01-03", mid_part)
            assert digest == ptr["partHashes"][mid_filename]
            assert market.store.pointer(q_key)["revision"] == rev_before
            assert market.store.pointer(q_key)["partHashes"][mid_filename] == digest

            # 2) Internal handoff export (destination=None): interior full day hard-links,
            #    source mtime is NOT mutated, boundary days are trimmed via row-group pruning.
            src_stat_before = mid_part.stat()
            internal_res = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "selections": [
                        {
                            "instrument": fx,
                            "series": q_series.to_dict(),
                            "start": d1 + 5 * NS,  # clips first row of day 1
                            "end": d3 + 5 * NS,    # clips second row of day 3
                        }
                    ],
                },
                workspace_id="ws1",
            )
            assert len(internal_res["files"]) == 3
            day1_file, day2_file, day3_file = (
                Path(f["artifact"]["path"]) for f in internal_res["files"]
            )
            # Interior day 2 is hard-linked to the exact store part (same inode, unchanged mtime, .ttl sidecar present).
            assert day2_file.stat().st_ino == src_stat_before.st_ino
            assert mid_part.stat().st_mtime_ns == src_stat_before.st_mtime_ns
            assert (day2_file.parent / f"{day2_file.name}.ttl").is_file()
            # Boundary days 1 & 3 are trimmed to 1 row each (not hard-linked).
            assert pq.read_table(day1_file).num_rows == 1
            assert pq.read_table(day3_file).num_rows == 1

            # 3) User destination export MUST NEVER hard-link (copies instead).
            user_dir = tmp_path / "user_export"
            user_res = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "destination": {"folder": str(user_dir)},
                    "selections": [
                        {
                            "instrument": fx,
                            "series": q_series.to_dict(),
                            "start": d1,
                            "end": d3 + DAY_NS,
                        }
                    ],
                },
                workspace_id="ws1",
            )
            assert len(user_res["files"]) == 3
            for f in user_res["files"]:
                p = Path(f["path"])
                assert p.stat().st_ino != src_stat_before.st_ino
                assert p.stat().st_nlink == 1

            # 4) handoff.sweep removes expired files via .ttl sidecar AND cleans orphan .ttl sidecars.
            orphan_ttl = market.handoff.folder / "orphan-file.parquet.ttl"
            orphan_ttl.write_text("0\n", encoding="utf-8")
            (day2_file.parent / f"{day2_file.name}.ttl").write_text("0\n", encoding="utf-8")
            await market.handoff.sweep()
            assert not day2_file.exists()
            assert not orphan_ttl.exists()
            # Original store part stays completely intact!
            assert mid_part.is_file()

            # 5) store.delete() while pinned does NOT raise WinError 32 and defers unlinking until unpin.
            _ptr_pin, pinned = market.store._pinned(q_key)
            deleted = threading.Event()
            errors: list[BaseException] = []

            def _do_delete():
                try:
                    market.store.delete(q_key)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    deleted.set()

            t = threading.Thread(target=_do_delete)
            t.start()
            assert deleted.wait(5)
            assert not errors
            assert market.store.pointer(q_key) is None
            # Pinned part is still readable until unpin!
            assert pq.read_table(mid_part).num_rows == 2
            market.store._unpin(pinned)
            assert not mid_part.exists()

            # 6) Startup cleanup_orphans removes stale pointerless directories.
            orphan_dir = market.store.root / "vi2_orphan_test" / "ohlcv"
            orphan_dir.mkdir(parents=True)
            (orphan_dir / "stale.parquet").write_bytes(b"stale")
            removed = market.store.cleanup_orphans()
            assert removed >= 1
            assert not orphan_dir.exists()
        finally:
            await market.close()

    run(scenario())


# ── 7. Review 1M regressions: admin.switch, Remedy schema, resume cap, move pins, calendars, manifest ──


def test_admin_switch_executes_real_swap_and_preserves_series(tmp_path):
    async def scenario():
        t0 = ns_of_date("2025-01-02")
        free_cols = _daily_bars("2025-01-02", 2, price=100.0)
        paid_cols = _daily_bars("2025-01-02", 2, price=101.0)
        free_src = StubSource(
            "free_src", name="FreeSrc", paid=False, credentials="none",
            coverage_rows=[{"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "bars", "periods": [_period("1d", "2020-01-01")]}],
            history_fn=lambda *a: History(free_cols),
        )
        paid_src = StubSource(
            "sub_paid", name="SubPaid", paid=True, credentials="required", key_configured=True,
            coverage_rows=[{"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "bars", "periods": [_period("1d", "2018-01-01")]}],
            history_fn=lambda *a: History(paid_cols),
        )
        market = Market(None, tmp_path / "mkt", sources=[free_src, paid_src])
        try:
            await market.start(load_catalogs=False)
            rec = _us_record(market, "AAPL")
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
            key = SeriesKey(rec["instrumentId"], "ohlcv", series.priceBasis, series.sessionScope, "1d")
            market.store.write(key, free_cols, fetched=[(t0, t0 + 2 * DAY_NS)], source="free_src")

            moved = await market.admin.switch()
            assert len(moved) == 1
            assert moved[0]["from"] == "free_src" and moved[0]["to"] == "sub_paid"
            ptr = market.store.pointer(key)
            assert ptr["source"] == "sub_paid"
            stored = market.store.read(key)
            assert stored["close"].tolist() == pytest.approx([101.0, 101.0])
        finally:
            await market.close()

    run(scenario())


def test_public_estimate_fetch_remedy_schema_and_resume_max_cost_enforcement(tmp_path):
    from modules.market.backend import public_inputs as inputs

    async def scenario():
        t0 = ns_of_date("2025-01-02")
        usage_src = StubSource(
            "usage_paid", name="UsagePaid", paid=True, usage_billed=True,
            credentials="required", key_configured=True, cost_usd=1.50,
            coverage_rows=[{"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "bars", "periods": [_period("1s", "2020-01-01")]}],
        )
        market = Market(None, tmp_path / "mkt", sources=[usage_src])
        try:
            await market.start(load_catalogs=False)
            rec = _us_record(market, "AAPL")
            call = SimpleNamespace(workspace_id="ws1", progress=None)
            est = await market.public.estimate_fetch(
                {
                    "symbols": ["AAPL"],
                    "data": [{"kind": "bars", "timeframe": "1s"}],
                    "start": "2025-01-02",
                    "end": "2025-01-03",
                    "includeCost": True,
                },
                call,
            )
            assert est["paidRequired"] is True
            assert est["estimatedCostUsd"] == pytest.approx(1.50)
            assert est["remedy"] is not None
            assert est["remedy"]["action"] == "market.fetch"
            assert est["remedy"]["view"] == "market.fetch_confirm"
            # Remedy input MUST pass strict public Fetch schema validation (no internal targets/kinds leak).
            validated = inputs.Fetch.model_validate(est["remedy"]["input"])
            assert validated.billing == "paid"
            assert [s.root for s in validated.symbols] == ["AAPL"]

            # Payment remedy from Data.fill also passes EstimateFetch schema validation cleanly.
            s1s = ohlcv_series(MarketInstrument.from_wire(rec), "1s")
            plan = market.data.plan(rec, s1s, t0)
            with pytest.raises(MarketError) as pay_exc:
                await market.data.fill(plan, t0, t0 + DAY_NS)
            rem = pay_exc.value.problem()["remedy"]
            est_model = inputs.EstimateFetch.model_validate(rem["input"])
            assert est_model.billing == "paid"
            assert est_model.end == "2025-01-02"  # exclusive next-day midnight does not spill +1 day

            # downloads(op="resume") strictly refuses paid jobs (402 -> resume_paid);
            # inspect_resume reports real remaining cost; resume_paid enforces +10% ceiling strictly.
            params = await market.public.fetch_request({
                "symbols": ["AAPL"],
                "data": [{"kind": "bars", "timeframe": "1s"}],
                "start": "2025-01-02",
                "end": "2025-01-03",
                "billing": "paid",
                "maxCostUsd": 1.00,
            })
            job = await market.jobs.prepare(params, market.jobs.key(params), workspace_id="ws1")
            job.record["state"] = "interrupted"
            market.jobs.jobs[job.id] = job
            with pytest.raises(MarketError) as free_resume_exc:
                await market.public.downloads(
                    {"operation": {"op": "resume", "jobId": job.id}},
                    "ws1",
                )
            assert free_resume_exc.value.code == "payment_required"
            assert free_resume_exc.value.status == 402
            resume_remedy = free_resume_exc.value.problem()["remedy"]
            assert resume_remedy["action"] == "market.downloads"
            assert resume_remedy["input"] == {"operation": {"op": "resume_paid", "jobId": job.id}}
            assert resume_remedy["view"] == "market.fetch_confirm"
            assert resume_remedy["props"] == {"jobId": job.id}

            inspected = await market.public.downloads(
                {"operation": {"op": "inspect_resume", "jobId": job.id}},
                "ws1",
            )
            assert inspected["jobId"] == job.id
            assert inspected["billing"] == "paid"
            assert inspected["remainingSeries"] == 1
            assert inspected["estimatedCostUsd"] == pytest.approx(1.50)
            assert inspected["paidSources"] == ["usage_paid"]

            with pytest.raises(MarketError) as cap_exc:
                await market.public.downloads(
                    {"operation": {"op": "resume_paid", "jobId": job.id, "maxCostUsd": 1.20}},
                    "ws1",
                )
            assert cap_exc.value.code == "cost_exceeded"
            assert cap_exc.value.status == 409

            # Raising maxCostUsd into the +10% tolerance (1.40 * 1.10 = 1.54 >= 1.50) allows resume_paid.
            resumed = await market.public.downloads(
                {"operation": {"op": "resume_paid", "jobId": job.id, "maxCostUsd": 1.40}},
                "ws1",
            )
            assert resumed["state"] in ("queued", "running", "completed")
            await job.done.wait()
            assert job.record["state"] == "completed"
        finally:
            await market.close()

    run(scenario())


def test_source_descriptor_manifest_and_v7_migration_post_import(tmp_path):
    from modules.market.backend.models import SourceDescriptor

    # 1) Third-party SourceDescriptor accepts usageBilled + defaultRole cleanly.
    ext_desc = SourceDescriptor.model_validate({
        "name": "Third-party Usage Source",
        "sourceIds": ["custom_usage"],
        "kinds": ["bars"],
        "assetClasses": ["equity"],
        "credentials": "required",
        "paid": True,
        "usageBilled": True,
        "defaultRole": "supplement",
        "supports": ["history"],
    })
    assert ext_desc.usageBilled is True
    assert ext_desc.defaultRole == "supplement"

    # 2) Official talyx.module.json databento entry declares usageBilled=True and validates against SourceDescriptor.
    manifest = json.loads((Path(__file__).parents[2] / "modules" / "market" / "talyx.module.json").read_text(encoding="utf-8"))
    db_item = next(x for x in manifest["provides"]["market.data_source"] if x["id"] == "databento")
    db_desc = SourceDescriptor.model_validate(db_item["descriptor"])
    assert db_desc.usageBilled is True

    # 3) migration.py handles legacy v7 source-settings.sqlite3 backup (enabled only, no role).
    db_path = tmp_path / SOURCE_SETTINGS_FILE
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE sources (id TEXT PRIMARY KEY, settings TEXT NOT NULL)")
        db.execute("INSERT INTO sources VALUES (?, ?)", ("alpaca", json.dumps({"enabled": True})))
        db.execute("INSERT INTO sources VALUES (?, ?)", ("databento", json.dumps({"enabled": True})))
        db.execute("INSERT INTO sources VALUES (?, ?)", ("yfinance", json.dumps({"enabled": False})))
    rows = market_migration._read_source_settings_rows(db_path)
    assert rows["alpaca"]["enabled"] is True and rows["databento"]["enabled"] is True and rows["yfinance"]["enabled"] is False
    usage_ids = frozenset(
        sid for sid, desc in market_migration._source_descriptors().items() if desc.get("usageBilled")
    )
    assert "databento" in usage_ids
    migrated = migrate_enabled_to_role(tmp_path, usage_billed_ids=usage_ids)
    assert migrated == 3
    with sqlite3.connect(db_path) as db:
        roles = {sid: json.loads(raw)["role"] for sid, raw in db.execute("SELECT id, settings FROM sources")}
    assert roles == {"alpaca": "preferred", "databento": "supplement", "yfinance": "disabled"}


def test_store_move_with_pinned_target_and_pinned_source_never_nests_dirs(tmp_path):
    store = SeriesStore(tmp_path / "mkt")
    t0 = ns_of_date("2025-01-02")
    src_key = SeriesKey("vi2_src_a", "ohlcv", "last", "regular", "1d")
    dst_key = SeriesKey("vi2_dst_b", "ohlcv", "last", "regular", "1d")
    store.write(src_key, _daily_bars("2025-01-02", 1, price=50.0), fetched=[(t0, t0 + DAY_NS)], source="s1")
    store.write(dst_key, _daily_bars("2025-01-02", 1, price=99.0), fetched=[(t0, t0 + DAY_NS)], source="s2")

    # Pin target BEFORE move so delete(dst_key) leaves destination dir on disk!
    _dst_ptr, dst_pinned = store._pinned(dst_key)
    dst_part = dst_pinned[0]
    store.move(src_key, dst_key)

    # Target MUST hold src's rows directly (no nested subdirectory!) and old pinned file stays readable until unpin.
    assert store.pointer(src_key) is None
    assert store.pointer(dst_key)["source"] == "s1"
    assert store.read(dst_key)["close"].tolist() == pytest.approx([50.0])
    assert pq.read_table(dst_part).num_rows == 1
    store._unpin(dst_pinned)
    assert not dst_part.exists()

    # Also move while source is pinned.
    dst_key2 = SeriesKey("vi2_dst_c", "ohlcv", "last", "regular", "1d")
    _src_ptr2, src_pinned2 = store._pinned(dst_key)
    src_part2 = src_pinned2[0]
    store.move(dst_key, dst_key2)
    assert store.read(dst_key2)["close"].tolist() == pytest.approx([50.0])
    assert pq.read_table(src_part2).num_rows == 1
    store._unpin(src_pinned2)
    assert not src_part2.exists()


def test_fill_replace_aborts_on_error_and_preserves_same_ns_ticks(tmp_path):
    async def scenario():
        t0 = ns_of_date("2025-01-02")

        def _fail_hist(source_id, *_a):
            raise MarketError("source_unavailable", "upstream down", source_id=source_id)

        def _tick_hist(*_a):
            return History({
                "time": np.array([t0 + 100, t0 + 100, t0 + 200], dtype=np.int64),
                "price": np.array([150.0, 150.5, 151.0]),
                "size": np.array([10.0, 20.0, 5.0]),
                "side": np.array([1, -1, 1], dtype=np.int8),
            })

        old_src = StubSource(
            "old_src", name="Old", paid=False, credentials="none",
            coverage_rows=[
                {"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "bars", "periods": [_period("1d", "2020-01-01")]},
                {"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "trades", "periods": [_period("1m", "2020-01-01")]},
            ],
            history_fn=lambda *a: History(_daily_bars("2025-01-02", 1, price=100.0)),
        )
        bad_src = StubSource(
            "bad_src", name="Bad", paid=False, credentials="none",
            coverage_rows=[{"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "bars", "periods": [_period("1d", "2015-01-01")]}],
            history_fn=_fail_hist,
        )
        good_tick = StubSource(
            "good_tick", name="GoodTick", paid=False, credentials="none",
            coverage_rows=[{"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "trades", "periods": [_period("1m", "2015-01-01")]}],
            history_fn=_tick_hist,
        )
        market = Market(None, tmp_path / "mkt", sources=[old_src, bad_src, good_tick])
        try:
            await market.start(load_catalogs=False)
            rec = _us_record(market, "AAPL")

            # 1) Atomic replacement failure keeps original cache completely intact.
            s1d = ohlcv_series(MarketInstrument.from_wire(rec), "1d")
            k1d = SeriesKey(rec["instrumentId"], "ohlcv", s1d.priceBasis, s1d.sessionScope, "1d")
            market.store.write(k1d, _daily_bars("2025-01-02", 1, price=100.0), fetched=[(t0, t0 + DAY_NS)], source="old_src")
            p_fail = market.data.plan(rec, s1d, t0, source_override="bad_src", replace_source=True)
            res_fail = await market.data.fill(p_fail, t0, t0 + DAY_NS)
            assert res_fail.state == "failed"
            assert market.store.pointer(k1d)["source"] == "old_src"
            assert market.store.read(k1d)["close"].tolist() == pytest.approx([100.0])

            # 2) Atomic replacement on trades preserves distinct same-nanosecond ticks!
            strades = market_data_series(MarketInstrument.from_wire(rec), "trades")
            ktrades = SeriesKey(rec["instrumentId"], "trades", "last", strades.sessionScope, None)
            market.store.write(
                ktrades,
                {
                    "time": np.array([t0 + 50], dtype=np.int64),
                    "price": np.array([149.0]),
                    "size": np.array([1.0]),
                    "side": np.array([1], dtype=np.int8),
                },
                fetched=[(t0, t0 + DAY_NS)],
                source="old_src",
            )
            p_tick = market.data.plan(rec, strades, t0, source_override="good_tick", replace_source=True)
            res_tick = await market.data.fill(p_tick, t0, t0 + DAY_NS)
            assert res_tick.state == "done"
            stored_tr = market.store.read(ktrades)
            assert len(stored_tr["time"]) == 3
            assert stored_tr["time"].tolist() == [t0 + 100, t0 + 100, t0 + 200]
        finally:
            await market.close()

    run(scenario())


def test_auto_update_skips_usage_billed_and_calendars_bridge_spring_festival_and_weekly(tmp_path):
    from datetime import UTC, datetime

    from modules.market.backend.common import now_ns

    # 1) XSHG 11-day Spring Festival (2027-02-05..2027-02-15): last_closed_bar on 2027-02-16 open finds pre-holiday bar!
    post_cny = int(datetime(2027, 2, 16, 1, 30, tzinfo=UTC).timestamp()) * NS  # 09:30 Beijing time
    last_cny_1m = calendars.last_closed_bar("XSHG", "1m", post_cny, "regular")
    assert last_cny_1m is not None
    assert last_cny_1m[1] <= post_cny

    # 2) CONTINUOUS 1w returns a true 7-day weekly bar (not 1-day), and XNYS 1mo works across full month!
    mid_week = int(datetime(2025, 3, 12, 12, 0, tzinfo=UTC).timestamp()) * NS  # Wednesday
    w_bar = calendars.last_closed_bar("24_7", "1w", mid_week)
    assert w_bar is not None
    assert w_bar[1] - w_bar[0] == 7 * DAY_NS
    mo_mid = int(datetime(2025, 3, 25, 16, 0, tzinfo=UTC).timestamp()) * NS
    mo_cur = calendars.bar_at("XNYS", "1mo", mo_mid, "regular")
    mo_prev = calendars.last_closed_bar("XNYS", "1mo", mo_mid, "regular")
    assert mo_cur is not None and mo_prev is not None and mo_prev[1] <= mo_cur[0]

    # 3) US DST transition day (2025-03-09 -> 2025-03-10 EDT): 1s bar_at matches 13:30 UTC open cleanly.
    edt_open = int(datetime(2025, 3, 10, 13, 30, 5, tzinfo=UTC).timestamp()) * NS
    dst_1s = calendars.bar_at("XNYS", "1s", edt_open, "regular")
    assert dst_1s == (edt_open, edt_open + NS)

    # 4) auto_update_once skips usage_billed 1d series AND free 1s series.
    async def scenario():
        usage_src = StubSource(
            "usage_paid", name="UsagePaid", paid=True, usage_billed=True,
            credentials="required", key_configured=True,
            coverage_rows=[{"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "bars", "periods": [_period("1d", "2020-01-01")]}],
        )
        free_1s = StubSource(
            "free_1s", name="Free1s", paid=False, credentials="none",
            coverage_rows=[{"scope": {"markets": ["US"], "assetClasses": ["equity"]}, "kind": "bars", "periods": [_period("1s", "2020-01-01")]}],
        )
        market = Market(None, tmp_path / "mkt", sources=[usage_src, free_1s])
        try:
            await market.start(load_catalogs=False)
            rec = _us_record(market, "AAPL")
            recent = (now_ns() // DAY_NS - 5) * DAY_NS
            recent_day = datetime.fromtimestamp(recent // NS, UTC).strftime("%Y-%m-%d")
            k_usage = SeriesKey(rec["instrumentId"], "ohlcv", "last", "regular", "1d")
            k_1s = SeriesKey(rec["instrumentId"], "ohlcv", "last", "regular", "1s")
            market.store.write(k_usage, _daily_bars(recent_day, 1), fetched=[(recent, recent + DAY_NS)], source="usage_paid")
            one_sec = {
                "time": np.array([recent], dtype=np.int64),
                "close_time": np.array([recent + NS], dtype=np.int64),
                "open": np.array([100.0]), "high": np.array([101.0]),
                "low": np.array([99.0]), "close": np.array([100.0]), "volume": np.array([10.0]),
            }
            market.store.write(k_1s, one_sec, fetched=[(recent, recent + NS)], source="free_1s")

            updated = await market.auto_update_once()
            assert updated == 0
            assert usage_src.history_calls == []
            assert free_1s.history_calls == []
        finally:
            await market.close()

    run(scenario())
