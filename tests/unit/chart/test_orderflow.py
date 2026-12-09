"""Chart order-flow suite: native CVD/Delta/Footprint indicators, lower-TF refinement, order-flow alerts, streams."""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import orjson
import pytest
from talyx_sdk import ContractError

from modules.chart.backend import actions, alerting, authoring, orderflow, streams, watchlists
from modules.chart.backend.app import ChartApp
from modules.chart.backend.feeds import Feed
from modules.chart.backend.orderflow import NativeOrderFlowManager, native_catalog_entry
from modules.chart.backend.orderflow_alerts import FootprintAlertSession
from modules.chart.backend.pine.indicators import Catalog
from modules.chart.backend.wire import AlertCreate
from tests.unit.chart.fake_market import BTC, FakeMarket, ns, series_of
from tests.unit.chart.test_alert_load import coin
from tests.unit.chart.test_alerts import make as make_alerts_app


class FootprintSessionStub:
    def __init__(self, params: dict):
        self.params = params
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self):
        self.closed = True
        self.queue.put_nowait(None)

    def push_snapshot(self, fp_bars: list[dict], side_kind: str = "exchange") -> None:
        self.queue.put_nowait({"type": "snapshot", "bars": fp_bars, "sideKind": side_kind})

    def push_bar(self, fp_bar: dict, closed: bool = True) -> None:
        self.queue.put_nowait({"type": "bar", "bar": fp_bar, "closed": closed})


class OrderFlowMarket(FakeMarket):
    def __init__(self, instruments=(BTC,)):
        super().__init__(instruments=instruments)
        self.fp_sessions: list[FootprintSessionStub] = []

    async def subscribe(self, name, params=None, *, workspace=None, cursor=None):
        if name == "market.footprint_session":
            stub = FootprintSessionStub(params or {})
            self.fp_sessions.append(stub)
            return stub
        return await super().subscribe(name, params, workspace=workspace, cursor=cursor)


class _FakeFeed:
    def __init__(
        self,
        key: str,
        times: list[int],
        closes: list[float],
        *,
        projected: bool = False,
        source_times: list[int] | None = None,
        timeframe: str = "1h",
        client=None,
    ):
        self.key = key
        self.projected = projected
        self.raw = self
        self.instrument = {"instrumentId": "vi1_okx_btc"}
        self.series = {"timeframe": timeframe}
        self.syminfo = {"timezone": "UTC"}
        self.ready = asyncio.Event()
        self.ready.set()
        self.listeners: list = []
        self.forming: dict | None = None
        self.forming_seq = 1
        step = 3_600_000 if timeframe == "1h" else 60_000
        self.columns: dict = {
            "time": list(times),
            "closeTime": [t + step for t in times],
            "open": list(closes),
            "high": [c + 1.0 for c in closes],
            "low": [c - 1.0 for c in closes],
            "close": list(closes),
            "volume": [10.0 for _ in closes],
        }
        if source_times is not None:
            self.columns["sourceTime"] = list(source_times)
        self.hub = SimpleNamespace(market=SimpleNamespace(client=client))


def _bars_with_flow(count: int, *, start_ms: int = 1_762_000_000_000, step_ms: int = 60_000) -> list[dict]:
    rows = []
    for i in range(count):
        buy = 100.0 + (i % 5) * 20.0
        sell = 80.0 + ((i + 2) % 4) * 15.0
        rows.append({
            "time": start_ms + i * step_ms,
            "open": 100.0 + i * 0.1,
            "high": 101.0 + i * 0.1,
            "low": 99.5 + i * 0.1,
            "close": 100.5 + i * 0.1,
            "volume": buy + sell,
            "buyVolume": buy,
            "sellVolume": sell,
            "delta": buy - sell,
        })
    return rows


def _push_flow_replace(session, rows: list[dict]) -> None:
    cols = {
        "time": [ns(r["time"]) for r in rows],
        "closeTime": [ns(r["time"] + 60_000) for r in rows],
        "open": [repr(r["open"]) for r in rows],
        "high": [repr(r["high"]) for r in rows],
        "low": [repr(r["low"]) for r in rows],
        "close": [repr(r["close"]) for r in rows],
        "volume": [repr(r["volume"]) for r in rows],
        "buyVolume": [repr(r["buyVolume"]) for r in rows],
        "sellVolume": [repr(r["sellVolume"]) for r in rows],
        "delta": [repr(r["delta"]) for r in rows],
    }
    session.queue.put_nowait({
        "type": "replace",
        "page": {
            "instrumentId": session.params["instrument"]["instrumentId"],
            "seriesId": session.params["series"]["seriesId"],
            "columns": cols,
            "forming": None,
            "range": None,
            "gaps": [],
            "hasMoreBefore": False,
            "nextBefore": None,
            "source": None,
            "fill": {"state": "done", "problem": None},
            "revision": 1,
        },
    })


