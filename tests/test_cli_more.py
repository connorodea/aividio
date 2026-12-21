"""CLI commands not covered by test_cli_core.py, driven through cli.main() with the HTTP client, ffmpeg,
Whisper and the YouTube API replaced by fakes. Everything is offline and never sleeps."""

import json
from pathlib import Path

import pytest
from PIL import Image
from rich.console import Console

from video_studio import cli, tui
from video_studio.client import ClientError
from video_studio.clips import Clip
from video_studio.youtube import PublishError

TIMELINE = {
    "duration_ms": 4000,
    "items": [
        {"type": "visual", "start_ms": 0, "duration_ms": 2000},
        {"type": "visual", "start_ms": 2000, "duration_ms": 2000},
        {"type": "caption", "start_ms": 0, "duration_ms": 1500, "text": "bees dance"},
        {"type": "caption", "start_ms": 2500, "duration_ms": 1000, "text": "honey"},
    ],
}
CONTENT = {
    "output.mp4": b"\x00\x00mp4-bytes",
    "timeline.json": json.dumps(TIMELINE).encode(),
    "captions.srt": b"1\n00:00:00,000 --> 00:00:01,500\nbees dance\n",
}
RESULT = {
    "title": "Honey",
    "width": 1080,
    "height": 1920,
    "duration_ms": 4000,
    "video_codec": "h264",
    "audio_codec": "aac",
    "scenes": 2,
    "captions": 2,
    "size_bytes": 2_000_000,
    "sha256": "cd" * 32,
}


def _job(job_id="11111111-aaaa", status="succeeded", topic="How bees make honey", progress=1.0, **extra):
    return {
        "id": job_id,
        "topic": topic,
        "template": "bold",
        "status": status,
        "stage": None,
        "progress": progress,
        "detail": None,
        "error": None,
        "created_at": "2026-01-01T00:00:00",
        "result": RESULT if status == "succeeded" else None,
        **extra,
    }


class FakeClient:
    """Records every call; per-method return values come from the constructor."""

    def __init__(self, **responses):
        self.cfg = type("Cfg", (), {"url": "http://api"})()
        self.responses = responses
        self.calls: list[tuple] = []
        self.downloads: list[tuple[str, Path]] = []

    def _answer(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        value = self.responses[name]
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, list) and value and name in ("job", "batch"):  # a scripted sequence of polls
            return value.pop(0) if len(value) > 1 else value[0]
        return value

    def __getattr__(self, name):
        if name in self.__dict__.get("responses", {}):
            return lambda *a, **k: self._answer(name, *a, **k)
        raise AttributeError(name)

    def files(self, job_id):
        self.calls.append(("files", (job_id,), {}))
        return {name: f"http://files/{job_id}/{name}?sig=x" for name in CONTENT}

    def download(self, url, dest: Path):
        self.downloads.append((url, dest))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(CONTENT[url.split("/")[-1].split("?")[0]])
        return dest


@pytest.fixture
def console(monkeypatch):
    c = Console(width=400, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: c)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    return c


def _out(console) -> str:
    return console.export_text()


@pytest.fixture
def use_client(monkeypatch):
    def _install(client):
        monkeypatch.setattr(cli, "_client", lambda: client)
        return client

    return _install


@pytest.fixture
def no_ffmpeg(monkeypatch):
    monkeypatch.setattr(tui, "waveform", lambda *_a, **_k: None)
    monkeypatch.setattr(tui, "extract_frames", lambda *_a, **_k: [])


# ------------------------------------------------------------------ console / client plumbing


def test_console_records_svg_on_exit_when_requested(monkeypatch, tmp_path):
    registered = []
    monkeypatch.setattr(cli, "_CONSOLE", None)
    monkeypatch.setenv("VS_CLI_RECORD", str(tmp_path / "out.svg"))
    monkeypatch.setattr("atexit.register", lambda fn: registered.append(fn))
    first = cli._console()
    assert cli._console() is first  # shared singleton
    assert first.record is True and first.width == 100
    first.print("hello svg")
    (save,) = registered
    save()
    assert "hello" in (tmp_path / "out.svg").read_text()


