"""HTTP API & MCP integration tests for first-party example gallery and remixable projects (VS-09-006).

Covers:
- Authentication enforcement (401 without key)
- First-party gallery sample listing, filtering, detail, deterministic 540x960 poster PNG, and sample MP4
- 'Use this' prefill payload (topic, template, voice, script, scenes, mandatory provenance) + negative 404/422
- Tenant-isolated remix CRUD + strict 404 cross-tenant isolation across every remix endpoint
- Real playable 1080x1920@30fps H.264+AAC MP4 rendered end-to-end through the HTTP API and verified with ffprobe
- MCP gallery tools wired over the real HTTP API with cross-tenant 404 enforcement
"""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from pathlib import Path

import anyio
import pytest
from PIL import Image

from video_studio import gallery, render, templates, voices

pytestmark = pytest.mark.db


def _tenant(make_tenant, label: str):
    return make_tenant(f"gal-{label}-{uuid.uuid4().hex[:8]}")


def test_gallery_requires_auth(client):
    sample_id = next(iter(gallery.GALLERY_SAMPLES))
    for method, path in (
        ("GET", "/v1/gallery/samples"),
        ("GET", f"/v1/gallery/samples/{sample_id}"),
        ("GET", f"/v1/gallery/samples/{sample_id}/poster.png"),
        ("GET", f"/v1/gallery/samples/{sample_id}/video"),
        ("POST", f"/v1/gallery/samples/{sample_id}/prefill"),
        ("GET", "/v1/gallery/remixes"),
        ("POST", "/v1/gallery/remixes"),
        ("GET", "/v1/gallery/remixes/rmx_missing"),
        ("PATCH", "/v1/gallery/remixes/rmx_missing"),
        ("DELETE", "/v1/gallery/remixes/rmx_missing"),
        ("POST", "/v1/gallery/remixes/rmx_missing/render"),
        ("GET", "/v1/gallery/remixes/rmx_missing/video"),
        ("GET", "/v1/gallery/remixes/rmx_missing/verify"),
    ):
        resp = client.request(method, path)
        assert resp.status_code == 401, (method, path, resp.status_code)