def _push_flow_append(session, rows: list[dict]) -> None:
    cols = {
        "time": [ns(r["time"]) for r in rows],
        "closeTime": [ns(r["time"] + 60_000) for r in rows],
        "open": [repr(r["open"]) for r in rows],
        "high": [repr(r["high"]) for r in rows],
        "low": [repr(r["low"]) for r in rows],
        "close": [repr(r["close"]) for r in rows],
        "volume": [repr(r["volume"]) for r in rows],
        "buyVolume": [repr(r["buyVolume"]) for r in rows],
        "sellVolume": [repr(r["sellVolume"]) for r in rows],
        "delta": [repr(r["delta"]) for r in rows],
    }
    session.queue.put_nowait({"type": "append", "columns": cols, "revision": 1})


def _heavy_indicator_frame(n: int = 10_000) -> dict:
    times = [1_762_000_000_000 + i * 60_000 for i in range(n)]
    return {
        "type": "indicator",
        "instanceId": "ind-heavy",
        "op": "replace",
        "replay": False,
        "meta": [{"id": f"p{k}", "kind": "plot", "title": f"P{k}"} for k in range(6)],
        "time": times,
        "values": {f"p{k}": [float(i + k) * 0.25 for i in range(n)] for k in range(6)},
        "colors": {f"p{k}": [None] * n for k in range(6)},
    }


def test_streams_split_preserves_rows_and_orjson_roundtrip():
    n = 10_000
    item = _heavy_indicator_frame(n)
    chunks = streams.split(item)
    assert len(chunks) >= 1
    assert sum(len(c["time"]) for c in chunks) == n
    assert orjson.loads(orjson.dumps(chunks[0]))["type"] == "indicator"


@pytest.mark.timing
def test_streams_split_uses_orjson_under_10ms():
    """Heavy multi-output indicator frames serialize and split via orjson in <= 10 ms."""
    item = _heavy_indicator_frame(10_000)
    streams.split(item)
    best_ms = min(
        (lambda t0: (streams.split(item), (time.perf_counter() - t0) * 1000)[1])(time.perf_counter())
        for _ in range(5)
    )
    assert best_ms <= 10.0, f"streams.split took {best_ms:.2f} ms (> 10 ms)"


@pytest.mark.slow
def test_native_cvd_delta_heatmap_and_write_chart(tmp_path):
    """Order-flow indicators compute exact trade CVD/Delta and write_chart supports footprint + order-flow indicators."""
    class Ctx:
        workspace_id = "w1"

    async def main():
        market = OrderFlowMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            entries = await app.catalog.entries()
            by_id = {e["id"]: e for e in entries if e["source"] == "builtin"}
            assert {"cvd", "delta", "liquidity_heatmap", "footprint"} <= set(by_id)
            for oid in ("cvd", "delta", "liquidity_heatmap", "footprint"):
                assert by_id[oid]["category"] == "Order flow"

            created = await actions.write_chart(app, {
                "operation": {
                    "op": "create",
                    "symbol": "okx:BTC/USDT",
                    "timeframe": "1m",
                    "indicators": [
                        {"name": "cvd", "params": {"reset": "none"}},
                        {"name": "delta"},
                        {"name": "liquidity_heatmap"},
                    ],
                },
            }, Ctx())
            chart_id = created["chartId"]
            edited = await actions.write_chart(app, {
                "operation": {
                    "op": "edit",
                    "chartId": chart_id,
                    "baseRevision": created["revision"],
                    "changes": [{"kind": "chart_type", "chartType": "footprint"}],
                },
            }, Ctx())
            assert edited["revision"] == created["revision"] + 1
            detail = await actions.read_chart(app, {"view": "one", "chartId": chart_id}, Ctx())
            assert detail["chart"]["chartType"] == "footprint"
            assert {ind["name"] for ind in detail["indicators"]} == {"cvd", "delta", "liquidity_heatmap"}

            day1_start = 1_762_041_480_000  # 2025-11-01T23:58:00Z
            rows = _bars_with_flow(5, start_ms=day1_start, step_ms=60_000)

            async def feed_task():
                while not market.sessions:
                    await asyncio.sleep(0.01)
                _push_flow_replace(market.sessions[-1], rows)
                market.sessions[-1].status("live")

            feeder = asyncio.create_task(feed_task())
            data = await actions.read_data(app, {
                "symbol": "okx:BTC/USDT",
                "timeframe": "1m",
                "indicators": [
                    {"id": "c_none", "name": "cvd", "params": {"reset": "none"}},
                    {"id": "c_sess", "name": "cvd", "params": {"reset": "session"}},
                    {"id": "d1", "name": "delta"},
                ],
                "limit": 10,
            }, Ctx())
            await feeder

            cols = data["columns"]
            idx_d = cols.index("d1.delta")
            idx_cn = cols.index("c_none.cvd")
            idx_cs = cols.index("c_sess.cvd")
            expected_deltas = [r["delta"] for r in rows]
            got_deltas = [r[idx_d] for r in data["rows"]]
            assert got_deltas == pytest.approx(expected_deltas)

            running = 0.0
            expected_none = []
            for d in expected_deltas:
                running += d
                expected_none.append(running)
            assert [r[idx_cn] for r in data["rows"]] == pytest.approx(expected_none)
            assert data["rows"][2][idx_cs] == pytest.approx(expected_deltas[2])
        finally:
            await app.close()

    asyncio.run(main())


