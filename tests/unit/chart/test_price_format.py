"""Done criterion 9: price precision from Market's increment, else from the data's decimals."""
from modules.chart.backend.bars import price_format


def test_increment_gives_the_decimals():
    assert price_format("0.00001", ["1.2", "1.23456"]) == {"precision": 5, "minMove": 0.00001}
    assert price_format("0.01", ["356.27"])["precision"] == 2
    assert price_format("0.01", ["356.2700", "355.1234"]) == {"precision": 2, "minMove": 0.01}  # AAPL adjusted


def test_without_increment_the_data_decides():
    assert price_format(None, ["1.2345", "1.23"]) == {"precision": 4, "minMove": 0.0001}
    assert price_format(None, ["100", "101.5"])["precision"] == 1


def test_without_increment_strips_ieee754_float_noise():
    assert price_format(None, ["513.8389999999999"]) == {"precision": 3, "minMove": 0.001}
    assert price_format(None, [513.8389999999999, "513.8389999999999990"]) == {"precision": 3, "minMove": 0.001}
    assert price_format(None, ["1.1023000000000001", 1.1023000000000001]) == {"precision": 4, "minMove": 0.0001}


def test_without_increment_preserves_small_price_crypto():
    assert price_format(None, ["0.0000001234", "0.00000012"]) == {"precision": 10, "minMove": 1e-10}
    assert price_format(None, ["0.0000000000568"]) == {"precision": 13, "minMove": 1e-13}
    assert price_format(None, ["0.0000001234000000000001"]) == {"precision": 10, "minMove": 1e-10}
