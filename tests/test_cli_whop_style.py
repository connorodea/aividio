"""Tests for Whop-style CLI formatting, interactive clack-style rails, `--format table|json|jsonl`,
structured JSON errors (`code`, `message`, `retryable`, `category`, `exitCode` + `status`, `request_id`),
and `--llms` / `--llms-full` machine manifests."""

# ruff: noqa: F811

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import FakeClient, console, no_ffmpeg, use_client  # noqa: F401
from video_studio import __version__, cli, cli_catalog, cli_output, cli_rails, cli_style
from video_studio.client import Client, ClientConfig, ClientError

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class FakeTTY(io.StringIO):
    """In-memory stream that reports itself as an interactive TTY."""

    def isatty(self) -> bool:
        return True


def _capture_help(argv: list[str], capsys, monkeypatch) -> str:
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert not ANSI_RE.search(captured.out), "NO_COLOR help must not contain ANSI escapes"
    return captured.out


# ------------------------------------------------------------------ 1. Help snapshots & section coverage


def test_root_help_snapshot_whop_style(capsys, monkeypatch):
    out = _capture_help(["--help"], capsys, monkeypatch)
    lines = out.splitlines()

    # Header and usage match Whop CLI layout
    assert lines[0] == f"video-studio {__version__} — {cli_style.CLI_TAGLINE}"
    assert lines[1] == ""
    assert lines[2] == "Usage: video-studio <command>"

    # Every uppercase section heading appears in declared order
    positions = []
    for section in cli_style.SECTIONS:
        assert f"\n{section}\n" in out, f"missing section {section!r} in root help"
        positions.append(out.index(f"\n{section}\n"))
    assert positions == sorted(positions), "sections must appear in canonical order"

    # Global alignment: command descriptions start at the same column across sections
    desc_cols: set[int] = set()
    for cmd in ("login", "make", "caption", "jobs", "studio", "ask", "assets", "publish", "account", "desktop"):
        row = next(line for line in lines if line.startswith(f"  {cmd} "))
        m = re.match(r"^  [a-z0-9-]+(\s+)(.+)$", row)
        assert m is not None, row
        desc_cols.add(m.start(2))
    assert len(desc_cols) == 1, f"descriptions misaligned across sections: {desc_cols}"

    # Global Options & epilog present
    assert "\nGlobal Options:\n" in out
    assert "--format <table|json|jsonl>" in out
    assert "--llms, --llms-full" in out
    assert 'video-studio "make a 60 second video' in out


def test_group_help_snapshot_whop_style(capsys, monkeypatch):
    out = _capture_help(["keys", "--help"], capsys, monkeypatch)
    expected_prefix = "\n".join(
        [
            "video-studio keys — List, create, revoke or rotate this tenant's API keys",
            "",
            "Usage: video-studio keys <command>",
            "",
            "Commands:",
            "  create  Create a key and print it once (not saved)",
            "  list    Every key: id, created, active or revoked, and which one is in use",
            "  revoke  Revoke a key by id; calls made with it fail at once",
            "  rotate  Create a new key, save it to the CLI config, then revoke the old one",
            "",
            "Global Options:",
        ]
    )
    assert out.startswith(expected_prefix), out
    assert "--format <table|json|jsonl>" in out
    assert "--llms, --llms-full" in out


def test_command_help_snapshot_whop_style_choices_and_examples(capsys, monkeypatch):
    out = _capture_help(["publish", "--help"], capsys, monkeypatch)
    expected_prefix = "\n".join(
        [
            "video-studio publish — Upload a finished video to YouTube (Short or regular video)",
            "",
            "Usage: video-studio publish <job-id> [options]",
            "",
            "Arguments:",
            "  job-id",
            "",
            "Options:",
            "  --privacy <private|unlisted|public>  (default: private)",
            "  --kind <auto|short|video>            (default: auto)",
            "  --title <title>",
            "  --description <description>",
            "  --tag <tag>",
            "",
            "Examples:",
            "  video-studio publish <job-id> --privacy unlisted          # Upload as unlisted YouTube Short/video",
            "  video-studio publish <job-id> --kind short --json         # Publish and emit JSON receipt",
            "",
            "Global Options:",
        ]
    )
    assert out.startswith(expected_prefix), out