def test_orderflow_alerts_cvd_delta_and_footprint_fire_on_exact_bar(tmp_path):
    """CVD, Delta, and Footprint stacked-imbalance alerts fire on the exact same bar as drawn."""
    async def main():
        market = OrderFlowMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")

        class Quiet:
            async def deliver(self, *args):
                return {}

        app.alerts.notifier = Quiet()
        app.store.put_object("seeded", {"id": "w1"}, "w1")
        app.workspace_opened("w1")
        try:
            target = {"kind": "series", "instrument": BTC, "series": series_of(BTC)}
            delta_alert = await app.create_alert("w1", AlertCreate.model_validate({
                "spec": {
                    "target": target,
                    "conditions": [{
                        "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "delta"}, "output": "delta"},
                        "op": "greater",
                        "right": {"kind": "value", "value": 50.0},
                    }],
                    "frequency": "once_per_bar",
                    "message": "delta spike",
                },
            }))
            cvd_alert = await app.create_alert("w1", AlertCreate.model_validate({
                "spec": {
                    "target": target,
                    "conditions": [{
                        "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "cvd"}, "params": {"reset": "none"}, "output": "cvd"},
                        "op": "greater",
                        "right": {"kind": "value", "value": 100.0},
                    }],
                    "frequency": "once_per_bar",
                    "message": "cvd break",
                },
            }))
            fp_alert = await app.create_alert("w1", AlertCreate.model_validate({
                "spec": {
                    "target": target,
                    "conditions": [{
                        "left": {
                            "kind": "alertcondition",
                            "definition": {"source": "builtin", "id": "footprint"},
                            "params": {"imbalanceRatio": 3.0, "minImbalanceRun": 3},
                            "condition": "stacked_buy",
                        },
                        "op": "triggered",
                    }],
                    "frequency": "once_per_bar",
                    "message": "stacked buy imbalance",
                },
            }))

            for _ in range(200):
                if market.sessions:
                    break
                await asyncio.sleep(0.01)
            assert market.sessions
            bar_session = market.sessions[0]

            base_ms = 1_762_041_600_000
            initial = [
                {"time": base_ms, "open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 100, "buyVolume": 60, "sellVolume": 40, "delta": 20.0},
                {"time": base_ms + 60_000, "open": 100.5, "high": 101, "low": 100, "close": 100.8, "volume": 120, "buyVolume": 70, "sellVolume": 50, "delta": 20.0},
            ]
            _push_flow_replace(bar_session, initial)
            bar_session.status("live")

            for _ in range(200):
                if market.fp_sessions:
                    break
                await asyncio.sleep(0.01)
            assert market.fp_sessions
            fp_session = market.fp_sessions[0]
            fp_session.push_snapshot([
                {"time": base_ms, "delta": 20.0, "poc": 100.5, "buyImbalanceRuns": [], "sellImbalanceRuns": []},
                {"time": base_ms + 60_000, "delta": 20.0, "poc": 100.8, "buyImbalanceRuns": [], "sellImbalanceRuns": []},
            ])
            for _ in range(50):
                await asyncio.sleep(0.01)

            assert app.store.fired("w1", None, None, 50) == []

            trigger_ms = base_ms + 120_000
            _push_flow_append(bar_session, [
                {"time": trigger_ms, "open": 100.8, "high": 103, "low": 100.5, "close": 102.5, "volume": 200, "buyVolume": 140, "sellVolume": 60, "delta": 80.0},
            ])
            fp_session.push_bar({
                "time": trigger_ms,
                "delta": 80.0,
                "poc": 102.0,
                "buyImbalanceRuns": [{"fromPrice": 101.0, "toPrice": 102.0, "count": 3}],
                "sellImbalanceRuns": [],
            }, closed=True)
            for _ in range(100):
                if len(app.store.fired("w1", None, None, 50)) >= 3:
                    break
                await asyncio.sleep(0.02)

            fired = app.store.fired("w1", None, None, 50)
            by_alert = {e["alertId"]: e for e in fired}
            assert delta_alert["id"] in by_alert and by_alert[delta_alert["id"]]["barTime"] == trigger_ms
            assert cvd_alert["id"] in by_alert and by_alert[cvd_alert["id"]]["barTime"] == trigger_ms
            assert fp_alert["id"] in by_alert and by_alert[fp_alert["id"]]["barTime"] == trigger_ms
        finally:
            await app.close()

    asyncio.run(main())


def test_watchlist_over_200_rejected_and_200_allowed(tmp_path):
    """Watchlists with <= 200 members work in Chart alerts; > 200 are rejected cleanly."""
    async def main():
        coins = [coin(i) for i in range(201)]
        market = FakeMarket(instruments=coins)
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        app.store.put_object("seeded", {"id": "w1"}, "w1")
        app.workspace_opened("w1")
        try:
            wl_ok = market.add_watchlist("w1", "Ok200", [{"id": "s1", "name": "", "members": [{"instrument": c} for c in coins[:200]]}])
            wl_big = market.add_watchlist("w1", "TooBig201", [{"id": "s1", "name": "", "members": [{"instrument": c} for c in coins]}])
            assert watchlists.member_count(wl_ok) == 200
            assert watchlists.member_count(wl_big) == 201

            for _ in range(50):
                if wl_big["id"] in app.watchlists._cache.get("w1", {}):
                    break
                await asyncio.sleep(0.01)

            cond = [{"left": {"kind": "price"}, "op": "crossing", "right": {"kind": "value", "value": 100}}]
            created = await app.create_alert("w1", AlertCreate.model_validate({
                "spec": {"target": {"kind": "watchlist", "watchlistId": wl_ok["id"], "timeframe": "1m"}, "conditions": cond},
            }))
            assert created["state"] == "active"

            with pytest.raises(ContractError) as exc:
                await app.create_alert("w1", AlertCreate.model_validate({
                    "spec": {"target": {"kind": "watchlist", "watchlistId": wl_big["id"], "timeframe": "1m"}, "conditions": cond},
                }))
            assert exc.value.code == "invalid_input"
            assert "200" in exc.value.message
        finally:
            await app.close()

    asyncio.run(main())


def test_lock_free_footprint_backfill_does_not_block_1m_and_bincount_cache_is_exact(tmp_path, monkeypatch):
    """Slow 1D archive download never blocks concurrent 1m read_footprint, and closed-bar cache avoids recomputing."""
    import numpy as np

    from modules.market.backend.app import Market
    from modules.market.backend.common import DAY_NS, NS, iso_of_ns, now_ns
    from modules.market.backend.microstructure import build_footprint_bars
    from modules.market.backend.microstructure_parts import footprint as footprint_part
    from modules.market.backend.sources.base import History, archive, row

    async def main():
        archive_entered = asyncio.Event()
        release_archive = asyncio.Event()

        class SlowArchiveFastRestSource:
            id = "okx"
            source_ids = ("okx",)
            descriptor = {
                "name": "OKX",
                "sourceIds": ["okx"],
                "kinds": ["trades"],
                "assetClasses": ["crypto"],
                "credentials": "none",
                "paid": False,
                "supports": ["history", "live"],
            }
            key_configured = True

            def __init__(self):
                self.settings = {}
                self.archive_calls = 0
                self.rest_calls = 0

            async def load_secrets(self, source_id: str) -> None:
                return

            async def describe(self, source_id: str) -> dict:
                scope = {"venues": ["okx"], "assetClasses": ["crypto"], "marketTypes": ["spot"]}
                return {
                    "concurrency": 4,
                    "requestsPerMinute": 300,
                    "rows": [
                        row(
                            scope,
                            "trades",
                            [("1m", "P30D", 100, {"archives": [archive("day", "2021-09-01", "PT2H", day_zone="+00:00")]})],
                            live="realtime",
                        )
                    ],
                }

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive_spec):
                if archive_spec is not None:
                    self.archive_calls += 1
                    archive_entered.set()
                    await release_archive.wait()
                    t0 = int(start) + 60 * NS
                    return History({
                        "time": np.asarray([t0, t0 + NS], dtype=np.int64),
                        "price": np.asarray([90_000.0, 90_010.0], dtype=np.float64),
                        "size": np.asarray([2.0, 3.0], dtype=np.float64),
                        "side": np.asarray([1, -1], dtype=np.int8),
                    })
                self.rest_calls += 1
                t0 = max(int(start), int(end) - 30 * NS)
                return History({
                    "time": np.asarray([t0, t0 + NS], dtype=np.int64),
                    "price": np.asarray([91_000.0, 91_010.0], dtype=np.float64),
                    "size": np.asarray([1.5, 0.5], dtype=np.float64),
                    "side": np.asarray([1, 1], dtype=np.int8),
                })

            async def close(self) -> None:
                return

        src = SlowArchiveFastRestSource()
        market = Market(None, tmp_path / "m_lockfree", sources=[src])
        try:
            await market.registry.refresh("okx")
            iid = market.identity.upsert_contracts("okx", [{
                "venueId": "okx",
                "symbol": "BTC/USDT",
                "displaySymbol": "BTC/USDT",
                "marketType": "spot",
                "assetClass": "crypto",
                "base": "BTC",
                "quote": "USDT",
                "calendarId": "24_7",
                "adjustmentEligible": False,
            }])[0]
            now = now_ns()
            today_mid = (now // DAY_NS) * DAY_NS
            rec = market.identity.record(iid)
            market.microstructure.write_trades(
                rec,
                {
                    "time": np.asarray([today_mid + NS], dtype=np.int64),
                    "price": np.asarray([90_500.0], dtype=np.float64),
                    "size": np.asarray([1.0], dtype=np.float64),
                    "side": np.asarray([1], dtype=np.int8),
                },
                source="okx",
                fetched=[(today_mid - 2 * 3600 * NS, now - 5 * 60 * NS)],
            )

            task_1d = asyncio.create_task(market.microstructure.read_footprint({
                "symbol": iid,
                "timeframe": "1d",
                "mode": "trades",
                "start": iso_of_ns(today_mid - 4 * DAY_NS),
                "end": iso_of_ns(now),
                "priceStep": 10.0,
            }))
            await asyncio.wait_for(archive_entered.wait(), timeout=2.0)

            res_1m = await asyncio.wait_for(
                market.microstructure.read_footprint({
                    "symbol": iid,
                    "timeframe": "1m",
                    "start": iso_of_ns(now - 2 * 60 * NS),
                    "end": iso_of_ns(now),
                    "priceStep": 10.0,
                }),
                timeout=2.0,
            )
            assert not task_1d.done()
            assert len(res_1m["bars"]) >= 1

            release_archive.set()
            res_1d = await asyncio.wait_for(task_1d, timeout=2.0)
            assert src.archive_calls == 1
            assert len(res_1d["bars"]) >= 1

            rng = np.random.default_rng(42)
            base_t = today_mid - DAY_NS
            n_trades = 50_000
            big_trades = {
                "time": np.sort(base_t + rng.integers(0, 3600 * NS, size=n_trades, dtype=np.int64)),
                "price": 90_000.0 + rng.normal(0.0, 80.0, size=n_trades),
                "size": rng.uniform(0.01, 2.0, size=n_trades),
                "side": rng.choice(np.asarray([-1, 1], dtype=np.int8), size=n_trades),
            }
            opens = np.asarray([base_t + k * 300 * NS for k in range(12)], dtype=np.int64)
            closes = opens + 300 * NS
            fast_bars = build_footprint_bars(opens, closes, big_trades, price_step=5.0, imbalance_ratio=3.0, min_run=3)
            assert len(fast_bars) == 12
            assert sum(b["volume"] for b in fast_bars) == pytest.approx(float(np.sum(big_trades["size"])), rel=1e-6)

            market.microstructure.write_trades(
                rec, big_trades, source="okx", fetched=[(base_t, base_t + 3600 * NS)]
            )

            build_calls = 0
            orig_build = footprint_part.build_footprint_bars

            def counting_build(*args, **kwargs):
                nonlocal build_calls
                build_calls += 1
                return orig_build(*args, **kwargs)

            monkeypatch.setattr(footprint_part, "build_footprint_bars", counting_build)

            first_read = await market.microstructure.read_footprint({
                "symbol": iid,
                "timeframe": "5m",
                "start": iso_of_ns(base_t),
                "end": iso_of_ns(base_t + 3600 * NS),
                "priceStep": 5.0,
            })
            assert build_calls == 1
            second_read = await market.microstructure.read_footprint({
                "symbol": iid,
                "timeframe": "5m",
                "start": iso_of_ns(base_t),
                "end": iso_of_ns(base_t + 3600 * NS),
                "priceStep": 5.0,
            })
            assert second_read["bars"] == first_read["bars"]
            assert build_calls == 1
        finally:
            release_archive.set()
            await market.close()

    asyncio.run(main())


def test_auto_cvd_and_delta_seamless_lower_tf_and_ticks_only_mode(tmp_path):
    """Auto mode mixes real trade delta with lower-TF read_data fallback; Ticks-only preserves None."""
    async def scenario():
        t0 = 1_700_000_000_000
        hour = 3_600_000
        read_data_calls: list[dict] = []

        class FakeClient:
            async def read_data(self, params: dict):
                read_data_calls.append(params)
                return {
                    "columns": [
                        {"name": "time", "unit": None},
                        {"name": "open", "unit": None},
                        {"name": "close", "unit": None},
                        {"name": "volume", "unit": None},
                    ],
                    "rows": [
                        [t0 + 60_000, 100.0, 101.0, 30.0],
                        [t0 + 360_000, 101.0, 100.5, 10.0],
                    ],
                }

        hub = SimpleNamespace(market=SimpleNamespace(client=FakeClient()))
        feed = Feed(hub, "s:btc:1h", BTC, {"seriesId": "s:btc:1h", "timeframe": "1h"}, None)
        feed.syminfo = {"timezone": "UTC"}
        feed.columns = {
            "time": [t0, t0 + hour],
            "closeTime": [t0 + hour, t0 + 2 * hour],
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [40.0, 110.0],
            "buyVolume": [None, 80.0],
            "sellVolume": [None, 30.0],
            "delta": [None, 50.0],
        }
        feed.ready.set()

        mgr = orderflow.NativeOrderFlowManager()
        auto_msgs: list[dict] = []
        inst_auto = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, auto_msgs.append)
        assert auto_msgs[0]["values"]["cvd"] == [40.0, 90.0]

        assert inst_auto._lower_tf_task is not None
        await inst_auto._lower_tf_task
        assert read_data_calls and read_data_calls[0]["timeframe"] == "5m"
        assert auto_msgs[-1]["values"]["cvd"] == [20.0, 70.0]

        feed.forming = {
            "time": t0 + 2 * hour, "closeTime": t0 + 3 * hour,
            "open": 102.0, "high": 102.0, "low": 100.0, "close": 100.5, "volume": 15.0,
            "buyVolume": None, "sellVolume": None, "delta": None,
        }
        inst_auto.on_forming(feed)
        assert auto_msgs[-1]["op"] == "update"
        assert auto_msgs[-1]["values"]["cvd"] == [55.0]

        ticks_msgs: list[dict] = []
        inst_ticks = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "ticks", "reset": "none"}, ticks_msgs.append)
        assert ticks_msgs[0]["values"]["cvd"] == [None, 50.0]

        mgr.detach(inst_auto, auto_msgs.append)
        mgr.detach(inst_ticks, ticks_msgs.append)

        catalog = Catalog(SimpleNamespace(), tmp_path / "user_ind")
        legacy_def = catalog.definition({"source": "builtin", "id": "cumulative_volume_delta"})
        assert legacy_def.path.name == "cumulative_volume_delta.py"

        fake_app = SimpleNamespace(
            catalog=SimpleNamespace(
                entries=lambda: asyncio.sleep(
                    0,
                    result=[
                        {"id": "cvd", "source": "builtin", "title": "Cumulative Volume Delta", "shortTitle": "CVD", "category": "Volume", "overlay": False},
                        {"id": "cumulative_volume_delta", "source": "builtin", "title": "Cumulative Volume Delta", "shortTitle": "CVD", "category": "Volume", "overlay": False},
                    ],
                )
            )
        )
        listed = await actions.read_indicator(fake_app, {"view": "list"}, SimpleNamespace(workspace_id="w1"))
        assert [item["name"] for item in listed["indicators"]] == ["cvd"]

    asyncio.run(scenario())


