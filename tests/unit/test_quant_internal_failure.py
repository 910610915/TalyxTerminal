"""Quant's own fault on a run: the result card gets its details to copy, the author's code failures do not."""
from modules.quant.backend.work_records import WorkRecords


def test_an_internal_failure_carries_its_details_to_the_result_card(tmp_path):
    records = WorkRecords(tmp_path)
    try:
        details = {"exceptionType": "KeyError", "reason": "'close'"}
        records.put("qrun", {"id": "r1", "state": "failed", "message": "The run stopped unexpectedly",
                             "failure": {"stage": "compute", "title": "stopped", "message": "The run stopped unexpectedly"},
                             "error": {"stage": "compute", "code": "internal_error", "message": "x", "details": details}})
        records.put("qrun", {"id": "r2", "state": "failed", "message": "ValueError: bad",
                             "failure": {"stage": "code", "title": "stopped at line 3", "message": "ValueError: bad"},
                             "error": {"stage": "code", "code": "strategy_error", "message": "ValueError: bad"}})
        assert records.find("qrun", "r1")["failure"]["internalDetails"] == details
        assert "internalDetails" not in records.find("qrun", "r2")["failure"]
    finally:
        records.close()