def test_console_without_recording(monkeypatch):
    monkeypatch.setattr(cli, "_CONSOLE", None)
    monkeypatch.delenv("VS_CLI_RECORD", raising=False)
    monkeypatch.setattr("atexit.register", lambda fn: pytest.fail("must not register an exit hook"))
    assert cli._console().record is False


def test_client_factory_builds_from_saved_config(monkeypatch):
    monkeypatch.setenv("VS_API_URL", "http://env-api/")
    monkeypatch.setenv("VS_API_KEY", "vs_env")
    c = cli._client()
    try:
        assert c.cfg.url == "http://env-api" and c.cfg.api_key == "vs_env"
    finally:
        c.http.close()


def test_login_prompts_for_key_when_omitted(monkeypatch, tmp_path, console):
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", tmp_path / "cfg.json")
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "  vs_prompted  ")

    class Ok:
        def __init__(self, cfg):
            self.cfg = cfg

        def health(self):
            return {"status": "ok"}

        def jobs(self, limit):
            assert limit == 1
            return []

    monkeypatch.setattr("video_studio.client.Client", Ok)
    assert cli.main(["login", "--url", "http://api/"]) == 0
    assert json.loads((tmp_path / "cfg.json").read_text()) == {"url": "http://api", "api_key": "vs_prompted"}


def test_login_os_error_is_reported(monkeypatch, tmp_path, console):
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", tmp_path / "cfg.json")

    class Down:
        def __init__(self, cfg):
            pass

        def health(self):
            raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr("video_studio.client.Client", Down)
    assert cli.main(["login", "--key", "k"]) == 1
    assert "login failed: connection refused" in _out(console)
    assert not (tmp_path / "cfg.json").exists()


# ------------------------------------------------------------------ watch / report


def test_watch_polls_until_terminal_and_downloads(use_client, console, tmp_path, no_ffmpeg):
    polls = [
        _job(status="queued", progress=0.0, result=None),
        _job(status="running", progress=0.5, result=None),
        _job(),
    ]
    c = use_client(FakeClient(job=polls))
    assert cli.main(["watch", "11111111-aaaa", "--download", "--out", str(tmp_path)]) == 0
    assert [name for name, *_ in c.calls].count("job") == 3
    folder = tmp_path / "11111111-how-bees-make-honey"
    assert (folder / "output.mp4").read_bytes() == CONTENT["output.mp4"]
    assert "ffmpeg not found: skipped storyboard and waveform" in _out(console)


def test_report_builds_storyboard_contact_sheet_and_opens_on_macos(use_client, console, tmp_path, monkeypatch):
    def fake_frames(video, times, out_dir):
        out_dir.mkdir(parents=True, exist_ok=True)
        frames = []
        for i, _t in enumerate(times):
            p = out_dir / f"frame_{i:02d}.png"
            Image.new("RGB", (27, 48), (200, 100, 0)).save(p)
            frames.append(p)
        seen["times"] = times
        return frames

    seen: dict = {}
    opened = []
    monkeypatch.setattr(tui, "extract_frames", fake_frames)
    monkeypatch.setattr(tui, "waveform", lambda video: tui.Text("audio    ▁▂▃"))
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(cli.subprocess, "run", lambda args, check: opened.append(args))
    use_client(FakeClient(job=_job()))
    assert cli.main(["show", "11111111-aaaa", "--out", str(tmp_path), "--open"]) == 0
    folder = tmp_path / "11111111-how-bees-make-honey"
    assert seen["times"] == [1.0, 3.0]  # scene midpoints in seconds
    assert (folder / "contact_sheet.png").exists()
    out = _out(console)
    assert "Storyboard" in out and "1.0s bees" in out and "3.0s honey" in out
    assert "audio    ▁▂▃" in out and f"contact sheet: {folder / 'contact_sheet.png'}" in out
    assert opened == [["open", str(folder / "output.mp4")]]


# ------------------------------------------------------------------ batch


