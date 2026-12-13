"""Unit tests for rewritten notebook_extract.py (3 kinds, zero heldOutFrom, valid libraryInputs)."""
from __future__ import annotations

import pandas as pd
import pytest

from modules.quant.backend import notebook_extract as extract
from modules.quant.backend.library_store import LibraryStore


def cell(identifier, source, count=None, kind="code"):
    return {"id": identifier, "type": kind, "source": source, "executionCount": count}


ORDER = [
    cell("a", 'rev = q.library.read("Reversal 1M", version=2)', 1),
    cell("b", "sig = rev.copy()", 2),
    cell("c", 'earn = q.library.read("Earnings windows")\nex = rev.mask(earn.isna())', 4),
    cell("d", 'x = q.data(symbols=["US:AAPL", "US:MSFT"], timeframe="1d", start="2024-01-02", end="2024-06-28")', 5),
    cell("n", "# notes", None, "markdown"),
]


def test_code_as_written_with_cell_headers():
    chosen = [ORDER[1], ORDER[2]]
    assert (
        extract.code_as_written(chosen, ORDER)
        == '# cell [2]\nsig = rev.copy()\n\n# cell [4]\nearn = q.library.read("Earnings windows")\nex = rev.mask(earn.isna())\n'
    )


def test_extract_kinds_strictly_three_formal_research_objects():
    assert extract.KINDS == ("signal", "allocation", "strategy")
    for kind in extract.KINDS:
        out = extract.preview(["a", "b"], ORDER, kind)
        assert out["code"].startswith("# cell [1]")
        assert "heldOutFrom" not in str(out)
        assert "heldOutStudied" not in out
    for obsolete in ("factor", "model"):
        with pytest.raises(ValueError):
            extract.preview(["a"], ORDER, obsolete)


def test_data_settings_resolves_library_inputs_to_version_id_dict(tmp_path):
    store = LibraryStore(tmp_path / "lib")
    try:
        df = pd.DataFrame({
            "date": ["2024-06-14"],
            "instrument": ["US:AAPL"],
            "symbol": ["AAPL"],
            "field": ["value"],
            "value": [1.5],
            "availableAt": ["2024-06-14T20:00:00Z"],
        })
        store.publish_version(kind="signal", name="Reversal 1M", values=df, source_kind="import")
        _, v2 = store.publish_version(kind="signal", name="Reversal 1M", values=df, source_kind="import")

        found = extract.data_settings([ORDER[0], ORDER[2], ORDER[3]], library_store=store)
        assert found["libraryInputs"] == {"rev": v2["versionId"]}
        assert isinstance(found["libraryInputs"], dict)
        assert all(isinstance(k, str) and isinstance(v, str) for k, v in found["libraryInputs"].items())
        assert len(found["unresolvedLibraryInputs"]) == 1
        assert "Earnings windows" in found["unresolvedLibraryInputs"][0]
        assert found["data"] == {
            "symbols": ["US:AAPL", "US:MSFT"],
            "timeframe": "1d",
            "start": "2024-01-02",
            "end": "2024-06-28",
        }
        assert found["found"] is True
    finally:
        store.close()


def test_data_settings_none_found():
    found = extract.data_settings([cell("z", "y = x * 2")])
    assert not found["found"] and found["runs"] == [] and found["libraryInputs"] == {} and found["data"] == {}


def test_first_source_wins_and_conflicts_are_listed():
    found = extract.data_settings([
        cell("z", 'a = q.data(symbols=["US:AAPL"], start="2024-01-01")\nb = q.data(symbols=["US:MSFT"], start="2024-02-01")')
    ])
    assert found["data"]["symbols"] == ["US:AAPL"]
    assert found["data"]["start"] == "2024-01-01"
    assert len(found["conflicts"]) == 2


def test_run_and_backtest_calls_are_read_without_running():
    found = extract.data_settings([
        cell("z", 'r = q.run("run-123")\nn = q.run(dynamic_id)\nbt = q.backtest("str_abc")')
    ])
    assert found["runs"] == [{"runId": "run-123"}, {"strategy": "str_abc"}]


def test_extract_names_missing_definitions_and_unresolved_library_reads():
    assert extract.not_taken([ORDER[2]], ORDER)[0] == "Cell [1] defines rev that these cells use"
    both = [cell("a", "rev = 1", 2), cell("b", "ex = 2", 4), cell("c", "use(rev, ex)", 6)]
    assert extract.not_taken([both[2]], both) == ["Cells [2] and [4] define rev and ex that these cells use"]
    assert extract.not_taken([ORDER[0], ORDER[1]], ORDER) == []

    prev = extract.preview(["c"], ORDER, "strategy")
    assert any("Cell [1] defines rev" in line for line in prev["notTaken"])
    assert any("Earnings windows" in line for line in prev["notTaken"])


def test_extract_index_list_and_mode_code():
    observed = extract.preview(
        ["read"],
        [cell("read", 'r = q.run(run_id="run-456")\na = q.data(index={"symbol": "^GSPC", "at": "2026-01-01"}, start="2025-01-01", end="2026-01-01")')],
        "signal",
    )
    assert observed["runs"] == [{"runId": "run-456"}]
    assert observed["data"]["index"] == {"symbol": "^GSPC", "at": "2026-01-01"}
    assert observed["createPayload"]["mode"] == "code"
    assert observed["createPayload"]["libraryInputs"] == {}

    alloc = extract.preview(["read"], [cell("read", 'q.data(list="My stocks", start="2025-01-01")')], "allocation")
    assert alloc["data"]["list"] == "My stocks"
    assert alloc["createPayload"]["mode"] == "code"
