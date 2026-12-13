"""CLI tests for every `video-studio film` command (mocked HTTP client, --json single-doc check, errors)."""

import json

import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import ClientError

FILM_ID = "22222222-2222-4222-8222-222222222222"
GATE_ID = "33333333-3333-4333-8333-333333333333"
JOB_OK = {"id": "44444444-4444-4444-8444-444444444444", "status": "succeeded", "result": {"ok": True}, "error": None}
FILM = {
    "id": FILM_ID,
    "title": "THE LANTERN",
    "status": "awaiting_approval",
    "revision": 1,
    "style_id": "ink_wash",
    "scenes": [
        {
            "id": "sc1",
            "duration_s": 4.0,
            "kind": "calm",
            "narrator_text": "Day one.",
            "sfx": ["whoosh"],
            "visual": "Lantern",
        }
    ],
}
GATE = {
    "id": GATE_ID,
    "shot_id": "shot_1",
    "film_id": FILM_ID,
    "status": "approved",
    "width": 1920,
    "height": 1080,
    "reused_preview": False,
}


class FakeFilmClient:
    def __init__(self, **replies):
        self.replies = replies
        self.calls: list[tuple[str, tuple, dict]] = []

    def _call(self, _method, *args, default=None, **kwargs):
        self.calls.append((_method, args, kwargs))
        val = self.replies.get(_method, default)
        if isinstance(val, Exception):
            raise val
        return val

    def film_styles(self):
        return self._call(
            "film_styles",
            default=[
                {"id": "pixel_art", "name": "Pixel Art", "renderer": "graphics.render", "description": "Crisp pixels"}
            ],
        )

    def film_style_test(self, styles, **kw):
        return self._call("film_style_test", styles, default=JOB_OK, **kw)

    def film_ideas(self, **kw):
        return self._call(
            "film_ideas",
            default={
                **JOB_OK,
                "result": {
                    "ideas": [
                        {"index": 1, "title": "A", "summary": "S", "true_story": True, "fact_check_required": True}
                    ]
                },
            },
            **kw,
        )

    def films(self, **kw):
        return self._call("films", default=[FILM], **kw)

    def film(self, fid):
        return self._call("film", fid, default=FILM)

    def film_plan(self, idea, **kw):
        return self._call("film_plan", idea, default={"film_id": FILM_ID, "film": FILM, "job": JOB_OK}, **kw)

    def film_approve(self, fid):
        return self._call("film_approve", fid, default={**FILM, "status": "approved"})

    def film_revise(self, fid, notes):
        return self._call("film_revise", fid, notes, default={"film_id": FILM_ID, "film": FILM, "job": JOB_OK})

    def film_render(self, fid, **kw):
        return self._call("film_render", fid, default={"film_id": FILM_ID, "film": FILM, "job": JOB_OK}, **kw)

    def film_fix(self, fid, notes, **kw):
        return self._call("film_fix", fid, notes, default={"film_id": FILM_ID, "film": FILM, "job": JOB_OK}, **kw)

    def film_export(self, fid, **kw):
        return self._call("film_export", fid, default={"film_id": FILM_ID, "film": FILM, "job": JOB_OK}, **kw)

    def film_thumbnails(self, fid, **kw):
        return self._call(
            "film_thumbnails",
            fid,
            default={
                "film_id": FILM_ID,
                "film": FILM,
                "job": {
                    **JOB_OK,
                    "result": {
                        "thumbnails": [
                            {"index": 1, "file": "thumbnail-1.png", "width": 1280, "height": 720, "text": "DAY 1"}
                        ]
                    },
                },
            },
            **kw,
        )

    def film_titles(self, fid):
        return self._call(
            "film_titles",
            fid,
            default={
                "film_id": FILM_ID,
                "film": FILM,
                "job": {**JOB_OK, "result": {"titles": ["T1", "T2", "T3", "T4", "T5"]}},
            },
        )

    def film_shot_preview(self, **kw):
        return self._call("film_shot_preview", default={**JOB_OK, "result": {"frame_gate": GATE}}, **kw)

    def film_shot_gate(self, gid):
        return self._call("film_shot_gate", gid, default=GATE)

    def film_shot_approve(self, gid, **kw):
        return self._call("film_shot_approve", gid, default=GATE, **kw)

    def film_shot_reject(self, gid, **kw):
        return self._call("film_shot_reject", gid, default={**GATE, "status": "rejected"}, **kw)

    def film_shot_render(self, gid, **kw):
        return self._call("film_shot_render", gid, default=JOB_OK, **kw)

    def wait_for_job(self, jid, **kw):
        return self._call("wait_for_job", jid, default=JOB_OK, **kw)