def test_gallery_samples_catalog_poster_and_prefill(client, make_tenant, data_dir):
    _, auth = _tenant(make_tenant, "catalog")

    resp = client.get("/v1/gallery/samples", headers=auth)
    assert resp.status_code == 200, resp.text
    samples = resp.json()
    assert len(samples) >= 5
    for item in samples:
        assert item["template_id"] in templates.TEMPLATES
        assert voices.parse_voice_id(item["voice_id"]) is not None
        assert item["provenance"]["source"] in gallery.ALLOWED_GALLERY_PROVENANCE_SOURCES
        assert item["provenance"]["license"]
        assert item["provenance"]["author"]
        assert item["poster_url"] == f"/v1/gallery/samples/{item['sample_id']}/poster.png"
        assert item["video_url"] == f"/v1/gallery/samples/{item['sample_id']}/video"
        assert item["prefill_url"] == f"/v1/gallery/samples/{item['sample_id']}/prefill"

    # Category & template filtering
    first = samples[0]
    cat_resp = client.get("/v1/gallery/samples", params={"category": first["category"]}, headers=auth)
    assert cat_resp.status_code == 200
    assert all(s["category"] == first["category"] for s in cat_resp.json())

    tpl_resp = client.get("/v1/gallery/samples", params={"template_id": first["template_id"]}, headers=auth)
    assert tpl_resp.status_code == 200
    assert all(s["template_id"] == first["template_id"] for s in tpl_resp.json())

    # Sample detail + unknown 404
    detail_resp = client.get(f"/v1/gallery/samples/{first['sample_id']}", headers=auth)
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["sample_id"] == first["sample_id"]
    assert len(detail["scenes"]) >= 3
    assert "[visual:" in detail["script"]
    assert detail["provenance"]["source"] == "video-studio-gallery"

    assert client.get("/v1/gallery/samples/does-not-exist", headers=auth).status_code == 404

    # Deterministic 540x960 poster PNG
    p1 = client.get(f"/v1/gallery/samples/{first['sample_id']}/poster.png", headers=auth)
    p2 = client.get(f"/v1/gallery/samples/{first['sample_id']}/poster.png", headers=auth)
    assert p1.status_code == 200 and p1.headers["content-type"] == "image/png"
    assert hashlib.sha256(p1.content).hexdigest() == hashlib.sha256(p2.content).hexdigest()
    with Image.open(io.BytesIO(p1.content)) as im:
        assert im.size == (540, 960)
    assert client.get("/v1/gallery/samples/does-not-exist/poster.png", headers=auth).status_code == 404

    # 'Use this' prefill: default + overrides + negative validation
    pf_default = client.post(f"/v1/gallery/samples/{first['sample_id']}/prefill", json={}, headers=auth)
    assert pf_default.status_code == 200, pf_default.text
    pf = pf_default.json()
    assert pf["source_sample_id"] == first["sample_id"]
    assert pf["topic"] == first["topic"]
    assert pf["template"] == first["template_id"]
    assert pf["voice"] == first["voice_id"]
    assert pf["provenance_summary"]["source"] in gallery.ALLOWED_GALLERY_PROVENANCE_SOURCES

    pf_custom = client.post(
        f"/v1/gallery/samples/{first['sample_id']}/prefill",
        json={
            "topic": "How tidal turbines convert lunar pull into grid power",
            "template": "minimal",
            "voice": "af_sky",
        },
        headers=auth,
    )
    assert pf_custom.status_code == 200, pf_custom.text
    custom = pf_custom.json()
    assert custom["topic"] == "How tidal turbines convert lunar pull into grid power"
    assert custom["template"] == "minimal"
    assert custom["voice"] == "af_sky"
    assert "tidal turbines" in custom["script"].lower()

    # Negative prefill cases
    assert client.post("/v1/gallery/samples/unknown-slug/prefill", json={}, headers=auth).status_code == 404
    assert (
        client.post(
            f"/v1/gallery/samples/{first['sample_id']}/prefill",
            json={"template": "nonexistent-template"},
            headers=auth,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/v1/gallery/samples/{first['sample_id']}/prefill",
            json={"voice": "invalid_voice"},
            headers=auth,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/v1/gallery/samples/{first['sample_id']}/prefill",
            json={"topic": "Steal https://www.youtube.com/watch?v=dQw4w9WgXcQ clip"},
            headers=auth,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/v1/gallery/samples/{first['sample_id']}/prefill",
            json={"unexpected_field": "nope"},
            headers=auth,
        ).status_code
        == 422
    )


