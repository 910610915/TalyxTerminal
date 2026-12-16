"""Layout drawing sync: atomic peer mirroring, undo/redo history hygiene, validation, alerts and streams."""
import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from talyx_sdk import ContractError

from modules.chart.backend.app import ChartApp
from modules.chart.backend.document import COMMANDS
from modules.chart.backend.routes import router
from modules.chart.backend.wire import AlertCreate, ChartCommit, ChartCreate, ChartStep
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, series_of
from tests.unit.chart.test_chart_flow import Reader


def _commit(chart_id: str, revision: int, *commands, sync_chart_ids: list[str] = ()):
    return ChartCommit(
        chartId=chart_id,
        baseRevision=revision,
        commands=COMMANDS.validate_python(list(commands)),
        syncChartIds=list(sync_chart_ids),
    )


def _hline(drawing_id: str, price: float, *, sync: str | None = "layout", pane_id: str = "price", color: str | None = None):
    value = {
        "id": drawing_id,
        "tool": "hline",
        "points": [{"time": 1_700_000_000_000, "price": price}],
        "paneId": pane_id,
    }
    if sync is not None:
        value["sync"] = sync
    if color is not None:
        value["style"] = {"color": color}
    return value


def _drawings(app: ChartApp, chart_id: str, group: str | None = None):
    doc = app.charts.entry("w1", chart_id).document
    key = group or f"{doc.series['instrumentId']}:{doc.series['priceBasis']}"
    return doc.drawings.get(key, [])


def test_layout_drawing_sync_mirrors_across_timeframes_and_symbols(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d")))["chartId"]
        c2 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]
        c3 = (await app.create_chart("w1", ChartCreate(instrumentId=ETH["instrumentId"], timeframe="1h")))["chartId"]

        # Add a synced drawing and a local drawing on c1 (1D).
        res = await app.commit(
            "w1",
            _commit(
                c1, 1,
                {"type": "drawing.add", "value": _hline("d-sync", 60000.0, sync="layout")},
                {"type": "drawing.add", "value": _hline("d-local", 58000.0, sync=None)},
                sync_chart_ids=[c2, c3],
            ),
        )
        assert {item["chartId"] for item in res["syncedCharts"]} == {c2, c3}
        assert [d.id for d in _drawings(app, c1)] == ["d-sync", "d-local"]
        assert [d.id for d in _drawings(app, c2)] == ["d-sync"]
        # c3 currently views ETH, so its ETH group is empty while its BTC group already received d-sync.
        assert _drawings(app, c3) == []
        assert [d.id for d in _drawings(app, c3, f"{BTC['instrumentId']}:last")] == ["d-sync"]

        # Switching c3 to BTC immediately exposes the synced drawing without extra work.
        await app.commit("w1", _commit(c3, 2, {"type": "selection.set", "instrumentId": BTC["instrumentId"]}))
        assert [d.id for d in _drawings(app, c3)] == ["d-sync"]

        # Edit d-sync on c2 (move price, change style, set timeframe visibility) -> mirrors to c1 and c3.
        await app.commit(
            "w1",
            _commit(
                c2, 2,
                {
                    "type": "drawing.update",
                    "id": "d-sync",
                    "patch": {
                        "points": [{"time": 1_700_000_000_000, "price": 62500.0}],
                        "style": {"color": "#f36b21"},
                        "visibility": {"minutes": {"enabled": True, "from": 1, "to": 60}},
                    },
                },
                sync_chart_ids=[c1, c3],
            ),
        )
        for cid in (c1, c2, c3):
            synced = next(d for d in _drawings(app, cid) if d.id == "d-sync")
            assert synced.points[0].price == 62500.0
            assert synced.style.color == "#f36b21"
            assert synced.visibility["minutes"].to == 60

        # Bulk remove on c2 removes synced d-sync from c1 and c3, while leaving c1's local drawing untouched.
        await app.commit("w1", _commit(c2, 3, {"type": "drawing.bulk", "remove": True}, sync_chart_ids=[c1, c3]))
        assert [d.id for d in _drawings(app, c1)] == ["d-local"]
        assert _drawings(app, c2) == []
        assert _drawings(app, c3) == []

        await app.close()

    asyncio.run(main())


