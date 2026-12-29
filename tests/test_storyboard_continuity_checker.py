from __future__ import annotations

import ast
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio.storyboard_continuity_checker import (
    ChannelStylePalette,
    EntityAnchorSpec,
    EntityRegistry,
    SceneFrameInput,
    ScenePromptSpec,
    StoryboardContinuityNotFoundError,
    StoryboardContinuityStore,
    StoryboardContinuityValidationError,
    audit_visual_style_continuity,
    compute_frame_dhash64,
    derive_entity_seed,
    detect_duplicate_scene_frames,
    evaluate_storyboard_continuity,
    hamming_distance64,
    verify_continuity_receipt,
    verify_entity_prompt_continuity,
)


def _save_patterned_png(
    path: Path,
    *,
    size: tuple[int, int] = (180, 320),
    bg_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
    stripe_mode: str = "left_bar",
) -> Path:
    img = Image.new("RGB", size, bg_rgb)
    draw = ImageDraw.Draw(img)
    w, h = size
    if stripe_mode == "left_bar":
        draw.rectangle((0, 0, w // 3, h), fill=accent_rgb)
        draw.ellipse((w // 2, h // 4, w - 15, (3 * h) // 4), fill=accent_rgb)
    elif stripe_mode == "top_diag":
        draw.polygon([(0, 0), (w, 0), (0, h)], fill=accent_rgb)
    elif stripe_mode == "checker":
        step_x = max(1, w // 4)
        step_y = max(1, h // 4)
        for gy in range(4):
            for gx in range(4):
                if (gx + gy) % 2 == 0:
                    draw.rectangle(
                        (gx * step_x, gy * step_y, (gx + 1) * step_x, (gy + 1) * step_y),
                        fill=accent_rgb,
                    )
    img.save(path, format="PNG")
    return path


def test_dhash64_recycled_scene_detection_callback_exemptions_and_bomb_guard(tmp_path: Path) -> None:
    f1 = _save_patterned_png(
        tmp_path / "s1.png",
        bg_rgb=(18, 28, 48),
        accent_rgb=(230, 175, 45),
        stripe_mode="left_bar",
    )
    # Near-identical recycled render (1 RGB step difference -> identical/near-zero Hamming distance)
    f2_dup = _save_patterned_png(
        tmp_path / "s2_dup.png",
        bg_rgb=(19, 29, 49),
        accent_rgb=(229, 174, 46),
        stripe_mode="left_bar",
    )
    f3_distinct = _save_patterned_png(
        tmp_path / "s3_distinct.png",
        bg_rgb=(18, 28, 48),
        accent_rgb=(230, 175, 45),
        stripe_mode="checker",
    )

    h1 = compute_frame_dhash64(f1)
    h2 = compute_frame_dhash64(f2_dup)
    h3 = compute_frame_dhash64(f3_distinct)
    assert hamming_distance64(h1, h2) <= 2
    assert hamming_distance64(h1, h3) > 10

    dups = detect_duplicate_scene_frames(
        [
            SceneFrameInput(scene_id="sc-1", image_path=f1),
            SceneFrameInput(scene_id="sc-2", image_path=f2_dup),
            SceneFrameInput(scene_id="sc-3", image_path=f3_distinct),
        ],
        max_duplicate_hamming=6,
    )
    assert len(dups) == 1
    assert (dups[0].scene_a_id, dups[0].scene_b_id) == ("sc-1", "sc-2")

    # Intentional callback OR Shorts seamless loop_seam_pair suppresses false-positive duplicate alert
    assert (
        detect_duplicate_scene_frames(
            [
                SceneFrameInput(scene_id="sc-1", image_path=f1),
                SceneFrameInput(scene_id="sc-2", image_path=f2_dup, intentional_callback=True),
            ],
            max_duplicate_hamming=6,
        )
        == []
    )
    assert (
        detect_duplicate_scene_frames(
            [
                SceneFrameInput(scene_id="sc-open", image_path=f1),
                SceneFrameInput(scene_id="sc-mid", image_path=f3_distinct),
                SceneFrameInput(scene_id="sc-loop", image_path=f2_dup),
            ],
            max_duplicate_hamming=6,
            loop_seam_pair=("sc-open", "sc-loop"),
        )
        == []
    )

    # Pixel ceiling / decompression-bomb guard -> 422
    with pytest.raises(StoryboardContinuityValidationError) as bomb_exc:
        compute_frame_dhash64(f1, max_pixels=1_000)
    assert bomb_exc.value.status_code == 422


def test_cie_lab_palette_drift_aspect_ratio_and_flash_jump_auditor(tmp_path: Path) -> None:
    palette = ChannelStylePalette(
        palette_id="pal-noir-gold",
        hex_colors=("#121C30", "#E6AF2D"),
        max_palette_delta_e=24.0,
    )
    # Invalid hex rejected with 422
    with pytest.raises(StoryboardContinuityValidationError):
        ChannelStylePalette(palette_id="pal-bad", hex_colors=("not-a-hex",))

    sc_dark_brand = _save_patterned_png(
        tmp_path / "dark_brand.png",
        size=(180, 320),
        bg_rgb=(18, 28, 48),  # #121C30 (low L*)
        accent_rgb=(18, 28, 48),
        stripe_mode="left_bar",
    )
    sc_flash_neon = _save_patterned_png(
        tmp_path / "flash_neon.png",
        size=(180, 320),
        bg_rgb=(245, 255, 250),  # Near-white L* ~ 98 -> huge L* jump from #121C30 (L* ~ 11)!
        accent_rgb=(0, 255, 180),  # Off-brand neon cyan -> palette drift!
        stripe_mode="checker",
    )
    sc_wrong_ar = _save_patterned_png(
        tmp_path / "wrong_ar.png",
        size=(320, 180),  # 16:9 instead of 9:16!
        bg_rgb=(18, 28, 48),
        accent_rgb=(230, 175, 45),
        stripe_mode="top_diag",
    )

    audit_bad = audit_visual_style_continuity(
        [
            SceneFrameInput(scene_id="s1", image_path=sc_dark_brand, transition_kind="hard_cut"),
            SceneFrameInput(scene_id="s2", image_path=sc_flash_neon, transition_kind="hard_cut"),
            SceneFrameInput(scene_id="s3", image_path=sc_wrong_ar, transition_kind="dip_to_black"),
        ],
        palette=palette,
        max_untransitioned_luma_jump=55.0,
    )
    assert "s2" in audit_bad.style_drift_scenes
    assert "s3" in audit_bad.aspect_ratio_mismatch_scenes
    assert len(audit_bad.flash_jumps) == 1
    assert (audit_bad.flash_jumps[0].from_scene_id, audit_bad.flash_jumps[0].to_scene_id) == ("s1", "s2")
    assert audit_bad.flash_jumps[0].delta_l_star > 55.0

    # Switching s1->s2 transition from hard_cut to dip_to_black resolves the flash-jump violation!
    audit_dipped = audit_visual_style_continuity(
        [
            SceneFrameInput(scene_id="s1", image_path=sc_dark_brand, transition_kind="hard_cut"),
            SceneFrameInput(scene_id="s2", image_path=sc_flash_neon, transition_kind="dip_to_black"),
        ],
        palette=palette,
        max_untransitioned_luma_jump=55.0,
    )
    assert audit_dipped.flash_jumps == []


def test_entity_prompt_anchor_verifier_and_deterministic_31bit_seed() -> None:
    seed_1 = derive_entity_seed("proj-alpha", "host_maya")
    seed_2 = derive_entity_seed("proj-alpha", "host_maya")
    seed_other = derive_entity_seed("proj-alpha", "prop_chronometer")
    assert seed_1 == seed_2
    assert seed_1 != seed_other
    assert 1 <= seed_1 <= 2_147_483_647

    registry = EntityRegistry(
        project_id="proj-alpha",
        global_style_prefix="35mm editorial documentary lighting",
        required_negative_tokens=("watermark", "text overlay", "extra limbs"),
        entities=(
            EntityAnchorSpec(
                entity_id="host_maya",
                canonical_anchor_tokens=("cobalt linen blazer", "silver rimmed glasses"),
                required_style_tokens=("shallow depth of field",),
            ),
        ),
    )

    good_res = verify_entity_prompt_continuity(
        registry,
        [
            ScenePromptSpec(
                scene_id="sc-1",
                positive_prompt=(
                    "35mm editorial documentary lighting, presenter in cobalt linen blazer "
                    "and silver rimmed glasses speaking in studio, shallow depth of field"
                ),
                negative_prompt="blurry, watermark, text overlay, extra limbs, lowres",
                referenced_entity_ids=("host_maya",),
                assigned_seed=seed_1,
            )
        ],
    )
    assert good_res.passed is True
    assert good_res.violations == []

    bad_res = verify_entity_prompt_continuity(
        registry,
        [
            ScenePromptSpec(
                scene_id="sc-drift",
                positive_prompt="presenter in red hoodie speaking outside with watermark",
                negative_prompt="blurry",
                referenced_entity_ids=("host_maya",),
                assigned_seed=seed_1 + 1,
            )
        ],
    )
    assert bad_res.passed is False
    kinds = {v.violation_kind for v in bad_res.violations}
    assert "missing_global_style_prefix" in kinds
    assert "missing_entity_anchor_token" in kinds
    assert "banned_artifact_in_positive_prompt" in kinds
    assert "missing_negative_hygiene_token" in kinds
    assert "entity_seed_mismatch" in kinds


def test_composite_receipt_store_tenant_isolation_tamper_symlink_and_ast_hygiene(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe(32)
    db_path = tmp_path / "storyboard_continuity.sqlite3"
    store = StoryboardContinuityStore(db_path=db_path, signing_secret=secret)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    assert secret not in repr(store)

    f1 = _save_patterned_png(
        tmp_path / "ok1.png",
        bg_rgb=(18, 28, 48),
        accent_rgb=(230, 175, 45),
        stripe_mode="left_bar",
    )
    f2 = _save_patterned_png(
        tmp_path / "ok2.png",
        bg_rgb=(18, 28, 48),
        accent_rgb=(230, 175, 45),
        stripe_mode="checker",
    )
    palette = ChannelStylePalette(palette_id="pal-ok", hex_colors=("#121C30", "#E6AF2D"))
    registry = EntityRegistry(
        project_id="proj-ok",
        global_style_prefix="cinematic studio keylight",
        entities=(EntityAnchorSpec(entity_id="narrator", canonical_anchor_tokens=("navy turtleneck",)),),
    )
    narrator_seed = derive_entity_seed("proj-ok", "narrator")

    receipt = evaluate_storyboard_continuity(
        tenant_id="tenant-one",
        project_id="proj-ok",
        storyboard_id="sb-86",
        scenes=[
            SceneFrameInput(scene_id="s1", image_path=f1),
            SceneFrameInput(scene_id="s2", image_path=f2),
        ],
        palette=palette,
        registry=registry,
        scene_prompts=[
            ScenePromptSpec(
                scene_id="s1",
                positive_prompt="cinematic studio keylight, presenter in navy turtleneck at desk",
                negative_prompt="watermark, text overlay, extra limbs",
                referenced_entity_ids=("narrator",),
                assigned_seed=narrator_seed,
            ),
            ScenePromptSpec(
                scene_id="s2",
                positive_prompt="cinematic studio keylight, close-up b-roll hardware diagram",
                negative_prompt="watermark, text overlay, extra limbs",
            ),
        ],
        signing_secret=secret,
    )
    assert receipt.overall_passed is True
    assert receipt.continuity_score == pytest.approx(100.0)
    assert verify_continuity_receipt(receipt, signing_secret=secret) is True

    store.save_receipt(receipt)
    loaded = store.get_receipt("tenant-one", receipt.receipt_id)
    assert loaded.receipt_id == receipt.receipt_id

    # Cross-tenant read -> 404 StoryboardContinuityNotFoundError
    with pytest.raises(StoryboardContinuityNotFoundError) as nf_exc:
        store.get_receipt("tenant-two", receipt.receipt_id)
    assert nf_exc.value.status_code == 404

    # Tampered receipt rejected both directly and on SQLite load -> 422
    tampered = receipt.model_copy(update={"continuity_score": 12.0})
    with pytest.raises(StoryboardContinuityValidationError):
        verify_continuity_receipt(tampered, signing_secret=secret)

    with sqlite3.connect(db_path) as raw_conn:
        raw_conn.execute(
            "UPDATE storyboard_continuity_receipts SET continuity_score = 12.0 WHERE receipt_id = ?",
            (receipt.receipt_id,),
        )
        raw_conn.commit()
    with pytest.raises(StoryboardContinuityValidationError):
        store.get_receipt("tenant-one", receipt.receipt_id)

    # Symlink image and symlink DB rejected with 422; standard OS TemporaryDirectory portable check
    sym_img = tmp_path / "sym.png"
    sym_img.symlink_to(f1)
    with pytest.raises(StoryboardContinuityValidationError):
        compute_frame_dhash64(sym_img)

    sym_db = tmp_path / "sym.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(StoryboardContinuityValidationError):
        StoryboardContinuityStore(db_path=sym_db, signing_secret=secret)

    with tempfile.TemporaryDirectory() as std_tmp:
        portable = StoryboardContinuityStore(db_path=Path(std_tmp) / "ok.sqlite3", signing_secret=secret)
        assert portable.inspect_pragmas()["journal_mode"] == "wal"

    # AST & token hygiene scan across module + test file (including zero sibling package imports!)
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "storyboard_continuity_checker.py"
    this_path = Path(__file__).resolve()
    allowed_mod = {"pydantic", "PIL", "video_studio"}
    allowed_test = {"pydantic", "PIL", "pytest", "video_studio"}
    banned_roots = {
        "cv2",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    env_token_re = re.compile(r"\b" + "VS" + r"_[A-Z0-9_]+\b")

    anim_pkg = "video_studio" + ".anim"

    for target in (mod_path, this_path):
        src_text = target.read_text(encoding="utf-8")
        assert env_token_re.search(src_text) is None
        assert anim_pkg not in src_text
        tree = ast.parse(src_text, filename=str(target))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            else:
                continue
            for full_name in names:
                assert not full_name.startswith(anim_pkg)
                root = full_name.split(".")[0]
                assert root not in banned_roots
                if target == mod_path:
                    assert root in sys.stdlib_module_names or root in allowed_mod
                else:
                    assert root in sys.stdlib_module_names or root in allowed_test
    assert os.path.exists(mod_path)