def test_batch_watches_until_done_downloads_successes_and_fails_on_partial(use_client, console, tmp_path, no_ffmpeg):
    topics = tmp_path / "topics.txt"
    topics.write_text("How bees make honey\n\n  Why the sky is blue  \n")
    first = {
        "id": "b1",
        "name": "topics",
        "progress": 0.0,
        "counts": {"succeeded": 0},
        "jobs": [
            _job("aaaaaaaa-1", status="queued", progress=0.0),
            _job("bbbbbbbb-2", status="queued", topic="Why the sky is blue", progress=0.0),
        ],
    }
    done = {
        "id": "b1",
        "name": "topics",
        "progress": 1.0,
        "counts": {"succeeded": 1},
        "jobs": [_job("aaaaaaaa-1"), _job("bbbbbbbb-2", status="failed", topic="Why the sky is blue")],
    }
    c = use_client(FakeClient(create_batch=first, batch=[done]))
    rc = cli.main(["batch", str(topics), "--template", "calm", "--download", "--out", str(tmp_path / "v")])
    assert rc == 1  # one job failed
    assert c.calls[0] == ("create_batch", ("topics", ["How bees make honey", "Why the sky is blue"], "calm"), {})
    assert ("batch", ("b1",), {}) in c.calls
    assert (tmp_path / "v" / "aaaaaaaa-how-bees-make-honey" / "output.mp4").exists()
    assert not (tmp_path / "v" / "bbbbbbbb-why-the-sky-is-blue").exists()  # failed jobs are not downloaded
    out = _out(console)
    assert "created batch b1 with 2 jobs" in out and "1/2 succeeded" in out
    assert f"downloaded to {tmp_path / 'v'}/" in out


def test_batch_all_succeeded_with_explicit_name_returns_zero(use_client, console, tmp_path):
    topics = tmp_path / "list.txt"
    topics.write_text("one topic\n")
    done = {"id": "b2", "name": "named", "progress": 1.0, "counts": {"succeeded": 1}, "jobs": [_job("cccccccc-3")]}
    c = use_client(FakeClient(create_batch=done, batch=[done]))
    assert cli.main(["batch", str(topics), "--name", "named"]) == 0
    assert c.calls[0][1][0] == "named" and c.calls[0][1][2] == "bold"
    assert [name for name, *_ in c.calls] == ["create_batch"]  # already terminal: no polling, no download
    assert "1/1 succeeded" in _out(console)


# ------------------------------------------------------------------ templates / stats / recommend


def test_templates_lists_catalog(use_client, console):
    use_client(
        FakeClient(
            templates=[
                {"id": "bold", "name": "Bold", "description": "Big captions"},
                {"id": "calm", "name": "Calm", "description": "Soft look"},
            ]
        )
    )
    assert cli.main(["templates"]) == 0
    out = _out(console)
    assert "Templates" in out and "Big captions" in out and "calm" in out


def _analytics(daily_created):
    return {
        "window_days": len(daily_created),
        "jobs_total": sum(daily_created),
        "success_rate": 0.75,
        "rendered_seconds": 42,
        "median_turnaround_s": 30,
        "p95_turnaround_s": 90,
        "retries": 1,
        "edits": 2,
        "batch_jobs": 3,
        "daily": [{"date": f"d{i}", "created": n} for i, n in enumerate(daily_created)],
        "by_template": {
            "calm": {"jobs": 1, "succeeded": 1, "rendered_seconds": 12.4},
            "bold": {"jobs": 3, "succeeded": 2, "rendered_seconds": 29.6},
        },
    }


def test_stats_renders_summary_sparkline_and_template_breakdown(use_client, console):
    c = use_client(FakeClient(analytics=_analytics([0, 2, 4])))
    assert cli.main(["stats", "--days", "3"]) == 0
    assert c.calls == [("analytics", (3,), {})]
    out = _out(console)
    assert "Last 3 days" in out and "75%" in out and "42 s" in out and "p95 turnaround" in out
    assert "jobs/day ▁▄▇  (max 4)" in out
    assert out.index("bold") < out.index("calm")  # templates are sorted by name
    assert "30" in out and "12" in out


def test_stats_handles_no_jobs_and_unknown_success_rate(use_client, console):
    data = _analytics([0, 0])
    data["success_rate"] = None
    data["by_template"] = {}
    use_client(FakeClient(analytics=data))
    assert cli.main(["stats"]) == 0
    out = _out(console)
    assert "n/a" in out and "jobs/day ▁▁  (max 0)" in out