def test_authoring_read_returns_readonly_doc_for_native_orderflow():
    """Reading native cvd/delta/liquidity_heatmap/footprint returns read-only docs instead of not_found."""
    async def scenario():
        for ind_id in ("cvd", "delta", "liquidity_heatmap", "footprint"):
            doc = await authoring.read({"sourceKey": f"builtin/{ind_id}"})
            assert doc["readOnly"] is True
            assert doc["sourceKey"] == f"builtin/{ind_id}"
            assert doc["content"].strip()

        with pytest.raises(ContractError) as exc:
            await authoring.read({"sourceKey": "builtin/does_not_exist"})
        assert exc.value.code == "not_found"

    asyncio.run(scenario())


def test_footprint_alert_rejects_weekly_pauses_on_unsupported_and_tap_deduplicates(tmp_path):
    """Footprint alerts reject 1w/1mo, pause with reason on footprint_session error, and Tap deduplicates same-ts appends."""
    async def scenario():
        observed: list[tuple[int, bool]] = []
        watching = SimpleNamespace(
            rebase=lambda: None,
            observe=lambda ts, closed, seq=None: observed.append((ts, closed)),
            on_indicator_error=lambda code, msg: None,
            alerts=SimpleNamespace(source_changed_for=lambda *_: None),
            alert_id="a1",
        )
        tap = alerting.Tap(watching, {"kind": "indicator", "definition": {"source": "builtin", "id": "delta"}, "output": "delta"})
        tap({"op": "replace", "time": [1000, 2000], "values": {"delta": [10.0, 20.0]}})
        tap({"op": "append", "time": [2000], "values": {"delta": [25.0]}})
        assert tap.times == [1000, 2000]
        assert tap.value("delta", 2000, True) == 25.0

        market = FakeMarket()
        app = make_alerts_app(tmp_path, market)
        app.alerts.open.add("w1")
        try:
            weekly_spec = {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1w")},
                "conditions": [{
                    "left": {
                        "kind": "alertcondition",
                        "definition": {"source": "builtin", "id": "footprint"},
                        "params": {"priceStep": 0, "imbalanceRatio": 3.0, "minImbalanceRun": 3},
                        "condition": "stacked_buy",
                    },
                    "op": "triggered",
                }],
                "frequency": "once",
                "expiresAt": None,
                "message": "fp",
                "name": None,
                "channels": {"toast": True, "sound": False, "mobile": False},
            }
            with pytest.raises(ContractError) as exc:
                await app.alerts.create("w1", weekly_spec)
            assert exc.value.code == "invalid_input"

            orig_subscribe = market.subscribe

            async def failing_fp_subscribe(name: str, params: dict):
                if name == "market.footprint_session":
                    raise ContractError("unsupported", "No trades available for this instrument")
                return await orig_subscribe(name, params)

            market.subscribe = failing_fp_subscribe
            intraday_spec = {
                **weekly_spec,
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1m")},
            }
            created = await app.alerts.create("w1", intraday_spec)
            session = await market.session(BTC["instrumentId"])
            now = 1_700_000_000_000
            session.replace([
                {"time": now, "closeTime": now + 60_000, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
            ])
            for _ in range(50):
                cur = app.alerts.get("w1", created["id"])
                if cur["state"] == "paused":
                    break
                await asyncio.sleep(0.02)
            paused = app.alerts.get("w1", created["id"])
            assert paused["state"] == "paused", paused
            assert paused["reason"]["code"] == "unsupported"
            assert "No trades" in paused["reason"]["message"]
        finally:
            await app.close()

    asyncio.run(scenario())


def test_orderflow_cvd_lower_tf_follows_next_cursor_and_on_appended() -> None:
    async def _run() -> None:
        t0 = 1_700_000_000_000
        t1 = t0 + 3_600_000
        t2 = t1 + 3_600_000
        cursors_seen: list[str | None] = []

        async def fake_read_data(req: dict):
            cursors_seen.append(req.get("cursor"))
            if req.get("cursor") is None:
                return {
                    "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                    "rows": [
                        [t0 + 60_000, 100.0, 101.0, 10.0, 8.0, 2.0],
                    ],
                    "nextCursor": "page-2",
                }
            return {
                "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                "rows": [
                    [t1 + 60_000, 101.0, 102.0, 10.0, 3.0, 7.0],
                    [t2 + 60_000, 102.0, 103.0, 10.0, 9.0, 1.0],
                ],
                "nextCursor": None,
            }

        feed = _FakeFeed("s1", [t0, t1], [100.0, 101.0], client=SimpleNamespace(read_data=fake_read_data))
        mgr = NativeOrderFlowManager()
        events: list[dict] = []
        inst = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, events.append)
        assert inst._lower_tf_task is not None
        await inst._lower_tf_task

        assert cursors_seen[:2] == [None, "page-2"]
        assert inst.output is not None
        assert inst.output["values"]["cvd"] == [6.0, 2.0]

        feed.columns["time"].append(t2)
        feed.columns["closeTime"].append(t2 + 3_600_000)
        feed.columns["open"].append(102.0)
        feed.columns["high"].append(103.0)
        feed.columns["low"].append(101.0)
        feed.columns["close"].append(102.0)
        feed.columns["volume"].append(10.0)
        inst.on_appended(feed, 1)
        assert inst._lower_tf_task is not None
        await inst._lower_tf_task
        assert inst.output["values"]["cvd"] == [6.0, 2.0, 10.0]

        feed.forming = {"time": t2 + 3_600_000, "open": 102.0, "close": 104.0, "volume": 5.0, "buyVolume": 4.0, "sellVolume": 1.0}
        inst.on_forming(feed)
        late_events: list[dict] = []
        await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, late_events.append)
        assert [ev["op"] for ev in late_events] == ["replace", "update"]
        assert late_events[1]["values"]["cvd"] == [13.0]
        mgr.detach(inst, late_events.append)
        mgr.detach(inst, events.append)

    asyncio.run(_run())


