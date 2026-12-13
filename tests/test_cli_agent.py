"""`video-studio ask "<text>"` and free text as the first argument (UPS-695): a conversation with the agent through the
session API in client.py. The CLI is driven with a fake client; the client's request shapes are checked with a mock
transport. See docs/CLI.md, "Talk to the agent"."""

import json

import httpx
import pytest

from tests.test_cli_more import _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import Client, ClientConfig, ClientError

CONV = "11111111-0000-0000-0000-000000000001"
OLD_RUN = "22222222-0000-0000-0000-000000000001"
RUN = "22222222-0000-0000-0000-000000000002"
RUN2 = "22222222-0000-0000-0000-000000000003"
OLD_JOB = "33333333-0000-0000-0000-000000000001"
JOB = "33333333-0000-0000-0000-000000000003"
ON = {"available": True, "reason": None, "model": "anthropic/claude-haiku-5.5", "tenant_month_usd": 0.0}
OFF = {"available": False, "reason": "the agent is off", "model": "anthropic/claude-haiku-5.5", "tenant_month_usd": 0.0}
SENTENCE = "The agent is off on this server"

TIMELINE = [
    {"seq": 1, "run_id": RUN, "kind": "run_started", "data": {"text": "x"}},
    {"seq": 2, "run_id": RUN, "kind": "assistant_text", "data": {"text": "Sure, I will write the script first."}},
    {"seq": 3, "run_id": RUN, "kind": "tool_started", "data": {"tool": "create_job", "tool_use_id": "t1"}},
    {"seq": 4, "run_id": RUN, "kind": "tool_finished", "data": {"tool": "create_job", "tool_use_id": "t1", "ok": True}},
    {"seq": 5, "run_id": RUN, "kind": "assistant_text", "data": {"text": "I started your video about ocean tides."}},
    {
        "seq": 6,
        "run_id": RUN,
        "kind": "run_finished",
        "data": {"status": "succeeded", "stop_reason": "end_turn", "reply": "I started your video about ocean tides."},
    },
]

TRACE_WITH_VIDEO = [
    {
        "run": {"id": RUN, "status": "succeeded"},
        "events": [
            {
                "kind": "tool_call",
                "tool": "create_job",
                "outcome": "ok",
                "job_id": JOB,
                "job_status": "succeeded",
            }
        ],
    }
]


def _event(seq, run, kind, **data):
    return {"seq": seq, "run_id": run, "kind": kind, "data": data}


class FakeAgent:
    """Scripted agent API: runs are handed out in order; events are every scripted event after `after`."""

    def __init__(
        self,
        *,
        status=ON,
        runs=(RUN,),
        timeline=TIMELINE,
        trace=(),
        outcomes=(),
        start_error=None,
        send_error=None,
    ):
        self.status = status
        self.runs = list(runs)
        self.timeline = list(timeline)
        self.trace = list(trace)
        self.outcomes = list(outcomes)
        self.start_error = start_error
        self.send_error = send_error
        self.started_titles: list[str | None] = []
        self.sent: list[tuple[str, str]] = []
        self.answers: list[tuple[str, str, bool]] = []

    def agent_status(self):
        return self.status

    def agent_start(self, title=None):
        if self.start_error is not None:
            raise self.start_error
        self.started_titles.append(title)
        return {"id": CONV, "title": title}

    def agent_send(self, conversation_id, text):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((conversation_id, text))
        return {"run": {"id": self.runs.pop(0), "status": "running"}, "reply": None}

    def agent_events(self, conversation_id, after=0):
        return [e for e in self.timeline if e["seq"] > after]

    def agent_answer(self, conversation_id, run_id, approve):
        self.answers.append((conversation_id, run_id, approve))
        return {"run": {"id": run_id, "status": "running"}, "reply": None}

    def agent_trace(self, conversation_id):
        return list(self.trace)

    def agent_outcomes(self, conversation_id):
        return list(self.outcomes)

    def files(self, job_id):
        return {"output.mp4": f"http://api/v1/media/{job_id}.mp4"}