@pytest.fixture
def mount(monkeypatch):
    c = Console(width=200, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: c)

    def _mount(**replies):
        fake = FakeFilmClient(**replies)
        monkeypatch.setattr(cli, "_client", lambda: fake)
        return fake, c

    return _mount


def test_film_styles_and_style_test(mount, capsys):
    fake, _ = mount()
    assert cli.main(["film", "styles", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "pixel_art"

    assert cli.main(["film", "style-test", "pixel_art", "chalkboard", "--duration", "10", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    assert fake.calls[-1][0] == "film_style_test"
    assert fake.calls[-1][1] == (["pixel_art", "chalkboard"],)


def test_film_ideas_with_reference_image(mount, tmp_path, capsys):
    img = tmp_path / "channel.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    fake, _ = mount()
    assert cli.main(["film", "ideas", "--reference", str(img), "--topic", "habits", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"]["ideas"][0]["fact_check_required"] is True
    assert fake.calls[-1][2]["reference_image_b64"] is not None

    # Missing reference image returns non-zero
    assert cli.main(["film", "ideas", "--reference", str(tmp_path / "missing.png")]) == 1
    assert "not found" in capsys.readouterr().err


def test_film_lifecycle_commands_json_and_errors(mount, capsys):
    fake, _ = mount()
    for argv, expected_call in (
        (["film", "list", "--json"], "films"),
        (["film", "show", FILM_ID, "--json"], "film"),
        (["film", "plan", "A quiet lantern story", "--style", "ink_wash", "--json"], "film_plan"),
        (["film", "approve", FILM_ID, "--json"], "film_approve"),
        (["film", "revise", FILM_ID, "Faster opening", "--json"], "film_revise"),
        (["film", "render", FILM_ID, "--skip-frame-gate", "--json"], "film_render"),
        (["film", "fix", FILM_ID, "Brighter lamp", "--json"], "film_fix"),
        (["film", "export", FILM_ID, "--json"], "film_export"),
        (["film", "thumbnails", FILM_ID, "--json"], "film_thumbnails"),
        (["film", "titles", FILM_ID, "--json"], "film_titles"),
    ):
        assert cli.main(argv) == 0, argv
        parsed = json.loads(capsys.readouterr().out)
        assert parsed is not None
        assert fake.calls[-1][0] == expected_call

    # Shot reference-frame gate commands
    for argv, expected_call in (
        (["film", "shot", "preview", "--film", FILM_ID, "--shot-id", "s1", "--json"], "film_shot_preview"),
        (["film", "shot", "show", GATE_ID, "--json"], "film_shot_gate"),
        (["film", "shot", "approve", GATE_ID, "--notes", "ok", "--json"], "film_shot_approve"),
        (["film", "shot", "reject", GATE_ID, "--notes", "dark", "--json"], "film_shot_reject"),
        (["film", "shot", "render", GATE_ID, "--skip-frame-gate", "--json"], "film_shot_render"),
    ):
        assert cli.main(argv) == 0, argv
        parsed = json.loads(capsys.readouterr().out)
        assert parsed is not None
        assert fake.calls[-1][0] == expected_call

    # Error propagation -> semantic conflict exit code
    from video_studio import cli_output

    mount(film_render=ClientError("HTTP 409: film plan is awaiting_approval", status=409))
    assert cli.main(["film", "render", FILM_ID, "--json"]) == cli_output.EXIT_CONFLICT
    assert "409" in capsys.readouterr().err