def test_recommend_shows_pick_reason_and_evidence(use_client, console):
    rec = {
        "template": "calm",
        "confidence": "low",
        "reason": "only one experiment",
        "scores": {
            "bold": {"win_weight": 0.2, "wins": 0, "tried": 1, "pooled_view_rate": None},
            "calm": {"win_weight": 0.9, "wins": 1, "tried": 0, "pooled_view_rate": 0.125},
        },
    }
    c = use_client(FakeClient(recommendation=rec))
    assert cli.main(["recommend", "--half-life-days", "7"]) == 0
    assert c.calls == [("recommendation", (7.0,), {})]
    out = _out(console)
    assert "Recommended template: calm  (confidence: low)" in out and "only one experiment" in out
    assert out.index("calm", out.index("Evidence")) < out.index("bold", out.index("Evidence"))  # by win weight
    assert "12.5%" in out and "n/a" in out


def test_recommend_without_reason_prints_no_reason_line(use_client, console):
    use_client(FakeClient(recommendation={"template": "bold", "confidence": "high", "reason": None, "scores": {}}))
    assert cli.main(["recommend"]) == 0
    assert "None" not in _out(console)


# ------------------------------------------------------------------ export


def test_export_watches_and_downloads(use_client, console, tmp_path, no_ffmpeg):
    c = use_client(FakeClient(export=_job("eeeeeeee-1", status="queued", progress=0.0), job=[_job("eeeeeeee-1")]))
    assert cli.main(["export", "11111111-aaaa", "--preset", "square", "--out", str(tmp_path)]) == 0
    assert c.calls[0] == ("export", ("11111111-aaaa", "square"), {})
    assert "export job eeeeeeee-1 (square)" in _out(console)
    assert (tmp_path / "eeeeeeee-how-bees-make-honey" / "timeline.json").exists()


def test_export_failure_returns_one(use_client, console):
    failed = _job("eeeeeeee-2", status="failed", error="ffmpeg crashed")
    use_client(FakeClient(export=_job("eeeeeeee-2", status="queued"), job=[failed]))
    assert cli.main(["export", "x", "--preset", "landscape"]) == 1
    assert "export failed: ffmpeg crashed" in _out(console)


def test_export_rejects_unknown_preset():
    with pytest.raises(SystemExit) as exc:
        cli.main(["export", "x", "--preset", "portrait"])
    assert exc.value.code == 2


# ------------------------------------------------------------------ experiments


def _experiment(results):
    return {
        "id": "exp-1",
        "topic": "bees",
        "results": results,
        "variants": [
            {"key": "A", "template": "bold", "job_id": "aaaaaaaa-1111", "status": "succeeded"},
            {"key": "B", "template": "calm", "job_id": "bbbbbbbb-2222", "status": "running"},
        ],
    }


def test_experiment_create_splits_templates(use_client, console):
    c = use_client(
        FakeClient(create_experiment=_experiment({"variants": {}, "winner": None, "reason": "not enough impressions"}))
    )
    assert cli.main(["experiment", "create", "bees", "--templates", "bold,calm"]) == 0
    assert c.calls == [("create_experiment", ("bees", ["bold", "calm"]), {})]
    out = _out(console)
    assert "Experiment exp-1" in out and "aaaaaaaa succeeded" in out and "bbbbbbbb running" in out
    assert "winner: -  (not enough impressions)" in out


def test_experiment_record_passes_numbers_and_shows_winner(use_client, console):
    results = {
        "variants": {
            "A": {"impressions": 1000, "views": 300, "view_rate": 0.3, "avg_watch_s": 12.34},
            "B": {"impressions": 1000, "views": 100, "view_rate": 0.1, "avg_watch_s": None},
        },
        "winner": "A",
        "reason": None,
        "z": 10.5,
        "p": 0.00001,
    }
    c = use_client(FakeClient(record_observation=_experiment(results)))
    argv = [
        "experiment",
        "record",
        "exp-1",
        "--variant",
        "A",
        "--impressions",
        "1000",
        "--views",
        "300",
        "--likes",
        "5",
        "--watch-seconds",
        "3702",
    ]
    assert cli.main(argv) == 0
    assert c.calls == [
        (
            "record_observation",
            ("exp-1",),
            {"variant": "A", "impressions": 1000, "views": 300, "watch_seconds": 3702.0, "likes": 5},
        )
    ]
    out = _out(console)
    assert "30.0%" in out and "12.3" in out and "winner: A  z=10.50 p=0.0000" in out


