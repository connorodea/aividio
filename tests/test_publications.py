"""Publication records (VS-12-003): intent dedupe, approval binding, claims, recovery and DST scheduling."""

import threading
import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import update

from video_studio import channels, publications, tenant_secrets
from video_studio import scorecard as _scorecard
from video_studio.channels import ChannelConfig
from video_studio.db import Publication, session_scope
from video_studio.db import PublicationState as S
from video_studio.publications import DuplicateIntent, PublicationError
from video_studio.youtube import PublishError, build_metadata, probe_session

SECRET = "test-signing-secret-not-for-production"
CH = "UC" + "p" * 22
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=xyz"
_REAL_GATE = _scorecard.publication_block


@pytest.fixture(autouse=True)
def _no_leftover_claims(request):
    """Workers claim across tenants, so rows left claimable by earlier tests would be picked up."""
    if "channel" in request.fixturenames:
        request.getfixturevalue("database")
        with session_scope() as db:
            db.execute(
                update(Publication)
                .where(Publication.state.in_([S.APPROVED, S.UPLOADING, S.PROCESSING, S.SCHEDULED]))
                .values(state=S.CANCELED)
            )


@pytest.fixture(autouse=True)
def _quality_gate_open(monkeypatch):
    """These tests cover intents, approval binding and upload recovery. Publications here have no job, so no
    scorecard; the quality gate (VS-15-007) has its own tests in test_scorecard.py."""
    from video_studio import scorecard

    monkeypatch.setattr(scorecard, "publication_block", lambda *args, **kwargs: None)


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "final.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + uuid.uuid4().bytes * 64)
    return p


@pytest.fixture
def channel(make_tenant):
    tenant_id, _ = make_tenant()
    config = ChannelConfig(
        timezone="America/New_York",
        disclosures={"synthetic_media": True, "description_notice": "Made with AI narration."},
    )
    with session_scope() as db:
        profile = channels.create(db, uuid.UUID(tenant_id), f"op-{uuid.uuid4().hex[:6]}", "Op", config, CH)
        return profile.id


def _new(channel_id, video, **kw):
    with session_scope() as db:
        profile = db.get(channels.ChannelProfile, channel_id)
        config = ChannelConfig.model_validate(channels.current_version(db, profile).config)
        meta = publications.default_metadata(config, "Automate invoice reminders", "How it works.", ["automation"])
        return publications.create(db, profile, video, meta, **kw).id


def _approved(channel_id, video, **kw):
    pub_id = _new(channel_id, video, **kw)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        publications.submit(pub)
        publications.approve(pub, pub.metadata_version, pub.artifact_sha256)
    return pub_id


def _claim(worker="w1", now=None):
    with session_scope() as db:
        pub = publications.claim_next(db, worker, now)
        return pub.id if pub else None


def _state(pub_id):
    with session_scope() as db:
        return db.get(Publication, pub_id).state


# --- creation and approval ----------------------------------------------------------------------------------------


def test_create_applies_channel_disclosures_and_fixes_destination(channel, video):
    pub_id = _new(channel, video)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.state == S.DRAFT
        assert pub.meta["contains_synthetic_media"] is True
        assert pub.meta["description"].endswith("Made with AI narration.")
        assert pub.meta["destination_channel_id"] == CH
        assert pub.meta["channel_version"] == 1
        assert pub.display_timezone == "America/New_York"
        assert len(pub.artifact_sha256) == 64


def test_same_video_same_channel_is_one_intent(channel, video):
    first = _new(channel, video)
    with pytest.raises(DuplicateIntent) as err:
        _new(channel, video)
    assert err.value.existing_id == first
    # A canceled intent frees the slot for a new one.
    with session_scope() as db:
        publications.cancel(db.get(Publication, first))
    assert _new(channel, video) != first