@pytest.fixture
def read_lines(monkeypatch):
    """Scripted terminal answers. A prompt with no scripted line gets an empty line, which ends the session."""

    def _script(*lines):
        pending = list(lines)
        monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
        monkeypatch.setattr("video_studio.cli_agent._read_line", lambda prompt: pending.pop(0) if pending else "")

    return _script


def test_free_text_starts_a_session_with_that_exact_message(use_client, console, read_lines):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    assert cli.main(["make a 60 second video about ocean tides"]) == 0
    assert c.sent == [(CONV, "make a 60 second video about ocean tides")]
    assert c.started_titles == ["make a 60 second video about ocean tides"]


def test_ask_sends_its_text(use_client, console, read_lines):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    assert cli.main(["ask", "write a script about tides"]) == 0
    assert c.sent == [(CONV, "write a script about tides")]


def test_ask_joins_unquoted_words(use_client, console, read_lines):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    assert cli.main(["ask", "make", "a", "video"]) == 0
    assert c.sent == [(CONV, "make a video")]


def test_ask_without_text_prompts_for_it(use_client, console, read_lines):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines("tides")
    assert cli.main(["ask"]) == 0
    assert c.sent == [(CONV, "tides")]


def test_replies_and_progress_stream_in_order(use_client, console, read_lines):  # noqa: F811
    use_client(FakeAgent())
    read_lines()
    cli.main(["ask", "make a video"])
    out = _out(console)
    positions = [
        out.index(text)
        for text in ("Sure, I will write", "make a video: done", "I started your video about ocean tides.")
    ]
    assert positions == sorted(positions)
    assert "create_job" not in out
    assert "job" not in out.lower()


def test_follow_up_lines_continue_the_same_conversation(use_client, console, read_lines):  # noqa: F811
    timeline = TIMELINE + [
        _event(7, RUN2, "assistant_text", text="Added captions."),
        _event(8, RUN2, "run_finished", status="succeeded", stop_reason="end_turn", reply="Added captions."),
    ]
    c = use_client(FakeAgent(runs=(RUN, RUN2), timeline=timeline))
    read_lines("and add captions")
    assert cli.main(["ask", "make a video"]) == 0
    assert c.sent == [(CONV, "make a video"), (CONV, "and add captions")]
    out = _out(console)
    assert "Added captions." in out


def test_a_waiting_run_asks_and_answers_yes(use_client, console, read_lines):  # noqa: F811
    timeline = [
        _event(1, RUN, "run_started", text="x"),
        _event(2, RUN, "waiting", asks=[{"id": "t1", "name": "delete_draft"}]),
        _event(3, RUN, "run_finished", status="succeeded", stop_reason="end_turn", reply="Deleted."),
    ]
    c = use_client(FakeAgent(timeline=timeline))
    read_lines("y")
    assert cli.main(["ask", "delete it"]) == 0
    assert c.answers == [(CONV, RUN, True)]
    out = _out(console)
    assert "delete a script draft" in out.lower()
    assert "delete_draft" not in out
    assert "job" not in out.lower()


def test_a_video_made_by_the_agent_is_reported_with_link_at_end(use_client, console, read_lines):  # noqa: F811
    use_client(FakeAgent(trace=TRACE_WITH_VIDEO))
    read_lines()
    cli.main(["ask", "make a video"])
    out = _out(console)
    assert "Your video is ready" in out
    assert JOB in out
    assert f"video-studio watch {JOB}" in out
    assert f"video-studio show {JOB}" in out
    assert out.strip().endswith(f"http://api/v1/media/{JOB}.mp4")
    assert "job" not in out.splitlines()[-1].lower()


def test_a_finished_video_prints_its_job_id(use_client, console, read_lines):  # noqa: F811
    use_client(FakeAgent(trace=TRACE_WITH_VIDEO))
    read_lines()
    cli.main(["ask", "make a video"])
    out = _out(console)
    assert JOB in out and f"video-studio show {JOB}" in out
    assert out.strip().endswith(f"http://api/v1/media/{JOB}.mp4")