def test_experiment_show(use_client, console):
    c = use_client(FakeClient(experiment=_experiment({"winner": None})))
    assert cli.main(["experiment", "show", "exp-1"]) == 0
    assert c.calls == [("experiment", ("exp-1",), {})]
    out = _out(console)
    assert "winner: -" in out and "  (" not in out.split("winner:")[1]


# ------------------------------------------------------------------ purge / cancel


def test_purge_requires_typed_confirmation(use_client, console, monkeypatch):
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    c = use_client(FakeClient(purge={"id": "11111111-aaaa", "purged_at": "2026-01-02T00:00:00"}))
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert cli.main(["purge", "11111111-aaaa"]) == 1
    assert c.calls == [] and "not deleted" in _out(console)


def test_purge_confirmed_interactively(use_client, console, monkeypatch):
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    prompts = []
    c = use_client(FakeClient(purge={"id": "11111111-aaaa", "purged_at": "2026-01-02T00:00:00"}))
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "  DELETE ")
    assert cli.main(["purge", "11111111-aaaa"]) == 0
    assert "job 11111111" in prompts[0]
    assert c.calls == [("purge", ("11111111-aaaa",), {})]
    assert "job 11111111: files deleted from the server at 2026-01-02T00:00:00" in _out(console)


def test_purge_yes_skips_the_prompt(use_client, console, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("--yes must not prompt"))
    c = use_client(FakeClient(purge={"id": "22222222-bbbb", "purged_at": "now"}))
    assert cli.main(["purge", "22222222-bbbb", "--yes"]) == 0
    assert c.calls == [("purge", ("22222222-bbbb",), {})]


def test_client_error_from_any_command_exits_one_with_message(use_client, console, capsys):
    use_client(FakeClient(purge=ClientError("HTTP 410: gone")))
    assert cli.main(["purge", "x", "--yes"]) == 1
    assert "error: HTTP 410: gone" in capsys.readouterr().err


# ------------------------------------------------------------------ clips


SRT = """1
00:00:00,000 --> 00:00:10,000
Why do bees dance? Here is the secret nobody tells you about honey.

2
00:00:10,000 --> 00:00:22,000
They share where the flowers are, and the whole hive follows the dancer out.

3
00:00:22,000 --> 00:00:40,000
Then they come back loaded with nectar and the cycle starts again for the colony.
"""


