"""API key self-service (PR-02): list, create, revoke and rotate a tenant's keys over /v1/keys."""

import io
import json
import logging
import stat
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from video_studio.db import ApiKey, get_engine, hash_key, session_scope

pytestmark = pytest.mark.db


@pytest.fixture
def audit_log():
    from video_studio import observability as obs

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(obs.JsonFormatter())
    logger = logging.getLogger("video_studio.audit")
    saved = logger.handlers, logger.propagate, logger.level
    logger.handlers, logger.propagate, logger.level = [handler], False, logging.INFO
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    logger.handlers, logger.propagate, logger.level = saved


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


def _new_key(client, headers) -> dict:
    r = client.post("/v1/keys", headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def test_list_shows_the_tenants_keys_and_never_a_secret(client, make_tenant):
    tenant_id, headers = make_tenant()
    raw = headers["Authorization"][7:]
    r = client.get("/v1/keys", headers=headers)
    assert r.status_code == 200
    (key,) = r.json()
    assert set(key) == {"id", "created_at", "revoked_at", "active", "current"}
    assert key["active"] is True and key["current"] is True and key["revoked_at"] is None
    with session_scope() as db:
        stored = db.execute(select(ApiKey).where(ApiKey.tenant_id == uuid.UUID(tenant_id))).scalar_one()
        assert key["id"] == str(stored.id)
        digest = stored.key_hash
    assert raw not in r.text and digest not in r.text and digest[:8] not in r.text


def test_list_is_scoped_to_the_tenant(client, make_tenant):
    _, mine = make_tenant("mine")
    _, theirs = make_tenant("theirs")
    _new_key(client, theirs)
    assert len(client.get("/v1/keys", headers=mine).json()) == 1
    assert len(client.get("/v1/keys", headers=theirs).json()) == 2


def test_create_returns_the_raw_key_once_and_it_works(client, make_tenant):
    _, headers = make_tenant()
    made = _new_key(client, headers)
    raw = made["api_key"]
    assert raw.startswith("vs_") and made["active"] is True and made["current"] is False
    with session_scope() as db:
        stored = db.get(ApiKey, uuid.UUID(made["id"]))
        assert stored.key_hash == hash_key(raw)  # only the hash is kept
    listed = client.get("/v1/keys", headers=_bearer(raw)).json()
    assert raw not in json.dumps(listed)
    assert {k["id"] for k in listed if k["current"]} == {made["id"]}


def test_revoke_then_the_revoked_key_gets_401(client, make_tenant):
    _, headers = make_tenant()
    new = _new_key(client, headers)
    old_id = next(k["id"] for k in client.get("/v1/keys", headers=headers).json() if k["current"])
    r = client.post(f"/v1/keys/{old_id}/revoke", headers=_bearer(new["api_key"]))
    assert r.status_code == 200, r.text
    assert r.json()["active"] is False and r.json()["revoked_at"]
    assert client.get("/v1/keys", headers=headers).status_code == 401
    assert client.get("/v1/keys", headers=_bearer(new["api_key"])).status_code == 200


def test_revoking_an_already_revoked_key_changes_nothing(client, make_tenant):
    _, headers = make_tenant()
    new = _new_key(client, headers)
    other = _new_key(client, headers)
    first = client.post(f"/v1/keys/{other['id']}/revoke", headers=_bearer(new["api_key"])).json()
    again = client.post(f"/v1/keys/{other['id']}/revoke", headers=_bearer(new["api_key"]))
    assert again.status_code == 200 and again.json()["revoked_at"] == first["revoked_at"]


def test_another_tenants_key_is_404(client, make_tenant):
    _, mine = make_tenant("mine")
    _, theirs = make_tenant("theirs")
    _new_key(client, theirs)  # theirs has a spare key, so only tenancy can refuse the call
    their_id = client.get("/v1/keys", headers=theirs).json()[0]["id"]
    assert client.post(f"/v1/keys/{their_id}/revoke", headers=mine).status_code == 404
    assert client.post(f"/v1/keys/{uuid.uuid4()}/revoke", headers=mine).status_code == 404
    assert client.get("/v1/keys", headers=theirs).status_code == 200


def test_revoking_the_key_in_use_needs_confirm_self(client, make_tenant):
    _, headers = make_tenant()
    _new_key(client, headers)  # a spare, so the last-key rule does not apply
    mine = next(k["id"] for k in client.get("/v1/keys", headers=headers).json() if k["current"])
    r = client.post(f"/v1/keys/{mine}/revoke", headers=headers)
    assert r.status_code == 409 and "confirm_self" in r.json()["detail"]
    assert client.get("/v1/keys", headers=headers).status_code == 200  # still valid
    r = client.post(f"/v1/keys/{mine}/revoke", params={"confirm_self": "true"}, headers=headers)
    assert r.status_code == 200
    assert client.get("/v1/keys", headers=headers).status_code == 401


def test_the_last_active_key_cannot_be_revoked(client, make_tenant):
    _, headers = make_tenant()
    mine = client.get("/v1/keys", headers=headers).json()[0]["id"]
    r = client.post(f"/v1/keys/{mine}/revoke", params={"confirm_self": "true"}, headers=headers)
    assert r.status_code == 409 and "last active key" in r.json()["detail"]
    assert client.get("/v1/keys", headers=headers).status_code == 200


def test_active_keys_are_capped(client, make_tenant, monkeypatch):
    from video_studio import api

    monkeypatch.setattr(api, "MAX_ACTIVE_KEYS", 2)
    _, headers = make_tenant()
    _new_key(client, headers)
    r = client.post("/v1/keys", headers=headers)
    assert r.status_code == 409 and "revoke one" in r.json()["detail"]


def test_create_and_revoke_write_audit_events_without_secrets(client, make_tenant, audit_log):
    _, headers = make_tenant()
    new = _new_key(client, headers)
    client.post(f"/v1/keys/{new['id']}/revoke", headers=headers)
    events = {e["msg"]: e for e in audit_log() if e["msg"].startswith("api_key.")}
    assert events["api_key.created"]["credential_id"] == new["id"]
    assert events["api_key.revoked"]["credential_id"] == new["id"]
    assert events["api_key.revoked"]["self_revoke"] is False
    assert new["api_key"] not in json.dumps(audit_log())


def test_operator_revoke_key_command(client, make_tenant, capsys, audit_log):
    from video_studio import cli

    tenant_id, headers = make_tenant()
    with session_scope() as db:
        key_id = str(db.execute(select(ApiKey.id).where(ApiKey.tenant_id == uuid.UUID(tenant_id))).scalar_one())
    assert cli.main(["revoke-key", key_id]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == key_id and out["tenant_id"] == tenant_id and out["revoked_at"]
    assert out["active_keys_left"] == 0
    with session_scope() as db:
        assert db.get(ApiKey, uuid.UUID(key_id)).revoked_at is not None
    assert client.get("/v1/keys", headers=headers).status_code == 401
    assert client.get("/v1/account", headers=headers).status_code == 401
    (revoked_event,) = [e for e in audit_log() if e["msg"] == "api_key.revoked"]
    assert (
        revoked_event["credential_id"] == key_id
        and revoked_event["via"] == "operator"
        and revoked_event["tenant"] == tenant_id
    )
    assert cli.main(["revoke-key", str(uuid.uuid4())]) == 1
    assert cli.main(["revoke-key", "not-a-uuid"]) == 2


def test_operator_create_key_command(client, make_tenant, capsys, audit_log):
    from video_studio import cli

    tenant_id, _ = make_tenant()
    assert cli.main(["create-key", tenant_id]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tenant_id"] == tenant_id and out["api_key"].startswith("vs_")
    (event_row,) = [e for e in audit_log() if e["msg"] == "api_key.created"]
    assert (
        event_row["credential_id"] == out["id"] and event_row["via"] == "operator" and event_row["tenant"] == tenant_id
    )
    assert out["api_key"] not in json.dumps(audit_log())
    assert client.get("/v1/keys", headers=_bearer(out["api_key"])).status_code == 200
    assert cli.main(["create-key", str(uuid.uuid4())]) == 1


def test_rotate_returns_new_key_once_and_invalidates_old_key_immediately(client, make_tenant, audit_log):
    _, headers = make_tenant()
    old_raw = headers["Authorization"][7:]
    old_id = client.get("/v1/keys", headers=headers).json()[0]["id"]

    r = client.post(f"/v1/keys/{old_id}/rotate", headers=headers)
    assert r.status_code == 201, r.text
    rotated = r.json()
    new_raw = rotated["api_key"]
    assert new_raw.startswith("vs_") and new_raw != old_raw
    assert rotated["id"] != old_id and rotated["active"] is True and rotated["current"] is False
    assert rotated["revoked_at"] is None

    # Old key fails auth immediately on every authenticated endpoint; new key works at once.
    assert client.get("/v1/keys", headers=headers).status_code == 401
    assert client.get("/v1/account", headers=headers).status_code == 401
    list_resp = client.get("/v1/keys", headers=_bearer(new_raw))
    assert list_resp.status_code == 200
    by_id = {k["id"]: k for k in list_resp.json()}
    assert by_id[old_id]["active"] is False and by_id[old_id]["revoked_at"] is not None
    assert by_id[rotated["id"]]["active"] is True and by_id[rotated["id"]]["current"] is True

    # Full key is never shown again on list, nor its hash or prefix.
    new_digest = hash_key(new_raw)
    assert new_raw not in list_resp.text and old_raw not in list_resp.text
    assert new_digest not in list_resp.text and new_digest[:8] not in list_resp.text

    events = [e for e in audit_log() if e["msg"].startswith("api_key.")]
    by_msg = {e["msg"]: e for e in events}
    assert by_msg["api_key.created"]["credential_id"] == rotated["id"]
    assert by_msg["api_key.created"]["rotated_from"] == old_id
    assert by_msg["api_key.revoked"]["credential_id"] == old_id
    assert by_msg["api_key.revoked"]["self_revoke"] is True
    assert by_msg["api_key.revoked"]["replaced_by"] == rotated["id"]
    assert new_raw not in json.dumps(events) and old_raw not in json.dumps(events)


def test_rotate_works_at_active_key_cap_and_enforces_tenant_isolation(client, make_tenant, monkeypatch):
    from video_studio import api

    monkeypatch.setattr(api, "MAX_ACTIVE_KEYS", 2)
    _, mine = make_tenant("mine")
    _, theirs = make_tenant("theirs")
    second = _new_key(client, mine)
    assert client.post("/v1/keys", headers=mine).status_code == 409

    # Rotating an active key at the cap replaces 1-for-1 and succeeds.
    r = client.post(f"/v1/keys/{second['id']}/rotate", headers=mine)
    assert r.status_code == 201, r.text
    replacement = r.json()
    assert client.get("/v1/keys", headers=_bearer(second["api_key"])).status_code == 401
    assert client.get("/v1/keys", headers=_bearer(replacement["api_key"])).status_code == 200
    active_ids = [k["id"] for k in client.get("/v1/keys", headers=mine).json() if k["active"]]
    assert len(active_ids) == 2 and replacement["id"] in active_ids

    # Rotating an already-revoked key is refused with 409 so it cannot mint past MAX_ACTIVE_KEYS.
    again = client.post(f"/v1/keys/{second['id']}/rotate", headers=mine)
    assert again.status_code == 409 and "revoked" in again.json()["detail"]

    # Another tenant cannot rotate my key (active or revoked) or probe unknown ids: all return 404.
    assert client.post(f"/v1/keys/{replacement['id']}/rotate", headers=theirs).status_code == 404
    assert client.post(f"/v1/keys/{second['id']}/rotate", headers=theirs).status_code == 404
    assert client.post(f"/v1/keys/{uuid.uuid4()}/rotate", headers=theirs).status_code == 404
    assert client.get("/v1/keys", headers=_bearer(replacement["api_key"])).status_code == 200


def test_key_revoked_mid_request_before_tenant_lock_cannot_mutate_keys(client, make_tenant):
    tenant_id, headers = make_tenant()
    key_id = uuid.UUID(client.get("/v1/keys", headers=headers).json()[0]["id"])
    fixed_revoked_at = datetime(2026, 11, 9, 12, 0, 0, tzinfo=UTC)
    fired = False

    def revoke_concurrently(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal fired
        if not fired and "FOR UPDATE" in statement.upper():
            fired = True
            with session_scope() as other_db:
                row = other_db.get(ApiKey, key_id)
                row.revoked_at = fixed_revoked_at

    eng = get_engine()
    event.listen(eng, "before_cursor_execute", revoke_concurrently)
    try:
        r = client.post("/v1/keys", headers=headers)
    finally:
        event.remove(eng, "before_cursor_execute", revoke_concurrently)

    assert fired is True
    assert r.status_code == 401
    with session_scope() as db:
        keys = db.execute(select(ApiKey).where(ApiKey.tenant_id == uuid.UUID(tenant_id))).scalars().all()
        assert len(keys) == 1 and keys[0].revoked_at == fixed_revoked_at


def test_cli_keys_rotate_end_to_end_invalidates_old_key_even_at_cap(client, make_tenant, tmp_path, monkeypatch):
    from video_studio import api, cli
    from video_studio.client import Client, ClientConfig

    monkeypatch.setattr(api, "MAX_ACTIVE_KEYS", 1)
    _, headers = make_tenant()
    old_raw = headers["Authorization"][7:]
    cfg_file = tmp_path / "cli-config.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_file)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    ClientConfig("http://testserver", old_raw).save()

    def build_client(url: str, key: str) -> Client:
        def forward(req: httpx.Request) -> httpx.Response:
            r = client.request(req.method, str(req.url), headers=dict(req.headers), content=req.content)
            return httpx.Response(r.status_code, headers=dict(r.headers), content=r.content)

        http = httpx.Client(
            transport=httpx.MockTransport(forward),
            base_url=url,
            headers={"Authorization": f"Bearer {key}"},
        )
        return Client(ClientConfig(url, key), http=http)

    monkeypatch.setattr(cli, "_client", lambda: build_client(*(lambda c: (c.url, c.api_key))(ClientConfig.load())))
    monkeypatch.setattr(cli, "_client_for", build_client)

    assert cli.main(["keys", "rotate", "--yes"]) == 0
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    saved_key = json.loads(cfg_file.read_text())["api_key"]
    assert saved_key.startswith("vs_") and saved_key != old_raw
    assert client.get("/v1/keys", headers=headers).status_code == 401
    assert client.get("/v1/keys", headers=_bearer(saved_key)).status_code == 200


def test_cli_keys_rotate_at_cap_recovers_new_key_when_save_fails(client, make_tenant, tmp_path, capsys, monkeypatch):
    import re

    from video_studio import api, cli
    from video_studio.client import Client, ClientConfig

    monkeypatch.setattr(api, "MAX_ACTIVE_KEYS", 1)
    _, headers = make_tenant()
    old_raw = headers["Authorization"][7:]
    cfg_file = tmp_path / "cli-config.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_file)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    ClientConfig("http://testserver", old_raw).save()

    def build_client(url: str, key: str) -> Client:
        def forward(req: httpx.Request) -> httpx.Response:
            r = client.request(req.method, str(req.url), headers=dict(req.headers), content=req.content)
            return httpx.Response(r.status_code, headers=dict(r.headers), content=r.content)

        http = httpx.Client(
            transport=httpx.MockTransport(forward),
            base_url=url,
            headers={"Authorization": f"Bearer {key}"},
        )
        return Client(ClientConfig(url, key), http=http)

    monkeypatch.setattr(cli, "_client", lambda: build_client(*(lambda c: (c.url, c.api_key))(ClientConfig.load())))
    monkeypatch.setattr(cli, "_client_for", build_client)
    monkeypatch.setattr(ClientConfig, "save", lambda self: (_ for _ in ()).throw(OSError("disk full")))
    capsys.readouterr()

    assert cli.main(["keys", "rotate", "--yes"]) == 1
    out_capture = capsys.readouterr()
    tokens = re.findall(r"vs_[A-Za-z0-9_-]+", out_capture.err)
    assert len(tokens) == 1
    recovered_key = tokens[0]
    assert recovered_key != old_raw
    assert "vs_" not in out_capture.out
    assert json.loads(cfg_file.read_text())["api_key"] == old_raw
    assert client.get("/v1/keys", headers=headers).status_code == 401
    assert client.get("/v1/keys", headers=_bearer(recovered_key)).status_code == 200


def test_concurrent_rotate_and_revoke_serialize_under_tenant_lock(database, make_tenant):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    from video_studio.api import app

    tenant_id, headers = make_tenant()
    with TestClient(app) as setup_client:
        old_id = setup_client.get("/v1/keys", headers=headers).json()[0]["id"]

    barrier = threading.Barrier(2)

    def attempt_rotate() -> tuple[int, dict]:
        with TestClient(app) as tc:
            barrier.wait(timeout=10)
            r = tc.post(f"/v1/keys/{old_id}/rotate", headers=headers)
            return r.status_code, r.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt_rotate(), range(2)))

    codes = sorted(code for code, _ in results)
    assert codes in ([201, 401], [201, 409]), results
    winner = next(body for code, body in results if code == 201)
    with session_scope() as db:
        active = (
            db.execute(select(ApiKey).where(ApiKey.tenant_id == uuid.UUID(tenant_id), ApiKey.revoked_at.is_(None)))
            .scalars()
            .all()
        )
        assert [str(k.id) for k in active] == [winner["id"]]


def test_operator_commands_do_not_audit_or_print_when_commit_fails(make_tenant, capsys, audit_log, monkeypatch):
    from video_studio import cli
    from video_studio import db as db_mod

    tenant_id, _ = make_tenant()
    with session_scope() as s:
        key_id = str(s.execute(select(ApiKey.id).where(ApiKey.tenant_id == uuid.UUID(tenant_id))).scalar_one())

    real_sessionmaker = db_mod._sessionmaker()

    def failing_scope():
        from contextlib import contextmanager

        @contextmanager
        def _scope():
            sess = real_sessionmaker()
            try:
                yield sess
                raise OperationalError("COMMIT", {}, Exception("connection lost"))
            finally:
                sess.rollback()
                sess.close()

        return _scope()

    monkeypatch.setattr(db_mod, "session_scope", failing_scope)
    with pytest.raises(OperationalError):
        cli.main(["create-key", tenant_id])
    with pytest.raises(OperationalError):
        cli.main(["revoke-key", key_id])
    assert capsys.readouterr().out == ""
    assert [e for e in audit_log() if e["msg"].startswith("api_key.")] == []
