"""The restored drawing tools (line_brush, volume_profile) and Chart setting/template declarations."""
import pytest
from pydantic import ValidationError

from modules.chart.backend.document import PRICE_PANE_TOOLS, TOOLS, Drawing
from modules.chart.backend.entry import module as chart_module


def point(time: int, price: float) -> dict:
    return {"time": time, "price": price}


def test_the_drawing_tool_vocabulary_has_the_line_brush_and_the_volume_profile():
    assert TOOLS["line_brush"] == (2, "exact", "none")
    assert TOOLS["volume_profile"] == (2, "exact", "none")
    # A profile reads the bars' OHLCV, so it belongs to the price pane.
    assert "volume_profile" in PRICE_PANE_TOOLS


def test_a_volume_profile_drawing_is_two_points_in_the_price_pane():
    drawing = Drawing(
        id="vp-1",
        tool="volume_profile",
        points=[point(1_000, 100.0), point(2_000, 110.0)],
        settings={"volumeProfileBins": 24, "volumeProfileValueArea": 70, "volumeProfileOpacity": 0.4},
    )
    assert drawing.paneId == "price"
    assert drawing.settings["volumeProfileBins"] == 24


def test_a_volume_profile_drawing_keeps_its_exact_point_count_and_pane():
    with pytest.raises(ValidationError):
        Drawing(id="vp-2", tool="volume_profile", points=[point(1_000, 100.0)])
    with pytest.raises(ValidationError):
        Drawing(
            id="vp-3",
            tool="volume_profile",
            points=[point(1_000, 100.0), point(2_000, 110.0)],
            paneId="rsi",
        )


def test_a_line_brush_drawing_is_a_straight_two_point_line():
    drawing = Drawing(id="lb-1", tool="line_brush", points=[point(1_000, 100.0), point(2_000, 110.0)])
    assert len(drawing.points) == 2
    with pytest.raises(ValidationError):
        Drawing(
            id="lb-2",
            tool="line_brush",
            points=[point(1_000, 100.0), point(2_000, 110.0), point(3_000, 120.0)],
        )


def test_wheel_zoom_sensitivity_setting_defaults_to_standard_speed():
    setting = chart_module.settings["wheelZoomSensitivity"]
    assert setting.default == 1.0
    assert setting.group == "Chart"
