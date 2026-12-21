"""CLI tests for `video-studio music-videos` (VS-10-010)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from video_studio import cli, cli_output
from video_studio.client import Client

MV_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
AUDIO_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
IMG_ID_1 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
IMG_ID_2 = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
JOB_ID = "11111111-1111-4111-8111-111111111111"


def _sample_mv(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": MV_ID,
        "title": "Neon Pulse",
        "audio_source_kind": "media_library",
        "audio_media_id": AUDIO_ID,
        "licensed_track_id": None,
        "audio_provenance": {"source": "tenant-media-library", "license": "customer-owned"},
        "beat_analysis": {
            "engine": "librosa",
            "license": "ISC",
            "librosa_version": "1.0.1",
            "duration_s": 4.0,
            "sample_rate": 22050,
            "tempo_bpm": 120.0,
            "beat_count": 7,
            "beat_times": [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5],
            "onset_strength_mean": 0.25,
            "onset_strength_max": 1.0,
            "sections": [{"index": 0, "start_s": 0.0, "end_s": 4.0, "duration_s": 4.0, "mean_energy": 0.5}],
        },
        "beat_cuts": [
            {
                "index": 0,
                "start_frame": 0,
                "end_frame": 15,
                "start_ms": 0,
                "end_ms": 500,
                "duration_ms": 500,
                "beat_time_s": None,
                "beat_delta_frames": None,
                "beat_delta_ms": None,
                "scene_media_id": IMG_ID_1,
                "motion": "zoom_in",
                "transition": "none",
            },
            {
                "index": 1,
                "start_frame": 15,
                "end_frame": 30,
                "start_ms": 500,
                "end_ms": 1000,
                "duration_ms": 500,
                "beat_time_s": 0.5,
                "beat_delta_frames": 0.0,
                "beat_delta_ms": 0.0,
                "scene_media_id": IMG_ID_2,
                "motion": "zoom_out",
                "transition": "none",
            },
        ],
        "alignment": {
            "fps": 30,
            "frame_duration_ms": 33.333,
            "beat_count": 7,
            "cut_count": 2,
            "interior_cut_count": 1,
            "max_error_frames": 0.0,
            "max_error_ms": 0.0,
            "within_one_frame": True,
        },
        "lyrics": {
            "synced": True,
            "timing_source": "asr",
            "language": "en",
            "word_count": 2,
            "cue_count": 1,
            "words": [
                {"text": "Rise", "start_ms": 200, "end_ms": 450},
                {"text": "up", "start_ms": 460, "end_ms": 700},
            ],
            "cues": [
                {
                    "index": 0,
                    "text": "Rise up",
                    "start_ms": 200,
                    "end_ms": 700,
                    "duration_ms": 500,
                    "words": [
                        {"text": "Rise", "start_ms": 200, "end_ms": 450},
                        {"text": "up", "start_ms": 460, "end_ms": 700},
                    ],
                }
            ],
        },
        "options": {"fps": 30, "cut_every_n_beats": 1, "caption_style": "sweep"},
        "job_id": None,
        "created_at": "2026-12-13T00:00:00Z",
        "updated_at": "2026-12-13T00:00:00Z",
    }
    base.update(overrides)
    return base


def _install_mock_http(monkeypatch, handler):
    import contextlib

    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")
    transport = httpx.MockTransport(handler)
    real_init = Client.__init__

    def _patched_init(self, cfg, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    @contextlib.contextmanager
    def _patched_stream(method: str, url: str, **kwargs):
        with httpx.Client(transport=transport) as c, c.stream(method, url, **kwargs) as resp:
            yield resp

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setattr(httpx, "stream", _patched_stream)


def test_music_videos_capabilities_json(monkeypatch, capsys):
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        return httpx.Response(
            200,
            json={
                "beat_detection": {"engine": "librosa", "license": "ISC", "available": True, "version": "1.0.1"},
                "lyric_asr": {"engine": "faster-whisper", "available": True, "model": "base"},
                "audio_sources": ["media_library", "licensed_track"],
                "licensed_tracks": [],
            },
        )

    _install_mock_http(monkeypatch, handler)
    rc = cli.main(["music-videos", "capabilities", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    doc = json.loads(out)
    assert doc["beat_detection"]["engine"] == "librosa"
    assert doc["beat_detection"]["license"] == "ISC"
    assert seen == [("GET", "/v1/music-videos/capabilities")]


def test_music_videos_create_list_show_update_analyze_sync_beats_lyrics(monkeypatch, tmp_path, capsys):
    requests_log: list[tuple[str, str, Any]] = []
    mv = _sample_mv()

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else None
        requests_log.append((req.method, str(req.url.raw_path.decode()), body))
        if req.method == "POST" and req.url.path == "/v1/music-videos":
            return httpx.Response(201, json=mv)
        if req.method == "GET" and req.url.path == "/v1/music-videos":
            return httpx.Response(200, json=[mv])
        if req.method == "GET" and req.url.path == f"/v1/music-videos/{MV_ID}":
            return httpx.Response(200, json=mv)
        if req.method == "PATCH" and req.url.path == f"/v1/music-videos/{MV_ID}":
            return httpx.Response(200, json=_sample_mv(title="Neon Pulse v2"))
        if req.method == "POST" and req.url.path == f"/v1/music-videos/{MV_ID}/analyze":
            return httpx.Response(200, json=mv)
        if req.method == "POST" and req.url.path == f"/v1/music-videos/{MV_ID}/sync-lyrics":
            return httpx.Response(200, json=mv)
        if req.method == "GET" and req.url.path == f"/v1/music-videos/{MV_ID}/beats":
            return httpx.Response(
                200,
                json={
                    "music_video_id": MV_ID,
                    "beat_analysis": mv["beat_analysis"],
                    "beat_cuts": mv["beat_cuts"],
                    "alignment": mv["alignment"],
                },
            )
        if req.method == "GET" and req.url.path == f"/v1/music-videos/{MV_ID}/lyrics":
            fmt = req.url.params.get("format", "json")
            if fmt == "srt":
                return httpx.Response(200, text="1\n00:00:00,200 --> 00:00:00,700\nRise up\n")
            if fmt == "vtt":
                return httpx.Response(200, text="WEBVTT\n\n00:00:00.200 --> 00:00:00.700\nRise up\n")
            return httpx.Response(200, json=mv["lyrics"])
        raise AssertionError(f"unexpected request {req.method} {req.url}")

    _install_mock_http(monkeypatch, handler)

    # create
    rc = cli.main(
        [
            "music-videos",
            "create",
            "Neon Pulse",
            "--audio-media-id",
            AUDIO_ID,
            "--scene-media-id",
            IMG_ID_1,
            "--scene-media-id",
            IMG_ID_2,
            "--cut-every-n-beats",
            "2",
            "--caption-style",
            "sweep",
            "--sync-lyrics",
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["id"] == MV_ID
    assert requests_log[-1][2]["scene_media_ids"] == [IMG_ID_1, IMG_ID_2]
    assert requests_log[-1][2]["sync_lyrics"] is True

    # list
    assert cli.main(["music-videos", "list", "--limit", "10", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1

    # show
    assert cli.main(["music-videos", "show", MV_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "Neon Pulse"

    # update
    assert (
        cli.main(["music-videos", "update", MV_ID, "--title", "Neon Pulse v2", "--cut-every-n-beats", "4", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["title"] == "Neon Pulse v2"

    # analyze
    assert cli.main(["music-videos", "analyze", MV_ID, "--fps", "30", "--cut-every-n-beats", "2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["beat_analysis"]["tempo_bpm"] == 120.0

    # sync-lyrics
    assert cli.main(["music-videos", "sync-lyrics", MV_ID, "--language", "en", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["lyrics"]["word_count"] == 2

    # beats
    assert cli.main(["music-videos", "beats", MV_ID, "--json"]) == 0
    beats_doc = json.loads(capsys.readouterr().out)
    assert beats_doc["alignment"]["within_one_frame"] is True

    # lyrics json
    assert cli.main(["music-videos", "lyrics", MV_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["cue_count"] == 1

    # lyrics srt to file
    srt_file = tmp_path / "lyrics.srt"
    assert cli.main(["music-videos", "lyrics", MV_ID, "--export-format", "srt", "-o", str(srt_file), "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["format"] == "srt"
    assert "Rise up" in srt_file.read_text(encoding="utf-8")

    # lyrics vtt to stdout json
    assert cli.main(["music-videos", "lyrics", MV_ID, "--export-format", "vtt", "--json"]) == 0
    vtt_doc = json.loads(capsys.readouterr().out)
    assert "WEBVTT" in vtt_doc["content"]


def test_music_videos_render_wait_download_and_delete(monkeypatch, tmp_path, capsys):
    seen_idem: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"/v1/music-videos/{MV_ID}/render":
            seen_idem.append(req.headers.get("Idempotency-Key"))
            return httpx.Response(202, json={"id": JOB_ID, "status": "queued"})
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JOB_ID}":
            return httpx.Response(200, json={"id": JOB_ID, "status": "succeeded", "result": {"duration_ms": 4000}})
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JOB_ID}/files":
            return httpx.Response(
                200,
                json={"expires_in": 900, "files": {"output.mp4": "https://api.example/v1/media/tok1"}},
            )
        if req.method == "GET" and req.url.path == "/v1/media/tok1":
            return httpx.Response(200, content=b"fake-mp4-bytes")
        if req.method == "DELETE" and req.url.path == f"/v1/music-videos/{MV_ID}":
            return httpx.Response(204)
        raise AssertionError(f"unexpected request {req.method} {req.url}")

    _install_mock_http(monkeypatch, handler)
    monkeypatch.setattr(
        Client,
        "wait_for_job",
        lambda self, _jid, **_kw: {"id": JOB_ID, "status": "succeeded", "result": {"duration_ms": 4000}},
    )

    dl_dir = tmp_path / "out"
    rc = cli.main(
        [
            "music-videos",
            "render",
            MV_ID,
            "--caption-style",
            "pop",
            "--resync-lyrics",
            "--idempotency-key",
            "mv-idem-1",
            "--wait",
            "--download",
            str(dl_dir),
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["id"] == JOB_ID
    assert seen_idem == ["mv-idem-1"]
    assert Path(doc["downloaded"]["output.mp4"]).read_bytes() == b"fake-mp4-bytes"

    rc = cli.main(["music-videos", "delete", MV_ID, "--yes", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "id": MV_ID}


def test_music_videos_validation_and_http_errors_exit_nonzero(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == f"/v1/music-videos/{MV_ID}":
            return httpx.Response(
                404,
                json={"detail": "music video not found", "error": {"code": "not_found", "message": "not found"}},
            )
        return httpx.Response(422, json={"detail": "validation error"})

    _install_mock_http(monkeypatch, handler)

    # Missing audio source
    rc = cli.main(["music-videos", "create", "No Audio", "--json"])
    assert rc != 0
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "validation_error"

    # Both audio sources supplied
    rc = cli.main(
        ["music-videos", "create", "Both Audio", "--audio-media-id", AUDIO_ID, "--licensed-track-id", "t1", "--json"]
    )
    assert rc != 0

    # Empty update
    rc = cli.main(["music-videos", "update", MV_ID, "--json"])
    assert rc != 0

    # 404 returns EXIT_NOT_FOUND
    rc = cli.main(["music-videos", "show", MV_ID, "--json"])
    assert rc == cli_output.EXIT_NOT_FOUND