def test_subcommand_help_shows_aliases_and_examples(capsys, monkeypatch):
    out = _capture_help(["voicebox", "show", "--help"], capsys, monkeypatch)
    assert out.startswith("video-studio voicebox show — Show the configured Voicebox connection\n")
    assert "\nUsage: video-studio voicebox show [options]\n" in out
    assert "\nAliases: status\n" in out
    assert "\nExamples:\n" in out
    assert "\nGlobal Options:\n" in out


def test_help_respects_no_color_and_emits_ansi_when_color_enabled():
    parser = cli.build_parser()
    plain = cli_style.format_parser_help(parser, color=False)
    colored = cli_style.format_parser_help(parser, color=True)
    assert not ANSI_RE.search(plain)
    assert ANSI_RE.search(colored)
    assert ANSI_RE.sub("", colored) == plain


def test_every_command_has_explicit_section_and_nonempty_description():
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, cli.argparse._SubParsersAction))

    # Every top-level group is explicitly assigned in COMMAND_SECTIONS to a valid uppercase section
    missing_sections = sorted(set(sub.choices) - set(cli_style.COMMAND_SECTIONS))
    assert not missing_sections, f"top-level commands missing from COMMAND_SECTIONS: {missing_sections}"
    for cmd, sec in cli_style.COMMAND_SECTIONS.items():
        assert sec in cli_style.SECTIONS, f"unknown section {sec!r} for {cmd!r}"
        assert sec == sec.upper()

    # Every command and every group in the live catalog has a non-empty one-line description
    catalog = cli_catalog.build_catalog(parser)
    empty_groups = [g["name"] for g in catalog["groups"] if not g["summary"].strip()]
    empty_cmds = [c["path"] for c in catalog["commands"] if not c["summary"].strip()]
    assert not empty_groups, f"groups with blank descriptions: {empty_groups}"
    assert not empty_cmds, f"commands with blank descriptions: {empty_cmds}"


# ------------------------------------------------------------------ 2. Interactive rails (fake TTY)


def test_rail_session_renders_clack_glyphs_on_fake_tty():
    out = FakeTTY()
    err = FakeTTY()
    rails = cli_rails.RailSession(stream=out, err_stream=err, color=False)

    # Render live radio picker state
    picker = rails.render_radio_lines(
        "How do you want to authenticate?",
        (
            cli_rails.RadioOption("browser", "Log in with browser", "Opens your browser to authorize"),
            cli_rails.RadioOption("key", "API key"),
        ),
        selected_idx=0,
    )
    assert picker == [
        "│",
        "◆  How do you want to authenticate?",
        "│  ● Log in with browser (Opens your browser to authorize)",
        "│  ○ API key",
        "│  ↑/↓ to navigate • Enter: confirm",
        "└",
    ]

    # Interactive select moves down and confirms second option
    keys = iter(["down", "enter"])
    picked = rails.select(
        "How do you want to authenticate?",
        (
            cli_rails.RadioOption("browser", "Log in with browser"),
            cli_rails.RadioOption("key", "API key"),
        ),
        read_key=lambda: next(keys),
    )
    assert picked == "key"

    rails.info("Open in browser:", "https://studio.example/auth")
    with rails.spinner_step("Verifying credentials…", done_title="Authorized."):
        pass
    rails.end()
    rails.success("Connected to studio.example", next_hint="Run `video-studio --help` to choose what to do next.")
    rails.failure("Something went wrong")

    rendered = out.getvalue()
    assert "│" in rendered
    assert "◆  How do you want to authenticate?" in rendered
    assert "● API key" in rendered
    assert "○ Log in with browser" in rendered
    assert "↑/↓ to navigate • Enter: confirm" in rendered
    assert "◇  How do you want to authenticate?" in rendered
    assert "●  Open in browser:" in rendered
    assert "◇  Authorized." in rendered
    assert "└" in rendered
    assert "\n✓ Connected to studio.example\n  Run `video-studio --help` to choose what to do next.\n" in rendered
    assert err.getvalue() == "✗ Something went wrong\n"


