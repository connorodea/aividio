from __future__ import annotations

import ast
import re
import secrets
import sqlite3
from pathlib import Path

import pytest

from video_studio.youtube_comment_pinned_cta import (
    CtaLinkSpec,
    EndscreenElementSpec,
    EndscreenLayoutSpec,
    LongformBridgeCandidate,
    PinnedCtaSpec,
    ShortBridgeSource,
    YouTubeFunnelConflictError,
    YouTubeFunnelNotFoundError,
    YouTubeFunnelStore,
    YouTubeFunnelValidationError,
    build_pinned_cta_comment,
    select_best_related_longform,
    validate_endscreen_layout,
    verify_funnel_receipt,
)


def test_shorts_to_longform_related_video_selector_lexical_pillar_yield_and_id_validation() -> None:
    short_src = ShortBridgeSource(
        short_video_id="dQw4w9WgXcQ",
        channel_id="UC_channel_alpha_0000001",
        title="Why 3-Point Lighting Fixes Muddy Studio Footage",
        hook_summary="Key light, fill ratio, and hair rim separation in small rooms",
        tags=("lighting", "key light", "cinematography", "studio setup"),
        pillar="camera_lighting",
        pointer_hint="Watch the full 20-minute studio lighting masterclass guide now",
    )

    # Candidate A: off-pillar clickbait with high raw RPM but weak lexical/pillar fit
    cand_off_pillar = LongformBridgeCandidate(
        video_id="OffPillar99",
        channel_id="UC_channel_alpha_0000001",
        title="My Desk Cable Management Tour 2026",
        summary="Velcro ties and under-desk trays for office monitors",
        tags=("desk tour", "productivity"),
        pillar="workspace_gear",
        duration_s=720.0,
        rpm_usd=14.0,
        bridge_impressions=1200,
        bridge_clicks=30,
        avg_view_duration_s=240.0,
    )

    # Candidate B: relevant cold-start Longform (0 bridge impressions -> Bayesian cold-start prior)
    cand_cold_start = LongformBridgeCandidate(
        video_id="ColdStart11",
        channel_id="UC_channel_alpha_0000001",
        title="3-Point Lighting Ratios for Small Studio Rooms",
        summary="Complete key light and rim separation tutorial",
        tags=("lighting", "key light", "studio setup"),
        pillar="camera_lighting",
        duration_s=840.0,
        rpm_usd=9.5,
        bridge_impressions=0,
        bridge_clicks=0,
    )

    # Candidate C: same-pillar, strong lexical/tag match AND proven historical bridge CTR * AVD yield
    cand_winner = LongformBridgeCandidate(
        video_id="BestMatch77",
        channel_id="UC_channel_alpha_0000001",
        title="Complete 3-Point Studio Lighting Setup: Key, Fill & Hair Rim",
        summary="How to fix muddy footage in small rooms with 3-point key light ratios",
        tags=("lighting", "key light", "cinematography", "studio setup"),
        pillar="camera_lighting",
        duration_s=1080.0,
        rpm_usd=12.5,
        bridge_impressions=4000,
        bridge_clicks=340,
        avg_view_duration_s=610.0,
    )

    result = select_best_related_longform(
        short_src,
        (cand_off_pillar, cand_cold_start, cand_winner),
    )

    assert result.selected_video_id == "BestMatch77"
    assert 1 <= len(result.pointer_callout) <= 35
    assert result.pointer_char_count == len(result.pointer_callout)
    assert [c.video_id for c in result.ranked_candidates] == [
        "BestMatch77",
        "ColdStart11",
        "OffPillar99",
    ]
    cold_entry = next(c for c in result.ranked_candidates if c.video_id == "ColdStart11")
    assert cold_entry.cold_start_applied is True
    assert cold_entry.effective_bridge_ctr > 0.0
    assert cold_entry.effective_avd_s > 0.0
    assert cold_entry.bridge_yield_s == pytest.approx(cold_entry.effective_bridge_ctr * cold_entry.effective_avd_s)

    # Validation failures: empty candidates, bad 11-char IDs, self-link, cross-channel, <60s non-longform
    with pytest.raises(YouTubeFunnelValidationError) as exc_empty:
        select_best_related_longform(short_src, ())
    assert exc_empty.value.status_code == 422

    with pytest.raises(YouTubeFunnelValidationError) as exc_bad_id:
        ShortBridgeSource(
            short_video_id="short_bad",
            channel_id="UC_channel_alpha_0000001",
            title="Bad ID",
            pillar="camera_lighting",
        )
    assert exc_bad_id.value.status_code == 422

    with pytest.raises(YouTubeFunnelValidationError) as exc_self:
        select_best_related_longform(
            short_src,
            (
                LongformBridgeCandidate(
                    video_id="dQw4w9WgXcQ",
                    channel_id="UC_channel_alpha_0000001",
                    title="Same ID as Short",
                    pillar="camera_lighting",
                    duration_s=600.0,
                ),
            ),
        )
    assert exc_self.value.status_code == 422

    with pytest.raises(YouTubeFunnelValidationError) as exc_cross_chan:
        select_best_related_longform(
            short_src,
            (
                LongformBridgeCandidate(
                    video_id="OtherChan22",
                    channel_id="UC_different_channel_999",
                    title="3-Point Studio Lighting",
                    pillar="camera_lighting",
                    duration_s=600.0,
                ),
            ),
        )
    assert exc_cross_chan.value.status_code == 422

    with pytest.raises(YouTubeFunnelValidationError) as exc_short_dur:
        LongformBridgeCandidate(
            video_id="TooShort045",
            channel_id="UC_channel_alpha_0000001",
            title="Another 45s Short",
            pillar="camera_lighting",
            duration_s=45.0,
        )
    assert exc_short_dur.value.status_code == 422