def test_orderflow_projected_feed_source_time_and_brick_skip() -> None:
    async def _run() -> None:
        t0 = 1_700_000_000_000
        t1 = t0 + 3_600_000
        calls = {"ha": 0, "renko": 0}

        async def ha_read_data(_req):
            calls["ha"] += 1
            return {
                "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                "rows": [[t0 + 60_000, 10.0, 11.0, 10.0, 7.0, 2.0]],
            }

        ha_feed = _FakeFeed(
            "ha", [t0 + 1, t1 + 1], [10.0, 11.0],
            projected=True, source_times=[t0, t1],
            client=SimpleNamespace(read_data=ha_read_data),
        )
        mgr = NativeOrderFlowManager()
        inst_ha = await mgr.attach(ha_feed, {"source": "builtin", "id": "delta"}, {"mode": "auto"}, lambda _: None)
        assert inst_ha._lower_tf_task is not None
        await inst_ha._lower_tf_task
        assert calls["ha"] == 1
        assert inst_ha.output is not None
        assert inst_ha.output["values"]["delta"][0] == 5.0

        async def renko_read_data(_req):
            calls["renko"] += 1
            return {"columns": [], "rows": []}

        renko_feed = _FakeFeed(
            "renko", [t0, t0 + 1], [10.0, 12.0],
            projected=True, source_times=[t0, t0],
            client=SimpleNamespace(read_data=renko_read_data),
        )
        inst_renko = await mgr.attach(renko_feed, {"source": "builtin", "id": "delta"}, {"mode": "auto"}, lambda _: None)
        assert inst_renko._lower_tf_task is None
        assert calls["renko"] == 0
        inst_ha.close()
        inst_renko.close()

    asyncio.run(_run())