def test_queued_video_says_still_being_made_not_ready(use_client, console, read_lines):  # noqa: F811
    trace = [
        {
            "run": {"id": RUN, "status": "succeeded"},
            "events": [
                {
                    "kind": "tool_call",
                    "tool": "create_job",
                    "outcome": "ok",
                    "job_id": JOB,
                    "job_status": "queued",
                }
            ],
        }
    ]
    agent = FakeAgent(trace=trace)
    agent.files = lambda job_id: {}
    use_client(agent)
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "Your video is still being made. Check back in a few minutes." in out
    assert "Your video is ready" not in out
    assert f"/v1/media/{JOB}" not in out
    assert "job" not in out.splitlines()[-1].lower()


def test_succeeded_video_without_output_mp4_is_not_reported_ready(use_client, console, read_lines):  # noqa: F811
    agent = FakeAgent(trace=TRACE_WITH_VIDEO)
    agent.files = lambda job_id: {}
    use_client(agent)
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "I started your video about ocean tides." in out
    assert "Your video is ready" not in out
    assert f"/v1/media/{JOB}" not in out


def test_failed_video_prints_one_plain_sentence_with_next_step(use_client, console, read_lines):  # noqa: F811
    trace = [
        {
            "run": {"id": RUN, "status": "succeeded"},
            "events": [
                {
                    "kind": "tool_call",
                    "tool": "create_job",
                    "outcome": "ok",
                    "job_id": JOB,
                    "job_status": "failed",
                }
            ],
        }
    ]
    use_client(FakeAgent(trace=trace))
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    last = out.strip().splitlines()[-1]
    assert "Your video is ready" not in out
    assert f"/v1/media/{JOB}" not in out
    assert "failed" in last.lower() and JOB in last and "video-studio make" in last
    for jargon in ("job", "render", "tenant", "api key"):
        assert jargon not in last.lower()


@pytest.mark.parametrize(
    "bad_link",
    [
        f"http://api/v1/media/{JOB}",
        f"http://api/v1/media/{JOB}/",
        f"https://api.example/v1/media/{JOB}?x=1",
        "not-a-link",
        "ftp://api/v1/media/tok",
        "https://",
        "",
        1,
    ],
)
def test_ready_needs_a_real_signed_link(use_client, console, read_lines, bad_link):  # noqa: F811
    from video_studio.cli_agent import _video_link

    agent = FakeAgent(trace=TRACE_WITH_VIDEO)
    agent.files = lambda job_id: {"output.mp4": bad_link}
    assert _video_link(agent, JOB) is None
    use_client(agent)
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "Your video is ready" not in out
    assert "couldn't get the download link" in out and f"video-studio show {JOB}" in out
    assert f"/v1/media/{JOB}" not in out


def test_ready_prints_the_signed_link(use_client, console, read_lines):  # noqa: F811
    signed = "https://api.example/v1/media/eyJ0b2tlbiI6MX0.sig"
    agent = FakeAgent(trace=TRACE_WITH_VIDEO)
    agent.files = lambda job_id: {"output.mp4": signed}
    use_client(agent)
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "Your video is ready" in out and signed in out