def test_clips_json_mode(console, tmp_path, capsys):
    srt = tmp_path / "talk.srt"
    srt.write_text("﻿" + SRT, encoding="utf-8")  # a BOM must not break parsing
    assert cli.main(["clips", str(srt), "--min", "10", "--max", "40", "--count", "2", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert 1 <= len(printed) <= 2
    first = printed[0]
    assert set(first) == {"start_ms", "end_ms", "score", "text", "reasons", "title", "virality"}
    assert set(first["virality"]) == {"total", "shareability", "hook_strength", "story_quality", "emotional_impact"}
    assert 10_000 <= first["end_ms"] - first["start_ms"] <= 40_000 and isinstance(first["reasons"], list)
    assert "clips" not in _out(console), "--json must not also print the table"


def test_clips_without_json_prints_only_the_table(console, tmp_path, capsys):
    srt = tmp_path / "talk.srt"
    srt.write_text(SRT)
    assert cli.main(["clips", str(srt), "--min", "10", "--max", "40"]) == 0
    assert '"start_ms"' not in capsys.readouterr().out  # no JSON dump without --json
    assert "clips" in _out(console)


# ------------------------------------------------------------------ repurpose


class _Word:
    def __init__(self, text, start_ms, end_ms):
        self.text, self.start_ms, self.end_ms = text, start_ms, end_ms


def _patch_longvideo(monkeypatch, has_audio=True, clips=None):
    calls: dict = {"cut": []}
    monkeypatch.setattr(
        "video_studio.longvideo.probe_media",
        lambda src: {"width": 1920, "height": 1080, "duration_ms": 90_000, "has_audio": has_audio},
    )

    def fake_extract(src, wav):
        calls["wav"] = wav
        return wav

    def fake_cut(src, clip, out, srt_cues=None):
        calls["cut"].append((clip, out, srt_cues))
        return out

    class FakeAligner:
        def __init__(self, model_size):
            calls["model"] = model_size

        def words(self, wav):
            return [
                _Word("Why", 0, 400),
                _Word("bees?", 400, 900),
                _Word("Because", 2000, 2500),
                _Word("honey.", 2500, 3000),
            ]

    monkeypatch.setattr("video_studio.longvideo.extract_audio_wav", fake_extract)
    monkeypatch.setattr("video_studio.longvideo.cut_vertical", fake_cut)
    monkeypatch.setattr("video_studio.align.WhisperAligner", FakeAligner)
    monkeypatch.setattr(
        "video_studio.clips.find_clips",
        lambda segments, mn, mx, count: calls.setdefault("find", (segments, mn, mx, count)) and clips,
    )
    return calls


def test_repurpose_transcribes_and_cuts_each_clip(console, tmp_path, monkeypatch):
    found = [Clip(0, 30_000, 0.9, "Why bees?", ("hook",)), Clip(30_000, 55_000, 0.5, "Because honey.", ())]
    calls = _patch_longvideo(monkeypatch, clips=found)
    out = tmp_path / "clips"
    rc = cli.main(
        [
            "repurpose",
            str(tmp_path / "talk.mp4"),
            "--out",
            str(out),
            "--count",
            "2",
            "--min",
            "15",
            "--max",
            "45",
            "--whisper-model",
            "tiny.en",
        ]
    )
    assert rc == 0
    assert calls["model"] == "tiny.en" and calls["wav"] == out / "audio.wav"
    segments, mn, mx, count = calls["find"]
    assert [s.text for s in segments] == ["Why bees?", "Because honey."] and (mn, mx, count) == (15, 45, 2)
    assert [(c[0], c[1]) for c in calls["cut"]] == [(found[0], out / "clip_01.mp4"), (found[1], out / "clip_02.mp4")]
    cues = calls["cut"][0][2]
    expected = [("Why bees?", 0, 900), ("Because honey.", 2000, 1000)]
    assert [(q.text, q.start_ms, q.duration_ms) for q in cues] == expected
    text = _out(console)
    assert "source: 1920x1080, 90.0 s" in text and "4 words, 2 segments" in text and "0.0-30.0s" in text


def test_repurpose_with_no_clips_returns_one(console, tmp_path, monkeypatch):
    calls = _patch_longvideo(monkeypatch, clips=[])
    assert cli.main(["repurpose", str(tmp_path / "talk.mp4"), "--out", str(tmp_path / "o")]) == 1
    assert calls["cut"] == []


def test_repurpose_refuses_silent_video(console, tmp_path, monkeypatch):
    calls = _patch_longvideo(monkeypatch, has_audio=False)
    assert cli.main(["repurpose", str(tmp_path / "silent.mp4"), "--out", str(tmp_path / "o")]) == 1
    assert "no audio track" in _out(console) and "wav" not in calls


# ------------------------------------------------------------------ youtube


def test_youtube_login_saves_token_under_config_dir(console, tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "YT_DIR", tmp_path / "cfg")

    def fake_login(secrets, token, open_browser):
        seen.update(secrets=secrets, token=token, open=open_browser)

    monkeypatch.setattr("video_studio.youtube.login", fake_login)
    assert cli.main(["youtube", "login", "--client-secrets", str(tmp_path / "secret.json"), "--no-browser"]) == 0
    assert seen == {
        "secrets": tmp_path / "secret.json",
        "token": tmp_path / "cfg" / "youtube_token.json",
        "open": False,
    }
    assert "YouTube connected" in _out(console)


def _patch_publish(monkeypatch, tmp_path, width=1080, height=1920, video_id="vid123"):
    seen: dict = {}
    monkeypatch.setattr(cli, "YT_DIR", tmp_path)

    def fake_load(path):
        seen["token"] = path
        return "CREDS"

    monkeypatch.setattr("video_studio.youtube.load_credentials", fake_load)
    monkeypatch.setattr(
        "video_studio.render.probe",
        lambda video: {"streams": [{"codec_type": "audio"}, {"codec_type": "video", "width": width, "height": height}]},
    )

    def fake_upload(creds, video, body, progress):
        seen.update(creds=creds, video_bytes=Path(video).read_bytes(), body=body)
        progress(0.5)
        progress(1.0)
        return video_id

    monkeypatch.setattr("video_studio.youtube.upload", fake_upload)
    return seen


def test_publish_vertical_short(use_client, console, tmp_path, monkeypatch):
    seen = _patch_publish(monkeypatch, tmp_path)
    use_client(FakeClient(job=[_job()]))
    assert cli.main(["publish", "11111111-aaaa", "--privacy", "unlisted", "--tag", "bees", "--tag", "honey"]) == 0
    assert seen["token"] == tmp_path / "youtube_token.json" and seen["creds"] == "CREDS"
    assert seen["video_bytes"] == CONTENT["output.mp4"]
    snippet = seen["body"]["snippet"]
    assert snippet["title"] == "Honey #Shorts" and snippet["description"] == "How bees make honey"
    assert snippet["tags"] == ["bees", "honey"] and seen["body"]["status"]["privacyStatus"] == "unlisted"
    assert "published as short (unlisted): https://youtube.com/shorts/vid123" in _out(console)


def test_publish_records_the_youtube_video_id(use_client, console, tmp_path, monkeypatch):
    _patch_publish(monkeypatch, tmp_path, video_id="realId_123")
    use_client(FakeClient(job=[_job()]))
    assert cli.main(["publish", "11111111-aaaa"]) == 0
    assert cli.main(["publish", "11111111-aaaa", "--kind", "video"]) == 0
    log = tmp_path / "publications.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["video_id"] for r in rows] == ["realId_123", "realId_123"]
    assert rows[0]["job_id"] == _job()["id"] and rows[0]["kind"] == "short" and rows[1]["kind"] == "video"
    assert rows[0]["url"] == "https://youtube.com/shorts/realId_123" and rows[0]["privacy"] == "private"
    assert rows[0]["uploaded_at"].endswith("+00:00")
    assert log.stat().st_mode & 0o777 == 0o600


def test_publish_landscape_as_regular_video_with_overrides(use_client, console, tmp_path, monkeypatch):
    seen = _patch_publish(monkeypatch, tmp_path, width=1920, height=1080, video_id="abc")
    use_client(FakeClient(job=[_job()]))
    assert cli.main(["publish", "x", "--title", "Custom", "--description", "Desc"]) == 0
    assert seen["body"]["snippet"]["title"] == "Custom" and seen["body"]["snippet"]["tags"] == []
    assert "published as video (private): https://youtu.be/abc" in _out(console)


def test_publish_forced_kind(use_client, console, tmp_path, monkeypatch):
    seen = _patch_publish(monkeypatch, tmp_path)
    use_client(FakeClient(job=[_job()]))
    assert cli.main(["publish", "x", "--kind", "video"]) == 0
    assert "#Shorts" not in seen["body"]["snippet"]["title"]


def test_publish_refuses_unfinished_job(use_client, console, tmp_path, monkeypatch):
    monkeypatch.setattr("video_studio.youtube.load_credentials", lambda path: pytest.fail("must not load creds"))
    use_client(FakeClient(job=[_job(status="running", progress=0.4)]))
    assert cli.main(["publish", "x"]) == 1
    assert "job is running; only succeeded jobs can be published" in _out(console)


def test_publish_error_is_reported_cleanly(use_client, console, tmp_path, monkeypatch, capsys):
    def not_logged_in(path):
        raise PublishError("not logged in: run `video-studio youtube login`")

    monkeypatch.setattr("video_studio.youtube.load_credentials", not_logged_in)
    use_client(FakeClient(job=[_job()]))
    assert cli.main(["publish", "x"]) == 1
    assert "error: not logged in" in capsys.readouterr().err


def test_clips_json_output_is_machine_readable(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_CONSOLE", None)  # the real shared console
    monkeypatch.delenv("VS_CLI_RECORD", raising=False)
    srt = tmp_path / "talk.srt"
    srt.write_text(SRT)
    assert cli.main(["clips", str(srt), "--min", "10", "--max", "40", "--json"]) == 0
    assert isinstance(json.loads(capsys.readouterr().out), list)  # e.g. `video-studio clips x.srt --json | jq`
