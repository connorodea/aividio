"""/v1/publications (VS-12-003 slice 2): create from a job, review flow, duplicates, schedule and isolation."""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

import video_studio.api  # noqa: F401  (loads the app before its routers)
from video_studio import channels, publication_api, tenant_secrets
from video_studio.channels import ChannelConfig
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, Publication, session_scope
from video_studio.db import PublicationState as S
from video_studio.storage import job_dir

CH_A = "UC" + "a" * 22
CH_B = "UC" + "b" * 22
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=xyz"


def _channel(tenant_id, slug, yt=CH_A, **config):
    config.setdefault(
        "disclosures", {"synthetic_media": True, "description_notice": "Narrated with a synthetic voice."}
    )
    with session_scope() as db:
        return channels.create(db, uuid.UUID(tenant_id), slug, slug.title(), ChannelConfig(**config), yt).id


def _job(tenant_id, channel_id=None, status=JobStatus.SUCCEEDED, metadata=None, video=True, scored=True):
    with session_scope() as db:
        job = Job(
            tenant_id=uuid.UUID(tenant_id),
            topic="Automate invoice reminders",
            status=status,
            channel_profile_id=channel_id,
        )
        db.add(job)
        db.flush()
        job_id = job.id
    directory = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), job_id)
    directory.mkdir(parents=True, exist_ok=True)
    if video:
        (directory / "output.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + uuid.uuid4().bytes * 64)
    if metadata is not None:
        (directory / "metadata.json").write_text(json.dumps(metadata))
    if video and scored:
        _passing_scorecard(directory, tenant_id, job_id)
    return str(job_id)


def _passing_scorecard(directory, tenant_id, job_id):
    """A passing scorecard for this job's current file: the publish gate (VS-15-007) opens for it."""
    sha = hashlib.sha256((directory / "output.mp4").read_bytes()).hexdigest()
    card = {"schema": 1, "job_id": str(job_id), "status": "pass", "output_sha256": sha, "defects": []}
    card["human_verdict"] = {"verdict": "pending", "note": "", "at": None}
    (directory / "scorecard.json").write_text(json.dumps(card))


@pytest.fixture
def tenant(make_tenant):
    tenant_id, headers = make_tenant()
    return tenant_id, headers, str(_channel(tenant_id, f"op-{uuid.uuid4().hex[:6]}"))


def _create(client, headers, job_id, **body):
    return client.post("/v1/publications", json={"job_id": job_id, **body}, headers=headers)


def test_create_uses_job_metadata_channel_and_disclosure(client, tenant):
    tenant_id, h, ch = tenant
    meta = {"title": "Stop chasing invoices", "description": "Three steps.", "hashtags": ["#automation", "#ops"]}
    r = _create(client, h, _job(tenant_id, uuid.UUID(ch), metadata=meta))
    assert r.status_code == 201, r.text
    pub = r.json()
    assert pub["state"] == "draft" and pub["channel_id"] == ch and pub["metadata_version"] == 1
    assert pub["metadata"]["title"] == "Stop chasing invoices"
    assert pub["metadata"]["tags"] == ["automation", "ops"]
    assert pub["metadata"]["description"].endswith("Narrated with a synthetic voice.")
    assert pub["metadata"]["contains_synthetic_media"] is True
    assert pub["metadata"]["destination_channel_id"] == CH_A and pub["metadata"]["privacy"] == "private"
    assert len(pub["artifact_sha256"]) == 64 and pub["has_upload_session"] is False


def test_create_includes_transcript_chapters_tags_and_fits_5000_char_limit(client, tenant):
    tenant_id, h, ch = tenant
    meta = {
        "title": "Stop chasing invoices",
        "description": ("word " * 996).strip(),
        "hashtags": ["#shorts", "#video", "#clip"],
        "tags": ["invoices", "reminders"],
        "chapters": [
            {"start_ms": 0, "title": "Invoice Intake"},
            {"start_ms": 15_000, "title": "Due Dates"},
            {"start_ms": 30_000, "title": "Follow Ups"},
        ],
    }
    r = _create(client, h, _job(tenant_id, uuid.UUID(ch), metadata=meta))
    assert r.status_code == 201, r.text
    pub = r.json()
    assert pub["metadata"]["tags"] == ["invoices", "reminders"]
    assert len(pub["metadata"]["description"]) <= 5000
    assert "00:00 Invoice Intake\n00:15 Due Dates\n00:30 Follow Ups" in pub["metadata"]["description"]
    assert pub["metadata"]["description"].endswith("Narrated with a synthetic voice.")

    # Empty transcript tags stay empty rather than uploading padded hashtags.
    silent = {
        "title": "Silent clip",
        "description": "No spoken words.",
        "hashtags": ["#shorts", "#video", "#clip"],
        "tags": [],
        "chapters": [],
    }
    r2 = _create(client, h, _job(tenant_id, uuid.UUID(ch), metadata=silent))
    assert r2.status_code == 201, r2.text
    assert r2.json()["metadata"]["tags"] == []


def test_create_falls_back_to_topic_and_refuses_bad_jobs(client, tenant):
    tenant_id, h, ch = tenant
    r = _create(client, h, _job(tenant_id), channel_id=ch)
    assert r.status_code == 201 and r.json()["metadata"]["title"] == "Automate invoice reminders"
    assert _create(client, h, _job(tenant_id, status=JobStatus.RUNNING), channel_id=ch).status_code == 409
    assert _create(client, h, _job(tenant_id, video=False), channel_id=ch).status_code == 409
    # No channel on the job and none given.
    assert _create(client, h, _job(tenant_id)).status_code == 422


def test_job_made_for_one_channel_cannot_go_to_another(client, tenant):
    tenant_id, h, ch = tenant
    other = str(_channel(tenant_id, f"b-{uuid.uuid4().hex[:6]}", CH_B))
    job_id = _job(tenant_id, uuid.UUID(ch))
    r = _create(client, h, job_id, channel_id=other)
    assert r.status_code == 409 and "different channel" in r.text


def test_duplicate_intent_returns_the_existing_record(client, tenant):
    tenant_id, h, ch = tenant
    job_id = _job(tenant_id, uuid.UUID(ch))
    first = _create(client, h, job_id).json()
    again = _create(client, h, job_id)
    assert again.status_code == 409 and again.json()["detail"]["existing_id"] == first["id"]
    # After canceling, the same video may be planned again.
    assert client.post(f"/v1/publications/{first['id']}/cancel", headers=h).status_code == 200
    assert _create(client, h, job_id).status_code == 201


def test_review_flow_and_material_edit_drops_approval(client, tenant):
    tenant_id, h, ch = tenant
    pub = _create(client, h, _job(tenant_id, uuid.UUID(ch))).json()
    pid, sha = pub["id"], pub["artifact_sha256"]
    # Approval needs review first.
    assert (
        client.post(
            f"/v1/publications/{pid}/approve", json={"metadata_version": 1, "artifact_sha256": sha}, headers=h
        ).status_code
        == 409
    )
    assert client.post(f"/v1/publications/{pid}/submit", headers=h).json()["state"] == "awaiting_review"
    stale = client.post(
        f"/v1/publications/{pid}/approve", json={"metadata_version": 1, "artifact_sha256": "0" * 64}, headers=h
    )
    assert stale.status_code == 409 and "not the one" in stale.text
    ok = client.post(f"/v1/publications/{pid}/approve", json={"metadata_version": 1, "artifact_sha256": sha}, headers=h)
    assert ok.json()["state"] == "approved" and ok.json()["approved_metadata_version"] == 1
    # A no-op edit keeps the approval; a real one drops it.
    same = client.patch(f"/v1/publications/{pid}", json={"title": pub["metadata"]["title"]}, headers=h).json()
    assert same["state"] == "approved" and same["metadata_version"] == 1
    edited = client.patch(f"/v1/publications/{pid}", json={"title": "A sharper hook"}, headers=h).json()
    assert edited["state"] == "awaiting_review" and edited["metadata_version"] == 2
    assert edited["approved_metadata_version"] is None
    old = client.post(
        f"/v1/publications/{pid}/approve", json={"metadata_version": 1, "artifact_sha256": sha}, headers=h
    )
    assert old.status_code == 409 and "metadata changed" in old.text


def test_schedule_rules_and_local_display(client, make_tenant):
    tenant_id, h = make_tenant()
    ch = str(
        _channel(
            tenant_id,
            f"s-{uuid.uuid4().hex[:6]}",
            timezone="America/New_York",
            cadence={"days": ["tue"], "times": ["09:30"]},
        )
    )
    when = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    r = _create(client, h, _job(tenant_id, uuid.UUID(ch)), publish_at=when.isoformat())
    assert r.status_code == 201 and r.json()["publish_at_local"].endswith(("-04:00", "-05:00"))
    public = _create(client, h, _job(tenant_id, uuid.UUID(ch)), publish_at=when.isoformat(), privacy="public")
    assert public.status_code == 422 and "private" in public.text
    past = _create(client, h, _job(tenant_id, uuid.UUID(ch)), publish_at=(when - timedelta(days=9)).isoformat())
    assert past.status_code == 422
    both = _create(client, h, _job(tenant_id, uuid.UUID(ch)), publish_at=when.isoformat(), next_slot=True)
    assert both.status_code == 422
    slot = _create(client, h, _job(tenant_id, uuid.UUID(ch)), next_slot=True).json()
    local = datetime.fromisoformat(slot["publish_at_local"])
    assert local.strftime("%a %H:%M") == "Tue 09:30"
    # Clearing the schedule is a material edit.
    cleared = client.patch(f"/v1/publications/{slot['id']}", json={"publish_at": None}, headers=h).json()
    assert cleared["publish_at"] is None and cleared["metadata_version"] == 2


def test_next_slot_needs_a_cadence(client, tenant):
    tenant_id, h, ch = tenant
    r = _create(client, h, _job(tenant_id, uuid.UUID(ch)), next_slot=True)
    assert r.status_code == 422 and "cadence" in r.text


def test_cancel_after_youtube_has_the_video_explains_the_limit(client, tenant):
    tenant_id, h, ch = tenant
    pid = _create(client, h, _job(tenant_id, uuid.UUID(ch))).json()["id"]
    with session_scope() as db:
        db.execute(
            update(Publication)
            .where(Publication.id == uuid.UUID(pid))
            .values(state=S.SCHEDULED, external_video_id="abcDEF12345")
        )
    r = client.post(f"/v1/publications/{pid}/cancel", headers=h)
    assert r.status_code == 409 and "YouTube Studio" in r.text


def _needs_reconcile(tenant_id, pid, session=SESSION):
    sealed = tenant_secrets.seal(get_settings().signing_secret, uuid.UUID(tenant_id), session) if session else None
    with session_scope() as db:
        db.execute(
            update(Publication)
            .where(Publication.id == uuid.UUID(pid))
            .values(state=S.RECONCILIATION_REQUIRED, upload_session_sealed=sealed)
        )


def test_reconcile_and_resolve(client, tenant, monkeypatch):
    tenant_id, h, ch = tenant
    pid = _create(client, h, _job(tenant_id, uuid.UUID(ch))).json()["id"]
    _needs_reconcile(tenant_id, pid)
    seen = []
    monkeypatch.setattr(publication_api, "_probe", lambda uri, size: seen.append(uri) or ("complete", "vidXYZ12345"))
    r = client.post(f"/v1/publications/{pid}/reconcile", headers=h).json()
    assert seen == [SESSION] and r["state"] == "processing" and r["external_video_id"] == "vidXYZ12345"
    assert SESSION not in json.dumps(r)

    pid2 = _create(client, h, _job(tenant_id, uuid.UUID(ch))).json()["id"]
    _needs_reconcile(tenant_id, pid2, session=None)
    stays = client.post(f"/v1/publications/{pid2}/reconcile", headers=h).json()
    assert stays["state"] == "reconciliation_required" and "by hand" in stays["last_error"]
    bad = client.post(f"/v1/publications/{pid2}/resolve", json={}, headers=h)
    assert bad.status_code == 409
    absent = client.post(f"/v1/publications/{pid2}/resolve", json={"confirmed_absent": True}, headers=h).json()
    assert absent["state"] == "approved"


def test_tenant_and_channel_isolation(client, tenant, make_tenant):
    tenant_id, h, ch = tenant
    other_tenant, h2 = make_tenant()
    job_id = _job(tenant_id, uuid.UUID(ch))
    pid = _create(client, h, job_id).json()["id"]
    assert client.get(f"/v1/publications/{pid}", headers=h2).status_code == 404
    for path in ("submit", "cancel", "reconcile"):
        assert client.post(f"/v1/publications/{pid}/{path}", headers=h2).status_code == 404
    assert client.patch(f"/v1/publications/{pid}", json={"title": "x"}, headers=h2).status_code == 404
    assert client.get("/v1/publications", headers=h2).json() == []
    # Another tenant cannot publish this tenant's job, nor use this tenant's channel for its own job.
    assert _create(client, h2, job_id, channel_id=ch).status_code == 404
    assert _create(client, h2, _job(other_tenant), channel_id=ch).status_code == 404
    # Filters stay inside the tenant.
    second = str(_channel(tenant_id, f"c-{uuid.uuid4().hex[:6]}", CH_B))
    _create(client, h, _job(tenant_id, uuid.UUID(second)))
    mine = client.get("/v1/publications", params={"channel_id": ch}, headers=h).json()
    assert [p["id"] for p in mine] == [pid]
    assert {p["channel_id"] for p in client.get("/v1/publications", headers=h).json()} == {ch, second}
    assert client.get("/v1/publications", params={"state": "draft", "channel_id": second}, headers=h).json()


def test_metadata_error_does_not_echo_the_submitted_text(client, tenant):
    tenant_id, headers, cid = tenant
    marker = "SEC9-MARKER"  # short enough to fall inside pydantic's truncated input_value preview
    # A stored description is trimmed to fit (UPS-684); a request description over 5000 characters is refused,
    # and the error must not repeat it back.
    job = _job(tenant_id, cid, metadata={"title": "Ok", "description": "Fine."})
    r = _create(client, headers, job, description=marker + "x" * 5000)
    assert r.status_code == 422
    assert marker not in r.text
    assert "input_value" not in r.text
    assert isinstance(r.json()["detail"], list), r.text
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_reconcile_youtube_failure_is_not_echoed(client, tenant, monkeypatch):
    from video_studio.youtube import PublishError

    tenant_id, h, ch = tenant
    pid = _create(client, h, _job(tenant_id, uuid.UUID(ch))).json()["id"]
    _needs_reconcile(tenant_id, pid)

    def boom(uri, size):
        raise PublishError("lookup failed: SEC9-MARKER-do-not-echo-7f3a")

    monkeypatch.setattr(publication_api, "_probe", boom)
    r = client.post(f"/v1/publications/{pid}/reconcile", headers=h)
    assert r.status_code == 502
    assert "SEC9-MARKER" not in r.text
