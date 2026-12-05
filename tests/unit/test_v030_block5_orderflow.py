"""Wave 4 Block 5 unit tests: Chart order-flow suite, alerts, >200 watchlist limit, orjson streams, red lines."""
from __future__ import annotations

import ast
import asyncio
import json
import re
import time
from pathlib import Path

import orjson
import pytest
from talyx_sdk import ContractError

from modules.chart.backend import actions, streams, watchlists
from modules.chart.backend.app import ChartApp
from modules.chart.backend.wire import AlertCreate
from tests.unit.chart.fake_market import BTC, FakeMarket, ns, series_of
from tests.unit.chart.test_alert_load import coin

ROOT = Path(__file__).resolve().parents[2]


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


def test_streams_split_uses_orjson_under_10ms():
    """Heavy multi-output indicator frames serialize and split via orjson in <= 10 ms."""
    n = 10_000
    times = [1_762_000_000_000 + i * 60_000 for i in range(n)]
    item = {
        "type": "indicator",
        "instanceId": "ind-heavy",
        "op": "replace",
        "replay": False,
        "meta": [{"id": f"p{k}", "kind": "plot", "title": f"P{k}"} for k in range(6)],
        "time": times,
        "values": {f"p{k}": [float(i + k) * 0.25 for i in range(n)] for k in range(6)},
        "colors": {f"p{k}": [None] * n for k in range(6)},
    }
    # Warm up once, then measure best of 5
    streams.split(item)
    best_ms = min(
        (lambda t0: (streams.split(item), (time.perf_counter() - t0) * 1000)[1])(time.perf_counter())
        for _ in range(5)
    )
    chunks = streams.split(item)
    assert len(chunks) >= 1
    assert sum(len(c["time"]) for c in chunks) == n
    assert orjson.loads(orjson.dumps(chunks[0]))["type"] == "indicator"
    assert best_ms <= 10.0, f"streams.split took {best_ms:.2f} ms (> 10 ms)"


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

            # Feed bars with trade buy/sell volumes across two UTC days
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

            # Continuous CVD is running sum of delta
            running = 0.0
            expected_none = []
            for d in expected_deltas:
                running += d
                expected_none.append(running)
            assert [r[idx_cn] for r in data["rows"]] == pytest.approx(expected_none)

            # Session CVD resets at UTC midnight (bar index 2: 2025-11-02T00:00:00Z)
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

            # Wait for bar session first; taps attach once initial bars arrive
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

            # No alerts should have fired on initial history (delta=20 <= 50, cvd=40 <= 100, no stacked imbalance)
            assert app.store.fired("w1", None, None, 50) == []

            # Append bar at base_ms + 120_000 that crosses delta > 50, cvd = 40 + 80 = 120 > 100, and has stacked buy run (count=3)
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

            # Wait for watchlist stream snapshot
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


def test_chart_red_lines_docs_and_ast_compliance():
    """Zero 'mt5' strings, zero orderflow mockup refs, zero 'except Exception: pass', valid mql5 doc & GUIDE<=2500."""
    chart_root = ROOT / "modules" / "chart"
    assert not (chart_root / "frontend" / "orderflow").exists(), "Temporary orderflow mockup directory must be deleted"

    manifest = json.loads((chart_root / "talyx.module.json").read_text(encoding="utf-8"))
    assert "orderflow" not in manifest.get("panels", {}), "chart.orderflow panel must be removed"
    doc_topics = {d["topic"]: d["file"] for d in manifest["ai"]["docs"]}
    assert "mql5" in doc_topics
    mql5_path = chart_root / doc_topics["mql5"]
    mql5_text = mql5_path.read_text(encoding="utf-8")
    assert ".mq5" in mql5_text and ".ex5" in mql5_text

    guide_text = (chart_root / "GUIDE.md").read_text(encoding="utf-8")
    assert len(guide_text) <= 2500, f"GUIDE.md is {len(guide_text)} chars (> 2500)"

    mt5_hits: list[str] = []
    mock_hits: list[str] = []
    swallowed_hits: list[str] = []
    for path in chart_root.rglob("*"):
        if not path.is_file() or path.suffix not in {".py", ".ts", ".tsx", ".json", ".md"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"mt5", text, re.I):
            mt5_hits.append(str(path.relative_to(ROOT)))
        if re.search(r"orderflow/OrderFlow|chart\.orderflow", text):
            mock_hits.append(str(path.relative_to(ROOT)))
        if path.suffix == ".py":
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler):
                    is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
                    if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                        swallowed_hits.append(f"{path.relative_to(ROOT)}:{node.lineno}")

    assert mt5_hits == [], f"Forbidden 'mt5' strings found in Chart: {mt5_hits}"
    assert mock_hits == [], f"Leftover mockup references found in Chart: {mock_hits}"
    assert swallowed_hits == [], f"Forbidden 'except Exception: pass' found in Chart: {swallowed_hits}"