def test_endscreen_layout_geometry_safe_zone_min_sizes_and_concurrent_overlap_rules() -> None:
    # Valid 180s 16:9 Longform end screen with 3 concurrent non-overlapping elements (>= 12px gap)
    valid_spec = EndscreenLayoutSpec(
        video_id="LongValid11",
        video_duration_s=180.0,
        elements=(
            EndscreenElementSpec(
                element_id="vid_primary",
                element_kind="specific_video",
                target_video_id="BestMatch77",
                start_s=162.0,
                end_s=180.0,
                x_norm=0.08,
                y_norm=0.20,
                width_norm=0.32,
                height_norm=0.32,
            ),
            EndscreenElementSpec(
                element_id="pl_series",
                element_kind="playlist",
                target_playlist_id="PLlightingSeries2026AbCdEf",
                start_s=162.0,
                end_s=180.0,
                x_norm=0.45,
                y_norm=0.20,
                width_norm=0.32,
                height_norm=0.32,
            ),
            EndscreenElementSpec(
                element_id="sub_badge",
                element_kind="subscribe",
                start_s=165.0,
                end_s=180.0,
                x_norm=0.82,
                y_norm=0.30,
                width_norm=0.10,
                height_norm=0.18,
            ),
        ),
    )
    ok_res = validate_endscreen_layout(valid_spec)
    assert ok_res.passed is True
    assert ok_res.violations == ()
    assert ok_res.min_concurrent_gap_px is not None
    assert ok_res.min_concurrent_gap_px >= 12.0

    # Sequentially staged elements in [160, 170] then [170, 180] do NOT overlap concurrently
    staged_spec = EndscreenLayoutSpec(
        video_id="StagedEnd11",
        video_duration_s=180.0,
        elements=(
            EndscreenElementSpec(
                element_id="first_half",
                element_kind="best_for_viewer",
                start_s=160.0,
                end_s=170.0,
                x_norm=0.10,
                y_norm=0.25,
                width_norm=0.30,
                height_norm=0.30,
            ),
            EndscreenElementSpec(
                element_id="second_half",
                element_kind="most_recent",
                start_s=170.0,
                end_s=180.0,
                x_norm=0.10,
                y_norm=0.25,
                width_norm=0.30,
                height_norm=0.30,
            ),
        ),
    )
    assert validate_endscreen_layout(staged_spec).passed is True

    # Violations inspection in non-strict mode & 422 raising in strict=True default mode:
    # 1. Video < 25s + window outside last 20s + subscribe-only + unsafe margin + undersized subscribe
    broken_spec = EndscreenLayoutSpec(
        video_id="BrokenEnd11",
        video_duration_s=22.0,
        elements=(
            EndscreenElementSpec(
                element_id="sub_only",
                element_kind="subscribe",
                start_s=1.0,
                end_s=5.0,
                x_norm=0.02,
                y_norm=0.04,
                width_norm=0.04,  # 76.8px < 98px
                height_norm=0.08,  # 86.4px < 98px
            ),
        ),
    )
    diag = validate_endscreen_layout(broken_spec, strict=False)
    assert diag.passed is False
    codes = {v.code for v in diag.violations}
    assert "VIDEO_TOO_SHORT" in codes
    assert "MISSING_VIDEO_OR_PLAYLIST_ELEMENT" in codes
    assert "WINDOW_OUTSIDE_LAST_20S" in codes
    assert "ELEMENT_DURATION_TOO_SHORT" in codes
    assert "OUTSIDE_SAFE_ZONE" in codes
    assert "BELOW_MIN_PIXEL_SIZE" in codes

    with pytest.raises(YouTubeFunnelValidationError) as exc_strict:
        validate_endscreen_layout(broken_spec, strict=True)
    assert exc_strict.value.status_code == 422

    # 2. Pairwise gap < 12px (only 5.76px apart horizontally while concurrently visible)
    too_close_spec = EndscreenLayoutSpec(
        video_id="TooClose011",
        video_duration_s=120.0,
        elements=(
            EndscreenElementSpec(
                element_id="left_card",
                element_kind="best_for_viewer",
                start_s=105.0,
                end_s=120.0,
                x_norm=0.10,
                y_norm=0.25,
                width_norm=0.20,  # right_px = 0.30 * 1920 = 576.0
                height_norm=0.20,
            ),
            EndscreenElementSpec(
                element_id="right_card",
                element_kind="most_recent",
                start_s=110.0,
                end_s=120.0,
                x_norm=0.303,  # left_px = 581.76 -> gap = 5.76px < 12.0px!
                y_norm=0.25,
                width_norm=0.20,
                height_norm=0.20,
            ),
        ),
    )
    with pytest.raises(YouTubeFunnelValidationError) as exc_gap:
        validate_endscreen_layout(too_close_spec)
    assert exc_gap.value.status_code == 422
    assert any(v.code == "PAIRWISE_BOUNDING_BOX_OVERLAP" for v in exc_gap.value.violations)


