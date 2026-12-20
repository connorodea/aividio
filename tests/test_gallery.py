"""TDD test suite for first-party sample gallery and remixable projects (task 09-006)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from PIL import Image

from video_studio import gallery, templates, timeline, voices

# ---------------------------------------------------------------------------
# 1. Curated first-party gallery catalog & provenance guardrails
# ---------------------------------------------------------------------------


def test_gallery_catalog_has_five_plus_categories_valid_templates_voices_and_provenance() -> None:
    items = gallery.list_gallery_samples()
    assert len(items) >= 5
    categories = {item["category"] for item in items}
    assert len(categories) >= 5

    for item in items:
        sample = gallery.get_gallery_sample(item["sample_id"])
        gallery.validate_gallery_sample(sample)
        assert sample.template_id in templates.TEMPLATES
        parsed_voice = voices.parse_voice_id(sample.voice_id)
        assert parsed_voice is not None
        assert sample.provenance.source in gallery.ALLOWED_GALLERY_PROVENANCE_SOURCES
        assert sample.provenance.license
        assert sample.provenance.author
        assert len(sample.scenes) >= 3

    # Category filter works
    first_cat = items[0]["category"]
    filtered = gallery.list_gallery_samples(category=first_cat)
    assert len(filtered) >= 1
    assert all(entry["category"] == first_cat for entry in filtered)

    with pytest.raises(gallery.GalleryNotFoundError) as exc_nf:
        gallery.get_gallery_sample("nonexistent-sample-slug")
    assert exc_nf.value.status_code == 404


@pytest.mark.parametrize(
    ("bad_source", "bad_url", "bad_topic"),
    [
        ("youtube", "https://www.youtube.com/watch?v=abc12345", "Clean topic"),
        ("video-studio-gallery", "https://www.tiktok.com/@user/video/12345", "Clean topic"),
        ("video-studio-gallery", None, "Rip https://www.instagram.com/reel/XYZ123/ clip"),
        ("video-studio-gallery", "https://x.com/user/status/999", "Clean topic"),
        ("untrusted-scrape", None, "Clean topic"),
        ("video-studio-gallery", None, "Check https://vimeo.com/12345678"),
    ],
)
def test_validate_gallery_sample_rejects_prohibited_sources_and_missing_provenance(
    bad_source: str,
    bad_url: str | None,
    bad_topic: str,
) -> None:
    base = gallery.get_gallery_sample(gallery.list_gallery_samples()[0]["sample_id"])
    tampered = base.model_copy(
        update={
            "topic": bad_topic,
            "provenance": timeline.Provenance(
                source=bad_source,
                license="CC0-1.0-first-party",
                author="Video Studio Editorial",
                url=bad_url,
            ),
        }
    )
    with pytest.raises(gallery.GalleryError) as exc_bad:
        gallery.validate_gallery_sample(tampered)
    assert exc_bad.value.status_code == 422

    missing_license = base.model_copy(
        update={
            "provenance": timeline.Provenance(
                source="video-studio-gallery",
                license="",
                author="Video Studio Editorial",
            )
        }
    )
    with pytest.raises(gallery.GalleryError) as exc_lic:
        gallery.validate_gallery_sample(missing_license)
    assert exc_lic.value.status_code == 422


# ---------------------------------------------------------------------------
# 2. Deterministic 540x960 poster card generation
# ---------------------------------------------------------------------------


def test_render_gallery_poster_png_is_deterministic_and_matches_sha256(tmp_path: Path) -> None:
    sample = gallery.get_gallery_sample(gallery.list_gallery_samples()[0]["sample_id"])
    p1, sha1 = gallery.render_gallery_poster_png(sample, tmp_path / "poster_a.png")
    p2, sha2 = gallery.render_gallery_poster_png(sample.sample_id, tmp_path / "poster_b.png")

    assert p1.is_file() and p2.is_file()
    assert sha1 == sha2
    assert hashlib.sha256(p1.read_bytes()).hexdigest() == sha1

    with Image.open(p1) as img:
        assert img.size == (540, 960)


# ---------------------------------------------------------------------------
# 3. "Use this" remix prefill & overrides validation
# ---------------------------------------------------------------------------


def test_build_remix_prefill_applies_overrides_and_validates_template_and_voice() -> None:
    sample_id = gallery.list_gallery_samples()[0]["sample_id"]
    default_prefill = gallery.build_remix_prefill(sample_id)
    assert default_prefill["source_sample_id"] == sample_id
    assert default_prefill["template"] in templates.TEMPLATES
    assert voices.parse_voice_id(default_prefill["voice"]) is not None
    assert "[visual:" in default_prefill["script"]
    assert default_prefill["provenance_summary"]["source"] in gallery.ALLOWED_GALLERY_PROVENANCE_SOURCES

    remixed = gallery.build_remix_prefill(
        sample_id,
        topic_override="How geothermal heat pumps stabilize winter grid demand",
        template_override="minimal",
        voice_override="af_sky",
    )
    assert remixed["topic"] == "How geothermal heat pumps stabilize winter grid demand"
    assert remixed["template"] == "minimal"
    assert remixed["voice"] == "af_sky"
    assert "geothermal heat pumps" in remixed["script"].lower()

    with pytest.raises(gallery.GalleryNotFoundError) as exc_404:
        gallery.build_remix_prefill("missing-sample-id")
    assert exc_404.value.status_code == 404

    with pytest.raises(gallery.GalleryError) as exc_tpl:
        gallery.build_remix_prefill(sample_id, template_override="unknown-preset")
    assert exc_tpl.value.status_code == 422

    with pytest.raises(gallery.GalleryError) as exc_voice:
        gallery.build_remix_prefill(sample_id, voice_override="not_a_kokoro_voice")
    assert exc_voice.value.status_code == 422


# ---------------------------------------------------------------------------
# 4. GalleryRemixStore CRUD + strict 404 tenant isolation
# ---------------------------------------------------------------------------


def test_gallery_remix_store_crud_and_strict_404_cross_tenant_isolation(tmp_path: Path) -> None:
    store = gallery.GalleryRemixStore(tmp_path / "remix_workspace")
    sample_id = gallery.list_gallery_samples()[1]["sample_id"]

    draft = store.create_remix_draft(
        "tenant-alpha",
        sample_id,
        title="Alpha Custom Metric Breakdown",
        topic_override="Why cohort net retention compounds faster than top-of-funnel spend",
        template_override="bold",
        voice_override="af_heart",
    )
    rid = draft["remix_id"]
    assert draft["status"] == "draft"
    assert draft["source_sample_id"] == sample_id

    updated = store.update_remix_draft(
        "tenant-alpha",
        rid,
        title="Alpha Updated Breakdown",
        template="cinematic",
        voice="am_michael",
    )
    assert updated["title"] == "Alpha Updated Breakdown"
    assert updated["template"] == "cinematic"
    assert updated["voice"] == "am_michael"
    assert len(store.list_remix_drafts("tenant-alpha")) == 1
    assert store.list_remix_drafts("tenant-beta") == []

    # Cross-tenant read, update, render, and delete all raise 404 GalleryNotFoundError
    with pytest.raises(gallery.GalleryNotFoundError) as exc_get:
        store.get_remix_draft("tenant-beta", rid)
    assert exc_get.value.status_code == 404

    with pytest.raises(gallery.GalleryNotFoundError) as exc_upd:
        store.update_remix_draft("tenant-beta", rid, title="Hijack")
    assert exc_upd.value.status_code == 404

    with pytest.raises(gallery.GalleryNotFoundError) as exc_ren:
        store.render_remix_draft("tenant-beta", rid)
    assert exc_ren.value.status_code == 404

    with pytest.raises(gallery.GalleryNotFoundError) as exc_del:
        store.delete_remix_draft("tenant-beta", rid)
    assert exc_del.value.status_code == 404

    # Path traversal remix_id returns 404; invalid tenant_id returns 422
    with pytest.raises(gallery.GalleryNotFoundError):
        store.get_remix_draft("tenant-alpha", "../escape")
    with pytest.raises(gallery.GalleryError) as exc_tid:
        store.list_remix_drafts("../bad-tenant")
    assert exc_tid.value.status_code == 422

    assert store.delete_remix_draft("tenant-alpha", rid)["deleted"] is True
    with pytest.raises(gallery.GalleryNotFoundError):
        store.get_remix_draft("tenant-alpha", rid)


# ---------------------------------------------------------------------------
# 5. End-to-end 1080x1920@30fps MP4 render for sample & remixed draft
# ---------------------------------------------------------------------------


def test_render_gallery_sample_and_remix_draft_produce_verified_1080x1920_mp4_with_provenance(
    tmp_path: Path,
) -> None:
    base_sample = gallery.get_gallery_sample(gallery.list_gallery_samples()[0]["sample_id"])
    # Trim scene durations slightly so real MP4 render executes fast while exercising full xfade + audio + captions
    compact_scenes = [sc.model_copy(update={"duration_ms": 1600}) for sc in base_sample.scenes[:3]]
    fast_sample = base_sample.model_copy(update={"scenes": compact_scenes})

    sample_out = tmp_path / "sample_render"
    res = gallery.render_gallery_sample_mp4(fast_sample, sample_out)
    mp4_path = Path(res["output_mp4"])
    assert mp4_path.is_file() and mp4_path.stat().st_size > 10_000

    ver = res["verification"]
    assert ver["ok"] is True
    assert ver["width"] == 1080
    assert ver["height"] == 1920
    assert ver["fps"] == 30.0
    assert ver["video_codec"] == "h264"
    assert ver["audio_codec"] == "aac"
    assert abs(ver["duration_ms"] - res["timeline_duration_ms"]) <= 150
    assert ver["mean_volume_db"] > -32.0
    assert ver["min_frame_stddev"] > 4.0

    tl = timeline.Timeline.model_validate_json(Path(res["timeline_json"]).read_text(encoding="utf-8"))
    prov_check = gallery.verify_timeline_provenance(tl, sample_out)
    assert prov_check["asset_count"] == len(tl.assets) >= 6
    assert prov_check["verified"] is True

    # Tampering with an asset's provenance or sha256 fails verify_timeline_provenance with 422
    bad_asset = tl.assets[0].model_copy(update={"sha256": "0" * 64})
    bad_tl = tl.model_copy(update={"assets": [bad_asset, *tl.assets[1:]]})
    with pytest.raises(gallery.GalleryError) as exc_sha:
        gallery.verify_timeline_provenance(bad_tl, sample_out)
    assert exc_sha.value.status_code == 422

    # Tenant remix draft also renders end-to-end into an isolated child MP4
    store = gallery.GalleryRemixStore(tmp_path / "tenant_remixes")
    draft = store.create_remix_draft(
        "tenant-render",
        base_sample.sample_id,
        topic_override="How undersea fiber cables route intercontinental traffic",
        template_override="minimal",
        voice_override="af_sky",
    )
    # Shorten draft scene durations to 1500ms each for fast cold-QA execution
    short_scenes = [{**sc, "duration_ms": 1500} for sc in draft["scenes"][:2]]
    store.update_remix_draft("tenant-render", draft["remix_id"], scenes=short_scenes)

    rendered_draft = store.render_remix_draft("tenant-render", draft["remix_id"])
    assert rendered_draft["status"] == "rendered"
    assert Path(rendered_draft["output_mp4"]).is_file()
    assert rendered_draft["verification"]["width"] == 1080
    assert rendered_draft["verification"]["height"] == 1920