def test_material_edit_invalidates_approval(channel, video):
    pub_id = _approved(channel, video)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert publications.edit(pub, metadata=publications.metadata_of(pub)) is False  # no change, no new version
        changed = publications.metadata_of(pub).model_copy(update={"title": "A different title"})
        assert publications.edit(pub, metadata=changed) is True
        assert pub.state == S.AWAITING_REVIEW and pub.metadata_version == 2
        assert pub.approved_metadata_version is None
        with pytest.raises(PublicationError, match="changed since review"):
            publications.approve(pub, 1, pub.artifact_sha256)
        with pytest.raises(PublicationError, match="not the one that was reviewed"):
            publications.approve(pub, 2, "0" * 64)
        publications.approve(pub, 2, pub.artifact_sha256)
        assert pub.state == S.APPROVED


def test_schedule_rules(channel, video):
    future = datetime.now(UTC) + timedelta(days=1)
    with pytest.raises(PublicationError, match="past"):
        _new(channel, video, publish_at=datetime.now(UTC) - timedelta(minutes=1))
    pub_id = _new(channel, video, publish_at=future)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        public = publications.metadata_of(pub).model_copy(update={"privacy": "public"})
        with pytest.raises(PublicationError, match="private"):
            publications.edit(pub, metadata=public)


def test_cancel_limits_after_youtube_has_the_video(channel, video):
    pub_id = _approved(channel, video)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        pub.state, pub.external_video_id = S.PROCESSING, "vid123"
    with session_scope() as db:
        with pytest.raises(PublicationError, match="YouTube already holds this video \\(vid123\\)"):
            publications.cancel(db.get(Publication, pub_id))


# --- claiming -----------------------------------------------------------------------------------------------------


def test_two_workers_cannot_claim_the_same_publication(channel, video):
    pub_id = _approved(channel, video)
    barrier = threading.Barrier(4)
    got: list = []

    def worker(name):
        barrier.wait()
        got.append(_claim(name))

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert [g for g in got if g is not None] == [pub_id]
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.state == S.UPLOADING and pub.attempts == 1


def test_unapproved_and_not_yet_due_are_not_claimed(channel, video):
    _new(channel, video)
    assert _claim() is None


# --- uploading ----------------------------------------------------------------------------------------------------


def _run(pub_id, uploader, worker="w1"):
    return publications.run_upload(
        pub_id,
        worker,
        session_factory=session_scope,
        signing_secret=SECRET,
        credentials_for=lambda profile: object(),
        uploader=uploader,
    )


def test_successful_upload_stores_the_real_id_and_sealed_session(channel, video):
    pub_id = _approved(channel, video, publish_at=datetime.now(UTC) + timedelta(days=2))
    seen = {}

    def uploader(creds, path, body, on_session):
        seen["body"] = body
        on_session(SESSION)
        with session_scope() as db:  # the session is committed before the upload returns
            seen["sealed"] = db.get(Publication, pub_id).upload_session_sealed
        return "realVideoId1"

    _claim()
    assert _run(pub_id, uploader) == S.PROCESSING
    status = seen["body"]["status"]
    assert status["privacyStatus"] == "private" and status["publishAt"].endswith("Z")
    assert status["containsSyntheticMedia"] is True
    assert seen["sealed"] and SESSION not in seen["sealed"]
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.external_video_id == "realVideoId1" and pub.claimed_by is None
        assert tenant_secrets.open_(SECRET, pub.tenant_id, pub.upload_session_sealed) == SESSION


def test_upload_is_refused_when_the_quality_gate_closes_after_approval(channel, video, monkeypatch):
    """A scorecard that stops passing after approval sends the publication back for review, never to YouTube."""
    from video_studio import scorecard

    pub_id = _approved(channel, video)
    monkeypatch.setattr(scorecard, "publication_block", _REAL_GATE)
    uploaded = []

    _claim()
    assert _run(pub_id, lambda *a, **k: uploaded.append(1)) == S.AWAITING_REVIEW
    assert uploaded == []
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.last_error_kind == "needs_review" and "scorecard" in pub.last_error
        assert pub.approved_metadata_version is None