@pytest.mark.parametrize(
    "exc",
    [
        ClientError("HTTP 500: internal error", status=500),
        ClientError("HTTP 401: invalid API key", status=401),
        ClientError("HTTP 503: downloads are not configured", status=503),
        ClientError("HTTP 404: not found", status=404),
        RuntimeError("network down"),
    ],
)
def test_files_error_never_claims_ready_and_retries_next_turn(use_client, console, read_lines, exc):  # noqa: F811
    timeline = TIMELINE + [
        _event(7, RUN2, "assistant_text", text="Checking again."),
        _event(8, RUN2, "run_finished", status="succeeded", stop_reason="end_turn", reply="Checking again."),
    ]
    agent = FakeAgent(runs=(RUN, RUN2), timeline=timeline, trace=TRACE_WITH_VIDEO)
    calls = 0

    def flaky_files(job_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise exc
        return {"output.mp4": f"http://api/v1/media/{job_id}.mp4"}

    agent.files = flaky_files
    use_client(agent)
    read_lines("")
    assert cli.main(["ask", "make a video"]) == 0
    first_out = _out(console)
    expected = (
        f"Your video is finished, but I couldn't get the download link right now. "
        f"Try again in a minute: video-studio show {JOB}"
    )
    assert expected in first_out
    assert "Your video is ready" not in first_out
    assert f"/v1/media/{JOB}" not in first_out
    for jargon in ("job", "render", "tenant", "api key"):
        assert jargon not in first_out.splitlines()[-1].lower()

    # In a two-turn session, because the video was not marked seen when files() failed, the second turn reports it.
    calls = 0
    agent2 = FakeAgent(runs=(RUN, RUN2), timeline=timeline, trace=TRACE_WITH_VIDEO)
    agent2.files = flaky_files
    use_client(agent2)
    read_lines("is the link ready?")
    assert cli.main(["ask", "make a video"]) == 0
    second_out = _out(console)
    assert expected in second_out
    assert "Your video is ready" in second_out
    assert second_out.strip().endswith(f"http://api/v1/media/{JOB}.mp4")


def test_queued_video_is_announced_when_it_finishes_on_later_turn(use_client, console, read_lines):  # noqa: F811
    timeline = TIMELINE + [
        _event(7, RUN2, "assistant_text", text="Checking status."),
        _event(8, RUN2, "run_finished", status="succeeded", stop_reason="end_turn", reply="Checking status."),
    ]
    traces = [
        [
            {
                "run": {"id": RUN, "status": "succeeded"},
                "events": [
                    {
                        "kind": "tool_call",
                        "tool": "create_job",
                        "outcome": "ok",
                        "job_id": JOB,
                        "job_status": "queued",
                    }
                ],
            }
        ],
        [
            {"run": {"id": RUN2, "status": "succeeded"}, "events": []},
            {
                "run": {"id": RUN, "status": "succeeded"},
                "events": [
                    {
                        "kind": "tool_call",
                        "tool": "create_job",
                        "outcome": "ok",
                        "job_id": JOB,
                        "job_status": "succeeded",
                    }
                ],
            },
        ],
    ]
    agent = FakeAgent(runs=(RUN, RUN2), timeline=timeline)
    agent.agent_trace = lambda conversation_id: traces.pop(0)
    use_client(agent)
    read_lines("is it done yet?")
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "Your video is still being made. Check back in a few minutes." in out
    assert "Your video is ready" in out
    assert out.strip().endswith(f"http://api/v1/media/{JOB}.mp4")


def test_older_video_from_earlier_turn_is_not_announced(use_client, console, read_lines):  # noqa: F811
    trace = [
        {
            "run": {"id": RUN, "status": "succeeded"},
            "events": [
                {
                    "kind": "tool_call",
                    "tool": "get_job",
                    "outcome": "ok",
                    "job_id": OLD_JOB,
                    "job_status": "succeeded",
                }
            ],
        },
        {
            "run": {"id": OLD_RUN, "status": "succeeded"},
            "events": [
                {
                    "kind": "tool_call",
                    "tool": "create_job",
                    "outcome": "ok",
                    "job_id": OLD_JOB,
                    "job_status": "succeeded",
                }
            ],
        },
    ]
    use_client(FakeAgent(trace=trace))
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert OLD_JOB not in out
    assert "Your video is ready" not in out


def test_agent_off_prints_one_sentence_and_starts_nothing(use_client, console, read_lines, capsys):  # noqa: F811
    c = use_client(FakeAgent(status=OFF))
    read_lines()
    assert cli.main(["ask", "hi"]) == 1
    out = _out(console)
    assert SENTENCE in out and "video" in out.lower()
    for jargon in ("VS_AGENT_ENABLED", "VS_ANTHROPIC_API_KEY", ".env", "API key", "job", "run", "tenant"):
        assert jargon.lower() not in out.lower()
    assert c.sent == []
    assert "Traceback" not in capsys.readouterr().err


def test_agent_refusing_the_session_with_503_is_the_same_message(use_client, console, read_lines):  # noqa: F811
    use_client(FakeAgent(start_error=ClientError("HTTP 503: the agent is off", status=503)))
    read_lines()
    assert cli.main(["make a video"]) == 1
    out = _out(console)
    assert SENTENCE in out
    assert "VS_AGENT_ENABLED" not in out


def test_agent_send_503_and_busy_503_are_handled_plainly(use_client, console, read_lines):  # noqa: F811
    use_client(FakeAgent(send_error=ClientError("HTTP 503: service unavailable", status=503)))
    read_lines()
    assert cli.main(["make a video"]) == 1
    out = _out(console)
    assert "busy" in out.lower() and "try again in a minute" in out.lower()


def test_agent_switched_off_mid_session_reports_off_not_busy(use_client, console, read_lines):  # noqa: F811
    use_client(FakeAgent(send_error=ClientError("HTTP 503: The agent is turned off on this server.", status=503)))
    read_lines()
    assert cli.main(["make a video"]) == 1
    out = _out(console)
    assert SENTENCE in out
    assert "busy" not in out.lower()


def test_unauthenticated_401_says_sign_in_without_api_key_jargon(use_client, console, read_lines, capsys):  # noqa: F811
    use_client(FakeAgent(start_error=ClientError("HTTP 401: invalid API key", status=401)))
    read_lines()
    assert cli.main(["ask", "hi"]) == 1
    out = _out(console)
    assert "sign in" in out.lower() and "video-studio login" in out
    assert "api key" not in out.lower()
    assert capsys.readouterr().err == ""


def test_stopped_turn_without_reply_speaks_plainly(use_client, console, read_lines):  # noqa: F811
    timeline = [
        _event(1, RUN, "run_started", text="x"),
        _event(2, RUN, "run_finished", status="stopped", stop_reason="call_limit", reply=None),
    ]
    use_client(FakeAgent(timeline=timeline))
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "call_limit" not in out and "the run" not in out.lower()
    assert "continue" in out.lower()


def test_follow_sleeps_between_non_terminal_event_polls(use_client, console, read_lines, monkeypatch):  # noqa: F811
    batches = [
        [_event(1, RUN, "run_started", text="x"), _event(2, RUN, "assistant_text", text="Working...")],
        [_event(3, RUN, "run_finished", status="succeeded", stop_reason="end_turn", reply="Working...")],
    ]
    agent = FakeAgent()
    agent.agent_events = lambda conversation_id, after=0: batches.pop(0)
    slept = []
    monkeypatch.setattr("video_studio.cli_agent.time.sleep", lambda s: slept.append(s))
    use_client(agent)
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    assert slept == [1.0]


def test_follow_respects_deadline_on_endless_events(use_client, console, read_lines, monkeypatch):  # noqa: F811
    seq = 0
    agent = FakeAgent()

    def endless_events(conversation_id, after=0):
        nonlocal seq
        seq += 1
        assert seq <= 5, "_follow spun past deadline without stopping"
        return [_event(seq, RUN, "assistant_text", text=f"step {seq}")]

    agent.agent_events = endless_events
    ticks = iter([0.0, 2000.0])
    monkeypatch.setattr("video_studio.cli_agent.time.monotonic", lambda: next(ticks, 2000.0))
    monkeypatch.setattr("video_studio.cli_agent.time.sleep", lambda s: None)
    use_client(agent)
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "30 minutes" in out and "the run" not in out.lower()


def test_other_api_errors_are_still_reported(use_client, console, read_lines, capsys):  # noqa: F811
    use_client(FakeAgent(start_error=ClientError("HTTP 500: server error", status=500)))
    read_lines()
    assert cli.main(["ask", "hi"]) == 8
    assert "HTTP 500: server error" in capsys.readouterr().err


def test_near_miss_of_a_command_is_a_did_you_mean_error_not_a_prompt(use_client, capsys):  # noqa: F811
    c = use_client(FakeAgent())
    with pytest.raises(SystemExit) as exc:
        cli.main(["mkae"])
    assert exc.value.code == 2
    assert "Did you mean 'make'?" in capsys.readouterr().err
    assert c.sent == []


@pytest.mark.parametrize(
    ("argv", "suggested"),
    [
        (["download", "abc"], "show"),
        (["lsit", "jobs"], "jobs"),
        (["mkae", "tides"], "make"),
    ],
)
def test_command_typo_with_args_is_rejected_not_sent_to_agent(use_client, capsys, argv, suggested):  # noqa: F811
    c = use_client(FakeAgent())
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    assert f"Did you mean '{suggested}'?" in capsys.readouterr().err
    assert c.sent == []


def test_every_printed_command_in_cli_agent_is_a_real_subcommand(monkeypatch):
    import ast
    import re
    from pathlib import Path

    from video_studio import cli_agent

    captured: set[str] = set()
    real_route = cli._route_free_text

    def spy_route(argv, commands, *args, **kwargs):
        captured.update(commands)
        return real_route(argv, commands, *args, **kwargs)

    monkeypatch.setattr(cli, "_route_free_text", spy_route)
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert captured

    source = Path(cli_agent.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    strings = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    mentioned = {
        match for text in [source, *strings] for match in re.findall(r"video-studio\s+([a-z][a-z0-9-]*)", text)
    }
    assert mentioned
    assert "download" not in mentioned
    assert mentioned <= captured


def test_a_bare_word_is_never_a_prompt_even_when_not_close_to_a_command(use_client, capsys):  # noqa: F811
    c = use_client(FakeAgent())
    with pytest.raises(SystemExit) as exc:
        cli.main(["nope"])
    assert exc.value.code == 2
    assert c.sent == []


def test_unquoted_multi_word_text_is_a_prompt(use_client, console, read_lines):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    assert cli.main(["tides", "and", "waves"]) == 0
    assert c.sent == [(CONV, "tides and waves")]


def test_help_epilog_shows_free_text_and_ask(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert 'video-studio "make a 60 second video' in out
    assert "video-studio ask" in out


def test_client_send_and_answer_post_without_waiting_and_events_and_trace_poll():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.url.params.get("wait"), request.url.params.get("after")))
        if request.method == "POST":
            body = json.loads(request.content)
            if request.url.path.endswith("/messages"):
                assert body == {"text": "hi"}
            else:
                assert body == {"approve": True}
            return httpx.Response(202, json={"run": {"id": RUN, "status": "running"}, "reply": None})
        return httpx.Response(200, json=[])

    http = httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler))
    client = Client(ClientConfig("http://api", "k"), http=http)
    client.agent_send(CONV, "hi")
    client.agent_answer(CONV, RUN, True)
    client.agent_events(CONV, after=4)
    client.agent_trace(CONV)
    assert seen == [
        ("POST", f"/v1/agent/conversations/{CONV}/messages", "false", None),
        ("POST", f"/v1/agent/conversations/{CONV}/runs/{RUN}/answer", "false", None),
        ("GET", f"/v1/agent/conversations/{CONV}/events", None, "4"),
        ("GET", f"/v1/agent/conversations/{CONV}/trace", None, None),
    ]


