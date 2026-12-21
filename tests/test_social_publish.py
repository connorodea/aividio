"""Social publishing domain and worker (VS-07-010): accounts, platform rules, dedupe, the scheduling queue across a
restart, outcome handling and status polling. Platform adapters are fakes here: no network call is made."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from video_studio import channels, publications, social
from video_studio.channels import ChannelConfig
from video_studio.db import ChannelPlatformAccount, ChannelProfile, Publication, session_scope
from video_studio.db import PublicationState as S
from video_studio.publications import DuplicateIntent, PublicationError
from video_studio.publisher import PublishError, PublishStatus

SECRET = "test-signing-secret-not-for-production"
YT = "UC" + "p" * 22
TOKEN = "tt-access-token-value"
T0 = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_leftover_claims(request):
    """publish_due claims across tenants; rows another test left claimable would be picked up here."""
    if "tenant" in request.fixturenames:
        request.getfixturevalue("database")
        with session_scope() as db:
            db.execute(
                update(Publication)
                .where(Publication.state.in_([S.APPROVED, S.UPLOADING, S.PROCESSING, S.SCHEDULED]))
                .values(state=S.CANCELED)
            )


@pytest.fixture(autouse=True)
def _quality_gate_open(monkeypatch):
    """These tests cover social platform accounts, scheduling, upload outcomes and polling. Publications here have no
    job, so no scorecard; the quality gate (VS-15-007) is tested in test_scorecard.py."""
    from video_studio import scorecard

    monkeypatch.setattr(scorecard, "publication_block", lambda *args, **kwargs: None)


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "final.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + uuid.uuid4().bytes * 64)
    return p


@pytest.fixture
def tenant(make_tenant):
    tenant_id, _ = make_tenant()
    with session_scope() as db:
        profile = channels.create(
            db,
            uuid.UUID(tenant_id),
            f"op-{uuid.uuid4().hex[:6]}",
            "Op",
            ChannelConfig(timezone="UTC", disclosures={"synthetic_media": True}),
            YT,
        )
        profile_id = profile.id
    return uuid.UUID(tenant_id), profile_id


def _connect(profile_id, platform="tiktok", name="creator", account_id=None, token=TOKEN):
    with session_scope() as db:
        profile = db.get(ChannelProfile, profile_id)
        social.connect(db, SECRET, profile, platform, account_name=name, account_id=account_id, token=token)


def _draft(profile_id, video, platform="tiktok", publish_at=None, privacy="private", title="Tides in one minute"):
    with session_scope() as db:
        profile = db.get(ChannelProfile, profile_id)
        config = ChannelConfig.model_validate(channels.current_version(db, profile).config)
        meta = publications.default_metadata(config, title, "How it works.", ["tides"])
        meta = publications.Metadata.model_validate({**meta.model_dump(), "privacy": privacy})
        return publications.create(db, profile, video, meta, publish_at=publish_at, platform=platform).id


def _approve(pub_id):
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        publications.submit(pub)
        publications.approve(pub, pub.metadata_version, pub.artifact_sha256)


def _approved(profile_id, video, **kw):
    pub_id = _draft(profile_id, video, **kw)
    _approve(pub_id)
    return pub_id


def _state(pub_id):
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        return pub.state, pub.external_video_id, pub.post_url, pub.last_error_kind, pub.next_attempt_at


class Recorder:
    def __init__(self, *, publish_error=None, status=None, status_error=None):
        self.publish_error = publish_error
        self.status_value = status or PublishStatus("processing")
        self.status_error = status_error
        self.made: list[tuple[str, str, dict]] = []
        self.published: list[dict] = []
        self.status_calls: list[str] = []

    def factory(self):
        rec = self

        class Adapter:
            def publish(self, path, *, title, privacy, on_progress=None):
                rec.published.append({"path": path.name, "title": title, "privacy": privacy})
                if rec.publish_error is not None:
                    raise rec.publish_error
                return "PUB-7"

            def status(self, publish_id):
                rec.status_calls.append(publish_id)
                if rec.status_error is not None:
                    raise rec.status_error
                return rec.status_value

            def close(self):
                pass

        def make(platform, token, **kwargs):
            rec.made.append((platform, token, kwargs))
            return Adapter()

        return make


def _publish(recorder, now=T0):
    return publications.publish_due(session_scope, SECRET, make_publisher=recorder.factory(), now=lambda: now)


def _poll(recorder):
    return social.poll(session_scope, SECRET, make_publisher=recorder.factory())


# --- accounts -------------------------------------------------------------------------------------------------------


def test_connect_seals_the_token_and_only_the_owning_tenant_sees_the_account(tenant, make_tenant):
    tenant_id, profile_id = tenant
    _connect(profile_id)
    with session_scope() as db:
        row = social.account(db, tenant_id, profile_id, "tiktok")
        assert row is not None and row.token_sealed != TOKEN and TOKEN not in row.token_sealed
        assert social.open_token(SECRET, row) == TOKEN
        other_tenant_id = uuid.UUID(make_tenant("other")[0])
        assert social.account(db, other_tenant_id, profile_id, "tiktok") is None
        assert social.accounts(db, other_tenant_id, profile_id) == []


def test_connect_replaces_the_earlier_account(tenant):
    tenant_id, profile_id = tenant
    _connect(profile_id, name="first")
    _connect(profile_id, name="second")
    with session_scope() as db:
        rows = social.accounts(db, tenant_id, profile_id)
        assert [r.account_name for r in rows] == ["second"]


@pytest.mark.parametrize(
    ("platform", "name", "account_id", "token"),
    [
        ("tiktok", "a b", None, TOKEN),  # a space is not a TikTok handle
        ("tiktok", "creator", "123", TOKEN),  # TikTok takes no account id
        ("tiktok", "x", None, TOKEN),  # too short
        ("instagram", "creator", None, TOKEN),  # Instagram needs the numeric account id
        ("instagram", "creator", "abc", TOKEN),
        ("youtube", "creator", None, TOKEN),  # not a social platform
        ("tiktok", "creator", None, ""),  # empty token
        ("tiktok", "creator", None, "has space"),
        ("tiktok", "creator", None, "t" * 5000),
    ],
)
def test_connect_refuses_bad_accounts_and_tokens(tenant, platform, name, account_id, token):
    _, profile_id = tenant
    with pytest.raises(social.SocialError):
        _connect(profile_id, platform=platform, name=name, account_id=account_id, token=token)


def test_refused_token_is_not_echoed_in_the_error(tenant):
    _, profile_id = tenant
    with pytest.raises(social.SocialError) as exc:
        _connect(profile_id, token="secret value with spaces")
    assert "secret" not in str(exc.value)


def test_token_that_cannot_be_opened_is_an_auth_error(tenant):
    tenant_id, profile_id = tenant
    _connect(profile_id)
    with session_scope() as db:
        row = social.account(db, tenant_id, profile_id, "tiktok")
        row.token_sealed = "tsec:v1:garbage"
        with pytest.raises(PublishError) as exc:
            social.open_token(SECRET, row)
        assert exc.value.kind == "auth" and TOKEN not in str(exc.value)


# --- platform rules --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "privacy", "expected"),
    [("tiktok", "private", "SELF_ONLY"), ("tiktok", "public", "PUBLIC_TO_EVERYONE"), ("instagram", "public", "public")],
)
def test_privacy_maps_to_what_the_platform_accepts(platform, privacy, expected):
    assert social.privacy_for(platform, privacy) == expected


@pytest.mark.parametrize(("platform", "privacy"), [("tiktok", "unlisted"), ("instagram", "private")])
def test_privacy_the_platform_has_no_mode_for_is_refused(platform, privacy):
    with pytest.raises(social.SocialError, match="through the API"):
        social.privacy_for(platform, privacy)


def test_caption_is_clipped_in_the_platform_units():
    assert len(social.caption_for("x" * 3000, "", "tiktok")) == 2200
    emoji = "\U0001f600" * 1200  # each is two UTF-16 units
    assert len(social.caption_for(emoji, "", "tiktok").encode("utf-16-le")) // 2 <= 2200
    assert social.caption_for("Title", "Body", "instagram") == "Title\n\nBody"


def test_post_url_for_tiktok_uses_the_handle_and_the_post_id():
    assert social.post_url("tiktok", "creator", PublishStatus("published", post_id="7301")) == (
        "https://www.tiktok.com/@creator/video/7301"
    )
    assert social.post_url("tiktok", "creator", PublishStatus("published")) is None
    assert social.post_url("tiktok", "bad name", PublishStatus("published", post_id="1")) is None


# --- creating drafts -------------------------------------------------------------------------------------------------


def test_a_tiktok_draft_needs_the_account_connected_first(tenant, video):
    _, profile_id = tenant
    with pytest.raises(PublicationError, match="connect TikTok to this channel first"):
        _draft(profile_id, video, platform="tiktok")


def test_instagram_refuses_a_private_draft_before_anything_is_stored(tenant, video):
    _, profile_id = tenant
    _connect(profile_id, platform="instagram", name="reelcreator", account_id="17841400000000001")
    with pytest.raises(PublicationError, match="through the API"):
        _draft(profile_id, video, platform="instagram", privacy="private")


def test_a_social_draft_records_its_platform_and_destination(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _draft(profile_id, video, platform="tiktok")
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        assert pub.platform == "tiktok" and pub.state == S.DRAFT
        assert pub.meta["destination_account"] == "creator"
        assert "destination_channel_id" not in pub.meta


def test_a_channel_without_a_youtube_id_can_still_draft_for_tiktok(make_tenant, video):
    tenant_id, _ = make_tenant()
    with session_scope() as db:
        profile = channels.create(db, uuid.UUID(tenant_id), "social-only", "S", ChannelConfig(), None)
        profile_id = profile.id
    _connect(profile_id)
    assert _draft(profile_id, video, platform="tiktok")


def test_the_same_video_may_go_to_each_platform_once_but_not_twice_to_one(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    _connect(profile_id, platform="instagram", name="reelcreator", account_id="17841400000000001")
    tiktok_id = _draft(profile_id, video, platform="tiktok")
    _draft(profile_id, video, platform="instagram", privacy="public")
    with pytest.raises(DuplicateIntent) as exc:
        _draft(profile_id, video, platform="tiktok")
    assert exc.value.existing_id == tiktok_id


def test_an_unknown_platform_is_refused(tenant, video):
    _, profile_id = tenant
    with pytest.raises(PublicationError, match="unsupported platform"):
        _draft(profile_id, video, platform="myspace")


# --- scheduling queue -----------------------------------------------------------------------------------------------


def test_a_scheduled_post_waits_for_its_time_then_publishes_exactly_once(tenant, video):
    """The queue is the database: a restart is a fresh process reading the same rows, so each call below stands in
    for a new worker. Before publish_at nothing is claimed; after it the post goes out once."""
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video, publish_at=T0 + timedelta(hours=2))
    rec = Recorder(status=PublishStatus("processing"))

    assert _publish(rec, now=T0) is None
    assert _publish(rec, now=T0 + timedelta(hours=1, minutes=59)) is None
    assert rec.published == []
    assert _state(pub_id)[0] == S.APPROVED

    result = _publish(rec, now=T0 + timedelta(hours=2, minutes=1))
    assert result == (pub_id, S.PROCESSING)
    assert _publish(rec, now=T0 + timedelta(hours=3)) is None  # the same post is never sent again
    assert len(rec.published) == 1
    assert rec.published[0]["privacy"] == "SELF_ONLY"
    assert _state(pub_id)[:2] == (S.PROCESSING, "PUB-7")


def test_a_post_without_a_time_goes_out_on_approval(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    rec = Recorder()
    assert _publish(rec) == (pub_id, S.PROCESSING)
    assert rec.made[0][0] == "tiktok" and rec.made[0][1] == TOKEN


def test_instagram_gets_its_account_id_when_the_adapter_is_built(tenant, video):
    _, profile_id = tenant
    _connect(profile_id, platform="instagram", name="reelcreator", account_id="17841400000000001")
    _approved(profile_id, video, platform="instagram", privacy="public")
    rec = Recorder()
    _publish(rec)
    assert rec.made[0][2] == {"account_id": "17841400000000001"}
    assert rec.published[0]["privacy"] == "public"


def test_a_worker_lost_mid_upload_goes_to_reconciliation_not_a_second_post(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        pub.state, pub.claimed_by = S.UPLOADING, "dead-worker"
        pub.lease_until = T0 - timedelta(minutes=1)
    with session_scope() as db:
        publications.expire_leases(db, T0)
    assert _state(pub_id)[0] == S.RECONCILIATION_REQUIRED
    rec = Recorder()
    assert _publish(rec) is None and rec.published == []


# --- outcomes of an upload ------------------------------------------------------------------------------------------


def test_a_publish_that_reports_success_moves_to_processing_with_the_post_id(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    _publish(Recorder())
    state, external, url, kind, _ = _state(pub_id)
    assert (state, external, url, kind) == (S.PROCESSING, "PUB-7", None, None)


def test_a_retryable_failure_returns_to_approved_with_backoff(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    _publish(Recorder(publish_error=PublishError("TikTok rate limit", retryable=True, kind="rate_limited")))
    state, _, _, kind, next_at = _state(pub_id)
    assert state == S.APPROVED and kind == "rate_limited"
    assert next_at is not None and next_at.replace(tzinfo=UTC) > T0


def test_an_unknown_outcome_goes_to_reconciliation_and_is_never_retried(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    error = PublishError("upload stopped", retryable=True, kind="network", outcome_unknown=True)
    _publish(Recorder(publish_error=error))
    assert _state(pub_id)[0] == S.RECONCILIATION_REQUIRED
    rec = Recorder()
    assert _publish(rec, now=T0 + timedelta(days=1)) is None and rec.published == []


def test_a_refusal_fails_the_post(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    _publish(Recorder(publish_error=PublishError("TikTok refused: scope_not_authorized", kind="auth")))
    state, _, _, kind, _ = _state(pub_id)
    assert state == S.FAILED and kind == "auth"


def test_a_changed_account_is_refused_before_any_send(tenant, video):
    _, profile_id = tenant
    _connect(profile_id, name="creator")
    pub_id = _approved(profile_id, video)
    _connect(profile_id, name="someone.else")
    rec = Recorder()
    _publish(rec)
    state, _, _, kind, _ = _state(pub_id)
    assert state == S.AWAITING_REVIEW and kind == "destination_changed"
    assert rec.published == []


def test_a_disconnected_account_is_refused_before_any_send(tenant, video):
    tenant_id, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    with session_scope() as db:
        db.delete(social.account(db, tenant_id, profile_id, "tiktok"))
    rec = Recorder()
    _publish(rec)
    assert _state(pub_id)[0] == S.AWAITING_REVIEW and rec.published == []


def test_a_changed_video_file_is_refused_and_the_approval_dropped(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    video.write_bytes(b"different bytes")
    rec = Recorder()
    _publish(rec)
    state, _, _, kind, _ = _state(pub_id)
    assert state == S.AWAITING_REVIEW and kind == "artifact_changed" and rec.published == []


def test_an_unreadable_stored_token_fails_the_post_without_a_send(tenant, video):
    tenant_id, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    with session_scope() as db:
        social.account(db, tenant_id, profile_id, "tiktok").token_sealed = "tsec:v1:garbage"
    rec = Recorder()
    _publish(rec)
    state, _, _, kind, _ = _state(pub_id)
    assert state == S.FAILED and kind == "auth" and rec.published == []


# --- status polling -------------------------------------------------------------------------------------------------


def test_a_completed_tiktok_post_is_published_with_its_url(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    _publish(Recorder())
    rec = Recorder(status=PublishStatus("published", post_id="7301"))
    assert _poll(rec) == {pub_id: S.PUBLISHED}
    assert _state(pub_id)[:3] == (S.PUBLISHED, "PUB-7", "https://www.tiktok.com/@creator/video/7301")


def test_a_completed_instagram_reel_keeps_the_permalink(tenant, video):
    _, profile_id = tenant
    _connect(profile_id, platform="instagram", name="reelcreator", account_id="17841400000000001")
    pub_id = _approved(profile_id, video, platform="instagram", privacy="public")
    _publish(Recorder())
    url = "https://www.instagram.com/reel/C1abcDEF/"
    assert _poll(Recorder(status=PublishStatus("published", post_id="1", post_url=url))) == {pub_id: S.PUBLISHED}
    assert _state(pub_id)[2] == url


def test_a_post_the_platform_rejected_is_failed_with_its_reason(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    _publish(Recorder())
    _poll(Recorder(status=PublishStatus("failed", reason="file_format_check_failed")))
    state, _, _, kind, _ = _state(pub_id)
    assert state == S.FAILED and kind == "processing"
    with session_scope() as db:
        assert "file_format_check_failed" in db.get(Publication, pub_id).last_error


def test_a_failed_status_check_keeps_the_post_processing(tenant, video):
    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    _publish(Recorder())
    rec = Recorder(status_error=PublishError("could not reach TikTok", retryable=True, kind="network"))
    assert _poll(rec) == {}
    state, _, _, kind, _ = _state(pub_id)
    assert state == S.PROCESSING and kind == "network"


def test_the_social_poll_never_touches_youtube_records(tenant, video):
    _, profile_id = tenant
    pub_id = _draft(profile_id, video, platform="youtube", privacy="private")
    _approve(pub_id)
    with session_scope() as db:
        pub = db.get(Publication, pub_id)
        pub.state, pub.external_video_id = S.PROCESSING, "yt123456789"
    rec = Recorder()
    assert _poll(rec) == {} and rec.status_calls == [] and rec.made == []


def test_a_youtube_record_still_goes_through_the_youtube_path(tenant, video):
    _, profile_id = tenant
    pub_id = _approved(profile_id, video, platform="youtube")
    calls = []

    def uploader(credentials, path, body, on_session=None):
        calls.append(body)
        return "YTVIDEO1234"

    result = publications.publish_due(
        session_scope,
        SECRET,
        credentials_for=lambda profile: object(),
        uploader=uploader,
        now=lambda: T0,
    )
    assert result == (pub_id, S.PROCESSING) and len(calls) == 1
    assert _state(pub_id)[1] == "YTVIDEO1234"


def test_a_platform_account_is_per_channel_and_per_tenant(make_tenant, video):
    tenant_a, _ = make_tenant("a")
    tenant_b, _ = make_tenant("b")
    with session_scope() as db:
        a = channels.create(db, uuid.UUID(tenant_a), "shared-slug", "A", ChannelConfig(), None).id
        b = channels.create(db, uuid.UUID(tenant_b), "shared-slug", "B", ChannelConfig(), None).id
    _connect(a)
    with session_scope() as db:
        assert social.account(db, uuid.UUID(tenant_b), b, "tiktok") is None
        assert social.account(db, uuid.UUID(tenant_a), a, "tiktok") is not None
        assert db.query(ChannelPlatformAccount).filter_by(channel_profile_id=b).count() == 0


def test_a_blocked_scorecard_is_refused_before_social_send(tenant, video, monkeypatch):
    from video_studio import scorecard

    _, profile_id = tenant
    _connect(profile_id)
    pub_id = _approved(profile_id, video)
    monkeypatch.setattr(scorecard, "publication_block", lambda *args, **kwargs: "reviewer rejected this video")
    rec = Recorder()
    assert _publish(rec) == (pub_id, S.AWAITING_REVIEW)
    assert rec.published == []
    state, _, _, kind, _ = _state(pub_id)
    assert state == S.AWAITING_REVIEW and kind == "needs_review"


# --- X and LinkedIn (VS-09-001) -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "name", "account_id", "token"),
    [
        ("x", "bad handle", None, TOKEN),
        ("x", "a" * 16, None, TOKEN),  # X handles are max 15 chars
        ("x", "studio_x", "12345", TOKEN),  # X takes no account id
        ("linkedin", "studio-li", None, TOKEN),  # LinkedIn needs author URN
        ("linkedin", "studio-li", "12345", TOKEN),  # not a URN
        ("linkedin", "studio-li", "urn:li:company:123", TOKEN),  # wrong URN type
        ("linkedin", "bad slug!", "urn:li:person:abc123", TOKEN),
    ],
)
def test_x_and_linkedin_refuse_bad_accounts(tenant, platform, name, account_id, token):
    _, profile_id = tenant
    with pytest.raises(social.SocialError):
        _connect(profile_id, platform=platform, name=name, account_id=account_id, token=token)


@pytest.mark.parametrize(
    ("platform", "privacy"), [("x", "private"), ("x", "unlisted"), ("linkedin", "private"), ("linkedin", "unlisted")]
)
def test_x_and_linkedin_refuse_non_public_privacy(platform, privacy):
    with pytest.raises(social.SocialError, match="through the API"):
        social.privacy_for(platform, privacy)


def test_x_and_linkedin_privacy_and_caption_limits():
    assert social.privacy_for("x", "public") == "public"
    assert social.privacy_for("linkedin", "public") == "PUBLIC"
    assert len(social.caption_for("x" * 500, "", "x")) == 280
    assert len(social.caption_for("y" * 4000, "", "linkedin")) == 3000


def test_post_url_for_x_and_linkedin():
    assert social.post_url("x", "studio_x", PublishStatus("published", post_id="18900001")) == (
        "https://x.com/studio_x/status/18900001"
    )
    assert social.post_url("x", "studio_x", PublishStatus("published", post_id="bad-id")) is None
    assert social.post_url("linkedin", "studio-li", PublishStatus("published", post_id="urn:li:share:72900001")) == (
        "https://www.linkedin.com/feed/update/urn:li:share:72900001/"
    )
    assert social.post_url("linkedin", "studio-li", PublishStatus("published", post_id="not-a-urn")) is None


def test_x_publish_and_poll_records_handle_and_url(tenant, video):
    _, profile_id = tenant
    _connect(profile_id, platform="x", name="studio_x")
    pub_id = _approved(profile_id, video, platform="x", privacy="public", publish_at=T0 + timedelta(hours=1))
    rec = Recorder()
    assert _publish(rec, now=T0) is None  # waits for publish_at
    assert _publish(rec, now=T0 + timedelta(hours=1, minutes=1)) == (pub_id, S.PROCESSING)
    assert rec.made[0] == ("x", TOKEN, {"handle": "studio_x"})
    assert rec.published[0]["privacy"] == "public"

    poll_rec = Recorder(status=PublishStatus("published", post_id="18900001"))
    assert _poll(poll_rec) == {pub_id: S.PUBLISHED}
    assert _state(pub_id)[:3] == (S.PUBLISHED, "PUB-7", "https://x.com/studio_x/status/18900001")


def test_linkedin_publish_and_poll_records_author_urn_and_url(tenant, video):
    _, profile_id = tenant
    org_urn = "urn:li:organization:987654321"
    _connect(profile_id, platform="linkedin", name="acme-video", account_id=org_urn)
    pub_id = _approved(profile_id, video, platform="linkedin", privacy="public")
    rec = Recorder()
    assert _publish(rec) == (pub_id, S.PROCESSING)
    assert rec.made[0] == ("linkedin", TOKEN, {"author_urn": org_urn})
    assert rec.published[0]["privacy"] == "PUBLIC"

    post_urn = "urn:li:share:7290000000000000001"
    poll_rec = Recorder(status=PublishStatus("published", post_id=post_urn))
    assert _poll(poll_rec) == {pub_id: S.PUBLISHED}
    assert _state(pub_id)[:3] == (S.PUBLISHED, "PUB-7", f"https://www.linkedin.com/feed/update/{post_urn}/")


def test_linkedin_changed_author_urn_after_approval_is_refused_before_send(tenant, video):
    _, profile_id = tenant
    _connect(profile_id, platform="linkedin", name="acme-video", account_id="urn:li:organization:111")
    pub_id = _approved(profile_id, video, platform="linkedin", privacy="public")
    _connect(profile_id, platform="linkedin", name="acme-video", account_id="urn:li:organization:222")
    rec = Recorder()
    assert _publish(rec) == (pub_id, S.AWAITING_REVIEW)
    assert rec.published == []
    assert _state(pub_id)[3] == "destination_changed"


def test_same_video_can_be_drafted_for_x_and_linkedin_independently(tenant, video):
    _, profile_id = tenant
    _connect(profile_id, platform="x", name="studio_x")
    _connect(profile_id, platform="linkedin", name="acme-video", account_id="urn:li:person:abc123")
    x_id = _draft(profile_id, video, platform="x", privacy="public")
    li_id = _draft(profile_id, video, platform="linkedin", privacy="public")
    assert x_id != li_id
    with pytest.raises(DuplicateIntent) as exc:
        _draft(profile_id, video, platform="x", privacy="public")
    assert exc.value.existing_id == x_id
