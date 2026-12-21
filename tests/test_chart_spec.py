"""Bounded data and exact-frame adapter regressions (no browser required)."""

import pytest
from pydantic import ValidationError

from video_studio.graphics.chart_spec import BarChartData, BarChartTemplate, compile_bar_chart


def _template(**changes):
    return BarChartTemplate.model_validate(
        {
            "width": 640,
            "height": 360,
            "fps": 12,
            "frame_count": 12,
            "animation_frames": 11,
            **changes,
        }
    )


def _data():
    return BarChartData.model_validate({"points": [{"label": "A", "value": 10}, {"label": "B", "value": 0}]})


def test_chart_frames_and_variables():
    template = _template(bar_color="#ff0000", background_color="#ffffff")
    data = _data()
    scene = compile_bar_chart(template, data)
    assert scene.template == "bar_chart_d3" and scene.html is None
    assert scene.frame_count == 12 and scene.params["duration_s"] == 11 / 12
    assert scene.params["values"] == [10, 0] and scene.params["labels"] == ["A", "B"]
    assert scene.params["bar_color"] == "#ff0000" and scene.params["background_color"] == "#ffffff"
    assert scene.params["seek_offset_s"] == 0
    for frame in (0, 5, 11):
        still = compile_bar_chart(template, data, still_frame=frame)
        assert still.frame_count == 1 and still.params["seek_offset_s"] == frame / 12
        assert still.params["duration_s"] == scene.params["duration_s"]
    assert compile_bar_chart(template, data) == scene


@pytest.mark.parametrize(
    "change",
    [
        {"width": 319},
        {"height": 241},
        {"fps": True},
        {"fps": "12"},
        {"frame_count": 1},
        {"frame_count": 1441},
        {"animation_frames": 12},
        {"animation_frames": 0},
        {"width": 3840, "height": 2160, "frame_count": 1440},
        {"bar_color": "url(x)"},
        {"background_color": "#ffffff00"},
        {"html": "<script/>"},
    ],
)
def test_chart_template_rejects_invalid_inputs(change):
    with pytest.raises(ValidationError):
        _template(**change)


@pytest.mark.parametrize(
    "points",
    [
        [],
        [{"label": "A", "value": 1}] * 9,
        [{"label": "A", "value": 1}, {"label": "A", "value": 2}],
        [{"label": " ", "value": 1}],
        [{"label": "a" * 25, "value": 1}],
        [{"label": "A", "value": -1}],
        [{"label": "A", "value": 1.5}],
        [{"label": "A", "value": True}],
        [{"label": "A", "value": "1"}],
        [{"label": "A", "value": float("nan")}],
        [{"label": "A", "value": 1_000_000_001}],
        [{"label": "A", "value": 1, "url": "https://example.invalid"}],
    ],
)
def test_chart_data_rejects_invalid_inputs(points):
    with pytest.raises(ValidationError):
        BarChartData.model_validate({"points": points})


@pytest.mark.parametrize("frame", [-1, 12, True, 1.5])
def test_chart_refuses_invalid_selected_frame(frame):
    with pytest.raises(ValueError, match="outside"):
        compile_bar_chart(_template(), _data(), still_frame=frame)