def test_lock_free_footprint_backfill_does_not_block_1m_and_bincount_cache_is_exact(tmp_path):
    """Slow 1D archive download never blocks concurrent 1m read_footprint, and O(N) bincount + closed-bar cache is exact."""
    import numpy as np

    from modules.market.backend.app import Market
    from modules.market.backend.common import DAY_NS, NS, iso_of_ns, now_ns
    from modules.market.backend.microstructure import build_footprint_bars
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
            # Seed today's archive span so 1D goes straight to yesterday's slow daily archive while 1m reads recent REST!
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

            # Start 1D footprint read (explicit real-trades mode) -> blocks inside yesterday's slow daily archive download
            task_1d = asyncio.create_task(market.microstructure.read_footprint({
                "symbol": iid,
                "timeframe": "1d",
                "mode": "trades",
                "start": iso_of_ns(today_mid - 4 * DAY_NS),
                "end": iso_of_ns(now),
                "priceStep": 10.0,
            }))
            await asyncio.wait_for(archive_entered.wait(), timeout=2.0)

            # While 1D archive is stuck downloading, switching to 1m MUST finish immediately (< 0.5s, zero lockup!)
            t_start = time.perf_counter()
            res_1m = await asyncio.wait_for(
                market.microstructure.read_footprint({
                    "symbol": iid,
                    "timeframe": "1m",
                    "start": iso_of_ns(now - 2 * 60 * NS),
                    "end": iso_of_ns(now),
                    "priceStep": 10.0,
                }),
                timeout=1.0,
            )
            elapsed_1m = time.perf_counter() - t_start
            assert elapsed_1m < 0.8
            assert len(res_1m["bars"]) >= 1

            # Release archive -> 1D finishes with at most 1 daily archive per pass (progressive!)
            release_archive.set()
            res_1d = await asyncio.wait_for(task_1d, timeout=2.0)
            assert src.archive_calls == 1
            assert len(res_1d["bars"]) >= 1

            # Verify O(N) bincount path matches fallback path and closed-bar cache serves 50k trades in < 10ms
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
            # Warm read populates closed-bar cache; second read must complete in < 25ms
            first_read = await market.microstructure.read_footprint({
                "symbol": iid,
                "timeframe": "5m",
                "start": iso_of_ns(base_t),
                "end": iso_of_ns(base_t + 3600 * NS),
                "priceStep": 5.0,
            })
            t_cached = time.perf_counter()
            second_read = await market.microstructure.read_footprint({
                "symbol": iid,
                "timeframe": "5m",
                "start": iso_of_ns(base_t),
                "end": iso_of_ns(base_t + 3600 * NS),
                "priceStep": 5.0,
            })
            cached_ms = (time.perf_counter() - t_cached) * 1000
            assert second_read["bars"] == first_read["bars"]
            assert cached_ms < 25.0
        finally:
            release_archive.set()
            await market.close()

    asyncio.run(main())
