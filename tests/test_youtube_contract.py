"""upload() against the real google-api-python-client request machinery.

The other YouTube tests replace ``request.next_chunk()`` with scripted tuples, so they can only check what the
script author believed Google returns. Here the real ``HttpRequest`` / ``MediaFileUpload`` run unchanged and only
the HTTP transport is faked, at the level of the resumable-upload protocol (initiate -> 308 Resume Incomplete ->
200 with the video resource). If ``upload()`` misreads the ``(status, body)`` contract, these tests fail.
"""

from __future__ import annotations

import json

import httplib2
import pytest
from googleapiclient.discovery import build

from video_studio import youtube as yt
from video_studio.youtube import PublishError, upload

SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=fake-session"
CHUNK = 256 * 1024  # resumable chunks must be multiples of 256 KiB


class Transport:
    """httplib2.Http stand-in: replays scripted responses (or raises scripted errors) and records requests."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[tuple[str, str, dict]] = []

    def request(self, uri, method="GET", body=None, headers=None, redirections=5, connection_type=None):
        self.requests.append((method, uri, dict(headers or {})))
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        status, headers_out, content = step
        resp = httplib2.Response({"status": str(status), **headers_out})
        return resp, content


def _initiate():
    return 200, {"location": SESSION}, b""


def _resume_incomplete(last_byte: int):
    return 308, {"range": f"bytes=0-{last_byte}"}, b""


def _done(video_id: str = "dQw4w9WgXcQ"):
    return 200, {"content-type": "application/json"}, json.dumps({"id": video_id, "kind": "youtube#video"}).encode()


def _error(status: int, reason: str):
    body = {"error": {"code": status, "errors": [{"reason": reason}], "message": reason}}
    return status, {"content-type": "application/json"}, json.dumps(body).encode()


def _video(tmp_path, size: int):
    p = tmp_path / "v.mp4"
    p.write_bytes(b"\x01" * size)
    return p


def _factory(transport):
    def factory(creds):
        return build("youtube", "v3", http=transport, static_discovery=True, cache_discovery=False)

    return factory


def _upload(tmp_path, transport, size, **kwargs):
    kwargs.setdefault("sleep", lambda s: None)
    return upload(
        None,
        _video(tmp_path, size),
        yt.build_metadata("short", "t", "d", [], "private"),
        chunk_size=CHUNK,
        service_factory=_factory(transport),
        **kwargs,
    )


def test_multi_chunk_upload_returns_the_real_video_id(tmp_path):
    size = CHUNK * 2 + 10
    transport = Transport(
        [_initiate(), _resume_incomplete(CHUNK - 1), _resume_incomplete(2 * CHUNK - 1), _done("abc123")]
    )
    seen: list[float] = []
    sessions: list[str] = []

    video_id = _upload(tmp_path, transport, size, progress=seen.append, on_session=sessions.append)

    assert video_id == "abc123"
    assert seen == [CHUNK / size, 2 * CHUNK / size, 1.0]
    assert sessions == [SESSION]
    methods = [m for m, _, _ in transport.requests]
    assert methods == ["POST", "PUT", "PUT", "PUT"]  # one session, three chunks
    assert transport.steps == []


def test_single_chunk_upload(tmp_path):
    transport = Transport([_initiate(), _done("one")])
    assert _upload(tmp_path, transport, 100) == "one"


def test_dropped_connection_resumes_the_same_session(tmp_path):
    """A transport error mid-upload: the library asks YouTube how many bytes it holds and continues.
    No second session is opened, so no second video can appear."""
    size = CHUNK * 2
    transport = Transport(
        [
            _initiate(),
            _resume_incomplete(CHUNK - 1),
            ConnectionResetError("reset by peer"),
            _resume_incomplete(CHUNK - 1),  # answer to the status query (PUT bytes */size)
            _done("resumed"),
        ]
    )
    naps: list[float] = []
    assert _upload(tmp_path, transport, size, sleep=naps.append) == "resumed"
    assert naps == [1]
    posts = [r for r in transport.requests if r[0] == "POST"]
    assert len(posts) == 1
    status_query = transport.requests[3]
    assert status_query[0] == "PUT" and status_query[2]["Content-Range"] == f"bytes */{size}"


def test_server_error_on_a_chunk_is_retried_in_the_same_session(tmp_path):
    transport = Transport([_initiate(), _error(503, "backendError"), (308, {}, b""), _done("ok")])
    naps: list[float] = []
    assert _upload(tmp_path, transport, 100, sleep=naps.append) == "ok"
    assert naps == [1]
    assert sum(1 for r in transport.requests if r[0] == "POST") == 1


def test_lost_final_response_is_flagged_outcome_unknown(tmp_path):
    """Every chunk attempt fails after the session opened: YouTube may hold the whole file."""
    steps = [_initiate()] + [ConnectionResetError("reset")] + [TimeoutError("timed out")] * (yt._MAX_RETRIES * 2)
    transport = Transport(steps)
    with pytest.raises(PublishError) as exc:
        _upload(tmp_path, transport, 100)
    assert exc.value.kind == "network"
    assert exc.value.retryable is True
    assert exc.value.outcome_unknown is True
    assert "check the channel" in str(exc.value)


def test_quota_exhausted_when_opening_the_session(tmp_path):
    transport = Transport([_error(403, "quotaExceeded")])
    naps: list[float] = []
    with pytest.raises(PublishError) as exc:
        _upload(tmp_path, transport, 100, sleep=naps.append)
    assert exc.value.kind == "quota"
    assert exc.value.retryable is True
    assert exc.value.outcome_unknown is False  # no session was opened
    assert naps == []


def test_expired_credentials_mid_upload_are_not_retried(tmp_path):
    transport = Transport([_initiate(), _error(401, "authError")])
    naps: list[float] = []
    with pytest.raises(PublishError) as exc:
        _upload(tmp_path, transport, 100, sleep=naps.append)
    assert exc.value.kind == "auth"
    assert exc.value.retryable is False
    assert "youtube login" in str(exc.value)
    assert naps == []


def test_permanent_rejection_is_not_retried(tmp_path):
    transport = Transport([_error(400, "invalidTitle")])
    with pytest.raises(PublishError) as exc:
        _upload(tmp_path, transport, 100)
    assert exc.value.kind == "rejected"
    assert exc.value.retryable is False
    assert "invalidTitle" in str(exc.value)


def test_completed_upload_without_an_id_is_flagged(tmp_path):
    transport = Transport([_initiate(), (200, {"content-type": "application/json"}, b'{"kind": "youtube#video"}')])
    with pytest.raises(PublishError) as exc:
        _upload(tmp_path, transport, 100)
    assert exc.value.kind == "bad_response"
    assert exc.value.outcome_unknown is True


def test_programming_errors_propagate_and_are_not_retried(tmp_path):
    transport = Transport([_initiate(), TypeError("bug: bad argument")])
    naps: list[float] = []
    with pytest.raises(TypeError):
        _upload(tmp_path, transport, 100, sleep=naps.append)
    assert naps == []
    assert len(transport.requests) == 2


def test_refresh_error_maps_to_auth(tmp_path):
    from google.auth.exceptions import RefreshError

    transport = Transport([RefreshError("invalid_grant")])
    with pytest.raises(PublishError) as exc:
        _upload(tmp_path, transport, 100)
    assert exc.value.kind == "auth"
    assert exc.value.retryable is False
    assert "invalid_grant" not in str(exc.value)