def test_promote_demote_and_copyof_collision_handling(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d")))["chartId"]
        await app.commit(
            "w1",
            _commit(
                c1, 1,
                {"type": "drawing.add", "value": _hline("same", 50000.0, sync=None)},
                {"type": "drawing.add", "value": _hline("diverged", 51000.0, sync=None)},
            ),
        )
        # Splitting a 1-chart layout copies both unsynced drawings with identical ids.
        c2 = (await app.create_chart("w1", ChartCreate(copyOf=c1)))["chartId"]
        # User edits "diverged" locally on c2 before syncing from c1.
        await app.commit(
            "w1",
            _commit(
                c2, 1,
                {"type": "drawing.update", "id": "diverged", "patch": {"points": [{"time": 1_700_000_000_000, "price": 55555.0}]}},
                sync_chart_ids=[c1],
            ),
        )
        # Promote both on c1 -> "same" promotes in place on c2 (no duplicate), "diverged" keeps c2's edit under a local id.
        await app.commit(
            "w1",
            _commit(
                c1, 2,
                {"type": "drawing.update", "id": "same", "patch": {"sync": "layout"}},
                {"type": "drawing.update", "id": "diverged", "patch": {"sync": "layout"}},
                sync_chart_ids=[c2],
            ),
        )
        c2_drawings = {d.id: d for d in _drawings(app, c2)}
        assert c2_drawings["same"].sync == "layout" and c2_drawings["same"].points[0].price == 50000.0
        assert c2_drawings["diverged"].sync == "layout" and c2_drawings["diverged"].points[0].price == 51000.0
        assert c2_drawings["diverged-local"].sync is None and c2_drawings["diverged-local"].points[0].price == 55555.0
        assert len(c2_drawings) == 3

        # Stop syncing "same" on c1: stays locally on c1, disappears from c2.
        await app.commit(
            "w1",
            _commit(c1, 3, {"type": "drawing.update", "id": "same", "patch": {"sync": None}}, sync_chart_ids=[c2]),
        )
        assert next(d for d in _drawings(app, c1) if d.id == "same").sync is None
        assert "same" not in {d.id for d in _drawings(app, c2)}

        # Undo on c1 re-enables sync and restores "same" onto c2.
        await app.undo("w1", ChartStep(chartId=c1, syncChartIds=[c2]))
        assert next(d for d in _drawings(app, c1) if d.id == "same").sync == "layout"
        assert next(d for d in _drawings(app, c2) if d.id == "same").sync == "layout"

        await app.close()

    asyncio.run(main())


def test_cross_chart_undo_redo_history_hygiene(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d")))["chartId"]
        c2 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]

        # 1. c2 creates local drawing b1; c1 creates synced d1; c2 undoes b1 -> d1 stays intact on both charts.
        await app.commit("w1", _commit(c2, 1, {"type": "drawing.add", "value": _hline("b1", 40000.0, sync=None)}, sync_chart_ids=[c1]))
        await app.commit("w1", _commit(c1, 1, {"type": "drawing.add", "value": _hline("d1", 50000.0, sync="layout")}, sync_chart_ids=[c2]))
        await app.undo("w1", ChartStep(chartId=c2, syncChartIds=[c1]))
        assert [d.id for d in _drawings(app, c2)] == ["d1"]
        assert [d.id for d in _drawings(app, c1)] == ["d1"]

        # 2. c2 moves d1 to 52000; c1 still has its initial [] snapshot before d1 existed, so undo on c1 removes d1 on both!
        c2_rev = app.charts.entry("w1", c2).revision
        await app.commit(
            "w1",
            _commit(
                c2, c2_rev,
                {"type": "drawing.update", "id": "d1", "patch": {"points": [{"time": 1_700_000_000_000, "price": 52000.0}]}},
                sync_chart_ids=[c1],
            ),
        )
        assert _drawings(app, c1)[0].points[0].price == 52000.0
        await app.undo("w1", ChartStep(chartId=c1, syncChartIds=[c2]))
        assert _drawings(app, c1) == []
        assert _drawings(app, c2) == []

        # Redo on c1 restores d1@52000 on both charts.
        await app.redo("w1", ChartStep(chartId=c1, syncChartIds=[c2]))
        assert _drawings(app, c1)[0].points[0].price == 52000.0
        assert _drawings(app, c2)[0].points[0].price == 52000.0

        # 3. Deleting d1 on c2 prunes phantom no-op undo on c1 (when c1 has no other local steps) and c2 undo restores d1 on both.
        c3 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="4h")))["chartId"]
        c4 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="5m")))["chartId"]
        await app.commit("w1", _commit(c3, 1, {"type": "drawing.add", "value": _hline("dx", 61000.0, sync="layout")}, sync_chart_ids=[c4]))
        assert app.charts.entry("w1", c3).undo
        await app.commit("w1", _commit(c4, 2, {"type": "drawing.delete", "id": "dx"}, sync_chart_ids=[c3]))
        assert _drawings(app, c3) == []
        assert app.charts.entry("w1", c3).undo == []
        await app.undo("w1", ChartStep(chartId=c4, syncChartIds=[c3]))
        assert [d.id for d in _drawings(app, c3)] == ["dx"]
        assert [d.id for d in _drawings(app, c4)] == ["dx"]

        await app.close()

    asyncio.run(main())


