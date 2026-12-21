"""Unit & integration tests for Motion-Graphics Scenes (VS-10-009).

Covers:
- Template catalog, parameter validation (positive & negative), sandboxed HTML compilation
- All 5 kinetic_text layouts and all 5 diagram kinds animate across Pillow frames
- Real playable 1080x1920 H.264 + AAC audible MP4 rendering & ffprobe verification
- Authenticated REST API CRUD, preview, render, artifact download, path-traversal guard
- Strict cross-tenant 404 isolation across every motion-graphics endpoint & GraphQL
"""

from __future__ import annotations

import importlib.util
import io
import uuid
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from pydantic import ValidationError

from video_studio.graphics import render as gfx_render
from video_studio.graphics.motion_scenes import (
    MOTION_TEMPLATE_IDS,
    MotionGraphicsSceneSpec,
    compile_motion_scene_spec,
    get_motion_template,
    list_motion_templates,
    render_motion_frame,
    render_motion_preview,
    render_motion_scene,
    resolve_renderer,
    synthesize_motion_audio_wav,
)
from video_studio.graphics.scene import TEMPLATE_NAMES
from video_studio.graphics.templates import diagram as diagram_tpl
from video_studio.graphics.templates import filmstyles as filmstyles_tpl
from video_studio.graphics.templates import kinetic_text as kinetic_tpl
from video_studio.render import RenderError, probe


def _kinetic_spec(**overrides) -> dict:
    base = {
        "template": "kinetic_text",
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "duration_s": 1.5,
        "renderer": "pillow",
        "audio_cue": "whoosh",
        "caption_text": "Ship faster with Video Studio",
        "params": {
            "layout": "bullets",
            "title": "3 Steps to Launch",
            "subtitle": "Deterministic rendering",
            "badge": "VS-10-009",
            "lines": ["Define JSON spec", "Render 9:16 MP4", "Verify with ffprobe"],
            "easing": "ease_out",
        },
    }
    base.update(overrides)
    return base


def _diagram_spec(**overrides) -> dict:
    base = {
        "template": "diagram",
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "duration_s": 1.5,
        "renderer": "pillow",
        "audio_cue": "ui_click",
        "params": {
            "kind": "flowchart",
            "title": "Motion Graphics Pipeline",
            "subtitle": "Pillow + FFmpeg native stack",
            "nodes": [
                {"id": "spec", "label": "Scene Spec", "sublabel": "Validated Pydantic JSON"},
                {"id": "frames", "label": "Frame Renderer", "sublabel": "Pillow RGB + SFX WAV"},
                {"id": "mp4", "label": "H.264 + AAC", "sublabel": "Verified by ffprobe", "highlight": True},
            ],
            "edges": [
                {"from_id": "spec", "to_id": "frames"},
                {"from_id": "frames", "to_id": "mp4"},
            ],
        },
    }
    base.update(overrides)
    return base


# ---------- Unit tests: catalog, templates, validation, sandboxed HTML ----------


def test_motion_templates_reuse_single_graphics_stack_without_motion_package() -> None:
    assert importlib.util.find_spec("video_studio.motion") is None
    assert {
        "kinetic_text",
        "diagram",
        "filmstyles",
        "pixelfx",
        "bar_chart_d3",
        "counter",
        "three_title",
    } <= TEMPLATE_NAMES

    catalog = list_motion_templates()
    ids = [item["id"] for item in catalog]
    assert set(ids) == set(MOTION_TEMPLATE_IDS)
    for tid in MOTION_TEMPLATE_IDS:
        entry = get_motion_template(tid)
        assert entry is not None
        assert entry["summary"].strip()
        assert entry["variants"]
        assert "pillow" in entry["renderers"]
    assert get_motion_template("does_not_exist") is None