def test_gallery_remix_crud_real_mp4_and_strict_404_tenant_isolation(
    client,
    make_tenant,
    data_dir,
    tmp_path: Path,
):
    _, auth_a = _tenant(make_tenant, "iso-a")
    _, auth_b = _tenant(make_tenant, "iso-b")
    sample_id = "stem-thermohaline-conveyor"

    # Create remix draft for Tenant A
    create_resp = client.post(
        "/v1/gallery/remixes",
        json={
            "sample_id": sample_id,
            "title": "Tenant A Confidential Remix",
            "topic": "How deep submarine fiber cables survive abyssal pressure",
            "template": "minimal",
            "voice": "af_sky",
        },
        headers=auth_a,
    )
    assert create_resp.status_code == 201, create_resp.text
    draft = create_resp.json()
    rid = draft["remix_id"]
    assert draft["status"] == "draft"
    assert draft["has_video"] is False
    assert draft["video_url"] is None
    assert draft["provenance"]["source"] == "video-studio-gallery"
    assert str(data_dir) not in create_resp.text  # no raw filesystem paths leaked

    # Unrendered remix video & verify return 404 even for owner
    assert client.get(f"/v1/gallery/remixes/{rid}/video", headers=auth_a).status_code == 404
    assert client.get(f"/v1/gallery/remixes/{rid}/verify", headers=auth_a).status_code == 404

    # Shorten to 2 scenes x 1500ms so real API MP4 render runs fast & exercises transitions + audio + captions
    short_scenes = [{**sc, "duration_ms": 1500} for sc in draft["scenes"][:2]]
    upd_resp = client.patch(
        f"/v1/gallery/remixes/{rid}",
        json={"title": "Tenant A Fast Remix", "scenes": short_scenes},
        headers=auth_a,
    )
    assert upd_resp.status_code == 200, upd_resp.text
    assert upd_resp.json()["title"] == "Tenant A Fast Remix"
    assert len(upd_resp.json()["scenes"]) == 2

    # Negative update validation (prohibited URL, invalid template, invalid voice)
    assert (
        client.patch(
            f"/v1/gallery/remixes/{rid}",
            json={"topic": "Download from https://tiktok.com/@creator/video/1"},
            headers=auth_a,
        ).status_code
        == 422
    )
    assert client.patch(f"/v1/gallery/remixes/{rid}", json={"template": "bogus"}, headers=auth_a).status_code == 422
    assert client.patch(f"/v1/gallery/remixes/{rid}", json={"voice": "bogus"}, headers=auth_a).status_code == 422

    # Tenant B gets strict 404 on every single remix route (before render)
    assert client.get("/v1/gallery/remixes", headers=auth_b).json() == []
    for method, path, body in (
        ("GET", f"/v1/gallery/remixes/{rid}", None),
        ("PATCH", f"/v1/gallery/remixes/{rid}", {"title": "Hijack"}),
        ("POST", f"/v1/gallery/remixes/{rid}/render", None),
        ("GET", f"/v1/gallery/remixes/{rid}/video", None),
        ("GET", f"/v1/gallery/remixes/{rid}/verify", None),
        ("DELETE", f"/v1/gallery/remixes/{rid}", None),
    ):
        resp = client.request(method, path, json=body, headers=auth_b)
        assert resp.status_code == 404, (method, path, resp.status_code, resp.text)
        assert resp.json()["error"]["code"] == "not_found"
        assert "Confidential" not in resp.text and "Fast Remix" not in resp.text

    # Render real 1080x1920@30fps H.264+AAC MP4 through the HTTP API for Tenant A
    render_resp = client.post(f"/v1/gallery/remixes/{rid}/render", headers=auth_a)
    assert render_resp.status_code == 200, render_resp.text
    rendered = render_resp.json()
    assert rendered["status"] == "rendered"
    assert rendered["has_video"] is True
    assert rendered["video_url"] == f"/v1/gallery/remixes/{rid}/video"
    assert rendered["verify_url"] == f"/v1/gallery/remixes/{rid}/verify"
    assert str(data_dir) not in render_resp.text  # sampled_frames sanitized to basenames

    ver = rendered["verification"]
    assert ver["ok"] is True
    assert ver["width"] == 1080
    assert ver["height"] == 1920
    assert ver["fps"] == 30.0
    assert ver["video_codec"] == "h264"
    assert ver["audio_codec"] == "aac"
    assert abs(ver["duration_ms"] - 3000) <= 150
    assert ver["mean_volume_db"] > -32.0
    assert ver["min_frame_stddev"] > 4.0
    assert ver["provenance"]["verified"] is True
    assert ver["provenance"]["asset_count"] >= 4

    # Verify endpoint matches
    verify_resp = client.get(f"/v1/gallery/remixes/{rid}/verify", headers=auth_a)
    assert verify_resp.status_code == 200
    assert verify_resp.json()["ok"] is True
    assert verify_resp.json()["provenance"]["verified"] is True

    # Stream rendered MP4 through HTTP API and ffprobe-verify it independently
    video_resp = client.get(f"/v1/gallery/remixes/{rid}/video", headers=auth_a)
    assert video_resp.status_code == 200
    assert video_resp.headers["content-type"] == "video/mp4"
    dl_mp4 = tmp_path / "api_remix.mp4"
    dl_mp4.write_bytes(video_resp.content)
    probe = render.probe(dl_mp4)
    v_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert v_stream["codec_name"] == "h264"
    assert int(v_stream["width"]) == 1080 and int(v_stream["height"]) == 1920
    assert a_stream["codec_name"] == "aac"
    dur_ms = round(float(probe["format"]["duration"]) * 1000)
    assert abs(dur_ms - 3000) <= 150

    # Tenant B STILL gets 404 for video & verify after Tenant A renders
    assert client.get(f"/v1/gallery/remixes/{rid}/video", headers=auth_b).status_code == 404
    assert client.get(f"/v1/gallery/remixes/{rid}/verify", headers=auth_b).status_code == 404

    # Delete remix as Tenant A; artifacts and record vanish (subsequent GET/video/verify return 404)
    del_resp = client.delete(f"/v1/gallery/remixes/{rid}", headers=auth_a)
    assert del_resp.status_code == 200 and del_resp.json() == {"remix_id": rid, "deleted": True}
    assert client.get(f"/v1/gallery/remixes/{rid}", headers=auth_a).status_code == 404
    assert client.get(f"/v1/gallery/remixes/{rid}/video", headers=auth_a).status_code == 404
    assert client.get(f"/v1/gallery/remixes/{rid}/verify", headers=auth_a).status_code == 404


