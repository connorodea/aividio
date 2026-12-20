"""/v1/jobs/{id}/scorecard (VS-15-007): scoring, verdicts, tenant isolation, and the publish gate over HTTP."""

import uuid

import pytest

import video_studio.api  # noqa: F401  (loads the app before its routers)
from tests.test_scorecard import SRT, _make_video, _measured_reference
from video_studio import channels, scorecard
from video_studio.channels import ChannelConfig
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, session_scope
from video_studio.intel.profile import assemble_profile, save_profile
from video_studio.storage import job_dir

CH_A = "UC" + "a" * 22


@pytest.fixture(scope="module")
def cut_video(tmp_path_factory):
    return _make_video(
        tmp_path_factory.mktemp("scorecard_api_media") / "cut.mp4", ["red", "blue", "green", "yellow", "white"]
    )


@pytest.fixture
def tenant(make_tenant):
    tenant_id, headers = make_tenant()
    with session_scope() as db:
        profile = channels.create(
            db,
            uuid.UUID(tenant_id),
            f"op-{uuid.uuid4().hex[:6]}",
            "Op",
            ChannelConfig(disclosures={"synthetic_media": True, "description_notice": "Narrated."}),
            CH_A,
        )
        channel_id = profile.id
    return tenant_id, headers, channel_id


def _job(tenant_id, channel_id, video, status=JobStatus.SUCCEEDED):
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic="Ocean tides", status=status, channel_profile_id=channel_id)
        db.add(job)
        db.flush()
        job_id = job.id
    folder = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), job_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "output.mp4").write_bytes(video.read_bytes())
    (folder / "captions.srt").write_text(SRT)
    (folder / "metadata.json").write_text('{"title": "Tides"}')
    return str(job_id)


def _reference_for(tenant_id, video, profile_id="bold"):
    save_profile(get_settings().data_dir, uuid.UUID(tenant_id), _measured_reference(video), profile_id=profile_id)


def _publish(client, headers, job_id):
    created = client.post("/v1/publications", json={"job_id": job_id}, headers=headers)
    return created


def test_scoring_is_one_call_and_its_gate_shows_in_the_response(client, tenant, cut_video):
    tenant_id, h, ch = tenant
    _reference_for(tenant_id, cut_video)
    job_id = _job(tenant_id, ch, cut_video)

    assert client.get(f"/v1/jobs/{job_id}/scorecard", headers=h).status_code == 404

    run = client.post(f"/v1/jobs/{job_id}/scorecard", json={}, headers=h)
    assert run.status_code == 200, run.text
    card = run.json()
    assert card["status"] == "pass" and card["defects"] == []
    assert card["publish_gate"] == {"open": True, "reason": None}
    assert client.get(f"/v1/jobs/{job_id}/scorecard", headers=h).json()["status"] == "pass"


def test_rejected_verdict_closes_the_gate_and_approval_is_refused(client, tenant, cut_video):
    tenant_id, h, ch = tenant
    _reference_for(tenant_id, cut_video)
    job_id = _job(tenant_id, ch, cut_video)
    assert client.post(f"/v1/jobs/{job_id}/scorecard", json={}, headers=h).status_code == 200

    pub = _publish(client, h, job_id)
    assert pub.status_code == 201, pub.text
    pid, sha = pub.json()["id"], pub.json()["artifact_sha256"]
    assert client.post(f"/v1/publications/{pid}/submit", headers=h).status_code == 200

    rejected = client.post(
        f"/v1/jobs/{job_id}/scorecard/verdict", json={"verdict": "rejected", "note": "off-brand"}, headers=h
    )
    assert rejected.status_code == 200
    assert rejected.json()["publish_gate"]["open"] is False
    refused = client.post(
        f"/v1/publications/{pid}/approve", json={"metadata_version": 1, "artifact_sha256": sha}, headers=h
    )
    assert refused.status_code == 409 and "rejected" in refused.text

    client.post(f"/v1/jobs/{job_id}/scorecard/verdict", json={"verdict": "accepted"}, headers=h)
    approved = client.post(
        f"/v1/publications/{pid}/approve", json={"metadata_version": 1, "artifact_sha256": sha}, headers=h
    )
    assert approved.status_code == 200 and approved.json()["state"] == "approved"


