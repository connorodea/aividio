from datetime import UTC, datetime

import httpx
import pytest

from tests.fake_studio import FakeClient
from video_studio.client import ClientError
from video_studio.menu import logic


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            ClientError("HTTP 401: invalid API key", status=401),
            "Not authorized (401): invalid API key. Check the API key",
        ),
        (ClientError("HTTP 403: nope", status=403), "Forbidden (403): nope."),
        (ClientError("HTTP 404: job not found", status=404), "Not found (404): job not found."),
        (ClientError("HTTP 409: job is running", status=409), "Conflict (409): job is running."),
        (ClientError("HTTP 410: files purged", status=410), "Gone (410): files purged."),
        (ClientError("HTTP 422: bad topic", status=422), "Invalid input (422): bad topic"),
        (
            ClientError("HTTP 429: monthly render quota exceeded", status=429, retry_after=30),
            "Too many requests (429): monthly render quota exceeded. Retry in 30 s.",
        ),
        (ClientError("HTTP 429: slow down", status=429), "Too many requests (429): slow down."),
        (
            ClientError("HTTP 429: concurrency limit reached", status=429, retry_after=30),
            "Too many requests (429): concurrency limit reached. Your plan's limit of videos are already queued or "
            "rendering; wait for one to finish or cancel one. A batch queues more. Retry in 30 s.",
        ),
        (ClientError("HTTP 503: database unavailable", status=503), "Server error (503): database unavailable."),
        (ClientError("not logged in: run login"), "not logged in: run login"),
        (httpx.ConnectError("connection refused"), "Cannot reach the server: connection refused."),
        (httpx.ReadTimeout("slow"), "The server did not answer in time"),
        (OSError("disk full"), "Local file or network error: disk full"),
        (ValueError("boom"), "Unexpected error (ValueError): boom"),
    ],
)
def test_describe_error_is_one_plain_sentence(exc, expected):
    message = logic.describe_error(exc)
    assert message.startswith(expected)
    assert "Traceback" not in message


def test_client_error_carries_status_and_retry_after():
    from video_studio.client import Client, ClientConfig

    def handler(request):
        return httpx.Response(429, json={"detail": "rate limited"}, headers={"Retry-After": "7"})

    c = Client(
        ClientConfig("http://api", "k"),
        http=httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ClientError) as info:
        c.account()
    assert info.value.status == 429 and info.value.retry_after == 7.0
    assert str(info.value) == "HTTP 429: rate limited"


def test_client_new_routes():
    from video_studio.client import Client, ClientConfig

    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.url.query.decode(), request.content))
        if request.url.path == "/ready":
            return httpx.Response(503, json={"status": "degraded", "database": "ok", "redis": "down"})
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}, headers={"Date": "Fri, 23 Oct 2026 12:00:00 GMT"})
        return httpx.Response(200, json={"ok": True} if request.method == "POST" else [])

    c = Client(
        ClientConfig("http://api", "k"),
        http=httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler)),
    )
    assert c.ready()["redis"] == "down"
    body, elapsed, date = c.probe()
    assert body == {"status": "ok"} and elapsed >= 0 and date.startswith("Fri")
    assert c.edit("j1", [{"index": 0, "text": "hi"}], {"font_size": 70}) == {"ok": True}
    assert c.edit("j1", [{"index": 0, "text": "hi"}]) == {"ok": True}
    c.jobs(limit=5, before="2026-10-01T00:00:00Z")
    assert b'"caption_style"' in seen[2][3] and b'"caption_style"' not in seen[3][3]
    assert "before=2026-10-01" in seen[4][2]


def test_client_ready_ok_and_error():
    from video_studio.client import Client, ClientConfig

    responses = iter([httpx.Response(200, json={"status": "ok"}), httpx.Response(500, text="boom")])
    c = Client(
        ClientConfig("http://api", "k"),
        http=httpx.Client(base_url="http://api", transport=httpx.MockTransport(lambda r: next(responses))),
    )
    assert c.ready() == {"status": "ok"}
    with pytest.raises(ClientError, match="HTTP 500"):
        c.ready()


def test_formatting_helpers():
    assert logic.mask_key(None) == "(none)"
    assert logic.mask_key("short") == "•••••"
    assert logic.mask_key("vs_abcdefghijklmnop") == "vs_ab…mnop"
    assert logic.fmt_seconds(None) == "-" and logic.fmt_seconds(125) == "2:05" and logic.fmt_seconds(-3) == "0:00"
    assert logic.status_chip("failed").style == logic.STATUS_STYLES["failed"]
    assert logic.status_chip("weird").plain == " weird "
    assert logic.bar(0.5, 10).plain == "█" * 5 + "░" * 5
    assert logic.bar(2, 4).plain == "████"
    assert logic.quota_line("x", 0, 0).plain.endswith("0%")
    assert "75%" in logic.quota_line("render", 75, 100, "s").plain
    assert logic.eta(0.5, 10) == "0:10" and logic.eta(0, 10) == "-" and logic.eta(1, 10) == "-"


def test_bar_colors_by_fraction():
    assert [logic.bar(f, 10).spans[0].style for f in (0.1, 0.8, 0.95)] == ["green", "yellow", "red"]
    assert logic.bar(1.0, 10, "cyan").spans[0].style == "cyan"