def test_footprint_alert_session_deduplicates_closed_and_forming_frames() -> None:
    feed = _FakeFeed("fp", [1_700_000_000_000], [100.0], timeframe="5m")
    out: list[dict] = []
    session = FootprintAlertSession(feed, feed, {}, out.append)
    bar = {
        "time": 1_700_000_000_000,
        "buyImbalanceRuns": [{"fromPrice": 100, "toPrice": 102, "count": 3}],
        "sellImbalanceRuns": [],
        "poc": 101.0,
        "delta": 25.0,
    }
    session.handle_item({"type": "bar", "bar": bar, "closed": False})
    session.handle_item({"type": "bar", "bar": bar, "closed": False})
    assert len(out) == 1
    assert out[0]["op"] == "update"

    session.handle_item({"type": "bar", "bar": bar, "closed": True})
    session.handle_item({"type": "bar", "bar": bar, "closed": True})
    assert len(out) == 2
    assert out[1]["op"] == "append"


def test_catalog_refs_hides_duplicate_cvd_and_native_i18n(tmp_path: Path) -> None:
    catalog = Catalog(SimpleNamespace(), tmp_path / "indicators")
    refs = catalog.refs()
    builtin_ids = [r["id"] for r in refs if r["source"] == "builtin"]
    assert builtin_ids.count("cvd") == 1
    assert "cumulative_volume_delta" not in builtin_ids
    legacy_def = catalog.definition({"source": "builtin", "id": "cumulative_volume_delta"})
    assert legacy_def.path.name == "cumulative_volume_delta.py"

    entry = native_catalog_entry({"source": "builtin", "id": "liquidity_heatmap"})
    assert entry["description"]
    assert entry["category"]
    assert entry["inputs"][0]["tooltip"]


def test_orderflow_ltf_bounded_start_reaches_multi_page_window() -> None:
    async def _run() -> None:
        hour_ms = 3_600_000
        t0 = 1_700_000_000_000
        times = [t0 + i * hour_ms for i in range(500)]
        seen_starts: list[int] = []

        async def fake_read_data(req: dict):
            dt_start = datetime.fromisoformat(req["start"].replace("Z", "+00:00"))
            seen_starts.append(int(dt_start.astimezone(UTC).timestamp() * 1000))
            return {
                "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                "rows": [[t0 + 60_000, 100.0, 101.0, 10.0, 7.0, 3.0]],
                "nextCursor": None,
            }

        feed = _FakeFeed("s-multipage", times, [100.0] * len(times), timeframe="1h", client=SimpleNamespace(read_data=fake_read_data))
        mgr = NativeOrderFlowManager()
        inst = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, lambda _: None)
        assert inst._lower_tf_task is not None
        await inst._lower_tf_task
        assert seen_starts and seen_starts[0] == t0
        inst.close()

    asyncio.run(_run())
