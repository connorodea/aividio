"""Script markup: blank-line scenes, [visual notes], <break> pauses (VS-07-001)."""

import json
import re
import uuid
import wave
from pathlib import Path

import pytest

from video_studio.audio import concat_wavs, wav_duration_ms
from video_studio.config import Settings
from video_studio.pipeline import Providers, plan_timeline, run_pipeline
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.offline import EspeakTTS, ProceduralMediaProvider
from video_studio.script_text import CustomScriptProvider, Line, parse_script, spoken_text
from video_studio.templates import DEFAULT_TEMPLATE, get_template
from video_studio.timeline import Timeline

MARKED = """[ocean waves at sunset] The moon pulls on the ocean. That pull makes a bulge of water.

[planet earth from space] As Earth turns, coasts pass through the bulge. <break 1s> Then the water drops away.

[sandy beach at low tide] So the tide rises and falls twice a day."""


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


# --- parser: positive ---------------------------------------------------------------------------------------


def test_blank_lines_split_scenes_and_notes_are_not_spoken():
    p = parse_script(MARKED)
    assert p.notes == ["ocean waves at sunset", "planet earth from space", "sandy beach at low tide"]
    assert [(line.scene, line.text) for line in p.lines] == [
        (0, "The moon pulls on the ocean."),
        (0, "That pull makes a bulge of water."),
        (1, "As Earth turns, coasts pass through the bulge."),
        (1, "Then the water drops away."),
        (2, "So the tide rises and falls twice a day."),
    ]
    assert [line.pause_ms for line in p.lines] == [0, 0, 1000, 0, 0]
    assert not any("[" in s or "ocean waves" in s for s in p.sentences)
    assert words(" ".join(p.sentences)) == words(spoken_text(MARKED))


@pytest.mark.parametrize(
    ("mark", "ms"),
    [("<break 1s>", 1000), ("<break 0.5s>", 500), ("<break 500ms>", 500), ("<BREAK 5s>", 5000), ("<break 2 s/>", 2000)],
)
def test_break_values(mark, ms):
    p = parse_script(f"The moon pulls on the ocean. {mark} That pull makes a bulge.")
    assert [line.pause_ms for line in p.lines] == [ms, 0]


def test_break_mid_sentence_splits_the_line_and_drops_leftover_comma():
    p = parse_script("So the tide rises and falls twice a day <break 500ms>, every single day.")
    assert p.sentences == ["So the tide rises and falls twice a day", "every single day."]
    assert p.lines[0].pause_ms == 500


def test_leading_trailing_and_repeated_breaks():
    p = parse_script(
        "<break 1s> The moon pulls on the ocean. <break 1s><break 500ms>\n\nThat pull makes a bulge. <break 2s>"
    )
    assert p.lead_ms == 1000
    assert [line.pause_ms for line in p.lines] == [1500, 2000]


def test_break_at_scene_start_belongs_to_previous_line():
    p = parse_script("The moon pulls on the ocean.\n\n<break 1s> That pull makes a bulge.")
    assert [(line.scene, line.pause_ms) for line in p.lines] == [(0, 1000), (1, 0)]


def test_no_blank_line_keeps_one_scene_per_sentence():
    p = parse_script("[stormy sea] The moon pulls on the ocean. That pull makes a bulge.")
    assert [line.scene for line in p.lines] == [0, 1]
    assert p.notes == ["stormy sea", "stormy sea"]


def test_extra_blank_lines_and_crlf():
    p = parse_script("The moon pulls on the ocean.\r\n\r\n \r\n\r\nThat pull makes a bulge.")
    assert [line.scene for line in p.lines] == [0, 1] and p.notes == ["", ""]


def test_several_notes_in_one_scene_are_joined():
    p = parse_script("[ocean] The moon pulls on the ocean. [moonlight]\n\nThat pull makes a bulge.")
    assert p.notes == ["ocean; moonlight", ""]


def test_plain_angle_brackets_are_text():
    assert parse_script("Three is < five and 7 > 2 in every case.").sentences == [
        "Three is < five and 7 > 2 in every case."
    ]


def test_provider_carries_scene_data():
    s = CustomScriptProvider(MARKED).generate("How tides work")
    assert s.scenes == [0, 0, 1, 1, 2] and s.pauses_ms == [0, 0, 1000, 0, 0] and s.lead_ms == 0
    assert s.notes and s.notes[1] == "planet earth from space" and s.search_terms == ["How tides work"]


