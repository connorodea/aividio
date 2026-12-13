"""CLI tests for `video-studio translate|subtitles|dub` (mocked HTTP via Client)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import ClientError

JOB_ID = "11111111-1111-4111-8111-111111111111"
CHILD_ID = "22222222-2222-4222-8222-222222222222"
CHAN_ID = "33333333-3333-4333-8333-333333333333"


class FakeLocalizeClient:
    def __init__(self, responses: dict | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, tuple, dict]] = []

    def _reply(self, name: str, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        val = self.responses.get(name)
        if isinstance(val, Exception):
            raise val
        return val

    def localize_languages(self):
        return self._reply("localize_languages")

    def translate_job_localized(self, job_id, language, **kwargs):
        return self._reply("translate_job_localized", job_id, language, **kwargs)

    def get_glossary(self, channel_id=None, *, include_default=True):
        return self._reply("get_glossary", channel_id=channel_id, include_default=include_default)

    def set_glossary(self, terms, channel_id=None):
        return self._reply("set_glossary", terms, channel_id=channel_id)

    def add_glossary_terms(self, terms, channel_id=None):
        return self._reply("add_glossary_terms", terms, channel_id=channel_id)

    def delete_glossary_term(self, src, channel_id=None):
        return self._reply("delete_glossary_term", src, channel_id=channel_id)

    def validate_subtitles(self, body):
        return self._reply("validate_subtitles", body)

    def validate_job_subtitles(self, job_id, body=None):
        return self._reply("validate_job_subtitles", job_id, body)

    def export_job_subtitles(self, job_id, *, fmt="srt", reflow=False, max_chars_per_line=None):
        return self._reply(
            "export_job_subtitles", job_id, fmt=fmt, reflow=reflow, max_chars_per_line=max_chars_per_line
        )

    def optimize_job_subtitles(self, job_id, body=None):
        return self._reply("optimize_job_subtitles", job_id, body)

    def dub_job(self, job_id, body):
        return self._reply("dub_job", job_id, body)

    def job(self, job_id):
        return self._reply("job", job_id)


@pytest.fixture
def wire(monkeypatch):
    console = Console(width=200, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: console)

    def attach(responses: dict | None = None) -> tuple[FakeLocalizeClient, Console]:
        fake = FakeLocalizeClient(responses)
        monkeypatch.setattr(cli, "_client", lambda: fake)
        return fake, console

    return attach


# ---------- translate ----------


def test_translate_languages_json_and_table(wire, capsys):
    payload = {
        "languages": [
            {"code": "ja", "name": "Japanese", "script": "cjk", "direction": "ltr", "font": "Noto Sans CJK SC"},
            {"code": "ar", "name": "Arabic", "script": "arabic", "direction": "rtl", "font": "VL Noto Sans Arabic"},
        ]
    }
    fake, console = wire({"localize_languages": payload})
    assert cli.main(["translate", "languages", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload

    assert cli.main(["translate", "languages"]) == 0
    out = console.export_text()
    assert "Japanese" in out and "Arabic" in out
    assert len(fake.calls) == 2


def test_translate_job_sends_quality_options_and_json(wire, capsys, tmp_path: Path):
    glossary_file = tmp_path / "terms.json"
    glossary_file.write_text(json.dumps([{"src": "CUDA", "tgt": "CUDA", "note": "Keep"}]), encoding="utf-8")
    fake, _ = wire({"translate_job_localized": {"id": CHILD_ID, "status": "queued"}})

    rc = cli.main(
        [
            "translate",
            "job",
            JOB_ID,
            "--lang",
            "ja",
            "--two-pass",
            "--summarize",
            "--length-fit",
            "--style",
            "concise",
            "--channel",
            CHAN_ID,
            "--glossary",
            str(glossary_file),
            "--json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"id": CHILD_ID, "status": "queued"}
    name, args, kw = fake.calls[0]
    assert name == "translate_job_localized"
    assert args == (JOB_ID, "ja")
    assert kw["two_pass"] is True and kw["summarize"] is True and kw["length_fit"] is True
    assert kw["channel_id"] == CHAN_ID and kw["translation_style"] == "concise"
    assert kw["glossary"] == [{"src": "CUDA", "tgt": "CUDA", "note": "Keep"}]


def test_translate_glossary_crud_no_prompt_with_yes(wire, capsys, monkeypatch, tmp_path: Path):
    monkeypatch.setattr("builtins.input", lambda _p: pytest.fail("must not prompt with --yes"))
    gfile = tmp_path / "g.json"
    gfile.write_text(json.dumps({"terms": [{"src": "K8s", "tgt": "K8s"}]}), encoding="utf-8")
    fake, _ = wire(
        {
            "get_glossary": {"scope": "tenant", "terms": [{"src": "K8s", "tgt": "K8s", "note": ""}]},
            "add_glossary_terms": {"scope": "tenant", "terms": [{"src": "K8s", "tgt": "K8s", "note": "short"}]},
            "set_glossary": {"scope": f"channel:{CHAN_ID}", "terms": [{"src": "K8s", "tgt": "K8s", "note": ""}]},
            "delete_glossary_term": {"deleted": "K8s", "terms": []},
        }
    )

    assert cli.main(["translate", "glossary", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["terms"][0]["src"] == "K8s"

    assert cli.main(["translate", "glossary", "add", "--src", "K8s", "--tgt", "K8s", "--note", "short", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["terms"][0]["note"] == "short"

    assert cli.main(["translate", "glossary", "set", str(gfile), "--channel", CHAN_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == f"channel:{CHAN_ID}"

    assert cli.main(["translate", "glossary", "remove", "K8s", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] == "K8s"
    assert [c[0] for c in fake.calls] == ["get_glossary", "add_glossary_terms", "set_glossary", "delete_glossary_term"]


# ---------- subtitles ----------


def test_subtitles_validate_job_and_file(wire, capsys, tmp_path: Path):
    srt_file = tmp_path / "sample.srt"
    srt_file.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello world\n", encoding="utf-8")
    fail_report = {
        "ok": False,
        "total_cues": 1,
        "error_count": 1,
        "warning_count": 0,
        "violations": [{"cue_index": 0, "severity": "error", "code": "LINE_TOO_LONG", "message": "too long"}],
    }
    ok_report = {"ok": True, "total_cues": 1, "error_count": 0, "warning_count": 0, "violations": []}
    fake, _ = wire({"validate_job_subtitles": fail_report, "validate_subtitles": ok_report})

    assert cli.main(["subtitles", "validate", JOB_ID, "--strict", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    assert cli.main(["subtitles", "validate", "--file", str(srt_file), "--lang", "en", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert fake.calls[1][0] == "validate_subtitles"
    assert fake.calls[1][1][0]["format"] == "srt"


def test_subtitles_export_and_optimize(wire, capsys, tmp_path: Path):
    out_ass = tmp_path / "out.ass"
    export_resp = {
        "job_id": JOB_ID,
        "format": "ass",
        "language": "ja",
        "cue_count": 2,
        "content": "[Script Info]\n",
        "report": {"ok": True, "error_count": 0},
    }
    opt_resp = {
        "job_id": JOB_ID,
        "format": "srt",
        "language": "en",
        "cues": [{"text": "Hello", "start_ms": 0, "duration_ms": 1500}],
        "content": "1\n00:00:00,000 --> 00:00:01,500\nHello\n",
        "report": {"ok": True, "error_count": 0},
    }
    fake, _ = wire({"export_job_subtitles": export_resp, "optimize_job_subtitles": opt_resp})

    assert (
        cli.main(["subtitles", "export", JOB_ID, "--format", "ass", "--reflow", "--out", str(out_ass), "--json"]) == 0
    )
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["written_to"] == str(out_ass)
    assert out_ass.read_text(encoding="utf-8") == "[Script Info]\n"

    assert cli.main(["subtitles", "optimize", JOB_ID, "--llm-split", "--max-chars", "38", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["cues"][0]["text"] == "Hello"
    assert fake.calls[1][1][1]["llm_split"] is True and fake.calls[1][1][1]["max_chars_per_line"] == 38


# ---------- dub ----------


def test_dub_create_with_consent_and_status(wire, capsys):
    fake, _ = wire(
        {
            "dub_job": {"id": CHILD_ID, "status": "queued"},
            "job": {"id": CHILD_ID, "status": "succeeded", "detail": "done"},
            "localize_languages": {
                "languages": [
                    {"code": "es", "name": "Spanish", "script": "latin", "direction": "ltr", "font": "DejaVu Sans"}
                ]
            },
        }
    )

    # voice-match without consent fails before HTTP call
    rc_bad = cli.main(["dub", "create", JOB_ID, "--lang", "es", "--voice-match", "--json"])
    assert rc_bad == 1
    assert "consent" in capsys.readouterr().err
    assert fake.calls == []

    # voice-match with consent succeeds
    rc_ok = cli.main(
        [
            "dub",
            "create",
            JOB_ID,
            "--lang",
            "es",
            "--background",
            "duck",
            "--voice-match",
            "--consent-speaker",
            "Jane Doe",
            "--consent-rights-holder",
            "Jane Doe",
            "--consent-statement",
            "I authorize voice matching for Spanish dubbing.",
            "--json",
        ]
    )
    assert rc_ok == 0
    assert json.loads(capsys.readouterr().out) == {"id": CHILD_ID, "status": "queued"}
    dub_body = fake.calls[0][1][1]
    assert dub_body["voice_match"] is True
    assert dub_body["consent_attestation"]["attested"] is True
    assert dub_body["consent_attestation"]["speaker_name"] == "Jane Doe"

    assert cli.main(["dub", "status", CHILD_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"

    assert cli.main(["dub", "languages", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["languages"][0]["code"] == "es"


def test_http_errors_exit_nonzero(wire, capsys):
    from video_studio import cli_output

    wire(
        {
            "localize_languages": ClientError("server unavailable", status=503),
            "dub_job": ClientError("only succeeded jobs can be dubbed", status=409),
        }
    )
    assert cli.main(["translate", "languages", "--json"]) == cli_output.EXIT_SERVER
    assert "server unavailable" in capsys.readouterr().err

    assert cli.main(["dub", "create", JOB_ID, "--lang", "fr", "--json"]) == cli_output.EXIT_CONFLICT
    assert "only succeeded jobs can be dubbed" in capsys.readouterr().err