def test_needs_review_video_cannot_be_approved(client, tenant, cut_video):
    tenant_id, h, ch = tenant
    job_id = _job(tenant_id, ch, cut_video)  # no reference profile for this template: no bar

    run = client.post(f"/v1/jobs/{job_id}/scorecard", json={}, headers=h)
    assert run.status_code == 200
    assert run.json()["status"] == "needs_review"
    assert run.json()["publish_gate"]["open"] is False

    pub = _publish(client, h, job_id).json()
    client.post(f"/v1/publications/{pub['id']}/submit", headers=h)
    refused = client.post(
        f"/v1/publications/{pub['id']}/approve",
        json={"metadata_version": 1, "artifact_sha256": pub["artifact_sha256"]},
        headers=h,
    )
    assert refused.status_code == 409 and "needs_review" in refused.text


def test_scorecard_run_can_name_another_reference_profile(client, tenant, cut_video):
    tenant_id, h, ch = tenant
    slow = assemble_profile(duration_s=10.0, width=1080, height=1920, fps=30.0, cut_times_s=[], captions_text=SRT)
    save_profile(get_settings().data_dir, uuid.UUID(tenant_id), slow, profile_id="slow-doc")
    job_id = _job(tenant_id, ch, cut_video)

    card = client.post(f"/v1/jobs/{job_id}/scorecard", json={"reference_profile_id": "slow-doc"}, headers=h).json()

    assert card["reference"]["profile_id"] == "slow-doc"
    assert card["status"] == "needs_review"


def test_only_a_succeeded_job_can_be_scored(client, tenant, cut_video):
    tenant_id, h, ch = tenant
    job_id = _job(tenant_id, ch, cut_video, status=JobStatus.RUNNING)
    r = client.post(f"/v1/jobs/{job_id}/scorecard", json={}, headers=h)
    assert r.status_code == 409 and "succeeded" in r.text


def test_verdict_needs_a_scorecard_and_a_known_value(client, tenant, cut_video):
    tenant_id, h, ch = tenant
    job_id = _job(tenant_id, ch, cut_video)
    assert (
        client.post(f"/v1/jobs/{job_id}/scorecard/verdict", json={"verdict": "accepted"}, headers=h).status_code == 409
    )
    assert client.post(f"/v1/jobs/{job_id}/scorecard", json={}, headers=h).status_code == 200
    assert client.post(f"/v1/jobs/{job_id}/scorecard/verdict", json={"verdict": "maybe"}, headers=h).status_code == 422


def test_another_tenant_cannot_see_or_score_the_job(client, tenant, cut_video, make_tenant):
    tenant_id, _, ch = tenant
    _, other_h = make_tenant()
    job_id = _job(tenant_id, ch, cut_video)
    assert client.get(f"/v1/jobs/{job_id}/scorecard", headers=other_h).status_code == 404
    assert client.post(f"/v1/jobs/{job_id}/scorecard", json={}, headers=other_h).status_code == 404
    assert (
        client.post(f"/v1/jobs/{job_id}/scorecard/verdict", json={"verdict": "rejected"}, headers=other_h).status_code
        == 404
    )


def test_an_unknown_job_is_not_found(client, make_tenant):
    _, h = make_tenant()
    assert client.get(f"/v1/jobs/{uuid.uuid4()}/scorecard", headers=h).status_code == 404


def test_gate_helper_matches_the_http_answer(tenant, cut_video):
    tenant_id, _, ch = tenant
    job_id = _job(tenant_id, ch, cut_video)
    card = scorecard.compute_for_job(
        get_settings().data_dir, uuid.UUID(tenant_id), uuid.UUID(job_id), reference_profile_id="bold"
    )
    assert card["status"] == "needs_review"
    reason = scorecard.publication_block(
        get_settings().data_dir, uuid.UUID(tenant_id), uuid.UUID(job_id), card["output_sha256"]
    )
    assert reason.startswith("needs_review:")