# --- parser: negative ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[never closed. The moon pulls on the ocean.", r"scene 1: \[ is never closed"),
        ("The moon pulls on the ocean.\n\n[spans a\n\nblank line] That pull makes a bulge.", r"scene 2: \[ is never"),
        ("Stray ] here. The moon pulls on the ocean.", r"\] has no matching \["),
        ("[] The moon pulls on the ocean every day.", "empty"),
        ("[a [nested] note] The moon pulls on the ocean.", "never closed"),
        ("The moon pulls <break 6s> on the ocean every day.", "longer than the 5 s limit"),
        ("The moon pulls <break 5001ms> on the ocean every day.", "longer than the 5 s limit"),
        ("The moon pulls <break 0s> on the ocean every day.", "longer than 0"),
        ("The moon pulls <break 1 sec> on the ocean every day.", "bad break"),
        ("The moon pulls <break> on the ocean every day.", "bad break"),
        ("The moon pulls <break -1s> on the ocean every day.", "bad break"),
        ("The moon pulls <break 1s on the ocean every day.", "never closed with >"),
        ("The moon pulls on the ocean every day.\n\n[only a note] <break 1s>", "scene 2 has no words"),
        ("[only a note]\n\nThe moon pulls on the ocean every day.", "scene 1 has no words"),
        ("[" + "x" * 201 + "] The moon pulls on the ocean every day.", "limit is 200"),
        ("<break 1s> [note] ...", "no sentences"),
    ],
)
def test_malformed_markup_is_rejected(text, message):
    with pytest.raises(ValueError, match=message):
        parse_script(text)


def test_provider_error_for_bad_markup_is_not_retryable():
    with pytest.raises(ProviderError, match="never closed") as exc:
        CustomScriptProvider("[oops The moon pulls on the ocean.").generate("Tides")
    assert exc.value.retryable is False


# --- audio and timeline -------------------------------------------------------------------------------------


def _tone(path: Path, ms: int) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x10\x00" * (22050 * ms // 1000))
    return path


