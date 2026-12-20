"""Durable fan-out from one prepared recording to explicitly configured accounts.

All public methods run while the caller holds ``Store.locked()``. A receipt in
``submitting`` is intentionally never retried after restart: the HTTP request
may have reached the publisher before the worker stopped.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from video_studio.creator.config import CreatorConfig, Target
from video_studio.creator.media import MediaValidationError, inspect_video, sha256_file
from video_studio.creator.postiz import (
    CONTENT_LIMITS,
    MediaNotReady,
    PostizClient,
    PostizError,
    PostizUnavailable,
    PublicationRejected,
    PublicationUncertain,
    _content_length,
    _provider_settings,
)
from video_studio.creator.state import StateError, Store, fingerprint

_NO_RESUBMIT = {"submitted", "published", "draft", "needs_action", "reconciliation_required"}


def _now() -> datetime:
    return datetime.now(UTC)


def _date(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError
        return result.astimezone(UTC)
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise StateError("A stored publishing timestamp is invalid; inspect the receipt before continuing.") from None


def delivery_key(asset_id: str, integration_id: str) -> str:
    return fingerprint({"asset_id": asset_id, "integration_id": integration_id})


def delivery_payload(asset: dict, target: Target) -> dict[str, Any]:
    """Exact editable text/settings identity used for delivery and TikTok consent.

    Media bytes are represented by their checksum, so an upload URL expiring or
    changing cannot invalidate an otherwise unchanged creator decision.
    """
    overrides = asset.get("overrides", {})
    if not isinstance(overrides, dict) or not isinstance(overrides.get(target.name, {}), dict):
        raise PublicationRejected("Per-channel metadata overrides must be objects.")
    selected = overrides.get(target.name, {})
    if set(selected) - {"title", "content", "settings"}:
        raise PublicationRejected("Channel overrides support only title, content, and settings.")
    title = selected.get("title", asset.get("title"))
    long_caption = asset.get("kind") == "long" or target.provider in {"youtube", "linkedin", "linkedin-page"}
    content = selected.get("content", asset.get("description" if long_caption else "short_content"))
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise PublicationRejected("A prepared title of 1 to 200 characters is required.")
    if (
        not isinstance(content, str)
        or not content.strip()
        or _content_length(target.provider, content) > CONTENT_LIMITS[target.provider]
    ):
        raise PublicationRejected(f"The prepared caption does not fit {target.provider}.")
    if target.provider == "youtube" and ("<" in content or ">" in content):
        raise PublicationRejected("YouTube descriptions cannot include angle brackets.")
    override_settings = selected.get("settings", {})
    if not isinstance(override_settings, dict):
        raise PublicationRejected("Channel settings override must be an object.")
    settings = {**target.settings, **override_settings}
    if target.provider == "youtube" and "tags" not in settings:
        tags = asset.get("tags", [])
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise PublicationRejected("Prepared video tags must be a list of strings.")
        settings["tags"] = [{"value": tag, "label": tag} for tag in tags]
    if settings.get("thumbnail") is not None:
        raise PublicationRejected("Use the prepared thumbnail file instead of an external thumbnail override.")
    settings = _provider_settings(target.provider, title, settings, thumbnail=None)
    digest = asset.get("sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise PublicationRejected("The prepared video checksum is missing or invalid.")
    return {
        "title": title,
        "content": content,
        "settings": settings,
        "media_sha256": digest,
        "integration_id": target.integration_id,
        "provider": target.provider,
    }


class Publisher:
    def __init__(self, config: CreatorConfig, store: Store, postiz: PostizClient):
        if postiz.base_url.rstrip("/") != config.postiz_base_url.rstrip("/"):
            raise StateError("The publishing client does not match this profile's configured origin.")
        self.config, self.store, self.postiz = config, store, postiz
        self.origin = config.postiz_base_url.rstrip("/")

    def _save(self, state: dict) -> None:
        self.store.save(state)

    def _directory(self, state: dict) -> Path:
        directory = self.store.directory(state["id"]).resolve()
        if not directory.is_relative_to(self.store.root):
            raise StateError("The recording directory escapes this creator profile.")
        return directory

    def _path(self, directory: Path, filename: Any) -> Path:
        if not isinstance(filename, str) or not filename or Path(filename).name != filename:
            raise MediaValidationError("Prepared media must use a filename inside its recording directory.")
        path = (directory / filename).resolve()
        if not path.is_relative_to(directory) or not path.is_file():
            raise MediaValidationError("Prepared media is missing or outside its recording directory.")
        return path

    def _manifest(self, state: dict) -> tuple[Path, list[dict]]:
        directory = self._directory(state)
        path = self._path(directory, "manifest.json")
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise StateError("The prepared recording manifest cannot be read.") from None
        if (
            not isinstance(manifest, dict)
            or manifest.get("version") != 1
            or manifest.get("recording_id") != state["id"]
            or not isinstance(manifest.get("assets"), list)
        ):
            raise StateError("The prepared manifest does not identify this recording.")
        ids: set[str] = set()
        for asset in manifest["assets"]:
            if (
                not isinstance(asset, dict)
                or not isinstance(asset.get("id"), str)
                or not asset["id"]
                or asset["id"] in ids
                or asset.get("kind") not in {"long", "short"}
            ):
                raise StateError("The prepared manifest contains invalid or repeated assets.")
            ids.add(asset["id"])
        return directory, manifest["assets"]

    def _preflight(self, directory: Path, asset: dict) -> tuple[Path, dict]:
        path = self._path(directory, asset.get("file"))
        if path.suffix.lower() != ".mp4" or sha256_file(path) != asset.get("sha256"):
            raise MediaValidationError(
                "Prepared video bytes changed or their checksum is invalid; prepare a new edition."
            )
        # prepare() already fully decoded this exact checksum. Probe again here
        # for duration/format limits without repeatedly decoding a long episode.
        qa = inspect_video(path, vertical=asset["kind"] == "short", full_decode=False)
        if qa.get("video_codec") != "h264" or qa.get("audio_codec") != "aac":
            raise MediaValidationError("Publishing requires an H.264 MP4 with AAC audio.")
        duration = qa.get("duration_seconds")
        if not isinstance(duration, int | float) or not math.isfinite(duration) or duration <= 0:
            raise MediaValidationError("The prepared duration must be finite and positive.")
        return path, qa

    def _entry(self, state: dict, key: str, asset: dict, target: Target) -> dict:
        return state["deliveries"].setdefault(
            key,
            {
                "asset_id": asset["id"],
                "target_name": target.name,
                "integration_id": target.integration_id,
                "provider": target.provider,
                "postiz_base_url": self.origin,
                "state": "pending",
                "mode": target.mode,
                "created_at": _now().isoformat(),
            },
        )

    def _hold(self, state: dict, entry: dict, reason: str, *, state_name: str = "held") -> None:
        entry.update(state=state_name, reason=reason, updated_at=_now().isoformat())
        self._save(state)

    def _existing(self, state: dict, entry: dict, payload_hash: str, thumbnail_hash: str | None, mode: str) -> bool:
        if entry.get("state") == "submitting":
            self._hold(
                state,
                entry,
                "interrupted_submission_check_postiz_before_retrying",
                state_name="reconciliation_required",
            )
        if entry.get("state") in _NO_RESUBMIT:
            if (
                entry.get("payload_sha256") != payload_hash
                or entry.get("thumbnail_sha256") != thumbnail_hash
                or entry.get("mode") != mode
            ):
                entry["warning"] = "media_or_metadata_changed_after_submission_no_duplicate_created"
                entry["current_payload_sha256"] = payload_hash
                self._save(state)
            return True
        if entry.get("state") == "failed":
            retry_at = entry.get("retry_after")
            if entry.get("status_code") != 429 or not retry_at or _date(retry_at) > _now():
                return True
        return False

    def _has_consent(self, asset: dict, target: Target, payload_hash: str) -> bool:
        consents = asset.get("tiktok_consents", {})
        if not isinstance(consents, dict):
            return False
        consent = consents.get(target.integration_id)
        if (
            not isinstance(consent, dict)
            or consent.get("payload_sha256") != payload_hash
            or consent.get("creator_controls_confirmed") is not True
        ):
            return False
        try:
            reviewed = _date(consent.get("reviewed_at"))
        except StateError:
            return False
        return reviewed <= _now() + timedelta(minutes=5)

    def _reserve_slot(self, state: dict, key: str, entry: dict, target: Target) -> datetime | None:
        if target.mode != "schedule":
            entry.pop("publish_at", None)
            return None
        now = _now()
        if entry.get("publish_at") and _date(entry["publish_at"]) > now:
            return _date(entry["publish_at"])
        slot = now + timedelta(minutes=target.delay_minutes)
        for recording in self.store.all():
            for other_key, other in recording.get("deliveries", {}).items():
                if recording["id"] == state["id"] and other_key == key:
                    continue
                if other.get("integration_id") != target.integration_id or other.get("postiz_base_url") != self.origin:
                    continue
                if other.get("publish_at"):
                    slot = max(slot, _date(other["publish_at"]) + timedelta(hours=target.interval_hours))
        entry["publish_at"] = slot.isoformat()
        entry["publish_at_local"] = slot.astimezone(ZoneInfo(self.config.timezone)).isoformat()
        return slot

    def _upload(self, state: dict, path: Path, digest: str) -> dict:
        if sha256_file(path) != digest:
            raise MediaValidationError("Media changed before upload; prepare a new edition.")
        cached = state["media_uploads"].get(digest)
        if cached is not None:
            if cached.get("postiz_base_url") != self.origin:
                raise StateError("A cached upload belongs to another publishing origin.")
            if cached.get("status") != "ready":
                checked = self.postiz.media_status(cached["id"])
                state["media_uploads"][digest] = cached = {**checked, "postiz_base_url": self.origin}
                self._save(state)
                if cached.get("status") != "ready":
                    raise MediaNotReady({k: cached[k] for k in ("id", "path", "status")})
            return {k: cached[k] for k in ("id", "path", "status")}
        try:
            media = self.postiz.upload(path)
        except MediaNotReady as error:
            state["media_uploads"][digest] = {**error.media, "postiz_base_url": self.origin}
            self._save(state)
            raise
        if sha256_file(path) != digest:
            raise MediaValidationError("Media changed during upload; no post was submitted.")
        state["media_uploads"][digest] = {**media, "postiz_base_url": self.origin}
        self._save(state)
        return media

    def _reject(self, state: dict, entry: dict, error: PublicationRejected) -> None:
        entry.update(state="failed", reason=str(error), status_code=error.status_code)
        if error.status_code == 429:
            entry["retry_after"] = (_now() + timedelta(seconds=max(1, error.retry_after or 3600))).isoformat()
        else:
            entry.pop("retry_after", None)
        self._save(state)

    def _summarize(self, state: dict) -> dict:
        states = {entry["state"] for entry in state.get("deliveries", {}).values()}
        if not states:
            result = "no_targets"
        elif states == {"published"}:
            result = "published"
        elif states <= {"draft", "published"}:
            result = "draft"
        elif states & {"reconciliation_required", "needs_consent", "needs_action", "held"}:
            result = "needs_action"
        elif "failed" in states:
            result = "failed"
        else:
            result = "submitted" if "submitted" in states else "pending"
        state["distribution_state"] = result
        self._save(state)
        return state

    def publish(self, state: dict) -> dict:
        directory, assets = self._manifest(state)
        state.setdefault("deliveries", {})
        state.setdefault("media_uploads", {})
        routes = [
            (asset, target) for asset in assets for target in self.config.targets if asset["kind"] in target.formats
        ]
        if not routes:
            return self._summarize(state)
        try:
            channels = {channel["id"]: channel for channel in self.postiz.list_integrations()}
        except PostizError as error:
            state["distribution_error"] = str(error)
            self._save(state)
            return state
        state.pop("distribution_error", None)
        prepared: dict[str, tuple[Path, dict] | str] = {}
        for asset, target in routes:
            key = delivery_key(asset["id"], target.integration_id)
            entry = self._entry(state, key, asset, target)
            if entry.get("postiz_base_url") != self.origin or entry.get("provider") != target.provider:
                self._hold(state, entry, "delivery_origin_or_provider_changed", state_name="reconciliation_required")
                continue
            if entry.get("state") == "submitting":
                self._hold(
                    state,
                    entry,
                    "interrupted_submission_check_postiz_before_retrying",
                    state_name="reconciliation_required",
                )
            try:
                payload = delivery_payload(asset, target)
                payload_hash = fingerprint(payload)
                thumbnail = None
                thumbnail_hash = None
                if target.provider == "youtube" and asset.get("thumbnail"):
                    thumbnail = self._path(directory, asset["thumbnail"])
                    thumbnail_hash = sha256_file(thumbnail)
                    if thumbnail_hash != asset.get("thumbnail_sha256"):
                        raise MediaValidationError("Prepared thumbnail bytes changed; prepare a new edition.")
            except (PublicationRejected, MediaValidationError, OSError) as error:
                if entry.get("state") in _NO_RESUBMIT:
                    entry["warning"] = "submitted_asset_metadata_is_no_longer_valid"
                    self._save(state)
                else:
                    self._hold(
                        state, entry, str(error) if not isinstance(error, OSError) else "prepared_media_cannot_be_read"
                    )
                continue
            if entry.get("state") in _NO_RESUBMIT:
                try:
                    unchanged = sha256_file(self._path(directory, asset.get("file"))) == asset.get("sha256")
                except (MediaValidationError, OSError):
                    unchanged = False
                if not unchanged:
                    entry["warning"] = "submitted_video_bytes_changed_no_duplicate_created"
                    self._save(state)
            if self._existing(state, entry, payload_hash, thumbnail_hash, target.mode):
                continue
            entry.update(
                payload_sha256=payload_hash,
                media_sha256=payload["media_sha256"],
                thumbnail_sha256=thumbnail_hash,
                mode=target.mode,
                payload=payload,
            )
            channel = channels.get(target.integration_id)
            if channel is None or channel.get("disabled") is not False:
                self._hold(state, entry, "target_account_is_missing_or_disabled")
                continue
            if channel.get("provider", channel.get("identifier")) != target.provider:
                self._hold(state, entry, "target_account_provider_does_not_match")
                continue
            if asset["id"] not in prepared:
                try:
                    prepared[asset["id"]] = self._preflight(directory, asset)
                except (MediaValidationError, OSError) as error:
                    prepared[asset["id"]] = (
                        str(error) if not isinstance(error, OSError) else "prepared_media_cannot_be_read"
                    )
            local = prepared[asset["id"]]
            if isinstance(local, str):
                self._hold(state, entry, local)
                continue
            path, qa = local
            if qa["duration_seconds"] > target.max_duration_seconds:
                self._hold(state, entry, "video_exceeds_target_duration_limit")
                continue
            if target.provider == "tiktok" and not self._has_consent(asset, target, payload_hash):
                self._hold(
                    state, entry, "review_exact_tiktok_media_metadata_and_creator_controls", state_name="needs_consent"
                )
                continue
            slot = self._reserve_slot(state, key, entry, target)
            entry.update(state="prepared", reason=None)
            self._save(state)
            try:
                media = self._upload(state, path, payload["media_sha256"])
                thumb_ref = self._upload(state, thumbnail, thumbnail_hash) if thumbnail is not None else None
                if sha256_file(path) != payload["media_sha256"]:
                    raise MediaValidationError("Media changed after preparation; no post was submitted.")
            except PublicationRejected as error:
                self._reject(state, entry, error)
                continue
            except (MediaNotReady, PostizUnavailable, MediaValidationError, OSError) as error:
                self._hold(
                    state, entry, str(error) if not isinstance(error, OSError) else "prepared_media_cannot_be_read"
                )
                continue
            # This durable write precedes the only non-idempotent operation.
            entry.update(
                state="submitting",
                submitted_at=_now().isoformat(),
                posting_method=payload["settings"].get("content_posting_method"),
            )
            self._save(state)
            try:
                result = self.postiz.create_post(
                    target.integration_id,
                    target.provider,
                    media,
                    payload["title"],
                    payload["content"],
                    payload["settings"],
                    mode=target.mode,
                    publish_at=slot,
                    thumbnail=thumb_ref,
                )
            except PublicationRejected as error:
                self._reject(state, entry, error)
                continue
            except PublicationUncertain:
                self._hold(
                    state,
                    entry,
                    "post_outcome_unknown_check_postiz_before_retrying",
                    state_name="reconciliation_required",
                )
                continue
            except PostizError:
                self._hold(
                    state,
                    entry,
                    "post_submission_interrupted_check_postiz_before_retrying",
                    state_name="reconciliation_required",
                )
                continue
            entry.update(result)
            entry.update(reason=None, acknowledged_at=_now().isoformat())
            entry.pop("retry_after", None)
            self._save(state)
        return self._summarize(state)

    def _window(self, entry: dict) -> tuple[datetime, datetime]:
        dates = [_date(entry["created_at"]), _now()]
        dates.extend(_date(entry[key]) for key in ("submitted_at", "publish_at") if entry.get(key))
        return min(dates) - timedelta(days=1), max(dates) + timedelta(days=1)

    def _verify_receipt(self, entry: dict, post_id: str) -> tuple[datetime, datetime]:
        if entry.get("postiz_base_url") != self.origin:
            raise StateError("This receipt belongs to another publisher origin.")
        start, end = self._window(entry)
        rows = [row for row in self.postiz.list_posts(start, end) if row.get("id") == post_id]
        if len(rows) != 1:
            raise StateError("The post receipt was not found unambiguously in the expected date window.")
        integration = rows[0].get("integration", {})
        if (
            integration.get("id") != entry["integration_id"]
            or integration.get("providerIdentifier") != entry["provider"]
        ):
            raise StateError("The post receipt belongs to another social account or platform.")
        return start, end

    def reconcile(self, state: dict) -> dict:
        for entry in state.get("deliveries", {}).values():
            if entry.get("state") == "submitting":
                self._hold(
                    state,
                    entry,
                    "interrupted_submission_check_postiz_before_retrying",
                    state_name="reconciliation_required",
                )
            if entry.get("state") == "published" or not entry.get("post_id"):
                continue
            try:
                start, end = self._verify_receipt(entry, entry["post_id"])
                result = self.postiz.reconcile(entry["post_id"], start, end, posting_method=entry.get("posting_method"))
            except StateError as error:
                entry.update(
                    state="reconciliation_required", reason="receipt_identity_or_presence_not_verified", url=None
                )
                entry["last_reconcile_error"] = str(error)
                self._save(state)
                continue
            except PostizError as error:
                entry["last_reconcile_error"] = str(error)
                self._save(state)
                continue
            if result["state"] == "missing":
                entry.update(state="reconciliation_required", reason="known_post_is_missing_do_not_resubmit", url=None)
            else:
                entry.update(result)
            entry["reconciled_at"] = _now().isoformat()
            entry.pop("last_reconcile_error", None)
            self._save(state)
        return self._summarize(state)

    def link_receipt(self, state: dict, key: str, post_id: str) -> dict:
        """Recover a lost response after the operator identified its Postiz ID."""
        entry = state.get("deliveries", {}).get(key)
        if entry is None or entry.get("state") not in {"submitting", "reconciliation_required"}:
            raise StateError("Only an uncertain delivery can have its receipt linked.")
        for recording in self.store.all():
            for other_key, other in recording.get("deliveries", {}).items():
                if other.get("post_id") == post_id and (recording["id"] != state["id"] or other_key != key):
                    raise StateError("This post receipt is already attached to another delivery.")
        self._verify_receipt(entry, post_id)
        entry.update(post_id=post_id, state="submitted", reason="operator_linked_existing_receipt")
        self._save(state)
        return self.reconcile(state)

    def retry_rejected(self, state: dict, key: str) -> dict:
        """Operator retry after fixing a definite HTTP refusal; never reuse an uncertain intent."""
        entry = state.get("deliveries", {}).get(key)
        if (
            entry is None
            or entry.get("state") != "failed"
            or entry.get("post_id")
            or not isinstance(entry.get("status_code"), int)
            or not 400 <= entry["status_code"] < 500
        ):
            raise StateError("Only a confirmed HTTP 4xx refusal with no post ID can be retried this way.")
        entry.update(state="pending", reason="operator_retry_after_confirmed_refusal")
        entry.pop("retry_after", None)
        entry.pop("status_code", None)
        self._save(state)
        return self.publish(state)
