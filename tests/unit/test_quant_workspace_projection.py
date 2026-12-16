"""Real run history, materialized table paging and cross-module Chart file contracts."""
from __future__ import annotations

import asyncio

import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.chart.backend import research as chart
from modules.quant.backend import ai_views
from modules.quant.backend.public_results import RunChartSection
from modules.quant.backend.runtime import Quant
from tests.unit.test_quant_edit_protection import research, snapshot
from vocabulary.python.types import FileRef


def test_history_40_rows_direct_selection_291_full_layer_and_last_row(tmp_path):
    with research(tmp_path) as app:
        ctx = app.ctx
        ctx.hand_over = Quant.hand_over.__get__(ctx)
        def read(name, **args):
            return asyncio.run(ctx.handlers[name](args, None))

        signal = app.store.create({"kind": "signal", "formula": "$close"}, workspace_id="A")
        runs = []
        for number in range(40):
            run = app.run_store.create_record(object_record=signal, run_kind="single", settings=signal["settings"])
            rows = [{"instrumentId": key, "displaySymbol": "BTC", "assetClass": "crypto", "column": key}
                    for key in ("first", "second")]
            runs.append(app.run_store.update(run["id"], state="completed", symbols={"instruments": rows},
                                             metrics={"rankIc": number / 100}))
        result = read("list_runs", objectId=signal["id"], limit=38)
        assert result["total"] == 40 and result["nextCursor"] and ai_views.size(result) <= ai_views.BUDGET
        rid = runs[0]["id"]
        assert read("read_run", runId=rid, part="summary")["number"] == 1
        assert rid not in [item["runId"] for item in result["items"]]
        folder = app.run_store.run_dir(rid) / "tables"
        folder.mkdir()
        times = pd.date_range("2024-06-14T00:00:00Z", periods=291, freq="min")
        frame = pd.DataFrame({"barOpenAt": times, "availableAt": times + pd.Timedelta(minutes=1),
                              "instrument": "second", "symbol": "BTC", "value": range(291)})
        pd.concat([frame, frame.assign(instrument="first", value=-1)]).to_parquet(folder / "values.parquet", index=False)
        for missing in ("absent", "BTC"):
            with pytest.raises(ContractError):
                read("read_run", runId=rid, part="chartLayer", instrumentId=missing)
        layer = read("read_run", runId=rid, part="chartLayer", instrumentId="second", includeInstruments=True)
        assert ai_views.size(layer) <= ai_views.BUDGET
        RunChartSection.model_validate(layer)
        ref = FileRef.model_validate(layer["data"]["layer"])
        resolved = chart.load_reference(ref, app.records.root.parent)
        chart.check_layer(resolved)
        assert resolved.instrumentId == "second"
        points = resolved.series[0].points
        assert [p.value for p in points] == list(range(291))
        assert points[0].time == resolved.window.start and points[-1].time == resolved.window.to
        pd.DataFrame({"time": range(20_001), "n": range(20_001)}).to_parquet(folder / "daily.parquet")
        page = read("read_run_table", runId=rid, table="daily", cursor="20000", limit=500)
        assert page["total"] == 20_001 and page["rows"] == [[20_000, 20_000]] and page["nextCursor"] is None
        page = read("read_run_table", runId=rid, table="daily", start="1970-01-01T00:00:20Z")
        assert page["total"] == 1
        with pytest.raises(ContractError):
            read("read_run_table", runId=rid, table="daily", cell=0)


def test_declared_pick_is_a_current_reference_and_switches_explicitly(tmp_path):
    with research(tmp_path) as app:
        first, second = snapshot(app), snapshot(app)
        obj = app.store.create({"kind": "strategy", "code": "import talyx_quant as q\np = q.pick('alpha')\n",
                                "params": {"alpha": {"versionId": first}}}, workspace_id="A")
        with pytest.raises(ContractError):
            app.library.delete_version(first)
        app.store.switch_library_refs(from_version_id=first, to_version_id=second, workspace_id="A")
        assert app.store.get(obj["id"])["settings"]["params"]["alpha"] == {"versionId": second}
        assert app.library.delete_version(first)["deleted"]