def test_gallery_sample_video_streams_real_playable_mp4(client, make_tenant, data_dir, tmp_path: Path):
    _, auth = _tenant(make_tenant, "sample-video")
    sample_id = "devtools-blue-green-cutover"

    resp = client.get(f"/v1/gallery/samples/{sample_id}/video", headers=auth)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "video/mp4"
    out_mp4 = tmp_path / f"{sample_id}.mp4"
    out_mp4.write_bytes(resp.content)

    probe = render.probe(out_mp4)
    v_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert v_stream["codec_name"] == "h264"
    assert int(v_stream["width"]) == 1080 and int(v_stream["height"]) == 1920
    assert a_stream["codec_name"] == "aac"
    assert float(probe["format"]["duration"]) >= 5.0
    assert client.get("/v1/gallery/samples/nonexistent-sample/video", headers=auth).status_code == 404


def test_gallery_mcp_tools_end_to_end_and_cross_tenant_404(client, make_tenant, data_dir):
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.client import Client, ClientConfig
    from video_studio.mcp_server import build_server

    _, auth_a = _tenant(make_tenant, "mcp-a")
    _, auth_b = _tenant(make_tenant, "mcp-b")

    def _make_server(headers):
        def factory() -> Client:
            cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
            client.headers.update(headers)
            return Client(cfg, http=client)

        return build_server(factory)

    def _call(srv, tool: str, **kwargs):
        async def go():
            async with create_connected_server_and_client_session(srv._mcp_server) as session:
                return await session.call_tool(tool, kwargs)

        return anyio.run(go)

    srv_a = _make_server(auth_a)
    srv_b = _make_server(auth_b)

    res_list = _call(srv_a, "list_gallery_samples")
    assert not res_list.isError
    samples = [json.loads(b.text) for b in res_list.content]
    assert len(samples) >= 5
    sample_id = samples[0]["sample_id"]

    res_get = _call(srv_a, "get_gallery_sample", sample_id=sample_id)
    assert not res_get.isError
    assert json.loads(res_get.content[0].text)["sample_id"] == sample_id

    res_pf = _call(srv_a, "prefill_gallery_sample", sample_id=sample_id, template="minimal", voice="af_sky")
    assert not res_pf.isError
    pf = json.loads(res_pf.content[0].text)
    assert pf["template"] == "minimal" and pf["voice"] == "af_sky"

    res_create = _call(
        srv_a,
        "create_gallery_remix",
        sample_id=sample_id,
        title="MCP Owned Remix",
        topic="How ocean eddies transport heat",
    )
    assert not res_create.isError
    rid = json.loads(res_create.content[0].text)["remix_id"]

    # Tenant B gets 404 not_found via MCP
    res_b = _call(srv_b, "get_gallery_remix", remix_id=rid)
    assert res_b.isError
    err = json.loads(res_b.content[0].text)["error"]
    assert err["code"] == "not_found" and err["status"] == 404

    # Tenant A updates and deletes
    res_upd = _call(srv_a, "update_gallery_remix", remix_id=rid, title="MCP Updated")
    assert not res_upd.isError
    assert json.loads(res_upd.content[0].text)["title"] == "MCP Updated"

    res_del = _call(srv_a, "delete_gallery_remix", remix_id=rid)
    assert not res_del.isError
    assert json.loads(res_del.content[0].text)["deleted"] is True