def test_pinned_cta_comment_utm_preservation_url_security_ftc_above_fold_and_shorts_ban() -> None:
    # Longform with affiliate + sponsor where author buried vague "#sp" at the very bottom:
    # Builder prepends FTC-16-CFR-255 disclosure in first 120 chars & preserves query + fragment.
    buried_copy = (
        "Grab our studio lighting LUT pack and printable 3-point diagram for small rooms — "
        "tested across 40 creator setups with step-by-step aperture and Kelvin cheat sheets. #sp"
    )
    pack = build_pinned_cta_comment(
        PinnedCtaSpec(
            video_id="BestMatch77",
            format_kind="longform",
            body_text=buried_copy,
            campaign_slug="lighting_masterclass_q4",
            has_affiliate_link=True,
            sponsor_name="LumaGrid Labs",
            cta_links=(
                CtaLinkSpec(
                    label="Free 3-Point Diagram",
                    url="https://guides.filmfusion.studio/lighting-pack?tier=creator&lang=en#download",
                    content_tag="hero_guide",
                ),
                CtaLinkSpec(
                    label="Recommended Key Light",
                    url="https://gear.filmfusion.studio/aputure-key?sku=ap300",
                    content_tag="affiliate_gear",
                ),
            ),
        )
    )
    assert pack.ftc_disclosure_required is True
    assert pack.ftc_disclosure_prepended is True
    assert pack.ftc_disclosure_end_char is not None
    assert pack.ftc_disclosure_end_char <= 120
    first_120 = pack.rendered_comment[:120]
    assert "LumaGrid Labs" in first_120
    assert "commission" in first_120.lower()
    assert pack.link_count == 2
    assert len(pack.tagged_urls) == 2
    u0 = pack.tagged_urls[0]
    assert "tier=creator" in u0
    assert "lang=en" in u0
    assert "utm_source=youtube" in u0
    assert "utm_medium=pinned_comment" in u0
    assert "utm_campaign=lighting_masterclass_q4" in u0
    assert "utm_content=hero_guide" in u0
    assert u0.endswith("#download")

    # Author already placed unambiguous disclosure inside first 120 chars -> not duplicated
    already_clear = build_pinned_cta_comment(
        PinnedCtaSpec(
            video_id="BestMatch77",
            format_kind="longform",
            body_text=(
                "Ad / Affiliate Disclosure: Sponsored by LumaGrid Labs; qualifying links earn commission.\nFull notes:"
            ),
            campaign_slug="lighting_masterclass_q4",
            has_affiliate_link=True,
            sponsor_name="LumaGrid Labs",
            cta_links=(
                CtaLinkSpec(
                    label="Notes",
                    url="https://guides.filmfusion.studio/notes",
                ),
            ),
        )
    )
    assert already_clear.ftc_disclosure_prepended is False
    assert already_clear.ftc_disclosure_end_char is not None
    assert already_clear.ftc_disclosure_end_char <= 120

    # Shorts format: prohibits clickable https:// links (both structured cta_links and raw inline URLs)
    with pytest.raises(YouTubeFunnelValidationError) as exc_short_cta:
        build_pinned_cta_comment(
            PinnedCtaSpec(
                video_id="dQw4w9WgXcQ",
                format_kind="short",
                body_text="Check out the guide!",
                campaign_slug="short_bridge",
                cta_links=(CtaLinkSpec(label="Guide", url="https://guides.filmfusion.studio/lut"),),
            )
        )
    assert exc_short_cta.value.status_code == 422

    with pytest.raises(YouTubeFunnelValidationError) as exc_short_inline:
        build_pinned_cta_comment(
            PinnedCtaSpec(
                video_id="dQw4w9WgXcQ",
                format_kind="short",
                body_text="Full guide at https://guides.filmfusion.studio/lut right now",
                campaign_slug="short_bridge",
            )
        )
    assert exc_short_inline.value.status_code == 422

    # Shorts format WITHOUT links routes cleanly to relatedVideo
    short_clean = build_pinned_cta_comment(
        PinnedCtaSpec(
            video_id="dQw4w9WgXcQ",
            format_kind="short",
            body_text="Tap the related video link right above the title for the full 18-minute lighting setup!",
            campaign_slug="short_bridge",
            related_longform_video_id="BestMatch77",
        )
    )
    assert short_clean.link_count == 0
    assert "https://" not in short_clean.rendered_comment
    assert short_clean.related_longform_video_id == "BestMatch77"

    # Unsafe/spam URLs: http://, userinfo, bit.ly/tinyurl, loopback/RFC1918/metadata IPs, >max_links
    bad_urls = [
        "http://guides.filmfusion.studio/insecure",
        "https://creator: hunter2@guides.filmfusion.studio/pack".replace(" ", ""),
        "https://bit.ly/3xyzSpam",
        "https://tinyurl.com/ytspam1",
        "https://127.0.0.1/admin",
        "https://192.168.1.25/internal",
        "https://169.254.169.254/latest/meta-data/",
    ]
    for bad_u in bad_urls:
        with pytest.raises(YouTubeFunnelValidationError) as exc_u:
            build_pinned_cta_comment(
                PinnedCtaSpec(
                    video_id="BestMatch77",
                    format_kind="longform",
                    body_text="Download below:",
                    campaign_slug="sec_check",
                    cta_links=(CtaLinkSpec(label="Link", url=bad_u),),
                )
            )
        assert exc_u.value.status_code == 422

    with pytest.raises(YouTubeFunnelValidationError) as exc_max_links:
        build_pinned_cta_comment(
            PinnedCtaSpec(
                video_id="BestMatch77",
                format_kind="longform",
                body_text="Extra inline https://guides.filmfusion.studio/inline-extra plus two CTA links:",
                campaign_slug="link_cap",
                max_links=2,
                cta_links=(
                    CtaLinkSpec(label="One", url="https://guides.filmfusion.studio/one"),
                    CtaLinkSpec(label="Two", url="https://guides.filmfusion.studio/two"),
                ),
            )
        )
    assert exc_max_links.value.status_code == 422

    with pytest.raises(YouTubeFunnelValidationError) as exc_len_cap:
        build_pinned_cta_comment(
            PinnedCtaSpec(
                video_id="BestMatch77",
                format_kind="longform",
                body_text="A" * 10_005,
                campaign_slug="len_cap",
            )
        )
    assert exc_len_cap.value.status_code == 422