def test_validation_rejects_subpane_and_brick_sync_and_clears_on_move_off_price(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
        c2 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]

        # Add an RSI subpane on c1.
        await app.commit(
            "w1",
            _commit(c1, 1, {"type": "indicator.add", "value": {"id": "rsi", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "pane-rsi"}}),
        )
        with pytest.raises(ValidationError, match="price-pane"):
            _commit(c1, 2, {"type": "drawing.add", "value": _hline("sub", 50.0, sync="layout", pane_id="pane-rsi")})

        # Synced drawing moved off price pane clears sync and disappears from peer.
        await app.commit("w1", _commit(c1, 2, {"type": "drawing.add", "value": _hline("mv", 50000.0, sync="layout")}, sync_chart_ids=[c2]))
        assert [d.id for d in _drawings(app, c2)] == ["mv"]
        await app.commit("w1", _commit(c1, 3, {"type": "drawing.update", "id": "mv", "patch": {"paneId": "pane-rsi"}}, sync_chart_ids=[c2]))
        moved = next(d for d in _drawings(app, c1) if d.id == "mv")
        assert moved.paneId == "pane-rsi" and moved.sync is None
        assert _drawings(app, c2) == []

        # Brick chart rejects synced drawings.
        brick = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
        await app.commit("w1", _commit(brick, 1, {"type": "chart_type.set", "chartType": "renko"}))
        with pytest.raises(ContractError, match="Brick chart"):
            await app.commit("w1", _commit(brick, 2, {"type": "drawing.add", "value": _hline("b-sync", 50000.0, sync="layout")}))

        await app.close()

    asyncio.run(main())


def test_peer_drawing_alert_follows_synced_updates_and_route_streams_peer_updates(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d")))["chartId"]
        c2 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]

        peer_reader = Reader(await app.chart_stream("w1", c2))
        first = await peer_reader.until(lambda item: item["type"] == "document")
        assert first["revision"] == 1

        # Add synced line on c1 -> c2 stream receives updated document.
        await app.commit("w1", _commit(c1, 1, {"type": "drawing.add", "value": _hline("d-alert", 60000.0, sync="layout")}, sync_chart_ids=[c2]))
        pushed = await peer_reader.until(lambda item: item["type"] == "document" and item["revision"] == 2)
        assert [d["id"] for d in pushed["document"]["drawings"][f"{BTC['instrumentId']}:last"]] == ["d-alert"]

        # Create a drawing alert bound to c2/d-alert.
        alert = await app.create_alert(
            "w1",
            AlertCreate(
                spec={
                    "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "15m"), "chartId": c2},
                    "conditions": [{
                        "left": {"kind": "price", "field": "close"},
                        "op": "crossing_up",
                        "right": {"kind": "drawing", "chartId": c2, "drawingId": "d-alert"},
                    }],
                }
            ),
        )
        stored = app.store.object("alert_drawings", alert["id"])
        assert stored["shapes"][f"{c2}/d-alert"]["points"][0]["price"] == 60000.0

        # Moving d-alert on c1 updates the alert geometry bound to c2!
        await app.commit(
            "w1",
            _commit(c1, 2, {"type": "drawing.update", "id": "d-alert", "patch": {"points": [{"time": 1_700_000_000_000, "price": 64000.0}]}}, sync_chart_ids=[c2]),
        )
        stored_after = app.store.object("alert_drawings", alert["id"])
        assert stored_after["shapes"][f"{c2}/d-alert"]["points"][0]["price"] == 64000.0

        # Deleting d-alert on c1 pauses c2's drawing alert with drawing_deleted!
        await app.commit("w1", _commit(c1, 3, {"type": "drawing.delete", "id": "d-alert"}, sync_chart_ids=[c2]))
        paused = app.alerts.records[alert["id"]][1]
        assert paused["state"] == "paused" and paused["reason"]["code"] == "drawing_deleted"

        await app.close()

    asyncio.run(main())


