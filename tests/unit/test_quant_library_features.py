"""Live factors enter training features at availability, never retroactively at their original label."""
import pandas as pd

from modules.quant.native.library_features import at_closes


def test_delayed_factors_are_carried_to_known_closes_without_backdating():
    bars = pd.DataFrame({'column': ['A'] * 4, 'label': [100, 200, 300, 400], 'closeAt': [200, 300, 400, 500], 'knownAt': [200, 300, 400, 500]})
    rows = pd.DataFrame([
        {'column': 'A', 'name': 'F', 'field': 'score', 'datetime': 100, 'availableAt': 200, 'value': 1.0},
        {'column': 'A', 'name': 'F', 'field': 'score', 'datetime': 200, 'availableAt': 450, 'value': 2.0},
        {'column': 'A', 'name': 'G', 'field': 'score', 'datetime': 100, 'availableAt': 400, 'value': 7.0},
    ])
    frame = at_closes(rows, bars)
    assert frame['F:score'].tolist() == [1, 1, 1, 2]
    assert frame['G:score'].iloc[:2].isna().all()
    assert frame['G:score'].iloc[2:].tolist() == [7, 7]


def test_catchup_uses_newest_label_and_keeps_instruments_separate():
    bars = pd.DataFrame({'column': ['A', 'B'], 'label': [400, 400], 'closeAt': [500, 500], 'knownAt': [500, 500]})
    rows = pd.DataFrame([
        {'column': 'A', 'name': 'F', 'field': 'score', 'datetime': 200, 'availableAt': 450, 'value': 2.0},
        {'column': 'A', 'name': 'F', 'field': 'score', 'datetime': 100, 'availableAt': 450, 'value': 1.0},
        {'column': 'B', 'name': 'F', 'field': 'score', 'datetime': 300, 'availableAt': 450, 'value': 3.0},
    ])
    frame = at_closes(rows, bars)
    assert frame.loc[(400, 'A'), 'F:score'] == 2
    assert frame.loc[(400, 'B'), 'F:score'] == 3


def test_source_publish_delay_uses_the_bar_availability_clock():
    bars = pd.DataFrame({"column": ["A", "A"], "label": [100, 200], "closeAt": [200, 300], "knownAt": [215, 315]})
    rows = pd.DataFrame([
        {"column": "A", "name": "F", "field": "score", "datetime": 100, "availableAt": 205, "value": 1.},
        {"column": "A", "name": "F", "field": "score", "datetime": 200, "availableAt": 316, "value": 2.},
    ])
    frame = at_closes(rows, bars)
    assert frame["F:score"].tolist() == [1., 1.]
    assert at_closes(rows, bars, known_by=320)["F:score"].tolist() == [1., 2.]
    assert bars["closeAt"].tolist() == [200, 300]
