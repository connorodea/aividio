"""Integration tests for VS-08-008: custom templates with preview frames, save preset from job,
preset/custom-template reuse in jobs & batches, strict 404 tenant isolation, MCP tools, and real API render.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import uuid
from pathlib import Path

import anyio
import pytest
from PIL import Image, ImageStat

import video_studio.api  # noqa: F401
from video_studio.config import get_settings
from video_studio.storage import job_dir
from video_studio.templates import TEMPLATES

pytestmark = pytest.mark.db


@pytest.fixture
def no_enqueue(monkeypatch):
    calls: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)
    return calls


def _custom_template_payload(template_id: str = "solaris-editorial", **overrides) -> dict:
    base = {
        "id": template_id,
        "name": "Solaris Editorial",
        "description": "Gold captions on deep indigo box with wipeleft cuts.",
        "caption_style": {
            "font_size": 76,
            "text_color": "#FFD166",
            "stroke_color": "#0B0C1E",
            "stroke_width": 5,
            "box_color": "#1D1E4EE0",
            "y_ratio": 0.72,
        },
        "motion_pattern": ["zoom_in", "zoom_out"],
        "words_per_caption": 4,
        "tts_words_per_minute": 165,
        "tail_ms": 500,
        "transition": "wipeleft",
        "voice": "af_heart",
    }
    base.update(overrides)
    return base


def test_template_catalog_lists_builtins_and_tenant_templates_with_previews(client, make_tenant, data_dir):
    _, ha = make_tenant("tpl-cat-a")
    _, hb = make_tenant("tpl-cat-b")

    # Tenant A creates a custom template; Tenant B creates a different one.
    ra = client.post("/v1/templates", json=_custom_template_payload("solaris-editorial"), headers=ha)
    assert ra.status_code == 201, ra.text
    ta = ra.json()
    assert ta["id"] == "solaris-editorial"
    assert ta["origin"] == "tenant"
    assert ta["preview_url"] == "/v1/templates/solaris-editorial/preview.png"
    assert ta["preview_dimensions"] == [540, 960]
    assert len(ta["preview_sha256"]) == 64

    rb = client.post(
        "/v1/templates",
        json=_custom_template_payload("emerald-brief", name="Emerald Brief", transition="slideup"),
        headers=hb,
    )
    assert rb.status_code == 201, rb.text

    # Catalog for A shows all built-ins + solaris-editorial, never emerald-brief.
    cat_a = client.get("/v1/templates", headers=ha)
    assert cat_a.status_code == 200
    rows_a = cat_a.json()
    ids_a = {r["id"] for r in rows_a}
    assert set(TEMPLATES).issubset(ids_a)
    assert "solaris-editorial" in ids_a
    assert "emerald-brief" not in ids_a

    # Catalog for B shows all built-ins + emerald-brief, never solaris-editorial.
    rows_b = client.get("/v1/templates", headers=hb).json()
    ids_b = {r["id"] for r in rows_b}
    assert set(TEMPLATES).issubset(ids_b)
    assert "emerald-brief" in ids_b
    assert "solaris-editorial" not in ids_b

    # Preview frame PNGs for built-in and custom templates decode cleanly and match preview_sha256.
    for row in rows_a:
        if row["id"] not in ("bold", "solaris-editorial"):
            continue
        pr = client.get(row["preview_url"], headers=ha)
        assert pr.status_code == 200
        assert pr.headers["content-type"] == "image/png"
        assert hashlib.sha256(pr.content).hexdigest() == row["preview_sha256"]
        im = Image.open(io.BytesIO(pr.content))
        assert im.format == "PNG"
        assert im.size == (540, 960)
        assert max(ImageStat.Stat(im.convert("RGB")).stddev) > 18.0


def test_custom_template_crud_and_negative_validation(client, make_tenant, data_dir):
    _, h = make_tenant("tpl-crud")

    # Built-in id collision -> 422
    r_col = client.post("/v1/templates", json=_custom_template_payload("bold"), headers=h)
    assert r_col.status_code == 422

    # Create custom template -> 201; duplicate for same tenant -> 409
    r1 = client.post("/v1/templates", json=_custom_template_payload("nova-grid"), headers=h)
    assert r1.status_code == 201, r1.text
    sha_before = r1.json()["preview_sha256"]

    r_dup = client.post("/v1/templates", json=_custom_template_payload("nova-grid"), headers=h)
    assert r_dup.status_code == 409

    # Show built-in and custom template
    assert client.get("/v1/templates/bold", headers=h).json()["origin"] == "builtin"
    detail = client.get("/v1/templates/nova-grid", headers=h)
    assert detail.status_code == 200 and detail.json()["origin"] == "tenant"

    # Empty patch -> 422; patching built-in -> 422
    assert client.patch("/v1/templates/nova-grid", json={}, headers=h).status_code == 422
    assert client.patch("/v1/templates/bold", json={"name": "Hacked"}, headers=h).status_code == 422

    # Valid update regenerates preview PNG with a different sha256
    upd = client.patch(
        "/v1/templates/nova-grid",
        json={"name": "Nova Grid Pro", "caption_style": {"text_color": "#00F5D4"}},
        headers=h,
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["name"] == "Nova Grid Pro"
    assert upd.json()["caption_style"]["text_color"] == "#00F5D4"
    assert upd.json()["preview_sha256"] != sha_before

    # Deleting a built-in template -> 404
    assert client.delete("/v1/templates/bold", headers=h).status_code == 404

    # Deleting custom template removes it from catalog and preview returns 404
    d = client.delete("/v1/templates/nova-grid", headers=h)
    assert d.status_code == 200 and d.json()["id"] == "nova-grid"
    assert client.get("/v1/templates/nova-grid", headers=h).status_code == 404
    assert client.get("/v1/templates/nova-grid/preview.png", headers=h).status_code == 404


def test_strict_404_tenant_isolation_across_templates_presets_jobs_and_batches(
    client, make_tenant, no_enqueue, data_dir
):
    _, ha = make_tenant("iso-tpl-a")
    _, hb = make_tenant("iso-tpl-b")

    # Tenant A creates custom template, job, and preset referencing both.
    r_tpl = client.post("/v1/templates", json=_custom_template_payload("secret-look"), headers=ha)
    assert r_tpl.status_code == 201

    r_preset = client.post(
        "/v1/presets",
        json={
            "kind": "preset",
            "name": "A Flagship",
            "config": {
                "template": "secret-look",
                "voice": "af_heart",
                "speed": 1.05,
                "music": "music-dark-meditations",
                "effects": True,
                "transition": "wipeleft",
                "caption_style": "pop",
            },
        },
        headers=ha,
    )
    assert r_preset.status_code == 201, r_preset.text
    preset_id = r_preset.json()["id"]

    r_job = client.post(
        "/v1/jobs",
        json={"topic": "Tenant A confidential video", "preset_id": preset_id},
        headers=ha,
    )
    assert r_job.status_code == 202, r_job.text
    job_id = r_job.json()["id"]

    # Every single cross-tenant read/write/reuse probe by Tenant B MUST return 404 (never 403/422).
    probes = [
        client.get("/v1/templates/secret-look", headers=hb),
        client.get("/v1/templates/secret-look/preview.png", headers=hb),
        client.patch("/v1/templates/secret-look", json={"name": "Hijack"}, headers=hb),
        client.delete("/v1/templates/secret-look", headers=hb),
        client.post(f"/v1/jobs/{job_id}/preset", json={"name": "Stolen"}, headers=hb),
        client.post(
            "/v1/presets",
            json={"kind": "preset", "name": "Probe Tpl", "config": {"template": "secret-look"}},
            headers=hb,
        ),
        client.post("/v1/jobs", json={"topic": "Probe custom tpl", "template": "secret-look"}, headers=hb),
        client.post("/v1/jobs/estimate", json={"topic": "Probe est tpl", "template": "secret-look"}, headers=hb),
        client.post(
            "/v1/batches",
            json={"name": "Probe batch tpl", "topics": ["One topic"], "template": "secret-look"},
            headers=hb,
        ),
        client.post(
            "/v1/batches",
            json={"name": "Probe batch preset", "topics": ["One topic"], "preset_id": preset_id},
            headers=hb,
        ),
    ]
    for resp in probes:
        assert resp.status_code == 404, f"expected 404, got {resp.status_code}: {resp.text}"
        assert resp.json()["error"]["code"] == "not_found"


def test_save_preset_from_job_and_reuse_in_jobs_and_batches(client, make_tenant, no_enqueue, data_dir):
    tenant_id, h = make_tenant("save-reuse")

    # Create a custom template and a job with full creative settings (including music + effects + caption_style).
    assert client.post("/v1/templates", json=_custom_template_payload("editorial-gold"), headers=h).status_code == 201
    r_job = client.post(
        "/v1/jobs",
        json={
            "topic": "How lithium batteries store charge",
            "template": "editorial-gold",
            "voice": "af_bella",
            "speed": 1.1,
            "visuals": "stock",
            "transition": "wipeleft",
            "effects": True,
            "music": "music-dark-meditations",
            "caption_style": "pop",
            "caption_emoji": True,
        },
        headers=h,
    )
    assert r_job.status_code == 202, r_job.text
    job = r_job.json()
    assert job["template"] == "editorial-gold"
    assert job["options"]["music"] == "music-dark-meditations"
    assert "_custom_template" not in (job["options"] or {})

    # Save the job's settings as a named preset.
    r_saved = client.post(
        f"/v1/jobs/{job['id']}/preset",
        json={"name": "Editorial Gold Standard"},
        headers=h,
    )
    assert r_saved.status_code == 201, r_saved.text
    saved = r_saved.json()
    assert saved["kind"] == "preset"
    assert saved["name"] == "Editorial Gold Standard"
    assert saved["config"]["template"] == "editorial-gold"
    assert saved["config"]["voice"] == "af_bella"
    assert saved["config"]["speed"] == pytest.approx(1.1)
    assert saved["config"]["music"] == "music-dark-meditations"
    assert saved["config"]["transition"] == "wipeleft"
    assert saved["config"]["caption_style"] == "pop"
    assert saved["config"]["caption_emoji"] is True

    # Duplicate preset name -> 409
    r_dup = client.post(
        f"/v1/jobs/{job['id']}/preset",
        json={"name": "Editorial Gold Standard"},
        headers=h,
    )
    assert r_dup.status_code == 409

    # Save with explicit overrides works too.
    r_ovr = client.post(
        f"/v1/jobs/{job['id']}/preset",
        json={"name": "Editorial Quiet", "overrides": {"music": "none", "speed": 0.95}},
        headers=h,
    )
    assert r_ovr.status_code == 201, r_ovr.text
    assert r_ovr.json()["config"]["music"] == "none"
    assert r_ovr.json()["config"]["speed"] == pytest.approx(0.95)
    assert r_ovr.json()["config"]["template"] == "editorial-gold"

    # Reuse the saved preset in a single job with a request override (voice overrides preset).
    r_single = client.post(
        "/v1/jobs",
        json={"topic": "Solid state electrolytes", "preset_id": saved["id"], "voice": "bm_george"},
        headers=h,
    )
    assert r_single.status_code == 202, r_single.text
    j_single = r_single.json()
    assert j_single["template"] == "editorial-gold"
    assert j_single["options"]["voice"] == "bm_george"
    assert j_single["options"]["music"] == "music-dark-meditations"
    assert j_single["options"]["caption_style"] == "pop"
    assert j_single["options"]["preset"] == {"id": saved["id"], "name": "Editorial Gold Standard", "kind": "preset"}

    # Estimate with the preset & custom template succeeds without queuing a job.
    r_est = client.post(
        "/v1/jobs/estimate",
        json={"topic": "Grid storage inverters", "preset_id": saved["id"]},
        headers=h,
    )
    assert r_est.status_code == 200, r_est.text
    assert r_est.json()["resolved"]["template"] == "editorial-gold"

    # Reuse the saved preset in a multi-topic batch with an override on speed.
    r_batch = client.post(
        "/v1/batches",
        json={
            "name": "Battery Series",
            "topics": ["Episode 1: Cathodes", "Episode 2: Anodes", "Episode 3: Recycling"],
            "preset_id": saved["id"],
            "speed": 0.92,
        },
        headers=h,
    )
    assert r_batch.status_code == 202, r_batch.text
    batch = r_batch.json()
    assert batch["template"] == "editorial-gold"
    assert len(batch["jobs"]) == 3
    for bj in batch["jobs"]:
        assert bj["template"] == "editorial-gold"
        assert bj["options"]["voice"] == "af_bella"
        assert bj["options"]["speed"] == pytest.approx(0.92)
        assert bj["options"]["music"] == "music-dark-meditations"
        assert bj["options"]["caption_style"] == "pop"
        assert bj["options"]["preset"]["id"] == saved["id"]

    # Deleting the preset and custom template leaves already-created batch jobs intact.
    assert client.delete(f"/v1/presets/{saved['id']}", headers=h).status_code == 200
    assert client.delete("/v1/templates/editorial-gold", headers=h).status_code == 200
    batch_after = client.get(f"/v1/batches/{batch['id']}", headers=h).json()
    assert batch_after["jobs"][0]["options"]["music"] == "music-dark-meditations"

    # Extract also reads on-disk timeline.json when job options were minimal.
    r_plain = client.post("/v1/jobs", json={"topic": "Timeline artifact extraction"}, headers=h)
    assert r_plain.status_code == 202
    plain_id = r_plain.json()["id"]
    jdir = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), uuid.UUID(plain_id))
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "timeline.json").write_text(
        json.dumps(
            {
                "caption_preset": {"style": "hormozi", "emoji": False},
                "cuts": [{"at_ms": 1500, "name": "dissolve", "duration_ms": 300}],
                "effects": {
                    "music": {"asset_id": "music-dark-meditations", "offset_ms": 0, "gain_db": -18.0, "duck": True}
                },
                "assets": [
                    {
                        "id": "a1",
                        "kind": "audio",
                        "path": "audio/a1.wav",
                        "provenance": {"voice": "af_sky", "speed": 1.15},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    r_from_disk = client.post(
        f"/v1/jobs/{plain_id}/preset",
        json={"name": "Extracted From Disk"},
        headers=h,
    )
    assert r_from_disk.status_code == 201, r_from_disk.text
    cfg = r_from_disk.json()["config"]
    assert cfg["caption_style"] == "hormozi"
    assert cfg["caption_emoji"] is False
    assert cfg["music"] == "music-dark-meditations"
    assert cfg["transition"] == "dissolve"
    assert cfg["voice"] == "af_sky"
    assert cfg["speed"] == pytest.approx(1.15)


def test_real_api_job_render_with_custom_template_and_saved_preset(
    client, make_tenant, no_enqueue, data_dir, tmp_path, monkeypatch
):
    """End-to-end API -> worker -> FFmpeg render using a custom tenant template + saved preset, ffprobe-verified."""
    from video_studio.jobs import execute
    from video_studio.render import verify_output
    from video_studio.timeline import Timeline

    tenant_id, h = make_tenant("e2e-custom-tpl")

    # 1. Create a distinctive custom template (gold captions on dark indigo pill, wipeleft cut).
    tpl_payload = _custom_template_payload(
        "solaris-live",
        name="Solaris Live",
        voice=None,
        caption_style={
            "font_size": 78,
            "text_color": "#FFD166",
            "stroke_color": "#000000",
            "stroke_width": 4,
            "box_color": "#1D1E4EE0",
            "y_ratio": 0.72,
        },
        transition="wipeleft",
    )
    assert client.post("/v1/templates", json=tpl_payload, headers=h).status_code == 201

    # 2. Save a preset using that custom template.
    r_p = client.post(
        "/v1/presets",
        json={
            "kind": "preset",
            "name": "Solaris Live Preset",
            "config": {
                "template": "solaris-live",
                "visuals": "stock",
                "transition": "wipeleft",
                "effects": False,
                "music": "none",
            },
        },
        headers=h,
    )
    assert r_p.status_code == 201, r_p.text
    preset_id = r_p.json()["id"]

    # 3. Queue a job via POST /v1/jobs referencing the preset (with a deterministic 2-sentence script).
    r_job = client.post(
        "/v1/jobs",
        json={
            "topic": "Solaris custom template proof",
            "script": "Solaris editorial captions shine brightly. Custom presets reuse cleanly across jobs.",
            "preset_id": preset_id,
        },
        headers=h,
    )
    assert r_job.status_code == 202, r_job.text
    job_id = uuid.UUID(r_job.json()["id"])

    # 4. Run the real worker pipeline offline (procedural visuals + espeak TTS + FFmpeg H.264/AAC).
    offline_settings = get_settings().model_copy(
        update={
            "media_provider": "procedural",
            "tts_provider": "espeak",
            "script_provider": "deterministic",
            "pipeline": "legacy",
            "research": "off",
        }
    )
    status = execute(job_id, offline_settings, None, True)
    assert status.value == "succeeded"

    j_done = client.get(f"/v1/jobs/{job_id}", headers=h).json()
    assert j_done["status"] == "succeeded"
    assert j_done["template"] == "solaris-live"

    jdir = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), job_id)
    out_mp4 = jdir / "output.mp4"
    tl = Timeline.model_validate_json((jdir / "timeline.json").read_text(encoding="utf-8"))
    assert out_mp4.is_file()
    assert tl.caption_style.text_color == "#FFD166"
    assert tl.caption_style.box_color == "#1D1E4EE0"
    assert tl.cuts and tl.cuts[0].name == "wipeleft"

    # 5. Verify playable MP4 via ffprobe (1080x1920, H.264 + AAC, audible audio, duration within 150 ms).
    verified = verify_output(out_mp4, tl, tolerance_ms=150)
    assert verified["width"] == 1080
    assert verified["height"] == 1920
    assert verified["video_codec"] == "h264"
    assert verified["audio_codec"] == "aac"
    assert abs(verified["duration_ms"] - tl.duration_ms) <= 150

    # Sample a frame where captions appear and assert gold caption pixels are rendered.
    frame_png = tmp_path / "sample_frame.png"
    sample_t = max(0.4, (tl.captions()[0].start_ms + tl.captions()[0].duration_ms / 2) / 1000.0)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-ss",
            f"{sample_t:.3f}",
            "-i",
            str(out_mp4),
            "-frames:v",
            "1",
            str(frame_png),
        ],
        check=True,
        capture_output=True,
    )
    img = Image.open(frame_png).convert("RGB")
    gold_hits = 0
    for y in range(1220, 1520, 3):
        for x in range(120, 960, 3):
            rp, gp, bp = img.getpixel((x, y))
            if rp > 200 and gp > 165 and bp < 135:
                gold_hits += 1
    assert gold_hits >= 25, f"expected gold custom-template captions in frame, found {gold_hits} hits"


def test_mcp_custom_templates_and_save_preset_from_job(client, make_tenant, no_enqueue, data_dir, tmp_path):
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.client import Client, ClientConfig
    from video_studio.mcp_server import build_server

    _, ha = make_tenant("mcp-tpl-a")
    _, hb = make_tenant("mcp-tpl-b")

    def _client_for(headers):
        key = headers["Authorization"].removeprefix("Bearer ")
        client.headers.update(headers)
        return Client(ClientConfig(url="http://testserver", api_key=key), http=client)

    async def _run():
        server_a = build_server(lambda: _client_for(ha))
        server_b = build_server(lambda: _client_for(hb))
        async with (
            create_connected_server_and_client_session(server_a._mcp_server) as sa,
            create_connected_server_and_client_session(server_b._mcp_server) as sb,
        ):
            r_create = await sa.call_tool(
                "create_custom_template",
                {
                    "template_id": "mcp-solaris",
                    "name": "MCP Solaris",
                    "description": "Created via MCP tool",
                    "transition": "wipeleft",
                },
            )
            assert not r_create.isError
            created = json.loads(r_create.content[0].text)
            assert created["id"] == "mcp-solaris" and created["origin"] == "tenant"

            r_get = await sa.call_tool("get_template", {"template_id": "mcp-solaris"})
            assert not r_get.isError
            assert json.loads(r_get.content[0].text)["name"] == "MCP Solaris"

            r_prev = await sa.call_tool(
                "download_template_preview",
                {"template_id": "mcp-solaris", "dest_dir": str(tmp_path)},
            )
            assert not r_prev.isError
            prev_info = json.loads(r_prev.content[0].text)
            assert Path(prev_info["path"]).is_file() and prev_info["size_bytes"] > 1000

            # Tenant B cannot read Tenant A's custom template via MCP (404).
            r_cross = await sb.call_tool("get_template", {"template_id": "mcp-solaris"})
            assert r_cross.isError
            assert json.loads(r_cross.content[0].text)["error"]["code"] == "not_found"

            # Create job, save preset from job, reuse in batch via MCP.
            r_job = await sa.call_tool(
                "create_job",
                {"topic": "MCP preset source video", "template": "mcp-solaris", "music": "music-dark-meditations"},
            )
            assert not r_job.isError
            job_id = json.loads(r_job.content[0].text)["id"]

            r_save = await sa.call_tool("save_preset_from_job", {"job_id": job_id, "name": "MCP Saved Preset"})
            assert not r_save.isError
            preset_id = json.loads(r_save.content[0].text)["id"]

            r_batch = await sa.call_tool(
                "create_batch",
                {"name": "MCP Preset Batch", "topics": ["Topic alpha", "Topic beta"], "preset_id": preset_id},
            )
            assert not r_batch.isError
            batch = json.loads(r_batch.content[0].text)
            assert batch["template"] == "mcp-solaris"
            assert len(batch["jobs"]) == 2
            assert batch["jobs"][0]["options"]["music"] == "music-dark-meditations"

            r_upd = await sa.call_tool(
                "update_custom_template",
                {"template_id": "mcp-solaris", "updates": {"name": "MCP Solaris V2"}},
            )
            assert not r_upd.isError
            assert json.loads(r_upd.content[0].text)["name"] == "MCP Solaris V2"

            r_del = await sa.call_tool("delete_custom_template", {"template_id": "mcp-solaris"})
            assert not r_del.isError

    anyio.run(_run)
