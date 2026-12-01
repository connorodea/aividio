"""Contract tests through the public adapter and its production PostgreSQL query."""

import base64
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from video_studio.db import StudioProject, session_scope

PATH = "/v1/descript/projects"
STAMP = datetime(2026, 3, 15, 12, tzinfo=UTC)


def _project(tenant_id, name, folder="/", created=STAMP, updated=STAMP, **fields):
    project_id = uuid4()
    with session_scope() as db:
        db.add(
            StudioProject(
                id=project_id,
                tenant_id=UUID(tenant_id),
                name=name,
                folder=folder,
                created_at=created,
                updated_at=updated,
                **fields,
            )
        )
    return str(project_id)


def _list(client, headers, **params):
    response = client.get(PATH, headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_project_visibility_and_public_shape(client, make_tenant):
    own, headers = make_tenant()
    other, other_headers = make_tenant()
    assert _list(client, other_headers) == {"data": [], "pagination": {}}
    visible = _project(own, "A cut", transcript={"private": "words"})
    _project(other, "Other cut")
    _project(own, "Old cut", deleted_at=STAMP)
    assert _list(client, headers) == {
        "data": [
            {"id": visible, "name": "A cut", "created_at": "2026-03-15T12:00:00Z", "updated_at": "2026-03-15T12:00:00Z"}
        ],
        "pagination": {},
    }
    response = client.get(PATH)
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"
    assert response.headers["www-authenticate"] == "Bearer"


def test_project_name_and_direct_folder(client, make_tenant):
    tenant, headers = make_tenant()
    folder = "/Clients/Acme"
    needle = r"50%_a/b\c"
    visible = _project(tenant, needle.upper(), folder)
    _project(tenant, r"50XXa/b\c", folder, transcript={"text": needle})
    _project(tenant, needle, folder + "/Archive")
    root_id = _project(tenant, "Root project")
    page = _list(client, headers, name=needle, folder_path="Clients//Acme/")
    assert [(p["id"], p["folder_path"]) for p in page["data"]] == [(visible, "Clients/Acme")]
    assert [p["id"] for p in _list(client, headers, folder_path="/")["data"]] == [root_id]


def test_project_time_windows_and_order(client, make_tenant):
    tenant, headers = make_tenant()
    hour = timedelta(hours=1)
    a = _project(tenant, "B", created=STAMP - hour, updated=STAMP + hour)
    b = _project(tenant, "C", created=STAMP, updated=STAMP)
    c = _project(tenant, "A", created=STAMP + hour, updated=STAMP + hour * 2)

    def ids(**params):
        return [p["id"] for p in _list(client, headers, **params)["data"]]

    assert ids() == [c, b, a]
    assert ids(sort="name", direction="asc") == [c, a, b]
    assert ids(sort="updated_at", direction="asc") == [b, a, c]
    assert ids(created_after="2026-03-15T07:00:00-05:00") == [c]
    assert ids(created_before="2026-03-15T12:00:00Z") == [a]
    assert ids(updated_after="2026-03-15T12:00:00Z", updated_before="2026-03-15T14:00:00Z") == [a]


@pytest.mark.parametrize("sort", ["name", "created_at", "updated_at"])
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_pagination_with_ties_and_deleted_anchor(client, make_tenant, sort, direction):
    tenant, headers = make_tenant()
    ids = sorted((_project(tenant, "Same", folder="/Team") for _ in range(4)), reverse=direction == "desc")
    params = dict(sort=sort, direction=direction, name="same", folder_path="Team", created_after="2026-01-01T00:00:00Z")
    page = _list(client, headers, limit=2, **params)
    assert [r["id"] for r in page["data"]] == ids[:2]
    with session_scope() as db:
        db.get_one(StudioProject, UUID(ids[1])).deleted_at = STAMP
    params.update(name="SAME", folder_path="/Team/", created_after="2026-01-01T01:00:00+01:00")
    page = _list(client, headers, cursor=page["pagination"]["next_cursor"], limit=100, **params)
    assert [r["id"] for r in page["data"]] == ids[2:]
    assert page["pagination"] == {}


def test_cursor_scope_and_integrity(client, make_tenant):
    tenant, headers = make_tenant()
    _, other_headers = make_tenant()
    for _ in range(2):
        _project(tenant, "A")
    cursor = _list(client, headers, limit=1)["pagination"]["next_cursor"]
    for changes in (
        {"name": "A"},
        {"direction": "asc"},
        {"sort": "updated_at"},
        {"folder_path": "/"},
        {"updated_before": "2026-04-01T00:00:00Z"},
    ):
        assert client.get(PATH, headers=headers, params={"cursor": cursor, **changes}).status_code == 400
    assert client.get(PATH, headers=other_headers, params={"cursor": cursor}).status_code == 400
    tampered = base64.urlsafe_b64encode(base64.urlsafe_b64decode(cursor)[:-2] + b'8"]').decode()
    assert client.get(PATH, headers=headers, params={"cursor": tampered}).status_code == 400


@pytest.mark.parametrize(
    "params",
    [
        {"created_by": "me"},
        {"created_by": str(UUID(int=1))},
        {"sort": "last_viewed_at"},
        {"sort": "folder_path"},
        {"direction": "next"},
        {"limit": 0},
        {"limit": 101},
        {"folder_path": "../Team"},
        {"name": "x\0y"},
        {"created_after": "0"},
        {"updated_before": "2026-03-15"},
        {"updated_after": "2026-03-15T12:00:00"},
        {"created_before": "0001-01-01T00:00:00+01:00"},
        {"cursor": "?"},
        {"cursor": ""},
    ],
)
def test_invalid_and_unsupported_queries(client, make_tenant, params):
    _, headers = make_tenant()
    response = client.get(PATH, headers=headers, params=params)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_input"


@pytest.mark.parametrize("value", [0, None, {}, "not-a-date", "2026-01-01T12:00:00", "0001-01-01T00:00:00+01:00"])
def test_cursor_requires_valid_timestamp_position(value):
    from fastapi import HTTPException

    from video_studio.descript_pagination import _signature, decode_cursor

    scope = b"filters"
    position = json.dumps([value, str(uuid4())]).encode()
    cursor = base64.urlsafe_b64encode(_signature(scope, position) + position).decode()
    with pytest.raises(HTTPException) as error:
        decode_cursor(cursor, scope, "created_at")
    assert error.value.status_code == 400


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("2026-11-30X12:00:00Z", 400),
        ("2026-11-30T12:00:00+00:63", 400),
        ("2026-11-30t12:00:00z", 200),
        ("2026-11-30T12:00:00.123-07:00", 200),
    ],
)
def test_date_time_contract(client, make_tenant, stamp, expected):
    _, headers = make_tenant("Date filters")
    assert client.get("/v1/descript/projects", params={"created_after": stamp}, headers=headers).status_code == expected


def test_rate_limit_headers_report_the_actual_bucket(client, make_tenant, monkeypatch):
    from video_studio import api, ratelimit

    _, headers = make_tenant("Limit headers")
    monkeypatch.setitem(ratelimit.LIMITS, "read", ratelimit.Limit(1, 0.01))
    monkeypatch.setattr(api, "_LIMITER", ratelimit.MemoryRateLimiter())
    assert client.get("/v1/descript/projects", headers=headers).status_code == 200
    denied = client.get("/v1/descript/projects", headers=headers)
    assert denied.status_code == 429
    assert int(denied.headers["Retry-After"]) > 0
    assert denied.headers["X-RateLimit-Remaining"] == "0"
    assert denied.headers["X-RateLimit-Consumed"] == "1"
