"""CLI tests for `video-studio researched-scripts generate|rubric|list|show|render|delete` (VS-15-004).

Verifies every subcommand over a mocked HTTP `Client` (no DB shortcuts), `--json` single-document
stdout purity, Whop-style `--help`, non-TTY / `--yes` non-prompting behavior, and non-zero exit
codes on HTTP errors or `--strict` verification/rubric failures.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_http_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


def _assert_single_json(stdout: str):
    assert "\x1b[" not in stdout
    text = stdout.strip()
    doc, end = json.JSONDecoder().raw_decode(text)
    assert not text[end:].strip()
    return doc


def test_researched_scripts_cli_whop_help(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["researched-scripts", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio researched-scripts" in out
    for sub in ("generate", "rubric", "list", "show", "render", "delete"):
        assert sub in out


def test_researched_scripts_cli_all_subcommands_json_and_human(monkeypatch, capsys, tmp_path: Path, console):  # noqa: F811
    run_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    calls: list[tuple[str, str, dict | None]] = []

    run_detail = {
        "id": run_id,
        "topic": "Why loss aversion shapes everyday choices",
        "domain": "general",
        "status": "passed",
        "title": "Why Losses Stick",
        "error": None,
        "claims_count": 3,
        "sources_count": 3,
        "rubric_score": 9.3,
        "job_id": None,
        "created_at": "2026-12-13T12:00:00Z",
        "updated_at": "2026-12-13T12:00:00Z",
        "outline": {"chapters": [{"id": "ch1", "title": "Hook", "role": "hook", "purpose": "Open question"}]},
        "fact_sheet": {"domain": "general", "claims": [], "sources": {}},
        "script": {"title": "Why Losses Stick", "sentences": []},
        "verification": {"passed": True},
        "citations": [
            {
                "claim_id": "C1",
                "claim_text": "Losses feel 2 times stronger than gains.",
                "study": "Prospect Theory",
                "author": "Kahneman & Tversky",
                "year": 1979,
                "effect": "loss aversion",
                "evidence_level": "empirical_study",
                "sources": [],
            }
        ],
        "rubric": {
            "passed": True,
            "overall_score": 9.3,
            "threshold": 7.0,
            "dimensions": {"named_study_placement": 9.5},
            "chapters": [
                {
                    "chapter_id": "ch1",
                    "present": True,
                    "follows_outline_purpose": True,
                    "expects_named_effect_or_study": True,
                    "has_named_effect_or_study": True,
                    "named_effects_or_studies": ["loss aversion"],
                    "attribution_complete": True,
                    "score": 9.5,
                    "note": "ok",
                }
            ],
            "problems": [],
            "feedback": "",
            "judge_used": True,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/v1/researched-scripts/generate":
            return httpx.Response(201, json=run_detail)
        if request.method == "POST" and request.url.path == "/v1/researched-scripts/rubric":
            return httpx.Response(200, json=run_detail["rubric"])
        if request.method == "GET" and request.url.path == "/v1/researched-scripts":
            return httpx.Response(200, json=[{k: run_detail[k] for k in list(run_detail)[:12]}])
        if request.method == "GET" and request.url.path == f"/v1/researched-scripts/{run_id}":
            return httpx.Response(200, json=run_detail)
        if request.method == "POST" and request.url.path == f"/v1/researched-scripts/{run_id}/render":
            return httpx.Response(202, json={"id": job_id, "status": "queued", "template": body["template"]})
        if request.method == "DELETE" and request.url.path == f"/v1/researched-scripts/{run_id}":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "not found"})

    client_obj, http = _mock_http_client(handler)
    monkeypatch.setattr(cli, "_client", lambda: client_obj)

    outline_file = tmp_path / "outline.json"
    outline_file.write_text(
        json.dumps(
            {
                "chapters": [
                    {
                        "id": "ch1",
                        "title": "Loss Aversion",
                        "role": "study",
                        "purpose": "Explain loss aversion",
                        "expects_named_effect_or_study": True,
                    }
                ]
            }
        )
    )

    try:
        # generate --json
        rc = cli.main(
            [
                "researched-scripts",
                "generate",
                "Why loss aversion shapes everyday choices",
                "--outline-file",
                str(outline_file),
                "--source-id",
                "web-1",
                "--strict",
                "--json",
            ]
        )
        assert rc == 0
        cap = capsys.readouterr()
        assert cap.err == ""
        gen = _assert_single_json(cap.out)
        assert gen["id"] == run_id and gen["citations"][0]["author"] == "Kahneman & Tversky"
        assert calls[-1][2]["source_ids"] == ["web-1"] and calls[-1][2]["strict"] is True

        # rubric --json
        rc = cli.main(["researched-scripts", "rubric", "--run-id", run_id, "--strict", "--json"])
        assert rc == 0
        rub = _assert_single_json(capsys.readouterr().out)
        assert rub["passed"] is True and rub["overall_score"] == 9.3

        # list --json
        rc = cli.main(["researched-scripts", "list", "--domain", "general", "--status", "passed", "--json"])
        assert rc == 0
        rows = _assert_single_json(capsys.readouterr().out)
        assert len(rows) == 1 and rows[0]["id"] == run_id

        # show --json and human
        rc = cli.main(["researched-scripts", "show", run_id, "--json"])
        assert rc == 0
        assert _assert_single_json(capsys.readouterr().out)["id"] == run_id
        assert cli.main(["researched-scripts", "show", run_id]) == 0
        capsys.readouterr()

        # render --json
        rc = cli.main(["researched-scripts", "render", run_id, "--template", "bold", "--visuals", "stock", "--json"])
        assert rc == 0
        job = _assert_single_json(capsys.readouterr().out)
        assert job["id"] == job_id and job["status"] == "queued"

        # delete --yes --json (never prompts)
        rc = cli.main(["researched-scripts", "delete", run_id, "--yes", "--json"])
        assert rc == 0
        assert _assert_single_json(capsys.readouterr().out)["deleted"] is True
    finally:
        http.close()


def test_researched_scripts_cli_errors_return_nonzero(monkeypatch, capsys, console):  # noqa: F811
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/researched-scripts/generate":
            return httpx.Response(422, json={"detail": "Research guardrails blocked this video after one rewrite"})
        return httpx.Response(404, json={"detail": "researched script run not found"})

    client_obj, http = _mock_http_client(handler)
    monkeypatch.setattr(cli, "_client", lambda: client_obj)
    try:
        rc = cli.main(["researched-scripts", "generate", "Bad topic", "--strict", "--json"])
        assert rc != 0
        cap = capsys.readouterr()
        assert cap.out == ""
        err_doc = _assert_single_json(cap.err)
        assert "after one rewrite" in err_doc["error"]["message"]

        rc2 = cli.main(["researched-scripts", "show", str(uuid.uuid4()), "--json"])
        assert rc2 == cli_output.EXIT_NOT_FOUND
        capsys.readouterr()

        # Missing required rubric args fails cleanly without calling HTTP.
        rc3 = cli.main(["researched-scripts", "rubric", "--json"])
        assert rc3 == cli_output.EXIT_VALIDATION
        capsys.readouterr()
    finally:
        http.close()