def test_rail_session_confirm_word_and_stage_progress_rendering():
    out = FakeTTY()
    rails = cli_rails.RailSession(stream=out, color=False)

    assert rails.confirm("Delete job 11111111?", confirm_word="delete", prompt_fn=lambda _: "delete") is True
    assert rails.confirm("Delete job 22222222?", confirm_word="delete", prompt_fn=lambda _: "nope") is False
    text = out.getvalue()
    assert "◆  Delete job 11111111?" in text
    assert "◇  Delete job 11111111?" in text
    assert "│  Confirmed" in text
    assert "│  Cancelled" in text
    assert "└" in text

    stage_view = rails.render_stages(
        (("research", "Research"), ("script", "Script"), ("render", "Render")),
        completed_idx=1,
        active_idx=1,
        tick=0,
        detail="writing scene 2/4",
        header="Job 11111111 — Tides (running 40%)",
    )
    assert "●  Job 11111111 — Tides (running 40%)" in stage_view
    assert "◇  Research" in stage_view
    assert "⠋  Script" in stage_view
    assert "│  writing scene 2/4" in stage_view
    assert "○  Render" in stage_view
    assert stage_view.endswith("└")


def test_login_uses_interactive_rails_on_tty_and_never_with_json_or_no_input(monkeypatch, tmp_path, capsys):
    cfg_path = tmp_path / "cfg.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)
    monkeypatch.setenv("NO_COLOR", "1")

    class OkClient:
        def __init__(self, cfg, timeout=None):
            self.cfg = cfg

        def health(self):
            return {"status": "ok"}

        def jobs(self, limit=1):
            return []

    monkeypatch.setattr("video_studio.client.Client", OkClient)

    # Fake TTY login flow renders rails + final ✓ + next-step hint
    fake_out = FakeTTY()
    fake_in = FakeTTY()
    monkeypatch.setattr("sys.stdin", fake_in)
    monkeypatch.setattr("sys.stdout", fake_out)
    monkeypatch.setattr("builtins.input", lambda _prompt: "https://api.example.com")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "vs_secret_key")

    assert cli.main(["login"]) == 0
    tty_text = fake_out.getvalue()
    assert "◆  API URL" in tty_text
    assert "◇  API URL" in tty_text
    assert "◆  API key" in tty_text
    assert "│  ••••••••" in tty_text
    assert "◇  Authorized at https://api.example.com" in tty_text
    assert "└" in tty_text
    assert "✓ logged in to https://api.example.com" in tty_text
    assert "Run `video-studio --help`" in tty_text
    assert "vs_secret_key" not in tty_text

    # With --json on a TTY, rails are never emitted and stdout is pure JSON
    fake_out2 = FakeTTY()
    monkeypatch.setattr("sys.stdout", fake_out2)
    assert cli.main(["login", "--url", "https://api.example.com", "--key", "vs_k", "--json"]) == 0
    raw = fake_out2.getvalue()
    assert "◆" not in raw and "◇" not in raw and "│" not in raw
    assert json.loads(raw)["logged_in"] is True

    # With --no-input and no --key, fails cleanly without rails
    assert cli.main(["login", "--no-input", "--format", "json"]) == cli_output.EXIT_USAGE


# ------------------------------------------------------------------ 3. --format table|json|jsonl