def test_charts():
    chart = logic.bar_chart([("bold", 10), ("calm", 5)], width=10)
    lines = chart.plain.splitlines()
    assert lines[0].startswith("bold █") and lines[0].count("█") == 10 and lines[1].count("█") == 5
    assert logic.bar_chart([]).plain == ""
    col = logic.column_chart([0, 4, 8], height=2, labels=("a", "b"))
    rows = col.plain.splitlines()
    assert rows[0][2] == "█" and rows[1][1] == "█" and rows[-1].startswith("a") and rows[-1].endswith("b")
    assert rows[0][0] == "\u00a0" and " " not in rows[0]
    assert logic.column_chart([], height=1).plain == "\n"
    assert logic.sparkline([0, 1, 9]) == "▁▁█"
    assert len(logic.sparkline([1, 2, 3, 4])) == 4


def test_stage_timeline_marks():
    running = logic.stage_timeline({"status": "running", "stage": "narration"}, tick=1).plain
    assert "✔ Script" in running and "✔ Visuals" in running and "⠙ Narration" in running and "· Render" in running
    done = logic.stage_timeline({"status": "succeeded", "stage": None}).plain
    assert done.count("✔") == 6
    failed = logic.stage_timeline({"status": "failed", "stage": "render"}).plain
    assert "✘ Render" in failed
    cancelled = logic.stage_timeline({"status": "cancelled", "stage": None}).plain
    assert "✘ Research" in cancelled
    queued = logic.stage_timeline({"status": "queued", "stage": None}).plain
    assert queued.count("·") == 6


def test_caption_preview_limits():
    timeline = {
        "items": [{"type": "caption", "start_ms": i * 1000, "text": f"cue {i}"} for i in range(10)]
        + [{"type": "visual", "start_ms": 0}]
    }
    assert len(logic.caption_cues(timeline)) == 10
    text = logic.caption_preview(timeline, limit=3).plain
    assert "cue 0" in text and "cue 3" not in text and "… 7 more" in text
    assert logic.caption_preview({}).plain == ""


def test_filter_and_sort_jobs():
    jobs = FakeClient().jobs()
    assert [j["status"] for j in logic.filter_jobs(jobs, status="failed")] == ["failed"]
    assert len(logic.filter_jobs(jobs, text="bees")) == 1
    assert len(logic.filter_jobs(jobs, text=jobs[0]["id"][:6])) == 1
    assert len(logic.filter_jobs(jobs, text="minimal")) == 2
    topics = [j["topic"] for j in logic.filter_jobs(jobs, sort="topic", descending=False)]
    assert topics == sorted(topics, key=str.lower)
    assert logic.filter_jobs(jobs, sort="duration")[0]["status"] == "succeeded"
    assert logic.filter_jobs(jobs, sort="nope") == logic.filter_jobs(jobs)


def test_clock_skew():
    now = datetime(2026, 10, 23, 12, 0, 10, tzinfo=UTC)
    assert logic.clock_skew("Fri, 23 Oct 2026 12:00:00 GMT", now) == 10
    assert logic.clock_skew(None, now) is None
    assert logic.clock_skew("garbage", now) is None
    assert logic.clock_skew("2026-10-23T12:00:00", now) is None


def test_clock_skew_naive_header(monkeypatch):
    monkeypatch.setattr(logic, "parsedate_to_datetime", lambda _h: datetime(2026, 10, 23, 12, 0, 0))
    assert logic.clock_skew("x", datetime(2026, 10, 23, 12, 0, 5, tzinfo=UTC)) == 5


def test_doctor_all_pass():
    checks = logic.run_doctor(FakeClient(), which=lambda t: f"/bin/{t}", latency_samples=2)
    assert all(c.ok for c in checks), checks
    names = [c.name for c in checks]
    assert names == [
        "logged in",
        "API reachable (/health)",
        "clock skew",
        "dependencies (/ready)",
        "API key accepted",
        "API latency",
        "ffprobe installed",
        "ffmpeg installed",
    ]


def test_doctor_not_logged_in_and_missing_tools():
    checks = logic.run_doctor(None, which=lambda t: None)
    assert [(c.name, c.ok) for c in checks] == [
        ("logged in", False),
        ("ffprobe installed", False),
        ("ffmpeg installed", False),
    ]


def test_doctor_reports_failures_without_raising():
    down = FakeClient(
        fail={
            "probe": httpx.ConnectError("refused"),
            "ready": httpx.ConnectError("refused"),
            "account": ClientError("HTTP 401: invalid API key", status=401),
        }
    )
    checks = {c.name: c for c in logic.run_doctor(down, which=lambda t: "/x", latency_samples=2)}
    assert not checks["API reachable (/health)"].ok and "Cannot reach" in checks["API reachable (/health)"].detail
    assert not checks["dependencies (/ready)"].ok
    assert not checks["API key accepted"].ok and "401" in checks["API key accepted"].detail
    assert not checks["API latency"].ok and checks["API latency"].detail == "no request succeeded"


def test_doctor_flags_skew_and_degraded():
    fc = FakeClient(ready_status="degraded")
    checks = {
        c.name: c
        for c in logic.run_doctor(
            fc, which=lambda t: "/x", latency_samples=1, now=lambda: datetime(2030, 1, 1, tzinfo=UTC)
        )
    }
    assert not checks["clock skew"].ok and "vs server" in checks["clock skew"].detail
    assert not checks["dependencies (/ready)"].ok and "redis down" in checks["dependencies (/ready)"].detail
    fc.probe = lambda: ({"status": "ok"}, 0.01, None)
    checks = {c.name: c for c in logic.run_doctor(fc, which=lambda t: "/x", latency_samples=1)}
    assert not checks["clock skew"].ok and checks["clock skew"].detail == "server sent no Date header"
