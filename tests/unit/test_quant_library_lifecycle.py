"""Immutable snapshot versions, transactional release and full PIT import pages."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import ai_views, data_formats
from modules.quant.backend.library import Library
from modules.quant.backend.work_records import WorkRecords
from tests.unit.test_quant_b1_c1_snapshot_library import _FakeCtx
from tests.unit.test_quant_edit_protection import research, snapshot


class _VerifiedFakeCtx(_FakeCtx):
    """Fake context returning protocol-valid verified ``market.calendar.sessions`` pages."""

    TIMEZONES = {"XSHG": "Asia/Shanghai", "XNYS": "America/New_York", "24_7": "UTC"}

    async def call(self, name: str, payload: dict, *, workspace: str | None = None) -> dict:
        if name == "market.calendar.sessions":
            self.market_calls.append((name, payload))
            cal = payload["calendarId"]
            rows = [
                row for row in self.sessions_by_calendar.get(cal, [])
                if payload["startDate"] <= row["date"] <= payload["endDate"]
            ]
            return {
                "calendarId": cal,
                "timezone": self.TIMEZONES.get(cal, "UTC"),
                "dayStart": "00:00",
                "evidence": "verified",
                "sessions": rows,
                "nextCursor": None,
            }
        return await super().call(name, payload, workspace=workspace)


def test_migrate_deleted_latest_then_page_and_read_pinned_version(tmp_path):
    with research(tmp_path) as app:
        vid = snapshot(app)
        top = snapshot(app)
        app.library.delete_version(top)
        path = app.library.store.db_path
        root = app.records.root
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE items DROP COLUMN last_version")
    async def storage():
        return {"dataDir": str(root)}
    platform = SimpleNamespace(platform=SimpleNamespace(storage=storage))
    for _ in range(2):
        asyncio.run(data_formats.snapshot_sequences(platform))
    with research(tmp_path) as app:
        for _ in range(44):
            snapshot(app)
        pages = []
        args = {"versionId": vid, "limit": 200}
        while True:
            result = asyncio.run(app.ctx.handlers["read_library"](args, None))
            assert ai_views.size(result) <= ai_views.BUDGET
            assert result["selectedVersion"]["version"] == 1
            pages.extend(result["versions"])
            if not result["nextCursor"]:
                break
            args["cursor"] = result["nextCursor"]
        assert len(pages) == 45 and pages[0]["version"] == 46
        assert app.library.store.read_values_frame(vid)["value"].tolist() == [1.0]
        with pytest.raises(ContractError):
            asyncio.run(app.library.read_values({"name": "Signal", "version": 2}))
        with pytest.raises(ContractError):
            asyncio.run(app.library.read_library({"itemId": "other", "versionId": vid}))


def test_delete_review_rechecks_report_files_and_current_owners(tmp_path):
    with research(tmp_path) as app:
        vid = snapshot(app)
        obj = app.store.create({"kind": "strategy"}, workspace_id="A")
        run = app.run_store.create_record(object_record=obj, run_kind="single", settings=obj["settings"])
        directory = app.run_store.run_dir(run["id"])
        app.run_store.update(run["id"], state="completed", executionId=run["id"], metrics={"return": 0.9525})
        def bind(owner_id, kind):
            app.library.store.sync_owner_refs(owner_id=owner_id, owner_kind=kind, workspace_id="A",
                                              owner_name="reference", bindings=[(vid, "libraryInput:x")])
        def review():
            return asyncio.run(app.ctx.handlers["read_library"]({"versionId": vid, "part": "delete_impact"}, None))["impact"]
        def delete(token=None):
            return asyncio.run(app.ctx.handlers["manage_library"](
                {"op": "delete_version", "versionId": vid, "confirmationToken": token}, None))
        bind(run["id"], "run")
        assert review()["blocked"]
        report = directory / "report.json"
        report.write_bytes(b"{")
        assert review()["blocked"]
        report.write_text('{"return":0.9525}')
        token = review()["confirmationToken"]
        with pytest.raises(ContractError):
            delete()
        with pytest.raises(ContractError):
            app.library.delete_version(vid, workspace="B", token=token)
        for kind in ("strategy", "run_pending", "snapshot"):
            token = review()["confirmationToken"]
            bind("holder", kind)
            assert review()["blocked"]
            with pytest.raises(ContractError):
                delete(token)
            app.library.store.delete_owner_refs("holder")
            with pytest.raises(ContractError):
                delete(token)
        assert delete(review()["confirmationToken"])["deleted"]
        saved = app.run_store.get(run["id"])
        assert saved["releasedVersions"] == [vid] and saved["metrics"]["return"] == 0.9525
        assert report.is_file()


def test_returns_only_and_switch_currency_calendar_and_costs(tmp_path):
    with research(tmp_path) as app:
        with pytest.raises(ContractError):
            app.store.create({"kind": "allocation", "fromVersion": snapshot(app)}, workspace_id="A")
        def publish(currency, calendar):
            frame = pd.DataFrame({"date": ["2024-06-14"], "availableAt": ["2024-06-14T20:00:00Z"], "value": [0.01]})
            return app.library.publish_from_frame(kind="strategy_returns", name="actual", values=frame, source_kind="run",
                                                  workspace_id="A", currency=currency, calendar_id=calendar,
                                                  net_of_cost=currency == "CNY")["versionId"]
        first, second = publish("USD", "XNYS"), publish("CNY", "XSHG")
        obj = app.store.create({"kind": "allocation", "fromVersion": first}, workspace_id="A")
        other = app.store.create({"kind": "allocation", "fromVersion": first}, workspace_id="B")
        app.store.switch_library_refs(from_version_id=first, to_version_id=second, workspace_id="A")
        def row(key):
            return app.store.get(key["id"])["settings"]["params"]["pool"][0]
        assert (row(obj)["currency"], row(obj)["calendarId"], row(obj)["netOfCost"]) == ("CNY", "XSHG", True)
        assert row(other)["versionId"] == first and row(other)["currency"] == "USD"


def test_legacy_strategy_return_version_remains_an_allocation_input(tmp_path):
    from modules.quant.backend.allocation_runs import _load_strategy_snapshots

    with research(tmp_path) as app:
        frame = pd.DataFrame({"date": ["2024-06-14"], "availableAt": ["2024-06-14T20:00:00Z"], "value": [0.9525]})
        vid = app.library.publish_from_frame(kind="strategy_returns", name="prior", values=frame,
            source_kind="strategy_run", workspace_id="A", currency="USD", calendar_id="XNYS", net_of_cost=True)["versionId"]
        path, root = app.library.store.db_path, app.records.root
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE items DROP COLUMN last_version")
        db.execute("UPDATE versions SET meta='{}'")
    platform = SimpleNamespace(platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(root)})))
    for _ in range(2):
        asyncio.run(data_formats.snapshot_sequences(platform))
    with research(tmp_path) as app:
        values, calendars, _, _ = _load_strategy_snapshots(app, [{"versionId": vid}])
        assert calendars[vid] == "XNYS" and values[vid].tolist() == [0.9525]


def test_import_day_codes_intraday_and_51_row_corrections(tmp_path):
    data, ws = tmp_path / "data", tmp_path / "ws"
    ws.mkdir()
    ctx = _VerifiedFakeCtx(data, {"A": ws})
    ctx.sessions_by_calendar["XSHG"] = [
        {"date": day, "open": day + "T01:30:00Z", "close": day + "T07:00:00Z"}
        for day in ("2024-06-14", "2024-06-17")
    ]
    ids = ["vi2_" + digit * 32 for digit in ("1", "2")]
    ctx.instruments_by_date[("", "000001")] = [
        {"instrumentId": vid, "calendarId": "XSHG", "displaySymbol": "000001"} for vid in ids]
    path = ws / "test.csv"
    args = {"kind": "signal", "filePath": path.name, "timingRule": "closeAt", "timezone": "Asia/Shanghai",
            "columns": {"date": "d", "value": "v", "symbol": "s", "field": "f"}}
    def put(rows):
        path.write_text("d,s,v,f\n" + "\n".join(rows))
    with closing(WorkRecords(data)) as records, closing(Library(ctx, records, data)) as lib:
        def preview(**kwargs):
            return asyncio.run(lib.preview_import({**args, **kwargs}, workspace_id="A"))
        def publish(pid, resolutions, name):
            return asyncio.run(lib.publish_from_import({"previewId": pid, "name": name, "resolutions": resolutions},
                                                       workspace_id="A"))["versionId"]
        put(["20240614,000001,0.95,score", "20240617,000001,1,score"] +
            [f"20240617,000001,2,f{i}" for i in range(49)])
        page = preview()
        pid = page["previewId"]
        entries = page["ambiguous"].copy()
        assert page["counts"]["ambiguous"] == 51 and page["nextCursor"]
        while page["nextCursor"]:
            page = preview(previewId=pid, cursor=page["nextCursor"])
            assert ai_views.size(page) <= ai_views.BUDGET
            entries.extend(page["ambiguous"])
        assert len(entries) == 51 and entries[-1]["rowKey"] == "row:50"
        with pytest.raises(ContractError):
            publish(pid, {"000001": ids[0]}, "wrong scope")
        vid = publish(pid, {r["rowKey"]: ids[int(r["date"] == "2024-06-17")] for r in entries}, "score")
        frame = lib.store.read_values_frame(vid)
        assert frame["instrument"].tolist() == [ids[0], *([ids[1]] * 50)]
        assert frame["input"].unique().tolist() == ["000001"]
        put(["2024-06-14 09:30,000001,1,a", "2024-06-14 15:30,000001,2,a"])
        vid = publish(preview()["previewId"], {"000001": ids[0]}, "intraday")
        result = asyncio.run(lib.read_values({"versionId": vid, "date": "2024-06-14T07:30:00Z"}))
        assert result["total"] == 1
        assert result["rows"][0][[c["name"] for c in result["columns"]].index("value")] == 2
        put(["20240614,000001,inf,score"])
        with pytest.raises(ContractError):
            preview()
        for row in ("20240614,,1,score", "20240614,,-1.01,return"):
            put([row])
            with pytest.raises(ContractError):
                preview(kind="strategy_returns", calendarId="XSHG", currency="CNY", netOfCost=True,
                        columns={"date": "d", "value": "v", "field": "f"})


def test_managed_workspace_csv_preview_publish_and_private_boundaries(tmp_path, monkeypatch):
    from modules.quant.backend.snapshot_import import resolve_import_path

    data = tmp_path / "trial"
    monkeypatch.setenv("TALYX_DATA_DIR", str(data))
    workspace = data / "workspaces" / "Research-aa0123456789"
    sibling = workspace.with_name("Other-123456789abc")
    private = data / "platform"
    module = data / "modules" / "quant"
    for folder in (workspace, sibling, private, module):
        folder.mkdir(parents=True)
        (folder / "returns.csv").write_text("d,v\n20240614,0.01", encoding="utf-8")
    folders = {"A": workspace, "B": sibling}
    ctx = _VerifiedFakeCtx(module, folders)
    ctx.sessions_by_calendar["XSHG"] = [
        {"date": "2024-06-14", "open": "2024-06-14T01:30:00Z", "close": "2024-06-14T07:00:00Z"}
    ]
    args = {"kind": "strategy_returns", "currency": "CNY", "calendarId": "XSHG", "netOfCost": True,
            "filePath": "returns.csv", "columns": {"date": "d", "value": "v"}, "timingRule": "closeAt"}
    with closing(WorkRecords(module)) as records, closing(Library(ctx, records, module)) as lib:
        preview = asyncio.run(lib.preview_import(args, workspace_id="A"))
        publish = {"previewId": preview["previewId"], "name": "Returns"}
        with pytest.raises(ContractError) as wrong:
            asyncio.run(lib.publish_from_import(publish, workspace_id="B"))
        assert wrong.value.code == "conflict"
        assert asyncio.run(lib.publish_from_import(publish, workspace_id="A"))["rowCount"] == 1
        path = workspace / "returns.csv"
        preview = asyncio.run(lib.preview_import({**args, "filePath": str(path)}, workspace_id="A"))
        folders["A"] = sibling
        with pytest.raises(ContractError) as rebound:
            asyncio.run(lib.publish_from_import({**publish, "previewId": preview["previewId"]}, workspace_id="A"))
        assert rebound.value.code == "permission_denied"

    for folder in (sibling, private, module):
        for grant, desktop in ((workspace, False), (data, False), (None, True)):
            with pytest.raises(ContractError) as denied:
                resolve_import_path(str(folder / "returns.csv"), workspace_root=grant, data_dir=module,
                                    allow_outside_workspace=desktop)
            assert denied.value.code == "permission_denied"


def test_workspace_root_cannot_be_redirected_to_another_grant(tmp_path, monkeypatch):
    from modules.quant.backend.snapshot_import import resolve_import_path

    monkeypatch.setenv("TALYX_DATA_DIR", str(tmp_path))
    assigned = tmp_path / "workspaces" / "A"
    other = assigned.with_name("B")
    other.mkdir(parents=True)
    (other / "data.csv").write_text("d,v\n20240614,0.01", encoding="utf-8")
    # Model the result of resolving a replaced junction on machines without symlink privileges.
    original = Path.resolve

    def redirected(path, strict=False):
        if path.is_relative_to(assigned):
            path = other / path.relative_to(assigned)
        return original(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", redirected)
    with pytest.raises(ContractError) as denied:
        resolve_import_path("data.csv", workspace_root=assigned, data_dir=tmp_path / "quant")
    assert denied.value.code == "permission_denied"


def test_desktop_picker_stream_is_scoped_and_discard_removes_file(tmp_path):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from modules.quant.backend.library_routes import mount_library

    ctx = _VerifiedFakeCtx(tmp_path, {})
    ctx.workspace = lambda: "A"
    ctx.sessions_by_calendar["XSHG"] = [
        {"date": "2024-06-14", "open": "2024-06-14T01:30:00Z", "close": "2024-06-14T07:00:00Z"}
    ]
    with closing(WorkRecords(tmp_path)) as records, closing(Library(ctx, records, tmp_path)) as lib:
        router, app = APIRouter(), FastAPI()
        mount_library(router, SimpleNamespace(ctx=ctx, library=lib))
        app.include_router(router)
        with TestClient(app) as client:
            raw = b"d,v\n20240614,0.9525"
            path = client.post("/library/import/desktop-file?filename=returns.csv", content=raw).json()["filePath"]
            assert lib.importer.desktop_path("A", path) and not lib.importer.desktop_path("B", path)
            body = {"kind": "strategy_returns", "currency": "CNY", "calendarId": "XSHG", "netOfCost": True,
                    "filePath": path, "columns": {"date": "d", "value": "v"}, "timingRule": "closeAt"}
            ctx.workspace = lambda: "B"
            with pytest.raises(ContractError) as denied:
                client.post("/library/import/desktop-preview", json=body)
            assert denied.value.code == "permission_denied"
            ctx.workspace = lambda: "A"
            pid = client.post("/library/import/desktop-preview", json=body).json()["previewId"]
            assert client.post("/library/import/discard", json={"filePath": path, "previewId": pid}).is_success
            assert not Path(path).exists() and lib.importer.previews.get(pid) is None
            body["filePath"] = client.post("/library/import/desktop-file?filename=b.csv", content=raw).json()["filePath"]
            pid = client.post("/library/import/desktop-preview", json=body).json()["previewId"]
            result = client.post("/library/import/desktop-publish", json={"previewId": pid, "name": "Returns"}).json()
            assert result["rowCount"] == 1 and not result["canRerun"]
            assert not Path(body["filePath"]).exists()


def test_manual_update_pins_old_or_latest_parent_and_never_the_draft(tmp_path):
    from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

    async def scenario():
        with research(tmp_path) as app:
            bars, info = _make_bars_and_info(n_days=120)
            freeze = app.freeze_store.write_freeze(fingerprint_payload={"matrix": True}, timeframe="1d",
                start_date=info["coverage"]["start"], end_date=info["coverage"]["end"], bars=bars, info=info)
            code = """import talyx_quant as q
