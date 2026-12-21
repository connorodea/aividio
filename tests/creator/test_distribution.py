from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from video_studio.creator.config import CreatorConfig, Target
from video_studio.creator.distribution import Publisher, delivery_key, delivery_payload
from video_studio.creator.media import sha256_file
from video_studio.creator.postiz import MediaNotReady, PublicationRejected, PublicationUncertain
from video_studio.creator.state import StateError, Store, fingerprint, write_json

NOW = datetime(2026, 11, 17, 18, tzinfo=UTC)
TIKTOK_SETTINGS = {
    "privacy_level": "PUBLIC_TO_EVERYONE",
    "duet": False,
    "stitch": False,
    "comment": True,
    "autoAddMusic": "no",
    "brand_content_toggle": False,
    "brand_organic_toggle": False,
    "content_posting_method": "DIRECT_POST",
}


class FakePostiz:
    base_url = "https://api.postiz.com/public/v1"

    def __init__(self, targets):
        self.channels = [{"id": t.integration_id, "provider": t.provider, "disabled": False} for t in targets]
        self.uploads = []
        self.posts = []
        self.failures = {}
        self.rows = []
        self.before_create = None
        self.reconcile_calls = []
        self.results = {}

    def list_integrations(self):
        return self.channels

    def upload(self, path):
        self.uploads.append(path)
        return {
            "id": f"media-{len(self.uploads)}",
            "path": f"https://uploads.postiz.com/{path.name}",
            "status": "ready",
        }

    def create_post(self, integration_id, provider, media, title, content, settings, **kwargs):
        call = {
            "integration_id": integration_id,
            "provider": provider,
            "media": media,
            "title": title,
            "content": content,
            "settings": settings,
            **kwargs,
        }
        self.posts.append(call)
        if self.before_create:
            self.before_create(call)
        if integration_id in self.failures:
            raise self.failures.pop(integration_id)
        post_id = f"post-{len(self.posts)}"
        self.rows.append({"id": post_id, "integration": {"id": integration_id, "providerIdentifier": provider}})
        return {
            "post_id": post_id,
            "integration_id": integration_id,
            "state": "draft" if kwargs["mode"] == "draft" else "submitted",
            "provider": provider,
            "posting_method": settings.get("content_posting_method"),
        }

    def list_posts(self, _start, _end):
        return self.rows

    def reconcile(self, post_id, _start, _end, *, posting_method=None):
        self.reconcile_calls.append(post_id)
        return self.results.get(
            post_id, {"post_id": post_id, "state": "submitted", "url": None, "provider_state": "QUEUE", "reason": None}
        )


def target(provider="youtube", *, account=None, **kwargs):
    name = account or provider
    return Target(name=name, integration_id=name + "-account", provider=provider, mode="now", **kwargs)


def recording(store, char="a", *, assets=1, thumbnail=False):
    state = {"id": char * 64, "status": "prepared", "deliveries": {}, "media_uploads": {}}
    store.save(state)
    directory = store.directory(state["id"])
    prepared = []
    for index in range(assets):
        path = directory / f"clip-{index + 1}.mp4"
        path.write_bytes(f"original media {char} {index}".encode())
        asset = {
            "id": f"clip-{index + 1}",
            "kind": "short",
            "file": path.name,
            "sha256": sha256_file(path),
            "title": "Attention and artificial intelligence",
            "description": "A detailed original conversation.",
            "short_content": "One thought about attention. #AI",
            "tags": ["AI"],
            "text": "Source transcript",
            "qa": {"duration_seconds": 30, "width": 1080, "height": 1920},
        }
        if thumbnail:
            thumb = directory / f"clip-{index + 1}.jpg"
            thumb.write_bytes(b"synthetic thumbnail")
            asset["thumbnail"] = thumb.name
            asset["thumbnail_sha256"] = sha256_file(thumb)
        prepared.append(asset)
    manifest = {"version": 1, "recording_id": state["id"], "assets": prepared}
    write_json(directory / "manifest.json", manifest)
    return state, manifest