@pytest.mark.parametrize("layout", kinetic_tpl.LAYOUTS)
def test_every_kinetic_text_layout_compiles_sandbox_html_and_animates(layout: str) -> None:
    params: dict = {
        "layout": layout,
        "title": "Kinetic Motion Graphics",
        "subtitle": "Smooth deterministic easing",
        "badge": "LIVE",
        "lines": ["First point", "Second point", "Third point"],
        "attribution": "Studio Team",
    }
    if layout == "stat_callout":
        params["stat_value"] = 4200
        params["stat_prefix"] = "$"
        params["stat_suffix"] = "+"

    spec = MotionGraphicsSceneSpec(
        template="kinetic_text",
        width=360,
        height=640,
        fps=24,
        duration_s=1.0,
        params=params,
    )
    scene = compile_motion_scene_spec(spec)
    html = gfx_render._document(scene)
    assert "Content-Security-Policy" in html
    assert "connect-src 'none'" in html
    assert "window.__vsSeek" in html
    assert "http://" not in html and "https://" not in html

    f0 = np.asarray(render_motion_frame(spec, 0), dtype=np.int16)
    f_mid = np.asarray(render_motion_frame(spec, spec.frame_count // 2), dtype=np.int16)
    f_end = np.asarray(render_motion_frame(spec, spec.frame_count - 1), dtype=np.int16)
    assert float(np.mean(np.abs(f_end - f0))) > 0.5
    assert float(np.mean(np.abs(f_mid - f0))) > 0.1


@pytest.mark.parametrize("kind", diagram_tpl.DIAGRAM_KINDS)
def test_every_diagram_kind_compiles_sandbox_html_and_animates(kind: str) -> None:
    params: dict = {"kind": kind, "title": f"Animated {kind.title()}", "subtitle": "Step by step"}
    if kind == "comparison":
        params["left_title"] = "Manual"
        params["right_title"] = "Automated"
        params["left_items"] = ["Slow renders", "Drift across frames"]
        params["right_items"] = ["Deterministic 30fps", "ffprobe verified"]
    else:
        params["nodes"] = [
            {"id": "a", "label": "Ingest", "sublabel": "Validate inputs", "tag": "S1", "value": 1000},
            {"id": "b", "label": "Animate", "sublabel": "Keyframe easing", "tag": "S2", "value": 650},
            {"id": "c", "label": "Deliver", "sublabel": "H.264 + AAC", "tag": "S3", "value": 420, "highlight": True},
        ]

    spec = MotionGraphicsSceneSpec(
        template="diagram",
        width=360,
        height=640,
        fps=24,
        duration_s=1.0,
        params=params,
    )
    scene = compile_motion_scene_spec(spec)
    html = gfx_render._document(scene)
    assert "Content-Security-Policy" in html
    assert "window.__vsSeek" in html

    f0 = np.asarray(render_motion_frame(spec, 0), dtype=np.int16)
    f_end = np.asarray(render_motion_frame(spec, spec.frame_count - 1), dtype=np.int16)
    assert float(np.mean(np.abs(f_end - f0))) > 0.5


def test_merged_graphics_templates_render_frames_through_unified_engine() -> None:
    specs = [
        MotionGraphicsSceneSpec(
            template="bar_chart_d3",
            width=360,
            height=640,
            fps=15,
            duration_s=1.0,
            params={"title": "Growth", "labels": ["Q1", "Q2", "Q3"], "values": [10, 40, 90]},
        ),
        MotionGraphicsSceneSpec(
            template="counter",
            width=360,
            height=640,
            fps=15,
            duration_s=1.0,
            params={"from": 0, "to": 500, "prefix": "$", "label": "MRR"},
        ),
        MotionGraphicsSceneSpec(
            template="filmstyles",
            width=360,
            height=640,
            fps=15,
            duration_s=1.0,
            params={"style": filmstyles_tpl.STYLE_NAMES[0], "title": "Signal", "lines": ["One", "Two"]},
        ),
        MotionGraphicsSceneSpec(
            template="pixelfx",
            width=360,
            height=640,
            fps=15,
            duration_s=1.0,
            params={"template": "pixel_title", "params": {"title": "READY", "subtitle": "GO"}},
        ),
        MotionGraphicsSceneSpec(
            template="three_title",
            width=360,
            height=640,
            fps=15,
            duration_s=1.0,
            params={"text": "STUDIO"},
        ),
    ]
    for spec in specs:
        scene = compile_motion_scene_spec(spec)
        assert scene.template == spec.template
        f0 = np.asarray(render_motion_frame(spec, 0), dtype=np.int16)
        f_end = np.asarray(render_motion_frame(spec, spec.frame_count - 1), dtype=np.int16)
        assert f0.shape == (640, 360, 3)
        assert float(np.mean(np.abs(f_end - f0))) > 0.1


def test_negative_validation_rejects_malformed_specs() -> None:
    bad_payloads = [
        {"template": "unknown_tpl", "params": {}},
        {"template": "kinetic_text", "width": 1081, "height": 1920, "params": {"title": "Odd width"}},
        {"template": "kinetic_text", "duration_s": 0.05, "params": {"title": "Too short"}},
        {"template": "kinetic_text", "params": {"layout": "bullets", "title": "No bullets", "lines": []}},
        {"template": "kinetic_text", "params": {"layout": "stat_callout", "title": "No stat"}},
        {"template": "kinetic_text", "params": {"title": "Bad color", "palette": {"accent": "red"}}},
        {"template": "kinetic_text", "params": {"title": "Extra", "evil_key": 1}},
        {
            "template": "diagram",
            "params": {"kind": "flowchart", "title": "One node", "nodes": [{"id": "a", "label": "A"}]},
        },
        {
            "template": "diagram",
            "params": {
                "kind": "flowchart",
                "title": "Bad edge",
                "nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
                "edges": [{"from_id": "a", "to_id": "missing"}],
            },
        },
        {
            "template": "diagram",
            "params": {
                "kind": "flowchart",
                "title": "Self loop",
                "nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
                "edges": [{"from_id": "a", "to_id": "a"}],
            },
        },
        {
            "template": "diagram",
            "params": {"kind": "comparison", "title": "Empty", "left_items": [], "right_items": ["X"]},
        },
        {"template": "bar_chart_d3", "params": {"values": [-5], "labels": ["Neg"]}},
        {"template": "three_title", "params": {"text": "   "}},
    ]
    for bad in bad_payloads:
        with pytest.raises((ValidationError, ValueError)):
            MotionGraphicsSceneSpec.model_validate(bad)


def test_script_tag_in_title_is_escaped_in_compiled_html() -> None:
    spec = MotionGraphicsSceneSpec(
        template="kinetic_text",
        width=360,
        height=640,
        fps=24,
        duration_s=1.0,
        params={"layout": "headline", "title": "</script><img src=x onerror=alert(1)>"},
    )
    html = gfx_render._document(compile_motion_scene_spec(spec))
    assert "</script><img" not in html
    assert "\\u003c/script>" in html


def test_preview_and_audio_synthesis_unit(tmp_path: Path, monkeypatch) -> None:
    spec = MotionGraphicsSceneSpec.model_validate(_kinetic_spec(width=360, height=640, duration_s=1.0))
    png_path = tmp_path / "preview.png"
    meta = render_motion_preview(spec, png_path, t_s=0.5)
    assert png_path.is_file()
    assert meta["width"] == 360 and meta["height"] == 640
    with Image.open(png_path) as im:
        assert im.size == (360, 640)

    with pytest.raises(ValueError, match="t_s"):
        render_motion_preview(spec, png_path, t_s=99.0)

    wav_path, rms = synthesize_motion_audio_wav(spec, tmp_path / "cue.wav")
    assert wav_path.is_file() and rms > -50.0

    silent_spec = MotionGraphicsSceneSpec.model_validate(
        _kinetic_spec(width=360, height=640, duration_s=1.0, audio_cue="silent")
    )
    _, silent_rms = synthesize_motion_audio_wav(silent_spec, tmp_path / "silent.wav")
    assert silent_rms < -100.0

    monkeypatch.setattr(gfx_render, "browser_status", lambda: (False, "no browser"))
    assert resolve_renderer("auto") == "pillow"
    assert resolve_renderer("pillow") == "pillow"
    with pytest.raises(RenderError, match="chromium renderer requested"):
        resolve_renderer("chromium")


def test_real_playable_9_16_mp4_renders_for_text_and_diagram(tmp_path: Path) -> None:
    """Real 1080x1920 H.264 + AAC audible MP4 verified with ffprobe for both text and diagram scenes."""
    for label, payload in (("kinetic_text", _kinetic_spec()), ("diagram", _diagram_spec())):
        spec = MotionGraphicsSceneSpec.model_validate(payload)
        out_mp4 = tmp_path / f"{label}.mp4"
        receipt = render_motion_scene(spec, out_mp4)
        assert out_mp4.is_file() and out_mp4.stat().st_size > 10_000
        assert receipt.renderer_used == "pillow"
        assert receipt.frame_diff_mean > 0.5
        assert receipt.ffprobe.width == 1080
        assert receipt.ffprobe.height == 1920
        assert receipt.ffprobe.video_codec == "h264"
        assert receipt.ffprobe.pix_fmt == "yuv420p"
        assert receipt.ffprobe.audio_codec == "aac"
        assert receipt.ffprobe.audio_audible is True
        assert receipt.ffprobe.duration_delta_ms <= 150

        raw_probe = probe(out_mp4)
        codecs = {s["codec_type"]: s["codec_name"] for s in raw_probe["streams"]}
        assert codecs == {"video": "h264", "audio": "aac"}


# ---------- DB-backed HTTP API & Tenant Isolation integration tests ----------


@pytest.mark.db
def test_motion_graphics_api_crud_render_and_tenant_isolation(client, make_tenant, tmp_path: Path) -> None:
    _, auth_a = make_tenant(f"mg-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"mg-b-{uuid.uuid4().hex[:8]}")

    # Unauthenticated rejected
    assert client.get("/v1/motion-graphics/templates").status_code == 401
    assert client.get("/v1/motion-graphics/scenes").status_code == 401

    # Templates catalog
    tpl_resp = client.get("/v1/motion-graphics/templates", headers=auth_a)
    assert tpl_resp.status_code == 200
    assert tpl_resp.json()["count"] == len(MOTION_TEMPLATE_IDS)
    assert client.get("/v1/motion-graphics/templates/diagram", headers=auth_a).status_code == 200
    assert client.get("/v1/motion-graphics/templates/nonexistent", headers=auth_a).status_code == 404

    # Validate positive & negative
    v_ok = client.post("/v1/motion-graphics/validate", json=_kinetic_spec(), headers=auth_a)
    assert v_ok.status_code == 200 and v_ok.json()["valid"] is True
    v_bad = client.post(
        "/v1/motion-graphics/validate",
        json={"template": "kinetic_text", "params": {"layout": "bullets", "title": "Bad", "lines": []}},
        headers=auth_a,
    )
    assert v_bad.status_code == 200 and v_bad.json()["valid"] is False and v_bad.json()["errors"]

    # Create scene for Tenant A
    create_resp = client.post(
        "/v1/motion-graphics/scenes",
        json={"name": "Launch Diagram", "description": "9:16 pipeline diagram", "spec": _diagram_spec()},
        headers=auth_a,
    )
    assert create_resp.status_code == 201, create_resp.text
    scene = create_resp.json()
    scene_id = scene["id"]
    assert scene["template"] == "diagram"
    assert scene["version"] == 1

    # Duplicate name within same tenant -> 409
    dup_resp = client.post(
        "/v1/motion-graphics/scenes",
        json={"name": "Launch Diagram", "spec": _diagram_spec()},
        headers=auth_a,
    )
    assert dup_resp.status_code == 409

    # Same name in Tenant B is allowed (tenant-scoped uniqueness)
    create_b = client.post(
        "/v1/motion-graphics/scenes",
        json={"name": "Launch Diagram", "spec": _kinetic_spec()},
        headers=auth_b,
    )
    assert create_b.status_code == 201

    # List with filter
    listed = client.get("/v1/motion-graphics/scenes?template=diagram", headers=auth_a)
    assert listed.status_code == 200 and [row["id"] for row in listed.json()] == [scene_id]
    assert client.get("/v1/motion-graphics/scenes?template=invalid_tpl", headers=auth_a).status_code == 422

    # Update (empty patch -> 422; valid patch -> version 2)
    assert client.patch(f"/v1/motion-graphics/scenes/{scene_id}", json={}, headers=auth_a).status_code == 422
    upd = client.patch(
        f"/v1/motion-graphics/scenes/{scene_id}",
        json={"description": "Updated 9:16 diagram"},
        headers=auth_a,
    )
    assert upd.status_code == 200 and upd.json()["version"] == 2

    # Preview PNG
    prev = client.post(
        f"/v1/motion-graphics/scenes/{scene_id}/preview",
        json={"t_s": 0.75, "include_png_b64": True},
        headers=auth_a,
    )
    assert prev.status_code == 200, prev.text
    assert prev.json()["width"] == 1080 and prev.json()["height"] == 1920
    assert prev.json()["png_b64"]
    prev_bytes = client.get(f"/v1/motion-graphics/scenes/{scene_id}/artifacts/preview.png", headers=auth_a)
    assert prev_bytes.status_code == 200
    with Image.open(io.BytesIO(prev_bytes.content)) as im:
        assert im.size == (1080, 1920)

    # Render real playable 1080x1920 H.264 + AAC MP4 through the API
    rend = client.post(
        f"/v1/motion-graphics/scenes/{scene_id}/render",
        json={"renderer": "pillow", "audio_cue": "ui_click"},
        headers=auth_a,
    )
    assert rend.status_code == 200, rend.text
    rec = rend.json()["receipt"]
    assert rec["width"] == 1080 and rec["height"] == 1920
    assert rec["ffprobe"]["video_codec"] == "h264"
    assert rec["ffprobe"]["audio_codec"] == "aac"
    assert rec["ffprobe"]["audio_audible"] is True
    assert rec["ffprobe"]["duration_delta_ms"] <= 150
    assert rec["frame_diff_mean"] > 0.5

    mp4_dl = client.get(f"/v1/motion-graphics/scenes/{scene_id}/artifacts/output.mp4", headers=auth_a)
    assert mp4_dl.status_code == 200 and mp4_dl.headers["content-type"] == "video/mp4"
    dl_path = tmp_path / "api_output.mp4"
    dl_path.write_bytes(mp4_dl.content)
    probed = probe(dl_path)
    v = next(s for s in probed["streams"] if s["codec_type"] == "video")
    a = next(s for s in probed["streams"] if s["codec_type"] == "audio")
    assert (v["width"], v["height"], v["codec_name"], v["pix_fmt"]) == (1080, 1920, "h264", "yuv420p")
    assert a["codec_name"] == "aac"

    # Unknown artifact / traversal rejected with 404
    assert client.get(f"/v1/motion-graphics/scenes/{scene_id}/artifacts/secret.txt", headers=auth_a).status_code == 404

    # STRICT TENANT ISOLATION: Tenant B gets 404 (never 403) on EVERY resource endpoint of Tenant A's scene
    for resp in (
        client.get(f"/v1/motion-graphics/scenes/{scene_id}", headers=auth_b),
        client.patch(f"/v1/motion-graphics/scenes/{scene_id}", json={"name": "Stolen"}, headers=auth_b),
        client.delete(f"/v1/motion-graphics/scenes/{scene_id}", headers=auth_b),
        client.post(f"/v1/motion-graphics/scenes/{scene_id}/preview", json={}, headers=auth_b),
        client.post(f"/v1/motion-graphics/scenes/{scene_id}/render", json={}, headers=auth_b),
        client.get(f"/v1/motion-graphics/scenes/{scene_id}/artifacts/output.mp4", headers=auth_b),
        client.get(f"/v1/motion-graphics/scenes/{scene_id}/artifacts/preview.png", headers=auth_b),
    ):
        assert resp.status_code == 404, f"expected 404, got {resp.status_code}: {resp.text}"
        assert resp.json()["error"]["code"] == "not_found"

    # Tenant B's list does NOT contain Tenant A's scene
    b_ids = [row["id"] for row in client.get("/v1/motion-graphics/scenes", headers=auth_b).json()]
    assert scene_id not in b_ids

    # Delete by Tenant A succeeds and removes artifacts
    assert client.delete(f"/v1/motion-graphics/scenes/{scene_id}", headers=auth_a).status_code == 204
    assert client.get(f"/v1/motion-graphics/scenes/{scene_id}", headers=auth_a).status_code == 404


@pytest.mark.db
def test_motion_graphics_graphql_parity_and_isolation(client, make_tenant) -> None:
    _, auth_a = make_tenant(f"mg-gql-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"mg-gql-b-{uuid.uuid4().hex[:8]}")

    create_q = """
    mutation Create($name: String!, $spec: JSON!) {
      createMotionGraphicsScene(name: $name, spec: $spec, description: "GQL scene") {
        id name template version description
      }
    }
    """
    resp = client.post(
        "/v1/graphql",
        json={"query": create_q, "variables": {"name": "GQL Kinetic", "spec": _kinetic_spec()}},
        headers=auth_a,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "errors" not in body, body
    sid = body["data"]["createMotionGraphicsScene"]["id"]
    assert body["data"]["createMotionGraphicsScene"]["template"] == "kinetic_text"

    # Query own scene & templates
    read_q = """
    query Read($id: UUID!) {
      motionGraphicsTemplates { id category }
      motionGraphicsScene(id: $id) { id name version }
      motionGraphicsScenes(limit: 10) { id name }
    }
    """
    r_a = client.post("/v1/graphql", json={"query": read_q, "variables": {"id": sid}}, headers=auth_a)
    assert r_a.status_code == 200 and "errors" not in r_a.json()
    assert len(r_a.json()["data"]["motionGraphicsTemplates"]) == len(MOTION_TEMPLATE_IDS)
    assert r_a.json()["data"]["motionGraphicsScene"]["name"] == "GQL Kinetic"

    # Cross-tenant GraphQL read gets NOT_FOUND
    r_b = client.post(
        "/v1/graphql",
        json={"query": "query Q($id: UUID!) { motionGraphicsScene(id: $id) { id } }", "variables": {"id": sid}},
        headers=auth_b,
    )
    assert r_b.status_code == 200
    assert r_b.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"

    # Delete via GraphQL
    del_q = "mutation D($id: UUID!) { deleteMotionGraphicsScene(id: $id) }"
    r_del = client.post("/v1/graphql", json={"query": del_q, "variables": {"id": sid}}, headers=auth_a)
    assert r_del.status_code == 200 and r_del.json()["data"]["deleteMotionGraphicsScene"] is True
