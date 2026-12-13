"""Budget the actual tool schemas and representative full-scale wire results before implementing their handlers."""

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from host.ai import tool_schema
from modules.quant.backend import public_results as results
from modules.quant.backend.entry import module
from vocabulary.python.types import TablePage

CONTRACT = Path(__file__).parents[2] / "modules/quant/public/contract.json"


@pytest.mark.parametrize("name", ["create_object", "update_object"])
def test_settings_tool_schemas_fit(name):
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    rendered = tool_schema(contract["actions"][name]["input"], contract["$defs"])
    assert len(json.dumps(rendered, ensure_ascii=False, separators=(",", ":"))) <= 4300   # 4000 before `code` (write code in the same call)


def test_action_examples_match_their_input_models():
    for name, spec in module.actions.items():
        assert spec.examples, name
        for example in spec.examples:
            TypeAdapter(spec.input).validate_python(example)


@pytest.mark.parametrize("kind,bars", [("strategy", 2520), ("signal", 2520), ("allocation", 2520)])
@pytest.mark.parametrize("editable", ["o", None])
def test_large_run_summary_wire_budget(kind, bars, editable):
    span = {"start": "2015-01-02", "end": "2024-12-31", "timeframe": "1d"}
    summary = {
        "title": "Completed",
        "subtitle": "10 years",
        "openTarget": {"module": "quant", "panelType": "workspace", "objectId": "run:r"},
        "keyNumbers": [{"label": "Return", "value": "18.2", "unit": "%", "direction": "up"}],
    }
    value = {
        "objectId": "o",
        "workspaceId": "ws",
        "editableObjectId": editable,
        "runId": "r",
        "objectKind": kind,
        "name": "Experiment",
        "number": 2,
        "runKind": "single",
        "state": "completed",
        "summary": summary,
        "tested": {**span, "bars": bars},
        "untilLatest": False,
        "resolvedUntil": "2024-12-31",
        "metrics": {"return": 0.182},
        "symbols": {"requested": 500, "used": 500, "dropped": [], "droppedTotal": 0},
        "warnings": [],
        "publishedVersions": [],
        "reportBuilt": True,
    }
    codec = TypeAdapter(results.RunSummary)
    assert len(codec.dump_json(codec.validate_python(value)).decode()) <= 18_000


@pytest.mark.parametrize("total", [20, 200])
def test_batch_page_wire_budget(total):
    values = [[index, "completed", 120, 0.32, 0.0029] for index in range(total)]
    page = TablePage.model_validate(
        {
            "columns": [
                {"name": n, "unit": u}
                for n, u in [
                    ("cell", None),
                    ("state", None),
                    ("long", "bars"),
                    ("sharpe", None),
                    ("return", "fraction"),
                ]
            ],
            "rows": values[:25],
            "nextCursor": "25" if total > 25 else None,
            "total": total,
        }
    )
    assert len(page.model_dump_json()) <= 18_000