@pytest.fixture
def setup(tmp_path, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr("video_studio.creator.distribution._now", lambda: clock[0])
    monkeypatch.setattr(
        "video_studio.creator.distribution.inspect_video",
        lambda path, **kwargs: {
            "duration_seconds": 30,
            "width": 1080,
            "height": 1920,
            "video_codec": "h264",
            "audio_codec": "aac",
            "has_audio": True,
        },
    )
    store = Store(tmp_path / "profile")

    def build(targets):
        config = CreatorConfig(targets=targets)
        api = FakePostiz(targets)
        return Publisher(config, store, api), api

    return store, build, clock


def only_delivery(state):
    assert len(state["deliveries"]) == 1
    return next(iter(state["deliveries"].values()))


def test_explicit_retry_of_corrected_definite_refusal(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    api.failures["youtube-account"] = PublicationRejected("Rejected", status_code=400)
    publisher.publish(state)
    key = next(iter(state["deliveries"]))
    assert only_delivery(state)["state"] == "failed"
    publisher.retry_rejected(state, key)
    assert only_delivery(state)["state"] == "submitted"
    assert len(api.posts) == 2  # first attempt received a definite refusal and never made a post


@pytest.mark.parametrize(
    "state_name,post_id,status",
    [
        ("reconciliation_required", None, 500),
        ("submitting", None, None),
        ("failed", "already-created", 400),
        ("failed", None, 500),
        ("published", "live", 400),
    ],
)
def test_operator_retry_cannot_reset_unknown_or_accepted_post(setup, state_name, post_id, status):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, _ = build([target()])
    key = delivery_key("clip-1", "youtube-account")
    state["deliveries"][key] = {"state": state_name, "post_id": post_id, "status_code": status}
    with pytest.raises(StateError, match="confirmed HTTP 4xx"):
        publisher.retry_rejected(state, key)


def test_reuses_media_and_never_duplicates_acknowledged_posts(setup):
    store, build, _ = setup
    state, _ = recording(store, thumbnail=True)
    publisher, api = build([target(), target("instagram")])
    publisher.publish(state)
    assert len(api.posts) == 2
    assert len(api.uploads) == 2  # One video shared across accounts, one YouTube thumbnail.
    assert all(item["state"] == "submitted" for item in state["deliveries"].values())
    assert state["status"] == "prepared"
    publisher.publish(store.load(state["id"]))
    assert len(api.posts) == 2
    assert len(api.uploads) == 2


def test_payload_is_platform_specific_and_uses_reviewed_overrides(setup):
    store, _, _ = setup
    _, manifest = recording(store)
    asset = manifest["assets"][0]
    asset["overrides"] = {
        "instagram": {
            "title": "A considered title",
            "content": "A personal reflection",
            "settings": {"post_type": "story"},
        }
    }
    youtube = delivery_payload(asset, target())
    instagram = delivery_payload(asset, target("instagram"))
    linkedin = delivery_payload(asset, target("linkedin"))
    assert youtube["content"] == asset["description"]
    assert youtube["settings"]["tags"] == [{"value": "AI", "label": "AI"}]
    assert linkedin["content"] == asset["description"]
    assert instagram["content"] == "A personal reflection"
    assert instagram["settings"]["post_type"] == "story"
    assert instagram["media_sha256"] == asset["sha256"]


def test_metadata_changed_after_submission_warns_without_creating_duplicate(setup):
    store, build, _ = setup
    state, manifest = recording(store)
    publisher, api = build([target()])
    publisher.publish(state)
    manifest["assets"][0]["title"] = "A different thought"
    write_json(store.directory(state["id"]) / "manifest.json", manifest)
    publisher.publish(state)
    assert len(api.posts) == 1
    assert only_delivery(state)["state"] == "submitted"
    assert "no_duplicate" in only_delivery(state)["warning"]


def test_changed_video_bytes_fail_before_upload(setup):
    store, build, _ = setup
    state, _ = recording(store)
    (store.directory(state["id"]) / "clip-1.mp4").write_bytes(b"unreviewed replacement")
    publisher, api = build([target()])
    publisher.publish(state)
    assert only_delivery(state)["state"] == "held"
    assert not api.uploads and not api.posts


def test_pending_media_recovers_by_polling_without_uploading_again(setup, monkeypatch):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    pending = {"id": "media-1", "path": "https://uploads.postiz.com/clip-1.mp4", "status": "processing"}
    polls = []

    def upload(path):
        api.uploads.append(path)
        raise MediaNotReady(pending)

    def media_status(media_id):
        polls.append(media_id)
        return {**pending, "status": "processing" if len(polls) == 1 else "ready"}

    monkeypatch.setattr(api, "upload", upload)
    monkeypatch.setattr(api, "media_status", media_status, raising=False)
    publisher.publish(state)
    assert only_delivery(state)["state"] == "held"
    assert not api.posts
    publisher.publish(state)
    assert not api.posts
    publisher.publish(state)
    assert only_delivery(state)["state"] == "submitted"
    assert len(api.uploads) == 1 and len(api.posts) == 1 and len(polls) == 2


def test_changed_video_bytes_after_submission_do_not_reupload(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    publisher.publish(state)
    (store.directory(state["id"]) / "clip-1.mp4").write_bytes(b"replacement")
    publisher.publish(state)
    assert len(api.uploads) == 1 and len(api.posts) == 1
    assert "bytes_changed" in only_delivery(state)["warning"]


def test_thumbnail_must_match_its_preparation_checksum(setup):
    store, build, _ = setup
    state, _ = recording(store, thumbnail=True)
    (store.directory(state["id"]) / "clip-1.jpg").write_bytes(b"changed thumbnail")
    publisher, api = build([target()])
    publisher.publish(state)
    assert only_delivery(state)["state"] == "held"
    assert "thumbnail bytes changed" in only_delivery(state)["reason"]
    assert not api.uploads and not api.posts


@pytest.mark.parametrize("escape", ["../outside.mp4", "/outside.mp4", "symlink"])
def test_media_cannot_escape_recording_directory(setup, tmp_path, escape):
    store, build, _ = setup
    state, manifest = recording(store)
    if escape == "symlink":
        outside = tmp_path / "outside.mp4"
        outside.write_bytes(b"outside")
        (store.directory(state["id"]) / "escape.mp4").symlink_to(outside)
        escape = "escape.mp4"
    manifest["assets"][0]["file"] = escape
    write_json(store.directory(state["id"]) / "manifest.json", manifest)
    publisher, api = build([target()])
    publisher.publish(state)
    assert only_delivery(state)["state"] == "held"
    assert not api.uploads and not api.posts


@pytest.mark.parametrize(
    "channels,reason",
    [
        ([], "missing_or_disabled"),
        ([{"id": "youtube-account", "provider": "youtube", "disabled": True}], "missing_or_disabled"),
        ([{"id": "youtube-account", "provider": "instagram", "disabled": False}], "does_not_match"),
    ],
)
def test_account_and_platform_are_verified_before_upload(setup, channels, reason):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    api.channels = channels
    publisher.publish(state)
    assert reason in only_delivery(state)["reason"]
    assert not api.uploads and not api.posts


def test_platform_failure_does_not_block_other_accounts(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target(), target("instagram")])
    api.failures["youtube-account"] = PublicationRejected("YouTube refused metadata", status_code=400)
    publisher.publish(state)
    assert len(api.posts) == 2
    assert state["deliveries"][delivery_key("clip-1", "youtube-account")]["state"] == "failed"
    assert state["deliveries"][delivery_key("clip-1", "instagram-account")]["state"] == "submitted"
    publisher.publish(state)
    assert len(api.posts) == 2


def test_submission_intent_is_durable_before_request(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])

    def before_request(_call):
        entry = only_delivery(store.load(state["id"]))
        assert entry["state"] == "submitting"
        assert entry["submitted_at"]
        assert entry["payload_sha256"]

    api.before_create = before_request
    publisher.publish(state)


def test_uncertain_response_is_never_resubmitted(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    api.failures["youtube-account"] = PublicationUncertain("HTTP response lost")
    publisher.publish(state)
    assert only_delivery(state)["state"] == "reconciliation_required"
    publisher.publish(store.load(state["id"]))
    assert len(api.posts) == 1


def test_process_crash_during_request_stays_uncertain_after_restart(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    api.failures["youtube-account"] = SystemExit("simulate abrupt worker exit")
    with pytest.raises(SystemExit):
        publisher.publish(state)
    loaded = store.load(state["id"])
    assert only_delivery(loaded)["state"] == "submitting"
    publisher.publish(loaded)
    assert only_delivery(loaded)["state"] == "reconciliation_required"
    assert len(api.posts) == 1


def test_crash_after_ack_before_receipt_save_never_resubmits(setup, monkeypatch):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    original_save = store.save

    def fail_after_ack(value):
        if value.get("deliveries") and only_delivery(value)["state"] == "submitted":
            raise OSError("simulated disk failure")
        original_save(value)

    monkeypatch.setattr(store, "save", fail_after_ack)
    with pytest.raises(OSError):
        publisher.publish(state)
    monkeypatch.setattr(store, "save", original_save)
    loaded = store.load(state["id"])
    assert only_delivery(loaded)["state"] == "submitting"
    publisher.publish(loaded)
    assert only_delivery(loaded)["state"] == "reconciliation_required"
    assert len(api.posts) == 1


def test_rate_limit_waits_then_retries_known_refusal_only(setup):
    store, build, clock = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    api.failures["youtube-account"] = PublicationRejected("Rate limited", status_code=429, retry_after=120)
    publisher.publish(state)
    assert only_delivery(state)["state"] == "failed"
    publisher.publish(state)
    assert len(api.posts) == 1
    clock[0] += timedelta(seconds=121)
    publisher.publish(state)
    assert len(api.posts) == 2
    assert len(api.uploads) == 1
    assert only_delivery(state)["state"] == "submitted"


def test_schedule_is_reserved_across_recordings_before_submission(setup):
    store, _, _ = setup
    route = Target(
        name="YouTube",
        integration_id="youtube-account",
        provider="youtube",
        mode="schedule",
        delay_minutes=30,
        interval_hours=24,
    )
    config = CreatorConfig(targets=[route])
    api = FakePostiz([route])
    publisher = Publisher(config, store, api)
    first, _ = recording(store, "a")
    second, _ = recording(store, "b")
    publisher.publish(first)
    publisher.publish(second)
    first_date = only_delivery(first)["publish_at"]
    second_date = only_delivery(second)["publish_at"]
    assert datetime.fromisoformat(first_date) == NOW + timedelta(minutes=30)
    assert datetime.fromisoformat(second_date) == NOW + timedelta(minutes=30, hours=24)
    assert api.posts[0]["publish_at"].tzinfo == UTC
    assert api.posts[1]["publish_at"].tzinfo == UTC


def test_requested_draft_is_permanently_deduplicated(setup):
    store, _, _ = setup
    route = Target(name="YouTube", integration_id="youtube-account", provider="youtube", mode="draft")
    api = FakePostiz([route])
    publisher = Publisher(CreatorConfig(targets=[route]), store, api)
    state, _ = recording(store)
    publisher.publish(state)
    publisher.publish(state)
    assert only_delivery(state)["state"] == "draft"
    assert state["distribution_state"] == "draft"
    assert len(api.posts) == 1


def test_tiktok_needs_consent_bound_to_exact_media_and_settings(setup):
    store, build, _ = setup
    route = target("tiktok", settings=TIKTOK_SETTINGS)
    state, manifest = recording(store)
    publisher, api = build([route])
    publisher.publish(state)
    assert only_delivery(state)["state"] == "needs_consent"
    assert not api.uploads and not api.posts
    asset = manifest["assets"][0]
    asset["tiktok_consents"] = {
        route.integration_id: {
            "payload_sha256": fingerprint(delivery_payload(asset, route)),
            "reviewed_at": NOW.isoformat(),
            "creator_controls_confirmed": True,
        }
    }
    write_json(store.directory(state["id"]) / "manifest.json", manifest)
    publisher.publish(state)
    assert len(api.posts) == 1
    assert only_delivery(state)["state"] == "submitted"


def test_tiktok_metadata_change_invalidates_consent_before_upload(setup):
    store, build, _ = setup
    route = target("tiktok", settings=TIKTOK_SETTINGS)
    state, manifest = recording(store)
    asset = manifest["assets"][0]
    asset["tiktok_consents"] = {
        route.integration_id: {
            "payload_sha256": fingerprint(delivery_payload(asset, route)),
            "reviewed_at": NOW.isoformat(),
            "creator_controls_confirmed": True,
        }
    }
    asset["short_content"] = "Changed statement"
    write_json(store.directory(state["id"]) / "manifest.json", manifest)
    publisher, api = build([route])
    publisher.publish(state)
    assert only_delivery(state)["state"] == "needs_consent"
    assert not api.uploads and not api.posts


def test_tiktok_settings_are_not_invented(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target("tiktok")])
    publisher.publish(state)
    assert only_delivery(state)["state"] == "held"
    assert "explicit" in only_delivery(state)["reason"]
    assert not api.uploads and not api.posts


def test_duration_limit_is_checked_against_media_before_upload(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target(max_duration_seconds=20)])
    publisher.publish(state)
    assert only_delivery(state)["reason"] == "video_exceeds_target_duration_limit"
    assert not api.uploads and not api.posts


def test_reconcile_only_reports_provider_confirmed_publication(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    publisher.publish(state)
    publisher.reconcile(state)
    assert only_delivery(state)["state"] == "submitted"
    api.results["post-1"] = {
        "post_id": "post-1",
        "state": "published",
        "url": "https://www.youtube.com/watch?v=verified",
        "provider_state": "PUBLISHED",
        "reason": None,
    }
    publisher.reconcile(state)
    assert only_delivery(state)["state"] == "published"
    assert state["distribution_state"] == "published"
    assert only_delivery(state)["url"].endswith("verified")


def test_reconcile_rejects_receipt_for_another_account(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    publisher.publish(state)
    api.rows[0]["integration"]["id"] = "other-account"
    publisher.reconcile(state)
    assert only_delivery(state)["state"] == "reconciliation_required"
    assert not api.reconcile_calls
    publisher.publish(state)
    assert len(api.posts) == 1


def test_known_missing_receipt_is_not_republished(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    publisher.publish(state)
    api.rows = []
    publisher.reconcile(state)
    assert only_delivery(state)["state"] == "reconciliation_required"
    publisher.publish(state)
    assert len(api.posts) == 1


def test_operator_can_link_only_matching_existing_receipt(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    api.failures["youtube-account"] = PublicationUncertain("lost receipt")
    publisher.publish(state)
    key = next(iter(state["deliveries"]))
    api.rows = [{"id": "recovered", "integration": {"id": "other-account", "providerIdentifier": "youtube"}}]
    with pytest.raises(StateError, match="another social account"):
        publisher.link_receipt(state, key, "recovered")
    api.rows[0]["integration"]["id"] = "youtube-account"
    publisher.link_receipt(state, key, "recovered")
    assert only_delivery(state)["post_id"] == "recovered"
    assert only_delivery(state)["state"] == "submitted"
    assert len(api.posts) == 1


def test_one_remote_receipt_cannot_be_claimed_by_two_recordings(setup):
    store, build, _ = setup
    first, _ = recording(store, "a")
    second, _ = recording(store, "b")
    publisher, api = build([target()])
    publisher.publish(first)
    api.failures["youtube-account"] = PublicationUncertain("lost receipt")
    publisher.publish(second)
    with pytest.raises(StateError, match="already attached"):
        publisher.link_receipt(second, next(iter(second["deliveries"])), "post-1")


def test_removed_targets_cannot_receive_new_publications(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([])
    publisher.publish(state)
    assert state["distribution_state"] == "no_targets"
    assert not api.uploads and not api.posts


def test_receipts_are_bound_to_publisher_origin(setup):
    store, build, _ = setup
    state, _ = recording(store)
    publisher, api = build([target()])
    publisher.publish(state)
    only_delivery(state)["postiz_base_url"] = "https://other-publisher.example/public/v1"
    publisher.publish(state)
    assert only_delivery(state)["state"] == "reconciliation_required"
    assert len(api.posts) == 1


def test_manifest_recording_identity_must_match_state(setup):
    store, build, _ = setup
    state, manifest = recording(store)
    manifest["recording_id"] = "b" * 64
    write_json(store.directory(state["id"]) / "manifest.json", manifest)
    publisher, api = build([target()])
    with pytest.raises(StateError, match="does not identify"):
        publisher.publish(state)
    assert not api.uploads and not api.posts
