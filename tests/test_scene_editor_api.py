"""Integration tests for VS-08-004 Scene Editor API, GraphQL parity, and MCP tools.

Exercises real FastAPI endpoints (`GET /v1/jobs/{id}/scenes`, `POST /v1/jobs/{id}/scenes`,
`GET /v1/jobs/{id}/versions`), real FFmpeg renders verified with ffprobe, hardlink inode reuse
for unchanged assets, tenant 404 isolation, tamper detection, GraphQL parity, and MCP tools.
"""

from __future__ import annotations

import io
import json
import math
import os
import struct
import uuid
import wave
from pathlib import Path

import anyio
import pytest
from PIL import Image, ImageDraw

from video_studio.client import Client, ClientConfig
from video_studio.proc import run_bounded

pytestmark = [pytest.mark.db, pytest.mark.render]


def _make_png_bytes(rgb: tuple[int, int, int], *, width: int = 1080, height: int = 1920) -> bytes:
    img = Image.new("RGB", (width, height), rgb)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [140, height // 3, width - 140, (2 * height) // 3], radius=32, outline=(255, 255, 255), width=8
    )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_wav_bytes(duration_ms: int = 1000, sr: int = 22050) -> bytes:
    n = int(sr * duration_ms / 1000)
    pcm = bytearray(n * 2)
    for i in range(n):
        struct.pack_into("<h", pcm, i * 2, int(0.25 * math.sin(2.0 * math.pi * 440.0 * i / sr) * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return buf.getvalue()


def _upload_ready_file(client, headers: dict[str, str], filename: str, payload: bytes) -> dict:
    init = client.post(
        "/v1/uploads",
        json={"filename": filename, "size_bytes": len(payload)},
        headers=headers,
    )
    assert init.status_code == 201, init.text
    upload_id = init.json()["id"]
    patch = client.patch(
        f"/v1/uploads/{upload_id}",
        content=payload,
        headers={**headers, "Upload-Offset": "0", "Content-Type": "application/octet-stream"},
    )
    assert patch.status_code == 200, patch.text
    done = client.post(f"/v1/uploads/{upload_id}/complete", headers=headers)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "ready"
    return done.json()


def _succeeded_three_scene_job(client, headers: dict[str, str], topic: str = "Ocean tides") -> dict:
    script = (
        "[red coral reef] The moon pulls on every ocean.\n\n"
        "[blue deep water] That pull raises a moving wave.\n\n"
        "[golden sunset shore] Coasts watch the tide return twice."
    )
    created = client.post("/v1/jobs", json={"topic": topic, "script": script}, headers=headers)
    assert created.status_code == 202, created.text
    job = client.get(f"/v1/jobs/{created.json()['id']}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]
    return job


def _ffprobe_streams(mp4_path: Path) -> dict:
    res = run_bounded(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(mp4_path),
        ],
        timeout=30,
    )
    assert res.returncode == 0, res.stderr.decode(errors="replace")
    return json.loads(res.stdout.decode("utf-8"))


def test_scene_editor_reorder_replace_regenerate_and_version_history_e2e(client, make_tenant, data_dir):
    tenant_id, headers = make_tenant("scene-e2e")
    v1 = _succeeded_three_scene_job(client, headers, topic="Three scene tides")

    # 1. Inspect v1 scenes
    sc_resp = client.get(f"/v1/jobs/{v1['id']}/scenes", headers=headers)
    assert sc_resp.status_code == 200, sc_resp.text
    sc_data = sc_resp.json()
    assert sc_data["job_id"] == v1["id"]
    assert sc_data["width"] == 1080 and sc_data["height"] == 1920
    assert len(sc_data["scenes"]) == 3
    orig_assets = [s["asset_id"] for s in sc_data["scenes"]]
    orig_paths = {s["asset_id"]: s["path"] for s in sc_data["scenes"]}

    # Initial version history returns verified v1
    v1_hist = client.get(f"/v1/jobs/{v1['id']}/versions", headers=headers)
    assert v1_hist.status_code == 200, v1_hist.text
    assert v1_hist.json()["hash_chain_verified"] is True
    assert [v["version_number"] for v in v1_hist.json()["versions"]] == [1]

    # 2. Upload a tenant-owned PNG replacement
    up = _upload_ready_file(client, headers, "violet_card.png", _make_png_bytes((139, 92, 246)))

    # 3. Compound POST /v1/jobs/{id}/scenes: reorder [2, 0, 1], replace slot 1 with upload, regenerate slot 2
    edit_resp = client.post(
        f"/v1/jobs/{v1['id']}/scenes",
        json={
            "ops": [
                {"op": "reorder", "order": [2, 0, 1]},
                {"op": "replace", "scene_index": 1, "upload_id": up["id"], "motion": "zoom_out"},
                {"op": "regenerate", "scene_index": 2, "prompt": "Emerald studio horizon grid", "motion": "zoom_in"},
            ]
        },
        headers=headers,
    )
    assert edit_resp.status_code == 202, edit_resp.text
    v2 = client.get(f"/v1/jobs/{edit_resp.json()['id']}", headers=headers).json()
    assert v2["status"] == "succeeded", v2["error"]
    assert v2["source_job_id"] == v1["id"]

    # Verify child job result carries scene_edit metadata and real rendered output
    se_meta = v2["result"]["scene_edit"]
    assert se_meta["version_number"] == 2
    assert se_meta["parent_job_id"] == v1["id"]
    assert se_meta["root_job_id"] == v1["id"]
    assert orig_assets[2] in se_meta["reused_asset_ids"]
    assert "narration" in se_meta["reused_asset_ids"]
    assert len(se_meta["created_asset_ids"]) == 2

    # Hardlink inode proof: unchanged scene 2 (now at slot 0) + narration audio share exact same inodes
    base = data_dir / "tenants" / tenant_id / "jobs"
    v1_dir = base / v1["id"]
    v2_dir = base / v2["id"]
    unchanged_rel = orig_paths[orig_assets[2]]
    assert os.stat(v1_dir / unchanged_rel).st_ino == os.stat(v2_dir / unchanged_rel).st_ino
    assert os.stat(v1_dir / "audio/narration.wav").st_ino == os.stat(v2_dir / "audio/narration.wav").st_ino

    # Verify rendered MP4 via ffprobe (1080x1920, H.264 + AAC, duration within 150 ms of timeline)
    v2_mp4 = v2_dir / "output.mp4"
    assert v2_mp4.is_file()
    probe = _ffprobe_streams(v2_mp4)
    v_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert v_stream["codec_name"] == "h264"
    assert (v_stream["width"], v_stream["height"]) == (1080, 1920)
    assert a_stream["codec_name"] == "aac"
    v2_tl = json.loads((v2_dir / "timeline.json").read_text())
    actual_ms = round(float(probe["format"]["duration"]) * 1000)
    assert abs(actual_ms - v2_tl["duration_ms"]) <= 150

    # Verify v2 scenes endpoint reflects reorder + upload replacement + regeneration
    v2_scenes = client.get(f"/v1/jobs/{v2['id']}/scenes", headers=headers).json()["scenes"]
    assert v2_scenes[0]["asset_id"] == orig_assets[2]
    assert v2_scenes[1]["provenance"]["source"] == "upload"
    assert v2_scenes[1]["provenance"]["upload_id"] == up["id"]
    assert v2_scenes[1]["motion"] == "zoom_out"
    assert v2_scenes[2]["provenance"]["source"] == "procedural-regen"

    # 4. Create v3 grandchild job from v2 (pure reorder -> all assets reused!)
    v3_resp = client.post(
        f"/v1/jobs/{v2['id']}/scenes",
        json={"ops": [{"op": "reorder", "order": [1, 0, 2]}]},
        headers=headers,
    )
    assert v3_resp.status_code == 202, v3_resp.text
    v3 = client.get(f"/v1/jobs/{v3_resp.json()['id']}", headers=headers).json()
    assert v3["status"] == "succeeded", v3["error"]
    assert v3["source_job_id"] == v2["id"]
    assert v3["result"]["scene_edit"]["version_number"] == 3
    assert v3["result"]["scene_edit"]["created_asset_ids"] == []

    # 5. Query GET /v1/jobs/{id}/versions from v1, v2, and v3 -> identical verified [v1, v2, v3]
    for jid in (v1["id"], v2["id"], v3["id"]):
        hist = client.get(f"/v1/jobs/{jid}/versions", headers=headers)
        assert hist.status_code == 200, hist.text
        body = hist.json()
        assert body["root_job_id"] == v1["id"]
        assert body["hash_chain_verified"] is True
        assert [v["version_number"] for v in body["versions"]] == [1, 2, 3]
        assert [v["job_id"] for v in body["versions"]] == [v1["id"], v2["id"], v3["id"]]
        assert [v["status"] for v in body["versions"]] == ["succeeded", "succeeded", "succeeded"]

    # 6. Tampering with v3/timeline.json causes GET /v1/jobs/{id}/versions to fail with 409
    v3_tl_path = base / v3["id"] / "timeline.json"
    orig_bytes = v3_tl_path.read_bytes()
    v3_tl_path.write_bytes(orig_bytes + b"\n")
    tampered = client.get(f"/v1/jobs/{v3['id']}/versions", headers=headers)
    assert tampered.status_code == 409, tampered.text
    v3_tl_path.write_bytes(orig_bytes)


def test_scene_editor_tenant_404_isolation_and_negative_cases(client, make_tenant, monkeypatch):
    _, ha = make_tenant("scene-iso-a")
    _, hb = make_tenant("scene-iso-b")

    job_a = _succeeded_three_scene_job(client, ha, topic="Tenant A private video")
    up_b = _upload_ready_file(client, hb, "b_only.png", _make_png_bytes((20, 184, 166)))
    up_audio = _upload_ready_file(client, ha, "tone.wav", _make_wav_bytes())

    # Pending (non-ready) upload for tenant A
    pending_init = client.post("/v1/uploads", json={"filename": "pending.png", "size_bytes": 128}, headers=ha)
    assert pending_init.status_code == 201
    pending_id = pending_init.json()["id"]

    # Cross-tenant access gets 404 (never 403) on EVERY scene-editor endpoint
    for resp in (
        client.get(f"/v1/jobs/{job_a['id']}/scenes", headers=hb),
        client.post(
            f"/v1/jobs/{job_a['id']}/scenes", json={"ops": [{"op": "reorder", "order": [2, 1, 0]}]}, headers=hb
        ),
        client.get(f"/v1/jobs/{job_a['id']}/versions", headers=hb),
    ):
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "not_found"

    # Cross-tenant upload_id in replace op gets 404
    cross_up = client.post(
        f"/v1/jobs/{job_a['id']}/scenes",
        json={"ops": [{"op": "replace", "scene_index": 0, "upload_id": up_b["id"]}]},
        headers=ha,
    )
    assert cross_up.status_code == 404, cross_up.text

    # Non-ready upload gets 409
    not_ready = client.post(
        f"/v1/jobs/{job_a['id']}/scenes",
        json={"ops": [{"op": "replace", "scene_index": 0, "upload_id": pending_id}]},
        headers=ha,
    )
    assert not_ready.status_code == 409, not_ready.text

    # Audio upload rejected as visual replacement (422)
    bad_media = client.post(
        f"/v1/jobs/{job_a['id']}/scenes",
        json={"ops": [{"op": "replace", "scene_index": 0, "upload_id": up_audio["id"]}]},
        headers=ha,
    )
    assert bad_media.status_code == 422, bad_media.text

    # Arbitrary client-supplied asset path injection rejected with 422 (extra="forbid")
    injected = client.post(
        f"/v1/jobs/{job_a['id']}/scenes",
        json={
            "ops": [
                {
                    "op": "replace",
                    "scene_index": 0,
                    "upload_id": str(uuid.uuid4()),
                    "asset": {"id": "evil", "kind": "image", "path": "/etc/passwd", "sha256": "0" * 64},
                }
            ]
        },
        headers=ha,
    )
    assert injected.status_code == 422, injected.text

    # Invalid reorder permutation / out-of-range scene_index / empty prompt -> 422
    for bad_body in (
        {"ops": []},
        {"ops": [{"op": "reorder", "order": [0, 1]}]},
        {"ops": [{"op": "reorder", "order": [0, 0, 1]}]},
        {"ops": [{"op": "regenerate", "scene_index": 99, "prompt": "Sky"}]},
        {"ops": [{"op": "regenerate", "scene_index": 0, "prompt": "   "}]},
    ):
        resp = client.post(f"/v1/jobs/{job_a['id']}/scenes", json=bad_body, headers=ha)
        assert resp.status_code == 422, (bad_body, resp.text)

    # Non-succeeded (queued) job -> 409 on GET/POST scenes
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    queued = client.post("/v1/jobs", json={"topic": "Still queued job"}, headers=ha).json()
    assert client.get(f"/v1/jobs/{queued['id']}/scenes", headers=ha).status_code == 409
    assert (
        client.post(
            f"/v1/jobs/{queued['id']}/scenes",
            json={"ops": [{"op": "reorder", "order": [0]}]},
            headers=ha,
        ).status_code
        == 409
    )


def test_scene_editor_graphql_and_mcp_parity(client, make_tenant):
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    _, ha = make_tenant("scene-parity-a")
    _, hb = make_tenant("scene-parity-b")
    v1 = _succeeded_three_scene_job(client, ha, topic="Parity tides")

    # GraphQL: jobScenes query
    gql_scenes = client.post(
        "/v1/graphql",
        json={
            "query": (
                "query($id: UUID!) { jobScenes(id: $id) "
                "{ jobId durationMs width height scenes { index assetId kind motion captions } } }"
            ),
            "variables": {"id": v1["id"]},
        },
        headers=ha,
    )
    assert gql_scenes.status_code == 200, gql_scenes.text
    gql_sc_data = gql_scenes.json()["data"]["jobScenes"]
    assert gql_sc_data["jobId"] == v1["id"]
    assert len(gql_sc_data["scenes"]) == 3

    # GraphQL: editJobScenes mutation
    gql_edit = client.post(
        "/v1/graphql",
        json={
            "query": (
                "mutation($id: UUID!, $ops: [SceneEditOpInput!]!) "
                "{ editJobScenes(id: $id, ops: $ops) { id sourceJobId status } }"
            ),
            "variables": {"id": v1["id"], "ops": [{"op": "reorder", "order": [2, 1, 0]}]},
        },
        headers=ha,
    )
    assert gql_edit.status_code == 200, gql_edit.text
    v2_gql = gql_edit.json()["data"]["editJobScenes"]
    assert v2_gql["sourceJobId"] == v1["id"]

    # GraphQL: jobVersions query
    gql_vers = client.post(
        "/v1/graphql",
        json={
            "query": (
                "query($id: UUID!) { jobVersions(id: $id) "
                "{ rootJobId hashChainVerified versions { versionNumber jobId status editSummary } } }"
            ),
            "variables": {"id": v2_gql["id"]},
        },
        headers=ha,
    )
    assert gql_vers.status_code == 200, gql_vers.text
    ver_data = gql_vers.json()["data"]["jobVersions"]
    assert ver_data["hashChainVerified"] is True
    assert [v["versionNumber"] for v in ver_data["versions"]] == [1, 2]

    # GraphQL cross-tenant -> NOT_FOUND
    gql_other = client.post(
        "/v1/graphql",
        json={
            "query": "query($id: UUID!) { jobScenes(id: $id) { jobId } }",
            "variables": {"id": v1["id"]},
        },
        headers=hb,
    )
    assert gql_other.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"

    # MCP server tools: list_job_scenes, edit_job_scenes, list_job_versions
    def _make_server(hdrs):
        def factory() -> Client:
            cfg = ClientConfig("http://testserver", hdrs["Authorization"][7:])
            client.headers.update(hdrs)
            return Client(cfg, http=client)

        return build_server(factory)

    def _call(srv, tool: str, **kwargs):
        async def go():
            async with create_connected_server_and_client_session(srv._mcp_server) as session:
                return await session.call_tool(tool, kwargs)

        return anyio.run(go)

    try:
        srv_a = _make_server(ha)
        mcp_scenes = _call(srv_a, "list_job_scenes", job_id=v1["id"])
        assert not mcp_scenes.isError, mcp_scenes.content
        assert len(json.loads(mcp_scenes.content[0].text)["scenes"]) == 3

        mcp_edit = _call(
            srv_a,
            "edit_job_scenes",
            job_id=v2_gql["id"],
            ops=[{"op": "regenerate", "scene_index": 0, "prompt": "Arctic lighthouse"}],
        )
        assert not mcp_edit.isError, mcp_edit.content
        v3_mcp = json.loads(mcp_edit.content[0].text)
        assert v3_mcp["source_job_id"] == v2_gql["id"]

        mcp_vers = _call(srv_a, "list_job_versions", job_id=v3_mcp["id"])
        assert not mcp_vers.isError, mcp_vers.content
        vers_json = json.loads(mcp_vers.content[0].text)
        assert [v["version_number"] for v in vers_json["versions"]] == [1, 2, 3]

        srv_b = _make_server(hb)
        mcp_iso = _call(srv_b, "list_job_versions", job_id=v1["id"])
        assert mcp_iso.isError
        assert json.loads(mcp_iso.content[0].text)["error"]["code"] == "not_found"
    finally:
        client.headers.pop("Authorization", None)