def test_finished_video_without_a_file_entry_says_try_again(use_client, console, read_lines):  # noqa: F811
    agent = FakeAgent(trace=TRACE_WITH_VIDEO)
    agent.files = lambda job_id: {"captions.srt": "https://api.example/v1/media/tok"}
    use_client(agent)
    read_lines()
    assert cli.main(["ask", "make a video"]) == 0
    out = _out(console)
    assert "Your video is ready" not in out
    assert "couldn't get the download link" in out


@pytest.mark.parametrize(
    "words",
    [
        ["show", "me", "my", "videos"],
        ["make", "me", "a", "video", "about", "tides"],
        ["list", "my", "videos", "about", "tides"],
        ["download", "the", "last", "video"],
        ["make", "How", "tides", "work"],
    ],
)
def test_unquoted_sentence_that_starts_with_a_command_word_goes_to_the_agent(use_client, console, read_lines, words):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    assert cli.main(words) == 0
    assert c.sent == [(CONV, " ".join(words))]


def test_real_command_with_its_argument_still_runs_not_the_agent(use_client, console, read_lines):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    with pytest.raises(SystemExit):
        cli.main(["show", "abc", "--bogus", "x"])
    assert c.sent == []


def test_one_word_after_an_alias_is_still_a_did_you_mean_error(use_client, capsys):  # noqa: F811
    c = use_client(FakeAgent())
    with pytest.raises(SystemExit) as exc:
        cli.main(["download", "abc"])
    assert exc.value.code == 2
    assert "Did you mean 'show'?" in capsys.readouterr().err
    assert c.sent == []