period = q.choice("period", 20, [20, 60, 90])
def compute(data):
    return data.close.pct_change(period)
"""
            obj = app.store.create({"kind": "signal", "mode": "code", "data": {"freezeId": freeze["freezeId"]},
                                    "code": code, "params": {"period": 20},
                                    "run": {"filters": {"newListingDays": 0, "illiquidPercentile": 0.0}}},
                                   workspace_id="A")
            handlers = app.ctx.handlers
            async def publish():
                result = await handlers["start_run"]({"objectId": obj["id"]}, None)
                return await handlers["publish_snapshot"](
                    {"source": "from_run", "runId": result["runId"], "name": "periods"}, None)
            first = await publish()
            app.store.update(obj["id"], {"params": {"period": 60}})
            second = await publish()
            app.store.update(obj["id"], {"params": {"period": 90}})
            base = {"source": "rerun", "itemId": first["itemId"]}
            with pytest.raises(ContractError):
                await handlers["publish_snapshot"]({**base, "baseVersionId": snapshot(app, "other")}, None)
            latest = await handlers["publish_snapshot"](base, None)
            assert latest["baseVersionId"] == second["versionId"]
            assert app.run_store.get(latest["runId"])["settings"]["params"]["period"] == 60
            old = await handlers["publish_snapshot"]({**base, "baseVersionId": first["versionId"]}, None)
            assert old["baseVersionId"] == first["versionId"] and old["sourceRunId"] == first["runId"]
            repeated = await handlers["publish_snapshot"](base, None)
            assert repeated["baseVersionId"] == old["versionId"]
            for receipt in (old, repeated):
                assert app.run_store.get(receipt["runId"])["settings"]["params"]["period"] == 20
                pd.testing.assert_frame_equal(app.library.store.read_values_frame(receipt["versionId"]),
                                              app.library.store.read_values_frame(first["versionId"]))
            assert app.store.get(obj["id"])["settings"]["params"]["period"] == 90
    asyncio.run(scenario())


def test_import_bare_and_qualified_symbol_collision_with_market_hint(tmp_path):
    data, ws = tmp_path / "data", tmp_path / "ws"
    ws.mkdir()
    ctx = _VerifiedFakeCtx(data, {"A": ws})
    ctx.sessions_by_calendar["XSHG"] = [
        {"date": "2024-06-14", "open": "2024-06-14T01:30:00Z", "close": "2024-06-14T07:00:00Z"},
    ]
    iid_1 = "vi2_" + "1" * 32
    iid_2 = "vi2_" + "2" * 32
    ctx.instruments_by_date[("2024-06-14", "CN:000001")] = [
        {"instrumentId": iid_1, "calendarId": "XSHG", "displaySymbol": "000001.SZ", "market": "CN"},
    ]
    ctx.instruments_by_date[("2024-06-14", "CN:000002")] = [
        {"instrumentId": iid_1, "calendarId": "XSHG", "displaySymbol": "000002.SZ", "market": "CN"},
        {"instrumentId": iid_2, "calendarId": "XSHG", "displaySymbol": "000002.BJ", "market": "CN"},
    ]
    csv_path = ws / "collision.csv"
    csv_path.write_text(
        "d,s,v,f\n"
        "20240614,000001,1.0,f1\n"
        "20240614,CN:000001,2.0,f2\n"
        "20240614,000002,3.0,f1\n"
        "20240614,CN:000002,4.0,f2\n"
        "20240614,999999,5.0,f1\n"
        "20240614,CN:999999,6.0,f2\n",
        encoding="utf-8",
    )
    args = {
        "kind": "signal", "filePath": csv_path.name, "marketHint": "CN", "timingRule": "closeAt",
        "columns": {"date": "d", "symbol": "s", "value": "v", "field": "f"},
    }
    with closing(WorkRecords(data)) as records, closing(Library(ctx, records, data)) as lib:
        prev = asyncio.run(lib.preview_import(args, workspace_id="A"))
        assert prev["counts"]["matched"] == 2
        assert prev["counts"]["ambiguous"] == 2
        assert prev["counts"]["unmatched"] == 2
        assert {row["input"] for row in prev["matched"]} == {"000001", "CN:000001"}
        assert {row["input"] for row in prev["ambiguous"]} == {"000002", "CN:000002"}
        assert {row["input"] for row in prev["unmatched"]} == {"999999", "CN:999999"}
        resolutions = {row["rowKey"]: iid_2 for row in prev["ambiguous"]}
        pub = asyncio.run(lib.publish_from_import(
            {"previewId": prev["previewId"], "name": "collision_ok", "resolutions": resolutions, "skipUnmatched": True},
            workspace_id="A",
        ))
        frame = lib.store.read_values_frame(pub["versionId"])
        assert len(frame) == 4
        assert set(frame["input"]) == {"000001", "CN:000001", "000002", "CN:000002"}


def test_import_strategy_returns_rejects_single_row_intraday_and_unverified_calendar(tmp_path):
    data, ws = tmp_path / "data", tmp_path / "ws"
    ws.mkdir()
    ctx = _VerifiedFakeCtx(data, {"A": ws})
    ctx.sessions_by_calendar["XSHG"] = [
        {"date": "2024-06-14", "open": "2024-06-14T01:30:00Z", "close": "2024-06-14T07:00:00Z"},
    ]
    csv_path = ws / "intraday_ret.csv"
    base_args = {
        "kind": "strategy_returns", "filePath": csv_path.name, "timingRule": "closeAt",
        "currency": "CNY", "calendarId": "XSHG", "netOfCost": True,
        "columns": {"date": "d", "value": "v"},
    }
    with closing(WorkRecords(data)) as records, closing(Library(ctx, records, data)) as lib:
        for stamp, tz in (("2024-06-14 09:30:00", "Asia/Shanghai"), ("2024-06-14T15:30:00Z", None)):
            csv_path.write_text(f"d,v\n{stamp},0.01\n", encoding="utf-8")
            with pytest.raises(ContractError) as err:
                asyncio.run(lib.preview_import({**base_args, "timezone": tz}, workspace_id="A"))
            assert err.value.code == "invalid_input"

        # Unverified calendar evidence is rejected via research_calendar.trading_sessions.
        csv_path.write_text("d,v\n2024-06-14,0.01\n", encoding="utf-8")

        async def unverified(name, payload, *, workspace=None):
            if name == "market.calendar.sessions":
                return {
                    "calendarId": "XSHG", "timezone": "Asia/Shanghai", "evidence": "unverified",
                    "sessions": [], "nextCursor": None,
                }
            raise AssertionError(name)

        ctx.call = unverified
        with pytest.raises(ContractError) as cal_err:
            asyncio.run(lib.preview_import(base_args, workspace_id="A"))
        assert cal_err.value.code == "unavailable"


def test_delete_version_route_forwards_confirmation_token_and_snapshot_ref_uses_item_name(tmp_path):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from modules.quant.backend.library_routes import mount_library
    from modules.quant.backend.project_paths import source_identity

    with research(tmp_path) as app:
        upstream = snapshot(app, "UpstreamSignal")
        src_dir = tmp_path / "run_pack" / "source"
        common_dir = tmp_path / "run_pack" / "common"
        src_dir.mkdir(parents=True)
        common_dir.mkdir(parents=True)
        (src_dir / "signal.py").write_text("def compute(data): return data.close\n", encoding="utf-8")
        frame = pd.DataFrame({"date": ["2024-06-14"], "availableAt": ["2024-06-14T20:00:00Z"], "value": [1.0]})
        execution = {
            "sourceIdentity": source_identity(src_dir),
            "commonCodeSnapshot": {"files": []},
            "bindings": [(upstream, "signal")],
        }
        item, _v1 = app.library.store.publish_version(
            kind="signal", name="HumanReadableItem", values=frame, source_kind="run", workspace_id="A",
        )
        _, v2 = app.library.store.publish_version(
            kind="signal", item_id=item["itemId"], values=frame, source_kind="run", workspace_id="A",
            source_dir=src_dir, meta={"execution": execution},
        )
        refs = app.library.store.owner_refs(v2["versionId"])
        assert len(refs) == 1 and refs[0]["ownerName"] == "HumanReadableItem"

        seen = []

        async def manage_library(payload, call):
            seen.append(payload)
            return {"deleted": True, "versionId": payload["versionId"]}

        app.ctx.handlers["manage_library"] = manage_library
        router, api = APIRouter(), FastAPI()
        mount_library(router, app)
        api.include_router(router)
        with TestClient(api) as client:
            r1 = client.delete(f"/library/versions/{v2['versionId']}?confirmationToken=tok-query")
            assert r1.status_code == 200
            r2 = client.request("DELETE", f"/library/versions/{v2['versionId']}", json={"confirmationToken": "tok-body"})
            assert r2.status_code == 200
            r3 = client.delete(f"/library/versions/{v2['versionId']}")
            assert r3.status_code == 200
        assert seen == [
            {"op": "delete_version", "versionId": v2["versionId"], "confirmationToken": "tok-query"},
            {"op": "delete_version", "versionId": v2["versionId"], "confirmationToken": "tok-body"},
            {"op": "delete_version", "versionId": v2["versionId"]},
        ]