def test_outcome_unknown_goes_to_reconciliation_not_retry(channel, video):
    pub_id = _approved(channel, video)

    def uploader(creds, path, body, on_session):
        on_session(SESSION)
        raise PublishError("lost", retryable=True, kind="network", outcome_unknown=True)

    _claim()
    assert _run(pub_id, uploader) == S.RECONCILIATION_REQUIRED
    assert _claim() is None  # never picked up again automatically


def test_retryable_failure_backs_off_then_permanent_failure_stops(channel, video):
    pub_id = _approved(channel, video)
    _claim()
    assert _run(pub_id, _raiser(PublishError("quota", retryable=True, kind="quota"))) == S.APPROVED
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.last_error_kind == "quota" and pub.next_attempt_at > datetime.now(UTC) + timedelta(hours=5)
    assert _claim() is None
    assert _claim(now=datetime.now(UTC) + timedelta(hours=7)) == pub_id
    assert _run(pub_id, _raiser(PublishError("bad", kind="rejected"))) == S.FAILED


def test_artifact_changed_after_approval_is_refused(channel, video):
    pub_id = _approved(channel, video)
    _claim()
    video.write_bytes(b"different bytes")
    assert _run(pub_id, _raiser(AssertionError("must not upload"))) == S.AWAITING_REVIEW
    with session_scope() as db:
        assert db.get(Publication, pub_id).last_error_kind == "artifact_changed"


def test_programming_errors_propagate_and_leave_the_lease(channel, video):
    pub_id = _approved(channel, video)
    _claim()
    with pytest.raises(TypeError):
        _run(pub_id, _raiser(TypeError("bug")))
    assert _state(pub_id) == S.UPLOADING  # the lease expiry turns this into reconciliation_required


def test_crashed_worker_lease_expiry_requires_reconciliation(channel, video):
    pub_id = _approved(channel, video)
    _claim()
    with session_scope() as db:
        # expire_leases sweeps every tenant: assert on this publication only.
        assert pub_id not in publications.expire_leases(db, datetime.now(UTC))
        assert publications.expire_leases(db, datetime.now(UTC) + timedelta(hours=1)).count(pub_id) == 1
    assert _state(pub_id) == S.RECONCILIATION_REQUIRED
    assert _claim() is None


def _raiser(exc):
    def uploader(*a, **k):
        raise exc

    return uploader


# --- reconciliation -----------------------------------------------------------------------------------------------


def _needs_reconcile(channel, video, session=SESSION):
    pub_id = _approved(channel, video)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        pub.state = S.RECONCILIATION_REQUIRED
        if session:
            pub.upload_session_sealed = tenant_secrets.seal(SECRET, pub.tenant_id, session)
    return pub_id


@pytest.mark.parametrize(
    ("outcome", "state", "video_id"),
    [
        (("complete", "foundIt"), S.PROCESSING, "foundIt"),
        (("incomplete", None), S.APPROVED, None),
        (("gone", None), S.RECONCILIATION_REQUIRED, None),
    ],
)
def test_reconcile_uses_the_saved_session(channel, video, outcome, state, video_id):
    pub_id = _needs_reconcile(channel, video)
    calls = []
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert (
            publications.reconcile(pub, SECRET, probe=lambda uri, size: calls.append((uri, size)) or outcome) == state
        )
        assert pub.external_video_id == video_id
    assert calls == [(SESSION, video.stat().st_size)]


def test_without_a_session_only_an_operator_can_clear_it(channel, video):
    pub_id = _needs_reconcile(channel, video, session=None)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert publications.reconcile(pub, SECRET, probe=_raiser(AssertionError)) == S.RECONCILIATION_REQUIRED
        with pytest.raises(PublicationError):
            publications.resolve(pub)
        assert publications.resolve(pub, confirmed_absent=True) == S.APPROVED