def test_hmac_funnel_receipt_sqlite_wal_store_tenant_isolation_and_symlink_guards(
    tmp_path: Path,
) -> None:
    hmac_mat = secrets.token_bytes(32)
    db_file = tmp_path / "youtube_funnel.sqlite3"
    store = YouTubeFunnelStore(db_file, signing_material=hmac_mat)

    assert hmac_mat.hex() not in repr(store)
    assert hmac_mat.hex() not in str(store)

    pragmas = store.inspect_pragmas()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    short_src = ShortBridgeSource(
        short_video_id="ShortBridge",
        channel_id="UC_channel_alpha_0000001",
        title="Quick Lighting Fix",
        tags=("lighting",),
        pillar="camera_lighting",
    )
    rel = select_best_related_longform(
        short_src,
        (
            LongformBridgeCandidate(
                video_id="LongTarget1",
                channel_id="UC_channel_alpha_0000001",
                title="Full Lighting Masterclass",
                tags=("lighting",),
                pillar="camera_lighting",
                duration_s=900.0,
            ),
        ),
    )
    endscreen = validate_endscreen_layout(
        EndscreenLayoutSpec(
            video_id="LongTarget1",
            video_duration_s=900.0,
            elements=(
                EndscreenElementSpec(
                    element_id="e1",
                    element_kind="best_for_viewer",
                    start_s=885.0,
                    end_s=900.0,
                    x_norm=0.15,
                    y_norm=0.25,
                    width_norm=0.30,
                    height_norm=0.30,
                ),
            ),
        )
    )
    pinned = build_pinned_cta_comment(
        PinnedCtaSpec(
            video_id="LongTarget1",
            format_kind="longform",
            body_text="Resources from this episode:",
            campaign_slug="ep_lighting",
            has_affiliate_link=True,
            cta_links=(
                CtaLinkSpec(
                    label="Checklist",
                    url="https://guides.filmfusion.studio/checklist",
                ),
            ),
        )
    )

    saved = store.save_funnel_pack(
        tenant_id="tenant_alpha",
        channel_id="UC_channel_alpha_0000001",
        primary_video_id="LongTarget1",
        format_kind="longform",
        related_selection=rel,
        endscreen_result=endscreen,
        pinned_comment=pinned,
        idempotency_tag="pack-v1",
    )
    assert verify_funnel_receipt(saved.receipt, signing_material=hmac_mat) is True

    # Idempotent replay returns identical pack_id & receipt signature
    replay = store.save_funnel_pack(
        tenant_id="tenant_alpha",
        channel_id="UC_channel_alpha_0000001",
        primary_video_id="LongTarget1",
        format_kind="longform",
        related_selection=rel,
        endscreen_result=endscreen,
        pinned_comment=pinned,
        idempotency_tag="pack-v1",
    )
    assert replay.pack_id == saved.pack_id
    assert replay.receipt.signature_hex == saved.receipt.signature_hex

    # Conflicting payload under same idempotency_tag -> 409 Conflict
    with pytest.raises(YouTubeFunnelConflictError) as exc_conflict:
        store.save_funnel_pack(
            tenant_id="tenant_alpha",
            channel_id="UC_channel_alpha_0000001",
            primary_video_id="Different11",
            format_kind="longform",
            idempotency_tag="pack-v1",
        )
    assert exc_conflict.value.status_code == 409

    # Strict 404 tenant isolation
    with pytest.raises(YouTubeFunnelNotFoundError) as exc_tenant:
        store.get_funnel_pack(tenant_id="tenant_bravo", pack_id=saved.pack_id)
    assert exc_tenant.value.status_code == 404

    # Receipt tamper detection -> 422
    tampered_receipt = saved.receipt.model_copy(update={"pinned_comment_digest": "0" * 64})
    with pytest.raises(YouTubeFunnelValidationError) as exc_tamper:
        verify_funnel_receipt(tampered_receipt, signing_material=hmac_mat)
    assert exc_tamper.value.status_code == 422

    # SQLite stored signature tamper -> 422 on read
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE youtube_funnel_packs SET receipt_signature_hex = ? WHERE pack_id = ?",
            ("f" * 64, saved.pack_id),
        )
        conn.commit()
    with pytest.raises(YouTubeFunnelValidationError) as exc_db_tamper:
        store.get_funnel_pack(tenant_id="tenant_alpha", pack_id=saved.pack_id)
    assert exc_db_tamper.value.status_code == 422

    # Symlink DB path -> 422
    symlink_db = tmp_path / "symlink_funnel.sqlite3"
    symlink_db.symlink_to(db_file)
    with pytest.raises(YouTubeFunnelValidationError) as exc_sym:
        YouTubeFunnelStore(symlink_db, signing_material=hmac_mat)
    assert exc_sym.value.status_code == 422


def test_module_ast_and_guardrail_invariants() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "youtube_comment_pinned_cta.py"
    test_path = Path(__file__).resolve()

    src_text = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src_text, filename=str(mod_path))

    banned_roots = {
        "cv2",
        "opencv",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned_roots

    env_prefix = "V" + "S_"
    env_pat = re.compile(rf"\b{env_prefix}[A-Z0-9_]+\b")
    for p in (mod_path, test_path):
        txt = p.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None
