import shutil
import subprocess

import pytest

from video_studio.broll import (
    LAYOUTS,
    BrollSlot,
    broll_filter_complex,
    keyword_candidates,
    manual_slots,
    merge_manual,
    plan_broll,
)
from video_studio.edit_ops import Word


def _words(text: str, step: int = 400, start: int = 0) -> list[Word]:
    out = []
    for i, t in enumerate(text.split()):
        out.append(Word(t, start + i * step, start + i * step + step - 50))
    return out


SPEECH = (
    "hey everyone today we talk about the ocean and why the ocean matters so much for your coffee business "
    "because coffee farms depend on rainfall and rainfall depends on the ocean temperature which is crazy "
    "so lets look at three mountains where the best coffee grows and the weather they need to survive"
)


def test_keywords_skip_stopwords_and_fillers_and_short_words():
    words = _words("um the ocean is very big and we like coffee")
    assert [c.query for c in keyword_candidates(words)] == ["ocean", "coffee"]


def test_zero_frequency_plans_nothing():
    assert plan_broll(_words(SPEECH), 20000, frequency=0) == []


def test_slots_are_sorted_non_overlapping_and_inside_the_video():
    words = _words(SPEECH)
    total = words[-1].end_ms
    slots = plan_broll(words, total, frequency=60)
    assert slots
    assert slots == sorted(slots, key=lambda s: s.start_ms)
    for a, b in zip(slots, slots[1:], strict=False):
        assert a.end_ms + 1000 <= b.start_ms  # a breather between inserts
    for s in slots:
        assert 1500 <= s.start_ms and s.end_ms <= total - 500
        assert 1000 <= s.end_ms - s.start_ms <= 4500


def test_higher_frequency_covers_more_and_never_less():
    words = _words(SPEECH)
    total = words[-1].end_ms

    def covered(f: int) -> int:
        return sum(s.end_ms - s.start_ms for s in plan_broll(words, total, frequency=f))

    assert covered(20) <= covered(50) <= covered(100)
    assert covered(100) > covered(20)


def test_plan_is_deterministic_and_respects_layout():
    words = _words(SPEECH)
    total = words[-1].end_ms
    a = plan_broll(words, total, frequency=50, layout="pip-br")
    assert a == plan_broll(words, total, frequency=50, layout="pip-br")
    assert {s.layout for s in a} == {"pip-br"}


def test_bad_inputs_are_rejected():
    with pytest.raises(ValueError):
        plan_broll([], 1000, frequency=101)
    with pytest.raises(ValueError):
        plan_broll([], 1000, frequency=10, layout="spiral")  # type: ignore[arg-type]


@pytest.mark.parametrize("layout", LAYOUTS)
def test_filter_complex_has_one_overlay_per_slot_and_gated_in_time(layout):
    slots = [BrollSlot(2000, 4000, "ocean", layout, "/b/0.mp4"), BrollSlot(8000, 9500, "coffee", layout, "/b/1.mp4")]
    graph, out = broll_filter_complex(slots, 1080, 1920, base_label="0:v", first_input=1)
    per_slot = 2 if layout.startswith("split") else 1  # split also overlays the re-framed base
    assert graph.count("overlay=") == 2 * per_slot
    assert "between(t,2.000,4.000)" in graph and "between(t,8.000,9.500)" in graph
    assert "setpts=PTS-STARTPTS+2.000/TB" in graph
    assert graph.rstrip().endswith(f"[{out}]")


def test_split_layouts_reframe_the_base_inside_the_slot_window():
    s = [BrollSlot(2000, 4000, "x", "split-35", "/b/0.mp4")]
    graph, _ = broll_filter_complex(s, 1080, 1920, base_label="0:v", first_input=1)
    assert "pad=1080:1920:0:672:black" in graph
    assert graph.count("enable='between(t,2.000,4.000)'") == 2


def test_no_slots_returns_the_base_untouched():
    graph, out = broll_filter_complex([], 1080, 1920, base_label="0:v", first_input=1)
    assert graph == "" and out == "0:v"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
@pytest.mark.parametrize("layout", LAYOUTS)
def test_every_layout_renders_with_real_ffmpeg(layout, tmp_path):
    def make(name: str, color: str, size: str, secs: int) -> str:
        out = str(tmp_path / name)
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s={size}:r=30:d={secs}",
                "-pix_fmt",
                "yuv420p",
                out,
            ],
            check=True,
        )
        return out

    base = make("base.mp4", "blue", "540x960", 5)
    clip = make("clip.mp4", "red", "320x180", 3)
    graph, out = broll_filter_complex([BrollSlot(1000, 3000, "x", layout, clip)], 540, 960, "0:v", 1)
    dest = tmp_path / "out.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            base,
            "-i",
            clip,
            "-filter_complex",
            graph,
            "-map",
            f"[{out}]",
            "-t",
            "5",
            str(dest),
        ],
        check=True,
    )
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height,duration", "-of", "csv=p=0", str(dest)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split(",")
    assert probe[:2] == ["540", "960"] and abs(float(probe[2]) - 5) < 0.2


def test_manual_slots_take_the_given_times_query_and_layout():
    slots = manual_slots(
        [
            {"start_ms": 4000, "end_ms": 6000, "query": " ocean waves ", "layout": "pip-br"},
            {"start_ms": 2000, "end_ms": 3000, "query": "city"},
        ],
        total_ms=10_000,
        default_layout="rounded",
    )
    assert slots == [BrollSlot(2000, 3000, "city", "rounded"), BrollSlot(4000, 6000, "ocean waves", "pip-br")]


@pytest.mark.parametrize(
    "item",
    [
        {"start_ms": 3000, "end_ms": 3000, "query": "x"},
        {"start_ms": 3000, "end_ms": 3200, "query": "x"},
        {"start_ms": -1, "end_ms": 2000, "query": "x"},
        {"start_ms": 9000, "end_ms": 10_500, "query": "x"},
        {"start_ms": 1000, "end_ms": 2000, "query": "  "},
        {"start_ms": 1000, "end_ms": 2000, "query": "x", "layout": "spiral"},
    ],
)
def test_manual_slots_reject_bad_windows(item):
    with pytest.raises(ValueError):
        manual_slots([item], total_ms=10_000, default_layout="full")


def test_manual_slots_reject_overlap():
    with pytest.raises(ValueError, match="overlap"):
        manual_slots(
            [{"start_ms": 1000, "end_ms": 3000, "query": "a"}, {"start_ms": 2500, "end_ms": 4000, "query": "b"}],
            total_ms=10_000,
            default_layout="full",
        )


def test_merge_manual_keeps_manual_and_drops_auto_slots_that_collide():
    manual = [BrollSlot(5000, 7000, "dog", "full")]
    auto = [
        BrollSlot(2000, 4000, "sea", "full"),
        BrollSlot(6500, 8000, "sky", "full"),
        BrollSlot(9000, 10_000, "hill", "full"),
    ]
    merged = merge_manual(auto, manual)
    assert [s.query for s in merged] == ["sea", "dog", "hill"]


def test_manual_slot_layout_error_does_not_echo_the_layout():
    from video_studio.broll import manual_slots

    with pytest.raises(ValueError) as exc:
        manual_slots([{"start_ms": 0, "end_ms": 3000, "query": "cats", "layout": "SEC9-MARKER-do-not-echo"}], 3000)
    assert "SEC9-MARKER" not in str(exc.value)