def test_concat_wavs_inserts_lead_pauses_and_trailing_silence(tmp_path):
    parts = [_tone(tmp_path / f"{i}.wav", 1000) for i in range(3)]
    spans = concat_wavs(parts, tmp_path / "out.wav", gap_ms=250, pauses_ms=[0, 1000, 500], lead_ms=300)
    assert spans == [(300, 1000), (1550, 1000), (3800, 1000)]
    assert wav_duration_ms(tmp_path / "out.wav") == 5300
    with wave.open(str(tmp_path / "out.wav"), "rb") as w:
        frames = w.readframes(w.getnframes())
    gap = frames[2 * (22050 * 2550 // 1000) : 2 * (22050 * 3790 // 1000)]
    assert set(gap) == {0}  # the 1 s break plus the normal gap is pure silence
    with pytest.raises(ValueError, match="one pause per"):
        concat_wavs(parts, tmp_path / "x.wav", pauses_ms=[0])


def _media(n: int) -> list[dict]:
    return [
        {"path": f"media/{i}.png", "kind": "image", "sha256": "0" * 64, "provenance": {"source": "t", "license": "t"}}
        for i in range(n)
    ]


def test_plan_timeline_one_visual_per_scene_and_no_caption_in_breaks():
    script = CustomScriptProvider(MARKED).generate("How tides work")
    spans = [(0, 1500), (1750, 1800), (3800, 2000), (6800, 1500), (8550, 2000)]  # 1 s break after line 2
    tl = plan_timeline(script, _media(3), "audio/narration.wav", "0" * 64, spans)
    visuals = tl.visuals()
    tail = get_template(DEFAULT_TEMPLATE).tail_ms
    assert [(v.start_ms, v.start_ms + v.duration_ms) for v in visuals] == [
        (0, 3800),
        (3800, 8550),
        (8550, 10550 + tail),
    ]
    assert tl.duration_ms == 10550 + tail
    for c in tl.captions():  # no caption is shown during the break (5800..6800)
        assert c.start_ms + c.duration_ms <= 5800 or c.start_ms >= 6800
    assert words(" ".join(c.text for c in tl.captions())) == words(spoken_text(MARKED))
    with pytest.raises(ValueError, match="must align"):
        plan_timeline(script, _media(5), "a.wav", "0" * 64, spans)


def test_trailing_break_extends_the_timeline():
    script = CustomScriptProvider("The moon pulls on the ocean.\n\nThat pull makes a bulge. <break 2s>").generate("T")
    tl = plan_timeline(script, _media(2), "a.wav", "0" * 64, [(0, 1000), (1250, 1000)])
    assert tl.audio()[0].duration_ms == 2250 + 2000
    assert tl.duration_ms == 4250 + get_template(DEFAULT_TEMPLATE).tail_ms


# --- pipeline -----------------------------------------------------------------------------------------------


class _Recorder(ProceduralMediaProvider):
    def __init__(self) -> None:
        self.queries: list[str] = []

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        self.queries.append(query)
        return super().fetch(query, index, out_dir, width, height)


@pytest.mark.render
def test_marked_script_renders_scenes_notes_and_break(tmp_path):
    media = _Recorder()
    providers = Providers(CustomScriptProvider(MARKED), media, EspeakTTS())
    summary = run_pipeline("How tides work", tmp_path, providers, Settings())
    assert media.queries == ["ocean waves at sunset", "planet earth from space", "sandy beach at low tide"]
    assert summary["scenes"] == 3 and (summary["width"], summary["height"]) == (1080, 1920)
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    # Narration equals the submitted script word for word, minus markup; no note is spoken or captioned.
    assert words(" ".join(c.text for c in tl.captions())) == words(spoken_text(MARKED))
    srt = (tmp_path / "captions.srt").read_text().lower()
    assert "ocean waves" not in srt and "break" not in srt
    spans = json.loads((tmp_path / "narration.json").read_text())["spans"]
    silence = spans[3][0] - (spans[2][0] + spans[2][1])
    assert 1250 <= silence <= 1260  # the 250 ms sentence gap plus the 1 s break
    assert abs(summary["duration_ms"] - tl.duration_ms) <= 150


def test_resume_reads_scene_fields_from_script_json(tmp_path, monkeypatch):
    stop = RuntimeError("past media")
    seen: list[str] = []

    def fetch(self, query, index, out_dir, width, height):
        seen.append(query)
        raise stop

    providers = Providers(CustomScriptProvider(MARKED), ProceduralMediaProvider(), EspeakTTS())
    monkeypatch.setattr(ProceduralMediaProvider, "fetch", fetch)
    with pytest.raises(RuntimeError):
        run_pipeline("How tides work", tmp_path, providers, Settings())
    raw = json.loads((tmp_path / "script.json").read_text())
    assert raw["scenes"] == [0, 0, 1, 1, 2] and raw["pauses_ms"][2] == 1000 and raw["provider"] == "custom"

    class Boom:
        name = "custom"

        def generate(self, topic):
            raise AssertionError("script.json must be reused on resume")

    with pytest.raises(RuntimeError):
        run_pipeline("How tides work", tmp_path, Providers(Boom(), ProceduralMediaProvider(), EspeakTTS()), Settings())
    assert seen == ["ocean waves at sunset", "ocean waves at sunset"]


def test_truncation_keeps_scene_data_consistent():
    from video_studio.pipeline import _truncated, scene_starts

    script = CustomScriptProvider(MARKED).generate("T")
    cut = _truncated(script, 3)
    assert cut.sentences == script.sentences[:3] and cut.scenes == [0, 0, 1]
    assert cut.pauses_ms == [0, 0, 1000] and cut.notes == script.notes[:2]
    assert scene_starts(cut) == [0, 2]


def test_line_is_frozen():
    with pytest.raises(AttributeError):
        Line("a", 0).text = "b"  # type: ignore[misc]


# --- API ----------------------------------------------------------------------------------------------------


@pytest.fixture
def no_enqueue(monkeypatch):
    calls: list = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.mark.db
@pytest.mark.parametrize(
    "bad",
    [
        "[never closed. The moon pulls on the ocean every day.",
        "The moon pulls <break 1 sec> on the ocean every day.",
        "The moon pulls <break 6s> on the ocean every day.",
        "The moon pulls on the ocean every day.\n\n[only a note] <break 1s>",
    ],
)
def test_api_rejects_malformed_markup(client, make_tenant, no_enqueue, bad):
    _, h = make_tenant()
    r = client.post("/v1/jobs", json={"topic": "How tides work", "script": bad}, headers=h)
    assert r.status_code == 422, r.text
    assert no_enqueue == []


@pytest.mark.db
def test_api_accepts_markup_and_isolates_tenants(client, make_tenant, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    r = client.post("/v1/jobs", json={"topic": "How tides work", "script": MARKED}, headers=ha)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["options"] == {"script": MARKED} and len(no_enqueue) == 1
    assert client.get(f"/v1/jobs/{job['id']}", headers=ha).status_code == 200
    for path in ("", "/files"):
        assert client.get(f"/v1/jobs/{job['id']}{path}", headers=hb).status_code == 404, path
    for path in ("/cancel",):
        assert client.post(f"/v1/jobs/{job['id']}{path}", headers=hb).status_code == 404, path
    assert client.get(f"/v1/jobs/{job['id']}", headers=ha).json()["status"] == "queued"
    assert client.get(f"/v1/jobs/{uuid.uuid4()}", headers=ha).status_code == 404
