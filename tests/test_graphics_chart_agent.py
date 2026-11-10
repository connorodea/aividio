"""Chart agent (UPS-682 slice 1): plain request + CSV -> validated bar chart scene -> MP4.

The language model is a fake here (no network). Numbers are checked against the CSV, never trusted from the model.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from video_studio import cli
from video_studio.graphics import chart_agent
from video_studio.graphics.chart_agent import (
    CHART_DURATION_S,
    CHART_FPS,
    CHART_HEIGHT,
    CHART_WIDTH,
    ChartError,
    make_chart_scene,
    make_chart_video,
    parse_chart_csv,
)
from video_studio.graphics.render import browser_status
from video_studio.graphics.scene import SceneSpec
from video_studio.research.llm import Budget

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not on PATH")

CSV_MONTHS = "month,sales\nJan,1200\nFeb,950\nMar,1430\nApr,800\nMay,1100\n"
REQUEST = "bar chart of monthly sales"


class FakeChat:
    """Answers each call with the next canned reply; records every call so tests can count retries."""

    def __init__(self, *replies: dict) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    def structured(self, step, model, system, user, schema, budget, temperature=0.2, images=None):
        self.calls.append({"step": step, "model": model, "user": user})
        assert self.replies, "the agent asked for more replies than the test gave"
        return schema.model_validate(self.replies.pop(0))


def _good_reply(**overrides) -> dict:
    reply = {"chart": "bar", "labels": ["Jan", "Feb", "Mar", "Apr", "May"], "values": [1200, 950, 1430, 800, 1100]}
    reply.update(overrides)
    return reply


def _points(text: str = CSV_MONTHS):
    return parse_chart_csv(text)


def _chart(chat: FakeChat, text: str = CSV_MONTHS) -> SceneSpec:
    budget = Budget(max_usd=0.10, max_seconds=60)
    return make_chart_scene(
        REQUEST, parse_chart_csv(text), chat=chat, model="anthropic/claude-haiku-5.5", budget=budget
    )


def _assert_one_plain_sentence(message: str) -> None:
    assert "\n" not in message
    assert message.endswith(".")
    assert message.count(". ") == 0, f"more than one sentence: {message!r}"


# ---- valid output becomes a validated scene -------------------------------------------------------------------------


def test_valid_reply_becomes_a_validated_bar_chart_scene():
    chat = FakeChat(_good_reply())
    scene = _chart(chat)

    assert scene.template == "bar_chart_d3"
    assert scene.html is None
    assert scene.params == {"labels": ["Jan", "Feb", "Mar", "Apr", "May"], "values": [1200, 950, 1430, 800, 1100]}
    assert (scene.width, scene.height, scene.fps, scene.duration_s) == (
        CHART_WIDTH,
        CHART_HEIGHT,
        CHART_FPS,
        CHART_DURATION_S,
    )
    assert (CHART_WIDTH, CHART_HEIGHT) == (1080, 1920)
    assert len(chat.calls) == 1


def test_the_agent_asks_the_configured_haiku_model_and_sends_the_data_as_untrusted_json():
    chat = FakeChat(_good_reply())
    _chart(chat)

    assert chat.calls[0]["model"] == "anthropic/claude-haiku-5.5"
    payload = json.loads(chat.calls[0]["user"])
    assert payload["untrusted_data"]["rows"][0] == {"label": "Jan", "value": 1200}
    assert payload["request"] == REQUEST


@needs_ffmpeg
def test_valid_scene_renders_a_real_mp4(tmp_path, monkeypatch):
    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    out = tmp_path / "chart.mp4"
    result = make_chart_video(REQUEST, CSV_MONTHS, out, chat=FakeChat(_good_reply()), model="m")

    assert result.path == out and out.stat().st_size > 0
    stream = json.loads(
        subprocess.run(
            [
                FFPROBE,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height",
                "-of",
                "json",
                str(out),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )["streams"][0]
    assert (stream["codec_name"], stream["width"], stream["height"]) == ("h264", 1080, 1920)


# ---- invalid output: one retry, then one plain sentence -------------------------------------------------------------


def test_invalid_reply_is_retried_once_then_refused_in_one_plain_sentence():
    chat = FakeChat(_good_reply(chart="pie"), _good_reply(chart="pie"))
    with pytest.raises(ChartError) as info:
        _chart(chat)

    assert len(chat.calls) == 2, "exactly one retry, not more"
    assert "try again" in str(info.value).lower()
    _assert_one_plain_sentence(str(info.value))
    assert "pie" not in str(info.value)  # the model's text is not echoed back to the user


def test_invalid_reply_then_valid_reply_succeeds_on_the_retry():
    chat = FakeChat(_good_reply(labels=["Jan"]), _good_reply())
    scene = _chart(chat)

    assert len(chat.calls) == 2
    assert scene.params["labels"][0] == "Jan"
    assert "was refused" in chat.calls[1]["user"]  # the retry says why the first reply was refused


def test_reply_missing_fields_is_refused():
    chat = FakeChat({"chart": "bar"}, {"chart": "bar"})
    with pytest.raises(ChartError):
        _chart(chat)
    assert len(chat.calls) == 2


# ---- numbers come only from the data --------------------------------------------------------------------------------


def test_invented_number_is_refused_even_after_retry():
    chat = FakeChat(_good_reply(values=[1200, 950, 1430, 800, 9999]), _good_reply(values=[1200, 950, 1430, 800, 9999]))
    with pytest.raises(ChartError) as info:
        _chart(chat)

    _assert_one_plain_sentence(str(info.value))
    assert "9999" not in str(info.value)
    assert len(chat.calls) == 2


def test_values_must_match_the_data_in_order():
    # Every number is in the file, but the model moved them: the labels would then sit on the wrong bars.
    chat = FakeChat(_good_reply(values=[950, 1200, 1430, 800, 1100]), _good_reply(values=[950, 1200, 1430, 800, 1100]))
    with pytest.raises(ChartError):
        _chart(chat)


def test_label_with_a_year_not_in_the_data_is_refused():
    chat = FakeChat(
        _good_reply(labels=["Jan 2031", "Feb", "Mar", "Apr", "May"]),
        _good_reply(labels=["Jan 2031", "Feb", "Mar", "Apr", "May"]),
    )
    with pytest.raises(ChartError):
        _chart(chat)


def test_label_with_a_number_that_is_in_the_data_is_accepted():
    text = "quarter,sales\nQ1,1200\nQ2,950\n"
    scene = _chart(FakeChat(_good_reply(labels=["Q1", "Q2"], values=[1200, 950])), text)
    assert scene.params["labels"] == ["Q1", "Q2"]


@pytest.mark.parametrize(
    "label",
    [
        "Feb 1200",  # a number that is in the file, but in another row
        "Feb -950",  # a sign that changes the number
        "Feb .950",  # a leading dot that changes the number
        "Feb 1,2,0,0",  # commas that split one number into digits
        "Feb 9,50",  # the same, with a different split
    ],
)
def test_each_number_in_a_label_must_come_from_that_labels_own_row(label):
    labels = ["Jan", label, "Mar", "Apr", "May"]
    chat = FakeChat(_good_reply(labels=labels), _good_reply(labels=labels))
    with pytest.raises(ChartError) as info:
        _chart(chat)
    _assert_one_plain_sentence(str(info.value))
    assert len(chat.calls) == 2


def test_duplicate_labels_are_refused_because_bars_would_sit_on_one_spot():
    labels = ["Jan", "Feb", "Jan", "Apr", "May"]
    chat = FakeChat(_good_reply(labels=labels), _good_reply(labels=labels))
    with pytest.raises(ChartError) as info:
        _chart(chat)
    _assert_one_plain_sentence(str(info.value))
    assert "same label" in str(info.value)
    assert len(chat.calls) == 2


def test_decimal_values_are_refused_because_the_chart_shows_whole_numbers():
    text = "month,sales\nJan,1.5\nFeb,2\n"
    with pytest.raises(ChartError) as info:
        _chart(FakeChat(_good_reply(labels=["Jan", "Feb"], values=[1.5, 2])), text)
    _assert_one_plain_sentence(str(info.value))
    assert "whole" in str(info.value)


def test_negative_values_are_refused_for_a_bar_chart():
    text = "month,profit\nJan,-5\nFeb,3\n"
    with pytest.raises(ChartError) as info:
        _chart(FakeChat(_good_reply(labels=["Jan", "Feb"], values=[-5, 3])), text)
    assert "zero or positive" in str(info.value)


# ---- CSV parsing: every error is one plain sentence -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("", "empty"),
        ("month,sales\n", "no rows"),
        ("month\nJan\n", "two columns"),
        ("month,sales,extra\nJan,1,2\n", "two columns"),
        ("month,sales\nJan,lots\n", "not a number"),
        ("month,sales\n,1200\n", "no label"),
        ("month,sales\nJan,nan\n", "not a number"),
        ("month,sales\nJan,inf\n", "not a number"),
    ],
)
def test_csv_errors_are_one_plain_sentence_that_says_what_to_do(text, needle):
    with pytest.raises(ChartError) as info:
        parse_chart_csv(text)
    message = str(info.value)
    _assert_one_plain_sentence(message)
    assert needle in message.lower()


def test_csv_with_too_many_rows_is_refused_with_the_limit():
    rows = "\n".join(f"m{i},{i}" for i in range(chart_agent.MAX_BARS + 1))
    with pytest.raises(ChartError) as info:
        parse_chart_csv("month,sales\n" + rows + "\n")
    assert str(chart_agent.MAX_BARS) in str(info.value)


def test_csv_accepts_thousands_separators_and_dollar_signs():
    points = parse_chart_csv('month,sales\nJan,"$1,200"\nFeb,950\n')
    assert [p.value for p in points] == [1200.0, 950.0]
    assert [p.label for p in points] == ["Jan", "Feb"]


def test_csv_of_only_commas_is_refused_in_plain_words_not_a_crash():
    with pytest.raises(ChartError) as info:
        parse_chart_csv(",\n,\n")
    _assert_one_plain_sentence(str(info.value))
    assert "empty" in str(info.value).lower()


def test_csv_skips_blank_lines():
    assert len(parse_chart_csv("month,sales\n\nJan,1\n\nFeb,2\n")) == 2


# ---- CLI ------------------------------------------------------------------------------------------------------------


def test_chart_command_without_a_key_says_what_to_set(tmp_path, monkeypatch, capsys):
    from video_studio import config

    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(openrouter_api_key=""))
    data = tmp_path / "data.csv"
    data.write_text(CSV_MONTHS)

    code = cli.main(["chart", REQUEST, "--data", str(data), "--out", str(tmp_path / "chart.mp4")])

    assert code == 1
    err = capsys.readouterr().err
    assert "VS_OPENROUTER_API_KEY" in err
    _assert_one_plain_sentence(err.strip())


def test_chart_command_refuses_a_bad_csv_in_plain_words(tmp_path, monkeypatch, capsys):
    from video_studio import config

    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(openrouter_api_key="k"))
    data = tmp_path / "data.csv"
    data.write_text("month,sales\nJan,lots\n")

    code = cli.main(["chart", REQUEST, "--data", str(data), "--out", str(tmp_path / "chart.mp4")])

    assert code == 1
    err = capsys.readouterr().err
    assert "not a number" in err
    assert "Traceback" not in err


def test_chart_command_writes_the_mp4_and_says_so(tmp_path, monkeypatch, capsys):
    from video_studio import config

    ok, reason = browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(openrouter_api_key="k"))
    made: list[FakeChat] = []

    def fake_client(api_key: str) -> FakeChat:
        assert api_key == "k"
        made.append(FakeChat(_good_reply()))
        return made[-1]

    monkeypatch.setattr(chart_agent, "OpenRouterChat", fake_client)
    data = tmp_path / "data.csv"
    data.write_text(CSV_MONTHS)
    out = tmp_path / "chart.mp4"

    code = cli.main(["chart", REQUEST, "--data", str(data), "--out", str(out)])

    assert code == 0
    assert out.is_file()
    assert made[0].calls[0]["model"] == config.Settings(openrouter_api_key="k").openrouter_model
    assert "Saved" in capsys.readouterr().out
