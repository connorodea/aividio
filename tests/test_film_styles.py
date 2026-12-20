"""Tests for the 23 built-in animation styles (graphics.render backed) and style-test endpoint."""

import json
import subprocess

import pytest

import video_studio.api  # noqa: F401
from tests._film_render_stub import make_render_scene_stub
from video_studio import film_scene_spec, film_styles
from video_studio.storage import job_dir

EXPECTED_STYLES = {
    "pixel_art",
    "paper_cutout",
    "ink_wash",
    "rubber_hose_1930s",
    "clay_3d",
    "stained_glass",
    "woodcut",
    "chalkboard",
    "comic_panels",
    "shadow_puppets",
    "blueprint",
    "newspaper_collage",
    "watercolour",
    "retro_anime",
    "neon_line_art",
    "isometric",
    "low_poly",
    "memphis",
    "line_art",
    "flat_design",
    "felt",
    "origami",
    "glassmorphism",
}


def test_catalog_contains_all_23_styles_without_fake_engine_mapping():
    rows = film_styles.list_styles()
    assert len(rows) == 23
    assert {r["id"] for r in rows} == EXPECTED_STYLES
    assert not hasattr(film_styles, "ENGINE_MAPPING_TABLE")
    for row in rows:
        assert row["name"]
        assert len(row["description"]) >= 20
        assert set(row["palette"]) == {"background", "surface", "primary", "accent", "ink"}
        assert isinstance(row["render_hints"], dict) and row["render_hints"]
        assert row["renderer"] == "graphics.render"
        assert "motion_engine" not in row

    assert film_styles.normalize_style_id("pixel") == "pixel_art"
    assert film_styles.normalize_style_id("3d-clay") == "clay_3d"
    assert film_styles.normalize_style_id("watercolor") == "watercolour"
    with pytest.raises(KeyError):
        film_styles.normalize_style_id("no-such-style")


def test_styles_api_and_side_by_side_style_test(client, make_tenant, data_dir, monkeypatch):
    recorded = []
    monkeypatch.setattr(film_scene_spec, "render_scene", make_render_scene_stub(recorded))

    tenant_id, headers = make_tenant("styles-tenant")
    r = client.get("/v1/films/styles", headers=headers)
    assert r.status_code == 200
    assert len(r.json()) == 23

    bad = client.post("/v1/films/style-test", json={"styles": ["unknown_style"]}, headers=headers)
    assert bad.status_code == 422

    # Create a fast small-canvas style bible so side-by-side test renders quickly
    sb = client.post(
        "/v1/style-bibles",
        json={
            "name": "FastTest",
            "activate": True,
            "config": {"width": 640, "height": 360, "fps": 12},
        },
        headers=headers,
    )
    assert sb.status_code == 201

    res = client.post(
        "/v1/films/style-test",
        json={"styles": ["pixel_art", "chalkboard", "blueprint"], "duration_s": 2.0},
        headers=headers,
    )
    assert res.status_code == 202, res.text
    job = res.json()
    assert job["status"] == "succeeded", job
    assert job["result"]["styles"] == ["pixel_art", "chalkboard", "blueprint"]
    assert job["result"]["renderer"] == "graphics.render.render_scene"
    # Every style panel was rendered via graphics.render.render_scene
    assert len(recorded) == 3

    mp4 = job_dir(data_dir, tenant_id, job["id"]) / "output.mp4"
    assert mp4.is_file()
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(mp4)],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(probe.stdout)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert int(video["width"]) > 0 and int(video["height"]) > 0
    assert audio["codec_name"] == "aac"
    assert float(info["format"]["duration"]) >= 1.5