def test_processing_poll(channel, video):
    pub_id = _approved(channel, video)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        pub.state, pub.external_video_id = S.PROCESSING, "v1"
        assert publications.record_processing(pub, {"status": {"uploadStatus": "uploaded"}}) == S.PROCESSING
        assert publications.record_processing(pub, {"status": {"uploadStatus": "processed"}}) == S.PUBLISHED
        pub.state = S.PROCESSING
        processed = {"status": {"uploadStatus": "processed", "publishAt": "2026-11-01T14:00:00Z"}}
        assert publications.record_processing(pub, processed) == S.SCHEDULED
        pub.state = S.PROCESSING
        rejected = {"status": {"uploadStatus": "rejected", "rejectionReason": "duplicate"}}
        assert publications.record_processing(pub, rejected) == S.FAILED
        assert "duplicate" in pub.last_error


def test_tenant_isolation(channel, video, make_tenant):
    pub_id = _new(channel, video)
    other, _ = make_tenant("other")
    with session_scope() as db:
        assert publications.owned(db, uuid.UUID(other), pub_id) is None


# --- time (no database) -------------------------------------------------------------------------------------------


def test_dst_spring_forward_moves_a_skipped_time_forward():
    # 2026-03-08 02:30 does not exist in New York; it becomes 03:30 EDT (07:30Z).
    assert publications.local_to_utc(date(2026, 3, 8), time(2, 30), "America/New_York") == datetime(
        2026, 3, 8, 7, 30, tzinfo=UTC
    )


def test_dst_fall_back_uses_the_first_occurrence():
    # 2026-11-01 01:30 happens twice in New York; the first is EDT (05:30Z), not EST (06:30Z).
    assert publications.local_to_utc(date(2026, 11, 1), time(1, 30), "America/New_York") == datetime(
        2026, 11, 1, 5, 30, tzinfo=UTC
    )


def test_next_slots_keep_local_wall_clock_across_dst():
    config = ChannelConfig(timezone="America/New_York", cadence={"days": ["sat", "sun"], "times": ["09:00"]})
    slots = publications.next_slots(config, datetime(2026, 10, 30, tzinfo=UTC), count=4)
    assert slots == [
        datetime(2026, 10, 31, 13, 0, tzinfo=UTC),  # EDT
        datetime(2026, 11, 1, 14, 0, tzinfo=UTC),  # EST after the change: still 09:00 local
        datetime(2026, 11, 7, 14, 0, tzinfo=UTC),
        datetime(2026, 11, 8, 14, 0, tzinfo=UTC),
    ]
    with pytest.raises(PublicationError, match="cadence"):
        publications.next_slots(ChannelConfig(), datetime(2026, 10, 30, tzinfo=UTC))


def test_build_metadata_schedule_and_disclosure():
    body = build_metadata("short", "t", "d", publish_at="2026-11-01T14:00:00Z", contains_synthetic_media=False)
    assert body["status"] == {
        "privacyStatus": "private",
        "selfDeclaredMadeForKids": False,
        "publishAt": "2026-11-01T14:00:00Z",
        "containsSyntheticMedia": False,
    }
    assert "publishAt" not in build_metadata("short", "t", "d")["status"]
    with pytest.raises(ValueError, match="private"):
        build_metadata("short", "t", "d", privacy="public", publish_at="2026-11-01T14:00:00Z")


class _Resp:
    def __init__(self, status):
        self.status = status


class _Http:
    def __init__(self, status, content=b""):
        self.answer = (_Resp(status), content)
        self.calls = []

    def request(self, uri, method, body, headers):
        self.calls.append((method, headers))
        return self.answer


@pytest.mark.parametrize(
    ("status", "content", "expected"),
    [
        (200, b'{"id": "abc123", "kind": "youtube#video"}', ("complete", "abc123")),
        (201, b'{"id": "abc123"}', ("complete", "abc123")),
        (308, b"", ("incomplete", None)),
        (404, b"", ("gone", None)),
        (410, b"", ("gone", None)),
    ],
)
def test_probe_session_follows_the_resumable_protocol(status, content, expected):
    http = _Http(status, content)
    assert probe_session(SESSION, 1234, http=http) == expected
    assert http.calls == [("PUT", {"Content-Length": "0", "Content-Range": "bytes */1234"})]


