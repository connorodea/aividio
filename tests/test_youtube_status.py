"""youtube.video_status / credentials_from (VS-12-003): errors are googleapiclient's real HttpError objects."""

import json

import httplib2
import pytest
from googleapiclient.errors import HttpError

from video_studio import youtube
from video_studio.youtube import PublishError


def _http_error(status: int, reason: str) -> HttpError:
    body = json.dumps({"error": {"code": status, "errors": [{"reason": reason}], "message": reason}}).encode()
    return HttpError(httplib2.Response({"status": status}), body)


class _Service:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def videos(self):
        return self

    def list(self, **kwargs):
        self.calls.append(kwargs)
        return self

    def execute(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _status(outcome, ids=("a1", "b2")):
    service = _Service(outcome)
    return youtube.video_status(object(), list(ids), service_factory=lambda creds: service), service


def test_lists_status_and_processing_for_the_given_ids_only():
    items = [{"id": "a1", "status": {"uploadStatus": "processed"}}, {"kind": "youtube#video"}]
    result, service = _status({"items": items})
    assert result == {"a1": items[0]}  # b2 is absent: YouTube did not list it
    assert service.calls == [{"part": "status,processingDetails", "id": "a1,b2", "maxResults": 50}]


def test_no_ids_makes_no_call():
    assert youtube.video_status(object(), [], service_factory=lambda c: pytest.fail("called")) == {}


def test_more_than_fifty_ids_is_a_caller_bug():
    with pytest.raises(ValueError):
        youtube.video_status(object(), [f"v{i}" for i in range(51)], service_factory=lambda c: None)


@pytest.mark.parametrize(
    ("error", "kind", "retryable"),
    [
        (_http_error(401, "authError"), "auth", False),
        (_http_error(403, "quotaExceeded"), "quota", True),
        (_http_error(403, "rateLimitExceeded"), "network", True),
        (_http_error(503, "backendError"), "network", True),
        (_http_error(400, "invalidParameter"), "rejected", False),
        (httplib2.ServerNotFoundError("dns"), "network", True),
        (TimeoutError("read timed out"), "network", True),
    ],
)
def test_failures_are_classified_and_never_return_a_partial_result(error, kind, retryable):
    with pytest.raises(PublishError) as err:
        _status(error)
    assert err.value.kind == kind and err.value.retryable is retryable


def test_refresh_failure_is_auth():
    from google.auth.exceptions import RefreshError

    with pytest.raises(PublishError) as err:
        _status(RefreshError("invalid_grant"))
    assert err.value.kind == "auth"


def test_programming_errors_propagate():
    with pytest.raises(KeyError):
        _status(KeyError("bug"))


def test_credentials_from_authorized_user_info():
    info = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}
    creds = youtube.credentials_from(info)
    assert creds.refresh_token == "rt" and set(youtube.SCOPES) <= set(creds.scopes)
    with pytest.raises(PublishError) as err:
        youtube.credentials_from({"client_id": "cid"})
    assert err.value.kind == "auth" and "cid" not in str(err.value)