def test_format_json_is_alias_for_json_flag_and_does_not_collide_with_subcommand_format(monkeypatch, capsys):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_k")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/jobs":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "j1",
                        "status": "succeeded",
                        "progress": 1.0,
                        "topic": "T",
                        "created_at": "2026-12-01T00:00:00",
                    }
                ],
            )
        if req.url.path == "/v1/studio/projects/p1/transcript":
            assert req.url.params.get("format") == "srt"
            return httpx.Response(200, text="1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        raise AssertionError(f"unexpected {req.method} {req.url}")

    def _make_client():
        ctx = cli_output.current_context()
        cfg = ClientConfig.load(url=ctx.url, api_key=ctx.api_key)
        http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
        return Client(cfg, http=http)

    monkeypatch.setattr(cli, "_client", _make_client)

    for argv in (["--format", "json", "jobs"], ["jobs", "--format", "json"]):
        assert cli.main(argv) == 0
        out = capsys.readouterr().out
        assert json.loads(out)[0]["id"] == "j1"

    # Global `--format json` before subcommand + subcommand's own `--format srt`
    assert cli.main(["--format", "json", "studio", "transcript", "show", "p1", "--format", "srt"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == "srt"
    assert "Hello" in payload["content"]


def test_format_jsonl_streams_job_progress_and_lists(use_client, console, capsys, tmp_path, no_ffmpeg, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)

    jobs_list = [
        {"id": "j1", "status": "succeeded", "progress": 1.0, "topic": "One", "created_at": "2026-12-01T00:00:00"},
        {"id": "j2", "status": "running", "progress": 0.5, "topic": "Two", "created_at": "2026-12-01T00:01:00"},
    ]
    use_client(FakeClient(jobs=jobs_list))
    assert cli.main(["jobs", "--format", "jsonl"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [row["id"] for row in lines] == ["j1", "j2"]

    # Stream job progress updates with `watch --format jsonl`
    progress_seq = [
        {"id": "j-stream", "topic": "Tides", "status": "queued", "stage": None, "progress": 0.0, "detail": None},
        {
            "id": "j-stream",
            "topic": "Tides",
            "status": "running",
            "stage": "script",
            "progress": 0.25,
            "detail": "writing",
        },
        {
            "id": "j-stream",
            "topic": "Tides",
            "status": "running",
            "stage": "script",
            "progress": 0.25,
            "detail": "writing",
        },  # dup skipped
        {
            "id": "j-stream",
            "topic": "Tides",
            "status": "running",
            "stage": "render",
            "progress": 0.85,
            "detail": "encoding",
        },
        {"id": "j-stream", "topic": "Tides", "status": "succeeded", "stage": None, "progress": 1.0, "detail": None},
    ]
    use_client(FakeClient(job=progress_seq))
    assert cli.main(["watch", "j-stream", "--format", "jsonl"]) == 0
    streamed = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [(s["status"], s["stage"], s["progress"]) for s in streamed] == [
        ("queued", None, 0.0),
        ("running", "script", 0.25),
        ("running", "render", 0.85),
        ("succeeded", None, 1.0),
    ]

    # Stream agent events with `agent events --format jsonl`
    events = [
        {"seq": 1, "run_id": "r1", "kind": "tool_started", "data": {"tool": "create_job"}},
        {"seq": 2, "run_id": "r1", "kind": "run_finished", "data": {"status": "succeeded"}},
    ]
    use_client(FakeClient(agent_events_page=events))
    assert cli.main(["agent", "events", "c1", "--format", "jsonl"]) == 0
    ev_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert ev_lines == events


# ------------------------------------------------------------------ 4. Structured error JSON shape


@pytest.mark.parametrize(
    ("exc", "expected_rc", "expected_code", "expected_category", "expected_retryable", "expected_status"),
    [
        (ClientError("HTTP 401: invalid key", status=401, request_id="req-1"), 3, "unauthorized", "auth", False, 401),
        (ClientError("HTTP 404: missing", status=404, request_id="req-2"), 4, "not_found", "not_found", False, 404),
        (ClientError("HTTP 409: conflict", status=409, request_id="req-3"), 5, "conflict", "conflict", False, 409),
        (ClientError("HTTP 429: limit", status=429, request_id="req-4"), 6, "rate_limited", "rate_limited", True, 429),
        (
            ClientError("HTTP 422: invalid", status=422, request_id="req-5"),
            7,
            "validation_error",
            "validation",
            False,
            422,
        ),
        (ClientError("HTTP 503: down", status=503, request_id="req-6"), 8, "server_error", "server", True, 503),
        (httpx.ConnectError("refused"), 8, "network_error", "network", True, None),
        (httpx.ReadTimeout("slow"), 9, "timeout", "timeout", True, None),
        (cli_output.NoInputError("needs tty"), 2, "no_input", "usage", False, None),
        (ClientError("something failed"), 1, "error", "error", False, None),
    ],
)
def test_error_json_shape_top_level_and_envelope(
    use_client,
    console,  # noqa: F811
    capsys,
    exc,
    expected_rc,
    expected_code,
    expected_category,
    expected_retryable,
    expected_status,
):
    use_client(FakeClient(jobs=exc))
    rc = cli.main(["--format", "json", "jobs"])
    assert rc == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    body = json.loads(captured.err)

    # Top-level Whop-style fields + existing envelope fields
    for field in ("code", "message", "retryable", "category", "exitCode", "status", "request_id", "error"):
        assert field in body
    assert body["code"] == expected_code
    assert body["retryable"] is expected_retryable
    assert body["category"] == expected_category
    assert body["exitCode"] == expected_rc
    assert body["status"] == expected_status
    assert body["request_id"] == getattr(exc, "request_id", None)
    assert body["message"]

    # Nested backward-compatible envelope matches top-level fields
    assert body["error"]["code"] == body["code"]
    assert body["error"]["exitCode"] == body["exitCode"]
    assert body["error"]["category"] == body["category"]
    assert body["error"]["status"] == body["status"]
    assert body["error"]["request_id"] == body["request_id"]


def test_plain_error_writes_cross_mark_to_stderr(use_client, console, capsys):  # noqa: F811
    use_client(FakeClient(jobs=ClientError("HTTP 404: missing", status=404)))
    rc = cli.main(["jobs"])
    assert rc == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("✗ ")
    assert "HTTP 404: missing" in captured.err


# ------------------------------------------------------------------ 5. --llms and --llms-full manifests


def test_llms_and_llms_full_manifests(capsys):
    assert cli.main(["--llms"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    out = captured.out
    assert out.startswith("# video-studio\n")
    assert cli_style.CLI_TAGLINE in out
    assert "| Command | Description |" in out
    assert "| `video-studio make <topic>` |" in out
    assert "| `video-studio publish <job-id>` |" in out
    assert "| `video-studio studio projects list` |" in out

    # Every catalog command appears in `--llms`
    catalog = cli_catalog.build_catalog()
    for cmd in catalog["commands"]:
        assert f"`video-studio {cmd['path']}" in out

    # Group-scoped `--llms`
    assert cli.main(["studio", "--llms"]) == 0
    studio_out = capsys.readouterr().out
    assert studio_out.startswith("# video-studio studio\n")
    assert "`video-studio studio projects list`" in studio_out
    assert "`video-studio keys list`" not in studio_out

    # `--llms-full` matches the full rendered reference
    assert cli.main(["--llms-full"]) == 0
    full_out = capsys.readouterr().out
    assert full_out == cli_catalog.render_markdown()


def test_docs_cli_md_includes_whop_style_screenshots_as_text():
    cli_md = (Path(__file__).resolve().parents[1] / "docs" / "CLI.md").read_text(encoding="utf-8")
    assert "--format <table\\|json\\|jsonl>" in cli_md or "--format <table|json|jsonl>" in cli_md
    assert "--llms" in cli_md and "--llms-full" in cli_md
    assert "exitCode" in cli_md and "category" in cli_md
    assert "↑/↓ to navigate • Enter: confirm" in cli_md
    assert "✓ logged in" in cli_md