def test_probe_session_refuses_other_hosts_and_odd_answers():
    with pytest.raises(PublishError, match="not a YouTube upload session"):
        probe_session("http://169.254.169.254/latest", 1, http=_Http(200))
    with pytest.raises(PublishError) as err:
        probe_session(SESSION, 1, http=_Http(503))
    assert err.value.retryable
    with pytest.raises(PublishError) as err:
        probe_session(SESSION, 1, http=_Http(200, b"{}"))
    assert err.value.outcome_unknown


# --- worker task and YouTube polling (slice 3) ---------------------------------------------------------------------

CRED = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "not-a-secret", "refresh_token": "rt-1"}


def test_publish_due_returns_none_when_nothing_is_due(channel, video):
    _new(channel, video)  # a draft is never due
    called = []
    assert publications.publish_due(session_scope, SECRET, uploader=lambda *a, **k: called.append(1)) is None
    assert called == []


def test_duplicate_deliveries_upload_one_record_once(channel, video):
    pub_id = _approved(channel, video)
    calls, gate = [], threading.Barrier(2)

    def uploader(creds, path, body, on_session):
        calls.append(path)
        return "onlyOnce1"

    results = []

    def deliver():
        gate.wait()
        results.append(
            publications.publish_due(session_scope, SECRET, credentials_for=lambda profile: object(), uploader=uploader)
        )

    threads = [threading.Thread(target=deliver) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(calls) == 1
    assert sorted(results, key=lambda r: r is None) == [(pub_id, S.PROCESSING), None]


def test_publish_due_uses_the_channels_own_bound_credential(channel, video):
    with session_scope() as db:
        profile = db.get(channels.ChannelProfile, channel)
        channels.bind_credential(db, SECRET, profile, CRED, lambda cred: CH)
    pub_id = _approved(channel, video)
    seen = {}

    def uploader(creds, path, body, on_session):
        seen["creds"] = creds
        return "boundCred1"

    assert publications.publish_due(session_scope, SECRET, uploader=uploader) == (pub_id, S.PROCESSING)
    assert seen["creds"].refresh_token == "rt-1" and seen["creds"].client_id == CRED["client_id"]


def test_publish_due_without_a_credential_fails_without_uploading(channel, video):
    pub_id = _approved(channel, video)
    called = []
    result = publications.publish_due(session_scope, SECRET, uploader=lambda *a, **k: called.append(1))
    assert result == (pub_id, S.FAILED) and called == []
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.last_error_kind == "auth" and "refresh" not in (pub.last_error or "")


def _processing(channel, video, video_id, **kw):
    pub_id = _approved(channel, video, **kw)
    _claim()
    assert _run(pub_id, lambda creds, path, body, on_session: video_id) == S.PROCESSING
    return pub_id


def _poll(resources, seen=None):
    def status_for(creds, ids):
        if seen is not None:
            seen.extend(ids)
        if isinstance(resources, Exception):
            raise resources
        return {i: resources[i] for i in ids if i in resources}

    return publications.poll_youtube(
        session_scope, SECRET, credentials_for=lambda profile: object(), status_for=status_for
    )


def test_poll_marks_processed_video_published(channel, video):
    pub_id = _processing(channel, video, "procVid01")
    assert _poll({"procVid01": {"status": {"uploadStatus": "uploaded"}}}).get(pub_id) is None  # still processing
    assert _state(pub_id) == S.PROCESSING
    changed = _poll({"procVid01": {"status": {"uploadStatus": "processed", "privacyStatus": "private"}}})
    assert changed[pub_id] == S.PUBLISHED


def test_poll_scheduled_video_then_published_after_publish_at(channel, video):
    pub_id = _processing(channel, video, "schedVid1", publish_at=datetime.now(UTC) + timedelta(days=1))
    status = {"uploadStatus": "processed", "privacyStatus": "private", "publishAt": "2030-01-01T00:00:00Z"}
    assert _poll({"schedVid1": {"status": status}})[pub_id] == S.SCHEDULED
    seen = []
    _poll({}, seen)  # publishAt still ahead: not asked about at all
    assert "schedVid1" not in seen
    with session_scope() as db:
        db.get(Publication, pub_id).publish_at = datetime.now(UTC) - timedelta(minutes=1)
    assert _poll({"schedVid1": {"status": {"uploadStatus": "processed", "privacyStatus": "private"}}}) == {}
    assert _poll({"schedVid1": {"status": {"uploadStatus": "processed", "privacyStatus": "public"}}})[pub_id] == (
        S.PUBLISHED
    )


def test_failed_status_check_never_marks_a_video_missing(channel, video):
    pub_id = _processing(channel, video, "flakyVid1")
    assert _poll(PublishError("quota", retryable=True, kind="quota")) == {}
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.state == S.PROCESSING and pub.last_error_kind == "quota"
    # The next successful check clears the error.
    assert _poll({"flakyVid1": {"status": {"uploadStatus": "processed"}}})[pub_id] == S.PUBLISHED
    with session_scope() as db:
        assert db.get(Publication, pub_id).last_error is None


def test_unreadable_credential_skips_that_channel_only(channel, video):
    pub_id = _processing(channel, video, "lockedVid")
    changed = publications.poll_youtube(
        session_scope,
        SECRET,
        credentials_for=lambda profile: (_ for _ in ()).throw(tenant_secrets.SecretError("rotated")),
        status_for=lambda creds, ids: pytest.fail("no credential, no call"),
    )
    assert changed == {}
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.state == S.PROCESSING and pub.last_error_kind == "auth"


def test_video_youtube_no_longer_lists_needs_reconciliation(channel, video):
    pub_id = _processing(channel, video, "goneVid01")
    assert _poll({})[pub_id] == S.RECONCILIATION_REQUIRED


def test_youtube_rejection_during_processing_fails(channel, video):
    pub_id = _processing(channel, video, "rejVid001")
    status = {"uploadStatus": "rejected", "rejectionReason": "duplicate"}
    assert _poll({"rejVid001": {"status": status}})[pub_id] == S.FAILED


def test_publication_pass_respects_the_publishing_switch(channel, video, monkeypatch):
    from video_studio import worker
    from video_studio.config import Settings

    pub_id = _approved(channel, video)
    started = []
    monkeypatch.setattr(worker.publish_due, "delay", lambda: started.append(1))
    monkeypatch.setattr(publications, "poll_youtube", lambda *a, **k: {})
    off = Settings(signing_secret=SECRET, publishing_enabled=False)
    monkeypatch.setattr(worker, "get_settings", lambda: off)
    assert worker.publication_pass()["started"] == 0 and started == []
    on = Settings(signing_secret=SECRET, publishing_enabled=True, publish_batch=3)
    monkeypatch.setattr(worker, "get_settings", lambda: on)
    assert worker.publication_pass()["started"] == 1 and started == [1]
    assert _state(pub_id) == S.APPROVED  # the pass only enqueues; the task claims


def test_publication_pass_sends_stopped_uploads_to_reconciliation(channel, video, monkeypatch):
    from video_studio import worker
    from video_studio.config import Settings

    pub_id = _approved(channel, video)
    _claim()
    with session_scope() as db:
        db.get(Publication, pub_id).lease_until = datetime.now(UTC) - timedelta(seconds=1)
    monkeypatch.setattr(worker, "get_settings", lambda: Settings(signing_secret=SECRET))
    assert worker.publication_pass()["lost"] >= 1
    assert _state(pub_id) == S.RECONCILIATION_REQUIRED
