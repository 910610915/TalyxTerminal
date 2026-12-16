"""Market membership intervals are authoritative; missing future rows are never invented."""
from __future__ import annotations

from collections import defaultdict

import pandas as pd

from modules.quant.backend.data_freeze import _membership
from modules.quant.backend.public_settings import timestamp

DAY = 86_400_000


def _intervals_by_name(records):
    by_name: dict[str, list[dict]] = defaultdict(list)
    for names, first, last in records:
        start_str = timestamp(first * DAY)[:10]
        end_str = None if last is None else timestamp(last * DAY)[:10]
        for name in names:
            by_name[name].append({"start": start_str, "end": end_str, "knownAt": "1970-01-01T00:00:00Z"})
    return by_name


def _members_by_day(records, days: int) -> list[set[str]]:
    by_name = _intervals_by_name(records)
    frame = pd.DataFrame({
        "sessionDate": [timestamp(day * DAY)[:10] for day in range(days)],
        "closeAt": [day * DAY + 3_600_000 for day in range(days)],
    })
    masks = {name: _membership(frame, by_name[name]) for name in "ABCDE"}
    return [{name for name in "ABCDE" if masks[name][day]} for day in range(days)]


def test_closed_membership_does_not_extend_past_the_recorded_end():
    assert _members_by_day([("AB", 0, 2), ("ABC", 3, 4)], 9) == (
        [{"A", "B"}] * 3 + [{"A", "B", "C"}] * 2 + [set()] * 4
    )


def test_missing_middle_day_is_not_filled_from_another_interval():
    actual = _members_by_day([("AB", 0, 1), ("C", 3, 4)], 7)
    assert actual[2] == set() and actual[3] == {"C"} and actual[6] == set()


def test_new_open_ended_members_replace_old_members_at_the_exact_boundary():
    actual = _members_by_day([("AB", 0, 4), ("ABD", 5, None)], 9)
    assert actual[4] == {"A", "B"} and actual[5] == {"A", "B", "D"} and actual[8] == {"A", "B", "D"}


def test_membership_respects_known_at_cutoff():
    frame = pd.DataFrame({
        "sessionDate": ["2024-01-02", "2024-01-03", "2024-01-04"],
        "closeAt": [
            int(pd.Timestamp("2024-01-02T21:00:00Z").value // 1_000_000),
            int(pd.Timestamp("2024-01-03T21:00:00Z").value // 1_000_000),
            int(pd.Timestamp("2024-01-04T21:00:00Z").value // 1_000_000),
        ],
    })
    intervals = [{"start": "2024-01-02", "end": "2024-01-04", "knownAt": "2024-01-03T21:00:00Z"}]
    assert _membership(frame, intervals).tolist() == [False, True, True]