def test_http_routes_return_synced_charts_on_commit_undo_redo(tmp_path):
    app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
    client = TestClient(router(app))
    headers = {"x-talyx-workspace": "w1"}
    c1 = client.post("/charts/create", json={"instrumentId": BTC["instrumentId"], "timeframe": "1d"}, headers=headers).json()["chartId"]
    c2 = client.post("/charts/create", json={"instrumentId": BTC["instrumentId"], "timeframe": "15m"}, headers=headers).json()["chartId"]

    res = client.post(
        "/charts/commit",
        json={"chartId": c1, "baseRevision": 1, "commands": [{"type": "drawing.add", "value": _hline("r1", 70000.0, sync="layout")}], "syncChartIds": [c2]},
        headers=headers,
    ).json()
    assert res["revision"] == 2
    assert len(res["syncedCharts"]) == 1 and res["syncedCharts"][0]["chartId"] == c2 and res["syncedCharts"][0]["revision"] == 2

    undone = client.post("/charts/undo", json={"chartId": c1, "syncChartIds": [c2]}, headers=headers).json()
    assert undone["revision"] == 3
    assert len(undone["syncedCharts"]) == 1 and undone["syncedCharts"][0]["revision"] == 3
    assert undone["syncedCharts"][0]["document"]["drawings"] == {}

    redone = client.post("/charts/redo", json={"chartId": c1, "syncChartIds": [c2]}, headers=headers).json()
    assert redone["revision"] == 4
    assert len(redone["syncedCharts"]) == 1 and redone["syncedCharts"][0]["revision"] == 4
    assert len(redone["syncedCharts"][0]["document"]["drawings"][f"{BTC['instrumentId']}:last"]) == 1
    asyncio.run(app.close())


def test_z_order_reorder_syncs_across_peers_without_disturbing_local_drawings(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        c1 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d")))["chartId"]
        c2 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]

        # Build interleaved z-order on c2: [d1, b1, d2, b2, d3] while c1 has [d1, d2, d3].
        await app.commit("w1", _commit(c1, 1, {"type": "drawing.add", "value": _hline("d1", 100.0)}, sync_chart_ids=[c2]))
        await app.commit("w1", _commit(c2, 2, {"type": "drawing.add", "value": _hline("b1", 101.0, sync=None)}, sync_chart_ids=[c1]))
        await app.commit("w1", _commit(c1, 2, {"type": "drawing.add", "value": _hline("d2", 102.0)}, sync_chart_ids=[c2]))
        await app.commit("w1", _commit(c2, 4, {"type": "drawing.add", "value": _hline("b2", 103.0, sync=None)}, sync_chart_ids=[c1]))
        await app.commit("w1", _commit(c1, 3, {"type": "drawing.add", "value": _hline("d3", 104.0)}, sync_chart_ids=[c2]))
        assert [d.id for d in _drawings(app, c1)] == ["d1", "d2", "d3"]
        assert [d.id for d in _drawings(app, c2)] == ["d1", "b1", "d2", "b2", "d3"]

        # Reorder d1 up (+1) on c1 -> c2 swaps synced slots only, preserving b1 & b2 at indices 1 and 3.
        await app.commit("w1", _commit(c1, 4, {"type": "drawing.reorder", "id": "d1", "direction": 1}, sync_chart_ids=[c2]))
        assert [d.id for d in _drawings(app, c1)] == ["d2", "d1", "d3"]
        assert [d.id for d in _drawings(app, c2)] == ["d2", "b1", "d1", "b2", "d3"]

        # Reordering a local drawing on c2 does not touch c1.
        c1_rev = app.charts.entry("w1", c1).revision
        c2_rev = app.charts.entry("w1", c2).revision
        await app.commit("w1", _commit(c2, c2_rev, {"type": "drawing.reorder", "id": "b1", "direction": 1}, sync_chart_ids=[c1]))
        assert app.charts.entry("w1", c1).revision == c1_rev
        assert [d.id for d in _drawings(app, c2)] == ["d2", "d1", "b1", "b2", "d3"]

        # Undo reorder on c1 -> c2 restores [d1, d2, b1, b2, d3] (b1/b2 stay untouched).
        await app.undo("w1", ChartStep(chartId=c1, syncChartIds=[c2]))
        assert [d.id for d in _drawings(app, c1)] == ["d1", "d2", "d3"]
        assert [d.id for d in _drawings(app, c2)] == ["d1", "d2", "b1", "b2", "d3"]

        # Deleting d1 (bottom of z-stack) on c1 and undoing restores d1 at the bottom on c2 as well.
        c1_rev = app.charts.entry("w1", c1).revision
        await app.commit("w1", _commit(c1, c1_rev, {"type": "drawing.delete", "id": "d1"}, sync_chart_ids=[c2]))
        assert [d.id for d in _drawings(app, c2)] == ["d2", "b1", "b2", "d3"]
        await app.undo("w1", ChartStep(chartId=c1, syncChartIds=[c2]))
        assert [d.id for d in _drawings(app, c1)] == ["d1", "d2", "d3"]
        assert [d.id for d in _drawings(app, c2)] == ["d1", "b1", "b2", "d2", "d3"]

        await app.close()

    asyncio.run(main())

